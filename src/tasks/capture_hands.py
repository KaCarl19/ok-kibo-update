"""自动星结的手：进星结界面、换卡、走近、跟住那一只、投、看结果、退出来。约定见 docs/spec/capture.md。

键鼠只从 AI 操控任务的快手（_Quick）出去，这里不导入输入库，也不直接叫输入助手。
照头上的名牌认：特殊奇波走到十米以内，名牌最上面多一行彩色的 SPECIAL。再远只有带米数的标记，那时只走近，不投。认不准就不投。
左键只有两个出口，各过各的关：
- 投卡只有 _Round._throw()：清单点过头、账先落了盘，再连着几眼都压在它身上，才按一下。按了以后没亲眼看到张数少一，就停下来，绝不补。
  在星结界面外面左键是普攻，所以那时候它连快手的把关名单都进不了。
- 关头一次抓到的介绍页只有 shut()：点之前那一刻还要认得出是介绍页，带时限；点过以后没再看清，就不点第二下。
没亲眼看清结果的，一律停下来交给用户。绝不说「它不在了」：外面会接着打，把它打死。
"""
from __future__ import annotations

import logging
import math
from collections import Counter
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from statistics import median
from typing import NamedTuple

import cv2

from src.kibo import camera_rate, capture_plan, level_view, look_down, screen_marker
from src.kibo import capture_view as view
from src.kibo.battle import play
from src.kibo.camera_pitch import LEVEL_DEG
from src.kibo.capture_cards import KINDS
from src.kibo.capture_plan import Choice, Plus, Refused, Stock, Target, chance, choose
from src.kibo.catch_cards import UNREAD
from src.kibo.catch_skips import could_be
from src.kibo.channel.work import Halted
from src.kibo.spot_approach import ACCEL, SPEED, press_seconds

logger = logging.getLogger(__name__)
# 名字 → (键, 中文名)。快手只认这几个
KEYS = {"mode": ("g", "进出星结界面"), "flip": ("`", "翻一页卡"), "throw": ("mouse_left", "投卡"), "forward": ("w", "往前走"), "back": ("s", "往后退"), "dodge": ("shift", "闪避"),
        **{f"slot{n}": (str(n), f"选第 {n} 格的卡") for n in range(1, 6)}}

LIMIT_S, ROUNDS, TRIES = 150., 6, 5         # 一只最多花多久：特殊的难得碰上，旁边挨着别的就多等一会儿，它们会自己走开；最多投几回（没碰到、退回来的也占一回）；一回里瞄好了又走开，最多重瞄几次
FROZEN_S, THAW_S, TAP_S, SETTLE_S = 1., 4., .05, .04    # 画面停住这么久就先全部松开；松开以后再等这么久还不动，才停下（2026-12-27 实机：进星结界面时卡面还没画出来，停了一秒多又动了）；键按多久；推完镜头过多久画面才跟上
LOOKS, LATE_S = 3, .3                       # 连着这么多眼都压在它身上才投；从最后一眼截下来到左键真的按下去，最多这么久
OLD_S = 1.2                                 # 认字慢的电脑：认过名牌的那一眼最多旧这么久，按之前还要再截一张，看弧没断、卡没换
SAME_WAY, NEXT_S = 12., 4.                  # 快做法 volley：投过的那个方向上，左右这么多度以内的都当是它，不再投；这么久没找到下一只就收手
PERCH_S, PERCH_M, HANG_S = 25., 12., 60.    # 快做法 ride：骑着每回只试这么久，最多往前挪几米；一共悬这么久以后不再瞄。2026-12-27 实机四次都中的，从开始瞄到投出去 12 到 30 秒，一次一秒多地往前挪了三到六下；原来是 12 秒、6 米，四次里有两次赶不上
STAND_M, STANDS, STEEP_DOWN, OVER_M, SLIDE = 12., 3, 35., 7.5, 1.5            # 悬着的时候它凑到脚底下来了：往后退到平着离它这么远；进去一回最多退几次；看下去比这还陡（度）、又一直压不住的也退；比它高出这么多的退了照样陡，出去停低一点再来；挪得比算的远，最多到这么多倍（首席手按 S 一秒出去十三米，照前进量的规矩算只有八九米）
HIGH_UP_M = 5.                              # 退开过一次，再走到十米以内又太陡的：比它高出这么多，十米以内怎么站都比三十来度陡
SWAY_DEG, TILT_DEG = 6., 15.                # 放平镜头再挪，仰着的那几度最多还差这么多：挪一段，高低也差了几米；进来的时候没放平过，飞过来那一程放平的，最多差这么多
SIGHTED, SURE_DEG = 8., 12.                 # 头顶的标记这么久以内在画面上看清过、离正中不到这么多度，才拿来算它在哪
LONE_DEG, LONE_DPS = 60., 30.               # 投之前只见过它这一只特殊的：挣脱出来以后头上没有名字、等级一样，离它该在的方向这么多度以内就还是它；好一阵没看到的，每秒再放宽这么多度
TWIN_S = 8.                                 # 投之前这么久以内，它旁边看到过同一种普通的：介绍页上写着这个名字，也可能是那只
DUCK, DUCKS, DUCKED_S, DUCK_M = .8, 2, .5, 6.           # 快做法 dodge：血不到这么多、又挨了一下，退出来闪一下，要比下面的 WEAK 高；一只最多几回；闪完等这么久再进去；一下最多闪出去几米（没量过，往多里算）
EARLY_S, WEAK = 4., .6                      # 快做法：投中了没抓住的，最早这时候又冒出来（真投 4.1 到 5.3 秒）；血不到这么多还在挨打，才先脱战：投完看结果的七八秒不管血，退出来还要跑，所以留多一点
COMPANY_DEG = 35.                           # 快做法：它左右这么近还有别的奇波，就可能走过来挡着，照旧连着三眼
NEARLY_DEG = 4.                             # 快做法：名牌比算出来的高低差这么多度以内，都算压着它
STEADY_S, AIMED_S, ROUGH_S = .3, 1., 2.     # 快做法：准心刚压上时数字先低后高地滚，隔这么久还是它才信；瞄好到记完账这么久以内的，只再要一眼；仰着几度不知道、旁边又一直像是挨着，过这么久才去放平
# 照实机真投的照片定的（2026-12-22）
NAMED_M = 9.                                # 悬着看到名牌、没有米数的，当它斜着离这么远：名牌十来米以内才有
NEAR_M, SHRINK_M, FAR_M = 8., 6.2, 14.      # 名牌十米以内才有，走到这么近就不用再往前；名牌在离镜头 SHRINK_M 以内才跟着变大；看得到名牌时，它离镜头最多这么远
BODY, BIG_M = (1., .9), 3.                  # 不知道是哪种时，当名牌比身子正中高这么多、身子这么大；高出 BIG_M 的是脖子长的大个子
OVER_DEG, FIT_DEG, DROP_DEG = (3.5, 2.5), 2., 20.   # 名牌在准心正上方，左右差不到这么多才算瞄的是它，脖子长的要更正；上下比算出来的身子多出这么多也算；要往下瞄得比 DROP_DEG 还多，就是离得太近
CROWD_DEG, WIDE, CROWD_S, CLEAR = 9., (.6, .3), 1.2, 4        # 它左右这么近有别的名牌，就是挨着；大个子照它占多宽算：从正中到边上是身子大小的这么多倍，再加这么几米（卡有半米来宽，它还会挪一挪）；没有了还要再等这么久，这中间至少看清这么多眼
TALL = 4., 2.4                              # 惹过的不写名字，名牌又高得不像这附近的几种：照叶冠驼算，名牌比身子正中高几米、身子多大
WHOLE_S = 1.                                # 找名牌时平常只看它周围，快一半；隔这么久看一眼整块：贴到跟前的那些，名牌在画面上高出一大截
OVERHEAD = 2, 5                             # 抬头找跟前的大个子看几眼；看到过一次以后看几眼：反复看，总会碰上看漏的那一回
RUSH_DEG = 40.                              # 惹过的从这么偏的地方冲过来，停在人跟前时也会挡着
RISE, PEEK_DEG, SHORT_DEG, GRIP_DEG, HIGH_M, ABOUT_M = (20., 40., 15.), 10., 4., 15., 3., 60.       # 抬头至少、最多抬几度；抬到它自己的名牌落到准心下面这么多度为止，再低就看不到它了。先抬后面那么多看一眼
DECIDE_S, NAMED = 6., 3                     # 不抓的名单上有它、又看不清是哪一种特殊的：从头一次认出名字起最多再看这么久，还不清楚就当点过名；名字认到这么多眼才作数
PACE_DEG, RUN_DEG = 5., 25.                 # 它每秒横着挪这么多度，卡飞过去就碰不到了，不投；再快也快不过后面那个数，是看错了
LEAD = .4, 1.2                              # 卡要飞一秒：慢慢走着的，往它走的那边多瞄它这么多秒的路，最多这么多度，再多就压不住它了
SLIP = .3, .12                              # 量到的镜头转角和推出去的差不到这么多度（再加上推的一成多），先当成量得不准；再多就是游戏自己在转，或者没理鼠标
LOOSE = 2., 4., 10.                         # 仰着几度，说不准的有几度：刚看准了放平时；压着它、又认不出景物的，每秒多说不准几度；超过后面这个数，下次进来重新放平
SAME_DEG, CALM_DEG, SWITCH, KEEP_S = 10., 4., 4, 3.         # 打起来以后不写名字：离它该在的地方不到这么多度的 SPECIAL 才算是它；还没惹过它的话它写着名字，没写的要更近才算。认得出名字、可是离得远的，连着这么多眼没有原来那只才换。这么久没看到，就不知道它该在哪了
CAMERA_M = 1.9                              # 站在地上时镜头离地大约几米：照名牌高低算旁边那只离多远要用
HIT, CALM_S = .03, 4.                       # 血少了这么多就是挨了一下，这么久以内不投，再挨一下就先脱战
LOST_S, GONE_S, STEP_DEG = 1., .8, 48.      # 这么久看不到它就转头找；名牌刚没了这么久以内先别动；每次转这么多，正好每一眼都接得上
BACKS = 4                                   # 离得太近的，退这么多步早就够了
DIM, DIM_M, BLIND = 4, 11., 4               # 标记底下的米数被草、被亮的底色盖住，连着这么多眼都读不出来，就当离它这么远：标记十米以外才有。这样一共最多走这么多步，它其实可能很远
ROAM_M = 28.                                # 跟着它离开出发的地方这么远就不追了：再追就离开这一片，说不定走进首领的圈
SLOW_S = 1.                                 # 走近以后名牌看得见这么久才又走远的，是走得慢的，追得上；成群走开的每秒三米，追不上，等它们转回来
FAR_WALK_M, STEEP_DEG, IDLE_S = 25., 20., 4.        # 标记写着比这还远的不走，请用户先走到二十米以内；比水平线高出、低出这么多度的，在崖上崖下，也不走；走了没走近，站住等它这么久再走
LOOKS_AT, LOOKS_DOWN, PEEK_DOWN = (-8., 10., -28.), (-14., -50.), -50.        # 找它的时候一圈平着看、一圈抬头看、一圈低头看；悬着的时候它总在下面，不抬头看，低头那一圈看到脚跟前；转圈以前先这么低地看一眼，它多半就在脚底下
TAKEN_S, WORDS_S, SHOWN_S, STAY_S, FAILED_S = 2.2, 3.5, 2.3, 2., 9.     # 投中的那只，过这么久名牌早没了；投完过 WORDS_S 才会有字，再过 SHOWN_S 早写完了；写了 STARLINK 再过这么久还在里面，就没有介绍页；一直没写，过这么久算没抓住（没抓住的还没见过）
BLANK, AGAIN_S = (.12, .60), 3.             # 介绍页左边的空白。底下那排按钮里有「一键放生」，离它远远的；点过、按过一下以后，至少隔这么久才许再来一下
OTHER = "抓到了一只，可是特殊的还在那里：抓到的是挨着它的那只。"
UNNAMED = "打起来以后头上不写名字，怕认错，先脱战，等名字出来再抓。"
# 下面这些是猜的，第一次实机照记录改
ENTER_S, PAGE_S, AIM_S, LAST_S = 2., 1.5, 70., 6.                       # 进去、等一页卡停稳、瞄准、记完账等最后那几眼，各最多等多久
WATCH_S, WAIT_S, SAID_S = 12., 5., .8       # 投完最多看多久；这时候一个键都不按，画面停这么久也等；压着它却没有弧，隔多久看一次牌子
RING_S = 40.                                # 看到结果以后，抬头看、平着转一圈、抬着头再转一圈，最多多久
CHECK_S, FRESH_S = 4., 2.5                  # 跟前有过大个子挡着的，抬头看清它走开了，这么久以内不用再抬；要按下去的时候，过了后面这么久就再抬头看一次
WALK_S, WALK_M, STRIDE_S = 12., 4.5, (1., .3)       # 一共最多走多久；每秒大约走几米；步行、骑着坐骑一次最多走多久。准数不知道，坐骑一秒能出去十几米，所以每次只走一点就再看
BACK_S = 1.5                                # 张数少一、又加回来：这么久以内的是碰到了、退一张给他；再晚的才是没碰到（主人的录像：0.73 到 0.84 秒，和 2 到 3 秒）
TROUBLE = (RuntimeError, ValueError, LookupError, TypeError, AttributeError, ArithmeticError, OSError, cv2.error)      # 软件自己出的错。任务停了、要登录那些照样往外抛


@dataclass(frozen=True)
class Ways:
    """快做法，照主人自己抓的那一段（docs/spec/capture.md「快做法」），一样一个开关。前三样也还没在真游戏里投过，见 WAYS。投几张、先记账、不打它、不用幻彩卡，哪一套都一样。"""
    quick: bool = True          # 瞄准就投：准心压着它、数字认出来就按，不等放平、不等居中
    again: bool = True          # 没成马上补：它一挣脱就看得出来，挨打照投，血不到六成才脱战
    side: bool = True           # 等结果的时候边存边认，镜头先对着它原来的地方
    # 下面三样多了新动作，没在真游戏里验过，实机过了再开
    dodge: bool = False         # 挨打了退出来闪一下，再进去
    ride: bool = False          # 跑图：骑着停在它旁边半空就投，不落地。只有跑图路上去抓的开着（route_catch.WAYS），那一条路自己还有一道门
    volley: bool = False        # 普通的几只连着投，不等前一张有结果


SLOW = Ways(*[False] * 6)       # 1.2.3 那一套，加上几处改错（capture.md「快做法」开头列着）
WAYS = SLOW                     # 现在用哪一套。反复打奇波、只抓眼前这一只都照它，一发版就用在玩家的特殊奇波上：实机单子 1 到 5 过了再改成 Ways()


class Spot(NamedTuple):
    """它在哪。"""
    right: float                # 镜头要往右转几度才对着它
    up: float                   # 身子在准心上面几度
    on: bool                    # 看得到它自己的名牌，准心压在它身上
    go: float = 0.              # 还要往前走几米；负的是往后退


class Mark(NamedTuple):
    """特殊奇波头顶上带米数的标记。"""
    right: float
    up: float
    metres: float | None        # 读不出来是 None
    pinned: bool                # 贴在边上：东西在画面外面，指的方向不可靠


class Below(NamedTuple):
    """悬着的时候，看清它的那一眼。"""
    t: float
    down: float                 # 比水平线低几度
    low: float                  # 比人低几米
    flat: float                 # 平着离人几米
    metres: float | None        # 标记写着离人几米；照名牌看到的是 None
    way: float                  # 从开头算起，在镜头右边几度


class Tag(NamedTuple):
    """奇波头上的名牌，位置是等级那一行的。"""
    right: float
    up: float
    size: float                 # 比离得远时大几倍
    level: int | None
    name: str                   # 不带「异色」「星彩」；打起来以后不写名字
    special: str                # 异色、星彩；只看到彩色 SPECIAL 的是「特殊」；普通的是空的


@dataclass(frozen=True)
class Outcome:
    how: str                    # caught 抓到了；gone 画面上明写着它跑了；escaped 它还在，先脱战、走近再来；left 不抓了，交给用户
    why: str                    # 它怎么样了，直接给用户看
    thrown: int = 0             # 用掉几张，说不准的也算
    page: bool = False          # 停在新奇波的介绍页上，没关掉。那里有「一键放生」：谁都别碰，等用户自己关
    back: bool = True           # 已经退回大世界。不是的话，外面一个键都别按，先请用户看一眼
    others: int = 0             # 旁边还看到过几只别的特殊奇波：抓完这只也别接着打，它们可能正在打架，头上没有名字、没有标记
    alone: bool = False         # 头一张就有了结果，又真转过一整圈，旁边没有别的特殊奇波了。不是的话，那个地方就不能接着打：停在介绍页的没转过；
                                # 前一张没抓住的，打起来以后没有名字，后来抓到的说不准就是它，它可能还在十米外、头上也没有标记
    stirred: bool = False       # 投过卡、挨过打：它或者旁边那些可能正追着人，而且打起来以后没有标记
    stuck: str = ""             # 没退回大世界：画面停在哪、请用户按什么。他弄好以后就不能再说了，照做的话是普攻、是投卡
    unsure: bool = False        # 投出去一张，没等到结果：暂停、叫停的也不能当成只是被打断
    spared: bool = False        # 用户点过名不抓的，一张没投就退出来了，这时候 how 是 left
    code: str = ""              # 认出来是哪种奇波，编号
    kinds: tuple = ()           # 可能是哪几种特殊的（catch_skips.could_be），说不准是空的
    away: tuple | None = None   # 没走到跟前的：最后看清的那个标记在哪，(从开始到那时镜头一共往右转了几度, 几米)。外面照它再飞近一次
    level: int | None = None    # 它几级
    restand: bool = False       # 骑着：站位不对了（它在脚底下又没地方退、比它高太多、往前挪够了还没走到）：外面照 away 换个站位再来，不算一回
    below: float | None = None  # restand 的时候量到它比我们低几米；仰着几度没把握的是 None
    turned: float = 0.          # 从进去到出来，镜头一共往右转了几度：骑着的，飞行那边不知道，要告诉它
    sway: float = 0.            # 骑着的：在里面平着挪过，高低可能差了几米，也要告诉飞行那边
    paired: bool = False        # 看到过它以外的另一只特殊奇波，或者另一个标记：再来一回的时候还要记着


def _full(text):
    """快手说的话有的没有句号，后面还要接着说。"""
    return text if text.endswith(("。", "！", "？")) else text + "。"


class _Done(Exception):
    """这一只到此为止。"""

    def __init__(self, how, why):
        self.how, self.why = how, _full(why)
        super().__init__(self.why)


def gate(look, cards, world=view.world, dodge=False):
    """快手的把关：这张画面上许按哪几个键。look(画面) 看星结界面，cards 是点过头的那几种卡，world(画面) 是不是在大世界里。dodge：在大世界里许不许按闪避，它不伤人。
    选着许用的卡、准心外面有弧，才许投；没点过头的卡、幻彩卡在第几格，那个数字就不许按。"""
    def names(frame):
        seen = look(frame)
        if seen.inside:
            fine = [slot.key in cards and slot.key in KINDS for slot in seen.slots]
            ready = seen.arc and seen.chosen and fine[seen.chosen - 1]
            return {"mode", "flip", "turn", "forward", "back", *(f"slot{n}" for n, ok in enumerate(fine, 1) if ok), *(("throw",) if ready else ())}
        return {"mode", "turn", *(("dodge",) if dodge else ())} if seen.inside is False and world(frame) else set()
    return names


def _degrees(pixels):
    """离画面正中几个像素（按 1080p）→ 差几度。"""
    return math.degrees(math.atan(pixels / (camera_rate.FOCAL * 1080)))


def _apart(one, other):
    """两个方向差几度。转过好几圈的也比得对。"""
    return abs((one - other + 180.) % 360. - 180.)


def _drifts(hold):
    """悬着的时候点这么久前进，往前飘几米（spot_approach.press_seconds 反过来算，那是实机量的）。点得短的飘得很少，四分之一秒才一米多。"""
    ramp = ACCEL * (SPEED / ACCEL) ** 2
    return ACCEL * hold ** 2 if hold < SPEED / ACCEL else ramp + SPEED * (hold - SPEED / ACCEL)


def _pixels(degrees):
    return math.tan(math.radians(degrees)) * camera_rate.FOCAL * 1080


class Eyes:
    """要看的几样。看的活都在别处，这里只换成「准心右边几度、上面几度」。模拟里换成假的。"""

    def __init__(self, port, bank):
        self.port, self.bank, self.watch = port, bank, play.Lookout()

    def look(self, frame):
        return view.look(frame, self.bank)

    def aim(self, frame, sight):
        return view.aim(frame, sight, self.port.read)

    def count(self, frame, sight, n):
        return view.count(frame, sight, n, self.port.read) if n else None

    def text(self, frame):
        return view.text(frame, self.port.read)

    def refusal(self, frame):
        return view.refusal(frame, self.port.read)

    def page(self, frame):
        return view.page(frame, self.port.read)

    def rimmed(self, frame):
        return view.rimmed(frame)

    def scene(self, frame):
        """景物，拿来量镜头转了几度。左边那一列卡、右边那几行加成不跟着镜头动，去掉。"""
        seen = camera_rate.see(frame)
        if seen is None:
            return None
        x, y = seen.points.T * 1080 / camera_rate.HIGH + ((960,), (540,))
        keep = ~((x < 220) & (y > 185) & (y < 885) | (x > 995) & (x < 1385) & (y > 425) & (y < 665))
        return camera_rate.Seen(seen.points[keep], seen.codes[keep])

    def turned(self, before, after):
        """两眼之间镜头真转了几度：(往右, 往上)。景物太少、转得太多，认不出来是 None。"""
        ways, far = camera_rate.turns(before, after), lambda one: max(abs(one.yaw), abs(one.pitch))
        if not ways:
            return None
        if far(best := ways[0]) < .3:               # 人和翅膀一直在镜头前面，会凑成一伙说「没转」：别的说法人数差不多，就信别的
            best = max((one for one in ways if one.points >= .4 * best.points), key=far)
        return best.yaw, -best.pitch

    def stays(self, before, after):
        return camera_rate.stays(before, after)

    def health(self, frame):
        return view.health(frame)

    def tags(self, frame, around=None):
        """看得到的名牌。around 是它刚才在哪（右边几度, 上面几度），给了就只看那周围，快一半。"""
        at = around and (960 + _pixels(around[0]), 540 - _pixels(around[1]))
        return [Tag(_degrees(one.x - 960), _degrees(540 - one.y), one.size, one.level, one.name, one.special) for one in view.plates(view.words(frame, self.port.boxes, at))]

    def marks(self, frame):
        """画面上的标记，附近可能不止一只。米数被草、被准心盖住的时候读不出来，图标照样认得出。"""
        return [Mark(_degrees(seen.x - 960), _degrees(540 - seen.y), seen.metres, look_down.pinned((seen.x - 960) / 1080, (seen.y - 540) / 1080)) for seen in screen_marker.look(frame)]


def catch(port, purse, target, eyes, *, names, codes=(), facts=None, plus=Plus(), diary=None, halt=lambda: "", riding=False, around=(), low=False, roam=ROAM_M, ways=None, facing=None, perch=False, expect=None, glide=None, paired=False):
    """把眼前这一只抓到底，退回大世界才回来。port 是换过键表和把关的快手，purse 是拿凭证换来的卡包。
    names 是所有奇波 {编号: 名字}，codes 是只许抓哪几种，空的照清单上写的，清单也没写就是不挑。around 是知道这附近有哪几种，不知道就不填。
    halt() 说该停了、为什么：快手还能按键，所以收尾照样退出星结界面。riding 是正骑着坐骑。low 是资料说这附近没有名牌高出画面的大个子（no_tall_ones）。
    roam 是最多离开现在站的地方几米：旁边有首领的，外面量好了给，这里面没有小地图，走到哪了看不见。ways 是用哪一套做法，不给就照 WAYS。
    facing 是照地图算，它在镜头右边几度：一进来看不见它，就先往那边转，不从头一格一格找。
    perch 是骑着停在它旁边半空试一回（Ways.ride）：瞄不上、弹回来一张，就回 escaped，外面换个方向，或者落下去再投。
    expect 是资料说那里住着哪几种、几级：(编号, 等级)。名牌还没认出来的时候先照它挑卡，不从最便宜的瞄起；认出来了就照认出来的。
    glide 是悬着往前、往后挪以前问的：glide(往哪边，从进来时的镜头方向往右几度, 离进来的地方往右往前挪了几米, 想挪几米, 高低可能差几米) → 挪得了几米，看不出来是 None。不给就不退，往前也不问。
    paired 是外面知道旁边还有另一只特殊的（上一回看到过、小地图上另有一条标记）：挣脱出来没了名字的，不能就当是它。"""
    return _Round(port, purse, target, eyes, names, codes, facts, plus, diary, halt, riding, around, low, roam, ways or WAYS, facing, perch, expect, glide, paired).run()


class _Round:
    def __init__(self, port, purse, target, eyes, names, codes, facts, plus, diary, halt=lambda: "", riding=False, around=(), low=False, roam=ROAM_M, ways=SLOW, facing=None, perch=False, expect=None, glide=None, paired=False):
        self.glide, self.stands, self.base = glide if perch else None, 0, (0., 0.)         # 见 catch()；退过几次；现在这个站位离进来的地方几米
        self.sway, self.held_s, self.peeked = 0., 0., False         # 平着挪过，高低可能差了几米；刚才那一下按了多久；转圈以前低头看过脚底下没有
        self.hang_until = port.now() + HANG_S       # 悬到什么时候为止
        self.under, self.steep = None, None         # 上次看清它是什么样（Below）；从什么时候起一直太陡、又压不住
        self.deep = None                            # 上次照标记上的米数量清它低几米的那一眼（Below）
        self.booked = self.restand = False          # 账已经记了，正要投：这时候不挪；见 Outcome
        self.spent = 0.                             # 退着、重新找的那几秒，瞄准不算它的
        self.expect, self.sighted = expect, None    # 见 catch()；最后看清的标记 (什么时候, 从开头算起在右边几度, 几米)
        self.twin, self.left_view = -math.inf, 0    # 上次看到旁边有同一种普通的，是什么时候；投中以后连着几眼没看到它
        self.perch, self.bounced = perch, False     # 骑着先试一回；刚投的那张没碰到、弹回来了
        self.ways, self.facing = ways, facing if ways.quick else None
        self.port, self.purse, self.target, self.eyes, self.diary, self.halt = port, purse, target, eyes, diary, halt
        self.names, self.facts, self.plus = names, facts, plus
        self.picky = set(codes) or set(purse.offer.codes if purse else ())                  # 只许抓这几种；空的是不挑
        self.known = {}                             # 名牌上认到的字 → 奇波编号
        self.began = port.now()
        self.until, self.seen, self.drawn = self.began + LIMIT_S, -math.inf, -math.inf      # 到什么时候为止；用过的最后一张画面；上次存图
        self.every, self.patience = 1., FROZEN_S    # 多久存一张图；画面停多久就算停住了
        self.inside, self.page = None, False        # 在不在星结界面里，说不准是 None；是不是停在介绍页上
        self.within = self.opening = False          # 正在里面做事，它该一直开着；按过 G 要进去，还没看到它开
        self.out = 0                                # 连着几眼说不在里面
        self.world, self.touched = False, False     # 最后认清的是不是大世界；碰过星结界面没有，没碰过就还在原来的地方
        self.ui, self.slow = (), False              # 这一张画面上许按哪几个；它在路上是不是卡住过，到手时已经是老早以前的样子
        self.watching, self.pending, self.pressed_at = False, False, -math.inf              # 正在看结果，先不听软的叫停；投出去的那张还没有结果；上次按左键是什么时候
        self.stirred = False
        self.bloods, self.blood, self.hit_at = [], 0., -math.inf               # 最近三眼的血；原来有多少；上次挨打是什么时候
        self.found, self.tagged, self.turns = self.began, -math.inf, 0         # 上次看到它、看到它的名牌是什么时候；转头找了几下
        self.nods, self.chased = 0, True            # 在这个方向照贴边的标记抬过几次头；看丢以后往前跟过一步没有
        self.looks, self.way = LOOKS_AT, STEP_DEG   # 转头找：每一圈仰着几度，每次转多少
        self.whole, self.missed = -math.inf, 0      # 上次看整块画面找名牌是什么时候；连着几眼没看到它
        self.at = None                              # 它的名牌现在该在哪（右边几度, 上面几度），转过头的已经算进去了
        self.tilt, self.loose, self.heading = 0., 90., 0.                       # 镜头仰着几度；这个数说不准的有几度；从开头算起往右转过几度
        self.scene, self.scened, self.pushed, self.locked = None, -math.inf, (0., 0.), False          # 上次认出来的景物；是什么时候；那以后推了几度；那时压没压着它
        self.before, self.pace, self.paced, self.helps = None, 0., False, 0.    # 上一眼（什么时候, 它在右边几度，后来转掉的已经减了）；它每秒往右几度；量到过没有（刚走过路的不算）；镜头自己每秒跟着它转几度
        self.over = CAMERA_M                        # 镜头比地面高几米：站着是个定数，停在空中的照它的名牌估
        self.crowded, self.clear, self.tower = -math.inf, 0 if ways.quick else CLEAR, False          # 上次看到别的名牌挨着它是什么时候；那以后看清了几眼；抬头看到过跟前有大个子挡着
        self.checked, self.bare = -math.inf, []     # 上次抬头看过、没有大个子挡着，是什么时候；那时候没写名字的几块各在哪边、多高、头一回看到是什么时候
        self.anon = 0                               # 挨过卡以后，连着几眼看到它都没写名字：它真的惹过了，再写着名字的就是另一只
        self.swaps = 0                              # 换过几回：读成功率、记账的时候是哪一只，投的时候还得是它
        self.others, self.strange, self.home, self.faced = [], 0, 0., 0.        # 另外那几只特殊的 [朝哪边, 编号, 几级, 什么时候看到的, 最后一眼写没写名字]；连着几眼只看到离得远的那只；它在哪边；上次看到它时镜头朝哪边
        self.knew, self.around = 0, set(around)     # 投出去的那一刻，认得几只另外的；这附近有哪几种，见到名字就往里加
        self.alone, self.named = False, []          # 见 Outcome；刚刚写着名字的那几块名牌 [朝哪边, 多高, 编号, 什么时候看到的]
        self.signs, self.tells = 0, Counter()       # 投之前画面上就有几个标记；投完以后看到特殊奇波的那几眼，各是哪一种（见 _whose）
        self.low = low
        self.grip = 0.                              # 压着它的时候推镜头，头几度会被吃掉
        self.metres, self.sizes, self.dim, self.blind = [], [], 0, 0            # 最近几次标记上写的米数、名牌有多大；标记在、米数连着几眼读不出来；这样往前走过几步
        self.kinds, self.levels, self.written = Counter(), Counter(), ""       # 名牌上的名字、等级各认到几次；名字前面写着异色还是星彩
        self.prefixes, self.first_read = Counter(), None            # 还写着名字的那几眼里，名字前面是什么：异色、星彩；空的是什么都没写、名字又一字不差；「残」是名字没认全，前面写没写说不准。头一次认出名字是什么时候
        self.spared = False                         # 见 Outcome
        self.guess, self.held, self.stay = 0, None, False                       # 换着猜它离镜头多远；准心在名牌下面几度时压得住；再往正中挪就压不住了，守在那里
        self.walked, self.stride, self.riding = 0., STRIDE_S[riding], riding    # 一共走了多久；一次最多走多久
        self.strides, self.vain, self.idle, self.barred = [], 0, None, None     # 每次往前走之前，标记上写着几米；连着几步没走近；从什么时候起停下来等它；从什么时候起不能走过去（太远、在崖上）
        self.marks_led, self.arrived, self.slips, self.extra = False, None, 0, 0.               # 是不是照标记走过来的；这一回是什么时候看见名牌的；走近了它又慢慢走远，一共几回；看见名牌以后还要往前跟几米
        self.backs, self.went, self.roam = 0, (0., 0.), roam            # 往后退过几步；离出发的地方大约往东、往北几米；最多离开几米
        self.level, self.why = None, ""             # 它几级；一直没投成是因为什么
        self.stock, self.shown, self.used, self.thrown = None, {}, Counter(), 0
        self.hoped = {}                             # 用掉一张、它还在：同一种卡下一张大概写多少。只拿来挑卡，投之前照样要亲眼读到
        self.recalled = False                       # 手上几张是照这一趟上回认的，这一回没亲眼认过
        self.aimed, self.rough = -math.inf, None    # 上次压住了、什么都对是哪一眼；从什么时候起嫌旁边挨着、又不知道仰着几度
        self.heard_at = -math.inf                   # 连着投的时候，上次看到写着「抓到了」是什么时候
        self.flat = self.miscounted = False         # 这回进来放平过没有：没看准的也不再试，一次要好几秒；刚才那一眼读到的张数对不上
        self.mates = []                             # 连着投的时候，同一种的几只都在哪边：抓走一只，旁边的马上变成敌人，名牌上就没有名字了
        self.flying, self.thrown_ways = None, []    # 连着投的时候还没有结果的那几张 [账上的编号, 卡, 什么时候投的, 看到写了抓到没有]；都往哪边投过。不是连着投的是 None
        self.duck, self.ducks = False, 0            # 该退出来闪一下了；闪过几回
        self.past = {}                              # 挣脱以前，每种卡在它身上写的是多少：再投一定会高一点，一点没变的就不是它
        self.company = -math.inf                    # 上次看到它附近还有别的奇波，是什么时候
        self.foe_at = -math.inf                     # 上次看清追着打人的那只（没写名字、又不是特殊的）站在哪、没挡着，是什么时候
        self.broke = False                          # 刚投的那张投中了它，亲眼看着它没了、又挣脱出来
        self.alike = False                          # 投完又看到的那块名牌，等级对不对得上
        self.refunded = False                       # 刚投的那张碰到了，可是退回来一张：张数没变
        self.tardy = 0                              # 认字太慢、认完画面已经旧了，这样作废过几眼
        self.lone, self.same, self.strays = False, 0, 0             # 投之前没见过别的特殊奇波；投完以后照这个认出是它几眼；几眼看到写着别的名字的
        self.led = None                             # 照老办法分不清、照这个认下来的头一眼以前，它该在哪边；没有过是 None
        self.soon = 0                               # 投中以后太早就又看到几眼没写名字的：挣脱最早也要 EARLY_S，那时候投中的还在卡里
        self.lead = None                            # 等结果的时候照这个认下来的那只在哪边：投出去那一刻的 home 先不改，说准了没抓住才换过去
        self.many, self.counted_at = paired, -math.inf              # 知道旁边另有一只特殊的：外面说的、看到过两个标记、它的名牌和一个标记一起出现过；上次对着它的名牌数标记是什么时候
        self.last = ""                              # 前一张怎么样了：后一张没投成的话，要和缘故一起说

    def run(self):
        how, why = "escaped", "试了好几回都没抓到。"
        try:
            for _ in range(ROUNDS):
                left, reason = self.purse.left(self._mark())
                if not left:
                    raise _Done("left", reason)
                self._enter()
                if self.stock is None:
                    self._survey()
                if self.ways.volley and not self.target.special:
                    self._volley()
                for _ in range(TRIES):              # 记完账，最后几眼的时候它走开了：重新瞄
                    if card := self._throw(*self._aimed()):
                        break
                else:
                    raise _Done("escaped", "这台电脑认字太慢，认完画面都旧了，没有投。" if self.tardy >= TRIES else "每回要投的时候它都刚好走开了。")
                why = self._result(*card)
                if self.perch and self.bounced:     # 主人骑着连丢四张都弹开，下来站着一张就中
                    self.last = ""                  # 说的是同一张
                    raise _Done("escaped", "骑着投没碰到它，卡退回来了。")
                if not self.target.special:         # 惹过的连名字都不写了，再认就可能认成旁边那只
                    raise _Done("left", "普通的惹过以后名牌上没有名字，再来一回认不准是不是同一只，先停下。" if self.thrown else "普通的一回只投一张，想接着抓就再点一次。")
        except _Done as done:
            how, why = done.how, self._after(done.why)
        except (Refused, Halted) as stop:           # Halted：后台桌面断了、游戏把号退出来了，话已经说全了
            how, why = "left", self._after(_full(str(stop)))
        except TROUBLE:
            logger.exception("自动星结中途出错")
            how, why = "left", self._after("软件出了点错，已经停下，没有再投。")
        finally:
            self.port.release()
        back = not self.page and self._quit_at_last()
        stuck = ("" if back or self.page else
                 "画面可能停在新奇波的介绍页上，别碰那里的「一键放生」；也可能还在星结界面里，是的话请按一下 G 退出来，在那里别点左键。" if self.pending else
                 "游戏可能还停在星结界面里，是的话请按一下 G 退出来，在那里别点左键。")
        why += "旁边还看到过别的特殊奇波。" if self.others else ""
        end = Outcome(how, why, self.thrown, self.page, back, len(self.others), self.alone and not self.others, self.stirred, stuck, self.pending, self.spared, self.target.code, self._kinds(), self._away(), self.level, self.restand, self._below(), round(self.heading, 1), round(self.sway, 1), self.many or bool(self.others or self.strays))
        self._note(end=how, why=why, stuck=stuck, thrown=self.thrown, back=back, others=end.others, alone=end.alone, spared=end.spared, kinds=end.kinds, seems=self._seems(), looks=dict(self.prefixes), names=dict(self.kinds), away=end.away, level=self.level, restand=end.restand, below=end.below, sway=end.sway, paired=end.paired)
        return end

    def _away(self):
        """没走到看得见名牌的地方：最后看清的标记在哪边、几米。后来看到过名牌的，标记就不算数了。"""
        at = self.sighted
        if self.restand and self._recent() and not (at and at[0] >= self.under.t):          # 照名牌看到的：不写几米，当它斜着离 NAMED_M
            return round(self.under.way, 1), self.under.metres or NAMED_M
        return (round(at[1], 1), round(at[2], 1)) if at and self.tagged < at[0] and self.seen - at[0] < SIGHTED else None

    def _recent(self):
        """刚刚还看清过它：再久的，它早挪开了。"""
        return self.under is not None and self.seen - self.under.t < SIGHTED

    def _below(self):
        """换站位用：它比我们低几米。"""
        if not (self.restand and self._recent()) or self._vague():
            return None
        return round(self.under.low, 1)

    def _saw(self, right, up, metres=None):
        """记下看清它的这一眼：在画面上离准心右边、上面几度，标记写着几米（照名牌看到的不知道，当它斜着离 NAMED_M）。"""
        side, ahead, low = look_down.level(look_down.FOCAL * math.tan(math.radians(right)), -look_down.FOCAL * math.tan(math.radians(up)), metres or NAMED_M, -self.tilt)
        self.under = Below(self.seen, -(self.tilt + up), low, math.hypot(side, ahead), metres, self.heading + math.degrees(math.atan2(side, ahead)))
        self.deep = self.under if metres else self.deep

    def _vague(self):
        """仰着几度没量准，算出来它低几米差得太多。几乎就在正下方的，差几度也差不了多少。"""
        return self.loose > LOOSE[2] and self.under.flat * math.radians(TILT_DEG) > 2.

    def _after(self, why):
        """后一张没投成的缘故，前面接上前一张怎么样了：不能用掉一张还说「没有投」。"""
        return self.last + (why.replace("没有投", "没有再投") if self.last else why)

    # ---- 看、按 ----

    def _see(self):
        """下一张新画面。用户叫停、画面停住、时间到了，都在这里收场。"""
        if self.port.now() > self.until:
            raise _Done("escaped", "花了太久还没抓完，先退出来。")
        if not self.watching and (why := self.halt()):          # 正在看结果的看完再停：这时候本来就不按键，走早了介绍页没人管
            raise _Done("left", why)
        shot = None if self.port.stopped() else self.port.shot(self.seen, self.patience)
        if shot is None and self.patience <= FROZEN_S and not self.port.stopped():
            shot = self._thaw()
        if why := self.port.stopped() or ("" if shot else self.halt() or "游戏画面停住了，先停下。"):
            raise _Done("left", why)
        self.seen, self.ui = shot.t, shot.ui if isinstance(shot.ui, (set, frozenset)) else ()
        self.slow = shot.asked is not None and shot.t - shot.asked > LATE_S
        if self.diary is not None and shot.t - self.drawn >= self.every:
            self.drawn = shot.t
            self.diary.picture(shot.frame, shot.t - self.began)
        return shot.frame

    def _thaw(self):
        """一秒没有新画面：多半是游戏在载入，也可能是真卡住了。先把按着的全松开，再等它动；叫停了的马上不等。一直不动是 None。"""
        self.port.release()
        began, shot = self.port.now(), None
        while shot is None and self.port.now() - began < THAW_S and not self.port.stopped() and not self.halt():
            shot = self.port.shot(self.seen, .5)
        self._note(stood_still=round(self.port.now() - began + self.patience, 1), again=shot is not None, late=shot and shot.asked is not None and round(shot.t - shot.asked, 1))         # late：那一张要了多久才到手
        return shot

    def _glance(self):
        """(画面, 这一眼)。说不在里面的，连着两眼才信：当成已经出来了，就会把人丢在里面。
        不在里面也不等于在大世界：过场、介绍页都不是，把关的名单上有 G 才是。"""
        frame = self._see()
        sight = self.eyes.look(frame)
        self.out = self.out + 1 if sight.inside is False else 0
        if self.out == 1:
            sight = view.Sight()
        if sight.inside is not None:
            self.inside, self.world, self.touched = sight.inside, sight.inside is False and "mode" in self.ui, self.touched or sight.inside
        self.opening = self.opening and not sight.inside
        if self.within and sight.inside is False:
            self.within = False
            raise _Done("escaped", "星结界面自己关掉了。")
        if self.within and sight.inside and (left := self.eyes.health(frame)) is not None:
            self.bloods = [*self.bloods, left][-3:]
            left = sorted(self.bloods)[len(self.bloods) // 2]
            if left < self.blood - HIT:
                again, self.hit_at, self.stirred = self.seen - self.hit_at < 3 * CALM_S, self.seen, True
                if self.ways.again and self._foes(self.eyes.tags(frame)):       # 认卡、换卡的时候也会挨打：当场看一眼是谁
                    self.foe_at = self.seen
                self.duck = self.ways.dodge and WEAK <= left < DUCK and self.ducks < DUCKS and not (self.riding or self.thrown)          # 投过一张的不闪：人一挪，照原来的方向认不准是不是它
                if self.ways.again and left < WEAK or again and not self._hit_by_whom():         # 快做法：看得清是谁在打的，挨着打照样瞄、照样投；看不清是谁的、血少了的才走
                    raise _Done("escaped", "有奇波在打我们，先脱战。")
            self.blood = left if abs(left - self.blood) > HIT else self.blood
        return frame, sight

    def _until(self, good, seconds):
        """看到 good(这一眼) 为止，返回 (画面, 这一眼)；一直没有是 None。"""
        until = self.port.now() + seconds
        while self.port.now() < until:
            frame, sight = self._glance()
            if good(sight):
                return frame, sight
        return None

    def _wait(self, seconds):
        self.port.shot(math.inf, seconds)           # 等一张不会来的画面

    def _press(self, name, hold=TAP_S):
        """点一下，之后只看这以后截的画面。没按出去（画面不对、助手没按成）返回 False。"""
        pressed = self.port.down(name)
        if name == "mode" and (pressed or self.port.stopped()):     # 助手没回话的，也可能已经按下去了
            self.inside, self.world, self.touched = None, False, True
        if not pressed:
            return False
        began = self.port.now()
        until = began + hold
        while (left := until - self.port.now()) > .3 and not self.port.stopped():          # 按得久的隔一会儿问一次：叫停了当场松开
            self._wait(min(.1, left))
        self._wait(max(0., until - self.port.now()) if not self.port.stopped() else 0.)
        self.port.up(name)
        self.seen = self.port.now()
        self.held_s = self.seen - began             # 电脑慢、助手回话慢的，按得比想的久
        self._note(press=name)
        return True

    def _say(self, text):
        self.port.say(text)
        self._note(say=text)

    def _note(self, **row):
        if self.diary is not None:
            try:
                self.diary.row(t=round(self.port.now() - self.began, 2), capture=self.target.id, **row)
            except OSError:                         # 记录写不进去，别把投出去的那张怎么样了也弄丢
                logger.warning("自动星结的记录没写进去", exc_info=True)

    # ---- 进去、认卡、换卡、出来 ----

    def _enter(self):
        pressed, told = False, view.Said()
        for _ in range(3):                          # 刚捡完东西、刚关掉「获得！」时，按键会被游戏整个吞掉，所以多按一回
            got = self._until(lambda sight: sight.inside is not None, ENTER_S)
            if got and got[1].inside is False:      # 已经在里面了再按 G，是又出来
                self._say("正在进星结界面")
                pressed = self._press("mode") or pressed
                self.opening = pressed or bool(self.port.stopped())
            until = self.port.now() + ENTER_S
            while self.port.now() < until:
                frame, sight = self._glance()
                if sight.inside and sight.slots:
                    self.within, self.flat = True, False
                    if self.loose > LOOSE[2] and not self._in_sight(frame):
                        self._level(LOOKS_AT[0])
                    return
                if sight.inside is False and pressed and not told.why:          # 不让进的那句话只弹一两秒
                    told = self.eyes.refusal(frame)
            if told.why:
                break
        if self.inside:
            raise _Done("left", "进了星结界面，卡却认不出来，没有投。")
        raise _Done("escaped" if told.kind in ("fight", "far", "wait") else "left", told.why or ("按了 G，没有进到星结界面。" if pressed else "现在这个画面不能进星结界面，没有按 G。"))

    def _sidestep(self):
        """快做法 dodge：退出来闪一下，再进去接着瞄。只在瞄准的时候闪：账没记、卡没飞。没退成、没进去的照旧收场，先脱战。"""
        self.duck, self.within, self.ducks = False, False, self.ducks + 1
        self._say("挨打了，退出来闪一下")
        self._press("mode")
        if self._until(lambda sight: sight.inside is False and self.world, ENTER_S) is None:
            raise _Done("escaped", "有奇波在打我们，先脱战。")
        self._press("dodge")
        self.roam = max(0., self.roam - DUCK_M)     # 往哪边闪出去的不知道：离首领的地盘还有多远，照最坏的算
        self._wait(DUCKED_S)
        self.before, self.scene, self.checked = None, None, -math.inf           # 人挪了地方，镜头也可能被带着转
        self._enter()

    def _in_sight(self, frame):
        """快做法：一进来就看得见它的名牌，就不放平镜头了（两秒，自己的桌面上要八秒，还常常把它转丢）。附近有名牌高出画面的大个子，要靠仰角分前后，照旧放平。"""
        if not self.ways.quick or self._high_ones():
            return False
        if self.facing is not None and not self.thrown:         # 照地图知道它在哪边的，先转过去；转过去还看不见，要转着找的时候再放平（_follow）
            return True
        return self.seen - self.tagged <= KEEP_S if self.thrown else self._mine(self.eyes.tags(frame), None) is not None

    def _quit(self):
        """退回大世界，出来了返回 True。看清还在里面才按 G：在外面按是又进去。
        不在里面也不等于回到了大世界：刚投完的可能正放着过场，几秒后停在介绍页上，所以要么认得出大世界，要么认得出介绍页。"""
        self.within, presses = False, 0
        if self.opening:                            # 刚按过 G，它还没开出来：先等一等，别当成已经在外面
            self._until(lambda sight: sight.inside, ENTER_S)
            self.opening = False
        flying = self.pressed_at + FAILED_S if self.pending else -math.inf      # 卡还在飞的时候按 G 会怎样，没人试过：先等它有个结果
        until = max(self.port.now(), flying) + 3 * ENTER_S
        while self.port.now() < until:
            frame, sight = self._glance()
            if sight.inside and self.port.now() > flying:
                if presses == 3:
                    break
                presses += 1
                self._press("mode")
                self._until(lambda sight: sight.inside is False, ENTER_S)
            if self.world:
                return True
            if self.inside is False and self.eyes.page(frame):
                self.page = True
                break
        return False

    def _quit_at_last(self):
        """收尾时的退出。用户叫停了、画面停住了，就一个键都不按。说不准出来了没有也返回 False，好提醒用户看一眼。"""
        self.until, self.halt, self.watching = math.inf, lambda: "", False
        self.out = 0                                # 从头再看两眼：看错两眼就说出来了，会把人丢在里面
        try:
            return self._quit()
        except (_Done, Halted, *TROUBLE):
            return self.world and not self.opening or not self.touched          # 刚按过 G 的，眼前还是大世界，马上就进去了
        finally:
            self.port.release()

    def _page(self, other=None):
        """停稳了的一页：五格都认得，连着两眼一样。other 是翻之前的那一页，一直和它一样、又没有翻页记号，就是没有第二页，返回 None。"""
        until, last, vague, turned = self.port.now() + PAGE_S, None, True, False
        while self.port.now() < until:
            sight = self._glance()[1]
            keys = tuple(slot.key for slot in sight.slots)
            vague = not keys or None in keys or sight.more
            turned = turned or any(key not in (None, was) for key, was in zip(keys, other or ()))
            if keys and None not in keys and keys != other:
                if keys == last:
                    return keys
                last = keys
            else:
                last = None
        if other is not None and not vague:
            return None
        raise _Done("left", "有一格的卡认不出来，没有投。" if other is None else "另一页有一格的卡认不出来，没有投。" if turned else "翻不到另一页卡，不知道那边有没有更便宜的，没有投。")

    def _survey(self):
        """两页卡都看一遍：哪种、几张。许用的卡有一种张数读不出来就不投：核对不了投没投出去。
        这一趟认过的不再认，投之前照样核对手里那一种的张数，对不上再重认（_aim）。"""
        if self.ways.quick and self.stock is None and self.purse.counts:
            self.stock, self.recalled = dict(self.purse.counts), True
            return
        self.recalled = False
        self._say("正在看手上有哪些卡")
        self.stock, first = {}, None
        for _ in range(2):
            keys = self._page(first)
            if keys is None:
                break
            for n, key in enumerate(keys, 1):
                if key in KINDS:
                    self.stock[key] = self._count(n) if key in self.purse.offer.listed else 1        # 没点过头的只记个有，好告诉用户放宽了能怎样
            if first is None:
                first = keys
                self._press("flip")
        self._note(stock=self.stock)
        self.purse.saw(self.stock)

    def _count(self, n):
        """第 n 格的张数，两眼一样才算。"""
        last = None
        for _ in range(16):
            frame, sight = self._glance()
            now = self.eyes.count(frame, sight, n) if sight.slots else None
            if now is not None and now == last:
                return now
            last = last if now is None else now
        raise _Done("left", "卡的张数没看清，没有投。")

    def _mark(self):
        """记账用的编号：外面给的，再加上是哪一种。半路换过一只的，用在谁身上记在谁头上，后来那只抓到了，前面那只也不能从头数。"""
        return f"{self.target.id}/{self.target.code}" if self.target.code else self.target.id

    def _worked(self, key):
        """照算式算的把握。还没看清是谁、几级的算不出来，就一张张选上看画面写多少。"""
        codes, level = ([self.target.code] if self.target.code else []), self.level
        if self.expect and not (codes and level):   # 还没认出来：照资料说的，几种里最难抓的那种算
            codes, level = codes or list(self.expect[0]), level or self.expect[1]
        odds = [chance(self.facts, key, code, level, 1., replace(self.plus, used=self.used[key])) for code in codes]
        return min(odds) if odds and None not in odds else None

    def _choose(self):
        left, why = self.purse.left(self._mark())
        if not left:
            raise _Done("left", why)
        rules, cards, (named, vague) = self.purse.rules(), self.purse.offer.cards, self._his_card()
        held = [key for key, n in self.stock.items() if n and key in self.purse.offer.listed]
        if vague and held:                          # 还说不准该用哪一种：先拿最便宜的认着它，看清了再换。这时候不往下投，见 _undecided()
            return Choice("look", "", min(held, key=lambda key: KINDS[key].power))
        stocks = [Stock(key, n, self.shown.get(key, self.hoped.get(key)), self._worked(key)) for key, n in self.stock.items() if key == named or key in cards or KINDS[key].tint > rules.cap]
        fine = {key for key, n in self.stock.items() if n and KINDS[key].tint <= rules.cap}
        if not named and fine and not fine & set(cards):          # 点了头以后才把上限放宽的
            raise _Done("left", "手上够用的卡不在你点过头的清单上，没有投。要用它们，请重新看一遍清单、再点一次头。")
        choice = choose(stocks, rules, left if self.target.special else 1, special=bool(self.target.special), only=named)           # 普通的只投一张，见 run()
        if choice.do not in ("look", "throw"):
            raise _Done("left", choice.why)
        return choice

    def _select(self, key):
        """换到这种卡，亲眼看到选中的就是它才算。"""
        for _ in range(4):
            got = self._until(lambda sight: sight.slots and None not in [slot.key for slot in sight.slots], PAGE_S)          # 选中的可以在另一页
            if got is None:
                break
            sight = got[1]
            if sight.card == key:
                return
            n = sight.where(key)
            if self._press(f"slot{n}" if n else "flip"):
                self._until(lambda sight: sight.card == key if n else sight.where(key), PAGE_S)
        raise _Done("left", f"换不到「{KINDS[key].name}」，没有投。")

    # ---- 它在哪、跟着它转 ----

    def _spot(self, frame, sight, last=False):
        """它在哪；这一眼看不到是 None。近了照名牌认；还没看到名牌的，照头顶带米数的标记走过去。last：看完就按的那一眼，只看它周围。"""
        here = self.at if self.seen - self.tagged <= KEEP_S else None
        whole = here is None or not last and (self.strange or self.seen - self.whole > WHOLE_S or self.missed > 1)
        self.whole = self.seen if whole else self.whole
        tags = self.eyes.tags(frame, None if whole else here)
        if self.flying is not None and any(tag.special for tag in tags):
            raise _Done("left", "旁边有特殊奇波，普通的先不抓了。")
        if self.flying is not None:
            self.mates += [(self.heading + self._yaw(tag.right, tag.up), tag.level) for tag in tags if tag.level and self._who(tag.name) in (self.picky or {self.target.code}) - {""}]
        mine = self._mine(tags, here)
        if place := mine or here and Tag(*here, 1., None, "", ""):              # 这一眼没认出它自己，也看看它该在的地方旁边有没有别的。就在那里的多半是它自己，SPECIAL 没认出来
            level = self._plain(place)
            if any(self._blocks(self._plain(tag), level) for tag in tags if tag is not mine and not self._same_to_us(tag) and (mine or not self._itself(tag, place))):
                self.crowded, self.clear = self.seen, 0
            else:
                self.clear += mine is not None
            if any(not tag.special and tag.level and self._who(tag.name) in ("", self.target.code) and abs(self._plain(tag).right - level.right) < COMPANY_DEG for tag in tags if tag is not mine):
                self.twin = self.seen
            if any(tag is not mine and abs(self._plain(tag).right - level.right) < COMPANY_DEG for tag in tags):
                self.company = self.seen
                self.foe_at = self.seen if self._foes(tags) else self.foe_at
        self.missed = 0 if mine else self.missed + 1
        if mine:
            self._meet([tag for tag in tags if tag.special and tag is not mine])
            self.tagged, self.at, self.faced, self.chased = self.seen, (mine.right, mine.up), self.heading, False
            self._saw(mine.right, mine.up)
            if self.ways.again and not (last or self.many or self.thrown) and self.target.special and self.seen - self.counted_at > 1.:
                self._others_mark(self.eyes.marks(frame))
            self._know(mine)
            self.why = "瞄了一阵都没压住它，没有投。"
            spot = self._body(mine, sight.arc)
            self.arrived = self.arrived or self.seen
            if self.seen - self.arrived > SLOW_S:   # 名牌看得见这么久，是走得慢的：前面几步没有白走，再走远了马上跟上去
                self.metres, self.strides, self.vain, self.idle = [], [], 0, None
            if self.extra and not last and self.walked < WALK_S:
                spot, self.extra = spot._replace(on=False, go=self.extra), 0.
            self.home = self.heading + spot.right
            if not last:
                self._hurry(spot.right)
            return spot
        self.before = None
        if not self.target.special or self.seen - self.tagged < GONE_S:         # 刚刚还看到，这一眼没认出来：先别动
            return None
        return self._marked(self.eyes.marks(frame))

    def _marked(self, marks):
        """看不到名牌，照带米数的标记走过去：有标记就是还在十米外。太远、在崖上崖下、走了没走近的，都不硬走。"""
        self.pace, self.paced, self.many = 0., False, self.many or len(marks) > 1
        mark = min((mark for mark in marks if not mark.pinned), key=lambda mark: mark.metres or FAR_WALK_M, default=None)          # 读不出几米的，排在走得到的后面
        if mark is None:                            # 贴在正上方、正下方：它在前面，是我们头低了、仰了。贴在两边的不知道在哪
            wide, most = (35., 5) if self.glide else (15., 2)          # 悬着的时候它就在脚底下：镜头绕着人转，低头看过去，标记会偏到一边
            nod = next((mark for mark in marks if abs(mark.right) < wide and (abs(mark.right) < 15. or mark.up < -12.)), None) if self.nods < most else None
            self.nods += bool(nod)
            if self.glide and nod and nod.metres and self.tilt + nod.up < -60.:         # 头低成这样了还贴在底边：就在脚底下，标记写着几米就低几米
                self.metres = [*self.metres, nod.metres][-5:]
                self._saw(nod.right, nod.up, median(self.metres))
            return nod and Spot(self._yaw(nod.right, nod.up), math.copysign(14., nod.up), False)
        self.dim = 0 if mark.metres else self.dim + 1
        if mark.metres:
            self.metres = [*self.metres, mark.metres][-5:]                      # 偶尔读错，所以取中间的
            self._saw(mark.right, mark.up, median(self.metres))
            if math.hypot(mark.right, mark.up) < SURE_DEG:                      # 贴在边上的指的方向不准：转过去、到了画面中间再记
                self.sighted = self.seen, self.heading + self._yaw(mark.right, mark.up), median(self.metres)
        elif not self.metres and self.dim < DIM:        # 读不出来的先对准它多看几眼
            self.why = "它头顶标记上的米数一直看不清，没有投。"
            return Spot(self._yaw(mark.right, mark.up), mark.up - 9., False)
        metres, steep = median(self.metres or [DIM_M]), abs(self.tilt + mark.up) - self.loose         # 看了几眼还读不出来：标记在就是还有十来米，走一小步再看
        self.why = f"离它{f' {metres:.0f} ' if self.metres else '十来'}米，没走到看得见它名牌的地方，认不准是哪一只，没有投。"
        no = (f"离它还有 {metres:.0f} 米，太远了，没有投。请先走到它二十米以内，再来一次。" if metres > FAR_WALK_M else
              "它在很高或者很低的地方，中间多半有坡有崖，没有走过去，也没有投。请站到和它差不多高、离它二十米以内的地方，再来一次。" if steep > STEEP_DEG and not self.riding else "")
        self.barred = (self.barred or self.seen) if no else None
        if no and self.seen - self.barred > (1. if self.perch else IDLE_S) and len(self.metres) + self.dim >= 3:           # 也许是读错了一眼，也许它正好走远了：等一会儿，还是这样才算
            raise _Done("escaped", no)
        if self.arrived and self.tagged - self.arrived > SLOW_S:            # 刚刚还看得见名牌，慢慢又走出十米去了。追上以后多跟一截，不然来不及投
            self.slips += 1
            self.extra = min(4., 1.8 * self.slips)
        self.arrived = None
        if not (no or self.metres) and self.blind >= BLIND:
            raise _Done("escaped", "它头顶标记上的米数一直看不清，走了几步还没看到它的名牌，没有投。请先走到它十来米以内，再来一次。")
        go = 0. if no else max(2., metres - NEAR_M + 1.)        # 米数读漏了一位，也照样往前走一点
        return Spot(self._yaw(mark.right, mark.up), mark.up - 9., False, go)

    def _mine(self, tags, here):
        """哪一块是它的。特殊的认彩色的 SPECIAL，或者名字前面的「异色」「星彩」；普通的认名字。清单上没有的种类不算。
        打起来以后不写名字，也许是另一只特殊的：只有就在它该在的地方、等级也对得上，才算它。
        认得出名字、可是离得远的，多半是它的名牌漏看了一眼，画面上另有一只：连着几眼都没有原来那只，才换过去。"""
        if self.thrown and self.lone:
            if only := self._only_one(tags):
                self.strange, self.others = 0, []
                return only
            here = here if self.lone or self.at else None           # 刚发现真有两只的，不再信记着的方向
        # 普通的抓哪只都一样：几只一模一样的挤在一起，认离准心最近的，那是游戏锁着的那只。照它刚才在哪去找，会左一只右一只来回甩（2026-12-23 实机，三只嘟噜）
        at = here if self.target.special or self.thrown and self.flying is None else None
        far = lambda tag: math.hypot(tag.right - at[0], tag.up - at[1]) if at else math.hypot(tag.right, tag.up)
        near = SAME_DEG if self.stirred or not self.target.code else CALM_DEG
        rivals = [one[0] for one in self.others if self.seen - one[3] < KEEP_S]
        # 镜头是绕着人转的：离得近的，转过去以后还差着转角的四成多
        same = lambda tag: (far(tag) <= SAME_DEG + .5 * abs(self.heading - self.faced) * (self._who(tag.name) == self.target.code != "")
                            and (not self.target.code or self._who(tag.name) in ("", self.target.code)))         # 写着别的名字的，离得再近也是另一只

        def fits(tag):
            code = self._who(tag.name)
            if self.target.special and tag.special and not code:            # 离早就看到过的另一只更近的，是另一只
                way = self.heading + self._yaw(tag.right, tag.up)
                return (here and far(tag) <= near and (None in (tag.level, self.level) or abs(tag.level - self.level) <= 3)          # 等级那行又小又淡，73 会认成 75
                        and all(_apart(way, one) >= far(tag) for one in rivals))
            if self.thrown_ways and any(_apart(self.heading + self._yaw(tag.right, tag.up), way) < SAME_WAY for way in self.thrown_ways):
                return False                        # 连着投的时候，往那边投过一张了
            if self._mate(tag):
                return True
            return bool(code) and self.anon < 2 and bool(tag.special) == bool(self.target.special) and (self.target.special or self.target.code in ("", code)) and (not self.picky or code in self.picky)
        if self.thrown and self.target.special and not here and not self.lone:        # 旁边要是另有一只，接着就投给人家了
            raise _Done("escaped", "它挨过卡以后看丢了。打起来以后头上不写名字，再看见也认不准，先脱战，等名字出来再抓。")
        found = sorted(filter(fits, tags), key=far)
        if not found:
            self.strange = 0
            if self.target.special and any(tag.special for tag in tags):
                self.why = ("眼前这只特殊奇波不在你点过头的清单上，或者名字没看清，没有投。" if self.picky else
                            "看到了一只特殊奇波，可是它头上的名字没看清：打起来以后不写名字，也可能被别的字盖住了，没有投。")
            return None
        # 它的名字还写着，没写名字的就不是它。没惹过它的话，写着的那块离得再远也一样
        mine = next((tag for tag in found if self._who(tag.name) == self.target.code != "" and (same(tag) or not self.stirred)), found[0])
        if here and self.target.special and not same(mine):
            self.strange += 1
            if self.thrown:
                return None
            twin = self._who(mine.name) == self.target.code != "" and mine.level == self.level             # 名字、等级都一样，多半就是它自己跑开了
            followed = [tag for tag in found if not self._who(tag.name) and same(tag)] if twin and not self.stirred else []
            if followed:                            # 没惹过它，它的名字还写着，在别处：眼前跟着的这块没写名字的，就是另一只
                self.strange = 0
                self._meet(followed)
                return mine
            if self.strange < (2 if twin else SWITCH):
                return None
            if not twin:
                self._forget(mine)
        self.strange = 0
        return mine

    def _only_one(self, tags):
        """投过一张以后，这一眼里的 SPECIAL 是不是它：投之前没见过别的特殊奇波，眼前也只有这一块，等级一样，方向说得过去，没写着别的名字。不是、说不准的是 None。
        2026-12-27 实机：它挣脱出来绕着人跑，头上只写 SPECIAL Lv.47，方向差了二十多度，就当成分不清是谁的，不投第二张了。
        一下看到两块、连着两眼写着别的名字，就真有两只：以后照旧小心。"""
        rare = [tag for tag in tags if tag.special] if self.lone else []
        if not rare:
            return None
        tag = max(rare, key=lambda tag: tag.level == self.level)
        code, away = self._who(tag.name), _apart(self.heading + self._yaw(tag.right, tag.up), self.home if self.lead is None else self.lead)
        self.strays += code not in ("", self.target.code)
        if self.strays > 1 or any(math.hypot(one.right - tag.right, one.up - tag.up) > 4. for one in rare):
            self.lone, self.many, self.same, self.lead = False, True, 0, None
            if self.led is not None:                # 前几眼认下的也许是另一只：退回到那以前，它该在哪也不知道了
                self.home, self.at, self.tagged = self.led, None, -math.inf
            return None
        room = LONE_DEG + LONE_DPS * max(0., self.seen - max(self.tagged, self.pressed_at + EARLY_S))
        if code not in ("", self.target.code) or tag.level != self.level or away > room:
            return None
        self.led = self.home if self.led is None and self._whose(tag) != "ours" else self.led
        return tag

    def _others_mark(self, marks):
        """它的名牌看得见的时候，它自己头上没有标记（十米以外才有）：这时候画面上的标记是另一只的。正好站在十米上的，标记就在名牌那里，不算。"""
        self.counted_at = self.seen
        self.many = self.many or any(mark.pinned or math.hypot(mark.right - self.at[0], mark.up - self.at[1]) > 6. for mark in marks)

    def _forget(self, tag):
        """换成了这一只：名字、等级、高低、快慢都从头认。原来那只记成「另外的」，先前记着的也还在，只去掉换上的这只。"""
        way, code = self.heading + self._yaw(tag.right, tag.up), self._who(tag.name)
        same = min((one for one in self.others if (one[1] or code) == (code or one[1]) and _apart(one[0], way) < 30.), key=lambda one: _apart(one[0], way), default=None)
        self.others = [*(one for one in self.others if one is not same), [self.home, self.target.code, self.level, self.tagged, True]]
        self.kinds, self.levels, self.written, self.level = Counter(), Counter(), "", None
        self.prefixes, self.first_read = Counter(), None
        self.target = replace(self.target, code="", name="", special="特殊")
        self.metres, self.sizes, self.guess, self.held, self.stay = [], [], 0, None, False
        self.before, self.pace, self.paced = None, 0., False
        self.swaps += 1
        self.shown.clear()                          # 成功率是照原来那只读的
        self.hoped.clear()
        self.past.clear()

    def _meet(self, tags):
        """记下画面上另外几只特殊的：投完以后看见它们，不能当成「它还在」。名字一样的、认不出名字可是就在那附近的，是同一只。
        只加不减：走开了的也可能正在打架，外面看不到它的标记，收场时照样要说。"""
        for tag in tags:
            way, code = self.heading + self._yaw(tag.right, tag.up), self._who(tag.name)
            known = next((one for one in self.others if (code == one[1] if code and one[1] else self._there(one) and _apart(one[0], way) < 15.)), None)
            if known:
                known[:] = way, code or known[1], tag.level or known[2], self.seen, bool(code)
            else:
                self.others.append([way, code, tag.level, self.seen, bool(code)])

    def _there(self, one):
        """另外那一只还在不在记着的那个方向：写着名字的会到处走，好一阵没看到就不算数了；没写名字的，宁可当它还在。"""
        return self.seen - one[3] < 15. or not one[4]

    def _foreign(self, code):
        """名牌上写着的这个名字，说明它不是要抓的那只：别的种类，或者那只已经惹过、不写名字了。"""
        return bool(code) and (self.anon > 1 or self.target.code not in ("", code))

    def _whose(self, tag, plain=False):
        """投完以后看到的这块 SPECIAL 是谁的。有名字的照名字；打起来以后没有名字，照它在哪边。ours 是它，other 是另一只；
        like 多半是它：离开原来的方向了，可是等级一样，又没见过别的特殊奇波。空的分不清。plain：换过 _plain 的。"""
        code = self._who(tag.name)
        if self._foreign(code):
            return "other"
        way = self.heading + (tag.right if plain else self._yaw(tag.right, tag.up))
        away, rivals = _apart(way, self.home), [_apart(way, one[0]) for one in self.others if self._there(one) and (not code or one[1] in ("", code))]
        if rivals:
            return "ours" if away < 20. and min(rivals) >= 15. else "other" if min(rivals) < 15. <= away else ""
        return "ours" if code or away < 20. else "like" if tag.level and tag.level == self.level else ""

    def _know(self, tag):
        """名牌上写的记下来：算把握、算往下瞄多少、记账都要用。名字、等级偶尔认错一眼，认到次数最多的才算。"""
        if code := self._who(tag.name):
            self.kinds[code] += 1
            code = self.kinds.most_common(1)[0][0]
            self.target = replace(self.target, code=code, name=self.names[code])
            self.first_read = self.seen if self.first_read is None else self.first_read
        if tag.name:
            self.prefixes[tag.special if tag.special in ("异色", "星彩") else "" if tag.name in self.names.values() else "残"] += 1
        if tag.special in ("异色", "星彩"):         # 名字前面写着的才作数：只看到 SPECIAL 的，也许是闪光，也许是没认全
            self.written, self.target = tag.special, replace(self.target, special=tag.special)
        if tag.level:
            self.levels[tag.level] += 1
            self.level = self.levels.most_common(1)[0][0]
        self.sizes = [*self.sizes, tag.size][-3:]

    def _kinds(self):
        """它可能是哪几种特殊的，说不准、是普通的，都是空的。头上从来不写「闪光」：写着「异色」的也可能是闪光异色，什么都不写的才是闪光。
        名字全对、前面那两个字却漏了的，实拍 66 眼里有一眼，所以什么都没写要看到三眼。"""
        seen = self.prefixes
        for word, other in (("异色", "星彩"), ("星彩", "异色")):
            if seen[word] >= 2 and not seen[other]:
                return could_be(word)
        return ("闪光",) if self.target.special and seen[""] >= 3 and not (seen["异色"] or seen["星彩"] or seen["残"]) else ()

    def _seems(self):
        """挑指定的卡时当它是哪几种，比 _kinds() 宽一点：闪光的头上不写，只能靠名字一字不差来认，看得久了总有一两眼认错一个字，
        照 _kinds() 就再也说不出它是闪光的，白飞一趟。所以没见过「异色」「星彩」、残的占不到四分之一，就当它是闪光。不抓的名单不照这个。"""
        seen = self.prefixes
        shiny = self.target.special and seen[""] >= 3 and not (seen["异色"] or seen["星彩"]) and 4 * seen["残"] < seen.total()
        return self._kinds() or (("闪光",) if shiny else ())

    def _looking(self, kinds):
        """还没看清它是谁、是哪一种特殊的，也还没看满 DECIDE_S 秒：再看看。"""
        return not (kinds and self.kinds[self.target.code] >= NAMED) and self.seen - (self.first_read or self.seen) < DECIDE_S

    def _his_card(self):
        """用户给它指定的那种卡，见 Purse.named()。一条都没写的不多问。
        名字没认到几眼的，当还不知道是谁：有一百多对名字只差一个字，头一眼漏了字，后来名字又一直被成功率盖住，就会拿错卡。"""
        if not (self.target.special and self.purse.offer.picks.rows):
            return "", ""
        return self.purse.named(self.target.code if self.kinds[self.target.code] >= NAMED else "", self._seems())

    def _undecided(self, why):
        """指定了卡、可是说不准该不该用、用哪种的返回真：先不许投，接着看。看清了还是不行、看不清的，收场留给他。why 是 _his_card() 给的。"""
        if why and (why == UNREAD or not self._looking(self._seems())):
            raise _Done("left", why)
        return bool(why)

    def _off_limits(self):
        """用户点过名的，当场收场，一张不投。名单上有它、可是还看不清是谁、是哪一种的返回真：先不许投，接着看，最多 DECIDE_S 秒。"""
        if not (self.target.special and self.target.code):
            return False
        if not (why := self.purse.spared(self.target.code, self._kinds())):
            return False
        if self._looking(self._kinds()):
            return True
        self.spared = True
        raise _Done("left", why)

    # ---- 旁边那些挡不挡着 ----

    def _plain(self, tag):
        """换成镜头要转几度才对着它、它比水平线高几度：低着头看到的、抬着头看到的，换过才能放在一起比。"""
        return tag._replace(right=self._yaw(tag.right, tag.up), up=self.tilt + tag.up)

    def _same_to_us(self, tag):
        """抓的是普通的，旁边这只也是普通的、同一种，名字看得清：投中哪只都一样，不用躲着它。tag 是换过 _plain 的也行，没换过的也行：差得不多。"""
        return self._mate(tag, True) or not self.target.special and not tag.special and bool(self.target.code) and self._who(tag.name) == self.target.code

    def _itself(self, tag, place):
        """没认出它自己的那一眼，这块名牌是不是它，只是 SPECIAL 没认出来：就在那里，名字、等级也对得上。写着别的名字、等级差得多的，挨得再近也是挡在前面的那只。"""
        return (math.hypot(tag.right - place.right, tag.up - place.up) <= 3. and self._who(tag.name) in ("", self.target.code)
                and (None in (tag.level, self.level) or abs(tag.level - self.level) <= 3))

    def _far(self, tag, body, slack, unsure=SHRINK_M):
        """名牌的主人离镜头几米，平着量。近到名牌变大了的，照大小算；没变大的，照名牌离地几米、比水平线高低几度算。
        名牌贴着水平线的算不出来，当它有 unsure 米：旁边的往近处算，要抓的那只往远处算，不然挡在前面的会当成排在后面。"""
        high, (lift, size) = math.radians(tag.up + slack), body
        rise = lift + size / 2 - self.over          # 名牌比镜头高几米
        reach = rise / math.sin(high) if rise * high > 0. else 0.
        far = SHRINK_M / tag.size if tag.size > 1.12 else reach if reach > SHRINK_M else unsure          # 算出来比 SHRINK_M 还近，名牌却没变大：地不平，也算不得数
        return min(far, max(unsure, FAR_WALK_M)) * math.cos(high)

    def _called(self, tag):
        """这块名牌的主人是谁。这一眼名字没认出来的，照刚刚在那里看到的算；惹过的一直不写名字，是空的。"""
        code, way = self._who(tag.name), self.heading + tag.right
        there = next((one for one in self.named if self.seen - one[3] < KEEP_S and _apart(way, one[0]) < 5. and abs(tag.up - one[1]) < 3.), None)
        if code:
            self.around.add(code)
            self.named = [one for one in self.named if one is not there and self.seen - one[3] < KEEP_S] + [(way, tag.up, code, self.seen)]
        return code or (there[2] if there else "")

    def _blocks(self, tag, mine):
        """这块名牌的主人会不会挡着：身子占的宽度够得着准心，又不是明显排在它后面。大个子身子宽，贴到跟前的占的地方大，照它自己多大、离多近放宽。
        两块都是换过 _plain 的。仰着几度说不准，地也不平：往坏的那头算。"""
        name = self._called(tag)
        if tag.up - self.tilt < -3. or not (tag.level or tag.special or name):
            return False
        body, slack = self._size(name) if name else max(map(self._size, {self.target.code, *self.around}), key=lambda size: size[1]), min(30., max(4., self.loose))
        if not name and SHRINK_M / max(1., tag.size) * math.sin(math.radians(tag.up)) > body[0] + body[1] / 2 - self.over + 1.:
            body = TALL                             # 惹过的不写名字，不知道是谁：照这附近几种里最大的算，名牌高得不像它们的照叶冠驼算
        mine, unsure = mine._replace(size=median(self.sizes)) if self.sizes else mine, FAR_M if self.target.special else FAR_WALK_M         # 普通的老远就有名牌
        pairs = [(self._far(tag, body, off), self._far(mine, self._size(), off, unsure)) for off in (-slack, slack)]
        if abs(tag.right - mine.right) > max(CROWD_DEG, math.degrees(math.atan((WIDE[0] * body[1] + WIDE[1]) / min(far for far, _ in pairs)))):
            return False
        known = name and self.facts and {name, self.target.code} <= set(self.facts.bodies)         # 不知道是谁、名牌有多高的，看不出前后
        return not (known and all(far > 1.33 * ours for far, ours in pairs))

    def _overhead(self, looks):
        """跟前的大个子名牌高出画面：抬头看几眼，返回 ([(名牌, 那一眼认没认出它自己)], 看没看清)，名牌换过 _plain。贴在人身边的仰到四五十度，所以能抬多高抬多高，
        只要它自己的名牌还在画面下半截：边看边跟着它，不然放下来就找不着了。停在空中的也要看：镜头压低三十多度，跑到脚下的照样高出画面。
        先抬一点看一眼：压着东西的时候，准心上方那几个成功率的大字会盖住挡在前面那只的名牌，准心一挪开就没了；一下抬到顶，矮的那只又掉出画面底下。
        准心压着东西时游戏会锁住它，推镜头的前十来度全被吃掉（2026-12-23 实机：锁着推 25 度，一度没动；放下来时又一度不少，于是低了十几度，把它看丢了）。
        所以抬了几度照它的名牌在画面上挪了多少算：没抬够就再推，抬了多少才放下多少。"""
        up = max(RISE[0], min(RISE[1], self.at[1] + RISE[2])) if self.at else RISE[0]
        pushed, seen, fine, before = 0., [], True, self.at and self.at[1]
        raised = lambda: before - self.at[1] if self.at else pushed            # 推的时候 at 跟着改，亲眼看到它就换成真的
        for step, wanted in ((up, looks),) if up < RISE[0] + 1. else ((PEEK_DEG, 1), (up - PEEK_DEG, looks)):           # 只抬二十度的，矮的那只还在画面里
            goal, good, again = raised() + step, 0, 0
            pushed += self._lift(step, not pushed)          # 只有头一下是压着它推的
            for _ in range(wanted + 3):
                tags = self.eyes.tags(self._glance()[0])
                mine = self._mine(tags, self.at) if self.at and not self.pending else None
                seen += [(self._plain(tag), bool(mine)) for tag in tags if tag is not mine]
                if mine:
                    if abs(eaten := self.at[1] - mine.up) > SHORT_DEG:         # 推出去的被吃掉了这么多（负的）：仰着几度、推了几度都照真的记
                        self.tilt, self.pushed = self.tilt + eaten, (self.pushed[0], self.pushed[1] + eaten)
                        self.grip = min(GRIP_DEG, max(self.grip, self.grip - eaten))
                    self.tagged, self.at, self.faced = self.seen, (mine.right, mine.up), self.heading
                    self._hurry(self._yaw(mine.right, mine.up))
                    if goal - raised() > SHORT_DEG and again < 2:
                        again += 1
                        pushed += self._lift(goal - raised(), raised() < SHORT_DEG)
                        continue
                good += bool(mine or self.pending)  # 连它自己的名牌都没看到的那一眼，多半是画面花了，旁边有没有也说不准，不算数
                if good == wanted:
                    break
            fine = fine and good == wanted
        self._turn(0., -raised(), .15)              # 抬了多少就放下多少
        return seen, fine

    def _lift(self, up, held):
        """往上抬这么多度，返回抬了几度。held 是还被它吸着：上回被吃掉多少，这回就多推多少。多推的那份不算抬了，真抬多少下一眼照画面量。"""
        extra = self.grip if held else 0.
        done = self._turn(0., up + extra, .15)
        if extra:
            self._moved(0., -extra * done)
            self.pushed = self.pushed[0], self.pushed[1] - extra * done
        return up * done

    def _rushing(self, tag, mine, seen):
        """惹过的不写名字，多半正朝人冲过来，这会儿还远，一两秒就站到跟前。seen 是抬头那几眼里在它那儿看到的：最后两眼有一眼写着名字的，是另一眼漏认了。
        上回抬头就在那里、没挪过的，不是冲着人来的。"""
        stood = any(self.seen - when > 1.5 and self._same_spot(tag, way, up) for way, up, when in self.bare)
        return abs(tag.right - mine.right) < RUSH_DEG and len(seen) > 1 and not any(self._who(one.name) for one in seen[-2:]) and not stood and self._far(tag, TALL, 0.) < FAR_M

    def _same_spot(self, tag, way, up):
        return _apart(self.heading + tag.right, way) < 4. and abs(tag.up - up) < 3.

    def _towered(self):
        """跟前有没有大个子挡着：它的名牌在九度外，或者高出画面，身子却已经在准心上。看到过一次，之后就要多看几眼。没看清的也当挡着。
        附近没有名牌那么高的，就不抬头：准心压着目标时游戏会锁住它，抬头要先挣开，常常反而把它看丢了。"""
        if not self.tower and not self._high_ones():
            self.checked = self.port.now()
            return False
        apart = lambda one, other: math.hypot(one.right - other.right, one.up - other.up)
        tags, clear = self._overhead(OVERHEAD[self.tower])
        mine = self._plain(Tag(*self.at, 1., None, "", ""))
        tags = [tag for tag, known in tags if not self._same_to_us(tag) and (known or not self._itself(tag, mine))]         # 认出了它自己的那一眼，别的挨得再近也不是它
        blocked = any(self._blocks(tag, mine) or self._rushing(tag, mine, [one for one in tags if apart(one, tag) < 4.]) for tag in tags)
        self.bare = [next((old for old in self.bare if self._same_spot(tag, *old[:2])), (self.heading + tag.right, tag.up, self.seen)) for tag in tags if not self._who(tag.name)]
        if blocked:
            self.tower, self.crowded, self.clear, self.why = True, self.seen, 0, "有别的奇波挨着它，怕投错，没有投。"
        elif clear:
            self.checked = self.port.now()
        return blocked or not clear

    def _high_ones(self):
        """附近有没有名牌高出画面的那几种。资料没说没有的，就当有；见到过一只的，也是有。"""
        known = self.facts.bodies if self.facts else {}
        return not self.low or any(known.get(code, TALL)[0] > HIGH_M for code in {self.target.code, *self.around} - {""})

    def _size(self, code=None):
        """(名牌比身子正中高几米, 身子多大)。不说是哪种，就是要抓的那只。"""
        return self.facts.bodies.get(self.target.code if code is None else code, BODY) if self.facts else BODY

    def _body(self, tag, arc):
        """身子在哪。名牌比身子正中高多少照资料；离镜头多远，近了看名牌变大多少，远了只能猜。
        压住了就守着那个高低，只往算出来的正中慢慢挪；正对着算出来的地方却没有弧，换一个猜。"""
        lift, size = self._size()
        big, high = median(self.sizes), math.radians(self.tilt + tag.up)
        drop = lambda far: math.degrees(high - math.atan2(far * math.sin(high) - lift, far * math.cos(high)))
        half = lambda far: max(FIT_DEG, math.degrees(math.atan(.35 * size / far)))
        if big > 1.12:
            far, near, most = (SHRINK_M / big,) * 3
        else:                                       # 大个子站在平地上看，名牌越往上就越近；别的，照标记走过来的离得远些
            far = (12. if self.marks_led else 9.) if lift < BIG_M else 12.5 if high < .1 else (lift + size / 2 - 2.) / math.sin(high)
            near, most = SHRINK_M, FAR_M if self.target.special else 25.                    # 普通的老远就有名牌
            far = max(near, min(most, far * (1., .7, 1.4, 2.4)[self.guess % 4]))
        self.over = max(CAMERA_M, lift + size / 2 - far * math.sin(high)) if high < -.14 else CAMERA_M           # 停在空中：名牌在水平线底下老多
        middle, tall = drop(far), lift >= BIG_M
        over = OVER_DEG[tall]
        if arc and abs(tag.right) <= over:
            self.held = tag.up
        elif arc == "" and abs(tag.right) < 2.:
            if self.held is not None and abs(tag.up - self.held) > .3 and not tall:             # 大个子要一直挪到正中：停在脖子上，走一步就换成后面那只
                self.stay = True
            elif self.held is not None or abs(tag.up - min(middle, DROP_DEG)) < 1.5:
                self.guess, self.held, self.stay = self.guess + 1, None, False
        step = max(1., half(far) / 2)
        want = min(middle, DROP_DEG) if self.held is None else self.held if self.stay else self.held + max(-step, min(step, middle - self.held))
        close = middle - half(far) > DROP_DEG
        uphill = close and self.backs > BACKS       # 名牌高，可能是离得近，也可能是它站得高：退了这么多步还这么高，就是站得高，照最低的那里投
        easy = self.ways.quick and not (tall or self.bounced) and .5 <= tag.up <= DROP_DEG and abs(tag.up - middle) <= NEARLY_DEG          # 弧亮着、它的名牌就在准心正上方，高低也差不多：游戏锁的就是它。差得多的，锁着的是贴在跟前、名牌被成功率盖住的另一只。弹回来过一张的，照旧要对准身子
        on = bool(arc) and abs(tag.right) <= over and (abs(tag.up - middle) <= half(far) or uphill and tag.up > DROP_DEG - 1.5 if tall else easy or drop(most) - half(most) <= tag.up <= drop(near) + half(near))
        return Spot(self._yaw(tag.right, tag.up), tag.up - want, on, -2. if close and not on and not uphill else 0.)            # 已经压在它身上，就别再退

    def _yaw(self, right, up):
        """画面上差这么多度，镜头要转几度：低着头、仰着头的时候，要多转一些。"""
        low = math.radians(self.tilt)
        return math.degrees(math.atan2(math.tan(math.radians(right)), max(.1, math.cos(low) - math.tan(math.radians(up)) * math.sin(low))))

    def _who(self, name):
        """名牌上认到的字是哪种奇波，返回编号。字贴在背景上，常会认错一个：和谁最像就是谁，不够像、两个一样像都不算。"""
        if name not in self.known:
            alike = sorted(((SequenceMatcher(None, name, known).ratio(), known) for known in set(self.names.values())), reverse=True)
            best = alike[0][1] if alike and alike[0][0] >= .6 and (len(alike) == 1 or alike[0][0] - alike[1][0] >= .1) else None
            codes = [code for code, known in self.names.items() if known == best]           # 有的名字有两个编号，要的是能抓的那个
            self.known[name] = min(codes, key=lambda code: (code not in self.picky, not self.facts or code not in self.facts.species), default="")
        return self.known[name]

    def _sure(self, frame, sight, key, last=False):
        """(它在哪, 这一眼能不能算数)：手里是这张卡、准心外面有弧、名牌对得上、压在它身上，旁边没挨着别的，它没在横着跑，也没人在打我们。
        last：看完就按的那一眼，要赶在时限里，镜头转了多少、它跑多快照前两眼的，不重新量。"""
        if not last:
            self._drift(frame, sight.arc)
        spot = self._spot(frame, sight, last)
        if spot is None and self.flying is not None and sight.arc and self.at and abs(self.at[0]) <= OVER_DEG[0] and self.seen - self.tagged < KEEP_S:
            spot, self.tagged, self.clear, self.pace = Spot(self.at[0], 0., True), self.seen, self.clear + (self.crowded != self.seen), 0.           # 连着投普通的：惹过的只剩等级一行，压住以后正好被成功率的大字盖住。弧没断过，就还是它
        sure = bool(spot and spot.on and sight.card == key)
        for bad, why in ((self.seen - self.crowded <= CROWD_S or self.clear < CLEAR, "有别的奇波挨着它，怕投错，没有投。"), (abs(self.pace) >= PACE_DEG, "它一直横着跑，怕投空，没有投。"),
                         (self.seen - self.hit_at <= CALM_S and not self._hit_by_whom(), "有奇波在打我们，没有投。")):
            if spot and self.tagged == self.seen and bad:
                sure, self.why = False, why
        self._note(spot=spot and tuple(round(v, 1) for v in spot), arc=sight.arc, card=sight.card, pace=round(self.pace, 1), sure=sure)
        return spot, sure

    # ---- 镜头 ----

    def _turn(self, right, up, settle=SETTLE_S):
        """转镜头，返回转了几成。画面一花，后面几下会被挡掉，所以只照真推了的记。转得多的，画面要一会儿才跟上：settle 秒以内的画面不看。"""
        done, tilt = self.port.turn(right, up), self.tilt
        self._moved(right * done, up * done)
        self.pushed = self.pushed[0] + right * done, self.pushed[1] + self.tilt - tilt
        self.seen = max(self.seen, self.port.now() + settle)
        return done

    def _moved(self, right, up):
        """镜头转了这么多，不管是推的还是它自己转的：仰着几度、朝哪边、它的名牌该在哪、上一眼它在哪，都跟着改。"""
        self.tilt, self.heading = max(-LEVEL_DEG, min(70., self.tilt + up)), self.heading + right
        self.at = self.at and (self.at[0] - right, self.at[1] - up)
        self.before = self.before and (self.before[0], self.before[1] - right)

    def _drift(self, frame, arc):
        """镜头真转了几度，和推出去的对一对。压住以后游戏自己会跟着它转（真投的连拍里每秒 4 到 11 度），刚切界面又有一阵不理鼠标：
        光照推的记，它在跑也看不出来，仰着几度也越记越错。差得不多的先不改，也不换一眼来比，慢慢转的攒一会儿也看得出来；
        认不出景物的先照推的算，等下一眼再对；压着它、又好一阵对不上的，仰角就说不准了。"""
        scene, locked, since = self.eyes.scene(frame), arc != "", self.seen - self.scened
        if scene is None:
            return
        real = self.eyes.turned(self.scene, scene) if self.scene is not None else None
        if real is not None:
            more = [turn - push for turn, push in zip(real, self.pushed)]
            if since < 1. and all(abs(off) <= SLIP[0] + SLIP[1] * abs(push) for off, push in zip(more, self.pushed)):
                return
            self._moved(*more)
            self.helps = more[0] / max(.1, since) if locked or self.locked else 0.
            if self.helps and abs(more[0]) > 1.:    # 镜头自己往那边转，就是它往那边跑：等会儿找它，也往那边转
                self.way = math.copysign(STEP_DEG, more[0])
        elif self.scene is not None:
            if since < 1. and max(map(abs, self.pushed)) < 10.:
                return
            if locked or self.locked:
                self.loose += LOOSE[1] * min(3., since)
        self.scene, self.scened, self.pushed, self.locked = scene, self.seen, (0., 0.), locked

    def _level(self, up):
        """镜头放到离放平差 up 度。亲眼看准了到过底，才算知道现在仰着几度；没看准的，旁边的一律当挨着，也一律抬头看。"""
        self.flat = True
        proven = level_view.level(lambda degrees: self._turn(0., degrees), lambda: self.eyes.scene(self._glance()[0]), self._wait, up, self.eyes.stays)
        self.loose = LOOSE[0] if proven else 90.    # 仰着几度照真推出去的记：最后往上抬的那一下，画面一花就只抬了一半
        self.at = self.before = self.scene = None
        self.seen = max(self.seen, self.port.now() + .25)
        frame, sight = self._glance()               # 马上记一眼景物：接着看卡的那两秒，镜头可能已经在自己跟着转了
        self._drift(frame, sight.arc)

    def _hurry(self, right):
        """它每秒横着挪几度。镜头推的、自己转的，都已经从上一眼的位置里减掉了。"""
        if self.before and .03 < self.seen - self.before[0] < 1.:
            speed = max(-RUN_DEG, min(RUN_DEG, (right - self.before[1]) / (self.seen - self.before[0])))
            self.pace, self.paced = self.pace + .5 * (speed - self.pace) if self.paced else speed, True
            self.way = math.copysign(STEP_DEG, self.pace) if abs(self.pace) > 3. else self.way
        self.before = self.seen, right

    def _follow(self, spot, arc=""):
        """转过去，它在走就往前多转一点，镜头自己会跟着转的那一份不用推；离得远就往前走一小段。
        好一阵看不到它，就一直往同一边转着找：标记贴在边上时指的方向靠不住，照着转会来回打转。"""
        now = self.port.now()
        if self.glide and not self.booked and self._ill_placed(spot, arc):
            return
        if spot is None:
            if self.facing is not None and self.missed > 1:         # 两眼都没看见，照地图转过去
                off, self.facing = (self.facing - self.heading + 180.) % 360. - 180., None
                if self.tagged == -math.inf and abs(off) > 15.:
                    self.way, self.found = math.copysign(STEP_DEG, off), now
                    self._turn(off, 0., .1)
                    return
            if now - self.found > LOST_S and self.missed > 2:               # 另一条线程认整屏的字时，一秒只看得到两眼
                if not self.chased and median(self.sizes) <= 1.12 and not self.perch:              # 刚刚还看得见，多半是走出十米了：先往前跟一小步，再转头找。贴在跟前的不是，那是名牌高出了画面。悬在半空的也不跟：2026-12-27 实机这样越跟越近，飞到它头顶，名牌全被成功率盖住。真走出十米的，标记自己会冒出来
                    self.chased, self.found = True, now - LOST_S + .5
                    return self._walk(3.)
                if self.ways.quick and not (self.turns or self.flat) and self.loose > LOOSE[2]:        # 进来的时候没放平：要转着找了，先放平
                    self._level(LOOKS_AT[0])
                if self.glide and not (self.turns or self.peeked):              # 悬着的：近得没有标记、名牌又在画面底下，平着转多少圈都看不到
                    self.peeked, self.found = True, now - LOST_S + .5
                    self._turn(0., PEEK_DOWN - self.tilt)
                    return
                if not self.turns:                  # 第一圈照刚才看到它时的俯仰，往它跑的那边转
                    looks = LOOKS_DOWN if self.glide else LOOKS_AT
                    first = looks[0] if self.tagged == -math.inf or self.glide else max(-40., min(15., self.tilt))          # 低头看着脚底下转圈，什么都看不到
                    self.looks = [first, *(up for up in looks if abs(up - first) > 8.)]
                if self.turns >= 8 * len(self.looks) and self.glide and self._recent():
                    self._move_us("看到过它，后来转了几圈都没再看到，没有投。")
                if self.turns >= 8 * len(self.looks):
                    raise _Done("escaped", "转了几圈都没看到它。" if self.why == "没看到它。" else self.why)
                if self.turns and self.turns % 8 == 0 and self.loose > LOOSE[2]:
                    self._level(self.looks[self.turns // 8])
                self._turn(self.way, self.looks[self.turns // 8] - self.tilt)
                self.turns, self.nods, self.pace, self.paced = self.turns + 1, 0, 0., False
                self.found = self.seen - LOST_S + .25
            return
        self.found, self.turns, self.peeked = now, 0, False
        ahead = (self.pace - self.helps * bool(arc)) * (now - self.seen + SETTLE_S) + max(-LEAD[1], min(LEAD[1], self.pace * LEAD[0]))
        if self.flying is not None and spot.on:     # 连着投的刚从别处甩过来，量到的快慢多半是镜头在抖，提前量别推过头
            ahead = max(-LEAD[1], min(LEAD[1], ahead))
        self._turn(spot.right + ahead, spot.up)
        if spot.go and abs(spot.right) < 12.:
            self._walk(spot.go)

    def _move_us(self, why):
        """这个站位投不成：外面换一个再来。"""
        self.restand = True
        raise _Done("escaped", why)

    def _ill_placed(self, spot, arc=""):
        """悬着：它凑到脚底下来了没有。太陡的、一低头就看丢的，往后退；比它高太多的，退了照样陡，外面停低一点再来。退过一步、转过镜头的返回真。
        2026-12-27 实机六次没成的都是这样：名牌出了画面，或者被成功率盖住，软件只会转着圈找、往前走，越走越陡。首席往后退十来米，四次都马上投成了。"""
        if self.thrown and not self.lone:
            return False
        covered = spot is None and bool(arc) and self.tilt < -STEEP_DOWN         # 低着头，准心压着东西，名牌却看不见：多半就是它，名牌被成功率盖住了
        if covered and not self._recent():
            self._saw(0., 0.)
        if not self._recent():
            return False
        when, down, low, flat, metres, _ = self.under
        fresh = when == self.seen
        self.steep = (self.steep or self.seen) if fresh and down > STEEP_DOWN and not (spot and spot.on) else None if fresh else self.steep
        if fresh and metres and low > OVER_M and down > STEEP_DOWN - 5.:
            if len(self.metres) < 2:                # 只看清一眼米数：转过去再看一眼，先别往前走
                self._turn(spot.right, spot.up)
                return True
            if self._vague() and not self.flat:     # 进来的时候没放平过，仰着几度是猜的：放平了再量
                self._level(LOOKS_AT[0])
                return True
            self._move_us(f"停得比它高了约 {low:.0f} 米，看下去太陡，没有投。")
        lost = spot is None and self.missed > 2 and self.port.now() - self.found > LOST_S and not self.turns and down > 20.
        if STAND_M - flat < 3. or self.stands >= STANDS:
            return False
        if not lost and (self.steep is None or self.seen - self.steep < 1.5):
            return covered and self.steep is not None           # 先压着它别转走，看是不是真认不出来
        if self.stands and self.deep and self.seen - self.deep.t < SIGHTED and self.deep.low > HIGH_UP_M:            # 退开过，走到看得见名牌的地方又太陡：是停高了，退几次都一样
            self.under = self.deep
            self._move_us(f"停得比它高了约 {self.deep.low:.0f} 米，看下去太陡，没有投。")
        return self._back_off(STAND_M - flat, low, flat)

    def _room(self, way, want):
        """往 way（从进来时算起往右几度）平着挪 want 米，挪得了几米；外面看不出来的是 None。实际挪的说不准，最多到算的 SLIDE 倍，前面几次也一样：
        所以人在哪、这一下到哪，照算的到最远的都问一遍（连退三次，照算的还在墙这边，真人已经过去了）。"""
        rooms = [self.glide(way, spot, want * SLIDE, self.sway) for spot in {tuple(k * v for v in self.went) for k in (1., (1. + SLIDE) / 2, SLIDE)}]
        return None if None in rooms else min(rooms) / SLIDE

    def _sail(self, go, hold):
        """往前（go 是正的）、往后按这么久，记下离进来的地方几米。悬着的先放平镜头：低着头往前是往下扎，往后是往上升，高低变了飞行那边不知道。没按出去是假。"""
        if self.perch and abs(self.tilt) > 2.:
            self._turn(0., -self.tilt, .1)
        if not self._press("forward" if go > 0 else "back", hold):
            return False
        far, way = math.copysign(_drifts(self.held_s) if self.perch else hold * WALK_M * (3. if self.riding else 1.), go), math.radians(self.heading)
        self.went = self.went[0] + far * math.sin(way), self.went[1] + far * math.cos(way)
        self.sway += abs(far) * SLIDE * math.sin(math.radians(SWAY_DEG)) * self.perch
        return True

    def _back_off(self, want, low, flat):
        """往后退 want 米，再低头看它该在的地方。退路外面照地形、障碍查过。"""
        began, room = self.port.now(), self._room(self.heading + 180., want) or 0.
        if room < 3.:
            self._move_us("它在我们脚底下，身后又没有地方可退，没有投。")
        go = min(want, room)
        self._note(back_off=round(go, 1), low=round(low, 1), flat=round(flat, 1), tilt=round(self.tilt))
        was = self.went
        self._sail(-1., press_seconds(go))
        flat += math.dist(was, self.went)
        self._wait(.5)                              # 松开以后还会滑一段
        self.seen = self.port.now()
        self._turn(0., -math.degrees(math.atan2(low, flat)) - self.tilt, .1)
        self.stands, self.base, self.walked = self.stands + 1, self.went, 0.            # 往前挪的那几米、那几秒从新站位重新算
        self.metres, self.strides, self.vain, self.dim, self.blind, self.idle, self.barred, self.arrived = [], [], 0, 0, 0, None, None, None
        self.at = self.before = self.scene = self.under = self.steep = self.held = None
        self.missed = self.nods = self.turns = 0
        self.stay, self.checked, self.found = False, -math.inf, self.port.now()
        self.spent += self.port.now() - began
        return True

    def _walk(self, go):
        """往前走一小段，再看；go 是大约几米，负的是往后退。"""
        fast = WALK_M * (3. if self.riding else 1.)
        rest = max(0., min(self.roam - math.hypot(*self.went), PERCH_M - math.dist(self.went, self.base) if self.perch else math.inf)) if go > 0 else math.inf
        hold = max(.25, min(self.stride, abs(go) / WALK_M, press_seconds(rest) if self.perch and rest < 99. else rest / fast))          # 快到头了，最后一步迈小一点
        far = math.copysign(_drifts(hold) if self.perch else hold * fast, go)
        to = self.went[0] + far * math.sin(math.radians(self.heading)), self.went[1] + far * math.cos(math.radians(self.heading))
        over = math.hypot(*to) > max(self.roam, math.hypot(*self.went)) + 1e-6          # 这一步迈出去就太远了，先不迈。往出发的地方走的随时可以
        over = over or self.perch and go > 0 and math.dist(to, self.base) > PERCH_M + 1e-6
        if self.glide and go > 0 and (self.walked >= WALK_S or over) and self.under:
            self._move_us("往前挪了一阵，还没走到能看清它的地方。")
        if self.walked >= WALK_S or over:
            raise _Done("escaped", "离它太近，身后又没有地方可退，没有投。" if over and go < 0 else "走了一阵还没走到能看清它的地方。")
        if self.metres and go > 0 and (now := median(self.metres)) >= 9.:       # 十米以内没有标记：写着两三米的是读漏了一位，比不出走近了没有
            if not self.strides or now <= self.strides[-1] - 1.:
                self.vain = 0
            elif self.idle is None or self.seen - self.idle < IDLE_S or len(self.metres) < 3:      # 上一步白走了：前面挡着，或者它们一群正往远处走（每秒三米，追不上）。先等一会儿
                self.vain, self.idle = self.vain + (self.idle is None), self.seen if self.idle is None else self.idle
                if self.vain < 3 or len(self.metres) < 3:
                    return
                raise _Done("escaped", f"往前走了三回都没走近，离它还是 {now:.0f} 米：前面多半挡住了，要不就是它一直在走。没有投，请换个地方站，再来一次。")
            self.strides, self.idle, self.marks_led = [*self.strides, now], None, True
        room = self._room(self.heading + 180. * (go < 0), abs(far)) if self.glide else None
        if room is not None and room < abs(far) - .1:
            self._move_us("前面有东西挡着，过不去，还没走到能看清它的地方。" if go > 0 else "离它太近，身后又没有地方可退，没有投。")
        if go > 0:                                  # 往前走过就从头读；一直读不出来的，走一步再看几眼
            self.blind += self.dim >= DIM and not self.metres
            self.metres, self.dim = [], 0
        low = self.tilt
        if self._sail(go, hold):
            self.walked += hold
        if self.perch:                              # 走完再低头看它
            self._turn(0., low - self.tilt)
        if go < 0:                                  # 自己退出来的，不是它走远了
            self.backs, self.arrived = self.backs + 1, None
        self.before, self.checked = None, -math.inf             # 挪过地方，刚才在旁边、在背后的可能就到跟前了：抬头看过的不算数

    # ---- 瞄准 ----

    def _aimed(self):
        """挑一张、选上、跟住它，照画面写的成功率再问一次算盘，直到它说就投这张。返回 (卡, 成功率, 张数)。"""
        for _ in range(len(KINDS) + 1):
            key = self._choose().key
            self._select(key)
            if ready := self._aim(key):
                return ready
        raise _Done("left", "几种卡来回比，没挑出合适的，没有投。")

    def _aim(self, key):
        """跟住它，边跟边认字：成功率要两眼一样，张数要和看卡的时候一样。返回 (卡, 成功率, 张数)；该换一张更合适的，返回 None。"""
        self._say("正在瞄准")
        self.why, self.found, self.turns, self.before = "没看到它。", self.port.now(), 0, None
        if self.perch and self.found >= self.hang_until:
            raise _Done("escaped", "在空中停得够久了，还没投成。")
        named = self._his_card()
        swaps, until, last, shown, told, wrong, asked, whys = self.swaps, min(self.found + PERCH_S, self.hang_until) if self.perch else self.found + AIM_S, self.shown.get(key), None, "", 0, -math.inf, Counter()             # last：刚才读过的，再读到一样的就行
        self.spent = 0.
        since, self.rough, grown = -math.inf, None, self._grown(key)            # since：last 是哪一眼读到的
        guessed = self.expect is not None and not (self.level and self.kinds[self.target.code] > 1)              # 手里这张是照资料猜着拿的
        if self.flying:
            until = self.found + NEXT_S + max(0., EARLY_S)
        while self.port.now() < until + self.spent:
            frame, sight = self._glance()
            if self.flying:
                self._heard(frame)
                if self.tagged == -math.inf and self.port.now() - self.found > NEXT_S:
                    raise _Done("left", "旁边没有别的要抓的了。")
            if self.duck:
                self._sidestep()
                continue
            if sight.slots and sight.card != key:            # 栏停在另一页的也要重新选
                self._select(key)
                continue
            spot, sure = self._sure(frame, sight, key)
            if self.swaps != swaps:
                return None
            doubt = self._off_limits()              # 说不准是不是点过名的：照样瞄着、读着成功率，只是不往下投
            now = self._his_card()
            if vague := self._undecided(now[1]):    # 说不准该用哪种卡的也一样
                doubt, self.why = True, now[1] if sure else self.why
            elif now != named:                      # 看清了：手里的可能不是该用的那种，回去重新挑
                return None
            if guessed and not vague and self.level and self.kinds[self.target.code] > 1:              # 名牌认出来了：照真的等级再挑一次，不等读出这一张的成功率
                guessed = False
                if self._choose().key != key:
                    return None
            if sure and self.tower and self.port.now() - self.checked >= CHECK_S:              # 抬头看要一秒多，平常只在按下去之前看。看到过有大个子挡着的，先看清它走开没有，别白记账
                self._towered()
                continue
            if self.ways.quick and self._murky():
                self._level(LOOKS_AT[0])
                continue
            on = sure or self.ways.quick and shown is None and spot is not None and spot.on and self.tagged == self.seen != self.crowded         # 读数字不费卡：压着它就读，不等别的都对
            if sure and shown is not None and not doubt:
                if ready := self._counted(frame, sight, key, shown):
                    if self.ways.quick:             # 后面只剩一眼，这一眼看出来的偏差先转掉
                        self._follow(spot, sight.arc)
                    return ready
                wrong += self.miscounted
                if wrong >= (2 if self.recalled else 3):
                    if not self.recalled:
                        raise _Done("left", "卡的张数两次读的不一样，没有投。")
                    self._survey()                  # 上回认的不作数了：他自己用过卡，或者又捡到了
                    return None
            elif on or spot and sight.arc == "" and max(abs(spot.right), abs(spot.up)) < 3. and self.port.now() - asked > SAID_S:         # 对着它却没有弧：看看右边写着什么
                got, asked = self.eyes.aim(frame, sight), self.port.now()
                if got.why and got.why == told:     # 两眼写的一样才信
                    self._refused(got)
                told = got.why
                if sure:
                    self.why = "成功率一直没看清，没有投。"
                right = grown and got.ready and abs(got.shown - grown[1]) < .003         # 正好是算出来该跳到的那个数，一眼就够
                if got.ready and not vague and (right or got.shown == last and (not self.ways.quick or self.seen - since >= STEADY_S)):
                    last = got.shown
                    if grown and grown[1] - grown[0] > .01 and abs(last - grown[0]) < .002:
                        raise _Done("escaped", "它挣脱过一次，成功率却一点没变，眼前这只多半不是它，先脱战。")
                    self.shown[key] = shown = last
                    if guessed and not self.level:      # 几级还是照资料猜的，资料可能说高了：不照它说便宜的不够，一张张看画面写多少
                        self.expect, guessed = None, False
                    choice = self._choose()
                    if (choice.do, choice.key) != ("throw", key):
                        return None
                    self._say(choice.why)
                    if self.ways.quick and sure and not doubt and (ready := self._counted(frame, sight, key, shown)):         # 这一眼就什么都对：不用再等一眼
                        self._follow(spot, sight.arc)
                        return ready
                if got.ready and got.shown != last:
                    last, since = got.shown, self.seen
                if got.ready and self.ways.quick:   # 下一眼多半就能投：看整块，旁边挨没挨着也一起看清
                    self.whole = -math.inf
            whys[self.why] += 1
            self._follow(spot, sight.arc)
        raise _Done("escaped", whys.most_common(1)[0][0] if whys else self.why)              # 说耽误得最久的那个缘故

    def _counted(self, frame, sight, key, shown):
        """瞄好了的那一眼，手里这种卡的张数和认卡的时候一样：返回 (卡, 成功率, 张数)。没看清、对不上是 None，对不上的记在 miscounted。"""
        have = self.eyes.count(frame, sight, sight.chosen)
        fine = range(self.stock[key] - len(self.flying or ()), self.stock[key] + 1)         # 连着投的时候，前面几张也许已经少了，也许退回来了
        self.miscounted = have is not None and have not in fine
        if have not in fine:
            return None
        marks = self.eyes.marks(frame)
        if self.target.special and self.at and not self.thrown:
            self._others_mark(marks)
        self.signs, self.aimed = len(marks), self.seen if self.whole == self.seen else -math.inf           # 只看它周围的那一眼不算瞄好：旁边挨着的也许在外面
        if self.flying is not None and self.signs:
            raise _Done("left", "旁边有特殊奇波，普通的先不抓了。")
        return key, shown, have

    def _grown(self, key):
        """挣脱过的那只，再用同一种卡，画面上会多一行「累积星结加成」，成功率往上跳一格：(原来写的, 这回该写的)。没有这回事、算不出来是 None。"""
        was = self.past.get(key)
        if not self.ways.again or was is None or self.facts is None:
            return None
        return was, min(1., was * self.facts.boost[key][self.plus.rank][max(0, self.plus.tier - 1)])

    @staticmethod
    def _foes(tags):
        """惹过的普通奇波：有等级，没有名字，也没有 SPECIAL。"""
        return any(tag.level and not (tag.name or tag.special) for tag in tags)

    def _hit_by_whom(self):
        """快做法：挨了打还能不能投。挣脱出来的它自己在打人，或者看清了打人的那只站在别处，就照投；看不到是谁在打的，它多半就贴在跟前，名牌高出画面、被成功率的大字盖住，会替它挡卡。"""
        return self.ways.again and (self.anon > 0 or self.seen - self.foe_at < KEEP_S)

    def _murky(self):
        """进来的时候没放平，旁边又一直像是挨着：不知道仰着几度，排在老远后面的也当挨着，要放平了才分得开。"""
        if self.flat or self.loose <= LOOSE[2] or self.crowded != self.seen:
            self.rough = self.rough if self.loose > LOOSE[2] and self.seen - self.crowded < CROWD_S else None
            return False
        self.rough = self.rough or self.seen
        return self.seen - self.rough > ROUGH_S

    def _refused(self, got):
        """牌子上写着不能星结。"""
        if got.kind in view.NO_REASON:
            return
        if got.kind == "wait":
            self._wait(.5)
            return
        raise _Done("escaped" if got.kind in ("far", "fight") else "left", got.why)

    # ---- 普通的几只连着投 ----

    def _volley(self):
        """快做法 volley：普通的几只在一起，投出去一张就转去瞄下一只，都投完了再一起看结果。总要抛 _Done。
        每一张照样问卡包、先记账；一只只投一张；画面上出现过特殊奇波（名牌、标记都算）就收手。哪张怎么样了对不上的，账上都按用掉算。"""
        self.flying, base, why = [], self.target.id, ""
        while not why:
            try:
                self.target = replace(self.target, id=f"{base}#{len(self.flying) + 1}")
                left, why = self.purse.left(self._mark())
                if left and (card := self._throw(*self._aimed())):
                    self.flying.append([*card[:2], self.pressed_at, False])
                    self.thrown_ways.append(self.home)
                    self.picky = {self.target.code}             # 后面几张也只投头一只那一种
                    self.within, self.at, self.tagged = True, None, -math.inf
                    self.before, self.pace, self.paced = None, 0., False
                    self.sizes, self.held, self.chased = [], None, True         # 是谁、几级先当和刚才那只一样，好直接选上那种卡
                    self.shown.clear()              # 成功率照样重新读
                    self.hoped.clear()
                    left_over = [way for way, _ in self.mates if all(_apart(way, one) >= SAME_WAY for one in self.thrown_ways)]
                    self.facing = min(left_over, key=lambda way: _apart(way, self.heading), default=None)           # 看见过的那几只里，离得最近的在哪边
                    self._say("投出去了，再瞄旁边那只")
            except (_Done, Refused) as done:
                why = _full(str(done))
        raise self._tally(why)

    def _mate(self, tag, plain=False):
        """连着投的时候，这块没写名字的名牌是不是刚才写着名字的那几只里的：方向对得上，等级也差不多。"""
        if self.flying is None or tag.name or tag.special or not tag.level:
            return False
        way = self.heading + (tag.right if plain else self._yaw(tag.right, tag.up))
        return any(_apart(way, one) < SAME_WAY and abs(tag.level - level) <= 3 for one, level in self.mates)

    def _heard(self, frame):
        """正判着的那几张，有没有哪一张写出了「抓到了」：投了四秒到七秒的才会写，一次写一只。"""
        now = self.port.now()
        due = [one for one in self.flying if not one[3] and EARLY_S <= now - one[2] <= WORDS_S + SHOWN_S + 1.2]
        if due and not self._reading() and view.said(self.eyes.text(frame)).kind == "caught" and now - self.heard_at > 1.:
            due[0][3], self.heard_at = True, now

    def _tally(self, why):
        """等最后一张也有了结果，记账，返回收场的话。"""
        flying, self.within = self.flying, False
        self.watching, self.patience = True, WAIT_S
        last = max((one[2] for one in flying), default=-math.inf)
        try:
            while self.port.now() - last < FAILED_S and not self.page:
                frame, _ = self._glance()
                self._heard(frame)
                self.page = self.inside is False and not self.world and self.eyes.page(frame)
        except (_Done, Halted, *TROUBLE) as stop:
            why = _full(str(stop)) if isinstance(stop, (_Done, Halted)) else why
        self.watching, self.patience, self.flying = False, FROZEN_S, None
        for id, key, _, caught in flying:
            self.purse.settle(id, "caught" if caught else "unknown")
            self.stock[key] -= 1
        got = sum(one[3] for one in flying)
        self.pending, self.stirred = False, self.stirred or bool(flying)
        if not flying:
            return _Done("escaped", why)
        self.purse.counts = {}                      # 退回来几张没数，下回重新认
        return _Done("caught" if got else "left", f"连着投了 {len(flying)} 张，看到写着抓到的有 {got} 只，别的请到奇波小屋里看一眼。{why}")

    # ---- 投、看结果 ----

    def _throw(self, key, shown, have):
        """投卡的唯一出口，按左键投卡只有这里。返回 (账上的编号, 卡, 投之前几张)；确定没投出去是 None，可以重新瞄。
        记账要等硬盘，卡起来能有好几秒，所以先记账，再连着几眼认准是它、压住了，才按。"""
        if key not in KINDS or type(shown) is not float or type(have) is not int or have < 1:
            raise _Done("left", "该看清的没有都看清，没有投。")
        known = lambda: (self._kinds(), self._seems(), self.target.code)
        was, named = known(), self._his_card()
        id, how = self.purse.spend(key, replace(self.target, id=self._mark()), shown, kinds=was[0], seems=was[1], worked=self._worked(key), level=self.level, count=have), "back"        # 不许就抛出来
        until, swaps = self.port.now() + LAST_S, self.swaps
        lone = lambda: self.ways.quick and self.seen - self.company > KEEP_S
        alone = lone()
        floor = LOOKS - 2 if alone else 0                       # 快做法：附近没有别的，瞄好的那一眼就算一眼，刚瞄好就记完账的只要最后一眼；走开过的从倒数第二眼数起
        looks = LOOKS - 1 if alone and self.port.now() - self.aimed < AIMED_S else floor
        self.booked = True
        try:
            while how and self.port.now() < until:
                frame, sight = self._glance()
                if looks == LOOKS - 2:              # 最后一眼只看它周围，所以前一眼看整块
                    self.whole = -math.inf
                spot, sure = self._sure(frame, sight, key, looks == LOOKS - 1)
                named_at = self.seen                # 认过名牌的是这一张
                if alone and not lone():            # 记账的时候又来了别的：照旧从头连着三眼
                    alone, floor, looks = False, 0, 0
                if self.swaps != swaps:             # 记的是原来那只的账
                    break
                if self.target.special and known() != was:          # 记账以后又看清了一些：不是刚才问过的那几种了，点过名的回去重新瞄、重新问
                    was = known()
                    if self.purse.spared(self.target.code, was[0]) or self._his_card() != named:            # 该用的卡也可能不是这种了
                        break
                if self.ways.quick and not self.tower and not self._high_ones():            # 附近没有名牌高出画面的：不用抬头，也就不用从头数
                    self.checked = self.port.now()
                if sure and (began := self.port.now()) - self.checked > FRESH_S * (1 + bool(looks)):               # 按下去之前抬头看一眼跟前有没有大个子。刚挪过地方的，看过也不算数
                    if self._towered():             # 刚才读到的成功率也许是它的，重新读
                        self.shown.pop(key, None)
                        break
                    until, looks = until + self.port.now() - began, 0
                    continue
                if not (self.ways.quick and spot is None and sight.arc and sight.card == key and self.seen - self.tagged < GONE_S):         # 弧没断过、只是名牌漏认了一眼的，不从头数，也不往上加
                    looks = looks + 1 if sure and not self.slow else floor          # 在路上卡过的那一眼，到手时已经是老早以前的样子，不算数
                if looks >= LOOKS and self.port.now() - self.seen > LATE_S - .05 and not self._held(key):         # 认字慢的电脑：字认完，那张画面已经旧了
                    looks, self.tardy = floor, self.tardy + 1
                    continue
                if looks >= LOOKS:
                    if self.port.down("throw", within=self.seen + LATE_S - self.port.now()):
                        how = ""
                        break
                    if why := self.port.stopped():  # 把关没放行、助手说没按的，就是没按。发出去了、回话丢了，才说不准
                        if self.port.unsure:
                            how, self.thrown, self.stirred, self.pending, self.pressed_at = "unknown", self.thrown + 1, True, True, self.port.now()
                            why = ("按下去的那一下发没发出去说不准" if getattr(self.port, "own", False) is True else "按下去的那一刻后台桌面断了") + "，可能已经投出去一张，账上先按用掉算。请先看一眼它还在不在，再决定要不要再来。"
                        raise _Done("left", why)
                elif looks:
                    self.signs = max(self.signs, len(self.eyes.marks(frame)))           # 投之前就有的标记，投完看见了不能当成它还在。标记会忽隐忽现，多看几眼
                self._follow(spot, sight.arc)
        finally:
            self.booked = False
            if how:
                self.purse.settle(id, how)
        if how:
            return None
        shot_at = self.seen
        self.thrown, self.within, self.pending, self.pressed_at, self.knew = self.thrown + 1, False, True, self.port.now(), len(self.others)
        self.lone = self.ways.again and bool(self.target.special and self.level) and not (self.others or self.many or self.signs) and (self.lone or self.thrown == 1)
        self.led, self.lead, self.soon = None, None, 0
        self._wait(TAP_S)
        self.port.up("throw")
        self.seen = self.port.now()
        self.until = max(self.until, self.seen + WATCH_S + RING_S)
        self._note(throw=key, shown=shown, count=have, pace=round(self.pace, 1), off=spot and (round(spot.right, 1), round(spot.up, 1)), signs=self.signs, others=self.knew, lone=self.lone, late=round(self.pressed_at - shot_at, 2), named=round(self.pressed_at - named_at, 2))          # late、named：最后一张、认过名牌的那一张，截下来到按完隔了几秒
        return id, key, have

    def _held(self, key):
        """认字慢的电脑，认完名牌那张画面就旧了：再截一张只看弧和卡，几毫秒。弧没断、卡没换、这中间没挨打，压着的就还是它。
        弧没看清的再看一张，离认过名牌的那一眼最多 OLD_S。按下去照旧要赶在新这一张的时限里。"""
        read_at, hit_at = self.seen, self.hit_at
        while self.port.now() - read_at < OLD_S:
            _, sight = self._glance()
            if sight.arc == "" or sight.card not in (None, key) or self.hit_at != hit_at or self.seen - read_at > OLD_S:
                return False
            if sight.arc and sight.card == key and not self.slow:
                return True
        return False

    def _result(self, id, key, have):
        """这一张怎么样了，记进账里。能回来的是没碰到、没抓住、抓到了旁边那只（返回一句话），可以再来；别的都到此为止。"""
        self._say("投出去了，正在看结果")
        self.last, self.every, self.patience, self.watching = "", .2, WAIT_S, True
        try:
            how, end, why = self._watch(key, have)
        except (_Done, Halted) as stop:             # 看着看着被叫停了、画面停住了、号被退出来了
            how, end, why = "unknown", "left", f"{_full(str(stop))}刚投出去一张，还没看到结果，请你看一眼。"
        except TROUBLE:
            logger.exception("看结果的时候出错")
            how, end, why = "unknown", "left", "软件出了点错，已经停下。刚才投出去一张，没看到结果，请你看一眼。"
        self.every, self.patience, self.watching = 1., FROZEN_S, False
        if self.lead is not None:                   # 说准了没抓住，它就在那边：现在才换过去
            self.home, self.lead = self.lead if how == "escaped" else self.home, None
        if self.perch and how == "escaped" and not end:         # 看结果的那几秒、它挣脱以后，瞄下一张的时间另给，不然第二张刚压住就到时候了
            self.hang_until = max(self.hang_until, self.port.now() + PERCH_S)
        self.bounced = how == "back" or how == "escaped" and self.refunded and not self.broke
        self.pending, self.stirred = how == "unknown", self.stirred or how != "back"
        self.purse.settle(id, *(("caught",) if how == "wrong" else (how,)), **({"wrong": True} if how == "wrong" else {}))
        self._note(result=how, why=why)
        if how == "back":
            self.thrown -= 1
        else:
            self.stock[key] -= not self.refunded    # 退了一张给他的，张数没变；这一张照样算用在它身上
            self.purse.saw(self.stock)
            self.used[key] += 1
            was = self.shown.pop(key, None)         # 用掉一张，下一张的机会会变，重新读
            if self.broke and was is not None:
                self.past[key] = was
            if was is not None and not end:         # 算式偏低：不记着画面写过多少，本来够用的便宜卡会变成「不够」，改拿更好的
                self.hoped[key] = (self._grown(key) or (was, was))[1]
        if end:
            raise _Done(end, why)
        self.last = why
        return why

    def _watch(self, key, have):
        """看结果：(账上怎么记, 结局, 怎么说)，结局是空的可以再来。照真投时的时刻表：不到一秒张数少一；没碰到的，第三秒又加回来（一秒左右就加回来的是碰到了、退一张给他）；
        碰到了，那一只的名牌就没了，第五秒写 STARLINK。已经有的那种接着飘「EXP+」、还留在里面；头一次抓到的，界面收起来，第七秒停在介绍页。
        亲眼看到张数少了才算投出去；没看到就停下来，绝不再投。它的名牌、标记还在，抓到的就是旁边那只。"""
        began, spent, read, won, kept, kept_at = self.port.now(), None, [], None, [], -math.inf
        low, rose, self.refunded = -math.inf, None, False           # low：最后一眼看到还少着一张，是投完几秒；rose：以后头一眼看到它加回来，是投完几秒
        dipped, away, back, self.broke = False, 0, 0, False         # 有一眼看到少了一张；投中以后几眼没看到它；后来又几眼看到它在原来那里
        self.tells.clear()
        self.same = 0
        while (now := self.port.now()) - began < (FAILED_S if self.halt() else WATCH_S):
            frame, sight = self._glance()
            if writing := WORDS_S <= now - began < WORDS_S + SHOWN_S:           # 字只写不到一秒，另一条线程正在认整屏的话，等它认完早没了：这一会儿的画面先留着，过后一张张认
                if self.seen - kept_at > .25:
                    kept, kept_at = [*kept, (frame, self.seen)], self.seen
                if not self.ways.side or now - began < EARLY_S or not sight.arc or self._reading():         # 快做法：准心上又有了弧，识字的又空着，就看是不是它出来了。别的时候只管存：认一眼要零点几秒，写着「抓到了」的那一会儿正好漏掉
                    continue
            count = self._left(frame, sight, key, have)
            read, dipped = [*read, count][-2:] if count is not None else read, dipped or count == have - 1
            if count == have - 1:
                low, rose = self.seen - self.pressed_at, None
            elif count == have and dipped and rose is None:
                rose = self.seen - self.pressed_at
            sure = read[0] if len(read) == 2 and read[0] == read[1] else None
            if sure == have - 1:
                spent = spent or now
            elif sure == have and spent and not won:
                late = low >= BACK_S                # 中间没读到张数、说不准什么时候加回来的，照它的名牌没没了算
                self.refunded = rose < BACK_S or not late and away > 1
                if not self.refunded and (late or self.tells["ours"] > 2) and self._untouched(now - began, kept):
                    if not self.target.special or self.tells["ours"] + self.tells["like"]:
                        return "back", "", "没碰到它，卡退回来了。"
                    self.refunded = True            # 投完一眼都没看到它：可能是碰到了、退了一张。照用掉算，只会少投
                    return "escaped", "", "卡退回来了，没看清碰没碰到它，先按用掉算。"
            elif sure is not None and sure < have:
                return "unknown", "left", f"一下少了 {have - sure} 张卡，不对劲，先停下来，请你看一眼。"
            since = now - began
            if self.target.special and since > TAKEN_S:
                here = self._still(frame, sight) == "ours" and self.alike
                away, back = (0, 0) if here and (away < 2 or since < EARLY_S) else (away + (not here), back + here)         # 要连着两眼没看到它才算没了；没到时候又看到的，是漏认，不是又出来了
                self.left_view = away
                self.soon += here and self.anon > 0 and since < EARLY_S - .2
                if dipped and away > 1:             # 少的那一张只看到一眼，可是它的名牌也没了：是投中了
                    spent = spent or now
                if self.ways.side:
                    self._stay_on(back)
            if since < WORDS_S:
                continue
            if writing and back < 2:
                continue
            shots, kept = [one for one in kept if one[1] - self.pressed_at >= EARLY_S or not self.ways.side] + [(frame, self.seen)] * (not writing), []       # 它又出来了的，也先把存着的认完：也许写过「抓到了」，这是另一只
            told = view.Said()
            for one, at in shots:
                told = view.said(text := self.eyes.text(one))
                if told.kind in ("caught", "fled", "page"):
                    break
            if told.kind == "page":
                return self._named(text, one)
            if told.kind == "fled":
                return self._which("fled", "gone", told.why)
            won = won or ((at if self.ways.side else now) if told.kind == "caught" else None)          # 写着的那一张是什么时候截的，就从什么时候算起
            if self.ways.again and back > 1 and spent and not won and (not (self.others or self.signs) if self.lead is None else self.lone and not writing):          # 没了又回来：没抓住。旁边还有另一只特殊的，照旧等满时候。离开原来那边、只因为没见过别的才认的，等写字的时候过了、存的画面都认完
                self.broke = True
                return "escaped", "", "没抓住，它还在。"
            if sight.inside and (won and (now - won > STAY_S or "EXP" in text) or spent and not won and since > FAILED_S):
                break
        if won:
            return self._which("caught", "caught", "抓到了。")
        if not spent:
            return "unknown", "left", "左键按下去以后，没看到卡的张数变少，不知道投没投出去，账上先按用掉算。先停下来，请你看一眼。"
        return self._missing()

    def _reading(self):
        """另一条线程正在认整屏的字，要等它一秒左右。"""
        busy = getattr(self.port, "reading", None)
        return busy is not None and busy.locked()

    def _stay_on(self, back):
        """快做法：等结果的时候镜头留在它那里，它一挣脱出来就在眼前。只转镜头，不按键；它原来那个方向没偏多少的不动。"""
        off = ((self.home if self.lead is None else self.lead) - self.heading + 180.) % 360. - 180.
        if abs(off) > (2. if back else 6.):
            self._turn(max(-STEP_DEG, min(STEP_DEG, off)), 0.)

    def _untouched(self, since, unread):
        """卡退回来了，它是不是真没被碰到：碰到了的，它的名牌早就没了。一直没看到它的（投的时候跑出了画面），等写字的时候过了、留下来的画面都认完了、什么都没写，才算没碰到。"""
        return not self.target.special or self.tells["ours"] + self.tells["like"] > 0 or since > WORDS_S + SHOWN_S and not unread

    def _still(self, frame, sight):
        """投完以后的一眼：看得到哪一种特殊奇波，记进 tells，返回它；没有是 None。投之前没有的标记也算是它的，标记只有没打起来的才有。"""
        self._drift(frame, sight.arc)
        only = self._only_one(tags := self.eyes.tags(frame))        # 先问它：发现有两只的，要退回去再看各是谁的
        seen = {self._whose(tag): tag for tag in tags if tag.special}
        natural = only is not None and self._whose(only)
        if only is not None:                        # 照老办法分不清的，照旧记在 like 里：真写着抓到了的，还是当附近另有一只。所以 home 先不动，不然下一眼它就成了「在原来那边」
            self.same, self.others, seen = self.same + 1, [], {"ours": only}
            self.tells["like"] += natural != "ours"
            self.lead = None if natural == "ours" else self.heading + self._yaw(only.right, only.up)
        mine = seen.get("ours")
        self.alike = mine is not None and (None in (mine.level, self.level) or abs(mine.level - self.level) <= 3)
        if mine:                                    # 接着投它的话，打起来以后没有名字，要靠它在哪来认
            self.at, self.tagged = (mine.right, mine.up), self.seen
            self.home = self.heading + self._yaw(mine.right, mine.up) if self.lead is None else self.home
            self.anon = 0 if self._who(mine.name) else self.anon + 1
        elif len(self.eyes.marks(frame)) > self.signs:
            seen["ours"] = None
        self._meet([seen["other"]] if "other" in seen else [])
        kind = next((kind for kind in ("ours", "like", "") if kind in seen), None)
        if kind is not None and (only is None or natural == "ours"):
            self.tells[kind] += 1
        return kind

    def _above(self, looks=OVERHEAD[1]):
        """抬头看到的特殊奇波各是哪一种：跟前的大个子名牌高出画面。"""
        return {self._whose(tag, True) for tag, _ in self._overhead(looks)[0] if tag.special}

    def _named(self, text, frame=None):
        """停在介绍页上了，页上写着抓到的是谁。写着别的奇波，或者该是「异色叶冠驼」、只写了「叶冠驼」，抓到的就是旁边那只。
        闪光的名字前面不写，只写着「叶冠驼」：投之前认清过它头上的 SPECIAL 和名字，投完它没了、别的特殊的一眼都没看到，页上又是同一种，抓到的就是它。
        旁边挨着同一种普通的、附近有名牌高出画面的大个子（它还在也看不到），还要看到那一圈亮黄的描边（capture_view.rimmed）才算；都凑不齐的，请用户看一眼。"""
        self.page = True
        name = max((name for name in self.names.values() if name in text), key=len, default="")
        if name and self.target.name and name != self.target.name or name and self.written and self.written not in text or self.tells["ours"] >= 2:
            return "wrong", *(("escaped", OTHER) if self.target.special else ("left", f"抓到的是旁边的{name}，不是要抓的{self.target.name}。"))
        rare = bool(name) and any(f"{word}{name}" in "".join(text.split()) for word in ("异色", "星彩"))         # 页上自己写着是特殊的
        shiny = self._kinds() == ("闪光",)          # 认清了要抓的是闪光，页上却写着「异色」：抓到的多半是旁边另一只，不能说抓到了
        if self.target.special and not (name and (self.written or (not shiny if rare else self._surely_it(name, frame)))):
            return "unknown", "left", f"抓到了一只{name or '奇波'}，是头一次抓到的，可是没看清是不是特殊的那只。先停下，请到奇波小屋里看一眼。"
        if self.tells["ours"] + self.tells["like"] + self.tells[""]:            # 页上写明抓的是它，刚才看到的那只就一定是别的
            self.others.append([self.home, "", None, self.seen, False])
        return "caught", "caught", "抓到了，是头一次抓到的奇波。"

    def _surely_it(self, name, frame):
        """介绍页上没写「异色」「星彩」：抓到的是不是那只闪光的。"""
        clean = not (self.tells.total() or self.others or self.signs) and self.left_view > 2
        if not (clean and name == self.target.name and self.kinds[self.target.code] > 1):
            return False
        if self.pressed_at - self.twin > TWIN_S and not self._high_ones():
            return True
        look = getattr(self.eyes, "rimmed", None)
        for _ in range(4):                          # 页刚打开的时候，身上那一圈还没画出来
            if look is not None and frame is not None and look(frame):
                return True
            try:
                frame = self._glance()[0]
            except (_Done, Halted):                 # 叫停了、画面停住了：照没看清说，不能把抓到的这一只弄丢
                return False
        return False

    def _which(self, how, end, why):
        """有一只被抓走了、跑掉了，是不是它：画面上只写「星结成功」「它跑了」，不写是谁。它还在，那就是挡了卡的旁边那只。"""
        if not self.target.special:
            return how, end, why
        if self.tells["ours"] == 1:                 # 只有一眼看到，再看清楚
            for _ in range(3):
                self._still(*self._glance())
        up = self._above() if self.tells["ours"] < 2 else {"ours"}
        late = "ours" in up and self.anon > 0 and self.ways.again and self.pressed_at - self.company > KEEP_S            # 投的时候它旁边什么都没有，卡只会落在它身上：眼前这只没写名字的是后来走过来的
        self.many = self.many or late
        if "ours" in up and not late:                            # 写着名字的才接着投。没写名字的说不准：也许就是抓到了，这时候走过来的是另一只，还不在清单上
            end, more = ("escaped", UNNAMED) if self.anon else ("", "")
            return ("wrong", end, OTHER + more) if how == "caught" else ("escaped", end, "跑掉的是挨着它的那只，特殊的还在那里。" + more)
        seen = late or self.tells["ours"] or self.tells["like"] or self.tells[""] > bool(self.others) or up & {"like", ""}
        doubt = "附近还有一只特殊奇波" if seen else self._another()              # 投中的那只，名牌早没了：后来哪怕只看到过一眼，也不能说就是它
        if doubt:
            return "unknown", "left", (f"抓到了一只，可是{doubt}，分不清抓到的是哪只。先停下，请到奇波小屋里看一眼。" if how == "caught" else
                                       f"画面写着它跑了，可是{doubt}，分不清跑的是哪只。先停下，请你看一眼。")
        self.alone = self.thrown == 1 and not self.signs            # 投之前画面上就有带米数的标记：附近还有一只，它要是跟着打起来了，标记、名牌都看不到
        return how, end, why

    def _another(self):
        """写着抓到了，再转一圈看看：冒出一块没见过的 SPECIAL、多出一个标记，就分不清抓走的是不是它，外面也不能接着打。返回分不清的缘故；空的是真转完了，没有。
        明明是别的种类的只记下来；投之前就见过的那几只，镜头绕着人转了一圈，近的方向会偏出去四五十度，等级对得上就算，可是一只只许认领一块名牌。
        大个子贴在人旁边、背后，平着看不到它的名牌：不管抓的是哪种，都抬着头再转一圈。画面一花，推的那几下会被挡掉，所以照真推出去的度数数，抬没抬起来也要核对。
        说「没有」外面就接着在这里打，所以每一边都要两眼看清了没有才算，名牌常有一眼认不出来。"""
        before = self.others[:self.knew]            # 投完以后才记下的，也许就是它自己

        def fresh(tags):
            known, found = [*before], False
            for tag in tags:
                code, way = self._who(tag.name), self.heading + self._yaw(tag.right, tag.up)
                same = min((one for one in known if _apart(way, one[0]) < 60. and (one[1] or code) == (code or one[1]) and (tag.level or one[2]) == (one[2] or tag.level)),
                           key=lambda one: _apart(way, one[0]), default=None)
                if same:
                    known.remove(same)
                found = found or not same and not self._foreign(code)
            return found
        for aim in (self.tilt, max(RISE[0], self.tilt + RISE[0])):          # 附近没有大个子也要两圈：快做法不放平镜头，这时候常常低着头，只转平的那一圈会漏掉旁边另一只特殊的
            for _ in range(6):
                if self.tilt >= aim - 5.:
                    break
                self._turn(0., aim - self.tilt, .15)
                self._drift(*self._shown())
            else:
                return "没能抬头看看旁边"
            began = self.heading
            for _ in range(12):
                self._turn(STEP_DEG, 0.)
                clean = again = 0
                while clean < 2:
                    frame, arc = self._shown()
                    self._drift(frame, arc)
                    tags = [tag for tag in self.eyes.tags(frame) if tag.special]
                    plate = fresh(tags)
                    if not plate and len(self.eyes.marks(frame)) <= self.signs:
                        self._meet(tags)
                        clean += 1
                    elif again or plate and not before:         # 早就见过别的：等级、方向可能对错了，标记也会看错，看到两眼才算。没见过的，名牌一眼就够
                        return "附近还有一只特殊奇波"
                    else:
                        again += 1
                if self.heading - began > 7 * STEP_DEG - 10.:
                    break
            else:
                return "没能转完一圈看看旁边"
        return ""

    def _shown(self):
        """(下一张画面, 准心外的弧)。"""
        frame, sight = self._glance()
        return frame, sight.arc

    def _missing(self):
        """卡用掉了，没看到写着什么。它还在就是没抓住：先看眼前，再抬头看、转一圈。找了一圈都没有，多半是抓到了，可是没亲眼看清，交给用户。"""
        tells = self.tells
        stop = self.halt()                          # 叫停了的：不再转着找，眼前再看两眼就算
        for n in range(2 if stop else 10 if self.target.special else 4):
            if tells["ours"] + tells["like"] + tells[""] >= 2:
                break
            frame, sight = self._glance()
            if not self.target.special:             # 普通的惹过以后没有名字：原来那个方向上，等级一样的才算
                self._drift(frame, sight.arc)
                tells["ours"] += any(not tag.special and tag.level == self.level and self._who(tag.name) in ("", self.target.code) and _apart(self.heading + self._yaw(tag.right, tag.up), self.home) < 15.
                                     for tag in self.eyes.tags(frame))
            elif self._still(frame, sight) is None and not stop:
                if n == 0 and "ours" in self._above():
                    tells["ours"] += 2
                else:
                    self._turn(STEP_DEG, 0.)
        if tells["ours"] >= 2 and self.soon > 1 and self.ways.again:           # 它早早就在那里，投中的那时候还在卡里：是另一只，或者卡让旁边的挡了
            self.many = True
            return "escaped", "escaped", "卡用掉了，没看清抓没抓到，眼前这只不一定是它。" + UNNAMED
        if tells["ours"] >= 2:
            return "escaped", "", "没抓住，它还在。"
        if self.lone and self.same >= 2 and not stop:
            self.broke = True
            return "escaped", "", "没抓住，它还在。"
        if stop:
            return "unknown", "left", f"{stop}刚投出去一张，还没看到结果，请你看一眼。"
        if tells["ours"] + tells["like"] >= 2:      # 也可能是刚才没留意到的另一只，也许还不在清单上：等它的名字出来再投
            return "escaped", "escaped", "没抓住，它跑开了几步。" + UNNAMED
        if tells[""]:
            return "unknown", "left", "卡用掉了，没看清抓没抓到：附近还有一只特殊奇波，打起来以后头上不写名字，看不出是不是它。请你看一眼。"
        return "unknown", "left", "卡用掉了，没看清抓没抓到，请到奇波小屋里看一眼。"

    def _left(self, frame, sight, key, have):
        """这种卡现在剩几张。最后一张用掉以后，那一格会整个没了。"""
        if not sight.inside or not sight.slots:
            return None
        if n := sight.where(key):
            return self.eyes.count(frame, sight, n)
        return 0 if have == 1 and None not in [slot.key for slot in sight.slots] else None


# ---- 谁来叫 ----

class _Page:
    """记进群落循环那一趟的记录：时刻换成那一趟的。"""

    def __init__(self, record):
        self.record, self.began = record, record.t()

    def row(self, t=0., **fields):
        self.record.row(t=round(self.began + t, 2), **fields)

    def picture(self, frame, t):
        self.record.picture(frame, self.began + t)


def ready(hands, cards):
    """先问清楚能不能动手，这时候一个键都不按：返回 (快手, 卡面图样)，不行就抛 Refused、Halted，写着为什么。hands 是作业的手（AIControlTask._Hands）。"""
    bank = view.templates(capture_plan.faces())
    if bank is None:
        raise Refused("本机没有星结卡的图样，分不清哪张是幻彩卡，没有投。")
    return hands.quick(table=KEYS, screen=gate(lambda frame: view.look(frame, bank), cards, dodge=WAYS.dodge), tilt=True), bank


def start(quick, bank, purse, target, **more):
    """拿起快手，抓眼前这一只。步行、骑着坐骑都行，自己的奇波要收好：它在外面会自己接着打。头一次抓到的介绍页也替用户关掉。"""
    from src.kibo.species_index import SPECIES
    with quick as port:
        end = catch(port, purse, target, Eyes(port, bank), names={code: row[0] for code, row in SPECIES.items()}, facts=capture_plan.load(), **more)
    if not end.page:
        return end
    where = shut(quick.hands)
    if where == "world":
        return replace(end, page=False, back=True, why=end.why + "它的介绍页已经替你关掉了。")
    return replace(end, page=where == "page", stuck="画面停在它的介绍页上，没能替你关掉：请点一下左边空白的地方，别碰底下的「一键放生」。" if where == "page" else
                   "它的介绍页关没关掉没看清。还停在那一页上，就点一下左边空白的地方，别碰底下的「一键放生」；看到「退出星结」，就按一下 G，在那里别点左键。")


def shut(hands):
    """关掉头一次抓到的介绍页，退回大世界。返回最后停在哪：world 大世界，page 还停在这一页上，空的是说不准，多半在星结界面里。
    点空白也是左键：页面要是刚好关了，露出来的可能是星结界面，那一下就投出一张没记账的卡。所以点之前最后再认一眼，还是这一页才点，还带时限；
    点出去过的，要隔三秒、又看清还停在这一页，才点第二下。只点左边的空白：底下那排按钮里有「一键放生」。"""
    where, clicks, pressed, good = "page", [], -math.inf, []   # 认出了介绍页才来的。good：点之前最后那一眼认没认准

    def still(frame):
        good.append(view.page(frame, hands.read))
        return good[-1]
    try:
        for _ in range(16):
            look = hands.look()
            text = "".join(word.text for word in look.words) if look else ""
            closing = bool(clicks) and hands.now() - clicks[-1] < AGAIN_S   # 刚点过，它也许正要关：先别说还停在这一页上
            if view.said(text).kind == "page":
                where = "" if closing else "page"
                if "空白" in text and not closing:
                    if len(clicks) == 2:
                        break
                    good.clear()
                    try:
                        sent = hands.spot(*BLANK, "介绍页的空白处", still)
                    except Halted:                  # 页上的小图标偶尔认成「￥」，付费那道关就不让点：换一眼再问它。最后那一眼认准以后才出的错，都当点过了
                        logger.info("介绍页上那一下出了岔子", exc_info=True)
                        sent = bool(good and good[-1])
                    good.clear()
                    if sent:
                        clicks.append(hands.now())
                        where = ""
                hands.sleep(.8)
            elif "退出星结" in text:
                where = ""
                if hands.now() - pressed >= AGAIN_S:            # 按了还没反应过来就又按一下，会又进去
                    pressed = hands.now()
                    hands.key("g")
                hands.sleep(1.)
            elif "星结奇波" in text or "动作表情" in text:
                return "world"
            else:                                   # 正在切换，或者没有新画面。他自己关掉了的，也不能再说停在那一页上
                where = "" if look else where
                hands.sleep(.6)
    except Exception:                               # 任务停了、识字出错，也在这里收住：往外抛的话，抓得怎么样、用掉几张就跟着丢了。外面自己会看任务停了没有
        logger.info("关介绍页的时候停下了", exc_info=True)
        where = "" if good and good[-1] else where  # 最后那一眼认准了才出的错：那一下多半已经点出去了
    return where


def no_tall_ones(region, at):
    """资料里这附近登记的奇波，名牌都不会高出画面。at 是世界米。没有资料、不知道人在哪的，是假：照旧抬头看。"""
    from src.kibo import hunt_plan
    try:
        book, known = at and hunt_plan.load(region), capture_plan.load().bodies
        return bool(book and known) and not any(known[code][0] > HIGH_M for spot in book.spots if math.dist((spot.x, spot.z), at) <= ABOUT_M for code, _ in spot.members if code in known)
    except TROUBLE:
        logger.warning("附近有哪几种奇波没查出来", exc_info=True)
        return False


def for_hunt(hunt, purse, kind, place):
    """群落循环的 throw：人已经走回它旁边了，把它从认准抓到底。hunt 是 hunt_hands.HuntPort，place 是它在哪（世界米）。"""
    hunt._put_down()                                # 打架的那只快手先收起来，两只不能一起按
    region, mine = hunt.plan.region, hunt.loop.run["special"]
    near = min(hunt.plan.spots, key=lambda spot: math.dist(spot.where, place))          # 它在哪一群旁边，那一群有哪几种
    if not mine.get("target"):                      # 同一只前后几回要是同一个编号：它身上用过几张是照这个数的。流程会把它和进度一起存盘
        far, id = min(((math.dist((mark["x"], mark["z"]), place), mark["id"]) for mark in hunt._today()), default=(math.inf, ""))
        mine["target"] = str(id) if far <= 15. else f"{region}:{20 * round(place[0] / 20)}:{20 * round(place[1] / 20)}"
    try:
        quick, bank = ready(hunt.hands, purse.offer.listed)
        return start(quick, bank, purse, Target(mine["target"], special=kind or "特殊"), plus=Plus(region, hunt.loop.tier or 0),
                     around=[code for code, _ in near.members], low=no_tall_ones(region, place), diary=_Page(hunt.record), halt=lambda: "你叫停了。" if hunt.loop.held else "")
    except Refused as refusal:
        return Outcome("left", str(refusal))
    finally:
        try:
            hunt.task.info_set("正在做", "")        # 快手写着「正在瞄准」，收起来就不是了
        except Exception:                           # 卡片上一行字没写成，不能把抓到没有、用了几张弄丢
            logger.warning("卡片上「正在做」没擦掉", exc_info=True)


def for_route(hands, purse, mark, place, region, *, around=(), diary=None, halt=lambda: "", roam=ROAM_M, tier=0, **more):
    """跑图路上碰到的那一只：人已经落在它十来米外，自己的奇波也收好了，把它从认准抓到底。hands 是 hunt_hands.RouteHands，mark 是它那条标记的编号
    （身上用过几张照这个数），tier 是这张图现在第几档（不知道是 0），place 是它在哪（世界米），around 是这附近有哪几种，roam、more 里的见 catch()。拿不起快手的照旧抛 Halted，那时一个键都没按过。"""
    try:
        quick, bank = ready(hands, purse.offer.listed)
        return start(quick, bank, purse, Target(mark, special="特殊"), plus=Plus(region, tier), around=around, low=no_tall_ones(region, place), diary=diary, halt=halt, roam=roam, **more)
    except Refused as refusal:
        return Outcome("left", str(refusal))
    finally:
        hands.task.info_set("正在做", "")            # 快手写着「正在瞄准」，收起来就不是了


def _put_away(hands, look):
    """自己的奇波没收好就按 Z 收回来：它在外面会自己接着打，特殊的那只会被它打死。看清「召出奇波」才算收好。
    别的提示都在、就是没有这一行，连着三眼都这样，那是没带奇波；看到过「唤回」的就是带着，不能这么算。"""
    from src.kibo.channel import work
    without, out = 0, False
    for more in reversed(range(5)):
        hint = "".join(word.text for word in look.words if word.x > .7) if look else ""
        out = out or "唤回" in hint
        without = without + 1 if sum(word in hint for word in ("星结奇波", "动作表情", "轮盘")) >= 2 else 0
        if "召出" in hint or without == 3 and not out:
            return
        if more:                                    # 最后一眼只看，不再按
            if "唤回" in hint:
                hands.key("z", .08)
            hands.sleep(1.)
            look = hands.look()
    raise work.Halted("自己的奇波收不回来，或者看不清收好了没有。它在外面会自己去打，没有开始。请自己收好，再点一次。")


def _low_here():
    from src.kibo.channel.state import Atlas
    from src.kibo.map_service import MapService
    service = MapService.running()
    here = service and service.state()
    return bool(here and here.fix) and no_tall_ones(here.region, Atlas.world(here.region, here.x, here.y))


def _tell_mark(end):
    """作业抓到、跑掉的那一只，它的标记上也写明，「发现」里就看得到。身边还在的只有一条标记才写，分不清是哪一条的不猜。"""
    from src.kibo.kibo_marks import MERGE_M, is_over
    from src.kibo.map_service import MapService
    try:
        service = MapService.running()
        here = service and service.state()
        if not (here and here.fix and here.m_per_px):
            return
        near = [mark["id"] for mark in service.kibo_marks.marks(here.region)
                if not is_over(mark) and math.dist((mark["x"], mark["y"]), (here.x, here.y)) * here.m_per_px <= MERGE_M]
        if len(near) == 1:
            service.kibo_marks.note_catch(near[0], end.how, end.why)
    except TROUBLE:
        logger.warning("这一只怎么样了，没记到标记上", exc_info=True)


def errand(hands, ticket="", kibo="", special="", away=False):
    """作业「用星结卡抓眼前这一只」，第一次实机从这里试。ticket 是界面上点了头拿到的凭证，kibo 是只许抓哪种（名字），special 填了就按特殊奇波认。
    away 是用户说自己的奇波已经收好了：停在空中的时候画面上不写它收没收好，不说就不开始。"""
    from src.kibo.channel import work
    from src.kibo.species_index import SPECIES
    codes = tuple(code for code, row in SPECIES.items() if row[0] == kibo)
    if kibo and not codes:
        return work.Report(False, f"不认识「{kibo}」这种奇波，没有开始。")
    route = hands.task.executor.get_task_by_class_name("KiboRouteTask")
    try:                                            # 凭证只能用一次：都问清楚了、人也站好了，才拿它换卡包
        quick, bank = ready(hands, capture_plan.peek(ticket).listed)
        look = work.twice(hands, hands.look, work.riding, work.riding)
        work.clear_of_bosses(hands, look)
        riding = look is not None and work.riding(look) == "空中"
        if riding and not away:
            raise work.Halted("人在空中，看不出自己的奇波收好了没有。它会跟着飞，到时候自己冲上去打，特殊的会被它打死，所以没有开始。请先落到地上，按 Z 把它收回来，再骑上去、勾上「我的奇波已经收好了」，再点一次。")
        if not riding:                              # 骑着坐骑站在地上的先下来：骑着的时候也不写它收没收好，步行一样能投
            _put_away(hands, work.on_foot(hands))
        purse = capture_plan.Purse(ticket, lambda: capture_plan.rules(route.config))
    except Refused as refusal:
        return work.Report(False, str(refusal))
    diary = play.Diary(work.USER / "captures")
    try:
        end = start(quick, bank, purse, Target(f"errand:{diary.folder and diary.folder.name}", special=special), codes=codes, diary=diary, riding=riding, low=_low_here())
    finally:
        diary.close()
    if special and end.how in ("caught", "gone"):
        _tell_mark(end)
    loose = end.thrown and special and end.how not in ("caught", "gone")
    return work.Report(end.how == "caught", end.why + (f"这一回用掉 {end.thrown} 张卡。" if end.thrown else "") + end.stuck +
                       ("它要是还在附近，今天先别在这里反复打奇波：打起来以后它头上没有标记，软件不一定认得出，可能把它打死。" if loose else ""),
                       {"how": end.how, "thrown": end.thrown, "folder": str(diary.folder or "")})
