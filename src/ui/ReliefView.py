"""主地图的只读立体视图。后台只处理数组，Qt 画面和地图服务只在界面线程访问。"""
from __future__ import annotations

from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import math
import threading
import time

import cv2
import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QPushButton, QWidget

from src.kibo.kibo_marks import is_confirmed, is_over
from src.kibo.map_service import NOTICE_SECONDS
from src.kibo.mesh_sketch import drafts
from src.kibo.patrol import DATA, PROJECTIONS, REGIONS, VERSION
from src.kibo.patrol_mesh.apc_local import FILES
from src.kibo.patrol_mesh.terrain import Surface
from src.kibo.relief import MAP_SIZE, VERTICAL_SCALE, Relief, Rendered
from src.ui.swept_layer import FADED, spot


PITCH = 44.
DARK = QColor(12, 28, 43, 216)
WHITE = QColor("#fcfffe")
MINT = QColor("#8FF3D5")


def _walk_labels(first, second, bounds):
    """只分开文字。端点的像素坐标保持原样，遮挡处不补画。"""
    if first is None or second is None or math.dist(first, second) >= 42.:
        return first, second
    inner = bounds.adjusted(14, 14, -14, -14)
    def choices(point, other):
        angle = math.atan2(point[1]-other[1], point[0]-other[0])
        for turn in (0, 45, -45, 90, -90, 120, -120, 135, -135, 150, -150, 180):
            direction = angle + math.radians(turn)
            xy = point[0]+23.*math.cos(direction), point[1]+23.*math.sin(direction)
            if inner.contains(QPointF(*xy)) and math.dist(xy, other) >= 17.:
                yield xy
    for a in choices(first, second):
        for b in choices(second, first):
            if math.dist(a, b) >= 26.:
                return a, b
    # 极窄窗口的角落只能绘制真实位置，避免两字叠在一起。
    return None, None


def draw_walk_stops(painter, bounds, first, second):
    labels = _walk_labels(first, second, QRectF(bounds))
    for point, label, text, color in zip((first, second), labels, ("起", "折"), ("#147363", "#AA4723")):
        if point is None:
            continue
        anchor = QPointF(*point)
        if label != point:
            if label is not None:
                painter.setPen(QPen(WHITE, 1.5))
                painter.drawLine(anchor, QPointF(*label))
            painter.setPen(QPen(WHITE, 1.2))
            painter.setBrush(QColor(color))
            painter.drawEllipse(anchor, 4., 4.)
        if label is not None:
            painter.setPen(QPen(WHITE, 1.5))
            painter.setBrush(QColor(color))
            painter.drawEllipse(QPointF(*label), 11., 11.)
            painter.drawText(QRectF(label[0]-11, label[1]-11, 22, 22), Qt.AlignCenter, text)


def _clamp(point):
    return tuple(max(0., min(MAP_SIZE - .001, float(value))) for value in point)


def _pan(center, delta, zoom, yaw, pitch):
    lateral = delta.x() / zoom
    depth = delta.y() / (zoom * math.sin(math.radians(pitch)))
    cosine, sine = math.cos(math.radians(yaw)), math.sin(math.radians(yaw))
    return _clamp((center[0] - lateral*cosine + depth*sine, center[1] - lateral*sine - depth*cosine))


def _load(region, stopped, root=DATA):
    filename = region + ".npz"
    raw = (root / "terrain_local" / VERSION / filename).read_bytes()
    if stopped():
        raise CancelledError()
    if sha256(raw).hexdigest() != FILES[region][filename]:
        raise ValueError("网格校验失败")
    mesh = Surface(BytesIO(raw))
    if mesh.region != region or mesh.version != VERSION or tuple(mesh.map_params) != PROJECTIONS[region]:
        raise ValueError("地图与网格不匹配")
    return Relief.from_mesh(mesh, stopped)


def _public_texture(region, stopped, root=DATA.parent / "apmap" / "maps"):
    """公开示例在无定位服务时只读随包地图。后台拼图，不启动定位或写入缓存。"""
    from bsm.mapdata import read_tile
    if region not in PROJECTIONS:
        raise ValueError("此区域没有公开地形")
    image = np.empty((4096, 4096, 3), np.uint8)
    for row in range(32):
        for col in range(32):
            if stopped():
                raise CancelledError()
            tile = read_tile(root / "tiles" / region / f"{col-16}_{row-16}.png")
            if tile is None:
                raise OSError("公开底图缺少瓦片")
            image[row*128:(row+1)*128, col*128:(col+1)*128] = cv2.resize(
                tile, (128, 128), interpolation=cv2.INTER_AREA)
    return image


@dataclass(eq=False)
class PublicAtlas:
    """平面与立体仅共用内存中的公开底图，不装入定位器。"""
    region: str
    display: dict

    @classmethod
    def read(cls, region, stopped):
        image = _public_texture(region, stopped)
        if stopped():
            raise CancelledError()
        return cls(region, {2: image, 8: cv2.resize(image, (1024, 1024), interpolation=cv2.INTER_AREA)})


@dataclass(frozen=True)
class Camera:
    center: tuple
    zoom: float
    yaw: float
    pitch: float
    size: tuple


class _Layer:
    """换图时废弃整个实例。首次建模与转动无关，建模期间只保留最后一次视角。"""
    def __init__(self, region, texture):
        self.region = region
        self.texture = texture
        self.surface = None
        self.cancel = threading.Event()

    def render(self, view, quality, superseded):
        stopped = self.cancel.is_set
        if self.surface is None:
            self.surface = _load(self.region, stopped)
        if stopped() or superseded.is_set():
            raise CancelledError()
        return self.surface.render(
            self.texture, view.center, view.zoom, view.yaw, view.pitch, view.size,
            quality=quality, stopped=lambda: stopped() or superseded.is_set(),
        )


def _display_levels(levels):
    """同层三角形接缝可能相差几毫米。与组内首个高度比较，避免链式合并。"""
    distinct = []
    for level in levels:
        if not distinct or level > distinct[-1] + .005:
            distinct.append(level)
    return distinct


def _clip_segment(view, limits, a, b):
    """在镜头的横向、纵深坐标裁剪。高地能从画面下方进入，低地反之。"""
    x, y = a
    dx, dy = b[0] - x, b[1] - y
    # 右、下边界不属于底图或画布，向内收极小量以保留边缘处的有效投影。
    bounds = [(x, dx, 0., MAP_SIZE - 1e-7), (y, dy, 0., MAP_SIZE - 1e-7)]
    if view is not None:
        east, south = x - view.east, y - view.south
        c, s = view.cosine, view.sine
        half = view.width / (2 * view.zoom)
        bounds.append((east*c + south*s, dx*c + dy*s, -half, half - 1e-7))
        if limits is not None:
            half = view.height / (2 * view.zoom)
            far = ((limits[0] - view.pivot) * view.lift - half) / view.tilt
            near = ((limits[1] - view.pivot) * view.lift + half) / view.tilt
            bounds.append((south*c - east*s, dy*c - dx*s, far, near - 1e-7))
    first, last = 0., 1.
    for base, delta, low, high in bounds:
        if not delta:
            if not low <= base <= high:
                return None
            continue
        enter, leave = (low-base)/delta, (high-base)/delta
        if delta < 0:
            enter, leave = leave, enter
        first, last = max(first, enter), min(last, leave)
        if first >= last:
            return None
    start = a if first == 0. else (x+first*dx, y+first*dy)
    end = b if last == 1. else (x+last*dx, y+last*dy)
    return start, end


def _covered_segments(mesh, segments, stopped):
    """逐块把线段裁到原始导航三角面并合并重叠区间。缺口即使比采样步长窄也断线。"""
    width, height, sx, sz = mesh.grid
    cx, cz, side = mesh.map_params
    scale = side / MAP_SIZE
    # 斜线先按分块边长切短，避免一次展开整个包围盒内的三角面。
    stride = min(sx, sz) / scale
    # 高密度分块时同时约束每批的分块数，保证长对角线不延误视角切换。
    batch = max(1, min(256, int(8192*stride/(MAP_SIZE*math.sqrt(2)))))
    for offset in range(0, len(segments), batch):
        if stopped():
            raise CancelledError()
        group = segments[offset:offset+batch]
        xy = np.array([(a, b) for _, a, b in group], dtype=np.float64)
        delta = xy[:, 1] - xy[:, 0]
        parts = np.maximum(1, np.ceil(np.hypot(*delta.T) / stride).astype(int))
        line = np.repeat(np.arange(len(group)), parts)
        t = (np.arange(len(line)) - np.repeat(np.cumsum(parts)-parts, parts)) / parts[line]
        world = np.zeros((len(group), 2, 3))
        world[:, :, 0] = cx + (xy[:, :, 0]-MAP_SIZE/2)*scale
        world[:, :, 2] = cz - (xy[:, :, 1]-MAP_SIZE/2)*scale
        local = ((world-mesh.origin) @ mesh.rot)[:, :, (0, 2)]
        change = local[line, 1] - local[line, 0]
        sample = local[line, 0] + change*t[:, None]
        ends = sample + change/parts[line, None]
        # 与 Surface.hits 相同，块边缘两侧各留 2 毫米。
        low = np.floor((np.minimum(sample, ends) - .002) / (sx, sz)).astype(int)
        high = np.floor((np.maximum(sample, ends) + .002) / (sx, sz)).astype(int)
        pairs = set()
        for index, (i, j), (u, v) in zip(line.tolist(), low.tolist(), high.tolist()):
            for row in range(max(0, j), min(int(height), v+1)):
                for col in range(max(0, i), min(int(width), u+1)):
                    pairs.add((index, row*int(width)+col))
        if not pairs:
            continue
        indices, cells = np.array(sorted(pairs)).T
        starts = mesh.first[cells]
        counts = mesh.first[cells+1] - starts
        cumulative = counts.cumsum()
        origin = world[:, 0, (0, 2)]
        vector = delta * (scale, -scale)
        spans = [[] for _ in group]
        for start in range(0, int(cumulative[-1]), 32768):
            if stopped():
                raise CancelledError()
            rows = np.arange(start, min(start+32768, cumulative[-1]))
            at = np.searchsorted(cumulative, rows, side="right")
            tri = starts[at] + rows - (cumulative-counts)[at]
            which = indices[at]
            for k, lo, hi in _intersections(mesh.vertices[mesh.triangles[tri]], origin[which],
                                             vector[which], which):
                spans[k].append((lo, hi))
        for (index, a, b), ranges in zip(group, spans):
            if not ranges:
                continue
            merged = []
            for lo, hi in sorted(ranges):
                if merged and lo <= merged[-1][1] + 1e-10:
                    merged[-1] = merged[-1][0], max(merged[-1][1], hi)
                else:
                    merged.append((lo, hi))
            for lo, hi in merged:
                start = a if lo == 0 else (a[0]+(b[0]-a[0])*lo, a[1]+(b[1]-a[1])*lo)
                end = b if hi == 1 else (a[0]+(b[0]-a[0])*hi, a[1]+(b[1]-a[1])*hi)
                yield index, start, end


def _intersections(triangles, origins, vectors, indices):
    """重心坐标随线段参数线性变化，三个坐标皆非负的区间即为交集。"""
    a, b, c = triangles[:, :, (0, 2)].transpose(1, 0, 2)
    ux, uz = (b-a).T
    vx, vz = (c-a).T
    det = ux*vz - uz*vx
    valid = np.abs(det) > 1e-10
    det[~valid] = 1.
    x, z = (origins-a).T
    dx, dz = vectors.T
    s, ds = (x*vz-z*vx)/det, (dx*vz-dz*vx)/det
    t, dt = (z*ux-x*uz)/det, (dz*ux-dx*uz)/det
    lo, hi = np.zeros(len(a)), np.ones(len(a))
    for base, slope in ((s, ds), (t, dt), (1-s-t, -ds-dt)):
        valid &= (slope != 0) | (base >= -1e-8)
        edge = np.divide(-1e-8-base, slope, where=slope != 0, out=np.zeros_like(slope))
        np.maximum(lo, edge, out=lo, where=slope > 0)
        np.minimum(hi, edge, out=hi, where=slope < 0)
    valid &= lo < hi
    return zip(indices[valid].tolist(), lo[valid].tolist(), hi[valid].tolist())


def _interpolate(data, x, y, depth_jump=None):
    """与 Rendered 的高度、深度插值一致。山脊两侧深度突变时只用最近像素。"""
    height, width = data.shape
    x, y = np.clip(x, 0, width-1), np.clip(y, 0, height-1)
    left, top = x.astype(int), y.astype(int)
    right, bottom = np.minimum(left+1, width-1), np.minimum(top+1, height-1)
    a, b = data[top, left].astype(float), data[top, right].astype(float)
    c, d = data[bottom, left].astype(float), data[bottom, right].astype(float)
    u, v = x-left, y-top
    if depth_jump is None:
        upper, lower = (1-u)*a + u*b, (1-u)*c + u*d
        return upper + (lower-upper)*v
    upper, lower = a + (b-a)*u, c + (d-c)*u
    edge = np.maximum(np.maximum(a, b), np.maximum(c, d)) - np.minimum(np.minimum(a, b), np.minimum(c, d))
    nearest = data[np.rint(y).astype(int), np.rint(x).astype(int)]
    return np.where(edge > depth_jump, nearest, upper + (lower-upper)*v)


def _screen_samples(frame, xy):
    """按 Rendered.project 的双向深度容差批量投影，坐标始终用原画布尺寸。"""
    view = frame._view
    x, y = xy.T
    east, south = x-view.east, y-view.south
    sx = view.width/2 + (east*view.cosine + south*view.sine)*view.zoom
    depth = south*view.cosine - east*view.sine
    surface = frame._relief._surface
    scale = (surface.shape[0]-1)/MAP_SIZE
    altitude = _interpolate(surface, x*scale, y*scale)
    sy = view.height/2 + (depth*view.tilt - (altitude-view.pivot)*view.lift)*view.zoom
    visible = (x >= 0) & (x < MAP_SIZE) & (y >= 0) & (y < MAP_SIZE)
    visible &= (sx >= 0) & (sx < view.width) & (sy >= 0) & (sy < view.height)
    unit = view.vertical / (view.zoom*view.tilt)
    front = _interpolate(frame._depth, (sx+.5)/view.horizontal-.5, (sy+.5)/view.vertical-.5, 8*unit)
    visible &= np.abs(front-depth) <= max(1.5, 1.25*unit)
    return np.column_stack((sx, sy)), visible


def _samples(result, segments, zoom, stopped):
    """限制每批临时数组大小，不给整条路线设采样上限。"""
    starts, ends, counts = [], [], []
    total = 0
    for _, start, end in segments:
        if stopped():
            raise CancelledError()
        # 采样间距至多为 1 个画布像素，远景至多为 8 个地图像素。
        count = 1 + max(1, math.ceil(math.dist(start, end)*max(zoom, 1/8)))
        starts.append(start)
        ends.append(end)
        counts.append(count)
        total += count
        if total >= 8192:
            yield from _sample_batch(result, starts, ends, counts, stopped)
            starts, ends, counts = [], [], []
            total = 0
    if counts:
        yield from _sample_batch(result, starts, ends, counts, stopped)


def _sample_batch(result, starts, ends, counts, stopped):
    counts = np.asarray(counts)
    first = counts.cumsum()-counts
    line = np.repeat(np.arange(len(counts)), counts)
    a, b = np.asarray(starts, float), np.asarray(ends, float)
    t = (np.arange(len(line))-first[line])/(counts[line]-1)
    xy = a[line]+(b[line]-a[line])*t[:, None]
    xy[first+counts-1] = b
    if isinstance(result, Rendered):
        screen, valid = _screen_samples(result, xy)
        # 在陡坡和遮挡轮廓细分。相邻航段或缺面两侧之间绝不插值。
        jump = np.abs(np.diff(screen[:, 1]))
        divisions = np.clip(np.ceil(jump/3), 1, 16).astype(int)
        np.maximum(divisions, 4, out=divisions, where=valid[1:] != valid[:-1])
        divisions[line[1:] != line[:-1]] = 1
        if np.any(divisions > 1):
            slot = np.repeat(np.arange(len(divisions)), divisions)
            fraction = (np.arange(len(slot))-(divisions.cumsum()-divisions)[slot])/divisions[slot]
            fine = xy[slot]+(xy[slot+1]-xy[slot])*fraction[:, None]
            xy = np.vstack((fine, xy[-1]))
            line = np.r_[line[slot], line[-1]]
            screen, valid = _screen_samples(result, xy)
    else:
        # 只提供逐点接口的显示帧。
        screen, valid = np.zeros_like(xy), np.zeros(len(xy), bool)
        levels = getattr(result, "levels", None)
        for i, (x, y) in enumerate(xy.tolist()):
            if stopped():
                raise CancelledError()
            point = result.project(x, y)
            if point is not None and (levels is None or levels(x, y)):
                screen[i], valid[i] = point, True
    if isinstance(result, Rendered) and type(result._relief._mesh) is not Surface:
        for i in np.flatnonzero(valid):
            if stopped():
                raise CancelledError()
            valid[i] = bool(result.levels(*xy[i]))
    joined = valid[:-1] & valid[1:] & (line[1:] == line[:-1])
    joined &= np.hypot(*np.diff(screen, axis=0).T) <= 32.
    bounds = np.flatnonzero(np.diff(np.r_[False, joined, False]))
    for begin, end in bounds.reshape(-1, 2):
        if stopped():
            raise CancelledError()
        run = screen[begin:end+1]
        # 先断开不可见部分，再只简化同一可见区间内的亚像素偏差。
        if len(run) > 8:
            reduced = cv2.approxPolyDP(run.astype(np.float32), .20, False).reshape(-1, 2)
            if len(reduced) >= 2:
                run = reduced.astype(float)
                run[0], run[-1] = screen[begin], screen[end]
        yield run


def _clipped_segments(points, first, last, view, limits, stopped):
    # 同色往返的重合段只画一次，保留最后一次出现的方向和末点。
    seen = set()
    segments = []
    for index in range(last, first, -1):
        if stopped():
            raise CancelledError()
        try:
            x, y = points[index-1]
            u, v = points[index]
            if not all(-1e9 < value < 1e9 for value in (x, y, u, v)):
                continue
            a, b = (float(x), float(y)), (float(u), float(v))
        except (TypeError, ValueError):
            continue
        if a == b or (a, b) in seen or (b, a) in seen:
            continue
        seen.add((a, b))
        clipped = _clip_segment(view, limits, a, b)
        if clipped is not None:
            segments.append((index, *clipped))

    segments.reverse()
    return segments


def _visible_runs(result, points, zoom, stopped):
    """只采样与当前视口相交的段。补面可显示底图，但不能补画经过缺面的路线。"""
    view = getattr(result, "_view", None)
    limits = getattr(getattr(result, "_relief", None), "_limits", None)
    zoom = view.zoom if view is not None else zoom
    mesh = result._relief._mesh if isinstance(result, Rendered) else None
    for first in range(0, len(points)-1, 4096):
        segments = _clipped_segments(points, first, min(first+4096, len(points)-1), view, limits, stopped)
        if type(mesh) is Surface:
            segments = _covered_segments(mesh, segments, stopped)
        yield from _samples(result, segments, zoom, stopped)


def _projected_path(result, points, zoom):
    path = QPainterPath()
    for run in _visible_runs(result, points, zoom, lambda: False):
        first = QPointF(*run[0])
        if path.isEmpty() or path.currentPosition() != first:
            path.moveTo(first)
        for x, y in run[1:].tolist():
            path.lineTo(x, y)
    return path


def _trim_cap(run):
    """扣除抗锯齿圆头所占的约 3 像素。只缩短断口这一侧，短段至少保留一半。"""
    distances = np.hypot(*np.diff(run, axis=0).T).cumsum()
    trim = min(3.5, distances[-1]/2)
    if not trim:
        return run
    i = int(distances.searchsorted(trim, side="right"))
    length = distances[i] - (distances[i-1] if i else 0.)
    result = run[i:].copy()
    result[0] = run[i+1] + (run[i]-run[i+1]) * ((distances[i]-trim)/length)
    return result


def _strokes(runs):
    """相邻可见段之间的小缺口容易被两侧圆头盖住，起终点和连续折角保持原位。"""
    previous = None
    for run in runs:
        if previous is not None:
            gap = math.dist(previous[-1], run[0])
            if 1e-7 < gap < 7:
                previous = _trim_cap(previous[::-1])[::-1]
                run = _trim_cap(run)
            yield previous
        previous = run
    if previous is not None:
        yield previous


def _path_pixels(view, content, cancel):
    """独立的预乘 RGBA 图层。按 1/16 像素描边，不让超长折线占用 Qt 绘制线程。"""
    frame, paths = content
    width, height = view.size
    if cancel.is_set():
        raise CancelledError()
    pixels = np.zeros((height, width, 4), np.uint8)
    def paint(runs, color):
        for shade, thickness in (("#203147", 3), (color, 2)):
            rgba = (*bytes.fromhex(shade[1:]), 255)
            for first in range(0, len(runs), 32):
                if cancel.is_set():
                    raise CancelledError()
                cv2.polylines(pixels, runs[first:first+32], False, rgba, thickness, cv2.LINE_AA, 4)

    for points, color in paths:
        runs = []
        size = 0
        for run in _strokes(_visible_runs(frame, points, view.zoom, cancel.is_set)):
            runs.append(np.rint((run-.5)*16).astype(np.int32))
            size += len(run)
            # 异常密集的输入分批描边，限制驻留内存，继续处理后续所有段。
            if size >= 128_000 or len(runs) >= 8192:
                paint(runs, color)
                runs, size = [], 0
        if runs:
            paint(runs, color)
    return pixels


class ReliefView(QWidget):
    """只读显示地形与同区域标志。所有鼠标事件在此结束，不能触发平面删点。"""

    def __init__(self, canvas):
        super().__init__(canvas)
        self.canvas = canvas
        self.yaw, self.pitch = 0., PITCH
        self._drag = None
        self._hover = None
        self._hover_text = ""
        self._quality_after = 0.
        self._layer = None
        self._pending = None
        self._snapshot = None
        self._failed = False
        self._view = None
        self._path_key = None
        self._path_pending = None
        self._path_since = 0.
        self._path_busy = False
        self._overlay = None
        self._path_error = False
        self._hits = []
        self._message = ""
        self._pool = None
        self._disposed = False
        self._timer = QTimer(self)
        self._timer.setInterval(32)
        self._timer.timeout.connect(self.sync)
        self.back_button = QPushButton("返回平面地图", self)
        self.back_button.setStyleSheet(
            "QPushButton {color:#123D3D; background:#99F0D9; border:0; border-radius:7px; padding:7px 16px;}"
            "QPushButton:hover {background:#C2F7E8;}"
        )
        self.back_button.clicked.connect(lambda: canvas.return_to_flat.emit())
        self.back_button.hide()
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setAttribute(Qt.WA_NoMousePropagation)
        self.setMouseTracking(True)
        self.setAccessibleName("立体地形，可平移、旋转和缩放，双击恢复跟随")

    def _clear_paths(self):
        if self._path_pending is not None:
            future, cancel = self._path_pending
            cancel.set()
            future.cancel()
        self._path_key = self._path_pending = self._overlay = None
        self._path_error = self._path_busy = False

    def _reset(self):
        if self._layer is not None:
            self._layer.cancel.set()
        if self._pending is not None:
            self._pending[0].cancel()
        self._clear_paths()
        self._pending = self._layer = self._snapshot = self._view = None
        self._drag = self._hover = None
        self._hits.clear()
        self._hover_text = ""
        self._failed = False
        self.unsetCursor()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._disposed:
            self._timer.start()
            self.sync()

    def hideEvent(self, event):
        self._timer.stop()
        self._reset()
        super().hideEvent(event)

    def dispose(self):
        self._disposed = True
        self._timer.stop()
        self._reset()
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.back_button.adjustSize()
        self.back_button.setGeometry((self.width() - self.back_button.width()) // 2, self.height()//2 + 24,
                                     self.back_button.width(), self.back_button.height())

    def _status(self, message, back=False):
        if self._message != message or self.back_button.isHidden() == back:
            self._message = message
            self.back_button.setVisible(back)
            self.update()

    def _camera(self):
        center = _clamp(self.canvas.center)
        zoom = max(1/16, min(2., self.canvas.zoom))
        # 跟随定位的亚像素抖动无需重复投影。
        last = self._view
        if self.canvas.follow and last and math.dist(center, last.center) * zoom < .75:
            center = last.center
        return Camera(center, zoom, self.yaw, self.pitch, (self.width(), self.height()))

    def sync(self):
        if self._disposed or not self.isVisible() or not self.width() or not self.height():
            return
        canvas = self.canvas
        canvas.ensure_region()
        region = canvas.region
        data = canvas.map_data() if getattr(canvas, "public", False) is True else canvas.service.maps.get(region)
        display = getattr(data, "display", {})
        texture = display.get(2)
        if texture is None:
            texture = display.get(8)
        if self._layer and (self._layer.region != region or self._layer.texture is not texture):
            self._reset()
            self.update()
        if not region:
            self._status("正在加载区域底图…", True)
            return
        if region not in PROJECTIONS:
            self._status("这个区域暂无立体地形", True)
            return
        if texture is None:
            self._status(canvas.public_status or "等待" + REGIONS[region] + "底图…", True)
            return
        if self._failed:
            return
        if self._layer is None:
            self._layer = _Layer(region, texture)
            self._status("正在构建" + REGIONS[region] + "地形…", True)
        view = self._camera()
        now = time.monotonic()
        if self._view is not None and view != self._view:
            self._quality_after = now + .16
            self._hover_text = ""
            if self._path_pending:
                self._clear_paths()
        self._view = view
        if self._pending:
            future, requested, quality, superseded = self._pending
            if not future.done():
                if view != requested and (self._layer.surface is None or quality == 1.):
                    superseded.set()
                return
            self._pending = None
            try:
                result = future.result()
            except CancelledError:
                pass
            except Exception as problem:
                self._failed = True
                self._snapshot = None
                reason = (getattr(self.canvas, "why_no_3d", str)() or "未找到匹配的三维网格") if isinstance(problem, FileNotFoundError) else "立体地形不可用，请检查底图和网格版本"
                self._status(reason, True)
                return
            else:
                # 定位每帧前进时，等到完全相同的中心会导致一直没有地形可画。
                following = (canvas.follow and requested.zoom == view.zoom and requested.yaw == view.yaw
                             and requested.pitch == view.pitch
                             and math.dist(requested.center, view.center)*view.zoom <= 32.)
                moving = quality == .5 and requested.size == view.size and (self._drag or following)
                if (requested == view or moving) and not superseded.is_set():
                    self._snapshot = (result, requested, quality)
                    self._clear_paths()
                    self._status("")
                    self._measure()
                    self.update()
        quality = .5 if self._drag or now < self._quality_after else 1.
        if self._snapshot and self._snapshot[1] == view and self._snapshot[2] >= quality:
            if self._path_pending:
                if self._path_pending[0].done():
                    self.update()
                elif not self._path_busy and now-self._path_since > .25:
                    self._path_busy = True
                    self.update()
            return
        # 旋转结束优先恢复全分辨率，不能让上一张预览图的长路线占着唯一的渲染线程。
        if self._path_pending:
            self._clear_paths()
        if self._pool is None:
            self._pool = ThreadPoolExecutor(1, thread_name_prefix="kibo-relief")
        superseded = threading.Event()
        self._pending = self._pool.submit(self._layer.render, view, quality, superseded), view, quality, superseded

    def _measure(self):
        self._hover_text = ""
        if not self._snapshot or not self._hover or self._drag:
            return
        frame, view, quality = self._snapshot
        if view != self._view:
            return
        location = frame.pick(self._hover.x(), self._hover.y())
        if location is None:
            return
        levels = _display_levels(frame.levels(*location))
        if not levels:
            self._hover_text = "补面 · 高度未知"
        elif len(levels) == 1:
            self._hover_text = f"地表 {levels[0]:.1f} 米"
        else:
            self._hover_text = f"{len(levels)} 层 · {levels[0]:.1f} 至 {levels[-1]:.1f} 米"
        for position, point in reversed(self._hits):
            if (position - self._hover).manhattanLength() < 18:
                self._hover_text = point.name + " · " + self._hover_text
                break

    def _badge(self, painter, message, left, top, limit, color=WHITE):
        if limit < 46:
            return
        painter.save()
        text = painter.fontMetrics().elidedText(message, Qt.ElideRight, int(limit - 18))
        width = painter.fontMetrics().horizontalAdvance(text) + 18
        box = QRectF(left, top, width, 28)
        painter.setBrush(DARK)
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(box, 7, 7)
        painter.setPen(color)
        painter.drawText(box, Qt.AlignCenter, text)
        painter.restore()

    def _compass(self, painter, view):
        painter.save()
        painter.translate(self.width() - 39, 39)
        painter.setPen(QPen(QColor(255, 255, 255, 80), 1))
        painter.setBrush(DARK)
        painter.drawEllipse(QPointF(), 26., 26.)
        painter.rotate(-view.yaw)
        painter.setPen(Qt.NoPen)
        for color in (QColor("#ff937a"), QColor("#e2f8f2")):
            painter.setBrush(color)
            painter.drawPolygon(QPolygonF([QPointF(0, -18), QPointF(-6, 1), QPointF(0, -2), QPointF(6, 1)]))
            painter.rotate(180)
        painter.restore()

    def _scale(self, painter, view):
        meters = PROJECTIONS[self._layer.region][2] / MAP_SIZE
        length = max(value for value in (1, 2, 5, 10, 20, 50, 100, 200, 500) if value * view.zoom / meters <= 90)
        span = length * view.zoom / meters
        painter.save()
        painter.translate(self.width() - 12, self.height() - 12)
        painter.setPen(Qt.NoPen)
        painter.setBrush(DARK)
        rect = QRectF(-108, -37, 108, 37)
        painter.drawRoundedRect(rect, 7, 7)
        painter.setPen(QPen(WHITE, 1.4))
        painter.drawText(rect.adjusted(0, 0, 0, -12), Qt.AlignCenter, f"{length} 米")
        left = -54 - span / 2
        painter.drawPolyline(QPolygonF([QPointF(left, -13), QPointF(left, -8),
                                        QPointF(left + span, -8), QPointF(left + span, -13)]))
        painter.restore()

    def _points(self, painter, frame, view):
        canvas = self.canvas
        selected = canvas.selected_point
        self._hits.clear()
        if canvas.data is not None and canvas.enabled:
            side = math.hypot(*view.size) / math.sin(math.radians(view.pitch))
            points = canvas.data.visible(canvas.region, view.center, view.zoom, side, side, canvas.enabled)
            occupied = set()
            for point in points:
                if point == selected:
                    continue
                pos = frame.project(point.x, point.y)
                if not pos:
                    continue
                cell = int(pos[0]//31), int(pos[1]//31)
                if cell in occupied:
                    continue
                occupied.add(cell)
                spot = QPointF(*pos)
                icon = canvas._marker(point, canvas.categories[point.category], 27)
                painter.drawPixmap(spot - QPointF(13.5, 13.5), icon)
                self._hits.append((spot, point))
        if selected and selected.region == canvas.region:
            pos = frame.project(selected.x, selected.y)
            if pos:
                spot = QPointF(*pos)
                painter.setPen(QPen(WHITE, 2))
                painter.setBrush(QColor("#048c79"))
                painter.drawEllipse(spot, 8., 8.)
                self._hits.append((spot, selected))
                left = min(max(6., pos[0] - 52), max(6., self.width() - 172))
                self._badge(painter, selected.name, left, max(5., pos[1]-42), 166, MINT)
            elif getattr(canvas.preview_route, "preview_kind", None) == "egg-preview":
                self._badge(painter, "蛋点在视野外或被地形遮挡", 12, 82, self.width()-24)
            elif getattr(canvas.preview_route, "preview_kind", None) in ("field-preview", "sample-preview",
                                                                         "air-preview", "target-preview"):
                self._badge(painter, "群落在视野外或被地形遮挡", 12, 82, self.width()-24)

    def _paths(self, painter, frame, view):
        region = self._layer.region
        preview = self.canvas.preview_route
        previewing = getattr(self.canvas, "previewing", False) is True or preview is not None
        route = ({"route": ()} if previewing or getattr(self.canvas, "public", False) is True
                 else self.canvas.service.route_snapshot(region))
        line = () if previewing else drafts.snapshot(region).points
        active = tuple(route["route"])
        planned = preview.points if preview and preview.region == region else ()
        zones = [tuple(zone["polygon"]) for zone in self.canvas.service.no_go(region) if zone["polygon"]]
        key = (active, line, planned, zones)
        if self._path_key != key:
            self._clear_paths()
            if view == self._view and self._pending is None:
                paths = [(active, "#79e9ff"), (line, "#FFD167"), (planned, "#7DFFD5")]
                paths += [(zone + (zone[0],), "#ff7e80") for zone in zones]
                if any(len(points) > 1 for points, _ in paths):
                    cancel = threading.Event()
                    self._path_since = time.monotonic()
                    self._path_pending = self._pool.submit(_path_pixels, view, (frame, paths), cancel), cancel
                self._path_key = key
        if self._path_pending and self._path_pending[0].done():
            future, _ = self._path_pending
            self._path_pending = None
            try:
                self._overlay = future.result()
            except CancelledError:
                self._path_key = None
            except Exception:
                self._path_error = True
        if isinstance(self._overlay, np.ndarray):
            pixels = self._overlay
            image = QImage(pixels.data, pixels.shape[1], pixels.shape[0], pixels.strides[0],
                           QImage.Format_RGBA8888_Premultiplied)
            painter.drawImage(0, 0, image)
        elif self._path_error:
            self._badge(painter, "路线投影失败，请检查路线数据", 12, 82, self.width()-24)
        elif self._path_pending and self._path_busy:
            self._badge(painter, "正在投影路线…", 12, 82, self.width()-24)
        if planned:
            line = planned
        if line:
            closed = len(line) > 2 and line[0] == line[-1]
            ends = ((0, "往返", "#147363"),) if closed else ((0, "起", "#147363"), (-1, "终", "#AA4723"))
            if (planned and closed and len(planned) == 3
                    and getattr(preview, "key", None) in ("field-preview", "sample-preview", "air-preview")):
                draw_walk_stops(painter, self.rect(), frame.project(*line[0]), frame.project(*line[1]))
                ends = ()
            for index, label, color in ends:
                if len(line) == 1 and index == -1:
                    break
                pos = frame.project(*line[index])
                if pos:
                    painter.setPen(QPen(WHITE, 1.5))
                    painter.setBrush(QColor(color))
                    rx = 19 if closed else 11
                    painter.drawEllipse(QPointF(*pos), rx, 11.)
                    painter.drawText(QRectF(pos[0]-rx, pos[1]-11, 2*rx, 22), Qt.AlignCenter, label)
        upcoming = getattr(self.canvas, "preview_next", None)
        if planned and upcoming is not None and upcoming in planned:
            pos = frame.project(*upcoming)
            if pos:
                painter.save()
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor("#402408"), 5.))
                painter.drawEllipse(QPointF(*pos), 15., 15.)
                painter.setPen(QPen(QColor("#ffb347"), 3.))
                painter.drawEllipse(QPointF(*pos), 15., 15.)
                painter.restore()
            else:
                self._badge(painter, "下一点在视野外或被地形遮挡", 12, 54, self.width()-24)
        target = route.get("target_index")
        if target is not None and 0 <= target < len(active):
            pos = frame.project(*active[target])
            if pos:
                painter.setPen(QPen(WHITE, 1.5))
                painter.setBrush(QColor("#f79926"))
                painter.drawEllipse(QPointF(*pos), 6., 6.)

    def _markers(self, painter, frame, view):
        canvas, region = self.canvas, self._layer.region
        fix = canvas.service.state()
        visible = not canvas.public and fix.fix and fix.region == region
        short = getattr(canvas.preview_route, "key", None) in ("field-preview", "sample-preview")
        if (short or getattr(canvas, "preview_next", None) is not None) and visible:
            from src.kibo.patrol_mesh.apc_entry import current_fix
            sample = canvas.preview_fix
            visible = (current_fix(sample, region, canvas.service.generation, time.time())
                       and sample.xy == (fix.x, fix.y) and not fix.notice
                       and not getattr(fix, "provisional", False))
        if visible:
            pos = frame.project(fix.x, fix.y)
            if pos:
                # 这里是平面位置对照，箭头朝向不能代替实测航向。
                heading = None if short else fix.heading
                if heading is not None:
                    delta = math.radians(heading - view.yaw)
                    heading = math.degrees(math.atan2(math.sin(delta), math.cos(delta)*math.sin(math.radians(view.pitch))))
                pin = canvas._player(heading)
                painter.drawPixmap(QPointF(pos[0]-pin.width()/2, pos[1]-pin.height()/2), pin)
        store = canvas.service.kibo_marks
        marks = store.marks(region) + (store.likely(region) if canvas.show_hints else [])
        painter.save()
        painter.setFont(QFont("Microsoft YaHei UI", 11, QFont.Bold))
        for mark in sorted(marks, key=is_over, reverse=True):         # 不在了的变淡，先画，压在下面
            confirmed = is_confirmed(mark)
            pos = frame.project(*spot(mark))
            if pos:
                painter.setOpacity(FADED if is_over(mark) else 1.)
                painter.setBrush(QColor("#653385" if confirmed else "#794621"))
                painter.setPen(QPen(QColor("#F2D9FF" if confirmed else "#FFD87A"), 1.4))
                painter.drawEllipse(QPointF(*pos), 11., 11.)
                painter.drawText(QRectF(pos[0]-11, pos[1]-11, 22, 22), Qt.AlignCenter, "★" if confirmed else "?")
        painter.restore()
        if (canvas.service.special_kibo_at and
                0 <= canvas.service.clock() - canvas.service.special_kibo_at < NOTICE_SECONDS):
            self._badge(painter, "特殊奇波 · " + canvas.service.mark_notice(region), 12, 47,
                        self.width()-98, QColor("#f5baff"))

    def paintEvent(self, event):
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor("#182d40"))
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setFont(QFont("Microsoft YaHei UI", 9))
            if not self._snapshot or self._layer.region != self.canvas.region:
                painter.setPen(WHITE)
                painter.drawText(self.rect().adjusted(8, 0, -8, -16), Qt.AlignCenter | Qt.TextWordWrap, self._message)
                return
            frame, view, quality = self._snapshot
            pixels = frame.image
            image = QImage(pixels.data, pixels.shape[1], pixels.shape[0], pixels.strides[0], QImage.Format_BGR888)
            painter.drawImage(self.rect(), image)
            if view.size != (self.width(), self.height()):
                return
            self._paths(painter, frame, view)
            self._points(painter, frame, view)
            if not self.canvas.public or getattr(self.canvas,"public_marks",False) is True:
                self._markers(painter, frame, view)
            self._compass(painter, view)
            label = f"北向 {view.yaw%360:.0f}°  ·  俯角 {view.pitch:.0f}°" if self._drag else f"地表投影  ·  高差 ×{VERTICAL_SCALE:g}"
            self._badge(painter, label, 12, 12, self.width()-95)
            if self.width() >= 220:
                self._scale(painter, view)
            if self._hover_text:
                self._badge(painter, self._hover_text, 12, self.height()-40, self.width()-146, MINT)
        finally:
            painter.end()

    def wheelEvent(self, event):
        event.accept()
        delta = event.angleDelta().y()
        if not delta or not self._layer or self._failed:
            return
        self.canvas.zoom = min(2., max(1/16, self.canvas.zoom * 1.25**max(-12, min(12, delta/120))))
        self.sync()

    def mousePressEvent(self, event):
        event.accept()
        if event.button() not in (Qt.LeftButton, Qt.RightButton) or not self._layer or self._failed:
            return
        if event.button() == Qt.LeftButton and (event.position()-QPointF(self.width()-39, 39)).manhattanLength() < 30:
            self.yaw = 0.
            self.sync()
            return
        self._drag = (event.button(), event.position(), self.canvas.center, self.yaw, self.pitch)
        self._hover_text = ""
        self.setCursor(Qt.ClosedHandCursor if event.button() == Qt.LeftButton else Qt.SizeAllCursor)

    def mouseMoveEvent(self, event):
        event.accept()
        self._hover = event.position()
        if self._drag:
            button, start, center, yaw, pitch = self._drag
            delta = self._hover - start
            if event.buttons() & button:
                if button == Qt.LeftButton:
                    self.canvas.follow = False
                    self.canvas.center = _pan(center, delta, self.canvas.zoom, yaw, pitch)
                else:
                    self.yaw = (yaw + delta.x()*.36) % 360
                    self.pitch = max(25., min(80., pitch + delta.y()*.23))
                self.sync()
            else:
                self._drag = None
                self.unsetCursor()
        else:
            self._measure()
        self.update()

    def mouseReleaseEvent(self, event):
        event.accept()
        self._drag = None
        self.unsetCursor()
        self._measure()
        self.sync()
        self.update()

    def leaveEvent(self, event):
        self._hover = None
        self._hover_text = ""
        self.update()
        super().leaveEvent(event)

    def mouseDoubleClickEvent(self, event):
        event.accept()
        if event.button() == Qt.LeftButton:
            self._drag = None
            short = getattr(self.canvas.preview_route, "preview_kind", None) in (
                "field-preview", "sample-preview", "air-preview", "target-preview", "network-preview", "egg-preview")
            self.yaw, self.pitch = 0., 68. if short else PITCH
            if not self.canvas.preview_route and not self.canvas.selected_point:
                self.canvas.recenter()
            self.sync()
