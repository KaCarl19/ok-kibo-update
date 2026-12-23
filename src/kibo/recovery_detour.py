"""只读脱困选向。地图像素向右、下为正，世界 XZ 米向东、北为正。

只检查静态空间，不估计角色高度，不产生输入或改变旧执行器的控高。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from math import ceil, cos, dist, isfinite, pi, radians, sin

import numpy as np
import shapely as sh

from . import foot_kernel
from .patrol_mesh import corridor
from .patrol_mesh.apc_flight import Flight, Hold, Terrain, coordinate, finite, require
from .patrol_mesh.extract import MAPS, VERSION
from .patrol_mesh.terrain import Surface
from .patrol_mesh.vol import Volume

Point = tuple[float, float]
DirectionProbe = Callable[[Point], "RecoverySample"]
Stop = Callable[[], bool]
OwnerSideSelector = Callable[
    [str, Point, float, tuple[float, ...], float], float | None
]

DEFAULT_STEP_M = 1.0
DEFAULT_MAX_DISTANCE_M = 8.0
DEFAULT_HEADROOM_M = 2.5
MAX_DIRECTIONS = 64
MAX_SAMPLES_PER_DIRECTION = 64
# 与 apc_local 的走廊半宽、apc_entry.vertical_issue 的近地锚及升空余量一致。
_RADIUS = 3.0
_ANCHOR = 2.0
_RISE_SPACE = Flight.clearance + 2 * (Flight.max_error + _ANCHOR)


class RecoveryRejected(ValueError):
    """未得到完整静态候选，调用方应停止这次选路。"""


@dataclass(frozen=True, slots=True)
class RecoverySample:
    """纯逻辑探针的单点结果，不代表连续扫掠。"""

    ground_open: bool
    headroom_m: float
    takeoff_open: bool

    @property
    def safe(self) -> bool:
        return _safe(self, DEFAULT_HEADROOM_M)


@dataclass(frozen=True, slots=True)
class RecoveryMarker:
    """choose_detour 返回地图像素目标，净空是网格下界，不是实际飞行高度。"""

    mode: str
    point: Point | None = None
    direction_deg: float | None = None
    distance_m: float | None = None
    headroom_m: float | None = None
    reason: str = ""


def _normalise_directions(directions_deg: Iterable[float]) -> tuple[float, ...]:
    result: list[float] = []
    for index, direction in enumerate(directions_deg):
        if index >= MAX_DIRECTIONS or not finite(direction):
            raise RecoveryRejected("脱困方向数量或角度无效")
        normal = float(direction) % 360.0
        if normal not in result:
            result.append(normal)
    if not result:
        raise RecoveryRejected("没有可用脱困方向")
    return tuple(result)


def _offset(direction: float, length: float) -> Point:
    """以正北为零，顺时针。正交方向不引入三角函数的微小横移。"""
    if direction % 90.0 == 0:
        return ((0., length), (length, 0.), (0., -length), (-length, 0.))[int(direction / 90) % 4]
    angle = radians(direction)
    return length * sin(angle), length * cos(angle)


def _safe(sample: RecoverySample, minimum: float) -> bool:
    return (type(sample) is RecoverySample and sample.ground_open is True
            and sample.takeoff_open is True and finite(sample.headroom_m)
            and sample.headroom_m >= minimum)


def plan_recovery(current: Point, directions_deg: Iterable[float], probe: DirectionProbe,
                  base_marker: RecoveryMarker, *, enabled: bool = True,
                  step_m: float = DEFAULT_STEP_M,
                  max_distance_m: float = DEFAULT_MAX_DISTANCE_M,
                  minimum_headroom_m: float = DEFAULT_HEADROOM_M) -> RecoveryMarker:
    """保留世界 XZ 米制的纯探针接口。只作逻辑演练，正式网格检查用 choose_detour。"""
    if enabled is False:
        return base_marker
    if (enabled is not True or type(base_marker) is not RecoveryMarker or not callable(probe)
            or type(current) is not tuple or len(current) != 2 or not finite(*current)
            or not finite(step_m, max_distance_m, minimum_headroom_m)
            or not 0 < max_distance_m <= 64. or step_m <= 0. or minimum_headroom_m <= 0.
            or max_distance_m > step_m * MAX_SAMPLES_PER_DIRECTION):
        raise RecoveryRejected("脱困网格参数无效")
    count = ceil(max_distance_m / step_m)
    for direction in _normalise_directions(directions_deg):
        room = float("inf")
        for index in range(count + 1):
            length = max_distance_m if index == count else index * step_m
            dx, dz = _offset(direction, length)
            point = current[0] + dx, current[1] + dz
            try:
                sample = probe(point)
            except Exception as error:
                raise RecoveryRejected("网格采样失败") from error
            if type(sample) is not RecoverySample:
                raise RecoveryRejected("网格采样结果无效")
            if not _safe(sample, minimum_headroom_m):
                break
            room = min(room, float(sample.headroom_m))
        else:
            return RecoveryMarker("grid_detour", point, direction, max_distance_m, room,
                                  "全长探针通过，未核实实际飞行高度")
    raise RecoveryRejected("没有通过全长采样的脱困方向")


def _poll(stopped: Stop) -> None:
    if stopped() is not False:
        raise RecoveryRejected("已停止网格脱困选路")


def _surface_range(mesh: Surface, a: Point, b: Point, stopped: Stop) -> Point:
    """核对整个圆头走廊。投影并集排除窄缝，共边高度排除断阶与跨层。"""
    # 多边形外接实际圆头。沿用原分块、退化面、水面和非普通面否决。
    radius = (_RADIUS + foot_kernel.EPS) / cos(pi / 64)
    area = sh.LineString((a, b)).buffer(radius, quad_segs=16)
    _, xyz, polygons = foot_kernel._faces(mesh, area)
    require(sh.covers(sh.union_all(polygons), area), "走廊地面缺失")
    _poll(stopped)
    normals = np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0])
    require((np.abs(normals[:, 1]) > 1.e-10).all(), "地面退化")
    gradient = -normals[:, [0, 2]] / normals[:, 1:2]
    base = xyz[:, 0, 1] - (gradient * xyz[:, 0][:, [0, 2]]).sum(axis=1)
    pieces = sh.intersection(polygons, area)
    points, owner = sh.get_coordinates(pieces, return_index=True)
    heights = (gradient[owner] * points).sum(axis=1) + base[owner]
    require(len(heights) and np.isfinite(heights).all(), "地面高度无效")
    left, right = sh.STRtree(pieces).query(pieces, predicate="intersects")
    take = left < right
    i, j = left[take], right[take]
    if len(i):
        shared = sh.intersection(pieces[i], pieces[j])
        require((sh.area(shared) == 0).all(), "走廊地面叠层")
        xy, pair = sh.get_coordinates(shared, return_index=True)
        delta = ((gradient[i[pair]] - gradient[j[pair]]) * xy).sum(axis=1)
        delta += base[i[pair]] - base[j[pair]]
        require((np.abs(delta) < 1.e-6).all(), "走廊地面断阶")
    return float(heights.min()), float(heights.max())


def _corridor_room(terrain: Terrain, volumes: tuple[Volume, ...], start: Point,
                   end: Point, stopped: Stop) -> float:
    # 禁飞、首领与红线按像素检查整个线段。原剖面另核同版三角面和体素。
    require(coordinate(end) and start != end, "脱困目标越界或无位移")
    profile = terrain.profile(start, end)
    _poll(stopped)
    a = terrain.mesh.world(*start)
    b = terrain.mesh.world(*end)
    low, high = _surface_range(terrain.mesh, a, b, stopped)
    _poll(stopped)
    spans = corridor.guarded(terrain.mesh, volumes, a, b, _RADIUS)
    require(spans and tuple(spans) == profile.bands, "原体素缺失或走廊证据不一致")
    # 只取整段地表上方的第一个开口。即使上方另有很高的空层也不跳过低顶。
    # 下界必须覆盖最低地面上方 2 米，上界必须容纳最高地面以上的完整升空空间。
    low = min(low, profile.valley)
    high = max(high, profile.peak)
    # 只接受起点垂直开口与整段走廊开口的交集，不能把两个不相连的高处
    # 区间拼成“升空空间”。交集仍须从地面锚点开始，确保不是任取上层空腔。
    openings: list[tuple[float, float]] = []
    for lower, upper in profile.vertical:
        for path_lower, path_upper in profile.bands:
            bottom = max(float(lower), float(path_lower))
            top = min(float(upper), float(path_upper))
            if bottom < top:
                openings.append((bottom, top))
    require(openings, "没有地面连通开口")
    valid = [top for bottom, top in openings
             if bottom <= low + _ANCHOR and top > high + _RISE_SPACE]
    require(valid, "近地或升空净空不足")
    return min(valid) - high


def _running() -> bool:
    return False


def choose_detour(terrain: Terrain, volumes: tuple[Volume, ...], origin: Point,
                  directions_deg: Iterable[float], *, distance_m: float,
                  enabled: bool = True, stopped: Stop = _running) -> RecoveryMarker | None:
    """按给定顺序选首条全长通过的静态候选。起终点均为地图像素，绝对方向北零顺时针。

    只消费本次加载的同版原网格。无角色高度，无法证明实际飞行净空或升空安全。
    关闭直接返回 None，开启时无解、取消和证据错误均拒绝。
    """
    if enabled is False:
        return None
    try:
        _poll(stopped)
        if (enabled is not True or not coordinate(origin) or not finite(distance_m)
                or not 0 < distance_m <= Terrain.max_segment):
            raise RecoveryRejected("脱困起点、距离或开关无效")
        region = terrain.region
        mesh = terrain.mesh
        if (region not in MAPS or mesh.region != region or mesh.version != VERSION
                or tuple(mesh.map_params) != MAPS[region] or terrain.scale != MAPS[region][2] / 8192
                or type(volumes) is not tuple or sorted(v.scale for v in volumes)
                != ([1, 2] if region == "fls" else [1])
                or not all(type(v.scale) is int and getattr(v, "region", region) == region
                           and getattr(v, "version", VERSION) == VERSION for v in volumes)):
            raise RecoveryRejected("网格区域、版本、比例或体素包不符")
        start = float(origin[0]), float(origin[1])
        issue = ""
        for direction in _normalise_directions(directions_deg):
            _poll(stopped)
            dx, dz = _offset(direction, distance_m)
            end = start[0] + dx / terrain.scale, start[1] - dz / terrain.scale
            try:
                room = _corridor_room(terrain, volumes, start, end, stopped)
            except (Hold, ValueError, KeyError, TypeError, IndexError, OverflowError) as error:
                issue = str(error)
                continue
            _poll(stopped)
            return RecoveryMarker("grid_detour", end, direction, distance_m, room,
                                  "整段静态走廊和升空空间通过，未核实实际飞行高度")
        _poll(stopped)
        raise RecoveryRejected(f"没有通过全段检查的脱困方向（{issue}）")
    except RecoveryRejected:
        raise
    except Exception as error:
        raise RecoveryRejected("脱困网格证据异常或检查中断") from error


def make_owner_selector(terrain: Terrain, volumes: tuple[Volume, ...], *,
                        stopped: Stop = _running) -> OwnerSideSelector:
    """创建只读的 Navigator 侧绕选择器，不产生动作或改变原预算。"""
    if not isinstance(terrain, Terrain) or type(volumes) is not tuple:
        raise TypeError("侧绕网格上下文无效")
    if not callable(stopped):
        raise TypeError("侧绕停止回调无效")

    def select(region: str, origin: Point, scale: float,
               directions_deg: tuple[float, ...], distance_m: float) -> float | None:
        if region != terrain.region or not finite(scale, distance_m):
            return None
        if abs(scale - terrain.scale) > 1.e-6:
            return None
        try:
            marker = choose_detour(
                terrain, volumes, origin, directions_deg,
                distance_m=distance_m, enabled=True, stopped=stopped,
            )
        except RecoveryRejected:
            return None
        if marker is None or marker.direction_deg is None:
            return None
        return float(marker.direction_deg)

    return select
