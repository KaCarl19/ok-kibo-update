"""小提示放在哪。框架总是给 560 宽、放在上边正中，正好压住最上面一排按钮，8 秒点不到。这里照字的长短收窄，再找一块不压住按钮的地方。"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize
from PySide6.QtWidgets import QAbstractButton, QAbstractSlider, QAbstractSpinBox, QComboBox, QLineEdit, QWidget
from ok.ui.qt.kit.feedback import toast_host
from shiboken6 import isValid

EDGE, STEP = 16, 24                    # 离窗口边多远；一格一格找的时候一格多高
BUSY = (QAbstractButton, QAbstractSlider, QAbstractSpinBox, QComboBox, QLineEdit)


class Toasts(QObject):
    """一个窗口一个。先放底下正中，压住按钮就换右下、左下、状态条下面，再不行从下往上找，中间、右边、左边各一遍。都压，就挑压得最少的。
    窗口上换了样子要再叫一次 layout()。放好了就不动，压住东西才挪：手正要去点它上面的「撤销」。点它一下就收。"""

    def __init__(self, window: QWidget, top: QWidget):
        """top：窗口最上面不能盖住的那一片，状态条、提醒条、小窗的停止那一条。"""
        super().__init__(window)
        self.host, self.top = toast_host(window), top
        self.placed = {}                       # 小提示 → 上次放在哪，那时窗口多大
        self.host.layout = self.layout

    def release(self) -> None:
        """还给框架自己摆。"""
        self.host.__dict__.pop("layout", None)

    def layout(self) -> None:
        for owner in (self.top, self.top.parentWidget()):          # 刚收起一条提醒、刚翻了页，上面那一片多高还没排好：照着没排好的量，会压住按钮
            if owner is not None and (box := owner.layout()) is not None:
                box.activate()
        self.host.toasts = toasts = [toast for toast in self.host.toasts if isValid(toast) and not toast.isHidden()]       # 主窗口收着时弹的也留着，露面再摆
        taken, size, before, self.placed = self._buttons(toasts) if toasts else [], self.host.window.size(), self.placed, {}
        for toast in toasts:
            toast.installEventFilter(self)
            rect, was = QRect(toast.pos(), self._snug(toast)), before.get(toast)
            if was != (rect, size) or any(rect.intersects(one) for one in taken):
                rect = self._spot(rect.size(), taken)
            toast.setGeometry(rect)
            taken.append(rect)
            self.placed[toast] = rect, size

    def _snug(self, toast) -> QSize:
        """多大才刚好写得下。字的两边是图标和叉，照框架排的那一行算。"""
        words = max(one.fontMetrics().horizontalAdvance(line) for one in (toast.title_label, toast.message_label) for line in one.text().split("\n"))
        row, box = sum(button.sizeHint().width() + 8 for button in toast.action_buttons), toast.layout()
        beside = box.contentsMargins().left() + box.contentsMargins().right() + 2 * box.spacing() + 18 + toast.close_button.sizeHint().width()
        width = min(max(words + 4, row) + beside, toast.WIDTH, self.host.window.width() - 2 * EDGE)
        toast.setFixedWidth(width)
        return QSize(width, box.totalHeightForWidth(width))

    def _buttons(self, toasts) -> list:
        """现在看得见、按得动的都在哪。"""
        window, taken = self.host.window, []
        for kind in BUSY:
            for widget in window.findChildren(kind):
                if widget.isVisible() and widget.isEnabled() and not any(toast.isAncestorOf(widget) for toast in toasts):
                    seen = widget.visibleRegion().boundingRect()
                    if not seen.isEmpty():
                        taken.append(seen.translated(widget.mapTo(window, QPoint(0, 0))))
        return taken

    def _spot(self, size: QSize, taken: list) -> QRect:
        window = self.host.window
        right, low = window.width() - size.width() - EDGE, window.height() - size.height() - EDGE
        middle, high = (window.width() - size.width()) // 2, self.top.mapTo(window, QPoint(0, self.top.height())).y() + 8
        best, least = None, None
        for x, y in ((middle, low), (right, low), (EDGE, low), (middle, high), *((x, y) for x in (middle, right, EDGE) for y in range(low - STEP, high, -STEP))):
            rect = QRect(QPoint(x, y), size)
            cover = sum(part.width() * part.height() for one in taken if not (part := rect & one).isEmpty())
            if least is None or cover < least:
                best, least = rect, cover
            if not cover:
                break
        return best

    def eventFilter(self, toast, event) -> bool:
        if event.type() == QEvent.Type.MouseButtonRelease:
            toast.close()
        return False
