"""大地图上点一处、搜一个名字以后的「去这里」：让自动跑图飞过去，停在那里的上空。停不停得住、停在哪由 goto.py 定，飞只调 actions.go_to；
这里不读画面，不产生键鼠输入。约定见 docs/spec/goto.md。"""
from json import JSONDecodeError
from math import dist

from apmap.bsm.render import METERS_PER_PIXEL
from ok.ui.qt.kit import Button, Card, Label
from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout

from src.kibo import goto, world_chests
from src.kibo.place_text import MAPS, UNKNOWN, near
from src.ui import actions
from src.ui.chest_layer import words
from src.ui.line_layer import DOORS, check_first
from src.ui.swept_layer import spot
from src.ui.texts import t

SAYS = {"transfer": "{}传送点", "boss": "首领{}", "kiboHabitat": "{}的刷新点"}         # 和 goto.places 一样的叫法。首领两个字不能省，停在哪要看它
STAY = "软件会动鼠标键盘，飞过去停在上空，不落地，也不捡东西。"
TIP = "自动传送、飞过去，停在那里的上空。会动鼠标键盘；只借这一趟，平时选的路线和高度原样不动"
GO, GO_MS = "好，马上出发。想停就点「停止」。", 5000
COUNT = "好，数几秒就出发，先别碰鼠标键盘。想停就按停止键。"          # 用自己的桌面：先数几秒，让人把手拿开
UNSAVED = "没存下来，这次先不去。看看硬盘满没满，再点一次。"
NEAR_OUT_M = 30.                                 # 离出口多近会被送走还没实机量过，先留这么远
REFUSED = {                   # actions.go_to 没开始成的原因 → 说什么、带他去哪里（line_layer.DOORS）
    "guard11": (t("guard11.wait"), ""),
    "guard11_pause": (t("guard11.paused"), ""),
    "risk": ("「我已了解键鼠模拟的封号风险」还没打勾，软件不会替你飞。去首页看清楚，同意就自己打勾，再回来点「去这里」。", "risk"),
    "hotkey": ("用你自己的桌面飞，得先有一个能用的停止键。现在没定，或者被别的软件占了。", "hotkey"),
    "soon": ("慢一点，刚点过。", ""),
    "busy": ("软件正忙着，先停下才能去。", ""),
    "update": ("正在更新软件，更新好再去。", ""),
    "owner": ("别的程序正在操作 ok-kibo，先断开它才能去。", ""),
    "admin": ("游戏是用管理员身份开的，软件不是，飞不了。用管理员身份重开软件，再回来点「去这里」。", "admin"),
    "abroad": ("你玩的这个服，这一样还没做好。", ""),
    "none": ("软件还没准备好，等几秒再点。", "")}
PIN, DULL = "#E5484D", "#7C8794"                 # 能去的、去不了的。底图不跟主题，颜色也不跟
WIDE, EDGE = 440, 12                             # 这一条多宽、离边多远


def goal_of(region, x, y, point=None, points=()) -> goto.Goal:
    """图上点的是哪一处。点在点位上就用它的名字，空地说离哪个传送点多远。points 是图上所有的点位：首领在群落表里也登记了一份，点到那一份也是首领。"""
    if point is not None:
        kind, name = point.category, point.name.split("·")[0] if point.category == "transfer" else point.name
        if kind == "kiboHabitat" and any(one.category == "boss" and one.name == name and one.region == region
                                         and dist((one.x, one.y), (point.x, point.y)) * METERS_PER_PIXEL[region] <= goto.OWN_M for one in points):
            kind = "boss"
        return goto.Goal(region, float(point.x), float(point.y), SAYS.get(kind, "{}").format(name))
    name = near(region, x, y)
    for gate in MAPS.values():                                               # 出口旁边那个传送点和另一张图同名，照着说像是要去那张图
        name = name.replace(f"{gate}传送点", f"通往{gate}的出口")
    return goto.Goal(region, float(x), float(y), "你点的那一处" if name == UNKNOWN else name.removeprefix("就在"))


def way_out(region, x, y, point=None, points=()) -> str:
    """通往另一张图的出口：点在图标上、点在它旁边都算，靠近了会被送走，去一个地方从来不选它。不挨着是空的。"""
    if point is not None and point.category == "transfer" and (point.sub == "sceneBorderTransfer" or point.name in MAPS.values()):
        return f"这里是去{point.name}的出口，靠近了会被送走，软件不去。"
    door = next((one for one in points if one.region == region and one.sub == "sceneBorderTransfer"
                 and dist((one.x, one.y), (x, y)) * METERS_PER_PIXEL[region] <= NEAR_OUT_M), None)
    return f"这里挨着去{door.name}的出口，靠近了会被送走，软件不去。" if door is not None else ""


class GoBar(Card):
    """点了哪一处、停在哪、「去这里」。压在地图下边：另占一行的话地图会跳一下，刚点的那一处就不在鼠标底下了。

    点的是宝箱（world_chests.of）时多几样：怎么开、要留意什么、「开过了」。飞不过去的图、离线看图时也出来，只是没有「去这里」。
    点的是每天换地方的那种（day）时，多一句今天怎么样，也一样出来。

    它是在鼠标边上冒出来的，所以刚冒出来、刚换了字的那一会儿点了不算（actions.Settled）：多半是双击地图的第二下。"""

    def __init__(self, canvas, open_door=lambda which: None):
        super().__init__(canvas)
        self.canvas, self.open_door, self.goal, self.able, self.door = canvas, open_door, None, False, ""
        self.up, self.settled = None, actions.Settled()                     # up：贴在上边还是下边，点的时候才定
        self.day = None                                                     # 点的是哪一处每日宝箱（chest_book.Spot）
        self.chest, self.could, self.fresh = None, False, actions.Settled() # 点的是哪一处宝箱；点的时候飞不飞得了；「开过了」自己的一个：飞不了时上面那个一直是空的
        self.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)         # 点在这一条上，不算又点了地图
        self.name, self.note = Label("", "strong", word_wrap=True), Label("", "caption", word_wrap=True)
        self.go = Button("去这里", variant="primary", size="small")
        self.go.clicked.connect(self.press)
        self.how, self.care = Label("", word_wrap=True), Label("", "caption", word_wrap=True)
        self.did = Button(size="small", variant="tonal")
        self.did.clicked.connect(self.mark)
        self.shut = Button(icon="x", size="small", variant="subtle")
        self.shut.setAccessibleName("不去了")
        self.shut.setToolTip("不去了")
        self.shut.clicked.connect(self.drop)
        self._all, self._beside, row = QVBoxLayout(self), QVBoxLayout(), QHBoxLayout()
        self._beside.setSpacing(2)
        self._beside.addWidget(self.name)
        self._beside.addWidget(self.note)
        self._all.setContentsMargins(14, 10, 10, 10)
        self._all.setSpacing(4)
        self._all.addWidget(self.how)
        self._all.addWidget(self.care)
        self._all.addLayout(row)
        row.setSpacing(8)
        row.addWidget(self.did)
        row.addLayout(self._beside, 1)
        row.addWidget(self.go)
        row.addWidget(self.shut)
        self._tale()
        if canvas.chests is not None:
            canvas.chests.changed.connect(self._marked)
        if canvas.day_chests is not None:
            canvas.day_chests.changed.connect(self._marked)
        self._left = QTimer(self)
        self._left.setSingleShot(True)
        self._left.timeout.connect(self._gone)
        self.hide()

    # ---- 点了哪 ----
    @property
    def telling(self) -> bool:
        """点的是宝箱，有话要说：去不了也出来。"""
        return self.chest is not None or self.day is not None

    def pick(self, region, x, y, point=None, name="", day=None) -> None:
        """图上点了一处。能去的亮出「去这里」，去不了的当场写为什么。"""
        chests = self.canvas.chests
        self.chest = world_chests.of(point) if chests is not None else None
        self.day = day
        self.could = region in goto.REGIONS and self.allowed()
        if not (self.readable() if self.telling else self.could):
            return self.drop()
        if chests is not None:
            chests.pick(self.chest)
        if self.canvas.day_chests is not None:
            self.canvas.day_chests.pick(day.id if day is not None else None)
        points = getattr(self.canvas.data, "points", ())
        goal = goal_of(region, x, y, point, points)
        goal = goto.Goal(region, goal.x, goal.y, name or goal.name)
        why = (way_out(region, goal.x, goal.y, point, points) if self.could else
               t("chest.no_village") if region not in goto.REGIONS else t("chest.no_offline"))
        if not why:
            try:
                goal = goto.settle(goal, self._here())
            except (OSError, LookupError, JSONDecodeError):
                why = "点位资料读不出来，不知道哪里能停，去不了。"
            except ValueError as error:
                why = str(error)
        self._left.stop()
        self.settled.show(None)                                             # 每点一处都重新计时：同一处再双击一回，字和地方都没变
        self.fresh.show(None)
        self.goal, self.able, self.up = goal, not why, None
        self.name.setText(goal.name)
        self._tale()
        self._say(why) if why else self._tell()
        self.canvas.update()

    def pick_mark(self, mark, what="的特殊奇波") -> None:
        """点了一只特殊奇波。what：还没看清的、早就没了的，不能说那里就有一只。"""
        x, y = spot(mark)
        self.pick(mark["region"], x, y, name=goal_of(mark["region"], x, y).name + what)

    def drop(self) -> None:
        """不去了。"""
        self._left.stop()
        self.goal, self.able, self.door, self.chest, self.day = None, False, "", None, None
        self.settled.show(None)
        self.fresh.show(None)
        if self.canvas.chests is not None:
            self.canvas.chests.pick(None)
        if self.canvas.day_chests is not None:
            self.canvas.day_chests.pick(None)
        self.hide()
        self.canvas.update()

    def keep(self) -> None:
        """换了图、开始画线、看立体地图、预览路线、离线看图：点的那一处收掉。是宝箱的，离线看图时怎么开照样看得了，留着。"""
        if self.goal is None:
            return
        if self.goal.region != self.canvas.region or not (self.readable() if self.telling else self.allowed()):
            self.drop()
        elif self.could != self.allowed():
            at = self.day or self.goal
            self.pick(self.goal.region, at.x, at.y, self.chest.point if self.chest is not None else None, day=self.day)

    def look(self) -> None:
        """跟着大地图的定时器走：勾打上了、停止键定好了，不管是不是点带路的按钮去的，那句提醒都收掉，换回「去这里」。"""
        if self.goal is not None and self.door and actions._refusal(actions._task()) != self.door:
            self._tell()

    def allowed(self) -> bool:
        return self.canvas.region in goto.REGIONS and not self.canvas.public and self.readable()

    def readable(self) -> bool:
        """没在画线、预览、看老的那种立体图（那上面点不出是哪里）。"""
        canvas = self.canvas
        old = canvas.relief is not None and canvas.relief.isVisible() and getattr(canvas.relief, "live", False) is not True
        return not (canvas.drawing or canvas.previewing or old)

    def _here(self):
        now = self.canvas.service.state()
        return (now.region, now.x, now.y) if now is not None and now.fix is True else None

    # ---- 去 ----
    def press(self) -> None:
        if not self.settled:
            return
        if self.door:
            door = self.door
            self._tell()                                                    # 办好了回来，直接就能点「去这里」
            return self.open_door(door)
        if self.goal is None or not self.able:
            return
        self._off(self.goal)

    def _off(self, goal, ask=True) -> None:
        try:
            refused = actions.go_to(goal, self.window(), ask=ask)
        except OSError:                                                     # 硬盘满了，或者单子正被别的程序占着
            return self._say(UNSAVED)
        if refused == "tested":
            return check_first(self, lambda: self._off(goal, ask=False))
        if refused:
            return self._say(*REFUSED.get(refused, REFUSED["none"]))
        self.able = False                                                   # 再点就是再开一趟
        self._say(COUNT if actions.counting() else GO)
        self.shut.hide()                                                    # 它停不了已经出发的，留着会以为点了就取消了
        self._left.start(GO_MS)

    def _gone(self) -> None:
        """出发有一会儿了。飞到哪了首页和状态条会说；是宝箱的留着，飞到了正要看怎么开、点「开过了」。"""
        if self.chest is None:
            return self.drop()
        self.able = True
        self._tell()

    # ---- 点的是宝箱 ----
    def mark(self) -> None:
        """「开过了」和「改回没开」来回换。"""
        if self.chest is None or not self.fresh:
            return
        layer = self.canvas.chests
        if not layer.mark([self.chest], not layer.is_open(self.chest)):
            self.care.setText(t("chest.unsaved"))
            self.care.show()
            self.place()

    def _marked(self) -> None:
        """在这里点的、在清单里打的勾、撤销、换了号，都从图层那边知道。每日宝箱不画了、换了图，点着的那一处也收掉。"""
        if self.day is not None and not (self.canvas.day_chests.on and self.canvas.region == self.goal.region):
            return self.drop()
        if self.telling:
            self._tale()
            self.place()
            self.fresh.show(self.did.text() if self.chest is not None else None)

    def _tale(self) -> None:
        """宝箱才有的那几样照现在的样子摆。字长，名字挪到最上面；别的时候名字在按钮左边。"""
        chest, (how, care) = self.chest, words(self.chest) if self.chest is not None else (self.canvas.day_chests.words(self.day.id) if self.day is not None else "", "")
        (self._all if self.telling else self._beside).insertWidget(0, self.name)
        for label, text in ((self.how, how), (self.care, care)):
            label.setText(text)
            label.setVisible(bool(text))
        self.did.setVisible(chest is not None)
        if chest is not None:
            self.did.setText(t("chest.undone" if self.canvas.chests.is_open(chest) else "chest.done"))
        for say in (self.shut.setAccessibleName, self.shut.setToolTip):
            say(t("chest.shut") if self.telling else "不去了")

    def _tell(self) -> None:
        self._say(self.goal.note + "。" if self.goal.note else STAY)

    def _say(self, text, door="") -> None:
        self.door = door
        self.note.setText(text)
        self.go.setText(DOORS[door][0] if door else "去这里")
        self.go.setToolTip("" if door else TIP)
        self.go.setVisible(self.able)
        self.shut.show()
        self.show()
        self.raise_()
        self.place()
        self.settled.show(self.go.text() if self.able else None)
        self.fresh.show(self.did.text() if self.chest is not None else None)

    # ---- 摆哪、画哪 ----
    def spare(self) -> int:
        """贴在下边时，它上面还空着多高。"""
        return self.canvas.height() - self.height() - EDGE

    def place(self) -> None:
        """贴着地图下边，居中；会把他点的那一处压住的，改贴上边，右上角露着「打开地图」又碰得到的，让到它下面。地图变大变小时再叫一次。"""
        if self.goal is None:
            return
        self.go.layout().activate()                                         # 按钮刚换过字，先让它自己量好，不然说明会少算一行
        self.layout().activate()
        wide = max(min(WIDE, self.canvas.width() - 2 * EDGE), self.minimumSizeHint().width())
        high = self.layout().totalHeightForWidth(wide)
        left, low = (self.canvas.width() - wide) // 2, self.canvas.height() - high - EDGE
        top, door = EDGE, self.canvas.whole
        if door is not None and door.isVisibleTo(self.canvas) and left + wide > self.canvas.width() - 2 * EDGE - door.sizeHint().width():
            top += door.sizeHint().height() + 6
        if self.up is None:
            at = self._at()
            self.up = left <= at.x() <= left + wide and at.y() >= low and at.y() >= top + high
        self.setGeometry(left, top if self.up else low, wide, high)

    def _at(self) -> QPointF:
        """他点的那一处，现在画在哪。要停在旁边的也是他点的地方：停在哪一侧，出发的时候才定。"""
        return self.canvas._screen(*(self.goal.aim or (self.goal.x, self.goal.y)))

    def paint(self, painter) -> None:
        """点的那一处插个针。宝箱不插：图层那边圈出来了，针会压住它。"""
        if self.goal is None or self.telling or self.goal.region != self.canvas.region:
            return
        at = self._at()
        shape = QPainterPath(at)
        shape.cubicTo(at + QPointF(-4, -9), at + QPointF(-10, -13), at + QPointF(-10, -20))
        shape.arcTo(at.x() - 10, at.y() - 30, 20, 20, 180, -180)
        shape.cubicTo(at + QPointF(10, -13), at + QPointF(4, -9), at)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("white"), 1.6))
        painter.setBrush(QColor(PIN if self.able or self._left.isActive() else DULL))
        painter.drawPath(shape)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("white"))
        painter.drawEllipse(at + QPointF(0, -20), 3.6, 3.6)
        painter.restore()
