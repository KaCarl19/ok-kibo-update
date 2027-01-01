"""发现页的四块：发现记录、这一只、每趟结果、占了多少地方。首页「今天的发现」用的也是这里的列表。

上半截是数据：今天的来自地图上的标记，以前的来自长期记录，合起来每只一个 Find；画面占多少也在这里数。只算不画，外壳在后台叫。
下半截是界面：全照外壳喂的 Feed 画，按了什么发给外壳。列表一行一行现画，上千只也只画看得见的那几行。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from math import ceil
from functools import lru_cache
import os
import re

from PySide6.QtCore import QAbstractListModel, QModelIndex, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImageReader, QPainter, QPixmap
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QLabel, QListView, QSizePolicy, QStyle, QStyledItemDelegate, QVBoxLayout, QWidget
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.layout import FlowLayout

from src.kibo import place_text, snap, stats_cloud
from src.kibo.kibo_marks import CROSSED, OVER, SCREEN_SEEN, is_confirmed, is_over, outcome
from src.kibo.place_text import MAPS
from src.kibo.plain_words import HELP
from src.kibo.records import BEIJING, MIMIC, RESET_HOUR_BEIJING, game_day
from src.kibo.run_index import ASIDE, TIME, day_of
from src.kibo.run_recorder import KEEP_RUNS, pictures_of
from src.ui import look
from src.ui.actions import Settled
from src.ui.panels import Body, Button, Feed, Link, Text
from src.ui.swept_layer import spot
from src.ui.texts import t
from src.ui.ui_state import Button as Press, new_words


# ---- 每一只 ----
@dataclass(frozen=True)
class Find:
    """一只特殊奇波。今天的照地图上的标记，它会越看越准，说过看错了的也只有它知道；以前的照记录。"""
    id: str                            # 标记的编号；没有编号的老记录是 r 加第几条
    region: str
    x: float                           # 标在哪，已经对准过的
    y: float
    at: datetime                       # 北京时间，头一次看到
    day: str                           # 游戏日，凌晨 4 点换
    place: str                         # 唤雷遗迹传送点东边 120 米
    guess: str = ""                    # 最可能是哪一种
    kinds: str = ""                    # 可能是哪几种，各有几成把握
    how: str = ""                      # 位置怎么来的
    raw: str = ""                      # 认出来的原始位置，进阶里核对用
    shot: str = ""                     # 截图在哪
    mark: bool = False                 # 今天地图上有它的标记，能说「抓到了」「看错了」，也能找回来
    wrong: str = ""                    # 不算数的原因：you 你说看错了、auto 软件后来没再看到、old 以前哪天标的
    said: str = ""                     # 列表里那一行念出来是什么
    caught: str = ""                   # 怎么样了，kibo_marks.outcome：他点过的、软件去抓过的；以前的照记录
    told: str = ""                     # 那时候说的那一整句
    last: datetime | None = None       # 最后一次在近处看到，到分钟。以前的没记这一项
    maybe: bool = False                # 没飞近看清过、但像真的。不算进只数；照样能标（玩家 2026-12-30：抓到了却去不掉）

    @property
    def over(self) -> bool:
        """不在了：抓到了、它跑了、他去了没有。"""
        return self.caught in OVER


def _when(at, last) -> str:
    """列表里写的几点。以前的只记了头一次看到的时候。"""
    return t("found.last", time=f"{last:%H:%M}") if last else f"{at:%H:%M}"


def _find(id, region, x, y, at, got, *, how, raw, kind=None, last=None, **more) -> Find:
    kibo = (got or {}).get("kibo") or ()
    guess = "，".join(filter(None, (kind, t("today.maybe", kind=kibo[0][0]) if kibo else "")))
    place = place_text.near(region, x, y)
    said = "，".join(filter(None, (place, _when(at, last), MAPS.get(region, ""), guess)))
    kinds = snap.words(got)
    return Find(id, region, x, y, at, day_of(at), place, guess, t("found.special", kind=kind, words=kinds) if kind else kinds, how, raw, said=said, last=last, **more)


def _how(source: str, off, got) -> str:
    """位置怎么来的，说人话。"""
    if (got or {}).get("id"):
        return t("found.how_exact")
    if not off:
        return t("found.how_plain")
    source = str(source or "")
    way = "edge" if "边缘" in source else "cross" if CROSSED in source else "float" if source == SCREEN_SEEN else "icon"
    return t(f"found.how_{way}", n=max(1, round(off)))


CAUGHT = {"caught": "found.caught", "gone": "found.ran", "away": "found.away", "spared": "found.yours", "left": "found.yours", "unsure": "found.yours"}         # 那一行挂什么牌子


def _order(one: Find) -> tuple:
    """还在的在前，最后看到的最前；没看清的在后，标过的更后，看错了的最后。"""
    return bool(one.wrong), one.over, one.maybe, -(one.last or one.at).timestamp()


def renew_left(now: datetime, short: bool = False) -> str:
    """离下一次换新的一批还有多久。short 是只写几小时。"""
    past = now.astimezone(BEIJING) - timedelta(hours=RESET_HOUR_BEIJING)
    hours, minutes = divmod(ceil(24 * 60 - past.hour * 60 - past.minute - past.second / 60), 60)
    return t("found.left_m", m=minutes) if not hours else t("found.left_h", h=hours) if short or not minutes else t("found.left_long", h=hours, m=minutes)


def today_words(finds, now: datetime) -> str:
    """今天几只、还在几只、标过的各几只，什么时候换新的一批。"""
    today = [one for one in finds or () if one.day == day_of(now) and not one.wrong and not one.maybe]
    over = Counter(CAUGHT[one.caught] for one in today if one.over)
    some = [t("found.today_count", n=len(today), k=len(today) - sum(over.values())), *(t("found.part", what=t(key), n=n) for key, n in over.most_common())]
    return ("，".join(some) + "。" if today else "") + t("found.renew", left=renew_left(now))


def _mimic(find: Find) -> Find:
    """开出来的宝箱怪：它不住在刷新点上，那些「可能是谁」的话都不对。"""
    return replace(find, guess=t("found.mimic"), kinds=t("found.mimic_line"), how=t("found.mimic_at"), said=f"{find.said}，{t('found.mimic')}")


def _from_mark(mark: dict, wrong: str = "") -> Find:
    got, (x, y), caught = mark.get("snap") or {}, spot(mark), outcome(mark)
    off = mark.get("radius", 55 if mark.get("edge") else 8)
    told = t(f"found.you_{caught}") if caught and (mark.get("mine") or {}).get("how") == caught else (mark.get("catch") or {}).get("text") if caught else ""
    last = max(mark.get("near_at") or mark.get("last") or 0, mark.get("first") or 0)            # 只在边上闪过的不算看到它：那可能是同一个方向上的另一只
    find = _find(mark["id"], mark["region"], x, y, datetime.fromtimestamp(mark.get("first") or 0, BEIJING), got, how=_how(mark.get("source"), off, got),
                 raw=t("found_adv.spot", x=round(mark["x"]), y=round(mark["y"])), mark=True, wrong=wrong, caught=caught, told=str(told or ""),
                 last=datetime.fromtimestamp(last, BEIJING).replace(second=0, microsecond=0))
    return _mimic(find) if mark.get("mimic") else find


def today_of(store) -> tuple:
    """今天的发现，次序见 _order：确认了的，加上说过看错了的（列表里划掉，找得回来）。标记变了才叫，一二十只，不用放后台。"""
    store.ensure_day()
    with store.lock:
        near = {}                                                # 算成同一只的几条，最后看到照最晚的
        for mark in store.data["marks"]:
            if mark.get("same_as"):
                near[mark["same_as"]] = max(near.get(mark["same_as"], 0), mark.get("near_at") or 0)
        marks, gone = ([dict(mark) for mark in store.data[key] if mark.get("id") and "first" in mark and not mark.get("same_as")] for key in ("marks", "deleted"))
    for mark in marks:
        if near.get(mark["id"], 0) > (mark.get("near_at") or 0):
            mark["near_at"] = near[mark["id"]]
    finds = [_from_mark(mark) for mark in marks if is_confirmed(mark) and not mark.get("doubt")]
    finds += [_from_mark(mark, "you") for mark in gone] + [_from_mark(mark, "auto") for mark in marks if mark.get("doubt")]
    return tuple(sorted(finds, key=_order))


def maybes_of(store) -> tuple:
    """今天没看清、但像真的那几只，和地图上的问号是同样几只；加上没看清、他去了没有的（收到后面，还能改回来）。
    他说抓到了的就算认准了，在 today_of 里。和 today_of 分开放：别处数今天几只，不能把它们数进去。"""
    gone = [mark for mark in store.marks(include_suspect=True) if is_over(mark) and not is_confirmed(mark)]
    return tuple(replace(_from_mark(mark), maybe=True, how=t("found.how_maybe", n=max(25, round(mark.get("radius") or 0)))) for mark in (*store.likely(), *gone))


def twins_of(store) -> frozenset:
    """和别的标记是同一只的那些编号。它们的记录不再单独算一只。"""
    with store.lock:
        return frozenset(mark["id"] for mark in store.data["marks"] if mark.get("same_as"))


def old_of(records) -> tuple:
    """长期记录里的每一只，旧的在前。上千条要几百毫秒，放在后台叫。"""
    finds = []
    for number, record in enumerate(records):
        if record.x is None or record.region not in MAPS:
            continue
        try:
            at = datetime.strptime(record.time_bj, TIME).replace(tzinfo=BEIJING)
        except ValueError:
            continue
        x, y = snap.where(record.x, record.y, record.snap)
        find = _find(record.mark_id or f"r{number}", record.region, x, y, at, record.snap, how=_how(record.note, record.accuracy_m, record.snap),
                     raw=t("found_adv.spot", x=round(record.x), y=round(record.y)), kind=record.kind, shot=record.screenshot or "",
                     wrong="old" if record.wrong else "", caught=record.over or "")
        finds.append(_mimic(find) if record.source == MIMIC else find)
    return tuple(finds)


def together(old: tuple, today: tuple, twins: frozenset = frozenset()) -> tuple:
    """以前的加上今天的，近的日子在前，同一天的次序见 _order。同一只按标记的编号认：今天的照标记，截图从记录里拿。"""
    marks, shots = {one.id: one for one in today}, {one.id: one.shot for one in old}
    rows = [one for one in old if one.id not in marks and one.id not in twins]
    rows += [replace(one, shot=shots.get(one.id, "")) for one in today]
    return tuple(sorted(sorted(rows, key=_order), key=lambda one: one.day, reverse=True))


def load_shot(path: str):
    """截图，读的时候就缩小，不整张读进来。读不出来是 None。大图要几十毫秒，放在后台叫。"""
    reader = QImageReader(path)
    if (size := reader.size()).isValid():
        reader.setScaledSize(size.scaled(QSize(960, 540), Qt.AspectRatioMode.KeepAspectRatio))
    image = reader.read()
    return None if image.isNull() else image


def day_words(day: str, today: str) -> str:
    """今天、昨天、12 月 20 日。"""
    try:
        one, now = date.fromisoformat(day), date.fromisoformat(today)
    except ValueError:
        return day
    if one == now:
        return t("found.today")
    if one == now - timedelta(days=1):
        return t("found.yesterday")
    return t("found.day" if one.year == now.year else "found.day_year", year=one.year, month=one.month, day=one.day)


# ---- 画面占多少 ----
FOLDER = re.compile(r"\d{8}_\d{6}")


@dataclass(frozen=True)
class Disk:
    size: int = 0                      # 画面一共多少字节
    runs: int = 0                      # 存着画面的有几趟，不算一直留着的
    old: tuple = ()                    # 清的话会清掉的：((哪一趟, 字节), …)，新的在前
    kept: int = 0                      # 放了 keep.txt 的有几趟


def disk_use(root, keep: int = KEEP_RUNS, rest=lambda: None) -> Disk:
    """跑图画面占了多少、清的话清哪几趟。规矩和 run_recorder.prune 一样，tests/test_found_panels.py 拿真的清一遍来对。
    只看文件名和大小，不打开。几百趟几十万张要一两秒，放在后台叫，rest 每看完一趟叫一次，让一让界面。"""
    runs, kept, size = [], 0, 0
    try:
        folders = sorted((one for one in os.scandir(root) if FOLDER.fullmatch(one.name) and not one.is_symlink() and one.is_dir()),
                         key=lambda one: one.name, reverse=True)
    except OSError:
        return Disk()
    for folder in folders:
        count = took = 0
        for file in pictures_of(folder.path):
            try:
                count, took = count + 1, took + file.stat().st_size
            except OSError:                              # 数着数着没了
                continue
        size += took
        if count and os.path.exists(os.path.join(folder.path, "keep.txt")):
            kept += 1
        elif count:
            runs.append((folder.name, took))
        rest()
    return Disk(size, len(runs), tuple(runs[keep:]), kept)


def size_words(count: int) -> str:
    """3.2 GB、40 MB。"""
    return f"{count / 1024 ** 3:.1f} GB" if count >= 1024 ** 3 / 10 else f"{max(1, round(count / 1024 ** 2))} MB"


def run_when(name: str, today: str) -> str:
    """文件夹名就是开跑的北京时间：昨天 21:02、12 月 20 日 04:10。"""
    try:
        at = datetime.strptime(name, "%Y%m%d_%H%M%S")
    except ValueError:
        return name
    return f"{day_words(game_day(at.strftime(TIME)), today)} {at:%H:%M}"


# ---- 列表 ----
@lru_cache(maxsize=64)
def _star(color: str, side: int, ratio: float) -> QPixmap:
    """特殊奇波一律是实心的星，和状态条、提醒条上的是同一个。"""
    from src.ui.panels.tray import mark
    pixmap = mark("star", color, round(side * ratio))
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


class Rows(QAbstractListModel):
    """一行一个东西，字和样子由画的人（delegate）定。said(东西) 是读屏软件念的，空的就是标题行，点不到。"""

    def __init__(self, said, parent=None):
        super().__init__(parent)
        self.rows, self.said = [], said

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.AccessibleTextRole) and index.isValid():
            return self.said(self.rows[index.row()])
        return None

    def flags(self, index):
        header = isinstance(self.rows[index.row()], tuple) if index.isValid() else True
        return Qt.ItemFlag.ItemIsEnabled if header else Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def swap(self, rows: list) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()


def _font(font: QFont, face: str) -> QFont:
    size, weight = look.FONTS[face]
    font = QFont(font)
    font.setPixelSize(size)
    font.setWeight(QFont.Weight(weight))
    return font


class _Paint(QStyledItemDelegate):
    """一行怎么画。每行两句，前面一个图案，后面可以挂一个小牌子。"""
    TALL, HEAD, LEFT = 50, 32, 32

    def under(self, painter, rect: QRect) -> None:
        """行和行之间一道细线。"""
        painter.setPen(QColor(look.color("border")))
        painter.drawLine(rect.left() + 4, rect.bottom(), rect.right() - 8, rect.bottom())

    def line(self, painter, rect: QRect, text: str, face: str, ink: str, flags=Qt.AlignmentFlag.AlignVCenter) -> int:
        """写一行，放不下就从右边省略，返回写了多宽。"""
        painter.setFont(_font(painter.font(), face))
        painter.setPen(QColor(look.color(ink)))
        words = painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, max(0, rect.width()))
        painter.drawText(rect, int(flags), words)
        return painter.fontMetrics().horizontalAdvance(words)

    def back(self, painter, option) -> bool:
        """选中和鼠标停着的那行底色亮一点。返回是不是亮的：亮的时候小字要用深一档的颜色才看得清。"""
        picked, hot = (bool(option.state & flag) for flag in (QStyle.StateFlag.State_Selected, QStyle.StateFlag.State_MouseOver))
        if picked or hot:
            paper = QColor(look.color("accent" if picked else "control_hover"))
            if picked:
                paper.setAlphaF(.2)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(paper)
            painter.drawRoundedRect(QRectF(option.rect).adjusted(0, 1, -4, -1), 8, 8)
        if picked and option.state & QStyle.StateFlag.State_HasFocus:
            painter.setPen(QColor(look.color("accent")))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(option.rect).adjusted(1, 2, -5, -2), 8, 8)
        return picked or hot

    def tag(self, painter, rect: QRect, text: str, ink: str) -> int:
        """靠右的小牌子，返回占了多宽。"""
        painter.setFont(_font(painter.font(), "note"))
        wide = painter.fontMetrics().horizontalAdvance(text) + 14
        box = QRect(rect.right() - wide - 8, rect.center().y() - 10, wide, 20)
        color = QColor(look.color(ink))
        painter.setPen(color)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(box).adjusted(.5, .5, -.5, -.5), look.RADIUS["tag"], look.RADIUS["tag"])
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, text)
        return wide + 12


class List(QListView):
    """一行一行现画的列表：只画看得见的，几千行也不卡。鼠标点、回车、空格都算点，方向键只换选中的那行。"""

    pressed_row = Signal(object)

    def __init__(self, paint: _Paint, said, name: str):
        super().__init__()
        self.rows = Rows(said, self)
        self.setModel(self.rows)
        self.setItemDelegate(paint)
        self.setAccessibleName(name)
        self.setObjectName("rows")
        self.viewport().setMouseTracking(True)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
        self.setLayoutMode(QListView.LayoutMode.Batched)
        self.setBatchSize(200)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.verticalScrollBar().setSingleStep(24)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSelectionMode(QListView.SelectionMode.SingleSelection)
        self.setEditTriggers(QListView.EditTrigger.NoEditTriggers)
        self.clicked.connect(self._pressed)

    def _pressed(self, index) -> None:
        if index.isValid() and self.rows.flags(index) & Qt.ItemFlag.ItemIsSelectable:
            self.pressed_row.emit(self.rows.rows[index.row()])

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self._pressed(self.currentIndex())
            return
        super().keyPressEvent(event)

    def show_rows(self, rows: list, picked: str = "") -> None:
        """换一批。正看着的位置留着，选中的那只还在就接着选着它。"""
        if rows == self.rows.rows:
            self.pick(picked)
            return
        bar = self.verticalScrollBar()
        top = bar.value()
        self.rows.swap(rows)
        self.pick(picked)
        bar.setValue(top)

    def pick(self, id: str, reveal: bool = False) -> None:
        row = next((i for i, one in enumerate(self.rows.rows) if getattr(one, "id", None) == id), -1) if id else -1
        index = self.rows.index(row, 0) if row >= 0 else QModelIndex()
        if index == self.currentIndex() and (row < 0 or self.selectionModel().isSelected(index)):
            return
        self.selectionModel().clear()
        if row >= 0:
            self.setCurrentIndex(index)
            if reveal:
                self.scrollTo(index, QListView.ScrollHint.PositionAtCenter)


class FindPaint(_Paint):
    """每只两行：星、在哪；几点、哪张图、可能是谁。新的挂「新」，标过的、看错了的变灰。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.fresh = frozenset()

    def sizeHint(self, _option, index) -> QSize:
        return QSize(0, self.HEAD if isinstance(index.model().rows[index.row()], tuple) else self.TALL)

    def paint(self, painter, option, index) -> None:
        one, rect = index.model().rows[index.row()], option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if isinstance(one, tuple):                              # 一天的标题：今天　2 只
            wide = self.line(painter, rect.adjusted(4, 6, 0, 0), one[0], "panel", "text")
            self.line(painter, rect.adjusted(14 + wide, 6, 0, 0), one[1], "note", "text3")
            painter.restore()
            return
        self.under(painter, rect)
        lit = self.back(painter, option)
        side = 18
        painter.drawPixmap(rect.left() + 8, rect.center().y() - side // 2,
                           _star(look.color("text3" if one.wrong or one.over or one.maybe else "found"), side, painter.device().devicePixelRatioF()))
        body = rect.adjusted(self.LEFT + 4, 7, -8, -7)
        word, ink = (t("found.wrong"), "text3") if one.wrong else (t("found.unclear"), "text2") if one.maybe and not one.over else (t(CAUGHT[one.caught]), "good" if one.caught == "caught" else "text2") if one.caught in CAUGHT else \
            (t("today.new"), "warn") if one.id in self.fresh else ("", "")
        if word:
            body.setRight(body.right() - self.tag(painter, body, word, "text2" if lit and ink == "text3" else ink))
        half = QRect(body.left(), body.top(), body.width(), body.height() // 2)
        self.line(painter, half, one.place, "panel", "text2" if one.wrong or one.over else "text")
        note = "　".join(filter(None, (_when(one.at, one.last), MAPS.get(one.region, ""), one.guess)))
        self.line(painter, half.translated(0, half.height()), note, "note", "text2")
        painter.restore()


def find_list(name: str) -> List:
    paint = FindPaint()
    tag = lambda one: "found.wrong" if one.wrong else "found.unclear" if one.maybe and not one.over else CAUGHT.get(one.caught)
    made = List(paint, lambda one: f"{one[0]}，{one[1]}" if isinstance(one, tuple) else one.said + (f"，{t(tag(one))}" if tag(one) else ""), name)
    paint.setParent(made)
    return made


ROWS = "QListView#rows {background:transparent; border:0; border-radius:0; outline:0;}"      # 底色跟着这一块，不画框


class HistoryPanel(Body):
    """发现记录：一只一行，今天还在的在最上面，标过的收到后面。能按哪张图、哪一天来筛，勾一下只看还在的。"""

    def __init__(self):
        super().__init__()
        self.finds, self.today, self.picked = None, "", ""
        self.total, self.now = Text("", "body", "text"), Text("", "small", "text2")
        self.farm_chart = Link(t("farm.chart"))
        self.farm_chart.clicked.connect(lambda: self.ask(Press("", "see_farm")))
        self.chart = Link(t("found.chart"))
        self.chart.clicked.connect(lambda: self.ask(Press("", "see_chart")))
        self.maps, self.days, self.still = ComboBox(), ComboBox(), QCheckBox(t("found.only_here"))
        for box, name in ((self.maps, "found.pick_map"), (self.days, "found.pick_day")):
            box.setAccessibleName(t(name))
            box.setSizeAdjustPolicy(ComboBox.SizeAdjustPolicy.AdjustToContents)
            box.activated.connect(self._sift)
        self.still.setMinimumHeight(look.BUTTON_SMALL)
        self.still.setToolTip(t("found.only_tip"))
        self.still.clicked.connect(self._sift)
        self.list = find_list(t("found.title"))
        self.list.pressed_row.connect(lambda one: self.ask(Press("", "pick_find", one.id)))
        self.list.selectionModel().currentChanged.connect(self._walked)
        self.empty = Text("", "small", "text2")
        self.first = Text(t("found.empty"), "body")
        self.home = Link(t("found.home"))
        self.home.clicked.connect(lambda: self.ask(Press("", "go_home")))
        picks = QWidget()
        row = FlowLayout(picks, spacing=8)
        for box in (self.maps, self.days, self.still):
            row.addWidget(box)
        column = QVBoxLayout(self)
        column.setContentsMargins(*look.PANEL_PAD)
        column.setSpacing(look.ROW_GAP)
        column.addWidget(self.first)
        column.addWidget(self.home, 0, Qt.AlignmentFlag.AlignLeft)
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(self.total, 1)
        links = QVBoxLayout()
        links.setSpacing(2)
        for link in (self.chart, self.farm_chart):
            links.addWidget(link, 0, Qt.AlignmentFlag.AlignRight)
        top.addLayout(links)
        column.addLayout(top)
        for widget in (self.now, picks, self.empty):
            column.addWidget(widget)
        column.addWidget(self.list, 1)
        self.gap = QWidget()                                    # 没有列表的时候把上面几行顶上去
        column.addWidget(self.gap, 1)
        from src.ui.panels.p_account import OthersBlock         # 它要用这里的列表，写在最上面会绕圈
        self.others = OthersBlock()                             # 别的游戏号今天找到的，没有就不出现
        column.addWidget(self.others, 1)
        self.picks = picks
        self.paint_style()

    def css(self) -> str:
        return ROWS

    def cares(self, feed: Feed):
        return feed.finds, feed.find, feed.facts and (renew_left(feed.facts.now), day_of(feed.facts.now), frozenset(one.id for one in feed.facts.fresh))

    def fill(self, feed: Feed) -> None:
        before, self.today = self.today, day_of(feed.facts.now)
        self.picked = getattr(feed.find, "id", "")
        self.farm_chart.setVisible(stats_cloud.opened())
        self.chart.setVisible(stats_cloud.opened())             # 没参加的也能看
        self.list.itemDelegate().fresh = frozenset(one.id for one in feed.facts.fresh)
        if feed.finds is not self.finds or before != self.today:
            self.finds = feed.finds
            self._options()
        self.now.say(today_words(self.finds, feed.facts.now) if self.finds else "")
        self._sift()
        self.list.viewport().update()
        self.others.sync(self.today)

    def _options(self) -> None:
        """有哪几张图、哪几天，每样后面写几只。选过的还在就接着选着。"""
        finds = [one for one in self.finds or () if not one.wrong and not one.maybe]
        maps, days = Counter(one.region for one in finds), Counter(one.day for one in finds)
        for box, first, rows in (
                (self.maps, "found.any_map", [(region, t("found.day_count", day=MAPS[region], n=n)) for region, n in maps.most_common()]),
                (self.days, "found.any_day", [(day, t("found.day_count", day=day_words(day, self.today), n=days[day])) for day in sorted(days, reverse=True)])):
            chosen = box.currentData()
            box.blockSignals(True)
            box.clear()
            box.addItem(t(first), "")
            for value, name in rows:
                box.addItem(name, value)
            box.setCurrentIndex(max(0, box.findData(chosen)))
            box.blockSignals(False)
        top = maps.most_common(1)
        self.total.say(t("found.total" if len(maps) > 1 else "found.total_one", n=len(finds), map=MAPS[top[0][0]], k=top[0][1]) if top else "")

    def _keeps(self, one: Find) -> bool:
        region, day = self.maps.currentData(), self.days.currentData()
        return ((not region or one.region == region) and (not day or one.day == day)
                and (not self.still.isChecked() or one.day == self.today and not one.wrong and not one.over))

    def _sift(self, *_args) -> None:
        """今天的分三段：还在的，没看清的，和标过的（连同看错了的）。以前的都不在了，一天一段。"""
        rows, was = [], None
        finds = [one for one in self.finds or () if self._keeps(one)]
        part = lambda one: (one.day, "" if one.day != self.today else "found.told" if one.wrong or one.over else "found.maybe" if one.maybe else "")
        counts = Counter(part(one) for one in finds if one.day == self.today or not one.wrong)
        for one in finds:
            if part(one) != was:
                was, n = part(one), counts[part(one)]
                rows.append((t(was[1]), t("today.count", n=n)) if was[1] else
                            (day_words(one.day, self.today), t("found.here_count" if one.day == self.today else "today.count", n=n)))
            rows.append(one)
        self.list.show_rows(rows, self.picked)
        self.picks.setVisible(bool(self.finds))
        self.list.setVisible(bool(rows))
        self.gap.setVisible(not rows)
        # 还没记录过才带去首页。只是筛到空结果时，留在筛选框下面解释。
        new = self.finds is not None and not self.finds
        self.first.setVisible(new)
        self.home.setVisible(new)
        self.empty.say("" if rows or new else t("found.reading") if self.finds is None else
                       t("found.none_here" if self.still.isChecked() else "found.no_match"))

    def _walked(self, now, _before) -> None:
        """用方向键走到哪只，旁边就写哪只。"""
        if self.list.hasFocus() and now.isValid() and isinstance(one := self.list.rows.rows[now.row()], Find) and one.id != self.picked:
            self.ask(Press("", "pick_find", one.id))


class OnePanel(Body):
    """这一只：在哪、可能是谁、几点看到的、位置怎么来的。抓到了、去了没有、看错了都能说一声，也都能改回来。截图放在最下面，剩多少地方就多大。"""

    ROOM = 60                          # 截图至少要有这么高的地方才摆出来

    def __init__(self):
        super().__init__()
        self.one = None
        self.image, self.source = QLabel(), QPixmap()
        self.image.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.image.setAccessibleName(t("found.shot"))
        self.image.setToolTip(t("found.shot"))
        self.place, self.kinds, self.when = Text(face="line"), Text(face="small"), Text(face="small", ink="text2")
        self.how, self.wrong, self.raw = Text(face="small", ink="text2"), Text(face="small", ink="bad"), Text(face="note", ink="text3")
        self.hint, self.told = Text(t("found.pick"), "small", "text2"), Text(face="small")
        self.see, self.bad, self.back = Button(t("found.on_map"), variant="primary"), Button(t("found.wrong")), Button(t("found.back"))
        self.got, self.none, self.here = Button(t("found.got")), Button(t("found.away")), Button(t("found.here"))
        buttons = QWidget()
        row = FlowLayout(buttons, spacing=8)                    # 最窄的时候一行放不下，自己折行
        for button, do in ((self.see, "see_find"), (self.got, "caught_find"), (self.none, "away_find"), (self.here, "here_find"),
                           (self.bad, "wrong_find"), (self.back, "back_find")):
            button.clicked.connect(lambda _=False, do=do: self.ask(Press("", do, self.one.id)))
            row.addWidget(button)
        column = QVBoxLayout(self)
        column.setContentsMargins(*look.PANEL_PAD)
        column.setSpacing(6)
        for widget in (self.hint, self.place, self.told, self.kinds, self.when, self.how, self.wrong, self.raw):
            column.addWidget(widget)
        column.addSpacing(4)
        column.addWidget(buttons)
        column.addSpacing(6)
        column.addWidget(self.image)
        column.addStretch(1)
        self.paint_style()

    def cares(self, feed: Feed):
        return feed.find, feed.shot, feed.advanced, day_of(feed.facts.now), feed.finds == ()

    def fill(self, feed: Feed) -> None:
        one = self.one = feed.find
        self.hint.setVisible(one is None)
        self.hint.setText(t("found.pick_none" if feed.finds == () else "found.pick"))          # 一只都还没有，不叫人去点
        self.place.say(place_text.full(one.region, one.x, one.y) if one else "")
        self.told.say(one.told if one else "")
        self.kinds.say(one.kinds if one else "")
        day, time, last = (day_words(one.day, day_of(feed.facts.now)), f"{one.at:%H:%M}", f"{one.last or one.at:%H:%M}") if one else ("", "", "")
        self.when.say("" if one is None else t("found.seen_at", day=day, time=time) if last == time else t("found.seen_span", day=day, time=time, last=last))
        self.how.say(one.how if one else "")
        self.wrong.say(t(f"found.wrong_{one.wrong}") if one and one.wrong else "")
        self.raw.say(one.raw if one and feed.advanced else "")
        self.see.setVisible(one is not None)
        free = bool(one and one.mark and not one.wrong)
        for button in (self.got, self.none, self.bad):
            button.setVisible(free and not one.over)
        self.here.setVisible(free and one.over)
        self.back.setVisible(bool(one and one.mark and one.wrong))
        self.source = QPixmap() if feed.shot is None else QPixmap.fromImage(feed.shot)
        self._show()

    def _show(self) -> None:
        """字和按钮先占好，剩下的地方够高才摆截图。太矮的时候先收起位置怎么来的、可能是谁，按钮一定要点得到。"""
        self.gives = 0
        self.image.setVisible(False)
        extra = self.how, self.raw, self.kinds
        for line in extra:
            line.setVisible(bool(line.text()))
        for line in extra:
            if self.layout().minimumHeightForWidth(self.width()) <= self.height():
                break
            line.setVisible(False)
        spare = self.height() - self.layout().minimumHeightForWidth(self.width()) - self.layout().spacing()
        if self.source.isNull() or spare < self.ROOM:
            return
        room, ratio = QSize(self.width() - 2 * look.PANEL_PAD[0], spare), self.devicePixelRatioF()
        size = self.source.size().scaled(room, Qt.AspectRatioMode.KeepAspectRatio)
        picture = self.source.scaled(size * ratio, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        picture.setDevicePixelRatio(ratio)
        self.image.setFixedHeight(size.height())
        self.image.setPixmap(picture)
        self.image.setVisible(True)
        self.gives = size.height() + self.layout().spacing()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._show()


# ---- 每一趟 ----
def run_minutes(run) -> int:
    try:
        return max(1, round((datetime.strptime(run.end, TIME) - datetime.strptime(run.start, TIME)).total_seconds() / 60))
    except ValueError:
        return 0


def run_maps(run) -> str:
    return "、".join(MAPS.get(region, region) for region in run.regions)


def run_why(run) -> str:
    """没跑完是为什么，说不出来是空的。"""
    if run.ended == "help":
        return t(f"case.{run.why if run.why in HELP else 'other'}.short")
    if run.ended == "stopped":
        return t({"found": "state.resume.why_found", "taken": "state.resume.why_taken", "left": "state.resume.why_left"}.get(run.why, "state.resume.why_stop"))
    return t("found_adv.why_error") if run.ended == "error" else ""


def run_title(run) -> str:
    """「新芽山谷，跑完了，2 只」。飞自己的线，它的第几段和整张图对不上，不写段号。"""
    how = (t("found_adv.run_done" if run.ended == "done" else "found_adv.run_part") if run.whole else
           t(f"found_adv.run_{run.route if run.route in (*ASIDE, 'auto') else 'own'}"))
    parts = [t("found_adv.run_title", map=run_maps(run), how=how) if run.regions else how]
    if run.found is not None:
        parts.append(new_words(run.found))
    return "，".join(parts)


def run_line(run, today: str) -> str:
    return t("found_adv.run_line", when=run_when(run.id, today) if FOLDER.fullmatch(run.id) else run.start[5:16], min=run_minutes(run))


def run_lines(run) -> list:
    """点开以后的几句。补不出来的那几样不写，不瞎猜。"""
    lines = []
    if run.whole and run.seg and run.ended != "done":
        lines.append(t("found_adv.run_seg", seg=run.seg, total=run.total or run.seg))
    elif run.whole and run.total and run.ended == "done" and not run.missed and len(run.regions) == 1:
        lines.append(t("found_adv.run_all", n=run.total))
    if run.ended != "done" and (why := run_why(run)):
        lines.append(t("found_adv.run_why", why=why))
    if run.missed is not None:
        lines.append(t("found_adv.run_missed", n=run.missed) if run.missed else t("found_adv.run_none_missed"))
    if run.kills is not None:
        lines.append(t("found_adv.run_kills", n=run.kills))
    if run.blocked:
        lines.append(t("found_adv.run_blocked", n=run.blocked))
    if len(run.height) == 2:
        lines.append(t("found_adv.run_height", a=round(run.height[0]), b=round(run.height[1])))
    if run.reopened:
        lines.append(t("found_adv.run_reopened", n=run.reopened))
    return lines + [t("found_adv.run_frames" if run.frames else "found_adv.run_no_frames")]


class RunPaint(_Paint):
    """每趟两行，点开的那趟下面接着写细的。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.today, self.open, self.wide = "", "", 0

    def _more(self, metrics, one, wide: int) -> QRect:
        return metrics.boundingRect(QRect(0, 0, max(40, wide), 10 ** 5), int(Qt.TextFlag.TextWordWrap), "\n".join(run_lines(one)))

    def sizeHint(self, option, index) -> QSize:
        one = index.model().rows[index.row()]
        if one.id != self.open:
            return QSize(0, self.TALL)
        return QSize(0, self.TALL + self._more(QFontMetrics(_font(option.font, "small")), one, self.wide - 24).height() + 12)

    def paint(self, painter, option, index) -> None:
        one, rect = index.model().rows[index.row()], option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.under(painter, rect)
        self.back(painter, option)
        body = QRect(rect.left() + 10, rect.top() + 6, rect.width() - 22, self.TALL - 12)
        body.setRight(body.right() - self.tag(painter, body, t("found_adv.run_less" if one.id == self.open else "found_adv.run_more"), "text2"))
        half = QRect(body.left(), body.top(), body.width(), body.height() // 2)
        self.line(painter, half, run_title(one), "body", "text")
        self.line(painter, half.translated(0, half.height()), run_line(one, self.today), "note", "text2")
        if one.id == self.open:
            painter.setFont(_font(painter.font(), "small"))
            painter.setPen(QColor(look.color("text2")))
            painter.drawText(QRect(rect.left() + 12, rect.top() + self.TALL, rect.width() - 24, rect.height() - self.TALL),
                             int(Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignTop), "\n".join(run_lines(one)))
        painter.restore()


class RunsPanel(Body):
    """每趟结果：几点、哪张图、多久、跑完没有、几只。点一趟看细的，再点一下收起来。"""

    def __init__(self):
        super().__init__()
        self.paint = RunPaint()
        self.list = List(self.paint, self._said, t("found_adv.runs"))
        self.paint.setParent(self.list)
        self.list.pressed_row.connect(lambda run: self.ask(Press("", "pick_run", "" if run.id == self.paint.open else run.id)))
        self.empty = Text(t("found_adv.run_none"), "small", "text2")
        self.folder = Link(t("found_adv.run_folder"))
        self.folder.clicked.connect(lambda: self.ask(Press("", "open_run", self.paint.open)))
        column = QVBoxLayout(self)
        column.setContentsMargins(*look.PANEL_PAD)
        column.setSpacing(4)
        column.addWidget(self.empty)
        column.addWidget(self.list, 1)
        column.addWidget(self.folder)
        self.gap = QWidget()
        column.addWidget(self.gap, 1)
        self.paint_style()

    def css(self) -> str:
        return ROWS

    def _said(self, run) -> str:
        more = "。" + "".join(run_lines(run)) if run.id == self.paint.open else ""
        return f"{run_title(run)}，{run_line(run, self.paint.today)}{more}"

    def cares(self, feed: Feed):
        return feed.runs, feed.run, day_of(feed.facts.now)

    def fill(self, feed: Feed) -> None:
        opened = feed.run != self.paint.open
        self.paint.today, self.paint.open, self.paint.wide = day_of(feed.facts.now), feed.run, self.list.viewport().width()
        self.empty.setVisible(not feed.runs)
        self.list.setVisible(bool(feed.runs))
        self.gap.setVisible(not feed.runs)
        self.folder.setVisible(bool(feed.run))
        self.list.show_rows(list(feed.runs), feed.run)
        if opened:
            self.list.doItemsLayout()                          # 点开的那一趟变高了，下面的往下让
            if feed.run:
                self.list.pick(feed.run)
                self.list.scrollTo(self.list.currentIndex())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.list.viewport().width() != self.paint.wide:
            self.paint.wide = self.list.viewport().width()
            self.list.doItemsLayout()


class DiskPanel(Body):
    """占了多少地方。清之前先列出要清哪几趟，再点一次才清；点下去清的就是列出来的那几趟。"""

    def __init__(self):
        super().__init__()
        self.asking = ()
        self.settled = Settled()                               # 清单刚出来的那一会儿，手还冲着「现在就清」去
        self.words, self.note = Text(face="small"), Text(face="small", ink="text2")
        self.now, self.no, self.yes = Button(t("found_adv.disk_now"), size="small"), Button(t("found_adv.disk_no"), size="small"), Button(size="small")
        self.now.clicked.connect(lambda: self.ask(Press("", "clean_ask")))
        self.no.clicked.connect(lambda: self.ask(Press("", "clean_no")))
        self.yes.clicked.connect(self._yes)
        top, bottom = QHBoxLayout(), QHBoxLayout()
        top.setSpacing(10)
        top.addWidget(self.words, 1)
        top.addWidget(self.now, 0, Qt.AlignmentFlag.AlignTop)
        bottom.setSpacing(8)
        for button in (self.no, self.yes):
            bottom.addWidget(button)
        bottom.addStretch(1)
        column = QVBoxLayout(self)
        column.setContentsMargins(*look.PANEL_PAD)
        column.setSpacing(look.ROW_GAP)
        column.addLayout(top)
        column.addWidget(self.note)
        column.addLayout(bottom)
        self.paint_style()

    def _yes(self) -> None:
        if self.settled:
            self.ask(Press("", "clean_yes", self.asking))

    def cares(self, feed: Feed):
        return feed.disk, feed.asking, feed.cleaning, feed.clean, day_of(feed.facts.now)

    def fill(self, feed: Feed) -> None:
        disk, today, fresh = feed.disk, day_of(feed.facts.now), feed.asking and self.now.hasFocus()
        self.asking = feed.asking
        self.settled.show(feed.asking or None)
        for button in (self.no, self.yes):
            button.setVisible(bool(feed.asking))
        self.now.setVisible(not feed.asking and disk is not None and bool(disk.runs))
        self.now.setEnabled(bool(disk and disk.old) and not feed.cleaning)
        self.now.setToolTip("" if disk and disk.old else t("found_adv.disk_clean"))
        if feed.asking:
            count, some = len(feed.asking), [run_when(name, today) for name, _size in feed.asking[:4]]
            self.words.say(t("found_adv.disk_ask", n=count))
            self.note.say(t("found_adv.disk_list" if count <= 4 else "found_adv.disk_list_more", runs="、".join(some), n=count,
                            size=size_words(sum(size for _name, size in feed.asking))))
            self.yes.setText(t("found_adv.disk_yes", n=count))
            if fresh:
                self.no.setFocus()                              # 清单刚出来，回车先落在「算了」上
            return
        if feed.cleaning or disk is None:
            self.words.say(t("found_adv.disk_busy" if feed.cleaning else "found_adv.disk_reading"))
        else:
            self.words.say(t("found_adv.disk_line", size=size_words(disk.size), n=disk.runs) if disk.runs or disk.kept else t("found_adv.disk_none"))
        rule = t("found_adv.disk_rule" if feed.clean else "found_adv.disk_rule_ask")
        self.note.say(rule + (t("found_adv.disk_kept", n=disk.kept) if disk and disk.kept else t("found_adv.disk_kept_none")))
