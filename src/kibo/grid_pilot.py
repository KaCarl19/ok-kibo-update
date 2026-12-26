"""撞墙后该爬多高：只读本机三维网格和体素，不读画面，不发送任何按键。

把人前方这一条走廊切成一张剖面来看，飞行可用：
不要求地面连续或唯一，只问“前方这条走廊从多高开始一路通到天上”。
地图像素向右、下为正；朝向北零顺时针；高度为游戏世界 Y（米）。
"""
from __future__ import annotations

from dataclasses import dataclass
from math import cos, isfinite, radians, sin

from .patrol_mesh import corridor

REACH_M = 36.        # 往前看多远
PIECE_M = 12.        # 每小段单独查，绕开体素缺列的小段
RADIUS_M = 4.        # 走廊半宽
MARGIN_M = 6.        # 越过障碍顶再留的余量
MIN_LIFT_M = 16.     # 旧行为：固定抬升 2 秒，约 16 米
MAX_LIFT_M = 56.     # 单次最多爬 7 秒，避免冲进云层
AGL_CAP_M = 60.      # 视觉离地读数超过它就不采信


@dataclass(frozen=True, slots=True)
class WallAdvice:
    """need_m 为建议的爬升米数；ground 与 clear_from 是世界高度，仅用于日志和回放核对。"""
    need_m: float
    ground: float
    clear_from: float
    pieces: int


def _sky_floor(mesh, volumes, a, b):
    """这段走廊从多高起一路通到体素顶。缺数据返回 None。"""
    try:
        spans = corridor.guarded(mesh, volumes, a, b, RADIUS_M)
    except (ValueError, KeyError, IndexError, TypeError, OverflowError):
        return None
    if not spans:
        return None
    tops = [corridor.top_bound(v, spans) for v in volumes]
    tops = [t for t in tops if t is not None]
    return float(spans[-1][0]) if tops else None


def advise(terrain, volumes, origin, heading_deg, *, agl=None, reach_m=REACH_M):
    """origin 为地图像素定位。返回 WallAdvice；网格在这里说不出结论时返回 None，由调用方沿用旧行为。"""
    try:
        mesh, scale = terrain.mesh, float(terrain.scale)
        px, py = float(origin[0]), float(origin[1])
        heading = float(heading_deg)
        if not (isfinite(px) and isfinite(py) and isfinite(heading) and scale > 0):
            return None
        here = mesh.world(px, py)
        levels = mesh.levels(*here)
    except (ValueError, TypeError, IndexError, AttributeError):
        return None
    if not levels:
        return None
    ground = float(min(levels))
    dx, dz = sin(radians(heading)), cos(radians(heading))
    floors = []
    steps = max(1, round(reach_m / PIECE_M))
    for i in range(steps):
        a = (here[0] + dx * PIECE_M * i, here[1] + dz * PIECE_M * i)
        b = (here[0] + dx * PIECE_M * (i + 1), here[1] + dz * PIECE_M * (i + 1))
        floor = _sky_floor(mesh, volumes, a, b)
        if floor is not None:
            floors.append(floor)
    if not floors:
        return None
    clear_from = max(floors)
    known = agl if agl is not None and isfinite(agl) and 0 <= agl <= AGL_CAP_M else 0.
    need = clear_from + MARGIN_M - (ground + known)
    return WallAdvice(max(MIN_LIFT_M, min(MAX_LIFT_M, need)), ground, clear_from, len(floors))
