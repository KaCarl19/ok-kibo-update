"""纯内存的三维落点静态校验。

本模块只消费调用方已经准备好的网格证据和计划路线。``origin`` 必须是
独立定位得到的角色位置，传送图标或目录点不能作为该参数。校验结果只
表示几何条件是否满足，不表示角色已经触地，也不提供输入执行许可。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from math import cos, dist, isfinite, pi
from typing import Literal, Protocol, TypeAlias

import numpy as np
import shapely as sh

from . import foot_kernel
from .foot_strip import ring, walk_strip
from .patrol_mesh.apc_flight import Terrain


Coordinate: TypeAlias = tuple[float, float]
Status: TypeAlias = Literal["disabled", "accepted", "adjusted", "rejected"]
LANDING_RADIUS_M = 1.5
SEARCH_STEP_M = 2.5
HEIGHT_TOLERANCE_M = 0.5
MAX_SEARCH_DISTANCE_M = 30.0
MAX_ROUTE_POINTS = 4096


class _LandingStopped(RuntimeError):
    """内部停止信号，不能被当成普通网格拒绝后继续搜索。"""


@dataclass(frozen=True, slots=True)
class LandingEvidence:
    """一个候选点的内存网格证据。

    ``ground_y``、``triangle_ground_y`` 和 ``voxel_ground_y`` 使用同一世界
    高度单位。``headroom_m`` 是从地面向上的连续净空。三角面和体素层号
    由外部原始网格核对后填入，缺证据时使用 ``None``，校验会拒绝该点。
    """

    ground_y: float | None
    triangle_ground_y: float | None
    voxel_ground_y: float | None
    headroom_m: float | None
    water: bool = False
    triangle_tag: int = 0
    triangle_faces: int = 1
    surface_layers: int = 1
    triangle_layer: int = 0
    voxel_layer: int = 0
    voxel_open: bool = True
    slope: float = 0.0
    relief_m: float = 0.0


@dataclass(frozen=True, slots=True)
class LandingCandidate:
    """单个点的静态检查结论。"""

    point: Coordinate
    route_distance_m: float
    valid: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class LandingPointResult:
    """单点真实网格检查结果。"""

    point: Coordinate
    valid: bool
    reason: str | None = None
    ground_m: float | None = None
    samples: int = 0


@dataclass(frozen=True, slots=True)
class LandingGuardResult:
    """落点校验结果，永远不代表触地或可执行。"""

    origin: Coordinate
    selected: Coordinate | None
    status: Status
    reason: str | None
    checked: tuple[LandingCandidate, ...] = ()
    enabled: bool = True
    geometric_valid: bool | None = None
    point_checks: tuple[LandingPointResult, ...] = ()
    executable: bool = field(default=False, init=False)
    grounded: None = field(default=None, init=False)

    @property
    def point(self) -> Coordinate | None:
        """兼容调用方使用 ``point`` 读取选中点。"""

        return self.selected


class EvidenceSource(Protocol):
    def __call__(self, point: Coordinate) -> LandingEvidence:
        """返回点的只读网格证据。"""


EvidenceInput: TypeAlias = EvidenceSource | Mapping[Coordinate, LandingEvidence]


def _coordinate(value: object, name: str) -> Coordinate:
    if not isinstance(value, tuple) or len(value) != 2:
        raise ValueError(f"{name}必须是二维元组")
    if any(type(item) not in (int, float) or not isfinite(float(item)) for item in value):
        raise ValueError(f"{name}坐标无效")
    point = (float(value[0]), float(value[1]))
    if not all(0.0 <= item < 8192.0 for item in point):
        raise ValueError(f"{name}超出地图范围")
    return point


def _route(route: Sequence[Coordinate]) -> tuple[Coordinate, ...]:
    if isinstance(route, (str, bytes)) or not route:
        raise ValueError("路线不能为空")
    return tuple(_coordinate(point, "路线点") for point in route)


@dataclass(frozen=True, slots=True)
class _RouteNode:
    point: Coordinate
    region: str | None
    stroke_start: bool


def _review_route(route: object, terrain_region: str) -> tuple[_RouteNode, ...]:
    """读取路线的连续笔画元数据，同时兼容旧的坐标元组调用。"""

    raw = getattr(route, "waypoints", route)
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence) or not raw:
        raise ValueError("路线不能为空")
    if len(raw) > MAX_ROUTE_POINTS:
        raise ValueError("路线点过多")
    route_region = getattr(route, "region", None)
    if route_region is not None and (type(route_region) is not str or not route_region.strip()):
        raise ValueError("路线区域无效")
    nodes: list[_RouteNode] = []
    for index, value in enumerate(raw):
        if hasattr(value, "x") and hasattr(value, "y"):
            point = _coordinate((getattr(value, "x"), getattr(value, "y")), "路线点")
            item_region = getattr(value, "region", route_region)
            stroke_start = getattr(value, "stroke_start", False)
        else:
            point = _coordinate(value, "路线点")
            item_region = route_region
            stroke_start = False
        if item_region is not None and (type(item_region) is not str or not item_region.strip()):
            raise ValueError("路线区域无效")
        if type(stroke_start) is not bool:
            raise ValueError("笔画起点标记无效")
        if index and point == nodes[-1].point:
            raise ValueError("路线含重复相邻点")
        if item_region is not None and item_region != terrain_region:
            raise ValueError("路线跨区域")
        nodes.append(_RouteNode(point, item_region, stroke_start))
    return tuple(nodes)


def _ordered_indices(route: tuple[Coordinate, ...], origin: Coordinate, index: int) -> tuple[tuple[int, float], ...]:
    """按路线弧长返回原点两侧的候选顺序，距离相同时优先前方。"""

    distances: dict[int, float] = {index: dist(origin, route[index])}
    for item in range(index - 1, -1, -1):
        distances[item] = distances[item + 1] + dist(route[item], route[item + 1])
    for item in range(index + 1, len(route)):
        distances[item] = distances[item - 1] + dist(route[item - 1], route[item])
    return tuple(sorted(distances.items(), key=lambda row: (row[1], 0 if row[0] < index else 1, row[0])))


def _read(source: EvidenceInput, point: Coordinate) -> LandingEvidence:
    if isinstance(source, Mapping):
        evidence = source.get(point)
        if evidence is None:
            raise LookupError("缺少网格证据")
        return evidence
    return source(point)


def _reason(evidence: object, *, tolerance_m: float, min_headroom_m: float,
            max_slope: float, max_relief_m: float) -> str | None:
    if not isinstance(evidence, LandingEvidence):
        return "网格证据类型无效"
    if type(evidence.water) is not bool or type(evidence.voxel_open) is not bool:
        return "网格开口标记无效"
    if type(evidence.triangle_tag) is not int or type(evidence.triangle_faces) is not int:
        return "三角面标记无效"
    if type(evidence.surface_layers) is not int or type(evidence.triangle_layer) is not int \
            or type(evidence.voxel_layer) is not int:
        return "网格层标记无效"
    # 先保留已知硬阻断。水面常常没有干地高度，不能让缺值把它降成 unknown。
    if evidence.water or evidence.triangle_tag != 0:
        return "水面或非普通导航面"
    if not evidence.voxel_open:
        return "体素未开放"
    values = (evidence.ground_y, evidence.triangle_ground_y, evidence.voxel_ground_y,
              evidence.headroom_m, evidence.slope, evidence.relief_m)
    if any(value is None or type(value) not in (int, float) or not isfinite(float(value))
           for value in values):
        return "缺少网格高度或净空"
    if evidence.triangle_faces < 1 or evidence.surface_layers != 1:
        return "三角面层不唯一"
    if evidence.triangle_layer != evidence.voxel_layer:
        return "体素与三角面层不一致"
    if abs(float(evidence.ground_y) - float(evidence.triangle_ground_y)) > tolerance_m \
            or abs(float(evidence.ground_y) - float(evidence.voxel_ground_y)) > tolerance_m:
        return "体素与三角面高度不一致"
    if float(evidence.slope) > max_slope:
        return "坡度过大"
    if float(evidence.relief_m) > max_relief_m:
        return "地面高差过大"
    if float(evidence.headroom_m) < min_headroom_m:
        return "头顶净空不足"
    return None


def check_landing(
    origin: Coordinate,
    route: Sequence[Coordinate],
    origin_index: int,
    evidence: EvidenceInput,
    *,
    enabled: bool = True,
    tolerance_m: float = 0.05,
    min_headroom_m: float = 2.5,
    max_slope: float = 0.20,
    max_relief_m: float = 0.50,
) -> LandingGuardResult:
    """校验原点并沿同一路线寻找最近合格点。

    ``origin`` 是独立角色定位，``route`` 只是搜索顺序，二者都不从传送
    图标推导。原点合格时不改点，原点失败后按路线弧长在前后两侧搜索。
    缺少网格证据只会拒绝该候选，不会静默放宽判据。
    """

    if type(enabled) is not bool:
        raise ValueError("enabled必须是布尔值")
    origin_point = _coordinate(origin, "原点")
    if not enabled:
        return LandingGuardResult(origin_point, origin_point, "disabled", None,
                                  enabled=False, geometric_valid=None)
    route_points = _route(route)
    if type(origin_index) is not int or isinstance(origin_index, bool) \
            or not 0 <= origin_index < len(route_points):
        raise ValueError("原点路线索引无效")
    for value, name in ((tolerance_m, "高度容差"), (min_headroom_m, "净空阈值"),
                        (max_slope, "坡度阈值"), (max_relief_m, "高差阈值")):
        if type(value) not in (int, float) or not isfinite(float(value)) or float(value) < 0:
            raise ValueError(f"{name}无效")
    checked: list[LandingCandidate] = []

    def inspect(point: Coordinate, route_distance_m: float) -> LandingCandidate:
        try:
            sample = _read(evidence, point)
            failure = _reason(sample, tolerance_m=float(tolerance_m),
                              min_headroom_m=float(min_headroom_m),
                              max_slope=float(max_slope), max_relief_m=float(max_relief_m))
        except (LookupError, AttributeError, TypeError, ValueError):
            failure = "缺少网格证据"
        candidate = LandingCandidate(point, route_distance_m, failure is None, failure)
        checked.append(candidate)
        return candidate

    first = inspect(origin_point, 0.0)
    if first.valid:
        return LandingGuardResult(origin_point, origin_point, "accepted", None,
                                  tuple(checked), geometric_valid=True)
    for index, route_distance_m in _ordered_indices(route_points, origin_point, origin_index):
        point = route_points[index]
        if point == origin_point:
            continue
        candidate = inspect(point, route_distance_m)
        if candidate.valid:
            return LandingGuardResult(origin_point, point, "adjusted", None,
                                      tuple(checked), geometric_valid=True)
    return LandingGuardResult(origin_point, None, "rejected", "没有合格落点",
                              tuple(checked), geometric_valid=False)


def validate_landing(
    origin: Coordinate,
    route: Sequence[Coordinate],
    origin_index: int,
    evidence: EvidenceInput,
    *,
    enabled: bool = True,
    tolerance_m: float = 0.05,
    min_headroom_m: float = 2.5,
    max_slope: float = 0.20,
    max_relief_m: float = 0.50,
) -> LandingGuardResult:
    """``check_landing`` 的明确语义别名。"""

    return check_landing(origin, route, origin_index, evidence, enabled=enabled,
                         tolerance_m=tolerance_m, min_headroom_m=min_headroom_m,
                         max_slope=max_slope, max_relief_m=max_relief_m)


def _never_stopped() -> bool:
    return False


def _poll(stopped: Callable[[], bool]) -> None:
    try:
        if stopped():
            raise _LandingStopped("已停止")
    except Exception as error:
        if isinstance(error, _LandingStopped):
            raise
        raise _LandingStopped("停止状态不可用") from error


def _mesh_scale(terrain: Terrain) -> float:
    value = getattr(terrain, "scale", None)
    if type(value) not in (int, float) or not isfinite(float(value)) or float(value) <= 0:
        raise ValueError("网格比例无效")
    return float(value)


def _ordinary_surface(terrain: Terrain, point: Coordinate) -> tuple[float | None, str | None]:
    """确认一点只有一个普通导航面，并返回同一面高度。"""

    try:
        world = terrain.mesh.world(*point)
        hits = tuple(terrain.mesh.hits(*world))
    except (AttributeError, TypeError, ValueError, IndexError, ArithmeticError):
        return None, "三角面查询失败"
    if not hits:
        return None, "缺少三角面"
    heights: list[float] = []
    for hit in hits:
        if not isinstance(hit, Sequence) or isinstance(hit, (str, bytes)) or len(hit) != 2:
            return None, "三角面证据无效"
        try:
            height, tag = float(hit[0]), int(hit[1])
        except (TypeError, ValueError, OverflowError):
            return None, "三角面证据无效"
        if not isfinite(height):
            return None, "三角面高度无效"
        if tag != 0:
            return None, "水面或非普通导航面"
        heights.append(height)
    if max(heights) - min(heights) > 1.0e-4:
        return None, "导航面叠层或断阶"
    try:
        # Terrain.ground 的输入约定是地图像素。三角面查询已经使用了同一
        # 点的 world 坐标，这里再用原 Terrain API 复核，不自行插值高度。
        ground = float(terrain.ground(point))
    except (AttributeError, TypeError, ValueError, IndexError, ArithmeticError):
        return None, "地面高度缺失"
    if not isfinite(ground) or abs(ground - heights[0]) > 1.0e-4:
        return None, "三角面与地面高度不一致"
    return ground, None


def _geometry_landing(
    terrain: Terrain,
    volumes: tuple[object, ...],
    point: Coordinate,
    stopped: Callable[[], bool],
) -> LandingPointResult:
    """用原生三角面、体素和现有一米身体带检查整张落脚盘。"""

    try:
        scale = _mesh_scale(terrain)
        samples = (point, *tuple(ring(point, scale, LANDING_RADIUS_M)))
        grounds: list[float] = []
        for sample in samples:
            _poll(stopped)
            if not all(0.0 <= value < 8192.0 for value in sample):
                return LandingPointResult(point, False, "落脚盘超出地图", samples=len(samples))
            ground, reason = _ordinary_surface(terrain, sample)
            if reason is not None or ground is None:
                return LandingPointResult(point, False, reason or "地面缺失", samples=len(samples))
            grounds.append(ground)
        if max(grounds) - min(grounds) > HEIGHT_TOLERANCE_M:
            return LandingPointResult(point, False, "落脚盘地面高差过大", grounds[0], len(samples))
        if not volumes:
            return LandingPointResult(point, False, "体素为空", grounds[0], len(samples))

        # 先检查整个 1.5 米圆盘的原始面和近地净空。中心到八向的线段
        # 仍保留，作为原有逐段判据和停止检查的第二道门，不能替代整盘检查。
        center = samples[0]
        disk_reason = _whole_disk(terrain, tuple(volumes), center, stopped)
        if disk_reason is not None:
            return LandingPointResult(point, False, disk_reason, grounds[0], len(samples))

        # 复用现有 walk_strip 的原始面、体素、分段和净空判据，正反各核一次。
        blocked: frozenset[tuple[int, int]] = frozenset()
        for edge in samples[1:]:
            _poll(stopped)
            walk_strip(terrain, volumes, blocked, center, edge,
                       cancel=lambda: _poll(stopped))
            walk_strip(terrain, volumes, blocked, edge, center,
                       cancel=lambda: _poll(stopped))
        return LandingPointResult(point, True, None, grounds[0], len(samples))
    except _LandingStopped as error:
        return LandingPointResult(point, False, str(error), None, 0)
    except (AttributeError, TypeError, ValueError, IndexError, ArithmeticError, OSError) as error:
        return LandingPointResult(point, False, str(error) or "网格证据不足", None, 0)


def _whole_disk(
    terrain: Terrain,
    volumes: tuple[object, ...],
    point: Coordinate,
    stopped: Callable[[], bool],
) -> str | None:
    """核对整张落脚圆盘，而不是只核对中心、圆周和八条半径。"""

    try:
        world = tuple(map(float, terrain.mesh.world(*point)))
        if len(world) != 2 or not all(isfinite(value) for value in world):
            return "网格投影无效"
        radius = (LANDING_RADIUS_M + foot_kernel.EPS) / cos(pi / 64.0)
        area = sh.Point(world).buffer(radius, quad_segs=16)
        _, xyz, polygons = foot_kernel._faces(terrain.mesh, area)
        _poll(stopped)
        if not len(polygons) or not sh.covers(sh.union_all(polygons), area):
            return "整盘地面缺失"

        normals = np.cross(xyz[:, 1] - xyz[:, 0], xyz[:, 2] - xyz[:, 0])
        if not np.all(np.abs(normals[:, 1]) > 1.0e-10):
            return "整盘地面退化"
        gradients = -normals[:, [0, 2]] / normals[:, 1:2]
        if float(np.linalg.norm(gradients, axis=1).max()) > 0.20:
            return "整盘坡度过大"
        bases = xyz[:, 0, 1] - (gradients * xyz[:, 0][:, [0, 2]]).sum(axis=1)

        pieces = sh.intersection(polygons, area)
        coordinates, owners = sh.get_coordinates(pieces, return_index=True)
        if len(coordinates) == 0:
            return "整盘地面缺失"
        heights = (gradients[owners] * coordinates[:, [0, 1]]).sum(axis=1) + bases[owners]
        if not np.isfinite(heights).all() or float(heights.max() - heights.min()) > HEIGHT_TOLERANCE_M:
            return "整盘地面高差过大"

        # 同一整盘内出现相交叠层或不连续高度时，不能靠均值掩盖。
        left, right = sh.STRtree(polygons).query(polygons, predicate="intersects")
        for first, second in zip(left, right):
            if first >= second:
                continue
            shared = polygons[first].intersection(polygons[second]).intersection(area)
            if shared.area == 0.0:
                continue
            xy = sh.get_coordinates(shared)
            if len(xy) == 0:
                return "整盘地面叠层"
            first_y = (gradients[first] * xy[:, [0, 1]]).sum(axis=1) + bases[first]
            second_y = (gradients[second] * xy[:, [0, 1]]).sum(axis=1) + bases[second]
            if np.abs(first_y - second_y).max() >= 1.0e-6:
                return "整盘地面断阶"

        patch = foot_kernel.Patch(area, float(heights.min()), float(heights.max()),
                                  float(np.linalg.norm(gradients, axis=1).max()))
        foot_kernel.clearance(
            terrain.mesh, volumes, world, world, radius, patch,
            lambda: _poll(stopped),
        )
    except _LandingStopped:
        raise
    except foot_kernel.ClearanceHold:
        return "整盘净空不足"
    except (AttributeError, TypeError, ValueError, IndexError, ArithmeticError, OSError):
        return "整盘网格证据无效"
    return None


def inspect_landing(
    terrain: Terrain,
    volumes: tuple[object, ...],
    point: Coordinate,
    *,
    stopped: Callable[[], bool] = _never_stopped,
) -> LandingPointResult:
    """检查一个独立定位点及其 1.5 米整盘，只返回静态几何结论。"""

    checked = _coordinate(point, "落点")
    if not callable(stopped):
        raise ValueError("停止回调无效")
    return _geometry_landing(terrain, tuple(volumes), checked, stopped)


def _project(point: Coordinate, start: Coordinate, end: Coordinate) -> tuple[float, Coordinate, float]:
    dx, dy = end[0] - start[0], end[1] - start[1]
    length2 = dx * dx + dy * dy
    if length2 <= 0.0:
        raise ValueError("当前线段无长度")
    raw = ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length2
    factor = min(1.0, max(0.0, raw))
    projected = (start[0] + factor * dx, start[1] + factor * dy)
    return factor, projected, dist(point, projected)


def _stroke_bounds(route: tuple[_RouteNode, ...], index: int) -> tuple[int, int]:
    start = index
    while start > 0 and not route[start].stroke_start:
        start -= 1
    end = index + 1
    while end < len(route) and not route[end].stroke_start:
        end += 1
    return start, end


def _search_polyline_points(
    route: tuple[_RouteNode, ...],
    start_index: int,
    end_index: int,
    origin: Coordinate,
    scale: float,
    max_distance_m: float,
) -> tuple[tuple[Coordinate, float], ...]:
    """在一个连续笔画内按弧长生成有界的前后候选点。"""

    segments: list[tuple[Coordinate, Coordinate, float, float]] = []
    total = 0.0
    for index in range(start_index, end_index - 1):
        first, second = route[index].point, route[index + 1].point
        length = dist(first, second) * scale
        if length <= 0.0 or not isfinite(length):
            raise ValueError("当前笔画含无长度线段")
        segments.append((first, second, total, total + length))
        total += length
    if not segments:
        raise ValueError("当前笔画没有连续线段")

    projections: list[tuple[float, float]] = []
    for first, second, begin, end in segments:
        factor, _, offset_px = _project(origin, first, second)
        projections.append((offset_px * scale, begin + factor * (end - begin)))
    offset_m, anchor = min(projections, key=lambda row: (row[0], row[1]))
    if offset_m > max_distance_m + 1.0e-9:
        return ()

    positions: set[float] = {anchor}
    for step_index in range(1, int(max_distance_m // SEARCH_STEP_M) + 1):
        delta = step_index * SEARCH_STEP_M
        if anchor - delta >= -1.0e-9:
            positions.add(max(0.0, anchor - delta))
        if anchor + delta <= total + 1.0e-9:
            positions.add(min(total, anchor + delta))
    positions.add(max(0.0, anchor - max_distance_m))
    positions.add(min(total, anchor + max_distance_m))
    positions.update(begin for _, _, begin, _ in segments)
    positions.add(total)
    positions = {value for value in positions if abs(value - anchor) <= max_distance_m + 1.0e-9}

    values: list[tuple[Coordinate, float, int]] = []
    for along in positions:
        segment = next((row for row in segments
                        if row[2] - 1.0e-9 <= along <= row[3] + 1.0e-9), None)
        if segment is None:
            continue
        first, second, begin, end = segment
        factor = min(1.0, max(0.0, (along - begin) / (end - begin)))
        point = (first[0] + (second[0] - first[0]) * factor,
                 first[1] + (second[1] - first[1]) * factor)
        values.append((point, abs(along - anchor), 0 if along <= anchor else 1))
    values.sort(key=lambda row: (row[1], row[2]))
    unique: list[tuple[Coordinate, float]] = []
    for point, distance_m, _ in values:
        if not any(dist(point, old) <= 1.0e-7 for old, _ in unique):
            unique.append((point, distance_m))
    return tuple(unique)


def review_landing(
    terrain: Terrain,
    volumes: tuple[object, ...],
    origin: Coordinate,
    route: tuple[Coordinate, ...],
    index: int,
    *,
    enabled: bool = True,
    max_distance_m: float = 30.0,
    stopped: Callable[[], bool] = _never_stopped,
) -> LandingGuardResult:
    """检查原点，并在当前目标相邻线段内按米制弧长寻找合格落点。

    只使用当前线段的投影点、同线前后点和端点，不跨笔画、不跳到远点。
    """

    if type(enabled) is not bool:
        raise ValueError("enabled必须是布尔值")
    origin_point = _coordinate(origin, "原点")
    if not callable(stopped):
        raise ValueError("停止回调无效")
    if type(index) is not int or isinstance(index, bool):
        raise ValueError("目标索引无效")
    if type(max_distance_m) not in (int, float) or not isfinite(float(max_distance_m)) \
            or float(max_distance_m) < 0.0 or float(max_distance_m) > MAX_SEARCH_DISTANCE_M:
        raise ValueError("搜索距离无效")
    if not enabled:
        return LandingGuardResult(origin_point, origin_point, "disabled", None,
                                  enabled=False, geometric_valid=None)
    try:
        review_points = _review_route(route, str(getattr(terrain, "region", "")))
    except (AttributeError, TypeError, ValueError) as error:
        return LandingGuardResult(origin_point, None, "rejected", str(error),
                                  enabled=True, geometric_valid=False)
    if not 0 <= index < len(review_points):
        raise ValueError("目标索引超出路线")
    volume_tuple = tuple(volumes)
    checked: list[LandingCandidate] = []
    point_checks: list[LandingPointResult] = []

    def inspect(point: Coordinate, route_distance_m: float) -> LandingPointResult:
        result = inspect_landing(terrain, volume_tuple, point, stopped=stopped)
        point_checks.append(result)
        checked.append(LandingCandidate(point, route_distance_m, result.valid, result.reason))
        return result

    first = inspect(origin_point, 0.0)
    if first.valid:
        return LandingGuardResult(origin_point, origin_point, "accepted", None,
                                  tuple(checked), True, True, tuple(point_checks))
    if first.reason in {"已停止", "停止状态不可用"}:
        return LandingGuardResult(origin_point, None, "rejected", first.reason,
                                  tuple(checked), True, False, tuple(point_checks))
    try:
        start, end = _stroke_bounds(review_points, index)
        candidates = _search_polyline_points(review_points, start, end, origin_point,
                                             _mesh_scale(terrain), float(max_distance_m))
    except (ValueError, TypeError, ArithmeticError) as error:
        return LandingGuardResult(origin_point, None, "rejected", str(error),
                                  tuple(checked), True, False, tuple(point_checks))
    for candidate, distance_m in candidates:
        if candidate == origin_point:
            continue
        result = inspect(candidate, distance_m)
        if result.valid:
            return LandingGuardResult(origin_point, candidate, "adjusted", None,
                                      tuple(checked), True, True, tuple(point_checks))
        if result.reason in {"已停止", "停止状态不可用"}:
            return LandingGuardResult(origin_point, None, "rejected", result.reason,
                                      tuple(checked), True, False, tuple(point_checks))
    return LandingGuardResult(origin_point, None, "rejected", "没有合格落点",
                              tuple(checked), True, False, tuple(point_checks))

