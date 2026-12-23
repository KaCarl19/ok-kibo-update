"""只读立体底图。可见层、补面和垂直夸张只作显示，不能用于导航。

地图坐标向右为东、向下为南。正交镜头从正北向东顺时针旋转。
底图按对象身份复用缩小层，调用方须保持数组只读，换图请传新数组。
构造和渲染均可通过 stopped 请求取消，此时抛出 CancelledError。
"""

from __future__ import annotations

from concurrent.futures import CancelledError
from dataclasses import dataclass
import math
import weakref

import cv2
import numpy as np


MAP_SIZE = 8192
VERTICAL_SCALE = 1.45
_GRID = 2048
_GRID_SCALE = (_GRID - 1) / MAP_SIZE
_NO_DEPTH = np.float32(-1e7)


def _check(stopped):
    if stopped():
        raise CancelledError("立体地形已取消")


def _number(value):
    return isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(
        value, bool
    ) and -1e12 < value < 1e12


def _inside(east, south):
    return _number(east) and _number(south) and 0 <= east < MAP_SIZE and 0 <= south < MAP_SIZE


def _mesh_arrays(mesh):
    vertices = getattr(mesh, "vertices", None)
    triangles = getattr(mesh, "triangles", None)
    params = np.asarray(getattr(mesh, "map_params", None))
    if (
        not isinstance(vertices, np.ndarray) or vertices.ndim != 2 or vertices.shape[1] != 3
        or vertices.dtype.kind not in "fiu" or not 3 <= len(vertices) <= 4_000_000
        or not isinstance(triangles, np.ndarray) or triangles.ndim != 2 or triangles.shape[1] != 3
        or triangles.dtype.kind not in "iu" or not 1 <= len(triangles) <= 4_000_000
        or triangles.min() < 0 or triangles.max() >= len(vertices)
        or params.shape != (3,) or params.dtype.kind not in "fiu"
        or not np.isfinite(params).all() or not 1 <= params[2] <= 1e6
        or np.max(np.abs(params)) > 1e8 or not np.isfinite(vertices).all()
        or vertices.min() < -1e8 or vertices.max() > 1e8
    ):
        raise ValueError("地形顶点、三角面或地图比例无效")
    center_east, center_north, side = map(float, params)
    meters = side / MAP_SIZE
    coordinates = np.empty((3, len(vertices)), dtype=np.float64)
    coordinates[0] = (vertices[:, 0] - center_east) / meters + MAP_SIZE / 2
    coordinates[1] = (center_north - vertices[:, 2]) / meters + MAP_SIZE / 2
    # 显示计算只使用高差，先去掉海拔常量，避免大坐标下的单精度消减误差。
    coordinates[2] = vertices[:, 1].astype(np.float64) - float(vertices[0, 1])
    if np.ptp(coordinates[2]) > side * 5:
        raise ValueError("地形高差超出显示范围")
    if not callable(getattr(mesh, "at_pixel", None)):
        raise ValueError("网格缺少真实高度查询接口")
    return coordinates, triangles, meters


def _rasterize(coordinates, triangles, stopped):
    """分批展开三角形包围盒，用重心坐标分别插值上下层。"""
    upper = np.full(_GRID * _GRID, -np.inf, np.float32)
    lower = np.full(_GRID * _GRID, np.inf, np.float32)
    east, south, altitude = coordinates
    east = east * _GRID_SCALE
    south = south * _GRID_SCALE
    work = 0
    for first in range(0, len(triangles), 16384):
        _check(stopped)
        origin, second, third = triangles[first:first + 16384].T
        left, top = east[origin], south[origin]
        along, down = east[second] - left, south[second] - top
        across, drop = east[third] - left, south[third] - top
        determinant = along * drop - across * down
        minimum = np.minimum
        maximum = np.maximum
        start_col = np.ceil(maximum(0, left + minimum(0, minimum(along, across))))
        start_row = np.ceil(maximum(0, top + minimum(0, minimum(down, drop))))
        end_col = np.floor(minimum(_GRID - 1, left + maximum(0, maximum(along, across))))
        end_row = np.floor(minimum(_GRID - 1, top + maximum(0, maximum(down, drop))))
        widths = maximum(0, end_col - start_col + 1).astype(np.int32)
        heights = maximum(0, end_row - start_row + 1).astype(np.int32)
        counts = np.where(np.abs(determinant) > 1e-12, widths * heights, 0)
        cumulative = np.cumsum(counts, dtype=np.int64)
        work += int(cumulative[-1])
        if work > 120_000_000:
            raise ValueError("地形重叠过多，无法安全栅格化")
        start_col = minimum(start_col, _GRID).astype(np.int32)
        start_row = minimum(start_row, _GRID).astype(np.int32)
        base = cumulative - counts
        for offset in range(0, int(cumulative[-1]), 160_000):
            _check(stopped)
            samples = np.arange(offset, min(offset + 160_000, cumulative[-1]))
            indices = np.searchsorted(cumulative, samples, side="right")
            rows, columns = np.divmod(samples - base[indices], widths[indices])
            columns += start_col[indices]
            rows += start_row[indices]
            horizontal = columns - left[indices]
            vertical = rows - top[indices]
            area = determinant[indices]
            weight_second = (horizontal * drop[indices] - vertical * across[indices]) / area
            weight_third = (vertical * along[indices] - horizontal * down[indices]) / area
            valid = (weight_second >= -1e-8) & (weight_third >= -1e-8)
            valid &= weight_second + weight_third <= 1 + 1e-8
            selected = indices[valid]
            floor = altitude[origin[selected]]
            interpolated = floor + (altitude[second[selected]] - floor) * weight_second[valid]
            interpolated += (altitude[third[selected]] - floor) * weight_third[valid]
            locations = (rows * _GRID + columns)[valid]
            elevations = interpolated.astype(np.float32)
            np.maximum.at(upper, locations, elevations)
            np.minimum.at(lower, locations, elevations)
    return upper.reshape(_GRID, _GRID), lower.reshape(_GRID, _GRID)


def _fill(surface, stopped):
    """按有效权重逐级收缩再展开。禁止用插值结果替代真实表面查询。"""
    valid = np.isfinite(surface)
    if not valid.any():
        raise ValueError("地图范围内没有可显示的地形面")
    surface[~valid] = 0
    levels = [(surface, valid.astype(np.float32))]
    while levels[-1][0].shape[0] > 1:
        _check(stopped)
        heights, weights = levels[-1]
        levels.append((cv2.pyrDown(heights), cv2.pyrDown(weights)))
    filled = levels[-1][0] / levels[-1][1]
    for heights, weights in reversed(levels[:-1]):
        _check(stopped)
        filled = cv2.pyrUp(filled)
        np.divide(heights, weights, out=filled, where=weights > 0.00001)
    # 抹平单格尖刺及接缝，同时保留大尺度山脊和陡崖。
    smoothed = cv2.medianBlur(filled, 5)
    return cv2.GaussianBlur(smoothed, (7, 7), 1.15), valid


def _broad(surface, sigma):
    smaller = cv2.pyrDown(cv2.pyrDown(surface))
    return cv2.pyrUp(cv2.pyrUp(cv2.GaussianBlur(smaller, (0, 0), sigma / 4)))


def _landscape(upper, lower, meters, stopped):
    """图标与纹理共用一张连续显示表面。悬空小平台不能向下拉成实心塔。"""
    surface, valid = _fill(upper, stopped)
    spacing = meters / _GRID_SCALE
    _check(stopped)
    # 多层相隔很远且上层孤立时，选与周边地形更连续的一层。
    anchor = _broad(surface, 27)
    detached = (surface - lower > 26 * spacing) & (surface - anchor > 19 * spacing)
    detached &= np.abs(lower - anchor) < np.abs(surface - anchor) + 8 * spacing
    surface[detached] = lower[detached]
    del anchor, detached
    _check(stopped)
    # 仅约束显示网格中的剧烈跳变，真实高程仍按原三角面逐点查询。
    shoulder = _broad(surface, 15)
    surface = shoulder + np.clip(surface - shoulder, -17 * spacing, 17 * spacing)
    return cv2.GaussianBlur(surface, (0, 0), 2.7), valid


def _illumination(surface, valid, meters, stopped):
    """西北斜光、地形投影、山脊高光及谷底环境遮蔽。128 表示原亮度。"""
    spacing = meters / _GRID_SCALE
    medium = cv2.GaussianBlur(surface, (0, 0), 3.6)
    _check(stopped)
    relief = cv2.addWeighted(surface, 0.55, medium, 0.45, 0)
    horizontal = cv2.Sobel(relief, cv2.CV_32F, 1, 0, scale=1 / (8 * spacing))
    vertical = cv2.Sobel(relief, cv2.CV_32F, 0, 1, scale=1 / (8 * spacing))
    length = cv2.sqrt(1 + horizontal * horizontal + vertical * vertical)
    diffuse = (0.72 + 0.52 * horizontal + 0.48 * vertical) / length
    del horizontal, vertical, length, relief
    _check(stopped)
    # 每次传播的距离翻倍，八次即可涵盖 255 个斜向网格。
    horizon = surface.copy()
    for distance in (1, 2, 4, 8, 16, 32, 64, 128):
        _check(stopped)
        target = horizon[distance:, distance:]
        np.maximum(target, horizon[:-distance, :-distance] - distance * spacing * 1.26, out=target)
    shadow = np.clip((horizon - surface) / (spacing * 8), 0, 1)
    shadow = cv2.GaussianBlur(shadow, (0, 0), 2.6)
    del horizon
    _check(stopped)
    broad = _broad(surface, 15)
    ridge = np.clip((surface - broad) / (spacing * 8), -1, 1)
    brightness = 132 + 53 * (diffuse - 0.72) + 15 * ridge - 21 * shadow
    brightness[~valid] -= 5
    return np.clip(brightness, 61, 169).astype(np.uint8)


def _height(surface, east, south):
    column, row = float(east) * _GRID_SCALE, float(south) * _GRID_SCALE
    left, top = min(_GRID - 2, int(column)), min(_GRID - 2, int(row))
    along, down = column - left, row - top
    upper = (1 - along) * float(surface[top, left]) + along * float(surface[top, left + 1])
    lower = (1 - along) * float(surface[top + 1, left]) + along * float(surface[top + 1, left + 1])
    return upper + (lower - upper) * down


@dataclass(frozen=True, slots=True)
class _View:
    east: float
    south: float
    zoom: float
    cosine: float
    sine: float
    tilt: float
    lift: float
    pivot: float
    width: int
    height: int
    columns: int
    rows: int

    @property
    def horizontal(self):
        return self.width / self.columns

    @property
    def vertical(self):
        return self.height / self.rows

    def bounds(self):
        # 以朝镜头为正深度。逐列裁剪地图边界，避免边界外出现复制地形。
        screen = (np.arange(self.columns, dtype=np.float32) + 0.5) * self.horizontal - 0.5
        lateral = (screen - self.width / 2) / self.zoom
        near = np.full(self.columns, MAP_SIZE * 2, np.float32)
        far = -near
        for base, direction in (
            (self.east + lateral * self.cosine, -self.sine),
            (self.south + lateral * self.sine, self.cosine),
        ):
            if abs(direction) < 1e-8:
                near[(base < 0) | (base >= MAP_SIZE)] = -MAP_SIZE * 3
                continue
            start = np.clip(-base / direction, -3 * MAP_SIZE, 3 * MAP_SIZE)
            end = np.clip((MAP_SIZE - base) / direction, -3 * MAP_SIZE, 3 * MAP_SIZE)
            np.minimum(near, np.maximum(start, end), out=near)
            np.maximum(far, np.minimum(start, end), out=far)
        return lateral, near, far


def _depth_strip(projected, first, last, rows, near, step):
    """每列从近到远找第一个越过屏幕行的线段，再在段内反算落点。"""
    columns, samples = projected.shape
    positions = np.arange(samples, dtype=np.int32)
    bins = np.ceil(projected)
    np.clip(bins, 0, rows, out=bins)
    bins = bins.astype(np.int32)
    if first.max() > 0:
        bins[positions < first[:, None]] = rows
    if last.min() < samples - 1:
        bins[positions > last[:, None]] = rows
    # 每个桶存最前的深度序号。前缀最小值使陡崖也能连续覆盖，不留拉丝孔洞。
    bins += np.arange(columns, dtype=np.int32)[:, None] * (rows + 1)
    front = np.full((columns, rows + 1), samples, np.int32)
    # 保持索引与写入值均为连续一维数组，避免 Windows 上的隐式广播问题。
    np.minimum.at(front.ravel(), bins.ravel(), np.tile(positions, columns))
    np.minimum.accumulate(front, axis=1, out=front)
    indices = np.ascontiguousarray(front[:, :rows])
    missing = (indices == samples) | (indices <= first[:, None])
    np.clip(indices, 1, samples - 1, out=indices)
    starts = np.arange(columns, dtype=np.int32)[:, None] * samples
    indices += starts
    above = np.take(projected, indices, mode="clip")
    indices -= 1
    below = np.take(projected, indices, mode="clip")
    fraction = np.arange(rows, dtype=np.float32) - above
    fraction /= np.maximum(below - above, 1e-6)
    fraction -= indices - starts + 1
    fraction *= step
    fraction += near
    fraction[missing] = _NO_DEPTH
    return fraction


def _visible_depth(view, surface, limits, stopped):
    lateral, front, back = view.bounds()
    vertical = view.zoom / view.vertical
    # 即使屏幕中心在山脚，高处也可能从画面下方进入视野。
    near = min(float(front.max()), (view.height / (2 * view.zoom)
               + (limits[1] - view.pivot) * view.lift) / view.tilt)
    far = max(float(back.min()), (-view.height / (2 * view.zoom)
              + (limits[0] - view.pivot) * view.lift) / view.tilt)
    spacing = max(0.8 / vertical, 0.54 / _GRID_SCALE, (near - far) / 4800)
    near += 2 * spacing
    samples = max(4, math.ceil((near - far) / spacing) + 3)
    step = np.arange(samples, dtype=np.float32)
    projected_base = ((near - step * spacing) * view.tilt + view.pivot * view.lift) * vertical
    projected_base += (view.height / 2 + 0.5) / view.vertical - 0.5
    depth = np.empty((view.columns, view.rows), np.float32)
    strip = max(32, 480_000 // max(samples, view.rows))
    for column in range(0, view.columns, strip):
        _check(stopped)
        stop = min(column + strip, view.columns)
        offset = lateral[column]
        shift = view.horizontal / view.zoom
        transform = np.array([
            [spacing * view.sine, shift * view.cosine,
             view.east + offset * view.cosine - near * view.sine],
            [-spacing * view.cosine, shift * view.sine,
             view.south + offset * view.sine + near * view.cosine],
        ], dtype=np.float64) * _GRID_SCALE
        projected = cv2.warpAffine(
            surface, transform, (samples, stop - column), flags=cv2.WARP_INVERSE_MAP | cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_REPLICATE,
        )
        projected *= -view.lift * vertical
        projected += projected_base
        first = np.floor((near - front[column:stop]) / spacing).astype(np.int32)
        last = np.ceil((near - back[column:stop]) / spacing).astype(np.int32)
        depth[column:stop] = _depth_strip(projected, first, last, view.rows, near, spacing)
    return np.ascontiguousarray(depth.T), lateral


def _background(view, start, end):
    top = np.array((86, 72, 53), np.float32)
    bottom = np.array((40, 31, 23), np.float32)
    fade = np.arange(start, end, dtype=np.float32)[:, None] / view.rows
    sky = top + (bottom - top) * fade
    return np.broadcast_to(sky.astype(np.uint8)[:, None, :], (end - start, view.columns, 3)).copy()


def _paint_strip(view, depth, lateral, texture, lighting, start, stopped):
    horizontal = view.east + lateral * view.cosine - depth * view.sine
    vertical = view.south + lateral * view.sine + depth * view.cosine
    missing = (depth == _NO_DEPTH) | (horizontal < 0) | (horizontal >= MAP_SIZE)
    missing |= (vertical < 0) | (vertical >= MAP_SIZE)
    background = missing.any()
    if background:
        depth[missing] = _NO_DEPTH
        horizontal[missing] = 0
        vertical[missing] = 0
    _check(stopped)
    horizontal *= _GRID_SCALE
    vertical *= _GRID_SCALE
    shade = cv2.remap(lighting, horizontal, vertical,
                      cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    scale = texture.shape[0] / (_GRID - 1)
    horizontal *= scale
    vertical *= scale
    colored = cv2.remap(texture, horizontal, vertical,
                        cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    del horizontal, vertical
    _check(stopped)
    haze = depth * (-view.zoom * view.tilt / view.height)
    haze += 0.45
    np.clip(haze, 0, 1, out=haze)
    haze *= haze
    haze *= 0.21
    gain = cv2.multiply(1 - haze, shade, scale=1 / 128, dtype=cv2.CV_32F)
    cool = cv2.subtract(123, shade).astype(np.float32)
    channels = cv2.split(colored)
    lit = np.empty_like(gain)
    for channel, tint, shadow in zip(channels, (225, 216, 187), (0.32, 0.17, 0.04)):
        cv2.multiply(gain, channel, dst=lit, dtype=cv2.CV_32F)
        cv2.scaleAdd(haze, tint, lit, dst=lit)
        cv2.scaleAdd(cool, shadow, lit, dst=lit)
        cv2.convertScaleAbs(lit, dst=channel)
    image = cv2.merge(channels)
    if background:
        sky = _background(view, start, start + depth.shape[0])
        cv2.copyTo(sky, missing.view(np.uint8), image)
    return image


def _map_edge(view, depth, image, floor, stopped):
    """为全景边缘绘制岩层断面。只改变背景颜色，侧壁和投影均不可拾取。"""
    if not (depth[-1] == _NO_DEPTH).any():
        return
    lateral, near, far = view.bounds()
    bottom = ((near * view.tilt + (view.pivot - floor) * view.lift) * view.zoom
              + view.height / 2 + 0.5) / view.vertical - 0.5
    occupied = depth != _NO_DEPTH
    selected = (near > far) & occupied.any(axis=0) & ~occupied[-1]
    if not selected.any():
        return
    columns = np.flatnonzero(selected)
    left = view.east + lateral * view.cosine - near * view.sine
    side = (left < 1) | (left > MAP_SIZE - 1)
    shade = np.where(side, 1 + 0.17 * np.sign(view.sine), 1 - 0.17 * np.sign(view.cosine))
    strip = max(16, 160_000 // view.rows)
    for offset in range(0, len(columns), strip):
        _check(stopped)
        section = columns[offset:offset + strip]
        start = view.rows - occupied[::-1, section].argmax(axis=0)
        end = np.maximum(start, bottom[section])
        _edge_strip(view, image, section, start, end, shade)


def _edge_strip(view, image, columns, start, end, shade):
    length = np.minimum(view.rows - start, np.ceil(end - start + 18).astype(np.int32))
    column_index = np.repeat(np.arange(len(columns)), length)
    along = np.arange(column_index.size) - np.repeat(np.cumsum(length) - length, length)
    rows = start[column_index] + along
    screen_columns = columns[column_index]
    above = end[column_index] - rows
    exposed = above >= 0
    # 冷色岩层随高度渐变，细亮边压住底图切口。
    thickness = np.maximum(1, end - start)
    gradient = 1 - 0.49 * along / thickness[column_index]
    band = np.mod(above, max(5, 28 * view.zoom * view.lift / view.vertical))
    strength = gradient * shade[screen_columns] + 0.1 * (band < 1) + 0.31 * (along == 0)
    cast = np.clip(1 + above / 18, 0, 1)
    for channel, tone in enumerate((88, 78, 60)):
        sky = image[rows, screen_columns, channel]
        image[rows, screen_columns, channel] = np.where(
            exposed, strength * tone, sky * (1 - 0.32 * cast * cast)
        ).astype(np.uint8)


def _paint(view, depth, lateral, texture, lighting, floor, stopped):
    image = np.empty((view.rows, view.columns, 3), np.uint8)
    strip = max(32, 390_000 // view.columns)
    for start in range(0, view.rows, strip):
        _check(stopped)
        image[start:start + strip] = _paint_strip(
            view, depth[start:start + strip], lateral, texture, lighting, start, stopped
        )
    _check(stopped)
    _map_edge(view, depth, image, floor, stopped)
    if (view.rows, view.columns) != (view.height, view.width):
        image = cv2.resize(image, (view.width, view.height), interpolation=cv2.INTER_LINEAR)
    return image


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class Rendered:
    """一次渲染的快照。投影及拾取包括补面，只供显示；高度只查真实三角形。"""

    image: np.ndarray
    _view: _View
    _depth: np.ndarray
    _relief: Relief

    def levels(self, x, y) -> tuple[float, ...]:
        """由低到高返回真实表面高度（米）；越界或缺面时返回空元组。"""
        if not _inside(x, y):
            return ()
        return self._relief._levels(float(x), float(y))

    def elevation(self, x, y) -> float | None:
        """最高真实表面高度（米）。多层不推断角色所在层，缺面返回 None。"""
        levels = self.levels(x, y)
        return levels[-1] if levels else None

    def _depth_at(self, screen_x, screen_y):
        view = self._view
        column = min(view.columns - 1, max(0, (screen_x + 0.5) / view.horizontal - 0.5))
        row = min(view.rows - 1, max(0, (screen_y + 0.5) / view.vertical - 0.5))
        left, top = int(column), int(row)
        right, bottom = min(view.columns - 1, left + 1), min(view.rows - 1, top + 1)
        along, down = column - left, row - top
        nearest = float(self._depth[round(row), round(column)])
        if nearest == _NO_DEPTH:
            return None
        upper_left = float(self._depth[top, left])
        upper_right = float(self._depth[top, right])
        lower_left = float(self._depth[bottom, left])
        lower_right = float(self._depth[bottom, right])
        if max(upper_left, upper_right, lower_left, lower_right) - min(
            upper_left, upper_right, lower_left, lower_right
        ) > 8 * view.vertical / (view.zoom * view.tilt):
            return nearest
        upper = upper_left + (upper_right - upper_left) * along
        lower = lower_left + (lower_right - lower_left) * along
        return upper + (lower - upper) * down

    def project(self, x, y) -> tuple[float, float] | None:
        """地图像素投影到原画布。超出画布、底图或被前景遮挡时返回 None。"""
        if not _inside(x, y):
            return None
        view = self._view
        delta_east, delta_south = float(x) - view.east, float(y) - view.south
        lateral = delta_east * view.cosine + delta_south * view.sine
        screen_x = view.width / 2 + lateral * view.zoom
        if not 0 <= screen_x < view.width:
            return None
        depth = delta_south * view.cosine - delta_east * view.sine
        altitude = _height(self._relief._surface, x, y)
        screen_y = view.height / 2 + (depth * view.tilt - (altitude - view.pivot) * view.lift) * view.zoom
        if not 0 <= screen_y < view.height:
            return None
        visible = self._depth_at(screen_x, screen_y)
        # 深度双向核对，山脊轮廓外的像素不能把前景标记投到远处地面上。
        tolerance = max(1.5, 1.25 * view.vertical / (view.zoom * view.tilt))
        if visible is None or abs(visible - depth) > tolerance:
            return None
        return screen_x, screen_y

    def pick(self, sx, sy) -> tuple[float, float] | None:
        """原画布坐标反查最前方可见的地图像素。背景和越界返回 None。"""
        view = self._view
        if not _number(sx) or not _number(sy) or not 0 <= sx < view.width or not 0 <= sy < view.height:
            return None
        depth = self._depth_at(float(sx), float(sy))
        if depth is None:
            return None
        lateral = (float(sx) - view.width / 2) / view.zoom
        base_east = view.east + lateral * view.cosine
        base_south = view.south + lateral * view.sine
        east = base_east - depth * view.sine
        south = base_south + depth * view.cosine
        if not _inside(east, south):
            return None

        # 鼠标落在两个采样点之间时，在可见层附近迭代消除回投误差。
        # 限制修正范围，不能沿视线越过遮挡跳到远处另一层。
        surface = self._relief._surface
        goal = (float(sy) - view.height / 2) / view.zoom
        radius = max(3, 2 * view.vertical / (view.zoom * view.tilt))
        initial = depth
        height = _height(surface, east, south)
        error = depth * view.tilt - (height - view.pivot) * view.lift - goal
        for iteration in range(4):
            if abs(error) * view.zoom < 0.015:
                break
            delta = 1 if error < 0 else -1
            other_east = east - delta * view.sine
            other_south = south + delta * view.cosine
            if not _inside(other_east, other_south):
                break
            other = _height(surface, other_east, other_south)
            derivative = view.tilt - (other - height) * view.lift / delta
            if derivative < 0.02:
                break
            candidate = depth - error / derivative
            if abs(candidate - initial) > radius:
                break
            other_east = base_east - candidate * view.sine
            other_south = base_south + candidate * view.cosine
            if not _inside(other_east, other_south):
                break
            other = _height(surface, other_east, other_south)
            residual = candidate * view.tilt - (other - view.pivot) * view.lift - goal
            if abs(residual) >= abs(error):
                break
            depth, height, error = candidate, other, residual
            east, south = other_east, other_south
        if abs(error) * view.zoom > view.vertical or self.project(east, south) is None:
            return None
        return east, south


class Relief:
    """一次构建，多次旋转、缩放。调用方在同一工作线程串行渲染即可。"""

    def __init__(self, mesh, surface, lighting, meters):
        self._mesh = mesh
        self._surface = surface
        self._lighting = lighting
        self._meters = meters
        self._limits = float(surface.min()), float(surface.max())
        self._cache = (None, {})

    @classmethod
    def from_mesh(cls, mesh, stopped=lambda: False) -> Relief:
        """从已加载的 Surface 建立可复用高度和光照缓存，不访问文件。"""
        _check(stopped)
        coordinates, triangles, meters = _mesh_arrays(mesh)
        _check(stopped)
        upper, lower = _rasterize(coordinates, triangles, stopped)
        surface, valid = _landscape(upper, lower, meters, stopped)
        del coordinates, upper, lower
        lighting = _illumination(surface, valid, meters, stopped)
        _check(stopped)
        return cls(mesh, surface, lighting, meters)

    def _levels(self, east, south):
        return tuple(self._mesh.at_pixel(east, south))

    def _texture(self, texture, scale, stopped):
        # 换图时原子替换整个缓存，仍在退出的旧任务只能更新它自己的缩小层。
        reference, reduced = self._cache
        if reference is None or reference() is not texture:
            reduced = {}
            self._cache = (weakref.ref(texture), reduced)
        target = MAP_SIZE * scale
        while texture.shape[0] > max(512, 1.8 * target):
            _check(stopped)
            side = texture.shape[0] // 2
            if side not in reduced:
                reduced[side] = cv2.resize(texture, (side, side), interpolation=cv2.INTER_AREA)
            texture = reduced[side]
        return texture

    def render(self, texture, center, zoom, yaw, pitch, size, *, stopped=lambda: False, quality=1.) -> Rendered:
        """生成原尺寸 BGR 图和投影快照。quality 为内部采样比例，允许 0.5 至 1。

        zoom 是每地图像素对应的画布像素。yaw 正北为零，pitch 为下俯角。
        真实高度按米制比例转为地图像素后仅显示时乘 VERTICAL_SCALE。
        """
        _check(stopped)
        if (not isinstance(texture, np.ndarray) or texture.dtype != np.uint8
                or texture.shape not in ((1024, 1024, 3), (4096, 4096, 3))):
            raise ValueError("底图必须是 1024 或 4096 像素的正方形 BGR 彩图")
        if not isinstance(center, (tuple, list)) or len(center) != 2 or not _inside(*center):
            raise ValueError("地图中心超出范围")
        if (not all(_number(value) for value in (zoom, yaw, pitch, quality))
                or not 0.0625 <= zoom <= 2 or not 25 <= pitch <= 80 or not 0.5 <= quality <= 1):
            raise ValueError("地图缩放、角度或画质参数无效")
        if (not isinstance(size, (tuple, list)) or len(size) != 2
                or any(type(value) is not int or not 1 <= value <= 8192 for value in size)
                or size[0] * size[1] > 16_777_216):
            raise ValueError("画布尺寸无效或过大")
        width, height = size
        east, south = map(float, center)
        direction = math.radians(float(yaw) % 360)
        angle = math.radians(float(pitch))
        view = _View(
            east, south, float(zoom), math.cos(direction), math.sin(direction),
            math.sin(angle), math.cos(angle) * VERTICAL_SCALE / self._meters,
            _height(self._surface, east, south), width, height,
            max(1, round(width * quality)), max(1, round(height * quality)),
        )
        reduced = self._texture(texture, view.zoom / view.horizontal, stopped)
        depth, lateral = _visible_depth(view, self._surface, self._limits, stopped)
        floor = self._limits[0] - 72 * self._meters
        image = _paint(view, depth, lateral, reduced, self._lighting, floor, stopped)
        _check(stopped)
        return Rendered(image, view, depth, self)
