"""Shared dark controls and sidebar row layout."""
from dataclasses import dataclass
import tkinter as tk
from tkinter import font, ttk

from .poi import CATEGORIES, FALLBACK
from .theme import C

SPACE_XS, SPACE_SM, SPACE_MD, SPACE_LG, SPACE_XL = 4, 6, 8, 12, 16
RADIUS_SM, RADIUS_MD, RADIUS_LG, RADIUS_CARD = 6, 8, 10, 12
ROW_HEIGHT = 32
SCALE = 1.0  # 界面缩放比例（Windows 显示缩放 150% 时约为 1.5），由 set_scale() 在建界面前设置


def set_scale(value):
    """按系统缩放放大控件的像素尺寸；字体本身已由 Tk 按 DPI 缩放。"""
    global SCALE, ROW_HEIGHT
    SCALE = max(1.0, min(float(value), 3.0))
    ROW_HEIGHT = round(32 * SCALE)


def px(value):
    return value * SCALE
FONT = ("Microsoft YaHei UI", 9)
GROUPS = (
    ("传送", None, "teleport-star teleport-simple", "飞空艇"),
    ("收集", None, "chest astraxiom wumi viewpoint reading",
     "伐木场 采石场 采矿场 采集小屋 采集建筑 采集物"),
    ("玩法", None, "", ""),
    ("生物", None, "egg kibo", "投食点 奇波刷新位置"),
    ("首领", None, "boss", ""),
    ("任务", None, "sidequest task-point", ""),
    ("我的", None, "", "自定义标记"),
)


@dataclass(frozen=True)
class Row:
    label: str
    category: str = ""
    suffix: str = ""
    toggle: bool | None = None
    color: str | None = None  # None = 跟随主题文字色
    done: bool = False
    indent: int = 0
    header: bool = False


def row_color(row):
    """行文字颜色：None 跟随主题文字色，"group:名称" 取当前主题的分组色。"""
    if row.done:
        return C.MUTED
    if row.color is None:
        return C.TEXT
    if row.color.startswith("group:"):
        return C.GROUPS[row.color[6:]]
    return row.color


def layer_groups(categories, totals, completed, is_enabled):
    grouped = {name: [] for name, *_ in GROUPS}
    by_icon = {icon: name for name, _, icons, _ in GROUPS for icon in icons.split()}
    by_label = {label: name for name, _, _, labels in GROUPS for label in labels.split()}
    for category in sorted(categories):
        icon = CATEGORIES.get(category, FALLBACK)[0]
        group = by_label.get(category, by_icon.get(icon, "玩法"))
        grouped[group].append(Row(category, category, f"{completed[category]}/{totals[category]}",
                                  is_enabled(category), indent=1))
    return [(Row(name, toggle=all(row.toggle for row in grouped[name]), color="group:" + name, header=True),
             grouped[name]) for name, *_ in GROUPS if grouped[name]]


def rounded(canvas, x1, y1, x2, y2, radius, **options):
    return canvas.create_polygon(*rounded_coords(x1, y1, x2, y2, radius),
                                 smooth=True, splinesteps=16, **options)


def rounded_coords(x1, y1, x2, y2, r):
    return (x1+r, y1, x2-r, y1, x2, y1, x2, y1+r, x2, y2-r, x2, y2,
            x2-r, y2, x1+r, y2, x1, y2, x1, y2-r, x1, y1+r, x1, y1)


class Pill(tk.Canvas):
    def __init__(self, parent, command, text="", compact=False, kind="normal", background=None):
        super().__init__(parent, background=background or C.PANEL, highlightthickness=0,
                         height=round(px(30)), cursor="hand2", takefocus=True)
        self.command = command
        self.kind = kind
        self.font = font.Font(self, font=FONT)
        self.label, self.on, self.hover = text, False, False
        self.compact = compact
        self.enabled, self.pressed = True, False
        self.bind("<Configure>", lambda _: self.paint())
        self.tip = None
        self.tip_label = self.tip_job = None
        self.bind("<Enter>", lambda _: self.highlight(True))
        self.bind("<Leave>", lambda _: self.highlight(False))
        self.bind("<FocusIn>", lambda _: self.paint())
        self.bind("<FocusOut>", lambda _: self.paint())
        self.bind("<Unmap>", self.cancel_press)
        self.bind("<Destroy>", lambda _: self.hide_tip())
        self.bind("<ButtonPress-1>", self.press)
        self.bind("<ButtonRelease-1>", self.release)
        for event in ("<space>", "<Return>"):
            self.bind(event, self.activate)
        self.update_label(text)

    def update_label(self, text, on=False):
        self.label, self.on = text, on
        self.configure(width=max(round(px(28)), self.font.measure(text)+round(px(14 if self.compact else 22))))
        self.paint()

    def highlight(self, hovered):
        self.hover = hovered and self.enabled
        self.paint()
        self.hide_tip()
        if self.hover and self.tip:
            self.tip_job = self.after(350, self.show_tip)

    def cancel_press(self, _):
        self.pressed = False
        self.highlight(False)

    def set_enabled(self, enabled):
        if self.enabled != enabled:
            self.enabled = enabled
            self.pressed = False
            self.configure(cursor="hand2" if enabled else "", takefocus=enabled)
            self.highlight(False)

    def press(self, _):
        if self.enabled:
            self.pressed = True
            self.hide_tip()
            self.paint()

    def release(self, event):
        pressed, self.pressed = self.pressed, False
        self.paint()
        if pressed and 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height():
            return self.activate(event)

    def activate(self, _):
        self.hide_tip()
        if self.enabled:
            self.command()
        return "break"

    def hide_tip(self):
        if self.tip_job is not None:
            self.after_cancel(self.tip_job)
            self.tip_job = None
        if self.tip_label is not None:
            self.tip_label.destroy()
            self.tip_label = None

    def show_tip(self):
        """悬停提示：贴在本窗口里的小标签（不新建窗口，不抢焦点）。"""
        self.tip_job = None
        top = self.winfo_toplevel()
        label = self.tip_label = tk.Label(top, text=self.tip, bg=C.FIELD, fg=C.TEXT,
                                          font=FONT, padx=px(SPACE_SM), pady=px(2), highlightthickness=1,
                                          wraplength=max(px(40), top.winfo_width()-px(8)),
                                          highlightbackground=C.BORDER)
        x = self.winfo_rootx() - top.winfo_rootx() + self.winfo_width() // 2
        y = self.winfo_rooty() - top.winfo_rooty() + self.winfo_height() + px(SPACE_XS)
        x = max(px(4), min(x - label.winfo_reqwidth() // 2, top.winfo_width() - label.winfo_reqwidth() - px(4)))
        if y + label.winfo_reqheight() > top.winfo_height():
            y = max(0, y - self.winfo_height() - px(8) - label.winfo_reqheight())
        label.place(x=x, y=y)
        label.lift()

    def paint(self):
        width = self.winfo_width()
        if width <= 1:
            return
        self.delete("all")
        if self.on:
            fill, color = (C.ON_HOVER if self.hover else C.ON_FILL), C.ON_TEXT
        elif self.kind == "primary":
            fill, color = (C.PRIMARY_HOVER if self.hover else C.ACCENT), C.PRIMARY_TEXT
        elif self.kind == "danger":
            fill, color = (C.DANGER_HOVER if self.hover else C.DANGER), C.DANGER_TEXT
        else:
            fill, color = (C.HOVER if self.hover else C.FIELD), C.TEXT
        height = self.winfo_height()
        outline = C.ACCENT if self.focus_get() == self else C.BORDER
        if not self.enabled:
            fill, color, outline = C.DISABLED_BG, C.DISABLED_TEXT, C.BORDER
        elif self.pressed and self.hover and not self.on and self.kind == "normal":
            fill = C.PRESSED
        rounded(self, 1, 1, width-1, height-1, px(RADIUS_MD), fill=fill, outline=outline)
        self.create_text(width/2, height/2 + px(self.pressed and self.hover),
                         text=self.label, fill=color, font=self.font)


class DarkList(ttk.Frame):
    def __init__(self, parent, on_click, image_for, empty_title="", empty_hint=""):
        super().__init__(parent)
        self.pack(fill="both", expand=True)
        self.rows = ()
        self.empty_title, self.empty_hint = empty_title, empty_hint
        self.points = []
        self.selected = self.hover = self.pressed_row = None
        self.row_tip_timer = None
        self.truncated_rows = set()
        self.offset = 0
        self.on_click, self.image_for = on_click, image_for
        self.canvas = tk.Canvas(self, bg=C.FIELD, width=1, height=1, highlightthickness=1,
                                highlightbackground=C.BORDER, takefocus=True)
        self.thumb_hover = False
        self.thumb_drag = None  # (按下时的 y, 按下时的 offset)
        c = self.canvas
        c.pack(fill="both", expand=True)
        c.bind("<Configure>", lambda _: self.paint())
        c.bind("<MouseWheel>", lambda e: self.scroll("scroll", -int(e.delta/120)*3, "units"))
        c.bind("<Motion>", self.motion)
        c.bind("<Leave>", lambda _: self.leave())
        c.bind("<Button-1>", self.click)
        c.bind("<B1-Motion>", self.drag_thumb)
        c.bind("<ButtonRelease-1>", self.release)
        c.bind("<Unmap>", self.unmap)
        c.bind("<Destroy>", lambda _: self.cancel_row_tip())
        c.bind("<Up>", lambda _: self.step(-1))
        c.bind("<Down>", lambda _: self.step(1))
        c.bind("<Return>", lambda _: self.activate())
        c.bind("<space>", lambda _: self.activate())
        self.font = font.Font(c, font=FONT)
        self.bold = font.Font(c, font=(*FONT, "bold"))

    def set_rows(self, rows, selected=None):
        rows = tuple(rows)
        if rows != self.rows or selected != self.selected:
            if rows != self.rows:
                self.pressed_row = None
                self.cancel_row_tip()
            self.rows, self.selected = rows, selected
            self.paint()

    def scroll(self, action, value, units="units"):
        self.cancel_row_tip()
        if action == "moveto":
            self.offset = round(float(value)*len(self.rows)*ROW_HEIGHT)
        else:
            self.offset += int(value)*(ROW_HEIGHT if units == "units" else self.canvas.winfo_height())
        self.paint()
        return "break"

    # —— 自绘细滚动条：贴右边缘，悬停变粗变亮，可拖动，点轨道翻页 ——
    def thumb(self):
        height = self.canvas.winfo_height()
        total = len(self.rows)*ROW_HEIGHT
        if total <= height or height <= 1:
            return None
        size = min(height-1, max(px(28), height*height/total))
        top = (height-size)*self.offset/max(1, total-height)
        return top, top+size

    def on_bar(self, x):
        return x >= self.canvas.winfo_width()-px(12) and self.thumb() is not None

    def drag_thumb(self, event):
        if self.thumb_drag is None:
            return
        y0, offset0 = self.thumb_drag
        height = self.canvas.winfo_height()
        total = len(self.rows)*ROW_HEIGHT
        bounds = self.thumb()
        if bounds is None:  # 拖动途中列表变短，不再需要滚动条
            self.thumb_drag = None
            return
        top, bottom = bounds
        track = max(1, height-(bottom-top))
        self.offset = round(offset0+(event.y-y0)*(total-height)/track)
        self.paint()

    def release_thumb(self, _):
        if self.thumb_drag is not None:
            self.thumb_drag = None
            self.paint()

    def motion(self, event):
        over = self.on_bar(event.x)
        if over != self.thumb_hover:
            self.thumb_hover = over
            self.paint()
        if over:
            self.set_hover(None)
            return
        row = (event.y+self.offset)//ROW_HEIGHT
        self.set_hover(row if row < len(self.rows) else None)

    def unmap(self, _):
        self.pressed_row = self.thumb_drag = None
        self.leave()

    def leave(self):
        self.thumb_hover = False
        self.hover = None
        self.cancel_row_tip()
        self.paint()

    def set_hover(self, row):
        if row != self.hover:
            self.cancel_row_tip()
            self.hover = row
            self.paint()
            if row in self.truncated_rows:
                self.row_tip_timer = self.after(400, self.show_row_tip)

    def cancel_row_tip(self):
        if self.row_tip_timer is not None:
            self.after_cancel(self.row_tip_timer)
            self.row_tip_timer = None

    def show_row_tip(self):
        self.row_tip_timer = None
        index = self.hover
        if index not in self.truncated_rows:
            return
        c = self.canvas
        width, height = c.winfo_width(), c.winfo_height()
        top = min(max(px(3), (index + 1) * ROW_HEIGHT - self.offset), height - px(20))
        label = c.create_text(px(12), top, anchor="nw", width=max(1, width-px(24)),
                              text=self.rows[index].label, fill=C.TEXT, font=self.font)
        x1, y1, x2, y2 = c.bbox(label)
        if y2 + px(4) > height:
            offset = min(0, height - y2 - px(4))
            c.move(label, 0, offset)
            y1, y2 = y1 + offset, y2 + offset
        box = rounded(c, x1-px(5), y1-px(3), x2+px(5), y2+px(3),
                      px(RADIUS_MD), fill=C.FIELD, outline=C.BORDER)
        c.tag_lower(box, label)

    def click(self, event):
        self.canvas.focus_set()
        if self.on_bar(event.x):
            top, bottom = self.thumb()
            if top <= event.y <= bottom:
                self.thumb_drag = (event.y, self.offset)
            else:  # 点轨道：翻一页
                self.scroll("scroll", -1 if event.y < top else 1, "pages")
            return
        row = (event.y+self.offset)//ROW_HEIGHT
        if 0 <= row < len(self.rows):
            self.pressed_row = row
            self.cancel_row_tip()
            self.paint()

    def release(self, event):
        self.release_thumb(event)
        pressed, self.pressed_row = self.pressed_row, None
        if pressed is None:
            return
        row = (event.y+self.offset)//ROW_HEIGHT
        inside = 0 <= event.x < self.canvas.winfo_width() and 0 <= event.y < self.canvas.winfo_height()
        if pressed == row and inside and not self.on_bar(event.x):
            self.selected = row
            self.paint()
            return self.activate()
        self.paint()

    def step(self, delta):
        if self.rows:
            current = self.selected if self.selected is not None else (-1 if delta > 0 else len(self.rows))
            self.selected = min(len(self.rows)-1, max(0, current+delta))
            top = self.selected*ROW_HEIGHT
            self.offset = min(top, max(self.offset, top+ROW_HEIGHT-self.canvas.winfo_height()))
            self.paint()
        return "break"

    def activate(self):
        if self.selected is not None and self.selected < len(self.rows):
            self.on_click(self.selected)
        return "break"

    def paint(self):
        c = self.canvas
        width, height = c.winfo_width(), c.winfo_height()
        total = len(self.rows)*ROW_HEIGHT
        self.offset = min(max(self.offset, 0), max(0, total-height))
        c.delete("all")
        if not self.rows and self.empty_title and height > px(20):
            c.create_text(width/2, height/2, text=self.empty_title, fill=C.TEXT, font=self.bold,
                          width=max(1, width-px(16)), anchor="s" if self.empty_hint else "center")
            if self.empty_hint:
                c.create_text(width/2, height/2+px(4), text=self.empty_hint, fill=C.MUTED,
                              font=self.font, width=max(1, width-px(16)), anchor="n")
        self.truncated_rows.clear()
        scrollable = total > height
        for i in range(self.offset//ROW_HEIGHT, min(len(self.rows), (self.offset+height)//ROW_HEIGHT+1)):
            row = self.rows[i]
            y = i*ROW_HEIGHT-self.offset
            if i in (self.pressed_row, self.hover, self.selected) or row.header:
                fill = C.PANEL
                if i == self.pressed_row:
                    fill = C.PRESSED
                elif i == self.selected:
                    fill = C.SELECTED
                elif i == self.hover:
                    fill = C.HOVER
                rounded(c, px(3), y+1, width-px(3), y+ROW_HEIGHT-1, px(RADIUS_SM),
                        fill=fill)
            mid = y + ROW_HEIGHT/2
            indent = px(10 * row.indent)
            left, right = px(10) + indent, width-px(15 if scrollable else 9)
            if row.toggle is not None:
                rounded(c, right-px(26), mid-px(7), right, mid+px(7), px(7), fill=C.ON if row.toggle else C.OFF)
                knob = right-px(7) if row.toggle else right-px(19)
                c.create_oval(knob-px(4), mid-px(4), knob+px(4), mid+px(4), fill=C.KNOB, outline="")
                right -= px(34)
            if row.suffix:
                c.create_text(right, mid, text=row.suffix, fill=C.MUTED, font=self.font, anchor="e")
                right -= self.font.measure(row.suffix)+px(SPACE_MD)
            if row.category:
                c.create_image(px(17) + indent, mid, image=self.image_for(row.category, row.done))
                left = px(33) + indent
            face = self.bold if row.header else self.font
            label = row.label
            if face.measure(label) > right-left:
                self.truncated_rows.add(i)
                while label and self.font.measure(label+"…") > right-left:
                    label = label[:-1]
                label += "…"
            c.create_text(left, mid, text=label, fill=row_color(row), font=face, anchor="w")
        bounds = self.thumb()
        if bounds:
            active = self.thumb_hover or self.thumb_drag is not None
            top, bottom = bounds
            w = px(6 if active else 4)
            x2 = width-px(3)
            rounded(c, x2-w, top+3, x2, bottom-3, w/2, fill=C.THUMB_ACTIVE if active else C.THUMB)


class Segmented(tk.Canvas):
    """深色分段选择器：区域切换、侧栏页签共用。"""

    def __init__(self, parent, options, command, value=None, height=None, background=None, shrink=False,
                 disabled_keys=()):
        height = height or round(px(30))
        super().__init__(parent, background=background or C.PANEL, highlightthickness=0, height=height,
                         cursor="hand2", takefocus=True)
        self.options = list(options)
        self.command = command
        self.value = value if value is not None or not self.options else self.options[0][0]
        self.hover = self.pressed = None
        self.disabled_keys = set(disabled_keys)
        self.h = height
        self.font = font.Font(self, font=FONT)
        self.bold = font.Font(self, font=(FONT[0], FONT[1], "bold"))
        widths = [self.bold.measure(label) + round(px(14)) for _, label in self.options]
        self.natural = sum(widths) + px(6)
        # shrink=True：跟随父容器宽度，空间不够时均匀压缩留白（文字不缩），不会把最后一项挤出去。
        self.shrink = shrink
        self.configure(width=1 if shrink else round(self.natural))
        self.bind("<Configure>", lambda _: self.paint())
        self.bind("<Motion>", self.motion)
        self.bind("<Leave>", lambda _: self.set_hover(None))
        self.bind("<ButtonPress-1>", self.click)
        self.bind("<ButtonRelease-1>", self.release)
        self.bind("<Left>", lambda _: self.step(-1))
        self.bind("<Right>", lambda _: self.step(1))
        self.bind("<FocusIn>", lambda _: self.paint())
        self.bind("<FocusOut>", lambda _: self.paint())
        self.bind("<Unmap>", lambda _: self.cancel_press())

    def slots(self):
        if not self.options:
            return []
        actual = self.winfo_width()
        width = actual if self.shrink and actual > 1 else max(actual, self.natural)
        texts = [self.bold.measure(label) for _, label in self.options]
        if width < self.natural:
            pad = max(0, (width - px(6) - sum(texts)) / len(texts))
            weights = [text + pad for text in texts]
        else:
            weights = [text + round(px(14)) for text in texts]
        scale = (width - px(6)) / sum(weights)
        x, result = px(3), []
        for weight in weights:
            result.append((x, x + weight * scale))
            x += weight * scale
        return result

    def index_at(self, x):
        return next((i for i, (a, b) in enumerate(self.slots()) if a <= x < b), None)

    def motion(self, event):
        self.set_hover(self.index_at(event.x))

    def set_hover(self, index):
        if index != self.hover:
            self.hover = index
            self.paint()

    def click(self, event):
        index = self.index_at(event.x)
        if index is not None and self.options[index][0] not in self.disabled_keys:
            self.pressed = index
            self.paint()

    def cancel_press(self):
        self.pressed = None
        self.paint()

    def release(self, event):
        pressed = self.pressed
        self.cancel_press()
        if pressed is not None and 0 <= event.y < self.winfo_height() and pressed == self.index_at(event.x):
            self.choose(self.options[pressed][0])

    def choose(self, key):
        if key not in self.disabled_keys:
            self.set(key)
            self.command(key)

    def step(self, delta):
        keys = [key for key, _ in self.options]
        if not keys:
            return "break"
        start = keys.index(self.value) if self.value in keys else (-1 if delta > 0 else 0)
        for distance in range(1, len(keys)):
            key = keys[(start + distance * delta) % len(keys)]
            if key not in self.disabled_keys:
                self.choose(key)
                break
        return "break"

    def set(self, value):
        self.value = value
        self.paint()

    def paint(self):
        width = self.winfo_width()
        if width <= 1:
            return
        self.delete("all")
        rounded(self, 1, 1, width-1, self.h-1, px(RADIUS_LG), fill=C.FIELD,
                outline=C.ACCENT if self.focus_get() == self else C.BORDER)
        for i, ((key, label), (a, b)) in enumerate(zip(self.options, self.slots())):
            active = key == self.value
            enabled = key not in self.disabled_keys
            color = C.DISABLED_TEXT
            if enabled:
                color = C.ACCENT_TEXT if active else C.TEXT if i == self.hover else C.MUTED
                fill = C.SEGMENT_ON if active else C.HOVER if i == self.hover else None
                if i == self.pressed:
                    color, fill = C.TEXT, C.PRESSED
                if fill:
                    rounded(self, a, px(3), b, self.h-px(3), px(RADIUS_MD), fill=fill)
            self.create_text((a+b)/2, self.h/2, text=label,
                             font=self.bold if active else self.font, fill=color)


class StatusChip(Pill):
    """顶栏定位状态，可提供手动选窗入口。"""

    def __init__(self, parent, command=None):
        super().__init__(parent, command or (lambda: None), compact=True)
        self.text, self.level = "等待地图", "off"
        self.configure(width=round(px(120)))
        self.tip = "绿灯：已定位 · 黄灯：定位中 · 灰灯：未定位"
        self.set_command(command)

    def set_command(self, command):
        self.command = command or (lambda: None)
        self.configure(cursor="hand2" if command else "", takefocus=bool(command))

    def update_state(self, text, level):
        if (text, level) != (self.text, self.level):
            self.text, self.level = text, level
            self.configure(width=self.font.measure(text) + round(px(40)))
            self.paint()

    def paint(self):
        width = self.winfo_width()
        if width <= 1:
            return
        self.delete("all")
        if not hasattr(self, "level"):
            return
        color = getattr(C, "STATUS_" + self.level.upper())
        height = self.winfo_height()
        mid = height / 2
        rounded(self, 1, 1, width - 1, height - 1, px(RADIUS_LG), fill=C.PANEL, outline=C.MUTED if self.hover else C.BORDER)
        if self.level == "ok":
            self.create_oval(px(10), mid-px(6), px(22), mid+px(6), fill="", outline=C.OK_RING, width=3)
        self.create_oval(px(12), mid-px(4), px(20), mid+px(4), fill=color, outline="")
        self.create_text(px(28), mid, text=self.text, fill=C.TEXT, font=self.font, anchor="w")


class SearchField(tk.Frame):
    """深色输入框，带占位提示文字。"""

    def __init__(self, parent, variable, placeholder):
        super().__init__(parent, background=C.FIELD, highlightthickness=1,
                         highlightbackground=C.BORDER, highlightcolor=C.ACCENT)
        self.variable, self.placeholder = variable, placeholder
        self.enabled = True
        self.icon = tk.Label(self, text="⌕", bg=C.FIELD, fg=C.MUTED, font=(FONT[0], 12))
        self.icon.pack(side="left", padx=(px(SPACE_MD), 0))
        self.entry = tk.Entry(self, textvariable=variable, bg=C.FIELD, fg=C.TEXT, relief="flat", width=1,
                              insertbackground=C.TEXT, font=(FONT[0], 10), borderwidth=0,
                              selectbackground=C.SELECTED, selectforeground=C.TEXT)
        self.entry.pack(side="left", fill="x", expand=True, padx=(px(SPACE_XS), px(SPACE_MD)), pady=px(SPACE_SM))
        self.clear_button = Pill(self, self.clear, "×", compact=True, background=C.FIELD)
        self.clear_button.tip = "清空搜索"
        self.hint = tk.Label(self, text=placeholder, bg=C.FIELD, fg=C.HINT, font=(FONT[0], 10))
        self.hint.bind("<Button-1>", lambda _: self.entry.focus_set() if self.enabled else None)
        trace = variable.trace_add("write", lambda *_: self.update_hint())
        self.bind("<Destroy>", lambda _: variable.trace_remove("write", trace))
        self.bind("<Enter>", lambda _: self.configure(highlightbackground=C.MUTED if self.enabled else C.BORDER))
        self.bind("<Leave>", lambda _: self.configure(highlightbackground=C.BORDER))
        self.entry.bind("<FocusIn>", lambda _: self.update_hint(), add=True)
        self.entry.bind("<FocusOut>", lambda _: self.update_hint(), add=True)
        self.update_hint()

    def clear(self):
        if self.enabled:
            self.variable.set("")
            self.entry.focus_set()

    def set_enabled(self, enabled):
        self.enabled = enabled
        self.entry.configure(state="normal" if enabled else "disabled")
        self.clear_button.set_enabled(enabled)
        self.paint()

    def paint(self):
        background = C.FIELD if self.enabled else C.DISABLED_BG
        self.configure(bg=background)
        self.icon.configure(bg=background, fg=C.MUTED if self.enabled else C.DISABLED_TEXT)
        self.hint.configure(bg=background, fg=C.HINT if self.enabled else C.DISABLED_TEXT)
        self.entry.configure(disabledbackground=C.DISABLED_BG, disabledforeground=C.DISABLED_TEXT)
        self.clear_button.configure(bg=background)

    def update_hint(self):
        if self.variable.get():
            self.hint.place_forget()
            self.clear_button.pack(side="right", padx=px(SPACE_XS), before=self.entry)
        else:
            self.clear_button.pack_forget()
            self.hint.place(in_=self.entry, x=px(1), rely=.5, anchor="w")
