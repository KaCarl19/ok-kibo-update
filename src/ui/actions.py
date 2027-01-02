"""界面上的动作：每件事一个函数，按钮、停止键、小窗调的都是同一个。这里只开始或停止任务，不发任何键鼠输入。

开始和接着跑返回空串就是成了，不然是为什么没开始，由界面接着办：
    risk 没勾风险，把那个勾圈出来，绝不替人打   hotkey 用自己的桌面跑、停止键却不能用，先让他换一个   day 已经不是同一个游戏日，没有可接的
    soon 一秒内连点了两下，不算   busy 已经在跑   owner 别的程序占着   none 软件还没准备好
    admin 游戏是用管理员身份开的、软件不是，动不了它。只有用自己的桌面跑才有
    tested 有一样要先问他：选了有人跑坏过的，或者游戏里的三样软件看不到、要他自己对（to_ask）。什么都没开始，问完了再叫一次同一个
    cards 这一趟路上会去抓特殊奇波，用卡的清单还没给人看过。什么都没开始：摊开清单，他点完了，带着 ticket 再叫一次同一个
    abroad 玩的外服这一样还没做好   first_chest、first_egg 捡宝箱、捡蛋还没点过头，first_new_ 开头的是这个外服还没人试过   nothing 要做的都做完了   wait 游戏资料正在展开。这几种只有「每天刷新」（do_daily）会回
ticket 是他点头拿到的凭证（capture_plan.agree），空串是「这次只记不抓」，None 是还没问过。没开始成的，这里把凭证收回。
asked、ask：to_ask 那几样，开始跑图、接着跑平时都问，asked 是没有地方问、不问了（任务开跑时自己会再看一次）；别的几种由界面说要问（ask）才问，AI 叫的没有人答。
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
import json
import logging
import os
from pathlib import Path
import time

from src.kibo import catch_skips
from src.ui.texts import t

RISK, SOURCE, MAP, FIRST = "我已了解键鼠模拟的封号风险", "路线来源", "整图地图", "从第几段开始"
FILE, FOLLOW, CLIMB, REFILL = "录制文件", "贴地 30 米（试验）", "地形提前爬升", "跑完后补飞(分钟)"
REPLAY = "回放我的录制"                 # 「路线来源」里的一个值
AUTO, LEFT = "自动规划未扫奇波", "只飞今天没看过的"          # 「让软件规划」存的值；真跑的时候借的是整图加这一项，见 planned
LOOKS = "只去看没看清的"                # 照整图那样飞，可是一段路线都不飞，只飞去看没看清的特殊奇波。只借，见 look_rest
WHOLE, ON_FOUND, CATCH = "整图全覆盖", "发现后", "记录并去抓"       # 跑整张图；「发现后」这一项，和它里头去抓的那个值
EGGS, PICKING = "去捡蛋", ("first_r2", "捡蛋")          # 也是「路线来源」里的一个值；第一次用要点头，记在 consent 里
HUNT, HUNTING, DRESSING, PICKING_SQUAD = "反复打一种奇波", ("first_r2", "打群落"), ("first_r2", "换编队"), ("first_r2", "换小队")    # 同上。单子怎么写见 docs/spec/hunt.md
SENDING = "first_r2", "家园派驻"       # 照单子派驻家园，第一次用要点头。和 home/dispatch.FIRST 是同一个，测试会对
GOTO, EGGS_AFTER = "去一个地方", "跑完顺便捡蛋"
CHESTS, ON_MIMIC = "去捡宝箱", "碰到宝箱怪"              # 前一个也是「路线来源」的一个值。这几个和跑图任务里同名的一样，测试会对
MIMICS = {"leave": "不管它", "catch": "特殊的就抓"}
CHESTING, CATCHING = ("first_r2", "捡宝箱"), ("first_r2", "抓宝箱怪")
CLEAR, CLEARING = "被奇波缠上先打掉", ("first_r2", "打掉缠上来的奇波")          # 捡蛋、捡宝箱共用。没点过这一条的照旧捡，只是不还手
BACK = "ChildSession"                  # 截图方式里的一个值：游戏在后台桌面里跑
PAID = "允许操作氪金内容"              # AI 操控通道的一项设置，这里只会关掉它，绝不打开
COUNT_S = 5                            # 用我现在的桌面跑，先数这么久，让人把手拿开
SOON_S = 1.
FLIP_S = .8                            # 按钮上的字刚换过的这一会儿，点了不算
FLICK_S = .6                           # 暂停键离上一下不到这么久的，算同一下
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
    ticket: tuple = ()                 # 数完要带上的凭证
    daily: tuple = ()                  # 最近开始的那一趟是从「每天刷新」开始的：(做哪张图, 勾着的几样…)
    again: tuple = ()                  # 那一趟是「再跑一遍」「再去看看」：要跑的 (图, 从第几段)…，捡宝箱的是要去的图
    tapped: float = float("-inf")      # 暂停键上一下是什么时候按的
    later: bool = False                # 按过暂停键，可任务还排着队等游戏打开：轮到它就停
    opening: bool = False              # 正在叫框架开始：第一次运行的说明框可能还开着，等他点
    lent: dict | None = None           # 借用着的设置：{键: (原来的, 借成的)}
    timer: object = None               # 数数、等着还的时候才走。一直是同一个，不在它自己的回调里销毁
    nobody: bool = False               # 最近那次停止不是人点的：暂停着半小时没人理，软件自己停的
    backed_out: float | None = None    # 最近一次数着秒的时候点了「算了」，或者点停止的时候打奇波那一趟本来就在收尾。只有挂机单子看它
    also: dict = field(default_factory=dict)        # 挂机单子开始的那一趟另外借的设置
    restore: bool = False              # 只按账还编队、世界等级，不打也不用卡
    auto: bool = False                 # 正在开始的这一趟是单子自己开的，不是他点的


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


def stop_all(at_once: bool = False, why: str = "") -> list:
    """停掉正在做的、排着队等游戏打开的，别的程序占着游戏也收回来。返回停了哪些任务；没有在做的事就什么都不动。

    反复打奇波的那一趟，头一下先让它收尾：停手，把世界等级调回去，再自己结束，十几秒到一两分钟。正在收尾时再叫一次，才马上放手。at_once：不等它收尾。
    why：不是人点的，是为什么停，写进它的总结里；空着就是人点的。"""
    before, _run.stopped_at, _run.nobody = _run.stopped_at, _now(), False
    twice = before is not None and _run.stopped_at - before < SOON_S             # 连点了两下、停止键按着没松，算同一下
    _run.later = False
    cancel_count()
    from ok import og
    from ok.ui.qt.tasks.tasks_page import stop_task
    from src.ui import ok_patches
    executor = getattr(og, "executor", None)
    if executor is None:
        return []
    controller = getattr(getattr(og, "app", None), "start_controller", None)
    hunter = None if at_once else next((task for task in list(executor.onetime_tasks) if _close_hunt(task, twice, why)), None)
    for task in list(executor.onetime_tasks):                  # 看一遍家园这类作业，借的是通道
        if (errand := getattr(task, "errand", None)) is not None and errand.report is None:
            errand.halt = True
    stopped = [task for task in list(executor.onetime_tasks) if task is not hunter and (task.enabled or _waiting(controller, task))]
    for task in stopped:
        stop_task(task)
        _drop_tickets(task)                    # 还在等游戏打开就停了：点过的头不留给下一趟
    if any(type(task).__name__ == "AIControlTask" for task in stopped):
        ok_patches.hold_ai_channel()           # 停下来以后才记：通道还开着时记，看着它的那条线会当成有人刚亲手打开
    if not (stopped or hunter) and getattr(controller, "starting", False):
        controller.cancel_start()
    owner = getattr(executor, "exclusive_owner", None)
    if owner is not None:
        executor.release_exclusive(owner)
    return [hunter, *stopped] if hunter else stopped


def press_stop(let_go: bool = False) -> None:
    """按钮上的停止。let_go：上面写的是「马上放手」。写着「停止」、点下去那一刻它正好自己开始收尾的，本来就在停了，不能当成马上放手。
    只是要记一笔：正做着挂机单子的，是单子叫它收尾好去做下一样，不记的话他点了停止，单子照样往下做。"""
    if let_go or not closing_hunt():
        stop_all(at_once=let_go)
    else:
        _run.backed_out = _now()


def _close_hunt(task, twice: bool, why: str = "") -> bool:
    """这个任务正在反复打奇波：叫它收尾。已经在收尾了返回假，由外面马上停掉；twice 是还是刚才那一下，照样等它收尾。"""
    from ok import og
    from src.kibo.channel.orders import winding
    loop = getattr(task, "hunt", None)
    if loop is None or not task.enabled or loop.phase == "done":
        return False
    if winding(loop):
        return twice
    loop.stop(*filter(None, (why,)))
    # 旧界面运行栏上的暂停停的是整个软件，task.paused 还是假；正在等画面的会一直卡着，听不见停止，一样要解开
    if task.paused or getattr(getattr(og, "executor", None), "paused", False) is True:       # 刚按了暂停、流程还没走到停下来等人那一步的：不解开的话，它随后停下来等人点「继续」，尾巴永远收不了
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


def nobody_came() -> None:
    """刚才那次停止不是人点的：暂停太久没人理，软件自己停的。停完马上叫。"""
    _run.nobody = True


def backed_out():
    """最近一次数着秒的时候反悔、正收着尾又点了停止的时刻。挂机单子当他叫停了，不能当成没开始成、接着做下一样。"""
    return _run.backed_out


def nobody() -> bool:
    """最近那次停止是不是软件自己停的，挂机单子要分清。"""
    return _run.nobody


def heard(stop):
    """包住框架自己的停止。旧任务页上的按钮不经过 stop_all，不记下时刻，状态机只看到任务没了，会说成出了事。"""
    def stop_task(task) -> None:
        _run.stopped_at, _run.nobody = _now(), False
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
    if updating():
        return "update"
    if task.config.get(RISK) is not True:
        return "risk"
    bar = getattr(getattr(og, "main_window", None), "run_bar", None)
    key = bar.hotkey() if bar is not None else ""
    if og.device_manager.uses_child_session():
        return ""
    return "hotkey" if not (key and getattr(bar, "_kibo_hotkey_ok", True)) else "admin" if _outranked(og.device_manager) else ""


def updating() -> bool:
    """正在下载新版本，好了软件自己就重开：跑到一半会被掐断。"""
    from ok import og
    card = getattr(getattr(getattr(og, "main_window", None), "about_tab", None), "update_card", None)
    return getattr(card, "_busy", False) is True and bool(card.check_progress.isHidden())


def release_keys() -> None:
    """软件要退了，把手上可能还按着的键都松开。任务线程卡住的，轮不到它自己松。只松不按。"""
    task = _task()
    if task is None or getattr(task, "_child", None) is not None or not callable(getattr(task, "_force_release", None)):
        return                                                 # 在后台跑的由助手松，没有消息它两秒就自己松了
    for key in {*getattr(task, "__dict__", {}).get("_pressed", ()), task.config.get("前进键", "w")}:
        task._force_release(key)


def _outranked(manager) -> bool:
    """游戏比软件高一级：Windows 不让软件动它，按了等于没按。问不出来的不算。"""
    from src.kibo import pc_look
    return pc_look.look(manager).get("higher") is True


def to_ask(own: bool = True) -> tuple:
    """开始之前要先问他的：(选了有人跑坏过的那几样 tested.Row, 游戏里的三样要他自己对的话是哪个服的单子)。没有要问的是 ((), "")。
    own：跑的是他自己选的路线；捡蛋、打奇波、去一处、飞画的线，路线是软件借好的，只问后一样。"""
    from ok import og
    from src.kibo import account, tested
    from src.ui.panels import p_auto, p_tested
    notes, lang, back = tested.notes(), p_tested.tongue(og.device_manager), og.device_manager.uses_child_session() is True
    rows = tuple(row for row in tested.compare(p_tested.soft(), p_tested.jobs()) if row.act == tested.ASK and not notes.has("asked", row)) if own else ()
    clear = not p_tested.blind(lang, back, p_auto.plan().get) or notes.checked(account.at().tag) or p_tested.proved(run_index().recent(10 ** 6))
    return rows, "" if clear else lang or "zh-CN"


def _unsettled(own: bool = True) -> bool:
    """开始得了、还有要先问他的。上次借用着的设置先还了再看。"""
    if just_started() or _run.due is not None or _refusal(_task()):
        return False
    restore_map()
    return any(to_ask(own))


def why_no_catch(task) -> str:
    """「发现以后」选了去抓，可是这一趟抓不了：为什么，文字编号。抓得了、没选去抓的是空串。有没有地形由界面另外看。"""
    config = getattr(task, "config", None) or {}
    if not catch_skips.READY or config.get(ON_FOUND) != CATCH:
        return ""
    if (config.get(SOURCE) or WHOLE) != WHOLE:
        return "start.note_route"
    return "" if config.get(FOLLOW) is True and config.get(CLIMB) is True else "start.note_low"


def wants_cards(task) -> bool:
    """这一趟会去抓特殊奇波：开始之前要先给人看用卡的清单。"""
    return catch_skips.READY and (getattr(task, "config", None) or {}).get(ON_FOUND) == CATCH and not why_no_catch(task)


def _unasked(ticket) -> bool:
    """开始得了、会去抓、用卡的清单还没问过。上次借用着的设置先还了再看，不然看的是借来的路线。"""
    if ticket is not None or just_started() or _run.due is not None or _refusal(_task()):
        return False
    restore_map()
    return wants_cards(_task())


def _take_back(*tickets) -> None:
    """没开始成，点过的头不算数。停止键可能在别的线程里叫，那里收不了：凭证也没交出去，过半小时自己作废。"""
    for ticket in filter(None, tickets):
        from src.kibo import capture_plan
        with suppress(PermissionError):
            capture_plan.withdraw(ticket)


def _tickets(task) -> dict:
    """写在任务上、还没取走的凭证：路上抓特殊奇波的，只抓特殊宝箱怪的。"""
    return {name: left for name in ("cards", "chest_cards") if isinstance(left := getattr(task, name, None), str) and left}


def _drop_tickets(task) -> None:
    for name, left in _tickets(task).items():
        setattr(task, name, "")
        _take_back(left)


def take_back_unused() -> None:
    """点过头、却没跑起来的：说明框里点了取消，游戏没打开成。凭证收回：不收的话，半小时里从别处开始的那一趟也会带着它去用卡。界面每一拍叫一次。"""
    from ok import og
    task = _task()
    if (task is None or _run.due is not None or _run.opening or _going(task)
            or getattr(getattr(getattr(og, "app", None), "start_controller", None), "starting", False) is True):         # 从排队换成开跑的那一下，两边都不算
        return
    _run.daily = ()                                            # 以后从别处开始的，不能当成从「每天刷新」开始的
    _drop_tickets(task)


def start_run(window=None, ticket=None, asked: bool = False) -> str:
    """开始跑图，从第 1 段起。选的是哪条路线就跑哪条，不改。window 是现在这个窗口，框架第一次跑任务的说明会挂在它上面。"""
    if not asked and _unsettled():
        _take_back(ticket)
        return "tested"
    return "cards" if _unasked(ticket) else _start(window, 1, planned(), ticket=ticket or "")


def planned() -> dict | None:
    """选的是「让软件规划」：照整图那样飞，飞的是今天还没看过的、现排的那几段。只借这一趟，他选的不动。别的路线是 None。"""
    return {SOURCE: WHOLE, LEFT: True} if (getattr(_task(), "config", None) or {}).get(SOURCE) == AUTO else None      # 软件还没准备好时没有任务


def fly_map(name: str, seg: int = 1, window=None) -> str:
    """跑指定的一张图（或「两图都跑」），从第 seg 段起。给 AI 通道用：只借这一趟，用户平时选的路线不动。"""
    return _start(window, seg, {SOURCE: "整图全覆盖", MAP: name})


def fly_maps(name: str, regions=(), seg: int = 1, window=None, ticket: str = "") -> str:
    """跑「整图地图」里的这一项，从头跑。给挂机单子用。regions 是停在半路、还剩的那几张（代号，按先后），头一张从第 seg 段接着。只借这一趟。
    ticket：整张单子点过用卡的头，这一趟拿到的凭证。空的只记不抓。"""
    from src.kibo.run_index import BOTH, MAPS
    name = name if not regions else BOTH if len(regions) > 1 else MAPS[regions[0]]
    return _start(window, seg, {SOURCE: WHOLE, MAP: name}, ticket=ticket, order=tuple(regions) if len(regions) > 1 else ())


def look_rest(regions, window=None, ticket=None, asked: bool = False) -> str:
    """只飞去看 regions 这几张图上没看清的特殊奇波，看完就停。给停在「回头看」那一步的接着做：那一步没有第几段，resume_run 接不上，只会从最后一段重飞。"""
    from src.kibo.run_index import BOTH, MAPS
    if not asked and _unsettled(own=False):                    # 路线是借好的，和捡蛋、去一处一样
        _take_back(ticket)
        return "tested"
    if _unasked(ticket):
        return "cards"
    return _start(window, 1, {SOURCE: WHOLE, MAP: BOTH if len(regions) > 1 else MAPS[regions[0]], LOOKS: True, REFILL: 0}, ticket=ticket or "")


def refusal() -> str:
    """现在为什么开始不了，编号见文件开头。能开始是空串。"""
    return _refusal(_task())


def hunting():
    """正在打的那一趟的流程（hunt_loop.HuntLoop），没在打是 None。"""
    return getattr(_task(), "hunt", None)


@contextmanager
def lending(also: dict, auto: bool, restore=False):
    """挂机单子开始一样时包在这里面：另外多借 also 这几项设置；auto 是到点、接着做自己开的，不算他亲手点的，号被退出来以后不替他登回去（kicked.not_him）。"""
    _run.also, _run.auto, _run.restore = also, auto, restore
    try:
        yield
    finally:
        _run.also, _run.auto, _run.restore = {}, False, False


def fly_line(path, window=None, ask: bool = False) -> str:
    """飞地图上画好、算好的那条线（line_route 存下来的文件）。只借这一趟，用户平时选的路线和高度飞完原样还回去。

    线上没有录制的高度，只能照真实地形飞；补飞是给整张图用的，这里关掉，不然飞完一条短线还会到处补。"""
    if ask and _unsettled(own=False):
        return "tested"
    return _start(window, 1, {SOURCE: REPLAY, FILE: str(path), FOLLOW: True, CLIMB: True, REFILL: 0})


def offers_clear() -> bool:
    """要不要顺带说一句「被奇波缠上时可以先帮你打掉」：以前点过头去捡、还没看过这一条说明的才说。开关关着的、玩的外服不还手的不说。"""
    from src.kibo import consent
    return (fights() and (getattr(_task(), "config", None) or {}).get(CLEAR) is not False and not consent.given(*CLEARING)
            and any(consent.given(*who) for who in (PICKING, CHESTING)))


def fights() -> bool:
    """玩的这个服，软件会不会动手打。打群落没放开的外服一律不会：捡东西被缠上不还手。国服照他自己选的。宝箱怪在哪个服都不打。"""
    from src.kibo import servers
    from src.kibo.game_launcher import playing
    return servers.gate(playing() or servers.CN, servers.HUNT) == servers.OPEN


def _peace() -> dict:
    """去捡东西的这一趟另外借的设置：不会打的服，把还手关掉。"""
    return {} if fights() else {CLEAR: False}


def gate(lang: str, job: str) -> str:
    """servers.gate，再算上他说过没做对的：那一样先关着。"""
    from src.kibo import server_trial, servers
    return servers.SHUT if server_trial.wrong(lang, job) else servers.gate(lang, job)


def shut(job: str) -> bool:
    """玩的外服，这一样还没做好，或者他说过没做对。job 是 servers.JOBS 里的编号。"""
    from src.kibo import servers
    from src.kibo.game_launcher import playing
    return gate(playing() or servers.CN, job) == servers.SHUT


def abroad_words() -> str:
    """玩的外服，软件还不会做刚才点的那件事（run_errand 返回 abroad）：说给他听的那句。"""
    from src.kibo import servers
    from src.kibo.game_launcher import playing
    return t("box.abroad", server=servers.NAMES.get(playing(), "外服"))


def doubt(job: str) -> tuple:
    """玩的外服，这一样先试过一个了，他还没说做对没有：(问他的那句话, 问的是哪个服)。不用问的是空的。"""
    from src.kibo import server_trial, servers
    from src.kibo.game_launcher import playing
    lang = playing()
    if lang not in servers.NAMES or not server_trial.pending(lang, job):
        return ()
    return t("new.half_hunt" if server_trial.halfway(lang, job) else f"new.done_{job}", who=servers.NAMES[lang], owed=owed_level() if job == servers.HUNT else ""), lang


def owed_level() -> str:
    """反复打奇波换过世界等级、账上还没换回去的：原来是哪一档、自己在哪里换回来，一句话。没有的是空串。
    外服先试的那一圈要是半路停了，等级还低着；他说没做对，这一样就关着，软件不会再替他换回去，只有这里说得出原来是哪一档。"""
    from src.kibo import hunt_loop
    from src.kibo.place_text import MAPS
    from src.tasks import hunt_hands
    rows = "，".join(t("new.owed_one", map=MAPS[region], tier=hunt_loop.TIERS[level - 1]) for region, level in hunt_loop.owed(hunt_hands.STATE).items() if region in MAPS)
    return t("new.owed", rows=rows) if rows else ""


def no_hunt(lang: str, server: str) -> str:
    """这个外服现在为什么不能反复打奇波：还没做好；他说过没做对、先关着的，连同世界等级还没换回去的那一句。server 是给他看的叫法。"""
    from src.kibo import server_trial, servers
    return t("daily.wrong", server=server) + owed_level() if server_trial.wrong(lang, servers.HUNT) else t("hunt.abroad", server=server)


def judged(job: str, ok: bool, lang: str) -> bool:
    """他说先试的那一个做对了没有。lang 是问的时候的那个服（doubt 给的）：摊着的时候他可能换了服。存不下来的返回假。"""
    from src.kibo import server_trial
    try:
        server_trial.answer(lang, job, ok)
    except OSError:
        return False
    return True


def untried(job: str) -> bool:
    """现在玩的服，这一样还得先试一个。"""
    from src.kibo import server_trial
    from src.kibo.game_launcher import playing
    return server_trial.left(playing(), job) == 1


def newcomer(job: str) -> tuple:
    """玩的是外服，这样功能做好了、还没有人试过，他也没点过头，或者点过的不算数了：要他点的是哪一条（consent 的编号, 给谁）。不用问的是空的。job 是 servers.JOBS 里的编号。"""
    from src.kibo import server_trial, servers
    from src.kibo.game_launcher import playing
    lang = playing()
    return ("new_server", f"{lang}:{job}") if lang in servers.NAMES and servers.gate(lang, job) == servers.TRY and not server_trial.agreed(lang, job) else ()


def nod(kind: str, who: str = "") -> bool:
    """他点了同意。newcomer 给的那条要多做一步，别的就是 consent.agree。存不下来是假。"""
    from src.kibo import consent, server_trial
    try:
        return consent.agree(kind, who) and (kind != "new_server" or server_trial.renew(who) is None)
    except OSError:
        return False


def new_words(job: str) -> str:
    """问他愿不愿意头一个试的那段话：会按哪些键、只先做一个、不还手、怎么停。"""
    from src.kibo import consent, game_settings, servers
    from src.kibo.game_launcher import playing
    lang = playing()
    name = {servers.EGG: game_settings.EGGS, servers.CHEST: game_settings.CHEST, servers.HUNT: game_settings.HUNT}[job]
    return t("new.ask", who=servers.NAMES[lang] + servers.JOBS[job] + t("new.again") * consent.given("new_server", f"{lang}:{job}"), keys=game_settings.keys_of(name), once=t(f"new.once_{job}"),
             calm=t("new.tier") + t("new.simple") * ((lang, job) in servers.READS) if job == servers.HUNT else "" if fights() else t("new.calm"))


def fetch_eggs(name: str, window=None, ask: bool = False) -> str:
    """把这张图（或「两图都跑」）上知道有蛋的蛋巢都去捡一遍。外服还没做好这一样的返回 abroad。第一次用、这个外服还没人试过，没点过头的返回 first，由界面去问。只借这一趟的设置。"""
    from src.kibo import consent
    if shut("egg"):
        return "abroad"
    if not consent.given(*PICKING) or newcomer("egg") or doubt("egg"):
        return "first"
    if ask and _unsettled(own=False):
        return "tested"
    if only_far(name):
        return "far"
    return _start(window, 1, {SOURCE: EGGS, MAP: name, FOLLOW: True, CLIMB: True, REFILL: 0} | _peace())


def only_far(name: str) -> bool:
    """知道有蛋的都是软件去不了的：开了游戏也是一个都不捡就结束。一个都不知道的不算，那时照样让任务说为什么。"""
    from src.kibo import data_pack, day_plan, egg_sightings
    if data_pack.busy():                        # 正在展开，这会儿去问窗口要停十来秒
        return False
    nests = [nest for region in day_plan.maps_of(name) for nest in egg_sightings.there(region)]
    return bool(nests) and all(nest.shut for nest in nests)


# ---- 每天刷新：跑图、宝箱、蛋，一趟接着做完 ----
def daily() -> tuple:
    """最近开始的那一趟是从「每天刷新」开始的：(做哪张图, 勾着的几样…)。别处开始的是空的。状态机照它记账。"""
    return _run.daily


def again() -> tuple:
    """那一趟是「再跑一遍」「再去看看」的：要跑的 (图, 从第几段)…。账上今天早就做完了，半路停下只能照它接。别的趟是空的。"""
    return _run.again if _run.daily else ()


def order_of(press) -> tuple:
    """do_daily、look_again 那两种按钮要做什么：(做哪张图, 哪几样, again)。again 是真的，或者写明从哪几段接着再跑：((图, 第几段), …)。"""
    name, *more = press.arg
    return name, tuple(one for one in more if isinstance(one, str)), tuple(one for one in more if not isinstance(one, str)) or press.do == "look_again"


def rare_on() -> bool:
    """「特殊的就抓」给不给选：捡宝箱开通了，两道门都开了，玩的又是国服。不给的时候哪里都不提。"""
    from src.kibo import chest_book, servers
    from src.kibo.game_launcher import playing
    return chest_book.READY and chest_book.can_catch() and (playing() or servers.CN) == servers.CN


def mimic() -> str:
    """碰到宝箱怪真按哪样办，MIMICS 里的。没点过头、点过又收回的，以前存着的「打掉」「抓」，都当「不管它」。"""
    from src.kibo import consent
    picked = (getattr(_task(), "config", None) or {}).get(ON_MIMIC)
    return "catch" if picked == MIMICS["catch"] and rare_on() and consent.given(*CATCHING) else "leave"


def day_ahead(name: str, want, again=False) -> tuple:
    """照这一刻的账：(这一趟做什么, 开始以前还要问本人哪几样)。一样都不剩、现在做不了，是 (None, ())。again：跑完了的从头再跑，没看清的宝箱也再去；
    再跑到一半停过的，写明从哪几段接：((图, 第几段), …)。
    要问的：first_new_chest、first_new_egg 这个外服还没人试过；first_ok_chest、first_ok_egg 先试的那一个做对了没有；first_chest、first_egg 第一次用先点头；cards_run、cards_chest 每一次都要先看用卡的清单，前一个是路上抓特殊奇波，后一个是只抓开出来的特殊宝箱怪。
    两样都要的只问前一个：同一张清单、同样的张数。
    会去读地形：资料正在展开的时候别叫。"""
    from datetime import datetime
    from ok import og
    from src.kibo import chest_book, consent, day_plan, egg_sightings
    from src.kibo.game_launcher import playing
    from src.kibo.records import BEIJING
    from src.kibo.run_index import day_of
    from src.ui.panels.p_hunt import grounds
    index, today, maps, bad = run_index(), day_of(datetime.now(BEIJING)), day_plan.maps_of(name), grounds()
    safe = [region for region in maps if region not in bad]
    kinds = tuple(kind for kind in day_plan.ALL if not day_plan.barred(kind, ground=bool(safe), lang=playing(), ready=chest_book.READY, may=gate))
    fits = lambda kind: safe if kind in kinds and kind in want else ()
    chests = {region: chest_book.tally(region, leave=mimic() == "leave") for region in fits(day_plan.CHEST)}
    if again:
        chests = {region: replace(one, left=one.left + one.odd) for region, one in chests.items()}
    left = day_plan.left_of({region: index.flown(region, today) for region in maps}, chests,
                            {region: (len(egg_sightings.todo(region)), 0) for region in fits(day_plan.EGG)}, name)
    if again and not left.run:
        left = replace(left, run=again if isinstance(again, tuple) else tuple((region, 1) for region in maps))
    facts = getattr(getattr(getattr(og, "main_window", None), "_kibo_state", None), "facts", None)
    if (day := day_plan.plan(left, name, want, getattr(facts, "region", None), kinds)) is None:
        return None, ()
    day = replace(day, egg=tuple(region for region in day.egg if region in safe))        # 还要跑图的两张都带着，没有地形的那张捡不了
    given = [kind for kind, who in ((day_plan.CHEST, CHESTING), (day_plan.EGG, PICKING)) if consent.given(*who)]
    config = getattr(_task(), "config", None) or {}
    low = bool(day.chest or day.egg) or config.get(FOLLOW) is True and config.get(CLIMB) is True         # 捡蛋、捡宝箱的，这一趟会替他把贴地开起来
    catches = catch_skips.READY and config.get(ON_FOUND) == CATCH and low and any(region in safe for region in day.runs)
    fresh = [f"first_{'new' if newcomer(kind) else 'ok'}_{kind}" for kind in day_plan.asks(day, ()) if newcomer(kind) or doubt(kind)]
    return day, (*fresh, *(f"first_{kind}" for kind in day_plan.asks(day, given)), *(("cards_run",) if catches else ("cards_chest",) if day.chest and mimic() == "catch" else ()))


def do_daily(name: str, want, window=None, ticket=None, again=False, ask: bool = False) -> str:
    """「每天刷新」：照这一刻的账，把勾着的这几样从还剩的地方接着做。name 是做哪张图，want 是 day_plan.ALL 里的几样。只借这一趟的设置。
    ticket 是看过清单以后拿到的凭证：{"run": 路上抓特殊奇波的，捡宝箱的时候也用它, "chest": 路上不抓、只抓开出来的特殊宝箱怪的}，空串是「这次只记不抓」，没有那一项就是还没问过。"""
    from src.kibo import data_pack
    from src.kibo.run_index import BOTH, MAPS
    tickets = ticket or {}
    day, needs = None, ()
    if not (why := "soon" if just_started() or _run.due is not None else _refusal(_task())):
        if data_pack.busy() and set(want) != {"run"}:
            why = "wait"
        elif ask and _unsettled(own=False):
            why = "tested"
        else:
            restore_map()
            day, needs = day_ahead(name, want, again)
            why = "nothing" if day is None else next(("cards" if need.startswith("cards_") else need for need in needs if need.removeprefix("cards_") not in tickets), "")
    if why:
        _take_back(*tickets.values())
        return why
    named = lambda regions: BOTH if len(regions) > 1 else MAPS[regions[0]]
    low = {FOLLOW: True, CLIMB: True} | _peace()
    borrow = ({SOURCE: WHOLE, MAP: named(day.runs)} | (low if day.chest or day.egg else {}) if day.runs else
              {SOURCE: CHESTS, MAP: day.map, REFILL: 0} | low if day.chest else {SOURCE: EGGS, MAP: named(day.egg), REFILL: 0} | low)
    return _start(window, day.seg, borrow, ticket=tickets.get("run") or "", day=day, chests=tickets.get("chest") or "", again=again)


def hunt(window=None, ask: bool = False, **order) -> str:
    """照单子反复打一种奇波，order 是 hunt_hands.write_order 的参数，不给就照上次那一张；单子不对、玩的外服还没做好这一样，抛 ValueError，写着为什么。第一次用还没点过头返回 first。只借这一趟的设置。"""
    from src.kibo import consent, servers
    from src.kibo.game_launcher import playing
    from src.tasks import hunt_hands
    if shut("hunt"):
        raise ValueError(no_hunt(playing(), servers.NAMES.get(playing(), "")))
    if not consent.given(*HUNTING) or newcomer("hunt") or doubt("hunt"):
        return "first"
    if ask and _unsettled(own=False):
        return "tested"
    if order and order.get("past") is None:                    # AI 开的单子：他在「反复打奇波」那一页勾过「主线做完了」的，也算数。那一页选的打第几级不算，AI 开的照旧由流程在最低那一级打
        from ok import og
        prefs = getattr(getattr(window or getattr(og, "main_window", None), "_kibo_mode", None), "prefs", None)
        saved = prefs.data.get("hunt") if prefs is not None else None
        done = saved.get("done") if isinstance(saved, dict) else None
        if isinstance(done, list) and hunt_hands._code_of(order.get("region")) in done:
            order["past"] = True

    def write():
        try:
            return hunt_hands.write_order(**order) if order else hunt_hands.read_again()
        except OSError as error:                               # 硬盘满了，或者正被别的程序占着
            raise ValueError(t("hunt.not_kept")) from error
    return _start(window, 1, {SOURCE: HUNT, FOLLOW: True, CLIMB: True, REFILL: 0}, write)


def go_to(goal, window=None, ask: bool = False) -> str:
    """飞到一个地方停下。goal 是 goto.find、goto.settle 给的。只借这一趟的设置。"""
    if ask and _unsettled(own=False):
        return "tested"
    from src.kibo import goto
    return _start(window, 1, {SOURCE: GOTO, FOLLOW: True, CLIMB: True, REFILL: 0, EGGS_AFTER: False}, late=lambda: goto.write_order(goal))


def pause_run() -> None:
    """先停在原地，过会儿接着跑。松开按键由任务自己做，不会松的（没有 KEYS_UP_ON_PAUSE）不许暂停。"""
    task = _task()
    if task is not None and task.enabled and not task.paused and getattr(task, "KEYS_UP_ON_PAUSE", False) is True:
        task.pause()


def _opening(task) -> bool:
    """在后台跑，正在打开游戏、重开游戏：这一段任务不看暂停（KiboRouteTask._prepare_game），进到大世界头一次看才停。自己的桌面上等加载是看的。"""
    from ok import og
    return og.device_manager.uses_child_session() and (getattr(task, "_entered", True) is False or "正在重开游戏" in str((task.info or {}).get("跑图状态") or ""))


def _in_line(task) -> bool:
    """点了开始，还没轮到它：在等游戏打开，或者前面还有别的。这时候框架不让暂停。"""
    from ok import og
    return waiting(task) or bool(task.enabled) and getattr(og.executor, "current_task", task) is not task


def holding() -> bool:
    """按过暂停键，任务还排着队：轮到它就停。"""
    return _run.later


def _cannot(key: str, **fill) -> str:
    """停不下来的一句，后面跟着想现在停怎么办。"""
    from ok import og
    from src.ui import hotkeys
    stop = hotkeys.usable(getattr(getattr(og, "main_window", None), "run_bar", None), hotkeys.STOP)
    return t(key, **fill) + (t("pause.now", key=stop) if stop else t("pause.now_button"))


def press_pause() -> str:
    """按了一下暂停键：在跑就暂停，停着就接着跑。返回要跟他说的一句，照做了、没在跑的是空的。绝不开新的一趟。约定见 docs/spec/hotkeys.md。"""
    from ok import og
    from src.ui import hunting
    from src.ui.window_fixes import TEST_ONLY
    before, _run.tapped = _run.tapped, _now()
    executor = getattr(og, "executor", None)
    if executor is None or _run.tapped - before < FLICK_S:     # 数的是离上一下多久：一直连着点，从头到尾只算一下，不会来回闪
        return ""
    if _run.due is not None:                                   # 正在数秒，又按了：不数了
        return t("pause.count_held" if _back_out() else "pause.count")
    if getattr(executor, "exclusive_owner", None) is not None:
        return _cannot("pause.owner")
    task = _task()
    if task is None or not (task.enabled or waiting(task)):
        channel = _task("AIControlTask")
        if (errand := getattr(channel, "errand", None)) is not None and errand.report is None:
            return _cannot("pause.errand", name=errand.title)
        other = next((one for one in list(executor.onetime_tasks) if one.enabled and one is not channel), None)         # 接口开着没人用，不算在做事
        return _cannot("pause.other", name=other.name) if other is not None else ""
    if _in_line(task):
        _run.later = not _run.later
        _every(200)
        return _cannot("pause.opening") if _run.later else t("pause.undone")
    loop = getattr(task, "hunt", None)
    if closing_hunt():                                         # 这时停手，世界等级就留在低的那一档
        return t("pause.closing")
    if loop is not None and hunting.asks(loop):                # 按一下等于替他选了，会选错
        return t("pause.asking")
    shrunk = getattr(task, "_child", None) is None and getattr(task, "_frame_paused", None) is not None        # 他把游戏最小化了，框架停的：窗口回来它自己接着跑。这时按，是要它别接着跑
    if task.paused or getattr(executor, "paused", False) and not shrunk:
        early = _opening(task)
        resume_run()
        return t("pause.undone") if early else ""
    if any(task.config.get(name) is True for name in TEST_ONLY):
        return _cannot("pause.measuring")
    try:
        pause_run()
    except Exception:                                          # 正好在这一下跑完了，框架不收
        logger.exception("按了暂停键，没停成")
    return _cannot("pause.refused") if not task.paused else _cannot("pause.opening") if _opening(task) else ""


def on_hold() -> bool:
    """有一趟暂停着、还没停：点「接着跑」是接着同一趟，不是另开一趟。"""
    from ok import og
    task = _task()
    return task is not None and bool(task.enabled and (task.paused or getattr(og.executor, "paused", False)))


def resume_run(seg: int | None = None, window=None, ticket=None, asked: bool = False) -> str:
    """接着跑。暂停着就继续，还是同一趟，什么都不再问；停下了就从第 seg 段再开始，只在同一个游戏日里管用。"""
    from ok import og
    task = _task()
    if _run.later:                                             # 说过轮到它就停，又不停了
        _run.later = False
        _take_back(ticket)
        return ""
    if on_hold():
        _take_back(ticket)
        return "soon" if _run.due is not None else when_ready(lambda: on_hold() and task.unpause())
    if refusal := _refusal(task):
        _take_back(ticket)
        return refusal
    from datetime import datetime
    from src.kibo.records import BEIJING
    from src.kibo.run_index import BOTH, MAPS, day_of
    last = run_index().last_map()
    if seg is None or last is None or last.ended_day != day_of(datetime.now(BEIJING)):
        _take_back(ticket)
        return "day"
    if not asked and _unsettled():
        _take_back(ticket)
        return "tested"
    if _unasked(ticket):
        return "cards"
    # 段号只对第一张要跑的图起作用。所以停下的那张排第一，后面接着还没跑的；只剩停下的那一张，就借成只跑它
    from src.kibo.day_plan import BOTH_MAPS
    stopped, chosen, today, order = (last.regions or ("",))[-1], task.config.get(MAP), day_of(datetime.now(BEIJING)), ()
    name = MAPS.get(stopped)
    if chosen == BOTH and name:
        order = stopped, *(region for region in BOTH_MAPS if region not in last.regions and (last.choice == BOTH or not run_index().flown(region, today).done))
    borrow = {MAP: name} if name and name != chosen and len(order) < 2 else None
    return _start(window, 1 if last.seg == 1 else int(seg), borrow, ticket=ticket or "", order=order if len(order) > 1 else ())


def _start(window, seg, borrow=None, prepare=None, late=None, ticket="", day=None, chests="", again=False, order=()) -> str:
    """prepare 是开始之前要写下来的，比如打群落的单子。正在跑的那一趟可能就照着它，所以确定能开始了才写。
    late 也是，不过等数完秒真要开始了才写：数秒时反悔的，上一回写的还在，「再去一次」照着它。
    ticket 是本人看过用卡清单、点了头的凭证，写给任务；空的是没人点头，路上只记不抓。
    day 是「每天刷新」这一趟要做什么（day_plan.Day），chests 是只抓特殊宝箱怪的凭证，again 是没看清的宝箱也再去。
    order 是接着跑的时候还剩哪几张图、按什么先后，空的由任务自己排。"""
    from ok import og
    task = _task()
    if refusal := "soon" if just_started() or _run.due is not None else _refusal(task):
        _take_back(ticket, chests)
        return refusal
    from src.kibo import guard11
    from src.ui import guard11_ui
    source = (borrow or {}).get(SOURCE, task.config.get(SOURCE))
    primary = {HUNT: "farm", EGGS: "eggs", CHESTS: "chests", GOTO: ""}.get(source, "run")
    extra = _run.also.get(EGGS_AFTER, (borrow or {}).get(EGGS_AFTER, task.config.get(EGGS_AFTER))) is True
    features = guard11.route(primary, day, extra) + (("catch",) if ticket or chests else ())
    if _run.also:
        features += ("lists",)
    restore = _run.restore and primary == "farm" and not (ticket or chests or day)
    if restore:
        features = ()
    if features and not guard11_ui.permit(None if _run.also or _run.auto else window, *features):
        from src.kibo import pause_notice
        _take_back(ticket, chests)
        return "guard11_pause" if not _run.also and pause_notice.blocked(*features) else "guard11"
    # 确认框开着时另一个任务可能已经开始，不能用这张单子盖过去。
    if refusal := "soon" if just_started() or _run.due is not None else _refusal(task):
        _take_back(ticket, chests)
        return refusal
    prepared = prepare() if prepare else None
    _run.started_at = _now()
    borrow, auto = {**(borrow or {}), **_run.also}, _run.auto           # 用自己的桌面要数几秒才真开始，那时候单子早不在这里面了，先记下

    def mark():
        _run.daily = (day.map, *day.want) if day else ()
        _run.again = () if not (day and again) else (day.runs and tuple((region, 1 if i else day.seg) for i, region in enumerate(day.runs)) or tuple((region, 1) for region in day.chest))

    def launch():
        if _refusal(task) or not guard11.allowed(*features):    # 数秒期间勾选、游戏版本或暂停提醒也可能变了
            _run.daily = ()
            _take_back(ticket, chests)
            return
        if late:
            late()
        from PySide6.QtWidgets import QApplication
        from ok.ui.qt.tasks.tasks_page import start_task
        from src.kibo import kicked, watch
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
        task.guard_mark, task.guard_restore = "", restore
        task.went = None                                       # 上一趟说过的话清掉：这一趟要是没等到游戏就停了，别被当成是它的结果
        getattr(task, "info", {}).clear()
        if borrow.get(SOURCE) == HUNT:
            task.farm_order = prepared if window is not None else None
        task.cards, task.chest_cards = ticket, chests          # 每一种开始都写：上一回剩下的不能带进这一趟
        task.daily, task.chest_again, task.map_order = day, bool(again), tuple(order)        # 任务一开跑就取走
        mark()
        _run.opening = True
        try:
            with kicked.not_him() if auto else nullcontext():
                start_task(task, window or QApplication.activeWindow() or getattr(og, "main_window", None))
        finally:
            _run.opening = False
        take_back_unused()                                     # 说明框里点了取消的
    mark()
    why = when_ready(launch)
    if _run.due is not None:
        _run.ticket = ticket, chests                           # 还在数，反悔了要收回
    return why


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
    if _run.due is not None:
        _run.daily = ()
    _run.due = _run.launch = None
    tickets, _run.ticket = _run.ticket, ()
    _take_back(*tickets)


def press(button, window=None, ticket=None, asked: bool = False):
    """首页大按钮按下去，button 是 View 里那个。不归这里管的返回 None，由窗口自己做。ticket、asked 见文件开头。

    点完开始一秒内再点不算，免得连点两下变成开始又停止。停止键不走这里，任何时候都管用。look_again：连没看清的宝箱、跑完了的图也再来一遍。"""
    if button.do not in ("start_run", "resume_run", "look_rest", "fetch_eggs", "do_daily", "look_again", "stop_all", "cancel_count"):
        return None
    if button.do in ("do_daily", "look_again"):
        name, want, again = order_of(button)
        return do_daily(name, want, window, ticket, again=again, ask=not asked)
    if just_started():
        _take_back(ticket)
        return "soon"
    if button.do == "resume_run":
        return resume_run(button.arg, window, ticket, asked)
    if button.do == "look_rest":
        return look_rest(button.arg, window, ticket, asked)
    if button.do == "start_run":
        return start_run(window, ticket, asked)
    if button.do == "fetch_eggs":
        return fetch_eggs(button.arg, window, ask=not asked)
    if button.do == "stop_all":
        press_stop(button.arg is True)
    else:
        _back_out()
    return ""


def _back_out() -> bool:
    """数着秒的时候反悔了：不开始了，记下来，挂机单子照这个整张停。返回是不是暂停着、数秒要接着跑的：那一趟还在，不算反悔（2026-12-30 审查）。"""
    held = on_hold()
    cancel_count()
    if not held:
        _run.backed_out = _now()
    return held


# ---- 借用跑图的设置 ----
def _borrow(task, values) -> None:
    """先写下来再改，软件这时候没了，下次打开也还得回去。"""
    lent = {key: (task.config.get(key), value) for key, value in values.items()}
    try:
        RESTORE.parent.mkdir(parents=True, exist_ok=True)
        with open(RESTORE, "w", encoding="utf-8") as file:         # 蓝屏、断电也要在：不催它落盘，重启以后里面全是空的（2026-12-30 实机）
            file.write(json.dumps(lent, ensure_ascii=False))
            file.flush()
            os.fsync(file.fileno())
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
    lent, _run.lent, written = _run.lent, None, False
    try:
        saved = json.loads(RESTORE.read_text(encoding="utf-8"))
        if "lent" in saved:                                    # 老版本只借地图，写的是这个样子
            saved = {MAP: (saved["mine"], saved["lent"])}
        lent, written = lent or {key: (mine, value) for key, (mine, value) in saved.items()}, True
    except FileNotFoundError:
        pass
    except (ValueError, KeyError, TypeError, AttributeError):                    # 写坏了，再读也是坏的
        logger.warning("借用的设置记录坏了，还不回去，这几项停在上次借用时的样子。请看一眼首页的设置", exc_info=True)
        written = True
    except OSError:
        logger.warning("借用的设置读不出来，还不回去", exc_info=True)
    for key, (mine, value) in (lent or {}).items():
        if task.config.get(key) == value:
            task.config[key] = mine
    for key in (LEFT, LOOKS):                                  # 只有借着的时候才是真。没还成的话，以后每一趟整图都只飞没看过的、一段都不飞，界面上又看不出来
        if task.config.get(key) is True:
            task.config[key] = False
    if written:                                                # 都还好了才撕掉：还到一半软件没了，下次打开接着还
        with suppress(OSError):
            RESTORE.unlink()


def _tick() -> None:
    if _run.due is not None and _now() >= _run.due:
        launch, _run.ticket = _run.launch, ()                  # 凭证 launch 自己带着，别当成反悔收回了
        cancel_count()
        try:
            launch()
        except OSError:                                        # 要写的没写下来。点的那一下早过去了，没有人接着，自己说一声
            logger.exception("数完秒没开始成")
            from ok.core.notifications import alert_error
            alert_error(t("hunt.not_kept"))
    if _run.later and (task := _task()) is not None and not _in_line(task):          # 轮到它了，或者没等到、不跑了
        _run.later = False
        pause_run()
    if _run.lent and (task := _task()) is not None:
        flying = bool((task.info or {}).get("进度"))
        _run.cleared = _run.cleared or task.enabled and not flying
        early = _run.lent.keys() == {MAP}                      # 地图任务一起飞就读过了，读过就还；别的飞的时候还会再看，停了才还
        if not _going(task) or early and _run.cleared and task.enabled and flying:
            restore_map()
    if _run.due is None and not _run.lent and not _run.later:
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
