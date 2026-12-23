"""「加面板」：台面右边拉出来的一列，进阶里有的每一块都列着。点「加到这页」，或者按住拖到台面上，就加到眼前这一页。
只在进阶、解锁的时候有。翻页不收，锁上、换模式就收；开没开不存盘。"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLineEdit, QScrollArea, QVBoxLayout, QWidget
from ok.ui.qt.kit.theme import theme

from src.ui import look
from src.ui.layout_store import OWN
from src.ui.panels import Button, Text, named, registry, style
from src.ui.texts import TEXTS, t

WIDE = 320


class Row(QWidget):
    """一块：名字、一句说明，右边「加到这页」。已经在这一页的只写一句，点不动也拖不动。"""

    fresh = editing = True                                              # drag.Carry 看的：是还没在台面上的，能拖

    def __init__(self, drawer: "Drawer", spec):
        super().__init__()
        self.drawer, self.spec, self.here, self.home = drawer, spec, False, ""       # home：归在哪一页名下
        self.name, says = named(spec.name), f"says.{spec.id}"
        self.note = t(says) if says in TEXTS else ""                    # 导入的脚本、插件自己的页没有这一句
        words = QVBoxLayout()
        words.setSpacing(1)
        words.addWidget(Text(self.name, "body"))
        if self.note:
            words.addWidget(Text(self.note, "note", "text2"))
        self.add = Button(t("edit_adv.add_do"), size="small", variant="tonal", name=f"{t('edit_adv.add_do')}：{self.name}")
        self.add.clicked.connect(lambda: drawer.put(spec.id))
        self.have = Text(t("edit_adv.add_have"), "note", "text3", wrap=False)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 3, 0, 3)
        row.setSpacing(8)
        row.addLayout(words, 1)
        row.addWidget(self.add)
        row.addWidget(self.have)
        self.show_here(False)

    def show_here(self, here: bool) -> None:
        self.here = here
        if here and self.add.hasFocus():
            self.setFocus()                                             # 停在这一行上。不管的话 Qt 递给下一行的「加到这页」，再按一下回车又多一块
        self.add.setVisible(not here)
        self.have.setVisible(here)
        self.setCursor(Qt.CursorShape.ArrowCursor if here else Qt.CursorShape.OpenHandCursor)

    def fits(self, words: str) -> bool:
        return any(words.casefold() in one.casefold() for one in (self.name, self.note, self.spec.words))

    # 按住拖到台面上：和拖台面上的一块是同一套，见 drag.Carry
    def mousePressEvent(self, event) -> None:
        self.drawer.hand(self, event)

    mouseMoveEvent = mouseReleaseEvent = mousePressEvent


class Drawer(QFrame):
    def __init__(self, shell):
        super().__init__()
        self.shell, self.bench, self.rows, self.heads = shell, shell.bench, {}, {}
        self.hand = lambda _row, event: event.ignore()                  # 换成 drag.Carry 的
        self.setObjectName("drawer")
        self.setFixedWidth(WIDE)
        self.setAccessibleName(t("edit_adv.add"))
        self.shut_button = Button(size="small", variant="subtle", icon="x", name=t("map_adv.close"))
        self.shut_button.clicked.connect(self.shut)
        self.find = QLineEdit()
        self.find.setPlaceholderText(t("edit_adv.add_find"))
        self.find.setAccessibleName(t("edit_adv.add_find"))
        self.find.setClearButtonEnabled(True)
        self.find.textChanged.connect(lambda _text: self.sync())
        head = QHBoxLayout()
        head.addWidget(Text(t("edit_adv.add"), "panel"), 1)
        head.addWidget(self.shut_button)
        self.inside = QWidget()
        self.inside.setObjectName("scrollContents")                     # 框架认这个名字，底色才跟着主题
        self.list = QVBoxLayout(self.inside)
        self.list.setContentsMargins(0, 0, 10, 8)
        self.list.setSpacing(2)
        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.setFrameShape(QFrame.Shape.NoFrame)
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.area.setWidget(self.inside)
        self.none = Text(t("edit_adv.add_none"), "small", "text2")
        self.later = Text(f"{t('edit_adv.add_later')}：{t('edit_adv.add_later_note', names='、'.join(map(t, registry.LATER)))}", "note", "text3")
        self.later.setContentsMargins(0, 12, 0, 0)
        self.list.addWidget(self.later)                                 # 最后两样一直是它和下面的空地，列出来的都插在它们前面
        self.list.addStretch(1)
        box = QVBoxLayout(self)
        box.setContentsMargins(16, 10, 6, 0)
        box.setSpacing(8)
        for one in (head, self.find, self.none, self.area):
            (box.addLayout if one is head else box.addWidget)(one)
        box.setStretch(3, 1)
        theme.changed.connect(self.paint_style)
        self.paint_style()
        self.hide()

    def paint_style(self) -> None:
        style(self, f"QFrame#drawer {{background:{theme.color('sidebar').name()}; border-left:1px solid {look.color('border')};}}")

    # ---- 有哪些 ----
    def _fill(self) -> None:
        """按页分组，组名就是页名，一块只列一次，归第一个写着它的页。自己建的页不算一组。每次打开都看一遍，后来才导入的接在最后。"""
        for key, page in self.bench.pages.items():
            fresh = [] if OWN.fullmatch(key) else [one for _w, keys in page.wide for one in keys if one not in self.rows and one in self.bench.panels]
            if fresh:
                self.heads[key] = Text(self.shell.page_name(key), "note", "text3")
                self.list.insertWidget(self.list.count() - 2, self.heads[key])
            for one in fresh:
                row = self.rows[one] = Row(self, self.bench.panels[one])
                row.home = key
                self.list.insertWidget(self.list.count() - 2, row)

    def _here(self):
        """眼前这一页真摆着哪几块。不能照登记表说：没动过的首页，窗口不够大时没有大地图。整页在外面的，照它存着的。"""
        return self.bench.shells if self.bench.note is None else self.bench.keys(self.bench.current)

    def sync(self) -> None:
        """哪些已经在眼前这一页，搜的是什么。翻页、挪过、打字都叫。"""
        if self.isHidden():
            return
        words, shown, here = self.find.text().strip(), set(), self._here()
        for key, row in self.rows.items():
            on = self.shell.allowed(key) and row.fits(words)
            row.setVisible(on)
            row.show_here(key in here)
            if on:
                shown.add(row.home)
        for key, head in self.heads.items():
            head.setVisible(key in shown)
            if key in shown:                                            # 没露出来的，那一页可能已经没有了（脚本删掉了）
                head.setText(self.shell.page_name(key))
        self.none.setVisible(not shown)
        self.later.setVisible(bool(registry.LATER) and not words)

    # ---- 开、收、加 ----
    def open(self) -> None:
        self._fill()
        self.bench.lent = WIDE                                          # 先说一声借了多宽，台面变窄时才知道原来是几栏
        self.show()
        self.sync()

    def shut(self) -> None:
        if self.isHidden():
            return
        now = self.shell.window.focusWidget()
        self.hide()
        self.bench.lent = 0
        self.find.clear()
        if now is not None and self.isAncestorOf(now):
            self.shell.host.strip.add_button.setFocus()

    def toggle(self) -> None:
        (self.open if self.isHidden() else self.shut)()

    def put(self, key: str, spot=None) -> None:
        """加到眼前这一页：拖过来的放在蓝线那里，点的放在最后一栏最下面。闪一下，看得见加在哪。"""
        if self.bench.note is not None:                                 # 这一整页在外面的小窗里，主窗口上没有地方加
            self.shell.edit.tell(t("edit_adv.page_out"))
            return
        if self.bench.add(key, spot) and key in self.bench.shells:
            self.shell.flash(self.bench.shells[key])
