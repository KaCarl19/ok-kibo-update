"""自动抓特殊奇波那一块：用到哪种卡、几张，哪几种不抓只叫他来，哪几种指定用哪种卡。约定见 docs/spec/route-catch.md。

三项张数是跑图任务的设置，任务每投一张都现读，所以跑着也马上写。名单是 configs/kibo_skips.json，指定的卡是 configs/kibo_cards.json，改一下存一次，存不上就弹回去。
这里不按任何键，也不替人点头：点头在「开始跑图」那一块里，每一趟都要点。
"""
from __future__ import annotations

from dataclasses import dataclass, replace

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QApplication, QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QListView, QVBoxLayout, QWidget

from ok.ui.qt.kit import FlowLayout
from src.kibo import capture_plan, catch_cards, catch_skips
from src.kibo.capture_cards import KINDS as CARDS, TINTS
from src.kibo.catch_cards import MARKS, Pick, Picks
from src.kibo.catch_skips import KINDS, Row, Skips
from src.kibo.species_index import SPECIES
from src.ui import actions, look
from src.ui.panels import Button, Text
from src.ui.panels.p_auto import number, plan, show_number
from src.ui.panels.p_box import changed_at, row_of
from src.ui.panels.p_found import List, ROWS, _Paint
from src.ui.panels.p_hunt import face
from src.ui.panels.p_set import Ask, Line, Setting, choose, find, going, put, small
from src.ui.texts import t

SIDE, SHOW = 32, 5                     # 小图多大；找的时候列表露几行
ARROW = 50                             # 下拉里除了字还要多宽：左边空的、右边的箭头
WIDE, CELLS = 470, (38, 60)            # 这一块有这么宽，表头一行写得下；窄的、宽的，一个勾占多宽
SETTINGS = capture_plan.CAP, capture_plan.PER_DAY, capture_plan.EACH
ANY = "", *MARKS                       # 「哪种特殊」那一格的几项，空的是哪种都算
BY_POWER = tuple(sorted(CARDS, key=lambda key: CARDS[key].power))


@dataclass(frozen=True)
class Known:
    """能加进单子的一种。"""
    id: str
    name: str
    have: bool = False


def catchable() -> list:
    """游戏里能抓的每一种 (名字, 编号)，照名字排。有的名字用着两个编号，单子两个都认，只列一次。"""
    facts = capture_plan.load()
    codes = [code for code in facts.species if code in SPECIES] if facts is not None else [code for code, row in SPECIES.items() if row[6]]
    names = {}
    for code in sorted(codes):
        names.setdefault(SPECIES[code][0], code)
    return sorted(names.items())


def known(have: Skips) -> list:
    """能加进不抓的名单的。"""
    return [Known(code, name, any(row.same(Row(code, name, frozenset())) for row in have.rows)) for name, code in catchable()]


def to_pick(have: Picks) -> list:
    """能指定用哪种卡的，「所有奇波」排头一个。四样特殊都写过的算加过了。"""
    full = lambda code: all(any(row.clash(Pick(code, "", mark, "")) for row in have.rows) for mark in ANY)
    return [Known(code, name, full(code)) for name, code in ((t("catch.every"), ""), *catchable())]


class KnownCells(_Paint):
    """一行一种：小图、名字，加过的写明。"""
    TALL = 40

    def sizeHint(self, _option, _index) -> QSize:
        return QSize(0, self.TALL)

    def paint(self, painter, option, index) -> None:
        one, rect = index.model().rows[index.row()], option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.under(painter, rect)
        self.back(painter, option)
        picture = face(one.id, SIDE, painter.device().devicePixelRatioF())
        if not picture.isNull():
            size = picture.deviceIndependentSize()
            painter.drawPixmap(round(rect.left() + 8 + (SIDE - size.width()) / 2), round(rect.center().y() + 1 - size.height() / 2), picture)
        body = QRect(rect.left() + SIDE + 18, rect.top(), rect.width() - SIDE - 32, rect.height())
        wide = self.line(painter, body, t("catch.have"), "note", "text3", Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight) if one.have else 0
        self.line(painter, body.adjusted(0, 0, -wide - 10, 0), one.name, "body", "text3" if one.have else "text")
        painter.restore()


class Tick(QCheckBox):
    """表里的一个勾。整格都点得到，不用对准那个小方框。"""

    def __init__(self, name: str):
        super().__init__()
        self.setAccessibleName(name)
        self.setToolTip(name)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(look.BUTTON_SMALL)

    def hitButton(self, spot: QPoint) -> bool:
        return self.rect().contains(spot)


class SkipRow(QFrame):
    """一种奇波：小图、名字、五个勾、去掉。「所有奇波」那一行没有小图，去不掉。"""

    def __init__(self, code: str, name: str, change, drop=None):
        super().__init__()
        self.setObjectName("skipRow")
        self.code, self._ratio = code, 0.
        self.picture, self.name, self.note = QLabel(), Text(name, "panel"), Text(t("catch.empty_row"), "note", "text3")
        self.picture.setFixedSize(SIDE, SIDE)
        self.picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.ticks = {kind: Tick(t("catch.tick", name=name, kind=kind)) for kind in KINDS}
        for kind, tick in self.ticks.items():
            tick.clicked.connect(lambda on, kind=kind: change(self.code, kind, bool(on)))
        words = QVBoxLayout()
        words.setSpacing(0)
        words.addWidget(self.name)
        words.addWidget(self.note)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 5, 0, 5)
        row.setSpacing(0)
        if code:
            row.addWidget(self.picture)
            row.addSpacing(8)
        row.addLayout(words, 1)
        for tick in self.ticks.values():
            row.addWidget(tick)
        self.drop = Button(icon="x", variant="subtle", size="small", name=t("catch.drop_one", name=name))
        self.drop.setToolTip(t("catch.drop"))
        self.drop.setFixedWidth(look.BUTTON_SMALL)
        if drop is not None:
            self.drop.clicked.connect(lambda: drop(self.code))
            row.addWidget(self.drop)
        else:
            self.drop.setParent(self)
            self.drop.hide()
            row.addSpacing(look.BUTTON_SMALL)

    def show_kinds(self, kinds, cell: int) -> None:
        for kind, tick in self.ticks.items():
            put(tick, kind in kinds)
            if tick.width() != cell:
                tick.setFixedWidth(cell)
                tick.setStyleSheet(f"QCheckBox {{padding-left:{(cell - 20) // 2}px; spacing:0;}}")
        self.note.setVisible(bool(self.code) and not kinds)
        if self.code and self._ratio != self.devicePixelRatioF():       # 挪到缩放不一样的屏幕上才重画
            self._ratio = self.devicePixelRatioF()
            self.picture.setPixmap(face(self.code, SIDE, self._ratio))


class PickRow(QFrame):
    """指定了卡的一条：小图、名字、去掉，下面是哪种特殊、用哪种卡。"""

    def __init__(self, change, drop):
        super().__init__()
        self.setObjectName("skipRow")
        self.one, self._shown = None, None
        self.picture, self.name, self.note = QLabel(), Text(face="panel"), Text(face="note", ink="warn")
        self.picture.setFixedSize(SIDE, SIDE)
        self.picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mark = choose([t(f"pick.mark{i}") for i in range(len(ANY))], lambda i: change(self.one, replace(self.one, mark=ANY[i])))
        self.card = choose([t("pick.card", name=CARDS[key].name, tint=TINTS[CARDS[key].tint]) for key in BY_POWER], lambda i: change(self.one, replace(self.one, card=BY_POWER[i])))
        self.drop = Button(icon="x", variant="subtle", size="small")
        self.drop.setToolTip(t("catch.drop"))
        self.drop.setFixedWidth(look.BUTTON_SMALL)
        self.drop.clicked.connect(lambda: drop(self.one))
        words, head, lines, picks = QVBoxLayout(), QHBoxLayout(), QVBoxLayout(self), QWidget()
        words.setSpacing(0)
        words.addWidget(self.name)
        words.addWidget(self.note)
        head.setSpacing(8)
        head.addWidget(self.picture)
        head.addLayout(words, 1)
        head.addWidget(self.drop)
        flow = FlowLayout(picks, spacing=8)                     # 窄的时候两个下拉一行放不下，自己换行
        for combo in (self.mark, self.card):
            flow.addWidget(combo)
        lines.setContentsMargins(0, 5, 0, 7)
        lines.setSpacing(4)
        lines.addLayout(head)
        lines.addWidget(picks)

    def show_pick(self, one: Pick, skipped: tuple) -> None:
        """skipped 是这一条里头，点过名不抓的那几样。"""
        put(self.mark, ANY.index(one.mark))                     # 没存上、和别的一条撞了的，下拉要弹回来，所以每回都对一遍
        put(self.card, BY_POWER.index(one.card))
        if (now := (one, skipped, self.devicePixelRatioF())) == self._shown:
            return
        self._shown, self.one, who = now, one, one.name or t("catch.every")
        for combo in (self.mark, self.card):                    # 下拉自己量的宽没算右边的箭头，字会截掉，正好截在是哪一档的卡上
            combo.ensurePolished()
            combo.setMinimumWidth(max(combo.fontMetrics().horizontalAdvance(combo.itemText(i)) for i in range(combo.count())) + ARROW)
        self.picture.setVisible(bool(one.code))
        if one.code:
            self.picture.setPixmap(face(one.code, SIDE, self.devicePixelRatioF()))
        self.name.setText(who)
        self.note.say("" if not skipped else t("pick.skipped") if len(skipped) == len((one.mark,) if one.mark else MARKS) else t("pick.some_skipped", kinds="、".join(skipped)))
        for widget, name in ((self.mark, t("pick.which", name=who)), (self.card, t("pick.with", name=who)), (self.drop, t("catch.drop_one", name=who))):
            widget.setAccessibleName(name)


class Finder(QWidget):
    """「加一种」：点开是一个搜索框，输名字，点一下加上。"""

    def __init__(self, add: str, listing, pick, redraw):
        """listing(单子) 给能加的那些 Known，pick(哪一种) 是点了以后，redraw() 叫那一块重画。"""
        super().__init__()
        self.listing, self.pick, self.redraw, self.finding, self._sifted, self.every_one, self.have = listing, pick, redraw, False, None, None, None
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        self.add = Button(add, "plus", "tonal", "small")
        self.add.clicked.connect(lambda: self.search(True))
        column.addWidget(self.add, 0, Qt.AlignmentFlag.AlignLeft)
        self.frame, box = QFrame(), QVBoxLayout()
        self.frame.setObjectName("card")
        self.frame.setLayout(box)
        box.setContentsMargins(10, 10, 6, 10)
        box.setSpacing(6)
        self.word, self.shut = QLineEdit(), small(t("set.no"), lambda: self.search(False))
        self.word.setPlaceholderText(t("catch.find"))
        self.word.setAccessibleName(t("catch.find"))
        self.word.setClearButtonEnabled(True)
        self.word.textChanged.connect(lambda _text: self._sift())
        self.word.returnPressed.connect(self._first)
        self.list = List(KnownCells(), lambda one: one.name + (f"，{t('catch.have')}" if one.have else ""), add)
        self.list.itemDelegate().setParent(self.list)
        self.list.setLayoutMode(QListView.LayoutMode.SinglePass)
        self.list.setFixedHeight(SHOW * KnownCells.TALL + 2)
        self.list.pressed_row.connect(self._pick)
        self.nothing = Text(t("catch.find_none"), "small", "text2")
        for widget in (row_of(self.word, self.shut, stretch=0), self.list, self.nothing):
            box.addWidget(widget)
        column.addWidget(self.frame)

    def search(self, on: bool) -> None:
        self.finding, self.every_one = on, None
        self.word.clear()
        self.redraw()
        (self.word if on else self.add).setFocus()

    def show_for(self, have) -> None:
        self.have = have
        self.add.setVisible(not self.finding)
        self.frame.setVisible(self.finding)
        if self.finding:
            self._sift()
        else:
            self._sifted = None

    def _sift(self) -> None:
        """单子、打的字都没变就不动：重排一次，键盘选到哪就丢了。"""
        word = self.word.text().strip()
        if (word, self.have) == self._sifted:
            return
        if self.every_one is None or self._sifted is None or self.have != self._sifted[1]:
            self.every_one = self.listing(self.have)
        self._sifted = word, self.have
        rows = [one for one in self.every_one if word in one.name]
        self.list.show_rows(rows)
        self.list.setVisible(bool(rows))
        self.nothing.setVisible(not rows)

    def _pick(self, one: Known) -> None:
        if one.have:
            return
        self.finding = False
        self.pick(one)
        self.add.setFocus()

    def _first(self) -> None:
        if not self.word.text().strip():                       # 还没打字：排头一个的是「所有奇波」，不能一个回车就加上
            return
        if one := next((one for one in self.list.rows.rows if not one.have), None):
            self._pick(one)


class Torn(QWidget):
    """单子读不出来的时候，那一段整个换成这几句：先说一声，再问要不要从头写一张。"""

    def __init__(self, told: str, asking: str, start_over, redraw):
        super().__init__()
        self.asking, self.start_over, self.redraw = asking, start_over, redraw
        self.told, self.question, self.over = Text(told, "body", "bad"), Ask(), small(t("catch.over"), self._ask)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(look.ROW_GAP)
        column.addWidget(self.told)
        column.addWidget(self.over, 0, Qt.AlignmentFlag.AlignLeft)
        column.addWidget(self.question)

    def _ask(self) -> None:
        self.question.ask(self.asking, t("catch.over_yes"), t("set.no"), self.start_over, self.redraw, self.over)
        self.redraw()

    def show_if(self, torn: bool) -> None:
        asking = not self.question.isHidden()
        if asking and not torn:                                # 问着的时候别处已经弄好了
            self.question.drop()
        self.setVisible(torn)
        self.over.setVisible(torn and not asking)


class CatchPanel(Setting):
    """张数、不抓的名单、指定用哪种卡。"""

    def __init__(self):
        super().__init__()
        self.skips, self.picks, self._stamps = Skips(), Picks(), {}
        column = self.roll()
        column.addWidget(Text(t("catch.where"), "small", "text2"))
        self.rare = Text(t("catch.rare"), "small", "text2")     # 「特殊的就抓」开通了才有
        column.addWidget(self.rare)
        self.cap = choose(TINTS, lambda i: self._put(capture_plan.CAP, TINTS[i]))
        self.day = number(0, 0, capture_plan.MOST_DAY, 1, lambda n: self._put(capture_plan.PER_DAY, int(n)))
        self.each = number(0, 0, capture_plan.MOST_EACH, 1, lambda n: self._put(capture_plan.EACH, int(n)))
        self.lines = [Line(t(name), control, note and t(note)) for name, control, note in (
            ("catch.cap", self.cap, "catch.cap_note"), ("catch.day", self.day, "catch.day_note"), ("catch.each", self.each, ""))]
        for line, control in zip(self.lines[1:], (self.day, self.each)):
            control.spin_box.setAccessibleName(line.name.text())
        self.none = Text(t("catch.none"), "small", "warn")
        for widget in (*self.lines, self.none):
            column.addWidget(widget)
        column.addSpacing(6)
        column.addWidget(Text(t("catch.skips"), "panel"))
        self.torn = Torn(t("catch.broken"), t("catch.over_ask"), self._start_over, self.sync)
        self.broken, self.question, self.over = self.torn.told, self.torn.question, self.torn.over
        self.trouble = Text(face="small", ink="bad")
        for widget in (self.torn, self.trouble):
            column.addWidget(widget)
        self.table = QWidget()
        table = QVBoxLayout(self.table)
        table.setContentsMargins(0, 0, 0, 0)
        table.setSpacing(look.ROW_GAP)
        column.addWidget(self.table)
        table.addWidget(Text(t("catch.skips_note"), "small", "text2"))
        self._make_rows(table)
        self.finder = Finder(t("catch.add"), known, self._pick, self.sync)
        self.add, self.word, self.list, self.nothing = self.finder.add, self.finder.word, self.finder.list, self.finder.nothing
        table.addWidget(self.finder)
        self.running = Text(t("catch.running"), "small", "text2")
        for widget in (Text(t("cards.pair"), "small", "text2"), Text(t("catch.any"), "small", "text2"), self.running):
            table.addWidget(widget)
        self._make_picks(column)
        column.addStretch(1)
        self.trouble.hide()
        plan().changed.connect(self.sync)
        self.paint_style()

    def _make_picks(self, column) -> None:
        """指定用哪种卡那一段。"""
        column.addSpacing(6)
        column.addWidget(Text(t("pick.title"), "panel"))
        self.picks_torn = Torn(t("pick.broken"), t("pick.over_ask"), self._picks_over, self.sync)
        self.picks_trouble, self.picks_box = Text(face="small", ink="bad"), QWidget()
        box, self.pick_rows, self.pick_lines = QVBoxLayout(self.picks_box), [], QVBoxLayout()
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(look.ROW_GAP)
        self.pick_lines.setSpacing(0)
        self.picks_none, self.picks_note, self.picks_running = Text(t("pick.none"), "small", "text2"), Text(t("pick.note"), "small", "text2"), Text(t("pick.running"), "small", "text2")
        self.picks_finder = Finder(t("pick.add"), to_pick, self._add_pick, self.sync)
        for widget in (self.picks_none, self.picks_note):
            box.addWidget(widget)
        box.addLayout(self.pick_lines)
        for widget in (self.picks_finder, self.picks_running):
            box.addWidget(widget)
        for widget in (self.picks_torn, self.picks_trouble, self.picks_box):
            column.addWidget(widget)
        self.picks_trouble.hide()

    def _make_rows(self, table) -> None:
        self.head = [Text(face="note", ink="text2", wrap=False) for _ in KINDS]
        head, row = QWidget(), QHBoxLayout()
        head.setLayout(row)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        row.addStretch(1)
        for label in self.head:
            label.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom)
            row.addWidget(label)
        row.addSpacing(look.BUTTON_SMALL)
        self.every, self.rows, self.listed = SkipRow("", t("catch.every"), self._tick), {}, QVBoxLayout()
        self.listed.setSpacing(0)
        lines = QVBoxLayout()
        lines.setSpacing(0)
        lines.addWidget(head)
        lines.addWidget(self.every)
        lines.addLayout(self.listed)
        table.addLayout(lines)

    def css(self) -> str:
        return super().css() + ROWS + f"""
            QFrame#card QListView#rows {{background:{look.color('surface')};}}
            QFrame#skipRow {{border:0; border-top:1px solid {look.color('line')};}}
            QCheckBox::indicator {{width:20px; height:20px;}}"""

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def _cell(self) -> int:
        return CELLS[self.width() >= WIDE]

    def _fit(self) -> None:
        """窄的时候表头四个字的折成两行，五格才挤得下。"""
        cell = self._cell()
        for label, kind in zip(self.head, KINDS):
            label.clear()                                       # 字没变的，标签不重新量自己有多宽：变窄以后还记着宽的时候那个数
            label.setFixedWidth(cell)
            label.setText(kind if cell == CELLS[1] else f"{kind[:2]}\n{kind[2:]}".rstrip())
            label.setAccessibleName(kind)
        self._show_rows()

    # ---- 张数 ----
    def _put(self, key: str, value) -> None:
        plan().put({key: value}, now=True)

    # ---- 名单 ----
    def _read(self, source, have):
        """source 是管那张单子的模块。文件没变就不重读。"""
        if (now := (str(source.PATH), changed_at(source.PATH))) == self._stamps.get(source):
            return have
        self._stamps[source] = now
        return source.load()

    def _keep(self, skips: Skips) -> None:
        """改一下存一次。存不上的，勾照文件里的弹回原样。"""
        self._kept(catch_skips, self.trouble, catch_skips.save(skips))

    def _kept(self, source, trouble, kept: bool) -> None:
        self._stamps.pop(source, None)
        trouble.say("" if kept else t("catch.not_kept"))
        self.sync()

    def _tick(self, code: str, kind: str, on: bool) -> None:
        now = catch_skips.load()
        change = lambda kinds: kinds | {kind} if on else kinds - {kind}
        self._keep(Skips(now.every if code else change(now.every),
                         tuple(Row(row.code, row.name, change(row.kinds)) if row.code == code else row for row in now.rows), now.broken))

    def _drop(self, code: str) -> None:
        now = catch_skips.load()
        self._keep(Skips(now.every, tuple(row for row in now.rows if row.code != code), now.broken))
        (self.word if self.finder.finding else self.add).setFocus()   # 按着的那一行没了，不管的话焦点会跳到这一块外面

    def _pick(self, one: Known) -> None:
        now = catch_skips.load()
        self._keep(Skips(now.every, (*now.rows, Row(one.id, one.name, frozenset(KINDS))), now.broken))

    def _start_over(self) -> None:
        kept = catch_skips.start_over()
        self._kept(catch_skips, self.trouble, kept)
        (self.add if kept else self.over).setFocus()

    # ---- 指定用哪种卡 ----
    def _keep_picks(self, change) -> None:
        """照文件里现在的改，不拿手里那份盖回去。change(现有的几条) 给改过的，没得改是 None。"""
        now = catch_cards.load()
        rows = change(now.rows)
        self._kept(catch_cards, self.picks_trouble, rows is None or catch_cards.save(replace(now, rows=tuple(rows))))

    def _add_pick(self, one: Known) -> None:
        """先当哪种特殊都算、用「最高用到」那一档里最好的：不比他已经许了的更贵。要别的，加上以后再改。"""
        cap = capture_plan.rules({key: plan().get(key) for key in SETTINGS}).cap
        name, card = one.name if one.id else "", max((key for key in BY_POWER if CARDS[key].tint <= cap), key=lambda key: CARDS[key].power)

        def added(rows):
            free = [pick for pick in (Pick(one.id, name, mark, card) for mark in ANY) if not any(pick.clash(row) for row in rows)]
            return (*rows, free[0]) if free else None
        self._keep_picks(added)

    def _change_pick(self, old: Pick, new: Pick) -> None:
        rows = catch_cards.load().rows
        if any(new.clash(row) for row in rows if row != old):
            self.sync()
            self.picks_trouble.say(t("pick.twice", name=new.name or t("catch.every"), mark=t(f"pick.mark{ANY.index(new.mark)}")))
            return
        self._keep_picks(lambda rows: [new if row == old else row for row in rows])

    def _drop_pick(self, old: Pick) -> None:
        self._keep_picks(lambda rows: [row for row in rows if row != old])
        (self.picks_finder.word if self.picks_finder.finding else self.picks_finder.add).setFocus()

    def _picks_over(self) -> None:
        kept = catch_cards.start_over()
        self._kept(catch_cards, self.picks_trouble, kept)
        (self.picks_finder.add if kept else self.picks_torn.over).setFocus()

    # ---- 照着画 ----
    def sync(self) -> None:
        now = QApplication.focusWidget()
        held = now is not None and self.isAncestorOf(now)
        self._draw()
        now = QApplication.focusWidget()
        if held and (now is None or not self.isAncestorOf(now)):       # 手上的那个收起来了，键盘留在这一块里
            (self.over if self.skips.broken else self.add).setFocus()

    def _draw(self) -> None:
        self.skips, self.picks = self._read(catch_skips, self.skips), self._read(catch_cards, self.picks)
        rules, busy = capture_plan.rules({key: plan().get(key) for key in SETTINGS}), going(find())
        self.rare.setVisible(actions.rare_on())
        put(self.cap, rules.cap)
        show_number(self.day, rules.per_day)
        show_number(self.each, rules.each)
        self.none.setVisible(not (rules.per_day and rules.each))
        for line in self.lines:
            line.when.say(t("auto.now") if busy else "")
        self.torn.show_if(self.skips.broken)
        self.table.setVisible(not self.skips.broken)
        self.running.setVisible(busy)
        self.finder.show_for(self.skips)
        self._show_rows()
        self.picks_torn.show_if(self.picks.broken)
        self.picks_box.setVisible(not self.picks.broken)
        self.picks_running.setVisible(busy)
        self.picks_finder.show_for(self.picks)
        self._show_picks()

    def _show_picks(self) -> None:
        rows = self.picks.rows
        self.picks_none.setVisible(not rows)
        self.picks_note.setVisible(bool(rows))
        while len(self.pick_rows) < len(rows):
            self.pick_rows.append(PickRow(self._change_pick, self._drop_pick))
            self.pick_lines.addWidget(self.pick_rows[-1])
        for widget, row in zip(self.pick_rows, rows):
            widget.show_pick(row, () if self.skips.broken else row.skipped(self.skips))
        for i, widget in enumerate(self.pick_rows):            # 多出来的收着，下次再用
            widget.setVisible(i < len(rows))

    def _show_rows(self) -> None:
        codes = [row.code for row in self.skips.rows]
        if list(self.rows) != codes:                           # 照编号认，留着的不重造：键盘还在那个勾上
            for code in [code for code in self.rows if code not in codes]:
                row = self.rows.pop(code)
                self.listed.removeWidget(row)
                row.hide()
                row.deleteLater()
            self.rows = {row.code: self.rows.get(row.code) or SkipRow(row.code, row.name, self._tick, self._drop) for row in self.skips.rows}
            for row in self.rows.values():
                self.listed.removeWidget(row)
                self.listed.addWidget(row)
        cell = self._cell()
        self.every.show_kinds(self.skips.every, cell)
        for row in self.skips.rows:
            self.rows[row.code].show_kinds(row.kinds, cell)
