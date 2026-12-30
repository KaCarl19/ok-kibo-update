"""自动飞的时候人在多高：跑图任务每认出一次位置就放一份在这里，界面拿去画。

只搬任务本来就推算好的高度（altitude_ledger、exact_ground），不另外推算，不加锁，不产生任何键鼠输入。
自己手动飞的时候没有按键记录，软件不知道有多高：这里就是空的，界面照实说。
"""
from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np

OLD_S = 4.                       # 这么久没有新的一份：任务停在别的事上（传送、认位置），高度不能再当成现在的
KEEP = 3000                      # 飞过的线最多记几个点
STEP_M, RISE_M = 3., .8          # 走了这么远、高低变了这么多才多记一个点
JUMP_M = 60.                     # 两个点隔这么远：中间是传送，线断开
REACH_M = 400.                   # 侧面图往前看多远
NEAR_M, OVER_M = 2., 1.5         # 脚下是什么，连四边隔这么远的一起看；推算的高度有误差，比人高出这么点的也算在脚下
UP, DOWN = .55, 1.               # 边飞边升、边飞边降，每前进 1 米最多变多少米（和 exact_ground.ahead 一样）


@dataclass(frozen=True)
class Flight:
    """这一刻：在哪（底图像素）、绝对高度、脚下最高的那个面（地、石头、屋顶，世界米）、差不多准到几米；path 是接下来要飞的折线。"""
    region: str
    x: float
    y: float
    z: float
    ground: float
    sigma: float
    path: tuple = ()
    terrain: object = field(default=None, repr=False, compare=False)     # exact_ground.ExactGround，只读
    at: float = field(default=0., compare=False)

    @property
    def above(self):
        return max(0., self.z - self.ground)


class LiveHeight:
    """service.height：任务那条线程放，界面那条线程看。每次换一整份新的，看的人不会看到一半。"""

    def __init__(self, clock=time.monotonic):
        self.clock, self._now, self._trail = clock, None, deque(maxlen=KEEP)

    def put(self, flight):
        self._now = flight
        last = self._trail[-1] if self._trail else None
        scale = getattr(flight.terrain, "scale", 0.) or .27
        if (last is None or last[0] != flight.region or math.dist(last[1:3], (flight.x, flight.y)) * scale >= STEP_M
                or abs(last[3] - flight.z) >= RISE_M):
            self._trail.append((flight.region, flight.x, flight.y, flight.z, flight.ground))

    def rest(self):
        """下坐骑、传送、停下：现在没有高度。飞过的线留着。"""
        self._now = None

    def clear(self):
        self._now = None
        self._trail.clear()

    def now(self, region):
        flight = self._now
        return flight if flight is not None and flight.region == region and self.clock() - flight.at <= OLD_S else None

    def trail(self, region):
        """[(底图 x, y, 绝对高度, 地面)]，旧的在前。list(deque) 一口气做完，任务那边正往里放也不会出错。"""
        return [row[1:] for row in list(self._trail) if row[0] == region]


def under(data, xs, zs, limit, base):
    """这些地方（世界米）脚下最高的那个面：地 base，或者比 limit 低的石头、桥、屋顶。只给人看，飞行不用它。
    五处里取中间的，一根树桩、一截树枝不算。没有碰撞体的数据就是 base。"""
    base = np.asarray(base, float)
    table = getattr(data, "solids", None)
    if table is None:
        return base
    spots = []
    for dx, dz in ((0, 0), (NEAR_M, 0), (-NEAR_M, 0), (0, NEAR_M), (0, -NEAR_M)):
        i, j = (np.floor((np.asarray(at, float) + d - start) / table.cell).astype(np.int64) for at, d, start in ((xs, dx, table.x0), (zs, dz, table.z0)))
        ok = (i >= 0) & (j >= 0) & (i < table.nx) & (j < table.nz)
        cell = np.where(ok, i * table.nz + j, 0)
        first, count = table.starts[cell].astype(np.int64), np.where(ok, table.starts[cell + 1] - table.starts[cell], 0).astype(np.int64)
        ends = np.cumsum(count)
        tops = np.asarray(table.hi)[np.repeat(first - ends + count, count) + np.arange(ends[-1])]
        owner, best = np.repeat(np.arange(len(count)), count), np.where(np.isfinite(base), base, -np.inf)
        low = tops <= np.broadcast_to(limit, base.shape)[owner] + OVER_M
        np.maximum.at(best, owner[low], tops[low])
        spots.append(best)
    best = np.median(spots, axis=0)
    return np.where(np.isfinite(best), best, np.nan)


def of(nav, xy, exact, region, clock=time.monotonic):
    """跑图任务手上的 (绝对高度, 误差, 离地, 取地面的函数) → Flight。"""
    value, sigma, above, _ = exact
    terrain = nav._exact()
    data = getattr(terrain, "data", None)
    low = value - above if data is None else under(data, *([v] for v in data.world(*xy)), value, [value - above])[0]
    return Flight(region, float(xy[0]), float(xy[1]), float(value), float(low), float(sigma),
                  tuple((float(a), float(b)) for a, b in nav._exact_path(*xy)), terrain, clock())


@dataclass(frozen=True)
class Profile:
    """侧面图的一份：离现在多远（米，往后是负的）、底下最高的面（地、石头、屋顶）、要飞到的高度、飞过的高度。"""
    s: object
    surface: object
    need: object
    behind: tuple = ()              # 飞过的 [(s, 高度, 地面)]


def _eased(s, need, z, wide=9):
    """每一站至少要多高，是一级一级的；人不会那样飞。来得及升、来不及一下子降，再匀一匀，画出来就是大概要飞的高度。"""
    known = np.isfinite(need)
    if not known.any():
        return need
    full = np.interp(np.arange(len(need)), np.flatnonzero(known), need[known])
    drop = DOWN * s                                                     # 从现在的高度往下，最快这么降
    full = np.maximum(np.maximum(full, z - drop), np.maximum.accumulate(full + drop) - drop)
    full = np.maximum.accumulate((full - UP * s)[::-1])[::-1] + UP * s  # 前面要翻过去的，提前这么升
    for how in (np.max, np.mean):
        pad = np.pad(full, wide // 2, mode="edge")
        full = how(np.lib.stride_tricks.sliding_window_view(pad, wide), axis=1)
    return full


def profile(flight, trail=(), reach=REACH_M, back=REACH_M / 4):
    """前面 reach 米的地面起伏、要保持多高，加上刚飞过的 back 米。没有地形就是 None。"""
    ground = flight.terrain
    if ground is None or len(flight.path) < 2:
        return None
    ahead = ground.ahead(flight.path, reach)
    rows, far, at = [(0., flight.z, flight.ground)], 0., (flight.x, flight.y)
    for x, y, z, low in reversed(trail):
        step = math.dist(at, (x, y)) * ground.scale
        if step > JUMP_M or far + step > back:
            break
        far, at = far + step, (x, y)
        rows.append((-far, z, low))
    need, low = _eased(ahead.s, ahead.need, flight.z), ahead.surface
    if (data := getattr(ground, "data", None)) is not None:
        at = np.array([data.world(x, y) for x, y in flight.path], float)
        far = np.r_[0., np.cumsum(np.hypot(*np.diff(at, axis=0).T))]
        low = under(data, np.interp(ahead.s, far, at[:, 0]), np.interp(ahead.s, far, at[:, 1]), np.where(np.isfinite(need), need, flight.z), low)
    return Profile(ahead.s, low, need, tuple(reversed(rows)))
