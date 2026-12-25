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

from src.kibo import capture_plan, catch_skips, goto, hunt_loop, hunt_plan, screen_marker
from src.kibo.battle import play
from src.kibo.catch_skips import SAYS, Catch
from src.kibo.channel import work
from src.kibo.channel.pages import recognise
from src.kibo.channel.scenes import WORLD
from src.kibo.game_launcher import LaunchPaused
from src.kibo.records import BEIJING
from src.kibo.route import Waypoint
from src.kibo.run_summary import BackfillEnd
from src.kibo.species_index import SPECIES
from src.tasks import capture_hands, goto_hands, hunt_hands
from src.tasks.hunt_hands import CLOSE_M, ENOUGH, KIBO_OUT, LATE_S, PAUSED, TROUBLE, _paused

logger = logging.getLogger(__name__)
GO = "记录并去抓"           # 「发现后」里的这一项
LAND = 12., 20.             # 落点离它多远。21 米以外看不清它旁边挨没挨着别的，不投
ROUNDS, MOST_S, SEE_S, FLY_S = 2, 420., 25., 120.      # 一只最多来几回；过了这么久不再开新的一回；落下来以后最多等它露面多久；一程最多飞多久
NEAR_M, AGAIN_M = 150., 400.                # 这么近看准的才算眼前这只，和跑图记特殊奇波时一样；排着队的离这么近才在路线上断开
FRESH_S = 2.                # 标记这么久以内又看到过，才算它还在
FLOAT_M = 8.                # 画面上浮标写的米数和它该有多远差这么多以内，就是它：它自己会走动，标的地方也有几米误差
TIRED = 3                   # 连着这么多只没走成，这一趟后面的只提醒
HIGH_M = 8.             # 它脚下离地面比这还高的不去：两张图 2209 处里有 96 处，会飞的居多
SPARE_M = 10.               # 首领领地外面多留这么多：投卡前还要走几步
STRAY, RUN_MPS = .75, 6.    # 星结界面里走出几米是估的：离领地边还有多远，只用这么多成；跑开的时候每秒最多几米
TRIES = 3                   # 停在星结界面里等他弄的时候，助手接上了、他点了继续，软件再自己退，最多这么多回
WAIT_S = 600.               # 停在星结界面里等用户弄好，最多等这么久
NIGHT = (3, 55), (4, 10)    # 这一阵不去：凌晨 4 点换一批，还会弹月卡、奖励
LONG = "飞了太久还没到"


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
    ring = LAND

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

    def place(self, mark):
        """标记的那只在哪：世界米，再加脚下多高，不知道是 None。"""
        from src.kibo import snap
        got = mark.get("snap") or {}
        feet = got["stand"][2] if got.get("stand") else got.get("ground") if got.get("id") else None
        return (*self.data.world(*snap.where(mark["x"], mark["y"], got)), feet)

    def too_high(self, mark):
        """它飘在半空，或者站在地形数据里没有的高处：落在底下只能抬头看，瞄也瞄不着。返回为什么不去，够得着、不知道多高的是空串。
        2026-12-24 实机：弗利斯的摩空球离地 31 米，飞过去落在正下方，瞄了七十秒一眼都没看到。"""
        x, z, feet = self.place(mark)
        ground = None if feet is None else self.data.surface.at(x, z)
        high = 0. if ground is None else feet - float(ground)
        return f"它在离地约 {high:.0f} 米高的地方，落在下面够不着。" if high > HIGH_M else ""

    def around(self, place):
        """它在哪一群旁边，那一群有哪几种。附近没有登记过的是空的。"""
        near = min(self.spots, key=lambda spot: dist(spot.where, place[:2]), default=None)
        return [code for code, _ in near.members] if near is not None and dist(near.where, place[:2]) <= capture_hands.ABOUT_M else []

    def beside(self, place):
        """飞到它旁边落下来，自己的奇波收好。到了是空串，没到说为什么。"""
        here = self._here()
        if here is None or dist(here, place[:2]) > CLOSE_M:
            stands = (*place[:2], place[2] if len(place) > 2 else None),
            spot, _ = hunt_plan.landing(self.data, stands, shut=self.land.shut, others=self.land.crowd, near=LAND[0], far=LAND[1])
            if spot is None:
                return "它旁边没有能落脚的平地"
            if why := self._plan_way(spot):
                return why
            self.flew = True
            if why := self._fly(spot, "特殊奇波旁边"):
                return why if why in (PAUSED, LONG) else self.loop.quit or goto_hands._plain(why)
            self.task.catching = "正在落到它旁边"
            if why := self._land(spot, stands):
                return why
        self._renew()                               # 飞的那一程自己等过他了
        return "" if self._kibo_in() else KIBO_OUT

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
        if why := self.land.shut(*at):
            return 0., f"它挪了地方：{why}"
        if (here := self._here()) is None:
            return 0., "认不出自己站在哪，不敢往前走。"
        most = min(capture_hands.ROAM_M, STRAY * self.edge(here))
        near = most == capture_hands.ROAM_M or dist(here, at) - capture_hands.NEAR_M <= most
        return most, "" if near else "它在首领的地盘边上，再走近会把首领惹过来，没有抓。"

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
        if (here := self._here()) is None:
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
        self.busy = ""                              # 跑完图以后在做别的了（去捡蛋、捡宝箱）：看到的只记下来，这里写着为什么不去

    # ---- 看到了 ----

    def look(self, sample):
        """跑图的每一眼都叫。新看准的当场定去不去：不去的马上说，去的排队。
        今天抓到了、去了没有的不算：边上闪过一个方向，那条标记的时刻就会变新。真来了新的一只，近处看准两眼那句话就收回，下一眼照样去。"""
        if not sample.located or not sample.m_per_px:
            return
        from src.kibo.kibo_marks import is_confirmed, is_over
        now = self.marks.clock()
        for mark in self.marks.marks(sample.region):
            if (mark["id"] in self.met or is_over(mark) or not is_confirmed(mark) or mark.get("precise_hits", 0) < 2 or not 0 <= now - mark["last"] <= 10
                    or self._gap(sample, mark) > NEAR_M):
                continue
            self.met.add(mark["id"])
            if one := self._not_going(mark):
                self._done(one)
            else:
                self.queue.append(mark)
        if self.free and (due := {mark["id"] for mark in self.queue if self._gap(sample, mark) <= AGAIN_M}):
            self.due = due
            raise Spotted("路上看准了一只特殊奇波")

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
        """对得准刷新点的，住在那里的几种叫什么。资料最多只记三种，记不全的当不知道。"""
        got = mark.get("snap") or {}
        rows = got.get("kibo") or ()
        return [name for name, _ in rows] if got.get("id") and got.get("sure", 0.) >= .8 and sum(share for _, share in rows) > .99 else []

    def _not_going(self, mark):
        """不去的返回该说的那一条，去得了是 None。飞着就问，都是一眨眼的事。"""
        port = self.ports.get(mark["region"])
        why = (self.busy or self._not_now() or ("没有这张图的地形资料，不敢落地。" if port is None else "") or
               next((capture_hands._full(one.loop.quit) for one in self.ports.values() if one.loop.quit), "") or
               (f"前面连着 {TIRED} 只都没能走到跟前，这一趟后面的只提醒你。" if self.tired >= TIRED else self.purse.left(mark["id"], whole=True)[1]))
        one = self._as(mark)
        if why:
            return replace(one, why=why)
        skips, names, code = self.purse.offer.skips | catch_skips.load(), self._living(mark), next((code for code, row in SPECIES.items() if row[0] == one.name), "")
        if skips.broken or skips.surely(names):
            return replace(one, how="spared", why=skips.why(code) if skips.broken or code else "住在那里的几种，你都点过名不抓。" if names else "所有奇波你都点过名不抓。")
        why = self.purse.hopeless(code) or port.land.shut(*port.place(mark)[:2]) or port.too_high(mark)
        return replace(one, why=why) if why else None

    def _not_now(self):
        """他半路改成了不去抓，或者到了换日那一阵。卡用掉收不回来，所以每一步都现问：起飞的时候还没到点，落下来可能就到了。"""
        if self.task.config.get("发现后") != GO:
            return "你半路改成了不去抓。"
        now = datetime.fromtimestamp(_wall(), BEIJING)
        return "快到凌晨 4 点了，游戏里要换一批，这一阵不去。" if NIGHT[0] <= (now.hour, now.minute) < NIGHT[1] else ""

    def _done(self, one, stuck=""):
        """这一只到此为止：记在标记上、跑图总结里，说给用户听。stuck 是请他按什么：界面只弹这一条，所以接在后面；标记上不写，那句过后就不对了。"""
        one = replace(one, text=catch_skips.tell(one))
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
        task._waits_itself = True                   # 暂停由 _rounds、_come_out 自己等，见 KiboRouteTask._on_pause
        try:
            _rest_motion(task)
            task._hold_forward(False)
            with self.aside():
                task._transfer_failures = 0         # 跑图那边连着失败过几次，和这里不相干
                if self.adrift or vars(task).get("_transfer_pending"):          # 停在半路的，补漏的时间正好在传送途中到了的：高度不能信，先传送走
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
            task.catching, self.nav.exact_stood, task._waits_itself = "", None, False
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
        self.adrift = not self.standing and (lost or port.flew)

    def _unseal(self, region):
        """没碰过它，或者看清它真的没了：把为它封的那几处划掉。早就封着的不归它管。"""
        for place in self.sealed if not self.touched else ():
            hunt_loop.open_up(hunt_hands.STATE, region, place, _wall())

    def _beat(self):
        """瞄着、看结果的时候也要告诉看门狗还活着。叫停、暂停由快手自己看。"""
        self.task._stall.beat()
        return ""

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

    def _rounds(self, mark, port):
        """一只最多来两回。怎么样了记在 self.one 里，半路被打断也说得出来。"""
        from src.kibo.map_service import MapService
        with MapService.icons_only():
            task, region, began, place, n, again = self.task, mark["region"], self.clock(), port.place(mark), 0, True          # again：还能因为暂停重来一次
            since = port.marks.clock()
            while n < ROUNDS and (n == 0 or self.clock() - began <= MOST_S):
                n += 1
                task.catching = "正在飞过去"
                why = self._beside(port, place)
                at = None if why else port.seen(mark["id"], since=since)
                if why == PAUSED or work.AWAY in why or at is None and _paused(task):
                    self._wait(port)
                    since = port.marks.clock()          # 暂停的时候他可能自己去抓了：以前看到的不算
                    if again:
                        again, n = False, n - 1
                        continue
                    why = PAUSED
                if at is None:
                    if self.its:                        # 等的是旁边另外那只的，照旧说「旁边还看到过」：没标记不等于它没了
                        self.one = replace(self.one, how="left", why=capture_hands._full(why or "飞过去没再看到它"))
                    self.tired += not self.tried and why != PAUSED
                    return
                self.its, (roam, why) = True, port.room(at)
                if why := self._not_now() or why:
                    self.one = replace(self.one, how="left", why=why)
                    return
                if not hunt_loop.is_off(hunt_hands.STATE, region, at, _wall()):
                    if not hunt_loop.shut_off(hunt_hands.STATE, region, at, _wall()):          # 抓一半它变成敌人，反复打奇波的时候会把它当普通的打死
                        self.one = replace(self.one, how="left", why="有一样记录没存下来，怕软件以后误打了它，这只先不抓。")
                        return
                    self.sealed.append(at)
                try:
                    end = self._throw(mark, port, at, roam)
                except work.Away:                       # 拿起快手以前他就切走了，一个键都没按过
                    self._wait(port)
                    since = port.marks.clock()
                    if not again:
                        raise
                    again, n = False, n - 1
                    continue
                paused = end.how in ("left", "escaped") and ("按了暂停" in end.why or work.AWAY in end.why or _paused(task))          # 瞄着的时候切走，和按了暂停一样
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
                if end.thrown or end.stirred:
                    port.run_off()
                place = at
                if paused and not end.unsure:           # 卡已经飞出去的不重来
                    if not again:
                        return
                    again, n = False, n - 1
                elif end.how != "escaped":
                    if self.one.how == "left" or not self._another(mark, port, at, end.others):          # left 的缘故里本来就写着旁边还有
                        return
                    self._done(self.one)                # 旁边另有一只，说成另外一条，不能跟着「抓到了」「你点过名」一起没了
                    self.one, self.its = replace(self._as(mark), name="", why="旁边还看到过一只特殊奇波，没有再去。"), False
                    if end.how not in ("caught", "gone"):           # 点过名的、说不准抓没抓到的还挡在那里，再去一回看到的也是它
                        return
            self.tired += not self.tried                # 两回都没认出它来

    def _another(self, mark, port, at, others):
        """旁边那几只，还有没有得替它另说一条的。小地图上另有一条标记的不算：没排过队的排上，轮到它自己再办。"""
        from src.kibo.kibo_marks import is_over
        for other in self.marks.marks(mark["region"]) if others else ():
            if other["id"] == mark["id"] or is_over(other) or dist(port.place(other)[:2], at) > hunt_hands.SAME_M:
                continue
            others -= 1
            if other["id"] not in self.met:
                self.met.add(other["id"])
                self.queue.append(other)
        return others > 0

    def _throw(self, mark, port, at, roam):
        """动手的那一段。回来的先记进 self.one，再做别的。"""
        before, self.touched, self.out, self.task.catching = self.touched, True, False, "正在用星结卡抓"           # 没回来之前先当碰过了：中途断了也不会放开那里
        try:
            end = capture_hands.for_route(port.hands, self.purse, mark["id"], at, mark["region"], around=port.around(at),
                                          diary=capture_hands._Page(self.record), halt=self._beat, roam=roam)
        except LaunchPaused:
            raise
        except work.Halted:                         # 拿不起快手：一个键都没按过
            self.touched, self.out = before, True
            raise
        found = bool(end.code or end.thrown or end.stirred or end.how != "escaped")            # 一眼都没认出它来的，还算没走到跟前：连着几只都这样，后面的就不去白花时间了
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
