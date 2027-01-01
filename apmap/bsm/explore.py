"""Explore grid and playable-area estimate."""
import base64
import logging
import math
import os
import tempfile
from time import perf_counter
import zlib

import cv2
import numpy as np
from PIL import Image

from . import fsutil
from .mapdata import SIZE
from .render import METERS_PER_PIXEL

CELL = 16
SIDE = SIZE // CELL
PACKED_SIZE = SIDE * SIDE // 8
MINIMAP_RADIUS = 120
DEFAULT_SCALE = 1.74
MAX_JUMP = 400
SAVE_DELAY = 30
COVERAGE_ALPHA = .30


# 玩家反馈游戏内扫描范围约 100 米；可在「刷奇波」页调整。游戏说以后会扩大，最多调到 1000 米。
DEFAULT_SCAN_METERS, MIN_SCAN_METERS, MAX_SCAN_METERS, SCAN_METERS_STEP = 100, 5, 1000, 5


def clamp_scan_meters(value, default=DEFAULT_SCAN_METERS):
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
        return default
    return int(min(MAX_SCAN_METERS, max(MIN_SCAN_METERS, round(value))))


def scan_radius(region=None, meters=DEFAULT_SCAN_METERS):
    """扫描半径（大地图像素）。未知区域退回旧的小地图可视半径。"""
    if region in METERS_PER_PIXEL:
        return clamp_scan_meters(meters) / METERS_PER_PIXEL[region]
    return MINIMAP_RADIUS * DEFAULT_SCALE


def cell_point(x, y):
    return min(SIDE - 1, max(0, int(x // CELL))), min(SIDE - 1, max(0, int(y // CELL)))


def playable_mask(points, radius=None):
    """Approximate playable terrain by buffering the region's POIs by 1.2 nominal scan radii."""
    seeds = np.zeros((SIDE, SIDE), np.uint8)
    for point in points:
        x, y = cell_point(point.x, point.y)
        seeds[y, x] = 255
    r = round(1.2 * (radius or scan_radius()) / CELL)
    kernel = np.zeros((2 * r + 1, 2 * r + 1), np.uint8)
    cv2.circle(kernel, (r, r), r, 1, -1)
    return cv2.dilate(seeds, kernel)


class ExploreGrid:
    def __init__(self, path=None):
        self.path = path
        self.cells = np.zeros((SIDE, SIDE), np.uint8)
        self.version = 0
        self.save_due = None
        self.unread = False  # 文件在但暂时读不了：保存前要先合并，不能直接覆盖
        if path is None:
            return
        try:
            self.cells = self._read()
        except FileNotFoundError:
            pass
        except OSError as error:
            self.unread = True
            logging.warning("读取扫图记录失败 %s: %s", path, error)
        except (ValueError, cv2.error) as error:
            logging.warning("扫图记录已损坏 %s: %s", path, error)
            try:  # 坏文件改名留底，免得之后被新记录覆盖后再也找不回
                os.replace(path, path.with_name(f"{path.name}.broken"))
            except OSError:
                pass

    def _read(self):
        raw = self.path.read_bytes()
        if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("invalid PNG header")
        cells = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)
        if (cells is None or cells.shape != self.cells.shape or cells.dtype != np.uint8
                or np.any((cells != 0) & (cells != 255))):
            raise ValueError("invalid coverage grid")
        return cells

    def changed(self):
        self.version += 1
        if self.save_due is None:
            self.save_due = perf_counter() + SAVE_DELAY

    def mark(self, x, y, radius_px):
        self.mark_segment((x, y), (x, y), radius_px)

    def mark_segment(self, p0, p1, radius_px):
        if math.dist(p0, p1) > MAX_JUMP:
            p0 = p1
        x0, y0 = cell_point(*p0)
        x1, y1 = cell_point(*p1)
        r = max(1, round(radius_px / CELL))
        left, top = max(0, min(x0, x1) - r), max(0, min(y0, y1) - r)
        right, bottom = max(x0, x1) + r + 1, max(y0, y1) + r + 1
        cells = self.cells[top:bottom, left:right]
        stroke = np.zeros(cells.shape, np.uint8)
        start, end = (x0 - left, y0 - top), (x1 - left, y1 - top)
        if start != end:
            cv2.line(stroke, start, end, 255, 2 * r)
        else:
            cv2.circle(stroke, end, r, 255, -1)
        if np.any(stroke > cells):
            cv2.bitwise_or(cells, stroke, dst=cells)
            self.changed()

    def fraction(self, playable):
        total = cv2.countNonZero(playable)
        return cv2.countNonZero(cv2.bitwise_and(self.cells, playable)) / total if total else None

    def reset(self):
        # 用户主动清空：之前没读出来的旧记录也不要了（否则保存时会被合并回来）。
        if cv2.countNonZero(self.cells) or self.unread:
            self.unread = False
            self.cells.fill(0)
            self.changed()

    def save(self):
        if self.save_due is None:
            return
        if self.unread:
            try:
                before = cv2.countNonZero(self.cells)
                np.maximum(self.cells, self._read(), out=self.cells)
                if cv2.countNonZero(self.cells) != before:
                    self.version += 1  # 合并进了旧记录：让桌面/手机的覆盖图刷新
            except FileNotFoundError:
                pass
            except (ValueError, cv2.error):
                logging.warning("扫图记录已损坏，将被覆盖 %s", self.path)
            # 仍是 OSError（读不了）就原样抛出：这次不保存，下次再试，不覆盖原记录。
            self.unread = False
        try:
            ok, png = cv2.imencode(".png", self.cells)
        except cv2.error as error:
            raise OSError("could not encode coverage") from error
        if not ok:
            raise OSError("could not encode coverage")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        out = tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False)
        try:
            with out:
                out.write(png.tobytes())
            fsutil.replace(out.name, self.path)
        finally:
            fsutil.discard(out.name)
        self.save_due = None

    def export(self):
        if cv2.countNonZero(self.cells):
            return base64.b64encode(zlib.compress(np.packbits(self.cells).tobytes())).decode("ascii")
        return None

    def merge(self, encoded):
        if not isinstance(encoded, str) or len(encoded) > PACKED_SIZE * 2:
            return
        try:
            decoder = zlib.decompressobj()
            packed = decoder.decompress(base64.b64decode(encoded, validate=True), PACKED_SIZE + 1)
            if len(packed) != PACKED_SIZE or not decoder.eof or decoder.unused_data:
                return
        except (ValueError, zlib.error):
            return
        cells = np.unpackbits(np.frombuffer(packed, np.uint8)).reshape(self.cells.shape) * 255
        if np.any(cells > self.cells):
            cv2.bitwise_or(self.cells, cells, dst=self.cells)
            self.changed()


def tint_image(image, cells, center, zoom, width, height, offset, color):
    """在地图上标出已扫区域：半透明暖色填充 + 带深色描边的亮色轮廓，边缘平滑（不再是方格锯齿）。"""
    if cells is None:
        return image
    step = 1 / (CELL * zoom)
    left = center[0] / CELL + (offset[0] + .5 - width / 2) * step - .5
    top = center[1] / CELL + (offset[1] + .5 - height / 2) * step - .5
    transform = np.array(((step, 0, left), (0, step, top)), dtype=np.float32)
    # 先在格子空间里轻微模糊，再线性放大并取阈值，得到圆润的边界
    soft = cv2.GaussianBlur(cells, (0, 0), 1.0)
    mask = cv2.warpAffine(soft, transform, image.size, flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
    if not cv2.countNonZero(mask):
        return image
    inside = np.where(mask >= 110, 255, 0).astype(np.uint8)
    # 只处理覆盖区所在的那一块（外扩几像素留给描边），避免每帧在整张图上做形态学运算
    x, y, w, h = cv2.boundingRect(inside)
    if w == 0 or h == 0:
        return image
    x0, y0 = max(0, x - 4), max(0, y - 4)
    x1, y1 = min(image.width, x + w + 4), min(image.height, y + h + 4)
    box = (x0, y0, x1, y1)
    inside = inside[y0:y1, x0:x1]
    region = image.crop(box)
    region.paste(color, (0, 0, *region.size), Image.fromarray((inside * COVERAGE_ALPHA).astype(np.uint8)))
    edge = cv2.morphologyEx(inside, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8))
    halo = cv2.dilate(edge, np.ones((3, 3), np.uint8))
    region.paste((16, 21, 31), (0, 0, *region.size), Image.fromarray((halo * .55).astype(np.uint8)))
    region.paste(color, (0, 0, *region.size), Image.fromarray(edge))
    image.paste(region, box[:2])
    return image
