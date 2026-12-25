"""「后台桌面」一页顶上那一块。下面是框架自己的那一页，这一块插在它最上面，外壳喂它。

没选在后台跑的：说清这一页是干什么的、现在用的是哪一种，下面那些（启动、画面、开关）先收起来，点进来不会碰巧开出一块后台桌面。
选了的：头一次那几步，做好一样自己打一个勾。早就弄好了的老用户没有这一块，那一页和以前一样。
"""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget
from ok.ui.qt.kit.layout import FlowLayout

from src.ui import look
from src.ui.panels import Body, Button, Feed, Text
from src.ui.panels.p_home import Tick, TodoList
from src.ui.ui_state import desk_page

NEEDS = ("start_button", "state_pill", "info_label", "aspect_view", "view_only_switch", "settings_button", "settings_group")
HIGH = .5                                  # 画面露着的时候，这一块最多占这一页的多高


def fits(tab) -> bool:
    """是不是框架真的那一页。没有这几样的（测试里的替身、框架改了样子），就不插。"""
    return tab is not None and tab.layout() is not None and all(hasattr(tab, name) for name in NEEDS)


class DeskGuide(Body):
    def __init__(self, tab):
        super().__init__()
        self.tab, self.page = tab, None
        self.title, self.lines = Text(face="title"), [Text(face="line") for _ in range(3)]
        self.ticks, self.done = QWidget(), [Tick() for _ in range(4)]
        flow = FlowLayout(self.ticks, spacing=14)
        for tick in self.done:
            flow.addWidget(tick)
        self.list = TodoList(self.ask)
        self.main, self.second = Button(variant="primary"), Button()
        self.main.clicked.connect(lambda: self.page.main and self.ask(self.page.main))
        self.second.clicked.connect(lambda: self.page.second and self.ask(self.page.second))
        inner = QWidget()
        inner.setObjectName("scrollContents")
        self.inner = column = QVBoxLayout(inner)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(look.START_ROW_GAP)
        for widget in (self.title, *self.lines, self.ticks, self.list):
            column.addWidget(widget)
        column.addStretch(1)
        self.area = QScrollArea()                               # 窗口矮的时候这一块自己滚，两个按钮一直在
        self.area.setWidgetResizable(True)
        self.area.setFrameShape(QFrame.Shape.NoFrame)
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.area.setWidget(inner)
        row = QHBoxLayout()
        row.setSpacing(10)
        row.addWidget(self.main)
        row.addWidget(self.second)
        row.addStretch(1)
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(look.START_ROW_GAP)
        box.addWidget(self.area)
        box.addLayout(row)
        box.addStretch(1)
        head = tab.layout().itemAt(0).layout()
        self.name = head.itemAt(0).widget() if head is not None and head.count() else None      # 框架自己的大标题，上面有了就不写两遍
        self.about = next((label for label in tab.findChildren(QLabel, options=Qt.FindChildOption.FindDirectChildrenOnly)
                           if label.wordWrap() and label is not tab.info_label), None)          # 框架那句说明，和上面写的是一回事
        self.shape = ""                                         # 现在收起了哪些：空的都露着，live 画面露着，alone 只有这一块
        self.paint_style()
        self.hide()
        tab.layout().insertWidget(0, self)
        tab.installEventFilter(self)                            # 窗口变矮变高，能占多高跟着变

    def css(self) -> str:
        return TodoList.css()

    def cares(self, feed: Feed):
        return desk_page(feed.facts), feed.facts.desk.live, feed.facts.desk.look_only

    @staticmethod
    def _idle(go, desk) -> bool:
        """在这一页上按了也没用的：人已经在这里了，鼠标已经点得进画面了。首页上还要靠它带过来。他自己开不了启动器的留着，要靠它替他开。"""
        return go is not None and (go.do == "see_desk" or go.do == "desk_hands" and not desk.look_only and not desk.barred)

    def fill(self, feed: Feed) -> None:
        self.page = page = desk_page(feed.facts)
        live = feed.facts.desk.live
        self._share("" if page is None else "live" if live else "alone")
        self.setVisible(page is not None)
        self.tab._kibo_steps = page is not None and bool(page.todo)            # 上面写着停在哪一步的，下面那一行不再说一遍（ok_patches._helper_notice）
        if page is None:
            return
        self.title.setText(page.title)
        for label, line in zip(self.lines, (*page.lines, "", "", "")):
            label.say(line)
            label.dress(ink="text2" if label is self.lines[2] else "text")
        self.ticks.setVisible(live and bool(page.todo))         # 画面露着的时候省着高度：做好没做好的写成一行，只留停着的那一步
        for tick, one in zip(self.done, page.todo):
            tick.show_tick(one.done, one.name)
        self.list.show_todo(tuple(replace(one, go=None) if self._idle(one.go, feed.facts.desk) else one for one in page.todo), short=live)
        for button, press in ((self.main, page.main), (self.second, page.second)):
            button.setVisible(press is not None)
            if press is not None:
                button.setText(press.text)
        self._fit()

    # ---- 和下面那一页分地方 ----
    def _share(self, shape: str) -> None:
        """下面那一页露哪些。只在换样子的时候动一次：里面的「设置」是用户自己拉开、收起的。"""
        if shape == self.shape:
            return
        self.shape, tab = shape, self.tab
        layout = tab.layout()
        layout.setStretchFactor(self, int(shape == "alone"))
        for i in range(layout.count()):
            item = layout.itemAt(i)
            for widget in [item.widget()] if item.widget() is not None else [item.layout().itemAt(n).widget() for n in range(item.layout().count())]:
                if widget is None or widget in (self, tab.settings_group, getattr(tab, "_kibo_notice", None)):
                    continue
                widget.setVisible(shape != "alone" and not (shape and widget in (self.name, self.about, tab.info_label)))
        tab.settings_group.setVisible(shape != "alone" and bool(tab.settings.get("settings_open", False)))

    def open_up(self) -> None:
        """要登录了，先把画面露出来。"""
        self._share("live")

    def _fit(self) -> None:
        """话有多高就占多高，按钮紧跟在下面。放不下的，话自己滚。"""
        for block in (*self.list.rows, self.list, self.ticks):   # 刚收起几步，里层记着的还是收起以前的高
            block.layout().invalidate()
            block.updateGeometry()
        self.inner.invalidate()
        need, press = self.inner.heightForWidth(max(1, self.width())), self.main.sizeHint().height() + look.START_ROW_GAP
        room = round(self.tab.height() * HIGH) if self.shape == "live" else self.tab.height() - 40
        self.area.setFixedHeight(max(40, min(need, room - press)))
        self.setMinimumHeight(self.area.height() + press)
        self.setMaximumHeight(self.area.height() + press if self.shape == "live" else 16777215)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.shape and event.size().width() != event.oldSize().width():
            self._fit()

    def eventFilter(self, watched, event) -> bool:
        if watched is self.tab and event.type() == QEvent.Type.Resize and self.shape:
            self._fit()
        return False

    def leave(self) -> None:
        """外壳拆下来了：下面那一页还原。"""
        self.tab.removeEventFilter(self)
        self.tab._kibo_steps = False
        self._share("")
        self.tab.layout().removeWidget(self)
        self.hide()
        self.setParent(None)
        self.deleteLater()
