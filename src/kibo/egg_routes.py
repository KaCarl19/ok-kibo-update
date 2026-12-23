"""按区复核拾蛋路线。给界面的仅为选中停点实际经过的局部折线。"""
from dataclasses import dataclass
from math import dist
from types import SimpleNamespace

from . import egg_patrol
from .patrol import PROJECTIONS, REGIONS, VERSION, Route, require
from .patrol_mesh import apc_eggs as eggs, apc_local, apc_network as net
from .patrol_mesh.apc_flight import coordinate, finite

NEAR, SCOUT, UNSEEN = "近地候选", "仅巡查", "无路线"


@dataclass(frozen=True)
class Visit:
    point: object
    kind: str
    reason: str
    route: Route | None = None
    clipped: bool = False
    station: str = ""
    trip: int = 0
    number: int = 0
    total: int = 0


def _segment(mesh, gate, trip, first, last, stop, point, kind):
    scale = mesh.map_params[2]/8192
    path = [(gate.x, gate.y)] if first is None else []
    path.extend(net.pixel(mesh, net.world(node)) for node in trip.path[first:last+1])
    if kind == NEAR:
        require(stop.node == trip.path[last] and stop.scale == scale and coordinate(stop.landing)
                and dist(stop.landing, (point.x, point.y))*scale <= .7+1e-9,
                "蛋点接入与路线不符")
        path.append(stop.landing)
    # 同一空中格可能停留多次。只沿原折线走到巡查位或原近地支段，绝不插值连到蛋点。
    unique = []
    for xy in path:
        if not unique or dist(xy, unique[-1]) > 1e-5:
            unique.append(xy)
    if len(unique) < 2:
        return None, False
    start = len(unique)-1
    length = 0.
    while start:
        length += dist(unique[start], unique[start-1])*scale
        if length > 250.:
            break
        start -= 1
    require(start < len(unique)-1, "蛋点接入过长")
    key = f"egg-preview/{point.region}/{point.sid}"
    title = f"{kind} · {'末段' if start else '本站路段'}"
    return Route(key, title, point.region, tuple(unique[start:]), targets=1), bool(start)


def review(plan, catalog):
    """原完整清单及分区必须一一对应。无路线也要列出具体原因。"""
    require(type(plan) is eggs.Plan and plan.region in REGIONS and plan.executable is False
            and plan.grounded is False and type(plan.picked) is int and plan.picked == 0,
            "拾蛋试算状态无效")
    region = plan.region
    original = egg_patrol.catalog(catalog)
    nests = eggs.directory(original, region)
    require(nests == plan.nests and type(plan.blocked) is dict, "本区蛋点已变化")
    points = {p.sid: p for p in original.in_region(region)}
    index = {n.sid: n for n in nests}
    mesh = SimpleNamespace(map_params=PROJECTIONS[region])
    found = {}

    def add(sid, kind, route=None, clipped=False, *, station="", trip=0, number=0, total=0):
        reason = plan.blocked.get(sid, "")
        require(sid in points and sid not in found and (sid in plan.blocked) == (kind != NEAR)
                and (kind == NEAR or type(reason) is str and reason.strip()), "蛋点漏列、重复或状态冲突")
        found[sid] = Visit(points[sid], kind, reason, route, clipped, station, trip, number, total)

    for kind, trips in ((NEAR, plan.trips), (SCOUT, plan.scouts)):
        for trip_no, trip in enumerate(trips, 1):
            gates = [p for p in catalog.points if p.region == region and p.sid == trip.station
                     and p.category == "transfer" and p.sub != "sceneBorderTransfer" and not p.prereq]
            require(len(gates) == 1 and trip.path and trip.stops and finite(trip.departure),
                    "拾蛋入口失效")
            first = {}
            for i, node in enumerate(trip.path):
                require(type(node) is tuple and len(node) == 2 and all(type(v) is int for v in node)
                        and (not i or max(abs(a-b) for a,b in zip(node, trip.path[i-1])) == 1),
                        "拾蛋网格不连续")
                first.setdefault(node, i)
            previous = start = None
            for order, (i, stop) in enumerate(trip.stops, 1):
                require(type(i) is int and 0 <= i < len(trip.path) and first[trip.path[i]] == i
                        and (previous is None or previous <= i), "拾蛋站序异常")
                if i != previous:
                    start, previous = previous, i
                if kind == NEAR:
                    require(type(stop) is eggs.Approach and type(stop.nest) is eggs.Nest
                            and index.get(stop.nest.sid) == stop.nest and not points[stop.nest.sid].prereq,
                            "近地候选与蛋点不符")
                    sid = stop.nest.sid
                else:
                    require(type(stop) is str and stop in points, "巡查点与目录不符")
                    sid = stop
                route, clipped = _segment(mesh, gates[0], trip, start, i, stop, points[sid], kind)
                add(sid, kind, route, clipped, station=gates[0].name, trip=trip_no,
                    number=order, total=len(trip.stops))
    for sid in plan.unseen:
        add(sid, UNSEEN)
    require(found.keys() == points.keys() and plan.blocked.keys() <= points.keys(), "蛋点清单不完整")
    return tuple(found[sid] for sid in points)


def prepare(folder, catalog, regions, stopped, progress):
    """整批通过后才交付完整的三维计划和截取的展示路线。两者不可互换。"""
    require(folder.name == VERSION and type(regions) is tuple and regions
            and all(r in REGIONS for r in regions) and len(set(regions)) == len(regions),
            "缺少匹配的三维资源或地图")
    original = tuple(catalog.points)
    plans, outcomes = [], []
    for region in regions:
        require(stopped() is False, "拾蛋试算已停止")
        progress(f"正在读取{REGIONS[region]}三维网格…")
        require(stopped() is False, "拾蛋试算已停止")
        terrain = apc_local.load(folder, region, catalog)
        require(terrain.region == region and tuple(terrain.mesh.map_params) == PROJECTIONS[region],
                "拾蛋地形投影错误")
        require(stopped() is False, "拾蛋试算已停止")
        plan = eggs.plan(terrain, apc_local.cached(folder, region), catalog, stopped, progress=progress)
        require(plan.region == region and stopped() is False, "拾蛋试算跨区或已停止")
        outcomes.extend(review(plan, catalog))
        plans.append(plan)
        del terrain
    require(tuple(catalog.points) == original and stopped() is False, "目录变化或拾蛋试算已停止")
    return tuple(plans), tuple(outcomes)


def check(folder, catalog, regions, stopped, progress):
    return prepare(folder, catalog, regions, stopped, progress)[1]
