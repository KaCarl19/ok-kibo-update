"""Windows thread-owned global hotkeys."""
import ctypes as c
from ctypes import wintypes as w
from queue import SimpleQueue
import re
from threading import Event, Thread

from . import capture

WM_QUIT, WM_HOTKEY = 0x12, 0x312
MODIFIERS = {"Ctrl": 0x0002, "Alt": 0x0001, "Shift": 0x0004}
DEFAULT_OVERLAY_KEY, DEFAULT_DONE_KEY = "Ctrl+Alt+M", "Ctrl+Alt+D"


def parse_hotkey(value):
    """Normalize a combo for storage and display, including legacy letters."""
    if not isinstance(value, str) or not value.isascii():
        return None
    *modifiers, key = (part.strip().upper() for part in value.split("+"))
    if not modifiers and re.fullmatch("[A-Z]", key):
        modifiers = ["CTRL", "ALT"]
    if (len(set(modifiers)) != len(modifiers)
            or set(modifiers) - {"CTRL", "ALT", "SHIFT"}
            or not {"CTRL", "ALT"}.intersection(modifiers)
            or not re.fullmatch(r"[A-Z0-9]|F(?:[1-9]|1[0-2])", key)):
        return None
    return "+".join([mod for mod in MODIFIERS if mod.upper() in modifiers] + [key])


def hotkey_hint(settings):
    return f"{settings['hotkey']} 悬浮窗 · {settings['done_hotkey']} 标记完成"


def event_hotkey(keycode, state):
    """Tk on Windows supplies a virtual-key code, even for shifted digits.
    Alt is 0x20000; 0x8 is NumLock on Windows and must not count as Alt."""
    if 0x30 <= keycode <= 0x39 or 0x41 <= keycode <= 0x5A:
        key = chr(keycode)
    elif 0x70 <= keycode <= 0x7B:
        key = f"F{keycode - 0x6F}"
    else:
        return None
    mods = [name for name, mask in (("Ctrl", 0x4), ("Alt", 0x20000), ("Shift", 0x1))
            if state & mask]
    return parse_hotkey("+".join([*mods, key])) if mods else None


class GlobalHotkey:
    def __init__(self, binding_id=1):
        self.binding_id = binding_id
        self.events = SimpleQueue()
        self.binding = None

    def start(self, combo):
        combo = parse_hotkey(combo)
        if combo is None:
            return False
        if self.binding and self.binding.combo == combo:
            return True
        replacement = _Binding(combo, self.events, self.binding_id)
        replacement.start()
        replacement.ready.wait()
        if not replacement.registered:
            replacement.join()
            return False
        self.stop()
        self.binding = replacement
        return True

    def stop(self):
        if self.binding:
            self.binding.close()
            self.binding = None


class _Binding(Thread):
    def __init__(self, combo, events, binding_id):
        super().__init__(daemon=True, name="悬浮窗快捷键")
        self.binding_id = binding_id
        self.combo = combo
        self.events = events
        self.ready = Event()
        self.registered = False
        self.thread_id = None

    def run(self):
        try:
            bind, user = capture.bind, capture.user
            peek = bind(user, "PeekMessageW", w.BOOL, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
            receive = bind(user, "GetMessageW", w.BOOL, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
            register = bind(user, "RegisterHotKey", w.BOOL, w.HWND, c.c_int, w.UINT, w.UINT)
            unregister = bind(user, "UnregisterHotKey", w.BOOL, w.HWND, c.c_int)
            msg = w.MSG()
            peek(c.byref(msg), None, 0, 0, 0)
            self.thread_id = capture.thread_id()
            *mods, key = self.combo.split("+")
            flags = 0x4000 | sum(MODIFIERS[mod] for mod in mods)  # MOD_NOREPEAT
            virtual_key = ord(key) if len(key) == 1 else 0x6F + int(key[1:])
            self.registered = bool(register(None, self.binding_id, flags, virtual_key))
        finally:
            self.ready.set()
        if self.registered:
            try:
                while receive(c.byref(msg), None, 0, 0) > 0:
                    if msg.message == WM_HOTKEY and msg.wParam == self.binding_id:
                        self.events.put("toggle")
            finally:
                unregister(None, self.binding_id)

    def close(self):
        if self.is_alive():
            self.ready.wait(2)  # 线程刚起还没拿到 thread_id 时，等它注册完再发退出消息
        if self.is_alive() and self.thread_id:
            post = capture.bind(capture.user, "PostThreadMessageW", w.BOOL,
                                w.DWORD, w.UINT, w.WPARAM, w.LPARAM)
            post(self.thread_id, WM_QUIT, 0, 0)
        if self.ident is not None:
            self.join(2)  # 守护线程：万一消息丢了也不让关闭/改快捷键卡死
