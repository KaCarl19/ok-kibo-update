"""按物品和地图预览采集顺序。地图及地形检查均为只读。"""
from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QComboBox, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QVBoxLayout, QWidget)
from ok.ui.qt.kit import Button

from src.kibo.gather_routes import group, plan, plan_regions
from src.kibo.patrol import REGIONS
from src.kibo.patrol_mesh import apc_local, flight_profile
from src.ui.worker_exit import stop_worker


class ProfileCheck(QThread):
    def __init__(self, folder, catalog, leg):
        super().__init__(QApplication.instance())
        self.folder, self.catalog, self.leg = folder, catalog, leg
        self.message = "这台电脑上没有地形资料，看不了高低。"
        QApplication.instance().aboutToQuit.connect(self.wait_for_stop)

    def wait_for_stop(self):
        from src.ui.worker_exit import stop_worker
        stop_worker(self)

    def run(self):
        try:
            terrain = apc_local.load(self.folder, self.leg.region, self.catalog)
            points = self.leg.points
            rises = []
            measured = total = 0.
            for a, b in zip(points, points[1:]):
                if self.isInterruptionRequested():
                    return
                segment = flight_profile.inspect_ground(terrain, a, b)
                measured += segment.measured_m
                total += segment.length_m
                if segment.complete is not None:
                    rises.append(segment.complete.rise)
            count = len(points) - 1
            self.message = f"地形采样覆盖 {measured:.1f}/{total:.1f} 米，完整段 {len(rises)}/{count}。"
            if rises:
                self.message += f"完整段地面最多升高 {max(rises):.1f} 米。"
            if len(rises) < count:
                self.message += "有缺测，不能确认全程高度。"
        except (OSError, ValueError, KeyError, IndexError, ImportError, OverflowError) as exc:
            self.message = f"地形数据核对失败（{type(exc).__name__}）。"
        except Exception as exc:  # diagnostics must distinguish unexpected failures
            self.message = f"地形核对出现未预期错误（{type(exc).__name__}）。"


class PlanWorker(QThread):
    """One cancellable preview calculation. It never touches widgets."""
    completed = Signal(object, object, int)
    failed = Signal(str, int)

    def __init__(self, points, kwargs, generation):
        super().__init__(QApplication.instance())
        self.points = tuple(points)
        self.kwargs = dict(kwargs)
        self.generation = generation

    def run(self):
        try:
            legs, failures = plan_regions(self.points, cancel=self.isInterruptionRequested,
                                          **self.kwargs)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(type(exc).__name__, self.generation)
            return
        if not self.isInterruptionRequested():
            self.completed.emit(legs, failures, self.generation)


class GatherPanel(QWidget):
    def __init__(self, catalog, folder, preview, locate):
        super().__init__()
        self.catalog, self.folder, self.preview, self.locate = catalog, folder, preview, locate
        self.worker = None
        self.plan_worker = None
        self._plan_generation = 0
        self.visits = {}
        self.legs = []
        self.region = QComboBox()
        self.region.setAccessibleName("哪张图")
        self.region.addItem("两张地图", None)
        for key, label in REGIONS.items():
            self.region.addItem(label, key)
        self.kind = QComboBox()
        self.kind.setAccessibleName("哪一类")
        self.kind.addItem("全部材料", None)
        for name in sorted({group(p) for p in catalog.points if p.region in REGIONS and group(p)}):
            self.kind.addItem(name, name)
        self.search = QLineEdit()
        self.search.setPlaceholderText("输材料的名字")
        self.search.setAccessibleName("找材料")
        self.search.setClearButtonEnabled(True)
        filters = QHBoxLayout()
        filters.addWidget(self.region)
        filters.addWidget(self.kind)
        filters.addWidget(self.search, 1)
        self.count = QLabel()
        self.count.setWordWrap(True)
        self.rows = QListWidget()
        self.rows.setAccessibleName("从哪个传送点出发，路短点多的在前面")
        self.items = QListWidget()
        self.items.setAccessibleName("按什么顺序去")
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.check = Button("看看一路高低")
        self.check.setVisible(folder is not None)          # 要用的地形资料没有，点了也看不出来
        self.map_button = Button("在大地图上看")
        buttons = QHBoxLayout()
        buttons.addWidget(self.check)
        buttons.addWidget(self.map_button)
        left, right = QVBoxLayout(), QVBoxLayout()
        left.addWidget(self.rows, 3)
        left.addWidget(self.items, 2)
        right.addWidget(preview, 1)
        right.addWidget(self.status)
        right.addLayout(buttons)
        content = QHBoxLayout()
        content.addLayout(left, 5)
        content.addLayout(right, 7)
        layout = QVBoxLayout(self)
        layout.addLayout(filters)
        layout.addWidget(self.count)
        layout.addLayout(content, 1)
        self.delay = QTimer(self, singleShot=True, interval=220)
        self.delay.timeout.connect(self.refresh)
        self.search.textChanged.connect(self.defer)
        self.region.currentIndexChanged.connect(self.refresh)
        self.kind.currentIndexChanged.connect(self.refresh)
        self.rows.currentRowChanged.connect(self.select)
        self.items.currentRowChanged.connect(self.focus)
        self.check.clicked.connect(self.audit)
        self.map_button.clicked.connect(self.show_map)
        self.refresh()

    def defer(self):
        self.rows.clear()
        self.legs = []
        self.select(-1)
        self.count.setText("正在筛选…")
        self.delay.start()

    def refresh(self):
        self.delay.stop()
        self.rows.clear()
        self.legs = []
        self.select(-1)
        kwargs = {"region": self.region.currentData(), "category": self.kind.currentData(),
                  "query": self.search.text(), "visits": dict(self.visits)}
        # Keep tiny synthetic/test catalogs synchronous. The real catalog uses
        # one worker and generation tokens so the UI never waits on planning.
        if len(self.catalog.points) > 1000:
            self._plan_generation += 1
            generation = self._plan_generation
            old_worker, self.plan_worker = self.plan_worker, None
            if old_worker is not None:
                stop_worker(old_worker, timeout_ms=120)
            self.plan_worker = PlanWorker(tuple(self.catalog.points), kwargs, generation)
            self.plan_worker.completed.connect(self._plan_finished)
            self.plan_worker.failed.connect(self._plan_failed)
            self.count.setText("正在排顺序…")
            self.plan_worker.start()
            return
        try:
            self.legs, failures = plan_regions(self.catalog.points, **kwargs)
        except (ValueError, KeyError, TypeError) as error:
            self.count.setText(f"没排出来（{type(error).__name__}），换个名字再试。")
            return
        self._render_plan(failures)

    def _plan_finished(self, legs, failures, generation):
        worker = self.sender()
        if worker is not self.plan_worker or generation != self._plan_generation:
            return
        self.plan_worker = None
        self.legs = list(legs)
        worker.deleteLater()
        self._render_plan(failures)

    def _plan_failed(self, error_name, generation):
        worker = self.sender()
        if worker is not self.plan_worker or generation != self._plan_generation:
            return
        self.plan_worker = None
        worker.deleteLater()
        self.legs = []
        self.count.setText(f"没排出来（{error_name}），换个名字再试。")

    def _render_plan(self, failures=()):
        if not self.legs:
            if failures:
                labels = ", ".join(f"{REGIONS.get(area, area)}（{kind}）" for area, kind in failures)
                self.count.setText(f"没排出来：{labels}")
            else:
                self.count.setText("没找到，换个名字或者换张图。")
            return
        total = sum(len(leg.items) for leg in self.legs)
        suffix = ""
        if failures:
            suffix = " 没排出来的：" + ", ".join(f"{REGIONS.get(area, area)}（{kind}）" for area, kind in failures)
        self.count.setText(f"一共 {total:,} 处，分成 {len(self.legs)} 趟，路短、点多的在前面。{suffix}")
        self.rows.addItems([f"{n}. {leg.name}传送点出发 · {len(leg.items)} 处 · {leg.metres:.0f} 米"
                            for n, leg in enumerate(self.legs, 1)])
        self.rows.setCurrentRow(0)

    def select(self, row):
        if self.worker:
            self.worker.requestInterruption()
        self.items.clear()
        leg = self.legs[row] if 0 <= row < len(self.legs) else None
        self.preview.route = leg
        self.preview.focus_point = None
        self.preview.setVisible(leg is not None)
        self.status.setText("连的是直线，路上有没有山、能不能走，没有查过。" if leg else "")
        self.check.setEnabled(leg is not None and self.worker is None and len(leg.points) > 1)
        self.map_button.setEnabled(leg is not None)
        if leg:
            self.items.addItems([f"{n}. {p.name}" for n, p in enumerate(leg.items, 1)])
        self.preview.update()

    def focus(self, row):
        leg = self.preview.route
        p = leg.items[row] if leg and 0 <= row < len(leg.items) else None
        self.preview.focus_point = (p.region, p.x, p.y) if p else None
        self.preview.update()

    def show_map(self):
        leg = self.preview.route
        if leg is not None:
            row = self.items.currentRow()
            point = leg.items[row] if 0 <= row < len(leg.items) else None
            if len(leg.points) < 2:
                point, leg = leg.items[0], None
            if not self.locate(leg, point):
                self.status.setText("大地图现在打不开，过一会儿再点。")

    def audit(self):
        if self.worker or not self.preview.route:
            return
        self.worker = ProfileCheck(self.folder, self.catalog, self.preview.route)
        self.worker.finished.connect(self.finished)
        self.check.setEnabled(False)
        self.status.setText("正在看一路高低…")
        self.worker.start()

    def finished(self):
        if self.worker is None or self.sender() is not self.worker:
            return
        worker, self.worker = self.worker, None
        if worker.leg is self.preview.route and not worker.isInterruptionRequested():
            self.status.setText(worker.message)
        worker.deleteLater()
        self.check.setEnabled(self.preview.route is not None and len(self.preview.route.points) > 1)

    def dispose(self):
        from src.ui.worker_exit import detach
        self.delay.stop()
        self._plan_generation += 1
        plan_worker, self.plan_worker = self.plan_worker, None
        if plan_worker is not None:
            stop_worker(plan_worker, timeout_ms=120)
        detach(self)
