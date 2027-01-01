"""本机 HTTP 服务：脚本和别的程序从这里用工具。只听 127.0.0.1，每次启动换令牌，网页发来的请求一律不收。

GET /tools 工具表，POST /call 用一个工具，GET /state 现在的状态，GET /events 刚发生的事（可以等到有事再回）。
每个请求用完就断开；多大、多慢、多少个同时来，都有上限。用法和例子见 docs/spec/channel.md。
"""
from __future__ import annotations

import json
import logging
import math
import os
import secrets
import socket
import time
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from threading import BoundedSemaphore, Event, Thread
from urllib.parse import parse_qs, unquote, urlsplit

import win32api
import win32security as w

from src.kibo.ai_control import DEFAULT_DIR, now, retry_busy, write_json
from src.kibo.channel import guard, tools

logger = logging.getLogger(__name__)
NOTE = Path("http") / "session.json"        # 客户端从这里知道地址和令牌
BODY = 64 * 1024
DOORS = {"/tools": "GET", "/state": "GET", "/events": "GET", "/call": "POST"}
SYSTEM, ADMINS, FULL = "S-1-5-18", "S-1-5-32-544", 0x1F01FF         # Windows 里系统、管理员的固定编号，和「完全控制」


class _Refuse(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


class _Handler(BaseHTTPRequestHandler):
    server_version, sys_version = "ok-kibo", ""

    def setup(self):
        self.timeout = self.server.slow_s
        super().setup()

    def finish(self):
        self.server.arriving.pop(self.request, None)
        super().finish()

    def do_GET(self):
        try:
            self._door()
            code, body = self._work(urlsplit(self.path))
        except _Refuse as why:
            code, body = why.code, {"ok": False, "text": str(why)}
        except Exception:
            logger.exception("本机服务出错")
            code, body = 500, {"ok": False, "text": "软件这边出错了，过一会儿再试。"}
        self._say(code, body)

    do_POST = do_GET

    def _door(self):
        """谁能进来。浏览器替网页发请求时会带 Origin；把域名改绑到本机的网页，Host 还是它自己的域名。"""
        self.server.arriving.pop(self.request, None)            # 请求头到齐了
        if self.headers.get("Origin") is not None or self.headers.get("Sec-Fetch-Site", "none") != "none":
            raise _Refuse(403, "不收网页发来的请求。")
        if self.headers.get("Host") not in self.server.hosts:
            raise _Refuse(403, "只收发给本机的请求。")
        given = (self.headers.get("Authorization") or "").encode("utf-8", "replace")
        if not secrets.compare_digest(given, f"Bearer {self.server.token}".encode()):
            raise _Refuse(401, "令牌不对。令牌在 user_data/ai_control/http/session.json，每次启动都会换。")
        path = urlsplit(self.path).path
        if path not in DOORS:
            raise _Refuse(404, f"没有这个地址。只有：{'、'.join(DOORS)}。")
        if self.command != DOORS[path]:
            raise _Refuse(405, f"{path} 要用 {DOORS[path]}。")

    def _work(self, url):
        channel, who = self.server.channel, self._who()
        try:
            query = {key: values[-1] for key, values in parse_qs(url.query, max_num_fields=10).items()}
        except ValueError:
            raise _Refuse(400, "地址后面的参数太多了。") from None
        if url.path == "/events":
            return self._events(channel, query, who)
        if url.path == "/call":
            name, args = self._read()
            tool = tools.find(name)
            with nullcontext() if tool and tool.name == guard.STOP else self._seat(self.server.workers):        # 停下不排队
                return 200, _short(channel.call(name, args, who))
        with self._seat(self.server.workers):
            if url.path == "/state":
                return self._state(channel, query.get("detail"), who)
            shape = {"openai": tools.openai, "mcp": tools.mcp}.get(query.get("format", "openai"))
            if shape is None:
                raise _Refuse(400, "format 只能填 openai 或 mcp。")
            try:
                return 200, {"ok": True, "intro": tools.INTRO, "tools": shape(channel.tools(query.get("group", "")))}
            except ValueError as error:
                raise _Refuse(400, str(error)) from None

    def _state(self, channel, detail, who):
        reply = channel.call("get_state", {} if detail == "完整" else {"detail": detail}, who)
        whole = channel.desk.live.state(ask=True) if detail == "完整" and reply.ok else None
        return 200, _short(reply) | ({"state": whole.full()} if whole else {})

    def _events(self, channel, query, who):
        after, wait = query.get("after", "0"), query.get("wait", "0")
        try:
            after, wait = int(after), float(wait)
        except ValueError:
            after = -1
        if after < 0 or not math.isfinite(wait) or wait < 0:
            raise _Refuse(400, "after 和 wait 要填数字，不能是负数。")
        live, until = channel.desk.live, time.monotonic() + min(wait, self.server.wait_most)
        with self._seat(self.server.waiters):
            rows = live.events(after) if live else []
            while live and not rows and not self.server.stopping.is_set() and (left := until - time.monotonic()) > 0:
                rows = live.events(after, min(left, .5))        # 一小段一小段地等，关服务时才走得开
        if rows and channel.audit:
            channel.audit.write(who, "recent_events", tools.TOOLS["recent_events"].title, {}, True, "found", f"送出 {len(rows)} 件", 0.)
        got = {"ok": True, "events": [{"id": number, **event.row()} for number, _, event in rows], "next": rows[-1][0] if rows else after}
        blind = not rows and not (live and live.state())        # 没在看游戏，和没事发生是两回事
        return 200, got | ({"ok": False, "text": "软件没有在看游戏，等也等不到。", "status": "no_live"} if blind else {})

    @contextmanager
    def _seat(self, seats):
        if not seats.acquire(blocking=False):
            raise _Refuse(503, "正忙，过一秒再试。")
        try:
            yield
        finally:
            seats.release()

    def _who(self):
        """谁在用，只记进账本。中文名字按网址的写法转码放在 X-Client 里。"""
        return unquote(self.headers.get("X-Client") or "") or (self.headers.get("User-Agent") or "").split("/")[0]

    def _json(self, most=BODY):
        """请求体里写的，不是 JSON 的是 None。手机网页的服务（phone/server.py）也用它。"""
        length = self.headers.get("Content-Length")
        if length is None or self.headers.get("Transfer-Encoding"):
            raise _Refuse(411, "要写明 Content-Length，不收分块的。")
        if not (length.isascii() and length.isdigit()):
            raise _Refuse(400, "Content-Length 要是一个数。")
        if len(length) > 9 or int(length) > most:
            raise _Refuse(413, f"太长了，最多 {most // 1024} KB。")
        data, need, until = b"", int(length), time.monotonic() + self.server.slow_s
        try:
            while len(data) < need:
                self.connection.settimeout(max(.01, until - time.monotonic()))      # 按总时间算，一个字节一个字节拖也没用
                piece = self.rfile.read1(need - len(data))
                if not piece:
                    raise _Refuse(400, "没传完就断了。")
                data += piece
        except TimeoutError:
            raise _Refuse(408, "传得太慢了。") from None
        try:
            return json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            return None

    def _read(self):
        """请求体 → (工具名, 参数)。模型接口返回的 tool_call 原样发来也认。"""
        body = self._json()
        if isinstance(body, dict) and isinstance(body.get("function"), dict):
            body = body["function"]
        if not isinstance(body, dict):
            raise _Refuse(400, '正文要写成 {"tool": "get_state", "args": {}} 这样，用 UTF-8。')
        return body.get("tool", body.get("name")), body.get("args", body.get("arguments"))

    def _say(self, code, body):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8", "replace")
        try:
            self.send_response(code)
            for name, value in (("Content-Type", "application/json; charset=utf-8"), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                                ("X-Content-Type-Options", "nosniff"), ("Connection", "close"), *([("Retry-After", "1")] if code == 503 else [])):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)
            if code >= 400:
                self._drain()
        except OSError:
            pass                                                # 对方先走了
        self.close_connection = True

    def _drain(self):
        """对方可能还在传。先说完话，收掉剩下的再断，不然它只看到「连接被重置」，不知道为什么。"""
        self.connection.shutdown(socket.SHUT_WR)
        until, left = time.monotonic() + 2., 1 << 20
        while left > 0 and (rest := until - time.monotonic()) > 0:
            self.connection.settimeout(rest)
            piece = self.connection.recv(65536)
            if not piece:
                return
            left -= len(piece)

    def send_error(self, code, message=None, explain=None):
        """标准库自己发现的错（请求行写坏了、方法不认识）也用同一种样子回。"""
        self._say(int(code), {"ok": False, "text": "请求写得不对，或者用了不支持的方法。"})

    def log_message(self, format, *args):
        pass                                                    # 标准库会写到控制台，这里都记在账本里


def _short(reply):
    return {"ok": reply.ok, "text": reply.text, "status": reply.status}


def _private(folder):
    """让这个文件夹只有当前用户、系统和管理员能进。每次开服务都重设一遍：软件整个拷到别处以后，权限会跟着那边走。

    用户自己要明写一条：软件多半是以管理员身份开的，文件夹算管理员的，他平常打开的 AI 客户端就读不到令牌。"""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        me = w.GetTokenInformation(w.OpenProcessToken(win32api.GetCurrentProcess(), w.TOKEN_QUERY), w.TokenUser)[0]
        rules = w.ACL()
        for who in (me, *map(w.ConvertStringSidToSid, (SYSTEM, ADMINS))):
            rules.AddAccessAllowedAceEx(w.ACL_REVISION, w.OBJECT_INHERIT_ACE | w.CONTAINER_INHERIT_ACE, FULL, who)
        w.SetNamedSecurityInfo(str(folder), w.SE_FILE_OBJECT, w.DACL_SECURITY_INFORMATION | w.PROTECTED_DACL_SECURITY_INFORMATION, None, None, rules, None)
    except w.error:
        logger.warning("没能设好令牌文件夹的权限：普通权限的客户端可能连不上，这台电脑的别的账户也可能读得到", exc_info=True)


class Service(ThreadingHTTPServer):
    """开着的服务。用 serve() 开，用完 close()。"""
    slow_s, wait_most, tick_s = 10., 25., 1.            # 一个请求最多花多久传完；等事件最多等多久；隔多久看一眼游戏
    at_once, waiting, connections = 4, 8, 32            # 同时最多：做几件、几个在等事件、几个连接
    daemon_threads, allow_reuse_address, request_queue_size = True, False, 32

    def __init__(self, channel, folder=DEFAULT_DIR, port=0):
        self.channel, self.token, self.stopping = channel, secrets.token_hex(32), Event()
        self.workers, self.waiters, self._lines = (BoundedSemaphore(n) for n in (self.at_once, self.waiting, self.connections))
        self.arriving = {}                                  # 请求头还没到齐的连接 → 什么时候来的
        super().__init__(("127.0.0.1", port), _Handler)
        self.port = self.server_address[1]
        self.hosts, self.url = (f"127.0.0.1:{self.port}", f"localhost:{self.port}"), f"http://127.0.0.1:{self.port}"
        self._note = Path(folder) / NOTE
        try:
            _private(self._note.parent)
            write_json(self._note, {"url": self.url, "token": self.token, "pid": os.getpid(), "started": now()})
        except OSError:
            self.server_close()
            raise
        self.hands = [Thread(target=work, name="AI 本机服务", daemon=True) for work in (self._serve, self._watch)]
        for thread in self.hands:
            thread.start()

    def _serve(self):
        self.serve_forever(poll_interval=.1)

    def _watch(self):
        """每秒看一眼，记下刚发生的事。没人来问也看，这样一问就有。"""
        while not self.stopping.wait(self.tick_s):
            if live := self.channel.desk.live:
                live.tick()

    def service_actions(self):
        """标准库每转一圈叫一次。请求头一个字节一个字节地拖、到点还没写完的，挂断。"""
        for line, since in self.arriving.copy().items():
            if time.monotonic() - since > self.slow_s:
                self._hang_up(line)

    def _hang_up(self, line):
        """挂断一个话还没说完的连接。返回 False 说明它刚好说完了，不动它。"""
        if self.arriving.pop(line, None) is None:
            return False
        try:
            socket.close(line.detach())         # Windows 上 shutdown 叫不醒正在等它说话的线程，要真的关掉
        except OSError:
            pass
        return True

    def _make_room(self):
        """连接满了，请话还没说完的里面最早那个让位。连上来不用令牌，不然光连着不说话的程序能把「停下」挡在外面。"""
        while waiting := self.arriving.copy():
            if self._hang_up(min(waiting, key=waiting.get)):
                return self._lines.acquire(timeout=.5)
        return False

    def close(self):
        if self.stopping.is_set():
            return
        self.stopping.set()
        self.shutdown()
        self.server_close()
        for thread in self.hands:
            thread.join(5)
        try:
            if json.loads(self._note.read_text(encoding="utf-8")).get("token") == self.token:      # 后开的服务写的，别替它删
                retry_busy(self._note.unlink)
        except (OSError, ValueError):
            pass

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)    # 免得别的程序也绑到这个端口上冒充
        TCPServer.server_bind(self)             # 不用 HTTPServer 那一层：它会去反查主机名，有的电脑要等好几秒
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        if not self._lines.acquire(blocking=False) and not self._make_room():
            self.shutdown_request(request)
            return
        self.arriving[request] = time.monotonic()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.arriving.pop(request, None)
            self._lines.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._lines.release()

    def handle_error(self, request, client_address):
        logger.debug("本机服务的一个连接断了", exc_info=True)


def serve(channel, folder=DEFAULT_DIR, port=0):
    """开服务，马上返回。port 不给就随机挑一个空的。"""
    return Service(channel, folder, port)
