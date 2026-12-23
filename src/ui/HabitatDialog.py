"""每日特殊寻踪和指定群落循环。两个任务分开选择，预检不改变现场。"""
from dataclasses import dataclass, replace
from math import dist
from pathlib import Path
from threading import Event
import time

from PySide6.QtCore import QEvent, QSignalBlocker, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QHideEvent
from PySide6.QtWidgets import (QApplication, QBoxLayout, QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel,
                               QLineEdit, QListWidget, QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from src.kibo import daily_search
from src.kibo.capture_cards import CARD_NOTICE
from src.kibo.habitat_patrol import Targets, rehearse, rehearse_arrivals
from src.kibo.kibo_marks import is_confirmed, is_likely
from src.kibo.lineage import GroupTarget, SPECIES, attackable
from src.kibo.map_service import MapService
from src.kibo.patrol import DATA, Hold, PROJECTIONS, REGIONS, Route
from src.kibo.patrol_mesh.apc_entry import PreviewTrack
from src.kibo.patrol_mesh.apc_flight import coordinate
from src.kibo.patrol_mesh.apc_session import FieldReport
from src.kibo.susu import SusuPoint
from src.ui.floating import main_window

REMOTE, WALK = 7, 8
WALK_NOTICE = "试走会真实移动角色，去程和回程各约 4.85 米，可随时停止。"
WALK_VALID_SECONDS = 120.
FIELD_STYLE = """
    QPushButton:enabled {background: #08766f; color: white; border: none; border-radius: 6px;
                        padding: 7px 10px; font-weight: 600;}
    QPushButton:hover {background: #075f5a;}
    QPushButton:pressed {background: #094d49;}
"""
STOP_STYLE = """
    QPushButton:enabled {background: #ad362e; color: white; border: none; border-radius: 6px;
                        padding: 7px 16px; font-weight: 600;}
    QPushButton:hover {background: #952d26;}
"""


@dataclass(frozen=True)
class _WalkOffer:
    field: FieldReport
    targets: Targets
    regions: tuple[str, ...]
    project: Path | str
    folder: Path
    day: str
    checked_at: float

    def fresh(self: "_WalkOffer") -> bool:
        return 0 <= time.monotonic() - self.checked_at < WALK_VALID_SECONDS


class SurveyThread(QThread):
    progress = Signal(str)
    ready = Signal(object)
    failed = Signal(str)

    def __init__(self, plan, regions, *, mode="survey", project=None, targets=None, selection=None):
        super().__init__(QApplication.instance())
        self.plan = plan
        self.regions = regions
        self.mode = mode
        self.project = project
        self.targets = targets
        self.selection = selection
        self.field_folder = plan.folder if mode in ("field", "selected") else None
        self.offer: _WalkOffer | None = None
        self.walk_outcome: str | None = None
        self.check_day = daily_search.game_day() if mode in ("field", "selected") else None
        if mode == "try_walk" and type(selection) is _WalkOffer:
            self.check_day = selection.day
        self.invalidated = False
        self.cancel = Event()
        QApplication.instance().aboutToQuit.connect(self.shutdown)

    def shutdown(self):
        from src.ui.worker_exit import stop_worker
        stop_worker(self)

    def _walk_stopped(self: "SurveyThread") -> bool:
        if self.cancel.is_set():
            return True
        if self.invalidated or self.check_day != daily_search.game_day():
            self.cancel.set()
        return self.cancel.is_set()

    def run(self):
        try:
            if self.mode == "survey":
                results = daily_search.check_survey(self.selection, self.plan, self.cancel.is_set,
                        lambda trial: self.progress.emit(f"已复核 {trial.name}，正在检查后续路线…"))
            elif self.mode == "remote":
                results = self.plan.remote(self.regions, self.cancel.is_set, self.progress.emit)
            elif self.mode == "drawn":
                results = daily_search.check_drawn(self.plan.folder, self.selection,
                                                   self.cancel.is_set, self.progress.emit)
            elif self.mode == "round":
                from src.kibo.habitat_round import rehearse_round
                results = rehearse_round(self.selection, self.targets, stopped=self.cancel.is_set,
                                          progress=self.progress.emit)
            elif self.mode == "cycle":
                from src.kibo.habitat_cycle import rehearse_cycle
                results = rehearse_cycle(self.selection, self.targets, stopped=self.cancel.is_set,
                                          progress=self.progress.emit)
            elif self.mode == "try_walk":
                from src.kibo.camera import try_walk_segment

                offer = self.selection
                if type(offer) is not _WalkOffer or self._walk_stopped():
                    return
                if not offer.fresh():
                    raise Hold("现场核对已过期")
                results = try_walk_segment(offer.project, offer.folder, offer.field, offer.targets,
                                           stopped=self._walk_stopped, progress=self.progress.emit)
                if self._walk_stopped():
                    return
                if type(results) is not str or not results.strip():
                    raise Hold("未收到试走结果，请重新核对")
                self.walk_outcome = results
            else:
                from src.kibo.patrol_mesh.apc_session import check, check_menu, describe

                if self.mode in ("air", "example"):
                    from src.kibo.patrol_mesh.apc_session import example_route
                    from src.kibo.patrol_mesh.apc_session import target_air_route
                    run = target_air_route if self.mode == "air" else example_route
                    report = run(self.plan.folder, self.selection, self.targets,
                                 stopped=self.cancel.is_set, progress=self.progress.emit)
                    results = report.summary(), report
                elif self.mode == "walk":
                    from src.kibo.patrol_mesh.apc_session import example_routes
                    results = example_routes(self.plan.folder, self.selection, self.targets,
                                             stopped=self.cancel.is_set, progress=self.progress.emit)
                elif self.mode == "cards":
                    results = check_menu(self.project, stopped=self.cancel.is_set,
                                         progress=self.progress.emit, compare=True)
                elif self.mode in ("selected", "field"):
                    evidence, report = check(self.project, folder=self.field_folder, regions=self.regions,
                                             targets=self.targets, selection=self.selection, stopped=self.cancel.is_set,
                                             progress=self.progress.emit)
                    if (type(report) is FieldReport and type(report.point) is SusuPoint
                            and type(report.route) is Route and report.route.key == "field-preview"
                            and report.point.region == evidence.get("region") and report.example is None):
                        # 与现场登记使用相同步长和同一原始报告。旧式报告仍可单独看图。
                        try:
                            PreviewTrack(report.route, report.point)
                        except Hold:
                            pass
                        else:
                            self.offer = _WalkOffer(report, self.targets, self.regions, self.project,
                                                    self.field_folder, self.check_day, time.monotonic())
                    results = describe(evidence, report), report
                else:
                    raise Hold("未知核对方式")
            if not self.cancel.is_set():
                self.ready.emit(results)
        except Exception as error:
            if self.mode in ("survey", "remote", "walk", "example", "air", "drawn", "round", "cycle"):
                reason = str(error) if isinstance(error, ValueError) else "请核对本机地图和三维资源"
            else:
                reason = str(error) if isinstance(error, Hold) else "请检查原生子会话、游戏画面和本机资源"
            prefix = "试走中止" if self.mode == "try_walk" else "复核中止"
            message = f"{prefix} · {reason}"
            if self.mode == "try_walk":
                self.walk_outcome = message
            self.failed.emit("已停止，未保存部分结果" if self.cancel.is_set() else message)


class HabitatDialog(QDialog):
    mode_changed = Signal(bool)

    def __init__(self, parent, plan, preview, *, session_project=None, embedded=False, locate=None):
        super().__init__(parent)
        self.compact = False
        self.embedded = embedded
        if embedded:
            self.setWindowFlags(Qt.Widget)
        self.setWindowTitle("奇波寻踪")
        self.resize(1050, 720)
        self.plan = plan
        self.cycling = False
        self._choices = {}
        self.drawn = None
        self.checked_drawing = self.checked_network = None
        self._short_batch = None
        self._line_index = {}
        self._drawn_error = ""
        self._preset_counts = {}
        self.numbers = {}
        counts = {}
        for row in plan.assignments:
            p = row.point
            identity = p.region, p.name
            counts[identity] = counts.get(identity, 0)+1
            self.numbers[p.region, p.sid] = counts[identity]
        self.session_project = session_project or DATA.parent
        self.worker = None
        self.field = None
        self._walk_offer: _WalkOffer | None = None
        self.walk_results = {}
        self.open_map = locate
        self.trials = {}
        self.shortcuts = {}
        self.nearby = {}
        self.remote = {}
        self.remote_checked = False
        self.preview = preview
        layout = QVBoxLayout(self)
        if embedded:
            layout.setContentsMargins(0, 0, 0, 0)
        self.controls = QWidget()
        self.top = top = QHBoxLayout(self.controls)
        top.setContentsMargins(0, 0, 0, 0)
        self.region = QComboBox()
        self.region.setAccessibleName("任务地图")
        self.region.addItem("两张地图", "")
        for key, name in REGIONS.items():
            self.region.addItem(name, key)
        self.species = QComboBox()
        self.species.addItem("请选择普通目标", "")
        codes = set()
        for row in plan.assignments:
            try:
                codes.update(GroupTarget.select(row.point).ids)
            except ValueError:
                continue
        for code in sorted(filter(attackable, codes), key=lambda code: (SPECIES[code][0], code)):
            self.species.addItem(f"{SPECIES[code][0]} · {code}", code)
        self.family = QCheckBox("包含同源形态")
        self.family.setToolTip("同源形态就是它的进化前后形态。勾上后，这些形态住的地方也一起列出来。")
        self.family.setChecked(True)
        self.site = QComboBox()
        self.site.setMinimumWidth(125)
        self.site.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.site.setMinimumContentsLength(10)
        self.species.setToolTip("只模拟指定普通目标的单体击杀。遇到特殊奇波优先模拟捕捉，疑似特殊时停手。")
        self.species.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.species.setMinimumContentsLength(10)
        self.source = QComboBox()
        self.source.addItems(["预设路线", "大地图自画路线"])
        self.source.setAccessibleName("每日特殊寻踪路线来源")
        self.draw = QPushButton("去大地图画线")
        self.draw.setToolTip("画线后回到寻踪，按所选地图逐条检查。画的线会留着，下次打开还在。")
        self.draw.clicked.connect(self.draw_map)
        self.marks = QPushButton("查看今日标记")
        self.marks.setToolTip("在大地图查看已确认的今日特殊奇波，疑似线索单独显示。")
        self.marks.clicked.connect(self.show_marks)
        self.species_label = QLabel("普通目标")
        targets = QHBoxLayout()
        targets.addWidget(self.region)
        targets.addWidget(self.species_label)
        targets.addWidget(self.species, 1)
        targets.addWidget(self.source, 1)
        details = QHBoxLayout()
        details.addWidget(self.family)
        details.addWidget(self.site, 1)
        details.addWidget(self.draw)
        details.addWidget(self.marks)
        top.addLayout(targets, 3)
        top.addLayout(details, 2)
        layout.addWidget(self.controls)
        self.scope = QLabel()
        self.scope.setWordWrap(True)
        self.scope.setStyleSheet("background: #dff3ea; color: #07574f; padding: 10px; border-radius: 6px")
        layout.addWidget(self.scope)
        self.filter_row = QWidget()
        self.filters = QHBoxLayout(self.filter_row)
        self.filters.setContentsMargins(0, 0, 0, 0)
        fields = QHBoxLayout()
        results = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("查找名称或栖息地编号，如 驮驮龙 #02")
        self.search.setAccessibleName("查找名称或群落编号")
        self.filter = QComboBox()
        self.filter.addItems(["全部栖息地", "指定普通目标", "小段路线模拟通过", "暂无路线", "物种待核", "近距候选", "指定目标可近距",
                              "远端往返试算", "步行候选"])
        self.lines = QComboBox()
        self.lines.setAccessibleName("按起点选择独立短线")
        self.lines.setMinimumContentsLength(12)
        self.lines.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.lines.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.lines.setToolTip("先选独立起点，再按站号查看沿途栖息地。小段路线之间没有连接路线。")
        self.lines.currentIndexChanged.connect(self.refresh)
        self.lines.hide()
        self.nearest = QPushButton("最近入口")
        self.nearest.setToolTip("按当前已开启的 PC 定位，在本区筛选结果中找最近的小段路线起点。只比较直线距离。")
        self.nearest.clicked.connect(self._nearest_entry)
        self.nearest.hide()
        self.count = QLabel()
        self.examples = QComboBox()
        self.examples.setToolTip("选一条公开路线，用本机三维地形计算。会显示对应栖息地，不连接游戏。")
        self.examples.setAccessibleName("试算公开示例路线")
        self.examples.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.examples.setMinimumContentsLength(5)
        self.examples.activated.connect(self.example_chosen)
        self.foot_button = QPushButton("预览步行首段")
        self.foot_button.setToolTip("查看起点、折返点和栖息地。已开启同区定位时显示实时直线距离，不控制游戏。")
        self.foot_button.clicked.connect(self.preview_foot)
        self.foot_button.hide()
        fields.addWidget(self.search, 1)
        fields.addWidget(self.filter)
        results.addWidget(self.examples)
        results.addWidget(self.lines, 1)
        results.addWidget(self.nearest)
        results.addWidget(self.foot_button)
        self.splitter_space = QWidget()
        self.splitter_space.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        results.addWidget(self.splitter_space, 1)
        results.addWidget(self.count)
        self.filters.addLayout(fields, 1)
        self.filters.addLayout(results, 1)
        layout.addWidget(self.filter_row)
        self.columns = columns = QHBoxLayout()
        self.groups = QListWidget()
        self.groups.setUniformItemSizes(True)
        self.groups.setMinimumHeight(126)
        self.groups.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.groups.setStyleSheet("QListWidget::item {padding: 8px 10px; border-radius: 5px}"
                                  "QListWidget::item:hover {background: rgba(32, 151, 140, 24)}"
                                  "QListWidget::item:selected {background: #d7efea; color: #07574f;"
                                  "border-left: 3px solid #08766f; font-weight: 600}")
        columns.addWidget(self.groups, 5)
        self.detail_panel = QWidget()
        side = QVBoxLayout(self.detail_panel)
        side.setContentsMargins(0, 0, 0, 0)
        self.description = QLabel()
        self.description.setTextFormat(Qt.PlainText)
        self.description.setWordWrap(True)
        self.description.setMinimumHeight(53)
        side.addWidget(self.preview, 1)
        side.addWidget(self.description)
        self.card_notice = QLabel()
        self.card_notice.setWordWrap(True)
        marking = QHBoxLayout()
        self.mark_button = QPushButton("开启自动标记")
        self.mark_button.setToolTip("通过 PC 子会话开启大地图只读定位。自行跑图时，确认的特殊奇波会自动标到地图上。"
                                    "与大地图共用定位，切页后继续，退出软件后停止。")
        self.mark_button.clicked.connect(self._start_marking)
        marking.addWidget(self.card_notice, 1)
        marking.addWidget(self.mark_button)
        side.addLayout(marking)
        self.more = QHBoxLayout()
        self.network = QPushButton("查看所属整线")
        self.network.setToolTip("查看公共路线和其他观察点，不改变当前栖息地或目标。")
        self.network.clicked.connect(self.show_network)
        self.air_button = QPushButton("算算能不能飞到")
        self.air_button.setToolTip("在电脑里算一算：从附近飞到这处栖息地再飞回来行不行。只是计算，不操作游戏。")
        self.air_button.clicked.connect(lambda: self.run_check("air"))
        self.more.addWidget(self.air_button)
        self.more.addWidget(self.network)
        self.next_stop = QPushButton("下一站")
        self.next_stop.setToolTip("只查看本条小段路线的下一站，不跳站、不移动角色。")
        self.next_stop.clicked.connect(self._next_stop)
        self.next_stop.hide()
        self.more.addWidget(self.next_stop)
        side.addLayout(self.more)
        commands = QHBoxLayout()
        self.locate = QPushButton("查看立体地图")
        self.locate.setVisible(locate is not None)
        if locate is not None:
            self.locate.clicked.connect(self.locate_current)
        commands.addWidget(self.locate)
        self.try_walk_button = QPushButton("试走往返")
        self.try_walk_button.setStyleSheet(FIELD_STYLE)
        self.try_walk_button.setAutoDefault(False)
        self.try_walk_button.setToolTip(WALK_NOTICE + "每次试走后都要重新核对当前位置。")
        self.try_walk_button.setAccessibleDescription(WALK_NOTICE)
        self.try_walk_button.clicked.connect(self._try_walk)
        self.try_walk_button.hide()
        commands.addWidget(self.try_walk_button)
        self.practice = QPushButton("模拟两轮循环")
        self.practice.setToolTip("仅针对列表中选中的一个栖息地。模拟会快进 10 分钟，检查第二轮的特殊优先保护。")
        self.practice.clicked.connect(lambda: self.run_check("cycle"))
        commands.addWidget(self.practice)
        side.addLayout(commands)
        columns.addWidget(self.detail_panel, 6)
        layout.addLayout(columns, 1)
        self.actions = actions = QHBoxLayout()
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        self.run_button = QPushButton("检查全部路线")
        self.run_button.setToolTip("把所有预设路线在电脑里用三维地形检查一遍，看会不会撞山或落水。只是计算，不操作游戏。")
        self.run_button.clicked.connect(lambda: self.run_check(self.primary_mode()))
        self.selected_button = QPushButton("核对现场")
        self.selected_button.setStyleSheet(FIELD_STYLE)
        self.selected_button.setToolTip("核对当前选中的栖息地、角色位置和往返地形。请保持角色静止。")
        self.selected_button.clicked.connect(lambda: self.run_check("selected"))
        self.live_button = QPushButton("核对最近")
        self.live_button.setToolTip("请保持角色静止，核对当前地图中最近的匹配栖息地和往返地形。")
        self.live_button.clicked.connect(lambda: self.run_check("field"))
        self.cards_button = QPushButton("核对星结卡")
        self.cards_button.setToolTip("先按 G 打开星结卡。看到提示后，将鼠标移到左侧卡栏，滚轮翻一格。"
                                     "不翻页只核对本屏，不会自动切卡或投掷。")
        self.cards_button.clicked.connect(lambda: self.run_check("cards"))
        self.close_after_check = False
        actions.addWidget(self.status, 1)
        checks = QHBoxLayout()
        checks.addWidget(self.selected_button)
        checks.addWidget(self.live_button)
        checks.addWidget(self.cards_button)
        checks.addWidget(self.run_button)
        actions.addLayout(checks)
        layout.addLayout(actions)
        self.region.currentIndexChanged.connect(self.change_region)
        self.species.currentIndexChanged.connect(self._species_changed)
        self.source.currentIndexChanged.connect(self.refresh)
        self.family.toggled.connect(self.reset_sites)
        self.site.currentIndexChanged.connect(self.refresh)
        self.search.textChanged.connect(self.refresh)
        self.filter.currentIndexChanged.connect(self.refresh)
        self.groups.currentRowChanged.connect(self.show_group)
        self._configure_mode()
        self.change_region()
        self.day_check = QTimer(self)
        self.day_check.setInterval(1000)
        self.day_check.timeout.connect(self._check_day)
        self.day_check.timeout.connect(self._mark_status)
        self.day_check.start()

    @property
    def custom(self):
        return not self.cycling and self.source.currentIndex() == 1

    def _configure_mode(self):
        for item in (self.species_label, self.species, self.family, self.site, self.practice):
            item.setVisible(self.cycling)
        self.source.setVisible(not self.cycling)
        self.draw.setVisible(not self.cycling and callable(self.open_map))
        self.marks.setVisible(not self.cycling and callable(self.open_map))
        self.mark_button.setVisible(not self.cycling and callable(self.open_map) and not getattr(self,"offline",False))
        for i in (1, 6):
            self.filter.model().item(i).setEnabled(self.cycling)
        if self.cycling:
            self.card_notice.setText(CARD_NOTICE + " 按 G 打开，按提示在左侧卡栏用滚轮翻页。")
            self.card_notice.setStyleSheet("background: #fff1d6; color: #714300; padding: 8px; border-radius: 6px")
        else:
            self.card_notice.setText("只标记特殊奇波，不攻击、不投卡。不会使用彩色星结卡。")
            self.card_notice.setStyleSheet("color: #186965; background: #e7f4f2; padding: 8px; border-radius: 6px")

    def _species_changed(self):
        if self.species.currentData() and not self.cycling:
            self.switch_mode(True, species=self.species.currentData())
        else:
            self.reset_sites()

    def switch_mode(self, cycling, *, species=None):
        if self.worker is not None:
            self.status.setText("请先停止当前检查，或等检查完成后再切换。")
            return
        if self.cycling == cycling:
            return
        self._choices[self.cycling] = (
            self.region.currentIndex(), self.filter.currentIndex(), self.search.text(),
            self.species.currentData(), self.family.isChecked(), self.site.currentData(), self.current_point())
        self.cycling = cycling
        region, mode, text, code, family, site, point = self._choices.get(
            cycling, (0, 0, "", "", True, (), None))
        with (QSignalBlocker(self.region), QSignalBlocker(self.species), QSignalBlocker(self.family),
              QSignalBlocker(self.search), QSignalBlocker(self.filter)):
            self.region.setCurrentIndex(region)
            self.species.setCurrentIndex(max(0, self.species.findData((species or code) if cycling else "")))
            self.family.setChecked(family)
            self.search.setText(text)
            self.filter.setCurrentIndex(mode)
        self._configure_mode()
        self.change_region()
        if cycling and site and species is None:
            self.site.setCurrentIndex(next((i for i in range(self.site.count()) if self.site.itemData(i) == site), -1))
        if point and species is None and not self.custom:
            for i, row in enumerate(self.visible_rows):
                if row.point == point:
                    self.groups.setCurrentRow(i)
                    break
        self.mode_changed.emit(cycling)

    def _map_page(self):
        from src.ui.MapTab import MapTab
        window = main_window(self)
        pages = getattr(window, "_pages", {})
        if not callable(getattr(window, "switch_to", None)):
            return None
        return next((p for p in pages.values() if isinstance(p, MapTab)), None)

    def _start_marking(self):
        self._mark_status(start=True)

    def _today_marks(self, service: MapService | None) -> daily_search.DailyMarkSummary | None:
        region = self.region.currentData() or None
        try:
            if service is None:
                raise Hold("大地图服务不可用")
            with service._lock:
                day = service._check_day()
                if not day:
                    raise Hold("游戏日待核对")
                rows = [m for m in service.kibo_marks.marks(region, include_suspect=True) if is_confirmed(m) or is_likely(m)]
                summary = daily_search.daily_mark_summary(rows, region=region, now=service.clock())
                if summary.day != day:
                    raise Hold("标记已换日")
        except (AttributeError, KeyError, TypeError, ValueError, OSError, OverflowError, RuntimeError):
            self.marks.setText("查看今日标记")
            self.marks.setToolTip("今日标记暂时无法核对，请检查北京时间及大地图。")
            return None
        scope = REGIONS[region] if region else "双图"
        self.marks.setText(f"今天看到 {summary.confirmed} 只" + (f"，可能还有 {summary.suspect} 只" if summary.suspect else ""))
        self.marks.setToolTip(f"{scope}今天的特殊奇波，凌晨 4 点换一批。点一下在大地图上看。")
        return summary

    def _mark_status(self, *, start: bool = False) -> None:
        if (self.cycling or not self.isVisible() or self.mark_button.isHidden()
                or getattr(self, "offline", False) or not callable(self.open_map)):
            return
        if self.worker is not None:
            self.mark_button.setEnabled(False)
            return
        tab = self._map_page()
        if self._today_marks(getattr(tab, "service", None)) is None:
            self.mark_button.setEnabled(False)
            self.mark_button.setText("标记待核对")
            self.card_notice.setText(self.marks.toolTip())
            if start:
                self.status.setText(self.marks.toolTip())
            return
        try:
            active, message = tab.daily_marking(start=start)
        except (RuntimeError, ValueError, OSError, TypeError, AttributeError):
            active, message = False, "识别不可用，请在大地图检查定位"
        self.mark_button.setText("标记已开启" if active else "开启自动标记")
        self.mark_button.setEnabled(not active)
        self.card_notice.setText("只标记特殊奇波，不攻击、不投卡。不会使用彩色星结卡。"
                                 if message == "未开启定位" else message + " · 不攻击、不投卡。")
        if start:
            self.status.setText("你自己跑图就行，看到了会记下来，换到别的页也照记。点「今天看到几只」能在地图上看。"
                                if active else message)

    def show_marks(self) -> None:
        tab = self._map_page()
        if self.worker or self.cycling or tab is None:
            return
        region = self.region.currentData() or None
        summary = self._today_marks(getattr(tab, "service", None))
        if summary is None:
            self.status.setText(self.marks.toolTip())
            return
        if not summary.total:
            self.status.setText("这张图今天还没看到特殊奇波。")
            return
        tab.finish_preview(returning=True)
        tab.draw_route.setChecked(False)
        if tab.service.worker is None:
            tab._set_public(True)
        tab.relief_button.setChecked(False)
        main_window(self).switch_to(tab)
        tab._refresh_marks()
        tab.focus_today(region)

    def guidance_for(self, route, point):
        if (self.cycling or self.worker is not None or not route
                or getattr(self, "offline", False) or route.region not in self.regions):
            return None
        try:
            if (route.preview_kind == "network-preview" and point == self.current_point()
                    and self._line_at(point) and self._short_batch is not None):
                return daily_search.Guide.whole(self.checked_network, self._short_batch, route, point)
            if route != self.preview.route:
                return None
            if self.custom and self.checked_drawing is self.drawn and self.drawn:
                item = next((s for s in self.drawn.sections if s.route == route), None)
                return daily_search.Guide(self.drawn, item)
            if not self.custom and self.checked_network and point and point == self.current_point():
                trial = self.shortcuts.get((point.region,point.sid))
                item = daily_search.short_section(trial, point)
                if item.route == route:
                    return daily_search.Guide(self.checked_network, item)
        except (OSError, ValueError, TypeError, IndexError, AttributeError):
            pass
        return None

    def draw_map(self):
        tab = self._map_page()
        if self.worker or self.cycling or tab is None:
            return
        region = self.region.currentData()
        if not region:
            index = self.groups.currentRow()
            if self.custom and 0 <= index < len(self.regions):
                region = self.regions[index]
            else:
                region = tab.canvas.region if tab.canvas.region in self.regions else self.regions[0]
        self.source.setCurrentIndex(1)
        if tab.begin_sketch(region):
            self.groups.setCurrentRow(self.regions.index(region))
        else:
            self.status.setText("大地图暂不可画线，请先结束当前任务或选择对应区域。")

    def show_network(self):
        i = self.groups.currentRow()
        if self.worker or self.custom or not callable(self.open_map) or not self.current_point():
            return
        row = self.visible_rows[i]
        try:
            line = self._line_at(row.point)
            if line:
                if not self._check_day():
                    return
                if line not in daily_search.shortlist(self.checked_network, self._short_batch):
                    raise Hold("短线与当前计划不符")
                route = line.trial.alternative
                route = replace(route, key=f"network-preview/{route.region}/{route.key}")
            else:
                route = daily_search.assigned_route(self.plan, row, whole=True)
        except (Hold, KeyError, AttributeError, TypeError, IndexError, OSError):
            self.status.setText("观察点与栖息地不一致，无法查看整线。")
            return
        self.open_map(route, row.point)

    def locate_current(self):
        if self.worker or not callable(self.open_map) or not self._check_day():
            return
        if self.custom:
            if self.drawn and self.preview.route is not None:
                try:
                    self.drawn.check_current()
                except Hold:
                    self.refresh()
                    return
                self.open_map(self.preview.route)
        else:
            point = self.current_point()
            if point is not None and self.preview.focus_point == (point.region, point.x, point.y):
                self.open_map(self.preview.route, point)

    def showEvent(self, event):
        super().showEvent(event)
        self._check_day()
        self._mark_status()
        if self.custom and self.worker is None:
            try:
                if self.drawn is None:
                    self.refresh()
                else:
                    self.drawn.check_current()
            except Hold:
                self.refresh()

    def hideEvent(self: "HabitatDialog", event: QHideEvent) -> None:
        if self.worker is not None and self.worker.mode in ("field", "selected", "try_walk"):
            self.worker.invalidated = True
            self.worker.cancel.set()
        if self._walk_offer is not None:
            self.clear_field()
        super().hideEvent(event)

    def _check_day(self):
        drawing = self.drawn or self.checked_drawing
        offer = self._walk_offer
        check_day = getattr(self.worker, "check_day", None)
        if self.checked_network is None and drawing is None and offer is None and check_day is None:
            return True
        day = daily_search.game_day()
        expired_field = ((check_day is not None and check_day != day)
                         or (offer is not None and offer.day != day))
        if offer is not None and not self._walk_current(offer):
            self.clear_field()
            self.status.setText("现场核对已失效，请保持角色静止，再点「核对现场」。")
        if check_day is not None and getattr(self, "offline", False):
            self.worker.invalidated = True
            self.worker.cancel.set()
        expired_network = self.checked_network is not None and self.checked_network.day != day
        expired_drawing = drawing is not None and drawing.day != day
        if expired_network:
            self._clear_survey()
        if expired_drawing:
            self.drawn = self.checked_drawing = None
        if not expired_field and not (expired_drawing if self.custom else expired_network):
            return True
        if self.worker is not None:
            self.worker.invalidated = True
            self.worker.cancel.set()
            self.preview.route = None
            self.preview.update()
            self._expired_check = True
        if self.worker is None:
            self.refresh()
            self.status.setText("北京时间 04:00 已刷新，请重新核对当前位置。" if expired_field else
                                "北京时间 04:00 已刷新，保留画线草稿，请重新预检。" if self.custom else
                                "北京时间 04:00 已刷新，短线结果已清空，请重新预检。")
        return False

    def _clear_survey(self: "HabitatDialog", *, rechecking: bool = False) -> None:
        self.checked_network = None
        self.trials.clear()
        self._set_lines(())
        self.nearby.clear()
        # 同范围重查时保留筛选意图。短线和近距依赖预检，远端与步行另有试算入口。
        if not rechecking and self.filter.currentIndex() in (2, 5, 6):
            with QSignalBlocker(self.filter):
                self.filter.setCurrentIndex(0)

    def _set_lines(self, lines, batch=None):
        self._short_batch = batch
        self._line_index.clear()
        self.shortcuts.clear()
        with QSignalBlocker(self.lines):
            self.lines.clear()
            self.lines.addItem(f"全部短线 · {len(lines)} 条", None)
            for i, line in enumerate(lines, 1):
                title = f"{i:02} · {line.entry} · {line.metres:.0f} 米"
                self.lines.addItem(title, i)
                self.lines.setItemData(i, f"{line.trial.name} · {title} · {len(line.groups)} 站 · {line.count} 处", Qt.ToolTipRole)
                for number, group in enumerate(line.groups, 1):
                    for sid in group:
                        key = line.region, sid
                        self._line_index[key] = (i, line, number)
                        self.shortcuts[key] = line.trial

    def _nearest_entry(self):
        if (self.worker is not None or self.cycling or self.custom or self.filter.currentIndex() != 2
                or self.lines.currentIndex() != 0 or getattr(self, "offline", False)
                or self._short_batch is None or not self._check_day()):
            return
        from src.kibo.map_service import MapService
        from src.kibo.patrol_mesh.apc_entry import current_fix, snapshot
        from src.kibo.special_alerts import SpecialAlerts
        try:
            svc = MapService.running()
            if svc is None:
                raise Hold("请先到大地图开启定位，再查找最近入口。")

            def checked_fix():
                alerts = svc.special_alerts
                banner = alerts.view() if isinstance(alerts, SpecialAlerts) else None
                if (svc.worker is None or svc.restart_requested or svc._pending_locator_reset is not None
                        or svc.state().notice or (banner and banner.pause_requested)):
                    raise Hold("定位重置或有特殊提示，暂停查找入口。")
                return snapshot(svc)

            with svc._lock:
                worker, fix = svc.worker, checked_fix()
            number, point, gap = daily_search.nearest_entry(
                self.checked_network, self._short_batch, fix, fix.generation,
                (row.point for row in self.visible_rows), now=time.time())
            # 复核路网文件期间允许定位线程继续工作，选择前再核对原帧和特殊提示。
            if not self._check_day():
                return
            if svc is not MapService.running():
                raise Hold("定位已重启，请重新核对。")
            with svc._lock:
                if (svc.worker is not worker or checked_fix() != fix
                        or not current_fix(fix, point.region, svc.generation, time.time())
                        or self._line_index[point.region, point.sid][0] != number):
                    raise Hold("定位或短线清单已变化，请重新核对。")
            self.lines.setCurrentIndex(number)
            self.groups.setCurrentRow(next(i for i, row in enumerate(self.visible_rows) if row.point == point))
            self.status.setText(f"入口图标直线距离约 {gap:.0f} 米。请自行确认到达路径和实际落点。")
        except (Hold, OSError, TypeError, AttributeError, KeyError, IndexError, StopIteration) as error:
            self.status.setText(str(error) if isinstance(error, Hold) else "定位或路线已变化，请重新核对。")

    def _line_at(self, point):
        if point and not self.cycling and not self.custom and self.filter.currentIndex() == 2:
            entry = self._line_index.get((point.region, point.sid))
            if entry:
                return entry[1]

    def _next_stop(self):
        if self.worker or not self._check_day():
            return
        point = self.current_point()
        line = self._line_at(point)
        if line is None or self.preview.focus_point != (point.region, point.x, point.y):
            return
        n = self._line_index[point.region, point.sid][2]
        if n >= len(line.groups):
            return
        for pos, row in enumerate(self.visible_rows):
            if row.point.region == line.region and row.point.sid in line.groups[n]:
                self.groups.setCurrentRow(pos)
                self.groups.scrollToItem(self.groups.currentItem())
                return
        self.status.setText("下一站不在当前筛选范围，请清除搜索条件后查看。")

    def _refresh_drawn(self):
        self.clear_field()
        previous = self.groups.currentItem()
        selected = previous.data(Qt.UserRole) if previous is not None else None
        self.visible_rows = []
        self.drawn = None
        self._drawn_error = ""
        try:
            self.drawn = daily_search.drawn_plan(self.regions)
        except Hold as exc:
            self._drawn_error = str(exc)
        if self.drawn == self.checked_drawing:
            # 保留已复核的同一份快照，切换列表不丢失指路，编辑或换日立即作废。
            self.drawn = self.checked_drawing
        else:
            self.checked_drawing = None
        with QSignalBlocker(self.groups):
            self.groups.clear()
            for region in self.regions:
                route = self._drawn_route(region)
                detail = f"{len(route.points)} 点 · {route.metres:.1f} 米" if route else "未就绪"
                self.groups.addItem(f"{REGIONS[region]}    {detail}")
                self.groups.item(self.groups.count()-1).setData(Qt.UserRole, region)
            current = (self.regions.index(selected) if selected in self.regions else
                       next((i for i, r in enumerate(self.regions) if self._drawn_route(r)), 0))
            self.groups.setCurrentRow(current)
        self.scope.setText("自画路线 · 北京时间 04:00 刷新特殊标记\n"
                           + (self.drawn.summary() if self.drawn else self._drawn_error))
        self.status.setText("逐图检查原画线，不连接两个区域。画的线会留着，下次打开还在，也可在「自定义路线」页中保存。")
        self.show_group(current)
        if self.worker is None:
            self._button_label()

    def _drawn_route(self, region):
        if self.drawn:
            return next((s.route for s in self.drawn.sections if s.route.region == region), None)

    def _show_drawn(self, index):
        region = self.regions[index] if 0 <= index < len(self.regions) else None
        route = self._drawn_route(region)
        self.preview.route = route
        self.preview.focus_point = None
        self.preview.setVisible(route is not None)
        self.preview.update()
        self.locate.setEnabled(route is not None)
        self.description.setText((f"{route.name} · 青线表示画线顺序，尚未确认可走或实扫。"
                                  if route else self._drawn_error or "本图未画线，选择上方「去大地图画线」。"))
        self.description.setToolTip("")

    def primary_mode(self):
        if self.custom:
            return "drawn"
        if self.filter.currentIndex() == WALK:
            return "walk"
        if self.cycling:
            return "round"
        return "remote" if self.filter.currentIndex() == REMOTE else "survey"

    def event(self, event):
        result = super().event(event)
        if (event.type() in (QEvent.Resize, QEvent.LayoutRequest, QEvent.Show)
                and getattr(self, "compact", False) and self.layout() is not None):
            for label in (self.status, self.scope):
                required = max(label.fontMetrics().height(), label.heightForWidth(self.width()))
                if required != label.minimumHeight():
                    label.setMinimumHeight(required)
            side = self.detail_panel.layout()
            details = max(side.minimumSize().height(), side.heightForWidth(self.width()))
            if self.detail_panel.minimumHeight() != details:
                self.detail_panel.setMinimumHeight(details)
            needed = max(self.layout().minimumSize().height(), self.layout().heightForWidth(self.width()))
            if self.minimumHeight() != needed:
                self.setMinimumHeight(needed)
        return result

    def set_compact(self, compact):
        self.compact = compact
        if not compact:
            self.status.setMinimumHeight(0)
            self.scope.setMinimumHeight(0)
            self.detail_panel.setMinimumHeight(0)
            self.setMinimumHeight(0)
        for layout in (self.top, self.filters, self.columns, self.actions):
            layout.setDirection(QBoxLayout.TopToBottom if compact else QBoxLayout.LeftToRight)
        self.groups.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed if compact else QSizePolicy.Ignored)
        self.groups.setMaximumHeight(126 if compact else 16777215)
        self.columns.setStretch(0, 0 if compact else 5)
        self.columns.setStretch(1, 1 if compact else 6)
        if self.groups.currentItem():
            self.groups.scrollToItem(self.groups.currentItem())

    def change_region(self) -> None:
        self.checked_drawing = None
        self._clear_survey()
        if self.worker is not None:
            self.worker.invalidated = True
        self.clear_field()
        region = self.region.currentData()
        self.regions = (region,) if region else tuple(REGIONS)
        self.marks.setText("查看今日标记")
        self.marks.setToolTip("在大地图查看已确认的今日特殊奇波，疑似线索单独显示。")
        self.rows = [row for row in self.plan.assignments if row.point.region in self.regions]
        self.remote.clear()
        self.remote_checked = False
        self.status.setText("离线模式只预览路线。" if getattr(self, "offline", False) else
                            "先在左边选一处，游戏里站着别动，再点「核对现场」。它只检查你的位置和地形，不会移动角色。")
        self.reset_sites()

    def reset_sites(self):
        policy = Targets(self.species.currentData(), self.family.isChecked())
        previous = self.site.currentData()
        self.family.setEnabled(bool(policy.species))
        self.site.blockSignals(True)
        self.site.clear()
        self.site.addItem("全部匹配的栖息地", ())
        if policy.species:
            for row in self.rows:
                point = row.point
                if policy.matches(point):
                    number = self.numbers[point.region, point.sid]
                    label = f"{REGIONS[point.region]} · {point.name} #{number:02}"
                    self.site.addItem(label, (point.region, point.sid))
                    self.site.setItemData(self.site.count()-1, point.sid, Qt.ToolTipRole)
                    if previous == (point.region, point.sid):
                        self.site.setCurrentIndex(self.site.count()-1)
        self.site.setEnabled(self.site.count() > 1)
        self.site.blockSignals(False)
        self.refresh()

    def refresh(self):
        if self._walk_offer is not None or (self.worker is not None and self.worker.mode == "try_walk"):
            self.clear_field()
        self.walk_results.clear()
        self.next_stop.hide()
        self.nearest.hide()
        if self.worker is not None and self.worker.mode in ("selected", "field", "example", "walk", "air", "round", "drawn", "cycle"):
            self.worker.invalidated = True
        self.filter_row.setVisible(not self.custom)
        self.air_button.setVisible(not self.custom)
        self.network.setVisible(not self.custom and callable(self.open_map))
        self.preview.setVisible(not self.custom)
        self.cards_button.setVisible(self.cycling and not getattr(self, "offline", False))
        for button in (self.live_button, self.selected_button):
            button.setVisible(not self.custom and not getattr(self, "offline", False))
        if min(self.region.currentIndex(), self.species.currentIndex(), self.site.currentIndex(),
               self.filter.currentIndex(), self.source.currentIndex()) < 0:
            self.clear_field()
            self.visible_rows = []
            self.groups.clear()
            self.examples.hide()
            self.live_button.setEnabled(False)
            self.selected_button.setEnabled(False)
            self.run_button.setEnabled(False)
            self.drawn = None
            self.status.setText("范围不完整，请重新选择。")
            return
        policy = Targets(self.species.currentData(), self.family.isChecked(), self.site.currentData())
        if policy != getattr(self, "policy", None):
            self.clear_field()
        self.policy = policy
        self.live_button.setEnabled(self.worker is None and (not self.cycling or bool(policy.species)))
        if self.custom:
            self._refresh_drawn()
            return
        self.drawn = None
        self._examples()
        mode = self.filter.currentIndex()
        choosing = not self.cycling and mode == 2 and bool(self._line_index)
        self.splitter_space.setVisible(not choosing)
        self.lines.setVisible(choosing)
        self.nearest.setVisible(choosing and self.lines.currentIndex() == 0 and not getattr(self, "offline", False))
        if choosing:
            self.examples.hide()
        self.air_button.setVisible(not choosing)
        names = " → ".join(SPECIES[code][0] for code in self.policy.allowed)
        scoped = [row for row in self.rows if not self.cycling or self.policy.matches(row.point)]
        if choosing:
            entries = {(row.point.region, row.point.sid): row for row in scoped}
            selected_line = self.lines.currentData()
            scoped = [entries[key] for key, (i, _, _) in self._line_index.items()
                      if key in entries and selected_line in (None, i)]
        attacks = len(scoped) if self.cycling else 0
        missing = sum(not row.line for row in scoped)
        ordinary = f"{names}（{attacks} 处）" if names else "关闭"
        if self.cycling:
            summary = (f"每 10 分钟回来一次（模拟） · 普通目标 {ordinary}\n"
                       + (f"已有路线 {attacks-missing} 处 · 还没路线 {missing} 处 · 两轮只模拟选中的一处"
                          if names else "请先选一种奇波，再选一处栖息地。"))
        else:
            if self.regions not in self._preset_counts:
                try:
                    self._preset_counts[self.regions] = daily_search.network_plan(self.plan, self.regions).summary()
                except (ValueError, KeyError, TypeError, AttributeError, IndexError):
                    self._preset_counts[self.regions] = f"目录 {len(scoped)} 处 · 原路网待核对"
            action = "现在没连游戏，只能看路线" if getattr(self,"offline",False) else "自动标记会将发现的特殊奇波标在大地图"
            summary = (f"特殊奇波每天北京时间 04:00 刷新 · {action}\n"
                       + self._preset_counts[self.regions])
        if self.nearby and self.cycling:
            self.arrivals = rehearse_arrivals(self.policy, scoped, self.nearby.values())
            captures = sum(bool(pair and pair[1]) for pair in self.arrivals.values())
            battles = sum(bool(pair and pair[0]) for pair in self.arrivals.values())
            held = sum(pair is None for pair in self.arrivals.values())
            summary += f"\n近距模拟 · 特殊可捕 {captures} 处，普通可击杀 {battles} 处，待核 {held} 处。"
        else:
            self.arrivals = {}
        if mode == WALK:
            summary = (f"只计算步行的第一段，正常和网络延迟 150 毫秒两种情况都要通过。\n"
                       + (f"模拟 · 特殊奇波只捕不打，普通目标 · {ordinary}" if self.cycling
                          else "每日寻踪只标记，不攻击或投卡。"))
        elif choosing:
            summary = (f"特殊奇波每天北京时间 04:00 刷新 · 这次检查 {self.lines.count()-1} 条小段路线"
                       f" · 覆盖 {len(self._line_index)} 处\n按站号看青色线，每段起点要自己过去。还没实际跑过。")
        self.scope.setText(summary)
        self.groups.clear()
        self.visible_rows = []
        query = self.search.text().strip()
        for row in scoped:
            point = row.point
            number = self.numbers[point.region, point.sid]
            name = f"{point.name} #{number:02}"
            if query and query not in name and query not in point.sid:
                continue
            try:
                GroupTarget.select(point)
                known = True
            except ValueError:
                known = False
            selected = self.policy.matches(point)
            shortcut = self.shortcuts.get((point.region, point.sid))
            near = self.nearby.get((point.region, point.sid))
            remote = self.remote.get((point.region, point.sid))
            walk = (point.region, point.sid) in self.example_keys
            if not (True, selected, shortcut, not row.line and not shortcut and not near, not known,
                    near, selected and near, remote, walk)[mode]:
                continue
            label = "物种待核" if not known else "指定目标" if selected else ""
            candidate = remote if mode == REMOTE else shortcut if mode == 2 else near or shortcut
            location = candidate.name if candidate else row.line or REGIONS[point.region]+" · 无路线"
            if self.cycling and not candidate:
                location = REGIONS[point.region]+(f" · 观察站 {row.stop}" if row.line else " · 待规划")
            if choosing:
                i, line, number = self._line_index[point.region, point.sid]
                location = f"路线 {i:02} · 第 {number}/{len(line.groups)} 站"
                label = REGIONS[point.region]
            if mode == WALK:
                location = REGIONS[point.region]+" · 公开起点待试算"
            self.visible_rows.append(row)
            self.groups.addItem(f"{name}    ·    {location}" + (f"    ·    {label}" if label else ""))
            self.groups.item(self.groups.count()-1).setToolTip(point.sid)
        self.count.setText(f"显示 {len(self.visible_rows)} 处")
        if self.worker is None:
            self._button_label()
        self.groups.setCurrentRow(0 if self.visible_rows else -1)
        self.show_group(self.groups.currentRow())
        if mode == WALK and self.worker is None:
            self.status.setText("每条从独立公开起点往返，只检查地形，不连接各起点。"
                                if self.visible_rows else "当前范围没有步行候选。可更换筛选条件或浏览全部群落。")

    def _examples(self):
        from src.kibo.patrol_mesh.apc_session import STARTS
        self.examples.clear()
        self.examples.addItem("计算示例", None)
        self.example_keys = set()
        query = self.search.text().strip()
        for row in self.rows:
            p = row.point
            if (p.region, p.sid) in STARTS and (not self.cycling or self.policy.matches(p)):
                number = self.numbers[p.region, p.sid]
                if query and query not in f"{p.name} #{number:02}" and query not in p.sid:
                    continue
                self.example_keys.add((p.region, p.sid))
                self.examples.addItem(f"{p.name} #{number:02} · {REGIONS[p.region]}", p)
                self.examples.setItemData(self.examples.count()-1, p.sid, Qt.ToolTipRole)
        self.examples.setVisible(self.examples.count() > 1)

    def example_chosen(self, index):
        point = self.examples.itemData(index)
        self.examples.setCurrentIndex(0)
        if point is None or self.worker is not None:
            return
        self.filter.setCurrentIndex(0)
        self.search.setText(point.name)
        found = [i for i, row in enumerate(self.visible_rows) if row.point == point]
        if len(found) != 1:
            self.status.setText("示例栖息地已变化，请重新核对。")
            return
        self.groups.setCurrentRow(found[0])
        self.show_group(found[0])
        self.groups.scrollToItem(self.groups.currentItem())
        self.run_check("example")

    def current_point(self):
        index = self.groups.currentRow()
        return self.visible_rows[index].point if 0 <= index < len(self.visible_rows) else None

    def _walk_current(self: "HabitatDialog", offer: _WalkOffer) -> bool:
        field = offer.field
        point, route = field.point, field.route
        return (offer.fresh() and not getattr(self, "offline", False) and not self.custom and self.session_project is not None
                and offer.project == self.session_project and offer.folder == self.plan.folder
                and offer.day == daily_search.game_day() and offer.regions == self.regions
                and offer.targets == self.policy and (not self.cycling or bool(self.policy.species))
                and field is self.field and field.example is None and type(point) is SusuPoint
                and point == self.current_point() and point.category == "kiboHabitat" and point.region in self.regions
                and (not self.policy.species or self.policy.matches(point))
                and coordinate((point.x, point.y)) and self.preview.focus_point == (point.region, point.x, point.y)
                and type(route) is Route and route is self.preview.route and route.key == "field-preview"
                and route.region == point.region and type(route.points) is tuple and len(route.points) == 3
                and all(type(p) is tuple and coordinate(p) for p in route.points)
                and route.points[0] == route.points[2] != route.points[1])

    def _try_walk(self: "HabitatDialog") -> None:
        if self.worker is None and self.try_walk_button.isVisible() and self.try_walk_button.isEnabled():
            self.run_check("try_walk")

    def _discard_walk(self: "HabitatDialog") -> None:
        if self._walk_offer is not None:
            self.selected_button.setStyleSheet(FIELD_STYLE)
        self._walk_offer = None
        self.try_walk_button.hide()
        if self.worker is not None and self.worker.mode == "try_walk":
            self.worker.invalidated = True
            self.worker.cancel.set()

    def clear_field(self):
        self._discard_walk()
        if self.walk_results:
            self.walk_results.clear()
            for i, row in enumerate(self.visible_rows):
                p = row.point
                self.groups.item(i).setText(f"{p.name} #{self.numbers[p.region, p.sid]:02}    "
                                            f"{REGIONS[p.region]} · 公开起点待试算")
            if self.worker is None:
                self._button_label()
        if self.field is not None:
            self.status.setText("目标已变化，请重新核对当前位置。")
        restore = self.field is not None and self.field.route is self.preview.route and self.preview.route is not None
        self.field = None
        self.foot_button.hide()
        if restore or self.filter.currentIndex() == WALK:
            self.show_group(self.groups.currentRow())

    def preview_foot(self):
        if self.worker is None and self.field and self.field.route and callable(self.open_map):
            self.open_map(self.field.route, self.field.point)

    def show_group(self, index):
        self._discard_walk()
        self.description.setStyleSheet("")
        if self.custom:
            self._show_drawn(index)
            return
        if self.worker is not None and self.worker.mode in ("selected", "example", "walk", "air", "cycle"):
            self.worker.invalidated = True
        if self.field is not None:
            self.field = None
            self.foot_button.hide()
            self.status.setText("选中栖息地已变化，请重新核对。")
        valid = 0 <= index < len(self.visible_rows)
        self.preview.setVisible(valid)
        line = self._line_at(self.visible_rows[index].point) if valid else None
        self.next_stop.setVisible(line is not None)
        self.network.setText("查看该小段路线" if line else "查看所属整线")
        self.network.setToolTip("开启定位后按实际位置连续提示各站，不会自动移动角色。"
                                if line and not getattr(self, "offline", False) else
                                "只查看这条独立短线的全部观察站" if line else "查看公共路线和其他观察站，不改变当前群落或目标。")
        for button in (self.selected_button, self.practice, self.air_button, self.locate):
            button.setEnabled(valid and self.worker is None)
        self.network.setEnabled(valid and bool(line or self.visible_rows[index].line) and self.worker is None)
        if not valid:
            self.preview.route = None
            self.preview.focus_point = None
            self.preview.update()
            if self.filter.currentIndex() == WALK:
                self.description.setText("当前范围没有可计算的公开步行起点。")
            elif self.filter.currentIndex() == REMOTE:
                self.description.setText("没有匹配的远端候选。" if self.remote_checked else
                                         "点「试算远端往返」检查假定起点和扫描位。到达起点的路线仍需验证。")
            elif self.cycling and not self.policy.species:
                self.description.setText("先在上面选一种奇波。勾上「包含同源形态」会把它的进化形态也算进来。")
            else:
                self.description.setText("没有匹配项。小段路线结果需先运行全部路线检查。")
            self.description.setToolTip("")
            return
        row = self.visible_rows[index]
        point = row.point
        key = (point.region, point.sid)
        if line:
            self.next_stop.setEnabled(self.worker is None and self._line_index[key][2] < len(line.groups))
        if self.filter.currentIndex() == WALK:
            result = self.walk_results.get(key)
            self.preview.focus_point = (point.region, point.x, point.y)
            self.preview.route = result.route if result else None
            self.preview.update()
            self.description.setToolTip("栖息地编号 " + point.sid)
            detail = result.summary() if result else "待试算 · 粉圈是群落，起点需要单独抵达。"
            detail = detail.removeprefix(point.name + " · ")
            self.description.setText(f"{point.name} #{self.numbers[key]:02} · {REGIONS[point.region]} · 公开起点\n{detail}")
            if result and result.route:
                self.field = result
                self.foot_button.setVisible(callable(self.open_map))
            if self.walk_results:
                self.status.setText(self._walk_summary())
            return
        near = self.nearby.get(key) if self.filter.currentIndex() in (5,6) or self.cycling and self.filter.currentIndex() != 2 else None
        remote = self.remote.get(key) if self.filter.currentIndex() == REMOTE else None
        trial = remote or near or self.shortcuts.get(key) or self.trials.get(row.line)
        route = None
        long_leg = False
        if trial and trial.alternative and not trial.near and not remote:
            try:
                route = daily_search.short_section(trial, point).route
            except Hold:
                route = None
        elif trial and trial.alternative:
            route = trial.alternative
        elif row.line:
            try:
                candidate = daily_search.assigned_route(self.plan, row)
                long_leg = candidate.metres > 250.
                if not long_leg:
                    route = candidate
            except (Hold, KeyError, AttributeError, TypeError, IndexError):
                self.network.setEnabled(False)
        self.preview.route = route
        self.preview.focus_point = (point.region, point.x, point.y)
        self.preview.update()
        label = f"{point.name} #{self.numbers[key]:02} · {REGIONS[point.region]}  |  粉圈为群落"
        self.description.setToolTip("栖息地编号 " + point.sid)
        if line and route:
            pos, _, n = self._line_index[key]
            label += (f"\n{pos:02} · {line.entry} · 第 {n}/{len(line.groups)} 站 · 本站 {len(line.groups[n-1])} 处"
                      f"\n青线为本站路段 {route.metres:.1f} 米 · 全段 {line.metres:.1f} 米 · 9/9 组模拟通过")
        elif trial:
            label += f"\n{trial.name} · {trial.passed}/{trial.attempts} 组完整通过 · 最少到达 {trial.prefix}/{trial.stops} 站"
            if remote:
                label += f"\n往返约 {route.metres:.0f} 米。起点是假设干地，尚未验证如何到达。"
            elif trial.reason:
                label += f"\n常见断点 · {trial.reason}"
            elif trial.near:
                result = self.arrivals.get(key)
                outcome = "暂停待核" if result is None else "普通可击杀" if result[0] else "跳过普通"
                label += f"\n模拟终点水平距离 ≤ 10 米，{outcome}。落点待实测。"
            elif trial.alternative and route is None:
                label += "\n当前路段过长或站序待核，只显示群落。"
            elif trial.alternative:
                label += f"\n青线只到本站 · {route.metres:.1f} 米 · 尚未实扫。"
            else:
                label += "\n仅模拟到达扫描位，不能据此认定可捕捉或战斗。"
        elif route:
            label += f"\n青线为第 {row.stop} 站的观察路段 · {route.metres:.0f} 米"
        elif long_leg:
            label += "\n本段较长，默认只标群落。可查看所属整线。"
        else:
            label += "\n暂无可用路线，保留待核。"
        self.description.setText(label)

    def rehearse_group(self):
        point = self.current_point()
        if self.worker or not self.cycling or point is None or not self.policy.matches(point):
            self.status.setText("请先在指定普通目标范围内选择一处栖息地。")
            return
        try:
            attack, capture, *_ = rehearse(self.policy, point)
        except ValueError as error:
            self.status.setText(str(error))
            return
        ordinary = "单体击杀" if attack else "跳过"
        special = "用低稀有度、同档余量最多的星结卡无伤捕捉" if capture else "停止待核"
        self.status.setText(f"{point.name} · 合成模拟通过。普通个体{ordinary}，异色个体{special}。换目标、缺卡或未知时停手。")

    def _button_label(self):
        self.run_button.setStyleSheet(FIELD_STYLE if self.custom or getattr(self, "offline", False) else "")
        self.run_button.setEnabled(True)
        mode = self.primary_mode()
        if mode == "drawn":
            self.run_button.setText("检查自画路线")
            self.run_button.setEnabled(self.drawn is not None)
        elif mode == "round":
            self.run_button.setText("模拟筛选范围")
            self.run_button.setEnabled(bool(self.visible_rows))
        elif mode == "remote":
            self.run_button.setText("重新计算往返" if self.remote_checked else "计算远端往返")
        elif mode == "walk":
            self.run_button.setText("重新计算" if self.walk_results else "批量计算步行线")
            self.run_button.setEnabled(bool(self.visible_rows))
        else:
            self.run_button.setText("重新检查" if self.trials else "检查全部路线")

    def run_check(self, mode="survey"):
        if mode == "try_walk" and (self.sender() is not self.try_walk_button or self.worker is not None):
            return
        if mode in ("field", "selected", "cards") and getattr(self, "offline", False):
            return
        if mode == "cards" and not self.cycling:
            return
        if self.worker:
            self.worker.cancel.set()
            self.run_button.setEnabled(False)
            self.status.setText("正在停止试走…" if self.worker.mode == "try_walk" else "正在停止核对…")
            return
        chosen = self.current_point() if mode in ("selected", "example", "air", "cycle") else None
        if mode == "try_walk":
            chosen = self._walk_offer
            if chosen is None or not self._walk_current(chosen):
                self.clear_field()
                self.status.setText("本次试走已失效，请重新核对当前位置。")
                return
        if self.custom != (mode == "drawn") or (self.cycling and mode in ("survey", "remote")):
            self.status.setText("任务方式已改变，请重新选择。")
            return
        if self.cycling and mode in ("field", "selected") and not self.policy.species:
            self.status.setText("请先选择普通目标。")
            return
        if mode == "survey":
            try:
                chosen = daily_search.network_plan(self.plan, self.regions)
            except (Hold, KeyError, TypeError, AttributeError, IndexError):
                self._clear_survey()
                self.refresh()
                self.status.setText("路网和目录不一致，请核对后再检查。")
                return
        if mode == "drawn":
            self.checked_drawing = None
            chosen = self.drawn
            if not chosen:
                self.status.setText(self._drawn_error or "请先在所选地图上画线。")
                return
        if mode == "round":
            chosen = tuple(row.point for row in self.visible_rows)
            if not self.cycling or not chosen or not all(self.policy.matches(p) for p in chosen):
                self.status.setText("请选择匹配的普通目标和栖息地。")
                return
        if mode == "cycle" and (not self.cycling or not chosen or not self.policy.matches(chosen)):
            self.status.setText("请在指定普通目标范围内选中一处栖息地。")
            return
        if mode == "walk":
            if self.filter.currentIndex() != WALK or not self.visible_rows:
                self.status.setText("当前范围没有步行候选。")
                return
            chosen = tuple(row.point for row in self.visible_rows)
        if mode in ("selected", "example", "air"):
            if chosen is None:
                self.status.setText("请在当前范围内选中一处栖息地。")
                return
            if self.policy.species and not self.policy.matches(chosen):
                self.status.setText("选中栖息地与上方普通目标范围不符。请切换为仅搜寻特殊奇波或选择匹配栖息地。")
                return
        if mode == "try_walk":
            # 领取一次后保留这张图供对照，不把旧预览重新变成入口。
            self._discard_walk()
            self.foot_button.hide()
        else:
            self.clear_field()
        self.controls.setEnabled(False)
        self.filter.setEnabled(False)
        self.live_button.setEnabled(False)
        self.mark_button.setEnabled(False)
        self.selected_button.setEnabled(False)
        self.examples.setEnabled(False)
        self.lines.setEnabled(False)
        self.nearest.setEnabled(False)
        self.next_stop.setEnabled(False)
        self.groups.setEnabled(False)
        self.search.setEnabled(False)
        self.cards_button.setEnabled(False)
        self.practice.setEnabled(False)
        self.locate.setEnabled(False)
        self.network.setEnabled(False)
        self.air_button.setEnabled(False)
        self.run_button.setStyleSheet(STOP_STYLE)
        self.run_button.setText("停止" if mode == "try_walk" else
                                "停止预检" if mode in ("survey", "remote") else "停止核对")
        # 未选物种也能读卡，此时原先的批量演练按钮可能仍然禁用。
        self.run_button.setEnabled(True)
        self.worker = SurveyThread(self.plan, self.regions, mode=mode, project=self.session_project,
                                   targets=self.policy if mode in ("field", "selected", "example", "walk", "air", "round", "cycle") else None,
                                   selection=chosen)
        if mode == "try_walk":
            self.status.setText("正在复核起点与往返路线。点「停止」可随时中止。")
        elif mode == "survey":
            self._clear_survey(rechecking=True)
            self.refresh()
            self.status.setText("正在校验主线、补线及三维网格…")
        elif mode == "remote":
            self.remote.clear()
            self.remote_checked = False
            self.refresh()
            self.status.setText("正在核对假定干地起点和往返路径，不操作游戏…")
        elif mode == "drawn":
            self.status.setText("正在检查大地图画线和三维空间…")
        elif mode == "round":
            self.status.setText("正在逐个模拟当前筛选内的栖息地…")
        elif mode == "cycle":
            self.status.setText("正在模拟选中栖息地的两次刷新，模拟时钟快进 10 分钟…")
        elif mode == "air":
            self.status.setText("仅计算选中栖息地的空中往返…")
        elif mode in ("example", "walk"):
            self.status.setText("正在载入公开起点，仅读本机地形…")
        elif mode in ("selected", "field"):
            self.status.setText("正在核对现场，请保持角色静止…")
        else:
            self.status.setText("正在连接已有子会话，不操作游戏…")
        self.worker.progress.connect(self.update_status)
        self.worker.failed.connect(self.update_status)
        self.worker.ready.connect(self.apply_results)
        self.worker.finished.connect(self.finished_check)
        self.worker.start()

    def _current_check(self: "HabitatDialog") -> bool:
        sender = self.sender()
        return self.worker is not None and (sender is None or sender is self.worker)

    def _accept_check(self: "HabitatDialog") -> bool:
        return self._current_check() and not getattr(self.worker, "invalidated", False)

    def update_status(self, message):
        if self._accept_check() and not self.worker.cancel.is_set():
            self.status.setText(message)

    def apply_results(self, results):
        if not self._current_check() or self.worker.cancel.is_set():
            return
        if self.worker.mode == "try_walk":
            # 等 finished 再展示最终回执，排队中的取消优先于已返回的结果。
            return
        if self.worker.mode == "walk":
            self._apply_walk(results)
            return
        if self.worker.mode == "drawn":
            try:
                if self.worker.invalidated or self.drawn is not self.worker.selection or not self.custom:
                    raise Hold("范围已改变")
                self.drawn.check_current()
            except Hold:
                self.status.setText("大地图画线、范围或游戏日已变化，未保留本次检查。")
                return
            self.checked_drawing = self.drawn
            self.status.setText("。".join(results) + "。仅电脑里检查，未跑图。")
            return
        if self.worker.mode == "cycle":
            from src.kibo.habitat_cycle import CycleReport, INTERVAL
            if (self.worker.invalidated or not self.cycling or self.worker.targets != self.policy
                    or self.worker.regions != self.regions or type(results) is not CycleReport
                    or results.point != self.worker.selection or results.point != self.current_point()
                    or not self.policy.matches(results.point) or results.executable or results.defeated or results.caught
                    or len(results.rounds) != 2 or results.rounds[1].started - results.rounds[0].started != INTERVAL):
                self.status.setText("栖息地已改变或反馈不完整，未保留模拟结果。")
                return
            self.status.setText(results.summary())
            return
        if self.worker.mode == "round":
            from src.kibo.habitat_round import RoundDecision
            points = tuple(row.point for row in self.visible_rows)
            if (self.worker.invalidated or not self.cycling or self.worker.selection != points
                    or self.worker.regions != self.regions or self.worker.targets != self.policy
                    or not points or type(results) is not tuple or len(points) != len(results)
                    or any(type(item) is not RoundDecision or item.point != p or not self.policy.matches(p)
                           or not item.attack or not item.capture or item.executable or item.defeated or item.caught
                           for p, item in zip(points, results))):
                self.status.setText("模拟范围已变化或结果不完整，未保留本次模拟。")
                return
            self.status.setText(f"独立模拟 {len(points)} 处 · 普通目标单体击杀，特殊优先捕捉。未启动循环或消耗道具。")
            return
        if self.worker.mode in ("field", "selected", "example", "air"):
            chosen = self.worker.mode != "field"
            if (getattr(self.worker, "invalidated", False) or self.worker.targets != self.policy
                    or self.worker.regions != self.regions
                    or self.worker.mode in ("field", "selected") and (
                        getattr(self, "offline", False) or (isinstance(self.worker, SurveyThread)
                                                           and self.worker.check_day != daily_search.game_day()))
                    or chosen and (self.worker.selection is None or self.worker.selection != self.current_point())):
                self.status.setText("范围或目标已变化，请重新核对。")
                return
            message, field = results
            if type(field) is not FieldReport:
                self.status.setText("核对结果不完整，请重新核对。")
                return
            if self.worker.mode == "air" and (field.point != self.worker.selection or field.air is not None):
                self.status.setText("空中计算目标不符，结果已丢弃。")
                return
            if field.route is not None:
                expected = {"example": "sample-preview", "air": "air-preview"}.get(self.worker.mode, "field-preview")
                if (field.point is None or type(field.route) is not Route
                        or field.point.region != field.route.region
                        or field.point.region not in self.regions
                        or self.policy.species and not self.policy.matches(field.point)
                        or chosen and field.point != self.worker.selection
                        or field.route.key != expected
                        or (self.worker.mode == "air" and (len(field.route.points) != 3
                            or field.route.points[0] != field.route.points[2] or field.route.targets != 1
                            or field.route.stops != (field.route.points[1],)))
                        or sum(row.point == field.point for row in self.rows) != 1):
                    self.status.setText("栖息地目录已变化，请重新核对。")
                    return
                if not chosen and field.point != self.current_point():
                    for index, row in enumerate(self.visible_rows):
                        if row.point == field.point:
                            self.groups.setCurrentRow(index)
                            self.groups.scrollToItem(self.groups.currentItem())
                            break
                if field.point == self.current_point():
                    self.preview.focus_point = (field.point.region, field.point.x, field.point.y)
                    self.preview.route = field.route
                    self.preview.update()
                    number = self.numbers[field.point.region, field.point.sid]
                    origin = {"example": "公开起点", "air": "空中往返 · 水平投影"}.get(self.worker.mode, "核对时的位置")
                    self.description.setText(f"{field.point.name} #{number:02} · {REGIONS[field.point.region]}\n"
                                             + origin
                                             + " · 绿点是起点，橙点折返，粉圈为群落")
            elif self.worker.mode == "air":
                self.preview.route = None
                self.preview.update()
                self.description.setText(f"{field.point.name} · 未找到合格往返，仅标栖息地。")
            self.field = field
            offer = getattr(self.worker, "offer", None)
            if (self.worker.mode in ("field", "selected") and type(offer) is _WalkOffer
                    and self._walk_current(offer)):
                self._walk_offer = offer
                p, route = field.point, field.route
                remaining = dist(route.points[1], (p.x, p.y)) * PROJECTIONS[p.region][2] / 8192
                self.description.setStyleSheet("color: #103f43; background: #e9f5f4; padding: 9px 12px;"
                                              "border-left: 3px solid #08766f; border-radius: 5px")
                self.description.setText(
                    f"{p.name} #{self.numbers[p.region, p.sid]:02}   ·   {REGIONS[p.region]}   |   青色线往返 {route.metres:.2f} 米\n"
                    f"「起」是核对时的位置。「折」距群落中心（粉圈）约 {remaining:.1f} 米。\n"
                    + WALK_NOTICE)
                message = "现场核对通过，2 分钟内可试走一次。仅往返，不击杀、不捕捉。"
            self.foot_button.setVisible(self.worker.mode != "air" and field.route is not None and callable(self.open_map))
            self.status.setText(message)
            return
        if self.worker.mode == "remote":
            if getattr(self.worker, "invalidated", False) or self.cycling or self.custom:
                return
            self.remote = {(trial.alternative.region, uid): trial for trial in results for uid in trial.covered}
            self.remote_checked = True
            self.status.setText(f"{len(results)} 条往返小段路线，涉及 {len(self.remote)} 处栖息地。"
                                "仅为假设起点试算，未验证传送、触地或实扫。")
            self.refresh()
            return
        if self.worker.mode != "survey":
            self.status.setText(results)
            return
        try:
            plan = self.worker.selection
            if (self.worker.invalidated or self.worker.regions != self.regions or self.custom or self.cycling
                    or plan != daily_search.network_plan(self.plan, self.regions)):
                raise Hold("范围或游戏日变化")
            plan.check_current(check_files=True)
            alternatives = daily_search.shortlist(plan, results)
        except (Hold, KeyError, TypeError, AttributeError, IndexError, OSError):
            self.status.setText("路网、范围或游戏日已变化，请重新检查。")
            return
        self.checked_network = plan
        self.trials = {trial.name: trial for trial in results if not trial.alternative}
        self.nearby = {(trial.alternative.region, uid): trial for trial in results if trial.near for uid in trial.covered}
        self._set_lines(alternatives, results)
        if alternatives and not self.filter.currentIndex() and not self.search.text().strip():
            with QSignalBlocker(self.filter):
                self.filter.setCurrentIndex(2)
        passed = sum(trial.passed == trial.attempts for trial in self.trials.values())
        self.status.setText(f"主线及补线 {passed}/{len(self.trials)} 条完整通过。另有 {len(alternatives)} 条小段路线通过模拟，"
                            f"覆盖 {len(self.shortcuts)} 处。另查得近距候选 {len(self.nearby)} 处。未实飞。")
        self.refresh()

    def _walk_summary(self):
        passed = sum(item.route is not None for item in self.walk_results.values())
        return (f"静态往返通过 {passed}/{len(self.walk_results)} 条 · 逐条独立试算，未实走或扫描。"
                + ("选中一条可查看立体地图。" if passed else "选中一条可查看原因。"))

    def _apply_walk(self, results):
        from src.kibo.patrol_mesh.apc_session import FieldReport
        points = tuple(row.point for row in self.visible_rows)
        if (self.worker.invalidated or self.filter.currentIndex() != WALK
                or self.worker.regions != self.regions or self.worker.targets != self.policy
                or not points or self.worker.selection != points or type(results) is not tuple
                or len(results) != len(points) or len({(p.region, p.sid) for p in points}) != len(points)
                or any(type(r) is not FieldReport or r.point != p or r.air is not None
                       or (p.region, p.sid) not in self.example_keys or p.region not in self.regions
                       or self.policy.species and not self.policy.matches(p)
                       or r.route is not None and (type(r.route) is not Route or r.route.region != p.region
                                                 or r.route.key != "sample-preview" or len(r.route.points) != 3
                                                 or r.route.points[0] != r.route.points[-1])
                       for p, r in zip(points, results))):
            self.status.setText("范围或目标已变化，未保留本次计算。")
            return
        self.walk_results = {(r.point.region, r.point.sid): r for r in results}
        for i, r in enumerate(results):
            p = r.point
            label = "两档通过" if r.route else "未通过"
            self.groups.item(i).setText(f"{p.name} #{self.numbers[p.region, p.sid]:02}    {REGIONS[p.region]} · {label}")
        self.show_group(self.groups.currentRow())

    def finished_check(self):
        if not self._current_check():
            return
        if self.worker.mode == "survey" and (
                self.checked_network is None or self.worker.invalidated or self.worker.cancel.is_set()):
            self._clear_survey()
            self.refresh()
        outcome = None
        walk_point = None
        if self.worker.mode == "try_walk":
            walk_point = self.worker.selection.field.point
            if self.worker.check_day != daily_search.game_day():
                outcome = "北京时间 04:00 已刷新，试走已停止。"
            elif self.worker.cancel.is_set() or self.worker.invalidated or getattr(self, "offline", False):
                outcome = "已停止试走。"
            else:
                outcome = self.worker.walk_outcome or "未收到试走结果。"
        elif self.worker.cancel.is_set():
            self.clear_field()
            if self.worker.mode == "walk":
                self.refresh()
            self.status.setText("已停止，未保存本次结果。")
        self.worker.deleteLater()
        self.worker = None
        if getattr(self, "_expired_check", False):
            self._expired_check = False
            self.refresh()
            self.status.setText("北京时间 04:00 已刷新，请重新检查。")
        if outcome is not None:
            self.field = None
            self.show_group(self.groups.currentRow())
            if not self.custom and walk_point is not None and self.current_point() == walk_point:
                self.preview.route = None
                self.preview.update()
                self.description.setText(f"{walk_point.name} #{self.numbers[walk_point.region, walk_point.sid]:02}"
                                         f" · {REGIONS[walk_point.region]} · 粉圈标示群落中心。")
            self.status.setText(outcome + "\n未击杀、未捕捉。再次试走前，请点「核对现场」。")
        if self._walk_offer is not None:
            if self._walk_current(self._walk_offer):
                self.selected_button.setStyleSheet("")
                self.try_walk_button.show()
            else:
                self.clear_field()
        self._button_label()
        self.controls.setEnabled(True)
        self.filter.setEnabled(True)
        self.practice.setEnabled(self.groups.currentRow() >= 0)
        self.live_button.setEnabled(not self.cycling or bool(self.policy.species))
        self._mark_status()
        self.examples.setEnabled(True)
        self.lines.setEnabled(True)
        self.nearest.setEnabled(True)
        self.groups.setEnabled(True)
        self.search.setEnabled(True)
        point = self.current_point()
        self.selected_button.setEnabled(point is not None)
        self.locate.setEnabled(point is not None or self.custom and self.preview.route is not None)
        line = self._line_at(point)
        self.network.setEnabled(point is not None and bool(line or self.visible_rows[self.groups.currentRow()].line))
        self.next_stop.setEnabled(line is not None and self._line_index[point.region, point.sid][2] < len(line.groups))
        self.air_button.setEnabled(point is not None)
        self.cards_button.setEnabled(True)
        if self.close_after_check:
            super().reject()

    def reject(self):
        if self.embedded:
            if self.worker:
                self.worker.cancel.set()
            return
        if self.worker:
            self.worker.cancel.set()
            self.close_after_check = True
            self.status.setText("正在停止检查，停止后自动关闭。")
            return
        super().reject()
