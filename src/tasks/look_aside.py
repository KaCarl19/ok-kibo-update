"""跑整张图的路上，看到像特殊奇波、还没看准位置的，当场拐过去看一眼，看完接着飞。约定见 docs/spec/special-kibo.md「当场拐过去看一眼」。

这里不碰输入：拐过去、飞回来都用跑图自己的那几步（KiboRouteTask._fly_approach、_back_on_route）。没看清的不改标记，跑完那次回头看照旧。
"""
from __future__ import annotations

import math
import time
from datetime import datetime
from math import dist

from src.kibo import scan_range
from src.kibo.kibo_marks import MERGE_M, is_over, is_sure
from src.kibo.records import BEIJING

SWITCH = "路上拐过去看一眼"
OFF_M, TIMES, MOST_S = 100., 4, 25.     # 离得多远以内才拐；一趟最多几次；拐过去加上看，一次最多多久
STAND_M = 20.                           # 飞到离它这么近停下。40 米以内图标就不夹在边上了，标的位置还可能差十来米
STARE_S = 4.                            # 飞到了还没看清，最多再看这么久：图标一阵有一阵没有
STAY_S = 20.                            # 补飞专程去看的，到了以后画面上它的标记还在：最多再看这么久
UP_CLOSE, BY_MARKER = 2, 1              # 看清到什么份上：近处看准了两眼；只照画面上它头上的标记算看到了
FRESH_S = 30.                           # 多久以内看到过的才算眼前这只：早先几趟留下的问号不拐
AHEAD_M, CLOSER_M = 200., 10.           # 航线往前这么远以内，自己会飞得更近这么多的，先不拐，等它最近的时候再看
RISE_M = 30.                            # 去的路上地面比脚下高出这么多的不去：光升上去就要四秒，还容易顶在坡上
BACK_M = 10.                            # 离航线这么近，不用专门飞回去
LOOK_EVERY_S = .5
# 扫描范围大于 100 米时：看到的常在几百米外，不再按离多远算，按多花几秒算
LATER_S, SAVES = 58., .85               # 跑完再传送回来看一只平均这么久（14 趟里 22 次）；现在去省得下一成半才去
FLY_MPS, TURN_S, CLIMB_MPS = 9., 4., 8. # 拐出去平均每秒几米；掉头加看清几秒；一路要多升的，每秒几米
WIDE_TIMES, STEEP_M, MOVED_M = 8, 150., 25.     # 一趟最多几次；多高的坡以内肯去；方向越看越准，猜的地方挪了这么远就改飞过去
LOST = object()                         # 飞不回航线上去
NIGHT = (3, 55), (4, 10)                # 凌晨 4 点换一批，还会弹月卡、奖励。和路上去抓的（route_catch.NIGHT）一样


class Aside(Exception):
    """路上看到像特殊奇波、没看准位置的，当场断开。只在 KiboRouteTask._walk 里接，所以不能是 RuntimeError 那几种：那些会被当成这一段飞坏了。"""


class _Moved(Exception):
    """它不在原来猜的地方，要改飞别处。"""


class _Enough(Exception):
    """看清了，或者时间到了，不往前飞了。"""


def _wall():
    return time.time()


class Looker:
    """ahead 是飞着正经路线的时候，问后面还有哪几个点；绕路、传送、补漏的时候是 None，不拐。"""

    rise = 0.                               # 刚问过的那一处，去的路上地面比脚下高出几米

    def __init__(self, task, nav, state, *, marks=None, clock=time.monotonic):
        from src.kibo.kibo_marks import KiboMarks
        self.task, self.nav, self.state, self.clock, self.marks = task, nav, state, clock, marks or KiboMarks.shared()
        self.ahead, self.times, self.seen = None, 0, 0          # times 拐了几次，seen 其中当场看清几次
        self.halt = False                       # 看准了就停的：已经该停了
        self.met, self.due, self._next, self._maps = set(), None, -math.inf, {}         # met：这一趟拐过去看过的，不再拐

    # ---- 看到了 ----

    def look(self, sample):
        """跑图的每一眼都叫。该拐的抛 Aside。"""
        if self.ahead is None or self.times >= (WIDE_TIMES if wide() else TIMES) or not sample.located or not sample.m_per_px or sample.mounted is not True or (now := self.clock()) < self._next:
            return
        self._next = now + LOOK_EVERY_S
        from src.kibo.snap import where
        here, scale = (sample.x, sample.y), sample.m_per_px
        for mark in self.marks.likely(sample.region):
            if mark["id"] in self.met or not 0 <= self.marks.clock() - mark["last"] <= FRESH_S:
                continue
            spot = tuple(where(mark["x"], mark["y"], mark.get("snap")))
            gap = dist(here, spot) * scale
            if wide():
                now, best = detour(here, spot, self.ahead(), scale)
                early = mark.get("radius", 0.) > MOVED_M or now > min(best + 2., SAVES * LATER_S)          # 还说不准在哪、后面再拐更省的，先接着飞
            else:
                early = gap > OFF_M or nearest(spot, here, self.ahead(), scale) <= gap - CLOSER_M
            if early or night() or self.why_not(sample.region, here, spot, scale) or wide() and now + self.rise / CLIMB_MPS > SAVES * LATER_S:
                continue
            self._pick(mark, spot, here, scale)
            raise Aside("路上看到一只像特殊奇波的")

    def _pick(self, mark, spot, here, scale):
        self.met.add(mark["id"])
        self.times += 1
        self.due = mark, spot, here, scale

    def watching(self, visit):
        """飞正经路线时的每一眼。看准了就停的，记下来：这一段是停下的，不是飞到头的。"""
        def look(sample):
            self.halt = bool(visit(sample))
            return self.halt
        self.halt = False
        return look

    def finish(self, nav, route, visit):
        """这一段飞到头了，后面反正要传送走：还有没看准的，现在去比跑完再回来省的就去，看完不用飞回来。只在扫描范围大于 100 米时。"""
        if not wide() or night():
            return
        from src.kibo.snap import where
        while self.times < WIDE_TIMES and not self.halt:
            fix = self.state()
            if not fix.located or fix.region != route.region or not fix.m_per_px or fix.mounted is not True:
                return
            here, found = (fix.x, fix.y), []
            for mark in self.marks.likely(fix.region):
                spot = tuple(where(mark["x"], mark["y"], mark.get("snap")))
                cost = detour(here, spot, (), fix.m_per_px)[0]
                if (mark["id"] not in self.met and 0 <= self.marks.clock() - mark["last"] <= FRESH_S and cost <= SAVES * LATER_S
                        and not self.why_not(fix.region, here, spot, fix.m_per_px) and (cost := cost + self.rise / CLIMB_MPS) <= SAVES * LATER_S):
                    found.append((cost, mark["id"], mark, spot, self.rise))
            if not found:
                return
            _, _, mark, spot, self.rise = min(found, key=lambda one: one[:2])
            self._pick(mark, spot, here, fix.m_per_px)
            self.go(nav, route, visit)
            if getattr(vars(self.task).get("_catcher"), "queue", None):
                return                                  # 要去抓的，先抓眼前这只

    def why_not(self, region, here, spot, scale, aim=None):
        """从这里拐过去为什么不行，行是空串。正经航线是绕开首领、禁飞区的，拐出去这一段没人管，所以先问。aim 是真要飞到哪，不说的停在它跟前。"""
        from src.kibo import goto, no_go
        shut, allowed, grounds, data = self._map(region, scale)
        if data is None:
            return "没有这张图的地形资料"
        aim = aim or short_of(here, spot, scale)
        if no_go.walled_off(region, *spot):
            return "被空气墙围着"
        if why := shut(*aim):
            return why
        way = self._way(region, here, aim, scale)
        if way is None:
            return "连线穿过不许飞的地方"
        high = []
        for a, b in zip([here, *way], way):
            steps = max(1, math.ceil(dist(a, b) * scale / 5.))
            high += [data.surface.at(*data.world(a[0] + (b[0] - a[0]) * k / steps, a[1] + (b[1] - a[1]) * k / steps)) for k in range(steps + 1)]
        known = [value for value in high if value is not None]
        self.rise = 0. if high[0] is None else max(known) - high[0]
        return "去的路上太陡" if high[0] is None or self.rise > (STEEP_M if wide() else RISE_M) else ""

    def _way(self, region, here, aim, scale):
        """飞过去经过哪几点，最后一点是 aim。照直过不去的，范围大时先拐一下绕开首领的领地；还不行是 None。"""
        from src.kibo import goto
        _, allowed, grounds, _ = self._map(region, scale)
        if allowed(here, aim) and not goto._crossed(grounds, scale, here, aim):
            return [aim]
        if not wide() or not allowed(aim, aim):
            return None
        turn = goto.around(goto.Goal(region, *aim, ""), here, lambda spot: None, allowed)
        return None if turn is None else [turn[0], aim]

    def _map(self, region, scale):
        """这张图上哪里去不得、地面多高。读一次记着。"""
        if region not in self._maps:
            from src.kibo import goto
            from src.kibo.planner import flight_edge_check
            from src.tasks.KiboRouteTask import KiboRouteTask
            allowed = flight_edge_check(region, scale, rocks=False)
            ground = self.nav.exact_source(region) if KiboRouteTask._exact_ready(self.nav, region) else None
            self._maps[region] = goto.shut(region, allowed), allowed, goto._grounds(region), None if ground is None else ground.data
        return self._maps[region]

    # ---- 去看 ----

    def go(self, nav, route, visit):
        """拐过去看一眼。看清了、到时间了、飞不过去的都返回，接着由 back() 飞回去。返回看没看清。
        照画面上它头上的标记看到了的（小地图图标给别的图标盖住了），也算看清；还是飞到跟前，图标多半就看准了，位置准得多。"""
        from src.kibo.map_service import MapService
        since = self.marks.clock()              # 要在开始算数以前记：刚开始就照标记看到了的，也是这一回看到的
        with MapService.looking():
            return self._go(nav, route, visit, since)

    def _go(self, nav, route, visit, since):
        from cv2 import error as VisionError
        from ok.task.exceptions import CaptureBusyException, CaptureException, WaitFailedException
        from src.tasks.KiboRouteTask import KiboRouteTask
        task, (mark, spot, here, scale) = self.task, self.due
        began, self.halt = self.clock(), False
        most = MOST_S if not wide() else max(MOST_S, 1.6 * dist(here, spot) * scale / FLY_MPS + self.rise / CLIMB_MPS + STARE_S + TURN_S)
        until, terrain, clear, trouble = began + most, vars(task).get("_by_terrain", False), 0, ""

        def watch(sample):
            nonlocal clear
            self.halt = bool(visit(sample))
            clear = max(clear, self.seen_since(route.region, since, mark))
            if self.halt or clear == UP_CLOSE or self.clock() >= until:
                raise _Enough
            if (wide() or clear) and sample.located and self._moved(route.region, mark, spot, scale):
                raise _Moved
            return False

        def fly(way):
            task._fly_approach(nav, plain(route), 0, way, watch, lambda: None)
        task.log_info(f"路过看到一只像特殊奇波的，没看准，拐过去看一眼（这一趟第 {self.times} 次，最多 {WIDE_TIMES if wide() else TIMES} 次）")
        task.glancing = True
        try:
            task._by_terrain = True             # 只在有真实地形的图上拐，山石归它管
            for _ in range(4):                  # 方向越看越准：半路上猜的地方变了，改飞新的那处
                aim = short_of(here, spot, scale)
                try:
                    fly(self._way(route.region, here, aim, scale) or [aim])
                    stop = min(until, self.clock() + STARE_S)
                    while self.clock() < stop:
                        task.sleep(.3)
                        watch(self.state())
                    self.linger(route.region, fly, watch, since, until, mark)
                    break
                except _Moved:
                    fix, spot = self.state(), self._moved(route.region, mark, spot, scale) or spot
                    here = (fix.x, fix.y) if fix.located else here
                    if why := self.why_not(route.region, here, spot, scale):
                        raise RuntimeError(why) from None
                    more = dist(here, spot) * scale / FLY_MPS + self.rise / CLIMB_MPS + TURN_S
                    if more > SAVES * LATER_S:
                        raise RuntimeError("它在更远的地方，跑完再去看更省") from None
                    until = max(until, self.clock() + 1.6 * more + STARE_S)
        except _Enough:
            pass
        except (RuntimeError, ValueError, OSError, CaptureException, CaptureBusyException, WaitFailedException, VisionError) as error:
            trouble = str(error)
            KiboRouteTask._diagnostic(task, f"没能飞到它旁边：{error}")
        finally:
            task._by_terrain, task.glancing = terrain, False
            task._hold_forward(False)
        clear = UP_CLOSE if self.halt else clear
        self.seen += bool(clear)
        took = self.clock() - began
        if (summary := vars(task).get("_run_summary")) is not None:
            summary.asides = self.times, self.seen
        if recorder := vars(task).get("_recorder"):         # 好算值不值：离多远拐的，花了几秒，看没看清
            recorder.flight(glance=mark["id"], glance_nth=self.times, glance_m=round(dist(here, spot) * scale), glance_s=round(took, 1), glance_ok=bool(clear), glance_why=trouble)
        task.log_info(f"看清了，是特殊奇波，用了 {took:.0f} 秒" if clear == UP_CLOSE else f"看到它头上的标记了，是特殊奇波，位置是推的，用了 {took:.0f} 秒" if clear else
                      f"看了 {took:.0f} 秒，还是没看清，先接着跑，跑完再回头看一眼")
        return bool(clear)

    def linger(self, region, fly, watch, since, until, mark=None):
        """到了地方还没看清，画面上它的标记却还在：别扭头就走。先朝标记那处再飞过去一点（人要动，几眼的米数才对得上），看清了、标记没了、到 until 为止。
        2026-12-30 玩家那一回：离它 51 米一路近到 28 米，标记越来越清楚，软件到了猜的地方就转头去下一处。
        看得到的是旁边早就标准了的那颗星的，不算：一百米外都看得到它的标记，守着也看不清要看的这一处。"""
        from src.kibo.map_service import MapService
        went = False
        while self.clock() < until and (how := self.seen_since(region, since, mark)) < UP_CLOSE and (seen := MapService.floating()) is not None and seen[0] == region:
            fix, spot = self.state(), seen[2] and tuple(seen[2][:2])
            if spot and fix.m_per_px and any(is_sure(one) and not is_over(one) and one.get("spotted", 0) < since
                                             and dist((one["x"], one["y"]), spot) * fix.m_per_px <= MERGE_M for one in self.marks.marks(region)):
                return
            if not went and spot and fix.located and fix.region == region and fix.m_per_px:
                went, here = True, (fix.x, fix.y)
                if not self.why_not(region, here, spot, fix.m_per_px, aim=spot):
                    fly(self._way(region, here, spot, fix.m_per_px))
                    continue
            if how:
                return
            self.task.sleep(.3)
            watch(self.state())

    def _moved(self, region, mark, spot, scale):
        """这一条现在猜在哪：离刚才说的地方远了，返回新的那处；没变、不在了是 None。"""
        from src.kibo.snap import where
        one = next((one for one in (*self.marks.likely(region), *self.marks.marks(region)) if one["id"] == mark["id"]), None)
        at = None if one is None else tuple(where(one["x"], one["y"], one.get("snap")))
        return at if at is not None and dist(at, spot) * scale > MOVED_M else None

    def seen_since(self, region, since, mark=None):
        """从 since 起看清到什么份上：UP_CLOSE、BY_MARKER，没看清是 0。看准的可能另成了一条标记，只认拐过来以后才有的，旁边早就看准的那颗星不算。"""
        ours = [one for one in self.marks.marks(region) if one["last"] >= since]
        if any(max(one.get("precise_hits", 0), one.get("measured", 0)) >= 2 and (mark is not None and one["id"] == mark["id"] or one.get("first", 0) >= since) for one in ours):
            return UP_CLOSE
        return BY_MARKER if any(one.get("spotted", 0) >= since for one in ours) else 0

    def back(self, nav, route, visit):
        """飞回航线上断开的那一处，再接着往下一个点飞。直接飞去下一个点的话，中间那一截就没扫到。接不上返回假，和被困一样传送过去。"""
        from src.tasks.KiboRouteTask import KiboRouteTask
        task = self.task
        if (by := self._join(route)) is LOST:
            return False

        def watch(sample):
            self.halt = self.halt or bool(visit(sample))
            return self.halt
        task.glancing = True
        try:
            return KiboRouteTask._back_on_route(task, nav, route, watch, by=by)
        finally:
            task.glancing = False

    def _join(self, route):
        """先飞回航线上的哪一点：断开处到下一个点这一截上，离现在最近、直着去得了的；本来就在旁边的是 None。
        范围大时半路改飞过别处的，照直回去、绕一下回去都要穿过不许飞的地方，是 LOST。"""
        from src.kibo import goto
        _, _, start, scale = self.due
        fix, goal = self.state(), (route.waypoints[0].x, route.waypoints[0].y)
        if not fix.located or fix.region != route.region:
            return None if wide() else start            # 范围大时去的那条不一定是直的，认不出人在哪就不照直飞：外面会等定位、查过再去下一个点
        here = fix.x, fix.y
        foot = closest(here, start, goal)
        if dist(here, foot) * scale <= BACK_M:
            return None
        _, allowed, grounds, _ = self._map(route.region, scale)
        if allowed(here, foot) and not goto._crossed(grounds, scale, here, foot):
            return foot
        if not wide():
            return start
        way = self._way(route.region, here, start, scale)          # 去的时候拐过弯的，照直回去过不来
        return LOST if way is None else start if len(way) == 1 else way


def wide():
    """扫描范围比 100 米大。"""
    return scan_range.metres() > 100


def detour(here, spot, points, scale):
    """拐过去看一眼要多花几秒：(现在就拐, 接着飞、到最省的那一处再拐)。points 是这一段后面的航点。半路拐的还要飞回来；飞到头以后反正要传送走，不用回来。"""
    def cost(at, back):
        out = max(0., dist(at, spot) * scale - STAND_M)
        return out * (2 if back else 1) / FLY_MPS + TURN_S
    line = [here, *((point.x, point.y) for point in points)]
    if len(line) == 1:
        return cost(here, False), cost(here, False)
    best = cost(line[-1], False)
    for a, b in zip(line, line[1:]):
        best = min(best, cost(closest(spot, a, b), True))
    return cost(here, True), best


def plain(route):
    """拐出去的这几点上没有录过的升降，按真实地形飞。"""
    from dataclasses import replace
    return replace(route, actions=[], heights=[], replay=True, horizon=None)


def night():
    now = datetime.fromtimestamp(_wall(), BEIJING)
    return NIGHT[0] <= (now.hour, now.minute) < NIGHT[1]


def short_of(here, spot, scale):
    """朝它飞，停在离它 STAND_M 米的地方；已经这么近的就在原地看。"""
    share = min(1., STAND_M / scale / max(dist(here, spot), 1e-9))
    return spot[0] + (here[0] - spot[0]) * share, spot[1] + (here[1] - spot[1]) * share


def closest(p, a, b):
    """线段 a 到 b 上离 p 最近的一点。"""
    way = dist(a, b) ** 2
    t = max(0., min(1., ((p[0] - a[0]) * (b[0] - a[0]) + (p[1] - a[1]) * (b[1] - a[1])) / way)) if way else 0.
    return a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])


def nearest(spot, here, points, scale):
    """照航线接着飞 AHEAD_M 米，离它最近的时候还有几米。"""
    best, left, at = math.inf, AHEAD_M / scale, here
    for point in points:
        to = point.x, point.y
        way = dist(at, to)
        if way > left:
            to = at[0] + (to[0] - at[0]) * left / way, at[1] + (to[1] - at[1]) * left / way
        best = min(best, dist(spot, closest(spot, at, to)))
        left, at = left - way, to
        if left <= 0:
            break
    return best * scale
