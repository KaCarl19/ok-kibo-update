"""有哪几家 AI、怎么连。都走 OpenAI 那种 chat completions 接口。

往外发的只有 fetch 一个出口：没同意，它一个字都不发。口令只放在请求头里，不进日志、报错和返回值；对方的原话和状态码只进日志，
给用户看的是 SAYS 里的话。官网、网址、型号没有对着官网核过的，checked 空着；没核过的单价不写。约定见 docs/spec/ai-host.md。
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import time
import urllib.request
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from functools import lru_cache
from threading import Event, Lock, Timer
from urllib.parse import urlsplit
from urllib.request import proxy_bypass

import certifi

from src.kibo.ai.ledger import Price
from src.kibo.channel.audit import clean

logger = logging.getLogger(__name__)
KEY, MONEY, OFFLINE, MODEL, BUSY, FORMAT, SLOW, LOCAL = "口令不对", "没余额", "连不上", "没有这个型号", "对方太忙", "不会按格式回答", "太慢", "本机模型没开"
REFUSED, AGREE, STOPPED = "对方没答", "没同意", "叫停了"
SAYS = {
    KEY: "对方说口令不对。多半是少复制了几个字，前后别带空格。",
    MONEY: "对方那边没钱了，要去它的网站充。软件里没有付款的地方。",
    OFFLINE: "连不上对方。看看电脑能不能上网；自己填网址的，看看有没有填错。",
    MODEL: "对方没有这个型号，换一个名字。",
    BUSY: "对方让等一会儿。过一分钟再来。",
    FORMAT: "能聊天，不能用来配队和定打法。换一个型号试试。",
    SLOW: "对方回得太慢，等不到它说完。过一会儿再试，或者换一个快一点的型号。",
    LOCAL: "这台电脑上没找到在跑的模型。先把它打开。",
    REFUSED: "对方没有答这一次。换个说法再问；一直这样，就换一个型号，或者换一家。",
    AGREE: "你还没同意把资料发给它，一个字都没有发。",
    STOPPED: "停下了，不等它了。",
}
LOCAL_URLS = ("http://127.0.0.1:11434/v1", "http://127.0.0.1:1234/v1")         # Ollama、LM Studio 平常用的地方，凭印象写的，没核过
MOST = 1 << 20                              # 一回最多收这么多字节
CONNECT_S, LOOP_S, FIND_S = 10., .5, 5.     # 连上最多等多久，连自己电脑用后一个：没人在听的端口，Windows 要拖两秒才说；找本机模型每处最多花多久
LOOP = tuple(map(ipaddress.ip_network, ("127.0.0.0/8", "::1/128")))
HOME = LOOP + tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7", "fe80::/10")))
_SIGNS = {
    MONEY: r"\bbalance\b|insufficient[ _]\w*(quota|funds|credit)|quota is not enough|current quota|\bbilling\b|arrear|余额|额度|欠费|充值",
    MODEL: r"model[ _]?not[ _]?(found|exist)|\bmodel\b.{0,80}(not exist|not found|not supported)|(no such|unknown|invalid|unsupported) model|模型.{0,12}(不存在|不支持|下线|没有找到|未找到)",
    KEY: r"api[ _-]?key|unauthori[sz]ed|authenticat|(invalid|expired|incorrect) token|密钥|令牌|鉴权|身份验证",
}
_ODD = {                                    # 有的家不认请求里的某一样，会在报错里点名；context 是一次装不下那么多字
    "context": r"context (length|size|window)|maximum context|上下文", "reasoning_content": r"reasoning_content",
    "max_tokens": r"max_(completion_)?tokens", "temperature": r"temperature", "tools": r"\btools?\b|tool_|function.?call|工具|函数",
    "system": r"system.{0,20}(role|message|prompt)|role.{0,60}\bsystem\b|roles must alternate",
}
_CLOUD = re.compile(r"[:-]cloud$", re.I)            # Ollama 也列出在网上跑的型号，那就不是「这台电脑上」了
_NOT_CHAT = re.compile(r"embed|rerank|whisper|tts|\bbge\b|\bgte\b|minilm|\bm3e\b|" + _CLOUD.pattern, re.I)


class Trouble(Exception):
    """没成。kind 是哪一种，str() 直接给用户看；sent 是问题发出去了没有，发出去了对方可能照收钱。"""

    def __init__(self, kind, text="", sent=False):
        super().__init__(text or SAYS[kind])
        self.kind, self.sent = kind, sent


@dataclass(frozen=True)
class Provider:
    id: str                             # 口令按它存，见 secret_name。自己填的就是对方的地址（不加密的另写明 http）：换了网址是另一家，不能把口令发错人
    name: str                           # 给人看的；记同意也按它
    url: str
    model: str = ""
    site: str = ""                      # 去哪拿口令
    checked: str = ""                   # 网址、型号、官网哪天对着官网核过；空着就是没核过
    price: Price | None = None
    free: bool = False                  # 在自己家的机器上跑，不花钱
    local: bool = False                 # 「这台电脑上自己跑的模型」，没写网址就自己找
    tools: bool | None = None           # 会不会用接口自带的 tools；False 就改用文字说。None 是还不知道，先试


SHOPS = {
    "deepseek": Provider("deepseek", "DeepSeek", "https://api.deepseek.com", "deepseek-chat", "https://platform.deepseek.com/api_keys"),
    "local": Provider("local", "这台电脑上的模型", "", free=True, local=True),
}


def secret_name(who):
    """这一家的口令在 secret_store 里叫什么。"""
    return f"ai/{who.id}"


def pick(settings):
    """设置里存的那几样 → Provider。只认 who（deepseek、local、own）、url、model、tools、price，别的不看。

    price 是用户自己抄的单价：{"sent": 发一百万字几元, "got": 收一百万字几元, "day": "哪天抄的"}。填得不对抛 ValueError，话直接给用户看。"""
    kind, url, model = settings.get("who"), str(settings.get("url") or "").strip(), str(settings.get("model") or "").strip()
    if kind == "own":
        url = address(url)
        if not model:
            raise ValueError("还没填型号。")
        spot = urlsplit(url).netloc if url.startswith("https") else url.removesuffix(urlsplit(url).path)
        who = Provider(spot, spot, url, free=_home(urlsplit(url).hostname) and not settings.get("price"))        # 家里的中转站背后可能是收费的
    elif kind in SHOPS:
        who = SHOPS[kind]                                       # 自带的几家不认设置里的网址，免得口令发给别人
        if who.local and url:
            who = replace(who, url=address(url))
        if who.local and (_CLOUD.search(model) or who.url and not _home(urlsplit(who.url).hostname, *LOOP)):
            raise ValueError("这一项只管这台电脑上的模型。在别的机器上、在网上跑的，请选「自己填」。")
    else:
        raise ValueError("还没选哪一家。")
    price = who.price
    if given := settings.get("price"):
        price = Price(**given) if isinstance(given, dict) and given.keys() == {"sent", "got", "day"} else None
        if not price:                                           # 写坏了不能悄悄当成不知道：用户会以为上限在管着
            raise ValueError("单价要填两个数，再写哪天抄的。")
    tools = settings.get("tools")
    return replace(who, model=model or who.model, price=price, tools=tools if isinstance(tools, bool) else who.tools)


def address(text):
    """用户填的网址理成能用的样子：少写的补上，多抄的去掉。会漏口令的不收，抛 ValueError。"""
    text = text.strip()
    if not text:
        raise ValueError("还没填网址。")
    try:
        if "://" not in text:
            text = ("http://" if _home(urlsplit("//" + text).hostname) else "https://") + text
        url = urlsplit(text)
        host, port = url.hostname or "", url.port
    except ValueError:
        host = ""
    named = re.fullmatch(r"localhost|[0-9a-f:]*:[0-9a-f:.]*|(?:[a-z0-9-]{1,63}\.)+[a-z0-9-]{1,63}", host)
    if not named or not re.fullmatch(r"[!-~]*", text) or url.scheme not in ("http", "https"):
        raise ValueError("网址写得不对，重新复制一次。")
    if url.username is not None or url.query or url.fragment:
        raise ValueError("网址里不要带口令，也不要带问号后面那一截。")
    if url.scheme == "http" and not _home(host):
        raise ValueError("http 开头的网址不加密，口令和资料在路上谁都看得到。换成 https 开头的。")
    host = f"[{host}]" if ":" in host else host
    path = url.path.rstrip("/")
    whole = path.endswith("/chat/completions")                  # 抄来的是整条，前面没有 /v1 就是真没有
    return f"{url.scheme}://{host}{f':{port}' if port else ''}{path.removesuffix('/chat/completions').rstrip('/') if whole else path or '/v1'}"


def _home(host, *nets):
    """在自己电脑上，或者家里的局域网里。"""
    if host == "localhost":
        return True
    try:
        spot = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return any(spot in net for net in nets or HOME)


def hide(text, key):
    """对方的话里、用户的问题里万一带着口令，换掉。太短的不换：自己电脑上的模型常随便填个 1、ollama，算不上口令，照着换反而把别的字弄坏。"""
    if key and len(key) >= 8:
        for shape in (json.dumps(key)[1:-1], key):              # 口令里有引号、斜杠时，写进 JSON 以后是另一个样子
            text = text.replace(shape, "（口令）")
    return text


# ---- 连接 ----

class Stop:
    """从外面叫停。cancel() 在哪个线程叫都行，正等着对方说话的马上断开。只有查地址掐不断，要等系统查完，最多十几秒。"""

    def __init__(self):
        self._on, self._lock, self._line = Event(), Lock(), None

    @property
    def on(self):                       # 不写成 __bool__：那样 stop or Stop() 会悄悄换成新的，停止键就不管用了
        return self._on.is_set()

    def cancel(self):
        self._on.set()
        with self._lock:
            line = self._line
        if line is not None:
            line.cut()

    def wait(self, seconds):
        """等一会儿。中途叫停了返回 True。"""
        return self._on.wait(max(0., seconds))

    @contextmanager
    def holding(self, line):
        with self._lock:
            self._line = line
        try:
            if self.on:                     # 登记之前就叫停的，cancel 看不到这个连接
                line.cut()
            yield
        finally:
            with self._lock:
                self._line = None


@lru_cache(maxsize=1)
def _tls():
    """系统里装的根证书和 certifi 带的都认：有的 Windows 缺新的根证书，公司电脑又常有自己的。"""
    context = ssl.create_default_context()
    context.load_verify_locations(certifi.where())
    return context


def _proxy(host):
    """系统设置里的代理：(地址, 端口)。没设、写法认不出就是 None，直接连。"""
    text = urllib.request.getproxies_environment().get("https") or getattr(urllib.request, "getproxies_registry", dict)().get("https") or ""
    with suppress(ValueError):
        url = urlsplit(text if "://" in text else f"http://{text}")
        if url.scheme == "http" and url.hostname and url.username is None and not proxy_bypass(host):
            return url.hostname, url.port or 80
    return None


class _Line(http.client.HTTPConnection):
    """一回请求的连接。连接、握手、等回话，卡在哪一步都能从别的线程掐断。用完要 hang_up。"""

    def __init__(self, url, wait):
        self.tls, self.name, self.off, self.wire = url.scheme == "https", url.hostname, False, None
        port = url.port or (443 if self.tls else 80)
        proxy = _proxy(url.hostname) if self.tls and not _home(url.hostname) else None
        super().__init__(*(proxy or (url.hostname, port)), timeout=wait)
        self.default_port, self.reach = 443 if self.tls else 80, min(wait, LOOP_S if _home(self.host, *LOOP) else CONNECT_S)
        if proxy:
            self.set_tunnel(url.hostname, port)

    def _use(self, wire):
        self.sock = self.wire = wire            # 回话开头一到，标准库就把 sock 清掉，所以自己另记一份
        if self.off:
            self.cut()
            raise OSError("掐断了")

    def connect(self):
        why = OSError("查不到地址")
        for family, kind, proto, _, spot in socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM):
            self._use(socket.socket(family, kind, proto))
            try:
                self.wire.settimeout(self.reach)
                self.wire.connect(spot)
                break
            except OSError as error:
                self.wire.close()
                why = error
        else:
            raise why
        self.wire.settimeout(self.timeout + 5)          # 到点由外面的闹钟掐断，这里只是兜底，不能抢在它前头
        self.wire.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)         # 不加这个，Windows 每回要多等零点几秒
        if self._tunnel_host:
            self._tunnel()
        if self.tls:
            self._use(_tls().wrap_socket(self.wire, server_hostname=self.name, do_handshake_on_connect=False))
            self.wire.do_handshake()

    def cut(self):
        self.off = True
        if (wire := self.wire) is not None:
            # 光 close 叫不醒正在等的那个线程。shutdown 要用最底下那个：SSLSocket 自己的会先摘掉加密，别的线程正好在发的话，口令就明着出去了
            for step in (lambda: socket.socket.shutdown(wire, socket.SHUT_RDWR), lambda: socket.close(wire.detach())):
                with suppress(OSError):
                    step()

    def hang_up(self):
        self.close()
        if self.wire is not None:
            self.wire.close()


def fetch(who, path, body, key, *, agreed, stop, seconds, ready=lambda: None):
    """发一回，返回 (状态码, 正文)。body 空着就是只问不发。agreed 连之前、发之前各现问一遍，返回的不是 True 就不发。ready 在真要发的那一刻叫。

    没同意、没连上、太慢、叫停了都抛 Trouble。不跟着对方转到别的网址去：跟过去，口令就发给别人了。"""
    if agreed() is not True:
        raise Trouble(AGREE)
    if stop.on:
        raise Trouble(STOPPED)
    url = urlsplit(who.url + path)
    if not key and not _home(url.hostname):
        raise Trouble(KEY, "还没有存口令，先把它贴上。")
    if key and not re.fullmatch(r"[!-~]+", key):
        raise Trouble(KEY)                                      # 里面有空格、中文。真放进请求头，标准库会把它整个写进报错里
    if url.scheme != "https" and not _home(url.hostname):
        raise Trouble(OFFLINE)
    head = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "ok-kibo", "Connection": "close"}
    try:
        line, sent, start = _Line(url, seconds), False, time.monotonic()
    except (ValueError, http.client.HTTPException):             # 怪网址
        raise Trouble(OFFLINE) from None
    bell = Timer(seconds, line.cut)
    bell.daemon = True                      # 软件退出时不用等它
    bell.start()
    try:
        with stop.holding(line):
            line.connect()
            if agreed() is not True:                            # 连上可能要好几秒，这期间收回的也算
                raise Trouble(AGREE)
            ready()
            sent = True
            line.request("POST" if body else "GET", url.path, body.encode("utf-8") if body else None, head | ({"Authorization": f"Bearer {key}"} if key else {}))
            with line.getresponse() as answer:
                data = answer.read(MOST + 1)
                if line.off or answer.length or len(data) > MOST:
                    raise OSError("说到一半断了，或者太长")
                return answer.status, data.decode("utf-8-sig", "replace")
    except (OSError, ValueError, http.client.HTTPException) as error:
        kind = STOPPED if stop.on else SLOW if sent and (line.off or isinstance(error, TimeoutError)) else LOCAL if who.local else OFFLINE
        logger.info("%s：%s，%.1f 秒，%s %s", who.name, kind, time.monotonic() - start, type(error).__name__, clean(hide(str(error), key), 200))
        raise Trouble(kind, sent=sent) from None
    finally:
        bell.cancel()
        line.hang_up()
        bell.join()


# ---- 对方说了什么 ----

def trouble(status, text):
    """对方回的错算哪一种。"""
    words = re.sub(r"https?://[^\s\"'<>]+", "", text)            # 让人等几秒的报错里，也常带着充值页的链接
    said = {kind for kind, sign in _SIGNS.items() if re.search(sign, words, re.I | re.S)}
    if status == 402 or MONEY in said:
        kind = MONEY
    elif status == 401:
        kind = KEY
    elif MODEL in said or status == 404 and re.search(r"model|模型", words, re.I):
        kind = MODEL
    elif status in (408, 429):
        kind = BUSY
    elif KEY in said:
        kind = KEY
    elif status >= 500:
        kind = BUSY
    else:
        kind = OFFLINE if status < 400 or status in (404, 405, 407) else REFUSED
    logger.info("对方回了 %s，算「%s」：%s", status, kind, clean(text, 300))
    return Trouble(kind, sent=True)


def refused(status, text):
    """对方不认请求里的哪一样，_ODD 里的一个；看不出来是空的。"""
    return next((name for name, sign in _ODD.items() if status in (400, 404, 422, 500, 501) and re.search(sign, text, re.I)), "")


def read_reply(text):
    """正文 → (它说的那条 message, 为什么停的, (发, 收) 各多少字)。没报用量的是 None。不像回答的抛 Trouble：多半是网址不对。"""
    try:
        got = json.loads(text)
        if isinstance(got.get("error"), (dict, str)) and got["error"]:
            code = got["error"].get("code") if isinstance(got["error"], dict) else None
            raise trouble(code if type(code) is int and 400 <= code < 600 else 400, text)
        choice = got["choices"][0]
        message, use = choice["message"], got.get("usage")
        if not isinstance(message, dict):
            raise TypeError
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        logger.info("对方回的不是回答：%s", clean(text, 300))
        raise Trouble(OFFLINE, sent=True) from None
    use = tuple(use.get(name) for name in ("prompt_tokens", "completion_tokens")) if isinstance(use, dict) else ()
    known = use and all(type(n) is int and n >= 0 for n in use) and use[0]          # 有的中转站一律报零，等于没报
    return message, str(choice.get("finish_reason") or ""), use if known else None


def find_local(who, *, agreed, stop):
    """「这台电脑上的模型」没写网址或型号时，去它平常在的地方找。写了型号的，先找有这个型号的那处。都没有就是没开。"""
    spare = None
    for url in (who.url,) if who.url else LOCAL_URLS:
        spot = replace(who, url=url)
        try:
            names = [row["id"] for row in json.loads(fetch(spot, "/models", "", "", agreed=agreed, stop=stop, seconds=FIND_S)[1])["data"]]
        except Trouble as error:
            if error.kind in (AGREE, STOPPED):
                raise
            continue
        except (ValueError, KeyError, TypeError):
            continue
        if who.model in names or f"{who.model}:latest" in names:
            return spot
        if who.model:
            spare = spare or spot
        elif model := next((name for name in names if not _NOT_CHAT.search(name)), ""):
            return replace(spot, model=model)
    if spare is None:
        raise Trouble(LOCAL)
    return spare
