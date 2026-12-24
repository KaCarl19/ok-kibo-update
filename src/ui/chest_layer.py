"""大地图上每日宝箱以外的宝箱：画在哪、标成开过、撤销、怎么开的那几句，和右边「宝箱」那一页。从「小工具」的「找宝箱」（p_tools.py）进来。只读随包的资料，只写自己那本账，不读画面，不产生键鼠输入。
在哪、开过没有见 world_chests.py，约定见 docs/spec/world-chests.md。"""
import logging
from math import dist

from apmap.bsm.render import METERS_PER_PIXEL
from ok.ui.qt.kit import Button, ComboBox, Label
from ok.ui.qt.kit.icons import icon_file
from ok.ui.qt.kit.theme import theme
from PySide6.QtCore import QObject, QPointF, QRectF, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QListWidget, QListWidgetItem, QMessageBox, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from src.kibo import account, chest_book, place_text, world_chests
from src.kibo.world_chests import BOX, CONSOLE, CRYSTAL, ELSEWHERE, GROUPS, Place
from src.ui import look
from src.ui.floating import main_window
from src.ui.panels import Link, link_rules
from src.ui.texts import t

logger = logging.getLogger(__name__)
ICON = "UI/Atlas/MapNode/tex_icon_mapnode_firstchest.png"
MARKS = {"walk": ("", ""), "lock": ("锁", "#8A5A00"), "gate": ("机", "#0E7490"), "follow": ("草", "#15803D"),
         "fight": ("打", "#B42318"), "puzzle": ("谜", "#4F46E5"), "game": ("玩", "#BE185D")}        # 种类 → 小圆里的字和颜色，不光靠颜色分
SIZE, SMALL = 28, 20                 # 图标多大（屏幕像素）；缩到四分之一以下用小的
DOT, FADED = 7.5, .35                # 小圆的半径；开过的画多淡
AGAIN_MS = 1000                      # 账正被别的程序占着，隔这么久再读
HOW = {"木质宝箱": "walk", "铁质宝箱": "walk", "金质宝箱": "walk", "锁芯校准": "lock", "锁链宝箱": "chain", "指路草引路": "grass", "怪物宝箱": "guarded",
       "苏亚化挑战": "core", "解救奇波": "cage", "守护稻草人": "scarecrow", "息灵的游戏": "spirit", "祭火之坛": "fire", "遗碑方阵": "stone", "巡灵踏板": "steps",
       "辉印祭坛": "altar", "隐藏宝箱": "hidden", "坐骑挑战": "ride", "花灵演奏": "music", "嘟噜回巢": "herd", "祖赞卡之梯": "totem", "变身菜鸡": "chicken",
       "涌现的息灵": "mole", "滚地飞犰": "roll", "奇波好伙伴": "pairs", "数浮云": "clouds", "深藏器中·乌咪": "cups"}          # 种类 → texts 里的 chest.how_*
WAY, INK = "#FFD167", "#2A1F00"      # 要先去的几处：线和圆、里面的字


def kind(group) -> str:
    return t(f"chest.kind_{group}")


def named(region, query) -> list:
    """照种类搜：「小游戏」「开锁」「解谜」「宝箱」。这些字点位资料里没有。"""
    return [place.point for place in world_chests.places(region) if query in kind(place.group) or query in t("chest.page")] if query else []


def words(place: Place) -> tuple[str, str]:
    """(怎么开, 要留意的)。用得着的才说，先说会让他打不开的，再说在哪。"""
    what = [stop.what for stop in place.stops]
    care = [t("chest.wall_crystals", n=what.count(CRYSTAL)) if CRYSTAL in what else t("chest.wall") if CONSOLE in what else "",
            t("chest.far") if BOX in what else "",
            t("chest.needs", what="、".join(place.needs)) if place.needs else "",
            t("chest.high", n=place.high) if place.high > 0 else t("chest.under") if place.high < 0 else ""]
    return t(f"chest.how_{HOW[place.point.sub]}") + (t("chest.three") if len(place.boxes) == 3 else ""), "".join(care)


def _font(px):
    font = QFont("Microsoft YaHei UI")
    font.setPixelSize(px)
    font.setBold(True)
    return font


def _word(painter, at, word, px):
    painter.setFont(_font(px))
    painter.drawText(QRectF(at.x() - 12, at.y() - 12, 24, 24), Qt.AlignmentFlag.AlignCenter, word)


def _dot(painter, at, radius, colour):
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(colour))
    painter.drawEllipse(at, radius, radius)


class ChestLayer(QObject):
    """on 是「画在地图上」。groups、only、area 是现在看哪些，last 是最近标的那一批里新标上的，picked 是点着的那一处。"""
    changed = Signal()                         # 标了、撤了、换了条件、换了号
    swapped = Signal()                         # 换了号：哪几处开过全变了，清单要重新列

    def __init__(self, canvas, parent=None):
        super().__init__(parent)
        self.canvas, self.on, self.groups, self.only, self.picked, self.last = canvas, False, frozenset(GROUPS), True, None, ()
        self._area = "", ""                    # (哪张图, 哪一带)：换了图就不算
        self._opened, self._stamps = None, {}
        account.at().join(self.reload)

    # ---- 有哪些 ----
    @property
    def area(self) -> str:
        """只看哪一带，空的是整张图。"""
        region, name = self._area
        return name if region == self.canvas.region else ""

    def choose(self, **values) -> None:
        """换条件：on、groups、only、area。"""
        for name, value in values.items():
            setattr(self, *(("_area", (self.canvas.region, value)) if name == "area" else (name, value)))
        self._tell()

    def here(self) -> tuple[Place, ...]:
        """这张图、这一带的，不管种类。"""
        area = self.area
        return tuple(place for place in world_chests.places(self.canvas.region) if not area or place.area == area)

    def shown(self) -> tuple[Place, ...]:
        """再照种类、「只看没开过的」。正点着的那一处先留着：马上没了，标错的人找不到它在哪。"""
        return tuple(place for place in self.here() if place.group in self.groups and (not self.only or place == self.picked or not self.is_open(place)))

    def is_open(self, place) -> bool:
        if self._opened is None:
            try:
                self._opened = world_chests.opened()
            except OSError:
                logger.warning("开过哪几处一时读不出来，过一会儿再读", exc_info=True)
                self._opened = {}
                QTimer.singleShot(AGAIN_MS, self, self._again)
        return place.id in self._opened

    def _again(self) -> None:
        self._opened = None
        self._tell()

    def reload(self) -> None:
        """换了游戏号：重读这个号的。手里那一批是上一个号标的，不能再撤到这个号的账上。"""
        self.last = ()
        self._again()
        self.swapped.emit()

    def _tell(self) -> None:
        self.changed.emit()
        self.canvas.update()

    # ---- 标 ----
    def pick(self, place: Place | None) -> None:
        self.picked = place
        self.canvas.update()

    def mark(self, places, on: bool) -> bool:
        """标成开过，或者改回没开。存不下是 False，样子不变。"""
        ids = [place.id for place in places]
        try:
            before = world_chests.opened()
            world_chests.mark(ids, on)
            self._opened = world_chests.opened()
        except OSError:
            logger.warning("开没开过没存下来", exc_info=True)
            return False
        self.last = tuple(id for id in ids if id not in before) if on else tuple(id for id in self.last if id not in ids)
        self._tell()
        return True

    def undo(self) -> bool:
        """最近标的那一批里新标上的，改回没开。"""
        if not self.last:
            return False
        try:
            world_chests.mark(self.last, False)
            self._opened = world_chests.opened()
        except OSError:
            logger.warning("撤销没存下来", exc_info=True)
            return False
        self.last = ()
        self._tell()
        return True

    # ---- 画 ----
    def skip(self) -> frozenset[str]:
        """点位那一层要跳过的。开着就是整张图的，不管现在看哪几种：不想看的不能又从那一层冒出来。"""
        return world_chests.sids(self.canvas.region) if self.on else frozenset()

    def paint(self, painter) -> None:
        """一处都不省，只画小一点。"""
        painter.save()
        try:
            painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
            size = SMALL if self.canvas.zoom < .25 else SIZE
            for place in self.shown() if self.on else ():
                at = self.canvas._screen(place.point.x, place.point.y)
                if -size < at.x() < self.canvas.width() + size and -size < at.y() < self.canvas.height() + size:
                    self._mark(painter, at, place.group, size, self.is_open(place))
                    self.canvas._hits.append((at, size / 2, place.point))
            if self.picked is not None and self.picked.point.region == self.canvas.region:
                self._way(painter, size)
        finally:
            painter.restore()

    def _mark(self, painter, at, group, size, opened):
        ratio, wide = painter.device().devicePixelRatioF(), size + 12              # 小圆露在外面一点
        key = group, size, ratio
        if key not in self._stamps:
            pix = QPixmap(round(wide * ratio), round(wide * ratio))
            pix.setDevicePixelRatio(ratio)
            pix.fill(Qt.GlobalColor.transparent)
            with QPainter(pix) as brush:
                brush.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
                middle = QPointF(wide / 2, wide / 2)
                brush.setPen(QPen(QColor("#C3CBD6"), 1))
                brush.setBrush(QColor(30, 38, 51, 217))
                brush.drawEllipse(middle, size / 2, size / 2)
                icon = self.canvas._icon(ICON)
                if icon is not None and not icon.isNull():
                    half = QPointF(size * .36, size * .36)
                    brush.drawPixmap(QRectF(middle - half, middle + half), icon, QRectF(icon.rect()))
                word, colour = MARKS[group]
                if word:
                    corner = middle + QPointF(size * .36, size * .36)
                    _dot(brush, corner, DOT, colour)
                    brush.setPen(QColor("white"))
                    _word(brush, corner, word, 10)
            self._stamps[key] = pix
        painter.setOpacity(FADED if opened else 1.)
        painter.drawPixmap(at - QPointF(wide / 2, wide / 2), self._stamps[key])
        painter.setOpacity(1.)
        if opened:
            painter.setPen(QColor("#4ADE80"))
            _word(painter, at, "✓", 16)

    def _way(self, painter, size):
        """点着的那一处圈出来，要先去的几处连上线：晶石是 1、2、3，控制装置是「台」，箱子是「箱」。"""
        place, n = self.picked, 0
        at = self.canvas._screen(place.point.x, place.point.y)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor("white"), 2.5))
        painter.drawEllipse(at, size / 2 + 7, size / 2 + 7)
        spots = [self.canvas._screen(stop.x, stop.y) for stop in place.stops]
        painter.setPen(QPen(QColor(WAY), 1.6, Qt.PenStyle.DashLine))
        for spot in spots:
            painter.drawLine(at, spot)
        for stop, spot in zip(place.stops, spots):
            n += stop.what not in (CONSOLE, BOX)
            _dot(painter, spot, 10, WAY)
            painter.setPen(QColor(INK))
            _word(painter, spot, {CONSOLE: "台", BOX: "箱"}.get(stop.what, str(n)), 12)

    def at(self, pos):
        """鼠标底下最近的一处（点位），没有是 None。整张图缩到最小时大半和别的挤在一起，挑最上面的会点错。
        传送点、首领也一起比，不然点在它正中间出来的是旁边的宝箱；一样近的算宝箱。图层关着是 None，照以前的挑。"""
        mine = self.skip()
        near = [(far, point.sid not in mine, point) for spot, radius, point in self.canvas._hits
                if (far := dist((spot.x(), spot.y()), (pos.x(), pos.y()))) <= radius * 1.3] if mine else ()
        return min(near, key=lambda one: one[:2])[2] if near else None


# ---- 右边「宝箱」那一页 ----
def _badge(group) -> QPixmap:
    """清单和按钮上的小圆，和图上的一样。走过去就能开的没有字，留一块空的，字才对得齐。"""
    pix = QPixmap(34, 34)
    pix.setDevicePixelRatio(2)
    pix.fill(Qt.GlobalColor.transparent)
    word, colour = MARKS[group]
    if word:
        with QPainter(pix) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            _dot(painter, QPointF(8.5, 8.5), 8.5, colour)
            painter.setPen(QColor("white"))
            _word(painter, QPointF(8.5, 8.5), word, 11)
    return pix


def _shelled(widget) -> bool:
    """旧界面左边没有那几页，领过去的按钮就不摆。"""
    return getattr(main_window(widget), "_kibo_shell", None) is not None


class ChestBar(QWidget):
    """窄窗口里右边那一页和地图只能露一个。露着地图的时候，地图上面留这一条：还有几处，回哪、去哪看清单、怎么关。
    here 是大地图页告诉它的：窗口窄、看的又是平面地图。"""
    leave = Signal(str)                        # 要回左边的哪一块
    opened = Signal()                          # 看清单

    def __init__(self, layer: ChestLayer):
        super().__init__()
        self.layer, self.here, self.line = layer, False, Label("", word_wrap=True)
        self.home, self.rows, self.off = Button(t("chest.home"), size="small", variant="tonal"), Button(t("chest.list"), size="small"), Button(t("chest.off"), size="small")
        self.home.clicked.connect(lambda: self.leave.emit("finder"))
        self.rows.clicked.connect(self.opened)
        self.off.clicked.connect(lambda: layer.choose(on=False))
        column, row = QVBoxLayout(self), QHBoxLayout()
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(5)
        row.setSpacing(8)
        column.addWidget(self.line)
        column.addLayout(row)
        row.addWidget(self.home)
        row.addWidget(self.rows)
        row.addStretch(1)
        row.addWidget(self.off)
        layer.changed.connect(self.refresh)
        self.hide()

    def refresh(self) -> None:
        layer = self.layer
        if layer.on and self.here:
            these = [place for place in layer.here() if place.group in layer.groups]
            left = sum(not layer.is_open(place) for place in these)
            what = t("chest.one", kind=kind(*layer.groups)) if len(layer.groups) == 1 else t("chest.page" if len(layer.groups) == len(GROUPS) else "chest.some")
            self.line.setText(t(f"chest.bar_{'left' if left else 'open' if these else 'no'}", map=layer.area or place_text.MAPS.get(layer.canvas.region, ""), what=what, n=left) if layer.groups else
                              t("chest.bar_unpicked"))
            self.home.setVisible(_shelled(self))
        self.setVisible(layer.on and self.here)


class ChestPanel(QScrollArea):
    """还有几处没开、看哪几种、一张清单。清单只在打开、换图、换条件、点了刷新时重新列：打了勾马上拿走，下一行会跳到鼠标底下，再点一下就标错。
    here() 是人在哪，(图, x, y) 或 None。窗口矮的时候自己滚，不把整页撑高。"""
    picked = Signal(object)                    # 点了一行：Place
    leave = Signal(str)                        # 要回左边的哪一块

    def __init__(self, layer: ChestLayer, here):
        super().__init__()
        self.layer, self.here, self.rows, self._read, self._ticking = layer, here, (), False, None
        self.head, self.note, self.order = Label("", "subtitle", word_wrap=True), Label("", "caption", word_wrap=True), Label("", "caption", word_wrap=True)
        self.kinds = {group: Button(size="small", icon=QIcon(_badge(group)) if MARKS[group][0] else None) for group in GROUPS}
        for group, button in self.kinds.items():
            button.setCheckable(True)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            button.clicked.connect(lambda _=False, group=group: self._set(groups=self.layer.groups ^ {group}))
        self.areas = ComboBox()
        self.areas.setAccessibleName(t("chest.area"))
        self.areas.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.areas.activated.connect(lambda _=0: self._set(area=self.areas.currentData()))
        self.only = Button(t("chest.only"), size="small")
        self.only.setCheckable(True)
        self.only.clicked.connect(lambda _=False: self._set(only=self.only.isChecked()))
        self.again = Button(icon="refresh", size="small", variant="subtle")
        self.again.setToolTip(t("chest.again"))
        self.again.setAccessibleName(t("chest.again"))
        self.again.clicked.connect(self.refresh)
        self.list, self.none = QListWidget(), Label("", "secondary", word_wrap=True)
        self.none.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.list.setAccessibleName(t("chest.page"))
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)      # 高度有多少用多少，自己滚
        self.list.setMinimumHeight(100)
        self.list.setIconSize(QSize(17, 17))
        self.list.itemChanged.connect(self._ticked)
        self.list.itemClicked.connect(self._clicked)
        self.list.itemActivated.connect(self._clicked)
        self.said, self.back = Label("", "caption", word_wrap=True), Button(t("chest.undo"), size="small", variant="tonal")
        self.back.clicked.connect(self._undo)
        self.all, self.home, self.off = Button(size="small"), Button(t("chest.home"), size="small", variant="tonal"), Button(t("chest.off"), size="small")
        self.all.clicked.connect(self._all)
        self.home.clicked.connect(lambda: self.leave.emit("finder"))
        self.off.clicked.connect(lambda: self.layer.choose(on=False))
        inner = QWidget()
        inner.setObjectName("scrollContents")                       # 框架认这个名字，底色才跟着主题
        column = QVBoxLayout(inner)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(8)
        self._grid = QGridLayout()
        self._grid.setSpacing(4)
        column.addWidget(self.head)
        column.addWidget(self.note)
        self.daily = Link(t("chest.daily"))
        self.daily.clicked.connect(lambda: self.leave.emit("daily"))
        column.addWidget(self.daily, 0, Qt.AlignmentFlag.AlignLeft)
        column.addLayout(self._grid)
        for row in ((self.areas, self.only), (self.order, self.again), (self.list, self.none), (self.said, self.back), (self.all, None), (self.home, None, self.off)):
            line = QHBoxLayout()
            line.setSpacing(8)
            for widget in row:
                line.addStretch() if widget is None else line.addWidget(widget, widget in (self.areas, self.order, self.list, self.none, self.said))
            column.addLayout(line, row[0] is self.list)
        self.setWidget(inner)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layer.changed.connect(self._sync)
        layer.swapped.connect(self.refresh)
        theme.changed.connect(self._tint)
        self._tint()

    def _tint(self) -> None:
        """清单里打勾的方框，框架没给样子，深色下和底色一样黑。"""
        accent = look.color("accent")
        self.setStyleSheet(link_rules() + f"""
            QListWidget::indicator {{width:16px; height:16px; border:1px solid {look.color('text3')}; border-radius:5px; background:{look.color('control')};}}
            QListWidget::indicator:hover {{border-color:{accent};}}
            QListWidget::indicator:checked {{border-color:{accent}; background:{accent}; image:url("{icon_file('check', look.color('on_accent'), 2.6)}");}}""")

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    # ---- 记住勾了哪几种 ----
    def _prefs(self):
        return getattr(getattr(main_window(self), "_kibo_mode", None), "prefs", None)

    def saved(self) -> dict:
        """上回勾了哪几种、只看没开过的。坏了、认不出的当默认。"""
        prefs = self._prefs()
        kept = prefs.data.get("chests") if prefs is not None else None
        kept = kept if isinstance(kept, dict) else {}
        groups = kept.get("groups")
        known = [group for group in GROUPS if group in groups] if isinstance(groups, list) else list(GROUPS)
        return {"groups": known if known or groups == [] else list(GROUPS), "only": kept.get("only") is not False}

    def _recall(self) -> None:
        """上回定的只照一次。放进主窗口以后才找得到存着的那一份，所以不在造的时候读。"""
        if not self._read:
            self._read = True
            kept = self.saved()
            self.layer.choose(groups=frozenset(kept["groups"]), only=kept["only"])

    def show_only(self, groups) -> None:
        """从「小工具」进来的：画出来，只看这几种，整张图。一处没开的都不剩了，这一回连开过的也画：标错了要在这里改回来。他定的「只看没开过的」不动。"""
        self._recall()
        left = any(not self.layer.is_open(place) for place in world_chests.places(self.layer.canvas.region) if place.group in groups)
        self.layer.choose(on=True, groups=frozenset(groups), area="", only=self.saved()["only"] and left)
        self.refresh()

    def _set(self, **values) -> None:
        self.layer.choose(**values)
        if "area" not in values and (prefs := self._prefs()) is not None:              # 只存他动了的那一样：别的可能是从「小工具」进来时替他换的
            if "groups" in values:
                values["groups"] = [group for group in GROUPS if group in values["groups"]]
            prefs.put(chests=self.saved() | values)
        self.refresh()

    # ---- 列 ----
    def refresh(self, *_) -> None:
        """重新排远近、重新列。"""
        if not self.isVisible():
            return
        layer = self.layer
        self._recall()
        region, at = layer.canvas.region, self.here()
        every = world_chests.places(region)
        scale = METERS_PER_PIXEL[region] if every and at and at[0] == region else None
        far = {place: dist((place.point.x, place.point.y), at[1:]) * scale for place in every} if scale else {}
        self.rows = tuple(sorted((place for place in layer.here() if place.group in layer.groups and not (layer.only and layer.is_open(place))),
                                 key=far.get if far else lambda place: (place.area == ELSEWHERE, place.area, GROUPS.index(place.group))))
        areas = sorted({place.area for place in every}, key=lambda name: (name == ELSEWHERE, name))
        self.areas.clear()
        self.areas.addItem(t("chest.whole"), "")
        for name in areas:
            self.areas.addItem(name, name)
        self.areas.setVisible(len(areas) > 1)                       # 一张图只有一个名字的，没什么好选
        for button in self.kinds.values():
            self._grid.removeWidget(button)
        there = [group for group in GROUPS if any(place.group == group for place in every)]
        for i, group in enumerate(there):
            self._grid.addWidget(self.kinds[group], i // 2, i % 2)
        for group, button in self.kinds.items():
            button.setVisible(group in there)
        self.order.setText(t("chest.nearest" if far else "chest.nowhere"))
        with QSignalBlocker(self.list):
            self.list.clear()
            for place in self.rows:
                name = place.point.sub if not far else t("chest.row", name=place.point.sub, far=place_text.length(far[place]))
                item = QListWidgetItem(QIcon(_badge(place.group)), f"{name}\n{place_text.near(region, place.point.x, place.point.y)}", self.list)
                item.setSizeHint(QSize(0, 2 * self.list.fontMetrics().height() + 14))
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setData(Qt.ItemDataRole.UserRole, place)
                item.setCheckState(Qt.CheckState.Unchecked)
        self.list.scrollToTop()
        self._sync()

    def _sync(self) -> None:
        """数、勾、按钮照现在的样子写。清单里的行一行不挪。"""
        if not self.isVisible():
            return
        layer = self.layer
        region, every = layer.canvas.region, world_chests.places(layer.canvas.region)
        here = layer.here()
        left = [place for place in here if not layer.is_open(place)]
        where = layer.area or place_text.MAPS.get(region, "")
        self.head.setText(t("chest.no_map") if not region else t("chest.broken") if not every else
                          t("chest.left", where=where, n=len(left)) if left else t("chest.all_open", where=where))
        self.note.setText(t("chest.by_hand"))
        self.daily.setVisible(chest_book.READY and _shelled(self))
        self.home.setVisible(_shelled(self))
        for group, button in self.kinds.items():
            button.setText(t("chest.kind_left", kind=kind(group), n=sum(place.group == group for place in left)))
            button.setChecked(group in layer.groups)
        self.areas.setCurrentIndex(max(0, self.areas.findData(layer.area)))
        self.only.setChecked(layer.only)
        with QSignalBlocker(self.list):
            for i, place in enumerate(self.rows):
                item, opened = self.list.item(i), layer.is_open(place)
                item.setCheckState(Qt.CheckState.Checked if opened else Qt.CheckState.Unchecked)
                item.setData(Qt.ItemDataRole.ForegroundRole, QColor(look.color("text3")) if opened else None)
        self.list.setVisible(bool(self.rows))
        self.none.setVisible(not self.rows and bool(every))
        there = {place.group for place in here}
        self.none.setText(t("chest.none_picked" if not layer.groups else "chest.none_here" if not there & layer.groups else
                            "chest.none_left" if there <= layer.groups else "chest.none_left_some"))
        n = sum(not layer.is_open(place) for place in self.rows)
        self.all.setText(t("chest.these", n=n))
        self.all.setVisible(n > 0)
        self.back.setVisible(bool(layer.last))
        self.said.setText(t("chest.noted", n=len(layer.last)) if layer.last else "")
        self.said.setVisible(bool(layer.last))

    # ---- 点了什么 ----
    def _clicked(self, item) -> None:
        if item is not self._ticking:                               # 点在勾上的那一下，也会当成点了这一行
            self.picked.emit(item.data(Qt.ItemDataRole.UserRole))

    def _ticked(self, item) -> None:
        self._ticking = item
        QTimer.singleShot(0, self, self._ticked_out)
        self._mark([item.data(Qt.ItemDataRole.UserRole)], item.checkState() == Qt.CheckState.Checked)

    def _ticked_out(self) -> None:
        self._ticking = None

    def _mark(self, places, on) -> None:
        if not self.layer.mark(places, on):
            self._unsaved()

    def _unsaved(self) -> None:
        """没存下来：勾弹回去，说一声。"""
        self._sync()
        self.said.setText(t("chest.unsaved"))
        self.said.show()

    def _all(self) -> None:
        places, who = [place for place in self.rows if not self.layer.is_open(place)], account.at().now
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        if places and QMessageBox.question(self, t("chest.these", n=len(places)), t("chest.these_ask", n=len(places)), yes | no, no) == yes:
            if account.at().now == who:
                self._mark(places, True)
            else:                                                   # 问着的时候换了游戏号：问的是上一个号的清单，这会儿已经重新列过了
                self._unsaved()

    def _undo(self) -> None:
        if not self.layer.undo():
            self._unsaved()
