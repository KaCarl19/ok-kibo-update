"""从单个地图位置试算附近群落。输出仅供离线比较。"""
from dataclasses import dataclass
from math import cos, dist, sin, tau

from src.kibo.air_line import air_plan, crosses_caution, footprint, projected
from src.kibo.habitat_patrol import landing_candidate
from src.kibo.mesh_sketch import Leg, Sketch
from src.kibo.patrol import Hold, PROJECTIONS, require
from src.kibo.patrol_mesh.apc_batch import SCENARIOS, follow, model
from src.kibo.patrol_mesh.apc_entry import vertical_issue
from src.kibo.patrol_mesh.apc_flight import Fix, Flight, coordinate, finite
from src.kibo.patrol_mesh.apc_network import caution_cells, nodes, pixel
from src.kibo.patrol_mesh.apc_pilots import EXTRA


OFFSETS = sorted((east**2+north**2, east, north) for east in range(-8, 9, 2)
                 for north in range(-8, 9, 2) if east**2+north**2 <= 64)
SCENES = SCENARIOS + EXTRA
DIRECTIONS = ("北", "北偏东 22.5°", "东北", "东偏北 22.5°", "东", "东偏南 22.5°", "东南", "南偏东 22.5°",
              "南", "南偏西 22.5°", "西南", "西偏南 22.5°", "西", "西偏北 22.5°", "西北", "北偏西 22.5°")


@dataclass(frozen=True)
class NearbyTrial:
    site: str
    static_attempts: int
    passed: int
    metres: float | None = None


@dataclass(frozen=True)
class NearbyReport:
    trials: tuple = ()
    issue: str | None = None
    retest: tuple | None = None
    intersects_caution: bool = False

    def summary(self):
        if self.issue:
            hint = (f"地图{self.retest[0]}约 {self.retest[1]} 米有静态复测点，未核对到达路径"
                    if self.retest else "64 米内未找到静态复测点")
            if self.intersects_caution:
                hint += "，直线经过避让区，禁止直达"
            return f"起点受阻，{self.issue}，{hint}，未试算群落"
        static = sum(trial.static_attempts > 0 for trial in self.trials)
        passed = sum(trial.metres is not None for trial in self.trials)
        return f"附近 {len(self.trials)} 处群落，静态通过 {static} 处，九组模拟全通过 {passed} 处"


def _safe_cells(cells, blocked):
    # 避让优先于可飞高度。已过滤的预计算结果直接复用，不修改调用方的方格表。
    if cells.keys().isdisjoint(blocked):
        return cells
    return {key: span for key, span in cells.items() if key not in blocked}


def prepare(terrain, volumes, catalog, stopped):
    require(not stopped(), "已停止")
    blocked = caution_cells(terrain, catalog)
    cells = nodes(terrain, volumes, catalog)
    require(not stopped(), "已停止")
    return _safe_cells(cells, blocked), blocked


def origin_issue(terrain, cells, blocked, position):
    center = projected(terrain.mesh, position)
    cover = tuple(footprint(center, center))
    if blocked.intersection(cover):
        return "与挑战或奇波对决避让区相交"
    issue = vertical_issue(terrain, [position])
    if issue:
        return issue
    if not cover or any(key not in cells for key in cover):
        return "起点缺少安全方格"
    low = max(float(cells[key][0]) for key in cover)
    high = min(float(cells[key][1]) for key in cover)
    if not finite(low, high) or low > high:
        return "起点方格高度无交集"
    profile = terrain.profile(position, position)
    if not any(bottom <= profile.start+2 and roof > low+Flight.max_error+2
               for bottom, roof in profile.vertical):
        return "起点无法连续上升到通道高度"
    return None


def retest_offset(origin, scale, direction, radius):
    angle = DIRECTIONS.index(direction)*tau/len(DIRECTIONS)
    return origin[0]+radius*sin(angle)/scale, origin[1]-radius*cos(angle)/scale


def retest_point(terrain, cells, blocked, origin, stopped):
    for radius in range(4, 65, 4):
        for direction in DIRECTIONS:
            require(not stopped(), "已停止")
            point = retest_offset(origin, terrain.scale, direction, radius)
            if not coordinate(point) or origin_issue(terrain, cells, blocked, point):
                continue
            center = projected(terrain.mesh, point)
            height = max(float(cells[key][0]) for key in footprint(center, center))
            if landing_candidate(terrain, center, height, center):
                return direction, radius
    return None


def constant_line(terrain, origin, steps, stopped):
    require(steps, "空航段")
    low = max(step.low for step in steps)
    high = min(step.high for step in steps)
    spans = [(low, high)]
    profiles = []
    start = origin
    margin = Flight.max_error + 2.
    for step in steps:
        require(not stopped(), "已停止")
        profile = terrain.profile(start, step.point)
        profiles.append((start, step.point, profile.metres))
        options = []
        for bottom, roof in profile.vertical:
            if start == origin and bottom > profile.start+2.:
                continue
            for base, top in profile.bands:
                floor = max(profile.peak+Flight.clearance+Flight.max_error, max(bottom, base)+margin)
                ceiling = min(profile.valley+Flight.limit-Flight.max_error, min(roof, top)-margin)
                for lower, upper in spans:
                    if max(floor, lower) <= min(ceiling, upper):
                        options.append((max(floor, lower), min(ceiling, upper)))
        require(options, "地形剖面与空中通道高度不相交")
        spans = set(options)
        start = step.point
    low, high = min(spans)
    height = (low+high)/2
    return tuple(Leg(start, end, height, metres) for start, end, metres in profiles), height


def candidates(terrain, cells, origin, target, stopped):
    for _, east, north in OFFSETS:
        require(not stopped(), "已停止")
        center = (target[0]+east, target[1]+north)
        end = pixel(terrain.mesh, center)
        if not coordinate(end) or not 2. < dist(origin, end)*terrain.scale <= 100.:
            continue
        sketch = Sketch(terrain.region, 0, (origin, end))
        try:
            steps = air_plan(sketch, terrain, cells, stopped)
            legs, height = constant_line(terrain, origin, steps, stopped)
            if not landing_candidate(terrain, center, height, target):
                continue
        except Hold:
            require(not stopped(), "已停止")
            continue
        yield legs, height


def simulate(terrain, cells, origin, target, legs, height, stopped):
    def check_motion(start, end):
        require(not stopped(), "已停止")
        require(terrain.allowed(start, end), "模拟位移进入限制区")
        a, b = projected(terrain.mesh, start), projected(terrain.mesh, end)
        require(all(key in cells and cells[key][0] <= height <= cells[key][1]
                    for key in footprint(a, b)), "模拟航段离开安全通道")

    require(legs, "空航段")
    # 到达允许提前停下，仍须核对原计划到每个航点的完整区间。
    try:
        start = origin
        for leg in legs:
            check_motion(start, leg.end)
            start = leg.end
    except Hold:
        require(not stopped(), "已停止")
        return 0
    passed = 0
    for speed, delay in SCENES:
        require(not stopped(), "已停止")
        calibration = model(speed)
        flight = Flight(terrain, calibration, simulation=True)
        try:
            flight.land(Fix(terrain.region, origin, 0., terrain.scale), calibration.mount, grounded=True)
            for leg in legs:
                require(not stopped(), "已停止")
                start = flight.last.xy
                follow(flight, leg.end, height, delay, check_motion=check_motion)
                # 保留整段复核，包括无需前进就判定到达的短段。
                check_motion(start, flight.last.xy)
            require(flight.distance <= 100. and abs(flight.y-height)+flight.error <= Flight.max_error,
                    "模拟距离或高度误差超限")
            arrival = projected(terrain.mesh, flight.last.xy)
            if landing_candidate(terrain, arrival, flight.y, target):
                passed += 1
        except Hold:
            require(not stopped(), "已停止")
    return passed


def diagnose(terrain, prepared, catalog, origin, stopped):
    require(not stopped(), "已停止")
    require(coordinate(origin) and tuple(map(float, terrain.mesh.map_params)) == PROJECTIONS.get(terrain.region)
            and terrain.scale == PROJECTIONS[terrain.region][2]/8192,
            "定位或地图比例无效")
    origin = tuple(origin)
    cells, blocked = prepared
    cells = _safe_cells(cells, blocked)
    issue = origin_issue(terrain, cells, blocked, origin)
    if issue:
        retest = retest_point(terrain, cells, blocked, origin, stopped)
        require(not stopped(), "已停止")
        crosses = retest is not None and crosses_caution(
            terrain, blocked, origin, retest_offset(origin, terrain.scale, *retest))
        return NearbyReport(issue=issue, retest=retest, intersects_caution=crosses)
    results = []
    seen = set()
    for point in catalog.points:
        require(not stopped(), "已停止")
        if point.category != "kiboHabitat" or point.region != terrain.region:
            continue
        require(point.sid and point.sid not in seen, "群落编号缺失或重复")
        seen.add(point.sid)
        if not 2. < dist(origin, (point.x, point.y))*terrain.scale <= 100.:
            continue
        target = projected(terrain.mesh, (point.x, point.y))
        best = attempts = 0
        metres = None
        for legs, height in candidates(terrain, cells, origin, target, stopped):
            attempts += 1
            best = max(best, simulate(terrain, cells, origin, target, legs, height, stopped))
            if best == len(SCENES):
                metres = sum(leg.metres for leg in legs)
                break
            if attempts == 5:
                break
        results.append(NearbyTrial(point.sid, attempts, best, metres))
    require(not stopped(), "已停止")
    return NearbyReport(tuple(results))


def nearby_trials(terrain, volumes, catalog, origin, stopped):
    report = diagnose(terrain, prepare(terrain, volumes, catalog, stopped), catalog, origin, stopped)
    require(report.issue is None, report.issue)
    return report.trials
