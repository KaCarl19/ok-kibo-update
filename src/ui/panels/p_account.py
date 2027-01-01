"""换游戏号在界面上的两处：设置里「用过的游戏号」，能起名、能把以前收起来的那份接回来；发现页「别的号今天找到的」，只给看，能存成清单和图。

怎么认、怎么分开存在 src/kibo/account.py，约定见 docs/spec/accounts.md。两处都嵌在别人那一块里，没有要说的就整个不出现。
"""
from __future__ import annotations

from datetime import datetime
from functools import partial
from pathlib import Path

from ok.util.explorer import open_explorer_folder as open_folder
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QListView, QVBoxLayout, QWidget

from src.kibo import account
from src.kibo.records import BEIJING, RecordBook
from src.kibo.run_index import TIME, day_of
from src.ui import look
from src.ui.floating import main_window
from src.ui.panels import Text
from src.ui.panels.p_box import Behind
from src.ui.panels.p_found import FindPaint, _from_mark, day_words, find_list
from src.ui.panels.p_set import Ask, small, tell
from src.ui.texts import t


class Who(QWidget):
    """一个号：名字点一下就能改，下面一行小字，手动收起来的后面有个按钮。"""

    def __init__(self, one: str, claim):
        super().__init__()
        self.one, self.name, self.note = one, QLineEdit(), Text(face="note", ink="text3")
        self.name.setMaxLength(12)
        self.name.editingFinished.connect(self._rename)
        self.claim = small(t("account.claim"), lambda: claim(self))
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.name, 1)
        row.addWidget(self.claim)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(2)
        column.addLayout(row)
        column.addWidget(self.note)

    def _rename(self) -> None:
        if self.name.text().strip() != self._given():
            account.at().rename(self.one, self.name.text())

    def _given(self) -> str:
        return next((one.get("name", "") for one in account.at().known if one["id"] == self.one), "")

    def show_it(self, nth: str, claimable: bool, note: str) -> None:
        """正在打字的那一格不动。"""
        self.name.setPlaceholderText(nth)
        self.name.setAccessibleName(t("account.name", who=nth))
        if not self.name.hasFocus() and self.name.text() != self._given():
            self.name.setText(self._given())
        self.claim.setVisible(claimable)
        self.note.say(note)


class AccountsBlock(QWidget):
    """用过的游戏号，按先后排。只用过一个的看不到这一处。"""

    def __init__(self):
        super().__init__()
        self.rows, self.question, self._asked = [], Ask(), ""             # _asked：那一问是问哪个号的
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(look.ROW_GAP)
        for widget in (Text(t("account.title"), "panel"), Text(t("account.about"), "small", "text2"), self.question):
            self.box.addWidget(widget)
        self.hide()

    def sync(self) -> None:
        book = account.at()
        known = book.known
        if not self.question.isHidden() and account.proven() != self._asked:             # 换了号、说不准了：问的是刚才那个号，答了也不能算
            self.question.drop()
            tell(self, t("account.claim_gone"))
        self.setVisible(len(known) > 1)
        if self.isHidden():
            return
        if [row.one for row in self.rows] != [one["id"] for one in known]:
            self.question.drop()
            for row in self.rows:
                row.hide()
                row.deleteLater()
            self.rows = [Who(one["id"], self._ask) for one in known]
            for i, row in enumerate(self.rows):
                self.box.insertWidget(2 + i, row)
        found = {who: len(marks) for who, marks in book.others_today()}
        for row, one in zip(self.rows, known):
            row.show_it(book.nth(one["id"]), book.claimable(one), "　".join(filter(None, (
                t("account.now") if one["id"] == book.now else t("account.put_away") if book.claimable(one) else self._since(one),
                t("account.today", n=found[one["id"]]) if one["id"] in found else ""))))

    @staticmethod
    def _since(one) -> str:
        if not one.get("first"):
            return ""
        now, first = datetime.now(BEIJING), datetime.strptime(one["first"], TIME).replace(tzinfo=BEIJING)
        return t("account.since", day=day_words(day_of(first), day_of(now)))

    def _ask(self, row) -> None:
        book, self._asked = account.at(), account.proven()
        if not self._asked:
            self.question.drop()
            tell(self, t("account.claim_failed", why="还没认准现在开着的是哪个号，进到游戏里等几秒再点"))
            return
        self.question.ask(t("account.claim_ask", now=book.title(book.now), old=book.title(row.one)), t("account.claim_yes"), t("account.claim_no"),
                          partial(self._claim, row.one, self._asked), back=row.claim)

    def _claim(self, one, asked) -> None:
        watch = getattr(main_window(self), "_kibo_account", None)
        if watch is None or watch.working():
            tell(self, t("account.claim_working"))
            return
        try:
            watch.keeper.claim(one, asked)
        except account.Stuck as error:
            tell(self, t("account.claim_failed", why=error))
        else:
            tell(self, t("account.claim_done"))
        self.sync()


class OthersBlock(QWidget):
    """别的号今天找到的：只给看，不画在地图上。没有就整个不出现。"""

    def __init__(self):
        super().__init__()
        self._was, self._day, self._behind = None, "", Behind()
        self.save = small(t("account.sheet"), self._save)
        self.list = find_list(t("account.others"))
        self.list.setSelectionMode(QListView.SelectionMode.NoSelection)        # 点了没有下一步，就别做成能点的样子
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        head = QHBoxLayout()
        head.addWidget(Text(t("account.others"), "panel"), 1)
        head.addWidget(self.save)
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(look.ROW_GAP)
        box.addLayout(head)
        box.addWidget(self.list)
        box.addWidget(Text(t("account.others_line"), "note", "text3"))
        self.hide()
        account.at().join(self.turned)

    def hasHeightForWidth(self) -> bool:
        """里面那句话会换行，照默认的算法整块就缩不下来，把上面那份列表挤没了。"""
        return False

    def turned(self) -> None:
        """换了号：「别的号」变了。"""
        if self._day:
            self.sync(self._day)

    def sync(self, today: str) -> None:
        """today 是现在的游戏日。别的号的东西只有换号、换日才会变，别的时候不重读。"""
        book = account.at()
        if (book.version, today) == self._was:
            return
        self._was, self._day, rows = (book.version, today), today, []
        self.found = book.others_today()
        for who, marks in self.found:
            rows += [(book.title(who), t("today.count", n=len(marks))), *sorted(map(_from_mark, marks), key=lambda one: one.at, reverse=True)]
        self.list.show_rows(rows)
        tall = sum(FindPaint.HEAD if isinstance(one, tuple) else FindPaint.TALL for one in rows) + 2
        self.list.setMinimumHeight(min(tall, FindPaint.HEAD + FindPaint.TALL + 2))        # 地方不够就自己滚
        self.list.setMaximumHeight(tall)
        self.setMaximumHeight(self.sizeHint().height() - self.list.sizeHint().height() + tall + 20)       # 和上面那份平分高度，但最多占这么多。20 给下面那句话换行
        self.setVisible(bool(rows))

    def _save(self) -> None:
        self.save.setEnabled(False)
        self.save.setText(t("account.sheet_working"))
        self._behind.run(self._job, self._saved)

    def _job(self):
        """放到后台做的那件事，里面只带数据。"""
        from src.kibo.map_service import MapService
        book = account.at()
        return partial(save_sheets, book.root, self._day, [(book.title(who), who, marks) for who, marks in self.found], dict(getattr(MapService.instance(), "maps", None) or {}))

    def _saved(self, folder) -> None:
        self.save.setEnabled(True)
        self.save.setText(t("account.sheet"))
        if folder is None:
            tell(self, t("account.sheet_failed"))
        else:
            open_folder(folder)


def save_sheets(root, day, found, maps) -> Path:
    """每个号一个文件夹。返回打开给用户看的那个：只有一个号就是它自己那个。"""
    from src.kibo import mark_sheet
    made = []
    for title, who, marks in found:
        kinds = {one.mark_id: one.kind for one in RecordBook(root / "accounts" / who / "kibo_records.jsonl").all() if one.mark_id and one.kind}
        made.append(mark_sheet.save(title, day, marks, root / "found_sheets", kinds=kinds, maps=maps))
    return made[0] if len(made) == 1 else root / "found_sheets"
