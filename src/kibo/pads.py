"""有没有接着手柄、这几秒在不在动。只问 Windows，不收按键、不发按键、不震动，也不碰游戏。

在后台跑的时候，手柄会连后台那个游戏一起控制（用户反馈，2026-12-24），所以首页要提醒。约定见 docs/spec/ui-shell.md 的「接着手柄」。
两条路都问，有的手柄只在其中一条里出现：
    listed()   Windows 认得的手柄、摇杆的名字。各种牌子都在，但看不出动没动
    sticks()   Xbox 那一类四个位置的按键和摇杆。PS 手柄读不到
没有插真手柄试过。软件不在最前面时 sticks() 也许读到全是零，那就当没动。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from functools import cache
import logging
from typing import NamedTuple

logger = logging.getLogger("ok.kibo.pads")         # 用这个名字才进日志文件
EVERY_S = 2.                           # 隔这么久才问一次
OLD_S = 6.                             # 上一眼比这还早，就不拿来比动没动
DEAD, PRESS = 8000, 30                 # 摇杆（满的是 32768）、扳机（满的是 255）过了这么多才算推着、扣着
LIST, NAME, FAILED = 0x2000000B, 0x20000007, 0xFFFFFFFF
HID, DESKTOP, STICKS = 2, 1, (4, 5)    # 不是鼠标键盘的那类设备；用途页「桌面」里，4 是摇杆、5 是手柄


class Stick(NamedTuple):
    packet: int                        # 一有变化系统就加一
    pressed: bool                      # 有键按着，或者扣着扳机
    tilt: int                          # 两根摇杆推得最远的那一下


class _Device(ctypes.Structure):
    _fields_ = [("handle", wintypes.HANDLE), ("kind", wintypes.DWORD)]


class _About(ctypes.Structure):
    """RID_DEVICE_INFO。它是几种设备共用的，后面补到最长的那种那么大。"""
    _fields_ = [("size", wintypes.DWORD), ("kind", wintypes.DWORD), ("vendor", wintypes.DWORD), ("product", wintypes.DWORD),
                ("version", wintypes.DWORD), ("page", wintypes.USHORT), ("usage", wintypes.USHORT), ("rest", wintypes.DWORD * 2)]


class _State(ctypes.Structure):
    """XINPUT_STATE。"""
    _fields_ = [("packet", wintypes.DWORD), ("buttons", wintypes.WORD), ("left", ctypes.c_ubyte), ("right", ctypes.c_ubyte),
                ("lx", ctypes.c_short), ("ly", ctypes.c_short), ("rx", ctypes.c_short), ("ry", ctypes.c_short)]


@cache
def _user32():
    dll = ctypes.WinDLL("user32")
    dll.GetRawInputDeviceList.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
    dll.GetRawInputDeviceInfoW.argtypes = [wintypes.HANDLE, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p]
    dll.GetRawInputDeviceList.restype = dll.GetRawInputDeviceInfoW.restype = wintypes.UINT
    return dll


@cache
def _xinput():
    dll = ctypes.WinDLL("xinput1_4")
    dll.XInputGetState.argtypes, dll.XInputGetState.restype = [wintypes.DWORD, ctypes.c_void_p], wintypes.DWORD
    return dll


def listed() -> list[str]:
    """接着的手柄、摇杆，一个一个名字。"""
    dll, count, size = _user32(), wintypes.UINT(), ctypes.sizeof(_Device)
    if dll.GetRawInputDeviceList(None, ctypes.byref(count), size) == FAILED:
        raise OSError("问不出接着哪些设备")
    rows = (_Device * max(1, count.value))()
    have = dll.GetRawInputDeviceList(rows, ctypes.byref(count), size) if count.value else 0
    if have == FAILED:                                         # 正好在这一下插了一个。两秒后再看
        raise OSError("问不出接着哪些设备")
    names = []
    for row in rows[:have]:
        about = _About(size=ctypes.sizeof(_About))
        if row.kind != HID or dll.GetRawInputDeviceInfoW(row.handle, LIST, ctypes.byref(about), ctypes.byref(wintypes.UINT(about.size))) in (0, FAILED):
            continue
        if about.page == DESKTOP and about.usage in STICKS:
            name = ctypes.create_unicode_buffer(512)
            dll.GetRawInputDeviceInfoW(row.handle, NAME, name, ctypes.byref(wintypes.UINT(len(name))))
            names.append(name.value)
    return names


def sticks() -> dict[int, Stick]:
    """Xbox 那一类的：第几个位置 → 现在的样子。"""
    dll, found = _xinput(), {}
    for slot in range(4):
        state = _State()
        if dll.XInputGetState(slot, ctypes.byref(state)) == 0:
            found[slot] = Stick(state.packet, bool(state.buttons) or max(state.left, state.right) > PRESS,
                                max(abs(one) for one in (state.lx, state.ly, state.rx, state.ry)))
    return found


class Pads:
    """界面的定时器每一拍都来问，两秒才真的看一次。"""

    def __init__(self):
        self.at, self.said, self.was = None, "", {}
        self._broken = set()

    def __call__(self, clock: float) -> str:
        """空的 没接着；on 接着，没动；move 在动；blind 接着，但有一个看不出动没动。clock 是单调时钟。"""
        if self.at is not None and clock - self.at < EVERY_S:
            return self.said
        names, now = self._ask("名单", listed, []), self._ask("按键", sticks, {})
        was = self.was if self.at is not None and clock - self.at <= OLD_S else {}
        self.at, self.was = clock, now
        if any(slot in was and was[slot].packet != one.packet and (one.pressed or one.tilt > DEAD) for slot, one in now.items()):
            self.said = "move"
        elif names and not now or any("IG_" not in name.upper() for name in names):        # 名字里带 IG_ 的，sticks() 才读得到
            self.said = "blind"
        else:
            self.said = "on" if now else ""
        return self.said

    def _ask(self, what, ask, none):
        """问不出来就当没有。同一样只记一次。"""
        try:
            return ask()
        except Exception:
            if what not in self._broken:
                self._broken.add(what)
                logger.warning("看不出接没接手柄（%s），当作没接", what, exc_info=True)
            return none
