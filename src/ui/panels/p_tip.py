"""每一页顶上那一小条：这一页怎么用、会不会动鼠标键盘。不登记，由外壳放在台面上面（shell_guide.Guide）。"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAccessible, QAccessibleEvent
from PySide6.QtWidgets import QFrame, QGridLayout, QVBoxLayout, QWidget
from ok.ui.qt.kit.feedback import Pill
from ok.ui.qt.kit.theme import theme

from src.ui import look
from src.ui.panels import Button, Text, style
from src.ui.panels.bench import LABELS
from src.ui.texts import t

NARROW = 700                           # 窄于这么多，牌子和按钮换到下一行


class _Words(Text):
    most = 72 * look.FONTS["small"][0]     # 就一两句，宽的时候一行说完，不照别处 38 个字就折


class PageTip(QWidget):
    closed = Signal()

    def __init__(self):
        super().__init__()
        self.shown, self.low = None, None
        self.card, self.pill, self.words, self.ok = QFrame(), Pill(), _Words(face="small"), Button(t("alert.ok"), size="small", variant="tonal")
        self.card.setObjectName("tip")
        self.ok.clicked.connect(self.closed)
        self.grid = QGridLayout(self.card)
        self.grid.setContentsMargins(16, 8, 10, 8)
        self.grid.setHorizontalSpacing(12)
        self.grid.setVerticalSpacing(6)
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(look.BENCH_EDGE, look.PANEL_GAP, look.BENCH_EDGE, 0)
        self.box.addWidget(self.card)
        self._place(False)
        theme.changed.connect(self.paint_style)
        self.paint_style()
        self.hide()

    def paint_style(self) -> None:
        style(self, f"QFrame#tip {{background:{look.color('soft')}; border:1px solid {look.color('line')}; border-left:4px solid {look.color('accent')}; border-radius:{look.RADIUS['control']}px;}}")

    def _place(self, low: bool) -> None:
        if low == self.low:
            return
        self.low = low
        for widget in (self.pill, self.words, self.ok):
            self.grid.removeWidget(widget)
        middle, left, right = Qt.AlignmentFlag.AlignVCenter, Qt.AlignmentFlag.AlignLeft, Qt.AlignmentFlag.AlignRight
        if low:
            self.grid.addWidget(self.words, 0, 0, 1, 3)
            self.grid.addWidget(self.pill, 1, 0, left | middle)
            self.grid.addWidget(self.ok, 1, 2, right | middle)
        else:
            self.grid.addWidget(self.pill, 0, 0, left | middle)
            self.grid.addWidget(self.words, 0, 1, middle)
            self.grid.addWidget(self.ok, 0, 2, right | middle)
        self.grid.setColumnStretch(1, 1)

    def show_tip(self, tip) -> None:
        """tip 是 newbie.Tip，None 就收起来。不动焦点。"""
        if tip == self.shown:
            return
        self.shown = tip
        if tip is not None:
            label = t(f"label.{tip.label}")
            self.pill.setText(label)
            self.pill.set_tone("warning" if tip.label == "tap" else LABELS[tip.label])
            self.words.setText(tip.words)
            self.setAccessibleName(f"{label}。{tip.words}")
            self.fold()
        self.setVisible(tip is not None)
        if tip is not None:
            QAccessible.updateAccessibility(QAccessibleEvent(self, QAccessible.Event.NameChanged))          # 读屏软件：这里的话换了

    def fold(self) -> None:
        """照现在的宽窄排好，要多高占多高。"""
        self._place(self.width() < NARROW)
        self.grid.invalidate()
        inner = self.width() - 2 * look.BENCH_EDGE
        self.setFixedHeight(look.PANEL_GAP + max(48, self.grid.heightForWidth(max(1, inner)) + 2))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.fold()
