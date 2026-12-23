"""将奇波寻踪路线库适配到现有跑图路线格式。

适配层只做本地数据转换和写文件，不读取画面、不连接子会话，也不启动任务。
跑图任务仍负责风险、前台、独占、停止和三维安全门。
"""

from __future__ import annotations

from math import dist, isfinite
from pathlib import Path

from src.kibo.route import Route, Waypoint


MAX_POINTS = 4096
MAP_LIMIT = 8192.0


def to_execution_route(route: object) -> Route:
    """把一个已保存的巡游路线转换成单笔画线跑图路线。"""
    region = getattr(route, "region", None)
    name = getattr(route, "name", None)
    points = getattr(route, "points", None)
    if not isinstance(region, str) or region not in ("xysg", "fls"):
        raise ValueError("手绘路线区域无效")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("手绘路线名称无效")
    if not isinstance(points, tuple) or not 2 <= len(points) <= MAX_POINTS:
        raise ValueError("手绘路线点数无效")
    waypoints = []
    for point in points:
        if not isinstance(point, tuple) or len(point) != 2:
            raise ValueError("手绘路线坐标无效")
        x, y = point
        if (type(x) not in (int, float) or type(y) not in (int, float)
                or not isfinite(float(x)) or not isfinite(float(y))
                or not (0 <= float(x) < MAP_LIMIT and 0 <= float(y) < MAP_LIMIT)):
            raise ValueError("手绘路线坐标超出地图范围")
        if waypoints and dist((waypoints[-1].x, waypoints[-1].y), (float(x), float(y))) <= 1e-5:
            raise ValueError("手绘路线包含重复相邻点")
        waypoints.append(Waypoint(float(x), float(y), scan=False, mount=False))
    return Route(name.strip(), region, waypoints, source="drawn")


def write_execution_route(route: object, root: str | Path) -> Path:
    """把转换后的路线写入独立桥接文件，返回可交给任务设置的绝对路径。"""
    source_key = getattr(route, "key", None)
    if not isinstance(source_key, str) or not source_key.strip():
        raise ValueError("手绘路线编号无效")
    if any(char not in "0123456789abcdef" for char in source_key) or len(source_key) != 32:
        raise ValueError("手绘路线编号格式无效")
    converted = to_execution_route(route)
    folder = Path(root)
    folder.mkdir(parents=True, exist_ok=True)
    path = (folder / f"drawn-{source_key}.json").absolute()
    converted.save(path)
    return path


__all__ = ["MAX_POINTS", "MAP_LIMIT", "to_execution_route", "write_execution_route"]
