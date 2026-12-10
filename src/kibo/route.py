"""路线模型与导航数学（纯逻辑，可离线测试）。

坐标系沿用 APbetterMap 的大地图像素坐标：x 向右、y 向下；
heading 按「0° = 地图正上方（北），顺时针增加」处理——接入真机前需用实测校准，见 docs/DESIGN.md。
"""

from __future__ import annotations

from functools import lru_cache
from collections import deque
import json
import math
from statistics import mean, median, quantiles, stdev
from dataclasses import dataclass, field
from pathlib import Path
from apmap.bsm.locator import TRACK_SCORE
from src.kibo.coverage import HeightBound


@dataclass
class Waypoint:
    x: float
    y: float
    scan: bool = True  # 到点后是否停下转一圈观察
    stroke_start: bool = field(default=False, kw_only=True)
    mount: bool = False  # 本段是否骑乘


@dataclass
class Route:
    name: str
    region: str
    waypoints: list[Waypoint] = field(default_factory=list)
    arrive_m: float = 6.0  # 到点判定半径（米）

    source: str = "planned"

    def __post_init__(self):
        if self.source not in ("planned", "drawn"):
            raise ValueError("未知的路线来源")
        if self.source == "drawn" and any(type(w.stroke_start) is not bool for w in self.waypoints):
            raise ValueError("笔画起点标记必须是布尔值")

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
                       waypoints=[Waypoint(**w) for w in data["waypoints"]],
                       source=data.get("source", "planned"), arrive_m=float(data.get("arrive_m", 6.0)))
        except OSError as error:
            raise ValueError(f"无法读取路线文件：{path}") from error
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"路线文件格式有误：{path}（{error}）") from error

    def save(self, path: str | Path) -> None:
        data = {"source": self.source, "name": self.name, "region": self.region, "arrive_m": self.arrive_m,
                "waypoints": [w.__dict__ for w in self.waypoints]}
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


def route_transfer(data, region, x, y, max_m=150, *, allowed=None, next_legal=False):
    """从合法传送点进场，保留原有的跨场景传送排除规则。"""
    from types import SimpleNamespace
    from src.kibo.no_go import zones
    from src.kibo.teleport import nearest_transfer, METERS_PER_PIXEL

    areas = zones(region, METERS_PER_PIXEL[region])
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
        while point is not None:
            if allowed((point.x, point.y), (x, y)):
                return point
            if not next_legal:
                break
            data = SimpleNamespace(points=[p for p in data.points if p is not point])
            point = nearest_transfer(data, region, x, y, max_m=max_m)
    return None


def transfer_timing(log, group=()):
    """成功加载的段首，对齐录像中首个已骑乘样本。日志使用 PC 时间，录像名使用北京时间。"""
    from datetime import datetime, timedelta
    from src.kibo.run_stats import HEADER
    samples = []
    exact = []
    events = {}
    for attempt in group:
        mounted = next((s["t"] for s in attempt.samples if s.get("mounted")), None)
        if mounted is None:
            continue
        try:
            epoch = datetime.strptime(attempt.run, "%Y%m%d_%H%M%S") - timedelta(hours=18)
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
TRACK_MIN_M = 4          # 1 秒内至少移动这么远，实际移动方向才可信
HEADING_TRUST_DEG = 75   # 箭头朝向与实际移动方向差超过这个角度，判定箭头读错
PIN_SECONDS = 40   # 这么久都没离开 PIN_METERS 范围 → 判定被地形困住
PIN_METERS = 10
FROZEN_PIN_SECONDS = 30  # 定位「冻结」但原地不动这么久 → 被困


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
        if (getattr(flight, "visual_high", False) is True and self.attempts < self.limit and self.misses < 2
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
    def target_ahead(cls, sample, points, book):
        # 截取前方航线，按扫描球的水平半径筛选未确认目标。触地后的可信距离有限，
        # 下探点要贴近目标（原 120 米会白白飞掉三分之一可信距离）。
        for a, _, (dx, dy), limit in cls.segments(sample, points, PROBE_LOOKAHEAD_M):
            for key, (x, y) in book.targets.items():
                if key in book.scanned:
                    continue
                x, y = x-a[0], y-a[1]
                if 0 <= x*dx+y*dy <= limit and abs(x*dy-y*dx)*sample.m_per_px <= 100:
                    return True
        return False

    @classmethod
    def safe_ahead(cls, sample, areas, points=()):
        angle = math.radians(sample.heading)
        reach = 40 / sample.m_per_px
        a = sample.x, sample.y
        b = a[0]+reach*math.sin(angle), a[1]-reach*math.cos(angle)
        if any(zone.crosses(a, b) for zone in areas):
            return False
        return not any(zone.crosses(start, end)
                       for start, end, _, _ in cls.segments(sample, points, 40) for zone in areas)


PROBE_LOOKAHEAD_M = 60.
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

    canopy: float = 0.
    awaiting_takeoff: bool = False
    ground_time: float | None = None
    ground_level: int | None = None

    anchor_level: int | None = None

    ground_continuous: bool = True
    terrain_xy: tuple | None = None
    visual_samples: tuple = ()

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

    def learn_touchdown(self, estimate, truth):
        """触地后用下探真值修正爬升倍率；估算太低（刚起飞）不学。返回新倍率。"""
        if estimate >= 15 and truth >= 0 and math.isfinite(truth):
            ratio = max(.5, min(3., truth / estimate))
            self.climb_gain = max(.7, min(3., self.climb_gain * ratio ** .4))
        return self.climb_gain

    def correction(self, rise=0, rock=False):
        # 地势提示的提前爬升不受 55 米上限：巡航 50 米时上限会把 +30 截成 +5。Claude 2026-12-09
        desired = min(55., self.target + 3 * rise + 5 * bool(rock)) + 30 * self.terrain_climb + self.canopy
        error = desired - self.cruise_height
        raw_error = self.raw_goal(desired) - self.height
        if error > (0 if rise or rock else 10) or self.adjusting == 1 and error > .5:
            self.adjusting = 1
            return min(1., raw_error / self.up)
        if not rock and (error < -5 or self.adjusting == -1 and error < -.5):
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

    def observe(self, now, state, straight):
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
        h = math.radians(state.heading)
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


def detour_edge(region, scale):
    from src.kibo.boundary import inside
    from src.kibo.no_go import zones
    from src.kibo.planner import safe_edge
    areas = zones(region, scale)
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


class Navigator:
    """注入定位、输入和时钟。只在持续前进、角色已跟随镜头后纠偏。"""

    def __init__(self, state, turn, forward, recover, sleep, clock, log, tick=0.7, arrive_m=None,
                 *, climb=None, reverse=None, mount=None, takeoff=2.0, sensitivity=.35, on_tick=None,
                 on_frozen=None, terrain=None, avoidance=True, flight=None, descend=None, marker=None, status=lambda msg: None, route_event=lambda *args: None, wall_sample=None, leave_city=None,
                 vmg_enabled=False, taboo_enabled=False, over_water=lambda *args: False,
                 record_flight=None, straight_controls=None, pitch_relevel=None):
        self.vmg_enabled, self.taboo_enabled = vmg_enabled, taboo_enabled
        self.over_water, self.record_flight = over_water, record_flight
        self.straight_controls = straight_controls
        self.pitch_relevel = pitch_relevel
        self.pitch_watch = PitchDriftWatchdog() if pitch_relevel else None
        self.drawn_allowed = None
        self.avoidance = avoidance
        self.marker = marker
        self.flight, self.descend, self.status = flight, descend, status
        self.initial_denial = False
        self.leave_city = leave_city
        self.wall_sample = wall_sample
        self.route_event = route_event
        self.terrain = terrain
        self.cruise_camera = None
        self.camera_due = 0.
        self.frame = self.observe = self.cloud = self.forward_held = None
        self.on_skip = None
        self.on_tick = on_tick
        self.last_restart = -math.inf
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
        self.turn = turn
        self.forward = forward
        self.recover = recover
        self.sleep = sleep
        self.clock = clock
        self.log = log
        # 定期触地校准（2026-12-08）：估计高度靠地形层级推算，谷地/湖面上空会严重偏低于真实高度
        # （主人反馈「飞的太高」）。每隔 probe_period 秒按住下降直到落地提示，落地后任务自动起飞并把高度归零。
        self.touch_probe = None
        self.probe_period = 0.
        self.probe_max = 30.

    def walk(self, route, laps=1, visit=lambda state: False, progress=lambda lap, index: None,
             teleported=False):
        if not route.waypoints:
            raise ValueError("路线没有途径点")
        self.climb_grace = -math.inf
        if self.flight:
            self.flight.level = self.flight.last_anchor = self.flight.anchor_time = None
        self.trail = deque(maxlen=32)
        self.denied = None
        self.ground_until = 0.
        self.last_route_position = None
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
                    self.detour_count = 0
                    result = self._point(route, point, following, first, visit)
                    if result == "skip" and previous_skip and route.source != "drawn":
                        self.forward(False)
                        if self.climb and self.state().mounted is True:
                            self.log("连续两个航点受阻，爬高约 30 米后重试")
                            self._climb(30 / (self.flight.up if self.flight else 8.))
                            # 重试穿越障碍时保留爬升余量；云层紧急下降仍由 _point 处理。
                            self.descent_ready = self.clock() + 15
                            result = self._point(route, point, following, False, visit)
                        if result in ("skip", "stuck"):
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

    def _cancel_probe(self, now):
        if self.probe_start is not None:
            self.probe_start = None
            self.last_ground = now - self.probe_period / 2

    def _descend(self, duration, *, lagged=False):
        grounded = self.flight.grounded if self.flight else None
        press = duration + DESCENT_LAG if lagged else duration
        held = self.descend(press)
        held = press if held is None else held
        if self.flight and self.flight.grounded == grounded:
            booked = max(0., held - DESCENT_LAG) if lagged else held
            self.flight.terrain_credit = max(0., self.flight.terrain_credit - booked * self.flight.down)
            self.flight.integrate(-booked)
            if lagged and self.record_flight:
                # GPT 85：实跑时直接区分巡航修正与云遮短按，并保留中断后的实际记账秒数。
                self.record_flight(cruise_descent_held=held, cruise_descent_booked=booked)

    def _climb(self, duration, *, check_rise=False, hover=False):
        before = climb_view(self.frame()) if check_rise and self.frame else None
        self.route_event("climb_start", *self.last_route_position)
        try:
            grounded = self.flight.grounded if self.flight else None
            held = self.climb(duration)
            held = duration if held is None else held
            rose = not check_rise or (held >= .9*duration and self.frame is not None
                                      and rose_in_place(before, climb_view(self.frame())))
            airborne = not self.flight or self.flight.grounded == grounded
            if self.flight and airborne and rose:
                self.flight.integrate(held if hover else held * FORWARD_CLIMB_GAIN)
            return rose and airborne and held >= .9*duration
        finally:
            self.climb_grace = self.clock() + 2
            self.route_event("climb_end", *self.last_route_position)

    def _recovery_climb(self, region):
        # 原有的 1.5 秒悬停爬升同时用于观察上方净空，仍按原方式记账。
        before = climb_view(self.frame()) if self.frame else None
        completed = self._climb(1.5)
        added = 0
        if completed and before is not None and rose_in_place(before, climb_view(self.frame())):
            for _ in range(3):
                fix = self.state()
                if not fix.located or fix.region != region or fix.mounted is not True:
                    break
                if not self._climb(5. / (self.flight.up if self.flight else 8.), check_rise=True):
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
                                   detour_edge(route.region, scale),
                                   lambda x, y: self.over_water(route.region, x, y))
        self._detour_event("选点" if choice else "无可行侧", stuck=stuck, back=back_xy,
                           detour_m=radius, side=choice[1] if choice else None,
                           detour_xy=choice[0] if choice else None)
        if choice:
            self.detour_count += 1
            self.log(f"向{choice[1]}绕行 {radius:.0f} 米")
            return Waypoint(*choice[0], scan=False)
        self.log("两侧绕行均不可行，沿原线脱困")

    def _retreat(self, route, state):
        x, y, scale = state.x, state.y, state.m_per_px
        self.route_event("narrow", route.region, x, y)
        self.log("窄缝无法骑乘，沿来路步行退出")
        self.forward(False)
        target = next((p for p in reversed(self.trail)
                       if distance_m(*p, x, y, scale) >= 15), None)
        aimed = target is not None and state.heading is not None
        if aimed:
            self.turn(angle_diff(bearing(x, y, *target), state.heading))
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

    def _restart_locator(self, now):
        if self.on_frozen is None or now - self.last_restart < 20:
            return False
        self.last_restart = now
        self.on_frozen()
        return True

    def _point(self, route, point, following, first, visit):
        goal = point
        detour_until = None
        vmg_interval = False
        history = []
        anchor = None
        failures = 0
        window = None
        remounted = False
        lost = None
        waiting_for_fix = False
        closest = math.inf
        started = self.clock()
        pin = None  # (时间, x, y)：最近一次离开 PIN_METERS 范围时的位置
        from src.kibo.minimap_cloud import moving as scene_moves, thumbnail
        frames = deque(maxlen=FROZEN_FRAMES)
        cloud_seconds = 0.
        warning_ready = -math.inf
        cloud_lost = False
        slip_since = None
        frozen_since = None
        pressed_static_since = None
        frozen, last_raw = 0, None
        straight = False
        while self.clock() - started < 180 or self.clock() - self.last_restart < 18:
            previous_straight, straight = straight, False
            was_cruising, vmg_interval = vmg_interval, False
            state = self.state()
            now = self.clock()
            valid = (state.located and state.region == route.region and
                     state.m_per_px is not None and state.m_per_px > 0)
            if state.mounted is not True:
                self._cancel_probe(now)
            if self.frame:
                if (state.x,state.y,state.heading) != last_raw:
                    frames.clear()
                frames.append(thumbnail(self.frame()))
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
                inefficient = self.vmg.observe(now, state, clean)
            if detour_until is not None and (now >= detour_until or valid and
                    distance_m(state.x, state.y, point.x, point.y, state.m_per_px) <= 15.):
                action = "超时" if now >= detour_until else "到达"
                self._detour_event(action, detour_xy=(point.x, point.y))
                self.log(f"绕行点{action}，返回原目标")
                point, detour_until = goal, None
                anchor = window = pin = slip_since = None
                closest = math.inf
                history.clear()
            if self.observe:
                self.observe(state, valid and not identical and severity < 2, severity)
            if cloud_lost and valid:
                severity = 0
                cloud_lost = False
            if severity == 2 and not valid:
                cloud_lost = True
            if severity == 2:
                self.forward(False)
                if cloud_seconds >= 5:
                    return "stuck"
                self._descend(.5)
                cloud_seconds += .5
                anchor = window = None
                history.clear()
                continue
            cloud_seconds = 0.
            advancing = self.forward_held() if self.forward_held else bool(history)
            # 前兆只在「估计已经不低」时才下压，防止雪地等误报把坐骑一路压到地面。Claude 2026-12-08
            if (severity == 1 and valid and not self.takeoff_pending and advancing
                    and (self.flight is None or self.flight.height >= self.flight.target)
                    and now >= max(self.climb_grace,warning_ready)):
                self._descend(.5)
                warning_ready = self.clock() + 1.
            if not (state.located and state.region == route.region and
                    state.m_per_px and state.m_per_px > 0):
                if lost is not None and now - lost >= 1.2:
                    self.forward(False)
                frozen, last_raw = 0, None
                pressed_static_since = None
                # 不清 pin：「定位冻结」时会重启定位器，短暂丢失定位就把 pin 清掉，原地卡住永远到不了 30 秒（v3b 实跑顶岩壁 50+ 秒）。Claude 2026-12-08
                history.clear()
                self.trail.clear()
                if self.denied is not None:
                    self.denied = (now, self.denied[1], self.denied[2])
                anchor = window = None
                self.unmounted_since = None
                if lost is None:
                    lost = now
                    restarted = now - self.last_restart < 18
                if now - lost >= 5 and not restarted and now - lost < LOST_SECONDS and self._restart_locator(now):
                    # 定位丢了 5 秒：可能是定位线程卡住，先请地图服务重启定位
                    restarted = True
                    self.log("定位丢失 5 秒，重启定位")
                if waiting_for_fix and now-lost < LOST_SECONDS:
                    self._restart_locator(now)
                elif now - lost >= LOST_SECONDS and now - self.last_restart >= 18:
                    # 还是没定位：按被困处理，由任务传送到后面的点重新开始（不再直接停止跑图）
                    self.log(f"超过 {LOST_SECONDS} 秒没有定位，按被困处理")
                    return "stuck"
                self.sleep(0.3)
                continue
            lost = None
            x, y, scale = state.x, state.y, state.m_per_px
            self.last_route_position = (route.region, x, y)
            if self.leave_city and self.leave_city(state):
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
            last_raw = raw
            # 坐标和朝向连续不变时看背景：背景也不动且正按着前进 = 真卡住（如顶在树上，run 050738）；
            # 背景在动 = 人在移动但定位没更新 = 定位冻结。Claude 2026-12-08 修正方向。
            pushing = self.forward_held() if self.forward_held else bool(history)
            static_stall = (frozen >= FROZEN_FRAMES and self.frame is not None and pushing
                            and sum(f is not None for f in frames) >= 2 and not scene_moves(frames))
            if static_stall:
                if pressed_static_since is None:
                    pressed_static_since = now
            else:
                pressed_static_since = None
            wall_timeout = pressed_static_since is not None and now-pressed_static_since >= 8
            if frozen >= FROZEN_FRAMES and pushing and not static_stall and self.denied is None:
                # 三次位置与朝向相同，清空受阻判定窗口。
                frozen_since = now if frozen_since is None else frozen_since
                if now-frozen_since >= LOST_SECONDS:
                    return "stuck"
                waiting_for_fix = True
                if frozen == FROZEN_FRAMES:
                    self.log("定位结果卡住不动，暂停转向，等定位恢复")
                    self._restart_locator(now)
                # 不清 pin：画面里有漂浮的跟随物/大翅膀时「背景在动」会一直成立，真卡住也会被当成冻结。
                # 同一处（PIN_METERS 内）累计 2×PIN_SECONDS 没离开就按被困交给传送。Claude 2026-12-08（run 060701）
                # 2026-12-08 v3 实跑：顶岩壁时翅膀扇动让「背景在动」一直成立，80 秒才放弃太久（主人：几十秒没进展就换手段）→ 30 秒
                if pin is not None and distance_m(pin[1], pin[2], x, y, scale) <= PIN_METERS and now - pin[0] >= FROZEN_PIN_SECONDS:
                    self.log(f"定位冻结与原地不动持续 {FROZEN_PIN_SECONDS} 秒，按被困处理")
                    return "stuck"
                if pin is None:
                    pin = (now, x, y)
                if frozen > FROZEN_FRAMES:
                    self._restart_locator(now)
                if self.denied:
                    self.denied = (now, *self.denied[1:])
                started = now
                self.unmounted_since = None
                self.forward(False)
                history.clear()
                anchor = window = None
                self.sleep(0.5)
                continue
            waiting_for_fix = False
            frozen_since = None
            if self.denied is not None and self.clock() >= self.ground_until:
                if not self._retreat(route, state):
                    return "stuck"
                self.route_event("L3", route.region, x, y)
                if self.mount() in (False, MOUNT_DENIED, MOUNT_FAILED):
                    return "stuck"
                remounted = True
                self.takeoff_pending = True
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
            remaining = distance_m(x, y, point.x, point.y, scale)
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
                anchor = window = None
                history.clear()
                self.sleep(self.tick)
                continue
            if self.flight and self.flight.awaiting_takeoff and state.mounted is True:
                self._cancel_probe(now)
                anchor = window = None
                history.clear()
                self.forward(False)
                self.sleep(self.tick)
                continue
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
                self.status(f"离地约 {self.flight.cruise_height:.0f} 米（估）")
            if self.flight:
                from src.kibo.terrain import canopy_extra
                self.flight.canopy = canopy_extra(route.region, x, y)
                if self.flight.canopy or state.mounted is not True or not riding:
                    self._cancel_probe(now)
            if self.takeoff_pending and (not self.flight or state.mounted is True):
                self.takeoff_pending = False
                duration = self.takeoff
                if self.flight:
                    remaining_height = self.flight.raw_goal(self.flight.target) - self.flight.height
                    duration = max(0., remaining_height / self.flight.up)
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
                    rose = self._climb(pulse,
                                       hover=bool(self.flight), check_rise=verify)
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
                        self.takeoff_pending = self.flight.cruise_height < self.flight.target - 1
                    self.route_event("takeoff_end", route.region, x, y)
                    continue
            if detour_until is None and not fallen and remaining <= (self.arrive_m or route.arrive_m):
                return False
            moving = bool(history)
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
            closest = min(closest, remaining)
            near_point = closest <= (self.arrive_m or route.arrive_m) + 8 * self.tick
            if detour_until is None and not fallen and near_point and following and heading is not None and (
                distance_m(x, y, following.x, following.y, scale) < remaining
                and abs(angle_diff(bearing(x, y, point.x, point.y), heading)) > 100
            ):
                return False
            turn = 0
            if moving and heading is not None:
                diff = angle_diff(bearing(x, y, point.x, point.y), heading)
                turn = cruise_turn(diff)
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
            blocked |= slip_since is not None and now-slip_since >= 1.2
            if window and now - window[0] >= 1.2 and riding:
                elapsed = now - window[0]
                actual = distance_m(window[1], window[2], x, y, scale) / elapsed
                progress_speed = (window[3] - remaining) / elapsed
                blocked |= (actual < .2 * speed
                            or (abs(turn) < 1 and progress_speed < .2*speed and actual < speed))
                if not blocked:
                    self.speeds.append((now, actual))

                window = None
            if anchor and now - anchor[0] >= 4:
                travelled = distance_m(anchor[1], anchor[2], x, y, scale)
                stalled = travelled < 1.5 or (riding and travelled/(now-anchor[0]) < self.sensitivity*speed)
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
                self._cancel_probe(now)
            probing = (self.flight and not self.flight.canopy and self.probe_period > 0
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
                        self.denied = (self.clock(), x, y)
                        # 村子/室内等地方上不了坐骑：先步行一段再试
                        self.log("这里上不了坐骑，先步行离开")
                        self.ground_until = self.clock() + (GROUND_WALK if result is False else 0)
                        failures = 0
                        self.forward(True)
                    else:
                        remounted = True
                        self.takeoff_pending = True
                    self.unmounted_since = None
                else:
                    self.forward(False)
                    kind = "L1" if failures == 1 else "L2"
                    self.route_event(kind, route.region, x, y)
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
                    if target and state.heading is not None:
                        self.turn(angle_diff(bearing(x, y, *target), state.heading))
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
                        closest = math.inf
                        pin = slip_since = None
                    detour = (self._choose_detour(route, (x, y), goal, scale, radius)
                              if radius is not None else None)
                    if failures == 2 and detour is None:
                        sample = self.state()
                        if not sample.located or sample.region != route.region:
                            return "stuck"
                        if sample.heading is not None:
                            offset = 50 if self.lap % 2 == 0 else -50
                            self.turn(angle_diff(bearing(sample.x, sample.y, point.x, point.y)
                                                 + offset, sample.heading))
                        self.forward(True)
                        self.sleep(1.8)
                        self.forward(False)
                    if radius is None:
                        self._climb(1.5)
                    else:
                        self._recovery_climb(route.region)
                        if detour:
                            point, detour_until = detour, self.clock()+40.
                            closest = math.inf
                            pin = slip_since = None
                anchor = window = None
                history.clear()
                # 脱困动作后重新开始计「坐标不变」，免得把脱困期间的静止当成定位冻结。Claude 2026-12-08
                frozen, last_raw = 0, None
                frames.clear()
                pressed_static_since = None
                continue
            if (detour_until is None and self.touch_probe and riding and state.mounted is True and previous_straight
                    and aligned and not (blocked or predicted or severity or self.flight.awaiting_takeoff)
                    and now >= self.climb_grace and self.touch_probe(state, route, self.remaining_index)):
                history.clear()
                anchor = window = pin = None
                continue
            clear_ahead = False
            ahead_rise = ahead_rock = 0
            if riding and heading is not None and abs(turn) <= 40:
                if (state.mounted is not False and self.terrain and (self.flight or now >= self.terrain_ready)
                        and abs(angle_diff(bearing(x, y, point.x, point.y), heading)) <= 30
                        and (self.flight or self.terrain_anchor is None or distance_m(*self.terrain_anchor, x, y, scale) >= 30)):
                    grid = self.terrain(route.region)
                    if grid is not None and remaining > 0:
                        fraction = min(1., min(22., max(8., speed * 2)) / remaining)
                        end = (x + fraction * (point.x-x), y + fraction * (point.y-y))
                        if self.flight:
                            obstacles, rise = grid.ahead((x,y), end)
                        else:
                            _, obstacles, rise = grid.segment((x,y), end)
                        clear_ahead = not (rise or obstacles) and self.flight is not None and grid.point(x, y)[0] != 255
                        ahead_rise, ahead_rock = rise, obstacles
                        duration = (self.flight.correction(rise, obstacles) if self.flight else
                                    min(.8, .25 + .15 * rise + .2 * bool(obstacles)))
                        if ((rise or obstacles) and duration > 0 and not probing
                                and (not self.flight or state.mounted is True and now >= self.climb_grace)):
                            self.forward(True)
                            self.route_event("terrain", route.region, x, y)
                            before = self.flight.height if self.flight else 0.
                            self._climb(duration)
                            if self.flight:
                                gained = max(0., self.flight.height - before)
                                self.flight.terrain_credit = min(24., self.flight.terrain_credit + gained)
                            self.terrain_anchor = (x,y)
                            self.terrain_ready = now + 8.
                            self.log("前方地形上升或有岩障，调整巡航高度")
                            anchor = window = None
                            history.clear()
                            continue
                if self._anticipate(x, y, heading, scale, speed):
                    anchor = window = None
                    history.clear()
                    continue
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
            if self.flight and riding and state.mounted is True and now >= self.climb_grace and not probing:
                correction = self.flight.correction(ahead_rise, rock or ahead_rock)
                # GPT 86：离开障碍至少八秒，直行且前方已清空，才分步归还。
                refund = 0.
                if (clear_ahead and not (rock or blocked or predicted or severity or turn)
                        and self.descend and now >= max(self.terrain_ready, self.descent_ready)):
                    import time
                    refund = self.flight.give_back(time.monotonic())
                if refund:
                    vertical_move = True
                    before = self.flight.height
                    self._descend(refund / self.flight.down, lagged=True)
                    # 视觉支持的超额高度此前可能未计入；偿还本身不能制造下一拍的虚假补爬。
                    floor = min(before, self.flight.raw_goal(self.flight.target))
                    self.flight.height = max(floor, self.flight.height)
                    self.descent_ready = self.clock() + 3.
                elif correction > 0:
                    vertical_move = True
                    self._climb(correction)
                elif (correction < 0 and self.descend and not blocked and now >= self.descent_ready
                      and self._height_trusted()):
                    vertical_move = True
                    self._descend(-correction, lagged=True)
                    self.descent_ready = self.clock() + 1
            if turn:
                self.turn(turn)
            if now >= self.climb_grace and not turning and not probing:
                anchor = anchor or (now, x, y)
                window = window or (now, x, y, remaining)
            history.append((now, x, y))
            self.forward(True)
            straight = not turn and riding and state.mounted is True and state.heading is not None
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
        return "stuck"  # 单个途径点 180 秒没到：也按被困处理，交给任务传送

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
