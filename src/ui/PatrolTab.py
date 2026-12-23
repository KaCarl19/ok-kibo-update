"""奇波寻踪。只读预检在后台线程完成，所有控件只在界面线程更新。"""
from collections.abc import Callable
from functools import lru_cache
from math import dist, floor
from pathlib import Path
from threading import Event

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, Qt, QThread, Signal
from PySide6.QtGui import (QColor, QFont, QKeySequence, QLinearGradient, QPainter, QPainterPath,
                           QPaintEvent, QPen, QPixmap, QPolygonF, QShortcut)
from PySide6.QtWidgets import (QApplication, QBoxLayout, QComboBox, QDialog, QGridLayout, QHBoxLayout, QInputDialog, QLabel,
                               QLineEdit, QListWidget, QMessageBox, QPushButton, QSizePolicy,
                               QVBoxLayout, QWidget)
from ok import Icon
from ok.ui.qt.kit.theme import theme
from ok.ui.qt.widget.CustomTab import CustomTab

from src.kibo.mesh_sketch import Sketch, drafts, from_screen
from src.kibo.patrol import DATA, REGIONS, VERSION, Hold, Library, pilots, preflight, require, title
from src.ui.floating import main_window


@lru_cache(maxsize=96)
def tile(region, east, south):
    from apmap.bsm.mapdata import tile_file
    root = Path(__file__).resolve().parents[2] / "apmap" / "maps" / "tiles"
    return QPixmap(str(tile_file(root / region / f"{east-16}_{south-16}.png")))


class Preview(QWidget):
    changed = Signal()

    def __init__(self, region=None, points=()):
        super().__init__()
        self.setMinimumSize(250, 184)
        self.route = None
        self.focus_point = None
        self.region = region
        self.points = list(points)
        self.drag_origin = None
        self.center = (4096., 4096.)
        self.zoom = .5
        if points:
            self.center, self.zoom = self.fit(points, 740, 410)

    @staticmethod
    def fit(points, width, height):
        east, south = zip(*points)
        zoom = min(2., (width-82)/max(1., max(east)-min(east)), (height-64)/max(1., max(south)-min(south)))
        return ((max(east)+min(east))/2, (max(south)+min(south))/2), zoom

    def location(self, pos):
        return from_screen(pos.x(), pos.y(), self.center, self.zoom, self.width(), self.height())

    def pan(self, old, new):
        self.center = tuple(max(0., min(8191., value+before-after)) for value, before, after in zip(self.center, old, new))
        self.update()

    def wheelEvent(self, event):
        if not self.region:
            return super().wheelEvent(event)
        before = self.location(event.position())
        self.zoom = max(.25, min(5., self.zoom*1.25**(event.angleDelta().y()/120)))
        self.pan(before, self.location(event.position()))

    def mousePressEvent(self, event):
        if self.region and event.button() == Qt.LeftButton:
            self.drag_origin = event.position(), self.location(event.position())
        elif self.region and event.button() == Qt.RightButton and self.points:
            self.points.pop()
            self.changed.emit()
            self.update()

    def mouseMoveEvent(self, event):
        if self.drag_origin and event.buttons() & Qt.LeftButton:
            start, point = self.drag_origin
            if start is None or (event.position()-start).manhattanLength() > 4:
                self.drag_origin = None, point
                self.pan(point, self.location(event.position()))

    def mouseReleaseEvent(self, event):
        if self.drag_origin and event.button() == Qt.LeftButton:
            start, point = self.drag_origin
            self.drag_origin = None
            if (start is not None and (event.position()-start).manhattanLength() <= 4
                    and all(0 <= value < 8192 for value in point) and len(self.points) < 4096
                    and (not self.points or dist(point, self.points[-1]) > 1e-5)):
                self.points.append(point)
                self.changed.emit()
                self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            self._paint_preview(painter)

    def _paint_preview(self, painter):
        painter.fillRect(self.rect(), QColor("#162634"))
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        kind = getattr(self.route, "preview_kind", None)
        short = (not self.region and self.focus_point and kind in ("field-preview", "sample-preview", "air-preview")
                 and len(self.route.points) == 3)
        if self.region:
            points, region, center, zoom = self.points, self.region, self.center, self.zoom
        elif self.focus_point:
            region, east, south = self.focus_point
            points = self.route.points if self.route else ()
            center, zoom = (east, south), max(.25, min(1., self.width()/800, self.height()/640))
            if short or kind in ("target-preview", "egg-preview", "gather-preview"):
                center, zoom = self.fit((*points, (east, south)), self.width(), self.height())
        elif self.route is None:
            painter.setPen(QColor("#d2e7ec"))
            painter.drawText(self.rect(), Qt.AlignCenter, "选择区域，点击「新建路线」开始画线")
            return
        else:
            points, region = self.route.points, self.route.region
            center, zoom = self.fit(points, self.width(), self.height())
        origin = (center[0]-self.width()/zoom/2, center[1]-self.height()/zoom/2)

        def screen(point):
            return QPointF((point[0]-origin[0])*zoom, (point[1]-origin[1])*zoom)

        if zoom >= .25:
            for col in range(max(0, floor(origin[0]/256)), min(32, floor((origin[0]+self.width()/zoom)/256)+1)):
                for row in range(max(0, floor(origin[1]/256)), min(32, floor((origin[1]+self.height()/zoom)/256)+1)):
                    image = tile(region, col, row)
                    if not image.isNull():
                        corner = screen((col*256, row*256))
                        painter.drawPixmap(QRectF(corner.x(), corner.y(), 256*zoom+.5, 256*zoom+.5), image, QRectF(image.rect()))
        painter.fillRect(self.rect(), QColor(9, 24, 37, 85))
        if self.focus_point:
            painter.setBrush(QColor(246, 93, 154, 90))
            painter.setPen(QPen(QColor("#ff8ebd"), 3))
            painter.drawEllipse(screen(self.focus_point[1:]), 15, 15)
        if not points:
            return
        line = QPolygonF([screen(point) for point in points])
        for color, width in (("#112d3b", 7), ("#64f0d7", 3)):
            painter.setPen(QPen(QColor(color), width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.drawPolyline(line)
        markers = [(points[0], "起", "#77f1ca")]
        if self.region:
            painter.setBrush(QColor("white"))
            for point in points[1:-1]:
                painter.drawEllipse(screen(point), 4, 4)
        else:
            markers.extend((point, str(index), "#ffffff") for index, point in enumerate(self.route.stops, 1)
                           if point != points[-1])
        if short:
            from src.ui.ReliefView import draw_walk_stops
            draw_walk_stops(painter, self.rect(), screen(points[0]).toTuple(), screen(points[1]).toTuple())
            return
        elif len(points) > 1:
            markers.append((points[-1], "终", "#ffd075"))
        for point, text, color in markers:
            center = screen(point)
            if not self.rect().adjusted(-12, -12, 12, 12).contains(center.toPoint()):
                continue
            painter.setPen(QPen(QColor("#143445"), 2))
            painter.setBrush(QColor(color))
            painter.drawEllipse(center, 12, 12)
            painter.drawText(QRectF(center.x()-12, center.y()-12, 24, 24), Qt.AlignCenter, text)


class CheckThread(QThread):
    progress = Signal(int, str, str)
    outcome = Signal(str)

    def __init__(self, folder, batch):
        super().__init__(QApplication.instance())
        self.folder, self.batch = folder, batch
        self.cancel = Event()
        QApplication.instance().aboutToQuit.connect(self.shutdown)

    def shutdown(self):
        from src.ui.worker_exit import stop_worker
        stop_worker(self)

    def run(self):
        try:
            preflight(self.folder, self.batch, self.cancel.is_set,
                      lambda index, route, message: self.progress.emit(index, route.name, message))
            self.outcome.emit("已停止" if self.cancel.is_set() else "预检完成")
        except (Hold, ValueError) as error:
            self.outcome.emit("已停止" if self.cancel.is_set() else f"预检中止 · {error}")
        except Exception:
            self.outcome.emit("预检中止 · 请检查本机地图和三维数据是否完整")


def layout_row(parent, *items):
    layout = QHBoxLayout()
    layout.setSpacing(7)
    for widget in items:
        layout.addWidget(widget)
    parent.addLayout(layout)
    return layout


def _show_route_task(window: object | None, executor: object | None) -> bool:
    """Open the registered route-task settings through ok's real main-window API."""
    if window is None or executor is None:
        return False
    try:
        getter = getattr(executor, "get_task_by_class_name", None)
        task = getter("KiboRouteTask") if callable(getter) else None
        show_task = getattr(window, "show_task", None)
        return show_task(task) is True if task is not None and callable(show_task) else False
    except (AttributeError, RuntimeError, TypeError, ValueError, OSError):
        return False


class RouteEditor(QDialog):
    def __init__(self, parent, region, route=None):
        super().__init__(parent)
        self.library = parent.library
        self.key = route.key if route and not route.area else None
        self.setWindowTitle(f"{REGIONS[region]} · 手绘路线")
        self.resize(820, 560)
        layout = QVBoxLayout(self)
        self.name = QLineEdit(route.name if route else "")
        if route and route.area:
            self.name.setText(f"{route.name} 副本")
            layout.addWidget(QLabel("仅复制航点。手绘副本需重新做电脑里检查，不继承示例的扫描目标和模拟结果。"))
        self.name.setPlaceholderText("路线名称")
        self.name.setMaxLength(36)
        layout_row(layout, self.name, QLabel("左键添加航点，右键撤销，拖动平移，滚轮缩放"))
        self.canvas = Preview(region, route.points if route else ())
        layout.addWidget(self.canvas, 1)
        self.details = QLabel()
        save = QPushButton("保存并更新引用方案" if self.key else "保存路线")
        save.clicked.connect(self.save)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        layout_row(layout, self.details, cancel, save).setStretch(0, 1)
        self.canvas.changed.connect(self.update_count)
        self.update_count()

    def update_count(self):
        self.details.setText(f"{len(self.canvas.points)} / 4096 个航点")

    def save(self):
        try:
            sketch = Sketch(self.canvas.region, 0, tuple(self.canvas.points))
            self.key = self.library.save_route(self.name.text(), sketch, self.key).key
        except Hold as exc:
            self.details.setText(str(exc))
        except OSError:
            self.details.setText("无法写入路线库，请检查权限和剩余空间。")
        else:
            self.accept()


class _ModeCard(QPushButton):
    """保留按钮的键盘、辅助功能和点击行为，整块都是入口。"""

    def __init__(self, title: str, caption: str, symbol: str, color: str, tip: str) -> None:
        super().__init__(title)
        self.caption = caption
        self.symbol = symbol
        self.accent = QColor(color)
        self.setAccessibleName(title)
        self.setAccessibleDescription(tip)
        self.setToolTip(tip)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setFixedHeight(72)
        self.setAttribute(Qt.WA_Hover)

    def _draw_symbol(self, p: QPainter, ink: QColor) -> None:
        p.setPen(QPen(ink, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        if self.symbol == "daily":
            p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in (
                (11, 2), (14, 10), (21, 13), (14, 16), (11, 23), (8, 16), (1, 13), (8, 10))]))
            p.drawLine(19, 2, 19, 7)
            p.drawLine(17, 4, 22, 4)
        elif self.symbol == "group":
            p.drawEllipse(QPointF(12, 12), 8, 8)
            p.drawEllipse(QPointF(12, 12), 3, 3)
            for _ in range(4):
                p.drawLine(12, 1, 12, 5)
                p.translate(12, 12)
                p.rotate(90)
                p.translate(-12, -12)
        elif self.symbol == "egg":
            outline = QPainterPath(QPointF(12, 2))
            outline.cubicTo(4, 2, -2, 22, 12, 22)
            outline.cubicTo(26, 22, 20, 2, 12, 2)
            p.drawPath(outline)
            p.drawEllipse(QPointF(10, 10), 1.6, 1.6)
            p.drawEllipse(QPointF(15, 15), 1, 1)
            p.drawPoint(9, 17)
        else:
            p.drawEllipse(QPointF(5, 5), 2.5, 2.5)
            p.drawEllipse(QPointF(19, 19), 2.5, 2.5)
            path = QPainterPath(QPointF(8, 5))
            path.lineTo(17, 5)
            path.cubicTo(22, 5, 22, 12, 17, 12)
            path.lineTo(7, 12)
            path.cubicTo(2, 12, 2, 19, 7, 19)
            path.lineTo(16, 19)
            p.drawPath(path)

    def paintEvent(self, event: QPaintEvent) -> None:
        selected = self.property("primary") is True
        dark = theme.is_dark()
        accent = self.accent.lighter(175) if dark else self.accent
        hover = self.underMouse() and self.isEnabled()
        bounds = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        narrow = self.width() < 200
        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing)
            if not self.isEnabled():
                p.setOpacity(.55)
            if selected:
                fade = QLinearGradient(bounds.topLeft(), bounds.bottomRight())
                fade.setColorAt(0, self.accent.darker(115))
                fade.setColorAt(1, self.accent.lighter(108))
                p.setBrush(fade)
                p.setPen(Qt.NoPen)
            else:
                p.setBrush(theme.color("control_hover" if hover else "surface"))
                p.setPen(QPen(accent if hover else theme.color("border"), 1))
            p.drawRoundedRect(bounds, 11, 11)
            if selected:
                # 沿卡片右侧绘制等高线，不占用文字布局。
                clip = QPainterPath()
                clip.addRoundedRect(bounds, 11, 11)
                p.setClipPath(clip)
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(QColor(255, 255, 255, 28), 1.2))
                for r in range(12, 86, 9):
                    p.drawEllipse(QPointF(self.width()+6, self.height()+9), r, r*.77)
            if (self.hasFocus() and self.window().testAttribute(Qt.WA_KeyboardFocusChange)) or self.isDown():
                p.setPen(QPen(QColor("white") if selected else accent, 2))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(bounds.adjusted(3, 3, -3, -3), 8, 8)
            ink = QColor("white") if selected else accent
            tint = QColor(ink)
            tint.setAlpha(38 if selected or dark else 23)
            size, pad = (32, 10) if narrow else (40, 15)
            y = (self.height() - size) / 2
            p.setPen(Qt.NoPen)
            p.setBrush(tint)
            p.drawRoundedRect(QRectF(pad, y, size, size), 10, 10)
            p.save()
            p.translate(pad+6, y+6)
            p.scale((size-12)/24, (size-12)/24)
            self._draw_symbol(p, ink)
            p.restore()
            start = pad + size + (8 if narrow else 12)
            width = self.width() - start - 6
            middle = self.height()/2
            font = QFont(self.font())
            font.setPixelSize(15 if narrow else 16)
            font.setWeight(QFont.DemiBold)
            p.setFont(font)
            p.setPen(ink if selected else theme.color("text"))
            p.drawText(QRectF(start, middle-22, width, 23), Qt.AlignVCenter, self.text())
            font.setPixelSize(12 if narrow else 13)
            font.setWeight(QFont.Normal)
            p.setFont(font)
            p.setPen(QColor(255, 255, 255, 235) if selected else theme.color("text_secondary"))
            p.drawText(QRectF(start, middle+1, width, 21), Qt.AlignVCenter,
                       p.fontMetrics().elidedText(self.caption, Qt.ElideRight, width))


class PatrolTab(CustomTab):
    icon = getattr(Icon, "MAP", Icon.APPLICATION)

    @property
    def name(self):
        return "奇波寻踪"

    def __init__(self, data=DATA, terrain_root=None, standalone=False, session_project=None):
        super().__init__()
        self.folder = (Path(terrain_root) if terrain_root else Path(data) / "terrain_local") / VERSION
        self.session_project = session_project
        self.habitats = None
        self._active_survey = None
        self.eggs = None
        self.standalone = standalone
        self.worker = None
        self.samples = {}
        self.library = None
        self.vBoxLayout.setSpacing(12)
        self.vBoxLayout.setContentsMargins(18, 14, 18, 14)
        self.panel = QWidget()
        self.panel.setObjectName("patrol")
        self.panel.setStyleSheet("""
            #patrol QPushButton {padding: 6px 10px; border-radius: 6px; border: 1px solid rgba(123,145,160,100);}
            #patrol QPushButton:hover {background: rgba(31,157,150,32);}
            #patrol QPushButton[primary="true"] {background: #087e78; color: white; border: none; font-weight: 600;}
            #patrol QPushButton[primary="true"]:hover {background: #076660;}
            #patrol QPushButton:disabled {color: #89979e; background: rgba(130,143,150,24);}
            #patrol QListWidget {border: 1px solid rgba(123,145,160,85); border-radius: 8px; padding: 4px;}
            #patrol QListWidget::item {border-radius: 5px; padding: 7px;}
            #patrol QListWidget::item:selected {background: #d7efea; color: #07574f;}
            #patrol QComboBox {min-height: 28px; padding-left: 6px;}
        """)
        main = QVBoxLayout(self.panel)
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(10)
        self.add_widget(self.panel, 1)
        self.summary = QLabel("奇波寻踪")
        self.summary.setStyleSheet("font-size: 21px; font-weight: 600")
        self.summary.setTextFormat(Qt.PlainText)
        self.summary.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self.summary.setMinimumWidth(110)
        self.summary.setMaximumWidth(230)
        self.tag = QLabel()
        self.tag.setTextFormat(Qt.PlainText)
        self.tag.setWordWrap(True)
        self.tag.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.survey = _ModeCard("奇波栖息地", "双图 · 04:00 刷新", "daily", "#076e67",
                                "新芽山谷与弗利斯城邦的特殊奇波每天北京时间 04:00 刷新。可预检路线或查看今日标记。")
        self.cycle_page = _ModeCard("定点蹲守", "指定栖息地 · 10 分钟", "group", "#5454ac",
                                    "选定一个群落，按 10 分钟间隔演练两轮。不会自动攻击或投卡。")
        self.eggs_page = _ModeCard("捡蛋点", "蛋点预览 · 仅模拟", "egg", "#a04464",
                                   "查看两图蛋点、试算路线和演练拾蛋。不会实际拾取。")
        self.routes_page = _ModeCard("自定义路线", "自定义 · 仅检查", "route", "#326498",
                                     "手绘路线或将路线加入队列，按顺序预检。不会自动跑图。")
        self.tabs = (self.survey, self.cycle_page, self.eggs_page, self.routes_page)
        self._bind(self.survey, lambda: self.open_mode(False))
        self._bind(self.cycle_page, lambda: self.open_mode(True))
        self._bind(self.eggs_page, self.open_eggs)
        self._bind(self.routes_page, self.open_routes)
        self.find_button = self.button("查找栖息地   Ctrl+F", self._focus_search)
        self.find_button.setToolTip("定位到当前页面的搜索框")
        self.find_shortcut = QShortcut(QKeySequence.StandardKey.Find, self)
        self.find_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.find_shortcut.activated.connect(self._focus_search)
        self.jump_button = self.button("查看下方操作 ↓", self._jump_to_actions)
        self.jump_button.setToolTip("仅滚动到本页操作区，不启动任务")
        self.title_row = QHBoxLayout()
        self.title_row.addWidget(self.summary)
        self.title_row.addWidget(self.jump_button)
        self.header = QHBoxLayout()
        self.header.setSpacing(14)
        self.header.addLayout(self.title_row)
        self.header.addWidget(self.tag, 1)
        self.header.addWidget(self.find_button)
        main.addLayout(self.header)
        self.cards = QGridLayout()
        self.cards.setSpacing(9)
        self._card_columns = 0
        self._arrange_cards(4)
        main.addLayout(self.cards)
        self._highlight(self.routes_page)
        self.panel.installEventFilter(self)
        if not standalone:
            from src.ui.MapTab import SpecialNotice
            self.special_notice = SpecialNotice()
            main.addWidget(self.special_notice)
        self.editor = QWidget()
        body = QVBoxLayout(self.editor)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(10)
        main.addWidget(self.editor, 1)
        self.region = QComboBox()
        self.region.setToolTip("新建路线或保存地图草稿所用的区域")
        for key, name in REGIONS.items():
            self.region.addItem(name, key)
        self.routes = QListWidget()
        self.routes.setMinimumHeight(145)
        self.routes.setMinimumWidth(210)
        self.routes.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.routes.currentRowChanged.connect(self.select_route)
        self.preview = Preview()
        self.info = QLabel()
        self.info.setTextFormat(Qt.PlainText)
        self.info.setWordWrap(True)
        self.info.setMinimumHeight(26)
        self.edit = self.button("编辑路线", lambda: self.edit_route(self.preview.route))
        self.remove = self.button("删除", self.remove_route)
        self.add = self.button("加入队列", self.append_route, True)
        self.single = self.button("只检查这条", self.check_single)
        self.auto_run = self.button("打开自动跑图", self.open_auto_run, True)
        self.auto_run.setToolTip("打开自动跑图任务设置。这里只打开设置，不运行任务，也不会发送游戏输入。")
        self.auto_run.setAccessibleDescription("打开自动跑图设置，不启动任务")
        self.locate = self.button("查看立体地图", lambda: self.show_map(self.preview.route))
        self.locate.setVisible(not standalone)
        left = QVBoxLayout()
        actions = layout_row(left, self.region, self.button("新建路线", self.edit_route))
        self.save_draft_button = self.button("保存地图草稿", self.save_draft)
        self.save_draft_button.setVisible(not standalone)         # 单独开的窗口里没有大地图可画
        actions.addWidget(self.save_draft_button)
        left.addWidget(self.routes, 1)
        layout_row(left, self.edit, self.remove, self.add)
        right = QVBoxLayout()
        right.addWidget(self.preview, 1)
        self.route_actions = layout_row(right, self.info, self.locate, self.single, self.auto_run)
        self.route_actions.setStretch(0, 1)
        self.columns = columns = QHBoxLayout()
        columns.setSpacing(16)
        columns.addLayout(left, 2)
        columns.addLayout(right, 3)
        body.addLayout(columns, 3)
        self.plan = QComboBox()
        self.plan.setMinimumWidth(112)
        self.plan.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.plan.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.plan.currentTextChanged.connect(self.refresh_queue)
        self.queue = QListWidget()
        self.queue.setMinimumHeight(100)
        self.queue.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.queue.currentRowChanged.connect(self.select_item)
        self.total = QLabel()
        self.run_all = self.button("检查整个队列", self.check_all, True)
        self.plan_row = QHBoxLayout()
        plan_controls = QHBoxLayout()
        plan_controls.addWidget(QLabel("路线方案"))
        plan_controls.addWidget(self.plan, 1)
        plan_controls.addWidget(self.button("新方案", self.new_plan))
        plan_controls.addWidget(self.button("删除方案", self.remove_plan))
        self.plan_row.addLayout(plan_controls, 1)
        execution = QHBoxLayout()
        execution.addWidget(self.total)
        execution.addWidget(self.run_all)
        self.plan_row.addLayout(execution)
        body.addLayout(self.plan_row)
        body.addWidget(self.queue, 2)
        self.up = self.button("上移", lambda: self.reorder(-1))
        self.down = self.button("下移", lambda: self.reorder(1))
        self.drop = self.button("移出", lambda: self.reorder(0))
        self.queue_tip = QLabel("顺序自动保存，遇阻停止。")
        self.queue_tip.setWordWrap(True)
        layout_row(body, self.up, self.down, self.drop, self.queue_tip)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.setMinimumHeight(42)
        self.stop = self.button("停止检查", self.stop_check)
        self.stop.hide()
        layout_row(main, self.status, self.stop).setStretch(0, 1)
        try:
            self.library = Library(Path(data) / "patrol.json")
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
            self.editor.setEnabled(False)
            self.routes_page.setEnabled(False)
            self.tag.setText("路线库无法读取，可切换到其他模式。")
            self.status.setText("无法读取路线库，已保留原文件。请检查 user_data/patrol.json。")
            return
        try:
            from src.kibo import susu
            require((self.folder / "apc-network.json").is_file(), "无本机示例")
            self.samples = pilots(self.folder, susu.load())[2]
            self.status.setText("选择示例小段路线检查，或选择区域新建路线。队列按顺序逐条检查，不含路线间的移动。")
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError, OverflowError):
            self.status.setText("本机示例小段路线不可用。可先新建并保存路线，检查需要匹配版本的三维网格。")
        self.refresh_routes()
        self.plan.addItems(list(self.library.plans))
        if not self.standalone and (self.folder / "apc-network.json").is_file():
            self.open_survey()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "plan_row"):
            self.fit_width()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        # 滚动页按单行最小高度压缩长文案时，给换行留足空间，避免盖住地图。
        if event.type() in (QEvent.Resize, QEvent.LayoutRequest):
            labels = ()
            if watched is getattr(self, "panel", None):
                labels = (self.tag,)
            elif watched is getattr(self, "eggs", None):
                labels = (self.eggs.summary, self.eggs.detail)
            for label in labels:
                height = label.heightForWidth(label.width())
                if height > 0 and height != label.minimumHeight():
                    label.setMinimumHeight(height)
        return super().eventFilter(watched, event)

    def _arrange_cards(self, count: int) -> None:
        if self._card_columns == count:
            return
        self._card_columns = count
        for index, card in enumerate(self.tabs):
            self.cards.removeWidget(card)
            self.cards.addWidget(card, index // count, index % count)
            self.cards.setColumnStretch(index, int(index < count))
            card.setFixedHeight(62 if count == 2 else 72)

    def fit_width(self) -> None:
        width = self.viewport().width()
        compact = width < 745
        self._arrange_cards(2 if width < 780 else 4)
        self.header.setDirection(QBoxLayout.TopToBottom if compact else QBoxLayout.LeftToRight)
        self.header.setSpacing(5 if compact else 14)
        self._show_shortcuts()
        for layout in (self.columns, self.plan_row):
            layout.setDirection(QBoxLayout.TopToBottom if compact else QBoxLayout.LeftToRight)
        self.route_actions.setDirection(QBoxLayout.TopToBottom if compact else QBoxLayout.LeftToRight)
        if self.habitats is not None:
            self.habitats.set_compact(compact)
        if self.eggs is not None:
            self.eggs.set_compact(compact)

    def _drawing(self) -> bool:
        return self._active_card is self.survey and self.habitats is not None and self.habitats.custom

    def _show_shortcuts(self) -> None:
        compact = self.viewport().width() < 745
        searchable = self._active_card is not self.routes_page and not self._drawing()
        self.find_button.setVisible(not compact and searchable)
        self.find_shortcut.setEnabled(searchable)
        self.title_row.setStretch(0, 1 if compact else 0)
        self.jump_button.setVisible(compact)

    def _jump_to_actions(self) -> None:
        if self._active_card is self.routes_page:
            target = self.run_all
        elif self._active_card is self.eggs_page:
            target = self.eggs.practice
        else:
            target = self.habitats.run_button
        if target.isVisibleTo(self):
            self.ensureWidgetVisible(target, 0, 48)

    def _focus_search(self) -> None:
        page = self.eggs if self._active_card is self.eggs_page else self.habitats
        if page is not None and page.search.isVisibleTo(self) and page.search.isEnabled():
            page.search.setFocus(Qt.ShortcutFocusReason)
            page.search.selectAll()
            self.ensureWidgetVisible(page.search)

    def _update_hint(self) -> None:
        active = self._active_card
        if active is self.routes_page:
            hint = "路线页默认只做预览和预检。需要真实自动跑图时，先选路线，再点“打开自动跑图”进入设置。"
        elif active is self.eggs_page:
            hint = "按蛋名或编号查找位置。拾蛋仅演练。"
        elif self._drawing():
            hint = "到大地图画线，回来预检。自画路线不提供试走。"
        elif active is self.cycle_page:
            hint = "选普通目标和群落，演练两轮。不自动击杀或投卡。"
        elif getattr(self.habitats, "offline", False):
            hint = "离线试用 · 选择群落查看路线和地形，不连接游戏。"
        else:
            hint = "选群落 → 核对现场。通过后可试走往返，会移动角色。"
        self.tag.setText(hint)
        self.find_button.setText("查找蛋点   Ctrl+F" if active is self.eggs_page else "查找栖息地   Ctrl+F")
        self._show_shortcuts()

    def _highlight(self, active: _ModeCard) -> None:
        self._active_card = active
        for button in self.tabs:
            button.setProperty("primary", button is active)
            button.update()
        self._update_hint()

    def open_mode(self, cycling):
        if self.habitats is not None and self.habitats.worker is not None:
            self.feedback().setText("请先停止当前检查，或等检查完成后再切换。")
            return
        self.open_survey()
        if self.habitats is not None and not self.habitats.isHidden():
            self.habitats.switch_mode(cycling)

    def _mode_changed(self, cycling):
        self._highlight(self.cycle_page if cycling else self.survey)
        self.summary.setText("指定同源群落" if cycling else "奇波寻踪")
        self.summary.setToolTip(self.cycle_page.toolTip() if cycling else self.survey.toolTip())

    def show_map(self, route, point=None):
        from src.ui.MapTab import MapTab

        pages = getattr(main_window(self), "_pages", {})
        page = next((item for item in pages.values() if isinstance(item, MapTab)), None)
        if page is None or not page.preview_plan(self, route, point):
            label = self.feedback()
            label.setText("请在 ok-kibo 主窗口中打开大地图并核对区域。")

    def open_auto_run(self) -> None:
        """只打开自动跑图任务设置，不替用户确认风险或启动输入。"""
        bridge_path = None
        route = getattr(self.preview, "route", None)
        if route is not None:
            try:
                from src.kibo.patrol_route_bridge import write_execution_route
                bridge_path = write_execution_route(route, DATA / "routes")
            except (OSError, ValueError, TypeError, AttributeError) as error:
                self.status.setText(f"当前路线不能载入自动跑图设置：{error}")
                return
        window = main_window(self)
        try:
            getter = getattr(self.executor, "get_task_by_class_name", None)
            task = getter("KiboRouteTask") if callable(getter) else None
            show_task = getattr(window, "show_task", None)
            opened = task is not None and callable(show_task) and show_task(task) is True
        except (AttributeError, RuntimeError, TypeError, ValueError, OSError):
            opened = False
            task = None
        if opened:
            if bridge_path is not None:
                task.config["路线来源"] = "路线文件"
                task.config["路线文件"] = str(bridge_path)
                self.status.setText("已载入当前手绘路线并打开自动跑图设置。这里只打开设置，不会自动运行。请核对风险后再点“运行任务”。")
            else:
                self.status.setText("已打开自动跑图设置。这里只打开设置，不会自动运行。请核对风险后再点“运行任务”。")
            return
        self.status.setText("未能打开自动跑图设置。请在“任务”页查找“自动跑图”，不要重复运行。")

    def daily_guide(self, route, point):
        if self.habitats is not None and not self.habitats.isHidden():
            return self.habitats.guidance_for(route, point)
        return None

    def feedback(self):
        if self.eggs is not None and not self.eggs.isHidden():
            return self.eggs.detail
        if self.habitats is not None and not self.habitats.isHidden():
            return self.habitats.status
        return self.status

    def button(self, text: str, action: Callable[[], object], primary: bool = False) -> QPushButton:
        widget = QPushButton(text)
        widget.setProperty("primary", primary)
        self._bind(widget, action)
        return widget

    def _bind(self, widget: QPushButton, action: Callable[[], object]) -> None:
        def perform() -> None:
            try:
                action()
            except Hold as exc:
                self.status.setText(str(exc))
            except OSError:
                self.status.setText("写入失败，请检查本机目录权限和剩余空间。")
        widget.clicked.connect(perform)

    def refresh_routes(self, selected=None):
        self.catalog = {**self.library.routes, **self.samples}
        self.keys = list(self.catalog)
        self.routes.clear()
        for route in self.catalog.values():
            label = "示例" if route.area else REGIONS[route.region]
            self.routes.addItem(f"{route.name}   ·   {label}")
        self.routes.setCurrentRow(self.keys.index(selected) if selected in self.keys else 0)
        self.select_route(self.routes.currentRow())

    def select_route(self, row):
        route = self.catalog[self.keys[row]] if 0 <= row < len(self.keys) else None
        self.preview.route = route
        self.preview.update()
        if not self.editor.isHidden():
            title = route.name if route else "奇波寻踪"
            self.summary.setText(self.summary.fontMetrics().elidedText(title, Qt.ElideRight, 210))
            self.summary.setToolTip(title)
        self.add.setEnabled(bool(route))
        self.locate.setEnabled(bool(route))
        self.single.setEnabled(bool(route))
        self.remove.setEnabled(bool(route and not route.area))
        self.edit.setText("复制示例" if route and route.area else "编辑路线")
        self.edit.setEnabled(bool(route))
        if not route:
            self.info.clear()
            return
        self.region.setCurrentIndex(self.region.findData(route.region))
        detail = f"{len(route.stops)} 站 · {route.targets} 个目标" if route.area else f"{len(route.points)} 个航点"
        self.info.setText(f"{route.metres:.1f} 米  ·  {detail}")

    def checking_eggs(self):
        if self.eggs is not None and self.eggs.worker is not None:
            self.eggs.detail.setText("请先停止拾蛋计算，或等检查完成后再切换。")
            return True
        return False

    def open_eggs(self):
        if self.checking_eggs():
            return
        if self.worker is not None or self.habitats is not None and self.habitats.worker is not None:
            self.feedback().setText("请先停止当前检查，或等检查完成后再切换。")
            return
        if self.eggs is None:
            from src.kibo import susu
            from src.ui.EggPanel import EggPanel
            try:
                data = getattr(getattr(self.habitats, "plan", None), "catalog", None)
                self.eggs = EggPanel(self.panel, data if data is not None else susu.load(), Preview(), folder=self.folder,
                                     locate=None if self.standalone else self.show_map)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
                self.feedback().setText("蛋点目录不可用，请检查素素地图数据。")
                return
            self.panel.layout().addWidget(self.eggs, 1)
            self.eggs.installEventFilter(self)
        if self.habitats is not None:
            self.habitats.clear_field()
            self.habitats.hide()
        self.fit_width()
        self.summary.setText("奇波蛋")
        self.summary.setToolTip("查找蛋点与查看三维地形")
        self.editor.hide()
        self.status.hide()
        self.survey.show()
        self.routes_page.show()
        self._highlight(self.eggs_page)
        self.eggs.show()

    def leave_eggs(self):
        if self.eggs is not None:
            self.eggs.hide()
        self.eggs_page.show()

    def open_survey(self):
        if self.checking_eggs():
            return
        if self.worker is not None:
            self.status.setText("请先停止当前路线检查。")
            return
        from src.ui.HabitatDialog import HabitatDialog
        from src.kibo.habitat_patrol import Survey
        from src.kibo import susu
        if self.habitats is None:
            try:
                plan = Survey(self.folder, susu.load())
            except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
                self.feedback().setText("全图栖息地不可用。请检查地图、三维主线及补线的完整性和版本。")
                return
            self.habitats = HabitatDialog(self.panel, plan, Preview(), session_project=self.session_project,
                                          embedded=True, locate=None if self.standalone else self.show_map)
            self.panel.layout().addWidget(self.habitats, 1)
        self.leave_eggs()
        self.fit_width()
        if self._active_survey is not self.habitats:
            self._active_survey = self.habitats
            self.habitats.mode_changed.connect(self._mode_changed)
            self.habitats.source.currentIndexChanged.connect(self._update_hint)
        self._mode_changed(self.habitats.cycling)
        self.editor.hide()
        self.status.hide()
        self.survey.show()
        self.routes_page.show()
        self.habitats.show()

    def open_routes(self):
        if self.library is None or self.checking_eggs():
            return
        if self.habitats is not None:
            if self.habitats.worker is not None:
                self.habitats.status.setText("请先停止当前检查，或等检查完成后再切换。")
                return
            self.habitats.hide()
        self.leave_eggs()
        self.editor.show()
        self.status.show()
        self.survey.show()
        self._highlight(self.routes_page)
        self.routes_page.show()
        self.select_route(self.routes.currentRow())

    def save_draft(self):
        sketch = drafts.snapshot(self.region.currentData())
        require(len(sketch.points) >= 2, "请先在大地图画出至少两个点，再选择对应区域。")
        name, accepted = QInputDialog.getText(self, "保存地图草稿", "路线名称")
        if accepted:
            route = self.library.save_route(name, sketch)
            self.refresh_routes(route.key)
            self.status.setText("已独立保存，继续画线不会改变这条路线。")

    def edit_route(self, route=None):
        dialog = RouteEditor(self, route.region if route else self.region.currentData(), route)
        if dialog.exec():
            self.refresh_routes(dialog.key)
            self.refresh_queue()
            self.status.setText("路线已保存。可单独检查或加入路线方案。")
        dialog.deleteLater()

    def remove_route(self):
        if QMessageBox.question(self, "删除路线", "确定删除当前保存的手绘路线？") == QMessageBox.Yes:
            self.library.delete_route(self.preview.route.key)
            self.refresh_routes()

    def new_plan(self):
        name, accepted = QInputDialog.getText(self, "新建路线方案", "方案名称")
        if accepted:
            name = title(name)
            require(name not in self.library.plans, "已有同名方案")
            self.library.save_plan(name, ())
            self.plan.addItem(name)
            self.plan.setCurrentText(name)

    def remove_plan(self):
        if QMessageBox.question(self, "删除方案", "确定删除当前队列？路线库将保留。") == QMessageBox.Yes:
            self.library.delete_plan(self.plan.currentText())
            self.plan.removeItem(self.plan.currentIndex())

    def entries(self):
        return self.library.plans[self.plan.currentText()]

    def refresh_queue(self):
        self.plan.setToolTip(self.plan.currentText())
        self.queue.clear()
        available = True
        metres = 0.
        for index, key in enumerate(self.entries(), 1):
            route = self.catalog.get(key)
            if route:
                metres += route.metres
                self.queue.addItem(f"{index:02}    {route.name}    ·    {route.metres:.1f} 米")
            else:
                available = False
                self.queue.addItem(f"{index:02}    示例已变化，请移出后重新加入")
        self.total.setText(f"{self.queue.count()} 条  ·  {metres:.1f} 米" if available else "含失效路线")
        self.run_all.setEnabled(bool(self.queue.count() and available))
        self.select_item(-1)

    def select_item(self, row):
        self.up.setEnabled(row > 0)
        self.down.setEnabled(0 <= row < self.queue.count()-1)
        self.drop.setEnabled(row >= 0)
        if row >= 0 and self.entries()[row] in self.keys:
            self.routes.setCurrentRow(self.keys.index(self.entries()[row]))

    def append_route(self):
        self.library.save_plan(self.plan.currentText(), self.entries()+(self.preview.route.key,))
        self.refresh_queue()
        self.queue.setCurrentRow(self.queue.count()-1)

    def reorder(self, offset):
        entries = list(self.entries())
        row = self.queue.currentRow()
        require(0 <= row < len(entries) and 0 <= row+offset < len(entries), "请先选择要调整的路线")
        key = entries.pop(row)
        if offset:
            entries.insert(row+offset, key)
        self.library.save_plan(self.plan.currentText(), entries)
        self.refresh_queue()
        self.queue.setCurrentRow(min(row+offset, len(entries)-1))

    def check_single(self):
        self.start_check((self.preview.route,), False)

    def check_all(self):
        self.start_check(tuple(self.catalog[key] for key in self.entries()), True)

    def start_check(self, batch, queued):
        if self.checking_eggs():
            return
        require(self.worker is None and batch, "请先添加路线或等待当前预检结束")
        if queued:
            self.refresh_queue()
        self.queued = queued
        self.survey.setEnabled(False)
        self.cycle_page.setEnabled(False)
        self.eggs_page.setEnabled(False)
        self.editor.setEnabled(False)
        self.stop.setEnabled(True)
        self.stop.show()
        self.status.setText("准备三维检查…")
        self.worker = CheckThread(self.folder, batch)
        self.worker.progress.connect(self.progress)
        self.worker.outcome.connect(self.finish)
        self.worker.finished.connect(self.release)
        self.worker.start()

    def progress(self, index, name, message):
        if self.worker is None or self.sender() is not self.worker or self.worker.cancel.is_set():
            return
        self.status.setText(f"{index}/{len(self.worker.batch)}  ·  {name}  ·  {message}")
        if self.queued:
            self.queue.setCurrentRow(index-1)
            self.queue.item(index-1).setText(f"{index:02}    {name}    ·    {message}")

    def stop_check(self):
        if self.worker:
            self.worker.cancel.set()
            self.stop.setEnabled(False)
            self.status.setText("正在停止，后续路线不会运行。")

    def finish(self, outcome):
        if self.worker is None or self.sender() is not self.worker:
            return
        if self.worker.cancel.is_set():
            outcome = "已停止"
        if outcome == "预检完成":
            outcome = f"{self.status.text()}  ·  未实飞" if not self.queued else f"队列 {len(self.worker.batch)} 条预检完成，未实飞。"
        elif self.queued and self.queue.currentItem() and self.queue.currentItem().text().endswith("正在核对网格和航线"):
            row = self.queue.currentRow()
            self.queue.currentItem().setText(f"{row+1:02}    {self.worker.batch[row].name}    ·    {outcome}")
        self.status.setText(outcome)

    def release(self):
        if self.worker is None or self.sender() is not self.worker:
            return
        self.worker.deleteLater()
        self.worker = None
        self.editor.setEnabled(True)
        self.survey.setEnabled(True)
        self.cycle_page.setEnabled(True)
        self.eggs_page.setEnabled(True)
        self.stop.hide()

    def dispose(self):
        from src.ui.worker_exit import detach
        for page in (self, self.eggs, self.habitats):
            if page is not None:
                detach(page)

    def closeEvent(self, event):
        self.dispose()
        super().closeEvent(event)


if __name__ == "__main__":
    import argparse
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QFont

    parser = argparse.ArgumentParser(description="奇波寻踪 · 离线路线与方案")
    parser.add_argument("--terrain-root", type=Path, help="只读三维数据根目录")
    parser.add_argument("--session-project", type=Path, help="现场只读核对所用的原生子会话项目目录")
    parser.add_argument("--survey", action="store_true", help="直接显示奇波寻踪的全图群落页")
    parser.add_argument("--check-field", action="store_true", help="进入群落页后做一次现场只读核对")
    options = parser.parse_args()
    app = QApplication([])
    app.setFont(QFont("Microsoft YaHei UI", 10))
    if options.survey or options.check_field:
        from src.kibo import susu
        from src.kibo.habitat_patrol import Survey
        from src.ui.HabitatDialog import HabitatDialog

        folder = (options.terrain_root or DATA/"terrain_local")/VERSION
        window = HabitatDialog(None, Survey(folder, susu.load()), Preview(), session_project=options.session_project)
        window.setWindowTitle("ok-kibo · 奇波寻踪（开发版 · 只读）")
        if options.check_field:
            QTimer.singleShot(200, window.live_button.click)
    else:
        window = PatrolTab(terrain_root=options.terrain_root, standalone=True, session_project=options.session_project)
        window.setWindowTitle("ok-kibo · 奇波寻踪（三维预检）")
        window.resize(980, 710)
    window.setAttribute(Qt.WA_ShowWithoutActivating)
    window.show()
    app.exec()
