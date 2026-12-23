"""问 AI 的账：花了多少、发出去过什么。只写本机 user_data/ai/，日子一律按北京时间算。

spent.json：每天问了几次、用了多少字、多少钱，旁边的 spent.bak 是备份。发之前先按最多的记上，对方报了用量再改准。
sent-年月.jsonl：发出去和收回来的原文，留 90 天，用户能全部删掉。删原文不清账：删一次就清零的话，上限就白设了。
账或者原文记不上，就不许发。约定见 docs/spec/ai-host.md。
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import NamedTuple
from uuid import uuid4

from src.kibo.ai_control import retry_busy, write_json
from src.kibo.records import BEIJING

logger = logging.getLogger(__name__)
FOLDER = Path(__file__).resolve().parents[3] / "user_data" / "ai"
MONTH_YUAN, DAY_TIMES, KEEP_DAYS = 10., 50, 90
ROW_BYTES = 200_000             # 一回的原文很少超过这么大。只看最近几回时，照这个从文件末尾读
END = "，先不问 AI 了。"
_lock = RLock()                 # 界面和问话的线程会同时来


class Over(Exception):
    """不能再问了：到上限了，或者记不上账。写的话直接给用户看。"""


@dataclass(frozen=True)
class Price:
    """每一百万字多少元，照对方官网抄。没写哪天抄的，当不知道：不显示钱数。"""
    sent: float
    got: float
    day: str = ""

    def __bool__(self):
        return bool(self.day) and all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in (self.sent, self.got))

    def yuan(self, sent, got):
        return (sent * self.sent + got * self.got) / 1e6


class Spent(NamedTuple):
    times: int = 0              # 问了几次。一次里可能来回发好几回
    sent: int = 0               # 发出去、收回来各多少字，按对方的算法，和真的字数差一点
    got: int = 0
    yuan: float = 0.
    blind: int = 0              # 有几回不知道单价，没算进钱里

    def __add__(self, other):
        return Spent(*(round(a + b, 8) for a, b in zip(self, other)))

    def __neg__(self):
        return Spent(*(-v for v in self))

    @property
    def money(self):
        if self.yuan:
            return "不到 1 分钱" if self.yuan < .01 else f"约 {self.yuan:.2f} 元"
        return "不知道单价" if self.blind else "不花钱"

    @property
    def text(self):
        if self == Spent():
            return "还没用过"
        more = "，另有一部分不知道单价，没算进去" if self.yuan and self.blind else ""
        return f"{self.money}{more}，用了约 {self.sent + self.got} 字"


def words(text):
    """这段话对方大概会算成多少字，往多里估。真的数以对方报的为准。"""
    wide = sum(c > "\u2e7f" for c in text)
    return math.ceil(wide * 1.2 + (len(text) - wide) * .4)


def _limit(value):
    """设置写坏了当成 0，不能变成没有上限。"""
    return value if type(value) in (int, float) and math.isfinite(value) and value > 0 else 0


class Ledger:
    """month_yuan 每月最多几元，day_times 每天最多几次，随时能改，0 就是一次都不问。软件打开时看一眼 month()，顺手清掉旧的原文。"""

    def __init__(self, folder=FOLDER, month_yuan=MONTH_YUAN, day_times=DAY_TIMES, clock=time.time):
        self.folder, self.month_yuan, self.day_times, self._clock = Path(folder), month_yuan, day_times, clock
        self._bill, self._spare, self._tidied = self.folder / "spent.json", self.folder / "spent.bak", ""

    # ---- 花了多少。账读不出来时抛 Over ----

    def today(self) -> Spent:
        return self._days().get(self._at()[:10], Spent())

    def month(self) -> Spent:
        month = self._at()[:7]
        return sum((spent for day, spent in self._days().items() if day.startswith(month)), Spent())

    def open(self, why, who, model, price=None, free=False) -> Page:
        """问一次之前先占一次。用 with，或者用完 close()；一个字都没发出去的，次数会还回来。"""
        with _lock:
            if self.today().times >= _limit(self.day_times):
                raise Over("今天的次数用完了" + END)
            page = Page(self, {"talk": uuid4().hex[:12], "why": why, "who": who, "model": model}, price, free)
            self._move(page.day, Spent(times=1))
        return page

    # ---- 发出去过什么 ----

    def rows(self, n=50):
        """最近 n 回，新的在前：at 几点、talk 同一次提问的编号、why 为了什么、who、model、sent 和 got 原文、use 各多少字、
        yuan 多少钱（不知道单价是 None）、guess 用量是不是估的、end 没成的原因。"""
        with _lock:
            self._tidy()
            found = []
            for path in sorted(self.folder.glob("sent-*.jsonl"), reverse=True):
                if len(found) < n:
                    try:
                        found += _read(path, n - len(found))[::-1]
                    except OSError as error:
                        logger.warning("有一个月的原文读不出来：%s", error)
            return found

    def wipe(self):
        """删掉全部原文。花了多少照样记着。返回删干净了没有。"""
        with _lock:
            for path in self.folder.glob("sent-*"):
                try:
                    retry_busy(path.unlink)
                except OSError as error:
                    logger.warning("发出去过的原文没删掉：%s", error)
            return not any(self.folder.glob("sent-*"))

    # ---- 里面用的 ----

    def _at(self, back=0):
        return f"{datetime.fromtimestamp(self._clock(), BEIJING) - timedelta(days=back):%Y-%m-%d %H:%M:%S}"

    def _days(self):
        with _lock:
            self._tidy()
            for path in (self._bill, self._spare):
                try:
                    days = {day: Spent(**row) for day, row in json.loads(retry_busy(path.read_text, encoding="utf-8"))["days"].items()}
                    if all(type(v) in (int, float) and math.isfinite(v) for spent in days.values() for v in spent):
                        return days
                except FileNotFoundError:
                    continue
                except OSError as error:
                    raise _stuck("花了多少的记录读不出来", error) from None
                except (ValueError, KeyError, TypeError, AttributeError):
                    logger.info("花了多少的记录坏了：%s", path.name)
            return self._add_up()

    def _add_up(self):
        """两份账都没了，照原文重新加一遍。"""
        days, seen = defaultdict(Spent), set()
        try:
            for path in sorted(self.folder.glob("sent-*.jsonl")):
                for row in _read(path):
                    days[row["at"][:10]] += Spent(row["talk"] not in seen, *row["use"], row["yuan"] or 0., row["yuan"] is None)
                    seen.add(row["talk"])
        except OSError as error:
            raise _stuck("花了多少的记录读不出来", error) from None
        return dict(days)

    def _move(self, day, change):
        with _lock:
            days = self._days()
            days[day] = days.get(day, Spent()) + change
            book = {"days": {day: spent._asdict() for day, spent in sorted(days.items()) if spent != Spent()}}
            try:
                self.folder.mkdir(parents=True, exist_ok=True)
                write_json(self._bill, book)
            except OSError as error:
                raise _stuck("记不上账，可能是硬盘满了", error) from None
            try:
                write_json(self._spare, book)
            except OSError as error:
                logger.warning("账本的备份没写成：%s", error)

    def _append(self, row, month):
        """往原文后面加一行。上次写到一半断了电的，另起一行，不然这一行也跟着坏。"""
        with _lock, (self.folder / f"sent-{month}.jsonl").open("a+b") as file:
            file.seek(0, 2)
            if file.tell():
                file.seek(-1, 2)
                if file.read(1) != b"\n":
                    file.write(b"\n")
            file.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8", "replace"))

    def _tidy(self):
        """90 天以前的删掉，一天看一次。读不出来的不动它，下次再看。"""
        today, last = self._at()[:10], self._at(KEEP_DAYS)[:10]
        if self._tidied == today:
            return
        try:
            for path in self.folder.glob("sent-*.tmp"):         # 上次换到一半留下的抄件
                retry_busy(path.unlink)
            for path in self.folder.glob("sent-*.jsonl"):
                if not re.fullmatch(r"sent-\d{4}-\d\d", path.stem) or path.stem[5:] > last[:7]:
                    continue
                keep = [json.dumps(row, ensure_ascii=False) + "\n" for row in _read(path) if row["at"][:10] >= last]
                if not keep:
                    retry_busy(path.unlink)
                    continue
                fresh = path.with_suffix(".tmp")
                fresh.write_text("".join(keep), encoding="utf-8", newline="\n")
                retry_busy(fresh.replace, path)
            self._tidied = today
        except OSError as error:
            logger.warning("旧的原文没清掉，下次再清：%s", error)


class Page:
    """问一次的账。每发一回：afford 看够不够、先记上；马上要发了 write 记原文；有结果了 settle。没发成就 drop。"""

    def __init__(self, book, about, price, free):
        self.book, self.about, self.price, self.free = book, about, price, free
        self.day, self.spent, self.sent = book._at()[:10], Spent(), False          # sent：有没有真的发出去过
        self._held = self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _worth(self, sent, got):
        """这么多字算多少：(几次, 发, 收, 元, 不知道单价)。"""
        known = self.free or bool(self.price)
        return Spent(0, sent, got, 0. if self.free or not known else self.price.yuan(sent, got), int(not known and sent + got > 0))

    def afford(self, sent, got):
        """这一回最多会用这么多字。要超就抛 Over，不超就先记上。"""
        with _lock:
            cap, most = _limit(self.book.month_yuan), self._worth(sent, got)
            if not self.free and (not cap or self.book.month().yuan + most.yuan > cap):         # 不知道单价又不许花钱，也不能发
                raise Over("这个月的上限到了" + END)
            day = self.book._at()[:10]
            self.book._move(day, most)
            self._held = day, most

    def write(self, text):
        """马上就要发了：先把原文记下来，等回话时软件被关掉，也看得到发过什么。记不下来就抛 Over，不许发。"""
        most = self._held[1]
        row = {"id": uuid4().hex[:12], "at": self.book._at(), **self.about, "sent": text, "got": "", "use": [most.sent, most.got],
               "yuan": None if most.blind else most.yuan, "guess": True, "end": "没等到回话"}
        try:
            self.book._append(row, row["at"][:7])
        except OSError as error:
            raise _stuck("记不上账，可能是硬盘满了", error) from None
        self.sent, self._row = True, row

    def settle(self, got, use, end="", guess=False):
        """有结果了。got 是收回来的原文，use 是对方报的（发, 收）；没报的自己估一个，写 guess=True；估都没法估就给 None，照先记上的算。"""
        (day, most), self._held = self._held, None
        real = most if use is None else self._worth(*use)
        self.spent += real
        if real != most:
            self._fix(day, real + -most)
        row = {"id": self._row["id"], "got": got, "use": [real.sent, real.got], "yuan": None if real.blind else real.yuan, "guess": guess or use is None, "end": end}
        try:
            self.book._append(row, self._row["at"][:7])         # 跨了月的，也记在问的那句旁边
        except OSError as error:
            logger.warning("这一回收到的原文没记上：%s", error)

    def drop(self):
        """没发成，先记上的退掉。"""
        if self._held:
            (day, most), self._held = self._held, None
            self._fix(day, -most)

    def close(self):
        if not self.sent and not self._held and self.day:
            self._fix(self.day, Spent(times=-1))
            self.day = ""

    def _fix(self, day, change):
        """往回改账。改不了就照多的算着，不能因为这个把回答丢了。"""
        try:
            self.book._move(day, change)
        except Over:
            pass


def _stuck(what, error):
    logger.warning("%s：%s", what, error)
    return Over(what + END)


def _read(path, last=None):
    """一个文件里的原文，先发生的在前；last 只要最后几回。发和收各占一行，编号一样的合起来；写坏的行跳过。"""
    if last is not None and path.stat().st_size > last * ROW_BYTES:
        with path.open("rb") as file:
            file.seek(-last * ROW_BYTES, 2)
            found = _merge(file.read(), last)
        if len(found) == last:
            return found
    return _merge(path.read_bytes(), last)


def _merge(raw, last):
    found, later = [], {}
    for line in reversed(raw.split(b"\n")):
        if last is not None and len(found) >= last:
            break
        try:
            row = json.loads(line)
            if "sent" not in row:
                later[row["id"]] = row
            elif {"at", "talk", "use", "yuan", "got"} <= row.keys() and len(row["use"]) == 2:
                found.append(row | later.pop(row.get("id"), {}))
        except (ValueError, KeyError, AttributeError, TypeError):
            continue
    return found[::-1]
