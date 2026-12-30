"""飞进山洞、飞出来：扫图、去一个地方、群落循环都用这一份。哪里是洞、走哪条线在 caves.py，一步一步怎么飞在 cave_way.py。约定见 docs/spec/caves.md。

从外面进：能点首领直接传送进来的、从哪个口飞进去的，照估计的时间先试快的；一样不成换另一样，都不成就算了，不来回磨。
没飞成的人还停在洞里：记下「先传送走」（_backfill_relocate），下一程从传送开始；首领打起来的当场就传送走，不等下一程。"""
from __future__ import annotations

import logging
import time
from math import dist
from types import SimpleNamespace

from cv2 import error as VisionError
from ok.task.exceptions import CaptureBusyException, CaptureException, WaitFailedException

from src.kibo import caves, teleport
from src.kibo.camera_agent import ChildInputError
from src.kibo.cave_way import Shut, follow
from src.kibo.egg_tour import SPEED, TRANSFER_S
from src.kibo.route import Route, Waypoint
from src.tasks.KiboRouteTask import KiboRouteTask, _EggHands

logger = logging.getLogger(__name__)
TROUBLE = RuntimeError, ValueError, OSError, CaptureException, CaptureBusyException, WaitFailedException, VisionError, ChildInputError
BEAT_S = .2                             # 按着前进的时候隔这么久看一眼
DOWN_S, RIDE_S = 5., 5.                 # 在口外面从平时的高度降下来；传送到洞里以后骑上坐骑
SIGMA_M = 2.5                           # 推算的高度误差（一倍标准差）比这还大的，不从口上飞进去：模拟里错五米（两倍）以内还过得去，错六米就常蹭到
STRIKES = 2                             # 接连这么几回没飞成，这一趟就不再去这个洞
RISES, TAPS = 6, 2                      # 传送进来站在地上的：看几眼右下的提示，起飞最多按几回
FOUGHT, FELL = "洞里的首领打起来了", "从坐骑上掉下来了"


class Hands(_EggHands):
    """捡蛋那一套手，前进改成一边按着一边看：扫图的账、特殊奇波、暂停、叫停，都跟着导航平时每一拍做的那些走（nav.observe）。"""
    place = "洞里"
    clock = staticmethod(time.monotonic)

    def __init__(self, task, nav, state, region, visit=None):
        super().__init__(task, nav, state, region)
        self.visit, self.say = visit, lambda text: task.log_info(f"山洞：{text}")

    def look(self):
        """看一眼、记一笔。掉下来了、首领打起来了就不飞了。"""
        self.task.next_frame()
        fix = self.state()
        if self.visit is not None:
            self.visit(fix)
        self.nav.observe(fix, fix.located and fix.region == self.region, 0)
        if fix.located and fix.mounted is False:
            raise Shut(FELL)
        if self.task._in_combat():
            raise Shut(FOUGHT)

    def forward(self, seconds, enough=lambda _: False):
        began = self.clock()
        self.task._hold_forward(True)
        try:
            while (held := self.clock() - began) < seconds:
                self.sleep(max(.01, min(BEAT_S, seconds - held)))
                self.look()
                if enough(self.clock() - began):
                    break
        finally:
            self.task._hold_forward(False)


def through(task, nav, state, cave, path, visit=None):
    """人已经骑着、知道多高，在 path（第几个点，…）头上：照走廊飞到头。没飞成返回为什么，人还在洞里。"""
    hands, was = Hands(task, nav, state, cave.region, visit), (vars(task).get("_in_navigation", False), vars(task).get("_exact_region"))
    task._in_navigation, task._exact_region = True, cave.region
    try:
        if hands.height() is None:
            return "说不准自己多高，不进洞"
        nav.exact_gave_up()                              # 路上留下的不算
        if (tell := vars(task).get("_now_flying")) is not None:         # 记账、画线都照眼前这条路线走：还没有的会报错（去一个地方直接传进洞里），是上一张图的会记到那张图去
            tell(Route(cave.name, cave.region, [Waypoint(*cave.nodes[k][:2]) for k in path]))
        here = state()
        follow(hands, [cave.nodes[k] for k in path], cave.scale, cave.lid, hands.look, inside=here.located and cave.holds(here.x, here.y, hands.height() or 0.))
        return ""
    except Shut as why:
        logger.info("%s没飞成：%s", cave.name, why)
        return str(why)
    finally:
        task._in_navigation, task._exact_region = was


def away(task, state, cave):
    """首领打起来了：当场传送到最近的传送点，打着的时候大地图照样开得了。传送不走的，背着它跑开。"""
    try:
        KiboRouteTask._transfer(task, Route(f"离开{cave.name}", cave.region, [Waypoint(*cave.nodes[cave.mouths[0]][:2], scan=False)], replay=True), state, force=True)
        KiboRouteTask._finish_transfer_timing(task, state)
    except TROUBLE as error:
        task.log_info(f"山洞：没能传送走（{error}），先跑开")
        task._combat_next = 0.
        KiboRouteTask._combat_tick(task, state, KiboRouteTask._view(task).yaw)
        task._hold_forward(False)


def given_up(task, cave):
    """这一趟接连没飞成、不再去的，返回最近一回为什么；还去的是空串。"""
    times, why = vars(task).get("_cave_stuck", {}).get(cave.name, (0, ""))
    return why if times >= STRIKES else ""


def _strike(task, cave, why):
    """记一笔飞没飞成，成了就从头数。"""
    stuck = vars(task).setdefault("_cave_stuck", {})
    stuck[cave.name] = (stuck.get(cave.name, (0,))[0] + 1, why) if why else (0, "")
    return why


def along(task, nav, state, cave, path, visit=None):
    """through 加上善后：没飞成的记一笔、下一程先传送走，首领打起来的现在就走。"""
    task._backfill_relocate = bool(why := _strike(task, cave, through(task, nav, state, cave, path, visit)))
    if why == FOUGHT:
        away(task, state, cave)
    return why


def start_at(nav, cave, fix):
    """人在洞里，先去走廊上第几个点。"""
    source = getattr(nav, "exact_source", None)
    return cave.nearest(fix.x, fix.y, data=getattr(source and source(cave.region), "data", None))


def _rise(task, state):
    """骑着也可能还站在地上（能跑能飞的，传送完就是）：亲眼看到右下写着在飞才算飞起来。提示会慢半拍，多看几眼。
    一眼都没认出来的：不知道能不能跑的照旧当在飞，只能飞的坐骑从来不落地。"""
    stood = taps = 0
    for _ in range(RISES):
        landed = KiboRouteTask._landed(task)
        if landed is False:
            return True
        if landed:
            if taps == TAPS:
                return False
            stood, taps = 1, taps + 1
            if KiboRouteTask._takeoff_if_landed(task, state(), confirmed=True):
                return True
        task.sleep(.5)
        task.next_frame()
    return not stood and vars(task).get("_fly_only") is not False


def aboard(task, nav, state, cave, landed=False):
    """在洞里骑上坐骑，高度从脚下定准；本来就骑着、知道多高的不动。landed：刚传送进来，骑着也是停在地上。没骑好返回为什么。"""
    fix = state()
    if not fix.located or fix.region != cave.region:
        return "在洞里认不出自己在哪"
    if fix.mounted is True and not landed:
        return "" if nav._exact() is not None else "说不准自己多高，不在洞里飞"
    task._exact_region = cave.region                     # 放平镜头的时候就要知道得低着头
    try:
        if fix.mounted is not True and KiboRouteTask._mount_up(task) is not True:
            return "在洞里没骑上坐骑"
        if not _rise(task, state):
            return "坐骑没飞起来"
        if not nav.exact_begin(Route("洞里", cave.region, [Waypoint(fix.x, fix.y)], replay=True), fix.x, fix.y):
            return "说不准自己多高，不在洞里飞"
        return ""
    finally:
        task._exact_region = None


def inside(state, cave):
    """人是不是已经在这个洞里。不是墙围着的洞，头顶上面也飞得了人，说不准，当不在。"""
    here = state()
    return here.located and here.region == cave.region and cave.walled and cave.holds(here.x, here.y)


def doors(task, cave, goal, here=None):
    """从外面到第 goal 个点有哪几种进法，快的在前：[(约几秒, 首领图标或者 None, 从走廊第几个点开始)]。here：能照直飞过去的出发点，底图像素。"""
    ways, port = [], cave.boss_port
    if port is not None and cave.name not in vars(task).get("_cave_no_port", ()):
        start = cave.nearest(*port.land)
        ways.append((TRANSFER_S + RIDE_S + cave.seconds(cave.path(start, goal)), port, start))
    if not cave.mouths:
        return ways
    from src.kibo import susu
    stations = teleport.transfers(susu.load(), cave.region)
    shut = vars(task).get("_cave_bad_mouth", ()) if ways else ()          # 从哪个口上没飞成过。没有首领可传送的，还是只能走它
    for k in cave.mouths:
        if (cave.name, k) in shut:
            continue
        out = cave.nodes[k][:2]
        far = TRANSFER_S + RIDE_S + min((dist(out, at) for at in stations), default=1e4) * cave.scale / SPEED
        if here is not None:
            far = min(far, dist(here, out) * cave.scale / SPEED)
        ways.append((far + DOWN_S + cave.seconds(cave.path(k, goal)), None, k))
    return sorted(ways, key=lambda way: way[0])


def port_in(task, nav, state, cave):
    """点首领图标，直接传送进洞里，骑上坐骑。没成返回为什么。"""
    port = cave.boss_port
    route = Route(f"进{cave.name}", cave.region, [Waypoint(*port.land, scan=False)], replay=True)
    KiboRouteTask._transfer(task, route, state, force=True, station=SimpleNamespace(point=port, waypoint=route.waypoints[0], scan=False))
    KiboRouteTask._finish_transfer_timing(task, state)
    return aboard(task, nav, state, cave, landed=True)


def go_in(task, nav, state, cave, goal, outside, visit=None, here=None, path=None):
    """到洞里第 goal 个点。人在外面就进去，已经在里面就直接过去；成了是空串，没成返回为什么，下一程要先传送走。
    outside(点)：飞到口外面，返回没到的缘故；path(从第几个点进来)：不走最近的路，要照哪几个点飞（扫图）。"""
    path, why, source = path or (lambda start: cave.path(start, goal)), "", getattr(nav, "exact_source", None)
    if source is not None and caves.version_of(source(cave.region)) != cave.data:
        return "游戏更新过，洞里还没重新核对"
    if stuck := given_up(task, cave):
        return stuck
    try:
        if not vars(task).get("_backfill_relocate") and inside(state, cave):
            fix = state()
            task._backfill_relocate = bool(why := aboard(task, nav, state, cave))
            return _strike(task, cave, why) if why else along(task, nav, state, cave, path(start_at(nav, cave, fix)), visit)
        for _, port, start in doors(task, cave, goal, here)[:2]:
            if port is not None:
                try:
                    why = port_in(task, nav, state, cave)
                except TROUBLE as error:                 # 首领还没打过、图标点不开：这一趟不再试
                    vars(task).setdefault("_cave_no_port", set()).add(cave.name)
                    why = str(error) or "没能传送进洞里"
            elif not (why := outside(Waypoint(*cave.nodes[start][:2], scan=False, mount=True))) and (nav._exact_book().sigma or 0.) > SIGMA_M:
                why = "说不准自己多高，不从口上飞进去"
            if not why:
                why = along(task, nav, state, cave, path(start), visit)          # 进去过了，撞住了、认不出位置：换个口多半也一样，不来回磨
                if why and port is None:         # 从口上飞没飞成，下一回换传送到首领旁边那条路（12-28 实机：一个口撞了两回，整趟都不去了，另一条路明明能进）
                    vars(task).setdefault("_cave_bad_mouth", set()).add((cave.name, start))
                return why
            task._backfill_relocate = True
            task.log_info(f"山洞：{why}，换一种进法")
    except TROUBLE as error:
        task._backfill_relocate = True                   # 用户叫停、路上看到特殊奇波也从这里走，不算洞进不去
        return str(error) or "中途出了岔子"
    return _strike(task, cave, why or f"{cave.name}进不去")


def go_out(task, nav, state, cave, goal):
    """人在洞里，要去外面的 goal（底图像素）：从最顺的口飞出去。没出去返回为什么。"""
    fix = state()
    start = start_at(nav, cave, fix)
    try:
        if not (why := aboard(task, nav, state, cave)):
            return along(task, nav, state, cave, cave.path(start, out(cave, start, goal)[1]))
    except TROUBLE as error:
        why = str(error) or "中途出了岔子"
    task._backfill_relocate = True
    return why


def out(cave, start, goal):
    """从洞里第 start 个点去外面的 goal，走哪个口最快：(约几秒, 第几个点)。"""
    return min((cave.seconds(cave.path(start, k)) + dist(cave.nodes[k][:2], goal) * cave.scale / SPEED, k) for k in cave.mouths)


def spots(cave):
    """洞里的站位：[(x, y, 脚下多高)]。"""
    from src.kibo import snap
    return [(p.x, p.y, p.z) for p in snap.places(cave.region) if p.z is not None and cave.holds(p.x, p.y, p.z)]


def sweep_s(task, cave):
    """扫图时进洞看一遍大约多久。"""
    seconds, _, start = doors(task, cave, cave.mouths[0])[0]
    return seconds - cave.seconds(cave.path(start, cave.mouths[0])) + cave.seconds(cave.tour(start, spots(cave))[0])


def sweep(task, nav, state, visit, cave, outside):
    """扫图时飞进去看一遍：把洞里的站位都看到，再从口上出来。成了是空串，没成返回为什么。一趟只来一回。"""
    vars(task).setdefault("_cave_swept", set()).add(cave.name)
    return go_in(task, nav, state, cave, cave.mouths[0], outside, visit, path=lambda start: cave.tour(start, spots(cave))[0])
