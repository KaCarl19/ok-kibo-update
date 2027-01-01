"""台面：一页分成几栏，每栏从上往下摞几块。

- 摆法是纯数据：[[栏宽比例, [面板编号, ...]], ...]，用户动过的在存档那份 layout_store.Board 里。撤销、恢复默认都只是换一份数据。
- 没动过的页有几种现成摆法：又宽又高、够宽不够高（可以有几种）、窄，从前往后挑放得下的；用户动过的页照他摆的来，窗口变窄就把最右一栏并到左边那栏下面。
- 并栏只是这一刻的样子。窗口窄的时候收起一块、换个先后，他原来分的几栏还在，窗口放宽就回来。
- 每块的外壳只造一次，一直挂在台面上。翻页只挪位置、改显示，不搬家，页面自己感觉不到。拿出去、放回来才搬一次。
- 轻的块每一页各有一份，叫「哪一页/哪一块」（slot），拿走首页的那份，地图页的还在。大地图这种重的全软件一份，slot 就是它的编号。
- 整页搬来的旧页面铺满台面，不画框、不留边，和旧界面里一样；和别的块摆在一起时，去掉它自己那圈边，调整时也有标题。
- 整页拿出去时，小窗里放的是另一个台面 PageBench，照同一份摆法按小窗自己的大小分栏。内容只有一份，该在哪个台面由 house() 送过去。
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from typing import NamedTuple

from PySide6.QtCore import QEasingCurve, QEvent, QMargins, QPoint, QRect, QRectF, QSize, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QRegion
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QScrollBar, QVBoxLayout, QWidget
from ok.ui.qt.kit.feedback import Pill
from ok.ui.qt.kit.theme import theme
from ok.ui.qt.kit.window import TITLE_BAR_HEIGHT

from src.ui import look, native
from src.ui.floating import Placeholder, _Quiet, glyph
from src.ui.layout_store import OWN, Board
from src.ui.panels import Body, Button, Text, _building, name_all, named, style
from src.ui.texts import t

GAP, MARGIN, HEAD = look.PANEL_GAP, look.BENCH_EDGE, look.PANEL_HEAD
EDGE, BAR = 28, 12                     # 离栏边这么近算新开一栏；滚动条占的地方
ABOVE = TITLE_BAR_HEIGHT + look.STATUS_H + look.ALERT_H       # 标题栏、状态条，再把一条提醒的地方先留出来
MID_FROM = 1400                        # 台面有这么宽才摆三栏，不然挤
SHARES = .6, 19.                       # 栏宽比例最小、最大。存档只认 0.5 到 20
LABELS = {"look": "success", "only": "neutral", "move": "warning", "send": "warning"}       # 安全标签的颜色，字是 label.<编号>


# ---- 只算数，不碰控件 ----
def need(columns, panels) -> int:
    """这种摆法最窄要多宽。"""
    return sum(max(panels[k].min_w for k in keys) for _w, keys in columns) + GAP * (len(columns) - 1)


def tallest(columns, panels) -> int:
    return max(sum(panels[k].least() for k in keys) + GAP * (len(keys) - 1) for _w, keys in columns)


def _loose(columns) -> list:
    return [[weight, list(keys)] for weight, keys in columns]


def only(columns, shown: Callable) -> list:
    """去掉这种模式里没有的、不认识的块，空了的栏也去掉。"""
    return [column for column in ([weight, [k for k in keys if shown(k)]] for weight, keys in columns) if column[1]]


def pick(page, mine, panels, width: int, height: int = 10 ** 6, shown: Callable = lambda _key: True) -> list:
    """按窗口大小挑这次用哪种摆法，还没并栏。mine 是用户动过的摆法，没动过是 None。shown(编号) 说现在有没有这一块。不改原数据。"""
    columns = only(mine or (), shown)
    if not columns:                    # 没动过，或者他摆的那几块现在一块都用不了
        # 整页都是进阶才有的，人已经在那儿了，照样摆出来
        wide, *mids, last = [only(columns, shown) or _loose(columns) for columns in (page.wide, *page.mid, page.narrow or page.wide)]
        fits = lambda columns: need(columns, panels) <= width and tallest(columns, panels) <= height
        columns = next((columns for columns in (wide, *(mids if width >= MID_FROM else ())) if fits(columns)), last)
    return columns


def fold(page, mine, panels, width: int, height: int = 10 ** 6, shown: Callable = lambda _key: True) -> list:
    """这次怎么摆：挑好摆法，还是放不下的，把最右一栏并到左边那栏下面。"""
    columns = pick(page, mine, panels, width, height, shown)
    while len(columns) > 1 and need(columns, panels) > width:
        _weight, keys = columns.pop()
        columns[-1][1] += keys
    return columns


def shares(columns, panels, width: int) -> list:
    """每栏多宽：先保证最窄的够用，剩下的按比例分。"""
    least = [max(panels[k].min_w for k in keys) for _w, keys in columns]
    left, result, rest = width - GAP * (len(columns) - 1), [0] * len(columns), list(range(len(columns)))
    if len(columns) == 1:
        return [max(1, left)]
    while rest:
        total = sum(columns[i][0] for i in rest)
        tight = [i for i in rest if left * columns[i][0] / total < least[i]]
        if not tight:
            for i in rest:
                result[i] = int(left * columns[i][0] / total)
            break
        for i in tight:
            result[i] = least[i]
            left -= least[i]
            rest.remove(i)
    return result


class Spot(NamedTuple):
    """拖到这里松手会落在哪：眼前的第几栏第几个，或者在最左、最右新开一栏。"""
    column: int
    index: int
    fresh: bool = False
    tight: bool = False                # 是最边上，可是放不下再多一栏，只好落在旁边那栏里


# ---- 一块 ----
class _Veil(QWidget):
    """调整界面时盖在内容上的一层薄纱：看得见，点不到，免得拖着拖着按到「开始跑图」。"""

    def paintEvent(self, _event) -> None:
        shade = QColor(theme.color("surface"))
        shade.setAlphaF(.45)
        QPainter(self).fillRect(self.rect(), shade)


class Panel(QFrame):
    """一块的外壳：标题、安全标签、「拿出去」，下面是内容。内容被拿出去时，原处写着它在哪。
    整页搬来的旧页面（plain）平时只是个空壳，和别的块摆在一起、又正在调整时才露出标题。body 是归这里的那份内容，content 是它现在真在这里。"""

    fresh = False                      # drag.Carry 看的：已经在台面上了，不是从「加面板」拖来的
    out = Signal(str)
    back = Signal(str)
    find = Signal(str)
    nudge = Signal(str)
    grew = Signal()                    # 内容自己变高变矮了，这一栏要重排

    def __init__(self, spec, parent: QWidget, slot: str = ""):
        super().__init__(parent)
        self.spec, self.slot, self.title_text, self.note = spec, slot or spec.id, named(spec.name), None
        self.body = self.content = self.edges = None
        self.editing = self.live = self.beside = self.away = False
        self.plain = bool(spec.old)
        self.setAccessibleName(self.title_text)
        self.holder = QVBoxLayout(self)
        self.holder.setContentsMargins(0, 0, 0, 0)
        self.holder.setSpacing(0)
        self.head = self._head()
        self.holder.addWidget(self.head)
        self.corner = self._out_button() if spec.bare and not self.plain else None
        self.veil = _Veil(self)
        self.veil.hide()
        self.set_editing(False)
        theme.changed.connect(self.dress)
        self.dress()

    def dress(self) -> None:
        """刚造好、换了主题时叫。样式挂在标题和右上角的按钮上，不挂整块：里面的内容自己带着一份，挂两层就要算两遍。"""
        for part in filter(None, (self.head, self.corner)):
            style(part)
        self.paint_style()

    def _out_button(self) -> Button:
        button = Button(size="small", variant="subtle", name=f"{t('edit.out')}：{self.title_text}", parent=self)
        button.clicked.connect(lambda: self.out.emit(self.slot))
        return button

    def _head(self) -> QWidget:
        head = QWidget()
        head.setFixedHeight(HEAD)
        row = QHBoxLayout(head)
        row.setContentsMargins(look.PANEL_PAD[0], 0, 6, 0)
        row.setSpacing(6)
        self.grip = QLabel()
        self.grip.setFixedSize(16, 16)
        self.label = Pill(t(f"label.{self.spec.label}"), LABELS[self.spec.label]) if self.spec.label else None
        self.move_button = Button(t("edit.move"), size="small", name=f"{t('edit.move')}：{self.title_text}")
        self.move_button.clicked.connect(lambda: self.nudge.emit(self.slot))
        self.out_button = self._out_button()
        row.addWidget(self.grip)
        self.heading = Text(self.title_text, "panel", wrap=False)
        row.addWidget(self.heading)
        if self.label:
            row.addWidget(self.label)
        row.addStretch(1)
        row.addWidget(self.move_button)
        row.addWidget(self.out_button)
        return head

    # ---- 按住它拖 ----
    def hand(self, _panel, event) -> None:
        """按下、移动、松开交给谁管。主窗口的台面换成 drag.Carry 的；小窗里的台面不能调整，没人管。"""
        event.ignore()

    def mousePressEvent(self, event) -> None:
        self.hand(self, event)

    def mouseMoveEvent(self, event) -> None:
        self.hand(self, event)

    def mouseReleaseEvent(self, event) -> None:
        self.hand(self, event)

    def tall(self, width: int) -> int:
        """这么宽的时候最少要多高。"""
        if self.spec.grow:
            return self.spec.least()
        return self.heightForWidth(width) if self.hasHeightForWidth() else self.minimumSizeHint().height()

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.LayoutRequest and not self.spec.grow:
            self.grew.emit()
        return super().event(event)

    def paint_style(self) -> None:
        stay = self.spec.stay()
        self.grip.setPixmap(glyph("grip", "text_tertiary").pixmap(16, 16))
        for button in filter(None, (self.out_button, self.corner)):
            button.set_icon(glyph("out", "text_disabled" if stay else "text"))
            button.setEnabled(not stay)
            button.setToolTip(stay or t("edit.out_tip"))
        self.update()

    def paintEvent(self, _event) -> None:
        """框自己画，不用样式表。外壳一带样式表，里面的整页都要跟着重新算样式。"""
        if self.plain and self.head.isHidden():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(theme.color("accent" if self.editing else "border"), look.BORDER,
                            Qt.PenStyle.DashLine if self.editing else Qt.PenStyle.SolidLine))
        painter.setBrush(theme.color("surface"))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), look.RADIUS["panel"], look.RADIUS["panel"])

    def set_editing(self, on: bool, live: bool = False) -> None:
        """live：正在跑。这时「开始跑图」不盖薄纱，停止随时能点。"""
        self.live, self.editing = live, on and (self.beside or not self.plain)       # 一页就是它一块的，没有别的地方可挪
        on = self.editing
        self.head.setVisible(on or not self.spec.bare)
        self.grip.setVisible(on)
        for part in (self.head, self.veil):
            part.setCursor(Qt.CursorShape.OpenHandCursor if on else Qt.CursorShape.ArrowCursor)
        self.move_button.setVisible(on)
        if self.label:
            self.label.setVisible(not on)          # 调整时让出地方给按钮
        if self.corner:
            self.corner.setVisible(not on)
        self.out_button.setText(t("edit.out") if on else "")
        self.paint_style()
        self._cover()

    def _cover(self) -> None:
        self.veil.setVisible(self.editing and self.content is not None and (self.spec.veil or not self.live))     # 「放回这里」一直点得到
        self.veil.setGeometry(QRect(2, HEAD, self.width() - 4, self.height() - HEAD - 3))
        self.veil.raise_()
        if self.corner:
            size = self.corner.size()
            self.corner.setGeometry(QRect(QPoint(self.width() - size.width() - 10, 12), size))
            self.corner.raise_()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._cover()

    def snug(self, on: bool) -> None:
        """搬来的旧页面自己带一圈边。和别的块摆在一起时去掉，不然比旁边的矮一截、窄一圈。"""
        if self.edges is not None:
            self.content.vBoxLayout.setContentsMargins(QMargins() if on else self.edges)
        if (sit := getattr(self.content, "sit_beside", None)) is not None:        # 大地图不在自己那一页上，只留一张地图
            sit(on and self.parentWidget().current != self.slot)

    def share(self, on: bool, editing: bool) -> None:
        """这一页上还有没有别的块。"""
        self.snug(on)
        if self.plain and (on, on and editing) != (self.beside, self.editing):
            self.beside = on
            self.set_editing(editing, self.live)

    # ---- 内容来来去去 ----
    def put(self, content: QWidget) -> None:
        self.content, self.away = content, False
        self.edges = box.contentsMargins() if self.plain and (box := getattr(content, "vBoxLayout", None)) is not None else None
        if self.note is not None:
            self.note.hide()
        self.holder.addWidget(content, 1)
        content.show()
        self._cover()

    def leave(self, content: QWidget) -> None:
        """内容要拿走了，换成一句「在外面的小窗里」。"""
        self.snug(False)
        self.content, self.edges, self.away = None, None, True
        if self.note is None:
            self.note = Placeholder(self.title_text, small=not self.plain)
            self.note.back.connect(lambda: self.back.emit(self.slot))
            self.note.find.connect(lambda: self.find.emit(self.slot))
            name_all(self.note)
        self.holder.removeWidget(content)
        self.holder.addWidget(self.note, 1)
        self.note.show()
        self._cover()


def house(benches, holder: Callable) -> None:
    """每一块的内容送到该待的台面，别的台面上原处写着它在外面。holder(slot) 说该在哪个台面，自己有小窗的是 None。
    只搬真要动的；搬的时候页面自己感觉不到。"""
    for slot in dict.fromkeys(slot for bench in benches for slot in bench.made):
        there = holder(slot)
        for bench in benches:
            shell = bench.made.get(slot)
            if shell is not None and bench is not there and not shell.away:
                shell.leave(shell.body)
        if there is not None and (shell := there.panel(slot)).content is None:
            if shell in there.shells.values():
                shell.show()                               # 外壳先露面再放内容，不然它会听见自己被藏了一下
            with _Quiet(shell.body, shell.body.isVisible()):
                shell.put(shell.body)


@dataclass
class Column:
    """一栏占的地方。放不下时这一栏自己滚，不影响旁边的地图。"""
    rect: QRect
    over: int = 0                      # 放不下时多出来多少，0 就是不用滚
    offset: int = 0                    # 滚到哪了
    tall: dict = field(default_factory=dict)       # 每块多高


class Workbench(QWidget):
    """所有页和面板。current 是正在看的页。内容控件不归它管：content(slot) 给它，outside(slot) 告诉它是不是在外面，
    shown(编号) 说现在有没有这一块，board() 给出用户的摆法，visiting(页) 说是不是这种模式里没有、人被带过来看的。
    装上小窗以后，gone、house、step 由 PanelHost 换成它的。"""

    changed = Signal()                 # 换了一页，或者换了摆法
    out = Signal(str)
    back = Signal(str)
    find = Signal(str)
    nudged = Signal(str)               # 点了「挪动」

    def __init__(self, panels: dict, pages: dict, content: Callable, outside: Callable = lambda _slot: False, shown: Callable = lambda _key: True,
                 board: Callable | None = None, visiting: Callable = lambda _page: False):
        super().__init__()
        self.visiting = visiting
        self.panels, self.pages, self.content, self.shown = panels, pages, content, shown
        own = Board()
        self.board = board or (lambda: own)
        self.made = {}                 # slot → 外壳，造过的都在，一直挂在台面上
        self.shells = {}               # 当前页上的外壳：编号 → 外壳
        self.gone = lambda _page: None                     # 这一整页在外面时，原处摆的那张说明
        self.house = lambda: house([self], lambda slot: None if outside(slot) else self)
        self.step = nullcontext                            # 包住用户的一次动作，撤销就退这一次，见 edit.History
        self.hand = lambda _panel, event: event.ignore()   # 按住一块拖的时候谁来管，见 drag.Carry
        self.note = None                                   # 现在摆着的那张说明
        self.editing = self.live = False
        self.current = None
        self.lent = 0                  # 右边那一列「加面板」借走了多宽
        self.columns, self.shape = [], None
        self.bars, self.gaps = [], []  # 每栏一根滚动条，两栏中间一条缝，用得着才露面
        self.soon = QTimer(self, singleShot=True, interval=0)
        self.soon.timeout.connect(self.place)
        self.going = []                # 正在滑过去的：(外壳, 从哪来, 停在哪)
        self.gliding = QVariantAnimation(self, startValue=0., endValue=1., duration=look.SHIFT_MS)
        self.gliding.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.gliding.valueChanged.connect(self._glided)
        theme.changed.connect(self._style_bars)
        QApplication.instance().focusChanged.connect(self._reveal)

    # ---- 数据 ----
    def whole(self) -> bool:
        """这一页是整页搬来的，铺满，不留边。"""
        return len(self.shells) == 1 and next(iter(self.shells.values())).plain

    def room(self) -> tuple:
        """能用的宽和高。高按整个窗口算，并先把提醒条的地方留出来，这样提醒条出现和消失都不会让页面换摆法。"""
        return max(1, self.width() - 2 * MARGIN), self.window().height() - ABOVE - 2 * MARGIN

    def _rule(self, page: str) -> tuple:
        """这一页照哪份摆法、摆哪几块。被带过来看的那种整页都摆，不然要找的那一块可能不在；只去掉这会儿真没有的。"""
        return (None, lambda key: key in self.panels and self.panels[key].when()) if self.visiting(page) else (self.board().pages.get(page), self.shown)

    def _usual(self, shown: Callable) -> list:
        """没动过这一页时用哪种摆法，还没并栏。右边拉着「加面板」、台面临时变窄的，照没变窄时挑：动一下记下的是它，眼前画的也得是它，栏才对得上。"""
        wide, high = self.room()
        return pick(self.pages[self.current], None, self.panels, wide + self.lent, high, shown)

    def folded(self) -> list:
        mine, shown = self._rule(self.current)
        return fold(self.pages[self.current], mine if only(mine or (), shown) else self._usual(shown), self.panels, *self.room(), shown)

    def keys(self, page: str) -> list:
        """这一页上有哪几块：用户动过就照他的，没动过照登记表。这会儿摆不下的也算。"""
        wide, (mine, shown) = self.pages[page].wide, self._rule(page)
        columns = only(mine or (), shown) or only(wide, shown) or wide
        return [key for _w, keys in columns for key in keys]

    def hidden(self) -> list:
        """用户从眼前这页收起来的：现在这么大的窗口，没动过时该有、眼前却没有的，和他亲手收的。
        只看前一半不够：大窗口里带来的大地图，在小窗口里收掉，没动过时小窗口里本来就没有它，会再也加不回来。"""
        if self.note is not None or self.current not in self.board().pages or self.visiting(self.current):
            return []
        keys = [key for _w, keys in self._usual(self.shown) for key in keys] + self.board().hid.get(self.current, [])
        return [key for key in dict.fromkeys(keys) if key in self.panels and key not in self.shells and self.shown(key)]

    def slot(self, key: str, page: str = "") -> str:
        """这一块在台面上叫什么。轻的每一页各有一份，只有一份的在哪一页都是它自己。"""
        return key if self.panels[key].one else f"{page or self.current}/{key}"

    def panel(self, slot: str) -> Panel:
        """第一次用到才造，造好就不扔。里面还是空的，内容由 house() 送来。"""
        shell = self.made.get(slot)
        if shell is None:
            shell = Panel(self.panels[slot.rpartition("/")[2]], self, slot)
            shell.hide()                                    # 不说藏，台面露面时它跟着露面，浮在别的东西上面
            # 新内容直接在外壳里造。先当独立窗口造好再搬进来，Qt 会给整棵控件树再套一遍样式。
            token = _building.set(shell)
            try:
                body = self.content(slot)
            except Exception:
                shell.deleteLater()
                raise
            finally:
                _building.reset(token)
            if isinstance(body, Text):                      # 做坏了只留一句提示，半成品也要清掉
                for part in shell.findChildren(Body):
                    part.deleteLater()
            self.made[slot] = shell
            shell.body = body
            shell.set_editing(self.editing, self.live)
            shell.hand = lambda panel, event: self.hand(panel, event)
            for name in ("out", "back", "find"):
                getattr(shell, name).connect(getattr(self, name))
            shell.nudge.connect(self.nudged)
            shell.grew.connect(self.soon.start)
            if isinstance(body, Body):
                body.seek.connect(self.show_me)
        return shell

    def drop(self, page_key) -> None:
        """这一页没有了（插件被卸载、脚本更新）。内容已经拿走，把外壳也扔掉。别的页上也有的那块，登记和它自己那份都留着。
        他摆的那份不动：更新脚本是先拿走再放回来，清了就回不来了；真卸载了，留着也不碍事。"""
        gone = self.pages.pop(page_key)
        used = {key for page in self.pages.values() for _w, keys in page.wide for key in keys}
        self.toss(page_key)
        for key in {key for _w, keys in gone.wide for key in keys} - used:
            self.toss(page_key, key)
            del self.panels[key]
        if self.current == page_key:
            self.current, self.shape, self.shells = None, None, {}

    def reset(self, page: str = "") -> None:
        """回到默认的摆法。不说哪一页就是每一页，自己建的页不动：它没有默认的样子，清了就等于删了。单说自己建的那一页，回到刚建好时。"""
        with self.step():
            board = self.board()
            for key in [page] if page else [key for key in [*board.pages, *board.hid] if not OWN.fullmatch(key)]:
                board.hid.pop(key, None)
                if OWN.fullmatch(key):
                    board.pages[key] = _loose(self.pages[key].wide)
                else:
                    board.pages.pop(key, None)
            self.lay()

    def keep(self, page: str, key: str, board=None) -> None:
        """放回去时，它原来那一栏已经没了、被收起来了，就加到最后一栏最下面。没动过的页照默认的摆，总有它的地方。board：不说就是眼前这一份。"""
        columns = (board or self.board()).pages.get(page)
        if columns and not any(key in keys for _w, keys in columns):
            columns[-1][1].append(key)

    # ---- 挪 ----
    def where(self, key):
        """在当前这页的第几栏第几个，按眼前看到的算。不在这页是 None。"""
        return next(((c, keys.index(key)) for c, keys in enumerate(self.shape or ()) if key in keys), None)

    def _look(self) -> tuple:
        return self.shape, [column.rect.width() for column in self.columns]

    def _his(self) -> list:
        """他这一页的摆法，要改的就是它。没动过的，从眼前用的那种摆法起，窄窗口里并着的几栏还分开记，放宽了还是几栏。
        他留的那几块这会儿一块都没有，眼前画的也是默认的：一样从默认的起，他那几块接在最后，别丢了。"""
        pages = self.board().pages
        mine = pages.get(self.current, [])
        if not only(mine, self.shown):
            pages[self.current] = self._usual(self.shown)
            pages[self.current][-1][1] += [key for _w, keys in mine for key in keys]
        return pages[self.current]

    def _change(self, act: Callable) -> bool:
        """改眼前这页的摆法：act(columns) 直接改存着的那份。看着没变就当没动过，不占一步撤销。"""
        pages, page = self.board().pages, self.current
        before, was = deepcopy(pages.get(page)), self._look()
        with self.step():
            columns = self._his()
            act(columns)
            columns[:] = [column for column in columns if column[1]]
            self.lay()
            if self._look() != was:
                return True
            if before is None:
                del pages[page]
            else:
                pages[page] = before
            return False

    def _fits(self, key, to: int | None = None) -> bool:
        """把这一块挪到眼前的第几栏，放不放得下。不说第几栏，就是单独再开一栏。只剩一栏的，再窄也只能这样。"""
        columns = [[k for k in keys if k != key] + [key] * (c == to) for c, keys in enumerate(self.shape)] + [[key]] * (to is None)
        columns = [[1, keys] for keys in columns if keys]
        return len(columns) < 2 or need(columns, self.panels) <= self.room()[0]

    def shift(self, key, column: int, index: int, *, new_column: bool = False) -> bool:
        """挪到眼前的第几栏第几个（先把它拿走再数），或者在最左、最右新开一栏。存着的那份比眼前多几栏时，只动该动的。
        还不在这一页的就是加进来。"""
        here = self.where(key)
        if here is None and not self.shown(key):
            return False
        shape = [[k for k in keys if k != key] for keys in self.shape]

        def reorder(columns):                              # 同一栏里换先后：每一栏还是那么多块，换里面是谁
            shape[column].insert(index, key)
            turn = iter(shape[column])
            for item in columns:
                item[1][:] = [next(turn) if k in shape[column] else k for k in item[1]]

        def carry(columns):
            while new_column and column and len(only(columns, self.shown)) > len(self.shape):      # 新开在右边：并着的那几栏先真的并上
                keys = columns.pop()[1]
                columns[-1][1] += keys
            for item in columns:
                if key in item[1]:
                    item[1].remove(key)
            if new_column:
                columns.insert(len(columns) if column else 0, [4, [key]])
                return
            beside = shape[column]
            near, after = (beside[index], 0) if index < len(beside) else (beside[-1], 1)
            keys = next(keys for _w, keys in columns if near in keys)
            keys.insert(keys.index(near) + after, key)
        done = self._change(reorder if not new_column and here is not None and column == here[0] else carry)
        shell = self.shells[key]
        self.bring(self.where(key)[0], shell.y(), shell.height())        # 挪到看不见的地方了，滚过去
        return done

    def can(self, key, way: str) -> bool:
        """这个方向还能不能挪、还宽不宽得了。不能就把按钮变灰，不让人白点。"""
        if self.where(key) is None or self.visiting(self.current):       # 简易里被带到进阶才有的页，都只看得，改了不算
            return False
        c, i = self.where(key)
        if way in ("wider", "narrower"):
            folded, wide = self.folded(), self.room()[0]
            before = shares(folded, self.panels, wide)
            self._level(folded, before)
            folded[c][0] = self._share(folded[c][0], way == "wider")
            return len(folded) > 1 and any(abs(a - b) > 2 for a, b in zip(shares(folded, self.panels, wide), before))
        if way in ("up", "down"):
            return i > 0 if way == "up" else i < len(self.shape[c]) - 1
        to = c + (1 if way == "right" else -1)
        if 0 <= to < len(self.shape):
            return self._fits(key, to)                           # 旁边那栏跟着变宽，放不下的话整页会并成一长条，再也挪不回来
        return len(self.shape[c]) > 1 and self._fits(key)        # 到了最边上就新开一栏，这一栏得还有别的块

    @staticmethod
    def _share(share: float, more: bool) -> float:
        return min(SHARES[1], max(SHARES[0], share * (1.25 if more else .8)))

    def tight(self, key, way: str) -> bool:
        """往左、往右按不动，只是因为窗口不够宽。"""
        c, _i = self.where(key)
        at_end = c == {"left": 0, "right": len(self.shape) - 1}.get(way)
        return way in ("left", "right") and not self.can(key, way) and not (at_end and len(self.shape[c]) == 1)

    def nudge(self, key, way: str) -> bool:
        """不会拖的人用的四个方向。到了最边上再往外，就新开一栏，和拖到边上一样。挪不动返回 False。"""
        if not self.can(key, way):
            return False
        c, i = self.where(key)
        if way in ("up", "down"):
            return self.shift(key, c, i + (1 if way == "down" else -1))
        to = c + (1 if way == "right" else -1)
        if 0 <= to < len(self.shape):
            return self.shift(key, to, min(i, len(self.shape[to])))
        return self.shift(key, max(0, to), 0, new_column=True)

    def widen(self, key, more: bool) -> bool:
        """这一栏宽一点或窄一点。只有一栏、或者已经到头了，返回 False。"""
        if not self.can(key, "wider" if more else "narrower"):
            return False
        c = self.where(key)[0]

        def act(columns):
            mine = self._seen(columns)
            self._level(mine, [column.rect.width() for column in self.columns])
            mine[c][0] = self._share(mine[c][0], more)
        return self._change(act)

    def _seen(self, columns) -> list:
        """存着的那几栏里，眼前这几栏各是哪一栏。并着的算它左边那一栏的。"""
        return [next(column for column in columns if keys[0] in column[1]) for keys in self.shape]

    @staticmethod
    def _level(columns, widths) -> None:
        """把每栏的比例换算成眼前真有的宽窄。有的栏被最窄的撑着，存着的比例和看到的对不上，照它算会动不了，或者一下跳一大截。"""
        total = sum(column[0] for column in columns)
        for column, one in zip(columns, widths):
            column[0] = min(SHARES[1], max(SHARES[0], total * one / sum(widths)))

    def spread(self, c: int, wide: int) -> None:
        """拖第 c 栏右边的缝：它改成这么宽，右边那栏让出来，别的栏不动，谁都不窄于最窄的。边拖边叫，算不算一步由 Gap 管。"""
        columns = self._his()
        least = lambda i: max(self.panels[key].min_w for key in self.shape[i])
        widths = [column.rect.width() for column in self.columns]
        both = widths[c] + widths[c + 1]
        widths[c] = max(least(c), min(wide, both - least(c + 1)))
        widths[c + 1] = both - widths[c]
        self._level(self._seen(columns), widths)
        self.place()

    def set_shown(self, key, on: bool) -> bool:
        """收起来，或者加回这一页最后一栏最下面。最后一块收不掉，页面不会变成一片空白。"""
        if on == (self.where(key) is not None) or self.visiting(self.current) or not (self.shown(key) if on else len(self.shells) > 1):
            return False

        def act(columns):
            if on:
                columns[-1][1].append(key)
            for item in columns:
                if not on and key in item[1]:
                    item[1].remove(key)
        with self.step():
            if done := self._change(act):
                hid = self.board().hid
                hid[self.current] = [each for each in hid.get(self.current, ()) if each != key] + [key] * (not on)
                if not hid[self.current]:
                    del hid[self.current]
        return done

    def add(self, key, spot: Spot | None = None) -> bool:
        """加一块到眼前这一页。spot 是拖过来松手的地方，不说就放在最后一栏最下面。已经在的、这会儿没有的返回 False。"""
        if spot is None:
            return self.set_shown(key, True)
        return self.where(key) is None and self.shift(key, spot.column, spot.index, new_column=spot.fresh)

    def toss(self, page: str, only: str = "") -> None:
        """这一页自己那几份，和全软件只有一份的 only，内容连外壳一起扔。留着的话，同一个编号的页回来时拿到的是旧的。"""
        for slot in [slot for slot in self.made if slot == only or slot.startswith(f"{page}/")]:
            shell = self.made.pop(slot)
            if shell in self.shells.values():                   # 正摆着的，下次重摆之前不能再照那份排位置
                self.shape, self.shells = None, {key: one for key, one in self.shells.items() if one is not shell}
            shell.hide()
            shell.deleteLater()

    def forget_page(self, page: str) -> None:
        """自己建的页删掉了。全软件只有一份的不在里面，留着。"""
        self.pages.pop(page, None)
        self.toss(page)
        if self.current == page:
            self.current, self.shape, self.shells = None, None, {}

    # ---- 拖到哪 ----
    def aim(self, key, point: QPoint) -> Spot | None:
        """拖着这一块到了台面上的这个位置，松手会落在哪。最边上是新开一栏；它自己就是最边上单独那一栏的，等于没动。
        那一栏会跟着变宽、放不下的，返回 None：硬放的话整页会并成一长条。
        这一页是整页搬来的一整块、没分栏的，就看鼠标在左半边还是右半边。"""
        if not self.columns:
            side = int(point.x() > self.width() // 2)
            return Spot(side, 0, True) if self._fits(key) else Spot(0, int(point.y() > self.height() // 2), False, True)
        rects, (c, _i) = [column.rect for column in self.columns], self.where(key) or (-1, 0)
        side = 0 if point.x() < rects[0].left() + EDGE else len(rects) if point.x() > rects[-1].right() - EDGE else None
        tight = False
        if side is not None and not (c >= 0 and len(self.shape[c]) == 1 and c == min(side, len(rects) - 1)):
            if self._fits(key):
                return Spot(side, 0, True)
            tight = True
        c = next((c for c, rect in enumerate(rects) if point.x() <= rect.right() + GAP // 2), len(rects) - 1)
        if not self._fits(key, c):
            return None
        return Spot(c, sum(point.y() > self.shells[one].geometry().center().y() for one in self.shape[c]), False, tight)

    def land(self, key, spot: Spot) -> bool:
        """在这里松手。落回原处返回 False，不占一步撤销。"""
        if self.where(key) is None:
            return False
        if spot.fresh:
            return self.shift(key, spot.column, 0, new_column=True)
        c, i = self.where(key)
        index = spot.index - (c == spot.column and spot.index > i)       # 先拿起来再放下，后面的都往上补了一位
        return (spot.column, index) != (c, i) and self.shift(key, spot.column, index)

    # ---- 滑过去 ----
    def seats(self) -> dict:
        """每一块现在在哪。挪之前记一份，挪完交给 glide()。"""
        return {shell: shell.pos() for shell in self.shells.values()}

    def glide(self, seats: dict) -> None:
        """换了位置的那几块从原来的地方滑过去，看得出谁去了哪。大小先到位，只有位置在动；Windows 里关了动画就直接到位。"""
        self.going = [(shell, old, shell.pos()) for shell, old in seats.items() if shell.isVisible() and old != shell.pos()]
        if self.going and native.animated():
            self.gliding.start()

    def _glided(self, part: float) -> None:
        for shell, old, new in self.going:
            shell.setGeometry(QRect(old + (new - old) * part, shell.size()))

    def still(self) -> None:
        """还在滑的直接到位。要用到位置之前先叫一声。"""
        if self.gliding.state() == QVariantAnimation.State.Running:
            self.gliding.stop()
            self._glided(1.)

    # ---- 画出来 ----
    def go(self, key) -> None:
        if key != self.current:
            self.current = key
            self.columns = []          # 换了一页，从头滚起。只是挪一块的话，滚到哪还在哪
            self.lay()

    def lay(self) -> None:
        """换一种摆法，或者换一页。留在眼前的只挪位置，它自己感觉不到；这页没有的才藏起来，它的定时器该停就停。"""
        self.still()
        note = self.gone(self.current)
        if self.note is not None and self.note is not note:
            self.note.hide()
        self.note = note
        self.shape = [] if note is not None else [keys for _w, keys in self.folded()]
        self.shells = {key: self.panel(self.slot(key)) for keys in self.shape for key in keys}
        here = set(self.shells.values())
        self.house()
        for shell in here:
            shell.share(len(here) > 1, self.editing)
        for shell in self.made.values():
            if shell not in here:
                shell.hide()
        self.place()
        for shell in self.shells.values():
            shell.show()
        if note is not None:
            note.show()
        self._tab_order()
        self.changed.emit()

    def _tab_order(self) -> None:
        """按 Tab 走完一栏，先到它右边那条缝，再到下一栏。"""
        if len(self.shells) > 1:
            in_order([area for c, keys in enumerate(self.shape) for area in (*(self.shells[key] for key in keys), *self.gaps[c:c + 1])])

    def heights(self, keys, width: int, room: int) -> dict:
        """一栏里每块多高。先保证最矮的够用，剩下的由能伸缩的平分，到顶为止。"""
        tall = {key: self.shells[key].tall(width) for key in keys}
        rest = [key for key in keys if self.panels[key].grow]
        left = room - GAP * (len(keys) - 1) - sum(tall[key] for key in keys if key not in rest)
        while rest:
            each = left // len(rest)
            stuck = {key: tall[key] for key in rest if tall[key] >= each}
            if not stuck:                                  # 有最高限制的。平时不画标题的，调整时多出标题那一行，里面的东西不能跟着缩
                most = {key: self.panels[key].max_h + HEAD * (self.editing and self.panels[key].bare) for key in rest if self.panels[key].max_h}
                stuck = {key: high for key, high in most.items() if high <= each}
            if not stuck:
                tall.update(dict.fromkeys(rest, each))
                break
            for key, value in stuck.items():
                tall[key] = value
                left -= value
                rest.remove(key)
        return tall

    def place(self) -> None:
        """算出每块在哪、多大，直接摆过去。"""
        if self.current is None:
            return
        if self.note is not None or self.whole():
            self.columns = []
            cover = self.note or next(iter(self.shells.values()))
            cover.clearMask()                              # 大地图只有一个外壳，在首页上滚到栏外被裁掉过的，到了自己那一页要还回来，不然一片空白
            cover.setGeometry(self.rect())
            self._show_bars()
            return
        folded, room = self.folded(), max(1, self.height() - 2 * MARGIN)
        if [keys for _w, keys in folded] != self.shape:
            return
        x, before, self.columns = MARGIN, self.columns, []
        for c, ((_weight, keys), wide) in enumerate(zip(folded, shares(folded, self.panels, self.room()[0]))):
            column = Column(QRect(x, MARGIN, wide, room))
            column.tall = self.heights(keys, wide, room)
            if sum(column.tall.values()) + GAP * (len(keys) - 1) > room:         # 放不下：让出滚动条的位置再算一次
                column.tall = self.heights(keys, wide - BAR, room)
                column.over = sum(column.tall.values()) + GAP * (len(keys) - 1) - room
                column.offset = min(before[c].offset, column.over) if c < len(before) else 0
            self.columns.append(column)
            self._slide(c)
            x += wide + GAP
        self._show_bars()
        if self.gliding.state() == QVariantAnimation.State.Running:         # 滑到一半，里面的字折了行、高矮变了：换个地方停，接着滑
            self.going = [(shell, old, shell.pos()) for shell, old, _new in self.going]
            self._glided(self.gliding.currentValue())

    def _slide(self, c: int) -> None:
        """按滚到哪了，把这一栏摆好。露在栏外的部分裁掉。"""
        column = self.columns[c]
        y, wide = column.rect.top() - column.offset, column.rect.width() - (BAR if column.over else 0)
        for key in self.shape[c]:
            shell = self.shells[key]
            shell.setGeometry(column.rect.left(), y, wide, column.tall[key])
            y += column.tall[key] + GAP
            seen = shell.geometry() & column.rect
            if seen == shell.geometry():
                shell.clearMask()
            else:
                shell.setMask(QRegion(seen.translated(-shell.pos()) if not seen.isEmpty() else QRect(-2, -2, 1, 1)))

    # ---- 滚动 ----
    def _style_bars(self) -> None:
        for bar in self.bars:
            style(bar)

    def _show_gaps(self) -> None:
        count = max(0, len(self.columns) - 1) if self.editing and not self.visiting(self.current) else 0
        if len(self.gaps) < count:
            self.gaps += [Gap(self, c) for c in range(len(self.gaps), count)]
            self._tab_order()
        for c, gap in enumerate(self.gaps):
            if c < count:
                rect = self.columns[c].rect
                gap.setGeometry(rect.right() + 1, rect.top(), GAP, rect.height())
            gap.setVisible(c < count)

    def _show_bars(self) -> None:
        self._show_gaps()
        while len(self.bars) < len(self.columns):
            bar = QScrollBar(Qt.Orientation.Vertical, self)
            bar.valueChanged.connect(lambda value, c=len(self.bars): self.roll(c, value))
            style(bar)                                          # 台面自己不带样式，不挂的话是系统那种白的
            self.bars.append(bar)
        for c, bar in enumerate(self.bars):
            column = self.columns[c] if c < len(self.columns) else None
            if column is None or not column.over:
                bar.hide()
                continue
            bar.blockSignals(True)
            bar.setRange(0, column.over)
            bar.setPageStep(column.rect.height())
            bar.setSingleStep(40)
            bar.setValue(column.offset)
            bar.blockSignals(False)
            bar.setGeometry(column.rect.right() - 7, column.rect.top(), 8, column.rect.height())
            bar.show()
            bar.raise_()

    def roll(self, c: int, value: int) -> None:
        self.still()
        column = self.columns[c]
        value = max(0, min(value, column.over))
        if value != column.offset:
            column.offset = value
            self._slide(c)
            self.bars[c].setValue(value)

    def wheelEvent(self, event) -> None:
        """面板自己用不着的滚轮会传到这里，滚鼠标下面那一栏。"""
        for c, column in enumerate(self.columns):
            if column.over and column.rect.contains(event.position().toPoint()):
                self.roll(c, column.offset - event.angleDelta().y() // 2)
                event.accept()
                return
        event.ignore()

    def _reveal(self, old, now) -> None:
        """用 Tab 键走到栏外的按钮时，把它滚进来。鼠标点的、切回这个窗口时还给它的都不滚：手底下的东西一动，这一下就点到别处去了。"""
        if (old is None or now is None or not self.columns or not self.isAncestorOf(now) or not self.window().isAncestorOf(old)
                or QApplication.mouseButtons() != Qt.MouseButton.NoButton):
            return
        for c, keys in enumerate(self.shape or ()):
            if any(self.shells[key].isAncestorOf(now) for key in keys):
                self.bring(c, now.mapTo(self, QPoint(0, 0)).y(), now.height())

    def show_me(self, widget: QWidget) -> QRect | None:
        """把装着它的那一块滚进来，返回那一栏露在外面的范围。不在哪一栏里的是 None。"""
        self.still()
        for c, keys in enumerate(self.shape or ()):
            for shell in (self.shells[key] for key in keys):
                if self.columns and (shell is widget or shell.isAncestorOf(widget)):
                    at = widget.mapTo(self, QPoint(0, 0)).y()
                    self.bring(c, at, widget.height())
                    return self.columns[c].rect
        return None

    def bring(self, c: int, top: int, tall: int) -> None:
        """把这一栏滚到看得见这一段。比整栏还高的，先保证看得见上边。"""
        if not self.columns:                               # 只剩整页搬来的一块，铺满了，没有栏可滚
            return
        column, rect = self.columns[c], self.columns[c].rect
        if top < rect.top():
            self.roll(c, column.offset - (rect.top() - top) - GAP)
        elif top + tall > rect.bottom() + 1:
            self.roll(c, column.offset + min(top + tall - rect.bottom() + GAP, top - rect.top()))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.shape is None:         # 还没摆过。小窗里的那个先造好、藏着，等它露面、知道自己多大再摆
            return
        if self.note is not None or self.whole() or [keys for _w, keys in self.folded()] == self.shape:
            self.place()
        else:
            self.lay()                 # 摆法变了才重摆

    def set_editing(self, on: bool, live: bool = False) -> None:
        self.editing, self.live = on, live
        for shell in self.made.values():
            shell.set_editing(on, live)
        self.place()


class PageBench(Workbench):
    """整页拿出去时，小窗里的那个台面。一直是这一页，和主窗口照同一份摆法。调整只在主窗口里，这里只看只用。"""

    def __init__(self, main: Workbench, page: str):
        super().__init__(main.panels, main.pages, main.content, shown=main.shown, board=main.board, visiting=main.visiting)
        self.current, self.above = page, None              # above：小窗顶上放停止、提醒的那一片

    def room(self) -> tuple:
        """高按整个小窗算，并先把停止那一条和一条提醒的地方留出来，它们出现和消失都不换摆法。"""
        above = self.above.height() if self.above is not None else 0
        return max(1, self.width() - 2 * MARGIN), self.height() + above - look.FLOAT_BAR_H - look.ALERT_H - 2 * MARGIN

    def minimumSizeHint(self) -> QSize:
        """最窄一栏一栏往下摞也放得下，再矮就各栏自己滚。"""
        return QSize(max(self.panels[key].min_w for key in self.keys(self.current)) + 2 * MARGIN, 236)


class Gap(QWidget):
    """两栏中间的缝。按住左右拖改宽窄，键盘停在上面按左右键也行。只在正在调整的时候有。"""

    def __init__(self, bench: Workbench, c: int):
        super().__init__(bench)
        self.bench, self.c, self.hot = bench, c, False
        self.start, self.wide = None, 0                    # 按下时鼠标在哪，左边那栏多宽
        self.hold = self.before = None                     # 已经在拖：撤销里的那一步，和拖之前的摆法
        self.setCursor(Qt.CursorShape.SplitHCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(t("edit.gap"))
        self.setToolTip(t("edit.gap_tip"))
        self.hide()

    def paintEvent(self, _event) -> None:
        """平时中间露一小截，鼠标放上来、键盘走到，就拉满。"""
        painter, tall = QPainter(self), self.height() if self.hot or self.hasFocus() or self.start is not None else 44
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(theme.color("accent"))
        painter.drawRoundedRect(QRectF(self.width() / 2 - 2, (self.height() - tall) / 2, 4, tall), 2, 2)

    def event(self, event) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.Enter, QEvent.Type.Leave):
            self.hot = kind == QEvent.Type.Enter
            self.update()
        elif kind in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            self.update()
        elif kind in (QEvent.Type.WindowDeactivate, QEvent.Type.Hide):
            self.finish(False)                             # 拖到一半切去别的程序、锁上了，当没拖过
        return super().event(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.start, self.wide = event.globalPosition().toPoint().x(), self.bench.columns[self.c].rect.width()
            self.update()

    def mouseMoveEvent(self, event) -> None:
        if self.start is None:
            return
        far = event.globalPosition().toPoint().x() - self.start
        if self.hold is None and abs(far) >= 3:
            self.take()
        if self.hold is not None:
            self.bench.spread(self.c, self.wide + far)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.finish(self.bench.columns[self.c].rect.width() != self.wide if self.columned() else False)

    def take(self) -> None:
        """开始改了。从这里到 finish() 算一步撤销。"""
        self.hold, self.before = self.bench.step(), deepcopy(self.bench.board().pages.get(self.bench.current))
        self.hold.__enter__()

    def columned(self) -> bool:
        """这条缝两边现在真有两栏。"""
        return self.c + 1 < len(self.bench.columns)

    def finish(self, keep: bool) -> None:
        """不拖了。keep：留下现在的宽窄；不然退回拖之前，也不占一步撤销。"""
        self.start = None
        self.update()
        if self.hold is None:
            return
        hold, bench, self.hold = self.hold, self.bench, None
        if not keep:
            pages = bench.board().pages
            if self.before is None:
                pages.pop(bench.current, None)
            else:
                pages[bench.current] = self.before
            bench.place()
        hold.__exit__(None, None, None)
        bench.changed.emit()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape and self.start is not None:
            self.finish(False)
        elif event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right) and self.start is None and self.columned():
            wide = self.bench.columns[self.c].rect.width()          # 往左：右边那栏变宽。和鼠标拖一样，照眼前的宽窄算
            self.take()
            self.bench.spread(self.c, round(wide * (.87 if event.key() == Qt.Key.Key_Left else 1.15)))
            self.finish(self.bench.columns[self.c].rect.width() != wide)
        else:
            super().keyPressEvent(event)


def in_order(areas, before: QWidget | None = None) -> None:
    """按 Tab 键走的先后和眼前看到的一样。控件是陆续造出来的，默认先后不对。areas 里一片接一片，片里保持原来的先后。
    before 是排在它们前面的那个控件。"""
    chains = {area: [] for area in areas}
    # 焦点链串着所有打开过的页。只问这几块里的控件，刚挪进来、暂时藏着的也算。
    members = set(chains)
    for area in chains:
        members.update(area.findChildren(QWidget))
    first = widget = areas[0]
    while True:                        # Qt 把整个窗口的控件串成一圈，顺着走一遍，看每个能用键盘点到的在哪一片里
        if widget in members and widget.focusPolicy() & Qt.FocusPolicy.TabFocus:
            up = widget
            while up is not None and up not in chains:
                up = up.parentWidget()
            if up is not None:
                chains[up].append(widget)
        widget = widget.nextInFocusChain()
        if widget is first:
            break
    for chain in chains.values():
        for widget in chain:
            if before is not None:
                QWidget.setTabOrder(before, widget)
            before = widget
