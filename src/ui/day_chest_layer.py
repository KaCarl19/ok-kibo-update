"""大地图上「每日宝箱在哪」：每天换地方的那几十处，今天各看过没有。从「每天刷新」的「看在哪」进来才画。
在哪、今天怎么样全问 chest_book，自己不记账，不读画面，不产生键鼠输入。约定见 docs/spec/daily.md。"""
import logging
from math import dist
from time import monotonic

from ok.ui.qt.kit import Button, Label
from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget

from src.kibo import chest_book
from src.kibo.chest_book import FAILED, MAYBE, MIMIC, MIMIC_ONLY, NONE, OPENED, SEEN, UNSURE
from src.kibo.goto import REGIONS
from src.kibo.place_text import MAPS
from src.ui import actions
from src.ui.chest_layer import _dot, _word
from src.ui.texts import t

logger = logging.getLogger(__name__)
ICON = "UI/Atlas/MapNode/tex_icon_mapnode_box.png"       # 和「找宝箱」用的不是一个：两样一起画着也分得开
LOOK_MS, AGAIN_S = 1000, .5          # 隔这么久看一眼账变没变；账正被别的程序占着，至少隔这么久再读
SIZE, CLOSE = 26, 1.3                # 图标多大（屏幕像素）；离多近算点中，是半径的几倍
LEFT, THERE, UNCLEAR, SPECIAL, SHUT, OVER = "left", "there", "unclear", "special", "shut", "over"
STATES = {SEEN: THERE, OPENED: "opened", NONE: "none", MIMIC: "mimic", UNSURE: UNCLEAR, FAILED: UNCLEAR}
# 画成什么 → (右下角的字, 字的底色, 圈的颜色, 图标多浓, 多大)。每一种的字都不一样，不光靠颜色和浓淡分
MARKS = {LEFT: ("", "", "#FFD167", 1., 1.), THERE: ("有", "#15803D", "#4ADE80", 1., 1.25), UNCLEAR: ("?", "#8A5A00", "#FF9A35", .9, 1.),
         SPECIAL: ("奇", "#8A5A00", "#FF9A35", .9, 1.),
         "opened": ("✓", "#15803D", "", .6, .85), "none": ("无", "#4B5563", "", .6, .85), "mimic": ("怪", "#B42318", "", .6, .85), OVER: ("齐", "#4B5563", "", .6, .85),
         SHUT: ("×", "#4B5563", "", .4, .75)}
SAYS = {SEEN: "daily.spot_seen", OPENED: "daily.spot_opened", NONE: "daily.spot_none", MIMIC: "daily.spot_mimic", UNSURE: "daily.spot_unsure", FAILED: "daily.spot_failed"}
WHYS = {"在首领的领地里": "daily.shut_boss", "在禁飞区里": "daily.shut_zone", "在山洞里，从旁边也飞不进去": "daily.shut_cave", "头顶有东西盖着，从旁边也飞不进去": "daily.shut_roof",
        "旁边没有落脚的地方": "daily.shut_foot", "像是裹在石头里，要先看过画面": "daily.shut_stone"}          # 随包文件里写的 → 说给人听的


def shut(spot, leave: bool) -> str:
    """软件捡宝箱为什么不去这一处，去得了是空串。和 chest_book.tally 的 reach 数得一样。"""
    if spot.closed:
        return t(WHYS.get(spot.closed, "daily.shut_other"))
    if leave and spot.kind == MIMIC_ONLY:
        return t("daily.shut_mimic")
    return ""


class DayChestLayer(QObject):
    """on 是画不画，picked 是点着的那一处的编号。"""
    changed = Signal()                         # 画不画、哪张图、账、「碰到宝箱怪」怎么办，变了一样

    def __init__(self, canvas, parent=None):
        super().__init__(parent)
        self.canvas, self.on, self.picked, self.tally = canvas, False, None, None
        self.others = {}                       # 别的图还有几处没看：{图: 几处}，看完了的不在里头
        self._key = self._told = self._held = None
        self._again = 0.                       # 上一回没读出来的话，几时才再读
        self._rows, self._stamps = {}, {}
        self.timer = QTimer(self)              # 软件正在捡、换了号、过了凌晨 4 点，地图自己不一定重画
        self.timer.setInterval(LOOK_MS)
        self.timer.timeout.connect(self.look)

    # ---- 今天怎么样 ----
    @property
    def rows(self) -> dict:
        """{编号: (哪一处, 画成什么, 为什么去不了)}。文件变了、过了凌晨 4 点、换了图、改了「碰到宝箱怪」，才重新读。"""
        region, leave = self.canvas.region, actions.mimic() == "leave"
        key = region, chest_book.stamp(), leave
        held = region, key[1][-1]              # 手里这一份是哪张图、哪一天的
        if key != self._key and (held != self._held or monotonic() >= self._again):
            try:
                self._fill(region, leave, strict=True)
                self._key = key
            except OSError:                    # 正被别的程序占着：先照旧，过一会儿再读
                logger.warning("今天去过哪几处一时读不出来，过一会儿再读", exc_info=True)
                self._again = monotonic() + AGAIN_S
                if held != self._held:         # 换了图、过了凌晨 4 点，旧的不能用，先当一处都没看过
                    self._fill(region, leave, strict=False)
                    self._key = None
            self._held = held
        return self._rows

    def _fill(self, region, leave, strict) -> None:
        spots, tally = chest_book.known(region, strict=strict), chest_book.tally(region, leave=leave, strict=strict)
        left = {spot.id for spot in chest_book.todo(region, leave=leave, strict=strict)}
        others = {other: n for other in REGIONS if other != region and (n := chest_book.tally(other, leave=leave, strict=strict).left)}
        self.tally, self.others, self._rows = tally, others, {}
        for spot in spots:
            why = shut(spot, leave)
            sign = SPECIAL if chest_book.by_special(spot.state, spot.why) else STATES.get(spot.state)
            self._rows[spot.id] = spot, sign or (LEFT if spot.id in left else SHUT if why else OVER), why

    def look(self) -> None:
        if self.on and self.canvas.isVisible():
            self.rows
            if self._key != self._told:
                self._tell()

    def draw(self, on: bool) -> None:
        self.on = on and chest_book.READY
        self.timer.start() if self.on else self.timer.stop()
        if self.on:
            self.rows
        self._tell()

    def _tell(self) -> None:
        self._told = self._key
        self.changed.emit()
        self.canvas.update()

    def words(self, id: int) -> str:
        """这一处今天怎么样。没看过的只能说可能。"""
        spot, sign, why = self.rows[id]
        if spot.state:
            known = spot.state == MIMIC and spot.why and any(mark.get("mimic") == id for mark in self.canvas.service.kibo_marks.marks(spot.region))          # 他自己走过去认准了是特殊的，账上那句「没看清是不是特殊的」没人改
            said = t("daily.spot_special" if sign == SPECIAL else SAYS[spot.state], at=f"{spot.at:%H:%M}")
            return said + (t("daily.spot_wont", why=why) if why and spot.state == SEEN else f"{spot.why}。" if spot.state == MIMIC and spot.why and not known else "")          # 宝箱怪没看成是不是特殊的，写明为什么
        always = spot.kind == MIMIC_ONLY
        if sign == OVER:
            return t("daily.spot_over")
        return t("daily.spot_always" if always else "daily.spot_maybe") + (t("daily.spot_wont", why=why) if why else t("daily.spot_left"))

    # ---- 点 ----
    def at(self, pos):
        """鼠标底下最近的一处，没有是 None。"""
        near = [(far, id) for id, (spot, sign, _why) in (self.rows if self.on else {}).items()
                if (far := dist(((here := self.canvas._screen(spot.x, spot.y)).x(), here.y()), (pos.x(), pos.y()))) <= self._size(sign) / 2 * CLOSE]
        return self.rows[min(near)[1]][0] if near else None

    def tap(self, pos) -> bool:
        """点中了哪一处，交给下面那一条去说。没点中是假。"""
        spot = self.at(pos)
        if spot is None or self.canvas.go is None or self.canvas.map_data() is None:
            return False
        self.canvas.follow = False
        self.canvas.go.pick(spot.region, spot.x, spot.y, day=spot)
        return True

    def pick(self, id) -> None:
        self.picked = id
        self.canvas.update()

    # ---- 画 ----
    def _size(self, sign) -> int:
        return round(SIZE * MARKS[sign][4] * (.8 if self.canvas.zoom < .1 else 1.))

    def paint(self, painter) -> None:
        """一处都不省。淡的先画，醒目的压在上面。"""
        if not self.on:
            return
        painter.save()
        try:
            painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
            for id, (spot, sign, _why) in sorted(self.rows.items(), key=lambda row: (MARKS[row[1][1]][3], MARKS[row[1][1]][4])):
                at = self.canvas._screen(spot.x, spot.y)
                if self.canvas.rect().adjusted(-SIZE, -SIZE, SIZE, SIZE).contains(at.toPoint()):
                    pix = self._stamp(sign, painter.device().devicePixelRatioF())
                    painter.drawPixmap(at - QPointF(pix.deviceIndependentSize().width() / 2, pix.deviceIndependentSize().height() / 2), pix)
                    if id == self.picked:
                        painter.setBrush(Qt.BrushStyle.NoBrush)
                        painter.setPen(QPen(QColor("white"), 2.5))
                        painter.drawEllipse(at, self._size(sign) / 2 + 7, self._size(sign) / 2 + 7)
        finally:
            painter.restore()

    def _stamp(self, sign, ratio) -> QPixmap:
        size = self._size(sign)
        if (sign, size, ratio) not in self._stamps:
            word, paper, ring, thick, _big = MARKS[sign]
            wide = size + 14                                     # 圈和小圆露在外面一点
            pix = QPixmap(round(wide * ratio), round(wide * ratio))
            pix.setDevicePixelRatio(ratio)
            pix.fill(Qt.GlobalColor.transparent)
            middle, half = QPointF(wide / 2, wide / 2), QPointF(size / 2, size / 2)
            with QPainter(pix) as brush:
                brush.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
                brush.setOpacity(thick)
                _dot(brush, middle, size / 2, "#1E2633")
                icon = self.canvas._icon(ICON)
                if icon is not None and not icon.isNull():
                    brush.drawPixmap(QRectF(middle - half, middle + half), icon, QRectF(icon.rect()))
                if ring:
                    brush.setBrush(Qt.BrushStyle.NoBrush)
                    brush.setPen(QPen(QColor(ring), 2.4, Qt.PenStyle.DashLine if sign in (UNCLEAR, SPECIAL) else Qt.PenStyle.SolidLine))
                    brush.drawEllipse(middle, size / 2, size / 2)
                if word:
                    brush.setOpacity(max(thick, .7))             # 图标可以淡，字要认得出
                    corner = middle + half * .72
                    _dot(brush, corner, 7.5, paper)
                    brush.setPen(QColor("white"))
                    _word(brush, corner, word, 10)
            self._stamps[sign, size, ratio] = pix
        return self._stamps[sign, size, ratio]


class DayChestBar(QWidget):
    """地图上面那一条：今天大约出几个、还有几处没看，和「回每天刷新」「不画了」。画着才有，看立体地图的时候收起来。
    beside() 是「每天刷新」那一页是不是就在旁边：就在眼前的，不用再摆一个回去的按钮。"""
    back = Signal()

    def __init__(self, layer: DayChestLayer, beside=lambda: False):
        super().__init__()
        self.layer, self.beside, self.flat = layer, beside, True
        self.line, self.key = Label("", word_wrap=True), Label(t("daily.map_key"), "caption", word_wrap=True)
        self.home, self.off = Button(t("daily.map_back"), size="small", variant="tonal"), Button(t("daily.map_off"), size="small")
        self.home.clicked.connect(self.back)
        self.off.clicked.connect(lambda: layer.draw(False))
        row, words = QHBoxLayout(self), QVBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        words.setSpacing(2)
        words.addWidget(self.line)
        words.addWidget(self.key)
        row.addLayout(words, 1)
        row.addWidget(self.home)
        row.addWidget(self.off)
        layer.changed.connect(self.refresh)
        layer.timer.timeout.connect(self.look)             # 翻了页、把那一页拿出去了，这里没人来说
        self.hide()

    def look(self) -> None:
        self.home.setVisible(not self.beside())

    def refresh(self) -> None:
        layer = self.layer
        if layer.on:
            rows, count = layer.rows, layer.tally
            said = "daily.map_none" if not rows else "daily.map_line" if count.left else "daily.map_odd" if count.odd else "daily.map_done"
            what = "".join(t(key, n=n) for key, n in (("daily.map_odd_some", count.odd - count.special), ("daily.map_special", count.special)) if n)
            others = "，".join(t("daily.map_other_at", map=MAPS[region], n=n) for region, n in layer.others.items())
            self.line.setText(t(said, map=MAPS.get(layer.canvas.region) or t("daily.map_unknown"), n=round(count.daily), left=count.left, what=what)
                              + (t("daily.map_other", where=others) if others else ""))
            self.key.setVisible(bool(rows))
            self.look()
        self.setVisible(layer.on and self.flat)
