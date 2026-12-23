"""双图奇波蛋的静态路网。近地支线回到原空中格，不代表已触地、已刷新或可拾取。"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from math import cos, dist, sin, tau
from types import SimpleNamespace

from src.kibo import egg_patrol, mesh_station, susu
from src.kibo.air_line import crosses_caution, projected
from src.kibo.patrol import REGIONS
from . import apc_network as net
from .apc_entry import vertical_issue
from .apc_flight import Hold, coordinate, finite, require
from .apc_local import VERSION
from .apc_verify import check_path


@dataclass(frozen=True, slots=True)
class Nest:
    region: str
    sid: str
    xy: tuple
    name: str
    renewable: bool
    version: str = VERSION


@dataclass(frozen=True, slots=True)
class Approach:
    nest: Nest
    node: tuple
    height: float
    ground: float
    scale: float
    landing: tuple


@dataclass(frozen=True, slots=True)
class Trip:
    """path 为世界 8 米格，spans 为 (首索引, 尾索引, 世界高度)。

    stops 按首次经过排序，近地为 (索引, Approach)，巡查为 (索引, 蛋点编号)。
    station 仅为静态入口，不保证已解锁，也不把图标当作角色实际位置。
    """
    station: str
    departure: float
    path: tuple
    spans: tuple
    stops: tuple


@dataclass(frozen=True, slots=True)
class Plan:
    region: str
    nests: tuple
    trips: tuple
    blocked: dict
    unmatched: int
    scouts: tuple
    unseen: tuple
    executable: bool = field(default=False, init=False)
    grounded: bool = field(default=False, init=False)
    picked: int = field(default=0, init=False)

    def summary(self):
        total = len(self.nests)
        active = sum(n.renewable for n in self.nests)
        pending = len(self.blocked)
        return (f"{REGIONS[self.region]}共 {total} 个蛋点，刷新巢 {active} 个，具名点 {total-active} 个。"
                f"近地候选 {total-pending} 个，仅可空中巡查 {pending-len(self.unseen)} 个，"
                f"无路线 {len(self.unseen)} 个。未匹配标记 {self.unmatched} 个。"
                "仅静态试算，未确认刷新、触地或交互，未拾取。")


def directory(catalog, region):
    eggs = catalog if isinstance(catalog, egg_patrol.EggCatalog) else egg_patrol.catalog(catalog)
    points = eggs.in_region(region)
    require(points, "本区未找到奇波蛋目录")
    return tuple(Nest(region, p.sid, (p.x, p.y), p.name, egg_patrol.renewable(p)) for p in points)


def _sources(points, region):
    # 不能把筛选后的列表当作避让目录。全区站名还参与同名与过图入口排歧。
    categories = {"eggNest", "exploreChallenge", "kiboDuel", "boss", "地区首领"}
    return Counter(p for p in points if p.category == "transfer" or p.region == region and p.category in categories)


def _site(t, xy, caution):
    return coordinate(xy) and not crosses_caution(t, caution, xy, xy) and t.allowed(xy, xy)


def _link(t, xy, node, span, caution, *, pad=None):
    """entry_windows 核对地面起升和去程。反向单独取剖面，在相同世界高度返回。"""
    end = net.pixel(t.mesh, net.world(node))
    if not coordinate(end) or crosses_caution(t, caution, xy, end):
        return None
    windows = net.entry_windows(t, SimpleNamespace(x=xy[0], y=xy[1]), node, span)
    if not windows:
        return None
    try:
        inbound = t.profile(end, xy)
    except Hold:
        return None
    margin = net.ERROR + 2.
    for lo, hi in windows:
        height = lo if pad is None else (lo+hi)/2
        if pad is not None and not _fits(pad, height):
            continue
        if (finite(height) and span[0] <= height <= span[1]
                and inbound.peak+net.LOW+net.ERROR <= height <= inbound.valley+net.HIGH-net.ERROR
                and any(bottom+margin <= height <= top-margin for bottom, top in inbound.bands)):
            return height
    return None


def _entries(t, catalog, cells, groups, caution, poll):
    # 原 entrances 每站在每个分量仅试到第一条可用路径。先核对身份和完整接入段再择优。
    entries = defaultdict(dict)
    for p in catalog.points:
        if p.region != t.region or p.category != "transfer" or p.prereq or p.sub == "sceneBorderTransfer":
            continue
        require(type(p.sid) is str and p.sid.isprintable() and p.sid and p.sid.strip() == p.sid, "站点编号无效")
        poll()
        try:
            mesh_station.station(catalog, t.region, p.sid)
        except Hold:
            continue
        xy = p.x, p.y
        if not _site(t, xy, caution) or vertical_issue(t, (xy,)):
            continue
        used = set()
        for gap, node in net.entry_cells(t, p, cells, caution):
            group = groups[node]
            if group in used:
                continue
            poll()
            height = _link(t, xy, node, cells[node], caution)
            if height is None:
                continue
            used.add(group)
            options = entries[group]
            item = gap, p.sid, height
            if node not in options or item < options[node]:
                options[node] = item
    return entries


def _fits(pad, height):
    return all(net.LOW+net.ERROR <= height-level <= net.HIGH-net.ERROR
               and any(lo <= level+2. and hi > height+net.ERROR+2. for lo, hi in vertical)
               for level, vertical in pad)


def _pad(t, xy, caution):
    """保留原支线的 1.5 米八向与中心干地、半米高差和垂直净空检查。"""
    ring = (xy,) + tuple((xy[0]+1.5*cos(i*tau/8)/t.scale, xy[1]+1.5*sin(i*tau/8)/t.scale)
                         for i in range(8))
    if not all(_site(t, p, caution) for p in ring) or vertical_issue(t, ring):
        return None
    try:
        pad = tuple((t.ground(p), t.profile(p, p).vertical) for p in ring)
    except Hold:
        return None
    levels = [level for level, _ in pad]
    if max(levels)-min(levels) <= .5 and _fits(pad, levels[0]+20.):
        return pad
    return None


def _approach(t, nest, nests, cells, groups, entries, caution, poll):
    require(not crosses_caution(t, caution, nest.xy, nest.xy), "蛋点在挑战或对决避让范围内")
    require(t.allowed(nest.xy, nest.xy), "蛋点在地图限制范围内")
    ground = t.ground(nest.xy)
    offsets = [(0., 0.)] + [(.7*cos(i*tau/8), .7*sin(i*tau/8)) for i in range(8)]
    unique = landing = connected = False
    for dx, dy in offsets:
        poll()
        xy = nest.xy[0]+dx/t.scale, nest.xy[1]+dy/t.scale
        if any(n.sid != nest.sid and dist(n.xy, xy)*t.scale <= 1. for n in nests):
            continue
        unique = True
        pad = _pad(t, xy, caution)
        if not pad or abs(pad[0][0]-ground) > .25:
            continue
        landing = True
        spot = SimpleNamespace(x=xy[0], y=xy[1])
        for _, node in net.entry_cells(t, spot, cells, caution):
            if groups[node] not in entries:
                continue
            connected = True
            poll()
            height = _link(t, xy, node, cells[node], caution, pad=pad)
            if height is not None:
                return Approach(nest, node, height, pad[0][0], t.scale, xy)
    require(unique, "附近蛋点无法区分")
    require(landing, "近地九点地面、避让或净空不合格")
    require(connected, "附近没有与站点连通的空中格")
    raise Hold("近地往返没有共同通行高度")


def _trip(t, cells, graph, entries, picks, caution, poll, priority):
    """按首次经过分配停点。主线按原网格飞行高度连续换段，不跨缺格或斜切禁区。"""
    def sid(stop):
        return stop.nest.sid if isinstance(stop, Approach) else stop

    marked = {node for node, items in picks.items() if any(sid(s) in priority for s in items)}
    first = marked or set(picks)
    start = min(entries, key=lambda n: (min(dist(n, k) for k in first), n))
    _, station, departure = entries[start]
    path = [start]
    remaining = set(picks)-{start}
    while remaining:
        poll()
        goals = (remaining & marked) or remaining
        segment = net.shortest(graph, path[-1], goals)
        require(segment and segment[0] == path[-1] and segment[-1] in goals, "拾蛋航段断开")
        path.extend(segment[1:])
        remaining.difference_update(segment)
    spans = tuple(net.smooth(graph, path)) if len(path) > 1 else ((0, 0, departure),)
    try:
        check_path(cells, {"route": path, "spans": spans})
    except ValueError as exc:
        raise Hold(str(exc)) from exc
    seen, visits = set(), []
    previous = None
    for index, node in enumerate(path):
        poll()
        xy = net.pixel(t.mesh, net.world(node))
        if previous is not None:
            require(t.allowed(previous, xy) and t.allowed(xy, previous)
                    and not crosses_caution(t, caution, previous, xy), "拾蛋主线进入限制或避让范围")
        previous = xy
        if node in picks and node not in seen:
            seen.add(node)
            for stop in sorted(picks[node], key=lambda s: (sid(s) not in priority, sid(s))):
                visits.append((index, stop))
    require(seen == set(picks), "拾蛋路线缺少停点")
    return Trip(station, departure, tuple(path), spans, tuple(visits))


def _survey(t, nests, blocked, cells, groups, graph, entries, caution, poll):
    points = {n.sid: projected(t.mesh, n.xy) for n in nests if n.sid in blocked}
    layers = {}
    for sid, p in points.items():
        poll()
        layers[sid] = t.mesh.levels(*p)
    require(all(finite(*levels) for levels in layers.values()), "蛋点楼层数据异常")
    targets = net.cover_sets(t.mesh, cells, points, layers)
    left = set(points)
    scouts = []
    sizes = Counter(groups.values())
    for group in sorted(entries, key=lambda k: -sizes[k]):
        poll()
        options = {k: ids & left for k, ids in targets.items() if groups[k] == group and ids & left}
        picks = net.assign(options, options)
        if picks:
            trip = _trip(t, cells, graph, entries[group], picks, caution, poll, set())
            scouts.append(trip)
            left.difference_update(sid for _, sid in trip.stops)
    return tuple(scouts), tuple(sorted(left))


def plan(t, volumes, catalog, stopped=lambda: False, markers=(), *, progress=lambda text: None) -> Plan:
    """传入同版 apc_local 地形、原体素及完整素素目录。只读，取消时不返回部分计划。"""
    from src.kibo import foot_approach

    cancelled = False

    def poll():
        nonlocal cancelled
        try:
            cancelled = cancelled or stopped() is not False
        except Exception as exc:
            cancelled = True
            raise Hold("拾蛋试算的停止信号异常") from exc
        require(not cancelled, "拾蛋试算已停止")

    poll()
    volumes = tuple(volumes)
    region = t.region
    eggs = egg_patrol.catalog(catalog)
    nests = directory(eggs, region)
    points = tuple(catalog.points)
    sources = _sources(points, region)
    marked, unmatched = eggs.priorities(region, markers)
    priority = {p.sid for p in marked}
    gated = {p.sid for p in eggs.in_region(region) if p.prereq}
    events = [p for p in points if p.region == region and p.category in ("exploreChallenge", "kiboDuel", "boss")]
    require({p.category for p in events} == {"exploreChallenge", "kiboDuel", "boss"}
            and all(coordinate((p.x, p.y)) for p in events), "缺少完整的挑战、对决或首领避让数据")
    progress(f"正在核对{REGIONS[region]}的蛋点、体素和空中通道…")
    poll()
    # 原 Volume 未保存地区，不能仅凭精度认定和传入的地形同源。
    try:
        binding = foot_approach._check(t, volumes, region)
        foot_approach._verified_links(t, volumes, poll)
    except Hold:
        raise
    except (OSError, ValueError, AttributeError, KeyError, TypeError, IndexError):
        raise Hold("拾蛋需要同版原始地形及完整体素") from None
    poll()
    caution = frozenset(net.caution_cells(t, catalog))
    require(caution, "缺少挑战和对决避让格")
    cells = {k: span for k, span in net.nodes(t, volumes, catalog).items() if k not in caution}
    poll()
    require(all(len(s) == 2 and finite(*s) and s[0] <= s[1] for s in cells.values()), "空中格高度异常")
    graph = net.edges(cells)
    groups = net.components(graph)
    poll()
    entries = _entries(t, catalog, cells, groups, caution, poll)
    blocked = {}
    by_group = defaultdict(lambda: defaultdict(list))
    for index, nest in enumerate(nests, 1):
        progress(f"{index}/{len(nests)} · {nest.name} · 核对近地往返…")
        poll()
        if nest.sid in gated:
            blocked[nest.sid] = "存在未验证的前置条件"
        elif not entries:
            blocked[nest.sid] = "没有可接入的同区站点"
        else:
            try:
                stop = _approach(t, nest, nests, cells, groups, entries, caution, poll)
            except Hold as error:
                poll()
                blocked[nest.sid] = str(error)
            else:
                by_group[groups[stop.node]][stop.node].append(stop)
    poll()
    trips = [_trip(t, cells, graph, entries[group], picks, caution, poll, priority)
             for group, picks in by_group.items()]
    trips.sort(key=lambda trip: not any(s.nest.sid in priority for _, s in trip.stops))
    scouts, unseen = _survey(t, nests, blocked, cells, groups, graph, entries, caution, poll)
    ids = [s.nest.sid for trip in trips for _, s in trip.stops]
    surveyed = [sid for trip in scouts for _, sid in trip.stops]
    require(Counter(ids+list(blocked)) == Counter(n.sid for n in nests)
            and Counter(surveyed+list(unseen)) == Counter(blocked.keys()), "蛋点遗漏或重复")
    poll()
    require(binding == foot_approach._check(t, volumes, region) and points == tuple(catalog.points)
            and nests == directory(catalog, region), "地形或蛋点目录已变化")
    require(sources == _sources(susu.load().points, region), "蛋点、站点或避让目录不完整或已变化")
    poll()
    return Plan(region, nests, tuple(trips), blocked, unmatched, scouts, unseen)
