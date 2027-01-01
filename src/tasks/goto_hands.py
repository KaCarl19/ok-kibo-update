"""去一个地方：飞过去，停在那里。传送、上坐骑、绕开东西都是跑图那一套，这里只定怎么去、最后说一句结果。约定见 docs/spec/goto.md。"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from math import dist

from cv2 import error as VisionError
from ok.task.exceptions import CaptureBusyException, CaptureException, WaitFailedException

from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import goto, no_go
from src.kibo.channel.orders import said_after
from src.kibo.game_launcher import LaunchPaused
from src.kibo.route import Waypoint
from src.kibo.run_summary import FOUND, BackfillEnd

logger = logging.getLogger(__name__)

HERE_M = 10.            # 离那里这么近，就是已经在了。原来是 15 米：差 11、14 米的说到了，人没动（2026-12-31 实机 212616、212813）
TOWN_M = 15.            # 城里、山洞里照旧这么近就算：再飞一次要先换模式、传送走，或者从洞口重新进
ARRIVE_M = 5.           # 只差几十米的那一小段，飞的那边离它这么近才算到。平常照他设的到点半径（8 到 15 米），差十来米的一动不动就算到了
NEAR_M = 30.            # 飞的那边给扫图放宽过，说「到了」时可能还差几十米：比这远的不算到
# 飞的那边说的原话里有哪个词，就换成哪一句。从上往下先对上的算；都对不上的说「中途出了岔子」，原话在日志里
PLAIN = ((("付费",), "路上碰到付费画面，停下了"), (("风险确认",), "你收回了键鼠风险那个勾"), (("禁飞", "边界", "空气墙", "城区"), "那里飞不进去"),
         (("打起来",), "洞里的首领打起来了，先躲开了"), (("更新过",), "游戏更新过，这个洞软件要重新核对，先去不了"), (("多人模式",), "弗利斯城里还是多人模式，坐骑飞不进去"), (("受阻", "障碍", "脱困", "绕行", "困住", "挡着"), "路上有东西挡着，绕不过去"),
         (("弗利斯城里的传送点",), "弗利斯城里的传送点还没点亮，先自己去点亮它"), (("传送", "地图", "加载", "面板"), "没能传送过去"), (("多高", "高度对不上"), "认不准自己飞多高"),
         (("掉下来",), "从坐骑上掉下来了"), (("没飞起来",), "坐骑没飞起来"), (("坐骑", "骑乘", "起飞"), "没骑上坐骑"), (("定位", "位置", "自己在哪"), "认不出人在哪"))
FOUND_SAID, SHORT = "路上看到了特殊奇波，照你的设置停在它旁边", "没能停到跟前"
WALKED = "路上有东西挡着，绕不过去", "没骑上坐骑", "中途出了岔子", SHORT          # 走着去的也会落到这几句上，见 _on_foot


def begin(task):
    """开跑之前读好要去哪。读不出来就说清楚，返回 None，任务什么都不做。"""
    task.went = None
    try:
        return goto.read_order()
    except ValueError as error:
        task.log_info(f"没有出发。{error}", notify=True)
        return None


def run(task, goal, nav, state, fly, visit=None):
    """飞到 goal 停下。返回没到的缘故，到了是空串。结果也记在 task.went：(到没到, 怎么说)。
    visit：每一眼查一遍有没有特殊奇波，山洞里自己一步一步飞的那一段要用；飞在外面的由 fly 自己查。"""
    vars(task).pop("_backfill_relocate", None)       # 上一趟没飞成留下的「先传送走」。要不要先传送，这一趟自己定
    task._transfer_failures = 0                      # 上一趟传送失败的次数，也别算到这一趟头上
    try:
        try:
            goal, why, here = _travel(task, goal, nav, state, fly, visit)
        except LaunchPaused as pause:                # 要人登录、助手断了。这时别再问人在哪，助手还断着的话又得等三分钟
            _close(task, goal, None, said_after(str(pause)).rstrip("。"))
            raise
        why = _plain(why)
        if why in WALKED and (said := _on_foot(task, here)):
            task.info_set("游戏准备", f"{said}。")        # 首页照整句摆步骤，包在总结里的认不出
            why = said
        return _close(task, goal, here, why)
    finally:
        task._run_summary.maps.clear()               # 路上看到的已经记进记录簿了；留着的话，收尾会当成跑图没跑完来说。被叫停的也一样


def _plain(why):
    if not why or why == SHORT:
        return why
    logger.info("去一个地方没到，原话是：%s", why)
    return FOUND_SAID if why == FOUND else next((said for words, said in PLAIN if any(word in why for word in words)), "中途出了岔子")


def _on_foot(task, here):
    """坐骑一回都没出来过、最后也没骑着：是走着去的，卡在哪都不要紧，要说的是坐骑。不是这样的是空的。"""
    from src.tasks.KiboRouteTask import KiboRouteTask
    return "" if here is not None and here.mounted is True else KiboRouteTask._never_rode(task).rstrip("。")


def _standing(task, state):
    """人在哪、骑没骑。刚开始那几拍还认不出来，最多等三秒。"""
    for _ in range(8):
        if (here := state()).located and here.mounted is not None:
            break
        task.sleep(.4)
    return here


def _plan(task, goal, nav, here):
    """停在哪、先传送到哪里、中间在哪拐一下：要出发了才知道会从哪边过去，交代时挑的那一点不算数。here 是能照直飞过去的出发点，没有就是 None。
    第二样是 None 就照直飞，空的是两样都行、由飞的那边看远近定；第三样多半是空的。"""
    from src.kibo.planner import flight_edge_check
    from src.tasks.KiboRouteTask import KiboRouteTask, _select_transfer
    scale = METERS_PER_PIXEL[goal.region]

    def door(spot):
        """到时候真会选哪个传送点，去那里问：挨着出口的、落地失败过的它都不用，自己另排一遍就会对不上。"""
        point, _ = _select_transfer(task, goal.region, Waypoint(*spot), scale, allowed=allowed)
        return point and (point.x, point.y)
    try:
        exact = KiboRouteTask._exact_ready(nav, goal.region)
        allowed = flight_edge_check(goal.region, scale, rocks=not exact)
        goal, first = goto.way(goal, here, door, allowed)
        turn = goto.around(goal, here, door, allowed) if exact else None         # 没有真实地形的，给一串点也只飞头一个
        return (goal, turn[1], [turn[0]]) if turn else (goal, first, [])
    except ValueError as error:                      # 没有障碍图、一圈都停不住：照交代时挑的那一点去，去不去得了由飞的那边说
        logger.info("没能重挑停的地方：%s", error)
        return goal, (), []


def _travel(task, asked, nav, state, fly, visit):
    """最多飞两次。助手断过的那一次不算，接上以后照样从头挑。返回 (停在哪, 没到的缘故, 最后看到人在哪)。"""
    from src.tasks.KiboRouteTask import KiboRouteTask
    for again in ("", "，再试一次"):
        vars(task).pop("_helper_back_at", None)          # 上一回断过的不算在这一回头上，不然没飞成也当是它害的，又多飞一遍
        *got, over = KiboRouteTask._through_break(task, lambda: _once(task, asked, nav, state, fly, f"去{asked.name}{again}", visit), lambda got: got[-1])
        if over:
            break
    return got


def _once(task, asked, nav, state, fly, label, visit):
    """看人在哪、挑从哪边过去，飞一次。返回 (停在哪, 没到的缘故, 最后看到人在哪, 是不是不用再飞了)。"""
    from src.tasks import city_hands
    from src.tasks.KiboRouteTask import KiboRouteTask, NoStation
    here = _standing(task, state)
    if (cave := goto.den(asked)) is not None:
        return _into(task, asked, nav, state, fly, label, cave, here, visit)
    city_hands.tidy(task, state)
    waits = vars(task).get("_backfill_relocate") or vars(task).get("_transfer_pending") or here.located and no_go.walled_off(here.region, here.x, here.y)
    if no_go.in_city(asked.region, asked.x, asked.y) and not waits and (left := _left(asked, here)) is not None and left <= TOWN_M:
        return asked, "", here, True                     # 已经站在那里了：不替他换模式，也不传送走
    if no_go.in_city(asked.region, asked.x, asked.y) and KiboRouteTask._exact_ready(nav, asked.region):          # 要先换成单人模式，才算得出从哪边飞进去
        try:
            why = city_hands.solo(task, state)
        except LaunchPaused:
            raise
        except (RuntimeError, OSError, ValueError, CaptureException, CaptureBusyException, WaitFailedException, VisionError) as error:          # 没传送成的，再来一回
            return asked, str(error), state(), isinstance(error, NoStation)
        if why:
            return asked, why, state(), city_hands.given_up(task)
        here = _standing(task, state)
    # 上一次半路卡住的、传送到一半的、停在空气墙围住的首领洞里的，都先传送走
    away = bool(vars(task).pop("_backfill_relocate", False) or vars(task).get("_transfer_pending")
                or here.located and no_go.walled_off(here.region, here.x, here.y))
    near = not away and _left(asked, here) is not None
    goal, door, bends = _plan(task, asked, nav, (here.x, here.y) if near else None)
    if near and _left(goal, here) <= HERE_M:
        return goal, "", here, True
    if here.located and here.mounted is False:
        task._mark_teleport_ground(here)             # 站在地上：高度从脚下的地面算起
    vars(task).pop("_backfill_blocked", None)        # 上次卡在半路的那一带，这回重新试
    task._backfill_relocate = away or bool(door)     # 挑好了先传送的要说死，不然那边看人更近，又改成照直飞，正好从首领头顶过
    beside = near and door is None and _left(goal, here) <= TOWN_M
    task.info_set("进度", label)
    points = [Waypoint(*at, mount=True) for at in (*bends, (goal.x, goal.y))]
    try:
        with _closer(nav, near and door is None and _left(goal, here) <= NEAR_M):
            ok, why = fly(goal.region, points if bends else points[0], label, near and door is None)
    except BackfillEnd as end:
        if str(end) == FOUND:
            task._release_forward_hard()             # 记着「已停」时松键不会取消游戏的自动前进，坐骑会自己一直往前飞
        return goal, str(end), state(), True
    here = state()
    left = _left(goal, here)
    if ok and _there(goal, here) and not (beside and left is not None and left > HERE_M):
        return goal, "", here, True
    if beside and left is not None and left <= NEAR_M:
        vars(task).pop("_backfill_relocate", None)      # 只差十来米、中间过不去：停在这里，说还差几米。传送走再绕一大圈飞回来，多半还是停在这儿
        return goal, SHORT if ok else why, here, True
    return goal, SHORT if ok else why, here, False


@contextmanager
def _closer(nav, short):
    """这一程只有几十米的，要飞的那边停得近一点，飞完放回去。"""
    kept = getattr(nav, "arrive_m", None)
    if not short or not isinstance(kept, (int, float)):
        yield
        return
    nav.arrive_m = min(kept, ARRIVE_M)
    try:
        yield
    finally:
        nav.arrive_m = kept


def _into(task, asked, nav, state, fly, label, cave, here, visit):
    """去的是山洞里：能传送进去的传送，不能的从口上飞进去，停在走廊上离它最近的地方。"""
    from src.tasks import cave_hands
    goal = goto.settle(asked)
    if (left := _left(goal, here)) is not None and left <= TOWN_M:
        return goal, "", here, True
    if here.located and here.mounted is False:
        task._mark_teleport_ground(here)
    vars(task).pop("_backfill_blocked", None)
    if vars(task).get("_transfer_pending"):
        task._backfill_relocate = True
    task.info_set("进度", label)

    def outside(door):
        ok, why = fly(goal.region, door, label, False)
        return "" if ok else why
    try:
        why = cave_hands.go_in(task, nav, state, cave, cave.nearest(goal.x, goal.y), outside, visit)
    except BackfillEnd as end:
        if str(end) == FOUND:
            task._release_forward_hard()
        return goal, str(end), state(), True
    here = state()
    if why == cave_hands.FOUGHT:
        return goal, why, here, True
    return goal, why or ("" if (left := _left(goal, here)) is None or left <= NEAR_M else SHORT), here, not why


def _there(goal, here):
    """真的到了没有：离停的点够近，也没飘进首领的领地。认不出人在哪的，听飞的那边说的。"""
    left = _left(goal, here)
    return left is None or left <= NEAR_M and not goto.on_ground(goal.region, here.x, here.y)


def _left(goal, here, aim=False):
    """离停的点还有几米，aim 是离他说的那个地方；不在那张图上、认不出位置是 None。"""
    if here is None or not here.located or here.region != goal.region:
        return None
    return dist((here.x, here.y), aim and goal.aim or (goal.x, goal.y)) * METERS_PER_PIXEL[goal.region]


def _close(task, goal, here, why):
    """最后那一句，说给用户听，也记在 task.went 里。here 是最后看到人在哪，不知道是 None。"""
    seen = sum(len(result.sightings) for result in task._run_summary.maps.values())
    line = goto.ending(goal, why, _left(goal, here, aim=True), seen)
    task.went = not why, line
    task.info_set("跑图状态", line)
    task.log_info(line, notify=True)
    return why
