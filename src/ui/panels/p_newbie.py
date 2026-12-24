"""首页上的「新手清单」。做到哪件由 newbie 算、外壳喂；这里只画，按了什么发给外壳。"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QVBoxLayout, QWidget
from ok.ui.qt.kit.layout import FlowLayout

from src.ui import look
from src.ui.panels import Body, Button, Feed, Link, Text, repolish
from src.ui.panels.p_home import Tick, TodoList
from src.ui.texts import t
from src.ui.ui_state import Button as Press


class NewbiePanel(Body):
    """上面一行小勾是别的几件，下面一张卡是现在这一件，最多一个按钮。"""

    def __init__(self):
        super().__init__()
        self.item = None
        self.handle = self.title = Text(t("guide.title"), "panel", wrap=False)          # 不画小标题，按住它拖
        self.count, self.off = Text(face="note", ink="text2", wrap=False), Link(t("guide.off"))
        self.off.setAccessibleName(f"{t('guide.title')}：{t('guide.off')}")
        self.off.clicked.connect(lambda: self.ask(Press("", "guide_off")))
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self.title)
        head.addWidget(self.count)
        head.addStretch(1)
        head.addWidget(self.off)
        head.addSpacing(34)                                     # 右上角是「拿出去」
        others, self.ticks = QWidget(), [Tick() for _ in range(4)]
        flow = FlowLayout(others, spacing=14)
        for tick in self.ticks:
            flow.addWidget(tick)
        self.card = QFrame()
        self.card.setObjectName("todo")
        self.name, self.note, self.go = Text(face="panel"), Text(face="small", ink="text2"), Button(variant="primary", size="small")
        self.go.clicked.connect(lambda: self.item and self.item.go and self.ask(self.item.go))
        top = QHBoxLayout()
        top.setSpacing(10)
        top.addWidget(self.name, 1)
        top.addWidget(self.go, 0, Qt.AlignmentFlag.AlignTop)
        card = QVBoxLayout(self.card)
        card.setContentsMargins(12, 8, 10, 9)
        card.setSpacing(3)
        card.addLayout(top)
        card.addWidget(self.note)
        self.later = Text(t("guide.mark_none"), "small", "text2")
        column = QVBoxLayout(self)
        column.setContentsMargins(look.PANEL_PAD[0], 12, look.PANEL_PAD[2], look.PANEL_PAD[3])
        column.setSpacing(7)
        column.addLayout(head)
        for widget in (others, self.card, self.later):
            column.addWidget(widget)
        column.addStretch(1)
        self.paint_style()

    def css(self) -> str:
        return TodoList.css()

    def paint_style(self) -> None:
        self._seen = self.NEVER                                 # 小勾是画出来的图，换了主题要重画
        super().paint_style()

    def cares(self, feed: Feed):
        return feed.guide

    def fill(self, feed: Feed) -> None:
        rows = feed.guide
        self.item = now = next((one for one in rows if one.now), None)
        self.count.setText(t("guide.count", n=sum(one.done for one in rows), all=len(rows)))
        rest = sorted((one for one in rows if not one.now), key=lambda one: not one.done)          # 做好的排前面
        for i, tick in enumerate(self.ticks):
            tick.setVisible(i < len(rest))
            if i < len(rest):
                tick.show_tick(rest[i].done, rest[i].name)
                tick.setAccessibleName(f"{rest[i].name}，{t('child.done' if rest[i].done else 'child.later')}")
        self.card.setVisible(now is not None)
        self.later.setVisible(now is None)
        if now is None:
            return
        self.name.setText(now.name)
        self.name.dress(ink="text2" if now.busy else "text")
        self.note.say(now.note)
        self.go.setVisible(now.go is not None)
        if now.go is not None:
            self.go.setText(now.go.text)
        self.card.setAccessibleName(f"{now.name}，{t('child.here')}")
        if self.card.property("now") == now.busy or self.card.property("now") is None:
            self.card.setProperty("now", not now.busy)          # 正在做、等着就行的不框主色
            repolish(self.card)
