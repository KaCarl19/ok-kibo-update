"""单段步行的静态几何。世界 XZ 为水平米，Y 仅表示导航面。无文件、时钟或现场输入。"""
from collections.abc import Sequence
from dataclasses import dataclass
from math import atan2, cos, dist, floor, hypot, pi, radians, sin
from typing import Protocol

import numpy as np
import shapely as sh

from .patrol_mesh.apc_flight import Hold, require
from .patrol_mesh import corridor
from .patrol_mesh.corridor import bands, capsule_cells, overlap
from .patrol_mesh.guard import intervals, subtract

# 离线假设。首尾定位误差独立扣除，不能用名义折返抵消。
# 1.25 秒模型，速度区间 3.2–4.4 米/秒，起步损失 .20 秒，尾段延迟 .10 加制动 .20 秒。
ERROR, DRIFT, ANGLE = 1.5, .12, 5.
STEP, MINIMUM, TAIL = 4.845, 3.2*(1.25-.20), 4.4*(1.25+.10+.20)
RADIUS = 1.+ERROR+DRIFT+TAIL*sin(radians(ANGLE))
OFFSETS = (0., -7., 7., -14., 14.)
EPS = .001
# 额外制动对照只收紧模型，不把助手的计时当成游戏里的实测速度或触地。
EARLY = 3.2*(1.25-.001-.20)
LATE = 4.4*(1.25+.15+.10+.20)
WIDE = 1.+ERROR+DRIFT+LATE*sin(radians(ANGLE))


@dataclass(frozen=True, slots=True)
class Branch:
    end: tuple
    forward: tuple
    reverse: tuple
    gain: float
    worst: float
    near: bool


def branch(start, target, offset, *, delayed=False):
    require(type(delayed) is bool, "制动档位无效")
    minimum, tail = (EARLY, LATE) if delayed else (MINIMUM, TAIL)
    d = dist(start, target)
    require(10.+ERROR < d <= 100. and offset in OFFSETS, "目标处于近圈或超出范围")

    def far(angle):
        theta = radians(abs(angle)+ANGLE)
        return max(hypot(d-s*cos(theta), s*sin(theta)) for s in (minimum, tail))

    worst = far(offset)
    gain = d-worst-2*ERROR-DRIFT
    require(gain > 0 and minimum*cos(radians(ANGLE)) > 2*ERROR+DRIFT, "定位误差内进展不明")
    angle = atan2(target[1]-start[1], target[0]-start[0])+radians(offset)

    def at(length):
        return start[0]+length*cos(angle), start[1]+length*sin(angle)

    end = at(STEP)
    remaining = dist(end, target)
    require(d-remaining > 2*ERROR, "名义进展不足")
    near = abs(d-(minimum+tail)/2) <= 8. and far(0.)+ERROR+DRIFT <= 10.
    if near:
        require(offset == 0. and remaining <= 8., "近圈末段缺少余量")
    else:
        require(remaining > 10.+ERROR and d-tail-ERROR-DRIFT > 10., "未证实穿圈")
    return Branch(end, at(tail), at(STEP-tail), gain, worst, near)


@dataclass(frozen=True, slots=True)
class Patch:
    area: object
    low: float
    high: float
    grade: float


Span = tuple[float, float]
Coordinate = tuple[float, float]


class _Volume(Protocol):
    scale: int
    base: float
    ny: int


def _faces(mesh, area):
    """按原分块取相交面。保留擦边面，退化面的投影凸包也不能接触。"""
    w, h, dx, dz = mesh.grid
    x, z = sh.get_coordinates(area).T
    local = (np.column_stack((x, np.zeros(len(x)), z))-mesh.origin) @ mesh.rot
    lo = np.floor((local.min(axis=0)[[0, 2]]-.003)/[dx, dz]).astype(int)
    hi = np.floor((local.max(axis=0)[[0, 2]]+.003)/[dx, dz]).astype(int)
    require(lo.min() >= 0 and hi[0] < w and hi[1] < h, "超出网格分块")
    ids = np.concatenate([np.arange(mesh.first[j*int(w)+lo[0]], mesh.first[j*int(w)+hi[0]+1])
                          for j in range(lo[1], hi[1]+1)])
    require(len(ids), "缺面")
    xyz = np.asarray(mesh.vertices[mesh.triangles[ids]], dtype=float)
    require(np.isfinite(xyz).all(), "导航面坐标无效")
    polygons = sh.polygons(xyz[:, :, [0, 2]])
    valid = sh.is_valid(polygons)
    require(not sh.intersects(sh.convex_hull(polygons[~valid]), area).any(), "退化面")
    take = valid & sh.intersects(polygons, area)
    require(take.any(), "缺面")
    tags = mesh.tags[ids[take]]
    require(not (tags == 1).any(), "水面")
    require((tags == 0).all(), "非普通导航面")
    return ids[take], xyz[take], polygons[take]


def surface(mesh, links, starts, area, poll):
    poll()
    ids, xyz, polygons = _faces(mesh, area)
    require(sh.covers(sh.union_all(polygons), area), "缺面")
    poll()
    n = np.cross(xyz[:, 1]-xyz[:, 0], xyz[:, 2]-xyz[:, 0])
    require((np.abs(n[:, 1]) > 1.e-10).all(), "退化面")
    grad = -n[:, [0, 2]]/n[:, 1:2]
    grade = float(np.linalg.norm(grad, axis=1).max())
    require(grade <= .20, "坡度")
    bases = xyz[:, 0, 1]-(grad*xyz[:, 0][:, [0, 2]]).sum(axis=1)

    def height(xz, i):
        return (grad[i]*xz).sum(axis=1)+bases[i]

    pieces = sh.intersection(polygons, area)
    points, owner = sh.get_coordinates(pieces, return_index=True)
    y = height(points, owner)
    low, high = float(y.min()), float(y.max())
    require(high-low <= 1., "整带高差")
    left, right = sh.STRtree(polygons).query(polygons, predicate="intersects")
    for i, j in zip(left, right):
        if i >= j:
            continue
        poll()
        shared = polygons[i].intersection(polygons[j]).intersection(area)
        if shared.is_empty:
            continue
        require(shared.area == 0., "叠层")
        xy = sh.get_coordinates(shared)
        require(len(xy) and np.abs(height(xy, i)-height(xy, j)).max() < 1.e-6, "断阶")
        if shared.length > 1.e-8:
            a, b = ids[i], ids[j]
            require(b in links[starts[a]:starts[a+1]] and a in links[starts[b]:starts[b+1]], "缺双向连接")
    return Patch(area, low, high, grade)


def capsule(a, b, radius):
    require(0 < radius <= 15 and dist(a, b) <= 15., "步行带范围")
    outer = (radius+EPS)/cos(pi/64)
    axis = sh.Point(a) if a == b else sh.LineString((a, b))
    return axis.buffer(outer, quad_segs=16), outer


class ClearanceHold(Hold):
    """地表已核实，但整段共用一个高度区间时净空不足。"""


def fits_clearance(span: Span, bottom: float, top: float) -> bool:
    """使用统一的严格边界判断开放带是否覆盖身体高度。"""
    return span[0] <= bottom-EPS and span[0]+EPS <= bottom and span[1] > top+EPS


def _ground_cell(volume: _Volume, patch: Patch) -> Span | None:
    """返回覆盖整段地面的最低体素格，跨格地面不放宽。"""
    scale = float(volume.scale)
    base = float(volume.base)
    low = base+floor((patch.low-base)/scale)*scale
    high = low+scale
    if patch.high >= high-EPS:
        return None
    return low, high


def _ground_cell_candidate(volume: _Volume, spans: Sequence[Span], patch: Patch,
                           a: Coordinate, b: Coordinate, outer: float) -> tuple[float, float, float] | None:
    """只识别 1 米包内连续地面格造成的量化候选。

    体素列的逐列检查用于排除单列孤立阻塞。2 米包保留旧的严格判据，
    因为它不能单独区分地面格和更粗粒度的障碍。
    """
    if volume.scale != 1:
        return None
    cell = _ground_cell(volume, patch)
    if cell is None or not spans:
        return None
    layer = int(floor((cell[0]-float(volume.base))/float(volume.scale)))
    for ix, iz in capsule_cells(a, b, outer, volume.scale):
        flags = corridor.column(volume, ix, iz)
        if flags is None or layer < 0 or layer+1 >= len(flags):
            return None
        if bool(flags[layer]) or not bool(flags[layer+1]):
            return None
    for lo, hi in spans:
        if abs(lo-cell[1]) <= EPS and hi > cell[1]+EPS:
            # 返回最低地面格下沿、相邻开放段上沿和被替换的原开放段下沿。
            return cell[0], hi, lo
    return None


def _has_ground_face(faces: Sequence[Span], patch: Patch) -> bool:
    """确认真实面片触及最低地面，再允许复核最低体素格。"""
    return any(lo <= patch.high+EPS and hi+EPS >= patch.low-EPS for lo, hi in faces)


def quantized_spans(volume: _Volume, spans: Sequence[Span], patch: Patch,
                    a: Coordinate, b: Coordinate, outer: float,
                    faces: Sequence[Span]) -> list[Span] | None:
    """返回经同格地面量化扩展的体素带，无法证明时返回 None。"""
    candidate = _ground_cell_candidate(volume, spans, patch, a, b, outer)
    if candidate is None:
        return None
    require(_has_ground_face(faces, patch), "地面面片缺失")
    lower, upper, original_lower = candidate
    return [(lower, upper), *[
        span for span in spans
        if not (abs(span[0]-original_lower) <= EPS and abs(span[1]-upper) <= EPS)
    ]]


def clearance(mesh, volumes, a, b, outer, patch, poll):
    """沿用 guarded 的列交集和矩形扣面。外接半径覆盖全部裁片，整段共用最坏高度。"""
    bottom, top = patch.low+.5, patch.high+2.5

    sets, candidates = [], []
    for v in volumes:
        poll()
        spans = bands(v, a, b, outer)
        poll()
        require(spans is not None, f"{v.scale}米体素缺失")
        raw_fit = any(fits_clearance(span, bottom, top) for span in spans)
        candidate = None if raw_fit else _ground_cell_candidate(v, spans, patch, a, b, outer)
        if not raw_fit and candidate is None:
            raise ClearanceHold(f"{v.scale}米净空")
        sets.append(spans)
        candidates.append(candidate)
    poll()
    faces = intervals(mesh, a, b, outer)
    if any(candidate is not None for candidate in candidates):
        adjusted_sets = []
        for v, spans, candidate in zip(volumes, sets, candidates, strict=True):
            if candidate is None:
                adjusted_sets.append(spans)
                continue
            adjusted = quantized_spans(v, spans, patch, a, b, outer, faces)
            require(adjusted is not None, "地面量化候选失效")
            adjusted_sets.append(adjusted)
        sets = adjusted_sets
        for volume, spans in zip(volumes, sets, strict=True):
            if not any(fits_clearance(span, bottom, top) for span in spans):
                raise ClearanceHold(f"{volume.scale}米净空")
    common = subtract(overlap(sets), faces)
    poll()
    margins = [min(bottom-lo, hi-top) for lo, hi in common
               if fits_clearance((lo, hi), bottom, top)]
    if not margins:
        raise ClearanceHold("外扩净空复核")
    return max(margins)
