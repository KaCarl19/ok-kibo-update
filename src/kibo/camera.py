"""前台相对鼠标移动（转视角）。用 Win32 SendInput，不加新依赖。

需要游戏窗口在前台、ok-kibo 以管理员身份运行。像素/度比例需在游戏里实测校准。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG))]


class _INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("_pad", ctypes.c_byte * 32)]

    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def move_mouse_relative(dx: int, dy: int = 0) -> None:
    if not dx and not dy:
        return
    inp = _INPUT(type=INPUT_MOUSE)
    inp.mi = _MOUSEINPUT(dx, dy, 0, MOUSEEVENTF_MOVE, 0, None)
    if ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)) != 1:
        raise RuntimeError("Windows 未接收鼠标输入，请检查游戏和助手的权限")


def turn_steps(turn_deg: float, px_per_deg: float, max_step: int = 120) -> list[int]:
    """把转角拆成若干小步，避免一次移动过大被游戏丢弃。"""
    total = round(turn_deg * px_per_deg)
    steps, sign = [], 1 if total >= 0 else -1
    remaining = abs(total)
    while remaining > 0:
        step = min(max_step, remaining)
        steps.append(sign * step)
        remaining -= step
    return steps
