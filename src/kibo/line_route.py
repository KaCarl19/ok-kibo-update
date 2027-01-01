"""把用户在大地图上随手画的线变成能飞的路线；同一套计算也给一批登记点排最省时间的走法。

只做计算：不读画面、不发按键，存文件只写调用方给的路径。能取消、能报进度。约定见 docs/spec/line-route.md。
坐标都是 8192 底图像素，长度是米，时间是秒。路线只给平面上的航点，高度由飞行时现算（exact_ground、weave），
所以这里要保证的是：不穿翻不过去的山，不进禁飞区和首领领地，不出地图红线，每一段都有传送点能到。
"""
from __future__ import annotations

import math
import random
import re
import time
from dataclasses import dataclass, replace
from functools import cached_property, lru_cache
from heapq import heappop, heappush
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from src.kibo import caves
from src.kibo.json_file import replace_json
from src.kibo.swept import Rule, rule_now

TERRITORY = Path(__file__).resolve().parents[2] / "user_data" / "boss_territory.json"
MAP_PX = 8192
_RAMP = np.arange(2 * MAP_PX, dtype=float)
FINE = 2048              # 挡路图每边这么多格，和 obstacles 的障碍图对齐，约 1 米一格
COARSE = 8               # 找路时 8 格并成一格，约 8–10 米
EDGE, ZONE, BOSS, HILL, BUILDING = 1, 2, 4, 8, 16
KINDS = {EDGE: "edge", ZONE: "zone", BOSS: "boss", HILL: "hill", BUILDING: "building", 0: "pocket"}
SPARE = 6.               # 挡路的地方往外多算六格，一格约一米：转弯会甩出去几米。只求跑图时逐条精确检查一定通过的话，一格半就够
STATION_SPARE, STATION_M = 1.5, 30.      # 传送点落脚的地方周围这么多米，只多算一格半：有的紧挨着禁飞区、首领领地，照六格算它就用不了了
BOSS_SPARE_M = 5.        # 转弯会甩出去几米，别贴着领地边走
WALL_M = 8.              # 禁飞区自带的余量不到这么多的，按这么多算：空气墙只留了 3 米，偏几米就撞上
HILL_SIDE_M = 8.
HILL_OVER_M = 5.         # 「至少要飞多高」比限高还高出这么多，算翻不过去（离地只剩七八米，高度误差就有五六米）
RISE_COST = .42          # 找路时，沿途每起伏 1 米折合多飞这么多米
CLOSE_M, CLOSE_COST = 12., 2.5   # 离不能飞的地方不到这么远，路程按这么多倍算：转弯会甩出去几米，绕行时离边远一点

SMOOTH_M = 12.           # 手抖抹平用的窗口；有意画的直角会被切掉六七米
SHAKE_M = 4.             # 抹平以后差得超过这么多，才告诉用户改过
THIN_M = 4.              # 抽稀以后，离原来的线不超过这么远
GAP_M = 60.              # 两个航点最远隔这么远：切块、被迫跳过一个点时丢得少
LINE_MIN_M = 20.         # 比这还短的线不当回事
BESIDE_M = 80.           # 挪开以后离画线不超过这么远，线上的东西还扫得到，算沿着画线飞
FREE_MIN_M = 40.         # 两处障碍中间能飞的一小截不到这么长，就一起绕过去，不来回拐
BACK_M = 30.             # 提前这么远开始绕，拐得缓一些
FOLLOW_M = 30.           # 飞的路线离画的线不到这么远，才算照着画的飞
NEAR_M = 150.            # 传送点离航点这么近，跑图时就直接飞过去（「传送点距航点(米)」的默认值）
FIRST_M = 45.            # 传送点远时，第一个航点放在离它这么近的地方：跑图时按第一个航点挑传送点
CHAIN_M = 80.            # 离下一笔的第一个航点不到 60 米时，跑图时不传送、直接飞过去；留点余地

# 估时和估高度：2026-12-22 拿 26 段现有路线和 tools/sim_terrain_flight.py 对过，用时误差中位 4%、九成在 11% 以内。
# 实际多半飞得高一些，所以加 LIFT_M
STEP_M = 4.
CLIMB, SINK = .62, .6    # 边飞边升降时，每往前 1 米大约升降这么多米
LIFT_M = 4.
RISE_S = .066            # 每起伏 1 米多花的时间
SIDE_M, SIDE_COST = (-16., -8., 0., 8., 16.), .3   # 飞行时会自己往低处偏，估高度时也看两边
GEARS = ((.870, 10.), (.913, 10.), (.957, 10.))    # 骑上以后速度每 10 秒涨一档，30 秒到顶
UNKNOWN_SLOWER = 1.15    # 没有地形数据，不知道要翻多少山，多估一成半

# 离多近算扫到用全项目同一个 swept.rule_now()（现在是 100 米的球）。扣掉的误差比跑图账本 coverage.observe_exact 还多 3 米（水平方向）：
# 真飞会切弯、往低处偏。模拟里只扣 5 米时，说能扫到的有 2% 其实漏了，都是压在范围边上的
SCAN_SLACK_M, SCAN_SIDE_M, SCAN_HIGH_M = 4., 8., 6.
SCAN_STAY_M = 16.        # 要连续 1.5 秒在范围里
CAVE_M = 20.             # 站的地方比地表低这么多，就说它在洞里
SCAN_BLIND = .8          # 没有地形数据时按平面的八成算（100 米时是 80 米），和现有规划一致


class Cancelled(Exception):
    """调用方要求停下。"""


@dataclass(frozen=True)
class Options:
    speed: float = 10.24     # 平飞最快多少米/秒
    transfer_s: float = 25.  # 从打开地图到骑上坐骑（2026-12-21 实跑 60 次：中位 22 秒，平均 25 秒）
    block_m: float = 800.    # 连着飞这么远就找个传送点切一块，0 为不切
    limit_s: float = 60.     # over_targets 最多算这么久，到点就用目前最好的
    rule: Rule | None = None # 离多近算扫到，不给就照现在的扫描范围


@dataclass(frozen=True)
class Station:
    x: float
    y: float
    name: str = ""
    landing: tuple | None = None    # 落脚处，常在图标旁边十来米

    @property
    def spot(self):
        return self.landing or (self.x, self.y)


@dataclass(frozen=True)
class Boss:
    x: float
    y: float
    radius_m: float
    name: str = ""


@dataclass(frozen=True)
class Change:
    """路线和画的不一样的一处。line 是画线原来的那一段，route 是改成的样子，界面拿去高亮。"""
    kind: str                # smooth 抹平、approach 补上进场、jump 改成传送，其余是绕开的原因：KINDS 里的值
    why: str
    line: tuple
    route: tuple
    off_m: float = 0.


@dataclass(frozen=True)
class Trouble:
    """飞不了的一处：why 是原因，fix 是怎么改，line 是画线的那一段。"""
    kind: str
    why: str
    fix: str
    line: tuple = ()


@dataclass(frozen=True)
class Block:
    """从一个传送点出发连着飞的一块。jump 为真：和上一块不相连；为假：同一笔太长，跑图时在这里切开。"""
    station: Station
    points: tuple
    jump: bool
    metres: float            # 从落脚处算起
    seconds: float           # 含传送
    seen: tuple              # 这一块能扫到的登记点编号


@dataclass(frozen=True)
class LineRoute:
    region: str
    scale: float
    blocks: tuple = ()
    changes: tuple = ()
    troubles: tuple = ()
    seen: tuple = ()         # 整条路线能扫到的登记点编号
    missed: tuple = ()       # over_targets：扫不到的 (编号, 原因)
    exact: bool = False      # 按本机真实地形算的；为假时没有数据包，山和高度都没算
    clearance: float = 15.   # 照离地多少米算的；没有地形数据时不起作用
    any_mode: bool = True    # 「路线文件」也能原样飞；为假时穿过地图上标着的建筑，只能用「回放我的录制」那条路飞

    @property
    def flyable(self):
        return bool(self.blocks)

    @property
    def metres(self):
        return sum(b.metres for b in self.blocks)

    @property
    def seconds(self):
        return sum(b.seconds for b in self.blocks)

    @property
    def transfers(self):
        return len(self.blocks)

    def to_route(self, name):
        """现有的路线格式。要传送的地方记成新的一笔；太长的一笔不拆，跑图时「按传送点分块跑」会照 blocks 的样子切。"""
        from src.kibo.route import Route, Waypoint
        points = [Waypoint(x, y, scan=False, stroke_start=b.jump and not i) for b in self.blocks for i, (x, y) in enumerate(b.points)]
        return Route(name, self.region, points, arrive_m=10., source="drawn", replay=True)

    def save(self, path, name=None):
        """存成路线文件，「路线文件」和「回放我的录制」都能直接飞。后一种要一份配套轨迹才认，所以旁边放一份空的。"""
        if not self.blocks:
            raise ValueError("这条线飞不了，没有可以保存的路线")
        path = Path(path)
        if path.suffix != ".json":
            path = path.with_name(path.name + ".json")
        if path.with_suffix(".keys.json").exists():        # 会盖掉那份录制，回放时还会照它的按键升降
            raise ValueError("已经有一份同名的录制，换个名字再存")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.to_route(name or path.stem).save(path)
        track = dict(region=self.region, m_per_px=self.scale, samples=[])
        replace_json(path.with_suffix(".track.json"), track, ensure_ascii=True)
        return path


class _Job:
    def __init__(self, stopped, progress):
        self.stopped, self.progress, self.share = stopped, progress, 0.

    def check(self):
        if self.stopped is not None and self.stopped():
            raise Cancelled("已取消")

    def tell(self, share, text):
        self.check()
        self.share = max(self.share, min(1., share))
        if self.progress is not None:
            self.progress(self.share, text)


# ---- 一张图上哪里能飞 ----


class FlightMap:
    """blocked 每格是挡路原因的组合（EDGE 等），0 是能飞。need 是飞过那里至少要多高（每边 FINE/2 格），没有地形数据为 None。
    marked：要不要躲开地图上标着的建筑和陡崖。那是从底图颜色猜的；有真实地形就知道它们到底多高，直接从上面飞过去。"""

    def __init__(self, region, scale, blocked, need, stations, bosses=(), zones=(), ground=None, targets=(), marked=True):
        self.region, self.scale, self.need, self.ground = region, scale, need, ground
        self.stations, self.bosses, self.zones, self.targets = tuple(stations), tuple(bosses), tuple(zones), tuple(targets)
        self.cell = MAP_PX / FINE
        self.blocked = blocked if marked else blocked & ~np.uint8(BUILDING)
        self.shut, self.tight, self.marked = self.blocked > 0, blocked > 0, marked
        self.clearance = LineRoute.clearance if ground is None else ground.clearance
        # 排路线时同一个航点、同一段要问很多遍，记住答案
        self.station, self.rise = lru_cache(20000)(self.station), lru_cache(20000)(self.rise)

    def why(self, points):
        """每个点挡路的原因。"""
        at = np.asarray(points, float).reshape(-1, 2) / self.cell
        ok = ((at >= 0) & (at < FINE)).all(1)
        i, j = np.clip(at, 0, FINE - 1).astype(np.intp).T
        return np.where(ok, self.blocked[j, i], EDGE)

    def clear(self, a, b, tight=False):
        """直着从 a 飞到 b，沿途都能飞。tight：连地图上标的建筑也不碰，跑图时从传送点飞向第一个航点要过这一关。"""
        if min(*a, *b) < 0 or max(*a, *b) >= MAP_PX:
            return False
        n = int(math.dist(a, b) / self.cell) + 1
        ramp = _RAMP[:n + 1] / (n * self.cell)
        i, j = a[0] / self.cell + ramp * (b[0] - a[0]), a[1] / self.cell + ramp * (b[1] - a[1])
        return not (self.tight if tight else self.shut)[j.astype(np.intp), i.astype(np.intp)].any()

    def station(self, x, y):
        """跑图时会传送到哪里再飞过来：150 米内最近的传送点，直线飞不过来就没有。和 route.route_transfer 同一套规则。"""
        near = sorted((math.dist((s.x, s.y), (x, y)), k) for k, s in enumerate(self.stations))
        for gap, k in near:
            if gap * self.scale > NEAR_M:
                break
            s = self.stations[k]
            if self.crosses(ZONE, (s.x, s.y), (x, y)):
                continue
            return s if self.clear((s.x, s.y), (x, y), True) and self.clear(s.spot, (x, y), True) else None
        return None

    def crosses(self, kind, a, b):
        n = int(math.dist(a, b) / self.cell) + 2
        return bool((self.why(np.linspace(a, b, n)) & kind).any())

    def rise(self, a, b):
        """直着从 a 飞到 b，沿途地面最高处比 a 高多少米。"""
        if self.ground is None:
            return 0.
        line = np.linspace(a, b, int(math.dist(a, b) * self.scale / STEP_M) + 2)
        high = self.ground.data.surface.sample(*self.ground.data.world(line[:, 0], line[:, 1]))
        return float(max(0., np.nanmax(high) - high[0])) if np.isfinite(high[0]) else 0.

    def reason(self, points, bits):
        """这一段为什么飞不了：(种类, 给用户看的话)，最主要的原因在前。"""
        found = []
        for kind in sorted((k for k in KINDS if k), key=lambda k: -int((bits & k > 0).sum())):
            at = points[bits & kind > 0]
            if not len(at):
                continue
            x, y = at[len(at) // 2]
            if kind == BOSS:
                boss = min(self.bosses, key=lambda b: math.dist((b.x, b.y), (x, y)) * self.scale - b.radius_m)
                found.append((kind, f"首领「{boss.name}」的领地"))
            elif kind == ZONE:
                gap = lambda row: -cv2.pointPolygonTest(row[1].contour, (float(x), float(y)), True) - row[1].radius
                found.append((kind, f"禁飞区「{min(self.zones, key=gap)[0]}」"))
            elif kind == HILL:
                found.append((kind, f"比飞行限高（{self.ground.data.limit_y:.0f} 米）还高的山"))
            else:
                found.append((kind, "地图红线外面" if kind == EDGE else "地图上标着建筑或陡崖的地方"))
        if not found:
            return KINDS[0], "四周都被挡住、没有传送点能飞到的地方"
        return KINDS[found[0][0]], "和".join(text for _, text in found[:2])

    @cached_property
    def net(self):
        return _Net(self)


def build_map(region, scale, edges=None, stations=(), bosses=(), zones=(), buildings=None, ground=None, targets=(), marked=None):
    """edges：红线多边形；zones：[(名字, no_go.Zone)]；buildings：每边 FINE 格的障碍图；ground：exact_ground.ExactGround；
    marked：躲不躲地图上标的建筑，不给就看有没有真实地形。"""
    from src.kibo.boundary import MARGIN_M
    cell = MAP_PX / FINE
    spare, less = SPARE * cell * scale, (SPARE - STATION_SPARE) * cell * scale
    blocked, landing = np.zeros((FINE, FINE), np.uint8), np.zeros((FINE, FINE), np.uint8)
    for x, y in {p for s in stations for p in ((s.x, s.y), s.spot)}:
        cv2.circle(landing, (round(x / cell - .5), round(y / cell - .5)), round(STATION_M / (cell * scale)), 1, -1)
    spare = spare - less * landing.astype(np.float32)          # 每一格往外多算几米

    def paint(polygon):
        mask = np.zeros((FINE, FINE), np.uint8)
        cv2.fillPoly(mask, [np.round(np.asarray(polygon, float) / cell - .5).astype(np.int32)], 1)
        return mask

    def within(mask, metres):
        return cv2.distanceTransform(1 - mask, cv2.DIST_L2, cv2.DIST_MASK_PRECISE) * cell * scale <= metres
    if edges is not None:
        inside = np.zeros((FINE, FINE), bool)
        for polygon in edges:
            inside |= ~within(1 - paint(polygon), MARGIN_M + spare)
        blocked[~inside] |= EDGE
    areas = {}
    for _, zone in zones:                              # 余量一样的合在一起算，省时间
        margin = max(WALL_M, zone.radius * scale)
        areas[margin] = areas.get(margin, 0) | paint(zone.vertices)
    for margin, mask in areas.items():
        blocked[within(mask, margin + spare)] |= ZONE
    for boss in bosses:
        mask = np.zeros((FINE, FINE), np.uint8)
        centre = round(boss.x / cell - .5), round(boss.y / cell - .5)
        for kind, cells in ((1, SPARE), (2, STATION_SPARE)):
            cv2.circle(mask, centre, math.ceil((boss.radius_m + BOSS_SPARE_M) / (cell * scale) + cells), kind, -1)
        blocked[mask > landing] |= BOSS             # 落脚处周围只算里面那一圈
    if buildings is not None:
        blocked[cv2.dilate(np.asarray(buildings, np.uint8), np.ones((3, 3), np.uint8)) > 0] |= BUILDING
    need = None
    if ground is not None:
        at = (np.arange(FINE // 2) + .5) * 2 * cell
        wx, wz = ground.data.world(*np.meshgrid(at, at))
        need = ground.need_near(wx.ravel(), wz.ravel()).reshape(wx.shape).astype(np.float32)
        if ground.data.limit_y is not None:
            hill = (need > ground.data.limit_y + HILL_OVER_M).astype(np.uint8)
            blocked[within(np.kron(hill, np.ones((2, 2), np.uint8)), HILL_SIDE_M)] |= HILL
    return FlightMap(region, scale, blocked, need, stations, bosses, zones, ground, targets, ground is None if marked is None else marked)


def open_map(region, clearance=LineRoute.clearance, territory=TERRITORY, marked=None):
    """打开一张真实地图。clearance：贴着地面飞时离地多少米，用户自己选的。第一次要三五秒，之后用缓存。没有本机数据包也能用，只是不知道山有多高。
    marked=True：地图上标的建筑和陡崖也躲开。用「路线文件」飞时才需要：那条路会自己绕开它们，不躲的话飞的和预览的不一样。"""
    from src.kibo.no_go import CONFIG
    return _open(region, float(clearance), str(territory), marked, _changed(territory), _changed(CONFIG))


def _changed(path):
    """文件最后一次改动的时间：领地、禁飞区改过以后，缓存的地图就不能用了。"""
    try:
        return Path(path).stat().st_mtime_ns
    except OSError:
        return None


@lru_cache(maxsize=2)                                  # 一份两百多兆：两张图各留最近用的那一份。高度、领地改过的旧的不留
def _open(region, clearance, territory, marked, *stamps):
    from apmap.bsm.regions import load_game_boundary
    from src.kibo import boss_territory, snap, susu
    from src.kibo.exact_ground import ground_for
    from src.kibo.no_go import Zone, definitions
    from src.kibo.obstacles import regional
    from src.kibo.sweep_store import region_index
    from src.kibo.teleport import BORDER_RADIUS, METERS_PER_PIXEL
    scale, data, ground = METERS_PER_PIXEL[region], susu.load(), ground_for(region, clearance)
    gates = [p for p in data.points if p.region == region and p.category == "transfer"]
    borders = [(p.x, p.y) for p in gates if p.sub == "sceneBorderTransfer"]
    landings = [] if ground is None else [ground.data.pixel(p.x, p.z) for p in ground.data.places]
    stations = []
    for p in gates:
        if p.sub not in ("transfer", "subTransfer") or any(math.dist((p.x, p.y), b) <= BORDER_RADIUS for b in borders):
            continue                                   # 边界上的传送点会把人送进另一张图
        near = min(landings, key=lambda q: math.dist(q, (p.x, p.y)), default=None)
        stations.append(Station(p.x, p.y, p.name, near if near and math.dist(near, (p.x, p.y)) * scale <= 25 else None))
    index, learned = region_index(data, region).points, boss_territory.load(territory)
    bosses = [Boss(p.x, p.y, boss_territory.radius(learned, region, (p.x, p.y)), p.name) for p in index if p.category == "地区首领"]
    # 画的线照旧绕开以前手画的圈（no_go 的 by_land）：它当录制的路线回放，开飞前选传送点、切块查的还是老的那一套
    zones = [(re.sub(r"（.*?）", "", s["name"]).replace("实跑", "常撞上的"), Zone(s, scale)) for s in definitions(region)]
    grid = regional(region, scale)
    return build_map(region, scale, load_game_boundary().get(region), stations, bosses, zones, None if grid is None else grid.mask,
                     ground, snap.places(region), marked)


def shifted(m, dx, dy):
    """m × m 的格子图里，每一格和它往右 dx、往下 dy 的那一格：两组下标，出界的去掉。"""
    def span(d):
        return slice(max(0, -d), m - max(0, d)), slice(max(0, d), m - max(0, -d))
    (i, u), (j, v) = span(dx), span(dy)
    return (j, i), (v, u)


class _Net:
    """找路用的粗格子，每格 8×8 个小格，往八个方向能不能走都沿途查过。格子用一个整数编号：行 × m + 列。"""

    def __init__(self, world):
        self.world, self.m = world, FINE // COARSE
        m, ok = self.m, ~world.shut
        self.size = MAP_PX / m                          # 一格多少像素
        self.metre = self.size * world.scale
        at = np.arange(m) * COARSE + COARSE // 2
        centre = ok[np.ix_(at, at)]
        need = np.zeros((m, m), np.float32) if world.need is None else world.need[COARSE // 4::COARSE // 2, COARSE // 4::COARSE // 2]
        self.need = np.where(np.isfinite(need), need, np.nanmedian(need) if np.isfinite(need).any() else 0.).astype(float)
        far = cv2.distanceTransform(ok.astype(np.uint8), cv2.DIST_L2, 3)[np.ix_(at, at)] * world.cell * world.scale
        soft = np.where(far < CLOSE_M, CLOSE_COST, 1.)
        self.soft, links, lows = soft.ravel().tolist(), [], []
        for dx, dy in ((1, 0), (0, 1), (1, 1), (-1, 1)):
            free = centre.copy()
            for k in range(1, COARSE + 1):
                free &= ok[np.ix_((at + dy * k).clip(0, FINE - 1), (at + dx * k).clip(0, FINE - 1))]
            price = np.full((m, m), np.inf)
            here, there = shifted(m, dx, dy)
            cost = math.hypot(dx, dy) * self.metre * (soft[here] + soft[there]) / 2 + RISE_COST * np.abs(self.need[here] - self.need[there])
            price[here] = np.where(free[here], cost, np.inf)
            back = np.full((m, m), np.inf)
            back[there] = price[here]
            step = dy * m + dx
            links += [(step, price.ravel().tolist()), (-step, back.ravel().tolist())]
            # 朝这个方向飞过每一格时最低能飞多高：会往两边低处偏一点
            far, low = math.hypot(dx, dy) * self.metre, self.need.copy()
            for k in range(1, int(SIDE_M[-1] / far) + 1):
                for a, b in (shifted(m, dy * k, -dx * k), shifted(m, -dy * k, dx * k)):
                    low[a] = np.minimum(low[a], self.need[b] + SIDE_COST * far * k)
            lows.append(low.ravel())
        self.lows, self.floor = [low.tolist() for low in lows], np.min(lows, axis=0).tolist()
        self.links = [[(c + step, price[c]) for step, price in links if price[c] != math.inf] for c in range(m * m)]
        self.x = (np.tile(np.arange(m), m) + .5) * self.size
        self.y = (np.repeat(np.arange(m), m) + .5) * self.size
        self._arrivals()

    def _arrivals(self):
        """从所有能用的传送点一起往外铺：每一格最近从哪个传送点飞过来、要多远。"""
        world, sources, self.gate = self.world, {}, {}
        for station in world.stations:
            gaps = np.hypot(self.x - station.spot[0], self.y - station.spot[1]) * world.scale
            for cell in np.nonzero(gaps <= FIRST_M)[0].tolist():
                if (gaps[cell] < sources.get(cell, math.inf) and world.clear((station.x, station.y), self.centre(cell), True)
                        and world.clear(station.spot, self.centre(cell), True)):
                    sources[cell], self.gate[cell] = float(gaps[cell]), station
        cost, self.back = self.reach(sources)
        self.inn = np.full(self.m * self.m, np.inf)
        self.inn[list(cost)] = list(cost.values())
        served = np.isfinite(self.inn).reshape(self.m, self.m).astype(np.uint8)
        self.served = cv2.dilate(served, np.ones((3, 3), np.uint8)) > 0
        self.closest = None
        if served.any():
            _, labels = cv2.distanceTransformWithLabels(1 - served, cv2.DIST_L2, 5, labelType=cv2.DIST_LABEL_PIXEL)
            index = np.zeros(labels.max() + 1, np.int64)
            index[labels[served > 0]] = np.nonzero(served.ravel())[0]
            self.closest = index[labels].ravel()

    def cell(self, points):
        at = np.clip(np.asarray(points, float).reshape(-1, 2) // self.size, 0, self.m - 1).astype(np.int64)
        return at[:, 1] * self.m + at[:, 0]

    def centre(self, cell):
        return float(self.x[cell]), float(self.y[cell])

    def around(self, p):
        """p 旁边能直着飞过去的格子：[(格, 多少米)]，近的在前，最多四个。"""
        i, j = int(p[0] // self.size), int(p[1] // self.size)
        cells = [b * self.m + a for b in range(j - 2, j + 3) for a in range(i - 2, i + 3) if 0 <= a < self.m and 0 <= b < self.m]
        found = []
        for gap, cell in sorted((math.dist(p, self.centre(c)), c) for c in cells):
            if self.world.clear(p, self.centre(cell)):
                found.append((cell, gap * self.world.scale))
                if len(found) == 4:
                    break
        return found

    def nearest(self, points):
        """离每个点最近的、能飞到的格子中心，和有多远（米）。"""
        at = self.closest[self.cell(points)]
        spots = np.column_stack([self.x[at], self.y[at]])
        return spots, np.hypot(*(spots - points).T) * self.world.scale

    def reach(self, sources, goal=None, near=None, limit=math.inf):
        """从 sources {格: 起步代价} 往外找最省的走法，返回 (代价, 来路)。给了 goal 就朝它找，找到为止。near：每格的倍数。"""
        links, m, hypot, inf = self.links, self.m, math.hypot, math.inf
        i, j, metre = (0, 0, 0.) if goal is None else (goal % m, goal // m, self.metre)      # 没有目标时不往哪边偏
        cost, back = dict(sources), dict.fromkeys(sources)
        heap = sorted((v + hypot(c % m - i, c // m - j) * metre, v, c) for c, v in sources.items())
        while heap:
            total, v, c = heappop(heap)
            if c == goal or total > limit:
                break
            if v > cost[c]:
                continue
            for n, more in links[c]:
                w = v + (more if near is None else more * near[n])
                if w < cost.get(n, inf):
                    cost[n], back[n] = w, c
                    heappush(heap, (w + hypot(n % m - i, n // m - j) * metre, w, n))
        return cost, back

    @staticmethod
    def trace(back, cell):
        out = []
        while cell is not None:
            out.append(cell)
            cell = back[cell]
        return out[::-1]

    def cost(self, a, b, near=None):
        """直着飞 a 到 b 的代价，和找路时同一个算法。"""
        n = int(math.dist(a, b) / self.size) + 1
        cells = self.cell(np.linspace(a, b, n + 1))
        times = sum(self.soft[c] * (1. if near is None else near[c]) for c in cells) / len(cells)
        return math.dist(a, b) * self.world.scale * times + RISE_COST * float(np.abs(np.diff(self.need.ravel()[cells])).sum())

    def taut(self, points, near=None):
        """把一格一格的走法拉直：能直着飞、又不会更贵的地方不拐弯。"""
        along = [0.]
        for a, b in zip(points, points[1:]):
            along.append(along[-1] + self.cost(a, b, near))
        out, i = [points[0]], 0
        while i < len(points) - 1:
            j = min(len(points) - 1, i + 60)
            while j > i + 1 and not (self.world.clear(points[i], points[j])
                                     and self.cost(points[i], points[j], near) <= 1.03 * (along[j] - along[i]) + 1.):
                j -= 1
            out.append(points[j])
            i = j
        return out

    def path(self, a, b, near=None, limit=math.inf):
        """a 到 b 能飞的折线，含两头；找不到返回 None。"""
        starts, ends = dict(self.around(a)), self.around(b)
        if not starts or not ends:
            return [a, b] if self.world.clear(a, b) else None
        goal = ends[0][0]
        cost, back = self.reach(starts, goal, near, limit)
        if goal not in cost:
            return None
        return self.taut([tuple(a), *map(self.centre, self.trace(back, goal)), tuple(b)], near)

    def arrive(self, p):
        """怎么从传送点飞到 p：(传送点, 中间的航点, 从落脚处算起多少米)。没有传送点能到返回 None。"""
        station, scale = self.world.station(*p), self.world.scale
        if station is not None:
            return station, [], math.dist(station.spot, p) * scale
        ends = [(self.inn[c] + gap, c) for c, gap in self.around(p) if math.isfinite(self.inn[c])]
        if not ends:
            return None
        cells = self.trace(self.back, min(ends)[1])
        station, line = self.gate[cells[0]], self.taut([*map(self.centre, cells), tuple(p)])
        return station, line[:-1], (math.dist(station.spot, line[0]) + _length(line)) * scale


# ---- 折线 ----


def _length(points):
    return sum(math.dist(a, b) for a, b in zip(points, points[1:]))


def _spread(points, step):
    """沿折线每 step 取一点，含两头；step 会略微调小，好让最后一点正好落在末尾。返回 (点, 实际隔多远)。"""
    p = np.asarray(points, float)
    along = np.r_[0., np.cumsum(np.hypot(*np.diff(p, axis=0).T))]
    s = np.linspace(0., along[-1], max(2, math.ceil(along[-1] / step) + 1))
    return np.column_stack([np.interp(s, along, p[:, k]) for k in (0, 1)]), max(1e-9, float(s[1]))


def _gap(points, line):
    """每个点离折线 line 最近多远。"""
    p, line = np.asarray(points, float), np.asarray(line, float)
    out = np.full(len(p), np.inf)
    for a, b in zip(line, line[1:]):
        d = b - a
        t = np.clip((p - a) @ d / max(1e-12, d @ d), 0., 1.)
        out = np.minimum(out, np.hypot(*(p - a - t[:, None] * d).T))
    return out


def _smooth(points, step, width):
    """手抖抹平：按高斯窗取平均。两头按中心对称补齐，所以首尾不动。"""
    reach = min(math.ceil(3 * width / step), len(points) - 1)
    k = np.exp(-.5 * (np.arange(-reach, reach + 1) * step / width) ** 2)
    padded = np.concatenate([2 * points[0] - points[reach:0:-1], points, 2 * points[-1] - points[-2:-reach - 2:-1]])
    return np.column_stack([np.convolve(padded[:, a], k / k.sum(), "valid") for a in (0, 1)])


def _thin(world, points):
    """抽稀：留下的点连起来离原来不超过 THIN_M，而且每一段都能直着飞；再把太长的段补上中间点。"""
    p, keep, todo = np.asarray(points, float), {0, len(points) - 1}, [(0, len(points) - 1)]
    while todo:
        i, j = todo.pop()
        if j - i < 2:
            continue
        away = _gap(p[i + 1:j], p[[i, j]])
        k = i + 1 + int(away.argmax())
        if away.max() * world.scale > THIN_M or not world.clear(p[i], p[j]):
            k = k if away.max() * world.scale > .5 else (i + j) // 2
            keep.add(k)
            todo += [(i, k), (k, j)]
    return _space(p[sorted(keep)], world.scale)


def _space(points, scale):
    """隔得太远的航点之间补上中间点。"""
    out = [tuple(map(float, points[0]))]
    for a, b in zip(points, points[1:]):
        n = max(1, math.ceil(math.dist(a, b) * scale / GAP_M))
        out += [tuple(float(u + (v - u) * k / n) for u, v in zip(a, b)) for k in range(1, n)] + [tuple(map(float, b))]
    return out


# ---- 飞起来是什么样 ----


class _Spots:
    """要看的登记点。同一个位置、一样高的几种奇波合成一处。targets 是带 x、y（和 id、z）的对象，或 (x, y)。"""

    def __init__(self, world, targets, rule):
        self.rule, self.far, places = rule, rule.reach - SCAN_SLACK_M, {}
        for k, t in enumerate(targets):
            (x, y), z = (t.x, t.y) if hasattr(t, "x") else t[:2], getattr(t, "z", None)
            places.setdefault((round(float(x), 1), round(float(y), 1), math.nan if z is None else round(float(z))), []).append(getattr(t, "id", k))
        self.ids = list(places.values())
        self.order = {key: k for k, key in enumerate(getattr(t, "id", k) for k, t in enumerate(targets))}
        self.px, own = np.hsplit(np.array(list(places), float).reshape(-1, 3), [2])
        self.xy = self.px * world.scale
        self.walled = np.array([caves.room(world.region, x, y, z if math.isfinite(z) else None) > 0 for (x, y), (z,) in zip(self.px.tolist(), own.tolist())], bool)
        self.base, self.under = None, np.zeros(len(self.px), bool)
        if world.ground is not None:
            # 有的站在石柱顶上、洞里：资料里写着脚下多高的照它，没写的才当站在地表
            surface = world.ground.data.surface.sample(*world.ground.data.world(self.px[:, 0], self.px[:, 1]))
            self.base, self.under = np.where(np.isfinite(own[:, 0]), own[:, 0], surface), own[:, 0] < surface - CAVE_M

    def reach(self, z, which):
        """人在高度 z 时，水平多近才扫得到第 which 处；怎么也扫不到的是负数，隔着空气墙、洞顶的也是。不知道高度（z 为 None）就按平面算。"""
        rule, blind = self.rule, np.where(self.walled[which], -1., SCAN_BLIND * self.rule.reach)
        if z is None:
            return blind
        tall = np.abs(z - self.base[which]) + SCAN_HIGH_M
        flat = np.minimum(rule.flat - SCAN_SLACK_M, np.sqrt(np.maximum(0., (rule.ball - SCAN_SLACK_M) ** 2 - tall ** 2)))
        return np.where(np.isfinite(tall) & ~self.walled[which], np.where(tall <= rule.tall - SCAN_SLACK_M, flat - SCAN_SIDE_M, -1.), blind)

    def names(self, flags):
        return tuple(sorted((key for ids, on in zip(self.ids, flags) if on for key in ids), key=self.order.__getitem__))


def _cruise(metres, speed):
    """从刚骑上开始平飞这么远要几秒。"""
    seconds = 0.
    for share, during in GEARS:
        part = min(metres, share * speed * during)
        seconds, metres = seconds + part / (share * speed), metres - part
    return seconds + metres / speed


def _fly(world, points, options, spots):
    """照「能飞出来的最低航迹」估一遍：(多少米, 飞多少秒, 每处登记点看没看到)。"""
    line, step = _spread(np.asarray(points, float) * world.scale, STEP_M)
    s, z = np.arange(len(line)) * step, None
    if world.ground is not None:
        way = np.gradient(line, axis=0)
        way /= np.maximum(1e-9, np.hypot(*way.T))[:, None]
        rows = []
        for off in SIDE_M:
            px = (line + off * np.column_stack([-way[:, 1], way[:, 0]])) / world.scale
            rows.append(world.ground.need_near(*world.ground.data.world(px[:, 0], px[:, 1])) + SIDE_COST * abs(off))
        need = np.fmin.reduce(rows)
        need = np.where(np.isfinite(need), need, np.nanmedian(need) if np.isfinite(need).any() else 0.)
        if world.ground.data.limit_y is not None:
            need = np.minimum(need, world.ground.data.limit_y - 1.5 - LIFT_M)
        z = np.maximum.accumulate((need - CLIMB * s)[::-1])[::-1] + CLIMB * s      # 来得及升到前面每一处
        z = np.maximum.accumulate(z + SINK * s) - SINK * s + LIFT_M                # 下来也要时间
    seconds = _cruise(float(s[-1]), options.speed)
    seconds = seconds * UNKNOWN_SLOWER if z is None else seconds + RISE_S * float(np.abs(np.diff(z)).sum())
    seen = np.zeros(len(spots.ids), bool)
    some = np.nonzero(((spots.xy >= line.min(0) - spots.far) & (spots.xy <= line.max(0) + spots.far)).all(1))[0]
    if len(some):
        gap = np.hypot(line[:, None, 0] - spots.xy[some, 0], line[:, None, 1] - spots.xy[some, 1])
        near = gap <= spots.reach(None if z is None else z[:, None], some)
        stay = min(len(line), max(1, round(SCAN_STAY_M / step)))
        held = np.cumsum(np.vstack([np.zeros((1, len(some)), int), near]), axis=0)
        seen[some] = (held[stay:] - held[:-stay] == stay).any(0)
    return float(s[-1]), seconds, seen


def _blocks(world, stroke, options, spots, last=None):
    """一笔变成一块或几块：从能到的传送点进场，太长的在传送点附近切开。没有传送点能到返回空。last：上一笔停在哪里。"""
    from src.kibo.route import block_cuts
    found = world.net.arrive(stroke[0])
    if found is None:
        return []
    station, way = found[:2]
    way = [*way, stroke[0]]
    # 从落脚处补起：上一笔就停在旁边时，不这样跑图时不会传送；「回放我的录制」也不收不到三个点的一笔
    if len(way) + len(stroke) < 4 or last is not None and math.dist(last, way[0]) * world.scale < CHAIN_M:
        way = [tuple(u + (v - u) * k / 3 for u, v in zip(station.spot, way[0])) for k in (1, 2)] + way
    points = [*_space(way, world.scale), *stroke[1:]]
    # 就从落脚处开画、同一格停两次，都会有两个点叠在一起：跑图时当成坏路线。并掉以后不够三个点，中间再补一个
    points = [p for k, p in enumerate(points) if not k or math.dist(p, points[k - 1]) > 1e-6]
    if len(points) == 2:
        points.insert(1, tuple((u + v) / 2 for u, v in zip(*points)))
    begins = [0]
    if options.block_m > 0:                            # 和跑图时「按传送点分块跑」用同一个函数，切出来的就是它会切的样子
        line = SimpleNamespace(region=world.region, waypoints=[SimpleNamespace(x=x, y=y) for x, y in points])
        begins += [i for _, i in block_cuts(line, None, world.scale, max_m=options.block_m, rise=world.rise,
                                            station=lambda w: world.station(w.x, w.y))]
    out = []
    for i, j in zip(begins, [*begins[1:], len(points)]):
        start = world.station(*points[i]) if i else station
        out.append((start, tuple(points[i:j]), *_fly(world, [start.spot, *points[i:j]], options, spots)))
    return out


def _finish(world, strokes, options, job, spots, changes=(), troubles=()):
    """把每一笔变成块，合成结果。"""
    blocks, troubles, seen = [], list(troubles), np.zeros(len(spots.ids), bool)
    for stroke in strokes:
        job.check()
        rows = _blocks(world, stroke, options, spots, blocks[-1].points[-1] if blocks else None)
        if not rows:
            troubles.append(Trouble("station", "没有传送点能飞到这一段", FIXES["pocket"], tuple(stroke)))
        for k, (station, points, metres, seconds, flags) in enumerate(rows):
            blocks.append(Block(station, points, not k, metres, seconds + options.transfer_s, spots.names(flags)))
            seen |= flags
    plain = all(world.clear(a, b, True) for block in blocks for a, b in zip(block.points, block.points[1:]))
    return LineRoute(world.region, world.scale, tuple(blocks), tuple(changes), tuple(troubles), spots.names(seen),
                     exact=world.ground is not None, clearance=world.clearance, any_mode=plain)


# ---- 画的线 ----


FIXES = {"edge": "把线画到地图红线里面", "zone": "把线画到禁飞区外面", "boss": "离首领远一些画，一般要 65 米以上", "hill": "从山的旁边画过去",
         "building": "离建筑和陡崖远一些画", "pocket": "从有传送点的一侧画过来，中间别隔着禁飞区"}


def from_line(world, points, options=Options(), stopped=None, progress=None):
    """把画的线变成能飞的路线。world 用 open_map(区域) 打开；points 是画的点（底图像素）。
    能飞的部分照画的飞，飞不了的部分绕开或者改成传送，每处改动写在 changes 里；实在不行的写在 troubles 里。"""
    job = _Job(stopped, progress)
    job.tell(.05, "整理画的线")
    raw = []
    for x, y in points:
        if math.isfinite(x) and math.isfinite(y) and not (raw and math.dist(raw[-1], (x, y)) * world.scale < .2):
            raw.append((float(x), float(y)))
    if _length(raw) * world.scale < LINE_MIN_M:
        job.tell(1., "画的线太短")
        return LineRoute(world.region, world.scale, exact=world.ground is not None, clearance=world.clearance, troubles=(
            Trouble("short", f"画的线太短，不到 {LINE_MIN_M:.0f} 米", "按住左键多拖一段再松开", tuple(raw)),))
    drawn, step = _spread(raw, world.cell)
    line = _smooth(drawn, step, SMOOTH_M / world.scale)
    changes = []
    shake = float(np.hypot(*(line - drawn).T).max()) * world.scale
    job.tell(.2, "检查哪里飞不了")
    strokes, found, troubles = _follow(world, _spread(line, world.cell), options, job)
    if shake >= SHAKE_M:
        changes.append(Change("smooth", f"把手抖的小弯抹平了，最多差 {shake:.0f} 米", tuple(raw), tuple(map(tuple, _thin(world, line))), shake))
    changes += found
    job.tell(.7, "补上传送点，估算时间")
    strokes = [_thin(world, s) for s in strokes]
    if not strokes and not troubles:
        troubles = [Trouble("short", f"整理完以后，能飞的部分不到 {LINE_MIN_M:.0f} 米", "画长一点，或者换个能飞的地方画", tuple(raw))]
    way_in = world.net.arrive(strokes[0][0]) if strokes else None
    if way_in and way_in[1]:
        station, way, far = way_in
        changes.append(Change("approach", f"起点附近没有传送点，先传送到「{station.name}」，再飞 {far:.0f} 米过来", (),
                              (station.spot, *way, strokes[0][0])))
    result = _finish(world, strokes, options, job, _Spots(world, world.targets, options.rule or rule_now()), changes, troubles)
    job.tell(1., "算好了")
    return result


def followed(route, drawn):
    """画的线有几成真照着飞到了，0 到 1。不能拿飞多远去比：里面有从传送点飞过来的一段，会把被砍掉的盖住。"""
    dense, _ = _spread(drawn, FOLLOW_M / 4 / route.scale)
    gap = np.min([_gap(dense, [block.station.spot, *block.points]) for block in route.blocks], axis=0)
    return float((gap * route.scale <= FOLLOW_M).mean())


def _runs(flags):
    """连着相同的一段段：[(值, 起, 止)]，止不含。"""
    edges = np.r_[0, np.nonzero(np.diff(flags.astype(np.int8)))[0] + 1, len(flags)]
    return [(bool(flags[i]), int(i), int(j)) for i, j in zip(edges, edges[1:])]


def _follow(world, dense, options, job):
    """沿画线走一遍，返回 (每一笔的点, 改动, 不能飞的地方)。dense 是每格一点的线，相邻两点之间不会漏掉障碍。"""
    net, line, step = world.net, dense[0], dense[1] * world.scale
    n, points = len(line), list(map(tuple, line.tolist()))
    if net.closest is None:
        return [], [], [Trouble("station", "这张图上没有能用的传送点", "换一张有传送点的地图", (points[0], points[-1]))]
    bits = world.why(line)
    good = (bits == 0) & net.served.ravel()[net.cell(line)]
    frees = [(i, j) for ok, i, j in _runs(good) if ok and ((j - i) * step >= FREE_MIN_M or j - i == n)]
    near = (1. + np.minimum(60., _off_line(net, line)) / 60.).tolist()          # 绕路时尽量挨着画线
    back, toll = round(BACK_M / step), options.transfer_s * options.speed
    strokes, changes, here, cursor = [], [], [], 0

    def aside(i, j, last):
        """这一段前面（后面）没有能飞的地方可以接：挪到旁边最近能飞的地方，沿着线飞。离得太远、不值得挪就返回 None。"""
        spots, gap = net.nearest(line[i:j])
        close = np.nonzero((gap <= BESIDE_M) & ((j - i) * step > 3 * gap))[0]
        return tuple(map(float, spots[close[-1 if last else 0]])) if len(close) else None

    for k in range(len(frees) + 1):
        i, j = frees[k - 1][1] if k else 0, frees[k][0] if k < len(frees) else n       # 两截能飞的中间，飞不了的这一段
        if i == j:
            continue
        job.check()
        kind, text = world.reason(line[i:j], bits[i:j])
        text = f"画线 {i * step:.0f}–{j * step:.0f} 米处是{text}"
        a = max(cursor, i - min(back, (i - frees[k - 1][0]) // 2)) if k else 0          # 提前一点离开画线，晚一点回来
        b = j + min(back, (frees[k][1] - j) // 2) if k < len(frees) else n
        start, stop = points[a] if k else aside(i, j, False), points[b] if b < n else aside(i, j, True)
        way = net.path(start, stop, near) if start and stop else None
        away = np.zeros(1) if way is None else _gap(_spread(way, world.cell)[0], line[max(0, i - back):j + back]) * world.scale
        waste = float((away > BESIDE_M).sum()) * step                                   # 离画线远到看不见线上的东西，算白飞
        found = net.arrive(points[j]) if k and j < n else None
        if way is not None and waste <= toll + (found[2] if found else 0.):
            here += [*points[cursor:a], *way]
            cursor, off = min(n, b + 1), float(away.max())
            how = "挪回红线里面" if bits[i:j].max() == EDGE else "绕开"
            changes.append(Change(kind, f"{text}，{how}，最远偏 {off:.0f} 米", tuple(points[a:b + 1]), tuple(way), off))
            continue
        strokes.append(here + points[cursor:i])
        here, cursor = [], j
        if found:
            changes.append(Change("jump", f"{text}，绕过去太远，改成传送到「{found[0].name}」再接着飞", tuple(points[i:j]),
                                  (found[0].spot, *found[1], points[j])))
        elif not frees:
            return [], [], [Trouble(kind, f"{text}，飞不进去", FIXES[kind], tuple(points))]
        else:
            changes.append(Change(kind, f"{text}，{'从能飞的地方开始' if j < n else '飞到能飞的地方为止'}", tuple(points[i:j]), ()))
    strokes.append(here + points[cursor:])
    return [s for s in strokes if _length(s) * world.scale >= LINE_MIN_M], changes, []


def _off_line(net, line):
    """每个粗格离画线多少米。"""
    mask = np.ones(net.m * net.m, np.uint8)
    mask[net.cell(line)] = 0
    return cv2.distanceTransform(mask.reshape(net.m, net.m), cv2.DIST_L2, 5).ravel() * net.metre


# ---- 一批登记点 ----


def over_targets(world, targets, options=Options(), stopped=None, progress=None):
    """排出把这些登记点都扫一遍、总用时短的走法，能传送就传送。targets 是带 x、y（和 id）的对象，或 (x, y)。
    扫不到的列在 missed 里，写明原因。"""
    job, targets = _Job(stopped, progress), list(targets)
    spots = _Spots(world, targets, options.rule or rule_now())
    if not targets:
        job.tell(1., "没有要看的登记点")
        return LineRoute(world.region, world.scale, exact=world.ground is not None, clearance=world.clearance,
                         troubles=(Trouble("empty", "没有要看的登记点", "先选几个群落或登记点"),))
    job.tell(.02, "看哪些地方能扫到登记点")
    tour = _Tour(world, spots, options, job)
    result = _finish(world, tour.strokes(tour.solve()), options, job, spots)
    seen = set(result.seen)
    missed = tuple((key, tour.excuse(k)) for k, ids in enumerate(spots.ids) for key in ids if key not in seen)
    if not result.blocks:
        result = replace(result, troubles=(Trouble("blocked", "这些登记点一个都扫不到", "换几个登记点"),))
    job.tell(1., "排好了")
    return replace(result, missed=missed)


class _Tour:
    """一串停靠的格子，相邻两格之间取「直接飞」和「传送过去再飞」里省的那个。代价都折成米：传送一次 = 秒数 × 速度。
    先凑出一条能看全的，再反复试着小改（掉头、换位置、挪一格、去掉、拆一片重排），变好就留；开始时偶尔也留变差的，免得卡住。
    前一半只沿格子推高度，算得快；后一半照真要飞的航点用 _fly 细算，把差一点没看到的补回来。"""
    ROUGH, CAREFUL, SEED = (3000, 150), (800, 100), 1     # 试多少次：固定的，加上每处登记点的
    HOT_M, COLD_M = 60., 3.
    MISS_M = 1500.                       # 漏一处登记点抵得上多飞这么远：几乎一定要看到
    STOP_M = 8.                          # 多停一格也算一点代价，不然没用的停靠点越攒越多
    SLACK_M = 80.                        # 粗略代价和细算的差别
    LEVEL_M, LEVELS = 12., 12            # 人比这一格最低能飞的高度高出多少，每 12 米记一份能看到什么
    NO_WAY = math.inf, [], [], [], 0., True

    def __init__(self, world, spots, options, job):
        self.world, self.net, self.spots, self.options, self.job = world, world.net, spots, options, job
        self.rng, self.legs, self.entries, self.bends = random.Random(self.SEED), {}, {}, {}
        self.toll = options.transfer_s * options.speed
        self.again = 0. if options.block_m <= 0 else (self.toll + 60.) / options.block_m     # 连着飞太远会被切块，也要花传送的时间
        self.until = time.monotonic() + options.limit_s
        self.inn, self.runs, self.flown = self.net.inn.tolist(), {}, {}
        self._look()

    def _look(self):
        """在每个格子、每档高度能扫到哪些登记点，记成一个整数的各个二进制位。"""
        net, spots, scale = self.net, self.spots, self.world.scale
        cells, pairs, self.sight = np.nonzero(np.isfinite(net.inn))[0], [], []
        for k, (u, v) in enumerate(spots.xy):
            # 路线按格子中心算，会差几米：放宽四分之一格，和细算 _fly 比两边出错一样多
            gap = np.hypot(net.x[cells] * scale - u, net.y[cells] * scale - v) - net.metre / 4
            at = np.nonzero(gap <= spots.far)[0]
            pairs.append((np.full(len(at), k), at, gap[at]))
        spot, cell, gap = map(np.concatenate, zip(*pairs))
        for level in range(self.LEVELS if self.world.need is not None else 1):
            z = None if self.world.need is None else np.array(net.floor)[cells[cell]] + LIFT_M + (level + .5) * self.LEVEL_M
            near = np.zeros((len(spots.xy), len(cells)), bool)
            near[spot, cell] = gap <= spots.reach(z, spot)
            table = [0] * (net.m * net.m)
            for c, row in zip(cells.tolist(), np.packbits(near.T, axis=1, bitorder="little")):
                table[c] = int.from_bytes(row.tobytes(), "little")
            self.sight.append(table)
            if not level:
                some = near
        even = (cells % net.m % 2 == 0) & (cells // net.m % 2 == 0)    # 先只停在隔一格的格子上：绕障碍的走法要现找，要找的少很多
        self.viewers = [(cells[row & even] if (row & even).any() else cells[row]).tolist() for row in some]
        self.want = sum(1 << k for k, found in enumerate(self.viewers) if found)

    def excuse(self, k):
        if self.net.closest is None:
            return "这张图上没有能用的传送点"
        p = self.spots.px[k:k + 1]
        bits = self.world.why(p)
        if bits[0] or not self.net.served.ravel()[self.net.cell(p)][0]:
            return f"它在{self.world.reason(p, bits)[1]}，从外面也扫不到"
        return "它在山洞里或者岩石底下，从上面飞过看不到" if self.spots.under[k] else "周围的山太高或太挤，飞过那里时离它太远"

    # ---- 一条走法要多久、能看到什么 ----

    def track(self, line):
        """沿折线经过的格子：(路程折算的代价, 格子, 每一格离上一格多少米, 每一格最低能飞多高, 贴边飞另加的代价, 是不是真找过)。"""
        net, m = self.net, self.net.m
        ends = [(int(x // net.size), int(y // net.size)) for x, y in line]
        i, j = ends[0]
        p, rise, dear, cells, steps, lows = j * m + i, 0., 0., [], [], []
        for (i, j), (u, v) in zip(ends, ends[1:]):
            di, dj = u - i, v - j
            a, b, n = abs(di), abs(dj), max(1, abs(di), abs(dj))
            low = net.lows[0 if a > 2.4 * b else 1 if b > 2.4 * a else 2 if di * dj > 0 else 3]      # 往两边低处偏，要看朝哪个方向飞
            far = math.hypot(di, dj) * net.metre / n
            if not cells:
                cells, steps, lows = [p], [0.], [low[p]]
            for k in range(1, n + 1):
                q = (j + round(dj * k / n)) * m + i + round(di * k / n)
                dear += far * (net.soft[q] - 1.)
                rise += abs(low[q] - lows[-1])
                cells.append(q)
                lows.append(low[q])
            steps += [far] * n
        return sum(steps) + dear + RISE_COST * rise, cells, steps, lows, dear, True

    def leg(self, u, v):
        """直接飞 u 到 v。直着飞不过去的先按直线估，只会估少；这种走法有希望用上时再把绕过去的路真找出来。"""
        a, b = self.net.centre(u), self.net.centre(v)
        length = math.dist(a, b) * self.world.scale
        if length > self.toll + max(self.inn[u], self.inn[v]):
            found = self.NO_WAY                        # 比传送还远，不用细算
        else:
            found = self.track([a, b])
            if not self.world.clear(a, b):
                found = length, *found[1:5], False
        self.legs[u, v] = found
        return found

    def settle(self, u, v):
        """把 u 和 v 之间绕过去的路真找出来，来回一起记。"""
        net = self.net
        cost, back = net.reach({u: 0.}, v, limit=self.toll + max(self.inn[u], self.inn[v]))
        if v not in cost:
            self.legs[u, v] = self.legs[v, u] = self.NO_WAY
            return
        line = net.taut([net.centre(c) for c in net.trace(back, v)])
        for a, b, way in ((u, v, line), (v, u, line[::-1])):
            self.bends[a, b], self.legs[a, b] = way, self.track(way)

    def entry(self, v):
        """从传送点飞到 v。"""
        found = self.entries.get(v)
        if found is None:
            station, way, _ = self.net.arrive(self.net.centre(v))
            found = self.entries[v] = self.track([station.spot, *way, self.net.centre(v)])
        return found

    def fly(self, run):
        """一笔从头飞到尾：(用时折成米, 能扫到的)。高度沿路推：来得及越过前面的山，下来也要时间。"""
        _, cells, steps, lows, dear, _ = self.entry(run[0])
        cells, steps, lows = cells[:], steps[:], lows[:]
        for leg in zip(run, run[1:]):
            _, a, b, c, more, _ = self.legs[leg]
            cells += a[1:]
            steps += b[1:]
            lows += c[1:]
            dear += more
        high = lows[-1:]
        for low, step in zip(lows[-2::-1], steps[:0:-1]):          # 从后往前：每一处至少要多高，才来得及越过后面的
            z = high[-1] - CLIMB * step
            high.append(z if z > low else low)
        sight, floor, levels, rise, seen, before, last = self.sight, self.net.floor, len(self.sight), 0., 0, 0, high[-1]
        for c, step, z in zip(cells, steps, reversed(high)):
            if z < last - SINK * step:
                z = last - SINK * step
            rise += z - last if z > last else last - z
            last, level = z, int((z - floor[c]) / self.LEVEL_M) if levels > 1 else 0
            now = sight[level][c] if level < levels else 0
            seen |= now & before                       # 连着两格都看得到才算，一晃而过的扫不上
            before = now
        far = sum(steps)
        return (_cruise(far, self.options.speed) + RISE_S * rise + self.options.transfer_s) * self.options.speed + dear, seen, far

    def split(self, stops):
        """按「直接飞」和「传送过去」哪个省，把停靠的格子分成一笔一笔。
        price 是只看路程的粗略总代价；用到了还没真找过走法的段，记在 unsure 里。"""
        out, begin, far, last, block, self.unsure, self.price = [], 0, 0., None, self.options.block_m, [], self.STOP_M * len(stops)
        for k, v in enumerate(stops):
            jump = self.toll + self.inn[v]
            if last is not None:
                leg = self.legs.get((last, v)) or self.leg(last, v)
                fly = leg[0] * (1. + self.again if far > block else 1.)
                if fly < jump:
                    far += leg[0]
                    self.price += fly
                    last = v
                    if not leg[5]:
                        self.unsure.append((stops[k - 1], v))
                    continue
                out.append(tuple(stops[begin:k]))
            begin, far, last = k, self.inn[v], v
            self.price += jump
        return [*out, tuple(stops[begin:])] if stops else out

    def total(self, stops, most=math.inf, bias=-math.inf):
        """(总代价, 能扫到的)，漏掉的登记点折算进代价。只有代价可能低于 most 时，才把估的段真找出来。
        bias：现在这条走法的总代价比粗略代价多多少；照它估，明显超过 most 的就不细算了。"""
        while True:
            cost, seen, runs = 0., 0, self.split(stops)
            if self.price + bias > most + self.SLACK_M:
                return math.inf, 0
            for run in runs:
                found = self.runs.get(run)
                if found is None:
                    found = self.fly(run)
                    if not self.unsure:
                        self.runs[run] = found
                cost += found[0] + self.again * max(0., found[2] - self.options.block_m)
                seen |= found[1]
            cost += self.extra(stops, seen)
            if not self.unsure or cost >= most:
                return cost, seen
            for u, v in self.unsure:
                self.settle(u, v)

    def extra(self, stops, seen):
        """代价里不是飞行时间的部分：漏掉的登记点，和停靠了多少格。"""
        return self.STOP_M * len(stops) + self.MISS_M * (self.want & ~seen).bit_count()

    def outline(self, run):
        """一笔停靠的格子变成要飞的航点。"""
        line = [self.net.centre(run[0])]
        for u, v in zip(run, run[1:]):
            line += self.bends.get((u, v), [None, self.net.centre(v)])[1:]
        return _space(line, self.world.scale)

    def strokes(self, stops):
        return [self.outline(run) for run in self.split(stops)]

    def careful(self, stops):
        """照真要飞的航点一笔一笔算：(总代价, 能扫到的)。算过的记住，改一处只用重算一两笔。要先 total 过。"""
        cost, seen = 0., 0
        for run in self.split(stops):
            found = self.flown.get(run)
            if found is None:
                rows = _blocks(self.world, self.outline(run), self.options, self.spots)
                flags = np.logical_or.reduce([row[4] for row in rows])
                found = self.flown[run] = (sum(row[3] + self.options.transfer_s for row in rows) * self.options.speed,
                                           int.from_bytes(np.packbits(flags, bitorder="little").tobytes(), "little"))
            cost += found[0]
            seen |= found[1]
        return cost + self.extra(stops, seen), seen

    # ---- 找更好的走法 ----

    def insert(self, stops, left):
        """补一处没看到的登记点：随便挑一个，在扫得到它的格子里选「多绕的路 ÷ 顺便看到的点数」最小的，插到最省的位置。
        返回还没看到的，挑中的那个不再算。"""
        net, scale, rng = self.net, self.world.scale, self.rng
        shift = rng.randrange(left.bit_length())
        part = left >> shift or left
        k = (part & -part).bit_length() - 1 + (shift if left >> shift else 0)
        cells = rng.sample(self.viewers[k], min(16, len(self.viewers[k])))
        extra = inn = (self.toll + net.inn[cells])[:, None]      # 插在第几站之前要多走多少；最后一列是接在末尾
        if stops:
            x, y, to = net.x[stops], net.y[stops], self.toll + net.inn[stops]
            gap = np.hypot(net.x[cells][:, None] - x, net.y[cells][:, None] - y) * scale
            into, out = np.minimum(gap, inn), np.minimum(gap, to)
            extra = np.empty((len(cells), len(stops) + 1))
            extra[:, :1], extra[:, -1:] = inn + out[:, :1] - to[0], into[:, -1:]
            extra[:, 1:-1] = into[:, :-1] + out[:, 1:] - np.minimum(np.hypot(x[1:] - x[:-1], y[1:] - y[:-1]) * scale, to[1:])
        view = [self.sight[0][c] & left for c in cells]
        score = (extra.min(1) + 15.) / [v.bit_count() for v in view] * [1. + .4 * rng.random() for _ in cells]
        pick = int(score.argmin())
        stops.insert(int(extra[pick].argmin()), cells[pick])
        return left & ~view[pick]

    def mend(self, stops, seen):
        """把没看到的都补一遍。崖边的点补了也不一定看得到，留给后面慢慢改。"""
        left = self.want & ~seen
        while left:
            left = self.insert(stops, left)
        return stops

    def beside(self, stops, spot, count):
        """离 spot 最近的几站排在第几。"""
        m = self.net.m
        return sorted(range(len(stops)), key=lambda k: abs(stops[k] % m - spot % m) + abs(stops[k] // m - spot // m))[:count]

    def vary(self, stops, grain):
        """随便改一处。grain：挪位置时一次几格。"""
        rng, n, m = self.rng, len(stops), self.net.m
        kind, i, out = rng.random(), rng.randrange(len(stops)), list(stops)
        if kind < .4 and n > 2:
            return self.relink(out, i, rng.choice(self.beside(out, out[i], 8)[1:]))
        if kind < .52 and n > 2:                       # 几站搬到别处
            j = min(n, i + rng.randint(1, min(3, n - 1)))
            chain = out[i:j]
            del out[i:j]
            at = rng.choice(self.beside(out, chain[0], 6)) + rng.randint(0, 1)
            out[at:at] = chain if rng.random() < .5 else chain[::-1]
        elif kind < .84:                               # 挪几格
            out[i] += (rng.randint(-2, 2) * m + rng.randint(-2, 2)) * grain
            return out if 0 <= out[i] < m * m and self.inn[out[i]] < math.inf else None
        elif kind < .92:
            del out[i]
        else:                                          # 拆掉一片重新排
            near = self.beside(out, out[i], rng.randint(2, 7))
            out = [c for k, c in enumerate(out) if k not in near]
            return self.mend(out, self.total(out, -math.inf)[1] if out else 0)
        return out

    def relink(self, stops, i, j):
        """让第 i 站后面接着飞第 j 站：同一笔里就是中间掉头；两笔之间就是对调后半截，或者接成一笔。各笔之间靠传送，先后无所谓。"""
        runs, at, found = [list(run) for run in self.split(stops)], 0, {}
        for r, run in enumerate(runs):
            found.update((k, (r, k - at)) for k in (i, j) if at <= k < at + len(run))
            at += len(run)
        (a, p), (b, q) = found[i], found[j]
        if a == b:
            p, q = min(p, q), max(p, q)
            runs[a][p + 1:q + 1] = runs[a][p + 1:q + 1][::-1]
            return [c for run in runs for c in run]
        rest = [run for r, run in enumerate(runs) if r not in (a, b)] + [runs[a][p + 1:]]
        if self.rng.random() < .5:
            rest += [runs[a][:p + 1] + runs[b][q:], runs[b][:q]]
        else:
            rest += [runs[a][:p + 1] + runs[b][q::-1], runs[b][q + 1:]]
        return [c for run in rest for c in run]

    def solve(self):
        """返回最好的一串停靠格子。"""
        if not self.want:
            return []
        return self._improve(self._improve(self.mend([], 0), .05, .45, fine=False), .45, .97, fine=True)

    def _improve(self, stops, begin, end, fine):
        """从 stops 开始改。begin、end 是这一步占的进度。fine：细算；rough、gap 总是粗算的总代价，和它比 price 多多少。"""
        rough, seen = self.total(stops)
        gap = rough - self.price
        cost, seen = self.careful(stops) if fine else (rough, seen)
        best, least, flying = stops, cost, cost - self.extra(stops, seen)
        fixed, each = self.CAREFUL if fine else self.ROUGH
        tries, hot = fixed + each * len(self.spots.ids), self.HOT_M / 3 if fine else self.HOT_M
        start = time.monotonic()
        room = max(1e-3, (self.until - start) * (1. if fine else .5))      # 这一步最多用多久
        for k in range(tries):
            if not k % 50:
                # 时间够时只看试了多少次，每次结果都一样；电脑慢、快到点了就提前收尾，不停在半路上
                done = max(k / tries, min(1., (time.monotonic() - start) / room) ** 2)
                self.job.tell(begin + (end - begin) * done, f"排路线：目前约 {math.ceil(flying / self.options.speed / 60)} 分钟")
                if done >= 1.:
                    break
            bar = -hot * (self.COLD_M / hot) ** done * math.log(1. - self.rng.random())      # 变差不超过这么多也留
            left = self.want & ~seen
            if left and self.rng.random() < min(.3, .05 * left.bit_count()):
                self.insert(trial := list(stops), left)
            else:
                trial = self.vary(stops, 1 if fine or done > .6 else 2)
            if not trial:
                continue
            most, miss = rough + bar + (40. if fine else 0.), self.MISS_M * left.bit_count()        # 细算前先粗算一遍，明显更差的不细算
            most += miss if fine else 0.
            value, view = self.total(trial, most, gap - miss)
            if value >= most:
                continue
            guess, bias = value, value - self.price
            if fine:
                value, view = self.careful(trial)
                if value >= cost + bar:
                    continue
            stops, cost, rough, seen, gap = trial, value, guess, view, bias
            if cost < least - 1e-6:
                best, least, flying = stops, cost, cost - self.extra(stops, seen)
        return best
