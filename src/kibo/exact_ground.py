"""按游戏真实地形回答「这里地面多高、往前飞至少要多高」。只读数据，不产生任何键鼠输入。

数据来自 game_data（1 米地形 + 水面 + 电脑版碰撞体），没有数据包就用不了，调用方退回 terrain_floor。
和 terrain_floor 的区别：没有空洞要猜；沿「角色现在的位置 → 接下来的航点」现算，不是只算路线本身。
约定见 docs/spec/exact-terrain-flight.md。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from functools import lru_cache

import numpy as np

from src.kibo import game_data
from src.kibo.game_data import NODATA, UNIT_M, WATER

STEP_M = 2.              # 沿路径每隔这么远取一站
FULL_M = 3               # 航线两侧这么近之内的地面按足额净空
SIDE_M = 5               # ……再到这么远只要高出 SIDE_CLEAR_M：崖壁离这么远就擦不到（坐骑碰撞半径 1 米，定位误差约 1 米），
SIDE_CLEAR_M = 6.        #    再远的不管。2026-12-22 之前看到 12 米，峡谷里两边都是崖，只能从崖顶上飞
NARROW_M = 2             # 树、石柱这类窄东西再往外多让这么多米（obstacle_grid 里已经外扩了一个身位）
HARD_M = 4.              # 眼看要撞上时，至少要高出这么多
LOW_M = 5.               # 边飞边升的途中，净空可以暂时少到这么多；再少就得停下来升
OBSTACLE_MARGIN_M = 10.  # 从树、石柱这类窄东西的顶上过要留的高度
OBSTACLE_MIN_M = 3.      # 比地面高出不到这么多的不算障碍
HEAD_ROOM_M = 8.         # 飞行高度的正常浮动；头顶的东西低于「净空 + 余量 + 这个」就当成要翻过去的
BODY_M = 3               # 坐骑半宽加定位误差：障碍物往外扩这么多米
TALL_BODY_M = 2.         # 人从脚到头：头顶离底面不到这么多就进不去
ROOF_M, ROOF_SIDES, ROOF_JOIN_M = 1.5, 3, 3.   # 前后左右各看这么远，四边至少三边头上也有（高低差不到 3 米算同一块），才算在它底下
UNDER_M = 6.             # 从悬空的岩架、桥底下钻过去时，头顶要留的高度
OVER_EASY_M = 20.        # 从现在的高度再升这么多就能从上面翻过去的，不钻
PLACE_NEAR_M = 8.        # 离传送点这么近，就用传送点自带的落地高度
STAND_NEAR_M = 12.       # 有估计高度时，落脚面与估计相差不到这么多才按估计选层
FOOT_M = (1.5, 3.)       # 落脚处的定位误差：这么大一圈里的面都可能是真正踩着的那个
FOOT_STEP_M = 1.5        # 高低差在这以内当成同一个面
CEILING_NEAR_M = 5.      # 顶离限高不到这么多：翻不过去
WALL_M = 300.
WATER_TAG, LAND_TAG = 1, 0


@dataclass(frozen=True)
class Ahead:
    """前方一段路：s 是离现在的距离（米），need 是那里想要飞到的绝对高度，没有数据处为 NaN；
    cap 是那里最多能飞多高（上面有要钻过去的岩架、桥），没有限制处为无穷大；
    floor 是再低就危险的高度：正在往上升、暂时没到 need 时，只要不低于它就不用停。没给就和 need 一样。"""
    s: np.ndarray
    need: np.ndarray
    surface: np.ndarray
    cap: np.ndarray = field(default=None)
    floor: np.ndarray = field(default=None)

    def __post_init__(self):
        if self.cap is None:
            object.__setattr__(self, "cap", np.full(len(self.s), np.inf))
        if self.floor is None:
            object.__setattr__(self, "floor", self.need)

    def highest(self, reach=math.inf):
        known = self.need[(self.s <= reach) & np.isfinite(self.need)]
        return float(known.max()) if len(known) else None

    def envelope(self, slope, reach=math.inf):
        """现在就该有的高度：按每前进 1 米最多升 slope 米往回推，来得及在每一站之前升到位。"""
        ok = (self.s <= reach) & np.isfinite(self.need)
        return float((self.need[ok] - slope * self.s[ok]).max()) if ok.any() else None


@lru_cache(maxsize=4)
def _obstacles(region, version, gap):
    """整张图「挡在飞行高度上的东西」的顶（1 米一格，已按坐骑半宽外扩），没有障碍处为 NODATA。"""
    import cv2
    data = game_data.load(region)
    if data is None or data.version != version:
        return None
    return obstacle_grid(data, gap, cv2)


def obstacle_grid(data, gap, cv2=None):
    if cv2 is None:
        import cv2
    table, surface = data.solids, np.asarray(data.surface.values)
    out = np.full(surface.shape, NODATA, np.int16)
    counts = np.diff(table.starts)
    cells = np.nonzero(counts)[0]
    if not len(cells):
        return out
    col = np.round(table.x0 + (cells // table.nz) * table.cell - data.surface.x0).astype(np.int64)
    row = np.round(table.z0 + (cells % table.nz) * table.cell - data.surface.z0).astype(np.int64)
    ok = (col >= 0) & (row >= 0) & (col < surface.shape[1]) & (row < surface.shape[0])
    cells, col, row = cells[ok], col[ok], row[ok]
    base = surface[row, col]
    ok = base != NODATA
    cells, col, row = cells[ok], col[ok], row[ok]
    base = base[ok] * UNIT_M
    top = base.copy()
    for k in range(int(counts.max())):
        live = np.nonzero(counts[cells] > k)[0]
        if not len(live):
            break
        at = table.starts[cells[live]] + k
        lo, hi = table.lo[at], table.hi[at]
        joined = (lo <= top[live] + gap) & (hi > top[live])
        top[live] = np.where(joined, hi, top[live])
    high = top - base >= OBSTACLE_MIN_M
    out[row[high], col[high]] = np.clip(np.round(top[high] / UNIT_M), -32767, 32767).astype(np.int16)
    size = 2 * BODY_M + 1
    return cv2.dilate(out, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size)))


@lru_cache(maxsize=4)
def _roofs(region, version):
    data = game_data.load(region)
    return None if data is None or data.version != version else roof_grid(data)


def roof_grid(data):
    """每格附近最高的「底面」有多高（已按身位外扩），没有实体处为 NODATA。飞行高度比它还高的地方头顶不可能有东西，不用细查。"""
    import cv2
    table, shape = data.solids, data.surface.values.shape
    out = np.full(shape, NODATA, np.int16)
    counts = np.diff(table.starts)
    cells = np.nonzero(counts)[0]
    if not len(cells):
        return out
    high = np.maximum.reduceat(np.asarray(table.lo, np.float64), table.starts[cells])
    col = np.round(table.x0 + (cells // table.nz) * table.cell - data.surface.x0).astype(np.int64)
    row = np.round(table.z0 + (cells % table.nz) * table.cell - data.surface.z0).astype(np.int64)
    ok = (col >= 0) & (row >= 0) & (col < shape[1]) & (row < shape[0])
    out[row[ok], col[ok]] = np.clip(np.ceil(high[ok] / UNIT_M), -32767, 32767).astype(np.int16)
    size = 2 * (BODY_M + 2) + 1          # _ledges 会看前后左右一个身位，每处再看周围一格
    return cv2.dilate(out, np.ones((size, size), np.uint8))


@lru_cache(maxsize=4)
def _needs(region, version, clearance):
    data = game_data.load(region)
    if data is None or data.version != version:
        return None
    return need_grid(data, clearance, _obstacles(region, version, gap_for(clearance)))


def need_grid(data, clearance, tops=None):
    """整张图「飞过这里至少要多高」（1 米一格，单位 UNIT_M），两侧的地面和窄东西都算上了；没有数据处为 NODATA。"""
    import cv2
    surface = np.asarray(data.surface.values).astype(np.int16)

    def around(grid, metres, more):
        size = 2 * int(metres) + 1
        wide = cv2.dilate(grid, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))).astype(np.int32)
        return np.where(wide == NODATA, NODATA, wide + round(more / UNIT_M))
    out = np.maximum(around(surface, FULL_M, clearance), around(surface, SIDE_M, SIDE_CLEAR_M))
    if tops is not None:
        out = np.maximum(out, around(tops, NARROW_M, OBSTACLE_MARGIN_M))
    return np.clip(out, NODATA, 32767).astype(np.int16)


@lru_cache(maxsize=4)
def _lows(region, version, gap):
    data = game_data.load(region)
    return None if data is None or data.version != version else low_grid(data, _obstacles(region, version, gap))


def low_grid(data, tops=None):
    """整张图「飞过这里再低就危险」的高度（格子和 need_grid 一样）。"""
    import cv2
    surface = np.asarray(data.surface.values).astype(np.int16)
    size = 2 * FULL_M + 1
    out = cv2.dilate(surface, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))).astype(np.int32)
    if tops is not None:
        out = np.maximum(out, tops)              # tops 已经外扩过一个身位
    return np.where(out == NODATA, NODATA, np.clip(out + round(LOW_M / UNIT_M), NODATA, 32767)).astype(np.int16)


def gap_for(clearance):
    """头顶的东西离地面不到这么高，就钻不过去，要从上面翻。"""
    return round(float(clearance) + OBSTACLE_MARGIN_M + HEAD_ROOM_M, 1)


class ExactGround:
    """一张图的地面查询。x、y 都是 8192 底图像素。tops 是 obstacle_grid 的结果，None 表示没有障碍数据；
    roofs 是 roof_grid 的结果，只用来跳过头顶没有东西的地方，None 就逐处细查，结果一样；needs、lows 是 need_grid、low_grid 的结果，没给就现做。"""

    def __init__(self, data, clearance, tops, roofs=None, needs=None, lows=None):
        self.data, self.clearance, self._tops, self._roof = data, float(clearance), tops, roofs
        self._needs = need_grid(data, self.clearance, tops) if needs is None else needs
        self._low = low_grid(data, tops) if lows is None else lows
        self.scale = data.scale

    # ---- 与 terrain_floor.Sampler 相同的读法，旧代码可以直接用 ----

    def tagged(self, x, y):
        wx, wz = self.data.world(x, y)
        h = self.data.surface.at(wx, wz)
        if h is None:
            return ()
        i, j, ok = self.data.surface._index([wx], [wz])
        wet = bool(ok[0]) and bool(self.data.flags[j[0], i[0]] & WATER)
        return ((h, WATER_TAG if wet else LAND_TAG),)

    def layers(self, x, y):
        return tuple(h for h, _ in self.tagged(x, y))

    def wet(self, x, y, metres):
        """身边这么远以内（方的）有没有露着的水面。"""
        i, j, _ = self.data.surface._index(*[[v] for v in self.data.world(x, y)])
        far = math.ceil(metres / self.data.surface.cell)
        rows, columns = (slice(max(0, int(k[0]) - far), max(0, int(k[0]) + far + 1)) for k in (j, i))
        return bool((self.data.flags[rows, columns] & WATER).any())

    def top(self, x, y, ground, centre=False, gap=None):
        """窄障碍物的顶；比 ground 低的不算。"""
        value = self.obstacle(x, y)
        return value if value is not None and value > ground else None

    # ---- 新接口 ----

    def surface(self, x, y):
        return self.data.surface.at(*self.data.world(x, y))

    def obstacle(self, x, y):
        if self._tops is None:
            return None
        i, j, ok = self.data.surface._index(*[[v] for v in self.data.world(x, y)])
        raw = int(self._tops[j[0], i[0]]) if ok[0] else NODATA
        return None if raw == NODATA else raw * UNIT_M

    def place(self, x, y, reach=PLACE_NEAR_M):
        """附近的传送点落地高度；离得远返回 None。"""
        wx, wz = self.data.world(x, y)
        near = min(self.data.places, key=lambda p: (p.x - wx) ** 2 + (p.z - wz) ** 2, default=None)
        if near is None or math.hypot(near.x - wx, near.z - wz) > reach:
            return None
        return near.y

    def stand(self, x, y, near=None):
        """站在 (x, y) 时脚下多高。near 是估计的高度：石头、树、屋顶和地面叠着时，用它分清站在哪一层。"""
        wx, wz = self.data.world(x, y)
        base = self.data.surface.at(wx, wz)
        if near is None or not math.isfinite(near):
            return base
        levels = [v for v in (base, self.data.ground.at(wx, wz)) if v is not None]
        levels += [hi for _, hi in self.data.solids.intervals(wx, wz)]
        close = [v for v in levels if abs(v - near) <= STAND_NEAR_M]
        return min(close, key=lambda v: abs(v - near)) if close else base

    def footing(self, x, y, near=None, sigma=math.inf, below=math.inf):
        """垂直落地后踩在多高的面上：(高度, 误差)。定位有一两米误差，身边几米内的面都可能是真正踩着的，
        按「有多少处是这个高度」和「离推算高度多远」综合挑一个；挑不准时误差就大，不能当准数用。没有地面数据返回 None。
        below：从多高垂直降下来的。每一处先碰到的是它底下最高的那个面，再往下的到不了。"""
        wx, wz = self.data.world(x, y)
        spots = [(0., 0.)] + [(r * math.cos(k * math.pi / 4), r * math.sin(k * math.pi / 4)) for r in FOOT_M for k in range(8)]
        levels = []
        for dx, dz in spots:
            base = self.data.surface.at(wx + dx, wz + dz)
            if base is not None:
                here = [base] + [hi for _, hi in self.data.solids.intervals(wx + dx, wz + dz) if hi > base + FOOT_STEP_M]
                here = [max([v for v in here if v <= below], default=base)] if math.isfinite(below) else here
                levels += [(v, 1. / len(here)) for v in here]
        if not levels:
            return None
        known = near is not None and math.isfinite(near) and math.isfinite(sigma)
        spread = max(1., sigma) if known else 1.
        rows = np.array(levels)
        gap = (rows[:, 0] - near) / spread if known else np.zeros(len(rows))
        weight = rows[:, 1] * np.exp(-.5 * np.minimum(gap * gap, 200.)) + 1e-90
        best = max(rows[:, 0], key=lambda v: weight[np.abs(rows[:, 0] - v) <= FOOT_STEP_M].sum())
        close = np.abs(rows[:, 0] - best) <= FOOT_STEP_M
        height = float(np.average(rows[close, 0], weights=weight[close]))
        return height, float(math.sqrt(np.average((rows[:, 0] - height) ** 2, weights=weight)))

    def overhead(self, x, y):
        """头顶悬着的东西：[(底, 顶)]，从低到高。定位有一两米误差，身边大半圈都在它底下才算在它底下。"""
        wx, wz = self.data.world(x, y)
        rows = []
        for dx, dz in ((0., 0.), (ROOF_M, 0.), (-ROOF_M, 0.), (0., ROOF_M), (0., -ROOF_M)):
            base = self.data.surface.at(wx + dx, wz + dz)
            rows.append([(lo, hi) for lo, hi in self._solid(wx + dx, wz + dz) if base is None or lo > base + TALL_BODY_M])
        found = []
        for lo, hi in rows[0]:
            near = [low for other in rows[1:] for low, high in other if low <= hi + ROOF_JOIN_M and high >= lo - ROOF_JOIN_M]
            if len(near) >= ROOF_SIDES:
                found.append((min(lo, float(np.median(near))), hi))
        return found

    def _ledges(self, x, z, above):
        """世界坐标 (x, z) 一个身位内、整个在 above 之上的悬空物：[(底, 顶)]，从低到高，挨着的并成一块。"""
        found = []
        for dx, dz in ((0, 0), (BODY_M, 0), (-BODY_M, 0), (0, BODY_M), (0, -BODY_M)):
            found += [(lo, hi) for lo, hi in self.data.solids.intervals(x + dx, z + dz) if lo > above]
        merged = []
        for lo, hi in sorted(found):
            if merged and lo <= merged[-1][1] + 2 * UNDER_M:
                merged[-1][1] = max(merged[-1][1], hi)
            else:
                merged.append([lo, hi])
        return merged

    def _under_or_over(self, s, need, xs, zs, z, up, down):
        """悬空的岩架、桥：按能飞出来的最低航迹判断。钻得过去就给出限高，钻不过去整段改成从上面翻。"""
        cap = np.full(len(s), np.inf)
        known = np.isfinite(need)
        if not known.any() or z is None or not math.isfinite(z):
            return need, cap
        need, look = need.copy(), known
        if self._roof is not None:
            i, j, ok = self.data.surface._index(xs, zs)
            high = np.full(len(s), np.inf)       # 图外不知道，照样细查
            high[ok] = self._roof[j[ok], i[ok]] * UNIT_M
            look = known & (high > np.where(known, need, 0.))
        ledges = [self._ledges(a, b, n) if ok else [] for a, b, n, ok in zip(xs, zs, need, look)]
        if not any(ledges):
            return need, cap
        for _ in range(8):
            # 能飞出来的最低航迹：来得及升到后面每一站，又不能比现在直接俯冲还低
            track = np.where(known, need, -np.inf)
            for i in range(len(s) - 2, -1, -1):
                track[i] = max(track[i], track[i + 1] - up * (s[i + 1] - s[i]))
            track = np.maximum(track, z - down * s)
            changed = False
            cap[:] = np.inf
            for i, row in enumerate(ledges):
                for lo, hi in row:
                    if track[i] + UNDER_M <= lo and hi + OBSTACLE_MARGIN_M - z > min(OVER_EASY_M, up * s[i]):
                        cap[i] = min(cap[i], lo - UNDER_M)
                        break
                    if track[i] < hi + OBSTACLE_MARGIN_M:
                        need[i] = max(need[i], hi + OBSTACLE_MARGIN_M)
                        changed = True
            if not changed:
                break
        return need, cap

    def _solid(self, wx, wz):
        """这一格里的实体高度区间，中间的缝容不下人的并成一块。"""
        table = self.data.solids
        i, j = math.floor((wx - table.x0) / table.cell), math.floor((wz - table.z0) / table.cell)
        if not (0 <= i < table.nx and 0 <= j < table.nz):
            return []
        k = i * table.nz + j
        rows = sorted(zip(table.lo[table.starts[k]:table.starts[k + 1]].tolist(), table.hi[table.starts[k]:table.starts[k + 1]].tolist()))
        merged = []
        for lo, hi in rows:
            if merged and lo <= merged[-1][1] + TALL_BODY_M:
                merged[-1][1] = max(merged[-1][1], hi)
            else:
                merged.append([lo, hi])
        return merged

    def need_near(self, wx, wz):
        """飞过这些地方（世界坐标，米）至少要多高；没有数据处为 NaN。"""
        return self._read(self._needs, wx, wz)

    def _read(self, grid, wx, wz):
        i, j, ok = self.data.surface._index(wx, wz)
        out = np.full(len(ok), np.nan)
        raw = grid[j[ok], i[ok]]
        out[ok] = np.where(raw == NODATA, np.nan, raw * UNIT_M)
        return out

    def straight(self, x, y, course_deg, reach_m, step_m=STEP_M, aim_deg=None, turn=0., delay_m=0.):
        """接下来 reach_m 米，每处最少要多高才不会真的撞上（不含平时的净空）。先照现在的航向飞 delay_m 米
        （位置慢半拍、转向要时间），再以每米 turn 度转向 aim_deg；没给 aim_deg 就一直照现在的航向。"""
        s = np.arange(0., reach_m + step_m * .5, step_m)
        course = np.full(len(s) - 1, float(course_deg))
        if aim_deg is not None:
            left = (aim_deg - course_deg + 180.) % 360. - 180.
            course += np.sign(left) * np.minimum(abs(left), turn * np.maximum(0., s[1:] - delay_m))
        a = np.radians(course)
        wx, wz = self.data.world(x, y)
        cx = wx + np.r_[0., np.cumsum(step_m * np.sin(a))]
        cz = wz + np.r_[0., np.cumsum(step_m * np.cos(a))]
        surface = self.data.surface.sample(cx, cz)
        need = surface + HARD_M
        if self._tops is not None:
            i, j, ok = self.data.surface._index(cx, cz)
            raw = np.full(len(s), NODATA, np.int64)
            raw[ok] = self._tops[j[ok], i[ok]]
            need = np.fmax(need, np.where(raw == NODATA, np.nan, raw * UNIT_M + HARD_M))
        return Ahead(s, need, surface)

    def ahead(self, path, reach_m, step_m=STEP_M, *, z=None, up=.55, down=1.):
        """沿 path（底图像素折线，第一点是角色现在的位置）往前 reach_m 米，每站至少要飞多高。
        z 是现在的高度，up、down 是边飞边升降的坡度：给了才能判断悬空的东西该钻还是该翻。"""
        points = [(float(a), float(b)) for a, b in path]
        xs, zs = (np.array(v, np.float64) for v in zip(*(self.data.world(a, b) for a, b in points)))
        legs = np.hypot(np.diff(xs), np.diff(zs))
        keep = np.r_[True, legs > 1e-6]
        xs, zs = xs[keep], zs[keep]
        if len(xs) < 2:
            xs, zs = np.r_[xs[:1], xs[:1] + 1e-3], np.r_[zs[:1], zs[:1]]
        legs = np.hypot(np.diff(xs), np.diff(zs))
        along = np.r_[0., np.cumsum(legs)]
        total = min(float(reach_m), float(along[-1]))
        s = np.arange(0., total + step_m * .5, step_m)
        leg = np.clip(np.searchsorted(along, s, side="right") - 1, 0, len(legs) - 1)
        t = np.clip((s - along[leg]) / legs[leg], 0., 1.)
        cx, cz = xs[leg] + np.diff(xs)[leg] * t, zs[leg] + np.diff(zs)[leg] * t
        plain = self.need_near(cx, cz)
        need, cap = self._under_or_over(s, plain, cx, cz, z, up, down)
        over = need > plain + .01                # 要从上面翻过去的岩架
        floor = np.fmin(need, np.where(over, need - OBSTACLE_MARGIN_M + LOW_M, self._read(self._low, cx, cz)))
        return Ahead(s, need, self.data.surface.sample(cx, cz), cap, floor)


class Skyline:
    """挑路线用：每个地方最高的东西（地面、水面、树、石柱）有多高。读法和 terrain_floor.Sampler 一样，给 reroute 用。"""

    def __init__(self, ground):
        self.ground, self.scale = ground, ground.scale

    def layers(self, x, y):
        tops = [v for v in (self.ground.surface(x, y), self.ground.obstacle(x, y)) if v is not None]
        if not tops:
            return ()
        limit = self.ground.data.limit_y
        # 比限高还高的山飞不过去：当成特别高，挑路线时绕开
        return (max(tops) + (WALL_M if limit is not None and max(tops) > limit - CEILING_NEAR_M else 0.),)


def forget():
    """数据刚装上、重装过：以前记着的（多半是「没有」）都不算了。"""
    for kept in (ground_for, _needs, _lows, _roofs, _obstacles):
        kept.cache_clear()


@lru_cache(maxsize=8)
def ground_for(region, clearance):
    """跑图用的入口；没有数据包返回 None。同一设置整个会话只做一次。"""
    from src.kibo import data_pack
    for _ in range(2):
        data = game_data.load(region)
        if data is None:
            return None
        try:
            return ExactGround(data, clearance, _obstacles(data.region, data.version, gap_for(clearance)),
                               _roofs(data.region, data.version), _needs(data.region, data.version, float(clearance)),
                               _lows(data.region, data.version, gap_for(clearance)))
        except Exception:
            folder, data = game_data.ROOT / data.version, None      # 先放开：开着的文件 Windows 不让换
        if not data_pack.mend(folder, region):
            return None  # 数据对不上时按没有数据包处理，照原来的方式飞
    return None
