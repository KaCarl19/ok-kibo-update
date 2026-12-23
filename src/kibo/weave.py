"""贴地飞行时在前方一小片范围里找最省事的走法：能从低处穿过去就不爬高。只做计算，不读画面、不发按键。

沿接下来的航线每 6 米一站、左右各 28 米每 2 米一格铺成网格，每一格「至少要飞多高」来自 exact_ground。
先定一个愿意爬到的高度，把爬不上去的格子当墙，用动态规划找偏得最少、脚下最低的走法；几个高度各试一遍，
爬高和绕路的代价加起来最小的就是答案。每一拍重算，约 1 毫秒。约定见 docs/spec/exact-terrain-flight.md。
"""
from __future__ import annotations

import math

import numpy as np

REACH_M = 90.
STEP_M = 6.
CELL_M = 2.
HALF = 14                # 左右各这么多格，28 米：再偏，绕过去时会算没经过航点（30 米内才算）
MOVES = np.arange(-2, 3)  # 每一站最多横着挪两格，也就是偏三十来度
END_CELLS = 4            # 航线的最后一点要到跟前，只许偏这么多格
OFFSETS = np.arange(-HALF, HALF + 1) * CELL_M
RISES_M = (0., 3., 8., 15., 25., 40., 65., 100., 200.)   # 比现在高这么多的走法各试一遍
CLIMB_COST = 1.          # 要多爬 1 米
TURN_COST = .12          # 一站里挪一格；挪两格是四倍，所以宁可早点、慢慢地偏
LATE_COST = .08          # 每晚一站，挪动贵这么多：坐骑转向要时间，不能拖到跟前
AWAY_COST = .002         # 每一站离原来航线 1 米
LOW_COST = .035          # 每一站脚下比旁边最低处高 1 米
KEEP_COST = .04          # 每一站离上一拍挑的走法 1 米，免得左右摇摆
KEEP_MAX_M = 12.
WORTH_M = 4.             # 旁边低不到这么多，不值得算
RETRIES = 6              # 挑中的走法进了不许去的地方：堵上那一格重挑，最多这么多次


def _stations(line, reach):
    """折线（世界坐标，米）每 6 米一站：(里程, 位置, 右手边方向)。"""
    legs = np.hypot(*np.diff(line, axis=0).T)
    keep = np.r_[True, legs > 1e-6]
    line = line[keep]
    if len(line) < 2:
        return None
    along = np.r_[0., np.cumsum(np.hypot(*np.diff(line, axis=0).T))]
    s = np.arange(0., min(reach, along[-1]) + STEP_M / 2, STEP_M)
    if len(s) < 3:
        return None
    at = np.stack([np.interp(s, along, line[:, k]) for k in (0, 1)], 1)
    way = np.gradient(at, axis=0)
    way /= np.maximum(1e-9, np.hypot(way[:, 0], way[:, 1]))[:, None]
    return s, at, np.stack([way[:, 1], -way[:, 0]], 1)


def _needs(ground, nodes, z):
    """每一格要飞多高：前后各半站、左右各一格以内的都算上，两格之间的连线才不会擦进高的地方。"""
    n, width, _ = nodes.shape
    ahead = np.concatenate([nodes[1:] - nodes[:-1], nodes[-1:] - nodes[-2:-1]])
    grid = np.full((n, width), -np.inf)
    for part in (0., 1 / 3, 2 / 3):
        spots = nodes + part * ahead
        near = ground.need_near(spots[..., 0].ravel(), spots[..., 1].ravel()).reshape(n, width)
        near = np.where(np.isfinite(near), near, -np.inf)
        grid = np.maximum(grid, near)
        if part:
            grid[1:] = np.maximum(grid[1:], near[:-1])
    grid[:, 1:-1] = np.maximum(np.maximum(grid[:, :-2], grid[:, 1:-1]), grid[:, 2:])
    middle = grid[:, HALF]
    return np.where(np.isfinite(grid), grid, np.where(np.isfinite(middle), middle, z)[:, None])


def _cheapest(cost, walls):
    """从中间出发，走到头总代价最小的格子序列；走不通返回 (无穷大, None)。"""
    n, width = cost.shape
    value = np.where(walls[-1], np.inf, cost[-1])
    steps = np.zeros((n, width), np.int8)
    for k in range(n - 2, -1, -1):
        around = np.full((len(MOVES), width), np.inf)
        for row, move in enumerate(MOVES):
            if k == 0 and abs(move) > 1:
                continue                         # 眼前这一站来不及大转
            a, b = max(0, -move), width - max(0, move)
            around[row, a:b] = value[a + move:b + move] + TURN_COST * (1. + LATE_COST * k) * move * move
        pick = around.argmin(axis=0)
        steps[k] = MOVES[pick]
        value = around[pick, np.arange(width)] + cost[k]
        if k:
            value[walls[k]] = np.inf
    if not math.isfinite(value[HALF]):
        return math.inf, None
    cells = [HALF]
    for k in range(n - 1):
        cells.append(cells[-1] + int(steps[k, cells[-1]]))
    return float(value[HALF]), np.array(cells)


def weave(ground, line, z, rise, react, last=None, allowed=None):
    """line：现在的位置和接下来的航点（底图像素）。z：现在的高度（松开升降键会停在的）。rise：每往前 1 米最多升多少米。
    react：反应过来之前会先往前飞多少米。last：上一拍的走法。allowed(甲, 乙)：两点之间让不让飞。
    返回要飞的折线（底图像素，第一点是现在的位置）；照原来的航线飞就好时返回 None。"""
    data = ground.data
    world = np.array([data.world(x, y) for x, y in line], float)
    laid = _stations(world, REACH_M)
    if laid is None or z is None or not math.isfinite(z):
        return None
    s, at, right = laid
    nodes = at[:, None, :] + OFFSETS[None, :, None] * right[:, None, :]
    need = _needs(ground, nodes, z)
    due = need - rise * np.maximum(0., s - react)[:, None]
    if due[1:, HALF].max() <= z and (need[:, HALF] - need.min(axis=1)).max() < WORTH_M:
        return None                              # 照直飞不用爬，两边也低不了多少
    cost = AWAY_COST * np.abs(OFFSETS)[None, :] + LOW_COST * (need - need.min(axis=1)[:, None])
    if last is not None and len(last) > 1:
        old = np.array([data.world(x, y) for x, y in last], float)
        gap = np.hypot(nodes[..., None, 0] - old[:, 0], nodes[..., None, 1] - old[:, 1]).min(axis=-1)
        cost = cost + KEEP_COST * np.minimum(gap, KEEP_MAX_M)
    shut = np.zeros(need.shape, bool)
    whole = np.r_[0., np.cumsum(np.hypot(*np.diff(world, axis=0).T))]
    if whole[-1] <= s[-1] + STEP_M:
        shut[-1, np.abs(np.arange(2 * HALF + 1) - HALF) > END_CELLS] = True
    for _ in range(RETRIES):
        best, cells = math.inf, None
        for extra in RISES_M:
            if CLIMB_COST * extra >= best:
                break
            value, found = _cheapest(cost, shut | (due > z + extra))
            if value + CLIMB_COST * extra < best:
                best, cells = value + CLIMB_COST * extra, found
        if cells is None or (cells == HALF).all():
            return None
        path = [tuple(line[0])] + [tuple(map(float, data.pixel(*nodes[k, j]))) for k, j in enumerate(cells) if k]
        bad = None if allowed is None else next((k for k in range(1, len(path)) if cells[k] != HALF and not allowed(path[k - 1], path[k])), None)
        if bad is None:
            return path + [tuple(p) for p, d in zip(line, whole) if d > s[-1] + STEP_M / 2]
        shut[bad, cells[bad]] = True
    return None
