"""右下角图标，和 9 种状态的图案。状态条的圆点、提醒条、右下角图标画的是同一套图案，不靠颜色分。"""
from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QByteArray, QObject, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QAction, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QMenu, QSystemTrayIcon
from ok.ui.qt.kit.theme import theme

from src.ui import look
from src.ui.texts import t

SHAPES = {  # 24×24，缩到 8 个像素也要分得出来，所以线都很粗
    "ring": '<circle cx="12" cy="12" r="8" stroke-width="3.5"/>',
    "dot": '<circle cx="12" cy="12" r="8.5" fill="currentColor" stroke="none"/>',
    "check": '<path d="M4.5 12.5l5 5L19.5 7" stroke-width="4"/>',
    "spin": '<path d="M12 4a8 8 0 1 1-8 8" stroke-width="3.5"/>',
    "eye": '<path d="M2 12s3.7-6.5 10-6.5S22 12 22 12s-3.7 6.5-10 6.5S2 12 2 12z" stroke-width="2.6"/><circle cx="12" cy="12" r="3.2" fill="currentColor"/>',
    "star": '<path d="M12 2.5l2.9 6 6.6.9-4.8 4.6 1.2 6.6-5.9-3.2-5.9 3.2 1.2-6.6-4.8-4.6 6.6-.9z" fill="currentColor" stroke-width="1"/>',
    "alert": '<circle cx="12" cy="12" r="10.5" fill="currentColor" stroke="none"/><path d="M12 6.2v6.6M12 17.4h.01" stroke="#FFFFFF" stroke-width="3.2"/>',
    "pause": '<path d="M8 5.5v13M16 5.5v13" stroke-width="4.5"/>',
    "link": ('<path d="M9 15l6-6M8.5 10.5l-2.6 2.6a3.7 3.7 0 0 0 5.2 5.2l2.4-2.4M15.5 13.5l2.6-2.6a3.7 3.7 0 0 0-5.2-5.2l-2.4 2.4" '
             'stroke-width="2.8"/>'),
    # 提醒条另外两种
    "maybe": ('<circle cx="12" cy="12" r="9" stroke-width="2" stroke-dasharray="3 3.3"/>'
              '<path d="M9.7 9.8a2.4 2.4 0 1 1 3.4 2.2c-.8.4-1.1.8-1.1 1.6M12 16.8h.01" stroke-width="2.2"/>'),
    "info": '<circle cx="12" cy="12" r="9" stroke-width="2"/><path d="M12 11.2v5M12 7.8h.01" stroke-width="2.4"/>',
}


@lru_cache(maxsize=256)
def mark(name: str, color: str, side: int, turn: int = 0) -> QPixmap:
    """一个图案。turn 是转圈转到第几帧，别的图案不转。"""
    spin = f' transform="rotate({360 // look.SPIN_FRAMES * turn} 12 12)"' if name == "spin" else ""
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-linecap="round" '
           f'stroke-linejoin="round"><g{spin}>{SHAPES[name].replace("currentColor", color)}</g></svg>')
    pixmap = QPixmap(side, side)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    QSvgRenderer(QByteArray(svg.encode())).render(painter, QRectF(0, 0, side, side))
    painter.end()
    return pixmap


def badge(icon: QIcon, name: str) -> QIcon:
    """软件图标，右下角四分之一叠一个状态图案，描一圈底色。每种缩放各画一份，不靠放大。"""
    made, dark = QIcon(), theme.is_dark()
    for side in (16, 20, 24, 32, 48):
        pixmap = QPixmap(side, side)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.drawPixmap(0, 0, icon.pixmap(QSize(side, side), 1.))
        half, edge = side // 2, side / 16
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(look.color("window", dark))
        painter.drawEllipse(QPointF(side - half / 2, side - half / 2), half / 2 + edge, half / 2 + edge)
        painter.drawPixmap(side - half, side - half, mark(name, look.color(look.DOTS[name], dark), half))
        painter.end()
        made.addPixmap(pixmap)
    return made


class Tray(QObject):
    """图标还是框架那一个，电脑通知也从它弹。这里换图案、换悬停那句话、换右键菜单。"""

    def __init__(self, shell):
        super().__init__(shell)
        self.shell, self.icon = shell, shell.window.tray
        self.plain, self.tip, self.old_menu = self.icon.icon(), self.icon.toolTip(), self.icon.contextMenu()
        self._icons, self._shown = {}, None
        self.menu = QMenu()
        add = lambda key, call: self._add(t(key), call)
        self.stop = add("tray.stop", lambda: shell.stop(ask=False))
        self.open = add("tray.open", shell.open_main)
        self.dock = add("tray.dock", shell.edit.dock_all)
        self.reset = add("tray.reset", lambda: shell.reset(main=True))
        self.old = add("tray.old", shell.use_old_look)
        self.quit = add("tray.quit", shell.ask_quit)
        self.icon.activated.disconnect(shell.window.on_tray_icon_activated)      # 框架的双击会把最大化的窗口缩回去
        self.icon.activated.connect(self._pressed)
        self.icon.messageClicked.connect(shell.open_notice)
        self.icon.setContextMenu(self.menu)
        theme.changed.connect(self._forget)

    def _add(self, text: str, call) -> QAction:
        """自己造，不用 addAction(文字) 返回的那个：那是 Qt 造的，在任务列表里点一个任务，PySide 就把它当成没了，再碰就报错。"""
        action = QAction(text, self.menu)
        action.triggered.connect(lambda _checked=False: call())
        self.menu.addAction(action)
        return action

    def _pressed(self, reason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.shell.open_main()

    def _forget(self) -> None:
        self._icons.clear()
        self._shown = None

    def show_state(self, now) -> None:
        """换了才动图标：每动一次系统都要重画一遍任务栏。所以这里的「正在做」不转圈。"""
        if now.dot != self._shown:
            self._shown = now.dot
            if now.dot not in self._icons:
                self._icons[now.dot] = badge(self.plain, now.dot)
            self.icon.setIcon(self._icons[now.dot])
        if self.icon.toolTip() != now.say:
            self.icon.setToolTip(now.say)
        self.stop.setVisible(now.stop)
        self.stop.setText(now.halt or t("tray.stop"))
        self.dock.setEnabled(bool(self.shell.host.outside()))

    def close(self) -> None:
        """还原成框架原来的样子。"""
        self.icon.activated.disconnect(self._pressed)
        self.icon.activated.connect(self.shell.window.on_tray_icon_activated)
        self.icon.messageClicked.disconnect(self.shell.open_notice)
        self.icon.setContextMenu(self.old_menu)
        self.icon.setIcon(self.plain)
        self.icon.setToolTip(self.tip)
