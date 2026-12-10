"""界面配色：深色 / 浅色两套调色板，运行时可切换。

各模块用 `C.PANEL` 这种方式取色（不要 `from .theme import PANEL`，那样切换后拿不到新颜色）。
切换时 `recolor()` 会把已创建的 Tk 控件和画布元素按“旧颜色 -> 新颜色”原地改色。
"""
import ctypes as c
from ctypes import wintypes as w
from types import SimpleNamespace
from tkinter import ttk

PALETTES = {
    "dark": {
        "PANEL": "#1B2434", "TEXT": "#EBF0F7", "MUTED": "#A2B1C6", "ACCENT": "#EBC57A",
        "EXPLORED": "#FFD978", "SWEEP": "#65F0C3",
        "FIELD": "#151D2B", "BORDER": "#33435B", "STATUS": "#141B27", "CANVAS": "#111722",
        "HOVER": "#253349", "SELECTED": "#2B4362", "SEGMENT_ON": "#393224", "ACCENT_TEXT": "#F6D794",
        "ON": "#359982", "OFF": "#455469", "KNOB": "#F1F5FA",
        "ON_FILL": "#235C50", "ON_HOVER": "#2C7062", "ON_TEXT": "#EFF5F3",
        "PRIMARY_HOVER": "#F5D696", "PRIMARY_TEXT": "#1A1307",
        "DANGER": "#4A2329", "DANGER_HOVER": "#612C34", "DANGER_TEXT": "#F6BEB8",
        "THUMB": "#3E4D63", "THUMB_ACTIVE": "#6E829E", "HINT": "#A0AFC5", "OK_RING": "#265E4B",
        "SCALE_BG": (17, 25, 37, 224), "SCALE_TEXT": "#EEF2F8",
        "GROUPS": {"传送": "#7EBDF7", "收集": "#EBC67A", "玩法": "#C4ACFA", "生物": "#F2A2CA",
                   "首领": "#F59D93", "任务": "#DBC09E", "我的": "#7CD9C9"},
        "CARD_ELEVATED": "#202B3D",
        "PRESSED": "#1D283A",
        "DISABLED_BG": "#192230",
        "DISABLED_TEXT": "#606F85",
        "STATUS_OK": "#5FD39E",
        "STATUS_WAIT": "#EBC57A",
        "STATUS_OFF": "#7F8CA0",
        "TRAIL": ("#528476", "#58A692", "#5CC1A4", "#62D9B3", "#65F0C3"),
        "TRAIL_UNDER": "#17372F",
    },
    "light": {
        "PANEL": "#F4F6FA", "TEXT": "#182230", "MUTED": "#4D5B70", "ACCENT": "#92600E",
        "EXPLORED": "#F5BA33", "SWEEP": "#0E7D57",
        "FIELD": "#FFFFFF", "BORDER": "#C5D0DF", "STATUS": "#EAEFF6", "CANVAS": "#DFE5EE",
        "HOVER": "#EAF0F8", "SELECTED": "#D6E4F5", "SEGMENT_ON": "#F5E5C3", "ACCENT_TEXT": "#6E4808",
        "ON": "#268C74", "OFF": "#B6C2D2", "KNOB": "#FFFFFF",
        "ON_FILL": "#1E7A65", "ON_HOVER": "#176352", "ON_TEXT": "#FFFFFF",
        "PRIMARY_HOVER": "#7C500B", "PRIMARY_TEXT": "#FFFFFF",
        "DANGER": "#FBE5E5", "DANGER_HOVER": "#F5CECE", "DANGER_TEXT": "#A62622",
        "THUMB": "#BCC7D6", "THUMB_ACTIVE": "#8999AF", "HINT": "#536176", "OK_RING": "#B7E4D3",
        "SCALE_BG": (255, 255, 255, 232), "SCALE_TEXT": "#182230",
        "GROUPS": {"传送": "#205E9E", "收集": "#795008", "玩法": "#5E3DB5", "生物": "#9E3068",
                   "首领": "#B02E23", "任务": "#735430", "我的": "#126455"},
        "CARD_ELEVATED": "#FEFFFF",
        "PRESSED": "#DCE5F2",
        "DISABLED_BG": "#ECEFF4",
        "DISABLED_TEXT": "#94A0B2",
        "STATUS_OK": "#198754",
        "STATUS_WAIT": "#A66C09",
        "STATUS_OFF": "#6C7A8E",
        "TRAIL": ("#648B79", "#4C876E", "#378365", "#25805E", "#0E7D57"),
        "TRAIL_UNDER": "#17372F",
    },
}

C = SimpleNamespace(name="dark", **PALETTES["dark"])


def set_palette(name):
    """切换当前调色板；返回 {旧颜色(小写): 新颜色}，供 recolor 用。"""
    name = name if name in PALETTES else "dark"
    old = PALETTES[C.name]
    new = PALETTES[name]
    mapping = {}
    for key, value in old.items():
        if isinstance(value, str) and isinstance(new[key], str):
            mapping.setdefault(value.lower(), new[key])
    for group, value in old["GROUPS"].items():
        mapping.setdefault(value.lower(), new["GROUPS"][group])
    C.__dict__.update(new)
    C.name = name
    return mapping


_OPTIONS = ("background", "foreground", "highlightbackground", "highlightcolor", "insertbackground",
            "selectbackground", "selectforeground", "activebackground", "activeforeground")


def recolor(widget, mapping):
    """递归把控件和画布元素的颜色按 mapping 替换；自绘控件调用 paint() 重画。"""
    for option in _OPTIONS:
        try:
            value = str(widget.cget(option)).lower()
        except Exception:  # noqa: BLE001 — 不是每个控件都有这些选项
            continue
        if value in mapping:
            widget.configure(**{option: mapping[value]})
    if widget.winfo_class() == "Canvas":
        for item in widget.find_all():
            for option in ("fill", "outline"):
                try:
                    value = str(widget.itemcget(item, option)).lower()
                except Exception:  # noqa: BLE001 — 图片元素没有 fill/outline
                    continue
                if value in mapping and "fixed-color" not in widget.gettags(item):
                    widget.itemconfigure(item, **{option: mapping[value]})
    paint = getattr(widget, "paint", None)
    if callable(paint):
        paint()
    for child in widget.winfo_children():
        recolor(child, mapping)


def dark_title(hwnd, enabled=True):
    set_attribute = c.windll.dwmapi.DwmSetWindowAttribute
    set_attribute.argtypes = (w.HWND, w.DWORD, c.c_void_p, w.DWORD)
    value = w.BOOL(bool(enabled))
    if set_attribute(hwnd, 20, c.byref(value), c.sizeof(value)):
        set_attribute(hwnd, 19, c.byref(value), c.sizeof(value))


def set_noactivate(hwnd, enabled):
    get_style = c.windll.user32.GetWindowLongW
    set_style = c.windll.user32.SetWindowLongW
    get_style.argtypes = (w.HWND, c.c_int)
    set_style.argtypes = (w.HWND, c.c_int, w.LONG)
    style = get_style(hwnd, -20)
    flag = 0x08000000
    set_style(hwnd, -20, style | flag if enabled else style & ~flag)
    return bool(style & flag)


def apply_theme(root):
    root.configure(background=C.PANEL)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", background=C.PANEL, foreground=C.TEXT, fieldbackground=C.FIELD,
                    bordercolor=C.BORDER, lightcolor=C.PANEL, darkcolor=C.PANEL,
                    insertcolor=C.TEXT, font=("Microsoft YaHei UI", 10))
    style.configure("TButton", padding=(9, 4))
    style.configure("Muted.TLabel", foreground=C.MUTED)
    style.configure("Card.TFrame", background=C.FIELD, bordercolor=C.BORDER, relief="solid", borderwidth=1)
    style.configure("Title.TLabel", foreground=C.TEXT, font=("Microsoft YaHei UI", 10, "bold"))
    style.configure("Status.TLabel", background=C.STATUS, foreground=C.MUTED, font=("Microsoft YaHei UI", 9))
    style.configure("Card.TLabel", background=C.FIELD)
    style.configure("Elevated.TLabel", background=C.CARD_ELEVATED)
    style.configure("Thin.Vertical.TScrollbar", width=8, arrowsize=0, background=C.THUMB,
                    troughcolor=C.FIELD, bordercolor=C.FIELD, lightcolor=C.THUMB, darkcolor=C.THUMB)
    style.layout("Thin.Vertical.TScrollbar", [
        ("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
    style.map("Thin.Vertical.TScrollbar", background=[("active", C.THUMB_ACTIVE)])
    style.configure("TProgressbar", background=C.ACCENT, troughcolor=C.FIELD, bordercolor=C.BORDER,
                    lightcolor=C.ACCENT, darkcolor=C.ACCENT)
    style.map("TButton", background=[("active", C.HOVER)])
