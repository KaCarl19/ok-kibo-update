"""手机网页的服务：只听家里的那一个地址，只认配过的手机，只收五个命令。约定见 docs/spec/phone.md「安全」。

这里不碰界面。看的那一份由界面线程放进 Board，命令交给 act()，怎么做是 src/ui/phone_link.py 的事。
连接数、慢请求、挂断那一套和给 AI 的本机服务一样，从 channel/server_http.py 接过来。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from http.server import ThreadingHTTPServer
import json
import logging
import math
import re
import secrets
from threading import BoundedSemaphore, Condition, Event, Thread
import time
from urllib.parse import parse_qs, urlsplit

from src.kibo.channel import server_http
from src.kibo.channel.server_http import _Refuse
from src.kibo.phone import net
from src.kibo.phone.book import Full, LASTS_S, Resting, called

logger = logging.getLogger(__name__)
BODY = 4 * 1024
COMMANDS = ("start", "pause", "resume", "stop", "answer")
MARK = re.compile(r"[0-9a-z]{0,16}")
DOORS = {"/api/pair": "POST", "/api/pair/wait": "POST", "/api/now": "GET", "/api/do": "POST"}
MAP = "/api/map/"
RULES = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; connect-src 'self'; "
         "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
HEADERS = (("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer"),
           ("Cross-Origin-Resource-Policy", "same-origin"), ("Content-Security-Policy", RULES), ("Connection", "close"))


@dataclass(frozen=True)
class Order:
    """手机点了什么。mark 是它看到的那个按钮的记号，pick 是答第几项，没有是 None。who 是哪一台点的，服务自己填，不收手机说的。"""
    do: str
    mark: str = ""
    pick: int | None = None
    who: str = field(default="", compare=False)


def order_of(body) -> Order | None:
    """只认这几样，多一样、类型不对的都不收。"""
    if not isinstance(body, dict) or not {"do"} <= set(body) <= {"do", "mark", "pick"}:
        return None
    do, mark, pick = body["do"], body.get("mark", ""), body.get("pick")
    if not isinstance(do, str) or do not in COMMANDS or not isinstance(mark, str) or not MARK.fullmatch(mark):
        return None
    if (do == "answer") != (type(pick) is int and 0 <= pick < 10) or do != "answer" and pick is not None:
        return None
    return Order(do, mark, pick)


class Board:
    """要给手机看的那一份。界面线程每一拍放一次，服务的几条线程来取，等有新样子了再回。"""

    def __init__(self, clock=time.monotonic):
        self._clock, self._new = clock, Condition()
        self.state, self.at = None, clock()
        self.number = secrets.randbelow(2 ** 31)        # 软件重开以后从别的数数起：手机拿着上回的数来问，不会当成没变

    def put(self, state: dict) -> None:
        with self._new:
            self.at = self._clock()
            if state != self.state:
                self.state, self.number = state, self.number + 1
                self._new.notify_all()

    def wake(self) -> None:
        with self._new:
            self._new.notify_all()

    def look(self) -> tuple:
        """(第几份, 内容, 几秒以前放的)。"""
        with self._new:
            return self.number, self.state, self._clock() - self.at

    def wait(self, after: int, until: float, going) -> None:
        """等到不是 after 那一份了，或者到点、going() 说别等了。"""
        with self._new:
            while self.number == after and going() and (left := until - time.monotonic()) > 0:
                self._new.wait(min(left, 1.))


class _Handler(server_http._Handler):
    def do_GET(self):
        try:
            url = self._door()
            self._give(*self._work(url))
        except _Refuse as why:
            what, _, text = str(why).rpartition("|")            # 读正文那几步是接过来的，只有话，没有编号
            self._say(why.code, {"ok": False, "why": what or "bad", "text": text})
        except Exception:
            logger.exception("手机网页的服务出错")
            self._say(500, {"ok": False, "why": "broken", "text": "软件这边出错了，过一会儿再试。"})

    do_POST = do_GET

    def _door(self):
        """谁能进来。先看是不是家里的，再看是不是冲着我们来的，都对了才看要什么。"""
        server = self.server
        server.arriving.pop(self.request, None)                 # 请求头到齐了
        if server.stopping.is_set():
            raise _Refuse(503, "off|「手机上看」关掉了。")
        if not server.friend(self.client_address[0]):
            raise _Refuse(403, "far|只给家里的手机看。")
        if self.headers.get_all("Host") != [server.host]:
            raise _Refuse(403, "host|网址不对，照电脑上写的打开。")
        url = urlsplit(self.path)
        if url.scheme or url.netloc or url.fragment:
            raise _Refuse(400, "bad|请求写得不对。")
        want = "GET" if url.path in server.files or url.path.startswith(MAP) else DOORS.get(url.path)
        if want is None:
            raise _Refuse(404, "none|没有这个地址。")
        if self.command != want:
            raise _Refuse(405, "bad|请求写得不对。")
        if url.path.startswith("/api/"):
            origin = self.headers.get_all("Origin") or ([] if want == "GET" else [None])          # 浏览器发 POST 一定带 Origin
            if any(one != f"http://{server.host}" for one in origin) or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
                raise _Refuse(403, "origin|不收别的网页发来的请求。")
        return url

    def _work(self, url):
        """→ (状态码, 正文, 是什么)。"""
        server, path = self.server, url.path
        if path in server.files:
            return 200, *server.files[path]
        if path == "/api/pair":
            self._only({"hello"})
            return self._pair()
        if path == "/api/pair/wait":
            how, key = server.pairing.collect(self._only({"ticket"}).get("ticket"))
            if how == "yes":
                logger.info("新配上一台手机")
                server.poke()
            return _reply(200, {"ok": how in ("wait", "yes"), "state": how} | ({"key": key} if key else {}))
        phone = server.book.find((self.headers.get("Authorization") or "").removeprefix("Bearer "))
        if phone is None:
            raise _Refuse(401, "unpaired|这台手机还没配过，或者在电脑上删掉了。")
        if path == "/api/do":
            return self._do(phone)
        if path == "/api/now":
            return self._now(phone, url.query)
        if (region := path.removeprefix(MAP)) not in server.regions:
            raise _Refuse(404, "none|没有这张图。")
        with self._seat(server.workers):
            picture = server.picture(region)
        if picture is None:
            raise _Refuse(404, "none|这张图电脑上还没读好。")
        return 200, picture, "image/jpeg"

    def _only(self, names) -> dict:
        body = self._json(BODY)
        if not isinstance(body, dict) or set(body) != names:
            raise _Refuse(400, "bad|请求写得不对。")
        return body

    def _pair(self):
        server = self.server
        try:
            row = server.pairing.ask(called(self.headers.get("User-Agent")), self.client_address[0])
        except Resting as rest:
            return _reply(429, {"ok": False, "why": "rest", "left": math.ceil(rest.left)})
        except Full:
            return _reply(429, {"ok": False, "why": "full"})
        server.poke()                                           # 电脑上马上写出来，不等下一拍
        return _reply(200, {"ok": True, "code": row.code, "ticket": row.ticket, "left": LASTS_S})

    def _now(self, phone, query):
        server = self.server
        try:
            asked = parse_qs(query, max_num_fields=2)
            after = int(asked.get("after", ["-1"])[-1][:12])
        except ValueError:
            raise _Refuse(400, "bad|请求写得不对。") from None
        server.book.touch(phone.id)
        with self._seat(server.waiters):
            server.board.wait(after, time.monotonic() + server.wait_most, lambda: not server.stopping.is_set() and server.book.has(phone.id))
        if server.stopping.is_set():
            raise _Refuse(503, "off|「手机上看」关掉了。")
        if not server.book.has(phone.id):
            raise _Refuse(401, "unpaired|这台手机在电脑上删掉了。")
        number, state, age = server.board.look()
        return _reply(200, {"ok": True, "n": number, "age": round(age)} | ({"state": state} if number != after else {}))

    def _do(self, phone):
        order = order_of(self._json(BODY))
        if order is None:
            raise _Refuse(400, "bad|请求写得不对。")
        order = replace(order, who=phone.id)
        if order.do == "stop":                                  # 停下不排队
            done, text = self.server.act(order)
        else:
            with self._seat(self.server.workers):
                done, text = self.server.act(order)
        logger.info("手机「%s」点了 %s：%s", phone.name, order.do, "做了" if done else "没做")
        return _reply(200, {"ok": done, "text": text})

    def _say(self, code, body):
        self._give(*_reply(code, body))

    def _give(self, code, data, kind):
        try:
            self.send_response(code)
            for name, value in (("Content-Type", kind), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"), *HEADERS):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)
            if code >= 400:
                self._drain()
        except OSError:
            pass                                                # 对方先走了
        self.close_connection = True

    def send_error(self, code, message=None, explain=None):
        """标准库自己发现的错：请求行写坏了、OPTIONS 这类不认的。"""
        self._say(int(code), {"ok": False, "why": "bad", "text": "请求写得不对。"})


def _reply(code, body):
    return code, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace"), "application/json; charset=utf-8"


class Service(server_http.Service):
    """开着的服务。造出来就开着，用完 close()。只听给它的那一个地址。

    files 是 {网址: (内容, 是什么)}，开的时候就读进来了；act(Order) → (做了没有, 说什么)；picture(图的编号) → JPEG 或 None；poke() 叫界面马上看一眼。"""
    slow_s, wait_most = 10., 15.
    at_once, waiting, connections = 4, 16, 48

    def __init__(self, address, port, *, book, pairing, board, files, regions, act, picture, poke=lambda: None):
        self.book, self.pairing, self.board, self.files, self.regions = book, pairing, board, files, frozenset(regions)
        self.act, self.picture, self.poke, self.stopping, self.arriving = act, picture, poke, Event(), {}
        self._closed = False
        self.workers, self.waiters, self._lines = (BoundedSemaphore(n) for n in (self.at_once, self.waiting, self.connections))
        ThreadingHTTPServer.__init__(self, (address, port), _Handler)            # 不经过 server_http 那一层：它只听本机，还要写令牌文件
        self.address, self.port = self.server_address[:2]
        self.host = self.address if self.port == 80 else f"{self.address}:{self.port}"
        self.url = f"http://{self.host}/"
        self.hands = [Thread(target=self._serve, name="手机上看", daemon=True)]
        self.hands[0].start()

    def friend(self, ip) -> bool:
        """来的是不是家里的。只听本机的（测试、看样子用）只收本机的。"""
        return net.is_home(ip) if net.is_home(self.address) else ip == self.address

    def cut(self) -> None:
        """从这一刻起谁都不理，不等。端口还占着，要 close() 才放开。"""
        self.stopping.set()
        self.board.wake()                                       # 在等新样子的，马上回一句「关了」

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.cut()
        self.shutdown()
        self.server_close()
        for line in self.arriving.copy():                       # 连上来还没说完话的，直接挂断
            self._hang_up(line)
        for thread in self.hands:
            thread.join(5)
