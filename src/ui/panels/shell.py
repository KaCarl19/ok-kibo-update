"""新外壳：状态条、提醒条、左栏、台面，装在框架的主窗口上。不改框架源码，中途出错就全部还原，这次用旧界面。

框架启动时照旧把页面建好，放在藏起来的 stack 里。翻到哪一页才把它搬进台面，以后一直挂在那里。
说什么只看 ui_state 给的 View：算成一份 Now，状态条、小窗、右下角图标都照它画；新做的每一块喂一份 Feed。
按钮按下去只走 do()，再由它去调 actions。要读盘的（以前的记录、画面占多少）放到后台，读好了再喂。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import chain, count
from pathlib import Path
import sys
from threading import Thread
import time

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRect, QSize, Qt, QTimer, QUrl, QVariantAnimation, Signal, Slot
from PySide6.QtGui import QAccessible, QAccessibleEvent, QColor, QCursor, QDesktopServices, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QCheckBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget)
from ok import Logger
from ok.core.events import communicate
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.feedback import set_toast_anchor, show_toast, toast_host
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.navigation import COMPACT_WIDTH, NavigationView, NavItem
from ok.ui.qt.kit.popover import Popover
from ok.ui.qt.kit.theme import theme
from ok.ui.qt.kit.window import ContentLayer
from ok.ui.qt.shell.lazy_page import LazyPage
from ok.ui.qt.tasks import tasks_page
from shiboken6 import isValid

from src.kibo import account, chest_book, child_apps, child_logon, consent, data_pack, game_version, launcher_version, mimics, mirror_git, place_text, run_recorder, servers, startup_apps, stats_cloud, tested, watch
from src.kibo.ai import providers
from src.kibo.game_launcher import playing
from src.kibo.kibo_marks import by_eye, is_confirmed, outcome
from src.kibo.map_service import MapService
from src.kibo.plain_words import classify
from src.kibo.records import BEIJING, DEFAULT_PATH, LOOSE, RecordBook
from src.ui import actions, desk, hunting, look, mods, native, phone_link, ui_state
from src.ui.floating import ATTRIBUTES, LAYOUT, MARK, FloatingWindow, StopStrip, _OneLine, doing, glyph
from src.ui.layout_store import Board, LayoutStore, fit
from src.ui.mode import ModeSwitch
from src.ui.ok_patches import bad_settings
from src.ui.panels import Body, Button, Feed, Text, name_all, named, p_ai, p_auto, p_desk, p_found, p_raise, p_stats, p_tested, registry, style
from src.ui.panels.bench import PageBench, Workbench, in_order
from src.ui.panels.drag import Carry, Line
from src.ui.panels.drawer import Drawer
from src.ui.panels.edit import Editor
from src.ui.panels.host import PanelHost
from src.ui.panels.p_box import Behind, Reading, changed_at
from src.ui.panels.p_daily import DailyPanel, cards_for, picked_this_round, working
from src.ui.panels.p_home import SMALL_H, SMALL_W, StartPanel
from src.ui.panels.p_hunt import HuntPanel, LOOK_S, grounds
from src.ui.panels.p_set import HotkeyPanel
from src.ui.panels.pages import Pages
from src.ui.panels.shell_chain import Chained
from src.ui.panels.shell_guide import Guide
from src.ui.panels.toasts import Toasts
from src.ui.panels.tray import Tray, mark
from src.ui.texts import t
from src.ui.ui_state import Alert, FULL_ORDER, UiState, nothing_words, only
from src.ui.ui_state import Button as Press

logger = Logger.get_logger(__name__)

NAV_WIDE, NAV_FROM = 148, 960          # 左栏多宽；主窗口窄于这么多就只剩图标
LINK_FROM = 760                        # 主窗口窄于这么多，省掉「已连上游戏」那几个字
SHOWN = 2                              # 提醒条同时最多露几条
NARROW_ALERT = 400                     # 小窗窄于这么多，提醒条上的按钮换到第二行
LOOKED_MS = 1500                       # 请框架找一眼游戏窗口，等这么久再看找到没有
WAIT_MS = 3000                         # 说了一句像要帮忙的话，等这么久看任务停没停，停了由状态机说
SAME_S = 60.                           # 同一句小提示隔这么久才再弹
AWAY_S = 600.                          # 离开这么久，回来时说一声这期间跑了什么
LOCK_S = 120.                          # 调整界面时这么久没动，自己锁上
LEAVE_S, LEAVE_HUNT_S = 8., 120.       # 退出时在跑的任务最多等它这么久；反复打奇波的要先离开战斗、把世界等级调回去
ASK_AGAIN_S = 7 * 86400                # 旧画面清不清问了没答，隔这么久再问一次
AGAIN_S = 30.                          # 「看错了」没写进长期记录，隔这么久再写
ASK_PC_S = 10.                         # 这台电脑什么样、上次读到的游戏设置，隔这么久在后台问一次
ROUTE, CHANNEL = "KiboRouteTask", "AIControlTask"
SHARE = "share"                        # 要不要匿名参加「大家的统计」那句话，在 notes、seen、_busy 里都叫这个
TO_TRAY = "Minimize Window to System Tray when Closing"       # 框架的基本设置，点叉时收到右下角
VARIANTS = {"primary": "primary", "stop": "primary", "plain": "secondary"}       # 按钮的语气 → 框架里的哪种按钮
KINDS = {  # 提醒条的种类 → (图案, 颜色, 底色)
    "stay": ("info", "accent", "soft"),
    "out": ("alert", "bad", "bad_soft"), "help": ("alert", "bad", "bad_soft"), "ask": ("pause", "warn", "warn_soft"), "pad": ("alert", "warn", "warn_soft"), "apart": ("alert", "warn", "warn_soft"), "tier": ("alert", "warn", "warn_soft"), "off": ("alert", "warn", "warn_soft"), "still": ("info", "text3", "soft"), "found": ("star", "found", "found_soft"), "owner": ("link", "warn", "warn_soft"),
    "reopen": ("spin", "accent", "soft"), "rejoin": ("spin", "accent", "soft"), "maybe": ("maybe", "text3", "soft"), "say": ("info", "text3", "soft")}


@dataclass(frozen=True)
class Now:
    """这一刻该露什么。只算一次，状态条、每个小窗、右下角图标都照它画。"""
    dot: str = "ring"
    say: str = ""
    ink: str = "text"                  # 那句话的颜色
    linked: str = ""
    stop: bool = False                 # 有事在做，停得掉
    stopping: bool = False
    help: bool = False
    pause: str = ""                    # pause 能暂停，resume 能接着跑
    key: str = ""                      # 能用的停止键
    pause_key: str = ""                # 能用的暂停键
    agent: bool = False                # 给编程助手用的接口开着
    paid: bool = False                 # 已允许操作付费内容
    halt: str = ""                     # 「停止」这时候写什么，空的就写「停止」


def tell_reader(widget: QWidget) -> None:
    """读屏软件：这里的话换了。"""
    QAccessible.updateAccessibility(QAccessibleEvent(widget, QAccessible.Event.NameChanged))


def make_button(press: Press, act, size: str = "normal") -> Button:
    """View 里的一个按钮。颜色跟着它的语气走，按下去把它原样交出去。"""
    button = Button(press.text, variant=VARIANTS[press.tone], size=size)
    if press.tone == "stop":
        button.setObjectName("stopNow")
    button.setEnabled(press.on)
    button.clicked.connect(lambda: act(press))
    return button


class Mark(QLabel):
    """状态图案。"""

    def __init__(self, side: int = 18):
        super().__init__()
        self.setFixedSize(side, side)
        self._shown = None

    def show_mark(self, name: str, color: str, turn: int = 0) -> None:
        shown = name, look.color(color), turn if name == "spin" else 0, self.devicePixelRatioF()
        if shown != self._shown:
            self._shown = shown
            pixmap = mark(name, shown[1], round(self.width() * shown[3]), shown[2])
            pixmap.setDevicePixelRatio(shown[3])
            self.setPixmap(pixmap)


# ---- 状态条 ----
class _Flat(QPushButton):
    """状态条左边两样：看着是字，其实能点，也能用键盘点到。"""

    def __init__(self, *widgets):
        super().__init__()
        self.setObjectName("flat")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(look.BUTTON)
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(8, 0, 8, 0)
        self.row.setSpacing(8)
        for widget in widgets:
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.row.addWidget(widget)

    def sizeHint(self) -> QSize:
        return QSize(self.row.sizeHint().width(), self.height())

    minimumSizeHint = sizeHint


class StatusStrip(QFrame):
    """状态条，任何时候都在。窗口变窄时按顺序让位：「调整界面」只剩图标，再省掉连接那几个字。「停止」和「简易｜进阶」一直在。"""

    def __init__(self, shell):
        super().__init__()
        self.shell, self.now, self.settled = shell, None, actions.Settled()
        self.setObjectName("statusStrip")
        self.setFixedHeight(look.STATUS_H)
        self.page = _OneLine()
        self.page.setTextFormat(Qt.TextFormat.PlainText)
        self.page.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.page.hide()
        self.dot, self.link_text = Mark(), Label("", "secondary")
        self.link = _Flat(self.dot, self.link_text)
        self.link.clicked.connect(shell.open_connection)
        self.text = _OneLine()
        self.say = _Flat(self.text)
        self.say.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.say.setMinimumWidth(60)
        self.say.clicked.connect(shell.open_card)
        self.paid = Button(t("strip_adv.paid_on"), size="small", variant="danger")
        self.paid.setToolTip(t("strip_adv.paid_tip"))
        self.paid.clicked.connect(shell.forbid_paid)
        self.agent = Button(t("strip_adv.agent_on"), "link", size="small", name=t("strip_adv.agent_on"))
        self.agent.setToolTip(t("strip_adv.agent_tip"))
        self.agent.clicked.connect(shell.close_channel)
        self.pause = Button(t("strip_adv.pause"), "pause")
        self.pause.clicked.connect(shell.toggle_pause)
        self.help = Button(t("strip.go_help"), variant="primary")
        self.help.clicked.connect(shell.open_card)
        self.stop = Button(t("tray.stop"), "stop", "primary")
        self.stop.setObjectName("stopNow")
        self.stop.clicked.connect(lambda: shell.stop() if self.settled else None)       # 「去处理」刚变成「停止」的那一下不算
        self.how = Button(icon="help", name=t("tip.again"))          # 按下去做什么，shell_guide 接
        self.how.setToolTip(t("tip.again"))
        self.how.hide()
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(6, 0, 12, 0)
        self.row.setSpacing(8)
        self.row.addWidget(self.page, 1)
        self.row.addWidget(self.link)
        self.row.addWidget(self.say, 1)
        for button in (self.paid, self.agent, self.pause, self.help, self.stop):
            button.hide()
            self.row.addWidget(button)
        theme.changed.connect(self._style)
        self._style()

    def finish(self, *widgets) -> None:
        """「调整界面」和「简易｜进阶」要等小窗和模式都有了才造。"""
        for widget in widgets:
            self.row.addWidget(widget)
        self.fit()

    def _style(self) -> None:
        paper = theme.background("sidebar")
        style(self, f"""
            QFrame#statusStrip {{background:rgba({paper.red()},{paper.green()},{paper.blue()},{paper.alpha()});
                                 border-bottom:1px solid {look.color('border')};}}
            QPushButton#flat {{background:transparent; border:1px solid transparent; border-radius:8px;}}
            QPushButton#flat:hover {{background:{look.color('control_hover')};}}""")
        if self.now is not None:
            self._ink()

    def _ink(self) -> None:
        self.text.setStyleSheet(f"color:{look.color(self.now.ink)};")

    def show_state(self, now: Now, turn: int) -> None:
        self.dot.show_mark(now.dot, look.DOTS[now.dot], turn)
        if now == self.now:
            return
        before, self.now = self.now, now
        self.text.say(now.say)
        if before is None or now.say != before.say:
            self.say.setAccessibleName(now.say)
            tell_reader(self.say)
        self.say.setToolTip(now.say)
        if before is None or now.ink != before.ink:
            self._ink()
        self.link_text.setText(now.linked)
        self.link.setAccessibleName(f"{now.linked}，{t('start.pick_window')}")
        self.link.setToolTip(self.shell.link_tip())
        self.stop.setVisible(now.stop or now.stopping)
        self.stop.setEnabled(not now.stopping)
        self.stop.setText(t("start.stopping") if now.stopping else now.halt or t("tray.stop"))
        self.settled.show(self.stop.text() if now.stop else None)
        self.help.setVisible(now.help)
        self.pause.setVisible(bool(now.pause))
        self.pause.setText(t(f"strip_adv.{now.pause or 'pause'}"))
        self.pause.set_icon("play" if now.pause == "resume" else "pause")
        self.agent.setVisible(now.agent)
        self.paid.setVisible(now.paid)
        self.fit()

    def show_page(self, name: str) -> None:
        """左栏收成图标时，把页名放在状态前。长名字留在悬停提示里，给停止键留地方。"""
        if name != self.page.full:
            self.page.setMaximumWidth(min(120, max(COMPACT_WIDTH - 12, self.page.fontMetrics().horizontalAdvance(name) + 12)))
            self.page.say(name)
        self.page.setVisible(bool(name))

    def fit(self) -> None:
        wide = self.width()
        self.row.setSpacing(4 if wide < LINK_FROM else 8)
        self.link_text.setVisible(wide >= LINK_FROM)
        if self.now is not None:                                # 窄的时候，中间那句话会被键名挤没：暂停键先让，停止键太长的（Ctrl+Alt+K）也让。首页上都还写着
            stop = "" if self.now.stopping else self.now.key
            self.stop.set_hint(stop if wide >= LINK_FROM or len(stop) <= 3 else "")
            self.pause.set_hint(self.now.pause_key if wide >= LINK_FROM else "")
        self.agent.setText(t("strip_adv.agent_on") if wide >= 900 else "")

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.fit()


# ---- 提醒条 ----
class AlertRow(QFrame):
    """一条提醒。控件造好就一直留着，换一条只换字和颜色：现造几个按钮要几十毫秒，正在跑图时界面会顿一下。"""

    def __init__(self, act, expand):
        super().__init__()
        self.alert, self.act, self.made, self.buttons = None, act, [], []
        self.shared = False
        self.setFixedHeight(look.ALERT_H)
        self.mark, self.title, self.line = Mark(22), _OneLine(), _OneLine()
        self.title.setObjectName("alertTitle")
        self.line.setObjectName("alertLine")
        words = QVBoxLayout()
        words.setSpacing(1)
        words.addStretch(1)
        words.addWidget(self.title)
        words.addWidget(self.line)
        words.addStretch(1)
        self.tail = QWidget()                               # 右边那几个按钮。窄的小窗里整排换到第二行
        self.row = QHBoxLayout(self.tail)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(6)
        self.grid, self.low = QGridLayout(self), False
        self.grid.setContentsMargins(12, 0, 12, 0)
        self.grid.setHorizontalSpacing(12)
        self.grid.setVerticalSpacing(0)
        self.grid.setColumnStretch(1, 1)
        self.grid.addWidget(self.mark, 0, 0)
        self.grid.addLayout(words, 0, 1)
        self.grid.addWidget(self.tail, 0, 2)
        self.more = Button(variant="subtle", size="small")
        self.more.clicked.connect(expand)
        self.row.addWidget(self.more)
        for _ in range(2):
            self._make_button()
        self.hide()

    def _make_button(self) -> None:
        i, button = len(self.made), Button(size="small")
        button.clicked.connect(lambda: self.act(self.alert.buttons[i]))
        button.hide()
        self.row.insertWidget(self.row.count() - 1, button)
        self.made.append(button)

    def show_alert(self, alert: Alert, more: str, covered: str = "") -> None:
        # 上一行已经写了为什么停、也能点「去处理」。这里就把两行都留给说明。
        shared = (alert.kind == "help" and covered == alert.title and bool(alert.line)
                  and len(alert.buttons) == 1 and alert.buttons[0].do == "go_help")
        if (alert, more, shared) == (self.alert, self.more.text(), self.shared):
            return
        self.alert, self.shared = alert, shared
        title, line = alert.title, alert.line
        if shared:
            first, end, line = line.partition("。")
            title = first + end
        self.title.say(title)
        self.line.say(line)
        self.line.setVisible(bool(line))
        self.setAccessibleName(f"{alert.title}。{alert.line}")
        while len(self.made) < len(alert.buttons):
            self._make_button()
        self.buttons = self.made[:len(alert.buttons)]
        for button, press in zip(self.buttons, alert.buttons):
            button.setText(press.text)
            if button.variant != (variant := VARIANTS[press.tone]):
                button.set_variant(variant)
        for i, button in enumerate(self.made):
            button.setVisible(not shared and i < len(alert.buttons))
        self.tail.setVisible(not shared or bool(more))
        self.more.setText(more)
        self.more.setVisible(bool(more))
        self.spin(0)
        self.update()

    def fold(self, narrow: bool) -> int:
        """窄了按钮换到第二行，字才露得出来。返回这一条多高。"""
        low = narrow and not self.tail.isHidden() and bool(self.buttons or self.more.text())
        if low != self.low:
            self.low = low
            self.grid.removeWidget(self.tail)
            self.grid.addWidget(self.tail, int(low), 1 if low else 2, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop if low else Qt.AlignmentFlag(0))
            self.grid.setRowMinimumHeight(1, look.BUTTON_SMALL + 8 if low else 0)
        self.setFixedHeight(look.ALERT_H + (look.BUTTON_SMALL + 8 if low else 0))
        return self.height()

    def spin(self, turn: int) -> None:
        shape, color, _paper = KINDS[self.alert.kind]
        self.mark.show_mark(shape, color, turn)

    def paintEvent(self, _event) -> None:
        """底色和左边那一竖自己画。用样式表的话，换一种颜色里面的字和按钮都要跟着重新算。"""
        _shape, color, paper = KINDS[self.alert.kind]
        painter, ink = QPainter(self), QColor(look.color(color))
        painter.fillRect(self.rect(), QColor(look.color(paper)))
        painter.fillRect(0, 0, 6, self.height(), ink)
        painter.setPen(QPen(ink, 1, Qt.PenStyle.DashLine if self.alert.kind == "maybe" else Qt.PenStyle.SolidLine))
        painter.drawLine(0, self.height() - 1, self.width(), self.height() - 1)


class AlertStack(QWidget):
    """提醒条：挤开下面的内容，不盖住任何按钮。最多露两条，再多写「还有几条」，点了全展开。
    主窗口和每个看得见的小窗各有一份，内容一样；一处点了，别处一起收。"""

    pressed = Signal(object)
    resized = Signal()

    def __init__(self):
        super().__init__()
        self.alerts, self.made, self.rows, self.wide_open, self.most = (), [], [], False, SHOWN       # most：最多露几条
        self.covered = ""
        self.slim = False                                   # 上次是按窄的排的：按钮在第二行
        self.inner = QWidget(self)
        self.box = QVBoxLayout(self.inner)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(0)
        self.setFixedHeight(0)
        self._slide = QVariantAnimation(self)
        self._slide.setDuration(look.ALERT_MS)
        self._slide.valueChanged.connect(self._put)
        for _ in range(SHOWN):
            self._make_row()
        theme.changed.connect(self._style)
        self._style()

    def _style(self) -> None:
        style(self, f"""
            QLabel#alertTitle {{color:{look.color('text')}; font-size:15px; font-weight:700;}}
            QLabel#alertLine {{color:{look.color('text2')}; font-size:13px; font-weight:400;}}""")
        self.spin(0)

    def _make_row(self) -> None:
        row = AlertRow(self.pressed.emit, self._expand)
        self.made.append(row)
        self.box.addWidget(row)

    def show_alerts(self, alerts: tuple, most: int = SHOWN, *, covered: str = "") -> None:
        if (alerts, most, covered) == (self.alerts, self.most, self.covered):
            return
        self.most, self.covered = most, covered
        fresh = [alert for alert in alerts if alert not in self.alerts]
        self.alerts, self.wide_open = alerts, self.wide_open and len(alerts) > self.most
        self._fill(slide=bool(fresh))
        for row in self.rows:
            if row.alert in fresh:
                tell_reader(row)

    def _expand(self) -> None:
        self.wide_open = True
        self._fill()

    def _fill(self, slide: bool = False) -> None:
        """高度一步到位，下面的内容只重排一次；动的只是提醒条自己滑下来。"""
        shown = self.alerts if self.wide_open else self.alerts[:self.most]
        rest = len(self.alerts) - len(shown)
        while len(self.made) < len(shown):
            self._make_row()
        self.rows = self.made[:len(shown)]
        for i, (row, alert) in enumerate(zip(self.rows, shown), 1):
            row.show_alert(alert, t("alert.more", n=rest) if rest and i == len(shown) else "", self.covered)
        for i, row in enumerate(self.made):
            row.setVisible(i < len(shown))
        self.slim = self.width() < NARROW_ALERT
        before, height = self.height(), sum(row.fold(self.slim) for row in self.rows)
        self._slide.stop()
        if height != before:
            self.setFixedHeight(height)
            self.resized.emit()
        if slide and height > before and self.isVisible() and native.animated():
            self._slide.setStartValue(before - height)
            self._slide.setEndValue(0)
            self._slide.start()
        else:
            self._put(0)

    def _put(self, top) -> None:
        self.inner.setGeometry(0, int(top), self.width(), self.height())

    def spin(self, turn: int) -> None:
        for row in self.rows:
            row.spin(turn)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.rows and self.slim != (self.width() < NARROW_ALERT):
            QTimer.singleShot(0, self, self._fill)          # 按钮换不换行。正在排位置，等排完再改高矮
        if self._slide.state() != QVariantAnimation.State.Running:
            self._put(0)


# ---- 左栏 ----
class Nav(NavigationView):
    """左栏。宽窄跟着主窗口走，不用自己点收起。一组里一页都不露时，那一组不占地方。最后一行「新建一页」不是一页，不在 keys() 里，只在进阶露出来。"""

    def __init__(self):
        super().__init__()
        self.collapse_button.hide()
        self.setObjectName("kitSidebar")
        for group in registry.GROUPS[:-1]:
            self.add_section(group)
        self.groups, self.arranged, self.line = {}, None, Line(self)       # 每一页登记在哪一组；现在照什么先后摆着；拖着排先后时的蓝线
        self.new = NavItem("__new__", t("nav_adv.add"), "plus", self)
        self.new.setCheckable(False)
        self.new.setAutoDefault(True)
        self.new.setAccessibleName(t("nav_adv.add"))
        self.new.hide()
        self._sections_layout.insertWidget(self._sections_layout.count() - 1, self.new)
        self._scroll.verticalScrollBar().rangeChanged.connect(self._see_current)
        self.wide = NAV_WIDE
        self.setFixedWidth(self.wide)
        theme.uninstall(self)
        theme.changed.connect(self.paint_style)
        self.paint_style()

    def paint_style(self) -> None:
        """框架的样式里没有「键盘走到哪了」那一圈框，换成项目自己的。"""
        style(self)

    def set_current(self, key: str) -> None:
        super().set_current(key)
        # 从别处跳过来的页可能刚从「帮助」里展开。等排好再看，连着翻页只认最后一页。
        QTimer.singleShot(0, self, self._see_current)

    def _see_current(self) -> None:
        """翻页、窗口变矮时露出选中的页名。帮助和设置固定，不跟着滚。"""
        item = self._group.checkedButton()
        if item is not None and item.isVisible() and self._scroll.isAncestorOf(item):
            self._scroll.ensureWidgetVisible(item, 0, 4)

    def add_page(self, page, name: str) -> None:
        icon = glyph(page.icon) if isinstance(page.icon, str) and page.icon in look.ICONS else page.icon
        self.add_item(page.id, name, icon, page.group, bottom=page.group == "bottom")
        self.groups[page.id] = page.group
        self.arranged = None                                    # 刚加的在它那一组最后，下次 arrange() 要真的排一遍
        self.item(page.id).setAccessibleName(name)
        self.item(page.id).text_label.setTextFormat(Qt.TextFormat.PlainText)          # 名字可能是用户起的，里面的尖括号照样写出来

    def rename(self, key: str, name: str, out: bool) -> None:
        item = self.item(key)
        if item.text() != (shown := name + MARK if out else name):
            item.setText(shown)
        item.setAccessibleName(name)

    def arrange(self, keys: list, flat: bool) -> None:
        """照这个先后摆，底下固定的几页不在里面。用户排过的（flat）全放进第一组，一个挨一个；没排过的照登记表分组。"""
        if (keys, flat) == self.arranged:
            return
        self.arranged = list(keys), flat
        for key in keys:
            self._sections[registry.GROUPS[0] if flat else self.groups[key]][1].addWidget(self.item(key))
        self._items = {key: self._items[key] for key in [*keys, *(key for key in self._items if key not in keys)]}

    def in_order(self) -> None:
        """按 Tab 走的先后照眼前看到的。"""
        items = [item for item in map(self.item, self.keys()) if item.parentWidget() is not self]
        items += [self.new, *(item for item in map(self.item, self.keys()) if item.parentWidget() is self)]
        for one, after in zip(items, items[1:]):
            QWidget.setTabOrder(one, after)

    def show_seat(self, keys, at: int = 0) -> None:
        """拖着排先后：蓝线画在 keys 里第 at 个的上面，超过就画在最后一个的下面。keys 是 None 就收掉。"""
        if not keys:
            self.line.hide()
            return
        item = self.item(keys[min(at, len(keys) - 1)])
        y = item.mapTo(self, QPoint(0, 0)).y() - 3 if at < len(keys) else item.mapTo(self, QPoint(0, item.height())).y() - 1
        self.line.setGeometry(10, y, self.width() - 20, 4)
        self.line.show()
        self.line.raise_()

    def _show_text(self, visible: bool) -> None:
        super()._show_text(visible)
        self.new.set_compact(not visible)

    def set_compact(self, compact: bool, animate: bool = False) -> None:
        if compact != self._compact:
            self._compact = compact
            self._show_text(not compact)
            self.setFixedWidth(COMPACT_WIDTH if compact else self.wide)

    def show_only(self, keys) -> None:
        """只露这几页。左栏至少要放得下最长的那个名字，再加一根滚动条。"""
        for key in self.keys():
            self.item(key).setVisible(key in keys)
        for box, layout, _header in self._sections.values():
            box.setVisible(any(not layout.itemAt(i).widget().isHidden() for i in range(1, layout.count())))
        need = max((self.item(key).text_label.sizeHint().width() for key in keys), default=0)
        self.wide = max(NAV_WIDE, need + 72 + self._scroll.verticalScrollBar().sizeHint().width())
        if not self._compact:
            self.setFixedWidth(self.wide)


# ---- 现在该做什么 ----
class NowCard(Popover):
    """点状态条上那句话，或者「去处理」，出来的小卡：怎么了、三步怎么做、做完点哪个。
    平时这些都在首页「开始跑图」那一块里。只有首页退回旧样子（见 registry.HOME）时才用它：旧首页上没有这些。"""

    def __init__(self, shell):
        super().__init__(shell.window)
        self.shell, self.view = shell, None
        self.setFixedWidth(460)
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(20, 16, 20, 18)
        self.box.setSpacing(look.START_ROW_GAP)
        theme.uninstall(self)
        theme.changed.connect(self._style)
        self._style()

    def _style(self) -> None:
        style(self, f"QFrame#step {{background:{look.color('soft')}; border:1px solid {look.color('line')}; border-radius:12px;}}")
        if (view := self.view) is not None:
            self.view = None                   # 颜色换了，要重新造
            self.fill(view)

    def _line(self, text: str, font: str, color: str = "text") -> Label:
        size, weight = look.FONTS[font]
        label = Label(text, word_wrap=True)
        label.setStyleSheet(f"color:{look.color(color)}; font-size:{size}px; font-weight:{weight};")
        return label

    def fill(self, view) -> None:
        """在跑时每几秒换一次字。样子没变就只换字，不然正按着的按钮会被换掉，这一下就白点了。"""
        texts = [view.title or view.say, *filter(None, (view.line, *(f"{'√' if ok else '○'} {words}" for ok, words in view.ticks)))]
        shape = view.id, view.tone, len(texts), view.steps, view.switch, view.main, view.second, view.extra, view.small
        if self.view is not None and shape == self._shape:
            for label, text in zip(self.texts, texts):
                label.setText(text)
            return
        self.view, self._shape = view, shape
        while self.box.count():
            item = self.box.takeAt(0)
            if (widget := item.widget()) is not None:
                widget.hide()
                widget.deleteLater()
        self.texts = [self._line(text, "body" if i else "title_narrow", "text2" if i else view.tone) for i, text in enumerate(texts)]
        for label in self.texts:
            self.box.addWidget(label)
        if view.steps:
            self.box.addWidget(self._steps(view.steps))
        if view.switch:
            check = QCheckBox(view.switch)
            check.toggled.connect(self.shell.close_month_card)
            self.box.addWidget(check)
        let_go = view.extra if view.extra is not None and view.extra.do == "stop_all" else None               # 用自己的桌面收尾：大按钮点不动，「马上放手」在这里
        buttons = [press for press in (view.main, view.second, let_go) if press is not None and press.do]
        if buttons:
            line = QWidget()
            row = QHBoxLayout(line)
            row.setContentsMargins(0, 4, 0, 0)
            row.setSpacing(8)
            for press in buttons:
                row.addWidget(make_button(press, self._press))
            row.addStretch(1)
            self.box.addWidget(line)
        if view.small:
            self.box.addWidget(self._line(view.small, "small", "text3"))
        if self.isVisible():
            self.reposition()

    def _steps(self, steps) -> QFrame:
        card = QFrame()
        card.setObjectName("step")
        box = QVBoxLayout(card)
        box.setContentsMargins(14, 10, 12, 10)
        box.setSpacing(look.ROW_GAP)
        for number, step in enumerate(steps, 1):
            row = QHBoxLayout()
            row.setSpacing(10)
            row.addWidget(self._line(str(number), "step", "accent_text"))
            row.addWidget(self._line(step.text, "step"), 1)
            if step.go is not None:
                row.addWidget(make_button(step.go, self._press, "small"))
            box.addLayout(row)
        return card

    def _press(self, press: Press) -> None:
        self.close_popover()
        self.shell.do(press)


class _Reader(ui_state.Reader):
    """首页退回旧样子时用：旧首页没有「第一次用」那三步可点，先当作都走过了，不说「还差几步」。"""

    def __call__(self):
        raw = super().__call__()
        return replace(raw, setup={"where": "back" if raw.back else "desk", "game": True, "risk": True})


class Shell(Guide, Chained, QObject):
    """一个主窗口一个，挂在 window._kibo_shell。"""

    _back = Signal(object, object)             # 后台做完了：(做完叫谁, 结果)

    def __init__(self, window, mode):
        super().__init__(window)
        self.window, self.mode, self.prefs = window, mode, mode.prefs
        self.now, self.alerts, self.notes, self.turn = Now(), (), {}, 0
        self.widgets = {}                      # 台面上叫什么（bench.slot）→ 内容：搬来的旧页面，或者新做的一块
        self.host = self.edit = self.carry = self.drawer = self.pages = self.store = self.state = self._nav_keys = None
        self._undo = []                        # 怎么一样一样还原，后装的先拆
        self._said, self._away, self._ask = {}, None, None
        self._busy = set()                     # 后台正在做哪几件事
        self._marks = None, (), frozenset()    # 今天的标记：(哪一版, 今天的发现, 和别的是同一只的)
        self._unsure = None, ()                 # 今天没看清的那几只：(哪一版, 几只)
        self._old, self._old_at, self._joined = None, None, (None, None, None)     # 以前的发现、读的是哪一份文件、和今天的合起来
        self._wrong, self._wrong_at = (None, None), 0.          # 看错了的写到标记的第几版了，写的是哪几只；没写成的，到这时候再试
        self._find = self._run = ""            # 正在看哪一只、哪一趟
        self._shot = "", None                  # 读好的截图：(哪一张, QImage)
        self._places = None, ""                # 今天看过多少：(数到哪了, 那句话)
        self._eggs = None, (), {}, ()          # 哪里有蛋：(数到哪了, ((哪张图, 几处), ...), {图: 这一轮捡到几个}, 软件去不了的 ((图, 为什么), ...))
        self._chests, self._ground = (None, ()), (float("-inf"), ())         # 今天的宝箱：(数到哪了, ((哪张图, Tally), ...))；地形：(几时看的, 哪几张图用不了)
        self._retired = {}                     # 换成新样子的旧页面 → 现在去哪一页
        self._disk, self._disk_at, self._asking, self._cleaning = None, None, (), False
        self._leaving = None                   # 点了退出，最晚等到什么时候
        self._watched = False                  # 请启动器换新版以前，「帮我盯着」开着没有
        self._from_notice = None               # 最近弹的那条电脑通知，点了要做什么
        self._said_still = False               # 说过「软件还在右下角」没有
        self._low = None                       # 正问着「世界等级还没调回去」的，怎么替他收掉
        self._moved = 0., None                 # 调整界面时最近一次动的时刻，和那时鼠标在哪、摆成什么样
        self._unreadable = False               # 上次的摆法画不出来，已经换回默认
        self._raised = False                   # 主窗口临时盖在按着图钉的小窗上面
        self._edited = None                    # 带「撤销」的那条小提示，同时只留一条
        self.game_data, self.finding_data, self._looking = None, False, Behind()        # 游戏数据现在怎样（data_pack.State），后台看，没看好是 None；是不是正在「再找一次」
        self._version_at, self._unpacking = 0, False
        self._startup = Behind()               # 看、恢复 Windows 的开机自启（startup_apps）
        self._asked = None                     # 替养成页问 AI 的那一件：(问的是哪一样, p_ai.Talk, 讲的是哪一份)
        self._priced = False                   # 已经让它估过一次问一回大约多少钱
        self._led = None                       # 为了点头带他去过 AI 页的那一回，带过就不再带
        self._told_locked = float("-inf")      # 上次说「锁着呢，拖不动」是什么时候
        self._lit = None                       # 刚闪的是哪一块
        self._cards = None                     # 正摊着用卡清单的那一份「开始跑图」
        self._asker = None                     # 正摊着「开始前先问」的那一份「开始跑图」
        self._pc, self._pc_at = None, float("-inf")          # 后台问来的 p_tested.Looked，和几时问的
        self._ended = ""                       # 上一拍看到的，那一趟怎么停的
        self.guide = None                      # 「后台桌面」页顶上那一块（p_desk）。没有那一页的机器上没有
        self._parted = float("-inf")           # 上次看游戏开在哪边是什么时候
        self._looked = float("-inf")           # 上次看自己的桌面上开没开着游戏是什么时候
        self._located = False                  # 后台里的游戏开着以后，替他开过一次认位置
        self._located_here = False             # 用自己的桌面、还没跑过的，也替他开过一次

    # ---- 装上去、卸下来 ----
    STEPS = ("_make", "_place", "_take_over", "_listen", "_begin")

    def build(self) -> None:
        for step in self.STEPS:
            getattr(self, step)()

    def unbuild(self) -> None:
        """全部还原。哪一样拆不下来也接着拆，窗口不能停在半新不旧的样子。"""
        while self._undo:
            undo = self._undo.pop()
            try:
                undo()
            except Exception as error:
                logger.error("新外壳有一处没还原", error)

    def _make(self) -> None:
        """把自己的东西都造好，还不碰主窗口。"""
        self._undo.append(self._drop_widgets)
        window, found = self.window, {}
        for key, panel in registry.PANELS.items():
            if panel.old and (widget := self._old_page(panel.old)) is not None:
                found[key] = widget
        self.widgets = found
        self._retired = {widget: page for old, page in registry.RETIRED.items() if (widget := self._old_page(old)) is not None}
        panels = {key: panel for key, panel in registry.PANELS.items() if panel.make or key in found}
        pages = {key: page for key, page in registry.PAGES.items() if any(one in panels for _w, keys in page.wide for one in keys)}
        store = self.store = LayoutStore(LAYOUT)
        store.app = str(getattr(window, "version", "") or "")
        self.bench = Workbench(panels, pages, self.content, shown=self.allowed, board=lambda: store.boards[self.mode.current],
                               visiting=lambda page: not (self.mode.advanced or "simple" in self.bench.pages[page].modes))
        self.nav, self.top, self.frame = Nav(), QWidget(), QWidget()
        for page in pages.values():
            self.nav.add_page(page, named(page.name))
        claimed = [*found.values(), *self._retired]
        for key, widget in window._pages.items():
            if widget not in claimed:
                self._adopt(key, widget)
        self.strip, self.stack = StatusStrip(self), AlertStack()
        self.host = PanelHost(self, store)
        self.edit, self.carry, self.drawer = Editor(self), Carry(self), Drawer(self)
        self.drawer.hand = self.carry.handle
        self.bench.changed.connect(self.drawer.sync)
        self.pages = Pages(self)
        self.pages.sync()
        self.host.strip.add_button.clicked.connect(self.drawer.toggle)
        self.nav.new.clicked.connect(lambda _on=False: self.pages.make())
        self.switch = ModeSwitch(self.mode)
        self.strip.finish(self.strip.how, self.host.lock_button, self.switch)
        self._make_tip()
        home = self.bench.pages.get("home")
        self.card = None if home is not None and any("start" in keys for _w, keys in home.wide) else NowCard(self)

    def _drop_widgets(self) -> None:
        """造到哪一样就扔到哪一样。"""
        things, host = [getattr(self, name, None) for name in ("card", "top", "frame", "nav", "bench", "drawer", "strip", "stack", "tip")], self.host
        if host is not None:
            host.quitting = True
            self.window.removeEventFilter(host)
            host.drop_frames()
            things += [host.hint, host.menu, host]
        if self.edit is not None:
            things.insert(0, self.edit.card)
        if self.carry is not None:
            self.carry.close()
            things.insert(0, self.carry.line)
        for thing in filter(None, things):
            thing.setParent(None)
            thing.deleteLater()

    def _place(self) -> None:
        """插进主窗口，框架那三样藏起来。停止键靠 run_bar 听，框架跳页、插件要用另外两样，所以只是藏，不删。"""
        window, body = self.window, self.window.body.layout()
        layer, middle = ContentLayer(), QWidget()
        for box, widgets in ((QVBoxLayout(self.top), (self.strip, self.stack)), (QHBoxLayout(middle), (self.bench, self.drawer)),
                             (QVBoxLayout(layer), (self.host.strip, self.tip, middle)), (QHBoxLayout(self.frame), (self.nav, layer))):
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(0)
            for widget in widgets:
                box.addWidget(widget, int(widget in (self.bench, middle, layer)))
        if callable(settle := getattr(window.stack, "_settle", None)):
            settle()                           # 切页动画没播完就搬，页面会带着半透明的样子过来，位置也会被动画改掉
        self._undo.append(self._return_pages)
        row = next(item.layout() for i in range(body.count()) if (item := body.itemAt(i)).layout() is not None)
        self._undo.append(lambda: body.setStretchFactor(row, 1))
        body.setStretchFactor(row, 0)          # 里面都藏着也照样分走一半高度
        body.insertWidget(0, self.top)
        body.insertWidget(1, self.frame, 1)
        shown = [widget for widget in (window.run_bar, window.navigation, window.content_layer) if not widget.isHidden()]
        if p_desk.fits(tab := getattr(window, "child_session_tab", None)):
            self.guide = p_desk.DeskGuide(tab)
            self.guide.pressed.connect(self.do)
            self._undo.append(self.guide.leave)
        self._undo.append(lambda: [widget.show() for widget in shown])
        for widget in shown:
            widget.hide()
        self._undo.append(lambda: set_toast_anchor(window, window.title_bar, gap=0))
        set_toast_anchor(window, self.top, gap=0)
        self.toasts = Toasts(window, self.top)
        self._undo.append(self.toasts.release)
        in_order([self.strip, self.stack, self.tip, self.nav, self.host.strip])
        ticking = window.run_bar.timer.isActive()
        self._undo.append(lambda: window.run_bar.timer.start() if ticking else None)
        window.run_bar.timer.stop()            # 顶栏藏着，不用每秒刷它。停止键在另一个线程里听，不靠这个

    def _return_pages(self) -> None:
        """搬进台面的页面按原来的先后放回 stack。"""
        stack, here = self.window.stack, self.current_page()
        for panel in self.bench.made.values():
            panel.snug(False)
        for widget in self.host.outside():
            self.host.forget(widget)
        for i, page in enumerate(self.window._pages.values()):
            if stack.indexOf(page) < 0:
                stack.insertWidget(i, page)
        if here is not None:
            stack.setCurrentWidget(here)
            self.window.navigation.set_current(here.objectName())

    def _take_over(self) -> None:
        """换掉主窗口实例上的几个入口。事件总线存的是绑定方法，只换属性不管用，要一个一个改接。"""
        window = self.window
        self._undo.append(window._sync_kit_theme)           # 等 _kibo_shell 摘掉以后再叫，主色才会换回去
        original = self._originals = {name: getattr(window, name) for name in (
            "switch_to", "navigate_tab", "show_task", "goto_global_config", "current_page", "add_page", "remove_page", "dispose")}
        for name in original:
            self._swap(window, name, getattr(self, name))
        self._swap(window, "_kibo_pages", self.host)
        self._swap(window, "_kibo_shell", self)
        if not getattr(tasks_page.stop_task, "_kibo_heard", False):                       # 旧任务页上的「停止」也要记下是人点的
            self._swap(tasks_page, "stop_task", actions.heard(tasks_page.stop_task))
        for event, old, new in (("notification", window.show_notification, self.on_notification),
                                ("starting_emulator", window.starting_emulator, self.on_starting),
                                ("executor_exclusive", window.executor_exclusive_changed, self.on_exclusive),
                                ("capture_error", window.capture_error, self.on_capture_error),
                                ("tab", original["navigate_tab"], self.navigate_tab),
                                ("global_config", original["goto_global_config"], self.goto_global_config)):
            self._rewire(getattr(communicate, event), old, new)
        card = getattr(window.about_tab, "update_card", None)
        if card is not None:
            self._undo.append(mods.listen(card))
            self._rewire(card.new_version_available, window._show_new_version_toast, self.on_update)
            for signal, call in ((card.update_available_changed, self._mark_update), (card._update_finished, self._updated)):
                signal.connect(call)
                self._undo.append(lambda signal=signal, call=call: signal.disconnect(call))
            self._mark_update(not window.navigation.item(window.about_tab.objectName()).dot.isHidden())

    def _swap(self, owner, name: str, value) -> None:
        had, old = name in vars(owner), vars(owner).get(name)
        self._undo.append(lambda: setattr(owner, name, old) if had else vars(owner).pop(name, None))
        setattr(owner, name, value)

    def _rewire(self, signal, old, new) -> None:
        self._undo.append(lambda: (signal.disconnect(new), signal.connect(old)))
        signal.disconnect(old)
        signal.connect(new)

    def _listen(self) -> None:
        window, application = self.window, QGuiApplication.instance()
        window.installEventFilter(self)                     # 点叉要在这里拦：直接换 closeEvent 不管用，Shiboken 会缓存旧方法
        self._undo.append(lambda: window.removeEventFilter(self))
        for signal, call in ((self.mode.changed, self._mode_changed), (self.nav.current_changed, self._nav_pressed),
                             (self.host.lock_changed, self._lock_changed), (self.bench.changed, self._page_changed),
                             (self._back, lambda done, got: done(got)),
                             (self.stack.pressed, self.do), (self.stack.resized, lambda: toast_host(window).layout()),
                             (application.applicationStateChanged, self._app_state)):
            signal.connect(call)
        self._undo.append(lambda: (self.mode.changed.disconnect(self._mode_changed),
                                   application.applicationStateChanged.disconnect(self._app_state)))
        window.run_bar.toggle_requested.connect(self._key_heard)            # 排在真正去停的那一处后面（window_fixes.stop_key）
        self._undo.append(lambda: window.run_bar.toggle_requested.disconnect(self._key_heard))
        window.run_bar.toggle_requested.connect(self._chain_key, Qt.ConnectionType.DirectConnection)          # 在听键的那条线程里就办：界面卡死了也听得到
        self._undo.append(lambda: window.run_bar.toggle_requested.disconnect(self._chain_key))
        self.tray = Tray(self)
        self._undo.append(self.tray.close)
        actions.before_start.append(self._lock)
        self._undo.append(lambda: actions.before_start.remove(self._lock))
        ai = p_ai.mind()                                    # 也是全软件一份。有事等人点头时，它只说一次
        ai.notice.connect(self.on_notice)
        ai.changed.connect(self._ai_moved)
        self._undo.append(lambda: (ai.notice.disconnect(self.on_notice), ai.changed.disconnect(self._ai_moved)))
        p_auto.plan()                                       # 全软件一份，叫过就开始管：画的线开跑前照新画的重写，跑着时改的设置停下来再写
        page, spy = self.widgets.get("map"), watch.shared()     # 「帮我盯着」用的是大地图那条线
        self._undo.append(lambda: setattr(spy, "daily", None))
        spy.daily, spy.in_use = getattr(page, "daily_marking", None), lambda: isValid(self) and self.showing(page)
        application.aboutToQuit.connect(self._last_save)
        self._undo.append(lambda: application.aboutToQuit.disconnect(self._last_save))
        phone = phone_link.link()                           # 手机上看，全软件一份。上次开着的，这时在后台自己接着开
        phone.attach(self)
        self._undo.append(lambda: phone.detach(self))

    def _last_save(self) -> None:
        """软件要关了：自己玩时看过的地方，等最后几秒存完。定位归地图页自己收。"""
        watch.shared().stop(handover=True)

    def _begin(self) -> None:
        """开始听状态，翻到第一页。"""
        self.state = UiState(self.window, prefs=self.prefs, read=_Reader(self.window, self.prefs) if self.card else None, parent=self)
        self._swap(self.window, "_kibo_state", self.state)
        self.state.changed.connect(self._view_changed)
        self.state.notice.connect(self.on_notice)
        self._undo.append(self.state.stop)
        self.state.start()
        self._ai_moved()
        if self.state.view is None:
            raise RuntimeError("现在是什么状态算不出来，状态条会是空的，连停止按钮都没有")
        self.state.timer.timeout.connect(self.beat)         # 排在它自己那一拍后面，整个外壳只有这一个定时器
        Thread(target=place_text.portals, name="KiboPlaceNames", daemon=True).start()     # 头一次要读盘，别等发现了一只才读
        self._version_at = tuple(map(changed_at, (game_version.STORE, game_version.SERVER, game_version.CHOICE)))
        self.look_at_data()
        start = self.host.slot(self.window.stack.currentWidget())
        self.window._sync_kit_theme()                       # 主色换成固定的，见 ok_patches.install_theme_defaults
        self._fit()
        self._begin_guide()
        self._begin_chain()
        self._first(self.page_with(start) or next(iter(self.bench.pages)))
        self.refresh()                                      # 信号里出的错 Qt 只打印不往外抛，所以自己先画一遍，画不出来就退回旧界面
        self._greet()
        self._look_at_startup()
        if bad_settings:
            self.note("settings_bad", t("alert.settings_bad", n=len(bad_settings)), t("alert.settings_bad_line"))

    def _first(self, page: str) -> None:
        """第一次画出来。存着的摆法每一项都查过了，照它画还是出错的话，换回默认再画一次，不能留一个空窗口，也不用整个退回旧界面。"""
        boards = self.host.store.boards
        try:
            self.go(page)
        except Exception as error:
            if not any(board.pages for board in boards.values()):
                raise
            logger.error("照上次的摆法画不出来，换回默认", error)
            boards.update({name: Board() for name in boards})
            self.host.store.file.set_aside()                # 提醒条上写着「坏的那份留着没删」
            self._unreadable, self.bench.current = True, None
            self.go(page)

    def arrange(self) -> None:
        """主窗口忙完第一轮以后：摆出上次开着的小窗，打开遮挡保护。出了错只是没有小窗，软件照常用。"""
        if not isValid(self.window) or self.host.quitting:
            return
        try:
            if self.host.store.file.problem or self._unreadable:
                older = self.host.store.file.older and not self._unreadable
                self.note("layout_bad", t("alert.layout_bad"), t("alert.layout_older_line" if older else "alert.layout_bad_line"))
            elif self.bench.board() != Board():             # 头一回带着自己摆的样子打开，说一声怎么改回去
                self.note("as_left", t("edit.as_left"), "", Press(t("edit.reset"), "reset_look", tone="plain"), once=True)
            self.host.restore()
            self._greet_daily()
            from ok import og
            if og.device_manager is not None and self.window.executor is not None:
                from src.ui.capture_guard import GuardTimer
                self.host.guard = GuardTimer(self.host, og.device_manager, self.window.executor)
                self.host.guard.timer.stop()                # 跟着 beat() 一起看，不另开定时器
            QTimer.singleShot(0, self, self._mount_map)
        except Exception as error:
            logger.error("小窗没摆出来，这次先不用它", error)

    def _mount_map(self) -> None:
        """框架已经造好的地图，等首页和小窗摆好再装进外壳。不显示它，也不启动定位。
        首次从首页进每天刷新或反复打奇波时，就不用和整张地图一起搬几百个控件。"""
        if (not isValid(self.window) or getattr(self.window, "_kibo_shell", None) is not self
                or self.host.quitting or self.host.unlocked or self.now.stop or not self.bench.isVisible()):
            return
        page = self.widgets.get("map")
        if (page is None or isinstance(page, LazyPage) or not isValid(page) or page.isVisible()
                or "map" in self.bench.made or "map" not in self.bench.panels or self.host._holder("map") is not self.bench):
            return
        self.bench.panel("map")
        self.host.rehouse()

    # ---- 页面 ----
    def _old_page(self, old: str):
        """登记表里的 old：主窗口上的属性名，或者页面的类名。没有这一页是 None。"""
        pages = self.window._pages
        widget = getattr(self.window, old, None) if old in ATTRIBUTES else pages.get(old) or next(
            (page for page in pages.values() if type(page).__name__ == old), None)
        return widget if widget is not None and widget in pages.values() else None

    def _adopt(self, key: str, widget) -> str:
        """没登记的页：导入的脚本、插件、框架自己多出来的。放进左栏最后一组，名字和图标照旧。返回它在新外壳里的编号。"""
        item = self.window.navigation.item(key)
        id = self._steady(key, widget, item.text())
        panel, page = registry.loose(id, item.text(), item._icon_source)
        self.widgets[id], self.bench.panels[id], self.bench.pages[id] = widget, panel, page
        self.nav.add_page(page, page.name)
        return id

    def _steady(self, key: str, widget, title: str) -> str:
        """这一页存盘用的编号。没名字的页，框架拿内存地址给它编号，下次打开就对不上了：换成属性名，或者类名加页名。"""
        if str(id(widget)) in key:
            key = next((name for name in ATTRIBUTES if getattr(self.window, name, None) is widget), f"{type(widget).__name__}:{title}")
        key = key.replace("/", "_")                         # 斜杠前面算是哪一页
        return next(one for one in chain([key], (f"{key}:{n}" for n in count(2))) if one not in self.bench.pages)

    def content(self, slot: str) -> QWidget:
        """这一块的内容。新做的第一次用到才造；设置、通知这几页框架也是第一次打开才建。"""
        widget = self.widgets.get(slot)
        if widget is None:
            try:
                widget = self.bench.panels[slot.rpartition("/")[2]].make()
                widget.pressed.connect(self.do)
            except Exception:
                if self.state is None or self.state.view is None or self.bench.current == "home" and slot.startswith("home/"):
                    raise                                   # 首页都画不出来，退回旧界面
                logger.error(f"「{slot}」没造出来", sys.exc_info()[1])
                widget = Text(t("look.broken_panel"), "small", "text2")
            self.widgets[slot] = widget
        elif isinstance(widget, LazyPage):
            widget.page()
        return widget

    def allowed(self, key: str) -> bool:
        """现在这种模式里有没有这一块。"""
        panel = self.bench.panels.get(key)
        return panel is not None and (self.mode.advanced or "simple" in panel.modes) and panel.when()

    def page_name(self, key: str) -> str:
        """这一页叫什么。进阶里用户起过名字的原样用，哪怕它碰巧和哪句话的编号一样。"""
        return self.mode.advanced and self.store.boards["advanced"].names.get(key) or named(self.bench.pages[key].name)

    def alone(self, page: str) -> str:
        """这一页整个就是哪一块。有好几块的是空的。用户把别的都收起来了，也算只有一块。"""
        keys = self.bench.keys(page)
        return keys[0] if len(keys) == 1 else ""

    def page_of(self, slot: str):
        """这一份在哪一页上。"""
        page = slot.rpartition("/")[0]
        return page or self.page_with(slot)

    def page_with(self, panel: str):
        """哪一页上看得到这一块。眼前就有的不翻页；窗口窄时首页不摆大地图，得去地图页。用户从每一页都收起来了的，说它本来在哪一页。
        这种模式里就有的页在前，不为了找它把简易里的人带到进阶才有的页上去。"""
        if panel in self.bench.shells:
            return self.bench.current
        mine, pages = self.bench.board().pages, self.bench.pages.items()
        usual = [(key, page) for key, page in pages if self.mode.advanced or "simple" in page.modes]
        ways = (lambda key, page: mine.get(key) or page.narrow or page.wide, lambda key, page: mine.get(key) or page.wide, lambda _key, page: page.wide)
        return next((key for some in (usual, pages) for way in ways for key, page in some if any(panel in keys for _w, keys in way(key, page))), None)

    # ---- 「开始跑图」那一块，首页和自动跑图页各有一份 ----
    @property
    def start(self):
        """眼前这一页上的那份，这页没有就是首页的。首页退回旧样子时，首页上没有。"""
        return self.widgets.get(f"{self.bench.current}/start") or self.widgets.get("home/start")

    def _lead(self, key: str, times: int = 0):
        """带人去用这一块，闪几下。眼前就有的不翻页；它在外面的小窗里就亮出那个小窗，主窗口不动。没有这一块返回 None。"""
        page = self.page_with(key)
        if page is None:
            return None
        self._lock()                                        # 正在调整的先锁上，盖着薄纱看得见、点不动
        slot = self.bench.slot(key, page)
        block = self.widgets.get(slot)
        if block is not None and self.host.is_out(block) and (self.host.alone_out(block) or key in self.bench.keys(page)):
            self.host.reveal(block)                         # 整页在外面、它又被收起来了的不算：亮那个小窗也看不到它
            if not self.host.alone_out(block):
                self.flash(block, times or 1)               # 在整页的小窗里：闪的是那一块，不是整个小窗的边
            return block
        self._come()
        self.go(page)
        if self.bench.note is not None and key not in self.bench.keys(page):
            self.host.dock(self.host.current()[0])          # 整页在外面，里面又收起了这一块：先放回来，不然没地方加
        if self.bench.set_shown(key, True):
            self.edit.tell(t("edit.came_back", name=named(self.bench.panels[key].name)), undo=True)
            times = times or 1
        block = self.widgets.get(slot)
        if block is not None:
            self.bench.show_me(block)                       # 加回来是放在最后一栏最下面，可能在看不见的地方
            if times:
                self.flash(block, times)
        return block

    def current_page(self):
        """眼前这页里的旧页面。新做的那几页不是框架认识的哪一页，在外面小窗里的也不算，都是 None。"""
        widget = self.host.current()[0]
        panel = self.bench.panels.get(self.host.slot(widget))
        return widget if panel is not None and panel.old and not self.host.is_out(widget) else None

    def showing(self, widget) -> bool:
        """这一页现在看得见：在主窗口里正看着，或者在外面的小窗里。大地图也可能摆在首页右边。"""
        slot = self.host.slot(widget) if widget is not None else ""
        return bool(slot) and (self.host.is_out(widget) or self.bench.made.get(slot) in self.bench.shells.values())

    def go(self, key: str) -> None:
        """翻到这一页。"""
        self.bench.go(key)
        self.nav.set_current(key)
        self.show_nav()

    def switch_to(self, widget) -> None:
        """框架和旧页面跳页都走这里。它在小窗里就亮出那个小窗，主窗口不动。"""
        slot = self.host.slot(widget)
        if self.host.is_out(widget):
            self.host.reveal(widget)
        elif slot:
            self.go(self.page_of(slot))
            self.bench.show_me(widget)                      # 窗口小的时候，首页上的大地图可能在那一栏的下面
        elif page := self._retired.get(widget):
            self.go(page)                                   # 换成新样子的旧页面，去现在那一页

    def _nav_pressed(self, key: str) -> None:
        """用户点了左栏。那一页在外面时，小窗亮出来，主窗口同时写着它在哪。"""
        self.go(key)
        if self.host.is_out(widget := self.host.current()[0]):
            self.host.reveal(widget)

    def navigate_tab(self, name) -> None:
        if name == "start":
            self.go("home")                                 # 框架在这里打开连接设置，新外壳里开始跑图在首页
        else:
            self._originals["navigate_tab"](name)

    def show_task(self, task) -> bool:
        """带人去改这个任务的设置。自动跑图有自己的一页，别的还在任务列表里。"""
        if type(task).__name__ == ROUTE and self._lead("routeset") is not None:
            return True
        return self._originals["show_task"](task)

    def goto_global_config(self, key) -> None:
        """带人去改框架的某一项设置。停止键在「快捷键」那一块，别的翻到「设置」。"""
        if self.page_with("hotkey") is None:
            self._originals["goto_global_config"](key)      # 设置页退回了旧样子
        elif key == HotkeyPanel.KEY:
            self._lead("hotkey").key.setFocus()                 # 先拿焦点再闪：焦点会让那一栏滚一下，框就不在原处了
            self._lead("hotkey", 2)
        else:
            self._lead("look")

    def add_page(self, widget, *args, **kwargs):
        key = self._originals["add_page"](widget, *args, **kwargs)
        self.host.watch_item(self._adopt(key, widget))
        self.pages.sync()                                   # 上次改过的名字、排过的先后、藏没藏，都照着来
        self.host.relay()                                   # 更新脚本是先拿走再放回来：眼前这页摆着它那一块的，当场补上
        return key

    def remove_page(self, widget) -> None:
        if self.host.exiting():                             # 退出时框架自己先拆页，比存盘早：先存好，再由它拆，他摆的不能跟着清掉
            self.host.shutdown()
            return self._originals["remove_page"](widget)
        key = self.host.slot(widget)
        self.host.forget(widget)
        if key:
            page = next(id for id, one in self.bench.pages.items() if any(key in keys for _w, keys in one.wide))       # 它自己那一页。别的页上也加过它的，那一页留着
            if self.bench.current == page:
                self.go(next(iter(self.bench.pages)))
            self.host.forget_page(page)                     # 整页在外面的先收回来
            widget.setParent(self.window)                   # 先从台面上摘下来，由叫的人去删
            del self.widgets[key]
            for whole in self.host.wholes.values():         # 整页拿出去过的，那个台面上也有它的外壳，放回来以后还在
                whole.toss(page, key)
            self.bench.drop(page)
            self.nav.remove_item(page)
            self.host.relay()
        self._originals["remove_page"](widget)

    def dispose(self) -> None:
        """换语言会重建主窗口。外面的小窗先全拿回来，不改存档，新窗口照着再摆出去。挂在别处的回调也要摘干净。"""
        self.host.shutdown()
        self.state.stop()
        phone_link.link().detach(self)
        actions.before_start.remove(self._lock)
        self._originals["dispose"]()
        self.host.drop_frames()

    def _visible_pages(self) -> set:
        """左栏露哪几页。简易里从别处打开了进阶的页、他从左边藏起来的页，人在那儿时先露出它，走开再藏。"""
        facts, away = self.state.facts, self.pages.hidden()
        usual = lambda key, page: key not in away and not page.tucked if self.mode.advanced else "simple" in page.modes and (facts is None or page.simple_if(facts))
        outside = self.host.pages_out()       # 要逐页核对摆法，一次刷新只算一遍
        return {key for key, page in self.bench.pages.items() if key == self.bench.current or key in outside or usual(key, page)}

    def show_nav(self, again: bool = False) -> None:
        """正在外面小窗里的页也露着，点它的名字能找到那个小窗。again：名字、先后变过，照样重排一次。"""
        if self.state is None:
            return
        keys = self._visible_pages()
        if keys != self._nav_keys or again:
            self._nav_keys = keys
            self.nav.show_only(keys)
        self._show_page_name()

    def _show_page_name(self) -> None:
        key = self.bench.current
        self.strip.show_page(self.page_name(key) if self.nav._compact and key in self.bench.pages else "")

    def _fit(self) -> None:
        self.nav.set_compact(self.window.width() < NAV_FROM)
        self._show_page_name()

    # ---- 现在该露什么 ----
    def _read(self, view) -> Now:
        """大按钮、第二按钮、底下那行小字是停止的，就是有事在做。状态机不管的别的任务（录制、预检）在跑，也要写出来、停得掉。"""
        facts = self.state.facts
        presses = [press for press in (view.main, view.second, view.extra) if press is not None]
        stop, words, dot = any(press.do in ("stop_all", "cancel_count") for press in presses), view.say, view.dot
        ink = "found" if facts.flash else view.tone
        if not stop and view.id != "stopping" and (other := doing(skip=(CHANNEL,))):
            stop = True
            if view.id != "help" or facts.out is not None and (other := doing(skip=(CHANNEL, ROUTE))):
                words, dot, ink = other, "spin", "text"     # 要人帮忙时任务可能还在等，没退出来：话照说，停止也得在。号被退出来那一屏会一直摆着，别的任务在跑就说它
        channel, task = self._task(CHANNEL), self._task(ROUTE)
        agent = channel is not None and channel.enabled and getattr(channel, "_errand_alone", False) is not True or p_ai.open_now()       # 只为做一件作业开的，不收外面的命令
        paid = channel is not None and (channel.config.get(actions.PAID) is True or channel.enabled and getattr(channel, "allow_paid", False) is True)
        pause = ""
        if self.mode.advanced and getattr(task, "KEYS_UP_ON_PAUSE", False) is True and not facts.waiting_for_pause:
            pause = "resume" if view.id == "pause" else "pause" if view.id in ("run", "self") else ""
        if dot == "dot" and facts.link not in ("on", "linking"):
            dot = "ring"                    # 旁边写着「没连上游戏」，圆点就别是绿的
        return Now(dot, words, ink, view.linked, stop, view.id == "stopping", view.id == "help", pause,
                   facts.hotkey if facts.hotkey_ok else "", facts.pause_key, agent, paid,
                   next((press.text for press in presses if press.do == "stop_all" and press.arg is True), ""))

    def _flying(self) -> bool:
        """正在跑图，等游戏打开、倒数也算。作业、录制、只量一次的、去捡蛋的、反复打奇波的、去一个地方的也停得掉，可那不是跑图，别说错。"""
        facts = self.state.facts
        return facts.phase != "idle" and not (facts.testing or facts.picking or facts.flown in ("hunt", "goto", "chest"))

    def _hunting(self) -> bool:
        return self.state.facts.phase != "idle" and self.state.facts.hunt is not None

    def _tier(self) -> str:
        """打奇波时换过、还没调回去的世界等级。"""
        facts = self.state.facts
        return facts.hunt.tier if facts.hunt is not None and facts.hunt.tier else facts.left_low[0][1] if facts.left_low else ""

    def _task(self, name: str):
        executor = self.window.executor
        return executor.get_task_by_class_name(name) if executor is not None else None

    def _view_changed(self, _view) -> None:
        self.refresh()
        if self.card is not None and self.card.isVisible():
            self.card.fill(self.state.view)

    def _page_changed(self) -> None:
        """翻了页、换了摆法：露出来的那几块马上喂一次，不等下一拍。"""
        if self.state is not None and self.state.view is not None:
            self._feed()
            self._show_alerts()
            self._show_tip()

    def refresh(self) -> None:
        """照着现在的状态画一遍，没变的不动。"""
        view = self.state.view
        if view is None:
            return
        said = (alert for alert in view.alerts if self.mode.advanced or alert.kind != "maybe")       # 没看清的那几只，简易里不弹提醒，软件最后自己会去看；地图上和发现记录里都有
        before, self.now, self.alerts = self.now, self._read(view), (*said, *p_ai.alerts(), *(note for key, note in self.notes.items() if key != SHARE))
        if self.now.stop and not before.stop or self.now.help and not before.help:
            self._lock()                                    # 跑起来了（旧的那几页开始时不经过 actions.before_start），或者停下来要人帮忙：盖着薄纱的话，三步和大按钮都点不动
        elif self.host.unlocked and self.now.stop != before.stop:
            self.bench.set_editing(True, self.now.stop)     # 跑着的时候「开始跑图」不盖薄纱
        self.strip.show_state(self.now, self.turn)
        self._show_alerts()
        self.tray.show_state(self.now)
        self.host.tick()
        self.show_nav()
        self._feed()
        if (before.stop and self.state.facts.ending or before.help) and not (self.now.stop or self.now.stopping or self.now.help):
            self._tidy()                                    # 跑完一趟，看看旧画面要不要清。正等人处理的时候不问，处理完再说
            self._invite()

    def _show_alerts(self) -> None:
        self.stack.show_alerts((*self._alerts_beside(self._has_start(self.bench)), *self._invited()),
                               covered=self.now.say if self.now.help else "")

    def _has_start(self, bench) -> bool:
        """这个台面上现在真摆着「开始跑图」：没被收起来，也没被拿出去。反复打奇波的时候，那一页的单子换成了一样的一块，也算。"""
        return any((block := bench.shells.get(key)) is not None and block.content is not None
                   for key in (("start", "hunt") if hunting.on(self.state.facts) else ("start",)))

    def _alerts_beside(self, start: bool) -> tuple:
        """要帮忙、在等人选、被别的程序占着，「开始跑图」那一块自己写着。这个窗口上正摆着它（start）的时候，提醒条不再说一遍。
        被别的程序占着的时候，那一块只写这一件。"""
        told = ("owner",) if self.state.view.id == "remote" else ("help", "ask", "owner", "stay")
        return tuple(alert for alert in self.alerts if not (start and alert.kind in told))

    def beat(self) -> None:
        """跟着 UiState 的定时器走：在跑时半秒一次，没在跑一秒一次。转圈也靠它，一拍一格。"""
        self.turn = (self.turn + 1) % look.SPIN_FRAMES
        mods.beat(self.now.stop or self.now.stopping)
        p_stats.beat(self.now.stop or self.now.stopping)    # 参加了统计的，没翻到那一页也照样每天传；手上有事做就先不数、不传
        p_ai.mind().beat()                                  # 那一页没露出来也要叫：有事等人点头，要靠它说
        self._note_wrong()
        self._mind_desk()
        self._mind_guide()
        busy, seen = data_pack.busy(), tuple(map(changed_at, (game_version.STORE, game_version.SERVER, game_version.CHOICE)))
        if seen != self._version_at or self._unpacking and not busy:       # 刚看过一眼游戏是哪一版（软件打开以后、开游戏之前、游戏关上以后），或者认出是外服、他自己选了哪个服（改回自动是文件没了）；别的页上点「再找一次」，可能装好了
            self.look_at_data()
        self._version_at, self._unpacking = seen, busy
        self._keep_cards()
        self._keep_asked()
        self._mind_sheet()
        self._mind_chain()
        self.refresh()
        phone_link.link().beat()                            # 照刚画好的抄一份给手机
        for stack in (self.stack, *(frame.alerts for frame in self.host.windows())):
            stack.spin(self.turn)
        for toasts in (self.toasts, *(frame.toasts for frame in self.host.windows())):
            toasts.layout()                                 # 按钮出来、收起、挪了地方，小提示跟着让
        self._show_question()
        if self.host.guard is not None:
            self.host.guard.check()
        if self.host.unlocked:
            self._lock_if_idle()
        if self._leaving and not self.window.exit_event.is_set():
            self._leave()

    def _lock_if_idle(self) -> None:
        """人在 ok-kibo 里动鼠标、按 Tab、拿出去放回来都算动。切到游戏里动的不算。"""
        clock = time.monotonic()
        here = (QCursor.pos(), QApplication.focusWidget(), len(self.host.outside()), self.host.history.count) if QApplication.activeWindow() else self._moved[1]
        if here != self._moved[1]:
            self._moved = clock, here
        elif clock - self._moved[0] >= LOCK_S:
            self._lock()
            self.toast(t("edit.auto_lock"))

    def _lock_changed(self, on: bool) -> None:
        self._moved = time.monotonic(), None
        self.edit.card.close_popover()
        self.carry.stop()
        if not on:
            self.drawer.shut()
        self.bench.set_editing(on, self.now.stop)
        self.toasts.layout()

    def say_locked(self) -> None:
        """锁着的时候去拖了：说清楚为什么不动，给一个按钮直接解锁，也让他看见平时在哪解锁。"""
        clock = time.monotonic()
        if clock - self._told_locked < look.FLASH_MS / 1000:
            return
        self._told_locked = clock
        show_toast(self.window, t("edit.locked_tip"), duration=8000, actions=[(t("edit.unlock_now"), lambda: self.host.set_unlocked(True))])
        self.flash(self.host.lock_button)

    def dress_frame(self, frame) -> None:
        """新造的小窗：顶上那一条下面放提醒条，按钮接到这里。"""
        frame.toasts, frame.alerts = Toasts(frame, frame.top.parentWidget()), AlertStack()
        stack = frame.alerts
        stack.pressed.connect(self.do)
        stack.resized.connect(frame.settle_top)
        frame.top.addWidget(stack)
        strip = frame.stop_strip
        strip.asked.connect(self.open_card)
        strip.paid_off.connect(self.forbid_paid)
        name_all(frame)
        strip.halt = self.stop

    def tell(self, frame) -> None:
        """小窗顶上那一条：有事在做、要人帮忙时才有，和状态条说同一句话。"""
        now, page = self.now, frame.page
        start = isinstance(page, StartPanel) or isinstance(page, HuntPanel) and hunting.on(self.state.facts)
        mine = start or isinstance(page, DailyPanel) and working(self.state.facts) and not now.help       # 「每天刷新」正在做的时候，下面那个大按钮就是停止，不摆两个
        words = "" if mine else now.say if now.stop or now.help or now.stopping else ""       # 小窗里就是「开始跑图」，它自己写着
        frame.show_state(words, now.key, stop=now.stop, help=now.help, paid=now.paid, halt=now.halt)
        # 摆下两条就要缩成小条的「开始跑图」，一次只多一条，小窗临时撑高。照整个小窗多大算：看它此刻是不是小条的话，
        # 露一条它变大、露两条又变小，每一拍翻一次，「停止」跟着换地方
        spare = frame.body.height() - (0 if frame.stop_strip.isHidden() else StopStrip.HEIGHT) - SHOWN * look.ALERT_H
        few = start and (frame.width() < SMALL_W or spare < SMALL_H)
        alerts = self._alerts_beside(start or isinstance(page, PageBench) and self._has_start(page))
        if start and (stay := self.state.view.stay) is not None and page.tiny:
            # 小条也要说清楚三分钟后会怎样。单点暂停仍然只留第一句。
            if self.state.facts.leave == "pause":
                stay = replace(stay, line=stay.line.partition("。")[0] + "。")
            alerts = stay, *alerts
        if self.state.facts.leave == "stop" and alerts and alerts[0].kind == "stay":
            alerts = ui_state.short_stop(self.state.facts, alerts[0]), *alerts[1:]
        frame.alerts.show_alerts(alerts, 1 if few else SHOWN, covered=words if now.help else "")

    # ---- 喂给每一块的 ----
    def _feed(self) -> None:
        """喂给看得见的每一块。没变的部分还是同一个对象，块自己比一下就知道不用重画。藏着的不喂，翻到再喂。"""
        if self.guide is not None:                          # 藏着也喂：从首页点开始去登录的，画面要先露出来，翻过去才看得到
            self.guide.feed(Feed(self.state.view, self.state.facts))
        bodies = [(slot, body) for slot, body in self.widgets.items() if isinstance(body, Body) and body.isVisible()]
        if not bodies:
            return
        seen = {slot.rpartition("/")[2] for slot, _body in bodies}
        today, twins = self._today()
        finds = self._finds(today, twins) if seen & {"history", "one"} else None
        if "disk" in seen:
            self._count_disk()
        find = next((one for one in finds or () if one.id == self._find), None) if self._find else None
        feed = Feed(self.state.view, self.state.facts, today=today, doubted=sum(one.wrong == "auto" for one in today), places=self._places_words(), eggs=self._eggs_known(), daily_here=self._daily_here(),
                    finds=finds, find=find, shot=self._picture(find) if "one" in seen else None, runs=self.state.index.recent(10 ** 6), run=self._run,
                    disk=self._disk, asking=self._asking, cleaning=self._cleaning, clean=self._clean_answer(), advanced=self.mode.advanced,
                    tested=self._tested() if "start" in seen and not self.now.stop else None, guide=self._guide_items() if "newbie" in seen else (),
                    chain=self._chain_now(), map=page.shown() if "daily" in seen and getattr(page := self.widgets.get("map"), "beside", False) and self.showing(page) else None)
        for _slot, body in bodies:
            body.feed(feed)

    def _tested(self):
        """和测过的样子比出来什么。软件设置每一拍都算；这台电脑和游戏设置放到后台问。游戏没连上的先忘掉，连上了重新看。"""
        from ok import og
        linked = self.state.facts.link == "on"
        self._pc = self._pc if linked else None
        if linked and time.monotonic() - self._pc_at >= ASK_PC_S:
            def got(looked):
                self._pc = p_tested.keep(self._pc, looked) if looked is not None else self._pc
            manager, executor = og.device_manager, self.window.executor
            if self._later("tested", lambda: p_tested.look(manager, executor), got):
                self._pc_at = time.monotonic()
        return p_tested.read(self.state.facts, self._pc, self.state.index.recent(10 ** 6), bool(p_auto.plan().before))

    def _today(self) -> tuple:
        """今天的发现，标记变了才重算。"""
        store = MapService.instance().kibo_marks
        if store.version != self._marks[0]:
            self._marks = store.version, p_found.today_of(store), p_found.twins_of(store)
        return self._marks[1:]

    def _places_words(self) -> str:
        """会刷新奇波的地方今天看过多少。数和说法都从大地图「看过的地方」那一层拿，两处一样；它还没算、这张图今天没跑过，就不说。"""
        layer = getattr(self.widgets.get("map"), "swept", None)
        region, points = getattr(getattr(layer, "canvas", None), "region", None), getattr(layer, "points", None)
        if not points or not isinstance(points, dict) or region not in place_text.MAPS:
            return ""
        key = region, tuple(points.items())
        if key != self._places[0]:
            self._places = key, ""
            if layer.scanned:
                self._places = key, f"{place_text.MAPS[region]}：{layer.words()}。"
        return self._places[1]

    def _eggs_known(self) -> tuple:
        """知道有蛋、还没捡的：((哪张图, 几处), ...)。跑图路过时认出来的，文件变了、过了换蛋的时候、游戏数据重装过，才重新数。"""
        from src.kibo import data_pack, egg_sightings
        if data_pack.busy():
            return self._eggs[1]
        try:
            stamp = egg_sightings.FILE.stat().st_mtime_ns
        except OSError:
            stamp = 0
        key = stamp, egg_sightings.circles(), egg_sightings.turns(), data_pack.changes()
        if key != self._eggs[0]:
            self._eggs = key, tuple((region, count) for region in place_text.MAPS if (count := len(egg_sightings.todo(region)))), picked_this_round(), tuple(
                (region, nest.shut) for region in place_text.MAPS for nest in egg_sightings.there(region) if nest.shut)
        return self._eggs[1]

    def _daily_here(self) -> bool:
        """首页那一小块「每天刷新」现在真摆着：在台面上，或者拿成了小窗。被他收起来、换到别的页上的不算。"""
        block = self.widgets.get("home/daily_home")
        return block is not None and block.isVisible()

    def day_books(self) -> dict:
        """「每天刷新」要的几本账，状态机每一拍来拿（ui_state.Raw 里同名的几项）。文件没变、没过凌晨 4 点就不重读；资料正在展开时先用旧的。"""
        busy, clock, mimic = data_pack.busy(), time.monotonic(), actions.mimic()
        if not busy and clock - self._ground[0] >= LOOK_S:
            self._ground = clock, tuple(grounds())
        key = chest_book.READY, chest_book.stamp(), mimic == "leave"
        if key != self._chests[0]:
            self._chests = key, tuple((region, chest_book.tally(region, leave=key[-1])) for region in FULL_ORDER) if chest_book.READY else ()
        left, took, lang = dict(self._eggs_known()), self._eggs[2], playing()
        return dict(stock=self._chests[1], nests=tuple((region, left.get(region, 0), took.get(region, 0)) for region in FULL_ORDER if left.get(region) or took.get(region)),
                    far=self._eggs[3], bare=self._ground[1], server=servers.NAMES.get(lang, ""), wrote=game_version.text(lang), unpacking=busy, mimic=mimic)

    def _finds(self, today: tuple, twins: frozenset):
        """从以前到现在的每一只。以前的在后台读，文件变了再读一遍；还没读出来是 None。"""
        path = Path(DEFAULT_PATH).resolve()
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            stamp = 0
        if stamp != self._old_at and self._later("history", lambda: p_found.old_of(RecordBook().all()), self._got_finds):
            self._old_at = stamp
        if self._old is None:
            return None
        store = MapService.instance().kibo_marks
        if store.version != self._unsure[0]:
            self._unsure = store.version, p_found.maybes_of(store)
        today += self._unsure[1]
        if (self._old, today) != self._joined[:2]:
            self._joined = self._old, today, p_found.together(self._old, today, twins)
        return self._joined[2]

    def _got_finds(self, old) -> None:
        if old is None:
            self.toast(t("found.unread"), "warning", once=True)
        self._old = old if old is not None else self._old or ()
        self._feed()

    def _note_wrong(self) -> None:
        """今天看错了的（他说的、软件后来认定的）写进长期记录，找回来的去掉；他亲手找回来的、抓到了的，以前没写过就补上一条。抓到了、去了没有的也写。
        标记过了凌晨 4 点就清空，不写的话，看错了的明天又算进只数，找回来的整个没了，昨天抓到了哪几只也看不出来。"""
        store = MapService.instance().kibo_marks
        if store.version == self._wrong[0] or time.monotonic() < self._wrong_at:
            return
        for mark in mimics.settle(store):                       # 开出来的宝箱怪是特殊的，刚认准
            self.toast(t("found.mimic_new", place=place_text.near(mark["region"], mark["x"], mark["y"])), "neutral")
        with store.lock:
            version, wrong, over = store.version, p_stats.wrong_today(store), store.over_today()
            back = {mark["id"]: dict(mark) if by_eye(mark) else dict(mark, snap=LOOSE) for mark in store.data["marks"] if mark.get("id") and (mark.get("restored") or is_confirmed(mark) and outcome(mark) == "caught")}
            strange = {mark["id"]: dict(mark) for mark in store.data["marks"] if mark.get("mimic")}          # 跑着的那条线先认准的也在里面：它不写长期记录
        now = *wrong, frozenset(back), frozenset(over.items()), frozenset(strange)

        def write():
            book = RecordBook()
            for mark in strange.values():
                book.mimic(mark)
            return book.mark_wrong(*wrong) + book.bring_back(back.values()) + book.mark_over(wrong[0], over)
        if now == self._wrong[1] or self._later("wrong", write, self._noted_wrong):
            self._wrong = version, now

    def _noted_wrong(self, count) -> None:
        if count is None:                                       # 记录正被别的软件占着，没写进去。等到凌晨 4 点标记一清空就再也不知道了
            self._wrong, self._wrong_at = (None, None), time.monotonic() + AGAIN_S

    def _picture(self, find):
        """这一只的截图，在后台读。还在读的时候又换了一只，读完这张再读那张。"""
        want = find.shot if find is not None else ""
        if want == self._shot[0]:
            return self._shot[1]

        def got(image):
            self._shot = want, image
            self._feed()
        if want:
            self._later("shot", lambda: p_found.load_shot(want), got)
        return None

    def _later(self, name: str, work, done) -> bool:
        """重活放到后台做，做完回到界面线程叫 done(结果)，出了错结果是 None。同一件事正在做就不再开一份，返回 False。"""
        if name in self._busy:
            return False
        self._busy.add(name)

        def finish(got):
            self._busy.discard(name)
            if not self.host.quitting:
                done(got)

        def run():
            try:
                got = work()
            except Exception as error:
                logger.error(f"后台没做成：{name}", error)
                got = None
            try:
                self._back.emit(finish, got)
            except RuntimeError:
                pass                                        # 软件正在关，界面已经没了
        Thread(target=run, name=f"Kibo-{name}", daemon=True).start()
        return True

    # ---- 旧画面占的地方 ----
    def _clean_answer(self):
        """旧画面自动删不删，用户只答过一次。还没问过是 None。"""
        answer = self.prefs.data.get("clean")
        return answer if isinstance(answer, bool) else None

    def _ask_clean(self, size: int) -> bool:
        """问过、没答就关了软件的，过一个星期，或者又多出 1 GB，再问一次。1.2.2 以前只记着问过，没记哪天，当成很久以前。"""
        try:
            at, was = self._seen().get("clean_ask")
            return not 0 <= time.time() - at < ASK_AGAIN_S or size - was >= 1 << 30
        except (TypeError, ValueError):
            return True

    def _count_disk(self, done=None) -> None:
        """数一遍画面占多少。跑过新的一趟、清过以后才重数。"""
        stamp, root = self.state.index.version, Path(run_recorder.ROOT).resolve()
        if stamp == self._disk_at and done is None:
            return

        def got(disk):
            self._disk = disk or p_found.Disk()
            self._feed()
            if done is not None:
                done(self._disk)
        if self._later("disk", lambda: p_found.disk_use(root, rest=lambda: time.sleep(.002)), got):
            self._disk_at = stamp

    def _tidy(self) -> None:
        """跑完一趟，存着的画面超过 5 趟了：没答过就问一声；答应过自动清的，这时候清。没人点过就绝不删。"""
        def look_at(disk):
            if not disk.old or self.now.stop or self.now.help:
                return
            if self._clean_answer():
                self._clean(disk.old)
            elif self._clean_answer() is None and self._ask_clean(old := sum(size for _name, size in disk.old)):
                self.prefs.put(seen={**self._seen(), "clean_ask": [int(time.time()), old]})
                size = p_found.size_words(old)
                self.note("clean", t("alert.clean"), t("alert.clean_line", size=size), Press(t("alert.clean_yes"), "clean_always", True),
                          Press(t("alert.clean_no"), "clean_always", False, "plain"), ok=False)
        self._count_disk(look_at)

    # ---- 要不要匿名参加「大家的统计」 ----
    def _invite(self) -> None:
        """跑完一整张图，记下的真够装一包了，在首页说一次。答过、以前点过头的都不再问；记在电脑上，换了游戏号也不重问。问之前什么都不发，编号也不造。"""
        run = self.state.facts.last
        if run is None or not run.whole or run.route or run.ended != "done" or self._seen().get(SHARE) is True or not p_stats.may_ask():
            return

        def got(enough):
            if enough and self._seen().get(SHARE) is not True:
                self.note(SHARE, t("alert.share"), t("alert.share_line"), Press(t("alert.share_see"), "share_see", tone="plain"), Press(t("alert.share_join"), "share_join", tone="plain"),
                          Press(t("alert.share_no"), "share_no", tone="plain"), ok=False)
        self._later(SHARE, lambda: p_stats.enough(run.day, run.ended_day), got)

    def _invited(self) -> tuple:
        """那句话现在露不露。只在主窗口的首页，手上没事的时候；正问着旧画面留不留的，等他答完。在别处点过头了就收掉。"""
        if SHARE in self.notes and not p_stats.may_ask():
            del self.notes[SHARE]
        quiet = self.bench.current == "home" and not (self.now.stop or self.now.stopping or self.now.help or "clean" in self.notes)
        return (self.notes[SHARE],) if quiet and SHARE in self.notes else ()

    def _answered(self) -> None:
        self.notes.pop(SHARE, None)
        self.prefs.put(seen={**self._seen(), SHARE: True})

    def _do_share_see(self, _arg) -> None:
        self._answered()
        if (block := self._lead("share", 1)) is not None:
            block.lead(False)

    def _do_share_join(self, _arg) -> None:
        """点了首页的「参加」不等于点了头：带他到写明会传什么的地方，勾他自己打。"""
        self._answered()
        if (block := self._lead("share", 1)) is not None:
            block.lead(True)

    def _do_share_no(self, told) -> None:
        """told：他就在那一块上点的，知道在哪，不用再说。"""
        self._answered()
        if told is not True:
            self.toast(t("toast.share_later" if self.mode.advanced else "toast.share_later_simple"))

    def _do_see_share(self, _arg) -> None:
        """「我同意过的事」里点「传过什么」「去删掉」。"""
        block = self._lead("share", 1)
        if block is not None and p_stats.desk().share.sent():
            block.turn("sent")

    def _do_see_farm(self, _arg) -> None:
        url = stats_cloud.farm_chart()
        if url and not QDesktopServices.openUrl(QUrl(url)):
            self.toast(t("toast.no_browser", url=url), "warning")

    def _do_see_chart(self, _arg) -> None:
        """大家的概率图，用他自己的浏览器打开。软件自己不去要，参没参加都一样。"""
        if not QDesktopServices.openUrl(QUrl(stats_cloud.chart())):
            self.toast(t("toast.no_browser", url=stats_cloud.chart()), "warning")

    def _clean(self, asked: tuple) -> None:
        """清掉 asked 那几趟的画面。清之前再数一遍，和当时列出来的不一样就不清，重新问。"""
        root = Path(run_recorder.ROOT).resolve()

        def work():
            now = p_found.disk_use(root)
            if [name for name, _size in now.old] != [name for name, _size in asked]:
                return now, None
            _count, size = run_recorder.prune(root)
            return p_found.disk_use(root), size

        def got(result):
            self._cleaning = False
            if result is not None:
                self._disk, size = result
                if size is None:
                    self._asking = self._disk.old
                    self.toast(t("toast.list_changed"), "warning")
                else:
                    self.toast(t("toast.freed", size=p_found.size_words(size)), "success")
            self._feed()
        self._asking, self._cleaning = (), self._later("clean", work, got)
        self._feed()

    # ---- 提醒、小提示、电脑通知 ----
    def note(self, key: str, title: str, line: str = "", *presses, once: bool = False, ok: bool = True) -> None:
        """「说一声」：灰色的一条，点了「知道了」才收；ok=False 的要答一句才收，没有「知道了」。once 的只说一次，记在 kibo_ui.json 的 seen 里。"""
        if once:
            if self._seen().get(key) is True:
                return
            self.prefs.put(seen={**self._seen(), key: True})
        self.notes[key] = Alert("say", title, line, (*presses, *((Press(t("alert.ok"), "ok_note", key, "plain"),) if ok else ())))
        self.refresh()

    def look_at_data(self, again: bool = False) -> None:
        """游戏数据有没有、和游戏是不是同一版。头一次用要先展开，十来秒，所以放后台。again：他点了「再找一次」，上回没装上的先重装一遍。"""
        def look_now():
            if again:
                data_pack.again()
            return data_pack.state()
        self.finding_data = self.finding_data or again
        self._looking.run(lambda: look_now, self._data_seen)

    def _data_seen(self, data) -> None:
        """缺了、对不上，在提醒条上说，点过去是设置里那一句。点过「知道了」的，情况没变就不再提。"""
        self.finding_data = self.finding_data and self._looking.next is not None       # 他点的时候正看着一遍，重装的那次还排在后面
        if data is None or getattr(self.window, "_kibo_shell", None) is not self:        # 没装上、拆掉了的，别再往框架的图标上写
            return
        had, self.game_data = self.game_data, data
        if data.version is not None and (had is None or had.version != data.version):
            self._data_came()
        if data.kind == "fits" and "data" in self._seen():         # 好过以后又没了的，是另一回事，要再说
            self.prefs.put(seen={key: value for key, value in self._seen().items() if key != "data"})
        if data.kind == "fits" or self._seen().get("data") == self._data_kept(data):
            self.notes.pop("data", None)
            self.refresh()
        else:
            line = t(f"alert.data_{data.kind}_line") if data.kind in ("ahead", "abroad") else ""          # 看到的是上次拉起它以前的版本，他可能早就更新了
            self.note("data", t(f"alert.data_{data.kind}"), line, Press(t("alert.data_see"), "see_block", "about"))

    def _data_came(self) -> None:
        """刚有了游戏数据，或者换了一版：写着「没有资料」的几页重来。它们自己只看存盘的东西变没变，而头一次开软件要展开十来秒，人多半已经翻过去了。"""
        p_raise.desk().data_came()
        p_stats.data_came()
        p_ai.mind().data_came()
        for block in list(self.widgets.values()):
            if isinstance(block, Reading):
                block.data_came()

    @staticmethod
    def _data_kept(data) -> list:
        """「知道了」点的是哪种情况，连同没装成的缘故。没有数据的，游戏换到哪一版都还是没有，不能每更新一次又提一遍。"""
        return [*([data.kind] if data.kind == "none" else data[:3]), *filter(None, (data_pack.why(),))]

    def _seen(self) -> dict:
        return seen if isinstance(seen := self.prefs.data.get("seen"), dict) else {}

    def toast(self, text: str, tone: str = "neutral", *, once: bool = False, undo: bool = False) -> None:
        """小提示，出在用户正在用的那个窗口上。once：软件自己弹的，同一句一分钟只弹一次。undo：调过界面以后说的，出在主窗口，带「撤销」。"""
        clock = time.monotonic()
        if once and clock - self._said.get(text, float("-inf")) < SAME_S:
            return
        self._said[text] = clock
        if undo:
            self.close_edited()
            self._edited = show_toast(self.window, text, tone=tone, duration=8000, actions=[(t("edit.undo"), self.edit.undo)])
            return
        active = QApplication.activeWindow()
        show_toast(active if isinstance(active, FloatingWindow) else self.window, text, tone=tone, duration=8000)

    def close_edited(self) -> None:
        """带「撤销」的那条收掉：又调了一下、又退了一步，它说的已经不是最近那一步了。"""
        if self._edited is not None and isValid(self._edited):
            self._edited.close()
        self._edited = None

    def on_notification(self, message, title=None, error=False, tray=False, show_tab=None, params=None, images=None) -> None:
        """任务和框架要弹的通知。发现了、停下来、跑完了由状态机统一说一遍，这里只把剩下的做成小提示，不弹到电脑右下角。
        框架的原话是英文：平常那几句（Stopped 这类）不弹，出错的翻成中文才弹，翻不出来的也不弹。"""
        raw = str(message or "")
        errand = getattr(self._task(CHANNEL), "errand", None)
        if getattr(getattr(errand, "report", None), "text", None) == raw:
            return                                          # 作业做完那句，状态条和首页会一直写着
        text = QCoreApplication.translate("app", raw)
        if params:
            text = text.format(**params)
        logger.info(f"通知：{text}")
        if (error or not raw.isascii()) and (words := ui_state.toast(text)):
            tone = "danger" if error else "neutral"
            if classify(text) == "other":
                self.toast(words, tone, once=True)
            else:                                           # 像是要人帮忙的话。等一会儿，真停下来了就由提醒条说。号被退出来那一屏会一直摆着，说的不一定是这件事
                said = lambda: self.now.help and (self.state.facts.out is None or self.state.view.case == classify(text))
                QTimer.singleShot(WAIT_MS, self, lambda: said() or self.toast(words, tone, once=True))
        if show_tab:
            self.navigate_tab(show_tab)

    def on_starting(self, done=False, error=None, _seconds=0) -> None:
        if error:
            self.on_notification(error, error=True)

    def on_exclusive(self, _owner=None) -> None:
        self.state.tick()                                   # 别的程序占着、放开了，马上换提醒条，不等下一拍
        self.refresh()

    def on_capture_error(self) -> None:
        self.toast(t("toast.no_picture"), "warning", once=True)

    def on_notice(self, text: str, go: Press | None = None) -> None:
        """电脑通知，只为这几件事弹：发现了、要他帮忙、外面的 AI 等他点头、跑完了、换了游戏号。设过发到手机的，发的也是这一句。不抢焦点，不把窗口弹到前面。
        go：点了它，亮出主窗口以后再做什么。"""
        self._from_notice = go
        manager = getattr(self.window, "notification_manager", None)
        if manager is not None:
            manager.notify_system(t("notify.title"), text, False, True)
            manager.submit(t("notify.title"), text, None)

    def open_notice(self) -> None:
        """点了右下角弹出来的那一条。Windows 不说点的是哪条，就当是最近的一条；带过一次就算数。"""
        go, self._from_notice = self._from_notice, None
        self.open_main()
        if go is not None:
            from src.kibo import kicked
            with kicked.not_him():
                self.do(go)

    def on_update(self, version) -> None:
        line = launcher_version.words()
        go = () if line == "alert.update_icon" else (Press(t("alert.update_go"), "update", version),)
        self.note("update", t("alert.update"), t(line, ver=version), *go)

    def _mark_update(self, on: bool) -> None:
        self.nav.set_badge(self.page_with("about"), bool(on))

    def _greet(self) -> None:
        """以前用过旧界面的人，第一次看到新外壳时说一声以前的页面在哪。第一次装的人用不着。"""
        if self.state.index.ran_before:
            more = () if self.mode.advanced else (Press(t("mode.hello_go"), "mode", "advanced"),)
            line = t("mode.hello_fly") if self.state.facts.low is not None else ""      # 1.0.8 的设置里没有贴地这一项，升上来就成了新的默认
            self.note("hello", t("mode.hello"), line, *more, Press(t("mode.hello_old"), "old_look", tone="plain"), once=True)
        elif self._seen().get("hello") is not True:
            self.prefs.put(seen={**self._seen(), "hello": True})

    def _look_at_startup(self) -> None:
        """Windows 不再开自启软件了：以前的版本可能留下的，也可能是他自己设的，问一声。说过「是我自己关的」就不再问。"""
        if self._seen().get("startup_own") is not True:
            self._startup.run(lambda: startup_apps.leaked, self._startup_seen)

    def _startup_seen(self, found) -> None:
        if found:
            self.note("startup", t("alert.startup"), t("alert.startup_line"), Press(t("alert.startup_go"), "startup_fix"), Press(t("alert.startup_own"), "startup_own", tone="plain"), ok=False)

    def _do_startup_fix(self, _arg) -> None:
        self.notes.pop("startup", None)
        self.refresh()
        self._startup.run(lambda: startup_apps.repair, self._startup_fixed)           # 可能要等他在 Windows 的框里点「是」

    def _startup_fixed(self, good) -> None:
        if good:
            self.toast(t("toast.startup_good"), "success")
        else:
            self.note("startup", t("alert.startup_bad"), t("alert.startup_bad_line"), Press(t("alert.startup_go"), "startup_fix"), Press(t("alert.startup_own"), "startup_own", tone="plain"), ok=False)

    def _do_startup_own(self, _arg) -> None:
        self.notes.pop("startup", None)
        self.prefs.put(seen={**self._seen(), "startup_own": True})
        self.refresh()

    def _greet_daily(self) -> None:
        """升级以后第一次打开，说一声捡蛋也放进「每天刷新」了；宝箱开通的那一版再说一次。第一次装的人本来就看得到，不说。"""
        for key, words, on in (("daily", "toast.daily_new", True), ("chest", "toast.daily_chest", chest_book.READY and servers.gate(playing() or servers.CN, servers.CHEST) == servers.OPEN)):
            if on and self._seen().get(key) is not True:
                self.prefs.put(seen={**self._seen(), key: True})
                if self.state.index.ran_before:
                    self.toast(t(words))

    def _app_state(self, state) -> None:
        """你不在的时候跑完了、发现了什么，回来时说一声。"""
        if state != Qt.ApplicationState.ApplicationActive:
            self._away = self._away or datetime.now(BEIJING)
            QTimer.singleShot(100, self, self._show_question)       # 等 Windows 定下来前台换成了谁，再让到它后面
            return
        since, self._away = self._away, None
        if since is not None and datetime.now(BEIJING) - since >= timedelta(seconds=AWAY_S) and (words := self.state.while_away(since)):
            self.note("away", words, "", Press(t("away.see"), "see_away"))

    # ---- 按钮 ----
    def do(self, press: Press, ticket: str | dict | None = None, asked: bool = False) -> None:
        """按下 View 里的一个按钮。actions 管的交给它，其余是下面的 _do_xxx，名字就是 press.do。ticket 是看过用卡清单以后拿到的，asked 是没有地方先问，见 actions。"""
        if press.do == "stop_all" and press.arg is not True and self._hold("stop"):
            return
        held = press.do == "resume_run" and actions.on_hold()
        refused = actions.press(press, self.window, ticket, asked)
        if refused == "" and (held or press.do == "stop_all" and actions.closing_hunt()):
            self._game_up()
        if refused is None:
            getattr(self, f"_do_{press.do}")(press.arg)
        elif refused == "tested":
            self._show_tested(press, ticket)
        elif press.do in ("do_daily", "look_again") and (refused == "cards" or refused.startswith("first_")):
            self._ask_daily(press, refused)
        elif refused == "cards":
            self._show_cards(press)
        elif refused == "nothing":
            self.state.tick()                                # 说为什么以前，先照刚变过的账看一眼
            name, want, _again = actions.order_of(press)
            self.toast(nothing_words(self.state.facts, name, want), "warning")
        elif refused:
            self._refused(refused)
        elif press.do in ("start_run", "resume_run", "look_rest", "do_daily", "look_again") and "risk" not in self.state.facts.setup:
            self._setup(risk=True)                          # 三步走完了，以后打开直接是「准备好了」。风险勾本身永远看任务设置
        self.state.tick()
        self.refresh()

    def _refused(self, why: str) -> None:
        """没开始成，说清楚为什么，把人带到要改的地方。"""
        if why == "risk":
            self._do_show_risk(None)
        elif why in ("guard11", "guard11_pause"):
            from src.kibo import guard11
            self.toast(t("guard11.paused") if why == "guard11_pause" else guard11.for_server(t("guard11.wait")), "warning")
        elif why == "hotkey":
            self.toast(t("start.hotkey_need_note", key=self.state.facts.hotkey) if self.state.facts.hotkey else t("state.need.hotkey_none"), "warning")
            self._do_pick_hotkey(None)
        elif why == "admin":                                # 清单里那一行带着「用管理员身份重开」
            self._pc = replace(old := self._pc or p_tested.Looked({}, "", {}), pc={**old.pc, "child": False, "higher": True})
            start = self._lead("start")
            if isinstance(start, StartPanel):
                if start.tiny:
                    self._do_enlarge(start)
                self._feed()
            if not isinstance(start, StartPanel) or not start.open_tested():
                self.toast(tested.STOPS["p.admin"], "warning")
        elif why == "first":                                # 「让软件去捡蛋」那次点头后来收回了，再去地图上点一次，那里会先问
            self._do_see_page("map")
            self.toast(t("state.egg.ask"), "warning")
        elif why == "abroad":
            self.toast(only(playing()), "warning")
        elif words := {"wait": t("daily.wait"), "soon": t("toast.wait_a_sec"), "busy": t("toast.one_only"), "none": t("toast.not_ready"),
                       "far": t("toast.egg_far"), "owner": t("toast.remote"), "update": mirror_git.doing or t("set.updating_icon" if launcher_version.by_launcher() else "set.updating"), "day": t("toast.new_day")}.get(why):
            self.toast(words, "warning")

    def _ask_daily(self, press: Press, why: str) -> None:
        """「每天刷新」的那一趟还差他点头，什么都没开始：翻到那一页，一样一样问出来。首页、状态条、小窗、重连以后按的都到这里。"""
        block = self._lead("daily")
        if not isinstance(block, DailyPanel):               # 那一页没造出来，没有地方问
            self.toast(t("state.egg.ask" if why.endswith("_egg") else "state.chest.ask" if why.endswith("_chest") else "toast.not_ready"), "warning")
            return
        self._feed()                                        # 刚翻到的那一页，先让它有东西可画
        block.begin(press)

    def _do_daily_go(self, arg) -> None:
        """该问的都答过了。用卡的清单这一刻再列一遍，和他看到的不一样、不是同一个游戏号的就不算，重新给他看。凭证只在这里、在他点了同意以后才拿。"""
        press, answers = arg
        seen = {kind: offer for kind, offer in answers.items() if offer is not None}
        if any(cards_for(kind)[0] != offer for kind, offer in seen.items()):
            self.widgets["daily"].begin(press, t("cards.account" if any(offer.account != account.at().tag for offer in seen.values()) else "cards.changed"))
            return
        from src.kibo import capture_plan
        self.do(press, {kind: capture_plan.agree(offer) if offer is not None else "" for kind, offer in answers.items()})

    # ---- 和测过的不一样、有人跑坏过的，要他自己对的：开始之前先问 ----
    def _show_tested(self, press: Press | None, ticket=None) -> None:
        """摊在「开始跑图」那一块里。什么都还没开始，答完了照同一个 press 再来一次；空的 press 是他自己要再对一遍。没有地方摊，就不问了：任务开跑时自己还会看一次。"""
        start = self._lead("start")
        if not isinstance(start, StartPanel):
            if press is not None:
                self.do(press, "" if ticket == "" else None, asked=True)
            return
        if start.tiny:
            self._do_enlarge(start)
        self._feed()                                        # 刚翻到的那一页，先让它有东西可画
        if self._asker is not None and self._asker is not start and isValid(self._asker):
            self._asker.drop_ask()                          # 别的页上那一份也摊着的，只留眼前这份
        self._asker = start
        rows, lang = actions.to_ask(p_tested.owns(press)) if press is not None else ((), self._sheet_lang())
        start.show_ask(press, rows, lang)

    def check_first(self, again) -> None:
        """别的页上开始的（大地图上的「去这里」「去捡蛋」「飞这条」、反复打奇波）：先请他自己对那三样，对过了接着做 again。"""
        self.do(Press("", "check_first", again))

    @staticmethod
    def _sheet_lang() -> str:
        from ok import og
        return p_tested.tongue(og.device_manager) or "zh-CN"

    def _keep_asked(self) -> None:
        """摊着的时候他在别处改了设置、换了在哪里跑：不用问了的收起来，变了的换成新的。"""
        start = self._asker
        if start is None or not isValid(start) or start.opened != "ask":
            self._asker = None
            return
        press, rows, lang = start.asking
        now = actions.to_ask(p_tested.owns(press)) if press is not None else (rows, lang)
        if not any(now):
            start.drop_ask()
        elif now[0] != rows or not rows and now[1] != lang:
            start.show_ask(press, *now)

    def _mind_sheet(self) -> None:
        """对过了还是叫不出坐骑、认不出位置停下来的：白对了，下次再请他对。只在刚停下的那一拍作废，不然他重新对过的又没了。"""
        ended = getattr(self.state.facts, "ending", "")
        if ended != self._ended and ended in ("help:mount", "help:lost"):
            tested.notes().uncheck(account.at().tag)
        self._ended = ended

    def _answer(self, press: Press | None) -> None:
        if self._asker is not None and isValid(self._asker):
            self._asker.drop_ask()
        self._asker = None
        if press is not None:
            self.do(press)

    def _same_asked(self, press, rows) -> bool:
        """离上一拍的这一会儿也可能变了：和他看到的不一样就不算，换上新的给他重看。"""
        self._keep_asked()
        return self._asker is not None and self._asker.asking is not None and self._asker.asking[:2] == (press, rows)

    def _do_ask_put(self, arg) -> None:
        if self._same_asked(*arg):
            press, rows = arg
            self._do_put_tested({key: value for row in rows for key, value in row.put.items()})
            self._answer(press)

    def _do_ask_keep(self, arg) -> None:
        if self._same_asked(*arg):
            press, rows = arg
            tested.notes().add("asked", rows)
            self._answer(press)

    def _do_sheet_done(self, press) -> None:
        """他说三样都对过了。只有他亲手点才走到这里。"""
        tested.notes().check(account.at().tag)
        self._answer(press)

    def _do_see_sheet(self, _arg) -> None:
        self._show_tested(None)

    def _do_check_first(self, again) -> None:
        if actions.to_ask(own=False)[1] and isinstance(self.start, StartPanel):
            self._show_tested(Press("", "check_first", again))
        else:
            again()

    def _do_see_tested(self, _arg) -> None:
        """点开了清单。里头有要在游戏里改的，下次开始重看一遍：不然他改好了，这里还一直写着不一样。"""
        told = p_tested.read(self.state.facts, self._pc, self.state.index.recent(10 ** 6), False)
        if told is not None and told.again and any(row.id.startswith("g.") for row in told.rows):
            tested.notes().look_again(True)

    def _do_ok_tested(self, rows) -> None:
        """知道了：同样的值以后不再亮。要重看一遍的照样重看：清单上写着「改好直接点开始，软件会再看一遍」，能收起它的只有这一个钮。任务看完自己会清。"""
        tested.notes().add("known", rows)

    def _do_put_tested(self, values) -> None:
        """换成测过的：只写这几个键，能撤销。一行一行点的攒在一起撤销，早先记下的才是他原来的。跑着的时候先记下，停了再写。"""
        plan = p_auto.plan()
        plan.put(values, before={key: plan.get(key) for key in values} | plan.before)

    # ---- 用卡的清单：路上会去抓的，开始之前先给他看 ----
    def _show_cards(self, press: Press) -> None:
        """摊在「开始跑图」那一块里。什么都还没开始，点完了照同一个 press 再来一次。"""
        if p_auto.no_ground():                              # 哪张图都落不了地，一张卡都用不上，不拿清单烦他。为什么抓不了，那一块上写着
            self.do(press, "")
            return
        start = self._lead("start")
        if not isinstance(start, StartPanel):               # 没有地方摊给他看，就当没点头
            self.do(press, "")
            return
        if start.tiny:
            self._do_enlarge(start)
        self._feed()                                        # 刚翻到的那一页，先让它有东西可画
        if self._cards is not None and self._cards is not start and isValid(self._cards):
            self._cards.drop_cards()                        # 别的页上那一份也摊着的，只留眼前这份
        self._cards = start
        start.show_cards(press, *self._offer())

    def _offer(self) -> tuple:
        """照现在的设置、名单、账列一份：(清单, "")。列不出来是 (None, 为什么)。"""
        return cards_for("run")

    def _keep_cards(self) -> None:
        """摊着的时候设置、名单、账变了，换了游戏号，照新的重列，不能让他照旧的点头。改成不去抓了的，收起来。"""
        start = self._cards
        if start is None or not isValid(start) or start.opened != "cards":
            self._cards = None
        elif not actions.wants_cards(self._task(ROUTE)):
            start.drop_cards()
        elif (now := self._offer()) != (start.listed, start.refused):
            start.show_cards(start.wanted, *now)

    def _do_cards_yes(self, arg) -> None:
        """本人看完清单点了同意。只有这里换得到凭证。"""
        press, offer = arg
        self._keep_cards()                                  # 离上一拍的这一会儿也可能变了
        if self._cards is not None and self._cards.listed == offer:
            from src.kibo import capture_plan
            self._begin_with(press, capture_plan.agree(offer))

    def _do_cards_only(self, press) -> None:
        self._begin_with(press, "")

    def _begin_with(self, press: Press, ticket: str) -> None:
        if self._cards is not None:
            self._cards.drop_cards()
            self._cards = None
        self.do(press, ticket)

    def _do_cards_change(self, _arg) -> None:
        """去改名单、改张数。简易的左栏里没有那一页，也直接翻过去，不替人换模式。清单先留着，改了它自己会变。"""
        self._lead("catchset", 1)

    def stop(self, *, ask=True) -> None:
        """状态条、小窗、右下角图标上点了「停止」，和停止键一样走 stop_all。上面写着「马上放手」的，就马上。停止键不经过这里：按它的时候游戏本来就在最前面。"""
        if ask and self._hold("stop"):
            return
        actions.press_stop(bool(self.now.halt))
        if actions.closing_hunt():
            self._game_up()
        self.state.tick()
        self.refresh()

    def _hold(self, what: str) -> bool:
        """整图还没跑完，停止先暂停，再点直接结束。停止键、托盘、手机和挂机单子都不从这里过。"""
        if not self.state.hold(what):
            return False
        self.refresh()
        return True

    def _do_stay_on(self, _arg) -> None:
        if self.state.facts.leave == "stop":
            if why := self.state.resume_held():
                if why != "changed":
                    self._refused(why)
                return
        elif self.state.facts.leave == "pause":
            self.state.tracker.stay_on()
        else:
            return
        self._game_up()                                     # 用自己桌面的，切出来点的停止：游戏不在最前面它不动，替他切回去

    def _do_leave_now(self, what) -> None:
        if self.state.facts.leave != what:
            return
        self.state.tracker.stay_on()
        actions.pause_run() if what == "pause" else actions.press_stop()

    def toggle_pause(self) -> None:
        if self.now.pause == "resume":
            if self.state.facts.leave == "stop":
                self._do_stay_on(None)
            elif actions.on_hold() and not actions.resume_run():
                self._game_up()
        elif self.now.pause:
            if self._hold("pause"):
                return
            actions.pause_run()
        self.state.tick()
        self.refresh()

    def pause_heard(self, said: str) -> None:
        """按了暂停键，actions 已经照办了。停不下来的、数到一半不数了的，说一声。不把游戏切到最前面：他可能正用着别的窗口。"""
        if said:
            self.toast(said, "warning")
        self.state.tick()
        self.refresh()

    def close_channel(self) -> None:
        p_ai.shut()
        self.refresh()

    def forbid_paid(self) -> None:
        actions.forbid_paid()
        self.refresh()

    def close_month_card(self, on: bool) -> None:
        p_auto.plan().put({ui_state.MONTH: bool(on)}, now=True)      # 4 点那个画面正挡着的时候勾的，这一趟就要管用

    def open_card(self) -> None:
        """点了状态条那句话、「去处理」：去首页「开始跑图」那一块，正看着就闪一下。从小窗点过来的，先把主窗口亮出来。"""
        if self.state.view is None:
            return
        if self.card is None:
            self._lead("start", int("start" in self.bench.shells))       # 眼前本来就有的，闪一下
            return
        self._come()
        self.card.fill(self.state.view)
        self.card.toggle(self.strip.say, above=False)

    def open_connection(self) -> None:
        """选游戏窗口和截图方式。框架顶栏上的那张小卡，换个地方挂。"""
        popover = self.window.run_bar.popover
        if not popover.isVisible():
            popover.refresh()
        popover.toggle(self.strip.link, above=False)

    def link_tip(self) -> str:
        from ok import og
        manager = og.device_manager
        device = manager.get_preferred_device() if manager is not None and self.mode.advanced else None
        if not device:
            return t("start.pick_window")
        return t("strip_adv.link_tip", game=device.get("nick") or "", size=device.get("resolution") or "", capture=manager.get_preferred_capture() or "")

    def open_main(self) -> None:
        """亮出主窗口。只在用户自己点了右下角图标、通知或小窗上的按钮时叫，别处不许叫。
        框架的 bring_to_front 会把最大化的窗口缩回去，不用它。"""
        window = self.window
        self._unfold()
        window.show()
        self._bring_in()
        window.raise_()
        window.activateWindow()
        if native.live():
            native.user32().SetForegroundWindow(int(window.winId()))

    def _bring_in(self) -> None:
        """主窗口被拖到屏幕外面、只剩一条边的，拉回来。"""
        window = self.window
        rect, areas = window.geometry(), self.host.areas()
        seen = sum(part.width() * part.height() for area in areas if not (part := rect & area).isEmpty())
        if not window.isMaximized() and seen * 2 < rect.width() * rect.height():
            window.setGeometry(fit(rect, areas, whole=True, minimum=window.minimumSize()))

    def on_top(self, on: bool) -> None:
        """主窗口在问问题的时候，先盖到按着图钉的小窗上面，答完放回去。问题被挡住，用户会以为软件卡死了。不激活，不抢焦点。"""
        if on != self._raised and (self._raised or any(frame.pinned for frame in self.host.windows())):
            self._raised = on
            if on:
                native.topmost(int(self.window.winId()), True)
            else:
                native.step_back(int(self.window.winId()))

    def _show_question(self) -> None:
        """起名字、找回看错的那种问题不是从这里问的，也要露在小窗上面。他切去游戏了就放下来，不能压着游戏。"""
        self.on_top(self._asking_now() and QApplication.activeWindow() is not None)

    def _asking_now(self) -> bool:
        """主窗口里开着问题，或者点按钮出来的小卡。"""
        return any(box.isVisible() for kind in (Dialog, Popover) for box in self.window.findChildren(kind, options=Qt.FindChildOption.FindDirectChildrenOnly))

    def _come(self) -> None:
        """用户点了按钮，要带他看主窗口里的东西。它收着、藏着、压在别的窗口下面，先叫回来；被拖到屏幕外面、只剩一条边，拉回来。
        不然点了像没反应。和 open_main 一样，只在用户自己点了的时候叫。"""
        window = self.window
        if window.isMinimized() or not window.isActiveWindow():
            self.open_main()
        self._bring_in()

    def _take_to(self, widget) -> None:
        """带他去看这一页。它在外面的小窗里就亮那个小窗，主窗口不动。"""
        if widget is not None:
            if not self.host.is_out(widget):
                self._come()
            self.switch_to(widget)

    def _unfold(self) -> None:
        """从任务栏里放出来。不用 showNormal：原来是最大化的也会被它缩回去。"""
        self.window.setWindowState(self.window.windowState() & ~Qt.WindowState.WindowMinimized)

    def flash(self, widget: QWidget, times: int = 1) -> None:
        """闪一下它的边，让人看见在哪。刚加上去的那一块，字要转过一圈才量得准有多高，量准了框再跟过去，不然圈住半块别的。"""
        self._lit = widget
        outline, rect = self._around(widget)
        outline.flash(rect, times)
        QTimer.singleShot(40, self, lambda: self._keep_around(widget))

    def _keep_around(self, widget: QWidget) -> None:
        """还在滑的不量：量的时候会让它直接到位，框本来就画在它要停的地方。"""
        if widget is self._lit and isValid(widget) and widget.isVisible() and self.bench.gliding.state() != QVariantAnimation.State.Running:
            outline, rect = self._around(widget)
            if outline.flashing():
                outline.setGeometry(rect)

    def _around(self, widget: QWidget) -> tuple:
        """(哪个窗口上的框, 画在哪)。那一栏放不下、它在看不见的地方，先滚进来；框只画露出来的那一截，不盖到别的栏、状态条上。"""
        frame = self.host.frame_of(next((page for page in self.host.outside() if page is widget or page.isAncestorOf(widget)), None))
        top, outline = (frame, frame.outline) if frame is not None else (self.window, self.host.hint)
        bench = next((bench for bench in self.host.benches() if bench.isAncestorOf(widget)), None)
        if bench is not None:                               # 是某一块的内容，就圈整块，连标题那一行
            widget = next((shell for shell in bench.shells.values() if shell.content is widget), widget)
        seen = bench.show_me(widget) if bench is not None else None
        rect = QRect(widget.mapTo(top, QPoint(0, 0)), widget.size())
        if seen is not None:
            rect &= seen.translated(bench.mapTo(top, QPoint(0, 0)))
        return outline, rect.adjusted(-5, -5, 5, 5)

    def _do_show_risk(self, _arg) -> None:
        """把风险勾那一框闪两下，绝不替人打勾。正在盯着的先停下、刚说完一件事的先翻篇，首页才会换成要打勾的样子。"""
        watch.shared().stop()
        if self.card is None or self.start is not None:
            self.state.tick()
            if not self.state.facts.risk and self.state.view.id in ("help", "chored", "stopped", "done", "found_stop"):
                self.state.dismiss()
            start = self._lead("start")
            if start.tiny:
                self._do_enlarge(start)
            self._feed()
            if start.risk.isVisible():
                start.agree.setFocus()
                self.flash(start.risk, 2)
            else:                                           # 第一次用，前面还有别的步要先走
                self.flash(start, 2)
            return
        home = self.widgets.get("home")
        if home is not None:
            self._take_to(home)
            home.agree.setFocus()
            self.flash(home.risk, 2)

    def _do_enlarge(self, start) -> None:
        """「开始跑图」缩成小条以后，要看着说明一步步做，先放大。start 是哪一份。"""
        if (frame := self.host.frame_of(start)) is not None:
            frame.put(fit(QRect(frame.own.topLeft(), start.sizeHint().expandedTo(QSize(480, 560))), self.host.areas(), whole=True))

    def _do_pick_where(self, _arg) -> None:
        self._come()
        self.open_connection()

    def _in_hand(self) -> bool:
        """正在做事的说一句先停下。换桌面、重开软件都会把手上这一趟弄没。"""
        if busy := bool(self.now.stop) or any(one.enabled for one in getattr(self.window.executor, "onetime_tasks", ())):
            self.toast(t("start.where_busy"), "warning")
        return busy

    def _do_set_where(self, where) -> None:
        """在后台跑，还是用我现在的桌面。换的是框架的截图方式，操作方式它自己跟着换。跑着、接口开着时换不了。"""
        from ok import og
        if self._in_hand():
            return
        manager, plan = og.device_manager, p_auto.plan()
        was, more = manager.uses_child_session() is True, {}
        if where == "back":
            if why := child_apps.allow_desktop():           # 选的时候就说，别等点了开始再干等
                self.toast(t(f"start.back_{why}"), "warning")
                return
            manager.set_capture(actions.BACK)
            if not was and self._steps().get("desk") is None:                  # 头一次换成后台，那几步要摆出来
                more = {"desk": False}
        elif was:
            if not self.state.facts.desk_new and self._steps().get("desk") is None:                  # 早就在后台跑的，换走再换回来不从头来
                more = {"desk": True}
            self._own_desktop(manager)
            if self.state.facts.desk.live:
                self.toast(t("child.still_toast"))
        if not self.state.facts.ran_before and "where" not in self.state.facts.setup and plan.get(actions.MAP) == plan.default(actions.MAP):
            plan.put({actions.MAP: ui_state.FIRST_MAP})     # 第一次先跑短的那张，首页上写着，也能换
        self._setup(where=where, **more)

    @staticmethod
    def _own_desktop(manager) -> None:
        manager.set_capture(next(name for name in manager.available_capture_methods({"device": "windows"}) if name != actions.BACK))

    # ---- 头一次在后台跑 ----
    def _mind_desk(self) -> None:
        """跟着拍子看：四步都好了记下来，以后不再摆；自己的桌面上开没开着游戏；里面的游戏开了，替他把认位置开起来，不然最后一步永远打不上勾。"""
        facts, tab = self.state.facts, getattr(self.window, "child_session_tab", None)
        if facts is not None and facts.phase in ("boot", "run") and not facts.asks and self._steps().get("hands") is True:
            # 替他关掉的「仅查看」，跑起来就替他打开：鼠标划过画面会碰到游戏。关了软件再开也记着。只是开着 AI 通道、停着等他动手的，不收回来
            if (switch := getattr(tab, "view_only_switch", None)) is not None:
                switch.setChecked(True)
            self._setup(hands=False)
        self._mind_own()
        self._mind_apart()
        if facts is None or not facts.desk_new:
            return
        if facts.phase == "run" or all(step.done for step in ui_state.desk_steps(facts)):
            self._setup(desk=True)
            return
        shown = self._steps_shown()
        if shown and facts.desk.stage in ("password", "saved") and callable(quiet := getattr(tab, "_clear_error_toast", None)):
            quiet()                                         # 眼前就写着怎么办了，框架自己弹的那条就不用了。没摆在眼前的留着，那条上有「填密码」
        if not facts.desk.game:
            self._located = False
            if facts.desk.stage == "in" or shown and not facts.desk.stage:          # 正要他在里面开游戏，或者正要登录
                self._look_here()
        elif not self._located and MapService.running() is None:
            self._located = True
            MapService.ensure_running(timeout=0)

    def _mind_apart(self) -> None:
        """选了在后台跑、软件这边没有游戏：看一眼游戏是不是开在他自己的桌面上了。正在跑、正在开的时候不看。"""
        facts, clock = self.state.facts, time.monotonic()
        if facts is None or facts.where != "back" or facts.phase != "idle" or facts.link != "none":
            desk.HERE.apart = False
            return
        if clock - self._parted < desk.APART_S:
            return
        self._parted = clock
        from src.kibo import game_launcher

        def done(got):
            if got and not desk.HERE.apart:
                logger.info("选了在后台跑，后台桌面里没有游戏，游戏开在用户自己的桌面上")
            desk.HERE.apart = bool(got)
        self._later("看游戏开在哪边", game_launcher.only_on_own_desktop, done)

    def _mind_own(self) -> None:
        """用自己的桌面、还没跑过图的，走到第 2 步或者准备好了：替他把认位置开起来，小地图对不对才看得出来。只看画面；同一次打开软件只开一次，开了不关，和地图页一样。"""
        facts, view = self.state.facts, self.state.view
        if (self._located_here or facts is None or facts.where != "desk" or facts.link != "on" or facts.ran_before or facts.phase != "idle"
                or not (view.id == "ready" or view.id == "first" and view.step > 1)):
            return
        self._located_here = True
        if MapService.running() is None:
            MapService.ensure_running(timeout=0)

    @Slot()
    def _key_heard(self) -> None:
        """请他试按停止键的时候收到了。有事在做的时候按，是真的要停，不算试。"""
        if self.state.view.try_key == "ask" and not self.now.stop:
            self._setup(key=self.state.facts.hotkey)
            self.state.tick()

    def _do_look_game(self, _arg) -> None:
        """他说游戏打开了：请框架再找一眼窗口，它自己放在后台找。还没有的，说一声没看到。"""
        from ok import og
        og.device_manager.refresh()
        QTimer.singleShot(LOOKED_MS, self, self.state.looked)

    def _do_see_today(self, _arg) -> None:
        self._lead("history")
        self._turn_over()

    def _steps_shown(self) -> bool:
        """头一次那几步，现在是不是就摆在他眼前。"""
        return self.guide is not None and self.guide.isVisible() and self.guide.page is not None and bool(self.guide.page.todo) or (
            self.start is not None and self.start.isVisible() and self.start.view is not None and bool(self.start.view.todo))

    def _look_here(self, again: bool = False) -> None:
        """看一眼他自己的桌面上开没开着游戏。要数一遍所有程序，放后台。"""
        from ok import og
        clock = time.monotonic()
        if not again and clock - self._looked < desk.LOOK_S:
            return
        self._looked, manager = clock, og.device_manager

        def done(own):
            desk.HERE.own = own or ""
        self._later("看自己的桌面", lambda: desk.look_here(manager), done)

    def _desk_tab(self, signing: bool = False):
        """带他去「后台桌面」那一页。signing：要登录了，先把画面露出来。"""
        tab = self.widgets.get("screen")
        self._take_to(tab)
        if signing and self.guide is not None:
            self.guide.open_up()
        return tab

    def _do_see_desk(self, _arg) -> None:
        self._desk_tab()

    def _do_go_home(self, _arg) -> None:
        self.go("home")

    def _do_home_desk(self, _arg) -> None:
        """用自己现在的桌面，回首页。正在做事换不了的，留在原地，那句话已经弹出来了。"""
        if self.state.facts.where != "desk":
            self._do_set_where("desk")
            self.state.tick()
        if self.state.facts.where == "desk":
            self.go("home")

    def _do_desk_allow(self, _arg) -> None:
        if why := child_apps.allow_desktop():
            self.toast(t(f"start.back_{why}"), "warning")
        if (tab := self.widgets.get("screen")) is not None:
            tab.refresh()

    def _do_desk_login(self, how) -> None:
        """how 是 blank：存着的密码不管用，先忘掉，这回不带密码。"""
        tab = self._desk_tab(signing=True)
        if how == "blank":
            tab.forget_password()
        tab.start_session()

    def _do_desk_password(self, _arg) -> None:
        """要他填一次密码。存着的那个进不去的先忘掉，不然又拿它去登录：错几次，Windows 会把账号锁上一阵。"""
        tab = self._desk_tab(signing=True)
        if self.state.facts.desk.stage == "saved":
            tab.forget_password()
        tab.start_session(ask_password=True)

    def _do_desk_hands(self, _arg) -> None:
        """他要自己动手：带到那一页，把「仅查看」关掉，鼠标才点得进画面。他自己又拨过的，就归他管了。"""
        switch = getattr(self._desk_tab(), "view_only_switch", None)
        if switch is not None and switch.isChecked():
            switch.setChecked(False)
            self._setup(hands=True)
            switch.toggled.connect(lambda _on: self._setup(hands=False), Qt.ConnectionType.SingleShotConnection)
        facts = self.state.facts
        if facts.where == "back" and facts.phase == "idle" and facts.desk.stage == "in" and not facts.desk.game:
            from ok import og
            manager = og.device_manager
            self._later("替他打开启动器", lambda: child_logon.open_launcher(manager), self._launcher_opened)

    def _launcher_opened(self, got) -> None:
        """在里面自己点启动器，可能弹「不支持该请求」，所以由助手开。没开成才说一声。"""
        if got not in ("opened", "already"):
            self.toast(t("child.open_unknown" if got == "unknown" else "child.open_failed"), "warning")

    def _do_desk_check(self, _arg) -> None:
        desk.HERE.own = ""
        self._look_here(again=True)

    def _do_desk_helper(self, _arg) -> None:
        """再起一次后台桌面里的助手，和那一页上的「再试一次」是同一条路。"""
        from src.ui.ok_patches import _try_again
        _try_again(self._desk_tab())

    def _do_desk_done(self, _arg) -> None:
        self._setup(desk=True)

    def _do_set_risk(self, on) -> None:
        """只有用户亲手点那个框才走到这里。"""
        if (task := self._task(ROUTE)) is not None:
            consent.set_risk(task, on is True)

    def _do_set_month(self, on) -> None:
        self.close_month_card(on)

    def _do_set_found(self, key) -> None:
        p_auto.plan().put({ui_state.ON_FOUND: ui_state.FOUND[key]})

    def _do_pick_map(self, value) -> None:
        """换一张图。选了就是跑整张图，从头开始；上一趟停在哪也不再问，那是另一张图的。选着「让软件规划」的还是它，只换飞哪张。"""
        plan = p_auto.plan()
        if self._task(ROUTE) is None or self.now.stop:
            return
        source = actions.AUTO if plan.get(actions.SOURCE) == actions.AUTO else ui_state.WHOLE_MAP
        changed = plan.get(actions.MAP) != value or plan.get(actions.SOURCE) not in (None, source)
        plan.put({actions.SOURCE: source, actions.MAP: value, actions.FIRST: 1})
        if changed and self.state.view.id in ("stopped", "done"):
            self._turn_over()

    def _do_pick_case(self, case) -> None:
        self.state.pick_case(case)

    def _do_pick_hotkey(self, _arg) -> None:
        self._come()
        self.window.goto_global_config(HotkeyPanel.KEY)

    def _do_undo_plan(self, _arg) -> None:
        p_auto.plan().take_back()

    def _setup(self, **steps) -> None:
        self.prefs.put(setup={**self._steps(), **steps})

    def _steps(self) -> dict:
        return old if isinstance(old := self.prefs.data.get("setup"), dict) else {}

    def _do_game_done(self, _arg) -> None:
        tested.notes().check(account.at().tag)              # 第 2 步就是那张单子，点开始的时候不再问一遍
        self._setup(game=True)

    def _do_first_back(self, _arg) -> None:
        if self.state.facts.setup >= {"where", "game"}:
            self._setup(game=False)
            return
        from ok import og
        if og.device_manager.uses_child_session() is True:          # 退回「还没选」：不换回来的话，下次打开软件会自己去开后台桌面
            self._own_desktop(og.device_manager)
        self._setup(where=None)

    def _turn_over(self) -> None:
        """刚结束的那一趟翻篇。要人帮忙的不翻：他还要回来点「好了，接着跑」。世界等级没调回去的也不翻，留到他点「知道了」。"""
        hunt = self.state.facts.hunt
        if self.state.view.id != "help" and not (hunt and hunt.tier):
            self.state.dismiss()

    def _to_game(self) -> bool:
        """把游戏切到最前面，没有窗口可切是假。只换前台窗口：框架自己的 bring_to_front 会按一下 Alt 键，界面里不许按键，不能用。
        只许在他点我们窗口的那一下里叫。定时器、任务线程、停止键都不许：那时候他正用着别的窗口，会把游戏拽到上面来。"""
        from ok import og
        if not native.live() or not (hwnd := int(getattr(og.device_manager.hwnd_window, "hwnd", 0) or 0)):
            return False
        user = native.user32()
        if user.IsIconic(hwnd):
            user.ShowWindow(hwnd, 9)                        # SW_RESTORE
        user.SetForegroundWindow(hwnd)
        return True

    def _game_up(self) -> None:
        """他刚点了答话、停止、接着跑，软件接下来要在游戏里动手：用自己的桌面，替他切过去，不用他再找。在后台跑的不用切。"""
        if self.state.facts is not None and self.state.facts.where == "desk":
            self._to_game()

    def _do_game_up(self, _arg) -> None:
        """别的页上点的停止、收回：反复打奇波要收尾的，替他切到游戏。"""
        if actions.closing_hunt():
            self._game_up()

    def _do_go_game(self, _arg) -> None:
        """去后台桌面，或者切到游戏。"""
        if self.state.facts.where != "desk":
            self._take_to(self.widgets.get("screen"))
        elif not self._to_game() and native.live():
            self.toast(t("toast.game_closed"), "warning")   # 没有窗口可切，点了不能一声不响。叫他再来点的，那一块得留着
            return
        self._turn_over()

    def _do_pick_eggs(self, _arg) -> None:
        """首页的「去捡蛋」：翻到大地图，替他点那里的「去捡蛋」。要不要点头、哪里都没有蛋时怎么说，都由它管。"""
        page = self.widgets.get("map")
        self._take_to(page)
        if (button := getattr(page, "egg_go", None)) is not None:
            button.start([region for region, _count in self._eggs_known()])

    def _do_see_page(self, slot) -> None:
        """带人去整页搬来的那一页，slot 是它在登记表里的编号。去它自己那一页：摆在别的页旁边的大地图，只有一张图。
        跟着一整页在外面小窗里的，单独拿成一个小窗，不然哪里都没有完整的。"""
        widget = self.widgets.get(slot)
        if self.host.is_out(widget) and not self.host.alone_out(widget):
            self.host.detach(widget, user=True)
        elif slot in self.bench.pages and not self.host.is_out(widget):
            self._come()
            self.go(slot)
        else:
            self._take_to(widget)

    def _do_see_block(self, key: str) -> None:
        """带人去看某一块。"""
        self._lead(key, 1)

    def _do_see_day_chests(self, region: str) -> None:
        """「每天刷新」里的「看在哪」：大地图上画出每日宝箱。只是看，什么都不开始。"""
        page = self.widgets.get("map")
        if page is not None and chest_book.READY:
            self._take_to(page)
            page.show_day_chests(region)

    def _do_see_day_eggs(self, region: str) -> None:
        """「每天刷新」里捡蛋那一块的「看在哪」，同上。"""
        if (page := self.widgets.get("map")) is not None:
            self._take_to(page)
            page.show_eggs(region)

    def _do_hide_day(self, kind: str) -> None:
        """「每天刷新」里的「不画了」。"""
        if (page := self.widgets.get("map")) is not None:
            page.hide_day(kind)

    def _do_see_chests(self, arg) -> None:
        """「小工具」里的「在地图上看」：arg 是 (哪张图, 哪几种宝箱)。"""
        page = self.widgets.get("map")
        if page is not None:
            self._do_see_page("map")                        # 右边要打开「宝箱」那一页，只有它自己那一页上有
            page.open_chests(*arg)

    def _do_see_accounts(self, _arg) -> None:
        """设置里「用过的游戏号」，在「更新和关于」那一块的下半截。只用过一个号的没有这一处，就停在那一块。"""
        if (block := self._lead("about")) is not None:
            self.flash(block.accounts if block.accounts.isVisible() else block)

    def _do_todo_home(self, on: bool) -> None:
        """「今天该刷」摆上首页，或者拿掉。它在外面的小窗里也一起收。首页动过的，加到最后一栏最下面。"""
        if on:
            with self.host.history.step():                  # 自己算一步。不算的话，撤销更早的一步会把它一起抹掉
                self.bench.keep("home", "todo")
            self.host.save_soon()
        else:
            self.host.put_away()
        self.host.relay()
        if on:
            self.host.restore()

    def _do_ask_ai(self, about: str) -> None:
        """养成页的「让 AI 讲讲」：把软件算好的那份带去问。答要等，先写着在等；太贵的先带他去 AI 页点头。"""
        question, facts = p_raise.desk().brief(about)
        if not question:
            return
        ai = p_ai.mind()
        if refused := ai.ask(t(f"raise.ask_{about}"), lambda: (question, facts)):
            self.toast(t("ai.busy_ask" if refused == "busy" else "toast.not_ready"))
            return
        self._asked = about, ai.talk, p_raise.desk().topic(about)
        self._ai_moved()

    def _ai_moved(self) -> None:
        """AI 那边有动静：养成页那一格跟着变。替它问的，答了放过去；方案、队伍又改过的不放，讲的是改之前的。"""
        ai, one = p_ai.mind(), p_raise.desk()
        about, talk, topic = self._asked or ("", None, None)
        held = talk is not None and talk.stage == "price"
        if held and self._led is not talk:
            self._led = talk
            if self.window.isActiveWindow():
                self._lead("myai", 1)
            else:                                                  # 价钱是后台算的，算好时人可能已经在游戏里了：不抢到前面来
                self.note("price", t("ai.price_wait"), "", Press(t("nod.alert_go"), "see_block", "myai"))
        if not held and self.notes.pop("price", None):
            self.refresh()
        if talk is not None and talk.over:
            self._asked, answer = None, talk.answer
            if answer.ok and one.topic(about) == topic:             # 勾掉一样，说明里的数会变，方案还是那一份
                one.hear(about, answer.text, [used.text for used in answer.used], [said for said, _numbers in answer.doubts])
            elif answer.ok or answer.kind != providers.STOPPED:         # 自己点了「不等了」的，不用再说一遍
                self.toast(t("raise.ai_moved") if answer.ok else answer.text, "neutral" if answer.ok else "warning")
        now = "" if not self.mode.advanced or ai.step() else about if self._asked else "ready"
        if now and ai.around is None and not self._priced:
            self._priced = True                                    # 按钮上先写大约多少钱。看不成的只试这一回，翻到 AI 页会再看
            ai.check()
        price = getattr(ai.around, "price", None)
        cost = price.money if now and price is not None else ""
        if (now, cost, held) != (one.ai, one.cost, one.held):
            one.ai, one.cost, one.held = now, cost, held
            one.redraw()

    def _do_see_nods(self, _arg) -> None:
        """带人去「等你点头的事」。简易的左栏里没有这一页，也直接翻过去，不替人换模式。"""
        block = self._lead("nods", 2)
        if isinstance(block, p_ai.NodPanel):
            block.look_here()

    def _do_see_found(self, _arg) -> None:
        self._see_map()
        self._turn_over()

    def _see_map(self, one=None) -> None:
        page = self.widgets.get("map")
        if page is None:
            return
        self._take_to(page)
        if one is not None:
            mark, today = {"region": one.region, "x": one.x, "y": one.y}, ui_state.day_of(datetime.now(BEIJING))
            gone = getattr(one, "wrong", "") or getattr(one, "over", False) or getattr(one, "day", today) != today          # 每天 4 点换一批，以前的已经没了；标过不在了的也是；看错的本来就没有
            if getattr(one, "maybe", False):
                page.hint_toggle.setChecked(True)               # 问号被他关着的话，跳过去什么都没有
                page._focus_mark(mark, "那只没看清的奇波")
            else:
                page._focus_mark(mark, "") if gone else page._focus_mark(mark)
        else:
            page.focus_today()

    def _do_quit(self, _arg) -> None:
        hunt = self.state.facts.hunt
        if self.state.view.id in ("stopped", "done") and hunt is not None and hunt.tier:       # 那一块写的就是等级没调回去，他点了「知道了」
            self.state.forget_tier(hunt.region)
        self.state.tracker.fold()
        self.state.dismiss()

    def _do_ok_tier(self, region) -> None:
        self.state.forget_tier(region)

    def _do_ok_pad(self, _arg) -> None:
        self.state.ok_pad()

    def _do_ok_still(self, _arg) -> None:
        self.state.ok_still()

    def _do_reconnect(self, seg) -> None:
        """重连后台桌面再接着跑。开始跑图时本来就会先连，要输密码的话在那一页上问。seg 是第几段；去捡蛋的是哪张图；hunt 是反复打奇波，goto 是去一个地方；
        ("daily", 做哪张图, 勾着的几样…) 是从「每天刷新」开始的，照当时的账接着做；开头是 "again" 的是「再跑一遍」「再去看看」；("look", 哪张图…) 是只去看没看清的那几只。"""
        from src.kibo import helpers_alive
        if helpers_alive.KEEPER.failed:                     # 截图助手起过两次没起来，在等人点头：点了这一下就算，和「后台桌面」页上的「再试一次」一样
            helpers_alive.KEEPER.again()
        self._take_to(self.widgets.get("screen"))
        if isinstance(seg, tuple):
            self.do(Press("", {"again": "look_again", "look": "look_rest"}.get(seg[0], "do_daily"), seg[1:]))
            return
        if again := {"hunt": "hunt_again", "goto": "go_again"}.get(seg):
            self.do(Press("", again))
            return
        self.do(Press("", "fetch_eggs" if isinstance(seg, str) else "resume_run", seg) if seg else Press("", "start_run"))

    def _do_force_server(self, then) -> None:
        """他选的服和开着的游戏不是一个，停下来那一块上点了「我知道，就按我选的跑」：记住这一对，接着按那一块的大按钮。没存上的不开始。"""
        pair = game_version.clash()                          # 空的是停下以后他已经去设置里改好了
        if pair and not actions.nod("force_server", ":".join(pair)):
            self.toast(t("set.server_failed"), "warning")
            return
        if pair:
            self.toast(t("toast.forced"))
        self.do(then)

    def _do_restart_admin(self, _arg) -> None:
        if not self._in_hand():
            communicate.restart_admin.emit()

    def _do_watch_on(self, _arg) -> None:
        why = watch.shared().start()
        if words := {"desk": t("state.watch.desk"), "failed": t("state.watch.failed")}.get(why):
            self.toast(words, "warning")

    def _do_watch_off(self, _arg) -> None:
        watch.shared().stop()

    def _do_go_help(self, _arg) -> None:
        self.open_card()

    def _do_start_hunt(self, order, ask: bool = True) -> None:
        """反复打奇波，照单子开始，空的就照上次那一张。和跑图、捡蛋走的是同一条路。单子哪里不对，流程那边写得最清楚，原样写在单子那一页上。"""
        try:
            why = actions.hunt(self.window, ask=ask, **order)
        except ValueError as error:
            why = ""
            self._show_order(str(error))
        if why in ("first", "risk"):                        # 点头、风险勾后来收回了：单子那一页上自己会先问、先让人勾
            self._show_order("", tried=why == "first" and bool(actions.doubt("hunt")))          # 外服先试过一回、还没说做对没有的（「再打一次」、手机上点的都从这里过）：到了那一页马上问
        elif why == "tested":
            self.check_first(lambda: self._do_start_hunt(order, ask=False))
        elif why:
            self._refused(why)

    def _do_hunt_again(self, _arg) -> None:
        """照刚才那张单子再打一次。单子读不出来的，回那一页重新填。单子上写着「照样开始」，进了游戏流程不再问，所以那一页要拦的、要先问的，这里也一样。
        停在「要你帮忙」的就在原地说，不翻走那一页：他还要回来点。"""
        from src.tasks import hunt_hands
        from src.ui.panels import p_hunt
        try:
            order = hunt_hands.read_order()
        except ValueError as error:
            self._show_order(str(error))
            return
        region = order.region
        left = p_hunt.left_of(self._today()[0], region) if order.tiers else frozenset()
        if why := p_hunt.barred(region, self.state.facts, p_hunt.grounds())[0] or p_hunt.closed(self.state.facts) or p_hunt.unfit(order.special == "capture")[0]:
            self.toast(why, "warning") if hunting.on(self.state.facts) else self._show_order(why)
        elif left <= hunting.passed:
            self._do_start_hunt({})
        else:
            self._ask_left(region, left)

    def _do_go_again(self, _arg, ask: bool = True) -> None:
        """再去刚才那一处。要去哪读不出来的，带他回大地图上再点一次。"""
        from src.kibo import goto
        try:
            why = actions.go_to(goto.read_order(), self.window, ask=ask)
        except ValueError:
            self._take_to(self.widgets.get("map"))
            self.toast(t("state.goto.lost"), "warning")
            return
        except OSError:
            self.toast(t("hunt.not_kept"), "warning")
            return
        if why == "tested":
            self.check_first(lambda: self._do_go_again(None, ask=False))
        elif why:
            self._refused(why)

    def _ask_left(self, region: str, left: frozenset) -> None:
        """今天标出来、还没问过他的那几只，和单子那一页问的是同一句。答完从头再看一遍：挂着的时候又标出来一只、把游戏关了，都可能。"""
        def picked(choice: str) -> None:
            if choice == "other":
                hunting.passed.update(left)
                self._do_hunt_again(None)
            elif choice == "ok":
                self._do_see_found(None)
        self._come()
        if self._ask is None:
            self._ask_two(t("hunt.left_title"), t("hunt.left", map=place_text.MAPS[region], n=len(left)), t("hunt.left_go"), t("hunt.left_no"), picked)

    def _show_order(self, why: str, tried: bool = False) -> None:
        """带人回单子那一页，写明为什么没开始。还停在「要你帮忙」的先翻篇，不然那一页摆着的是那三步，不是单子。"""
        if hunting.on(self.state.facts):
            self.state.tracker.fold()
            self.state.dismiss()
        if (block := self._lead("hunt", 1)) is not None:
            block.refuse(why)
            if tried:
                block.ask_right()

    def _do_answer_hunt(self, picked) -> None:
        """反复打奇波的停下来问的话。picked 是 (哪一问, 选了哪一项)。"""
        if actions.answer_hunt(*picked):
            self._game_up()
        else:
            self.toast(t("state.hunt.ask_gone"), "warning")

    def _do_pack(self, pictures) -> None:
        """打包发给作者。和「遇到问题」那一块用同一份 pack：先抹掉私人信息，只存进「下载」并打开它，不替人发出去。"""
        from src.ui.panels.p_help import pack, report, version
        words, page = report(self.state.facts, self.state.view, version()), self.bench.current          # 首页写着什么，照点的这一刻

        def got(packed):
            self.toast(t("help.pack_failed"), "danger") if packed is None else self._packed(packed, words, page)
        if self._later("pack", lambda: pack(pictures is True), got):
            self.toast(t("toast.packing"))

    # 发现、上一趟、每趟结果
    def _find_of(self, id):
        return next((one for one in (*self._today()[0], *(self._joined[2] or ())) if one.id == id), None)

    def _do_pick_find(self, id) -> None:
        self._find = id

    def _do_see_find(self, id) -> None:
        """地图跳到这一只。点过的就不再挂「新」。"""
        if (one := self._find_of(id)) is not None:
            self._find = id
            self._see_map(one)
            if any(found.id == id for found in self.state.facts.fresh):
                self.state.ok_found((id,))

    def _do_wrong_find(self, id) -> None:
        self._after_mark(MapService.instance().kibo_marks.delete(id), "found.wrong_done")

    def _do_back_find(self, id) -> None:
        self._after_mark(MapService.instance().kibo_marks.restore(id), "found.back_done")

    def _do_caught_find(self, id) -> None:
        self._after_mark(MapService.instance().kibo_marks.say(id, "caught"), "found.caught_done")

    def _do_away_find(self, id) -> None:
        self._after_mark(MapService.instance().kibo_marks.say(id, "away"), "found.away_done")

    def _do_here_find(self, id) -> None:
        self._after_mark(MapService.instance().kibo_marks.say(id, ""), "found.here_done")

    def _after_mark(self, done: bool, words: str) -> None:
        self.toast(t(words if done else "found.gone_today"), "neutral" if done else "warning")
        self._note_wrong()
        self._redraw_map()

    def _redraw_map(self) -> None:
        if (page := self.widgets.get("map")) is not None:
            page._refresh_marks()
            page.canvas.update()

    def _do_see_doubted(self, _arg) -> None:
        from src.ui.swept_layer import show_doubted
        self._come()
        name_all(show_doubted(self.window, MapService.instance().kibo_marks, lambda: (self._redraw_map(), self.refresh())))

    def _do_see_likely(self, maps) -> None:
        """没看清的那几只，一下看一只。和地图上「可能还有」那颗按钮是同一条路。"""
        if (page := self.widgets.get("map")) is not None:
            self._take_to(page)
            store = MapService.instance().kibo_marks if maps else None            # 只跑了一张图的，带他看那一张上的
            page._next_hint(region=next((region for region in maps or () if store.likely(region)), None))

    def _do_see_last(self, _arg) -> None:
        """上一趟细看：进阶翻到「每趟结果」点开它，简易没有那一块，去看发现了哪几只。"""
        run = self.state.index.last()
        self._run = run.id if run is not None and self.mode.advanced else ""
        self._lead("runs" if self.mode.advanced else "history", 1)

    def _do_pick_run(self, id) -> None:
        self._run = id

    def _do_open_run(self, id) -> None:
        from ok.util.explorer import open_explorer_folder
        folder = Path(run_recorder.ROOT).resolve() / id
        if id and folder.is_dir():
            open_explorer_folder(folder)

    def _may_clean(self) -> bool:
        """跑着的时候不清：一下删几万个文件，游戏会卡。"""
        if self.now.stop:
            self.toast(t("found_adv.disk_running"), "warning")
        return not self.now.stop

    def _do_clean_ask(self, _arg) -> None:
        if self._may_clean() and self._disk is not None:
            self._asking = self._disk.old

    def _do_clean_no(self, _arg) -> None:
        self._asking = ()

    def _do_clean_yes(self, asked) -> None:
        if self._may_clean():
            self._clean(asked)

    def _do_clean_always(self, yes) -> None:
        """以后只留最近 5 趟，好不好。答案记下来，不再问。"""
        self.notes.pop("clean", None)
        self.prefs.put(clean=yes is True)
        if yes and self._disk is not None and self._disk.old and not self.now.stop:
            self._clean(self._disk.old)

    def _do_see_place(self, one) -> None:
        """提醒条上的「在地图上看」：看哪只收哪只，还有别的，下一拍接着说。"""
        self._see_map(one)
        self.state.ok_found((one.id,))

    def _do_ok_found(self, ids) -> None:
        self.state.ok_found(ids)

    def _do_cut_owner(self, _arg) -> None:
        executor = self.window.executor
        if executor.exclusive_owner is not None:
            executor.release_exclusive(executor.exclusive_owner)

    # 「说一声」那几条的
    def _do_ok_note(self, key) -> None:
        self.notes.pop(key, None)
        if key == "data":
            self.prefs.put(seen={**self._seen(), key: self._data_kept(self.game_data)})

    def _do_mode(self, name) -> None:
        self.notes.pop("hello", None)
        self.mode.choose(name)

    def _do_old_look(self, _arg) -> None:
        self.notes.pop("hello", None)
        self.use_old_look()

    def _do_see_away(self, _arg) -> None:
        self.notes.pop("away", None)
        self._see_map()

    def _do_update(self, version) -> None:
        if self.now.stop:
            self.toast(t("start.where_busy"), "warning")
            return
        if launcher_version.reopen_first():                 # 设置里的「去更新」也走这里
            self.on_update(version)
            return
        self.notes.pop("update", None)
        self._watched = watch.shared().state().on
        self._last_save()                                   # 启动器是直接结束软件的，不会等我们收拾
        self.window._update_to_version(version)
        if getattr(getattr(self.window.about_tab, "update_card", None), "_busy", False) is not True:         # 没开始换，也就不会来说换完了
            self._updated((False, None))

    def _do_ask_update(self, version) -> None:
        """设置里的「去更新」，从图标打开的头一下：先说清楚软件会关掉，提醒条上那一颗才换。"""
        self.on_update(version)

    def _updated(self, result) -> None:
        """没换成的，刚才为了存盘停下的「帮我盯着」接着盯。"""
        again, self._watched = self._watched and not result[0], False
        if again:
            watch.shared().start()

    # ---- 换模式、调整、恢复 ----
    def _mode_changed(self, name: str) -> None:
        """两边都有的小窗原地不动；简易里没有的先收起来，换回来原样摆出来。"""
        away = 0
        self.pages.sync()
        if self.mode.advanced:
            self.host.restore()
        else:
            away = self.host.put_away()
            gone = [key for key, page in self.bench.pages.items() if "simple" not in page.modes]
            if self.bench.current in gone:
                self.go(next(key for key in self.bench.pages if key not in gone))
            self.show_nav()
        self.host.relay()                                   # 两种模式各有各的摆法；发现页上还有两块是进阶才有的
        self.host.history.forget()                          # 那边做的，在这边退看不出退了什么
        for key in ("to_adv", "to_simple"):
            self.notes.pop(key, None)                       # 来回点几下，只留最后一句
        words = t("mode.put_away", n=away) if away else ""
        key, other, back = ("to_adv", "simple", t("mode.back_simple")) if self.mode.advanced else ("to_simple", "advanced", t("mode.back_adv"))
        if self._seen().get(key) is not True:
            self.note(key, t(f"mode.{key}"), words, Press(back, "mode", other, "plain"), once=True)
        elif words:
            self.toast(words)
        self._ai_moved()
        self.refresh()

    def _lock(self) -> None:
        self.host.set_unlocked(False)

    def reset(self, main: bool = False, page: str = "") -> None:
        """界面恢复默认样子：小窗全放回去，摆法和小窗位置都忘掉。page：只恢复这一页。main：连主窗口也挪回主屏正中，窗口都找不着时用，
        这时不先问，问了也看不见。只动现在这种模式的。跑图设置、发现记录、同意过的事、正在跑的任务都不动。能撤销。"""
        count = self.host.history.count
        self.host.reset(page)
        changed = self.host.history.count != count
        if main:
            area = QGuiApplication.primaryScreen().availableGeometry()
            size = QSize(1200, 800).boundedTo(area.size())
            self.window.setWindowState(Qt.WindowState.WindowNoState)
            self.window.setGeometry(QRect(area.center() - QPoint(size.width() // 2, size.height() // 2), size))
            self.open_main()
        if changed or main:
            self.edit.tell(f"{t('edit.reset_done')}。" + (t("edit.reset_note") if main else ""), undo=changed)
        else:                                               # 什么都没变，旁边再摆个「撤销」，点下去退的是别的一步
            self.edit.tell(t("edit.reset_same"))

    def _do_reset_look(self, _arg) -> None:
        self.notes.pop("as_left", None)
        self.reset()

    def use_old_look(self) -> None:
        """用回旧界面，下次打开生效。从右下角点的时候主窗口可能藏着，那就从图标上弹一句。"""
        if self.window.isVisible() and not self.window.isMinimized():
            self.mode.change_look(True)
        elif self.prefs.choose_old(True):
            self.window.tray.showMessage(t("set.old_ui"), t("set.old_ui_note"))

    # ---- 点叉、退出 ----
    def eventFilter(self, watched, event) -> bool:
        if watched is self.window:
            if event.type() == QEvent.Type.Resize:
                self._fit()
            elif event.type() == QEvent.Type.Show:
                self._page_changed()                        # 收到右下角的时候没有喂，亮出来马上喂，别先露一眼旧的
                self.toasts.layout()                        # 收着的时候弹的，这时才有地方放
            elif event.type() == QEvent.Type.Close and self._hold_close():
                event.ignore()
                return True
        return False

    def _hold_close(self) -> bool:
        """点叉、从任务栏关窗口：自己来办的返回真。放过去的话框架当场就关，前进键可能还按着，世界等级也没调回来。"""
        if self.window.exit_event.is_set() or self._chain_yields():
            return False
        if self._chain_holds(quits=self.window.basic_global_config.get(TO_TRAY) is not True):
            pass                                            # 挂机单子还没做完，它自己来问
        elif self._ask is not None:
            self._unfold()                                  # 正问着他。窗口缩在任务栏上的，放出来才看得见
        elif self._leaving:
            self.toast(t("set.leaving"))                    # 在等它停好，好了自己会退
        elif self._must_ask():
            QTimer.singleShot(0, self, self._ask_close)
        elif (self._tier() or self.now.stopping) and self.window.basic_global_config.get(TO_TRAY) is not True:
            QTimer.singleShot(0, self, self.quit)           # 平时点叉就退的，这时候和右下角的「退出」一样：停好了再走，等级没调回去的先问一句
        else:
            if self.window.basic_global_config.get(TO_TRAY) is True:
                self._still_there()                         # 框架接着就把窗口收起来
            return False
        return True

    def _still_there(self) -> None:
        """缩到右下角了，说一声：不说的话，他以为软件、后台的游戏都关了。后台没开着游戏的，打开一次软件只说一回。"""
        facts, self._from_notice = self.state.facts, None
        back = facts is not None and facts.where == "back" and facts.link == "on"
        if self._said_still and not back:
            return
        self._said_still = True
        if (manager := getattr(self.window, "notification_manager", None)) is not None:
            manager.notify_system(t("notify.title"), t("tray.still_game" if back else "tray.still"), False, True)

    def _must_ask(self) -> bool:
        """第一次点叉问一次，记住。正在跑图时一律先问。正在退出的不拦。"""
        if self._leaving or self.window.exit_event.is_set():
            return False
        return self.now.stop or not (self._seen().get("close_ask") is True or self.window.basic_global_config.get(TO_TRAY) is True)

    def _ask_close(self) -> None:
        if self._ask is not None:
            return
        running, late = self.now.stop, bool(self.now.halt)            # late：已经在收尾了，留着它也不会接着打
        busy = "set.close_run" if self._flying() else "set.close_late" if late else "set.close_hunt" if self._hunting() else "set.close_busy"
        self._unfold()                                      # 从任务栏上关的，问题得看得见
        note = t("set_adv.close_note" if self.mode.advanced else "set.close_note") if not running else ""
        if running and self._hunting() and self._tier() and not late:
            note = t("set.close_hunt_note")
        self._ask = ask = Dialog(self.window, t(busy if running else "set.close_ask"), note,
                                 ok_text=t(f"{busy}_stay" if running else "set.close_tray"), cancel_text=t("set.close_not"))
        ask.add_button("quit", t("set.close_late_quit" if late else "set.close_run_stop" if running else "set.close_quit"))
        name_all(ask)
        ask.accepted.connect(lambda: self._closed("tray", running))
        ask.rejected.connect(lambda: self._closed(ask.choice, running))
        self.on_top(True)
        ask.open()

    def _closed(self, choice: str, running: bool) -> None:
        ask, self._ask = self._ask, None
        ask.deleteLater()
        self.on_top(False)
        if choice not in ("tray", "quit"):
            return
        if not running:                                     # 跑图时问的只管这一次，平时点叉怎样另外记
            self.prefs.put(seen={**self._seen(), "close_ask": True})
            self.window.basic_global_config[TO_TRAY] = choice == "tray"
        if choice == "tray":
            self.window.hide()
            self._still_there()
        else:
            self.quit()

    def ask_quit(self) -> None:
        """右下角图标上的「退出」：点了就退，正在跑的才先问一次。有话在等他答的、已经在等它停好的，亮出来就行，不再问一遍。"""
        if self._chain_holds(quits=True):
            return
        if self.now.halt and self._ask is None and not self._leaving:
            self.quit()                                     # 已经在收尾了，不用问停不停，收完就退
        if self._ask is not None or self._leaving:
            self.open_main()
            if self._ask is None:
                self.toast(t("set.leaving"))
        elif self.now.stop:
            self.open_main()                                # 收在右下角的，问题得看得见
            self._ask_close()
        else:
            self.quit()

    def quit(self) -> None:
        """退出软件。在跑的先停下，等它松开按键才走，最多等几秒。直接走的话，前进键可能一直按着。"""
        self._leaving = time.monotonic() + (LEAVE_HUNT_S if self._hunting() else LEAVE_S)
        if self.now.stop:
            actions.press_stop()                            # 反复打奇波已经在收尾的不再叫：再叫一次就是马上放手，世界等级调不回去
            if actions.closing_hunt():
                self._game_up()                             # 「停下并退出」也是他点的停止。不切过去的话，要干等到最多两分钟，等级还是没调回去
            self.state.tick()
            self.refresh()
        self._keep_chain()                                  # 他停下、退出了，单子也到此为止：先说一声，别等退到一半才说
        self._leave(clicked=True)

    def _leave(self, clicked: bool = False) -> None:
        """停好了就退。clicked 是他刚刚点的；不是的话，他多半在做别的，有话要问也不能抢到最前面来。"""
        going, tier = self.now.stop or self.now.stopping, self._tier()
        if self._ask is not None:
            if self._low is not None and not (going or tier):          # 问着的时候它自己调回去了，没什么好问的了
                self._low("other")
        elif going and time.monotonic() < self._leaving:
            return
        elif tier:                                          # 说好了先调回去再退。没调成就得让他知道，不能一声不吭关掉
            self._ask_low(tier, clicked or self.window.isActiveWindow())
        else:
            self.window.tray_quit()

    def _ask_low(self, tier: str, here: bool) -> None:
        if here:
            self.open_main()
        else:
            self.on_notice(t("set.quit_low", tier=tier))    # 问的那句就开在主窗口里，点了通知、点了右下角的图标都看得到

        def picked(choice: str) -> None:
            self._leaving = None
            if choice == "other":
                self.window.tray_quit()
        self._low = self._ask_two(t("set.quit_low", tier=tier), t("set.quit_low_note"), t("set.close_not"), t("set.close_quit"), picked, here)

    def _ask_two(self, title: str, note: str, safe: str, other: str, picked, here: bool = True):
        """在主窗口里问一句，两个按钮。焦点在 safe 上，按回车不会误点。picked(点了哪个)：ok 是 safe，other，按 Esc 是 cancel。返回的那个能替他收掉这一句。"""
        self._ask = ask = _Two(self.window, title, note, ok_text=safe)
        ask.set_cancel_visible(False)
        for button in (ask.ok_button, ask.add_button("other", other)):
            button.setAutoDefault(True)                     # 键盘走到哪一个，按回车就是哪一个。框架的按钮自己不理回车，会当成点了「好」
        name_all(ask)

        def done(choice: str) -> None:
            self._ask = self._low = None
            ask.deleteLater()
            self.on_top(False)
            picked(choice)
        for signal in (ask.accepted, ask.rejected):
            signal.connect(lambda: done(ask.choice))
        self.on_top(here)
        ask.open()
        return done


class _Two(Dialog):
    """没有「取消」的那种问话。框架的弹窗藏了取消键以后，把 Esc 当成点了「好」；这里 Esc 就是什么都不做。"""

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
        else:
            super().keyPressEvent(event)


PARTS = ("title_bar", "body", "navigation", "stack", "content_layer", "run_bar", "_pages", "tray", "about_tab", "setting_tab")


def install(window) -> Shell | None:
    """穿上新外壳。装不上就全部还原，返回 None。"""
    if not all(hasattr(window, name) for name in PARTS):
        return None
    shell = Shell(window, window._kibo_mode)
    try:
        shell.build()
    except Exception as error:
        logger.error("新外壳没装上，已经还原，这次先用旧界面", error)
        shell.unbuild()
        shell.deleteLater()
        return None
    return shell
