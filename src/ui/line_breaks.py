"""中文说明的换行。只在量字和画字时把应该连着读的几个字放在一起。"""
from __future__ import annotations

import re

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QFrame, QLabel


_QUANTITY = re.compile(r"(?<!\d)\d+(?:[.,]\d+)* ?(?:分钟|小时|毫秒|秒钟|[分秒天周日月年点只处个级段米样次步条趟种回份张圈队页组场%％])")
_KEY = re.compile(r"按 ?[A-Za-z0-9]+(?:\+[A-Za-z0-9]+)*")
_TAIL = re.compile(r"([\u3400-\u9fff])([\u3400-\u9fff][。！？…：，、）】」》”]*$)")
_SELECT = Qt.TextInteractionFlag.TextSelectableByKeyboard | Qt.TextInteractionFlag.TextSelectableByMouse
_WRAP = int(Qt.TextFlag.TextWordWrap)


def _paragraph(text, metrics, width):
    """用不换行空格和零宽连接符把数字和单位、「按」和快捷键、末尾两字连起来。"""
    if metrics.horizontalAdvance(text) <= width:
        return text
    shown = _QUANTITY.sub(lambda m: re.sub(r"(?=[^\d., ])", "\u2060", m[0]).replace(" ", "\xa0"), text)
    shown = _KEY.sub(lambda m: "按\u2060" + m[0][1:].replace(" ", "\xa0").replace("+", "\u2060+\u2060"), shown)
    shown = _TAIL.sub(r"\1" + "\u2060" + r"\2", shown)
    # 窄到连数字和单位都摆不下时，让 Qt 自己折这一段，免得切掉字。别的段落不受影响。
    if shown != text and metrics.boundingRect(QRect(0, 0, width, 0), _WRAP, shown).width() > width:
        return text
    return shown


class WrappedLabel(QLabel):
    """保留 QLabel 的原文、读屏名字和选字行为。只给能换行的普通说明排版。"""

    _last = None

    def display_text(self, width: int) -> str:
        source = self.text()
        if (not self.wordWrap() or not source or width <= 0 or self.textFormat() != Qt.TextFormat.PlainText
                or self.textInteractionFlags() & _SELECT):
            return source
        # 同一块会反复问同一个宽度有多高。只记自己上一次量的，换字、换字号或拖到另一块屏幕会重算。
        key = source, width, self.font(), self.logicalDpiX(), self.logicalDpiY()
        if self._last and self._last[0] == key:
            return self._last[1]
        metrics = self.fontMetrics()
        if "\n" in source:
            shown = "\n".join(_paragraph(p, metrics, width) for p in source.split("\n"))
        else:
            shown = _paragraph(source, metrics, width)
        self._last = key, shown
        return shown

    def heightForWidth(self, width: int) -> int:
        normal = super().heightForWidth(width)
        if not self.wordWrap():
            return normal
        edges = self.contentsMargins()
        room = width - edges.left() - edges.right()
        shown = self.display_text(room)
        if shown == self.text():
            return normal
        height = self.fontMetrics().boundingRect(QRect(0, 0, room, 0), _WRAP, shown).height()
        return max(normal, height + edges.top() + edges.bottom())

    def paintEvent(self, event) -> None:
        if not self.wordWrap():
            super().paintEvent(event)
            return
        rect = self.contentsRect()
        shown = self.display_text(rect.width())
        if shown == self.text():
            super().paintEvent(event)
            return
        QFrame.paintEvent(self, event)
        with QPainter(self) as painter:
            self.style().drawItemText(painter, rect, int(self.alignment()) | _WRAP, self.palette(),
                                      self.isEnabled(), shown, self.foregroundRole())
