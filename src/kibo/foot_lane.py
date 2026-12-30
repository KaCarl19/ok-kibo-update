"""几十米以内跑过去走哪条线：绕开石头、水、上不去的坎，往下跳可以（没有摔落伤害）。只做计算，不读画面、不发按键。

飞一程光起落就要七八秒，洞里还飞不快；直着跑过去常常让一块石头挡住（hunt_plan.stroll 只会直着走）。
在一小片网格上找最短的走法，贴着墙走算远一点，再拉直成几个点。坐标都是世界米。约定见 docs/spec/fight.md「跑过去」。
"""
from __future__ import annotations

import math
from heapq import heappop, heappush

import numpy as np

CELL_M, MARGIN_M = 1.5, 22.     # 网格多密；两头往外多看这么宽
RISE = 1.                       # 往前一米最多上这么高，和 hunt_plan.STEEP 一样
WALL_M, HUG = 1.2, 1.6          # 旁边高出这么多就是墙；贴着墙的一格算远这么多倍
STEP_M, TALL_M = .6, 2.         # 比地面高出这么多的东西才算挡着；人有这么高
SIDE_M = .7                     # 拉直的时候两边各留这么宽
LONG = 1.8                      # 绕得比直线远这么多倍还多，就不值得跑了
PATCH_M, FINE_M = 26., 1.       # 打斗那一片：站位往外看这么宽，格子细一点
AROUND, DETOUR_M = 2.5, 14.     # 打着的时候最多绕直线的这么多倍、或者多绕这么多米
MOVES = [(i, j, math.hypot(i, j)) for i in (-1, 0, 1) for j in (-1, 0, 1) if i or j]


class _Grid:
    """两头中间那一小片：每一格多高、能不能站、贴不贴着墙。"""

    def __init__(self, data, a, b, shut, avoid, margin=MARGIN_M, size=CELL_M):
        self.x0, self.z0, self.size = *(min(p, q) - margin for p, q in zip(a, b)), size
        wide, deep = (int((abs(p - q) + 2 * margin) / size) + 1 for p, q in zip(a, b))
        xs, zs = self.x0 + np.arange(wide) * size, self.z0 + np.arange(deep) * size
        gx, gz = (axis.ravel() for axis in np.meshgrid(xs, zs, indexing="ij"))
        self.data, self.wide, self.deep, self.shape = data, wide, deep, (wide, deep)
        self.high = heights(data, gx, gz)
        open_ = np.isfinite(self.high)
        for x, z, far in avoid:
            open_ &= np.hypot(gx - x, gz - z) >= far
        if shut is not None:
            open_ &= ~np.fromiter((bool(ok and shut(float(x), float(z))) for ok, x, z in zip(open_, gx, gz)), bool, len(gx))
        if data.solids is not None:
            for k in np.flatnonzero(open_):
                open_[k] = not blocked(data, float(gx[k]), float(gz[k]), float(self.high[k]))
        self.high, self.open = self.high.reshape(self.shape), open_.reshape(self.shape)
        wall = np.zeros(self.shape, bool)                   # 四邻里有站不了的、高出一截的
        for i, j in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            near = np.full(self.shape, np.inf)
            here = tuple(slice(max(0, -v), n - max(0, v)) for v, n in zip((i, j), self.shape))
            there = tuple(slice(max(0, v), n - max(0, -v)) for v, n in zip((i, j), self.shape))
            near[here] = np.where(self.open[there], self.high[there], np.inf)
            wall |= near - np.where(self.open, self.high, 0.) > WALL_M
        self.cost = np.where(wall, HUG, 1.)

    def cell(self, at):
        return tuple(min(n - 1, max(0, round((v - low) / self.size))) for v, low, n in zip(at, (self.x0, self.z0), self.shape))

    def at(self, cell):
        return self.x0 + cell[0] * self.size, self.z0 + cell[1] * self.size

    def nearest(self, at, reach=3):
        """离这里最近的能站的格子：定位会差一两米，正好落在石头里。"""
        i, j = self.cell(at)
        some = [(math.hypot(u, v), (i + u, j + v)) for u in range(-reach, reach + 1) for v in range(-reach, reach + 1)
                if 0 <= i + u < self.wide and 0 <= j + v < self.deep and self.open[i + u, j + v]]
        return min(some, default=(0., None))[1]


def heights(data, xs, zs):
    """这些地方多高；水里、没有数据的是 nan。"""
    from src.kibo.hunt_plan import _heights
    return _heights(data, np.column_stack([xs, zs]))


def blocked(data, x, z, foot):
    """站在这里，从膝盖到头顶有没有东西。"""
    return data.solids is not None and any(top > foot + STEP_M and low < foot + TALL_M for low, top in data.solids.intervals(x, z))


def clear(data, a, b, *, shut=None, avoid=()):
    """从 a 直着跑到 b：两边各留一点，不上高坎、不踩水、不进不许去的地方，跑不跑得过去。"""
    gap = math.dist(a, b)
    if gap < CELL_M:
        return True
    ux, uz = (b[0] - a[0]) / gap, (b[1] - a[1]) / gap
    along = np.arange(0., gap + .5, 1.)
    along[-1] = gap
    for side in (0., -SIDE_M, SIDE_M):
        xs, zs = a[0] + ux * along - uz * side, a[1] + uz * along + ux * side
        high = heights(data, xs, zs)
        if not np.isfinite(high).all() or (high[2:] - high[:-2] > 2. * RISE).any() or (high[1:] - high[:-1] > 1.5 * RISE).any():
            return False
        if any(math.hypot(x - cx, z - cz) < far for x, z in zip(xs, zs) for cx, cz, far in avoid):
            return False
        if shut is not None and any(shut(float(x), float(z)) for x, z in zip(xs, zs)):
            return False
        if any(blocked(data, float(x), float(z), float(h)) for x, z, h in zip(xs, zs, high)):
            return False
    return True


def length(start, points):
    """从 start 起依次跑过这几个点，一共几米。"""
    return sum(math.dist(a, b) for a, b in zip((start, *points), points))


def lane(data, start, goal, *, shut=None, avoid=(), most=math.inf):
    """从 start 跑到 goal 依次经过哪几个点（最后一个就是 goal），跑不过去、要绕得太远的是空的。avoid：[(x, z, 几米以内不进)]。"""
    start, goal = tuple(map(float, start[:2])), tuple(map(float, goal[:2]))
    straight = math.dist(start, goal)
    limit = min(most, max(LONG * straight, straight + 12.))
    if straight > most:
        return ()
    if clear(data, start, goal, shut=shut, avoid=avoid):
        return (goal,)
    grid = _Grid(data, start, goal, shut, avoid)
    a, b = grid.nearest(start, 5), grid.nearest(goal)          # 起点多找几格：打完常常站在花丛、树根里头
    if a is None or b is None:
        return ()
    _, back = _spread(grid, a, b, limit * HUG)
    if b not in back:
        return ()
    out = _straighten(data, [start, *(grid.at(cell) for cell in _trace(back, b)[1:-1]), goal], shut, avoid)
    return tuple(out) if length(start, out) <= limit else ()


def _spread(grid, a, b, limit):
    """从格子 a 往外找，先往 b 那边，走不出 limit 米；到了 b 就停。返回 (到各格多远（格）, 从哪一格来的)。"""
    far, back, heap = {a: 0.}, {a: None}, [(math.dist(a, b), a)]
    while heap:
        _, here = heappop(heap)
        if here == b:
            break
        i, j = here
        for di, dj, step in MOVES:
            u, v = i + di, j + dj
            if not (0 <= u < grid.wide and 0 <= v < grid.deep) or not grid.open[u, v] or grid.high[u, v] - grid.high[i, j] > RISE * step * grid.size:
                continue
            if di and dj and not (grid.open[i, v] and grid.open[u, j]):        # 斜着不擦墙角
                continue
            more = far[here] + step * (grid.cost[i, j] + grid.cost[u, v]) / 2
            if more < far.get((u, v), math.inf) and more * grid.size <= limit:
                far[u, v], back[u, v] = more, here
                heappush(heap, (more + math.dist((u, v), b), (u, v)))
    return far, back


def _trace(back, cell):
    """从起点到这一格依次经过哪些格子，两头都算。"""
    cells = [cell]
    while back[cells[-1]] is not None:
        cells.append(back[cells[-1]])
    return cells[::-1]


def _straighten(data, way, shut, avoid):
    """拉直：一次走到能直着跑到的最远那个点。"""
    out, k = [], 0
    while k < len(way) - 1:
        n = len(way) - 1
        while n > k + 1 and not clear(data, way[k], way[n], shut=shut, avoid=avoid):
            n -= 1
        out.append(way[n])
        k = n
    return out


class Patch:
    """一场打斗周围那一片的碰撞网格：开打以前算好一张，打着的时候每走一步都照它找路（主人 12-29：「时刻让软件知道大世界的碰撞网格，我看到老是被卡住」）。"""

    def __init__(self, data, spots, *, shut=None, avoid=()):
        low, top = ([pick(spot[k] for spot in spots) for k in (0, 1)] for pick in (min, max))
        self.data, self.shut, self.avoid = data, shut, avoid
        self.grid = _Grid(data, low, top, shut, avoid, PATCH_M, FINE_M)

    def covers(self, at):
        return all(low <= v <= low + (n - 1) * self.grid.size for v, low, n in zip(at, (self.grid.x0, self.grid.z0), self.grid.shape))

    def toward(self, start, goal):
        """从 start 朝 goal 走：(依次经过的点, 走到头离 goal 还有几米)。goal 在石头里、在水上、在上不去的地方，就走到离它最近的那里。已经在最近的地方了，点是空的。
        start 出了这一片的说不准，是 None。"""
        start, goal = tuple(map(float, start[:2])), tuple(map(float, goal[:2]))
        if not self.covers(start):
            return None
        gap = math.dist(start, goal)
        if gap < .5 or clear(self.data, start, goal, shut=self.shut, avoid=self.avoid):
            return (goal,), 0.
        grid = self.grid
        a, b = grid.nearest(start, 4), grid.cell(goal)
        if a is None:
            return None
        far, back = _spread(grid, a, b, max(AROUND * gap, gap + DETOUR_M))
        end = min(far, key=lambda cell: (math.dist(grid.at(cell), goal) + .1 * far[cell] * grid.size, far[cell]))
        short = math.dist(grid.at(end), goal)
        if end == a and math.dist(grid.at(a), start) < 1.5 * grid.size or short > gap - .7:
            return (), min(gap, short)
        way = [start, *(grid.at(cell) for cell in _trace(back, end))]
        out = _straighten(self.data, way, self.shut, self.avoid)
        return tuple(out), short
