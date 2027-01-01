"""大地图上画好、存下来的线：按图分开放，能列出来、改名、删掉；飞之前核对还能不能照着飞。画到一半的草稿也记在这里。

一条就是一个路线文件，名字就是文件名，跑图直接照它飞；里面另带着画的点（或框的一片）和当时算出来的结果，打开就能显示。
只读写 user_data/line_routes，不读画面，不产生键鼠输入。约定见 docs/spec/line-route.md。
"""
from __future__ import annotations

import json
import logging
import math
import re
import shutil
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep

from apmap.bsm.fsutil import replace as replace_file
from src.kibo.line_route import MAP_PX, Block, Change, LineRoute, Station, Trouble
from src.kibo.records import BEIJING

logger = logging.getLogger(__name__)
ROUTED = ("xysg", "fls")                    # 能自动跑的两张图
DRAFT = "草稿.json"
UNNAMED = Path("last") / "刚画的线.json"     # 没起名字就去飞的那条，每次换掉上一条，不进列表
NAME_MAX = 40
# 名字就是文件名，Windows 不收的都不行；.track、.keys 结尾的会和别的线、录制的配套文件撞上
_WRONG = re.compile(r'[\\/:*?"<>|\x00-\x1f]|^\.|\.$|\.(track|keys)$|^(con|prn|aux|nul|com\d|lpt\d)(\.|$)', re.IGNORECASE)


@dataclass(frozen=True)
class Line:
    """画的一条线，或者框的一片，和算出来的路线。"""
    route: LineRoute
    drawn: tuple = ()                       # 画的点（底图像素）；框出来的是空的
    box: tuple | None = None                # 框的那一片：左、上、右、下
    name: str = ""                          # 空的是还没存
    made: str = ""                          # 什么时候存的，北京时间


class Stuck(OSError):
    """一起存的几条没存成，退回时又有删不掉的。names：哪几条留下了；__cause__：没存成是因为什么。"""

    def __init__(self, names):
        super().__init__(f"有 {len(names)} 条撤不掉")
        self.names = names


def wrong_name(name) -> str:
    """名字为什么不能用，能用是空的。"""
    if not name.strip():
        return "先起个名字"
    if len(name) > NAME_MAX:
        return f"名字太长了，{NAME_MAX} 个字以内"
    if _WRONG.search(name):
        return '这个名字存不了，换一个。里面不能有 \\ / : * ? " < > |，也不能用点开头或结尾'
    return ""


def _file(folder, region, name) -> Path:
    return Path(folder) / region / f"{name}.json"


def path_of(folder, line) -> Path:
    return _file(folder, line.route.region, line.name)


def taken(folder, region, name) -> bool:
    """这张图上已经有一条叫这个的。大小写不同也算，Windows 上是同一个文件。"""
    return _file(folder, region, name).exists()


# ---- 读 ----
def _number(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("数不对")
    return value


def _points(rows):
    points = tuple((float(x), float(y)) for x, y in rows)
    if not all(0 <= v < MAP_PX for point in points for v in point):        # NaN 也过不了这一关
        raise ValueError("点在图外面")
    return points


def _route(data):
    def station(s):
        return Station(*_points([(s["x"], s["y"])])[0], str(s["name"]), _points([s["landing"]])[0] if s["landing"] else None)
    return LineRoute(
        str(data["region"]), _number(data["scale"]),
        tuple(Block(station(b["station"]), _points(b["points"]), b["jump"] is True, _number(b["metres"]), _number(b["seconds"]), tuple(b["seen"]))
              for b in data["blocks"]),
        tuple(Change(str(c["kind"]), str(c["why"]), _points(c["line"]), _points(c["route"]), _number(c["off_m"])) for c in data["changes"]),
        tuple(Trouble(str(t["kind"]), str(t["why"]), str(t["fix"]), _points(t["line"])) for t in data["troubles"]),
        tuple(data["seen"]), tuple((key, str(why)) for key, why in data["missed"]), data["exact"] is True,
        _number(data.get("clearance", 0.)), data["any_mode"] is True)          # 1.1.1 和更早存的没有这一项，看到几处算得不准：当成 0 米，和谁都对不上，一定重新算


@lru_cache(maxsize=2048)                    # 比一次能导进来的多，不然每列一次都要全部重读
def _read(path, region, _changed):
    """文件没改过就不重读。_changed 是它最后一次改动的时间和大小：紧接着改的，时间会一样。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    kept, route = data["line"], _route(data["line"]["route"])
    if not data["region"] == route.region == region or not route.blocks:
        raise ValueError("不是这张图的线")
    return Line(route, _points(kept["drawn"]), tuple(map(_number, kept["box"])) if kept["box"] else None, path.stem, str(kept["made"]))


def lines(folder, region):
    """这张图上存下来的，新的在前；另外还有几个文件读不出来。"""
    found, bad = [], 0
    for path in (Path(folder) / region).glob("*.json"):
        if path.name.endswith((".track.json", ".keys.json")):
            continue
        try:
            now = path.stat()
            found.append(_read(path, region, (now.st_mtime_ns, now.st_size)))
        except Exception:                   # 坏成什么样都有可能，一个坏的不能让整张列表出不来
            bad += 1
    found.sort(key=lambda line: [int(part) if k % 2 else part.casefold() for k, part in enumerate(re.split("([0-9]+)", line.name))])      # 一起导进来的时间一样，照名字排，10 在 2 后面
    return sorted(found, key=lambda line: line.made, reverse=True), bad


# ---- 存、改名、删 ----
def write(path, line):
    """写路线文件和它的配套轨迹。先在旁边写好再换上去，写到一半断了，原来那份还在。"""
    path = Path(path)
    if path.with_suffix(".keys.json").exists():        # 有按键记录的是录制，盖掉就找不回来了
        raise ValueError("已经有一份同名的录制，换个名字再存")
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent, prefix=".", ignore_cleanup_errors=True) as spare:
        made = line.route.save(Path(spare) / path.name)
        data = json.loads(made.read_text(encoding="utf-8"))
        data["line"] = dict(made=line.made, drawn=line.drawn, box=line.box, route=asdict(line.route))
        made.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        for suffix in (".track.json", ".json"):
            replace_file(made.with_suffix(suffix), path.with_suffix(suffix))
    return path


def save(folder, line, name):
    """用这个名字存下来，返回存好的那条。同名的直接换掉，要不要换由界面先问。"""
    line = replace(line, name=name, made=line.made or datetime.now(BEIJING).isoformat(timespec="seconds"))
    write(path_of(folder, line), line)
    return line


def _free(folders, region, name) -> str:
    """没人用的名字：有了就在后面加编号。只剩配套文件的也算有，那是别人的录制。"""
    fresh, k = name, 2
    while any(_file(folder, region, fresh).with_suffix(suffix).exists() for folder in folders for suffix in (".json", ".track.json", ".keys.json")):
        fresh, k = f"{name[:NAME_MAX - len(str(k)) - 1].rstrip()} {k}", k + 1
    return fresh


def save_all(folder, lines):
    """一起存好几条，名字照 line.name，重名的加编号。先全部在旁边写好再换上去，中间出错就一条都不留；真有删不掉的，抛 Stuck。"""
    folder, made = Path(folder), datetime.now(BEIJING).isoformat(timespec="seconds")
    folder.mkdir(parents=True, exist_ok=True)
    kept, moved = [], []
    with TemporaryDirectory(dir=folder, prefix=".", ignore_cleanup_errors=True) as spare:
        try:
            for line in lines:
                line = replace(line, name=_free((folder, spare), line.route.region, line.name), made=made)
                write(path_of(spare, line), line)
                kept.append(line)
            for line in kept:
                path = path_of(folder, line)
                path.parent.mkdir(exist_ok=True)
                for suffix in (".track.json", ".json"):
                    moved.append(path.with_suffix(suffix))
                    replace_file(path_of(spare, line).with_suffix(suffix), moved[-1])
        except Exception as error:
            if left := _take_back(moved):
                raise Stuck(left) from error
            raise
    return kept


def _take_back(paths):
    """删掉刚换上去的，返回还剩哪几条。刚写好的文件常被杀毒软件占住一会儿：先把能删的都删了，歇一下再试剩下的。"""
    left = sorted(paths, key=lambda path: path.name.endswith(".track.json"))      # 路线文件先删：它不在，清单里就没有这一条
    for nap in (0., .05, .1, .2, .4, .8):
        sleep(nap)
        left = [path for path in left if not _gone(path)]
        if not left:
            break
    return [path.stem for path in left if not path.name.endswith(".track.json")]


def _gone(path):
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def rename(folder, line, name):
    """先存新的再删旧的，中途断了也不会丢。"""
    old, new = path_of(folder, line), save(folder, line, name)
    if not old.samefile(path_of(folder, new)):         # 只改了大小写的是同一个文件，删旧的会把新的也删了
        remove(folder, line)
    return new


def remove(folder, line):
    path = path_of(folder, line)
    for suffix in (".json", ".track.json"):
        path.with_suffix(suffix).unlink(missing_ok=True)
    _forget(path)


def _forget(path):
    """跑图照它飞过以后，旁边会多一个转好的回放文件夹，随时能再转，跟着一起删。"""
    shutil.rmtree(path.with_name(path.stem + ".replay"), ignore_errors=True)


# ---- 飞之前 ----
def to_fly(folder, line) -> Path:
    """存成跑图能直接飞的文件。有名字的写回它自己那份，没名字的放在列表外面。"""
    if line.name:
        return write(path_of(folder, line), line)
    path = Path(folder) / UNNAMED
    _forget(path)                                      # 每飞一次都是一条新的，上一条转好的留着没用
    return write(path, line)


def same_height(route, clearance) -> bool:
    """这条是不是照这个离地高度算的。没有地形数据时高度不起作用，都算是。"""
    return not route.exact or route.clearance == clearance


def still_flies(world, route) -> bool:
    """原样照着飞还行不行：离地多高没改过，每一段都还能直着飞，每一块也还是从那个传送点飞过来。禁飞区、首领领地、地形更新过，就可能不行了。"""
    if route.exact != (world.ground is not None):      # 存的时候没有地形数据、现在有了，或者反过来：山和用时都得重新算
        return False
    if not same_height(route, world.clearance):        # 看得到哪些、要飞多久都跟着高度变
        return False
    last = None
    for block in route.blocks:
        first, station = block.points[0], world.station(*block.points[0])
        if station is None or station.spot != block.station.spot or not block.jump and not world.clear(last, first):
            return False
        if not all(world.clear(a, b) for a, b in zip(block.points, block.points[1:])):
            return False
        last = block.points[-1]
    return bool(route.blocks)


# ---- 草稿 ----
def keep_draft(folder, drafts):
    """记下两张图上画的，软件关了下次还在。一笔都没有就把文件删掉。"""
    with drafts.lock:
        rows = {region: [[(round(x, 2), round(y, 2)) for x, y in stroke] for stroke in strokes] for region, strokes in drafts.strokes.items() if strokes}
    path = Path(folder) / DRAFT
    if not rows:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    spare = path.with_suffix(".tmp")
    spare.write_text(json.dumps(rows), encoding="utf-8")
    replace_file(spare, path)


def recall_draft(folder, drafts):
    """把上次画的放回地图上。已经画了新的那张图不动；读不出来就当没有。"""
    try:
        rows = json.loads((Path(folder) / DRAFT).read_text(encoding="utf-8"))
        for region in ROUTED:
            if not drafts.snapshot(region).points:
                for stroke in rows.get(region, ()):
                    drafts.commit(region, stroke)      # 越界的、不是数的它自己会拦
    except FileNotFoundError:
        pass
    except Exception:                                  # 软件打开时就会读，坏成什么样都不能让大地图打不开
        logger.warning("上次画的线读不出来，当作没有")
