"""本机游戏数据包：地形、水面、碰撞体、传送点高度。只读文件，不产生任何键鼠输入。

数据由 tools/build_game_data.py 从本机解包产物生成，放在 user_data/game_data/<资源版本>/，只留本机，不提交。
本机没做过的，用随软件带的那份（data_pack.py），展开成同样的文件夹，读出来一样。
都没有时所有函数返回 None，调用方按原来的方式飞。约定见 docs/spec/exact-terrain-flight.md、docs/spec/data-pack.md。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2] / "user_data" / "game_data"
SCHEMA = 1
UNIT_M = .02            # 高度按 2 厘米一档存成 int16
NODATA = -32768
WATER, NO_TERRAIN, SOLID = 1, 2, 4   # flags 的位：水面、没有地形、宽的石头或建筑顶
MAP_PX = 8192


@dataclass(frozen=True)
class Grid:
    """1 米一格的高度图。values[iz, ix] 对应世界 x∈[x0+ix, x0+ix+1)、z∈[z0+iz, z0+iz+1)。"""
    x0: float
    z0: float
    cell: float
    values: np.ndarray

    def _index(self, xs, zs):
        i = np.floor((np.asarray(xs, np.float64) - self.x0) / self.cell).astype(np.int64)
        j = np.floor((np.asarray(zs, np.float64) - self.z0) / self.cell).astype(np.int64)
        ok = (i >= 0) & (j >= 0) & (i < self.values.shape[1]) & (j < self.values.shape[0])
        return i, j, ok

    def sample(self, xs, zs):
        """世界坐标数组 → 高度（米）；没有数据、图外为 NaN。"""
        i, j, ok = self._index(xs, zs)
        out = np.full(i.shape, np.nan, np.float64)
        raw = np.asarray(self.values[j[ok], i[ok]])
        out[ok] = np.where(raw == NODATA, np.nan, raw * UNIT_M)
        return out

    def _point(self, x, z):
        """一个点的高度和格子。挑落脚点时要查几千遍，不为单点建数组。"""
        if x is None or z is None or not self.cell:
            return None, None
        i, j = (float(x) - self.x0) / self.cell, (float(z) - self.z0) / self.cell
        # 先判范围再取整，负的小数不能落到第零格，非有限数也不能当坐标。
        if not (0 <= i < self.values.shape[1] and 0 <= j < self.values.shape[0]):
            return None, None
        index = int(j), int(i)
        if self.values.dtype != np.int16:      # 非标准高度表仍照原来的精度换算
            value = float(self.sample([x], [z])[0])
            return (None if math.isnan(value) else value), index
        raw = int(self.values[index])
        return (None if raw == NODATA else raw * UNIT_M), index

    def at(self, x, z):
        return self._point(x, z)[0]


@dataclass(frozen=True)
class Place:
    """传送点：落地坐标（世界米）。"""
    x: float
    y: float
    z: float
    name: str = ""


@dataclass
class RegionData:
    region: str
    version: str
    centre: tuple           # (世界 x, 世界 z)，地图中心
    side: float             # 地图边长（米）
    ground: Grid            # 地形和水面
    surface: Grid           # 再加上宽的石头、屋顶、城市地面
    flags: np.ndarray
    solids: object          # colliders.Table
    limit_y: float | None   # 飞行限高面
    places: tuple = field(default_factory=tuple)

    def world(self, px, py):
        cx, cz = self.centre
        return cx + (px - MAP_PX / 2) * self.side / MAP_PX, cz + (MAP_PX / 2 - py) * self.side / MAP_PX

    def pixel(self, x, z):
        cx, cz = self.centre
        return MAP_PX / 2 + (x - cx) * MAP_PX / self.side, MAP_PX / 2 - (z - cz) * MAP_PX / self.side

    @property
    def scale(self):
        return self.side / MAP_PX


def _manifest(folder):
    """读得懂、文件齐全才算数。只核对大小；sha256 由生成工具和 verify() 核对，开飞时不重算。"""
    try:
        data = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        if data.get("schema") != SCHEMA or not str(data["version"]).isdigit():
            return None
        for name, row in data["files"].items():
            if Path(name).name != name or (folder / name).stat().st_size != row["bytes"]:
                return None
        return data
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def packages(root=None):
    """本机可用的数据包，新版本在前：[(版本号, 目录, manifest)]。没指定去哪找时，软件带着新的、还没展开过的先展开。"""
    if root is None:
        from src.kibo import data_pack
        data_pack.prepare()
    return _scan(ROOT if root is None else Path(root))


def _scan(root):
    found = []
    try:
        folders = [p for p in root.iterdir() if p.is_dir()]
    except OSError:
        return []
    for folder in folders:
        data = _manifest(folder)
        if data is not None:
            found.append((int(data["version"]), folder, data))
    return sorted(found, key=lambda row: -row[0])


@lru_cache(maxsize=4)
def _load(region, folder):
    return _read(region, folder)


def _read(region, folder, solid=True):
    """solid=False：不读碰撞体，那一份 solids 是 None。"""
    from src.kibo.colliders import Table
    folder = Path(folder)
    data = _manifest(folder)
    if data is None or region not in data["regions"]:
        return None
    row = data["regions"][region]

    def grid(name):
        values = np.load(folder / f"{region}-{name}.npy", mmap_mode="r", allow_pickle=False)
        return Grid(float(row["x0"]), float(row["z0"]), float(row["cell"]), values)

    ground, surface = grid("ground"), grid("surface")
    flags = np.load(folder / f"{region}-flags.npy", mmap_mode="r", allow_pickle=False)
    if (ground.values.dtype != np.int16 or ground.values.ndim != 2
            or not ground.values.shape == surface.values.shape == flags.shape):
        return None
    places = tuple(Place(float(p["x"]), float(p["y"]), float(p["z"]), str(p.get("name") or ""))
                   for p in json.loads((folder / "places.json").read_text(encoding="utf-8")).get(region, ())
                   if p["y"])    # 高度恰好是 0 的是表里没填（弗利斯有三个），不能当地面用
    limit = row.get("limit_y")
    return RegionData(region, str(data["version"]), (float(row["cx"]), float(row["cz"])), float(row["side"]),
                      ground, surface, flags, Table.load(folder / f"{region}-solids.npz") if solid else None,
                      None if limit is None else float(limit), places)


def _try(region, folder):
    try:
        return _load(region, str(folder))
    except Exception:
        return None  # 截断、损坏的文件只当没有数据包


def load(region, root=None):
    """这张图的数据；没有、坏了都返回 None。清单说有却读不出来，是随软件带的那份的，先让 data_pack 核一遍、重装坏了的。"""
    for _, folder, card in packages(root):
        data = _try(region, folder)
        if data is None and root is None and region in card["regions"]:
            from src.kibo import data_pack
            if data_pack.mend(folder, region):
                data = _try(region, folder)
        if data is not None:
            return data
    return None


def light(region, root=None):
    """只要地面、水面、传送点的用这个：碰撞体一张图占 65 到 70 MB，还要读 0.3 秒，这里不读，solids 是 None。
    高度图是从文件映射的，不占内存。读不出来的照 load 那样办，该重装的重装。"""
    for _, folder, card in packages(root):
        if region not in card["regions"]:
            continue
        try:
            data = _read(region, folder, solid=False)
        except Exception:
            data = None
        if data is not None:
            return data
        break
    return load(region, root)


def verify(folder):
    """逐个文件核对 sha256，返回对不上的文件名。生成之后和怀疑损坏时用。"""
    import hashlib
    folder = Path(folder)
    data = _manifest(folder)
    if data is None:
        return ["manifest.json"]
    return [name for name, row in data["files"].items()
            if hashlib.sha256((folder / name).read_bytes()).hexdigest() != row["sha256"]]
