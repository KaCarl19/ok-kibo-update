"""路线模型与导航数学（纯逻辑，可离线测试）。

坐标系沿用 APbetterMap 的大地图像素坐标：x 向右、y 向下；
heading 是机体箭头，0° 朝北、顺时针增加。悬停转镜不会带动箭头。
"""

from __future__ import annotations

from functools import lru_cache
from collections import Counter, deque
from collections.abc import Callable
import json
import logging
import math
import time
from statistics import mean, median, quantiles, stdev
from dataclasses import dataclass, field
from pathlib import Path
from apmap.bsm.locator import TRACK_SCORE
from src.kibo.climb_budget import LEAST_M
from src.kibo.coverage import HeightBound
from src.kibo.exact_follow import ExactFollow
from src.kibo.flight_rates import Hold


@dataclass
class Waypoint:
    x: float
    y: float
    scan: bool = True  # 到点后是否停下转一圈观察
    stroke_start: bool = field(default=False, kw_only=True)
    mount: bool = False  # 本段是否骑乘


def without_repeats(points):
    """挨着的几个点位置一模一样就只留第一个。到了就是到了，再「飞」一次没有意义，后面的检查还会当成坏路线。"""
    kept = []
    for point in points:
        if kept and (kept[-1].x, kept[-1].y) == (point.x, point.y):
            kept[-1].scan = kept[-1].scan or point.scan
        else:
            kept.append(point)
    return kept


@dataclass
class Route:
    name: str
    region: str
    waypoints: list[Waypoint] = field(default_factory=list)
    arrive_m: float = 6.0  # 到点判定半径（米）

    source: str = "planned"
    # 主人手飞录制的升降操作（按地图位置回放）：[{"x","y","key":"up"/"down","dur","hover"}]。主人 2026-12-10
    actions: list = field(default_factory=list)
    # 主人录制画面算出的离地米数（tools/owner_heights.py）：[{"x","y","m"}]，回放时按此补升/补降。
    heights: list = field(default_factory=list)
    # 玩家自己录制转出的回放路线：即使全程没按升降也按回放导航（不自动测高/绕行）；horizon=录制时画面地平线比例（低头角度）。
    replay: bool = False
    horizon: float | None = None
    # mesh plan identity. Kept separate from the historical
    # action/height replay fields so old routes remain byte-compatible.
    mesh_metadata: dict = field(default_factory=dict)

    @property
    def designed(self):
        """自动排好的整图路线（route_design.py）：绕山、每段从哪个传送点起飞都算过了，开飞前别再改它。"""
        return self.mesh_metadata.get("planner") == "route_design"

    def __post_init__(self):
        if self.source not in ("planned", "drawn", "mesh"):
            raise ValueError("未知的路线来源")
        if self.source == "drawn" and any(type(w.stroke_start) is not bool for w in self.waypoints):
            raise ValueError("笔画起点标记必须是布尔值")
        if type(self.mesh_metadata) is not dict:
            raise ValueError("网格路线元数据必须是对象")
        try:
            json.dumps(self.mesh_metadata, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError("网格路线元数据不可序列化") from error
        if self.source == "mesh":
            required = ("plan_schema", "mesh_version", "mesh_digest", "executable")
            if any(key not in self.mesh_metadata for key in required):
                raise ValueError("网格路线元数据不完整")
            if (type(self.mesh_metadata["plan_schema"]) is not int
                    or self.mesh_metadata["plan_schema"] <= 0
                    or not isinstance(self.mesh_metadata["mesh_version"], str)
                    or not self.mesh_metadata["mesh_version"].strip()
                    or not isinstance(self.mesh_metadata["mesh_digest"], str)
                    or not self.mesh_metadata["mesh_digest"].strip()
                    or type(self.mesh_metadata["executable"]) is not bool):
                raise ValueError("网格路线元数据字段无效")
            if self.mesh_metadata["executable"] is not True:
                raise ValueError("不可执行的网格计划不能作为路线")

    def strokes(self):
        start = 0
        for index, point in enumerate(self.waypoints):
            if index and point.stroke_start:
                yield start, self.waypoints[start:index]
                start = index
        if self.waypoints:
            yield start, self.waypoints[start:]

    @classmethod
    def load(cls, path: str | Path) -> "Route":
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            return cls(name=data["name"], region=data["region"],
                       waypoints=without_repeats([Waypoint(**w) for w in data["waypoints"]]),
                       source=data.get("source", "planned"), arrive_m=float(data.get("arrive_m", 6.0)),
                       actions=list(data.get("actions", [])), heights=list(data.get("heights", [])),
                       replay=bool(data.get("replay", False)),
                       horizon=float(data["horizon"]) if data.get("horizon") is not None else None,
                       mesh_metadata=dict(data.get("mesh_metadata", {})))
        except OSError as error:
            raise ValueError(f"无法读取路线文件：{path}") from error
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"路线文件格式有误：{path}（{error}）") from error

    def save(self, path: str | Path) -> None:
        data = {"source": self.source, "name": self.name, "region": self.region, "arrive_m": self.arrive_m,
                # origin 是开飞前绕开山体时记下的原位置，只在本次跑图里用，不写进路线文件。
                "waypoints": [{k: v for k, v in w.__dict__.items() if k != "origin"} for w in self.waypoints]}
        if self.actions:
            data["actions"] = self.actions
        if self.heights:
            data["heights"] = self.heights
        if self.replay:
            data["replay"] = True
        if self.horizon is not None:
            data["horizon"] = self.horizon
        if self.mesh_metadata:
            data["mesh_metadata"] = self.mesh_metadata
        Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def avoid_field_obstacles(route, scale):
    """旧分段只在碰到新增实跑障碍时调整；绕行边仍通过完整规划器校验。"""
    from dataclasses import replace
    from src.kibo.no_go import zones
    from src.kibo.planner import flight_edge_check, grid_detour
    areas = [zone for zone in zones(route.region, scale) if zone.field_obstacle]
    allowed = None
    path = []
    shifted = False
    for point in route.waypoints:
        xy = point.x, point.y
        blocked = [zone for zone in areas if zone.contains(xy)]
        prev = (path[-1].x, path[-1].y) if path else None
        if shifted or blocked or prev and any(zone.crosses(prev, xy) for zone in areas):
            allowed = allowed or flight_edge_check(route.region, scale)
            if blocked:
                choices = (q for zone in blocked for q in zone.candidates(xy)
                           if allowed(q, q))
                xy = min(choices, key=lambda q: math.dist(q, xy), default=None)
                if xy is None:
                    raise RuntimeError("实跑障碍附近没有安全航点")
                point = replace(point, x=xy[0], y=xy[1])
            if prev and not allowed(prev, xy):
                bends = grid_detour(prev, xy, allowed, max(4, round(14/scale)))
                if bends is None:
                    raise RuntimeError("实跑障碍附近没有安全绕行路径")
                path.extend(Waypoint(*q, scan=False, mount=point.mount) for q in bends)
        shifted = bool(blocked)
        path.append(point)
    route.waypoints = path


def route_transfer(data, region, x, y, max_m=150, *, allowed=None, next_legal=False, into_obstacle=False):
    """从合法传送点进场，保留原有的跨场景传送排除规则。"""
    from types import SimpleNamespace
    from src.kibo.no_go import zones
    from src.kibo.teleport import nearest_transfer, METERS_PER_PIXEL

    original = data
    areas = getattr(allowed, "areas", None)            # 照真实地形飞的不理会以前手画的圈，筛的要和 allowed 是同一批
    areas = zones(region, METERS_PER_PIXEL[region]) if areas is None else areas
    if areas:
        points = [p for p in data.points if p.region == region and p.category == "transfer"
                  and (p.sub == "sceneBorderTransfer"
                       or not any(z.crosses((p.x,p.y),(x,y)) for z in areas))]
        data = SimpleNamespace(points=points)
    point = nearest_transfer(data,region,x,y,max_m=max_m)
    if point is not None:
        if allowed is None:
            from src.kibo.planner import flight_edge_check
            allowed = flight_edge_check(region, METERS_PER_PIXEL[region])
        if into_obstacle and not allowed((x, y), (x, y)):
            # 目标点本身在地图标的障碍/禁飞区里（主人手飞路线会经过这类地方）：
            # 从哪个传送点过去连线都「不合法」，不做连线校验，直接用最近的。Claude 2026-12-10
            return point
        first = point
        while point is not None:
            if allowed((point.x, point.y), (x, y)):
                return point
            if not next_legal:
                break
            data = SimpleNamespace(points=[p for p in data.points if p is not point])
            point = nearest_transfer(data, region, x, y, max_m=max_m)
        if into_obstacle:
            # 主人手飞路线：附近传送点到这里的直线都穿过地图障碍，仍用最近的（之后照主人的线飞）
            return first
    if into_obstacle:
        # 连线穿城区的传送点全被排除时（实跑 2026-12-11 新芽第 2 段第 62 点）仍用最近的
        return nearest_transfer(original, region, x, y, max_m=max_m)
    return None


def transfer_timing(log, group=(), zone=None):
    """成功加载的段首，对齐录像中首个已骑乘样本。录像名是北京时间，日志是 zone 那个时区的，不给就是这台电脑自己的。"""
    from datetime import datetime, timedelta, timezone
    from src.kibo.run_stats import HEADER
    samples = []
    exact = []
    events = {}
    for attempt in group:
        mounted = next((s["t"] for s in attempt.samples if s.get("mounted")), None)
        if mounted is None:
            continue
        try:
            epoch = datetime.strptime(attempt.run, "%Y%m%d_%H%M%S").replace(tzinfo=timezone(timedelta(hours=8)))
            epoch = epoch.astimezone(zone).replace(tzinfo=None)
        except ValueError:
            continue
        key = attempt.index, attempt.total, attempt.region, attempt.count
        events.setdefault(key, []).append((epoch + timedelta(seconds=attempt.start), mounted-attempt.start))
    elapsed = None
    loading = False
    try:
        with log.open(encoding="utf8", errors="replace") as lines:
            for line in lines:
                if "传送至确认骑乘耗时 " in line:
                    try:
                        exact.append(float(line.split("传送至确认骑乘耗时 ")[1].split()[0]))
                    except (ValueError, IndexError):
                        pass
                header = HEADER.search(line)
                if header:
                    i,n,r,c = header.groups()
                    when = datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S,%f")
                    elapsed = next((dt for stamp,dt in events.get((int(i),int(n),r,int(c)),())
                                    if abs((when-stamp).total_seconds()) < 2), None)
                    loading = False
                elif "传送出错" in line:
                    elapsed = None
                elif "传送加载中" in line:
                    loading = True
                elif elapsed is not None and "进度" in line and " · 点 " in line:
                    if loading and elapsed > 0:
                        samples.append(elapsed)
                    elapsed = None
    except OSError:
        pass
    values = exact or samples
    return (median(values) if values else 28.), len(values)


def travel_speed(group, routes, stations, scale):
    from src.kibo.run_stats import calibration, historical_lengths
    try:
        lengths = historical_lengths(group, routes, stations, scale)
    except PermissionError:
        lengths = {}
        for folder in sorted((routes/"old").glob("*/")):
            try:
                lengths.update(historical_lengths(group, folder, stations, scale))
            except PermissionError:
                continue
    return calibration(group, lengths)[0]


def transfer_splits(route, data, scale, *, speed=8., setup_s=28., min_save_s=20.,
                    near_m=150., begin=0, keep_stops=False, allowed=None):
    """返回（出发点、目的点）下标。成功才跳过中间笔画，整图保留扫描点。"""
    if min_save_s <= 0 or near_m <= 0 or speed <= 0:
        return []
    from types import SimpleNamespace
    stations = SimpleNamespace(points=[p for p in data.points
        if p.region == route.region and p.category == "transfer"])
    if allowed is None:
        from src.kibo.planner import flight_edge_check
        allowed = flight_edge_check(route.region, scale)
    if route.source == "drawn":
        cuts = []
        for i, point in enumerate(route.waypoints):
            if i <= begin or not point.stroke_start:
                continue
            previous = route.waypoints[i-1]
            a, b = (previous.x, previous.y), (point.x, point.y)
            station = route_transfer(stations, route.region, *b, max_m=near_m, allowed=allowed, next_legal=True)
            if station is None:
                continue
            approach = math.dist((station.x, station.y), b)
            if not allowed(a, b) or (math.dist(a, b)-approach)*scale/speed > setup_s:
                cuts.append((i-1, i))
        return cuts
    cuts = []
    origin = begin
    length = 0.
    points = route.waypoints
    if keep_stops:
        habitats = [(p.x, p.y) for p in data.points
                    if p.region == route.region and p.category == "kiboHabitat"]
        if not habitats:
            coverage = None
        else:
            coverage = [{j for j, (x,y) in enumerate(habitats)
                         if math.hypot(w.x-x, w.y-y)*scale <= 80.000001} for w in points]
    skipped = set()
    for i in range(begin + 1, len(points)):
        a, b = points[i-1:i+1]
        if keep_stops and i > origin + 1:
            if coverage is not None:
                skipped.update(coverage[i-1])
            if coverage is None or not skipped <= coverage[origin] | coverage[i]:
                origin, length = i-1, 0.
                skipped.clear()
        length += math.hypot(a.x-b.x, a.y-b.y) * scale
        if length < (min_save_s + setup_s) * speed:
            continue
        station = route_transfer(stations, route.region, b.x, b.y, max_m=near_m, allowed=allowed)
        if station is None:
            continue
        approach = math.hypot(station.x-b.x, station.y-b.y) * scale
        if (length - approach) / speed - setup_s >= min_save_s:
            if not keep_stops and i + 1 < len(points):
                nxt = points[i+1]
                next_hop = math.hypot(station.x-nxt.x, station.y-nxt.y) * scale
                if next_hop < approach and route_transfer(
                        stations, route.region, nxt.x, nxt.y, max_m=near_m, allowed=allowed) is not None:
                    continue
            cuts.append((origin, i))
            origin, length = i, 0.
            skipped.clear()
    return cuts


BLOCK_MAX_M = 800.       # 一块最多飞这么远就传送一次：按键推算的高度一段下来能漂几十米（主人 2026-12-22「路线太长飞得特别高」）
BLOCK_MIN_M = 350.       # 一块至少这么长，不为几十米传送一次（一次传送实测 28–60 秒）
BLOCK_NEAR_M = 150.      # 切口离传送点最远这么远（400 米时实跑选到 279 米外的传送点，飞回路线越障升到 105 米）
BLOCK_FREE_M = 60.       # 飞回路线不超过这么远就不会先原地升高越障（OWNER_REJOIN_M）
BLOCK_FAR_COST = 8.      # 超出 BLOCK_FREE_M 的每米代价
BLOCK_RISE_COST = 5.     # 飞回路线的直线要越过的坡每高 1 米的代价
BLOCK_CUT_COST_M = 250.  # 每多传送一次折合多飞这么多米：在限长以内尽量少切
BLOCK_OVER_COST = 5.     # 超出限长每米的代价：附近没有传送点时宁可这块长一点
BLOCK_APPROACH_COST = 2. # 传送后飞回路线每米的代价：切口放在路线离传送点最近的地方


def block_cuts(route, data, scale, *, begin=0, max_m=BLOCK_MAX_M, min_m=BLOCK_MIN_M, near_m=BLOCK_NEAR_M,
               cut_cost_m=BLOCK_CUT_COST_M, allowed=None, rise=None, station=None):
    """把整图长路线按传送点切成区块（主人 2026-12-22：「能不能把现有路线按照传送点分成区块跑」）。
    每块尽量不超过 max_m（含传送后飞回路线那段；附近没有可用传送点时这块会长一些，按超出长度计代价）；切口放在路线最靠近传送点的航点：飞到它前一个航点，传送到那个传送点，
    落地重新定高度，再飞回这个航点接着跑。返回 [(i-1, i)]，i 是新区块的第一个航点，与 transfer_splits 同格式。
    rise(传送点, 航点) 给出飞回路线的直线要越过多高的坡（米），没有就不计。
    station(航点) 给出真正传送时会选的传送点（没有返回 None）；给了就只用它，免得挑切口和传送选的不是同一个
    （实跑 2026-12-22：切口按最近的合法点挑，传送时又排除了穿禁区的连线，传到 279 米外）。"""
    points = list(route.waypoints)
    n = len(points)
    if not (0 <= begin < n - 1) or not (max_m > 0 and scale > 0):
        return []
    cum = [0.]
    for a, b in zip(points, points[1:]):
        cum.append(cum[-1] + math.hypot(a.x - b.x, a.y - b.y) * scale)
    if cum[-1] - cum[begin] <= max_m:
        return []
    stations = [p for p in getattr(data, "points", None) or ()
                if getattr(p, "region", None) == route.region and getattr(p, "category", None) == "transfer"
                and getattr(p, "sub", None) in ("transfer", "subTransfer")]
    if not stations and station is None:
        return []
    if allowed is None and station is None:
        from src.kibo.planner import flight_edge_check
        allowed = flight_edge_check(route.region, scale)

    def nearest(w):
        for gap, st in sorted(((math.hypot(st.x - w.x, st.y - w.y) * scale, st) for st in stations),
                              key=lambda item: item[0]):
            if gap > near_m:
                return None
            if allowed((st.x, st.y), (w.x, w.y)):
                return st
        return None

    approach, extra = {}, {}
    for i in range(begin + 1, n):
        w = points[i]
        try:
            st = station(w) if station is not None else nearest(w)
        except Exception:
            st = None
        gap = math.hypot(st.x - w.x, st.y - w.y) * scale if st is not None else math.inf
        if gap > near_m:
            continue
        try:
            climb = rise((st.x, st.y), (w.x, w.y)) if rise else 0.
        except Exception:
            climb = 0.
        climb = climb if type(climb) in (int, float) and math.isfinite(climb) and climb > 0 else 0.
        approach[i] = gap
        extra[i] = (BLOCK_APPROACH_COST * gap + BLOCK_FAR_COST * max(0., gap - BLOCK_FREE_M)
                    + BLOCK_RISE_COST * climb)

    def over(j, end):
        # 高度从传送落地处开始推算：飞回路线的那段也算进这一块
        return max(0., approach.get(j, 0.) * (j != begin) + cum[end] - cum[j] - max_m) * BLOCK_OVER_COST

    best, back = {begin: 0.}, {}
    for i in sorted(approach):
        options = [(best[j] + over(j, i - 1), j) for j in best if j < i and cum[i - 1] - cum[j] >= min_m]
        if options:
            cost, back[i] = min(options)
            best[i] = cost + cut_cost_m + extra[i]
    last = min((best[j] + over(j, n - 1), j) for j in best if j == begin or cum[-1] - cum[j] >= min_m)[1]
    cuts = []
    while last != begin:
        cuts.append((last - 1, last))
        last = back[last]
    return cuts[::-1]


def merge_cuts(shortcuts, blocks):
    """省时传送和分块传送合在一起。分块切口落在省时传送跳过的范围里（含两头各一个点）就不要了：
    省时传送本身也会落地重新定高度。"""
    kept = [b for b in blocks if not any(b[1] >= o - 1 and b[0] <= d + 1 for o, d in shortcuts)]
    return sorted(set(shortcuts) | set(kept))


class FlownTrack:
    """只用本笔实测移动的位置证明回头段覆盖；不跨定位样本插值。"""
    def __init__(self):
        self.previous = None
        self.cells = {}

    def observe(self, xy, scale):
        previous, self.previous = self.previous, xy
        if previous is None or previous == xy:
            return
        self.radius = 80 / scale  # 与整图规划的地面覆盖半径一致
        move = xy[0]-previous[0], xy[1]-previous[1]
        if math.hypot(*move) > self.radius:
            return
        key = tuple(math.floor(v/self.radius) for v in xy)
        self.cells.setdefault(key, []).append((xy, move))

    def covers_return(self, a, b):
        if not self.cells:
            return False
        dx, dy = b.x-a.x, b.y-a.y
        steps = max(1, math.ceil(math.hypot(dx, dy)/self.radius))
        for i in range(steps):
            mid = a.x+dx*(i+.5)/steps, a.y+dy*(i+.5)/steps
            margin = self.radius-math.hypot(dx, dy)/(2*steps)
            cx, cy = (math.floor(v/self.radius) for v in mid)
            if not any(dx*vx+dy*vy < 0 and math.dist(mid, xy) <= margin
                       for x in range(cx-1, cx+2) for y in range(cy-1, cy+2)
                       for xy, (vx, vy) in self.cells.get((x,y), ())):
                return False
        return True


def bearing(x: float, y: float, tx: float, ty: float) -> float:
    """从 (x,y) 指向 (tx,ty) 的方位角，0° 朝上、顺时针。"""
    return math.degrees(math.atan2(tx - x, -(ty - y))) % 360


def angle_diff(target: float, current: float) -> float:
    """target - current，归一到 (-180, 180]；正数表示需要向右转。"""
    d = (target - current) % 360
    return d - 360 if d > 180 else d


def distance_m(x: float, y: float, tx: float, ty: float, m_per_px: float) -> float:
    return math.hypot(tx - x, ty - y) * m_per_px


FROZEN_FRAMES = 3
LOST_SECONDS = 25         # 连续这么久没有定位（中途已请求重启定位）→ 按被困处理，传送重来
VIEW_LAG_S, VIEW_KEEP_S = .08, 2.5  # 转完镜头以后隔这么久拍的画面，扇形才是新方向；这么久没再量到的不信了
DIRECTION_SETTLE_S = 1.0  # 转镜、重新前进后，至少连续直行这么久才复核方向
TRACK_MIN_M = 4
HEADING_TRUST_DEG = 75   # 无镜头参照时保留原箭头与位移复核阈值
PIN_SECONDS = 40   # 这么久都没离开 PIN_METERS 范围 → 判定被地形困住
PIN_METERS = 10
FROZEN_PIN_SECONDS = 30  # 定位「冻结」但原地不动这么久 → 被困


class MotionDirection:
    """只用有锚点的镜头修正转身滞后。定位中断不改变镜头。"""

    def __init__(self):
        self.samples = deque()
        self.spun = 0.  # 我们让镜头一共转了多少度，换段也不清
        self.view = None  # 小地图上那块扇形量出来的镜头方向，加上量完以后自己又转的；没量到过、太久没量到是 None
        self.view_at = self.spun_at = -math.inf  # 量的是哪一刻的画面；最近一回转镜头是什么时候转完的
        self.reset()

    def reset(self, region=None, offset=None):
        self.region = region
        self.yaw = None
        self.offset = offset  # 对齐坐骑后，等同区首个可读箭头再播种
        self.mount_seed = offset is not None  # 只跨下一次段首，区分新播种与上一段旧航向
        self.turned = False
        self.interrupt()

    def interrupt(self):
        self.samples.clear()
        self.track = self.speed = None
        self.stale = True
        self.last_seen = None

    keen = False                    # 用不用小地图上量出来的镜头方向。现在只有打群落的开（HuntPort）：跑图、捡蛋天天在用，还没一样样实机过

    def glance(self, now, state):
        """看一眼镜头真的朝哪边。转完以后拍的才作数：转之前拍的那张，方向还是老的。"""
        if not self.keen:
            return None
        view, at = getattr(state, "view", None), getattr(state, "view_at", None)
        if view is not None and at:
            taken = now - max(0., time.time() - at)
            if taken >= max(self.view_at, self.spun_at + VIEW_LAG_S):
                self.view, self.view_at = float(view), taken
        if self.view is not None and now - self.view_at > VIEW_KEEP_S:
            self.view = None
        return self.view

    def turn(self, degrees, now=None):
        if not degrees:
            return
        self.spun += degrees
        self.spun_at = self.spun_at if now is None else now
        self.view = None if self.view is None else (self.view + degrees) % 360
        self.interrupt()
        self.turned = True
        self.offset = None
        if self.yaw is not None:
            self.yaw = (self.yaw + degrees) % 360

    def correct(self, fallback):
        if self.view is not None:
            return self.view
        return self.yaw if fallback is not None and self.turned and self.yaw is not None else fallback

    def observe(self, now, state, forward):
        self.glance(now, state)
        if (not state.located or not state.m_per_px or state.m_per_px <= 0
                or not all(math.isfinite(v) for v in (now, state.x, state.y, state.m_per_px))):
            self.interrupt()
            return
        if self.region is None:
            self.region = state.region
        if self.region != state.region:
            self.interrupt()  # 单帧错区不能确认换区，真实换区由 walk / 传送确认
            return
        if self.offset is not None and state.heading is not None and math.isfinite(state.heading):
            self.yaw = (state.heading + self.offset) % 360
            self.turned = True
            self.offset = None
        if not forward:
            self.interrupt()
            return
        if self.last_seen is not None and not 0 <= now - self.last_seen <= 1.5:
            self.interrupt()
        self.last_seen = now
        points = self.samples
        scale = state.m_per_px
        x, y = state.x, state.y
        if points:
            t, u, v = points[-1]
            dt = now - t
            if (x, y) == (u, v) and dt >= 0:
                self.stale = True  # 保留上次结果，但重复读不刷新窗口
                return
            if not 0 < dt <= 1.5 or distance_m(u, v, x, y, scale) > 35*dt:
                self.interrupt()
                return
        self.track = self.speed = None
        self.stale = False
        points.append((now, x, y))
        while len(points) > 3 and now - points[1][0] >= DIRECTION_SETTLE_S:
            points.popleft()
        start, ox, oy = points[0]
        span = now - start
        length = distance_m(ox, oy, x, y, scale)
        if span < DIRECTION_SETTLE_S or length < TRACK_MIN_M:
            return
        # 检查整窗内的折返和弧线。允许两像素取整，不能只看首尾短弦。
        track = bearing(ox, oy, x, y)
        arrow = state.heading
        if arrow is not None and not math.isfinite(arrow):
            arrow = None
        if len(points) < 3 and (self.turned or arrow is None or abs(angle_diff(track, arrow)) > 15):
            return
        dx, dy = (x-ox)*scale/length, (y-oy)*scale/length
        progress = 0.
        for _, px, py in points:
            a, b = (px-ox)*scale, (py-oy)*scale
            along = a*dx + b*dy
            if along < progress or abs(a*dy - b*dx) > max(.9, .08*length):
                return
            progress = along
        self.track, self.speed = track, length/span
        # 贴壁时轨迹可能斜穿机头方向。保留独立意图给侧滑和前进效率判定。
        arrow_gap = abs(angle_diff(arrow, track)) if arrow is not None else math.inf
        if (self.yaw is None or arrow_gap > HEADING_TRUST_DEG or arrow_gap <= 15
                or abs(angle_diff(track, self.yaw)) <= 38):
            self.yaw = track
            self.mount_seed = False
            self.offset = None
            self.turned = False

    @property
    def straight(self):
        return not self.stale and self.track is not None and abs(angle_diff(self.track, self.yaw)) <= 15


class TransferRemainder(RuntimeError):
    def __init__(self, index, lap):
        super().__init__("连续受阻，剩余航点改用传送")
        self.index, self.lap = index, lap


class Stuck(RuntimeError):
    """被地形困住、原地脱困无效。next_index = 应从哪个途径点接着跑（交给任务传送脱困）。"""

    def __init__(self, next_index, position=None):
        self.position = position
        super().__init__("被地形困住，原地脱困无效")
        self.next_index = next_index


@dataclass(frozen=True)
class Steer:
    turn_deg: float  # 需要转动的角度（右正）
    forward: bool  # 是否按住前进
    arrived: bool


def owner_passed(x, y, point, following, scale):
    """回放航点判定（主人 2026-12-11）：10 米内算通过；已越过航点、朝下一个点那侧且 30 米内也算通过。"""
    d = distance_m(x, y, point.x, point.y, scale)
    if d <= OWNER_PASS_M:
        return True
    if following is None or d > OWNER_PASS_AHEAD_M:
        return False
    return (x - point.x) * (following.x - point.x) + (y - point.y) * (following.y - point.y) > 0


@dataclass
class ReplayStall:
    """连续前进的局部计时，不使用十米范围的被困计时来决定抬升。"""
    origin: tuple | None = None
    last: float | None = None

    def observe(self, now, x, y, scale, active):
        if not active:
            self.origin = self.last = None
            return 0.
        if (self.origin is None or not 0 <= now-self.last <= 1.6
                or distance_m(*self.origin[1:], x, y, scale) > .75):
            self.origin = (now, x, y)
        self.last = now
        return now-self.origin[0]


@dataclass
class HeadingStall:
    """坐标持续锁死，朝向却时有时无且互相矛盾。仅请求重新定位，不推断受阻。"""
    position: ReplayStall = field(default_factory=ReplayStall)
    readings: deque = field(default_factory=lambda: deque(maxlen=64))

    def observe(self, now, x, y, scale, active, heading):
        elapsed = self.position.observe(now, x, y, scale, active)
        if not elapsed:
            self.readings.clear()
        if not active:
            return False
        self.readings.append((now, heading))
        while self.readings and now - self.readings[0][0] > 6:
            self.readings.popleft()
        if elapsed < 5 or len(self.readings) < 6:
            return False
        valid = [h for _, h in self.readings if h is not None]
        missing = len(self.readings) - len(valid)
        return (missing >= 3 and missing * 3 >= len(self.readings)
                and any(abs(angle_diff(a, b)) >= 90 for a in valid for b in valid))


def owner_turnback(points, index):
    """只在录制路线确实折返时允许提前掉头。直行受阻不能算到达。"""
    if not 0 < index < len(points) - 1:
        return False
    a, b, c = points[index-1:index+2]
    # 入段与出段的点积为负，说明转角超过 90 度。零长段也不放行。
    return (b.x-a.x)*(c.x-b.x) + (b.y-a.y)*(c.y-b.y) < 0


def steer(x, y, heading, wp: Waypoint, m_per_px: float, arrive_m: float,
          align_deg: float = 25.0) -> Steer:
    """一步导航决策：先对准方向再前进，偏差过大时停下转向。"""
    if distance_m(x, y, wp.x, wp.y, m_per_px) <= arrive_m:
        return Steer(0.0, False, True)
    diff = angle_diff(bearing(x, y, wp.x, wp.y), heading)
    return Steer(diff, abs(diff) <= align_deg * 2, False)

MOUNT_DENIED = "此处无法骑乘"
MOUNT_FAILED = "连续三次召唤失败"
GROUND_WALK = 6.0
VISUAL_SCALE = 1 / 1.6  # 实验 A：起飞后平地附近的视觉高度约为估计值的 1.6 倍。

PROBE_LOOKAHEAD_M = 60.


@dataclass
class TouchProbe:
    attempts: int = 0
    misses: int = 0
    last: float = -math.inf
    unknown_since: float | None = None

    def observe(self, now, airborne, trusted):
        if not airborne or trusted is not None:
            self.unknown_since = None
        elif self.unknown_since is None:
            self.unknown_since = now

    limit: int = 6

    def ready(self, now, flight):
        # 成功触地后不再冷却 40 秒（冷却期内既不可信又不能下探，xysg 第 6 段大段漏确认）；
        # 只有未触地才冷却，避免在同一深谷原地连探。GPT/Gemini 评审 2026-12-09，Claude
        # 视觉测高持续偏高（中位≥95 米）时提前下探：2026-12-10 新芽山谷实跑，视觉 115–165 米处触地实测 85–162 米，
        # 视觉 ≤90 米处实测 29–91 米；地形下降造成的偏高只能靠触地纠正。Claude
        if (getattr(flight, "visual_high", False) is True and not vars(flight).get("floor", 0.) and self.attempts < self.limit and self.misses < 2
                and now - self.last >= 25 and (flight.ground_time is None or now - flight.ground_time >= 20)):
            return True
        return (self.attempts < self.limit and self.misses < 2 and now - self.last >= 40
                and (flight.terrain_invalid or flight.ground_time is None or now - flight.ground_time >= 25)
                and not (flight.same_plain and self.unknown_since is None)
                and (flight.terrain_invalid or flight.ground_level is None or self.unknown_since is not None
                     and now - self.unknown_since >= 8))

    @staticmethod
    def segments(sample, points, meters):
        a = sample.x, sample.y
        left = meters / sample.m_per_px
        for wp in points:
            dx, dy = wp.x-a[0], wp.y-a[1]
            length = math.hypot(dx, dy)
            if not length:
                continue
            limit = min(left, length)
            direction = dx/length, dy/length
            b = a[0]+limit*direction[0], a[1]+limit*direction[1]
            yield a, b, direction, limit
            left -= limit
            if left <= 0:
                return
            a = b

    @classmethod
    def target_ahead(cls, sample, points, book, meters=PROBE_LOOKAHEAD_M, width=100):
        # 截取前方航线，按扫描球的水平半径筛选未确认目标。触地后的可信距离有限，
        # 下探点要贴近目标（原 120 米会白白飞掉三分之一可信距离）。
        for a, _, (dx, dy), limit in cls.segments(sample, points, meters):
            for key, (x, y) in book.targets.items():
                if key in book.scanned:
                    continue
                x, y = x-a[0], y-a[1]
                if (0 <= x*dx+y*dy <= limit and abs(x*dy-y*dx)*sample.m_per_px <= width
                        and not book.behind(key, (sample.x, sample.y))):       # 隔着空气墙的，降下去、点了地也看不到
                    return True
        return False

    @classmethod
    def safe_ahead(cls, sample, areas, points=(), *, intent=None):
        reach = 40 / sample.m_per_px
        a = sample.x, sample.y
        # 镜头修正不能取消原机体投影对禁飞区的否决。
        for heading in {sample.heading, intent}:
            if heading is not None:
                angle = math.radians(heading)
                b = a[0]+reach*math.sin(angle), a[1]-reach*math.cos(angle)
                if any(zone.crosses(a, b) for zone in areas):
                    return False
        return not any(zone.crosses(start, end)
                       for start, end, _, _ in cls.segments(sample, points, 40) for zone in areas)


DESIRED_CAP_M = 150.
PROBE_RETURN_CAP_M = 150.
OWNER_ACTION_LEAD_M = 5.
OWNER_CLIMB_LEAD_M = 20.  # 爬升提前触发：实跑 2026-12-10 主人三连爬升触发后 7 秒内仍撞上崖壁
OWNER_ACTION_STALE_M = 80.
OWNER_TAKEOFF_DOWN_SKIP_M = 60.  # 起飞后这段里程内不照录制下降：脱困续跑时主人此前的爬升已丢，照降会扎进林子（实跑 2026-12-11 fls 第 1 段第 80 点）
OWNER_TAKEOFF_M = 22.  # 低头回放实测离地 13–17 米，主人录制中位约 24 米
OWNER_TAKEOFF_START_M = 8.  # 段首起飞：主人自己的起飞爬升已在录制里，再爬 22 米会全段比主人高一截（同位置画面对照 2026-12-14 fls 第 3、4 段）
OWNER_TAKEOFF_START_PX = 60.  # 沿路线里程在这以内算段首
OWNER_LOST_GLIDE_S = 3.  # 丢失当次的总预算，放平镜头不延长
# 主人录制时靠低头压镜头下降，录制里鼠标始终居中、俯仰录不到，回放只剩 Ctrl 段：
# 2026-12-10 弗利斯城邦第 2 段从崖顶传送点出发，地势一路下降，视觉测高 108 米（主人约 10–30 米），
# 撞进飞空艇骨架 6 次。回放时视觉测高中位偏高、前方没有主人爬升就降回贴地高度。Claude
OWNER_HIGH_M = 60.
OWNER_REJOIN_CLEAR_M = 30.  # 飞回路线时在沿途最高地面之上再留的净空
OWNER_REJOIN_MAX_M = 160.   # 网格给出的越障高度上限
OWNER_FLOOR_AHEAD_M = 70.       # 回放时按三维地形往前看这么远
OWNER_FLOOR_FOLLOW_AHEAD_M = 30. # 贴地时只看这么远：差得多就停下原地升，不必提前很远（主人 2026-12-22「还是过高」）
OWNER_FLOOR_SLACK_M = 3.        # 差这点不值得补
OWNER_FLOOR_HOVER_M = 20.       # 差得多就停下原地升，边飞边升来不及
OWNER_FLOOR_LIFT_MAX_S = 8.     # 一次最多升这么久，升完重新判断
OWNER_FLOOR_BUDGET_S = 24.      # 同一带累计升这么久还不够就不再升，防止估高出错时一直悬停
OWNER_FLOOR_BUDGET_SPAN_M = 80.
OWNER_FLOOR_READING_S = 3.      # 画面测高超过这么久不用来定高度
OWNER_FLOOR_PAIR_S = 8.         # 要有这么久之内的两次读数互相印证
OWNER_FLOOR_AGREE_M = 15.       # 两次读数相差不到这么多才算印证
OWNER_FLOOR_KEEP_M = 4.         # 偏高往下降时，在所需高度上再留这么多
OWNER_FLOOR_BACK_MIN_M = 4.     # 能降的不到这么多就不动（即高出 8 米以上才降）
OWNER_FLOOR_DOWN_MAX_S = 4.     # 偏高时一次最多垂直降这么久，降完等画面重新测高
OWNER_FLOOR_HOVER_GAIN = 1.5  # 停下原地爬升实测约是设置速度的 1.5 倍（2026-12-22 两趟分块实跑 278 个画面读数拟合：
                              # 原地爬每秒少记约 4 米，前进爬升按 1.5 倍、垂直下降按 1.5 倍都基本对；山脊上反复原地爬，推算比实际低五六十米）
OWNER_FLOOR_CONTACT_HOLD_M = 80.  # 顶住抬升后这么远内不按地形下降：蹭到的是网格里没有的东西（实跑 2026-12-22 唤雷遗迹两分钟四次）


def measured_hold(nav):
    """真实地形飞行时，取走刚才那次按键量到的升降（flight_rates.Hold）；其余情况返回 None，按旧办法记账。
    落地探测等替身对象没有这个方法，也返回 None。"""
    take = getattr(nav, "_exact_take_hold", None)
    return take() if take is not None else None


def count_height(nav, metres):
    """不照真实地形飞的升降，也记进「同一处一共升了多少」；落地探测等替身对象不记。"""
    if (budget := getattr(nav, "climb_budget", None)) is not None:
        budget.add(Hold(metres, False, None))


def hover_gain(nav):
    """停下原地爬升相对设置速度的倍数：贴地档回放按实测 1.5，其余不变（审查 2026-12-22：补飞是普通跑图，
    起飞秒数按设置速度算，不能按 1.5 倍记账）。只读属性，落地探测等替身对象也能用。"""
    if getattr(nav, "floor_follow", False) and getattr(nav, "owner_replay", False):
        return OWNER_FLOOR_HOVER_GAIN
    return 1.
OWNER_FLOOR_SKIP_UP_M = 4.      # 比所需高出这么多，才不照按录制的爬升
OWNER_FLOOR_TREE_CAP_M = 20.    # 贴地且高度、地形已知时，大树前照按录制爬升最多补到「一直看过树的所需高度」上方这么多。
                                # 第八趟实跑 2026-12-22 新芽 (4236,5178)：传送后飞回段首，段首前三次录制爬升挤到里程 0 连按，
                                # 树前推算离地 88–94 米、画面 71–74 米。体素（树冠顶约 159 米）和碰撞体（树干顶约 151 米）已把树算进所需高度。
                                # 记过的障碍（北崖等）不设上限：那里第一次按推算余量约 45 米仍顶住，还没有实测够用的上限。
OWNER_FLOOR_DOWN_RATIO = 1.5    # 原地下降至少按爬升的这么多倍算（实测 6.1 秒升 = 4.0 秒降）。2026-12-22 曾改 1.25，
                                # 审查指出那是往低估的方向错：越飞越高的主要来源是边飞边升按 1 倍记，交给画面测高校正
OWNER_FLOOR_PULL_N = 4          # 贴地时连着这么多次画面测高都偏向同一边……
OWNER_FLOOR_PULL_MIN_M = 10.    # ……且中位差这么多，才校正推算高度
OWNER_FLOOR_PULL = .5           # 每次只校正差值的一半
CRUISE_DESCENT_MPS = .5         # 按着前进轻按下降几乎不掉高度（实测 2 秒约 1 米）
OWNER_CLEAR_M = 25.
OWNER_SETTLE_GAP_S = 10.
OWNER_SETTLE_MAX_S = 8.
OWNER_SETTLE_STEP_S = 2.    # 「偏高」一次最多降这么久
OWNER_WALL_LIFT_S = 2.     # 回放顶住不动时往上抬升的秒数
SIDE_TURN_RATE_MIN = 3.5  # 侧绕转镜每度最少像素（按 640 宽），方向反了照样拦
OWNER_BOSS_KEEP_M = 120.   # 离地区首领这么近时不照做录制的下降
OWNER_BOSS_LIFT_M = 90.    # 离地区首领这么近时先多爬一次，每只首领每段一次
OWNER_BOSS_LIFT_S = 3.
OWNER_BOSS_PAYBACK_S = 1.5  # 离开首领范围后最多补回的下降秒数
OWNER_WALL_LIFTS = 3       # 同一航点最多抬几次
OWNER_LOST_RESTART_S = 12.  # 回放丢定位这么久才重启定位线程
OWNER_LOST_SECONDS = 40.   # 回放丢定位这么久才按被困处理
LOST_BEAT_S, LOST_BUSY_S = 3., 10.      # 丢着定位时，一拍超过这么久就是画面停住了；这一拍自己放平镜头、原地升过的，按长的算
LOST_FROZE_S = 150.        # 画面停住的时间不算迷路，一次丢定位最多扣这么多，再久照样按被困处理
OWNER_SETTLE_YIELD_DOWN_S = 1.5  # 前方 60 米内有这么长的主人下降，偏高修正让路（交给主人的下降）
OWNER_LOST_LIFT_S = 7.     # 重新定位前先悬停，画面刷新且上次抬升确有回应才可再试
OWNER_REPRESS_S = .3       # 重按前进的松键时间计入首次顶住等待
OWNER_WALL_STILL_S = 6.    # 原地这么久没动就抬升
OWNER_WALL_GAP_S = 4.      # 两次抬升至少隔这么久
OWNER_ON_LINE_M = 40.      # 回放：离主人折线这么近才照主人升降
OWNER_PASS_M = 10.         # 回放：离航点 10 米内算通过（主人 2026-12-11）
OWNER_PASS_AHEAD_M = 30.   # 已越过航点（朝下一个点那侧）且 30 米内也算通过，不绕回来
OWNER_AIR_WALL_M = 60.     # 回放时离目标航点这么近、位置不动这么久，按空气墙处理：算到达、转头去下一个点
OWNER_AIR_WALL_S = 4.
OWNER_FLOOR_M = 18.        # 回放离地低于这个就补升一点（主人 2026-12-11：新芽第 2 段 13–15 米撞树，「可以往上爬升一点点」）
OWNER_FLOOR_TARGET_M = 25.
OWNER_FLOOR_BACK_M = 50.   # 「贴树太低」补升后飞过这么远再降回去（主人 2026-12-11：补升后记得降回去）
OWNER_CLIMB_GAP_M = 15.   # 比主人低这么多就补升
OWNER_CLIMB_MAX_S = 3.
OWNER_CLIMB_GAP_S = 8.
OWNER_VISUAL_FRESH_S = 6.
OWNER_LIFT_LIMIT = 3  # 两次主人爬升之间最多补升几次
OWNER_SIDE_ESCAPES = 2      # 抬升无效后，同一航点最多侧绕几次（左、右各一次）
OWNER_SIDE_BACK_S = 1.25
OWNER_SIDE_ANGLE = 60.
OWNER_SIDE_FORWARD_S = 2.
OWNER_SIDE_ALIGN_S = .3
OWNER_SIDE_PROBE_S = .6
OWNER_SIDE_RECHECK_S = 1.  # 松键后只观测，单次不超过四拍
OWNER_CAL_GAP_M = 350.
OWNER_CAL_LIMIT = 14
OWNER_CAL_OWNER_MAX_M = 30.
OwnerSideSelector = Callable[
    [str, tuple[float, float], float, tuple[float, ...], float], float | None
]
OWNER_CAL_CLIMB_GUARD_M = 400.  # Claude #127：崖壁级长爬升（≥OWNER_CAL_CLIFF_S）前 400 米不校准；200 米时城邦 1 第 114 点（校准在 356 米前）爬不过崖壁被困
OWNER_CAL_CLIMB_GUARD_SHORT_M = 100.  # Claude #121：1.5–3.5 秒的普通长爬升只保护 100 米（#119 实跑城邦 5 仍比旧版高 14 米）
OWNER_CAL_CLIFF_S = 3.5
OWNER_TREE_R_M = 30.
OWNER_TREE_AHEAD_M = 150.
# GPT 119：开阔地补降与录制爬升缩短可分别设为 0 关闭。
OWNER_OPEN_LIMIT = 8
OWNER_DOWNHILL_LIMIT = 6  # 整段累计，录制的短升不重置
OWNER_OPEN_FLOOR_M = 28.
OWNER_OPEN_MARGIN_M = 6.
OWNER_OPEN_TRIGGER_M = 10.
OWNER_OPEN_FRESH_S = 3.
OWNER_OPEN_SPAN_S = 12.
OWNER_OPEN_MAD_M = 12.
OWNER_OPEN_STEP_MIN_S = .5
OWNER_OPEN_STEP_S = 1.5
OWNER_OPEN_GAP_S = 5.
OWNER_OPEN_QUIET_S = 10.
OWNER_OPEN_BEHIND_M = 40.
OWNER_OPEN_REF_AHEAD_M = 80.
OWNER_OPEN_UP_LONG_M = 120.
OWNER_OPEN_UP_NEAR_M = 40.
OWNER_OPEN_UP_BEHIND_M = 60.
OWNER_OPEN_DOWN_M = 40.
OWNER_OPEN_AHEAD_M = 80.
OWNER_OPEN_CLEAR_M = 40.
OWNER_OPEN_RISE_AHEAD_M = 120.
OWNER_OPEN_BACKOFF_M = 300.
OWNER_OPEN_BACKOFF_S = 20.
OWNER_OPEN_BACKOFF_DIST_M = 150.
OWNER_CAL_FALLBACK_M = 18.  # Claude #128：稳定优先。10 米（#121）树下起飞被卡、14 米（#127）新芽 3 第 33 点撞崖顶树冠跳点；18 米（#122/#126）两趟 0 跳点，代价是新芽 2 比主人高约 8–15 米
OWNER_TRIM_MAX_FRAC = .4
OWNER_TRIM_EXCESS_M = 20.
OWNER_TRIM_KEEP_M = 15.
OWNER_REJOIN_M = 60.
OWNER_TOUCH_AFTER = 2       # 「远高于」连降这么多次仍偏高 → 落地重新起飞
OWNER_TOUCH_LIMIT = 10      # 每段最多落地重来几次
OWNER_TOUCH_GAP_S = 40.
OWNER_FAR_M = 60.           # 比该处目标高度高出这么多算「远高于」
OWNER_SETTLE_FAR_STEP_S = 4.
OWNER_SETTLE_FAR_GAP_S = 6.
OWNER_SETTLE_FAR_LIMIT = 12  # 两次主人爬升之间「远高于」最多补降几次
OWNER_SETTLE_LIMIT = 6  # 两次主人爬升之间最多补降几次（读数偏高时防止一路降到地面）
PROBE_RETURN_MARGIN_M = 10.
LEVEL_M = 12.
ROCK_MARGIN_M = 15.
SCAN_REACH_M = 82.
SCAN_WAIT_S = 3.
FLOOR_DECAY_M = 300.
HIT_RADIUS_M = 60.
HIT_MARGIN_M = 40.
TELEPORT_LOOKAHEAD_M = 200.
TELEPORT_CAP_M = 120.
TELEPORT_ROCK_M = 20.
TELEPORT_SPOT_RADIUS_M = 80.
TRUST_MOVE_M = 375.      # 无地形网格时：离触地点水平 375 米内可信（= 原 25 秒 × 15 m/s，但不含原地爬升耗时）
TRUST_MOVE_SECONDS = 38.


PLAIN_TRUST_SECONDS = 60.
PLAIN_TRUST_M = 600.
MOUNTAIN, UNKNOWN_ZONE = -1, 0


@lru_cache(maxsize=3)
def flight_zones(region):
    """按区域缓存山地和四邻接平原连通区。"""
    import cv2
    import numpy as np
    from src.kibo.terrain_hint import highland_score, ZONE_LIMIT
    from apmap.bsm.render import METERS_PER_PIXEL
    if region not in METERS_PER_PIXEL:
        return None
    try:
        score = highland_score(region)
    except (OSError, cv2.error):
        return None
    _, labels = cv2.connectedComponents(np.uint8(score <= -ZONE_LIMIT), connectivity=4)
    labels[score >= ZONE_LIMIT] = MOUNTAIN
    labels.setflags(write=False)
    return labels


def flight_zone(labels, x, y):
    from src.kibo.terrain import STEP
    if labels is None or not all(math.isfinite(v) for v in (x, y)):
        return UNKNOWN_ZONE
    i, j = int(y // STEP), int(x // STEP)
    return int(labels[i, j]) if 0 <= i < labels.shape[0] and 0 <= j < labels.shape[1] else UNKNOWN_ZONE


def mountain_ahead(labels, sample, points):
    import numpy as np
    from src.kibo.terrain import STEP
    if labels is None:
        return False
    cells_x, cells_y = [], []
    for a, b, _, length in TouchProbe.segments(sample, points, 150.):
        steps = math.ceil(length / (STEP / 2))
        cells_x.extend(int((a[0] + (b[0]-a[0])*k/steps) // STEP) for k in range(1, steps+1))
        cells_y.extend(int((a[1] + (b[1]-a[1])*k/steps) // STEP) for k in range(1, steps+1))
    if not cells_x:
        return False
    x, y = np.asarray(cells_x), np.asarray(cells_y)
    inside = (x >= 0) & (y >= 0) & (x < labels.shape[1]) & (y < labels.shape[0])
    return bool(np.any(labels[y[inside], x[inside]] == MOUNTAIN))


CRUISE_BIAS_LIMIT = 30.
CRUISE_BIAS_FULL_HEIGHT = 40.  # 高于限幅值，使低空修正后的高度仍严格随积分递增。


@dataclass
class FlightHeight:
    target: float = 40.
    up: float = 8.
    down: float = 8.
    height: float = 0.
    level: int | None = None
    last_anchor: tuple | None = None
    adjusting: int = 0
    anchor_time: float | None = None
    anchor_streak: int = 0
    grounded: int = 0  # 任务每次确认落地（右下角「起飞」提示）就加一，导航据此知道刚触过地
    # 历史标定用的爬升倍率。巡航按前进状态计速，触地配对用于修正离地估算。
    climb_gain: float = 1.
    visual_high: bool = False  # 视觉测高中位持续 ≥95 米（任务侧设置，触地后清除）
    visual_median: float | None = None  # 近期视觉测高中位（≥6 个读数时任务侧设置）
    visual_epoch: int = 0  # 回放下降后加一，任务侧据此清空旧读数
    visual_recent: tuple | None = None  # (时间, 最近 3 个读数中位)，回放补升用

    canopy: float = 0.
    takeoff_escape: bool = False
    takeoff_blocked: bool = False
    awaiting_takeoff: bool = False
    ground_time: float | None = None
    ground_level: int | None = None

    anchor_level: int | None = None

    ground_continuous: bool = True
    terrain_xy: tuple | None = None
    visual_samples: tuple = ()
    replay_samples: tuple = ()  # 回放升降控制专用，记录导航时钟和未经缩放的离地估计

    last_bad_fix: float = -math.inf
    ground_xy: tuple | None = None
    ground_xy_time: float | None = None
    moved_m: float | None = None

    hint_mark: float | None = None
    calibration_zone: int = UNKNOWN_ZONE
    plains_streak: int = 0
    terrain_invalid: bool = False
    crossed_mountain: bool = False
    same_plain: bool = False
    terrain_climb: bool = False
    bound: HeightBound = field(default_factory=HeightBound)
    # GPT 85：同图水边与陆地的偏差差别很大。只在本轮、同图同类地表的成功触地间传递。
    bias_context: tuple[str, bool] | None = None
    cruise_bias: dict[tuple[str, bool], float] = field(default_factory=dict)

    @property
    def cruise_height(self):
        bias = self.cruise_bias.get(self.bias_context, 0.)
        return self.height + bias * min(1., self.height / CRUISE_BIAS_FULL_HEIGHT)

    def raw_goal(self, desired):
        # GPT 85：反解上式，按实际积分米数算按键时长；触地仍严格为零。
        bias = self.cruise_bias.get(self.bias_context, 0.)
        if desired >= CRUISE_BIAS_FULL_HEIGHT + bias:
            return desired - bias
        return desired / (1. + bias / CRUISE_BIAS_FULL_HEIGHT)

    def learn_cruise_bias(self, context, raw, truth):
        if context is None or not all(math.isfinite(v) and v >= 0 for v in (raw, truth)):
            return
        previous = self.cruise_bias.get(context, 0.)
        # 用起探前的原始积分计算残差，避免把已经加过的修正再学一次。
        updated = .8 * previous + .2 * (truth - raw)
        self.cruise_bias[context] = max(-CRUISE_BIAS_LIMIT, min(CRUISE_BIAS_LIMIT, updated))

    # GPT 86：视觉中位绑定本次触地参照；只比较起探前的读数。
    visual_window: tuple = ()
    visual_ground: float | None = None
    terrain_credit: float = 0.

    def note_visual_height(self, now, meters):
        if self.visual_ground != self.ground_time:
            self.visual_window = ()
        self.visual_ground = self.ground_time
        self.visual_window = (*self.visual_window[-19:], (now, meters))

    def recent_median(self, now, minimum, age):
        if self.visual_ground != self.ground_time:
            return None
        values = [v for t, v in self.visual_window if 0 <= now - t <= age]
        return median(values) if len(values) >= minimum else None

    @staticmethod
    def suspect_touch(truth, visual):
        return (visual is not None and truth - visual >= 65
                and truth > 2 * visual)

    def give_back(self, now):
        # GPT 86：只偿还实际避障爬升，单次最多八米，且须有近期视觉余量。
        visual = self.recent_median(now, 5, 10)
        if visual is None or self.canopy or self.terrain_climb:
            return 0.
        return max(0., min(8., self.terrain_credit, visual - self.target - 20))

    def note_zone(self, region, zone, ahead=False):
        if self.hint_mark != self.ground_time:
            self.hint_mark = self.ground_time
            self.calibration_zone = zone
            self.plains_streak = 0
            self.crossed_mountain = self.terrain_invalid = False
        self.crossed_mountain |= zone == MOUNTAIN
        self.same_plain = (region == "xysg" and zone > 0 and zone == self.calibration_zone
                           and not self.crossed_mountain)
        self.plains_streak = self.plains_streak + 1 if zone > 0 else 0
        self.terrain_climb = zone > 0 and ahead
        if self.calibration_zone == MOUNTAIN and self.plains_streak >= 3 and not self.terrain_invalid:
            self.terrain_invalid = True
            return True
        return False

    def note_position(self, xy, scale):
        """记录离最近一次触地点的水平距离（触地时间一变就以当前位置为新起点）。"""
        if self.ground_time is None or xy is None or not scale:
            return
        if self.ground_xy_time != self.ground_time:
            self.ground_xy, self.ground_xy_time = xy, self.ground_time
        self.moved_m = math.dist(xy, self.ground_xy) * scale
    motion_samples: tuple = ()

    def record_replay_height(self, now, meters, gated):
        # 只用同一段连续飞行的有效观测。拒绝的帧不能给旧中位刷新时间戳。
        self.replay_samples = tuple((t,v) for t,v in self.replay_samples if 0 <= now-t <= 15)
        if gated is None and math.isfinite(meters) and meters > 0:
            self.replay_samples = self.replay_samples[-9:] + ((now, meters),)
        samples = self.replay_samples
        self.visual_recent = None
        self.visual_median = None
        if len(samples) >= 3 and now - samples[-1][0] <= OWNER_VISUAL_FRESH_S:
            self.visual_recent = samples[-1][0], median(v for _,v in samples[-3:])
            if len(samples) >= 6:
                self.visual_median = sorted(v for _,v in samples)[len(samples)//2]

    def record_visual(self, now, meters, confidence, horizon):
        if not confidence >= .5:
            return "置信度低"
        if now - self.last_bad_fix <= 1.5:
            return "近期定位异常"
        if horizon is None or not horizon <= .52:
            return "地平线未知或俯角过浅"
        self.visual_samples = tuple((t, v) for t, v in self.visual_samples if 0 <= now-t <= 6)
        self.visual_samples += ((now, meters * VISUAL_SCALE),)
        return None

    def track_speed(self, now, xy, scale, cruise, straight):
        if not straight or self.ground_level is None:
            self.motion_samples = ()
            return
        self.motion_samples = tuple(p for p in self.motion_samples if 0 < now-p[0] <= 2)
        if self.motion_samples and cruise:
            start, origin = self.motion_samples[0]
            elapsed = now - start
            if elapsed >= 1 and math.dist(origin, xy) * scale / elapsed < .6 * cruise:
                self.ground_continuous = False
        self.motion_samples += ((now, xy),)

    def record_ground_level(self, valid, level):
        self.ground_level = level if valid and level != 255 else None
        self.level = self.ground_level
        self.ground_continuous = valid
        self.terrain_xy = None
        self.motion_samples = ()
        self.visual_samples = ()

    def track_terrain(self, grid, xy):
        if self.terrain_xy is not None:
            for level in grid.crossed_levels(self.terrain_xy, xy):
                self.ground(level)
        self.ground(grid.point(*xy)[0])
        self.terrain_xy = xy

    def observed_height(self, now, valid, level):
        if not valid or self.terrain_invalid:
            return None
        recent = [v for t, v in self.visual_samples if 0 <= now-t <= 6]
        height = self.cruise_height
        if len(recent) >= 4 and median(recent) > max(90., 2*self.height):
            return None
        if self.ground_level is None:
            if (self.ground_time is not None and self.ground_continuous and len(recent) >= 3
                    and max(self.height, height, quantiles(recent, n=4, method="inclusive")[2] + 15) <= 60):
                return height
            lifetime = 25
            if (self.moved_m is not None and self.ground_xy_time == self.ground_time
                    and self.ground_time is not None and 0 <= now - self.ground_time <= (PLAIN_TRUST_SECONDS if self.same_plain else TRUST_MOVE_SECONDS)
                    and self.moved_m <= (PLAIN_TRUST_M if self.same_plain else TRUST_MOVE_M)):
                return height
        elif (self.ground_continuous and (level := level if level != 255 else (self.level if self.level is not None else 255)) != 255
              and level >= self.ground_level - 1):
            # 未知格（崖壁、岩石、建筑边缘）沿用上一个已知层：fls 第 4 段可信状态每过一格 255 就闪断。Claude 2026-12-08
            lifetime = 120
        else:
            return None
        if self.ground_time is not None and 0 <= now-self.ground_time <= lifetime:
            return height
        if (self.last_anchor and self.anchor_time is not None and now-self.anchor_time <= 10
                and level != 255 and level == self.anchor_level):
            return height
        return None

    def correct_marker(self, meters, xy, scale, candidates, level_at):
        # 单个同类地面点才可消除深度歧义；排除高差地形和接近水平的病态解。
        nearby = [(p, dist_px * scale) for p in candidates
                  if (dist_px := math.dist(xy, p)) * scale <= meters + 1]
        if len(nearby) != 1:
            self.last_anchor = None
            return
        point, horizontal = nearby[0]
        level = level_at(*xy)
        if level == 255 or level_at(*point) != level or horizontal >= .95 * meters:
            self.last_anchor = None
            return
        observed = math.sqrt(meters**2 - horizontal**2)
        if self.last_anchor and point == self.last_anchor[0] and abs(observed-self.last_anchor[1]) <= 5:
            import time
            self.anchor_streak += 1
            self.height += max(-3., min(3., .35*(self.raw_goal(observed)-self.height)))
            if self.anchor_streak >= 3 and abs(observed-self.cruise_height) <= 5:
                self.anchor_time = time.monotonic()
                self.anchor_level = level
        else:
            self.anchor_streak = 1
            self.anchor_time = None
        self.last_anchor = point, observed

    def __post_init__(self):
        if not (10 <= self.target <= 55 and all(math.isfinite(v) and v > 0 for v in (self.up, self.down))):
            raise ValueError("巡航高度须为 10–55 米，升降速度须为正数")

    def ground(self, level):
        # 只有未知格（255）才打断连续性；已知层级变化由下面按层修正高度。
        # 原来任何层级变化都判不可信，v4 实跑 581 行只有 20 行可信（Claude 2026-12-08）。
        # 未知格（崖壁/岩石）也不打断：触地参照没变，回到 ±1 层内照样可信；只看当前层与触地层之差。
        # v4c 实跑：越过一道山脊（4–5 层、途经岩格）回到 1 层后整段都不可信。Claude 2026-12-08
        if level != 255:
            if self.level is not None and level < self.level and self.cruise_height >= self.target:
                self.adjusting = -1
            if self.level is not None:
                self.height = max(0., self.height - 3 * (level - self.level))
            self.level = level

    def integrate(self, seconds):
        rate = self.up * self.climb_gain if seconds > 0 else self.down
        self.height = max(0., self.height + seconds * rate)

    def shift(self, metres):
        """直接加减实际走过的米数（速度读数量出来的）。"""
        if math.isfinite(metres):
            self.height = max(0., self.height + metres)

    def learn_touchdown(self, estimate, truth):
        """触地后用下探真值修正爬升倍率；估算太低（刚起飞）不学。返回新倍率。"""
        if estimate >= 15 and truth >= 0 and math.isfinite(truth):
            ratio = max(.5, min(3., truth / estimate))
            self.climb_gain = max(.7, min(3., self.climb_gain * ratio ** .4))
        return self.climb_gain

    floor: float = 0.
    floor_xy: tuple | None = None
    floor_pending: float = 0.
    arrival_hover: float | None = None
    teleport_pending: bool = False
    retry_transfer: bool = False
    hit_floor: float = 0.
    last_rise: int = 0
    desired: float = 0.

    def recovery_floor(self, xy):
        self.floor = max(self.floor, min(DESIRED_CAP_M, self.cruise_height + 20))
        self.floor_xy = xy

    def decay_floor(self, xy, scale, clear):
        if clear and self.floor_xy and math.dist(xy, self.floor_xy) * scale >= FLOOR_DECAY_M:
            self.floor, self.floor_xy, self.hit_floor = 0., None, 0.

    def correction(self, rise=0, rock=False, coverage=False):
        # 近处目标在短前视净空时临时释放保底，经过后仍恢复原保底。
        floor = 0. if coverage else self.floor
        triggered = rise >= 3 or rock
        margin = FLY_WALL_BUDGET_M if triggered else 30 * self.terrain_climb
        desired = min(DESIRED_CAP_M, max(floor, self.target + margin)) + self.canopy
        self.last_rise, self.desired = rise, desired
        error = desired - self.cruise_height
        raw_error = self.raw_goal(desired) - self.height
        if error > (0 if triggered or floor > self.cruise_height else 10) or self.adjusting == 1 and error > .5:
            self.adjusting = 1
            return min(2., raw_error / self.up)
        if not rise and not rock and self.cruise_height > max(self.target + 10, floor + 5) and (error < -5 or self.adjusting == -1 and error < -.5):
            self.adjusting = -1
            return max(-2., raw_error / self.down)
        self.adjusting = 0
        return 0.


def cruise_turn(diff):
    return max(-45., min(45., .55 * diff)) if abs(diff) > 14 else 0.


CRUISE_SPEED_MPS = 8.
# 按住前进时按 Space 实际爬升约为原地标定速率的 1.5 倍（2026-12-09 甲乙对照 8.6–9.0 vs 基线 6.1 下降秒；
# 218 次跑图触地：起飞后几秒内就比积分高 30–45 米且之后不再增长）。起飞爬升改为原地悬停爬升，巡航中的
# 带前进爬升按此倍率记账。Claude 2026-12-10（Gemini/GPT 评审一致认为前进中爬升更快是首要原因）
FORWARD_CLIMB_GAIN = 1.5
FLY_WALL_BUDGET_M = 35.
# 按下 Ctrl 后约 0.9 秒才开始明显下降（原地标定截距 1.2–1.4 秒含触地识别延迟）。巡航修正原来每次只按 ≤0.5 秒，
# 实际几乎没降，积分却扣 4 米——爬升记满、下降记空，越飞越高（2026-12-10 fls：空格 220 次 vs Ctrl 194 次，
# 无地形爬升时实测仍比估算高 30 米）。巡航下降改为一次按 需要时长+滞后，只记滞后之后的部分。Claude
DESCENT_LAG = .9


class ForwardEfficiency:
    """直飞时用最近一秒的净前移量判阻，速度参照只保留本段近 20 秒。"""
    def __init__(self):
        self.positions = deque()
        self.speeds = deque()
        self.low_since = self.eta = self.ground_speed = None
        self.nominal = CRUISE_SPEED_MPS

    def observe(self, now, state, straight, intent=None):
        while self.speeds and now - self.speeds[0][0] > 20:
            self.speeds.popleft()
        self.nominal = median(v for _, v in self.speeds) if self.speeds else CRUISE_SPEED_MPS
        self.eta = self.ground_speed = None
        if not straight or (self.positions and not 0 < now - self.positions[-1][0] <= 1.5):
            self.positions.clear()
            self.low_since = None
        if not straight:
            return False
        self.positions.append((now, state.x, state.y))
        start = now - 1.
        while len(self.positions) >= 2 and self.positions[1][0] <= start:
            self.positions.popleft()
        t, x, y = self.positions[0]
        if t > start:
            return False
        # 定位和纠偏间隔都不固定，插值得到恰好一秒前的位置。
        end, u, v = self.positions[1]
        frac = (start-t) / (end-t)
        dx = (state.x - (x + frac*(u-x))) * state.m_per_px
        dy = (state.y - (y + frac*(v-y))) * state.m_per_px
        self.ground_speed = math.hypot(dx, dy)
        h = math.radians(state.heading if intent is None else intent)
        self.eta = (dx*math.sin(h) - dy*math.cos(h)) / max(self.nominal, 1e-3)
        if self.eta < .35:
            if self.low_since is None:
                self.low_since = now
            return now - self.low_since >= 1.
        self.low_since = None
        # 可疑受阻样本不拿来降低巡航基准，否则停住时分母也会降为零。
        self.speeds.append((now, self.ground_speed))
        return False


class PitchDriftWatchdog:
    """连续慢速四秒后排队，在下一个仍安全的巡航 tick 悬停放平。"""
    def __init__(self):
        self.since = self.reference = None
        self.pending = False
        self.last_level = -math.inf

    def update(self, now, speed, nominal, safe):
        if safe and speed is not None and now - self.last_level >= 30:
            if self.pending:
                self.pending = False
                self.since = self.reference = None
                self.last_level = now
                return "level"
            # 固定可疑区间起点的基准，慢速样本不能在四秒内把中位数也拉低。
            if speed < .94 * (self.reference if self.since is not None else nominal):
                if self.since is None:
                    self.since, self.reference = now, nominal
                elif now - self.since >= 4:
                    self.pending = True
                    return "pending"
                return
        self.pending = False
        self.since = self.reference = None


@dataclass(frozen=True)
class TabooZone:
    xy: tuple
    expires: float
    detour_m: float


class TabooZones:
    radius_m = 25.

    def __init__(self):
        self.zones = []

    def active(self, now):
        self.zones = [z for z in self.zones if now < z.expires]
        return self.zones

    def mark(self, now, xy, scale):
        overlaps = [z.detour_m for z in self.active(now)
                    if math.dist(xy, z.xy)*scale <= self.radius_m]
        radius = min(120., 1.6*max(overlaps)) if overlaps else 35.
        self.zones.append(TabooZone(xy, now+60., radius))
        return radius

    def choose(self, now, stuck, back, goal, scale, radius, allowed, water):
        from src.kibo.no_go import projection
        dx, dy = goal[0]-back[0], goal[1]-back[1]
        length = math.hypot(dx, dy)
        if not length:
            return None
        zones = self.active(now)
        def clear(a, b, exiting=False):
            for z in zones:
                if exiting and math.dist(a, z.xy)*scale <= self.radius_m:
                    if math.dist(b, z.xy)*scale <= self.radius_m:
                        return False
                    continue  # 退回点通常还在圈内，允许出圈
                if math.dist(z.xy, projection(z.xy, a, b))*scale <= self.radius_m:
                    return False
            return allowed(a, b)

        choices = []
        for sign, side in ((1, "左"), (-1, "右")):
            offset = sign*radius / (length*scale)
            xy = stuck[0]+dy*offset, stuck[1]-dx*offset
            if clear(back, xy, exiting=True) and clear(xy, goal):
                choices.append((xy, side))
        return min(choices, key=lambda choice: bool(water(*choice[0])), default=None)


def detour_edge(region, scale, by_land=False):
    from src.kibo.boundary import inside
    from src.kibo.no_go import zones
    from src.kibo.planner import safe_edge
    areas = zones(region, scale, by_land)
    return lambda a, b: safe_edge(a, b, lambda x, y: inside(region, x, y, scale), scale, (), areas)


def climb_view(frame):
    import cv2
    if frame is not None and frame.size:
        small = cv2.resize(frame, (240, 135), interpolation=cv2.INTER_AREA)
        return cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small


def rose_in_place(before, after):
    """悬停爬升时，两侧世界背景应一起下移；无纹理或只看到局部动画时放弃加高。"""
    import cv2
    import numpy as np
    if before is None or after is None:
        return False
    for left in (36, 144):
        a = before[42:88, left:left+60].astype(np.float32)
        b = after[42:88, left:left+60].astype(np.float32)
        (dx, dy), confidence = cv2.phaseCorrelate(a, b)
        if not (confidence >= .35 and .6 < dy < 20 and abs(dx) < dy):
            return False
    return True


TAKEOFF_VERIFY = False  # 见 Navigator 起飞处说明


def _project(path, cum, xy, lo=0, hi=None):
    """点投影到折线上的累计长度（像素）；只在 [lo, hi) 段里找最近的。返回 (s, 距离, 段号)。"""
    best = (math.inf, 0., 0)
    hi = len(path) - 1 if hi is None else min(hi, len(path) - 1)
    for k in range(max(0, lo), max(hi, 1) if len(path) > 1 else 1):
        if len(path) == 1:
            return 0., math.dist(path[0], xy), 0
        (x1, y1), (x2, y2) = path[k], path[k + 1]
        dx, dy = x2 - x1, y2 - y1
        size = dx * dx + dy * dy
        t = min(1., max(0., ((xy[0] - x1) * dx + (xy[1] - y1) * dy) / size)) if size else 0.
        d = math.hypot(x1 + t * dx - xy[0], y1 + t * dy - xy[1])
        if d < best[0]:
            best = (d, cum[k] + t * math.sqrt(size), k)
    return best[1], best[0], best[2]


def load_obstacles(path, *, strict_io=False):
    """忽略损坏的文件或条目。内置数据没有 count，本地计数只统计本机事件。"""
    try:
        rows = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return []
    except OSError:
        if strict_io:
            raise
        return []
    except (ValueError, RecursionError):
        return []
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)
            and isinstance(row.get("region"), str) and row["region"]
            and all(type(row.get(k)) in (int, float) and 0 <= row[k] < 1e7 for k in ("x", "y"))
            and isinstance(row.get("reason"), str)
            and type(row.get("count", 0)) is int and 0 <= row.get("count", 0) < 2**63]


def _bundled_obstacles(path):
    rows = load_obstacles(path)
    # 资源漏打包、损坏或只剩部分行时，至少保住 137 的两棵大树。
    trees = {("xysg", 4236, 5178), ("fls", 3930, 2088)}
    missing = trees - {(p["region"], p["x"], p["y"]) for p in rows if p["reason"] == "大树"}
    if missing:
        logging.getLogger(__name__).warning("内置障碍表 %s 缺失、不可读或不完整，使用内置大树坐标兜底", path)
        rows.extend(dict(region=region, x=x, y=y, reason="大树") for region, x, y in sorted(missing))
    return rows


BUNDLED_OBSTACLES = _bundled_obstacles(Path(__file__).resolve().parents[2] / "assets/route_obstacles.json")
# 保留 #126 的大树定距校准窗口，其他保护统一走障碍前瞻。
OWNER_TREE_SPOTS = {region: tuple((p["x"], p["y"]) for p in BUNDLED_OBSTACLES
                                  if p["region"] == region and p["reason"] == "大树")
                    for region in {p["region"] for p in BUNDLED_OBSTACLES}}
OBSTACLE_MERGE_M = 30.
OBSTACLE_CLEAR_M = 15.
OBSTACLE_RECOVERY_S = 6.


def obstacle_projection(path, cum, index, xy, scale):
    """与回放里程用同一局部窗口，避免折返处吸到远处的另一段。"""
    s, distance, i = _project(path, cum, xy, index - 2, index + 2)
    x, y = path[i]
    if i + 1 < len(path):
        u, v = path[i+1]
        t = (s - cum[i]) / (cum[i+1] - cum[i] or 1.)
        x, y = x + t * (u - x), y + t * (v - y)
    return x, y, distance * scale


def merge_obstacles(rows, event, scale):
    """只在同一路段内匹配最近锚点。同一趟的重复接触不增加计数。"""
    def distance(p):
        return math.hypot(event["x"] - p["x"], event["y"] - p["y"]) * scale

    nearby = (p for p in rows if p["region"] == event["region"] and p["segment"] == event["segment"])
    anchor = min(nearby, key=distance, default=None)
    if anchor is None or distance(anchor) > OBSTACLE_MERGE_M:
        return [*rows, event]
    if event["runs"][0] in anchor["runs"]:
        return rows
    # 锚点和它到录制折线的偏移配套保留，避免多次合并后位置漂移。
    merged = dict(anchor, time=event["time"], count=anchor["count"] + 1,
                  runs=[anchor["runs"][-1], event["runs"][0]])
    return [p for p in rows if p is not anchor] + [merged]


def obstacle_passes(path, cum, spots, scale):
    """每次进入航线走廊取最近投影，折返再次经过也能触发。"""
    for x, y in spots:
        best = None
        for i in range(max(1, len(path) - 1)):
            s, d, _ = _project(path, cum, (x, y), i, i + 1)
            if best is not None and math.dist(path[i], (x, y)) * scale > OWNER_ON_LINE_M:
                yield best[1], x, y
                best = None
            if d * scale <= OWNER_ON_LINE_M:
                if best is None or d < best[0]:
                    best = (d, s)
        if best is not None:
            yield best[1], x, y


def _latest_replay_height(samples, now):
    """使用最后一个有效实测值，不能用窗口中位数掩盖刚出现的近地读数。"""
    latest = max(((t, i, v) for i, (t, v) in enumerate(samples)
                  if 0 <= now - t <= OWNER_OPEN_FRESH_S and math.isfinite(v) and v > 0),
                 default=None)
    return latest[2] if latest else None


def floor_return_unsafe(samples, now, *, require_reading=False):
    latest = _latest_replay_height(samples, now)
    return require_reading if latest is None else latest < OWNER_FLOOR_M


def obstacle_scene_updates(frames):
    """仅为写入记忆筛掉冻结与局部动画。不能据此证明游戏位置已刷新。"""
    if len(frames) != FROZEN_FRAMES or any(f is None for f in frames):
        return False
    # minimap_cloud.thumbnail 的世界背景带，避开小地图、角标和坐骑。
    for a, b in zip(frames, list(frames)[1:]):
        changed = a[4:12, 16:54] != b[4:12, 16:54]
        if sum(changed[:, i:i+8].any() for i in range(0, 38, 8)) < 3:
            return False
    return True


def _map_thumb(frame):
    if frame is None or not frame.size:
        return None
    from apmap.bsm.calibrate import prior_circle
    from src.kibo.minimap_cloud import thumbnail
    h, w = frame.shape[:2]
    x, y, r = map(int, prior_circle(w, h)[:3])
    r = max(1, int(r * .65))
    return thumbnail(frame[max(0,y-r):y+r, max(0,x-r):x+r])


def _map_static(frames):
    import cv2
    import numpy as np
    # 先保留整图判据。中央图标闪动时，再核对有足够纹理的外围地形；
    # 两个相邻帧对都要通过，大片变化或缺少纹理时不放宽。
    if len(frames) != 3 or any(f is None for f in frames):
        return False
    ring = None
    first, middle, last = frames
    for a, b in ((first, middle), (middle, last), (first, last)):
        if a.shape != b.shape:
            return False
        delta = cv2.absdiff(a, b)
        diff = delta.mean()
        if diff <= 2:
            continue
        if diff > 4:
            return False
        if ring is None:
            h, w = a.shape[:2]
            y, x = np.ogrid[:h, :w]
            radius2 = ((2*x+1-w)/w)**2 + ((2*y+1-h)/h)**2
            ring = (radius2 > .25) & (radius2 < 1)
        outer = delta[ring]
        if not outer.size or a[ring].std() < 12 or outer.mean() > 2 or (outer > 12).mean() > .025:
            return False
    return True


def turn_background(frame):
    """原地转镜核对。只取两侧背景，排除小地图、角色和界面边缘。"""
    import cv2
    import numpy as np
    if frame is None or not frame.size:
        return None
    small = cv2.resize(frame, (640, 360), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
    mask = np.zeros_like(gray)
    mask[108:265, 56:258] = mask[108:265, 382:584] = 255
    points, desc = cv2.SIFT_create(contrastThreshold=.025).detectAndCompute(gray, mask)
    if desc is None or len(points) < 24:
        return None
    return np.asarray([p.pt for p in points]), desc


def _turn_pairs(first, second):
    """双向匹配并按像素去重，返回转前位置和对应位移。"""
    import cv2
    import numpy as np
    if first is None or second is None:
        return None
    p, a = first
    q, b = second
    def pairs(x, y):
        return {u.queryIdx: u.trainIdx for u, v in cv2.BFMatcher().knnMatch(x, y, k=2)
                if u.distance < .72 * v.distance}
    back = pairs(b, a)
    unique = {tuple(p[i].round()): (i, j) for i, j in pairs(a, b).items() if back.get(j) == i}
    if len(unique) < 20:
        return None
    i, j = np.array(list(unique.values())).T
    return p[i], q[j] - p[i]


def _spread_landmarks(points):
    import numpy as np
    return len(points) >= 7 and np.ptp(points[:, 1]) >= 45 and np.ptp(points[:, 0]) >= 45


def _same_side_landmarks(first, last):
    """大角度转镜后两侧仍有成片地标留在原处，不能只凭明暗变化短探。"""
    import numpy as np
    pairs = _turn_pairs(first, last)
    if pairs is None:
        return False
    points, delta = pairs
    near = points[np.linalg.norm(delta, axis=1) <= 20]
    return _spread_landmarks(near[near[:, 0] < 320]) and _spread_landmarks(near[near[:, 0] > 320])


def turn_response(first, second, *, veto=None, diagnostic=None):
    """返回 640 宽画面上的背景水平移动像素。左右证据不一致时不推断转向。"""
    import numpy as np
    def missing(reason):
        if diagnostic is not None:
            diagnostic["missing"] = reason
        return None

    pairs = _turn_pairs(first, second)
    if pairs is None:
        return missing("缺背景特征" if first is None or second is None else "双向匹配不足")
    origins, delta = pairs
    if diagnostic is not None:
        diagnostic["matches"] = len(origins)
    # 同步平移的两块前景也可能满足左右同向。若单个平移向量在 640 宽画面上
    # 就能解释至少一半的对应点（误差不足 1 像素），拒绝以此为依据向前短探。
    residual = np.linalg.norm(delta - np.median(delta, axis=0), axis=1)
    if np.median(residual) < 1.:
        if veto is not None and np.linalg.norm(np.median(delta, axis=0)) >= 3:
            veto.append("刚性平移")
        return missing("刚性平移或静止")
    shifts = []
    for label, side in (("左", origins[:, 0] < 320), ("右", origins[:, 0] > 320)):
        points, moves = origins[side], delta[side]
        if not _spread_landmarks(points):
            return missing(label + "侧地标不足或过密")
        dx, dy = np.median(moves, axis=0)
        if diagnostic is not None:
            diagnostic[label] = [float(dx), float(dy)]
        if abs(dy) > .28 * abs(dx) or np.median(abs(moves[:, 0] - dx)) > .25 * abs(dx):
            return missing(label + "侧垂直偏移或离散过大")
        shifts.append(float(dx))
    left, right = shifts
    if left * right <= 0 or abs(left - right) > .55 * max(abs(left), abs(right)):
        if veto is not None and min(abs(left), abs(right)) >= 3:
            veto.append("双侧不符")
        return missing("双侧不符")
    return (left + right) / 2


def _side_bands(frame):
    """避开小地图、角色和边缘界面，每侧分三个背景带。"""
    import cv2
    import numpy as np
    if not isinstance(frame, np.ndarray) or not frame.size:
        return None
    small = cv2.resize(frame, (80, 45), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
    return np.stack([gray[14:32, x:x+22] for x in (8, 50)]).astype(np.float32).reshape(2, 3, -1)


def _side_view_changed(before, after):
    """否决仍对着原景、单侧动画或统一曝光变化。不能由此测转角或证明净空。"""
    import numpy as np
    if before is None or after is None:
        return False
    delta = after - before
    delta -= np.median(delta, axis=2, keepdims=True)
    changed = np.median(abs(delta), axis=2) >= 4
    return bool((changed.sum(axis=1) >= 2).all()
                and (before.std(axis=(1, 2)) >= 6).all() and (after.std(axis=(1, 2)) >= 6).all())


def _back_terrain(frame):
    """取小地图地形作相对运动旁证，不依赖定位器是否已经重获。"""
    import cv2
    import numpy as np
    from apmap.bsm.calibrate import prior_circle
    from apmap.bsm.locator import RADIUS
    if not isinstance(frame, np.ndarray) or not frame.size:
        return None
    h, w = frame.shape[:2]
    x, y, radius = prior_circle(w, h)
    ratio = radius / RADIUS
    transform = np.float32([[ratio, 0, x-radius], [0, ratio, y-radius]])
    tile = cv2.warpAffine(frame, transform, (2*RADIUS, 2*RADIUS),
                          flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
    gray = cv2.cvtColor(tile, cv2.COLOR_BGR2GRAY) if tile.ndim == 3 else tile
    gray = gray.astype(np.float32)
    return cv2.GaussianBlur(gray, (0, 0), 2) - cv2.GaussianBlur(gray, (0, 0), 9)


def _back_shift(before, after):
    """归一化小地图像素。人物位移与地形平移相反，至少两个不同象限独立同意。"""
    import cv2
    import numpy as np
    if before is None or after is None:
        return None
    y, x = np.indices(before.shape) - len(before)//2
    ring = (x*x + y*y >= 42**2) & (x*x + y*y <= 86**2)
    margin = 24  # 搜索后仍避开中心箭头与圆环
    inner = np.s_[margin:-margin, margin:-margin]
    votes = []
    for half in (x < 0, x >= 0):
        for part in (y < 0, y >= 0):
            mask = ring & half & part
            if before[mask].std() < 3:
                continue
            scores = cv2.matchTemplate(after, before[inner], cv2.TM_CCORR_NORMED,
                                       mask=mask[inner].astype(np.uint8))
            if not np.isfinite(scores).all():
                continue
            _, score, _, (u, v) = cv2.minMaxLoc(scores)
            shift = margin-u, margin-v
            if (score >= .85 and score - scores[margin, margin] >= .15
                    and max(abs(n) for n in shift) < margin and math.hypot(*shift) >= 3):
                votes.append(shift)
    if len(votes) < 2 or any(math.dist(a, b) > 3 for a in votes for b in votes):
        return None
    return tuple(median(axis) for axis in zip(*votes))


def _side_age(pose):
    """定位帧相对查询时刻的年龄。旧来源没有帧时刻，不能用来补证。"""
    stamp = getattr(pose, "fix_at", None)
    if stamp is None:
        return None
    query = getattr(pose, "t", None)
    if (type(stamp) not in (float, int) or type(query) not in (float, int)
            or not math.isfinite(query) or not 0 < stamp <= query):
        return math.inf
    return query - stamp


def _side_position(pose, region):
    if (not pose.located or pose.region != region or getattr(pose, "mounted", None) is not True
            or getattr(pose, "provisional", False)
            or not math.isfinite(pose.x) or not math.isfinite(pose.y)):
        return False
    age = _side_age(pose)
    return age is None or age <= 1.5


def _side_advanced(previous, current):
    """无时间戳的旧来源沿用原判定。同一尝试中不能从有时间戳退化为无时间戳。"""
    stamp = getattr(previous, "fix_at", None)
    newer = getattr(current, "fix_at", None)
    return stamp is None or (newer is not None and newer > stamp and current.t >= previous.t)


def _back_confirmed(origin, first, second, scale, *, side=False, shift=None):
    """普通短退依赖重获的箭头。侧绕有退前参照，机体可能随 S 掉头。"""
    from src.kibo.boundary import inside
    for p in (first, second):
        if (not p.located or p.region != origin.region or p.mounted is not True
                or not 1 <= distance_m(origin.x, origin.y, p.x, p.y, scale) <= 24
                or not inside(p.region, p.x, p.y, scale)):
            return False
    if distance_m(first.x, first.y, second.x, second.y, scale) > 2:
        return False

    if side and (origin.heading is None or not math.isfinite(origin.heading)):
        return False
    visual = side and shift is not None
    if visual and abs(angle_diff(bearing(*shift, 0, 0), origin.heading)) > 50:
        return False
    for p in (first, second):
        direction = bearing(p.x, p.y, origin.x, origin.y)
        if side and abs(angle_diff(direction, origin.heading)) > (60 if visual else 50):
            return False
        if visual:
            # 两端各取整到 2 像素网格，每轴累计误差最多 2。另留一格画面误差
            # 和小地图比例浮动（标称 1.74），仍拒绝单格抖动与不同方向的平移。
            delta = p.x-origin.x, p.y-origin.y
            if math.hypot(*delta) <= 2*math.sqrt(2) or any(
                    abs(d - 1.74*s) > 2 + 1.74 + .25*abs(s) for d, s in zip(delta, shift)):
                return False
        else:
            if p.heading is None or not math.isfinite(p.heading):
                return False
            gap = abs(angle_diff(direction, p.heading))
            if gap > 50 and not (side and gap >= 130):
                return False
    return visual or abs(angle_diff(first.heading, second.heading)) <= 15


def _recorded_line(route):
    """(原线, 原线里程, 现线里程)。开飞前绕开山体会挪航点（waypoint.origin 记着原位置）：
    录制的动作和读数要投影到主人飞过的原线上，再按「第几段、走了几成」搬到现线（审查 2026-12-21）。"""
    path = [tuple(getattr(w, "origin", None) or (w.x, w.y)) for w in route.waypoints]
    now = [(w.x, w.y) for w in route.waypoints]
    cum, moved = [0.], [0.]
    for a, b in zip(path, path[1:]):
        cum.append(cum[-1] + math.dist(a, b))
    for a, b in zip(now, now[1:]):
        moved.append(moved[-1] + math.dist(a, b))
    return path, cum, moved


def _to_moved(s, k, cum, moved):
    """原线里程 s（落在第 k 段）换算成现线里程。"""
    if len(cum) < 2 or cum == moved:
        return s
    k = max(0, min(k, len(cum) - 2))
    length = cum[k + 1] - cum[k]
    t = (s - cum[k]) / length if length > 0 else 0.
    return moved[k] + max(0., min(1., t)) * (moved[k + 1] - moved[k])


def owner_actions_for(route, near_px=150.):
    """录制动作按「沿路线飞过的距离」排好：每个动作投影到本段折线上得到里程 _s。
    传送切开的分段只保留靠近本段的动作（约 40 米内），保持录制顺序且里程不倒退。"""
    actions = list(getattr(route, "actions", None) or [])
    if not actions or not route.waypoints:
        return []
    path, cum, moved = _recorded_line(route)
    out, last_k, last_s = [], 0, 0.
    for source_index, a in enumerate(actions):
        xy = float(a["x"]), float(a["y"])
        s, d, k = _project(path, cum, xy, last_k)
        s = _to_moved(s, k, cum, moved)
        # 爬升放宽到 2 倍：去掉云里航点后线被拉直，弗利斯第 5 段有 3 次爬升离线 46–68 米被丢，下降却都留着（净下降多 2 秒）
        if d > (2 * near_px if a.get("key") == "up" else near_px):
            continue
        s = max(s, last_s)
        out.append({**a, "_s": s, "_source": source_index})
        last_k, last_s = k, s
    return out


def owner_heights_for(route, near_px=150.):
    """主人离地读数投影到本段折线：[(里程, 米)]，按里程排序。"""
    readings = list(getattr(route, "heights", None) or [])
    if not readings or len(route.waypoints) < 2:
        return []
    path, cum, moved = _recorded_line(route)
    out = []
    for r in readings:
        s, d, k = _project(path, cum, (float(r["x"]), float(r["y"])))
        if d <= near_px and math.isfinite(float(r["m"])):
            out.append((_to_moved(s, k, cum, moved), float(r["m"])))
    return sorted(out)


def owner_height_at(heights, progress, scale, behind_m=25., ahead_m=35.):
    """当前里程附近（后 25 米到前 35 米）主人离地读数的中位；少于 3 个读数返回 None（单个读数噪声大，审查 2026-12-10）。"""
    lo, hi = progress - behind_m / scale, progress + ahead_m / scale
    near = sorted(m for s, m in heights if lo <= s <= hi)
    if len(near) < 3:
        return None
    return near[len(near) // 2]


def owner_open_low(samples, now, target):
    """返回达标组最低测高及拒绝原因。样本按测高时间递增。"""
    values = [v for t, v in samples if 0 <= now - t <= OWNER_OPEN_SPAN_S]
    if len(values) < 3:
        return None, "样本不足"
    if now - samples[-1][0] > OWNER_OPEN_FRESH_S:
        return None, "读数过期"
    threshold = target + OWNER_OPEN_TRIGGER_M
    high = [v for v in values if v >= threshold]
    if values[-1] < threshold or len(high) * 3 < len(values) * 2:
        return None, "偏高读数不足"
    # 把保护窗锚定到最新测高。停更时不能靠等待让一个矛盾低值自动失效。
    latest = samples[-1][0]
    if any(0 <= latest-t <= 3. and v < target for t,v in samples):
        return None, "近期测高低于目标"
    center = median(values)
    # 容许历史孤立异常，但最新一帧突然冲高时等下一次确认。
    if (median(abs(v - center) for v in values) > OWNER_OPEN_MAD_M
            or values[-1] > center + 2 * OWNER_OPEN_MAD_M):
        return None, "读数离散"
    return min(high), None


def owner_height_max(heights, progress, scale, behind_m=OWNER_OPEN_BEHIND_M, ahead_m=OWNER_OPEN_REF_AHEAD_M):
    """GPT 119：附近即使只有一个高读数，也保留其净空。"""
    lo, hi = progress - behind_m / scale, progress + ahead_m / scale
    return max((m for s, m in heights if lo <= s <= hi), default=None)


class Navigator(ExactFollow):
    """注入定位、输入和时钟。沿用箭头和位移纠偏，以已知镜头补偿机体滞后。"""

    def __init__(self, state, turn, forward, recover, sleep, clock, log, tick=0.7, arrive_m=None,
                 *, climb=None, reverse=None, mount=None, takeoff=2.0, sensitivity=.35, on_tick=None,
                 on_frozen=None, terrain=None, avoidance=True, flight=None, descend=None, marker=None, status=lambda msg: None, route_event=lambda *args: None, wall_sample=None, leave_city=None,
                 vmg_enabled=False, taboo_enabled=False, over_water=lambda *args: False,
                 record_flight=None, straight_controls=None, pitch_relevel=None,
                 owner_side_selector: OwnerSideSelector | None = None):
        self.vmg_enabled, self.taboo_enabled = vmg_enabled, taboo_enabled
        self.vmg, self.taboo, self.speeds, self.owner_replay = None, None, [], False           # 开飞才填。没经过 run 自己飞的（传送进山洞的走廊）也会来记账，得先有
        self.over_water, self.record_flight = over_water, record_flight
        self.straight_controls = straight_controls
        self.pitch_relevel = pitch_relevel
        if owner_side_selector is not None and not callable(owner_side_selector):
            raise ValueError("侧绕方向回调必须可调用或为 None")
        self.owner_side_selector = owner_side_selector
        self.pitch_watch = PitchDriftWatchdog() if pitch_relevel else None
        self.drawn_allowed = None
        self.avoidance = avoidance
        self.marker = marker
        self.flight, self.descend, self.status = flight, descend, status
        self.stand = lambda key="": None  # 停在原地等的每一拍说一声在等什么（standing.WHY），又飞起来了传空的
        self.initial_denial = False
        self.leave_city = leave_city
        self.wall_sample = wall_sample
        self.route_event = route_event
        self.terrain = terrain
        self.lookahead = terrain
        self.last_climb_end = -math.inf
        self.cruise_camera = None
        self.restore_pitch = None  # 短暂丢定位后从刚校准的水平视角恢复低头
        self.camera_flat = None  # 回放低头时：丢定位滑行前放平（按不到主人按键，低头会一路下沉）
        self.camera_due = 0.
        self.frame = self.observe = self.cloud = self.forward_held = None
        self.was_blind = None  # 刚才是不是有好几秒拿不到画面（那时已经松开前进了）
        self.on_skip = None
        self.on_tick = on_tick
        self.scan_near = lambda state: False
        self.cruise_descend = None
        self.arrival_floor = None
        self.remaining_index = 0
        self.owner_segment_offset = 0
        self._hit_spots = {}
        self.cloud_hold_until = -math.inf
        self.cloud_seconds = 0.
        self.cloud_last_tick = None
        self.scan_ahead = lambda state, points, lead: False
        self.last_climb_m = 0.
        self.last_restart = -math.inf
        self.recent_route_detail = None
        self.on_frozen = on_frozen  # 定位结果卡住不动时调用（请地图服务重启定位）
        self.ground_until = 0.0  # 上不了坐骑时先步行到此刻
        self.climb = climb
        self.reverse = reverse
        self.mount = mount
        self.takeoff = takeoff
        self.sensitivity = sensitivity
        if not 0 < sensitivity <= 1 or not 0 <= takeoff < float("inf"):
            raise ValueError("受阻灵敏度需大于 0 且不超过 1，起飞爬升时长需为非负有限数")
        self.tick = tick  # 每次纠偏间隔（秒）；空中骑乘速度快，用更短的间隔
        self.arrive_m = arrive_m  # 覆盖路线文件里的到点半径（米）
        self.state = state
        self.direction = MotionDirection()
        self.pixels_per_degree = None
        self.turn = turn
        self.forward = forward
        self.recover = recover
        self.sleep = sleep
        self.clock = clock
        self.log = log
        # 定期触地校准（2026-12-08）：估计高度靠地形层级推算，谷地/湖面上空会严重偏低于真实高度
        # （主人反馈「飞的太高」）。每隔 probe_period 秒按住下降直到落地提示，落地后任务自动起飞并把高度归零。
        self.touch_probe = None
        self.owner_touch = None  # 回放：持续偏高时落地重新起飞（任务侧提供，返回是否做了）
        self.probe_period = 0.
        self.probe_max = 30.

    def walk(self, route, laps=1, visit=lambda state: False, progress=lambda lap, index: None,
             teleported=False):
        if not route.waypoints:
            raise ValueError("路线没有途径点")
        if ((self.direction.region is not None and self.direction.region != route.region)
                or (teleported and self.direction.offset is None and not self.direction.mount_seed)):
            self.direction.reset(route.region)
        else:
            self.direction.interrupt()
            self.direction.region = route.region
            # observe 可能已把本次上坐骑的偏移并入 yaw，仍须保留本段首次纠偏。
            self.direction.turned = self.direction.mount_seed and self.direction.yaw is not None
            self.direction.mount_seed = False
        if teleported:
            self._hit_spots = dict.fromkeys(self._hit_spots, True)
            self.cloud_hold_until = -math.inf
            self.cloud_seconds = 0.
            self.climb_budget.clear()
        self.climb_grace = -math.inf
        # 有录制升降操作的路线：高度完全按主人的按键回放，自动测高/下探/地形爬升都关掉。
        self.owner_replay = bool(route.actions) or bool(getattr(route, "replay", False))  # GPT：续跑切片可能没有按键，仍需沿用原路线的回放导航。
        self.owner_rejoining = False
        self.owner_rejoin_goal = OWNER_HIGH_M
        self._owner_floor_reset()  # 换段、重试切片：高度估计和地形剖面都作废
        self.owner_motion = None
        self._start_owner_actions(route)
        self.owner_lost_debt = 0.
        self.owner_debt_time = None
        self.owner_repay_at = None
        self.owner_heights = owner_heights_for(route) if self.owner_replay else []
        self.owner_index = 0
        self.owner_debt_pause = None
        self.owner_floor_back = None
        self._floor_waiting = False
        self.owner_route, self.owner_path, self.owner_cum, self.owner_progress = route, None, None, 0.
        self._boss_lifted = set()
        self._boss_debt = 0.
        self._obstacle_passes = None
        self.owner_short_drop_at = None
        self.owner_ridge_drop_at = None
        self.owner_downhill_count = 0
        self.owner_open_count = self.owner_trims = 0
        self.owner_open_t = self.owner_open_block_s = self.owner_cal_quiet_logged_s = -math.inf
        self.owner_open_s = self._owner_open_mask = None
        # 断点切片从零计里程，但原段开头的爬升不会再执行。
        self.owner_retry_start = bool(self.owner_replay and self.flight and self.flight.retry_transfer)
        self.first_arrival_fix = None
        self.drop_used = False
        if self.flight:
            self.flight.level = self.flight.last_anchor = self.flight.anchor_time = None
        self.trail = deque(maxlen=32)
        self.denied = None
        self.ground_until = 0.
        self.last_route_position = None
        # 每段重新开始：上一段留下的比例尺会让「丢定位就抬升」在本段还没定位过时触发，爬升记事件用到空坐标而报错
        self.owner_scale = None
        self.owner_wall_lifts = self._wall_budget = (None, 0)
        self._obstacle_unsafe_t = -math.inf
        self.owner_side_escapes = (None, 0)
        self.owner_touches = self.owner_far_settles = 0
        self.owner_takeoff_s = None
        self.owner_cal_s = self.owner_cal_retry_s = 0.
        self.owner_cal_count = 0
        self.owner_guard_logged = None
        self.owner_cal_goal = None
        self.owner_cal_unsafe_t = -math.inf
        self.terrain_ready = self.descent_ready = -math.inf
        self.terrain_anchor = None
        self.probe_start = None
        self.last_ground = self.clock()
        self.ground_seen = self.flight.grounded if self.flight else 0
        self.hints = []
        self.speeds = []
        self.unmounted_since = None
        self.takeoff_pending = self.climb is not None and not self.initial_denial
        first = not teleported
        try:
            for lap in range(laps):
                self.lap = lap
                self.vmg = ForwardEfficiency() if self.vmg_enabled or self.pitch_watch else None
                self.taboo = TabooZones() if self.taboo_enabled else None
                self.used_hints = set()
                self.drawn_track = FlownTrack() if route.source == "drawn" else None
                self.on_stroke = False
                previous_skip = False
                index = 0
                while index < len(route.waypoints):
                    point = route.waypoints[index]
                    progress(lap, index)
                    following = route.waypoints[index + 1] if index + 1 < len(route.waypoints) else None
                    self.remaining_route = route
                    self.remaining_index = index
                    self.owner_obstacle_saved = False
                    self.owner_back_used = False
                    self.detour_count = 0
                    self.city_checked = False
                    result = self._point(route, point, following, first, visit)
                    if result == "skip" and previous_skip and route.source != "drawn":
                        self.forward(False)
                        # 同点左右侧绕均已尝试，重进 _point 会重置抬升保护。单圈回放交给已有的限次断点恢复。
                        exhausted = (self.owner_replay and laps == 1
                                     and self.owner_side_escapes == (index, OWNER_SIDE_ESCAPES))
                        if exhausted:
                            self.log("回放：当前航点侧绕次数已用尽，不再额外爬高")
                        elif self.owner_replay and self._owner_already_high(self.clock()):
                            self.log("回放：连续受阻且测高偏高，跳过额外 30 米爬升")
                        elif self.climb and self.state().mounted is True:
                            self.log("连续两个航点受阻，爬高约 30 米后重试")
                            if seconds := self._climb_ration(30 / ((self.flight.up if self.flight else 8.) * hover_gain(self))):
                                self._climb(seconds, hover=True)
                            # 重试穿越障碍时保留爬升余量；云层紧急下降仍由 _point 处理。
                            self.descent_ready = self.clock() + 15
                            result = self._point(route, point, following, False, visit)
                        if result in ("skip", "stuck"):
                            # 单趟回放由任务层在当前断点传送重试一次，保留剩余录制动作。
                            # 转为逐点传送会丢掉没有可达传送点的航段（新芽第 2 段）。
                            if self.owner_replay and laps == 1:
                                self.log("回放：连续两个航点受阻，按当前断点恢复后继续原路线")
                                raise Stuck(index + 1, self.last_route_position)
                            if self.on_skip:
                                self.on_skip()
                            raise TransferRemainder(index + 1, lap)
                    previous_skip = result == "skip"
                    if result == "stuck":
                        raise Stuck(index + 1, self.last_route_position)
                    if result == "skip" and route.source == "drawn":
                        raise ValueError("画线航点受阻，停止本次扫线")
                    if result == "skip" and self.on_skip is not None:
                        self.on_skip()
                    if result is True:
                        return
                    first = False
                    self.on_stroke = True
                    index += 1
                    if self.drawn_track and result is False:
                        end = index
                        while end < len(route.waypoints) and self.drawn_track.covers_return(
                                route.waypoints[end-1], route.waypoints[end]):
                            end += 1
                        if end > index and end == len(route.waypoints):
                            self.log(f"已飞轨迹覆盖笔尾回头段，省去 {end-index} 个航点")
                            break
                        if end > index + 1:
                            last = route.waypoints[end-1]
                            if self.drawn_allowed and self.drawn_allowed(self.last_route_position[1:], (last.x, last.y)):
                                index = end-1
        finally:
            self.forward(False)
            if self.owner_replay:
                self._expire_owner_debt()
                if self.owner_lost_debt > 0:
                    self.log(f"回放段结束，未归还抬升 {self.owner_lost_debt:.1f} 米")

    def _cancel_probe(self, now):
        if self.probe_start is not None:
            self.probe_start = None
            self.last_ground = now - self.probe_period / 2

    def _descend(self, duration, *, lagged=False, cruise=False):
        grounded = self.flight.grounded if self.flight else None
        press = duration + DESCENT_LAG if lagged else duration
        held = (self.cruise_descend if cruise and self.cruise_descend else self.descend)(press)
        held = press if held is None else held
        track = getattr(self, "owner_alt", None)
        hold = measured_hold(self)
        if hold is not None and (not self.flight or self.flight.grounded == grounded):
            self._owner_moved_t = self.clock()
            if track is not None:
                track.moved(hold)
            if getattr(self, "_exact_after_hold", None) is not None:      # 落地探测的替身对象没有
                self._exact_after_hold(hold, -1)
            if self.flight:
                self.flight.shift(hold.metres)
            return held
        if track is not None and (not self.flight or self.flight.grounded == grounded):
            # 按着前进时轻按下降几乎不掉高度；按垂直下降记账会让估计偏低，之后白白多爬（审查 2026-12-21）。
            track.descended(held, rate=CRUISE_DESCENT_MPS if cruise else None)
            self._owner_moved_t = self.clock()
        if self.flight and self.flight.grounded == grounded:
            count_height(self, -held * (CRUISE_DESCENT_MPS if cruise else self.flight.down))
            booked = max(0., held - DESCENT_LAG) if lagged else held
            self.flight.terrain_credit = max(0., self.flight.terrain_credit - booked * self.flight.down)
            self.flight.integrate(-booked)
            if (lagged or cruise) and self.record_flight:
                # GPT 85：实跑时直接区分巡航修正与云遮短按，并保留中断后的实际记账秒数。
                self.record_flight(cruise_descent_held=held, cruise_descent_booked=booked)

        return held if self.flight and self.flight.grounded == grounded else 0.

    def _climb(self, duration, *, check_rise=False, hover=False):
        self.last_climb_m = 0.
        before = climb_view(self.frame()) if check_rise and self.frame else None
        self.route_event("climb_start", *self.last_route_position)
        try:
            grounded = self.flight.grounded if self.flight else None
            held = self.climb(duration)
            held = duration if held is None else held
            rose = not check_rise or (held >= .9*duration and self.frame is not None
                                      and rose_in_place(before, climb_view(self.frame())))
            airborne = not self.flight or self.flight.grounded == grounded
            track = getattr(self, "owner_alt", None)
            hold = measured_hold(self)
            if hold is not None and airborne:
                self._owner_moved_t = self.clock()
                if track is not None:
                    track.moved(hold)
                self._exact_after_hold(hold, 1)
                if not hold.idle:                      # 没起作用的那一按，人没动，不用等
                    self.exact_settle()
                if self.flight:
                    self.flight.shift(hold.metres)
                    self.last_climb_m = max(0., hold.metres)
                return rose and held >= .9*duration
            if airborne:
                count_height(self, held * (self.flight.up if self.flight else 8.) * (hover_gain(self) if hover else FORWARD_CLIMB_GAIN))
            if track is not None and airborne and rose:
                # 按住前进时爬升约是原地的 1.5 倍（FORWARD_CLIMB_GAIN）；按 1 倍记，一段下来推算比画面低六七十米（实跑 2026-12-22）
                track.climbed(held * (hover_gain(self) if hover else FORWARD_CLIMB_GAIN))
                self._owner_moved_t = self.clock()
            if self.flight and airborne and rose:
                before_height = self.flight.height
                # 贴地档旧积分器也按实测原地爬升记：起飞循环看它到没到目标，不然按短了又补按（审查 2026-12-22）
                self.flight.integrate(held * hover_gain(self) if hover else held * FORWARD_CLIMB_GAIN)
                if held >= .9*duration:
                    self.last_climb_m = self.flight.height - before_height
            return rose and airborne and held >= .9*duration
        finally:
            self.last_climb_end = self.clock()
            self.climb_grace = self.last_climb_end + 2
            self.route_event("climb_end", *self.last_route_position)

    def _climb_ration(self, seconds, xy=None, hover=True, fresh=True):
        """顶住了、看见前面有崖，升以前问：同一处还能按几秒（climb_budget），这一处升够了是 0。
        fresh：没开过头的，从这里开头；假的只问以前开过的。"""
        ground, scale = self._exact(), getattr(self, "owner_scale", None)
        if xy is None:
            last = getattr(self, "_owner_xy" if ground is not None else "last_route_position", None)
            xy = last and last[-2:]
        if not xy or not scale:
            return seconds
        if fresh:
            self.climb_budget.begin(xy, scale, None if ground is None else self._exact_short(ground, *xy))
        left = self.climb_budget.left(xy)
        if left == math.inf:
            return seconds
        if ground is not None and hover:
            most = self._exact_ration(seconds, xy)
        else:
            most = 0. if left < LEAST_M else left / ((self.flight.up if self.flight else 8.) * (hover_gain(self) if hover else FORWARD_CLIMB_GAIN))
        if not most and not self.climb_budget.told:
            self.climb_budget.told = True
            self.log(f"在这里已经升得够多了（{xy[0]:.0f}, {xy[1]:.0f}），不再升，换个走法")
        return min(seconds, most)

    def _hold_hit_floor(self, region, xy, scale):
        flight = self.flight
        for spot, armed in self._hit_spots.items():
            area, hx, hy = spot
            if area != region or math.dist((hx, hy), xy) * scale > HIT_RADIUS_M:
                self._hit_spots[spot] = True
            elif armed and self.clock() >= self.cloud_hold_until:
                if not flight.hit_floor:
                    flight.floor_xy = xy
                flight.hit_floor = max(flight.hit_floor, min(DESIRED_CAP_M, flight.target + HIT_MARGIN_M))
                flight.floor = max(flight.floor, flight.hit_floor)

    def _recovery_climb(self, region, duration=1.5):
        # 原有的 1.5 秒悬停爬升同时用于观察上方净空，仍按原方式记账。
        duration = self._climb_ration(duration)
        if not duration:
            return
        before = climb_view(self.frame()) if self.frame else None
        completed = self._climb(duration, hover=True)
        added = 0
        if completed and before is not None and rose_in_place(before, climb_view(self.frame())):
            for _ in range(3):
                fix = self.state()
                if not fix.located or fix.region != region or fix.mounted is not True:
                    break
                more = 5. / (self.flight.up if self.flight else 8.)
                if self._climb_ration(more) < more or not self._climb(more, hover=True, check_rise=True):
                    break
                added += 5
        self._detour_event("退出加高", extra_climb_m=added)

    def _detour_event(self, action, **fields):
        if self.record_flight:
            self.record_flight(detour=action, waypoint=self.remaining_index,
                               region=self.last_route_position[0], **fields)

    def _choose_detour(self, route, stuck, goal, scale, radius):
        back = self.state()
        if (not back.located or back.region != route.region or back.mounted is not True
                or back.m_per_px != scale or self.detour_count >= 2):
            return None
        back_xy = back.x, back.y
        choice = self.taboo.choose(self.clock(), stuck, back_xy, (goal.x, goal.y), scale, radius,
                                   detour_edge(route.region, scale, self._exact() is not None),
                                   lambda x, y: self.over_water(route.region, x, y))
        self._detour_event("选点" if choice else "无可行侧", stuck=stuck, back=back_xy,
                           detour_m=radius, side=choice[1] if choice else None,
                           detour_xy=choice[0] if choice else None)
        if choice:
            self.detour_count += 1
            self.log(f"向{choice[1]}绕行 {radius:.0f} 米")
            return Waypoint(*choice[0], scan=False)
        self.log("两侧绕行均不可行，沿原线脱困")

    def _turn(self, degrees):
        self.turn(degrees)
        if self.pixels_per_degree:
            degrees = round(degrees * self.pixels_per_degree) / self.pixels_per_degree
        self.direction.turn(degrees, self.clock())

    def _retreat(self, route, state, msg="窄缝无法骑乘，沿来路步行退出", event="narrow"):
        x, y, scale = state.x, state.y, state.m_per_px
        if event:
            self.route_event(event, route.region, x, y)
        self.log(msg)
        self.forward(False)
        target = next((p for p in reversed(self.trail)
                       if distance_m(*p, x, y, scale) >= 15), None)
        yaw = self.direction.correct(state.heading)
        aimed = target is not None and yaw is not None
        if aimed:
            self._turn(angle_diff(bearing(x, y, *target), yaw))
        start = self.clock()
        for _ in range(16):
            if self.clock() - start >= 8:
                break
            if aimed:
                self.forward(True)
                self.sleep(.5)
            else:
                self.reverse(.5)
            sample = self.state()
            if not sample.located or sample.region != route.region:
                self.forward(False)
                return False
            if distance_m(
                    x, y, sample.x, sample.y, scale) >= 15:
                self.forward(False)
                self.denied = None
                self.ground_until = 0
                self.log("已退出窄缝，可以重新骑乘")
                return True
        self.forward(False)
        self.log("窄缝后退未脱离，转入传送脱困")
        return False

    def _height_trusted(self):
        """高度没有近期奇波蛋锚点校正时不自动下降：地形层级差与爬升率都未标定，估计常偏高，
        按估计下压会贴地跑（主人 2026-12-08 反馈「经常在地上跑」）。云遮下降不受此限。Claude"""
        import time
        # 2026-12-08：贴地的真正原因是飞行时相机朝下（坐骑一直下沉）。任务放平视角后估计高度可用，
        # 允许按估计下降；否则在谷地/湖面上空会一直飘在很高处扫不到地面（主人反馈「飞的太高」「完全不敢下降」）。
        level = getattr(self, "camera_level", None)
        if level is not None and level():
            return True
        anchor = self.flight.anchor_time if self.flight else None
        return anchor is not None and time.monotonic() - anchor <= 10

    def _interrupt_obstacle_learning(self, now):
        # 脱困次数上限独立保留，不能靠丢锁重置上限继续抬升或侧绕。
        self._obstacle_unsafe_t = now
        self._obstacle_attempts = 0
        self._obstacle_anchor = None

    def _lost_restart_due(self, elapsed):
        if not self.owner_replay:
            return elapsed >= 5
        # 保留仍能复核到地形的跟踪器最多再 6 秒，留足原判困前的重启窗口。
        return (elapsed >= OWNER_LOST_RESTART_S
                and (elapsed >= OWNER_LOST_RESTART_S + 6 or not self.recent_route_detail
                     or not self.recent_route_detail()))

    def _restart_locator(self, now):
        if self.on_frozen is None or now - self.last_restart < 20:
            return False
        self.last_restart = now
        self._interrupt_obstacle_learning(now)
        self.on_frozen()
        return True

    def _point(self, route, point, following, first, visit):
        scan_deadline = None
        goal = point
        push_pin = None
        pinned_lift = heading_wait = None
        detour_until = None
        vmg_interval = False
        history = []
        anchor = None
        failures = 0
        window = None
        remounted = False
        lost = None
        waiting_for_fix = False
        flat_attempted = flattened = False
        raw_since = None
        takeoff_end = -math.inf
        entered = started = self.clock()
        deadline_hard = entered + 240
        closest = best = math.inf
        best_t = entered
        # 打转判定要求水平上确实飞了一段（原地爬升、定位冻结不算打转）。Claude
        travel = travel_best = 0.
        last_xy = None
        arrive = self.arrive_m or route.arrive_m
        pin = None  # (时间, x, y)：最近一次离开 PIN_METERS 范围时的位置
        from src.kibo.minimap_cloud import moving as scene_moves, thumbnail
        frames = deque(maxlen=FROZEN_FRAMES)
        maps = deque(maxlen=3)
        self._obstacle_attempts = 0
        self._obstacle_anchor = None
        contact = ReplayStall()
        heading_stall = HeadingStall()
        nudge = None
        blind_lifted = 0
        lost_frames = deque(maxlen=FROZEN_FRAMES)
        blind_glide = cruising = False
        blind_forward = None
        warning_ready = -math.inf
        cloud_lost = False
        slip_since = None
        frozen_since = None
        pressed_static_since = None
        frozen, last_raw = 0, None
        straight = False
        beat, usual, spare = entered, LOST_BEAT_S, 0.            # 上一眼的时刻、到这一眼最多该多久、画面停住的时间还能扣多少

        def thawed():
            """丢着定位时游戏自己停了一阵：人没动，也没有画面可认。这一段从每个「多久了」里扣掉，不然画面一回来就当成困住了、或者马上盲升。"""
            nonlocal beat, usual, spare, lost, started, deadline_hard, blind_forward, pin, heading_wait, detour_until
            now = self.clock()
            froze, beat, usual = min(now - beat - usual, spare), now, LOST_BEAT_S
            if lost is None or froze <= 0:
                return
            if spare == LOST_FROZE_S:
                self.log(f"停了一阵，这 {froze:.0f} 秒不算迷路")
            spare -= froze
            lost += froze
            started += froze
            deadline_hard += froze
            if blind_forward is not None:
                blind_forward = min(now, blind_forward + froze)      # 刚丢的那一拍停住的话，它是停完以后才记的
            if pin is not None:
                pin = (pin[0] + froze, *pin[1:])
            if heading_wait is not None:
                heading_wait += froze
            if detour_until is not None:
                detour_until += froze

        while thawed() or self.clock() < deadline_hard and (self.clock() - started < 180 or self.clock() - self.last_restart < 18):
            previous_straight, straight = straight, False
            was_cruising, vmg_interval = vmg_interval, False
            state = self._exact_believe(self.state())
            self._exact_fix, self._exact_age = state, self.fix_age(state) if self.fix_age else None
            now = self.clock()
            thawed()                                             # 问位置的时候也会卡住
            valid = (state.located and state.region == route.region and
                     state.m_per_px is not None and state.m_per_px > 0)
            if valid:
                self.direction.observe(now, state, self.forward_held() if self.forward_held else bool(history))
            else:
                self.direction.interrupt()
            if not valid:
                self.owner_motion = None
                if self.owner_replay:
                    self._interrupt_obstacle_learning(now)
                push_pin = None
                contact = ReplayStall()
                heading_stall = HeadingStall()
                self.owner_cal_unsafe_t = now
            if valid and self.flight and self.flight.teleport_pending and self.first_arrival_fix is None:
                self.first_arrival_fix = now
            if state.mounted is not True:
                if lost is not None and flattened:
                    pitch_reusable = False
                self._cancel_probe(now)
            if self.frame:
                if (state.x,state.y,state.heading) != last_raw:
                    frames.clear()
                    maps.clear()
                frame = self.frame()
                frames.append(thumbnail(frame))
                if self.owner_replay:
                    maps.append(_map_thumb(frame))
            raw = (state.x, state.y, state.heading)
            identical = valid and raw == last_raw and frozen + 1 >= FROZEN_FRAMES
            severity = self.cloud(state) if self.cloud and self.descend and state.mounted is True else 0
            if self.vmg:
                clean = (was_cruising and valid and not identical and not severity
                         and state.mounted is True and state.heading is not None
                         and not self.takeoff_pending and now >= self.climb_grace
                         and not (self.flight and self.flight.awaiting_takeoff)
                         and (not self.forward_held or self.forward_held())
                         and (not self.straight_controls or self.straight_controls()))
                inefficient = self.vmg.observe(now, state, clean, self.direction.correct(state.heading))
            if detour_until is not None and (now >= detour_until or valid and
                    distance_m(state.x, state.y, point.x, point.y, state.m_per_px) <= 15.):
                action = "超时" if now >= detour_until else "到达"
                self._detour_event(action, detour_xy=(point.x, point.y))
                self.log(f"绕行点{action}，返回原目标")
                point, detour_until = goal, None
                anchor = window = pin = slip_since = None
                closest = best = math.inf
                best_t = now
                travel_best = travel
                history.clear()
            if self.owner_replay:
                # 回放主人路线不做「进云」处理：雪山上一片白会被当成云，松开前进连降 5 秒再按被困传送
                # （实跑 2026-12-11 弗利斯第 2 段第 51 点，主人就是从这片雪山上飞过去的）。云里的航点已从路线里去掉。Claude
                severity = 0
            if self.observe:
                self.observe(state, valid and not identical and severity < 2, severity)
            if now >= self.cloud_hold_until:
                self.cloud_seconds = 0.
            elif severity == 0 and self.cloud_last_tick is not None:
                self.cloud_seconds = max(0., self.cloud_seconds - .1 * (now - self.cloud_last_tick))
            self.cloud_last_tick = now
            if severity:
                self.cloud_hold_until = now + 5.
            cloud_hold = now < self.cloud_hold_until
            if severity == 2 and self.flight:
                self.flight.floor = self.flight.hit_floor = self.flight.floor_pending = 0.
                self.flight.floor_xy = None
            if cloud_lost and valid:
                severity = 0
                cloud_lost = False
            if severity == 2 and not valid:
                cloud_lost = True
            if severity == 2:
                self.forward(False)
                if self.cloud_seconds >= 5:
                    self.log("画面判断一直在云里，下压 5 秒仍没出来，按被困处理")
                    return "stuck"
                self._descend(.5)
                self.cloud_seconds += .5
                anchor = window = None
                history.clear()
                continue
            advancing = self.forward_held() if self.forward_held else bool(history)
            # 前兆只在「估计已经不低」时才下压，防止雪地等误报把坐骑一路压到地面。Claude 2026-12-08
            if (severity == 1 and valid and not self.owner_replay and not self.takeoff_pending and advancing
                    and (self.flight is None or self.flight.height >= self.flight.target)
                    and now >= max(self.climb_grace,warning_ready)):
                self._descend(.5, lagged=True)
                warning_ready = self.clock() + 1.
            if not (state.located and state.region == route.region and
                    state.m_per_px and state.m_per_px > 0):
                # 回放主人路线：丢定位后沿原方向继续飞一会儿（主人的线是飞过的安全线；1080p 下森林/水晶一带小地图
                # 常认不出，原地悬停只会一直丢定位直到按被困传送，实跑 2026-12-10 新芽山谷第 3 段连续三次）。Claude
                if lost is not None and not self.owner_replay and now - lost >= 1.2:
                    self.forward(False)
                frozen, last_raw = 0, None
                pressed_static_since = None
                # 137：重启定位会短暂丢锁。保留 pin、补按、等待朝向和同点抬升，否则顶岩壁 50+ 秒仍无法脱困。
                history.clear()
                self.trail.clear()
                if self.denied is not None:
                    self.denied = (now, self.denied[1], self.denied[2])
                anchor = window = None
                self.unmounted_since = None
                if lost is None:
                    lost, spare, usual = now, LOST_FROZE_S, LOST_BUSY_S
                    lost_frames.clear()
                    restarted = now - self.last_restart < 18
                    # 冷启动引发的丢失等地图加载；丢失中途重启仍只避让 6 秒。
                    cold_until = self.last_restart + 20 if now - self.last_restart < 6 else now
                    pitch_reusable = False
                    flat_attempted = flattened = False
                    raw_since = None
                    blind_lifted = 0
                    if self.owner_replay:
                        # 刚在同处抬升过就丢失定位时，不把它当作普通巡航丢图再盲升。
                        stalled = bool(self.was_blind and self.was_blind())
                        blind_glide = pinned_lift is None and not stalled and not self._owner_already_high(now)
                        cruising = self._exact_cruise_from(now, state, blind_glide and detour_until is None)   # 真实地形：照推算的位置接着沿线飞
                        if self._exact_cruise is not None:
                            lost, blind_glide = self._exact_cruise["since"], cruising     # 过了航点还没认出来的，从丢的那一刻算
                        elif blind_glide:
                            blind_glide = self._exact_blind(state.mounted is True) is not False
                        self.forward(blind_glide)
                        blind_forward = self.clock() if blind_glide else None
                        if stalled:
                            self.log("刚才拿不到画面，停在原地等重新认出位置")
                        elif not blind_glide:
                            self.log("回放：受阻抬升或持续偏高后丢定位，停止前进等待重定位")
                if self.owner_replay and blind_forward is not None:
                    lost_frames.append(frames[-1] if frames else None)
                    dead_picture = ((cruising or blind_glide) and len(lost_frames) == FROZEN_FRAMES and
                                    (any(f is None for f in lost_frames) or
                                     all((f == lost_frames[0]).all() for f in lost_frames)))
                    if cruising:
                        went = self._exact_cruise_on(now, state, point, following, dead_picture)
                        usual = LOST_BUSY_S                      # 前面不够高的，这一拍里自己升过
                        if went == "过点":
                            return False
                        if went == "飞":
                            self.sleep(min(self.tick, .3))
                            continue
                        cruising, blind_glide, blind_forward = False, went == "照旧", self.clock()
                        if blind_glide:
                            blind_glide = self._exact_blind(state.mounted is True) is not False
                            self.forward(blind_glide)
                    if blind_glide and (now - lost >= OWNER_LOST_GLIDE_S or dead_picture):
                        self.forward(False)
                        blind_glide = False
                # 重启定位线程要重新加载地图（十几秒没有定位）。回放时 5 秒就重启反而把短暂丢失拖成 25 秒被困
                # （实跑 2026-12-11 新芽第 3 段开头两次；主人录制时同一处 6 秒自己恢复）：回放 12 秒才重启、40 秒才算被困。Claude
                lost_limit = OWNER_LOST_SECONDS if self.owner_replay else LOST_SECONDS
                if (not restarted and self._lost_restart_due(now - lost)
                        and now - lost < lost_limit and self._restart_locator(now)):
                    # 定位丢了 5 秒：可能是定位线程卡住，先请地图服务重启定位
                    restarted = True
                    self.log(f"定位丢失 {now - lost:.0f} 秒，重启定位")
                restart_ready = now >= max(cold_until, self.last_restart + 6)
                if (self.owner_replay and not flat_attempted and nudge is None and self.camera_flat
                        and 3 <= now - lost < lost_limit and restart_ready):
                    flat_attempted, usual = True, LOST_BUSY_S
                    flattened = self.camera_flat() is not False
                    if flattened:
                        pitch_reusable = state.mounted is True
                        # 只重置观察时间，调平动作不能恢复已松开的前进键。
                        if blind_forward is not None:
                            blind_forward = self.clock()
                            lost_frames.clear()
                        continue
                if self.owner_replay and blind_forward is not None and now - lost < lost_limit:
                    # 建筑、树冠下定位丢失时禁止持续向里推。画面冻结不代表撞墙。
                    if (restart_ready and not blind_glide and now - blind_forward >= OWNER_LOST_LIFT_S
                            and self.owner_scale and state.mounted is True
                            and len(lost_frames) == FROZEN_FRAMES and all(f is not None for f in lost_frames)
                            and all((a != b).any() for a, b in zip(lost_frames, list(lost_frames)[1:]))
                            and now - getattr(self, "owner_wall_t", -1e9) >= OWNER_LOST_LIFT_S
                            and self._owner_wall_lift(self.owner_scale, blind=True, xy=None)):
                        blind_lifted, usual = blind_lifted + 1, LOST_BUSY_S
                        lost_frames.clear()
                        if not self.last_blind_rise:
                            blind_forward = None
                if (waiting_for_fix and now-lost < lost_limit
                        and (not self.owner_replay or now - lost >= OWNER_LOST_RESTART_S)):
                    if self._restart_locator(now):
                        self.log("定位冻结后丢失，重启定位")
                elif now - lost >= lost_limit and now - self.last_restart >= 18:
                    # 还是没定位：按被困处理，由任务传送到后面的点重新开始（不再直接停止跑图）
                    self.log(f"超过 {lost_limit:.0f} 秒没有定位，按被困处理")
                    return "stuck"
                self.stand("lost")
                self.sleep(0.3)
                continue
            if lost is not None:
                lost = None
                self.stand()
                if self.owner_replay:
                    self._interrupt_obstacle_learning(now)
                if self.owner_lost_debt:
                    self.owner_repay_at = self._owner_track(state.x, state.y) + 50 / state.m_per_px
                if flattened and getattr(self, "relevel", None):
                    # 刚放平后就恢复定位时，不再完整压到底再抬头。盲升或坐骑状态不明仍走原流程。
                    if not (pitch_reusable and self.restore_pitch and not blind_lifted and state.mounted is True
                            and self.restore_pitch()):
                        self.relevel()
                    self._owner_forget_height()
                    continue
            x, y, scale = state.x, state.y, state.m_per_px
            self.owner_scale = scale
            if self.flight:
                self._hold_hit_floor(route.region, (x, y), scale)
            if self.last_route_position is None and self.owner_deferred_down:
                self._check_deferred_position(x, y, scale)
            self.last_route_position = (route.region, x, y)
            remaining = distance_m(x, y, point.x, point.y, scale)
            # 每个途径点最多真正走出城区一次（防止离城和转向来回拉扯）；没在城区时每次都要查，半路进城也能走出来。Claude
            left_city = bool(self.leave_city and not self.city_checked and remaining > 2 * arrive
                             and self.leave_city(state))
            if left_city:
                self.city_checked = True
            if left_city:
                first = False
                anchor = pin = window = None
                history.clear()
                self.unmounted_since = None
                continue
            if not self.trail or distance_m(*self.trail[-1], x, y, scale) >= 2:
                self.trail.append((x, y))
            if self.initial_denial and self.climb is not None:
                self.denied = (now, x, y)
                self.initial_denial = False
                self.ground_until = now
            raw = (x, y, state.heading)
            if self.on_frozen and state.heading is not None and raw == last_raw:
                frozen += 1
            else:
                frozen = 1
                raw_since = now
            previous_arrow = last_raw[2] if last_raw else None
            last_raw = raw
            # 坐标和朝向连续不变时看背景：背景也不动且正按着前进 = 真卡住（如顶在树上，run 050738）；
            # 背景在动 = 人在移动但定位没更新 = 定位冻结。Claude 2026-12-08 修正方向。
            pushing = self.forward_held() if self.forward_held else bool(history)
            static_stall = (frozen >= FROZEN_FRAMES and self.frame is not None and pushing
                            and sum(f is not None for f in frames) >= 2 and not scene_moves(frames))
            map_known = self.owner_replay and len(maps) == 3 and all(m is not None for m in maps)
            map_still = map_known and _map_static(maps)
            in_flight = (self.owner_replay and pushing and state.mounted is True
                         and self.denied is None and not severity
                         and not self.takeoff_pending and now >= self.climb_grace)
            if self.owner_replay and getattr(self, "on_owner_obstacle", None):
                score = getattr(state, "score", None)
                if (score is None or not math.isfinite(score) or score < TRACK_SCORE
                        or severity or state.mounted is not True
                        or (self._obstacle_anchor is not None
                            and distance_m(*self._obstacle_anchor, x, y, scale) > OBSTACLE_MERGE_M)
                        or (pushing and len(frames) == FROZEN_FRAMES and (
                            not map_still or scene_moves(frames) or not obstacle_scene_updates(frames)))):
                    self._interrupt_obstacle_learning(now)
            if pinned_lift is not None and distance_m(*pinned_lift, x, y, scale) > PIN_METERS:
                pinned_lift = heading_wait = None
            # 重获后 push_pin 要重新积累。不能让它把原来的朝向等待上限推迟。
            if (heading_wait is not None and now - heading_wait >= FROZEN_PIN_SECONDS
                    and (state.heading is None or not math.isfinite(state.heading))):
                self.log("回放：等待朝向超时，交给断点恢复")
                self.forward(False)
                return "stuck"
            if not in_flight:
                push_pin = None
            elif push_pin is None or distance_m(*push_pin[1:], x, y, scale) > PIN_METERS:
                push_pin = (now, x, y)
            if (heading_stall.observe(now, x, y, scale, in_flight, state.heading)
                    and self._restart_locator(now)):
                self.log("回放：前进时坐标停滞且朝向反复缺失、跳变，暂停转向并重启定位")
                self.forward(False)
                self.owner_cal_unsafe_t = now
                heading_stall = HeadingStall()
                contact = ReplayStall()
                waiting_for_fix = True
                frozen, last_raw, frozen_since = 0, None, None
                history.clear()
                anchor = window = None
                self.sleep(.5)
                continue
            contact_s = contact.observe(now, x, y, scale,
                                        in_flight and state.heading is not None and (not map_known or map_still))
            if nudge:
                # 原地调整朝向或坐标抖动不能当作向前恢复，避免同处反复松按 W。
                delta = distance_m(*nudge[0], x, y, scale)
                if delta > .55:
                    self.log(f"小地图静止后坐标变化：补按前 W={nudge[1]}，位移 {delta:.1f} 米，跳变={delta > PIN_METERS}")
                    nudge = None
            if static_stall:
                if pressed_static_since is None:
                    pressed_static_since = now
            else:
                pressed_static_since = None
            wall_timeout = pressed_static_since is not None and now-pressed_static_since >= 8
            check_frozen = map_known if self.owner_replay else not static_stall
            # 定位重启后留出两秒给新数据，短时停滞仍允许原有的前进重试。
            hold_fix = self.owner_replay and waiting_for_fix and now - self.last_restart < 2
            pin_wait = OWNER_WALL_STILL_S - (OWNER_REPRESS_S if pinned_lift is None and not map_still else 0.)
            pinned = push_pin is not None and now - push_pin[0] >= pin_wait
            # 朝向恢复会清空小地图采样窗口，保留已确认的定点侧绕请求。
            if pinned and heading_wait is not None:
                check_frozen = True
            exact = self._exact() if self.owner_replay else None
            if (exact is not None and (frozen >= FROZEN_FRAMES or pinned) and pushing and state.mounted is True
                    and self.denied is None and not severity and not self.takeoff_pending
                    and self._exact_stalled(now, x, y, scale) and self._exact_lift(x, y, scale, exact)):
                # 真顶死时坐标和箭头一模一样，会先进下面「定位冻结」的老办法，白等好几秒（审查 2026-12-22）
                if self.exact_gave_up():
                    self.forward(False)
                    return "stuck"
                contact, nudge = ReplayStall(), None
                frozen, last_raw, frozen_since = 0, None, None
                history.clear()
                anchor = window = pin = push_pin = None
                continue
            if ((frozen >= FROZEN_FRAMES or pinned) and (pushing or map_still or hold_fix)
                    and check_frozen and self.denied is None):
                # 三次位置与朝向相同，清空受阻判定窗口。
                frozen_since = now if frozen_since is None else frozen_since
                # 小地图仍有动画时也可能顶住岩壁，持续定点另行判断。
                fresh = (len(frames) == FROZEN_FRAMES and all(f is not None for f in frames)
                         and all((a != b).any() for a, b in zip(frames, list(frames)[1:])))
                contact_ok = (self.owner_replay and fresh and map_still and contact_s > 0
                              and now - self.last_restart >= 6)
                if self.owner_replay:
                    self.owner_cal_unsafe_t = now
                if (contact_ok and detour_until is None and remaining <= OWNER_AIR_WALL_M
                        and contact_s >= OWNER_AIR_WALL_S and owner_turnback(route.waypoints, self.remaining_index)):
                    self.log("录制折返点附近持续受阻，提前转向下一个点")
                    self.forward(False)
                    return False
                # 小地图静止和小地图有动画可交替出现。两条证据共用本处的抬升标记，
                # 避免清空短时检测器后再次顶树冠。真向前离开 PIN_METERS 才允许再抬。
                gap_ok = now - getattr(self, "owner_wall_t", -math.inf) >= OWNER_WALL_GAP_S
                contact_due = contact_ok and contact_s >= (2.5 if pinned_lift is not None else OWNER_WALL_STILL_S)
                if self.owner_replay and self.flight and gap_ok and (pinned or contact_due):
                    # 只让连续顶住的观测参与学习，不能用抬升/侧绕预算反推接触次数。
                    confirmed = self._observe_obstacle_contact(now, contact_ok, contact_s, frames)
                    if not fresh:
                        # 整帧不更新时没有证据表明角色还在原处，交给下方冻结保护。
                        push_pin = None
                    elif pinned_lift is None and self._owner_wall_lift(scale, xy=(x, y)):
                        if confirmed:
                            self._count_obstacle_attempt(x, y)
                        pinned_lift = (x, y)
                        nudge = None
                        if not contact_ok:
                            self.log(f"回放：定位不动 {OWNER_WALL_STILL_S:.0f} 秒，判定顶住，已往上抬升")
                        contact = ReplayStall()
                        frozen, last_raw, frozen_since = 0, None, None
                        history.clear()
                        anchor = window = pin = push_pin = None
                        continue
                    elif self.owner_side_escapes == (self.remaining_index, OWNER_SIDE_ESCAPES):
                        self.log("回放：原地抬升及左右侧绕后仍不动，交给断点恢复")
                        self.forward(False)
                        return "stuck"
                    elif state.heading is None or not math.isfinite(state.heading):
                        if heading_wait is None:
                            heading_wait = now
                            self.log("回放：侧绕前缺少朝向，等待定位恢复")
                        if now - heading_wait >= 5 and self._restart_locator(now):
                            self.log("回放：已重启定位，等待朝向")
                        self.stand("lost")
                        self.sleep(.5)
                        continue
                    else:
                        if confirmed:
                            self._count_obstacle_attempt(x, y)
                        if self.record_flight:
                            self.record_flight(side_back_map_still=map_still if map_known else None)
                        if not self._owner_side_escape(state, point, scale):
                            self.forward(False)
                            self.log("回放：缺少安全后退条件，交给断点恢复")
                            return "stuck"
                        heading_wait = None
                        contact = ReplayStall()
                        frozen, last_raw, frozen_since = 0, None, None
                        waiting_for_fix = False
                        history.clear()
                        frames.clear()
                        maps.clear()
                        anchor = window = pin = push_pin = None
                        continue
                if not self.owner_replay and now-frozen_since >= LOST_SECONDS:
                    return "stuck"
                if self.owner_replay and now-frozen_since >= FROZEN_PIN_SECONDS:
                    self.log(f"回放：定位冻结持续 {FROZEN_PIN_SECONDS} 秒，按被困处理")
                    return "stuck"
                if map_still and (fresh or state.mounted is not True or now-raw_since < 2):
                    if nudge is None:
                        held = getattr(self, "owner_forward_key_held", None)
                        nudge = ((x, y), held() if held else pushing)
                        self.forward(False)
                        self.sleep(.15)
                        self.forward(True)
                    elif not pushing:
                        self.forward(True)
                    if pin is None:
                        pin = (now, x, y)
                    self.stand("frozen")
                    self.sleep(.3)
                    continue
                waiting_for_fix = True
                if frozen == FROZEN_FRAMES:
                    self.log("定位结果卡住不动，暂停转向，等定位恢复")
                    if not self.owner_replay:
                        self._restart_locator(now)
                # 不清 pin：画面里有漂浮的跟随物/大翅膀时「背景在动」会一直成立，真卡住也会被当成冻结。
                # 同一处（PIN_METERS 内）累计 2×PIN_SECONDS 没离开就按被困交给传送。Claude 2026-12-08（run 060701）
                # 2026-12-08 v3 实跑：顶岩壁时翅膀扇动让「背景在动」一直成立，80 秒才放弃太久（主人：几十秒没进展就换手段）→ 30 秒
                if pin is not None and distance_m(pin[1], pin[2], x, y, scale) <= PIN_METERS and now - pin[0] >= FROZEN_PIN_SECONDS:
                    self.log(f"定位冻结与原地不动持续 {FROZEN_PIN_SECONDS} 秒，按被困处理")
                    return "stuck"
                if pin is None:
                    pin = (now, x, y)
                # 起飞会阻塞导航采样，爬升前后同点不能证明期间一直冻结。
                # 只约束定位重启，不重置受阻、松键或丢定位保护。
                observed = now - max(raw_since, takeoff_end)
                restart_due = observed >= 5 if self.owner_replay else frozen > FROZEN_FRAMES
                if restart_due and self._restart_locator(now):
                    self.log(f"定位输出冻结 {observed:.1f} 秒，重启定位")
                if self.denied:
                    self.denied = (now, *self.denied[1:])
                started = now
                self.unmounted_since = None
                self.stand("frozen")
                if not in_flight:
                    self.forward(False)
                history.clear()
                anchor = window = None
                wait = .5
                if push_pin is not None and not pinned:
                    wait = min(wait, max(.01, push_pin[0] + pin_wait - now))
                self.sleep(wait)
                continue
            waiting_for_fix = False
            frozen_since = None
            if self.denied is not None and self._owner_combat_escape(state):
                return "stuck"
            if self.denied is not None and self.clock() >= self.ground_until:
                if not self._retreat(route, state):
                    return "stuck"
                self.route_event("L3", route.region, x, y)
                if self.mount() in (False, MOUNT_DENIED, MOUNT_FAILED):
                    return "stuck"
                remounted = True
                self.takeoff_pending = True
                self._owner_landed = True  # 掉下坐骑后在地上重新骑乘
                self.denied = None
                anchor = window = pin = None
                history.clear()
                continue
            if self.denied and distance_m(*self.denied[1:],x,y,scale) >= 5:
                self.denied = None
            if pin is None or distance_m(pin[1], pin[2], x, y, scale) > PIN_METERS:
                pin = (now, x, y)
            elif self.denied is None and now - pin[0] >= PIN_SECONDS and now - self.last_restart >= 18:
                self.log(f"{PIN_SECONDS} 秒没离开原地 {PIN_METERS} 米，判定被困")
                return "stuck"
            if first and remaining > 60:
                raise ValueError(f"距路线起点 {remaining:.1f} 米，请先传送到起点附近再开始")
            first = False
            if visit(state):
                return True
            if getattr(self, "drawn_track", None) and self.on_stroke:
                self.drawn_track.observe((x, y), scale)
            if self.on_tick is not None:
                self.on_tick(state)
            if self.flight and self.flight.grounded != self.ground_seen:
                self.flight.terrain_credit = 0.
                self.ground_seen = self.flight.grounded
                self.last_ground, self.probe_start = self.clock(), None
                if self.owner_replay and self._exact() is not None and not self.flight.teleport_pending:
                    self.takeoff_pending = self._owner_landed = True     # 半路落了地、又飞起来：从脚下重新定高度，和掉下来重新骑一样
                anchor = window = None
                history.clear()
                self.sleep(self.tick)
                continue
            if self.flight and self.flight.awaiting_takeoff and state.mounted is True:
                self._cancel_probe(now)
                anchor = window = None
                history.clear()
                self.forward(False)
                if self.flight.takeoff_blocked:
                    self.flight.takeoff_blocked = False
                    self.route_event("grounded", route.region, x, y)
                    return "stuck"
                if self.flight.takeoff_escape:
                    self.flight.takeoff_escape = False
                    self._retreat(route, state, "起飞失败，沿来路退出再起飞", event=None)
                    pin = None
                self.stand("takeoff")
                self.sleep(self.tick)
                continue
            self.stand()
            riding = self.climb is not None and now >= self.ground_until and self.denied is None
            if riding and state.mounted is False:
                if self.unmounted_since is None:
                    self.unmounted_since = now
            else:
                self.unmounted_since = None
            fallen = self.unmounted_since is not None and now - self.unmounted_since >= 1.5
            grid = self.terrain(route.region) if self.flight and self.terrain else None
            rock = False
            if self.flight:
                if fallen or self.denied:
                    self.flight.height, self.flight.level, self.flight.last_anchor = 0., None, None
                if grid is not None:
                    level, rock = grid.point(x, y)
                    self.flight.ground(level)
                    if self.marker and state.mounted is True:
                        self.marker(state, grid, self.flight)
                self.status(self._owner_floor_text(x, y) or f"离地约 {self.flight.cruise_height:.0f} 米（估）")
            else:
                self.status("没骑坐骑，不量离地多高")
            if self.flight:
                from src.kibo.terrain import canopy_extra
                self.flight.canopy = canopy_extra(route.region, x, y)
                if self.flight.canopy or state.mounted is not True or not riding:
                    self._cancel_probe(now)
            if self.flight and self.flight.teleport_pending and self.owner_replay:
                self.owner_retry_start = bool(self.flight.retry_transfer)
                self.exact_target = (point.x, point.y)
                self.owner_rejoining = remaining > OWNER_REJOIN_M and self._exact() is None
                self.owner_motion = None
                self.owner_alt = None
                self._owner_landed = True  # 传送落地：起飞前按脚下网格定高度
                if self.owner_rejoining:
                    target = "断点" if self.owner_retry_start else "段首"
                    self.owner_rejoin_goal = self._owner_rejoin_goal(route.region, (x, y), (point.x, point.y))
                    self.log(f"回放：传送后距{target} {remaining:.0f} 米，升至 {self.owner_rejoin_goal:.0f} 米越障"
                             + ("（三维网格显示沿途有高地）" if self.owner_rejoin_goal > OWNER_HIGH_M else ""))
                self.flight.teleport_pending = self.flight.retry_transfer = False
                self.first_arrival_fix = None
                self.takeoff_pending = True
            if self.owner_rejoining and self._owner_rejoined(now, x, y, scale, remaining):
                self.owner_rejoining = False
                target = "断点" if self.owner_retry_start else "段首"
                self.log(f"回放：已接近{target}，恢复录制升降和高度校正")
            if self.flight and self.flight.teleport_pending and self.arrival_floor and not cloud_hold:
                self.forward(False)
                settle = self.first_arrival_fix + 2.5 - now
                if settle > .001:
                    self.sleep(settle)
                    continue
                self.first_arrival_fix = None
                self.flight.floor_pending = self.arrival_floor(state, route.waypoints[self.remaining_index:])
                self.flight.floor_xy = (x, y)
                self.flight.teleport_pending = self.flight.retry_transfer = False
                self.takeoff_pending = True
            if self.takeoff_pending and (not self.flight or state.mounted is True):
                pin = anchor = window = None
                history.clear()
                self.takeoff_pending = False
                arrival = self.flight and self.flight.arrival_hover is not None
                duration = self.takeoff
                if self.flight and self.owner_replay:
                    # 主人起飞只原地爬约 1.4 秒（~11 米），之后的升降全按录制回放。
                    self.flight.floor_pending = self.flight.floor = self.flight.hit_floor = 0.
                    takeoff_goal = self.owner_rejoin_goal if self.owner_rejoining else self._owner_takeoff_goal()
                    if getattr(self, "_owner_landed", False):
                        # 只有确实落过地才按脚下地面定高度；段首在空中接着飞时高度未知，照录制（审查 2026-12-21）。
                        self._owner_landed = False
                        self._owner_ground_anchor(x, y)
                    self._owner_forget_height()
                    self.owner_settles = self.owner_lifts = self.owner_far_settles = 0
                    self.owner_floor_back = None
                    self.owner_takeoff_s = getattr(self, "owner_progress", 0.)
                    # 包括段中重新上坐骑和传送落地。只为待补动作核算实际起飞点，不改 137 的普通动作里程。
                    self._reset_owner_compensation(x, y, scale)
                    duration = self._owner_takeoff_seconds(self.flight.raw_goal(takeoff_goal) - self.flight.height)
                elif self.flight:
                    takeoff_goal = self.flight.target
                    if self.flight.floor_pending and self.flight.cruise_height >= takeoff_goal - 1:
                        self.forward(False)
                        if self.scan_near(state):
                            if scan_deadline is None:
                                scan_deadline = now + SCAN_WAIT_S
                            if now < scan_deadline:
                                self.takeoff_pending = True
                                self.sleep(min(self.tick, scan_deadline - now))
                                continue
                        self.flight.hit_floor = 0.
                        self.flight.floor = self.flight.floor_pending
                        self.flight.floor_pending = 0.
                        scan_deadline = None
                    if not cloud_hold and not self.flight.floor_pending:
                        takeoff_goal = max(takeoff_goal, self.flight.floor)
                    remaining_height = self.flight.raw_goal(takeoff_goal) - self.flight.height
                    duration = max(0., remaining_height / self.flight.up)
                if self.owner_replay and state.mounted is True:
                    self.exact_face(state, (point.x, point.y))
                if duration and (not self.flight or state.mounted is True):
                    # 起飞后原地悬停爬升（与原地标定一致），爬够再前进。Claude 2026-12-10
                    self.forward(not self.flight)
                    self.route_event("takeoff_start", route.region, x, y)
                    # GPT 86：有截图时核对两侧背景确实下移。连续按住，避免碎短按反复消耗起升延迟。
                    # Claude 2026-12-10 实跑：起飞画面确认在上/右下两种坐骑都误判（真实起飞也连续 3 次未确认，
                    # 整段被跳过）。1.0 先关掉，起飞恢复 GPT 85 的记账方式，确认逻辑留待修好再开。
                    verify = TAKEOFF_VERIFY and bool(self.flight and self.frame)
                    # 均分余量，避免最后剩下极短一按，画面来不及产生可测位移。
                    # Claude 2026-12-10 实跑：分成约 2 秒的多次短按后，xysg 起飞后触地 124/128 米（估算 50），
                    # 每次松键后仍有惯性上升却没记账。画面确认关闭时恢复一次按够。
                    pulse = (duration / math.ceil(duration / 2.)
                             if self.flight and verify else duration)
                    if arrival:
                        hover = min(self.flight.arrival_hover, pulse)
                        self.flight.arrival_hover = 0.
                        rose = not hover or self._climb(hover, hover=True)
                        if rose and pulse > hover:
                            self.forward(True)
                            rose = self._climb((pulse-hover) / FORWARD_CLIMB_GAIN)
                    else:
                        rose = self._climb(pulse, hover=bool(self.flight), check_rise=verify)
                    if self.owner_replay:
                        self._exact_clear_sky()          # 起飞那一升就看得出镜头朝没朝着天
                    if self.exact_gave_up():
                        self.route_event("takeoff_end", route.region, x, y)
                        self.forward(False)
                        return "stuck"
                    if verify and not rose:
                        self.route_event("takeoff_end", route.region, x, y)
                        # Claude 审查 GPT 86：水面等低纹理画面可能误判没升起，连续 3 次才转入脱困；
                        # 未确认的这一按不记账（_climb 已处理），保留 takeoff_pending 下一拍重试。
                        self.takeoff_unconfirmed = getattr(self, "takeoff_unconfirmed", 0) + 1
                        if self.takeoff_unconfirmed >= 3:
                            self.takeoff_unconfirmed = 0
                            self.log("起飞爬升连续 3 次未获画面确认，本段转入脱困")
                            return "stuck"
                        self.log("起飞爬升未获画面确认，再试")
                        self.takeoff_pending = True
                        continue
                    self.takeoff_unconfirmed = 0
                    if self.flight:
                        self.takeoff_pending = bool(self.flight.floor_pending or self.flight.cruise_height < takeoff_goal - 1)
                    if not self.takeoff_pending:
                        self.owner_cal_goal = None
                    if arrival and not self.takeoff_pending:
                        self.flight.arrival_hover = None
                    self.route_event("takeoff_end", route.region, x, y)
                    if self.owner_replay:
                        takeoff_end = self.clock()
                    continue
                self.owner_cal_goal = None
                if arrival:
                    self.flight.arrival_hover = None
            if detour_until is None and not fallen and remaining <= (self.arrive_m or route.arrive_m):
                return False
            if self.owner_replay and detour_until is None and owner_passed(x, y, point, following, scale):
                return False  # 主人 2026-12-11：点位只要在附近就算通过，不要特地绕回来过点位
            # 真实地形飞行时每按一次升降键就会清掉 history；一直按着前进就还在动，照样要转向（不然连着升降时会冲出弯道）
            moving = bool(history) or 0 <= now - getattr(self, "_exact_flew_t", -math.inf) <= 1.
            history = [p for p in history if now - p[0] <= 1]
            heading = state.heading
            if history:
                _, ox, oy = history[0]
                moved = distance_m(ox, oy, x, y, scale)
                if heading is None and moved >= 0.6:
                    heading = bearing(ox, oy, x, y)
                elif heading is not None and moved >= TRACK_MIN_M:
                    # 小地图箭头偶尔读错（如实际 290° 读成 20°），照着它猛拐会原地绕圈：
                    # 和最近 1 秒的实际移动方向差太多时，以实际移动方向为准。
                    track = bearing(ox, oy, x, y)
                    if abs(angle_diff(heading, track)) > HEADING_TRUST_DEG:
                        heading = track
            # 箭头已明显跟随且与镜头相近时保留原控制律。静止旧箭头或大幅滞后才补偿。
            following_camera = (state.heading is not None and previous_arrow is not None
                                and self.direction.yaw is not None
                                and abs(angle_diff(state.heading, previous_arrow)) > 5
                                and abs(angle_diff(state.heading, self.direction.yaw)) <= 38
                                and abs(angle_diff(state.heading, self.direction.yaw))
                                < abs(angle_diff(previous_arrow, self.direction.yaw)))
            if not following_camera:
                heading = self.direction.correct(heading)
            if last_xy is not None:
                travel += distance_m(*last_xy, x, y, scale)
            last_xy = (x, y)
            if remaining < best - 2:
                best, best_t, travel_best = remaining, now, travel
            moved = travel - travel_best
            if (detour_until is None and not fallen and remaining <= max(30, 3 * arrive) and now - best_t >= 10
                    and moved >= 60):
                if best <= 2.5 * arrive or self.owner_replay:
                    # 回放：主人的线从这附近飞过、扫描半径够大；定位差的地方（新芽第 3 段起点，主人录制也丢 6 秒）
                    # 打转多半是定位跳动，按到达接着飞，不记跳点（实跑 2026-12-11）
                    self.log("绕点打转，按已到达处理")
                    return False
                self.log("绕点打转无进展，跳过该途径点")
                return "skip"
            if (detour_until is None and not fallen and remaining <= max(80, 6 * arrive)
                    and now - best_t >= 20 and moved >= 150):
                # 大圈打转（定位延迟下圈子会漂出 30 米，2026-12-10 GPT 89 仿真 180 秒才超时）：20 秒没更近就跳过。Claude
                if self.owner_replay:
                    # 主人 2026-12-11：点位只要在附近就算通过，不特地绕回来；回放时绕圈一律按已到达接着飞，不记跳点
                    self.log("绕点打转，按已到达处理")
                    return False
                self.log("绕点打转无进展，跳过该途径点")
                return "skip"
            closest = min(closest, remaining)
            near_point = closest <= (self.arrive_m or route.arrive_m) + 8 * self.tick
            if detour_until is None and not fallen and near_point and following and heading is not None and (
                distance_m(x, y, following.x, following.y, scale) < remaining
                and abs(angle_diff(bearing(x, y, point.x, point.y), heading)) > 100
            ):
                return False
            if self.owner_replay:
                self._exact_mark(x, y, scale)
            turn = 0
            if moving and heading is not None:
                aim = bearing(x, y, point.x, point.y)
                if (self.owner_replay and detour_until is None and not fallen and not severity
                        and state.mounted is True and state.heading is not None and following
                        and self.remaining_index + self.owner_segment_offset == 31):
                    aim = self._valley_corner_aim(route, point, following, x, y, scale, arrive, aim,
                                                  self.owner_segment_offset)
                exact = self.owner_replay and self._exact() is not None
                if exact:
                    self.exact_target = (point.x, point.y)
                    aim = bearing(x, y, *self.exact_aim(x, y))
                diff = angle_diff(aim, heading)
                turn = self.exact_turn(aim, heading) if exact else cruise_turn(diff)
            turning = moving and heading is not None and abs(diff) > 40
            if turning:
                anchor = window = None
            self.speeds = [(t, v) for t, v in self.speeds if now - t <= 10]
            speed = max(3, median([v for _, v in self.speeds]) if self.speeds else CRUISE_SPEED_MPS)
            blocked = static_stall and moving and now >= self.climb_grace and not turning
            blocked |= wall_timeout
            if riding and history and state.heading is not None and not turning and now >= self.climb_grace:
                dt = now-history[0][0]
                slip = (dt > 0 and .1 < moved/dt < .6*speed and
                        abs(angle_diff(bearing(ox,oy,x,y),state.heading)) > 38)
                slip_since = (now if slip_since is None else slip_since) if slip else None
            else:
                slip_since = None
            # 回放主人路线时不用「侧滑」「1.2 秒速度低」判受阻：主人的升降/低头会让速度起伏，
            # 实跑 2026-12-11 弗利斯第 1 段主人看着都是误判。真撞上靠 4 秒几乎没动、画面静止判。Claude
            light = not self.owner_replay
            blocked |= light and slip_since is not None and now-slip_since >= 1.2
            if window and now - window[0] >= 1.2 and riding:
                elapsed = now - window[0]
                actual = distance_m(window[1], window[2], x, y, scale) / elapsed
                progress_speed = (window[3] - remaining) / elapsed
                blocked |= light and (actual < .2 * speed
                                      or (abs(turn) < 1 and progress_speed < .2*speed and actual < speed))
                if not blocked:
                    self.speeds.append((now, actual))

                window = None
            if anchor and now - anchor[0] >= 4:
                travelled = distance_m(anchor[1], anchor[2], x, y, scale)
                stalled = travelled < (3. if self.owner_replay else 1.5) or (
                    light and riding and travelled/(now-anchor[0]) < self.sensitivity*speed)
                blocked |= stalled
                if not riding and not stalled:
                    failures = 0
                anchor = None
            signal = False
            predicted = False
            aligned = not turn and state.heading is not None
            # on_tick 可能介入战斗，转向或耗时逃离后不能用战斗前的定位触发脱困。
            vmg_blocked = (self.vmg_enabled and inefficient and aligned and riding and self.clock()-now <= 1.5
                           and (not self.straight_controls or self.straight_controls()))
            if vmg_blocked:
                blocked = True
            if self.wall_sample and riding and state.mounted is True and (aligned or blocked):
                continuous = aligned and previous_straight
                signal = self.wall_sample(state, continuous, now)
                predicted = (now >= self.climb_grace and signal is True and continuous
                             and failures == 0 and not blocked)
            if blocked or predicted:
                self.owner_cal_unsafe_t = now
                self._cancel_probe(now)
            probing = (self.flight and not self.owner_replay and not self.flight.canopy and self.probe_period > 0
                       and self.descend and riding and state.mounted is True and not blocked
                       and not predicted and now >= self.climb_grace
                       and now - self.last_ground >= self.probe_period)
            awaiting_dismount = riding and state.mounted is False and not fallen
            if (fallen or self.avoidance and (blocked or predicted)) and self.denied is None and not awaiting_dismount:
                if riding and blocked and not any(math.hypot(x-hx, y-hy) <= 40 for hx, hy, _ in self.hints):
                    self.hints.append((x, y, self.lap))
                self.forward(False)
                if fallen and remounted:
                    return "stuck"
                radius = None
                if riding and not fallen and self.taboo and blocked and state.mounted is True:
                    radius = self.taboo.mark(now, (x, y), scale)
                    self._detour_event("标记受阻点", stuck=(x, y), detour_m=radius,
                                       active_taboo_zones=self.taboo_rows(now))
                if vmg_blocked:
                    self.log(f"前进效率低至 {self.vmg.eta:.2f}，判定受阻")
                if failures >= (2 if riding else 3) and not fallen:
                    # 新芽 2 段朝向缺读时，继续盲飞会连跳多个点。原本要跳过前，
                    # 仅在坐标锁住、小地图稳定且画面仍刷新时短退一次，绝不猜方向或继续补升。
                    if (self.owner_replay and riding and not getattr(self, "owner_back_used", False)
                            and not predicted and self.reverse
                            and state.mounted is True and state.heading is None and pushing and map_still
                            and not self.takeoff_pending and now >= self.climb_grace and not severity
                            and len(frames) == FROZEN_FRAMES and all(f is not None for f in frames)
                            and all((a != b).any() for a,b in zip(frames,list(frames)[1:]))
                            and self._back_clearance(route.region, x, y, scale)):
                        self.owner_back_used = True
                        self._owner_forget_height()
                        self.reverse(.75)
                        self.sleep(.25)
                        back = self.state()
                        self.sleep(.3)
                        if _back_confirmed(state, back, self.state(), scale):
                            self.log("回放：短退后位置与朝向恢复，重试原途径点")
                            history.clear()
                            frames.clear()
                            maps.clear()
                            anchor = window = pin = slip_since = nudge = None
                            frozen, last_raw = 0, None
                            continue
                        self.log("回放：短退未确认有效位移与朝向，放弃重试")
                    self.log("脱困失败，跳过该途径点")
                    return "skip"
                failures += 1

                if not riding:
                    self.forward(False)
                    self.log(f"检测到卡住，第 {failures} 次尝试跳跃侧移")
                    self.recover()
                elif fallen:
                    self.route_event("L3", route.region, x, y)
                    self.log("L3 重新上坐骑")
                    self.forward(False)
                    result = self.mount()
                    if result is False or result in (MOUNT_DENIED, MOUNT_FAILED):
                        if self._owner_combat_escape(state):
                            return "stuck"
                        self.denied = (self.clock(), x, y)
                        # 村子/室内等地方上不了坐骑：先步行一段再试
                        self.log("这里上不了坐骑，先步行离开")
                        self.ground_until = self.clock() + (GROUND_WALK if result is False else 0)
                        failures = 0
                        self.forward(True)
                    else:
                        remounted = True
                        self.takeoff_pending = True
                        self._owner_landed = True
                    self.unmounted_since = None
                else:
                    if self.owner_replay and failures == 1 and not predicted:
                        # 主人 2026-12-11：这里是误判，能直接继续。回放第一次判受阻不退回、不标记，
                        # 接着往前飞；真卡住的话几秒后第二次判定再按 L2 脱困。Claude
                        self.log("回放：位置几秒没动，先继续往前飞，不退回")
                        self.forward(True)
                        history.clear()
                        anchor = window = pin = slip_since = None
                        continue
                    if self.owner_replay and self.flight and failures == 2 and not predicted:
                        if pinned_lift is not None and state.heading is None:
                            # 无朝向时保留下一次受阻的专用短退判据，不能走常规无条件后退。
                            self.log("回放：第二次受阻，已抬升但缺少朝向，跳过侧绕，继续前进")
                            self.forward(True)
                        elif pinned_lift is None and self._owner_wall_lift(scale, xy=(x, y)):
                            pinned_lift = (x, y)
                        elif not self._owner_side_escape(state, point, scale):
                            self.forward(False)
                            self.log("回放：缺少安全后退条件，交给断点恢复")
                            return "stuck"
                        contact = ReplayStall()
                        push_pin = None
                        history.clear()
                        anchor = window = pin = slip_since = None
                        continue
                    self.forward(False)
                    kind = "L1" if failures == 1 else "L2"
                    self.route_event(kind, route.region, x, y)
                    self._hit_spots.setdefault((route.region, x, y), False)
                    self.log(f"{kind} 受阻，沿来路退出")
                    if getattr(self, "relevel", None):
                        try:
                            self.relevel()
                        except Exception as error:  # 放平失败不影响脱困
                            self.log(f"受阻后放平视角失败：{error}")
                    if predicted:
                        self.log("画面预判前方有墙，提前退回")
                        self.route_event("wall_ahead", route.region, x, y)
                    target = next((p for p in reversed(self.trail)
                                   if 10 <= distance_m(*p, x, y, scale) <= 15), None)
                    yaw = self.direction.correct(state.heading)
                    if target and yaw is not None:
                        self._turn(angle_diff(bearing(x, y, *target), yaw))
                        self.forward(True)
                        for _ in range(10):
                            self.sleep(.25)
                            back = self.state()
                            if not back.located or back.region != route.region:
                                self.forward(False)
                                return "stuck"
                            if distance_m(*target,back.x,back.y,scale) <= 2:
                                break
                        self.forward(False)
                    elif self.reverse:
                        self.reverse(1.25)
                    if detour_until is not None:
                        self._detour_event("绕行受阻", detour_xy=(point.x, point.y))
                        point, detour_until = goal, None
                        closest = best = math.inf
                        best_t = now
                        travel_best = travel
                        pin = slip_since = None
                    detour = (self._choose_detour(route, (x, y), goal, scale, radius)
                              if radius is not None else None)
                    duration = 3 + 1.5 * failures if failures == 2 else 1.5
                    if radius is None:
                        if duration := self._climb_ration(duration):
                            self._climb(duration, hover=True)
                    else:
                        self._recovery_climb(route.region, duration)
                    if self.flight:
                        self.flight.recovery_floor((x, y))
                    if failures == 2 and detour is None:
                        sample = self.state()
                        if not sample.located or sample.region != route.region:
                            return "stuck"
                        yaw = self.direction.correct(sample.heading)
                        if yaw is not None:
                            offset = 50 if self.lap % 2 == 0 else -50
                            self._turn(angle_diff(bearing(sample.x, sample.y, point.x, point.y)
                                                  + offset, yaw))
                        self.forward(True)
                        self.sleep(1.8)
                        self.forward(False)
                    if detour:
                        point, detour_until = detour, self.clock()+40.
                        closest = best = math.inf
                        best_t = now
                        travel_best = travel
                        pin = slip_since = None
                anchor = window = None
                history.clear()
                best, best_t = math.inf, self.clock()
                travel_best = travel
                # 脱困动作后重新开始计「坐标不变」，免得把脱困期间的静止当成定位冻结。Claude 2026-12-08
                frozen, last_raw = 0, None
                frames.clear()
                pressed_static_since = None
                continue
            self.exact_target = (point.x, point.y)
            steered = False
            if turn and self.owner_replay and riding and state.mounted is True and not severity and self._exact() is not None:
                self._turn(turn)
                steered = True
            # 真实地形按角色现在的位置算，飞回路线途中、偏离路线时一样管高度
            if (self.owner_replay and riding and state.mounted is True and not severity
                    and (self._exact() is not None
                         or not self.owner_rejoining and self._owner_on_line(x, y, scale))):
                if self._owner_replay_tick(x, y, scale, detour_until):
                    if self.exact_gave_up():
                        self.forward(False)
                        return "stuck"
                    history.clear()
                    anchor = window = None
                    if self._exact() is None:
                        pin = None               # 真实地形飞行时升降很勤：老在原地打转，仍要按被困处理
                    continue
            if (not self.owner_replay and detour_until is None and self.touch_probe and riding and state.mounted is True and previous_straight
                    and aligned and not (blocked or predicted or severity or self.flight.awaiting_takeoff)
                    and now >= self.climb_grace and self.touch_probe(state, route, self.remaining_index)):
                history.clear()
                anchor = window = pin = None
                continue
            descent_blocked = False
            drop = 0
            checked_terrain = False
            coverage = False
            clear_ahead = False
            ahead_rise = ahead_rock = 0
            if riding and heading is not None and abs(turn) <= 40:
                if (not self.owner_replay and state.mounted is not False and self.lookahead and (self.flight or now >= self.terrain_ready)
                        and abs(angle_diff(bearing(x, y, point.x, point.y), heading)) <= 30
                        and (self.flight or self.terrain_anchor is None or distance_m(*self.terrain_anchor, x, y, scale) >= 30)):
                    grid = self.lookahead(route.region)
                    if grid is not None and remaining > 0:
                        if self.flight:
                            points = [(x, y), (point.x, point.y)]
                            if detour_until is not None:
                                points.append((goal.x, goal.y))
                            points.extend((wp.x, wp.y) for wp in route.waypoints[self.remaining_index + 1:])
                            rock_m, rise, drop = grid.green_profile(points, 100., scale)
                            obstacles = rock_m <= 30
                            wall = obstacles or grid.green_rise(points, 50., scale)[1] >= 3
                        else:
                            reach = min(22., max(8., speed * 2))
                            fraction = min(1., reach / remaining)
                            end = (x + fraction * (point.x-x), y + fraction * (point.y-y))
                            _, obstacles, rise = grid.segment((x,y), end)
                        clear_ahead = not (rise or obstacles) and self.flight is not None and grid.point(x, y)[0] != 255
                        if self.flight:
                            far_rock, far_rise = grid.green_rise(points, 150., scale)
                            descent_blocked = far_rise > 0 or far_rock <= 150
                            if drop < 2:
                                self.drop_used = False
                            checked_terrain = True
                            self.flight.decay_floor((x, y), scale, clear_ahead and not descent_blocked)
                        ahead_rise, ahead_rock = rise, obstacles
                        duration = (self.flight.correction(rise, obstacles) if self.flight else
                                    min(.8, .25 + .15 * rise + .2 * bool(obstacles)))
                        if ((rise >= (3 if self.flight else 1) or obstacles) and duration > 0 and not probing and not cloud_hold
                                and (not self.flight or state.mounted is True and now >= self.climb_grace)
                                and (seconds := self._climb_ration(3.5 if self.flight and wall else min(duration, .7), (x, y), bool(self.flight and wall)))):
                            hover = bool(self.flight and wall)
                            self.forward(not hover)
                            self.route_event("terrain", route.region, x, y)
                            before = self.flight.height if self.flight else 0.
                            if hover:
                                if self._climb(seconds, hover=True) and (more := self._climb_ration(1.5, (x, y), False)):
                                    self.forward(True)
                                    self._climb(more)
                            else:
                                self._climb(seconds)
                            if self.flight:
                                gained = max(0., self.flight.height - before)
                                self.flight.terrain_credit = min(24., self.flight.terrain_credit + gained)
                            self.terrain_anchor = (x,y)
                            self.terrain_ready = now + 8.
                            self.log(f"前方地形升层 {rise}，岩障 {bool(obstacles)}，"
                                     f"目标 {self.flight.desired:.0f} 米，保底 {self.flight.floor:.0f} 米"
                                     if self.flight else "前方地形上升或有岩障，调整巡航高度")
                            anchor = window = None
                            history.clear()
                            continue
                if not self.owner_replay and not cloud_hold and self._anticipate(x, y, heading, scale, speed):
                    anchor = window = None
                    history.clear()
                    continue
            if self.flight:
                if not checked_terrain:
                    self.flight.decay_floor((x, y), scale, True)
                if self.flight.floor and (not checked_terrain or clear_ahead) and not descent_blocked:
                    lead = SCAN_REACH_M + 2 * speed * max(0., self.flight.cruise_height - self.flight.target) / self.flight.down
                    upcoming = route.waypoints[self.remaining_index:]
                    if detour_until is not None:
                        upcoming = [point, *upcoming]
                    coverage = self.scan_near(state) or self.scan_ahead(state, upcoming, lead)
            vertical_move = False
            if probing:
                anchor = window = None
                if self.probe_start is None:
                    self.probe_start = now
                    self.log("定期触地校准高度：下降到落地")
                    self.route_event("probe", route.region, x, y)
                if now - self.probe_start >= self.probe_max:
                    self.log("触地校准超时，先回升约 15 米")
                    self._climb(15 / self.flight.up)
                    self.last_ground, self.probe_start = self.clock(), None
                else:
                    self._descend(min(self.tick, .6))
            if self.flight and riding and state.mounted is True and now >= self.climb_grace and not probing \
                    and not self.owner_replay:
                correction = self.flight.correction(ahead_rise, rock or ahead_rock, coverage)
                # GPT 86：离开障碍至少八秒，直行且前方已清空，才分步归还。
                refund = 0.
                if (self.flight.cruise_height > self.flight.target + 10 and now - self.last_climb_end >= 10
                        and clear_ahead and not descent_blocked and not (rock or blocked or predicted or severity or turn)
                        and self.descend and now >= max(self.terrain_ready, self.descent_ready)):
                    import time
                    refund = self.flight.give_back(time.monotonic())
                    if self.flight.floor and not coverage:
                        margin = self.flight.cruise_height - self.flight.floor
                        refund = min(refund, self.flight.height - self.flight.raw_goal(self.flight.floor)) if margin > 5 else 0.
                if refund:
                    vertical_move = True
                    before = self.flight.height
                    self.forward(True)
                    self._descend(min(.75, refund / self.flight.down), cruise=True)
                    # 视觉支持的超额高度此前可能未计入；偿还本身不能制造下一拍的虚假补爬。
                    floor = min(before, self.flight.raw_goal(self.flight.target))
                    self.flight.height = max(floor, self.flight.height)
                    self.descent_ready = self.clock() + 3.
                elif correction > 0 and not cloud_hold:
                    vertical_move = True
                    hover = self.flight.desired - self.flight.cruise_height > 20
                    self.forward(not hover)
                    if correction := self._climb_ration(correction, (x, y), hover, fresh=False):
                        self._climb(correction, hover=hover)
                elif (correction < 0 and not descent_blocked and self.descend and not blocked and now >= self.descent_ready
                      and checked_terrain and now - self.last_climb_end >= 10 and self._height_trusted()):
                    vertical_move = True
                    self.forward(True)
                    duration = .75
                    if drop >= 2 and not self.drop_used:
                        duration = min(5., (self.flight.height - self.flight.raw_goal(self.flight.desired)) / self.flight.down)
                        self.drop_used = True
                    self._descend(duration, cruise=True)
                    self.descent_ready = self.clock() + 2.5
            if turn and not steered:
                self._turn(turn)
            if now >= self.climb_grace and not turning and not probing:
                anchor = anchor or (now, x, y)
                window = window or (now, x, y, remaining)
            history.append((now, x, y))
            self.forward(True)
            # 长动作前的位置不代表动作结束时的位置。只允许同一定位帧内起算。
            begun = self.clock()
            if not self.direction.samples and 0 <= begun - now <= .08:
                self.direction.observe(begun, state, True)
            straight = aligned and riding and state.mounted is True
            vmg_interval = (straight and not vertical_move and not severity and not probing
                            and now >= self.climb_grace and not self.takeoff_pending)
            pitch_action = None
            if self.pitch_watch:
                safe = (clean and vmg_interval and not blocked and not predicted and not signal
                        and state.score is not None and state.score >= TRACK_SCORE
                        and detour_until is None and self.denied is None and self.clock()-now <= 1.5
                        and self.vmg.eta is not None and self.vmg.eta >= .35
                        and (not self.straight_controls or self.straight_controls()))
                pitch_action = self.pitch_watch.update(now, self.vmg.ground_speed, self.vmg.nominal, safe)
                if pitch_action == "pending":
                    self.log("怀疑视角漂移，重新放平")
                elif pitch_action == "level":
                    self.pitch_relevel()
                    self.camera_due = self.clock() + 10
                    vmg_interval = False
                    anchor = window = None
                    history.clear()
            if (not pitch_action and self.cruise_camera and straight and previous_straight and not turning
                    and not probing and not vertical_move and now >= self.climb_grace
                    and not severity and now >= self.camera_due):
                self.cruise_camera()
                self.camera_due = self.clock() + 10
            delay = max(0., self.tick - (self.clock() - now)) if probing else self.tick
            if delay:
                self.sleep(delay)
        self.log("单个途径点 180 秒未到达")
        return "stuck"  # 单个途径点 180 秒没到：也按被困处理，交给任务传送

    def _start_owner_actions(self, route):
        """replace 切片沿用原动作列表。保留原动作身份，避免重投影后补两次或把旧下降变成新动作。"""
        previous = getattr(self, "owner_route", None)
        pending = getattr(self, "owner_deferred_down", None)
        offset = getattr(self, "owner_segment_offset", 0)
        start = offset - getattr(self, "_slice_offset", 0)
        self._slice_offset = offset
        last_down = getattr(self, "_last_deferred_s", -math.inf)
        self.owner_actions = owner_actions_for(route)
        self._clear_owner_compensation()
        if not (pending and previous and previous.actions is route.actions and start >= 0
                and previous.region == route.region and previous.name == route.name):
            return
        # 断点切片可能从障碍之后开始，不能把落在切片前的里程截为零。
        path, cum = self._owner_polyline()
        if start < len(path) and previous.waypoints[start] == route.waypoints[0]:
            shift = cum[start]
        elif start >= len(path):
            first = route.waypoints[0]
            shift = cum[-1] + math.dist(path[-1], (first.x, first.y))
        else:
            return
        self._last_deferred_s = last_down - shift
        sources = {a["_source"] for a in pending}
        self.owner_actions = [a for a in self.owner_actions if a["_source"] not in sources]
        self.owner_deferred_down.extend(dict(a, _s=a["_s"] - shift) for a in pending)

    def _clear_owner_compensation(self):
        self.owner_deferred_down = deque()
        self._last_deferred_s = -math.inf
        self._deferred_takeoff_s = None
        self._deferred_trim_m = 0.
        self._trim_release_s = None

    def _check_deferred_position(self, x, y, scale):
        self.owner_deferred_down = deque(a for a in self.owner_deferred_down
                                         if math.dist((x, y), a["_spot"]) * scale <= OBSTACLE_MERGE_M)

    def _reset_owner_compensation(self, x, y, scale):
        self._floor_waiting = False
        self._deferred_trim_m = 0.
        self._trim_release_s = None
        self._deferred_takeoff_s = None
        self._check_deferred_position(x, y, scale)
        if self.owner_deferred_down:
            s, _, _ = _project(*self._owner_polyline(), (x, y),
                               self.remaining_index - 2, self.remaining_index + 2)
            self._deferred_takeoff_s = max(s, self.owner_progress)

    def _owner_boss(self, x, y, scale):
        """最近的地区首领：(米, 标识)。任务没接、没数据或出错时返回 None，回放照旧。"""
        if getattr(self, "_boss_lifted", None) is None:
            self._boss_lifted = set()
        probe = getattr(self, "owner_boss", None)
        if probe is None:
            return None
        try:
            found = probe(getattr(getattr(self, "owner_route", None), "region", None), x, y, scale)
        except Exception:
            return None
        if (not isinstance(found, tuple) or len(found) != 2 or type(found[0]) not in (int, float)
                or not math.isfinite(found[0]) or found[0] < 0):
            return None
        return found

    def _owner_boss_payback(self, boss, protected):
        """确认离开首领范围后最多补回一次，补完必须仍高于贴地下限。"""
        debt = getattr(self, "_boss_debt", 0.)
        if debt <= 0 or protected or boss is None or boss[0] <= OWNER_BOSS_KEEP_M:
            return False
        self._boss_debt = 0.
        seconds = min(OWNER_BOSS_PAYBACK_S, debt * .5)
        latest = _latest_replay_height(getattr(self.flight, "replay_samples", ()), self.clock())
        rate = getattr(self.flight, "down", None)
        if (latest is None or type(rate) not in (int, float) or not math.isfinite(rate)
                or rate <= 0 or latest - seconds * rate <= OWNER_FLOOR_M):
            self.log(f"已离开首领范围，高度读数不够把握，不补回跳过的下降（共 {debt:.1f} 秒）")
            return False
        self.forward(True)
        self._descend(seconds, cruise=True)
        self._owner_forget_height()
        self.log(f"已离开首领范围，补回下降 {seconds:.1f} 秒（之前跳过 {debt:.1f} 秒）")
        return True

    def _owner_step(self, x, y, scale, lead_m=OWNER_ACTION_LEAD_M, stale_m=OWNER_ACTION_STALE_M):
        """飞过的里程到了主人按键的位置就照按：up=空格（hover 时先松 W），down=Ctrl（始终按住 W）。
        里程按当前航点附近的折线投影算，不要求离主人原轨迹 15 米内（航线化简后常偏 20 米以上，实跑漏掉大半）。
        落后太多（>80 米）的旧动作跳过。返回是否执行了动作。"""
        actions = self.owner_actions
        here = self._owner_track(x, y)
        follow = getattr(self, "floor_follow", False)
        # 贴地时不再为首领爬高，也不在首领附近压着不降：航线已绕开领地（主人 2026-12-21）。
        boss = None if follow else self._owner_boss(x, y, scale)
        if boss is not None and boss[0] <= OWNER_BOSS_LIFT_M and boss[1] not in self._boss_lifted:
            self._boss_lifted.add(boss[1])
            self.log(f"前方 {boss[0]:.0f} 米有地区首领，先爬高 {OWNER_BOSS_LIFT_S:.0f} 秒再过去，避免被拉进战斗")
            self.forward(True)
            self._climb(OWNER_BOSS_LIFT_S)
            self._owner_forget_height()
            return True
        self._owner_xy = (x, y)
        if self._owner_floor_lift(here, scale):
            return True
        hit = self._owner_obstacle_pass(scale)
        protected = hit is not None
        # 两棵曾卡住的大树不在网格里，也不在障碍前瞻里：贴地时树前不做地形下降；录制爬升只补到看过树的所需高度上方
        # OWNER_FLOOR_TREE_CAP_M（见下方大树分支，2026-12-22 起）。
        tree_gap = self._owner_tree_ahead(scale) if follow else None
        tree = tree_gap is not None
        if self._owner_boss_payback(boss, protected):
            return True
        self._pause_owner_debt(protected)
        pending = getattr(self, "owner_deferred_down", None)
        if pending is None:
            self.owner_deferred_down = pending = deque()
        lead, stale = lead_m / scale, stale_m / scale
        while pending and pending[0]["_s"] < here - stale:
            pending.popleft()
        takeoff_s = getattr(self, "owner_takeoff_s", None)
        guard = getattr(self, "_deferred_takeoff_s", None)
        guarded = any(s is not None and here - s < OWNER_TAKEOFF_DOWN_SKIP_M / scale
                      for s in (takeoff_s, guard))
        while self.owner_index < len(actions) and actions[self.owner_index]["_s"] < here - stale:
            self.owner_index += 1
        j = self.owner_index
        due = actions[j] if j < len(actions) else None
        climb_due = (due and due["key"] == "up"
                     and due["_s"] <= here + max(lead, OWNER_CLIMB_LEAD_M / scale))
        if pending and not protected and not climb_due and not guarded and pending[0]["_s"] <= here + lead:
            first = pending[0]
            # 同一拍到期的下降也要排队，否则最后一次补降后下一拍就能绕过间距。
            if due and due["key"] != "up" and due["_s"] <= here + lead:
                pending.append(dict(due, _spot=first["_spot"]))
                self.owner_index += 1
            latest = _latest_replay_height(getattr(self.flight, "replay_samples", ()), self.clock())
            seconds = max(.05, min(8., float(first["dur"])))
            if (math.dist((x, y), first["_spot"]) * scale < OBSTACLE_CLEAR_M
                    or (here - getattr(self, "_last_deferred_s", -math.inf)) * scale < OWNER_ACTION_LEAD_M
                    or latest is None or latest - OWNER_FLOOR_M < seconds * self.flight.down):
                return False
            a = pending.popleft()
            self._last_deferred_s = here
            self.log("回放：已过障碍，复核延迟的录制下降")
        elif climb_due or (due and due["key"] != "up" and due["_s"] <= here + lead):
            a = due
            self.owner_index += 1
        else:
            if protected or guarded:
                return False
            return self._owner_trim_back(scale) or (not tree and self._owner_floor_settle(here, scale))
        if a["key"] != "up" and takeoff_s is not None and here - takeoff_s < OWNER_TAKEOFF_DOWN_SKIP_M / scale:
            self.log(f"刚起飞，跳过主人录制下降 {float(a['dur']):.1f} 秒（{j+1}/{len(actions)}）")
            return False
        if a["key"] != "up" and boss is not None and boss[0] <= OWNER_BOSS_KEEP_M:
            self._boss_debt = getattr(self, "_boss_debt", 0.) + float(a["dur"])
            self.log(f"离地区首领 {boss[0]:.0f} 米，跳过主人录制下降 {float(a['dur']):.1f} 秒（{j+1}/{len(actions)}）")
            return False
        if protected and a["key"] != "up":
            pending.append(dict(a, _spot=hit[1]))
            self.log(f"回放：前方有已知障碍，推迟录制下降（{j+1}/{len(actions)}）")
            return False
        floor_cap = None
        if a["key"] == "up":
            room = self._owner_floor_room(here, scale) if follow else None
            # 记过的障碍（遗迹崖边、本机跨趟确认的卡住点）附近照主人的爬升，不因为「网格上够高」就跳过；
            # 内置的两棵大树不算记过的障碍，由下面的大树分支封顶。
            if room is not None and room >= OWNER_FLOOR_SKIP_UP_M and not protected and not tree:
                # 高度由三维地形决定（主人 2026-12-21：一直贴着地形 30 米），已经够高就不再照按录制的爬升。
                # 余量薄时不能跳：实跑凭 2 米余量连跳三次后飞进了网格里没有的障碍。
                self.log(f"三维地形：已比前方所需高度高 {room:.0f} 米，跳过录制爬升 {float(a['dur']):.1f} 秒")
                return False
            if room is not None and tree and not protected:
                # 大树前（不是记过的障碍）：所需高度一直看到树的另一侧，照按的爬升只补到它上方 OWNER_FLOOR_TREE_CAP_M，
                # 不再把段首前挤到一起的几次爬升全叠上去。低于这个高度时仍照主人爬。
                reach = max(self._owner_floor_ahead(), tree_gap + 2 * OWNER_TREE_R_M)
                room = self._owner_floor_room(here, scale, ahead_m=reach)
                rate = self.owner_alt.up * (hover_gain(self) if a.get("hover") else FORWARD_CLIMB_GAIN)
                if room is not None and rate > 0:
                    left = (OWNER_FLOOR_TREE_CAP_M - room) / rate
                    if left < .1:
                        self.log(f"三维地形：大树前已比所需高度高 {room:.0f} 米（上限 {OWNER_FLOOR_TREE_CAP_M:.0f} 米），"
                                 f"跳过录制爬升 {float(a['dur']):.1f} 秒")
                        return False
                    if left < min(8., float(a["dur"])) - .1:
                        floor_cap = left
                        self.log(f"三维地形：大树前录制爬升 {float(a['dur']):.1f} 秒缩短到 {left:.1f} 秒，"
                                 f"只补到所需高度上方 {OWNER_FLOOR_TREE_CAP_M:.0f} 米")
        else:
            room = self._owner_floor_room(here, scale)
            if room is not None and follow:
                # 录制的下降是按着前进降的，实际掉多少说不准，会把推算的高度带偏。贴地时下降统一由地形决定。
                self.log(f"三维地形：下降改由地形决定，不照按录制下降 {float(a['dur']):.1f} 秒")
                return False
            if room is not None and room < float(a["dur"]) * self.owner_alt.down:
                floor_cap = room / self.owner_alt.down
                if floor_cap < .3:
                    self.log(f"三维地形：再降会低于前方地面上方 {self._owner_floor_clearance():.0f} 米，"
                             f"跳过录制下降 {float(a['dur']):.1f} 秒")
                    return False
                self.log(f"三维地形：前方地面较高，录制下降 {float(a['dur']):.1f} 秒缩短到 {floor_cap:.1f} 秒")
        recent = getattr(getattr(self, "flight", None), "visual_recent", None)
        if float(a["dur"]) >= .5:
            self._owner_forget_height()
        if a["key"] == "up":
            self.owner_open_count = 0
            self.owner_settles = self.owner_lifts = self.owner_far_settles = 0
            self._floor_waiting = False
            self.owner_floor_back = None  # 主人自己要爬升，补升的那点不用再降
        duration = max(.05, min(8., float(a["dur"])))
        if floor_cap is not None:
            duration = min(duration, floor_cap)
        if a["key"] == "up":
            hover = bool(a.get("hover"))
            if not hover and OWNER_TRIM_MAX_FRAC > 0 and recent and self.clock() - recent[0] <= 3:
                ref = owner_height_at(self.owner_heights, here, scale)
                excess = recent[1] - (OWNER_OPEN_FLOOR_M if ref is None else ref)
                if (excess >= OWNER_TRIM_EXCESS_M and not self._owner_open_blocked(scale)
                        and not self._owner_floor_tight(scale)):
                    cut = min(OWNER_TRIM_MAX_FRAC * duration, (excess - OWNER_TRIM_KEEP_M) / self.flight.up)
                    if cut > .1 and protected:
                        self._deferred_trim_m = getattr(self, "_deferred_trim_m", 0.) + cut * self.flight.up
                        self._trim_release_s = None
                    elif cut > .1:
                        duration -= cut
                        self.owner_trims = getattr(self, "owner_trims", 0) + 1
                        self.log(f"已比主人高 {excess:.0f} 米，录制爬升缩短 {cut:.1f} 秒")
            self.forward(not hover)
            self._climb(duration, hover=hover)
            self.forward(True)
        else:
            self.forward(True)
            # 主人按 Ctrl 时一直按着 W（两张图 152 次里 151 次）：边飞边降，不是停下垂直降。
            # 之前走的是悬停下降，同样的秒数在原地就降完了，主人滑过去的树/石头回放会撞上（审查 2026-12-11）。Claude
            self._descend(duration, cruise=True)
            if a is not due:
                self._owner_forget_height()  # 短按也须重新测量，不能连续消费同一净空
        if getattr(self, "_deferred_trim_m", 0.):
            # 短按不会清空视觉窗口，期间的读数不能作为过点后再降的依据。
            self._trim_after_t = self.clock()
        index = f"{j+1}/{len(actions)}" if a is due else "过障补回"
        self.log(f"照主人录制{'原地' if a['key']=='up' and a.get('hover') else ''}"
                 f"{'爬升' if a['key']=='up' else '下降'} {duration:.1f} 秒（{index}）")
        return True

    def _owner_trim_back(self, scale):
        """过点后至多修剪一次。只降仍然多出的高度，不能凭保护前的读数盲降。"""
        amount = getattr(self, "_deferred_trim_m", 0.)
        if not amount:
            return False
        if self._trim_release_s is None:
            self._trim_release_s = self.owner_progress
        if (self.owner_progress - self._trim_release_s) * scale > OWNER_ACTION_STALE_M:
            self._deferred_trim_m = 0.
            return False
        recent = self.flight.visual_recent
        if (not recent or recent[0] < self._trim_after_t
                or not 0 <= self.clock() - recent[0] <= OWNER_OPEN_FRESH_S
                or not math.isfinite(recent[1]) or self._owner_key_ahead(scale)
                or self._owner_open_blocked(scale) or self._owner_floor_tight(scale)):
            return False
        ref = owner_height_at(self.owner_heights, self.owner_progress, scale)
        excess = recent[1] - (OWNER_OPEN_FLOOR_M if ref is None else max(OWNER_FLOOR_M, ref))
        self._deferred_trim_m = 0.
        if excess < OWNER_TRIM_EXCESS_M or floor_return_unsafe(self.flight.replay_samples, self.clock()):
            return False
        seconds = min(OWNER_SETTLE_STEP_S, min(amount, excess - OWNER_TRIM_KEEP_M) / self.flight.down)
        self.owner_trims = getattr(self, "owner_trims", 0) + 1
        self.log(f"回放：过障后仍偏高，补做一次修剪，下降 {seconds:.1f} 秒")
        self._owner_forget_height()
        self.forward(True)
        self._descend(seconds, cruise=True)
        self._owner_forget_height()
        return True

    def _owner_takeoff_seconds(self, metres):
        """回放起飞、飞回路线前原地升高 metres 米要按多久。"""
        if self._exact() is not None:
            return self._exact_takeoff_seconds(metres)
        return max(0., metres) / (self.flight.up * hover_gain(self))

    def _owner_takeoff_goal(self):
        ground = self._exact()
        if ground is not None and self.last_route_position is not None:
            return self._exact_takeoff_goal(ground, *self.last_route_position[1:])
        if getattr(self, "owner_cal_goal", None) is not None:
            return self.owner_cal_goal
        if getattr(self, "owner_retry_start", False):
            return OWNER_TAKEOFF_M
        # 新芽第二段 8 米起飞时前 13 点连续受阻，恢复该录制此前的起飞量。
        # 只限这条随包路线，普通自录、其他航段与途中定距校准不跟着加高。
        route = getattr(self, "owner_route", None)
        if route and route.region == "xysg" and route.name == "full-xysg-02" and route.actions:
            return OWNER_TAKEOFF_M
        return OWNER_TAKEOFF_START_M if self.owner_progress < OWNER_TAKEOFF_START_PX else OWNER_TAKEOFF_M

    def _owner_cal_skip(self, scale, reason):
        if hasattr(self, "log") and (self.owner_progress - getattr(self, "owner_cal_quiet_logged_s", -math.inf)) * scale >= 200:
            self.owner_cal_quiet_logged_s = self.owner_progress
            self.log(f"回放：{reason}，跳过落地校准")

    def _owner_obstacle_ahead(self, scale):
        hit = self._owner_obstacle_pass(scale)
        return hit[0] if hit else None

    def _owner_obstacle_pass(self, scale):
        route = getattr(self, "owner_route", None)
        path, cum = getattr(self, "owner_path", None), getattr(self, "owner_cum", None)
        if not route or not path or not cum or not math.isfinite(scale) or scale <= 0:
            return None
        cache_key = (route.region, route.name, id(path), scale)
        refresh = getattr(self, "refresh_obstacles", None)
        if refresh:
            refresh()
        if getattr(self, "_obstacle_passes", None) is None or self._obstacle_key != cache_key:
            self._obstacle_key = cache_key
            rows = [p for p in BUNDLED_OBSTACLES if p["reason"] != "大树"]
            rows.extend(p for p in getattr(self, "local_obstacles", ())
                        if p["segment"] == route.name and p["count"] >= 2)
            spots = [(p["x"], p["y"]) for p in rows if p["region"] == route.region]
            self._obstacle_passes = sorted(obstacle_passes(path, cum, spots, scale))
        speeds = getattr(self, "speeds", None)
        speed = median(v for _, v in speeds) if speeds else CRUISE_SPEED_MPS
        lead = min(120., max(60., 10 * speed))
        here = self.owner_progress
        pos = getattr(self, "last_route_position", None)
        for s, x, y in self._obstacle_passes:
            gap = (s - here) * scale
            if -OBSTACLE_CLEAR_M <= gap <= lead:
                return max(0., gap), (x, y)
            # 段首石拱在首点外，实际飞偏后里程已单调前移，不能用零里程判定已脱离。
            if (s == 0 and -OBSTACLE_MERGE_M <= gap < 0 and pos and pos[0] == route.region
                    and math.dist(path[0], (x, y)) * scale > OBSTACLE_MERGE_M
                    and math.dist(pos[1:], (x, y)) * scale <= OBSTACLE_MERGE_M):
                return 0., (x, y)
        return None

    def _count_obstacle_attempt(self, x, y):
        self._obstacle_attempts += 1
        if self._obstacle_anchor is None:
            self._obstacle_anchor = (x, y)

    def _observe_obstacle_contact(self, now, contact_ok, contact_s, frames):
        """当前接触合格才可计入下一次尝试。两次尝试后仍顶住才上报。"""
        from src.kibo.minimap_cloud import moving
        report = getattr(self, "on_owner_obstacle", None)
        if (not report or not self.owner_replay or self.owner_obstacle_saved
                or not self.last_route_position or not contact_ok or contact_s < 2.5
                or now - max(self.last_restart, self._obstacle_unsafe_t) < OBSTACLE_RECOVERY_S
                or not obstacle_scene_updates(frames) or moving(frames)):
            return False
        if self._obstacle_attempts >= 2:
            self.owner_obstacle_saved = True
            report(self.last_route_position, self.owner_scale, self.owner_route.name,
                   self.owner_segment_offset + self.remaining_index + 1, "反复抬升或侧绕仍受阻")
        return True

    def _owner_tree_ahead(self, scale):
        """沿录制折线往前看，返回到已知大树的里程（米），没有则 None。"""
        route = getattr(self, "owner_route", None)
        spots = OWNER_TREE_SPOTS.get(getattr(route, "region", None), ())
        path, cum = getattr(self, "owner_path", None), getattr(self, "owner_cum", None)
        if not spots or not path or not cum or scale <= 0:
            return None
        from bisect import bisect_right
        here = self.owner_progress
        for gap in range(0, int(OWNER_TREE_AHEAD_M) + 1, 5):
            s = here + gap / scale
            i = bisect_right(cum, s)
            if not 0 < i < len(cum):
                break
            t = (s - cum[i-1]) / ((cum[i] - cum[i-1]) or 1e-9)
            (x, y), (u, v) = path[i-1], path[i]
            point = (x + t*(u-x), y + t*(v-y))
            if any(math.dist(point, spot) * scale <= OWNER_TREE_R_M for spot in spots):
                return float(gap)
        return None

    def _owner_calibrate(self, scale):
        """巡航分支已确认骑乘、定位有效且在线，任务侧停车后再核对安全。"""
        if not self.owner_replay or not self.owner_touch or self.owner_cal_count >= OWNER_CAL_LIMIT:
            return False
        here = self.owner_progress
        if (here < self.owner_cal_retry_s or (here - max(self.owner_takeoff_s or 0., self.owner_cal_s)) * scale < OWNER_CAL_GAP_M
                or (self.owner_cum[-1] - here) * scale < 60
                or self._owner_key_ahead(scale, key="up")
                or self._owner_key_ahead(scale, key="down", min_dur=OWNER_SETTLE_YIELD_DOWN_S)):
            return False
        if self.clock() - max(self.owner_cal_unsafe_t, self.last_climb_end,
                              getattr(self, "owner_wall_t", -math.inf), getattr(self, "owner_lift_t", -math.inf)) < 8:
            return False
        for action in self.owner_actions:
            gap = (action["_s"] - here) * scale
            if gap > OWNER_CAL_CLIMB_GUARD_M:
                break
            limit = OWNER_CAL_CLIMB_GUARD_M if float(action["dur"]) >= OWNER_CAL_CLIFF_S else OWNER_CAL_CLIMB_GUARD_SHORT_M
            if -60. < gap <= limit and action["key"] == "up" and float(action["dur"]) >= 1.5:
                marker = (action["_s"], gap >= 0)
                if getattr(self, "owner_guard_logged", None) != marker and hasattr(self, "log"):
                    self.owner_guard_logged = marker
                    reason = f"前方 {gap:.0f} 米有长爬升" if gap >= 0 else f"刚越过长爬升点 {-gap:.0f} 米"
                    self.log(f"回放：{reason}，跳过落地校准")
                return False
        gap = self._owner_obstacle_ahead(scale)
        if gap is not None:
            self._owner_cal_skip(scale, f"前方 {gap:.0f} 米有已知障碍")
            return False
        tree = self._owner_tree_ahead(scale)
        if tree is not None:
            self._owner_cal_skip(scale, f"前方 {tree:.0f} 米有曾卡住的大树")
            return False
        owner = owner_height_at(self.owner_heights, here, scale)
        if owner is not None and owner > OWNER_CAL_OWNER_MAX_M:
            self._owner_cal_skip(scale, f"主人这里约 {owner:.0f} 米")
            return False
        self.owner_cal_goal = OWNER_CAL_FALLBACK_M if owner is None else max(OWNER_TAKEOFF_START_M, owner)
        self.owner_calibrating = True
        try:
            if not self.owner_touch():
                self._owner_cal_skip(scale, "此处不宜落地（水面/禁探/首领/未骑乘）")
                self.owner_cal_retry_s = here + 80. / scale
                return False
        finally:
            self.owner_calibrating = False
            if not self.takeoff_pending:
                self.owner_cal_goal = None
        self._owner_after_touch()
        # 校准已按主人高度重新建立基准，不再补校准前的高度差。
        self._clear_owner_compensation()
        self.owner_cal_count += 1
        self.owner_cal_s = here
        return True

    @staticmethod
    def _valley_corner_aim(route, point, following, x, y, scale, arrive, aim, offset=0):
        """第 32 点左转近 80°，原地等到入圈再转会冲过手飞线。只提前转向，仍要进入原到点圈。"""
        if (route.name != "full-xysg-03" or route.region != "xysg" or len(route.waypoints)+offset != 56
                or not 0 <= offset <= 28
                or not route.actions or not 6 <= arrive <= 15
                or not arrive < distance_m(x, y, point.x, point.y, scale) <= arrive+8):
            return aim
        dx, dy = following.x-point.x, following.y-point.y
        length = math.hypot(dx, dy)
        if length*scale < 25 or not -115 <= angle_diff(bearing(point.x, point.y, following.x, following.y), aim) <= -45:
            return aim
        # 目标前移不超过半个到点半径，限在入圈前最后约一秒。
        factor = min(5., arrive*.5)/(length*scale)
        return bearing(x, y, point.x+factor*dx, point.y+factor*dy)

    def _valley_ridge(self, scale):
        """按录制编号匹配新芽 3 越岭区间。断点恢复须有确切偏移，且保留足够的进场轨迹。"""
        route = getattr(self, "owner_route", None)
        cum = getattr(self, "owner_cum", None)
        start = getattr(self, "owner_segment_offset", 0)
        if (not route or route.region != "xysg" or route.name != "full-xysg-03"
                or not cum or start < 0 or len(cum)+start != 56
                or (getattr(self, "owner_retry_start", False) and not start)):
            return None
        here = self.owner_progress
        for point in (33, 43):
            if start and point-1-start < 5:
                continue
            offset = (here - cum[point-1-start]) * scale
            end = 110. if point == 43 else 48.
            if point == 43 and end < offset <= 160:
                # 第 43 点后约 133 米开始录制下降。保留到第一条下降指令，
                # 防止刚出测高区旧中位数又触发一次普通补降，紧接着再按录制下降。
                for action in self.owner_actions[self.owner_index:]:
                    ahead = (action["_s"] - here) * scale
                    if ahead > 60 or action["key"] == "up":
                        break
                    if ahead >= 0 and float(action["dur"]) >= .5:
                        end = offset + ahead
                        break
            if -28 <= offset <= end and any(
                    a["key"] == "up" and float(a["dur"]) >= 2.8 and 45 <= (here-a["_s"])*scale <= 215
                    for a in self.owner_actions[:self.owner_index]):
                return point
        return None

    def _valley_short_drop(self, scale, now, floor, ridge=None):
        """新芽 3 高差段的短降。必须同时有两次有效测高和升降积分支持，不能只凭航点号。"""
        route = getattr(self, "owner_route", None)
        if (not route or route.region != "xysg" or route.name != "full-xysg-03" or not route.actions
                or not self.flight or self.flight.height < 90 or not self.descend
                or now - max(self.last_restart, getattr(self, "owner_wall_t", -math.inf)) < 6
                or now - self.last_climb_end < (4 if ridge else 6)):
            return False
        last = getattr(self, "owner_short_drop_at", None)
        if last is not None and (self.owner_progress - last) * scale < 120:
            return False
        samples = self.flight.replay_samples[-2:]
        if len(samples) != 2:
            return False
        (t0, a), (t1, b) = samples
        # 两处峰值往往仅有两帧。第 43 点等到中位数齐全时已经在下坡末端。
        referenced = ridge == 43 and floor > OWNER_CLEAR_M
        threshold = max(90., floor + OWNER_FAR_M)
        if ridge:
            threshold = max(70. if referenced else 75., floor + 25.)
        # 有手飞多帧参考时，允许第一帧略低，仍要求两帧平均至少 80 米。
        required_mean = max(80., floor + 30.) if referenced else floor + 35.
        if (not 0 <= now - t1 <= .8 or not .25 <= t1 - t0 <= 1.5 or min(a, b) < threshold
                or (ridge and (b < max(80., floor + 35.) or (a+b)/2 < required_mean
                               or t0 < self.last_climb_end + 2))
                or max(a, b) > 1.5 * min(a, b) or b < .85 * a):
            return False
        # 第 33 点之后有两次约 0.2 秒的微降。近处按键、爬升、长降仍须让路。
        return not (self._owner_key_ahead(scale, ahead_m=20.)
                    or self._owner_key_ahead(scale, key="up")
                    or self._owner_key_ahead(scale, key="down", min_dur=.5))

    def _owner_settle(self, scale):
        """回放时离地明显偏高（视觉测高中位 ≥60 米）：降回主人这里的高度（没有主人读数时约 25 米）。
        高出 60 米以上算「远高于」：一次最多降 4 秒、隔 6 秒，不占 6 次的次数上限，前方有主人爬升时也降（留 25 米余量）。
        主人 2026-12-12：「还是会飞的太高导致扫不到特殊奇波」——弗利斯第 1 段 6 次用完后停在 100–200 米不再降。"""
        if self._owner_floor_tight(scale):
            return False  # 三维地形显示前方余量不够一次下降（审查 2026-12-21：原来没接上）
        flight = self.flight
        median = getattr(flight, "visual_median", None) if flight else None
        owner = owner_height_at(getattr(self, "owner_heights", None) or [], self.owner_progress, scale)
        floor = max(OWNER_CLEAR_M, owner or 0.)
        now = self.clock()
        early = median is None
        ridge = self._valley_ridge(scale)
        last_ridge = getattr(self, "owner_ridge_drop_at", None)
        if last_ridge is not None and (self.owner_progress - last_ridge) * scale < 90:
            return False  # 等飞过落差再用常规中位数，不能在同一处叠加两种补降
        short_drop = (early or ridge is not None) and self._valley_short_drop(scale, now, floor, ridge)
        if short_drop:
            pair = [v for _, v in flight.replay_samples[-2:]]
            median = mean(pair) if ridge else min(pair)
            early = True  # 只按最近两帧做限时修正，不进入落地重飞分支
        elif ridge:
            return False
        elif early:
            # 新芽第 3 段越过高差时，前 4 次测高已持续偏高。只在近期无撞墙、
            # 前方没有录制动作时提前短降，不触发落地重飞，也不延长单次下降。
            samples = getattr(flight, "replay_samples", ())[-4:]
            if (len(samples) < 4 or not 0 <= now-samples[-1][0] <= .8
                    or now-samples[0][0] > 2.5 or now-getattr(self, "owner_wall_t", -math.inf) < 10
                    or self._owner_key_ahead(scale)):
                return False
            median = min(v for _,v in samples)
            if median < max(90., floor+OWNER_FAR_M) or max(v for _,v in samples) > median*1.5:
                return False
        if self._owner_obstacle_ahead(scale) is not None:
            return False
        if not short_drop and median < max(OWNER_HIGH_M, (owner or 0.) + 35.):
            return False
        excess = median - floor
        far = excess >= OWNER_FAR_M
        recent = getattr(flight, "visual_recent", None)
        if recent and (not 0 <= now - recent[0] <= OWNER_VISUAL_FRESH_S or recent[1] < 45):
            return False
        if now - getattr(self, "owner_settle_t", -1e9) < (OWNER_SETTLE_FAR_GAP_S if far else OWNER_SETTLE_GAP_S):
            return False
        # 原录制即将长降时，补降和落地重飞都要让路，防止叠加下降。
        if self._owner_key_ahead(scale, key="down", min_dur=OWNER_SETTLE_YIELD_DOWN_S):
            return False
        if far:
            # 已经连着降过两次还远高于目标：按秒数降不准（地势在下降、实际下降速度也不稳），直接落地重来。
            # 实跑 2026-12-12 弗利斯第 1 段：4 秒一次的补降连做 10 多次，读数仍在 90–120 米。
            if (not early and getattr(self, "owner_far_settles", 0) >= OWNER_TOUCH_AFTER and getattr(self, "owner_touch", None)
                    and getattr(self, "owner_touches", 0) < OWNER_TOUCH_LIMIT
                    and now - getattr(self, "owner_touch_t", -1e9) >= OWNER_TOUCH_GAP_S
                    and not self._owner_key_ahead(scale, key="up")):
                self.owner_touch_t = now
                if self.owner_touch():
                    self._owner_after_touch()
                    self.owner_touches = getattr(self, "owner_touches", 0) + 1
                    self.owner_far_settles = 0
                    self.owner_settle_t = self.clock()
                    self._owner_forget_height()
                    return True
            if getattr(self, "owner_far_settles", 0) >= OWNER_SETTLE_FAR_LIMIT:
                return False
        elif getattr(self, "owner_settles", 0) >= OWNER_SETTLE_LIMIT:
            return False
        if self._owner_key_ahead(scale, key="up"):
            if not far:
                return False
            excess -= OWNER_CLEAR_M  # 主人马上要爬升（前面有障碍）：只降到比主人高 25 米
        # 一次最多降 2 秒（远高于时 4 秒），隔几秒再按新读数接着降：单个偏高读数一口气降 5 秒曾把人压到废墟地面（04:30 新芽第 1 段）
        limit = OWNER_SETTLE_FAR_STEP_S if far and not early else OWNER_SETTLE_STEP_S
        seconds = max(.3, min(limit, excess / max(1., flight.down)))
        self.owner_settle_t = now
        if far:
            self.owner_far_settles = getattr(self, "owner_far_settles", 0) + 1
        else:
            self.owner_settles = getattr(self, "owner_settles", 0) + 1
        self._owner_forget_height()
        label = "连续测高下限" if early else "视觉测高"
        if short_drop:
            self.owner_short_drop_at = self.owner_progress
            if ridge:
                self.owner_ridge_drop_at = self.owner_progress
            seconds = min(seconds, 1. if ridge and min(pair) < 90 else 1.5)
            label = f"新芽短降：第 {ridge} 点两帧均值" if ridge else "新芽短降：连续测高下限"
        self.log(f"{label} {median:.0f} 米偏高，下降 {seconds:.1f} 秒")
        self.forward(True)
        held = self._descend(seconds)
        if getattr(self, "owner_lost_debt", 0.) > 0:
            self._pay_owner_debt(held)
        self._owner_forget_height()
        return True

    def _owner_open_blocked(self, scale, excess=0.) -> bool:
        """GPT 119：每段只采地图一次，查询时按当前余高判断坡度。"""
        try:
            from bisect import bisect_left

            key = (self.owner_route.name, id(self.owner_cum))
            mask = getattr(self, "_owner_open_mask", None)
            if mask is None or mask[0] != key:
                from .obstacles import regional
                from .terrain import height_levels

                region = self.owner_route.region
                obs, terrain = regional(region, scale), height_levels(region)
                offsets = [(0., 0.)] + [
                    (r * math.cos(i * math.pi / 4) / scale, r * math.sin(i * math.pi / 4) / scale)
                    for r in (OWNER_OPEN_CLEAR_M / 2, OWNER_OPEN_CLEAR_M) for i in range(8)]
                points = []

                def sample(s, x, y):
                    level, rock = terrain.point(x, y) if terrain is not None else (None, False)
                    blocked = rock or level in (4, 5) or (obs is not None and any(
                        obs.contains((x + dx, y + dy)) for dx, dy in offsets))
                    points.append((s, blocked, level if level in (0, 1, 2, 3) else None))

                path, cum = self.owner_path, self.owner_cum
                sample(cum[0], *path[0])
                for i in range(1, len(path)):
                    x, y = path[i-1]
                    u, v = path[i]
                    length = cum[i] - cum[i-1]
                    steps = max(1, math.ceil(length * scale / 8))
                    for j in range(1, steps + 1):
                        t = j / steps
                        sample(cum[i-1] + length*t, x + (u-x)*t, y + (v-y)*t)
                self._owner_open_mask = mask = (key, points)

            points = mask[1]
            base = None
            for i in range(bisect_left(points, (self.owner_progress,)), len(points)):
                s, blocked, level = points[i]
                ahead = (s - self.owner_progress) * scale
                if ahead > OWNER_OPEN_RISE_AHEAD_M:
                    break
                if blocked and ahead <= OWNER_OPEN_AHEAD_M:
                    return True
                if level is not None:
                    if base is None:
                        base = level
                    elif level - base > (2 if excess >= 25 else 1):
                        return True
            return False
        except Exception:
            return True

    def _owner_floor(self):
        """本段路线按三维地形算出的所需高度（terrain_floor.Profile）；没有数据返回 None。"""
        build = getattr(self, "floor_profile", None)
        if build is None:
            return None
        path, cum = self._owner_polyline()
        key = (self.owner_route.name, id(cum))
        cached = getattr(self, "_owner_floor_cache", None)
        if cached is None or cached[0] != key:
            try:
                made = build(self.owner_route.region, path)
            except Exception:
                made = None
            self._owner_floor_cache = cached = (key, made)
            self._owner_floor_lifts = []
            self.log("三维地形：本段按网格保持离地高度，网格没有面的陡坡按两侧地面估高并多留余量" if made is not None
                     else "三维地形：本段没有可用的地形数据，升降照录制")
        return cached[1]

    def _owner_floor_clearance(self):
        from .terrain_floor import CLEARANCE_M
        cached = getattr(self, "_owner_floor_cache", None)
        value = getattr(cached[1], "clearance", None) if cached and cached[1] is not None else None
        return value if type(value) in (int, float) and math.isfinite(value) else CLEARANCE_M

    def _owner_altitude(self, here):
        """(地形, 估计的绝对高度)。画面刚测到离地高度时，用「脚下地面 + 离地」重新定高度；
        脚下没有网格面时地面只是估计，只允许把估计调低。"""
        profile = self._owner_floor()
        if profile is None:
            return None, None
        track = getattr(self, "owner_alt", None)
        if track is None:
            track = self.owner_alt = self._owner_new_track()
        follow = getattr(self, "floor_follow", False)
        if follow and track.value is not None:
            # 贴地模式：落地处用网格定准，之后按升降键时长推算。按键推算会慢慢漂（实跑一段下来
            # 平均偏低 29 米），所以连着几次画面测高都偏向同一边时，往读数那边拉一半（主人 2026-12-22）。
            self._owner_drift_check(profile, track, here)
            return profile, track.value
        # 贴地模式推算作废（蹭到没有面的陡坡）时也走这里：连续两次读数一致、脚下是真实网格面才重新定，
        # 不再等下次落地（实跑 2026-12-22：剩下整段照录制爬升，越飞越高）
        # 单个读数不可信（实跑：相邻两次相差中位 12 米、一成超过 53 米），要最近两次互相印证才用。
        pair = tuple(getattr(getattr(self, "flight", None), "replay_samples", ()) or ())[-2:]
        recent = None
        if (len(pair) == 2 and all(type(v) in (int, float) and math.isfinite(v) for _, v in pair)
                and 0 <= pair[1][0] - pair[0][0] <= OWNER_FLOOR_PAIR_S
                and abs(pair[1][1] - pair[0][1]) < OWNER_FLOOR_AGREE_M):
            recent = pair[1][0], (pair[0][1] + pair[1][1]) / 2
        if (recent and recent[0] != getattr(self, "_owner_alt_stamp", None)
                and 0 <= self.clock() - recent[0] <= OWNER_FLOOR_READING_S
                and not (follow and pair[0][0] < getattr(self, "_owner_moved_t", -math.inf))):
            xy = getattr(self, "_owner_xy", None)  # 航线化简后常偏离几十米，要取脚下而不是航线上的地面
            ground, real = profile.ground_at(*xy, here) if xy else profile.ground(here)
            if ground is not None:
                self._owner_alt_stamp = recent[0]
                value = ground + max(0., recent[1])
                if real or (not follow and (track.value is None or value < track.value)):
                    track.anchor(value)
                    track.fresh = bool(real)  # 只有真实地面上的读数才算测到
        return profile, track.value

    def _owner_drift_check(self, profile, track, here):
        if track.value is None:
            return
        pair = tuple(getattr(getattr(self, "flight", None), "replay_samples", ()) or ())[-2:]
        if not (len(pair) == 2 and all(type(v) in (int, float) and math.isfinite(v) for _, v in pair)
                and 0 <= pair[1][0] - pair[0][0] <= OWNER_FLOOR_PAIR_S
                and abs(pair[1][1] - pair[0][1]) < OWNER_FLOOR_AGREE_M
                and pair[1][0] != getattr(self, "_owner_alt_stamp", None)
                and 0 <= self.clock() - pair[1][0] <= OWNER_FLOOR_READING_S):
            return
        self._owner_alt_stamp = pair[1][0]
        if pair[0][0] < getattr(self, "_owner_moved_t", -math.inf):
            return  # 读数测在上次按键之前，和按键后的推算比会差一整次升降
        xy = getattr(self, "_owner_xy", None)
        ground, real = profile.ground_at(*xy, here) if xy else profile.ground(here)
        if ground is None or not real:
            return
        reading = (pair[0][1] + pair[1][1]) / 2
        # 换了推算（蹭地、落地重新定准）计数从头数（审查 2026-12-22）。同一个推算里跨按键照样累计：记账准的话
        # 按键前后「读数 - 推算」不变，差值越来越大的正是记账误差；原来按一次键就清零，校正一整段只触发一次（实跑 2026-12-22）
        window = [(t, d) for t, d in (getattr(self, "_owner_drift", None) or ()) if t is track]
        window = (window + [(track, ground + max(0., reading) - track.value)])[-OWNER_FLOOR_PULL_N:]
        self._owner_drift = window
        if len(window) < OWNER_FLOOR_PULL_N:
            return
        gaps = [d for _, d in window]
        middle = median(gaps)
        if abs(middle) < OWNER_FLOOR_PULL_MIN_M or not all(d * middle > 0 for d in gaps):
            return
        shift = OWNER_FLOOR_PULL * middle
        track.anchor(track.value + shift)
        track.fresh = False
        self._owner_drift = []
        self.log(f"三维地形：画面测高连续 {len(gaps)} 次比推算{'高' if middle > 0 else '低'}约 {abs(middle):.0f} 米，"
                 f"推算高度校正 {shift:+.0f} 米")

    def _owner_new_track(self):
        """升降速度用设置里按这只坐骑标定的值。参考项目的 4.0 / 6.5 是别的坐骑的，
        实跑反推这只约 8–10 米/秒，照搬会每次多爬一倍。"""
        from .terrain_floor import AltitudeTrack, DOWN_MPS, UP_MPS
        flight = getattr(self, "flight", None)
        up, down = getattr(flight, "up", None), getattr(flight, "down", None)
        ok = lambda v: type(v) in (int, float) and math.isfinite(v) and v > 0
        up, down = up if ok(up) else UP_MPS, down if ok(down) else DOWN_MPS
        return AltitudeTrack(up, max(down, up * OWNER_FLOOR_DOWN_RATIO))

    def _owner_ground_anchor(self, x, y):
        """站在地上（传送落地后、起飞前）：把高度定为脚下网格地面。只在贴地模式用。"""
        if not getattr(self, "floor_follow", False):
            return
        exact = self._exact()
        if exact is not None:
            self._exact_anchor(exact, x, y)
            return
        profile = self._owner_floor()
        try:
            ground = profile.ground_under(x, y) if profile is not None else None
        except Exception:
            ground = None
        if ground is None:
            self.owner_alt = None
            self.log("三维地形：落地处没有网格面，本次起飞后高度未知，升降照录制")
            return
        self.owner_alt = self._owner_new_track()
        self.owner_alt.anchor(ground)
        self.log(f"三维地形：落地处地面 {ground:.0f} 米，从这里开始推算高度")

    def _owner_contact(self, xy=None):
        """顶住了：蹭到坡面时游戏会把角色往上推，按键推算的高度不再可信（主人 2026-12-21）。
        蹭到的那一刻就贴着地面，按那里（xy 是顶住时的位置，正下方没有面时在 8 米内补找）的网格地面重新定准，
        原来高度未知也定；同时记下里程，之后 OWNER_FLOOR_CONTACT_HOLD_M 内不按地形下降。
        没有位置、附近也没有面，就放弃推算：等两次一致的画面读数（脚下是真实网格面）或下次落地再定。只在贴地模式用。"""
        if not getattr(self, "floor_follow", False):
            return
        exact = self._exact()
        if exact is not None:
            if xy:
                self._exact_contact(exact, *xy)
            else:
                self._exact_book().disturb()
            return
        self._owner_contact_s = getattr(self, "owner_progress", None)
        known = getattr(getattr(self, "owner_alt", None), "value", None) is not None
        try:
            profile = self._owner_floor() if xy else None
            ground = profile.ground_under(*xy) if profile is not None else None
        except Exception:
            ground = None
        if ground is None:
            if known:
                self.owner_alt = None
                self.log("三维地形：蹭到障碍或丢了定位，推算的高度不再可信，升降先照录制，"
                         "等画面测高或下次落地再定准")
            return
        self.owner_alt = self._owner_new_track()
        self.owner_alt.anchor(ground)
        self.log(f"三维地形：蹭到地面，按这里的地面 {ground:.0f} 米重新定准高度")

    def _owner_after_touch(self):
        """落地校准做完：触地了就在起飞时按脚下重新定高度；中途中止的，下探没记账、回升却记了，估计作废。"""
        if getattr(self, "takeoff_pending", False):
            self._owner_landed = True
        else:
            self.owner_alt = None

    def _owner_floor_reset(self):
        """新的一段或重试切片：地形剖面、爬升预算、高度估计全部重来。"""
        self._exact_reset()
        self.owner_alt = self._owner_xy = None
        self._owner_drift = []
        self._owner_floor_cache = None
        self._owner_floor_lifts = []
        self._owner_floor_tired = False
        self._owner_landed = False
        self._owner_contact_s = None

    def _owner_floor_tight(self, scale):
        """三维地形显示前方余量不够一次常规下降：画面测高的各种补降、修剪都不做。"""
        try:
            room = self._owner_floor_room(self.owner_progress, scale)
        except Exception:
            return False
        return room is not None and room < OWNER_SETTLE_STEP_S * self.owner_alt.down

    def _owner_follow_active(self, scale):
        """贴地模式且高度、地形都已知：高度只由地形决定。"""
        if not getattr(self, "floor_follow", False):
            return False
        try:
            return self._owner_floor_room(self.owner_progress, scale) is not None
        except Exception:
            return False

    def _owner_replay_tick(self, x, y, scale, detour_until):
        """回放每一拍的升降：录制按键与地形优先；贴地且高度已知时，画面测高的补升补降都停用，
        免得和地形下降来回拉扯（审查 2026-12-21）。高度未知时一切照旧。"""
        exact = self._exact()
        if exact is not None:
            return self._exact_step(x, y, scale, exact)
        if self._owner_step(x, y, scale):
            return True
        follow = self._owner_follow_active(scale)
        return bool((not follow and (self._owner_lift_back(scale) or self._owner_lift(scale)))
                    or (detour_until is None and self._owner_calibrate(scale))
                    or (not follow and self._owner_settle(scale))
                    or (not follow and detour_until is None and self._owner_open_settle(scale)))

    def _owner_floor_ahead(self):
        return OWNER_FLOOR_FOLLOW_AHEAD_M if getattr(self, "floor_follow", False) else OWNER_FLOOR_AHEAD_M

    def _owner_floor_room(self, here, scale, ahead_m=None):
        """比前方所需高度多出多少米；高度或地形未知返回 None（调用方照旧）。ahead_m 不给时按贴地/默认档的前瞻距离。"""
        profile, altitude = self._owner_altitude(here)
        if altitude is None:
            return None
        ahead = self._owner_floor_ahead() if ahead_m is None else ahead_m
        need = profile.need(here, here + ahead / scale)
        return None if need is None else altitude - need

    def _owner_floor_lift(self, here, scale):
        """前方地面比现在的高度所能越过的更高：提前爬升。只会多升，不会多降。"""
        room = self._owner_floor_room(here, scale)
        if room is None or room >= -OWNER_FLOOR_SLACK_M:
            return False
        lifts = self._owner_floor_lifts = [
            (s, t) for s, t in getattr(self, "_owner_floor_lifts", [])
            if (here - s) * scale <= OWNER_FLOOR_BUDGET_SPAN_M]
        if sum(t for _, t in lifts) >= OWNER_FLOOR_BUDGET_S:
            if not getattr(self, "_owner_floor_tired", False):
                self._owner_floor_tired = True
                self.log(f"三维地形：这一带已累计爬升 {OWNER_FLOOR_BUDGET_S:.0f} 秒仍显示不够高，"
                         "可能是高度估计有误，不再继续升，照录制往前")
            return False
        self._owner_floor_tired = False
        hover = -room > OWNER_FLOOR_HOVER_M
        rate = self.owner_alt.up * (hover_gain(self) if hover else FORWARD_CLIMB_GAIN)
        seconds = max(.3, min(OWNER_FLOOR_LIFT_MAX_S, -room / rate))
        lifts.append((here, seconds))
        self.log(f"三维地形：前方 {self._owner_floor_ahead():.0f} 米内地面更高，还差 {-room:.0f} 米，"
                 f"{'停下原地' if hover else '边飞边'}爬升 {seconds:.1f} 秒")
        self.forward(not hover)
        self._climb(seconds, hover=hover)
        self.forward(True)
        self._owner_forget_height()
        return True

    def _owner_floor_agl(self, x, y):
        """按三维地形推算的离地高度（米）；没有地形或高度未知返回 None。状态栏和跑图记录共用。"""
        if self._exact() is not None:
            return self._exact_agl(x, y)
        cached, track = getattr(self, "_owner_floor_cache", None), getattr(self, "owner_alt", None)
        if (not getattr(self, "owner_replay", False) or not cached or cached[1] is None
                or track is None or track.value is None):
            return None
        try:
            ground, _ = cached[1].ground_at(x, y, self.owner_progress)
        except Exception:
            return None
        return None if ground is None else float(track.value - ground)

    def _owner_floor_text(self, x, y):
        """大地图状态栏用：按三维地形算的离地高度。没有地形或高度还没测到返回 None，沿用原来的估计。"""
        agl = self._owner_floor_agl(x, y)
        return None if agl is None else f"离地约 {max(0., agl):.0f} 米（按三维地形）"

    def _owner_floor_settle(self, here, scale):
        """比前方所需高度高出不少：降向离地 30 米（主人 2026-12-21：「飞的好高啊」「一直贴着地形 30 米」，
        不管录制时飞多高）。只在高度是刚测到的时候降，降完等画面重新测高。
        按着前进时按下降几乎不掉高度（实跑：降 2 秒只掉 1 米），所以停下来垂直降。"""
        if not getattr(self, "floor_follow", False):
            return False  # 默认只升不降；主动下降是试验开关
        mark = getattr(self, "_owner_contact_s", None)
        if mark is not None and (here - mark) * scale < OWNER_FLOOR_CONTACT_HOLD_M:
            return False  # 刚顶住抬升过：网格比实际矮，按网格降回去会再蹭到
        room = self._owner_floor_room(here, scale)
        if room is None:
            return False
        drop = room - OWNER_FLOOR_KEEP_M
        if drop < OWNER_FLOOR_BACK_MIN_M:
            return False
        seconds = min(OWNER_FLOOR_DOWN_MAX_S, drop / self.owner_alt.down)
        self.log(f"三维地形：比前方所需高度高出 {room:.0f} 米，停下垂直下降 {seconds:.1f} 秒")
        self.forward(False)
        self._descend(seconds)
        self.forward(True)
        self._owner_forget_height()
        return True

    def _owner_rejoin_goal(self, region, here, there):
        """飞回路线前要升到的高度。网格读不到沿途地面时沿用固定高度。"""
        probe = getattr(self, "rejoin_rise", None)
        try:
            rise = probe(region, here, there) if probe else None
        except Exception:
            rise = None
        if type(rise) not in (int, float) or not math.isfinite(rise):
            return OWNER_HIGH_M
        if getattr(self, "floor_follow", False):
            # 贴地档按贴地离地高度越障（实跑 2026-12-22：按固定 30 米净空、至少 60 米，分块传送后升到 105 米）
            try:
                build = getattr(self, "_owner_floor", None)
                if build:
                    build()  # 先建好本段剖面，离地高度取设置值
                clearance = float(self._owner_floor_clearance())
            except Exception:
                clearance = OWNER_REJOIN_CLEAR_M
            if math.isfinite(clearance) and clearance > 0:
                return min(OWNER_REJOIN_MAX_M, max(clearance, rise + clearance))
        return min(OWNER_REJOIN_MAX_M, max(OWNER_HIGH_M, rise + OWNER_REJOIN_CLEAR_M))

    def _owner_downhill(self, scale):
        """沿折线每 2 米采样，确认已经进入低层。未知格不算低地，奶油色内部不分高低。"""
        from bisect import bisect_right
        from .terrain import height_levels

        path, cum = self.owner_path, self.owner_cum
        if not cum or len(cum) < 2 or scale <= 0:
            return False
        here = self.owner_progress
        if any(a["key"] == "up" and float(a["dur"]) >= 1.5
               and -OWNER_OPEN_UP_BEHIND_M <= (a["_s"] - here) * scale <= OWNER_OPEN_UP_LONG_M
               for a in self.owner_actions or ()):
            return False
        grid = height_levels(self.owner_route.region)
        if grid is None:
            return False

        def sample(offset):
            s = here + offset / scale
            i = bisect_right(cum, s)
            if not 0 < i < len(cum):
                return None
            t = (s - cum[i-1]) / (cum[i] - cum[i-1])
            x, y = path[i-1]
            u, v = path[i]
            level, rock = grid.point(x + t*(u-x), y + t*(v-y))
            return min(level, 4) if not rock and 0 <= level <= 5 else None

        # 当前和前方必须连续可读且无反坡，不能仅因远处出现低地就提前下降。
        low = [sample(d) for d in range(0, 10, 2)]
        if None in low or max(low) >= 4 or max(low) > low[0]:
            return False
        # 身后 48 米内至少有一段连续 8 米的高地，排除孤立色块。
        streak = 0
        for d in range(-2, -50, -2):
            level = sample(d)
            streak = streak + 1 if level is not None and level > max(low) else 0
            if streak >= 5:
                return True
        return False

    def _owner_open_settle(self, scale):
        """近期有效测高持续偏高才悬停补降一步。每个高读数循环只计首个拦截原因。"""
        flight = getattr(self, "flight", None)
        if (OWNER_OPEN_LIMIT <= 0 or not flight or not self.owner_replay or self.takeoff_pending
                or getattr(self, "owner_rejoining", False) or self._owner_floor_tight(scale)):
            return False
        now = self.clock()
        if not hasattr(self, "_open_misses"):
            self._open_misses = deque()
            self._open_report_t = now
        misses = self._open_misses
        while misses and misses[0][0] < now - 60:
            misses.popleft()
        if misses and now - self._open_report_t >= 60:
            counts = Counter(reason for _, reason in misses)
            self.log("开阔地补降未触发原因（近 1 分钟）：" +
                     "，".join(f"{reason} {count}" for reason, count in counts.most_common()))
            self._open_report_t = now
            misses.clear()

        samples = getattr(flight, "replay_samples", ())
        if not samples or samples[-1][1] < OWNER_OPEN_FLOOR_M + OWNER_OPEN_TRIGGER_M:
            return False
        here = self.owner_progress
        near = owner_height_max(self.owner_heights, here, scale)
        target = max(OWNER_FLOOR_M, OWNER_OPEN_FLOOR_M, (near or 0.) + OWNER_OPEN_MARGIN_M)
        if samples[-1][1] < target + OWNER_OPEN_TRIGGER_M:
            return False

        def reject(reason):
            misses.append((now, reason))
            return False

        if self._owner_obstacle_ahead(scale) is not None:
            return reject("已知障碍")
        if getattr(self, "owner_open_count", 0) >= OWNER_OPEN_LIMIT:
            return reject("次数已满")
        if here < getattr(self, "owner_open_block_s", -math.inf):
            return reject("退避中")
        if getattr(self, "owner_floor_back", None) is not None:
            return reject("贴树待降回")
        lo, reason = owner_open_low(samples, now, target)
        if reason:
            return reject(reason)
        excess = lo - target
        # 沿用地形判定的 25 米余高分界。只忽略远处不足 1.5 秒的短升，近处仍保留。
        long_up = 1.5 if excess >= 25 else 1.
        if (self._owner_key_ahead(scale, OWNER_OPEN_UP_LONG_M, "up", long_up)
                or self._owner_key_ahead(scale, OWNER_OPEN_UP_NEAR_M, "up", .3)):
            return reject("前方爬升")
        if self._owner_key_ahead(scale, OWNER_OPEN_DOWN_M, "down", 1.):
            return reject("前方下降")
        if any(a["key"] == "up" and float(a["dur"]) >= 1.5
               and 0 <= (here - a["_s"]) * scale <= OWNER_OPEN_UP_BEHIND_M
               for a in self.owner_actions or ()):
            return reject("刚过长爬升")
        for attr, reason in (("last_climb_end", "刚爬升"), ("owner_wall_t", "刚碰障"),
                             ("owner_lift_t", "刚补升"), ("owner_cal_unsafe_t", "定位或通行异常")):
            if now - getattr(self, attr, -math.inf) < OWNER_OPEN_QUIET_S:
                return reject(reason)
        last = max(getattr(self, "owner_open_t", -math.inf), getattr(self, "owner_settle_t", -math.inf))
        if now - last < OWNER_OPEN_GAP_S:
            return reject("补降间隔")
        ridge = getattr(self, "owner_ridge_drop_at", None)
        if self._valley_ridge(scale) is not None or (ridge is not None and 0 <= (here - ridge) * scale <= 90):
            return reject("越岭保护")
        downhill = self._owner_open_blocked(scale, excess)
        if downhill:
            if getattr(self, "owner_downhill_count", 0) >= OWNER_DOWNHILL_LIMIT:
                return reject("下坡次数已满")
            if not self._owner_downhill(scale):
                return reject("障碍或地形")
        step = 1. if downhill else OWNER_OPEN_STEP_S
        sec = min(step, excess / flight.down)
        if sec < OWNER_OPEN_STEP_MIN_S:
            return reject("安全降幅不足")
        self.forward(True)
        held = self._descend(sec)
        if getattr(self, "owner_lost_debt", 0) > 0:
            self._pay_owner_debt(held)
        self._owner_forget_height()
        self.owner_open_t, self.owner_open_s = now, here
        self.owner_open_count = getattr(self, "owner_open_count", 0) + 1
        if downhill:
            self.owner_downhill_count = getattr(self, "owner_downhill_count", 0) + 1
        label = "下坡" if downhill else "开阔地"
        near_txt = "无读数" if near is None else f"{near:.0f} 米"
        self.log(f"{label}补降：视觉测高 {lo:.0f} 米（主人附近 {near_txt}，目标 {target:.0f}），下降 {held:.1f} 秒")
        if getattr(self, "record_flight", None):
            self.record_flight(open_settle_held=held, open_settle_low=lo, open_settle_target=target)
        return True

    def _owner_polyline(self):
        if self.owner_path is None:
            path = [(w.x, w.y) for w in self.owner_route.waypoints]
            cum = [0.]
            for a, b in zip(path, path[1:]):
                cum.append(cum[-1] + math.dist(a, b))
            self.owner_path, self.owner_cum = path, cum
        return self.owner_path, self.owner_cum

    def _owner_track(self, x, y):
        """按当前位置更新沿路线里程（单调不倒退）。主人最后一个按键之后也要继续更新（审查 2026-12-10）。"""
        self._owner_polyline()
        idx = getattr(self, "remaining_index", 0) or 0
        here, _, _ = _project(self.owner_path, self.owner_cum, (x, y), idx - 2, idx + 2)
        self.owner_progress = max(here, self.owner_progress)
        return self.owner_progress

    def _owner_on_line(self, x, y, scale):
        """离主人折线 40 米内才照主人升降/补升（主人 2026-12-11：脱困传送到 366 米外再飞回来时，
        途中照按了主人在航点那边的下降，撞进崖下）。"""
        self._owner_track(x, y)
        idx = getattr(self, "remaining_index", 0) or 0
        _, d, _ = _project(self.owner_path, self.owner_cum, (x, y), idx - 2, idx + 2)
        return d * scale <= OWNER_ON_LINE_M

    def _owner_key_ahead(self, scale, ahead_m=60., key=None, min_dur=0.):
        limit = self.owner_progress + ahead_m / scale
        for a in (self.owner_actions or [])[self.owner_index:]:
            if a["_s"] > limit:
                break
            if key is None or (a["_s"] >= self.owner_progress and a["key"] == key
                               and float(a.get("dur", 0)) >= min_dur):
                return True
        return False

    def _owner_lift(self, scale):
        """主人在这一带飞得比我们高 15 米以上（录制画面测得）且最近视觉测高新鲜：提前补升。
        主人过崖、风车塔一带靠抬头升高，录制里只有空格段（实跑 2026-12-10 弗利斯第 2 段离地 14–22 米，主人 40–65 米）。"""
        flight = getattr(self, "flight", None)
        recent = getattr(flight, "visual_recent", None) if flight else None
        heights = getattr(self, "owner_heights", None) or []
        if not recent:
            return False
        now = self.clock()
        stamp, current = recent
        if now - stamp > OWNER_VISUAL_FRESH_S or now - getattr(self, "owner_lift_t", -1e9) < OWNER_CLIMB_GAP_S:
            return False
        if getattr(self, "owner_lifts", 0) >= OWNER_LIFT_LIMIT or self._owner_key_ahead(scale):
            return False  # 前方有主人按键就交给主人，免得补升后再照录制爬一遍
        owner = owner_height_at(heights, self.owner_progress, scale) if heights else None
        if owner is not None and owner - current >= OWNER_CLIMB_GAP_M:
            target, why = owner, f"主人这里约 {owner:.0f} 米"
        elif current < OWNER_FLOOR_M:
            target, why = max(OWNER_FLOOR_TARGET_M, owner or 0.), "贴树太低"
        else:
            return False
        seconds = max(.3, min(OWNER_CLIMB_MAX_S, (target - current) / max(1., flight.up)))  # 按 1.0.7：森林里补升要足（2026-12-12 实跑 ×1.5 后贴树 13–17 米）
        self.owner_lift_t = now
        self.owner_lifts = getattr(self, "owner_lifts", 0) + 1
        self._owner_forget_height()
        self.log(f"视觉测高 {current:.0f} 米，{why}，补升 {seconds:.1f} 秒")
        if why == "贴树太低":
            self.owner_open_block_s = self.owner_progress + OWNER_OPEN_BACKOFF_M / scale
            back = getattr(self, "owner_floor_back", None)
            total = seconds * flight.up + (back[1] if back else 0.)
            self.owner_floor_back = (self.owner_progress + OWNER_FLOOR_BACK_M / scale, total)
        self.forward(True)
        self._climb(seconds)
        self._owner_forget_height()  # 升的过程中读数不准，升完再作废一次
        return True

    def _owner_combat_escape(self, state):
        check = getattr(self, "owner_in_combat", None)
        if self.owner_replay and state.mounted is False and check and check():
            self.forward(False)
            self.log("回放：战斗中无法骑乘，直接传送脱困")
            return True
        return False

    def _owner_rejoined(self, now, x, y, scale, remaining):
        previous = self.owner_motion
        start = now
        if previous is not None:
            since, last, px, py = previous
            # 定位刷新可能慢于导航循环。重复帧不算进展，也不能用来结束越障。
            if distance_m(px, py, x, y, scale) < .5:
                if now - last < .75:
                    return False
            elif now - last <= 1.5:
                start = since
        self.owner_motion = (start, now, x, y)
        return remaining <= OWNER_REJOIN_M and now - start >= 3

    def _owner_already_high(self, now):
        samples = getattr(self.flight, "replay_samples", ())[-3:]
        return (len(samples) == 3 and 0 <= now - samples[-1][0] <= .8
                and now - samples[0][0] <= 2.5
                and samples[0][0] < samples[1][0] < samples[2][0]
                and all(math.isfinite(v) and v >= OWNER_HIGH_M for _, v in samples))

    def _owner_wall_lift(self, scale, *, blind=False, xy=None):
        """回放顶住不动（主人 2026-12-11：「这里卡住了，这里需要往上抬升」）：按着前进往上抬升翻过去，
        同一航点最多 3 次，之后交给原有脱困。"""
        flight = self.flight
        if not flight:
            return False
        exact = self._exact()
        if exact is not None and not blind and xy:
            return self._exact_lift(*xy, scale, exact)
        key = getattr(self, "remaining_index", None)
        previous, used = getattr(self, "_wall_budget", (None, 0))
        count = used if previous == key else 0
        if count >= OWNER_WALL_LIFTS:
            return False
        if self._owner_already_high(self.clock()):
            self.forward(False)
            self.log("回放：连续测高偏高，不叠加爬升，等待定位或侧绕")
            return False
        duration = self._climb_ration(4. if getattr(self, "owner_rejoining", False) and not blind else OWNER_WALL_LIFT_S, xy, hover=blind)
        if not duration:
            return False
        self.forward(False)
        if not blind:
            self.sleep(OWNER_REPRESS_S)
            self.forward(True)
        self.owner_motion = None
        self._wall_budget = (key, count + 1)
        if not blind:
            previous, lifts = getattr(self, "owner_wall_lifts", (None, 0))
            self.owner_wall_lifts = (key, lifts + 1 if previous == key else 1)
        self.owner_wall_t = self.clock()
        if (OWNER_OPEN_LIMIT > 0 and getattr(self, "owner_open_s", None) is not None
                and (self.owner_wall_t - self.owner_open_t <= OWNER_OPEN_BACKOFF_S
                     or (self.owner_progress - self.owner_open_s) * scale <= OWNER_OPEN_BACKOFF_DIST_M)):
            self.owner_open_block_s = self.owner_progress + OWNER_OPEN_BACKOFF_M / scale
            self.log("开阔地补降后碰到障碍，之后 300 米不再补降")
        self._owner_forget_height()
        self._owner_contact(xy=None if blind else xy)
        if blind:
            self.last_blind_rise = self._climb(duration, hover=True, check_rise=True)
            if self.last_blind_rise:
                self._book_owner_debt()
            else:
                self.log("回放：悬停抬升未确认，停止盲升，等待定位")
        else:
            self.log(f"回放：顶住不动，往上抬升 {duration:.0f} 秒再继续（第 {count + 1} 次）")
            self._climb(duration)
            self.forward(True)
        self._owner_forget_height()
        return True

    @staticmethod
    def _back_clearance(region, x, y, scale):
        # 缺方向时无法预测后退方位，给所有方向都留出 24 米和正常边界余量。
        from src.kibo.boundary import MARGIN_M, inside
        return inside(region, x, y, scale, margin_m=MARGIN_M+24)

    def _side_back_sample(self, origin, scale, before):
        """先按原时序采两拍。只在松键后补采，不补按后退或重启定位。"""
        from src.kibo.boundary import inside
        previous = None
        start = self.clock()
        for i in range(16):
            self.sleep(.25 if not i else .3)
            sample = self.state()
            elapsed = self.clock() - start
            located = sample.located and sample.region == origin.region
            mounted = getattr(sample, "mounted", None)
            dist = distance_m(origin.x, origin.y, sample.x, sample.y, scale) if located else None
            if self.record_flight:
                self.record_flight(side_back_s=round(elapsed, 3), side_back_m=dist,
                                   side_back_heading=getattr(sample, "heading", None),
                                   side_back_origin=origin.heading, side_back_mounted=mounted,
                                   side_back_bearing=bearing(sample.x, sample.y, origin.x, origin.y)
                                   if located else None)
            if (elapsed > 5 or mounted is False or (sample.located and not located)
                    or located and (not math.isfinite(dist) or dist > 24
                                    or not inside(sample.region, sample.x, sample.y, scale))):
                return None
            score = getattr(sample, "score", None)
            if (not located or mounted is not True or sample.heading is None
                    or score is None or not math.isfinite(score) or score < TRACK_SCORE):
                self._interrupt_obstacle_learning(self.clock())

            usable = (_side_position(sample, origin.region) and dist >= 1
                      and _side_advanced(origin, sample))
            repeated = previous is not None and usable and not _side_advanced(previous, sample)
            if repeated and previous.fix_at != getattr(sample, "fix_at", None):
                return None
            pair = previous is not None and usable and not repeated
            if pair and _back_confirmed(origin, previous, sample, scale, side=True):
                return sample
            # 第五拍后只给已看到退路地形平移的情况留出重获窗口。
            if pair or i == 4:
                shift = _back_shift(before, _back_terrain(self.frame())) if before is not None else None
                if pair and shift is not None and _back_confirmed(
                        origin, previous, sample, scale, side=True, shift=shift):
                    self._interrupt_obstacle_learning(self.clock())
                    self.log("回放：短退地形平移与两次定位一致，按退前方向核对转镜")
                    return sample
                if i == 4 and (shift is None or abs(angle_diff(bearing(*shift, 0, 0), origin.heading)) > 50):
                    return None
            if not repeated:
                previous = sample if usable else None
        return None

    def _verify_side_turn(self, sample, target, scale, reference):
        """返回短探依据。悬停箭头不测镜头，缺匹配与明确反向分开处理。"""
        angle = angle_diff(target, reference)
        stepped = self.frame is not None and 35 <= abs(angle) <= 90
        count = math.ceil(abs(angle) / 8) if stepped else 1
        step = angle / count
        ppd = self.pixels_per_degree
        pixels = round(step * ppd) if ppd else None
        # 未转镜时 correct 沿用退前箭头，另要求上次稳定航迹与它相符。不能用本次发令播种。
        tolerance = 1 if self.direction.turned else 10
        anchored = (self.direction.region == sample.region and self.direction.yaw is not None
                    and abs(angle_diff(reference, self.direction.yaw)) <= tolerance
                    and ppd is not None and ppd > 0)
        start = self.clock()
        first = last = self.frame() if stepped else None
        bands = _side_bands(first)
        initial = before = turn_background(first) if stepped else None
        shifts, veto, samples = [], [], []
        for _ in range(count):
            self._turn(step)
            if not stepped:
                break
            self.sleep(.25)
            pose = self.state()
            same = pose.located and pose.region == sample.region
            drift = distance_m(sample.x, sample.y, pose.x, pose.y, scale) if same else None
            tick = dict(s=round(self.clock() - start, 3), same_region=bool(same),
                        mounted=getattr(pose, "mounted", None), heading=getattr(pose, "heading", None),
                        yaw=self.direction.yaw, drift_m=drift)
            samples.append(tick)
            if not _side_position(pose, sample.region) or not drift <= 3:
                if self.record_flight:
                    self.record_flight(side_turn_samples=samples, side_turn_step_deg=step,
                                       side_turn_veto=["定位、骑乘或漂移失效"])
                self.log("回放：侧绕转镜中定位或骑乘失效，保持悬停")
                return None
            last = self.frame()
            after = turn_background(last)
            prior = len(veto)
            dx = turn_response(before, after, veto=veto, diagnostic=tick)
            shifts.append(dx)
            rate = -dx / step if dx is not None else None
            # 1080p 实测每 8° 约 54–58 像素（按 640 宽）。仅容许缺测。
            # 12-20 新芽对比趟 3 次侧绕方向都对，幅度稳定在每度 4.2–5.3 像素（远景视差），全被旧下限 5 拦下后转入传送。
            if rate is not None and not SIDE_TURN_RATE_MIN <= rate <= 9:
                veto.append("方向或幅度不符")
            tick.update(dx=dx, px_per_deg=rate, veto=veto[prior:])
            before = after

        yaw = self.direction.yaw
        changed = bool(stepped and _side_view_changed(bands, _side_bands(last)))
        evidence = ""
        if stepped and not veto:
            if None not in shifts:
                evidence = "逐步地标"
            elif changed and _same_side_landmarks(initial, before):
                veto.append("两侧地标仍在原处")
            elif changed and anchored and abs(angle_diff(target, yaw)) <= tolerance:
                evidence = "镜头意图"
        if self.record_flight and self.frame:
            self.record_flight(side_turn_reference=reference, side_turn_target=target % 360,
                               side_turn_step_px=pixels, side_turn_steps=count, side_turn_yaw=yaw,
                               side_turn_samples=samples, side_turn_step_deg=step, side_turn_anchored=anchored,
                               side_turn_shifts=shifts, side_turn_changed=changed, side_turn_veto=veto,
                               side_turn_evidence=evidence, side_turn_s=round(self.clock() - start, 3))
        if veto:
            self.log("回放：侧绕转镜响应与指令不符，保持悬停")
            return None
        return evidence

    def _side_heading_recheck(self, pose, scale, inspect):
        """短按已结束。只给暂缺或滞后的箭头一次双新帧复核，不重发动作。"""
        check = inspect(pose)
        if (check["veto"] not in (["缺朝向"], ["机体未对准"])
                or abs(check.get("error_deg", 0.)) > 60 or _side_age(pose) is None):
            return pose, check
        observations = check["recheck"] = []
        deadline = self.clock() + OWNER_SIDE_RECHECK_S
        last, confirmed = pose, None
        for _ in range(4):
            if self.clock() + .2 > deadline:
                break
            self.sleep(.2)
            if self.clock() > deadline:
                observations.append({"veto": ["复核超时"]})
                break
            fresh = self.state()
            if self.clock() > deadline:
                observations.append({"veto": ["复核超时"]})
                break
            if (not _side_position(fresh, pose.region) or _side_age(fresh) is None
                    or fresh.fix_at < last.fix_at or fresh.t < last.t):
                observations.append({"veto": ["定位、骑乘或时间失效"]})
                break
            if fresh.fix_at == last.fix_at:
                observations.append({"veto": ["重复定位帧"]})
                continue
            drift = distance_m(pose.x, pose.y, fresh.x, fresh.y, scale)
            score = getattr(fresh, "score", None)
            if (not drift <= 2 or score is None or not math.isfinite(score) or score < TRACK_SCORE):
                observations.append({"veto": ["漂移或定位分数异常"], "drift_m": drift})
                break
            result = inspect(fresh)
            observations.append(dict(result, drift_m=drift))
            if result["veto"]:
                if result["veto"] != ["缺朝向"]:
                    break
                confirmed = None
            else:
                if (confirmed is not None and abs(angle_diff(fresh.heading, confirmed.heading)) <= 10
                        and distance_m(confirmed.x, confirmed.y, fresh.x, fresh.y, scale) <= 2):
                    self.log("回放：松键后的两帧新定位确认朝向")
                    return fresh, dict(result, initial_veto=check["veto"], recheck=observations)
                confirmed = fresh
            last = fresh
        return pose, check

    def _owner_side_escape(self, state, point, scale):
        """先短退，再用两次同区定位核对退距、方向和骑乘状态。返回值仅表示消耗了一次尝试。"""
        if (not self.flight or not self.reverse or not state.located or state.heading is None
                or not math.isfinite(state.heading) or not _side_position(state, state.region)
                or self.direction.region not in (None, state.region)
                or scale is None or not math.isfinite(scale) or scale <= 0
                or not self._back_clearance(state.region, state.x, state.y, scale)):
            return False
        key = getattr(self, "remaining_index", None)
        count = self.owner_side_escapes[1] if getattr(self, "owner_side_escapes", (None, 0))[0] == key else 0
        if count >= OWNER_SIDE_ESCAPES:
            return False
        self.owner_side_escapes = (key, count + 1)
        side = "左" if count == 0 else "右"
        self.log(f"回放：前方受阻，准备从{side}侧绕开（第 {count + 1} 次）")
        self.forward(False)
        self.direction.interrupt()
        reference = self.direction.correct(state.heading)
        before = _back_terrain(self.frame()) if self.frame else None
        self.reverse(OWNER_SIDE_BACK_S)
        sample = self._side_back_sample(state, scale, before)
        if sample is None:
            self.owner_wall_t = self.clock()
            self._interrupt_obstacle_learning(self.owner_wall_t)
            self._owner_forget_height()
            self.log("回放：侧绕短退未确认，停止前进，保留定位")
            return True
        acquired = self.clock()
        self.log("回放：短退确认位移，开始水平侧绕")
        target_candidates = tuple(
            bearing(sample.x, sample.y, point.x, point.y) + candidate
            for candidate in (-OWNER_SIDE_ANGLE, OWNER_SIDE_ANGLE)
        )
        offset = -OWNER_SIDE_ANGLE if count == 0 else OWNER_SIDE_ANGLE
        target = target_candidates[count]
        selector = self.owner_side_selector
        if selector is not None:
            try:
                selected = selector(
                    sample.region,
                    (float(sample.x), float(sample.y)),
                    float(scale),
                    target_candidates,
                    CRUISE_SPEED_MPS * OWNER_SIDE_FORWARD_S,
                )
                if selected is None:
                    # 网格按步行标准筛侧向，飞行时常常两边都不给。它只做优先建议，不再把侧绕整个否掉，
                    # 否则只能原地等到传送脱困（12-19、12-20 两趟各两次）。
                    self.log("回放：三维网格没给出更好的方向，按原顺序侧绕")
                else:
                    if not math.isfinite(float(selected)):
                        raise ValueError("三维脱困方向无效")
                    target = next(
                        candidate for candidate in target_candidates
                        if abs(angle_diff(float(selected), candidate)) <= 1.e-6
                    )
                    offset = target - bearing(sample.x, sample.y, point.x, point.y)
            except Exception as error:
                self._interrupt_obstacle_learning(self.clock())
                self._owner_forget_height()
                self.log(f"回放：三维侧绕方向未确认，停止前进（{error}）")
                return True
        # 转向命令可能没有生效。无确认时不要再对着原来的山壁按前进。
        def aligned(s):
            return (_side_position(s, sample.region)
                    and s.heading is not None and math.isfinite(s.heading)
                    and abs(angle_diff(target, s.heading)) <= 20)

        # 必须在发令前判断。_turn 会同步累加 yaw，不能用指令本身证明转镜成功。
        completed = False
        already_aimed = (self.direction.turned and self.direction.yaw is not None
                         and abs(angle_diff(target, self.direction.yaw)) <= 20)
        try:
            started = self.clock()
            # 先用实测退路反推接触方向。无效候选不转镜，不让指令污染下一次的镜头参照。
            wall = bearing(sample.x, sample.y, state.x, state.y)
            side_sign = 1 if offset > 0 else -1
            clearance = distance_m(sample.x, sample.y, state.x, state.y, scale)
            gap = side_sign * angle_diff(target, wall)
            age = _side_age(sample)
            if age is not None:
                age += started - acquired
            if self.record_flight and self.frame:
                self.record_flight(side_turn_plan=dict(attempt=count + 1, target=target % 360, wall=wall,
                                                       gap_deg=gap, clearance_m=clearance, age_s=age))
            if age is not None and not 0 <= age <= 1.5:
                self.log("回放：侧绕选向时定位已过期，取消转镜，保持悬停")
                return True
            if not gap >= 40:
                self.log("回放：侧绕仍朝原接触点，取消转镜，保持悬停")
                return True
            if not clearance >= 5:
                self.log("回放：侧绕退距不足 5 米，取消转镜，保持悬停")
                return True
            evidence = self._verify_side_turn(sample, target, scale, reference)
            if evidence is None:
                return True

            def clear_of_contact(pose, *, check_heading=False):
                # 转身弧线会改变到接触点的射线。逐段重算，不能只用退后那一拍。
                ray = bearing(pose.x, pose.y, state.x, state.y)
                yaw = self.direction.yaw
                return (distance_m(pose.x, pose.y, state.x, state.y, scale) >= 5
                        and side_sign * angle_diff(target, ray) >= 40
                        and (evidence != "镜头意图" or yaw is not None)
                        and (yaw is None or side_sign * angle_diff(yaw, ray) >= 40)
                        and (not check_heading or side_sign * angle_diff(pose.heading, ray) >= 30))

            remaining = OWNER_SIDE_FORWARD_S
            stationary = True
            previous = sample
            for _ in range(4):
                self.sleep(.25)
                pose = self.state()
                if (not _side_position(pose, sample.region) or not _side_advanced(previous, pose)
                        or not distance_m(sample.x, sample.y, pose.x, pose.y, scale) <= 3):
                    self.log("回放：转镜后定位过期、骑乘失效或漂移过大，保持悬停")
                    return True
                previous = pose
                if self.record_flight and self.frame:
                    self.record_flight(side_turn_heading=pose.heading, side_turn_wall=wall,
                                       side_turn_age_s=_side_age(pose),
                                       side_turn_drift_m=distance_m(sample.x, sample.y, pose.x, pose.y, scale),
                                       side_turn_wait_s=round(self.clock() - started, 3))
                # 悬停前就已指向目标的旧箭头不能证明这次转镜生效。
                if evidence == "镜头意图":
                    # 即使箭头碰巧对准，意图补救也只能短探，绝不直接放行两秒。
                    if (sample.heading is None or pose.heading is None or not math.isfinite(pose.heading)
                            or not clear_of_contact(sample) or not clear_of_contact(pose)):
                        self.log("回放：侧绕退距、方向或定位不足，保持悬停")
                        return True
                    continue
                if (aligned(pose) and (not self.frame or not aligned(sample))) or (
                        sample.heading is not None and already_aimed and self.direction.yaw is not None
                        and abs(angle_diff(target, self.direction.yaw)) <= 20):
                    if not clear_of_contact(pose, check_heading=aligned(pose)):
                        self.log("回放：侧绕转镜后退距或方向不足，保持悬停")
                        return True
                    break
                # 退后缺箭头仅在地形已复核、转镜逐步核实后允许短探，仍需实测位移。
                stationary &= ((sample.heading is None and pose.heading is None)
                               or (sample.heading is not None and pose.heading is not None
                                   and math.isfinite(pose.heading)
                                   and abs(angle_diff(sample.heading, pose.heading)) <= 5))
            else:
                if not evidence or not stationary:
                    self.log("回放：侧绕转向未确认，保持悬停")
                    return True
                if not clear_of_contact(pose):
                    self.log("回放：侧绕转身前退距或方向不足，保持悬停")
                    return True

                def pulse(seconds):
                    before = _side_bands(self.frame())
                    if before is None:
                        return None, "缺起始画面"
                    self.forward(True)
                    self.sleep(seconds)
                    self.forward(False)
                    self.sleep(.5)
                    end = self.state()
                    after = _side_bands(self.frame())
                    # 短距离不要求转镜级别的背景变化，但任一侧整片冻结都不能续推。
                    if after is None:
                        return None, "缺结束画面"
                    if not (before != after).any(axis=(1, 2)).all():
                        return None, "单侧或双侧冻结"
                    return end, ""

                def pulse_diagnostics(end, origin, *, probe=False):
                    # 初次和补充观测用同一套安全判定，不能拿转镜命令替代实际朝向。
                    from src.kibo.boundary import inside
                    veto = []
                    result = dict(veto=veto, mounted=getattr(end, "mounted", None), yaw=self.direction.yaw)
                    if not end.located or end.region != sample.region:
                        veto.append("定位或区域失效")
                        return result
                    if end.mounted is not True:
                        veto.append("骑乘失效")
                        return result
                    if (not _side_position(end, sample.region) or not _side_advanced(origin, end)
                            or not inside(end.region, end.x, end.y, scale)):
                        veto.append("定位帧过期或越界")
                        return result
                    ray = bearing(end.x, end.y, state.x, state.y)
                    dist = distance_m(origin.x, origin.y, end.x, end.y, scale)
                    result.update(wall=ray, clearance_m=distance_m(end.x, end.y, state.x, state.y, scale),
                                  age_s=_side_age(end), moved_m=dist)
                    if not dist <= 7:
                        veto.append("位移跳变")
                    if probe:
                        track = bearing(origin.x, origin.y, end.x, end.y) if dist else None
                        result["track"] = track
                        start_ray = bearing(origin.x, origin.y, state.x, state.y)
                        if (not 2 <= dist <= 7 or not abs(angle_diff(target, track)) <= 30
                                or not side_sign * angle_diff(track, wall) >= 30
                                or not side_sign * angle_diff(track, start_ray) >= 30):
                            veto.append("短探距离或航迹不符")
                    if end.heading is None:
                        veto.append("缺朝向")
                    elif not math.isfinite(end.heading):
                        veto.append("朝向异常")
                    else:
                        result["error_deg"] = angle_diff(target, end.heading)
                        if not aligned(end):
                            veto.append("机体未对准")
                    if not clear_of_contact(end, check_heading=end.heading is not None):
                        veto.append("退距或偏离不足")
                    return result

                self.log(f"回放：{evidence}与双侧背景通过，短按转身后核对朝向")
                # 起步常只有转身。松键后通过复核的最后一帧作为下一步测距起点。
                turned, view_error = pulse(OWNER_SIDE_ALIGN_S)
                if view_error:
                    check = dict(veto=[view_error])
                else:
                    turned, check = self._side_heading_recheck(
                        turned, scale, lambda end: pulse_diagnostics(end, pose))
                if self.record_flight:
                    self.record_flight(side_turn_align_heading=getattr(turned, "heading", None),
                                       side_turn_align_check=check)
                if check["veto"]:
                    self.log(f"回放：侧绕转身或前方安全未确认，保持悬停（{'、'.join(check['veto'])}）")
                    return True
                moved, view_error = pulse(OWNER_SIDE_PROBE_S)
                if view_error:
                    check = dict(veto=[view_error])
                else:
                    moved, check = self._side_heading_recheck(
                        moved, scale, lambda end: pulse_diagnostics(end, turned, probe=True))
                if self.record_flight:
                    self.record_flight(side_turn_probe_m=check.get("moved_m"),
                                       side_turn_probe_bearing=check.get("track"),
                                       side_turn_probe_heading=getattr(moved, "heading", None),
                                       side_turn_probe_check=check)
                if check["veto"]:
                    self.log(f"回放：侧绕短探未确认，停止推进（{'、'.join(check['veto'])}）")
                    return True
                self.sleep(.25)
                settled = self.state()
                check = pulse_diagnostics(settled, moved)
                if check.get("moved_m", 0.) > 2:
                    check["veto"].append("短探后漂移")
                if check["veto"]:
                    if self.record_flight:
                        check["drift_m"] = check.get("moved_m")
                        self.record_flight(side_turn_settle_check=check)
                    self.log("回放：侧绕短探未停稳或退距不足，停止推进")
                    return True
                pose = settled
                remaining -= OWNER_SIDE_ALIGN_S + OWNER_SIDE_PROBE_S
            self.forward(True)
            for _ in range(4):
                self.sleep(remaining / 4)
                current = self.state()
                if (not aligned(current) or not _side_advanced(pose, current)
                        or not distance_m(pose.x, pose.y, current.x, current.y, scale) <= 35 * remaining / 4):
                    self.log("回放：侧绕中定位、位移或朝向失效，停止推进")
                    break
                pose = current
            else:
                completed = True
        finally:
            if not completed:
                self.direction.interrupt()
                self._interrupt_obstacle_learning(self.clock())
            self.forward(False)
            self.owner_wall_t = self.clock()
            self._owner_forget_height()
        return True

    def _pause_owner_debt(self, protected):
        stamp = getattr(self, "owner_debt_time", None)
        pause = getattr(self, "owner_debt_pause", None)
        if not getattr(self, "owner_lost_debt", 0.) or stamp is None:
            self.owner_debt_pause = None
        elif protected and pause is None:
            self.owner_debt_pause = self.clock()
        elif not protected and pause is not None:
            self.owner_debt_time += max(0., self.clock() - max(pause, stamp))
            self.owner_debt_pause = None

    def _expire_owner_debt(self):
        stamp = getattr(self, "owner_debt_time", None)
        pause = getattr(self, "owner_debt_pause", None)
        if stamp is not None and (pause if pause is not None else self.clock()) - stamp > 60:
            self.owner_debt_pause = None
            self.owner_lost_debt = 0.
            self.owner_repay_at = self.owner_debt_time = None

    def _book_owner_debt(self):
        meters, self.last_climb_m = self.last_climb_m, 0.
        self._expire_owner_debt()
        if meters > 0:
            self.owner_lost_debt += meters
            self.owner_debt_time = self.clock()

    def _pay_owner_debt(self, held):
        self.owner_lost_debt = max(0., self.owner_lost_debt - held * self.flight.down)

    def _owner_lift_back(self, scale):
        """「贴树太低」补升过的高度，飞过 50 米后降回去；主人录制里接着要爬升就不再降。"""
        protected = self._owner_obstacle_ahead(scale) is not None
        self._pause_owner_debt(protected)
        self._expire_owner_debt()
        back = getattr(self, "owner_floor_back", None)
        if back and (self.owner_progress - back[0]) * scale > OWNER_ACTION_STALE_M:
            self.owner_floor_back = back = None
            self._floor_waiting = False
        if protected:
            return False
        if getattr(self, "owner_lost_debt", 0.) > 0:
            if self._owner_key_ahead(scale, key="up"):
                pass  # 主人马上要爬升：先不还，过了再还（之前直接清零，抬升的高度就一直留着，主人 2026-12-12 反馈飞太高）
            elif self.owner_repay_at is not None and self.owner_progress >= self.owner_repay_at:
                recent = self.flight.visual_recent
                if recent and self.clock() - recent[0] <= OWNER_VISUAL_FRESH_S and recent[1] >= 45:
                    seconds = min(2., self.owner_lost_debt / self.flight.down)
                    self.forward(True)
                    held = self._descend(seconds)
                    self._pay_owner_debt(held)
                    self.log(f"丢定位抬升已归还 {held:.1f} 秒，剩余 {self.owner_lost_debt:.1f} 米")
                    self._owner_forget_height()
                    return True
        if not back or self.owner_progress < back[0]:
            return False
        flight = self.flight
        waiting = getattr(self, "_floor_waiting", False)
        latest = _latest_replay_height(getattr(flight, "replay_samples", ()), self.clock())
        # 首次缺读沿用原策略。已有读数时，连最短 0.3 秒都放不下就继续等。
        amount = back[1] if latest is None else min(back[1], latest - OWNER_FLOOR_M)
        seconds = min(OWNER_SETTLE_MAX_S, amount / max(1., flight.down))
        if (waiting and latest is None) or seconds < .3:
            if not waiting:
                self.log("补升后仍有近地读数，等高度恢复再降回")
            self._floor_waiting = True
            return False
        self._floor_waiting = False
        self.owner_floor_back = None
        self._owner_forget_height()
        self.log(f"补升处已飞过，降回 {seconds:.1f} 秒")
        self.forward(True)
        self._descend(seconds)
        self._owner_forget_height()
        return True

    def _owner_forget_height(self):
        """高度刚变过（起飞、主人按键、补降）：旧视觉读数作废，等新读数。"""
        flight = getattr(self, "flight", None)
        if flight:
            flight.visual_median = None
            flight.visual_recent = None
            flight.replay_samples = ()
            flight.visual_epoch = getattr(flight, "visual_epoch", 0) + 1

    def taboo_rows(self, now):
        return [dict(x=z.xy[0], y=z.xy[1], radius_m=self.taboo.radius_m,
                     ttl_s=round(z.expires-now, 1), detour_m=z.detour_m)
                for z in self.taboo.active(now)]

    def _anticipate(self, x, y, heading, scale, speed):
        for i, (hx, hy, lap) in enumerate(self.hints):
            if lap >= self.lap or i in self.used_hints:
                continue
            ahead = abs(angle_diff(bearing(x, y, hx, hy), heading)) <= 40
            if ahead and distance_m(x, y, hx, hy, scale) <= speed * 3:
                self.used_hints.add(i)
                self.route_event("terrain", *self.last_route_position)
                self.log("接近上圈受阻点，提前爬升")
                self.forward(True)
                self._climb(1.5)
                return True
        return False


def calibrate_turn(state, forward, turn_pixels, sleep, pixels=600):
    from statistics import median

    def aligned_heading():
        try:
            forward(True)
            sleep(0.6)
        finally:
            forward(False)
        sleep(0.3)
        sample = state()
        if not sample.located or sample.heading is None:
            raise ValueError("未读到角色箭头朝向，请确认已定位且小地图可见")
        return sample.heading

    if not state().located:
        raise ValueError("尚未定位，请先打开地图定位")
    ratios = []
    for _ in range(3):
        before = aligned_heading()
        turn_pixels(pixels)
        change = angle_diff(aligned_heading(), before)
        if change < 20:
            raise ValueError(f"右转实测 {change:.1f}°，需要至少 20°；请检查视角反转、灵敏度或定位延迟")
        ratios.append(pixels / change)
    return median(ratios)


def fit_climb(samples):
    """Fit descent seconds from climb seconds. Offset includes detection latency."""
    rows = list(samples)
    if not rows or any(not all(math.isfinite(v) for v in row) or
                       row[0] <= 0 or row[1] <= 0 for row in rows):
        raise ValueError("需要正数且有限的升降时长")
    n = len(rows)
    x = sum(t for t, _ in rows) / n
    y = sum(d for _, d in rows) / n
    spread = sum((t-x)**2 for t, _ in rows)
    origin = sum(t*d for t, d in rows) / sum(t*t for t, _ in rows)

    def model(offset, ratio):
        return dict(offset_seconds=offset, ratio=ratio,
                    rmse_seconds=math.sqrt(sum((d-offset-ratio*t)**2 for t, d in rows)/n))

    fits = {"基准": model(0, 1), "仅速度比": model(0, origin), "仅固定偏移": model(y-x, 1)}
    if spread > 1e-10:
        ratio = sum((t-x)*(d-y) for t, d in rows) / spread
        fits["速度比和偏移"] = model(y-ratio*x, ratio)
    return fits


def fit_climb_pair(samples):
    """以本次有效触地样本拟合；提前结束时也保留已能计算的结果。"""
    rows = [s for s in samples if s["valid"] and math.isfinite(s["held_seconds"]) and s["held_seconds"] > 0]
    baseline = next((s["held_seconds"] for s in rows if s["trial"] == "悬停基线"), None)
    trips = [s for s in rows if s["trial"] in ("往返4", "往返8") and
             math.isfinite(s["forward_seconds"]) and s["forward_seconds"] > 0]
    rounds = {}
    for s in rows:
        if s["trial"] in ("甲", "乙") and all(
                math.isfinite(s[key]) and s[key] > 0 for key in ("climb_seconds", "forward_seconds")):
            rounds.setdefault(s["pair"], {})[s["trial"]] = s
    pairs = [(p["甲"], p["乙"]) for p in rounds.values() if "甲" in p and "乙" in p]
    diffs = [b["held_seconds"] - a["held_seconds"] for a, b in pairs]
    missing = "不足"
    result = dict(differences=diffs, mean_difference=mean(diffs) if diffs else missing,
                  paired_sd=missing, ci95=missing, significant=missing,
                  drift_per_forward_second=missing, drift_per_forward_second_sd=missing,
                  drift_intercept_seconds=missing, drift_residual_sd_seconds=missing,
                  drift_seconds=missing, k_forward=missing, k=missing,
                  ctrl_remaining_difference=missing, ctrl_comparison=missing)
    if len(diffs) in (2, 3):
        noise = stdev(diffs)
        margin = {2: 12.706205, 3: 4.302653}[len(diffs)] * noise / math.sqrt(len(diffs))
        delta = mean(diffs)
        result.update(paired_sd=noise, ci95=[delta-margin, delta+margin], significant=abs(delta) > margin)

    # 同一落点消去地形项。用去程＋回程的实按秒数回归，独立估截距，可与悬停基线核对。
    if len(trips) < 3 or len({s["trial"] for s in trips}) < 2:
        return result
    x = [s["forward_seconds"] for s in trips]
    y = [s["held_seconds"] for s in trips]
    mx, my = mean(x), mean(y)
    spread = sum((t - mx)**2 for t in x)
    if spread <= 1e-10:
        return result
    drift = sum((t - mx)*(h - my) for t, h in zip(x, y)) / spread
    intercept = my - drift*mx
    residual_sd = math.sqrt(sum((h - intercept - drift*t)**2 for t, h in zip(x, y)) / (len(x) - 2))
    # 残差标准差以秒计；除以横轴离差平方和的平方根，得到斜率估计的标准误。
    result.update(drift_per_forward_second=drift, drift_per_forward_second_sd=residual_sd/math.sqrt(spread),
                  drift_intercept_seconds=intercept, drift_residual_sd_seconds=residual_sd,
                  drift_seconds=5*drift)

    # 单位为下降键秒。甲 = 起飞偏移 + 悬停升速*u甲 + 漂移*t甲 + 地形项；
    # 乙 = 起飞偏移 + k*悬停升速*u乙 + 漂移*t乙 + 地形项。按开阔平地近似同地形，
    # 配对相减消去共同偏移；悬停标定升降比约 1。等时 5 秒时 k = 1 + (乙−甲)/5。
    if len(pairs) >= 2:
        k = mean((a["climb_seconds"] + b["held_seconds"] - a["held_seconds"]
                  - drift*(b["forward_seconds"] - a["forward_seconds"])) / b["climb_seconds"]
                 for a, b in pairs)
        result.update(k_forward=k, k=k)
    ctrl = next((s for s in rows if s["trial"] == "前进下降"), None)
    if ctrl and baseline is not None:
        difference = ctrl["held_seconds"] - baseline - drift * ctrl["forward_seconds"]
        result["ctrl_remaining_difference"] = difference
        if len(pairs) >= 2:
            margin = max(.2, result["paired_sd"])
            conclusion = ("接近零降幅" if abs(difference) <= margin and abs(difference+4) > margin
                          else "接近悬停下降 4 秒" if abs(difference+4) <= margin and abs(difference) > margin
                          else "无法区分")
            result["ctrl_comparison"] = conclusion
    return result


LAG_BAD_MS = 800     # 左下角延迟到这么高（或显示「--ms」）算网络卡顿（主人 2026-12-11：网络卡顿时左下角能看到延迟）
LAG_OK_MS = 500
LAG_MAX_MS = 9999    # 比这还大的，是把旁边的数字粘在一起认了，当没读到


def parse_latency(text):
    """左下角「206ms」→ 206；「--ms」（断线/没读数）→ inf；读不到 ms → None。"""
    import re
    t = "".join(str(text).split()).lower()
    m = re.search(r"(\d{2,5})ms", t)
    if m:
        return int(m.group(1)) if int(m.group(1)) <= LAG_MAX_MS else None
    if re.search(r"[-—_~]{1,3}ms", t):
        return float("inf")
    return None
