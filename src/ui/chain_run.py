"""挂机单子怎么往下走：到点开始，一样接一样，没人在的时候自己想办法，实在不行停下来等他，做完倒数关机。约定见 docs/spec/chain.md。

全软件一份，用 runner() 拿，换语言重建主窗口也还是它。跟着外壳的拍子走（Shell.beat），自己不开定时器、不开线程、不按键。
关掉重开、接着做的那一头只用三样：snapshot() 存、resume() 读回来、fresh_start() 整套重开。
开始走 chain_kinds.KINDS，停止走 actions.stop_all，关机走 power.shut_down；说的话都从 texts 取，页面只照 look() 画。
"""
from __future__ import annotations

from collections import namedtuple
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
import logging
from math import ceil, isfinite
import time
import uuid

from src.kibo import account, capture_plan, chain, guard11, kicked, list_cards, pause_notice, plain_words, power
from src.kibo.chain import CATCH, CHEST, DONE, EGG, FAILED, HALTED, HUNT, NEXT, PART, RUN, SKIPPED, WAIT, Done, Report
from src.kibo.chain_laps import LEAST_S, Laps, met_once
from src.kibo.records import BEIJING
from src.kibo.run_index import day_of
from src.ui import actions, chain_kinds as kinds, hunting
from src.ui.chain_kinds import KINDS, SOON, TRIED, Rest
from src.ui.texts import t
from src.ui.ui_state import Button as Press

logger = logging.getLogger(__name__)
GAP_S = 3.                             # 一样停好以后隔这么久开始下一样
BEGIN_S = 20.                          # 叫了开始，这么久还没见它动起来，就是没开始成
SOON_S = 180.                          # 软件正忙、资料正在展开的，等它这么久
HELD_S = 300.                          # 反复打奇波自己停下来等人（血太少、有个窗口不敢点），没人理等这么久，收尾做下一样
COUNT_S, AGAIN_S = 120., 30.           # 关机以前倒数多久；剩这么久再弹一次
SETTLE_S, CLOSE_S = 30., 20.           # 等统计传完、等游戏关掉，各最多多久
# ---- 没人在的时候自己想办法 ----
TRIES = True                           # 总开关。False 就照老规矩：做不下去就停着等他
# 停下来的缘故（plain_words.CASES）分三类：全停，一下都不再试；这一样自己的事，换下一样；别的过会儿也许就好，自己再试
HALT = frozenset("kicked barred".split())
SKIP = frozenset("hungry mount portal stuck lost other".split())
RETRY = frozenset("keys deaf setting upkeep here update popup covered dropped manual nogame desk pc busy card garden".split())
WHOLE = HALT | RETRY | {"mount", "hungry"}           # 老规矩里停着等他的那几种，TRIES 关掉才用
FED = "hungry", "mount"                # 坐骑的事要他去喂、去换，回头补也没用
NEVER = "out", "risk"                  # 开始以前差的这两样，一律全停：号被退出来了、风险的勾没了
WAITS_M = 1, 5, 0, 10, 30              # 第几回隔几分钟，后面都照最后一个。0 是整套重开
SLOW = "login",                        # 只能等他来登的，每 30 分钟看一眼
CLEANS = "paid", "hung"                # 不用等，马上整套重开
NO_CLEAN = frozenset("here nogame setting pc busy owner renew taken left stopped unopened login lacks upkeep who".split())        # 重开也没用的，或者是有人正用着的
CLEAN_S, CLEAN_MOST, CLEAN_FEW, CLEAN_H = 120., 3, 2, 6        # 叫了重开等它这么久；一张单子最多几次；这几小时里最多几次。和 guardian 的 ASK_MOST、ASK_FEW 一样
SPAN_H = 12                            # 单子的时间：照估的 1.5 倍，不到这么久的算这么久。自己想办法想到这时候为止
LEFT_H = 1.5 * chain.MOST * chain.HOURS[-1]      # 接着做的时候，存着的那个「还剩多久」再怎么写也不会比这长
IDLE_S, STILL_MOST = 1800., 3          # 这么久一点进展都没有就叫停；连着几回都这样，放下它
EXIT_S, CLOSING_S = 180., 1500.        # 叫停以后这么久还没停好，整套重开；反复打奇波正在收尾的多等一会儿：传送走 5 分钟、调等级 3 分钟、换编队两回 14 分钟（hunt_loop.JOBS）
ASLEEP_S = 60.                         # 两拍隔了这么久，是电脑睡过去了，不是没进展
LONG, GUESS_M = 3, 60                  # 做满估计时间的几倍收掉；估不出来的照几分钟估
EARLY_M, EARLY_MOST, REST_M = 15, 3, 10        # 反复打奇波：还差这么多分钟以上停的算提前收工（短的按时长一成，_early_m）；连着几回一只没打倒就放下；歇多久
SHORT_M, SHORT_MOST = 20, 4            # 打倒过，可是打不到这么多分钟就停的，满几回先做别的：不然能占掉一整夜
ROUNDS, BREAKS = 6, 2                  # 走到头以后一样最多补几回；软件连着几回断在同一样上、中间一点进展都没有，就放下它
BACK_S = 60.                           # 软件重新打开以后，倒数这么久才接着做：他在跟前的话，来得及点「算了」
GIVES, GIVE_M = 2, 5                   # 单子走到头了，世界等级、编队还欠着没调回去：最多回去几趟；没成的隔几分钟再去
ODD_S = 10.                            # 正做着的时候自己这一拍连着出错这么久，才动手
HERE_S = 60.                           # 用自己的桌面，这么久以内有人动过鼠标键盘，先不动手
TOLD_MOST = 6                          # 小结里摆最近几回
ROWS_MOST = 60                         # 循环做了好几天的，摆最近这么多行，更早的写在日志里
LOOK_S = 60.                           # 做着的时候隔这么久看一眼标出了哪几只特殊的：过了凌晨 4 点标记就换一批，等做完再看就没了
PUT_BY = 8                             # 循环的，同一样连着自己试了这么多回（两个钟头上下）还不成，先放下做别的，下一遍再来
STAYS = "twice", "early", "give", "redo", "hung", "paid", "who"        # 这几种不是哪一样做不成，不照上面那条放下
PURSE_S = 5.                           # 还能用几张，隔这么久翻一次账
WIND_S = 1800.                         # 到了他定的时间，收尾最多收这么久
HIS = "先去扫图", "好，这次不开始", "特殊奇波处理完了"        # 反复打奇波照他选的收工的，不算提前
# 反复打奇波停下来问的，没人在的时候怎么答。不在里面的不猜，叫它收尾
ANSWERS = {"yours": "先不管它", "off": "还在，或者不知道", "switch": "不切，就在这一档处理", "keep": "调回去"}
WAITING, WORKING, LEAVING = ("armed", "rest"), ("gap", "doing", "retry"), ("count", "settle", "closing")          # rest：循环的，这一遍做完了，歇着等下一遍
ON = (*WAITING, *WORKING, "stuck", *LEAVING, "off")
MOVING = (*WORKING, *LEAVING, "off")   # 正往下做着，或者正要关机
FULL_TIME = "到了你设的时长"            # 流程打满时长收工，总结里有这一句（hunt_loop._p_travel，测试会对）
USED = "busy", "owner"                 # 没做下去是因为有人正用着软件，不算出错
NOT_WENT = "不捡了", "没有去捡", "中途停下了", "第一次要你点头"           # 捡蛋、捡宝箱一处都没去、也不是今天没有的：任务照样说做完了，话里有这几个字（KiboRouteTask，测试会对）
ACCOUNT, SPECIAL = "account", "special"          # 也是全停，存盘里 halted 写的就是它们：换了游戏号，等他；眼前有一只特殊奇波，他说好了自己来
WHO = "who"                            # 认不出现在开着的是哪个号。不算全停：隔着时间再认
Cut = namedtuple("Cut", "how why then at")             # 我们叫停的：算做成什么样、为什么、停好以后（next 下一样，later 下一样、走到头再补一回，again 再来，early 歇一阵接着打，day 先去做新一天的、回头接着打，halt 停下来等他）、几时叫的
WAITS = *USED, *HALT, "guard11", "title", "out", "taken", "risk", "paid", ACCOUNT          # 停着非要他来不可的：勾了「没做完也关」也不关机


def touched_s() -> float:
    """鼠标键盘最近一次有动静，到现在几秒。问不出来（那边给的是 0）当没人：不能因为它一晚上不动手。"""
    try:
        from src.kibo.camera_agent import _touched_s
        return _touched_s() or float("inf")
    except Exception:
        return float("inf")


def _frozen(one):
    """存成 JSON 以后 tuple 都变成了列表，里面套着的也要变回来。"""
    return tuple(map(_frozen, one)) if isinstance(one, list) else one


@dataclass
class Part:
    """一样做到哪了。停过再来、软件关掉再开，都照它接着做。"""
    rest: Rest = Rest()
    spent: int = 0                     # 停下来以前，前面已经真做了几分钟、找到几只、打倒几只
    base: int = 0                      # 这一轮开始的时候 spent 是几：做得太久放下、走到头又来补的，时间重新给
    got: int = 0
    killed: int = 0
    stops: list = field(default_factory=list)            # 中间停过几回，各为什么
    early: int = 0                     # 提前收工，连着几回一只没打倒
    short: int = 0                     # 打倒过，可没打满 SHORT_M 分钟就停了几回
    still: int = 0                     # 没进展，连着几回
    breaks: int = 0                    # 软件断在它上面，连着几回
    rounds: int = 0                    # 走到头以后补过几回
    marks: set = field(default_factory=set)              # 走到过哪些地方。停过再来的，要比上回走得远才算有进展
    day: str = ""                      # marks 是哪个游戏日的。过了凌晨 4 点换一批、从头来，走过的地方重新算
    again: bool = False                # 没做成，走到头还要回来补
    gives: int = 0                     # 为了把世界等级、编队调回去，回去过几趟
    kept: dict | None = None           # 正为这个回去的：原来记好的那一行（Done）。活早做过了，回来照原样写
    no: int = 0                        # 是他排的那张单子上的第几样，从 0 数。循环的时候这一遍的先后会换
    lap_day: str = ""                  # 最近一次开始是哪个游戏日（chain.day_at）：4 点整就换，做的是新的一批
    at: str = ""                       # 头一次几时开始的，写进小结
    lap: int = 0                       # 头一次开始是第几遍：打到一半放着、过了 4:05 才接着打完的，还是原来那一遍
    met: dict = field(default_factory=dict)              # 碰到的特殊奇波：标记的编号 → (怎样了, 像是哪种, 在哪, 哪个游戏日)
    cards: int = 0                     # 停下来以前，前面用掉几张星结卡

    mark_only: str = ""           # 版本更新后没再点头，不发用卡凭证，小结里也写清

    def row(self) -> dict:
        return {**asdict(self), "marks": [list(mark) for mark in self.marks]}

    @classmethod
    def of(cls, saved) -> "Part":
        rest = saved["rest"]
        if not all(type(saved.get(key, 0)) is int and saved.get(key, 0) >= 0 for key in ("spent", "base", "got", "killed", "early", "short", "still", "breaks", "rounds", "gives")):
            raise ValueError("有几个数不对")
        return cls(**{**saved, "rest": Rest(**{**rest, "regions": tuple(rest["regions"])}), "stops": list(saved["stops"]), "marks": {_frozen(mark) for mark in saved["marks"]}, "met": {str(id): tuple(one) for id, one in (saved.get("met") or {}).items()}})


@dataclass(frozen=True)
class Row:
    """单子上的一样，画成一行。"""
    name: str
    state: str = "next"                # done、failed、skipped、halted、doing、stuck、next；tried 不是单子上的，是自己想过的一回办法
    note: str = ""


@dataclass(frozen=True)
class Now:
    """这一刻单子怎样了，页面和首页那一小块照它画。"""
    state: str = "idle"                # idle 没有单子在做；armed 等到点；rest 循环的，歇着等下一遍；gap、doing 正在做；retry 停了一下，等着自己再试；stuck 停下来等他；count、settle、closing、off 要关机；over 刚做完，还没点「知道了」
    title: str = ""
    line: str = ""
    rows: tuple = ()
    presses: tuple = ()                # ui_state.Button，第一个最要紧
    tone: str = "text"                 # 标题的颜色

    @property
    def on(self) -> bool:
        return self.state in ON

    @property
    def moving(self) -> bool:
        """正一样接一样往下做，或者正要关机。等着到点的、停下来等他的不算：这会儿没在做什么，他可能就在跟前。"""
        return self.state in MOVING


# ---- 几点怎么说 ----
def when_words(when: datetime, now: datetime | None) -> str:
    """「明天凌晨 4:05」。电脑的时区不是北京时间的，两个都写。now 是 None 就写几月几日：已经过去的、存着以后再看的，说今天明天就不对了。"""
    there = when.astimezone()
    day = t("chain.date", month=when.month, day=when.day) if now is None else t(f"chain.{chain.day_of(when, now)}")
    said = t("chain.when", day=day, part=t(f"chain.part_{chain.part_of(when)}"), time=f"{when.hour}:{when:%M}")
    return said if there.utcoffset() == when.utcoffset() else t("chain.when_two", when=said, there=f"{there.hour}:{there:%M}")


def left_words(seconds: float) -> str:
    """「3 小时 12 分」。不满一分钟的算一分钟：写 0 分像是到了没动。"""
    minutes = max(1, ceil(seconds / 60 - 1e-6))
    hours, minutes = divmod(minutes, 60)
    return t("chain.left_min", n=minutes) if not hours else t("chain.left_hour", h=hours) if not minutes else t("chain.left_both", h=hours, n=minutes)


class Runner:
    """state 见 Now。host 是外壳（shell_chain.Chained），要它做的只有：window、chain_tell(一句话, 按钮)、chain_keep(记下来的几样)、chain_save()、chain_settled()、chain_leave()。"""

    def __init__(self, clock=time.monotonic, now=lambda: datetime.now(BEIJING)):
        self.clock, self.now, self.host = clock, now, None
        self.report = None                     # 最近做完的那一张，点了「知道了」就没了
        self.restart = None                    # 整套重开找谁：(缘故) → 真的动手了没有。外壳接上（chain_guard.Keep.fresh），没接的直接再试
        self._clear()

    def _clear(self) -> None:
        self.state, self.plan, self.alarm = "idle", chain.Plan(), None
        self.rows, self.i, self.parts = [], 0, []
        self.id = ""                           # 这一张单子的编号，存着的那份认它
        self.began = ""                        # 几时开始的，北京时间，写进小结
        self.who = ""                          # 给哪个号定的，几位编号（account.proven）。空的是还没认出来：先认准的是谁就是谁
        self.sight = kicked.Sight()
        self.opening = False                   # 正在叫手上这一样开始，state 还没改过来
        self.shown = ""                        # 「现在开着的是另一个号」那句话里写的是哪个。他看过它再点「接着做」，才改成给它做
        self.waived = False                    # 认不出是哪个号，他看过那句话、说就照现在这个做。认出来了就不算了
        self.reasked = False                   # 认不出来的，这一回叫过重新认了
        self.him = False                       # 正要开始的这一样是他当面点的
        self.why = ""                          # 停下来等他是为什么，或者到点了还没开始成是为什么
        self.ready = 0.                        # gap：最早几时开始下一样
        self.soon = None                       # 从几时起一直在等「过会儿就好」的那几种
        self.key = ""                          # why 是哪一种：上面那几张表里的，或者 chain_kinds.Trouble 的编号
        self.at = 0.                           # 这一样几时开始的
        self.seen = False                      # 见它动起来过
        self.ours = None                       # 我们自己叫的那次停止的时刻
        self.heard = actions.stopped_at(), actions.backed_out()
        self.cut = None                        # 我们叫停的，Cut
        self.held = None                       # 反复打奇波自己停下来等人，从几时起
        self.left = False                      # 那只答过「先不管它」了，流程一放手就收尾
        self.failed = 0                        # 连着几样没做成
        self.until = 0.                        # 关机那几步各等到几时
        self.told = False                      # 剩 30 秒那一次弹过了
        self.end = "done"                      # 整张怎么结束的，chain.ENDS 里的
        self.last = None                       # 这一样还在做的时候最后一眼的 Facts：他按停止以后，找到几只照它写
        self.quitting = False                  # 他点了「不做了」，等手上这一样停好
        self.kills = None                      # 反复打奇波：头一眼看到已经打倒几只。上回断了接着打的，前面那些不算这一回的
        self.most = 0                          # 打倒的最多数到几只。会往回改，改回去再数上来的不算新的
        self.tries = 0                         # 连着自己试了几回，有进展就从头数
        self.rescues = []                      # 一共试过的，一回一句，写进小结
        self.limit = float("inf")              # 自己想办法想到几时为止，单调时钟
        self.clean = False                     # 叫了整套重开，正等它
        self.cleans = []                       # 整套重开过几次，各是几时（北京时间）
        self.paid = 0                          # 碰到过几回付费画面
        self.eyed = self.moved = 0.            # 上一眼、上一次有进展是几时
        self.flying = False                    # 过了打开游戏那一段
        self.cap = 0                           # 这一样最多做几分钟
        self.work = 0.                         # 这一样真做了几秒：开游戏的、他按着暂停的、等他来抓的、电脑睡着的都不算
        self.timed = None                      # 反复打奇波：头一眼看到流程自己的表走到几分钟。接着早先那一趟的，前面那些不算这一回的
        self.on_way = False                    # 整张单子有过进展没有
        self.odd_at = None                     # 自己这一拍从几时起一直出错
        self.back = False                      # 软件刚重新打开，正倒数着接着做
        # ---- 一遍一遍做的 ----
        self.whole = ()                        # 他排的那张单子。plan.items 是这一遍还剩的先后
        self.laps = None                       # 循环的账（chain_laps.Laps），只做一遍的是 None
        self.time_up = float("inf")            # 循环到几时，单调时钟
        self.lap_at = float("-inf")            # 这一遍几时开始的
        self.yields = False                    # 歇完了要开始，他正用着自己的桌面：先让着他
        # ---- 用卡抓特殊奇波 ----
        self.nod = None                        # 整张单子点过的头（list_cards.Nod）。没点过、收回了、作废了的是 None
        self.nod_id = ""                       # 它的编号：作废以后，数用掉几张还要用
        self.nod_why = ""                      # 点过的头为什么没了
        self.purse = float("-inf"), (0, "")    # 上回翻账是几时：(还能用几张, 不能用是为什么)
        self.since = None                      # 手上这一样这一回是几时开始的，数碰到几只、用了几张从这里起
        self.looked = float("-inf")            # 上回看标出了哪几只是几时
        self.used = 0                          # 手上这一回用掉几张
        self.unseen = False                    # 选了「停下来等我」，碰到过一只特殊奇波，他还没来过
        self.marked = False                    # 反复打奇波：上一眼它手上那只，是今天早先就标过的
        self.unmet = None                      # 反复打奇波：头一眼看到流程记着几只「没人来、先放着」的。比它多了，就是这一回流程自己放下的
        self.stay = ""                         # 要关机的，后来没关：为什么，一句话
        hunting.answers.clear()

    @property
    def on(self) -> bool:
        return self.state in ON

    @property
    def item(self):
        return self.plan.items[self.i] if self.i < len(self.plan.items) else None

    @property
    def part(self) -> Part:
        return self.parts[self.i] if self.i < len(self.parts) else Part()

    def _stamp(self) -> str:
        return f"{self.now().astimezone(BEIJING):%Y-%m-%d %H:%M}"

    # ---- 他点的 ----
    def begin(self, plan, f, host, listed=None) -> tuple:
        """定下来，或者现在就开始。差什么就返回差什么（Trouble），什么都没定。
        listed：选了自动抓的，他刚看过、点了同意的那份清单（kinds.cards_list）。没有它的，选了也只记位置：不替他点头。"""
        if self.on:
            return ()
        if pause_notice.blocked("lists"):
            return kinds.Trouble("guard11", t("guard11.paused")),
        if short := (*kinds.troubles(plan, f, bool(plan.at)), *kinds.unset(plan, self.now())):
            return short
        nod = None
        if listed is None:
            plan = plan if plan.special != CATCH else replace(plan, special=chain.ON)
        elif (listed.cap, listed.each, listed.total, listed.until) != (plan.cap, min(plan.each, plan.total), plan.total, kinds.last_s(plan)) or plan.special != CATCH:
            return kinds.Trouble("cards", t("cards.changed")),
        else:
            try:
                nod = list_cards.give(listed, clock=self._wall)
            except capture_plan.Refused as why:
                return kinds.Trouble("cards", str(why)),
        self._clear()
        self.report, self.host, self.plan = None, host, plan if chain.OFF else chain.once(plan)
        self.parts, self.id = [Part(no=i) for i in range(len(plan.items))], listed.list if nod else uuid.uuid4().hex
        self.nod, self.nod_id, self.whole = nod, nod.id if nod else "", plan.items
        if plan.ends:
            self.time_up = self.clock() + (plan.ends - self.now()).total_seconds()
            self.laps = Laps(chain.work_day(chain.next_at(plan.at, self.now()) if plan.at else self.now()))
        self.him = not plan.at
        self.who = self._seen() or (nod.who if nod is not None else "")          # 点过用卡的头的，清单上写着是哪个号的：这会儿没认准，也是它的
        self._claim_task()
        if plan.at:
            self.alarm = chain.set_alarm(plan.at, self.now(), self.clock())
            logger.info("挂机单子定好了：北京时间 %s 开始，%s", f"{self.alarm.at:%m-%d %H:%M}", self._names())
        self.state, self.ready = "armed" if plan.at else "gap", self.clock()
        if not plan.at:
            self._start_off(f)
        power.stay_up(True)
        host.chain_keep(chain_on={"at": self._stamp(), "names": [kinds.called(one) for one in plan.items]}, chain_last=None)
        return ()

    def cancel(self) -> None:
        """不做了。正在做的停下来，等它停好。"""
        self.sight.finish()
        if self.state == "armed":
            self._over("stopped", "", quiet=True)
        elif self.state == "rest":
            self._over("stopped", "")
        elif self.state in LEAVING:
            self.keep_on()
        elif self.state == "doing":
            self.quitting = True               # 反复打奇波正在收尾的，再叫一次停就是马上放手，等级调不回去：所以另外记一笔
            if self.nod is not None:           # 头跟着单子作废，不等它停好
                list_cards.end(self.nod, t("chain.cards_over"))
                self._no_cards(t("chain.cards_over"))
            actions.press_stop()
            self.heard = self.heard[0], actions.backed_out()          # 本来就在收尾的也记着他点过（press_stop），quitting 已经管了，问话照旧替他答
        elif self.state in ("stuck", "retry"):
            self._note(FAILED, self.why)
            self._over("stopped", "")
        elif self.state == "gap":
            self._over("stopped", "")

    def skip(self) -> None:
        """跳过眼前这一样。反复打奇波的先收尾、把世界等级调回去。"""
        if self.state == "doing" and self.cut is None:
            self.unseen = False                # 人就在跟前
            self._cut(SKIPPED, "", t("chain.skipped"), soft=True)
        elif self.state in ("stuck", "retry") and self.item is not None:
            self._go_on()
            self._done(SKIPPED, self.why)

    def go_on(self) -> None:
        """停下来等他的，他弄好了：接着做停着的这一样。等着自己再试的，他说现在就试。"""
        if self.state in ("stuck", "retry"):
            now = self._seen()
            if self.key == ACCOUNT and now and now == self.shown:
                self._change_who(now)
            elif self.key == WHO and not now and not self.back:           # 刚重新打开、正倒数的，眼前写的不是那句话
                self.waived = True
            self._go_on()
            self.sight.lost = self.sight.waiting = False
            self.state, self.ready, self.him = "gap", self.clock(), True

    def _go_on(self) -> None:
        self.heard, self.failed, self.soon, self.shown = (actions.stopped_at(), actions.backed_out()), 0, None, ""
        self.tries = self.paid = self.part.breaks = 0          # 他来过了，从头试起
        self.limit, self.back = max(self.limit, self.clock() + SPAN_H * 3600), False
        self.unseen, self.stay = False, ""
        power.stay_up(True)

    def keep_on(self, why: str = "") -> None:
        """别关机。why：不是他点的「别关机」，是看出来有人在用，写给他看。"""
        if self.state in LEAVING:
            logger.info("他点了别关机，或者有人在用：%s", why)
            self._over(self.end, "。".join(filter(None, (self.why.rstrip("。"), why))), tell=False)
            self.stay = why

    def ok(self) -> None:
        """小结看过了。"""
        if self.state == "over":
            host = self.host
            self._clear()
            self.report = None
            host.chain_keep(chain_last=None)

    # ---- 每一拍 ----
    def beat(self, f) -> None:
        """f 是 ui_state.Facts，刚看完一眼就来叫。"""
        self.opening = False                                   # 上一拍叫开始的，不管成没成都过去了
        if not self.on or f is None or self.state == "off":
            return
        self._mind_nod()
        if self.since is not None and self.state != "doing":   # 软件断在半路、重新打开的：断的那一回用掉的卡、碰到的，从账上、从地图上补数
            self._bank()
        if self.state not in WAITING and self._stopped():      # 等着到点、歇着等下一遍的时候按停止键不算：那是他自己玩游戏顺手按的，要取消有按钮
            if self.state in LEAVING:
                return self.keep_on()
            if f.phase == "idle":
                return self._halted()
            hunting.answers.clear()                            # 他在，收尾时问的让他自己答
            return
        if self.state == "stuck":                              # 停着等他点，没有要做的。_stuck 是停下来那一下，不能每一拍都进
            return
        self._mind_who(f)
        if self.state == "stuck":
            return
        if self.laps is not None and not self.laps.over and self.clock() >= self.time_up and self.state in ("rest", *WORKING) and not self._waits(f) and not self._his_pause(f):
            self._wind_up()                                    # 正等他来抓的、他自己按着暂停的，先不动：等他弄完
        getattr(self, f"_{self.state}")(f)
        self.odd_at = None

    def broke(self, error, f=None) -> None:
        """自己这一拍出了错（外壳接住了叫过来）：以前单子就停在那里，一晚上白等。他按了停止的、停着等他的不动。"""
        clock = self.clock()
        if self.state not in (*WAITING, *WORKING, *LEAVING) or self.state not in WAITING and self._stopped() or self.state == "armed" and self.alarm.late(clock) < 0:
            return
        self.odd_at = clock if self.odd_at is None else self.odd_at
        if self.state in ("doing", "armed", "retry", *LEAVING) and clock - self.odd_at < ODD_S:          # 多半只是这一眼没看全。正等着再试的，别因为它从头等起
            return
        self.odd_at, before = None, self.state
        logger.error("挂机单子第 %d 样，自己这一拍一直出错：%r", self.i + 1, error)
        try:
            if before in LEAVING:                              # 关机那几步：弄不清关到哪了，不关
                return self._stay_on(t("chain.off_failed", why=t("chain.odd")), self.end)
            if before == "armed":
                self._start_off(None)
            if before == "doing" and f is not None and f.phase != "idle":
                if self.cut is None:
                    return self._cut(FAILED, t("chain.odd"), t("chain.asked_stop"), "again")
                return self._hung(f) if clock - self.cut.at >= self._exit_s(f) else None
            if before == "doing" and f is not None and self.seen and f.ending == "done":          # 事情做完了，只是说不出做成什么样：别再做一遍
                return self._done(*(FAILED, t("chain.odd")) if self.item.kind == HUNT and FULL_TIME not in f.told or self._never_went(f) else (DONE, t("chain.did")))
            self._rescue(t("chain.odd"), "odd")
        except Exception:
            logger.exception("挂机单子出错以后的收拾也出了错，过几分钟再来")
            self.state, self.why, self.key, self.ready = "retry", t("chain.odd"), "odd", clock + 300

    def _stopped(self) -> bool:
        """他自己按了停止，或者数着秒的时候反悔了。我们叫的、暂停太久没人理软件自己停的不算。"""
        stop, back = actions.stopped_at(), actions.backed_out()
        return stop not in (self.heard[0], self.ours) and not actions.nobody() or back != self.heard[1]

    def _halted(self) -> None:
        if self.state == "doing":
            self._note(HALTED, "", self.last)
        elif self.state in ("stuck", "retry"):
            self._note(FAILED, self.why)
        self._over("stopped", "")

    # ---- 等到点 ----
    def _armed(self, f) -> None:
        late = self.alarm.late(self.clock())
        if late < 0:
            return
        if late > chain.LATE_S:
            if not self.why:                                   # 一眼都没赶上：到点的时候电脑睡着了
                logger.info("挂机单子错过了，晚了 %.0f 秒", late)
                return self._stay_on(t("chain.missed_why", when=when_words(self.alarm.at, None)), "missed")
            self._start_off(f)
            why = t("chain.not_on_time", why=self.why)
            return self._stuck(why, self.key) if self.key in NEVER else self._rescue(why, self._sort(self.key))
        short = kinds.troubles(replace(self.plan, items=self.plan.items[:1]), f)
        if short and short[0].key == TRIED:                    # 只是头一样还等他说做对了没有（整张都要的排在前面）：单子照样开始，轮到它自己跳过
            short = ()
        self.why, self.key = (short[0].words, short[0].key) if short else ("", "")
        if not short:
            self._start_off(f)
            self.state, self.ready = "gap", self.clock()

    def _start_off(self, f) -> None:
        self.began, self.heard = self._stamp(), (actions.stopped_at(), actions.backed_out())
        whole = kinds.total(self.plan, f, self.now(), self.now())[0] if f is not None else 0
        self.limit = self.time_up if self.laps is not None else self.clock() + max(SPAN_H * 60, whole * 1.5) * 60
        self.lap_at = self.clock()
        logger.info("挂机单子开始：%s", self._names())

    def _names(self) -> str:
        return "、".join(KINDS[one.kind].name for one in self.plan.items)

    # ---- 一样接一样 ----
    def _notice_wait(self):
        # 提醒会到期，也可以撤回。沿用原来的截止时间，不消耗自救次数，不叫重开。
        self.state, self.key, self.why = "retry", "guard11", t("guard11.paused")
        self.ready, self.soon, self.clean, self.back = min(self.clock() + 60, self.limit), None, False, False

    def _guard_skip(self, why):
        if self.item.kind == HUNT and not self.part.spent and kinds.owes(self.item):
            # 可能上次就欠了，这一次还没打过一分钟。只还不打，保留原来跳过的缘故。
            self.part.kept = asdict(self._row(SKIPPED, why))
            self.tries, self.state, self.ready = 0, "gap", self.clock() + GAP_S
            return
        self._done(SKIPPED, why, untouched=True, paused=True)

    def _gap(self, f) -> None:
        if self.clock() < self.ready:
            return
        if f.phase != "idle" or f.chore is not None and f.chore.ok is None:          # 上一样还没退干净，或者他趁这会儿自己开了别的
            return self._later(t("toast.one_only"), self.key if self.key == "hung" else "busy")
        if self.item is None:                                  # 最后一样停不下来，等它停好、重开过才接上的
            return self._finish()
        if self.him or not self._shut():                       # 号被退出来的，下面先说那个
            if account.other(self.who):
                return self._stuck(self._other_words(), ACCOUNT)
            if self.who and f.located and not self.waived and account.kept() is not None and not self._seen():          # 人在大世界里，号还没认准。游戏没开的没有画面可认，进去以后任务自己认
                self.reasked = self.reasked or account.look_again()
                return self._later(t("chain.who_unknown"), WHO)
        if self.laps is not None and not self.laps.over and self.part.kept is None and self.laps.turn(chain.work_day(self.now())):
            self.laps.lap += bool(self.rows) or any(part.at for part in self.parts[self.i:])          # 做过东西了的，从这里起算下一遍
            self._line_up(self.parts[self.i:])                 # 过了凌晨 4:05：新一天的几样排到前面
        gives = self.part.kept is not None                     # 回去调世界等级、换编队的，不做活
        if gives and (self.part.gives >= GIVES or self.part.breaks >= BREAKS or self.tries > GIVES + 1):
            return self._done(SKIPPED, "", untouched=True)
        if self.part.breaks >= BREAKS:
            return self._done(FAILED, t("chain.broke"), again=not self.part.rounds)
        if not self.him and (why := self._shut()):
            return self._stuck(why)
        if short := tuple(one for one in kinds.troubles(replace(self.plan, items=(self.item,)), f) if not (self.him and one.key == "out")):          # 号被别处登录以后，他亲手点了「接着做」：和首页点开始一样放行
            one = short[0]                                     # 整张都要的排在前面；差的只是这一样自己的，写清楚，接着做下一样
            if one.key == TRIED:
                return self._done(SKIPPED, one.words.rstrip("。"), untouched=True)
            if one.key in SOON:
                return self._later(one.words, one.key)
            if one.at is None:
                return self._stuck(one.words, one.key) if one.key in NEVER else self._rescue(one.words, "lacks")
            return self._done(FAILED, one.words.rstrip("。"))
        kind, part = KINDS[self.item.kind], self.part
        if not gives and pause_notice.blocked("lists"):
            return self._notice_wait()
        job = {RUN: "run", HUNT: "farm", EGG: "eggs", CHEST: "chests"}.get(kind.id, "")
        if not gives and pause_notice.blocked(job):
            return self._guard_skip(t("guard11.paused"))
        if not gives and kind.id == HUNT and not guard11.allowed("farm"):
            return self._guard_skip(t("guard11.skipped"))
        self.at, self.seen, self.cut, self.held, self.left, self.last, self.kills = self.clock(), False, None, None, False, None, None
        self.eyed = self.moved = self.at
        part.lap_day, part.at, self.since, self.looked, self.used = chain.day_at(self.now()), part.at or self._stamp(), self.now(), self.clock(), 0
        part.lap = part.lap or (self.laps.lap if self.laps is not None else 1)
        self.flying, self.most, self.clean, self.work, self.timed, self.back, self.unmet, self.marked = False, 0, False, 0., None, False, None, False
        hunting.answers.clear()
        if self.plan.special != WAIT:
            hunting.answers.update(ANSWERS)
        try:
            self.opening = True
            why = self._call(kind, replace(part.rest, give=gives))
        except ValueError as error:                            # 单子哪里不对，流程写得最清楚
            return self._done(FAILED, str(error).rstrip("。"))
        except Exception:
            if not TRIES:
                raise
            logger.exception("挂机单子第 %d 样没开起来", self.i + 1)
            return self._rescue(t("chain.odd"), "odd")
        if why == "guard11":
            if gives:
                return self._done(SKIPPED, "", untouched=True)
            return self._notice_wait()
        if why in ("nothing", "far"):                          # 没有要做的了，不算没做成
            return self._done(DONE, t("toast.egg_far" if why == "far" else "chain.nothing").rstrip("。"))
        if why in ("soon", *SOON):
            return self._later(kinds.why_words(why), why)
        if why:
            if TRIES and (why == "abroad" or why.startswith("first")):          # 这一样的头还没点、这个服做不了：别的照做
                return self._done(FAILED, kinds.why_words(why).rstrip("。"))
            return self._stuck(kinds.why_words(why), why) if why in NEVER else self._rescue(kinds.why_words(why), "lacks")
        logger.info("挂机单子第 %d 样开始：%s%s", self.i + 1, kind.name, "，只是回去把世界等级、编队调回原来的" if gives else "")
        self.state, self.him, self.soon, self.why, self.key = "doing", False, None, "", ""
        part.gives += gives                                    # 真开起来了才数：软件正忙、等两秒再试的不算
        whole = GIVE_M if gives else kind.minutes(self.item, f, False) or GUESS_M
        self.cap = max(LONG * whole, whole + 60)
        self.heard = actions.stopped_at(), actions.backed_out()

    def _call(self, kind, rest) -> str:
        """叫开始，返回没开始成的缘故。会去抓特殊奇波的带上一张凭证；没开始成的当场收回，不留给别处。"""
        kicked.sight = self.sight
        item, why = self.item, None
        if self.laps is not None and item.kind == HUNT:        # 剩下的时间比单子上写的短：就打那么久，让它自己收工
            item = replace(item, hours=min(item.hours, max(0., self.time_up - self.clock()) / 3600 + rest.minutes / 60))
        wants = self.nod is not None and not self._blind() and not rest.give and kinds.catching(kind.id)
        if wants and not guard11.allowed("catch"):
            self.part.mark_only = "pause" if pause_notice.blocked("catch") else "version"
            wants = False
        ticket = kinds.lend(self.nod, self.id, self._wall) if wants else ""
        try:
            with actions.lending(kinds.also(self.plan, kind.id) if ticket else kinds.also(self.plan), auto=not self.him, restore=rest.give):
                why = kind.start(item, self.plan, rest, self.host.window, **({"ticket": ticket} if ticket else {}))
            return why
        finally:
            if ticket and why != "":
                capture_plan.withdraw(ticket)

    def _blind(self) -> bool:
        """认不出是哪个号、他说就照现在这个做的：活照做，卡不用。那是他给认准的那个号点的头。"""
        return self.waived and not self._seen()

    def _later(self, why: str, key: str) -> None:
        """过会儿可能自己就好了的，隔两秒再试；一直不好，停下来等他。key 是哪一种。"""
        clock = self.clock()
        self.soon, self.ready = clock if self.soon is None else self.soon, clock + 2
        if clock - self.soon >= (30. if self.tries and key != WHO else SOON_S):               # 已经在一回一回试了的，看一眼就够，不用再耗满三分钟。认号的每回都给足：认一遍就要一分钟
            self._rescue(why, self._sort(key))

    @staticmethod
    def _sort(key: str) -> str:
        """开始以前差的（Trouble 的编号）归到 NO_CLEAN 那张表的说法。update 在那边是软件自己正在换新版，不是游戏要更新：换到一半不能重开。"""
        return "renew" if key == "update" else key if key in (*SOON, "soon", "hung", WHO) else "lacks"

    def _doing(self, f) -> None:
        if f.where == "desk":
            if f.live == "covered":
                self.sight.away()
            elif f.phase == "run" and f.located:
                self.sight.world = True
            if self.sight.waiting and f.phase == "idle" and not self.quitting and not self._shut():
                self.sight.waiting = False
                self.sight.finish()
                self._hold(f)
                return self._stuck(t("steady.title_wait"), "title")
        if f.phase == "count":                                 # 数着秒，这一趟还没有：状态机手里的还是上一样怎么结束的，不能拿来算
            return None
        if self.nod and not self.part.mark_only and (self.seen or f.phase != "idle") and KINDS[self.item.kind].catches:
            # 已经借出凭证，启动器打开游戏后才认出更新，任务改成了只记位置。
            if (why := getattr(actions._task(), "guard_mark", "")) in ("version", "pause"):
                self.part.mark_only = why
        if f.phase != "idle":
            self.seen, self.last = True, f
            if self.kills is None and f.hunt is not None:
                self.kills, self.timed = f.hunt.kills, f.hunt.minutes
                self.most = self.kills
            gap = self._tick(f)
            if self.clock() - self.looked >= LOOK_S:
                self._look_around()
            if self.plan.special == WAIT:
                self._mind_special(f)
            elif self.item.kind == chain.HUNT:
                self._mind_hunt(f)
            if self._new_day(f):
                return self._cut(DONE, "", t("chain.new_day"), "day", soft=True)
            return self._watch(f, gap) if TRIES and not self.quitting else None
        if self.seen:
            self.sight.finish()
            return self._judge(f)
        if self.clock() - self.at >= BEGIN_S:
            self._rescue(t("chain.not_begun"), "unbegun") if TRIES else self._done(FAILED, t("chain.not_begun").rstrip("。"))

    def _mind_special(self, f) -> None:
        """说好了等他来的，碰到过一只就记着，一边做一边记：这一样后来掉线、卡死、软件崩了，也不能忘。反复打奇波等他十分钟没人来，流程自己会先放着、接着打（hunt_loop._let_be）。"""
        if self.cut is not None and self.cut.how == SKIPPED:
            return
        if self.item.kind != HUNT:
            self.unseen = self.unseen or f.found > 0
        elif f.hunt is not None and (loop := actions.hunting()) is not None:
            left = len(loop.run.get("unmet") or ())
            self.unmet = left if self.unmet is None else min(self.unmet, left)
            self.unseen = self.unseen or left > self.unmet

    # ---- 有没有往前走 ----
    def _marks(self, f) -> set:
        """走到哪了。只挑真走过去才会变的，写了多少日志、转了多少圈都不算。"""
        at = f.maps[-1] if f.maps else ""
        made = {("去过", at, f.at, f.did), ("看到", f.found)}
        if f.seg:
            made.add(("飞到", at, f.seg, (f.pct or 0) // 10))
        if f.unclear:
            made.add(("没看清", len(f.unclear)))
        return made | {(name, at, one[1] - one[0]) for name, one in (("蛋", f.egg), ("箱", f.chest)) if one}          # 记还剩几处：停过再来的，从头数的是剩下的那几处

    def _moves(self, f) -> bool:
        """比上一眼、比停下来以前走得远了没有。"""
        if f.phase == "boot":
            return False
        if self.item.kind == HUNT:
            kills = f.hunt.kills if f.hunt is not None else 0
            more, self.most = f.hunt is not None and kills > self.most, max(self.most, kills)
            return more
        part, day = self.part, day_of(self.now())
        if part.day != day:                                    # 换了一批：又从头走一遍的也是在往前走
            part.marks, part.day = set() if part.day else part.marks, day
        new = self._marks(f) - part.marks
        part.marks |= new
        return bool(new)

    def _slack(self, f) -> float:
        """路线飞完、在回头补看的，一阵子没有新的地方可去是正常的：另加补看要用的时间。"""
        if self.item.kind != RUN or not f.total or f.seg != f.total or (f.pct or 0) < 90:
            return 0.
        from src.kibo.run_summary import look_minutes
        task = actions._task()
        fill = task.config.get(actions.REFILL) if task is not None else 0
        return 60. * ((fill if type(fill) in (int, float) else 0) + (look_minutes(len(f.unclear)) if f.unclear else 0))

    def _tick(self, f) -> float:
        """离上一眼隔了几秒，真在做的那几秒记上。"""
        clock = self.clock()
        gap, self.eyed = clock - self.eyed, clock
        if gap <= ASLEEP_S and f.phase not in ("boot", "pause") and not self._waits(f):
            self.work += gap
        return gap

    def _waits(self, f) -> bool:
        """他选了「停下来等我」，眼前有一只特殊奇波，或者流程正问着他：几时来都行，不叫停、不重开。他点了跳过的不算。"""
        return self.state == "doing" and self.plan.special == WAIT and bool(f and f.hunt and (f.hunt.caught or f.hunt.ask)) and not (self.cut is not None and self.cut.how == SKIPPED)

    def _his_pause(self, f) -> bool:
        """正做着，他自己按着暂停。流程自己停下来等人的不算。"""
        return self.state == "doing" and f.phase == "pause" and not (f.hunt and (f.hunt.held or f.hunt.ask))

    def _exit_s(self, f) -> float:
        """叫停以后，等它停好最多等几秒。"""
        return CLOSING_S if f.hunt is not None and f.hunt.closing else EXIT_S

    def _watch(self, f, gap: float) -> None:
        """叫停了的，停没停好；没叫停的，有没有进展、是不是做得太久。"""
        clock, waits = self.clock(), self._waits(f)
        if self.cut is not None:
            if waits or gap > ASLEEP_S:
                self.cut = self.cut._replace(at=self.cut.at + gap)
            if clock - self.cut.at >= self._exit_s(f):
                self._hung(f)
            return
        his = self._his_pause(f) or waits                      # 他按的暂停；他说好了要等他来抓
        if his or gap > ASLEEP_S:
            self.moved += gap
        first = not self.flying and f.phase != "boot"
        if self._moves(f) and not first:
            self.moved, self.tries, self.on_way = clock, 0, True
            self.part.still = self.part.breaks = 0
        if first:                                              # 刚过了打开游戏那一段：头一眼看到的不算进展，慢电脑从这里起重新算
            self.moved, self.flying = clock, True
        if clock - self.moved >= IDLE_S + self._slack(f):
            self._cut(FAILED, t("chain.no_move"), t("chain.no_move"), "again")
        elif (spent := self.part.spent + self._spent()) - self.part.base >= self.cap:
            self._cut(FAILED, t("chain.too_long", n=spent), t("chain.no_move"), "later")

    def _hung(self, f) -> None:
        """叫停了它，一直没停好。先把账记上，再整套重开：重开以后接着做的是记着的这一份。"""
        cut, part = self.cut, self.part
        logger.warning("挂机单子第 %d 样叫停 %.0f 秒了还没停好", self.i + 1, self.clock() - cut.at)
        if cut.then == "halt":                                 # 要停下来等他的：不重开，马上放手，接着等它停好
            actions.stop_all(at_once=True, why=cut.why)
            self.ours, self.cut = actions.stopped_at(), cut._replace(at=self.clock())
            return
        part.still += cut.then == "again" and part.kept is None
        tired = part.still >= STILL_MOST                       # 半小时没进展、叫停又停不下来，连着几回都这样：和停得下来的一样放下
        if cut.then in ("next", "later") or tired or part.kept is not None and part.gives >= GIVES:
            again = tired or cut.then == "later" and not part.rounds
            self._mark_day(again)
            self._note(cut.how, cut.why, f)
            if again:
                self._hold(f, cut.why)
                part.again, part.still = True, 0
            self.i += 1
        else:
            self._hold(f, cut.why)
        self._rescue(t("chain.hung"), "hung")

    def _judge(self, f) -> None:
        """停好了，看它怎么结束的。"""
        told = KINDS[self.item.kind].told
        if self.plan.special == WAIT and not (self.cut is not None and self.cut.how == SKIPPED):          # 说好了等他来的那只，没等到他就停了、做完了。点了跳过的，他就在跟前
            self.unseen = self.unseen or (bool(self.last and self.last.hunt and self.last.hunt.caught) if self.item.kind == HUNT else f.found > 0)
        if self.quitting:
            self._note(HALTED, "", f)
            return self._over("stopped", "")
        if self.cut is not None and self.cut.then == "halt":
            if self.part.kept is None:
                self._hold(f)
            return self._stuck(self._shut() or self.cut.why, "out" if self._shut() else ACCOUNT)
        if f.ending != "done" and not (self.cut is not None and self.cut.how == SKIPPED) and not self._shut() and account.other(self.who):          # 进了游戏才认出是另一个号，任务没开始。做完了的照样算做完，下一样开始以前再说
            if self.part.kept is None:
                self._hold(f)
            return self._stuck(self._other_words(), ACCOUNT)
        if self.part.kept is not None and not (f.ending.startswith("help:") and f.ending[5:] in HALT):
            return self._gave(f)
        cut, hunts = self.cut, self.item.kind == HUNT
        if cut is not None and (cut.then in ("next", "later") or not TRIES):
            said = told(f) if f.ending == "done" or f.hunt is not None else ""
            return self._done(cut.how, "，".join(filter(None, (cut.why if cut.why not in said else "", said))), f, again=cut.then == "later" and not self.part.rounds)
        kind, _, case = f.ending.partition(":")
        if cut is not None and cut.then == "day" and f.risk and case not in HALT and not self._shut():          # 世界等级调回去了，先去做新一天的，剩下的时间回头接着打
            if hunts and self.part.spent + self._spent() > self.item.hours * 60 - self._early_m():          # 正好也快打满了
                return self._done(DONE, told(f), f)
            self._hold(f)
            self.tries, self.cut, self.seen, self.state, self.ready = 0, None, False, "gap", self.clock() + GAP_S
            return hunting.answers.clear()
        if kind == "done" and not hunts:
            return self._done(FAILED if self._never_went(f) else DONE, told(f), f)
        if TRIES and not (case in HALT or kind == "found"):
            return self._again(f, kind, case)
        if kind == "done":
            return self._done(FAILED if self._idle_hunt(f) else DONE, told(f), f)
        said = {"found": "state.found_stop.say", "taken": "toast.remote", "left": "state.left.say", "unopened": "state.open.late", "stopped": "chain.nobody", "help": f"case.{case}.short"}.get(kind)
        if said is None or kind == "help" and case not in WHOLE:
            return self._done(FAILED, t(said or "chain.not_begun").rstrip("。"), f)
        self._hold(f)
        self._stuck(t(said).rstrip("。"), "taken" if kind == "found" else "out" if case in HALT else kind, tell=kind != "help")          # 要他帮什么忙，首页写着，状态机也弹过了

    def _never_went(self, f) -> bool:
        """捡蛋、捡宝箱说做完了，其实一处都没去，又不是因为今天没有。"""
        return self.item.kind in (EGG, CHEST) and any(words in f.told for words in NOT_WENT)

    def _gave(self, f) -> None:
        """回去调世界等级、换编队的那一趟停了：还欠着就隔一阵再去一趟，再不成就算了，写在它那一行里。"""
        if not f.risk or (why := self._shut()):
            return self._stuck(why if f.risk else t("chain.need_risk"), "risk" if not f.risk else "out")
        paid = plain_words.cause(" ".join((f.ending_text, f.reason, f.told)), "popup") == "paid"          # 碰到付费画面：不再进去
        if self.part.gives < GIVES and self.cut is None and not paid and kinds.owes(self.item):
            return self._rescue(t("chain.give"), "give", GIVE_M)
        self._done(SKIPPED, "", untouched=True)

    def _hold(self, f, why: str = "") -> None:
        """这一样先放一放：做了几分钟、找到几只、停在哪，记到它的账上，回头接着做。why 是中间为什么停的，写进小结。"""
        part = self.part
        self._bank()
        part.spent, part.got, part.killed = part.spent + self._spent(), part.got + f.found, part.killed + self._fell(f)
        part.rest = kinds.rest_of(self.item, f, part.spent, part.rest)
        if why:
            part.stops.append(why.rstrip("。"))

    def _fell(self, f) -> int:
        """这一回打倒了几只。"""
        return max(0, f.hunt.kills - (self.kills or 0)) if f is not None and f.hunt is not None else 0

    def _again(self, f, kind: str, case: str) -> None:
        """没做成，又不是要全停的：是这一样自己的事就换下一样，别的隔一阵再来。"""
        cut, last, part, hunts = self.cut, self.last, self.part, self.item.kind == HUNT
        if not f.risk or (why := self._shut()):                # 勾没了、号被退出来了：这一回不管怎么停的，都不许再试
            self._hold(f)
            return self._stuck(why if f.risk else t("chain.need_risk"), "risk" if not f.risk else "out")
        key = plain_words.cause(" ".join((f.ending_text, f.reason, f.told)), case) if kind == "help" else kind if kind in ("taken", "left", "unopened", "stopped") else "unbegun"
        said = {"taken": "toast.remote", "left": "state.left.say", "unopened": "state.open.late", "stopped": "chain.nobody", "help": f"case.{case}.short"}.get(kind, "chain.not_begun")
        why = cut.why if cut is not None else t(said).rstrip("。")
        heard = plain_words.cause(" ".join(filter(None, (f.ending_text, f.reason, f.told, cut and cut.why, last and last.asks, last and last.hunt and last.hunt.held))), "popup")
        if cut is not None:
            key = "login" if heard == "login" else cut.then
        if kind == "help" and account.UNKNOWN in " ".join((f.ending_text, f.reason, f.told)):          # 进了游戏还是认不出是哪个号
            key, why = WHO, t("chain.who_unknown")
        if heard == "paid":                                    # 流程自己停下来等人的、我们叫停的，说到付费画面也算：不能当成血少，歇一阵又回来
            key = "paid"
        if key in FED:
            return self._done(FAILED, why, f)
        if hunts and key != "paid" and (cut is None and kind == "done" or key in SKIP or key == "early"):
            return self._early(f, f.told.partition("。")[0] or t("case.other.short") if kind == "done" and cut is None else why)
        if key in SKIP:
            return self._done(FAILED, why, f, again=True)
        if cut is not None and cut.then == "again":
            part.still += 1
            if part.still >= STILL_MOST:
                part.still = 0
                return self._done(FAILED, why, f, again=True)
        if hunts and key not in ("paid", "login") and self._choppy(f):
            return self._done(FAILED, why, f, again=True)
        self._hold(f, why)
        self._rescue(why, key)

    def _choppy(self, f) -> bool:
        """反复打奇波：打倒过，可每回都打不了多久就停，已经好几回了，后面又还有别的可做：先放下，走到头再回来打剩下的。"""
        part = self.part
        part.short = 0 if self._spent() >= SHORT_M else part.short + (self._fell(f) > 0)
        others = self.i + 1 < len(self.parts) or any(one.again and one.rounds < ROUNDS for one in self.parts[:self.i])
        if part.short < SHORT_MOST or part.rounds >= ROUNDS or not others:
            return False
        part.short = 0
        return True

    def _early_m(self) -> float:
        """差几分钟以内算打满：时长的一成，最多 15 分钟。只设半小时的，差 15 分钟是只打了一半。"""
        return min(EARLY_M, self.item.hours * 60 * .1)

    def _early(self, f, why: str) -> None:
        """反复打奇波停了：打满了的是做完了；没打满的，歇一阵接着打剩下的，不能当成做完了去做下一样、去关机。"""
        from src.kibo.hunt_loop import NO_CAVE, NOWHERE
        part, fell, said = self.part, self._fell(f), KINDS[HUNT].told(f)
        if FULL_TIME in f.told or self.cut is None and (f.told.startswith(HIS) or actions.doubt(HUNT)):          # 最后一种是外服先试的那一圈
            return self._done(DONE, said, f)
        if part.spent + self._spent() > self.item.hours * 60 - self._early_m():
            return self._done(DONE if fell + part.killed else FAILED, said, f)
        nowhere = any(words in f.told for words in (NOWHERE, NO_CAVE))
        part.early = 0 if fell else part.early + 1
        if nowhere or part.early > EARLY_MOST:
            return self._done(FAILED, said if self.cut is None else f"{self.cut.why}，{said}", f, again=not nowhere)
        self.tries = 0 if fell else self.tries
        if self._choppy(f):
            return self._done(FAILED, said if self.cut is None else f"{self.cut.why}，{said}", f, again=True)
        self._hold(f, why)
        self._rescue(t("chain.early", why=why), "early", REST_M)

    @staticmethod
    def _shut() -> str:
        """号被退出来了、还拦着的：为什么。没有是空的。不只看这一回怎么停的：漏认了一句，就会自己登回去、把那边挤下线。"""
        out = kicked.held()
        return t("chain.need_out", why=t(f"case.{out.case}.short")) if out is not None else ""

    def _idle_hunt(self, f) -> bool:
        """反复打奇波自己停的，流程一律说做完了；没打满时长的，其实是没做完（等级读不出、连着几处打不成）：不能照「做成了」去关机。"""
        return self.item.kind == HUNT and not actions.doubt(HUNT) and FULL_TIME not in f.told and not f.told.startswith(HIS)

    def _spent(self) -> int:
        """这一回真做了几分钟。反复打奇波有流程自己的表，走得比我们少的照它：剩几小时要和它对得上。"""
        made, hunt = max(0, round(self.work / 60)), self.last.hunt if self.last is not None else None
        timed = hunt.minutes - (self.timed or 0) if hunt is not None else 0
        return min(made, timed) if timed > 0 else made

    def _note(self, how: str, why: str, f=None) -> None:
        if self.item is None:                                  # 最后一样已经记过了，只等它停好
            return
        part = self.part
        self._bank()
        if part.kept is not None:                              # 活早做过了，照原来那一行写，只添一句调没调回去
            row, part.kept, part.gives = chain.done_of(part.kept), None, GIVES
            said = t("chain.not_gave" if kinds.owes(self.item) else "chain.gave")
            return self.rows.append(replace(row, why="，".join(filter(None, (row.why, said)))))
        self.rows.append(self._row(how, why, f))
        logger.info("挂机单子结果：%s", self._row_line(self.rows[-1]))

    def _row(self, how: str, why: str, f=None, n: int | None = None) -> Done:
        """写成小结里的一行：眼前这一样；给了 n 的是排在第 n 个、做到一半先放着的那一样。"""
        now = n is None
        part, item = (self.part, self.item) if now else (self.parts[n], self.plan.items[n])
        spent = part.spent + (max(1, self._spent()) if now and self.seen and self.state == "doing" else 0)          # 停下来等他的那一阵不算
        whole = part.killed + self._fell(f)
        why = "，".join(filter(None, (why.rstrip("。") if part.stops else why, t("chain.hunt_total", n=whole) if part.stops and whole else "",
                                    t("chain.halts", n=len(part.stops), why="、".join(dict.fromkeys(part.stops))) if part.stops else "")))
        if part.mark_only:
            why = "，".join(filter(None, (why.rstrip("。"), t("guard11.pause_mark" if part.mark_only == "pause" else "guard11.mark"))))
        return Done(item.kind, kinds.called(item), how, why, spent, part.got + (f.found if f is not None else 0), part.lap or (self.laps.lap if self.laps is not None else 1), part.at,
                    tuple((*one[:3], id, *one[3:]) for id, one in part.met.items()), part.cards + (self.used if now else 0))

    def _done(self, how: str, why: str, f=None, untouched: bool = False, again: bool = False, paused: bool = False) -> None:
        """这一样到这里，接下一样。untouched：碰都没碰就过去的，看不出游戏跑不跑得了，连着几样没做成照原来的数。again：没做成，走到头再回来补。"""
        if not paused:
            self._mark_day(again and TRIES)
        self._note(how, why, f)
        if again and TRIES:
            if f is not None:
                self._hold(f, why)
            else:                                              # 还没开始就放下的，这一回没有账可记
                self.part.stops.append(why.rstrip("。"))
            self.part.again = True
        self.him = False                       # 「接着做」点的是这一样，不能算到下一样头上
        logger.info("挂机单子第 %d 样：%s %s", self.i + 1, how, why)
        self.failed = self.failed + 1 if how == FAILED else self.failed if untouched else 0
        self.tries = 0 if how == DONE else self.tries
        self.on_way = self.on_way or how == DONE
        self.i, self.seen, self.cut, self.soon = self.i + 1, False, None, None
        hunting.answers.clear()
        if self.item is None:
            return self._finish()
        self.state, self.ready = "gap", self.clock() + GAP_S
        if self.failed > 1:                                    # 换了一样还是不成，多半不是它的事
            self._rescue(t("chain.twice", why=why), "twice")

    def _back_over(self) -> bool:
        """走到头了，还有因为自己的事没做成的：挪到最后，隔一阵再补一遍。补的时候原来那一行就不留了，中间停过几回写在它自己那行里。"""
        if not TRIES or self.clock() >= self.limit:
            return False
        late = [i for i, part in enumerate(self.parts) if part.again and part.rounds < ROUNDS and i < len(self.rows)]
        if not late:
            return False
        self._to_end(late)
        for part in self.parts[self.i:]:
            part.again, part.rounds, part.early, part.short, part.still, part.breaks, part.base = False, part.rounds + 1, 0, 0, 0, 0, part.spent
        self._rescue(t("chain.redo"), "redo")
        return True

    def _to_end(self, late: list) -> None:
        """这几样挪到最后，再做一遍。它们原来那几行先拿掉。"""
        order = [i for i in range(len(self.parts)) if i not in late] + late
        self.rows = [row for i, row in enumerate(self.rows) if i not in late]
        self.parts, self.plan = [self.parts[i] for i in order], replace(self.plan, items=tuple(self.plan.items[i] for i in order))
        self.i, self.failed = len(self.rows), 0

    def _give_back(self) -> bool:
        """都做完了，可是打的时候换过的世界等级、编队还没调回去（打到一半软件断了、放下了那一样）：再去一趟，只调回去，不接着打。"""
        if not TRIES or self.clock() >= self.limit:
            return False
        i = next((i for i, (item, part, row) in enumerate(zip(self.plan.items, self.parts, self.rows)) if item.kind == HUNT and not part.gives and row.minutes and kinds.owes(item)), None)
        if i is None and (self.laps is None or (i := self._owed_before()) is None):
            return False
        row = self.rows[i]
        self._to_end([i])
        part = self.part
        part.kept, part.spent, part.base, part.got, part.killed, part.stops, part.breaks, part.still = asdict(row), 0, 0, 0, 0, [], 0, 0
        logger.info("挂机单子走到头了，世界等级、编队还欠着，回去调一下")
        self.tries, self.state, self.ready = 0, "gap", self.clock() + GAP_S
        return True

    def _owed_before(self) -> int | None:
        """循环的：前面哪一遍打的时候欠下的，那一行早收进前面的账了。拿回来排在最后，好照它回去一趟，返回排在第几个。没有是 None。"""
        before = self.laps.before
        for no, item in enumerate(self.whole):
            if item.kind != HUNT or any(part.no == no and part.gives for part in self.parts) or not kinds.owes(item):
                continue
            at = next((at for at in reversed(range(len(before))) if before[at].minutes and (before[at].kind, before[at].name) == (HUNT, kinds.called(item))), None)
            if at is not None:
                self.rows.append(before.pop(at))
                self.parts, self.plan, self.i = [*self.parts, Part(no=no)], replace(self.plan, items=(*self.plan.items, item)), self.i + 1
                return len(self.rows) - 1
        return None

    # ---- 一遍一遍做 ----
    def _daily(self) -> list:
        """单子上一天只用做一回的是第几样。"""
        return [n for n, item in enumerate(self.whole) if KINDS[item.kind].daily]

    def _line_up(self, left: list) -> None:
        """排这一遍的先后：今天还要做的每天那几样在前，后面接 left 里能反复做的，做到一半的照旧接着做。做过的几行收进前面的账。"""
        daily, held = self._daily(), {part.no: part for part in left}
        order = [*self.laps.due(daily), *(no for no in held if no not in daily)]
        self.laps.before += self.rows
        self.rows, self.i, self.parts = [], 0, [held.get(no) or Part(no=no) for no in order]
        self.plan = replace(self.plan, items=tuple(self.whole[no] for no in order))

    def _mark_day(self, again: bool) -> None:
        """每天那几样做过了，记是哪一天的。again：没做成，今天还能补：单子上有能反复做的，先做它，下一遍再补。"""
        if self.laps is not None and self.item is not None and self.part.kept is None and KINDS[self.item.kind].daily:
            self.laps.did(self.part.no, self.part.lap_day or chain.day_at(self.now()), again and len(self._daily()) < len(self.whole))

    def _new_day(self, f) -> bool:
        """正打着奇波，凌晨 4 点换了新的一批，单子上又有每天那几样：该先去做它们了。正有一只特殊的在跟前、正抓着的，等它完；他自己按着暂停的，不替他解开。"""
        return (self.laps is not None and not self._his_pause(f) and not self.laps.over and self.cut is None and self.part.kept is None and not self.quitting and not KINDS[self.item.kind].daily
                and bool(self._daily()) and chain.work_day(self.now()) != self.laps.day and not (f.hunt is not None and (f.hunt.caught or f.hunt.ask)))

    def _next_lap(self) -> None:
        """这一遍走到头了，排下一遍。一样能做的都没有的，歇到换新的一批；太快就走到头的，隔一阵再来。"""
        self.laps.turn(chain.work_day(self.now()))
        self.laps.lap += bool(self.rows)
        rests = {part.no: part.rest for part in self.parts if self.laps.redo.get(part.no)}          # 今天没做成、要补的：跑图从停的那一段接。打奇波每一遍都打满，不带
        self._line_up([Part(no=no, rest=rests.get(no, Rest())) for no in range(len(self.whole))])
        clock, now = self.clock(), self.now()
        wait = max(GAP_S, self.lap_at + LEAST_S - clock) if self.parts else (chain.next_at(chain.FOUR, now) - now).total_seconds()
        logger.info("挂机单子排第 %d 遍：%s，%.0f 秒后开始", self.laps.lap, self._names() or "今天的都做完了", wait)
        self.ready, self.seen, self.cut, self.soon = min(clock + wait, self.time_up), False, None, None
        self.state, self.lap_at = "rest" if wait > GAP_S else "gap", self.ready
        if self.parts and self.failed > 1:                     # 一遍一遍都做不成：照没人在的时候那样，隔得越来越久
            self._rescue(t("chain.twice", why=self.laps.before[-1].why), "twice")

    def _rest(self, f) -> None:
        if self.clock() < self.ready:
            return
        self.yields = f.where == "desk" and touched_s() < HERE_S          # 他就在用电脑，和等着再试的一样先让着他
        if self.yields:
            self.ready = self.clock() + 10
            return
        self.heard = actions.stopped_at(), actions.backed_out()          # 歇着的时候他自己玩、自己停的，不算叫停单子
        if not self.parts:                                     # 换了新的一批，马上就去，不用再隔一阵
            self.lap_at = float("-inf")
            return self._next_lap()
        self.state = "gap"
        self._gap(f)

    def _wind_up(self) -> None:
        """到了他定的时间：正做着的收尾，后面的、要补的都不做了。做到一半先放着的，也各写一行：打了几分钟、用了几张卡都在它的账上。"""
        logger.info("到了他定的时间，挂机单子收尾")
        self.laps.over, self.limit, self.soon = True, self.clock() + WIND_S, None
        if self.state == "doing":
            self._set_down(1)
            if self.cut is None:
                self._cut(self._so_far(self.item), t("chain.time_up"), t("chain.time_up"), soft=True)
            elif self.cut.then not in ("next", "halt"):
                self.cut = self.cut._replace(how=self._so_far(self.item), why=t("chain.time_up"), then="next")
            return
        if self.item is not None and self.part.kept is not None:
            self._set_down(1)                      # 已经排好的归还不能因到点丢了，尤其是还没打过的旧账
            self.state, self.ready = "gap", self.clock()
            return
        if self.item is not None and (self.part.spent or self.part.stops):
            self._note(FAILED if self.state == "retry" else self._so_far(self.item), t("chain.time_up"))
            self.i += 1
        self._set_down(0)
        self.state, self.ready = "gap", self.clock()

    @staticmethod
    def _so_far(item) -> str:
        """到时候了才做到这里的，算做成什么样。反复打奇波本来就是填时间的，算做完；一张图、一圈蛋没做完就是没做完。"""
        return PART if KINDS[item.kind].daily else DONE

    def _aside(self, begin: int) -> list:
        """从第几个起，哪几样是做到一半先放着的。"""
        return [n for n, part in enumerate(self.parts) if n >= begin and any((part.spent, part.stops, part.cards, part.met, part.got, part.kept))]

    def _set_down(self, keep: int) -> None:
        """后面的都不做了，正做着的那一样（keep 是 1）留着。做到一半先放着的各写一行，排到它前面：几行结果和前几样要一个对一个。"""
        here, parts, items = self.i, self.parts, self.plan.items
        aside = self._aside(here + keep)
        for n in aside:
            self.rows.append(self._row(self._so_far(items[n]), t("chain.time_up"), n=n))
            logger.info("挂机单子结果：%s", self._row_line(self.rows[-1]))
        order = [*range(here), *aside, *range(here, here + keep)]
        self.parts, self.plan, self.i = [parts[n] for n in order], replace(self.plan, items=tuple(items[n] for n in order)), here + len(aside)

    # ---- 碰到了几只、用了几张卡 ----
    def _wall(self) -> float:
        return self.now().timestamp()

    def _look_around(self) -> None:
        """看一眼标出了哪几只特殊的、用掉几张卡。看不出来不耽误做单子。"""
        self.looked = self.clock()
        if self.since is None:
            return
        try:
            self.used = kinds.cards_used(self.nod_id, self.since)
            self.part.met.update(kinds.met(self.since))
        except Exception:
            logger.exception("挂机单子：碰到了哪几只特殊奇波没看出来")

    def _bank(self) -> None:
        """手上这一回停了：碰到的、用掉的记到这一样的账上。"""
        if self.since is not None and self.item is not None:
            self._look_around()
            self.part.cards += self.used
        self.since, self.used = None, 0

    def _mind_nod(self) -> None:
        """点过的头还算不算，每一拍问一次：换了号、到时候了，当场去掉。换了号的告诉他；到时候了的，单子自己也正要收尾，不另外说。"""
        if self.nod is not None and (why := self.nod.gone(self._wall)):
            list_cards.end(self.nod, why)
            self._no_cards(why)
            if why != list_cards.LATE:
                self.host.chain_tell(why + t("chain.cards_mark"), Press("", "see_chain"))

    def _no_cards(self, why: str) -> None:
        logger.info("挂机单子不再用卡：%s", why)
        self.nod, self.nod_why = None, why

    def hands_off(self) -> None:
        """他点了「先别抓了」：头收回，马上算数，正瞄着的也不投。单子照做。"""
        if self.nod is not None:
            list_cards.end(self.nod, list_cards.BACK)
            self._no_cards(list_cards.BACK)

    def _cards_words(self) -> str:
        """还抓不抓、还能用几张。没点过头的不说。"""
        if self.nod is None:
            return t("chain.cards_none", why=self.nod_why) if self.nod_why else ""
        if self._blind():
            return t("chain.cards_none", why=list_cards.UNSEEN)
        if self.clock() - self.purse[0] >= PURSE_S:
            self.purse = self.clock(), self.nod.look(clock=self._wall)[:2]
        left, why = self.purse[1]
        return t("chain.cards_left", n=left) if left else t("chain.cards_none", why=why)

    # ---- 自己想办法 ----
    def fresh_start(self, reason: str) -> bool:
        """整套关掉重开：游戏连着软件都关了再打开，从 snapshot() 接着做。真的动手了才返回真。做这件事的在另一处（chain_guard.Keep.fresh），没接上的一律没有，直接再试。
        叫它以前，状态都已经写好了，这时候存下来的就是重开以后要接着做的。返回以后他按了停止的，snapshot() 就是空的：不许再打开、不许接着做。"""
        return self.restart is not None and self.restart(reason) is True

    def _fresh(self, why: str) -> bool:
        now = self.now()
        counted = self.cleans if self.laps is None else [at for at in self.cleans if now - at < timedelta(days=1)]          # 循环好几天的，一天最多这么多次
        if len(counted) >= CLEAN_MOST or sum(now - at < timedelta(hours=CLEAN_H) for at in self.cleans) >= CLEAN_FEW:
            logger.info("整套重开的次数用完了，直接再试")
            return False
        self.cleans.append(now)
        try:
            if self.fresh_start(why) is True:
                return True
        except Exception:
            logger.exception("整套重开没弄成，直接再试")
        self.cleans.pop()
        return False

    def _rescue(self, why: str, key: str = "", wait: int | None = None) -> None:
        """没人在，自己想办法：隔一阵再做同一样，不行整套重开，再不行一直隔着时间试，到单子的时间用完。key 是哪一种缘故。"""
        why, clock = why.rstrip("。"), self.clock()
        self.why, self.key = why, key
        if not TRIES:
            return self._stuck(why, key)
        if out := self._shut():                                # 不管从哪走到这里的，号被退出来了就不再试，也不重开
            return self._stuck(out, "out")
        self.paid += key == "paid"
        if self.laps is not None and self.laps.over and self.item is not None and self.part.kept is None:          # 到时候了，正收着尾：不再试，走到头
            self._note(self._so_far(self.item), t("chain.time_up"))
            self.i, self.cut, self.seen, self.state, self.ready = self.i + 1, None, False, "gap", clock
            return
        if self.laps is not None and self.tries >= PUT_BY and key not in STAYS and len(self.whole) > 1 and self.item is not None and self.part.kept is None:
            return self._done(FAILED, why, again=True)         # 循环好几天的，不守着一样试到底：先做别的，下一遍再来
        if self.paid > 1 and key == "paid":                    # 重开过了还是它：再试也是一样，不冒这个险
            return self._stuck(why, key)
        if clock >= self.limit:
            return self._used_up()
        step, self.tries = self.tries, self.tries + (wait is None)
        minutes = wait if wait is not None else WAITS_M[-1] if key in SLOW else WAITS_M[min(step, len(WAITS_M) - 1)]
        clean = key in CLEANS or key not in NO_CLEAN and wait is None and step % 3 == 2          # 第 3、6、9…… 回
        self.state, self.soon, self.cut, self.him, self.seen, self.clean, self.back, self.reasked = "retry", None, None, False, False, False, False, False
        self.ready = min(clock + max(minutes * 60, GAP_S), self.limit)
        hunting.answers.clear()
        power.stay_up(True)
        said = lambda how: t("chain.try", time=f"{self.now().astimezone(BEIJING):%H:%M}", n=min(self.i + 1, len(self.plan.items)), why=why, how=how, k=max(1, self.tries if wait is None else self.part.gives if self.part.kept is not None else len(self.part.stops)))
        self.rescues.append(said(t("chain.try_wait", left=left_words(self.ready - clock))))
        if clean:
            plain, later = self.rescues[-1], self.ready
            self.rescues[-1], self.ready, self.clean = said(t("chain.try_clean")), clock + CLEAN_S, True
            if not self._fresh(why):
                self.rescues[-1], self.ready, self.clean = plain, later, False
        logger.info("自救第 %d 回：%s", len(self.rescues), self.rescues[-1])
        if key == "hung" and not self.clean:                   # 重开不了，那就马上放手
            actions.stop_all(at_once=True, why=why)
            self.ours = actions.stopped_at()

    def _retry(self, f) -> None:
        """等着再试的每一拍。"""
        clock = self.clock()
        if not f.risk or (why := self._shut()):
            return self._stuck(why if f.risk else t("chain.need_risk"), "risk" if not f.risk else "out")
        if f.phase == "idle" and self.key == "hung" and not self.clean:          # 停好了，用不着再当它卡着
            self.key = ""
        if clock >= self.limit:
            return self._used_up()
        if clock < self.ready:
            return
        if f.where == "desk" and touched_s() < HERE_S:         # 他就在用电脑：抢过鼠标去点游戏，比晚一会儿糟
            self.ready = clock + 10
            return
        self.state, self.soon = "gap", None
        self._gap(f)

    def _used_up(self) -> None:
        """单子的时间用完了，还是没弄好：这才停下来等他，该关机的关机。循环的早就到了他定的时间，只是没收好尾：照做到哪写结果，不等人。"""
        if self.laps is not None and self.laps.over:
            if self.item is not None:
                self._note(self._so_far(self.item), t("chain.time_up"))
                self.i += 1
            return self._finish()
        if self.key == "guard11":
            return self._stuck(t("guard11.list_end"), "time")
        self._stuck(t("chain.used_up", n=len(self.rescues), why=self.why), self.key)

    # ---- 反复打奇波：替没人在的时候答话 ----
    def _cut(self, how: str, why: str, say: str, then: str = "next", soft: bool = False) -> None:
        """叫停。soft：反复打奇波自己正好在收尾的，只记下停好以后做什么，不再叫：那是马上放手，等级、编队调不回去。"""
        self.cut = Cut(how, why, then, self.clock())
        if soft and (self.last is not None and self.last.hunt is not None and self.last.hunt.closing or actions.closing_hunt()):
            return
        actions.stop_all(why=say)
        self.ours = actions.stopped_at()

    # ---- 给哪个号做的 ----
    @staticmethod
    def _seen() -> str:
        """这一刻在画面上认准的是哪个号。说不准、没人盯着号的是空的。"""
        return account.proven() if account.kept() is not None else ""

    def _claim_task(self) -> None:
        """单子叫起来的任务，进了游戏、动手以前照 who 对一遍（account.meet）。只管单子自己开的：隔着时间等的时候他自己点的开始不受它管。"""
        account.expect(lambda: self.who if self.opening or self.state == "doing" else "", lambda: self.waived)

    def _mind_who(self, f) -> None:
        """每一拍：还没有主的单子，头一次认准的是谁就是谁的；动起来以后认准是另一个号的，停下来等他。等着到点的时候不停：他可能自己在玩别的号，到时候换回来就行。"""
        if not (now := self._seen()) or self._shut():
            return
        self.who, self.waived = self.who or now, False
        if now != self.who and self.state in WORKING and not self.quitting and not self.halted() and (self.state != "doing" or f.phase != "idle"):          # 已经停好了的由 _judge 看：做完了的要先记上
            logger.warning("单子做到一半换了游戏号，停下来等他")
            self.other_account()

    def other_account(self) -> None:
        """认准了，现在是另一个游戏号：停下来等他，不在那个号上往下做，也不重开、不关机。"""
        why = self._other_words()
        if self.state == "doing":
            if self.cut is None or self.cut.then != "halt":
                self._cut(FAILED, why, why, "halt")
        elif self.state in WORKING:
            self._stuck(why, ACCOUNT)

    def _other_words(self) -> str:
        """是给谁定的、现在是谁、点「接着做」会怎样。这会儿认准了的才许改成给它做：只是上次认出来的，说不准他现在开着哪个。"""
        self.shown = self._seen()
        return t("chain.other_last" if account.kept() is not None and not self.shown else "chain.other_account", his=account.called(self.who) or t("chain.who_his"), now=account.called(account.other(self.who)) or t("chain.who_now"))

    def _change_who(self, now: str) -> None:
        """他看过那句话、点了「接着做」：单子从这里起给 now 做。以前那个号点过的头都不算数：用卡、放生、派驻的凭证自己记着号，换了就不认；整张单子用卡点的那一次头，也在这里去掉。
        没做完的跑图、捡蛋、宝箱从头来：飞过哪几段、走到过哪里是以前那个号的。"""
        logger.info("他说单子改成给现在这个号做")
        self.who = now
        if self.nod is not None:
            list_cards.end(self.nod, list_cards.OTHER)
            self._no_cards(list_cards.OTHER)
        if self.laps is not None:                              # 今天做过的是以前那个号的，下一遍照样去做
            self.laps.days, self.laps.redo = {}, {}
        for item, part in zip(self.plan.items[self.i:], self.parts[self.i:]):
            if item.kind != HUNT:
                part.rest, part.marks = Rest(), set()

    def _mind_hunt(self, f) -> None:
        loop = actions.hunting()
        if loop is None:
            return
        special = loop.run["special"]
        if self.plan.special == NEXT:                          # 全队倒下过的，流程没问就自己先放着那只了（hunt_loop._stood_up）：也是碰到了一只
            apart = len(loop.run.get("unmet") or ())
            self.unmet = apart if self.unmet is None or self.marked else min(self.unmet, apart)          # 早先标过的那只不算碰到新的，和答它的时候一样
            self.left = self.left or apart > self.unmet
            self.marked = special is not None and special.get("old") is True
        if self.left and special is None and self.cut is None:           # 流程放手了，位置也记下了。在它放手以前叫停，收尾时又会问一遍
            return self._cut(DONE, t("chain.met"), t("chain.met"))
        question = loop.question
        if question is not None and loop._answer is None:
            pick = ANSWERS.get(question.key)
            if pick in question.options:
                fresh = question.key == "yours" and (special or {}).get("old") is not True          # 早先标过的那只不算碰到新的
                logger.info("没人在，照单子替他答「%s」：%s", question.key, pick)
                if actions.answer_hunt(question.key, pick):
                    self.left = self.left or fresh and self.plan.special == NEXT
            elif self.cut is None and not (getattr(getattr(loop.port, "order", None), "anyway", False) and self._own(question.key)):
                self._cut(FAILED, t("chain.asked", what=question.text.partition("。")[0]), t("chain.asked_stop"), "early")
            return
        if f.hunt is not None and f.hunt.held and self.cut is None:
            self.held = self.clock() if self.held is None else self.held
            if self.clock() - self.held >= HELD_S:
                self._cut(FAILED, f.hunt.held.partition("。")[0], t("chain.asked_stop"), "early")
        else:
            self.held = None

    @staticmethod
    def _own(key: str) -> bool:
        """单子上写明照样开始，流程自己会答的那几问。"""
        from src.tasks.hunt_hands import ANYWAY
        return key in ANYWAY

    # ---- 停下来等他 ----
    def _stuck(self, why: str, key: str = "", tell: bool = True) -> None:
        """不再试了，等他来。key 是哪一种缘故。要他来才行的（WAITS、号被退出来了）、说好了绝不关的（_never_off）不关机；时间用完了才停的，勾了「没做完也关」就关。"""
        self.state, self.why, self.key, self.soon, self.cut, self.clean, self.reasked = "stuck", why, key, None, None, False, False
        hunting.answers.clear()
        logger.info("挂机单子停在第 %d 样：%s", self.i + 1, why)
        never = self._never_off() if self.plan.off else ""
        if self.plan.off and self.plan.off_anyway and key not in WAITS and not never and not self._shut():
            self._note(FAILED, why)
            return self._leave("stuck")
        self.stay = never or (t("chain.stay_waits") if self.plan.off else "")
        power.stay_up(False)
        if tell:
            self.host.chain_tell(t("chain.stuck_tell", n=self.i + 1, why=why), Press("", "see_chain"))

    # ---- 做完、关机 ----
    def _finish(self) -> None:
        if self.laps is not None and not self.laps.over:       # 单子上都是每天那几样的，没做成的原地隔一阵补；有能反复做的，下一遍再补
            return None if len(self._daily()) == len(self.whole) and self._back_over() else self._next_lap()
        if self.laps is None and self._back_over() or self._give_back():
            return
        if not self.plan.off:
            return self._over("done", "")
        rows = [*(self.laps.before if self.laps is not None else ()), *self.rows]
        left, some = self._undone(rows), any(row.how in (DONE, PART) for row in rows) or self.on_way and TRIES
        out = kicked.held()
        if why := t("chain.stay_out", why=t(f"case.{out.case}.short")) if out is not None else self._never_off():
            return self._stay_on(why)
        if left and not self.plan.off_anyway:
            return self._stay_on(t("chain.stay_undone", names="、".join(dict.fromkeys(KINDS[row.kind].name for row in left))))
        if some:
            return self._leave("done")
        if not left:                                           # 全是他自己跳过的
            return self._stay_on(t("chain.none_done"))
        self.why = left[-1].why
        self._leave("stuck")

    @staticmethod
    def _undone(rows) -> list:
        """没有真的做完的那几行：没做成的；外服只先试了一个、他还没说做对没有的，也算。他自己点了跳过的不算。
        循环的一样做了好几遍，只看最近那一遍：前天没捡成、昨天捡成了的不算没做完。到了他定的时间才停在半路的（PART）也不算：时间是他定的。"""
        last = {}
        for row in rows:
            last[row.kind, row.name] = max(row.lap, last.get((row.kind, row.name), 0))
        return [row for row in rows if row.lap == last[row.kind, row.name] and (row.how == FAILED or row.kind != RUN and actions.doubt(row.kind))]

    def _never_off(self) -> str:
        """哪个勾都不管用、绝不关机的：为什么。没有是空的。"""
        if self.unseen:
            return t("chain.stay_special")
        return t("chain.stay_owes") if any(one.kind == HUNT and kinds.owes(one) for one in self.whole or self.plan.items) else ""

    def _stay_on(self, why: str, end: str = "done") -> None:
        """要关机的，不关了：为什么写进小结。"""
        self._over(end, why)
        self.stay = why if self.plan.off else ""

    def stays_on(self) -> str:
        """勾了关机、又没关的，为什么，一句话。停着等他的、做完了还没点「知道了」的才有，手机上也写它。"""
        return f"{self.why.rstrip('。')}。{self.stay}" if self.stay and self.state == "stuck" else self.stay if self.state == "over" else ""

    def _save(self, end: str, why: str, quiet: bool = False) -> None:
        self.end, self.why = end, why
        if end in ("stopped", "stuck"):                        # 停在半路的：做到一半先放着的那几样（过了 4:05 先去做新一天的、走到头正要补的）也各写一行，用掉的卡都在它的账上
            self.rows += [chain.done_of(part.kept) if (part := self.parts[n]).kept is not None else self._row(HALTED if end == "stopped" else FAILED, "", n=n) for n in self._aside(len(self.rows))]
        if self.nod is not None:                               # 点的头只管这一张，怎么结束的都到此为止
            list_cards.end(self.nod, list_cards.DONE if end == "done" else t("chain.cards_over"))
            self.nod = None
        timed = self.laps.over if self.laps is not None else self.on_time          # 数着秒点了「别关机」的会再来一遍，账已经收了
        self.rows, self.laps = list(met_once((*(self.laps.before if self.laps is not None else ()), *self.rows))), None
        self.report = Report(end, self.began, self._stamp(), tuple(self.rows), why, tuple(self.rescues), timed)
        self.host.chain_once()                                 # 关机的两个勾、循环到几时只管这一次
        kept = self.report.row()
        self.host.chain_keep(chain_on=None, chain_last=kept, **({} if quiet else {"chain_past": kept}))          # 后一份点了「知道了」还留着，那一页上找得到

    def _over(self, end: str, why: str, quiet: bool = False, tell: bool = True) -> None:
        """不往下做了：留着小结等他看。quiet：还没开始就取消的，没什么可看。tell：做完了弹不弹一句，他就在跟前的不弹。"""
        power.stay_up(False)
        hunting.answers.clear()
        self.sight.finish()
        self.stay = ""
        self._save(end, why, quiet)
        if quiet:
            host = self.host
            self._clear()
            self.report = None
            return host.chain_keep(chain_on=None, chain_last=None)
        self.state = "over"
        if tell and end in ("done", "missed"):
            tried = self._tried()
            self.host.chain_tell("。".join(filter(None, (self.look(None).title, why.rstrip("。"), tried.rstrip("。")))), Press("", "say_right") if tried else Press("", "see_chain"))

    def _tried(self) -> str:
        """这张单子里有外服先试过的、他还没说做对没有：请他去说一声的那句。没有是空的。做着的时候不问，全做完了才说。"""
        return t("chain.over_tried") if any(row.kind in (EGG, CHEST) and actions.doubt(row.kind) for row in self.rows) else ""

    def _leave(self, end: str) -> None:
        """先把小结存好，再倒数。"""
        self.sight.finish()
        self._save(end, self.why if end == "stuck" else "")
        self.host.chain_save()
        self.state, self.until, self.told = "count", self.clock() + COUNT_S, False
        self.heard = actions.stopped_at(), actions.backed_out()
        logger.info("%.0f 秒以后关机", COUNT_S)
        self.host.chain_tell(t("chain.off_tell"), Press("", "chain_stay"))

    @staticmethod
    def _wanted(f) -> bool:
        """他点了别的「开始」、去看家园仓库了、别的程序占着：人就在电脑前，不关了。软件自己做的那几件（quiet）不算。"""
        return f.phase != "idle" or bool(f.owner) or f.chore is not None and f.chore.ok is None and not f.chore.quiet

    def _count(self, f) -> None:
        if self._wanted(f):
            return self.keep_on(t("chain.stay_used"))
        left = self.until - self.clock()
        if left <= AGAIN_S and not self.told:
            self.told = True
            self.host.chain_tell(t("chain.off_soon", n=round(AGAIN_S)), Press("", "chain_stay"))
        if left <= 0:
            self.host.chain_save()
            self.state, self.until = "settle", self.clock() + SETTLE_S

    def _settle(self, f) -> None:
        if self._wanted(f):
            return self.keep_on(t("chain.stay_used"))
        if self.host.chain_settled() or self.clock() >= self.until:
            from ok import og
            power.close_game(og.device_manager)
            self.state, self.until = "closing", self.clock() + CLOSE_S

    def _closing(self, f) -> None:
        from ok import og
        if self._wanted(f):
            return self.keep_on(t("chain.stay_used"))
        if not power.game_gone(og.device_manager) and self.clock() < self.until:
            return
        power.stay_up(False)
        if why := power.shut_down():
            return self._stay_on(t("chain.off_failed", why=why), self.end)
        self.state = "off"
        self.host.chain_leave()

    # ---- 说成什么样 ----
    def _ends_at(self, f, begin) -> str:
        """「大约 8:40 全部做完（不算捡蛋）」。一样都估不出来的不说。循环的写第几遍、做到几时。"""
        if self.laps is not None:
            return t("chain.lap", n=self.laps.lap, when=when_words(self.plan.ends, self.now() if self.plan.ends - self.now() < timedelta(hours=20) else None))
        if f is None or self.part.kept is not None:
            return ""
        todo = replace(self.plan, items=self.plan.items[self.i + (self.state == "doing"):])
        now, first = self.now(), 0
        if self.state == "doing":
            whole = KINDS[self.item.kind].minutes(self.item, f, False)
            first = f.left if f.left is not None else max(0, (whole or 0) - self.part.spent - self._spent())
        more, unknown = kinds.total(todo, f, now, begin + timedelta(minutes=first))
        if self.state in ("gap", "retry") and more and self.item is not None and self.item.kind == HUNT:
            more = max(1, more - self.part.spent)              # 打过的那一段不用再打
        if not first + more:
            return ""
        end = begin + timedelta(minutes=first + more)
        return t("chain.ends_but" if unknown else "chain.ends", time=f"{end.hour}:{end:%M}", names="、".join(unknown))

    def can_confirm(self):
        return self.state == "armed" or (self.state in (*WORKING, "rest") and (self.laps is None or not self.laps.over))

    def version_jobs(self):
        """后面还要他确认的项目。已经跳过，只回去还等级的那一趟不算。"""
        repeated = self.state == "armed" or self.laps is not None
        items = self.whole if repeated else self.plan.items
        first = 0 if repeated else self.i + int(self.state == "doing")
        kept = self.part.no if repeated else self.i
        for n, item in enumerate(items):
            if n < first or n == kept and self.part.kept is not None:
                continue
            if item.kind == HUNT:
                yield n, "farm"
            elif self.nod and kinds.catching(item.kind):
                yield n, "catch"

    def look(self, f) -> Now:
        """这一刻怎样了。f 只拿来估几点做完，没有就不写。"""
        if self.state == "idle":
            return Now()
        rows = self._rows_done(self.now())
        if self.state in (*WAITING, *WORKING, "stuck"):
            now = self.state if self.state in ("doing", "stuck") else "doing" if self.state == "retry" else "next"
            rows += [Row(kinds.called(one), now if i == self.i else "next", self.why if self.state in ("stuck", "retry") and i == self.i else "") for i, one in enumerate(self.plan.items) if i >= self.i]
        rows += self._rescued()
        title, line, presses, tone = getattr(self, f"_says_{'leaving' if self.state in LEAVING else 'working' if self.state in ('gap', 'doing') else self.state}")(f)
        line += self.stay if self.state == "stuck" else ""
        if self.state in (*WAITING, *WORKING, "stuck"):
            line = "\n".join(filter(None, (line, self._cards_words())))
            presses = (*presses, Press(t("chain.no_cards"), "chain_no_cards", None, "plain")) if self.nod is not None else presses
        if self.can_confirm():
            lang, number = version = guard11.current()
            upcoming = (self.state == "armed" and lang == guard11.game_version.CN
                        and self.now().timestamp() < guard11.UPDATED_AT <= self.alarm.at.timestamp())
            missing = not guard11.agreed(version)
            risks = set()
            if upcoming or missing:
                for n, job in self.version_jobs():
                    if self.state == "armed" and n < len(rows):
                        rows[n] = replace(rows[n], note=t(f"guard11.arm_{job}"))
                    risks.add(job)
            if risks and missing:
                if self.state not in ("armed", "retry"):
                    line = "\n".join(filter(None, (line, *(t(f"guard11.arm_{job}") for job in sorted(risks)))))
                presses += (Press(t("guard11.confirm"), "chain_confirm_version", tuple(sorted(risks)), "primary"),)
        return Now(self.state, title, line, tuple(rows), presses, tone)

    def _rows_done(self, now: datetime) -> list:
        """做过的几样。循环的写第几遍、几点开始的；还留着的特殊奇波一只一行，写在哪，过了凌晨 4 点的写已经换掉了。正循环着的，前面几遍合成一行。now 是看的时候几点。"""
        each, many, today = [], max((row.lap for row in self.rows), default=1) > 1, chain.day_at(now)
        for row in self.rows:
            name = t("chain.lap_row", n=row.lap, name=row.name) if many else row.name
            each.append([Row(name, row.how, "，".join(filter(None, (f"{t('chain.date', month=int(row.at[5:7]), day=int(row.at[8:10]))} {row.at[11:]}" if many and row.at else "", self._row_words(row, today))))), *(Row(words, state) for state, words in self._lefts(row, today))])
        more, count = len(each), 0
        while more and (more == len(each) or count + len(each[more - 1]) <= ROWS_MOST):          # 从后往前，一样一样整个留
            more -= 1
            count += len(each[more])
        rows = [*([Row(t("chain.rows_more", n=more), "tried")] if more else []), *(line for one in each[more:] for line in one)]
        if self.laps is not None and (before := self.laps.before):
            told = Report("done", rows=met_once(before))
            counts = Done("", "", found=told.found, met=tuple(one for row in told.rows for one in row.met), cards=told.cards)
            rows.insert(0, Row(t("chain.laps_before", n=self.laps.lap - bool(self.laps.lap > max(row.lap for row in before))), "done", "，".join(filter(None, (t("chain.laps_did", all=len(before), good=told.good), self._row_words(counts, today))))))
        return rows

    @staticmethod
    def _lefts(row, today: str) -> list:
        """没抓到的每一只：(left 还在那里、gone 过了 4 点已经换掉, 怎么说)。不知道是哪一天的当还在。"""
        return [(state, t(f"chain.{state}_at", who=who or t("chain.left_who"), place=place)) for how, who, place, _id, *day in row.met if how == chain.LEFT for state in ("gone" if day and day[0] < today else "left",)]

    @classmethod
    def _row_words(cls, row, today: str) -> str:
        lefts = [state for state, _words in cls._lefts(row, today)]
        count = lambda key, how: t(f"chain.{key}", n=n) if (n := sum(one[0] == how for one in row.met) if how != chain.LEFT else lefts.count("gone" if key == "gone" else "left")) else ""
        said = [row.why, t("chain.took", n=row.minutes) if row.minutes else "", t("chain.found", n=row.found) if row.found else "",
                count("caught", chain.CAUGHT), count("ran", chain.GONE), count("stayed", chain.LEFT), count("gone", chain.LEFT), t("chain.cards", n=row.cards) if row.cards else ""]
        return "，".join(filter(None, said))

    def _row_line(self, row) -> str:
        """写进日志的一行，留着的写在哪。"""
        today = chain.day_at(self.now())
        return "，".join(filter(None, (f"第 {row.lap} 遍 {row.name}", t(f"chain.how_{row.how}"), self._row_words(row, today), *(words for _state, words in self._lefts(row, today)))))

    def _says_rest(self, f) -> tuple:
        left = left_words(self.ready - self.clock())
        line = t("chain.rest_here") if self.yields else t("chain.rest_line", left=left) if self.parts else t("chain.rest_day", left=left)
        return t("chain.rest", n=self.laps.lap), line + self._ends_at(f, self.now()) + t("chain.armed_mind"), (Press(t("chain.cancel"), "chain_cancel", None, "plain"),), "text"

    def _says_armed(self, f) -> tuple:
        late = self.alarm.late(self.clock())
        line = t("chain.armed_late", why=self.why.rstrip("。")) if late >= 0 and self.why else t("chain.armed_left", left=left_words(-late)) if late < 0 else t("chain.armed_now")
        line += (self._ends_at(f, self.alarm.at) if late < 0 else "") + self._armed_who() + t("chain.armed_mind") + (t("chain.armed_desk") if f is not None and f.where == "desk" else "")
        when = when_words(self.alarm.at, self.now())
        return t("chain.armed", when=when if when.endswith("）") else when + " "), line, (Press(t("chain.cancel"), "chain_cancel", None, "plain"),), "text"

    def _armed_who(self) -> str:
        """只给哪个号做。只用过一个号的不说。"""
        if account.kept() is None or len(account.at().known) < 2:
            return ""
        return t("chain.armed_who", who=account.called(self.who)) if self.who else t("chain.armed_who_none")

    def _then_off(self) -> str:
        """做完以后关不关机。循环的是到了他定的时间才关，说「都做完就关机」他会以为做完一遍就关。"""
        return "" if not self.plan.off else t("chain.then_off_until" if self.laps is not None else "chain.then_off")

    def _says_working(self, f) -> tuple:
        off = self._then_off()
        halt = Press(t("chain.cancel"), "chain_cancel", None, "plain")
        if self.state == "gap":
            return t("chain.gap", n=self.i + 1, all=len(self.plan.items)), self._ends_at(f, self.now()) + off, (halt,), "text"
        title = t("chain.skipping") if self.cut is not None else t("chain.giving") if self.part.kept is not None else t("chain.doing", n=self.i + 1, all=len(self.plan.items))
        return title, self._ends_at(f, self.now()) + off, (Press(t("chain.skip"), "chain_skip", None, "plain", self.cut is None), halt), "text"

    def _says_retry(self, f) -> tuple:
        clock, until = self.clock(), self.now().astimezone(BEIJING)
        if self.back:                                          # 软件刚重新打开：倒数完就接着做
            return (t("chain.back", n=max(1, ceil(self.ready - clock))), t("chain.back_line", n=min(self.i + 1, len(self.plan.items)), all=len(self.plan.items)) + self._then_off(),
                    (Press(t("chain.back_no"), "chain_cancel", None, "plain"), Press(t("chain.back_go"), "chain_go_on", None, "plain")), "text")
        until += timedelta(seconds=min(self.limit - clock, 10 * 86400))
        if self.key == "guard11":
            title, line = t("guard11.list_title"), t("guard11.list_wait", until=when_words(until, self.now()))
        else:
            title = t("chain.retry", n=min(self.i + 1, len(self.plan.items)))
            line = t("chain.retry_clean", why=self.why) if self.clean else t("chain.retry_line", why=self.why, left=left_words(self.ready - clock), until=when_words(until, self.now()))
        return (title, line + self._then_off(),
                (Press(t("chain.retry_now"), "chain_go_on", None, "plain"), Press(t("chain.skip"), "chain_skip", None, "plain", self.item is not None), Press(t("chain.cancel"), "chain_cancel", None, "plain")), "text")

    def _says_stuck(self, f) -> tuple:
        return (t("chain.stuck", n=self.i + 1), f"{self.why.rstrip('。')}。{t('chain.stuck_line') if self.key != ACCOUNT else ''}",
                (Press(t("chain.go_on"), "chain_go_on"), Press(t("chain.skip"), "chain_skip", None, "plain"), Press(t("chain.cancel"), "chain_cancel", None, "plain")), "bad")

    def _says_leaving(self, f) -> tuple:
        stay = Press(t("chain.stay"), "chain_stay"),
        if self.state != "count":
            return t("chain.off_now"), t("chain.off_wait"), stay, "bad"
        line = "chain.off_line_stuck" if self.end != "done" else "chain.off_line_timed" if self.on_time else "chain.off_line_partly" if self.partly else "chain.off_line"
        return t("chain.off_count", n=max(1, ceil(self.until - self.clock()))), t(line, why=self.why.rstrip("。")), stay, "bad"

    @property
    def on_time(self) -> bool:
        """是到了他定的时间才停的，不是都做完了。"""
        return self.report is not None and self.report.how == "done" and self.report.timed

    @property
    def partly(self) -> bool:
        """走到头了，可是还有没做完的：不能说「都做完了」。"""
        return self.report is not None and bool(self._undone(self.report.rows))

    def _rescued(self) -> list:
        """小结底下的那几行：自己想过的办法，最近几回。放在单子下面跟着滚：写进上面那段话里，首页那一小块会把按钮顶出去。"""
        tried = self.report.rescues if self.state == "over" and self.report is not None else ()
        more = len(tried) - TOLD_MOST
        return [Row(one, "tried") for one in (*tried[-TOLD_MOST:], *([t("chain.over_more", n=more)] if more > 0 else []))]

    def _says_off(self, f) -> tuple:
        return t("chain.off"), "", (), "text"

    def _says_over(self, f) -> tuple:
        report = self.report
        said = dict(good=report.good, all=max(len(report.rows), report.good), found=report.found)
        long = report.began[:10] != report.ended[:10] and report.laps > 1          # 做了好几天的，光写几点看不出是哪天
        line = "".join(filter(None, (t("chain.over_time", begin=report.began[5 if long else 11:], end=report.ended[5 if long else 11:]) if report.began else "", t("chain.over_found", n=report.found) if report.found else t("chain.over_none") if report.rows else "",
                                     t("chain.over_caught", n=report.caught, cards=report.cards) if report.cards else "")))
        go = (Press(t("chain.go_daily"), "say_right"),) if (tried := self._tried()) else ()
        return t(f"chain.over_{'timed' if self.on_time else 'partly' if report.how == 'done' and self.partly else report.how}", **said), "\n".join(filter(None, (report.why, line, t("chain.over_rescues", n=len(report.rescues)) if report.rescues else "", tried))), (*go, Press(t("alert.ok"), "chain_ok", None, "plain")), "text" if report.how == "done" else "bad"

    def bring_back(self, saved, left, host, cut=None) -> None:
        """打开软件时：上回的小结还没点「知道了」的摆出来；做到一半软件就没了的（left 是那时候记的 chain_on），说一声没做完。
        cut：存着的那份写得更清楚的，照它说（cut_report）。自己接着做的不走这里：先 put()。"""
        if self.on or self.report is not None:
            return
        self.host = host
        report = Report.of(saved) or cut
        if isinstance(left, dict) or cut is not None:
            host.chain_once()
        if isinstance(left, dict) and report is None:
            names = [name for name in (left.get("names") or ()) if isinstance(name, str)] if isinstance(left.get("names"), list) else []
            report = Report("closed", why=_closed(str(left.get("at") or ""), "、".join(names)))
        if report is not None:
            self.report, self.state, self.rows = report, "over", list(report.rows)
            host.chain_keep(chain_on=None, chain_last=report.row())


    # ---- 关掉再开，接着做 ----
    def goes_on(self) -> bool:
        """断在这里的话，有没有可接着的。他叫停了、还没停好的也算没有：这时候断了，不许再接着做他叫停的事。"""
        return self.state in (*WAITING, *WORKING, "stuck") and not self.quitting and (self.state in WAITING or not self._stopped())

    def halted(self) -> str:
        """全停了：为什么。没有全停是空的。正等他来抓特殊奇波的也算：这时候软件没了，不许自己重开，那会把游戏关掉、它就没了。"""
        if self.state == "stuck":
            out = kicked.held()
            return out.kind if out is not None else self.key or "stuck"
        return ACCOUNT if self.cut is not None and self.cut.then == "halt" else SPECIAL if self._waits(self.last) and self.last.hunt.caught else ""

    def mark(self) -> tuple:
        """走到哪一步了。它一变就该重新存一份，平时隔一阵存一份。叫停了、停好以后怎么办也算：他刚点了跳过软件就没了的，不能又从它做起。"""
        return self.id, self.state, self.i, self.sight.world, self.sight.lost, len(self.rescues), len(self.cleans), self.tries, self.paid, self.halted(), self.cut.then if self.cut is not None else "", self.laps.lap if self.laps is not None else 1, self.nod is not None, self.who, self.unseen          # 收回了用卡的，马上存：重开以后也不能又抓

    def snapshot(self) -> dict:
        """现在的样子，能直接存成 JSON。没有可接着的（没开始、做完了、他停的、正要关机）是空的：存着的那份要删掉。halted 有字的是全停了，不许自己接着做。
        时刻写成北京时间、或者 time.time() 那样的秒数（deadline）：单调时钟过了重启就不能用。"""
        if not self.goes_on():
            return {}
        clock, now, item, i, state = self.clock(), self.now().astimezone(BEIJING), self.item, self.i, self.state
        when = lambda at: (now + timedelta(seconds=min(at - clock, 30 * 86400))).isoformat(timespec="seconds")
        parts, rows = [part.row() for part in self.parts], [asdict(row) for row in self.rows]
        if self.state == "doing" and self.last is not None:    # 正做着的这一回也算上
            f, part, row = self.last, self.part, parts[self.i]
            row["spent"] += self._spent()
            row.update(got=part.got + f.found, killed=part.killed + self._fell(f), rest=asdict(kinds.rest_of(item, f, row["spent"], part.rest)))
        laps, since = self.laps.row() if self.laps is not None else None, self.since
        if state == "doing" and self.cut is not None and self.cut.then in ("next", "later") and self.part.kept is None:          # 说好了做下一样、还没停好：这时候断了，别又从它做起
            rows.append(asdict(self._row(self.cut.how, self.cut.why, self.last)))
            parts[i]["again"] = self.cut.then == "later" and not self.part.rounds
            if laps is not None and KINDS[item.kind].daily:     # 这一样今天算做过了；太久了先放下的，今天还要补
                told = Laps.of(laps)
                told.did(self.part.no, self.part.lap_day, parts[i]["again"] and len(self._daily()) < len(self.whole))
                laps = told.row()
            i, state, since = i + 1, "gap", None
            item = self.plan.items[i] if i < len(self.plan.items) else None
        spent = parts[i]["spent"] if item is not None else 0
        left = self.limit - clock if self.limit < float("inf") else None
        return {"v": 1, "id": self.id, "state": state, "list": self.plan.row(), "index": i, "progress": {"parts": parts, "rows": rows}, "began": self.began,
                "at": self.alarm.at.isoformat() if self.state == "armed" else "", "ready": when(self.ready) if self.state == "rest" or self.state == "retry" and not self.clean else "",
                "deadline": now.timestamp() + left if left is not None else None, "left": left, "hours_left": max(0, item.hours - spent / 60) if item is not None and item.kind == HUNT else None,
                "world_seen": self.sight.world, "check_title": self.sight.lost,
                "rescues": len(self.rescues), "restarts": len(self.cleans), "tried": list(self.rescues), "cleans": [at.isoformat() for at in self.cleans],
                "halted": self.halted(), "why": self.why, "key": self.key, "clean": self.clean,
                "pending_version": guard11.pending() if self.clean and state == "retry" and (self.nod or any(one.kind == HUNT for one in self.whole)) else None,
                "tries": self.tries, "failed": self.failed, "paid": self.paid, "on_way": self.on_way, "unseen": self.unseen, "stay": self.stay,
                "whole": [asdict(one) for one in self.whole], "laps": laps, "nod": self.nod.row() if self.nod is not None else None, "nod_id": self.nod_id, "nod_why": self.nod_why,
                "since": since.isoformat() if since is not None else ""}

    @classmethod
    def resume(cls, saved, now: datetime, clock=time.monotonic, today=lambda: datetime.now(BEIJING), who: str = ""):
        """把 snapshot() 存的变回来，从断的地方接着做；读不懂、没有可接着的是 None。now 是现在几点（带时区）。
        一律不算他亲手点的：号被退出来了还拦着的，头一拍就停下来等他。停着等他的，变回来还是停着等他。host 由外壳补上，放回去用 put()。
        who：存着的是给哪个号定的（chain_save.Saved.account），空的是断以前还没认准过。"""
        try:
            if saved["v"] != 1 or saved["state"] not in (*WAITING, *WORKING, "stuck"):
                return None
            made, at = cls(clock, today), clock()
            then = lambda text: at + (datetime.fromisoformat(text) - now).total_seconds() if text else at
            made.who = who
            made.plan, made.id = chain.Plan.of(saved["list"], tuple(KINDS)), str(saved["id"])
            made.parts, made.rows = [Part.of(row) for row in saved["progress"]["parts"]], [chain.done_of(row) for row in saved["progress"]["rows"]]
            made._take_up(saved, at, now)
            made.i, made.tries, made.failed, made.paid = (int(saved[name]) for name in ("index", "tries", "failed", "paid"))
            if not len(made.plan.items) == len(made.parts) == len(saved["list"]["items"]) or not len(made.rows) == made.i <= len(made.parts):
                return None                                    # 有一样现在认不得了：对不上号，不猜
            made.began, made.why, made.key, made.on_way = str(saved["began"]), str(saved["why"]), str(saved["key"]), saved["on_way"] is True
            made.sight = kicked.Sight(saved.get("world_seen") is True, saved.get("check_title") is True)
            made.unseen, made.stay = saved.get("unseen") is True, str(saved.get("stay") or "")
            made.rescues, made.cleans = [str(one) for one in saved["tried"]], [datetime.fromisoformat(one) for one in saved["cleans"]]
            left = saved.get("left")                           # 存的那一刻还剩几秒。电脑的钟会倒退、跳走，光看几点不行
            left = min(left, LEFT_H * 3600) if type(left) in (int, float) and isfinite(left) else SPAN_H * 3600.
            made.limit, made.state = at + (min(left, saved["deadline"] - now.timestamp()) if saved["deadline"] is not None else left), saved["state"]
            if made.laps is not None and made.laps.over:       # 收着尾断的：重新给一段收尾的时间，不然接回来就说时间用完了、停在那里等人
                made.limit = at + WIND_S
            if saved["halted"] and made.state != "stuck":      # 正等着他来的时候断的：还是等他
                made.state, made.key, made.why = "stuck", str(saved["halted"]), made.why or t("chain.cut_off")
            elif made.state == "armed":
                made.limit = float("inf")                      # 到点开始的时候才算
                made.alarm = chain.Alarm(then(saved["at"]), datetime.fromisoformat(saved["at"]))
                if made.alarm.late(at) > 0:                    # 软件断着的时候过了点：不算错过，接着就开始
                    made._start_off(None)
                    made.state, made.ready, made.why, made.back = "retry", at + BACK_S, t("chain.cut_off"), True
            elif made.state == "rest":
                made.ready = max(at + BACK_S, then(saved["ready"]))
            elif made.state != "stuck":
                if not saved["clean"]:                         # 不是自己叫的重开，是崩了、断电了：也算一回自救。正做着的时候断的，才算断在它上面
                    made.part.breaks += saved["state"] == "doing"
                    made.tries += 1
                    made.rescues.append(t("chain.try", time=f"{now.astimezone(BEIJING):%H:%M}", n=min(made.i + 1, len(made.parts)), why=t("chain.cut_off"), how=t("chain.try_wait", left=left_words(0)), k=max(1, made.part.breaks)))
                    logger.info("自救第 %d 回：%s", len(made.rescues), made.rescues[-1])
                made.ready = max(at + BACK_S, min(then(saved["ready"]), at + WAITS_M[-1] * 60)) if saved["state"] == "retry" else at + BACK_S
                made.state, made.why, made.back = "retry", made.why or t("chain.cut_off"), made.ready <= at + BACK_S
        except (KeyError, TypeError, ValueError, AttributeError):
            logger.warning("上回的单子没读出来，不接着做", exc_info=True)
            return None
        if (made.state == saved["state"] == "retry" and saved.get("clean") is True
                and (made.nod or any(one.kind == HUNT for one in made.whole))):
            guard11.resume_pending(saved.get("pending_version"))
        made._claim_task()
        if made.state != "stuck":
            power.stay_up(True)
        return made

    def _take_up(self, saved, at: float, now: datetime) -> None:
        """循环的账、点过的头接回来。老版本存的没有这几格，就是只做一遍、没点过。头读不懂的当没点过：说不准他同意的是什么。"""
        self.whole = tuple(chain.Item.of(one, tuple(KINDS)) for one in saved.get("whole") or saved["list"]["items"])
        self.laps = Laps.of(saved["laps"]) if saved.get("laps") else None
        if None in self.whole or not all(0 <= part.no < len(self.whole) for part in self.parts) or (self.laps is not None) != bool(self.plan.until):
            raise ValueError("循环的单子对不上号")
        if self.laps is not None:
            self.time_up, self.lap_at = at + (self.plan.ends - now).total_seconds(), at
        self.nod = list_cards.Nod.of(saved.get("nod"))
        self.nod = self.nod if self.nod is not None and self.nod.list == self.id else None
        self.nod_id, self.nod_why = str(saved.get("nod_id") or ""), str(saved.get("nod_why") or "")
        self.since = datetime.fromisoformat(saved["since"]) if saved.get("since") else None


def look_back(saved, now: datetime | None = None) -> Now | None:
    """上一张单子的结果，画成那一页上的样子，没有按钮。saved 是存着的小结；没有、读不懂是 None。now 是看的时候几点：过了凌晨 4 点，留着的那几只已经换掉了。"""
    if (report := Report.of(saved)) is None:
        return None
    shown = Runner.__new__(Runner)
    shown.report, shown.rows, shown.laps, shown.state = report, list(report.rows), None, "over"
    title, line, _presses, tone = shown._says_over(None)
    return Now("over", title, line, (*shown._rows_done(now or datetime.now(BEIJING)), *shown._rescued()), (), tone)


def _closed(at: str, names: str, days: bool = False) -> str:
    """软件中途关了，后面哪几样没有做。days：眼前没有剩下的，是后面几天的没有做。"""
    return t("chain.closed_why", at=at, names=names) if names else t("chain.closed_days" if days else "chain.closed_rest", at=at)


def cut_report(saved: dict, left, why: str = "", ended: str = "") -> Report | None:
    """断在半路、这回不接着做的：存着的那份变成小结，做过哪几样、自己想过什么办法都写上。读不懂是 None。why 是为什么不接着做，ended 是几时断的。"""
    try:
        plan, rows = chain.Plan.of(saved["list"], tuple(KINDS)), tuple(map(chain.done_of, saved["progress"]["rows"]))
        laps, nod = Laps.of(saved["laps"]) if saved.get("laps") else None, list_cards.Nod.of(saved.get("nod"))
        if nod is not None:                                    # 没人接着做了，点过的头到此为止
            list_cards.end(nod, t("chain.cards_over"))
        at = left["at"] if isinstance(left, dict) and isinstance(left.get("at"), str) else str(saved["began"])
        names = "、".join(kinds.called(one) for one in plan.items[len(rows):])
        rows = met_once((*laps.before, *rows)) if laps is not None else rows
        made = Report("closed", str(saved["began"]), ended, rows, _closed(at, names, laps is not None and not laps.over) + why, tuple(saved["tried"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return Report.of(made.row())


_runner: Runner | None = None


def put(made: Runner) -> None:
    """换成接着做的那一份（Runner.resume 的结果）。要在外壳接上以前叫。"""
    global _runner
    _runner = made


def runner() -> Runner:
    global _runner
    if _runner is None:
        _runner = Runner()
    return _runner
