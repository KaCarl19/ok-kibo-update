"""首页：给第一次用的人。一个大按钮开始跑图，三行人话告诉他还差什么。

这里只读取状态、改写跑图任务的三项基本设置并调用框架的开始和停止，不直接发送任何键鼠输入。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QBoxLayout, QButtonGroup, QCheckBox, QFrame, QHBoxLayout, QLabel, QPushButton,
                               QVBoxLayout, QWidget)
from ok import Icon
from ok.ui.qt.kit.theme import theme
from ok.ui.qt.widget.CustomTab import CustomTab

from src.kibo import kicked
from src.kibo.plain_words import plain
from src.kibo.run_summary import BACK, UNCLEAR
from src.ui import actions, hotkeys, ui_state
from src.ui.floating import main_window

RISK = "我已了解键鼠模拟的封号风险"
SOURCE = "路线来源"
REGION = "整图地图"
FIRST = "从第几段开始"
FULL_MAP = "整图全覆盖"
BOTH = "两图都跑"
CHOICES = ((BOTH, "两张图都跑", "推荐。先估 60 分钟"),
           ("新芽山谷", "只跑新芽山谷", "先估 25 分钟"),
           ("弗利斯城邦", "只跑弗利斯城邦", "先估 35 分钟"))
REGION_NAMES = {"xysg": "新芽山谷", "fls": "弗利斯城邦"}
LOST_HINT_S = 30.
NOTE_S = 20.          # 点了按钮以后说的话留这么久，不被每秒一次的刷新盖掉
STILL = "就停在这里"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Held:
    """只管点停止时暂停的那一趟。任务对象会复用，换一趟以后总结会换。"""
    task: object
    summary: object
    paused_at: float | None
    stopped: float | None
    until: float
    detail: str


@dataclass(frozen=True)
class View:
    """首页当前该显示什么。纯数据，便于离屏测试。"""
    game: tuple[bool, str]
    place: tuple[bool, str]
    risk: bool
    running: bool
    button: str
    headline: str
    detail: str


def view(*, window: bool, located: bool, region: str | None, risk: bool, running: bool, pending: bool,
         paused: bool, progress: str = "", status: str = "", lost_for: float = 0.) -> View:
    game = (window, "游戏已经打开" if window else "还没找到游戏。请打开《蓝色星原：旅谣》，进到能控制角色的画面")
    if located:
        place = (True, "已找到你的位置" + (f"：{REGION_NAMES[region]}" if region in REGION_NAMES else ""))
    elif window and lost_for >= LOST_HINT_S:
        place = (False, f"已经 {lost_for:.0f} 秒认不出你在哪。小地图露出来了还不行的话，多半是游戏设置不对："
                        "设置 → 其他 → 小地图选「锁定方向」")
    elif window:
        place = (False, "还没认出你在哪。请回到大世界，关掉菜单和对话框，让左上角的小地图露出来")
    else:
        place = (False, "打开游戏后会自动找你的位置")
    if pending:
        return View(game, place, risk, True, "停止", "正在准备游戏…", status or "稍等，准备好会自动开始")
    if running and paused:
        return View(game, place, risk, True, "停止", "已暂停", "点右上角的「继续」接着跑。不想跑了就点下面的「停止」")
    if running:
        return View(game, place, risk, True, "停止", "正在跑图，不用管它",
                    progress or status or "跑图时别动游戏窗口。想停就点「停止」")
    if not risk:
        return View(game, place, risk, False, "开始跑图", "还差一步", "先勾上下面第 3 条，才能开始")
    if not window:
        return View(game, place, risk, False, "开始跑图", "可以开始",
                    "点下面的按钮。跑图任务会自动核对官方启动器，最多各点一次「启动游戏」和「开始旅程」")
    if status.startswith(("跑完了", "没跑完")):
        return View(game, place, risk, False, "开始跑图", "上一趟的结果", status + "想再跑就点下面的按钮。")
    return View(game, place, risk, False, "开始跑图", "准备好了",
                "点下面的大按钮就行。进入大世界前会自动核对启动器和「开始旅程」，其他都不用设置")


NARROW = 680
RISK_TEXT = "我知道自动跑图会替我按键盘、动鼠标，游戏方可能因此封号，风险自己承担（点左边方框打勾）"


class _Row(QFrame):
    def __init__(self, number: int, extra: QWidget | None = None):
        super().__init__()
        self.setObjectName("homeRow")
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 10, 14, 10)
        row.setSpacing(12)
        self.mark = QLabel()
        self.mark.setObjectName("mark")
        self.mark.setFixedSize(28, 28)
        self.mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.number = number
        row.addWidget(self.mark)
        self.text = QLabel()
        self.text.setObjectName("rowText")
        self.text.setWordWrap(True)
        self.text.setTextFormat(Qt.TextFormat.PlainText)
        if extra is not None:
            row.addWidget(extra)
        row.addWidget(self.text, 1)

    def set(self, ok: bool, text: str = ""):
        self.mark.setText("✓" if ok else str(self.number))
        self.mark.setProperty("ok", ok)
        self.mark.style().unpolish(self.mark)
        self.mark.style().polish(self.mark)
        self.text.setText(text)


class HomeTab(CustomTab):
    """第一次打开看到的页面。"""

    icon = getattr(Icon, "HOME", Icon.APPLICATION)

    def __init__(self) -> None:
        super().__init__()
        self._leave: _Held | None = None
        self.stop_timer = QTimer(self, singleShot=True)
        self.stop_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.stop_timer.timeout.connect(self._timeout)   # 翻到别的页只停刷新，这个照常到点
        self._asked = self._note = None           # 已经问过「要不要换成整张图」的那个来源；留着让人看的话
        self.settled = actions.Settled()          # 大按钮刚从「开始」变成「停止」的那一会儿，点击不算
        box = QVBoxLayout()
        box.setSpacing(14)
        self.headline = QLabel("准备好了")
        self.headline.setObjectName("headline")
        self.headline.setAccessibleName("当前状态")
        self.detail = QLabel()
        self.detail.setObjectName("detail")
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setAccessibleName("状态说明")
        box.addWidget(self.headline)
        box.addWidget(self.detail)

        self.game = _Row(1)
        self.place = _Row(2)
        self.agree = QCheckBox()
        self.agree.setObjectName("agree")
        self.agree.setAccessibleName(RISK_TEXT)
        self.agree.setCursor(Qt.CursorShape.PointingHandCursor)
        self.agree.toggled.connect(self._agree)
        self.risk = _Row(3, self.agree)
        for row in (self.game, self.place, self.risk):
            box.addWidget(row)

        self.where = QLabel("跑哪张图")
        self.where.setObjectName("section")
        box.addWidget(self.where)
        choices = self._choices = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        choices.setSpacing(10)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.choices = {}
        for value, title, note in CHOICES:
            button = QPushButton(f"{title}\n{note}")
            button.setObjectName("choice")
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setMinimumHeight(62)
            button.setAccessibleName(title)
            button.clicked.connect(lambda _=False, v=value: self._choose(v))
            self.group.addButton(button)
            choices.addWidget(button, 1)
            self.choices[value] = button
        box.addLayout(choices)
        self.later = QWidget()
        later = QHBoxLayout(self.later)
        later.setContentsMargins(0, 0, 0, 0)
        self.later_text = QLabel()
        self.later_text.setObjectName("rowText")
        self.later_text.setWordWrap(True)
        self.from_start = QPushButton("从头开始")
        self.from_start.setObjectName("link")
        self.from_start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.from_start.clicked.connect(self._from_start)
        later.addWidget(self.later_text, 1)
        later.addWidget(self.from_start)
        box.addWidget(self.later)

        self.go = QPushButton("开始跑图")
        self.go.setObjectName("go")
        self.go.setCursor(Qt.CursorShape.PointingHandCursor)
        self.go.setMinimumHeight(72)
        self.go.setAccessibleName("开始或停止跑图")
        self.go.clicked.connect(self._toggle)
        box.addWidget(self.go)
        self.resume = QPushButton("接着跑")                # 停止留在原位，连点两下也不会点到继续
        self.resume.setObjectName("link")
        self.resume.setCursor(Qt.CursorShape.PointingHandCursor)
        self.resume.setMinimumHeight(38)
        self.resume.clicked.connect(self._resume)
        self.resume.hide()
        box.addWidget(self.resume)

        found = self._found = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.found = QLabel("今天还没发现特殊奇波")
        self.found.setObjectName("found")
        self.found.setAccessibleName("今日发现")
        self.look = QPushButton("在地图上看")
        self.look.setObjectName("link")
        self.look.setCursor(Qt.CursorShape.PointingHandCursor)
        self.look.clicked.connect(self._map)
        found.addWidget(self.found, 1)
        found.addWidget(self.look)
        box.addLayout(found)

        self.first = QPushButton("第一次用？先看游戏里要改的 4 个设置（1 分钟）")
        self.first.setObjectName("link")
        self.first.setCursor(Qt.CursorShape.PointingHandCursor)
        self.first.clicked.connect(self._guide)
        box.addWidget(self.first, 0, Qt.AlignmentFlag.AlignLeft)
        self.tip = QLabel()
        self.tip.setObjectName("tip")
        self.tip.setWordWrap(True)
        box.addWidget(self.tip)

        holder = QWidget()
        holder.setLayout(box)
        holder.setMaximumWidth(760)
        centre = QHBoxLayout()
        centre.addStretch(1)
        centre.addWidget(holder, 12)
        centre.addStretch(1)
        self.addLayout(centre)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh)
        self.apply_theme()
        theme.changed.connect(self.apply_theme)
        self.refresh()

    @property
    def name(self) -> str:
        return "首页"

    # ---- 状态读取 ----
    def task(self):
        executor = self.executor
        if executor is None:
            from ok import og
            executor = getattr(og, "executor", None)
        return executor.get_task_by_class_name("KiboRouteTask") if executor else None

    def _pending(self, task) -> bool:
        from ok import og
        check = getattr(getattr(getattr(og, "app", None), "start_controller", None), "is_task_pending", None)
        return bool(task is not None and callable(check) and check(task) is True)

    def _stop_key(self) -> str:
        """停止键叫什么（设置里能换）。没设停止键、离屏测试时是空的。"""
        hotkey = getattr(getattr(main_window(self), "run_bar", None), "hotkey", None)
        return hotkey() if callable(hotkey) else ""

    def _say(self, headline: str, detail: str) -> None:
        self._note = headline, detail, time.monotonic() + NOTE_S

    def snapshot(self) -> View:
        from ok import og
        task = self.task()
        config = getattr(task, "config", None) or {}
        window = bool(getattr(getattr(getattr(og, "device_manager", None), "hwnd_window", None), "exists", False))
        located, region = False, None
        try:
            from src.kibo.map_service import MapService
            service = MapService.running()
            if service is not None:
                state = service.state()
                located, region = bool(state.fix), state.region
        except Exception:
            pass
        info = getattr(task, "info", None) or {}
        now = time.monotonic()
        if located or not window:
            self._lost_since = None
        elif getattr(self, "_lost_since", None) is None:
            self._lost_since = now
        lost_for = now - self._lost_since if getattr(self, "_lost_since", None) is not None else 0.
        return view(lost_for=lost_for, window=window, located=located, region=region, risk=config.get(RISK) is True,
                    running=bool(getattr(task, "enabled", False)), pending=self._pending(task),
                    paused=bool(getattr(task, "paused", False) or getattr(self.executor, "paused", False)),
                    progress=str(info.get("进度") or ""),
                    status=plain(str(info.get("跑图状态") or info.get("游戏准备") or "")))

    def marks(self) -> int:
        try:
            from src.kibo.kibo_marks import is_confirmed
            from src.kibo.map_service import MapService
            return sum(1 for mark in MapService.instance().kibo_marks.marks(include_suspect=True) if is_confirmed(mark))
        except Exception:
            return 0

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.fit(self.viewport().width())

    def fit(self, width: int) -> None:
        """窄窗口把横排改成竖排，避免右边被裁掉。"""
        way = QBoxLayout.Direction.TopToBottom if width < NARROW else QBoxLayout.Direction.LeftToRight
        for layout in (self._choices, self._found):
            if layout.direction() != way:
                layout.setDirection(way)

    def refresh(self) -> None:
        asking = self._waiting()
        waiting = asking is not None and not ui_state.Reader._stood(asking.task)
        state = self.snapshot()
        note = getattr(self, "_note", None)
        if note and (state.running or time.monotonic() >= note[2]):
            note = self._note = None
        self.headline.setText("正在暂停，等角色停稳" if waiting else "已暂停，还没跑完" if asking else note[0] if note else state.headline)
        self.detail.setText("" if waiting else asking.detail if asking else note[1] if note else state.detail)
        key, pause = self._stop_key(), hotkeys.usable(getattr(main_window(self), "run_bar", None), hotkeys.PAUSE)
        mode = getattr(main_window(self), "_kibo_mode", None)
        simple = mode is not None and mode.switch is not None and not mode.advanced
        self.tip.setText(("想看更多功能，点主窗口右上角的「进阶」，左边会多出几页。不看也能用。" if simple else
                          "左边其他页面是进阶功能，不看也能用。") +
                         "跑图中想停：点「停止」" + (f"，按 {key} 也能停。" if key else "。") + (f"想歇一会儿按 {pause}，再按一下接着跑。" if pause else "") +
                         "随包路线是骑蝴蝶飞行坐骑录的，请骑同一种坐骑，别的坐骑效果没测过。")
        self.game.set(*state.game)
        self.place.set(*state.place)
        self.risk.set(state.risk, RISK_TEXT)
        if self.agree.isChecked() != state.risk:
            self.agree.blockSignals(True)
            self.agree.setChecked(state.risk)
            self.agree.blockSignals(False)
        task = self.task()
        config = getattr(task, "config", None) or {}
        chosen = config.get(REGION) if config.get(SOURCE) == FULL_MAP else None
        for value, button in self.choices.items():
            button.setChecked(value == chosen)
            button.setEnabled(not state.running)
        first = config.get(FIRST) or 1
        self.later.setVisible(chosen is not None and first != 1 and not state.running)
        self.later_text.setText(f"这次从第 {first} 段开始跑，前面的不跑。")
        self.agree.setEnabled(not state.running)
        self.go.setText(STILL if asking and not waiting else state.button)
        self.resume.setVisible(asking is not None and not waiting)
        self.settled.show(self.go.text())
        self.go.setProperty("running", state.running)
        self.go.style().unpolish(self.go)
        self.go.style().polish(self.go)
        self.go.setEnabled(task is not None)
        count = self.marks()
        self.found.setText(f"今天已发现特殊奇波 {count} 只" if count else "今天还没发现特殊奇波")

    # ---- 操作 ----
    def _blocked(self, task) -> bool:
        """不替正在等人、等游戏或已经掉线的任务按继续。"""
        from ok import og
        status = str((getattr(task, "info", None) or {}).get("跑图状态") or "")
        return bool(self._pending(task) or getattr(task, "asks", "") or kicked.held() is not None
                    or not actions.game_open(getattr(og, "device_manager", None))
                    or "正在重开游戏" in status or "停在原地等它接上" in status)

    def _would_miss(self) -> str:
        """跑整张图还没跑完，现在停会少看什么。空的是没什么可丢的，点停止就停：没在跑、暂停着、在捡东西、只剩补漏、停着等他、掉线了正在重开。"""
        task = self.task()
        info, config = getattr(task, "info", None) or {}, getattr(task, "config", None) or {}
        doing = str(info.get("进度") or "")
        if (not getattr(task, "enabled", False) or getattr(task, "paused", False) or config.get(SOURCE) != FULL_MAP
                or self._blocked(task) or getattr(self.executor, "paused", False)
                or not (UNCLEAR in doing if doing.startswith(BACK) else "段" in doing)):
            return ""
        return doing

    @staticmethod
    def _remaining(doing: str, summary) -> str:
        """只在暂停后数一次。只知道正在飞的这张图时，不把它当成整趟的段数。"""
        if doing.startswith(BACK):
            n = 0
            if summary is not None:
                try:
                    from src.kibo.map_service import MapService
                    service = MapService.running()
                    if service is not None:
                        n = sum(mark["region"] in summary.maps and mark["id"] not in summary.looked for mark in service.kibo_marks.likely())
                except Exception:                        # 地图刚关掉或正在换一趟，数不出来就不说几只
                    logger.debug("没看清的奇波没数出来", exc_info=True)
            return f"还有 {n} 只特殊奇波没看清，现在停就不会再去看了。" if n else "正在回头看没看清的特殊奇波，现在停就不会再去看了。"
        left = ""
        if match := ui_state.PLACE.search(doing):
            now, total = int(match[2]), int(match[3])
            if 1 <= now <= total:
                left = f"这张图还有 {total - now + 1} 段（含当前这段）。"
        return f"路线还没飞完。{left}现在停就会漏掉后面的地方。"

    def _clear_stop(self) -> None:
        self.stop_timer.stop()
        self._leave = None

    def _same_run(self, ask: _Held) -> bool:
        task = self.task()
        return (task is ask.task and task.enabled and getattr(task, "_run_summary", None) is ask.summary
                and actions.stopped_at() == ask.stopped)

    def _waiting(self) -> _Held | None:
        """按钮、到点、翻回这一页都先对一遍。别处已停过或已继续，这里不再替人做决定。"""
        ask = self._leave
        if ask is None:
            return None
        if (not self._same_run(ask) or getattr(ask.task, "_paused_at", None) != ask.paused_at
                or not actions.on_hold() or actions.counting()):
            self._clear_stop()
        elif time.monotonic() >= ask.until or ask.task.config.get(RISK) is not True or self._blocked(ask.task):
            self._clear_stop()
            actions.stop_all()
        return self._leave

    def _timeout(self) -> None:
        if self._waiting() is None and self.isVisible():
            self.refresh()

    def _pause_or_stop(self, task) -> None:
        doing = self._would_miss()
        if doing:
            try:
                actions.pause_run()
                if actions.on_hold():
                    summary = getattr(task, "_run_summary", None)
                    until = time.monotonic() + ui_state.STAY_S
                    self.stop_timer.start(round(ui_state.STAY_S * 1000))
                    detail = self._remaining(doing, summary) + "3 分钟内不选就结束这趟。"
                    self._leave = _Held(task, summary, getattr(task, "_paused_at", None), actions.stopped_at(), until, detail)
                    return
            except Exception:
                logger.exception("没能暂停，直接停止跑图")
                self._clear_stop()
        actions.stop_all()

    def _resume(self) -> None:
        if (ask := self._waiting()) and ui_state.Reader._stood(ask.task) and not actions.resume_run():
            self._clear_stop()
        self.refresh()

    def _agree(self, checked: bool) -> None:
        task = self.task()
        if task is not None:
            task.config[RISK] = bool(checked)
        self.refresh()

    def _choose(self, value: str) -> None:
        task = self.task()
        if task is not None and not task.enabled:
            task.config[SOURCE] = FULL_MAP
            task.config[REGION] = value
            task.config[FIRST] = 1
            self._note = None
        self.refresh()

    def _from_start(self) -> None:
        task = self.task()
        if task is not None and not task.enabled:
            task.config[FIRST] = 1
        self.refresh()

    def _toggle(self) -> None:
        task = self.task()
        if task is None:
            return
        from ok.ui.qt.tasks.tasks_page import start_task
        if self._leave is not None or self.go.text() == STILL:
            ask = self._leave
            self._clear_stop()
            if ask is not None and self._same_run(ask):   # 还是点在停止上，连点、刚从别处继续也算
                actions.stop_all()
        elif task.enabled or self._pending(task):
            if self.go.text() == "停止" and self.settled:
                self._pause_or_stop(task)
        elif self.go.text() == "停止":                     # 点下去时正好结束，不能顺手开下一趟
            pass
        elif task.config.get(RISK) is not True:
            self._say("先勾上第 3 条", "看一眼下面第 3 条的风险说明，同意就打勾，然后再点开始。")
            self.agree.setFocus()
        elif task.config.get(SOURCE) not in (None, FULL_MAP) and self._asked != task.config.get(SOURCE):
            self._asked = task.config.get(SOURCE)
            self._say("这里跑的是整张图", f"你在「任务」页选的是「{self._asked}」。要跑它，请到左边「任务」页点开始。"
                                          "想改成跑整张图，就再点一次下面的按钮。")
        else:
            self._asked = self._note = None
            task.config[SOURCE] = FULL_MAP        # 首页只跑随包的整图路线
            if task.config.get(REGION) not in self.choices:
                task.config[REGION] = BOTH
            start_task(task, self)
        self.refresh()

    def _map(self) -> None:
        window = main_window(self)
        pages = getattr(window, "_pages", {})
        page = next((p for p in pages.values() if type(p).__name__ == "MapTab"), None)
        if page is not None and callable(getattr(window, "switch_to", None)):
            window.switch_to(page)

    def _guide(self) -> None:
        guide = getattr(main_window(self), "_kibo_guide", None)
        if guide is not None:
            guide.start()
        else:
            self.detail.setText("游戏「设置 → 其他」里：小地图选「锁定方向」，移动方向视角辅助「关闭」，"
                                "星结吸附「开启」，星结吸附强度「低」。")

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh()
        self.timer.start()

    def hideEvent(self, event) -> None:
        self.timer.stop()
        self._asked = self._note = None
        super().hideEvent(event)

    def apply_theme(self) -> None:
        ink, sub, soft, line, accent, on_accent, good, bad = (
            ("#f3f6fb", "#b6c2d4", "#232a36", "#3a475c", "#74d5ff", "#062a3a", "#4ade80", "#f87171")
            if theme.is_dark() else
            ("#122a41", "#465d75", "#f1f6fb", "#cfe0ee", "#036999", "#ffffff", "#15803d", "#b42318"))
        self.view.setStyleSheet(f"""
            QLabel {{color:{ink}; background:transparent;}}
            QLabel#headline {{font-size:30px; font-weight:700;}}
            QLabel#detail {{font-size:16px; color:{sub};}}
            QLabel#section {{font-size:15px; font-weight:600; margin-top:6px;}}
            QLabel#rowText {{font-size:15px;}}
            QLabel#found {{font-size:16px; font-weight:600;}}
            QLabel#tip {{font-size:13px; color:{sub};}}
            QFrame#homeRow {{background:{soft}; border:1px solid {line}; border-radius:12px;}}
            QLabel#mark {{border-radius:14px; font-size:15px; font-weight:700; color:{sub};
                         border:2px solid {line};}}
            QLabel#mark[ok="true"] {{background:{good}; color:#ffffff; border-color:{good};}}
            QCheckBox#agree {{font-size:15px; color:{ink}; spacing:10px;}}
            QCheckBox#agree::indicator {{width:22px; height:22px;}}
            QPushButton#choice {{font-size:15px; color:{ink}; background:{soft}; border:2px solid {line};
                                border-radius:12px; padding:8px;}}
            QPushButton#choice:hover {{border-color:{accent};}}
            QPushButton#choice:checked {{border-color:{accent}; color:{accent}; font-weight:700;}}
            QPushButton#choice:disabled {{color:{sub};}}
            QPushButton#go {{font-size:26px; font-weight:700; color:{on_accent}; background:{accent};
                            border:0; border-radius:16px;}}
            QPushButton#go:hover {{border:3px solid {ink};}}
            QPushButton#go[running="true"] {{background:{bad}; color:#ffffff;}}
            QPushButton#go:disabled {{background:{line}; color:{sub};}}
            QPushButton#link {{font-size:14px; color:{accent}; background:transparent; border:1px solid {line};
                              border-radius:8px; padding:6px 12px;}}
            QPushButton#link:hover {{border-color:{accent};}}""")
