"""小窗盖在游戏上时要不要保护、怎么保护。先是纯判断，再是一秒一次的执行。

结论来自框架源码，tests/test_floating_capture.py 盯着那几处：
- 游戏在后台桌面里跑：截图和鼠标都在那边，用户桌面上的窗口怎么放都截不到、点不到。
- WGC、BitBlt、BitBlt_RenderFull：只截游戏那一个窗口，盖在上面的不会进画面；
  但鼠标是真的移过去点的，盖在上面的窗口会把这一下接走。
- DXGI、ForegroundBitBlt、mss：截的是屏幕，盖着什么就截到什么。
"""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QObject, QRect, QTimer

from src.ui import native

SCREEN_GRABS = ("DXGI", "ForegroundBitBlt", "Foreground BitBlt", "Foreground", "LosslessScaling", "Lossless Scaling", "mss")


@dataclass(frozen=True)
class Guard:
    through: bool = False   # 鼠标穿过这个小窗
    hidden: bool = False    # 截屏幕的方式截不到它


def decide(*, child_session: bool, capture: str, running: bool, covers: bool) -> Guard:
    if child_session or not covers:
        return Guard()
    # 不一直躲着截屏：玩家截图求助、录屏时小窗会是空的。真的在用截屏幕的方式时才躲。
    return Guard(through=bool(running), hidden=capture in SCREEN_GRABS)


def game_rect(window) -> QRect:
    """框架记着的游戏画面位置，物理像素。"""
    if window is None or not getattr(window, "exists", False):
        return QRect()
    return QRect(int(window.x), int(window.y), int(window.width), int(window.height))


def frame_rect(frame) -> QRect:
    """小窗的位置，物理像素。离屏时没有真的句柄，按缩放换算。"""
    if native.live():
        from ctypes import byref, wintypes
        rect = wintypes.RECT()
        native.user32().GetWindowRect(int(frame.winId()), byref(rect))
        return QRect(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)
    ratio, area = frame.devicePixelRatioF(), frame.geometry()
    return QRect(round(area.x() * ratio), round(area.y() * ratio), round(area.width() * ratio), round(area.height() * ratio))


class GuardTimer(QObject):
    """任务在用户自己的桌面上操作游戏时，每秒看一次有没有小窗挡着。小窗挪动时也会马上看一次。"""

    def __init__(self, host, devices, executor):
        super().__init__(host)
        self.host, self.devices, self.executor = host, devices, executor
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.check)
        self.timer.start()

    def check(self) -> None:
        pages = self.host.outside()
        if not pages:
            return
        child = bool(self.devices.uses_child_session())
        game = QRect() if child else game_rect(self.devices.hwnd_window)
        capture = str(self.devices.get_preferred_capture() or "")
        running = getattr(self.executor, "current_task", None) is not None and not getattr(self.executor, "paused", False)
        for page in pages:
            frame = self.host.frame_of(page)
            covers = frame.isVisible() and not frame.isMinimized() and frame_rect(frame).intersects(game)
            guard = decide(child_session=child, capture=capture, running=running, covers=covers)
            frame.set_guard(guard.through, guard.hidden)
