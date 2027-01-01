"""参加「大家的统计」：哪天看过哪些刷新点、出过哪几只，匿名传给软件作者自己的服务器；和大家的次数怎么算成概率。

ADDRESS 空着时这件事不存在：不攒、不排队，界面上也没有。用户没点头时一个请求都不发，也不造编号，连大家的汇总都不去要。
包里只有 stats_local.observations 那几列加一个随机编号。check 在装包时、马上要发时各查一遍，有一格不对就整包不发。
这里只管攒、排、发、删和算，不碰界面。真往外发的只有 web 造出来的那个函数，由界面传进来。约定见 docs/spec/stats-cloud.md。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import partial
from itertools import pairwise
import json
import logging
import math
from pathlib import Path
import re
import secrets
from threading import RLock
import time

from src.kibo import consent, farm_tally, game_version, scan_range, servers, snap, stats_local as stats, swept
from src.kibo.ai_control import write_json
from src.kibo.game_launcher import heard, playing
from src.kibo.records import BEIJING

ADDRESS = "https://stats.kacarl.com"                     # 收的那边的网址。1.1.2 起发布时也留着；清空就全停，一个请求都不发
KIND, SCHEMA = "upload_found", 1                    # 在 consent 里的编号；包的格式是第几版
FARM_KIND, FARM_SCHEMA, FARM = "upload_farm", 1, "/v1/farm"
FARM_BYTES = 8192
PATH = swept.USER / "stats_queue.json"
UNSET = "0" * 32                # 没点头以前给人看样子时，编号先写它
POINTS, FOUND, BODY = 1000, 200, 40_000             # 一张图最多几个刷新点、几只，一包最多多少字节。和 cloud/stats/worker.js 一样，测试会对
KEEP_DAYS = 30                  # 那边只收最近这么多天的；传过的原文也留这么多份
SETTLE_S = 2 * 3600             # 过了凌晨 4 点再等这么久才装前一天的：跨 4 点的那趟要先跑完、核对完
FIRST_S, MOST_S = 900, 86400    # 没传上过一刻钟再试，每次翻倍，最多隔一天
PACKET, FORGET, SUMMARY = "/v1/packet", "/v1/forget", "/v1/summary"
MOST_BYTES = 1 << 20            # 回话最多收这么多
DROPPED = ("bad", "old", "big")                     # 那边说这几样的，再发多少遍也不收
TOMORROW = ("enough", "full", "closed")             # 今天收够了、停收了：明天再说
EMPTY = {"farm_since": "", "farm_start": "", "install": "", "since": "", "queue": [], "sent": [], "erase": [], "wrong": {}, "abroad": "", "tries": 0, "next": 0., "why": ""}
TRUST = stats.ENOUGH            # 刷新表当成先见过这么多只。和「不到 5 只不下结论」是同一个数：看到的还没这么多时，更信表
FAR = 3.                        # 和表里差出这么多倍，先不信
STEPS = .0025, .005, .01, .02   # 网页的颜色在哪几个机会上换一档
LOW = STEPS[0]                  # 一只没出过的，机会最多也低到这里，才算看够了；不然说不准
logger = logging.getLogger(__name__)


class Leak(ValueError):
    """包里有不该有的东西，或者样子不对。写的话会进日志，不带那个值。"""


class Stopped(Exception):
    """真要写出去的那一刻，用户已经收回同意了。一个字都没发。"""


def opened() -> bool:
    """有没有「参加统计」这回事。"""
    return bool(ADDRESS)


def chart() -> str:
    """给所有人看的概率图，就是那个网址的首页。网址空着是空的。由用户自己的浏览器打开，这里不去要。"""
    return f"{ADDRESS}/" if ADDRESS else ""


# ---- 包 ----
def pack(rows, install):
    """observations 给的一天 → 一包。没有可传的是 None。"""
    if not rows:
        return None
    maps = {}
    for _version, _day, region, point, kind, looks in rows:
        one = maps.setdefault(region, {"looked": [], "found": []})
        if looks and one["looked"][-1:] != [point]:
            one["looked"].append(point)
        if kind:
            one["found"].append([point, kind, looks])
    packet = {"schema": SCHEMA, "install": install, "version": rows[0][0], "day": rows[0][1], "maps": maps}
    check(packet)
    if rows_of(packet) != rows:
        raise Leak("拆开来和原来的不一样，可能是两天的混在一起了")
    return packet


def rows_of(packet):
    """一包拆回 observations 那几列。"""
    rows = []
    for region, one in packet["maps"].items():
        kinds = {}
        for point, kind, looks in one["found"]:
            kinds.setdefault(point, []).append((kind, looks))
        for point in sorted({*one["looked"], *kinds}):
            rows += [(packet["version"], packet["day"], region, point, kind, looks) for kind, looks in kinds.get(point, [("", 1)])]
    return rows


def check(packet):
    """包里有没有不该有的东西：多一样、少一样、有一格不是约定的样子，都抛 Leak，整包不发。

    没有一格能写自己的字，所以名字、UID、时刻、坐标、路径、电脑名都混不进来。"""
    def need(ok, what):
        if not ok:
            raise Leak(what)
    whole = lambda value: type(value) is int            # 真假也是数，混进来看着像编号 1
    need(type(packet) is dict and packet.keys() == {"schema", "install", "version", "day", "maps"}, "多了或少了一样")
    need(whole(packet["schema"]) and packet["schema"] == SCHEMA, "格式的版本不对")
    need(all(type(packet[name]) is str for name in ("install", "version", "day")), "该是字的不是字")
    need(re.fullmatch("[0-9a-f]{32}", packet["install"]), "编号不是随机数的样子")
    need(type(packet["maps"]) is dict and packet["maps"], "一张图都没有")
    for one in packet["maps"].values():
        need(type(one) is dict and one.keys() == {"looked", "found"} and type(one["looked"]) is list and type(one["found"]) is list, "一张图里多了或少了一样")
        looked, found = one["looked"], one["found"]
        need(looked or found, "有一张图是空的")
        need(len(looked) <= POINTS and len(found) <= FOUND, "太多了")
        need(all(map(whole, looked)) and all(a < b for a, b in pairwise(looked)), "刷新点没排好，或者重了")
        need(all(type(row) is list and len(row) == 3 and whole(row[0]) and type(row[1]) is str and row[1] and whole(row[2]) for row in found), "出过的那几只写得不对")
        need(all((point in looked) == (looks == 1) for point, _kind, looks in found), "看没看过，两处说的不一样")
        need(len({(point, kind) for point, kind, _looks in found}) == len(found), "同一只写了两遍")
    try:
        stats.check(rows_of(packet))
    except ValueError as error:
        raise Leak(str(error)) from None
    try:
        date.fromisoformat(packet["day"])
    except ValueError:
        raise Leak("没有这一天") from None
    need(len(wire(packet).encode()) <= BODY, "太大了")


def wire(packet) -> str:
    """发出去的原文，一个字不差。给用户看的也是它。"""
    return json.dumps(packet, ensure_ascii=False, separators=(",", ":"))


def sample(days):
    """点头以前给人看的：最近那天真的会传什么。没有可看的是 None。"""
    for day in sorted({one.day for one in days}, reverse=True):
        if (packet := pack(stats.observations([one for one in days if one.day == day]), UNSET)) is not None:
            return packet
    return None


def gather(first, last, wrong=frozenset()):
    """从哪天到哪天的本机记录，stats_local.Day 的列表。wrong 是看错了的那几只（标记编号），不算。要读盘，放后台。"""
    from src.kibo.records import RecordBook
    return stats.history([one for one in RecordBook().all() if one.mark_id not in wrong], since=first, until=last)


def farm_chart():
    return f"{ADDRESS}/farm.html" if ADDRESS else ""


def farm_version():
    return next((table.version for region in snap.REGIONS.values() if (table := snap.table_for(region))), "")


def check_farm(packet):
    """两头分别查一遍。整包查完才准发，报错不带上里面的值。"""
    def need(ok):
        if not ok:
            raise Leak("群落这份有一格不对")

    def number(value, end):
        return type(value) is int and 0 <= value <= end

    need(type(packet) is dict and packet.keys() == {"schema", "install", "version", "day", "farm"})
    need(type(packet["schema"]) is int and packet["schema"] == FARM_SCHEMA)
    for key, pattern in (("install", "[0-9a-f]{32}"), ("version", "[0-9]{1,8}"), ("day", "[0-9]{4}-[0-9]{2}-[0-9]{2}")):
        need(type(packet[key]) is str and re.fullmatch(pattern, packet[key]))
    need(packet["install"] != UNSET)
    try:
        date.fromisoformat(packet["day"])
    except ValueError:
        raise Leak("没有这一天") from None
    need(type(packet["farm"]) is list and 1 <= len(packet["farm"]) <= 60)
    codes, kills, hits = set(), 0, 0
    for row in packet["farm"]:
        need(type(row) is list and len(row) == 4)
        code, again, first, found = row
        need(type(code) is str and code in farm_tally.PUBLIC and code not in codes)
        codes.add(code)
        need(number(again, 6000) and number(first, 6000) and type(found) is list and (again or first or found))
        kills += again + first
        hits += len(found)
        need(kills <= 6000 and hits <= 40)
        for one in found:
            need(type(one) is list and len(one) == 4)
            gap, kind, opened_, batch = one
            need(number(gap, 200000) and kind in farm_tally.TYPES and number(opened_, 1) and batch in farm_tally.BATCHES)
            need(batch == "again" or gap == opened_ == 0)
    need(len(wire(packet).encode()) <= FARM_BYTES)


def pack_farm(day, rows, install, version):
    if not rows:
        return None
    packet = dict(schema=FARM_SCHEMA, day=day, farm=rows, version=version, install=install)
    check_farm(packet)
    return packet


def farm_packets(path, install, version, *, start, first, today, wrong=(), abroad=""):
    """从 first 到 today 前一天，一天一包，要读盘。间隔从 start 那天数起。真传的和给人看的都从这里来，才会一个字不差。"""
    report, packets = farm_tally.history(path, wrong, upload=True, since=start, until=_back(today, 1), exclude=abroad), []
    for day, rows in report.days.items():
        if day >= first:
            try:
                packets.append(pack_farm(day, [row for row in rows if row[0] in farm_tally.PUBLIC], install, version))
            except Leak as error:
                logger.warning("大家的统计：%s 的群落记录不能传，%s", day, error)
    return [one for one in packets if one is not None]


def farm_rows(packet):
    check_farm(packet)
    return packet["farm"]


# ---- 往外发 ----
def web(address, seconds=30.):
    """造一个真往外发的函数：send(路径, 正文, 问一声还发不发) → (状态码, 回话)。连不上、太慢、话没说完都抛 OSError。

    连接用问 AI 那边同一条：走系统代理、核对证书、能掐断。只认加密的网址，不跟着对方转到别处去，不多带一个字。"""
    from http.client import HTTPException
    from threading import Timer
    from urllib.parse import urlsplit
    from src.kibo.ai.providers import _Line
    spot = urlsplit(address)
    if not spot.hostname or spot.username is not None or spot.scheme != "https" and (spot.scheme, spot.hostname) != ("http", "127.0.0.1"):
        raise ValueError("收的那边只能是 https 开头的网址")

    def send(path, body, still):
        line = _Line(spot, seconds)
        bell = Timer(seconds, line.cut)                 # 一个字一个字地拖，也到点就掐
        bell.daemon = True
        bell.start()
        try:
            line.connect()
            if not still():                             # 连上可能要好几秒，这期间收回的也算
                raise Stopped
            line.request("POST" if body else "GET", spot.path.rstrip("/") + path, body.encode("utf-8") if body else None,
                         {"Content-Type": "application/json", "User-Agent": "ok-kibo", "Connection": "close"})
            with line.getresponse() as answer:
                data = answer.read(MOST_BYTES + 1)
                if line.off or answer.length or len(data) > MOST_BYTES:
                    raise OSError("话没说完，或者太长")
                return answer.status, data.decode("utf-8", "replace")
        except (ValueError, HTTPException) as error:
            raise OSError(type(error).__name__) from None
        finally:
            bell.cancel()
            line.hang_up()
    return send


# ---- 攒、排、发、删 ----
@dataclass(frozen=True)
class State:
    """现在怎样，给界面看的。"""
    on: bool = False                    # 正在参加
    install: str = ""                   # 现在用的编号
    queued: tuple = ()                  # 排着队的是哪几天
    sent: int = 0                       # 传过几天，和最近一天是哪天
    last: str = ""
    why: str = ""                       # 上次为什么没传上：offline 连不上，odd 回的话看不懂，其余是那边说的
    refused: str = ""                   # 最近一天的那边不收，为什么
    next: float = 0.                    # 什么时候再试
    erasing: bool = False               # 请那边删，还没删成
    farm: bool = False


@dataclass(frozen=True)
class Sent:
    day: str
    points: int                         # 看过几个刷新点
    found: int
    text: str                           # 发出去的原文，太早的只剩上面几样
    why: str = ""                       # 那边没收的话，为什么
    farm: bool = False


def last_abroad() -> str:
    """最近一次真的在玩外服是哪个游戏日，没有过是空串。只是设置、记录上还写着外服的不算。"""
    at = time.time() if (proof := heard()) and proof.lang in servers.NAMES else game_version.abroad_at()
    return swept.game_day(datetime.fromtimestamp(at, BEIJING)) if at else ""


class Share:
    """全软件一份。界面线程和后台线程都能叫，等网络、读盘时不占着锁。

    send 是真往外发的那个函数（web 造的），测试给假的。agreed 每发一次都现问，收回马上生效。
    abroad 是现在玩的是不是外服：包里没有「哪个服」这一格，混在一起就分不开了，所以在外服的时候一包都不发。
    met 是最近一次真的在玩外服的那天，那天连同以前还没装的都不装。"""

    def __init__(self, send, path=PATH, agreed=lambda: consent.given(KIND), clock=time.time, abroad=lambda: playing() in servers.NAMES, met=last_abroad, farm_agreed=lambda: consent.given(FARM_KIND)):
        self.farm_agreed = farm_agreed
        self.send, self.path, self.agreed, self.clock, self.abroad, self.met = send, Path(path), agreed, clock, abroad, met
        self.lock, self._rest, self._shut = RLock(), 0., False
        self.book = self._load()

    # ---- 界面每一拍都叫的，要快 ----
    def tidy(self) -> None:
        """和同意对一遍：点过头的开始攒；收回了的，不管在哪里收回的，排着队的马上清空。"""
        on, farming = self.agreed(), self.farm_agreed()
        today = self._day()
        away = min(self.met(), today) if on or farming else ""
        with self.lock:
            book = self.book
            changed = book["abroad"] < away
            book["abroad"] = max(book["abroad"], away)
            for key, enabled in (("since", on), ("farm_since", farming)):
                if enabled == bool(book[key]) and book[key] <= today:
                    continue
                changed = True
                book[key] = today if enabled else ""
                if key == "farm_since":
                    book["farm_start"] = book[key]
                if enabled:
                    book["install"] = book["install"] or secrets.token_hex(16)
                else:
                    book["queue"] = [p for p in book["queue"] if ("farm" in p) != (key == "farm_since")]
            if changed:
                if not (on or farming):
                    book["wrong"] = {}
                self._calm()

    def due(self) -> bool:
        """现在有没有要放到后台去做的。"""
        with self.lock:
            book = self.book
            return self.clock() >= self._rest and (bool(book["erase"] or book["queue"]) and not self._waiting() or any("" < book[key] < self._today() for key in ("since", "farm_since")))

    def wrong(self, day, ids) -> None:
        """今天哪几只是看错了的（标记编号）。过了凌晨 4 点标记就清空了，所以当天先记下来，装包时不带它们。"""
        with self.lock:
            if (self.book["since"] or self.book["farm_since"]) and self.book["wrong"].get(day, []) != sorted(ids):
                self.book["wrong"][day] = sorted(ids)
                self._save()

    def state(self) -> State:
        with self.lock:
            book, taken = self.book, {one["day"] for one in self.book["sent"] if not one["why"]}
            queued = tuple(dict.fromkeys(one["day"] for one in book["queue"]))
            latest = max(self.book["sent"], key=lambda one: one["day"], default={"why": ""})
            return State(bool(book["since"]), book["install"], queued, len(taken), max(taken, default=""),
                         book["why"], latest["why"], book["next"], bool(book["erase"]), bool(book["farm_since"]))

    def sent(self) -> list:
        """传过的，新的在前。那边没收的也在里面，写着为什么。"""
        with self.lock:
            return [Sent(one["day"], one["points"], one["found"], one["text"], one["why"], one.get("farm", False)) for one in sorted(self.book["sent"], key=lambda one: one["day"], reverse=True)]

    # ---- 用户点的 ----
    def forget(self) -> None:
        """传过的全部请那边删掉。连不上就记着，以后接着请，直到删成。还在参加的，换个编号从今天接着来：那边不再认原来的了。"""
        with self.lock:
            book = self.book
            ids = {one["install"] for one in (*book["sent"], *book["queue"])}         # 排着队的里，可能有到了却没等到回话的
            on = bool(book["since"] or book["farm_since"])
            for key in ("since", "farm_since", "farm_start"):
                if book[key]:
                    book[key] = self._day()
            book.update(erase=sorted({*book["erase"], *ids}), queue=[], install=secrets.token_hex(16) if on else "")
            self._calm()

    def renew(self) -> None:
        """换一个编号，以后传的和以前的对不到一起。排着队的不改：可能有一份已经到了，换了编号再发就算成两个人的。以前的编号还记着，删的时候一起删。"""
        with self.lock:
            self.book["install"] = secrets.token_hex(16)
            self._save()

    # ---- 放后台的 ----
    def work(self, gather=gather) -> None:
        """装包、删、发，一次做完。中途出了错，过一刻钟再来，不会每一拍都撞一次。"""
        if not (self.book["since"] or self.book["farm_since"] or self.book["erase"]):
            return
        self._rest = self.clock() + FIRST_S
        with self.lock:
            kept = self._save()                         # 编号没存下来就别发：发出去了却不记得是哪个编号，用户就删不掉了
        if kept:
            try:
                try:
                    farm_ok = self._collect_farm()
                except Exception:                       # 群落那份读不出来，扫图的照常装、照常传
                    logger.warning("大家的统计：群落那份这回没装成，过会儿再来", exc_info=True)
                    farm_ok = False
                if self._collect(gather) and farm_ok:
                    self._rest = 0.
            finally:                                    # 数不出来也不能连累「删掉」
                self._flush()

    def _collect_farm(self):
        with self.lock:
            book = self.book
            first, today, start = book["farm_since"], self._today(), book["farm_start"]
            install, abroad = book["install"], book["abroad"]
            wrong = {mark for ids in book["wrong"].values() for mark in ids}
        if not "" < first < today or not self.farm_agreed():
            return True
        version = farm_version()
        if not version or self.abroad():
            return False
        packets = farm_packets(self.path.with_name("farm_tally.json"), install, version, start=start or first, first=max(first, _back(today, KEEP_DAYS)),
                               today=today, wrong=wrong, abroad=abroad)
        with self.lock:
            if (book["farm_since"], book["install"], book["abroad"]) == (first, install, abroad) and self.farm_agreed():
                book["queue"].extend(packets)
                book["farm_since"] = today
                if not book["since"]:
                    book["wrong"] = {d: ids for d, ids in book["wrong"].items() if d >= today}
                return self._save()
        return False

    def farm_sample(self):
        """给人看的：最近过完的那天真会传的那一包，编号先用 1 顶着。正在参加的，间隔和真传的一样从点头那天数起；
        没点头的，照点头在那天算，更早的从来不传。没有是 None。要读盘，放后台。"""
        with self.lock:
            start, abroad, today = self.book["farm_start"], self.book["abroad"], self._today()
            wrong = {mark for ids in self.book["wrong"].values() for mark in ids}
        path, version = self.path.with_name("farm_tally.json"), farm_version()
        if not version:
            return None
        ask = partial(farm_packets, path, "1" * 32, version, today=today, wrong=wrong, abroad=abroad)
        if start:
            return next(reversed(ask(start=start, first=start)), None)
        days = [one["day"] for one in ask(start="", first=_back(today, KEEP_DAYS))]
        return next(iter(ask(start=days[-1], first=days[-1])), None) if days else None

    def _collect(self, gather) -> bool:
        """过完了的日子装成包排上。返回 False 是现在装不了，过会儿再来。"""
        with self.lock:
            first, today, wrong = self.book["since"], self._today(), {id for ids in self.book["wrong"].values() for id in ids}
        if not "" < first < today:
            return True
        if scan_range.metres() > scan_range.sure():
            return False                                # 他把扫描范围填得比游戏的大，或者是自己跑图看出来的、还没有准数：没看到的也算成看过了，不能拿去弄脏大家的数。改回来、准数到了再装
        if not any(snap.table_for(region) for region in snap.REGIONS.values()):
            return False                                # 资料包正在重建。当成没跑过图的话，那几天就丢了
        days, packets = gather(max(first, _back(today, KEEP_DAYS)), _back(today, 1), wrong), []
        for day in sorted({one.day for one in days if one.day > self.book["abroad"]}):
            try:
                packets.append(pack(stats.observations([one for one in days if one.day == day]), UNSET))
            except Leak as error:
                logger.error("大家的统计：%s 的包不对，没有要：%s", day, error)
        if scan_range.metres() > scan_range.sure():
            return False                                # 数到一半他改大了：后面几天照大的数的，这一回不要
        with self.lock:
            if self.book["since"] == first:             # 数的时候用户可能已经关掉了
                self.book["queue"] += [{**one, "install": self.book["install"]} for one in packets if one is not None]
                self.book.update(since=today, wrong={day: ids for day, ids in self.book["wrong"].items() if day >= today})
                self._save()
        return True

    def _flush(self) -> None:
        """到点的一个一个来：先删，再发，旧的在前。"""
        while (job := self._next()) is not None:
            path, body = job
            try:
                status, text = self.send(path, wire(body), (lambda: True) if path == FORGET else lambda: self._may_send(path))
            except Stopped:
                return
            except OSError as error:
                logger.info("大家的统计：没连上，%s", type(error).__name__)
                status, text = 0, ""
            if not self._settle(path, body, status, _reply(text)):
                return

    def _next(self):
        """下一个该发的：(路径, 正文)。没有、没到时候、没点头都是 None。"""
        with self.lock:
            book = self.book
            if self._waiting():
                return None
            if book["erase"]:
                return FORGET, {"schema": SCHEMA, "install": book["erase"][0]}
            while book["queue"]:
                packet = book["queue"][0]
                path = FARM if isinstance(packet, dict) and "farm" in packet else PACKET
                if not self._may_send(path):
                    return None
                try:
                    (check_farm if path == FARM else check)(packet)
                    if _back(self._today(), KEEP_DAYS) <= packet["day"] < self._today():
                        return path, packet
                except Leak as error:                   # 文件被人改过，或者是更早的软件排的
                    logger.error("大家的统计：排着队的有一包不对，扔掉了：%s", error)
                del book["queue"][0]
            return None

    def _settle(self, path, body, status, reply) -> bool:
        """那边怎么说就怎么办。返回能不能接着发下一个。"""
        with self.lock:
            book, install, why = self.book, body["install"], reply.get("why")
            if status == 200 and reply.get("ok") is True:
                if path == FORGET:
                    book.update(erase=[one for one in book["erase"] if one != install], sent=[one for one in book["sent"] if one["install"] != install])
                else:                                   # 发到一半用户关掉的也记：那一份已经在那边了
                    self._note(body)
            elif path in (PACKET, FARM) and why == "gone":       # 这个编号在那边已经删掉了
                book["queue"] = [one for one in book["queue"] if one["install"] != install]
                if book["install"] == install:
                    book["install"] = secrets.token_hex(16)
            elif path in (PACKET, FARM) and why in DROPPED:
                self._note(body, why)
            else:
                wait = MOST_S if why in TOMORROW else min(FIRST_S * 2 ** book["tries"], MOST_S)
                book.update(tries=book["tries"] + 1, next=self.clock() + wait, why=why if type(why) is str and why else "odd" if status else "offline")
                self._save()
                return False
            book["queue"] = [one for one in book["queue"] if one is not body]
            return self._calm()

    def _note(self, packet, why="") -> None:
        """记进传过的。why 是那边为什么没收。"""
        if "farm" in packet:
            points = sum(a + b for _, a, b, _ in packet["farm"])
            found = sum(len(row[3]) for row in packet["farm"])
        else:
            maps = packet["maps"].values()
            points, found = sum(len(one["looked"]) for one in maps), sum(len(one["found"]) for one in maps)
        self.book["sent"].append({"day": packet["day"], "install": packet["install"], "points": points, "farm": "farm" in packet,
                                  "found": found, "text": wire(packet), "why": why})
        for farm in (True, False):                      # 两份各留这么多天
            for one in [one for one in self.book["sent"] if one.get("farm", False) is farm][:-KEEP_DAYS]:
                one["text"] = ""

    def everyone(self, version):
        """向那边要大家的汇总，要等网络。没点头不要。没有、看不懂是 None，连不上抛 OSError。"""
        if not self.agreed():
            return None
        try:
            status, text = self.send(f"{SUMMARY}?version={version}", "", self.agreed)
        except Stopped:
            return None
        return read_summary(text, version) if status == 200 else None

    # ---- 里面用的 ----
    def _may_send(self, path=PACKET) -> bool:
        return (self.farm_agreed() if path == FARM else self.agreed()) and not self.abroad()

    def _day(self) -> str:
        """现在的游戏日。"""
        return swept.game_day(datetime.fromtimestamp(self.clock(), BEIJING))

    def _today(self) -> str:
        """过完的日子算到哪天为止：换天以后要再等一会儿。"""
        return swept.game_day(datetime.fromtimestamp(self.clock() - SETTLE_S, BEIJING))

    def _waiting(self) -> bool:
        """没到再试的时候。隔得比一天还久的是电脑的钟往回拨过，不等。"""
        return self.clock() < self.book["next"] <= self.clock() + MOST_S

    def _calm(self) -> bool:
        self.book.update(tries=0, next=0., why="")
        return self._save()

    def _load(self) -> dict:
        fresh = json.loads(json.dumps(EMPTY))
        try:
            saved = json.loads(self.path.read_text("utf-8"))
            if saved.pop("schema") != SCHEMA or any(type(saved.get(key, value)) is not type(value) for key, value in fresh.items()):
                raise ValueError("不是这个软件写的样子")
            return {**fresh, **{key: saved[key] for key in fresh if key in saved}}
        except FileNotFoundError:
            pass
        except OSError as error:                        # 多半是别的程序正开着，里面是好的：这次不动它，也什么都不发
            self._shut = True
            logger.warning("大家的统计：排队的文件这会儿打不开，%s", type(error).__name__)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            logger.warning("大家的统计：排队的文件坏了，收到一边，%s", type(error).__name__)
            try:
                self.path.replace(self.path.with_name(f"{self.path.stem}.broken-{datetime.now(BEIJING):%Y%m%d-%H%M%S-%f}.json"))
            except OSError:
                self._shut = True
        return fresh

    def _save(self) -> bool:
        if self._shut:
            return False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_json(self.path, {"schema": SCHEMA, **self.book})
            return True
        except OSError as error:
            logger.warning("大家的统计：排队的文件没存上，%s", type(error).__name__)
            return False


def _back(day, count) -> str:
    return (date.fromisoformat(day) - timedelta(days=count)).isoformat()


def _reply(text) -> dict:
    """那边的回话。连上了别人家的登录网页时，状态也是 200，所以要看里面写的。"""
    try:
        got = json.loads(text)
    except ValueError:
        return {}
    return got if type(got) is dict else {}


# ---- 算成概率：服务器只数次数，不放刷新表，该出几只、够不够下结论都在本机算 ----
def edge(count, z) -> float:
    """看到 count 只时，真正的平均数往一头最多到哪：z 是负的给少的一头，正的给多的一头。伽马分布的近似式，5 只以上差不到 1%。"""
    return count * max(0., 1 - 1 / (9 * count) + z / (3 * math.sqrt(count))) ** 3 if count > 0 else 0.


def odds(looks, found) -> tuple:
    """看一次出一只的机会，多半在哪两个数之间。和网页（cloud/stats/web/map.js 的 count）是同一个算法，测试会对。"""
    return edge(found, -1.96) / looks, min(1., edge(found + 1, 1.96) / looks)


def wide(low, high) -> bool:
    """出过几只了，可少的一头和多的一头在网页上差到三档：还是说不准。和 map.js 的 doubt 是同一条。"""
    return sum(low < step <= high for step in STEPS) > 2


def percent(value) -> str:
    """机会写成百分之几。和网页的 percent 写法一样。"""
    part = value * 100
    return "不到 0.01%" if part < .01 else f"{math.floor(part + .5) if part >= 10 else float(f'{part:.2g}'):g}%"


def weigh(found, expect) -> tuple:
    """真正出的是表里的几倍：(少的一头, 平均, 多的一头)，95% 把握。刷新表当成先见过 TRUST 只、正好出了 TRUST 只。"""
    count, usual = TRUST + found, TRUST + expect
    return edge(count, -1.96) / usual, count / usual, edge(count, 1.96) / usual


@dataclass
class Guess:
    """一处的账。looks 看过几次；found 出过几只，expect 按刷新表该出几只；kinds 认出了类型的各几只，usual 是同样这么多只按表该各有几只。"""
    looks: int = 0
    found: float = 0.
    expect: float = 0.
    kinds: Counter = field(default_factory=Counter)
    usual: Counter = field(default_factory=Counter)

    def times(self, kind=""):
        """weigh 那三个数。给了类型就只看那一种。看得还不够是 None，要说「数据不足」。"""
        found, expect = (self.kinds[kind], self.usual[kind]) if kind else (self.found, self.expect)
        return weigh(found, expect) if max(found, expect) >= stats.ENOUGH and expect > 0 else None

    def verdict(self, kind="") -> str:
        """same 和表里对得上，many 多，few 少，odd 差得太多先别信，空的是数据不足。"""
        if (got := self.times(kind)) is None:
            return ""
        low, mean, high = got
        return "odd" if not 1 / FAR < mean < FAR else "many" if low > 1 else "few" if high < 1 else "same"


def estimate(summary, by="刷新点") -> dict:
    """次数 × 本机的刷新表 → {哪一处: Guess}。summary 是 mine 或 read_summary 给的。

    by「刷新点」的键是 (图, 编号)，「图」是图的代号，「奇波」是名字。一个点会出好几种奇波时，不知道出的是哪种，按表里各占多少分。
    本机没有这一版资料、资料里没有的编号都不算：别人乱报的编号也就进不来。"""
    found, split = {}, _split()
    for region, rows in summary["maps"].items():
        table = snap.table_for(region)
        if table is None or table.version != summary["version"]:
            continue
        points = _points(table)
        for point, looks, hits, kinds in (row[:4] for row in rows):
            if point not in points:
                continue
            usual, whole = points[point], sum(points[point].values())
            told = {kind: n for kind, n in kinds.items() if kind != stats.UNNAMED}
            known = sum(told.values())
            parts = usual.items() if by == "奇波" else ((region if by == "图" else (region, point), whole),)
            for key, part in parts:
                one, share = found.setdefault(key, Guess()), part / whole
                one.looks += looks
                one.found += hits * share
                one.expect += looks * part
                for kind, n in told.items():
                    one.kinds[kind] += n * share
                for name, chance in {key: part}.items() if by == "奇波" else usual.items():
                    for kind, some in split.get(name, {}).items() if known else ():
                        one.usual[kind] += known * some * chance / whole
    return found


def mine(days):
    """本机的几天，归成和那边的汇总一个样子，同一套算法就能算两边。一次都没看过是 None。"""
    maps, seen, version = {}, set(), ""
    for version, day, region, point, kind, looks in stats.observations(days):
        if looks:
            row = maps.setdefault(region, {}).setdefault(point, [point, 0, 0, Counter()])
            row[1] += (day, region, point) not in seen
            seen.add((day, region, point))
            if kind:
                row[2] += 1
                row[3][kind] += 1
    return {"version": version, "maps": {region: list(rows.values()) for region, rows in maps.items()}} if maps else None


def read_summary(text, version):
    """那边给的汇总。一格一格核对过才用，有一格不对就整份不要，返回 None。whole 是 (一共看过几次, 出过几只)，和网页最上面写的是同一个加法。"""
    def number(*values):
        if not all(type(value) is int and value >= 0 for value in values):
            raise ValueError("该是数的不是数")

    def row(point, looks, found, kinds, *_range):
        number(point, looks, found, *kinds.values())
        if not looks or not kinds.keys() <= {*stats.KINDS, stats.UNNAMED}:
            raise ValueError("有不认识的东西")
        return [point, looks, found, kinds]
    try:
        got = json.loads(text)
        number(got["people"])
        if got["schema"] != SCHEMA or got["version"] != version or not re.fullmatch(stats.RULES["day"], got["made"]):
            return None
        maps = {region: [row(*one) for one in rows[:]] for region, rows in got["maps"].items()}
        areas = [row(*one) for rows in got.get("areas", {}).values() for one in rows[:]]         # 一片一片的，只拿来加总数
        whole = areas or [one for rows in maps.values() for one in rows]
        return {"version": version, "made": got["made"], "people": got["people"], "maps": maps, "whole": tuple(sum(one[n] for one in whole) for n in (1, 2))}
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def _points(table) -> dict:
    """{刷新点编号: {奇波: 每天按表该出几只}}。每天换地方的几行合成一个。"""
    points = {}
    for row, expect in zip(table.rows, table.chance.tolist()):
        one = points.setdefault(row["id"], {})
        for name, share in row["kibo"]:
            one[name] = one.get(name, 0.) + math.exp(expect) * share
    return points


def _split() -> dict:
    """每种奇波出特殊时，各类型按表各占多少：{奇波: {类型: 几成}}。本机没有资料库是空的。"""
    from src.kibo import odds
    from src.kibo.channel import knowledge
    if (db := knowledge.base()) is None:
        return {}
    split = {}
    for row in db.rows("SELECT name, daily FROM odds"):
        whole, kinds = odds.chance(json.loads(row["daily"]))
        if whole:
            split[row["name"]] = {kind: value / whole for kind, value in kinds.items()}
    return split
