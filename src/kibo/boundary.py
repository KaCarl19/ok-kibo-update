"""游戏大地图红色边界（apmap/assets/game_boundary.json，大地图像素坐标）。只读数据，不涉及键鼠。"""
import sys

from src.kibo.map_service import APMAP_DIR

if str(APMAP_DIR) not in sys.path:
    sys.path.insert(0, str(APMAP_DIR))

MARGIN_M = 10.0  # 离红线这么近的点也当作出界：飞过去会被边界挡住


def signed_distance(region, x, y):
    """>0 在边界内（像素），<0 在界外；该区域没有边界数据时返回 None。"""
    import cv2
    from bsm.regions import load_game_boundary
    polygons = load_game_boundary().get(region)
    if not polygons:
        return None
    return max(cv2.pointPolygonTest(p.astype("float32"), (float(x), float(y)), True) for p in polygons)


def inside(region, x, y, m_per_px, margin_m=MARGIN_M):
    d = signed_distance(region, x, y)
    return True if d is None else d * m_per_px >= margin_m


def clip_route(route, m_per_px, margin_m=MARGIN_M):
    """去掉边界外/贴边的途径点，返回去掉的个数。"""
    kept = [p for p in route.waypoints if inside(route.region, p.x, p.y, m_per_px, margin_m)]
    dropped = len(route.waypoints) - len(kept)
    route.waypoints[:] = kept
    return dropped
