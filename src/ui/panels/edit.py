"""调整界面用的几样：撤销、页面上面那一条、点按钮出来的小卡，和它们上面的按钮按下去做什么。
怎么摆在 bench.py，哪些小窗在外面在 host.py。
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer
from PySide6.QtWidgets import QApplication, QFrame, QSizePolicy, QVBoxLayout, QWidget
from ok.ui.qt.kit.popover import Popover
from ok.ui.qt.kit.theme import theme
from shiboken6 import isValid

from src.ui.floating import EditStrip
from src.ui.panels import Button, Text, named, style
from src.ui.texts import t

STEPS = 20                             # 撤销能退几步
SAY_MS = 8000                          # 「收起来了」这种话在调整条上写多久，和小提示一样


class History:
    """撤销。一步记一份整的样子，退的时候整份换回去，所以不用管那一步做的是什么。只在这次打开时有，不存盘。"""

    def __init__(self, take: Callable, put: Callable, kept: Callable = lambda: None, seen: Callable | None = None):
        """take() 给出现在的样子，put(样子) 换回去，kept() 在记了一步、退了一步以后叫：该存盘了。seen() 给出其中看得见的那些。"""
        self.take, self.put, self.kept, self.steps, self.count, self.busy = take, put, kept, [], 0, False
        self.seen = seen or take

    @contextmanager
    def step(self):
        """包住用户的一次动作，就是一步。里面再套的算同一步，什么都没变就不记。"""
        if self.busy:
            yield
            return
        self.busy, before = True, self.take()
        try:
            yield
        finally:
            self.busy = False
            if self.take() != before:
                self.count += 1                # 一共动过几次，自动锁上靠它知道人还在调
                self.steps.append(before)
                del self.steps[:-STEPS]
                self.kept()

    @contextmanager
    def aside(self):
        """包住软件自己收拾的那些，不是他调的，一步都不记。"""
        was, self.busy = self.busy, True
        try:
            yield
        finally:
            self.busy = was

    def undo(self) -> bool:
        """退一步。put 返回 False 是现在退不了、为什么它自己说过了：这一步留着，也不去退更早的。"""
        if not self.steps or self.busy:
            return False
        self.busy, done = True, False
        try:
            self.count += 1
            while self.steps:                  # 退了也看不出变化的（拿出去的那块，后来软件自己收了）接着退，不让人点了没反应
                before, step = self.seen(), self.steps.pop()
                if self.put(step) is False:
                    self.steps.append(step)
                    break
                done = True
                if self.seen() != before:
                    break
        finally:
            self.busy = False
        if done:
            self.kept()
        return done

    def forget(self) -> None:
        self.steps.clear()


# ---- 点按钮出来的小卡 ----
@dataclass(frozen=True)
class Item:
    """小卡上的一行。why 是现在按不动的原因：None 就是能按，空串是按不动、没什么可说的。"""
    text: str
    act: Callable
    why: str | None = None
    stays: bool = False                # 点了小卡不收，能接着点
    variant: str = "subtle"


class Card(Popover):
    """「挪动」「收起来的」「恢复默认样子」共用的一张。鼠标点；只用键盘就上下键在能按的之间走，回车按，Esc 收起来，焦点回到打开它的那个按钮。"""

    def __init__(self, window: QWidget, lift: Callable[[bool], None]):
        """lift：开着的时候，主窗口先盖到按着图钉的小窗上面。"""
        super().__init__(window)
        self.main, self.lift, self.source, self.make, self.buttons = window, lift, None, None, []
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(8, 8, 8, 8)
        self.box.setSpacing(2)
        theme.uninstall(self)
        theme.changed.connect(self.paint_style)
        self.paint_style()
        QApplication.instance().focusChanged.connect(self._left)

    def paint_style(self) -> None:
        style(self)

    def _left(self, _old, now) -> None:
        """按 Tab 走到小卡外面了，就收。留着它，主窗口会一直提在按着图钉的小窗上面。
        落回打开它的那个按钮不算：鼠标再点它一下是要收，焦点先到，这里先收了的话，那一下又把它打开。"""
        if now is not None and self.isVisible() and now not in (self, self.source) and not self.isAncestorOf(now):
            self.close_popover()

    def open(self, source: QWidget, make: Callable, title: str = "", note: str = "", width: int = 168) -> None:
        """make() 给出这一刻有哪几行，None 是一条分隔线。再点一次同一个按钮就收。"""
        again = self.isVisible() and source is self.source
        self.close_popover()
        if again:
            return
        self.source, self.make, self.buttons = source, make, []
        while (item := self.box.takeAt(0)) is not None:
            item.widget().hide()
            item.widget().deleteLater()
        for words, face in ((title, "panel"), (note, "note")):
            if words:
                self.box.addWidget(Text(words, face, "text" if face == "panel" else "text2"))
        for item in make():
            self.box.addWidget(self._row(item) if item is not None else self._line())
        self.setFixedWidth(width)
        self.sync()
        self.lift(self.main.isAncestorOf(source))          # 从小窗里点出来的就开在那个小窗里，主窗口不用动
        self.popup(source, above=False, gap=6)
        self.walk(1)

    def _row(self, item: Item) -> Button:
        button = Button(item.text, variant=item.variant, size="small")
        button.setMaximumWidth(10 ** 6)
        button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        if item.variant == "subtle":
            button.layout().setStretch(0, 0)   # 单子上的字靠左。带底色的按钮字还在中间
        button.clicked.connect(lambda: self._press(item))
        self.buttons.append(button)
        return button

    @staticmethod
    def _line() -> QFrame:
        line = QFrame()
        line.setObjectName("divider")
        line.setFixedHeight(1)
        return line

    def _press(self, item: Item) -> None:
        if not item.stays:
            self.close_popover()               # 先收，再做：收起一块、恢复默认以后，打开它的那个按钮可能已经没了
        item.act()
        if item.stays and self.isVisible():
            self.sync()

    def sync(self) -> None:
        """能按、不能按的，做完一下马上跟着变。"""
        items = [item for item in self.make() if item is not None]
        if [item.text for item in items] != [button.text() for button in self.buttons]:
            self.close_popover()               # 翻了页、退了一步，小卡上这几行说的已经不是眼前的了
            return
        for button, item in zip(self.buttons, items):
            if item.why is not None and button.hasFocus():
                self.setFocus()                # 变灰之前先把焦点交回小卡。不然 Qt 把它递给下一个，接着按回车，往上就变成往下
            button.setEnabled(item.why is None)
            button.setToolTip(item.why or "")

    def walk(self, way: int) -> None:
        """焦点走到下一个、上一个能按的，到头绕回来。"""
        able, now = [button for button in self.buttons if button.isEnabled()], self.parentWidget().focusWidget()
        if able:
            at = able.index(now) if now in able else (-1 if way > 0 else 0)
            able[(at + way) % len(able)].setFocus(Qt.FocusReason.TabFocusReason)

    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and isinstance(watched, QWidget) \
                and (watched is self or self.isAncestorOf(watched)):
            self.walk(1 if event.key() == Qt.Key.Key_Down else -1)
            return True
        return super().eventFilter(watched, event)

    def reposition(self) -> None:
        """框架的放不下时会往上挪，正好盖住打开它的那个按钮。下面放不下就放到按钮上面，上面也放不下就放旁边。"""
        super().reposition()
        window, source = self.parentWidget(), self.source
        spot, mine = QRect(source.mapTo(window, QPoint(0, 0)), source.size()), self.geometry()
        if not mine.intersects(spot):
            return
        if spot.top() - mine.height() - 6 >= 8:
            mine.moveBottom(spot.top() - 7)
        elif spot.left() - mine.width() - 6 >= 8:
            mine.moveRight(spot.left() - 7)
        elif spot.right() + mine.width() + 14 <= window.width():
            mine.moveLeft(spot.right() + 7)
        self.setGeometry(mine)

    def close_popover(self) -> None:
        if not self.isVisible():
            return
        now = self.parentWidget().focusWidget()
        mine = now is self or now is not None and self.isAncestorOf(now)
        super().close_popover()
        self.lift(False)
        if mine and isValid(self.source) and self.source.isVisible():
            self.source.setFocus()


# ---- 上面那一条 ----
class Strip(EditStrip):
    """解锁以后页面上面的那一条。窄了省那句话，按钮一个都不少。旧界面那条能按住拖出整页，这里不行：每块上也有六个点，拖的是那一块，会弄混。"""

    def __init__(self, host):
        super().__init__(host)
        self.grip.hide()
        self.text.least = 80                           # 只剩一两个字的，看不出说什么，不如空着
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.said = ""
        self.hush = QTimer(self, singleShot=True, interval=SAY_MS)
        self.hush.timeout.connect(self._forget)
        self.add_button = Button(t("edit_adv.add"), "plus", size="small", name=t("edit_adv.add"))            # 只在进阶
        self.add_button.hide()
        self.hidden_button = Button(size="small", variant="tonal")
        self.undo_button = Button(t("edit.undo"), size="small")
        self.reset_button = Button(t("edit.reset"), size="small")
        row = self.layout()
        row.setSpacing(8)
        for at, button in ((2, self.add_button), (3, self.hidden_button), (5, self.undo_button), (7, self.reset_button)):
            row.insertWidget(at, button)
        buttons = [self.add_button, self.hidden_button, self.out_button, self.undo_button, self.all_button, self.reset_button]
        for one, after in zip(buttons, buttons[1:]):
            QWidget.setTabOrder(one, after)            # 按 Tab 走的先后和眼前看到的一样

    def _yield(self, button) -> None:
        """它要变灰、要藏起来了，焦点还在它上面的，先交回这一条。不然 Qt 递给下一个按钮，接着按回车就按到「整页拿出去」「全部放回去」上了。"""
        if button.hasFocus():
            self.setFocus()

    def _show_all(self, _count: int) -> None:
        """一个小窗都没有时也不变灰：点了会说，比一个灰着的按钮清楚。"""
        self.all_button.setText(t("edit.dock_all"))

    def refresh(self) -> None:
        super().refresh()
        host = self.host
        page, title = host.current()
        out, stay = host.is_out(page), self.out_button.toolTip()
        hidden = len(host.bench.hidden()) + len(host.shell.pages.hidden() if host.shell.pages is not None else ())
        self.add_button.setVisible(host.advanced())
        if self.said or not out:                       # 整页在外面时平时写着它在哪，有话要说就先说。stay 是现在拿不出去的原因
            self.text.say(self.said or stay or t("edit.tip_page" if host.bench.whole() else "edit.tip"))
        self.out_button.setText(t("win.dock") if out else t("nav.page_out"))
        self.out_button.setAccessibleName(f"{self.out_button.text()}：{title}")
        self.hidden_button.setText(t("edit.hidden", n=hidden))
        if not hidden:
            self._yield(self.hidden_button)
        self.hidden_button.setVisible(hidden > 0)
        if not host.history.steps:
            self._yield(self.undo_button)
        self.undo_button.setEnabled(bool(host.history.steps))
        self._squeeze()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._squeeze()

    def _squeeze(self) -> None:
        """窗口最窄的时候六个按钮放不下：「加面板」只留图标，挨得近一点，别的都写着字。"""
        row, button = self.layout(), self.add_button
        row.setSpacing(8)
        shown = [one for one in (button, self.hidden_button, self.out_button, self.undo_button, self.all_button, self.reset_button) if not one.isHidden()]
        edge, words = row.contentsMargins(), t("edit_adv.add")
        need = sum(one.sizeHint().width() + row.spacing() for one in shown) + edge.left() + edge.right()
        if not button.text():                          # 现在只有图标，写上字要多宽
            need += button.fontMetrics().horizontalAdvance(words) + 24
        if (text := words if need <= self.width() else "") != button.text():
            button.setText(text)
        if not text and need - button.fontMetrics().horizontalAdvance(words) - 24 > self.width():
            row.setSpacing(4)

    def tell(self, words: str) -> bool:
        """在左边说一句，「撤销」就在旁边。写不全就不写，返回 False，由外壳另外弹。"""
        if self.isHidden() or self.text.fontMetrics().horizontalAdvance(words) > self.text.width():
            return False
        self.said = words
        self.hush.start()
        self.refresh()
        return True

    def quiet(self) -> None:
        """说过的那句不算数了。"""
        self.hush.stop()
        self.said = ""

    def _forget(self) -> None:
        self.quiet()
        self.refresh()


# ---- 按下去做什么 ----
class Editor(QObject):
    """调整条和每块上「挪动」的按钮。"""

    def __init__(self, shell):
        super().__init__(shell)
        self.shell, self.host, self.bench = shell, shell.host, shell.bench
        self.card, strip = Card(shell.window, shell.on_top), shell.host.strip
        strip.hidden_button.clicked.connect(self.list_hidden)
        strip.undo_button.clicked.connect(self.undo)
        strip.all_button.clicked.disconnect()
        strip.all_button.clicked.connect(self.dock_all)
        strip.reset_button.clicked.connect(lambda: self.ask_reset(strip.reset_button))
        self.bench.nudged.connect(self.nudge)
        self.bench.changed.connect(self._changed)

    def _changed(self) -> None:
        if self.card.isVisible():
            self.card.sync()

    def _name(self, key: str) -> str:
        return named(self.bench.panels[key].name)

    def tell(self, words: str, undo: bool = False) -> None:
        """正在调整时写在调整条上，不弹出来盖住按钮。没在调整、或者写不下，才弹小提示。"""
        if not self.host.strip.tell(words):
            self.shell.toast(words, undo=undo)

    def nudge(self, slot: str) -> None:
        """「挪动」那张小卡。待在原地不跟着那一块跑，能一直点，鼠标不用追。"""
        bench, key = self.bench, slot.rpartition("/")[2]
        block, page = bench.shells[key], bench.current
        fixed = t("edit.only_adv") if bench.visiting(page) else ""       # 简易里被带到了进阶才有的页

        def way(name):
            return Item(t(f"edit.{name}"), partial(self._moved, block, bench.nudge, key, name),
                        None if bench.can(key, name) else fixed or (t("edit.tight") if bench.tight(key, name) else ""), stays=True)

        def wide(name):
            return Item(t(f"edit.{name}"), partial(self._moved, block, bench.widen, key, name == "wider"),
                        None if bench.can(key, name) else fixed or (t(f"edit.no_{name}") if len(bench.shape) > 1 else ""), stays=True)

        def make():
            if bench.current != page or bench.where(key) is None:
                return []
            return [*map(way, ("up", "down", "left", "right")), None, *map(wide, ("wider", "narrower")), None,
                    Item(t("edit.hide"), partial(self.put_off, key), fixed or None)]
        self.card.open(block.move_button, make)

    def _moved(self, block, act, *args) -> None:
        seats = self.bench.seats()
        if act(*args):
            self.shell.flash(block)
            self.bench.glide(seats)

    def put_off(self, key: str) -> None:
        if self.bench.set_shown(key, False):
            self.tell(t("edit.hid", name=self._name(key)), undo=True)
        else:
            self.tell(t("edit.last_one"))

    def list_hidden(self) -> None:
        pages, page = self.shell.pages, self.bench.current

        def make():
            if self.bench.current != page:
                return []
            blocks = [Item(self._name(key), partial(self.bring, key)) for key in self.bench.hidden()]
            whole = [Item(t("edit_adv.page_item", name=self.shell.page_name(key)), partial(pages.bring, key)) for key in pages.hidden()]
            return [*blocks, *([None] if blocks and whole else []), *whole]
        self.card.open(self.host.strip.hidden_button, make, title=t("edit.hidden_tip"), width=200)

    def bring(self, key: str) -> None:
        """加回这一页，放在最后一栏最下面。"""
        if self.bench.set_shown(key, True):
            self.shell.flash(self.bench.shells[key])

    def undo(self) -> None:
        self.card.close_popover()
        self.host.history.undo()
        self.host.strip.refresh()

    def dock_all(self) -> None:
        """小窗全部放回去，说一声放了几个。"""
        count = len(self.host.outside())
        left = self.host.dock_all()
        if not count:
            self.tell(t("edit.none_out"))
        elif left:
            self.tell(t("edit.some_in", n=count - left, k=left), undo=count > left)
        else:
            self.tell(t("edit.all_in", n=count), undo=True)

    def ask_reset(self, source: QWidget, page: bool = True) -> None:
        """先问恢复哪些。设置里那个按钮没有「这一页」可说，只有「全部恢复」。"""
        here = self.bench.current                      # 小卡开着的时候软件可能自己翻页，按出来那一刻写着的「这一页」算
        rows = [Item(t("edit.reset_page"), lambda: self.shell.reset(page=here), variant="secondary")] if page else []
        rows.append(Item(t("edit.reset_all"), lambda: self.shell.reset(), variant="primary"))
        self.card.open(source, lambda: rows, title=t("edit.reset_ask"), note=t("edit.reset_note"), width=290)
