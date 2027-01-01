"""ok 内置「大地图」页。复用 apmap 的定位线程与渲染函数，只读截屏。

显示定位、路线进度和特殊奇波发现位置。
"""

from __future__ import annotations

import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread
from functools import cache
from src.kibo.susu import MAP_FILE, icon_file, load
from src.kibo.sweep_store import region_index
from PySide6.QtWidgets import QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout, QToolTip, QButtonGroup, QStackedWidget
from PySide6.QtGui import QKeySequence, QShortcut
from html import escape

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QApplication, QHBoxLayout, QMenu, QMessageBox, QSizePolicy, QWidget
from ok.ui.qt.kit import Button, Card, ComboBox, Dialog, FlowLayout, Label, Switch, show_toast
from ok.ui.qt.kit.feedback import Pill
from ok import Icon
from ok.ui.qt.widget.CustomTab import CustomTab

from src.kibo.map_service import NOTICE_SECONDS, MapService
from src.kibo.special_alerts import SpecialAlerts
from src.kibo.live_height import LiveHeight
from src.kibo.live_web import LiveWeb
from src.kibo.mesh_sketch import drafts, from_screen
from src.kibo import mesh_gaps, scan_range, world_chests

# 副屏/手机网页地图留到后续版本（主人 2026-12-10：1.0 不带）。代码保留，改成 True 即恢复入口。
PHONE_MAP_ENABLED = False
from src.kibo.day_plan import CHEST, EGG
from src.kibo.kibo_marks import is_over
from src.kibo.records import RecordBook, source_of
from src.kibo.sweep_store import SweepStore, ground_radius
from src.ui.floating import main_window
from src.ui.line_layer import FAINT_RED, LineBar, LineLayer, LinePanel, open_door, sketch
from src.ui.mascot import RouteStatePill
from src.ui.chest_layer import ChestBar, ChestLayer, ChestPanel, named
from src.ui.day_chest_layer import DayChestBar, DayChestLayer
from src.ui.egg_layer import EggGo, EggLayer, EggToggle, words as egg_words
from src.ui.go_layer import GoBar
from src.ui.swept_layer import FADED, SweptBar, SweptLayer, SweptPanel, mark_lines, show_doubted, spot
from src.ui.texts import t
from src.ui.ui_state import Button as Press

ZOOM_MIN, ZOOM_MAX, ZOOM_DEFAULT = 1 / 16, 2.0, 0.5
FITS = 80      # 空着的不到这么高，几处摆不开，只看一处
NARROW = 740  # 窗口窄于这么多，右边那一页和地图只能露一个
BACKGROUND = QColor("#0A0F22")


def _preview_distances(point, route, fix, generation, now):
    """仅在真实的 PC 同区定位帧上显示水平直线距离，绝不产生路线进度。"""
    from src.kibo.patrol_mesh.apc_entry import current_fix
    from src.kibo.patrol_mesh.apc_flight import coordinate
    if point is None or not coordinate((point.x, point.y)) or not current_fix(fix, point.region, generation, now):
        return ""

    def distance(target):
        east, south = target[0]-fix.xy[0], target[1]-fix.xy[1]
        metres = math.hypot(east, south)*fix.scale
        if metres <= 1.5:
            return "约 2 米内"
        bearing = math.degrees(math.atan2(east, -south)) % 360
        direction = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")[int((bearing+22.5)//45) % 8]
        return f"{direction} {metres:.0f} 米"

    labels = []
    if getattr(route, "key", None) in ("sample-preview", "field-preview"):
        if (route.region != point.region or len(route.points) != 3 or route.points[0] != route.points[2]
                or not all(coordinate(p) for p in route.points)):
            return ""
        labels.append("起点" + distance(route.points[0]))
        labels.append("折返" + distance(route.points[1]))
    name = "蛋点" if getattr(point, "category", None) == "eggNest" else "群落"
    labels.append(name + distance((point.x, point.y)))
    return "直线距离 · " + "　".join(labels)


@cache
def _render():
    from bsm import render
    return render


def pil_to_pixmap(image) -> QPixmap:
    if image.mode != "RGBA":
        image = image.convert("RGBA")
    buffer = image.tobytes()
    qimage = QImage(buffer, image.width, image.height, QImage.Format_RGBA8888)
    return QPixmap.fromImage(qimage.copy())


_gap_layers = {}   # 区域 -> (QPixmap, 原点, 每格像素) 或 None（这张图没有网格）
_gap_results = {}  # 后台线程算好、还没转成 QPixmap 的结果
_gap_jobs = set()


def gap_layer(region):
    """「无网格区域」图层（主人 2026-12-22）。第一次要在后台查一遍网格（新芽山谷约 40 秒，之后读缓存），
    算好之前返回 None。QPixmap 只在界面线程里做。"""
    if region in _gap_layers:
        return _gap_layers[region]
    if region in _gap_results:
        result = _gap_results.pop(region)
        _gap_layers[region] = (None if result is None
                               else (pil_to_pixmap(mesh_gaps.overlay(result[0])), result[1], result[2]))
        return _gap_layers[region]
    if region and region not in _gap_jobs:
        _gap_jobs.add(region)

        def work():
            try:
                result = mesh_gaps.load(region)
            except Exception:
                logging.getLogger(__name__).exception("无网格区域计算失败")
                result = None
            _gap_results[region] = result
            _gap_jobs.discard(region)

        Thread(target=work, name="mesh-gaps", daemon=True).start()
    return None


def gap_pending(region):
    return region in _gap_jobs


@cache
def terrain_pixmap(region):
    from src.kibo.terrain import overlay
    image = overlay(region)
    return pil_to_pixmap(image) if image is not None else None


class MapCanvas(QWidget):
    return_to_flat = Signal()
    homing = Signal()  # 要回到自己那里了

    def __init__(self, service: MapService, auto_region=lambda: True):
        super().__init__()
        self.relief = None
        self._no_3d = {}                    # 哪张图用不上新的立体图、为什么；None 是显卡不行，哪张都不行
        self.preview_route = None
        self.previewing = False
        self.preview_fix = None
        self.preview_next = None
        self.public = False
        self.public_marks = False
        self.public_status = ""
        self._atlas = self._atlas_job = self._atlas_pool = None
        self._atlas_region = None
        self._atlas_timer = QTimer(self)
        self._atlas_timer.timeout.connect(self._ready_atlas)
        self.service = service
        self.auto_region = auto_region
        self.region: str | None = None
        self.center = (4096.0, 4096.0)
        self.zoom = ZOOM_DEFAULT
        self.drawing = False
        self._stroke = []
        self._stroke_region = None
        self.terrain_visible = False
        self.gaps_visible = False
        self.swept = None  # 扫过的地方，大地图页装上；单独用画布时没有
        self.eggs = None   # 有蛋的蛋巢，也是大地图页装上
        self.chests = None # 每日宝箱以外的宝箱，同上
        self.day_chests = None  # 每日宝箱在哪，同上
        self.line = None   # 画的线和算出来的路线，同上
        self.go = None     # 点了一处以后的「去这里」，同上
        self.whole = None  # 右上角的「打开地图」，摆在别的页旁边时才露，同上
        self._gap_wake = False
        self._drawn = 0.
        self._redraw = QTimer(self, singleShot=True)
        self._redraw.timeout.connect(self.on_frame)
        self.show_hints = True  # 没看清但像真的那几只，默认画出，点「可能还有」能藏起来
        self.follow = True
        self._drag = None
        self._cache_key = None
        self._cache = None  # (pixmap, dx, dy)
        self.data_error = ""
        try:
            self.data = load() if MAP_FILE.is_file() else None
        except Exception as error:
            logging.getLogger(__name__).exception("素素地图数据加载失败")
            self.data = None
            self.data_error = str(error)
        self.categories = {c.key: c for c in self.data.categories} if self.data else {}
        self.enabled = self.data.defaults.copy() if self.data else set()
        self.selected_point = None
        self._hits = []
        self._pins: dict[str, QPixmap] = {}
        self._scaled = {}
        self._markers = {}
        self.show_spawn = False
        self.spawn_cache = {}
        self._players: dict = {}
        self.setMinimumHeight(200)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)

    def _new_relief(self):
        """新的立体图（显卡画，完整的碰撞网格）用得上就用它，不行就用原来那套。换了图、显卡开不起来也从这里换。"""
        from src.ui import map3d_view
        from src.ui.ReliefView import ReliefView
        kind = map3d_view.Map3DView if not self.why_no_3d() and map3d_view.usable(self.region) else ReliefView
        if type(self.relief) is kind:
            return False
        old, self.relief = self.relief, kind(self)
        if kind is map3d_view.Map3DView:
            self.relief.gave_up.connect(self._drop_3d)
        if old is not None:
            self.relief.yaw, self.relief.pitch = old.yaw, max(25., min(80., old.pitch))
            old.hide()
            old.dispose()
            old.deleteLater()
        return True

    def why_no_3d(self):
        return self._no_3d.get(None) or self._no_3d.get(self.region, "")

    def _drop_3d(self, empty=False):
        """显卡不行：这一回开着软件都用原来那套。empty 是这张图的数据没准备好：只停这一张，收起来再点开就重新试。"""
        self._no_3d[self.region if empty else None] = "游戏数据还没准备好，过一会儿再点开试试" if empty else "这台电脑的显卡开不了立体地图"
        if self.relief is not None and not self.relief.isHidden():
            self.set_relief(True)

    def set_relief(self, enabled):
        if enabled:
            self.edit_sketch(False)
            self._hits.clear()
            self._new_relief()
            self.relief.setGeometry(self.rect())
            self.relief.show()
            self.relief.raise_()
        elif self.relief is not None:
            self.relief.hide()
            self._no_3d = {region: why for region, why in self._no_3d.items() if region is None}
            self.zoom = min(ZOOM_MAX, self.zoom)         # 立体图能凑得更近
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.relief is not None:
            self.relief.setGeometry(self.rect())
        if self.go is not None:
            self.go.place()

    def _cancel_atlas(self):
        self._atlas_timer.stop()
        if self._atlas_job is not None:
            future, cancel = self._atlas_job
            cancel.set()
            future.cancel()
        self._atlas = self._atlas_region = self._atlas_job = self._cache_key = None
        self.public_status = ""

    def set_public(self, enabled):
        self.public = enabled
        self.public_marks = False
        if not enabled:
            self._cancel_atlas()
            if self._atlas_pool is not None:
                self._atlas_pool.shutdown(wait=False, cancel_futures=True)
                self._atlas_pool = None

    def map_data(self):
        if not self.public:
            return self.service.maps.get(self.region)
        if self.region != self._atlas_region:
            self._cancel_atlas()
            self._atlas_region = self.region
            if self.region not in ("xysg", "fls"):
                self.public_status = "离线浏览支持新芽山谷和弗利斯城邦"
                return None
            from src.ui.ReliefView import PublicAtlas
            self.public_status = "正在加载公开地图…"
            if self._atlas_pool is None:
                self._atlas_pool = ThreadPoolExecutor(1, thread_name_prefix="kibo-public")
            cancel = Event()
            self._atlas_job = self._atlas_pool.submit(PublicAtlas.read, self.region, cancel.is_set), cancel
            self._atlas_timer.start(40)
        return self._atlas

    def _ready_atlas(self):
        if self._atlas_job is None or not self._atlas_job[0].done():
            return
        future, cancel = self._atlas_job
        self._atlas_timer.stop()
        self._atlas_job = None
        if not self.public or cancel.is_set() or self._atlas_region != self.region:
            self._cancel_atlas()
            return
        try:
            atlas = future.result()
            if atlas.region != self.region:
                raise ValueError("底图区域不符")
            self._atlas = atlas
            self.public_status = ""
        except Exception:
            self.public_status = "公开地图不完整，请检查本机瓦片"
        self.update()

    def dispose(self):
        self._redraw.stop()
        self.set_public(False)
        if self.relief is not None:
            self.relief.dispose()

    def update(self, *args):
        if self.relief is not None and not self.relief.isHidden():
            if self._new_relief():
                return self.set_relief(True)
            self.relief.sync()
            self.relief.update()
        else:
            super().update(*args)

    # ---- 数据 ----
    def on_frame(self, beside=False):
        """来了新位置。beside：摆在别的页旁边的那一份，整张重画很费，0.3 秒里最多画一次，晚一点补上。"""
        if beside and (wait := .3 - (time.monotonic() - self._drawn)) > 0:
            if not self._redraw.isActive():
                self._redraw.start(math.ceil(wait * 1000))
            return
        fix = self.service.state()
        if not fix.fix:
            self._look_again()
            return
        if self.follow and self.auto_region() and self.region != fix.region:
            self.region = fix.region
            self._cache_key = None
        if self.follow and self.region == fix.region:
            self.center = (float(fix.x), float(fix.y))
        self._look_again()

    def _look_again(self):
        """来了新位置。新的立体图自己比一比有没有变，人站着不动就一笔都不重画；别的照常重画。"""
        relief = self.relief
        if relief is not None and getattr(relief, "live", False) is True and not relief.isHidden() and not self._new_relief():
            relief.sync()
        else:
            self.update()

    def ensure_region(self):
        if not self.public and self.auto_region() and self.region not in self.service.maps and self.service.maps:
            self.region = next(iter(self.service.maps))
            self._cache_key = None

    # ---- 绘制 ----
    def _wake_for_gaps(self):
        """无网格图层还在后台算：一秒后再画一次。同时只排一个，免得每次重画都再排一个、越叠越多（审查 2026-12-22）。"""
        if self._gap_wake:
            return
        self._gap_wake = True

        def wake():
            self._gap_wake = False
            self.update()
        QTimer.singleShot(1000, wake)

    def _base(self):
        data = self.map_data()
        if data is None:
            return None
        cx, cy = self.center
        key = (self.region, round(cx * self.zoom), round(cy * self.zoom), self.zoom, self.width(), self.height())
        key += (self.show_spawn,)
        if key != self._cache_key:
            from bsm.sweep import spawn_mask
            spawn = spawn_mask(self.region, region_index(self.data, self.region)) if self.show_spawn and self.data else None
            result = _render().viewport_image(data, self.center, self.zoom, self.width(), self.height(),
                                              region=self.region, spawn=spawn, spawn_cache=self.spawn_cache,
                                              region_layers=(not self.public,)*3)
            self._cache = None if result is None else (pil_to_pixmap(result[0]), result[1], result[2])
            self._cache_key = key
        return self._cache

    def _icon(self, path):
        if path and path not in self._pins:
            try:
                file = icon_file(path)
                self._pins[path] = QPixmap(str(file)) if file.is_file() else QPixmap()
            except ValueError:
                self._pins[path] = QPixmap()
        return self._pins.get(path)

    def _layer(self, painter, path, rect, size):
        x, y, w, h = rect
        key = path, max(1, round(w * size)), max(1, round(h * size))
        if key not in self._scaled:
            pix = self._icon(path)
            self._scaled[key] = (pix.scaled(key[1], key[2], Qt.KeepAspectRatio, Qt.SmoothTransformation)
                                 if pix and not pix.isNull() else None)
        pix = self._scaled[key]
        if pix is None:
            return False
        painter.drawPixmap(QPointF((.5 + x) * size - pix.width() / 2,
                                   (.5 + y) * size - pix.height() / 2), pix)
        return True

    def _marker(self, point, category, size):
        key = point.plate_path, point.icon_path, category.icon_path, size, point.plate_rect, point.icon_rect
        if key not in self._markers:
            pix = QPixmap(size, size)
            pix.fill(Qt.transparent)
            with QPainter(pix) as painter:
                painter.setRenderHint(QPainter.Antialiasing)
                rect = point.icon_rect
                if not self._layer(painter, point.plate_path, point.plate_rect, size):
                    painter.setBrush(QColor(30, 38, 51, 200))
                    painter.setPen(QColor("#c3cbd6"))
                    painter.drawEllipse(QRectF(.5, .5, size - 1, size - 1))
                    rect = (0, 0, .8, .8)
                if not (self._layer(painter, point.icon_path, rect, size)
                        or self._layer(painter, category.icon_path, rect, size)):
                    painter.setBrush(QColor("#eaa951"))
                    painter.drawEllipse(QPointF(size / 2, size / 2), 4, 4)
            self._markers[key] = pix
        return self._markers[key]

    def _draw_points(self, painter):
        if self.data is None:
            return
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.setRenderHint(QPainter.Antialiasing)
        skip = self.chests.skip() if self.chests is not None else frozenset()
        visible = self.data.visible(self.region, self.center, self.zoom, self.width(), self.height(),
                                       self.enabled, skip=skip)
        selected = self.selected_point
        if (selected and selected.region == self.region and self.data.filter_key(selected) in self.enabled
                and selected.sid not in skip):
            visible = [p for p in visible if p != selected] + [selected]
        for point in visible:
            category = self.categories[point.category]
            mult = self.data.sizes.get(point.sub, category.size_mult)
            size = round(max(20, min(72, 36 * mult)) * (0.75 if self.zoom < 0.25 else 1))
            pos = self._screen(point.x, point.y)
            painter.drawPixmap(pos - QPointF(size / 2, size / 2), self._marker(point, category, size))
            self._hits.append((pos, size / 2, point))

    def _player(self, heading):
        step = None if heading is None else round(heading / 5) % 72
        if step not in self._players:
            self._players[step] = pil_to_pixmap(_render().player_marker(step))
        return self._players[step]

    def _screen(self, x, y):
        """底图坐标现在画在哪。看立体图时就是立体图上的位置，宝箱、蛋巢、插的针都跟着过去。"""
        if self.relief is not None and getattr(self.relief, "live", False) is True and self.relief.isVisible():
            return self.relief.screen(x, y)
        return QPointF(*_render().screen_point(x, y, self.center, self.zoom, self.width(), self.height()))

    def _draw_hints(self, painter, marks):
        # 问号只表示大概在这一片，不参与星标的命中测试、删除、记录或自动操作。
        painter.save()
        try:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setFont(QFont("Microsoft YaHei UI", 11, QFont.Bold))
            scale = _render().METERS_PER_PIXEL[self.region]
            for mark in marks:
                pos = self._screen(*spot(mark))
                # 几个方向交出来的小半径不能当作已确认位置。
                radius = max(14., max(25., mark.get("radius", 55)) * self.zoom / scale)
                painter.setPen(QPen(QColor("#FFCA68"), 1.6, Qt.DashLine))
                painter.setBrush(QColor(255, 177, 55, 23))
                painter.drawEllipse(pos, radius, radius)
                painter.setPen(QPen(QColor("#FFCA68"), 1.4))
                painter.setBrush(QColor("#392C21"))
                painter.drawEllipse(pos, 10., 10.)
                painter.setPen(QColor("#FFE0A1"))
                painter.drawText(QRectF(pos.x()-10, pos.y()-11, 20, 21), Qt.AlignCenter, "?")
        finally:
            painter.restore()

    def paintEvent(self, _):
        if self.relief is not None and self.relief.isVisible():
            return
        self._drawn = time.monotonic()
        # 回调或异常栈可能一直持有画笔，设备只在本次 paintEvent 内有效。
        with QPainter(self) as painter:
            self._paint_map(painter)

    def _paint_map(self, painter):
        painter.fillRect(self.rect(), BACKGROUND)
        self._hits.clear()
        self.ensure_region()
        base = self._base()
        if base is None:
            painter.setPen(QColor("#C9D3E0"))
            painter.drawText(self.rect(), Qt.AlignCenter, self.public_status or self.service.loading or self.service.status or "")
            return
        pixmap, dx, dy = base
        painter.drawPixmap(dx, dy, pixmap)
        painter.setRenderHint(QPainter.Antialiasing)
        if self.terrain_visible:
            from src.kibo.terrain import STEP
            layer = terrain_pixmap(self.region)
            if layer is not None:
                rect = QRectF(self._screen(0, 0), self._screen(layer.width()*STEP, layer.height()*STEP))
                painter.drawPixmap(rect, layer, QRectF(layer.rect()))
        if self.gaps_visible:
            gaps = gap_layer(self.region)
            if gaps is not None:
                layer, (ox, oy), step = gaps
                rect = QRectF(self._screen(ox, oy), self._screen(ox + layer.width()*step, oy + layer.height()*step))
                painter.drawPixmap(rect, layer, QRectF(layer.rect()))
            elif gap_pending(self.region):
                self._wake_for_gaps()  # 换图后还在算：算好自动画上（审查 2026-12-22）
        if self.swept is not None:
            self.swept.paint(painter)
        areas = self.service.no_go(self.region)
        for area, strong in (*((area, 44) for area in (self.line.shut() if self.line is not None else ())), *((area, 72) for area in areas)):
            painter.save()
            color = QColor(220, 42, 52, strong)
            width = 2*area["margin_m"]*self.zoom/_render().METERS_PER_PIXEL[self.region]
            pen = QPen(color)
            pen.setWidthF(width)
            pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(color)
            painter.drawPolygon(QPolygonF([self._screen(*q) for q in area["polygon"]]))
            painter.restore()
        self._draw_points(painter)
        if self.eggs_shown():
            self.eggs.paint(painter)
        if self.chests is not None:
            self.chests.paint(painter)
        if self.day_chests is not None:
            self.day_chests.paint(painter)
        if self.line is not None:
            self.line.paint(painter)
        else:
            sketch(painter, self, drafts.snapshot(self.region).points + (tuple(self._stroke) if self.region == self._stroke_region else ()))
        if self.public:
            if self.public_marks:
                self._draw_today(painter)
            return
        route = self.service.route_snapshot(self.region)
        points = [self._screen(x,y) for x,y in route["route"]]
        target = route["target_index"]
        for i in range(1, len(points)):
            painter.setPen(QColor("#68818a" if target is not None and i < target else "#69dff5"))
            painter.drawLine(points[i-1], points[i])
        painter.setPen(QPen(QColor("#ff9a35"), 3, Qt.DashLine))
        last_peak = None
        for a,b in route["mountains"]:
            start, end = self._screen(*a), self._screen(*b)
            painter.drawLine(start, end)
            if self.rect().contains(end.toPoint()) and (last_peak is None or (end-last_peak).manhattanLength() > 84):
                painter.drawText(end + QPointF(3,-2), "▲")
                last_peak = end
        symbols = {"terrain":"↑", "L1":"×1", "L2":"×2", "L3":"×3", "stuck":"!", "escape":"↗"}
        painter.setFont(QFont("Microsoft YaHei UI", 13, QFont.Bold))
        for kind,x,y in route["events"]:
            pos = self._screen(x,y) + QPointF(5,-4)
            if kind == "escape":
                pos += QPointF(10,0)
            painter.setPen(QColor("#ffbd52" if kind == "terrain" else "#ff5058"))
            painter.drawText(pos, symbols.get(kind, "!"))
        if target is not None and 0 <= target < len(points):
            painter.setBrush(QColor("#ffc650"))
            painter.drawEllipse(points[target], 6, 6)
        fix = self.service.state()
        if fix.fix and fix.region == self.region:
            marker = self._player(fix.heading)
            pos = self._screen(fix.x, fix.y)
            painter.drawPixmap(QPointF(pos.x() - marker.width() / 2, pos.y() - marker.height() / 2), marker)
            self._draw_height(painter, pos)
        self._draw_today(painter)
        if self.go is not None:
            self.go.paint(painter)
        if areas:
            painter.setFont(QFont("Microsoft YaHei UI", 10))
            painter.setPen(QColor("#ff9297"))
            painter.drawText(12, self.height()-12, "红色的飞不进去：空气墙围着，或者你自己画的")

    def _draw_height(self, painter, pos):
        """自动飞的时候，人旁边写离地几米。自己飞的时候软件不知道，什么都不写。"""
        height = getattr(self.service, "height", None)
        now = height.now(self.region) if isinstance(height, LiveHeight) else None
        if now is None:
            return
        painter.setFont(QFont("Microsoft YaHei UI", 10, QFont.Bold))
        words = f"离地 {now.above:.0f} 米"
        box = QRectF(pos.x() + 20, pos.y() - 12, painter.fontMetrics().horizontalAdvance(words) + 16, 24)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(12, 28, 43, 216))
        painter.drawRoundedRect(box, 7, 7)
        painter.setPen(QColor("white"))
        painter.drawText(box, Qt.AlignCenter, words)

    def _draw_today(self, painter):
        painter.setFont(QFont("Microsoft YaHei UI", 15, QFont.Bold))
        if self.show_hints:
            self._draw_hints(painter, self.service.kibo_marks.likely(self.region))
        for mark in sorted(self.service.kibo_marks.marks(self.region), key=is_over, reverse=True):     # 不在了的先画，压在下面
            pos = self._screen(*spot(mark))
            painter.setOpacity(FADED if is_over(mark) else 1.)
            painter.setPen(QColor(195, 130, 255, 155 if mark["edge"] else 255))
            radius = mark.get("radius", 55 if mark["edge"] else 8) / _render().METERS_PER_PIXEL[self.region] * self.zoom
            painter.setBrush(QColor(175, 100, 240, 32))
            painter.drawEllipse(pos, radius, radius)
            painter.setBrush(QColor("#653385"))  # 垫个深色圆底，压在扫过的斜线上也看得清，和立体地图一样
            painter.setPen(QPen(QColor("#F2D9FF"), 1.4))
            painter.drawEllipse(pos, 13., 13.)
            painter.drawText(QRectF(pos.x()-14, pos.y()-14, 28, 28), Qt.AlignCenter,
                             "☆" if mark["edge"] else "★")
        painter.setOpacity(1.)
        if self.public_marks:
            painter.setFont(QFont("Microsoft YaHei UI", 10))
            painter.setPen(QColor("#ead8ff"))
            painter.drawText(12, 24, "仅查看本机今日标记 · 公开底图")
        if (self.service.special_kibo_at and
                0 <= self.service.clock() - self.service.special_kibo_at < NOTICE_SECONDS
                and not isinstance(getattr(self.service, "special_alerts", None), SpecialAlerts)):
            painter.setFont(QFont("Microsoft YaHei UI", 11, QFont.Bold))
            width = min(360, self.width())
            box = QRectF((self.width() - width) / 2, 16, width, 58)
            painter.fillRect(box, QColor(120, 60, 200, 220))
            painter.setPen(QColor("white"))
            painter.drawText(box, Qt.AlignCenter, "✨ 特殊奇波提示\n" + self.service.mark_notice(self.region))

    # ---- 交互 ----
    def edit_sketch(self, enabled):
        self.drawing = enabled
        self._drag = None
        self._stroke.clear()
        self._stroke_region = None
        if enabled:
            self.follow = False
        self.setCursor(Qt.CrossCursor if enabled else Qt.ArrowCursor)
        self.update()

    def _boxing(self):
        """用的是「框一片」：按住拖出一块，_stroke 里只有起点和现在这一点。"""
        return self.line is not None and self.line.tool == "box"

    def _sketch_point(self, event, final=False):
        pos = event.position()
        if self._boxing() and self._stroke_region == self.region:  # 拖过头出了窗口也算，按框到的边上收
            self._stroke[1:] = [from_screen(pos.x(), pos.y(), self.center, self.zoom, self.width(), self.height())]
            self.update()
            return
        if self._stroke_region != self.region:
            self._stroke.clear()
            self._stroke_region = None
            self.update()
            return
        point = from_screen(pos.x(), pos.y(), self.center, self.zoom, self.width(), self.height())
        if not self.rect().contains(pos.toPoint()) or not all(0 <= v < 8192 for v in point):
            return  # 画过头出了窗口、出了地图的那一截不算，已经画好的留着
        if not self._stroke or final or (self._screen(*self._stroke[-1]) - pos).manhattanLength() >= 9:
            if len(self._stroke) >= 4096:
                self._stroke.clear()
                self._stroke_region = None
                show_toast(self, "这笔太长，请分段绘制")
            else:
                self._stroke.append(point)
            self.update()

    def wheelEvent(self, event):
        if self._stroke:
            return
        dy = event.angleDelta().y()
        if not dy:
            event.ignore()
            return
        factor = 1.25 ** (dy / 120)
        self.zoom = min(ZOOM_MAX, max(ZOOM_MIN, self.zoom * factor))
        self.update()

    def mousePressEvent(self, event):
        if self.drawing:
            self._stroke.clear()
            self._stroke_region = None
            if event.button() == Qt.RightButton:
                drafts.undo(self.region) if self.line is None else self.line.undo()
                self.update()
            elif (event.button() == Qt.LeftButton and self.region in ("fls","xysg")
                  and self.map_data() is not None and not self.previewing):
                self.follow = False
                self._stroke_region = self.region
                if self.line is not None:
                    self.line.hold()
                self._sketch_point(event)
                if not self._stroke:
                    show_toast(self, "请在地图里面画")
            return
        if event.button() in (Qt.LeftButton, Qt.RightButton) and self._mark_menu(event.position(), event.globalPosition().toPoint()):
            return
        if event.button() == Qt.LeftButton:
            self._drag = (event.position(), self.center)

    def _mark_menu(self, position, where):
        """点在特殊奇波的星上就弹出那几样，返回真。"""
        if not self.public and self.region:
            candidates, store = [], self.service.kibo_marks
            unclear = store.likely(self.region) if self.show_hints else []         # 问号也点得开：以前点不动，去不掉（玩家 2026-12-30）
            for mark in (*store.marks(self.region), *unclear):
                delta = self._screen(*spot(mark)) - position
                distance = math.hypot(delta.x(), delta.y())
                if distance <= 14:
                    candidates.append((distance, mark))
            if candidates:
                _, mark = min(candidates, key=lambda item: item[0])
                menu = QMenu(self)
                for line in mark_lines(mark):
                    menu.addAction(line).setEnabled(False)
                go = menu.addAction("去这里") if self.go is not None and self.go.allowed() else None
                told = {menu.addAction(words): how for words, how in
                        ((("改回还在", ""),) if is_over(mark) else (("抓到了", "caught"), ("去了没有", "away")))}
                action = menu.addAction("看错了，去掉" if mark in unclear else "删除这个特殊奇波标点")
                chosen = menu.exec(where)
                if go is not None and chosen == go:
                    self.go.pick_mark(mark)
                elif chosen is not None and chosen in told:
                    self.service.kibo_marks.say(mark["id"], told[chosen])
                    self.update()
                elif (chosen == action and
                        QMessageBox.question(self, "删除标点", "删除这个标点？今天这个位置附近不会再记录") == QMessageBox.Yes):
                    self.service.kibo_marks.delete(mark["id"])
                    self.update()
                return True
        return False

    def mouseMoveEvent(self, event):
        if self.drawing:
            if self._stroke and event.buttons() & Qt.LeftButton:
                self._sketch_point(event)
            return
        if self._drag is not None:
            start, center = self._drag
            delta = event.position() - start
            self.center = (center[0] - delta.x() / self.zoom, center[1] - delta.y() / self.zoom)
            self.follow = False
            self.update()

    def mouseReleaseEvent(self, event):
        if self.drawing:
            if self._stroke and event.button() == Qt.LeftButton:
                self._sketch_point(event, True)
                if self._boxing():
                    self.line.frame(self._stroke)
                elif self._stroke and not drafts.commit(self.region, self._stroke):
                    show_toast(self, "请在地图内绘制，避开重复点，每区最多 4096 点")
            self._stroke.clear()
            self._stroke_region = None
            if self.line is not None:
                self.line.sketched()
            self.update()
            return
        tapped = self._drag is not None and (event.position() - self._drag[0]).manhattanLength() < 5
        self._drag = None  # 先放开：下面出了错，地图也不会粘在鼠标上
        if tapped:
            self._tapped(event.position(), event.globalPosition().toPoint(),
                         from_screen(event.position().x(), event.position().y(), self.center, self.zoom, self.width(), self.height()))

    def tap(self, position, where, xy):
        """立体图上点了一下：点到星先出那几样，别的和平面图一样。xy 是点到的底图坐标，点在天上是 None。"""
        if not self._mark_menu(position, where):
            self._tapped(position, where, xy)

    def eggs_shown(self):
        return self.eggs is not None and self.swept.on        # 关掉「看过的地方」就是想看干净的地图

    def event(self, event):
        """鼠标停在蛋巢上：说这一处现在有没有、几时再有。"""
        if event.type() == QEvent.ToolTip and self.eggs_shown() and (nest := self.eggs.at(event.pos())) is not None:
            QToolTip.showText(event.globalPos(), escape(egg_words(nest)), self)
            return True
        return super().event(event)

    def _tapped(self, position, where, xy):
        if self.day_chests is not None and self.day_chests.tap(position):
            return
        nest = self.eggs.at(position) if self.eggs_shown() and not self.drawing else None
        if nest is not None and (self.chests is None or self.chests.at(position) is None):
            QToolTip.showText(where, escape(egg_words(nest)), self)
            if self.go is not None and self.map_data() is not None:
                self.follow = self.follow and self.auto_region()               # 同下面那一句
                self.go.pick(self.region, nest.x, nest.y, name="固定蛋点" if nest.fixed else "蛋巢")
            return
        p = self.chests.at(position) if self.chests is not None else None
        p = p or next((p for pos, radius, p in reversed(self._hits) if (pos - position).manhattanLength() <= radius * 1.3), None)
        if p is not None and (self.chests is None or world_chests.of(p) is None):       # 宝箱的名字和怎么开，下面那一条会说
            detail = f"{p.name} · {self.categories[p.category].name} · ({p.x:.0f}, {p.y:.0f})"
            QToolTip.showText(where, escape(detail + (" · " + p.prereq if p.prereq else "")), self)
        if self.go is not None and self.map_data() is not None and (xy is not None or p is not None):
            if not self.auto_region():
                self.follow = False  # 图是他自己选的：别等定位认出人在另一张图，又把图跳回去、把点好的一处弄没
            self.go.pick(self.region, *(xy if xy is not None else (p.x, p.y)), p)

    def mouseDoubleClickEvent(self, _):
        if not self.drawing:
            if self.go is not None:
                self.go.drop()  # 双击是要回到自己那里，头一下点到的不算
            self.recenter()

    def recenter(self):
        if self.public:
            return
        self.homing.emit()
        self.follow = True
        self._drag = None
        self.on_frame()


class _ElidedLine(Label):
    """保持一行，窗口缩放时始终从完整原文重新计算。"""
    def __init__(self, text, role):
        super().__init__("", role)
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.set_message(text)

    def set_message(self, text):
        if text != self.toolTip():
            self.setToolTip(text)
            self._elide()

    def _elide(self):
        self.setText(self.fontMetrics().elidedText(self.toolTip(), Qt.ElideRight, self.contentsRect().width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()


def _toolbar_group(*widgets):
    group = QWidget()
    group.setMinimumHeight(36)  # 开关和文字也按普通按钮的行高垂直居中。
    row = QHBoxLayout(group)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(8)
    for widget in widgets:
        row.addWidget(widget)
    return group


GAPS_LEGEND = "粉色 查不到地面有多高的地方（陡坡、悬崖、小洞），贴着地面飞到这里，高度只能照两边估"
ROUTE_LEGEND = "图例　橙色虚线 翻山航段　↑ 提前爬升　×1–3 受阻等级　! 被困　↗ 传送脱困"
TERRAIN_LEGEND = "地形仅供参考 · 暖色越深地势越高 · 棕线 层界 · 紫色 岩石或建筑"


class SpecialNotice(QWidget):
    """两页共用定位服务的一次提醒。只读详情和玩家主动发起的平面图定位。"""
    def __init__(self):
        super().__init__()
        self.hide()
        self.banner = self._pressed = self._owner = None
        self.title = _ElidedLine("疑似特殊奇波", "body")
        self.inspect = Button("查看", size="small", variant="tonal")
        self.done = Button("已查看", size="small", variant="subtle")
        self.detail = Label("", "secondary", word_wrap=True)
        self.detail.setTextFormat(Qt.PlainText)
        self.detail.hide()
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(2)
        row = QHBoxLayout()
        row.addWidget(self.title, 1)
        row.addWidget(self.inspect)
        row.addWidget(self.done)
        box.addLayout(row)
        box.addWidget(self.detail)
        for button in (self.inspect, self.done):
            button.pressed.connect(self._capture)
            button.clicked.connect(self._act)

    def _capture(self):
        self._pressed = self.banner

    def present(self, owner, banner):
        if banner == self.banner and (banner is None or self._owner is owner):
            return
        if not banner or not self.banner or self.banner.review is not banner.review:
            self.detail.hide()
            self._pressed = None
            self._index = 0
        self._owner = owner if banner else None
        self.banner = banner
        if banner:
            text = banner.text.removeprefix("特殊提示待查看 · ").replace("本拍确认标点", "本次标点")
            self.title.set_message("疑似特殊奇波" + (" · 提醒已过时" if "已过时" in text else ""))
            if banner.places and self is not owner.special_notice:
                text += " · 可在同区平面图查看"
            self.detail.setText(text)
            self.inspect.setToolTip(text)
        self.setVisible(banner is not None)

    def _act(self):
        old, self._pressed = self._pressed, None
        page = self._owner
        if old is None or page is None or not self.isVisible():
            return
        if self is page.special_notice and (page.canvas._stroke or page.canvas._drag is not None):
            return
        page._sync_special()
        alerts = page.service.special_alerts
        if not alerts or self.banner is None or old.review is not self.banner.review:
            return
        if self.sender() is self.done:
            alerts.acknowledge(old)
            page._sync_special()
            return
        self.detail.show()
        canvas = page.canvas
        if (self is not page.special_notice or not old.places or not canvas.isVisible()
                or page._preview is not None or page.relief_button.isChecked()
                or canvas.drawing or canvas._drag is not None or page.layers_button.isChecked() and not page.beside):
            return
        index = self._index % len(old.places)
        target = alerts.locate(old, index)
        if (target and target[0] == canvas.region and target[0] in page.service.maps
                and page.region_box.currentData() in (None, target[0])):
            canvas.follow = False
            canvas.center = target[1]
            canvas.update()
            self._index = index + 1


class MapTab(CustomTab):
    start_requested = Signal()  # 跑图任务（其他线程）要求开启定位：排队到界面线程执行
    beside = False              # 摆在别的页旁边：只剩一张地图，别的都收着，见 sit_beside

    def __init__(self):
        super().__init__()
        self.icon = Icon.GLOBE if hasattr(Icon, "GLOBE") else Icon.APPLICATION
        self.service = MapService.instance()
        self.book = RecordBook()

        bar = self.tools = Card(look="inset")
        toolbar = QVBoxLayout(bar)
        toolbar.setContentsMargins(12, 10, 12, 8)
        toolbar.setSpacing(6)
        view_groups = FlowLayout(spacing=8)
        toolbar.addLayout(view_groups)
        self.region_box = ComboBox()
        self.region_box.setMinimumWidth(104)
        self.region_box.setAccessibleName("地图区域")
        self.follow_button = Button("回到我的位置", icon="scan", variant="primary")
        self.follow_button.setToolTip("结束画线并恢复跟随角色")
        view_groups.addWidget(_toolbar_group(self.region_box, self.follow_button))
        self.swept_switch = Switch(True)
        self.swept_switch.setAccessibleName("看过的地方")
        self.swept_switch.setToolTip("涂出今天看过的范围，还没看的刷新点画红圈。自动跑图看过的算，开着「帮我盯着」自己玩时看过的也算")
        self.swept_switch.toggled.connect(self._toggle_swept)
        self.clear_swept = Button("清空今天看过的", variant="danger", size="small")
        self.clear_swept.setToolTip("地图上涂的、算进「看过几个」的，两张图都清掉，从现在起重新算。特殊奇波的标记不动")
        self.clear_swept.clicked.connect(self._clear_coverage)
        self.swept_group = _toolbar_group(Label("看过的地方"), self.swept_switch, self.clear_swept)
        view_groups.addWidget(self.swept_group)
        self.layers_button = Button("搜索与图层", icon="search")
        self.layers_button.setToolTip("搜一个地方，或者选地图上显示什么（Ctrl+F）")
        self.layers_button.setCheckable(True)
        view_groups.addWidget(self.layers_button)
        self.relief_button = Button("立体地图", icon="layers")
        self.relief_button.setCheckable(True)
        self.relief_button.setToolTip("换成立体的看，再点一下换回来。画的线还在")
        view_groups.addWidget(self.relief_button)
        self._preview = None
        self._track = None
        self._daily = None
        self._drawing_on_atlas = False
        self.canvas = MapCanvas(self.service, lambda: self._preview is None and self.region_box.currentData() is None)
        self.swept = self.canvas.swept = SweptLayer(self.canvas, self)
        self.swept.wiped.connect(self._coverage_cleared)
        self.canvas.eggs = EggLayer(self.canvas)
        self.chests = self.canvas.chests = ChestLayer(self.canvas, self)
        self.day_chests = self.canvas.day_chests = DayChestLayer(self.canvas, self)
        self.line = self.canvas.line = LineLayer(self.canvas, self, drafts)
        self.go_bar = self.canvas.go = GoBar(self.canvas, lambda which: open_door(self, which))
        self._view_region = None
        self._turned = None  # 区域框是 _turn_to 翻的：(他原来选的,)，自动是 (None,)。没翻过、他自己又选了是 None
        self.canvas.homing.connect(self._turn_back)
        self.relief_button.toggled.connect(self._toggle_relief)
        self.canvas.return_to_flat.connect(lambda: self.relief_button.setChecked(False))
        self.options_button = Button("地图选项", icon="gear", variant="subtle")
        self.options_button.setCheckable(True)
        self.options_button.setToolTip("地形、查不到高度的地方、要不要记看过的地方、找回删掉的标记")
        self.options = QWidget()
        records = FlowLayout(self.options, spacing=10)
        self.options.hide()
        self.options_button.toggled.connect(self.options.setVisible)
        self.terrain_switch = Switch(False)
        self.terrain_switch.setAccessibleName("显示地形")
        self.terrain_switch.toggled.connect(self._toggle_terrain)
        records.addWidget(_toolbar_group(Label("显示地形"), self.terrain_switch))
        self.gaps_switch = Switch(False)
        self.gaps_switch.setAccessibleName("查不到高度的地方")
        self.gaps_switch.setToolTip(GAPS_LEGEND)
        self.gaps_switch.toggled.connect(self._toggle_gaps)
        records.addWidget(_toolbar_group(Label("查不到高度的地方"), self.gaps_switch))
        self._gap_timer = QTimer(self)
        self._gap_timer.setInterval(1000)
        self._gap_timer.timeout.connect(self._poll_gaps)
        self.web_button = Switch()
        self.web_button.setAccessibleName("副屏/手机地图")
        self.qr_button = Button("二维码")
        self.qr_button.setEnabled(False)
        share = _toolbar_group(Label("副屏/手机地图"), self.web_button, self.qr_button)
        records.addWidget(share)
        share.setVisible(PHONE_MAP_ENABLED)

        self.status_label = _ElidedLine("还没开始定位", "secondary")
        self._region_notice = ("", 0.)
        self.draw_route = Button("画路线", icon="pen")
        self.draw_route.setCheckable(True)
        self.undo_route = Button("撤销一笔", size="small")
        self.clear_route = Button("清空草稿", size="small")
        self.undo_route.hide()
        self.clear_route.hide()
        self.draw_route.toggled.connect(self.canvas.edit_sketch)
        self.draw_route.toggled.connect(self._sketch_help)
        self.draw_route.toggled.connect(lambda enabled: self.draw_route.setText("结束画线" if enabled else "画路线"))
        self.draw_route.clicked.connect(lambda: self.line.use("line") if self.draw_route.isChecked() else None)  # 上次用的是框一片，这个按钮也还是画线
        self.undo_route.clicked.connect(lambda: self._undo_line(False))
        self.clear_route.clicked.connect(lambda: self._undo_line(True))
        self.follow_button.clicked.connect(lambda: self.draw_route.setChecked(False))
        view_groups.addWidget(_toolbar_group(self.draw_route, self.undo_route, self.clear_route))
        view_groups.addWidget(self.options_button)
        toolbar.addWidget(self.options)
        self.store = SweepStore.shared()
        sweep = Switch(self.store.tracker.enabled)
        sweep.setAccessibleName("跑图时记下看过的地方")
        sweep.toggled.connect(self._toggle_coverage)
        self.summary = Button("今日特殊奇波 0 只", variant="tonal", size="small")
        self.summary.setToolTip("点按可依次查看今天已确认的位置")
        self.summary.clicked.connect(self._next_mark)
        self.doubt_button = Button(variant="subtle", size="small")
        self.doubt_button.setToolTip("只在小地图边上闪过，后来飞近又没看到的。点开看为什么，也能找回来")
        self.doubt_button.clicked.connect(self._show_doubted)
        self.doubt_button.hide()
        status = QHBoxLayout()
        self.task_pill = RouteStatePill(self)
        status.addWidget(self.task_pill)
        status.addWidget(self.status_label, 1)
        status.addWidget(self.doubt_button)
        status.addWidget(self.summary)
        toolbar.addLayout(status)
        self.special_notice = SpecialNotice()
        toolbar.addWidget(self.special_notice)
        records.addWidget(_toolbar_group(Label("跑图时记下看过的地方"), sweep))
        restore = Button("找回今天删掉的标记", size="small")
        restore.clicked.connect(self.service.kibo_marks.restore_deleted)
        records.addWidget(_toolbar_group(restore))
        self.add_widget(bar)
        self.store.tracker.foot_radius = self.store.tracker.mount_radius = ground_radius()
        self.store.tracker.wide = scan_range.metres() != scan_range.LOW_M         # 照改过的范围换上的，改回去要跟着退
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.timeout.connect(self._flush)
        QApplication.instance().aboutToQuit.connect(self._flush)
        body = QWidget()
        layout = QHBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        self.map_area = QWidget()
        map_column = QVBoxLayout(self.map_area)
        map_column.setContentsMargins(0, 0, 0, 0)
        map_column.setSpacing(5)
        self.preview_bar = QWidget()
        preview_row = QHBoxLayout(self.preview_bar)
        preview_row.setContentsMargins(0, 0, 0, 0)
        self.preview_name = _ElidedLine("", "secondary")
        preview_row.addWidget(self.preview_name, 1)
        self.preview_live = Button("开启定位", size="small", variant="tonal")
        self.preview_live.setToolTip("看后台桌面里的游戏画面认出你在哪，不会操控角色")
        self.preview_live.clicked.connect(self._start_preview_location)
        self.preview_live.hide()
        preview_row.addWidget(self.preview_live)
        back = Button("返回", size="small", variant="tonal")
        back.clicked.connect(self.back_to_patrol)
        preview_row.addWidget(back)
        dismiss = Button("结束预览", size="small")
        dismiss.clicked.connect(self._end_and_show_map)
        preview_row.addWidget(dismiss)
        self.preview_bar.hide()
        map_column.addWidget(self.preview_bar)
        self.track_note = _ElidedLine("", "secondary")
        self.track_note.hide()
        map_column.addWidget(self.track_note)
        self.day_bar = DayChestBar(self.day_chests, self._daily_beside)
        self.day_bar.back.connect(lambda: self._go_block("daily"))
        map_column.addWidget(self.day_bar)
        self.chest_bar = ChestBar(self.chests)
        self.chest_bar.leave.connect(self._go_block)
        self.chest_bar.opened.connect(self._open_chest_list)
        map_column.addWidget(self.chest_bar)
        map_column.addWidget(self.canvas, 1)
        self.whole = Button(t("map.open"), size="small")
        self.whole.setToolTip(t("map.open_tip"))
        self.whole.clicked.connect(lambda: main_window(self)._kibo_shell.do(Press("", "see_page", "map")))
        self.whole.hide()
        corner = QVBoxLayout(self.canvas)
        corner.setContentsMargins(10, 10, 10, 10)
        corner.addWidget(self.whole, 0, Qt.AlignTop | Qt.AlignRight)
        self.canvas.whole = self.whole
        self._looked = None                                 # 「每天刷新」里点「看在哪」把地图挪开了：(为了看哪一样, 挪开以前的样子)
        self._lit = None                                    # 为了看蛋替他打开的：原来（看过的地方, 蛋）各开没开。没替他开过是 None
        self.below = QWidget()
        low = QVBoxLayout(self.below)
        low.setContentsMargins(0, 0, 0, 0)
        low.setSpacing(5)
        map_column.addWidget(self.below)
        self.swept_bar = SweptBar(self.swept)
        self.swept_bar.opened.connect(self._open_swept)
        self.egg_toggle = EggToggle(self.canvas.eggs)
        self.egg_toggle.toggled.connect(lambda _on: setattr(self, "_lit", None))        # 同 _toggle_swept
        self.egg_go = EggGo(self.canvas.eggs, lambda which: open_door(self, which))
        for button in (self.egg_toggle, self.egg_go):
            self.swept_bar.layout().addWidget(button)
            button.refresh()
            self.swept.changed.connect(button.refresh)
        self.swept_bar.layout().addWidget(Pill(t("label.tap"), "warning"))        # 说的是它左边的「去捡蛋」
        low.addWidget(self.swept_bar)
        self.line_bar = LineBar(self.line)
        self.line_bar.opened.connect(lambda: self._open_page(3))
        low.addWidget(self.line_bar)
        self.legend = _ElidedLine("", "caption")
        low.addWidget(self.legend)
        self.hint_toggle = Button("")
        self.hint_toggle.setCheckable(True)
        self.hint_toggle.setChecked(True)
        self.hint_toggle.setToolTip("路过时在小地图边上看到过好多眼，离得远没看清，地图上画的是问号。\n"
                                    "跑图最后软件会自己飞过去看：有就标成星星，没有就不再显示。点这里能把问号藏起来。")
        self.hint_toggle.toggled.connect(self._toggle_hints)
        self.hint_next = Button("看看在哪")
        self.hint_next.clicked.connect(self._next_hint)
        self.hint_row = _toolbar_group(self.hint_toggle, self.hint_next)
        self.hint_row.hide()
        self._hint_id = None
        low.addWidget(self.hint_row)
        layout.addWidget(self.map_area, 1)
        self.layers = Card(look="inset")
        panel = QVBoxLayout(self.layers)
        panel.setContentsMargins(12, 12, 12, 10)
        panel.setSpacing(8)
        tabs = QHBoxLayout()
        tabs.setSpacing(4)
        self.panel_tabs = QButtonGroup(self)
        self.panel_pages = QStackedWidget()
        self.panel_pages.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Ignored)  # 有多高用多高：「画线」那一页想要的最高，照它的来，窗口矮一点整页就多出滚动条
        for index, name in ((0, "找点位"), (1, "图层"), (4, t("chest.page")), (2, "看过多少"), (3, "画线")):       # 编号是在 panel_pages 里排第几
            button = Button(name, size="small")
            button.setCheckable(True)
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            self.panel_tabs.addButton(button, index)
            tabs.addWidget(button)                          # 不写谁占几份：写了就一样宽，字多的那个放不下
        self.panel_tabs.button(0).setChecked(True)
        self.panel_tabs.idClicked.connect(self.panel_pages.setCurrentIndex)
        close_panel = Button(icon="x", size="small", variant="subtle")
        close_panel.setAccessibleName("关闭搜索与图层")
        close_panel.setToolTip("返回地图（Esc）")
        close_panel.clicked.connect(lambda: self.layers_button.setChecked(False))
        tabs.addWidget(close_panel)
        panel.addLayout(tabs)
        panel.addWidget(self.panel_pages, 1)
        point_page, layer_page = QWidget(), QWidget()
        self.panel_pages.addWidget(point_page)
        self.panel_pages.addWidget(layer_page)
        self.swept_panel = SweptPanel(self.swept)
        self.swept_panel.picked.connect(self._show_patch)
        self.panel_pages.addWidget(self.swept_panel)
        self.line_panel = LinePanel(self.line)
        self.line_panel.drawing.connect(self._draw_with)
        self.line_panel.undone.connect(self._undo_line)
        self.line_panel.picked.connect(self._see_spot)
        self.line_panel.chosen.connect(self._see_line)
        self.line_panel.turned.connect(self._turn_to)
        self.panel_pages.addWidget(self.line_panel)
        self.chest_panel = ChestPanel(self.chests, self.go_bar._here)
        self.chest_panel.picked.connect(self._see_chest)
        self.chest_panel.leave.connect(self._go_block)
        self.panel_pages.addWidget(self.chest_panel)
        self.chests.changed.connect(self._chests_drawn)
        self._chests_drawn()
        self.panel_pages.currentChanged.connect(self._sync_view)
        points, layer_list = QVBoxLayout(point_page), QVBoxLayout(layer_page)
        for column in (points, layer_list):
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(8)
        self.filters = QListWidget()
        self.filters.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        for key, cat in self.canvas.categories.items():
            item = QListWidgetItem(cat.name, self.filters)
            item.setSizeHint(QSize(0, max(30, self.filters.fontMetrics().height()+10)))
            item.setData(Qt.UserRole, key)
            item.setCheckState(Qt.Checked if cat.default_on else Qt.Unchecked)
        self.filters.itemChanged.connect(self._category_changed)
        layer_list.addWidget(self.filters, 1)
        spawn = Button("显示奇波刷新的地方")
        spawn.setCheckable(True)
        spawn.toggled.connect(self._spawn_changed)
        layer_list.addWidget(spawn)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜这张图上的地方，或者一类")
        self.search.setAccessibleName("搜这张图上的地方，或者一类")
        self.search.setClearButtonEnabled(True)
        points.addWidget(self.search)
        self.unscanned = Button("只看今天还没看过的", size="small")
        self.unscanned.setCheckable(True)
        self.refresh_search = Button(icon="refresh", size="small", variant="subtle")
        self.refresh_search.setToolTip("按你现在站的地方重新算远近")
        self.refresh_search.setAccessibleName("重新算远近")
        self.refresh_search.clicked.connect(self._refresh_results)
        filter_row = QHBoxLayout()
        filter_row.addWidget(self.unscanned)
        filter_row.addStretch()
        filter_row.addWidget(self.refresh_search)
        points.addLayout(filter_row)
        self.result_count = Label("", "caption")
        points.addWidget(self.result_count)
        self.results = QListWidget()
        self.results.setAccessibleName("点位搜索结果")
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.results.setTextElideMode(Qt.ElideMiddle)
        self.results.setUniformItemSizes(True)
        points.addWidget(self.results, 1)
        self.empty_results = Label("", "secondary", word_wrap=True)
        self.empty_results.setAlignment(Qt.AlignCenter)
        points.addWidget(self.empty_results, 1)
        self._matching = []
        self.search.textChanged.connect(self._refresh_results)
        self.search.returnPressed.connect(self._jump_first)
        self.unscanned.toggled.connect(self._refresh_results)
        self.more_results = Button("显示更多")
        self.more_results.clicked.connect(self._more_results)
        points.addWidget(self.more_results)
        self.results.itemClicked.connect(self._jump)
        self.results.itemActivated.connect(self._jump)
        panel.addWidget(Label("素素地图 · lsxy.susudesu.com", "caption"))
        layout.addWidget(self.layers)
        self.layers.hide()
        self.layers_button.toggled.connect(self._toggle_panel)
        self.find_key = QShortcut(QKeySequence.StandardKey.Find, self, self._open_search)
        self.find_key.setContext(Qt.WidgetWithChildrenShortcut)
        self.close_key = QShortcut(QKeySequence("Escape"), self.layers, close_panel.click)
        self.close_key.setContext(Qt.WidgetWithChildrenShortcut)
        self.add_widget(body, 1)
        self.vBoxLayout.setSpacing(8)
        self.vBoxLayout.setAlignment(Qt.Alignment())
        self._sync_view()
        self.line.changed.connect(self._sync_view)
        self.line.flown.connect(lambda: self.draw_route.setChecked(False))

        from_region = self.region_box.currentIndexChanged
        from_region.connect(self._region_changed)
        self.follow_button.clicked.connect(self._follow_player)
        self.service.listeners.append(self._on_event)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.start_requested.connect(self._ensure_running)
        self._start_map = self.start_requested.emit
        MapService.ui_start = self._start_map
        self._map_disposed = False
        from pathlib import Path
        import json
        self.web_settings = Path("user_data/live_web_settings.json")
        try:
            saved = json.loads(self.web_settings.read_text("utf-8"))
            self.web_port = int(saved["port"])
            if not 1 <= self.web_port <= 65535:
                self.web_port = 8765
            restore = saved.get("enabled") is True
        except (OSError, ValueError, KeyError, TypeError):
            self.web_port, restore = 8765, False
        self.web = LiveWeb(self.service, self.store, self.canvas.data)
        self.web_urls = []
        self.web_button.toggled.connect(self._toggle_web)
        self.web_button.clicked.connect(lambda enabled: self._show_qr() if enabled else None)
        self.qr_button.clicked.connect(self._show_qr)
        QApplication.instance().aboutToQuit.connect(self.web.stop)
        if restore and PHONE_MAP_ENABLED:
            self.web_button.setChecked(True)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "panel_pages"):
            self._fit_panel()
            QTimer.singleShot(0, self.day_bar, self.day_bar.look)  # 多半是换了一页：旁边是不是「每天刷新」，等那边摆好再看

    def dispose(self):
        if self._map_disposed:
            return
        self._map_disposed = True
        self.timer.stop()
        self.swept.timer.stop()
        self.line.dispose()
        if self._on_event in self.service.listeners:
            self.service.listeners.remove(self._on_event)
        if MapService.ui_start is self._start_map:
            MapService.ui_start = None
        self.special_notice.present(self, None)
        for page in getattr(main_window(self), "_pages", {}).values():
            notice = getattr(page, "special_notice", None)
            if isinstance(notice, SpecialNotice) and notice._owner is self:
                notice.present(self, None)
        self.canvas.dispose()

    def sit_beside(self, on):
        """摆到别的页旁边（首页、每天刷新、反复打奇波），或者回到自己那一页、自己的小窗。旁边的只剩一张地图：看哪张图、看到哪、开着哪些图层都不动。
        台面摆位置以前叫（bench.Panel.snug），所以换页时不会先闪一下工具条。"""
        if on == self.beside:
            return
        self.beside = on
        if on:
            self.finish_preview(returning=True)             # 「返回」「结束预览」都收起来了，不能还停在预览里
            self.draw_route.setChecked(False)               # 画好的留着
        for part in (self.tools, self.below):
            part.setVisible(not on)
        self.layers.setVisible(self.layers_button.isChecked() and not on)
        self.find_key.setEnabled(not on)
        if on:
            self.map_area.layout().insertWidget(0, self.special_notice)         # 特殊奇波的提醒照样要看得到
        else:
            self.tools.layout().addWidget(self.special_notice)
        self.whole.setVisible(on)
        self.whole.raise_()                                 # 立体地图是盖在上面的
        self._fit_panel()

    def _fit_panel(self):
        narrow = self.viewport().width() < NARROW
        self.layers.setMaximumWidth(16777215 if narrow else 348)     # 上面那一排五个按钮刚好放得下
        self.layers.setMinimumWidth(0 if narrow else 348)
        self.map_area.setVisible(self.beside or not (narrow and self.layers_button.isChecked()))
        self._sync_strips()

    def _sync_strips(self):
        """地图上面那两条，说的都是平面地图上画着的。「宝箱」那一条窄窗口才要：宽的时候右边那一页上都有。"""
        flat = not self.relief_button.isChecked() and not self.beside
        for bar, name, on in ((self.day_bar, "flat", flat), (self.chest_bar, "here", flat and self.viewport().width() < NARROW)):
            if getattr(bar, name) != on:
                setattr(bar, name, on)
                bar.refresh()

    def _open_search(self):
        self.layers_button.setChecked(True)
        self.panel_tabs.button(0).setChecked(True)
        self.panel_pages.setCurrentIndex(0)
        self.search.setFocus()
        self.search.selectAll()

    def _toggle_panel(self, enabled):
        self.layers.setVisible(enabled and not self.beside)
        self._fit_panel()
        self._sync_view()
        if enabled:
            self.canvas.ensure_region()
            self._sync_view()
            self._refresh_results()
            if self.panel_pages.currentIndex() == 0 and not self.beside:
                self.search.setFocus()

    def _show_map(self):
        if self.map_area.isHidden():
            self.layers_button.setChecked(False)

    def _toggle_swept(self, enabled):
        self._lit = None                                    # 他自己动过，就照他的
        self.swept.on = enabled
        self._sync_view()
        self.canvas.update()

    def _open_page(self, index):
        self.panel_tabs.button(index).setChecked(True)
        self.panel_pages.blockSignals(True)  # 翻页和打开一起算一次：中间那一下工具条会先变成两行再变回来，地图跟着跳
        self.panel_pages.setCurrentIndex(index)
        self.panel_pages.blockSignals(False)
        self.layers_button.setChecked(True)
        self._sync_view()

    def _open_swept(self):
        self._open_page(2)

    def _look_at(self, left, top, right, bottom, below=0, edge=160):
        """平面地图跳到这一块，四边留点余地：上下一共留 edge。below 是下边被压着的有多高。"""
        canvas = self.canvas
        canvas.selected_point, canvas.follow, canvas.center = None, False, ((left + right) / 2, (top + bottom) / 2)
        canvas.zoom = max(ZOOM_MIN, min(1., (canvas.width() - 160) / max(1., right - left),
                                        (canvas.height() - edge - below) / max(1., bottom - top)))
        canvas.center = canvas.center[0], canvas.center[1] + below / 2 / canvas.zoom
        canvas.update()
        self._show_map()

    def _show_patch(self, patch):
        """「还没扫到的地方」里点了一处：平面地图跳过去，圈出来。"""
        canvas, book = self.canvas, self.swept.book
        self.finish_preview()  # 预览的可能是另一张图，结束以后图会换回去，清单上的位置就不能用了
        if book is None or book.region != canvas.region:
            return
        self.relief_button.setChecked(False)
        self.draw_route.setChecked(False)
        self._look_at(*patch.box)
        self.swept.pick(patch)

    # ---- 找宝箱 ----
    def open_chests(self, region, groups):
        """「小工具」里点了「在地图上看」：翻到这张图，画出来，只看这几种，右边打开「宝箱」那一页。窄窗口里那一页会盖住地图，不打开，地图上面那一条带他去。"""
        self._turn_to(region)
        self.day_chests.draw(False)                         # 从哪个入口进来就只画哪一种，叠在一起哪个都看不清
        self.chest_panel.show_only(groups)                  # 那一页画着才有，先画再翻
        if self.viewport().width() < NARROW:
            self.layers_button.setChecked(False)
        else:
            self._open_page(4)
        QTimer.singleShot(0, self, lambda: self._frame([place.point for place in self.chests.shown()]))

    def _open_chest_list(self):
        """窄窗口里点了「看清单」。窗口又矮的时候，清单在种类按钮下面露不出来，滚过去。"""
        self._open_page(4)
        QTimer.singleShot(0, self, lambda: self.chest_panel.ensureWidgetVisible(self.chest_panel.list))

    def _chests_drawn(self):
        """「宝箱」那一页，画着的时候才有。正开着它不画了，右边整个收起来：是跟着它打开的。"""
        if not self.chests.on and self.panel_pages.currentIndex() == 4:
            self.layers_button.setChecked(False)
        self._show_tab(4, self.chests.on)

    def _see_chest(self, place):
        """清单里点了一处：跳过去，要先去的几处也框进来，下面说怎么开。"""
        self.finish_preview()
        point = place.point
        if point.region != self.canvas.region:
            return
        self.relief_button.setChecked(False)
        self.draw_route.setChecked(False)
        xs, ys = zip((point.x, point.y), *((stop.x, stop.y) for stop in place.stops))
        box, bar = (min(xs), min(ys), max(xs), max(ys)), self.go_bar
        self._show_map()
        bar.pick(point.region, point.x, point.y, point)
        spare = bar.spare()                                 # 说怎么开的那一条有一百多高，都挪到它上面空着的那一段里
        if spare < FITS or ZOOM_MIN * (box[3] - box[1]) > spare / 2:       # 地图太矮，要先去的几处框不下：保住点的这一处
            box = point.x, point.y, point.x, point.y
        self._look_at(*box, below=self.canvas.height() - spare, edge=min(160, spare // 2))
        bar.up = None                                       # 贴上边还是下边，照挪过的地图重新定
        bar.place()

    # ---- 每日宝箱在哪 ----
    def _turn_to(self, region):
        """翻到这张图。只换看的：正在跑的时候，软件认自己在哪不能跟着换。"""
        self.finish_preview()
        self.go_bar.drop()                                  # 上回点着的那一处，说它的那一条会压住地图
        self.relief_button.setChecked(False)
        self.draw_route.setChecked(False)
        if self.region_box.count() == 0:
            self._fill_regions()
        if self.canvas.public:
            self._select_public_region(region)
        elif (index := self.region_box.findData(region)) > 0:
            self._turned = self._turned or (self.region_box.currentData(),)
            self.region_box.blockSignals(True)
            self.region_box.setCurrentIndex(index)
            self.region_box.blockSignals(False)
        self.canvas.selected_point, self.canvas.follow, self.canvas.region = None, False, region
        self.canvas._cache_key = None
        self._sync_view()
        self._refresh_results()

    def _turn_back(self):
        """他要回到自己那里：上面替他翻的图，先翻回他原来选的，不然「自动」丢了，地图不再跟着人换图。"""
        self._looked = None
        if self._turned is None or self._preview is not None:
            return
        (region,), self._turned = self._turned, None
        self.region_box.blockSignals(True)
        self.region_box.setCurrentIndex(0 if region is None else self.region_box.findData(region))
        self.region_box.blockSignals(False)
        if region is not None:
            self.canvas.region, self.canvas._cache_key = region, None

    def show_day_chests(self, region):
        """「每天刷新」里点了「看在哪」：翻到这张图，画出来，一处不落都看得见。"""
        self._look_for(CHEST, region)
        self.chests.choose(on=False)                        # 只画这一种，同 open_chests
        self.day_chests.draw(True)
        QTimer.singleShot(0, self, lambda: self._frame([spot for spot, _sign, _why in self.day_chests.rows.values()]))

    def show_eggs(self, region):
        """「每天刷新」里捡蛋那一块的「看在哪」，同上。"""
        self._look_for(EGG, region)
        was = self.swept_switch.isChecked(), self.egg_toggle.isChecked()
        lit = self._lit or (None if all(was) else was)
        self.swept_switch.setChecked(True)                  # 关着它，蛋也不画
        self.egg_toggle.setChecked(True)
        self._lit = lit
        QTimer.singleShot(0, self, lambda: self._frame(self.canvas.eggs.nests()))

    def _look_for(self, kind, region):
        canvas = self.canvas
        self.finish_preview()                               # 要记的是预览以前的样子
        was = (self._looked[1] if self._looked and self._put_up(self._looked[0]) else        # 接着看另一样、另一张：还是头一回挪开以前的。中间收起来过的重新记
               (self.region_box.currentData(), self._turned, canvas.region, canvas.center, canvas.zoom, canvas.follow))
        self._turn_to(region)
        self._looked = kind, was
        if not self.beside:                                 # 摆在旁边的本来就收着，回到「地图」页还要开着
            self.layers_button.setChecked(False)

    def hide_day(self, kind):
        """「每天刷新」里点了「不画了」。地图是为了看它挪开的，照原来的样子还回去：哪张图、看到哪、多大、跟不跟着人。替他打开的图层也关回去。"""
        canvas, looked = self.canvas, self._looked
        if kind == CHEST:
            self.day_chests.draw(False)
        else:
            swept, eggs = self._lit or (True, False)
            self.swept_switch.setChecked(swept)
            self.egg_toggle.setChecked(eggs)
            self._lit = None
        if looked and looked[0] == kind:
            box, turned, region, center, zoom, follow = looked[1]
            self._turned = (box,)
            self._turn_back()
            self._turned, canvas._cache_key, canvas._drag = turned, None, None
            canvas.region, canvas.center, canvas.zoom, canvas.follow = region, center, zoom, follow
            canvas.on_frame()                               # 原来就跟着人、现在认得出他在哪的，挪到他那里
            self._sync_view()
            self._refresh_results()

    def _put_up(self, kind):
        return self.day_chests.on if kind == CHEST else self.swept.on and self.canvas.eggs.on

    def shown(self):
        """现在是哪张图、为了看哪一样挪开的（没有是空的）、点「看在哪」画上去的有哪几样。「每天刷新」照它写「看在哪」「看另一张」「不画了」。
        蛋平时就画着，他点过「看在哪」的才算。"""
        looked = self._looked[0] if self._looked else ""
        asked = [] if self.relief_button.isChecked() else [kind for kind in (CHEST, EGG) if self._put_up(kind) and (kind == CHEST or looked == EGG or self._lit)]
        return self.canvas.region, looked if looked in asked else "", tuple(asked)

    def _frame(self, spots):
        """这几处一处不落都看得见。刚翻到这一页，图多大要等摆好了才知道，所以隔一拍才叫。窗口矮的时候，滚轮能缩到的最小还是放不下，这里可以更小。"""
        if spots:
            canvas, xs, ys = self.canvas, [spot.x for spot in spots], [spot.y for spot in spots]
            canvas.follow, canvas.center = False, ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
            canvas.zoom = max(.01, min(1., (canvas.width() - 60) / max(1., max(xs) - min(xs)), (canvas.height() - 60) / max(1., max(ys) - min(ys))))
            canvas.update()

    def _daily_beside(self):
        """「每天刷新」那一页是不是就在旁边。在另一个窗口里的不算，可能被盖着。"""
        shell = getattr(main_window(self), "_kibo_shell", None)
        block = shell.widgets.get(shell.bench.slot("daily", "daily")) if shell is not None else None
        return block is not None and block.isVisible() and block.window() is self.window()

    def _go_block(self, key):
        """回左边哪一页的哪一块。这一页在外面的小窗里时，先把主窗口亮出来。"""
        window = main_window(self)
        shell = getattr(window, "_kibo_shell", None)
        if shell is not None:
            if not window.isActiveWindow():
                shell.open_main()
            shell.do(Press("", "see_block", key))

    # ---- 画线、框一片 ----
    def _draw_with(self, tool):
        """「画线」那一页点了一种画法。正用着的再点一下就是不画了。"""
        stop = self.canvas.drawing and self.line.tool == tool
        self.finish_preview()
        self.relief_button.setChecked(False)
        if not self.draw_route.isEnabled():
            return
        self.line.use(tool)
        self.draw_route.setChecked(not stop)
        if not stop and self.viewport().width() < NARROW:  # 窄窗口里这一页盖着地图，先让出来
            self._show_map()

    def _see_spot(self, spot):
        """清单里点了一处：跳过去，圈出来。还在画的话接着画。"""
        self.finish_preview()
        if self.line.shown is None or spot not in self.line.shown.spots or self.line.shown.region != self.canvas.region:
            return
        self.relief_button.setChecked(False)
        xs, ys = zip(*spot.points)
        self._look_at(min(xs), min(ys), max(xs), max(ys))
        self.line.pick(spot)

    def _see_line(self, line):
        """看存下来的一条。"""
        self.finish_preview()
        if line.route.region != self.canvas.region:
            return
        self.relief_button.setChecked(False)
        self.draw_route.setChecked(False)
        self.line.show(line)
        frame = (line.box[:2], line.box[2:]) if line.box else ()
        xs, ys = zip(*line.drawn, *frame, *(p for block in line.route.blocks for p in (block.station.spot, *block.points)))
        self._look_at(min(xs), min(ys), max(xs), max(ys))

    def _show_doubted(self):
        show_doubted(self, self.service.kibo_marks, lambda: (self._refresh_marks(), self.canvas.update()))

    def begin_sketch(self, region):
        """来自每日寻踪的显式画线请求。切换画布不重绑游戏定位。"""
        if (region not in ("xysg", "fls") or self._map_disposed
                or not callable(getattr(main_window(self), "switch_to", None))):
            return False
        if self.region_box.count() == 0:
            self._fill_regions()
        if self.region_box.findData(region) < 1:
            return False
        self.finish_preview(returning=True)
        self.draw_route.setChecked(False)
        self.relief_button.setChecked(False)
        self.layers_button.setChecked(False)
        if self.service.worker is None:
            self._set_public(True)
            # 主窗只是临时借用公开底图，独立离线窗口的 _public_sketch 才禁止连接。
            self._drawing_on_atlas = True
            self._select_public_region(region)
        else:
            if region not in self.service.maps:
                return False
            if self.canvas.public:
                self._set_public(False)
            self.region_box.blockSignals(True)
            self.region_box.setCurrentIndex(self.region_box.findData(region))
            self.region_box.blockSignals(False)
            if self.canvas.region != region:
                self.canvas.region = region
                self.canvas.center, self.canvas.zoom = (4096., 4096.), ZOOM_DEFAULT
                self.canvas._cache_key = None
        self.canvas.selected_point = None
        self.canvas.follow = False
        self._sync_view()
        main_window(self).switch_to(self)
        if not self.draw_route.isEnabled():
            return False
        self.line.use("line")
        self.draw_route.setChecked(True)
        return True

    def preview_plan(self, origin, route=None, point=None):
        """仅在当前窗口预览，不向定位服务发送区域选择或草稿。"""
        from src.kibo.patrol import REGIONS
        from src.kibo.patrol_mesh.apc_flight import coordinate
        region = getattr(point, "region", None) or getattr(route, "region", None)
        if not callable(getattr(main_window(self), "switch_to", None)) or not isinstance(region, str) or region not in REGIONS:
            return False
        if point is not None and (getattr(point, "region", None) != region or
                                  not coordinate((getattr(point, "x", None), getattr(point, "y", None))) or
                                  not isinstance(getattr(point, "name", None), str)):
            return False
        if route is not None and (getattr(route, "region", None) != region or
                                  not isinstance(getattr(route, "points", None), (list, tuple)) or
                                  not 2 <= len(route.points) <= 4096 or
                                  not all(coordinate(pair) for pair in route.points) or
                                  any(math.dist(start, end) <= 1e-5 for start, end in zip(route.points, route.points[1:])) or
                                  not isinstance(getattr(route, "name", None), str)):
            return False
        if self.region_box.count() == 0:
            self._fill_regions()
        index = self.region_box.findData(region)
        if index < 0:
            return False
        canvas = self.canvas
        self.finish_preview()
        self.draw_route.setChecked(False)
        self._preview = (origin, canvas.region, canvas.center, canvas.zoom, canvas.selected_point,
                         canvas.follow, self.region_box.currentIndex(), self.relief_button.isChecked(),
                         self.layers_button.isChecked(), getattr(canvas.relief, "yaw", 0.),
                         getattr(canvas.relief, "pitch", 44.))
        self.layers_button.setChecked(False)
        self.region_box.blockSignals(True)
        self.region_box.setCurrentIndex(index)
        self.region_box.blockSignals(False)
        self.region_box.setEnabled(False)
        canvas.preview_route = route
        make_guide = getattr(origin, "daily_guide", None)
        self._daily = make_guide(route, point) if callable(make_guide) else None
        canvas.previewing = True
        canvas.follow = False
        canvas.region = region
        canvas.selected_point = point
        self._set_public(self._offline_example())
        kind = getattr(route, "preview_kind", None)
        foot = point and kind in ("field-preview", "sample-preview")
        focused = foot or (point and kind in ("target-preview", "network-preview", "air-preview", "egg-preview",
                                               "gather-preview"))
        if foot:
            from src.kibo.patrol_mesh.apc_entry import PreviewTrack
            try:
                self._track = PreviewTrack(route, point)
            except (AttributeError, TypeError, ValueError):
                self._track = None
        if focused:
            # 群落中心和观察位不同，连同原始折线一起取景。
            east, south = zip(*route.points, (float(point.x), float(point.y)))
            canvas.center = ((max(east)+min(east))/2, (max(south)+min(south))/2)
            canvas.zoom = max(ZOOM_MIN, min(ZOOM_MAX, max(1, canvas.width()-96) / max(1., max(east)-min(east)),
                                            max(1, canvas.height()-120) / max(1., max(south)-min(south))))
        elif point:
            canvas.center = (float(point.x), float(point.y))
            canvas.zoom = .8
        else:
            east, south = zip(*route.points)
            canvas.center = ((max(east)+min(east))/2, (max(south)+min(south))/2)
            canvas.zoom = max(ZOOM_MIN, min(1.6, max(240, canvas.width() - 100)/max(1., max(east)-min(east)),
                                              max(140, canvas.height() - 120)/max(1., max(south)-min(south))))
        title = point.name if point else route.name
        if foot:
            title += " · 公开起点试算" if route.key == "sample-preview" else " · 核对时的步行首段"
        elif kind == "target-preview":
            title += f" · 观察路段 {route.metres:.0f} 米"
        elif self._daily and self._daily.stations:
            title = f"{route.name} · {len(route.stops)} 站 · {route.metres:.0f} 米"
        elif kind == "network-preview":
            title += " · 所属整线（含其他群落）"
        elif kind == "air-preview":
            title += f" · 空中往返试算 {route.metres:.0f} 米"
        elif kind == "egg-preview":
            title += f" · {route.name} {route.metres:.0f} 米"
        elif kind == "gather-preview":
            title = f"{point.name if point else route.station.name} · 采集顺序 · {route.metres:.0f} 米"
        elif kind == "drawn-preview":
            title = f"自画路线 · {len(route.points)} 点 · {route.metres:.1f} 米"
        self.preview_name.set_message(f"{title} · 连续指路" if self._daily and self._daily.stations
                                      else f"{REGIONS[region]} · {title} · 仅预览")
        self.preview_bar.show()
        self.relief_button.setChecked(True)
        if canvas.relief is not None:
            canvas.relief.yaw = 0.
            canvas.relief.pitch = 68. if focused else (55. if point else 62.)
        self._sync_view()
        self._preview_location()
        main_window(self).switch_to(self)
        canvas.update()
        return True

    def _offline_example(self):
        if self._preview is None or self.service.worker is not None:
            return False
        route = self.canvas.preview_route
        return (getattr(route, "preview_kind", None) in ("sample-preview", "target-preview",
                                                        "network-preview", "air-preview", "drawn-preview",
                                                        "egg-preview", "gather-preview")
                or route is None and getattr(self.canvas.selected_point, "category", None) in ("kiboHabitat", "eggNest"))

    def _set_public(self, enabled):
        self._looked = None                                 # 离线看图没有「自动」那一项，记着的还不回去
        self.canvas.set_public(enabled)
        if not enabled:
            self._drawing_on_atlas = False
        self.follow_button.setVisible(not (enabled and self._preview is not None))
        self.follow_button.setText("开启定位" if enabled else "回到我的位置")
        self.follow_button.setToolTip("看后台桌面里的游戏画面认出你在哪，不会操控角色" if enabled else "结束画线并恢复跟随角色")
        if enabled:
            self.status_label.set_message("公开示例" if self._preview else "离线地图")
        elif self.service.worker is None:
            self.status_label.set_message("还没开始定位")
        self._sync_swept(self.relief_button.isChecked())

    def _start_preview_location(self):
        from src.kibo.map_service import uses_child_session
        if not self.canvas.public or self._map_disposed:
            return
        if not uses_child_session():
            self.legend.set_message("后台桌面还没开，认不出你在哪。地图照样能看")
            return
        self._ensure_running(native_only=True)
        self._preview_location()

    def _end_and_show_map(self):
        self.finish_preview()

    def _preview_location(self):
        point = self.canvas.selected_point
        daily = self._daily
        if self._preview is None:
            return
        if not daily and getattr(point, "category", None) not in ("kiboHabitat", "eggNest"):
            if getattr(self.canvas.preview_route, "preview_kind", None) == "drawn-preview":
                self.legend.set_message("青线为自画路线 · 仅预览，未确认可通行或实扫")
            return
        from src.kibo.patrol_mesh.apc_entry import snapshot
        route, track, service = self.canvas.preview_route, self._track, self.service
        offline = self._offline_example()
        self.preview_live.setVisible(offline)
        if track and not track.matches(route, point):
            self._track = track = None
        active = ""
        text = ""
        alert = False
        region = daily.route.region if daily else point.region
        if not offline and service is MapService.running() and self.canvas.region == region:
            try:
                with service._lock:
                    fix = snapshot(service)
                    signals = getattr(service, "special_alerts", None)
                    banner = signals.view() if isinstance(signals, SpecialAlerts) else None
                    alert = bool(service.state().notice or (banner and banner.review is not None))
                    if (not alert and service.worker is not None and not service.restart_requested
                            and service._pending_locator_reset is None and not (banner and banner.stopped)):
                        now = time.time()
                        text = _preview_distances(point, route, fix, service.generation, now)
                        if daily and self.isVisible() and route == daily.route:
                            from src.kibo.patrol_mesh.apc_entry import current_fix
                            if daily.last is not None or current_fix(fix, region, service.generation, now):
                                active = daily.update(fix, service.generation, now, time.monotonic())
                                if not daily.closed:
                                    text = text or "自画路线 · 平面位置对照"
                        if text and track and self.isVisible():
                            active = track.observe(fix, service.generation, now, time.monotonic())
            except (AttributeError, TypeError, ValueError, OverflowError):
                text = ""
        if track and not active:
            track.clear()
        if daily and not active and (daily.last is not None or alert):
            daily.stop("有特殊奇波提示" if alert else "定位中断")
        before, old_target = self.canvas.preview_fix, self.canvas.preview_next
        self.canvas.preview_fix = fix if text and (not daily or daily.last is not None) else None
        self.canvas.preview_next = route.points[daily.index] if daily and daily.last is not None else None
        if (old_target != self.canvas.preview_next or (before is not None and self.canvas.preview_fix is None)) and self.canvas.relief:
            self.canvas.relief.update()
        if alert:
            message = "有特殊奇波提示 · 暂停位置跟随，返回寻踪查看"
        elif offline:
            message = "公开地形 · 未开启定位，不会操控角色"
            self.status_label.set_message("公开示例")
        else:
            message = text or "等待本区定位 · 距离仅供参考，不能判断通路或高度"
        if not alert:
            hint = {"target-preview": "青线为到观察站的路段，绿圈为群落",
                    "network-preview": "青线经过多个群落",
                    "egg-preview": "青线为试算路段，绿圈为蛋点，未确认有蛋",
                    "air-preview": "青线为地表投影，折返点用于观察"}.get(getattr(route, "preview_kind", None))
            if hint:
                message = hint + " · " + message
            if daily and daily.last is not None:
                message = "橙圈为下一点，青线为地表投影 · 只提示方向，不控制角色"
        self.legend.set_message(message)
        self.track_note.setVisible((track is not None or daily is not None) and not alert)
        if daily:
            self.track_note.set_message(daily.closed or active or "开启同区定位后显示下一点 · 不控制游戏或记录扫描")
        if track:
            if active:
                note = "平面定位 · " + active
            elif text:
                note = "等待非骑乘状态和连续定位 · 当前只显示距离"
            else:
                note = "起点 → 折返点 → 起点 · 只读位置提示，未实走或扫描"
            self.track_note.set_message(note)

    def finish_preview(self, *, restore_mode=True, returning=False):
        if self._preview is None:
            return
        canvas = self.canvas
        shown_region, shown_center = canvas.region, canvas.center
        (origin, canvas.region, canvas.center, canvas.zoom, canvas.selected_point, canvas.follow, index,
         relief, layers, yaw, pitch) = self._preview
        self._preview = self._track = self._daily = None
        if returning and canvas.public:
            self._set_public(False)
        elif canvas.public:
            if canvas.region is None:
                canvas.region = shown_region
                start = canvas.preview_route.points[0] if canvas.preview_route else shown_center
                canvas.center, canvas.zoom = (float(start[0]), float(start[1])), 1.
                index = self.region_box.findData(canvas.region)
            canvas.follow = False
            self._set_public(True)
        self.preview_live.hide()
        self.track_note.hide()
        self.preview_bar.hide()
        canvas.preview_route = canvas.preview_fix = canvas.preview_next = None
        canvas.previewing = False
        self.region_box.blockSignals(True)
        self.region_box.setCurrentIndex(index)
        self.region_box.blockSignals(False)
        self.region_box.setEnabled(True)
        if canvas.relief is not None:
            canvas.relief.yaw, canvas.relief.pitch = yaw, pitch
        if restore_mode:
            self.relief_button.setChecked(relief)
        self.layers_button.setChecked(layers)
        self._sync_view()
        canvas.update()

    def back_to_patrol(self):
        if self._preview is not None:
            origin = self._preview[0]
            self.finish_preview(returning=True)
            main_window(self).switch_to(origin)

    def _toggle_relief(self, enabled):
        if not enabled:
            self.finish_preview(restore_mode=False)
        self._show_map()
        if enabled:
            self.draw_route.setChecked(False)
        self.terrain_switch.setEnabled(not enabled)
        self.canvas.terrain_visible = not enabled and self.terrain_switch.isChecked()
        self.gaps_switch.setEnabled(not enabled)
        self.canvas.gaps_visible = not enabled and self.gaps_switch.isChecked()
        self.canvas.set_relief(enabled)
        self._sync_special()
        self.relief_button.setText("平面地图" if enabled else "立体地图")
        self._sync_view()

    def _sync_view(self):
        relief = self.relief_button.isChecked()
        if self._view_region != self.canvas.region:
            self._view_region = self.canvas.region
            QTimer.singleShot(0, self.line, self.line.refresh)  # 上一张图的路线马上收掉
            for one in (self.chest_panel, self.chest_bar):
                QTimer.singleShot(0, one, one.refresh)
            QTimer.singleShot(0, self.day_chests, self.day_chests.look)
            if self.swept.timer.isActive():  # 换了图，涂色和数字马上跟着换。另排一拍：它要是出错，不能连累这里后面的取定位
                QTimer.singleShot(0, self.swept, self.swept.refresh)
        self._sync_swept(relief)
        self._sync_strips()
        self.go_bar.keep()
        supported = self.canvas.region in ("fls", "xysg")
        can_draw = not self.canvas.public or self._drawing_on_atlas or getattr(self, "_public_sketch", False)
        if not supported or relief or self._preview is not None or not can_draw:
            self.draw_route.setChecked(False)
        self.draw_route.setEnabled(supported and not relief and can_draw and self._preview is None)
        self.line_bar.setVisible(self.draw_route.isEnabled() and self.line.going)
        beside = self.layers_button.isChecked() and self.panel_pages.currentIndex() == 3  # 右边那页上有同样的两个，工具条上就不重复，免得挤成两行
        for button in (self.undo_route, self.clear_route):
            button.setVisible(self.draw_route.isChecked() and not beside)
        self._show_tab(3, can_draw)
        if relief:
            tip = "切回平面地图后可画路线"
            help_text = "左键拖动 · 右键旋转 · 滚轮缩放 · 双击回到自己" + (" · 点一处，能让软件飞过去" if self.go_bar.allowed() else "")
        elif not supported:
            tip = "画路线支持新芽山谷和弗利斯城邦"
            help_text = "拖动平移 · 滚轮缩放 · 双击回到自己 · 这页只看画面，不会操作游戏"
        else:
            tip = "左键点选或拖动画线，松手就算出能飞的路线，右键撤销。退出画线后可平移地图。画的线会留着，下次打开还在。"
            if self.draw_route.isChecked():
                faint = f" · {FAINT_RED}" if self.line.shut() else ""
                help_text = (f"按住左键拖出一块，松手就排{faint} · 右键撤销 · 滚轮缩放 · 想挪地图先点「结束画线」" if self.line.tool == "box" else
                             f"左键画线，松手就算{faint} · 右键撤销一笔 · 滚轮缩放 · 想挪地图先点「结束画线」")
            elif self.gaps_switch.isChecked():
                help_text = GAPS_LEGEND + ("（第一次要算几十秒，算好自动显示）"
                                           if gap_pending(self.canvas.region) else "")
            elif self.terrain_switch.isChecked():
                help_text = TERRAIN_LEGEND
            elif getattr(self, "_progress", ""):
                help_text = ROUTE_LEGEND
            elif self.line.legend():
                help_text = self.line.legend()
            else:
                help_text = ("拖动平移 · 滚轮缩放 · 这页只看画面，不会操作游戏" if self.canvas.public else
                             "拖动平移 · 滚轮缩放 · 双击回到自己 · 点一处，能让软件飞过去")
        if self.canvas.public and not can_draw:
            tip = "开启定位并切回平面地图后可画路线"
            if not relief:
                help_text = "离线地图 · 拖动平移，滚轮缩放，选择区域或搜索点位"
        self.draw_route.setToolTip(tip)
        self.legend.set_message(help_text)
        if self._preview is not None:
            self._preview_location()

    def _sync_swept(self, relief):
        """扫过的地方只画在平面地图上；离线看图时没有这一项。"""
        live = not self.canvas.public
        self.swept_group.setVisible(live)
        self.swept_switch.setEnabled(not relief)
        self.swept_bar.setVisible(live and not relief and self.swept_switch.isChecked())
        self._show_tab(2, live)

    def _show_tab(self, index, shown):
        """右边某一页现在有没有。正开着的那页没了，就回到第一页。"""
        self.panel_tabs.button(index).setVisible(shown)
        if not shown and self.panel_pages.currentIndex() == index:
            self.panel_tabs.button(0).setChecked(True)
            self.panel_pages.setCurrentIndex(0)

    def _sketch_help(self, enabled):
        if enabled:
            self._show_map()
            if self.viewport().width() >= NARROW:  # 窄窗口里这一页会盖住地图，画完点图下面那一条再开
                self._open_page(3)
            self.line.wake()
        else:
            self.line.refresh()
        self._sync_view()

    def _undo_line(self, clear):
        line = self.line
        if clear and line.tool == "line" and line.points() and not line.is_kept() and QMessageBox.question(
                self, "清空草稿", "把这张图上画的线全部删掉？删掉后找不回来。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        line.undo(clear)
        self.canvas.edit_sketch(self.draw_route.isChecked())

    def _category_changed(self, item):
        keys = {k for k in self.canvas.data.keys if k[0] == item.data(Qt.UserRole)}
        if item.checkState() == Qt.Checked:
            self.canvas.enabled.update(keys)
        else:
            self.canvas.enabled.difference_update(keys)
        self.canvas.update()

    def _spawn_changed(self, checked):
        self.canvas.show_spawn = checked
        self.canvas.update()

    def _refresh_results(self, *_):
        if not self.layers_button.isChecked():
            return
        self.results.clear()
        data, region = self.canvas.data, self.canvas.region
        self._matching = []
        self._distances = {}
        self._list_version = (region, self.store.tracker.version if self.unscanned.isChecked() else None)
        self.more_results.hide()
        self.results.hide()
        self.result_count.hide()
        self.empty_results.show()
        if not data:
            self.empty_results.setText("点位数据加载失败，请检查地图资源。" if self.canvas.data_error
                                       else "缺少点位数据，仍可浏览地图。")
            return
        if not region:
            self.empty_results.setText("正在等待地图加载，也可以手动选择区域。")
            return
        unseen = None
        if self.unscanned.isChecked():
            stats = self.store.tracker.stats(region, region_index(data, region).points)
            unseen = {p.id for p in stats["uncovered"]}
        query = self.search.text().strip()
        found = {p.sid: p for p in (*data.search(query), *named(region, query))}
        self._matching = [p for p in found.values()
                          if p.region == region and (unseen is None or p.sid in unseen)]
        if not self._matching:
            self.empty_results.setText("没有还没看过的。把「只看今天还没看过的」关掉再找。" if unseen is not None
                                       else "这张图上没找到，换个名字再试。")
            return
        # 只在搜索或显式刷新时取定位快照，避免移动中列表自动换位。
        fix = None if self.canvas.public else self.service.state()
        scale = getattr(fix, "m_per_px", None)
        if (fix and fix.fix is True and fix.region == region and not getattr(fix, "provisional", False)
                and all(type(v) in (int, float) and math.isfinite(v) for v in (fix.x, fix.y, scale))
                and scale > 0):
            self._distances = {p.sid: math.hypot(p.x-fix.x, p.y-fix.y)*scale for p in self._matching}
        if query or self._distances:
            term = query.casefold()
            self._matching.sort(key=lambda p: (p.name.casefold() != term, self._distances.get(p.sid, 0)))
        self.empty_results.hide()
        self.results.show()
        self.result_count.show()
        self._more_results()
        self.results.setCurrentRow(0)

    def _more_results(self):
        start = self.results.count()
        for p in self._matching[start:start+100]:
            coords = f"{p.x:.0f}, {p.y:.0f}"
            metres = self._distances.get(p.sid)
            detail = coords if metres is None else f"约 {metres:.0f} 米"
            item = QListWidgetItem(f"{p.name} · {detail}", self.results)
            item.setToolTip(escape(f"{p.name} · {coords}"))
            item.setSizeHint(QSize(0, max(32, self.results.fontMetrics().height()+12)))
            item.setData(Qt.UserRole, p)
        total = len(self._matching)
        self.more_results.setVisible(self.results.count() < total)
        from bsm.mapdata import REGIONS
        area = REGIONS.get(self.canvas.region, "本区")
        detail = "搜索时直线距离" if self._distances else "点击或回车定位"
        self.result_count.setText(f"{area} {total} 处 · {detail}")

    def _jump_first(self):
        item = self.results.currentItem()
        if item is not None:
            self._jump(item)

    def _jump(self, item):
        p = item.data(Qt.UserRole)
        if not p or p.region != self.canvas.region:
            self._refresh_results()
            return
        self.draw_route.setChecked(False)
        chest = world_chests.of(p)
        if chest is not None:  # 只打开宝箱那一层、勾上这一种：整类「探索挑战」有三百多处，都画出来反而找不到
            self.chests.choose(on=True, groups=self.chests.groups | {chest.group}, area=self.chests.area if self.chests.area == chest.area else "")
        for i in range(self.filters.count() if chest is None else 0):
            category = self.filters.item(i)
            if category.data(Qt.UserRole) == p.category:
                category.setCheckState(Qt.Checked)
                break
        if self._preview is not None:
            self.finish_preview()
            if p.region != self.canvas.region:
                if not self.canvas.public:
                    return
                self._select_public_region(p.region)
        self.canvas.follow = False
        self.canvas.selected_point = p
        self.canvas.center = (p.x, p.y)
        self.canvas.zoom = max(1., self.canvas.zoom)
        self.canvas.update()
        self._show_map()
        self.go_bar.pick(p.region, p.x, p.y, p)

    def _show_qr(self):
        if not self.web_urls:
            return
        dialog = Dialog(self, "副屏/手机地图", "手机和电脑连接同一网络后，扫码打开地图。",
                        ok_text="关闭", width=420)
        dialog.set_cancel_visible(False)
        qr = Label()
        qr.setAlignment(Qt.AlignCenter)
        links = ComboBox()
        for url in self.web_urls:
            links.addItem(url.partition("?")[0], url)

        def select_address(index):
            self._display_qr(qr, links.itemData(index))

        def copy_link():
            QApplication.clipboard().setText(links.currentData())
            show_toast(dialog, "已复制链接")

        copy = Button("复制链接")
        copy.clicked.connect(copy_link)
        links.currentIndexChanged.connect(select_address)
        select_address(0)
        for widget in (qr, links, copy):
            dialog.body.addWidget(widget)
        dialog.accepted.connect(dialog.deleteLater)
        dialog.rejected.connect(dialog.deleteLater)
        dialog.open()

    @staticmethod
    def _display_qr(label, url):
        label.clear()
        if not url:
            return
        from bsm.qr import cached_matrix
        matrix = cached_matrix(url)
        image = QImage(len(matrix) + 8, len(matrix) + 8, QImage.Format_RGB32)
        image.fill(Qt.white)
        for y, line in enumerate(matrix):
            for x, black in enumerate(line):
                if black:
                    image.setPixelColor(x + 4, y + 4, QColor("black"))
        label.setPixmap(QPixmap.fromImage(image).scaled(image.width()*3, image.height()*3))

    def _toggle_web(self, enabled):
        from src.kibo.json_file import replace_json
        self.web_urls.clear()
        if enabled:
            try:
                self.service.start()
                self._sync_coverage()
                self.timer.start(100)
                self.web_port = self.web.start(self.web_port)
                urls = self.web.server.urls()
                urls.append(f"http://127.0.0.1:{self.web_port}/?k={self.web.server.token}")
                self.web_urls = urls
            except Exception as error:
                self.web.stop()
                self.web_button.setChecked(False)
                self.web_button.setToolTip(f"副屏/手机地图启动失败：{error}")
                if self.isVisible():
                    show_toast(self, f"副屏/手机地图启动失败：{error}")
                return
        else:
            self.web.stop()
        self.qr_button.setEnabled(enabled)
        self.web_button.setToolTip("")
        self.web_settings.parent.mkdir(exist_ok=True, parents=True)
        replace_json(self.web_settings, dict(enabled=enabled, port=self.web_port))

    @property
    def name(self):
        return "大地图"

    def showEvent(self, event):
        super().showEvent(event)
        if not self._offline_example() and (not self.canvas.public or self.service.worker is not None):
            self._ensure_running()
        if self._preview is not None:
            self._preview_location()

    def hideEvent(self, event):
        if self._track:
            self._track.clear()
        if self._daily and self._daily.last is not None:
            self._daily.stop("已离开地图")
        self.canvas.preview_fix = self.canvas.preview_next = None
        self.track_note.hide()
        if self._preview is not None:
            self.legend.set_message("")
        super().hideEvent(event)

    def _ensure_running(self, *, native_only=False):
        """开定位并开始取事件；没打开过大地图页时由跑图任务通过 start_requested 调用。"""
        if self._map_disposed:
            return
        if self.service.worker is None:
            try:
                if native_only:
                    self.service.start(native_only=True)
                    if self.service.worker is None:
                        return
                else:
                    self.service.start()
            except Exception as error:
                self.logger.error(f"大地图启动失败: {error}")
                self.status_label.set_message(f"启动失败：{error}")
                return
        if self.canvas.public and self.service.worker is not None:
            self._set_public(False)
            self._sync_view()
            self.canvas.update()
        if self.region_box.count() == 0:
            self._fill_regions()
        SpecialAlerts.attach(self.service)
        # 切走后仍继续取事件：跑图任务和特殊奇波记录都靠它。
        if not self.timer.isActive():
            self._sync_coverage()
            self.timer.start(100)
        self.swept.wake()

    def daily_marking(self, *, start=False):
        """只复用本页的定位和提醒，不切换地图、限定搜索区或发出游戏操作。"""
        from src.kibo.map_service import uses_child_session
        from src.kibo.patrol import REGIONS
        from src.kibo.patrol_mesh.apc_entry import current_fix, snapshot

        service = self.service
        if self._map_disposed or getattr(self, "_public_sketch", False):
            return False, "仅预览，未连接游戏"
        if start:
            if not uses_child_session():
                return False, "请先连接原生 PC 子会话"
            if service.worker is not None and service._child_session is not True:
                return False, "「地图」正在使用其它采集来源"
            self._ensure_running(native_only=True)
        with service._lock:
            worker = service.worker
            if worker is None:
                return False, "请先连接原生 PC 子会话" if start else "未开启定位"
            if service._child_session is not True or not uses_child_session():
                return False, "请先连接原生 PC 子会话"
            if (worker.stop.is_set() or worker.failed.is_set() or worker.special_kibo_failed
                    or not worker.special_kibo_enabled or not self.timer.isActive()):
                return False, "识别不可用，请在「地图」检查定位"
            if not service._check_day():
                return False, "系统时间异常，请核对北京时间"
            alerts = service.special_alerts
            banner = alerts.view() if isinstance(alerts, SpecialAlerts) else None
            if not banner or banner.stopped:
                return True, "等待识别服务就绪"
            confirmed = sum(m.get("region") in REGIONS for m in service.kibo_marks.marks())
            hint = f"双图已标记 {confirmed} 处"
            if banner.review is not None or service.state().notice:
                return True, f"附近有特殊提示 · {hint}"
            fix = snapshot(service)
            if (service.restart_requested or service._pending_locator_reset is not None
                    or fix.region not in REGIONS or not current_fix(fix, fix.region, service.generation, time.time())):
                return True, f"等待双图定位 · {hint}"
            return True, f"{REGIONS[fix.region]}识别中 · {hint}"

    def _fill_regions(self):
        from bsm.mapdata import REGIONS
        self.region_box.blockSignals(True)
        self.region_box.clear()
        self.region_box.addItem("自动", None)
        for key, label in REGIONS.items():
            self.region_box.addItem(label, key)
        self.region_box.blockSignals(False)

    def _sync_coverage(self):
        worker = self.service.worker
        if worker:
            if self.store.tracker.enabled:
                worker.sweep_active.set()
                worker.resume_sampling.put("刷奇波识别")
            else:
                worker.sweep_active.clear()

    def _follow_player(self):
        if self.canvas.public:
            self._start_preview_location()
            if self.canvas.public or self._preview is not None:
                return
            self.region_box.blockSignals(True)
            self.region_box.setCurrentIndex(0)
            self.region_box.blockSignals(False)
        self._end_and_show_map()
        self._show_map()
        self.canvas.selected_point = None
        self.canvas.region = self.region_box.currentData()
        self.canvas.recenter()

    def _toggle_hints(self, checked):
        self.canvas.show_hints = checked
        if not checked:
            self._hint_id = None
        self._refresh_marks()
        self.canvas.update()

    def _likely(self, region=None):
        """没看清、但像真的那几只。简易里也画：不画的话，两只只看清一只的时候，他不知道还有一只。"""
        return self.service.kibo_marks.likely(region)

    def _refresh_marks(self):
        hints = self._likely()
        self.canvas.show_hints = self.hint_toggle.isChecked()
        marks = self.service.kibo_marks.marks()
        here = sum(not is_over(mark) for mark in marks)
        self.summary.setText(f"今日特殊奇波 {len(marks)} 只" + (f"，还在 {here} 只" if here < len(marks) else ""))
        doubted = len(self.service.kibo_marks.doubted())
        self.doubt_button.setText(f"可能看错的 {doubted} 只")
        self.doubt_button.setVisible(doubted > 0)
        self.hint_row.setVisible(bool(hints))
        self.hint_toggle.setText(f"可能还有 {len(hints)} 只")
        if all(m["id"] != self._hint_id for m in hints):
            self._hint_id = None

    def _next_hint(self, *, region=None):
        """一只一只看过去，新看到的在前。地图不再跟着角色走。"""
        hints = self._likely(region)
        if not hints:
            self._refresh_marks()
            return
        hints.sort(key=lambda m: m.get("first", 0), reverse=True)
        prev = next((i for i, m in enumerate(hints) if m["id"] == self._hint_id), -1)
        i = (prev + 1) % len(hints)
        mark = hints[i]
        self._focus_mark(mark, "那只没看清的奇波")
        self.hint_toggle.setChecked(True)
        self._hint_id = mark["id"]

    def _next_mark(self):
        self.focus_today()

    def _focus_mark(self, mark, what="的特殊奇波"):
        """what 见 GoBar.pick_mark。"""
        self.finish_preview()
        self._show_map()
        self.draw_route.setChecked(False)
        if self.canvas.public:
            self.canvas.public_marks = True
            self._select_public_region(mark["region"])
        else:
            i = self.region_box.findData(mark["region"])
            if i > 0:
                self._turned = self._turned or (self.region_box.currentData(),)      # 看完点「回到我的位置」，翻得回去
                self.region_box.blockSignals(True)
                self.region_box.setCurrentIndex(i)
                self.region_box.blockSignals(False)
        self.canvas.selected_point = None
        self.canvas.follow = False
        self.canvas.region = mark["region"]
        self.canvas.center = spot(mark)
        self.canvas.update()
        self.go_bar.pick_mark(mark, what)

    def focus_today(self, region=None):
        marks = self.service.kibo_marks.marks(region) if region else self.service.kibo_marks.marks()
        marks = [mark for mark in marks if not is_over(mark)] or marks              # 还有在的，就只看还在的
        if marks:
            index = getattr(self, "_mark_index", 0) % len(marks)
            self._focus_mark(marks[index])
            self._mark_index = index + 1
        elif self._likely(region):
            self._next_hint(region=region)
        else:
            self.legend.set_message("今天尚无已确认的特殊奇波标记")

    def _clear_coverage(self):
        """地图上涂的「看过的地方」和自动规划用的那份一起清。前一份要存盘，在后台做，做完 _coverage_cleared 说一声。"""
        if QMessageBox.question(self, "清空今天看过的", "今天看过的地方全部清掉，从现在起重新算？\n"
                                "两张图都清。特殊奇波的标记和跑图记录不动。",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            from bsm.mapdata import REGIONS
            for region in REGIONS:
                self.store.tracker.clear(region)
            self.store.dirty = True
            self._flush()
            self.clear_swept.setEnabled(False)
            self.clear_swept.setText("正在清空…")
            self.swept.wipe()

    def _coverage_cleared(self, done):
        self.clear_swept.setText("清空今天看过的")
        self.clear_swept.setEnabled(True)
        show_toast(self, "清空了，今天看过的地方从现在起重新算" if done else "没清干净：存档写不进去，等一会儿再点一次")

    def _toggle_terrain(self, enabled):
        self.canvas.terrain_visible = enabled and not self.relief_button.isChecked()
        self._sync_view()
        self.canvas.update()

    def _toggle_gaps(self, enabled):
        self.canvas.gaps_visible = enabled and not self.relief_button.isChecked()
        if enabled:
            gap_layer(self.canvas.region)  # 没有缓存时开始在后台算
            self._gap_timer.start()
        else:
            self._gap_timer.stop()
        self._sync_view()
        self.canvas.update()

    def _poll_gaps(self):
        """后台算好之前每秒看一次，算好就重画并收起「正在算」的提示。"""
        self.canvas.update()
        if not gap_pending(self.canvas.region):
            self._gap_timer.stop()
            self._sync_view()

    def _toggle_coverage(self, enabled):
        self.store.tracker.set_enabled(enabled)
        self.store.dirty = True
        self._sync_coverage()
        self.save_timer.start(2000)

    def _flush(self):
        try:
            self.store.flush()
        except OSError:
            logging.exception("保存扫图存档失败")
            self.save_timer.start(2000)

    def _select_public_region(self, region):
        if not self.canvas.public:
            return
        index = self.region_box.findData(region)
        if index < 1:
            index = self.region_box.findData(self.canvas.region)
        if index < 1:
            return
        self.region_box.blockSignals(True)
        self.region_box.setCurrentIndex(index)
        self.region_box.blockSignals(False)
        if self.canvas.region != self.region_box.currentData():
            self.canvas.region = self.region_box.currentData()
            self.canvas.center, self.canvas.zoom = (4096., 4096.), ZOOM_DEFAULT
        self.canvas.follow = False
        self.canvas._cache_key = None
        self.canvas.update()
        self._sync_view()
        self._refresh_results()

    def _region_changed(self, _):
        self._turned = self._looked = None  # 他自己选的
        self._region_notice = ("", 0.)
        if self._preview is not None:
            return
        self.draw_route.setChecked(False)
        self.canvas.selected_point = None
        if self.canvas.public:
            self._select_public_region(self.region_box.currentData())
            return
        self.store.tracker.break_segment()
        region = self.region_box.currentData()
        self.service.set_region(region)
        if region is None:
            self.canvas.on_frame()
        if region:
            self.canvas.region = region
            self.canvas._cache_key = None
            self.canvas.update()
        self._sync_view()
        self._refresh_results()

    def _sync_special(self):
        if self._map_disposed:
            return
        alerts = getattr(self.service, "special_alerts", None)
        guide = getattr(main_window(self), "_kibo_guide", None)
        banner = alerts.view() if isinstance(alerts, SpecialAlerts) and not (guide and guide.isVisible()) else None
        if banner and banner.review is None:
            banner = None
        # 立体图沿用原短提示，拖图或落笔期间不改变画布几何。未查看的提醒保留。
        if not self.canvas._stroke and self.canvas._drag is None:
            self.special_notice.present(self, None if self.relief_button.isChecked() or self._preview else banner)
        for page in getattr(main_window(self), "_pages", {}).values():
            notice = getattr(page, "special_notice", None)
            if page is not self and isinstance(notice, SpecialNotice):
                notice.present(self, banner)

    def _tick(self):
        if self._map_disposed:
            return
        tracker = self.store.tracker
        version = tracker.version
        tracker.ensure_fresh_day()
        if (minute := int(time.time() // 60)) != getattr(self, "_egg_minute", None):          # 蛋巢还要等多久，写着的字跟着走
            self._egg_minute = minute
            self.egg_toggle.refresh()
            self.canvas.update()
        SpecialAlerts.attach(self.service)
        self.service.poll()
        self._sync_special()
        self.go_bar.look()
        version_marks = self.service.marks_version
        if getattr(self, "_marks_version", None) != version_marks:
            self._marks_version = version_marks
            self._refresh_marks()
            self.canvas.update()
        if self.web.server.http is not None:
            self.web.publish()
        tracker.flush_coverage()
        if self.layers_button.isChecked():
            key = (self.canvas.region, tracker.version if self.unscanned.isChecked() else None)
            if key != getattr(self, "_list_version", None):
                self._list_version = key
                self._refresh_results()
        self.store.answer_requests()
        if tracker.version != version:
            self.store.dirty = True
        if self.store.dirty and not self.save_timer.isActive():
            self.save_timer.start(2000)
        progress = self.service.route_snapshot(self.canvas.region)["progress"]
        if progress != getattr(self, "_progress", None) or self.canvas.region != self._view_region:
            self._progress = progress
            self.canvas.update()
            self._sync_view()
        if self._preview is not None:
            self._preview_location()
        status = self.service.loading or self.service.status or ""
        notice, until = self._region_notice
        if time.monotonic() < until:
            status = f"{notice} · {status}"
        self.status_label.set_message(f"{status} · {progress}" if progress else status)

    def _on_event(self, event, payload):
        if event == "auto_region":
            # 服务已放开与落点冲突的区域限制；同步选择框，避免再发送一次区域切换。
            self._turned = self._looked = None
            if isinstance(self._preview, tuple):
                self._preview = (*self._preview[:6], 0, *self._preview[7:])
            else:
                self.region_box.blockSignals(True)
                self.region_box.setCurrentIndex(0)
                self.region_box.blockSignals(False)
        elif event == "region_notice":
            self._region_notice = (payload, time.monotonic() + 5)
            self.store.tracker.break_segment()
        elif event == "sweep_fix":
            _, fix, mounted, mono = payload
            grid = self.store.tracker.grid(fix.region)
            version = grid.version
            self.store.tracker.record(fix.region, fix.x, fix.y, mono=mono, mounted=mounted)
            self.store.dirty |= grid.version != version
        elif event == "sweep_break":
            self.store.tracker.break_segment()
        elif event == "frame":
            if (self._track is not None or self._daily is not None) and self.isVisible():
                self._preview_location()
            self.canvas.on_frame(self.beside)
        elif event == "maps":
            self.canvas._cache_key = None
            self.canvas.update()
        elif event == "special_kibo_record":
            mark = payload
            self.book.add(mark["region"], mark["x"], mark["y"], None, source_of(mark),
                          note=mark.get("source", "小地图图标推算"), accuracy_m=mark.get("radius"),
                          mark_id=mark.get("id"), snap=mark.get("snap"))
            return True  # 写入完成，或同一编号已在记录簿
        elif event == "special_kibo":
            self.canvas.update()
