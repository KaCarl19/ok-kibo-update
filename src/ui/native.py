"""小窗用到的几个 Windows 调用。离屏或不是 Windows 时全部是空操作，返回 False。

不用 Qt 的 setWindowFlag 改「一直在最前面」：Qt 会先藏一下再重建窗口样式，页面被迫停一次，KitWindow 加上的系统边框也会丢。
这里只改窗口层级和扩展样式，不藏、不激活。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys

from PySide6.QtGui import QGuiApplication
from ok.ui.qt.kit.window import (DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND, GWL_STYLE, WS_CAPTION, WS_MAXIMIZEBOX,
                                 WS_MINIMIZEBOX, WS_SYSMENU, WS_THICKFRAME)

HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x0001, 0x0002, 0x0004, 0x0010, 0x0020
SWP_NOOWNERZORDER = 0x0200
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT, WS_EX_LAYERED, WS_EX_TOPMOST = 0x20, 0x80000, 0x8
LWA_ALPHA = 0x2
WDA_NONE, WDA_EXCLUDEFROMCAPTURE = 0x0, 0x11
GW_HWNDNEXT = 2
DWMWA_CLOAKED = 14

_user = None


def user32():
    global _user
    if _user is None:
        lib = ctypes.WinDLL("user32", use_last_error=True)
        lib.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, *([ctypes.c_int] * 4), wintypes.UINT]
        lib.SetWindowPos.restype = wintypes.BOOL
        lib.GetWindowLongW.argtypes, lib.GetWindowLongW.restype = [wintypes.HWND, ctypes.c_int], wintypes.LONG
        lib.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
        lib.SetWindowLongW.restype = wintypes.LONG
        lib.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.COLORREF, ctypes.c_ubyte, wintypes.DWORD]
        lib.SetLayeredWindowAttributes.restype = wintypes.BOOL
        lib.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        lib.SetWindowDisplayAffinity.restype = wintypes.BOOL
        lib.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        lib.GetWindowDisplayAffinity.restype = wintypes.BOOL
        lib.GetWindow.argtypes, lib.GetWindow.restype = [wintypes.HWND, wintypes.UINT], wintypes.HWND
        lib.IsWindowVisible.argtypes = lib.IsIconic.argtypes = lib.IsZoomed.argtypes = [wintypes.HWND]
        lib.GetForegroundWindow.restype = wintypes.HWND
        lib.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        _user = lib
    return _user


def animated() -> bool:
    """Windows 里关了动画效果，就全部直接到位。"""
    if sys.platform != "win32":
        return True
    on = ctypes.c_int(1)
    ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(on), 0)       # SPI_GETCLIENTAREAANIMATION
    return bool(on.value)


def live() -> bool:
    """只有真的 Windows 窗口才有句柄。离屏时 winId() 是 1、2、3 这种编号，不能交给系统。"""
    return sys.platform == "win32" and QGuiApplication.platformName() == "windows"


def topmost(hwnd: int, on: bool) -> bool:
    """别的程序在前台、输入法的隐藏窗口又正好挂在这个窗口名下时，Windows 说成了，其实没给。所以设完看一眼，没成就不管名下的窗口再来一次。
    不能一上来就不管名下的窗口：开着的系统提示框会被压到小窗下面。"""
    if not live():
        return False
    lib, place = user32(), HWND_TOPMOST if on else HWND_NOTOPMOST
    for extra in (0, SWP_NOOWNERZORDER):
        lib.SetWindowPos(hwnd, place, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | extra)
        if bool(lib.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST) == on:
            return True
    return False


def step_back(hwnd: int) -> bool:
    """不再盖在最上面，让到现在前台那个窗口后面。只取消置顶的话，它还压在所有普通窗口上面，人已经切去的游戏照样被它盖着。"""
    topmost(hwnd, False)
    front = user32().GetForegroundWindow() if live() else None
    if not front or front == hwnd or user32().GetWindowLongW(front, GWL_EXSTYLE) & WS_EX_TOPMOST:       # 前台那个自己就置顶的，已经在它上面了
        return False
    return bool(user32().SetWindowPos(hwnd, front, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE))


def zoomed(hwnd: int) -> bool:
    """系统说它最大化了没有。双击标题、贴到屏幕上边时，Windows 先来改大小，Qt 过一会儿才知道是最大化。"""
    return live() and bool(user32().IsZoomed(hwnd))


def add_frame(hwnd: int) -> bool:
    """给无边框的窗口补回系统边框：贴边分屏、拖边改大小、阴影和圆角都靠它。
    框架的 KitWindow 自己也做这一步，但没说「不激活」，小窗一弹出来就可能抢走游戏的焦点，所以小窗用这一份。"""
    if not live():
        return False
    lib = user32()
    lib.SetWindowLongW(hwnd, GWL_STYLE, lib.GetWindowLongW(hwnd, GWL_STYLE)
                       | WS_CAPTION | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_SYSMENU)
    corner = ctypes.c_int(DWMWCP_ROUND)
    ctypes.windll.dwmapi.DwmSetWindowAttribute(wintypes.HWND(hwnd), DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(corner),
                                               ctypes.sizeof(corner))
    return bool(lib.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                                 SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED | SWP_NOACTIVATE))


def _ex_style(hwnd: int, bits: int, on: bool) -> bool:
    lib = user32()
    old = lib.GetWindowLongW(hwnd, GWL_EXSTYLE)
    new = (old | bits) if on else (old & ~bits)
    if new != old:
        lib.SetWindowLongW(hwnd, GWL_EXSTYLE, ctypes.c_long(new).value)
    return lib.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF == new & 0xFFFFFFFF


def click_through(hwnd: int, on: bool, opacity: float = 1.0) -> bool:
    """鼠标穿过这个窗口，点到下面的游戏。穿透要靠分层属性，而分层窗口没设过透明度就整个不画，所以一起设上。"""
    if not live():
        return False
    done = _ex_style(hwnd, WS_EX_TRANSPARENT | (WS_EX_LAYERED if on else 0), on)
    if on:
        done = bool(user32().SetLayeredWindowAttributes(hwnd, 0, round(opacity * 255), LWA_ALPHA)) and done
    return done


def hide_from_capture(hwnd: int, on: bool) -> bool:
    return live() and bool(user32().SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE if on else WDA_NONE))


def windows_below(hwnd: int):
    """从 hwnd 往下数，看得见的顶层窗口：(句柄, 左, 上, 右, 下)，物理像素。"""
    if not live():
        return
    lib, cloaked = user32(), wintypes.DWORD()
    current = lib.GetWindow(hwnd, GW_HWNDNEXT)
    while current:
        if lib.IsWindowVisible(current) and not lib.IsIconic(current):
            ctypes.windll.dwmapi.DwmGetWindowAttribute(wintypes.HWND(current), DWMWA_CLOAKED, ctypes.byref(cloaked),
                                                       ctypes.sizeof(cloaked))
            if not cloaked.value and not lib.GetWindowLongW(current, GWL_EXSTYLE) & WS_EX_TRANSPARENT:
                rect = wintypes.RECT()
                if lib.GetWindowRect(current, ctypes.byref(rect)):
                    yield current, rect.left, rect.top, rect.right, rect.bottom
        current = lib.GetWindow(current, GW_HWNDNEXT)


def first_at(windows, x: int, y: int, skip=()) -> int:
    """windows 从上到下排好，返回盖住 (x, y) 的第一个窗口句柄，没有就是 0。纯计算，离屏也能测。"""
    for hwnd, left, top, right, bottom in windows:
        if hwnd not in skip and left <= x < right and top <= y < bottom:
            return hwnd
    return 0
