"""从原站点独立寻找额外观测短线。只做静态和九模型试算，不串联或改写原路网。"""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import copy
from functools import lru_cache
from heapq import heappop, heappush
from math import dist, sqrt

from src.kibo import habitat_patrol as hp, susu
from src.kibo.air_line import projected
from src.kibo.patrol import REGIONS, Route
from . import apc_network as net
from .apc_flight import Hold, coordinate, finite, require
from .apc_verify import check_path, verify


# 只限制发现工作量。未搜索到的格和未完成模拟的候选都不计入覆盖。
_LABELS = 6
_MAX_NODES = 21
_MAX_TRIALS = 96


def _sources(points, region):
    # 跨区同名也参与原站点排歧。不能以筛过群落或避让点的目录替代原目录。
    categories = {"kiboHabitat", "exploreChallenge", "kiboDuel", "boss", "地区首领"}
    return Counter(p for p in points if p.category == "transfer" or p.region == region and p.category in categories)


def _paths(t, graph, starts, stopped):
    """多源按里程和地形风险扩展。每格保留少量不同的站点、入口组合。"""
    @lru_cache(8192)
    def penalty(a, b):
        start, end = net.pixel(t.mesh, net.world(a)), net.pixel(t.mesh, net.world(b))
        try:
            t.profile(start, end)
        except Hold:
            return None
        # 实际制动后的采样相位会变化。把另一组采样中有缺面的边排后，
        # 不用它代替原剖面，也不据此放行或删除整条通道。
        try:
            for i in range(1, 9):
                t.ground(tuple(x+(y-x)*i/9 for x, y in zip(start, end)))
        except Hold:
            return t.max_segment
        return 0.

    queue = []
    seen = defaultdict(set)
    for sid, origin, node, entry, gap in starts:
        heappush(queue, (gap, gap, (node,), sid, origin, entry, ()))
    while queue:
        require(not stopped(), "已停止绕行试算")
        cost, length, path, sid, origin, entry, windows = heappop(queue)
        node = path[-1]
        source = sid, path[0]
        labels = seen[node]
        if source in labels or len(labels) >= _LABELS:
            continue
        labels.add(source)
        yield sid, origin, entry, path, windows, length
        if len(path) >= _MAX_NODES:
            continue
        for other, _, span in graph[node]:
            require(not stopped(), "已停止绕行试算")
            if len(seen[other]) >= _LABELS or source in seen[other] or other in path:
                continue
            step = dist(net.world(node), net.world(other))
            if length+step <= 250. and (extra := penalty(node, other)) is not None:
                heappush(queue, (cost+step+extra, length+step, path+(other,), sid, origin, entry, windows+(span,)))


def _schedules(entry, windows, cell, samples):
    """用所有楼层反算末边的高度范围，只作搜索剪枝。最后仍要用原覆盖器逐站检查。"""
    low, high = windows[-1] if windows else cell
    goals = set()
    for _, gap, levels in samples:
        room = sqrt(max(0., 82.**2-gap**2)) - net.ERROR - 4.
        lo, hi = max(low, max(levels)-room), min(high, min(levels)+room)
        if lo <= hi:
            pad = 0. if lo <= entry <= hi else min(.05, (hi-lo)/2.)
            goals.add(min(hi-pad, max(lo+pad, entry)))
    for goal in sorted(goals, key=lambda h: (abs(h-entry), h)):
        # 从末段向前回推。只有相邻边的公共格内才能换高，两段端点均保留。
        end = len(windows)
        y = goal
        spans = []
        for i in range(end-1, -1, -1):
            lo, hi = windows[i]
            if not lo <= y <= hi:
                spans.append((i+1, end, y))
                end = i+1
                y = min(hi, max(lo, y))
        spans.append((0, end, y))
        yield tuple(reversed(spans))


def _stops(lookup, path, spans, remaining):
    # 换高点须同时满足进出高度。先分配末站，前面的站只补未覆盖的群落。
    heights = defaultdict(set)
    for start, end, y in spans:
        for index in range(start, end+1):
            heights[index].add(y)
    claimed, stops = set(), []
    for i in range(len(path)-1, -1, -1):
        node = path[i]
        if i != len(path)-1 and (i < 2 or any(dist(net.world(node), net.world(s["node"])) < 16. for s in stops)):
            continue
        ids = remaining.intersection(*(lookup.at(node, y) for y in heights[i])) - claimed
        if ids:
            claimed.update(ids)
            stops.append(dict(node=node, ids=sorted(ids)))
        elif not stops:
            return []
    return stops[::-1]


def _search(t, volumes, catalog, sites, remaining, stopped):
    region, mesh = t.region, t.mesh
    blocked = frozenset(net.caution_cells(t, catalog))
    require(blocked and not stopped(), "缺少避让格或已停止绕行试算")
    cells = {k: span for k, span in net.nodes(t, volumes, catalog).items() if k not in blocked}
    require(all(finite(lo, hi) and lo <= hi for lo, hi in cells.values()), "空中格高度无效")
    require(not stopped(), "已停止绕行试算")
    graph = net.edges(cells)
    starts = hp._station_entries(t, catalog, cells, blocked, stopped)
    lookup = hp.ScanCoverage(mesh, cells, blocked, {k: v for k, v in sites.items() if k in remaining}, stopped)
    candidates = []
    for sid, origin, entry, path, windows, length in _paths(t, graph, starts, stopped):
        node = path[-1]
        for spans in _schedules(entry, windows, cells[node], lookup.samples.get(node, ())):
            require(not stopped(), "已停止绕行试算")
            stops = _stops(lookup, path, spans, remaining)
            if not stops:
                continue
            heights = [entry] + [s[2] for s in spans]
            change = sum(abs(a-b) for a, b in zip(heights, heights[1:]))
            rank = (change + .03*length, len(spans), length, sid, path)
            candidates.append((rank, sid, origin, entry, path, spans, stops))

    legs, results = [], []
    used = set()
    attempts = 0
    while candidates and remaining and attempts < _MAX_TRIALS:
        require(not stopped(), "已停止绕行试算")
        options = []
        for index, (rank, _, _, _, _, _, stops) in enumerate(candidates):
            if index % 64 == 0:
                require(not stopped(), "已停止绕行试算")
            if remaining.isdisjoint(stops[-1]["ids"]):
                continue
            count = sum(len(remaining.intersection(s["ids"])) for s in stops)
            options.append((-count, rank, index))
        if not options:
            break
        _, _, index = min(options)
        _, sid, origin, entry, path, spans, _ = candidates.pop(index)
        stops = _stops(lookup, path, spans, remaining)
        if not stops or not hp.safe_path(t, blocked, origin, path):
            continue
        leg = dict(route=path, entry=dict(station=sid, y=entry), visits=stops, spans=spans)
        check_path(cells, leg)
        name = f"{REGIONS[region]} · 绕行短线 {len(legs)+1}"
        attempts += 1
        trial = hp.simulate_line(t, origin, leg, name, stopped, blocked=blocked, first_failure=True)
        require(not stopped(), "已停止绕行试算")
        if not (trial.passed == trial.attempts == 9 and trial.prefix == trial.stops == len(stops)
                and not trial.reason):
            continue
        groups = tuple(tuple(s["ids"]) for s in stops)
        ids = tuple(uid for group in groups for uid in group)
        require(len(set(ids)) == len(ids) and set(ids) <= remaining, "新增群落重复或不在试算范围")
        coords = (origin, *(net.pixel(mesh, net.world(k)) for k in path))
        markers = tuple(net.pixel(mesh, net.world(s["node"])) for s in stops)
        route = Route(name, name, region, coords, markers, len(legs)+1, len(ids))
        results.append(hp.Trial(name, len(stops), trial.prefix, trial.passed, trial.attempts, "",
                                route, ids, groups=groups))
        used.update(ids)
        remaining.difference_update(ids)
        legs.append(leg)
    require(not stopped(), "已停止绕行试算")
    if legs:
        verify(t, volumes, catalog, dict(region=region, legs=legs, missing=sorted(set(sites)-used)))
    return tuple(results)


def detours(terrain, volumes, catalog, exclude, stopped) -> tuple[hp.Trial, ...]:
    """以完整目录和同区已覆盖编号集合试算。只返回新增的、整线通过九组模型的独立短线。"""
    from src.kibo import foot_approach

    cancelled = False

    def poll():
        nonlocal cancelled
        cancelled = cancelled or stopped() is not False
        require(not cancelled, "已停止绕行试算")
        return False

    poll()
    region = terrain.region
    volumes = tuple(volumes)
    binding = foot_approach._check(terrain, volumes, region)
    hp._check_models()
    points = tuple(catalog.points)
    sites = {}
    for p in points:
        if p.region == region and p.category == "kiboHabitat":
            require(type(p.sid) is str and p.sid.strip() and p.sid not in sites and coordinate((p.x, p.y)),
                    "群落编号或位置无效")
            sites[p.sid] = projected(terrain.mesh, (p.x, p.y))
    require(not isinstance(exclude, (str, bytes)), "请提供已覆盖群落的编号集合")
    skipped = frozenset(exclude)
    require(sites and skipped <= sites.keys(), "绕行试算的群落目录或排除范围无效")
    remaining = set(sites)-skipped
    poll()
    if not remaining:
        return ()
    sources = _sources(points, region)
    require(sources == _sources(susu.load().points, region), "群落、站点或避让目录不完整")
    foot_approach._verified_links(terrain, volumes, poll)
    # 只缓存本轮完全相同的查询，不替换调用方提供的剖面、体素和区域限制。
    t = copy(terrain)
    t.ground = lru_cache(32768)(t.ground)
    t.profile = lru_cache(8192)(t.profile)
    try:
        result = _search(t, volumes, catalog, sites, remaining, poll)
    finally:
        del t.ground, t.profile
    poll()
    require(points == tuple(catalog.points) and binding == foot_approach._check(terrain, volumes, region)
            and sources == _sources(susu.load().points, region),
            "群落目录或三维地形已变化")
    poll()
    return result
