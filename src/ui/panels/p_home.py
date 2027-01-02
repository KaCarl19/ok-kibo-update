"""首页的四块：开始跑图、今天的发现、上一趟、帮我盯着。

全照外壳喂的 Feed 画。「开始跑图」说什么、按钮写什么，都是 ui_state.View 里的那一份，和状态条、小窗是同一句；这里只决定怎么摆。
按了什么发给外壳，这里不开始、不停止，也绝不替人打勾。
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (QApplication, QBoxLayout, QCheckBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget)
from ok.ui.qt.kit.feedback import Pill
from ok.ui.qt.kit.layout import FlowLayout
from ok.ui.qt.kit.popover import Popover
from ok.ui.qt.kit.switch import Switch
from ok.ui.qt.kit.tabs import TabStrip

from src.kibo import catch_skips, maintenance, pause_notice, tested
from src.kibo.catch_skips import could_be
from src.kibo.place_text import MAPS
from src.kibo.plain_words import HELP
from src.ui import actions, desk, look
from src.ui.actions import Settled
from src.ui.floating import _OneLine, glyph
from src.ui.panels import Body, Button, Feed, Link, Text, p_auto, p_tested, repolish
from src.ui.panels.p_found import find_list, renew_left, ROWS, run_maps, run_minutes
from src.ui.panels.p_set import find
from src.ui.texts import t
from src.ui.ui_state import Button as Press, blind, desk_steps, new_words, set_words

BASICS = ("ready", "resume", "stopped", "done", "chored")       # 这几种样子下面摆「跑哪张图」那三样：接下来就要点开始了
CALM = ("help", "waits", "found_stop", "watch", "stopped", "done", "chored", "away", "unopened")       # 这几种不挂「会动鼠标键盘」：现在没在动
SMALL_W, SMALL_H = 408, 300                                     # 拿出去缩到比这小，就换成跑图小条。台面上最窄 420，那一栏要滚时让出 12 给滚动条，还得是完整的样子
FLYING = "run", "self", "pause", "away"                         # 这几种有进度条
PICTURE = Path(__file__).resolve().parents[3] / "assets/guide/settings.svg"          # 示意图。说明书、网站用的是同一份
ROOMY_H = 660                                                   # 这么高，「准备好了」那一屏才放得下「点开始以后会这样」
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
    """一个大选项：名字，下面一句说明。选中的框是主色，右上角打勾，不只靠颜色分。best：先用这个的那一项也用主色；别的挂着牌子的不用。"""

    def __init__(self, name: str = "", note: str = "", tag: str = "", left: bool = False, best: bool = False):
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
                pill = Pill(tag, "success" if best else "neutral")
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
        self._light(best)

    def slim(self, on: bool) -> None:
        """只留名字的矮样子：别的东西多、说明让得出来的时候。"""
        self.note.setVisible(not on)
        self.layout().setContentsMargins(*((6, 6, 6, 7) if on else (6, 8, 6, 9)))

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
    """打勾的一项。没做好的是空心圈，软件看不出来的是小圆点，不只靠颜色分。"""

    def __init__(self, face: str = "small", wrap: bool = False):
        super().__init__()
        self.mark, self.text = QLabel(), Text(face=face, wrap=wrap)
        self.mark.setFixedSize(16, 16)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(5)
        row.addWidget(self.mark, 0, Qt.AlignmentFlag.AlignTop if wrap else Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.text, int(wrap))

    def show_tick(self, ok: bool | None, words: str) -> None:
        self.text.setText(words)
        self.text.dress(ink="good" if ok else "text" if self.text.property("face") == "panel" else "text2")
        self.mark.setPixmap(glyph_of("check", "good", 15, self.devicePixelRatioF()) if ok else (spot if ok is None else _ring)(self.devicePixelRatioF()))
        self.setAccessibleName(words if ok is None else f"{words}，{t('child.done' if ok else 'help.undone')}")


def _ring(ratio: float):
    from src.ui.panels.tray import mark
    pixmap = mark("ring", look.color("text3"), round(15 * ratio))
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


def spot(ratio: float, ink: str = "text2"):
    """小圆点：软件看不出来，要他自己看一眼。不画成「没做」的空心圈。"""
    pixmap = QPixmap(round(15 * ratio), round(15 * ratio))
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(look.color(ink)))
    painter.drawEllipse(QRectF(5 * ratio, 5 * ratio, 5 * ratio, 5 * ratio))
    painter.end()
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


class Picture(QWidget):
    """示意图：齿轮在哪、改哪几项、蝴蝶坐骑大概什么样。"""

    def __init__(self):
        super().__init__()
        self.drawing = QSvgRenderer(str(PICTURE), self)
        self.setAccessibleName(t("first.game_pic_note"))

    def fit(self, width: int) -> None:
        size = self.drawing.defaultSize()
        self.setFixedSize(width, round(width * size.height() / max(1, size.width())))

    def paintEvent(self, _event) -> None:
        self.drawing.render(QPainter(self), QRectF(self.rect()))


class WhereCards(QWidget):
    """「在哪里跑」：两张卡，和上面「跑哪张图」一个样子。选着的亮起来、打勾；这台电脑开不了后台的，那张灰着写为什么。"""

    def __init__(self, ask):
        super().__init__()
        self.card = {key: Choice() for key in ("desk", "back")}
        self.key, self.go = None, {}
        for key, card in self.card.items():
            card.clicked.connect(lambda _=False, key=key: ask(self.go[key]))
        self.title = Text(t("start.where_title"), "panel", wrap=False)
        row = QHBoxLayout()
        row.setSpacing(10)
        for card in self.card.values():
            row.addWidget(card, 1)
        self.box = QBoxLayout(QBoxLayout.Direction.TopToBottom, self)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(6)
        self.box.addWidget(self.title)
        self.box.addLayout(row, 1)

    def current_key(self):
        return self.key

    def show_where(self, facts, slim: bool) -> None:
        """slim：下面没有「跑哪张图」陪着的时候，写成一行，说明让出来。"""
        self.key, shut = facts.where, "none" if not facts.can_back else facts.desk.refused if facts.where != "back" else ""
        self.box.setDirection(QBoxLayout.Direction.LeftToRight if slim else QBoxLayout.Direction.TopToBottom)
        self.box.setSpacing(16 if slim else 6)
        for key, card in self.card.items():
            new = key == "desk" and not tested.ran("p.where", tested.DESKTOP)
            note = f"start.where_{shut}" if key == "back" and shut else "start.where_desk_new" if new else f"start.where_{key}_note"
            closed, picked = key == "back" and shut in ("none", "no"), key == facts.where
            self.go[key] = Press("", "restart_admin") if key == "back" and shut == "admin" else Press("", "set_where", key)
            card.show_choice(t(f"start.where_{key}"), t(note), picked)
            card.setAccessibleName("，".join((f"{t('start.where_title')}：{t(f'start.where_{key}')}", t(note), t("start.where_on" if picked else "start.where_off"))))
            card.setToolTip(t(note) if slim else "")
            card.setEnabled(not closed)
            card.setCursor(Qt.CursorShape.ArrowCursor if closed else Qt.CursorShape.PointingHandCursor)
            card.name.dress(ink="disabled" if closed else "text")
            card.slim(slim)
            if not slim:                                        # 说明占几行照宽度算：从矮样子换过来的，还是以前那么窄，会多算一行
                card.resize((self.width() - 10) // 2, card.height())
            card.updateGeometry()                               # 换了矮样子、高样子，外面几层记着的还是以前的高
        self.box.invalidate()
        self.updateGeometry()


class TodoRow(QFrame):
    """要做的一步：做好的打勾，停着的那一步框是主色、写着怎么办，后面的只有名字。"""

    def __init__(self, number: int, ask):
        super().__init__()
        self.setObjectName("todo")
        self.todo = None
        self.count, self.tick, self.name, self.note = Count(str(number)), QLabel(), Text(face="step"), Text(face="small", ink="text2")
        self.tick.setFixedSize(22, 22)
        self.tick.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.go = Button(variant="primary", size="small")
        self.go.clicked.connect(lambda: self.todo.go and ask(self.todo.go))
        top = QHBoxLayout()
        top.setSpacing(10)
        for widget in (self.count, self.tick):
            top.addWidget(widget)
        top.addWidget(self.name, 1)
        top.addWidget(self.go)
        column = QVBoxLayout(self)
        column.setContentsMargins(12, 6, 10, 6)
        column.setSpacing(4)
        column.addLayout(top)
        column.addWidget(self.note)

    def show_todo(self, todo, button: bool) -> None:
        self.todo = todo
        self.name.setText(todo.name)
        self.name.dress(ink="good" if todo.done else "text" if todo.now else "text2")
        self.count.setVisible(not todo.done)
        self.tick.setVisible(todo.done)
        if todo.done:
            self.tick.setPixmap(glyph_of("check", "good", 16, self.devicePixelRatioF()))
        self.note.say(todo.note)
        self.go.setVisible(button and todo.go is not None)
        if todo.go is not None:
            self.go.setText(todo.go.text)
        self.setAccessibleName(f"{todo.name}，{t('child.done' if todo.done else 'child.here' if todo.now else 'child.later')}")
        if self.property("now") != todo.now:
            self.setProperty("now", todo.now)
            repolish(self, self.count)


class TodoList(QWidget):
    """头一次在后台跑要做的几步（ui_state.desk_steps）。首页和「后台桌面」页摆的是同一样。"""

    def __init__(self, ask):
        super().__init__()
        self.rows = [TodoRow(number, ask) for number in range(1, 5)]
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(6)
        for row in self.rows:
            column.addWidget(row)

    def show_todo(self, todo: tuple, button: bool = True, short: bool = False) -> None:
        """button：每一步后面带按钮，首页上大按钮就是它，不带。short：只留停着的那一步，别的由外面写成一行。"""
        self.setVisible(bool(todo))
        for row, one in zip(self.rows, todo):
            row.show_todo(one, button)
            row.setVisible(one.now or not short)

    @staticmethod
    def css() -> str:
        return f"""
            QFrame#todo {{background:transparent; border:1px solid {look.color('line')}; border-radius:{look.RADIUS['card']}px;}}
            QFrame#todo[now="true"] {{background:{look.color('soft')}; border:2px solid {look.color('accent')};}}
            QFrame#todo[now="true"] QLabel#count {{color:{look.color('accent_text')}; border-color:{look.color('accent')};}}
            QLabel#count {{color:{look.color('text')}; border:1px solid {look.color('text3')}; border-radius:11px;
                           font-size:{look.FONTS['note'][0]}px; font-weight:600;}}"""


class DeskLeft(QWidget):
    """大按钮旁边的一行：后台桌面头一次要弄的还差几步，带他去弄。首页和「反复打奇波」页用的是同一样。"""

    def __init__(self, ask):
        super().__init__()
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        self.words, self.go = Text(face="small", ink="text2"), Link("")
        self.go.clicked.connect(lambda: ask(Press("", "see_desk")))
        row.addWidget(self.words, 1)
        row.addWidget(self.go)
        self.hide()

    def show_left(self, facts, on: bool = True) -> None:
        left = sum(not one.done for one in desk_steps(facts)) if on and facts is not None and facts.where == "back" and facts.desk_new else 0
        still = on and facts is not None and facts.where == "desk" and facts.desk.live          # 换回自己的桌面了，后台还没关
        self.setVisible(left > 0 or still)
        d = facts.desk if facts is not None else None
        self.words.say(t("child.home_still") if still else "" if not left else
                       (t("child.home_password") if desk.kind_of(d) == "password" else t("child.home_failed", code=d.code)) if d.stage in ("password", "saved") else
                       t(f"child.home_{d.stage}") if d.stage in ("late", "unsure") else t("child.home_left", n=left))
        self.go.setText(t("child.home_see" if still else "child.home_go"))


class Stages(QWidget):
    """跑图的两步，一步一行：做完的打勾，正在做的写得重，还没到的也看得见。"""

    def __init__(self):
        super().__init__()
        self.rows = []
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(3)
        for _ in range(2):
            mark, words = QLabel(), Text(face="step")
            mark.setFixedSize(16, 20)
            row = QHBoxLayout()
            row.setSpacing(8)
            row.addWidget(mark, 0, Qt.AlignmentFlag.AlignTop)
            row.addWidget(words, 1)
            box.addLayout(row)
            self.rows.append((mark, words))

    def show_stages(self, stages: tuple) -> None:
        self.setVisible(bool(stages))
        for (mark, words), stage in zip(self.rows, stages):
            ratio = self.devicePixelRatioF()
            mark.setPixmap(glyph_of("check", "good", 15, ratio) if stage.state == "done" else spot(ratio, "accent") if stage.state == "now" else _ring(ratio))
            words.setText(stage.text)
            words.dress(face="step" if stage.state == "now" else "body", ink="accent_text" if stage.state == "now" else "text2")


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


def catch_note(task) -> str:
    """选了「去抓」的，下面那行小字写哪一句：这一趟抓不抓得了，抓不了是为什么。"""
    return actions.why_no_catch(task) or ("start.note_catch" if not p_auto.terrain_missing() else "start.note_ground" if p_auto.no_ground() else "start.note_some")


def _no_terrain() -> str:
    """要跑的图里没有地形数据的那几张。"""
    return "、".join(p_auto.terrain_missing())


def _half_named(skips) -> bool:
    """名单上有没有「异色、闪光异色」这样的一对里只点了一种的：另一种他多半以为还会抓。"""
    pairs = could_be("异色"), could_be("星彩")
    return any(len((skips.every | kinds) & set(pair)) == 1 for kinds in (frozenset(), *(row.kinds for row in skips.rows)) for pair in pairs)


def _card(name: str = "card") -> tuple:
    card = QFrame()
    card.setObjectName(name)
    box = QVBoxLayout(card)
    box.setContentsMargins(16, 9, 14, 9)
    box.setSpacing(6)
    return card, box


class StartPanel(Body):
    """开始跑图：现在该做什么，一个大按钮。样子没变就只换字，控件一直是那几个；正按着的按钮要是被换掉，那一下就白点了。"""

    def __init__(self, parent=None):
        super().__init__()
        if parent is not None:
            self.setParent(parent)     # 在反复打奇波里直接装好，免得一整块做好再换父窗口、重套样式
        self.view, self.facts, self.settled, self.stay = None, None, Settled(), False
        self.brief = False
        self.opened = ""                                        # 点开了哪一张：要帮忙时的 others、pack，和测过的不一样的 tested，用卡的清单 cards，开始前先问的 ask
        self.wanted, self.listed, self.refused = None, None, ""         # 清单问的是哪一个开始；照哪一份列的；列不出来是为什么
        self.told, self.asking = None, None                     # 和测过的比出来什么 p_tested.Told；正问着的 (哪一个开始, 哪几样, 哪个服的单子)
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
        self.options_box = QGridLayout(self.options)
        self.options_box.setContentsMargins(0, 0, 0, 0)
        self.options_box.setSpacing(look.ROW_GAP)
        self.option_buttons, self.offered, self.offer = [], (), Settled()
        self.todo = TodoList(self.ask)
        self._make_game_cards()
        self._make_risk_card()
        self._make_then()
        self._make_help()
        self._make_numbers()
        self._make_basics()
        self._make_tested()
        self._make_cards()
        self._make_stay()
        middle = QWidget()
        middle.setObjectName("scrollContents")
        self.middle = column = QVBoxLayout(middle)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(look.START_ROW_GAP)
        self.mark_line = Text(face="small", ink="warn")
        self.mark_line.hide()
        column.addWidget(self.mark_line)
        self.maintenance_line = Text(face="small", ink="warn")
        self.maintenance_line.hide()
        column.addWidget(self.maintenance_line)
        self.pause_note = Text(face="small", ink="warn")
        self.pause_yes = Link(t("guard11.override"))
        self.pause_yes.clicked.connect(self._ignore_pause)
        self.pause_shown = None
        self.pause_yes.hide()
        self.pause_note.hide()
        column.addWidget(self.pause_note)
        column.addWidget(self.pause_yes)
        for widget in (self.line, self.lead, self.ticks_row, self.options, self.todo, self.game_one, self.game_two, self.risk, self.then_card, self.steps, self.extra, self.month, self.kept,
                       self.others, self.pack, self.stages, self.progress, self.unclear, self.cells, self.high, self.latest, self.note, self.recent, self.rows_tested, self.asked, self.asked_alt, self.cards, self.basics):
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
        self.small, self.timed = Text(face="small", ink="text2"), Link(t("chain.entry"))
        self.timed.setAccessibleName(t("chain.entry_name"))
        self.timed.setToolTip(t("chain.entry_name"))
        self.timed.setMinimumHeight(24)
        self.timed.clicked.connect(lambda: self.ask(Press("", "see_chain")))
        self.small_row = QWidget()                              # 底下那行小字，右边是「定时挂机」。平常就在这里，不抢大按钮
        beside = QHBoxLayout(self.small_row)
        beside.setContentsMargins(0, 0, 0, 0)
        beside.setSpacing(12)
        beside.addWidget(self.small, 1)
        beside.addWidget(self.timed, 0, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight)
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
        self.where_out = QVBoxLayout()                          # 没有「跑哪张图」的时候在这里，不跟着中间滚：什么时候都看得到选的是哪一种
        self.where_out.addWidget(self.where_box)
        box.addLayout(self.where_out)
        box.addWidget(self.stay_card)
        box.addLayout(self.go_row)
        box.addWidget(self.small_row)
        box.addWidget(self.line_tested)
        box.addWidget(self.asks_foot)
        box.addWidget(self.cards_foot)
        box.addWidget(self.foot)

    def _make_game_cards(self) -> None:
        self.game_one, one = _card()
        one.setSpacing(1)
        one.setContentsMargins(16, 5, 14, 5)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.show_picture = Button(t("first.game_pic"), size="small")
        self.show_picture.clicked.connect(self._look_at_picture)
        row.addWidget(Text(t("first.game_one"), "panel"), 1)
        row.addWidget(self.show_picture)
        one.addLayout(row)
        self.game_ticks, self.game_seen = [Tick("panel", True) for _ in range(3)], Text(face="small", ink="text2")
        self.game_pages, self.game_ride, self.game_more = Text(face="note", ink="text2"), Text(face="small", ink="found"), Tick(wrap=True)
        more = self.game_more
        for widget, indent, gap in ((self.game_pages, 0, 1), (self.game_ticks[0], 0, 0), (self.game_ride, 21, 1),
                                    (self.game_ticks[1], 0, 0), (self.game_seen, 21, 1), (self.game_ticks[2], 0, 1), (more, 0, 0)):
            holder = QVBoxLayout()
            holder.setContentsMargins(indent, 0, 0, gap)
            holder.addWidget(widget)
            one.addLayout(holder)
        self.game_two, two = _card()
        two.setSpacing(1)
        two.setContentsMargins(16, 5, 14, 5)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.game_go = Button(size="small")
        self.game_go.clicked.connect(lambda: self.ask(self.view.go))
        row.addWidget(Text(t("first.game_two"), "panel", wrap=False), 1)
        row.addWidget(self.game_go)
        two.addLayout(row)
        two.addWidget(Text(t("first.game_two_note") + t("first.game_points"), "small", "text2"))

    def _look_at_picture(self) -> None:
        card = Popover(self)
        card.closed.connect(card.deleteLater)
        picture = Picture()
        picture.fit(min(924, card.parentWidget().width() - 60))
        box = QVBoxLayout(card)
        box.setContentsMargins(12, 12, 12, 10)
        box.setSpacing(8)
        box.addWidget(picture)
        box.addWidget(Text(t("first.game_pic_note"), "small", "text2"))
        card.setFixedWidth(picture.width() + 26)
        card.popup(self.show_picture, above=False)
        self.picture = card

    def _make_then(self) -> None:
        """一句一行、前面有号码的一张卡：点开始以后会怎样，最后一行试按停止键；跑完了怎么去抓。"""
        self.then_card, box = _card()
        box.setSpacing(1)
        self.then_title, self.then_rows, self.then_open = Text(face="panel"), [], False
        self.then_more = Link("")
        self.then_more.clicked.connect(self._unfold_then)
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(self.then_title, 1)
        row.addWidget(self.then_more)
        box.addLayout(row)
        for number in "12345":
            holder, words = QWidget(), Text(face="small")
            row = QHBoxLayout(holder)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            count = Text(f"{number}.", "small", "text2", wrap=False)
            count.setFixedWidth(16)
            row.addWidget(count, 0, Qt.AlignmentFlag.AlignTop)
            row.addWidget(words, 1)
            box.addWidget(holder)
            self.then_rows.append((holder, words))
        self.key_box = QWidget()
        lines = QVBoxLayout(self.key_box)
        lines.setContentsMargins(0, 3, 0, 0)
        lines.setSpacing(2)
        rule = QFrame()
        rule.setObjectName("rule")
        rule.setFixedHeight(1)
        self.key_tick, self.key_ask, self.key_none = Tick(wrap=True), Link(t("start.key_ask")), Text(t("start.key_none"), "small", "text2")
        self.key_set = Button(t("state.need.hotkey"), size="small")
        self.key_ask.clicked.connect(lambda: (self.key_none.setVisible(not self.key_none.isVisibleTo(self.key_box)), self._bring(self.key_none)))
        self.key_set.clicked.connect(lambda: self.ask(Press("", "pick_hotkey")))
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(self.key_tick, 1, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.key_ask)
        row.addWidget(self.key_set)
        lines.addWidget(rule)
        lines.addLayout(row)
        lines.addWidget(self.key_none)
        self.key_none.hide()
        box.addWidget(self.key_box)
        self.extra = Link("")
        self.extra.clicked.connect(lambda: self.ask(self.view.extra))

    def _bring(self, widget) -> None:
        """刚展开的，滚到看得见。"""
        self.middle.activate()
        self.area.ensureWidgetVisible(widget, 0, 8)

    def _unfold_then(self) -> None:
        self.then_open = not self.then_open
        self._fill_then(self.view)
        if self.then_open:
            self._bring(self.then_card)

    def _tight(self, view) -> bool:
        """矮的时候，还要他试停止键的那一屏。"""
        return view is not None and view.id in BASICS and bool(view.try_key) and self.height() < ROOMY_H

    def _squeeze(self) -> None:
        """头一次的第 2、3 步，和三步走完还没跑过的那一屏字最多：挤一挤，不用滚。"""
        gap, tight = look.START_ROW_GAP, self._tight(self.view)
        step = self.view.step if self.view is not None and self.view.id == "first" else 0
        self.full.layout().setSpacing(6 if tight or step == 3 else gap)
        self.middle.setSpacing(6 if tight else {2: 4, 3: 6}.get(step, look.ROW_GAP if self.brief else gap))
        self.basics.layout().setSpacing(6 if tight else gap)
        if not self.maintenance_line.isHidden() and self.height() < ROOMY_H:
            self.full.layout().setSpacing(3)
            self.middle.setSpacing(3)
            self.basics.layout().setSpacing(3)
        for button in (self.go, self.second):
            button.setFixedHeight(look.BIG_BUTTON_SHORT if tight or self.height() < SHORT_H else look.BIG_BUTTON)

    def _fill_then(self, view) -> None:
        """「准备好了」那一屏下面还有跑哪张图、在哪里跑：矮的时候这几句先收着，点了才展开。"""
        tight = self._tight(view)
        folded = tight and not self.then_open
        self.then_card.setVisible(bool(view.then))
        self.then_card.layout().setContentsMargins(16, *((4, 14, 5) if tight or view.id == "first" else (9, 14, 9)))
        self.then_title.say(view.then_title)
        self.then_more.setVisible(tight)
        self.then_more.setText(t("first.risk_more" if folded else "first.risk_less"))
        for (holder, words), line in zip(self.then_rows, (*view.then, *[""] * 5)):
            holder.setVisible(bool(line) and not folded)
            words.setText(line)
        self.key_box.setVisible(bool(view.try_key))
        key = self.facts.hotkey
        if view.try_key:
            words = {"ok": "start.key_ok", "ask": "start.key_try"}.get(view.try_key) or ("start.hotkey_need_note" if key else "state.need.hotkey_none")
            self.key_tick.show_tick(view.try_key == "ok", t(words, key=key))
        self.key_ask.setVisible(view.try_key == "ask")
        self.key_none.setVisible(view.try_key == "ask" and self.key_none.isVisibleTo(self.key_box))
        self.key_set.setVisible(view.try_key == "busy")

    def _make_risk_card(self) -> None:
        self.risk, box = _card("riskCard")
        box.setSpacing(6)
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
            # 时间和离地高度常带单位，给它们多留一点，窄栏里「还不知道」也能写在一行。
            grid.setColumnStretch(column, 5 if column < 2 else 4)
            self.numbers.append((value, note))
        self.stages, self.unclear = Stages(), Text(face="body")
        self.high, self.note, self.recent = Text(face="small", ink="warn"), Text(), Text(face="small", ink="text2")
        self.latest, box = _card()
        self.last_seen, self.last_place = Text(face="panel", ink="accent_text"), Text()
        box.addWidget(self.last_seen)
        box.addWidget(self.last_place)
        self.ahead = Text(face="small", ink="text2")
        box.addWidget(self.ahead)

    def _show_numbers(self, view) -> None:
        """简易跑图只留耗时和本趟发现。去某处、捡东西、打奇波各有自己的数字，不挪。"""
        numbers = view.numbers
        brief = self.brief
        if brief:
            numbers = numbers[0], numbers[2], numbers[1], numbers[3]
        self.cells.setVisible(bool(numbers))
        for k, (value, note) in enumerate(self.numbers):
            number = numbers[k] if k < len(numbers) else None
            self.cells.layout().setColumnStretch(k, 0 if brief and k > 1 else 5 if k < 2 else 4)
            for label in (value, note):
                label.setVisible(number is not None and (not brief or k < 2))
            value.setText(number.value if number else "")
            note.setText("，".join(filter(None, (number.name, number.note))) if number else "")
        self.latest.setVisible(brief)
        if brief:
            one = self.last_find
            self.last_seen.setText(t("start.last_seen", time=f"{one.at:%H:%M}") if one else t("start.wait_find" if self.pending_find else "start.no_find"))
            self.last_place.say("　".join(filter(None, (one.guess, MAPS.get(one.region), one.place))) if one else "")
            self.ahead.say(self.up_next)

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
        self.found, self.found_row = self._pair("start.found_title", (("go", "start.found_go"), *((("catch", "start.found_catch"),) if catch_skips.READY else ()), ("stop", "start.found_stop")), "set_found")
        self.catch_note = Text(face="small", ink="text2")
        self.where = self.where_row = WhereCards(self.ask)
        self.desk_row = DeskLeft(self.ask)
        self.where_box, self.where_in = QWidget(), QVBoxLayout()      # 两处轮着放：有「跑哪张图」就在它下面，没有就贴着大按钮
        rows = QVBoxLayout(self.where_box)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(6)
        for row in (self.where_row, self.desk_row):
            rows.addWidget(row)
        box.addLayout(self.where_in)
        for row in (self.found_row, self.catch_note):
            box.addWidget(row)

    def _make_tested(self) -> None:
        """和测过的样子比一比：平时一行，点开是清单；点开始时要先问的，也摊在这一块里，不另外弹窗。"""
        self.line_tested, self.rows_tested, self.asked = p_tested.Line(self.ask), p_tested.Rows(self.ask), p_tested.Asked()
        self.line_tested.go.clicked.connect(self._open_told)
        self.rows_tested.ok.clicked.connect(self._shut_told)
        self.asked_alt, self.asks_no = Text(t("tested.sheet_alt"), "small", "text2"), Button(t("cards.no"), size="small")
        self.asks_no.clicked.connect(self.drop_ask)
        self.asks_foot = QWidget()                              # 不跟着中间滚：窗口再矮，「先不跑」也一直看得见
        row = QHBoxLayout(self.asks_foot)
        row.setContentsMargins(0, 0, 0, 0)
        row.addStretch(1)
        row.addWidget(self.asks_no)

    def tells(self, view) -> bool:
        """接下来就要点开始的那几屏才摆。头一次的第 3 步也是：新玩家就是在那里点的。"""
        return self.told is not None and (view.id in BASICS or view.id == "first" and view.step == 3)

    def _open_told(self) -> None:
        if self.told.go == "sheet":
            self.ask(Press("", "see_sheet"))
        else:
            self.open_tested()

    def open_tested(self) -> bool:
        """点开清单。这一屏摆不了、一样都没有的，回假。"""
        if not self.tells(self.view) or not self.told.rows:
            return False
        self._open("tested")
        self.rows_tested.ok.setFocus()
        self.ask(Press("", "see_tested"))
        return True

    def _shut_told(self) -> None:
        self._open("")
        (self.line_tested.go if not self.line_tested.go.isHidden() else self.go).setFocus()          # 不管的话键盘会跳到「拿出去」上

    def show_ask(self, press: Press, rows: tuple, lang: str) -> None:
        """开始之前先问。press 是他点的那个开始，答完照着它再来一次，空的是他自己要再对一遍。rows 是有人跑坏过的那几样；没有的，是请他照 lang 那张单子自己对三样。"""
        if self.opened == "ask" and self.asking == (press, rows, lang):
            return
        self.opened, self.asking = "ask", (press, rows, lang)
        self.asked.ask(rows, lang)
        self._show_settled()
        self._fill_full(self.view)
        self.area.verticalScrollBar().setValue(0)
        self.asks_no.setFocus()

    def drop_ask(self) -> None:
        """收起来，什么都没开始，什么都没记。"""
        now = QApplication.focusWidget()
        held = now is not None and self.asks_foot.isAncestorOf(now)
        self.opened, self.asking = "", None
        self._show_settled()
        self._fill_full(self.view)
        if held:
            self.go.setFocus()

    def _make_cards(self) -> None:
        """用卡的清单。放在大按钮那一块里问，不另外弹窗：点「开始」的人眼睛就在这里。"""
        self.cards, box = _card()
        self.cards_told, self.cards_why = Text(face="line"), Text(face="line", ink="warn")
        self.cards_more = Text(face="small", ink="text2")
        for widget in (self.cards_why, self.cards_told, self.cards_more):
            box.addWidget(widget)
        self.cards_change, self.cards_no = Link(t("cards.change")), Button(t("cards.no"), size="small")
        self.cards_change.clicked.connect(lambda: self.ask(Press("", "cards_change")))
        self.cards_no.clicked.connect(self.drop_cards)
        self.cards_foot = QWidget()                             # 不跟着中间滚：窗口再矮，「先不跑」也一直看得见
        row = QHBoxLayout(self.cards_foot)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.cards_change)
        row.addStretch(1)
        row.addWidget(self.cards_no)

    def show_cards(self, press: Press, offer=None, refused: str = "") -> None:
        """摊开清单。press 是他点的那个开始，点完照着它再来一次。offer 是 capture_plan.Offer；列不出来的写 refused，只能选只记不抓。"""
        changed = self.opened == "cards" and self.wanted == press and (self.listed, self.refused) != (offer, refused)
        switched = offer is not None and self.listed is not None and offer.account != self.listed.account
        self.opened, self.wanted, self.listed, self.refused = "cards", press, offer, refused
        self.cards_why.say(refused or (t("cards.account" if switched else "cards.changed") if changed else ""))
        self.cards_told.say(offer.text() if offer is not None else "")
        keys = *(("some",) if (missing := _no_terrain()) else ()), *(("pair",) if offer is not None and _half_named(offer.skips) else ()), "hard", "time"
        self.cards_more.say("\n".join(t(f"cards.{key}", maps=missing) for key in keys) if offer is not None else "")
        self._show_settled()
        self._fill_full(self.view)
        self.area.verticalScrollBar().setValue(0)
        if not changed:                                         # 重列的不抢：他可能正在旁边那一块里打字
            self.cards_no.setFocus()

    def drop_cards(self) -> None:
        """收起清单，什么都没开始。"""
        now = QApplication.focusWidget()
        held = now is not None and self.cards_foot.isAncestorOf(now)
        self.opened, self.wanted, self.listed, self.refused = "", None, None, ""
        self._show_settled()
        self._fill_full(self.view)
        if held:
            self.go.setFocus()                                  # 不管的话键盘会跳到「拿出去」上

    def _make_stay(self) -> None:
        """点了停止、暂停，问的那一句。紧挨着大按钮，不跟着中间滚：他的眼睛就在这里。"""
        self.stay_card, box = _card("stayCard")
        box.setSpacing(2)
        self.stay_title, self.stay_line = Text(face="panel"), Text(face="body")
        box.addWidget(self.stay_title)
        box.addWidget(self.stay_line)

    def _pair(self, title: str, options, do: str) -> tuple:
        """一行：左边是问题，右边几选一。"""
        strip = TabStrip("pill")
        for key, name in options:
            strip.add_tab(key, t(name)).setAccessibleName(f"{t(title)}：{t(name)}")
        strip.current_changed.connect(lambda key: self.ask(Press("", do, key)))
        holder = QWidget()
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(Text(t(title), "panel", wrap=False))
        row.addStretch(1)
        row.addWidget(strip, 0, Qt.AlignmentFlag.AlignLeft)
        return strip, holder

    def _fit_found(self) -> None:
        """「发现以后」有三项，窄的时候一行放不下，放到问题下面。"""
        row, (left, _top, right, _bottom) = self.found_row.layout(), look.START_PAD
        wide = sum(row.itemAt(i).widget().sizeHint().width() for i in (0, 2)) + 12
        row.setDirection(QBoxLayout.Direction.LeftToRight if wide <= self.width() - left - right else QBoxLayout.Direction.TopToBottom)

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
        self.mini_back = Link(t("start.go_desk"))
        self.mini_back.clicked.connect(lambda: self.ask(self.view.second))
        box = QVBoxLayout(self.mini)
        box.setContentsMargins(14, 10, 14, 12)
        box.setSpacing(8)
        head = QHBoxLayout()                                    # 「切到游戏」跟在那句话后面：另占一行，最矮的小条就把停止键挤下去了
        head.setContentsMargins(0, 0, 0, 0)
        head.addWidget(self.mini_say, 1)
        head.addWidget(self.mini_back)
        box.addLayout(head)
        for widget in (self.mini_row, self.mini_line, self.mini_more):
            box.addWidget(widget)
        box.addStretch(1)
        box.addWidget(self.mini_go)

    def css(self) -> str:
        return TodoList.css() + f"""
            QFrame#card, QFrame#riskCard {{background:{look.color('soft')}; border:1px solid {look.color('line')}; border-radius:{look.RADIUS['card']}px;}}
            QFrame#stayCard {{background:{look.color('soft')}; border:2px solid {look.color('accent')}; border-radius:{look.RADIUS['card']}px;}}
            QFrame#riskCard[hot="true"] {{border:2px solid {look.color('accent')};}}
            QPushButton#choice {{background:{look.color('soft')}; border:2px solid {look.color('line')}; border-radius:{look.RADIUS['card']}px;}}
            QPushButton#choice:hover, QPushButton#choice[lit="true"], QPushButton#choice:focus {{border-color:{look.color('accent')};}}
            QPushButton#choice[lit="true"]:focus {{border-color:{look.color('text')};}}
            QPushButton#choice:disabled {{background:transparent; border-color:{look.color('border')};}}
            QFrame#rule {{background:{look.color('line')}; border:none;}}
            QLabel[ink="warn"] {{color:{look.color('warn')};}}
            QLabel#choiceName {{font-weight:600;}}
            QLabel#choiceName[lit="true"] {{color:{look.color('accent_text')}; font-weight:700;}}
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

    asks_where = True                                          # 摆不摆「在哪里跑」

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
        self._fit_found()
        if self.view is not None and self.opened not in ("cards", "ask", "tested"):
            self._fill_then(self.view)
        self._squeeze()

    # ---- 照着画 ----
    def _ignore_pause(self):
        if pause_notice.override(self.pause_shown):
            self.pause_yes.hide()
            self.pause_note.hide()

    def cares(self, feed: Feed):
        facts = feed.facts
        note = catch_note(find()) if facts.on_found == "catch" and feed.view.id in BASICS else ""
        running = (feed.today, facts.next, facts.likely, facts.daily, facts.back) if not feed.advanced and feed.view.id in ("run", "self") else None
        return feed.view, facts.where, facts.on_found, note, facts.can_back, facts.link, facts.risk, facts.month, feed.tested, facts.desk_new and facts.desk, facts.desk.live, facts.desk.refused, look.color("text"), running, pause_notice.active(), maintenance.home(), getattr(find(), "guard_mark", "")

    def fill(self, feed: Feed) -> None:
        mark = getattr(find(), "guard_mark", "")
        self.mark_line.say(t("guard11.pause_mark" if mark == "pause" else "guard11.mark") if mark in ("pause", "version") else "")
        self.maintenance_line.say(maintenance.home())
        notice = pause_notice.active()
        self.pause_shown = notice
        self.pause_note.setText(notice["message"] if notice else "")
        self.pause_note.setVisible(bool(notice))
        self.pause_yes.setText(t("guard11.override" if notice and notice["off"] else "guard11.ack"))
        self.pause_yes.setVisible(bool(notice))
        before, self.view, self.facts, self.told = self.view, feed.view, feed.facts, feed.tested
        view = self.view
        self.brief = (not feed.advanced and view.id in ("run", "self") and len(view.numbers) == 4
                      and not (self.facts.hunt or self.facts.chest or self.facts.egg) and self.facts.flown not in ("eggs", "chest", "goto"))
        # 列表先排还在的。最近发现要按第一次看到的时间取，不能拿第一行，也不能把猜的算进去。
        self.last_find = max((one for one in feed.today if not one.wrong and not one.maybe), key=lambda one: one.at, default=None) if self.brief else None
        self.pending_find = bool(self.facts.found or self.facts.fresh or self.facts.likely)
        if self.opened in ("cards", "ask"):
            if self.facts.phase != "idle" or view.main is not None and view.main.do == "stop_all":        # 别处已经开始了、在做别的了：「停止」要露出来
                (self.drop_cards if self.opened == "cards" else self.drop_ask)()
        elif before is None or (before.id, before.case, before.step) != (view.id, view.case, view.step) or self.opened == "tested" and not (self.told and self.told.rows):
            self.opened = ""
            self.key_none.hide()
            self.whole_story.hide()
            self.more.setText(t("first.risk_more"))
        self._show_settled()
        self._fill_full(view)
        self._fill_mini(view)

    def _buttons(self) -> tuple:
        """现在两个大按钮是什么。摊着清单的时候换成点头用的。"""
        if self.opened == "ask":
            press, rows, _lang = self.asking
            if rows:
                return Press(t("tested.ask_go"), "ask_put", (press, rows)), Press(t("tested.ask_keep"), "ask_keep", (press, rows), "plain")
            words = "tested.sheet_done" if press is None else "tested.sheet_go" if press.do in p_tested.OWN else "tested.sheet_go_other"
            return Press(t(words), "sheet_done", press), None
        if self.opened != "cards":
            if self.view.stay is not None and self.facts.leave == "stop":
                return self.view.stay.buttons[::-1]          # 停止还在原位，连点不会点成「接着跑」
            return self.view.stay.buttons if self.view.stay is not None else (self.view.main, self.view.second)
        if self.listed is None:
            return Press(t("cards.only_go"), "cards_only", self.wanted), None
        return Press(t("cards.agree"), "cards_yes", (self.wanted, self.listed)), Press(t("cards.only"), "cards_only", self.wanted, "plain")

    def _show_settled(self) -> None:
        main, second = self._buttons()
        word = main.text if main else "", main.do if main else "", second.text if second else "", self.listed, self.refused, self.asking                    # 重列过的清单，也要先看一会儿
        if (old := self.settled.word) != word:
            self.stay = bool(self.settled) and not old[2] and old == (*word[:2], "", *word[3:])                    # 大按钮没变，只是旁边多出一个：点的还是它，不用等
        self.settled.show(word)

    def _fill_full(self, view) -> None:
        cards, asks = self.opened == "cards", self.opened == "ask"
        for widgets, on in (((self.cards, self.cards_foot), cards), ((self.asked, self.asks_foot), asks), ((self.asked_alt,), asks and not self.asking[1] and self.asking[2] != "zh-CN")):
            for widget in widgets:
                widget.setVisible(on)
        if cards or asks:
            (self._fill_cards if cards else self._fill_ask)()
            return
        first, need_risk = view.id == "first", view.id == "need" and view.main is not None and view.main.do == "show_risk"
        other, listing = self.opened in ("others", "pack") and view.id == "help", self.opened == "tested" and self.tells(view)
        side = other or listing                                  # 点开了一张，别的先让开
        self.title.setText(view.title)
        self.title.dress(ink=view.tone)
        self.pill.setVisible(view.id not in CALM and not (first and view.step < 3))
        soft = first or view.id in ("resume", "run", "self", "need", "away")                       # 这几种下面还有东西，说明用小一号的字
        line, self.up_next = view.line, ""
        if self.brief and view.id == "run" and not (self.facts.catching or self.facts.daily or self.facts.back == 2):
            following = MAPS.get(self.facts.next)
            if following and line.endswith(next_map := t("state.run.next", next=following)):
                line, self.up_next = line.removesuffix(next_map), next_map
            elif self.facts.on_found in ("go", "stop"):
                self.up_next = t("start.next_stop" if self.facts.on_found == "stop" else "start.next_go")
        self.line.say(line if soft and not side else "")
        self.lead.say(view.line if not soft and not side else "")
        self._fill_ticks(view.ticks if not first and not listing else (), view)
        self._fill_options(view.options)
        self.todo.show_todo(view.todo, button=False)
        for card in (self.game_one, self.game_two):
            card.setVisible(first and view.step == 2 and not view.todo)
        if first and view.step == 2 and not view.todo:
            for tick, (ok, words) in zip(self.game_ticks, view.ticks):
                tick.show_tick(ok, words)
            pages, ride, more = set_words(self.facts.server, self.facts.wrote)
            self.game_pages.setText(pages)
            self.game_ride.setText(ride)
            self.game_more.show_tick(None, more)
            self.game_seen.setText(view.seen)
            self.game_go.setText(view.go.text)
        self.risk.setVisible(first and view.step == 3 and not listing or need_risk)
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
        self.extra.setVisible(view.extra is not None and not side)
        if view.extra is not None:
            self.extra.setText(view.extra.text)
        self._fill_then(view)
        if listing:
            self.then_card.hide()
        self.month.setVisible(bool(view.switch) and not side)
        self.month.setChecked(self.facts.month)
        self.kept.say(view.small if view.id == "help" and not side else "")
        self.others.setVisible(other and self.opened == "others")
        self.pack.setVisible(other and self.opened == "pack")
        if listing:
            self.rows_tested.list(self.told)
        self.rows_tested.setVisible(listing)
        self.stages.show_stages(view.stages)
        self.unclear.say(view.unclear)
        self.stay_card.setVisible(view.stay is not None)
        if view.stay is not None and self.facts.leave == "stop":
            # 标题已写着暂停，紧挨着按钮只写还剩多少、会错过什么、多久自动结束。
            first_line, _, rest = view.stay.line.partition("。")
            self.stay_title.setText(first_line)
            self.stay_line.setText(rest)
        elif view.stay is not None:
            self.stay_title.setText(view.stay.title)
            self.stay_line.setText("。\n".join(view.stay.line.split("。", 1)).rstrip())          # 会少看什么一行，怎么停一行：折行的地方不由它乱断
        flying = view.id in FLYING and view.pct is not None
        self.progress.setVisible(flying)
        if flying:
            self.percent.setText(f"{view.pct}%")
            self.bar.show_value(view.pct)
            self.bar.setAccessibleName(self.percent.text())
        self._show_numbers(view)
        self.high.say(view.high)
        self.note.say(view.note)
        self.recent.say(view.recent)
        self.basics.setVisible(view.id in BASICS and not listing)
        if view.id in BASICS:
            self._fill_basics(view)
        self._fill_where(view)
        self._squeeze()
        for layout in 2 * (self.desk_row.layout(), self.where_row.layout(), self.where_box.layout(), self.basics.layout(), self.middle):         # 从里往外一次排好，不一层一层地往外挪
            layout.invalidate()
            layout.activate()
        for button, press in zip((self.go, self.second), self._buttons()):
            button.setVisible(press is not None and (not other or press.do == "stop_all"))
            if press is not None:
                button.show_press(press)
        self.small.say(view.small if view.id != "help" else "")
        self.timed.setVisible(self.asks_where and view.id in BASICS and not (view.id == "done" and view.then))     # 教新手那一屏本来就满，不为它多占一行
        self.small_row.setVisible(not (self.small.isHidden() and self.timed.isHidden()))
        if self.tells(view):
            self.line_tested.show_told(self.told)
        self.line_tested.setVisible(self.tells(view) and not listing)            # 点开的清单上自己写着有几样
        self.foot.setVisible(view.id == "help" and not side)
        self.other_link.setVisible(view.others)

    def _fill_cards(self) -> None:
        """清单摊着的时候，别的都先让开。"""
        self.cards_told.dress(face="body" if self.width() < NARROW_W else "line")          # 窄的时候小一号，少滚一点
        self._clear(t("cards.title" if self.listed is not None else "cards.none"))

    def _fill_ask(self) -> None:
        """先问的那几样摊着的时候，也是。"""
        _press, rows, _lang = self.asking
        high = all(row.id == "s.kind" for row in rows)           # 骑在背上的坐骑照录制的高度飞
        self._clear(t("tested.sheet_title" if not rows else "tested.ask_kind" if high else "tested.ask_title"))
        self.line.say("" if rows else t("tested.sheet_why"))

    def _clear(self, title: str) -> None:
        self.title.setText(title)
        self.title.dress(ink="text")
        self.pill.show()
        for widget in (self.line, self.lead, self.ticks_row, self.options, self.game_one, self.game_two, self.risk, self.then_card, self.steps, self.extra, self.month, self.kept, self.others,
                       self.pack, self.stages, self.progress, self.unclear, self.stay_card, self.cells, self.latest, self.high, self.note, self.recent, self.rows_tested, self.basics, self.small_row, self.line_tested, self.foot, self.todo, self.where_row, self.desk_row):
            widget.hide()
        for button, press in zip((self.go, self.second), self._buttons()):
            button.setVisible(press is not None)
            if press is not None:
                button.show_press(press)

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
        across = 2 if len(options) > 3 and not any(one.note for one in options) else 1          # 四项一行一个，窄的小窗里最后一项就要滚下去才看得见
        self.options_box.setColumnStretch(0, 1)
        self.options_box.setColumnStretch(1, across - 1)
        for n, one in enumerate(options):
            button = Choice(one.name, one.note, one.tag, left=True, best=one.best)
            button.clicked.connect(lambda _=False, one=one: self.offer and self.ask(Press(one.name, one.do, one.arg)))
            self.options_box.addWidget(button, n // across, n % across)
            self.option_buttons.append(button)

    def _fill_basics(self, view) -> None:
        for button, choice in zip(self.maps, view.choices):
            button.value = choice.value
            button.show_choice(choice.name, choice.note, choice.picked)
        self._point(self.found, self.facts.on_found if self.facts.on_found != "catch" or catch_skips.READY else "go")      # 还没放出来的那一格不在上面，点过去会报错
        self.catch_note.say(t(catch_note(find()), maps=_no_terrain()) if self.facts.on_found == "catch" else "")

    @staticmethod
    def _point(strip, key) -> None:
        if key and strip.current_key() != key:
            strip.blockSignals(True)
            strip.set_current(key)
            strip.blockSignals(False)

    def _fill_where(self, view) -> None:
        """在哪里跑，什么时候都写着，点一下就换；正在跑的时候点了，外壳会说先停下。正问着他选哪一种的、几步里自己带着退路的，不摆两遍。"""
        facts = self.facts
        maps = view.id in BASICS
        if (seat := self.where_in if maps else self.where_out).indexOf(self.where_box) < 0:
            seat.addWidget(self.where_box)
            if maps:
                # 换了父控件，Qt 会把这几项排到最后。按看到的先后走完地图、桌面，再选发现以后怎么办。
                before = self.maps[-1]
                for button in (*self.where.card.values(), self.desk_row.go):
                    QWidget.setTabOrder(before, button)
                    before = button
        self.where.show_where(facts, slim=not maps)
        self.where_row.setVisible(self.asks_where and view.stay is None and facts.where is not None and not (view.id == "first" and view.step == 1) and not view.todo)
        self.desk_row.show_left(facts, self.asks_where and (view.id in BASICS or view.id == "first" and facts.where == "desk"))          # 第一次弄到一半、退回自己桌面的，后台多半还开着

    def _fill_mini(self, view) -> None:
        flying = view.id in FLYING and view.pct is not None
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
                words = (t("start.mini_unclear", eta=eta, n=len(self.facts.unclear)) if known and view.unclear else
                         t("start.mini" if known else "start.mini_first", eta=eta, height=height, found=found))
        self.mini_line.setVisible(bool(words))
        self.mini_line.say(words)
        press = view.main
        if view.id in ("first", "asked") or press is not None and press.do == "look_game" or press is not None and press.do in ("show_risk", "pick_where", "pick_hotkey"):
            press = Press(t("start.mini_more"), "enlarge", self, "plain")                  # 要看着说明一步步做，小条里放不下
        self.mini_go.setVisible(press is not None)
        if press is not None:
            self.mini_go.show_press(press)
        self.mini_more.setVisible(bool(view.steps) or view.extra is not None and not press.on)               # 大按钮点不动、「马上放手」在底下的，放大了才看得见
        self.mini_back.setVisible(view.id in ("away", "pause") and view.second is not None and view.second.do == "go_game")

    # ---- 按 ----
    def _press(self, button: BigButton) -> None:
        """字刚换过的那一会儿点了不算：界面卡一下的时候，手冲着「开始」去，按下去已经是「停止」了。"""
        again = (self.facts is not None and self.facts.leave == "stop" and button.press is not None
                 and button.press.do in ("stop_all", "leave_now"))
        if (self.settled or self.stay and button is not self.second or again) and button.press is not None and button.press.do:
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
    SHORT = 196                            # 比这还矮，下面又写着捡蛋那一行的，「看过多少」那句也收起来

    def __init__(self):
        super().__init__()
        self.count, self.since = Text(face="today", ink="found", wrap=False), Text("", "note", "text2", wrap=False)
        self.likely, self.doubted, self.unsure = Link(), Link(), QWidget()
        self.likely.clicked.connect(lambda: self.ask(Press("", "see_likely")))
        self.doubted.clicked.connect(lambda: self.ask(Press("", "see_doubted")))
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(self.count)
        top.addWidget(self.since, 0, Qt.AlignmentFlag.AlignBottom)
        top.addStretch(1)
        self.history = Link(t("today.history"))
        self.history.clicked.connect(lambda: self.ask(Press("", "see_block", "history")))   # 只翻页，不把刚结束的任务翻篇
        top.addWidget(self.history, 0, Qt.AlignmentFlag.AlignVCenter)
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
        return feed.today, feed.doubted, self.unsure_ones(feed), feed.places, feed.eggs, feed.daily_here, feed.facts.phase, renew_left(feed.facts.now), frozenset(one.id for one in feed.facts.fresh)

    @staticmethod
    def unsure_ones(feed: Feed) -> int:
        """没看清、但像真的有几只。简易里正跑着的时候不提：软件在一趟的最后自己会飞过去看清楚。跑完了还在的，就是没看成，要说。"""
        return feed.facts.likely if feed.advanced or feed.facts.phase == "idle" else 0

    def fill(self, feed: Feed) -> None:
        finds = [one for one in feed.today if not one.wrong]
        self.list.itemDelegate().fresh = frozenset(one.id for one in feed.facts.fresh)
        self.count.setText(t("today.count", n=len(finds)))
        self.empty.setText(t("today.recording" if feed.facts.phase == "run" else "today.empty"))
        self.count.dress(ink="found" if finds else "text")
        here, soon = sum(not one.over for one in finds), renew_left(feed.facts.now, short=True)
        self.since.setText(t("today.here", k=here, left=soon) if here < len(finds) else t("today.renew", left=soon))
        self.since.setToolTip(t("found.renew", left=renew_left(feed.facts.now)))
        likely = self.unsure_ones(feed)
        for link, key, count in ((self.likely, "likely", likely), (self.doubted, "doubted", feed.doubted)):
            link.setText(t(f"today.{key}", n=count))
            link.setVisible(count > 0)
        self.unsure.setVisible(likely + feed.doubted > 0)
        self.places.say(feed.places)
        self.eggs.say("" if feed.daily_here else t("today.eggs", where="、".join(t("today.eggs_at", map=MAPS[region], n=n) for region, n in feed.eggs)) if feed.eggs else t("today.no_eggs"))
        self.pick.setVisible(not feed.daily_here)               # 下面那一小块写着蛋，也能点去捡。他自己把那一块收起来了，这一行就还在
        for widget, on in ((self.empty, not finds), (self.gap, not finds), (self.list, bool(finds))):
            widget.setVisible(on)
        self._hint()
        self.list.show_rows(finds)
        self.list.viewport().update()

    def _hint(self) -> None:
        listed = not self.list.isHidden()
        # 时间写到分钟时会更长，窄窗优先保住只数和换新时间。
        left, _, right, _ = look.PANEL_PAD
        self.history.setVisible(self.width() >= left + right + 24 + sum(w.sizeHint().width() for w in (self.count, self.since, self.history)))
        self.tip.setVisible(listed and self.height() >= self.TIGHT)
        self.places.setVisible(bool(self.places.text()) and not (listed and not self.eggs.isHidden() and self.height() < self.SHORT))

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
                     t(f"last.{run.route if run.route in ('eggs', 'goto', 'chest', 'auto', 'look') else 'own'}", min=minutes))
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
        return facts.watch, facts.phase, facts.testing, facts.flown, facts.link, facts.where

    def fill(self, feed: Feed) -> None:
        facts = feed.facts
        watch, running = facts.watch, facts.phase not in ("idle", "count")
        if running:                                             # 游戏还在打开、只是量一次的时候，不能写「正在跑图」，和状态条对不上
            going = facts.phase in ("run", "pause") and not facts.testing
            words = t("watch.busy_soon" if not going else "watch.busy_hunt" if facts.flown == "hunt" else "watch.busy")
        elif watch.on:                                          # 看不见游戏、认不出位置时，和状态条说同一句。状态条可能正说着更要紧的，不能照抄它
            words = blind(facts) or t("watch.on", time=f"{watch.since:%H:%M}") + "。"
        else:
            words = t("watch.note_back" if facts.where == "back" else "watch.note_desk")
        self.words.setText(words)
        self.on.setChecked(watch.on and not running)
        self.on.setEnabled(not running)
