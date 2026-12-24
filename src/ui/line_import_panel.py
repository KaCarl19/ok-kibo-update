"""「从更好的地图导入」那个框：先问从哪来，再列清单，勾哪条导哪条。

读文件、一条条算能不能飞都在后台，和画线排同一个队。认文件交给 line_import，存交给 line_store。约定见 docs/spec/line-route.md。
"""
from __future__ import annotations

import errno
import logging
from dataclasses import dataclass
from threading import Event, Thread
from time import sleep

from ok.ui.qt.kit import Button, Dialog, Label
from ok.ui.qt.kit.icons import icon_file
from ok.ui.qt.kit.theme import theme
from PySide6.QtCore import QRect, QSize, Qt, Signal
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QLineEdit, QListWidgetItem, QSizePolicy, QVBoxLayout, QWidget

from apmap.bsm.mapdata import REGIONS
from src.kibo import line_import, line_route, line_store, place_text
from src.kibo.line_store import ROUTED, Line
from src.ui import look
from src.ui.line_layer import NAP_RUN_S, NAP_S, _cause, _in_turn, _list, _ours, _plain, _soft
from src.ui.texts import t

logger = logging.getLogger(__name__)
SHOWN = 2                                       # 一条里最多写几处为什么，再多的导进来以后点开看
MOSTLY = .5                                     # 画的线有这么多不能照着飞，先不勾


@dataclass(frozen=True)
class Row:
    """清单里的一条。line 是算好、能存的；没有就是用不了，why 写着为什么。was：以前导过，现在叫什么。share：画的有几成能照着飞。"""
    found: line_import.Found
    line: Line | None
    why: str = ""
    was: str = ""
    share: float = 0.

    @property
    def lost(self):
        """能飞，可是大半不是照着画的飞。"""
        return self.line is not None and self.share < MOSTLY


def judge(found, was, high, stopped):
    """照现在的规矩算一遍：能不能飞，哪里要绕开。"""
    if found.why:
        return Row(found, None, found.why)
    try:
        with _in_turn():
            route = line_route.from_line(line_route.open_map(found.region, high), found.points, stopped=stopped)
            share = line_route.followed(route, found.points) if route.flyable else 0.
    except line_route.Cancelled:
        raise
    except Exception:                           # 一条没算出来，不能连累别的
        logger.exception("导入的线没算出来")
        return Row(found, None, t("line_in.not_made"))
    if not route.flyable:
        return Row(found, None, t("line_in.never", why=_cause(route, route.troubles[0])))
    return Row(found, Line(route, found.points, name=found.name), was=was, share=share)


def tell(row):
    """一条在清单里怎么写。"""
    one = row.found
    lines = [_soft(one.name), REGIONS.get(one.region, "")]
    if one.points and one.region in REGIONS:
        place = place_text.near(one.region, *one.points[0])
        start = "" if place == place_text.UNKNOWN else t("line_in.start", place=place if place.startswith("就在") else "在" + place)
        lines[1] = t("line_in.size", map=REGIONS[one.region], length=place_text.length(one.metres), n=len(one.points), start=start)
    if row.why:
        lines.append(t("line_in.useless", why=row.why))
    if row.was:
        lines.append(t("line_in.known", name=_soft(row.was)))
    if row.line is not None:
        route = row.line.route
        lines.append(t("line_in.lost" if row.lost else "line_in.flies", kept=place_text.length(row.share * one.metres), whole=place_text.length(route.metres)))
        # 和右边那页数的是同一批，绕开的先写，从传送点飞过来的那一处最后写
        # 「最远偏几米」不写：量的是绕的路离画的线多远，线被截掉一大半时也只有几十米，会让人看轻
        spots = [_cause(route, each) for each in route.troubles] + [_ours(each.why.partition("，最远偏")[0]) for last in (False, True) for each in route.changes if each.kind != "smooth" and (each.kind == "approach") is last]
        if spots:
            lines.append(t("line_in.differs", n=len(spots), why="；".join(spots[:SHOWN])) + (t("line_in.more", n=len(spots) - SHOWN) if len(spots) > SHOWN else ""))
    return "\n".join(filter(None, lines))


class ImportDialog(Dialog):
    brought = Signal(object)                    # 存好的几条
    _made = Signal(object, object, object)
    _step = Signal(object, int, int)

    def __init__(self, layer, parent):
        super().__init__(parent, t("line_in.title"), t("line_in.lead"), ok_text=t("line_in.none"), cancel_text=t("line_in.cancel"), width=620)
        self.layer, self._stop, self._saving, self._flipped = layer, Event(), False, False
        self.ask, self.sheet = QWidget(), QWidget()
        for page in (self.ask, self.sheet):
            column = QVBoxLayout(page)
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(10)
            self.body.addWidget(page)
        self.olds = QVBoxLayout()
        self.olds.setSpacing(8)
        self.folder, self.file = Button(t("line_in.folder"), icon="folder"), Button(t("line_in.file"), icon="file")
        self.code, self.look = QLineEdit(), Button(t("line_in.look"))
        self.code.setPlaceholderText(t("line_in.code"))
        self.code.setAccessibleName(t("line_in.code"))
        self.code.setMinimumHeight(self.look.height())
        self.said = Label("", "secondary", word_wrap=True)
        self.said.setTextFormat(Qt.PlainText)   # 里面有文件夹名，不能当成网页去认
        self.ask.layout().addLayout(self.olds)
        for widgets in ((self.folder, self.file), (self.code, self.look)):
            row = QHBoxLayout()
            row.setSpacing(8)
            for widget in widgets:
                row.addWidget(widget, 1 if widget is self.code else 0)
            if self.code not in widgets:
                row.addStretch()
            self.ask.layout().addLayout(row)
        self.sum, self.rows = Label("", "strong", word_wrap=True), _list(t("line_in.list"))
        self.rows.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)      # 高度自己定，见 _fit_rows
        self.all, self.none, self.back = (Button(t(f"line_in.{key}"), size="small") for key in ("all", "clear", "back"))
        self.sheet.layout().addWidget(self.sum)
        self.sheet.layout().addWidget(self.rows)
        row = QHBoxLayout()
        row.setSpacing(8)
        for widget in (self.all, self.none, self.back):
            row.addWidget(widget)
        row.addStretch()
        self.sheet.layout().addLayout(row)
        self.body.addWidget(self.said)
        self.folder.clicked.connect(lambda: self._pick(line_import.from_folder, QFileDialog.getExistingDirectory(self, t("line_in.folder"))))
        self.file.clicked.connect(lambda: self._pick(line_import.from_file, QFileDialog.getOpenFileName(self, t("line_in.file"), "", t("line_in.kinds"))[0]))
        self.look.clicked.connect(self._paste)
        self.code.returnPressed.connect(self._paste)
        self.all.clicked.connect(lambda: self._tick(True))
        self.none.clicked.connect(lambda: self._tick(False))
        self.back.clicked.connect(lambda: self._page(self.ask))
        self.rows.itemChanged.connect(self._changed)
        self.rows.itemPressed.connect(self._press)
        self.rows.itemClicked.connect(self._click)
        self._made.connect(self._take)
        self._step.connect(self._tell_step)
        for ended in (self.accepted, self.rejected):
            ended.connect(lambda: self._stop.set())
        theme.changed.connect(self._tint)
        self._tint()
        self._page(self.ask)

    def _tint(self):
        """框架没管清单里的勾，系统自己画的那种在深色底上，没勾的看不见。"""
        accent = theme.color("accent").name()
        self.rows.setStyleSheet(f"""QListWidget::indicator {{width:16px; height:16px; border:1px solid {look.color('text3')}; border-radius:4px;}}
            QListWidget::indicator:checked {{background:{accent}; border-color:{accent}; image:url("{icon_file('check', '#FFFFFF', 2.6)}");}}""")

    def open(self):
        super().open()
        self._run(self._search, self._offer, t("line_in.searching"))

    # ---- 后台 ----
    def _run(self, work, then, said):
        """在后台做一件事，做好了在界面线程里交给 then。又点了别的、关了框，前一件就作废。"""
        self._stop.set()
        self._stop = stop = Event()
        self._say(said)

        def go():
            try:
                done = work(stop)
            except line_route.Cancelled:
                return
            except line_import.Bad as error:
                done = error
            except Exception as error:
                logger.exception("导入旧地图的线出错了")
                done = error
            try:
                self._made.emit(stop, then, done)
            except RuntimeError:
                pass                            # 框已经没了
        Thread(target=go, name="draw-line-import", daemon=True).start()

    def _take(self, stop, then, done):
        if stop is self._stop and not stop.is_set():
            self._say("")
            then(done)
            self._fit()

    def _say(self, text):
        self.said.setText(text)
        self.said.setVisible(bool(text))
        self._fit()

    def _page(self, page):
        self.ask.setVisible(page is self.ask)
        self.sheet.setVisible(page is self.sheet)
        self.message_label.setVisible(page is self.ask)
        self.ok_button.setVisible(page is self.sheet)
        self.ok_button.setEnabled(False)
        if page is self.sheet:
            self._count()
        self._say("")

    # ---- 从哪来 ----
    @staticmethod
    def _search(stop):
        """旧软件装在哪、里面有几条；用不了的是 0 条，和为什么。"""
        out = []
        for folder in line_import.find():
            if stop.is_set():
                raise line_route.Cancelled
            try:
                with _in_turn():
                    out.append((folder, len(line_import.from_folder(folder).lines), ""))
            except line_import.Bad as error:
                out.append((folder, 0, str(error)))
        return out

    def _offer(self, olds):
        olds = olds if isinstance(olds, list) else []
        self._say("\n".join(t("line_in.found_bad", folder=folder, why=why) for folder, _, why in olds if why) if olds else t("line_in.not_found"))
        for folder, n, why in olds:
            if why:
                continue
            row, words, go = QHBoxLayout(), Label(t("line_in.found", folder=folder, n=n), "body", word_wrap=True), Button(t("line_in.see"), variant="tonal")
            words.setTextFormat(Qt.PlainText)
            go.clicked.connect(lambda _=False, folder=folder: self._pick(line_import.from_folder, folder))
            row.setSpacing(12)
            row.addWidget(words, 1)
            row.addWidget(go)
            self.olds.addLayout(row)
            words.show()                        # 等它自己露出来要下一拍，框就量矮了
            go.show()

    def _paste(self):
        self._pick(line_import.from_code, self.code.text().strip() or " ")

    def _pick(self, read, where):
        """where 是空的：选文件的框里点了取消。"""
        if not where:
            return
        high, nap, folder = self.layer._height(), NAP_RUN_S if self.layer._busy() else NAP_S, self.layer.folder

        def work(stop):
            with _in_turn():
                took = read(where)
                found = took.lines
                pairs = sorted(zip(found, line_import.known(folder, found)), key=lambda pair: (ROUTED.index(pair[0].region) if pair[0].region in ROUTED else len(ROUTED)))
            rows = []
            for k, (one, was) in enumerate(pairs, 1):
                if stop.is_set():
                    raise line_route.Cancelled
                self._step.emit(stop, k, len(pairs))
                rows.append(judge(one, was, high, stop.is_set))
                sleep(nap)                      # 一直占着解释器，拖地图、正在跑的图都会被拖慢
            return rows, took
        self._run(work, self._sheet, t("line_in.reading"))

    def _tell_step(self, stop, k, n):
        if stop is self._stop and not stop.is_set():
            self.said.setText(t("line_in.judging", k=k, n=n))

    # ---- 清单 ----
    def _sheet(self, done):
        if isinstance(done, Exception):
            self._say(str(done) if isinstance(done, line_import.Bad) else t("line_in.failed"))
            return
        rows, took = done
        self.rows.blockSignals(True)
        self.rows.clear()
        for row in rows:
            item = QListWidgetItem(tell(row), self.rows)
            item.setData(Qt.UserRole, row)
            if row.line is None:
                item.setFlags(Qt.ItemIsEnabled)                     # 不给勾，字还是看得清
            else:
                item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Unchecked if row.was or row.lost else Qt.Checked)
        self.rows.blockSignals(False)
        said = [t("line_in.sum", n=len(rows), good=sum(row.line is not None for row in rows))]
        for key, n in (("known", sum(bool(row.was) for row in rows)), ("lost", sum(row.lost and not row.was for row in rows)), ("same", took.same),
                       ("part", any(row.found.part for row in rows)), ("spare", took.spare)):
            if n:
                said.append(t(f"line_in.sum_{key}", n=n))
        self.sum.setText("".join(said))
        self._page(self.sheet)

    def _fit_rows(self):
        """照现在的宽度折行，每一条给够高。清单本身有几条就多高，窗口矮就自己滚。"""
        width = max(60, self.rows.viewport().width() - 44)          # 左边的勾和两头的边
        for item in map(self.rows.item, range(self.rows.count())):
            text = self.rows.fontMetrics().boundingRect(QRect(0, 0, width, 9999), Qt.TextWordWrap, item.text())
            item.setSizeHint(QSize(0, text.height() + 16))
        tall = sum(self.rows.sizeHintForRow(k) for k in range(self.rows.count())) + 8
        self.rows.setFixedHeight(max(120, min(tall, 420, self.height() - 330)))

    def _fit(self):
        """里面的一层变高了，不催一下外面不知道，框就量矮了。先有宽度才知道一条折几行，所以量两遍。"""
        for _ in range(2):
            for inside in (self.ask, self.sheet, self.panel):
                inside.layout().activate()
            super()._fit()
            if self.sheet.isHidden():
                break
            self._fit_rows()

    def picked(self):
        items = map(self.rows.item, range(self.rows.count()))
        return [item.data(Qt.UserRole).line for item in items if item.flags() & Qt.ItemIsUserCheckable and item.checkState() == Qt.Checked]

    def _press(self, _):
        self._flipped = False                       # 按在小框上不会来说一声，按在字上才会

    def _changed(self, _):
        self._flipped = True
        self._count()

    def _click(self, item):
        """点在字上也算勾。点在小框上的，清单自己刚切过，不再切一次。"""
        if item.flags() & Qt.ItemIsUserCheckable and not self._flipped:
            item.setCheckState(Qt.Unchecked if item.checkState() == Qt.Checked else Qt.Checked)

    def _tick(self, on):
        for item in map(self.rows.item, range(self.rows.count())):
            if item.flags() & Qt.ItemIsUserCheckable:
                item.setCheckState(Qt.Checked if on else Qt.Unchecked)

    def _count(self, *_):
        n = len(self.picked())
        self.ok_button.setText(t("line_in.bring", n=n) if n else t("line_in.none"))
        self.ok_button.setEnabled(bool(n) and not self._saving)

    # ---- 存 ----
    def validate(self):
        """点了「导进来」：在后台存，存好了自己关。"""
        lines, folder = self.picked(), self.layer.folder
        if not lines or self._saving:
            return False

        def work(_stop):
            with _in_turn():
                kept = line_store.save_all(folder, lines)
                for region in ROUTED:
                    line_store.lines(folder, region)                # 先读好，关了框界面不用等
            return kept
        self._freeze(True)
        self._run(work, self._saved, t("line_in.saving", n=len(lines)))
        return False

    def _freeze(self, on):
        self._saving = on
        for widget in (self.rows, self.all, self.none, self.back, self.cancel_button):
            widget.setEnabled(not on)
        self._count()

    def _saved(self, done):
        self._freeze(False)
        if isinstance(done, Exception):
            stuck, done = (done, done.__cause__) if isinstance(done, line_store.Stuck) else (None, done)
            why = t("line_in.full") if getattr(done, "errno", None) == errno.ENOSPC or getattr(done, "winerror", None) == 112 else _plain(done)
            if stuck is not None:
                self.layer.reload()
                self.layer.changed.emit()
            self._say(t("line_in.half_saved", why=why, n=len(stuck.names)) if stuck is not None else t("line_in.not_saved", why=why))
            return
        self._finish(True, "ok")
        self.brought.emit(done)

    def reject(self):
        if not self._saving:                    # 正在存，马上就好，等它存完
            super().reject()
