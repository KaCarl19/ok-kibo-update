"""每天轮换的宝箱：哪几处可能有（随包的 assets/chests.json），今天看过哪几处、怎么样（user_data/chests.json）。只读写文件，不碰游戏。

宝箱每天凌晨 4 点换一批，不走近看不出有没有，所以和蛋反过来：没看过的就要去。跟着游戏号走，见 account.MINE。约定见 docs/spec/chests.md。"""
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
from threading import Lock

from apmap.bsm.fsutil import replace as replace_file
from src.kibo.records import BEIJING, game_day

ROOT = Path(__file__).resolve().parents[2]
SHIPPED, FILE = ROOT / "assets" / "chests.json", ROOT / "user_data" / "chests.json"
READY = True                     # 2026-12-24 实机：两张图 49 处开了 18 个，认出 9 只宝箱怪，没按错过东西。关回去：界面整块不露，任务不开始
CATCH_RARE = False               # 开出来的宝箱怪是特殊的，能不能选「特殊的就抓」（主人 2026-12-30：只抓特殊的）。首席实机看过再打开。假的时候页面上不给选，特殊的只标在地图上、提醒他
SURE, MAYBE, MIMIC_ONLY = 1, 2, 3            # 稳是宝箱、可能是宝箱怪、稳是宝箱怪
SEEN, OPENED, NONE, MIMIC, UNSURE, FAILED = "看见", "开了", "没有", "宝箱怪", "没看清", "没开成"
THERE = OPENED, MIMIC, FAILED    # 亲自到过、那里真有一个的，才占这一组今天的名额
STATES = SEEN, *THERE, NONE, UNSURE
LOOK_MIMIC_S = 12.               # 宝箱怪跳出来以后走远了，最多等这么多秒，看它头上有没有特殊奇波的图标（chest_hands._look_back）。填 0 就不看，跳出来就走，时间也不多算
LOOK_S, MIMICS = (30., 80.), .2  # 看这一眼一共多花几秒：旁边有路跑的；没有的，传送走再飞回来。照推的，没有实机量过。说不准的那几处，今天有东西的里头大约几成是宝箱怪
SCHEMA, KEEP_DAYS = 1, 7
_lock = Lock()
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Spot:
    id: int
    group: int
    region: str
    x: float                     # 底图像素
    y: float
    height: float                # 绝对高度，和蛋巢同一个零点
    kind: int
    closed: str                  # 为什么去不了，去得了是空串
    flee: bool                   # 碰到宝箱怪有没有路跑
    state: str = ""              # 今天怎么样，没看过是空串
    at: datetime | None = None
    why: str = ""
    feet: tuple = ()             # 开发机照真碰撞面挑好的落脚点：((从箱子往东, 往北, 比箱底高), …) 米，好的在前。只有窄地方那几处有
    side: object = None          # 从上面下不去、从旁边哪一面进得去（side_way.Side）


@dataclass(frozen=True)
class Tally:
    opened: int
    mimics: int
    odd: int                     # 没看清、没开成，再去看看用得着的。旁边有特殊奇波的也在里面
    looked: int                  # 亲自到过几处
    left: int                    # 还有几处没看
    reach: int                   # 一共几处去得了
    daily: float                 # 去得了的里头平均每天出几个，宝箱怪也算
    special: int = 0             # odd 里头，旁边有特殊奇波、没去开的几处。说给人听的时候和没看清分开
    look: float = 0.             # 碰到宝箱怪走远看一眼的那一阵，平均到每一处是几分钟


def by_special(state, why):
    """是不是旁边有特殊奇波才没去开的。账上记的还是「没看清」，只有缘故分得出：另起一种的话，老版本读到不认得的会把整本账当成坏的；以前存下的也这样认。"""
    from src.kibo.egg_pick import SPECIAL
    return state in (UNSURE, FAILED) and why.startswith(SPECIAL)            # 缘故后面可能还添了一句（chest_hands.OWED）


def said(state, why=""):
    """「没看清，够不着宝箱」这样一句。旁边有特殊奇波的写「没去开」，不写没看清。"""
    return "，".join(filter(None, ("没去开" if by_special(state, why) else state, why)))


def can_catch():
    """「特殊的就抓」开通了没有。用的是跑图路上去抓的那一套，所以那一道门也要开着。是不是国服由叫它的那边看。"""
    from src.kibo import catch_skips
    return CATCH_RARE and catch_skips.READY


def now():
    return datetime.now(BEIJING)


def _day(when):
    return game_day(when.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S"))


@lru_cache(maxsize=4)
def _shipped(region, _able=None):
    """(每组每天出几个, 每一处)。底图像素自己换算，不去展开十几兆的地形。_able 只用来分开记：许不许从旁边进（side_way.able）换了，第二样要重新算；只要第一样的不用给。"""
    from src.kibo import side_way
    from src.kibo.chest_pick import SHUT
    from src.kibo.patrol_mesh.extract import MAPS
    table = json.loads(SHIPPED.read_text(encoding="utf-8"))
    data, sides = table.get(region), side_way.sides(region, table.get("data"))
    if data is None:
        return {}, ()
    cx, cz, side = MAPS[region]
    feet = {int(id): tuple(map(tuple, rows)) for id, rows in data.get("feet", {}).items()}
    spots = tuple(Spot(id, group, region, 4096 + (x - cx) * 8192 / side, 4096 - (z - cz) * 8192 / side, high, kind,
                       "" if (way := sides.get(id) if closed in SHUT else None) else closed, bool(flee), feet=feet.get(id, ()), side=way)
                  for id, group, x, high, z, kind, closed, flee in data["spots"])
    return {int(group): count for group, count in data["groups"].items()}, spots


def spots(region):
    """随包的，不带今天的情况。"""
    from src.kibo import no_go, side_way
    found = _shipped(region, side_way.able())[1]
    # 弗利斯城：随包的资料是照进得去算的。进不去的，城里那几处写上为什么，不然「还剩几处」永远清不到零
    return found if region != no_go.CITY_IN or no_go.enters() else tuple(replace(spot, closed="在禁飞区里") if not spot.closed and no_go.in_city(region, spot.x, spot.y) else spot for spot in found)


def _read():
    """{游戏日: {图: {编号: [怎样, 什么时候, 为什么]}}}。坏了的改名留着，当一处都没记过；一时读不出来的照样抛 OSError。"""
    try:
        data = FILE.read_bytes()
    except FileNotFoundError:
        return {}
    try:
        days = json.loads(data)["days"]
        for state, when, why in (row for regions in days.values() for rows in regions.values() for row in rows.values()):
            if state not in STATES or datetime.fromisoformat(when).tzinfo is None or not isinstance(why, str):
                raise ValueError("字段不对")
        return days
    except (ValueError, TypeError, KeyError, AttributeError):
        aside = FILE.with_name(f"{FILE.stem}.bad_{now():%Y%m%d_%H%M%S}.json")
        logger.warning("今天去过哪几处读不出来，改名留着：%s", aside.name)
        replace_file(FILE, aside)
        return {}


def known(region, when=None, strict=False):
    """每一处，带上今天的情况。过了凌晨 4 点自己就是一张白纸。账一时读不出来的当一处都没记过，strict 时照样抛 OSError：手里有旧的，宁可先照旧。"""
    try:
        with _lock:
            rows = _read().get(_day(when or now()), {}).get(region, {})
    except OSError:
        if strict:
            raise
        rows = {}
    return tuple(replace(spot, state=row[0], at=datetime.fromisoformat(row[1]), why=row[2]) if (row := rows.get(str(spot.id))) else spot
                 for spot in spots(region))


def _reachable(spot, leave):
    return not spot.closed and not (leave and spot.kind == MIMIC_ONLY)


def _todo(region, rows, leave, again):
    quota, there = _shipped(region)[0], Counter(spot.group for spot in rows if spot.state in THERE)
    full = {group for group, count in there.items() if count >= quota[group]}
    left = [spot for spot in rows if _reachable(spot, leave) and (
        spot.group not in full and spot.state in ("", SEEN, *((UNSURE,) if again else ())) or again and spot.state == FAILED)]
    return tuple(sorted(left, key=lambda spot: (spot.state != SEEN, spot.kind == MIMIC_ONLY and not spot.flee)))


def todo(region, when=None, leave=True, again=False, strict=False):
    """今天还该去的，路过时看见过的排前面。leave：选的是「不管它」，稳是宝箱怪的不去。again：没看清、没开成的也去。strict 见 known。"""
    return _todo(region, known(region, when, strict), leave, again)


def chance(region, rows, leave=True):
    """照每天的名额倒推：{组: 还差的几个 ÷ 说不清的几处}。说不清的：没看清、没看过、去不了。1 是一定有；比 1 大，是有一处「没有」对不上（看错了，或者有人先开过）。
    rows 是每一处带上今天的情况。够数了的组、还有去得了却没去过的组（没走完一圈）不算。只拿来决定要不要多看一眼，不当成看见了。"""
    out = {}
    for group, quota in _shipped(region)[0].items():
        here = [spot for spot in rows if spot.group == group]
        short = quota - sum(spot.state in THERE for spot in here)
        if short <= 0 or not here or any(_reachable(spot, leave) and spot.state in ("", SEEN) for spot in here):
            continue
        dark = sum(spot.state in ("", SEEN, UNSURE) for spot in here)
        out[group] = short / dark if dark else float("inf")
    return out


def _look(region, reach, size):
    """平均一处要多花几分钟去看宝箱怪。"""
    share = lambda spot: _shipped(region)[0][spot.group] / size[spot.group] * {MAYBE: MIMICS, MIMIC_ONLY: 1.}.get(spot.kind, 0.)
    return sum(share(spot) * LOOK_S[bool(spot.side) or not spot.flee] for spot in reach) / len(reach) / 60 if reach and LOOK_MIMIC_S else 0.


def tally(region, when=None, leave=True, strict=False):
    rows, size = known(region, when, strict), Counter(spot.group for spot in spots(region))
    states, reach = Counter(spot.state for spot in rows), [spot for spot in rows if _reachable(spot, leave)]
    left, again = len(_todo(region, rows, leave, False)), _todo(region, rows, leave, True)
    return Tally(states[OPENED], states[MIMIC], len(again) - left, sum(states.values()) - states[""] - states[SEEN], left,
                 len(reach), sum(_shipped(region)[0][spot.group] / size[spot.group] for spot in reach), sum(by_special(spot.state, spot.why) for spot in again), _look(region, reach, size))


def note(region, id, state, when, why=""):
    """记下一处。when 是看见它的那一刻，不是记账的时候：3 点半的画面 4 点 20 才算账，还是前一天的。写不进去抛 OSError。"""
    if state not in STATES:
        raise ValueError(state)
    when = when.astimezone(BEIJING).replace(microsecond=0)
    with _lock:
        days = _read()
        rows = days.setdefault(_day(when), {}).setdefault(region, {})
        old = rows.get(str(id))
        if old and (datetime.fromisoformat(old[1]) > when or state == SEEN != old[0]):
            return
        rows[str(id)] = [state, when.isoformat(), why]
        fresh = FILE.with_name(FILE.name + ".tmp")
        FILE.parent.mkdir(parents=True, exist_ok=True)
        with fresh.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump({"schema": SCHEMA, "days": {day: days[day] for day in sorted(days)[-KEEP_DAYS:]}}, stream, ensure_ascii=False, indent=1)
            stream.flush()
            os.fsync(stream.fileno())
        replace_file(fresh, FILE)


def stamp():
    """文件变没变、是不是同一个游戏日。界面靠它决定重不重数。"""
    try:
        seen = FILE.stat()
        return seen.st_mtime_ns, seen.st_size, _day(now())
    except OSError:
        return 0, 0, _day(now())
