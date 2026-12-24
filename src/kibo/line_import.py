"""把更好的地图（APbetterMap）里画的线搬过来：认它的存档、路线文件和分享码，一条条核对，说清哪条用不了、为什么。

文件是别人给的，只当材料看：限大小、限条数、限点数，字段一样样核对，名字洗干净才拿去当文件名。旧软件的文件只读。
两边的底图是同一张，点原样照抄，不用换算。约定见 docs/spec/line-route.md。
"""
from __future__ import annotations

import ctypes
import json
import logging
import math
import os
import re
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple

from apmap.bsm import store as old
from apmap.bsm.mapdata import REGIONS
from apmap.bsm.migrate import _plain_stat, _user_folders
from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import line_store, place_text
from src.kibo.line_route import MAP_PX
from src.kibo.line_store import NAME_MAX, ROUTED

logger = logging.getLogger(__name__)
MAX_BYTES = 20 << 20
MAX_TEXT = 2 << 20                          # 存着分享码的 .txt，旧软件自己也只收这么大
MAX_LINES = 1000                            # 不一样的线。旧软件一张图最多画 300 条，两张图加上存过又擦掉的，够了
MAX_COPIES = (old.SAVED_ROUTE_LIMIT + 1) * old.MAX_STROKES * len(REGIONS)      # 旧软件「存一份」是把图上的全抄一遍，存得勤的一条线能有五十份，所以先并掉一样的再数。这个只拦故意塞的
MAX_CODES = 50
MAX_CODE_POINTS = 200000                    # 一段码不到一千个字，却能解出几十万个点，不拦会把内存吃光
MAX_POINTS = 4096                           # 和在这里画线一样多；旧软件一条最多 3000
MAX_KM = 50.                                # 整张图飞一遍也才十几公里。再长的不是人画的，算起来会把电脑拖住
SAVES = "user.json", "user.json.bak"        # 旧软件自己也是存档坏了就用旁边的备份
UNNAMED = "旧地图的线"
NOT_OURS = "这不是更好的地图的文件，里面没有它画的线"
APP_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{CE99802E-D3F0-40E7-81D5-F3B0EB2DC3C5}_is1"      # apmap/installer 里的 AppId
_CODE = re.compile(re.escape(old.SHARE_PREFIX) + r"[A-Za-z0-9_-]*")


class Bad(ValueError):
    """整份都用不了。里面那句话直接给用户看。"""


@dataclass(frozen=True)
class Found:
    """旧地图里的一条线。why 不是空的就用不了。"""
    name: str
    region: str
    points: tuple = ()
    why: str = ""
    part: bool = False                      # 一条有名字的路线分几笔画的，这是其中一笔

    @property
    def metres(self):
        return sum(math.dist(a, b) for a, b in zip(self.points, self.points[1:])) * METERS_PER_PIXEL.get(self.region, 0.)


class Haul(NamedTuple):
    """一份里认出来的。"""
    lines: list
    same: int = 0                           # 有几条是重复的，没列
    spare: bool = False                     # 存档读不了，看的是旧软件自己留的备份，可能旧一点


# ---- 三种来源 ----
def from_folder(folder):
    """旧软件的文件夹。点进了里面的 data，或者只点到外面一层，也行。"""
    folder = Path(folder)
    for data in (folder / "data", folder, folder / "APbetterMap" / "data"):
        files = [data / name for name in SAVES if (data / name).is_file()]
        for path in files:
            try:
                raw = _parse(_read(path))
                if not isinstance(raw, dict):
                    raise Bad(NOT_OURS)
            except Bad:
                if path == files[-1]:
                    raise
            else:
                return _all(raw, folder.name)._replace(spare=path.name != SAVES[0])
    raise Bad("这个文件夹里没有找到旧地图画的线。要选的是装旧地图的那个文件夹，里面有一个叫 data 的文件夹")


def from_file(path):
    path = Path(path)
    if path.suffix.lower() == ".txt":
        try:
            return from_code(_read(path, MAX_TEXT).decode("utf-8-sig"))
        except UnicodeDecodeError:
            raise Bad("这个文件坏了，读不出来") from None
    return _all(_parse(_read(path)), re.sub(r"(\.apbroute)?\.json$", "", path.name, flags=re.IGNORECASE))


def from_code(text):
    """分享码。多半是从评论里连着别的话一起复制的，只挑出码来；有几段就都要。"""
    codes = list(dict.fromkeys(_CODE.findall(text)))
    if not codes:
        if old.MARKER_PREFIX in text:
            raise Bad("这是标点的分享码，不是路线的。这里只收路线")
        if re.search(r"APBR\d", text):
            raise Bad("这是更新版本的旧地图做的分享码，现在还认不出来")
        raise Bad(f"这里面没有路线的分享码。它是 {old.SHARE_PREFIX} 开头的一长串")
    if len(codes) > MAX_CODES:
        raise Bad(f"里面有 {len(codes)} 段分享码，一次最多 {MAX_CODES} 段，分几次来")
    return _once(_decoded(codes))


def _decoded(codes):
    """一段一段解，解一段交一段：外面数着，超了就不再往下解。"""
    points = 0
    for code in codes:
        try:
            route = old.decode_share_route(code)
        except ValueError:
            raise Bad("这段分享码读不出来，多半是没复制全。回去整段再复制一次") from None
        points += sum(len(stroke["points"]) for stroke in route["strokes"])
        if points > MAX_CODE_POINTS:
            raise Bad("这些分享码里的点太多了，一次少粘几段")
        yield from _named(route["region"], route["strokes"], route.get("name"), UNNAMED)


def _read(path, limit=MAX_BYTES):
    try:
        with path.open("rb") as file:
            size = os.fstat(file.fileno()).st_size
            data = file.read(limit + 1) if size <= limit else b""
    except OSError as error:
        raise Bad("这个文件读不了。旧地图还开着的话，先关掉再试") from error
    if size > limit or len(data) > limit:
        raise Bad(f"这个文件太大了，有 {max(size, len(data)) / 2 ** 20:.0f} MB，最多收 {limit >> 20} MB。画的线不会有这么大，看看是不是选错了")
    return data


def _parse(data):
    try:
        return json.loads(data.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise Bad("这个文件坏了，读不出来") from None


def _all(raw, called):
    """认出是哪一种文件，把里面的线都拿出来。called：文件里没写名字时叫什么。"""
    kind = raw.get("kind") if isinstance(raw, dict) else None
    if kind == old.MARKER_KIND:
        raise Bad("这个文件里是标点，不是路线。这里只收路线")
    version, newest = (raw.get("version"), old.ROUTE_VERSION if kind == old.ROUTE_KIND else 1) if kind else (None, 1)
    ours = (raw.get("app") == old.ROUTE_APP if kind == old.ROUTE_KIND else kind == old.EXPORT_KIND) and type(version) is int and version > 0
    if kind is None:                                            # 旧软件自己的存档，不写是哪一种
        ours = isinstance(raw, dict) and ("drawings" in raw or "saved_routes" in raw)
    if not ours:
        raise Bad(NOT_OURS)
    if version is not None and version > newest:
        raise Bad("这是更新版本的旧地图存的，现在还认不出来。先看看 ok-kibo 有没有新版本")
    if kind == old.ROUTE_KIND:
        if not isinstance(raw.get("strokes"), list):
            raise Bad("这个文件里的线读不出来")
        return _once(_named(raw.get("region"), raw["strokes"], raw.get("name"), called))
    return _once(_kept(raw))


def _kept(raw):
    """存过的在前：图上那条和它一模一样时，留有名字的这一份。"""
    for region, entries in _pairs(raw.get("saved_routes")):
        for each in entries if isinstance(entries, list) else [entries]:
            each = each if isinstance(each, dict) else {}
            yield from _named(region, each.get("strokes"), each.get("name"), UNNAMED)
    for region, strokes in _pairs(raw.get("drawings")):
        yield from _named(region, strokes, None, UNNAMED)


def _pairs(table):
    return table.items() if isinstance(table, dict) else ()


# ---- 一条条核对 ----
def _named(region, strokes, name, spare):
    """一条命名路线里的每一笔。旧软件里笔和笔之间是断开的，所以一笔算一条，不替人家连起来。"""
    strokes = strokes if isinstance(strokes, list) else [None]
    if not strokes:
        return
    several, own = len(strokes) > 1, _clean(name)
    name = own or _clean(spare) or UNNAMED
    for k, stroke in enumerate(strokes, 1):
        label = stroke.get("label") if isinstance(stroke, dict) else None
        mark = _clean(label[:old.ROUTE_LABEL_LIMIT]) if isinstance(label, str) else ""
        one = _one(_with(name, mark or str(k)) if several else name, region if isinstance(region, str) else "", stroke)
        if name == UNNAMED and one.points and (place := place_text.beside(one.region, *one.points[0])):
            called = f"{one.name}（{place}一带）"                 # 一堆「旧地图的线」分不出哪条是哪条
            one = replace(one, name=one.name if line_store.wrong_name(called) else called)
        yield replace(one, part=several and bool(own))


def _one(name, region, stroke):
    raw, points = stroke.get("points") if isinstance(stroke, dict) else None, ()
    if not isinstance(raw, list):
        why = "这条线的内容坏了，读不出来"
    elif len(raw) > MAX_POINTS:
        why = f"点太多了，有 {len(raw)} 个，一条最多 {MAX_POINTS} 个"
    elif not all(isinstance(p, list) and len(p) == 2 and all(map(old._number, p)) for p in raw):
        why = "这条线的内容坏了，读不出来"
    elif not all(0 <= v <= MAP_PX for p in raw for v in p):
        why = "有的地方画在地图外面"
    else:
        points, why = tuple(tuple(min(float(v), MAP_PX - .01) for v in p) for p in raw), ""      # 旧软件画到边上会停在 8192，这里要比它小
    found = Found(name, region, points, why)
    if region not in REGIONS:
        why = "认不出是哪张图"
    elif region not in ROUTED:
        why = f"{REGIONS[region]}不能自动跑，画不了线"
    elif not why and len(set(points)) < 2:
        why = "只有一个点，连不成线"
    elif not why and found.metres > MAX_KM * 1000:
        why = f"太长了，有 {found.metres / 1000:.0f} 公里，一条最多 {MAX_KM:.0f} 公里"
    return replace(found, why=why)


def _once(rows):
    """一样的只留头一份。边认边数，超了马上停，后面的不看了。"""
    kept, n = {}, 0
    for n, one in enumerate(rows, 1):
        kept.setdefault(_same(one.region, one.points) if one.points else n, one)
        if len(kept) > MAX_LINES or n > MAX_COPIES:
            raise Bad(f"里面的线太多了，一次最多 {MAX_LINES} 条。在旧地图里用「导出路线」分开存，再一份份导")
    if not n:
        raise Bad("这里面没有画过线")
    return Haul(list(kept.values()), n - len(kept))


def _same(region, points):
    """两条是不是同一条，看这个。分享码只留整数，所以都按整数比：差不到半米。"""
    return region, tuple((round(x), round(y)) for x, y in points)


def _clean(name):
    """名字会变成文件名：去掉看不见的字、Windows 不收的字。洗完还是不行就当没有。"""
    if not isinstance(name, str):
        return ""
    name = "".join(ch if ch.isprintable() and ch not in '\\/:*?"<>|' else " " for ch in name[:400])
    name = " ".join(name.split())[:NAME_MAX].strip(" .")
    return "" if line_store.wrong_name(name) else name


def _with(name, mark):
    return f"{name[:NAME_MAX - len(mark) - 1].rstrip()} {mark}"


def known(folder, found):
    """每一条以前导过没有：导过的写它现在叫什么，没有是空的。"""
    kept = {_same(region, line.drawn): line.name for region in {one.region for one in found} & {*ROUTED} for line in line_store.lines(folder, region)[0] if line.drawn}
    return [kept.get(_same(one.region, one.points), "") if not one.why else "" for one in found]


# ---- 旧软件装在哪 ----
def find():
    """在几处常见的地方找旧软件，返回它们的文件夹。只看有没有那个存档，不打开。"""
    places = list(_installed())
    for parent in dict.fromkeys(_parents()):
        try:
            with os.scandir(parent) as entries:
                for each in entries:
                    if "apbettermap" in each.name.casefold() or "蓝原" in each.name:
                        places += [Path(each.path), Path(each.path) / "APbetterMap"]       # 压缩包里自己套着一层，「全部解压」出来外面还有一层
        except OSError:
            pass
    # _plain_stat 不认只在网盘上的占位文件：一碰就会去下载
    return list(dict.fromkeys(path for path in places if any(_plain_stat(path / "data" / name, stat.S_ISREG) for name in SAVES)))


def _installed():
    """安装版登记在哪个文件夹。"""
    import winreg
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, APP_KEY) as key:
                yield Path(winreg.QueryValueEx(key, "InstallLocation")[0])
        except OSError:
            pass


def _parents():
    """常见的几处：默认的安装位置、桌面、下载、ok-kibo 旁边、每个本机硬盘的最外面。"""
    yield Path(os.environ.get("LOCALAPPDATA", "")) / "Programs"
    yield from _user_folders()
    yield Path.cwd().parent
    yield from (Path(drive) for drive in os.listdrives() if ctypes.windll.kernel32.GetDriveTypeW(drive) == 3)
