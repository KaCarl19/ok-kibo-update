"""大地图上「看过的地方」：图层、图例、几个数和还没看的清单。另外管特殊奇波标在哪、点开写什么、看错了收起来的怎么找回来。

只读跑图记录和认出来的标记，不读画面，不产生键鼠输入。怎么算扫到见 docs/spec/swept.md，标记见 docs/spec/special-kibo.md。
"""
from __future__ import annotations

import logging
import math
from datetime import datetime
from html import escape
from pathlib import Path
from threading import Thread

import numpy as np
from ok.ui.qt.kit import Button, Dialog, FlowLayout, Label
from PySide6.QtCore import QObject, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap, QRegion
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from src.kibo import account, place_text, snap, swept
from src.kibo.kibo_marks import is_confirmed, is_over, outcome
from src.kibo.records import BEIJING
from src.kibo.swept import MAYBE, MISSED, SURE

logger = logging.getLogger(__name__)
ROUTED = ("xysg", "fls")            # 能自动跑的两张图，别的图没有扫过的记录
LOOK_MS, SETTLE_MS = 1000, 150      # 多久看一次账本；滚轮停了这么久才把图层重画清楚
FADED = .35                         # 不在了的特殊奇波（抓到了、去了没有、跑了的）在图上画多淡
RING = 5                            # 还没看的刷新点，圈的半径（屏幕像素）
KEYS = {SURE: "看过的范围", MAYBE: "可能看到的范围", MISSED: "还没看的刷新点"}
MEANS = {                           # 鼠标停在图例上看到的
    SURE: "离得够近，飞多高也知道，肯定看到了",
    MAYBE: "够近，但飞多高说不准、在范围边上，或者中间有几秒没认出位置",
    MISSED: "这里会刷新奇波，今天还没飞到旁边看过。没圈的空地不刷奇波，不用去"}


def today():
    return swept.game_day(datetime.now(BEIJING))


def tally(points):
    """各状态的刷新点数 → (一共几个，看过几个，还差几个)。估计看到的也算看过。"""
    total, seen = sum(points.values()), points[SURE] + points[MAYBE]
    return total, seen, total - seen


def rule_words():
    return f"按离角色 {swept.rule_now().reach:.0f} 米以内算"


def _image(pixels):
    """RGBA 数组 → QImage，不复制，画完之前数组要留着。"""
    height, width = pixels.shape[:2]
    return QImage(pixels.data, width, height, 4 * width, QImage.Format_RGBA8888)


class SweptLayer(QObject):
    """今天扫过的地方。book 是界面自己的一份：后台读好当天的存档，再把正在跑的那趟并进来，只会变好不会变差。
    涂色、图例、清单都看它。变了发 changed，跑图时每秒最多一次。"""
    changed = Signal()
    wiped = Signal(bool)                # 清空做完了，成了没有
    _read = Signal(object, object)
    _emptied = Signal(object)

    def __init__(self, canvas, page):
        super().__init__(page)
        self.canvas, self.page, self.on = canvas, page, True
        self.book, self.points, self.patches, self.picked = None, {}, [], None
        self._folder = Path("user_data").resolve()          # 给后台线程用，先定成完整路径
        self._key = self._region = self._busy = self._tracker = None
        self._books, self._stamps = {}, {}                  # 都按 (游戏日, 图) 分开
        self._fresh, self._failed = set(), set()            # 翻开这一页以后读过的；没读成的
        self._turn = 0                                      # 清空过几回：清空之前就开始读的存档，读完了也不要
        self._wiping = False
        self._grew, self._stale = False, None               # 账变了还没说；变了还没重画的那片格子（左、上、右、下）
        self._pix = self._spare = self._drawn = self._aim = None     # 画好的一张、备用的一张、画的是什么、滚轮正转向多大
        self._at = 0, 0                                     # 底图左上角在画好的那张里的位置
        self.timer, self._settle = QTimer(self), QTimer(self)
        self.timer.setInterval(LOOK_MS)
        self.timer.timeout.connect(self.refresh)
        self._settle.setInterval(SETTLE_MS)
        self._settle.setSingleShot(True)
        self._settle.timeout.connect(canvas.update)
        self._read.connect(self._take)
        self._emptied.connect(self._blank)
        account.at().join(self.forget, busy=self.writing)

    # ---- 换游戏号，见 account.py ----
    def writing(self) -> bool:
        """后台正在补算或者清空，做完会存盘。"""
        return self._busy is not None or self._wiping

    def forget(self) -> None:
        """换了号：手上的是上一个号看过的地方，全丢掉重读。"""
        self._books, self._stamps, self._fresh, self._failed = {}, {}, set(), set()
        self._key = self._tracker = self.book = None
        self.refresh()

    # ---- 数 ----
    def wake(self):
        """翻到大地图时叫一次，要在定位开起来以后，之前没有底图。没在跑图就重读一遍存档；之后每秒看一眼，没人看自己停。"""
        live = swept.live()
        if live is None:
            self._fresh.clear()
        elif live is not self._tracker:                     # 头一次看到这趟：它没在跑的那张图，前面几趟的结果可能还没读过
            self._fresh = {key for key in self._fresh if key in live.books}
        self._fresh -= self._failed
        self.timer.start()
        self.refresh()

    def refresh(self):
        """每秒一次，换了图也叫一次。没有变化就什么都不做。"""
        if not self.page.isVisible():
            self.timer.stop()
            return
        if self.canvas._drag is not None or self.canvas._stroke:
            return                                          # 正拖着图、画着线：下面那条字一变可能换行，画布会跟着变大小。松手再说
        day, region = today(), self.canvas.region
        key = None if self.canvas.public or region not in ROUTED else (day, region)
        if (key, region) != (self._key, self._region):
            self._key, self._region, self.picked, self._grew = key, region, None, True
            self._drawn = None                              # 看着别的图时扫到的地方没有记着要补，换回来整屏重画
            self._books = {k: book for k, book in self._books.items() if k[0] == day}
        last, self._tracker = self._tracker, swept.live()
        for tracker in {last, self._tracker} - {None}:      # 刚跑完的那趟，最后不到一秒记下的也要并进来
            self._join(tracker)
        if self._tracker is None and key in self._books and key not in self._failed and self._books[key].rule != swept.rule_now():
            self._fresh.discard(key)                        # 开着地图的时候改了扫描范围，照新的重读
        if key is not None and key not in self._fresh and self._busy is None:
            self._load(key)
        if self._grew:
            self._tell()

    def _join(self, tracker):
        for key in list(self._books):
            live = tracker.books.get(key)
            if live is None:
                continue
            if not swept.alike(self._books[key], live):     # 地形、登记点中途换过，合不起来：丢掉旧的，照新的重读
                del self._books[key]
                self._stamps.pop(key, None)
                self._fresh.discard(key)
                continue
            stamp = live, live.changes                      # 先记编号再抄：抄的时候又变了，下一秒还看得出来
            if self._stamps.get(key) != stamp:
                self._stamps[key] = stamp
                self._add(key, live)

    def _add(self, key, other):
        """并进 key 那一份，记下哪一片格子变了，画的时候只补那一片。"""
        book = self._books[key]
        before = book.state.copy()
        book.merge(other)
        if key != self._key:
            return
        self._grew = True
        rows, cols = np.nonzero(book.state != before)
        if len(rows):
            box = int(cols.min()), int(rows.min()), int(cols.max()) + 1, int(rows.max()) + 1
            old = self._stale or box
            self._stale = min(box[0], old[0]), min(box[1], old[1]), max(box[2], old[2]), max(box[3], old[3])

    def _load(self, key):
        """后台读这一天这张图。没有存档或者坏了，要从跑图记录补算一两秒，不能让界面等。"""
        self._busy, folder, turn = key, self._folder, self._turn

        def work():
            book = None
            try:
                got = swept.open_day(*key, folder / "swept", folder / "runs")
                swept.missing(got), swept.by_area(got)      # 第一次要读点位表，几十毫秒，也在这里做掉
                book = got
            except Exception:
                logger.exception("扫过的地方没算出来")
            try:
                self._read.emit((key, turn), book)
            except RuntimeError:
                pass                                        # 软件正在关，界面已经没了
        Thread(target=work, name="swept", daemon=True).start()

    def _take(self, asked, book):
        (key, turn), self._busy = asked, None
        if turn != self._turn:
            return self.refresh()
        self._fresh.add(key)
        self._failed.discard(key)
        if book is None:
            self._failed.add(key)
        elif key in self._books and swept.alike(self._books[key], book):
            self._add(key, book)
        else:
            if key in self._books:                          # 地形、登记点换过，整屏重画
                self._stamps.pop(key, None)
                self._drawn = self._stale = self.picked = None
            self._books[key] = book
        self._grew = self._grew or key == self._key
        self.refresh()

    def wipe(self):
        """今天两张图看过的都清掉，从现在起重新算；正在跑的那趟也一样。在后台做，做完发 wiped。"""
        day, folder, self._wiping = today(), self._folder, True

        def work():
            books = {}
            for region in ROUTED:
                try:
                    books[day, region] = swept.wipe(day, region, folder / "swept", folder / "runs")
                except Exception:
                    logger.exception("没清空：%s", region)
            try:
                self._emptied.emit(books)
            except RuntimeError:
                pass                                        # 软件正在关，界面已经没了
        Thread(target=work, name="swept-wipe", daemon=True).start()

    def _blank(self, books):
        """清空做完了：眼前这份换成空的，整屏重画。只清成一张图的，另一张照旧。"""
        self._turn += 1
        self._wiping = False
        for key, book in books.items():
            self._books[key] = book
            self._stamps.pop(key, None)
            self._fresh.add(key)
            self._failed.discard(key)
        if self._key in books:
            self._drawn = self._stale = self.picked = None
            self._tell()
        self.refresh()
        self.wiped.emit(len(books) == len(ROUTED))

    def _tell(self):
        self._grew, self.book = False, self._books.get(self._key)
        self.points = swept.count(self.book).points if self.book else {}
        self.patches = swept.missing(self.book) if self.book else []
        self.changed.emit()
        self.canvas.update()

    @property
    def scanned(self):
        """今天这张图扫到过没有。一格都没有就什么都不画，不然满屏都是红圈。"""
        return self.book is not None and bool((self.book.state >= MAYBE).any())

    def words(self):
        """一句话说今天看过多少。只数会刷新奇波的地方，不写百分比：地面涂了多少和它不是一回事，写成百分之几会误导。"""
        if self._key is None:
            return "这张图不能自动跑，没有看过的记录" if self.canvas.region else "等地图出来…"
        if self.book is None:
            return "今天看过哪里没算出来，翻到别的页再回来会重算" if self._key in self._failed else "正在算今天看过哪里…"
        total, seen, left = tally(self.points)
        if not self.scanned:
            return f"会刷新奇波的地方有 {total} 个，今天还没跑过" if total else "今天还没跑过，跑一趟就有了"
        return f"会刷新奇波的 {total} 个地方，" + (f"看过 {seen} 个，还差 {left} 个" if left else "都看过了")

    def here(self):
        """角色在这张图的哪里；没认出来、人在别的图是 None。"""
        state = self.canvas.service.state()
        return (state.x, state.y) if state.fix is True and state.region == self.canvas.region else None

    # ---- 画 ----
    def pick(self, patch):
        """清单里点中了一处：在图上圈出来，扫到了自己收掉。"""
        self.picked = patch
        self.canvas.update()

    def paint(self, painter):
        """画在底图上面、点位和路线下面。"""
        if self.canvas.public or not self.scanned or self.book.region != self.canvas.region:
            return
        if self.on:
            self._colour(painter)
            self._rings(painter)
        if self.picked is not None:
            self._ring(painter)

    def _colour(self, painter):
        """画好一屏就留着。拖动时把旧的挪过去，只补露出来的边；扫到新地方只补那一片；滚轮转着时先把旧的拉大缩小顶上，停了再画清楚。"""
        canvas, zoom = self.canvas, self.canvas.zoom
        width, height = canvas.width(), canvas.height()
        at = round(width / 2 - canvas.center[0] * zoom), round(height / 2 - canvas.center[1] * zoom)
        screen, look = QRect(0, 0, width, height), (self.book, width, height, zoom)
        if self._drawn is not None and self._drawn[:3] == look[:3] and self._drawn[3] != zoom:
            if self._aim != zoom:
                self._aim = zoom
                self._settle.start()
            k = zoom / self._drawn[3]
            old = QRectF(at[0] - self._at[0] * k, at[1] - self._at[1] * k, width * k, height * k)
            if self._settle.isActive() and old.contains(width / 2, height / 2):      # 跳到了远处的不算转滚轮，下面马上画
                painter.drawPixmap(old, self._pix, QRectF(screen))
                return
        if self._drawn == look:
            dx, dy = at[0] - self._at[0], at[1] - self._at[1]
            todo = QRegion(screen).subtracted(QRegion(screen.translated(dx, dy)))
            if self._stale:
                todo = todo.united(self._on_screen(self._stale, at, zoom).intersected(screen))
            if dx or dy:
                with QPainter(self._spare) as brush:
                    brush.setCompositionMode(QPainter.CompositionMode_Source)
                    brush.drawPixmap(dx, dy, self._pix)
                self._pix, self._spare = self._spare, self._pix
        else:
            todo = QRegion(screen)
            if self._pix is None or self._pix.size() != screen.size():
                self._pix, self._spare = QPixmap(screen.size()), QPixmap(screen.size())
                self._pix.fill(Qt.transparent)
                self._spare.fill(Qt.transparent)
        if not todo.isEmpty():
            with QPainter(self._pix) as brush:
                brush.setCompositionMode(QPainter.CompositionMode_Source)
                for part in todo:
                    x, y, w, h = part.getRect()
                    pixels = swept.render(self.book, ((x + w / 2 - at[0]) / zoom, (y + h / 2 - at[1]) / zoom, zoom), w, h)
                    brush.drawImage(x, y, _image(pixels))
        self._drawn, self._at, self._stale, self._aim = look, at, None, zoom
        painter.drawPixmap(0, 0, self._pix)

    def _on_screen(self, box, at, zoom):
        """一片格子占屏幕上哪一块，四边各多留一个像素。"""
        k = swept.CELL_M / self.book.cells.scale * zoom
        left, top = math.floor(at[0] + box[0] * k), math.floor(at[1] + box[1] * k)
        right, bottom = math.ceil(at[0] + box[2] * k), math.ceil(at[1] + box[3] * k)
        return QRect(left - 1, top - 1, right - left + 2, bottom - top + 2)

    def _rings(self, painter):
        """还没看的刷新点各画一个小红圈，外面垫一道深色，什么底图上都看得见。"""
        spots, canvas = self.book.spots, self.canvas
        wide, high = canvas.width() / 2 / canvas.zoom, canvas.height() / 2 / canvas.zoom
        near = ((self.book.seen == MISSED) & (np.abs(spots.x - canvas.center[0]) < wide + RING / canvas.zoom)
                & (np.abs(spots.y - canvas.center[1]) < high + RING / canvas.zoom))
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        _hoops(painter, [canvas._screen(float(x), float(y)) for x, y in zip(spots.x[near], spots.y[near])])
        painter.restore()

    def _ring(self, painter):
        """虚线框住清单里点中的那一片，还没看的点各画一个圈。"""
        spots, screen = self.book.spots, self.canvas._screen
        left = [i for i in map(spots.ids.index, self.picked.spots) if self.book.seen[i] == MISSED]
        if not left:
            self.picked = None
            return
        x0, y0, x1, y1 = self.picked.box
        frame = QRectF(screen(x0, y0), screen(x1, y1)).adjusted(-26, -26, 26, 26)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(Qt.NoBrush)
        for colour, width, line in (("#0F172A", 5, Qt.SolidLine), ("#FFFFFF", 2, Qt.DashLine)):      # 一深一浅，什么底图上都看得见
            painter.setPen(QPen(QColor(colour), width, line))
            painter.drawRoundedRect(frame, 14, 14)
            painter.setPen(QPen(QColor(colour), width))
            for i in left:
                painter.drawEllipse(screen(float(spots.x[i]), float(spots.y[i])), 8, 8)
        painter.restore()


def _hoops(painter, places):
    painter.setBrush(Qt.NoBrush)
    for colour, width in (("#0F172A", 4), ("#F87171", 2)):
        painter.setPen(QPen(QColor(colour), width))
        for place in places:
            painter.drawEllipse(place, RING, RING)


def _swatch(state):
    """图例上的小方块。垫一层和地图差不多深浅的底色，看着才和图上一样。"""
    pixels = swept.swatch(state)
    tile = QPixmap(pixels.shape[1], pixels.shape[0])
    tile.fill(QColor(70, 84, 78))
    with QPainter(tile) as painter:
        if state == MISSED:
            painter.setRenderHint(QPainter.Antialiasing)
            _hoops(painter, [QPointF(tile.width() / 2, tile.height() / 2)])
        else:
            painter.drawImage(0, 0, _image(pixels))
    return tile


class SweptBar(QWidget):
    """地图下面那一条：会刷新奇波的地方看过几个、颜色和圈各是什么意思。点前面那句打开清单。"""
    opened = Signal()

    def __init__(self, layer):
        super().__init__()
        self.layer, self.keys = layer, {}
        row = FlowLayout(self, spacing=12)
        self.sum = Button(size="small", variant="tonal")
        self.sum.setToolTip("点开看每个地区还差几个、都在哪。从凌晨 4 点算起")
        self.sum.clicked.connect(self.opened)
        row.addWidget(self.sum)
        for state in KEYS:
            key, tile = QWidget(), QLabel()
            tile.setPixmap(_swatch(state))
            line = QHBoxLayout(key)
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(6)
            line.addWidget(tile)
            line.addWidget(Label(KEYS[state], "caption"))
            key.setToolTip(MEANS[state])
            self.keys[state] = key
        for widget in self.keys.values():
            widget.setMinimumHeight(self.sum.height())          # 和按钮一样高，字才对得齐
            row.addWidget(widget)
        layer.changed.connect(self.refresh)
        self.refresh()

    def refresh(self):
        self.sum.setText(self.layer.words())


class SweptPanel(QWidget):
    """「看过多少」：几个数、按地区分开、还没看的清单。点清单里的一处发 picked。"""
    picked = Signal(object)

    def __init__(self, layer):
        super().__init__()
        self.layer, self._rows, self._here, self._region = layer, [], None, None
        self.head, self.note = Label("", "subtitle", word_wrap=True), Label("", "caption", word_wrap=True)
        self.areas, self.title = Label("", "secondary"), Label("", "secondary", word_wrap=True)
        self.areas.setTextFormat(Qt.RichText)
        self.list, self.left = QListWidget(), Label("", "caption", word_wrap=True)
        self.list.setAccessibleName("还没看的地方")
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)      # 高度有多少用多少，自己滚，不把整页撑高
        self.list.setMinimumHeight(100)
        self.list.itemClicked.connect(self._pick)
        self.list.itemActivated.connect(self._pick)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(8)
        for widget in (self.head, self.note, self.areas, self.title, self.list, self.left):
            column.addWidget(widget, widget is self.list)
        column.addStretch()
        layer.changed.connect(self.refresh)

    def showEvent(self, event):
        super().showEvent(event)
        self._region = None                         # 远近只按翻开这一刻的位置算，边飞边重排的话，正要点的那行会跑掉
        self.refresh()

    def _pick(self, item):
        self.picked.emit(item.data(Qt.UserRole))

    def refresh(self):
        if not self.isVisible():
            return
        layer, book, shown = self.layer, self.layer.book, self.layer.scanned
        if shown and self._region != book.region:
            self._region, self._here = book.region, layer.here()        # 换了图也要重取：旧图上的位置在这张图上没有意义
        rows = swept.missing(book, self._here) if shown else []
        self.head.setText(layer.words())
        for widget in (self.note, self.areas, self.left):
            widget.setVisible(shown)
        for widget in (self.title, self.list):
            widget.setVisible(bool(rows))
        if shown:
            guessed = layer.points[MAYBE]
            self.note.setText(f"看没看过，{rule_words()}。" + (f"其中 {guessed} 个是估计看到的，飞过时高度没认准。" if guessed else ""))
            self.note.setToolTip(f"离角色{swept.rule_now().words()}，连着待满 {swept.DWELL_S:g} 秒，才算看过")
            self.areas.setText(_table([("全图", layer.points), *swept.by_area(book)]))
            self.title.setText(f"还没看的 {layer.points[MISSED]} 个分在 {len(rows)} 处，{'离你近的' if self._here else '个数多的'}在前，点一下跳过去")
            guess = swept.left_over_words(book)
            self.left.setText(guess.partition("。")[0] + "。")
            self.left.setToolTip(guess)
        if rows != self._rows:
            self._fill(rows)

    def _fill(self, rows):
        """换一批，正看着的位置和选中的那行尽量留着。"""
        old, bar = self.list.currentItem(), self.list.verticalScrollBar()
        chosen, top = set(old.data(Qt.UserRole).spots) if old else set(), bar.value()
        self.list.clear()
        for patch in rows:
            area, _, near = patch.name.rpartition("，")
            item = QListWidgetItem(f"{near}\n{area + '　' if area else ''}{patch.count} 个", self.list)
            item.setSizeHint(QSize(0, 2 * self.list.fontMetrics().height() + 14))
            item.setData(Qt.UserRole, patch)
            if chosen & set(patch.spots):
                self.list.setCurrentItem(item)
        bar.setValue(top)
        self._rows = rows


def _table(areas):
    """每个地区一行。"""
    lines = [("地区", "一共", "看过", "还差"), *((name, *tally(n)) for name, n in areas)]
    return "<table width='100%' cellpadding='1'>" + "".join(
        f"<tr><td>{escape(name)}</td>" + "".join(f"<td align='right'>{n}</td>" for n in numbers) + "</tr>"
        for name, *numbers in lines) + "</table>"


# ---- 特殊奇波 ----

def spot(mark):
    """这一只标在哪、地图跳到哪。看准过的、对到了刷新点的用准位置；只看到个方向的本来就差几十米，照认出来的位置。"""
    snapped = mark.get("snap") or {}
    if is_confirmed(mark) or snapped.get("id"):
        return snap.where(mark["x"], mark["y"], snapped)
    return mark["x"], mark["y"]


def _seen(mark):
    return f"{datetime.fromtimestamp(mark['first'], BEIJING):%m-%d %H:%M}"


def mark_lines(mark):
    """点开一只看到的几行：在哪、标过的写怎么样了、可能是哪种、几点看到的、位置怎么来的。认出来的原始位置留在最后一行，好核对。"""
    snapped, (x, y) = mark.get("snap") or {}, spot(mark)
    how = "没看清，" * (not is_confirmed(mark)) + f"大约差 {mark.get('radius', 55 if mark.get('edge') else 8):.0f} 米"
    if snapped.get("id"):
        how = "位置已经对准到刷新点"
    elif snapped.get("why"):
        how += f"，没对上刷新点：{snapped['why']}"
    seen, last = _seen(mark), f"{datetime.fromtimestamp(max(mark.get('near_at') or mark.get('last') or 0, mark['first']), BEIJING):%H:%M}"
    seen += " 看到的" if seen.endswith(last) else f" 看到的，最后一次 {last}"
    over = [{"caught": "已经抓到了", "gone": "它跑了", "away": "你标的去了没有"}[outcome(mark)]] if is_over(mark) else []
    what = "特殊的宝箱怪，每日宝箱里开出来的" if mark.get("mimic") else snap.words(snapped)
    return [place_text.full(mark["region"], x, y), *over, what, f"{seen}（北京时间） · {mark.get('source', '小地图')}",
            how, f"标在 {x:.0f}, {y:.0f} · 认出来的原始位置 {mark['x']:.0f}, {mark['y']:.0f}"]


def show_doubted(page, store, restored):
    """多半看错了、收起来的那几只：写明为什么，点一下找回来。找回来以后叫一声 restored。"""
    dialog = Dialog(page, "可能看错的特殊奇波", "这几只多半不是真的，所以没标在地图上，也没算进今天的只数。你要是亲眼见过，点「找回来」。",
                    ok_text="关闭", width=520)
    dialog.set_cancel_visible(False)
    rows, area = QWidget(), QScrollArea()
    rows.setObjectName("scrollContents")                    # 框架认这个名字，底色才跟着主题
    column = QVBoxLayout(rows)
    column.setContentsMargins(0, 0, 0, 0)
    column.setSpacing(12)

    def add(mark):
        row, text = QHBoxLayout(), Label(f"{place_text.full(mark['region'], *spot(mark))} · {_seen(mark)} 看到的\n"
                                         + mark["doubt"].removeprefix("多半看错了："), "body", word_wrap=True)
        back = Button("找回来", size="small", variant="tonal")

        def bring_back():
            back.setText("找回来了" if store.restore(mark["id"]) else "已经不在了")
            back.setEnabled(False)
            restored()
        back.clicked.connect(bring_back)
        row.setSpacing(12)
        row.addWidget(text, 1)
        row.addWidget(back)
        column.addLayout(row)
    for mark in store.doubted():
        add(mark)
    column.addStretch()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    area.setWidget(rows)
    dialog.body.addWidget(area)
    for label in rows.findChildren(QLabel):
        label.ensurePolished()                              # 套上样式以后量的字高才准
    area.setFixedHeight(min(320, rows.heightForWidth(dialog.panel.width() - 48)))
    dialog.accepted.connect(dialog.deleteLater)
    dialog.rejected.connect(dialog.deleteLater)
    dialog.open()
    return dialog
