"""一百多米以内贴着地骑过去走哪条线、一路上各处要离地多高。只做计算，不读画面、不发按键。

照常飞一程要召坐骑、升到十几米、放平镜头、再降下来，光起落就要十来秒；四面是八十米大树的地方还要先升到树顶上。
主人自己不这么飞：边跑边按住空格，坐骑一出来就贴着地骑过去，到了跟前半空按 T 跳下来（12-26 录像：28 米 3.6 秒，89 米 10 秒）。
这里在两头中间一小片里找：水面上可以过，树干、石头、矮树枝绕开，坎不高的升上去；拉直成几个拐弯的点，再给出每往前一米坐骑脚底至少要多高。
坐标都是世界米。约定见 docs/spec/fight.md「贴地骑过去」。
"""
from __future__ import annotations

import math
from heapq import heappop, heappush

import numpy as np

ON = True                   # 填假就是老样子：近的跑过去，远的照常飞
MARGIN_M = 26.              # 两头往外多看这么宽
LOW_M, TALL_M = 1.3, 4.8   # 人的脚底离地至少这么高；脚底往上这么高以内（坐骑的翅膀在人头上）不能有东西
SPARE_M = .4                # 头顶上再留这么多
SPEED_MPS, CLIMB_MPS = 9., 8.       # 平飞、停下来原地升，一秒几米
SLANT = .55                 # 往前一米能顺便升这么多（镜头低着头按着空格往前，游戏的算法是 .7）
OVER_M = 30.                # 比脚下的地面高出这么多才过得去的地方不走：照常飞反而快
SIDE_M = 1.5                # 拉直的时候两边各留这么宽
LONG = 1.7                  # 绕得比直线远这么多倍还多，就不值得了
MOVES = [(i, j, math.hypot(i, j)) for i in (-1, 0, 1) for j in (-1, 0, 1) if i or j]


class Patch:
    """两头中间那一小片，两米一格：need 是坐骑脚底至少要多高，lid 是最高能到多高（上面有树枝、洞顶）。去不了的 need 是 nan。"""

    def __init__(self, data, a, b, shut=None, avoid=()):
        table = data.solids
        whole = hasattr(table, "starts")            # 真的碰撞体表按格子存着，一次取一片；别的（用例里假的地形）一格格问
        self.cell = float(table.cell) if whole else 2.
        x0, z0 = (table.x0, table.z0) if whole else (0., 0.)
        lows, highs = ([op(p, q) + side * MARGIN_M for p, q in zip(a, b)] for op, side in ((min, -1), (max, 1)))
        self.i0, self.j0 = (math.floor((low - base) / self.cell) for low, base in zip(lows, (x0, z0)))
        self.wide, self.deep = (math.floor((high - base) / self.cell) - first + 1 for high, base, first in zip(highs, (x0, z0), (self.i0, self.j0)))
        self.x0, self.z0 = x0 + (self.i0 + .5) * self.cell, z0 + (self.j0 + .5) * self.cell          # 头一格的正中
        xs, zs = self.x0 + np.arange(self.wide) * self.cell, self.z0 + np.arange(self.deep) * self.cell
        gx, gz = (axis.ravel() for axis in np.meshgrid(xs, zs, indexing="ij"))
        quarter = self.cell / 4.
        base = np.max([data.surface.sample(gx + dx, gz + dz) for dx in (-quarter, quarter) for dz in (-quarter, quarter)], axis=0)          # 水面也算：水上照样过
        around = _spread(np.where(np.isfinite(base), base, -np.inf).reshape(self.wide, self.deep), np.maximum).ravel()         # 坐骑连人有几米宽：周围一格也算
        need, lid = around + LOW_M, np.full(len(base), np.inf)
        if table is not None:
            cells, lo, hi = self._beside(*(self._solids(table) if whole else self._ask(table, gx, gz)))
            for _ in range(8):                      # 从地面往上找头一段空得下的
                hit = (hi > need[cells]) & (lo < need[cells] + TALL_M)
                if not hit.any():
                    break
                np.maximum.at(need, cells[hit], hi[hit] + LOW_M)
            over = lo >= need[cells] + TALL_M
            np.minimum.at(lid, cells[over], lo[over] - TALL_M - SPARE_M)
        need[~np.isfinite(base)] = np.inf
        self.need, self.lid, base = (grid.reshape(self.wide, self.deep) for grid in (need, lid, base))
        open_ = np.isfinite(self.need) & (self.need - np.where(np.isfinite(base), base, -np.inf) <= OVER_M) & (self.lid - self.need >= 1.)
        gx, gz = gx.reshape(open_.shape), gz.reshape(open_.shape)
        for x, z, far in avoid:
            open_ &= np.hypot(gx - x, gz - z) >= far
        self.open, self.shut, self.asked = open_, shut, {}

    def free(self, i, j):
        """这一格过不过得去。不许去的地方要一格格问，慢：走到哪才问到哪，问过的记着。"""
        if not self.open[i, j]:
            return False
        if self.shut is None:
            return True
        if (key := (int(i), int(j))) not in self.asked:
            self.asked[key] = not self.shut(*map(float, self.at(*key)))
        return self.asked[key]

    def _solids(self, table):
        """这一片里的碰撞体：各在第几格、从多高到多高。"""
        i = np.arange(max(0, self.i0), min(table.nx, self.i0 + self.wide))
        j = np.arange(max(0, self.j0), min(table.nz, self.j0 + self.deep))
        if not len(i) or not len(j):
            return np.zeros(0, int), np.zeros(0), np.zeros(0)
        keys = (i[:, None] * table.nz + j[None, :]).ravel()
        here = ((i - self.i0)[:, None] * self.deep + (j - self.j0)[None, :]).ravel()
        first, count = np.asarray(table.starts[keys]).astype(np.int64), np.asarray(table.starts[keys + 1]).astype(np.int64)
        count = count - first
        rows = np.repeat(first - np.r_[0, np.cumsum(count)[:-1]], count) + np.arange(count.sum())
        return np.repeat(here, count), np.asarray(table.lo[rows], float), np.asarray(table.hi[rows], float)

    def _beside(self, cells, lo, hi):
        """一样东西，周围八格也碰得到：摊到那几格去。一格连同周围一起找空档，崖边才不会把崖壁又当脚下、又当头顶。"""
        i, j, rows = cells // self.deep, cells % self.deep, []
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                ok = (i + di >= 0) & (i + di < self.wide) & (j + dj >= 0) & (j + dj < self.deep)
                rows.append(((i + di)[ok] * self.deep + (j + dj)[ok], lo[ok], hi[ok]))
        return tuple(np.concatenate(part) for part in zip(*rows))

    @staticmethod
    def _ask(table, gx, gz):
        rows = [(k, low, high) for k, (x, z) in enumerate(zip(gx.tolist(), gz.tolist())) for low, high in table.intervals(x, z)]
        cells, lo, hi = (np.array([row[n] for row in rows], kind) for n, kind in enumerate((int, float, float)))
        return cells, lo, hi

    def index(self, xs, zs):
        i, j = (np.clip(np.floor((np.asarray(v, float) - low) / self.cell + .5).astype(int), 0, n - 1) for v, low, n in ((xs, self.x0, self.wide), (zs, self.z0, self.deep)))
        return i, j

    def at(self, i, j):
        return self.x0 + i * self.cell, self.z0 + j * self.cell

    def nearest(self, at, reach=3):
        """离这里最近的过得去的格子：人站的地方、落点的旁边正好有块石头也不要紧。"""
        i, j = (int(v[0]) for v in self.index([at[0]], [at[1]]))
        some = [(math.hypot(u, v), (i + u, j + v)) for u in range(-reach, reach + 1) for v in range(-reach, reach + 1)
                if 0 <= i + u < self.wide and 0 <= j + v < self.deep and self.free(i + u, j + v)]
        return min(some, default=(0., None))[1]


def _spread(grid, pick):
    """每一格和周围八格里最大（最小）的。"""
    out = grid.copy()
    for axis in (0, 1):
        for shift in (-1, 1):
            moved = np.roll(grid if axis == 0 else first, shift, axis)
            edge = [slice(None)] * 2
            edge[axis] = 0 if shift == 1 else -1
            moved[tuple(edge)] = (grid if axis == 0 else first)[tuple(edge)]
            out = pick(out, moved)
        first = out.copy()
    return out


def _line(way, step=1.):
    """沿着这几个点一米一米往前：(xs, zs, 走了几米)。"""
    xs, zs, along, total = [way[0][0]], [way[0][1]], [0.], 0.
    for a, b in zip(way, way[1:]):
        gap = math.dist(a, b)
        n = max(1, math.ceil(gap / step))
        for k in range(1, n + 1):
            xs.append(a[0] + (b[0] - a[0]) * k / n)
            zs.append(a[1] + (b[1] - a[1]) * k / n)
            along.append(total + gap * k / n)
        total += gap
    return np.array(xs), np.array(zs), np.array(along)


def profile(patch, way, ends=(True, True)):
    """照这条线飞，每往前一米脚底至少要多高（前面高的，来路上就先升着）：(走了几米, 多高)；中间有过不去的、升起来会顶着上面的是 None。
    ends：头、尾是不是人站的地方、要去的地方：那几米不查。拐弯的地方要查。"""
    xs, zs, along = _line(way)
    i, j = patch.index(xs, zs)
    inner = (along > 3. * ends[0]) & (along < along[-1] - 3. * ends[1]) if ends[0] or ends[1] else np.ones(len(along), bool)
    if not patch.open[i, j][inner].all() or not all(patch.free(u, v) for u, v in set(zip(i[inner].tolist(), j[inner].tolist()))):
        return None
    need = np.where(patch.open[i, j] & inner, patch.need[i, j], -np.inf)          # 终点常常就在树下、石头边：那几米不去，不用为了越过它早早升上去
    lean = SLANT * along
    high = np.maximum.accumulate((need - lean)[::-1])[::-1] + lean
    high = np.where(np.isfinite(high), high, np.nan)
    if np.isnan(high).all() or (high > patch.lid[i, j] + .01)[inner].any():
        return None
    return along, high


def _straight(patch, a, b, low, ends=(True, True)):
    """从 a 直着飞到 b 要几秒，过不去的是无穷大。low：在 a 的时候脚底多高。"""
    gap = math.dist(a, b)
    if gap < patch.cell:
        return gap / SPEED_MPS
    ux, uz = (b[0] - a[0]) / gap, (b[1] - a[1]) / gap
    worst = 0.
    for side in (0., -SIDE_M, SIDE_M):
        got = profile(patch, [(a[0] - uz * side, a[1] + ux * side), (b[0] - uz * side, b[1] + ux * side)], ends)
        if got is None:
            return math.inf
        worst = max(worst, max(0., float(np.nan_to_num(got[1][0], nan=low)) - low) / CLIMB_MPS)
    return gap / SPEED_MPS + worst


def lane(data, start, goal, *, shut=None, avoid=(), most=math.inf):
    """从 start 贴着地骑到 goal：(依次经过的点，最后一个就是 goal；走了几米；各处脚底至少要多高)。过不去、绕得太远的是 None。avoid：[(x, z, 几米以内不进)]。"""
    start, goal = tuple(map(float, start[:2])), tuple(map(float, goal[:2]))
    if math.dist(start, goal) > most or data.surface.at(*start) is None:
        return None
    patch = Patch(data, start, goal, shut, avoid)
    if (got := _find(data, patch, start, goal, most)) is not None or data.surface.at(*goal) is None or (back := _find(data, patch, goal, start, most)) is None:
        return got
    way = (*back[0][-2::-1], goal)                  # 这一头拉不直的，从那一头找到了：倒过来走，再查一遍要多高
    return (way, *got) if (got := profile(patch, [start, *way])) is not None else None


def _find(data, patch, start, goal, most):
    """在 patch 这一片里从 start 找到 goal。"""
    gap, low = math.dist(start, goal), data.surface.at(*start) + LOW_M
    if (got := profile(patch, [start, goal])) is not None and math.isfinite(_straight(patch, start, goal, low)):
        return (goal,), *got
    a, b = patch.nearest(start), patch.nearest(goal)
    if a is None or b is None:
        return None
    need, limit = patch.need, min(most, max(LONG * gap, gap + 14.)) / SPEED_MPS
    far, back, heap = {a: 0.}, {a: None}, [(math.dist(a, b) * patch.cell / SPEED_MPS, a)]
    while heap:
        _, here = heappop(heap)
        if here == b:
            break
        i, j = here
        for di, dj, step in MOVES:
            u, v = i + di, j + dj
            if not (0 <= u < patch.wide and 0 <= v < patch.deep) or not patch.free(u, v) or di and dj and not (patch.open[i, v] and patch.open[u, j]):
                continue
            metres = step * patch.cell
            more = far[here] + metres / SPEED_MPS + max(0., need[u, v] - need[i, j] - SLANT * metres) / CLIMB_MPS + .02 * abs(need[u, v] - need[i, j])
            if more < far.get((u, v), math.inf) and more <= limit + 2.:
                far[u, v], back[u, v] = more, here
                heappush(heap, (more + math.dist((u, v), b) * patch.cell / SPEED_MPS, (u, v)))
    if b not in back:
        return None
    cells = [b]
    while back[cells[-1]] is not None:
        cells.append(back[cells[-1]])
    way, out, k = [start, *(patch.at(*cell) for cell in cells[-2:0:-1]), goal], [], 0
    while k < len(way) - 1:                         # 拉直：能直着飞到、又慢不过一格格走的最远那个点
        n = len(way) - 1
        while n > k + 1:
            level = need[tuple(int(v[0]) for v in patch.index([way[k][0]], [way[k][1]]))] if k else low
            if _straight(patch, way[k], way[n], level, (k == 0, n == len(way) - 1)) <= sum(math.dist(p, q) for p, q in zip(way[k:n], way[k + 1:n + 1])) / SPEED_MPS + .6:
                break
            n -= 1
        out.append(way[n])
        k = n
    got = profile(patch, [start, *out])
    slim = [spot for n, spot in enumerate(out) if n == len(out) - 1 or math.dist(spot, start if n == 0 else out[n - 1]) > 2.5]          # 挨在一起的几个拐弯点只留一个，还过得去才算
    if len(slim) < len(out) and (again := profile(patch, [start, *slim])) is not None:
        out, got = slim, again
    metres = sum(math.dist(p, q) for p, q in zip([start, *out], out))
    return (tuple(out), *got) if got is not None and metres / SPEED_MPS <= limit else None
