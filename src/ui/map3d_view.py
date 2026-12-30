"""「立体地图」：完整的碰撞网格、实时飞行高度。显卡在自己的线程里画地形（map3d_gl），文字、图标、按钮用 QPainter 画在上面。

只读地图和跑图任务放出来的高度，不产生任何键鼠输入。没有定时器：地图、镜头、人的位置有变化才要一张新的，最多每秒 30 张；
收起来、最小化了一张都不要，过一会儿把显存也放掉。显卡开不起来就发 gave_up，地图页换回原来的 ReliefView。
"""
from __future__ import annotations

import math
import time
from functools import lru_cache

import numpy as np
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QPushButton

from src.kibo import live_height, map3d_data
from src.kibo.mesh_sketch import drafts
from src.kibo.patrol import PROJECTIONS, REGIONS
from src.ui import look, map3d_gl
from src.ui import map3d_scene as scene3d
from src.ui.ReliefView import ReliefView, draw_walk_stops

FRAME_MS = 34                               # 最多每秒 30 张
REST_MS = 60_000                            # 收起来这么久就把显存放掉；马上又点回来不用重新读
ZOOM_LOW, ZOOM_HIGH = 1 / 16, 10.           # 比平面图能凑得更近
GLIDE, GLIDE_PX = .28, 90.                  # 跟着人走时每一张追上这么多；一下差出这么多像素就直接跳过去
HIDDEN_M = 6.                               # 人被挡住这么多，旁边写一句
BEHIND_M = 25.                              # 图标被挡住，但离挡住它的东西不到这么远：照样画，不然山坡背后的全没了
LEVEL_M, CUT_M, ROOF_M = 500., (22., 130.), 6.       # 比人高的地方画多大一圈斜纹（到八成都是实的，盖住侧面图看的 400 米）；切开多大一圈（最小、最大）；切在脚上面最多这么高
CURTAIN = 110                               # 最近这么多个点垂帘子到地面
STRIP_H, STRIP_W = 164, 560                 # 左下角那块：多高、最宽
SMALL_W, SMALL_H = 720, 600                 # 画面比这小，左下角先只写离地几米，点一下才展开
SINK_M = 60.                                # 空中那条线画完，后面的路用这么长一段慢慢落到地面
AGAIN_S, REOPEN_S = 60., 2.                 # 显卡断了，这么久以前没断过就重开一次；先等这么一会儿，驱动刚重启完开不出来
NO_HEIGHT, LOST_HEIGHT = "自动飞的时候才有高度", "这会儿还不知道多高"
HEIGHTS = np.array([top for top, _ in look.FLOWN[:-1]], float)
AHEAD, LATER, DRAFT, PLAN, NO_GO = "#FFFFFF", "#D6E2EE", "#FFD167", "#7DFFD5", "#FF7E80"
FACE = "Microsoft YaHei UI"


@lru_cache(maxsize=8)
def _has(region):
    return region in PROJECTIONS and map3d_data.find(region) is not None


def usable(region):
    """这张图能不能用新的立体图：两个显卡小包在、网格文件在。只看文件，显卡行不行要真开了才知道。"""
    return region is not None and _has(region) and map3d_gl.available()


class Screen:
    """画好的那一张上，底图坐标 → 界面上的位置。ReliefView 那几样画图标的照着用。"""

    def __init__(self, frame, data, ratio):
        self.frame, self.data, self.ratio = frame, data, ratio

    def world(self, x, y, height=None):
        wx, wz = self.data.world(x, y)
        if height is None:
            height = self.data.surface.at(wx, wz)
        return None if height is None else (wx, height, wz)

    def at(self, x, y, height=None):
        """(界面上的位置, 离挡住它的东西多远)；没有地形、在镜头后面的是 None。"""
        point = self.world(x, y, height)
        if point is None:
            return None
        spots, behind = self.frame.seen([point])
        return None if math.isnan(spots[0, 0]) else (tuple((spots[0, :2] / self.ratio).tolist()), float(behind[0]))

    def project(self, x, y):
        found = self.at(x, y)
        return found[0] if found is not None and found[1] <= BEHIND_M else None


class _Tag:
    """ReliefView 的几个画法只问它是哪张图。"""

    def __init__(self, region):
        self.region = region


class Map3DView(ReliefView):
    gave_up = Signal(bool)                  # 换回原来那套。真：没有这张图的数据；假：显卡不行
    _drawn = Signal()                       # 显卡那条线程画好了一张
    live = True

    def __init__(self, canvas):
        super().__init__(canvas)
        self._timer.setInterval(FRAME_MS)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._draw = self._frame = self._asked = self._key = None
        self._texture = self._press = self._centre = None
        self._since, self._broke = 0., -math.inf        # 上回要一张、上回显卡断了是什么时候
        self._air = self._next = None       # 要走的线在空中的那一段，一行是 (x, 高度, z, 底下多高)，世界米；下一个点画在哪
        self._running = self._covered = self._ahead_left = False
        self._strip_open = None             # 左下角那块展开没有；None 是看画面大小
        self._offset = 0.                   # 镜头看着的那一点比匀过的地面高多少：跟着人飞的时候不是 0
        self._line_key, self._lines = None, ()
        self._flown_key, self._flown = None, ()
        self._strip = None                  # (哪一刻的 Flight, Profile)
        self._strip_box = QRectF()
        self._points_key, self._found = None, ([], None)
        self._ui = None
        self._rest = QTimer(self, singleShot=True, interval=REST_MS)
        self._rest.timeout.connect(self._let_go)
        self._drawn.connect(self._arrived)
        self._cut, self._below = None, []   # 正切开着哪里 (x, z, 半径, 多高以上不画, 脚下多高)；底下还有哪几层
        self.inside = QPushButton("看里面", self)
        self.inside.setToolTip("把正中间这一圈的洞顶、屋顶切开。底下还有一层的，再点一下接着往下切")
        self.inside.setCursor(Qt.PointingHandCursor)
        self.inside.clicked.connect(self._cut_down)
        self.inside.hide()
        self.setAccessibleName("立体地图，可平移、旋转和缩放，双击回到自己")

    # ---- 开、收 ----

    def _let_go(self):
        """放掉显卡里的东西。"""
        if self._draw is not None:
            self._draw.close()
        self._draw = self._frame = self._asked = self._key = self._texture = self._ui = None
        self._layer = None

    def _reset(self):
        self._drag = self._hover = self._press = None
        self._hover_text = ""
        self.unsetCursor()
        if self._disposed:
            self._let_go()

    def showEvent(self, event):
        self._rest.stop()
        super().showEvent(event)

    def hideEvent(self, event):
        super().hideEvent(event)
        if not self._disposed:
            self._rest.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.inside.setGeometry(self.width() - 13 - 74, 78, 74, 28)
        if self.isVisible():
            self.sync()

    def event(self, event):
        done = super().event(event)
        if event.type() in (QEvent.PaletteChange, QEvent.DevicePixelRatioChange) and hasattr(self, "_running"):      # 换了深色浅色；拖到了缩放比例不同的屏
            self.sync()
        return done

    def _arrived(self):
        draw = self._draw
        if draw is None or self._disposed:
            return
        if draw.failed:                     # 画成过的多半是驱动重启、更新了：重开一次；一分钟里断两回就算了
            before, self._broke = self._broke, time.monotonic()
            again = self._frame is not None and self._broke - before > AGAIN_S
            self._let_go()
            if again:
                self._status("显卡刚才断了一下，正在重开…", True)
                self.sync()
            else:
                self.gave_up.emit(draw.empty)
            return
        if draw.frame is not None and draw.frame is not self._frame:
            self._frame = draw.frame
            self._status("")
            self._measure()
            self.update()
        if self._asked is None or self._timer.isActive() is False:
            self.sync()

    # ---- 要画什么 ----

    def sync(self):
        """有没有变化；变了就要一张新的。地图页每来一个位置、每动一下都会叫，没变化的时候只是比一比。"""
        if self._disposed or not self.isVisible() or not self.width() or not self.height() or self.window().isMinimized():
            return
        canvas = self.canvas
        canvas.ensure_region()
        region = canvas.region
        data = canvas.map_data() if getattr(canvas, "public", False) is True else canvas.service.maps.get(region)
        display = getattr(data, "display", {})
        texture = display.get(2) if display.get(2) is not None else display.get(8)
        if self._draw is not None and (self._draw.region != region or self._texture is not texture):
            self._let_go()
            self._centre = self._cut = None
            self._offset = 0.
        if texture is None:
            self._status(canvas.public_status or ("等待" + REGIONS[region] + "底图…" if region in REGIONS else "正在加载区域底图…"), True)
            return
        if self._draw is None:
            if (left := REOPEN_S - (time.monotonic() - self._broke)) > 0:
                self._timer.start(math.ceil(left * 1000))
                return
            self._texture, self._layer = texture, _Tag(region)
            self._draw = map3d_gl.Renderer(region, texture, ready=self._drawn.emit)
            self._status("正在打开" + REGIONS[region] + "的立体地图…", True)
        if self._draw.world is None or self._draw.failed:
            return
        wait = FRAME_MS - (time.monotonic() - self._since) * 1000
        if wait > 3:
            if not self._timer.isActive():
                self._timer.start(math.ceil(wait))
            return
        scene, key, moving = self._scene()
        if key != self._key:
            now = time.monotonic()
            self._key, self._asked, self._since = key, scene, max(now - FRAME_MS / 2000, min(now, self._since + FRAME_MS / 1000))     # 晚了的那一点补回来，平均下来还是每秒 30 张
            self._draw.ask(scene)
        if moving and not self._timer.isActive():
            self._timer.start(FRAME_MS)
        ui = self._ui_key()
        if ui != self._ui:                  # 地形没变，只是图标、字变了
            self._ui = ui
            self.update()

    def flight(self):
        """自动飞的时候现在多高；没有就是 None。"""
        height = getattr(self.canvas.service, "height", None)
        return height.now(self.canvas.region) if isinstance(height, live_height.LiveHeight) and not self.canvas.public else None

    def _scene(self):
        """现在该画成什么样 → (Scene, 用来比有没有变的一串, 还在滑动)。"""
        canvas, draw, now = self.canvas, self._draw, self.flight()
        data, region = draw.world.data, canvas.region
        goal, moving = tuple(map(float, canvas.center)), False
        ratio = self.devicePixelRatioF()
        zoom = max(ZOOM_LOW, min(ZOOM_HIGH, canvas.zoom))
        old = self._centre
        if (old is not None and canvas.follow and not self._drag and self.window().isActiveWindow()
                and .4 < math.dist(old, goal) * zoom < GLIDE_PX):
            goal, moving = tuple(a + (b - a) * GLIDE for a, b in zip(old, goal)), True        # 位置一秒来几回，中间滑过去
        elif old is not None and canvas.follow and math.dist(old, goal) * zoom <= .4:
            goal = old
        self._centre = goal
        x, z = data.world(*goal)
        ground = draw.relief.smooth(x, z)
        if canvas.follow and now is not None:
            up = now.z - ground
            self._offset = up if abs(up - self._offset) * zoom / data.scale > GLIDE_PX * 2 else self._offset + (up - self._offset) * (GLIDE if moving else 1.)
        elif canvas.follow or self._centre is None:
            self._offset = 0.
        reach = self.height() * data.scale / zoom
        cut, height = None, ground + self._offset
        if self._cut is not None:
            cut = self._cut[:4]
            if math.dist((x, z), cut[:2]) < cut[2] * 1.6 and now is None:
                height = self._cut[4] + 1.
        self._show_cut(x, z, reach)
        size = max(8, round(self.width() * ratio)), max(8, round(self.height() * ratio))
        camera = scene3d.Camera((x, height, z), data.scale / zoom / ratio, self.yaw, self.pitch, size)
        camera = draw.relief.clear(camera) if cut is None else scene3d.Camera(camera.target, camera.metres, camera.yaw, max(camera.pitch, 34.), size)
        level = None
        if now is not None:
            wx, wz = data.world(now.x, now.y)
            level = float(wx), float(now.z), float(wz), LEVEL_M
        lines = (*self._routes(data, region, now), *self._trail(data, region, now))
        dark = look.color("scene") == look.COLORS["scene"][0]
        mist = tuple(v / 255 for v in bytes.fromhex(look.color("scene")[1:]))
        key = (tuple(round(v, 2) for v in camera.target), round(camera.metres, 6), camera.yaw, camera.pitch, size, cut, level, dark, tuple(map(id, lines)))
        return scene3d.Scene(camera, dark, mist, lines, cut, level, 18. * ratio), key, moving

    def _show_cut(self, x, z, reach):
        """「看里面」什么时候有、写什么。"""
        key, floors = self._draw.floors
        if self._cut is None:
            self._below = floors if key == (round(x / 2), round(z / 2)) else []
        self._reach = reach
        words = "看里面" if self._cut is None else "再往下" if self._below else "盖回去"
        if self.inside.text() != words:
            self.inside.setText(words)
        if self.inside.isHidden() == bool(self._below or self._cut is not None):
            self.inside.setVisible(bool(self._below or self._cut is not None))

    def _cut_down(self):
        if not self._below:
            self._cut = None
        else:
            (low, high), self._below = self._below[0], self._below[1:]
            at = self._cut[:3] if self._cut is not None else (*self._draw.world.data.world(*self._centre), max(CUT_M[0], min(CUT_M[1], self._reach * .46)))
            self._cut = *(round(float(v), 1) for v in at), low + max(2., min(ROOF_M, high - low - .5)), low
        self.sync()

    def _routes(self, data, region, now):
        """要走的、画的、预览的线，还有禁飞区。"""
        canvas = self.canvas
        preview = canvas.preview_route
        previewing = getattr(canvas, "previewing", False) is True or preview is not None
        route = {"route": ()} if previewing or canvas.public else canvas.service.route_snapshot(region)
        active, target = tuple(route["route"]), route.get("target_index")
        line = () if previewing else drafts.snapshot(region).points
        planned = tuple(preview.points) if preview and preview.region == region else ()
        zones = tuple(tuple(zone["polygon"]) for zone in canvas.service.no_go(region) if zone["polygon"])
        self._route, self._running = (active, target, line, planned), bool(route.get("running"))
        key = active, target, line, planned, zones, now and (now.x, now.y, now.z, now.path)
        if key != self._line_key:
            drape, stroke = (lambda points: scene3d.drape(data, points)), scene3d.polyline
            made = [stroke(drape((*zone, zone[0])), NO_GO, 2.) for zone in zones]
            made += [stroke(drape(line), DRAFT, 2.6), stroke(drape(planned), PLAN, 2.8)]
            rest = active if target is None else active[max(0, target - (0 if now is not None else 1)):]
            self._strip = self._air = None
            if now is not None:             # 眼前这一段画在要飞到的高度上，不贴地
                found = live_height.profile(now, canvas.service.height.trail(region)[-160:])
                self._strip = now, found
                if found is not None:
                    self._air = self._ahead(data, now, found)
                    made.append(stroke(self._air[:, :3], AHEAD, 2.8))
                    seen = next((k for k in range(len(rest) - 1, -1, -1) if math.dist(rest[k], now.path[-1]) < 1), len(rest))
                    made.append(self._later(data, now, found, rest[seen + 1:]))
                    rest = ()               # 眼前这一段已经画在空中了，后面的接着它画
            made.append(stroke(drape(rest), LATER, 2.2))
            self._line_key, self._lines = key, tuple(one for one in made if one is not None)
        return self._lines

    @staticmethod
    def _ahead(data, now, found):
        """侧面图上那条「要飞到的高度」摆回地图上：沿着接下来要走的线。"""
        at = np.array([data.world(x, y) for x, y in now.path], float)
        far = np.r_[0., np.cumsum(np.hypot(*np.diff(at, axis=0).T))]
        high = np.where(np.isfinite(found.need), found.need, now.z)
        near = np.clip(found.s / 40., 0, 1)                                     # 从现在的高度慢慢接上去
        high = now.z + (high - now.z) * near
        return np.c_[np.interp(found.s, far, at[:, 0]), high, np.interp(found.s, far, at[:, 1]), found.surface]

    def _later(self, data, now, found, rest):
        """再后面的路：接着空中那条的头，慢慢落到地面，画成虚线。"""
        at = np.array([data.world(x, y) for x, y in now.path], float)
        far = np.r_[0., np.cumsum(np.hypot(*np.diff(at, axis=0).T))]
        head = data.pixel(self._air[-1, 0], self._air[-1, 2])
        line = scene3d.drape(data, (head, *(spot for spot, d in zip(now.path, far) if d > found.s[-1] + .5), *rest))
        if len(line) < 2:
            return None
        gone = np.r_[0., np.cumsum(np.hypot(*np.diff(line[:, [0, 2]], axis=0).T))]
        line[:, 1] += (self._air[-1, 1] - line[0, 1]) * np.clip(1 - gone / SINK_M, 0., 1.)
        return scene3d.polyline(line, LATER, 2.2, breaks=np.arange(len(line) - 1) % 5 > 2)

    def _trail(self, data, region, now):
        height = getattr(self.canvas.service, "height", None)
        rows = height.trail(region) if isinstance(height, live_height.LiveHeight) and not self.canvas.public else []
        key = region, len(rows), rows[-1] if rows else None, now and (now.x, now.y, now.z)
        if key != self._flown_key:
            self._flown_key, self._flown = key, ()
            if now is not None:
                rows = [*rows, (now.x, now.y, now.z, now.ground)]
            if len(rows) > 1:
                flat = np.array(rows, float)
                x, z = data.world(flat[:, 0], flat[:, 1])
                at = np.c_[x, flat[:, 2], z]
                gone = np.linalg.norm(np.diff(at[:, [0, 2]], axis=0), axis=1) > live_height.JUMP_M
                at[1:-1] = np.where((gone[1:] | gone[:-1])[:, None], at[1:-1], (at[:-2] + 2 * at[1:-1] + at[2:]) / 4)   # 位置两格两格地跳，匀一下
                ink = scene3d.colours([one for _, one in look.FLOWN])[np.searchsorted(HEIGHTS, flat[:, 2] - flat[:, 3], side="right")]
                cut = max(0, len(at) - CURTAIN)
                made = [scene3d.polyline(at[:cut + 1], ink[:cut + 1], 3.2, breaks=gone[:cut])] if cut else []
                made.append(scene3d.polyline(at[cut:], ink[cut:], 3.8, breaks=gone[cut:], ground=flat[cut:, 3]))
                self._flown = tuple(one for one in made if one is not None)
        return self._flown

    def _ui_key(self):
        canvas = self.canvas
        fix = canvas.service.state()
        now = self.flight()
        return (fix.fix, getattr(fix, "x", 0), getattr(fix, "y", 0), getattr(fix, "heading", None), now and now.at, canvas.selected_point,
                len(canvas.enabled), canvas.show_hints, repr(getattr(canvas.service, "marks_version", 0)), canvas.preview_next, self._message, self._hover_text, self._running)

    # ---- 画 ----

    def paintEvent(self, event):
        painter = QPainter(self)
        try:
            font = QFont(FACE)
            font.setPixelSize(look.FONTS["note"][0])
            painter.setFont(font)
            frame = self._frame
            if frame is None or self._layer is None or self._layer.region != self.canvas.region:
                painter.fillRect(self.rect(), QColor(look.color("scene")))
                painter.setPen(QColor(look.color("text")))
                painter.drawText(self.rect().adjusted(8, 0, -8, -16), Qt.AlignCenter | Qt.TextWordWrap, self._message)
                return
            pixels = frame.image
            image = QImage(pixels.data, pixels.shape[1], pixels.shape[0], pixels.strides[0], QImage.Format_RGB32)
            painter.drawImage(self.rect(), image)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            screen = Screen(frame, self._draw.world.data, frame.scene.camera.size[0] / self.width())
            self._stops(painter, screen)
            self._icons(painter, screen)
            if not self.canvas.public or getattr(self.canvas, "public_marks", False) is True:
                self._player_and_marks(painter, screen)
            self._chrome(painter, frame)
        finally:
            painter.end()

    def screen(self, x, y):
        """底图坐标现在画在哪。画布上的蛋巢、宝箱、插的针都从这里问；在画面外、被山挡住的给一个很远的地方。"""
        if self._frame is not None and self._draw is not None and self._draw.world is not None:
            spot = Screen(self._frame, self._draw.world.data, self._frame.scene.camera.size[0] / max(1, self.width())).project(x, y)
            if spot is not None:
                return QPointF(*spot)
        return QPointF(-1e5, -1e5)

    def _nearby(self, data):
        """这一带的点位和它们在哪（世界米）。挑一遍要好几毫秒，镜头挪出一小段才重挑，转来转去不用。"""
        canvas = self.canvas
        skip, step = canvas.chests.skip() if canvas.chests is not None else frozenset(), 120 / canvas.zoom
        key = canvas.region, *(round(v / step) for v in self._centre), canvas.zoom, self.size(), frozenset(canvas.enabled), skip, canvas.selected_point
        if key != self._points_key:
            side = 2.2 * max(self.width(), self.height())
            points = [p for p in canvas.data.visible(canvas.region, self._centre, canvas.zoom, side, side, canvas.enabled, skip=skip) if p != canvas.selected_point]
            flat = np.array([data.world(p.x, p.y) for p in points]).reshape(-1, 2)
            self._points_key, self._found = key, (points, np.c_[flat[:, 0], data.surface.sample(flat[:, 0], flat[:, 1]), flat[:, 1]])
        return self._found

    def _icons(self, painter, screen):
        """点位图标。先画远的；近的把它盖住时，远的就不画。"""
        canvas, camera = self.canvas, screen.frame.scene.camera
        canvas._hits.clear()
        if canvas.data is not None and canvas.enabled:
            points, where = self._nearby(screen.data)
            if points:
                spots, behind = screen.frame.seen(where)
                show = [k for k in np.argsort(spots[:, 2]) if behind[k] <= BEHIND_M and spots[k, 2] < camera.distance * 4 + 400]
                taken, kept = set(), []
                for k in show:
                    cell = int(spots[k, 0] / screen.ratio // 26), int(spots[k, 1] / screen.ratio // 26)
                    if cell not in taken:
                        taken.add(cell)
                        kept.append(k)
                for k in reversed(kept):
                    near = max(.55, min(1.1, camera.distance / spots[k, 2]))
                    size = round(max(16, 30 * near) / 2) * 2
                    spot = QPointF(*(spots[k, :2] / screen.ratio))
                    painter.setOpacity(.45 if behind[k] > 0 else 1.)
                    painter.drawPixmap(spot - QPointF(size / 2, size / 2), canvas._marker(points[k], canvas.categories[points[k].category], size))
                    canvas._hits.append((spot, size / 2, points[k]))
                painter.setOpacity(1.)
        for layer in (canvas.eggs if canvas.swept is not None and canvas.swept.on else None, canvas.chests, canvas.day_chests):
            if layer is not None:
                painter.save()
                layer.paint(painter)
                painter.restore()
        self._hits = [(spot, point) for spot, _, point in canvas._hits]
        selected = canvas.selected_point
        if selected and selected.region == canvas.region:
            found = screen.at(selected.x, selected.y)
            if found is not None and self.rect().contains(QPointF(*found[0]).toPoint()):
                spot = QPointF(*found[0])
                painter.setPen(QPen(QColor("white"), 2))
                painter.setBrush(QColor(look.COLORS["good"][1]))
                painter.drawEllipse(spot, 8., 8.)
                canvas._hits.append((spot, 10, selected))
                self._pill(painter, selected.name, spot.x(), spot.y() - 26)
            elif getattr(canvas.preview_route, "preview_kind", None):
                self._pill(painter, "选中的地方不在画面里", self.width() / 2, 26)
        if canvas.go is not None:
            painter.save()
            canvas.go.paint(painter)
            painter.restore()

    def _stops(self, painter, screen):
        """线的起点、终点、下一个点。"""
        active, target, line, planned = getattr(self, "_route", ((), None, (), ()))
        preview, line = self.canvas.preview_route, planned or line
        font = painter.font()
        if line:
            closed = len(line) > 2 and line[0] == line[-1]
            if planned and closed and len(planned) == 3 and getattr(preview, "key", None) in ("field-preview", "sample-preview", "air-preview"):
                draw_walk_stops(painter, self.rect(), screen.project(*line[0]), screen.project(*line[1]))
            else:
                for index, label, colour in ((0, "往返", "#147363"),) if closed else ((0, "起", "#147363"), (-1, "终", "#AA4723"))[:len(line)]:
                    if (spot := screen.project(*line[index])) is not None:
                        wide = 19 if closed else 11
                        painter.setPen(QPen(QColor("white"), 1.5))
                        painter.setBrush(QColor(colour))
                        painter.drawEllipse(QPointF(*spot), wide, 11.)
                        painter.drawText(QRectF(spot[0] - wide, spot[1] - 11, 2 * wide, 22), Qt.AlignCenter, label)
        upcoming = getattr(self.canvas, "preview_next", None)
        if upcoming is None and target is not None and 0 <= target < len(active):
            upcoming = active[target]
        self._next = high = low = None
        if upcoming is not None and self._air is not None:      # 要走的线从这一点的空中过：圈套在线上，垂一根细线到地面
            x, z = screen.data.world(*upcoming)
            gap = np.hypot(self._air[:, 0] - x, self._air[:, 2] - z)
            high, low = self._air[gap.argmin(), [1, 3]] if gap.min() < 6 else (None, None)
        if upcoming is not None and (found := screen.at(*upcoming, high)) is not None and found[1] <= BEHIND_M:
            self._next = QPointF(*found[0])
            foot = screen.at(*upcoming, low) if high is not None and np.isfinite(low) else None
            painter.setBrush(Qt.NoBrush)
            for colour, wide in (("#402408", 5.), ("#FFB347", 2.6)):
                if foot is not None:
                    painter.setPen(QPen(QColor(colour), wide / 2))
                    painter.drawLine(self._next + QPointF(0, 9), QPointF(*foot[0]))
                painter.setPen(QPen(QColor(colour), wide))
                painter.drawEllipse(self._next, 9., 9.)
        painter.setFont(font)

    def _player_and_marks(self, painter, screen):
        canvas, region = self.canvas, self._layer.region
        fix, now, self._covered = canvas.service.state(), self.flight(), False
        self._markers_only(painter, screen)
        if canvas.public or not (now is not None or fix.fix and fix.region == region):
            return
        x, y = (now.x, now.y) if now is not None else (fix.x, fix.y)
        if canvas.follow and self._centre is not None and math.dist(self._centre, (x, y)) * canvas.zoom < GLIDE_PX:
            x, y = self._centre             # 镜头在滑，人跟着一起滑，不会在正中间来回抖
        foot = screen.at(x, y, now and now.ground)
        head = screen.at(x, y, now.z) if now is not None else foot
        if head is None:
            return
        spot = QPointF(*head[0])
        if now is not None and foot is not None:
            low = QPointF(*foot[0])
            painter.setBrush(Qt.NoBrush)
            for colour, wide in ((QColor(8, 14, 24, 190), 4.4), (QColor("white"), 2.)):
                painter.setPen(QPen(colour, wide, Qt.SolidLine, Qt.RoundCap))
                painter.drawLine(spot, low)
                painter.drawEllipse(low, 9., 9. * math.sin(math.radians(screen.frame.scene.camera.pitch)))
        heading = fix.heading if fix.fix else None
        if heading is not None:
            turn = math.radians(heading - self.yaw)
            heading = math.degrees(math.atan2(math.sin(turn), math.cos(turn) * math.sin(math.radians(screen.frame.scene.camera.pitch))))
        pin = canvas._player(heading)
        painter.setOpacity(.5 if head[1] > 0 else 1.)           # 在洞里、在山背后：看得出不是站在挡着的那块石头上
        painter.drawPixmap(QPointF(spot.x() - pin.width() / 2, spot.y() - pin.height() / 2), pin)
        painter.setOpacity(1.)
        if now is not None:
            if self._air is not None:       # 字写在要走的线的另一边，别盖住眼前这一段
                turn = np.nanmean(screen.frame.seen(self._air[:30, :3])[0][:, 0]) / screen.ratio - spot.x()
                self._ahead_left = bool(turn < 0) if abs(turn) > 12 else self._ahead_left
            self._pill(painter, f"离地 {now.above:.0f} 米", spot.x() + (24 if self._ahead_left else -24), spot.y() - 14, side=1 if self._ahead_left else -1, face="panel")
        elif head[1] > HIDDEN_M:
            self._covered = bool(self._below) and self._cut is None
            self._pill(painter, "人可能在里面，点「看里面」" if self._covered else "人可能在这后面", spot.x(), spot.y() + 34)

    def _markers_only(self, painter, screen):
        """特殊奇波的星和问号，照原来立体图那样画；人自己画，不要它那一份。"""
        canvas = self.canvas
        public, canvas.public = canvas.public, True
        try:
            self._markers(painter, screen, None)
        finally:
            canvas.public = public

    # ---- 压在图上的字和小块 ----

    def _pill(self, painter, words, x, y, side=0, face="note", ink="text"):
        """一小块字。x、y 是中间在哪；side 为 1 时 x 是左边，-1 是右边。出了边就往里挪。"""
        painter.save()
        size, weight = look.FONTS[face]
        font = QFont(FACE)
        font.setPixelSize(size)
        font.setWeight(QFont.Weight(weight))
        painter.setFont(font)
        wide, high = painter.fontMetrics().horizontalAdvance(words) + 18, size + 12
        x = max(6., min(self.width() - wide - 6., x - wide * (1 - side) / 2))
        box = QRectF(x, max(6., min(self.height() - high - 6., y - high / 2)), wide, high)
        self._card(painter, box, 7)
        painter.setPen(QColor(look.color(ink)))
        painter.drawText(box, Qt.AlignCenter, words)
        painter.restore()
        return box

    @staticmethod
    def _card(painter, box, round_):
        paper, rim = QColor(look.color("scene_card")), QColor(look.color("border"))
        paper.setAlphaF(.93)
        painter.setPen(QPen(rim, 1))
        painter.setBrush(paper)
        painter.drawRoundedRect(box.adjusted(.5, .5, -.5, -.5), round_, round_)

    def _chrome(self, painter, frame):
        self._needle(painter)
        if self.width() >= 220:
            self._ruler(painter, frame)
        if self._drag and self._drag[0] == Qt.RightButton:
            self._pill(painter, f"朝{self._way()}看，往下 {self.pitch:.0f}°", 12, 26, side=1)
        elif self._hover_text:
            self._pill(painter, self._hover_text, 12, 26, side=1)
        fix = self.canvas.service.state()
        self._strip_box = QRectF()
        if not self.canvas.public and self.canvas.preview_route is None:
            if self.flight() is not None:
                if self._strip is not None and self._opened():
                    self._profile(painter)
                elif self._strip is not None and self._roomy():
                    self._strip_box = self._pill(painter, f"离地 {self._strip[0].above:.0f} 米，点开看前面", 12, self._floor() - 14, side=1)
            elif fix.fix and fix.region == self.canvas.region:
                self._pill(painter, LOST_HEIGHT if self._running else NO_HEIGHT, 12, self._floor() - 14, side=1, ink="text2")
        self._look_button()

    def _roomy(self):
        return self.height() > 260 and self.width() > 420

    def _opened(self):
        return self._roomy() and (self.width() >= SMALL_W and self.height() >= SMALL_H if self._strip_open is None else self._strip_open)

    def _way(self):
        return ("北", "东北", "东", "东南", "南", "西南", "西", "西北")[round(self.yaw / 45) % 8]

    def _floor(self):
        """左下角那一块的底边：「去这里」那一条出来时让到它上面。"""
        go = self.canvas.go
        return self.height() - 12 - (go.height() + 10 if go is not None and go.isVisible() and not go.up else 0)

    def _look_button(self):
        key = look.color("scene_card"), look.color("accent"), self._cut is not None or self._covered
        if getattr(self, "_styled", None) != key:
            self._styled = key
            self.inside.setStyleSheet(
                f"QPushButton {{color:{look.color('on_accent' if key[2] else 'text')}; background:{key[1] if key[2] else key[0]}; border:1px solid {key[1] if key[2] else look.color('border')};"
                f" border-radius:7px; font-size:{look.FONTS['note'][0]}px;}} QPushButton:hover {{border-color:{look.color('text2')};}}")

    def _needle(self, painter):
        """指北针，点一下转回正北。"""
        painter.save()
        self._card(painter, QRectF(self.width() - 13 - 52, 13, 52, 52), 26)
        painter.translate(self.width() - 39, 39)
        painter.rotate(-self.yaw)
        painter.setPen(Qt.NoPen)
        for colour in (look.color("higher"), look.color("text3")):
            shape = QPainterPath(QPointF(0, -17))
            shape.lineTo(5.5, 0)
            shape.lineTo(-5.5, 0)
            shape.closeSubpath()
            painter.setBrush(QColor(colour))
            painter.drawPath(shape)
            painter.rotate(180)
        painter.restore()

    def _ruler(self, painter, frame):
        """画面正中的比例。"""
        metres = frame.scene.camera.metres * frame.scene.camera.size[0] / self.width()
        length = max((v for v in (1, 2, 5, 10, 20, 50, 100, 200, 500) if v / metres <= 90), default=1)
        span, right, low = length / metres, self.width() - 22, self.height() - 22
        painter.save()
        wide = max(span, painter.fontMetrics().horizontalAdvance(f"{length} 米"))
        self._card(painter, QRectF(right - wide - 10, low - 28, wide + 20, 38), 7)
        painter.setPen(QColor(look.color("text")))
        painter.drawText(QRectF(right - wide, low - 26, wide, 18), Qt.AlignCenter, f"{length} 米")
        painter.setPen(QPen(QColor(look.color("text2")), 1.4))
        left = right - wide / 2 - span / 2
        painter.drawPolyline([QPointF(left, low - 5), QPointF(left, low), QPointF(left + span, low), QPointF(left + span, low - 5)])
        painter.restore()

    def _profile(self, painter):
        """左下角：现在离地多少，前面几百米的地高高低低、要飞到多高。"""
        now, found = self._strip
        box = QRectF(12, self._floor() - STRIP_H, min(STRIP_W, max(400, self.width() // 2), self.width() - 24), STRIP_H)
        self._strip_box = box
        painter.save()
        self._card(painter, box, 10)
        ink = {name: QColor(look.color(name)) for name in ("text", "text2", "text3", "border", "accent", "scene_card", "higher")}
        font = QFont(FACE)

        def face(name):
            font.setPixelSize(look.FONTS[name][0])
            font.setWeight(QFont.Weight(look.FONTS[name][1]))
            painter.setFont(font)
        left = box.left() + 14
        face("note")
        painter.setPen(ink["text2"])
        painter.drawText(QPointF(left, box.top() + 23), "离地")
        face("today")
        painter.setPen(ink["text"])
        number = f"{now.above:.0f}"
        painter.drawText(QPointF(left, box.top() + 54), number)
        wide = painter.fontMetrics().horizontalAdvance(number)
        face("note")
        painter.setPen(ink["text2"])
        painter.drawText(QPointF(left + wide + 5, box.top() + 54), "米")
        painter.drawText(QPointF(left, box.top() + 74), f"可能差 {max(1., now.sigma):.0f} 米左右")
        self._ramp(painter, left, box.top() + 101, ink)
        if found is None:
            painter.restore()
            return
        area = QRectF(box.left() + 192, box.top() + 32, box.width() - 192 - 14, box.height() - 32 - 24)
        painter.setPen(ink["text3"])
        painter.drawText(QPointF(area.left() - 46, box.top() + 20), "比现在高几米")
        words = "要飞到的高度"                # 名字写在图外面，线怎么走都压不到
        wide = painter.fontMetrics().horizontalAdvance(words)
        painter.setPen(ink["text2"])
        painter.drawText(QPointF(area.right() - wide, box.top() + 20), words)
        painter.setPen(self._dashed(ink["text2"]))
        painter.drawLine(QPointF(area.right() - wide - 30, box.top() + 15.5), QPointF(area.right() - wide - 6, box.top() + 15.5))
        s, surface, need = found.s, found.surface, found.need
        behind = np.array(found.behind)
        start, end = min(-40., float(behind[0, 0])), max(120., float(s[-1]))
        every = np.concatenate([surface[np.isfinite(surface)], need[np.isfinite(need)], behind[:, 1], behind[:, 2]])
        low, high = float(every.min()), float(every.max())
        low, high = low - (high - low) * .06 - 2, max(high + 4, low + 60)
        px = lambda v: area.left() + (v - start) / (end - start) * area.width()
        py = lambda v: area.bottom() - (v - low) / (high - low) * area.height()
        step = next(v for v in (10, 20, 50, 100, 200, 500) if (high - low) / v <= 4.4)
        for v in range(math.ceil((low - now.z) / step) * step, int(high - now.z) + 1, step):
            y = py(now.z + v)
            painter.setPen(QPen(ink["border"], 1))
            painter.drawLine(QPointF(area.left(), round(y) + .5), QPointF(area.right(), round(y) + .5))
            painter.setPen(ink["text3"])
            painter.drawText(QRectF(area.left() - 46, y - 9, 40, 18), Qt.AlignRight | Qt.AlignVCenter, f"{v:+d}" if v else "0")
        whole = np.r_[np.c_[behind[:-1, 0], behind[:-1, 2]], np.c_[s, surface]]
        whole = whole[np.isfinite(whole[:, 1])]
        path = QPainterPath(QPointF(px(whole[0, 0]), area.bottom()))
        for a, b in whole:
            path.lineTo(px(a), py(b))
        path.lineTo(px(whole[-1, 0]), area.bottom())
        wash = QColor(ink["text3"])
        wash.setAlphaF(.26)
        painter.setPen(Qt.NoPen)
        painter.setBrush(wash)
        painter.drawPath(path)
        painter.setBrush(Qt.NoBrush)

        def stroke(rows, pen):
            line = QPainterPath()
            for k, (a, b) in enumerate(rows):
                line.lineTo(px(a), py(b)) if k else line.moveTo(px(a), py(b))
            painter.setPen(pen)
            painter.drawPath(line)
        stroke(whole, QPen(ink["text3"], 1.4))
        want = np.c_[s, need][np.isfinite(need)]
        stroke(want, self._dashed(ink["text2"]))
        stroke(behind[:, :2], QPen(ink["accent"], 2.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        spot = QPointF(px(0), py(now.z))
        painter.setPen(QPen(ink["text3"], 1))
        painter.drawLine(spot, QPointF(px(0), py(now.ground)))
        painter.setPen(QPen(ink["scene_card"], 2))
        painter.setBrush(ink["accent"])
        painter.drawEllipse(spot, 5.5, 5.5)
        low_line = area.bottom() + 16
        painter.setPen(ink["text3"])
        for v, words in ((0, "现在"), *(((200, "前面 200 米"), (400, "400 米")) if end > 280 else ((100, "前面 100 米"), (200, "200 米")))):
            if v <= end + 12:
                wide = painter.fontMetrics().horizontalAdvance(words)
                painter.drawText(QPointF(min(area.right() - wide, max(area.left(), px(v) - wide / 2)), low_line), words)
        if self._hover is not None and area.contains(self._hover) and not self._drag:
            self._read_strip(painter, area, self._hover.x(), start + (self._hover.x() - area.left()) / area.width() * (end - start), found, ink)
        painter.restore()

    @staticmethod
    def _dashed(colour):
        pen = QPen(colour, 1.5)
        pen.setDashPattern([4, 2.7])
        return pen

    def _read_strip(self, painter, area, x, s, found, ink):
        """鼠标停在侧面图上：那里地多高、要离地多高。"""
        painter.setPen(QPen(ink["text3"], 1))
        painter.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))
        if s < 0:
            row = min(found.behind, key=lambda one: abs(one[0] - s))
            words = f"刚才 {-row[0]:.0f} 米处：离地 {row[1] - row[2]:.0f} 米"
        else:
            k = int(np.abs(found.s - s).argmin())
            if not (np.isfinite(found.surface[k]) and np.isfinite(found.need[k])):
                return
            words = f"前面 {found.s[k]:.0f} 米：底下比这里{'高' if (up := found.surface[k] - found.behind[-1][2]) >= 0 else '低'} {abs(up):.0f} 米，要离地 {found.need[k] - found.surface[k]:.0f} 米"
        self._pill(painter, words, x, area.top() - 28)

    @staticmethod
    def _ramp(painter, left, top, ink):
        """飞过的线什么颜色是离地多高；红斜纹是比人高的地方。"""
        wide = 22
        painter.setPen(ink["text2"])
        painter.drawText(QPointF(left, top - 6), "飞过的线：离地几米")
        for k, (_, colour) in enumerate(look.FLOWN):
            painter.setPen(QPen(ink["text3"], .6))              # 最浅的那格在白底上要靠这道边才看得见
            painter.setBrush(QColor(colour))
            painter.drawRect(QRectF(left + k * wide, top, wide - 3, 6))
        painter.setPen(ink["text3"])
        for k, (limit, _) in enumerate(look.FLOWN[:-1]):
            painter.drawText(QRectF(left + (k + 1) * wide - 16, top + 7, 30, 16), Qt.AlignCenter, f"{limit}")
        box = QRectF(left, top + 30, 20, 12)
        painter.save()
        painter.setClipRect(box)
        wash = QColor(ink["higher"])
        wash.setAlphaF(.18)
        painter.fillRect(box, wash)
        painter.setPen(QPen(ink["higher"], 3))
        for k in range(4):
            painter.drawLine(QPointF(left - 6 + 10 * k, box.bottom() + 2), QPointF(left + 10 + 10 * k, box.top() - 2))
        painter.restore()
        painter.setPen(ink["text2"])
        painter.drawText(QPointF(left + 26, top + 40), "附近比人高的地方")

    # ---- 鼠标 ----

    def _measure(self):
        """鼠标停着的地方多高；停在图标上就先说名字。"""
        self._hover_text = ""
        tip = "点一下收起" if self._hover is not None and self._strip_box.contains(self._hover) and self._opened() else ""
        if tip != self.toolTip():
            self.setToolTip(tip)
        frame = self._frame
        if frame is None or self._hover is None or self._drag or self._strip_box.contains(self._hover):
            return
        if self._next is not None and (self._next - self._hover).manhattanLength() < 14:
            self._hover_text = "下一个要到的地方"
            return
        spot = frame.pick(*(v * frame.scene.camera.size[0] / self.width() for v in (self._hover.x(), self._hover.y())))
        if spot is None:
            return
        ground = self._draw.world.data.surface.at(spot[0], spot[2]) if self._draw is not None and self._draw.world is not None else None
        words = f"海拔 {spot[1]:.0f} 米"
        if ground is not None and spot[1] - ground > 2.5:
            words += f"，比下面的地高 {spot[1] - ground:.0f} 米"
        name = next((point.name for at, point in reversed(self._hits) if (at - self._hover).manhattanLength() < 18), "")
        self._hover_text = f"{name}，{words}" if name else words

    def wheelEvent(self, event):
        event.accept()
        turn = event.angleDelta().y()
        if turn and self._draw is not None:
            self.canvas.zoom = min(ZOOM_HIGH, max(ZOOM_LOW, self.canvas.zoom * 1.25 ** max(-12, min(12, turn / 120))))
            self.sync()

    def mousePressEvent(self, event):
        event.accept()
        if event.button() not in (Qt.LeftButton, Qt.RightButton) or self._asked is None:
            return
        at = event.position()
        if event.button() == Qt.LeftButton and (at - QPointF(self.width() - 39, 39)).manhattanLength() < 34:
            self.yaw = 0.
            self.sync()
            return
        if self._strip_box.contains(at):    # 点一下收起、展开
            self._strip_open = not self._opened()
            self.setToolTip("")
            self.update()
            return
        camera = self._asked.camera
        grip = camera.plane(at.x() * camera.size[0] / self.width(), at.y() * camera.size[1] / self.height(), camera.target[1])
        self._drag, self._press = (event.button(), at, self._centre, self.yaw, self.pitch, camera, grip), at
        self._hover_text = ""
        self.setCursor(Qt.ClosedHandCursor if event.button() == Qt.LeftButton else Qt.SizeAllCursor)

    def mouseMoveEvent(self, event):
        event.accept()
        self._hover = at = event.position()
        if not self._drag:
            self._measure()
            self.update()
            return
        button, start, centre, yaw, pitch, camera, grip = self._drag
        if not event.buttons() & button:
            self._drag = None
            self.unsetCursor()
            return
        delta = at - start
        if button == Qt.RightButton:
            self.yaw = (yaw + delta.x() * .36) % 360
            self.pitch = max(scene3d.PITCH_LOW, min(scene3d.PITCH_HIGH, pitch + delta.y() * .23))
        elif self._press is None or delta.manhattanLength() >= 5:       # 抓着的那一点一直在鼠标底下，和平面图一样
            self._press = None
            x, z = camera.plane(at.x() * camera.size[0] / self.width(), at.y() * camera.size[1] / self.height(), camera.target[1])
            scale = self._draw.world.data.scale if self._draw is not None and self._draw.world is not None else 1.
            self.canvas.follow = False
            self.canvas.center = tuple(max(0., min(8191., v)) for v in (centre[0] + (grip[0] - x) / scale, centre[1] - (grip[1] - z) / scale))
        self.sync()

    def mouseReleaseEvent(self, event):
        event.accept()
        tapped, self._drag, press = self._drag is not None and event.button() == Qt.LeftButton and self._press is not None, None, self._press
        self._press = None
        self.unsetCursor()
        self.sync()
        self.update()
        if tapped and self._frame is not None:
            camera = self._frame.scene.camera
            spot = self._frame.pick(press.x() * camera.size[0] / self.width(), press.y() * camera.size[1] / self.height())
            xy = tuple(map(float, self._draw.world.data.pixel(spot[0], spot[2]))) if spot is not None else None
            self.canvas.tap(press, event.globalPosition().toPoint(), xy)

    def mouseDoubleClickEvent(self, event):
        event.accept()
        if event.button() != Qt.LeftButton:
            return
        self._drag = self._press = None
        if self.canvas.go is not None:
            self.canvas.go.drop()
        self.yaw, self.pitch = 0., scene3d.PITCH
        if not self.canvas.preview_route and not self.canvas.selected_point:
            self.canvas.recenter()
        self.sync()
