"""奇波寻踪中的双图拾蛋。独立检查两图，预览不产生交互。"""
from collections import Counter
from threading import Event

from PySide6.QtCore import QSignalBlocker, Qt, QThread, Signal
from PySide6.QtWidgets import (QApplication, QBoxLayout, QComboBox, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QPushButton, QSizePolicy,
                               QVBoxLayout, QWidget)

from src.kibo import egg_patrol, egg_routes
from src.kibo.patrol import REGIONS, Route


class EggCheck(QThread):
    progress = Signal(str)

    def __init__(self, folder, data, regions, practice=False):
        super().__init__(QApplication.instance())
        self.args = folder, data, regions
        self.practice = practice
        self.report = None
        self.cancel = Event()
        self.outcome = None
        self.error = ""
        QApplication.instance().aboutToQuit.connect(self.shutdown)

    def shutdown(self):
        from src.ui.worker_exit import stop_worker
        stop_worker(self)

    def run(self):
        try:
            from src.kibo import egg_collection
            if self.practice:
                self.report = egg_collection.rehearse(*self.args, self.cancel.is_set, self.progress.emit)
                self.outcome = self.report.visits
            else:
                _, self.outcome = egg_collection.prepare_preview(*self.args, self.cancel.is_set, self.progress.emit)
        except Exception as exc:
            self.error = str(exc) if isinstance(exc, ValueError) else "请检查本机三维资源和蛋点目录"


class EggPanel(QWidget):
    def __init__(self, parent, data, preview, *, locate=None, folder=None):
        catalog = egg_patrol.catalog(data)
        super().__init__(parent)
        self.catalog = catalog
        self.preview = preview
        self.open_map = locate
        self.folder, self.data = folder, data
        self.results = {}
        self.report = None
        self.worker = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.region = QComboBox()
        self.region.setAccessibleName("蛋点所在地图")
        self.region.addItem("两张地图", None)
        for key, name in REGIONS.items():
            self.region.addItem(name, key)
        self.kind = QComboBox()
        self.kind.setAccessibleName("蛋点类型")
        self.kind.addItems(["全部蛋点", "会刷新的蛋窝", "固定蛋点"])
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("查找蛋名或编号")
        self.search.setAccessibleName(self.search.placeholderText())
        self.count = QLabel()
        self.count.setToolTip("列表显示数 / 所选地图的全部蛋点数。筛选列表不会缩小计算或模拟范围。")
        self.filters = QHBoxLayout()
        selectors = QHBoxLayout()
        selectors.addWidget(self.region, 1)
        selectors.addWidget(self.kind, 1)
        query = QHBoxLayout()
        query.addWidget(self.search, 1)
        query.addWidget(self.count)
        self.filters.addLayout(selectors)
        self.filters.addLayout(query, 1)
        layout.addLayout(self.filters)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.PlainText)
        self.summary.setWordWrap(True)
        self.summary.setStyleSheet("background: #dff3ea; color: #07574f; padding: 9px; border-radius: 6px")
        layout.addWidget(self.summary)
        plan = QHBoxLayout()
        self.outcome = QComboBox()
        self.outcome.setAccessibleName("按路线试算结果筛选")
        self.outcome.addItems(["所有结果", egg_routes.NEAR, egg_routes.SCOUT, egg_routes.UNSEEN])
        self.outcome.setEnabled(False)
        self.plan = QPushButton("算一条捡蛋路线")
        self.plan.setToolTip("检查所选区域的全部蛋点。搜索和类型只筛选下方列表。")
        self.plan.setEnabled(folder is not None)
        self.plan.setProperty("primary", True)
        self.practice = QPushButton("模拟拾蛋")
        self.practice.setToolTip("重新核对所选地图的全部蛋点，只在近地候选处模拟交互。不会操作游戏或写入记录。")
        self.practice.setEnabled(folder is not None)
        plan.addWidget(self.outcome)
        plan.addStretch(1)
        plan.addWidget(self.practice)
        plan.addWidget(self.plan)
        layout.addLayout(plan)
        self.columns = QHBoxLayout()
        self.points = QListWidget()
        self.points.setAccessibleName("奇波蛋点位")
        self.points.setUniformItemSizes(True)
        self.points.setMinimumHeight(116)
        self.points.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.columns.addWidget(self.points, 5)
        details = QVBoxLayout()
        details.addWidget(preview, 1)
        self.detail = QLabel()
        self.detail.setTextFormat(Qt.PlainText)
        self.detail.setWordWrap(True)
        details.addWidget(self.detail)
        self.locate = QPushButton("查看立体地图")
        self.locate.setProperty("primary", True)
        self.locate.setVisible(callable(locate))
        details.addWidget(self.locate)
        self.columns.addLayout(details, 6)
        layout.addLayout(self.columns, 1)
        self.region.currentIndexChanged.connect(self.change_region)
        self.outcome.currentIndexChanged.connect(self.refresh)
        self.plan.clicked.connect(self.toggle)
        self.practice.clicked.connect(lambda: self.toggle(practice=True))
        self.kind.currentIndexChanged.connect(self.refresh)
        self.search.textChanged.connect(self.refresh)
        self.points.currentRowChanged.connect(self.select)
        self.locate.clicked.connect(self.show_point)
        self.points.itemActivated.connect(self.activate)
        self.refresh()

    def change_region(self):
        if self.worker is not None:
            self.worker.cancel.set()
        # 双图结果可以切到任一单图。超出已核范围时连同路段、模拟回执一起丢弃。
        if not set(self.regions()) <= {region for region, _ in self.results}:
            self.results.clear()
            self.report = None
        with QSignalBlocker(self.outcome):
            self.outcome.setCurrentIndex(0)
        self.refresh()

    def regions(self):
        region = self.region.currentData()
        return (region,) if region else tuple(REGIONS)

    def toggle(self, *, practice=False):
        if self.worker is not None:
            if practice:
                return
            self.worker.cancel.set()
            self.plan.setEnabled(False)
            self.summary.setText("正在停止模拟…" if self.worker.practice else "正在停止计算…")
            return
        if self.folder is None or not self.isVisible():
            return
        self.results.clear()
        self.report = None
        self.outcome.setCurrentIndex(0)
        self.refresh()
        self.worker = worker = EggCheck(self.folder, self.data, self.regions(), practice)
        self.region.setEnabled(False)
        self.locate.setEnabled(False)
        self.practice.setEnabled(False)
        self.plan.setText("停止模拟" if practice else "停止计算")
        self.summary.setText("正在准备三维网格…")
        worker.progress.connect(self.progress)
        worker.finished.connect(self.finished)
        worker.start()

    def progress(self, text):
        if self.worker is self.sender() and self.worker and not self.worker.cancel.is_set():
            self.summary.setText(text)

    def _checked_results(self, worker):
        """展示前核对整批目录、每条青线的归属和近地演练回执。"""
        rows = worker.outcome
        if not rows or egg_patrol.catalog(self.data) != self.catalog:
            return None
        expected = {(p.region, p.sid): p for p in self.catalog.points if p.region in self.regions()}
        results = {}
        for visit in rows:
            if type(visit) is not egg_routes.Visit or visit.kind not in (
                    egg_routes.NEAR, egg_routes.SCOUT, egg_routes.UNSEEN):
                return None
            region, sid = key = visit.point.region, visit.point.sid
            if key in results or expected.get(key) != visit.point:
                return None
            line = visit.route
            if line is not None and (visit.kind == egg_routes.UNSEEN or type(line) is not Route
                                     or line.region != region or line.key != f"egg-preview/{region}/{sid}"):
                return None
            results[key] = visit
        if results.keys() != expected.keys():
            return None
        if worker.practice:
            from src.kibo.egg_collection import Practice
            report = worker.report
            if (type(report) is not Practice or report.executable or report.picked
                    or report.visits != rows or len(set(report.simulated)) != len(report.simulated)
                    or any(key not in results or results[key].kind != egg_routes.NEAR for key in report.simulated)):
                return None
        return results

    def finished(self):
        worker = self.worker
        if not worker or self.sender() is not worker:
            return
        self.worker = None
        worker.deleteLater()
        self.region.setEnabled(True)
        self.plan.setEnabled(True)
        self.practice.setEnabled(True)
        error = worker.error
        if worker.cancel.is_set() or self.regions() != worker.args[2]:
            error = "已停止，未保存部分结果"
        elif not error:
            try:
                results = self._checked_results(worker)
            except (ValueError, AttributeError, TypeError):
                results = None
            if not results:
                error = "试算结果与当前蛋点目录不符"
            else:
                self.results = results
                self.report = worker.report
        self.refresh()
        if error:
            self.summary.setText(f"{error} · 未拾取")

    def set_compact(self, compact):
        for layout in (self.filters, self.columns):
            layout.setDirection(QBoxLayout.TopToBottom if compact else QBoxLayout.LeftToRight)
        self.points.setMaximumHeight(175 if compact else 16777215)

    def current(self):
        item = self.points.currentItem()
        if item is not None:
            key = item.data(Qt.UserRole)
            if not isinstance(key, (list, tuple)) or len(key) != 2:
                return None
            region, sid = key
            if type(region) is str and region in REGIONS and self.region.currentData() in (None, region):
                point = self.catalog.get(region, sid)
                if point and self.matches(point, item.text()):
                    return point
        return None

    def matches(self, point, title):
        kind = self.kind.currentIndex()
        text = self.search.text().strip().casefold()
        visit = self.results.get((point.region, point.sid))
        return ((not self.outcome.currentIndex() or visit and visit.kind == self.outcome.currentText())
                and (not kind or egg_patrol.renewable(point) == (kind == 1))
                and (text in title.casefold() or text in point.sid.casefold()))

    def refresh(self):
        region = self.region.currentData()
        counts = Counter(v.kind for (r, _), v in self.results.items() if not region or r == region)
        expected = sum(p.region in self.regions() for p in self.catalog.points)
        complete = bool(counts) and sum(counts.values()) == expected
        self.outcome.setEnabled(complete)
        if self.worker is None:
            self.plan.setText("算本图捡蛋路线" if region else "算一条捡蛋路线")
            self.practice.setText("模拟本图（不真捡）" if region else "模拟双图（不真捡）")
            if complete and self.report is not None:
                self.summary.setText(self.report.summary(region))
            elif complete:
                self.summary.setText(f"共 {expected} 处 · 近地候选 {counts[egg_routes.NEAR]} · "
                                     f"仅巡查 {counts[egg_routes.SCOUT]} · 无路线 {counts[egg_routes.UNSEEN]}"
                                     "  ｜  静态试算，未拾取")
            else:
                self.summary.setText(self.catalog.summary(region))
        previous = self.current()
        selected = 0
        with QSignalBlocker(self.points):
            self.points.clear()
            counts, rows = {}, []
            for point in self.catalog.points:
                key = point.region, point.name
                counts[key] = counts.get(key, 0)+1
                if region and point.region != region:
                    continue
                title = f"{point.name} · {REGIONS[point.region]} · 第 {counts[key]} 处"
                visit = self.results.get((point.region, point.sid))
                if visit:
                    title = f"{visit.kind}  ·  {title}"
                if not self.matches(point, title):
                    continue
                # 已算行程按趟、站排序。保留公开目录原编号，同名点切换筛选后仍可回查。
                rank = (egg_routes.NEAR, egg_routes.SCOUT, egg_routes.UNSEEN)
                key = ((rank.index(visit.kind), tuple(REGIONS).index(point.region), visit.trip, visit.number)
                       if visit and complete else (0,))
                rows.append((key, point, title))
            for _, point, title in sorted(rows, key=lambda row: row[0]):
                if point is previous:
                    selected = self.points.count()
                item = QListWidgetItem(title)
                item.setToolTip(f"{title} · {point.sid}")
                item.setData(Qt.UserRole, (point.region, point.sid))
                self.points.addItem(item)
            self.points.setCurrentRow(selected if self.points.count() else -1)
        self.count.setText(f"显示 {self.points.count()}/{expected} 处")
        self.select()

    def select(self):
        point = self.current()
        self.selected = point
        self.locate.setEnabled(self.worker is None and point is not None and callable(self.open_map))
        visit = self.results.get((point.region, point.sid)) if point else None
        self.preview.route = visit.route if visit else None
        self.preview.focus_point = (point.region, point.x, point.y) if point else None
        self.preview.setVisible(point is not None)
        self.preview.update()
        if point is None:
            self.detail.setText("没有匹配的蛋点。试试其他名称或切换地图。")
            return
        kind = "会刷新的蛋窝" if egg_patrol.renewable(point) else "固定蛋点"
        note = "粉圈标出目录位置，当前是否有蛋需在游戏内确认。"
        if visit:
            note = f"{visit.kind} · {visit.reason or '待核触地和交互'}"
            if self.report and (point.region, point.sid) in self.report.simulated:
                note = "两帧交互、模拟获得与背包 +1 一致，仅演练"
            if visit.station:
                label = "近地" if visit.kind == egg_routes.NEAR else "巡查"
                note += f"\n{visit.station} · {label}第 {visit.trip} 趟 · {visit.number}/{visit.total} 处"
            if visit.route:
                where = "巡查位" if visit.kind == egg_routes.SCOUT else "接近点"
                label = "末段" if visit.clipped else "路段"
                note += f"\n青线到{where}，{label} {visit.route.metres:.1f} 米。粉圈为蛋点。"
        self.detail.setText(f"{point.name} · {kind} · {point.sid}\n{note}")

    def activate(self, item):
        if item is self.points.currentItem():
            self.show_point()

    def show_point(self):
        point = self.current()
        visit = self.results.get((point.region, point.sid)) if point else None
        route = visit.route if visit else None
        if (self.worker is None and self.isVisible() and callable(self.open_map) and point is not None
                and point is self.selected
                and self.preview.route is route
                and self.preview.focus_point == (point.region, point.x, point.y)):
            self.open_map(route, point)
