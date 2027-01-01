"""「小工具」里的「手机上看」：开关、二维码、点头「就是这台」、配过的手机。约定见 docs/spec/phone.md。

服务和配对都在 src/ui/phone_link.py，这里只照着它画，点了交给它。外壳喂一次就对一遍，不自己开定时器。
"""
from __future__ import annotations

import math

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QVBoxLayout, QWidget
from ok.ui.qt.kit.layout import FlowLayout

from src.kibo.phone.book import MOST_PHONES, WAITING
from src.ui import look, phone_link
from src.ui.actions import Settled
from src.ui.panels import Text
from src.ui.panels.p_set import Line, Setting, choose, flip, put, small, tell
from src.ui.texts import t


class Code(QWidget):
    """二维码。不管界面深浅都是白底黑块，四周留四格白边，不然手机认不出。"""
    SIDE = 188

    def __init__(self):
        super().__init__()
        self.url = ""
        self.setAccessibleName(t("phone.code"))
        self.setFixedSize(self.SIDE, self.SIDE)

    def show_url(self, url: str) -> None:
        if url != self.url:
            self.url = url
            self.update()

    def paintEvent(self, _event) -> None:
        if not self.url:
            return
        from apmap.bsm.qr import cached_matrix
        matrix, ratio = cached_matrix(self.url), self.devicePixelRatioF()
        full = len(matrix) + 8
        cell = max(1, int(self.SIDE * ratio) // full)              # 每一格占整数个屏幕像素，边上才利落
        start = (round(self.SIDE * ratio) - cell * len(matrix)) // 2
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("white"))
        painter.scale(1 / ratio, 1 / ratio)
        for y, row in enumerate(matrix):
            for x, dark in enumerate(row):
                if dark:
                    painter.fillRect(QRect(start + x * cell, start + y * cell, cell, cell), QColor("black"))


class Knock(QFrame):
    """一台等着点头的手机：数写得大大的，和手机上的对一下再点。"""

    def __init__(self, answer):
        super().__init__()
        self.setObjectName("card")
        self.id, self.answer, self.settled = "", answer, Settled()       # 刚换过一台的那一下，点了不算
        self.code, self.text = Text(face="today", wrap=False), Text()
        self.yes, self.no = small(t("phone.yes"), lambda: self._say(True), "primary"), small(t("phone.no"), lambda: self._say(False))
        holder = QWidget()
        row = FlowLayout(holder, spacing=8)
        for button in (self.yes, self.no):
            row.addWidget(button)
        box = QVBoxLayout(self)
        box.setContentsMargins(*look.CARD_PAD)
        box.setSpacing(look.ROW_GAP)
        for widget in (self.text, self.code, holder):
            box.addWidget(widget)
        self.hide()

    def show_ask(self, ask) -> None:
        self.settled.show(ask and ask.id)
        self.id = ask.id if ask else ""
        if ask:
            self.text.say(t("phone.ask", name=ask.name))
            self.code.say(phone_link.spaced(ask.code))
        self.setVisible(ask is not None)

    def _say(self, yes: bool) -> None:
        if self.settled and self.id:
            self.answer(self.id, yes)


class Row(QWidget):
    """配过的一台：叫什么，在不在看，删掉。"""

    def __init__(self, phone, drop):
        super().__init__()
        self.name, self.note = Text(phone.name, "body"), Text(face="small", ink="text2")
        self.drop = small(t("phone.drop"), drop, name=f"{t('phone.drop')}：{phone.name}")
        words, row = QVBoxLayout(), QHBoxLayout(self)
        words.setSpacing(2)
        words.addWidget(self.name)
        words.addWidget(self.note)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        row.addLayout(words, 1)
        row.addWidget(self.drop, 0, Qt.AlignmentFlag.AlignVCenter)

    def show_seen(self, phone, watching: bool) -> None:
        self.note.say(t("phone.watching") if watching else t("phone.seen", time=phone.seen[5:]) if phone.seen else t("phone.added", time=phone.added[5:]))
        self.note.dress(ink="good" if watching else "text2")


class PhonePanel(Setting):
    def __init__(self):
        super().__init__()
        self.link = phone_link.link()
        self.switch = flip(self._turn)
        self.line = Line(t("phone.turn"), self.switch, t("phone.first"))
        self.plain, self.said = Text(t("phone.plain"), "small", "text2"), Text(face="body")
        self.owed, self.owes, self.again = QWidget(), Text(face="body", ink="warn"), small(t("phone.again"), self._again)      # 删了、关了没写进盘：会怎样，再写一次
        self.knocks = [Knock(self._answer) for _ in range(WAITING)]
        self.open = QWidget()                                       # 开着的时候才有的：二维码、网址、扫不开怎么办
        self.url, self.code = Text(face="body", ink="accent_text", wrap=False), Code()
        self.url.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.pick = choose([], self._pick)
        self.pick.setMinimumWidth(188)                              # 造的时候还没有地址，不给宽度的话字会被切掉
        self.pick_line = Line(t("phone.other"), self.pick, under=True)
        self.title, self.none = Text(t("phone.phones"), "panel"), Text(t("phone.none"), "small", "text2")
        self.rows, self.list = {}, QVBoxLayout()
        self.list.setSpacing(look.ROW_GAP)
        self.whys = [Text(t(f"phone.why_{n}"), "small", "text2") for n in (1, 2, 3)]
        column = self.roll()
        for widget in (Text(t("phone.about"), "small", "text2"), self.line, self.plain, self.said, self.owed, *self.knocks, self.open, self.title, self.none):
            column.addWidget(widget)
        column.addLayout(self.list)
        column.addStretch(1)
        under = QVBoxLayout(self.owed)
        under.setContentsMargins(0, 0, 0, 0)
        under.setSpacing(look.ROW_GAP)
        under.addWidget(self.owes)
        under.addWidget(self.again, 0, Qt.AlignmentFlag.AlignLeft)
        inside = QVBoxLayout(self.open)
        inside.setContentsMargins(0, 0, 0, 0)
        inside.setSpacing(look.ROW_GAP)
        for widget in (Text(t("phone.scan"), "small", "text2"), self.url, self.code, self.pick_line, Text(t("phone.why"), "body"), *self.whys):
            inside.addWidget(widget)
        self.offered, self.shown = (), None
        self.paint_style()

    @property
    def area(self):
        return self.box.itemAt(0).widget()

    # ---- 照着现在的样子画 ----
    def sync(self) -> None:
        link = self.link
        state, service = link.state, link.service
        put(self.switch, state != "off")
        self.line.tell(t("phone.first") if state == "off" or not link.book.phones else "")
        asks, rest = link.pairing.waiting() if state == "on" else [], link.pairing.resting() if state == "on" else 0
        for knock, ask in zip(self.knocks, (*asks, *[None] * WAITING)):
            knock.show_ask(ask)
        self.said.say(t(f"phone.{state}") if state in ("opening", "no_net", "failed") else t("phone.rest", n=math.ceil(rest / 60)) if rest else
                      t("phone.full", n=MOST_PHONES) if state == "on" and len(link.book.phones) >= MOST_PHONES else "")
        owed = link.book.owed
        self.owes.say("\n".join(t(f"phone.unsaved_{one}") for one in owed))
        self.owed.setVisible(bool(owed))
        self.open.setVisible(state == "on" and service is not None)
        if state == "on" and service is not None:
            self.url.say(service.url)
            self.code.show_url(service.url)
            self._offer(link.choices, service.address)
        self._phones(state)

    def _offer(self, choices: tuple, now: str) -> None:
        if choices != self.offered:
            self.offered = choices
            self.pick.clear()
            self.pick.addItems(list(choices))
        self.pick_line.setVisible(len(choices) > 1)
        if now in choices:
            put(self.pick, choices.index(now))

    def _phones(self, state: str) -> None:
        phones = {one.id: one for one in self.link.book.phones}
        for id in [id for id in self.rows if id not in phones]:
            row = self.rows.pop(id)
            self.list.removeWidget(row)
            row.hide()
            row.deleteLater()
        for id, phone in phones.items():
            if id not in self.rows:
                self.rows[id] = Row(phone, lambda id=id: self._drop(id))
                self.list.addWidget(self.rows[id])
            self.rows[id].show_seen(phone, state == "on" and self.link.book.watching(id))
        self.title.setVisible(bool(phones) or state == "on")
        self.none.setVisible(not phones and state == "on")

    # ---- 按下去 ----
    def _turn(self, on: bool) -> None:
        self.link.turn(on)
        self.sync()

    def _pick(self, i: int) -> None:
        if 0 <= i < len(self.offered):
            self.link.pick(self.offered[i])
        self.sync()

    def _answer(self, id: str, yes: bool) -> None:
        if not (self.link.pairing.approve if yes else self.link.pairing.refuse)(id):
            tell(self, t("phone.late"))
        self.sync()

    def _drop(self, id: str) -> None:
        if self.link.book.drop(id):
            self.link.board.wake()                                  # 它正等着新样子，马上告诉它不认了
            owed = self.link.book.owed
            tell(self, t("phone.unsaved_drop" if "drop" in owed else "phone.unsaved_gone" if "gone" in owed else "phone.dropped"))
        self.sync()

    def _again(self) -> None:
        """没写进盘的再写一次。"""
        tell(self, t("phone.unsaved_still" if self.link.book.retry() else "phone.saved"))
        self.sync()
