"""这台电脑现在是什么样：只问 Windows，再加手上现成的画面。不截图、不发键鼠、不读游戏的内存，也从不拦：问不出来的那一样不写。
要点的地方盖着谁（covering），也在这里问。

拿去和测过的比的是 tested.pc()。约定见 docs/spec/tested.md。Windows 的模块用到才装，首页打开时不等它们。
"""
from __future__ import annotations

import ctypes
from functools import lru_cache
import logging

logger = logging.getLogger(__name__)
# 在后台桌面里跑吗、游戏比软件高一级吗、截到的画面多大、游戏画面该有多大、屏幕多大、显示缩放百分之几、左右键对调没有、提高指针精确度开没开、自动 HDR 开没开
KEYS = ("child", "higher", "frame", "window", "screen", "scale", "swap", "accel", "hdr")
DENIED = 5                              # Windows 说「不许看」的编号


def look(manager, frame=None) -> dict:
    """{KEYS 里的一样: 值}。manager 是框架的 device_manager，frame 是现成的画面，没有就不写和画面有关的几样。一次几毫秒，还是放在后台线程里问。"""
    window = getattr(manager, "hwnd_window", None)
    hwnd = getattr(window, "hwnd", 0)                               # 游戏在后台桌面里时是 0：那边的窗口在这边没有编号
    asks = {"child": lambda: bool(manager.uses_child_session()) if manager is not None else None, "swap": _swapped, "accel": _accelerated}
    if hwnd:
        asks |= {"higher": lambda: _higher(hwnd), "scale": lambda: round(window.scaling * 100), "hdr": lambda: _auto_hdr(window.exe_full_path or "")}
    if frame is not None:
        asks |= {"frame": lambda: _pair(frame.shape[1], frame.shape[0]), "window": lambda: _pair(window.width, window.height)}
        if hwnd:
            asks["screen"] = lambda: _screen(hwnd)
    found = {}
    for name, ask in asks.items():
        try:
            if (value := ask()) is not None:
                found[name] = value
        except Exception:
            logger.debug("这台电脑的「%s」问不出来", name, exc_info=True)
    return found


def covering(window, x, y) -> str:
    """游戏画面里 (x, y) 这个像素上盖着别的程序：它叫什么。就是游戏自己的、问不出来的，是空的。window 是框架的 hwnd_window。

    截图只截游戏那一个窗口，盖在上面的看不见，可鼠标会点到它身上。只问不碰，也不读窗口标题：里面可能写着聊天对象。
    让鼠标穿过去的窗口（我们自己的小窗、框架画框的那层）Windows 本来就跳过。"""
    return _over(window, lambda: tuple(map(int, window.get_abs_cords(x, y))))


def in_front() -> str:
    """现在最前面的是哪个程序，问不出来是空的。只问是哪个程序，不读窗口标题。"""
    import win32gui
    import win32process
    top = win32gui.GetForegroundWindow()
    if not top:
        return ""
    try:
        return _program(win32process.GetWindowThreadProcessId(top)[1])
    except win32gui.error:                                          # 问的时候那个窗口正好关了
        return ""


def higher(window) -> bool:
    """游戏是管理员身份，软件不是：按键进不去，框架也不说。问不出来的报错。"""
    return _higher(window.hwnd)


def under_mouse(window) -> str:
    """鼠标现在停在哪个别的程序上。答法和 covering 一样。"""
    import win32gui
    return _over(window, win32gui.GetCursorPos)


def _over(window, spot):
    import win32gui
    import win32process
    hwnd = getattr(window, "hwnd", 0)
    if type(hwnd) is not int or not hwnd:
        return ""
    try:
        top = win32gui.GetAncestor(win32gui.WindowFromPoint(spot()), 2)          # GA_ROOT
        if not top or top == hwnd:
            return ""
        pid = win32process.GetWindowThreadProcessId(top)[1]
        if pid == _owner(hwnd):                                     # 游戏自己另开的窗口
            return ""
        if win32gui.GetClassName(top) in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
            return "任务栏"
    except (win32gui.error, OverflowError):                         # 问的时候那个窗口正好关了
        return ""
    return _program(pid)


def misfit(window, rule, auto=True):
    """游戏画面不是框架认的大小：(现在多大, 该改成多大, 点开始以后框架会不会替他改)。合适的、还没量到的是 None。rule 是 config 里的 supported_resolution。

    该改成多大，照框架缩窗口的算法（HwndWindow.try_resize_to）：主屏上连边框一起放得下的头一个。没有边框的它会先给加上，所以按加了算。
    全屏的、用户关了「自动缩放游戏窗口」的（auto）、一个都放不下的，它改不了。"""
    now = _pair(window.width, window.height)
    wide, high = map(int, rule["ratio"].split(":"))
    if now is None or abs(now[0] / now[1] * high / wide - 1) <= .01 and all(a >= b for a, b in zip(now, rule["min_size"])):
        return None
    size = ctypes.windll.user32.GetSystemMetrics
    edge = window.window_width - now[0], window.window_height - now[1]
    if edge == (0, 0):                                              # SM_CXFRAME、SM_CYFRAME、SM_CXPADDEDBORDER、SM_CYCAPTION
        edge = 2 * (size(32) + size(92)), size(4) + 2 * (size(33) + size(92))
    to = next((one for one in rule["resize_to"] if size(0) >= one[0] + edge[0] and size(1) >= one[1] + edge[1]), None)
    return now, to or tuple(rule["min_size"]), bool(to and auto and now != _screen(window.hwnd))


def _program(pid) -> str:
    import os
    import psutil
    if pid == os.getpid():
        return "ok-kibo"
    try:
        return psutil.Process(pid).name()
    except psutil.Error:
        return "别的程序"


def _pair(w, h):
    return (int(w), int(h)) if w and h else None


def _screen(hwnd):
    """游戏在哪块屏幕上，那块屏幕多大。"""
    import win32api
    left, top, right, bottom = win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd, 2))["Monitor"]
    return right - left, bottom - top


def _swapped():
    return bool(ctypes.windll.user32.GetSystemMetrics(23))          # SM_SWAPBUTTON


def _accelerated():
    values = (ctypes.c_int * 3)()
    return bool(values[2]) if ctypes.windll.user32.SystemParametersInfoW(3, 0, values, 0) else None          # SPI_GETMOUSE


def _owner(hwnd):
    import win32process
    return win32process.GetWindowThreadProcessId(hwnd)[1]


def _higher(hwnd):
    """游戏是管理员身份，软件不是：Windows 不让软件动它。"""
    return not ctypes.windll.shell32.IsUserAnAdmin() and bool(_elevated(_owner(hwnd)))


def _elevated(pid):
    """这个程序是不是管理员身份。只看它的身份，不碰它的内存。

    别的看得到、只有身份不许看的，一定比我们高。程序整个不许打开、打开了什么都不许看的说不准，可能是反作弊挡的，照样报错，当没问到。"""
    import pywintypes
    import win32api
    import win32process
    import win32security
    handle = win32api.OpenProcess(0x1000, False, pid)               # PROCESS_QUERY_LIMITED_INFORMATION
    try:
        token = win32security.OpenProcessToken(handle, win32security.TOKEN_QUERY)
    except pywintypes.error as error:
        if error.winerror == DENIED:
            win32process.GetProcessTimes(handle)                    # 同一个编号连几点开的都看不到，就报错
            return True
        raise
    finally:
        handle.Close()
    try:
        return bool(win32security.GetTokenInformation(token, win32security.TokenElevation))
    finally:
        token.Close()


def _auto_hdr(path):
    """Windows 设置里自动 HDR 开没开。读的是设置，没有 HDR 的屏幕也可能写着开。"""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\DirectX\UserGpuPreferences") as key:
            return _hdr_of(path, winreg.QueryInfoKey(key)[2])
    except FileNotFoundError:
        return False


@lru_cache(maxsize=4)
def _hdr_of(path, _changed):
    """设置没动过就用上次的：框架问一次就写一行日志，首页十秒问一次。"""
    from ok.util.gpu_driver_settings import is_auto_hdr_enabled
    return is_auto_hdr_enabled(path or None)
