"""子会话输入助手：在 ok 子会话里以管理员身份运行，只做按键和鼠标相对移动。

为什么需要：游戏在子会话里以较高权限运行，ok 的子会话代理是普通权限，它发的键鼠会被 Windows（UIPI）拦掉；
ok 的「以管理员运行代理」又会变成 SYSTEM 身份连不上。所以由跑图/AI 操控任务通过 ok 代理把本脚本启动进子会话，
本脚本自己申请管理员身份（UAC），再按任务的命令发键鼠。

安全：只监听 127.0.0.1，随机口令；只有 ping / key_down / key_up / tap / move_relative / click / hover / drag / card_page / launcher_click / launcher_off / wake / release_all / quit；
wake 是游戏画面在动、却一下按键都不理的时候用的：松一遍键，让最前面离开游戏一下再回来。只在后台桌面里，不点鼠标；用户自己的桌面上一律不做。
card_page 仅在本连接已受限打开 G 时按序核对左栏，不接受任意鼠标位置、方向或滚动量。
click / hover（只把鼠标停过去，不点）/ drag（拖动地图）只能在游戏窗口客户区内（按 0–1 比例坐标，助手自己找游戏窗口换算）；不能输入文字或启动程序。连接断开、或有键按着但 2 秒没收到命令，就松开所有键。
只由勾选了「我已了解键鼠模拟的封号风险」的任务启动（见 CLAUDE.md 安全分层）。

这里另有一样 OwnInput：游戏开在用户自己的桌面上时，战斗、投卡从它出去。跑在软件自己的进程里，不监听、不起进程、不是管理员助手。
"""
from __future__ import annotations

import atexit
import json
import math
import os
import secrets
import socket
import sys
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path

# Keep the spelling used to launch the checkout.  ``resolve()`` follows the
# desktop junction to H: and makes the framework project hash select a
# different child-session registration from the host process.
ROOT = Path(__file__).absolute().parents[2]
STATE_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "ok-kibo"
CONN_FILE = STATE_DIR / "child_input.json"
LOG_FILE = STATE_DIR / "child_input.log"
MUTEX = "Local\\ok-kibo-child-input"
HOLD_TIMEOUT = 2.0      # 有键按着时，多久没命令就全部松开
MAX_TAP = 1.8
TAP_SLACK = .15
IDLE_EXIT = 600.0       # 没有任何连接多久后自己退出
FIRST_CONNECT = 60.0    # 启动后多久没人连就退出
COMMANDS = {"ping", "key_down", "key_up", "tap", "move_relative", "click", "hover", "drag", "card_page", "launcher_click", "launcher_off", "wake", "release_all", "quit"}
ALT_S = .4, .15          # 按住 Alt 露出鼠标：按下多久再点、点完多久再松
WAKE_S, WAKE_MOST_S = .35, .7       # wake：最前面离开游戏多久；请一次最前面最多等多久。加起来不到两秒：主程序三秒等不到回话，就当助手断了
VERSION = 17  # 会请不理按键的游戏重新接一回（wake）。第 16 版起点一下可以带着 Alt：大世界里露出鼠标用。第 15 版起能把鼠标停在一处不点：家园里看奇波的卡用；帮着关启动器。第 14 版有过两种，各只会其中一样。第 13 版起按真实像素看窗口。第 12 版起点一下也可以带时限，晚了就不点：关头一次抓到的介绍页用。第 11 版起认得「~」，按下可以带时限：投星结卡用
GAME_CLASS = "UnityWndClass"

WALK_TAP_KEYS = {"w", "s"}
WALK_TAP_MIN = .08
WALK_TAP_MAX = .24
WALK_TAP_SINGLE = .03
WALK_MOVE_MAX = 900
WALK_EXPIRY_MAX = .65

VK = {"space": 0x20, "shift": 0x10, "lshift": 0xA0, "ctrl": 0x11, "alt": 0x12, "esc": 0x1B, "escape": 0x1B,
      "tab": 0x09, "enter": 0x0D, "return": 0x0D, "capslock": 0x14, "up": 0x26, "down": 0x28, "left": 0x25,
      "right": 0x27, "`": 0xC0}
VK.update({f"f{i}": 0x6F + i for i in range(1, 13)})
EXTENDED = {0x26, 0x28, 0x25, 0x27}
BUTTONS = {"mouse_left": 0x01, "mouse_right": 0x02, "mouse_middle": 0x04}               # 战斗用，按在指针现在的位置
BUTTON_EVENTS = {0x01: (0x0002, 0x0004), 0x02: (0x0008, 0x0010), 0x04: (0x0020, 0x0040)}     # 虚拟键码 → (按下, 松开)
MODS = {"alt": 0x12, "ctrl": 0x11, "shift": 0x10, "win": 0x5B, "right_win": 0x5C}        # 按着哪个，游戏就可能不理别的键


def vk_code(key) -> int:
    """任务里的键名 → 虚拟键码；未知键名抛 ValueError。"""
    name = str(key).strip().lower()
    if name in VK:
        return VK[name]
    if len(name) == 1 and (name.isascii() and (name.isalpha() or name.isdigit())):
        return ord(name.upper())
    raise ValueError(f"不支持的按键：{key}")



def runtime_pythonw(project_dir):
    """和当前 ok-kibo 同一个 Python 的 pythonw.exe。

    安装版的 Python 在 data/apps/ok-kibo/python/，没有 .venv（1.0.3 实测子会话输入助手因此启动失败，
    报 FileNotFoundError）。开发环境的 sys.executable 就在 .venv/Scripts 里。Claude 2026-12-10"""
    import sys
    here = Path(sys.executable).resolve().parent
    for candidate in (here / "pythonw.exe", Path(project_dir) / ".venv" / "Scripts" / "pythonw.exe",
                      here / "python.exe"):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("找不到 pythonw.exe，无法启动子会话输入助手")

@contextmanager
def _pressed_button(check, change):
    """按下前先确认。即使中途失去焦点或抛错也必须尝试释放。"""
    check()
    try:
        change(True)
        yield
    finally:
        change(False)


class TooLate(ValueError):
    """过了时限，没有按。画面可能已经不是主程序刚才看的那张。"""


def close_crash_boxes():
    """关掉后台桌面里别的程序崩了弹出来的「停止工作」：它盖在游戏中间，鼠标就按不到游戏上（12-23 验收时碰到，跟着系统启动的 QuickLook 崩了，打奇波停在第一处）。
    只认 Windows 自己的报错程序，只发普通的关闭。游戏和我们的助手崩了不归这里：那两样有人接着管（game_launcher、helpers_alive）。
    用户自己桌面上的一律不碰。返回关了谁的。"""
    import ctypes
    import psutil
    import win32gui
    import win32process
    from src.kibo.game_locale import game_exe
    if _session_id() in (None, int(ctypes.windll.kernel32.WTSGetActiveConsoleSessionId())):
        return []
    closed = []

    def look(hwnd, _):
        if win32gui.GetClassName(hwnd) != "#32770" or not win32gui.IsWindowVisible(hwnd):
            return
        try:
            box = psutil.Process(win32process.GetWindowThreadProcessId(hwnd)[1])
            if box.name().lower() != "werfault.exe":
                return
            fell = box.parent()                 # 报错程序是崩掉的那个叫起来的
            name = fell.name() if fell is not None else ""
        except psutil.Error:
            return
        if not name.lower().startswith("python") and not game_exe(name):
            win32gui.PostMessage(hwnd, 0x0010, 0, 0)        # WM_CLOSE
            closed.append(name)
    win32gui.EnumWindows(look, None)
    return closed


class SendInputBackend:
    """真正发键鼠。子会话里的助手进程用它；自己的桌面上用下面的 OwnBackend。"""
    MISSING = "子会话里没找到游戏窗口"

    def __init__(self):
        import ctypes
        self.user32 = ctypes.windll.user32
        self.closed = []  # 最近一次启动器点击前关掉的外部窗口类名

    def key(self, vk, down):
        if vk in BUTTON_EVENTS:
            if down:
                self._over_game()
            self.user32.mouse_event(BUTTON_EVENTS[vk][0 if down else 1], 0, 0, 0, 0)
            return
        scan = self.user32.MapVirtualKeyW(vk, 0)
        flags = (0 if down else 2) | (1 if vk in EXTENDED else 0)
        self.user32.keybd_event(vk, scan, flags, 0)

    def move_relative(self, dx, dy):
        from src.kibo.camera import move_mouse_relative
        move_mouse_relative(int(dx), int(dy))

    def _handle(self):
        """游戏窗口的号，还没核对是不是它。"""
        return self.user32.FindWindowW(GAME_CLASS, None)

    def _window(self) -> int:
        """游戏窗口的号，核对过是游戏的程序。不是就报错。"""
        import ctypes
        import psutil
        from ctypes import wintypes
        from src.kibo.game_locale import game_exe
        u, hwnd, pid = self.user32, self._handle(), wintypes.DWORD()
        if hwnd:
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        try:
            name = psutil.Process(pid.value).name() if pid.value else ""
        except psutil.Error:
            name = ""
        if not game_exe(name):
            raise ValueError(self.MISSING)
        return hwnd

    def _game_point(self, nx, ny, expected_window=None):
        """游戏窗口客户区内 (nx, ny)（0–1）→ 屏幕坐标。找不到游戏窗口就报错。"""
        import ctypes
        from ctypes import wintypes
        u, hwnd, rect = self.user32, self._window(), wintypes.RECT()
        if not u.GetClientRect(hwnd, ctypes.byref(rect)) or min(rect.right, rect.bottom) <= 0:
            raise ValueError("游戏窗口尺寸异常")
        if expected_window is not None and (expected_window != [hwnd, rect.right, rect.bottom]
                                            or u.GetForegroundWindow() != hwnd or u.IsIconic(hwnd)):
            raise ValueError("游戏窗口、前台或尺寸已变化")
        point = wintypes.POINT(min(rect.right-1, round(rect.right * nx)),
                               min(rect.bottom-1, round(rect.bottom * ny)))
        if not u.ClientToScreen(hwnd, ctypes.byref(point)):
            raise ValueError("游戏窗口坐标无效")
        return point.x, point.y

    def _over_game(self):
        """鼠标键按在指针现在的位置：前台必须是游戏，指针必须在它的画面里，没有别的窗口盖着。"""
        import ctypes
        from ctypes import wintypes
        (left, top), (right, bottom) = self._game_point(0., 0.), self._game_point(1., 1.)
        u, cursor, hwnd = self.user32, wintypes.POINT(), self._handle()
        if (u.GetForegroundWindow() != hwnd or not u.GetCursorPos(ctypes.byref(cursor))
                or not (left <= cursor.x <= right and top <= cursor.y <= bottom) or u.WindowFromPoint(cursor) != hwnd):
            raise ValueError("鼠标不在游戏画面里，没有按" + self._whose_window(cursor, hwnd))

    def _whose_window(self, cursor, game):
        """指针底下是别的程序的窗口时，说清是谁，用户好去关。只说程序名，窗口标题里可能有聊天对象之类的。"""
        import psutil
        import win32gui
        import win32process
        try:
            root = win32gui.GetAncestor(win32gui.WindowFromPoint((cursor.x, cursor.y)), 2)
            if not root or root == game:
                return ""
            pid = win32process.GetWindowThreadProcessId(root)[1]
            if pid == os.getpid():                  # 说「python」「ok-kibo.exe」他对不上号
                return "。挡在上面的是 ok-kibo 的小窗"
            return f"。挡在上面的是「{psutil.Process(pid).name()}」的窗口"
        except (psutil.Error, win32gui.error, OverflowError):
            return ""

    def _seen(self, hwnd) -> dict:
        """游戏不理按键的时候，Windows 这边看到的样子，只看不动：最前面是谁（只说窗口种类和程序名，不读标题），
        Windows 当不当游戏没反应，它收不收输入、键盘焦点在不在它身上，哪些键正按着。"""
        import ctypes
        import psutil
        import win32gui
        from ctypes import wintypes

        class Threads(ctypes.Structure):
            _fields_ = (("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                        *((name, wintypes.HWND) for name in ("hwndActive", "hwndFocus", "hwndCapture", "hwndMenuOwner", "hwndMoveSize", "hwndCaret")),
                        ("rcCaret", wintypes.RECT))
        u, front, pid = self.user32, self.user32.GetForegroundWindow(), wintypes.DWORD()
        seen = {"front": "game" if front == hwnd else "other" if front else "none", "hung": bool(u.IsHungAppWindow(hwnd)), "enabled": bool(u.IsWindowEnabled(hwnd)),
                "keys": [name for name, vk in {**MODS, **BUTTONS, **{name: vk for name, vk in VK.items() if name not in ("lshift", "escape", "return")},
                                               **{chr(vk).lower(): vk for vk in (*range(0x30, 0x3A), *range(0x41, 0x5B))}}.items() if u.GetAsyncKeyState(vk) & 0x8000]}
        info = Threads(ctypes.sizeof(Threads))
        seen["focus"] = u.GetGUIThreadInfo(u.GetWindowThreadProcessId(hwnd, None), ctypes.byref(info)) != 0 and info.hwndFocus == hwnd
        if seen["front"] == "other":
            seen["front_class"] = seen["front_exe"] = ""
            with suppress(Exception):               # 问的工夫里那个窗口可能没了：pywintypes.error 不是 OSError，漏出去这条连接就断了
                seen["front_class"] = str(win32gui.GetClassName(front))[:60]
                u.GetWindowThreadProcessId(front, ctypes.byref(pid))
                seen["front_exe"] = psutil.Process(pid.value).name()
        return seen

    def _raise(self, hwnd) -> bool:
        """让这个窗口到最前面。Windows 只让刚有过输入的程序换最前面的：头一回不肯，就和框架请游戏回来时一样，点一下 Alt。"""
        u, until, asked = self.user32, time.monotonic() + WAKE_MOST_S, False
        while u.GetForegroundWindow() != hwnd:
            if time.monotonic() >= until:
                return False
            u.SetForegroundWindow(hwnd)
            time.sleep(.05)
            if not asked and u.GetForegroundWindow() != hwnd:
                asked = True
                try:
                    self.key(0x12, True)
                finally:
                    self.key(0x12, False)
        return True

    def wake(self, session) -> dict:
        """后台桌面里的游戏画面在动、按键却一下都不理：把用到的键全松一遍，再让最前面离开它一下（换到自己开的 1×1 小窗）、马上回来。
        电脑卡住的时候，Windows 会拿一个替身盖住游戏，松键、「你又在最前面了」这些话可能丢了，它就一直当自己不在前面、或者还按着什么。
        不点鼠标，除了 _raise 里那一下 Alt 不按任何键。session 是主程序认的后台桌面，和自己待的对不上、是用户坐着的那个桌面，都不做。
        返回动手以前看到的样子，加上 left（离开过没有）、back（回来没有）。"""
        import ctypes
        import win32gui
        ours = _session_id()
        if ours is None or ours != session or ours == int(ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()):
            raise ValueError("不在后台桌面里，没有动")
        hwnd = self._window()
        seen = {**self._seen(hwnd), "left": False}
        if not seen["hung"]:                        # 真没反应的，换了也收不到
            self._lift()
            mine = 0
            try:
                mine = win32gui.CreateWindowEx(0x80, "STATIC", "", 0x80000000, 0, 0, 1, 1, 0, 0, 0, None)        # 工具窗、没有边框，任务栏上不出现
                win32gui.ShowWindow(mine, 4)        # 露出来，先不抢
                left, until = self._raise(mine), time.monotonic() + WAKE_S
                while left and time.monotonic() < until:
                    win32gui.PumpWaitingMessages()
                    time.sleep(.05)
                seen["left"] = left
            except Exception as error:              # pywintypes.error 不是 OSError
                seen["why"] = type(error).__name__
            finally:
                self._raise(hwnd)                   # 先请游戏回来再收小窗：反过来的话，最前面会空一下、或者轮到别的窗口
                if mine:
                    with suppress(Exception):
                        win32gui.DestroyWindow(mine)
            self._lift()                            # 刚才那一眼里按着的，这回是送到游戏手里松的
        return {**seen, "back": self.user32.GetForegroundWindow() == hwnd}

    def _lift(self):
        """用到的键都补松一遍，不管按没按着。鼠标键、Win 键只松真按着的：没按着却来一个松开，说不准别人当成什么。"""
        for vk in {*VK.values(), *range(0x30, 0x3A), *range(0x41, 0x5B)}:
            self.key(vk, False)
        for vk in (*BUTTONS.values(), MODS["win"], MODS["right_win"]):
            if self.user32.GetAsyncKeyState(vk) & 0x8000:
                self.key(vk, False)

    def guard_window(self, expected_window):
        return self._game_point(0., 0., expected_window)

    def _mouse_guard(self, x, y, expected_window, point):
        if expected_window is None:
            return
        import ctypes
        from ctypes import wintypes
        cursor = wintypes.POINT()
        fresh = self._game_point(x, y, expected_window)
        if (max(abs(a-b) for a, b in zip(fresh, point)) > 1
                or not self.user32.GetCursorPos(ctypes.byref(cursor))
                or max(abs(cursor.x-point[0]), abs(cursor.y-point[1])) > 2):
            raise ValueError("游戏窗口或鼠标位置已变化")

    def card_page(self, action, window, previous, expires):
        """只在子会话游戏左栏悬停或滚动一格，不发送鼠标按键。"""
        import ctypes
        from ctypes import wintypes
        x, y = 190/1920, .5
        if (window is None or window[2] < 720 or window[1]*9 != window[2]*16
                or action not in ("card_hover", "card_down", "card_back")):
            raise ValueError("星结卡窗口或动作无效")
        point = self._game_point(x, y, window)
        u = self.user32

        class LastInput(ctypes.Structure):
            _fields_ = (("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD))

        def latest():
            record = LastInput(ctypes.sizeof(LastInput), 0)
            if not u.GetLastInputInfo(ctypes.byref(record)):
                raise ValueError("无法核实子会话输入时间")
            return record.dwTime

        def verify():
            if (u.WindowFromPoint(wintypes.POINT(*point)) != window[0]
                    or any(u.GetAsyncKeyState(key) & 0x8000 for key in (1, 2, 4, 5, 6, 16, 17, 18))
                    or not 0 < expires-time.monotonic() <= 2.):
                raise ValueError("左栏有遮挡、按键或请求已过期")

        verify()
        if action == "card_hover":
            self._move_abs(*point)
            time.sleep(.08)
        else:
            if previous != (point, latest()):
                raise ValueError("左栏位置变化或用户接管")
            self._mouse_guard(x, y, window, point)
            verify()
            if latest() != previous[1]:
                raise ValueError("用户已接管")
            u.mouse_event(0x0800, 0, 0, -120 if action == "card_down" else 120, 0)
        input_time = latest()
        self._mouse_guard(x, y, window, point)
        verify()
        if latest() != input_time:
            raise ValueError("用户已接管")
        return point, input_time

    def _launcher_snapshot(self, expected_window):
        """读取并核对启动器窗口，点击前再次确认窗口绑定。"""
        import ctypes
        import win32gui
        import win32process
        import psutil
        from ctypes import wintypes

        if not _valid_walk_window(expected_window):
            raise ValueError("\u542f\u52a8\u5668\u7a97\u53e3\u8eab\u4efd\u65e0\u6548")
        hwnd, expected_width, expected_height = expected_window
        if not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
            raise ValueError("\u542f\u52a8\u5668\u7a97\u53e3\u4e0d\u5b58\u5728\u6216\u4e0d\u53ef\u89c1")
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        try:
            process_name = psutil.Process(pid).name().lower()
        except psutil.Error:
            process_name = ""
        if process_name != "launcher.exe":
            raise ValueError("\u76ee\u6807\u7a97\u53e3\u4e0d\u662f\u5b98\u65b9\u542f\u52a8\u5668")
        sid = wintypes.DWORD()
        if not ctypes.windll.kernel32.ProcessIdToSessionId(pid, ctypes.byref(sid)):
            raise ValueError("\u65e0\u6cd5\u6838\u5bf9\u542f\u52a8\u5668\u4f1a\u8bdd")
        current_session = _session_id()
        if current_session is None or int(sid.value) != current_session:
            raise ValueError("\u542f\u52a8\u5668\u4e0d\u5728\u5f53\u524d\u5b50\u4f1a\u8bdd")
        rect = win32gui.GetClientRect(hwnd)
        width, height = rect[2] - rect[0], rect[3] - rect[1]
        if (width, height) != (expected_width, expected_height):
            raise ValueError("\u542f\u52a8\u5668\u7a97\u53e3\u5c3a\u5bf8\u5df2\u53d8\u5316")
        if win32gui.IsIconic(hwnd) or not win32gui.IsWindowEnabled(hwnd):
            raise ValueError("\u542f\u52a8\u5668\u7a97\u53e3\u4e0d\u53ef\u8f93\u5165")
        popup = win32gui.GetWindow(hwnd, 6)  # GW_ENABLEDPOPUP
        if _owned_popup(hwnd, popup):
            try:  # 只报窗口种类、是否可见和大小，不读标题和文字
                box = win32gui.GetWindowRect(popup)
                note = _popup_note(win32gui.GetClassName(popup), win32gui.IsWindowVisible(popup),
                                   box[2] - box[0], box[3] - box[1])
            except Exception as error:
                note = f"（句柄={'空' if not popup else '有'} 读取失败={type(error).__name__}）"
            raise ValueError("\u542f\u52a8\u5668\u5b58\u5728\u672a\u786e\u8ba4\u5f39\u7a97" + note)
        try:
            cloaked = ctypes.c_int()
            result = ctypes.windll.dwmapi.DwmGetWindowAttribute(
                hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            if result == 0 and cloaked.value:
                raise ValueError("\u542f\u52a8\u5668\u7a97\u53e3\u5df2\u88ab\u9690\u85cf")
        except (AttributeError, OSError):
            pass
        # 主人 2026-12-21：启动器以外的窗口不看。前台是谁不再检查，按钮有没有被盖住由命中测试决定。
        return hwnd, width, height

    def _launcher_point(self, hwnd, width, height, nx, ny):
        import win32gui
        x = min(width - 1, max(0, round(width * nx)))
        y = min(height - 1, max(0, round(height * ny)))
        return win32gui.ClientToScreen(hwnd, (x, y))

    def _launcher_blockers(self, hwnd, width, height, nx, ny):
        import win32gui
        center = self._launcher_point(hwnd, width, height, nx, ny)
        samples = [center]
        for dx, dy in ((.010, .008), (-.010, .008), (.010, -.008), (-.010, -.008)):
            samples.append(self._launcher_point(hwnd, width, height, nx + dx, ny + dy))
        blockers = []
        for point in samples:
            hit = win32gui.WindowFromPoint(point)
            root = win32gui.GetAncestor(hit, 2) if hit else 0  # GA_ROOT
            if root != hwnd and root not in blockers:
                blockers.append(root)
        return center, blockers

    def _close_blocker(self, root):
        """关掉盖住「启动游戏」的外部窗口。只发普通关闭消息，不结束进程；不该关的窗口报错停下。"""
        import ctypes
        import win32gui
        import win32process
        import psutil
        from ctypes import wintypes
        covered = "\u542f\u52a8\u6e38\u620f\u6309\u94ae\u4f4d\u7f6e\u88ab\u5176\u5b83\u7a97\u53e3\u906e\u6321"
        if not root or not win32gui.IsWindow(root):
            raise ValueError(covered)
        _, pid = win32process.GetWindowThreadProcessId(root)
        try:
            name = psutil.Process(pid).name()
        except psutil.Error:
            name = ""
        sid = wintypes.DWORD()
        same = bool(ctypes.windll.kernel32.ProcessIdToSessionId(pid, ctypes.byref(sid))) \
            and _session_id() is not None and int(sid.value) == _session_id() \
            and int(sid.value) != int(ctypes.windll.kernel32.WTSGetActiveConsoleSessionId())  # 绝不关主人桌面会话里的窗口
        cls = win32gui.GetClassName(root)
        action = _blocker_action(cls, name, same)
        if action != "close":
            raise ValueError(action)
        win32gui.PostMessage(root, 0x0010, 0, 0)  # WM_CLOSE
        return cls

    def _launcher_hit_test(self, hwnd, width, height, nx, ny, *, clear=False):
        """按钮中心和四周五个点都必须落在启动器窗口上。

        clear=True 只用在还没有任何鼠标动作之前：按钮被外部窗口盖住时把它关掉再测，最多三轮。
        """
        center, blockers = self._launcher_blockers(hwnd, width, height, nx, ny)
        for _ in range(3 if clear else 0):
            if not blockers:
                break
            for root in blockers:
                self.closed.append(self._close_blocker(root))
            time.sleep(.8)
            center, blockers = self._launcher_blockers(hwnd, width, height, nx, ny)
        if blockers:
            raise ValueError("\u542f\u52a8\u6e38\u620f\u6309\u94ae\u4f4d\u7f6e\u88ab\u5176\u5b83\u7a97\u53e3\u906e\u6321")
        return center

    def launcher_click(self, nx, ny, expected_window, expires):
        """在已核验的启动器窗口内执行一次受保护点击。"""
        import ctypes
        from ctypes import wintypes
        if not (isinstance(nx, (int, float)) and isinstance(ny, (int, float))
                and 0 < nx < 1 and 0 < ny < 1 and _valid_launcher_expiry(expires)):
            raise ValueError("\u542f\u52a8\u5668\u70b9\u51fb\u8bf7\u6c42\u65e0\u6548")
        hwnd, width, height = self._launcher_snapshot(expected_window)
        self.closed = []
        point = self._launcher_hit_test(hwnd, width, height, nx, ny, clear=True)
        if any(self.user32.GetAsyncKeyState(key) & 0x8000
               for key in (1, 2, 4, 5, 6, 16, 17, 18)):
            raise ValueError("\u68c0\u6d4b\u5230\u7528\u6237\u8f93\u5165\uff0c\u505c\u6b62\u542f\u52a8\u5668\u70b9\u51fb")
        cursor = wintypes.POINT()
        self._move_abs(*point)
        if not self.user32.GetCursorPos(ctypes.byref(cursor)) \
                or max(abs(cursor.x-point[0]), abs(cursor.y-point[1])) > 2:
            raise ValueError("\u542f\u52a8\u5668\u70b9\u51fb\u524d\u9f20\u6807\u4f4d\u7f6e\u672a\u786e\u8ba4")
        hwnd2, width2, height2 = self._launcher_snapshot(expected_window)
        if hwnd2 != hwnd or (width2, height2) != (width, height):
            raise ValueError("\u542f\u52a8\u5668\u7a97\u53e3\u5728\u70b9\u51fb\u524d\u53d1\u751f\u53d8\u5316")
        self._launcher_hit_test(hwnd, width, height, nx, ny)
        # 关遮挡窗口要等几轮，主程序按画面复核过的请求只有 2 秒有效：过期就不点，由主程序重新看画面再发。
        if not time.monotonic() < float(expires):
            raise ValueError("\u542f\u52a8\u5668\u70b9\u51fb\u8bf7\u6c42\u5df2\u8fc7\u671f")
        down = False
        try:
            self.user32.mouse_event(0x0002, 0, 0, 0, 0)
            down = True
            time.sleep(.05)
            self._launcher_snapshot(expected_window)
            self._launcher_hit_test(hwnd, width, height, nx, ny)
        finally:
            if down:
                self.user32.mouse_event(0x0004, 0, 0, 0, 0)

    def drag(self, x1, y1, x2, y2, seconds, expected_window=None):
        """按住左键从 (x1,y1) 拖到 (x2,y2)（都在游戏窗口内，0–1），用于拖动冒险地图。"""
        u = self.user32
        ax, ay = self._game_point(x1, y1, expected_window)
        bx, by = self._game_point(x2, y2, expected_window)
        # 2026-12-08：只用 SetCursorPos 不产生原始输入，游戏地图时拖得动时拖不动；
        # 改用绝对坐标的 mouse_event 移动（会产生鼠标移动事件），按下后和松开前各停一会儿防止被当成点击/甩动。
        self._move_abs(ax, ay)
        time.sleep(.08)
        with _pressed_button(lambda: self._mouse_guard(x1, y1, expected_window, (ax, ay)),
                             lambda down: u.mouse_event(0x0002 if down else 0x0004, 0, 0, 0, 0)):
            time.sleep(.1)
            steps = max(10, int(seconds / .015))
            point = (ax, ay)
            for i in range(1, steps + 1):
                t = i / steps
                if expected_window is not None:
                    prior = (i-1)/steps
                    self._mouse_guard(x1+(x2-x1)*prior, y1+(y2-y1)*prior, expected_window, point)
                point = round(ax + (bx - ax) * t), round(ay + (by - ay) * t)
                self._move_abs(*point)
                time.sleep(seconds / steps)
            time.sleep(.2)
            self._mouse_guard(x2, y2, expected_window, (bx, by))

    def _move_abs(self, x, y):
        """屏幕坐标 → mouse_event 绝对移动（虚拟桌面归一化到 0–65535）。"""
        u = self.user32
        vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
        vw, vh = max(1, u.GetSystemMetrics(78) - 1), max(1, u.GetSystemMetrics(79) - 1)
        nx = round((x - vx) * 65535 / vw)
        ny = round((y - vy) * 65535 / vh)
        u.SetCursorPos(x, y)
        u.mouse_event(0x0001 | 0x8000 | 0x4000, nx, ny, 0, 0)

    def hover(self, nx, ny):
        """鼠标停在游戏窗口客户区内 (nx, ny)（0–1），不点。"""
        self._move_abs(*self._game_point(nx, ny))

    def click(self, nx, ny, expected_window=None, expires=None):
        """点游戏窗口客户区内 (nx, ny)（0–1）。找不到游戏窗口就报错。expires：真要按下去的那一刻过了它，就不按。"""
        u = self.user32
        # 2026-12-10：只用 SetCursorPos 不产生原始输入，骑乘轮盘的高亮不跟着走，点头像选不中
        # （子会话里「仅点击」换坐骑从没成功过，成功的都是本来就骑着的格）。和拖地图一样用会产生移动事件的绝对移动。
        point = self._game_point(nx, ny, expected_window)
        self._move_abs(*point)
        time.sleep(.08)

        def check():
            self._mouse_guard(nx, ny, expected_window, point)
            if expires is not None and time.monotonic() >= expires:
                raise TooLate("晚了，没有点")
        with _pressed_button(check,
                             lambda down: u.mouse_event(0x0002 if down else 0x0004, 0, 0, 0, 0)):
            time.sleep(.05)
            self._mouse_guard(nx, ny, expected_window, point)


class OwnBackend(SendInputBackend):
    """自己桌面上发键鼠：绑死任务自己的那个窗口号，每次按下、每次转镜头以前都看它在不在最前面。只给 OwnInput 用。"""
    MISSING = "没找到游戏窗口"
    HIS = {0x11, 0x12, 0x5B, 0x5C}                  # Ctrl、Alt、左右 Win：他按着这几个，多半正要切走，这时候按下去就成了别的快捷键

    def __init__(self, hwnd):
        self.user32, self.hwnd, self.closed = self._system(), hwnd, []
        self.away = False                           # 因为不在最前面没有发过
        self.mine, self.owed = set(), set()         # 我们自己按着的；松的时候最前面是空的，说不准送没送到的

    @staticmethod
    def _system():
        import ctypes
        user32 = ctypes.WinDLL("user32")            # 单独一份：别处给公用的那一份改过参数类型，这里不受影响
        user32.GetForegroundWindow.restype = user32.WindowFromPoint.restype = ctypes.c_void_p
        return user32

    def _handle(self):
        return self.hwnd

    def _window(self) -> int:
        if not self.hwnd or not self.user32.IsWindow(self.hwnd):
            raise ValueError(self.MISSING)
        return self.hwnd

    def front(self) -> bool:
        """游戏在不在最前面。锁屏、管理员弹窗的时候最前面是空的，算不在。"""
        u = self.user32
        return bool(self.hwnd and u.IsWindow(self.hwnd) and not u.IsIconic(self.hwnd) and u.GetForegroundWindow() == self.hwnd)

    def clear(self) -> bool:
        """这会儿能不能按：在最前面，他也没按着 Alt、Ctrl、Win。"""
        return self.front() and not any(self.user32.GetAsyncKeyState(key) & 0x8000 for key in self.HIS - self.mine)

    def _guard(self):
        if not self.clear():
            self.away = True
            raise ValueError("游戏不在最前面，没有按")

    def wake(self, session=None):
        raise ValueError("你自己的桌面上，不换最前面的窗口")

    def key(self, vk, down):
        if down:
            if vk in BUTTON_EVENTS:
                self._over_game()                   # 说不定要挪一下指针，所以排在看前台的前面
            self._guard()
            self.mine.add(vk)
        elif not self.user32.GetForegroundWindow():
            self.owed.add(vk)
        super().key(vk, down)
        if not down:
            self.mine.discard(vk)

    def settle(self):
        """最前面空着的时候松过的，等它不空了再补松一遍。"""
        if self.owed and self.user32.GetForegroundWindow():
            owed, self.owed = self.owed, set()
            for vk in owed:
                super().key(vk, False)

    def move_relative(self, dx, dy):
        self._guard()
        super().move_relative(dx, dy)

    def _over_game(self):
        """指针不在画面里的，挪到画面正中一次再查。还不行就照旧抛，写明是谁挡着。"""
        self._guard()
        try:
            super()._over_game()
        except ValueError:
            spot = self._game_point(.5, .5)
            self._guard()                           # 他正拿着鼠标点别的窗口，就别去抢
            self._move_abs(*spot)
            super()._over_game()


def his_keys() -> bool:
    """他是不是正按着 Alt、Ctrl、Win：多半正要切走，这时候按 Esc、M，会凑成 Windows 自己的快捷键。只读按键状态。"""
    import ctypes
    ask = ctypes.WinDLL("user32").GetAsyncKeyState
    return any(ask(key) & 0x8000 for key in OwnBackend.HIS)


def his_turn(own: bool, within: float = 10.) -> bool:
    """软件停着手的时候，他是不是正自己操作着游戏：最近这么久碰过鼠标键盘，或者手柄正推着、按着，最前面的又是游戏（own，自己的桌面），或者是我们自己的窗口（后台桌面在里头显示）。只读，不按键。
    自己的桌面上，软件自己按的键也算进「最近一次输入」：within 只到松手以后（HuntPort.his_turn）。读不出来的当成是：不和他抢。手柄不进 Windows 的「最近一次输入」，要另外问；PS 手柄读不到（pads.py）。"""
    return _front(own) and (_touched_s() <= within or _on_pad())


def _on_pad(look_s=.6):
    """手柄是不是正拿在手里：连着看这么久，中间按过一下、推过一半以上都算。只看一眼的话，正好落在两下之间就当成没人。没接手柄的一眼就回。"""
    import time
    from src.kibo import pads
    until = time.monotonic() + look_s
    try:
        while now := pads.sticks():
            if any(one.pressed or one.tilt > 2 * pads.DEAD for one in now.values()):          # 摇杆歪着回不到正中的，到不了一半
                return True
            if time.monotonic() >= until:
                break
            time.sleep(.03)
    except (OSError, AttributeError):
        pass
    return False


def _touched_s() -> float:
    """鼠标键盘最近一次有动静，到现在几秒。读不出来是 0。"""
    import ctypes
    from ctypes import wintypes

    class LastInput(ctypes.Structure):
        _fields_ = (("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD))
    record = LastInput(ctypes.sizeof(LastInput), 0)
    if not ctypes.WinDLL("user32").GetLastInputInfo(ctypes.byref(record)):
        return 0.
    return (ctypes.WinDLL("kernel32").GetTickCount() - record.dwTime & 0xFFFFFFFF) / 1000.


def _front(own) -> bool:
    import ctypes
    import os
    from ctypes import wintypes
    user32, owner = ctypes.WinDLL("user32"), wintypes.DWORD()
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
    user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(owner))
    return own or owner.value == os.getpid()


def _valid_duration(seconds):
    return type(seconds) in (int, float) and 0 <= seconds <= MAX_TAP


def _valid_elapsed(seconds):
    return type(seconds) in (int, float) and 0 <= seconds < math.inf


_SHELL_CLASSES = frozenset(("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"))


def _blocker_action(class_name, process_name, same_session) -> str:
    """盖住「启动游戏」的窗口该怎么办：返回 "close"，或者停下的原因。

    主人 2026-12-21：启动器以外的窗口挡住了直接关闭。启动器自己的窗口（更新、登录要玩家处理）、
    游戏本体、桌面壳层、别的会话里的窗口都不关。
    """
    cls, exe = str(class_name or ""), str(process_name or "").lower()
    if not cls or not exe or same_session is not True:
        return "\u542f\u52a8\u6e38\u620f\u6309\u94ae\u4f4d\u7f6e\u88ab\u5176\u5b83\u7a97\u53e3\u906e\u6321"
    if exe == "launcher.exe":
        return "\u542f\u52a8\u5668\u5b58\u5728\u672a\u786e\u8ba4\u5f39\u7a97"
    if exe.startswith("azurpromilia"):
        return "游戏窗口已经在启动器前面"
    if cls in _SHELL_CLASSES:
        return "「启动游戏」按钮被桌面或任务栏盖住了"
    return "close"


def _owned_popup(hwnd, popup) -> bool:
    """启动器是否带着一个已启用的弹窗。没有弹窗时系统返回空句柄或启动器自己。"""
    return bool(popup) and popup != hwnd


def _popup_note(class_name, visible, width, height) -> str:
    """启动器弹窗的排查信息：窗口类名、是否可见、大小。不含标题和文字。"""
    return f"（类={str(class_name)[:40]} 可见={'是' if visible else '否'} 大小={int(width)}x{int(height)}）"


def _valid_walk_window(window: object) -> bool:
    return (type(window) is list and len(window) == 3
            and all(type(value) is int and value > 0 for value in window))


def _valid_walk_expiry(expires: object) -> bool:
    if not (type(expires) is int or type(expires) is float):
        return False
    try:
        now = time.monotonic()
    except (OSError, ValueError, OverflowError):
        return False
    return (type(now) in (int, float) and math.isfinite(now)
            and now < expires <= now + WALK_EXPIRY_MAX)


def _valid_launcher_expiry(expires: object) -> bool:
    if type(expires) not in (int, float) or not math.isfinite(float(expires)):
        return False
    now = time.monotonic()
    return type(now) in (int, float) and now < float(expires) <= now + 2.0


def _walk_request_error(message: dict[str, object], connection: object | None) -> str | None:
    cmd = message.get("cmd")
    if connection is None:
        return "没有活动连接"
    if message.get("walk_v1") is not True:
        return "试走协议标志无效"
    if cmd == "tap":
        if set(message) != {"cmd", "walk_v1", "key", "seconds", "expected_window", "expires"}:
            return "试走请求字段无效"
        key = message.get("key")
        if type(key) is not str or key not in WALK_TAP_KEYS:
            return "试走按键无效"
        seconds = message.get("seconds")
        if (type(seconds) is not float
                or not (seconds == WALK_TAP_SINGLE or WALK_TAP_MIN <= seconds <= WALK_TAP_MAX)):
            return "试走按住时长无效"
    elif cmd == "move_relative":
        if set(message) != {"cmd", "walk_v1", "dx", "dy", "expected_window", "expires"}:
            return "试走请求字段无效"
        dx, dy = message.get("dx"), message.get("dy")
        if (type(dx) is not int or dx == 0 or abs(dx) > WALK_MOVE_MAX
                or type(dy) is not int or dy != 0):
            return "试走相对位移无效"
    else:
        return "试走命令无效"
    if not _valid_walk_window(message.get("expected_window")):
        return "游戏窗口无效"
    if not _valid_walk_expiry(message.get("expires")):
        return "试走请求已过期"
    return None


def tap_seconds(reply, requested):
    """仅接受与本次请求相符的成功回执，绝不用请求值代替实际时长。"""
    held = reply.get("held_seconds") if isinstance(reply, dict) else None
    if (not _valid_duration(requested) or not _valid_elapsed(held)
            or reply.get("ok") is not True or "error" in reply
            or not requested - .001 <= held <= requested + TAP_SLACK):
        raise ChildInputError("缺少有效按键时长回执")
    return held


class InputServer:
    """命令处理（与 socket 无关，便于测试）。"""

    def __init__(self, backend, token, clock=None):
        # Windows Python 3.12 的 monotonic 分辨率可低至 15.625 ms。
        # 时长与看门狗统一使用高精度单调时钟，保留原来的实际松键容差。
        self.backend, self.token = backend, token
        self.clock = time.perf_counter if clock is None else clock
        self.held = set()
        self.taps = {}
        self.pending_up = set()
        self.last = self._now()
        self.lock = threading.Lock()
        self.quit = threading.Event()
        self.card_step = None
        self.sequence = 0

    def handle(self, msg: dict, *, connection=None) -> dict:
        cmd = msg.get("cmd")
        if msg == {"cmd": "launcher_off"}:          # 不是键鼠：人进了大世界，关掉这边管理员身份的启动器。关谁不听吩咐，照 launcher_off 的规矩自己找
            from src.kibo import launcher_off
            launcher_off.lend_hand()
            return {"ok": True}
        with self.lock:
            if cmd != "ping":
                previous_step, self.card_step = self.card_step, None
                self.sequence += 1
                sequence = self.sequence
            if type(cmd) is not str or cmd not in COMMANDS:
                return {"error": f"未知命令 {cmd}"}
            self.last = self._now()
            if self.last is None and cmd not in ("key_up", "release_all", "quit"):
                self._release_all()
                return {"error": "时钟异常，拒绝执行"}
            if self.pending_up and cmd not in ("ping", "key_up", "release_all", "quit"):
                return {"error": "先前松键未确认，拒绝新输入"}
            walk = "walk_v1" in msg
            if walk:
                error = _walk_request_error(msg, connection)
                if error is not None:
                    return {"error": error}
                if self.held or self.taps or self.quit.is_set():
                    return {"error": "助手忙，拒绝试走输入"}
            if cmd == "ping":
                return {"ok": True, "session": _session_id(), "admin": _is_admin(), "held": sorted(self.held),
                        "version": VERSION, "window_guard_v1": True, "card_page_v1": True,
                        "walk_guard_v1": True, "launcher_click_v1": True, "mouse_buttons_v1": True,
                        "precise_timer_v1": self.clock is time.perf_counter
                        and time.get_clock_info("perf_counter").monotonic
                        and time.get_clock_info("perf_counter").resolution <= .0001}
            if cmd == "release_all":
                self._release_all()
                return {"error": "松键失败"} if self.held else {"ok": True}
            if cmd == "wake":
                if set(msg) != {"cmd", "session"} or type(msg["session"]) is not int:
                    return {"error": "请求无效"}
                self._release_all()
                if self.held:
                    return {"error": "松键失败"}
                try:
                    return {"ok": True, **self.backend.wake(msg["session"])}
                except (ValueError, OSError) as error:
                    return {"error": str(error)}
                finally:
                    self.last = self._now()
            if cmd == "quit":
                self._release_all()
                if self.held:
                    return {"error": "仍有键未松开，保留看门狗重试"}
                self.quit.set()
                return {"ok": True}
            binding = {}
            if "expected_window" in msg:
                window = msg["expected_window"]
                if ((not walk and cmd not in ("tap", "click", "drag", "card_page", "launcher_click"))
                        or self.held or not _valid_walk_window(window)):
                    return {"error": "窗口绑定无效，拒绝输入"}
                if cmd != "launcher_click":
                    try:
                        self.backend.guard_window(window)
                    except (ValueError, OSError):
                        return {"error": "窗口校验失败，拒绝输入"}
                binding["expected_window"] = window
            if cmd == "launcher_click":
                if (set(msg) != {"cmd", "x", "y", "expected_window", "expires"}
                        or not _valid_launcher_expiry(msg.get("expires"))):
                    return {"error": "启动器点击请求无效"}
                try:
                    self.backend.launcher_click(float(msg["x"]), float(msg["y"]),
                                                msg["expected_window"], msg["expires"])
                except (ValueError, OSError) as error:
                    return {"error": str(error)}
                closed = [str(name)[:40] for name in getattr(self.backend, "closed", ())]
                return {"ok": True, "launcher_click_v1": True, **({"closed": closed} if closed else {})}
            if cmd == "card_page":
                action, expires = msg.get("action"), msg.get("expires")
                if (connection is None or not previous_step or previous_step[0] is not connection
                        or set(msg) != {"cmd", "action", "expires", "expected_window"} or not binding
                        or previous_step[1] != tuple(window) or previous_step[2] != action
                        or not 0 < self.last - previous_step[3] <= 24.
                        or not _valid_elapsed(expires) or not 0 < expires-time.monotonic() <= 2.
                        or window[2] < 720 or window[1]*9 != window[2]*16):
                    return {"error": "未确认本次左栏核对步骤"}
                try:
                    point = self.backend.card_page(action, window, previous_step[4], expires)
                except (ValueError, OSError):
                    return {"error": "左栏鼠标或窗口核对失败"}
                following = {"card_hover": "card_down", "card_down": "card_back"}.get(action)
                if following:
                    self.card_step = (connection, tuple(window), following, self.last, point)
                return {"ok": True, "card_page_v1": True, "action": action}
            if cmd == "hover":
                try:
                    nx, ny = float(msg["x"]), float(msg["y"])
                except (KeyError, TypeError, ValueError):
                    return {"error": "鼠标要停的坐标无效"}
                if not (0 <= nx <= 1 and 0 <= ny <= 1):
                    return {"error": "鼠标只能停在游戏窗口内（0–1）"}
                try:
                    self.backend.hover(nx, ny)
                except ValueError as e:
                    return {"error": str(e)}
                return {"ok": True}
            if cmd == "click":
                try:
                    nx, ny = float(msg["x"]), float(msg["y"])
                except (KeyError, TypeError, ValueError):
                    return {"error": "点击坐标无效"}
                if not (0 <= nx <= 1 and 0 <= ny <= 1):
                    return {"error": "点击坐标必须在游戏窗口内（0–1）"}
                if "expires" in msg:
                    if not _valid_launcher_expiry(msg["expires"]):
                        return {"ok": True, "late": True}
                    binding["expires"] = msg["expires"]
                if msg.get("alt") is True:
                    return self._alt_click(nx, ny, binding)
                try:
                    self.backend.click(nx, ny, **binding)
                except TooLate:
                    return {"ok": True, "late": True}
                except ValueError as e:
                    return {"error": str(e)}
                return {"ok": True}
            if cmd == "drag":
                try:
                    pts = [float(msg[k]) for k in ("x1", "y1", "x2", "y2")]
                    seconds = min(max(float(msg.get("seconds", .5)), .1), 2)
                except (KeyError, TypeError, ValueError):
                    return {"error": "拖动坐标无效"}
                if not all(0 <= v <= 1 for v in pts):
                    return {"error": "拖动坐标必须在游戏窗口内（0–1）"}
                try:
                    self.backend.drag(*pts, seconds, **binding)
                except ValueError as e:
                    return {"error": str(e)}
                return {"ok": True}
            if cmd == "move_relative":
                if walk:
                    if not _valid_walk_expiry(msg["expires"]):
                        return {"error": "试走请求已过期"}
                    try:
                        self.backend.move_relative(msg["dx"], msg["dy"])
                    except (ValueError, OSError):
                        return {"error": "试走转向未确认"}
                    return {"ok": True, "walk_guard_v1": True}
                dx, dy = int(msg.get("dx", 0)), int(msg.get("dy", 0))
                if abs(dx) > 2000 or abs(dy) > 2000:
                    return {"error": "移动幅度过大"}
                self.backend.move_relative(dx, dy)
                return {"ok": True}
            try:
                name = msg.get("key")
                vk = BUTTONS[name] if cmd in ("key_down", "key_up") and name in BUTTONS else vk_code(name)
            except ValueError as e:
                return {"error": str(e)}
            if cmd == "key_down":
                if vk in self.taps:
                    return {"error": "该键正在定时按下"}
                if "expires" in msg and not _valid_launcher_expiry(msg["expires"]):
                    return {"ok": True, "late": True}
                try:
                    self.backend.key(vk, True)
                except ValueError as e:
                    return {"error": str(e)}
                self.held.add(vk)
            elif cmd == "key_up":
                if not self._release_key(vk):
                    return {"error": "松键失败"}
            else:
                record = self._begin_tap(vk, msg.get("seconds", .08), expires=msg["expires"] if walk else None)
                if "error" in record:
                    return record
        if cmd == "tap":
            reply = self._finish_tap(vk, record)
            if walk and reply.get("ok") is True:
                reply["walk_guard_v1"] = True
            if (connection is not None and binding and msg.get("key") == "g"
                    and msg.get("seconds") == .065 and reply.get("ok") is True):
                with self.lock:
                    if sequence == self.sequence and not self.held:
                        self.card_step = (connection, tuple(window), "card_hover", record["end"], None)
            return reply
        return {"ok": True}

    def _alt_click(self, nx, ny, binding) -> dict:
        """大世界里鼠标是锁着的，直接点就是挥一刀：按住 Alt 露出来，点一下，再松开。在锁里一口气做完：看守不会等到一半把 Alt 松了，
        别的命令也插不进来。松不开的留给看守接着松。"""
        if self.held or self.taps:
            return {"error": "别的键还按着，没有点"}
        vk, sleep, reply = vk_code("alt"), getattr(self, "sleep", time.sleep), {"ok": True}
        if "expires" in binding:
            binding["expires"] += ALT_S[0]                      # 时限说的是那张画面，等鼠标露出来的这一下不算
        self.held.add(vk)
        try:
            self.backend.key(vk, True)
            sleep(ALT_S[0])
            self.backend.click(nx, ny, **binding)
            sleep(ALT_S[1])
        except TooLate:
            reply = {"ok": True, "late": True}
        except Exception as e:
            reply = {"error": str(e)}
        finally:
            self._release_key(vk)
            self.last = self._now()
        return {"error": "松键失败"} if vk in self.held else reply

    def _now(self):  # 读时钟：出异常、不是数字或不是有限值时返回 None，不拿它去算时长
        try:
            value = self.clock()
            if type(value) not in (int, float):
                return None
            t = float(value)
        except Exception:
            return None
        return t if math.isfinite(t) else None

    def _begin_tap(self, vk: int, seconds: float, *, expires: float | None = None) -> dict:
        if not _valid_duration(seconds):
            return {"error": "按住时长须在 0 到 1.8 秒之间"}
        if vk in self.held or vk in self.taps:
            return {"error": "该键正被按住，拒绝重复按下"}
        start = self._now()
        if start is None:
            return {"error": "时钟异常，未按键"}
        if expires is not None and not _valid_walk_expiry(expires):
            return {"error": "试走请求已过期"}
        rec = {"seconds": seconds, "start": start,
               "end": None, "by": None, "fail": None}
        self.taps[vk] = rec
        self.held.add(vk)
        try:
            self.backend.key(vk, True)
        except BaseException as e:
            self._release_key(vk, by=None)  # 按下失败也补发一次松键
            if not isinstance(e, Exception):
                raise
            return {"error": f"按键失败：{e}"}
        return rec

    def _release_key(self, vk, by="外部松键（key_up/release_all/看门狗）"):
        # 必须在锁内调用；key_up 和 release_all 都走这里
        rec = self.taps.pop(vk, None)
        try:
            self.backend.key(vk, False)
            self.held.discard(vk)  # 只有松键成功才移出，失败的留给看门狗重试
            self.pending_up.discard(vk)
        except Exception as e:
            if vk in self.held:
                self.pending_up.add(vk)
            if rec is not None:
                rec["fail"] = f"松键失败：{e}"
            return False
        finally:
            if rec is not None:
                rec["end"] = self._now()
                rec["by"] = by
        return vk not in self.held

    def _finish_tap(self, vk, record):  # 在锁外调用
        sleep = getattr(self, "sleep", time.sleep)
        try:
            sleep(record["seconds"])
        finally:  # sleep 中途出异常也会松键
            with self.lock:
                if self.taps.get(vk) is record:  # 只松自己按下的那一次
                    self._release_key(vk, by=None)
        start, end = record["start"], record["end"]
        if end is None or end < start:
            return {"error": "时钟异常，无法确认真实按住时长", "held_seconds": None}
        held = end - start
        if record["fail"]:
            return {"error": record["fail"], "held_seconds": None}
        if not math.isfinite(held):
            return {"error": "按键时钟异常", "held_seconds": None}
        if record["by"] is not None:
            return {"error": f"按住途中被{record['by']}提前松开", "held_seconds": held}
        if not record["seconds"] - .001 <= held <= record["seconds"] + TAP_SLACK:
            return {"error": "按键时长超出容差", "held_seconds": held}
        return {"ok": True, "held_seconds": held}

    def _release_all(self):
        self.card_step = None
        self.sequence += 1
        for vk in list(self.held):
            self._release_key(vk)

    def release_all(self):
        with self.lock:
            self._release_all()

    def watchdog_tick(self):
        """有键按着但超过 HOLD_TIMEOUT 没命令 → 全部松开；返回是否松开了。"""
        with self.lock:
            now = self._now()
            # 已经松键失败时，不能让后续 ping 一直推迟重试。
            if self.held and (self.pending_up or now is None or self.last is None
                              or not 0 <= now - self.last <= HOLD_TIMEOUT):
                self._release_all()
                return not self.held
        return False


class OwnInput:
    """游戏开在自己的桌面上时，战斗、投卡用的输入口，在软件自己的进程里。叫法和 ChildInputClient 一样，只给五条命令。
    切走过一次就作废（away），回来重新拿一个。约定和躲不掉的那一小段见 SPEC.md 第 2 节。只有 AIControlTask.own_input() 造它。"""
    COMMANDS = {"ping", "key_down", "key_up", "move_relative", "release_all"}
    PRESSES = {"key_down", "move_relative"}
    TICK_S, OWED_S = .03, 600.                      # 看守的那条线多久看一眼；关了以后还有没松干净的，最多再等这么久
    AWAY = "你切到别的窗口去了，没有按。请从任务栏或者 Alt+Tab 切回游戏"
    lost = False                                    # 和 ChildInputClient 对得上：在自己的进程里，没有断线这回事

    def __init__(self, hwnd, may=lambda: True, *, backend=None, clock=None):
        self.backend = backend or OwnBackend(hwnd)
        self.server, self.may = InputServer(self.backend, "", clock=clock), may
        self.away, self.watched, self.thread = False, False, None

    def front(self) -> bool:
        return self.backend.front()

    def open(self):
        """起看守的那条线。没人看着的时候一下都不许按。"""
        if self.watched:
            return
        self.watched, self.thread = True, threading.Thread(target=self._watch, daemon=True, name="own-input")
        atexit.register(self.close)                 # 软件正常退出的时候也松
        try:
            self.thread.start()
        except BaseException:
            self.close()
            raise

    def close(self):
        self.watched = False
        atexit.unregister(self.close)
        self._lift()

    def call(self, cmd, **more) -> dict:
        """没按成的一律抛，抛之前先全部松开。因为他切走没发的是 ChildInputAway，那一下一定没有发出去。"""
        if cmd not in self.COMMANDS:
            raise ChildInputError(f"在你自己的桌面上不许发「{cmd}」。请重开软件再试一次")
        if cmd in self.PRESSES and self.away:
            raise ChildInputAway(self.AWAY)
        if cmd in self.PRESSES and not self.watched:
            raise ChildInputError("已经收手了，没有按。请再试一次")
        try:
            reply = self.server.handle({"cmd": cmd, **more})
            why = reply.get("error")
        except Exception as error:                  # 不只是 ValueError：Windows 不收这一下是 RuntimeError
            reply, why = {}, str(error) or type(error).__name__
            if cmd == "key_down":                   # 说不准按没按下去，补松一次
                with self.server.lock, suppress(Exception):
                    self.backend.key(BUTTONS.get(more.get("key")) or vk_code(more.get("key")), False)
        if cmd in self.PRESSES and self.backend.away:
            self.away = True
        if why:
            self._lift()
            if self.away and cmd in self.PRESSES:
                raise ChildInputAway(self.AWAY)
            raise ChildInputError(why if "请" in why else f"{why.rstrip('。')}。请从任务栏切回游戏，再试一次")
        if cmd == "key_down":
            self.tick()                             # 正好在按的那一刻切走的，当场松，不等下一拍
        return reply

    def tick(self):
        """看守的那条线每一拍叫一次：切走了、不许动了就全松；最后一道是两秒没人叫。"""
        with self.server.lock:
            self.backend.settle()
        if self.away or not self._ask(self.backend.clear):
            self.away = self.away or self.watched
            self._lift()
        elif not self.watched or not self._ask(self.may):
            self._lift()
        else:
            self.server.watchdog_tick()

    @staticmethod
    def _ask(question):
        try:
            return bool(question())
        except Exception:                           # 问不出来的当不行
            return False

    def _lift(self):
        self.server.release_all()

    def _watch(self):
        until = math.inf
        while True:
            time.sleep(self.TICK_S)
            try:
                self.tick()
            except Exception as error:              # 这条线不能死：它没了，就没人替他松键
                _log(f"自己桌面的看守出错：{error!r}")
                self.away = True
            if self.watched:
                continue
            until = min(until, time.monotonic() + self.OWED_S)
            if not (self.server.held or self.backend.owed) or time.monotonic() > until:
                return


def serve_connection(server: InputServer, conn):
    """一个连接：先 hello 鉴权，之后一行一个 JSON 命令。断开时松开所有键；从头到尾没发过按键的（只问一声的、请它关启动器的）断开不松，那是别的连接按着的。"""
    conn.settimeout(.5)
    buf = b""
    authed = used = False
    connection = object()
    try:
        while not server.quit.is_set():
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                continue
            if not chunk:
                break
            buf += chunk
            if len(buf) > 65536:
                break
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                    if not isinstance(msg, dict):
                        raise ValueError
                except ValueError:
                    conn.sendall(b'{"error": "bad json"}\n')
                    continue
                if not authed:
                    if msg.get("cmd") == "hello" and secrets.compare_digest(str(msg.get("token", "")), server.token):
                        authed = True
                        reply = {"ok": True, "session": _session_id(), "admin": _is_admin(), "version": VERSION}
                    else:
                        conn.sendall(b'{"error": "unauthorized"}\n')
                        return
                else:
                    used |= msg.get("cmd") not in ("ping", "launcher_off")
                    reply = server.handle(msg, connection=connection)
                conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode())
    finally:
        if used:
            server.release_all()
        try:
            conn.close()
        except OSError:
            pass


# ---------------- 子会话里的进程入口 ----------------

def _is_admin():
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _session_id():
    try:
        import ctypes
        from ctypes import wintypes
        sid = wintypes.DWORD()
        ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))
        return int(sid.value)
    except Exception:
        return None


def _log(message):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + f"pid={os.getpid()} {message}\n")
    except OSError:
        pass


def raise_priority():
    """把自己和框架的代理调到比普通程序高一档，返回调了几个。

    后台桌面里的程序是框架用系统计划任务带起来的，计划任务默认比普通程序低一档，从代理打开的启动器、游戏也跟着低。
    电脑一忙，系统先照顾别的程序，游戏和取画面的代理就好几秒分不到处理器：画面停住，键还按着
    （2026-12-22 实飞：同时开着别的游戏，三次各 6 到 12 秒）。两个助手很少用处理器，但要随叫随到。
    代理不再低一档，之后从它打开的启动器和游戏就是普通档。不碰游戏进程本身。"""
    raised = 0
    try:
        import psutil
        me = psutil.Process()
        for proc in [me, *me.parents()]:
            if not proc.name().lower().startswith("python"):
                break
            proc.nice(psutil.ABOVE_NORMAL_PRIORITY_CLASS)
            raised += 1
    except Exception as error:           # 调不成照样能用，只是电脑忙的时候容易卡
        _log(f"调优先级没成：{type(error).__name__}")
    return raised


def _write_conn(info):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(info), encoding="utf-8")
    tmp.replace(CONN_FILE)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)      # 按真实像素看窗口、点位置，和截图助手一致（child_session/agent.py 的 real_pixels）
    except (AttributeError, OSError):
        pass
    if not _is_admin():
        if "--elevated" in argv:
            _log("提权后仍不是管理员，退出")
            return 1
        # 申请管理员身份重启自己（UAC）；本进程退出
        r = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable,
                                                f'"{os.path.abspath(__file__)}" --elevated', str(ROOT), 0)
        _log(f"申请管理员重启 -> {r}")
        return 0 if r > 32 else 1
    raised = raise_priority()            # 在查有没有别的助手之前：代理可能是新的，自己是多余的那个
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX)
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        _log("已有助手在运行，退出")
        return 0
    sys.path.insert(0, str(ROOT))
    token = secrets.token_hex(16)
    server, swept = InputServer(SendInputBackend(), token), [0.]
    sock = socket.create_server(("127.0.0.1", 0))
    sock.settimeout(.5)
    port = sock.getsockname()[1]
    _write_conn(dict(port=port, token=token, pid=os.getpid(), session=_session_id(), started=time.time()))
    _log(f"已启动 session={_session_id()} admin={_is_admin()} port={port} 调高优先级 {raised} 个")

    def watchdog():
        while not server.quit.is_set():
            if server.watchdog_tick():
                _log("超时未收到命令，已松开所有键")
            if time.monotonic() >= swept[0]:
                swept[0] = time.monotonic() + 2.
                try:
                    if names := close_crash_boxes():
                        _log(f"关掉了崩溃提示框：{'、'.join(names)}")
                except Exception as error:              # 关不掉就算了，松键的看门狗不能跟着停
                    _log(f"关崩溃提示框时出错 {type(error).__name__}")
            time.sleep(.2)

    threading.Thread(target=watchdog, daemon=True).start()
    started = last_seen = time.monotonic()
    clients = 0
    lock = threading.Lock()

    def run_conn(conn):
        nonlocal clients, last_seen
        try:
            serve_connection(server, conn)
        finally:
            with lock:
                clients -= 1
                last_seen = time.monotonic()

    try:
        while not server.quit.is_set():
            try:
                conn, addr = sock.accept()
            except socket.timeout:
                with lock:
                    idle = clients == 0 and time.monotonic() - last_seen > (
                        FIRST_CONNECT if last_seen == started else IDLE_EXIT)
                if idle:
                    _log("长时间没有连接，退出")
                    break
                continue
            if addr[0] != "127.0.0.1":
                conn.close()
                continue
            with lock:
                clients += 1
                last_seen = time.monotonic()
            threading.Thread(target=run_conn, args=(conn,), daemon=True).start()
    finally:
        server.release_all()
        try:
            CONN_FILE.unlink()
        except OSError:
            pass
        _log("已退出")
    return 0


# ---------------- 主桌面（ok 进程）里的客户端 ----------------

class ChildInputError(RuntimeError):
    pass


class ChildInputAway(ChildInputError):
    """自己的桌面上，游戏不在最前面：这一下一定没有发。"""
    sent = False


class ChildInputLaunchPending(ChildInputError):
    """The framework accepted a launch request but did not return a receipt."""


class ChildInputLost(ChildInputError):
    """和输入助手的连接断了。手上的这一下作废：键都松了，人可能也不在原地。接上（regain）以后重新看一眼，再决定做什么。"""
    sent = False            # 这一下已经发出去了，做没做成不知道


ENSURE_S = 15.          # 起一个输入助手、等它连上的时限。平常 1 到 3 秒


class ChildInputClient:
    _LAUNCH_LOCK = threading.Lock()
    START_HELP = ("子会话输入助手没能以管理员身份启动：请在 ok「子会话」页关掉「仅查看」，"
                  "在子会话画面里同意管理员权限提示后重试")
    HELP = "请到「后台桌面」页看一眼；要是一直这样，点「停止」再点「启动」，游戏会关掉重开"

    def __init__(self, project_dir=ROOT, agent_factory=None, conn_file=CONN_FILE):
        self.project_dir = Path(project_dir)
        self.agent_factory = agent_factory
        self.conn_file = Path(conn_file)
        self.sock = None
        self.buf = b""
        self.lock = threading.Lock()
        self.on_call = None          # 每条命令成功后调一次 (命令, 参数)：跑图用它记下什么时候按着什么键
        self.on_fail = None          # 没做成的调一次 (命令, 参数, 缘故)：只给日志用
        self.lost = False            # 连上过又断了。重新接上之前，除了问好和松键，一条命令都不发
        self.auto_run = None         # (键, 秒)：这个键按满这么久，游戏就自己往前走，松开也不停，要再点一下
        self.cut = set()             # 断的时候手上正按着哪些键。用它的人看过以后清掉
        self._down, self._letting = {}, threading.Lock()       # 按着的键和按下的时刻
        self._renewed = []           # 最近几次是什么时候换成新起的

    def _connect(self, sleep=time.sleep, timeout=None):
        info = json.loads(self.conn_file.read_text(encoding="utf-8"))
        limit = 3.0 if timeout is None else max(.001, min(3.0, float(timeout)))
        sock = socket.create_connection(("127.0.0.1", int(info["port"])), timeout=limit)
        sock.settimeout(8.0 if timeout is None else limit)
        self.sock, self.buf = sock, b""
        if sock.getsockname() == sock.getpeername():      # 没人听的端口，本机偶尔会自己连上自己，说什么就回什么
            raise ConnectionError("助手不在")
        reply = self._roundtrip({"cmd": "hello", "token": info["token"]})
        if reply.get("ok") and reply.get("version") != VERSION:
            # 旧版助手（命令不全）：让它退出，交给调用方重新启动
            try:
                self._roundtrip({"cmd": "quit"})
            except (OSError, ValueError, ConnectionError):
                pass
            self.close()
            sleep(1.5 if timeout is None else min(1.5, max(0.0, timeout)))
            raise ConnectionError("旧版助手已退出")
        if not reply.get("ok") or not reply.get("admin"):
            self.close()
            raise ChildInputError(self.START_HELP)
        _log("host probe ok session=%s admin=%s version=%s" %
             (reply.get("session"), reply.get("admin"), reply.get("version")))
        return reply

    def _roundtrip(self, msg):
        self.sock.sendall((json.dumps(msg) + "\n").encode())
        while b"\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("助手断开")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line)

    def _launch(self, timeout=None):  # noqa: D401
        if self.agent_factory is not None:
            agent = self.agent_factory()
            pythonw = runtime_pythonw(self.project_dir)
            script = Path(__file__).resolve()
            agent.call("launch", path=str(pythonw), args=f'"{script}"', cwd=str(self.project_dir))
            return
        from ok.child_session.client import AgentClient
        from ok.child_session import protocol
        from ok.child_session.protocol import AgentError

        pythonw = runtime_pythonw(self.project_dir)
        script = Path(__file__).resolve()
        agent = AgentClient(str(self.project_dir))
        if timeout is None:
            agent.call("launch", path=str(pythonw), args=f'"{script}"', cwd=str(self.project_dir))
            return

        limit = max(.001, min(3.0, float(timeout)))
        info = agent.agent_info()
        if not info or not info.get("port"):
            raise AgentError("child-session agent is not running")
        sock = reader = None
        launch_sent = False
        try:
            sock = socket.create_connection((protocol.HOST, int(info["port"])), timeout=limit)
            sock.settimeout(limit)
            reader = sock.makefile("rb")
            protocol.send_message(sock, {"cmd": "hello", "token": info.get("token"),
                                         "version": protocol.PROTOCOL_VERSION})
            reply, _ = protocol.read_message(reader)
            if not isinstance(reply, dict) or reply.get("error"):
                message = reply if isinstance(reply, dict) else {}
                raise AgentError(message.get("error", "child-session agent hello failed"))
            launch_sent = True
            protocol.send_message(sock, {"cmd": "launch", "path": str(pythonw),
                                         "args": f'"{script}"', "cwd": str(self.project_dir)})
            reply, _ = protocol.read_message(reader)
            if not isinstance(reply, dict) or reply.get("error"):
                message = reply if isinstance(reply, dict) else {}
                raise AgentError(message.get("error", "child-session agent launch failed"))
        except (AgentError, OSError, ValueError, KeyError, ConnectionError) as error:
            if launch_sent:
                raise ChildInputLaunchPending("子会话助手已启动，但连接尚未完成") from error
            raise
        finally:
            if reader is not None:
                try:
                    reader.close()
                except OSError:
                    pass
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    def ensure(self, timeout=15.0, sleep=time.sleep, clock=time.monotonic):
        """确保子会话助手在线，并返回有效的 Agent 连接。断的时候还按着、没人松过的键，接上先松掉。"""
        reply = self._ensure(timeout, sleep, clock)
        lost, self.lost = self.lost, False
        if lost:
            with self._letting:
                left = list(self._down)
            for key in left:
                self.call("key_up", key=key)
        return reply

    def _ensure(self, timeout, sleep, clock):
        with self.lock:
            _log("host ensure start conn=%s timeout=%.3f" % (self.conn_file, float(timeout)))
            if self.sock is not None:
                try:
                    return self._roundtrip({"cmd": "ping"})
                except (OSError, ValueError, ConnectionError) as error:
                    _log("host existing probe failed error=%s" % type(error).__name__)
                    self.close()
            deadline = clock() + max(0.0, float(timeout))
            launch_attempted = False
            launch_error = None
            launch_lock_held = False
            try:
                while clock() < deadline:
                    remaining = max(.001, deadline - clock())
                    try:
                        return self._connect(sleep, timeout=remaining)
                    except (OSError, ValueError, KeyError, ConnectionError) as error:
                        _log("host connect failed stage=registration error=%s" % type(error).__name__)
                        self.close()
                    if not launch_attempted:
                        if not launch_lock_held:
                            wait = max(0.0, deadline - clock())
                            if not self._LAUNCH_LOCK.acquire(timeout=wait):
                                break
                            launch_lock_held = True
                        try:
                            # 使用剩余时限尝试连接已登记的子会话助手。
                            remaining = max(.001, deadline - clock())
                            try:
                                return self._connect(sleep, timeout=remaining)
                            except (OSError, ValueError, KeyError, ConnectionError) as error:
                                _log("host connect failed stage=before-launch error=%s" % type(error).__name__)
                                self.close()
                            # 连接失败后才启动新的 AgentClient。
                            self._launch(timeout=remaining)
                        except ChildInputLaunchPending as error:
                            _log("host launch pending error=%s" % type(error).__name__)
                            launch_error = error
                            launch_attempted = True
                        except Exception as error:
                            try:
                                from ok.child_session.protocol import AgentError
                            except ImportError:
                                AgentError = None
                            if not ((AgentError is not None and isinstance(error, AgentError))
                                    or isinstance(error, (OSError, ConnectionError))):
                                _log("host launch failed stage=launch error=%s" % type(error).__name__)
                                raise
                            _log("host launch retry error=%s" % type(error).__name__)
                            launch_error = error
                            sleep(min(.5, max(0.0, deadline - clock())))
                            continue
                        else:
                            launch_attempted = True
                    sleep(min(.5, max(0.0, deadline - clock())))
                if launch_error is not None:
                    _log("host ensure exhausted error=%s" % type(launch_error).__name__)
                    raise ChildInputError(self.START_HELP) from launch_error
                _log("host ensure exhausted error=timeout")
                raise ChildInputError(self.START_HELP)
            finally:
                if launch_lock_held:
                    self._LAUNCH_LOCK.release()

    def call(self, cmd, **kwargs):
        if "walk_v1" in kwargs:
            raise ChildInputError("试走请求必须绑定当前助手连接")
        if cmd == "tap" and not _valid_duration(kwargs.get("seconds", .08)):
            raise ChildInputError("按住时长须在 0 到 1.8 秒之间")
        try:
            try:
                with self.lock:
                    reply = self._exchange(cmd, kwargs)
            except ChildInputLost:
                self._let_go()
                raise
            reply = self._checked_reply(cmd, reply, kwargs)
        except ChildInputError as error:
            if self.on_fail is not None:
                self.on_fail(cmd, kwargs, error)
            raise
        if self.on_call is not None:
            self.on_call(cmd, kwargs)
        return reply

    def _exchange(self, cmd, kwargs):
        safe = cmd in ("ping", "key_up", "release_all")        # 只有查询和释放可安全重发
        key = kwargs.get("key") if cmd in ("key_down", "tap") else "mouse_left" if cmd in ("click", "drag") else None
        alt = "alt" if cmd == "click" and kwargs.get("alt") else None         # 助手按着 Alt 点的，点到一半它没了，Alt 也得有人松
        if self.lost and not safe:
            raise ChildInputLost("和子会话输入助手的连接断开了")
        for attempt in range(1 if self.lost else 0, 2):       # 早就断了的，只试一次就够
            sent = False
            try:
                if self.sock is None:
                    if cmd == "card_page":
                        raise ChildInputError("星结卡助手连接已断开，禁止重连")
                    self._connect()
                elif not safe and self._hung_up():
                    raise ConnectionError("助手断开")
                for one in filter(None, (key, alt)):
                    self._down.setdefault(one, time.monotonic())
                sent = True
                reply = self._roundtrip({"cmd": cmd, **kwargs})
                break
            except (OSError, ValueError, KeyError, ConnectionError) as error:
                if not self.lost and self.sock is not None:            # 头一次就没连上的，不叫断
                    self.lost = True
                    self._say("后台桌面的输入助手断了：%s（正要发 %s，%s）", type(error).__name__, cmd, "发出去了" if sent else "还没发")
                self.close()
                # 即使 sendall 失败，另一端也可能已经执行。
                if sent and not safe:
                    lost = ChildInputLost("输入回执丢失，执行情况未知，禁止重放")
                    lost.sent = True
                    raise lost from error
                if attempt or self.lost and not safe:
                    raise (ChildInputLost if self.lost else ChildInputError)("和子会话输入助手的连接断开了") from error
        if cmd == "release_all":
            if not self.lost:                # 断过的：现在这个可能是新起的，它没按过的键它不松
                self._down.clear()
        elif cmd != "key_down" or reply.get("late"):
            for one in (kwargs.get("key") if cmd == "key_up" else key, alt):
                self._down.pop(one, None)
        return reply

    def _hung_up(self):
        """对面关了没有。发之前看一眼：还没发出去的，不用落个「不知道做没做成」。几微秒。"""
        limit = self.sock.gettimeout()
        self.sock.settimeout(0)
        try:
            return self.sock.recv(1, socket.MSG_PEEK) == b""
        except BlockingIOError:
            return False
        finally:
            self.sock.settimeout(limit)

    def _agent(self):
        """框架的截图助手，松键、起程序都能请它。不在就抛错，不在这里等。"""
        from src.kibo import helpers_alive
        if self.agent_factory is not None:
            return self.agent_factory()
        if helpers_alive.look(self.project_dir)[0] != helpers_alive.FINE:
            raise ConnectionError("截图助手也不在")
        from ok.child_session.client import AgentClient
        return AgentClient(str(self.project_dir))

    @staticmethod
    def _say(message, *args):
        import logging
        logging.getLogger("ok.kibo.helpers").warning(message, *args)

    def _let_go(self):
        """只是断线，对面自己会松键；整个进程没了就没有谁松，游戏会一直当它按着。请截图助手松掉，它也不在就留到接上以后（regain）。"""
        with self._letting:
            held = dict(self._down)
            if not held:
                return
            self.cut |= set(held)
            try:
                agent = self._agent()
                for key, since in held.items():
                    if key in BUTTONS:
                        agent.call("mouse_up", key=key.removeprefix("mouse_"))
                        continue
                    agent.call("key_up", key=key)
                    if self.auto_run and key == self.auto_run[0] and time.monotonic() - since >= self.auto_run[1]:
                        agent.call("send_key", key=key, down_time=.05)
            except Exception as error:
                self._say("断的时候按着 %s，截图助手没能松开（%s），等接上以后松", "、".join(sorted(held)), type(error).__name__)
                return
            self._down.clear()
            self._say("断的时候按着 %s，已经请截图助手松开", "、".join(sorted(held)))
        if self.on_call is not None:
            self.on_call("release_all", {})

    def _registered(self):
        try:
            info = json.loads(self.conn_file.read_text(encoding="utf-8"))
            return info.get("pid"), info.get("port")
        except (OSError, ValueError):
            return None

    def _bury(self):
        """崩了还没退干净的那一个，占着「只许一个」的名字，新起的见了就自己退。它是管理员身份，请截图助手去结束。"""
        from src.kibo import helpers_alive
        try:
            info = json.loads(self.conn_file.read_text(encoding="utf-8"))
            if (body := helpers_alive.process(info)) is None:
                return                                       # 它确实不在了，没有什么要清
            self._say("原来的输入助手（进程 %s）还没退干净，先结束它", body.pid)
            self._agent().call("launch", path=str(runtime_pythonw(self.project_dir)), cwd=str(self.project_dir),
                               args=f'"{helpers_alive.__file__}" --bury {body.pid} {body.create_time()!r} --')
            for _ in range(20):
                if helpers_alive.process(info) is None:
                    return
                time.sleep(.5)
        except Exception as error:
            self._say("没能结束原来的输入助手：%s", type(error).__name__)

    def regain(self, check=lambda: None, sleep=time.sleep, limit=180.):
        """断了以后从头接上：等截图助手在，再连上输入助手，没有就请它起一个。返回截图助手断没断过。
        接不上抛 HelperGone，那句话直接给用户看。check() 每一轮都叫，不该再等时由它抛错。"""
        from ok.child_session.protocol import AgentError
        from src.kibo import helpers_alive
        now, before = time.monotonic(), self._registered()
        self._renewed = [t for t in self._renewed if now - t < helpers_alive.AGAIN_S]
        if self.lost and len(self._renewed) >= 3:            # 一起来就崩的。只是停住几秒、又连上同一个的不算
            raise helpers_alive.HelperGone("后台桌面的输入助手接上又断，几分钟里断了好几次，先停下来。" + self.HELP)
        waited = False
        for turn in range(2):
            waited = helpers_alive.KEEPER.wait(check, sleep, max(1., now + limit - time.monotonic())) or waited
            check()
            try:
                broke = self.lost
                self.ensure(ENSURE_S)
                if broke:
                    fresh = self._registered() != before
                    self._renewed += [now] * fresh
                    self._say("后台桌面的输入助手接上了（第 %d 次，%s）", turn + 1, "新起的" if fresh else "还是原来那个")
                break
            except (ChildInputError, AgentError, OSError) as error:
                self._say("后台桌面的输入助手第 %d 次没接上：%s", turn + 1, error)
                if turn:
                    raise helpers_alive.HelperGone("后台桌面的输入助手断开了，重新起了两次都没起来。" + self.HELP) from error
                self._bury()
        return waited

    @staticmethod
    def _checked_reply(cmd: str, reply: object, kwargs: dict[str, object]) -> dict:
        if not isinstance(reply, dict):
            raise ChildInputError("子会话输入助手回执格式异常")
        if "error" in reply or reply.get("ok") is not True:
            error = ChildInputError(reply.get("error") or "子会话输入助手未明确确认成功")
            if cmd == "tap" and _valid_elapsed(reply.get("held_seconds")):
                error.held_seconds = reply["held_seconds"]
            raise error
        if cmd == "tap":
            tap_seconds(reply, kwargs.get("seconds", .08))
        return reply

    def call_bound(self, connection: socket.socket, cmd: str, **kwargs: object) -> dict:
        """在当前连接上发一次受限查询或 walk_v1 输入，绝不重连或重放。"""
        with self.lock:
            if connection is None or self.sock is not connection:
                raise ChildInputError("助手连接已变化，拒绝绑定调用")
            if type(cmd) is not str:
                raise ChildInputError("绑定调用命令受限")
            request = {"cmd": cmd, **kwargs}
            if cmd in ("ping", "release_all"):
                if kwargs:
                    raise ChildInputError("绑定调用字段无效")
            elif cmd in ("tap", "move_relative"):
                error = _walk_request_error(request, connection)
                if error is not None:
                    raise ChildInputError(error)
            else:
                raise ChildInputError("绑定调用命令受限")
            try:
                reply = self._checked_reply(cmd, self._roundtrip(request), kwargs)
                if self.sock is not connection:
                    raise ChildInputError("助手连接已变化，禁止重放")
                if cmd in ("tap", "move_relative") and reply.get("walk_guard_v1") is not True:
                    raise ChildInputError("缺少试走守卫成功回执")
                return reply
            except (OSError, ValueError, KeyError, TypeError, ChildInputError) as exc:
                if self.sock is connection:
                    self.close()
                else:
                    connection.close()
                if isinstance(exc, ChildInputError):
                    raise
                raise ChildInputError("绑定助手连接失败，禁止重放") from exc

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None


def launcher_off():
    """请后台桌面的助手关掉那边的启动器，见 launcher_off.py。返回请到没有；没有助手可请是 None。发得了按键的客户端不给出去。"""
    if not CONN_FILE.exists():
        return None
    client = ChildInputClient()
    try:
        client.call("launcher_off")
        return True
    except (ChildInputError, OSError):
        return False
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
