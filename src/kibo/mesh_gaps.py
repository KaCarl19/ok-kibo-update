"""三维网格没有面的地方（主人 2026-12-22：「你把没有网格的地方在大地图中标出来给我看，最好是带范围的」）。

只读三维网格和游戏红线边界，不产生任何键鼠输入。按 STEP 个地图像素一格查网格有没有面，只算红线以内，
结果按网格版本缓存在 user_data/terrain_local/<版本>/，新芽山谷第一次约 40 秒（在后台线程调用）。
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np

STEP = 8                      # 地图像素一格：新芽山谷约 2 米
ROOT = Path(__file__).resolve().parents[2] / "user_data" / "terrain_local"
FILL = (255, 64, 160, 80)     # 没有面的范围：半透明粉（地形图层的紫色已表示岩石）
EDGE = (215, 25, 125, 220)    # 范围边线


def _surface(region):
    from src.kibo import susu
    from src.kibo.patrol_mesh.apc_local import VERSION, load
    try:
        terrain = load(ROOT / VERSION, region, susu.load())
    except Exception:
        return None
    return getattr(terrain, "mesh", None)


def _boundary(region):
    from src.kibo import boundary  # noqa: F401  （把 apmap 加进 sys.path）
    from bsm.regions import load_game_boundary
    return [np.asarray(p) for p in load_game_boundary().get(region) or ()]


def compute(surface, polygons, step=STEP):
    """返回 (gaps, origin)：gaps[j, i] 为真表示地图像素 (origin[0]+i*step, origin[1]+j*step) 处网格没有面。"""
    import cv2
    points = np.concatenate([np.asarray(p, dtype=np.float64).reshape(-1, 2) for p in polygons])
    x0, y0 = (int(v) // step * step for v in points.min(axis=0))
    x1, y1 = (int(v) for v in points.max(axis=0))
    width, height = (x1 - x0) // step + 1, (y1 - y0) // step + 1
    inside = np.zeros((height, width), np.uint8)
    cells = [np.round((np.asarray(p, dtype=np.float64).reshape(-1, 2) - (x0, y0)) / step).astype(np.int32)
             for p in polygons]
    cv2.fillPoly(inside, cells, 1)
    gaps = np.zeros((height, width), bool)
    for j, i in zip(*np.nonzero(inside)):
        try:
            # 查格子中心：图层按格子范围画，查左上角会整体偏半格（审查 2026-12-22）
            hit = surface.hits(*surface.world(x0 + (i + .5) * step, y0 + (j + .5) * step))
        except Exception:
            hit = ()
        if not hit:
            gaps[j, i] = True
    return gaps, (x0, y0)


def cache_file(region, step=STEP):
    from src.kibo.patrol_mesh.apc_local import VERSION
    return ROOT / VERSION / f"mesh_gaps-{region}-{step}-v2.npz"  # v2：按格子中心查（2026-12-22）


def load(region, step=STEP, *, build=True):
    """(gaps, origin, step)；没有网格或边界返回 None。build=False 时只读缓存。"""
    path = cache_file(region, step)
    if path.is_file():
        try:
            with np.load(path) as data:
                return data["gaps"].astype(bool), tuple(int(v) for v in data["origin"]), int(data["step"])
        except Exception:
            pass  # 空的、截断的缓存（EOFError、BadZipFile、zlib.error 等）都重算（审查 2026-12-22）
    if not build:
        return None
    surface, polygons = _surface(region), _boundary(region)
    if surface is None or not polygons:
        return None
    gaps, origin = compute(surface, polygons, step)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.stem + ".tmp.npz")
    np.savez_compressed(temp, gaps=gaps, origin=np.asarray(origin), step=step)
    os.replace(temp, path)
    return gaps, origin, step


def overlay(gaps):
    """RGBA 图（一格一像素）：没有面处半透明填色，范围边上描一圈深色，其余透明。"""
    import cv2
    from PIL import Image
    rgba = np.zeros((*gaps.shape, 4), np.uint8)
    rgba[gaps] = FILL
    inner = cv2.erode(gaps.astype(np.uint8), np.ones((3, 3), np.uint8), borderValue=0).astype(bool)
    rgba[gaps & ~inner] = EDGE
    return Image.fromarray(rgba)


def areas(gaps, origin, step, m_per_px):
    """每块连着的无面范围：{"box": 地图像素 (x0, y0, x1, y1), "m2": 面积, "center": (x, y)}，从大到小。"""
    import cv2
    count, _, stats, centers = cv2.connectedComponentsWithStats(gaps.astype(np.uint8), connectivity=8)
    cell = (step * m_per_px) ** 2
    found = []
    for k in range(1, count):
        left, top, width, height, size = (int(v) for v in stats[k])
        found.append({"box": (origin[0] + left * step, origin[1] + top * step,
                              origin[0] + (left + width) * step, origin[1] + (top + height) * step),
                      "m2": size * cell,
                      "center": (origin[0] + float(centers[k][0]) * step, origin[1] + float(centers[k][1]) * step)})
    return sorted(found, key=lambda a: -a["m2"])
