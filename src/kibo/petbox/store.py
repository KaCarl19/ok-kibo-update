"""本机清单：仓库里有哪些奇波、每一项读到什么、把握多大、用户改过没有。只存本机一个 SQLite 文件，不碰游戏。

每一项都分两份存：软件读到的（带把握和时间）和用户改的。用户改过的以用户为准，再怎么读都不会盖掉。
认同一只的办法在 identity.py；约定见 docs/spec/petbox.md。
"""
from __future__ import annotations

import csv
import json
import sqlite3
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import NamedTuple

from src.kibo.petbox import data, identity
from src.kibo.records import BEIJING, RESET_HOUR_BEIJING

PATH = Path(__file__).resolve().parents[3] / "user_data" / "petbox" / "petbox.sqlite"
SCHEMA = 1
SURE = .9               # 把握到这个数才算看清。读画面那边要保证：说到 0.9 的，一百次错不到一次
HERE, MISSING, RELEASED = "here", "missing", "released"
SPECIALS = ("普通", "异色", "闪光", "闪光异色", "星彩", "闪光星彩")
GRADES = ("F", "E", "D", "C", "B", "A", "S", "SS", "SSS")
DUTIES = {"idle": "闲着", "team": "在队伍里", "wheel": "在轮盘上", "ride": "正骑着", "puzzle": "在解谜编队里", "show": "在展示台上",
          "home": "在家园里", "tour": "在旅行"}
TABLES = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS boxes(box INTEGER PRIMARY KEY, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS pets(id INTEGER PRIMARY KEY AUTOINCREMENT, box INTEGER NOT NULL, slot INTEGER NOT NULL,
    state TEXT NOT NULL, doubt TEXT NOT NULL, first REAL NOT NULL, last REAL NOT NULL);
CREATE TABLE IF NOT EXISTS cells(pet INTEGER NOT NULL, name TEXT NOT NULL, read TEXT, sure REAL NOT NULL, at REAL NOT NULL,
    mine TEXT, PRIMARY KEY(pet, name)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS releases(nonce TEXT PRIMARY KEY NOT NULL, day TEXT NOT NULL, plan TEXT NOT NULL, pets TEXT NOT NULL,
    count INTEGER NOT NULL, done INTEGER NOT NULL, at REAL NOT NULL);
"""


class StoreError(Exception):
    """清单文件打不开。文件不会被动过，由用户决定怎么办。"""


class Field(NamedTuple):
    label: str
    fits: object            # 值合不合规矩
    words: object           # (值, 资料) → 给人看的话


def _span(low, high):
    return lambda v: type(v) is int and low <= v <= high


def _listed(kind, unit=""):
    return lambda v, facts: facts.label(kind, v) or f"{v}{unit}"


def _ids(value):
    return type(value) is list and all(type(n) is int and n > 0 for n in value) and len(set(value)) == len(value)


def _names(kind):
    return lambda value, facts: "、".join(facts.label(kind, n) or f"编号 {n}" for n in value) or "没有"


def _labour(value, facts):
    return "、".join(f"{facts.label('labour', job) or f'工种 {job}'} {now}（最高 {cap}）" for job, now, cap in value) or "没有"


def _species(value, facts):
    one = facts.species(value)
    return one.name if one else f"编号 {value} 的奇波"


FIELDS = {
    "species": Field("物种", _span(1, 10**9), _species),
    "special": Field("特殊类型", _span(0, 5), lambda v, _: SPECIALS[v]),
    "nickname": Field("自己起的名字", lambda v: type(v) is str and len(v) <= 40, lambda v, _: v),
    "level": Field("等级", _span(1, 999), lambda v, _: f"{v} 级"),
    "grade": Field("评分", _span(1, 9), lambda v, _: GRADES[v - 1]),
    "aptitude": Field("资质", _span(1, 5), _listed("aptitude", " 档")),
    "potentials": Field("潜能", lambda v: type(v) is list and len(v) == 6 and all(type(n) is int and -9 <= n <= 99 for n in v),
                        lambda v, _: "、".join(map(str, v))),
    "factors": Field("因子", _ids, _names("factor")),
    "hobby": Field("爱好", _span(1, 99), _listed("hobby")),
    "labour": Field("工种评分", lambda v: type(v) is list and all(type(n) is int for job in v for n in job)
                    and all(len(job) == 3 and job[0] > 0 and 0 <= job[1] <= job[2] <= 999 for job in v), _labour),
    "talents": Field("家园天赋", _ids, _names("talent")),
    "locked": Field("锁", lambda v: type(v) is bool, lambda v, _: "锁着" if v else "没锁"),
    "duty": Field("在做什么", lambda v: type(v) is str and v in DUTIES, lambda v, _: DUTIES[v]),
    "trained": Field("养过没有", lambda v: type(v) is bool, lambda v, _: "养过" if v else "没养过"),
}


def tidy(name, value):
    """核对一项的值，列表排好序。字段名写错、值不合规矩都直接报错，不猜。"""
    if name not in FIELDS:
        raise ValueError(f"清单里没有「{name}」这一项")
    try:
        value = [list(job) for job in value] if name == "labour" else list(value) if name in ("factors", "talents", "potentials") else value
        ok = FIELDS[name].fits(value)
    except (TypeError, IndexError):
        ok = False
    if not ok:
        raise ValueError(f"「{FIELDS[name].label}」的值不对：{value!r}")
    return sorted(value) if name in ("factors", "talents", "labour") else value


@dataclass(frozen=True)
class Cell:
    """一只奇波的一项。"""
    read: object = None         # 软件最近一次看清的；从没看清过就是当时猜的；None = 没读到
    sure: float = 0.            # 最近一次读的把握，0–1
    at: float = 0.              # 什么时候读的
    mine: object = None         # 用户改成了什么，None = 没改过

    @property
    def by_user(self):
        return self.mine is not None

    @property
    def value(self):
        return self.mine if self.by_user else self.read

    @property
    def read_clear(self):
        return self.read is not None and self.sure >= SURE

    @property
    def clear(self):
        return self.by_user or self.read_clear

    @property
    def voices(self):
        """用户说的和软件看清的，两边都算数的时候用。"""
        return ((self.mine,) if self.by_user else ()) + ((self.read,) if self.read_clear else ())


BLANK = Cell()


@dataclass(frozen=True)
class Pet:
    id: int
    box: int
    slot: int
    state: str = HERE
    doubt: str = ""             # 认不准是不是用户标过的那只时，写着原因
    first: float = 0.
    last: float = 0.
    cells: dict = field(default_factory=dict)

    def cell(self, name) -> Cell:
        return self.cells.get(name, BLANK)

    def known(self, name):
        """看清了的值；没看清是 None。"""
        cell = self.cell(name)
        return cell.value if cell.clear else None

    def words(self, name, facts):
        value = self.cell(name).value
        return "" if value is None else FIELDS[name].words(value, facts)

    @property
    def here(self):
        return self.state == HERE

    @property
    def pinned(self):
        return self.cell("pinned").mine is True

    @property
    def edited(self):
        return any(c.by_user for name, c in self.cells.items() if name != "pinned")

    @property
    def where(self):
        return f"第 {self.box} 屋第 {self.slot} 格"


@dataclass(frozen=True)
class Sight:
    """读到的一只。cells：{项: (值, 把握)}。没去看的项不要写；去看了没读出来的写 (None, 0)。"""
    box: int
    slot: int
    cells: dict


@dataclass(frozen=True)
class Report:
    same: list
    moved: list
    new: list
    gone: list
    doubtful: list
    size: int
    shown: int | None

    @property
    def text(self):
        known, counted = len(self.same) + len(self.moved), ()
        head = f"一共 {self.size} 只，都是头一次记下"
        if known or self.gone:
            head = f"一共 {self.size} 只：和上次对得上 {known} 只"
            counted = ("换了格子", self.moved), ("新来", self.new), ("没找到", self.gone)
        parts = [head] + [f"{word} {len(ids)} 只" for word, ids in (*counted, ("要你看一眼", self.doubtful)) if ids]
        end = "。" if self.shown is None or self.shown == self.size else f"。游戏里显示 {self.shown} 只，对不上，要重新读。"
        return "，".join(parts) + end


@dataclass(frozen=True)
class Snapshot:
    """某一刻的整个仓库。规则和操作清单都从这里算，算的时候不再碰文件。"""
    pets: tuple
    lost: tuple = ()            # 用户标过或改过、最近却没找到的
    shown: int | None = None    # 游戏里显示的总数
    released: int = 0           # 今天已经放生（或已经放行）几只
    boxes: dict = field(default_factory=dict)       # 小屋 → 什么时候读完的


def rare(pets):
    """特殊的有几只、各是哪种，一句话给人看。没认过的照实说没认过，不说成没有。
    把握不够的也算特殊：在哪张单子上看到了是真的，只是别的单子没看全，说不准还带不带别的（异色的可能还闪光）。"""
    cells = [pet.cell("special") for pet in pets]
    kinds, half = Counter(cell.value for cell in cells if cell.value), sum(bool(cell.value) and not cell.clear for cell in cells)
    blind = sum(not cell.value and not cell.clear for cell in cells)
    if not kinds and blind:
        return "是不是特殊的还没认过" if blind == len(cells) else f"还没认出特殊的，有 {blind} 只没认过"
    each = "：" + "、".join(f"{SPECIALS[kind]} {count}" for kind, count in sorted(kinds.items())) if kinds else ""
    more = f"（其中 {half} 只可能不止这一种）" if half else ""
    return f"特殊的{'认出' if blind else ''} {kinds.total()} 只{each}{more}" + (f"，还有 {blind} 只没认过" if blind else "")


def game_day(now):
    """游戏里的一天从北京时间凌晨 4 点开始。"""
    return (datetime.fromtimestamp(now, BEIJING) - timedelta(hours=RESET_HOUR_BEIJING)).strftime("%Y-%m-%d")


def _dump(value):
    return None if value is None else json.dumps(value, ensure_ascii=False)


def _blend(old, new):
    """看清的新读数换掉旧的；没看清的只把把握降下来，上次看清的值留着给人看。"""
    if new.read_clear or old.read is None:
        return replace(new, mine=old.mine)
    return replace(old, sure=min(old.sure, new.sure), at=new.at)


class Store:
    def __init__(self, path=PATH, facts=None, clock=time.time):
        self.facts = facts or data.load()
        self._clock, self._lock = clock, RLock()
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        try:
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA:
                raise StoreError("本机清单是更新的版本写的，先更新软件")
            with self.db:
                self.db.executescript(TABLES)
                self.db.execute(f"PRAGMA user_version = {SCHEMA}")
        except sqlite3.DatabaseError as error:
            self.db.close()
            raise StoreError(f"本机清单打不开，文件没有动过：{error}") from error
        except StoreError:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    # ---- 看 ----

    def _pets(self, where="state != 'released'", *args):
        with self._lock:
            cells = defaultdict(dict)
            rows = self.db.execute(f"SELECT id, box, slot, state, doubt, first, last FROM pets WHERE {where} ORDER BY box, slot, id", args)
            pets = [Pet(*row) for row in rows]
            for pid, name, read, sure, at, mine in self.db.execute(
                    f"SELECT pet, name, read, sure, at, mine FROM cells WHERE pet IN (SELECT id FROM pets WHERE {where})", args):
                cells[pid][name] = Cell(None if read is None else json.loads(read), sure, at, None if mine is None else json.loads(mine))
            return [replace(p, cells=cells[p.id]) for p in pets]

    def pets(self):
        """现在在仓库里的，按小屋和格子排。"""
        return self._pets("state = 'here'")

    def pet(self, pid) -> Pet:
        found = self._pets("id = ?", pid)
        if not found:
            raise KeyError(pid)
        return found[0]

    def snapshot(self, now=None) -> Snapshot:
        with self._lock:
            pets = self._pets()
            return Snapshot(tuple(p for p in pets if p.here), tuple(p for p in pets if not p.here and (p.pinned or p.edited)),
                            self._meta("shown"), self.released_today(now),
                            dict(self.db.execute("SELECT box, at FROM boxes").fetchall()))

    def _now(self, now=None):
        return self._clock() if now is None else now

    def _meta(self, key):
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def _set_meta(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))

    # ---- 软件读到的 ----

    def _seen(self, cells, at):
        out = {}
        for name, (value, sure) in cells.items():
            if value is None and name in FIELDS:
                sure = 0.
            else:
                value = tidy(name, value)
            if type(sure) not in (int, float) or not 0 <= sure <= 1:
                raise ValueError(f"「{FIELDS[name].label}」的把握要在 0 到 1 之间：{sure!r}")
            out[name] = Cell(value, float(sure), at)
        return out

    def take(self, boxes, total=None, at=None) -> Report:
        """收下一次读仓库的结果。boxes：{小屋: [Sight, …]}，只放从头到尾读完的小屋，空屋给空列表。

        total：游戏画面上显示的总数，不是自己数出来的；没读到给 None，那就出不了放生清单。"""
        if total is not None and (type(total) is not int or total < 0):
            raise ValueError(f"总数不对：{total!r}")
        at = self._now(at)
        seen = []
        for box, sights in boxes.items():
            if type(box) is not int or box < 1 or any(s.box != box or type(s.slot) is not int or s.slot < 1 for s in sights):
                raise ValueError(f"第 {box} 屋的读数里混进了别处的格子")
            if len({s.slot for s in sights}) != len(sights):
                raise ValueError(f"第 {box} 屋有两只写在同一格")
            seen += [Pet(0, s.box, s.slot, first=at, last=at, cells=self._seen(s.cells, at)) for s in sights]
        with self._lock:
            sure, others, gone, spare = identity.match(self._pets(), seen, set(boxes), self.facts)
            same, moved, new, doubtful = [], [], [], []
            with self.db:
                for p in spare:
                    self._drop(p.id)
                for old, s in sure:
                    cells = old.cells | {name: _blend(old.cell(name), cell) for name, cell in s.cells.items()}
                    (same if (old.box, old.slot) == (s.box, s.slot) else moved).append(old.id)
                    self._put(replace(old, box=s.box, slot=s.slot, state=HERE, last=at, cells=cells))
                for old, s, pinned, doubt in others:        # 旧的细节一概不沿用：说不定是别的那只的
                    cells = {name: Cell(mine=c.mine) for name, c in (old.cells if old else {}).items() if c.by_user}
                    cells |= {name: replace(c, mine=cells.get(name, BLANK).mine) for name, c in s.cells.items()}
                    if pinned:
                        cells["pinned"] = Cell(mine=True)
                    pet = replace(old or s, box=s.box, slot=s.slot, state=HERE, last=at, cells=cells,
                                  doubt=doubt or (old.doubt if old else ""))
                    pid = self._put(pet)
                    (new if old is None else same if (old.box, old.slot) == (s.box, s.slot) else moved).append(pid)
                    if doubt:
                        doubtful.append(pid)
                self.db.executemany("UPDATE pets SET state = 'missing' WHERE id = ?", [(p.id,) for p in gone])
                self.db.executemany("INSERT OR REPLACE INTO boxes VALUES (?, ?)", [(box, at) for box in boxes])
                self._set_meta("shown", total)
            size = self.db.execute("SELECT COUNT(*) FROM pets WHERE state = 'here'").fetchone()[0]
        return Report(same, moved, new, [p.id for p in gone if p.here], doubtful, size, total)

    def detail(self, box, slot, cells, at=None):
        """点开某一格看到的细节。返回那一只的编号。

        返回 None：这一格没有，或者明显已经换了一只。这时什么都没改，要连同这些细节把这一屋重新 take 一遍。"""
        cells = self._seen(cells, self._now(at))
        with self._lock:
            found = self._pets("state = 'here' AND box = ? AND slot = ?", box, slot)
            if not found or identity.clash(found[0], Pet(0, box, slot, cells=cells), self.facts):
                return None
            pet = replace(found[0], cells=found[0].cells | {n: _blend(found[0].cell(n), c) for n, c in cells.items()})
            with self.db:
                if not (pet.pinned or pet.edited):          # 先前没找到的那只，细节一对，原来在这儿
                    for old, _ in identity.match(self._pets("state = 'missing'"), [pet], (), self.facts)[0]:
                        self._drop(pet.id)
                        pet = replace(old, box=box, slot=slot, state=HERE, last=pet.last,
                                      cells=old.cells | {n: _blend(old.cell(n), c) for n, c in pet.cells.items()})
                return self._put(pet)

    def lend(self, name, found, at) -> int:
        """别处看到的一项，照格子记到每一只上。found：{(小屋, 格子): (值, 把握)}；at 是在那边看的时刻。手上的更新就不动。返回记了几只。"""
        cells = {place: self._seen({name: cell}, at)[name] for place, cell in found.items()}
        with self._lock, self.db:
            wanted = [p for p in self._pets("state = 'here'") if (p.box, p.slot) in cells and p.cell(name).at <= at]
            for p in wanted:
                self._put(replace(p, cells=p.cells | {name: _blend(p.cell(name), cells[p.box, p.slot])}))
        return len(wanted)

    def _put(self, pet):
        row = (pet.box, pet.slot, pet.state, pet.doubt, pet.first, pet.last)
        if pet.id:
            self.db.execute("UPDATE pets SET box=?, slot=?, state=?, doubt=?, first=?, last=? WHERE id=?", (*row, pet.id))
            pid = pet.id
        else:
            pid = self.db.execute("INSERT INTO pets(box, slot, state, doubt, first, last) VALUES (?,?,?,?,?,?)", row).lastrowid
        self.db.execute("DELETE FROM cells WHERE pet = ?", (pid,))
        self.db.executemany("INSERT INTO cells VALUES (?,?,?,?,?,?)",
                            [(pid, name, _dump(c.read), c.sure, c.at, _dump(c.mine)) for name, c in pet.cells.items()])
        return pid

    def _drop(self, pid):
        self.db.execute("DELETE FROM cells WHERE pet = ?", (pid,))
        self.db.execute("DELETE FROM pets WHERE id = ?", (pid,))

    # ---- 用户说的 ----

    def _mine(self, pid, name, value):
        with self._lock, self.db:
            pet = self.pet(pid)
            self._put(replace(pet, cells=pet.cells | {name: replace(pet.cell(name), mine=value)}))

    def correct(self, pid, name, value):
        """用户改了一项。以后再读也不会盖掉。"""
        self._mine(pid, name, tidy(name, value))

    def undo(self, pid, name):
        """不要用户改的了，退回软件读到的。"""
        self._mine(pid, name, None)

    def pin(self, pid, on=True):
        """「别动」：标了的奇波不进任何操作清单。"""
        self._mine(pid, "pinned", True if on else None)

    def settle(self, pid):
        """用户看过了：没认错。"""
        with self._lock, self.db:
            self._put(replace(self.pet(pid), doubt=""))

    def forget(self, pid):
        """没找到的那只不用再找了。"""
        with self._lock, self.db:
            if self.pet(pid).state != MISSING:
                raise ValueError("这只还在仓库里")
            self._drop(pid)

    def settings(self):
        """用户存的规则设置，没存过是 None。读的时候再过一遍 rules.tidy。"""
        with self._lock:
            return self._meta("settings")

    def save_settings(self, value):
        with self._lock, self.db:
            self._set_meta("settings", value)

    # ---- 放生记账 ----

    def released_today(self, now=None) -> int:
        """今天放掉的，加上已经放行、还没做完的。"""
        with self._lock:
            return self.db.execute("SELECT COALESCE(SUM(MAX(count, done)), 0) FROM releases WHERE day = ?",
                                   (game_day(self._now(now)),)).fetchone()[0]

    def book(self, nonce, plan, pets, limit, now=None) -> bool:
        """放行一份放生清单：记下这张确认用过了、管哪几只，并先占掉今天的名额。用过了、名额不够都返回 False。"""
        now, pets = self._now(now), list(pets)
        with self._lock:
            try:
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    if self.released_today(now) + len(pets) > limit:
                        return False
                    self.db.execute("INSERT INTO releases VALUES (?,?,?,?,?,0,?)",
                                    (nonce, game_day(now), plan, json.dumps(pets), len(pets), now))
                    return True
            except sqlite3.IntegrityError:
                return False

    def used(self, nonce) -> bool:
        with self._lock:
            return self.db.execute("SELECT 1 FROM releases WHERE nonce = ?", (nonce,)).fetchone() is not None

    def mark_released(self, pid, nonce):
        """这一只确实从仓库里消失了。"""
        with self._lock, self.db:
            row = self.db.execute("SELECT pets FROM releases WHERE nonce = ?", (nonce,)).fetchone()
            if row is None or pid not in json.loads(row[0]) or not self.pet(pid).here:
                raise ValueError("这只不在放行过的清单里，或者已经不在仓库里")
            self.db.execute("UPDATE pets SET state = 'released' WHERE id = ?", (pid,))
            self.db.execute("UPDATE releases SET done = done + 1 WHERE nonce = ?", (nonce,))

    def close_release(self, nonce):
        """这一轮做完或中途停了：没放成的名额还回来。"""
        with self._lock, self.db:
            self.db.execute("UPDATE releases SET count = done WHERE nonce = ?", (nonce,))

    # ---- 导出和清空 ----

    def export(self, path):
        """.csv 给人看（Excel 能直接开），别的后缀存成完整的 JSON。"""
        path, pets = Path(path), self.pets()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix.lower() == ".csv":
            head = ["小屋", "格子", *(f.label for f in FIELDS.values()), "别动", "你改过的", "没看清的"]
            with path.open("w", encoding="utf-8-sig", newline="") as file:
                out = csv.writer(file)
                out.writerow(head)
                for p in pets:
                    out.writerow([p.box, p.slot, *(p.words(name, self.facts) for name in FIELDS), "是" if p.pinned else "",
                                  *("、".join(FIELDS[n].label for n in FIELDS if pick(p.cell(n)))
                                    for pick in (lambda c: c.by_user, lambda c: not c.clear))])
            return
        rows = [{"编号": p.id, "小屋": p.box, "格子": p.slot, "别动": p.pinned, "要看一眼": p.doubt,
                 "各项": {n: {"读到": c.read, "把握": c.sure, "你改成": c.mine} for n, c in p.cells.items() if n != "pinned"}} for p in pets]
        when = datetime.fromtimestamp(self._clock(), BEIJING).strftime("%Y-%m-%d %H:%M")
        path.write_text(json.dumps({"导出时间（北京）": when, "总数": len(pets), "奇波": rows}, ensure_ascii=False, indent=1),
                        encoding="utf-8", newline="\n")

    def wipe(self):
        """清空清单。规则设置和今天放生了几只留着，不然清空一次又能多放一批。"""
        with self._lock:
            with self.db:
                for table in ("cells", "pets", "boxes"):
                    self.db.execute(f"DELETE FROM {table}")
                self.db.execute("DELETE FROM meta WHERE key = 'shown'")
            self.db.execute("VACUUM")               # 删掉的内容不留在文件里
