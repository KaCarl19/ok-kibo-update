"""左栏有哪几页、叫什么、谁在前：改名、排先后、从左边藏起来、自己建一页、删掉。只在进阶。

记在进阶那份 layout_store.Board 里：order 先后、names 改过的名字和自己建的页、away 藏起来的、pages 每页怎么摆。
撤销、恢复默认都是整份换掉，换完叫一次 sync()，左栏和台面照着它来。自己建的页编号是 my-1、my-2，摆法永远算「用户动过」。
"""
from __future__ import annotations

from PySide6.QtCore import QObject, Qt
from PySide6.QtWidgets import QLineEdit
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.theme import theme

from src.ui.layout_store import OWN
from src.ui.panels import name_all, named, registry, style
from src.ui.texts import t

LONG, FIRST = 8, "today"                   # 名字最多几个字；新的一页先放哪一块，不能是空白的


class Pages(QObject):
    def __init__(self, shell):
        super().__init__(shell)
        self.shell, self.bench, self.nav, self.host = shell, shell.bench, shell.nav, shell.host
        self.asking = None

    @property
    def board(self):
        """永远是进阶那一份，简易的左栏固定。"""
        return self.host.store.boards["advanced"]

    # ---- 照记着的来 ----
    def own(self) -> list:
        """自己建的页，按编号。只剩名字、摆法读坏了的也算，它会从「今天的发现」重新摆起。"""
        board = self.board
        return sorted({key for part in (board.pages, board.names) for key in part if OWN.fullmatch(key)}, key=lambda key: int(key[3:]))

    def usual(self) -> list:
        """没排过时的先后，底下固定的几页不算：一组一组照登记表来，自己建的按编号，再下面是没登记的。左栏就照它摆。"""
        pages = {key: page for key, page in self.bench.pages.items() if page.group != "bottom"}
        return sorted(pages, key=lambda key: (registry.GROUPS.index(pages[key].group), int(key[3:]) if OWN.fullmatch(key) else 0))

    def order(self) -> list:
        """能排先后的那几页现在的先后。没记过的（新版本多出来的、刚导入的）照没排过时的先后补在后面。"""
        free = self.usual()
        kept = [key for key in dict.fromkeys(self.board.order) if key in free]
        return kept + [key for key in free if key not in kept]

    def sync(self) -> None:
        """记着的变了：没有的页补上，多出来的去掉，名字、先后、藏没藏都照着来。"""
        own = self.own()
        for key in [key for key in self.bench.pages if OWN.fullmatch(key) and key not in own]:
            if self.bench.current == key:
                self.shell.go("home")
            self.nav.remove_item(key)
            self.host.forget_page(key)
            self.bench.forget_page(key)
        for key in own:
            if key not in self.bench.pages:
                self.bench.pages[key] = registry.PageSpec(key, self.board.names.get(key) or t("edit_adv.page_new"), "layers", ((4, (FIRST,)),),
                                                          modes=registry.ADVANCED, group="mine")
                self.nav.add_page(self.bench.pages[key], self.shell.page_name(key))
                self.host.watch_item(key)
        advanced = self.shell.mode.advanced
        sorted_once = advanced and bool(self.board.order)
        self.nav.arrange(self.order() if sorted_once else self.usual(), sorted_once)
        outside = self.host.pages_out()
        for key in self.nav.keys():
            if key in self.bench.pages:
                self.nav.rename(key, self.shell.page_name(key), key in outside)
        self.host.rename()
        self.nav.new.setVisible(advanced)
        self.shell.show_nav(again=True)
        self.nav.in_order()

    # ---- 用户点的 ----
    def menu(self, key: str) -> list:
        """页名右键，除了「整页拿出去」还有哪几项：(字, 做什么, 按不按得动)。帮助、设置固定在底下，只能拿出去。"""
        if not self.shell.mode.advanced or self.bench.pages[key].group == "bottom":
            return []
        order = self.visible()
        at = order.index(key) if key in order else -1
        rows = [(t("nav_adv.rename"), lambda: self.rename(key), True), (t("nav_adv.up"), lambda: self.place(key, at - 1), at > 0),
                (t("nav_adv.down"), lambda: self.place(key, at + 1), 0 <= at < len(order) - 1)]
        if key != "home":
            rows.append((t("nav_adv.hide"), lambda: self.hide(key), True))
        if OWN.fullmatch(key):
            rows.append((t("nav_adv.delete"), lambda: self.delete(key), True))
        return rows

    def visible(self) -> list:
        """左栏上看得见、能排先后的那几页，从上到下。"""
        return [key for key in self.order() if not self.nav.item(key).isHidden()]

    def place(self, key: str, at: int) -> bool:
        """挪到看得见的第几个。藏着的留在它原来挨着的那一页后面，露出来时还在老地方附近。"""
        order, seen = self.order(), self.visible()
        if key not in seen:
            return False
        rest = [one for one in seen if one != key]
        at = min(max(0, at), len(rest))
        if rest[:at] + [key] + rest[at:] == seen:
            return False
        order.remove(key)
        order.insert(order.index(rest[at]) if at < len(rest) else order.index(rest[-1]) + 1, key)
        with self.host.history.step():
            self.board.order = order
        self._done()
        return True

    def hide(self, key: str) -> None:
        name = self.shell.page_name(key)
        if self.bench.current == key:
            self.shell.go("home")
        if key in self.board.away:                             # 本来就藏着，只是正看着它才露出来：人走开就又藏好了
            return
        with self.host.history.step():
            self.board.away = [*self.board.away, key]
        self._done()
        self.shell.edit.tell(t("edit_adv.page_hid", name=name), undo=True)

    def bring(self, key: str) -> None:
        """藏起来的放回左栏，翻过去。"""
        with self.host.history.step():
            self.board.away = [one for one in self.board.away if one != key]
        self._done()
        self.shell.go(key)

    def hidden(self) -> list:
        """从左边藏起来的。首页和底下固定的帮助、设置藏不掉，记录里写着也不算。"""
        return [key for key in dict.fromkeys(self.board.away) if key in self.bench.pages and key != "home" and self.bench.pages[key].group != "bottom"] \
            if self.shell.mode.advanced else []

    def rename(self, key: str) -> None:
        def done(name):
            usual = "" if OWN.fullmatch(key) else named(self.bench.pages[key].name)
            with self.host.history.step():
                self.board.names = {one: said for one, said in self.board.names.items() if one != key} | ({key: name} if name != usual else {})
            self._done()
        self._ask(t("edit_adv.page_rename"), self.shell.page_name(key), done)

    def make(self) -> None:
        """新建一页：先问名字，建好直接翻过去，解锁，右边拉出加面板那一列。"""
        def done(name):
            taken = {int(key[3:]) for key in self.own()}
            key = f"my-{next(n for n in range(1, len(taken) + 2) if n not in taken)}"
            with self.host.history.step():
                self.board.pages[key], self.board.names[key] = [[4, [FIRST]]], name
                if self.board.order:
                    self.board.order = [*self.board.order, key]
            self._done()
            self.shell.go(key)
            self.host.set_unlocked(True)
            self.shell.drawer.open()
            self.shell.edit.tell(t("edit_adv.page_made"))
        self._ask(t("edit_adv.page_name"), t("edit_adv.page_new"), done, fresh=True)

    def delete(self, key: str) -> None:
        """从它上面拿出去的小窗先放回来，再连摆法、名字一起去掉。里面有问题没回答的就先不删。撤销能整个找回来。"""
        with self.host.history.step():
            if not self.host.empty_page(key):
                return
            if self.bench.current == key:
                self.shell.go("home")
            board = self.board
            board.pages.pop(key, None)
            board.names.pop(key, None)
            board.hid.pop(key, None)
            board.order, board.away = [one for one in board.order if one != key], [one for one in board.away if one != key]
        self._done()
        self.shell.edit.tell(t("edit_adv.page_gone"), undo=True)

    def _done(self) -> None:
        self.sync()
        self.bench.changed.emit()                             # 存盘，调整条上的「撤销」亮起来

    def _ask(self, title: str, before: str, done, fresh: bool = False) -> None:
        """问一个名字。去掉两头的空格，空的不收；回车就是「就叫这个」。连着点两下只开一个。fresh：原样不改也算数。"""
        if self.asking is not None:
            return
        self.asking = dialog = Dialog(self.shell.window, title, ok_text=t("edit_adv.name_ok"), cancel_text=t("set.no"), width=360)
        edit = QLineEdit(before)
        edit.setMaxLength(LONG)
        edit.setAccessibleName(title)
        edit.selectAll()
        dialog.body.addWidget(edit)
        dialog.edit, dialog.validate = edit, lambda: bool(edit.text().strip())
        edit.textChanged.connect(lambda text: dialog.ok_button.setEnabled(bool(text.strip())))
        for button in (dialog.ok_button, dialog.cancel_button):
            button.setAutoDefault(True)
        theme.uninstall(dialog)
        style(dialog)
        name_all(dialog)

        def close(ok):
            self.asking = None
            dialog.deleteLater()
            self.shell.on_top(False)
            name = edit.text().strip()
            if ok and (fresh or name != before):
                done(name)
        dialog.accepted.connect(lambda: close(True))
        dialog.rejected.connect(lambda: close(False))
        self.shell.on_top(True)
        dialog.open()
        edit.setFocus(Qt.FocusReason.OtherFocusReason)        # open() 会把焦点放到按钮上，所以在它后面
