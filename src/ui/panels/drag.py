"""调整界面时用鼠标拖：按住一块挪到别处、拖到外面变成小窗，和两栏中间那条改宽窄的缝。

落在哪由台面说了算（bench.aim、bench.land、bench.spread），这里只管鼠标：按住多远才算拖，跟着走的牌子上写什么，半路不要了怎么收。
锁着的时候拖不动，说一句为什么。小窗拖回来在 floating.Host 里，那是 Windows 自己在拖。
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QApplication, QWidget
from ok.ui.qt.kit.theme import theme

from src.ui.floating import PRESSED, Ghost
from src.ui.panels import named
from src.ui.panels.bench import GAP, HEAD
from src.ui.texts import t

FAR = 7                                # 按住挪过这么多才算拖，不然还是点一下
NEAR, PACE, ROLL_MS = 32, 14, 30       # 拖到一栏的上下边这么近，那一栏自己滚：一次多少，隔多久一次


class Line(QWidget):
    """蓝线：线在哪，松手就落在哪。直接挂在窗口上，后台桌面的画面是系统画的，挂在台面里会被它盖住。"""

    def __init__(self, window: QWidget):
        super().__init__(window)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.hide()

    def show_at(self, bench, spot) -> None:
        rects = [column.rect for column in bench.columns] or [bench.rect().adjusted(GAP, GAP, -GAP, -GAP)]         # 一整块铺满的页没分栏，当它是一栏
        if spot.fresh:
            x = rects[0].left() - GAP // 2 if spot.column == 0 else rects[-1].right() + 1 + GAP // 2
            bar = QRect(x - 2, rects[0].top(), 4, rects[0].height())
        else:
            rect, shells = rects[spot.column], [bench.shells[key] for key in bench.shape[spot.column]]
            y = shells[spot.index].y() - GAP // 2 if spot.index < len(shells) else shells[-1].geometry().bottom() + 1 + GAP // 2
            bar = QRect(rect.left(), min(max(y - 2, rect.top() - GAP // 2), rect.bottom() + GAP // 2 - 3), rect.width(), 4)
        self.setGeometry(QRect(bench.mapTo(self.parentWidget(), bar.topLeft()), bar.size()))
        self.show()
        self.raise_()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(theme.color("accent"))
        painter.drawRoundedRect(QRectF(self.rect()), 2, 2)


class Carry(QObject):
    """按住一块拖。外壳把按下、移动、松开原样交过来（bench.Panel.hand）。解锁以后整块都按得住；
    锁着时只有标题那一行算，按住里面的空白处不动也不出声。「加面板」那一列里的一行（drawer.Row）也走这里，它还不在台面上，只能拖进来。"""

    def __init__(self, shell):
        super().__init__(shell)
        self.shell, self.host, self.bench = shell, shell.host, shell.bench
        self.panel, self.start, self.at, self.on = None, QPoint(), QPoint(), False
        self.spot = None                                      # 现在松手会怎样，见 aim()
        self.tag, self.line = None, Line(shell.window)
        self.pace = QTimer(self, interval=ROLL_MS)
        self.pace.timeout.connect(self._roll)
        self.bench.hand = self.handle

    # ---- 鼠标 ----
    def handle(self, panel, event) -> None:
        kind, left = event.type(), Qt.MouseButton.LeftButton
        event.setAccepted(False)
        if kind in PRESSED:
            if event.button() == left and self._holds(panel, event.position().toPoint()):
                self.panel, self.start, self.on = panel, event.globalPosition().toPoint(), False
                event.accept()
        elif self.panel is panel:
            event.accept()
            if kind == QEvent.Type.MouseMove:
                if event.buttons() & left:
                    self._follow(event.globalPosition().toPoint())
                else:
                    self.stop()                               # 其实早松开了，只是没收到
            elif kind == QEvent.Type.MouseButtonRelease and event.button() == left:
                self._drop(event.globalPosition().toPoint())

    @staticmethod
    def _holds(panel, at: QPoint) -> bool:
        """按在这里算不算按住了这一块。正在跑的「开始跑图」没盖薄纱，只有标题能按，不然会按到里面的空白处。"""
        if panel.fresh:
            return not panel.here
        if not panel.head.isHidden() and at.y() < HEAD:
            return True
        if panel.editing:
            return panel.veil.isVisible() or panel.content is None
        title = getattr(panel.content, "handle", None)        # 自己有大标题的，那一行就是标题
        return title is not None and title.isVisible() and QRect(title.mapTo(panel, QPoint(0, 0)), title.size()).contains(at)

    def _follow(self, pos: QPoint) -> None:
        if not self.on:
            if (pos - self.start).x() ** 2 + (pos - self.start).y() ** 2 < FAR ** 2:
                return
            if not self.panel.editing:
                self.panel = None
                self.shell.say_locked()
                return
            self.on = True
            self.shell.edit.card.close_popover()
            QApplication.instance().installEventFilter(self)  # Esc、切去别的程序，不管焦点在哪都要收到
            self.pace.start()
        self.at = pos
        self._show()

    def _drop(self, pos: QPoint) -> None:
        panel, on = self.panel, self.on
        self.at = pos
        spot = self.aim(pos) if on else None
        self.stop()
        if on:
            QTimer.singleShot(0, self, lambda: self._put(panel, spot, pos))       # 按着的正是要搬走的那块，等这次松手处理完

    def _put(self, panel, spot, pos: QPoint) -> None:
        if panel.fresh and self.host.unlocked and not isinstance(spot, str):
            self.shell.drawer.put(panel.spec.id, spot)
        if panel.fresh or not self.host.unlocked or self.bench.shells.get(panel.spec.id) is not panel:
            return
        if spot == "out":
            self.host.detach(self.shell.content(panel.slot), pos, user=True)
        elif spot not in ("more", "stay", "full", "fixed"):
            seats = self.bench.seats()
            if self.bench.land(panel.spec.id, spot):
                self.bench.glide(seats)

    # ---- 松手会怎样 ----
    def aim(self, pos: QPoint):
        """松在这里会怎样：落在台面上返回 bench.Spot；out 变成小窗；more 还没拖到外面、in 还没拖到台面上，松手什么都不做；stay 现在不能拿出去；full 那一栏放不下；
        fixed 这一页是被带过来看的，挪不了；gone 这一整页在外面，没有地方加。
        主窗口最大化的时候没有外面，拖到标题栏、状态条、左栏上就算。一页只剩它一块的，在台面上没有别的地方可挪。"""
        bench, panel, window = self.bench, self.panel, self.shell.window
        at = bench.mapFromGlobal(pos)
        inside = window.frameGeometry().contains(pos)
        if inside and bench.rect().contains(at):
            if bench.note is not None:
                return "gone"
            if len(bench.shells) == 1 and not panel.fresh:
                return "more"
            return "fixed" if bench.visiting(bench.current) else bench.aim(panel.spec.id, at) or "full"
        if panel.fresh:
            return "in"
        if inside and not self.host.fills_screen():
            return "more"
        return "more" if panel.away else "stay" if self._stay() else "out"

    def _stay(self) -> str:
        """这一块现在不能拿出去的原因，空的就是能。"""
        return self.panel.spec.stay() or self.host.blocked(self.shell.content(self.panel.slot))

    def _words(self, spot) -> str:
        """跟着鼠标的牌子上写什么。"""
        if not isinstance(spot, str):
            return t("edit.drop_new" if spot.fresh else "edit.drop_tight" if spot.tight else "edit.drop_line")
        if spot == "more" and not self.panel.away and self.host.fills_screen():       # 主窗口铺满了，没有窗口外面可去
            return t("edit.drop_left")
        return self._stay() if spot == "stay" else t({"fixed": "edit.only_adv", "in": "edit_adv.drop_in", "gone": "edit_adv.page_out"}.get(spot, f"edit.drop_{spot}"))

    def _show(self) -> None:
        spot = self.aim(self.at)
        landing = not isinstance(spot, str)
        if self.tag is None:
            self.tag = Ghost()
        self.tag.follow(self.at, named(self.panel.spec.name), self._words(spot), landing or spot == "out")
        if landing:
            self.line.show_at(self.bench, spot)
        else:
            self.line.hide()

    def _roll(self) -> None:
        """要放的地方在看不见的下面：拖到这一栏的上边、下边，它自己滚。"""
        at = self.bench.mapFromGlobal(self.at)
        for c, column in enumerate(self.bench.columns):
            rect = column.rect
            if column.over and rect.left() <= at.x() <= rect.right():
                way = -1 if at.y() < rect.top() + NEAR else 1 if at.y() > rect.bottom() - NEAR else 0
                if way and self.bench.rect().contains(at):
                    self.bench.roll(c, column.offset + way * PACE)
                    self._show()

    # ---- 不要了 ----
    def eventFilter(self, watched, event) -> bool:
        kind = event.type()
        if kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.stop()
            return True
        if watched is self.shell.window and kind == QEvent.Type.WindowDeactivate or watched is self.panel and kind == QEvent.Type.Hide:
            self.stop()                                       # 切去别的程序、那一块不在眼前了，不留下跟着鼠标的牌子
        return False

    def stop(self) -> None:
        """收掉。已经开始拖的，后面再动、再松手都不算了。"""
        if self.on:
            QApplication.instance().removeEventFilter(self)
        self.pace.stop()
        self.panel, self.on = None, False
        self.line.hide()
        if self.tag is not None:
            self.tag.hide()

    def close(self) -> None:
        """外壳要卸下来了。"""
        self.stop()
        if self.tag is not None:
            self.tag.deleteLater()
            self.tag = None
