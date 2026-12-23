"""双图巡游清单、目标筛选和逐线模拟。模拟结果不能写入实扫统计。"""
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import islice
import json
from math import cos, dist, floor, hypot, sin, tau
from types import SimpleNamespace

from src.kibo.air_line import air_plan, crosses_caution, footprint, projected
from src.kibo.capture_cards import Card, CardWheel, InventoryPage
from src.kibo.encounter import Encounter, SPECIAL, Sight, intent
from src.kibo.lineage import GroupTarget, SPECIES, attackable, lineage
from src.kibo.mesh_sketch import Sketch
from src.kibo.patrol import PROJECTIONS, REGIONS, VERSION, Hold, Route, _unique_fields, read_file, require
from src.kibo.patrol_mesh.apc_batch import SCENARIOS, traverse
from src.kibo.patrol_mesh.apc_entry import vertical_issue
from src.kibo.patrol_mesh.apc_flight import Flight, finite
from src.kibo.patrol_mesh.apc_local import cached, load
from src.kibo.patrol_mesh.apc_network import (ERROR, SIDE, caution_cells, components, edges,
                                             entrance, entrances, entry_cells, nodes, pixel, world)
from src.kibo.patrol_mesh.apc_pilots import EXTRA, routes, visits
from src.kibo.patrol_mesh.apc_verify import verify


@dataclass(frozen=True)
class Targets:
    species: str = ""
    family: bool = False
    site: tuple = ()

    def __post_init__(self):
        require(type(self.species) is str and (not self.species or attackable(self.species)), "请选择允许战斗的普通物种")
        require(type(self.family) is bool and type(self.site) is tuple, "同源或群落选项无效")
        require(not self.site or (self.species and len(self.site) == 2 and all(type(value) is str and value.strip()
                                 for value in self.site) and self.site[0] in REGIONS), "指定群落需要有效区域、编号和物种")

    @property
    def allowed(self):
        return tuple(code for code in lineage(self.species, self.family) if attackable(code))

    def matches(self, point):
        if self.site and self.site != (point.region, point.sid):
            return False
        try:
            group = GroupTarget.select(point, False)
        except ValueError:
            return False
        return group.species in self.allowed

    def encounter(self, point, session, epoch, limit=1):
        group = GroupTarget.select(point, self.family)
        return PatrolEncounter(session, epoch, group.region, group.site, group.species, limit,
                               include_family=self.family, attacks=self.allowed if self.matches(point) else ())


class PatrolEncounter(Encounter):
    def __init__(self, *args, attacks, **kwargs):
        super().__init__(*args, **kwargs)
        self.attacks = attacks

    def intent(self, sight, now):
        if not isinstance(sight, Sight) or type(sight.kind) is not str or type(sight.species) is not str:
            return None
        if sight.kind in SPECIAL:
            return intent(sight, (*self.scope[:4], sight.species), now)
        if sight.species in self.attacks:
            return super().intent(sight, now)
        return None


def rehearse(policy, point):
    from src.kibo.camera import EncounterPort
    from apmap.bsm.kibo_catch import CatchFrame
    group = GroupTarget.select(point, False)
    sight = Sight(1, 1, group.region, group.site, "模拟刷新", "模拟实体", group.species, 10.,
                  kind="ordinary", locked=True, world=True, at_site=True, passive_team=True,
                  no_pending_damage=True, isolated_normal=True, known_clear=True, single_target=True,
                  non_damaging=True, aimed=True, bag_space=True, free_cards=1, skill_ready=True)
    # 模拟六张卡。第二屏才出现最优卡，跨页重叠的库存不得相加。
    cards = (Card("普通甲", "standard", 1, 2), Card("普通丙", "standard", 2, 12),
             Card("普通丁", "standard", 1, 6), Card("金色", "gold", 4, 20),
             Card("彩色", "rainbow", 5, 99), Card("普通乙", "standard", 1, 9))
    wheel = CardWheel.from_pages(tuple(
        InventoryPage(1, "模拟卡单", offset+1, offset, cards[offset:offset+5], "普通乙",
                      first=offset == 0, last=offset == 1, unfiltered=True, verified=True)
        for offset in range(2)))
    special = replace(sight, kind="异色", isolated_normal=False, known_clear=False, wheel=wheel, free_cards=9)
    scenarios = ((sight, sight, "attack" if policy.matches(point) else None),
                 (special, special, "capture" if SPECIES[group.species][6] else None),
                 (sight, special, None), (replace(special, free_cards=0), special, None),
                 (replace(sight, kind="unknown"), sight, None))
    for initial, last, expected in scenarios:
        encounter = policy.encounter(point, 1, 1)
        frames = iter(replace(sample, frame=10.+index*.08) for index, sample in enumerate((initial, initial, initial, last)))
        now = 10.

        def read():
            nonlocal now
            sample = next(frames)
            now = sample.frame
            return sample

        port = EncounterPort(encounter, read, lambda: now, lambda: True)
        try:
            actions = [port.step() for _ in range(3)]
            require(actions == [None, None, expected], "演练未能复核目标或当前已有任务占用")
            now += .1
            if expected == "capture":
                require(port.capture_cards == ["普通乙"], "星结卡选择与保护规则不符")
                result = CatchFrame(True, True, "异色", "异色"+point.name)
                require(port.catch_result(last.identity, result, now), "模拟捕捉结算不一致")
            elif expected == "attack":
                require(port.receipt(last.identity, "defeated", now), "模拟击杀结算不一致")
        finally:
            port.stop()
    return tuple(expected for _, _, expected in scenarios)


@dataclass(frozen=True)
class Assignment:
    point: object
    line: str = ""
    stop: int = 0


@dataclass(frozen=True)
class Trial:
    name: str
    stops: int
    prefix: int
    passed: int
    attempts: int
    reason: str
    alternative: Route | None = None
    covered: tuple = ()
    near: bool = False
    groups: tuple = ()


def rehearse_arrivals(policy, assignments, results):
    points = {(row.point.region, row.point.sid): row.point for row in assignments}
    arrivals = {}
    for trial in results:
        if (not trial.near or not trial.alternative or trial.reason or trial.stops < 1
                or trial.prefix != trial.stops or trial.passed != trial.attempts
                or trial.attempts != len(SCENARIOS + EXTRA) or len(trial.covered) != 1):
            continue
        key = (trial.alternative.region, trial.covered[0])
        if key in arrivals or key not in points:
            continue
        try:
            arrivals[key] = rehearse(policy, points[key])[:2]
        except ValueError:
            arrivals[key] = None
    return arrivals


def safe_path(terrain, blocked, origin, path, approach=None):
    previous = origin
    for node in path:
        target = pixel(terrain.mesh, world(node))
        if crosses_caution(terrain, blocked, previous, target):
            return False
        previous = target
    return approach is None or not crosses_caution(terrain, blocked, previous, approach)


def simulate_line(terrain, origin, leg, name, stopped, approach=None, *, blocked=None, target=None,
                  first_failure=False):
    cases = SCENARIOS + EXTRA
    visits = {tuple(visit["node"]) for visit in leg["visits"]}
    counts = []
    failures = Counter()

    def motion(start, end):
        require(not crosses_caution(terrain, blocked, start, end), "模拟位移进入避让区")

    def finish(position, height):
        require(landing_candidate(terrain, projected(terrain.mesh, position), height, target),
                "模拟实际终点不满足近距地面要求")

    require(not stopped(), "已停止")
    if blocked is not None and not safe_path(terrain, blocked, origin, leg["route"], approach):
        return Trial(name, len(visits), 0, 0, len(cases), "计划航段进入避让区")
    for speed, delay in cases:
        require(not stopped(), "已停止")
        reached = 0
        try:
            for _ in traverse(terrain, origin, leg, speed, delay, stopped=stopped, approach=approach,
                              check_motion=motion if blocked is not None else None,
                              check_finish=finish if target is not None else None):
                reached += 1
            require(reached == len(visits), "扫描位不完整")
        except Hold as exc:
            require(not stopped(), "已停止")
            failures[str(exc)] += 1
            if first_failure:
                return Trial(name, len(visits), min([*counts, reached]), len(counts), len(cases), str(exc))
        counts.append(reached)
    reason = failures.most_common(1)[0][0] if failures else ""
    return Trial(name, len(visits), min(counts), len(cases)-sum(failures.values()), len(cases), reason)


def landing_candidate(terrain, center, height, target):
    target = tuple(map(float, target))
    if dist(center, target) > 10.:
        return False
    ring = [center] + [(center[0]+1.5*cos(tau*index/8), center[1]+1.5*sin(tau*index/8)) for index in range(8)]
    points = [pixel(terrain.mesh, position) for position in ring]
    if vertical_issue(terrain, points):
        return False
    try:
        ground = [terrain.ground(point) for point in points]
        if max(ground)-min(ground) > .5 or abs(terrain.ground(pixel(terrain.mesh, target))-ground[0]) > 2.:
            return False
        return all(any(low <= level+2. and high > height+Flight.max_error+2.
                       for low, high in terrain.profile(point, point).vertical)
                   for point, level in zip(points, ground))
    except Hold:
        return False


def approach_options(terrain, cells, blocked, node, height, target, stopped):
    origin = world(node)
    if dist(origin, target) > 30.:
        return
    target = tuple(map(float, target))
    offsets = sorted((east*east+north*north, east, north) for east in range(-10, 11, 2)
                     for north in range(-10, 11, 2) if east*east+north*north <= 100)
    for center in [origin]+[(target[0]+east, target[1]+north) for _, east, north in offsets]:
        require(not stopped(), "已停止")
        if center != origin and not 3. < dist(center, origin) <= 20.:
            continue
        if not landing_candidate(terrain, center, height, target):
            continue
        if center == origin:
            yield None
            continue
        endpoint = pixel(terrain.mesh, center)
        sketch = Sketch(terrain.region, 0, (pixel(terrain.mesh, origin), endpoint))
        try:
            steps = air_plan(sketch, terrain, cells, stopped)
            if any(not step.low <= height <= step.high for step in steps):
                continue
            terrain.profile(*sketch.points)
        except Hold:
            continue
        if not blocked.intersection(footprint(origin, center)):
            yield endpoint


class ScanCoverage:
    """按本次实际计划航高复核全部地层，不从整格最坏高度的旧覆盖集筛选。"""
    def __init__(self, mesh, cells, blocked, sites, stopped):
        self.samples = defaultdict(list)
        self.answers = {}
        for uid, position in sites.items():
            require(not stopped(), "已停止")
            levels = mesh.levels(*position)
            if not levels:
                continue
            east, north = (floor(value / SIDE) for value in position)
            for column in range(east-10, east+11):
                for row in range(north-10, north+11):
                    node = column, row
                    if node in cells and node not in blocked:
                        gap = dist(world(node), position) + 5.
                        if gap <= 82.:
                            self.samples[node].append((uid, gap, levels))

    def at(self, node, height):
        key = node, height
        if key not in self.answers:
            self.answers[key] = frozenset(uid for uid, gap, levels in self.samples.get(node, ())
                                          if all(hypot(gap, abs(height-level)+ERROR+4.) <= 82.
                                                 for level in levels))
        return self.answers[key]


def _station_entries(terrain, catalog, cells, blocked, stopped):
    """原始站点到首格的地面起升及连续接入。两种短线共用，未证实站点已解锁。"""
    from src.kibo import mesh_station

    for station in catalog.points:
        require(not stopped(), "已停止")
        if (station.region != terrain.region or station.category != "transfer"
                or station.sub == "sceneBorderTransfer" or getattr(station, "prereq", None)):
            continue
        origin = station.x, station.y
        # 原始地形必须使用完整目录核实身份。旧的纯几何调用不依赖文件或站名。
        if getattr(terrain, "verified_folder", None) is not None:
            try:
                mesh_station.station(catalog, terrain.region, station.sid)
            except Hold:
                continue
            if not terrain.allowed(origin, origin):
                continue
        if vertical_issue(terrain, [origin]):
            continue
        for gap, node in entry_cells(terrain, station, cells, blocked):
            require(not stopped(), "已停止")
            if gap <= 1e-5*terrain.scale or not safe_path(terrain, blocked, origin, (node,)):
                continue
            height = entrance(terrain, station, node, cells[node])
            if height is not None:
                yield station.sid, origin, node, height, gap


def scan_starts(terrain, catalog, cells, groups, blocked, stopped):
    choices = defaultdict(list)
    for sid, _, node, height, _ in _station_entries(terrain, catalog, cells, blocked, stopped):
        choices[sid, groups[node]].append((sid, height, node))
    for group in choices.values():
        selected = group[:1] + sorted(group, key=lambda choice: -choice[1])[:2] + group[-1:]
        yield from dict.fromkeys(selected)


@dataclass(frozen=True)
class LineOption:
    station: str
    entry: float
    path: list
    ids: frozenset
    endpoints: object
    height: float
    coverage: dict


def _check_models():
    cases = SCENARIOS + EXTRA
    require(len(cases) == 9 and all(finite(speed, delay) for speed, delay in cases)
            and set(cases) == {(s, d) for s in (.85, 1., 1.15) for d in (0., .05, .10)},
            "九组模拟不完整")


def _observation_ids(trials, region, sites):
    """仅核对当前地区的观察短线。近距候选不抵扣巡游或远端目标。"""
    covered = set()
    for row in trials:
        route = row.alternative
        require(type(route) is Route and route.region == region and row.near is False
                and row.passed == row.attempts == 9 and not row.reason
                and type(row.groups) is tuple and all(type(g) is tuple and g for g in row.groups)
                and row.stops == row.prefix == len(route.stops) == len(row.groups) > 0,
                "观察短线区域、站序或模拟结果不完整")
        ids = tuple(uid for group in row.groups for uid in group)
        require(ids == row.covered and all(type(uid) is str and uid in sites for uid in ids)
                and len(set(ids)) == len(ids) == route.targets and covered.isdisjoint(ids),
                "观察短线群落重复或与目录不符")
        covered.update(ids)
    return covered


def alternatives(terrain, volumes, catalog, stopped):
    """同区预检共用的观察、绕行和近距候选，只做试算，不计实扫。"""
    require(not stopped(), "已停止")
    _check_models()
    region = terrain.region
    points = tuple(catalog.points)
    sites = {point.sid: terrain.mesh.world(point.x, point.y) for point in points
             if point.region == region and point.category == "kiboHabitat"}
    gates = {point.sid: (point.x, point.y) for point in points
             if point.region == region and point.category == "transfer" and point.sub != "sceneBorderTransfer"}
    blocked = caution_cells(terrain, catalog)
    require(not stopped(), "已停止")
    # 斜边也要经过两侧方格。先从图中排除禁行格，避免占用安全绕行的访问名额。
    cells = {node: span for node, span in nodes(terrain, volumes, catalog).items()
             if node not in blocked}
    require(not stopped(), "已停止")
    graph = edges(cells)
    starts = tuple(scan_starts(terrain, catalog, cells, components(graph), blocked, stopped))
    lookup = ScanCoverage(terrain.mesh, cells, blocked, sites, stopped)
    scans, close = [], []
    for delta in (0., 6.):
        for station, entry, node in starts:
            require(not stopped(), "已停止")
            height = entry+delta
            if not cells[node][0] <= height <= cells[node][1]:
                continue
            coverage = {}
            for path in routes(terrain, graph, node, height, blocked):
                require(not stopped(), "已停止")
                last = path[-1]
                ids = coverage[last] = lookup.at(last, height)
                if not ids or not safe_path(terrain, blocked, gates[station], path):
                    continue
                scans.append(LineOption(station, entry, path, ids, (None,), height, coverage))
                for uid in sorted(ids):
                    if dist(world(last), sites[uid]) <= 30.:
                        endpoints = approach_options(terrain, cells, blocked, last, height, sites[uid], stopped)
                        close.append(LineOption(station, entry, path, frozenset((uid,)),
                                                islice(endpoints, 5), height, coverage))
    observations = select_lines(terrain, volumes, catalog, sites, gates, {}, scans, False, stopped,
                                blocked=blocked)
    require(not stopped(), "已停止")
    # 只有原始地形能核对体素来源。旧调用可继续用小目录做独立几何演练。
    if sites and getattr(terrain, "verified_folder", None) is not None:
        from .patrol_mesh.apc_detours import detours

        covered = _observation_ids(observations, region, sites)
        if len(covered) < len(sites):
            more = detours(terrain, volumes, catalog, frozenset(covered), stopped)
            require(not stopped(), "已停止")
            require(covered.isdisjoint(_observation_ids(more, region, sites)), "绕行短线重复覆盖")
            observations.extend(more)
    nearby = select_lines(terrain, volumes, catalog, sites, gates, {}, close, True, stopped, blocked=blocked)
    require(not stopped() and points == tuple(catalog.points), "已停止或群落目录已变化")
    return observations + nearby


def select_lines(terrain, volumes, catalog, sites, gates, coverage, candidates, near, stopped, *, blocked=None):
    region = terrain.region
    remaining = set(sites)
    legs = []
    checked = []
    candidates = [option if isinstance(option, LineOption) else LineOption(*option, option[1], coverage)
                  for option in candidates]
    while candidates:
        require(not stopped(), "已停止")
        ranked = []
        for index, option in enumerate(candidates):
            if index % 64 == 0:
                require(not stopped(), "已停止")
            path = option.path
            matched = remaining.intersection(option.ids)
            if not matched:
                continue
            stops = [] if near else visits(path, option.coverage, remaining)
            if not stops or stops[-1]["node"] != path[-1]:
                stops = [dict(node=path[-1], ids=sorted(matched))]
            ranked.append((-sum(len(stop["ids"]) for stop in stops), len(path), index, stops))
        if not ranked:
            break
        _, _, index, stops = min(ranked)
        option = candidates.pop(index)
        station, path = option.station, option.path
        leg = dict(route=path, entry=dict(station=station, y=option.entry), visits=stops,
                   spans=[(0, len(path)-1, option.height)])
        name = f"{REGIONS[region]} · {'近距' if near else '短线'} {len(legs)+1}"
        target = sites[stops[0]["ids"][0]] if near and blocked is not None else None
        for endpoint in option.endpoints:
            trial = simulate_line(terrain, gates[station], leg, name, stopped, endpoint,
                                  blocked=blocked, target=target, first_failure=True)
            if (trial.passed == trial.attempts == len(SCENARIOS + EXTRA) == 9
                    and trial.prefix == trial.stops == len(stops) and not trial.reason):
                break
        else:
            continue
        ids = tuple(uid for stop in stops for uid in stop["ids"])
        coords = (gates[station], *(pixel(terrain.mesh, world(node)) for node in path))
        if endpoint is not None:
            coords += (endpoint,)
        markers = tuple(pixel(terrain.mesh, world(stop["node"])) for stop in stops)
        line = Route(name, name, region, coords, markers, len(legs)+1, len(ids))
        groups = tuple(tuple(stop["ids"]) for stop in stops)
        checked.append(Trial(name, len(stops), trial.prefix, trial.passed, trial.attempts, "", line, ids, near, groups))
        remaining.difference_update(ids)
        legs.append(leg)
    if legs:
        require(not stopped(), "已停止")
        verify(terrain, volumes, catalog, dict(region=region, legs=legs, missing=sorted(remaining)))
    require(not stopped(), "已停止")
    return checked


class Survey:
    def __init__(self, folder, catalog):
        self.folder = folder
        self.catalog = catalog
        self.lines = {}
        self.assignments = []
        self.documents = {}
        self.inputs = {}
        require(folder.name == VERSION, "地形版本不匹配")
        for label, filename in (("主线", "apc-network.json"), ("补线", "apc-supplement.json")):
            path = folder / filename
            if label == "补线" and not path.exists():
                continue
            raw = read_file(path)
            data = json.loads(raw, object_pairs_hook=_unique_fields)
            require(data["version"] == VERSION and data["executable"] is False and data.get("scanned", 0) == 0,
                    "巡游路网版本或用途不符")
            if label == "补线":
                require(data["source"] == self.inputs[folder / "apc-network.json"], "补线与主线版本不符")
            self.inputs[path] = sha256(raw).hexdigest()
            self.documents[label] = data
        for region in REGIONS:
            self.index_region(region)
        self._files = tuple(self.inputs.items())
        self._directory = tuple(catalog.points)
        self._check_sources()

    def _check_sources(self):
        """主线、补线和目录共同决定群落分配，新增补线同样会让旧分配失效。"""
        files = tuple(getattr(self, "inputs", {}).items())
        reason = "路网已更新，请重新打开全图巡游"
        if hasattr(self, "_files"):
            extra = self.folder / "apc-supplement.json"
            require(files == self._files and (extra in self.inputs) == extra.exists()
                    and not extra.is_symlink() and tuple(self.catalog.points) == self._directory, reason)
        try:
            require(all(sha256(read_file(path)).hexdigest() == digest for path, digest in files), reason)
        except OSError as exc:
            raise Hold("读取巡游路网失败，请检查文件后重新打开") from exc

    def index_region(self, region):
        points = [point for point in self.catalog.points if point.region == region]
        sites = [point for point in points if point.category == "kiboHabitat"]
        remaining = {point.sid: point for point in sites}
        require(remaining and len(remaining) == len(sites), "群落清单缺失或编号重复")
        entrances = [p for p in points if p.category == "transfer" and p.sub != "sceneBorderTransfer"]
        gates = {point.sid: (point.x, point.y) for point in entrances}
        require(len(gates) == len(entrances), "同一地图的传送入口编号重复")
        mesh = SimpleNamespace(map_params=PROJECTIONS[region])
        for label, data in self.documents.items():
            report = data[region]
            require(report["region"] == region, "路网区域不匹配")
            used = set()
            for number, leg in enumerate(report["legs"], 1):
                name = f"{REGIONS[region]} · {label} {number}"
                station = leg["entry"]["station"]
                require(station in gates, "主线或补线的传送入口不属于当前地图")
                origin = gates[station]
                path = tuple(map(tuple, leg["route"]))
                visits = {tuple(visit["node"]): visit["ids"] for visit in leg["visits"]}
                require(visits and len(visits) == len(leg["visits"]) and visits.keys() <= set(path), "扫描站缺失或重复")
                stops = []
                total = 0
                for node in path:
                    if node not in visits:
                        continue
                    stops.append(pixel(mesh, world(node)))
                    ids = visits.pop(node)
                    require(ids, "空扫描站")
                    for uid in ids:
                        require(uid in remaining, "扫描群落重复或已失效")
                        self.assignments.append(Assignment(remaining.pop(uid), name, len(stops)))
                        used.add(uid)
                        total += 1
                coords = (origin, *(pixel(mesh, world(node)) for node in path))
                self.lines[name] = (Route(name, name, region, coords, tuple(stops), number, total), leg)
            missing = report["missing"]
            require(len(set(missing)) == len(missing) and set(missing) == {site.sid for site in sites}-used,
                    "群落总表与路线不一致")
        self.assignments.extend(Assignment(point) for point in remaining.values())

    def remote(self, regions, stopped, notify):
        """只在用户选择远端筛选时复算。假设起点没有从传送站到达的证明。"""
        from .nearby_patrol import prepare
        from .patrol_mesh import apc_remote
        results = []
        regions = tuple(regions)
        require(not stopped(), "已停止")
        require(regions and len(set(regions)) == len(regions) and all(r in REGIONS for r in regions),
                "请选择有效地图")
        self._check_sources()
        for region in regions:
            require(not stopped(), "已停止")
            notify(f"正在复核{REGIONS[region]}的短线，排除重复群落…")
            require(not stopped(), "已停止")
            terrain, volumes = apc_remote.load_local(self.folder, region, self.catalog)
            # 与全图预检用同一个入口，排除原短线和绕行，不排除仅有近距候选的目标。
            local = alternatives(terrain, volumes, self.catalog, stopped)
            require(not stopped(), "已停止")
            excluded = {uid for row in local if not row.near for uid in row.covered}
            valid = {row.point.sid for row in self.assignments if row.point.region == region}
            require(excluded <= valid, "已覆盖群落与目录不符")
            prepared = prepare(terrain, volumes, self.catalog, stopped)
            notify(f"正在试算{REGIONS[region]}远端往返，每条验证 81 组，可能需要几分钟…")
            require(not stopped(), "已停止")
            rows = apc_remote.check(terrain, prepared, self.catalog, excluded, stopped)
            assigned = set(excluded)
            for index, row in enumerate(rows, 1):
                require(not stopped(), "已停止")
                require(row.region == region and row.covered and row.groups == 81 and row.scanned == 0
                        and row.executable is False and row.grounded is False and set(row.covered) <= valid
                        and len(set(row.covered)) == len(row.covered) and assigned.isdisjoint(row.covered),
                        "远端候选区域、用途或覆盖不一致")
                assigned.update(row.covered)
                name = f"{REGIONS[region]} · 往返 {index}"
                route = Route(f"remote/{region}/{index}", name, region, (row.origin, row.scan, row.origin),
                              (row.scan,), targets=len(row.covered))
                results.append(Trial(name, 1, 1, row.groups, row.groups, "", route, row.covered,
                                     groups=(tuple(row.covered),)))
        self._check_sources()
        require(not stopped(), "已停止")
        return tuple(results)

    def check(self, regions, stopped, notify):
        regions = tuple(regions)
        require(not stopped(), "已停止")
        require(regions and len(set(regions)) == len(regions) and all(r in REGIONS for r in regions),
                "请选择有效地图")
        self._check_sources()
        results = []
        for region in regions:
            require(not stopped(), "已停止")
            terrain = load(self.folder, region, self.catalog)
            require(not stopped(), "已停止")
            require(tuple(terrain.mesh.map_params) == PROJECTIONS[region], "地图比例已改变")
            volumes = cached(self.folder, region)
            blocked = caution_cells(terrain, self.catalog)
            for data in self.documents.values():
                require(not stopped(), "已停止")
                verify(terrain, volumes, self.catalog, data[region])
            for name, (route, leg) in self.lines.items():
                if route.region == region:
                    trial = simulate_line(terrain, route.points[0], leg, name, stopped, blocked=blocked)
                    require(not stopped(), "已停止")
                    results.append(trial)
                    notify(trial)
                    require(not stopped(), "已停止")
            for trial in alternatives(terrain, volumes, self.catalog, stopped):
                require(not stopped(), "已停止")
                results.append(trial)
                notify(trial)
        require(not stopped(), "已停止")
        self._check_sources()
        require(not stopped(), "已停止")
        return tuple(results)
