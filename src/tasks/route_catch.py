"""跑整张图的路上碰到特殊奇波：断开去抓，办完接着跑；用户点过名的一张不投，只提醒。约定见 docs/spec/route-catch.md。

这里不导入输入库，也不直接叫输入助手：飞、落、上下坐骑、跑开走群落循环的端口（hunt_hands.HuntPort），投卡走 capture_hands。没有任何攻击键。
看不清、分不清、出了错，一律不投，记下来留给用户，接着跑图。只有要登录、付费画面、用户叫停才往外抛，抛之前先把手上这一只记完。
"""
from __future__ import annotations

import logging
import math
import re
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from math import dist
from pathlib import Path
from types import SimpleNamespace

from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import capture_plan, catch_skips, goto, hunt_loop, hunt_plan, mimics, screen_marker
from src.kibo.battle import play
from src.kibo.catch_skips import SAYS, Catch
from src.kibo.channel import work
from src.kibo.channel.pages import recognise
from src.kibo.channel.scenes import WORLD
from src.kibo.game_launcher import LaunchPaused
from src.kibo.records import BEIJING
from src.kibo.route import VIEW_LAG_S, Waypoint, angle_diff, bearing
from src.kibo.run_summary import BackfillEnd
from src.kibo.species_index import SPECIES
from src.kibo.spot_approach import press_seconds
from src.tasks import capture_hands, goto_hands, hunt_hands
from src.tasks.hunt_hands import CLOSE_M, ENOUGH, KIBO_OUT, LATE_S, PAUSED, TOWN, TROUBLE, _paused

logger = logging.getLogger(__name__)
GO = "记录并去抓"           # 「发现后」里的这一项
LAND = 12., 20.             # 落点离它多远。21 米以外看不清它旁边挨没挨着别的，不投
ROUNDS, MOST_S, SEE_S, FLY_S = 2, 240., 25., 120.      # 站着的最多来几回，骑着动过手的少一回；过了这么久不再开新的一回（原来是 420 秒：四只都没成要多花 16 分钟）；落下来以后最多等它露面多久；一程最多飞多久
NEAR_M, AGAIN_M = 150., 400.                # 这么近看准的才算眼前这只，和跑图记特殊奇波时一样；排着队的离这么近才在路线上断开
FRESH_S = 2.                # 标记这么久以内又看到过，才算它还在
WAYS = capture_hands.Ways(ride=True, far=True)        # 这一条路自己用的做法，2026-12-27 实机四只四中的那一套（悬在半空投、瞄准就投、没成马上补、边存边认）。只给跑图路上去抓的用，catch_skips.READY 关着就走不到这里；别处照旧看 capture_hands.WAYS
ABOVE = 12., 16.            # 骑着投：看不出中间挡没挡着的（没有碰撞体），停在离它这么远的平地上空，比那里高 PERCH_UP 米。原来是 5 到 9 米：太近，看下去太陡，名牌被成功率盖住
PERCH_UP = 4.
HANGS, PERCHES = 2, 3       # 骑着投最多来几回，一回换一个方向；一个站位停不住，最多换几个
ALOFT_S = 120.              # 一只身上一共悬着瞄这么久以后，不再骑着开新的一回：悬着耗不耗坐骑的力气还没量过
SIDE_DEG = 75.              # 换方向至少差这么多度
RISE_M, HOP_M = 6., 45.     # 换站位先升高这么多再挪；这么近的直接挪过去，不用再起一程
FALL_MPS = 9.4              # 按着升降每秒走几米：吊挂的量到 8 到 9.35，往快里算
PUT_M = 2.                  # 换站位：新挑的离刚才那处不到这么远，等于没换
DEEP_M = 18.                # 它站在城边的：从停的地方（城外）往里，最多挪这么远。城区边上留了 40 米，再往里才是房子
RESTANDS = 2                # 它凑到脚底下又没地方退、比它高太多：换个站位再来几次，不算一回
LOST_IT = "认不出自己在哪"      # hunt_hands 落地时也这样说
NEARER = 2                  # 量出来它离得还远，照画面上的方向和米数再飞近几回
FAR_M = 18., 25.            # 骑着的、站着的，离它比这还远就是没走到跟前，再飞近一次，不算一回
QUIET_M, QUIET_FAR_M = (40., 25.), 70.      # 没看清自己的奇波收没收好：找一块离别的奇波都这么远的平地下来看一眼，头一个数没有就用后一个，最多飞这么远去找
FELT_M = 2.5                             # 按到底、没看到「落地」的，高度当差这么多：坐骑离坡面有一两米，坡上十米内也高低不平
ROAMED_M = 3.               # 只对到那一群正中、最后一眼离正中这么远以上的，它多半站在别的站位上：照最后一眼的地方去
KEEPS = 25., 18., 12., 0.   # 落下去站着投：落点离旁边那些尽量远，从远的问起
FLOAT_M = 8.                # 画面上浮标写的米数和它该有多远差这么多以内，就是它：它自己会走动，标的地方也有几米误差
TIRED = 3                   # 连着这么多只没走成，这一趟后面的只提醒
HIGH_M = 8.             # 它脚下离地面比这还高的，落在下面够不着，只骑着从旁边投：两张图 2209 处里有 96 处，会飞的居多
SPARE_M = 10.               # 首领领地外面多留这么多：投卡前还要走几步
BOSS_M, ITS_BOSS = 2., "它是首领，要先打掉血才能抓，软件先不动手。"          # 对准的刷新点离地图上那个首领这么近，就是首领自己：24 只能传送的都正好重合，旁边的普通奇波最近的也隔 10 米
STRAY, RUN_MPS = .75, 6.    # 星结界面里走出几米是估的：离领地边还有多远，只用这么多成；跑开的时候每秒最多几米
TRIES = 3                   # 停在星结界面里等他弄的时候，助手接上了、他点了继续，软件再自己退，最多这么多回
WAIT_S = 600.               # 停在星结界面里等用户弄好，最多等这么久
NIGHT = (3, 55), (4, 10)    # 这一阵不去：凌晨 4 点换一批，还会弹月卡、奖励
LONG = "飞了太久还没到"
ERRAND = "那时候在去捡东西的路上，只记下来，没有去抓。"          # Catcher.busy 写的
HIS_MIMIC = "它是每日宝箱里开出来的宝箱怪，留给你自己抓。"
NOT_LISTED = "开始的时候，用卡的清单上没写宝箱怪，所以这一趟只记不抓，留给你。下一趟开始算。"
AIMING = "正在用星结卡抓"     # task.catching 写着它的时候，正瞄着，或者卡还在飞：收回同意的不从外面硬停（p_set._end），由 _not_now 自己收手，看完那一张


class Spotted(Exception):
    """路上看准了一只要去抓的，当场断开。只在 KiboRouteTask._walk 里接，所以不能是 RuntimeError 那几种：那些会被当成这一段飞坏了。"""


def not_agreed(task, ticket):
    """不管哪张图，这一趟为什么抓不了，能抓是空串。只看，不用掉凭证。还没起飞就问得出来：开跑前核对游戏设置要先知道。"""
    if not ticket:
        return "没有在软件里看过用卡的清单、点过同意。"
    try:
        capture_plan.peek(ticket)
    except capture_plan.Refused as refusal:
        return str(refusal)
    return ""


def why_not(task, nav, region, ticket):
    """这一趟在这张图上为什么抓不了，能抓是空串。"""
    from src.tasks.KiboRouteTask import KiboRouteTask
    return not_agreed(task, ticket) or ("" if KiboRouteTask._exact_ready(nav, region) else "没有贴着地面飞，或者没有这张图的地形资料，不敢落地。")


def _wall():
    """现在几点。凌晨那一阵、那里封到几时都照它算。"""
    return time.time()


class Record(hunt_hands.Record):
    """去抓的记录，和打群落的分开放：catch.md 给人看，catch.jsonl 找毛病用。"""
    stem = "catch"


class _Loop:
    """端口里那几步要问的「流程」。这里没有流程，只替它记下为什么再也飞不了。"""
    held, at, phase = False, (1, 1), ""

    def __init__(self):
        self.quit = ""

    def stop(self, why=""):
        self.quit = self.quit or why

    call_off = stop


class RoutePort(hunt_hands.HuntPort):
    """群落循环的端口，只留飞、落、收奇波、回大世界、跑开这几样。一张图一个，开跑前造好：站位、领地都在这时候读，飞着的时候不读盘。"""
    ring, dens = LAND, False                        # 洞里的照旧不去抓，留给用户

    def __init__(self, task, nav, state, fly, region, *, record, hands=None, wings=None, senses=None, marks=None, clock=time.perf_counter):
        from src.kibo import snap, susu, teleport
        data = self._bare(task, nav, state, fly, region, "去抓路上的特殊奇波", record=record, hands=hands, wings=wings, senses=senses, marks=marks, clock=clock)
        book = hunt_plan.load(region)
        self.spots = hunt_plan.with_stands(book.spots, snap.table_for(region), data) if book else ()
        crowd = tuple(at for spot in self.spots for at in spot.stands or ((spot.x, spot.z, None),))
        ports = tuple(data.world(*at) for at in teleport.transfers(susu.load(), region))
        self.land = replace(self.land, crowd=crowd, ports=ports)

    def _bare(self, task, nav, state, fly, region, title, *, record, hands, wings, senses, marks, clock):
        """不去什么地方也用得上的那几样：手、眼睛、地形、首领的领地。返回地形。捡东西被缠上的时候也用这一份（clear_hands）。"""
        from src.kibo.kibo_marks import KiboMarks
        self.task, self.nav, self.state, self.fly, self.record, self.clock, self.told = task, nav, state, fly, record, clock, lambda: False
        self.hands, self.senses, self.marks = hands or hunt_hands.RouteHands(task, record), senses or hunt_hands.Senses(), marks or KiboMarks.shared()
        if hands is None:
            self.hands.errand.title = title
        self.wings = wings or self._wings
        self.zero, self.quick, self.fight, self.aim, self.said, self.passed = time.time() - clock(), None, None, None, [], []
        self.off_at = self.blow_at = -math.inf
        self.hung, self.spot = False, None          # 正骑着停在它旁边半空；上回停的站位 (横, 竖, 人在多高)
        self.look = self.hung_at = None             # 动手的时候飞行那边以为镜头朝哪边（度），悬在哪（世界米）；认不出是 None
        self.levels = {}                            # 路上亲眼看到过几级的，照它认这张图现在第几档
        self.flew, self.way = False, None           # 这一只离开过原来的地方没有；这一程怎么飞
        ground, self.grounds = nav.exact_source(region), goto._grounds(region)          # grounds：首领的领地，(底图上在哪, 半径几米)
        self.data = data = ground.data
        self.land = hunt_hands.Land(data, hunt_hands.no_landing(task, region, data, SPARE_M), ground=ground)
        self.plan, self.loop = SimpleNamespace(region=region, pace=hunt_plan.Pace(), spots=(), others=()), _Loop()
        return data

    def _new(self):
        return []                                   # 路上又冒出来的由 Catcher 排队，不在半路掉头

    @contextmanager
    def _watching(self):
        """飞着的时候每一拍看两样：用户按了暂停没有、飞太久没有。"""
        base, cut, until, waited = self.nav.observe, [], self.clock() + FLY_S, self.rested()

        def observe(*args, **kwargs):
            self.task._stall.beat()
            if why := PAUSED if _paused(self.task) else LONG if self.clock() - (self.rested() - waited) > until else "":          # 他切走、停着等他的时间不算在飞
                cut[:] = [why]
                raise RuntimeError(why)
            return base(*args, **kwargs)
        self.nav.observe = observe
        try:
            yield cut
        finally:
            self.nav.observe = base

    def _home(self, mark):
        """标记写着它住在哪：世界米，再加脚下多高，不知道是 None。"""
        from src.kibo import snap
        got, box = mark.get("snap") or {}, mimics.chest(mark)
        feet = got["stand"][2] if got.get("stand") else got.get("ground") if got.get("id") else box.height if box else None          # 开出来的宝箱怪守在宝箱那里，箱底多高是准的：窄石头、台子不在地形里
        return (*self.data.world(*snap.where(mark["x"], mark["y"], got)), feet)

    def place(self, mark):
        """去哪里找它：世界米，再加脚下多高，不知道是 None。看得出站在哪一处的就是那里。只对到那一群正中的，奇波加载出来以前图标都停在正中，
        最后一眼已经离开正中的，照最后一眼：2026-12-27 实机，它站在离正中 13 米的另一处，照正中落下去，离它 32、34 米。"""
        from src.kibo import snap
        got, home = mark.get("snap") or {}, self._home(mark)
        if not got.get("id") or got.get("stand"):
            return home
        last = self.data.world(*snap.where(mark["x"], mark["y"]))
        if dist(last, home[:2]) < ROAMED_M:
            return home
        near = min((at for spot in self.spots for at in spot.stands), key=lambda at: dist(at[:2], last), default=None)
        return (*last, near[2]) if near is not None and dist(near[:2], last) <= hunt_plan.OWN_M else self.stand(last, self.aloft(mark))

    def aloft(self, mark):
        """登记的地方比地面高几米；高不过 HIGH_M、不知道多高的是 0。"""
        x, z, feet = self._home(mark)
        ground = None if feet is None else self.data.surface.at(x, z)
        high = 0. if ground is None else feet - float(ground)
        return high if high > HIGH_M else 0.

    def stand(self, at, high=0.):
        """它挪到了这里：(横, 竖, 脚下多高)。平常照地面算，是 None；飞着的（aloft）还当它离地那么高。"""
        ground = self.data.surface.at(*at[:2]) if high else None
        return (*at[:2], None if ground is None else float(ground) + high)

    def too_high(self, mark):
        """它飘在半空，或者站在地形数据里没有的高处：落在底下只能抬头看，瞄也瞄不着。返回为什么不落，够得着、不知道多高的是空串。
        2026-12-24 实机：弗利斯的摩空球离地 31 米，飞过去落在正下方，瞄了七十秒一眼都没看到。"""
        high = self.aloft(mark)
        return f"它在离地约 {high:.0f} 米高的地方，落在下面够不着。" if high else ""

    def no_ground(self, mark):
        """为什么不能落到它旁边、只能骑着投：它在半空，或者站在城区边上。能落的是空串。岩壁、村落、单独的房子旁边不算：那里只留了二十来米，以前卡死过。
        2026-12-27 实机：离地 11 米的那只、弗利斯城边的那只，都说不去；首席停在旁边十来米的半空，一张就中。"""
        why = self.land.shut(*self.place(mark)[:2])
        return why if why == TOWN else self.too_high(mark)

    def _group(self, place):
        """它在哪一群旁边，附近没有登记过的是 None。"""
        near = min(self.spots, key=lambda spot: dist(spot.where, place[:2]), default=None)
        return near if near is not None and dist(near.where, place[:2]) <= capture_hands.ABOUT_M else None

    def around(self, place):
        """那一群有哪几种。附近没有登记过的是空的。"""
        near = self._group(place)
        return [code for code, _ in near.members] if near else []

    def tier(self):
        """这张图现在是第几档，不知道是 0。这一趟亲眼看到过几级的先信；没有就照上次在大地图上看到的，他后来可能自己调过，所以只拿来挑头一张卡，名牌认出来就照名牌。"""
        saved = work.saved_tiers().get(hunt_plan.MAPS.get(self.plan.region), {}).get("level", 0)
        return self.levels.get("tier") or saved

    def expects(self, place):
        """资料说那里住着哪几种、几级：(编号, 等级)。查不到、不知道第几档的是 None。"""
        near, tier = self._group(place), self.tier()
        level = near.level(tier) if near and tier else None
        return ([code for code, _ in near.members], level) if level else None

    def learn(self, place, level):
        """看清它几级了：那一群在第几档正好是这个等级，这张图现在就是第几档。"""
        near = self._group(place)
        gaps = sorted((abs(there - level), tier) for tier, there in near.levels) if near and level else []
        if gaps and gaps[0][0] <= 3 and (len(gaps) == 1 or gaps[1][0] > gaps[0][0] + 2):
            self.levels["tier"] = gaps[0][1]

    def _others(self, place):
        """旁边那些站在哪，它自己住的那个站位不算。"""
        return [at for at in self.land.crowd if dist(at[:2], place[:2]) > hunt_plan.OWN_M]

    def _within_reach(self, stands, ring, **more):
        """离它 ring 那么远、停得下来的一处，没有是 None。先找走得到它跟前的；中间有坎、有水走不过去的也行，卡投得到二十六米。
        2026-12-27 实机：弗利斯群落770、821 旁边有平地，只因为走不到跟前，两只特殊奇波都说「没有能落脚的平地」，没去抓。"""
        for walk in (True, False):
            spot, _ = hunt_plan.landing(self.data, stands, shut=self.land.shut, near=ring[0], far=ring[1], walk=walk, **more)
            if spot is not None:
                return spot
        return None

    def stowed(self):
        """亲眼看到过自己的奇波收好了，那以后没有停下来等过他，也没有哪次召坐骑时没看清。"""
        return vars(self.task).get("_kibo_stowed") is True

    def _stops(self):
        """他按过几回暂停。停了又接着的，中间没有人看着也认得出：他可能自己把奇波召出来了。切走的不用数，等他的那一头自己会把记录划掉。"""
        from src.tasks.clear_hands import pauses        # 它要用这里的端口，放在开头会互相等
        return pauses(self.task)[:2]

    def beside(self, place):
        """飞到它旁边落下来，自己的奇波收好。到了是空串，没到说为什么。
        自己的奇波骑上去以后就看不见，一下坐骑又冒出来，离得近就冲上去打：飞着的时候不知道收没收好的，不落到它跟前去，先找清静的地方看清。"""
        self.hung = False
        here = self._here()
        if here is None or dist(here, place[:2]) > CLOSE_M:
            for last in (False, True):
                if not self.stowed() and not self._afoot() and (why := self.stow(place)):
                    return why
                stops, why = self._stops(), self._go_beside(place)
                if why or self._stops() != stops:
                    return why or PAUSED
                if self.stowed():                   # 路上重新召过坐骑、等过他的，从头再看
                    break
                if last:
                    return KIBO_OUT
            self.task.catching = "正在落到它旁边"
            if why := self._land(self.goal, ((*place[:2], place[2] if len(place) > 2 else None),)):
                return why
        self._renew()                               # 飞的那一程自己等过他了
        self.task._kibo_stowed = self._kibo_in()
        return "" if self.task._kibo_stowed else KIBO_OUT

    def _go_beside(self, place):
        """飞到它旁边的落点上空，落点记在 goal。到了是空串。"""
        stands = (*place[:2], place[2] if len(place) > 2 else None),
        others = self._others(place)                # 落在它们中间，一群会围上来打，打起来头上不写名字，就不敢投（2026-12-27 实机）
        spot = next((spot for keep in KEEPS if (spot := self._within_reach(stands, LAND, others=others, keep=keep)) is not None), None)
        if spot is None:
            return "它旁边没有能落脚的平地"
        if why := self._plan_way(spot):
            return why
        self.flew = True
        self.goal, why = spot, self._fly(spot, "特殊奇波旁边")
        return why if why in ("", PAUSED, LONG) else self.loop.quit or goto_hands._plain(why)

    def _where(self, riding):
        """人在哪。认不出的多等几眼：定位有一张没认出来就清空，等下一张就有了，别为一眼把它丢下。三秒还没有，或者他按了暂停，是 None。"""
        for _ in range(10):
            here = self._at() if riding else self._here()
            if here is not None or _paused(self.task):
                return here
            self.task._stall.beat()
            self.task.sleep(.3)
        return None

    def _quiet(self, here, place):
        """离人最近的一块清静平地：旁边没有它们，也不在首领的圈里。没有是 None。"""
        return next((spot for keep in QUIET_M if (spot := hunt_plan.landing(
            self.data, ((*here, None),), shut=self.land.shut, others=[*self.land.crowd, place], near=1., far=QUIET_FAR_M, walk=False, keep=keep)[0])), None)

    def _feel(self, place):
        """自己有多高说不准了（飞了一阵没碰过地）：停不到半空，落到它跟前又会把那一群惹过来。先在旁边清静的平地上踩一下地，不下坐骑，高度就又准了。踩成了是空串，不然说为什么。
        2026-12-30 实机：高度差着 12 米，三个站位都没停住，落到一群穿甲蜥跟前，还没瞄就挨了打。"""
        self.hung, here = False, self._where(True)
        spot = here and self._quiet(here, place)
        if not spot:
            return "附近没有清静的平地可以踩一下" if here else PAUSED if _paused(self.task) else LOST_IT
        self.flew = True
        if why := self._plan_way(spot) or self._fly(spot, "旁边的空地"):
            return why if why in (PAUSED, LONG) else self.loop.quit or goto_hands._plain(why)
        task, wings = self.task, self.wings()
        task._in_navigation, task._exact_region = True, self.plan.region
        try:
            if not (landed := self._over(wings, spot)):
                self._lower(wings, landed is None)
            book = self.nav._exact_book()
            if (book.sigma or 0.) > hunt_hands.UNSURE_M:          # 误差三倍都按进去了，画面上却没说落地：贴着坡往下滑的就是这样（12-31 弗利斯，滑了五秒，误差还是 12 米）。人就在地面上，照脚下的地定
                at = self._where(True)
                if at is None or (base := self.data.surface.at(*at)) is None:
                    return "踩了一下，没踩准"
                book.anchor(base, sigma=FELT_M)
            return ""
        except work.Halted as halt:
            return str(halt)
        finally:
            task._in_navigation, task._exact_region = False, None

    def stow(self, place):
        """没亲眼看到过自己的奇波收好了：找一块清静的平地下来看一眼、收好。上坐骑的时候还会再看一次。看清收好了是空串，不然说为什么。"""
        self.hung = False
        if not self._afoot():
            here = self._where(True)
            spot = here and self._quiet(here, place)
            if not spot:
                return "附近没有清静的平地，没法下来看自己的奇波收好了没有" if here else PAUSED if _paused(self.task) else LOST_IT
            self.flew = True
            if why := self._plan_way(spot) or self._fly(spot, "旁边的空地"):
                return why if why in (PAUSED, LONG) else self.loop.quit or goto_hands._plain(why)
            if why := self._land(spot):
                return why
            self._renew()
        self.task._kibo_stowed = self._kibo_in()
        return "" if self.task._kibo_stowed else KIBO_OUT

    ROOF = False                                    # 上面有树冠、石头盖着的站位要不要

    def perches(self, place, sides=()):
        """骑着停在哪几处投得到它：[(横, 竖, 人在多高)]，好的排前面。sides 是试过的几个方向（从它那里看过去几度），差不多的不再给。
        看不出中间挡没挡着的，用老办法挑一处平地，停在它上空。"""
        feet = place[2] if len(place) > 2 else None
        spots = hunt_plan.perches(self.data, (*place[:2], feet), shut=self.land.shut, others=self._others(place), wide=self.land.shut(*place[:2]) == TOWN, roof=self.ROOF)
        if spots is None:
            at = self._within_reach(((*place[:2], feet),), ABOVE, others=self._others(place))
            spots = [(*at, max(self.data.surface.at(*at), -math.inf if feet is None else feet) + PERCH_UP)] if at else []
        return [spot for spot in spots if all(abs(angle_diff(self._side(place, spot), side)) >= SIDE_DEG for side in sides)]

    @staticmethod
    def _side(place, spot):
        """从它那里看过去，站位在哪边（度）。"""
        return math.degrees(math.atan2(spot[0] - place[0], spot[1] - place[1]))

    def above(self, place, sides=None):
        """骑着飞到它旁边，平着离它十几米、比它高三到六米的地方停住，不落下去（capture_hands.Ways.ride）。停好了是空串，没停好说为什么，外面照旧落地。
        sides 是这一只试过的几个方向，这一回的接在后面。一处停不住换下一处。
        骑着的时候画面上不写自己的奇波收没收好，它会自己冲上去打：没亲眼看到收好了的，先找清静的地方下来看一眼。
        飞的这一程里又召过坐骑、等过他的，那一眼就不算数了：停好以后再问一次，不是真的就再下去看。"""
        sides, was, self.hung = [] if sides is None else sides, self.hung, False
        if not self.stowed():
            was = False
            if why := self.stow(place):
                return why
        why, felt = "它周围没有看得见它、又停得住的地方", False
        for spot in self.perches(place, sides)[:PERCHES]:
            why = self._hover(spot, was)
            if why == hunt_hands.UNSURE_Z and not felt:             # 到了跟前才问说不说得准：动身时还准的，飞这一程也会攒大；要先传送的，一传送就准了，不白绕一趟
                felt, was, stops = True, False, self._stops()
                why = self._feel(place) or (PAUSED if self._stops() != stops else "")          # 踩地的时候他停过又接着：奇波可能给召出来了，从头再来，会重看一眼
                self.record.row(feel=why or "踩过地了", doubt=round(self.nav._exact_book().sigma or 0., 1))
                if why in (PAUSED, LONG, LOST_IT) or work.AWAY in why or self.loop.quit:
                    return why
                why = why and hunt_hands.UNSURE_Z or self._hover(spot)
            if not why and not self.stowed():
                why = self.stow(place) or self._hover(spot)
                if not why and not self.stowed():
                    why = KIBO_OUT
                if why:
                    return why
            if not why:
                sides.append(self._side(place, spot))
                self.record.row(hang=[round(dist(spot[:2], place[:2]), 1), round(spot[2] - (place[2] if len(place) > 2 and place[2] is not None else self.data.surface.at(*place[:2]) or 0.), 1), round(sides[-1])],
                                doubt=round(self.nav._exact_book().sigma or 0., 1))         # 平着几米、比它高几米、在它哪边；高度说不准几米。实机要对着画面看
                self._renew()
                self.hung, self.spot = True, spot
                return ""
            if why in (PAUSED, LONG) or work.AWAY in why or self.loop.quit:
                break
            self.record.row(perch=why)
            was = False
        return why

    def _hover(self, spot, near=False):
        """停到这个站位上。near 是正停在旁边不远的半空：先升高，再直接挪过去。停好了是空串。中间他停过又接着的，说 PAUSED，外面从头再来。"""
        stops = self._stops()
        return self._hang(spot, near) or (PAUSED if self._stops() != stops else "")

    def _hang(self, spot, near):
        if why := self._plan_way(spot[:2]):
            return why
        self.flew, here = True, self._at()
        hop = near and here is not None and dist(here, spot[:2]) <= HOP_M and self.way[1] and len(self.way[0]) == 1 and not vars(self.task).get("_backfill_relocate")
        if not hop and (why := self._fly(spot[:2], "特殊奇波旁边")):
            return why if why in (PAUSED, LONG) else self.loop.quit or goto_hands._plain(why)
        task, wings = self.task, self.wings()
        task._in_navigation, task._exact_region = True, self.plan.region
        try:
            if hop:
                if vars(task).get("_camera_leveled") is False:         # 瞄过的，镜头还低着头：压着镜头往前是往下扎，高度账也不记
                    wings.level()
                self._rise(wings, here, spot)
            return "停不住，碰到东西了" if self._over(wings, spot[:2], hold=spot[2]) else ""
        except work.Halted as halt:
            return str(halt)
        finally:
            task._in_navigation, task._exact_region = False, None

    def _rise(self, wings, here, spot):
        """先升高再挪：离开它们远一点，也高过路上的坡。"""
        self._go_on()
        steps, z = max(2, round(dist(here, spot[:2]))), wings.height()
        way = [self.data.surface.at(*(a + (b - a) * n / steps for a, b in zip(here, spot))) for n in range(steps + 1)]
        top = max((ground for ground in way if ground is not None), default=-math.inf)
        wings.lift(1, wings.seconds(1, max(RISE_M, top + 5. - z if z is not None else 0.)))

    def aimed(self, turned, sway=0.):
        """悬着瞄过了，镜头一共往右转了 turned 度、还低着头，在里面平着挪过、高低可能差了 sway 米（记进高度的误差里，后面不贴着地飞）。瞄准的快手直接转镜头，飞行那边都不知道，照旧的朝向按前进，走的是镜头那边，也就是朝它飞过去。
        朝向当场补上；镜头等到真要往前按的时候再放平（和 _EggHands.look_down 一样记着）。"""
        way = self.nav.direction
        way.turn(turned)
        if sway > .5:
            self.nav._exact_book().disturb(sway)
        if way.yaw is None and self.look is not None:           # 飞行那边还没有航迹，刚才照的是小地图箭头：转镜头箭头不跟着动
            way.yaw = (self.look + turned) % 360
        self.task._look_px, self.task._camera_leveled = None, False

    def steady(self):
        """骑着投完，人还停在原来那里，高度也还信得过：能直接接着飞，不用先传送。"""
        here = self.state()
        return bool(self.hung and here.located and here.mounted is True and self.wings().height() is not None and (self.nav._exact_book().sigma or 0.) <= hunt_hands.UNSURE_M)

    def _way(self, _place):
        way, direct = self.way
        return way if len(way) > 1 else way[0], direct              # 一串点的要一口气飞完，中间那个是拐弯的

    def _plan_way(self, spot):
        """定好这一程怎么飞。正经航线是绕开首领的，断开以后这条直线没人管，贴着地飞又不会为首领爬高：
        直线要从谁的领地里穿过的，先拐一下，拐不开的先传送。都绕不开返回为什么不去。"""
        from src.kibo.planner import flight_edge_check
        from src.tasks.KiboRouteTask import _select_transfer
        task, region, at, direct = self.task, self.plan.region, self.data.pixel(*spot), self._direct(spot)
        points = lambda *way: [Waypoint(*p, mount=True) for p in way]
        self.way = points(at), direct
        if not self.grounds:
            return ""
        scale, allowed, goal = self.data.scale, flight_edge_check(region, self.data.scale, rocks=False), goto.Goal(region, *at, "")
        crosses = lambda start: bool(goto._crossed(self.grounds, scale, start, at))

        def door(p):
            """到时候真会选的那个传送点。"""
            point, _ = _select_transfer(task, region, Waypoint(*p), scale, allowed=allowed)
            return point and (point.x, point.y)
        sure = not (vars(task).get("_backfill_relocate") or vars(task).get("_transfer_pending")) and (self.state().mounted is not None or self._afoot())
        here = self._at() if sure else None
        here = here and self.data.pixel(*here)
        ways = (True, lambda: here), (False, lambda: door(at))
        for straight, start in ways if direct else ways[::-1]:
            if (start := start()) is None:
                continue
            if not crosses(start):
                self.way = points(at), straight
            elif turn := goto.around(goal, here if straight else None, (lambda p: None) if straight else door, allowed):
                self.way = points(turn[0], at), straight
            else:
                continue
            if not straight and (here is None or crosses(here)):
                task._backfill_relocate = True      # 说死先传送：不然那边看人离得近，又改成照直飞，正好从首领头顶过
            return ""
        return "去它那里只能从首领的地盘里穿过去，绕不开"

    def edge(self, here):
        """离最近的首领领地边还有几米，已经在里面的是负的；这张图上没有首领是无穷远。"""
        at = self.data.pixel(*here)
        return min((dist(at, boss) * self.data.scale - far for boss, far in self.grounds), default=math.inf)

    def room(self, at):
        """(从脚下最多走开几米, 不能抓的话是为什么)。它自己会走动，起飞前问的是老位置，所以动手之前拿它现在的位置再问一遍；
        星结界面里没有小地图，走进了首领的圈自己也不知道，所以先量好离领地边还有多远。"""
        if (why := self.land.shut(*at)) and not (self.hung and why == TOWN):            # 停在外面投的，它站在城边也行
            return 0., f"它挪了地方：{why}"
        if (here := self._where(self.hung)) is None:
            return 0., PAUSED if _paused(self.task) else f"{LOST_IT}，不敢往前走。"
        most = min(capture_hands.ROAM_M, STRAY * self.edge(here))
        near = most == capture_hands.ROAM_M or dist(here, at) - capture_hands.NEAR_M <= most
        return most, "" if near else "它在首领的地盘边上，再走近会把首领惹过来，没有抓。"

    def facing(self, at):
        """它在镜头右边几度，照地图算；认不出人在哪、朝哪边的是 None。刚下坐骑，镜头在身子背后，和小地图箭头一个方向。"""
        self.look = self.hung_at = None             # 中途出错的，不留着上一回的
        fix, here = self.state(), self._at() if self.hung else self._here()
        self.hung_at = here
        self.look = look = self.wings().yaw() if self.hung else fix.heading         # 悬着的时候转镜头，身子不跟着转：信飞过来的航迹
        return None if here is None or look is None else angle_diff(bearing(*self.data.pixel(*here), *self.data.pixel(*at)), look)

    DEEP = DEEP_M                                   # 城区边上最多往里挪几米

    def _highs(self, sway):
        """人可能在多高，最低的、最高的都算；说不准的是空的。"""
        z = self.wings().height()
        return () if z is None or (self.nav._exact_book().sigma or 0.) > hunt_hands.UNSURE_M else {z - sway, z + sway}

    def glide(self, way, went, far, sway=0.):
        """悬着往前、往后平着挪得了几米（capture_hands.catch 的 glide）：往动手时镜头方向的右边 way 度，人照那时候的镜头方向已经往右、往前挪了 went 米，想挪 far 米，高低可能差 sway 米。
        星结界面里没有小地图，所以照挪了几米推算人在哪；一米一看，不碰地形、障碍，不进首领的圈和不许飞的地方，城区边上只许往里 DEEP_M。说不准自己在哪、多高，没有碰撞体的是 None。"""
        highs = self._highs(sway)
        if self.data.solids is None or self.look is None or self.hung_at is None or not highs:
            return None
        a, at = math.radians(self.look), self._moved_to(went)
        shut = lambda x, z: "" if (why := self.land.shut(x, z)) == TOWN and dist((x, z), self.hung_at) <= self.DEEP else why
        return min(hunt_plan.drift(self.data, (*at, high), a + math.radians(way), far, shut) for high in highs)

    def _moved_to(self, went):
        """照动手时的镜头方向往右、往前挪了 went 米以后，人在哪（世界米）。"""
        a, (right, ahead), (x, y) = math.radians(self.look), went, self.hung_at
        return x + right * math.cos(a) + ahead * math.sin(a), y - right * math.sin(a) + ahead * math.cos(a)

    def live(self, mark_id):
        """小地图上它的图标这几秒里在哪（世界米）：标记写的是它住的地方，它自己会走开。没看到是 None。"""
        from src.kibo import snap
        look = getattr(self.marks, "latest", None)
        at = look and look(mark_id)
        return self.data.world(*snap.where(*at)) if at else None

    def gap(self, at):
        """人离那里平着几米，认不出人在哪的是 None。"""
        here = self._at()
        return None if here is None else dist(here, at)

    def toward(self, away, high=0., below=None):
        """抓的那一段转过去量到的（Outcome.away：镜头从开始往右转了几度、几米）→ 它现在在哪（世界米，再加脚下多高），算不出来是 None。high：它飞着，离地这么高。
        below：量到它比我们低几米（Outcome.below），就照这个算：自己的高度推算差了几米，照它再停也还是对的。
        米数是斜着量的：照我们多高、那一头的地多高，挑一个对得上的平着的距离。"""
        self.task.sleep(1.)                         # 刚从星结界面里出来，小地图才画回来
        here, (turned, metres) = self._at(), away
        if here is None or self.look is None or not 0. < metres <= 90.:
            return None
        way, ours = math.radians(self.look + turned), self.wings().height() if self.hung else self.data.surface.at(*here)
        if below is not None and ours is not None:
            n = math.sqrt(max(0., metres ** 2 - below ** 2))
            at = here[0] + n * math.sin(way), here[1] + n * math.cos(way)
            ground = self.data.surface.at(*at)
            return None if ground is None else (*at, ours - below if ours - below > ground - 2. else ground + high)
        best = math.inf, None
        for n in range(4, round(metres) + 2):
            at = here[0] + n * math.sin(way), here[1] + n * math.cos(way)
            ground = self.data.surface.at(*at)
            if ground is not None:
                best = min(best, (abs(math.hypot(n, 0. if ours is None else ours - ground - high) - metres), (*at, ground + high)), key=lambda one: one[0])
        return best[1] if best[0] <= max(3., .15 * metres) else None

    def seen(self, mark_id, seconds=SEE_S, since=math.inf):
        """等定位线程又标到它，返回它现在在哪（世界米）。一直没有是 None。since 是这一程几时动身的（marks.clock）：那以后在近处看准过的就当它在，只看到个方向的不算。
        小地图上的图标一阵有一阵没有，中间能空二十多秒（20261225_090816），落地以后干等常常等不到，所以画面上的浮标也算：连着两眼米数都对得上。"""
        until, floats = self.clock() + seconds, 0
        while True:
            now, floated = self.marks.clock(), False
            for mark in self._today():
                if mark["id"] == mark_id:
                    if now - mark["last"] <= FRESH_S or mark["near"] > since:
                        return mark["x"], mark["z"]
                    floated = self._floats(mark)
                    if floated and floats:
                        self.record.row(floats=mark_id)
                        return mark["x"], mark["z"]
            floats = floated
            if self.clock() >= until or _paused(self.task):
                return None
            self.task._stall.beat()
            self.task.sleep(.3)

    def _floats(self, mark):
        """画面上有它的浮标：写的米数和它离这里多远对得上。十米以内游戏不画，看不到不算没有。
        20261225_121949：站在它旁边 11 米，小地图图标灭了一分多钟，浮标一直挂着，软件干等二十五秒就走了。"""
        if (here := self._at() if self.hung else self._here()) is None:
            return False
        try:
            frame = self.hands.picture()                # 要的是画面。look() 给的是认出来的字
            if frame is None or not self.hands.fresh:   # 画面没动，同一眼不能算两眼
                return False
            floating = screen_marker.look(frame)
        except LaunchPaused:
            raise
        except (work.Halted, *TROUBLE):
            return False
        gap = dist(here, (mark["x"], mark["z"]))
        return any(one.metres is not None and abs(one.metres - gap) <= FLOAT_M for one in floating)

    def _run_s(self):
        """跑开最多跑几秒。往哪边跑看不出来，所以离首领近的少跑一会儿。"""
        here = self._here()
        return min(25., max(0., self.edge(here)) / RUN_MPS) if here is not None else 25. if not self.grounds else 0.

    def run_off(self):
        """跑到没有人追，好上坐骑。只跑，不打。"""
        try:
            seconds = self._run_s()
            with self.hands.quick() as quick:
                return play.Play(quick, *play.careful(), minutes=1., lookout=self.senses.watch(self.told), reader=self.senses.reader()).retreat(seconds)
        except LaunchPaused:                        # 号被退出来了，也是 Halted
            raise
        except (work.Halted, *TROUBLE) as error:
            logger.info("没能跑开", exc_info=True)
            self.record.row(run_off=str(error))
            return False

    def in_world(self):
        """亲眼认一眼，人是不是在大世界里。一个键都不按。"""
        try:
            look = self.hands.look()
        except LaunchPaused:
            raise
        except (work.Halted, *TROUBLE):             # 又按了暂停，或者这一眼没看成
            return False
        return look is not None and recognise(look).scene in (*WORLD, "battle", "boss_battle")


class HerePort(RoutePort):
    """自己点「抓眼前这一只」的（capture_hands.errand）：站位、退路、资料上住着谁，都用跑图那一套。没有飞行那一套：人在哪、镜头朝哪边看小地图；
    人有多高原来不知道，等看着它量清低几米了，照它脚下的地算。只在悬着的时候挪，挪以前一米一米问过地形。没有地形的不造这个，照旧原地试。"""
    ROOF = True                                     # 不从天上降下来，从旁边挪过去：新芽那一片大蘑菇底下，上面空着的站位都在十八米外（2026-12-31，那只雷灵仔）
    DEEP = 0.                                       # 城里一步都不进：自己点的不知道离墙多远，进去了坐骑会被收走
    HEAD = 2.                                       # 名牌、标记在头顶上，比脚下高这么多：实际 0.8 到 3.5 米，取中间
    HIGH_M = 2.5                                    # 照它算出来的人有多高，可能差这么多：标记写整米，镜头放平差两度，它站的石头地形里没有
    VAGUE_M = 4.                                    # 只看到名牌、没有米数的：名牌十米以内才有，低几米照九米估，可能差这么多

    def __init__(self, hands, here, data, marks):
        from functools import partial
        from src.kibo import snap
        from src.tasks.KiboRouteTask import KiboRouteTask
        asked, region, book = SimpleNamespace(), here.region, hunt_plan.load(here.region)
        asked._boss_points = partial(KiboRouteTask._boss_points, asked)
        self.hands, self.data, self.marks, self.levels = hands, data, marks, {}
        self.plan = SimpleNamespace(region=region)
        self.spots = hunt_plan.with_stands(book.spots, snap.table_for(region), data) if book else ()
        self.land = SimpleNamespace(shut=hunt_hands.no_landing(asked, region, data, SPARE_M), crowd=tuple(at for spot in self.spots for at in spot.stands or ((spot.x, spot.z, None),)))
        self.look = self.hung_at = self.z = self.mark = None
        self.doubt = self.HIGH_M                    # 人有多高，这会儿可能差几米
        self.paired, self.sides = False, []         # 旁边另有一只特殊的；试过哪几个方向

    def _at(self):
        here = capture_hands._here()[1]
        return self.data.world(here.x, here.y) if here is not None and here.region == self.plan.region else None

    def _after(self, moved):
        """挪完以后的位置（MapState）：挪以前看的那一眼不算，不然当没动过，又多按一段。两秒多还没有新的是 None。"""
        for _ in range(6):
            here = capture_hands._here()[1]
            if here is not None and here.region == self.plan.region and (getattr(here, "fix_at", None) or math.inf) >= moved:
                return here
            self.hands.sleep(.4)
        return None

    def _view(self, turned):
        """转完镜头以后它朝哪边：转以前拍的那张还是老方向，不算（和 route.MotionDirection.glance 一样）。两秒左右还没有新的是 None。"""
        for _ in range(7):
            here = capture_hands._here()[1]
            if here is not None and getattr(here, "view", None) is not None and (getattr(here, "view_at", None) or math.inf) >= turned + VIEW_LAG_S:
                return here.view
            self.hands.sleep(.3)
        return None

    def _highs(self, sway, at=None):
        """人这会儿就好好地悬在 at（不给是动手时的地方）：头顶、脚下碰着东西的那几个高度，人不可能在那里，不算。"""
        off = self.doubt + sway
        every = [] if self.z is None else [self.z + share * off for share in (-1., -.5, 0., .5, 1.)]
        return {high for high in every if hunt_plan._hangs(self.data, *(at or self.hung_at), high)}

    def start(self, moved=0.):
        """动手以前：记下人在哪、镜头朝哪边，认一认是哪一条标记。返回它在镜头右边几度，不知道是 None。
        moved：几时挪完的。要那以后看的位置，一直没有就当不知道自己在哪：照老位置算退路，会退进墙里。"""
        from src.kibo.kibo_marks import is_over
        here = self._after(moved)
        self.hung_at = None if here is None else self.data.world(here.x, here.y)
        self.look, self.z, self.doubt = None if here is None else getattr(here, "view", None), None, self.HIGH_M           # 换过地方、再来一回的，从头量
        near = sorted((dist(at, self.hung_at), mark["id"], at, mark) for mark in self.marks.marks(self.plan.region)
                      if not is_over(mark) and (at := self.live(mark["id"]) or self.place(mark)[:2])) if self.hung_at else []
        near = [one for one in near if one[0] <= HOP_M]
        self.mark, self.paired = near[0][3] if near else None, len(near) > 1
        return angle_diff(math.degrees(math.atan2(*(a - b for a, b in zip(near[0][2], self.hung_at)))), self.look) if near and self.look is not None else None

    def told(self):
        """资料说那里住着谁，交给 catch()：旁边有哪几种、它可能是哪几种几级。"""
        at = self.place(self.mark)[:2] if self.mark else None
        return {} if at is None else dict(around=self.around(at), expect=self.expects(at), paired=self.paired)

    def rise(self, way, went, flat, low):
        """看着它量清了：它在动手时镜头方向的右边 way 度、平着 flat 米，比人低 low 米。照那里的地算出人有多高。"""
        if self.look is None or self.hung_at is None:
            return
        a, at = math.radians(self.look + way), self._moved_to(went)
        ground = self.data.surface.at(at[0] + flat * math.sin(a), at[1] + flat * math.cos(a))
        self.z = None if ground is None else float(ground) + self._lifted() + self.HEAD + low

    def _lifted(self):
        return self.aloft(self.mark) if self.mark else 0.

    def glide(self, way, went, far, sway=0.):
        """量清人有多高的照跑图那一套问。没量清的往坏里算：地不比脚下的高、没有东西比脚下的地高出来，才算挪得了；看不出来的是 None（往后不退，往前照旧走）。"""
        got = super().glide(way, went, far, sway)
        if got is not None or self.look is None or self.hung_at is None or self.data.solids is None:
            return got
        at, way = self._moved_to(went), math.radians(self.look + way)
        for n in range(1, math.ceil(far) + 1):
            if self.land.shut(at[0] + n * math.sin(way), at[1] + n * math.cos(way)):
                return n - 1.
        return float(far) if hunt_plan.open_low(self.data, at, way, far) else None

    def restand(self, cards, end):
        """这个站位投不成：照量到的它在哪、低几米，挪到一个能投的站位上（hunt_plan.perches），一程不超过 HOP_M。挪好了是空串，不然说为什么，这时候可能已经挪了一半。
        直着挪不过去的、说不准的，一步都不动。先平着挪再升降，这样过不去的先升降再平着挪：头顶有盖的地方，常常低一点才过得去。"""
        began = time.time()
        self.hands.sleep(1.5)                       # 刚从星结界面里出来，小地图才画回来
        fix, place = self._after(began), None
        here = None if fix is None else self.data.world(fix.x, fix.y)
        if here is not None and end.away and end.below is not None and self.look is not None:
            (turned, metres), low = end.away, end.below
            flat, way = math.sqrt(max(0., metres ** 2 - low ** 2)), math.radians(self.look + turned)
            at = here[0] + flat * math.sin(way), here[1] + flat * math.cos(way)
            live = self.live(self.mark["id"]) if self.mark else None
            if live is None or dist(live, at) <= FLOAT_M:             # 小地图上的图标和量到的对不上：有一头是错的，不照它升降
                at = live or at
                ground = self.data.surface.at(*at)
                place = None if ground is None else (*at, float(ground) + self._lifted())
        if place is None:
            return "说不准它在哪、比我们低几米，没有挪。"
        sure, self.z = self.z is not None and not end.rough, place[2] + self.HEAD + end.below
        self.doubt = self.HIGH_M if sure else self.VAGUE_M
        highs = self._highs(0., here)
        for spot in self.perches(place, self.sides) if highs else ():
            if dist(here, spot[:2]) > HOP_M:
                continue
            spot = (*spot[:2], spot[2] + self.doubt * (not sure))          # 说不准的少降几米，宁可再来一回
            off = [high - self.z for high in highs]                         # 照推算挪到 spot，真的会在哪几个高度
            there = [spot[2] + one for one in off]
            first = self._level_way(here, spot, highs) and self._column(spot, highs, there)
            if not (first or self._column(here, highs, there) and self._level_way(here, spot, there)):
                continue
            self.sides.append(self._side(place, spot))
            self.hands.say("换个站位再来")
            return self._hop(cards, spot) or self._sink(spot[2]) if first else self._sink(spot[2]) or self._hop(cards, spot)
        return "旁边没有挪得过去、又看得见它的地方。"

    def _level_way(self, here, spot, highs):
        """在这几个高度上，直着平挪得过去，还多出 PUT_M 米。"""
        gap, way = dist(here, spot[:2]), math.atan2(spot[0] - here[0], spot[1] - here[1])
        return gap <= PUT_M or all(hunt_plan.drift(self.data, (*here, high), way, gap + PUT_M, self.land.shut) >= gap + PUT_M for high in highs)

    def _column(self, at, highs, there):
        """在这里从现在的高度升降到那里，一路四周都空着。"""
        low, high = min(*highs, *there), max(*highs, *there)
        return all(hunt_plan._hangs(self.data, *at[:2], min(high, low + n)) for n in range(math.ceil(high - low) + 1))

    def _hop(self, cards, spot):
        """转过去对准站位，一段一段往前挪，每一段都重新看人在哪。坐骑快慢说不准，每一段只按剩下的三分之二多一点。"""
        stuck, moved, turned = 0, 0., time.time() - 2. * VIEW_LAG_S             # 出来等小地图画回来的那一秒多，镜头没动过
        for n in range(8):
            fix, view = self._after(moved), self._view(turned)
            if fix is None or view is None:
                return LOST_IT + "，没有接着挪。"
            here = self.data.world(fix.x, fix.y)
            if (gap := dist(here, spot[:2])) <= PUT_M:
                return ""
            off = angle_diff(math.degrees(math.atan2(spot[0] - here[0], spot[1] - here[1])), view)
            if n == 0 or abs(off) > 8.:
                if not capture_hands._flat(self.hands, cards, off, n == 0):
                    return "镜头没放平，没有挪。"
                turned = time.time()
                now = self._view(turned)            # 小地图上那块扇形慢一两拍才跟过来
                if now is None or abs(angle_diff(view + off, now)) > 12.:
                    return "镜头没转到要去的那边，没有挪。"
            if why := capture_hands._off_mount():
                return why + "，没有接着挪。"
            self.hands.key("w", round(min(1.6, press_seconds(max(1., gap / capture_hands.SLIDE))), 2))
            self.hands.sleep(1.)
            moved = time.time()
            there = self._after(moved)
            stuck = stuck + 1 if there is not None and dist(self.data.world(there.x, there.y), here) < .2 * gap / capture_hands.SLIDE else 0
            if stuck > 1:
                return "前面有东西挡着，挪不过去。"
        return "没能停到要去的地方。"

    def _sink(self, high):
        """升到、降到这么高。按着升降走多快照 FALL_MPS 往快里算：宁可少降一点。"""
        off = self.z - high
        for _ in range(4):
            if abs(off) < 1.5:
                break
            step = min(abs(off), 12.)
            if why := capture_hands._off_mount():
                return why + "，没有接着挪。"
            self.hands.key("ctrl" if off > 0. else "space", round(press_seconds(step, FALL_MPS), 2))
            self.hands.sleep(.8)
            off -= math.copysign(step, off)
        self.z = high
        return ""


class Catcher:
    """看准一只排一只，一只一只去抓。free 是真的时候正飞着正经路线，看准了当场断开（Spotted）；别的时候只排队，等 clear() 来办。"""

    def __init__(self, task, nav, state, fly, aside, purse, regions, *, port=RoutePort, clock=time.monotonic):
        """aside() 是跑图那边包的一层：出去办完，路线、段名、补漏剩下的时间原样摆回去。regions 是这一趟能抓的几张图。"""
        from src.kibo.kibo_marks import KiboMarks
        self.task, self.nav, self.state, self.aside, self.purse, self.clock = task, nav, state, aside, purse, clock
        self.marks, self.summary, self.record = KiboMarks.shared(), task._run_summary, Record(task._recorder.folder)
        try:
            self.ports = {region: port(task, nav, state, fly, region, record=self.record) for region in regions}
        except Exception:
            self.record.close()
            raise
        self.free, self.met, self.queue, self.due = False, set(), [], set()         # met：这一趟处理过、排过队的；due：为它们断开的那几只
        self.tired = 0                              # 连着几只没走成
        self.adrift = self.standing = False         # 骑着停在半路，高度不能信；办完以后站在地上
        self.one, self.stuck = None, ""             # 手上这一只眼下怎么样；画面停在哪、请他按什么
        self.sealed, self.touched, self.tried = [], False, False     # 为它封了哪几处；碰过它没有；这一只动过手没有
        self.out = True                             # 亲眼认过人在大世界里。动过手以后没认过的，一个键都不许按
        self.its, self.before = True, {}            # 标记上看得到的就是手上这一只；这一趟在这条标记上说过「抓到了」「跑了」的那句
        self.tries = [0, 0]                         # 手上这一只：骑着停在半空动过几回手，落地站着动过几回
        self.busy = ""                              # 跑完图以后在做别的了（去捡蛋、捡宝箱）：看到的只记下来，这里写着为什么不去
        self.only_rare = False                      # 只管开出来的特殊宝箱怪：路上碰到的他没让抓，看都不看
        self.chests, self.only = False, None        # 正一处一处捡宝箱（chest_hands.trip）；busy 的时候单放行哪一条标记（take）
        self.hand = None                            # 手上正办着哪一条标记，没在办是 None。收回同意的那一页要看是不是宝箱怪

    @property
    def mimics(self):
        """他点过头的那张清单上，写没写开出来的特殊宝箱怪。没写的这一趟都不抓它，半路改了那一项也不算。"""
        return self.purse.offer.mimics

    # ---- 看到了 ----

    def look(self, sample):
        """跑图的每一眼都叫。新看准的当场定去不去：不去的马上说，去的排队。
        今天抓到了、去了没有的不算：边上闪过一个方向，那条标记的时刻就会变新。真来了新的一只，近处看准两眼那句话就收回，下一眼照样去。"""
        if self.only_rare or not sample.located or not sample.m_per_px:
            return
        from src.kibo.kibo_marks import is_confirmed, is_over
        now = self.marks.clock()
        for mark in self.marks.marks(sample.region):
            if (mark["id"] in self.met or is_over(mark) or not is_confirmed(mark) or mark.get("precise_hits", 0) < 2 or not 0 <= now - mark["last"] <= 10
                    or self._gap(sample, mark) > NEAR_M):
                continue
            mark = self._sorted_out(mark)
            if self.handles(mark):
                continue
            self.met.add(mark["id"])
            if one := self._not_going(mark):
                self._done(one)
            else:
                self.queue.append(mark)
        if self.free and (due := {mark["id"] for mark in self.queue if self._gap(sample, mark) <= AGAIN_M}):
            self.due = due
            raise Spotted("路上看准了一只特殊奇波")

    def _sorted_out(self, mark):
        """刚看准、没对上刷新点的，先对一遍宝箱账：可能是开出来的宝箱怪，去不去抓是另一项管的。"""
        if mark.get("mimic") or (mark.get("snap") or {}).get("id"):
            return mark
        mimics.settle(self.marks)
        return self._latest(mark) or mark

    def handles(self, mark):
        """正在捡宝箱、说好特殊的就抓，这一只又正是开出来的宝箱怪：由捡宝箱那一头说、那一头办（chest_hands._special_mimic）。"""
        from src.tasks import chest_hands
        return self.chests and self.mimics and chest_hands.mimic(self.task) == "catch" and bool(self._sorted_out(mark).get("mimic"))

    def take(self, mark):
        """捡宝箱的路上单放行这一只：刚认准是特殊的宝箱怪。不去的照样说为什么。返回能不能从现在的地方接着飞。
        已经走远了、换了图才认准的不回头：下一程是照现在这一带排好的。"""
        for _ in range(round(LATE_S / .3)):
            if (here := self.state()).located:
                break
            self.task.sleep(.3)
        self.met.add(mark["id"])
        if self._gap(here, mark) > AGAIN_M:
            self._done(replace(self._as(mark), why="认准它的时候已经走远了，没有回头去抓。"))
            return True
        self.only = mark["id"]
        self.queue.append(mark)
        try:
            return self.clear()
        finally:
            self.only = None

    @staticmethod
    def _gap(here, mark):
        """离它几米。在另一张图、认不出人在哪的，当离得很远。"""
        if not here.located or not here.m_per_px or here.region != mark["region"]:
            return math.inf
        return dist((here.x, here.y), (mark["x"], mark["y"])) * here.m_per_px

    def _as(self, mark):
        """去之前知道的：那里只住着一种的，就说得出名字。"""
        from src.kibo import snap
        names = self._living(mark)
        return Catch(mark["id"], mark["region"], *snap.where(mark["x"], mark["y"], mark.get("snap")), "left", names[0] if len(names) == 1 else "")

    @staticmethod
    def _living(mark):
        """对得准刷新点的，住在那里的几种叫什么。资料最多只记三种，记不全的当不知道。开出来的宝箱怪就是宝箱怪：不抓的名单、指定的卡，飞过去以前就照它查。"""
        if mark.get("mimic"):
            return [SPECIES[mimics.CODE][0]]
        got = mark.get("snap") or {}
        rows = got.get("kibo") or ()
        return [name for name, _ in rows] if got.get("id") and got.get("sure", 0.) >= .8 and sum(share for _, share in rows) > .99 else []

    def _not_going(self, mark):
        """不去的返回该说的那一条，去得了是 None。飞着就问，都是一眨眼的事。"""
        port, box, boss = self.ports.get(mark["region"]), mimics.chest(mark), self._boss(mark)
        why = self._not_now(mark) if boss else (self._not_now(mark) or ("没有这张图的地形资料，不敢落地。" if port is None else "它在只能从旁边进去的地方，软件到不了它跟前。" if box and box.side else "") or
               next((capture_hands._full(one.loop.quit) for one in self.ports.values() if one.loop.quit), "") or
               (f"前面连着 {TIRED} 只都没能走到跟前，这一趟后面的只提醒你。" if self.tired >= TIRED else self.purse.left(mark["id"], whole=True)[1]))
        one = self._as(mark)
        if why:
            return replace(one, why=why)
        skips, names, code = self.purse.offer.skips | catch_skips.load(), self._living(mark), next((code for code, row in SPECIES.items() if row[0] == one.name), "")
        if skips.broken or skips.surely(names):
            return replace(one, how="spared", why=skips.why(code) if skips.broken or code else "住在那里的几种，你都点过名不抓。" if names else "所有奇波你都点过名不抓。")
        if boss:
            return replace(one, why=ITS_BOSS)
        place, only = port.place(mark), port.no_ground(mark)
        why = self.purse.hopeless(code) or ("" if (shut := port.land.shut(*place[:2])) == TOWN else shut) or (only if only and not (WAYS.ride and port.perches(place)) else "")
        return replace(one, why=why) if why else None

    def _boss(self, mark):
        """它是不是首领自己（能传送的首领也会出特殊的，主人 2026-12-30）。对准了刷新点、那个点又正好是地图上的首领才算，没把握的不算。"""
        got, region = mark.get("snap") or {}, mark["region"]
        return not mark.get("mimic") and bool(got.get("id")) and any(dist((got["x"], got["y"]), at) * METERS_PER_PIXEL[region] <= BOSS_M for at in self.task._boss_points(region))

    def _not_now(self, mark):
        """跑完图在捡东西了，他半路改成了不去抓、收回了同意，或者到了换日那一阵。卡用掉收不回来，所以每一步都现问，瞄着的时候一眼问一次：起飞的时候还没到点，落下来可能就到了。
        开出来的宝箱怪看「碰到宝箱怪」那一项：捡宝箱的时候放行的那一只（take）只看它，跑图路上的两样都要选了去抓。"""
        from src.tasks import chest_hands
        if mark.get("mimic") and (chest_hands.mimic(self.task) != "catch" or not self.mimics):
            return HIS_MIMIC if chest_hands.mimic(self.task) != "catch" else NOT_LISTED
        if mark["id"] != self.only and (self.busy or self.task.config.get("发现后") != GO):
            return self.busy or "你半路改成了不去抓。"
        now = datetime.fromtimestamp(_wall(), BEIJING)
        return "快到凌晨 4 点了，游戏里要换一批，这一阵不去。" if NIGHT[0] <= (now.hour, now.minute) < NIGHT[1] else self.purse.off()          # 挂机单子上点的那一次头收回了、到时候了、换了号，也是马上算数

    def _done(self, one, stuck=""):
        """这一只到此为止：记在标记上、跑图总结里，说给用户听。stuck 是请他按什么：界面只弹这一条，所以接在后面；标记上不写，那句过后就不对了。"""
        one = replace(one, text=catch_skips.tell(one, "接着捡宝箱" if self.only else "接着跑图"))
        try:
            if self.its:                            # 标记上看不到的那只，不能记在这里：发现页会把抓到的说成留给他的
                self.marks.note_catch(one.mark, one.how, self.before.get(one.mark, "") + one.text)
        except Exception:                           # 存档一时写不进去，不能连话都不说
            logger.warning("这一只怎么样了，没记到标记上", exc_info=True)
        if one.how in ("caught", "gone"):
            self.before[one.mark] = self.before.get(one.mark, "") + one.text
        one = replace(one, text=one.text + stuck)
        self.task.catches += (one,)
        self.summary.catches.append(one)
        self.record.say(one.text)
        self.task.log_info(SAYS + one.text, notify=True)
        return one

    # ---- 去办 ----

    def clear(self, near=None):
        """把排着队的一只一只办完；near 是只管这么近的，加上刚才为它断开的。返回能不能从现在的地方接着飞。"""
        from src.kibo.kibo_marks import is_over
        went = False
        while True:
            here = self.state()
            todo = [mark for mark in self.queue if near is None or mark["id"] in self.due or self._gap(here, mark) <= near]
            if not todo:
                break
            mark = min(todo, key=lambda mark: self._gap(here, mark))
            self.queue.remove(mark)
            if (mark := self._latest(mark)) is None:
                self.record.row(gone="标记没了：他自己删了，或者并进别的一只了")
            elif is_over(mark):                     # 不说，也不记：写成「留给你」会把「抓到了」盖掉
                self.met.discard(mark["id"])        # 以后那里又看准了，是新来的一只
                self.record.row(gone="排着队的时候已经标成不在了")
            elif one := self._not_going(mark):      # 排着队的时候卡用完了、到点了
                self._done(one)
            else:
                went = True
                self.go(mark)
        self.due = set()
        fine = not went or self._settled()
        self.adrift = False
        return fine

    def _latest(self, mark):
        """这条标记现在的样子，没有了是 None。"""
        return next((one for one in self.marks.marks(mark["region"]) if one["id"] == mark["id"]), None)

    def _settled(self):
        """位置认得出、没有骑着停在半路。站在地上的等定位跟上：它要是还说骑着，上坐骑时就不会从脚下重新定高度。"""
        if self.adrift:
            return False
        try:
            for _ in range(round(LATE_S / .3)):
                if (here := self.state()).located and here.mounted is not None and not (self.standing and here.mounted):
                    break
                self.task.sleep(.3)
            return bool(here.located)
        except TROUBLE:
            logger.warning("抓完以后认不出人在哪", exc_info=True)
            return False

    def go(self, mark):
        """把这一只从飞过去办到走开，返回 Catch。"""
        from src.tasks.KiboRouteTask import _rest_motion
        task, port = self.task, self.ports[mark["region"]]
        self.one, self.stuck, self.sealed, self.touched, self.tried, self.out, self.its, port.flew = self._as(mark), "", [], False, False, True, True, False
        self.hand = mark
        self.tries, port.hung, self.lost_it = [0, 0], False, False          # lost_it：为它认不出自己在哪、重来过一次了
        task._waits_itself = True                   # 暂停由 _rounds、_come_out 自己等，见 KiboRouteTask._on_pause
        try:
            _rest_motion(task)
            task._hold_forward(False)
            with self.aside():
                task._transfer_failures = 0         # 跑图那边连着失败过几次，和这里不相干
                if self.adrift or vars(task).get("_adrift") or vars(task).get("_transfer_pending"):          # 停在半路的，补漏的时间正好在传送途中到了的：高度不能信，先传送走
                    task._backfill_relocate = True
                try:
                    self._rounds(mark, port)
                except ENOUGH:
                    raise
                except Exception as error:
                    self._went_wrong(error)
                    if not self.out:                # 出错的时候人可能还在星结界面里：没回到大世界之前，跑图那边不能接着按键
                        self._come_out(port, self.stuck)
                finally:
                    self._landed(port)
        except ENOUGH as error:
            self._stop_here()
            if isinstance(error, BackfillEnd):      # 付费画面、风险勾取消：整趟停下，不能当成补漏的时间到了
                raise LaunchPaused(f"{str(error).split('，')[0]}，跑图停下了") from error
            raise
        except Exception as error:                  # 松前进、收起摆回那几下出的错，还没动过手
            self._went_wrong(error)
        finally:
            task.catching, self.nav.exact_stood, task._waits_itself, self.hand = "", None, False, None
            if port.flew:                           # 落地、瞄准都转过镜头，接着飞之前要重新放平
                task._look_px, task._camera_leveled = None, False
            self._unseal(mark["region"])
        one = self._done(self.one)
        self.its = True
        task.sleep(0.)                              # 用户按了停止的，在这里停
        return one

    def _went_wrong(self, error):
        """出错的、拿不起快手的：留给他，接着跑图。"""
        why = str(error)
        if isinstance(error, work.Halted):
            logger.info("没去成：%s", why)
        else:
            logger.warning("去抓路上的特殊奇波时出错", exc_info=error)
            why = "中途出了点岔子"                  # 报的多半是英文，或者只有写的人看得懂
        if self.one.how == "left" and self.its:     # 抓到了以后才出的错，不能把「抓到了」「旁边还有一只」说没了
            self.one = replace(self.one, why=capture_hands._full(why))
        self.tired += not self.tried

    def _stop_here(self):
        """整趟要停了：先把手上这一只记完。人还在星结界面里的，说清按什么出来。"""
        if self.one.how == "left" and not self.one.why:
            self.one = replace(self.one, why="这一趟停下来了，还没抓。")
        self._done(self.one, self.stuck)
        self.its = True

    def _landed(self, port):
        """办完以后人在哪：站在地上，还是骑着停在半路。"""
        lost, self.standing = bool(vars(self.task).pop("_backfill_relocate", False)), False
        try:
            self.standing = port._afoot()
        except TROUBLE:
            logger.warning("办完以后看不出骑没骑", exc_info=True)
        self.adrift = not self.standing and (lost or port.flew and not port.steady())

    def _unseal(self, region):
        """没碰过它，或者看清它真的没了：把为它封的那几处划掉。早就封着的不归它管。"""
        for place in self.sealed if not self.touched else ():
            hunt_loop.open_up(hunt_hands.STATE, region, place, _wall())

    def _beat(self):
        """瞄着、看结果的时候也要告诉看门狗还活着。叫停、暂停由快手自己看。"""
        self.task._stall.beat()
        return ""

    @staticmethod
    def _above(port, place, sides):
        """骑着停到它旁边半空。中途出了什么岔子都不算完，照旧走落地那一套。"""
        try:
            return port.above(place, sides)
        except ENOUGH:
            raise
        except (work.Halted, *TROUBLE) as error:
            logger.info("没能停到它旁边", exc_info=True)
            return str(error) or "没停成"

    def _beside(self, port, place):
        """飞到它旁边落下来。助手断过又没走成的，接上以后先传送，照新的出发点把路重新算一遍，只重来一次。
        不用跑图那边的「照原样再飞一遍」（_through_break）：那条线是照断开以前的地方算的，从传送点过去可能正好从首领头顶过。"""
        from src.tasks.KiboRouteTask import KiboRouteTask
        task, wrong, back = self.task, None, lambda: vars(self.task).get("_helper_back_at")
        since = back()
        try:
            why = port.beside(place)
        except ENOUGH:
            raise
        except (work.Halted, *TROUBLE) as error:
            why, wrong = str(error), error
        if wrong is None and why in ("", PAUSED):
            return why
        if not KiboRouteTask._helpers_back(task, ask=True) and back() == since:          # 里面自己等过、早就接上了的，看接上的时刻变没变
            if wrong is not None:
                raise wrong
            return why
        self.record.row(again=f"助手断过，没走成（{why}），重新算路")
        port.afresh()
        return port.beside(place)

    def _once_more(self, mark, port, place, why):
        """飞到它旁边却认不出自己在哪的：先传送走，位置就又准了，再来一回。一只只这样重来一次（2026-12-30 实机：闪光叶冠驼，悬着试过两回，第三回定位丢了八眼，当场就不去了）。"""
        return self._beside(port, place) if self._relocate(mark, port, why) else why

    def _relocate(self, mark, port, why):
        """认不出自己在哪：为它先传送走一回，返回要不要再来。"""
        if not why.startswith(LOST_IT) or self.lost_it or self._not_now(mark):
            return False
        self.lost_it = True
        self.record.row(again=f"{why}：先传送，再来一回")
        port.afresh()
        return True

    def _rounds(self, mark, port):
        """先骑着停在它旁边半空投，不成换个方向再来一回；还不成就落下去站着投一回，没骑着投过的两回。怎么样了记在 self.one 里，半路被打断也说得出来。
        量出来它离得还远的（它会走开），照画面上的方向和米数、小地图上的图标再飞近，最多 NEARER 次，不算一回。"""
        from src.kibo.map_service import MapService
        with MapService.icons_only():
            task, region, began, place, n, again = self.task, mark["region"], self.clock(), port.place(mark), 0, True          # again：还能因为暂停重来一次
            since, hangs, sides, nearer, restands, far, known = port.marks.clock(), HANGS if WAYS.ride else 0, [], NEARER, RESTANDS, None, None          # hangs：骑着还能来几回，不占站着的那两回；sides：骑着试过哪几个方向；far：再飞近也没追上的，最后量到几米；known：亲眼量到它现在在哪
            doubt = None                                        # 十米以外投中、没看清结果的那一回怎么说：再去看一眼，没再看到它就照这个说
            bold = False                                        # 前一回因为把握不大走近过、没投成：不再走近，见 capture_hands.catch
            aloft, high, only, paired = 0., port.aloft(mark), port.no_ground(mark), False          # paired：前几回看到过旁边另有一只特殊的；aloft：一共悬着瞄了多久；high：它飞着，离地几米；only：为什么不能落、只能骑着投，能落的是空串
            while n < ROUNDS - bool(self.tries[0]) and (not any(self.tries) or self.clock() - began <= MOST_S):
                if any(self.tries) and (late := self._not_now(mark)):          # 瞄着的时候叫停的，不再飞过去试一回
                    self.one = replace(self.one, how="left", why=late)
                    return
                task.catching, hang, why = "正在飞过去", hangs > 0 and aloft < ALOFT_S, ""
                hangs *= hang
                if hang:
                    hangs -= 1
                    if (why := self._above(port, place, sides)) and why != PAUSED and work.AWAY not in why:
                        self.record.row(above=why)
                        if self._relocate(mark, port, why):
                            hangs += 1
                            continue
                        hangs, hang = 0, False
                        if why != KIBO_OUT and (port.stowed() or port._afoot()):
                            why = ""                    # 自己的奇波收不回来的、不知道收没收好的，就别再落到它跟前去：它会冲上去打
                if not hang and not why and only:       # 落下去够不着、那里不许落：骑着投不成就留给他
                    self.one = self.one if any(self.tries) else replace(self.one, how="left", why=f"{only}骑着也没能停到它旁边。")
                    break
                if not hang and not why:
                    n += 1
                    why = self._once_more(mark, port, place, self._beside(port, place))
                at = None if why else port.seen(mark["id"], since=since)
                if why == PAUSED or work.AWAY in why or at is None and _paused(task):
                    self._wait(port)
                    since = port.marks.clock()          # 暂停的时候他可能自己去抓了：以前看到的不算
                    if again:
                        again, n, hangs = False, n - (not hang), hangs + hang
                        continue
                    why = PAUSED
                if doubt:
                    if at is None:                      # 标记没再冒出来：多半是抓到了，可是没亲眼看到
                        self.one = doubt
                        return
                    self.one, doubt = replace(doubt, how="left", why="没抓住，它还在。"), None
                if at is None and hang and not only:    # 停在半空没看到它：落下去再等
                    hangs = 0
                    continue
                if at is None:
                    if self.its:                        # 等的是旁边另外那只的，照旧说「旁边还看到过」：没标记不等于它没了
                        last, tried = capture_hands._full(why or "飞过去没再看到它"), self._tried()
                        self.one = replace(self.one, how="left", why=f"{tried}，{'都' * (sum(self.tries) > 1)}没抓成。后来{last}" if tried else last)
                    self.tired += not self.tried and why != PAUSED
                    return
                live = port.live(mark["id"])            # 小地图上的图标跟着它走。标记写的是它住的地方，量到过的比那个新
                known, there = live or known, port.place(self._latest(mark) or mark)
                now, limit = known or there[:2], FAR_M[not hang]
                if nearer and live and (gap := port.gap(live)) is not None and gap > limit + hunt_hands.REACH_M:
                    self.record.row(nearer=round(gap))
                    nearer, place, n, hangs = nearer - 1, port.stand(now, high), n - (not hang), hangs + hang
                    continue
                self.its, (roam, why), late = True, port.room(now), self._not_now(mark)
                if why == PAUSED and not late:          # 等定位的时候他按了暂停：和别处一样，等他继续，重来一次
                    self._wait(port)
                    since = port.marks.clock()
                    if again:
                        again, n, hangs = False, n - (not hang), hangs + hang
                        continue
                if self._relocate(mark, port, why):
                    n, hangs = n - (not hang), hangs + hang
                    continue
                if why := late or why:
                    self.one = replace(self.one, how="left", why=why)
                    if hang and not late and port.land.shut(*now) in ("", TOWN):          # 只是停的这一处离首领的圈太近：换个方向，或者落地再问
                        continue
                    return
                for spot in (at, now):                  # 它走开了的，两头都封
                    if hunt_loop.is_off(hunt_hands.STATE, region, spot, _wall()):
                        continue
                    if not hunt_loop.shut_off(hunt_hands.STATE, region, spot, _wall()):          # 抓一半它变成敌人，反复打奇波的时候会把它当普通的打死
                        self.one = replace(self.one, how="left", why="有一样记录没存下来，怕软件以后误打了它，这只先不抓。")
                        return
                    self.sealed.append(spot)
                try:
                    self.tries[not hang] += 1
                    start = self.clock()
                    end = self._throw(mark, port, at, roam, hang, now, paired or any(self._beside_it(mark, port, at)), bold)
                    paired, bold = paired or end.paired, bold or end.timid
                    if hang:
                        port.aimed(end.turned, end.sway)
                except work.Away:                       # 拿起快手以前他就切走了，一个键都没按过
                    self._wait(port)
                    since = port.marks.clock()
                    if not again:
                        raise
                    self.tries[not hang] -= 1
                    again, n, hangs = False, n - (not hang), hangs + hang
                    continue
                paused = end.how in ("left", "escaped") and ("按了暂停" in end.why or work.AWAY in end.why or _paused(task))          # 瞄着的时候切走，和按了暂停一样
                aloft += self.clock() - start if hang and not paused else 0.          # 停着等他的那一阵不算
                if end.unseen and not (paired or paused or end.others):          # 它要是挣脱了，消了气标记会再冒出来：换个站位再去看一眼
                    doubt, end = self.one, replace(end, how="escaped", unsure=False)
                before, self.touched = self.touched, self.touched or bool(end.thrown or end.stirred or paused or not end.back)
                if end.how in ("caught", "gone") and end.alone and not before:
                    self.touched = False                # 头一回就有了结果，又转过一圈没有别的
                task.sleep(0.)                          # 点了停止的，到这里就停，话已经记下了
                if _paused(task) or paused:
                    self._wait(port)
                if not (end.back and port._outdoors()):             # 说回来了的也再认一眼：接下来要按空格上坐骑
                    self._come_out(port, end.stuck)
                self.out, self.stuck, task.catching = True, "", "正在回到路线上"
                since = port.marks.clock()              # 动过手的，要再看到它才算还在
                away = end.away if end.how == "escaped" and not end.thrown else None
                found, far = away and port.toward(away, high, end.below), away[1] if away and away[1] > limit else None          # 跑开以前算：方向、米数都是照刚才站的地方量的
                if (end.thrown or end.stirred) and not hang:            # 骑着的飞走就是了
                    port.run_off()
                place = place if dist(now, place[:2]) < 3. else port.stand(now, high) if known else there
                if not mark.get("mimic"):               # 宝箱怪不是那一群里的，它几级看不出这张图第几档
                    port.learn(at, end.level)
                if found:                               # 没走到跟前：它现在在这里
                    if dist(found[:2], place[:2]) > 8.:         # 挪了地方，试过的方向重新算
                        sides.clear()
                    place, known = found, found[:2]
                if paused and not end.unsure:           # 卡已经飞出去的不重来
                    if not again:
                        return
                    self.tries[not hang] -= 1
                    again, n, hangs = False, n - (not hang), hangs + hang
                elif found and far and nearer:                    # 离得还远，这一回不算
                    self.record.row(nearer=round(far))
                    nearer, n, hangs = nearer - 1, n - (not hang), hangs + hang
                elif found and hang and end.restand and restands:             # 站位不对，不是这个方向看不见它：换个站位再来，也不算。说不出它现在在哪的照旧算一回：不然挑出来的还是这一处
                    self.record.row(restand=end.why, below=end.below)
                    restands, hangs = restands - 1, hangs + 1
                    if port.spot and dist(next(iter(port.perches(place, sides[:-1])), port.spot), port.spot) > PUT_M:          # 这个方向挑出来的还是刚才那一处（前面有东西挡着的）：留着它，换一边
                        del sides[-1:]
                elif end.how != "escaped":
                    if self.one.how == "left" or not self._another(mark, port, at, end.others):          # left 的缘故里本来就写着旁边还有
                        return
                    self._done(self.one)                # 旁边另有一只，说成另外一条，不能跟着「抓到了」「你点过名」一起没了
                    self.one, self.its = replace(self._as(mark), name="", why="旁边还看到过一只特殊奇波，没有再去。"), False
                    if end.how not in ("caught", "gone"):           # 点过名的、说不准抓没抓到的还挡在那里，再去一回看到的也是它
                        return
            self.tired += not self.tried                # 几回都没认出它来
            if self.its:
                self.one = replace(self.one, why=self._worn_out(self.one.why, far))

    def _worn_out(self, why, far):
        """几回都没抓成：试了哪几回、最后是为什么。「请先走到……再来一次」是对自己点「抓眼前这一只」的人说的，这里去掉。"""
        why = re.sub("(，)?请(?:先走到|站到|换个地方站)[^。]*再来一次。", lambda cut: "。" if cut[1] else "", why)
        if far:
            why = f"它一直在走，照着画面上的方向和米数又飞近了 {NEARER} 次，还是离着 {far:.0f} 米，没追上。"
        return f"{self._tried()}，都没抓成。{why}" if sum(self.tries) > 1 else why

    def _tried(self):
        return "、".join(f"{word}试了 {n} 回" for word, n in zip(("停在半空", "落地"), self.tries) if n)

    def _another(self, mark, port, at, others):
        """旁边那几只，还有没有得替它另说一条的。小地图上另有一条标记的不算：没排过队的排上，轮到它自己再办。"""
        for other in self._beside_it(mark, port, at) if others else ():
            others -= 1
            if other["id"] not in self.met:
                self.met.add(other["id"])
                self.queue.append(other)
        return others > 0

    def _beside_it(self, mark, port, at):
        """小地图上，它旁边还有哪几条没了结的标记。"""
        from src.kibo.kibo_marks import is_over
        return (other for other in self.marks.marks(mark["region"]) if other["id"] != mark["id"] and not is_over(other) and dist(port.place(other)[:2], at) <= hunt_hands.SAME_M)

    def _throw(self, mark, port, at, roam, hang=False, now=None, paired=False, bold=False):
        """动手的那一段。回来的先记进 self.one，再做别的。hang 是正骑着停在它旁边半空；now 是小地图上看到它现在在哪，at 是标记写的；paired 是知道旁边还有另一只特殊的。"""
        try:
            facing = port.facing(now or at)         # 它要是出错，这时候还一个键都没按：不知道方向就照旧转着找
        except TROUBLE:
            facing = None
        if hang and port.land.shut(*(now or at)) == TOWN:           # 站在城边的：从停的地方算，一共只往里挪这么几米；认不出镜头朝哪边、问不了前面有没有东西的，不往前挪
            roam = min(roam, capture_hands.PERCH_M) if port.look is not None else 0.
        more = dict(roam=roam, paired=paired, bold=bold, **(dict(riding=True, perch=True, glide=port.glide) if hang else {}))
        before, self.touched, self.out, self.task.catching = self.touched, True, False, AIMING           # 没回来之前先当碰过了：中途断了也不会放开那里
        rare = [mimics.CODE] * bool(mark.get("mimic"))              # 开出来的宝箱怪不在刷新点的资料里：旁边那一群住着谁、几级，拿来挑卡是错的。也只许投给它（codes）：旁边另有一只特殊的，投过去会把它记成抓到
        try:
            end = capture_hands.for_route(port.hands, self.purse, mark["id"], at, mark["region"], around=[*rare, *port.around(at)],
                                          diary=capture_hands._Page(self.record), halt=lambda: self._beat() or self._not_now(mark), facing=facing, ways=WAYS, tier=port.tier(),
                                          expect=None if rare else port.expects(at), codes=tuple(rare), **more)
        except LaunchPaused:
            raise
        except work.Halted:                         # 拿不起快手：一个键都没按过
            self.touched, self.out = before, True
            raise
        found = bool(end.code or end.thrown or end.stirred or end.reached or end.how != "escaped")            # 一眼都没认出它来的，还算没走到跟前：连着几只都这样，后面的就不去白花时间了
        self.touched, self.stuck, self.tried, self.tired = before, end.stuck, self.tried or found, 0 if found else self.tired
        how = "spared" if end.spared else "unsure" if end.unsure else end.how if end.how in ("caught", "gone") else "left"
        why = end.spared and self.purse.spared(end.code, end.kinds) or end.why
        known = dict(name=SPECIES[end.code][0], kinds=end.kinds) if end.code in SPECIES else {}
        self.one = replace(self.one, how=how, why=why, thrown=self.one.thrown + end.thrown, **known)
        return end

    def _wait(self, port):
        """暂停着：等他点继续。自己的桌面上切走了：等他回来。人可能自己动过，高度从头认。"""
        while _paused(self.task):
            self.task._stall.beat()
            self.task.sleep(.3)
        if hunt_hands._away(self.task):
            self.task._require_front()
        self.task._kibo_stowed = False              # 他可能自己召出来过
        port._renew()
        port.afresh()

    def _leave(self, port):
        """自己退回大世界一回。(退出来了没有, 没退成的那句原话)。付费画面、认不出的画面，走路那一套自己不碰。"""
        try:
            port._to_world()
            return True, ""
        except LaunchPaused:
            raise
        except (work.Halted, *TROUBLE) as error:
            self.record.row(come_out=str(error))
            return False, str(error) if isinstance(error, work.Halted) else ""

    def _please(self, said, stuck):
        """请他动手的那一句：先说为什么停着，再说做什么。said 是自己退的时候碰上了什么。"""
        why, said = self.one.why, re.sub("(?:后|，)?再点继续", "", said)
        told = "画面上出现了" in why or "付费" in why
        if stuck:
            return why + (capture_hands._full(said) if not told and ("付费" in said or "登录" in said) else "") + stuck
        return why + (capture_hands._full(said) if not told and "请" in said else "请回到大世界。")

    def _come_out(self, port, stuck):
        """没退回大世界：先自己退；退不出来就写明为什么、请他按什么，隔一秒看一眼，等他弄好。
        等的时候一个键都不按，只有助手刚接上、他刚点了继续，才再自己退一回：那两样会让前一回白按。"""
        from src.tasks.KiboRouteTask import KiboRouteTask
        task = self.task
        KiboRouteTask._helpers_back(task, ask=True)              # 抓到一半助手断过的，不等它接上，后面每一下都按不出去
        out, said = self._leave(port)
        if out:
            return
        self.touched, tries = True, TRIES           # 他自己动手的时候可能也投过
        task.sleep(0.)
        task.asks = self._please(said, stuck)
        task.log_info(SAYS + task.asks, notify=True)
        self.record.say(f"等用户弄好：{task.asks}")
        until, good = self.clock() + WAIT_S, 0
        try:
            while good < 2:
                if self.clock() >= until:
                    self.stuck = ""                 # 下面这句里已经说了
                    raise LaunchPaused(f"等了 {WAIT_S / 60:.0f} 分钟，画面一直没回到大世界，跑图停下了。{task.asks}弄好以后再点开始。")
                task._stall.beat()
                task.sleep(1.)
                since, again = self.clock(), KiboRouteTask._helpers_back(task) is True
                if _paused(task):                   # 他先按了暂停再去弄：那一阵不算在十分钟里
                    self._wait(port)
                    again = True
                if again:
                    until, tries = until + self.clock() - since, tries - 1
                    if tries >= 0 and self._leave(port)[0]:
                        break
                good = good + 1 if port.in_world() else 0
        finally:
            task.asks = ""
        port.afresh()

    def close(self):
        """这一趟完了。还排着队、没来得及去的也要说一声。"""
        from src.kibo.kibo_marks import is_over
        self.free, left, self.queue = False, self.queue, []
        try:
            for mark in left:
                if not is_over(self._latest(mark) or mark):         # 他自己抓走了的，不再说留给他
                    self._done(replace(self._as(mark), why="这一趟停下来了，还没来得及去。"))
        finally:
            self.record.close()
