"""Region geometry from the interactive map, in z7 canvas coordinates."""
from dataclasses import dataclass
from functools import lru_cache
import json
import logging
import sys
import threading
from pathlib import Path

import cv2
import numpy as np

from .mapdata import ROOT, SIZE

FILENAME = "region-exploration-data.js"
REGION_FILE = ROOT / "maps" / "poi" / FILENAME
ASSIGNMENT = "window.RegionExplorationData"
MAP_IDS = {"xysg": "tc-100000", "fls": "tc-101000"}
RASTER_SCALE = 8
BORDER_SCALE = 4
GAP_PIXELS = 40
SIMPLIFY_PIXELS = 8
BORDER_SIMPLIFY_PIXELS = 6
MAX_COORDINATE = 2 * SIZE
TILE_OR_NATIVE = ("xysg", "fls", "xll")


@dataclass(frozen=True, eq=False)
class Region:
    name: str
    polygon: np.ndarray
    anchor: tuple
    width: float


@dataclass(frozen=True, eq=False)
class RegionMap:
    regions: tuple
    outer: tuple
    borders: tuple


def decode_regions(text):
    """Validate the assignment and extract only the supported map outlines."""
    lhs, sep, rhs = text.lstrip("\ufeff").partition("=")
    if not sep or lhs.strip() != ASSIGNMENT:
        raise ValueError("invalid region assignment")
    payload = json.loads(rhs.strip().removesuffix(";"))
    maps = payload.get("maps") if isinstance(payload, dict) else None
    if not isinstance(maps, dict):
        raise ValueError("invalid maps object")
    result = {}
    for region, map_id in MAP_IDS.items():
        if map_id not in maps:
            continue
        entries = maps[map_id]
        if not isinstance(entries, list) or not entries:
            raise ValueError("invalid region list")
        outlines = []
        for entry in entries:
            name = entry.get("name") if isinstance(entry, dict) else None
            outline = entry.get("outline") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not name.strip() or not isinstance(outline, list) or len(outline) < 3:
                raise ValueError("invalid region entry")
            for point in outline:
                if (not isinstance(point, list) or len(point) != 2
                        or not all(type(v) in (int, float) and abs(v) <= MAX_COORDINATE for v in point)):
                    raise ValueError("invalid outline coordinate")
            polygon = np.asarray([(lng, SIZE - lat) for lat, lng in outline], dtype=np.float32)
            if not cv2.contourArea(polygon):
                raise ValueError("degenerate outline")
            polygon.setflags(write=False)
            outlines.append((name.strip(), polygon))
        result[region] = outlines
    if not result:
        raise ValueError("no supported region outlines")
    return result


def _geometry(outlines):
    polygons = [polygon for _, polygon in outlines]
    points = np.concatenate(polygons) / RASTER_SCALE
    radius = round(GAP_PIXELS / RASTER_SCALE / 2)
    padding = radius + 2
    origin = np.floor(points.min(axis=0)).astype(np.int32) - padding
    width, height = np.ceil(points.max(axis=0)).astype(np.int32) - origin + padding + 1
    union = np.zeros((height, width), np.uint8)
    for _, polygon in outlines:
        raster = np.rint(polygon / RASTER_SCALE - origin).astype(np.int32)
        cv2.fillPoly(union, [raster], 255)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1,) * 2)
    closed = cv2.morphologyEx(union, cv2.MORPH_CLOSE, kernel)
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    outer = tuple((cv2.approxPolyDP(c, SIMPLIFY_PIXELS / RASTER_SCALE, True).reshape(-1, 2)
                   + origin).astype(np.int32) * RASTER_SCALE for c in contours)
    regions, borders = _shared_borders(outlines, outer)
    return RegionMap(regions, outer, borders)


def _shared_borders(outlines, outer):
    points = np.concatenate(outer)
    origin = points.min(axis=0) // BORDER_SCALE - 1
    width, height = points.max(axis=0) // BORDER_SCALE - origin + 2
    inside = np.zeros((height, width), np.uint8)
    for contour in outer:
        cv2.fillPoly(inside, [contour // BORDER_SCALE - origin], 1)
    component_count, components = cv2.connectedComponents(inside)
    masks = []
    for _, polygon in outlines:
        mask = np.zeros_like(inside)
        raster = np.rint(polygon / BORDER_SCALE - origin).astype(np.int32)
        cv2.fillPoly(mask, [raster], 1)
        masks.append(mask & inside)

    coverage = np.sum(masks, axis=0, dtype=np.int32)
    ambiguous = np.nonzero((inside != 0) & (coverage != 1))
    gaps = coverage[ambiguous] == 0
    labels = np.zeros(inside.shape, np.int32)
    assigned = np.zeros(len(gaps), np.int32)
    best = np.full(len(gaps), np.inf, np.float32)
    best_tie = best.copy()
    for label, mask in enumerate(masks, 1):
        if not mask.any():
            continue
        # Gaps use the full masks. In overlaps all containing masks have zero
        # distance, so use their exclusive interiors to break the tie spatially.
        distance = cv2.distanceTransform(1 - mask, cv2.DIST_L2, cv2.DIST_MASK_5)[ambiguous]
        exclusive = mask & (coverage == 1)
        labels[exclusive != 0] = label
        if exclusive.any():
            tie = cv2.distanceTransform(1 - exclusive, cv2.DIST_L2, cv2.DIST_MASK_5)[ambiguous]
        else:
            tie = np.full_like(distance, np.inf)
        eligible = gaps | (mask[ambiguous] != 0)
        if component_count > 2:
            touched = np.zeros(component_count, bool)
            touched[components[mask != 0]] = True
            eligible &= touched[components[ambiguous]]
        take = eligible & ((distance < best) | ((distance == best) & (tie < best_tie)))
        best[take] = distance[take]
        best_tie[take] = tie[take]
        assigned[take] = label
    labels[ambiguous] = assigned

    named = []
    canvas_end = SIZE // BORDER_SCALE + 1 - origin
    canvas_start = np.maximum(-origin, 0)
    for label, (name, polygon) in enumerate(outlines, 1):
        area = (labels == label).astype(np.uint8)
        _, _, w, _ = cv2.boundingRect(area)
        ax, ay = canvas_start
        bx, by = np.maximum(canvas_end, 0)
        visible = area[ay:by, ax:bx]
        anchor = None
        if w > 1 and visible.any():
            distance = cv2.distanceTransform(cv2.copyMakeBorder(visible, 1, 1, 1, 1,
                                                                cv2.BORDER_CONSTANT, value=0),
                                             cv2.DIST_L2, cv2.DIST_MASK_5)
            _, _, _, (px, py) = cv2.minMaxLoc(distance)
            anchor = tuple((np.array([px + ax - 1, py + ay - 1]) + origin) * BORDER_SCALE)
        width = max(0, w - 1) * BORDER_SCALE
        if anchor is None:
            anchor = _interior_point(polygon)
        named.append(Region(name, polygon, anchor, width))
    return tuple(named), _label_edges(labels, origin)


def _label_edges(labels, origin):
    # Pixel faces form a graph on the raster corners. Trace each edge once,
    # keeping endpoints fixed at junctions and explicitly closing cycles.
    graph = {}
    for a, b, vertical in ((labels[:, :-1], labels[:, 1:], True),
                           (labels[:-1], labels[1:], False)):
        ys, xs = np.nonzero((a != b) & (a != 0) & (b != 0))
        for x, y in zip(xs.tolist(), ys.tolist()):
            start, end = ((x + 1, y), (x + 1, y + 1)) if vertical else ((x, y + 1), (x + 1, y + 1))
            graph.setdefault(start, []).append(end)
            graph.setdefault(end, []).append(start)

    borders = []
    visited = set()
    starts = sorted(graph, key=lambda point: len(graph[point]) == 2)
    for start in starts:
        for neighbor in graph[start]:
            if (start, neighbor) in visited:
                continue
            path = [start]
            previous, current = start, neighbor
            while True:
                path.append(current)
                visited.add((previous, current))
                visited.add((current, previous))
                if current == start or len(graph[current]) != 2:
                    break
                a, b = graph[current]
                previous, current = current, b if a == previous else a
            closed = current == start and len(graph[start]) == 2
            points = np.asarray(path[:-1] if closed else path, dtype=np.float32)
            if closed:
                points = (np.roll(points, 1, axis=0) + 2 * points + np.roll(points, -1, axis=0)) / 4
            else:
                points[1:-1] = (points[:-2] + 2 * points[1:-1] + points[2:]) / 4
            simplified = cv2.approxPolyDP(points, BORDER_SIMPLIFY_PIXELS / BORDER_SCALE, closed)
            if closed and len(simplified) < 3:
                continue
            line = (simplified.reshape(-1, 2) + origin - .5) * BORDER_SCALE
            borders.append(np.vstack((line, line[0])) if closed else line)
    return tuple(borders)


def _interior_point(polygon):
    # Between successive vertex heights, intersect a horizontal line with each edge.
    heights = np.unique(polygon[:, 1])
    following = np.roll(polygon, -1, axis=0)
    for y in (heights[:-1].astype(float) + heights[1:]) / 2:
        crosses = (polygon[:, 1] > y) != (following[:, 1] > y)
        a, b = polygon[crosses], following[crosses]
        xs = sorted(a[:, 0] + (y - a[:, 1]) * (b[:, 0] - a[:, 0]) / (b[:, 1] - a[:, 1]))
        for left, right in zip(xs[::2], xs[1::2]):
            candidate = float((left + right) / 2), float(y)
            if cv2.pointPolygonTest(polygon, candidate, False) > 0:
                return candidate
    raise ValueError("outline has no interior")


@lru_cache(maxsize=16)
def _warn_once(path):
    logging.warning("无法读取区域边界素材：%s", path, exc_info=True)


def _asset_root():
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1])) / "assets"


GAME_BOUNDARY_FILE = _asset_root() / "game_boundary.json"
MAX_BOUNDARY_POINTS = 5000


@lru_cache(maxsize=2)
def load_game_boundary(path=GAME_BOUNDARY_FILE):
    """游戏大地图上的红色边界（从录屏提取，z7 画布坐标）。返回 {region: (polygon,)}；缺失/损坏返回 {}。"""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        result = {}
        for region, points in payload["regions"].items():
            if region not in TILE_OR_NATIVE or not 3 <= len(points) <= MAX_BOUNDARY_POINTS:
                continue
            polygon = np.asarray(points, dtype=np.int32).reshape(-1, 2)
            if np.abs(polygon).max() > MAX_COORDINATE or not cv2.contourArea(polygon):
                continue
            polygon.setflags(write=False)
            result[region] = (polygon,)
        return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        logging.warning("无法读取游戏边界：%s", path, exc_info=True)
        return {}


BOUNDARY_CLIP_SLACK = 6  # 画布像素：区域分界线超出游戏边界这么多以内仍保留


def _clip_borders(borders, outer):
    """区域分界线只保留在游戏边界以内的部分（探索区域数据比实际可走范围大）。"""
    contour = outer[0].astype(np.float32)
    clipped = []
    for line in borders:
        run = []
        for point in line:
            if cv2.pointPolygonTest(contour, (float(point[0]), float(point[1])), True) >= -BOUNDARY_CLIP_SLACK:
                run.append(point)
                continue
            if len(run) >= 2:
                clipped.append(np.asarray(run, dtype=line.dtype))
            run = []
        if len(run) >= 2:
            clipped.append(np.asarray(run, dtype=line.dtype))
    return tuple(clipped)


def _with_game_boundary(result):
    """「地图外缘」改用游戏里的红色边界；区域划分/名称仍来自探索区域数据。"""
    for region, outer in load_game_boundary().items():
        current = result.get(region)
        borders = _clip_borders(current.borders, outer) if current else ()
        result[region] = RegionMap(current.regions if current else (), outer, borders)
    return result


@lru_cache(maxsize=4)
def load_regions(path=REGION_FILE, revision=None):
    try:
        result = {region: _geometry(outlines) for region, outlines in
                  decode_regions(Path(path).read_text(encoding="utf-8")).items()}
    except (OSError, ValueError, RecursionError, OverflowError, cv2.error):
        _warn_once(path)
        result = {}
    return _with_game_boundary(result)


# 首次计算边界约 0.3–0.5 秒/张图：放到后台线程，界面先出图，算好后再画边界。
_READY = {}
_PENDING = set()
_GENERATION = 0
_LOCK = threading.Lock()
_listener = None


def set_ready_listener(callback):
    """后台算完时调用 callback()（在后台线程里调用：只能做线程安全的事，比如往队列里放事件）。"""
    global _listener
    _listener = callback


def regions_if_ready(path=REGION_FILE):
    """不阻塞：已算好返回结果（可能是 {}），否则在后台开始计算并返回 None。"""
    key = str(path)
    with _LOCK:
        if key in _READY:
            return _READY[key]
        generation = _GENERATION
        pending_key = generation, key
        if pending_key in _PENDING:
            return None
        _PENDING.add(pending_key)

    def run():
        try:
            result = load_regions(path, revision=generation)
        except Exception:  # 不能让后台线程把 _PENDING 卡住
            logging.exception("区域边界计算失败")
            result = {}
        with _LOCK:
            _PENDING.discard(pending_key)
            if generation != _GENERATION:
                return  # 计算期间素材被替换：丢弃旧结果，下次调用重新算
            _READY[key] = result
        if _listener is not None:
            _listener()

    threading.Thread(target=run, name="regions", daemon=True).start()
    return None


def region_revision():
    return _GENERATION


def forget_regions():
    global _GENERATION
    with _LOCK:
        _GENERATION += 1
        _READY.clear()
        _PENDING.clear()
    load_regions.cache_clear()
