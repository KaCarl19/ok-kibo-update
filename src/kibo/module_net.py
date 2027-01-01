"""单份清单或包。逐跳查网址，既限单次等待，也限整个请求。"""
from http.client import HTTPSConnection
from queue import Queue, Empty
from threading import Event, Thread
from time import monotonic
from urllib.parse import urljoin, urlsplit

from src.kibo import modules as m

IDLE, TOTAL = 10, 600


class Bad(m.Trouble):
    def __init__(self):
        super().__init__("没连上，等会儿再试。")


class Missing(Bad):
    pass


class Cancelled(m.Trouble):
    def __init__(self):
        super().__init__("已取消。")


def _read(url, limit, progress, stop, deadline):
    for _ in range(6):
        if stop() or monotonic() >= deadline:
            raise Bad()
        try:
            m._address(url)
        except (m.Trouble, ValueError):
            raise Bad() from None
        part = urlsplit(url)
        conn = HTTPSConnection(part.hostname, timeout=IDLE)
        try:
            target = (part.path or "/") + ("?" + part.query if part.query else "")
            conn.request("GET", target, headers={"User-Agent": "ok-kibo"})
            with conn.getresponse() as reply:
                if reply.status in (301, 302, 303, 307, 308):
                    where = reply.getheader("Location")
                    if not where or "\\" in where:
                        raise Bad()
                    url = urljoin(url, where)
                    continue
                if reply.status == 404:
                    raise Missing()
                if reply.status != 200 or int(reply.getheader("Content-Length") or 0) > limit:
                    raise Bad()
                data = bytearray()
                reported = 0.
                while not stop() and monotonic() < deadline:
                    chunk = reply.read1(min(65536, limit+1-len(data)))
                    if not chunk:
                        return bytes(data)
                    data.extend(chunk)
                    if len(data) > limit:
                        raise Bad()
                    if progress and not stop() and (monotonic()-reported >= .1 or len(data) == limit):
                        progress(len(data))
                        reported = monotonic()
                raise Bad()
        finally:
            conn.close()
    raise Bad()


def fetch(url: str, limit: int, *, progress=None, stop=None, total=None) -> bytes:
    # 系统查域名、服务器慢慢发响应头都可能超过套接字的等待时间。到点就丢掉答复。
    if stop and stop():
        raise Cancelled()
    if not 0 < limit <= m.MAX_ARCHIVE:
        raise Bad()
    deadline, ended, result = monotonic()+(TOTAL if total is None else total), Event(), Queue()

    def read():
        try:
            result.put(_read(url, limit, progress, ended.is_set, deadline))
        except Bad as exc:
            result.put(exc)
        except Exception:
            result.put(Bad())

    Thread(target=read, name="kibo-https", daemon=True).start()
    try:
        while (left := deadline-monotonic()) > 0:
            if stop and stop():
                raise Cancelled()
            try:
                got = result.get(timeout=min(.15, left))
            except Empty:
                continue
            if isinstance(got, Bad):
                raise got
            return got
        raise Bad()
    finally:
        ended.set()
