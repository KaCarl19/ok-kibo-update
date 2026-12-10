"""ok 内置「大地图」页。复用 apmap 的定位线程与渲染函数，只读截屏。

显示定位、路线进度和特殊奇波发现位置。
"""

from __future__ import annotations

import logging
import math
import time
from functools import cache
from src.kibo.susu import MAP_FILE, icon_file, load
from src.kibo.sweep_store import region_index
from PySide6.QtWidgets import QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout, QToolTip
from html import escape

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QMenu, QMessageBox, QSizePolicy, QWidget
from ok.ui.qt.kit import Button, Card, ComboBox, Dialog, FlowLayout, Label, Switch, show_toast
from ok import Icon
from ok.ui.qt.widget.CustomTab import CustomTab

from src.kibo.map_service import NOTICE_SECONDS, MapService
from src.kibo.live_web import LiveWeb

# 副屏/手机网页地图留到后续版本（主人 2026-12-10：1.0 不带）。代码保留，改成 True 即恢复入口。
PHONE_MAP_ENABLED = False
from src.kibo.kibo_marks import recent_mark
from datetime import datetime
from src.kibo.records import BEIJING, RecordBook
from src.kibo.sweep_store import SweepStore
from src.ui.mascot import RouteStatePill
from bsm.explore import DEFAULT_SCAN_METERS

# 与 planner 的 0.8 地面覆盖系数一致，给地形高度差留出余量。
GROUND_RADIUS_METERS = DEFAULT_SCAN_METERS * .8

ZOOM_MIN, ZOOM_MAX, ZOOM_DEFAULT = 1 / 16, 2.0, 0.5
BACKGROUND = QColor("#0A0F22")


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


@cache
def terrain_pixmap(region):
    from src.kibo.terrain import overlay
    image = overlay(region)
    return pil_to_pixmap(image) if image is not None else None


class MapCanvas(QWidget):
    def __init__(self, service: MapService, auto_region=lambda: True):
        super().__init__()
        self.service = service
        self.auto_region = auto_region
        self.region: str | None = None
        self.center = (4096.0, 4096.0)
        self.zoom = ZOOM_DEFAULT
        self.terrain_visible = False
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

    # ---- 数据 ----
    def on_frame(self):
        fix = self.service.state()
        if not fix.fix:
            self.update()
            return
        if self.follow and self.auto_region() and self.region != fix.region:
            self.region = fix.region
            self._cache_key = None
        if self.follow and self.region == fix.region:
            self.center = (float(fix.x), float(fix.y))
        self.update()

    def ensure_region(self):
        if self.auto_region() and self.region not in self.service.maps and self.service.maps:
            self.region = next(iter(self.service.maps))
            self._cache_key = None

    # ---- 绘制 ----
    def _base(self):
        data = self.service.maps.get(self.region)
        if data is None:
            return None
        cx, cy = self.center
        key = (self.region, round(cx * self.zoom), round(cy * self.zoom), self.zoom, self.width(), self.height())
        key += (self.show_spawn,)
        if key != self._cache_key:
            from bsm.sweep import spawn_mask
            spawn = spawn_mask(self.region, region_index(self.data, self.region)) if self.show_spawn and self.data else None
            result = _render().viewport_image(data, self.center, self.zoom, self.width(), self.height(),
                                              region=self.region, spawn=spawn, spawn_cache=self.spawn_cache, region_layers=(True, True, True))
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
            painter = QPainter(pix)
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
            painter.end()
            self._markers[key] = pix
        return self._markers[key]

    def _draw_points(self, painter):
        if self.data is None:
            return
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.setRenderHint(QPainter.Antialiasing)
        visible = self.data.visible(self.region, self.center, self.zoom, self.width(), self.height(),
                                       self.enabled)
        selected = self.selected_point
        if selected and selected.region == self.region and self.data.filter_key(selected) in self.enabled:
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
        return QPointF(*_render().screen_point(x, y, self.center, self.zoom, self.width(), self.height()))

    def paintEvent(self, _):
        painter = QPainter(self)
        painter.fillRect(self.rect(), BACKGROUND)
        self._hits.clear()
        self.ensure_region()
        base = self._base()
        if base is None:
            painter.setPen(QColor("#C9D3E0"))
            painter.drawText(self.rect(), Qt.AlignCenter, self.service.loading or self.service.status or "")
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
        areas = self.service.no_go(self.region)
        for area in areas:
            painter.save()
            color = QColor(220, 42, 52, 72)
            width = 2*area["margin_m"]*self.zoom/_render().METERS_PER_PIXEL[self.region]
            pen = QPen(color)
            pen.setWidthF(width)
            pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(color)
            painter.drawPolygon(QPolygonF([self._screen(*q) for q in area["polygon"]]))
            painter.restore()
        self._draw_points(painter)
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
        painter.setFont(QFont("Microsoft YaHei UI", 15, QFont.Bold))
        for mark in self.service.kibo_marks.marks(self.region):
            pos = self._screen(mark["x"], mark["y"])
            painter.setPen(QColor(195, 130, 255, 155 if mark["edge"] else 255))
            radius = mark.get("radius", 55 if mark["edge"] else 8) / _render().METERS_PER_PIXEL[self.region] * self.zoom
            painter.setBrush(QColor(175, 100, 240, 32))
            painter.drawEllipse(pos, radius, radius)
            painter.drawText(QRectF(pos.x()-14, pos.y()-14, 28, 28), Qt.AlignCenter,
                             "☆" if mark["edge"] else "★")
        if time.time() - self.service.special_kibo_at < NOTICE_SECONDS:
            painter.setFont(QFont("Microsoft YaHei UI", 14, QFont.Bold))
            box = QRectF(self.width() / 2 - 140, 16, 280, 40)
            painter.fillRect(box, QColor(120, 60, 200, 220))
            painter.setPen(QColor("white"))
            painter.drawText(box, Qt.AlignCenter, "✨ 附近有特殊奇波")

        if areas:
            painter.setFont(QFont("Microsoft YaHei UI", 10))
            painter.setPen(QColor("#ff9297"))
            painter.drawText(12, self.height()-12, "禁飞区（城区，强制下坐骑）")

    # ---- 交互 ----
    def wheelEvent(self, event):
        dy = event.angleDelta().y()
        if not dy:
            event.ignore()
            return
        factor = 1.25 ** (dy / 120)
        self.zoom = min(ZOOM_MAX, max(ZOOM_MIN, self.zoom * factor))
        self.update()

    def mousePressEvent(self, event):
        if event.button() in (Qt.LeftButton, Qt.RightButton) and self.region:
            candidates = []
            for mark in self.service.kibo_marks.marks(self.region):
                delta = self._screen(mark["x"], mark["y"]) - event.position()
                distance = math.hypot(delta.x(), delta.y())
                if distance <= 14:
                    candidates.append((distance, mark))
            if candidates:
                _, mark = min(candidates, key=lambda item: item[0])
                menu = QMenu(self)
                seen = datetime.fromtimestamp(mark["first"], BEIJING).strftime("%m-%d %H:%M")
                menu.addAction(f"发现于 {seen}（北京时间）").setEnabled(False)
                menu.addAction(f"{mark.get('source', '小地图')} · 约 {mark.get('radius', 55 if mark['edge'] else 8):.0f} 米").setEnabled(False)
                action = menu.addAction("删除这个特殊奇波标点")
                if (menu.exec(event.globalPosition().toPoint()) == action and
                        QMessageBox.question(self, "删除标点", "删除这个标点？今天这个位置附近不会再记录") == QMessageBox.Yes):
                    self.service.kibo_marks.delete(mark["id"])
                    self.update()
                return
        if event.button() == Qt.LeftButton:
            self._drag = (event.position(), self.center)

    def mouseMoveEvent(self, event):
        if self._drag is not None:
            start, center = self._drag
            delta = event.position() - start
            self.center = (center[0] - delta.x() / self.zoom, center[1] - delta.y() / self.zoom)
            self.follow = False
            self.update()

    def mouseReleaseEvent(self, event):
        if self._drag and (event.position() - self._drag[0]).manhattanLength() < 5:
            for pos, radius, p in reversed(self._hits):
                if (pos - event.position()).manhattanLength() <= radius * 1.3:
                    detail = f"{p.name} · {self.categories[p.category].name} · ({p.x:.0f}, {p.y:.0f})"
                    QToolTip.showText(event.globalPosition().toPoint(), escape(detail + (" · " + p.prereq if p.prereq else "")), self)
                    break
        self._drag = None

    def mouseDoubleClickEvent(self, _):
        self.recenter()

    def recenter(self):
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


ROUTE_LEGEND = "图例　橙色虚线 翻山航段　↑ 提前爬升　×1–3 受阻等级　! 被困　↗ 传送脱困"
TERRAIN_LEGEND = "地形仅供参考 · 暖色越深地势越高 · 棕线 层界 · 紫色 岩石或建筑"


class MapTab(CustomTab):
    start_requested = Signal()  # 跑图任务（其他线程）要求开启定位：排队到界面线程执行

    def __init__(self):
        super().__init__()
        self.icon = Icon.GLOBE if hasattr(Icon, "GLOBE") else Icon.APPLICATION
        self.service = MapService.instance()
        self.book = RecordBook()

        bar = Card(look="inset")
        toolbar = QVBoxLayout(bar)
        toolbar.setContentsMargins(12, 12, 12, 12)
        toolbar.setSpacing(8)
        view_row = QHBoxLayout()
        view_row.setSpacing(12)
        view_groups = FlowLayout(spacing=12)
        view_row.addLayout(view_groups, 1)
        self.task_pill = RouteStatePill(self)
        view_row.addWidget(self.task_pill, 0, Qt.AlignVCenter)
        toolbar.addLayout(view_row)
        self.region_box = ComboBox()
        self.region_box.setMinimumWidth(104)
        self.follow_button = Button("回到我的位置")
        view_groups.addWidget(_toolbar_group(Label("区域"), self.region_box, self.follow_button))
        self.terrain_switch = Switch(False)
        self.terrain_switch.setAccessibleName("地形图层")
        self.terrain_switch.toggled.connect(self._toggle_terrain)
        self.layers_button = Button("素素图层")
        self.layers_button.setCheckable(True)
        view_groups.addWidget(_toolbar_group(Label("地形图层"), self.terrain_switch, self.layers_button))
        self.web_button = Switch()
        self.web_button.setAccessibleName("副屏/手机地图")
        self.qr_button = Button("二维码")
        self.qr_button.setEnabled(False)
        share = _toolbar_group(Label("副屏/手机地图"), self.web_button, self.qr_button)
        view_groups.addWidget(share)
        share.setVisible(PHONE_MAP_ENABLED)

        self.status_label = _ElidedLine("未启动", "secondary")
        toolbar.addWidget(self.status_label)
        divider = QFrame()
        divider.setObjectName("navSeparator")
        divider.setFixedHeight(1)
        toolbar.addWidget(divider)
        records = FlowLayout(spacing=12)
        toolbar.addLayout(records)
        self.canvas = MapCanvas(self.service, lambda: self.region_box.currentData() is None)
        self.store = SweepStore.shared()
        sweep = Switch(self.store.tracker.enabled)
        sweep.setAccessibleName("记录跑图覆盖")
        sweep.toggled.connect(self._toggle_coverage)
        self.summary = Button("今日特殊奇波 0 只")
        self.summary.clicked.connect(self._next_mark)
        records.addWidget(self.summary)
        records.addWidget(_toolbar_group(Label("记录跑图覆盖"), sweep))
        restore = Button("恢复今日已删标点")
        restore.clicked.connect(self.service.kibo_marks.restore_deleted)
        clear = Button("清空今日跑图覆盖", variant="danger")
        clear.clicked.connect(self._clear_coverage)
        records.addWidget(_toolbar_group(restore, clear))
        self.add_widget(bar)
        self.store.tracker.foot_radius = self.store.tracker.mount_radius = GROUND_RADIUS_METERS
        self.save_timer = QTimer(self)
        self.save_timer.setSingleShot(True)
        self.save_timer.timeout.connect(self._flush)
        QApplication.instance().aboutToQuit.connect(self._flush)
        body = QWidget()
        layout = QHBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        map_column = QVBoxLayout()
        map_column.setSpacing(8)
        map_column.addWidget(self.canvas, 1)
        self.legend = _ElidedLine(ROUTE_LEGEND, "caption")
        map_column.addWidget(self.legend)
        layout.addLayout(map_column, 1)
        self.layers = Card(look="inset")
        self.layers.setFixedWidth(246)
        panel = QVBoxLayout(self.layers)
        panel.addWidget(Label("素素地图 · lsxy.susudesu.com"))
        self.filters = QListWidget()
        for key, cat in self.canvas.categories.items():
            item = QListWidgetItem(cat.name, self.filters)
            item.setData(Qt.UserRole, key)
            item.setCheckState(Qt.Checked if cat.default_on else Qt.Unchecked)
        self.filters.itemChanged.connect(self._category_changed)
        panel.addWidget(self.filters)
        spawn = Button("显示奇波刷新区")
        spawn.setCheckable(True)
        spawn.toggled.connect(self._spawn_changed)
        panel.addWidget(spawn)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索本区域名称或类别")
        panel.addWidget(self.search)
        self.unscanned = Button("仅看今日未扫点")
        self.unscanned.setCheckable(True)
        panel.addWidget(self.unscanned)
        self.results = QListWidget()
        panel.addWidget(self.results)
        self.search.textChanged.connect(self._refresh_results)
        self.unscanned.toggled.connect(self._refresh_results)
        self.more_results = Button("显示更多")
        self.more_results.clicked.connect(self._more_results)
        panel.addWidget(self.more_results)
        self.results.itemClicked.connect(self._jump)
        layout.addWidget(self.layers)
        self.layers.hide()
        self.layers_button.toggled.connect(self.layers.setVisible)
        self.layers_button.toggled.connect(self._refresh_results)
        self.add_widget(body, 1)
        self.vBoxLayout.setSpacing(12)
        self.vBoxLayout.setAlignment(Qt.Alignment())

        from_region = self.region_box.currentIndexChanged
        from_region.connect(self._region_changed)
        self.follow_button.clicked.connect(self._follow_player)
        self.service.listeners.append(self._on_event)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.start_requested.connect(self._ensure_running)
        MapService.ui_start = self.start_requested.emit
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
        self.results.clear()
        data, region = self.canvas.data, self.canvas.region
        self.more_results.hide()
        if not data or not region or not self.layers_button.isChecked():
            return
        unseen = None
        if self.unscanned.isChecked():
            stats = self.store.tracker.stats(region, region_index(data, region).points)
            unseen = {p.id for p in stats["uncovered"]}
        self._matching = iter(p for p in data.search(self.search.text())
                              if p.region == region and (unseen is None or p.sid in unseen))
        self._more_results()

    def _more_results(self):
        from itertools import islice
        rows = list(islice(self._matching, 100))
        self.more_results.setVisible(len(rows) == 100)
        for p in rows:
            item = QListWidgetItem(f"{p.name} · {p.x:.0f}, {p.y:.0f}", self.results)
            item.setData(Qt.UserRole, p)

    def _jump(self, item):
        p = item.data(Qt.UserRole)
        for i in range(self.filters.count()):
            category = self.filters.item(i)
            if category.data(Qt.UserRole) == p.category:
                category.setCheckState(Qt.Checked)
                break
        self.canvas.follow = False
        self.canvas.selected_point = p
        self.canvas.center = (p.x, p.y)
        self.canvas.zoom = max(1., self.canvas.zoom)
        self.canvas.update()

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
        import json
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
        self.web_settings.write_text(json.dumps(dict(enabled=enabled, port=self.web_port)), "utf-8")

    @property
    def name(self):
        return "大地图"

    def showEvent(self, event):
        super().showEvent(event)
        self._ensure_running()

    def _ensure_running(self):
        """开定位并开始取事件；没打开过大地图页时由跑图任务通过 start_requested 调用。"""
        if self.service.worker is None:
            try:
                self.service.start()
            except Exception as error:
                self.logger.error(f"大地图启动失败: {error}")
                self.status_label.set_message(f"启动失败：{error}")
                return
        if self.region_box.count() == 0:
            self._fill_regions()
        # 切走后仍继续取事件：跑图任务和特殊奇波记录都靠它。
        if not self.timer.isActive():
            self._sync_coverage()
            self.timer.start(100)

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
        self.canvas.region = self.region_box.currentData()
        self.canvas.recenter()

    def _next_mark(self):
        marks = self.service.kibo_marks.marks()
        if marks:
            index = getattr(self, "_mark_index", 0) % len(marks)
            mark = marks[index]
            self._mark_index = index + 1
            self.canvas.follow = False
            self.canvas.region = mark["region"]
            self.canvas.center = mark["x"], mark["y"]
            self.canvas.update()

    def _clear_coverage(self):
        if QMessageBox.question(self, "清空覆盖", "清空所有区域今日跑图覆盖？",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            from bsm.mapdata import REGIONS
            for region in REGIONS:
                self.store.tracker.clear(region)
            self.store.dirty = True
            self._flush()

    def _toggle_terrain(self, enabled):
        self.canvas.terrain_visible = enabled
        self.legend.set_message(f"{ROUTE_LEGEND}　|　{TERRAIN_LEGEND}" if enabled else ROUTE_LEGEND)
        self.canvas.update()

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

    def _region_changed(self, _):
        self.store.tracker.break_segment()
        region = self.region_box.currentData()
        self.service.set_region(region)
        if region is None:
            self.canvas.on_frame()
        if region:
            self.canvas.region = region
            self.canvas._cache_key = None
            self.canvas.update()

    def _tick(self):
        tracker = self.store.tracker
        version = tracker.version
        tracker.ensure_fresh_day()
        self.service.poll()
        version_marks = self.service.marks_version
        if getattr(self, "_marks_version", None) != version_marks:
            self._marks_version = version_marks
            # 只靠小地图边缘推算的「疑似」经主人实地核对 7/7 都不对，不再在按钮上提，免得误会成漏显示。
            self.summary.setText(f"今日特殊奇波 {len(self.service.kibo_marks.marks())} 只")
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
        if progress != getattr(self, "_progress", None):
            self._progress = progress
            self.canvas.update()
        status = self.service.loading or self.service.status or ""
        self.status_label.set_message(f"{status} · {progress}" if progress else status)

    def _on_event(self, event, payload):
        if event == "auto_region":
            # 服务已放开与落点冲突的区域限制；同步选择框，避免再发送一次区域切换。
            self.region_box.blockSignals(True)
            self.region_box.setCurrentIndex(0)
            self.region_box.blockSignals(False)
        elif event == "sweep_fix":
            _, fix, mounted, mono = payload
            grid = self.store.tracker.grid(fix.region)
            version = grid.version
            self.store.tracker.record(fix.region, fix.x, fix.y, mono=mono, mounted=mounted)
            self.store.dirty |= grid.version != version
        elif event == "sweep_break":
            self.store.tracker.break_segment()
        elif event == "frame":
            self.canvas.on_frame()
        elif event == "maps":
            self.canvas._cache_key = None
            self.canvas.update()
        elif event == "special_kibo":
            state = self.service.state()
            mark = recent_mark(state, self.service.kibo_marks)
            if mark:
                self.book.add(state.region, mark["x"], mark["y"], None, "map_minimap",
                              note=mark.get("source", "小地图图标推算"), accuracy_m=mark.get("radius"))
            self.canvas.update()
