"""停着升降时看画面：镜头是不是朝着天。只做计算，不读画面、不发按键。约定见 docs/spec/exact-terrain-flight.md「镜头没看准」。

停着升降的时候，两侧的景物每 0.25 秒要挪 15 到 60 像素；镜头朝着天，人升了几十米画面也不动。
2026-12-22 到 24 的真记录里停着按、读数在动的 1102 次：镜头没放平的三趟认出 11 次，别的趟认出 4 次。认错的代价是多放平一次。
那三趟没有留下截图，是照「升了 26、61 米画面没动过」认的；朝天多少度才认得出，没有数。
"""
from __future__ import annotations

HELD_S, LOOKS = .8, 4    # 按够这么久、量到这么多眼才说
STILL_PX = 3.            # 最快那一眼也不到这么多像素
MOVING_CM = 400          # 速度读数到过这么多：游戏真的在让人动


def sees_sky(trace, held, forward):
    """trace：HoldWatch.log，[(按下多久, 速度读数, 画面停住多久, 画面挪了几像素)]；held 一共按了几秒；forward 是不是按着前进。
    朝天返回真，看得见在动返回假，说不准返回 None。"""
    if forward or held < HELD_S:
        return None
    moved = [row[3] for row in trace if len(row) > 3 and row[3] is not None]
    if moved and max(moved) >= STILL_PX:
        return False
    if len(moved) < LOOKS or max((row[1] for row in trace if row[1] is not None), default=0) < MOVING_CM:
        return None
    return True
