"""每日宝箱以外的宝箱：在哪、要先做到什么（随包的 assets/world_chests.json），哪几处开过了（user_data/world_chests.json）。只读写文件，不碰游戏。

位置和名字用素素地图上那个点的，随包文件只补它没有的。开过的靠用户自己打勾，丢了找不回来，所以多留一份 .bak。
跟着游戏号走，见 account.MINE。约定见 docs/spec/world-chests.md。"""
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
from threading import Lock

from apmap.bsm.fsutil import replace as replace_file
from src.kibo import account, susu, swept
from src.kibo.records import BEIJING
from src.kibo.susu import SusuPoint

ROOT = Path(__file__).resolve().parents[2]
SHIPPED, FILE = ROOT / "assets" / "world_chests.json", ROOT / "user_data" / "world_chests.json"
SCHEMA = 1
GROUPS = "walk", "lock", "gate", "follow", "fight", "puzzle", "game"
KINDS = {sub: group for group, subs in {
    "walk": "木质宝箱 铁质宝箱 金质宝箱", "lock": "锁芯校准", "gate": "锁链宝箱", "follow": "指路草引路",
    "fight": "怪物宝箱 苏亚化挑战 解救奇波 守护稻草人", "puzzle": "息灵的游戏 祭火之坛 遗碑方阵 巡灵踏板 辉印祭坛 隐藏宝箱",
    "game": "坐骑挑战 花灵演奏 嘟噜回巢 祖赞卡之梯 变身菜鸡 涌现的息灵 滚地飞犰 奇波好伙伴 数浮云 深藏器中·乌咪"}.items() for sub in subs.split()}      # SusuPoint.sub → 怎么开
CHAIN, CRYSTAL, CONSOLE, BOX = 1, 2, 3, 4      # 要先去的是哪一样：锁链的晶石、屏障的晶石、控制装置、箱子
ELSEWHERE = "其他地方"
BROKEN = ValueError, TypeError, KeyError, AttributeError
_lock = Lock()
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Stop:
    what: int
    x: float                     # 底图像素
    y: float


@dataclass(frozen=True)
class Place:
    id: str                      # 场景:游戏自己的编号
    point: SusuPoint
    group: str
    boxes: str                   # 有哪几个箱子，「木铁金神」里的字；没列箱子的是空串
    high: int                    # 图上那个点比地面高几米，负的在地面以下，差不多就是 0
    needs: tuple[str, ...]       # 要先做到什么
    stops: tuple[Stop, ...]
    area: str


# ---- 随包的 ----
def id_of(sid) -> str:
    """素素的编号换成我们的："exploreChallenge.1500128~100" → "100:1500128"，别的写法是空串。"""
    match = re.fullmatch(r"(?:chest|exploreChallenge)\.(\d+)~(\d+)", str(sid))
    return f"{match[2]}:{match[1]}" if match else ""


@lru_cache(maxsize=1)
def _shipped() -> tuple[dict, dict]:
    """({编号: Place}, {旧编号: 新编号})。读不出来当一处都没有：地图上别的照样要能用。"""
    from src.kibo.patrol_mesh.extract import MAPS

    def stop(region, what, x, _high, z):
        cx, cz, side = MAPS[region]
        return Stop(what, 4096 + (x - cx) * 8192 / side, 4096 - (z - cz) * 8192 / side)
    try:
        data = json.loads(SHIPPED.read_text(encoding="utf-8"))
        points, found = {id_of(point.sid): point for point in susu.load().points}, {}
        for id, boxes, high, needs, stops in data["places"]:
            point = points[id]
            found[id] = Place(id, point, KINDS[point.sub], boxes, high, tuple(needs), tuple(stop(point.region, *one) for one in stops),
                              swept.area(point.region, point.x, point.y) or ELSEWHERE)
        return found, dict(data["was"])
    except (OSError, *BROKEN):
        logger.warning("宝箱的资料读不出来，地图上先不画宝箱", exc_info=True)
        return {}, {}


@lru_cache(maxsize=4)
def places(region) -> tuple[Place, ...]:
    return tuple(place for place in _shipped()[0].values() if place.point.region == region)


@lru_cache(maxsize=4)
def sids(region) -> frozenset[str]:
    """画宝箱的时候，点位那一层要跳过的。"""
    return frozenset(place.point.sid for place in places(region))


def of(point) -> Place | None:
    """这个点是不是宝箱。看编号，不看种类：同一种里有的不出箱子。"""
    id = id_of(getattr(point, "sid", ""))
    return _shipped()[0].get(id) if id else None


# ---- 开过的 ----
def _backup(file=None) -> Path:
    file = file or FILE
    return file.with_name(file.name + ".bak")


def _latest(id) -> str:
    """旧编号换成现在的。改过两回的一路接到最新的。"""
    was, seen = _shipped()[1], set()
    while id in was and id not in seen:
        seen.add(id)
        id = was[id]
    return id


def _read(file=None) -> dict:
    """{编号: [什么时候, 谁标的]}，编号照文件里写的。正本没了、坏了就用备份，坏的改名留着；一时打不开的照样抛 OSError，不能当成没有。"""
    file = file or FILE
    for path in (file, _backup(file)):
        try:
            rows = json.loads(path.read_bytes())["opened"]
            for when, by in rows.values():
                if datetime.fromisoformat(when).tzinfo is None or not isinstance(by, str):
                    raise ValueError("字段不对")
            return rows
        except FileNotFoundError:
            continue
        except BROKEN:
            aside = path.with_name(f"{file.stem}.bad_{datetime.now(BEIJING):%Y%m%d_%H%M%S_%f}{path.suffix}")
            logger.warning("开过哪几处读不出来，改名留着：%s", aside.name)
            replace_file(path, aside)
    return {}


def _write(path, text) -> None:
    """先在旁边写好、落到盘上再换过去，断电也只会是旧的或者新的。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(path.name + ".tmp")
    with fresh.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    replace_file(fresh, path)


def _save(file, rows) -> None:
    """上一份好的留成 .bak，再换上新的。"""
    if file.exists():
        _write(_backup(file), file.read_text(encoding="utf-8"))
    _write(file, json.dumps({"schema": SCHEMA, "opened": rows}, ensure_ascii=False, indent=1))


def join(more, root) -> None:
    """把 more 文件夹里那本并进 root 里那本，同一处留 root 里那一笔。接回以前的号时用，见 account._join。再来一遍结果一样。"""
    file = Path(root) / FILE.name
    with _lock:
        have = _read(file)
        known = {_latest(id) for id in have}
        fresh = have | {id: row for id, row in _read(Path(more) / FILE.name).items() if _latest(id) not in known}
        if fresh != have or not file.exists():
            _save(file, fresh)


def opened() -> dict[str, tuple]:
    """开过的：编号（换成现在的）→ (什么时候, 谁标的)。打不开抛 OSError。"""
    with _lock:
        found = {}
        for id, row in _read().items():
            found.setdefault(_latest(id), tuple(row))
        return found


def mark(ids, on: bool, by: str = "你", when=None) -> None:
    """标成开过、改回没开，一次几处只写一次盘。已经标过的不改原来那一笔。写不进去抛 OSError，账不变。"""
    ids = {_latest(id) for id in ids}
    with _lock:
        if account.at(FILE.parent).moving:                  # 这会儿写的会跟着旧号的东西挪走，看着就是丢了
            raise OSError("正在换游戏号")
        rows = _read()
        if on:
            stamp = (when or datetime.now(BEIJING)).astimezone(BEIJING).isoformat(timespec="seconds")
            fresh = rows | {id: [stamp, by] for id in sorted(ids - {_latest(id) for id in rows})}
        else:
            fresh = {id: row for id, row in rows.items() if _latest(id) not in ids}       # 指到它的旧编号一起去掉，不然下次读又接回来
        if fresh == rows:
            return
        _save(FILE, fresh)
