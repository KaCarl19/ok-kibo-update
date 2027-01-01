"""自动跑图页的三块：路线和高度、跑图习惯、重新校准。每个控件写哪些旧键见界面规格附录二，约定见 docs/spec/ui-settings.md。

设置只经过 plan() 读写：任务飞着的时候还会再看设置（换到第二张图时会，补漏时也会），跑着的时候改的先记着，停下来再写进去，
正在跑的那趟不受影响。界面里不按任何键：重新校准只是把旧开关摆好，再叫 actions.start_run。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
import time

from PySide6.QtCore import QCoreApplication, QObject, Qt, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QApplication, QButtonGroup, QCheckBox, QFrame, QHBoxLayout, QRadioButton, QSlider, QVBoxLayout, QWidget
from ok.ui.qt.kit.feedback import Pill
from ok.ui.qt.kit.inputs import NumberBox, require_focus_for_wheel
from ok.ui.qt.kit.layout import FlowLayout

from src.kibo import consent, data_pack, run_index, scan_range, tested
from src.kibo.hotkeys import split
from src.kibo.plain_words import classify
from src.kibo.records import BEIJING
from src.ui import actions, hotkeys, look
from src.ui.floating import main_window
from src.ui.panels import Button, Text
from src.ui.panels.p_range import RangeLine
from src.ui.panels.p_set import Ask, Line, Setting, choose, find, flip, going, options, put, small, tell
from src.ui.texts import t
from src.ui.ui_state import Button as Press, CHOICES, CLEARANCE, FILL, FOLLOW, FULL_ORDER, HILLS, LIFT, MONTH, ROUTES, to_change

SOURCES = {code: value for value, code in ROUTES.items()}      # default、mine、recorded、auto → 「路线来源」的值
SOURCE, FILE, LAPS, RECORDING, MINUTES = actions.SOURCE, "路线文件", "循环次数", "录制文件", "规划最长(分钟)"
CRUISE, MOUNT, BOOT, FRAMES = "巡航离地高度(米)", "使用坐骑格", "自动启动并进入大世界", "跑图录像(供分析)"
ASIDE = "路上拐过去看一眼"                                      # 就是 look_aside.SWITCH
CHECK = "开跑前核对游戏设置"                                    # 就是 game_settings.SWITCH。那边要看图，这里不导入它
GO_KEY, SWAP_KEYS, TURN_ONLY = "前进键", "切人键", "仅校准转向"
SCAN, PACE = "跑图时循环扫描", "切人间隔(秒)"                   # 飞着的时候隔几秒切一次人：切一次，游戏就扫一圈
QUICKEST, SLOWEST = 2, 8
AVOID = ("启用避障", "画面预判撞墙", "地势提示(试验)", "智能三维落点校验", "智能三维脱困选路", HILLS)
LOWEST, TREES, HIGHEST = 5, 15, 80                             # 贴地能选几米到几米，低于几米提醒会擦到树
ROUGH_M = 20                                                   # 地形和游戏不是同一版时至少飞这么高，同任务的 ROUGH_CLEARANCE_M
CRUISE_FROM, CRUISE_TO = 15, 55                                # 任务只认 10 到 55，超出开跑就停（route.FlightHeight）
MOUNTS = tuple((value, f"auto.m_{name}") for value, name in (
    ("自动", "auto"), ("不切换", "none"), ("上", "up"), ("右上", "right_up"), ("右", "right"), ("右下", "right_down"),
    ("下", "down"), ("左下", "left_down"), ("左", "left"), ("左上", "left_up")))
RIDE = "骑乘方式"
RIDES = (("长按空格", "auto.ride_hold"), ("连续跳跃", "auto.ride_hop"), ("不骑乘", "auto.ride_none"))
MEASURED = "转向校准完成"                                      # 量成了，任务会说这一句
# 量的时候才有的几种不成：原话里的几个字 → 怎么说。别的交给 run_index 认。原话在 camera_rate.py 和 KiboRouteTask._calibrate_only；叫不出坐骑的在地上量，是前三句
WHY = (("尚未定位", "auto.c_lost"), ("未读到角色箭头", "auto.c_lost"), ("需要至少 20°", "auto.c_still"), ("四周景物太少", "auto.c_poor"),
       ("拿不到游戏画面，这次没量成", "auto.c_blind"), ("电脑中间卡住了", "auto.c_stuck"), ("镜头跟得太慢", "auto.c_soft"),
       ("每趟都不一样", "auto.c_differs"), ("镜头转的方向是反的", "auto.c_reversed"), ("人没有停在空中", "auto.c_ground"),
       ("未看到提升或降低高度提示", "auto.c_ground"), ("战斗中停止坐骑标定", "auto.c_poor"))        # 后两句是起飞那一步（_wheel_takeoff）说的
logger = logging.getLogger(__name__)
_now = time.monotonic


# ---- 设置从这里读、往这里写 ----
class Plan(QObject):
    """自动跑图的设置。跑着的时候改的先记在 later 里（要写什么，记的时候那一项是什么），停下来、下次开始之前、退出软件时才写进去。"""
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.later, self.before, self._state = {}, {}, None        # before：「改回默认」之前是什么样，能撤销
        actions.before_start.extend((self.settle, self._begin))
        QCoreApplication.instance().aboutToQuit.connect(self.leave)

    def get(self, key: str):
        """用户自己选的值，改了还没写进去的也算。"""
        return self._waiting().get(key, self._own(key))

    def _waiting(self) -> dict:
        """还没写进去的。这中间别处又改过的（首页也能勾月卡那一项），听后来的。"""
        return {key: value for key, (value, seen) in self.later.items() if self._own(key) == seen}

    @staticmethod
    def _own(key: str):
        """设置里现在是什么。这一趟借用着的（AI 让跑别的图、飞画的线）不算，看借之前的。"""
        lent = actions._run.lent or {}
        return lent[key][0] if key in lent else (getattr(find(), "config", None) or {}).get(key)

    @staticmethod
    def default(key: str):
        return (getattr(find(), "default_config", None) or {}).get(key)

    def put(self, values: dict, now: bool = False, before: dict | None = None) -> None:
        """now：不管跑没跑，马上写（月卡那一项，要的就是这一趟也管用）。before：撤销时写回什么。"""
        task = find()
        if task is None:
            return
        self.before = before or {}                     # 又改了别的，再撤销就把刚改的冲掉了
        if not going(task):
            self._write(task, values)
        elif now:
            self._write(task, values, give_back=False)
        else:
            self.later = {key: (value, self._own(key)) for key, value in (self._waiting() | values).items() if value != self._own(key)}
            follow(self, self.settle)
        self.changed.emit()

    def _write(self, task, values: dict, give_back: bool = True) -> None:
        """借用着的先还回去再写。反过来的话，用户选的要是正好和借来的一样，还的时候会被当成借来的换掉。"""
        if give_back and actions._run.lent:
            actions.restore_map()
        for key, value in values.items():
            self.later.pop(key, None)
            task.config[key] = value

    def settle(self) -> None:
        task = find()
        if self.later and task is not None and not going(task):
            self._write(task, self._waiting())
            self.later = {}
            self.changed.emit()

    def _begin(self) -> None:
        """开始之前叫到。上次「改回默认」不再给撤销；要跑的是自己画的线，就照现在画成的样子重写一遍，选好以后又去改过的，不重写飞的还是老样子。"""
        self.before = {}
        if route_of(self.get) == "mine":
            for _name, path, route in drawn():
                if Path(path) == Path(str(self.get(FILE) or "")):
                    runnable(route)

    def leave(self) -> None:
        """退出软件：跑着的反正也停了，记着的写下来，别丢。"""
        if self.later and (task := find()) is not None:
            self._write(task, self._waiting())

    # ---- 改回默认 ----
    def reset(self, controls) -> None:
        before = {key: self.get(key) for control in controls for key in control.keys}
        self.put({key: self.default(key) for key in before}, before=before)

    def take_back(self) -> None:
        self.put(dict(self.before))


_plan: Plan | None = None


def plan() -> Plan:
    global _plan
    if _plan is None:
        _plan = Plan()
    return _plan


def _window():
    from ok import og
    return getattr(og, "main_window", None)


def _state():
    return getattr(_window(), "_kibo_state", None)


def follow(who, call) -> None:
    """跟着外壳的那一个定时器走，不另开。那一块关掉了也照样叫得到。"""
    state = _state()
    if state is not None and state is not who._state:
        who._state = state
        state.timer.timeout.connect(call)


# ---- 每个控件管哪几个旧键，现在是什么 ----
@dataclass(frozen=True)
class Control:
    name: str                                          # 文字编号
    keys: tuple
    tell: Callable                                     # tell(取值的函数) → 现在是什么，一句话
    differs: Callable                                  # differs(取值的函数) → 和默认不一样没有


@dataclass(frozen=True)
class Change:
    """和默认不一样的一项。首页那句「有 n 项和默认不一样」也照它数。"""
    name: str
    now: str
    old: str
    control: Control


def route_of(get) -> str:
    """default、mine、recorded、auto；开发者选项里的试验路线是 trial。"""
    return ROUTES.get(get(SOURCE) or SOURCES["default"], "trial")


def _tell_route(get) -> str:
    code = route_of(get)
    if code == "mine":
        return t("auto.r_mine_is", name=line_name(get(FILE)), n=get(LAPS))
    if code == "recorded":
        return t("auto.r_rec_is", name=line_name(get(RECORDING)))
    if code == "auto":
        return t("auto.r_plan_is", n=get(MINUTES))
    return t("auto.r_default") if code == "default" else t("auto.r_trial_is")


def _own(get) -> bool:
    """自己画的：没有录过高度。贴着地面飞就照地形走，不贴着只能按一个大约的高度飞，看见山再升。
    软件规划的不算（2026-12-30 起）：它走跑整图那一套，排不了的时候飞的是默认路线。"""
    return route_of(get) == "mine"


def cannot_plan(get) -> bool:
    """选着「让软件规划」，可是排不了：没选贴着地面飞，或者一张图都没有地形数据。点开始会整张图飞一遍。和 _full_segments 是同一套条件。"""
    return route_of(get) == "auto" and (get(FOLLOW) is not True or get(LIFT) is False or no_ground())


def _old_ground() -> bool:
    """地形数据和游戏不是同一版：照样贴着飞，任务会飞高一点（ROUGH_CLEARANCE_M）。外壳在后台看，还没看好的先不算。"""
    return getattr(getattr(getattr(_window(), "_kibo_shell", None), "game_data", None), "kind", "") in ("old", "ahead")


def _by_guess(get) -> bool:
    """这趟会按大约的高度飞：没选贴着地面飞，或者地形数据用不上。和任务开跑时接地形（_attach_terrain）是同一套条件。"""
    return _own(get) and (get(FOLLOW) is not True or get(LIFT) is False or no_ground())


def _tell_height(get) -> str:
    if _by_guess(get):
        return t("auto.h_cruise_is", n=round(get(CRUISE) or 0))
    if get(FOLLOW) is True:
        return t("auto.h_low_is", n=round(get(CLEARANCE) or 0))
    return t("auto.h_rec") if get(LIFT) is not False else t("auto.h_flat_is")


def _height_differs(get) -> bool:
    old = plan().default
    if (get(FOLLOW) is True, get(LIFT) is not False) != (old(FOLLOW) is True, old(LIFT) is not False):
        return True
    if _by_guess(get):
        return get(CRUISE) != old(CRUISE)
    return get(FOLLOW) is True and get(CLEARANCE) != old(CLEARANCE)


def _swaps(get) -> list:
    return [key.strip() for key in str(get(SWAP_KEYS) or "").split(",") if key.strip()]


def _tell_pace(get) -> str:
    return t("auto.pace_is", n=f"{get(PACE) or 0:g}") if get(SCAN) is not False else t("auto.off")


def _switch(key: str, name: str) -> Control:
    return Control(name, (key,), lambda get: t("auto.on" if get(key) is True else "auto.off"), lambda get: get(key) != plan().default(key))


CONTROLS = (
    Control("auto.route", (SOURCE, FILE, LAPS, RECORDING, MINUTES), _tell_route, lambda get: route_of(get) != "default"),
    Control("auto.height", (FOLLOW, LIFT, CLEARANCE, CRUISE), _tell_height, _height_differs),
    Control("auto.mount", (MOUNT,), lambda get: t(dict(MOUNTS).get(get(MOUNT), "auto.m_auto")), lambda get: get(MOUNT) != plan().default(MOUNT)),
    Control("auto.ride", (RIDE,), lambda get: t(dict(RIDES).get(get(RIDE), "auto.ride_hold")), lambda get: get(RIDE) != plan().default(RIDE)),
    Control("auto.backfill", (FILL,), lambda get: t("auto.backfill_max", n=round(get(FILL))) if get(FILL) else t("auto.off"),
            lambda get: get(FILL) != plan().default(FILL)),
    _switch(ASIDE, "auto.aside"),
    Control("auto.avoid", AVOID, lambda get: t({len(AVOID): "auto.on", 0: "auto.off"}.get(_dodging(get), "auto.avoid_some")).rstrip("。"),
            lambda get: _dodging(get) != len(AVOID)),
    Control("auto.pace", (SCAN, PACE), _tell_pace, lambda get: (get(SCAN) is not False, get(PACE)) != (plan().default(SCAN) is not False, plan().default(PACE))),
    _switch(BOOT, "auto.boot"), _switch(CHECK, "auto.check"), _switch(MONTH, "auto.month"), _switch(FRAMES, "auto.frames"),
    Control("auto.keys", (GO_KEY, SWAP_KEYS), lambda get: t("auto.keys_is", go=str(get(GO_KEY) or "").upper(), swap="、".join(_swaps(get)).upper()),
            lambda get: (get(GO_KEY), _swaps(get)) != (plan().default(GO_KEY), _swaps(plan().default))),
)


def _dodging(get) -> int:
    """避障那几项开着几项。"""
    return sum(get(key) is not False for key in AVOID)


def changed() -> tuple:
    """和默认不一样的每一项。改过、但还没轮到写进去的也算。"""
    if find() is None:
        return ()
    now, old = plan().get, plan().default
    return tuple(Change(t(control.name), control.tell(now), control.tell(old), control) for control in CONTROLS if control.differs(now))


def why_no_fill(get) -> str:
    """跑完不会回头补漏的原因，空的就是会补。和任务的 _backfill_minutes 是同一套条件。"""
    if route_of(get) not in ("default", "auto", "recorded"):
        return ""
    if get(FOLLOW) is not True or get(LIFT) is False:
        return t("auto.backfill_off")
    return t("auto.fill_avoid") if get(HILLS) is False else ""


def why_no_aside(get) -> str:
    """没看清的不会当场拐过去看的原因，空的就是会。和任务的 _looker_for 是同一套条件。"""
    return "" if route_of(get) in ("default", "auto") and get(FOLLOW) is True and get(LIFT) is not False else t("auto.aside_none")


# ---- 这台电脑上有什么 ----
def _data() -> Path:
    from src.kibo.patrol import DATA
    return DATA


def maps_of(get) -> tuple:
    """要跑哪几张图。画的线看它画在哪张上，不知道的两张都算。软件规划的和默认路线一样，看「跑哪张图」。"""
    if _own(get):
        return (region,) if (region := _region(get(FILE))) else FULL_ORDER
    return CHOICES.get(get(actions.MAP)) or FULL_ORDER


def terrain_missing() -> tuple:
    """要跑的图里，哪几张没有地形数据，写的是图名。只看文件在不在，不打开。老的那份地形（terrain_local）只有照录制飞的用得上。"""
    from src.kibo import game_data
    from src.kibo.patrol_mesh.apc_local import FILES, VERSION
    from src.kibo.place_text import MAPS
    mesh, own = _data() / "terrain_local" / VERSION, route_of(plan().get) in ("mine", "auto")
    return tuple(MAPS.get(region, region) for region in maps_of(plan().get) if (own or not all((mesh / name).is_file() for name in FILES[region]))
                 and not any(game_data.ROOT.glob(f"*/{region}-ground.npy")))


def no_ground() -> bool:
    """要跑的图一张都没有地形数据。"""
    return len(terrain_missing()) >= len(maps_of(plan().get))


@lru_cache(maxsize=64)
def _written(path: str, _at: int) -> tuple:
    """路线文件里写的 (名字, 哪张图)。文件没变就不重读：每一拍都会问。"""
    try:
        data = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return "", ""
    return (str(data.get("name") or ""), str(data.get("region") or "")) if isinstance(data, dict) else ("", "")


def _region(path) -> str:
    """这条线画在哪张图上，读不出来是空的。"""
    path = Path(str(path or ""))
    return _written(str(path), path.stat().st_mtime_ns)[1] if path.is_file() else ""


def line_name(path) -> str:
    """这条线叫什么。文件没了的只剩文件名，画的线那是一长串编号，不拿给人看。"""
    path = Path(str(path or ""))
    name = _written(str(path), path.stat().st_mtime_ns)[0] if path.is_file() else ""
    return name or (t("auto.r_old") if path.name.startswith("drawn-") or not path.name else path.stem)


def runnable(route) -> str:
    """画的线要先转成任务认得的样子，写成一个文件。返回写在哪。"""
    from src.kibo.patrol_route_bridge import write_execution_route
    return str(write_execution_route(route, _data() / "routes"))


def drawn() -> list:
    """以前在「我的路线」那一页画好的：(名字, 能跑的那份放哪, 路线)。现在在大地图上画、在那里飞，不进这张单子。"""
    from src.kibo.patrol import Library
    try:
        routes = Library(_data() / "patrol.json").routes.values()
    except (OSError, ValueError, RuntimeError):
        logger.warning("画过的路线读不出来", exc_info=True)
        return []
    return [(route.name, str(_data() / "routes" / f"drawn-{route.key}.json"), route) for route in sorted(routes, key=lambda one: one.name)]


def recorded() -> list:
    """自己录的：(名字, 文件)，新的在前。少了配套那份的飞不了，不列。"""
    files = [path for path in (_data() / "recorded_routes").glob("*.json")
             if not path.name.endswith((".track.json", ".keys.json")) and path.with_name(f"{path.stem}.track.json").is_file()]
    return [(line_name(path), str(path)) for path in sorted(files, key=lambda path: path.stat().st_mtime, reverse=True)]


def last_pictures() -> int:
    """最近一趟的画面占几 MB，没有是 0。只看那一个文件夹，两毫秒；全部的在「占了多少地方」里数。"""
    try:
        runs = max(path for path in (_data() / "runs").iterdir() if re.fullmatch(r"\d{8}_\d{6}", path.name) and (path / "frames").is_dir())
        with os.scandir(runs / "frames") as files:
            return round(sum(entry.stat().st_size for entry in files) / 1e6)
    except (OSError, ValueError):
        return 0


# ---- 控件 ----
class Pick(QWidget):
    """单选的一行，后面可以挂「试验」。"""

    def __init__(self, text: str, act, trial: bool = False):
        super().__init__()
        self.radio = QRadioButton(text)
        self.radio.clicked.connect(lambda: act())
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(self.radio)
        if trial:
            row.addWidget(Pill(t("auto.trial"), "warning"))
        row.addStretch(1)


def number(value: int, low: int, high: int, step: int, act) -> NumberBox:
    box = NumberBox(value, low, high, step)
    box.setFixedWidth(128)
    box.valueChanged.connect(act)
    return box


def show_number(box: NumberBox, value) -> None:
    """照着设置摆数，不当成是人改的。人正在里面打字的时候不动。"""
    if box.value() != value and not box.spin_box.hasFocus():
        box.blockSignals(True)
        box.setValue(int(value))
        box.blockSignals(False)


class Slide(QWidget):
    """拖着选几米（unit 是右边那几个字）。拖的时候只变字，松手才写：每写一次都要存盘。"""

    def __init__(self, low: int, high: int, name: str, act, unit: str = "auto.h_m"):
        super().__init__()
        self.unit = unit
        self.act, self.slider, self.text = act, QSlider(Qt.Orientation.Horizontal), Text(face="panel", wrap=False)
        self.slider.setRange(low, high)
        self.slider.setPageStep(5)
        self.slider.setMinimumHeight(24)
        require_focus_for_wheel(self.slider)           # 滚着看这一栏时扫过去，不能把高度改了
        self.slider.setAccessibleName(name)
        self.text.setMinimumWidth(44)
        self.text.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.slider.valueChanged.connect(self._moved)
        self.slider.sliderReleased.connect(lambda: self.act(self.slider.value()))
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        row.addWidget(self.slider, 1)
        row.addWidget(self.text)

    def _moved(self, value: int) -> None:
        self.text.setText(t(self.unit, n=value))
        self.slider.setAccessibleDescription(self.text.text())
        if not self.slider.isSliderDown():             # 用键盘、点空白处挪的，没有松手那一下
            self.act(value)

    def show_value(self, value) -> None:
        if not self.slider.isSliderDown():
            self.slider.blockSignals(True)
            self.slider.setValue(round(value or 0))
            self.slider.blockSignals(False)
            self.text.setText(t(self.unit, n=round(value or 0)))


class KeyBox(Button):
    """点一下，再按一个键。按 Esc、点别处就不改了。"""
    picked, odd = Signal(str), Signal(str)

    def __init__(self, label: str):
        super().__init__(size="small", name=label)
        self.label, self.key, self.waiting = label, "", False
        self.setMinimumWidth(40)
        self.setToolTip(t("auto.press_tip"))
        self.clicked.connect(self._wait)

    def _wait(self) -> None:
        self.waiting = True
        self.setText(t("auto.press"))
        self.setFocus()

    def rest(self) -> None:
        self.waiting = False
        self.show_key(self.key)

    def show_key(self, key: str) -> None:
        self.key = key
        if not self.waiting:
            self.setText(key.upper())
            self.setAccessibleName(t("auto.key_is", name=self.label, key=key.upper()))

    def keyPressEvent(self, event) -> None:
        if not self.waiting:
            super().keyPressEvent(event)
            return
        event.accept()
        if event.isAutoRepeat():                       # 按回车点开的，手还没松
            return
        name = QKeySequence(event.key()).toString()
        self.rest()
        if event.key() == Qt.Key.Key_Escape:
            return
        (self.picked if re.fullmatch("[A-Z0-9]", name) else self.odd).emit(name)

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        if self.waiting:
            self.rest()


class Changes(QFrame):
    """和默认不一样的每一项，能一项一项改回，也能全部改回。"""
    closed = Signal()

    class Row(QWidget):
        def __init__(self, change: Change, act):
            super().__init__()
            self.button = small(t("auto.change_back"), act, name=f"{t('auto.change_back')}：{change.name}")
            column = QVBoxLayout()
            column.setSpacing(1)
            column.addWidget(Text(change.name))
            column.addWidget(Text(t("auto.change", now=change.now, old=change.old), "note", "text2"))
            row = QHBoxLayout(self)
            row.setContentsMargins(0, 0, 0, 0)
            row.addLayout(column, 1)
            row.addWidget(self.button)

    def __init__(self, act):
        super().__init__()
        self.setObjectName("card")
        self.act, self.rows, self.shown = act, [], None
        self.title = Text(face="panel")
        self.no, self.all = small(t("set.no"), self._shut), small(t("auto.change_all"), self._all, "primary")
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(*look.CARD_PAD)
        self.box.setSpacing(look.ROW_GAP)
        self.box.addWidget(self.title)
        self.box.addWidget(Text(t("auto.reset_note"), "note", "text3"))
        foot = QHBoxLayout()
        foot.setSpacing(8)
        foot.addWidget(self.no)
        foot.addWidget(self.all)
        foot.addStretch(1)
        self.box.addLayout(foot)
        self.hide()

    def _all(self) -> None:
        self.act([change.control for change in self.shown])

    def _shut(self) -> None:
        if not self.isHidden():
            self.hide()
            self.closed.emit()

    def list(self, changes: tuple) -> None:
        if changes == self.shown:
            return
        self.shown, focus = changes, QApplication.focusWidget()
        if focus is not None and any(row.isAncestorOf(focus) for row in self.rows):
            self.no.setFocus()                         # 正点着的那一行要没了，焦点先挪开
        for row in self.rows:
            row.hide()
            row.deleteLater()
        self.rows = [self.Row(change, lambda change=change: self.act([change.control])) for change in changes]
        for i, row in enumerate(self.rows, 1):
            self.box.insertWidget(i, row)
        self.title.setText(t("auto.changed", n=len(changes)))
        if not changes:
            self._shut()


# ---- 路线和高度 ----
class RoutePanel(Setting):
    """跑哪条路线、飞多高、要不要补漏。没选到的那些小项不露出来，不起作用的写为什么。"""

    def __init__(self):
        super().__init__()
        column = self.roll()
        self.wait = Text(t("auto.next_all"), "small", "warn")
        column.addWidget(self.wait)
        # 跑哪条
        column.addWidget(Text(t("auto.route"), "panel"))
        self.wanted, self.group = "", QButtonGroup(self)       # wanted：点了「我画的」，可是还没有能跑的
        picks = {code: Pick(t(name), lambda code=code: self._route(code), trial) for code, name, trial in (
            ("default", "auto.r_default", False), ("mine", "auto.r_mine", False), ("recorded", "auto.r_rec", True), ("auto", "auto.r_plan", True))}
        self.picks, self.route = picks, {SOURCES[code]: pick.radio for code, pick in picks.items()}
        self.mine, self.recorded = choose((), self._pick_mine), choose((), self._pick_recorded)
        self.laps = number(1, 1, 20, 1, lambda n: plan().put({LAPS: int(n)}))
        self.minutes = number(20, 5, 60, 5, lambda n: plan().put({MINUTES: int(n)}))
        self.go_draw = small(t("auto.r_draw"), lambda: self.pressed.emit(Press("", "see_page", "map")))
        self.mine_line = Line(t("auto.r_which"), self.mine, t("auto.r_check"), fill=True)
        self.recorded_line = Line(t("auto.r_which"), self.recorded, fill=True)
        self.none_line = Line(t("auto.r_none"), self.go_draw)
        self.laps_line, self.minutes_line = Line(t("auto.r_laps"), self.laps), Line(t("auto.r_minutes"), self.minutes)
        self.trial = Text(t("auto.r_trial"), "small", "text2")
        after = {"mine": (self.none_line, self.mine_line, self.laps_line), "recorded": (self.recorded_line,), "auto": (self.minutes_line,)}
        for code, pick in picks.items():
            self.group.addButton(pick.radio)
            column.addWidget(pick)
            for line in after.get(code, ()):
                line.setContentsMargins(26, 0, 0, 0)
                column.addWidget(line)
        column.addWidget(self.trial)
        self.mount = choose([t(name) for _value, name in MOUNTS], lambda i: plan().put({MOUNT: MOUNTS[i][0]}))
        self.mount_line = Line(t("auto.mount"), self.mount)
        column.addWidget(self.mount_line)
        self._rides = ()                                       # 现在列着哪几种
        self.ride = choose((), lambda i: plan().put({RIDE: self._rides[i]}))
        self.ride_line = Line(t("auto.ride"), self.ride)
        column.addWidget(self.ride_line)
        # 飞多高
        column.addSpacing(6)
        column.addWidget(Text(t("auto.height"), "panel"))
        heights = QButtonGroup(self)
        self.recorded_pick = Pick(t("auto.h_rec"), lambda: plan().put({FOLLOW: False}))
        self.low_pick = Pick(t("auto.h_low"), lambda: plan().put({FOLLOW: True, LIFT: True}))
        self.recorded_height, self.low_height = self.recorded_pick.radio, self.low_pick.radio
        self.low_slide = Slide(LOWEST, HIGHEST, t("auto.height"), lambda metres: plan().put({FOLLOW: True, LIFT: True, CLEARANCE: float(metres)}))
        self.cruise_slide = Slide(CRUISE_FROM, CRUISE_TO, t("auto.h_cruise"), lambda metres: plan().put({CRUISE: float(metres)}))
        self.low, self.low_text, self.cruise = self.low_slide.slider, self.low_slide.text, self.cruise_slide.slider
        self.cruise_note, self.trees = Text(t("auto.h_cruise_note"), "small", "text2"), Text(t("auto.h_warn"), "small", "warn")
        self.last = Text(face="small", ink="text2")
        self.no_terrain = Text(face="small", ink="text2")
        for pick in (self.recorded_pick, self.low_pick):
            heights.addButton(pick.radio)
        for widget in (self.recorded_pick, self.low_pick, self.low_slide, self.cruise_slide, self.trees, self.last, self.no_terrain, self.cruise_note):
            column.addWidget(widget)
        # 补漏
        column.addSpacing(6)
        self.fill = flip(self._fill)
        self.fill_line = Line(t("auto.backfill"), self.fill)
        self.fill_minutes = number(20, 5, 60, 5, lambda n: plan().put({FILL: int(n)}))
        self.fill_minutes_line = Line(t("auto.fill_max"), self.fill_minutes)
        column.addWidget(self.fill_line)
        column.addWidget(self.fill_minutes_line)
        # 游戏扫一次能看多远。放最后：平时用不着改
        column.addSpacing(6)
        self.range = RangeLine(number, show_number, lambda: maps_of(plan().get), lambda: float(plan().get(CLEARANCE) or TREES))
        column.addWidget(self.range)
        column.addStretch(1)
        self._kept = 0                                         # 关掉补漏之前是几分钟，再打开还是它
        self._drawn, self._recorded = None, []                 # None：还没看过这台电脑上有哪些
        plan().changed.connect(self.sync)
        self.paint_style()

    # ---- 点了以后 ----
    def _route(self, code: str) -> None:
        """换路线。「我画的」「我录的」顺手把第一条填上；一条都没有就先不换，不然点开始只会报错。"""
        self.wanted, get = code, plan().get
        values = {SOURCE: SOURCES[code]}
        if code == "mine" and not str(get(FILE) or "").strip():
            self._drawn = drawn()
            if not self._drawn:
                self.sync()
                return
            values[FILE] = self._make(0)
            if not values[FILE]:
                return
        elif code == "recorded" and not str(get(RECORDING) or "").strip():
            self._recorded = recorded()
            if not self._recorded:                             # 翻到这一页以后才删光的，还用原来那条路线
                self.wanted = ""
                self.sync()
                return
            values[RECORDING] = self._recorded[0][1]
        self.wanted = ""
        plan().put(values)

    def _make(self, i: int) -> str:
        """写成能跑的。写不成说一声，设置不动。"""
        try:
            return runnable(self._drawn[i][2])
        except (OSError, ValueError):
            logger.warning("画的线转不成能跑的", exc_info=True)
            tell(self, t("auto.r_bad"))
            self.sync()
            return ""

    def _pick_mine(self, i: int) -> None:
        i -= self._extra
        if i >= 0 and (path := self._make(i)):
            self.wanted = ""
            plan().put({SOURCE: SOURCES["mine"], FILE: path})

    def _pick_recorded(self, i: int) -> None:
        plan().put({RECORDING: self._recorded[i][1]})

    def _fill(self, on: bool) -> None:
        minutes = int(plan().get(FILL) or 0)
        self._kept = minutes or self._kept
        plan().put({FILL: (self._kept or int(plan().default(FILL) or 20)) if on else 0})

    # ---- 照着设置画 ----
    def showEvent(self, event) -> None:
        self._drawn = None                                     # 翻到这一页才去看一次，不是每一拍都读盘
        super().showEvent(event)

    def sync(self) -> None:
        if self._drawn is None:
            self._drawn, self._recorded = drawn(), recorded()
            self.range.look()
        get = plan().get
        route, picked = route_of(get), self.wanted or route_of(get)
        self.wait.setVisible(flying(self.fed))
        if picked in self.picks:
            put(self.picks[picked].radio, True)
        else:                                                  # 试验路线，一个都不亮。自动互斥的一组要先放开才清得掉
            self.group.setExclusive(False)
            for pick in self.picks.values():
                put(pick.radio, False)
            self.group.setExclusive(True)
        self.trial.setVisible(picked == "trial")
        self.picks["recorded"].setVisible(bool(self._recorded) or route == "recorded")
        self.picks["mine"].setVisible(bool(self._drawn) or picked == "mine")      # 新画的在大地图上飞，没有以前画的就不摆
        self._show_mine(get, picked == "mine")
        self.recorded_line.setVisible(picked == "recorded" and bool(self._recorded))
        self.recorded_line.tell("" if Path(str(get(RECORDING) or "")).is_file() else t("auto.r_pick"), "warn")
        self._fill_combo(self.recorded, [name for name, _path in self._recorded],
                         next((i for i, (_name, path) in enumerate(self._recorded) if Path(path) == Path(str(get(RECORDING) or ""))), -1))
        self.minutes_line.setVisible(picked == "auto")
        minutes, laps = get(MINUTES) or plan().default(MINUTES) or 20, get(LAPS) or 1
        show_number(self.minutes, minutes)
        self.minutes_line.tell(*((t("auto.r_part_off"), "warn") if picked == "auto" and cannot_plan(get) else (t("auto.r_part", n=minutes), "text2")))
        show_number(self.laps, laps)
        self.mount_line.setVisible(route == "mine")             # 别的都不替他换坐骑，改了没反应的不露出来
        put(self.mount, next((i for i, (value, _name) in enumerate(MOUNTS) if value == get(MOUNT)), 0))
        self._show_ride(get(RIDE), route)
        self._show_height(get, route)
        self.range.sync(flying(self.fed), not why_no_aside(get))         # 默认路线、贴着飞、提前爬升没关：和任务真会飞现排那套的条件一样
        self._show_fill(get)

    def _show_ride(self, now, route: str) -> None:
        """「不骑乘」只有自己画的线、试验路线会照做，别的开跑时任务会改回来（KiboRouteTask._ride_to_fly）。连着跳没有量准过，哪种路线都会改回来，正选着它的才列出来。"""
        hold, hop, walk = (value for value, _name in RIDES)
        self._rides = tuple(value for value, _name in RIDES if value != hop or now == hop)
        self._fill_combo(self.ride, [t(name) for value, name in RIDES if value in self._rides], self._rides.index(now) if now in self._rides else 0)
        note = {hop: "auto.ride_hop_note", walk: "auto.ride_walk" if route in ("mine", "trial") else "auto.ride_fix"}.get(now)
        self.ride_line.tell(t(note) if note else "", "text2" if note == "auto.ride_walk" else "warn")

    def _show_mine(self, get, here: bool) -> None:
        file = str(get(FILE) or "").strip()
        at = next((i for i, (_name, path, _route) in enumerate(self._drawn) if file and Path(path) == Path(file)), -1)
        self._extra = 1 if file and at < 0 else 0              # 以前在旧界面挑的文件，或者画的那条已经删了，不在「我的路线」里
        names = [name for name, _path, _route in self._drawn]
        self._fill_combo(self.mine, ([line_name(file)] if self._extra else []) + names, 0 if self._extra else at)
        why = "auto.r_pick" if not file else "" if Path(file).is_file() else "auto.r_gone"
        self.mine_line.tell(t(why or "auto.r_check"), "warn" if why else "text2")
        some = bool(self._drawn or self._extra)
        self.none_line.setVisible(here and not some)
        self.mine_line.setVisible(here and some)
        self.laps_line.setVisible(here and some)

    @staticmethod
    def _fill_combo(combo, names: list, at: int) -> None:
        if [combo.itemText(i) for i in range(combo.count())] != names:
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(names)
            combo.blockSignals(False)
        put(combo, at)

    def _show_height(self, get, route: str) -> None:
        own, guess = _own(get), _by_guess(get)                          # own：没有录过高度的路线
        low = get(FOLLOW) is True and not (own and get(LIFT) is False)
        missing, height = terrain_missing(), getattr(actions.run_index().last(), "height", None) or ()
        none = bool(missing) and len(missing) >= len(maps_of(get))
        self.recorded_height.setText(t("auto.h_own" if own else "auto.h_rec"))
        put(self.low_height if low else self.recorded_height, True)
        self.low_height.setEnabled(low or not none)
        self.low_slide.setVisible(low and not guess)
        self.low_slide.show_value(get(CLEARANCE))
        self.cruise_slide.setVisible(guess)
        self.cruise_note.setVisible(guess)
        self.cruise_slide.show_value(get(CRUISE))
        self.trees.setVisible(low and not guess and (get(CLEARANCE) or 0) < TREES)
        self.last.say(t("auto.h_half", n=round(height[1])) if low and not own and len(height) == 2 else "")
        self.no_terrain.dress(ink="warn" if own else "text2")
        self.no_terrain.say(t("auto.h_high_none" if own else "auto.h_none") + data_pack.why() if none else
                            (t("auto.h_high") if own and not low else "")
                            + (t("auto.h_high_part" if own else "auto.h_part", maps="、".join(missing)) if missing and (own or low) else "")
                            + (t("auto.h_old", n=ROUGH_M) if low and _old_ground() else ""))

    def _show_fill(self, get) -> None:
        minutes, why = int(get(FILL) or 0), why_no_fill(get)
        put(self.fill, minutes > 0)
        self.fill_line.tell(why if minutes else "")
        self.fill_minutes_line.setVisible(minutes > 0 and not why)
        if minutes:
            show_number(self.fill_minutes, minutes)


# ---- 设置页上的「自动启动游戏」 ----
class BootPanel(Setting):
    """点开始以后，要不要替他打开游戏（主人 2026-12-25）。和「跑图习惯」里的「跑图前自动打开游戏」是同一项，那一块藏在进阶里，不好找。"""

    def __init__(self):
        super().__init__()
        self.boot = flip(lambda on: plan().put({BOOT: bool(on)}))
        self.line = Line(t("set.boot_line"), self.boot)
        self.box.addWidget(self.line)
        self.box.addStretch(1)
        plan().changed.connect(self.sync)
        self.paint_style()

    def sync(self) -> None:
        on, facts = plan().get(BOOT) is not False, self.fed.facts
        put(self.boot, on)
        self.line.tell(t("set.boot_off" if not on else "set.boot_desk" if facts is not None and facts.where == "desk" else "set.boot_on"))
        self.line.when.say(t("auto.next") if flying(self.fed) else "")


# ---- 跑图习惯 ----
class HabitsPanel(Setting):
    """几个开关，改过的游戏按键，和「全部改回默认」。"""

    def __init__(self):
        super().__init__(gap=6)
        self.ask = Ask()
        self.avoid, self.avoid_all = flip(self._avoid), small(t("auto.avoid_all"), lambda: plan().put(dict.fromkeys(AVOID, True)))
        self.aside, self.boot, self.check, self.month, self.frames = (flip(lambda on, key=key: plan().put({key: bool(on)}, now=key == MONTH))
                                                          for key in (ASIDE, BOOT, CHECK, MONTH, FRAMES))
        self.avoid_line = Line(t("auto.avoid"), self.avoid)
        self.pace = Slide(QUICKEST, SLOWEST, t("auto.pace"), lambda n: plan().put({SCAN: True, PACE: float(n)}), "auto.pace_n")
        self.pace.slider.setPageStep(1)
        self.pace_line = Line(t("auto.pace"), self.pace, fill=True)
        self.lines = {key: Line(t(name), switch) for key, name, switch in (
            (ASIDE, "auto.aside", self.aside), (BOOT, "auto.boot", self.boot), (CHECK, "auto.check", self.check), (MONTH, "auto.month", self.month), (FRAMES, "auto.frames", self.frames))}
        self.go, self.swaps = KeyBox(t("auto.key_go")), [KeyBox(f"{t('auto.key_swap')} {i}") for i in range(1, 5)]
        self.wrong = Text(face="small", ink="bad")
        for line in (self.avoid_line, *self.lines.values()):
            self.box.addWidget(line)
            if line is self.avoid_line:
                self.box.addWidget(self.avoid_all, 0, Qt.AlignmentFlag.AlignLeft)
                self.box.addWidget(self.ask)
                self.box.addWidget(self.pace_line)
        self.keys_when = Text(t("auto.next"), "note", "text3", wrap=False)
        title = QHBoxLayout()
        title.addWidget(Text(t("auto.keys")), 1)
        title.addWidget(self.keys_when)
        self.box.addLayout(title)
        keys = QWidget()
        flow = FlowLayout(keys, spacing=6)             # 四个人、正等着按键的时候，最窄处一行放不下
        for name, boxes in ((t("auto.key_go"), [self.go]), (t("auto.key_swap"), self.swaps)):
            group = QWidget()
            row = QHBoxLayout(group)
            row.setContentsMargins(0, 0, 6, 0)
            row.setSpacing(6)
            for widget in (Text(name, "small", "text2", wrap=False), *boxes):
                row.addWidget(widget)
            flow.addWidget(group)
        self.box.addWidget(keys)
        self.box.addWidget(self.wrong)
        self.changes = Changes(lambda controls: plan().reset(controls))
        self.changes.closed.connect(self._listed)
        self.box.addWidget(self.changes)
        foot = QHBoxLayout()
        self.told, self.undo = Text(face="small", ink="text2"), small(t("edit.undo"), lambda: plan().take_back())
        self.reset = small(t("auto.reset"), self._list)
        foot.addWidget(self.told, 1)
        foot.addWidget(self.undo)
        foot.addWidget(self.reset)
        self.box.addLayout(foot)
        self.box.addStretch(1)
        for i, box in enumerate((self.go, *self.swaps)):
            box.picked.connect(lambda name, i=i: self._key(i, name))
            box.odd.connect(self._odd)
        self.wrong.hide()
        self._pictures = 0
        plan().changed.connect(self.sync)
        self.paint_style()

    # ---- 点了以后 ----
    def _avoid(self, on: bool) -> None:
        if on:
            plan().put(dict.fromkeys(AVOID, True))
            return
        self.ask.ask(t("auto.avoid_ask"), t("auto.avoid_off"), t("auto.avoid_keep"), lambda: plan().put(dict.fromkeys(AVOID, False)), self.sync,
                     self.avoid)
        self.sync()

    def _key(self, i: int, name: str) -> None:
        """i 是第几个格子：0 往前走，1 起是换角色。"""
        key, keys = name.lower(), [plan().get(GO_KEY), *_swaps(plan().get)]
        if self._odd(name, fine=True):                 # 暂停键是 Alt+K 的，软件再去按 K，他按着 Alt 切窗口的那一下就把自己停住了
            return
        if key in (str(other).lower() for n, other in enumerate(keys) if n != i):
            self._say(t("auto.key_taken"))
            return
        self._say("")
        keys[i] = key
        plan().put({GO_KEY: key} if i == 0 else {SWAP_KEYS: ",".join(keys[1:])})

    def _odd(self, name: str, fine: bool = False) -> bool:
        """不能用的键，说为什么。fine：这个键本来能用，只看是不是快捷键里的。返回拦了没有。"""
        for which in (hotkeys.STOP, hotkeys.PAUSE):
            if name and name == split(own := hotkeys.key(which))[1]:
                self._say(t(f"auto.key_{which}", key=own))
                return True
        if not fine:
            self._say(t("auto.key_odd"))
        return not fine

    def _say(self, text: str) -> None:
        self.wrong.say(text)

    def _list(self) -> None:
        self.changes.list(changed())
        self.changes.show()
        self.reset.hide()                              # 上面已经有「全部改回」了
        self.changes.no.setFocus()

    def _listed(self) -> None:
        """那张单子收起来了，焦点留在这一排：刚改回的停在「撤销」上，没改的停在原来那个按钮上。"""
        undo = bool(plan().before)
        self.undo.setVisible(undo)
        self.reset.show()
        (self.undo if undo else self.reset).setFocus()

    # ---- 照着设置画 ----
    def showEvent(self, event) -> None:
        self._pictures = last_pictures()
        super().showEvent(event)

    def sync(self) -> None:
        get, busy = plan().get, flying(self.fed)
        count, asking = _dodging(get), not self.ask.isHidden()
        some = 0 < count < len(AVOID)                          # 以前在旧界面里一项一项改过
        put(self.avoid, count > 0 and not asking)
        self.avoid_line.tell(t("auto.avoid_some") if some else "")
        self.avoid_all.setVisible(some and not asking)
        self.pace.show_value(get(PACE))
        self.pace_line.tell(t("auto.next") + "。" if busy else t("auto.pace_note" if get(SCAN) is not False else "auto.pace_off"))      # 滑块占了大半行，右边再写就把名字挤成两行
        for key, switch in ((ASIDE, self.aside), (BOOT, self.boot), (CHECK, self.check), (MONTH, self.month), (FRAMES, self.frames)):
            put(switch, get(key) is True)
        idle = why_no_aside(get)
        self.lines[ASIDE].tell(idle or (t("auto.aside_note", n=4 if scan_range.metres() <= 100 else 8) if get(ASIDE) is True else t("auto.aside_off")), works=not idle)      # look_aside.TIMES、WIDE_TIMES
        desk = self.fed.facts is not None and self.fed.facts.where == "desk" and not tested.DESK        # 自己的桌面上也会看了的，两种一样
        self.lines[CHECK].tell(t("auto.check_desk" if desk else "auto.check_note" if get(CHECK) is True else "auto.check_off"), works=not desk)
        self.lines[BOOT].tell("" if get(BOOT) is True else t("auto.boot_off"))
        self.lines[MONTH].tell(t("auto.month_note") if get(MONTH) is True else "")
        kept = t("auto.frames_note" if self.fed.clean else "auto.frames_ask")        # 答应过自动删的才写会自动删
        size = t("auto.frames_last", n=self._pictures) if self._pictures else ""
        self.lines[FRAMES].tell(kept + size if get(FRAMES) is True else t("auto.frames_off"))
        for line in (self.avoid_line, *self.lines.values()):
            line.when.say((t("auto.now") if line is self.lines[MONTH] else t("auto.next")) if busy else "")
        self.keys_when.setVisible(busy)
        self.go.show_key(str(get(GO_KEY) or "w"))
        swaps = _swaps(get)
        for i, box in enumerate(self.swaps):
            box.setVisible(i < len(swaps))
            if i < len(swaps):
                box.show_key(swaps[i])
        changes, undo = changed(), bool(plan().before)
        self.changes.list(changes)
        self.reset.setEnabled(bool(changes))
        self.undo.setVisible(undo)
        self.told.setText(t("auto.reset_later" if busy else "auto.reset_done") if undo else "" if changes else t("auto.all_default"))


# ---- 重新校准 ----
class Watch(QObject):
    """盯着一次测量。量的时候「仅校准转向」开着，量完、没成、停了、没开成，都要写回去，不然下次点开始就只量不跑。
    界面那一块关掉了也照样盯。"""
    changed = Signal()
    GRACE_S, QUIET_S = 5., 1.                          # 点了开始、任务还没动起来，等这么久；停下来以后再等一拍，让状态机先说完为什么

    def __init__(self):
        super().__init__()
        self.phase, self.result, self.why = "", "", ""           # phase：空的是没在量、wait 等它动起来、busy 正在量
        self._begun = self._at = self._quiet = self._since = self._mine = self._state = None
        actions.before_start.append(self.tick)         # 刚量完就点了开始跑图：不等下一拍，先把开关写回去

    def on(self) -> bool:
        return bool(self.phase)

    def begin(self, window) -> str:
        """照旧键摆好，叫 actions.start_run。没开成返回为什么，和它一样。"""
        task = find()
        if not consent.risk(task):
            return "risk"
        self.phase, self.result, self.why = "wait", "", ""
        self._begun = self._at = _now()
        self._quiet, self._since, self._mine = None, datetime.now(BEIJING), None
        task.config[TURN_ONLY] = True                  # 倒数的时候也开着：数完就开始，中间没有别的地方可以摆
        follow(self, self.tick)
        refused = actions.start_run(window, ticket="", asked=True)          # 只量不跑，用不着看用卡的清单，选的是哪条路线也不要紧
        self._mine = actions._run.started_at           # 认得出后来的开始是不是这一次
        if refused:
            self._end(refused=True)
            self.changed.emit()
        else:
            self.tick()
        return refused

    def tick(self) -> None:
        if not self.phase:
            return
        now = _now()
        if self._mine is not None and actions._run.started_at != self._mine:
            self._end()                                # 又开了别的一趟，那一趟不能变成只量不跑
        elif going(find()):
            self.phase, self._quiet = "busy", None
        elif actions.counting():
            self._at = now
        elif self.phase == "wait":
            if self._stopped() or now - self._at >= self.GRACE_S:
                self._end()
        elif self._quiet is None:                      # 等游戏打开和真的开始之间，框架有一瞬两边都不算，不能马上当成完了
            self._quiet = now
        elif now - self._quiet >= self.QUIET_S:
            self._end()
        self.changed.emit()

    def _stopped(self) -> bool:
        return actions.stopped_at() is not None and actions.stopped_at() >= self._begun

    def _end(self, refused: bool = False) -> None:
        """收尾。先把开关写回去，后面哪一步出错都不耽误这一样。"""
        was, self.phase, self._quiet = self.phase, "", None
        find().config[TURN_ONLY] = False
        if refused:
            return
        try:
            self.result, self.why = ("stopped", "") if was == "wait" else self._outcome()
        except Exception:
            logger.exception("量没量成没认出来")
            self.result, self.why = "bad", ""
        if self.result == "good" and (mode := getattr(_window(), "_kibo_mode", None)) is not None:
            mode.prefs.put(turned=f"{datetime.now(BEIJING):%Y-%m-%d %H:%M}")
        if (state := _state()) is not None:
            state.dismiss()                            # 状态机把它当成一趟没飞起来的跑图，会说「要你帮忙」。这里已经说清楚了

    def _outcome(self) -> tuple:
        """(量没量成, 为什么)。照说过的话认，数字变没变说明不了：可能正好一样。"""
        said = self._said()
        if any(MEASURED in text for text in said):
            return "good", ""
        if self._stopped():
            return "stopped", ""
        if why := next((t(words) for text in said for mark, words in WHY if mark in text), ""):
            return "bad", why
        case = run_index.ending(said)[1]
        if case == "setting" and (need := to_change(next(text for text in said if classify(text) == case))):
            return "bad", f"{t('case.setting.short')}：{need.rstrip('。')}"           # 开跑前核对拦下的：改哪一项、在哪改，只写在这里，首页那三步这时候不出
        return "bad", t(f"case.{case}.short") if case not in ("", "other") else ""

    def _said(self) -> list:
        """这一次说过的话，从新到旧：状态机听到的（游戏没打开时只有它知道），和这趟的日志。"""
        notes, index, log = getattr(getattr(_state(), "tracker", None), "notes", ()), actions.run_index(), []
        path = index.root / index.folder_since(self._since) / "log.jsonl"
        for line in path.read_text("utf-8", errors="replace").splitlines() if path.is_file() else ():
            try:
                log.append(str(json.loads(line)["event"]))
            except (ValueError, KeyError):             # 每秒一行的位置，还有写到一半的最后一行
                continue
        return [text for clock, text in reversed(notes) if clock >= self._begun] + log[::-1]


_watch: Watch | None = None


def watch() -> Watch:
    global _watch
    if _watch is None:
        _watch = Watch()
    return _watch


def flying(feed) -> bool:
    """正在跑图。只量不跑的不算，在「任务列表」那边开始量的也不算：那时状态条写的是「正在量」，这一页不能说成别的。"""
    return going(find()) and not watch().on() and not getattr(feed.facts, "testing", False)


class CalibPanel(Setting):
    """量一次鼠标动多少、镜头转多少。点之前写清会怎样，没勾风险不能点。"""

    def __init__(self):
        super().__init__()
        self.asking = False
        self.what, self.last = Text(t("auto.c_what"), "small", "text2"), Text(face="note", ink="text3")
        self.start = small(t("auto.calib_go"), lambda: self._ask(True), "tonal")
        self.why = Text(face="small", ink="text2")     # 「开始量」点不了的原因
        self.front = QWidget()
        front = QHBoxLayout(self.front)
        front.setContentsMargins(0, 0, 0, 0)
        front.setSpacing(8)
        front.addWidget(Pill(t("auto.trial"), "warning"))
        front.addWidget(self.last, 1)
        front.addWidget(self.start)
        self.box.addWidget(self.what)
        self.box.addWidget(self.front)
        self.box.addWidget(self.why)
        # 点之前
        self.card = QFrame()
        self.card.setObjectName("card")
        inside = QVBoxLayout(self.card)
        inside.setContentsMargins(*look.CARD_PAD)
        inside.setSpacing(look.ROW_GAP)
        self.how, self.place = Text(t("auto.c_how")), Text(t("auto.c_place"))
        self.closed, self.desk = Text(t("auto.c_closed"), "small", "text2"), Text(t("auto.c_desk"), "small", "text2")
        self.danger, self.risk = Text(t("first.risk_text"), "small", "warn"), QCheckBox(t("first.risk_box"))
        self.risk.clicked.connect(self._tick_risk)
        self.need = Text(t("first.risk_wait"), "small", "text2")
        self.never, self.go = small(t("set.no"), lambda: self._ask(False)), small(t("auto.c_go"), self._go, "primary")
        for widget in (self.place, self.how, self.closed, self.desk, self.danger, self.risk, self.need):
            inside.addWidget(widget)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addWidget(self.never)
        buttons.addWidget(self.go)
        buttons.addStretch(1)
        inside.addLayout(buttons)
        self.box.addWidget(self.card)
        # 量的时候，和量完
        self.settled = actions.Settled()               # 「停止」刚冒出来的那一会儿，手还冲着「开始量」去
        self.stop = Button(t("tray.stop"), "stop", "primary", "small")
        self.stop.setObjectName("stopNow")
        self.stop.clicked.connect(self._stop)
        self.told, self.note = Text(face="step"), Text(t("auto.c_good_note"), "small", "text2")
        self.again, self.ok = small(t("auto.c_again"), lambda: self._ask(True)), small(t("auto.c_ok"), lambda: self._ask(False), "primary")
        self.box.addWidget(self.told)
        self.box.addWidget(self.note)
        row = QHBoxLayout()
        row.setSpacing(8)
        for button in (self.stop, self.again, self.ok):
            row.addWidget(button)
        row.addStretch(1)
        self.box.addLayout(row)
        self.box.addStretch(1)
        self.refused = ""
        watch().changed.connect(self.sync)
        self.paint_style()

    def _ask(self, on: bool) -> None:
        self.asking, self.refused = on, ""
        watch().result = ""
        self.sync()
        (self.never if on else self.start).setFocus()

    def _tick_risk(self, on: bool) -> None:
        """和首页那个勾是同一个。只有本人点了才写。"""
        consent.set_risk(find(), bool(on))
        self.sync()

    def _go(self) -> None:
        if not consent.risk(find()) or going(find()):
            self.sync()
            return
        window = main_window(self)
        why, bar = watch().begin(window), getattr(window, "run_bar", None)
        self.asking, key = bool(why), bar.hotkey() if bar is not None else ""
        self.refused = {"": "", "hotkey": t("start.hotkey_need_note", key=key) if key else t("state.need.hotkey_none"),
                        "owner": t("toast.remote"), "busy": t("auto.c_busy_run"), "soon": t("toast.wait_a_sec"),
                        "none": t("toast.not_ready")}.get(why, t("auto.c_bad_plain"))
        self.sync()

    def _stop(self) -> None:
        if self.settled:
            actions.stop_all()

    def sync(self) -> None:
        from ok import og
        one, task = watch(), find()
        busy, risk, manager = one.on(), consent.risk(task), getattr(og, "device_manager", None)
        desk = manager is not None and manager.uses_child_session() is not True
        idle = not (busy or one.result or self.asking)
        taken, focus = going(task) and not busy, QApplication.focusWidget()
        measuring = t("auto.c_desk_on" if desk else "auto.c_back_on")
        wait = t("auto.c_busy_run") if flying(self.fed) else measuring     # 别处开始的，跑图还是量，照实说
        held = focus is not None and (focus is self.stop or self.card.isAncestorOf(focus))
        for widget in (self.what, self.front):
            widget.setVisible(idle)
        self.start.setEnabled(not taken and task is not None)
        self.why.say("" if not idle else t("toast.not_ready") if task is None else wait if taken else "")
        turned = getattr(self.mode(), "prefs", None) and self.mode().prefs.data.get("turned")
        self.last.setText(t("auto.calib_last", date=_day(turned)) if isinstance(turned, str) else "")
        # 点之前
        asking = self.asking and not busy
        self.card.setVisible(asking)
        game = actions.game_open(manager)
        self.closed.setVisible(not game)
        self.desk.setVisible(desk)
        for widget in (self.danger, self.risk):
            widget.setVisible(not risk)
        put(self.risk, risk)
        self.go.setEnabled(risk and not taken)
        self.need.say(t("first.risk_wait") if not risk else wait if taken else self.refused)
        self.need.dress(ink="bad" if risk and self.refused else "text2")
        # 量的时候，和量完
        self.stop.setVisible(busy)
        self.settled.show("stop" if busy else None)
        if busy:
            left = actions.counting()
            self.told.say(t("state.count.say", n=left) if left else measuring)
        else:
            self.told.say({"good": t("auto.c_good"), "stopped": t("auto.c_stopped"),
                           "bad": t("auto.c_bad", why=one.why) if one.why else t("auto.c_bad_plain")}.get(one.result, "") if not self.asking else "")
        self.told.dress(ink="good" if one.result == "good" and not busy else "text")
        done = bool(one.result) and not busy and not self.asking
        self.note.setVisible(done and one.result == "good")
        self.again.setVisible(done and one.result != "good")
        self.ok.setVisible(done)
        if held and (busy or done):                    # 按着的那个收起来了，焦点交给接替它的，见 Ask.ask
            (self.stop if busy else self.ok).setFocus()


def _day(at: str) -> str:
    try:
        day = datetime.strptime(at[:10], "%Y-%m-%d")
    except ValueError:
        return at
    return t("set.date", month=day.month, day=day.day)
