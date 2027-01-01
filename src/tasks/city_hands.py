"""弗利斯城里面：多人模式下不让骑坐骑、不让用星结卡，飞进去当场被放下来。要进城的，先传送到城里的传送点，看是不是单人模式，不是就切过去。
怎么认、怎么点在 channel/crowd.py，城在哪、进不进得去在 no_go.py。约定见 docs/spec/city-mode.md。"""
from __future__ import annotations

import logging
from types import SimpleNamespace

from cv2 import error as VisionError
from ok.task.exceptions import CaptureBusyException, CaptureException, WaitFailedException

from src.kibo import no_go
from src.kibo.channel import crowd, work
from src.kibo.channel.pages import recognise
from src.kibo.game_launcher import LaunchPaused
from src.kibo.route import Route, Waypoint

logger = logging.getLogger(__name__)
NODE = "弗利斯城·星脉节点"
STILL = "弗利斯城里还是多人模式，坐骑飞不进去"
UNLIT = "弗利斯城里的传送点还没点亮，软件进不去"
PAUSED_S, SHUT_S = .3, 20.      # SHUT_S：关「模式选择」最多等这么久
TROUBLE = RuntimeError, OSError, ValueError, CaptureException, CaptureBusyException, WaitFailedException, VisionError
TRIES = 2                       # 一趟里切了这么多回都不成的，城里剩下的几处不再一处一处地传送进去试


def _node():
    from src.kibo import susu
    return next((p for p in susu.load().points if p.region == no_go.CITY_IN and p.category == "transfer" and p.name == NODE), None)


def afresh(task):
    """开跑、重新进了游戏：城里是哪一种模式不知道了，切不成的那几回也不算了。"""
    no_go.solo(False)
    vars(task).update(_city_seen=None, _city_failed=(0, ""), _city_page=False, _city_changed=False)


def tidy(task, state):
    """每一程开头叫一次，去哪里都叫。「模式选择」上回没关成的先关掉：开着它，大地图打不开，后面一程都传送不成。
    看过以后又暂停过、切走过的，他可能自己换回多人了：城先当关着，不进城的那几程也绕开它。"""
    from src.tasks.clear_hands import pauses
    if vars(task).get("_city_page"):
        shut(task)
    if no_go.solo() and vars(task).get("_city_seen") != pauses(task):
        no_go.solo(False)
        here = state()
        if here.located and no_go.in_city(here.region, here.x, here.y):          # 站在城里召不出坐骑：先传送走，不然会一步一步走出城去
            task._backfill_relocate = True


def refused(task):
    """在城里召不出坐骑：多半又成了多人模式，下一回重新看。也算没成的一回，不会没完没了地传送进城。"""
    no_go.solo(False)
    task._city_failed = _failed(task)[0] + 1, STILL


def _failed(task) -> tuple:
    """这一趟没成过几回，最近一回为什么。"""
    return vars(task).get("_city_failed", (0, ""))


def given_up(task) -> bool:
    return _failed(task)[0] >= TRIES


def solo(task, state) -> str:
    """要进城了。成了是空串，没成说为什么。一趟里看清一次就不再看；换号、重开游戏、在城里召不出坐骑、中间暂停过、切走过以后重新看：他可能自己换回去了。
    传送不成的照样抛出去，和别的程一样算。"""
    from src.tasks.clear_hands import pauses
    tidy(task, state)
    if no_go.solo():
        return ""
    if not no_go.CITY_OPEN:
        return "在弗利斯城里，软件不飞进去"
    if given_up(task):
        return _failed(task)[1]
    from src.tasks.KiboRouteTask import KiboRouteTask, NoStation
    node = _node()
    if node is None:
        return "没有城里那个传送点的资料"
    task.log_info("要去的地方在弗利斯城里，先传送进城，看是不是单人模式")
    route = Route("进弗利斯城", node.region, [Waypoint(node.x, node.y, scan=False)], replay=True)
    try:
        KiboRouteTask._transfer(task, route, state, force=True, station=SimpleNamespace(point=node, waypoint=route.waypoints[0], scan=False))
    except NoStation as error:                          # 再试几处也一样：城里剩下的不去了
        task._city_failed = TRIES, UNLIT
        raise NoStation(UNLIT) from error
    KiboRouteTask._finish_transfer_timing(task, state)
    task._hold_forward(False)
    task._backfill_relocate = True                      # 没换成的：站在城里召不出坐骑，下一处先传送走
    breaks = vars(task).get("_helper_back_at")
    try:
        done = _switch(task)
    except LaunchPaused:
        raise
    except Exception:                                   # 取不到画面这一类：外面会从头再来，先把开着的那一页关掉
        shut(task)
        raise
    if done is None:                                    # 打群落的时候暂停、叫停了：流程自己等、自己收尾
        from src.tasks.hunt_hands import PAUSED
        return PAUSED
    if not done.ok:
        why = STILL if done.note == "stuck" else done.message.rstrip("。")
        broke = KiboRouteTask._helpers_back(task, ask=True) or vars(task).get("_helper_back_at") != breaks         # 助手断过的，外面会从头再来一遍
        shut(task)
        if not broke:
            task._city_failed = _failed(task)[0] + 1, why
        task.log_info(f"没能换成单人模式：{done.message}")
        return why
    no_go.solo(True)
    changed = bool(done.value) or bool(vars(task).get("_city_changed"))          # 点了「确认」正好暂停、断了一下的，再看已经是单人了：也是软件换的
    task._city_page = task._city_changed = False
    if not changed:                                     # 本来就是单人的：刚才召不出坐骑不怪模式，前面那几回不算了
        task._city_failed = 0, ""
    task._city_seen = pauses(task)
    task._backfill_relocate = False                     # 刚传送过来，从这里起飞
    task.log_info("弗利斯城里：已经换成单人模式，坐骑能飞了。想和别人一起玩，回城里点左上角那个小人再换回来" if changed else "弗利斯城里：本来就是单人模式，直接飞", notify=changed)
    return ""


def _switch(task):
    """看是哪一种，切成单人。暂停了、切走了：等他回来，从头再看。打群落的时候碰上这些，返回 None，马上放手。"""
    from src.tasks.hunt_hands import AGAIN, PAUSED, STOLEN, RouteHands, _paused
    loop = vars(task).get("hunt")

    class Hands(RouteHands):
        def _mind(self):
            super()._mind()
            if loop is not None and loop.held:
                raise work.Halted("你按了停止")

    done = crowd.Done(False, None, "", STOLEN)
    for _ in range(1 + AGAIN):
        hands = Hands(task, None)
        try:
            done = work.drive(hands, crowd.Alone(log=lambda row: _note(task, row)))
            break
        except LaunchPaused:                            # 号被退出来了也是 Halted：整趟停下
            raise
        except work.Halted as halt:
            away = isinstance(halt, work.Away)
            if loop is not None and (away or loop.held or _paused(task)):
                return None
            if not away and str(halt) != PAUSED and not _paused(task):
                done = crowd.Done(False, None, "", str(halt))
                break
            task._require_front()                       # 停在这里等他：继续了、切回来了才往下走
            while _paused(task):                        # 停的是整个软件的（旧界面的运行栏），上面那一句不等
                if (watch := vars(task).get("_stall")) is not None:
                    watch.beat()
                task.sleep(PAUSED_S)
    return done


def shut(task):
    """「模式选择」可能还开着（_city_page）：关掉它，不然后面的传送一回都打不开大地图。没关成的记着，传送以前、下一程开头再关。
    只照新的一眼按 Esc：那一页一动不动时截图十来秒才给一张，等着；照旧的一眼按，页面其实关了的话，会把主菜单叫出来。"""
    from src.tasks.hunt_hands import RouteHands
    if not vars(task).get("_city_page"):
        return
    try:
        hands, pressed = RouteHands(task, None), 0
        until = hands.now() + SHUT_S
        while hands.now() < until and pressed < TRIES + 1:
            look = hands.look()
            if look is not None and recognise(look).scene != "play_mode":
                task._city_page = False
                return
            if look is not None:
                hands.key("esc")
                pressed += 1
            hands.sleep(1.)
    except LaunchPaused:
        raise
    except (work.Halted, *TROUBLE) as error:
        logger.info("「模式选择」没关成：%s", error)


def _note(task, row):
    """每点一下以前叫一次。"""
    task._city_page = True
    task._city_changed = vars(task).get("_city_changed") is True or row["step"] == crowd.CONFIRM
    if (recorder := vars(task).get("_recorder")) is not None:
        recorder.flight(**{name: value for name, value in row.items() if name != "event"} | {"city_mode": row["step"]})
