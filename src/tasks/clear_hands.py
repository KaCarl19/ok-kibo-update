"""捡蛋、捡宝箱的时候被普通奇波缠上：先把它们打掉，走回原地再捡。打不得的走开，过一会儿再来一次。约定见 docs/spec/eggs.md「被奇波缠上」。

只打已经顶着血条、追着人咬的小怪，没招惹过的不去惹。特殊奇波、精英、首领、宝箱怪、等级高太多的，一刀不挥。
打的那一套和群落循环是同一个（battle/play.py 的 Play、hunt_hands 的端口）：键鼠只从快手出去，这里不导入输入库，也不直接叫输入助手。
"""
from __future__ import annotations

import logging
import math
import time
from functools import partial
from math import dist
from types import SimpleNamespace

from src.kibo import chest_book, consent, egg_pick, hunt_plan, server_trial
from src.kibo.channel import work
from src.kibo.game_launcher import LaunchPaused
from src.kibo.hunt_loop import Rules
from src.kibo.route import angle_diff, bearing
from src.tasks import hunt_hands, route_catch
from src.tasks.hunt_hands import ASIDE_M, ASIDE_S, CALM_S, ENOUGH, KIBO_OUT, OVER, PAUSED, SEEN_S, TURN_S, _paused
from src.tasks.KiboRouteTask import CLEAR, CLEARING

logger = logging.getLogger(__name__)
MOST_S, MOST, FIGHTS = 30., 5, 2            # 一场最多打多久（从开始看算起）、最多打倒几只；同一处最多打几场
BEAT_S = .3                                 # 打一小段看一次还该不该打
BACK_M, WALK_M, STEPS = 1.2, 15., 5         # 离原来站的地方这么近就算走回来了；最远走多远；最多走几段
MIMIC_M = 60.                               # 今天在这么近的地方跳出来过宝箱怪的，不打：说不准追过来的是不是它
TAPPED_S = 6 * 3600.                        # 按过 F、没开到箱子的地方，这么久以内都当宝箱怪还在：两张图走完、再补一圈也用不了这么久
MIMIC_NAME = "宝箱怪"
BESET, PAUSE = "被奇波缠住了，没捡成", "刚才停过，从头再来"            # 停过：按了暂停，或者自己的桌面上他切走过
SPECIAL, MIMIC, HURT = "special", "mimic", ("downs", "retreat")
DONE = "won", "fled", "none"                # 没有谁再顶着血条：打掉了、跑远了、本来就没有
SAYS = {**OVER, "elite": "有精英怪这类打不得的", MIMIC: "说不准是不是宝箱怪", "many": f"打倒 {MOST} 只了还有", "again": f"打了 {FIGHTS} 场又来", "off": "这一趟不再打了", "taken": "你收回了同意，或者关掉了这一样",
        "downs": "队里有人倒下了", "retreat": "血太少了", "timeout": "半分钟没打完"}


class Beset(egg_pick.Miss):
    """被缠着，没有打，或者没打掉。again 是假的：不当场再试，一圈里别的都去过了再来一次；是真的：马上重来，不占试几回的名额。"""

    def __init__(self, why, state=chest_book.FAILED, again=False):
        super().__init__(why, extra=again)
        self.state, self.again = state, again


class Record(hunt_hands.Record):
    """打缠上来的那几场的记录：clear.md 给人看，clear.jsonl 找毛病用。"""
    stem = "clear"


class Guard:
    """一趟一个：每张图一个端口；有人倒下、血太少以后，这一趟不再打（off 写着为什么）。"""

    def __init__(self, nav):
        self.nav, self.ports, self.off, self.began = nav, {}, "", None


def pauses(task):
    """按过几回暂停、最近一回是几时，自己的桌面上切走过几回。首页的「暂停」停的是任务，旧界面运行栏的停的是整个软件，各记各的。
    变了，就是中间停过：不管继续了没有、回没回来，前面看清的都不作数。"""
    return vars(task).get("_pauses", 0), getattr(task.executor, "pause_start", 0), vars(task).get("_aways", 0)


def tapped(task):
    """按过 F、没开到箱子的那几处：{(图, 编号): (底图横, 竖)}。跳出来的可能是宝箱怪，记在任务上（chest_hands._fetch）。"""
    now = time.monotonic()
    return {key: (x, y) for key, (x, y, at) in vars(task).get("_chest_pressed", {}).items() if now - at < TAPPED_S}


def allowed(task):
    """现在许不许还手：开关开着、点过头。每打一小段都问，收回了马上停手。外服、游戏文件像外服的一律不还手，以前在国服点过的头不算。"""
    return not server_trial.foreign(task) and task.config.get(CLEAR) is True and consent.given(*CLEARING)


def ready(task, nav, state, region):
    """去捡以前先造好：地形、领地要读盘，被咬着再读就晚了。开关关着、没点过头的不造；造不成也只是不打，照旧捡。"""
    if task.config.get(CLEAR) is not True or server_trial.foreign(task):
        return
    if not consent.given(*CLEARING):                # 以前只点过「捡蛋」「捡宝箱」的：不拦着，照旧捡，只是不还手
        task.log_info("这一趟被奇波缠上不还手，照旧捡。想让软件先打掉它们，在「每天刷新」点「看说明」")
        return
    if (guard := vars(task).get("_clearer")) is None or guard.nav is not nav:
        guard = task._clearer = Guard(nav)
    if region in guard.ports:
        return
    try:
        guard.ports[region] = ClearPort(task, nav, state, region, guard)
    except ENOUGH:
        raise
    except Exception:
        logger.warning("打缠上来的奇波要用的资料没读成，这一趟碰到了不打", exc_info=True)


def clear(eyes):
    """eyes 是 _EggHands 那一双，人已经下了坐骑、站在要捡的东西旁边。
    没有被缠上、说不准、不管这一样的，返回假，照旧捡。打掉了、也走回原来的地方了，返回真。
    打不得、没打掉的先走开，抛 Beset；打掉了、走不回来的也抛，马上重新飞过来。打到一半手被收走了（付费的字、助手断了）整趟停。"""
    guard = vars(eyes.task).get("_clearer")
    port = guard.ports.get(eyes.region) if guard is not None and guard.nav is eyes.nav else None
    if port is None or not allowed(eyes.task) or eyes.beset() is not True:
        return False
    return port.clear(eyes)


def step_back(eyes):
    """外服：被奇波缠上了、看不清有没有被缠上，都不捡，抛 Beset，下一处先传送走。清清楚楚没有谁在打，返回假，接着捡。"""
    if (bitten := eyes.beset()) is False:
        return False
    eyes.task._backfill_relocate = True
    raise Beset(BESET if bitten else "看不清有没有奇波在打，没有捡")


class ClearPort(route_catch.RoutePort):
    """群落循环的端口，只留打、跑开、收奇波、走几步这几样。一张图一个。"""

    def __init__(self, task, nav, state, region, guard, *, hands=None, wings=None, senses=None, marks=None, clock=time.perf_counter):
        self._bare(task, nav, state, None, region, "把缠上来的奇波打掉", record=None, hands=hands, wings=wings, senses=senses, marks=marks, clock=clock)
        self.guard, self.told, self.level = guard, hunt_hands._told(), hunt_hands.team_level()
        self._know()
        self.number, self.name, self.room = 0, "", MOST
        self.stood, self.aim_at, self.low, self.pauses = None, -math.inf, 0, None          # low：连着几回看到在场的人血太少；pauses：动手以前停过几回
        self.loop.spot = None

    def clear(self, eyes):
        """打掉了、走回来了返回真；一刀没挥、手就拿不起来的返回假，照旧捡；别的抛 Beset。"""
        from src.kibo.map_service import MapService
        task, why, cut, back = self.task, "", "", False
        eyes.fought, eyes.strayed, eyes.stood = eyes.fought + 1, True, None
        self.name, self.pauses = eyes.place, pauses(task)
        self._renew()                                                               # 飞过来的那一程自己等过他，不算又切走
        self.off_at, self.aim, self.aim_at = self.clock(), None, -math.inf         # 刚下的坐骑：定位那边还说骑着也当站着
        self.stood = self._at()
        self.loop.spot = None if self.stood is None else SimpleNamespace(stands=((*self.stood, None),))        # 只在原地附近打
        self.record = Record(task._recorder.folder, clock=self.clock)
        self.guard.began = self.record.began = self.record.began if self.guard.began is None else self.guard.began       # 一趟里几场的图按时刻起名，别互相盖掉
        try:
            with MapService.icons_only():
                held = self._take_up()              # 先拿快手。拿不起来的（游戏被盖住、输入助手旧了、正断着）
                why = self._not_these(eyes, not held)
                if held and not why:                # 和不还手一样照旧捡：什么都还没动，不为这个让整趟停下、整晚白等
                    self.record.say(f"没有还手：{held}")
                    task.log_info(f"被奇波缠上了，没能还手，照旧捡：{held}")
                    eyes.fought, eyes.strayed = eyes.fought - 1, False
                    return False
                if not why:
                    eyes.say("被奇波缠上了，先把它们打掉")
                    why = self._fight()
                if why:
                    self.record.say(f"{self.name}：{SAYS.get(why, why)}，走开")
                    self._leave()
                if self.fight is not None:
                    why = SPECIAL if self.fight.lookout.sure else why
                    cut = self.quick.stopped()
            self._put_down()
            back = not why and not cut and self._walk_back()
            eyes.strayed = not back
            self.record.row(cleared=not why, why=why, cut=cut, back=back)
        except LaunchPaused:                        # 号被退出来了，也是 Halted：一个键都不许再发
            raise
        except work.Halted as halt:                 # 收奇波的时候被叫停、按了暂停
            cut = str(halt)
        finally:
            self._put_down()
            self.record.close()
        if cut:
            self._cut(eyes, cut)
        if not why and back:
            return True
        if why == "retreat":
            self.task._backfill_relocate = True     # 用一次传送点血就满（2026-12-31 实机）：下一程先传送，别带着这点血接着去捡
        if why in HURT and not self.guard.off:
            self.guard.off = SAYS[why]
            task.log_info(f"{SAYS[why]}。这一趟再被奇波缠上，只躲开，不打了。", notify=True)
        here = self._here()
        task._face_first = here is None or hunt_plan.flat(self.data, here)          # 跑过一阵，身子和镜头不在一个方向：召坐骑以前先对齐
        if not why:
            raise Beset(egg_pick.STRAYED, again=True)
        if why == SPECIAL:
            raise Beset(egg_pick.SPECIAL, chest_book.UNSURE)
        raise Beset(f"{BESET}（{SAYS.get(why, why).rstrip('。')}）")

    # ---- 打不打 ----

    def _not_these(self, eyes, able=True):
        """动手以前就看得出不该打的，返回为什么，能打是空串。able：快手拿起来了没有，没拿起来的只看要不要躲开。"""
        if self._special_near():
            return SPECIAL
        if self._mimic_near():
            return MIMIC
        if not able:
            return ""
        if self.guard.off:
            return "off"
        if eyes.fought > FIGHTS:
            return "again"
        return "" if self._kibo_in() else KIBO_OUT         # 自己的奇波在外面会接着打，手停了它停不下来

    def _special_near(self):
        """一分钟里看准过一只特殊的、就在附近。打起来以后小地图上的图标不亮，只能翻刚才的标记。认不出自己在哪的当它在。"""
        now = self.marks.clock()
        recent = [mark for mark in self._today() if now - mark["last"] <= SEEN_S]
        return self.told() or bool(recent) and (self._at() is None or self._near(recent) is not None)

    def _mimic_near(self):
        """会不会是宝箱怪。它的血条和别的小怪一样，也没有名字，只能照地方认：刚从一只旁边走开、还没飞走，或者今天在附近按出来过（没看清开没开的也算）。
        账上不一定有：按完被暂停的不记，过了凌晨 4 点是一张白纸，所以按过的几处另记在任务上（tapped）。"""
        if vars(self.task).get("_chest_mimic"):
            return True
        here = self._at()
        if any(region == self.plan.region and (here is None or dist(self.data.world(*at), here) <= MIMIC_M) for (region, _), at in tapped(self.task).items()):
            return True
        return any((one.state == chest_book.MIMIC or one.why.startswith("按了")) and (here is None or dist(self.data.world(one.x, one.y), here) <= MIMIC_M)
                   for one in chest_book.known(self.plan.region))

    def _fight(self):
        """打到没有谁顶着血条为止。打掉了返回空串，不然是为什么停的（SAYS 里的，或者直接给用户看的话）。"""
        wings = self.wings()
        wings.forward(.1)                           # 身子转到镜头那边，箭头才作数：背后有没有坎要照它问
        wings.sleep(CALM_S / 2)
        self._awake()
        self.aim, self.aim_at = self.state().heading, self.clock()
        fight, self.low = self.fight, 0
        while fight.end is None:
            self.task._stall.beat()
            fight.strike(BEAT_S)
            if fight.end is None and (why := self._too_much(fight)):
                fight.cease()
                return why
        return "" if fight.end.why in DONE and not fight.chased() else "elite" if fight.end.why in DONE else fight.end.why

    def _too_much(self, fight):
        """打着打着才看出来不该接着打的。"""
        if not allowed(self.task):
            return "taken"
        if any(one.rare for one in (*fight.tally.rows, *fight.heads.all)):          # 头上看到过 SPECIAL，哪怕只有一眼
            return SPECIAL
        if any(MIMIC_NAME in (head.name, head.named) for head in fight.heads.all):
            return MIMIC
        if fight.chased():                          # 精英、飞在天上够不着的、一直看不清的：Play 自己一刀不挥，可它们咬着人，留下来就是挨打
            return "elite"
        self.low = self.low + 1 if fight.blood is not None and fight.blood < 100 * Rules.hp_floor else 0        # 和群落循环停下来等人补血的是同一条线
        if self.low > 1:
            return "retreat"
        return "many" if fight.tally.kills >= MOST and fight.foes else ""

    def _awake(self):
        """从被缠上到现在按过暂停的，不管继续了没有，都从头来：停着的时候他可能挪了人、转了镜头，刚才认的方向不作数。"""
        if _paused(self.task) or pauses(self.task) != self.pauses:
            raise work.Halted(PAUSED)

    def _take_up(self):
        if why := self._grab():
            return why
        self.number += 1
        at = self.stood
        self._square_up(minutes=MOST_S / 60, roused=True, clear=None if at is None else self._clear, homes=() if at is None else (partial(self._ahead, at),))
        return ""

    # ---- 走开、走回来 ----

    def _leave(self):
        """只跑不打，跑到没有人追，好上坐骑。没甩开的，下一程先传送：打着的时候坐骑召不出来，大地图照样开得了。"""
        away = self.fight is not None and self.fight.retreat(self._run_s())
        if not away:
            self.task._backfill_relocate = True
        self.record.row(away=away)

    def _walk_back(self):
        """走回开打以前站的地方，到了返回真。太远、隔着坎、认不出位置的不走：重新飞过来就是。"""
        wings, there = self.wings(), self.stood
        for left in reversed(range(STEPS + 1)):
            here = self._here()
            if here is None or there is None:
                return False
            self._awake()
            if (far := dist(here, there)) <= BACK_M:
                return True
            if not left or far > WALK_M or not hunt_plan._walkable(self.data, here, there, self.land.shut):
                return False
            wings.forward(.1)                       # 打完镜头和身子不在一个方向，小地图箭头跟着身子：先对齐再照它转
            wings.sleep(CALM_S)
            if (heading := self.state().heading) is None:
                return False
            self._awake()
            wings.turn(angle_diff(bearing(*self.data.pixel(*here), *self.data.pixel(*there)), heading))
            wings.sleep(TURN_S)
            self._awake()
            wings.forward(min(1.5, ASIDE_S * far / ASIDE_M))
            wings.sleep(CALM_S)
        return False

    def _cut(self, eyes, why):
        """快手说不许再动了。按了暂停的等他继续，自己的桌面上切走的等他回来，这一处从头来；点了停止的在等的时候就抛出去；
        别的（付费的字、助手断了、游戏被盖住）整趟停。"""
        self.task._backfill_relocate = True         # 停在半路，或者他动过手：先传送走再说
        paused = _paused(self.task) or "暂停" in why or work.AWAY in why
        eyes.sleep(.1)
        if paused or pauses(self.task) != self.pauses:          # 捡宝箱的在上面那一句就抛出去了
            eyes.fought -= 1                        # 没打完，不占同一处最多打几场的名额
            raise Beset(PAUSE, chest_book.UNSURE, again=True)
        self.task._run_summary.stop(why)
