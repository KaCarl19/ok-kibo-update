"""「挂机单子」一页：几点开始、依次做什么、碰到特殊奇波怎么办、做完关不关机；和首页上那一小块。约定见 docs/spec/chain.md。

能加哪几样照 chain_kinds.KINDS 摆，这里不认得哪一样是哪一样。正在做的、停着的、刚做完的都照 chain_run.Now 画，两处同一份。
不按任何键，也不自己开始：按了什么发给外壳（shell_chain）。第一次要点头的，说明就在这一块里摊开，他点了同意才记。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QApplication, QCheckBox, QFrame, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget
from ok.ui.qt.kit.layout import FlowLayout
from ok.ui.qt.kit.tabs import TabStrip

from src.kibo import chain, chain_save, consent, maintenance, side_way
from src.kibo.capture_cards import TINTS
from src.kibo.capture_plan import Refused
from src.kibo.records import BEIJING
from src.kibo.run_index import BOTH
from src.ui import actions, chain_kinds as kinds, chain_run, look
from src.ui.chain_kinds import KINDS
from src.ui.chain_run import Now, left_words, look_back, when_words
from src.ui.panels import Body, Button, Feed, Link, Text, repolish
from src.ui.panels.p_auto import number, show_number
from src.ui.panels.p_home import BigButton, glyph_of
from src.ui.panels.p_set import Ask, Line, Setting, choose, put, small
from src.ui.texts import t
from src.ui.ui_state import Button as Press

MAPS = ((BOTH, "start.map_both"), ("新芽山谷", "start.map_xysg"), ("弗利斯城邦", "start.map_fls"))
MINUTES = tuple(range(0, 60, 5))
MARKS = {"done": ("check", "good"), "failed": ("x", "bad"), "part": ("pause", "text3"), "gone": ("x", "text3"), "skipped": ("chevron-right", "text3"), "halted": ("stop", "text3"), "doing": ("play", "accent"), "stuck": ("pause", "warn"), "next": ("timer", "text3"), "tried": ("refresh", "text3"), "left": ("star", "accent")}       # 一行前面画什么，不只靠颜色分
WHO = {chain.EGG: actions.PICKING, chain.CHEST: actions.CHESTING, chain.HUNT: actions.HUNTING}
FOLD = 120                             # 问话的时候，上面剩不到这么高就先让开
WIDE = 880                             # 窗口再宽，这一页也只用左边这么宽：拉长了，名字在左、按钮在最右，对不上是哪一行


def first_words(kind: str, f) -> str:
    """第一次用要点头的那段说明。和各自那一页上问的是同一段，原文不改。"""
    if kind == chain.HUNT:
        from src.tasks.hunt_hands import FIRST
        from src.ui.panels.p_hunt import stop_key
        return FIRST + ("\n\n" + t("hunt.first_desk", key=stop_key(f)) if f.where == "desk" else "")
    if kind == chain.EGG:
        from src.ui.egg_layer import first_words as eggs
        return eggs("", 0)
    fights = actions.fights()
    return t("daily.first_chest", beset=t("daily.beset_hit" if fights else "daily.beset_leave"), far=t("daily.far_chest" if side_way.able() else "daily.far_chest_up"), mimic=t("daily.first_leave"))


# ---- 正在做的、刚做完的：两处共用 ----
class Step(QWidget):
    """单子上的一行：图案、叫什么、做成什么样。"""

    def __init__(self):
        super().__init__()
        self.mark, self.name, self.note = QLabel(), Text(face="body"), Text(face="small", ink="text2")
        self.mark.setFixedSize(18, 20)
        words = QVBoxLayout()
        words.setSpacing(0)
        words.addWidget(self.name)
        words.addWidget(self.note)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(self.mark, 0, Qt.AlignmentFlag.AlignTop)
        row.addLayout(words, 1)

    def show_step(self, one) -> None:
        name, ink = MARKS[one.state]
        self.mark.setPixmap(glyph_of(name, ink, 16, self.devicePixelRatioF()))
        self.name.setText(one.name)
        self.name.dress(ink="text2" if one.state in ("next", "skipped", "halted", "tried") else "text")
        self.note.say(one.note)
        self.setAccessibleName("，".join(filter(None, (one.name, t(f"chain.how_{one.state}"), one.note))))


class Board(QWidget):
    """整张单子现在怎样：一句标题、一句说明、一行一样、几个按钮。"""

    def __init__(self, ask, face: str = "line", rolls: bool = False):
        """rolls：一行一行的那一截自己滚，标题和按钮一直在（首页那一小块、小窗）。"""
        super().__init__()
        self.ask, self.steps, self.buttons, self.presses, self.at = ask, [], [], (), None
        self.settled = actions.Settled()
        self.title, self.line = Text(face=face), Text(face="small", ink="text2")
        self.title.setObjectName("strong")
        self.list, self.foot = QVBoxLayout(), QWidget()
        self.list.setSpacing(6)
        self.flow = FlowLayout(self.foot, spacing=8)
        for _ in range(4):
            button = Button(size="small")
            button.clicked.connect(lambda _=False, i=len(self.buttons): self._press(i))
            self.buttons.append(button)
            self.flow.addWidget(button)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(6)
        column.addWidget(self.title)
        column.addWidget(self.line)
        self.area = QScrollArea() if rolls else None
        if rolls:
            inside, inner = QWidget(), QVBoxLayout()
            inside.setObjectName("inside")
            inside.setLayout(inner)
            inner.setContentsMargins(0, 0, 4, 0)
            inner.addLayout(self.list)
            inner.addStretch(1)
            self.area.setWidgetResizable(True)
            self.area.setFrameShape(QFrame.Shape.NoFrame)
            self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.area.setWidget(inside)
            column.addWidget(self.area, 1)
        else:
            column.addLayout(self.list)
        column.addWidget(self.foot)

    def _press(self, i: int) -> None:
        """按钮上的字刚换过的那一会儿点了不算：冲着「跳过」去的，按下去可能已经是「不做了」。"""
        if self.settled and i < len(self.presses):
            self.ask(self.presses[i])

    def show_now(self, now) -> None:
        self.title.say(now.title)
        self.title.dress(ink=now.tone)
        self.line.say(now.line)
        while len(self.steps) < len(now.rows):
            self.steps.append(Step())
            self.list.addWidget(self.steps[-1])
        for i, step in enumerate(self.steps):
            step.setVisible(i < len(now.rows))
            if i < len(now.rows):
                step.show_step(now.rows[i])
        if self.area is not None and (at := next((i for i, one in enumerate(now.rows) if one.state in ("doing", "stuck")), None)) != self.at:
            self.at = at                                       # 换到下一样了，滚到看得见它。他自己滚去看别的，不拽回来
            if at is not None:
                self.area.widget().layout().activate()
                self.area.ensureWidgetVisible(self.steps[at], 0, 8)
        self.presses = now.presses
        self.settled.show(tuple((press.text, press.do) for press in now.presses) or None)
        self.foot.setVisible(bool(now.presses))
        for i, button in enumerate(self.buttons):
            button.setVisible(i < len(now.presses))
            if i < len(now.presses):
                press = now.presses[i]
                button.setText(press.text)
                button.set_variant("primary" if press.tone == "primary" else "secondary")
                button.setEnabled(press.on)


# ---- 排单子 ----
class Grip(QLabel):
    """按住往上、往下拖。键盘用旁边的两个箭头，一样能换。"""

    def __init__(self, panel, row):
        super().__init__()
        self.panel, self.row = panel, row
        self.setFixedSize(20, 30)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip(t("chain.grip"))

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.panel.hold(self.row.index)

    def mouseMoveEvent(self, event) -> None:
        self.panel.carry(event.globalPosition().toPoint())

    def mouseReleaseEvent(self, _event) -> None:
        self.panel.hold(None)


class ItemRow(QFrame):
    """排进去的一样：拖的地方、第几、叫什么、去哪张图或者打几小时、往上往下、去掉。"""

    def __init__(self, panel, index: int):
        super().__init__()
        self.setObjectName("item")
        self.panel, self.index = panel, index
        self.grip, self.number, self.name = Grip(panel, self), Text(f"{index + 1}.", "body", "text2", wrap=False), Text(face="panel", wrap=False)
        self.name.setMinimumWidth(76)
        self.map = choose([t(name) for _value, name in MAPS], lambda i: panel.change(self.index, map=MAPS[i][0]))
        self.hours = choose([t("chain.hours_n", n=n) for n in chain.HOURS], lambda i: panel.change(self.index, hours=chain.HOURS[i]))
        self.map.setAccessibleName(t("chain.which_map"))
        self.hours.setAccessibleName(t("chain.how_long"))
        self.up, self.down, self.drop = (Button(icon=icon, variant="subtle", size="small", name=t(f"chain.{key}")) for icon, key in (("chevron-up", "up"), ("chevron-down", "down"), ("x", "drop")))
        for button, act in ((self.up, lambda: panel.shift(self.index, self.index - 1)), (self.down, lambda: panel.shift(self.index, self.index + 1)), (self.drop, lambda: panel.take_out(self.index))):
            button.setToolTip(button.accessibleName())
            button.setFixedWidth(30)
            button.clicked.connect(act)
        self.what, self.copy = Text(face="small", ink="text2"), Link(t("chain.hunt_copy"))
        self.copy.clicked.connect(lambda: panel.change(self.index, order=panel.hunt_order()))
        top = QHBoxLayout()
        top.setSpacing(6)
        for widget in (self.grip, self.number, self.name, self.map, self.hours):
            top.addWidget(widget)
        top.addStretch(1)
        for button in (self.up, self.down, self.drop):
            top.addWidget(button)
        self.under = QWidget()
        under = QHBoxLayout(self.under)
        under.setContentsMargins(26, 0, 0, 0)
        under.setSpacing(12)
        under.addWidget(self.what, 1)
        under.addWidget(self.copy)
        column = QVBoxLayout(self)
        column.setContentsMargins(6, 5, 6, 5)
        column.setSpacing(0)
        column.addLayout(top)
        column.addWidget(self.under)

    def show_item(self, item, count: int, bad: bool, held: bool) -> None:
        kind = KINDS[item.kind]
        self.grip.setPixmap(glyph_of("grip", "text3", 16, self.devicePixelRatioF()))
        self.name.setText(kind.name)
        self.map.setVisible(not kind.hours)
        self.hours.setVisible(kind.hours)
        put(self.map, next(i for i, (value, _name) in enumerate(MAPS) if value == item.map))
        put(self.hours, chain.HOURS.index(item.hours))
        words = kinds.hunt_words(item) if kind.hours else ""
        self.what.setText(t("chain.hunt_same", what=words) if words else t("chain.hunt_none"))
        self.copy.setVisible(kind.hours and self.panel.hunt_order() != item.order)
        self.under.setVisible(kind.hours)
        self.up.setEnabled(self.index > 0)
        self.down.setEnabled(self.index < count - 1)
        for name, on in (("bad", bad), ("held", held)):
            if self.property(name) != on:
                self.setProperty(name, on)
                repolish(self)


class Lack(QWidget):
    """差的一样：差什么，一个按钮去补。"""

    def __init__(self, act):
        super().__init__()
        self.trouble, self.words, self.go = None, Text(face="small", ink="warn"), small("", lambda: act(self.trouble))
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        row.addWidget(self.words, 1)
        row.addWidget(self.go)

    def show_lack(self, one) -> None:
        self.trouble = one
        self.words.setText(one.words if one.at is None else t("chain.lacks_at", n=one.at + 1, words=one.words))
        self.go.setVisible(one.press is not None)
        if one.press is not None:
            self.go.setText(one.press.text)
            self.go.name_it(f"{one.press.text}：{one.words}")


class ChainPanel(Setting):
    """排单子；有单子在做的时候换成它现在怎样。"""

    def __init__(self):
        super().__init__()
        left, _top, right, low = look.PANEL_PAD
        self.box.setContentsMargins(left, 6, right, low)
        self.held, self.refused, self._drawn = None, "", None
        self.settled = actions.Settled()
        self.now_card = QFrame()
        self.now_card.setObjectName("card")
        self.board = Board(self.ask, "step")
        inside = QVBoxLayout(self.now_card)
        inside.setContentsMargins(14, 10, 14, 12)
        inside.addWidget(self.board)
        column = self.roll()
        self.area = self.box.itemAt(0).widget()
        column.addWidget(self.now_card)
        self.form = QWidget()
        column.addWidget(self.form)
        column.addStretch(1)
        form = QVBoxLayout(self.form)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(look.ROW_GAP)
        self._make_ready(form)
        self._make_when(form)
        self._make_items(form)
        self._make_until(form)
        self._make_rest(form)
        self._make_past(form)
        self._make_bottom()
        self.paint_style()

    @staticmethod
    def _flow(*widgets) -> QWidget:
        holder = QWidget()
        flow = FlowLayout(holder, spacing=8)
        for widget in widgets:
            flow.addWidget(widget)
        return holder

    def _make_ready(self, form) -> None:
        form.addWidget(Text(t("chain.ready"), "panel"))
        self.presets = {key: small(t(f"chain.preset_{key}"), lambda key=key: self.use(key), "tonal") for key in chain.PRESETS}
        form.addWidget(self._flow(*self.presets.values()))

    def _make_when(self, form) -> None:
        self.when, self.hour = TabStrip(), choose([f"{n}" for n in range(24)], lambda _i: self._set_time())
        self.minute = choose([f"{n:02}" for n in MINUTES], lambda _i: self._set_time())
        self.hour.setAccessibleName(t("chain.hour"))
        self.minute.setAccessibleName(t("chain.minute"))
        for key in ("at", "now"):
            self.when.add_tab(key, t(f"chain.start_{key}")).setAccessibleName(f"{t('chain.start_title')}：{t(f'chain.start_{key}')}")
        self.when.current_changed.connect(lambda key: self.keep(at="" if key == "now" else self._time()))
        self.four = small(t("chain.start_four"), lambda: self.keep(at=chain.FOUR), "subtle")
        self.colon = Text(":", "panel", wrap=False)
        self.colon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.colon.setFixedHeight(32)                           # 旁边两个框高 36，字面上冒号偏低一点才像在中间
        self.colon.setContentsMargins(0, 4, 0, 0)
        form.addWidget(Text(t("chain.start_title"), "panel"))
        form.addWidget(self._flow(self.when, self.hour, self.colon, self.minute, self.four))
        self.when_note = Text(face="small", ink="text2")
        form.addWidget(self.when_note)

    def _make_items(self, form) -> None:
        form.addWidget(Text(t("chain.items_title"), "panel"))
        self.empty, self.rows = Text(t("chain.items_none"), "small", "text2"), []
        self.items = QVBoxLayout()
        self.items.setSpacing(6)
        form.addWidget(self.empty)
        form.addLayout(self.items)
        self.adds = {}
        for id, kind in KINDS.items():
            button = self.adds[id] = small(kind.name, lambda id=id: self.add(id))
            button.set_icon("plus")
            button.name_it(f"{t('chain.add')}：{kind.name}")
        self.full = Text(face="small", ink="text2", wrap=False)
        form.addWidget(self._flow(*self.adds.values(), self.full))

    def _make_until(self, form) -> None:
        """做几遍：只做一遍，或者一直循环到几号几点。"""
        self.laps, self.day = TabStrip(), choose(self._days(), lambda _i: self._set_until())
        self.day.setSizeAdjustPolicy(self.day.SizeAdjustPolicy.AdjustToContents)
        self.until_hour = choose([f"{n}" for n in range(24)], lambda _i: self._set_until())
        self.until_minute = choose([f"{n:02}" for n in MINUTES], lambda _i: self._set_until())
        for widget, name in ((self.day, "day"), (self.until_hour, "hour"), (self.until_minute, "minute")):
            widget.setAccessibleName(f"{t('chain.laps_until')}：{t(f'chain.{name}')}")
        for key in ("once", "until"):
            self.laps.add_tab(key, t(f"chain.laps_{key}")).setAccessibleName(f"{t('chain.laps_title')}：{t(f'chain.laps_{key}')}")
        self.laps.current_changed.connect(lambda key: self.keep(until="" if key == "once" else self._usual_until()))
        self.until_note = Text(face="small", ink="text2")
        self.until_colon = Text(":", "panel", wrap=False)
        self.until_colon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.until_colon.setFixedHeight(32)
        self.until_colon.setContentsMargins(0, 4, 0, 0)
        form.addWidget(Text(t("chain.laps_title"), "panel"))
        form.addWidget(self._flow(self.laps, self.day, self.until_hour, self.until_colon, self.until_minute))
        form.addWidget(self.until_note)

    def _make_cards(self, form) -> None:
        """选了「自动抓」才露：最高用到哪种、一只几张、整张单子几张。幻彩卡不在里面。"""
        self.cards, self.cards_note = QWidget(), Text(face="small", ink="text2")
        self.cap = choose(TINTS, lambda i: self.keep(cap=i))
        self.each = number(1, 1, chain.EACH_MOST, 1, lambda n: self.keep(each=int(n)))
        self.total = number(1, 1, chain.TOTAL_MOST, 1, lambda n: self.keep(total=int(n)))
        self.names = Link(t("cards.change"))
        self.names.clicked.connect(lambda: self.ask(Press("", "cards_change")))
        column = QVBoxLayout(self.cards)
        column.setContentsMargins(0, 2, 0, 0)
        column.setSpacing(4)
        for key, widget in (("cap", self.cap), ("each", self.each), ("total", self.total)):
            words = t(f"chain.cards_{key}")
            widget.setAccessibleName(words)
            column.addWidget(Line(words, widget))
        column.addWidget(self.cards_note)
        column.addWidget(self.names)
        form.addWidget(self.cards)

    def _make_past(self, form) -> None:
        """上一张单子的结果，点「知道了」以后还找得到。"""
        self.past_link, self.past, self.past_open = Link(t("chain.past")), Board(self.ask, "step"), False
        self.past_link.clicked.connect(self._turn_past)
        form.addWidget(self.past_link)
        form.addWidget(self.past)

    def _make_rest(self, form) -> None:
        self.special, self.special_note = TabStrip(), Text(face="small", ink="text2")
        self.catch = TabStrip()                                # 先选记位置还是去抓；记位置的再选记完怎么办
        for key in ("mark", "catch"):
            self.catch.add_tab(key, t(f"chain.catch_{key}")).setAccessibleName(f"{t('chain.special_title')}：{t(f'chain.catch_{key}')}")
        self.catch.current_changed.connect(lambda key: self.keep(special=chain.CATCH if key == "catch" else chain.ON))
        for key in (chain.ON, chain.NEXT, chain.WAIT):
            self.special.add_tab(key, t(f"chain.special_{key}")).setAccessibleName(f"{t('chain.special_title')}：{t(f'chain.special_{key}')}")
        self.special.current_changed.connect(lambda key: self.keep(special=key))
        form.addWidget(Text(t("chain.special_title"), "panel"))
        self.catch_row, self.special_row = self._flow(self.catch), self._flow(self.special)
        for widget in (self.catch_row, self.special_row, self.special_note):
            form.addWidget(widget)
        self._make_cards(form)
        self.offs = QWidget()
        column = QVBoxLayout(self.offs)
        column.setContentsMargins(0, 4, 0, 0)
        column.setSpacing(2)
        self.off, self.off_any = QCheckBox(t("chain.off_box")), QCheckBox(t("chain.off_any"))
        self.off_note, self.any_note = Text(t("chain.off_note"), "small", "text2"), Text(t("chain.off_any_note"), "small", "text2")
        self.off.clicked.connect(lambda on: self.keep(off=bool(on), off_anyway=bool(on) and self.plan.off_anyway))
        self.off_any.clicked.connect(lambda on: self.keep(off_anyway=bool(on)))
        for widget, indent in ((self.off, 0), (self.off_note, 24), (self.off_any, 24), (self.any_note, 48)):
            holder = QHBoxLayout()
            holder.setContentsMargins(indent, 0, 0, 0)
            holder.addWidget(widget)
            column.addLayout(holder)
        form.addWidget(self.offs)

    def _make_bottom(self) -> None:
        self.under = QWidget()
        column = QVBoxLayout(self.under)
        column.setContentsMargins(0, 4, 0, 0)
        column.setSpacing(5)
        self.short, self.lacks = Text(face="small", ink="warn"), [Lack(self.fix) for _ in range(4)]          # 一次最多摊四条，补好一条，后面的跟上来
        self.go, self.foot = BigButton(48, (18, 16, 15, 14)), Text(face="small", ink="text2")
        self.go.clicked.connect(self._go)
        for widget in (self.short, *self.lacks, self.go, self.foot):
            column.addWidget(widget)
        self.question = Ask()
        self.box.addWidget(self.under)
        self.box.addWidget(self.question)

    def css(self) -> str:
        return super().css() + f"""
            QLabel#strong {{font-weight:600;}}
            QFrame#item {{background:{look.color('soft')}; border:1px solid {look.color('line')}; border-radius:{look.RADIUS['card']}px;}}
            QFrame#item[bad="true"] {{border-color:{look.color('warn')};}}
            QFrame#item[held="true"] {{border-color:{look.color('accent')};}}
            Button#stopNow, Button#bigGo {{border-radius:{look.RADIUS['card']}px;}}"""

    def minimumSizeHint(self) -> QSize:
        return QSize(320, 300)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        left, _top, right, low = look.PANEL_PAD
        self.box.setContentsMargins(left, 6, max(right, self.width() - WIDE), low)
        self._make_room()

    # ---- 存着的那张 ----
    def _prefs(self):
        return getattr(self.mode(), "prefs", None)

    def _past(self):
        """上一张单子的结果，存着的样子。没有是 None。"""
        saved = prefs.data.get("chain_past") if (prefs := self._prefs()) is not None else None
        return saved if isinstance(saved, dict) else None

    @property
    def plan(self) -> chain.Plan:
        """上回排的那张。没排过的是空单子，时间先写着 4:05。"""
        prefs = self._prefs()
        saved = prefs.data.get("chain") if prefs is not None else getattr(self, "_loose", None)
        plan = chain.Plan.of(saved, kinds.known()) if saved is not None else chain.Plan()
        return plan if plan.special != chain.CATCH or kinds.can_catch() else replace(plan, special=chain.ON)          # 换到外服、关了总开关的：当「只记位置」

    def keep(self, **values) -> None:
        """改了一样，记一次。"""
        row = replace(self.plan, **values).row()
        if (prefs := self._prefs()) is not None:
            prefs.put(chain=row)
        else:
            self._loose = row
        self.refused = ""
        self._hush()
        self.sync()

    def hunt_order(self) -> dict:
        """「反复打奇波」那一页现在填着的单子。"""
        from src.ui.panels.p_hunt import Draft
        prefs = self._prefs()
        draft = Draft.of(prefs.data.get("hunt") if prefs is not None else None)
        return draft.row() if draft.wants else {}

    def _filled(self, items) -> tuple:
        """要自己的单子的那几样，还空着的抄上那一页现在的。"""
        return tuple(replace(one, order=self.hunt_order()) if KINDS[one.kind].hours and not one.order else one for one in items if one.kind in kinds.known())

    # ---- 排 ----
    def use(self, key: str) -> None:
        plan = chain.PRESETS[key]
        self.keep(at=plan.at, items=self._filled(plan.items), off=plan.off and chain.OFF, off_anyway=False, until="")

    def add(self, kind: str) -> None:
        if len(self.plan.items) < chain.MOST:
            self.keep(items=(*self.plan.items, *self._filled((chain.Item(kind),))))

    def take_out(self, index: int) -> None:
        self.keep(items=tuple(one for i, one in enumerate(self.plan.items) if i != index))
        self._stay()

    def shift(self, index: int, to: int) -> None:
        items = list(self.plan.items)
        if 0 <= index < len(items) and 0 <= to < len(items) and index != to:
            items.insert(to, items.pop(index))
            row, held = self.rows[to], self.isAncestorOf(QApplication.focusWidget()) if QApplication.focusWidget() is not None else False
            self.keep(items=tuple(items))
            if held:                                            # 键盘跟着挪走的那一样，能接着往下按
                next((button for button in ((row.up, row.down) if to < index else (row.down, row.up)) if button.isEnabled()), row.drop).setFocus()

    def change(self, index: int, **values) -> None:
        self.keep(items=tuple(replace(one, **values) if i == index else one for i, one in enumerate(self.plan.items)))

    def hold(self, index) -> None:
        self.held = index
        self._drawn = None
        self.sync()

    def carry(self, at) -> None:
        """拖到哪一行上，就和那一行换。按住的是哪一样另外记着：行还是那几行，换的是里面写的。"""
        if self.held is None:
            return
        shown = self.rows[:len(self.plan.items)]
        to = next((i for i, row in enumerate(shown) if row.mapFromGlobal(at).y() < row.height()), len(shown) - 1)
        if to != self.held:
            index, self.held = self.held, to
            self.shift(index, to)

    def _time(self) -> str:
        return f"{max(0, self.hour.currentIndex()):02}:{MINUTES[max(0, self.minute.currentIndex())]:02}"

    def _set_time(self) -> None:
        self.keep(at=self._time())

    def _usual_until(self) -> str:
        """刚选上循环时先写着的：三天以后的凌晨 4 点，那一批做完正好停。"""
        when = datetime.now(BEIJING) + timedelta(days=3)
        return when.replace(hour=4, minute=0).strftime(chain.UNTIL)

    def _set_until(self) -> None:
        when = self._first_day() + timedelta(days=max(0, self.day.currentIndex()))
        self.keep(until=when.replace(hour=max(0, self.until_hour.currentIndex()), minute=MINUTES[max(0, self.until_minute.currentIndex())]).strftime(chain.UNTIL))

    @staticmethod
    def _first_day() -> datetime:
        """「循环到」那一格的头一天：今天。"""
        return datetime.now(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)

    def _days(self) -> list:
        days = [self._first_day() + timedelta(days=i) for i in range(chain.DAYS + 1)]
        return [t("chain.day_is", date=t("chain.date", month=day.month, day=day.day), week=t(f"chain.week_{day.weekday()}")) for day in days]

    def _turn_past(self) -> None:
        self.past_open = not self.past_open
        self._drawn = None
        self.sync()

    # ---- 差什么、开始 ----
    def fix(self, trouble) -> None:
        press = trouble.press
        if press.do != "chain_nod":
            self.ask(press)
            return
        kind = press.arg

        def yes() -> None:
            who = WHO[kind]
            kept = actions.nod(*who)
            if kept and kind != chain.HUNT and actions.fights():
                consent.agree(*actions.CLEARING)                # 刚看的那段说明里写着，和「每天刷新」那一页一样
            self.refused = "" if kept else t("chain.not_kept")
            self.sync()
            self._stay()
        self.question.ask(first_words(kind, self.fed.facts), t("chain.agree"), t("chain.agree_no"), yes, self.sync, self.go)
        self.sync()

    def _go(self) -> None:
        if not (self.settled and self.go.isEnabled()):
            return
        plan = self.plan
        if plan.special != chain.CATCH:
            return self.ask(Press("", "chain_set", plan))
        try:
            listed = kinds.cards_list(plan, chain_save.new_id())
        except Refused as why:
            self.refused, self._drawn = str(why), None
            return self.sync()
        # 摊开给他看，点了同意才定。这里不替他点：头在外壳那一头，照他看到的这一份给
        self.question.ask(listed.text(kinds.card_rules().per_day), t("chain.cards_yes"), t("chain.agree_no"), lambda: self.ask(Press("", "chain_set", (plan, listed))), self.sync, self.go,
                          t("chain.cards_only"), lambda: self.ask(Press("", "chain_set", replace(plan, special=chain.ON))))
        self.sync()

    def _hush(self) -> None:
        self.question.otherwise = self.question.back = None
        self.question.drop()

    def _stay(self) -> None:
        """键盘留在这一块里，不然跳到「拿出去」上，再按一下回车整块就跑出去了。"""
        (self.go if self.go.isEnabled() and not self.go.isHidden() else self.when.item(self.when.current_key())).setFocus()

    # ---- 画 ----
    def sync(self) -> None:
        f, now = self.fed.facts, self.fed.chain or Now()
        if f is None:
            return
        plan, busy, asking = self.plan, now.on, not self.question.isHidden()
        if busy and asking:
            self._hush()
            asking = False
        clock = datetime.now(BEIJING)
        lacks = () if busy else (*kinds.troubles(plan, f, bool(plan.at)), *kinds.unset(plan, clock))
        alarm = chain.set_alarm(plan.at, clock, 0.) if plan.at else None
        drawn = now, plan, asking, lacks, self.held, self.refused, clock.hour, clock.minute, f.where, left_words(alarm.due) if alarm else "", str(self.hunt_order()), look.color("text"), self.devicePixelRatioF(), kinds.can_catch(), kinds.card_rules().per_day, self.past_open, str((self._past() or {}).get("ended", "")), clock.date(), chain.day_at(clock)          # 过了 4 点，上回留着的那几只就换掉了
        if drawn == self._drawn:
            return
        self._drawn = drawn
        self.now_card.setVisible(now.state != "idle")
        self.board.show_now(now)
        self.form.setVisible(not busy)
        self.under.setVisible(not busy and not asking)
        if not busy:
            self._draw_form(plan, f, alarm, clock, {one.at for one in lacks})
            self._draw_bottom(plan, f, alarm, clock, lacks)
        self._make_room()

    def _draw_form(self, plan, f, alarm, clock, bad) -> None:
        put(self.when, "at" if plan.at else "now")
        for widget in (self.hour, self.minute, self.colon, self.four):
            widget.setVisible(bool(plan.at))
        if plan.at:
            hour, minute = map(int, plan.at.split(":"))
            put(self.hour, hour)
            put(self.minute, min(range(len(MINUTES)), key=lambda i: abs(MINUTES[i] - minute)))
            self.four.setVisible(plan.at != chain.FOUR)
        self.when_note.say(t("chain.start_when", when=when_words(alarm.at, clock), left=left_words(alarm.due)) + t("chain.start_note") if alarm else "")
        while len(self.rows) < len(plan.items):
            self.rows.append(ItemRow(self, len(self.rows)))
            self.items.addWidget(self.rows[-1])
        for i, row in enumerate(self.rows):
            row.setVisible(i < len(plan.items))
            if i < len(plan.items):
                row.show_item(plan.items[i], len(plan.items), i in bad, i == self.held)
        self.empty.setVisible(not plan.items)
        room = len(plan.items) < chain.MOST
        for id, button in self.adds.items():
            button.setVisible(id in kinds.known())
            button.setEnabled(room)
        self.full.say("" if room else t("chain.full", n=chain.MOST))
        put(self.laps, "until" if plan.until else "once")
        for widget in (self.day, self.until_hour, self.until_colon, self.until_minute):
            widget.setVisible(bool(plan.until))
        if plan.until:
            first, ends = self._first_day(), plan.ends
            for i, name in enumerate(self._days()):            # 开着过了夜，头一天就往后挪
                if self.day.itemText(i) != name:
                    self.day.setItemText(i, name)
            put(self.day, min(chain.DAYS, max(0, (ends.date() - first.date()).days)))
            put(self.until_hour, ends.hour)
            put(self.until_minute, min(range(len(MINUTES)), key=lambda i: abs(MINUTES[i] - ends.minute)))
        self.until_note.say(t("chain.laps_note", when=when_words(plan.ends, None), days=chain.DAYS) if plan.until else "")
        catches = plan.special == chain.CATCH
        self.catch_row.setVisible(kinds.can_catch())
        put(self.catch, "catch" if catches else "mark")
        self.special_row.setVisible(not catches)
        self.cards.setVisible(catches)
        if catches:
            put(self.cap, plan.cap)
            show_number(self.each, plan.each)
            show_number(self.total, plan.total)
            _where, marks = kinds.who_catches(plan.items)
            self.cards_note.setText(t("chain.cards_note", n=kinds.card_rules().per_day) + (t("chain.cards_marks", names="、".join(marks)) if marks else "") + kinds.no_ground(plan.items))
        past = look_back(self._past())
        self.past_link.setVisible(past is not None and now_idle(self.fed.chain))
        self.past_link.setText(t("chain.past_shut" if self.past_open else "chain.past"))
        self.past.setVisible(past is not None and self.past_open and now_idle(self.fed.chain))
        if past is not None and self.past_open:
            self.past.show_now(past)
        if not catches:
            put(self.special, plan.special)
        ids = [one.kind for one in plan.items]
        later = any(KINDS[id].hours and chain.RUN in ids[:i] for i, id in enumerate(ids))
        self.special_note.say(t(f"chain.special_{plan.special}_note") + (t("chain.special_tier") if later else ""))
        self.offs.setVisible(chain.OFF)
        put(self.off, plan.off)
        self.off_note.say(t("chain.off_note_until" if plan.until else "chain.off_note"))
        put(self.off_any, plan.off_anyway)
        for widget in (self.off_any, self.any_note):
            widget.setVisible(plan.off)

    def _draw_bottom(self, plan, f, alarm, clock, lacks) -> None:
        self.short.say(t("chain.lacks", n=len(lacks)) if lacks and plan.items else "")
        for widget, one in zip(self.lacks, (*lacks[:len(self.lacks)], *[None] * len(self.lacks))):
            widget.setVisible(one is not None)
            if one is not None:
                widget.show_lack(one)
        text = t("chain.set_at", when=when_words(alarm.at, clock).partition("（")[0]) if alarm else t("chain.set_now")
        ready = all(one.key == "wait" for one in lacks)         # 只差资料还没看完的：点得动，外壳记着，看完自己定下来
        self.go.show_press(Press(text, "chain_set", None, "primary", ready))
        self.settled.show((text, ready))
        ahead = t("chain.laps_foot") if plan.until else self._ahead(plan, f, alarm, clock) + t("chain.once")
        warning = self._warning(plan, f, alarm, clock)
        note = self.refused or ahead + (t("chain.once_back") if chain_run.TRIES else "") + (t("chain.once_desk") if f.where == "desk" else "")
        self.foot.say("\n".join(filter(None, (warning, note))))
        self.foot.dress(ink="bad" if self.refused else "warn" if warning else "text2")

    @staticmethod
    def _warning(plan, f, alarm, clock):
        if not plan.items:
            return ""
        begin = alarm.at if alarm else clock
        if plan.ends is not None:
            return maintenance.warn(begin, plan.ends)
        minutes, unknown = kinds.total(plan, f, clock, begin)
        return maintenance.warn(begin, begin + timedelta(minutes=minutes), bool(unknown))

    @staticmethod
    def _ahead(plan, f, alarm, clock) -> str:
        """「大约 8:40 全部做完」。"""
        begin = alarm.at if alarm else clock
        minutes, unknown = kinds.total(plan, f, clock, begin)
        if not minutes:
            return ""
        end = begin + timedelta(minutes=minutes)
        return t("chain.ends_but" if unknown else "chain.ends", time=f"{end.hour}:{end:%M}", names="、".join(unknown))

    def _make_room(self) -> None:
        """问话的时候：上面那几块剩不下就先让开。"""
        left, top, right, low = self.box.getContentsMargins()
        need = 0 if self.question.isHidden() else self.question.heightForWidth(max(1, self.width() - left - right)) + self.box.spacing()
        self.area.setVisible(not need or self.height() - top - low - need >= FOLD)


def now_idle(now) -> bool:
    """没有单子在做，也没有刚做完、还没看过的。"""
    return now is None or now.state == "idle"


class ChainHome(Body):
    """首页那一小块：有单子在等、在做、停着、刚做完的时候才露。能拿出去当小窗。"""

    def __init__(self):
        super().__init__()
        self.board, self.see = Board(self.ask, rolls=True), Link(t("chain.see"))
        self.see.clicked.connect(lambda: self.ask(Press("", "see_chain")))
        column = QVBoxLayout(self)
        column.setContentsMargins(*look.PANEL_PAD)
        column.setSpacing(4)
        column.addWidget(self.board, 1)
        column.addWidget(self.see)
        self.paint_style()

    def css(self) -> str:
        return "QLabel#strong {font-weight:600;} QScrollArea, QWidget#inside {background:transparent; border:0;}"

    def cares(self, feed: Feed):
        return feed.chain, look.color("text"), self.devicePixelRatioF()

    def fill(self, feed: Feed) -> None:
        self.board.show_now(feed.chain or Now())


def at_home() -> bool:
    """首页那一小块现在摆不摆。"""
    from src.ui.chain_run import runner
    return runner().state != "idle"
