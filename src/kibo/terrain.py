"""离线地图颜色层级。网格每格四个地图像素，255 表示未知。"""
from functools import lru_cache
from math import ceil, dist
from pathlib import Path

import cv2
import numpy as np

CACHE = Path(__file__).resolve().parents[2] / "user_data/terrain"
# 随安装包发布的地势网格（只有地图几何）；本机没生成过时用它，安装版才和开发测试一样有地势提示（Claude 2026-12-10）
BUNDLED = Path(__file__).resolve().parents[2] / "assets/terrain"


def grid_file(region):
    local = CACHE / f"{region}.npz"
    return local if local.is_file() else BUNDLED / f"{region}.npz"
STEP = 4
UNKNOWN = 255


class Terrain:
    def __init__(self, levels, rock):
        self.levels = levels
        self.rock = rock

    @classmethod
    def extract(cls, image, valid):
        b, g, r = cv2.split(cv2.medianBlur(image, 5).astype(np.int16))
        land = valid & (g > 38) & (g < 244)
        green = land & (g > r + 8) & (g > b + 8)
        cream = land & (r >= g - 9) & (g > b + 10)
        rock = land & (np.maximum.reduce([r,g,b]) - np.minimum.reduce([r,g,b]) <= 15)
        levels = np.full(g.shape, UNKNOWN, np.uint8)
        levels[green] = np.digitize(g[green], [108, 135, 158, 182])
        levels[cream] = 4 + (g[cream] > 177).astype(np.uint8)
        return cls(levels, rock)

    def point(self, x, y):
        i, j = int(y // STEP), int(x // STEP)
        if 0 <= i < self.levels.shape[0] and 0 <= j < self.levels.shape[1]:
            return int(self.levels[i,j]), bool(self.rock[i,j])
        return UNKNOWN, False

    def crossed_levels(self, a, b):
        for x, y in self._crossed_cells(a, b):
            yield self.point(x, y)[0]

    @staticmethod
    def _crossed_cells(a, b):
        # 每个穿过的网格取一个中点，短暂擦过的角落也要计入。
        for _, xy in Terrain._cell_entries(a, b):
            yield xy

    @staticmethod
    def _cell_entries(a, b):
        cuts = {0., 1.}
        for start, end in zip(a, b):
            low, high = sorted((start, end))
            for line in range((int(low // STEP)+1)*STEP, ceil(high), STEP):
                cuts.add((line-start)/(end-start))
        times = sorted(cuts)
        for left, right in zip(times, times[1:]):
            t = (left + right) / 2
            yield left, tuple(u + (v-u)*t for u, v in zip(a, b))

    def segment(self, a, b):
        """按行进方向统计层界、进入岩石次数和累计上跨级数。"""
        n = max(1, ceil(dist(a,b) / STEP))
        x = np.floor(np.linspace(a[0], b[0], n+1) / STEP).astype(int)
        y = np.floor(np.linspace(a[1], b[1], n+1) / STEP).astype(int)
        valid = (x>=0)&(y>=0)&(x<self.levels.shape[1])&(y<self.levels.shape[0])
        y = y.clip(0,self.levels.shape[0]-1)
        x = x.clip(0,self.levels.shape[1]-1)
        levels = np.where(valid,self.levels[y,x],UNKNOWN).astype(np.int16)
        d = np.diff(levels)
        d[(levels[1:]==UNKNOWN)|(levels[:-1]==UNKNOWN)] = 0
        rock = valid & self.rock[y,x]
        return int(np.count_nonzero(d)), int(np.count_nonzero(rock[1:] & ~rock[:-1])), int(d.clip(0).sum())

    def ahead(self, a, b):
        """相对脚下已知层级，取前方最高处；同一层反复上下只预留一次净空。"""
        return self.max_rise([a, b], dist(a, b))

    def max_rise(self, points, meters, scale=1.):
        """沿折线按米截断，相对起点统计最高层差和岩障。"""
        points = iter(points)
        start = next(points, None)
        if start is None:
            return True, 0
        base, rock = self.point(*start)
        rock |= base == UNKNOWN
        rise = 0
        for end in points:
            length = dist(start, end) * scale
            if not length:
                continue
            fraction = min(1., meters / length)
            stop = tuple(u + fraction * (v-u) for u, v in zip(start, end))
            for xy in (*self._crossed_cells(start, stop), stop):
                level, obstacle = self.point(*xy)
                rock |= obstacle or level == UNKNOWN
                if base != UNKNOWN and level != UNKNOWN:
                    rise = max(rise, level-base)
            meters -= length
            if meters <= 0:
                break
            start = end
        return rock, rise

    def green_profile(self, points, meters, scale):
        """按入格距离统计首处岩石、相对首个绿色层级的最大升幅和降幅。"""
        first_rock = float("inf")
        base = None
        rise = drop = 0
        travelled = 0.

        def observe(xy, distance):
            nonlocal first_rock, base, rise, drop
            level, rock = self.point(*xy)
            if rock:
                first_rock = min(first_rock, distance)
            if level in range(4):
                if base is None:
                    base = level
                rise = max(rise, level - base)
                drop = max(drop, base - level)

        points = iter(points)
        start = next(points, None)
        if start is not None:
            observe(start, 0.)
        for end in points:
            length = dist(start, end) * scale
            if not length:
                continue
            span = min(length, meters - travelled)
            stop = tuple(u + (v-u)*span/length for u, v in zip(start, end))
            for fraction, xy in self._cell_entries(start, stop):
                observe(xy, travelled + span*fraction)
            travelled += span
            observe(stop, travelled)
            if travelled >= meters:
                break
            start = end
        return first_rock, rise, drop

    def green_rise(self, points, meters, scale=1.):
        return self.green_profile(points, meters, scale)[:2]

    def edges(self):
        edge = np.zeros_like(self.rock)
        for axis in (0,1):
            a = self.levels.swapaxes(0,axis)
            rock = self.rock.swapaxes(0,axis)
            change = ((a[1:]!=a[:-1]) & (a[1:]!=UNKNOWN) & (a[:-1]!=UNKNOWN)) | (rock[1:]!=rock[:-1])
            view = edge.swapaxes(0,axis)
            view[1:] |= change
            view[:-1] |= change
        return edge


@lru_cache(maxsize=3)
def approved(region):
    if region not in ("xysg","fls","xll"):
        return None
    try:
        with np.load(grid_file(region)) as data:
            if bool(data["approved"]):
                return Terrain(data["levels"], data["rock"])
    except (OSError, ValueError, KeyError):
        pass
    return None

@lru_cache(maxsize=3)
def height_levels(region):
    """只用于「离地高度可信」判断（相对触地层 ±1）的层级网格，不论是否通过撞墙审核。
    新芽山谷撞墙 AUC 0.600 未通过避障审核，但层级颜色仍能表示相对高低；避障成本仍只用 approved()。Claude 2026-12-08"""
    if region not in ("xysg","fls","xll"):
        return None
    try:
        with np.load(grid_file(region)) as data:
            return Terrain(data["levels"], data["rock"])
    except (OSError, ValueError, KeyError):
        return None

@lru_cache(maxsize=3)
def display_grid(region):
    if region in ("xysg", "fls", "xll"):
        try:
            with np.load(grid_file(region)) as data:
                return Terrain(data["levels"], data["rock"])
        except (OSError, ValueError, KeyError):
            pass


@lru_cache(maxsize=3)
def overlay(region):
    from PIL import Image
    grid = display_grid(region)
    if grid is None:
        return None
    rgba = np.zeros((*grid.levels.shape, 4), dtype=np.uint8)
    palette = [(250,220,120,32), (251,203,94,48), (252,172,67,64),
               (248,134,51,84), (223,88,37,108), (180,52,32,128)]
    for level, color in enumerate(palette):
        rgba[grid.levels == level] = color
    rgba[grid.edges() & (grid.levels != UNKNOWN)] = (138,67,26,155)
    rgba[grid.rock] = (99,69,132,166)
    return Image.fromarray(rgba)


def mountain_spans(region, points):
    grid = display_grid(region)
    spans = []
    if grid is None:
        return spans
    for a, b in zip(points, points[1:]):
        n = max(1, ceil(dist(a, b) / STEP))
        prev = a
        level, rock = grid.point(*a)
        start = None
        for i in range(1, n + 1):
            pos = tuple(v + (w-v)*i/n for v,w in zip(a,b))
            nxt, obstacle = grid.point(*pos)
            crossing = rock or obstacle or (UNKNOWN not in (level,nxt) and level != nxt)
            if crossing and start is None:
                start = prev
            elif not crossing and start is not None:
                spans.append((start, prev))
                start = None
            prev, level, rock = pos, nxt, obstacle
        if start is not None:
            spans.append((start,b))
    return spans


def canopy_extra(region, x, y):
    """实跑树冠周围预留提前爬升范围，禁止在圈内触地校准。"""
    centers = {"fls": ((1608,5150),(1154,4235)), "xysg": ((2616,3158),(2296,3700),(5326,4806),(6130,4512))}
    if any((x-cx)**2+(y-cy)**2 <= 250**2
                               for cx,cy in centers.get(region, ())):
        return 30.
    return 0.
