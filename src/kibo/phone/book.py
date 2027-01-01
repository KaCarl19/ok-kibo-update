"""配过哪几台手机（Book，存在 configs/kibo_phones.json），和正在配的（Pairing，只在内存里）。约定见 docs/spec/phone.md「配对」。

钥匙只在配上的那一刻交出去一次，这里只留它的散列。两样都会被界面线程和服务的几条线程一起用，各有一把锁。
"""
from __future__ import annotations

from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from hashlib import sha256
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
from threading import RLock
import time

from src.kibo.ai_control import write_json
from src.kibo.records import BEIJING

logger = logging.getLogger(__name__)
PATH, VERSION = Path("configs") / "kibo_phones.json", 1
PORT = 8791                     # 头一回用这个端口。被占着就往后找，用上哪个记哪个
MOST_PHONES = 10
SEEN_S, KEEP_S = 25., 600.      # 这么久没来就不算正在看；上次来看的时刻，隔这么久才写一回盘
LASTS_S, REST_S = 60., 300.     # 6 位数管多久；连着没配成以后歇多久
TRIES, WAITING = 5, 3           # 要了几次都没配成就歇；同时最多几台在等
KINDS = (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "安卓手机"), ("Windows", "电脑"), ("Macintosh", "电脑"), ("Linux", "电脑"))


class Full(Exception):
    """满了：配过的太多，或者同时在等的太多。"""


class Resting(Exception):
    """连着几次没配成，歇着。left 是还要几秒。"""

    def __init__(self, left):
        super().__init__("歇着")
        self.left = left


def called(browser) -> str:
    """照浏览器报的认是哪种设备。只从上面几个词里挑，它写的别的一个字都不留。"""
    return next((name for word, name in KINDS if word in str(browser or "")), "别的设备")


def _now() -> str:
    return f"{datetime.now(BEIJING):%Y-%m-%d %H:%M}"


def _hash(key: str) -> str:
    return sha256(key.encode("utf-8", "replace")).hexdigest()


@dataclass(frozen=True)
class Phone:
    id: str
    name: str
    hash: str = field(repr=False)
    added: str = ""             # 哪天配的，北京时间
    seen: str = ""              # 上次什么时候来看的


class Book:
    """配过的手机，和开关开着没有。写不进去的配对不算数；要删的、要关的，写不进去也马上算数，还把盘上旧的那份删掉：宁可别的手机也要重新配，也不让删掉的那台回来。差在哪看 owed，再写一次叫 retry()。
    读不出来、坏了的，一台都不认。"""

    def __init__(self, path=PATH):
        self.path, self._lock = Path(path), RLock()
        self.on, self.port, self.address, self.phones = False, PORT, "", ()
        self._last, self._kept = {}, {}                 # 每台最近一次来是什么时候；最近一次写进盘的是什么时候
        self._failed, self._disk = False, (False, frozenset())                # 最后一次写进去没有；盘上写着开没开、有哪几台
        self._gone = False                              # 写不进去，旧的那份已经删了
        self._read()

    def _read(self) -> None:
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                raise ValueError("不是一份名单")
        except FileNotFoundError:
            return
        except OSError:
            self._disk = True, frozenset()                 # 盘上写着什么不知道，当是开着的
            logger.warning("配过的手机读不出来，先当没有", exc_info=True)
            return
        except ValueError:
            logger.warning("配过的手机那份文件坏了，先当没有，坏的留着")
            try:
                os.replace(self.path, self.path.with_name(f"{self.path.stem}.bad-{int(time.time())}.json"))
            except OSError:
                pass
            return
        self.on = saved.get("on") is True
        port, address, rows = saved.get("port"), saved.get("address"), saved.get("phones")
        self.port = port if type(port) is int and 1024 <= port <= 65535 else PORT
        self.address = address if isinstance(address, str) else ""
        names = Phone.__dataclass_fields__
        rows = rows if isinstance(rows, list) else []
        if all(isinstance(row, dict) and all(isinstance(row.get(name), str) for name in names) and re.fullmatch("[0-9a-f]{64}", row["hash"]) for row in rows):
            self.phones = tuple(Phone(**{name: row[name] for name in names}) for row in rows)[:MOST_PHONES]
        else:                                           # 有一行坏了，别的几行也信不过
            logger.warning("配过的手机那份名单里有坏的，一台都不认，要重新配")
        self._disk = self.on, frozenset(one.id for one in self.phones)

    def _save(self) -> None:
        self._failed = True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with suppress(OSError):
                self.path.chmod(stat.S_IREAD | stat.S_IWRITE)   # 被设成了只读的替换不掉，再试多少次都一样
            write_json(self.path, {"version": VERSION, "on": self.on, "port": self.port, "address": self.address, "phones": [asdict(one) for one in self.phones]})
        except OSError:
            if {"drop", "off"} & {*self.owed}:
                self._wipe()
            raise
        self._failed, self._gone, self._disk = False, False, (self.on, frozenset(one.id for one in self.phones))

    def _wipe(self) -> None:
        """删了、关了的写不进去：旧的那份不能留着，不然重开以后又作数。硬盘满了也删得掉；删不掉的（别的程序开着它）倒空，读到空的一样一台都不认。"""
        try:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                with self.path.open("r+b") as file:
                    file.truncate(0)
                    os.fsync(file.fileno())
        except OSError:
            logger.warning("「手机上看」旧的那份也去不掉，下次打开软件它还作数", exc_info=True)
            return
        logger.warning("「手机上看」写不进去，旧的那份删了，没写成以前重开的话，手机都要重新配")
        self._gone, self._disk = True, (False, frozenset())

    @property
    def owed(self) -> tuple:
        """没写进盘、下次打开软件和现在不一样的：drop 删了的又能连，off 关了的又自己打开，on 开了的又关着。gone 旧的那份已经删了：剩下的手机要重新配，开关也要重新开。"""
        if not self._failed:
            return ()
        if self._gone:
            return ("gone",) if self.on or self.phones else ()
        on, ids = self._disk
        return ("drop",) * bool(ids - {one.id for one in self.phones}) + ("off",) * (on and not self.on) + ("on",) * (self.on and not on)

    def retry(self) -> tuple:
        """再写一次。返回还差哪几样，空的是都写进去了。"""
        with self._lock:
            if self.owed:
                try:
                    self._save()
                except OSError:
                    logger.warning("「手机上看」还是没记下来", exc_info=True)
            return self.owed

    def put(self, **values) -> None:
        """记下 on、port、address。写不进去只是下次打开忘了，这次照用。"""
        with self._lock:
            if not self.owed and all(getattr(self, name) == value for name, value in values.items()):
                return
            for name, value in values.items():
                setattr(self, name, value)
            try:
                self._save()
            except OSError:
                logger.warning("「手机上看」的设置没记下来", exc_info=True)

    def add(self, name: str) -> str:
        """新配上一台，返回它的钥匙。没写进盘就不算，抛 OSError。"""
        key = secrets.token_urlsafe(32)
        with self._lock:
            if len(self.phones) >= MOST_PHONES:
                raise Full
            taken = {one.name for one in self.phones}
            name = next(one for one in (name, *(f"{name} {n}" for n in range(2, MOST_PHONES + 2))) if one not in taken)
            before, self.phones = self.phones, (*self.phones, Phone(secrets.token_hex(6), name, _hash(key), _now(), ""))
            try:
                self._save()
            except OSError:
                self.phones = before
                raise
        return key

    def find(self, key) -> Phone | None:
        if not isinstance(key, str) or not key:
            return None
        given, found = _hash(key), None
        for one in self.phones:                         # 每一台都比，不因为早对上了就早回话
            if hmac.compare_digest(given, one.hash):
                found = one
        return found

    def has(self, id: str) -> bool:
        return any(one.id == id for one in self.phones)

    def drop(self, id: str) -> bool:
        with self._lock:
            left = tuple(one for one in self.phones if one.id != id)
            if left == self.phones:
                return False
            self.phones = left
            self._last.pop(id, None)
            try:
                self._save()
            except OSError:
                logger.warning("删掉的那台手机没能记下来", exc_info=True)
        return True

    def touch(self, id: str) -> None:
        """它来看了一眼。"""
        with self._lock:
            now = self._last[id] = time.monotonic()
            if now - self._kept.get(id, float("-inf")) < KEEP_S or not self.has(id):
                return
            self._kept[id] = now
            self.phones = tuple(replace(one, seen=_now()) if one.id == id else one for one in self.phones)
            try:
                self._save()
            except OSError:
                logger.debug("上次来看的时刻没记下来", exc_info=True)

    def watching(self, id: str) -> bool:
        return time.monotonic() - self._last.get(id, float("-inf")) < SEEN_S


@dataclass
class Ask:
    """一台等着点头的手机。code 给人看，ticket 只有那台手机知道，拿它来取钥匙。"""
    id: str
    code: str
    name: str
    address: str
    until: float
    ticket: str = field(repr=False)
    said: bool | None = None            # 点了「就是这台」「不是」，还没点是 None


class Pairing:
    """make(名字) → 钥匙，在手机来取的那一刻才叫：点了头却没来取的，不留下一台没人用的。"""

    def __init__(self, make, clock=time.monotonic):
        self.make, self._clock, self._lock = make, clock, RLock()
        self._rows, self._tries, self._last = {}, 0, float("-inf")

    def _tidy(self) -> float:
        now = self._clock()
        self._rows = {id: row for id, row in self._rows.items() if now < row.until}
        if self._tries >= TRIES and now - self._last >= REST_S:
            self._tries = 0
        return now

    def ask(self, name: str, address: str) -> Ask:
        """手机要一个数。返回的那份里有 ticket，只交给它自己。"""
        with self._lock:
            now = self._tidy()
            if self._tries >= TRIES:
                raise Resting(self._last + REST_S - now)
            self._rows = {id: row for id, row in self._rows.items() if row.address != address}
            if len([row for row in self._rows.values() if row.said is None]) >= WAITING:
                raise Full
            used = {row.code for row in self._rows.values()}
            while (code := f"{secrets.randbelow(10 ** 6):06d}") in used:
                pass
            row = Ask(secrets.token_hex(6), code, name, address, now + LASTS_S, secrets.token_urlsafe(24))
            self._rows[row.id], self._tries, self._last = row, self._tries + 1, now
            return replace(row)

    def waiting(self) -> list:
        """等着点头的，先来的在前。"""
        with self._lock:
            self._tidy()
            return [replace(row) for row in self._rows.values() if row.said is None]

    def resting(self) -> float:
        """还要歇几秒，没在歇是 0。最后一次还等着点头的不算在歇。"""
        with self._lock:
            now = self._tidy()
            return self._last + REST_S - now if self._tries >= TRIES and not any(row.said is not False for row in self._rows.values()) else 0

    def approve(self, id: str) -> bool:
        return self._answer(id, True)

    def refuse(self, id: str) -> bool:
        return self._answer(id, False)

    def _answer(self, id: str, yes: bool) -> bool:
        with self._lock:
            now, row = self._tidy(), self._rows.get(id)
            if row is None or row.said is not None:
                return False
            row.said, row.until = yes, now + LASTS_S
            return True

    def collect(self, ticket) -> tuple:
        """那台手机来问：("wait"、"yes"、"no"、"old" 过期了或者没有这回事、"full"、"bad" 没存上, 钥匙)。钥匙只给一次。"""
        with self._lock:
            self._tidy()
            given = str(ticket or "").encode("utf-8", "replace")
            row = next((row for row in self._rows.values() if hmac.compare_digest(given, row.ticket.encode())), None)
            if row is None:
                return "old", ""
            if row.said is None:
                return "wait", ""
            del self._rows[row.id]
            if not row.said:
                return "no", ""
            try:
                key = self.make(row.name)
            except Full:
                return "full", ""
            except OSError:
                logger.warning("新配的手机没存下来", exc_info=True)
                return "bad", ""
            self._tries = 0
            return "yes", key

    def clear(self) -> None:
        with self._lock:
            self._rows, self._tries, self._last = {}, 0, float("-inf")
