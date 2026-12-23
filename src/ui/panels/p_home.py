"""首页的四块：开始跑图、今天的发现、上一趟、帮我盯着。

全照外壳喂的 Feed 画。「开始跑图」说什么、按钮写什么，都是 ui_state.View 里的那一份，和状态条、小窗是同一句；这里只决定怎么摆。
按了什么发给外壳，这里不开始、不停止，也绝不替人打勾。
"""
from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import (QCheckBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget)
from ok.ui.qt.kit.feedback import Pill
from ok.ui.qt.kit.layout import FlowLayout
from ok.ui.qt.kit.switch import Switch
from ok.ui.qt.kit.tabs import TabStrip

from src.kibo.place_text import MAPS
from src.kibo.plain_words import HELP
from src.ui import look
from src.ui.actions import Settled
from src.ui.floating import _OneLine, glyph
from src.ui.panels import Body, Button, Feed, Link, Text, repolish
from src.ui.panels.p_auto import Changes
from src.ui.panels.p_found import find_list, ROWS, run_maps, run_minutes
from src.ui.texts import t
from src.ui.ui_state import Button as Press, blind, new_words

BASICS = ("ready", "resume", "stopped", "done", "chored")       # 这几种样子下面摆「跑哪张图」那三样：接下来就要点开始了
PLANNED = ("ready", "resume")                                   # 这两种的小字写着「这次跑……」，改过进阶设置的接着写有几项
CALM = ("help", "waits", "found_stop", "watch", "stopped", "done", "chored")       # 这几种不挂「会动鼠标键盘」：现在没在动
SMALL_W, SMALL_H = 408, 300                                     # 拿出去缩到比这小，就换成跑图小条。台面上最窄 420，那一栏要滚时让出 12 给滚动条，还得是完整的样子
NARROW_W, SHORT_H = 460, 440                                    # 这一块窄于、矮于这么多，大标题、大按钮小一号


class BigButton(Button):
    """大按钮。字太长就小一号，直到放得下；最小的那号也放不下，就向旁边那个多要点地方，不切字。「停止　F9」拆成字和键名。"""
    SIZES, EDGE = (26, 22, 20, 18, 16), 14

    def __init__(self, tall: int = look.BIG_BUTTON, sizes=SIZES):
        super().__init__(variant="primary")
        self.sizes, self.press = sizes, None
        self.setFixedHeight(tall)
        if tall > look.BIG_BUTTON_MINI:
            self.setProperty("big", True)                       # 「F9」跟着大一号
            self._hint_label.setFixedHeight(28)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def show_press(self, press: Press) -> None:
        self.press = press
        word, _, key = press.text.partition("　")
        self.setText(word)
        self.set_hint(key)
        self.name_it(press.text)
        self.setEnabled(press.on)
        name, variant = "stopNow" if press.tone == "stop" else "bigGo", "secondary" if press.tone == "plain" else "primary"
        if (name, variant) != (self.objectName(), self.variant):
            self.setObjectName(name)
            self.set_variant(variant)
            repolish(self, self._text_label, self._hint_label)                    # 「开始」变成「停止」只换了名字，不叫一声还是蓝的
        self._fit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        more = 2 * self.EDGE + (self._hint_label.sizeHint().width() + 8 if self.hint() else 0)
        font = self._text_label.font()
        font.setBold(True)

        def wide(size: int) -> int:
            font.setPixelSize(size)
            return QFontMetrics(font).horizontalAdvance(self.text()) + more
        least = max(80, wide(self.sizes[-1]))
        if least != self.minimumWidth():
            self.setMinimumWidth(least)
        size = next((size for size in self.sizes if wide(size) <= self.width()), self.sizes[-1])
        rule = f"font-size:{size}px; font-weight:700;"
        if self._text_label.styleSheet() != rule:
            self._text_label.setStyleSheet(rule)


class Choice(QPushButton):
    """一个大选项：名字，下面一句说明。选中的框是主色，右上角打勾，不只靠颜色分。挂着牌子（推荐）的那项也用主色。"""

    def __init__(self, name: str = "", note: str = "", tag: str = "", left: bool = False):
        super().__init__()
        self.setObjectName("choice")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(True)                               # 回车也能点
        self.setCheckable(not left)
        self.setSizePolicy(QSizePolicy.Policy.Ignored if not left else QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.name, self.note = Text(name, "line" if left else "body", wrap=False), Text(note, "small" if left else "note", "text2")
        self.name.setObjectName("choiceName")
        self.tick = QLabel(self)
        self.tick.setFixedSize(14, 14)
        self.tick.hide()
        column = QVBoxLayout(self)
        column.setContentsMargins(*((14, 9, 14, 10) if left else (6, 8, 6, 9)))
        column.setSpacing(1)
        top = QHBoxLayout()
        top.setSpacing(8)
        for label in (self.name, self.note, self.tick):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        if left:
            top.addWidget(self.name)
            if tag:
                pill = Pill(tag, "success")
                pill.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                top.addWidget(pill)
            top.addStretch(1)
        else:
            for label in (self.name, self.note):
                label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            top.addWidget(self.name, 1)
        column.addLayout(top)
        column.addWidget(self.note)
        if left and not note:                                   # 只有名字的（反复打奇波停下来问的），不留一行空的，字才在正中
            self.note.hide()
            self.setMinimumHeight(46)
        self.setAccessibleName(f"{name}。{note}" if note else name)
        self._light(bool(tag))

    def _light(self, on: bool) -> None:
        if self.property("lit") != on:
            self.setProperty("lit", on)
            self.name.setProperty("lit", on)
            repolish(self, self.name)

    def show_choice(self, name: str, note: str, picked: bool) -> None:
        self.name.setText(name)
        self.note.setText(note)
        self.setAccessibleName(f"{name}，{note}")
        self.setChecked(picked)
        self._light(picked)
        self.tick.setVisible(picked)
        if picked:
            self.tick.setPixmap(glyph_of("check", "accent_text", 14, self.devicePixelRatioF()))

    def sizeHint(self) -> QSize:
        hint = self.layout().sizeHint()
        return QSize(hint.width(), self.layout().heightForWidth(self.width()) if self.layout().hasHeightForWidth() else hint.height())

    def minimumSizeHint(self) -> QSize:
        return QSize(60, self.sizeHint().height())

    def hasHeightForWidth(self) -> bool:
        return self.layout().hasHeightForWidth()

    def heightForWidth(self, width: int) -> int:
        return self.layout().heightForWidth(width)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.tick.setGeometry(self.width() - 22, 8, 14, 14)


def glyph_of(name: str, ink: str, side: int, ratio: float):
    """框架自带的图标和自己画的，都按这么大给一张图。"""
    if name in look.ICONS:
        icon = glyph(name, look.color(ink))
    else:
        from ok.ui.qt.kit.icons import icon as kit_icon
        icon = kit_icon(name, QColor(look.color(ink)), 2.2)
    return icon.pixmap(QSize(side, side), ratio)


class Count(QLabel):
    """步骤前面那个圈着的数字。"""

    def __init__(self, number: str):
        super().__init__(number)
        self.setObjectName("count")
        self.setFixedSize(22, 22)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)


class Tick(QWidget):
    """打勾的一项。没做好的是空心圈，不只靠颜色分。"""

    def __init__(self):
        super().__init__()
        self.mark, self.text = QLabel(), Text(face="small", wrap=False)
        self.mark.setFixedSize(16, 16)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(5)
        row.addWidget(self.mark)
        row.addWidget(self.text)

    def show_tick(self, ok: bool, words: str) -> None:
        self.text.setText(words)
        self.text.dress(ink="good" if ok else "text2")
        self.mark.setPixmap(glyph_of("check", "good", 15, self.devicePixelRatioF()) if ok else _ring(self.devicePixelRatioF()))
        self.setAccessibleName(words)


def _ring(ratio: float):
    from src.ui.panels.tray import mark
    pixmap = mark("ring", look.color("text3"), round(15 * ratio))
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


class Bar(QWidget):
    """进度条。不做流光，后台跑图时省着用。"""

    def __init__(self, tall: int = 16):
        super().__init__()
        self.setFixedHeight(tall)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.value = 0

    def show_value(self, value: int) -> None:
        if value != self.value:
            self.value = value
            self.update()

    def paintEvent(self, _event) -> None:
        painter, round_ = QPainter(self), self.height() / 2
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(look.color("line")))
        painter.drawRoundedRect(QRectF(self.rect()), round_, round_)
        if self.value:
            painter.setBrush(QColor(look.color("accent")))
            painter.drawRoundedRect(QRectF(0, 0, max(self.height(), self.width() * self.value / 100), self.height()), round_, round_)


def _card(name: str = "card") -> tuple:
    card = QFrame()
    card.setObjectName(name)
    box = QVBoxLayout(card)
    box.setContentsMargins(16, 9, 14, 9)
    box.setSpacing(6)
    return card, box


class StartPanel(Body):
    """开始跑图：现在该做什么，一个大按钮。样子没变就只换字，控件一直是那几个；正按着的按钮要是被换掉，那一下就白点了。"""

    def __init__(self):
        super().__init__()
        self.view, self.facts, self.settled = None, None, Settled()
        self.opened = ""                                        # 点开了哪一张：要帮忙时的 others、pack，改过哪几项的 changes
        self.changed, self.can_undo = (), False
        self.full, self.mini = QWidget(self), QWidget(self)
        self._make_full()
        self._make_mini()
        self.paint_style()

    # ---- 造 ----
    def _make_full(self) -> None:
        self.handle = self.title = Text(face="title", wrap=True)          # handle：平时不画小标题，锁着时按住大标题去拖，也会说一句为什么拖不动
        self.title.setObjectName("bigTitle")
        self.pill = Pill(t("label.move"), "warning")
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self.title, 1)
        head.addWidget(self.pill, 0, Qt.AlignmentFlag.AlignTop)
        head.addSpacing(30)                                     # 右上角是「拿出去」
        self.line, self.lead = Text(face="body", ink="text2"), Text(face="line")
        self.ticks_row = QWidget()
        self.ticks_flow = FlowLayout(self.ticks_row, spacing=14)
        self.ticks = []
        self.pick_window = Link(t("start.pick_window"))
        self.pick_window.clicked.connect(lambda: self.ask(Press("", "pick_where")))
        self.options = QWidget()
        self.options_box = QVBoxLayout(self.options)
        self.options_box.setContentsMargins(0, 0, 0, 0)
        self.options_box.setSpacing(look.ROW_GAP)
        self.option_buttons, self.offered, self.offer = [], (), Settled()
        self._make_game_cards()
        self._make_risk_card()
        self._make_help()
        self._make_numbers()
        self._make_basics()
        self._make_diff()
        middle = QWidget()
        middle.setObjectName("scrollContents")
        self.middle = column = QVBoxLayout(middle)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(look.START_ROW_GAP)
        for widget in (self.line, self.lead, self.ticks_row, self.options, self.game_one, self.game_two, self.risk, self.steps, self.month, self.kept,
                       self.others, self.pack, self.progress, self.cells, self.note, self.recent, self.changes, self.basics):
            column.addWidget(widget)
        column.addStretch(1)
        self.area = QScrollArea()                               # 字放大了、窗口很矮时，中间自己滚，大按钮一直在
        self.area.setWidgetResizable(True)
        self.area.setFrameShape(QFrame.Shape.NoFrame)
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.area.setWidget(middle)
        self.go, self.second = BigButton(), BigButton(sizes=(18, 16, 15, 14, 13))
        for button in (self.go, self.second):
            button.clicked.connect(lambda _=False, button=button: self._press(button))
        self.go_row = QHBoxLayout()
        self.go_row.setSpacing(10)
        self.go_row.addWidget(self.go, 3)
        self.go_row.addWidget(self.second, 1)
        self.small = Text(face="small", ink="text2")
        self.foot = QWidget()
        foot = QHBoxLayout(self.foot)
        foot.setContentsMargins(0, 0, 0, 0)
        self.other_link, self.pack_link = Link(t("help.other")), Link(t("help.pack"))
        self.other_link.clicked.connect(lambda: self._open("others"))
        self.pack_link.clicked.connect(lambda: self._open("pack"))
        foot.addWidget(self.other_link)
        foot.addStretch(1)
        foot.addWidget(self.pack_link)
        box = QVBoxLayout(self.full)
        left, top, right, bottom = look.START_PAD
        box.setContentsMargins(left, top, right, bottom)
        box.setSpacing(look.START_ROW_GAP)
        box.addLayout(head)
        box.addWidget(self.area, 1)
        box.addLayout(self.go_row)
        box.addWidget(self.small)
        box.addWidget(self.diff)
        box.addWidget(self.foot)

    def _make_game_cards(self) -> None:
        self.game_one, one = _card()
        one.setSpacing(3)
        one.addWidget(Text(t("first.game_one"), "panel"))
        self.game_ticks = [Tick() for _ in range(4)]
        for tick in self.game_ticks:
            one.addWidget(tick)
        self.game_two, two = _card()
        two.setSpacing(3)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.game_go = Button(size="small")
        self.game_go.clicked.connect(lambda: self.ask(self.view.go))
        row.addWidget(Text(t("first.game_two"), "panel", wrap=False), 1)
        row.addWidget(self.game_go)
        two.addLayout(row)
        two.addWidget(Text(t("first.game_two_note"), "small", "text2"))

    def _make_risk_card(self) -> None:
        self.risk, box = _card("riskCard")
        box.setSpacing(8)
        self.agree = QCheckBox(t("first.risk_box"))
        self.agree.setObjectName("agree")
        self.agree.setCursor(Qt.CursorShape.PointingHandCursor)
        self.agree.clicked.connect(lambda on: self.ask(Press("", "set_risk", bool(on))))       # 只有人亲手点才发，喂进来的不发
        self.more, self.whole_story = Link(t("first.risk_more")), Text(t("first.risk_full"), "small", "text2")
        self.more.clicked.connect(self._tell_all)
        row = QHBoxLayout()
        row.addWidget(self.agree)
        row.addStretch(1)
        row.addWidget(self.more)
        box.addWidget(Text(t("first.risk_text"), "line"))
        box.addLayout(row)
        box.addWidget(self.whole_story)
        self.whole_story.hide()

    def _make_help(self) -> None:
        self.steps, box = _card()
        box.setSpacing(look.ROW_GAP)
        self.step_rows = []
        for number in "123":
            holder = QWidget()
            row = QHBoxLayout(holder)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(10)
            count, words, go = Count(number), Text(face="step"), Button(size="small")
            go.clicked.connect(lambda _=False, i=len(self.step_rows): self.ask(self.view.steps[i].go))
            row.addWidget(count)
            row.addWidget(words, 1)
            row.addWidget(go)
            box.addWidget(holder)
            self.step_rows.append((holder, words, go))
        self.month = QCheckBox(t("help.card_auto"))
        self.month.clicked.connect(lambda on: self.ask(Press("", "set_month", bool(on))))
        self.kept = Text(face="small", ink="text2")
        self.others, box = _card()
        box.addWidget(Text(t("help.other_title"), "panel"))
        box.addWidget(Text(t("help.other_line"), "small", "text2"))
        names = QWidget()
        flow = FlowLayout(names, spacing=8)
        self.case_buttons = {}
        for case in HELP:
            button = self.case_buttons[case] = Button(t(f"case.{case}.short"), size="small")
            button.clicked.connect(lambda _=False, case=case: self._pick_case(case))
            flow.addWidget(button)
        box.addWidget(names)
        back = Link(t("help.other_back"))
        back.clicked.connect(lambda: self._open(""))
        box.addWidget(back)
        self.pack, box = _card()
        box.addWidget(Text(t("help.pack_ask"), "panel"))
        box.addWidget(Text(t("help.pack_ask_note"), "small", "text2"))
        row = QHBoxLayout()
        row.setSpacing(8)
        for key, variant, answer in (("no", "primary", False), ("yes", "secondary", True), ("back", "subtle", None)):
            button = Button(t(f"help.pack_{key}"), size="small", variant=variant)
            button.clicked.connect(lambda _=False, answer=answer: self._pack(answer))
            row.addWidget(button)
        row.addStretch(1)
        box.addLayout(row)

    def _make_numbers(self) -> None:
        self.progress = QWidget()
        row = QHBoxLayout(self.progress)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(16)
        self.percent, self.bar = Text(face="percent", ink="accent_text", wrap=False), Bar()
        row.addWidget(self.percent)
        row.addWidget(self.bar, 1)
        self.cells = QWidget()
        grid = QGridLayout(self.cells)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(0)
        self.numbers = []
        for column in range(4):
            value, note = Text(face="number", wrap=True), Text(face="note", ink="text2")
            grid.addWidget(value, 0, column, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(note, 1, column, Qt.AlignmentFlag.AlignTop)
            grid.setColumnStretch(column, 1)
            self.numbers.append((value, note))
        self.note, self.recent = Text(), Text(face="small", ink="text2")

    def _make_basics(self) -> None:
        self.basics = QWidget()
        box = QVBoxLayout(self.basics)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(look.START_ROW_GAP)
        box.addWidget(Text(t("start.map_title"), "panel"))
        maps = QHBoxLayout()
        maps.setSpacing(10)
        self.maps = [Choice() for _ in range(3)]
        for button in self.maps:
            button.clicked.connect(lambda _=False, button=button: self.ask(Press("", "pick_map", button.value)))
            maps.addWidget(button, 1)
        box.addLayout(maps)
        self.found, found = self._pair("start.found_title", (("go", "start.found_go"), ("stop", "start.found_stop")), "set_found")
        self.where, self.where_row = self._pair("start.where_title", (("back", "start.where_back"), ("desk", "start.where_desk")), "set_where")
        for row in (found, self.where_row):
            box.addWidget(row)

    def _make_diff(self) -> None:
        """自动跑图的设置改过的，写着有几项和默认不一样。不用去进阶里找，这里就看得到、改得回。"""
        self.changes = Changes(self._put_back)
        self.changes.closed.connect(lambda: (self._open(""), self.see.setFocus()))
        self.told = Text(face="small", ink="text2", wrap=False)
        self.see, self.reset, self.undo = Link(t("start.plan_see")), Link(t("start.plan_reset")), Link(t("edit.undo"))
        self.see.clicked.connect(lambda: (self._open("changes"), self.changes.no.setFocus()))
        self.reset.clicked.connect(lambda: self._put_back([one.control for one in self.changed]))
        self.undo.clicked.connect(lambda: self.ask(Press("", "undo_plan")))
        self.diff = QWidget()
        row = QHBoxLayout(self.diff)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        for widget in (self.told, self.see, self.reset, self.undo):
            row.addWidget(widget)
        row.addStretch(1)

    def _put_back(self, controls) -> None:
        self.ask(Press("", "reset_plan", tuple(controls)))

    def _pair(self, title: str, options, do: str) -> tuple:
        """一行：左边是问题，右边二选一。"""
        strip = TabStrip("pill")
        for key, name in options:
            strip.add_tab(key, t(name)).setAccessibleName(f"{t(title)}：{t(name)}")
        strip.current_changed.connect(lambda key: self.ask(Press("", do, key)))
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(Text(t(title), "panel", wrap=False))
        row.addStretch(1)
        row.addWidget(strip)
        return strip, holder

    def _make_mini(self) -> None:
        """跑图小条：拿出去缩小以后，只留跑到哪、还要多久、停止。"""
        self.mini_say = Text(face="step")
        self.mini_percent, self.mini_bar, self.mini_line = Text(face="number", ink="accent_text", wrap=False), Bar(10), _OneLine()
        self.mini_row = QWidget()
        row = QHBoxLayout(self.mini_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        row.addWidget(self.mini_percent)
        row.addWidget(self.mini_bar, 1)
        self.mini_go = BigButton(look.BIG_BUTTON_MINI, (18, 16, 14, 13))
        self.mini_go.clicked.connect(lambda: self._press(self.mini_go))
        self.mini_more = Link(t("start.mini_more"))
        self.mini_more.clicked.connect(lambda: self.ask(Press("", "enlarge", self)))
        box = QVBoxLayout(self.mini)
        box.setContentsMargins(14, 10, 14, 12)
        box.setSpacing(8)
        for widget in (self.mini_say, self.mini_row, self.mini_line, self.mini_more):
            box.addWidget(widget)
        box.addStretch(1)
        box.addWidget(self.mini_go)

    def css(self) -> str:
        return f"""
            QFrame#card, QFrame#riskCard {{background:{look.color('soft')}; border:1px solid {look.color('line')}; border-radius:{look.RADIUS['card']}px;}}
            QFrame#riskCard[hot="true"] {{border:2px solid {look.color('accent')};}}
            QPushButton#choice {{background:{look.color('soft')}; border:2px solid {look.color('line')}; border-radius:{look.RADIUS['card']}px;}}
            QPushButton#choice:hover, QPushButton#choice[lit="true"], QPushButton#choice:focus {{border-color:{look.color('accent')};}}
            QLabel#choiceName {{font-weight:600;}}
            QLabel#choiceName[lit="true"] {{color:{look.color('accent_text')}; font-weight:700;}}
            QLabel#count {{color:{look.color('text')}; border:1px solid {look.color('text3')}; border-radius:11px;
                           font-size:{look.FONTS['note'][0]}px; font-weight:600;}}
            Button#stopNow, Button#bigGo {{border-radius:{look.RADIUS['big']}px;}}
            Button[big="true"] QLabel[role="kbd"] {{font-size:{look.FONTS['line'][0]}px; padding:0 8px; border-radius:{look.RADIUS['tag']}px;}}
            QCheckBox#agree {{font-size:{look.FONTS['step'][0]}px; spacing:10px;}}
            QCheckBox#agree::indicator {{width:20px; height:20px;}}"""

    # ---- 摆 ----
    def minimumSizeHint(self) -> QSize:
        """在小窗里能缩成小条。在台面上最少多大由登记表管。"""
        return QSize(290, 130)

    def sizeHint(self) -> QSize:
        return QSize(480, 470)

    shrinks = True                                             # 小了就换成跑图小条。放在别的一块里面用的不换：那里没有「放大」这回事

    @property
    def tiny(self) -> bool:
        return self.shrinks and (self.width() < SMALL_W or self.height() < SMALL_H)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        tiny = self.tiny
        for page, on in ((self.full, not tiny), (self.mini, tiny)):
            page.setGeometry(self.rect())
            page.setVisible(on)
        self.title.dress(face="title_narrow" if self.width() < NARROW_W else "title")
        for button in (self.go, self.second):
            button.setFixedHeight(look.BIG_BUTTON_SHORT if self.height() < SHORT_H else look.BIG_BUTTON)

    # ---- 照着画 ----
    def cares(self, feed: Feed):
        facts = feed.facts
        return feed.view, facts.where, facts.on_found, facts.can_back, facts.link, facts.risk, facts.month, feed.changed, feed.undo

    def fill(self, feed: Feed) -> None:
        before, self.view, self.facts, self.changed, self.can_undo = self.view, feed.view, feed.facts, feed.changed, feed.undo
        view = self.view
        if before is None or (before.id, before.case, before.step) != (view.id, view.case, view.step) or self.opened == "changes" and not self.changed:
            self.opened = ""
            self.whole_story.hide()
            self.more.setText(t("first.risk_more"))
        self.settled.show((view.main.text if view.main else "", view.main.do if view.main else "", view.second.text if view.second else ""))
        self._fill_full(view)
        self._fill_mini(view)

    def _fill_full(self, view) -> None:
        first, need_risk = view.id == "first", view.id == "need" and view.main is not None and view.main.do == "show_risk"
        other, listing = self.opened in ("others", "pack") and view.id == "help", self.opened == "changes" and view.id in PLANNED
        side = other or listing                                  # 点开了一张，别的先让开
        self.title.setText(view.title)
        self.title.dress(ink=view.tone)
        self.pill.setVisible(view.id not in CALM and not (first and view.step < 3))
        soft = first or view.id in ("resume", "run", "self", "need")                       # 这几种下面还有东西，说明用小一号的字
        self.line.say(view.line if soft and not side else "")
        self.lead.say(view.line if not soft and not side else "")
        self._fill_ticks(view.ticks if not first and not listing else (), view)
        self._fill_options(view.options)
        for card in (self.game_one, self.game_two):
            card.setVisible(first and view.step == 2)
        if first and view.step == 2:
            for tick, (ok, words) in zip(self.game_ticks, view.ticks):
                tick.show_tick(ok, words)
            self.game_go.setText(view.go.text)
        self.risk.setVisible(first and view.step == 3 or need_risk)
        self.agree.setChecked(self.facts.risk)
        self._hot(not self.facts.risk)
        self.steps.setVisible(bool(view.steps) and not side)
        for (holder, words, go), step in zip(self.step_rows, (*view.steps, None, None, None)):
            holder.setVisible(step is not None)
            if step is not None:
                words.setText(step.text)
                go.setVisible(step.go is not None)
                if step.go is not None:
                    go.setText(step.go.text)
        self.month.setVisible(bool(view.switch) and not side)
        self.month.setChecked(self.facts.month)
        self.kept.say(view.small if view.id == "help" and not side else "")
        self.others.setVisible(other and self.opened == "others")
        self.pack.setVisible(other and self.opened == "pack")
        if listing:
            self.changes.list(self.changed)
        self.changes.setVisible(listing)
        flying = view.id in ("run", "self", "pause") and view.pct is not None
        self.progress.setVisible(flying)
        if flying:
            self.percent.setText(f"{view.pct}%")
            self.bar.show_value(view.pct)
            self.bar.setAccessibleName(self.percent.text())
        self.cells.setVisible(bool(view.numbers))
        for (value, note), number in zip(self.numbers, view.numbers):
            value.setText(number.value)
            note.setText("，".join(filter(None, (number.name, number.note))))
        self.note.say(view.note)
        self.recent.say(view.recent)
        self.basics.setVisible(view.id in BASICS and not listing)
        if view.id in BASICS:
            self._fill_basics(view)
        for button, press in ((self.go, view.main), (self.second, view.second)):
            button.setVisible(press is not None and (not other or press.do == "stop_all"))
            if press is not None:
                button.show_press(press)
        self.small.say(view.small if view.id != "help" else "")
        self.diff.setVisible(view.id in PLANNED and not listing and bool(self.changed or self.can_undo))       # 点开的清单上自己写着有几项
        self.told.setText(t("start.plan_changed", n=len(self.changed)) if self.changed else t("auto.reset_done"))
        for link, on in ((self.see, self.changed), (self.reset, self.changed), (self.undo, self.can_undo)):
            link.setVisible(bool(on))
        self.foot.setVisible(view.id == "help" and not side)
        self.other_link.setVisible(view.others)

    def _fill_ticks(self, ticks: tuple, view) -> None:
        while len(self.ticks) < len(ticks):
            self.ticks.append(Tick())
            self.ticks_flow.addWidget(self.ticks[-1])
        for i, tick in enumerate(self.ticks):
            tick.setVisible(i < len(ticks))
            if i < len(ticks):
                tick.show_tick(*ticks[i])
        lost = bool(ticks) and self.facts.link != "on" and self.facts.where == "desk"      # 游戏开着却没认出来，多半是选错了窗口
        if lost and self.ticks_flow.indexOf(self.pick_window) < 0:
            self.ticks_flow.addWidget(self.pick_window)
        self.pick_window.setVisible(lost)
        self.ticks_row.setVisible(bool(ticks))

    def _fill_options(self, options: tuple) -> None:
        self.options.setVisible(bool(options))
        self.offer.show(options or None)
        if not options or options == self.offered:
            return
        self.offered = options
        for button in self.option_buttons:
            button.hide()
            button.deleteLater()
        self.option_buttons = []
        for one in options:
            button = Choice(one.name, one.note, one.tag, left=True)
            button.clicked.connect(lambda _=False, one=one: self.offer and self.ask(Press(one.name, one.do, one.arg)))
            self.options_box.addWidget(button)
            self.option_buttons.append(button)

    def _fill_basics(self, view) -> None:
        for button, choice in zip(self.maps, view.choices):
            button.value = choice.value
            button.show_choice(choice.name, choice.note, choice.picked)
        for strip, key in ((self.found, self.facts.on_found), (self.where, self.facts.where)):
            if key and strip.current_key() != key:
                strip.blockSignals(True)
                strip.set_current(key)
                strip.blockSignals(False)
        self.where_row.setVisible(self.facts.can_back)

    def _fill_mini(self, view) -> None:
        flying = view.id in ("run", "self", "pause") and view.pct is not None
        plain = view.id == "run" and not self.facts.egg         # 百分比就说清楚了的。捡蛋又从头数起，要写明在捡第几个
        self.mini_row.setVisible(flying)
        self.mini_say.say("" if flying and plain else view.say)
        self.mini_say.dress(ink=view.tone)
        words = ""
        if flying:
            self.mini_percent.setText(f"{view.pct}%")
            self.mini_bar.show_value(view.pct)
            eta, height, found = (number.value for number in view.numbers[:3]) if view.numbers else ("", "", "")
            if plain:
                known = self.facts.left is not None
                height = f" {height}" if height[:1].isdigit() else height               # 离地 28 米、离地约 28 米
                words = t("start.mini" if known else "start.mini_first", eta=eta, height=height, found=found)
        self.mini_line.setVisible(bool(words))
        self.mini_line.say(words)
        press = view.main
        if view.id in ("first", "asked") or press is not None and press.do in ("show_risk", "pick_where", "pick_hotkey"):
            press = Press(t("start.mini_more"), "enlarge", self, "plain")                  # 要看着说明一步步做，小条里放不下
        self.mini_go.setVisible(press is not None)
        if press is not None:
            self.mini_go.show_press(press)
        self.mini_more.setVisible(bool(view.steps))

    # ---- 按 ----
    def _press(self, button: BigButton) -> None:
        """字刚换过的那一会儿点了不算：界面卡一下的时候，手冲着「开始」去，按下去已经是「停止」了。"""
        if self.settled and button.press is not None and button.press.do:
            self.ask(button.press)

    def _open(self, what: str) -> None:
        self.opened = what
        self._fill_full(self.view)
        self.area.verticalScrollBar().setValue(0)

    def _pick_case(self, case: str) -> None:
        self.opened = ""
        self.ask(Press("", "pick_case", case))
        self._fill_full(self.view)

    def _pack(self, pictures) -> None:
        self._open("")
        if pictures is not None:
            self.ask(Press("", "pack", pictures))

    def _tell_all(self) -> None:
        """「看完整说明」：这一块不能只露出一条边，展开以后滚到看得见。"""
        on = not self.whole_story.isVisibleTo(self)
        self.whole_story.setVisible(on)
        self.more.setText(t("first.risk_less" if on else "first.risk_more"))
        self.middle.activate()
        self.area.ensureWidgetVisible(self.whole_story if on else self.risk, 0, 8)

    def _hot(self, on: bool) -> None:
        if self.risk.property("hot") != on:
            self.risk.setProperty("hot", on)
            repolish(self.risk)


class TodayPanel(Body):
    """今天的发现：几只，每只在哪、几点。点哪只，地图就跳到哪只。"""
    TIGHT = 250                            # 比这还矮，「点哪一只……」那句先收起来，不然清单只剩一行

    def __init__(self):
        super().__init__()
        self.count, self.since = Text(face="today", ink="found", wrap=False), Text(t("today.since"), "note", "text2", wrap=False)
        self.likely, self.doubted, self.unsure = Link(), Link(), QWidget()
        self.likely.clicked.connect(lambda: self.ask(Press("", "see_likely")))
        self.doubted.clicked.connect(lambda: self.ask(Press("", "see_doubted")))
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(self.count)
        top.addWidget(self.since, 0, Qt.AlignmentFlag.AlignBottom)
        top.addStretch(1)
        flow = FlowLayout(self.unsure, spacing=16)
        for link in (self.likely, self.doubted):
            flow.addWidget(link)
        self.empty, self.tip = Text(t("today.empty"), "small", "text2"), Text(t("today.tip"), "note", "text3")
        self.places = Text(face="note", ink="text2")
        self.list = find_list(t("today.title"))
        self.list.pressed_row.connect(lambda one: self.ask(Press("", "see_find", one.id)))
        column = QVBoxLayout(self)
        column.setContentsMargins(*look.PANEL_PAD)
        column.setSpacing(4)
        column.addLayout(top)
        column.addWidget(self.unsure)
        column.addWidget(self.empty)
        column.addWidget(self.list, 1)
        column.addWidget(self.tip)
        self.gap = QWidget()
        column.addWidget(self.gap, 1)
        column.addWidget(self.places)
        self.eggs, self.pick = Text(face="note", ink="text2"), Link(t("today.pick"))
        self.pick.clicked.connect(lambda: self.ask(Press("", "pick_eggs")))
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(self.eggs, 1)
        row.addWidget(self.pick, 0, Qt.AlignmentFlag.AlignBottom)
        column.addLayout(row)
        self.paint_style()

    def css(self) -> str:
        return ROWS

    def cares(self, feed: Feed):
        return feed.today, feed.doubted, self.unsure_ones(feed), feed.places, feed.eggs, frozenset(one.id for one in feed.facts.fresh)

    @staticmethod
    def unsure_ones(feed: Feed) -> int:
        """没看清、但像真的有几只。简易里不提：软件在一趟的最后自己会飞过去看清楚。"""
        return feed.facts.likely if feed.advanced else 0

    def fill(self, feed: Feed) -> None:
        finds = [one for one in feed.today if not one.wrong]
        self.list.itemDelegate().fresh = frozenset(one.id for one in feed.facts.fresh)
        self.count.setText(t("today.count", n=len(finds)))
        self.count.dress(ink="found" if finds else "text")
        likely = self.unsure_ones(feed)
        for link, key, count in ((self.likely, "likely", likely), (self.doubted, "doubted", feed.doubted)):
            link.setText(t(f"today.{key}", n=count))
            link.setVisible(count > 0)
        self.unsure.setVisible(likely + feed.doubted > 0)
        self.places.say(feed.places)
        self.eggs.say(t("today.eggs", where="、".join(t("today.eggs_at", map=MAPS[region], n=n) for region, n in feed.eggs)) if feed.eggs else t("today.no_eggs"))
        for widget, on in ((self.empty, not finds), (self.gap, not finds), (self.list, bool(finds))):
            widget.setVisible(on)
        self._hint()
        self.list.show_rows(finds)
        self.list.viewport().update()

    def _hint(self) -> None:
        self.tip.setVisible(not self.list.isHidden() and self.height() >= self.TIGHT)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._hint()


class LastPanel(Body):
    """上一趟：跑没跑完、多久、哪张图、几只、漏了几个点。没有的就不写。"""

    def __init__(self):
        super().__init__()
        self.words, self.detail, self.see = Text(face="step"), Text(face="small", ink="text2"), Link(t("last.see"))
        self.words.setObjectName("strong")
        self.see.clicked.connect(lambda: self.ask(Press("", "see_last")))
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(self.words, 1)
        top.addWidget(self.see, 0, Qt.AlignmentFlag.AlignTop)
        column = QVBoxLayout(self)
        column.setContentsMargins(*look.PANEL_PAD)
        column.setSpacing(2)
        column.addLayout(top)
        column.addWidget(self.detail)
        self.paint_style()

    def css(self) -> str:
        return "QLabel#strong {font-weight:600;}"

    def cares(self, feed: Feed):
        return feed.facts.last

    def fill(self, feed: Feed) -> None:
        run = feed.facts.last
        self.see.setVisible(run is not None)
        if run is None:
            self.words.setText(t("last.empty"))
            self.detail.say(t("last.empty_note"))
            return
        minutes = run_minutes(run)
        if not run.whole:                                       # 画的线停在第几段，和整张图的对不上，不写
            words = (t("last.hunt", min=minutes, n=run.kills) if run.route == "hunt" and run.kills is not None else
                     t(f"last.{run.route if run.route in ('eggs', 'goto') else 'own'}", min=minutes))
        elif run.ended == "done":
            words = t("last.done", min=minutes)
        else:
            words = t("last.part", seg=run.seg) if run.seg else t("last.part_plain", min=minutes)
        maps = run_maps(run)
        if maps and run.found is not None and run.missed is not None:
            line = t("last.detail", map=maps, new=new_words(run.found), n=run.missed)
        elif maps and run.found is not None:
            line = t("last.detail_plain", map=maps, new=new_words(run.found))
        else:
            line = t("last.detail_map", map=maps) if maps else ""
        self.words.setText(words)
        self.detail.say(line + (t("last.reopened", n=run.reopened) if run.reopened else ""))


class WatchPanel(Body):
    """帮我盯着：一个开关。你自己玩，软件只看画面，见到就记。"""

    def __init__(self):
        super().__init__()
        self.words, self.on = Text(face="small", ink="text2"), Switch()
        self.on.setAccessibleName(t("watch.title"))
        self.on.clicked.connect(lambda on: self.ask(Press("", "watch_on" if on else "watch_off")))
        row = QHBoxLayout(self)
        row.setContentsMargins(*look.PANEL_PAD)
        row.setSpacing(12)
        row.addWidget(self.words, 1)
        row.addWidget(self.on, 0, Qt.AlignmentFlag.AlignVCenter)
        self.paint_style()

    def cares(self, feed: Feed):
        facts = feed.facts
        return facts.watch, facts.phase, facts.testing, facts.flown, facts.link

    def fill(self, feed: Feed) -> None:
        facts = feed.facts
        watch, running = facts.watch, facts.phase not in ("idle", "count")
        if running:                                             # 游戏还在打开、只是量一次的时候，不能写「正在跑图」，和状态条对不上
            going = facts.phase in ("run", "pause") and not facts.testing
            words = t("watch.busy_soon" if not going else "watch.busy_hunt" if facts.flown == "hunt" else "watch.busy")
        elif watch.on:                                          # 看不见游戏、认不出位置时，和状态条说同一句。状态条可能正说着更要紧的，不能照抄它
            words = blind(facts) or t("watch.on", time=f"{watch.since:%H:%M}") + "。"
        else:
            words = t("watch.note")
        self.words.setText(words)
        self.on.setChecked(watch.on and not running)
        self.on.setEnabled(not running)
