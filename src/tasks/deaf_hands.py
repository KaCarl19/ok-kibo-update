"""游戏的画面在动，按键却一下都不理：认准了，在后台桌面里请它重新接一回；还不行就整趟停下，说清楚要重开游戏。

2026-12-30 有位玩家的后台桌面大卡了半小时，之后地图键按了 80 下都没开，升降、走路也没人动，画面和定位却都好好的，
软件怪了二十分钟的地形和传送。认的办法、接的办法、怎么退回，见 docs/spec/standstill.md「不理按键」。
按键都从 KiboRouteTask 那几个口出去，这里不直接发。"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import time

from src.kibo import camera_rate, kicked, pc_look, server_trial
from src.kibo.game_launcher import LaunchPaused, save_shot

logger = logging.getLogger(__name__)
DEAF = "后台桌面里的游戏收不到按键了。请到「后台桌面」页，点「停止」再点「启动」，把游戏关掉重开，再点开始。"
OWN = "游戏收不到按键了。请先看看聊天框是不是开着，开着就关掉，输入法换成英文；还不行，就把游戏关掉重开，再点开始。"          # 聊天框开着的，字都打进去了，镜头也不转，从画面上分不出来
LATE_S = 75.                # 这一轮头一下地图键（中间卡过的，从卡完）起满这么久还没开，才算不理：卡过一阵的电脑，大地图晚 30 到 70 秒才开是常事。接过一回以后也等这么久
GIVE_UP_S = 150.            # 一阵一阵卡个不停的，每回最多等这么久。这么久一下都没理，慢电脑也够了：再试一遍还是不理，就当不理
APART_S = 180.              # 上一轮问完隔了这么久的，不算接连
TURN_DEG, LOOK_S, STEP_S = 10., 2., .15          # 转镜头试：转几度，最多看多久，隔多久看一眼
WALK_S, WALK_LOOK_S, MOVED_M = .6, 2.5, 1.5      # 走路试：按多久，最多看多久，挪了几米算动了
WOKE_S, POLL_S = 5., 1.          # 接过一回，先等几秒再按：攒着的那几下可能自己把大地图打开


@dataclass
class Book:
    """这一趟里接连几轮地图键没开了。"""
    rounds: int = 0
    since: float = 0.       # 从几时等起：这一轮的头一下；接过一回的，从接的时候
    last: float = -math.inf         # 上一轮几时问完的
    woken: bool = False     # 接过一回了，一趟只接一回
    shot: bool = False
    tried: str = ""         # 另外试的两样，写日志


def _book(task) -> Book:
    if vars(task).get("_deaf") is None:
        task._deaf = Book()
    return task._deaf


def opened(task):
    """大地图开出来了：按键收得到，前面几轮不算了。"""
    if vars(task).get("_deaf") is not None:
        task._deaf.rounds = 0


def _ours(task) -> bool:
    """后台桌面里，或者用自己的桌面、已经接管了的。"""
    from src.tasks.KiboRouteTask import KiboRouteTask
    return vars(task).get("_child") is not None or KiboRouteTask._own_desk(task)


def knock(task, state) -> bool:
    """别处（看世界等级）说大地图开不出来、认不出停在哪的：人还在大世界里，就照传送那样按满一轮再说。返回大地图开着没有，别的和 settle 一样。
    外服一下都不按：这里的地图键直接发，不过反复打奇波按键以前看整屏的那一关（AIControlMixin._hunt_check），停在哪一页又没认准。照没读成说。"""
    from src.tasks.KiboRouteTask import KiboRouteTask
    if server_trial.foreign(task) or not _ours(task) or not _in_world(task):
        return False
    began = time.monotonic()
    for _ in range(3):
        if _press_again(task):
            return True
        if not KiboRouteTask._still_in_world(task):
            return False
    return settle(task, state, began)


def settle(task, state, began) -> bool:
    """地图键按满了一轮，都没开，人还在大世界里：是不是一下按键都不理了。began 是这一轮从几时按起。
    返回真：大地图开着了，接着做。返回假：不是这回事，照旧算没开成。认准了不理、又接不回来的，整趟停（LaunchPaused）。
    外服反复打奇波的，传送时也一样，一下都不多按（同 knock）。外服跑图、捡东西照旧：这几下本来就是跑图自己的手。"""
    if server_trial.foreign(task) and vars(task).get("hunt") is not None:
        return False
    if not _ours(task) or vars(task).get("_late_at", -math.inf) >= began or not _in_world(task):          # 画面断过的是卡，不是不理：另外有人管
        return False
    book = _book(task)
    book.rounds = 1 if time.monotonic() - book.last > APART_S else book.rounds + 1
    book.since = began                                          # 每一轮从自己的头一下等起：上一轮没开成，说不了这一下会不会晚开
    try:
        return _wait(task, state, book) if _ignored(task, state, book) else _shown(task)
    finally:
        book.last = time.monotonic()


def _wait(task, state, book) -> bool:
    """试的都不理：等满了再试一遍，还是不理就请它接一回。返回的和 settle 一样。"""
    from src.tasks.KiboRouteTask import KiboRouteTask
    outer = getattr(vars(task).get("_standing"), "key", "")
    KiboRouteTask._stand(task, "deaf")
    try:
        found = _late(task, book)
        if found is None:
            found = _once_more(task, state, book)
        return _wake(task, state, book) if found is None else found
    finally:
        KiboRouteTask._stand(task, outer)


def _late(task, book, most=LATE_S):
    """等一等：慢电脑的大地图晚一分钟才开。开了是真，等满了没开是 None，他叫停了是假。"""
    until = time.monotonic() + GIVE_UP_S
    while time.monotonic() < min(until, max(book.since, vars(task).get("_late_at", -math.inf)) + most):
        if getattr(vars(task).get("hunt"), "held", False) is True:          # 打群落的，他叫停了：别在这里磨
            return False
        if (watch := vars(task).get("_stall")) is not None:
            watch.beat()                                    # 有自己的时限
        frame = task.next_frame()
        if frame is not None and task._map_title_visible(frame):
            opened(task)
            return True
        task.sleep(POLL_S)
    return None


def _once_more(task, state, book):
    """等满了，另外两样再试一遍。试的那十来秒里大地图开了是真，不是这回事是假，还是一下都不理是 None。"""
    deaf = _in_world(task) and _ignored(task, state, book)
    return True if _shown(task) else None if deaf else False


def _page(task, frame) -> str:
    from src.kibo.channel import pages
    from src.tasks.AIControlTask import look_at
    return pages.recognise(look_at(task, frame, task.ocr(frame=frame) or ())).scene


def _in_world(task) -> bool:
    """人还在大世界里，没弹框、没在加载、没在放剧情。认不出是哪一页的也算：按键不理的时候，右边那列按键提示会整个不见。"""
    from src.kibo.channel import scenes
    from src.tasks.KiboRouteTask import KiboRouteTask
    if not KiboRouteTask._still_in_world(task):
        return False
    frame = KiboRouteTask._fresh_look(task)
    return frame is not None and not kicked.panel(frame) and _page(task, frame) in (*scenes.WORLD, "unknown")


def _ignored(task, state, book) -> bool:
    """地图键以外的也不理吗。先转一下镜头，墙挡不住它；没转的，再往前、往后各走一步。
    有一样动了，它就收得到，前面几轮也不算了。光是走不动说明不了什么：叫传送的时候，他多半正卡在石头缝里。
    所以镜头转没转说不准的，接连两轮大地图都没开才算。"""
    turns, walks = _turns(task), None
    if not turns:
        walks = _walks(task, state)
    book.tried = "，".join(f"{name}{ {True: '动了', False: '没动', None: '说不准'}[got] }" for name, got in (("转镜头", turns), ("走路", walks)))
    if turns or walks:
        book.rounds = 0
        return False
    return turns is False or book.rounds > 1


def _turns(task):
    """往旁边转一小下再转回来：景物挪了是真，一动不动是假，说不准（天上、水面、自己就在动）是 None。"""
    from src.tasks.KiboRouteTask import KiboRouteTask
    px = round(TURN_DEG * KiboRouteTask._view(task).yaw)
    before = camera_rate.see(task.next_frame())
    task.sleep(STEP_S)
    if _moved(before, camera_rate.see(task.next_frame())) is not False:
        return None
    seen, until = [], time.monotonic() + LOOK_S
    task._pixels(px)
    try:
        while time.monotonic() < until or len(seen) < 3:           # 慢电脑两秒里只有一两张，也要看满三眼
            task.sleep(STEP_S)
            seen.append(_moved(before, camera_rate.see(task.next_frame())))
            if seen[-1]:
                return True
    finally:
        task._pixels(-px)
    return False if 2 * seen.count(False) > len(seen) else None        # 翅膀正好扇开、树在晃，有一两眼说不准


def _moved(before, now):
    """镜头转开了是真，还在原处是假，说不准是 None。先看有没有一伙景物说转了：翅膀、人一直在镜头前面，转了也会凑成一伙说没转。"""
    turn = camera_rate.turned(before, now, "左右")
    if turn is not None and abs(turn.yaw) >= TURN_DEG / 3:
        return True
    return False if camera_rate.still(before, now) or camera_rate.stays(before, now) is True else None


def _walks(task, state):
    """往前走一步，没动再往后一步（前面可能是墙）：定位看着挪了是真，没挪是假，没有定位的是 None。"""
    at = state()
    if not at.located or not at.m_per_px:
        return None
    sure = False
    for key in (str(task.config.get("前进键") or "w"), "s"):
        task._tap(key, WALK_S)
        until, sure = time.monotonic() + WALK_LOOK_S, False
        while time.monotonic() < until:
            task.sleep(.3)
            now = state()
            sure = now.located and now.region == at.region
            if sure and math.dist((now.x, now.y), (at.x, at.y)) * at.m_per_px >= MOVED_M:
                return True
        if not sure:
            return None
    return False


def _wake(task, state, book) -> bool:
    """认准了。留一张图、写一行线索；后台桌面里请它重新接一回，再按一次地图，慢电脑照样等得到。还不理就整趟停。
    用户自己的桌面上不换最前面的窗口，直接停。"""
    from src.tasks.KiboRouteTask import KiboRouteTask
    if not book.shot and (frame := KiboRouteTask._fresh_look(task)) is not None:
        book.shot = True
        save_shot(frame)
    child, seen, again = vars(task).get("_child") is not None, {}, book.woken
    if child and not again:
        book.woken = True
        task.log_info("游戏的画面在动，按键却一下都不理：全部松开，请它重新接一回")
        seen = KiboRouteTask._wake_child(task)
    KiboRouteTask._jot(task, f"游戏不理按键：地图键 {book.rounds} 轮、{time.monotonic() - book.since:.0f} 秒没开，{book.tried}；"
                             f"{_facts(seen) if child else pc_look.in_front() or '问不出最前面是谁'}{'；这一趟已经接过一回' if again else ''}。{KiboRouteTask._clues(task)}")
    if seen and "error" not in seen:                            # 助手没接成的，什么都没变，不用再等一遍
        book.since = time.monotonic()
        found = _late(task, book, WOKE_S)                       # 开着了就不能再按，再按是关
        if found is None:
            found = _press_again(task) or _late(task, book)
        if found is None:
            found = _once_more(task, state, book)
        if found:
            task.log_info("游戏又收得到按键了，接着跑")
        if found is not None:
            return found
    text = DEAF if child else OWN
    task._out = LaunchPaused(text)                              # 外面哪一层吞掉了也停得住：之后一个键都不再发
    KiboRouteTask._pause_here(task, text)


def _shown(task, tries=2) -> bool:
    """大地图开着没有。一眼认不出的再看一眼。"""
    if task._map_title_steady(tries=tries):
        opened(task)
        return True
    return False


def _press_again(task) -> bool:
    task._require_front()
    task._tap("m", .05)
    task.sleep(1.2)
    return _shown(task, 8)


def _facts(seen) -> str:
    """助手看到的样子。只有窗口种类、程序名和键名。"""
    if "front" not in seen:
        return f"助手没接：{seen.get('error', '没有再问')}"
    front = {"game": "游戏", "none": "一个窗口都没有"}.get(seen["front"]) or f"别的窗口（{seen.get('front_class')}，{seen.get('front_exe') or '问不出程序'}）"
    return (f"最前面：{front}；Windows 说游戏{'没反应' if seen['hung'] else '有反应'}、{'收' if seen['enabled'] else '不收'}输入，键盘焦点{'在' if seen['focus'] else '不在'}它身上；"
            f"按着的键：{'、'.join(seen['keys']) or '没有'}；最前面{'离开过' if seen['left'] else '没能离开'}游戏，{'回来了' if seen['back'] else '没回来'}"
            + (f"（{seen['why']}）" if seen.get("why") else ""))
