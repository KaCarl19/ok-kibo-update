"""界面上的动作：每件事一个函数，按钮、停止键、小窗调的都是同一个。这里只开始或停止任务，不发任何键鼠输入。

开始和接着跑返回空串就是成了，不然是为什么没开始，由界面接着办：
    risk 没勾风险，把那个勾圈出来，绝不替人打   hotkey 用自己的桌面跑、停止键却不能用，先让他换一个   day 已经不是同一个游戏日，没有可接的
    soon 一秒内连点了两下，不算   busy 已经在跑   owner 别的程序占着   none 软件还没准备好
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import time

from src.ui.texts import t

RISK, SOURCE, MAP, FIRST = "我已了解键鼠模拟的封号风险", "路线来源", "整图地图", "从第几段开始"
FILE, FOLLOW, CLIMB, REFILL = "录制文件", "贴地 30 米（试验）", "地形提前爬升", "跑完后补飞(分钟)"
REPLAY = "回放我的录制"                 # 「路线来源」里的一个值
EGGS, PICKING = "去捡蛋", ("first_r2", "捡蛋")          # 也是「路线来源」里的一个值；第一次用要点头，记在 consent 里
HUNT, HUNTING = "反复打一种奇波", ("first_r2", "打群落")    # 同上。单子怎么写见 docs/spec/hunt.md
SENDING = "first_r2", "家园派驻"       # 照单子派驻家园，第一次用要点头。和 home/dispatch.FIRST 是同一个，测试会对
GOTO, EGGS_AFTER = "去一个地方", "跑完顺便捡蛋"
BACK = "ChildSession"                  # 截图方式里的一个值：游戏在后台桌面里跑
PAID = "允许操作氪金内容"              # AI 操控通道的一项设置，这里只会关掉它，绝不打开
COUNT_S = 5                            # 用我现在的桌面跑，先数这么久，让人把手拿开
SOON_S = 1.
FLIP_S = .8                            # 按钮上的字刚换过的这一会儿，点了不算
RESTORE = Path("user_data") / "runs" / "restore_map.json"      # 借用着跑图的设置没还。软件中途没了，下次打开照它还回去
before_start = []                      # 窗口登记进来，开始之前逐个叫一声：锁上「调整界面」这类事
logger = logging.getLogger(__name__)


@dataclass
class _Run:
    stopped_at: float | None = None    # 最近一次有人点停止的时刻
    started_at: float = float("-inf")
    due: float | None = None           # 倒数到什么时候
    launch: object = None              # 数完要做的事
    cleared: bool = False              # 新的一趟已经把上一趟的进度清掉了
    lent: dict | None = None           # 借用着的设置：{键: (原来的, 借成的)}
    timer: object = None               # 数数、等着还的时候才走。一直是同一个，不在它自己的回调里销毁


_run = _Run()
_now = time.monotonic


def game_open(manager) -> bool:
    """游戏窗口在不在。自己桌面上的窗口，框架直接拿系统回的 1 和 0 来用，后台桌面的是真和假，都要认。"""
    return bool(getattr(getattr(manager, "hwnd_window", None), "exists", False))


def run_index():
    """每趟的索引。窗口开着时用 UiState 手里那份，不重新读盘。"""
    from ok import og
    from src.kibo.run_index import RunIndex
    state = getattr(getattr(og, "main_window", None), "_kibo_state", None)
    return state.index if state is not None else RunIndex()


def _waiting(controller, task) -> bool:
    check = getattr(controller, "is_task_pending", None)
    return callable(check) and check(task) is True


def stop_all(at_once: bool = False) -> list:
    """停掉正在做的、排着队等游戏打开的，别的程序占着游戏也收回来。返回停了哪些任务；没有在做的事就什么都不动。

    反复打奇波的那一趟，头一下先让它收尾：停手，把世界等级调回去，再自己结束，十几秒到一两分钟。正在收尾时再叫一次，才马上放手。at_once：不等它收尾。"""
    before, _run.stopped_at = _run.stopped_at, _now()
    twice = before is not None and _run.stopped_at - before < SOON_S             # 连点了两下、停止键按着没松，算同一下
    cancel_count()
    from ok import og
    from ok.ui.qt.tasks.tasks_page import stop_task
    from src.ui import ok_patches
    executor = getattr(og, "executor", None)
    if executor is None:
        return []
    controller = getattr(getattr(og, "app", None), "start_controller", None)
    hunter = None if at_once else next((task for task in list(executor.onetime_tasks) if _close_hunt(task, twice)), None)
    for task in list(executor.onetime_tasks):                  # 看一遍家园这类作业，借的是通道
        if (errand := getattr(task, "errand", None)) is not None and errand.report is None:
            errand.halt = True
    stopped = [task for task in list(executor.onetime_tasks) if task is not hunter and (task.enabled or _waiting(controller, task))]
    for task in stopped:
        stop_task(task)
    if any(type(task).__name__ == "AIControlTask" for task in stopped):
        ok_patches.hold_ai_channel()           # 停下来以后才记：通道还开着时记，看着它的那条线会当成有人刚亲手打开
    if not (stopped or hunter) and getattr(controller, "starting", False):
        controller.cancel_start()
    owner = getattr(executor, "exclusive_owner", None)
    if owner is not None:
        executor.release_exclusive(owner)
    return [hunter, *stopped] if hunter else stopped


def press_stop(let_go: bool = False) -> None:
    """按钮上的停止。let_go：上面写的是「马上放手」。写着「停止」、点下去那一刻它正好自己开始收尾的，本来就在停了，不能当成马上放手。"""
    if let_go or not closing_hunt():
        stop_all(at_once=let_go)


def _close_hunt(task, twice: bool) -> bool:
    """这个任务正在反复打奇波：叫它收尾。已经在收尾了返回假，由外面马上停掉；twice 是还是刚才那一下，照样等它收尾。"""
    from src.kibo.channel.orders import winding
    loop = getattr(task, "hunt", None)
    if loop is None or not task.enabled or loop.phase == "done":
        return False
    if winding(loop):
        return twice
    loop.stop()
    if task.paused:                    # 刚按了暂停、流程还没走到停下来等人那一步的：不解开的话，它随后停下来等人点「继续」，尾巴永远收不了
        task.unpause()
    return True


def closing_hunt() -> bool:
    """反复打奇波的那一趟正在收尾，还没停好。"""
    from src.kibo.channel.orders import winding
    task = _task()
    loop = getattr(task, "hunt", None)
    return loop is not None and task.enabled and loop.phase != "done" and winding(loop)


def answer_hunt(key: str, choice: str) -> bool:
    """反复打奇波的停下来问的那一句，用户点了哪一项。暂停着的也接着走。已经不是这一问了就不算，返回假。"""
    task = _task()
    loop = getattr(task, "hunt", None)
    if loop is None or not loop.reply(choice, key):
        return False
    if task.paused:
        resume_run()
    return True


def stopped_at():
    """最近一次有人点停止、按停止键的时刻（time.monotonic）。状态机靠它分清是人停的还是自己停的。"""
    return _run.stopped_at


def heard(stop):
    """包住框架自己的停止。旧任务页上的按钮不经过 stop_all，不记下时刻，状态机只看到任务没了，会说成出了事。"""
    def stop_task(task) -> None:
        _run.stopped_at = _now()
        stop(task)
    stop_task._kibo_heard = True
    return stop_task


class Settled:
    """按钮上的字是不是换过一会儿了。界面卡一下的时候，手冲着「开始」去，按下去那里已经是「停止」，所以字刚换过时点了不算。
    首页的大按钮、状态条上「去处理」变成「停止」的那个位置、小窗上的停止都用它。停止键不走这里，任何时候都管用。"""

    def __init__(self):
        self.word, self.at = None, float("-inf")

    def show(self, word) -> None:
        """每次画出来都叫一声。word 是上面写着什么，藏着的给 None。"""
        if word != self.word:
            self.word, self.at = word, _now()

    def __bool__(self) -> bool:
        return self.word is not None and _now() - self.at >= FLIP_S


def close_channel() -> None:
    """关掉给别的 AI 程序用的接口。没人再点开之前，它不会自己打开。"""
    task = _task("AIControlTask")
    if task is not None and task.enabled:
        from ok.ui.qt.tasks.tasks_page import stop_task
        from src.ui import ok_patches
        stop_task(task)
        ok_patches.hold_ai_channel()


def forbid_paid() -> None:
    """收回「允许操作付费内容」。正开着的接口打开时把这项抄了一份，那份也要收回。"""
    if (task := _task("AIControlTask")) is not None:
        task.config[PAID] = task.allow_paid = False


# ---- 开始、接着跑 ----
def _task(name="KiboRouteTask"):
    from ok import og
    executor = getattr(og, "executor", None)
    return executor.get_task_by_class_name(name) if executor is not None else None


def waiting(task) -> bool:
    """点了开始，还排着队等游戏打开。"""
    from ok import og
    return _waiting(getattr(getattr(og, "app", None), "start_controller", None), task)


def _going(task) -> bool:
    return bool(task.enabled or getattr(task, "running", False) or waiting(task))


def _refusal(task) -> str:
    from ok import og
    if task is None or getattr(og, "device_manager", None) is None:
        return "none"
    if getattr(og.executor, "exclusive_owner", None) is not None:
        return "owner"
    if _going(task):
        return "busy"
    card = getattr(getattr(getattr(og, "main_window", None), "about_tab", None), "update_card", None)
    if getattr(card, "_busy", False) is True and card.check_progress.isHidden():        # 正在下载新版本，好了软件自己就重开：跑到一半会被掐断
        return "update"
    if task.config.get(RISK) is not True:
        return "risk"
    bar = getattr(getattr(og, "main_window", None), "run_bar", None)
    key = bar.hotkey() if bar is not None else ""
    return "" if og.device_manager.uses_child_session() or key and getattr(bar, "_kibo_hotkey_ok", True) else "hotkey"


def start_run(window=None) -> str:
    """开始跑图，从第 1 段起。选的是哪条路线就跑哪条，不改。window 是现在这个窗口，框架第一次跑任务的说明会挂在它上面。"""
    return _start(window, 1)


def fly_map(name: str, seg: int = 1, window=None) -> str:
    """跑指定的一张图（或「两图都跑」），从第 seg 段起。给 AI 通道用：只借这一趟，用户平时选的路线不动。"""
    return _start(window, seg, {SOURCE: "整图全覆盖", MAP: name})


def fly_line(path, window=None) -> str:
    """飞地图上画好、算好的那条线（line_route 存下来的文件）。只借这一趟，用户平时选的路线和高度飞完原样还回去。

    线上没有录制的高度，只能照真实地形飞；补飞是给整张图用的，这里关掉，不然飞完一条短线还会到处补。"""
    return _start(window, 1, {SOURCE: REPLAY, FILE: str(path), FOLLOW: True, CLIMB: True, REFILL: 0})


def fetch_eggs(name: str, window=None) -> str:
    """把这张图（或「两图都跑」）上知道有蛋的蛋巢都去捡一遍。第一次用还没点过头返回 first，由界面去问。只借这一趟的设置。"""
    from src.kibo import consent
    return _start(window, 1, {SOURCE: EGGS, MAP: name, FOLLOW: True, CLIMB: True, REFILL: 0}) if consent.given(*PICKING) else "first"


def hunt(window=None, **order) -> str:
    """照单子反复打一种奇波，order 是 hunt_hands.write_order 的参数，不给就照上次那一张；单子不对抛 ValueError，写着哪里不对。第一次用还没点过头返回 first。只借这一趟的设置。"""
    from src.kibo import consent
    from src.tasks import hunt_hands
    if not consent.given(*HUNTING):
        return "first"

    def write():
        try:
            return hunt_hands.write_order(**order) if order else hunt_hands.read_order()
        except OSError as error:                               # 硬盘满了，或者正被别的程序占着
            raise ValueError(t("hunt.not_kept")) from error
    return _start(window, 1, {SOURCE: HUNT, FOLLOW: True, CLIMB: True, REFILL: 0}, write)


def go_to(goal, window=None) -> str:
    """飞到一个地方停下。goal 是 goto.find、goto.settle 给的。只借这一趟的设置。"""
    from src.kibo import goto
    return _start(window, 1, {SOURCE: GOTO, FOLLOW: True, CLIMB: True, REFILL: 0, EGGS_AFTER: False}, late=lambda: goto.write_order(goal))


def pause_run() -> None:
    """先停在原地，过会儿接着跑。松开按键由任务自己做，不会松的（没有 KEYS_UP_ON_PAUSE）不许暂停。"""
    task = _task()
    if task is not None and task.enabled and not task.paused and getattr(task, "KEYS_UP_ON_PAUSE", False) is True:
        task.pause()


def resume_run(seg: int | None = None, window=None) -> str:
    """接着跑。暂停着就继续；停下了就从第 seg 段再开始，只在同一个游戏日里管用。"""
    from ok import og
    task = _task()
    held = lambda: task.enabled and (task.paused or getattr(og.executor, "paused", False))
    if task is not None and held():
        return "soon" if _run.due is not None else when_ready(lambda: held() and task.unpause())
    if _refusal(task):
        return _refusal(task)
    from datetime import datetime
    from src.kibo.records import BEIJING
    from src.kibo.run_index import BOTH, MAPS, day_of
    last = run_index().last_map()
    if seg is None or last is None or last.ended_day != day_of(datetime.now(BEIJING)):
        return "day"
    # 段号只对第一张要跑的图起作用。停下的不是现在选的第一张，得先借成只跑停下的那一张
    name, chosen = MAPS.get((last.regions or ("",))[-1]), task.config.get(MAP)
    borrow = {MAP: name} if name and name != chosen and (chosen, name) != (BOTH, MAPS["xysg"]) else None
    return _start(window, int(seg), borrow)


def _start(window, seg, borrow=None, prepare=None, late=None) -> str:
    """prepare 是开始之前要写下来的，比如打群落的单子。正在跑的那一趟可能就照着它，所以确定能开始了才写。
    late 也是，不过等数完秒真要开始了才写：数秒时反悔的，上一回写的还在，「再去一次」照着它。"""
    from ok import og
    if just_started() or _run.due is not None:
        return "soon"
    task = _task()
    if refusal := _refusal(task):
        return refusal
    if prepare:
        prepare()
    _run.started_at = _now()

    def launch():
        if _refusal(task):                                     # 数数的时候把勾取消了、别的程序占着了
            return
        if late:
            late()
        from PySide6.QtWidgets import QApplication
        from ok.ui.qt.tasks.tasks_page import start_task
        from src.kibo import watch
        for each in before_start:
            try:
                each()
            except Exception:                                  # 锁不上界面不能拦着跑图
                logger.exception("开始之前要做的事出了错")
        watch.shared().stop(handover=True)                     # 跑图时本来就在看
        restore_map()                                          # 上次借的要是还没还，先还了再说
        task.config[FIRST] = seg
        if borrow:
            _borrow(task, borrow)
        task.went = None                                       # 上一趟说过的话清掉：这一趟要是没等到游戏就停了，别被当成是它的结果
        getattr(task, "info", {}).clear()
        start_task(task, window or QApplication.activeWindow() or getattr(og, "main_window", None))
    return when_ready(launch)


def when_ready(launch) -> str:
    """在后台跑，马上就动。用我现在的桌面，先数几秒让人把手拿开；开始和暂停以后接着跑都一样。"""
    from ok import og
    if og.device_manager.uses_child_session():
        launch()
    else:
        _run.due, _run.launch = _now() + COUNT_S, launch
        _every(100)
    return ""


def just_started() -> bool:
    return _now() - _run.started_at < SOON_S


def counting() -> int:
    """倒数还有几秒，没在数是 0。"""
    return max(1, -int((_now() - _run.due) // 1)) if _run.due is not None else 0


def cancel_count() -> None:
    _run.due = _run.launch = None


def press(button, window=None):
    """首页大按钮按下去，button 是 View 里那个。不归这里管的返回 None，由窗口自己做。

    点完开始一秒内再点不算，免得连点两下变成开始又停止。停止键不走这里，任何时候都管用。"""
    if button.do not in ("start_run", "resume_run", "fetch_eggs", "stop_all", "cancel_count"):
        return None
    if just_started():
        return "soon"
    if button.do == "resume_run":
        return resume_run(button.arg, window)
    if button.do == "start_run":
        return start_run(window)
    if button.do == "fetch_eggs":
        return fetch_eggs(button.arg, window)
    press_stop(button.arg is True) if button.do == "stop_all" else cancel_count()
    return ""


# ---- 借用跑图的设置 ----
def _borrow(task, values) -> None:
    """先写下来再改，软件这时候没了，下次打开也还得回去。"""
    lent = {key: (task.config.get(key), value) for key, value in values.items()}
    try:
        RESTORE.parent.mkdir(parents=True, exist_ok=True)
        RESTORE.write_text(json.dumps(lent, ensure_ascii=False), encoding="utf-8")
    except OSError:
        logger.warning("借用的设置没写下来", exc_info=True)
    _run.lent, _run.cleared = lent, False
    for key, value in values.items():
        task.config[key] = value
    _every(500)


def restore_map() -> None:
    """把借用的设置还回去。哪一项用户这时候自己改过，那一项就听用户的。软件打开时也叫一声。"""
    task = _task()
    if task is None:
        return                                                 # 任务还没装好，要还的先留着
    lent, _run.lent = _run.lent, None
    try:
        saved = json.loads(RESTORE.read_text(encoding="utf-8"))
        if "lent" in saved:                                    # 老版本只借地图，写的是这个样子
            saved = {MAP: (saved["mine"], saved["lent"])}
        lent = lent or {key: (mine, value) for key, (mine, value) in saved.items()}
        RESTORE.unlink()
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("借用的设置读不出来，还不回去", exc_info=True)
    for key, (mine, value) in (lent or {}).items():
        if task.config.get(key) == value:
            task.config[key] = mine


def _tick() -> None:
    if _run.due is not None and _now() >= _run.due:
        launch = _run.launch
        cancel_count()
        try:
            launch()
        except OSError:                                        # 要写的没写下来。点的那一下早过去了，没有人接着，自己说一声
            logger.exception("数完秒没开始成")
            from ok.core.notifications import alert_error
            alert_error(t("hunt.not_kept"))
    if _run.lent and (task := _task()) is not None:
        flying = bool((task.info or {}).get("进度"))
        _run.cleared = _run.cleared or task.enabled and not flying
        early = _run.lent.keys() == {MAP}                      # 地图任务一起飞就读过了，读过就还；别的飞的时候还会再看，停了才还
        if not _going(task) or early and _run.cleared and task.enabled and flying:
            restore_map()
    if _run.due is None and not _run.lent:
        _stop_timer()


def _every(ms: int) -> None:
    if _run.timer is None:
        from PySide6.QtCore import QTimer
        _run.timer = QTimer()
        _run.timer.timeout.connect(_tick)
    _run.timer.start(ms)


def _stop_timer() -> None:
    if _run.timer is not None:
        _run.timer.stop()
