"""统计页的三块，扫图、打群落、参加大家的统计。约定见 docs/spec/ui-stats.md，怎么传、怎么算见 stats-cloud.md。

上半截是数的，都在后台叫：读本机记录，或者读大家的汇总，变成一行一行。中间的 desk() 全软件一份，管什么时候数、什么时候传。
下半截是界面，照 desk() 画。网址空着时没有「参加」这一块，也看不到「大家的」和概率图的入口。这里不按任何键。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
import json
from threading import Event
import time

from PySide6.QtCore import QObject, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QListView, QVBoxLayout, QWidget
from ok.ui.qt.kit.layout import FlowLayout
from ok.ui.qt.kit.tabs import TabStrip

from src.kibo import account, consent, data_pack, farm_tally, place_text, snap, stats_cloud as cloud, stats_local as stats
from src.kibo.kibo_marks import is_confirmed
from src.kibo.place_text import MAPS
from src.kibo.records import BEIJING, DEFAULT_PATH, RecordBook
from src.kibo.run_index import day_of
from src.ui import look, panels
from src.ui.panels import Text, say
from src.ui.panels.p_ai import Piece, _paper, _write
from src.ui.panels.p_auto import flying
from src.ui.panels.p_box import Behind, changed_at, when
from src.ui.panels.p_found import List, ROWS, _font, _Paint, day_words
from src.ui.panels.p_set import Ask, put, small, tell
from src.ui.texts import TEXTS
from src.ui.ui_state import Button as Press

# 统计页和「加面板」共用的文字。
WORDS = {k: v for k, v in TEXTS.items() if k.startswith("stats.") or k in ("says.tally", "says.farm", "says.share")}
YES, NO = [f"stats.yes_{n}" for n in range(1, 6)], [f"stats.no_{n}" for n in range(1, 4)]
MADE = {"schema": cloud.SCHEMA, "install": cloud.UNSET, "version": "1", "day": "2026-01-01",
        "maps": {"xysg": {"looked": [1001, 1002, 1003], "found": [[1002, stats.UNNAMED, 1]]}}}         # 编的样子，没有记录时给看
ASK_S = 6 * 3600                       # 大家的一天才算一次，隔这么久再要


def _known(key: str) -> bool:
    return key in panels.WORDS or key in WORDS


def today() -> str:
    return day_of(datetime.now(BEIJING))


# ---- 数：都在后台叫，只算不画 ----
@dataclass(frozen=True)
class Row:
    """列表上的一行。more 是点开以后写的。"""
    id: str
    title: str
    line: str
    more: tuple = ()
    tag: str = ""
    ink: str = "text2"


@dataclass(frozen=True)
class Board:
    """一份数好的。state：ready 能看，nodata 没有刷新资料，never 没跑过图，failed 没数出来，none 大家的还没有，thin 大家的一处一处还不够数、一片一片的网页上有了，offline 没连上，halted 数到一半停了。"""
    state: str
    heads: tuple = ()                  # 每张图一句
    note: str = ""
    lists: dict = field(default_factory=dict)          # place、kibo → 一行一行
    sample: str = ""                   # 最近一天真的会传什么，原文
    whole: str = ""                    # 大家的：网页最上面那两个总数，和这里几处加起来差在哪


def count_mine(halt, hunt=False) -> Board:
    """把本机的记录数一遍。数过的天有存档，一两秒；头一次要读完以前的跑图记录，要一两分钟。开始跑图了 halt 就亮，数完手上这天就停。
    hunt：用户说资料可能有了，没装上的数据包先重装一遍，要十来秒。"""
    data_pack.again() if hunt else data_pack.prepare()              # 刚开软件时可能正在后台展开：等它做完，别说成没有

    def rest():
        if halt.is_set():
            raise InterruptedError
        time.sleep(.005)
    if not any(map(snap.table_for, snap.REGIONS.values())):
        return Board("nodata")
    try:
        days = stats.history(RecordBook().all(), rest=rest)
    except InterruptedError:
        return Board("halted")
    if (summary := cloud.mine(days)) is None:
        return Board("never")
    extra = sum(one.extra for one in stats.tally(days, "图").values())
    sample = cloud.sample([one for one in days if one.day < today()])
    return _board(summary, say("stats.once") + (say("stats.extra", n=extra) if extra else ""), cloud.wire(sample) if sample else "")


def ask_theirs(share, hunt=False) -> Board:
    """要大家的汇总，照本机的刷新资料算。hunt 同上。"""
    data_pack.again() if hunt else data_pack.prepare()
    version = next((table.version for table in map(snap.table_for, snap.REGIONS.values()) if table), "")
    if not version:
        return Board("nodata")
    try:
        summary = share.everyone(version)
    except OSError:
        return Board("offline")
    if summary is None or not summary["whole"][0]:
        return Board("none")
    if not summary["maps"]:                            # 一处一处的都不够，一片一片的够了：网页上已经有数，别说成没有
        return Board("thin", note=say("stats.whole", n=summary["whole"][0], k=summary["whole"][1]) + say("stats.thin_note"))
    looks, found = summary["whole"]
    more = looks > sum(row[1] for rows in summary["maps"].values() for row in rows)
    return _board(summary, say("stats.people", n=summary["people"], day=day_words(summary["made"], today())) + say("stats.once"),
                  whole=say("stats.whole", n=looks, k=found) + (say("stats.whole_more") if more else ""))


def _board(summary, note, sample="", whole="") -> Board:
    """有 whole 的是大家的那份，每一处多写一句机会，和网页上写的一样。"""
    heads = tuple(say("stats.map", map=MAPS.get(region, region), verdict=say(f"stats.v_{one.verdict()}"), **_numbers(one))
                  for region, one in cloud.estimate(summary, "图").items())
    spots = {region: {row["id"]: row for row in table.rows} for region in summary["maps"] if (table := snap.table_for(region))}
    places, kibo = [], []
    for (region, point), one in cloud.estimate(summary).items():
        spot = spots[region][point]
        places.append((one, Row(f"{region}-{point}", place_text.near(region, spot["x"], spot["y"]), say("stats.row", map=MAPS.get(region, region), **_numbers(one)),
                                (say("stats.who", words=snap.words({"kibo": spot["kibo"][:snap.MOST]})), *(_odds(one) if whole else _more(one))), *_tag(one))))
    for name, one in cloud.estimate(summary, "奇波").items():
        kibo.append((one, Row(name, name, say("stats.row_kibo", **_numbers(one)), _more(one), *_tag(one))))
    order = lambda pair: (-pair[0].found, -pair[0].expect, pair[1].id)
    return Board("ready", heads, note, {name: tuple(row for _one, row in sorted(rows, key=order)) for name, rows in (("place", places), ("kibo", kibo))}, sample, whole)


def _number(value) -> str:
    """几只，前面带着空格：大的凑整，小的留一位，再小就说不到 0.1。"""
    return say("stats.tiny") if 0 < value < .1 else f" {round(value)}" if value >= 10 or value == round(value) else f" {value:.1f}"


def _numbers(one) -> dict:
    whole = abs(one.found - round(one.found)) < 1e-6                 # 分不清是哪种的，按几成算，会有零头
    return dict(n=one.looks, k=f" {round(one.found)}" if whole else say("stats.about", n=_number(one.found)), e=_number(one.expect))


def _tag(one) -> tuple:
    verdict = one.verdict()
    return (say(f"stats.v_{verdict}"), {"many": "good", "odd": "warn"}.get(verdict, "text2")) if verdict else ("", "text2")


def _odds(one) -> tuple:
    """大家的一处，点开写的：先照网页的说法写看一次出一只的机会，再和该出的比。"""
    found = round(one.found)
    low, high = cloud.odds(one.looks, found)
    if not found:
        said = say("stats.odds_none", b=cloud.percent(high)) + (say("stats.odds_none_few") if high >= cloud.LOW else "")
    else:
        said = (say("stats.odds_low", b=cloud.percent(high)) if low < 1e-4 else say("stats.odds", a=cloud.percent(low), b=cloud.percent(high))) + \
            (say("stats.odds_few", n=stats.ENOUGH) if found < stats.ENOUGH else say("stats.odds_wide", n=found) if cloud.wide(low, high) else say("stats.odds_each", n=round(one.looks / found)))
    return said, *(line for line in _more(one) if line != say("stats.little"))


def _more(one) -> tuple:
    told, times = {kind: n for kind, n in one.kinds.items() if n >= .5}, one.times()
    names = "、".join(f"{kind} {round(n)}" + (f"（{say(f'stats.v_{verdict}')}）" if (verdict := one.verdict(kind)) else "") for kind, n in sorted(told.items(), key=lambda pair: -pair[1]))
    return (*([say("stats.kinds", n=round(sum(told.values())), names=names)] if told else []),
            say("stats.little") if times is None else say(f"stats.odd_{'many' if times[1] > 1 else 'few'}") if one.verdict() == "odd" else say("stats.range", a=f"{times[0]:.1f}", b=f"{times[2]:.1f}"))


def wrong_today(marks) -> tuple:
    """(哪一天, 今天看错了的标记编号)：用户说过的、软件后来认定的，连同算成同一只的那几个。"""
    with marks.lock:
        marks.ensure_day()
        gone = {one["id"] for one in (*marks.data["deleted"], *(one for one in marks.data["marks"] if one.get("doubt"))) if one.get("id")}         # 很早以前删的只记了位置，没有编号
        gone |= {one["id"] for one in marks.data["marks"] if one.get("taken_on_word") and not is_confirmed(one)}          # 没看清的，他点了「抓到了」又改回来：那一条不能留着
        return marks.data["day"], gone | {one["id"] for one in marks.data["marks"] if one.get("same_as") in gone}


def may_ask() -> bool:
    """能不能主动问他参不参加：有这件事，他以前也没点过头。点过又收回的不再问。"""
    return cloud.opened() and not consent.ever(cloud.KIND)


def enough(first, last) -> bool:
    """从哪天到哪天的记录，够不够装一包。只在本机数，编号用 0 顶着，不联网。要读盘，放后台。"""
    return cloud.sample(cloud.gather(first, last)) is not None


def _lacks(board) -> bool:
    return board is not None and board.state == "nodata"


# ---- 什么时候数、什么时候传 ----
def count_farm(halt, share=None):
    """读旧记录和重算间隔只在后台。share 是正翻着「看看会传什么」时才给的：找会传的那一包要翻每趟的记录，打着群落时不能一遍遍地翻。"""
    farm_tally.import_once(stop=halt.is_set)
    if halt.is_set():
        return None
    return farm_tally.history(), share and share.farm_sample()


class Desk(QObject):
    """全软件一份，用 desk() 拿。数过的、要来的都记在这里，这两块翻走、拿出去、换主题重造，照着再画一遍就行。慢的都放后台。"""
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.farming, self.farm_stamp, self.farm, self.sample, self.sampling = Behind(), None, None, None, False
        self.mine = self.theirs = None                 # Board。还没有是 None
        self.stamp, self.asked, self.halt = None, float("-inf"), Event()
        self.hunt = False                              # 下一次数以前，先把没装上的数据包重装一遍
        self.counting, self.asking, self.sending = Behind(), Behind(), Behind()
        self.share = cloud.Share(cloud.web(cloud.ADDRESS)) if cloud.opened() else None

    def beat(self, busy: bool) -> None:
        """外壳每一拍叫一次，这两块没露出来也叫。busy 是软件手上有事（跑图、读背包、量鼠标）：不数，也不传，免得拖慢它。"""
        self.halt.set() if busy else self.halt.clear()
        if self.share is None:
            return
        self.share.tidy()
        if self.on or self.share.state().farm:
            from src.kibo.map_service import MapService
            self.share.wrong(*wrong_today(MapService.instance().kibo_marks))
        if not busy and not self.sending.busy and self.share.due():
            self.sending.run(lambda: self.share.work, self._sent)

    @property
    def on(self) -> bool:
        return self.share is not None and self.share.state().on

    def _sent(self, _got) -> None:
        self.changed.emit()

    def count(self, feed) -> None:
        """「我这里的」露在眼前时每一拍叫：又跑完一趟、又多了发现，就重新数。"""
        stamp = feed.runs[:1], changed_at(DEFAULT_PATH)
        if stamp != self.stamp and not self.counting.busy and not self.halt.is_set():
            self.stamp, hunt, self.hunt = stamp, self.hunt, False
            self.counting.run(lambda: partial(count_mine, self.halt, hunt), self._counted)

    def count_farm(self, sample=False):
        """sample：连会传的那一包也找来。翻开看过一次的，以后都跟着找：两块同时露着，一块要、一块不要，会来回重数。"""
        self.sampling |= sample
        share = self.share if self.sampling else None
        stamp = account.at().version, changed_at(farm_tally.PATH), changed_at(DEFAULT_PATH), today(), share and share.state().farm
        if self.farm_stamp and self.farm_stamp[0] != stamp[0]:
            self.farm = self.sample = None
        if stamp != self.farm_stamp and not self.farming.busy and not self.halt.is_set():
            self.farm_stamp = stamp
            self.farming.run(lambda: partial(count_farm, self.halt, share), self._farm_done)

    def _farm_done(self, got):
        if not self.farm_stamp or self.farm_stamp[0] != account.at().version:
            self.farm_stamp = self.farm = self.sample = None
        elif got is None and self.halt.is_set():
            self.farm_stamp = None
        else:
            self.farm, self.sample = got or (farm_tally.Report(notice=say("farm.failed")), None)
        self.changed.emit()

    def recount(self) -> None:
        self.hunt = _lacks(self.mine)
        self.stamp = self.mine = None
        self.changed.emit()

    def data_came(self) -> None:
        """刚有了游戏数据：写着没有资料的重数。正数着的不用管，它自己等展开完才数。"""
        if _lacks(self.mine):
            self.recount()
        if _lacks(self.theirs):
            self.ask(again=True)

    def _counted(self, got) -> None:
        if got is not None and got.state == "halted":
            self.stamp = None                          # 停下来以后接着数
        else:
            self.mine = got or Board("failed")
        self.changed.emit()

    def ask(self, again: bool = False) -> None:
        """「大家的」露在眼前时叫。"""
        if self.on and not self.asking.busy and (again or time.monotonic() - self.asked > ASK_S):
            hunt = again and _lacks(self.theirs)
            self.asked, self.theirs = time.monotonic(), None if again else self.theirs
            self.asking.run(lambda: partial(ask_theirs, self.share, hunt), self._got)

    def _got(self, got) -> None:
        self.theirs = got or Board("offline")
        self.changed.emit()


_desk: Desk | None = None
_busy = False                                          # 外壳上一拍说的：软件手上有没有事


def desk() -> Desk:
    global _desk
    if _desk is None:
        _desk = Desk()
    return _desk


def data_came() -> None:
    if _desk is not None:
        _desk.data_came()


def beat(busy: bool) -> None:
    """外壳每一拍叫一次。网址空着、也没翻开过这一页，就什么都不用做，连 desk 都不造。翻开过的要叫：正数着就去跑图了，只有这一句能让它停。"""
    global _busy
    _busy = busy
    if _desk is not None or cloud.opened():
        desk().beat(busy)


def settled() -> bool:
    """该传的都传完了没有，挂机单子关机以前问。没参加的、那边叫过会儿再来的都算完了：下次打开接着传。"""
    return _desk is None or _desk.share is None or not (_desk.sending.busy or _desk.share.due())


# ---- 界面 ----
class RowPaint(_Paint):
    """每行两句，后面可以挂一个小牌子；点开的那行，下面接着写细的。"""

    def __init__(self):
        super().__init__()
        self.open, self.wide = "", 0

    def _tall(self, metrics, one) -> int:
        return metrics.boundingRect(QRect(0, 0, max(40, self.wide - 28), 10 ** 5), int(Qt.TextFlag.TextWordWrap), "\n".join(one.more)).height()

    def sizeHint(self, option, index) -> QSize:
        one = index.model().rows[index.row()]
        return QSize(0, self.TALL + (self._tall(QFontMetrics(_font(option.font, "small")), one) + 12 if one.more and one.id == self.open else 0))

    def paint(self, painter, option, index) -> None:
        one, rect = index.model().rows[index.row()], option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.under(painter, rect)
        self.back(painter, option)
        half = QRect(rect.left() + 10, rect.top() + 6, rect.width() - 20, self.TALL // 2 - 6)
        self.line(painter, half.translated(0, half.height()), one.line, "note", "text2")
        if one.tag:                                    # 只占上面那行，窄的时候下面的数不被挤掉
            half.setRight(half.right() - self.tag(painter, half, one.tag, one.ink))
        self.line(painter, half, one.title, "panel", "text")
        if one.more and one.id == self.open:
            painter.setFont(_font(option.font, "small"))
            painter.setPen(QColor(look.color("text2")))
            painter.drawText(QRect(rect.left() + 10, rect.top() + self.TALL, self.wide - 28, rect.height() - self.TALL),
                             int(Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignTop), "\n".join(one.more))
        painter.restore()


def make_list(name: str, press) -> List:
    paint = RowPaint()
    made = List(paint, lambda one: "，".join(filter(None, (one.title, one.line, one.tag))) + ("。" + "".join(one.more) if one.id == paint.open else ""), name)
    paint.setParent(made)
    made.setMinimumHeight(56)
    made.setLayoutMode(QListView.LayoutMode.SinglePass)
    made.pressed_row.connect(press)
    return made


def tabs(act, *names) -> TabStrip:
    strip = TabStrip()
    for name in names:
        strip.add_tab(name, say(f"stats.{name}")).setAccessibleName(say(f"stats.{name}"))
    strip.set_current(names[0])
    strip.current_changed.connect(act)
    return strip


def row_of(*widgets) -> QWidget:
    """一排按钮，窄了自己换行。"""
    line = QWidget()
    flow = FlowLayout(line, spacing=8)
    for widget in widgets:
        flow.addWidget(widget)
    return line


class TallyPanel(Piece):
    """看过几次、出过几只、按游戏里定的概率该出几只。一处一行，出过的在前，点开看细的；也能按奇波看。参加了的还能看大家的。"""

    def __init__(self):
        super().__init__(gap=6)
        self.whose, self.by, self.open_, self._drawn = "mine", "place", "", None
        self.big, self.sub = Text(face="line"), Text(face="small", ink="text2")
        self.heads, self.note, self.few = Text(face="body"), Text(face="note", ink="text3"), Text(face="small", ink="text2")
        self.whole = Text(face="small", ink="text2")
        self.who, self.how = tabs(partial(self._turn, "whose"), "mine", "theirs"), tabs(partial(self._turn, "by"), "place", "kibo")
        self.again = small("", self._again)
        self.list, self.gap = make_list(say("stats.tally"), self._press), QWidget()
        for one in (self.big, self.sub, self.heads, self.whole, self.note, row_of(self.who, self.how), self.few, row_of(self.again)):
            self.box.addWidget(one)
        self.box.addWidget(self.list, 1)
        self.box.addWidget(self.gap, 1)
        desk().changed.connect(self.sync)
        self.paint_style()

    def css(self) -> str:
        return super().css() + ROWS

    def land(self) -> QWidget:
        return next((one for one in (self.list, self.again) if one.isVisible()), self)

    # ---- 点了以后 ----
    def _turn(self, what: str, key: str) -> None:
        setattr(self, what, key)
        self.open_ = ""
        self.sync()

    def _press(self, one) -> None:
        self.open_ = "" if self.open_ == one.id else one.id
        self.sync()

    def _again(self) -> None:
        desk().ask(again=True) if self.whose == "theirs" else desk().recount()
        self.sync()

    # ---- 照着现在的样子画 ----
    def _now(self) -> tuple:
        """(那一份, 一句话, 小字)。能看的时候后两样是空的。"""
        d = desk()
        board = d.theirs if self.whose == "theirs" else d.mine
        if board is not None and board.state == "ready":
            return board, "", ""
        name = board.state if board is not None else "asking" if self.whose == "theirs" else "flying" if d.halt.is_set() else "counting"
        why = data_pack.why() if name == "nodata" else board.note if board is not None else ""       # 没有资料的写真正的缘故：地方不够、包坏了、被占着
        return board, say(f"stats.{name}"), why or (say(f"stats.{name}_note") if _known(f"stats.{name}_note") else "")

    def draw(self) -> None:
        d = desk()
        if not d.on and self.whose == "theirs":
            self.whose = "mine"                                    # 不参加了，大家的也就看不到了
        if self.isVisible():                                       # 藏着的外壳不喂，手上是旧的：它也叫人数的话，两页上各一块会来回数个没完
            d.beat(_busy or flying(self.fed))                      # 读背包、量一次鼠标的时候跑图任务没在跑，外壳说忙就是忙
            d.ask() if self.whose == "theirs" else d.count(self.fed)
        put(self.who, self.whose)
        board, big, sub = self._now()
        drawn = board, big, sub, self.whose, self.by, self.open_, d.on, self.size().toTuple(), self.list.viewport().width(), look.color("text")
        if drawn == self._drawn:
            return
        self._drawn = drawn
        ready = board is not None and board.state == "ready"
        rows = board.lists[self.by] if ready else ()
        for label, words in ((self.big, big), (self.sub, sub), (self.heads, "\n".join(board.heads) if ready else ""), (self.note, board.note if ready else ""), (self.whole, board.whole if ready else ""),
                             (self.few, "" if not ready else say("stats.some_few" if any(one.tag for one in rows) else "stats.too_few"))):
            label.say(words)
        self.who.setVisible(d.on)
        self.how.setVisible(ready)
        self.again.setText(say("stats.ask_again" if self.whose == "theirs" else "stats.recount"))
        self.again.setVisible(board is not None and board.state in ("nodata", "failed", "offline"))
        paint, wide = self.list.itemDelegate(), self.list.viewport().width()
        moved = (paint.open, paint.wide) != (self.open_, wide)
        paint.open, paint.wide = self.open_, wide
        self.list.setUniformItemSizes(not self.open_)
        self.list.show_rows(list(rows), self.open_)
        if moved:
            self.list.doItemsLayout()
        self.list.viewport().update()
        self.list.setVisible(ready)
        self.gap.setVisible(not ready)
        for spare in (self.whole, self.note, self.few):                        # 矮得放不下的时候，先收起不要紧的，列表至少露出一行
            if self.box.minimumHeightForWidth(self.width()) <= self.height():
                break
            spare.hide()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.isVisible():
            self.sync()


def farm_line(code):
    d = desk()
    d.count_farm()
    count = d.farm and d.farm.families.get(farm_tally.BASE.get(code))
    return say("farm.line", n=f"{count.since:,}") if count and count.since else ""


class FarmPanel(Piece):
    """自己的群落账，不用点头，网址没填也能看。"""

    def __init__(self):
        super().__init__(gap=5)
        self.box.addWidget(Text(say("farm.equal"), "small", "text2"))
        self.lines = Text()
        column = self.roll()
        column.addWidget(self.lines)
        column.addStretch()
        self.lines.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByKeyboard | Qt.TextInteractionFlag.TextSelectableByMouse)
        desk().changed.connect(self.sync)
        self.paint_style()

    def draw(self):
        d = desk()
        if self.isVisible():
            d.count_farm()
        if d.farm is None:
            self.lines.say(say("farm.wait"))
            return
        rows = [say("farm.count", name=farm_tally.NAMES[code], n=f"{c.kills:,}", hits=f"{c.hits:,}", since=f"{c.since:,}")
                + (say("farm.first", n=f"{c.first:,}", hits=f"{c.luck:,}") if c.first or c.luck else "")
                for code, c in sorted(d.farm.families.items(), key=lambda item: -item[1].kills) if c.kills or c.hits or c.first or c.luck]
        if not rows:
            rows.append(say("farm.none"))
        if d.farm.unknown:
            rows.append(say("farm.unplaced", kinds="、".join(f"{k} {n} 只" for k, n in d.farm.unknown.items())))
        self.lines.say("\n".join(filter(None, (d.farm.notice, say("farm.note"), *rows))))


class SharePanel(Piece):
    """参加大家的统计。默认关；打开之前逐条写会传什么、不会传什么，给看原文，自己打勾才开始。开着的时候写传到哪天了，能停、能看传过的、能全部删掉。"""

    def __init__(self):
        super().__init__()
        self.view, self.open_ = "", ""                 # view：see 会传什么、sent 传过什么、one 看某一天的
        self.asked = False                             # 从首页点「参加」过来的，还没打勾
        self.big, self.sub, self.warn = Text(face="line"), Text(face="small", ink="text2"), Text(face="small", ink="warn")
        self.question, self.list, self.paper, self.low = Ask(), make_list(say("stats.sent"), self._press), _paper(), QWidget()
        self.paper.setAccessibleName(say("stats.raw"))
        self.paper.setMinimumHeight(56)
        for one in (self.big, self.sub, self.warn, self.question):
            self.box.addWidget(one)
        column = self.roll()
        self.area = self.box.itemAt(self.box.count() - 1).widget()
        self._make_terms(column)
        self.farm_terms = Text(say("farm.terms"), "small")
        self.farm_sample, self.farm_raw = Text(face="small", ink="text2"), _paper(120)
        self.farm_raw.setAccessibleName(say("stats.raw"))
        farm_column = self.roll()
        self.farm_area = self.box.itemAt(self.box.count() - 1).widget()
        for widget in (self.farm_terms, self.farm_sample, self.farm_raw):
            farm_column.addWidget(widget)
        farm_column.addStretch()
        for one in (self.list, self.paper):
            self.box.addWidget(one, 1)
        self.step = Text(say("stats.step"), "small", "warn")
        self.box.addWidget(self.step)
        self.agree = QCheckBox(say("stats.agree"))     # 不跟着上面的滚，多窄都看得见
        self.agree.clicked.connect(lambda _on: self.sync())
        self.box.addWidget(self.agree)
        self.farm_agree = QCheckBox(say("farm.agree"))
        self.farm_agree.clicked.connect(lambda _on: self.sync())
        self.box.addWidget(self.farm_agree)
        self.see, self.sent = small(say("stats.see"), lambda: self.turn("see")), small(say("stats.sent"), lambda: self.turn("sent"))
        self.quit, self.join = small(say("stats.quit"), self._quit), small(say("stats.join"), self._join, "primary")
        self.shut = small("", self._shut)
        self.renew, self.erase = small(say("stats.renew"), self._renew), small(say("stats.erase"), self._erase)
        self.chart = small(say("stats.chart"), lambda: self.ask(Press("", "see_chart")))      # 没参加的也能看，用浏览器打开
        self.farm_chart = small(say("farm.chart"), lambda: self.ask(Press("", "see_farm")))
        self.farm_see = small(say("farm.see"), lambda: self.turn("farm"))
        self.farm_quit = small(say("farm.quit"), self._quit_farm)
        self.foot = row_of(self.shut, self.join, self.see, self.farm_see, self.chart, self.farm_chart, self.sent,
                           self.quit, self.farm_quit, self.renew, self.erase)
        self.box.addWidget(self.foot)
        self.box.addWidget(self.low, 1)                # 平时按钮紧挨着上面的字，空的在最下面
        desk().changed.connect(self.sync)
        self.paint_style()

    def _make_terms(self, column) -> None:
        """打勾之前要看清的几样。改了哪一条、给谁看变了，consent.KINDS 里的版本号要加一。"""
        pair = QHBoxLayout()
        pair.setSpacing(16)
        for title, keys in (("stats.yes", YES), ("stats.no", NO)):
            side = QVBoxLayout()
            side.setSpacing(4)
            side.addWidget(Text(say(title), "panel"))
            side.addWidget(Text("\n".join(f"· {say(key)}" for key in keys), "small", "text" if title == "stats.yes" else "text2"))
            side.addStretch(1)
            pair.addLayout(side, 1)
        self.sample, self.raw = Text(face="small", ink="text2"), _paper(120)
        self.raw.setAccessibleName(say("stats.raw"))
        column.addLayout(pair)
        for one in (Text(say("stats.where"), "small", "text2"), self.sample, self.raw, Text(say("stats.legend"), "note", "text3")):
            column.addWidget(one)
        column.addStretch(1)

    def css(self) -> str:
        return super().css() + ROWS

    def land(self) -> QWidget:
        return next((one for one in (self.shut, self.see) if one.isVisible()), self)

    # ---- 点了以后 ----
    def turn(self, view: str) -> None:
        was, self.view, self.asked = self.view, view, False
        self.farm_agree.setChecked(False)
        self.agree.setChecked(False)                   # 每次都要重新打勾，不替人留着
        self.question.drop()
        self.sync()
        there = {"farm": self.shut, "see": self.shut, "sent": self.list if self.list.isVisible() else self.shut, "one": self.shut}.get(view) or {"farm": self.farm_see, "see": self.see, "sent": self.sent}.get(was)
        if there is not None and there.isVisible():
            there.setFocus()
            QTimer.singleShot(40, self, partial(self._back_to, there))

    def _back_to(self, button) -> None:
        """这一块刚变高，最下面的勾和按钮可能掉到窗口外面了。等台面排好，请它滚过去。"""
        if button.hasFocus():
            self.seek.emit(self.foot if button is self.agree else button)         # 勾下面就是「开始参加」，两样都要看得见

    def lead(self, tick: bool) -> None:
        """从首页那句话带过来的：翻开会传什么。tick：他点的是「参加」，把手放到要打的勾上。勾得他自己打，「开始参加」也得他自己点。"""
        self.turn("see")
        if tick and self.agree.isVisible():
            self.asked = True
            self.sync()
            self.agree.setFocus()
            QTimer.singleShot(40, self, partial(self._back_to, self.agree))

    def _shut(self) -> None:
        no = self.view == "see" and not desk().on
        self.turn("sent" if self.view == "one" else "")
        if no:                                         # 自己看完说了不，首页就不用再问他
            self.ask(Press("", "share_no", True))

    def _press(self, one) -> None:
        self.open_ = one.id
        self.turn("one")

    def _join(self) -> None:
        farming = self.view == "farm"
        if self.view not in ("farm", "see") or not (self.farm_agree if farming else self.agree).isChecked():
            return
        done = consent.agree(cloud.FARM_KIND if farming else cloud.KIND)
        self.turn("" if done else self.view)
        tell(self, say("stats.joined" if done else "stats.unsaved"))

    def _quit_farm(self):
        done = consent.withdraw(cloud.FARM_KIND)
        self.turn("")
        tell(self, say("farm.quit_done" if done else "stats.unsaved"))

    def _quit(self) -> None:
        consent.withdraw(cloud.KIND)
        self.turn("")
        tell(self, say("stats.quit_left" if desk().share.state().sent else "stats.quit_done"))

    def _renew(self) -> None:
        def go():
            desk().share.renew()
            tell(self, say("stats.renewed"))
        self.question.ask(say("stats.renew_ask"), say("stats.renew_yes"), say("set.no"), go, self.sync, self.renew)
        self.sync()

    def _erase(self) -> None:
        def go():
            desk().share.forget()
            self.turn("")
            tell(self, say("stats.erase_asked"))
        self.question.ask(say("stats.erase_ask", n=len({one.day for one in desk().share.sent()})), say("stats.erase_yes"), say("set.no"), go, self.sync, self.erase)
        self.sync()

    # ---- 照着现在的样子画 ----
    def draw(self) -> None:
        d = desk()
        if self.isVisible():
            d.beat(_busy or flying(self.fed))
        if d.share is None:                            # 网址空着：外壳不该摆出这一块，摆出来了也什么都不露
            for one in (self.big, self.sub, self.warn, self.question, self.area, self.list, self.paper, self.step, self.agree, self.farm_area, self.farm_agree, self.foot):
                one.hide()
            return
        state, rows, asking = d.share.state(), d.share.sent(), not self.question.isHidden()
        if self.view in ("sent", "one") and not rows:
            self.view = ""
        view = self.view
        title = ("farm.both" if state.on else "farm.active") if state.farm else ("stats.on" if state.on else "stats.off")
        self.big.say("" if view else say(title))
        self.sub.say(self._sub(state, view))
        self.warn.say("" if view else say("farm.changed") if consent.outdated(cloud.FARM_KIND) else
                      say("stats.changed") if consent.outdated(cloud.KIND) else "")
        farming = view == "farm"
        self.farm_area.setVisible(farming)
        self.farm_agree.setVisible(farming and not state.farm)
        if farming:
            d.count_farm(sample=True)
            packet = d.sample or dict(schema=cloud.FARM_SCHEMA, day="2026-01-01", farm=[["500043", 750, 12, [[370, "异色", 1, "again"]]]], version="1")
            self.farm_sample.say(say("farm.preview" if d.sample else "farm.made"))
            _write(self.farm_raw, cloud.wire(dict(packet, install=cloud.UNSET)))
        self.quit.setText(say("farm.quit_map" if state.farm else "stats.quit"))
        self.area.setVisible(view == "see")
        self.agree.setVisible(view == "see" and not state.on)
        self.step.setVisible(self.asked and view == "see" and not state.on and not self.agree.isChecked())
        if view == "see":
            self._draw_sample(d)
        self._draw_sent(rows, view, asking)
        self.low.setVisible(not view or asking)
        for button, shown in ((self.see, not view), (self.chart, not view), (self.sent, not view and bool(rows)), (self.quit, not view and state.on), (self.join, view == "see" and not state.on or farming and not state.farm),
                              (self.farm_see, not view), (self.farm_chart, not view), (self.farm_quit, not view and state.farm),
                              (self.shut, bool(view) and not asking), (self.renew, view == "sent" and (state.on or state.farm) and not asking), (self.erase, view == "sent" and not asking)):
            button.setVisible(shown)
        self.shut.setText(say("stats.not_now" if view == "see" and not state.on else "stats.back" if view == "one" else "stats.shut"))
        self.join.setEnabled((self.farm_agree if farming else self.agree).isChecked())
        self.foot.setVisible(not asking)

    def _sub(self, state, view: str) -> str:
        if view == "sent":
            return "" if not self.question.isHidden() else say("stats.sent_note", n=cloud.KEEP_DAYS)
        if view:
            return ""
        why = say(f"stats.why_{state.why}" if _known(f"stats.why_{state.why}") else "stats.why_odd")
        if state.erasing:
            return say("stats.erase_stuck", why=why, when=when(state.next)) if state.why else say("stats.erasing")
        if state.farm and not state.on and not state.queued and not state.sent:
            return say("farm.found_only")
        if not state.on and not state.farm:
            return say("stats.off_left", n=state.sent) if state.sent else say("stats.off_note")
        if state.why and state.queued:
            return say("stats.stuck", n=len(state.queued), why=why, when=when(state.next))
        if state.queued:
            return say("stats.queued", n=len(state.queued))
        if state.refused:
            return say("stats.refused", day=day_words(desk().share.sent()[0].day, today()), why=say(f"stats.why_{state.refused}"))
        return say("stats.last", day=day_words(state.last, today()), n=state.sent) if state.sent else say("stats.on_first")

    def _draw_sample(self, d) -> None:
        """最近一天真的会传什么。没数过就先去数。"""
        if self.isVisible():
            d.count(self.fed)
        board = d.mine
        if board is None and not d.halt.is_set():
            self.sample.setText(say("stats.sample_wait"))
            _write(self.raw, "")
            return
        text = board.sample if board is not None else ""
        packet = json.loads(text) if text else MADE
        maps = "，".join(say("stats.sample_map", map=MAPS.get(region, region), n=len(one["looked"]), k=len(one["found"])) for region, one in packet["maps"].items())
        self.sample.setText(say("stats.sample", day=day_words(packet["day"], today()), maps=maps) if text else say("stats.sample_made"))
        if not self.raw.toPlainText():                 # 头一次数好要等一会儿，这一块跟着又长高一截，勾和按钮会再掉出去一次
            held = next((one for one in (self.agree, self.shut) if one.hasFocus()), None)
            if held is not None:
                QTimer.singleShot(40, self, partial(self._back_to, held))
        _write(self.raw, cloud.wire(packet))

    def _draw_sent(self, rows, view: str, asking: bool) -> None:
        self.list.setVisible(view == "sent" and not asking)
        self.paper.setVisible(view == "one")
        if view == "sent":
            self.list.show_rows([Row(f"{i}-{one.day}", day_words(one.day, today()), say("stats.sent_refused", why=say(f"stats.why_{one.why}")) if one.why else
                                     say("farm.sent" if one.farm else "stats.sent_row", n=one.points, k=one.found), tag=say("stats.sent_see"), ink="accent_text") for i, one in enumerate(rows)])
        elif view == "one":
            one = next((one for i, one in enumerate(rows) if f"{i}-{one.day}" == self.open_), None)
            _write(self.paper, one.text or say("stats.sent_old") if one is not None else "")
