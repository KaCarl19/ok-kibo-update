"""一张图上哪里能飞、大约飞多高、飞一段要几秒、看得到哪些站位。只做计算，不读画面、不发按键。

排线要试几百万种走法，所以先把整张图算成 8 米一格的表，之后一段航线只查表相加。表里的高度照导航真正的飞法估：
两边低就往低处偏，提前升得过前面的山，降得也没那么快。和模拟飞行对过账，约定和数字见 docs/spec/route-design.md。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from heapq import heappop, heappush

import cv2
import numpy as np

CELL_M, FINE_M = 8., 4.  # 排线用的格子；算高度、算能不能飞用的小格
PARTS = int(CELL_M / FINE_M)
WAYS = 8                 # 每 22.5 度算一个方向，来回当同一个：同一处朝不同方向飞，要翻的山不一样
SPEED_MPS = 10.24        # 平飞最快
GEARS = ((.870, 10.), (.913, 10.), (.957, 10.))    # 刚骑上时慢，每 10 秒涨一档
CLIMB, SINK = .6, .7     # 边飞边升降时，每往前 1 米大约升降这么多米（导航留了余地，比坐骑的极限小）
LIFT_M = 4.              # 实际飞得比「至少要飞多高」再高这么多
AHEAD_M = 90.            # 导航往前看这么远
SIDE_M, SIDE_COST = 16., .3        # 飞行时会往低处偏；偏 1 米算高 0.3 米
RISE_S = .05             # 每起伏 1 米多花的时间：斜着飞水平方向慢，太陡还要停下来升
TAKEOFF_S, HOVER_MPS = 1.4, 10.    # 从地上原地升起来：12-22 到 12-26 六趟实飞，骑好到往前动中位 3.3 秒，原来估 2.4
TRANSFER_S = {"xysg": 19., "fls": 24.}      # 传送一次，从上一块飞完到重新骑好：12-24 以后实飞 46 次，新芽平均 19.3、中位 18.2，弗利斯 24.7、22.3
CEILING_M = 1.5          # 离限高留这么多，和 terrain_follow 一样
SPARE_M = 7.             # 离不能进的地方再远一些：转弯会甩出去几米

# 飞过一格这种地方折合多花几秒。旁边的石壁比航线高很多时，偏几米就穿不过去，只好原地升几十米翻过去，低处的站位也跟着漏。
# 2026-12-22 模拟 104 公里，原地猛升二十米以上的次数：旁边没有石壁的每公里 0.1 次，高出 5 到 25 米的 0.6 次，25 到 50 米的 1.7 次，再高的 6 次
NEAR_M = 12.                       # 多近算旁边
WALL_M, WALL_S = (5., 15., 37., 70.), (0., .3, 1., 3.)        # 石壁高出航线多少米，折合几秒
ROOF_S = .3                        # 头顶或者旁边有悬空的石头：擦碰的次数是别处的三倍
SHUT_S = 6.                        # 实际飞的时候甩进不能进的地方（连该让开的几米），每 8 米折合多花几秒

NEVER = 5e3              # 秒数超过这个就是飞不过去
BLOCKED_S = 1e4


@dataclass(frozen=True)
class Station:
    """能传送过去的传送点。icon 是地图图标，spot 是落脚处，都是底图像素；z 是落脚处的高度。"""
    name: str
    icon: tuple
    spot: tuple
    z: float


def transfer_s(region):
    """在这张图上传送一次几秒。别的图没量过，照 12-22 两趟的平均。"""
    return TRANSFER_S.get(region, 26.)


def slow_start(metres):
    """刚骑上飞这么远，比一直全速多花几秒。"""
    extra, left = 0., metres
    for share, during in GEARS:
        part = min(left, share * SPEED_MPS * during)
        extra, left = extra + part / SPEED_MPS * (1. / share - 1.), left - part
    return extra


def _shift(grid, di, dj, fill):
    """out[j, i] = grid[j + dj, i + di]，出界的填 fill。"""
    out = np.full_like(grid, fill)
    h, w = grid.shape
    j0, j1, i0, i1 = max(0, -dj), min(h, h - dj), max(0, -di), min(w, w - di)
    if j0 < j1 and i0 < i1:
        out[j0:j1, i0:i1] = grid[j0 + dj:j1 + dj, i0 + di:i1 + di]
    return out


def _disk(metres):
    size = 2 * round(metres / FINE_M) + 1
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))


def _coarse(fine):
    size = fine.shape[0] // PARTS
    return fine.reshape(size, PARTS, size, PARTS).mean(axis=(1, 3))


def _filled(grid):
    """没有地形数据的地方（坑、地图外）用旁边的高度补上，不然那里会显得特别省事。"""
    known = np.isfinite(grid)
    if known.all() or not known.any():
        return np.where(known, grid, 0.)
    _, labels = cv2.distanceTransformWithLabels((~known).astype(np.uint8), cv2.DIST_L2, 5, labelType=cv2.DIST_LABEL_PIXEL)
    value = np.zeros(labels.max() + 1, grid.dtype)
    value[labels[known]] = grid[known]
    return np.where(known, grid, value[labels])


def shut_grid(scale, side, edges=(), zones=(), bosses=(), spare=SPARE_M, edge_m=10.):
    """不能进的地方（小格，True 是不能进）。edges 是红线多边形，zones 是 no_go.Zone，bosses 是 (x, y, 半径米)。"""
    n = math.ceil(side / CELL_M - 1e-6) * PARTS
    at = (np.arange(n) + .5) * FINE_M

    def paint(polygon):
        mask = np.zeros((n, n), np.uint8)
        cv2.fillPoly(mask, [np.round((np.asarray(polygon, float) * scale / FINE_M - .5) * 256).astype(np.int32)], 1, shift=8)
        return mask

    def within(mask, metres):
        return cv2.distanceTransform(1 - mask, cv2.DIST_L2, cv2.DIST_MASK_PRECISE) * FINE_M <= metres
    shut = np.zeros((n, n), bool)
    if len(edges):
        shut[:] = True
        for polygon in edges:
            shut &= within(1 - paint(polygon), edge_m + spare)
    for zone in zones:
        shut |= within(paint(zone.vertices), zone.radius * scale + spare)
    for x, y, radius in bosses:
        shut |= np.hypot(at[None] - x * scale, at[:, None] - y * scale) <= radius + spare
    return shut


class Sky:
    """free：每格能不能飞；high[方向]：朝那个方向飞时大约多高；plain[方向]：飞过一格要几秒；pace[方向]：再加上容易出事的地方折合的几秒，
    挑走法用它。格子用一个整数编号：行 × size + 列；地图米是底图像素 × scale，x 向右、y 向下。"""

    def __init__(self, region, ground, shut, stations=()):
        self.region, self.ground, self.scale, self.stations = region, ground, ground.scale, tuple(stations)
        data, self.size = ground.data, shut.shape[0] // PARTS
        at = (np.arange(shut.shape[0]) + .5) * FINE_M / self.scale
        world = data.world(*(v.ravel() for v in np.meshgrid(at, at)))
        limit = math.inf if data.limit_y is None else data.limit_y - CEILING_M

        def read(grid):
            return np.full(shut.shape, np.nan) if grid is None else ground._read(grid, *world).reshape(shut.shape)
        need = ground.need_near(*world).reshape(shut.shape)
        hill = np.nan_to_num(read(ground._low), nan=-np.inf) > limit               # 比限高还高的山翻不过去
        shut = shut | (cv2.dilate(hill.astype(np.uint8), _disk(SPARE_M)) > 0)
        need = np.minimum(_filled(need), limit).astype(np.float32)
        tops = np.fmax(data.surface.sample(*world).reshape(shut.shape), read(ground._tops))
        roof = np.nan_to_num(read(ground._roof), nan=-np.inf) > need               # 头顶有悬空的石头：往上升会顶住
        over = cv2.dilate(np.nan_to_num(tops, nan=-1e6).astype(np.float32), _disk(NEAR_M)) - need
        risk = _coarse(np.maximum(cv2.dilate(roof.astype(np.uint8), _disk(NEAR_M)) * ROOF_S, np.interp(over, WALL_M, WALL_S)))
        self.shut, self.free = shut, _coarse(shut) == 0
        self.high, self.plain, self.pace = [], [], []
        for k in range(WAYS):
            z, steep = self._profile(np.where(shut, 1e5, need).astype(np.float32), need, math.pi * k / WAYS, limit)
            self.high.append(z)
            plain = np.where(self.free, CELL_M / SPEED_MPS + RISE_S * steep * CELL_M, BLOCKED_S)
            self.plain.append(plain.ravel().tolist())
            self.pace.append((plain + risk).ravel().tolist())
        self.open, self.risk = self.free.ravel().tolist(), risk
        self.x = np.tile((np.arange(self.size) + .5) * CELL_M, self.size)
        self.y = np.repeat((np.arange(self.size) + .5) * CELL_M, self.size)
        self._strides, self._ways = {}, {}

    @staticmethod
    def _profile(walled, need, angle, limit):
        """朝 angle 飞过每一处时大约多高、每前进 1 米起伏多少米。"""
        ux, uy = math.cos(angle), math.sin(angle)
        low = walled.copy()
        for k in range(1, round(SIDE_M / FINE_M) + 1):               # 往低处偏
            for side in (-k, k):
                low = np.minimum(low, _shift(walled, round(-side * uy), round(side * ux), 1e5) + SIDE_COST * FINE_M * k)
        low = np.where(low > 9e4, need, low)
        z = low.copy()
        for k in range(1, int(AHEAD_M / FINE_M) + 1):                # 来得及升过前面的山；翻过去以后慢慢降
            di, dj = round(k * ux), round(k * uy)
            for far, slope in ((_shift(low, di, dj, -1e5), CLIMB), (_shift(low, -di, -dj, -1e5), SINK)):
                z = np.maximum(z, far - slope * FINE_M * k)
        z = np.minimum(z + LIFT_M, limit)
        di, dj = round(2 * ux), round(2 * uy)
        steep = np.abs(_shift(z, di, dj, np.nan) - z) / (FINE_M * math.hypot(di, dj))
        return _coarse(z), _coarse(np.nan_to_num(steep))

    # ---- 格子和坐标 ----

    def cell(self, x, y):
        """底图像素 → 格子。"""
        i, j = (min(self.size - 1, max(0, int(v * self.scale / CELL_M))) for v in (x, y))
        return j * self.size + i

    def pixel(self, cell):
        return float(self.x[cell]) / self.scale, float(self.y[cell]) / self.scale

    def nearest_free(self, x, y, reach_m=20.):
        """离这里最近的能飞的格子；reach_m 米内没有就是 None。"""
        gap = np.hypot(self.x - x * self.scale, self.y - y * self.scale)
        gap[~self.free.ravel()] = np.inf
        cell = int(gap.argmin())
        return cell if gap[cell] <= reach_m else None

    def stride(self, a, b):
        """从格子 a 直着到 b：(方向, 沿途每格的编号差, 每格折合几格长, 多少米)。只跟两格的相对位置有关，记住不重算。"""
        n = self.size
        di, dj = b % n - a % n, b // n - a // n
        found = self._strides.get((di, dj))
        if found is None:
            steps = max(abs(di), abs(dj))
            way = round(math.atan2(dj, di) / (math.pi / WAYS)) % WAYS
            offsets = tuple(round(dj * k / max(1, steps)) * n + round(di * k / max(1, steps)) for k in range(steps + 1))
            found = self._strides[di, dj] = way, offsets, math.hypot(di, dj) / (steps + 1), math.hypot(di, dj) * CELL_M
        return found

    def straight(self, a, b, table=None):
        """直着飞 a 到 b 折合几秒（table 给 plain 就是真的几秒）；中间有不能进的地方时大于 NEVER。"""
        way, offsets, share, _ = self.stride(a, b)
        pace = (table or self.pace)[way]
        return sum(pace[a + o] for o in offsets) * share

    def clear(self, a, b):
        """从 a 直着到 b（地图米）能不能飞。按 4 米的小格看：贴着禁区边上走时，8 米的格子太粗。擦着边角过去四米以内不算，本来就让开了 7 米。"""
        line = np.linspace(a, b, 2 + int(math.dist(a, b) / 2.))
        i, j = np.clip((line / FINE_M).astype(int), 0, len(self.shut) - 1).T
        shut = self.shut[j, i]
        return not (shut[0] or shut[-1] or shut.sum() > 2)

    def inside(self, track):
        """航迹 [(秒, x, y, …)] 的每一刻，是不是在不能进的地方里（连该让开的几米）。"""
        i, j = np.clip((track[:, 1:3] * self.scale / FINE_M).astype(int), 0, len(self.shut) - 1).T
        return self.shut[j, i]

    def way_out(self, x, y, reach=16):
        """站在这里（地图米），离开不能进的地方最近往哪边走多远（向量，米）；本来就在外面、或者附近都出不去，是零。"""
        i, j = int(x / FINE_M), int(y / FINE_M)
        left, top = max(0, i - reach), max(0, j - reach)
        v, u = np.nonzero(~self.shut[top:j + reach + 1, left:i + reach + 1])
        if not len(u) or not self.shut[j, i]:
            return np.zeros(2)
        out = np.column_stack([(u + left + .5) * FINE_M - x, (v + top + .5) * FINE_M - y])
        return out[np.hypot(*out.T).argmin()]

    def danger(self, track, risk):
        """照航迹飞，到每一刻为止，经过容易出事的地方、不能进的地方，一共折合多花几秒。risk 是每格多花几秒。"""
        at = track[:, 1:3] * self.scale
        i, j = np.clip((at / CELL_M).astype(int), 0, self.size - 1).T
        gone = np.hypot(*np.diff(at, axis=0, prepend=at[:1]).T)
        return np.cumsum((risk[j, i] + SHUT_S * self.inside(track)) * np.where(gone > 10., 0., gone) / CELL_M)       # 一下子跳出去那么远的是传送

    # ---- 绕路 ----

    def spread(self, sources, goal=None):
        """从 {格子: 起步几秒} 往外铺，返回 ({格子: 几秒}, {格子: 从哪格来})。给了 goal 到那里就停。"""
        n, total = self.size, self.size ** 2
        steps = [(sign * step, self.pace[way], length) for step, way, length in
                 ((1, 0, 1.), (n, WAYS // 2, 1.), (n + 1, WAYS // 4, math.sqrt(2)), (n - 1, 3 * WAYS // 4, math.sqrt(2))) for sign in (1, -1)]
        gi, gj = (0, 0) if goal is None else (goal % n, goal // n)
        ahead = (lambda c: 0.) if goal is None else (lambda c: math.hypot(c % n - gi, c // n - gj) * CELL_M / SPEED_MPS)
        cost, back = dict(sources), dict.fromkeys(sources)
        heap = sorted((t + ahead(c), t, c) for c, t in sources.items())
        while heap:
            _, t, c = heappop(heap)
            if c == goal:
                break
            if t > cost[c]:
                continue
            for step, pace, length in steps:
                near = c + step
                if not 0 <= near < total or abs(near % n - c % n) > 1:
                    continue
                more = t + (pace[c] + pace[near]) / 2 * length
                if more < min(NEVER, cost.get(near, math.inf)):
                    cost[near], back[near] = more, c
                    heappush(heap, (more + ahead(near), more, near))
        return cost, back

    def taut(self, back, cell):
        """铺出来的走法拉直：能直着飞、又不更慢的地方不拐弯。返回格子，从起点到 cell。"""
        cells = [cell]
        while back[cells[-1]] is not None:
            cells.append(back[cells[-1]])
        cells.reverse()
        along = [0.]
        for a, b in zip(cells, cells[1:]):
            along.append(along[-1] + self.straight(a, b))
        out, i = [cells[0]], 0
        while i < len(cells) - 1:
            j = len(cells) - 1
            while j > i + 1 and self.straight(cells[i], cells[j]) > 1.02 * (along[j] - along[i]):
                j -= 1
            out.append(cells[j])
            i = j
        return out

    def way(self, a, b):
        """a 到 b 怎么飞：(几秒, 经过的格子)。直着飞不过去就绕；绕也到不了是 (无穷大, ())。"""
        key = (a, b) if a <= b else (b, a)
        found = self._ways.get(key)
        if found is None:
            cells = key
            if self.straight(*key) >= NEVER:
                cost, back = self.spread({key[0]: 0.}, key[1])
                cells = tuple(self.taut(back, key[1])) if key[1] in cost else ()
            found = self._ways[key] = sum(self.straight(p, q, self.plain) for p, q in zip(cells, cells[1:])) if cells else math.inf, cells
        return found if a <= b else (found[0], found[1][::-1])

    def seconds(self, a, b):
        """在空中从 a 飞到 b（底图像素）要几秒，含爬升和绕行；到不了是无穷大。"""
        return self.way(self.cell(*a), self.cell(*b))[0]

    def takeoff(self, station, cell):
        """从传送点落脚处原地升到能往前飞的高度要几秒。"""
        low = min(float(z.flat[cell]) for z in self.high)
        return TAKEOFF_S + max(0., low - station.z) / HOVER_MPS


def open_sky(region, clearance=15., territory=None, avoid=()):
    """打开一张真实地图；没有本机数据包返回 None。avoid：另外要绕开的地方 [(x, y, 多少米以内)]，和首领领地一样。"""
    from apmap.bsm.regions import load_game_boundary
    from src.kibo import boss_territory, line_route, susu
    from src.kibo.exact_ground import ground_for
    from src.kibo.no_go import zones
    from src.kibo.sweep_store import region_index
    ground = ground_for(region, clearance)
    if ground is None:
        return None
    data = susu.load()
    learned = boss_territory.load(line_route.TERRITORY if territory is None else territory)
    bosses = [(p.x, p.y, boss_territory.radius(learned, region, (p.x, p.y)))
              for p in region_index(data, region).points if p.category == "地区首领"]
    shut = shut_grid(ground.scale, ground.data.side, load_game_boundary().get(region) or (), zones(region, ground.scale, True), [*bosses, *avoid])
    return Sky(region, ground, shut, stations(region, ground, data))


def stations(region, ground, data):
    """软件真的会用的传送点（和 teleport.nearest_transfer 同一套排除），带落脚处的坐标和高度。"""
    from src.kibo.teleport import BORDER_RADIUS
    gates = [p for p in data.points if p.region == region and p.category == "transfer"]
    borders = [(p.x, p.y) for p in gates if p.sub == "sceneBorderTransfer"]
    landings = [(ground.data.pixel(p.x, p.z), p.y) for p in ground.data.places]
    found = []
    for p in gates:
        if p.sub not in ("transfer", "subTransfer") or any(math.dist((p.x, p.y), b) <= BORDER_RADIUS for b in borders):
            continue                                       # 场景边界上的传送点会把人送进另一张图
        spot, z = min(landings, key=lambda row: math.dist(row[0], (p.x, p.y)), default=((p.x, p.y), None))
        if z is None or math.dist(spot, (p.x, p.y)) * ground.scale > 25.:
            spot, z = (p.x, p.y), ground.surface(p.x, p.y)
        if z is not None:
            found.append(Station(p.name, (p.x, p.y), spot, z))
    return found
