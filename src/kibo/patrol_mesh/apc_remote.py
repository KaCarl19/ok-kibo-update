"""从群落反查可往返的假设干地。只做离线试算，不证明传送、触地或实扫。"""
from copy import copy
from dataclasses import dataclass, field
from functools import lru_cache
from heapq import heapify, heappop, heappush
from math import ceil, cos, dist, hypot, sin, tau
from types import SimpleNamespace

import numpy as np

from src.kibo.air_line import AirFix, AirTracker, footprint, projected
from src.kibo.mesh_sketch import Sketch
from src.kibo.patrol import PROJECTIONS
from .apc_batch import SCENARIOS, follow, model
from .apc_entry import vertical_issue
from .apc_flight import Fix, Flight, Hold, Rate, coordinate, finite, require
from .apc_local import VERSION
from .apc_network import caution_cells, edges, entry_windows, intersect, pixel, world
from .apc_pilots import EXTRA
from .corridor import capsule_cells, column, overlap
from .guard import intervals, subtract


@dataclass(frozen=True, slots=True)
class RemoteCandidate:
    """起点和扫描点为本区地图像素，height 为世界高度（米）。groups 只计模拟。"""
    region: str
    origin: tuple[float, float]
    scan: tuple[float, float]
    height: float
    covered: tuple[str, ...]
    groups: int
    executable: bool = field(default=False, init=False)
    grounded: bool = field(default=False, init=False)
    scanned: int = field(default=0, init=False)


def _cached_bands(mesh, volumes):
    """与 corridor.guarded(..., 3.) 同一算法，按体素包与整数列缓存解码结果。"""
    read = lru_cache(32768)(column)

    def opening(volume, a, b):
        mask = np.ones(volume.ny, dtype=bool)
        seen = False
        for i, j in capsule_cells(a, b, 3., volume.scale):
            seen = True
            flags = read(volume, i, j)
            if flags is None:
                return None
            mask &= flags
        require(seen, "体素走廊为空")
        changes = np.flatnonzero(np.diff(np.r_[False, mask, False].astype(np.int8)))
        return [(volume.base + int(i)*volume.scale, volume.base + int(j)*volume.scale)
                for i, j in changes.reshape(-1, 2)]

    @lru_cache(4096)
    def bands(a, b):
        raw = overlap([opening(v, a, b) for v in volumes])
        return subtract(raw, intervals(mesh, a, b, 3.)) if raw else raw

    return bands


def load_local(folder, region, catalog):
    """从同版原始包创建专用离线地形和体素。普通 check 仍尊重传入地形的所有限制。"""
    from hashlib import sha256
    from pathlib import Path
    from .apc_local import FILES, cached, load

    folder = Path(folder)
    terrain = copy(load(folder, region, catalog))
    volumes = cached(folder, region)
    for name, digest in FILES[region].items():
        require(sha256((folder / name).read_bytes()).hexdigest() == digest, "远端试算地形版本已变化")
    terrain.bands = _cached_bands(terrain.mesh, volumes)
    return terrain, volumes


def _ring(point, scale):
    x, y = point
    return (point,) + tuple((x + 1.5*cos(i*tau/8)/scale, y + 1.5*sin(i*tau/8)/scale)
                            for i in range(8))


def _altitude(profile, height):
    # 保留 6 米估高预算及额外 0.5 米，要求同一净空带容纳完整高度。
    error = Flight.max_error + .5
    for floor, roof in profile.vertical:
        for bottom, top in profile.bands:
            low = max(profile.peak + Flight.clearance + error, max(floor, bottom) + error + 2.)
            high = min(profile.valley + Flight.limit - error, min(roof, top) - error - 2.)
            if high - low >= 3. and low <= height <= high:
                return True
    return False


def _vertical(metres, lag):
    """独立 B 档起降预算，单次按键时长、起步延迟及每次回执分别计入。"""
    rate = Rate(5.5, lag, .1, .02)
    count = max(1, ceil((metres/rate.speed) / (Flight.max_tap - lag)))
    duration = lag + metres/rate.speed/count
    if duration > Flight.max_tap:
        count += 1
        duration = lag + metres/rate.speed/count
    require(lag < duration <= Flight.max_tap, "模拟起降时长越界")
    change, spread = rate.travel(duration)
    require(abs(count*change - metres) < 1.e-6, "模拟起降高度不守恒")
    return count*(duration + .15), count*spread


def _replay(terrain, cells, path, height):
    """只用于等高直线原路往返，含两次半圈转向、制动、停扫和落稳。"""
    rise = height - terrain.ground(path[0])
    up, spread = _vertical(rise, .18)
    down, landing_error = _vertical(rise, .42)
    elapsed = .5 + up
    length = 0.
    for index, (a, b) in enumerate(zip(path, path[1:])):
        if index in (0, len(path)//2):
            elapsed += 180./90. + .25
            if index:
                elapsed += 2.
        sketch = Sketch(terrain.region, 1, (a, b))
        store = SimpleNamespace(snapshot=lambda region: sketch)
        tracker = AirTracker(sketch, terrain, cells, store, planned_y=height)
        metres = dist(a, b)*terrain.scale
        require(2. < metres <= 8., "往返航段制动距离或分段错误")
        ticks = max(1, int(metres/1.5))
        for i in range(ticks+1):
            if i:
                length += metres/ticks
                elapsed += metres/ticks/6.
            xy = b if i == ticks else tuple(u + (v-u)*i/ticks for u, v in zip(a, b))
            fix = Fix(terrain.region, xy, 1.+elapsed, terrain.scale, epoch=1)
            state = AirFix(fix, "模拟", height, 1.+spread+elapsed*Flight.drift, length, 1.)
            require((tracker.update(state, fix.time) is None) == (i == ticks), "等高回放提前停止")
        elapsed += ceil(metres/6./.85)*.15
    elapsed += down + 1.5
    require(elapsed < 60. and length < 250. and
            1.+spread+landing_error+elapsed*Flight.drift <= Flight.max_error, "往返起降预算超限")


class _Cancelled(Hold):
    pass


class _Search:
    def __init__(self, terrain, cells, sites, coverage, stopped):
        # 只缓存本轮同一份静态网格的精确坐标，不改传入的对象或进程级函数。
        self.t = copy(terrain)
        self.t.ground = lru_cache(65536)(self.t.ground)
        self.t.profile = lru_cache(16384)(self.t.profile)
        self.cells = cells
        self.stopped = stopped
        self.sites = sites
        self.coverage = coverage
        self.levels = {uid: levels for samples in coverage.samples.values() for uid, _, levels in samples}
        self.flat = lru_cache(16384)(self.flat)
        self.pad = lru_cache(16384)(self.pad)
        self.dry = lru_cache(8192)(self.dry)
        self.movement = lru_cache(4096)(self.movement)

    def poll(self):
        if self.stopped():
            raise _Cancelled("已停止远端试算")

    def clear(self):
        for cached in (self.flat, self.pad, self.dry, self.movement, self.t.ground, self.t.profile):
            cached.cache_clear()

    def point(self, node):
        return pixel(self.t.mesh, world(node))

    def cover(self, a, b):
        return tuple(footprint(projected(self.t.mesh, a), projected(self.t.mesh, b)))

    def flat(self, center):
        # 先查单层地面，选中高度后再逐点查起降柱。
        ring = _ring(center, self.t.scale)
        try:
            levels = [self.t.ground(p) for p in ring]
        except Hold:
            return False
        if max(levels)-min(levels) > .5:
            return False
        return all(cover and all(k in self.cells for k in cover)
                   for cover in (self.cover(p, p) for p in ring))

    def pad(self, node):
        x, z = node
        if any(k not in self.cells for k in ((x-1,z), (x+1,z), (x,z-1), (x,z+1))):
            return False
        return all(self.flat(p) for p in _ring(self.point(node), self.t.scale))

    def dry(self, center, height):
        self.poll()
        if not self.flat(center):
            return False
        ring = _ring(center, self.t.scale)
        if vertical_issue(self.t, ring):
            return False
        for point in ring:
            ground = self.t.ground(point)
            if not Flight.clearance + Flight.max_error <= height-ground <= Flight.limit - Flight.max_error:
                return False
            if not any(lo <= ground+2. and hi > height+Flight.max_error+2.
                       for lo, hi in self.t.profile(point, point).vertical):
                return False
        return True

    def common_window(self, starts, node):
        windows = []
        for point in starts:
            self.poll()
            cover = self.cover(point, self.point(node))
            if not cover or any(k not in self.cells for k in cover):
                return None
            span = intersect([self.cells[k] for k in cover])
            if not span:
                return None
            origin = SimpleNamespace(x=point[0], y=point[1])
            choices = entry_windows(self.t, origin, node, span)
            if len(choices) != 1:
                return None
            windows.extend(choices)
        return intersect(windows)

    def movement(self, a, b, height):
        cover = self.cover(a, b)
        require(cover and all(k in self.cells and self.cells[k][0] <= height <= self.cells[k][1]
                              for k in cover), "往返位移进入避让区或离开通道")
        profile = self.t.profile(a, b)
        pad = Flight.max_error + 2.
        require(_altitude(profile, height) and
                any(lo < height-pad and height+pad < hi for lo, hi in profile.bands), "往返剖面净空不足")

    def roundtrip(self, start, scan, height, ids):
        self.poll()
        path = (start, scan, start)
        if dist(start, scan)*self.t.scale > 7.99:
            mid = tuple((a+b)/2 for a, b in zip(start, scan))
            path = (start, mid, scan, mid, start)
        for a, b in zip(path, path[1:]):
            self.movement(a, b, height)
        _replay(self.t, self.cells, path, height)

        def motion(a, b):
            self.movement(a, b, height)

        count = 0
        for speed, delay in SCENARIOS + EXTRA:
            self.poll()
            cal = model(speed)
            flight = Flight(self.t, cal, simulation=True)
            # 仅初始化本组假设起点。折返时不得重新落地、重置高度或误差。
            flight.land(Fix(self.t.region, start, 0., self.t.scale), cal.mount, grounded=True)
            for goal in path[1:]:
                before = flight.distance
                follow(flight, goal, height, delay, check_motion=motion)
                require(flight.distance > before, "未发生有效位移")
                if goal == scan:
                    actual = projected(self.t.mesh, flight.last.xy)
                    require(all(hypot(dist(actual, self.sites[uid])+5., abs(flight.y-h)+flight.error+4.) <= 82.
                                for uid in ids for h in self.levels[uid]), "实际模拟扫描位超距")
            end = flight.last.xy
            require(self.dry(end, height) and self.dry(end, flight.y)
                    and abs(self.t.ground(end)-self.t.ground(start)) <= .5,
                    "模拟返程落点不满足干地要求")
            count += 1
        return count

    def try_pad(self, node, candidate, remaining):
        origin, scan = self.point(candidate), self.point(node)
        starts = _ring(origin, self.t.scale)
        window = self.common_window(starts, node)
        if not window:
            return None
        for height in dict.fromkeys((window[0], sum(window)/2)):
            ids = tuple(sorted(self.coverage.at(node, height) & remaining))
            if not ids or not all(self.dry(start, height) for start in starts):
                continue
            try:
                groups = sum(self.roundtrip(start, scan, height, ids) for start in starts)
            except _Cancelled:
                raise
            except Hold:
                self.poll()
                continue
            if groups == 81:
                return RemoteCandidate(self.t.region, origin, scan, height, ids, groups)
        return None

    def select(self, limit):
        graph = edges(self.cells)
        heap = []
        for node, samples in self.coverage.samples.items():
            self.poll()
            low, high = self.cells[node]
            possible = {uid for uid, gap, levels in samples
                        if all(hypot(gap, max(low-h, h-high, 0.)+Flight.max_error+4.) <= 82.
                               for h in levels)}
            if possible:
                heap.append((-len(possible), node, possible))
        heapify(heap)
        used, results = set(), []
        while heap and (limit is None or len(results) < limit):
            self.poll()
            rank, node, ids = heappop(heap)
            ids -= used
            if not ids:
                continue
            if -rank != len(ids):
                heappush(heap, (-len(ids), node, ids))
                continue
            try:
                self.t.ground(self.point(node))
            except Hold:
                continue
            neighbors = sorted(graph[node], key=lambda e: (dist(world(node), world(e[0])), e[1], e[0]))
            for q, _, _ in neighbors:
                self.poll()
                if not self.pad(q):
                    continue
                result = self.try_pad(node, q, ids)
                if result:
                    used.update(result.covered)
                    results.append(result)
                    break
        self.poll()
        return tuple(results)


def check(terrain, prepared, catalog, exclude, stopped, *, limit=None):
    """仅返回本区通过 9 起点 × 9 模型的独立条件候选。取消抛 Hold，不返回部分结果。

    prepared 为同区 nearby_patrol.prepare 的 (cells, blocked)。exclude 为本区已覆盖
    的群落编号集合，limit 只限制成功路线条数。不会推断到达起点的路径或写入记录。
    """
    from src.kibo.habitat_patrol import ScanCoverage

    require(not stopped(), "已停止远端试算")
    require(limit is None or type(limit) is int and limit > 0, "远端路线条数无效")
    region = terrain.region
    require(getattr(terrain.mesh, "version", VERSION) == VERSION
            and tuple(map(float, terrain.mesh.map_params)) == PROJECTIONS.get(region)
            and terrain.mesh.region == region and terrain.scale == PROJECTIONS[region][2]/8192,
            "地图或比例不匹配")
    require(not isinstance(exclude, (str, bytes)), "请提供群落编号集合")
    skipped = set(exclude)
    require(all(isinstance(uid, str) and uid for uid in skipped), "排除的群落编号无效")
    raw, blocked = prepared
    blocked = set(blocked) | caution_cells(terrain, catalog)
    cells = {k: span for k, span in raw.items() if k not in blocked}
    require(all(isinstance(span, (list, tuple)) and len(span) == 2
                and finite(*span) and span[0] <= span[1] for span in cells.values()),
            "远端方格高度异常")
    sites = {}
    for point in catalog.points:
        if point.region == region and point.category == "kiboHabitat":
            require(isinstance(point.sid, str) and point.sid and point.sid not in sites
                    and coordinate((point.x, point.y)), "群落位置或编号无效、重复")
            sites[point.sid] = projected(terrain.mesh, (point.x, point.y))
    targets = {uid: p for uid, p in sites.items() if uid not in skipped}
    require(not stopped(), "已停止远端试算")
    if not cells or not targets:
        return ()
    require(len(set(SCENARIOS + EXTRA)) == len(SCENARIOS + EXTRA) == 9, "九组模拟模型不完整")
    coverage = ScanCoverage(terrain.mesh, cells, blocked, targets, stopped)
    search = _Search(terrain, cells, targets, coverage, stopped)
    try:
        return search.select(limit)
    finally:
        search.clear()
