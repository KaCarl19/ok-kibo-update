"""停止、暂停两个键：存在哪，怎么向 Windows 占住、听它们，正在选键的那个框。哪些键能选在 src/kibo/hotkeys.py。约定见 docs/spec/hotkeys.md。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import time

from src.kibo import hotkeys as rules
from src.ui.layout_store import JsonFile

PATH, VERSION = "configs/kibo_keys.json", 1
GROUP, START_STOP = "Basic Options", "Start/Stop"              # 框架存停止键的地方，只认下面这四个和 None
FRAME = "F9", "F10", "F11", "F12"
STOP, PAUSE = "stop", "pause"
IDS, TRY_ID = {STOP: (999, 989, 979, 969), PAUSE: (998, 988, 978, 968)}, 990         # 头一个是他选的那个，后三个是软件按着 Ctrl、Shift 时的
SPARE = ("Ctrl",), ("Shift",), ("Ctrl", "Shift")               # 软件往下飞按着 Ctrl、闪避按着 Shift，别的不会一直按着
NO_REPEAT, HOTKEY = 0x4000, 0x0312                             # 按住不放只算一下。不然攒下一大串，松开以后好几秒再按都不算新的一下
LOOK_S, RETRY_S, MOST = .1, 5., 32                             # 多久看一次；没占到的多久再试；一次最多取几下
logger = logging.getLogger(__name__)
_now = time.monotonic
_book = None
waiting = None          # 正在选键的那个框：有 take(键) 的东西。现在用着的两个键，Windows 直接交给我们，框自己收不到


def user32():
    return ctypes.windll.user32


# ---- 存在哪 ----
class Book:
    """两个键现在是哪个。停止键是 F9 到 F12 的写在框架那一项里，旧版本认得；别的写在我们自己的文件里，框架那一项不动。basic 都是框架的那一组设置。"""

    def __init__(self, path=PATH):
        self.file = JsonFile(path, VERSION)
        self.data = self.file.load()

    def stop(self, basic) -> str:
        """停止键，没定是空的。"""
        old = basic.get(START_STOP)
        if self.data.get("over") == old and (own := self._good("stop")):
            return own                                         # 对不上的，是后来在旧版本、旧界面里又换过：听那边的
        return old if old in FRAME else ""

    def pause(self, basic) -> str:
        """暂停键，没定是空的。没动过的用默认，不和停止键撞上。"""
        stop = rules.split(self.stop(basic))[1]
        if not isinstance(self.data.get("pause"), str):
            return next(key for key in rules.DEFAULT_PAUSE if key != stop)
        key = self._good("pause")
        return "" if rules.split(key)[1] == stop else key

    def _good(self, which: str) -> str:
        key = rules.tidy(self.data.get(which))
        return key if key and not rules.why_not(key) else ""

    def put(self, basic, which: str, key: str) -> bool:
        """换成这个键，空的是清空。返回存上没有；没存上，这一次照样管用。"""
        stop, pause = (key if one == which else now for one, now in ((STOP, self.stop(basic)), (PAUSE, self.pause(basic))))
        data = {name: value for name, value in self.data.items() if name not in ("stop", "over")} | {"pause": pause}       # 没动过的暂停键也写下来，以后不跟着停止键变
        if stop in FRAME or not stop:
            if which == STOP:
                basic[START_STOP] = stop or "None"
        else:
            data |= {"stop": stop, "over": basic.get(START_STOP)}
        self.data = data
        return self.file.save(data)

    def reset(self, basic) -> bool:
        """都改回默认。先放开暂停键，停止键才改得回来。"""
        self.data = {**self.data, "pause": ""}
        done = self.put(basic, STOP, rules.DEFAULT_STOP)
        return self.put(basic, PAUSE, rules.DEFAULT_PAUSE[0]) and done

    def plain(self, basic) -> bool:
        """是不是都是默认。"""
        return (self.stop(basic), self.pause(basic)) == (rules.DEFAULT_STOP, rules.DEFAULT_PAUSE[0])


def book() -> Book:
    global _book
    _book = _book or Book()
    return _book


def basic_options() -> dict:
    """框架的那一组设置。软件还没准备好的是空的。"""
    from ok import og
    return getattr(getattr(getattr(og, "executor", None), "global_config", None), "configs", {}).get(GROUP) or {}


def key(which: str) -> str:
    """现在是哪个键，不管占没占到。"""
    return getattr(book(), which)(basic_options())


def usable(bar, which: str) -> str:
    """现在按得动的那个键，叫他去按的地方都用它。没定、被别的软件占着的是空的。bar 是框架的顶栏。"""
    ask, ok = {STOP: ("hotkey", "_kibo_hotkey_ok"), PAUSE: ("pause_key", "_kibo_pause_ok")}[which]
    call = getattr(bar, ask, None)
    return str(call() or "") if callable(call) and getattr(bar, ok, True) is not False else ""


# ---- 正在选键 ----
def offer(pressed: str) -> bool:
    """按到了现在用着的键，正好有个框在等他选：送过去。返回有没有框在等。"""
    if waiting is None:
        return False
    waiting.take(pressed)
    return True


def free(wanted: str) -> bool:
    """这个键占不占得到：试一下，马上放手。我们自己已经占着的不要来问。"""
    mods, vk = rules.code(wanted)
    if not user32().RegisterHotKey(None, TRY_ID, mods | NO_REPEAT, vk):
        return False
    user32().UnregisterHotKey(None, TRY_ID)
    return True


# ---- 向 Windows 占，听 ----
def _holding() -> bool:
    """用自己的桌面，有事在做：软件这时会按着 Ctrl、Shift，他单按 F9，Windows 认成 Ctrl+F9。在后台跑的，软件按的键到不了这边。"""
    from ok import og
    executor, manager = getattr(og, "executor", None), getattr(og, "device_manager", None)
    return any(task.enabled for task in list(getattr(executor, "onetime_tasks", ()))) and manager is not None and manager.uses_child_session() is not True


def _wanted(stop: str, pause: str, holding: bool) -> dict:
    """要占哪几个：{编号: (按着的那几个加起来, 键码)}。他选的排在前面，凑出来的不和它们重。"""
    chosen = {which: one for which, one in ((STOP, stop), (PAUSE, pause)) if one}
    want = {IDS[which][0]: rules.code(one) for which, one in chosen.items()}
    for which, one in chosen.items() if holding else ():
        held, last = rules.split(one)
        for number, more in zip(IDS[which][1:], SPARE):
            mods, vk = rules.code(rules.join({*held, *more}, last))
            vk = rules.BREAK if last in rules.LONE and mods & rules.MODS["Ctrl"] else vk
            if (mods, vk) not in want.values():
                want[number] = mods, vk
    return want


def install(bar_module) -> None:
    """框架的顶栏本来只占一个停止键，占不到也只写一句日志。换成占两个，占没占到记在顶栏上，状态条照它说；没占到的隔几秒再试：占它的软件可能关了，换语言时旧窗口也可能刚放手。
    占和听要在同一条线程里，所以还用它自己那一条。bar._kibo_pause 是按了暂停键叫谁，window_fixes 接上。"""
    RunBar = bar_module.RunBar
    if getattr(RunBar, "_kibo_hotkey", False):
        return

    def hotkey(bar) -> str:
        return book().stop(bar.basic_options)

    def pause_key(bar) -> str:
        return book().pause(bar.basic_options)

    def settle(bar, stop, pause, holding) -> None:
        user, mine = user32(), vars(bar)
        held, want = mine.setdefault("_kibo_held", {}), _wanted(stop, pause, holding)
        for number in [number for number, one in held.items() if want.get(number) != one]:
            user.UnregisterHotKey(None, number)
            del held[number]
        for number, (mods, vk) in want.items():
            if number not in held and user.RegisterHotKey(None, number, mods | NO_REPEAT, vk):
                held[number] = mods, vk
        for which, one, name, called in ((STOP, stop, "_kibo_hotkey_ok", "停止键"), (PAUSE, pause, "_kibo_pause_ok", "暂停键")):
            ok = not one or IDS[which][0] in held
            if not ok and mine.get(name, True):
                logger.warning("%s %s 被别的软件占着", called, one)
            setattr(bar, name, ok)
        bar._kibo_retry = _now() + RETRY_S if set(want) - set(held) else float("inf")
        rules.mine = frozenset(rules.split(one)[1].lower() for one in (stop, pause) if one)

    def check(bar) -> None:
        try:
            now = hotkey(bar), pause_key(bar), _holding()
            if now != vars(bar).get("_kibo_now") or _now() >= bar._kibo_retry:
                settle(bar, *now)
                bar._kibo_now = now
            message, user = wintypes.MSG(), user32()
            for _ in range(MOST):                              # 积着的一次取完：一拍取一下，连点的几下要拖到一秒以后，看着像又按了一次
                if not user.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
                    break
                if message.message != HOTKEY:
                    continue
                if message.wParam in IDS[STOP]:
                    bar.toggle_requested.emit()
                elif message.wParam in IDS[PAUSE] and (call := vars(bar).get("_kibo_pause")) is not None:
                    call()
        except Exception:                                      # 断在这里，下一眼就没有了，两个键再也按不动
            logger.exception("看快捷键的时候出了错")
        finally:
            bar.handler.post(bar._check_hotkey, LOOK_S)

    def release(bar) -> None:
        for number in vars(bar).pop("_kibo_held", {}):
            user32().UnregisterHotKey(None, number)
        bar.handler.stop()

    RunBar.hotkey, RunBar.pause_key, RunBar._check_hotkey, RunBar._release_hotkey, RunBar._kibo_hotkey = hotkey, pause_key, check, release, True
