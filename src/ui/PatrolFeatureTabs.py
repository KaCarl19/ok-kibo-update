"""早期的几页各自的外壳，业务逻辑复用现有组件。现在一页都不登记，为什么拿掉、怎么加回来写在 src/config.py 的 custom_tabs 上面。"""

from copy import copy
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QHideEvent
from PySide6.QtWidgets import QLabel, QTabWidget, QWidget
from ok import Icon
from ok.ui.qt.widget.CustomTab import CustomTab

from src.kibo import susu
from src.kibo.habitat_patrol import Survey
from src.kibo.patrol import DATA, VERSION
from src.ui.PatrolTab import PatrolTab
from src.ui.floating import main_window
from src.ui.page_intro import Intro
from src.ui.worker_exit import detach


def _map_page(origin: QWidget) -> object | None:
    """返回主窗口中的大地图页，失败时保持当前页不变。"""
    from src.ui.MapTab import MapTab

    pages = getattr(main_window(origin), "_pages", {})
    return next((page for page in pages.values() if isinstance(page, MapTab)), None)


class _HabitatTab(CustomTab):
    """每日寻踪与群落循环的共享包装页。"""

    icon = getattr(Icon, "MAP", Icon.APPLICATION)
    cycling = False
    page_name = "奇波栖息地"

    def __init__(self) -> None:
        super().__init__()
        self.dialog = None
        self.intro = Intro("cycle" if self.cycling else "habitat")
        self.heading, self.subheading = self.intro.title, self.intro.what
        self.add_widget(self.intro)
        self.error = QLabel()
        self.error.setTextFormat(Qt.PlainText)
        self.error.setWordWrap(True)
        self.error.setAccessibleName("页面状态")
        self.add_widget(self.error)
        try:
            folder = Path(DATA) / "terrain_local" / VERSION
            plan = Survey(folder, susu.load())
            from src.ui.HabitatDialog import HabitatDialog
            from src.ui.PatrolTab import Preview

            self.dialog = HabitatDialog(self, plan, Preview(), session_project=DATA.parent,
                                        embedded=True, locate=self.show_map)
            self.dialog.switch_mode(self.cycling)
            self.add_widget(self.dialog, 1)
            self.error.hide()
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
            self.error.setText("这页需要的奇波位置数据没找到，所以暂时是空的。不影响「首页」的自动跑图。"
                               "想用这页的话，请重新安装或更新软件后再打开。")

    @property
    def name(self) -> str:
        return self.page_name

    def show_map(self, route: object | None = None, point: object | None = None) -> bool:
        page = _map_page(self)
        if page is not None and page.preview_plan(self, route, point):
            return True
        if self.dialog is not None:
            self.dialog.status.setText("请先在主窗口打开大地图，再查看这条预览。")
        else:
            self.error.setText("大地图页面暂不可用。")
        return False

    def daily_guide(self, route: object | None, point: object | None) -> object | None:
        guidance = getattr(self.dialog, "guidance_for", None)
        return guidance(route, point) if callable(guidance) else None

    def dispose(self) -> None:
        if self.dialog is not None:
            detach(self.dialog)


class DailyPatrolTab(_HabitatTab):
    """每日特殊奇波入口。"""

    page_name = "奇波栖息地"
    cycling = False


class HabitatCycleTab(_HabitatTab):
    """指定同源群落的十分钟循环入口。"""

    page_name = "定点蹲守"
    cycling = True


class EggsTab(CustomTab):
    """双图蛋点查询与拾蛋演练入口。"""

    icon = getattr(Icon, "APPLICATION", Icon.APPLICATION)

    def __init__(self) -> None:
        super().__init__()
        self.panel = None
        self.gather = None
        self.intro = Intro("eggs")
        self.heading, self.subheading = self.intro.title, self.intro.what
        self.add_widget(self.intro)
        self.error = QLabel()
        self.error.setTextFormat(Qt.PlainText)
        self.error.setWordWrap(True)
        self.error.setAccessibleName("页面状态")
        self.add_widget(self.error)
        try:
            from src.ui.EggPanel import EggPanel
            from src.ui.GatherPanel import GatherPanel
            from src.ui.PatrolTab import Preview

            folder = Path(DATA) / "terrain_local" / VERSION
            data = susu.load()
            self.panel = EggPanel(self, data, Preview(), folder=folder, locate=self.show_map)
            self.gather = GatherPanel(data, folder, Preview(), self.show_map)
            self.pages = QTabWidget()
            self.pages.addTab(self.panel, "奇波蛋")
            self.pages.addTab(self.gather, "双图采集")
            self.pages.currentChanged.connect(self._sync_gather)
            self.add_widget(self.pages, 1)
            self.error.hide()
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
            self.error.setText("蛋的位置数据没找到，所以这页暂时是空的。不影响「首页」的自动跑图。"
                               "请重新安装或更新软件后再打开。")

    def _sync_gather(self, index):
        if self.pages.widget(index) is self.gather:
            visits = dict(self.panel.results) if self.panel.worker is None else {}
            if self.gather.visits != visits:
                self.gather.visits = visits
                self.gather.refresh()

    @property
    def name(self) -> str:
        return "捡蛋点"

    def show_map(self, route: object | None = None, point: object | None = None) -> bool:
        page = _map_page(self)
        if page is not None and page.preview_plan(self, route, point):
            return True
        if self.panel is not None:
            self.panel.detail.setText("请先在主窗口打开大地图，再查看这条蛋点预览。")
        else:
            self.error.setText("大地图页面暂不可用。")
        return False

    def dispose(self) -> None:
        if self.gather is not None:
            self.gather.dispose()
        if self.panel is not None:
            detach(self.panel)

    def hideEvent(self, event: QHideEvent) -> None:
        # 最小化也会收到隐藏（spontaneous），那不是离开了这一页，不取消正在算的。
        if not event.spontaneous() and self.panel is not None and self.panel.worker is not None:
            self.panel.worker.cancel.set()
        super().hideEvent(event)


class GatherTab(CustomTab):
    """野外的材料在哪、按什么顺序去，只看不动。从「捡蛋点」里单独留下来的，那一页别的都有新的顶替了。"""

    icon = getattr(Icon, "MAP", Icon.APPLICATION)
    name = "野外材料"

    def __init__(self) -> None:
        super().__init__()
        self.gather, self.tried = None, False
        self.add_widget(Intro("gather"))
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.hide()
        self.add_widget(self.error)

    def showEvent(self, event) -> None:
        if not self.tried:                      # 一造好就要排几千个点，翻到这一页才做，不拖慢打开软件
            self.tried = True
            self._build()
        super().showEvent(event)

    def _build(self) -> None:
        try:
            from src.ui.GatherPanel import GatherPanel
            from src.ui.PatrolTab import Preview

            folder = Path(DATA) / "terrain_local" / VERSION
            data = copy(susu.load())
            data.points = [point for point in data.points if point.category != "eggNest"]      # 捡蛋在大地图上
            self.gather = GatherPanel(data, folder if folder.is_dir() else None, Preview(), self.show_map)
            self.add_widget(self.gather, 1)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
            self.error.setText("材料的位置没读出来，这页暂时是空的，别的功能不受影响。重新安装一次软件再打开。")
            self.error.show()

    def show_map(self, route: object | None = None, point: object | None = None) -> bool:
        page = _map_page(self)
        return page is not None and bool(page.preview_plan(self, route, point))

    def dispose(self) -> None:
        if self.gather is not None:
            self.gather.dispose()


class RoutePlanTab(PatrolTab):
    """路线编辑、三维预检和自动跑图设置入口。"""

    def __init__(self) -> None:
        # 以独立页启动，避免 PatrolTab 为兼容旧页自动创建群落对话框。
        super().__init__(standalone=True)
        self.locate.setVisible(True)
        self.save_draft_button.setVisible(True)
        self.survey.hide()
        self.cycle_page.hide()
        self.eggs_page.hide()
        self._highlight(self.routes_page)
        self.routes_page.hide()
        self.summary.hide()
        self.tag.hide()
        self.intro = Intro("routes")
        self.vBoxLayout.insertWidget(0, self.intro)

    @property
    def name(self) -> str:
        return "自定义路线"


__all__ = ["DailyPatrolTab", "HabitatCycleTab", "EggsTab", "GatherTab", "RoutePlanTab"]
