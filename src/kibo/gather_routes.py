"""按本地点位、已知起点和捡蛋试算规划两张地图的只读行程。"""
from collections import defaultdict
from dataclasses import dataclass
from math import dist

from .patrol import PROJECTIONS, REGIONS
from .patrol_mesh.apc_flight import coordinate
from .susu import SusuPoint

_PRIORITY = {"近地候选": 0, "仅预览": 1, "仅巡查": 2, "无路线": 3}


def xy(point):
    return point.x, point.y


def group(point):
    if point.category == "eggNest":
        return "奇波蛋"
    if point.category == "gather":
        return point.sub or "其他采集"
    return None


@dataclass(frozen=True)
class GatherLeg:
    station: SusuPoint
    items: tuple[SusuPoint, ...]
    access: str = "仅预览"
    unlocked: bool = False
    executable = False
    preview_kind = "gather-preview"

    @property
    def region(self):
        return self.station.region

    @property
    def name(self):
        return f"{REGIONS[self.region]} · {self.station.name}"

    @property
    def stops(self):
        return tuple(map(xy, self.items))

    @property
    def points(self):
        # 同地不同物品都保留，地图折线不重复绘制同一点。
        result = [xy(self.station)]
        for stop in self.stops:
            if dist(result[-1], stop) > 1e-5:
                result.append(stop)
        return tuple(result)

    @property
    def metres(self):
        points = self.points
        return sum(map(dist, points, points[1:])) * PROJECTIONS[self.region][2] / 8192

    @property
    def value(self):
        """预览分数。长距离跨越和折返增加成本，同地多物品不重复计路程。"""
        path = self.points
        longest = max(map(dist, path, path[1:]), default=0.)
        span = max(dist(path[0], p) for p in path)
        scale = PROJECTIONS[self.region][2] / 8192
        length = self.metres
        return len(self.items) / (1. + length + (longest * scale + max(0., length - span * scale)) / 2)


def _evidence(keys):
    result = set()
    for item in keys:
        if (type(item) is not tuple or len(item) != 2 or type(item[0]) is not str or item[0] not in REGIONS
                or type(item[1]) is not str or not item[1].strip()):
            raise ValueError("需要提供地图和点位编号")
        result.add(item)
    return result


def _access(point, visits):
    visit = visits.get((point.region, point.sid))
    if visit is None:
        return "仅预览"
    if (point.category != "eggNest" or visit.point != point or visit.kind not in _PRIORITY
            or visit.kind == "近地候选" and point.prereq):
        raise ValueError("蛋点资料已变化，请重新试算")
    return visit.kind


def _segments(station, points, limit, cancel=None):
    # 每个点只构造一次坐标键，优先收完同一地点，再移向下一站。
    sites = defaultdict(list)
    for point in points:
        sites[xy(point)].append(point)
    for site in sites.values():
        site.sort(key=lambda p: p.sid, reverse=True)
    while sites:
        if cancel is not None and cancel():
            return
        origin, line = xy(station), []
        while sites and len(line) < limit:
            if cancel is not None and cancel():
                return
            origin = min(sites, key=lambda p: (dist(origin, p), p))
            stack = sites[origin]
            while stack and len(line) < limit:
                line.append(stack.pop())
            if not stack:
                del sites[origin]
        yield tuple(line)


def plan(points, *, region=None, category=None, query="", limit=12, done=(), unlocked=None,
         visits=None, cancel=None):
    """未核实解锁时仅列静态起点。显式传入解锁清单时，禁止补入未经确认的起点。"""
    if (type(limit) is not int or not 1 <= limit <= 32
            or type(query) is not str or region is not None and region not in REGIONS):
        raise ValueError("请检查地图及每段点数")
    query = query.strip().casefold()
    finished = _evidence(done)
    allowed = None if unlocked is None else _evidence(unlocked)
    if visits is None:
        visits = {}
    seen = {}
    stations, wanted = defaultdict(list), defaultdict(list)
    for p in points:
        if cancel is not None and cancel():
            return []
        if p.region not in REGIONS or region is not None and p.region != region:
            continue
        if not coordinate(xy(p)) or type(p.sid) is not str or not p.sid.strip():
            continue
        key = (p.region, p.sid)
        if p.category == "transfer" and p.sub in ("transfer", "subTransfer") and not p.prereq:
            if allowed is None or key in allowed:
                stations[p.region].append(p)
            continue
        kind = group(p)
        if not kind or key in finished:
            continue
        if key in seen:
            if seen[key] != p:
                raise ValueError("同区点位编号冲突，请检查地图数据")
            continue
        seen[key] = p
        if (category and kind != category
                or query and query not in p.name.casefold() and query not in str(p.sid).casefold()):
            continue
        wanted[p.region].append(p)
    groups = defaultdict(list)
    for area, targets in wanted.items():
        if not stations[area]:
            raise ValueError(f"{REGIONS[area]}没有可作起点的传送点")
        for p in targets:
            if cancel is not None and cancel():
                return []
            station = min(stations[area], key=lambda s: (dist(xy(s), xy(p)), s.sid))
            groups[station, _access(p, visits)].append(p)
    legs = [GatherLeg(station, batch, access, allowed is not None)
            for (station, access), targets in groups.items()
            for batch in _segments(station, targets, limit, cancel)]
    return sorted(legs, key=lambda leg: (_PRIORITY[leg.access], -leg.value, leg.region,
                                          leg.station.sid, leg.items[0].sid))


def plan_regions(points, *, region=None, category=None, query="", limit=12, done=(),
                 unlocked=None, visits=None, cancel=None):
    """Plan each requested map independently for a resilient read-only preview.

    ``plan`` remains the compatibility API and keeps its original exceptions.
    This helper returns ``(legs, failures)`` where failures contain only a map
    key and stable exception type.  A bad map never hides a successful map.
    """
    regions = (region,) if region is not None else tuple(REGIONS)
    all_legs, failures = [], []
    for area in regions:
        if cancel is not None and cancel():
            break
        try:
            all_legs.extend(plan(points, region=area, category=category, query=query,
                                 limit=limit, done=done, unlocked=unlocked,
                                 visits=visits, cancel=cancel))
        except (ValueError, KeyError, TypeError) as exc:
            failures.append((area, type(exc).__name__))
    return all_legs, tuple(failures)
