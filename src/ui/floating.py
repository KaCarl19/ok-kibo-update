"""把一页拿出去变成小窗，再放回主窗口。

只搬控件：不开始任务，不发键鼠，不改 ok 框架源码；小窗上的「停止」和停止键调的是同一个 actions.stop_all。
页面里找主窗口一律用 main_window(self)，不要用 self.window()。

Host 管哪些页在外面、摆在哪、怎么回来。页面平时待在主窗口的哪里，由两个子类说：PageHost 是旧界面的（框架的 stack），
新外壳的是 panels/host.py 里的 PanelHost（台面）。旧界面由 ok_patches 在主窗口显示之后调 start(window)。
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache, partial

from PySide6.QtCore import QByteArray, QEvent, QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QGuiApplication, QHideEvent, QIcon, QPainter, QPen, QPixmap, QShowEvent, QWindow
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QMenu, QSizePolicy, QSlider, QStackedWidget, QToolTip,
                               QVBoxLayout, QWidget)
from ok import Logger
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.feedback import set_toast_anchor, show_toast, toast_host
from ok.ui.qt.kit.icons import icon as kit_icon
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.popover import Popover
from ok.ui.qt.kit.theme import theme
from ok.ui.qt.kit.window import TITLE_BAR_HEIGHT, ContentLayer, KitWindow
from ok.ui.qt.shell.lazy_page import LazyPage
from shiboken6 import invalidate, isValid

from src.ui import actions, look, native
from src.ui.layout_store import GAP, KEYS, MIN_OPACITY, MIN_SIZE, PATH as LAYOUT, LayoutStore, Spot, beside, fit, nearest, visible
from src.ui.panels import Button, style
from src.ui.texts import t

logger = Logger.get_logger(__name__)

WM_MOVING, WM_ENTERSIZEMOVE, WM_EXITSIZEMOVE, WM_NCMOUSEMOVE = 0x0216, 0x0231, 0x0232, 0x00A0
LEAVE = 80            # 主窗口铺满屏幕时拖不到「外面」，离开按下的位置这么远就算拖出来
FILLS = 0.8           # 主窗口占屏幕这么大时，只把左栏当放回去的地方，免得哪都放不下小窗
NARROW = 900          # 主窗口窄于这么多，「调整界面」只留图标
SAVE_MS, SCREENS_MS, BEAT_MS, UNDO_MS = 600, 300, 1000, 10_000
YIELDS = "label", "caption", "arrow", "icon", "fade"       # 小窗窄了，标题栏上先省哪样：安全标签，最小化和最大化，「放回去」前面的小箭头，软件图标，透明度
MARK = "  ↗"
PROJECT = "src"       # 只替项目自己的页面挡显示和隐藏，框架控件照常收到
ATTRIBUTES = ("tasks_page", "schedule_tab", "log_page", "diagnosis_page", "setting_tab", "about_tab", "template_tab",
              "edit_task_tab", "plugin_tab", "notification_tab", "child_session_tab")


def glyph(name: str, color: str = "text", side: int = 18) -> QIcon:
    """自己画的图标。color 是框架主题里的名字，或者一个色号。"""
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
           f'stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">{look.ICONS[name]}</svg>')
    data = svg.replace("currentColor", color if color.startswith("#") else theme.color(color).name())
    pixmap = QPixmap(side * 3, side * 3)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    QSvgRenderer(QByteArray(data.encode())).render(painter, QRectF(0, 0, side * 3, side * 3))
    painter.end()
    return QIcon(pixmap)


# ---- 给页面用的 ------------------------------------------------------------------

def main_window(widget: QWidget) -> QWidget:
    """页面在主窗口里也好、在小窗里也好，都返回主窗口。没装小窗功能时等于 widget.window()。"""
    window = widget.window()
    return window.main if isinstance(window, FloatingWindow) else window


def doing(skip=()) -> str:
    """现在在做什么，一句话；没有就是空的。认的事和 actions.stop_all 一样：写着有事在做，就一定停得掉。skip 里的任务（类名）不说。"""
    from ok import og
    executor = getattr(og, "executor", None)
    if executor is None:
        return ""
    if left := actions.counting():
        return f"{left} 秒后开始，先别碰鼠标键盘"
    if getattr(executor, "exclusive_owner", None) is not None:
        return "别的程序正在操作 ok-kibo"
    tasks = [task for task in list(executor.onetime_tasks) if type(task).__name__ not in skip]
    busy = [task for task in tasks if task.enabled]
    if busy:
        paused = executor.paused or all(getattr(task, "paused", False) for task in busy)
        return "、".join(f"「{task.name}」" for task in busy) + ("暂停了" if paused else "正在运行")
    controller = getattr(getattr(og, "app", None), "start_controller", None)
    waiting = getattr(controller, "is_task_pending", None)
    if getattr(controller, "starting", False) or callable(waiting) and any(waiting(task) is True for task in tasks):
        return "正在打开游戏"
    return ""


# ---- 搬动时不打扰页面 --------------------------------------------------------------

@lru_cache(maxsize=None)
def _reacts(cls: type) -> bool:
    return any(c.__module__.partition(".")[0] == PROJECT and ("showEvent" in vars(c) or "hideEvent" in vars(c)) for c in cls.__mro__)


class _Quiet(QObject):
    """Qt 换父窗口时一定先隐藏再显示。页面本来就一直看得见，所以这一对不该让它知道，
    不然定时器停一下、蛋点计算和现场核对会被当成「切走了」而取消。只在搬动的几十毫秒里生效。"""

    def __init__(self, page: QWidget, active: bool):
        super().__init__()
        self.targets = [w for w in (page, *page.findChildren(QWidget)) if _reacts(type(w))] if active else []
        self.before = {}

    def __enter__(self):
        for widget in self.targets:
            self.before[widget] = widget.isVisible()
            widget.installEventFilter(self)
        return self

    def eventFilter(self, _watched, event) -> bool:
        return event.type() in (QEvent.Type.Show, QEvent.Type.Hide)

    def __exit__(self, *_error):
        for widget in self.targets:
            if not isValid(widget):
                continue
            widget.removeEventFilter(self)
            now = widget.isVisible()
            if now != self.before[widget]:       # 结果和原来不一样，补发一次真实的变化
                QApplication.sendEvent(widget, QShowEvent() if now else QHideEvent())
        self.deleteLater()


class _OneLine(Label):
    """只占一行的话。放不下就从右边省略，完整的放在悬停提示里。窄过 least 就不写。"""
    least = 0

    def __init__(self):
        super().__init__("", "strong")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.full = ""

    def say(self, text: str) -> None:
        if text != self.full:
            self.full = text
            self.setToolTip(text)
            self._fit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        self.setText("" if self.width() < self.least else self.fontMetrics().elidedText(self.full, Qt.TextElideMode.ElideRight, self.width()))


# ---- 主窗口上的几样 ----------------------------------------------------------------

class Placeholder(QWidget):
    """页面在外面时，主窗口原来的位置写着它在哪。"""

    back = Signal()
    find = Signal()

    def __init__(self, title: str, small: bool = False):
        """small 是给一页上好几块里的一块用的，地方小，不画虚线框。"""
        super().__init__()
        self.title, self.small = title, small
        self.card = QFrame()
        self.card.setObjectName("outCard")
        self.card.setMaximumWidth(460)
        box = QVBoxLayout(self.card)
        box.setContentsMargins(*((12, 4, 12, 12) if small else (28, 26, 28, 26)))
        box.setSpacing(6 if small else 12)
        self.head = Label(t("win.away", name=title), "secondary" if small else "title", word_wrap=True)
        self.note = Label(t("win.away_note"), "secondary", word_wrap=True)
        self.note.setVisible(not small)
        for label in (self.head, self.note):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.back_button = Button(t("win.away_back"), variant="primary", size="small" if small else "normal")
        self.back_button.setMinimumWidth(0 if small else 180)
        self.back_button.clicked.connect(self.back)
        self.find_button = Button(t("win.away_find"), variant="subtle", size="small" if small else "normal")
        self.find_button.clicked.connect(self.find)
        box.addWidget(self.head)
        box.addWidget(self.note)
        box.addSpacing(0 if small else 6)
        box.addWidget(self.back_button, 0, Qt.AlignmentFlag.AlignHCenter)
        box.addWidget(self.find_button, 0, Qt.AlignmentFlag.AlignHCenter)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.card, 4)
        row.addStretch(1)
        layout = QVBoxLayout(self)
        if small:
            layout.setContentsMargins(0, 0, 0, 0)
        layout.addStretch(1)
        layout.addLayout(row)
        layout.addStretch(1)
        theme.install(self)
        theme.changed.connect(self._style)
        self._style()

    def rename(self, title: str) -> None:
        self.title = title
        self.head.setText(t("win.away", name=title))

    def _style(self) -> None:
        if not self.small:
            self.card.setStyleSheet(f"QFrame#outCard {{border:2px dashed {theme.color('border_strong').name()};"
                                    f"border-radius:16px; background:{theme.color('surface').name()};}}")
        self.back_button.set_icon(glyph("in", "on_accent"))


class EditStrip(QFrame):
    """点了「调整界面」才出现在页面上方。按住左边这段能把当前页拖出去；不会拖的人点按钮。"""

    def __init__(self, host: "Host"):
        super().__init__()
        self.host = host
        self.setObjectName("editStrip")
        self.setFixedHeight(46)
        self.grip = QLabel()
        self.grip.setFixedSize(20, 20)
        self.text = _OneLine()
        self.out_button = Button("拿出去", size="small", variant="tonal")
        self.all_button = Button("小窗全部放回去", size="small")
        self.out_button.clicked.connect(host.toggle_current)
        self.all_button.clicked.connect(host.dock_all)
        for label in (self.grip, self.text):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 0, 12, 0)
        row.setSpacing(10)
        row.addWidget(self.grip)
        row.addWidget(self.text, 1)
        row.addWidget(self.out_button)
        row.addWidget(self.all_button)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setAccessibleName("调整界面")
        theme.install(self)
        theme.changed.connect(self._style)
        self._style()
        self.hide()

    def _style(self) -> None:
        accent = theme.color("accent")
        self.setStyleSheet(theme.stylesheet() + f"QFrame#editStrip {{background:rgba({accent.red()},{accent.green()},"
                           f"{accent.blue()},38); border-bottom:1px solid {accent.name()};}}")
        self.grip.setPixmap(glyph("grip").pixmap(20, 20))
        self.out_button.set_icon(glyph("out"))

    def refresh(self) -> None:
        page, title = self.host.current()
        out, count = self.host.is_out(page), len(self.host.outside())
        stay = "" if out or page is None else self.host.blocked(page)
        self.text.say(f"「{title}」在外面的小窗里" if out else f"按住这里拖到窗口外面，就能把「{title}」拿出去")
        self.out_button.setText("放回去" if out else "拿出去")
        self.out_button.set_icon(glyph("in" if out else "out"))
        self.out_button.setEnabled(not stay)
        self.out_button.setToolTip(stay)
        self._show_all(count)

    def _show_all(self, count: int) -> None:
        self.all_button.setText(f"小窗全部放回去（{count}）" if count else "小窗全部放回去")
        self.all_button.setEnabled(bool(count))


class LockButton(Button):
    """顶栏里的开关。平时锁着，点一下才能拖。每次打开软件都是锁着的。"""

    def __init__(self, host: "Host"):
        super().__init__("调整界面", size="small", variant="subtle")
        self.host = host
        self.clicked.connect(lambda: host.set_unlocked(not host.unlocked))
        host.lock_changed.connect(self.sync)
        theme.changed.connect(self.sync)
        self.sync()

    def sync(self, *_args) -> None:
        on = self.host.unlocked
        name = "调好了" if on else "调整界面"
        self.setText("" if self.host.window.width() < NARROW else name)
        self.setAccessibleName(name)                          # 写字的时候会把名字一起换掉，窄了只剩图标，名字还得在，所以放在后面
        self.setToolTip("锁上，免得误拖" if on else "点一下，就能按住左边的页名拖到窗口外面。锁着时点右键也能拿出去")
        self.set_variant("primary" if on else "subtle")
        self.set_icon(glyph("unlock" if on else "lock", self.host.ink() if on else "text"))


class _Outline(QWidget):
    """盖在窗口上的描边和一句话。用来提示「松手就放回来」，也用来闪一下告诉用户窗口在这。"""

    def __init__(self, window: QWidget):
        super().__init__(window)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.text, self.spot = "", None                       # spot：松手以后它回到哪一块
        self.strength = 1.0
        self._fade = QVariantAnimation(self)
        self._fade.setDuration(900)
        self._fade.setStartValue(1.0)
        self._fade.setEndValue(0.0)
        self._fade.valueChanged.connect(self._step)
        self._fade.finished.connect(self.hide)
        self.hide()

    def _step(self, value) -> None:
        self.strength = float(value)
        self.update()

    def show_text(self, rect: QRect, text: str, spot: QRect | None = None) -> None:
        """文字靠上写。拖着的小窗正盖在主窗口中间，写在中间会被挡住。spot 和 rect 用同一套坐标。"""
        self._fade.stop()
        self.strength, self.text, self.spot = 1.0, text, spot.translated(-rect.topLeft()) if spot is not None else None
        self.setGeometry(rect)
        self.show()
        self.raise_()
        self.update()

    def flash(self, rect: QRect | None = None, times: int = 1) -> None:
        """闪整个窗口的边，或者只闪 rect 这一块。Windows 里关了动画效果的，亮着不动，到时候收。"""
        self.text, self.spot, self.strength = "", None, 1.0
        self._fade.setEndValue(0.0 if native.animated() else 1.0)
        self.setGeometry(self.parentWidget().rect() if rect is None else rect)
        self.show()
        self.raise_()
        self._fade.stop()
        self._fade.setLoopCount(times)
        self._fade.start()

    def flashing(self) -> bool:
        return self._fade.state() == QVariantAnimation.State.Running

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setOpacity(self.strength)
        accent = theme.color("accent")
        rect = QRectF(self.rect()).adjusted(3, 3, -3, -3)
        if self.text:
            painter.fillRect(self.rect(), QColor(0, 0, 0, 120))
            fill = QColor(accent)
            fill.setAlphaF(0.22)
            painter.setBrush(fill)
        painter.setPen(QPen(accent, 4, Qt.PenStyle.DashLine if self.text else Qt.PenStyle.SolidLine))
        painter.drawRoundedRect(rect, 12, 12)
        if self.spot is not None:
            painter.setPen(QPen(accent, 3, Qt.PenStyle.DashLine))
            painter.drawRoundedRect(QRectF(self.spot).adjusted(2, 2, -2, -2), look.RADIUS["panel"], look.RADIUS["panel"])
        if self.text:
            font = painter.font()
            font.setPixelSize(20 if self.width() > 320 else 15)
            font.setBold(True)
            painter.setFont(font)
            place = int(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter | Qt.TextFlag.TextWordWrap)
            top = 18 if self.height() < 120 else 64
            box = painter.boundingRect(rect.adjusted(26, top, -26, 0), place, self.text).adjusted(-16, -8, 16, 8)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent)
            painter.drawRoundedRect(box, 10, 10)
            painter.setPen(QColor("#062A3A" if accent.lightnessF() > 0.55 else "#FFFFFF"))
            painter.drawText(box, int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap), self.text)


class Ghost(QWidget):
    """拖的时候跟着鼠标走的小牌子。不接鼠标，不拿焦点。"""

    def __init__(self):
        super().__init__(None, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.title, self.words, self.ready = "", "", False
        self.resize(236, 64)

    def _face(self, bold: bool) -> QFont:
        font = self.font()
        font.setPixelSize(14 if bold else 12)
        font.setBold(bold)
        return font

    def follow(self, pos: QPoint, title: str, words: str, ready: bool) -> None:
        """上面一行是拖的东西，下面写松手会怎样，放不下就折行。ready：现在松手算数。整块留在屏幕里。"""
        if (title, words, ready) != (self.title, self.words, self.ready):
            self.title, self.words, self.ready = title, words, ready
            wide = min(230, max(QFontMetrics(self._face(True)).horizontalAdvance(title), QFontMetrics(self._face(False)).horizontalAdvance(words)) + 2)
            tall = QFontMetrics(self._face(False)).boundingRect(QRect(0, 0, wide, 999), int(Qt.TextFlag.TextWordWrap), words).height()
            self.resize(40 + wide + 14, 34 + tall + 12)
            self.update()
        rect = QRect(pos + QPoint(14, 12), self.size())
        if (screen := QGuiApplication.screenAt(pos)) is not None:
            area = screen.geometry()
            rect.moveTopLeft(QPoint(min(rect.x(), area.right() - rect.width()), min(rect.y(), area.bottom() - rect.height())))
        self.setGeometry(rect)
        if not self.isVisible():
            self.show()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = "accent" if self.ready else "text_secondary"
        painter.setPen(QPen(theme.color("accent" if self.ready else "border_strong"), 2))
        painter.setBrush(theme.color("surface"))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 10, 10)
        painter.drawPixmap(QPoint(12, 14), glyph("grip", color).pixmap(18, 18))
        painter.setFont(self._face(True))
        painter.setPen(theme.color("text"))
        painter.drawText(QRect(40, 10, self.width() - 52, 22), Qt.AlignmentFlag.AlignVCenter,
                         painter.fontMetrics().elidedText(self.title, Qt.TextElideMode.ElideRight, self.width() - 52))
        painter.setFont(self._face(False))
        painter.setPen(theme.color(color))
        painter.drawText(QRect(40, 34, self.width() - 52, self.height() - 40), int(Qt.TextFlag.TextWordWrap), self.words)


# ---- 小窗 -----------------------------------------------------------------------

class StopStrip(QFrame):
    """小窗顶上的一条：在做什么，和「停止」。没有在做的事就不出现，不占地方。

    新外壳里还会出现「去处理」（停下来要人帮忙时），红字的「已允许操作付费内容」（点一下就关），和刚拿出来那十秒的「撤销」。"""

    HEIGHT = 40
    stopped = Signal()
    asked = Signal()
    paid_off = Signal()

    def __init__(self):
        super().__init__()
        self.setObjectName("stopStrip")
        self.setFixedHeight(self.HEIGHT)
        self.help = False
        self.settled, self.halt = actions.Settled(), actions.stop_all          # halt：新外壳换成自己的，停完马上重画
        self.text = _OneLine()
        self.paid_button = Button(t("strip_adv.paid_on"), size="small", variant="danger")
        self.help_button = Button(t("strip.go_help"), size="small", variant="primary")
        self.undo_button = Button(t("win.undo"), size="small")
        self.stop_button = Button(t("tray.stop"), kit_icon("stop", "on_accent"), "primary", "small")
        self.stop_button.setObjectName("stopNow")
        self.stop_button.clicked.connect(self._stop)
        self.help_button.clicked.connect(self.asked)
        self.undo_button.clicked.connect(lambda: self.undo())
        self.paid_button.clicked.connect(self.paid_off)
        self.undo = None                                      # 刚拿出来的这十秒，点「撤销」做什么
        self.fresh = QTimer(self, singleShot=True, interval=UNDO_MS)
        self.fresh.timeout.connect(self.offer)
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 0, 8, 0)
        row.setSpacing(10)
        row.addWidget(self.text, 1)
        for button in (self.paid_button, self.help_button, self.undo_button, self.stop_button):
            row.addWidget(button)
        for button in (self.paid_button, self.help_button, self.undo_button):
            button.hide()
        theme.install(self)
        theme.changed.connect(self._style)
        self._style()
        self.hide()

    def _style(self) -> None:
        red = look.color("stop")
        self.setStyleSheet(theme.stylesheet() + f"""
            QFrame#stopStrip {{background:{theme.color('sidebar').name()}; border-bottom:1px solid {theme.color('border').name()};}}
            Button[variant="primary"] QLabel#buttonText {{color:{look.color('on_accent')};}}
            Button#stopNow {{background:{red}; border-color:{red};}}
            Button#stopNow:hover {{border-color:{theme.color('text').name()};}}
            Button#stopNow QLabel#buttonText {{color:{look.color('on_stop')};}}""")
        self.text.setStyleSheet(f"color:{look.color('bad')};" if self.help else "")

    def _stop(self) -> None:
        if self.settled:                                      # 刚冒出来、刚从「去处理」换过来的那一下，手是冲着别的去的
            self.halt()
            self.stopped.emit()

    def show_state(self, say: str, key: str, *, stop: bool = True, help: bool = False, paid: bool = False, halt: str = "") -> None:
        """halt：「停止」这时候写什么，空的就写「停止」。"""
        new = self.undo is not None and not (say or paid)        # 有要紧的话就让开，说完还没到十秒再回来
        self.text.say(t("win.undo_out") if new else say)
        if key != self.stop_button.hint():
            self.stop_button.set_hint(key)
        self.stop_button.setText(halt or t("tray.stop"))
        for button, on in ((self.stop_button, stop and not new), (self.help_button, help), (self.paid_button, paid), (self.undo_button, new)):
            button.setVisible(on)
        if help != self.help:
            self.help = help
            self._style()
        self.setVisible(bool(say) or paid or new)
        self.settled.show(self.stop_button.text() if stop and (say or paid) else None)

    def offer(self, undo=None) -> None:
        """刚拿出来：十秒里写着「拿出去了　撤销」。不带参数就是收掉。"""
        (self.fresh.start if undo is not None else self.fresh.stop)()
        self.undo = undo
        if undo is None and not self.undo_button.isHidden():
            self.undo_button.hide()
            self.hide()


class _Places(QMenu):
    """「摆放」的单子。放到哪个角、多大，点了不收，能连着试；别的点了就收。"""

    def _stays(self, action) -> bool:
        if action is None or not action.isEnabled() or action.data() != "stays":
            return False
        action.trigger()
        return True

    def mouseReleaseEvent(self, event) -> None:
        if not self._stays(self.actionAt(event.position().toPoint())):
            super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() not in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space) or not self._stays(self.activeAction()):
            super().keyPressEvent(event)


class FloatingWindow(KitWindow):
    """装着一页的小窗。点叉等于放回去。

    用完只藏、不销毁：「子会话」页的远程桌面是挂在顶层窗口上的原生子窗口，
    顶层窗口一销毁，Windows 会连它一起销毁，后台桌面随之断开。
    """

    # 框架造窗口的半路上系统就会报「窗口挪了、变大了」，那时候下面这些都还没接上，先当成什么都没有
    host = page = label = outline = _spared = _from = None               # label：名字旁边的安全标签，新外壳给
    pinned = through = hidden_from_capture = held = _moving = False      # held：他正按着边框、标题在拖
    warning, _back_wide = "", 0        # 鼠标会穿过去时标题上写的话；「放回去」多宽
    wide_later = False                 # 上次是最大化的，等用户点到它再最大化。软件在后台时就做会抢走游戏的焦点
    own = None                         # 他摆在哪、多大，存盘存的就是它。顶上多出一条临时撑高的不算
    seen = QRect()                     # 上一次看到的样子，和现在不一样就是他又动过
    owes = False                       # 最小能缩到多小变了，还没照着撑开、缩回去。收在任务栏里、铺满屏幕的时候先欠着
    ours = 0                           # 正在自己撑高、缩回去，这时候的挪动不是他做的。会套着来：一撑高，提醒条换了行，又要再量一次

    def windowHandle(self):
        """新窗口的地址正好是哪个刚删掉的东西用过的，PySide 偶尔会把它认成那个东西，页面就拿不出去了（2026-12-24 测试里碰到一次）。作废了再要一次就对。"""
        handle = super().windowHandle()
        if handle is not None and not isinstance(handle, QWindow):
            invalidate(handle)
            handle = super().windowHandle()
        return handle

    def __init__(self, host: "Host", title: str, icon: QIcon):
        super().__init__()
        self.host, self.name = host, title
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        # KitWindow 一构造就建好了系统窗口，Qt 只在那一刻把上面的属性抄过去，这里已经晚了。
        # 不直接写到系统窗口上，真机上每次弹出都会抢走游戏的焦点。
        self.windowHandle().setProperty("_q_showWithoutActivating", True)
        self.setMinimumSize(MIN_SIZE)
        self.setWindowTitle(f"{title} · ok-kibo")
        self.setWindowIcon(icon)
        self._fill_title_bar()
        self.stop_strip = StopStrip()
        self.stop_strip.stopped.connect(host.tick)
        self.stop_strip.fresh.timeout.connect(self.settle_top)       # 十秒到了，那一条自己收掉，小窗马上缩回去
        top = QWidget()                                       # 那一条，新外壳还会往下面放提醒条。小提示从它下沿往下排，都不挡
        self.top = QVBoxLayout(top)
        layer = ContentLayer()
        self.holder, body = QVBoxLayout(layer), QVBoxLayout(self.body)
        for box in (self.top, self.holder, body):
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(0)
        self.top.addWidget(self.stop_strip)
        body.addWidget(top)
        body.addWidget(layer, 1)
        set_toast_anchor(self, top, gap=0)
        self.outline = _Outline(self)
        self.fade_card = Popover(self)
        self.fade_card.setFixedWidth(230)
        column = QVBoxLayout(self.fade_card)
        column.setContentsMargins(14, 12, 14, 12)
        self.fade_label = Label("", "strong")
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(round(MIN_OPACITY * 100), 100)
        self.slider.setValue(100)
        self.slider.setAccessibleName(t("win_adv.fade"))
        self.slider.valueChanged.connect(lambda value: self.set_opacity(value / 100))
        column.addWidget(self.fade_label)
        column.addWidget(self.slider)
        theme.changed.connect(self.style_buttons)
        self.style_buttons()

    def _fill_title_bar(self) -> None:
        bar = self.title_bar
        self.pin_button = Button(size="small", variant="subtle", name=t("win.pin"))
        self.pin_button.setCheckable(True)
        self.pin_button.toggled.connect(self.set_pinned)
        self.place_button = Button(size="small", variant="subtle", name=t("win.place"))
        self.place_button.setToolTip(t("win.place_tip"))
        self.place_button.clicked.connect(lambda: self.places().popup(self.place_button.mapToGlobal(QPoint(0, self.place_button.height() + 4))))
        self.fade_button = Button(size="small", variant="subtle", name=t("win_adv.fade"))
        self.fade_button.setToolTip(t("win_adv.fade"))
        self.fade_button.clicked.connect(lambda: self.show_fade(self.fade_button))
        self.back_button = Button(t("win.dock"), size="small", variant="tonal")
        self.back_button.setToolTip(t("win.dock_tip"))
        self.back_button.clicked.connect(self.close)
        bar.close_button.setToolTip(t("win.close_tip"))
        # 只有图标的按钮要有名字，不然读屏软件念不出来
        for button, name in ((bar.close_button, t("win.dock")), (bar.minimize_button, t("win.small")), (bar.maximize_button, t("win.big"))):
            button.setAccessibleName(name)
        bar.title_label.setMinimumWidth(1)                    # 写多长由 fit_title 定，别让它撑着小窗缩不小
        for button in (self.pin_button, self.place_button, self.fade_button, self.back_button):
            bar.content.addWidget(button)
        row = bar.layout()
        row.setStretch(row.indexOf(bar.minimize_button) - 1, 0)      # 去掉右边那根弹簧，按钮靠右
        theme.uninstall(bar)                                  # 换成项目自己的样式：走到哪个按钮上看得见框

    @property
    def main(self) -> QWidget:
        return self.host.window

    def rename(self, title: str) -> None:
        if title != self.name:
            self.name = title
            self.setWindowTitle(f"{title} · ok-kibo")
            self.fit_title()

    def _init_native_frame(self) -> None:
        """框架第一次显示时调。它自己那份会激活窗口，换成不激活的。"""
        if native.add_frame(int(self.winId())):
            self._apply_dark_frame()
            self._apply_backdrop()

    # -- 外观 --
    def style_buttons(self) -> None:
        """刚造好、换了主题、换了模式时叫。"""
        style(self.title_bar)
        self.place_button.set_icon(glyph("corner"))
        self.fade_button.set_icon(glyph("fade"))
        self.back_button.set_icon(glyph("in"))
        self._back_wide = self.back_button.sizeHint().width()
        self._show_pin()
        self._show_fade()
        self._spared = None
        self.fit_title()

    def _show_pin(self) -> None:
        self.pin_button.set_icon(glyph("pin", "accent" if self.pinned else "text"))
        name = t("win.unpin" if self.pinned else "win.pin")
        self.pin_button.setToolTip(name)
        self.pin_button.setAccessibleName(name)

    def _show_fade(self) -> None:
        self.fade_label.setText(t("win_adv.fade_now", n=self.slider.value()))

    def set_label(self, label: QWidget) -> None:
        """名字旁边挂安全标签。"""
        self.label = label
        self.title_bar.layout().insertWidget(2, label)
        self.style_buttons()

    def _beside_name(self, spared) -> int:
        """标题栏上除了名字一共占多宽。照 TitleBar 的布局算：左边空 14，外面一排间隔 10，里面那组按钮间隔 8。"""
        bar, inner = self.title_bar, [30, 30, self._back_wide - (21 if "arrow" in spared else 0)]
        if self.host.advanced() and "fade" not in spared:
            inner.append(30)
        outer = [sum(inner) + 8 * (len(inner) - 1), bar.close_button.width()]
        if "icon" not in spared:
            outer.append(22)
        if "caption" not in spared:
            outer += [bar.minimize_button.width(), bar.maximize_button.width()]
        if self.label is not None and "label" not in spared:
            outer.append(self.label.sizeHint().width())
        return 14 + sum(outer) + 10 * len(outer)

    def fit_title(self) -> None:
        """窄了就按 YIELDS 的先后省，名字至少露五个字；透明度省掉以后在「摆放」里。图钉、「摆放」「放回去」和叉一直都在。
        鼠标会穿过去的时候反正点不到，全收起来，整条只写怎么停。"""
        bar, wide = self.title_bar, self.width()
        bar.title_label.ensurePolished()                      # 字体写在样式里，没套上之前量出来的不准
        size = bar.title_label.fontMetrics()
        words = self.warning or self.name
        least, spared = min(size.horizontalAdvance(words), size.horizontalAdvance(words[:5]) + 14), set()
        for part in YIELDS:
            if self._beside_name(spared) + least <= wide:
                break
            spared.add(part)
        if (state := (bool(self.warning), self.host.advanced(), frozenset(spared))) != self._spared:
            self._spared, on = state, not self.warning
            self.back_button.set_icon(None if "arrow" in spared else glyph("in"))
            shown = {self.pin_button: on, self.place_button: on, self.back_button: on, bar.close_button: on, bar.icon_label: on and "icon" not in spared,
                     self.fade_button: on and self.host.advanced() and "fade" not in spared,
                     bar.minimize_button: on and "caption" not in spared, bar.maximize_button: on and "caption" not in spared}
            if self.label is not None:
                shown[self.label] = on and "label" not in spared
            for widget, visible in shown.items():
                widget.setVisible(visible)
        room = wide - (28 if self.warning else self._beside_name(spared))
        said = size.elidedText(words, Qt.TextElideMode.ElideRight, max(1, room))
        if said != bar.title_label.text():
            bar.title_label.setText(said)
        bar.title_label.setToolTip("" if said == words else words)

    def opacity(self) -> float:
        return self.slider.value() / 100

    def set_opacity(self, value: float) -> None:
        value = min(1.0, max(MIN_OPACITY, float(value)))
        self.slider.blockSignals(True)
        self.slider.setValue(round(value * 100))
        self.slider.blockSignals(False)
        self.setWindowOpacity(value)
        if self.through:                                      # Qt 改透明度时会动分层属性，穿透靠它，再设一次
            native.click_through(int(self.winId()), True, value)
        self._show_fade()
        self.host.remember(self)

    def set_pinned(self, on: bool) -> None:
        self.pinned = bool(on)
        self.pin_button.blockSignals(True)
        self.pin_button.setChecked(self.pinned)
        self.pin_button.blockSignals(False)
        native.topmost(int(self.winId()), self.pinned)
        self._show_pin()
        self.host.remember(self)

    def set_guard(self, through: bool, hidden: bool) -> None:
        """盖在游戏上时的保护，由 capture_guard 决定：鼠标穿过去；截屏幕的方式截不到。"""
        if through != self.through:
            self.through = through
            native.click_through(int(self.winId()), through, self.opacity())
        # 这时点不到它，要写清楚，不然用户以为卡死了。停止键能在设置里换，也能关掉，不能写死。
        key = self.main.run_bar.hotkey() if through else ""
        warning = (t("win.through", key=key) if key else t("win.through_off")) if through else ""
        if warning != self.warning:
            self.warning = warning
            self.fit_title()
        if hidden != self.hidden_from_capture:
            self.hidden_from_capture = hidden
            native.hide_from_capture(int(self.winId()), hidden)

    def show_state(self, say: str, key: str, **more) -> None:
        """顶上那一条。小提示出现在它下面，不挡「停止」。"""
        was = self.stop_strip.isHidden()
        self.stop_strip.show_state(say, key, **more)
        if was != self.stop_strip.isHidden():
            self.settle_top()

    def settle_top(self) -> None:
        """顶上多了或少了一条：先排好位置，再让小提示跟着挪。"""
        for box in (self.top, self.body.layout()):
            box.activate()
        if self.page is not None:
            self.fit_minimum()
        toast_host(self).layout()

    # -- 装页面 --
    def take(self, page: QWidget) -> None:
        self.page = page
        self.holder.addWidget(page)
        self.fit_minimum()

    def area(self) -> QRect:
        """它在哪块屏幕上，那块能用的地方。"""
        areas = self.host.areas()
        return nearest(self.own, areas) if self.own is not None and areas else self.main.screen().availableGeometry()

    def least(self) -> QSize:
        """顶上没有多出来的那几条时，最小多大。"""
        return self.host.least(self.page).boundedTo(self.area().size())

    def large(self) -> bool:
        """正收在任务栏里，或者铺满着。"""
        return self.isMaximized() or self.isMinimized() or native.zoomed(int(self.winId()))

    def fit_minimum(self) -> None:
        """每页能缩到多小不一样，有的打开以后还会变，顶上多出提醒条时也要更高。右上角的「放回去」和叉不能撑到屏幕外面。"""
        if self.held:                                         # 正拖着，松手再量。半路上改了高，Windows 下一下又按起拖时的边框摆回去，来回跳
            return
        if self._took():                                      # 系统还原它的时候没单独说一声的，每拍对一遍
            self.host.remember(self)
        more = max(0, self.top.sizeHint().height() - self.host.spare(self.page))
        size = (self.host.least(self.page) + QSize(0, more)).boundedTo(self.area().size())
        if size != self.minimumSize():
            self.owes, self.ours = True, self.ours + 1
            self.setMinimumSize(size)                         # 比这小的，Qt 当场就撑大了
            self.ours -= 1
        if self.owes and self.own is not None and not self.large():
            self._settle_size()

    def put(self, rect: QRect) -> None:
        """摆到这里，算他摆的。"""
        self.own = QRect(rect)
        self._settle_size()
        self.host.remember(self)

    def _settle_size(self) -> None:
        """他摆的大小够用就照他的。不够，先撑大、整个露在屏幕里，不够的那几条收了再照他的。"""
        want = QRect(self.own.topLeft(), self.own.size().expandedTo(self.minimumSize()))
        want = fit(want, self.host.areas(), whole=want.size() != self.own.size(), minimum=self.minimumSize())
        self.owes, self.ours = False, self.ours + 1
        self.setGeometry(want)
        if self.isVisible() and self.windowHandle().geometry() != want:
            self.windowHandle().setGeometry(want)             # 刚点回来，系统的消息还在排队：控件以为大小早对了，只替我们挪了位置
        self.seen, self.ours = self._real(), self.ours - 1

    def _real(self) -> QRect:
        """照系统窗口真正在哪算：还原时大小和位置分两下报上来，中间那一下控件自己说的对不上。"""
        return self.windowHandle().geometry() if self.isVisible() else self.geometry()

    def _took(self) -> bool:
        """他挪了、改了大小，记下来，返回 True。只拉宽了就只记宽：临时撑高的那一截、为它往上顶的那一截都不算他的。
        还欠着没补的，是系统还原出来的旧样子，不算。"""
        own = self.own
        if own is None or self.ours or self.held or self.owes or self.large():
            return False
        now = self._real()
        x, y, wide, high = (abs(a - b) > 1 for a, b in zip(now.getRect(), self.seen.getRect()))
        if not (x or y or wide or high):
            return False
        whole = not (wide or high)                            # 没改大小，就是整个挪走了：挪到哪算哪
        self.own = QRect(now.x() if x or whole else own.x(), now.y() if y or high or whole else own.y(),
                         now.width() if wide else own.width(), now.height() if high else own.height())
        self.seen = now
        return True

    def release(self) -> None:
        self.holder.removeWidget(self.page)
        self.page = None

    # -- 摆放、透明度 --
    def places(self) -> QMenu:
        """「摆放」：给不会拖的人用。每次现造，收起来就扔。菜单归这个小窗名下，才盖得住按着图钉的它自己。"""
        menu = _Places(self.title_bar)
        menu.aboutToHide.connect(menu.deleteLater)

        def head(words):
            menu.addAction(words).setEnabled(False)

        def add(words, call, kind="stays"):
            action = menu.addAction(words)
            action.setData(kind)
            action.triggered.connect(call)
        head(t("win.place_where"))
        for words, right, low in ((t("win.place_lt"), False, False), (t("win.place_rt"), True, False), (t("win.place_lb"), False, True),
                                  (t("win.place_rb"), True, True)):
            add(words, partial(self.put_in, right, low))
        if len(self.host.areas()) > 1:
            add(t("win.place_other"), self.change_screen)
        menu.addSeparator()
        head(t("win.place_size"))
        for words, times in ((t("win.size_s"), 1), (t("win.size_m"), 1.4), (t("win.size_l"), 2)):
            add(words, partial(self.grow_to, times))
        if self.host.advanced() and self.fade_button.isHidden():
            menu.addSeparator()
            add(t("win_adv.fade_more"), lambda: self.show_fade(self.place_button), "")
        return menu

    def _settle(self) -> tuple:
        """要挪、要改大小之前：先退出最大化。返回它在哪块屏幕，和他摆的位置。"""
        self.wide_later = False
        self.setWindowState(Qt.WindowState.WindowNoState)
        return self.area(), QRect(self.own)

    def put_in(self, right: bool, low: bool, *_checked) -> None:
        """放到这块屏幕的哪个角，离边一点。"""
        area, rect = self._settle()
        area = area.adjusted(GAP, GAP, -GAP, -GAP)
        rect.moveLeft(area.left())
        rect.moveTop(area.top())
        if right:
            rect.moveRight(area.right())
        if low:
            rect.moveBottom(area.bottom())
        self.put(fit(rect, self.host.areas(), whole=True, minimum=self.least()))

    def grow_to(self, times: float, *_checked) -> None:
        """小、中、大：最小那么大的几倍，顶上临时多出来的不算。变大以后整个都得在屏幕里。"""
        area, rect = self._settle()
        area = area.adjusted(GAP, GAP, -GAP, -GAP)
        rect.setSize((self.least() * times).boundedTo(area.size()))
        self.put(fit(rect, [area], whole=True, minimum=self.least()))

    def change_screen(self, *_checked) -> None:
        """换到下一块屏幕，离那块左上角还是那么远。"""
        area, rect = self._settle()
        areas = self.host.areas()
        there = areas[(areas.index(area) + 1) % len(areas)]
        rect.translate(there.topLeft() - area.topLeft())
        self.put(fit(rect, [there], whole=True, minimum=self.least()))

    def show_fade(self, source: QWidget) -> None:
        """透明度的小卡出在顶上那一条的下面，不盖住「停止」。"""
        if self.fade_card.isVisible():
            self.fade_card.close_popover()
            return
        top = self.top.parentWidget()
        low, bottom = top.mapTo(self, QPoint(0, top.height())).y(), source.mapTo(self, QPoint(0, source.height())).y()
        self.fade_card.popup(source, above=False, gap=max(8, low - bottom + 8))

    def dialogs(self) -> list:
        """开着的确认框。它们是小窗的子控件，小窗收起时会一起没掉，所以要先答完。"""
        return [d for d in self.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly)
                if isinstance(d, (Dialog, QDialog)) and d.isVisible()]

    # -- 事件 --
    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self.pinned:
            native.topmost(int(self.winId()), True)

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        if self.host is None:
            return
        self._took()
        self.host.moved(self)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.host is None:
            return
        if self.outline is not None:                          # 接上了，标题栏上那几样还没造全
            if self.outline.isVisible():
                self.outline.setGeometry(self.rect())
            self.fit_title()
        self._took()
        self.host.moved(self)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and self.page is not None:
            QTimer.singleShot(0, self, self._back_to_size)    # 等系统把这次最大化、还原做完
        if event.type() == QEvent.Type.ActivationChange and self.wide_later and self.isActiveWindow():
            self.wide_later = False
            self.setWindowState(self.windowState() | Qt.WindowState.WindowMaximized)

    def _back_to_size(self) -> None:
        """收着、铺满、正拖着的时候欠下的撑高、缩回，一点回来、一松手就补上，不等下一拍。"""
        if self.page is not None:
            self.fit_minimum()
            self.host.remember(self)

    def closeEvent(self, event) -> None:
        if self.host.exiting():                               # 退出时 Qt 挨个关窗口，有一个不让关就整个不退了
            self.host.shutdown()
            event.accept()
            return
        event.ignore()
        if self.page is not None:
            self.host.dock(self.page)

    def nativeEvent(self, event_type, message):
        # 按住标题挪动时是 Windows 自己在拖，Qt 收不到鼠标松开，只能听系统的移动消息。
        if event_type == b"windows_generic_MSG" and self.outline is not None:
            from ctypes import wintypes
            code = wintypes.MSG.from_address(int(message)).message
            if code == WM_NCMOUSEMOVE:                        # 标题那一片算系统的，名字被省略时 Qt 自己不会弹出全名
                label = self.title_bar.title_label
                if label.toolTip() and label.rect().contains(label.mapFromGlobal(QCursor.pos())):
                    QToolTip.showText(QCursor.pos(), label.toolTip(), label)
            if code == WM_ENTERSIZEMOVE:
                self.held, self._moving, self._from = True, False, (self.screen(), self._real())
            elif code == WM_MOVING:                           # 改大小时来的是 WM_SIZING，不会误判
                self._moving = True
                self.host.hover_dock(self, QCursor.pos())
            elif code == WM_EXITSIZEMOVE:                     # 等系统的移动过程完全结束再搬页面、再记
                if self._moving:
                    QTimer.singleShot(0, self, partial(self._let_go, *self._from, QCursor.pos()))
                QTimer.singleShot(0, self, self._back_to_size)
                self.held = self._moving = False
        return super().nativeEvent(event_type, message)

    def _let_go(self, screen, before, pos: QPoint) -> None:
        """标题拖完了。半路按 Esc 的，系统把它放回原处，也说「拖完了」：鼠标可能正停在主窗口上，不能当成松手。
        照系统窗口真正在哪比，而且等这一拍：Qt 自己要晚一点才知道它挪回去了。"""
        if self._real() == before:
            self.host.clear_hint(self)
        else:
            self.host.drop_dock(self, pos, self.screen() is not screen)


# ---- 管着哪些页面在外面 --------------------------------------------------------------

PRESSED = QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick       # 按下。刚点过一下又按住的，Qt 报的是双击


class _DragOut(QObject):
    """左栏每一项和调整条共用的「按住往外拖」，锁着时不动，新外壳里会说一句为什么。页名点右键的菜单也在这里，锁着也能用。"""

    def __init__(self, host: "Host"):
        super().__init__(host)
        self.host = host
        self.source = self.page = self.ghost = None
        self.start = QPoint()
        self.dragging = False

    def eventFilter(self, watched, event) -> bool:
        kind = event.type()
        if self.source is None:
            return self._idle(watched, event, kind)
        if self.dragging and kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.stop()
            return True
        if self.dragging and kind == QEvent.Type.WindowDeactivate and watched is self.host.window:
            self.stop()                                       # 拖到一半切去别的程序，不留下跟着鼠标的牌子
        elif watched is not self.source:
            return False
        elif kind == QEvent.Type.MouseMove:
            return self._follow(event.globalPosition().toPoint())
        elif kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:       # 中间点一下右键，左键还按着
            self._drop(event.globalPosition().toPoint())
        elif kind == QEvent.Type.Hide:
            self.stop()
        return False

    def _idle(self, watched, event, kind) -> bool:
        if kind == QEvent.Type.ContextMenu:
            page = self.host.page_for(watched)
            if page is not None:
                self.host.show_menu(page, event.globalPos(), watched)
                return True
        elif kind in PRESSED and event.button() == Qt.MouseButton.LeftButton and (self.host.unlocked or self.host.explains):
            page = self.host.page_for(watched)
            if page is not None and (not self.host.is_out(page) or self.host.sorts(watched)):
                self.source, self.page, self.start = watched, page, event.globalPosition().toPoint()
        return False

    def _follow(self, pos: QPoint) -> bool:
        if not self.dragging:
            if (pos - self.start).manhattanLength() < QApplication.startDragDistance():
                return False
            if not self.host.unlocked:
                if not self.source.rect().contains(self.source.mapFromGlobal(pos)):          # 还在这一项上，松手仍然算点它
                    self.stop()
                    self.host.explain()
                return False
            self.dragging = True
            if hasattr(self.source, "setDown"):
                self.source.setDown(False)                    # 松手时不再当成点击
            QApplication.instance().installEventFilter(self)
        if self.ghost is None:
            self.ghost = Ghost()
        seat, out, name = self.host.over_side(pos, self.source), self.host.is_out(self.page), self.host.title(self.page)
        leaves, stay = not seat and not out and self.host.leaves(pos, self.source), self.host.blocked(self.page)
        self.ghost.follow(pos, name, t("edit.drop_line") if seat else t("win.away", name=name) if out else (stay or t("edit.drop_out")) if leaves
                          else self.host.not_yet(), seat or leaves and not stay)
        return True

    def _drop(self, pos: QPoint) -> None:
        page, source, dragging = self.page, self.source, self.dragging
        self.stop()
        if dragging and self.host.drop_side(pos, source):
            return
        if dragging and not self.host.is_out(page) and self.host.leaves(pos, source):
            # 让按钮先处理完这次松手，再搬页面。
            QTimer.singleShot(0, self.host, lambda: self.host.detach(page, pos, user=True))
        elif dragging and hasattr(source, "setDown") and source.rect().contains(source.mapFromGlobal(pos)):
            source.setDown(True)                              # 手抖了一下又回到原处松开，仍然算点击

    def stop(self) -> None:
        if self.dragging:
            QApplication.instance().removeEventFilter(self)
        self.source = self.page = None
        self.dragging = False
        self.host.clear_side()
        if self.ghost is not None:
            self.ghost.hide()


@dataclass
class _Out:
    key: str
    page: QWidget
    title: str
    slot: QWidget                                             # 主窗口原来的位置上，写着它在哪的那一块
    frame: FloatingWindow


class Host(QObject):
    """哪些页在外面、摆在哪、怎么回来。一个主窗口一个，挂在 window._kibo_pages。

    页面平时待在主窗口的哪里，由子类说：
        _hook()  接到主窗口上              pages()  有哪些页            title(page)  叫什么
        _key(page)  左栏那一项的键          stable_key(page)  存盘用的名字，重开以后还认得出
        current()  主窗口现在看着哪一页和它叫什么       page_for(source)  按住的这个控件说的是哪一页
        _item(key)  左栏那一项，没有就是 None        _home(page)  在不在主窗口里
        _lift(page, title)  拿起来，原处留一句话，返回留下的那一块      _lower(out, stay)  放回原处，stay 是主窗口正看着它
        _watched(out)  主窗口是不是正看着它原来的位置       _size()  第一次拿出去多大
    """

    lock_changed = Signal(bool)

    def __init__(self, window, store: LayoutStore):
        super().__init__(window)
        self.window, self.store = window, store
        self.unlocked = self.quitting = False
        self.guard = None                                     # capture_guard.GuardTimer，装好以后再给
        self.areas, self.on_top = self._screen_areas, self._main_on_top
        self._outs: dict[str, _Out] = {}                      # 左栏的键 -> 在外面的页面
        self._frames: dict[str, FloatingWindow] = {}
        self._quiet = False                                   # 自己摆窗口时不当成用户挪动
        self._drag = _DragOut(self)
        self.strip, self.hint, self.lock_button = EditStrip(self), _Outline(window), LockButton(self)
        self.menu = QMenu(self._side())                       # 跟着左栏的深浅色
        self._save = self._timer(SAVE_MS, self.save)          # 停手一会儿才存
        self._screens = self._timer(SCREENS_MS, self.refit)
        self._hook()
        self._listen()

    def _timer(self, ms, call, once=True) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(once)
        timer.setInterval(ms)
        timer.timeout.connect(call)
        return timer

    def _listen(self) -> None:
        """放在最后做：前面哪一步出错，主窗口都还是原样。"""
        application, mode = QGuiApplication.instance(), getattr(self.window, "_kibo_mode", None)
        self.window.installEventFilter(self)
        if mode is not None:
            mode.changed.connect(self._mode_changed)
        for signal in (application.screenRemoved, application.primaryScreenChanged):
            signal.connect(self._screens_changed)
        application.screenAdded.connect(self._screen_added)
        for screen in QGuiApplication.screens():
            screen.availableGeometryChanged.connect(self._screens_changed)
        application.aboutToQuit.connect(self.shutdown)

    # ---- 查询 ----
    def _own(self, page) -> _Out | None:
        """它自己的那个小窗。"""
        return next((out for out in self._outs.values() if out.page is page), None)

    def is_out(self, page) -> bool:
        return self.frame_of(page) is not None

    def outside(self) -> list:
        return [out.page for out in self._outs.values()]

    def frame_of(self, page) -> FloatingWindow | None:
        out = self._own(page)
        return out.frame if out is not None else None

    def least(self, page) -> QSize:
        """装着它的小窗最小多大。标题栏上的「放回去」和叉、顶上的「停止」任何时候都不能被挤没。"""
        need = page.minimumSizeHint().expandedTo(page.minimumSize())
        return QSize(max(MIN_SIZE.width(), need.width()), max(MIN_SIZE.height(), need.height() + TITLE_BAR_HEIGHT + StopStrip.HEIGHT))

    def spare(self, _page) -> int:
        """least() 里已经给顶上那几条留了多高。"""
        return StopStrip.HEIGHT

    def ink(self) -> str:
        """「调好了」上的图标什么颜色。和它旁边的字要一样。"""
        return "on_accent"

    def advanced(self) -> bool:
        mode = getattr(self.window, "_kibo_mode", None)
        return mode is None or mode.advanced

    def blocked(self, page) -> str:
        """现在不能拿出去的原因，空的就是能。后台画面连着时换窗口会不会断开，还没在真机上试过。"""
        connected = getattr(getattr(page, "view", None), "is_connected", False) or getattr(page, "_starting", False)
        return t("win.stay_child") if connected and page is getattr(self.window, "child_session_tab", None) else ""

    # ---- 拿出去、放回去 ----
    def detach(self, page, at: QPoint | None = None, *, user: bool = False) -> FloatingWindow | None:
        """拿出去，返回那个小窗；已经在外面就亮出来。at 是鼠标松开的地方，user 表示是用户自己拿的。"""
        if self._own(page) is not None:
            self.reveal(page)
            return self.frame_of(page)
        if not self._home(page):
            return None
        if stay := self.blocked(page):
            if user:                                          # 打开软件时照记录摆，后台桌面可能正连着：先不摆，也不说
                show_toast(self.window, stay, tone="warning")
            return None
        if isinstance(page, LazyPage):
            page.page()                                       # 还没打开过的页面先建出来，不然小窗是空的
        self._settle()
        key, title, size, spot = self._key(page), self.title(page), self._size(), self.store.spot(self.stable_key(page))
        maximized = spot.maximized and at is None
        frame = self._frames.get(key)
        if frame is None:
            frame = self._frames[key] = self._make_frame(key, title)
        frame.rename(title)
        with self._hush(page):
            out = self._outs[key] = _Out(key, page, title, None, frame)
            out.slot = self._lift(page, title)
            frame.take(page)
            page.show()
            self._place(frame, spot, at, size)
            self.tick()
            frame.show()
        if maximized and (user or QApplication.applicationState() == Qt.ApplicationState.ApplicationActive):
            frame.setWindowState(frame.windowState() | Qt.WindowState.WindowMaximized)      # 「显示但不激活」只会按普通大小打开，所以显示完再最大化
        else:
            frame.wide_later = maximized
        if user:
            self._front(frame)
        self._mark(key, title, True)
        self.remember(frame)
        self._refresh()
        return frame

    def _make_frame(self, key: str, title: str) -> FloatingWindow:
        return FloatingWindow(self, title, self._icon(key))

    def _hush(self, page, quiet: bool = True):
        """搬的这一会儿，别让页面听见一藏一显。"""
        return _Quiet(page, quiet and page.isVisible())

    def dock(self, page, *, show: bool = False) -> bool:
        """放回原来的位置。show=True 时主窗口顺便切到这一页。里面有问题没回答、后台桌面正连着就不放，返回 False。"""
        out = self._own(page)
        if out is None:
            return False
        if stay := t("win.stay_ask") if out.frame.dialogs() else t("win.stay_back") if self.blocked(page) else "":
            self.reveal(page)
            show_toast(out.frame, stay, tone="warning")
            return False
        self._dock(out, show)
        return True

    def _dock(self, out: _Out, show: bool) -> None:
        window, page, frame = self.window, out.page, out.frame
        frame.fade_card.close_popover()
        frame.set_guard(False, False)
        frame.stop_strip.offer()
        self._store(frame, False)
        frame.wide_later = False
        self._settle()
        stay = show or self._watched(out)
        with self._hush(page, stay and window.isVisible()):
            frame.release()
            del self._outs[out.key]
            self._lower(out, stay)
        self._move_toasts(frame, window)
        frame.hide()
        self._mark(out.key, out.title, False)
        if not self.quitting:
            self._save.start()
        self._refresh()

    def dock_all(self) -> int:
        """小窗全部放回去，返回因为有问题没回答而没放回的个数。"""
        for page in self.outside():
            self.dock(page)
        return len(self._outs)

    def put_away(self, pages) -> int:
        """换成简易时把进阶才有的小窗先收起来，返回收了几个。记录里仍然算开着，换回进阶时 restore() 原样摆出来。"""
        count = 0
        for page in pages:
            frame = self.frame_of(page)
            if frame is not None and not frame.dialogs() and self.dock(page):
                self.store.spot(self.stable_key(page)).open = True
                count += 1
        return count

    def _waiting(self) -> list:
        """记录里开着、现在不在外面的。左栏里藏着的页不算。"""
        spots, hidden = self.store.spots, lambda page: (item := self._item(self._key(page))) is not None and item.isHidden()
        return [page for page in self.pages() if (spot := spots.get(self.stable_key(page))) is not None and spot.open and not self.is_out(page)
                and not hidden(page)]

    def restore(self) -> list:
        """按记录把上次开着的小窗摆出来，返回摆出来的页面。单独一页出错只跳过那一页。"""
        placed = []
        for page in self._waiting():
            try:
                if self.detach(page) is not None:
                    placed.append(page)
            except Exception as error:
                logger.error(f"小窗没摆出来：{self.stable_key(page)}", error)
        return placed

    def toggle_current(self) -> None:
        page = self.current()[0]
        if self.is_out(page):
            self.dock(page, show=True)
        elif page is not None:
            self.detach(page, user=True)

    def more_rows(self, _source) -> list:
        """页名右键，除了拿出去还有哪几项：(字, 做什么, 按不按得动)。"""
        return []

    def show_menu(self, page, at: QPoint, source=None) -> None:
        out = self.is_out(page)
        stay = "" if out else self.blocked(page)
        self.menu.clear()
        action = self.menu.addAction(t("win.dock") if out else stay or t("nav.page_out"))
        action.setEnabled(not stay)
        action.triggered.connect(lambda: self.dock(page) if out else self.detach(page, user=True))
        for words, act, on in self.more_rows(source):
            row = self.menu.addAction(words)
            row.setEnabled(on)
            row.triggered.connect(partial(QTimer.singleShot, 0, self, act))       # 可能正要删掉点的那一项，等这一下处理完
        self.menu.popup(at)

    def reveal(self, page) -> None:
        """亮出那个小窗。用户正在用 ok-kibo 才切过去；软件在后台时只闪任务栏，不挡游戏、不抢焦点。"""
        frame = self.frame_of(page)
        if frame is None:
            return
        if QApplication.applicationState() == Qt.ApplicationState.ApplicationActive:
            if frame.isMinimized():
                frame.setWindowState(frame.windowState() & ~Qt.WindowState.WindowMinimized)
            self._front(frame)
        else:
            QApplication.alert(frame)
        frame.outline.flash()

    @staticmethod
    def _front(frame) -> None:
        frame.raise_()
        if QApplication.applicationState() == Qt.ApplicationState.ApplicationActive:
            frame.activateWindow()

    def forget(self, page) -> None:
        """插件被卸载时它的页面可能正在外面：先拿回来再让人删，不留空的小窗。"""
        out = self._own(page)
        if out is not None:
            for dialog in out.frame.dialogs():
                dialog.reject()
            self._dock(out, False)
        frame = self._frames.pop(self._key(page), None)
        if frame is not None:
            frame.deleteLater()

    def exiting(self) -> bool:
        """正在退出软件。框架每条退出的路都先设 exit_event，再关窗口。"""
        ending = getattr(self.window, "exit_event", None)
        return self.quitting or ending is not None and ending.is_set()

    def shutdown(self) -> None:
        """退出或重建前：记下谁在外面，再悄悄收好，后面的流程就和没有小窗时一样。"""
        if self.quitting:
            return
        for out in self._outs.values():
            self._store(out.frame, True)
        self._save.stop()
        self.save()
        self.quitting = True
        self._drag.stop()
        for out in list(self._outs.values()):
            for dialog in out.frame.dialogs():
                dialog.reject()
            self._dock(out, False)

    def drop_frames(self) -> None:
        """换语言会重建主窗口。小窗不是它的子控件，要自己删。"""
        for frame in self._frames.values():
            frame.deleteLater()
        self._frames.clear()

    def eventFilter(self, watched, event) -> bool:
        if watched is self.window:
            if event.type() == QEvent.Type.Hide:
                if self.exiting():
                    self.shutdown()                           # 退出软件：外面的小窗跟着一起收
            elif event.type() == QEvent.Type.Resize:
                self.hint.hide()
                self.lock_button.sync()
        return False

    # ---- 用鼠标拖 ----
    explains = False                                          # 锁着时去拖，说不说一句为什么拖不动

    def explain(self) -> None:
        """锁着时去拖了。"""

    def sorts(self, _source) -> bool:
        """按住的是不是能在左栏里排先后的页名。能排的，整页在外面也拖得动。"""
        return False

    def over_side(self, _pos: QPoint, _source) -> bool:
        """拖着页名在左栏里上下挪：能排先后的，画出会落在哪，返回 True。"""
        return False

    def drop_side(self, _pos: QPoint, _source) -> bool:
        """在左栏里松手，排到那里。没排返回 False。"""
        return False

    def clear_side(self) -> None:
        """不拖了，左栏上画的收掉。"""

    def not_yet(self) -> str:
        """拖着页名、还没到外面时写什么。"""
        return t("edit.drop_more")

    def fills_screen(self) -> bool:
        window = self.window
        if window.isMaximized() or window.isFullScreen():
            return True
        area = window.screen().availableGeometry()
        shown = window.frameGeometry().intersected(area)
        return shown.width() * shown.height() >= FILLS * area.width() * area.height()

    def leaves(self, pos: QPoint, source: QWidget) -> bool:
        """松手的地方算不算「拖出来了」。"""
        if not self.window.frameGeometry().contains(pos):
            return True
        if not self.fills_screen():
            return False
        rect = QRect(source.mapToGlobal(QPoint(0, 0)), source.size())
        return not rect.adjusted(-LEAVE, -LEAVE, LEAVE, LEAVE).contains(pos)

    def _side(self) -> QWidget:
        return self.window.navigation

    def dock_zone(self) -> QRect:
        """拖到哪算放回去（全局坐标）。平时是整个主窗口；主窗口铺满屏幕时只有左栏。"""
        area = self._side() if self.fills_screen() else self.window
        return QRect(area.mapToGlobal(QPoint(0, 0)), area.size())

    def _main_on_top(self, frame, _pos: QPoint) -> bool:
        """鼠标下面、小窗后面的第一个窗口是不是主窗口。主窗口被游戏盖住的那一片不该放回去。"""
        if not native.live():
            return True
        from ctypes import byref, windll, wintypes
        point = wintypes.POINT()
        windll.user32.GetCursorPos(byref(point))
        skip = {int(self._drag.ghost.winId())} if self._drag.ghost is not None else set()
        return native.first_at(native.windows_below(int(frame.winId())), point.x, point.y, skip) == int(self.window.winId())

    def over_main(self, frame, pos: QPoint) -> bool:
        """鼠标正在主窗口上能放回去的那一片，中间没隔着别的窗口。"""
        window = self.window
        return (frame.page is not None and window.isVisible() and not window.isMinimized()
                and self.dock_zone().contains(pos) and self.on_top(frame, pos))

    def home_rect(self, _page) -> QRect | None:
        """放回来以后在主窗口的哪一块，用主窗口的坐标。看不见、说不准是 None。"""

    def hover_dock(self, frame, pos: QPoint) -> None:
        if not (self.unlocked and self.over_main(frame, pos)):
            self.clear_hint(frame)
            return
        zone, words = self.dock_zone(), t("edit.drop_back", name=frame.name)
        rect = QRect(self.window.mapFromGlobal(zone.topLeft()), zone.size())
        home = self.home_rect(frame.page)
        self.hint.show_text(rect, words, home if home is not None and rect.contains(home) else None)
        frame.outline.show_text(QRect(0, TITLE_BAR_HEIGHT, frame.width(), 76), words)

    def clear_hint(self, frame) -> None:
        self.hint.hide()
        if frame.outline.text:
            frame.outline.hide()

    def drop_dock(self, frame, pos: QPoint, crossed: bool = False) -> None:
        self.clear_hint(frame)
        over = self.over_main(frame, pos)
        if over and self.unlocked:
            self.dock(frame.page, show=True)
            return
        if crossed:
            self.pull_in(frame)                               # 换了一块屏幕，那块可能小一些，「放回去」不能露在外面
        if over:
            page = frame.page
            show_toast(frame, t("edit.locked_dock"), duration=UNDO_MS, actions=[(t("win.dock"), lambda: self.dock(page, show=True))])

    def set_unlocked(self, on: bool) -> None:
        if bool(on) == self.unlocked:
            return
        self.unlocked = bool(on)
        self._drag.stop()
        self.hint.hide()
        self.strip.setVisible(self.unlocked)
        shape = Qt.CursorShape.OpenHandCursor if self.unlocked else Qt.CursorShape.PointingHandCursor
        for key in self._side().keys():
            self._side().item(key).setCursor(shape)
        self._refresh()
        self.lock_changed.emit(self.unlocked)

    def _mode_changed(self, _name) -> None:
        self.set_unlocked(False)
        for frame in self._frames.values():
            frame.fade_card.close_popover()
            frame.style_buttons()

    # ---- 位置 ----
    def _screen_areas(self) -> list:
        primary = QGuiApplication.primaryScreen()
        return [screen.availableGeometry() for screen in sorted(QGuiApplication.screens(), key=lambda s: s is not primary)]

    def _place(self, frame, spot: Spot, at: QPoint | None, size: QSize) -> None:
        saved, areas = spot.geometry(), self.areas()
        least = frame.least()                                 # 矮的几块比最矮还矮。记的要和看到的一样大，不然一直当成是临时撑高的
        rect = saved or beside(self.window.frameGeometry(), (size + QSize(0, TITLE_BAR_HEIGHT)).expandedTo(least), areas, len(self._outs) - 1)
        # 旧摆法原本贴着右下边完整露着，新版最小尺寸变大也得露全。用户自己挪出屏幕的照旧。
        grown = rect.size().expandedTo(least)
        keep_inside = saved is not None and grown != rect.size() and visible(rect, areas)
        rect.setSize(grown)
        if at is not None:                                    # 鼠标正好按在小窗的标题上
            rect.moveTopLeft(at - QPoint(min(160, rect.width() // 2), TITLE_BAR_HEIGHT // 2))
        changed = at is None and saved is not None and spot.screens != self._signature(areas)
        self._quiet = True
        try:
            frame.setWindowState(Qt.WindowState.WindowNoState)      # 上次放回去时可能正最小化着
            frame.put(fit(rect, areas, whole=changed or keep_inside or at is not None, minimum=least))      # 拖出来的也要整个露着
            frame.set_opacity(spot.opacity)
            frame.set_pinned(spot.pinned)
        finally:
            self._quiet = False

    def _store(self, frame, is_open: bool) -> None:
        spot = self.store.spot(self.stable_key(frame.page))
        if frame.own is not None:
            spot.rect, spot.screens = list(frame.own.getRect()), self._signature(self.areas())
        spot.open, spot.maximized = is_open, frame.isMaximized() or frame.wide_later
        spot.pinned, spot.opacity = frame.pinned, frame.opacity()

    @staticmethod
    def _signature(areas) -> list:
        return sorted(list(area.getRect()) for area in areas)

    def remember(self, frame) -> None:
        if self._quiet or self.quitting or frame.page is None or not frame.isVisible():
            return
        self._store(frame, True)
        self._save.start()

    def moved(self, frame) -> None:
        self.remember(frame)
        if self.guard is not None:
            self.guard.check()                                # 挪到游戏上或挪开时马上变，不等下一秒

    def save(self) -> bool:
        self.store.screens = self._signature(self.areas())
        return self.store.save()

    def _screen_added(self, screen) -> None:
        screen.availableGeometryChanged.connect(self._screens_changed)
        self._screens_changed()

    def _screens_changed(self, *_args) -> None:
        self._screens.start()

    def refit(self) -> None:
        """显示器拔掉、分辨率或任务栏变了：露不全的小窗挪回来，本来就完整的不动。"""
        for out in self._outs.values():
            self.pull_in(out.frame)

    def pull_in(self, frame) -> None:
        """整个露全。收着、铺满着的先记下，点回来就在屏幕里。"""
        frame._took()
        rect = fit(frame.own, self.areas(), whole=True, minimum=frame.least())
        if frame.large():
            frame.own, frame.owes = rect, True
        else:
            frame.put(rect)

    # ---- 杂项 ----
    def tick(self) -> None:
        """有小窗在外面或者正在调整时每秒看一眼：小窗上要不要露出「停止」，现在这一页拿不拿得出去。"""
        for out in self._outs.values():
            out.frame.fit_minimum()
            self._tell(out.frame)
        if self.unlocked:
            self.strip.refresh()

    def _tell(self, frame) -> None:
        """小窗顶上那一条写什么。"""
        frame.show_state(doing(), self.window.run_bar.hotkey())

    def _settle(self) -> None:
        """搬之前要先收尾的事。"""

    def _icon(self, key: str) -> QIcon:
        source = getattr(self._item(key), "_icon_source", None)
        if isinstance(source, str):
            return kit_icon(source, "accent")
        return source if isinstance(source, QIcon) else self.window.windowIcon()

    def _mark(self, key: str, title: str, out: bool) -> None:
        if (item := self._item(key)) is not None:
            item.setText(title + MARK if out else title)
            item.setToolTip(f"「{title}」在外面的小窗里，点一下找到它" if out else title)

    @staticmethod
    def _move_toasts(source: QWidget, target: QWidget) -> None:
        """还没关的小提示跟着页面回到主窗口，里面的按钮照样能点。"""
        host = toast_host(source)
        for toast in [t for t in host.toasts if isValid(t) and t.isVisible()]:
            host.toasts.remove(toast)
            toast_host(target).add(toast, 0)

    def _refresh(self) -> None:
        self._keep_beat(not self.quitting and bool(self._outs or self.unlocked))
        if not self.quitting:
            self.strip.refresh()

    def _keep_beat(self, on: bool) -> None:
        """要不要隔一会儿叫一次 tick()。"""


class PageHost(Host):
    """旧界面用的：页面在框架的 stack 里，左栏是框架的那一条。"""

    def _hook(self) -> None:
        window = self.window
        self.beat = self._timer(BEAT_MS, self.tick, once=False)
        window.content_layer.layout().insertWidget(0, self.strip)
        window.run_bar.layout().insertWidget(1, self.lock_button)
        self.strip.installEventFilter(self._drag)
        for key in window.navigation.keys():
            window.navigation.item(key).installEventFilter(self._drag)
        self._originals = {name: getattr(window, name) for name in ("switch_to", "remove_page", "add_page", "dispose")}
        window.switch_to, window.remove_page = self._switch_to, self._remove_page
        window.add_page, window.dispose = self._add_page, self._dispose
        window.navigation.current_changed.connect(self._nav_clicked)      # 排在主窗口自己的切页之后
        window.stack.currentChanged.connect(lambda _index: self._refresh())

    def pages(self) -> list:
        return list(self.window._pages.values())

    def _key(self, page) -> str:
        return page.objectName()

    def _item(self, key: str):
        return self.window.navigation.item(key) if self.window.navigation.has_item(key) else None

    def title(self, page) -> str:
        out, item = self._outs.get(self._key(page)), self._item(self._key(page))
        return out.title if out is not None else item.text() if item is not None else "这一页"

    def current(self) -> tuple:
        """主窗口现在看着哪一页。看着「在外面的小窗里」时，返回它说的那一页。"""
        shown = self.window.stack.currentWidget()
        for out in self._outs.values():
            if out.slot is shown:
                return out.page, out.title
        return shown, self.title(shown) if shown is not None else ""

    def page_for(self, source) -> QWidget | None:
        if source is self.strip:
            return self.current()[0]
        return self.window._pages.get(getattr(source, "key", None))

    def stable_key(self, page) -> str:
        """重开以后还认得出的名字。objectName 带内存地址，每次都变，不能存。"""
        return stable_key(self.window, page, self.title(page))

    def _home(self, page) -> bool:
        return self.window._pages.get(self._key(page)) is page and self.window.stack.indexOf(page) >= 0

    def _size(self) -> QSize:
        return self.window.stack.size()

    def _settle(self) -> None:
        """切页动画没播完就搬，页面会带着半透明的样子出去。先让它立刻播完。"""
        settle = getattr(self.window.stack, "_settle", None)
        if callable(settle):
            settle()

    def _lift(self, page, title: str) -> Placeholder:
        stack, slot = self.window.stack, Placeholder(title)
        slot.back.connect(lambda: self.dock(page, show=True))
        slot.find.connect(lambda: self.reveal(page))
        stack.insertWidget(stack.indexOf(page), slot)
        if stack.currentWidget() is page:
            QStackedWidget.setCurrentWidget(stack, slot)      # 直接换，不播切页动画
        stack.removeWidget(page)
        return slot

    def _watched(self, out) -> bool:
        return self.window.stack.currentWidget() is out.slot

    def _lower(self, out, stay: bool) -> None:
        stack = self.window.stack
        stack.insertWidget(stack.indexOf(out.slot), out.page)
        if stay:
            QStackedWidget.setCurrentWidget(stack, out.page)
            self.window.navigation.set_current(out.key)
        stack.removeWidget(out.slot)
        out.slot.hide()
        out.slot.deleteLater()

    def _keep_beat(self, on: bool) -> None:
        if on != self.beat.isActive():
            (self.beat.start if on else self.beat.stop)()

    # ---- 主窗口原来的几个入口 ----
    def _switch_to(self, widget) -> None:
        if self.is_out(widget):
            self.reveal(widget)
        else:
            self._originals["switch_to"](widget)

    def _nav_clicked(self, key: str) -> None:
        """用户点了已经在外面的那一项：小窗亮出来，主窗口同时写着它在哪，方便他点「放回这里」。"""
        out = self._outs.get(key)
        if out is not None:
            self.window.stack.setCurrentWidget(out.slot)
            self.window.navigation.set_current(key)

    def _add_page(self, widget, *args, **kwargs):
        key = self._originals["add_page"](widget, *args, **kwargs)
        self.window.navigation.item(key).installEventFilter(self._drag)
        return key

    def _remove_page(self, widget) -> None:
        self.forget(widget)
        self._originals["remove_page"](widget)
        self._refresh()

    def _dispose(self) -> None:
        """换语言会重建主窗口。框架只清理主窗口里的控件，所以外面的页面要先全部拿回来。"""
        self.shutdown()
        self._originals["dispose"]()
        self.drop_frames()


def stable_key(window, page, title: str) -> str:
    """存盘用的名字。新旧界面用同一套，小窗换了界面还在老地方。没登记的页（导入的脚本、插件）用它的类名和页名：
    不按先后编号，重新导入一个，先后就全变了。"""
    for name in ATTRIBUTES:
        if getattr(window, name, None) is page:
            return KEYS.get(name, f"panel:{name}")
    name = type(page).__name__
    return KEYS.get(name, f"panel:{name}:{title}")


PARTS = ("navigation", "stack", "content_layer", "run_bar", "_pages", "switch_to", "add_page", "remove_page", "dispose")


def install(window, path=LAYOUT) -> PageHost | None:
    """给主窗口装上。离线试用窗口、测试用的假窗口缺这些部件，直接跳过。"""
    if not all(hasattr(window, name) for name in PARTS):
        return None
    if getattr(window, "_kibo_pages", None) is None:
        window._kibo_pages = PageHost(window, LayoutStore(path))
    return window._kibo_pages


def start(window) -> None:
    """旧界面接线用：装好、摆出上次开着的小窗、打开遮挡保护。出了错只是没有小窗，软件照常用。"""
    try:
        host = install(window) if isValid(window) else None
        if host is None:
            return
        if host.store.file.problem:
            now = "已经换成更早的一份" if host.store.spots else "已经换回默认样子"
            show_toast(window, f"上次小窗摆在哪读不出来，{now}，坏的那份留着没删。", tone="warning", duration=8000)
        host.restore()
        from ok import og
        if og.device_manager is not None and window.executor is not None:
            from src.ui.capture_guard import GuardTimer
            host.guard = GuardTimer(host, og.device_manager, window.executor)
    except Exception as error:
        logger.error("小窗功能没装上，这次先不用它", error)
