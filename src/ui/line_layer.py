"""大地图上画线、框一片：图层、图下面那一条、右边「画线」一页。画完在后台算出能飞的路线，哪里和画的不一样、为什么，都写明。

怎么算、怎么存交给 line_route 和 line_store；要飞只调 actions.fly_line，这里不读画面，不产生键鼠输入。约定见 docs/spec/line-route.md。
"""
from __future__ import annotations

import gc
import logging
import math
import re
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event, Lock, Thread
from time import sleep

import numpy as np
from ok.ui.qt.kit import Button, Dialog, FlowLayout, Label, Pill, show_toast
from ok.ui.qt.kit.theme import theme
from PySide6.QtCore import QObject, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QScrollArea, QSizePolicy,
                               QVBoxLayout, QWidget)

from apmap.bsm.mapdata import REGIONS
from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import line_route, line_store, no_go, place_text, snap
from src.kibo.line_route import MAP_PX, Trouble
from src.kibo.line_store import ROUTED, Line
from src.ui import actions, look
from src.ui.floating import main_window
from src.ui.texts import t
from src.ui.ui_state import CLEARANCE, Button as Press

logger = logging.getLogger(__name__)
SLOW_MS, KEEP_MS, LOOK_MS = 200, 500, 1000      # 算得比这还快就不写「正在算」；画完多久记草稿；多久看一次能不能飞
LONG_MIN = 20                                   # 框的一片预计要飞这么多分钟以上，先问一句
# 排路线全是一直占着解释器的计算，每试五十次歇一下，拖地图一帧才不会从 16 毫秒变成 48。正在跑图时歇久一点，不拖慢飞行
NAP_S, NAP_RUN_S = .004, .02
CELL_M, GUESS = 120., {"xysg": .195, "fls": .16}      # 每个有刷新点的方格大约飞几分钟：2026-12-22 拿两张图 16 块试排出来的，误差一两成
SPARE = 200                                     # 画好留着的那张比画布四边各宽出这么多像素，拖动时先用它
CUT_M, NEAR_M = 8., 6.                          # 分清哪一截是改过的：每 8 米看一次，离写明的走法 6 米以内算（抽稀会差 4 米）

# 要飞的、和画的不一样的、飞不了的、画的、看不到的。底图不跟主题，颜色也不跟。改之前先算：前三种两两之间，色弱的人看也要差 8 以上（现在 12.3），配白边 3 以上
ROUTE, OTHER, BAD, DRAWN, LOST = "#1668F0", "#E66A00", "#D61A52", "#FFD167", "#475467"
DEEP = {OTHER: "#B45309"}                       # 记号里有白字，橙色深一点才看得清
LEGEND = {"line": "蓝线 要飞的　橙线 和画的不一样，号码对着右边的清单　细黄线 你画的　红虚线 飞不了　「传」 传送到这里",
          "box": "蓝线 要飞的　虚线框 你框的　× 看不到的刷新点　「传」 传送到这里"}
FAINT_RED = "淡红的地方，画的线会绕开"          # 没有真实地形时画的那批旧圈（no_go.left_out）：飞别的不理会，大地图上平时也不画
READING, CHANGED = "正在读地形，第一次要几秒…", "这条是旧版软件算的，或者离地的高度、这一带的禁飞区、首领领地、地形变过"
REFUSED = {                                     # actions.fly_line 没开始成的原因 → 说什么、带他去哪里
    "guard11": (t("guard11.wait"), ""),
    "guard11_pause": (t("guard11.paused"), ""),
    "risk": ("「我已了解键鼠模拟的封号风险」还没打勾，软件不会替你打。去首页看清楚，同意就自己打上，再回来点「飞这条」。", "risk"),
    "hotkey": ("用你自己的桌面飞，得先有一个能用的停止键。现在没定，或者被别的软件占了。", "hotkey"),
    "soon": ("慢一点，刚点过。", ""),
    "busy": ("软件正忙着，先停下才能飞这条。", ""),
    "owner": ("别的程序正在操作 ok-kibo，先断开它才能飞。", ""),
    "admin": ("游戏是用管理员身份开的，软件不是，飞不了。用管理员身份重开软件，再回来点「飞这条」。", "admin"),
    "none": ("软件还没准备好，等几秒再点。", "")}
DOORS = {"risk": ("去首页打勾", "show_risk"), "hotkey": ("去定停止键", "pick_hotkey"), "admin": ("用管理员身份重开", "restart_admin")}
GO, GO_MS = ("好，马上开始。想停就点「停止」。", ""), 5000
ASKS = {                                        # 框的一片为什么还没排 → 右边写全的一句，图下面写短的一句
    "empty": ("框里没有会刷新奇波的地方，换个地方框，或者框大一点", "框里没有会刷新奇波的地方"),
    "long": ("这一片大约要飞 {n:.0f} 分钟，排路线也要一分钟左右", "大约要飞 {n:.0f} 分钟，点开看要不要排"),
    "stopped": ("取消了，这一片还没排好", "取消了，这一片还没排好"),
    "old": (CHANGED + "，原来排的用不了了", "原来排的用不了了，点开重新排")}
_turn = Lock()                                  # 读地形和算路线排着队来：几个线程一起读，会把几秒的事做好几遍


@contextmanager
def _in_turn():
    """后台算之前先排队。算的时候不许 Python 收垃圾：它会把刚关掉的窗口在这个线程里销毁，Qt 直接崩。
    算完先把攒下的归到老的那一堆再放开，不然一放开正好轮到这个线程来收。"""
    with _turn:
        was = gc.isenabled()
        gc.disable()
        try:
            yield
        finally:
            if was:
                gc.freeze()
                gc.unfreeze()
                gc.enable()


def minutes_for(region, points):
    """框的一片大约要飞几分钟：数有刷新点的方格。真排一遍要几十秒，先拿它看要不要问一句。"""
    k = METERS_PER_PIXEL[region] / CELL_M
    return GUESS[region] * len({(int(p.x * k), int(p.y * k)) for p in points})


# ---- 一份结果画出来要的东西 ----
@dataclass(frozen=True)
class Spot:
    """清单里的一行，也是图上标了记号的一处。"""
    mark: str                # 1、2、3 是和画的不一样的；! 飞不了；× 看不到
    why: str
    at: tuple                # 记号放在哪
    points: tuple            # 这一处占着哪些点，跳过去的时候取景用


class _Picture:
    """坐标都是底图像素。算一次留着，每一帧只挪位置。"""

    def __init__(self, line, places):
        self.line, route = line, line.route
        self.region = route.region
        changes = sorted((change for change in route.changes if route.flyable and change.kind != "smooth"), key=lambda change: change.kind != "approach")      # 先飞过来，再照着画的飞
        self.ways = _ways(route, changes)                                   # (第几处改动，没改的是 None，折线)
        self.runs = [_measured([block.station.spot, *block.points]) for block in route.blocks]
        self.gates = [block.station.spot for block in route.blocks]
        self.bad = [_poly(trouble.line) for trouble in route.troubles if len(trouble.line) > 1]
        self.skipped = [_poly(change.line) for change in changes if len(change.line) > 1 and (change.kind == "jump" or not change.route)]      # 画了、但不照着飞的
        self.spots = [Spot("!", _trouble(route, trouble), _half(trouble.line or line.drawn), trouble.line or line.drawn)
                      for trouble in route.troubles if trouble.line or line.drawn]
        for k, change in enumerate(changes, 1):
            here = change.line if change.kind == "jump" else change.route or change.line
            self.spots.append(Spot(str(k), _ours(change.why), _half(here), (*change.line, *change.route)))
        for key, why in route.missed:
            if (p := places.get(key)) is not None:
                self.spots.append(Spot("×", f"{p.name}，{place_text.near(self.region, p.x, p.y)}：{_ours(why)}", (p.x, p.y), ((p.x, p.y),)))


def _ours(text):
    """算路线那边的叫法换成大地图上的。边界在图上是米白色的，叫它「红线」会和飞不了的红虚线弄混。"""
    for theirs, ours in (("登记点", "奇波刷新点"), ("扫", "看"), ("红线", "边界")):
        text = text.replace(theirs, ours)
    return text


def _poly(points):
    return QPolygonF([QPointF(x, y) for x, y in points])


def _measured(points):
    """(走到每个点有多远, 点)。"""
    points = np.asarray(points, float)
    return np.r_[0., np.cumsum(np.hypot(*np.diff(points, axis=0).T))], points


def _along(run, s):
    """沿折线走到 s 的地方。"""
    return np.column_stack([np.interp(s, run[0], run[1][:, k]) for k in (0, 1)])


def _half(points):
    run = _measured(points)
    return tuple(map(float, _along(run, [run[0][-1] / 2])[0]))


def _away(points, line):
    """每个点离折线最近多远。"""
    d = np.diff(line, axis=0)
    gap = points[:, None] - line[:-1]
    t = np.clip((gap * d).sum(2) / np.maximum(1e-9, (d * d).sum(1)), 0., 1.)
    return np.hypot(*np.moveaxis(gap - t[..., None] * d, 2, 0)).min(1)


def _ways(route, changes):
    """飞的线切成一截一截，分清哪一截是改过的。每一块从传送点开始，块和块之间不连：那是传送，不是飞。"""
    out, asked = [], [(k, np.asarray(change.route, float)) for k, change in enumerate(changes) if len(change.route) > 1]
    for block in route.blocks:
        run = _measured([block.station.spot, *block.points])
        dense = _along(run, np.union1d(run[0], np.arange(0., run[0][-1], CUT_M / route.scale)))      # 原来的拐点都留着，放大了也不走样
        owner = np.full(len(dense) - 1, -1)
        for k, way in asked:
            owner[(owner < 0) & (_away((dense[1:] + dense[:-1]) / 2, way) * route.scale <= NEAR_M)] = k
        cuts = [0, *(np.flatnonzero(np.diff(owner)) + 1).tolist(), len(owner)] if len(owner) else []
        out += [(None if owner[i] < 0 else int(owner[i]), _poly(dense[i:j + 1])) for i, j in zip(cuts, cuts[1:])]
    return out


def _cause(route, trouble):
    """飞不了的一处是为什么。绕来绕去只剩一小截能飞的时候，光说「太短」不管用，要说是什么挡着。"""
    walls = [change.why.partition("，")[0] for change in route.changes if change.kind not in ("smooth", "approach")]
    return _ours(f"{walls[0]}，剩下能飞的太短" if trouble.kind == "short" and walls else trouble.why)


def _trouble(route, trouble):
    """飞不了的一处怎么说：为什么、怎么改。"""
    return f"{_cause(route, trouble)}。{_ours(trouble.fix)}"


def _amount(route, box=False):
    """能飞的话写几句：多远、多久、传送几次、能看到什么。"""
    minutes = max(1, round(route.seconds / 60))
    parts = ["能飞" if not route.troubles else f"有 {len(route.troubles)} 段飞不了，其余的能飞", f"约 {place_text.length(route.metres)}", f"约 {minutes} 分钟", f"传送 {route.transfers} 次"]
    seen = len(route.seen)
    if box:
        return [*parts, f"框里 {seen + len(route.missed)} 个奇波刷新点能看到 {seen} 个"]
    return [*parts, f"能看到 {seen} 个奇波刷新点" if seen else "路上没有奇波刷新点"]


# ---- 图层 ----
class LineLayer(QObject):
    """现在画着什么、算出了什么。line 是算好、没过期、能拿去飞的；shown 是图上画着的，重算的那一小会儿里还是上一份，免得一闪一闪。

    画的东西一变，正在算的马上作废；算完回来对不上号的扔掉。变了发 changed，开始飞了发 flown。"""
    changed = Signal()
    flown = Signal()
    _made = Signal(object, object, str)

    def __init__(self, canvas, page, drafts):
        super().__init__(page)
        self.canvas, self.page, self.drafts = canvas, page, drafts
        self.folder = Path("user_data").resolve() / "line_routes"
        self.tool, self.boxes, self.saved = "line", {}, None        # 用哪种画法；每张图框的一片；正看着存下来的哪一条
        self.kept = [], 0                                           # 这张图存下来的，和读不出来的有几个
        self.line = self.shown = self.picked = self.said = None     # said：点了「飞这条」以后说的话、带他去哪里
        self.ask = ""                                               # 框的一片为什么还没排，见 ASKS
        self.failed = self.awake = self._late = False
        self._key = self._stop = self._why = self._sure = self._off = self._listed = self._last = None
        self._planned, self._points, self._minutes = {}, {}, 0.     # 每张图最近排好的一片，换图再换回来不用重排
        self._at, self._nap, self._closed = (0., READING), NAP_S, Event()      # _at 由后台线程写：算到哪了
        self._pix = self._seen = None                               # 画好留着的一张，和画的是什么、画的时候图的中间在哪
        self._from = 0., 0.
        self._slow, self._keep = QTimer(self), QTimer(self)
        self._slow.setInterval(SLOW_MS)
        self._slow.timeout.connect(self._still)
        self._keep.setInterval(KEEP_MS)
        self._keep.setSingleShot(True)
        self._keep.timeout.connect(self.flush)
        self._made.connect(self._take)
        line_store.recall_draft(self.folder, drafts)
        self._written = drafts.version
        QApplication.instance().aboutToQuit.connect(self.flush)

    # ---- 现在画着什么 ----
    @property
    def working(self):
        return self._stop is not None

    @property
    def going(self):
        """图上有画的，或者正在画：图下面那一条要不要出来。"""
        return self.canvas.drawing or self._key is not None

    def shut(self):
        """画的线还绕着走、图上平时又不画的那些圈。画着、或者图上有算好的路线时才有：不画上，清单说「绕开禁飞区」他找不到在哪。"""
        return no_go.left_out(self.canvas.region) if self.canvas.region in ROUTED and (self.canvas.drawing or self.shown is not None) else []

    def places(self, region):
        """这张图会刷新奇波的每一处：编号 → 点。跑图要扫的、「看过的地方」画红圈的，都是这一批。"""
        if region not in self._points:
            self._points[region] = {p.id: p for p in snap.places(region)}
        return self._points[region]

    def points(self):
        return self.drafts.snapshot(self.canvas.region).points

    def _now(self):
        """现在该算、该显示哪一份：(哪种, 图, 内容, 离地多高)。没有就是 None。"""
        region, high = self.canvas.region, self._height()
        if region not in ROUTED:
            return None
        if self.saved is not None:
            return "saved", region, self.saved, high
        if self.tool == "box":
            return ("box", region, self.boxes[region], high) if region in self.boxes else None
        points = self.points()
        return ("line", region, points, high) if len(points) > 1 else None

    @staticmethod
    def _height():
        """用户在「自动跑图」里选的离地高度，和任务开跑时收的一样是 5 到 80 米。"""
        from ok import og
        executor = getattr(og, "executor", None)
        task = executor.get_task_by_class_name("KiboRouteTask") if executor is not None else None
        high = (getattr(task, "config", None) or {}).get(CLEARANCE)
        return line_route.LineRoute.clearance if high is None else min(80., max(5., float(high)))

    def wake(self):
        """用户要画线了，或者打开了「画线」这一页。在这之前只把上次的草稿画出来，不为它去读几秒地形。"""
        self.awake = True
        if self.canvas.drawing:
            self.saved = None
        if self.canvas.region in ROUTED and not self._busy():       # 先读着，松手时多半已经好了。正在跑图就等真要算的时候再读
            Thread(target=self._warm, args=(self.canvas.region, self._height()), name="draw-line-map", daemon=True).start()
        self.reload()
        self.refresh()

    def _warm(self, region, high):
        try:
            with _in_turn():
                if not self._closed.is_set():
                    line_route.open_map(region, high)
        except Exception:
            pass                                                    # 真要算的时候还会再读，那时再说

    def sketched(self):
        """画完一笔、撤了一笔、清空了。"""
        self._keep.start()
        self.refresh()

    def hold(self):
        """又动手画了：正在算的停下。框一片的要等新的框好才停，手滑点一下不能把排了半天的弄没。"""
        if self.tool == "line" or self._why == "fly":
            self._halt()

    def frame(self, stroke):
        """框好了一片。只是点了一下的不算。"""
        (x0, y0), (x1, y1) = stroke[0], stroke[-1]
        box = min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)
        if min(box[2] - box[0], box[3] - box[1]) * self.canvas.zoom >= 8:
            self.boxes[self.canvas.region] = tuple(min(max(v, 0.), MAP_PX - 1.) for v in box)

    def use(self, tool):
        self.tool, self.saved = tool, None
        self.refresh()

    def show(self, line):
        """看存下来的一条，None 是回到自己画的。"""
        self.saved = line
        self.refresh()

    def pick(self, spot):
        self.picked = spot
        self.canvas.update()

    def undo(self, clear=False):
        """撤销一笔，或者全部清空。框一片只有一个框，两样是一回事。"""
        if self.tool == "box":
            self.boxes.pop(self.canvas.region, None)
        else:
            self.drafts.undo(self.canvas.region, clear)
        self.sketched()

    def refresh(self):
        """画了、撤了、换了图、换了画法都叫一次：对不上的旧结果收掉，要算的放后台。"""
        region = self.canvas.region
        if self.saved is not None and self.saved.route.region != region:
            self.saved = None
        if self.awake and region != self._listed:
            self.reload()
        key = self._now()
        if key != self._key:
            self._halt()
            if key is None or self._key is None or not key[:2] == self._key[:2] == ("line", region):
                self.shown = None                                   # 接着画同一条线的时候旧的先留着，别的情况马上收掉
            self._key, self.line, self.picked, self.said, self.failed = key, None, None, None, False
            self.ask = self._doubt(key)
            if self._ready(key):
                self._put(self._planned[region])
            elif self.saved is not None:
                self.shown = _Picture(self.saved, self.places(region))
        if key is not None and self.line is None and self.awake and not (self.ask or self.failed or self.working):
            self._start("check" if self.saved is not None else "make", self.saved)
        self._tell()

    def _ready(self, key):
        """框的这一片已经排好了。"""
        kept = self._planned.get(key[1]) if key is not None and key[0] == "box" else None
        return kept is not None and kept.box == key[2] and line_store.same_height(kept.route, key[3])

    def _doubt(self, key):
        """框的一片要不要先问一句再排。"""
        if key is None or key[0] != "box" or key == self._sure or self._ready(key):
            return ""
        if key == self._off:
            return "stopped"
        inside = _inside(self.places(key[1]).values(), key[2])
        self._minutes = minutes_for(key[1], inside)
        return "empty" if not inside else "long" if self._minutes > LONG_MIN else ""

    def _tell(self):
        self.changed.emit()
        self.canvas.update()

    # ---- 后台算 ----
    def _start(self, why, line=None):
        """why：make 算一条新的，check 看存下来的还能不能飞，fly 核对完就飞。"""
        self._halt()
        self._stop, self._why, self._at, self._last = Event(), why, (0., READING), None
        self._nap = NAP_RUN_S if self._busy() else NAP_S
        self._slow.start()
        Thread(target=self._work, args=(self._stop, why, self._key, line), name="draw-line", daemon=True).start()

    def _halt(self):
        """不要了：让后台那个停下，它交回来的也不收。"""
        if self._stop is not None:
            self._stop.set()
        self._stop, self._why, self._late = None, None, False
        self._slow.stop()

    def _work(self, stop, why, key, line):
        """在后台线程里。只写 _at，别的都等交回界面线程再动。"""
        kind, region, what, high = key

        def tell(share, text):
            self._at = share, _ours(text)
            if kind == "box":
                sleep(self._nap)
        news = ""
        try:
            with _in_turn():
                if stop.is_set():
                    return
                world, more = line_route.open_map(region, high), dict(stopped=stop.is_set, progress=tell)
                self._at = 0., "正在算路线…" if why == "make" else "正在核对还能不能飞…"
                if line is None:
                    line = _make(world, kind, what, more)
                elif not line_store.still_flies(world, line.route):
                    news = "old" if line.box else "changed"
                    line = line if line.box else replace(line, route=line_route.from_line(world, line.drawn, **more))
        except line_route.Cancelled:
            return
        except Exception:
            logger.exception("画的线没算出来")
            line = None
        try:
            self._made.emit(stop, line, news)
        except RuntimeError:
            pass                                                    # 软件正在关，界面已经没了

    def _still(self):
        """还没算完，每 0.2 秒看一次算到哪了。"""
        self._late, self._nap = True, NAP_RUN_S if self._busy() else NAP_S
        if self._why == "make" and self.shown is not None:
            self.shown = None                                       # 这么久还没算完，旧的再挂着会被当成新的
            self.canvas.update()
        if self.words() != self._last:
            self._last = self.words()
            self.changed.emit()

    def _take(self, stop, line, news):
        if stop is not self._stop:
            return                                                  # 又画了、换了图、取消了：这一份已经没用了
        why = self._why
        self._halt()
        if line is None:
            self.failed, self.line, self.shown = True, None, None
        elif news == "old":
            self._planned.pop(self._key[1], None)
            self.ask, self.line, self.shown = "old", None, None
        else:
            if why == "make" and line.box:
                self._planned[self._key[1]] = line
            if line is not self.line:
                self._put(line)
            if news:
                self.said = CHANGED + ("，路线重新算过了。看一眼，没问题再点「飞这条」。" if line.route.flyable else "，这条现在飞不了了。"), ""
            elif why == "fly":
                self._go(line)
        self._tell()

    def _put(self, line):
        self.line, self.shown, self.picked = line, _Picture(line, self.places(line.route.region)), None

    def stop(self):
        """取消正在排的一片。"""
        self._halt()
        self._off, self._sure, self.ask = self._key, None, "stopped"
        self._tell()

    def go(self):
        """问过了，照样排；或者重新排。"""
        if self.saved is not None:                                  # 存下来的那片排过的飞不了了：照原来框的重新排
            self.tool, self.boxes[self.canvas.region], self.saved = "box", self.saved.box, None
        self._sure, self._off = self._now(), None
        self.ask = ""
        self.refresh()

    # ---- 飞 ----
    @staticmethod
    def _busy():
        """正在跑图、排着队要跑：不能再飞一条，也不能动存下来的文件，正在跑的可能就是它。"""
        from ok import og
        executor = getattr(og, "executor", None)
        task = executor.get_task_by_class_name("KiboRouteTask") if executor is not None else None
        if left := actions.counting():
            return f"{left} 秒后开始，先别碰鼠标键盘"
        going = task is not None and (task.enabled or getattr(task, "running", False) or actions.waiting(task))
        return "软件正忙着，先停下才能飞这条、改这条。" if going else ""

    def cannot(self):
        """现在为什么不能飞，能飞是空的。"""
        return "离线看图时飞不了，要正常打开软件。" if getattr(self.page, "_public_sketch", False) else self._busy()

    def fly(self):
        """飞现在这条。地形、禁飞区可能更新过，先在后台核对一遍；没变过的话眨眼就好。"""
        if self.line is None or not self.line.route.flyable or self.working or self.cannot():
            return
        self.said, self._key = None, (*self._key[:3], self._height())      # 高度可能刚改过，照现在的核对
        self._start("fly", self.line)
        self._tell()

    def _go(self, line):
        if self.cannot():
            return
        try:
            path = line_store.to_fly(self.folder, line)
        except (OSError, ValueError) as error:
            self.said = f"没存下来，先不飞：{_plain(error)}", ""
            return
        if line.name:                                               # 重新算过的话，存的那份也换成新的了
            self.saved = line
            self._key = self._now()
            self.reload()
        self._send(path)

    def _send(self, path, ask=True):
        refused = actions.fly_line(path, self.page, ask=ask)
        if refused == "tested":
            return check_first(self.page, lambda: self._send(path, ask=False))
        self.said = REFUSED.get(refused, REFUSED["none"]) if refused else GO
        if not refused:
            QTimer.singleShot(GO_MS, self, self._gone)
            self.flown.emit()

    def _gone(self):
        """过几秒还没跑起来，多半是框架问的话他点了不要，或者马上就停了：「马上开始」不能一直写着。"""
        if self.said is GO:
            self.said = None
            self.changed.emit()

    # ---- 存下来的 ----
    def reload(self):
        self._listed = self.canvas.region
        self.kept = line_store.lines(self.folder, self._listed) if self._listed in ROUTED else ([], 0)

    def is_kept(self):
        """现在画的这条已经存过了，清空的时候不用再问。"""
        return any(each.drawn == self.points() for each in self.kept[0])

    def _change(self, what, act, free=False):
        """动存下来的文件。做成了返回结果，没做成说一声、返回 None。free：碰不到正在跑的那份，什么时候都行。"""
        if busy := "" if free else self._busy():
            self.said = busy, ""
        else:
            try:
                return act()
            except (OSError, ValueError) as error:
                self.said = f"{what}：{_plain(error)}", ""
            finally:
                self.reload()
        self._tell()
        return None

    def save(self, line, name):
        fresh = not line_store.taken(self.folder, line.route.region, name)
        done = self._change("没存下来", lambda: line_store.save(self.folder, line, name), fresh)
        if done:
            self._tell()
        return done

    def rename(self, name):
        if done := self._change("名字没改成", lambda: line_store.rename(self.folder, self.saved, name)):
            self.show(done)

    def remove(self):
        if self._change("没删掉", lambda: line_store.remove(self.folder, self.saved) or True):
            self.show(None)

    def flush(self):
        """把草稿写下来，软件关了下次还在。"""
        self._keep.stop()
        if self.drafts.version == self._written:
            return
        try:
            line_store.keep_draft(self.folder, self.drafts)
            self._written = self.drafts.version
        except OSError:
            logger.warning("画的线没记下来，软件关了就没了", exc_info=True)

    def dispose(self):
        self._closed.set()
        self._halt()
        self.flush()

    # ---- 说什么 ----
    def words(self):
        """一句话说现在怎么样。"""
        return (f"「{_soft(self.saved.name)}」：" if self.saved is not None else "") + self._words()

    def _words(self):
        if self.canvas.region not in ROUTED:
            return "这张图不能自动跑，画不了线" if self.canvas.region else "等地图出来…"
        if self.failed:
            return "没算出来。换个地方画一条试试，还是不行就把运行日志发给作者"
        if self.ask:
            return ASKS[self.ask][0].format(n=self._minutes)
        if self._late:
            share, text = self._at
            return text + (f"（{share:.0%}）" if self._key[0] == "box" and share else "")
        if self.shown is not None:
            route = self.shown.line.route
            if not route.flyable:
                return f"飞不了：{_trouble(route, route.troubles[0])}"
            return "，".join(_amount(route, self.shown.line.box is not None))
        if self._key is not None:
            return "正在算…" if self.awake else "上次画的线还在，点这里接着用"
        if not self.canvas.drawing:
            return "还没画线" if self.tool == "line" else "还没框"
        if self.tool == "box":
            return "按住左键在图上拖出一块，松手就排"
        return "再点一下，或者按住拖一段" if self.points() else "按住左键在图上画一条，松手就算"

    def legend(self):
        """图上几种颜色和记号各是什么。图上没有路线就不写。"""
        if self.shown is None:
            return ""
        return LEGEND["box" if self.shown.line.box else "line"] + (f"　{FAINT_RED}" if self.shut() else "")

    def short(self):
        """图下面那一条地方窄，说短一点；整句在右边那一页。"""
        if self.failed or self.ask:
            return "没算出来，点开看怎么办" if self.failed else ASKS[self.ask][1].format(n=self._minutes)
        if self._late or self.shown is None:
            return self._words()
        route = self.shown.line.route
        return "，".join(_amount(route)[:3]) if route.flyable else "飞不了，点开看为什么"

    # ---- 画 ----
    def paint(self, painter):
        """画在点位上面，正在跑的路线和角色下面。除了正在画的这一笔，别的都画好留着：每一帧贴上去就行，挪出留的那一圈、东西变了才重画。"""
        canvas, picture = self.canvas, self.shown if self.shown is not None and self.shown.region == self.canvas.region else None
        stroke = canvas._stroke if canvas._stroke_region == canvas.region else []
        boxing = self.tool == "box" and self.saved is None
        drawn = self.saved.box or self.saved.drawn if self.saved is not None else self.boxes.get(canvas.region, ()) if boxing else self.points()
        running = picture is not None and bool(canvas.service.route_snapshot(canvas.region)["route"])
        seen = drawn, bool(stroke), picture, self.picked, running, canvas.zoom, canvas.size(), canvas.devicePixelRatioF()
        x, y = ((a - b) * canvas.zoom for a, b in zip(self._from, canvas.center))
        if seen != self._seen or max(abs(x), abs(y)) > SPARE:
            self._seen, self._from, x, y = seen, canvas.center, 0., 0.
            self._still_picture(_View(canvas), drawn, boxing or self.saved is not None and self.saved.box, bool(stroke), picture, running)
        painter.drawPixmap(round(x) - SPARE, round(y) - SPARE, self._pix)
        if stroke and boxing:
            _frame(painter, canvas, (*stroke[0], *stroke[-1]))
        elif stroke:
            sketch(painter, canvas, (*self.points()[-1:], *stroke), ends=False)
            if picture is None:
                _badge(painter, canvas._screen(*(*self.points()[:1], *stroke)[0]), "起", "#147363")
            _badge(painter, canvas._screen(*stroke[-1]), "终", "#AA4723")

    def _still_picture(self, view, drawn, boxed, drawing, picture, running):
        size = QSize(*view.size) * view.ratio
        if self._pix is None or self._pix.size() != size:
            self._pix = QPixmap(size)
            self._pix.setDevicePixelRatio(view.ratio)
        self._pix.fill(Qt.transparent)
        with QPainter(self._pix) as painter:
            if boxed and drawn and not drawing:
                _frame(painter, view, drawn)
            elif drawn and not boxed:
                sketch(painter, view, drawn, picture is not None, picture is None and not drawing)
            if running:                                             # 正在跑图：看清楚跑到哪了要紧，这一条先淡下去
                with _on_map(painter, view):
                    painter.setPen(_pen("#781668F0", 2.4))
                    for _, way in picture.ways:
                        painter.drawPolyline(way)
            elif picture is not None:
                _route(painter, view, picture)
            if self.picked is not None and picture is not None:
                _ring(painter, view, self.picked.points)


def _make(world, kind, what, more):
    """算一条新的。"""
    if kind == "line":
        return Line(line_route.from_line(world, what, **more), what)
    route = line_route.over_targets(world, _inside(world.targets, what), **more)
    if not route.flyable:
        route = replace(route, troubles=(Trouble("blocked", "框里的奇波刷新点一个都看不到", "换个地方框"),))
    return Line(route, box=what)


def _inside(points, box):
    return [p for p in points if box[0] <= p.x <= box[2] and box[1] <= p.y <= box[3]]


def _soft(name):
    """很长的英文名字中间没有能断开的地方，会把整页撑宽：每十二个字母插一个看不见的断点。"""
    return re.sub(r"([^\s\u2e80-\uffff]{12})", "\\1\u200b", name)


def _plain(error):
    return getattr(error, "strerror", None) or str(error)


# ---- 画图用的 ----
@contextmanager
def _on_map(painter, canvas):
    """这里面画的坐标是底图像素，线的粗细还是屏幕像素。"""
    painter.save()
    try:
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setBrush(Qt.NoBrush)
        painter.translate(canvas.width() / 2, canvas.height() / 2)
        painter.scale(canvas.zoom, canvas.zoom)
        painter.translate(-canvas.center[0], -canvas.center[1])
        yield
    finally:
        painter.restore()


def _pen(colour, width, dashes=None):
    pen = QPen(QColor(colour), width, Qt.SolidLine, Qt.FlatCap if dashes else Qt.RoundCap, Qt.RoundJoin)
    pen.setCosmetic(True)
    if dashes:
        pen.setDashPattern(dashes)
    return pen


def _badge(painter, pos, text, colour, shape="圆"):
    """图上和清单里的记号：白边白字。"""
    box = QRectF(pos.x() - 10, pos.y() - 10, 20, 20)
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setFont(QFont("Microsoft YaHei UI", 9, QFont.Bold))
    painter.setPen(QPen(QColor("#FFFFFF"), 1.6))
    painter.setBrush(QColor(DEEP.get(colour, colour)))
    if shape == "尖":
        painter.drawPolygon(QPolygonF([pos + QPointF(0, -10.2), pos + QPointF(10.2, 9), pos + QPointF(-10.2, 9)]))
        box.translate(0, 2)
    else:
        painter.drawRoundedRect(box, 5, 5) if shape == "方" else painter.drawEllipse(box)
    painter.drawText(box, Qt.AlignCenter, text)
    painter.restore()


def _mark(painter, pos, mark):
    """清单里一行的记号，图上的和清单里的一模一样，好对着找。红圈是「还没看的刷新点」，所以这里不用红色的圆。"""
    _badge(painter, pos, mark, *{"!": (BAD, "尖"), "×": (LOST, "圆")}.get(mark, (OTHER, "圆")))


BOLD, FAINT = (("#252437", 6), (DRAWN, 3)), (("#8C252437", 4.), ("#E6FFD167", 1.9))
EDGE = ("#A0101828", 9.6), ("#FFFFFF", 7.8), (None, 4.6)      # 路线从下往上：深边、白边、颜色。深底图上靠白边，雪地和浅草地上靠深边


class _View:
    """比画布四边各宽出一圈的一块，和画布一样能问坐标。"""

    def __init__(self, canvas):
        self.center, self.zoom, self.ratio = canvas.center, canvas.zoom, canvas.devicePixelRatioF()
        self.size = canvas.width() + 2 * SPARE, canvas.height() + 2 * SPARE

    def width(self):
        return self.size[0]

    def height(self):
        return self.size[1]

    def _screen(self, x, y):
        return QPointF(self.size[0] / 2 + (x - self.center[0]) * self.zoom, self.size[1] / 2 + (y - self.center[1]) * self.zoom)


def sketch(painter, canvas, points, faint=False, ends=True):
    """画的线。算出路线以后退到后面：淡一点、细一点，两头也不标。"""
    with _on_map(painter, canvas):
        line = _poly(points)
        for colour, width in FAINT if faint else BOLD:
            painter.setPen(_pen(colour, width))
            painter.drawPolyline(line)
    if points and ends:
        _badge(painter, canvas._screen(*points[0]), "起", "#147363")
        if len(points) > 1:
            _badge(painter, canvas._screen(*points[-1]), "终", "#AA4723")


def _route(painter, canvas, picture):
    """要飞的路线，和图上的各种记号。"""
    with _on_map(painter, canvas):
        for colour, width in EDGE:
            for k, way in picture.ways:
                painter.setPen(_pen(colour or (ROUTE if k is None else OTHER), width))
                painter.drawPolyline(way)
        for ways, looks in ((picture.skipped, (("#252437", 4.), (OTHER, 2.2, (2.4, 2.4)))), (picture.bad, (*EDGE[:2], (BAD, 4.6, (1.8, 1.9))))):
            for way in ways:
                for look_ in looks:
                    painter.setPen(_pen(*look_))
                    painter.drawPolyline(way)
    _arrows(painter, canvas, picture)
    badges = [(at, _badge, "传", ROUTE, "方") for at in picture.gates]
    if picture.runs:
        badges += [(tuple(picture.runs[0][1][1]), _badge, "起", "#147363"), (tuple(picture.runs[-1][1][-1]), _badge, "终", "#AA4723")]
    badges += [(spot.at, _mark, spot.mark) for spot in picture.spots]
    taken = []
    for at, stamp, *how in badges:
        pos = canvas._screen(*at)
        while any((pos - other).manhattanLength() < 19 for other in taken):
            pos += QPointF(20, 0)                                   # 挨得太近就往右排开，不叠在一起
        taken.append(pos)
        if -20 < pos.x() < canvas.width() + 20 and -20 < pos.y() < canvas.height() + 20:
            stamp(painter, pos, *how)


def _arrows(painter, canvas, picture):
    """每隔一段画一个小箭头：往哪边飞。"""
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(QPen(QColor("#0B3A94"), 1.2))
    painter.setBrush(QColor("#FFFFFF"))
    for run in picture.runs:
        s = np.arange(80., run[0][-1] * canvas.zoom - 20., 130.) / canvas.zoom
        for (x, y), (u, v) in zip(_along(run, s), _along(run, s + 1.) - _along(run, s - 1.)):
            pos, size = canvas._screen(x, y), math.hypot(u, v)
            if size and 0 < pos.x() < canvas.width() and 0 < pos.y() < canvas.height():
                u, v = u / size, v / size
                painter.drawPolygon(QPolygonF([pos + QPointF(6.5 * u, 6.5 * v), pos + QPointF(-4 * u - 5 * v, -4 * v + 5 * u), pos + QPointF(-4 * u + 5 * v, -4 * v - 5 * u)]))
    painter.restore()


def _ring(painter, canvas, points):
    """圈出清单里点中的那一处。一深一浅，什么底图上都看得见。"""
    xs, ys = zip(*points)
    frame = QRectF(canvas._screen(min(xs), min(ys)), canvas._screen(max(xs), max(ys))).adjusted(-24, -24, 24, 24)
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setBrush(Qt.NoBrush)
    for colour, width, line in (("#0F172A", 5, Qt.SolidLine), ("#FFFFFF", 2, Qt.DashLine)):
        painter.setPen(QPen(QColor(colour), width, line))
        painter.drawRoundedRect(frame, 14, 14)
    painter.restore()


def _frame(painter, canvas, box):
    """框的那一片。"""
    area = QRectF(canvas._screen(*box[:2]), canvas._screen(*box[2:])).normalized()
    painter.save()
    painter.setBrush(QColor(22, 104, 240, 26))
    for colour, width, line in (("#FFFFFF", 4, Qt.SolidLine), (ROUTE, 2, Qt.DashLine)):
        painter.setPen(QPen(QColor(colour), width, line))
        painter.drawRect(area)
        painter.setBrush(Qt.NoBrush)
    painter.restore()


# ---- 图下面那一条 ----
class LineBar(QWidget):
    """画的线怎么样，一句短的。点开是右边那一页。"""
    opened = Signal()

    def __init__(self, layer):
        super().__init__()
        self.layer, self.sum = layer, Button(size="small", variant="tonal")
        self.sum.setToolTip("点开看哪里和画的不一样、为什么，也能存下来、去飞")
        self.sum.clicked.connect(self.opened)
        FlowLayout(self, spacing=12).addWidget(self.sum)
        layer.changed.connect(self.refresh)
        self.refresh()

    def refresh(self):
        self.sum.setText(self.layer.short())


def open_door(widget, which):
    """带他去要改的地方（DOORS 里的一个）。只带路，勾和键都由他自己定。"""
    window = main_window(widget)
    shell = getattr(window, "_kibo_shell", None)
    if shell is not None:
        if not window.isActiveWindow():                         # 这一页在外面的小窗里：先把主窗口亮出来
            shell.open_main()
        shell.do(Press("", DOORS[which][1]))
    elif which == "hotkey":
        window.goto_global_config("Start/Stop")
    elif home := next((page for page in getattr(window, "_pages", {}).values() if type(page).__name__ == "HomeTab"), None):
        window.switch_to(home)
        home.agree.setFocus()


def check_first(widget, again) -> None:
    """软件看不到他的游戏设置，他也还没自己对过：带他去首页对一遍，对过了接着做 again，不用回来再点一次。旧界面没有地方摆，直接做。"""
    shell = getattr(main_window(widget), "_kibo_shell", None)
    shell.check_first(again) if shell is not None else again()


# ---- 右边「画线」一页 ----
class LinePanel(QScrollArea):
    """一句话、几个按钮、两张清单。要动地图的事发信号给大地图页做。窗口矮的时候自己滚，不把整页撑高。"""
    drawing = Signal(str)        # 点了「画线」line、「框一片」box
    undone = Signal(bool)        # 撤销一笔 False、清空 True
    picked = Signal(object)      # 点了清单里的一处
    chosen = Signal(object)      # 点了存下来的一条
    turned = Signal(str)         # 换到这张图

    def __init__(self, layer):
        super().__init__()
        self.layer, self.page, self._rows, self._why, self._old, self._new = layer, "spots", None, "", None, ()      # _new：刚导进来的几条
        self.tools = {"line": Button("画线", icon="pen", size="small"), "box": Button("框一片", icon="scan", size="small")}
        self.tools["line"].setToolTip("在图上画一条，软件照着它算出能飞的路线")
        self.tools["box"].setToolTip("在图上框一块，软件排出把这一片刷新点都看一遍的走法")
        self.bring = Button(t("line_in.open"), icon="folder", size="small")
        self.bring.setToolTip(t("line_in.open_tip"))
        for name, button in self.tools.items():
            button.setCheckable(True)
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            button.clicked.connect(lambda _=False, name=name: self._tool(name))
        self.head, self.note, self.warn = Label("", "subtitle", word_wrap=True), Label("", "caption", word_wrap=True), Label("", "caption", word_wrap=True)
        self.fly, self.tag = Button("飞这条", icon="play", variant="primary"), Pill("会动鼠标键盘", "warning")
        self.fly.setToolTip("自动传送、骑上坐骑，照蓝线飞一遍。只借这一趟，平时选的路线和高度飞完原样还回去")
        self.said, self.door = Label("", "secondary", word_wrap=True), Button(size="small", variant="tonal")
        self.halt, self.go = Button("取消", size="small"), Button(size="small", variant="tonal")
        self.keep, self.undo, self.clear = (Button(text, size="small") for text in ("存下来", "撤销一笔", "清空"))
        self.rename, self.remove, self.back = Button("改名", size="small"), Button("删掉", size="small", variant="danger"), Button("回到我画的", size="small")
        self.which = Button(size="small", variant="subtle"), Button(size="small", variant="subtle")
        self.spots, self.saved, self.broken = _list("和画的不一样的地方"), _list("存下来的线"), Label("", "caption", word_wrap=True)
        for button, act in ((self.fly, layer.fly), (self.door, self._open_door), (self.halt, layer.stop), (self.go, layer.go), (self.keep, self._ask_save),
                            (self.undo, lambda: self.undone.emit(False)), (self.clear, lambda: self.undone.emit(True)), (self.rename, self._ask_rename), (self.bring, self._ask_bring),
                            (self.remove, self._ask_remove), (self.back, lambda: layer.show(None))):
            button.clicked.connect(lambda _=False, act=act: act())
        for button, name in zip(self.which, ("spots", "saved")):
            button.setCheckable(True)
            button.clicked.connect(lambda _=False, name=name: self._turn(name))
        for rows, signal in ((self.spots, self.picked), (self.saved, self.chosen)):
            for act in (rows.itemClicked, rows.itemActivated):
                act.connect(lambda item, signal=signal: signal.emit(item.data(Qt.UserRole)))
        inner = QWidget()
        inner.setObjectName("scrollContents")                       # 框架认这个名字，底色才跟着主题
        column = QVBoxLayout(inner)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(8)
        for row in (self.tools.values(), (self.bring,), (self.head,), (self.note,), (self.warn,), (self.fly, self.tag), (self.said,), (self.door,), (self.halt, self.go),
                    (self.keep, self.undo, self.clear, self.rename, self.remove, self.back), self.which):
            line = QHBoxLayout()
            line.setSpacing(8)
            for widget in row:
                line.addWidget(widget)
            if not isinstance(widget, Label) and widget not in self.tools.values():
                line.addStretch()
            column.addLayout(line)
        column.addWidget(self.spots, 1)
        column.addWidget(self.saved, 1)
        column.addWidget(self.broken)
        column.addStretch()
        self.setWidget(inner)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setFocusPolicy(Qt.NoFocus)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.timer = QTimer(self)
        self.timer.setInterval(LOOK_MS)
        self.timer.timeout.connect(self.look)
        layer.changed.connect(self.refresh)
        theme.changed.connect(self._tint)
        self._tint()

    def _tint(self):
        self.warn.setStyleSheet(f"color: {look.color('warn')};")

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()
        self.layer.said = None                                      # 从首页打完勾回来，那句提醒不用再留着
        self.layer.wake()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def look(self):
        """跑图开始、停下都不会来说一声，自己每秒看一眼。"""
        if self.layer.cannot() != self._why:
            self.refresh()

    # ---- 点了什么 ----
    def _tool(self, name):
        self.drawing.emit(name)
        self.refresh()                                              # 按钮点一下自己就会翻，要照实际情况再摆一次

    def _turn(self, name):
        self.page = name
        self.refresh()

    def _open_door(self):
        if (door := self.layer.said[1]) in ROUTED:                  # 导进来的在另一张图
            self.turned.emit(door)
            self._brought(self._new)
        else:
            open_door(self, door)

    def _ask_save(self):
        line = self.layer.line                                      # 问名字的时候图上可能又变了，存的是他点的时候看见的那条
        first = line.route.blocks[0].station.name.partition("·")[0] + ("一带" if line.box else "出发")
        name, k = first, 2
        while line_store.taken(self.layer.folder, line.route.region, name):
            name, k = f"{first} {k}", k + 1

        def done(name):
            if self.layer.save(line, name):
                show_toast(self, f"存好了，在「存下来的」里：{name}")
        self._ask_name("给这条线起个名字", name, line.route.region, "", done)

    def _ask_rename(self):
        old = self.layer.saved
        self._ask_name("改个名字", old.name, old.route.region, old.name, self.layer.rename)

    def _ask_name(self, title, text, region, own, done):
        """问一个名字。存不了的当场说为什么；重名的问一句要不要换掉。own 是它自己现在的名字，不算重名。"""
        dialog = Dialog(self, title, ok_text="好", cancel_text="算了", width=420)
        tip = "存好以后在「存下来的」那张清单里，点它就能看、能飞。"
        edit, why, sure = QLineEdit(text), Label(tip, "secondary", word_wrap=True), []
        why.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        why.setMinimumHeight(3 * why.fontMetrics().lineSpacing())  # 先留好地方：换成长的一句时框不会跟着变高，字会被切掉
        edit.setAccessibleName("名字")
        edit.selectAll()

        def fine():
            name = edit.text().strip()
            if wrong := line_store.wrong_name(name):
                why.setText(wrong)
            elif name.casefold() != own.casefold() and line_store.taken(self.layer.folder, region, name) and name not in sure:
                sure.append(name)
                why.setText(f"已经有一条叫「{name}」的，要换掉它吗？换掉就找不回来了。不想换就改个名字。")
                dialog.ok_button.setText("换掉它")
            else:
                return True
            return False

        def typed():
            sure.clear()
            why.setText(tip)
            dialog.ok_button.setText("好")
        dialog.validate = fine
        edit.textChanged.connect(typed)
        dialog.body.addWidget(edit)
        dialog.body.addWidget(why)
        dialog.accepted.connect(lambda: done(edit.text().strip()))
        dialog.accepted.connect(dialog.deleteLater)
        dialog.rejected.connect(dialog.deleteLater)
        dialog.open()
        edit.setFocus()

    def _ask_bring(self):
        """把更好的地图里画的线搬过来。"""
        from src.ui.line_import_panel import ImportDialog          # 它也用这里的东西，点了再读
        dialog = ImportDialog(self.layer, self)
        dialog.brought.connect(self._brought)
        dialog.accepted.connect(dialog.deleteLater)
        dialog.rejected.connect(dialog.deleteLater)
        dialog.open()

    def _brought(self, lines):
        """导好了：翻到「存下来的」，这张图上有的就先打开头一条。在另一张图的，说清楚，给个钮换过去：清单里只有这张图的。"""
        layer, self.page, self._new = self.layer, "saved", lines
        layer.reload()
        here = [line for line in lines if line.route.region == layer.canvas.region]
        if first := next((line for line in here if line_store.path_of(layer.folder, line).exists()), None):      # 换来换去的工夫可能删了、改了名
            self.chosen.emit(first)
        counts = [(region, n) for region in ROUTED if (n := sum(line.route.region == region for line in lines))]
        there = [region for region, _ in counts if region != layer.canvas.region]
        names = "、".join(REGIONS[region] for region in there)
        layer.said = "".join((t("line_in.done", n=len(lines), maps="，".join(t("line_in.done_map", map=REGIONS[region], n=n) for region, n in counts)),
                              t("line_in.here") if here else "", t("line_in.there", map=names) if here and there else t("line_in.only_there") if there else "")), there[0] if there else ""
        self.refresh()

    def _ask_remove(self):
        if QMessageBox.question(self, "删掉这条线", f"把「{self.layer.saved.name}」删掉？删掉后找不回来。",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self.layer.remove()

    # ---- 摆出来 ----
    def refresh(self):
        if not self.isVisible():
            return
        layer = self.layer
        line, saved, picture = layer.line, layer.saved, layer.shown
        route = picture.line.route if picture is not None else None
        self._why = layer.cannot()
        if self._why:
            layer.said = None                                       # 已经开始了，刚才那句「马上开始」不用再留着
        for name, button in self.tools.items():
            button.setChecked(layer.canvas.drawing and layer.tool == name)
            button.setEnabled(layer.canvas.region in ROUTED)
        self.head.setText(layer.words())
        self.note.setText(self._notes(route))
        self.note.setVisible(bool(self.note.text()))
        self.warn.setVisible(route is not None and route.flyable and not route.exact)
        self.warn.setText("这台电脑没有地形数据，软件不知道山有多高：飞的时候可能撞山、卡住，用时也更不准。")
        self.fly.setEnabled(line is not None and line.route.flyable and not self._why and not layer.working)
        said, door = (self._why, "") if self._why else layer.said or ("", "")
        self.said.setText(said)
        self.said.setVisible(bool(said))
        self.door.setText(t("line_in.turn", map=REGIONS[door]) if door in ROUTED else DOORS[door][0] if door else "")
        self.door.setVisible(bool(door))
        self.halt.setVisible(layer.working and layer._late and layer._key[0] == "box")
        self.go.setText({"long": "照样排"}.get(layer.ask, "重新排"))
        self.go.setVisible(layer.ask in ("long", "stopped", "old"))
        any_drawn = bool(layer.points()) if layer.tool == "line" else layer.canvas.region in layer.boxes
        self.keep.setEnabled(line is not None and line.route.flyable)
        self.undo.setEnabled(any_drawn)
        self.clear.setEnabled(any_drawn)
        for button in (self.keep, self.undo, self.clear):
            button.setVisible(saved is None and (button is not self.undo or layer.tool == "line"))
        for button in (self.rename, self.remove, self.back):
            button.setVisible(saved is not None)
        self._lists(picture)

    def _notes(self, route):
        layer = self.layer
        if layer.ask == "long":
            return "想快一点就框小一些。照样排的话，中间随时能取消。"
        if route is None:
            if layer._key is not None:
                return ""
            if layer.canvas.drawing:
                return "软件会排出把框里的奇波刷新点都看一遍的走法，能传送就传送。框得越大，排得越久。" if layer.tool == "box" else "算出来以后，哪里和画的不一样、为什么，都会写在这里。"
            return "点「画线」，在图上按住左键拖出一条，松手就算出能飞的路线。\n也可以「框一片」，软件自己排出把这一片都看一遍的走法。"
        shaky = [_ours(change.why) + "。" for change in route.changes if change.kind == "smooth"]
        high = route.exact and route.missed and route.clearance > line_route.LineRoute.clearance
        return "".join(["用时是估的，只算飞和传送，不算打开游戏。" if route.flyable else "", *shaky,
                        f"现在是离地 {route.clearance:.0f} 米飞，飞得越高看到的越少。想多看到几个，在「进阶」的「自动跑图」里把「飞多高」调低。" if high else ""])

    def _lists(self, picture):
        layer, (kept, bad) = self.layer, self.layer.kept
        spots = picture.spots if picture is not None else []
        if picture is not self._old and picture is not None and layer.saved is None:
            self.page = "spots"                                     # 新画的算好了，先看哪里不一样；正翻着存下来的就不打扰
        self._old = picture
        rows = spots, kept, layer.saved
        if rows != self._rows:
            self._rows = (list(spots), list(kept), layer.saved)
            _fill(self.spots, [(spot.why, _tile(spot.mark), spot) for spot in spots])
            _fill(self.saved, [(_about(each), None, each) for each in kept], layer.saved)
            self._fit()
        box = picture is not None and picture.line.box is not None
        first = f"飞不了的 {len(spots)} 处" if picture is not None and not picture.line.route.flyable else f"看不到的 {len(spots)} 个" if box else f"不一样的 {len(spots)} 处"
        self.which[0].setText(first if spots else "一个不漏" if box else "和画的一样")
        self.which[0].setVisible(picture is not None)
        self.which[1].setText(f"存下来的 {len(kept)} 条")
        self.which[1].setVisible(bool(kept or bad))
        page = "saved" if picture is None or self.page == "saved" and (kept or bad) else "spots"
        for button, name in zip(self.which, ("spots", "saved")):
            button.setChecked(name == page)
        self.spots.setVisible(page == "spots" and bool(spots))
        self.saved.setVisible(page == "saved" and bool(kept))
        self.broken.setVisible(page == "saved" and bad > 0)
        self.broken.setText(f"另外有 {bad} 个文件读不出来，没列在这里。")

    def _fit(self):
        """一句话有长有短，按现在的宽度折行，每一行给够高度。"""
        for rows in (self.spots, self.saved):                       # 按这一页的宽度算：清单藏着的时候，它自己的宽度还不对
            width = max(60, self.viewport().width() - 12 - (34 if rows is self.spots else 6))      # 滚动条和边占 12，记号占 34
            for item in map(rows.item, range(rows.count())):
                text = rows.fontMetrics().boundingRect(QRect(0, 0, width, 9999), Qt.TextWordWrap, item.text())
                item.setSizeHint(QSize(0, max(34, text.height() + 14)))


def _list(name):
    rows = QListWidget()
    rows.setAccessibleName(name)
    rows.setWordWrap(True)
    rows.setIconSize(QSize(22, 22))
    rows.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    rows.setVerticalScrollMode(QListWidget.ScrollPerPixel)
    rows.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)      # 高度有多少用多少，自己滚
    rows.setMinimumHeight(120)
    return rows


def _fill(rows, texts, chosen=None):
    """换一批，正看着的位置留着。"""
    bar = rows.verticalScrollBar()
    top = bar.value()
    rows.clear()
    for text, icon, data in texts:
        item = QListWidgetItem(text, rows)
        item.setData(Qt.UserRole, data)
        if icon is not None:
            item.setIcon(icon)
        if chosen is not None and data == chosen:
            rows.setCurrentItem(item)
    bar.setValue(top)


def _about(line):
    """存下来的一条在清单里怎么写。"""
    route, day = line.route, line.made[5:16].replace("T", " ")
    return f"{line.name}\n约 {place_text.length(route.metres)}，约 {max(1, round(route.seconds / 60))} 分钟，{day} 存的"


def _tile(mark):
    tile = QPixmap(44, 44)
    tile.setDevicePixelRatio(2)
    tile.fill(Qt.transparent)
    with QPainter(tile) as painter:
        _mark(painter, QPointF(11, 11), mark)
    return QIcon(tile)
