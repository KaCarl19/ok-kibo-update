"""ok-kibo 的离线启动模式。只在 main.py 的独立临时工作目录内启动。"""
from contextlib import contextmanager
import os
from pathlib import Path

from PySide6.QtCore import QEvent, QTranslator, Qt
from PySide6.QtGui import QFont, QFontDatabase, QIcon
from PySide6.QtWidgets import QApplication, QHBoxLayout, QPushButton, QStackedWidget, QVBoxLayout
from ok.ui.qt.kit import ContentLayer, KitWindow, NavigationView, Theme, theme

from src.kibo import no_go, susu
from src.kibo.habitat_patrol import Survey
from src.kibo.kibo_marks import KiboMarks
from src.kibo.map_service import MapService
from src.kibo.patrol import DATA, REGIONS
from src.kibo.sweep_store import SweepStore
from src.ui.HabitatDialog import HabitatDialog, WALK
from src.ui.MapTab import MapTab
from src.ui.PatrolTab import PatrolTab, Preview


class _PublicMapService(MapService):
    def __init__(self, scratch):
        super().__init__(marks=KiboMarks(scratch / "marks.json"))
        self.scratch = scratch

    def start(self, *args, **kwargs):
        raise RuntimeError("离线模式不提供游戏定位")


@contextmanager
def public_data(scratch):
    """在专用进程中为原标签页提供临时存储，不接管已运行的应用。"""
    if (MapService._instance is not None or MapService.ui_start is not None
            or SweepStore._shared is not None or Path.cwd() != scratch
            or not scratch.name.startswith("ok-kibo-map-") or scratch.is_symlink()):
        raise RuntimeError("请从 ok-kibo 的离线入口启动")
    previous = no_go.CONFIG
    service = _PublicMapService(scratch)
    store = SweepStore(scratch / "sweep.json", legacy=None)
    try:
        no_go.CONFIG = no_go.BUNDLED
        MapService._instance = service
        SweepStore._shared = store
        yield
    finally:
        MapService.ui_start = None
        MapService._instance = SweepStore._shared = None
        no_go.CONFIG = previous


class PublicMap(MapTab):
    def __init__(self):
        if not isinstance(MapService._instance, _PublicMapService):
            raise RuntimeError("离线地图未初始化")
        super().__init__()
        self._public_sketch = True
        self._set_public(True)
        self._fill_regions()
        self.region_box.setCurrentIndex(self.region_box.findData("xysg"))
        self.web_button.setEnabled(False)
        for item in (self.options_button, self.summary, self.unscanned,
                     self.task_pill, self.refresh_search):
            item.hide()
        self._sync_view()

    def _fill_regions(self):
        # 原地图把第 0 项保留给自动定位，离线窗口中不允许选择它。
        self.region_box.blockSignals(True)
        self.region_box.clear()
        self.region_box.addItem("选择地图", None)
        self.region_box.model().item(0).setEnabled(False)
        for region, label in REGIONS.items():
            self.region_box.addItem(label, region)
        self.region_box.blockSignals(False)

    def _ensure_running(self):
        return

    def _start_preview_location(self):
        return

    def _toggle_web(self, enabled):
        return

    def _offline_example(self):
        return True

    def _set_public(self, enabled):
        # 退出预览和切换其他群落也保持使用公开图层。
        super()._set_public(True)
        self.follow_button.hide()

    def _preview_location(self):
        super()._preview_location()
        self.preview_live.hide()


class PublicSurvey(HabitatDialog):
    """仍使用寻踪的目录、筛选、双档试算和工作线程。"""
    offline = True
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for item in (self.live_button, self.selected_button, self.cards_button):
            item.hide()
        self.walk_button = QPushButton()
        self.walk_button.setToolTip("仅试算当前筛选内的公开步行起点，每条单独核对地形和制动距离。")
        self.walk_button.clicked.connect(self.run_walk)
        self.actions.insertWidget(1, self.walk_button)
        self._button_label()
        self.examples.setMinimumContentsLength(9)
        self.status.setText("试算步行线后，选一条查看起点、折返点和目标群落。")
        self.marks.hide()

    def _configure_mode(self):
        super()._configure_mode()
        self.marks.hide()

    def _button_label(self):
        super()._button_label()
        if hasattr(self, "walk_button"):
            count = sum((r.point.region, r.point.sid) in self.example_keys for r in self.visible_rows)
            self.walk_button.setText(f"试算 {count} 条步行线")
            self.walk_button.setVisible(not self.custom and self.filter.currentIndex() == 0 and count > 0)

    def run_walk(self):
        if self.worker is None and self.filter.currentIndex() == 0:
            self.filter.setCurrentIndex(WALK)
            self.run_check("walk")

    def run_check(self, mode="survey"):
        if mode not in ("survey", "remote", "example", "walk", "drawn", "air", "round", "cycle"):
            self.status.setText("离线模式不连接游戏。")
            return
        super().run_check(mode)
        if self.worker is not None:
            self.walk_button.hide()


class PublicPatrol(PatrolTab):
    def __init__(self, terrain):
        service = MapService._instance
        if not isinstance(service, _PublicMapService) or service.scratch != Path.cwd():
            raise RuntimeError("请从 ok-kibo 的离线入口启动")
        super().__init__(service.scratch / "plans", terrain_root=terrain)
        self.queue_tip.setText("路线和方案仅本次有效，退出后清空。")
        self.status.setToolTip(self.queue_tip.text())
        if self.library is None:
            self.status.setText("无法读取临时路线库，请重新打开离线试用。")

    def open_survey(self):
        if self.habitats is None:
            try:
                plan = Survey(self.folder, susu.load())
            except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
                self.feedback().setText("群落目录不可用，仍可在大地图查看本机已有区域。")
                return
            self.habitats = PublicSurvey(self.panel, plan, Preview(), embedded=True, locate=self.show_map)
            self.panel.layout().addWidget(self.habitats, 1)
        super().open_survey()


class OfflineWindow(KitWindow):
    def __init__(self, *, terrain=DATA / "terrain_local"):
        super().__init__()
        self.setWindowTitle("ok-kibo · 离线地图")
        self.title_bar.set_title("ok-kibo")
        self.title_bar.set_badge("离线试用 · 不连接游戏")
        self.setWindowIcon(QIcon(str(DATA.parent / "icons/icon.png")))
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.navigation = NavigationView()
        self.navigation.add_section("atlas", "地图与路线")
        self.stack = QStackedWidget()
        content = ContentLayer()
        layer = QVBoxLayout(content)
        layer.setContentsMargins(0, 0, 0, 0)
        layer.addWidget(self.stack)
        body = QHBoxLayout(self.body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self.navigation)
        body.addWidget(content, 1)
        self.patrol = PublicPatrol(terrain)
        self.map = PublicMap()
        self._pages = {"patrol": self.patrol, "map": self.map}
        self.navigation.add_item("patrol", "奇波寻踪", "scan", "atlas").setToolTip("奇波寻踪")
        self.navigation.add_item("map", "大地图", "layers", "atlas").setToolTip("大地图")
        for page in self._pages.values():
            self.stack.addWidget(page)
        self.navigation.current_changed.connect(lambda key: self.switch_to(self._pages[key]))
        self.switch_to(self.patrol)
        bounds = self.screen().availableGeometry()
        self.navigation.set_compact(bounds.width() < 1100, animate=False)
        self.resize(min(1240, bounds.width()), min(800, bounds.height()))
        QApplication.instance().aboutToQuit.connect(self.dispose)
        self._closed = False

    def switch_to(self, page):
        if page is self.patrol and self.map._preview:
            self.map.finish_preview(returning=True)
        self.stack.setCurrentWidget(page)
        self.navigation.set_current("map" if page is self.map else "patrol")

    def dispose(self):
        if not self._closed:
            self._closed = True
            self.map.dispose()
            self.patrol.dispose()

    def closeEvent(self, event):
        self.dispose()
        super().closeEvent(event)


def style_app(app):
    # 部分 Qt 平台插件无法枚举系统中文字体，显式加载本机已有的雅黑字体。
    path = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc"
    families = QFontDatabase.applicationFontFamilies(QFontDatabase.addApplicationFont(str(path)))
    app.setFont(QFont(families[0] if families else "Microsoft YaHei UI", 10))
    import ok
    translator = QTranslator(app)
    if translator.load(str(Path(ok.__file__).parent / "ui/qt/i18n/zh_CN.qm")):
        app.installTranslator(translator)
    theme.set_theme(Theme.LIGHT)
    theme.install(app)


def run():
    app = QApplication(["ok-kibo"])
    style_app(app)
    with public_data(Path.cwd()):
        window = OfflineWindow()
        try:
            window.show()
            return app.exec()
        finally:
            window.dispose()
            window.deleteLater()
            QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
