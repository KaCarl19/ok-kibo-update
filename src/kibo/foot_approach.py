"""PC 单段地面试算。观察结束后准备静态资料，查询仅用原定位与调用方的只读约束。"""
from collections import Counter
from dataclasses import dataclass, field, replace
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import json
from math import dist, hypot
from time import monotonic

import numpy as np
import shapely as sh

from apmap.bsm.regions import GAME_BOUNDARY_FILE
from .foot_strip import ring, unique_station, walk_strip
from . import foot_kernel as k, mesh_station
from .air_line import projected
from .lineage import GroupTarget
from .no_go import BUNDLED, outer_buildings
from .patrol import PROJECTIONS
from .patrol_mesh.apc_flight import Hold, Terrain, coordinate, finite, require
from .patrol_mesh.apc_local import FILES, VERSION
from .patrol_mesh.apc_network import caution_cells, pixel
from .patrol_mesh.corridor import capsule_cells
from .susu import SusuPoint


def _identifier(value):
    return type(value) is str and 0 < len(value) <= 200 and value.isprintable() and value.strip() == value


@dataclass(frozen=True, slots=True)
class FootLine:
    site: str
    name: str
    relative_xyz: tuple[tuple[float, float, float], ...]  # X 东、Y 导航面、Z 北
    offset_deg: float
    gain_m: float
    remaining_m: float
    upper_3d_m: float
    slope: float
    relief_m: float
    margin_m: float
    horizontal_near: bool
    roundtrip_m: float = field(default=2*k.STEP, init=False)
    nominal_only: bool = field(default=True, init=False)


@dataclass(frozen=True, slots=True)
class FootReport:
    code: str
    issue: str | None
    line: FootLine | None = None
    attempts: int = 0
    refusals: tuple[tuple[str, int], ...] = ()
    region: str | None = None
    station_sid: str | None = None
    target_sid: str | None = None
    executable: bool = field(default=False, init=False)
    grounded: None = field(default=None, init=False)
    height: None = field(default=None, init=False)
    scanned: int = field(default=0, init=False)
    return_verified: bool = field(default=False, init=False)

    def summary(self):
        if self.line is None:
            parts = (self.issue or "地形信息不完整").split("/")
            reason = parts.pop()
            stage = "、".join({"原起点": "起点", "群落": "目标附近"}.get(p, p) for p in parts)
            detail = {
                "挑战或对决": "靠近挑战或奇波对决，保留避让距离",
                "避让格": "与挑战或对决避让区重叠",
                "缺面": "地形数据不连续",
                "叠层": "存在重叠地面，无法确认所在层",
                "断阶": "地面有断层",
                "未证实穿圈": "制动时可能越过近距范围",
                "目标处于近圈或超出范围": "距离不适合继续按固定步长接近",
            }.get(reason, reason)
            return "步行暂停 · " + (stage + " · " if stage else "") + detail
        return (f"{self.line.name} · 静态步行候选，名义往返 {self.line.roundtrip_m:.2f} 米，"
                f"净空余量 {self.line.margin_m*1000:.1f} 毫米。未确认触地、返回或实扫")


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class _Prepared:
    terrain: Terrain
    volumes: tuple
    catalog: object
    points: tuple[SusuPoint, ...]
    habitats: tuple[SusuPoint, ...]
    links: np.ndarray
    starts: np.ndarray
    blocked: frozenset
    limits: tuple
    binding: tuple


def _check(terrain, volumes, region):
    m = terrain.mesh
    require(type(region) is str and region in FILES and region == terrain.region == m.region
            and m.version == VERSION == "2868078" and tuple(m.map_params) == PROJECTIONS[region]
            and terrain.scale == PROJECTIONS[region][2]/8192 and callable(terrain.allowed), "地图版本或比例不符")
    require(all(type(v.scale) is int for v in volumes) and
            sorted(v.scale for v in volumes) == ([1] if region == "xysg" else [1, 2]), "体素精度不全")
    arrays = (m.vertices, m.triangles, m.first, m.tags, m.origin, m.rot, m.grid)
    return (region, id(m), id(terrain.allowed), terrain.verified_folder, tuple(map(id, arrays)),
            *((v.scale, v.base, v.side, v.ny, tuple(v.bounds), id(v.chunks), len(v.chunks)) for v in volumes))


def _verified_links(t, volumes, poll):
    # Surface 未保留邻接表，Volume 未保留所属区域。逐包核对同一批原始数据。
    region, folder, mesh = t.region, t.verified_folder, t.mesh
    require(folder.name == VERSION, "三维地形目录版本不符")

    def archive(name):
        poll()
        raw = (folder/name).read_bytes()
        poll()
        require(sha256(raw).hexdigest() == FILES[region][name], "三维数据摘要不符")
        poll()
        return np.load(BytesIO(raw), allow_pickle=False)

    with archive(region+".npz") as data:
        for attr, key in (("vertices", "vertices"), ("triangles", "triangles"), ("tags", "tags"),
                          ("first", "tile_starts"), ("rot", "rotation"), ("origin", "origin"), ("grid", "grid")):
            poll()
            a, b = getattr(mesh, attr), data[key]
            require(a.dtype == b.dtype and np.array_equal(a, b), "三角面与原始网格不符")
        links, starts = data["links"], data["link_starts"]
    # 分块筛选只在每个原面都没有越过所属格时可靠。分批核验，限制峰值内存。
    w, _, dx, dz = mesh.grid
    for i in range(0, len(mesh.triangles), 16384):
        poll()
        faces = mesh.triangles[i:i+16384]
        ids = np.searchsorted(mesh.first, np.arange(i, i+len(faces)), side="right")-1
        base = np.column_stack((ids % int(w)*dx, ids // int(w)*dz))
        local = ((mesh.vertices[faces]-mesh.origin) @ mesh.rot)[:, :, [0, 2]]-base[:, None, :]
        require((local >= -k.EPS).all() and (local <= [dx+k.EPS, dz+k.EPS]).all(), "三角面分块越界")
    for v in volumes:
        with archive(f"{region}-space-{v.scale}m.npz") as data:
            keys, offsets, bits = data["chunks"], data["offsets"], data["bits"]
            poll()
            masks = data["full"], data["mixed"], data["prefix"]
            require(len(v.chunks) == len(keys) and v.side == 64//v.scale and v.base == data["base"]
                    and v.ny == data["ny"] and np.array_equal(v.bounds, data["bounds"]), "体素参数不符")
            for i, key in enumerate(keys):
                if i % 32 == 0:
                    poll()
                original = tuple(a[i] for a in masks)+(bits[offsets[i]:offsets[i+1]],)
                chunk = v.chunks.get(tuple(key))
                require(chunk is not None and len(chunk) == 4 and
                        all(a.dtype == b.dtype and np.array_equal(a, b) for a, b in zip(chunk, original)),
                        "体素与原始网格不符")
    return links, starts


def _limits(t, points, blocked):
    region = t.region

    def polygon(vertices):
        poly = sh.Polygon([t.mesh.world(*p) for p in vertices])
        require(poly.is_valid and poly.area > 0, "静态边界无效")
        return poly

    def locations(*categories):
        items = [t.mesh.world(p.x, p.y) for p in points if p.region == region and p.category in categories]
        require(items, "缺少静态避让点")
        return sh.MultiPoint(items)

    border = json.loads(GAME_BOUNDARY_FILE.read_text("utf-8"))["regions"][region]
    zones = json.loads(BUNDLED.read_text("utf-8"))[region]+outer_buildings(region)
    areas = tuple((polygon(z["polygon"]), z["margin_m"]) for z in zones)
    require(areas and all(finite(d) and d >= 0 for _, d in areas) and blocked, "缺少避让范围")
    cells = sh.STRtree([sh.box(8*i-2, 8*j-2, 8*i+10, 8*j+10) for i, j in blocked])
    return polygon(border), areas, locations("boss", "地区首领"), locations("exploreChallenge", "kiboDuel"), cells


def prepare(terrain: Terrain, volumes, catalog, *, stopped) -> _Prepared:
    """采样关闭后绑定同区 apc_local 地形、原体素与公开目录，失败抛 Hold。

    调用方须保持数据只读。如需限制总时长，stopped 可同时检查取消和同一绝对截止时刻。
    """
    def poll():
        try:
            stop = stopped()
        except Exception:
            raise Hold("地面准备中断") from None
        require(stop is False, "地面准备已停止")
    try:
        poll()
        volumes = tuple(volumes)
        binding = _check(terrain, volumes, terrain.region)
        points = tuple(catalog.points)
        groups = tuple(p for p in points if p.region == terrain.region and p.category == "kiboHabitat")
        require(groups and all(_identifier(p.sid) and coordinate((p.x, p.y)) for p in groups)
                and len({p.sid for p in groups}) == len(groups),
                "群落目录无效或编号重复")
        links, starts = _verified_links(terrain, volumes, poll)
        poll()
        blocked = frozenset(caution_cells(terrain, catalog))
        poll()
        limits = _limits(terrain, points, blocked)
        poll()
        require(binding == _check(terrain, volumes, terrain.region) and points == tuple(catalog.points),
                "准备期间地图或目录已变化")
        return _Prepared(terrain, volumes, catalog, points, groups, links, starts, blocked, limits, binding)
    except Hold:
        raise
    except (AttributeError, OSError, KeyError, ValueError, IndexError, TypeError, ArithmeticError,
            sh.errors.GEOSException):
        raise Hold("地面试算所需的网格或静态限制不完整") from None


def _avoid(prepared, area):
    border, zones, bosses, events, cells = prepared.limits
    require(border.contains(area) and area.distance(border.boundary) > 33., "地图边界余量不足")
    require(all(area.distance(zone) > d+3. for zone, d in zones), "禁区")
    require(area.distance(bosses) > 88., "靠近地区首领")
    require(area.distance(events) > 48., "挑战或对决")
    require(not len(cells.query(area, predicate="intersects")), "避让格")


class _Stop(Exception):
    """终止整次询问，不能被某个方向的 Hold 捕获。"""


class _Trial:
    def __init__(self, prepared, poll, *, delayed=False):
        require(type(delayed) is bool, "制动档位无效")
        self.delayed = delayed
        self.radius = k.WIDE if delayed else k.RADIUS
        self.data, self.poll = prepared, poll
        terrain = prepared.terrain
        self.mesh = terrain.mesh

        @lru_cache(2048)
        def allowed(a, b):
            try:
                result = terrain.allowed(a, b)
            except Exception:
                raise _Stop("restriction", "原地形限制无法复核") from None
            poll()
            require(result is True, "原地形限制拒绝")
            return True

        self.t = Terrain(self.mesh, None, allowed)
        # 缓存只属于本次查询，不能写回调用方或跨位置复用。
        self.t.ground = lru_cache(2048)(lambda p: Terrain.ground(terrain, p))

    def strip(self, a, b):
        self.poll()
        walk_strip(self.t, self.data.volumes, self.data.blocked, a, b, cancel=self.poll)

    def stop(self, p):
        self.strip(p, p)
        heights = [self.t.ground(p)]
        for q in ring(p, self.t.scale, k.ERROR):
            self.strip(q, q)
            self.strip(p, q)
            self.strip(q, p)
            heights.append(self.t.ground(q))
        require(max(heights)-min(heights) <= .5, "停点环高差")
        return heights[0]

    def patch(self, area):
        _avoid(self.data, area)
        return k.surface(self.mesh, self.data.links, self.data.starts, area, self.poll)

    def inspect(self, a, b, radius=None):
        if radius is None:
            radius = self.radius
        area, outer = k.capsule(a, b, radius)
        patch = self.patch(area)
        try:
            return patch, k.clearance(self.mesh, self.data.volumes, a, b, outer, patch, self.poll)
        except k.ClearanceHold:
            if a == b:
                raise
        # 划分的是行程，不是宽度。原地面和全局高差保留，局部高度只供核对净空。
        pieces, columns, margins = [], set(), []

        def cover(start, end, depth):
            mid = tuple((p+q)*.5 for p, q in zip(start, end, strict=True))
            require(start != mid != end, "步行带分段退化")
            for u, v in ((start, mid), (mid, end)):
                self.poll()
                part, extended = k.capsule(u, v, radius+k.EPS)
                require(extended > outer, "步行带半径未外扩")
                local = self.patch(part)
                try:
                    value = k.clearance(self.mesh, self.data.volumes, u, v, extended, local, self.poll)
                except k.ClearanceHold:
                    if depth >= 3:
                        raise
                    cover(u, v, depth+1)
                else:
                    require(finite(value) and value >= k.EPS, "分段净空余量不足")
                    pieces.append(part)
                    margins.append(value)
                    columns.update(self._columns(u, v, extended))

        cover(a, b, 1)
        self.poll()
        require(2 <= len(pieces) <= 8 and sh.covers(sh.union_all(pieces), area), "分段地面覆盖不完整")
        require(self._columns(a, b, outer) <= columns, "分段体素覆盖不完整")
        self.poll()
        return patch, min(margins)

    def _columns(self, a, b, radius):
        result = set()
        for volume in self.data.volumes:
            self.poll()
            pitch = volume.scale
            cells = {(pitch, x, z) for x, z in capsule_cells(a, b, radius, pitch)}
            require(cells, "步行带缺少体素列")
            result.update(cells)
        return result

    def goal(self, origin, target):
        self.poll()
        options = []
        for i, p in enumerate(self.data.habitats):
            if i % 32 == 0:
                self.poll()
            if target is None or target == p.sid:
                options.append((dist(origin, (p.x, p.y))*self.t.scale, p))
        require(options, "指定群落不在本区")
        d, p = min(options, key=lambda row: row[0])
        require(sum(v-d <= 1.e-7 for v, _ in options) == 1, "同距目标不唯一")
        require(2. < d <= 100., "超出近距试算范围")
        xy = p.x, p.y
        require(all(q.sid == p.sid or dist(xy, (q.x, q.y))*self.t.scale > .01
                    for q in self.data.habitats), "同址群落不唯一")
        try:
            GroupTarget.select(p, False)
        except ValueError:
            raise Hold("群落物种或名称不符") from None
        pos = projected(self.mesh, xy)
        _avoid(self.data, sh.Point(pos))
        self.t.allowed(xy, xy)
        hits = self.mesh.hits(*pos)
        require(len(hits) == 1 and hits[0][1] == 0 and finite(hits[0][0]), "目标不是单层普通干地")
        return p, pos, hits[0][0]

    def line(self, origin, start, y, initial, goal, offset):
        p, target, level = goal
        plan = k.branch(start, target, offset, delayed=self.delayed)
        end = plan.end
        dest = pixel(self.mesh, end)
        patches = [initial]

        def check(stage, a, b, u, v, radius=self.radius):
            try:
                result = self.inspect(a, b, radius)
                if radius == self.radius:
                    patches.append(result)
                if a == b:
                    return self.stop(u)
                self.strip(u, v)
            except Hold as exc:
                raise Hold(f"{stage}/{exc}") from None

        check("去程制动", start, plan.forward, origin, pixel(self.mesh, plan.forward))
        check("返程制动", end, plan.reverse, dest, pixel(self.mesh, plan.reverse))
        end_y = check("停点", end, end, dest, dest)
        check("去程", start, end, origin, dest)
        check("返程", end, start, dest, origin)
        if plan.near:
            xy = p.x, p.y
            check("近圈连接", start, target, origin, xy, k.ERROR)
            check("近圈连接", target, start, xy, origin, k.ERROR)
        full = sh.union_all([patch.area for patch, _ in patches])
        require(full.is_valid and full.geom_type == "Polygon" and not full.interiors, "整带不连续或有洞")
        # 每个子带已在每种精度上按全高程极值取交，故子带并集的每点均在已核验列内。
        total = self.patch(full)
        require(all(total.low-.000006 <= h <= total.high+.000006 for h in (y, end_y)), "停点高度不符")
        upper = hypot(max(dist(end, target), plan.worst+k.DRIFT)+k.ERROR+5.,
                      max(abs(total.low-level), abs(total.high-level))+10.)
        zero = (0., 0., 0.)
        delta = (end[0]-start[0], end_y-y, end[1]-start[1])
        return FootLine(p.sid, p.name, (zero, delta, zero), offset, plan.gain, dist(end, target), upper,
                        total.grade, total.high-total.low, min(margin for _, margin in patches), plan.near)


def _common(base, other):
    """同方向、同折返点原路返回。展示两种时序假设中较差的一侧。"""
    for value in (base, other):
        require(type(value) is FootLine and value.nominal_only and not value.horizontal_near
                and finite(value.upper_3d_m, value.gain_m, value.margin_m, value.relief_m, value.slope)
                and value.gain_m > 0 and value.margin_m >= k.EPS and 0 < value.upper_3d_m <= 82.
                and 0 <= value.relief_m <= 1. and 0 <= value.slope <= .20, "观察距离或步行余量不足")
    require(base.site == other.site and base.name == other.name and base.relative_xyz == other.relative_xyz
            and base.offset_deg == other.offset_deg and base.remaining_m == other.remaining_m, "两档名义路线不一致")
    return replace(base, gain_m=min(base.gain_m, other.gain_m), margin_m=min(base.margin_m, other.margin_m),
                   upper_3d_m=max(base.upper_3d_m, other.upper_3d_m), slope=max(base.slope, other.slope),
                   relief_m=max(base.relief_m, other.relief_m))


def diagnose(prepared: _Prepared, region: str, origin: tuple[float, float], *,
             station: SusuPoint | None = None, target: str | None = None,
             stopped, deadline: float, clock=monotonic, paired=False) -> FootReport:
    """原定位为未取整 8192 像素。仅独立原地询问可省略原站点。deadline 是绝对单调秒。

    调用方先核实 PC 同区原定位。target 省略时先选原始最近群落，拒绝后不换目标。
    """
    last = 0.

    def tick():
        nonlocal last
        try:
            now = clock()
        except Exception:
            raise _Stop("clock", "时钟不可用") from None
        if not finite(now, deadline) or now < last or deadline <= 0:
            raise _Stop("clock", "时钟无效或倒退")
        if now >= deadline:
            raise _Stop("timeout", "步行试算超时")
        last = now

    def poll():
        tick()
        try:
            stop = stopped()
        except Exception:
            raise _Stop("cancelled", "原观察已中断") from None
        if stop is not False:
            raise _Stop("cancelled", "步行试算已取消")
        tick()
        return False

    def unchanged():
        t = prepared.terrain
        require(_check(t, prepared.volumes, region) == prepared.binding
                and tuple(prepared.catalog.points) == prepared.points, "地形或目录已变化")

    stage = "输入"
    try:
        poll()
        require(type(prepared) is _Prepared and type(origin) is tuple and coordinate(origin),
                "无效原定位或预备地形")
        require(target is None or _identifier(target), "群落编号无效")
        unchanged()
        if station is not None:
            stage = "原站点"
            require(type(station) is SusuPoint and _identifier(station.sid), "原站点对象无效")
            gate = unique_station(prepared.catalog, region, station.sid)
            require(mesh_station.station(prepared.catalog, region, station.sid) == gate == station, "原站点不符")
            if region == "xysg" and gate.sid == "transfer.1000015":
                require(gate.name == "唤雷遗迹·简易节点" and gate.sub == "subTransfer", "新芽二区站点不符")
            require(dist(origin, (gate.x, gate.y))*prepared.terrain.scale <= 15., "超出原站点15米")
        stage = "原起点"
        require(type(paired) is bool, "步行复核档位无效")
        trial = _Trial(prepared, poll)
        start = projected(trial.mesh, origin)
        cx, cz, _ = PROJECTIONS[region]
        expected = cx+(origin[0]-4096)*trial.t.scale, cz+(4096-origin[1])*trial.t.scale
        require(dist(start, expected) < 1.e-8, "原定位投影不一致")
        initial = trial.inspect(start, start)
        y = trial.stop(origin)
        stage = "群落"
        goal = trial.goal(origin, target)
        if paired:
            stage = "延迟档起点"
            late = _Trial(prepared, poll, delayed=True)
            wide = late.inspect(start, start)
            require(late.stop(origin) == y and late.goal(origin, target) == goal, "延迟档起点或群落不同")
        stage = "步行带"
        failures = Counter()
        line = None
        for attempts, offset in enumerate(k.OFFSETS, 1):
            poll()
            try:
                base = trial.line(origin, start, y, initial, goal, offset)
                if paired:
                    poll()
                    other = late.line(origin, start, y, wide, goal, offset)
                    base = _common(base, other)
                line = base
                break
            except Hold as exc:
                failures[str(exc)] += 1
        poll()
        unchanged()
        tick()
        issue = None if line else failures.most_common(1)[0][0]
        return FootReport("candidate" if line else "blocked", issue, line, attempts, tuple(failures.items()),
                          region=region, station_sid=station.sid if station else None, target_sid=goal[0].sid)
    except _Stop as exc:
        return FootReport(*exc.args)
    except Hold as exc:
        try:
            poll()
        except _Stop as stop:
            return FootReport(*stop.args)
        return FootReport("rejected", f"{stage}/{exc}")
    except (AttributeError, ArithmeticError, KeyError, IndexError, OSError, TypeError, ValueError,
            RuntimeError, sh.errors.GEOSException):
        return FootReport("incomplete", f"{stage}/三维核验不完整")
