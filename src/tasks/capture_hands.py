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
import re
import time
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
VEIL_S, DULL_S = 5., .6                     # 刚认清过它、准心压着它，名牌让翅膀、飘带、成功率盖住了：弧一直绿着，这么久以内还当是它；弧的颜色连着这么久说不准的，当断过了
SIGHTED, SURE_DEG = 8., 12.                 # 头顶的标记这么久以内在画面上看清过、离正中不到这么多度，才拿来算它在哪
LONE_DEG, LONE_DPS = 60., 30.               # 投之前只见过它这一只特殊的：挣脱出来以后头上没有名字、等级一样，离它该在的方向这么多度以内就还是它；好一阵没看到的，每秒再放宽这么多度
TWIN_S = 8.                                 # 投之前这么久以内，它旁边看到过同一种普通的：介绍页上写着这个名字，也可能是那只
EDGE_DEG, SHOW_DEG, FAINTS, BARE = 15., 8., 30, 8     # 名牌在准心下面这么多度以外，就是贴在画面底边：软件认字只看到画面 870 行，写名字的那一行在这条线外面；把它挪到准心下面这么多度来看；看了这么多眼还读不出名字就算了；名牌好好地在画面里、等级也认得出，这么多眼都没有名字，就是它头上没写
UNDER_M, GIVE_M = 6., 12.                   # 自己点「抓眼前这一只」、悬着的：小地图上它的图标离人不到这么远，就是在它正上方；先往旁边挪开这么远再找
RESTANDS, ADVICE = 2, "请停到离它十来米、只比它高几米的地方，再来一次。"      # 自己点的，站位不对换几回
STRAY = .75                                 # 离首领的圈还有几米，最多用掉这么多成：星结界面里走多快是估的
DUCK, DUCKS, DUCKED_S, DUCK_M = .8, 2, .5, 6.           # 快做法 dodge：血不到这么多、又挨了一下，退出来闪一下，要比下面的 WEAK 高；一只最多几回；闪完等这么久再进去；一下最多闪出去几米（没量过，往多里算）
EARLY_S, WEAK = 4., .6                      # 快做法：投中了没抓住的，最早这时候又冒出来（真投 4.1 到 5.3 秒）；血不到这么多还在挨打，才先脱战：投完看结果的七八秒不管血，退出来还要跑，所以留多一点
COMPANY_DEG = 35.                           # 快做法：它左右这么近还有别的奇波，就可能走过来挡着，照旧连着三眼
NEARLY_DEG = 4.                             # 快做法：名牌比算出来的高低差这么多度以内，都算压着它
STEADY_S, AIMED_S, ROUGH_S = .3, 1., 2.     # 快做法：准心刚压上时数字先低后高地滚，隔这么久还是它才信；瞄好到记完账这么久以内的，只再要一眼；仰着几度不知道、旁边又一直像是挨着，过这么久才去放平
# 十米以外照标记投（Ways.far，2026-12-30 实机：18 米压准十几秒、写着 100%，等名牌等到它走开）
REACH_M = 19.                               # 标记写着这么近就够得着：游戏二十米以内都让投，标记上的数是舍入过的
HEAD_M, RISE_M = (1.4, .8, 2.4, 4.), (.2, 4.6)  # 标记比身子正中高几米：不知道是哪种的一个个试；压住的时候，标记在准心上面这么多米以内的才是它的
OFF_DEG, NUDGES = 1., 4                     # 离算出来的身子正中差不到这么多度就算正；最多挪这么几下
HIDDEN = 12                                 # 压住以后，它自己的标记也常被那几个大字盖住：弧没断的，连着这么多眼以内都当还压着它；再多就低下头、走近了看名牌
ASIDE_S, ASIDE_DEG = .5, 12.                # 挡在前面的那只，准心一压下去名牌就不见了：过这么久把准心挪开这么多度看一眼，再压回来
CLOSE_DEG = 20.                             # 压着的时候旁边那只不见了：最后一眼离准心这么近的，才当它走到准心前面去了
FAR_ODDS = .7                               # 成功率不到这么多的，走近了再投：十米以外没抓住，它头上什么都不写，剩下的几张就用不上了
CLOSER, CLOSER_M = 12, 5.                   # 照标记投的没看清结果：往前挪到离它这么近（名牌十米以内才有），最多这么几步，看它是不是挣脱了还在那里
CLEANS, MUDDLE_S, LOOKS_DEG = 2, 4., 22.     # 压住以后，成功率的大字会盖住挡在前面那只的名牌：压上去以前，要有这么多眼看清它旁边没有名牌（它离正中不到后面这么多度才看得全）；压着却说不准旁边有没有的，过这么久就走近了看名字
AFAR_DOWN, AFAR_OVER_M = 60., 14.           # 悬着的：照标记投用不着走近，看下去比这还陡、比它高出这么多的才换站位（十二米外高十四米，斜着正好十九米）
FLY_S = 1.2                                 # 卡飞得远，投中的那只名牌、标记晚这么久才没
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
PACE_MOST, FLIGHT_S = 12., .65                 # 身子宽、离得近的，走得快一点卡照样碰得到：从正中到边上那几度除以卡飞多久（真投里它的名牌按下去 0.6 秒就没了），最快也只到前面那个数。2027-01-01 实机：五到九米外慢慢走着的大鹿，一秒就是八到十三度，照 5 度算一分多钟一张没投
HALF_DEG = 6., 3.                           # 抬头那几眼里只认出半截的名牌，左右差不到、高低多出不到这么多度，才当是它自己
OTHER_S = 5.                                # 飞空过一张，下一张要压到身子正中的另一边；这么久都压不到的，照能压住的地方投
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
SAME_M = 30.                                # 挂机单子上认不出是哪条标记的，离上回这么近就当还是那一只：追着它最远跑 ROAM_M，编号记的是格子正中
SLOW_S = 1.                                 # 走近以后名牌看得见这么久才又走远的，是走得慢的，追得上；成群走开的每秒三米，追不上，等它们转回来
FAR_WALK_M, STEEP_DEG, IDLE_S = 25., 20., 4.        # 标记写着比这还远的不走，请用户先走到二十米以内；比水平线高出、低出这么多度的，在崖上崖下，也不走；走了没走近，站住等它这么久再走
LOOKS_AT, LOOKS_DOWN, PEEK_DOWN = (-8., 10., -28.), (-14., -50.), -50.        # 找它的时候一圈平着看、一圈抬头看、一圈低头看；悬着的时候它总在下面，不抬头看，低头那一圈看到脚跟前；转圈以前先这么低地看一眼，它多半就在脚底下
TAKEN_S, WORDS_S, SHOWN_S, STAY_S, FAILED_S = 2.2, 3.5, 2.3, 2., 9.     # 投中的那只，过这么久名牌早没了；投完过 WORDS_S 才会有字，再过 SHOWN_S 早写完了；写了 STARLINK 再过这么久还在里面，就没有介绍页；一直没写，过这么久算没抓住（没抓住的还没见过）
BLANK, AGAIN_S = (.12, .60), 3.             # 介绍页左边的空白。底下那排按钮里有「一键放生」，离它远远的；点过、按过一下以后，至少隔这么久才许再来一下
OTHER = "抓到了一只，可是特殊的还在那里：抓到的是挨着它的那只。"
NO_NAME = "它头上只写 SPECIAL 和等级，走近看了好一阵，一直没写名字：有的奇波一见人就要打，头上不写名字，认不准是哪一种，没有投。请先离远一点，等它头上写出名字，再来一次；或者自己动手抓。"
PROBABLY = "卡少了一张，它也不见了，多半是抓到了，也可能是跑掉了"
NOT_ON = "瞄了一阵都没压住它，没有投。"
UNNAMED = "打起来以后头上不写名字，怕认错，先脱战，等名字出来再抓。"
# 下面这些是猜的，第一次实机照记录改
ENTER_S, PAGE_S, AIM_S, LAST_S = 2., 1.5, 70., 6.                       # 进去、等一页卡停稳、瞄准、记完账等最后那几眼，各最多等多久
WATCH_S, WAIT_S, SAID_S = 12., 5., .8       # 投完最多看多久；这时候一个键都不按，画面停这么久也等；压着它却没有弧，隔多久看一次牌子
RING_S = 40.                                # 看到结果以后，抬头看、平着转一圈、抬着头再转一圈，最多多久
CHECK_S, FRESH_S = 4., 2.5                  # 跟前有过大个子挡着的，抬头看清它走开了，这么久以内不用再抬；要按下去的时候，过了后面这么久就再抬头看一次
WALK_S, WALK_M, STRIDE_S = 12., 4.5, (1., .3)       # 一共最多走多久；每秒大约走几米；步行、骑着坐骑一次最多走多久。准数不知道，坐骑一秒能出去十几米，所以每次只走一点就再看
STALL_S, STOOD_S, SCENE_S = .5, 8., 8.      # 看结果的时候，等下一张画面等了这么久，是游戏自己卡住了，不算投完以后的时间；一张卡一共最多不算这么久，画面一直半秒多才来一张的，不然永远等不到头；到时候了还在放过场（不在星结界面、也不在大世界），最多再等这么久，看介绍页
STILL_S = 30.                               # 投出去以后一直没有新画面，一张卡一共最多等这么久：放过场、打开介绍页的时候游戏自己会停（2027-01-01 实机六秒多），停着不动的一页也要十来秒才有一张新的（channel/navigate.py 的 STALE_S）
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
    far: bool = False           # 十米以外名牌还没写出来，照特殊的头顶那个标记认它，二十米以内压住了就投。跑图路上去抓的开着（route_catch.WAYS）


SLOW = Ways(*[False] * 7)       # 1.2.3 那一套，加上几处改错（capture.md「快做法」开头列着）
WAYS = SLOW                     # 现在用哪一套。反复打奇波、只抓眼前这一只普通的都照它，一发版就用在玩家的特殊奇波上：实机单子 1 到 5 过了再改成 Ways()
MANUAL = Ways()                 # 自己点「抓眼前这一只」、抓特殊的：跑图路上那一套（route_catch.WAYS，实机抓到过）里去掉十米外照标记投（far）。那样投的时候名字还没看清，自己点的照旧要看清名字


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
    unseen: bool = False        # 十米以外投中，后来一眼都没再看到它：抓到了，或者挣脱了、还没消气（那么远头上什么都不写）。外面等一会儿再去看它的标记还在不在
    timid: bool = False         # 照标记压住了、把握不大，走近再投却没投成：外面再来一回的话不再走近，见 catch() 的 bold
    rough: bool = False         # below 是照名牌估的（当它斜着离 NAMED_M），那一眼标记上没有米数
    reached: bool = False       # 看见过它的名牌，或者照标记压住过它：没抓成也不是没走到跟前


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


def catch(port, purse, target, eyes, *, names, codes=(), facts=None, plus=Plus(), diary=None, halt=lambda: "", riding=False, around=(), low=False, roam=ROAM_M, ways=None, facing=None, perch=False, expect=None, glide=None, paired=False, bold=False, more=0., solo=False, rise=None):
    """把眼前这一只抓到底，退回大世界才回来。port 是换过键表和把关的快手，purse 是拿凭证换来的卡包。
    names 是所有奇波 {编号: 名字}，codes 是只许抓哪几种，空的照清单上写的，清单也没写就是不挑。around 是知道这附近有哪几种，不知道就不填。
    halt() 说该停了、为什么：快手还能按键，所以收尾照样退出星结界面。riding 是正骑着坐骑。low 是资料说这附近没有名牌高出画面的大个子（no_tall_ones）。
    roam 是最多离开现在站的地方几米：旁边有首领的，外面量好了给，这里面没有小地图，走到哪了看不见。ways 是用哪一套做法，不给就照 WAYS。
    facing 是照地图算，它在镜头右边几度：一进来看不见它，就先往那边转，不从头一格一格找。
    perch 是骑着停在它旁边半空试一回（Ways.ride）：瞄不上、弹回来一张，就回 escaped，外面换个方向，或者落下去再投。
    expect 是资料说那里住着哪几种、几级：(编号, 等级)。名牌还没认出来的时候先照它挑卡，不从最便宜的瞄起；认出来了就照认出来的。
    glide 是悬着往前、往后挪以前问的：glide(往哪边，从进来时的镜头方向往右几度, 离进来的地方往右往前挪了几米, 想挪几米, 高低可能差几米) → 挪得了几米，看不出来是 None。不给就不退，往前也不问。
    paired 是外面知道旁边还有另一只特殊的（上一回看到过、小地图上另有一条标记）：挣脱出来没了名字的，不能就当是它。
    bold 是上一回因为把握不大走近过、没投成（Outcome.timid）：这一回从远处投。
    more 是 roam 用完了还能再多走几米：外面量过，走这么远也进不了首领的地盘。标记上的米数一直在变小才用，只用一回；不知道就别给。
    solo 是用户自己点「抓眼前这一只」的：外面没有落地再投那一套，所以骑着也照站着的时限瞄，弹回来一张接着投；太远的也交给外面挪近。
    rise(往哪边，从进来时的镜头方向往右几度, 离进来的地方往右往前挪了几米, 平着离人几米, 比人低几米)：量清它低几米的时候告诉外面，外面照它算人有多高。"""
    return _Round(port, purse, target, eyes, names, codes, facts, plus, diary, halt, riding, around, low, roam, ways or WAYS, facing, perch, expect, glide, paired, bold, more, solo, rise).run()


class _Round:
    def __init__(self, port, purse, target, eyes, names, codes, facts, plus, diary, halt=lambda: "", riding=False, around=(), low=False, roam=ROAM_M, ways=SLOW, facing=None, perch=False, expect=None, glide=None, paired=False, bold=False, more=0., solo=False, rise=None):
        self.more, self.solo, self.rise = more, solo, rise
        self.faint = self.bare_looks = 0            # 看到它的 SPECIAL、名字却读不出来，一共几眼；其中该看得清、还是没有名字的几眼
        self.sunk = None                            # 最后看清它的那一眼，它比水平线低几度；仰着几度是猜的不算
        self.glide, self.stands, self.base = glide if perch else None, 0, (0., 0.)         # 见 catch()；退过几次；现在这个站位离进来的地方几米
        self.sway, self.held_s, self.peeked = 0., 0., False         # 平着挪过，高低可能差了几米；刚才那一下按了多久；转圈以前低头看过脚底下没有
        self.hang_until = port.now() + (LIMIT_S if solo else HANG_S)            # 悬到什么时候为止
        self.under, self.steep = None, None         # 上次看清它是什么样（Below）；从什么时候起一直太陡、又压不住
        self.deep = None                            # 上次照标记上的米数量清它低几米的那一眼（Below）
        self.booked = self.restand = False          # 账已经记了，正要投：这时候不挪；见 Outcome
        self.spent = 0.                             # 退着、重新找的那几秒，瞄准不算它的
        self.expect, self.sighted = expect, None    # 见 catch()；最后看清的标记 (什么时候, 从开头算起在右边几度, 几米)
        self.near = tuple(expect[0]) if expect else ()              # 资料说那里住着哪几种。expect 读到成功率以后就不信了，这个留着
        self.cleans, self.muddled, self.shy = 0, None, False        # 照标记认它：连着几眼看清它旁边没有名牌；从什么时候起压着它、却说不准旁边有没有；说不准太久，这一回改走近了看名字
        self.hidden, self.homed = 0, None           # 照标记认它：弧亮着、标记连着几眼被字盖住了；最后看清它的那一眼 (什么时候, 从开头算起在右边几度)
        self.beside = -math.inf                     # 照标记认它的时候，上次看到它旁边有名牌是什么时候
        self.afar, self.tried, self.nudged, self.flew, self.leant, self.lobbed = False, 0, 0, False, 0., 0.          # 上一眼是照十米外的标记认它的（Ways.far）；对着标记却没有弧，试过几个高低；有了弧以后往正中挪过几下；刚投的那张是这样投的
        self.twin, self.left_view = -math.inf, 0    # 上次看到旁边有同一种普通的，是什么时候；投中以后连着几眼没看到它
        self.whys = Counter()                       # 上一张以后，各样缘故一共耽误了几秒：到了总时限，照耽误得最久的说
        self.middle, self.room = 0., 0.            # 名牌该在准心上面几度，准心才在它身子正中；从正中到边上有几度
        self.aimed_at, self.miss = 0., None         # 按下去的那一刻，准心比身子正中低几度（高了是负的）；上一张这样投、飞空了：(低几度, 从什么时候起换一边)
        self.perch, self.bounced = perch, False     # 骑着先试一回；刚投的那张没碰到、弹回来了
        self.ways, self.facing = ways, facing if ways.quick else None
        self.port, self.purse, self.target, self.eyes, self.diary, self.halt = port, purse, target, eyes, diary, halt
        self.names, self.facts, self.plus = names, facts, plus
        listed = set(purse.offer.codes if purse else ())
        self.picky, self.on_list = set(codes) or listed, bool(listed)       # 只许抓这几种；空的是不挑。on_list：是他点过头的清单上挑的，不是这一回单抓一种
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
        self.frame, self.marked_at = None, -math.inf        # 这一眼的画面；哪一眼认过标记
        self.asided, self.shoved, self.aside = -math.inf, 0, 1.               # 几时为了看清旁边挪开过、连着挪了几回；名牌看得见的时候往哪边挪
        self.asked = self.late = 0.                 # 抬头的时候刚推了几度、还没亲眼看到转了没有；上一眼看到少转了几度，也许正在转，晚一步才到
        self.nudge, self.dug = None, 0.             # 压着、没压好的时候推的上一下：(什么时候, 那时候名牌在画面上哪里, 推了几度)；下一下多推几度，见 _push()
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
        self.brimful = False                        # 刚投的那种卡有 999 张以上：画面上的张数没变
        self.tardy = 0                              # 认字太慢、认完画面已经旧了，这样作废过几眼
        self.lone, self.same, self.strays = False, 0, 0             # 投之前没见过别的特殊奇波；投完以后照这个认出是它几眼；几眼看到写着别的名字的
        self.led = None                             # 照老办法分不清、照这个认下来的头一眼以前，它该在哪边；没有过是 None
        self.soon = 0                               # 投中以后太早就又看到几眼没写名字的：挣脱最早也要 EARLY_S，那时候投中的还在卡里
        self.lead = None                            # 等结果的时候照这个认下来的那只在哪边：投出去那一刻的 home 先不改，说准了没抓住才换过去
        self.gone, self.close = 0, -math.inf        # 照标记认它的时候：旁边那只连着几眼不见了；上次看到它离准心 CLOSE_DEG 以内
        self.masked = 0                             # 上次看到有挡在前面的，那一眼一共有几块普通的名牌：少了一块，多半是它的给成功率的大字盖住了
        self.unseen = False                         # 见 Outcome.unseen
        self.bold, self.timid = bold, False         # 上一回因为把握不大走近过、没投成：这一回从远处投；这一回走近过
        self.owed = False                           # 这条标记名下的几种加起来，已经用够张数了：要走近看清是不是同一只，不照标记投
        self.many, self.counted_at = paired, -math.inf              # 知道旁边另有一只特殊的：外面说的、看到过两个标记、它的名牌和一个标记一起出现过；上次对着它的名牌数标记是什么时候
        self.last = ""                              # 前一张怎么样了：后一张没投成的话，要和缘故一起说
        self.stood = 0.                             # 等画面一共多等了几秒：游戏自己卡住的那几回
        self.stood_from = 0.                        # 投出去的时候 stood 是多少
        self.still = 0.                             # 这一张投出去以后，满 WAIT_S 都没有新画面的那几回一共几秒，不算在 stood 里
        self.kept, self.won, self.fewer, self.fled = [], None, False, False           # 看结果的时候留着还没认的画面；写着抓到了的那一张是什么时候的；最后一次读到的张数是不是少一；写没写它跑了
        self.empties = []                           # 等写字的那一会儿，准心上空着的最后几张画面：要问它是不是真没了，过后再认
        self.flown, self.page_shot = "", None       # 最后投出去的那张在账上的编号；收尾的时候看到介绍页的那一张画面
        self.grasp = None                           # 最后看清它名牌的那一眼准心压着它：(什么时候, 名牌在画面上哪里)；那一眼没压着是 None
        self.unlit, self.dull = -math.inf, None     # 准心外上次没有弧、卡没换弧却变了颜色、或者人挪过，是什么时候；从什么时候起弧的颜色说不准
        self.lamp = None, "", -math.inf             # 上次看清的弧：(手里哪种卡, 什么颜色, 从什么时候起拿着这种卡)

    def run(self):
        how, why = "escaped", "试了好几回都没抓到。"
        try:
            for _ in range(ROUNDS):
                self._check_pause()
                left, reason = self.purse.left(self._mark())
                if not left:
                    raise _Done("left", reason)
                self.owed = not self.purse.left(self.target.id, whole=True)[0]
                self._enter()
                if self.stock is None:
                    self._survey()
                if self.ways.volley and not self.target.special:
                    self._volley()
                held = Counter()
                for _ in range(TRIES * (1 + self.solo)):              # 记完账，最后几眼的时候它走开了：重新瞄。自己点的，它还在眼前就多试几回
                    if card := self._throw(*self._aimed()):
                        break
                    held[self.why] += 1
                else:
                    why = held.most_common(1)[0][0]
                    raise _Done("escaped", "这台电脑认字太慢，认完画面都旧了，没有投。" if self.tardy >= TRIES else "每回要投的时候它都刚好走开了，没有投。" if why == NOT_ON else why)
                why = self._result(*card)
                if self.perch and self.bounced and not self.solo:     # 主人骑着连丢四张都弹开，下来站着一张就中
                    self.last = ""                  # 说的是同一张
                    raise _Done("escaped", why if self.refunded else "骑着投没碰到它，卡退回来了。")          # 没看清碰没碰到的算用掉一张，照原话说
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
        how, why = self._late_page() or (how, why)
        stuck = ("" if back or self.page else
                 "画面可能停在新奇波的介绍页上，别碰那里的「一键放生」；也可能还在星结界面里，是的话请按一下 G 退出来，在那里别点左键。" if self.pending else
                 "游戏可能还停在星结界面里，是的话请按一下 G 退出来，在那里别点左键。")
        why += "旁边还看到过别的特殊奇波。" if self.others else ""
        end = Outcome(how, why, self.thrown, self.page, back, len(self.others), self.alone and not self.others, self.stirred, stuck, self.pending, self.spared, self.target.code, self._kinds(), self._away(), self.level, self.restand, self._below(), round(self.heading, 1), round(self.sway, 1), self.many or bool(self.others or self.strays), self.unseen, self.timid and not self.thrown, reached=self.tagged > -math.inf, rough=self.restand and self.under is not None and self.under.metres is None)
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
        self.sunk = self.under.down if self.loose <= LOOSE[2] else None
        if metres and self.rise and not self._vague():
            self.rise(self.under.way, self.went, self.under.flat, low)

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
            raise _Done("escaped", "花了太久还没抓完，先退出来。" + next((why for why, _ in self.whys.most_common(1)), ""))
        if not self.watching and (why := self.halt()):          # 正在看结果的看完再停：这时候本来就不按键，走早了介绍页没人管
            raise _Done("left", why)
        began = self.port.now()
        shot = None if self.port.stopped() else self.port.shot(self.seen, self.patience)
        if shot is None and not self.port.stopped():
            shot = self._thaw()
        waited = self.port.now() - began if shot else 0.         # 一直没来的那一回不记：它以前看到哪了，照最后那一张算
        if waited >= WAIT_S and self.watching:
            self.still += waited
        elif waited > STALL_S:
            self.stood += waited
        if why := self.port.stopped() or ("" if shot else self.halt() or "游戏画面停住了，先停下。"):
            raise _Done("left", why)
        self.seen, self.ui = shot.t, shot.ui if isinstance(shot.ui, (set, frozenset)) else ()
        self.slow = shot.asked is not None and shot.t - shot.asked > LATE_S
        if self.diary is not None and shot.t - self.drawn >= self.every:
            self.drawn = shot.t
            self.diary.picture(shot.frame, shot.t - self.began)
        return shot.frame

    def _rush(self):
        """看结果的时候，要不要早点走、为什么。他叫停的要。只是不许再投了的（挂机单子上点的头收回了、到时候了、换了号，Purse.off）不用：这时候一个键都不按，早走了说不清抓没抓到，单子后面还要接着做。"""
        why = self.halt()
        return "" if why and why == self.purse.off() else why

    def _thaw(self):
        """一秒没有新画面：多半是游戏在载入，也可能是真卡住了。先把按着的全松开，再等它动；叫停了的马上不等。一直不动是 None。
        投出去以后看结果的那一阵等得久一点（STILL_S）：本来就一个键都不按，走早了抓到没抓到就说不清了。"""
        self.port.release()
        began, shot = self.port.now(), None
        most = THAW_S if self.patience <= FROZEN_S else STILL_S - self.still - self.patience
        while shot is None and self.port.now() - began < most and not self.port.stopped() and not (self._rush() if self.watching else self.halt()):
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
        self.dull = None if sight.arc is not None or not sight.inside else self.dull or self.seen
        if sight.arc == "" or sight.inside is False or self.dull and self.seen - self.dull > DULL_S or sight.arc and self.lamp[0] == sight.card and self.lamp[1] != sight.arc and self.seen - self.lamp[2] > DULL_S:
            self.unlit = self.seen
        if sight.arc and sight.card:                # 刚换好卡的那一下，卡已经是新的、弧也许还没变过来：变的那一次不算
            self.lamp = sight.card, sight.arc, self.lamp[2] if self.lamp[0] == sight.card else self.seen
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
                self.page, self.page_shot = True, frame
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

    def _late_page(self):
        """结果没等到、先记成没看清了，收尾的时候却看到它停在介绍页上：那就是抓到了一只，抓到的是谁照页上写的算，账上补一行。返回 (结局, 怎么说)，没有这回事是 None。"""
        if not (self.page and self.pending and self.flown) or self.page_shot is None:
            return None
        try:
            text = self.eyes.text(self.page_shot)
            if view.said(text).kind != "page":
                return None
            how, end, why = self._named(text, self.page_shot)
        except (_Done, Halted, *TROUBLE):
            logger.info("收尾时那一页没认成", exc_info=True)
            return None
        if how != "unknown":
            self._settle(self.flown, how)
        self.pending = how == "unknown"
        self._note(result=how, why=why, late=True)
        return end, why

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
        self.frame, here = frame, self.at if self.seen - self.tagged <= KEEP_S else None
        whole = here is None or not last and (self.afar or self.strange or self.seen - self.whole > WHOLE_S or self.missed > 1)          # 照标记认的，记着的方向只是推算，照它裁会漏掉标记旁边那只的名牌（2026-12-30 审查跑出来的：看得一清二楚也投到普通的身上）
        self.whole = self.seen if whole else self.whole
        tags = self.eyes.tags(frame, None if whole else (0., 0.) if self.afar else here)
        if self.flying is not None and any(tag.special for tag in tags):
            raise _Done("left", "旁边有特殊奇波，普通的先不抓了。")
        if self.flying is not None:
            self.mates += [(self.heading + self._yaw(tag.right, tag.up), tag.level) for tag in tags if tag.level and self._who(tag.name) in (self.picky or {self.target.code}) - {""}]
        mine = self._mine(tags, here)
        if not mine and (far := self._from_afar(sight, tags, frame, last)) is not False:
            return far
        self.afar = False
        if place := mine or here and Tag(*here, 1., None, "", ""):              # 这一眼没认出它自己，也看看它该在的地方旁边有没有别的。就在那里的多半是它自己，SPECIAL 没认出来
            level, plain = self._plain(place), sum(tag is not mine and not tag.special and bool(tag.level or tag.name) for tag in tags)
            if any(self._blocks(self._plain(tag), level) for tag in tags if tag is not mine and not self._same_to_us(tag) and (mine or not self._itself(tag, place))):
                self.crowded, self.clear, self.masked = self.seen, 0, plain
            elif self.masked > plain and sight.arc:
                self.clear = 0                      # 刚才还挡在前面，准心一压下去就不见了：多半是名牌给成功率的大字盖住了，不是走开了
            else:
                self.masked = self.masked if mine is None else 0
                self.clear += mine is not None
            if any(not tag.special and tag.level and self._who(tag.name) in ("", self.target.code) and abs(self._plain(tag).right - level.right) < COMPANY_DEG for tag in tags if tag is not mine):
                self.twin = self.seen
            if any(tag is not mine and abs(self._plain(tag).right - level.right) < COMPANY_DEG for tag in tags):
                self.company = self.seen
                self.foe_at = self.seen if self._foes(tags) else self.foe_at
        if not mine and (veiled := self._veiled(sight, tags, frame, last)):
            return veiled
        self.missed = 0 if mine else self.missed + 1
        if mine:
            self.faint = self.bare_looks = 0
            self._meet([tag for tag in tags if tag.special and tag is not mine])
            self.tagged, self.at, self.faced, self.chased = self.seen, (mine.right, mine.up), self.heading, False
            self._saw(mine.right, mine.up)
            if self.ways.again and not (last or self.many or self.thrown) and self.target.special and self.seen - self.counted_at > 1.:
                self._others_mark(self.eyes.marks(frame))
            self._know(mine)
            self.why = NOT_ON
            spot = self._body(mine, sight.arc)
            self.grasp = (self.seen, self.at) if spot.on else None
            self.arrived = self.arrived or self.seen
            if self.seen - self.arrived > SLOW_S:   # 名牌看得见这么久，是走得慢的：前面几步没有白走，再走远了马上跟上去
                self.metres, self.strides, self.vain, self.idle = [], [], 0, None
            if self.extra and not last and self.walked < WALK_S:
                spot, self.extra = spot._replace(on=False, go=self.extra), 0.
            self.home = self.heading + spot.right
            again = self.seen - self.asided < 1.5
            if self.masked and sight.arc and (spot.on or again) and not last and self.seen - self.crowded > ASIDE_S:            # 把准心挪开一点，让大字散掉，看清它还在不在
                self.shoved, self.asided = self.shoved + 1 if again else 0, self.seen          # 锁着的时候头十来度会被吃掉：还压着就往同一边多推一点，左一下右一下的永远挪不开（2027-01-01 实机，来回甩了二十秒）
                self.aside, self.before = self.aside if again else math.copysign(1., spot.right or 1.), None          # 是我们自己在甩，不是它在跑
                return spot._replace(right=spot.right + self.aside * (ASIDE_DEG + min(GRIP_DEG, 8. * self.shoved)), on=False)
            if not last:
                self._hurry(spot.right)
            return spot
        self.before = None
        if not self.target.special or self.seen - self.tagged < GONE_S:         # 刚刚还看到，这一眼没认出来：先别动
            return None
        return self._nameless(tags, last) or self._marked(self.eyes.marks(frame))

    def _nameless(self, tags, last):
        """看到了它的 SPECIAL，名字读不出来：贴在画面底边的，写名字的那一行在认字的那一块外面（2026-12-31 实机 212625：看到过它，十五秒没读出名字）。
        低一点头，让它停在准心下面 SHOW_DEG 度，名字就露出来了，也不会让成功率的大字盖住；太陡的由 _ill_placed 往后退。照旧要读出名字才投。
        贴在底边的，悬着的都这样；站在地上反复打奇波的不这样，那只多半正在打人，低着头等名字只会多挨打（审查跑出来的：二十秒变成四十二到七十五秒）。
        别的地方的只管自己点的：外面没有别的站位可换，转着圈找只会把它转丢。"""
        rare = [tag for tag in tags if tag.special]
        if last or self.thrown or len(rare) != 1 or self._who(rare[0].name) or not self.solo and not (self.glide and rare[0].up <= -EDGE_DEG):
            return None
        self.faint += 1
        self.bare_looks += rare[0].up > -EDGE_DEG and rare[0].level is not None          # 等级都认出来了，名字那一行也在认字的那一块里：是真没写
        if self.bare_looks > BARE:
            self.why = NO_NAME
        if self.faint > FAINTS:
            raise _Done("escaped", self.why)
        self.missed, self.turns, self.found = 0, 0, self.port.now()
        self._saw(rare[0].right, rare[0].up)
        return Spot(self._yaw(rare[0].right, rare[0].up), rare[0].up + SHOW_DEG, False)

    def _veiled(self, sight, tags, frame, last):
        """名牌刚才还看得清、准心压着它，这一眼让坐骑的翅膀飘带、成功率的大字盖住了：弧一直绿着没断过，旁边好一阵什么都没有，压着的就还是它，照认清时算。不是是 None。
        没认清过它是谁的、旁边有过别的、附近可能有名牌高出画面的大个子（它挡到跟前也看不出来）、弧断过、卡没换弧却变了颜色（多半是另一只走到了前面）、人挪过、投过卡的，一律不算。
        2026-12-31 实机：绿弧、100%，压了两秒多，因为看不见名牌一张没投，当它走远了往前跟，跟丢了。"""
        if self.grasp is None or not self.target.special or self.thrown or self.flying is not None or sight.arc != "绿" or self.kinds[self.target.code] < NAMED:
            return None
        (when, at), place = self.grasp, Tag(*self.grasp[1], 1., None, "", "")
        if self.unlit >= when or self.seen - when > VEIL_S or self.masked or self.many or self.others or self.seen - self.company <= TWIN_S or self._high_ones():
            return None
        if any((tag.level or tag.name or tag.special) and (tag.special or abs(self._yaw(tag.right, tag.up)) < COMPANY_DEG) and not self._itself(tag, place) for tag in tags):
            return None
        whole, self.at = self.whole == self.seen, at          # 锁着它，游戏自己转镜头跟着：它在画面上的地方不变
        if whole:
            self._others_mark(self.eyes.marks(frame))
            if self.many:
                return None
        self.tagged, self.missed, self.before, self.home, self.faced = self.seen, 0, None, self.heading, self.heading
        self.pace, self.clear = self.helps, self.clear + whole          # 看不见它往哪走：镜头自己转多快，它就走多快
        self.whole = -math.inf                      # 下一眼照旧看整块：旁边来没来别的
        self.why = NOT_ON
        return Spot(0., 0., True)

    def _reaches(self):
        """十米以外照标记投行不行（Ways.far）：特殊的、还没惹过它。
        不抓的名单、指定用哪种卡、只许抓哪几种，这三样要看清名字才办得到：写着一条就走近了看。资料说那里住着哪几种不能当真，有的奇波根本不在上面（2026-12-30 审查）。
        认出过眼前这只是谁也一样：它走到十米外以后，离得最近的标记可能是旁边那只点过名的。
        附近可能有名牌高出画面的大个子，它贴在跟前挡着，十米以外抬头也认不清：也走近了照老办法。悬在半空往下看的不怕：再高的名牌也在眼睛下面。
        （2026-12-31 实机：叶冠驼自己就是大个子，离 12 到 14 米压着它、绿弧、100%，五秒没投，两回都没抓成。）"""
        return bool(self.ways.far and self.target.special and not (self.stirred or self.shy or self.owed) and self.flying is None and not self._high_ones() and self._any_kind())

    def _just_one(self, tags):
        """画面上、外面说的、前几眼看到的，都只有它这一只特殊的。旁边另有一只的，没写名字就说不准是谁：照旧等名字（审查跑出来的：500 趟里 51 趟抓走的是旁边那只，还说抓到了它）。"""
        if self.many or self.others or sum(bool(tag.special) for tag in tags) > 1:
            return False
        if self.frame is not None and self.marked_at != self.seen:          # 走近了的自己没有标记，正好在十米上的标记就在名牌那里：别处还有标记，就是另一只
            it = next((tag for tag in tags if tag.special), None)
            self.marked_at, self.many = self.seen, any(mark.pinned or it is None or math.hypot(mark.right - it.right, mark.up - it.up) > 6. for mark in self.eyes.marks(self.frame))
        return not self.many

    def _tall_here(self):
        """资料说那里住着名牌高出身子三米多的那几种：没写名字就不知道该往下瞄多少，照一米瞄全从脖子边飞过去。等名字。"""
        return any(self._size(code)[0] > HIGH_M for code in self.near)

    def _any_kind(self):
        """不用知道它是哪一种：不抓的名单、指定用哪种卡、只许抓哪几种，一条都没写。"""
        return not (self.picky or self.purse.offer.codes or self.purse.offer.picks.rows or self.purse.spared("", ()))

    def _from_afar(self, sight, tags, frame, last):
        """十米以外没有名牌，照头顶的标记认它：准心外面有弧、标记就在准心正上方，游戏锁着的就是它。普通的奇波这么远也写着名字，挨没挨着看得见。
        返回它在哪，None 是这一眼先别动；够不着、刚刚还看得见名牌、怎么都压不住的是 False：照老办法走近了看名牌。"""
        if not self.afar and self.seen - self.tagged < GONE_S or not self._reaches():
            return False
        marks = self.eyes.marks(frame)
        self.many = self.many or len(marks) > 1
        marks = [mark for mark in marks if not mark.pinned]
        about = [tag for tag in tags if (tag.level or tag.name or tag.special) and abs(self._yaw(tag.right, tag.up)) < COMPANY_DEG]
        if about:
            self.company, self.gone = self.seen, 0
            self.twin = self.twin if all(tag.special for tag in about) else self.seen
            self.close = self.seen if any(abs(self._yaw(tag.right, tag.up)) < CLOSE_DEG for tag in about) else -math.inf          # 二十几度外的，镜头转几度就出了画面，不是走过来
        elif sight.arc and self.seen - self.close < KEEP_S:             # 压着的时候，旁边那只刚才还看得见、连着两眼不见了：多半走到准心前面，名牌也给成功率的大字盖住了，从头看清
            self.gone += 1
            self.cleans = 0 if self.gone > 1 else self.cleans
        held = self.afar and self.at
        mark = min(marks, key=lambda one: math.dist((one.right, one.up), self.at) if held else one.metres or FAR_WALK_M, default=None)
        if mark and held and sight.arc and math.dist((mark.right, mark.up), self.at) > 6.:          # 弧没断，离记着的方向最近的标记却在别处
            mark = min((one for one in marks if self._over(one)), key=lambda one: abs(one.right), default=None)          # 就在准心正上方的还是它自己的：它横着走，游戏自己转镜头跟着，记着的方向跟不上
            self.many = self.many or mark is None   # 那是另一只的，它自己的被成功率的字盖住了
        if mark is None:                            # 弧没断，只是标记被成功率的字盖住了：还是它，照它刚才走的快慢接着跟
            if not (self.afar and self.homed and sight.arc):
                return False
            self.hidden, self.missed, self.found = self.hidden + 1, 0, self.port.now()
            if self.hidden > HIDDEN:                # 一直盖着：低一点头把标记露出来，走近了看名牌
                self.shy = True
                return Spot(0., -9., False)
            if any((tag.level or tag.name or tag.special) and abs(self._yaw(tag.right, tag.up)) < CROWD_DEG for tag in tags):
                self.cleans, self.beside = 0, self.seen          # 盖着的这一阵有别的走过来了
            if self.cleans < CLEANS:
                return self._aside(self.homed[1] - self.heading, tags)
            self.muddled, self.tagged, self.clear = None, self.seen, self.clear + 1
            return Spot(self.homed[1] + self.pace * (self.seen - self.homed[0]) - self.heading, 0., True)
        seen = [*self.metres, mark.metres][-5:] if mark.metres else self.metres
        if not seen or (metres := median(seen)) > REACH_M + (self.nudged > 0):           # 压着的，读到二十米也不放手：游戏二十米以内都让投
            return False
        if self.tried > len(HEAD_M):                # 几个高低都试过，一直没有弧：中间多半挡着什么。这一回不再这样试，一路走到看得见名牌
            self.shy = True
            return False
        self.metres, self.dim, self.before = seen, 0, self.before if self.afar else None
        self._saw(mark.right, mark.up, metres)
        yaw = self._yaw(mark.right, mark.up)
        if math.hypot(mark.right, mark.up) < SURE_DEG:
            self.sighted = self.seen, self.heading + yaw, metres
        known = [self._size(code)[0] for code in ((self.target.code,) if self.target.code else self.near)] if self.facts else []
        heads = list(dict.fromkeys((*known, *HEAD_M)))[:len(HEAD_M)]
        deep = metres + look_down.BEHIND_M          # 标记写的是离人几米，镜头还在人后面
        down = lambda head: math.degrees(math.atan(head * math.cos(math.radians(self.tilt)) / deep))          # 低着头看，高出来的那一截显得短
        on = bool(sight.arc) and self._over(mark, metres)
        want = down(heads[self.tried % len(heads)])
        self.afar, self.missed, self.hidden, self.found = True, 0, 0, self.port.now()
        others = [(abs(self._yaw(tag.right, tag.up) - yaw), tag) for tag in tags if tag.level or tag.name or tag.special]
        if any(off < self._wide(tag) for off, tag in others):
            self.cleans, self.beside = 0, self.seen
        elif sight.arc == "" and abs(mark.right) < LOOKS_DEG and self.whole == self.seen:
            self.cleans += 1
        self.company = self.seen if any(off < COMPANY_DEG for off, _ in others) else self.company
        self.twin = self.seen if any(off < COMPANY_DEG and not tag.special and self._who(tag.name) in ("", self.target.code, *self.near) for off, tag in others) else self.twin
        if abs(self.heading - self.faced) > 4.:     # 镜头绕着人转：转得多的，它在画面上挪的那几度是转出来的，不是它在走
            self.before, self.pace, self.paced = None, 0., False
        self.faced = self.heading
        if not last:
            self._hurry(yaw)
        if not on:
            if sight.arc == "" and self.cleans < CLEANS and abs(mark.right) < LOOKS_DEG:          # 压上去以前，先在旁边看清楚
                self.why = "有别的奇波挨着它，怕投错，没有投。" if not self.cleans else self.why
                self.muddled = self.muddled or self.seen
                self.shy = self.seen - self.muddled > MUDDLE_S
                return None
            if sight.arc == "" and abs(yaw) < 1.5 and abs(mark.up - want) < 1.:          # 对着算出来的身子了，却没有弧：换一个高低
                self.tried += 1
            self.nudged, self.homed, self.why = 0, (self.seen, self.heading + yaw), "离它十几米，准心一直没压住它，没有投。"          # 照这一眼转过去，下一眼弧亮了、标记没了：就是压住了，盖住了
            return Spot(yaw, mark.up - want, False)
        self.tagged, self.at, self.faced, self.chased = self.seen, (mark.right, mark.up), self.heading, True          # 看丢了不用往前跟：它本来就在十几米外
        self.muddled = None if self.cleans >= CLEANS else self.muddled or self.seen
        self.shy = self.muddled is not None and self.seen - self.muddled > MUDDLE_S
        if self.muddled is not None:
            self.crowded, self.clear = self.seen, 0
        elif abs(mark.up - want) <= OFF_DEG or self.nudged >= NUDGES:           # 身子边上也有弧，卡却是照准心正中飞的：先往正中挪几下，挪不动的（游戏锁着它）就照这样投
            self.clear += 1
        self.nudged += 1
        self.why = NOT_ON
        self.home = self.heading + yaw
        self.homed = self.seen, self.home
        if self.muddled is not None and not last and (look := self._aside(yaw, tags)):
            return look
        return Spot(yaw, max(-1., min(1., mark.up - want)), True)          # 压着的只是边上也有弧：慢慢往身子正中挪

    def _aside(self, yaw, tags):
        """压着它了，旁边却还没看清够几眼（CLEANS）：成功率的大字盖着，压多久都看不到。别干等，把准心挪开 ASIDE_DEG 度，弧一灭、字一散就看得全，看够了再压回来。
        2026-12-30 实机：17 米外压着一只穿甲蜥，写着 100%，旁边什么都没有，干等四秒改成走近，惹上了一群。"""
        self.muddled = self.muddled or self.seen
        if self.many or self.others or self.seen - self.muddled <= ASIDE_S:          # 旁边另有一只特殊的不挪：弧会换到它头上，压回来的就是它了。照旧走近
            return None
        self.shoved = self.shoved + 1 if self.seen - self.asided < 1.5 else 0
        self.asided = self.seen                     # 刚挪过还压着：锁着的时候推镜头，头十来度会被吃掉，再多推一点
        busy = sum(math.copysign(1., off) for tag in tags if CROWD_DEG / 2 < abs(off := self._yaw(tag.right, tag.up) - yaw) < 2.5 * ASIDE_DEG)
        return Spot(yaw + (-1. if busy > 0. else 1.) * (ASIDE_DEG + min(GRIP_DEG, 8. * self.shoved)), 0., False)          # 往没有别的奇波的那边挪

    def _over(self, mark, metres=None):
        """这个标记在不在准心正上方：弧亮着，锁着的就是它的主人。"""
        metres = metres or mark.metres or (median(self.metres) if self.metres else None)
        return metres is not None and abs(self._yaw(mark.right, mark.up)) <= OVER_DEG[0] and RISE_M[0] <= (metres + look_down.BEHIND_M) * math.sin(math.radians(mark.up)) <= RISE_M[1]

    def _wide(self, tag):
        """旁边那只离它左右不到几度就算挨着。游戏锁谁看准心碰到谁的身子，所以照旁边那只自己多大、离多近算，不照特殊的那只：大个子站在跟前，名牌偏出去八九度，准心压着的已经是它了。"""
        name, slack = self._called(tag), min(30., max(4., self.loose))
        if not name:
            return CROWD_DEG
        body, tag = self._size(name), self._plain(tag)
        return max(CROWD_DEG, math.degrees(math.atan((WIDE[0] * body[1] + WIDE[1]) / min(self._far(tag, body, off) for off in (-slack, slack)))))

    def _marked(self, marks):
        """看不到名牌，照带米数的标记走过去：有标记就是还在十米外。太远、在崖上崖下、走了没走近的，都不硬走。"""
        self.pace, self.paced, self.many = 0., False, self.many or len(marks) > 1
        mark = min((mark for mark in marks if not mark.pinned), key=lambda mark: mark.metres or FAR_WALK_M, default=None)          # 读不出几米的，排在走得到的后面
        if mark is None:                            # 贴在正上方、正下方：它在前面，是我们头低了、仰了。贴在两边的不知道在哪
            if self.solo and self.facing is not None:           # 照地图知道它在哪边的，先转过去：贴在边上的标记指的方向靠不住，会当成就在脚底下
                return None
            wide, most = (35., 5) if self._aloft() else (15., 2)          # 悬着的时候它就在脚底下：镜头绕着人转，低头看过去，标记会偏到一边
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
            if self.solo and self.glide:            # 自己点的：外面照量到的挪近。仰着几度要先量准，不然说不出它低几米
                if self.under and self._vague() and not self.flat:
                    self._level(LOOKS_AT[0])
                    self.found = self.port.now()
                    return None
                self._move_us(no)
            raise _Done("escaped", no)
        if self.arrived and self.tagged - self.arrived > SLOW_S:            # 刚刚还看得见名牌，慢慢又走出十米去了。追上以后多跟一截，不然来不及投
            self.slips += 1
            self.extra = min(4., 1.8 * self.slips)
        self.arrived = None
        if not (no or self.metres) and self.blind >= BLIND:
            raise _Done("escaped", "它头顶标记上的米数一直看不清，走了几步还没看到它的名牌，没有投。请先走到它十来米以内，再来一次。")
        near = REACH_M - 2. if metres > REACH_M and self._reaches() else NEAR_M - 1.         # 照标记投得了的，走到够得着就行
        go = 0. if no else max(2., metres - near)               # 米数读漏了一位，也照样往前走一点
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
        same = lambda tag: (far(tag) <= SAME_DEG + .5 * abs(self.heading - self.faced) * (self._who(tag.name) == self.target.code and (self.target.code != "" or self.ways.far and self._just_one(tags)))
                            and (not self.target.code or self._who(tag.name) in ("", self.target.code)))         # 写着别的名字的，离得再近也是另一只

        def fits(tag):
            code = self._who(tag.name)
            if self.ways.far and self.target.special and tag.special and not (code or self.target.code or self.thrown) and self._any_kind() and self._just_one(tags) and not self._tall_here():          # 会先动手打人的那几种，一靠近头上就只写 SPECIAL、不写名字（2026-12-30 实机，穿甲蜥）。他一条都没写，是哪一种都能抓
                return True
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
                self.why = ("眼前这只特殊奇波不在你点过头的清单上，或者名字没看清，没有投。" if self.on_list else
                            "眼前这只特殊奇波不是说好要抓的那一种，或者名字没看清，没有投。" if self.picky else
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
            if not twin:                            # 就在那里、等级也对得上、眼前又只有这一块 SPECIAL：还是它，是前几眼把名字认错了（离得远的字小）。不能记成「旁边另有一只」（2027-01-01 实机）
                misread = not self.stirred and sum(bool(tag.special) for tag in tags) == 1 and far(mine) <= SAME_DEG + .5 * abs(self.heading - self.faced) and (None in (mine.level, self.level) or abs(mine.level - self.level) <= 3)
                self._forget(mine, misread)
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
        if code not in ("", self.target.code) or self.level not in (None, tag.level) or away > room:            # 照标记投的，投之前不知道它几级
            return None
        self.led = self.home if self.led is None and self._whose(tag) != "ours" else self.led
        return tag

    def _strangers(self, marks):
        """画面上有几个标记是别的特殊奇波的。照标记投的，它自己头上也有一个，照它该在的地方去掉。"""
        if not (self.ways.far and self.at):
            return len(marks)
        return sum(mark.pinned or math.hypot(mark.right - self.at[0], mark.up - self.at[1]) > 6. for mark in marks)

    def _others_mark(self, marks):
        """它的名牌看得见的时候，它自己头上没有标记（十米以外才有）：这时候画面上的标记是另一只的。正好站在十米上的，标记就在名牌那里，不算。"""
        self.counted_at = self.seen
        self.many = self.many or any(mark.pinned or math.hypot(mark.right - self.at[0], mark.up - self.at[1]) > 6. for mark in marks)

    def _forget(self, tag, misread=False):
        """换成了这一只：名字、等级、高低、快慢都从头认。原来那只记成「另外的」，先前记着的也还在，只去掉换上的这只。misread：还是同一只，只是名字认错过，不记。"""
        way, code = self.heading + self._yaw(tag.right, tag.up), self._who(tag.name)
        same = min((one for one in self.others if (one[1] or code) == (code or one[1]) and _apart(one[0], way) < 30.), key=lambda one: _apart(one[0], way), default=None)
        self.others = [*(one for one in self.others if one is not same), *([] if misread else [[self.home, self.target.code, self.level, self.tagged, True]])]
        self.kinds, self.levels, self.written, self.level = Counter(), Counter(), "", None
        self.prefixes, self.first_read = Counter(), None
        self.target = replace(self.target, code="", name="", special="特殊")
        self.metres, self.sizes, self.guess, self.held, self.stay = [], [], 0, None, False
        self.before, self.pace, self.paced = None, 0., False
        self.swaps += 1
        self.shown.clear()                          # 成功率是照原来那只读的
        self.grasp = self.miss = None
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
        if code and not self.target.code and away >= 20.:            # 照标记投的，不知道它叫什么。卡碰到过的那只头上不会再写名字：写着名字、又不在原来那边的，是另一只
            return "other"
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
            if seen[word] >= 2 and not seen[other] and (seen[""] < 3 or 8 * seen[""] < seen[word]):            # 写着的看到过、什么都没写的也看到好几眼：两只同种同级的混着认了，说不准
                return could_be(word)
        return ("闪光",) if self.target.special and seen[""] >= 3 and not (seen["异色"] or seen["星彩"] or seen["残"]) else ()

    def _seems(self):
        """挑指定的卡时当它是哪几种，比 _kinds() 宽一点：闪光的头上不写，只能靠名字一字不差来认，看得久了总有一两眼认错一个字，
        照 _kinds() 就再也说不出它是闪光的，白飞一趟。所以没见过「异色」「星彩」、残的占不到四分之一，就当它是闪光。不抓的名单不照这个。"""
        seen = self.prefixes
        shiny = self.target.special and seen[""] >= 3 and not (seen["异色"] or seen["星彩"]) and 4 * seen["残"] < seen.total()
        word = next((word for word, other in (("异色", "星彩"), ("星彩", "异色")) if seen[word] >= 2 and not seen[other]), "")
        return self._kinds() or could_be(word) if word else self._kinds() or (("闪光",) if shiny else ())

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
        # 写着 SPECIAL、名字和等级都一样，又没见过第二只特殊的：离得远也是它，是镜头没转到位（锁着的时候推不动，算出来的地方就偏了）
        if tag.special and self.target.special and self._who(tag.name) == self.target.code != "" and tag.level == self.level and not (self.many or self.others):
            return True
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
        name, ours = self._called(tag), self._size()
        aim = min(self.tilt, mine.up - math.degrees(math.atan(ours[0] / self._far(mine, ours, 0., FAR_M))))          # 准心要停在它身子上。还没低头的时候就照那里算：前面那只的名牌现在在准心底下，等会儿低下去正好压在它身上
        if tag.up < aim - 3. or not (tag.level or tag.special or name):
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
        for goal, wanted in ((up, looks),) if up < RISE[0] + 1. else ((PEEK_DEG, 1), (up, looks)):           # 只抬二十度的，矮的那只还在画面里
            step = goal - raised()                  # 头一下多抬了几度的，第二下少抬几度：抬过了头，它自己的名牌就掉出画面底下，等于白看
            good, again, self.asked = 0, 0, step
            pushed += self._lift(step, not pushed)          # 只有头一下是压着它推的
            for _ in range(wanted + 3):
                tags = self.eyes.tags(self._glance()[0])
                mine = (self._mine(tags, self.at) or self._slid(tags)) if self.at and not self.pending else None
                seen += [(self._plain(tag), bool(mine)) for tag in tags if tag is not mine and (mine or self.pending or not self._half_read(tag))]
                if mine:
                    if abs(eaten := self.at[1] - mine.up) > SHORT_DEG:         # 推出去的被吃掉了这么多（负的）：仰着几度、推了几度都照真的记
                        self.tilt, self.pushed = self.tilt + eaten, (self.pushed[0], self.pushed[1] + eaten)
                        self.grip = min(GRIP_DEG, max(self.grip, self.grip - eaten))
                    self.tagged, self.at, self.faced, self.asked, self.late = self.seen, (mine.right, mine.up), self.heading, 0., max(0., -eaten)
                    self._hurry(self._yaw(mine.right, mine.up))
                    if goal - raised() > SHORT_DEG and again < 2:
                        again += 1
                        self.asked = goal - raised()
                        pushed += self._lift(goal - raised(), raised() < SHORT_DEG)
                        continue
                good += bool(mine or self.pending)  # 连它自己的名牌都没看到的那一眼，多半是画面花了，旁边有没有也说不准，不算数
                if good == wanted:
                    break
            fine = fine and good == wanted
        self._turn(0., -raised(), .15)              # 抬了多少就放下多少
        return seen, fine

    def _slid(self, tags):
        """抬头、放下的时候，镜头常常没转到推的那么多，它的名牌离算的地方远；正在转的那一眼，名字、等级又常常只认出半截：_mine() 都不敢认。
        没惹过它、也没见过第二只特殊的，眼前又只有这一块 SPECIAL：名字、等级都对的，离得再远也是它；只认出半截的，要在 _half_read() 说的那一片里。
        2027-01-01 实机（星彩森境鹿）：不认它，就把它自己当成「挨着的另一只」，四回都因此没投，以后还每隔几秒抬一次头。"""
        rare = [tag for tag in tags if tag.special]
        if self.stirred or not self.target.special or self.many or self.others or len(rare) != 1:
            return None
        whole = rare[0].level == self.level is not None and self._who(rare[0].name) == self.target.code != ""
        return rare[0] if whole or self._half_read(rare[0]) else None

    def _half_read(self, tag):
        """抬头那几眼里没认出它自己的时候，这块名牌是不是它、只认出了半截：没写着别的名字，等级没认出来或者对得上，左右就在它那里，高低在「一点没转」和「转够了」之间（少转的那几度可能晚一步才到，也算上）。
        没写 SPECIAL、只有等级的，也可能是别的惹过的站在那里：这样的一眼说明不了什么，不当挡着，也不当看清了。没写 SPECIAL、名字却看得清的，是旁边同一种普通的，不算。"""
        return (bool(self.at) and bool(tag.special or not self._who(tag.name)) and not self.many and not self.others and self._who(tag.name) in ("", self.target.code) and (None in (tag.level, self.level) or abs(tag.level - self.level) <= 3)
                and abs(tag.right - self.at[0]) <= HALF_DEG[0] and -HALF_DEG[1] - self.late <= tag.up - self.at[1] <= self.asked + HALF_DEG[1])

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
            self.tower, self.crowded, self.company, self.clear, self.why = True, self.seen, self.seen, 0, "有别的奇波挨着它，怕投错，没有投。"
        elif clear:
            self.checked = self.port.now()
        else:
            self.why = "投之前要抬头看看旁边有没有高个子挡着，镜头一抬就把它看丢了，没有投。"
        return blocked or not clear

    def _high_ones(self):
        """附近有没有名牌高出画面的那几种。资料没说没有的，就当有；见到过一只的，也是有。悬在它们上方三米多往下看的，再高的名牌也在眼睛下面，没有高出去的。"""
        if self.glide:
            return False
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
        self.middle, self.room, crossed = middle, math.degrees(math.atan(.35 * size / far)), True
        if self.miss:                               # 上一张从这一边飞空了：这一张压到正中的另一边，还停在原来那边的不算压好
            low, since = self.miss = self.miss[0], self.miss[1] or self.seen
            side = 1. if low >= 0. else -1.
            crossed = side * (tag.up - middle) <= -.2 * half(far)
            middle -= side * .5 * half(far)
            if self.seen - since > OTHER_S:
                self.miss, middle, crossed = None, self.middle, True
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
        sole = self.ways.far and tall and not (self.bounced or self.tower) and self.seen - self.company > KEEP_S and tag.up > 0. and abs(tag.right) <= OVER_DEG[0]           # 大个子旁边好一阵没有别的：弧亮着、名牌在正上方，锁着的只能是它，别再往身子正中挪（2026-12-30 实机：闪光叶冠驼，绿弧亮了一秒多，挪着挪着挪丢了）
        if arc and sole:
            return Spot(self._yaw(tag.right, tag.up), 0., True)
        on = bool(arc) and crossed and abs(tag.right) <= over and (abs(tag.up - middle) <= half(far) or uphill and tag.up > DROP_DEG - 1.5 if tall else easy or drop(most) - half(most) <= tag.up <= drop(near) + half(near))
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
        for bad, why in ((self.seen - self.crowded <= CROWD_S or self.clear < CLEAR, "有别的奇波挨着它，怕投错，没有投。"), (self._too_fast(spot), "它一直横着跑，怕卡飞到的时候它已经跑开了，没有投。"),
                         (self.seen - self.hit_at <= CALM_S and not self._hit_by_whom(), "有奇波在打我们，没有投。")):
            if spot and self.tagged == self.seen and bad:
                sure, self.why = False, why
        self._note(spot=spot and tuple(round(v, 1) for v in spot), arc=sight.arc, card=sight.card, pace=round(self.pace, 1), sure=sure)
        return spot, sure

    def _too_fast(self, spot):
        """它横着走得太快，卡飞到的时候已经不在那里了。身子越宽、离得越近，越不怕它走：从正中到边上有几度，卡飞的那一会儿它挪不出去就行（往前多瞄的那一点 LEAD 也算上）。
        准心得在正中附近；十米以外照标记认的、不知道多大的，还照 PACE_DEG。"""
        room = 0. if spot is None or self.afar or abs(spot.right) > OVER_DEG[1] else self.room
        return abs(self.pace) >= max(PACE_DEG, min(PACE_MOST, (room - .3 + LEAD[1]) / FLIGHT_S))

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
                if not self.chased and median(self.sizes or [1.]) <= 1.12 and not self.perch:              # 刚刚还看得见，多半是走出十米了：先往前跟一小步，再转头找。贴在跟前的不是，那是名牌高出了画面。悬在半空的也不跟：2026-12-27 实机这样越跟越近，飞到它头顶，名牌全被成功率盖住。真走出十米的，标记自己会冒出来
                    self.chased, self.found = True, now - LOST_S + .5
                    return self._walk(3.)
                if self.ways.quick and not (self.turns or self.flat) and self.loose > LOOSE[2]:        # 进来的时候没放平：要转着找了，先放平
                    self._level(LOOKS_AT[0])
                if self._aloft() and not (self.turns or self.peeked):              # 悬着的：近得没有标记、名牌又在画面底下，平着转多少圈都看不到
                    self.peeked, self.found = True, now - LOST_S + .5
                    self._turn(0., (PEEK_DOWN if self.sunk is None else -max(14., min(60., self.sunk))) - self.tilt)          # 刚才看清过它在下面几度的，就低到那里
                    return
                if not self.turns:                  # 第一圈照刚才看到它时的俯仰，往它跑的那边转
                    looks = LOOKS_DOWN if self._aloft() else LOOKS_AT
                    first = looks[0] if self.tagged == -math.inf or self._aloft() else max(-40., min(15., self.tilt))          # 低头看着脚底下转圈，什么都看不到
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
        self._push(spot.right + ahead, spot.up, bool(arc) and not spot.on and not self.afar)
        if spot.go and abs(spot.right) < 12.:
            self._walk(spot.go)

    def _push(self, right, up, held):
        """转过去。held：准心压着东西、可是还没压好。压着的时候推镜头，头十来度会被游戏吃掉（2026-12-23 实机量的）：差三四度、要挪开十二度的，推多少回都原地不动。
        所以推过一下、它在画面上几乎没挪的，下一下多推一截；挪动了就不再多推。多推的那份不算转了，真转多少照景物量（_drift）。"""
        far, was = math.hypot(right, up), self.nudge
        self.nudge = (self.seen, self.at, far) if held and far > 1. and self.at and self.tagged == self.seen else None
        stuck = was and self.nudge and self.seen - was[0] < 1.5 and math.dist(self.at, was[1]) < .3 * was[2]
        self.dug = min(GRIP_DEG, self.dug + 5.) if stuck else 0.
        more = self.dug / far if self.dug else 0.
        done = self._turn(right * (1. + more), up * (1. + more))
        if more:
            self._moved(-more * right * done, -more * up * done)
            self.pushed = self.pushed[0] - more * right * done, self.pushed[1] - more * up * done

    def _aloft(self):
        """悬在半空，它总在下面：找它的时候低头看，不抬头看。自己点的，没有地形、问不了挪得了几米的也算。"""
        return bool(self.glide) or self.solo and self.riding

    def _move_us(self, why):
        """这个站位投不成：外面换一个再来。"""
        self.restand = True
        raise _Done("escaped", why)

    def _ill_placed(self, spot, arc=""):
        """悬着：它凑到脚底下来了没有。太陡的、一低头就看丢的，往后退；比它高太多的，退了照样陡，外面停低一点再来。退过一步、转过镜头的返回真。
        2026-12-27 实机六次没成的都是这样：名牌出了画面，或者被成功率盖住，软件只会转着圈找、往前走，越走越陡。首席往后退十来米，四次都马上投成了。"""
        if self.thrown and not self.lone:
            return False
        if self.faint > 2 and self.loose > LOOSE[2] and not self.flat:          # 低了几回头还读不出名字，仰着几度又是猜的：量准了才知道陡不陡、该不该退
            self._level(PEEK_DOWN)
            return True
        steep, over = (AFAR_DOWN, AFAR_OVER_M) if (far := self._reaches()) else (STEEP_DOWN, OVER_M)
        covered = spot is None and bool(arc) and self.tilt < -steep         # 低着头，准心压着东西，名牌却看不见：多半就是它，名牌被成功率盖住了
        if covered and not self._recent():
            self._saw(0., 0.)
        if not self._recent():
            return False
        when, down, low, flat, metres, _ = self.under
        fresh = when == self.seen
        self.steep = (self.steep or self.seen) if fresh and down > steep and not (spot and spot.on) else None if fresh else self.steep
        if fresh and metres and low > over and down > steep - 5. and not (spot and spot.on):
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
        if not far and self.stands and self.deep and self.seen - self.deep.t < SIGHTED and self.deep.low > HIGH_UP_M:            # 退开过，走到看得见名牌的地方又太陡：是停高了，退几次都一样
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
        self.unlit = self.port.now()
        if self.perch and abs(self.tilt) > 2.:
            self._turn(0., -self.tilt, .1)
        if not self._press("forward" if go > 0 else "back", hold):
            return False
        far, way = math.copysign(self._strides(max(hold, self.held_s) if self.riding else hold), go), math.radians(self.heading)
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
        self.at = self.before = self.scene = self.under = self.steep = self.held = self.sunk = None
        self.missed = self.nods = self.turns = self.tried = 0
        self.shy, self.homed, self.muddled, self.cleans = False, None, None, 0              # 换了站位，再照标记试一回
        self.stay, self.checked, self.found = False, -math.inf, self.port.now()
        self.spent += self.port.now() - began
        return True

    def _strides(self, hold):
        """按这么久挪几米，拿来数离出发的地方多远。骑着点一下不到半秒，起步加刹车只飘两米不到（spot_approach 量过的），说不准的往多里算；
        原来按一秒十三米半算，点一下当走了四米：2026-12-31 实机走了十来米就说二十八米用完了。悬着的（perch）照量的算，多出来的在 _room 里问。"""
        return hold * WALK_M if not self.riding else _drifts(hold) * (1. if self.perch else SLIDE)

    def _nearing(self):
        """往前走的这几步，标记上写的米数一直在变小：不是前面挡着，也不是它在走开。"""
        seen = [*self.strides, *([median(self.metres)] if self.metres else [])]
        return len(seen) > 2 and not self.vain and seen[0] - seen[-1] >= 3. and all(after < before + 1. for before, after in zip(seen, seen[1:]))

    def _walk(self, go):
        """往前走一小段，再看；go 是大约几米，负的是往后退。"""
        rest = max(0., min(self.roam - math.hypot(*self.went), PERCH_M - math.dist(self.went, self.base) if self.perch else math.inf)) if go > 0 else math.inf
        hold = max(.25, min(self.stride, abs(go) / WALK_M, rest / WALK_M if not self.riding or rest > 99. else press_seconds(rest / (1. if self.perch else SLIDE))))          # 快到头了，最后一步迈小一点
        far = math.copysign(self._strides(hold), go)
        to = self.went[0] + far * math.sin(math.radians(self.heading)), self.went[1] + far * math.cos(math.radians(self.heading))
        over = math.hypot(*to) > max(self.roam, math.hypot(*self.went)) + 1e-6          # 这一步迈出去就太远了，先不迈。往出发的地方走的随时可以
        over = over or self.perch and go > 0 and math.dist(to, self.base) > PERCH_M + 1e-6
        if go > 0 and (self.walked >= WALK_S or over) and self.more and not self.perch and self._nearing():
            self._note(more=round(self.more, 1), went=round(math.hypot(*self.went), 1), nearer=[round(one) for one in self.strides])
            self.roam, self.more, self.walked = self.roam + self.more, 0., 0.          # 一直在走近，再给一段，只此一回：迈多大一步下一眼重新算
            return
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
        low, self.homed, self.cleans = self.tilt, None, 0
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
            self._check_pause()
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
        named, began = self._his_card(), self.found
        swaps, until, last, shown, told, wrong, asked, whys = self.swaps, min(self.found + (AIM_S if self.solo else PERCH_S), self.hang_until) if self.perch else self.found + AIM_S, self.shown.get(key), None, "", 0, -math.inf, Counter()             # last：刚才读过的，再读到一样的就行
        self.spent = 0.
        since, self.rough, grown = -math.inf, None, self._grown(key)            # since：last 是哪一眼读到的
        guessed = self.expect is not None and not (self.level and self.kinds[self.target.code] > 1)              # 手里这张是照资料猜着拿的
        if self.flying:
            until = self.found + NEXT_S + max(0., EARLY_S)
        counted = [self.found]

        def blame():
            """从上回算到现在，这一段时间记在眼下这个缘故头上：抬一次头要两秒多，不能只算一眼。"""
            now = self.port.now()
            for one in (whys, self.whys):
                one[self.why] += now - counted[0]
            counted[0] = now
        near = lambda: self.solo and not self.perch and self.seen - self.tagged < KEEP_S and self.port.now() < self.until - 3.          # 自己点的，它还好好地在眼前：不到总时限不放弃
        while self.port.now() < until + self.spent or near():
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
                blame()
                continue
            if self.ways.quick and self._murky():
                self._level(LOOKS_AT[0])
                continue
            if shown is not None and self._too_far_for(shown):          # 近处读过的数还留着，它又走到十米外去了
                until = min(until + self.port.now() - began, self.hang_until if self.perch else math.inf)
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
                    if self._too_far_for(shown):
                        until = min(until + self.port.now() - began, self.hang_until if self.perch else math.inf)
                        continue
                    self._say(choice.why)
                    if self.ways.quick and sure and not doubt and (ready := self._counted(frame, sight, key, shown)):         # 这一眼就什么都对：不用再等一眼
                        self._follow(spot, sight.arc)
                        return ready
                if got.ready and got.shown != last:
                    last, since = got.shown, self.seen
                if got.ready and self.ways.quick:   # 下一眼多半就能投：看整块，旁边挨没挨着也一起看清
                    self.whole = -math.inf
            blame()
            self._follow(spot, sight.arc)
        raise _Done("escaped", whys.most_common(1)[0][0] if whys else self.why)              # 说耽误得最久的那个缘故

    def _too_far_for(self, shown):
        """把握不大的先走近再投（FAR_ODDS）：读稳了、又正是要投的那张卡才这样定，数字会先低后高，便宜的卡也不算。
        走近只会太陡的、上一回走近了没投成的（bold），就从这里投：不然来来回回只换站位，一张都投不出去（2026-12-30 审查：停高五米，头一张从 12 秒变成 105 秒）。"""
        if not self.afar or shown >= FAR_ODDS or self.bold or self.perch and self.under and self.under.low > HIGH_UP_M:
            return False
        self.shy = self.timid = True
        self.why = "离得远，把握又不大，走近了还没看清它，没有投。"
        return True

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
        self.signs, self.aimed = self._strangers(marks), self.seen if self.whole == self.seen else -math.inf           # 只看它周围的那一眼不算瞄好：旁边挨着的也许在外面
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

    @staticmethod
    def _check_pause():
        from src.kibo import pause_notice
        if pause_notice.blocked("catch"):
            from src.ui.texts import t
            raise _Done("left", t("guard11.no_card"))

    def _throw(self, key, shown, have):
        """投卡的唯一出口，按左键投卡只有这里。返回 (账上的编号, 卡, 投之前几张)；确定没投出去是 None，可以重新瞄。
        记账要等硬盘，卡起来能有好几秒，所以先记账，再连着几眼认准是它、压住了，才按。"""
        if key not in KINDS or type(shown) is not float or type(have) is not int or have < 1:
            raise _Done("left", "该看清的没有都看清，没有投。")
        known = lambda: (self._kinds(), self._seems(), self.target.code)
        was, named = known(), self._his_card()
        self._check_pause()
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
                if self.ways.quick and self._murky():           # 和瞄的时候一样：仰着几度不知道，排在它后面的就一直当挨着，等多久都一样
                    began = self.port.now()
                    self._level(LOOKS_AT[0])
                    until, looks = until + self.port.now() - began, floor
                    continue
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
                if not (self.ways.quick and spot is None and sight.arc and sight.card == key and self.seen - self.tagged < (KEEP_S if self.afar else GONE_S)):         # 弧没断过、只是名牌漏认了一眼的（标记被成功率的字盖住，一盖就是一阵），不从头数，也不往上加
                    looks = looks + 1 if sure and not self.slow else floor          # 在路上卡过的那一眼，到手时已经是老早以前的样子，不算数
                if looks >= LOOKS and self.port.now() - self.seen > LATE_S - .05 and not self._held(key):         # 认字慢的电脑：字认完，那张画面已经旧了
                    looks, self.tardy = floor, self.tardy + 1
                    continue
                if looks >= LOOKS:
                    self._check_pause()             # 等记账、重新瞄准期间也可能收到提醒。没按就由下面的 finally 退账
                    left = self.seen + LATE_S - self.port.now()
                    if left <= 0:
                        looks = floor
                        continue
                    if self.port.down("throw", within=left):
                        how = ""
                        break
                    looks = floor                   # 没按成也要重新认，下一眼可能看不清名牌
                    if why := self.port.stopped():  # 把关没放行、助手说没按的，就是没按。发出去了、回话丢了，才说不准
                        if self.port.unsure:
                            how, self.thrown, self.stirred, self.pending, self.pressed_at = "unknown", self.thrown + 1, True, True, self.port.now()
                            self.flown, self.left_view, self.empties = id, 0, []           # 收尾时要是停在介绍页上，就真投出去了；它没没，没看过
                            self.tells.clear()
                            why = ("按下去的那一下发没发出去说不准" if getattr(self.port, "own", False) is True else "按下去的那一刻后台桌面断了") + "，可能已经投出去一张，账上先按用掉算。请先看一眼它还在不在，再决定要不要再来。"
                        raise _Done("left", why)
                elif looks:
                    self.signs = max(self.signs, self._strangers(self.eyes.marks(frame)))           # 投之前就有的标记，投完看见了不能当成它还在。标记会忽隐忽现，多看几眼
                self._follow(spot, sight.arc)
        finally:
            self.booked = False
            if how:                                 # 账上的 back 有两种：卡飞出去没碰到、退回来了；还有这一种，左键根本没按。不写明，看账的人会以为投空了（2027-01-01 就这样看错过一回）
                self.purse.settle(id, how, **({} if how == "unknown" else {"pressed": False}))
                self._note(held=key, why=self.why)
        if how:
            return None
        self.aimed_at, self.miss = (self.at[1] if self.at else self.middle) - self.middle, None
        self.whys.clear()
        shot_at, self.grasp = self.seen, None       # 没碰到、退回来的也要重新看清它：看结果的那几秒没看旁边来没来别的
        self.thrown, self.within, self.pending, self.pressed_at, self.knew = self.thrown + 1, False, True, self.port.now(), len(self.others)
        self.flew, self.leant, self.lobbed = self.afar, self.tilt, median(self.metres) if self.afar and self.metres else 0.
        self.lone = self.ways.again and bool(self.target.special and (self.level or self.flew)) and not (self.others or self.many or self.signs) and (self.lone or self.thrown == 1)
        self.led, self.lead, self.soon = None, None, 0
        self._wait(TAP_S)
        self.port.up("throw")
        self.seen = self.port.now()
        self.until = max(self.until, self.seen + WATCH_S + RING_S)
        self._note(throw=key, shown=shown, count=have, pace=round(self.pace, 1), off=spot and (round(spot.right, 1), round(spot.up, 1)), signs=self.signs, others=self.knew, lone=self.lone, far=round(median(self.metres)) if self.flew and self.metres else None, late=round(self.pressed_at - shot_at, 2), named=round(self.pressed_at - named_at, 2))          # late、named：最后一张、认过名牌的那一张，截下来到按完隔了几秒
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
        self.last, self.every, self.patience, self.watching, self.flown = "", .2, WAIT_S, True, id
        try:
            how, end, why = self._watch(key, have)
        except (_Done, Halted) as stop:             # 看着看着被叫停了、画面停住了、号被退出来了
            how, end, why = self._so_far(_full(str(stop)))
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
        self._settle(id, how)
        self._note(result=how, why=why)
        if how == "back":
            self.thrown -= 1
            self.cleans, self.homed, self.muddled, self.afar = 0, None, None, False          # 等它飞回来的四五秒里，普通的可能走到前面来了：旁边重新看清再投
            self.miss = None if self.flew else (self.aimed_at, None)          # 离得近的，下一张压到身子正中的另一边
            self.tried += self.flew             # 压着它、卡却飞空了：它比算的高或者矮，下一张换一个高低
        else:
            self.stock[key] -= not (self.refunded or self.brimful)          # 退了一张给他的、999 张以上的，画面上的张数没变；这一张照样算用在它身上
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

    def _settle(self, id, how):
        self.purse.settle(id, *(("caught",) if how == "wrong" else (how,)), **({"wrong": True} if how == "wrong" else {}))

    def _so_far(self, stop):
        """结果等到一半就收场了。先把留着还没认的画面认完：停在介绍页上的，照页上写的算。别的照实说看到了什么，账上都是没看清：
        没能转一圈看看旁边，「星结成功」说不准是谁的；卡少了一张、它没了，要过了会挣脱的那几秒才说多半，也可能是跑了。"""
        more = ""
        try:
            told, text, one, at = self._words(self.kept)
            if told.kind == "page":
                return self._named(text, one)
            self.won, self.fled = self.won or (at if told.kind == "caught" else None), self.fled or told.kind == "fled"
            near = bool(self.tells.total() or self.others or self.signs)
            if self.fled:
                more = "画面上写着它跑了，可是没看清跑的是不是它"
            elif self.won:
                more = "画面上写着星结成功，" + ("可是附近还有特殊奇波，分不清抓到的是哪只" if near else "多半是抓到了，可是没看清抓到的是不是它")
            elif self.fewer and self.target.special and not near and self.seen - self.pressed_at - self._lost() > WORDS_S + SHOWN_S and self._not_there():
                more = PROBABLY
        except (_Done, Halted, *TROUBLE):
            logger.info("留着的画面没认完", exc_info=True)
        return "unknown", "left", f"{stop}刚投出去一张，还没看到结果" + (f"：{more}。请到奇波小屋里看一眼。" if more else "，请你看一眼。")

    def _words(self, shots):
        """一张张认，看到有结果的就停：(写着哪一种, 原文, 哪一张, 什么时候截的)。"""
        told, text, one, at = view.Said(), "", None, None
        for one, at in shots:
            told = view.said(text := self.eyes.text(one))
            if told.kind in ("caught", "fled", "page"):
                break
        return told, text, one, at

    def _lost(self):
        """这一张投出去以后，游戏自己一共卡了几秒。一眼一眼慢慢来的最多算 STOOD_S，真停住的那几回照实算（它自己有头，STILL_S）。"""
        return min(STOOD_S, self.stood - self.stood_from) + self.still

    def _watch(self, key, have):
        """看结果：(账上怎么记, 结局, 怎么说)，结局是空的可以再来。照真投时的时刻表：不到一秒张数少一；没碰到的，第三秒又加回来（一秒左右就加回来的是碰到了、退一张给他）；
        碰到了，那一只的名牌就没了，第五秒写 STARLINK。已经有的那种接着飘「EXP+」、还留在里面；头一次抓到的，界面收起来，第七秒停在介绍页。
        亲眼看到张数少了才算投出去；没看到就停下来，绝不再投。它的名牌、标记还在，抓到的就是旁边那只。
        有 999 张以上的，画面只写「999+」，投出去也不变（view.FULL）：张数不当凭据，写了什么、介绍页、它连着两眼没了而且准心也空了，有一样才算投出去了。
        游戏自己卡住的那几秒不算：2026-12-31 实机，投完卡了两秒，STARLINK 第七秒才写，介绍页第十三秒才停稳，那时已经不看了。"""
        began, spent, read, kept_at = self.port.now(), None, [], -math.inf
        self.stood_from, self.still, self.brimful = self.stood, 0., have >= view.FULL
        self.kept, self.won, self.fewer, self.fled, self.empties, lost = [], None, False, False, [], self._lost
        low, rose, self.refunded = -math.inf, None, False           # low：最后一眼看到还少着一张，是投完几秒；rose：以后头一眼看到它加回来，是投完几秒
        dipped, away, back, empty, self.broke = False, 0, 0, 0, False         # 有一眼看到少了一张；投中以后几眼没看到它；后来又几眼看到它在原来那里；连着几眼没看到它、准心也空着
        self.tells.clear()
        self.same = 0
        while (since := (now := self.port.now()) - began - lost()) < (FAILED_S if self._rush() else WATCH_S) + SCENE_S * (self.inside is False and not self.world):
            frame, sight = self._glance()
            lag = lost()                            # 分不出是游戏卡住还是我们这边慢：since 减掉了，拿来问「过了时候没有」；now 没减，拿来问「到时候没有」，两头都不漏
            if writing := WORDS_S <= now - began and since < WORDS_S + SHOWN_S:           # 字只写不到一秒，另一条线程正在认整屏的话，等它认完早没了：这一会儿的画面先留着，过后一张张认
                if self.seen - kept_at > .25:
                    self.kept, kept_at = [*self.kept, (frame, self.seen)], self.seen
                    if sight.inside and sight.arc == "":
                        self.empties = [*self.empties, frame][-3:]
                if not self.ways.side or now - began < EARLY_S or not sight.arc or self._reading():         # 快做法：准心上又有了弧，识字的又空着，就看是不是它出来了。别的时候只管存：认一眼要零点几秒，写着「抓到了」的那一会儿正好漏掉
                    continue
            count = self._left(frame, sight, key, have)
            self.brimful = self.brimful and count != have - 1        # 正好 999 张的，照样看得到它少一
            count = None if self.brimful and count == have else count
            self.fewer = self.fewer if count is None else count == have - 1
            read, dipped = [*read, count][-2:] if count is not None else read, dipped or count == have - 1
            if count == have - 1:
                low, rose = self.seen - self.pressed_at - lag, None
            elif count == have and dipped and rose is None:
                rose = self.seen - self.pressed_at - lag
            sure = read[0] if len(read) == 2 and read[0] == read[1] else None
            if sure == have - 1:
                spent = spent or now
            elif sure == have and spent and not self.won:
                late = low >= BACK_S                # 中间没读到张数、说不准什么时候加回来的，照它的名牌没没了算
                self.refunded = rose < BACK_S or not late and away > 1
                if not self.refunded and (late or self.tells["ours"] > 2) and self._untouched(since, self.kept):
                    if not self.target.special or self.tells["ours"] + self.tells["like"]:
                        return "back", "", "没碰到它，卡退回来了。"
                    self.refunded = True            # 投完一眼都没看到它：可能是碰到了、退了一张。照用掉算，只会少投
                    return "escaped", "", "卡退回来了，没看清碰没碰到它，先按用掉算。"
            elif sure is not None and sure < have:
                return "unknown", "left", f"一下少了 {have - sure} 张卡，不对劲，先停下来，请你看一眼。"
            if self.target.special and since > TAKEN_S + FLY_S * self.flew:
                here = self._still(frame, sight) == "ours" and self.alike
                away, back = (0, 0) if here and (away < 2 or since < EARLY_S) else (away + (not here), back + here)         # 要连着两眼没看到它才算没了；没到时候又看到的，是漏认，不是又出来了
                self.left_view = away
                self.soon += here and self.anon > 0 and since < EARLY_S - .2
                empty = 0 if here or sight.arc != "" else empty + 1
                if dipped and away > 1 or self.brimful and empty > 1:             # 少的那一张只看到一眼，可是它的名牌也没了：是投中了。准心还压着东西的，名牌也许只是让翅膀、大字盖住了
                    spent = spent or now
                if self.ways.side:
                    self._stay_on(back)
            if now - began < WORDS_S:
                continue
            if writing and back < 2:
                continue
            shots, self.kept = [one for one in self.kept if one[1] - self.pressed_at >= EARLY_S or not self.ways.side] + [(frame, self.seen)] * (not writing), []       # 它又出来了的，也先把存着的认完：也许写过「抓到了」，这是另一只
            told, text, one, at = self._words(shots)
            if told.kind == "page":
                return self._named(text, one)
            if told.kind == "fled":
                self.fled = True
                return self._which("fled", "gone", told.why)
            self.won = self.won or ((at if self.ways.side else now) if told.kind == "caught" else None)          # 写着的那一张是什么时候截的，就从什么时候算起
            if self.ways.again and back > 1 and spent and not self.won and (not (self.others or self.signs) if self.lead is None else self.lone and not writing):          # 没了又回来：没抓住。旁边还有另一只特殊的，照旧等满时候。离开原来那边、只因为没见过别的才认的，等写字的时候过了、存的画面都认完
                self.broke = True
                return "escaped", "", "没抓住，它还在。"
            if sight.inside and (self.won and (now - self.won > STAY_S or "EXP" in text) or spent and not self.won and since > FAILED_S):
                break
        if self.kept:                               # 到时候了还有没认的：画面停了好一阵，一动起来时间就到了
            shots, self.kept = self.kept, []
            told, text, one, at = self._words(shots)
            if told.kind == "page":
                return self._named(text, one)
            if told.kind == "fled":
                self.fled = True
                return self._which("fled", "gone", told.why)
            self.won = self.won or (at if told.kind == "caught" else None)
        if self.won:
            return self._which("caught", "caught", "抓到了。")
        if not spent:
            return "unknown", "left", ("左键按下去以后，没看到卡的张数变少" if not self.brimful else "这种卡有 999 张以上，投出去画面上的张数也不变；它有没有不见、写没写抓到，也都没看清") + "，不知道投没投出去，账上先按用掉算。先停下来，请你看一眼。"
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
        if not self.target.code and name:           # 照标记投的，没看过名牌：页上写着它是谁
            word = next((word for word in ("异色", "星彩") if f"{word}{name}" in "".join(text.split())), "")
            self.target = replace(self.target, code=self._who(name), name=name, special=word or self.target.special)
            self.prefixes[word] += 3                # 页上的字比名牌大得多，写着哪一种就是哪一种；什么都没写的是闪光
        if self.tells["ours"] + self.tells["like"] + self.tells[""]:            # 页上写明抓的是它，刚才看到的那只就一定是别的
            self.others.append([self.home, "", None, self.seen, False])
        return "caught", "caught", "抓到了，是头一次抓到的奇波。"

    def _not_there(self):
        """投中以后真没再看到它：连着三眼以上。等写字的那一会儿只存图、不认，画面又停过的，那以前往往看不满三眼，就拿存着的最后几张补上。"""
        left = self.left_view
        for one in self.empties:
            if left > 2:
                break
            if any(tag.special for tag in self.eyes.tags(one)) or len(self.eyes.marks(one)) > self.signs:
                return False
            left += 1
        return left > 2

    def _surely_it(self, name, frame):
        """介绍页上没写「异色」「星彩」：抓到的是不是那只闪光的。"""
        clean = not (self.tells.total() or self.others or self.signs) and self._not_there()
        unread = not self.target.code       # 照标记投的，或者打起来以后头上不写名字的：没看过它的名字
        if not (clean and (name == self.target.name and self.kinds[self.target.code] > 1 or unread)):
            return False
        if self.pressed_at - (self.company if unread else self.twin) > TWIN_S and not self._high_ones():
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
        beside = self.flew and self.pressed_at - self.beside < TWIN_S          # 离得远投的：普通的替它挨了卡，它变成敌人站在远处，头上什么都没有
        doubt = "附近还有一只特殊奇波" if seen else "投的时候旁边挨着普通的奇波，离得又远" if beside else self._another()              # 投中的那只，名牌早没了：后来哪怕只看到过一眼，也不能说就是它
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
        if self.flew and self.lone and not stop and sum(tells.values()) < 2:
            self._closer()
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
        self.unseen = self.flew and not self.many
        if self.target.special and self.fewer and not (self.flew or sum(tells.values()) or self.others or self.signs):
            return "unknown", "left", f"卡用掉了，没看清抓没抓到：{PROBABLY}。请到奇波小屋里看一眼。"
        return "unknown", "left", "卡用掉了，没看清抓没抓到，请到奇波小屋里看一眼。"

    def _closer(self):
        """十米以外投中、没抓住的：打起来以后没有标记，那么远又没有名牌，站着不动怎么找都找不到。朝投出去的那边挪近几步，每步看几眼，看到了就能接着投。"""
        if not self.riding and (self.deep is None or abs(self.deep.down) > STEEP_DEG):          # 站在崖边、坡边的，直着走过去会掉下去、顶着崖壁走
            return
        began = self.went
        for _ in range(CLOSER):
            self._turn((self.home - self.heading + 180.) % 360. - 180., self.leant - self.tilt)
            for _ in range(3):
                self._still(*(shown := self._glance()))
            if (blood := self.eyes.health(shown[0])) is not None and blood < WEAK:            # 旁边那一群变成敌人了，正挨着打：别往前走
                return
            left = self.lobbed - CLOSER_M - math.dist(self.went, began)
            if left < .5 or self.same >= 2 or self.tells["ours"] + self.tells["like"] >= 2 or self.halt():
                return
            self.metres = []                        # 打起来以后没有标记，以前读到的米数不算数了
            try:
                self._walk(left)
            except _Done:                           # 走到头了，或者前面过不去
                return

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
    from src.kibo.channel.pages import intro_covered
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
                if "空白" in text and not closing and not intro_covered(look.words):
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


def _same_patch(purse, region, place):
    """认不出是哪条标记的：这张挂机单子名下，离这里 SAME_M 米以内有没有按地方编过号、用过卡的，最近的那个编号，没有是空串。
    同一只挪两米就跨过了格子边，不接着用原来的编号，每只最多几张又从头数。当面点头的一趟一清，不用找。"""
    nod, near = getattr(purse, "nod", None), []
    for row in nod.look(purse.book, purse.clock)[2] if nod else ():
        name = str(row.get("target") or "").split("/")[0]
        head, *at = name.split(":")
        if head == region and len(at) == 2 and all(re.fullmatch(r"-?\d+", n) for n in at):
            near.append((math.dist(tuple(map(int, at)), place), name))
    far, name = min(near, default=(math.inf, ""))
    return name if far <= SAME_M else ""


def for_hunt(hunt, purse, kind, place):
    """群落循环的 throw：人已经走回它旁边了，把它从认准抓到底。hunt 是 hunt_hands.HuntPort，place 是它在哪（世界米）。"""
    hunt._put_down()                                # 打架的那只快手先收起来，两只不能一起按
    region, mine = hunt.plan.region, hunt.loop.run["special"]
    near = min(hunt.plan.spots, key=lambda spot: math.dist(spot.where, place))          # 它在哪一群旁边，那一群有哪几种
    if not mine.get("target"):                      # 同一只前后几回要是同一个编号：它身上用过几张是照这个数的。流程会把它和进度一起存盘
        far, id = min(((math.dist((mark["x"], mark["z"]), place), mark["id"]) for mark in hunt._today()), default=(math.inf, ""))
        mine["target"] = str(id) if far <= 15. else _same_patch(purse, region, place) or f"{region}:{20 * round(place[0] / 20)}:{20 * round(place[1] / 20)}"
    try:
        quick, bank = ready(hunt.hands, purse.offer.listed)
        return start(quick, bank, purse, Target(mine["target"], special=kind or "特殊"), plus=Plus(region, hunt.loop.tier or 0),
                     around=[code for code, _ in near.members], low=no_tall_ones(region, place), diary=_Page(hunt.record), halt=lambda: "你叫停了。" if hunt.loop.held else purse.off())          # 挂机单子上点的头收回了、到时候了：瞄着的也当场停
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


def _low_here(placed=None):
    """placed：刚才站在哪，(人在哪, 可能差几米)，见 work.clear_of_bosses。差得多的不照它说。"""
    from src.kibo.channel.state import Atlas
    here = _here()[1] or (placed[0] if placed and placed[1] < .3 * ABOUT_M else None)
    return here is not None and no_tall_ones(here.region, Atlas.world(here.region, here.x, here.y))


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


def _here():
    """(地图服务, 人在哪)，认不出位置的是 None。"""
    from src.kibo.map_service import MapService
    service = MapService.running()
    here = service and service.state()
    return (service, here) if here and here.fix and here.m_per_px else (service, None)


def _elbow_room(placed=None, moved=0.):
    """旁边的首领不碰的话，(能离开这里几米, 一直在走近的还能再多走几米)。星结界面里没有小地图，走进首领的圈自己不知道，所以先量好；走多快是估的，留两成半。
    placed 是起先问首领时量的 (人在哪, 可能差几米)：现在认不出位置就照它，差的那几米也留出来。都没有的照旧，不多给。
    moved 是刚才什么时候自己挪开过：那以前看的位置不算现在的（刚丢了的，过一秒半才说丢了）。"""
    from src.kibo.channel import work
    here = _here()[1]
    if placed and (here is None or moved and (getattr(here, "fix_at", None) or 0.) < moved):
        here, slack = placed
    else:
        slack = 0.
    if here is None:
        return ROAM_M, 0.
    most = STRAY * (work.boss_edge(here) - slack)
    return min(ROAM_M, max(0., most)), min(ROAM_M, max(0., most - ROAM_M))


def _under_us():
    """特殊奇波的图标就在小地图正中：悬着的时候，它就在脚底下。图标是这几秒里近处看准的才算。"""
    from src.kibo.kibo_marks import is_over
    service, here = _here()
    if here is None:
        return False
    live = [at for mark in service.kibo_marks.marks(here.region) if not is_over(mark) and (at := service.kibo_marks.latest(mark["id"]))]
    return any(math.dist(at, (here.x, here.y)) * here.m_per_px <= UNDER_M for at in live)


def _free_way(here):
    """悬着的往后退、往前挪 GIVE_M 米行不行：返回 "s"、"w"，都不行、看不出来的是空串。
    人有多高不知道，所以往坏里算：这一路（多留一半，坐骑会滑）的地都不比脚下的高，没有任何东西比脚下的地高出来；不进首领的圈、不许飞的地方，洞里不挪。"""
    from functools import partial
    from types import SimpleNamespace
    from src.kibo import caves, game_data, hunt_plan
    from src.tasks import hunt_hands
    from src.tasks.KiboRouteTask import KiboRouteTask
    data = game_data.load(here.region) if here.view is not None else None
    if data is None or data.solids is None or caves.at(here.region, here.x, here.y) is not None:
        return ""
    asked = SimpleNamespace()
    asked._boss_points = partial(KiboRouteTask._boss_points, asked)
    shut, (x, z) = hunt_hands.no_landing(asked, here.region, data, 10.), data.world(here.x, here.y)

    def clear(way):
        return hunt_plan.open_low(data, (x, z), way, GIVE_M * SLIDE) and not any(shut(x + n * math.sin(way), z + n * math.cos(way)) for n in range(1, math.ceil(GIVE_M * SLIDE) + 1))
    return next((key for key, off in (("s", 180.), ("w", 0.)) if clear(math.radians(here.view + off))), "")


def _flat(hands, cards, right=0., level=True):
    """在大世界里把镜头放平，返回看没看准。悬着的低着头按前进是往下扎、按后退是往上升，所以挪以前要先放平。快手只用来转镜头，用完就放下；中途叫停、暂停的抛 Halted。
    right：放平以后再往右转几度；level 是假：早放平过了，只转。"""
    quick, bank = ready(hands, cards)
    with quick as port:
        eyes = Eyes(port, bank)

        def going():
            if why := port.stopped():
                raise Halted(why)

        def look():
            shot = port.shot(port.now() + SETTLE_S, FROZEN_S)
            going()
            return shot and eyes.scene(shot.frame)

        def wait(seconds):
            port.shot(math.inf, seconds)
            going()
        look()                                      # 快手刚拿起来还没有画面，没有画面它不让转
        proven = not level or level_view.level(lambda up: port.turn(0., up), look, wait, 0., eyes.stays)
        going()
        if right:
            look()
            proven = proven and port.turn(right, 0.) == 1.
            going()
    return proven


def _off_mount():
    """骑着挪的每一下以前都问：掉下来了，按 W 是走、按 Ctrl、空格是别的。返回怎么说；还骑着、认不出的是空串。"""
    service, here = _here()
    here = here or service and service.state()      # 这一会儿认不出位置的，骑没骑着照样问得到
    return "你已经不在坐骑上了" if here is not None and getattr(here, "mounted", None) is False else ""


def _give_room(hands, cards):
    """悬在它正上方的，往旁边挪开 GIVE_M 米，它才进得了画面。返回 (为什么没挪, 挪以前人在哪)：没在它上面的是空串；没挪的给用户看，照样试一回。
    2026-12-31 实机 121416：图标离人不到六米，悬着转了五圈，十五秒一眼都没看到它。"""
    if not _under_us():
        return "", None
    if (here := _here()[1]) and _free_way(here):
        hands.say("它就在脚底下，先往旁边挪开一点")
        if _flat(hands, cards) and (here := _here()[1]) and (key := _free_way(here)):          # 放平要两三秒，人在哪、朝哪再问一遍
            if off := _off_mount():
                raise Halted(off + "，没有投。请重新骑上去停在半空，或者站在地上，再点一次。")
            hands.key(key, round(press_seconds(GIVE_M), 2))
            hands.sleep(1.)
            return "", (here, time.time())          # 滑停了以后看的位置才算新的
    return "它就在你正下方，悬在它头顶上看不到它，没有投。请往旁边挪十来米（按 S 往后退一两秒），再来一次。", None


def _port(hands):
    """自己点的、抓特殊的：站位、退路、资料那几样（route_catch.HerePort）。没有这张图的地形、认不出人在哪的是 None：照旧原地试。"""
    from src.kibo import caves, game_data
    from src.tasks import route_catch
    try:
        service, here = _here()
        data = game_data.load(here.region) if here is not None and caves.at(here.region, here.x, here.y) is None else None
        return route_catch.HerePort(hands, here, data, service.kibo_marks) if data is not None and data.solids is not None else None
    except TROUBLE:
        logger.warning("站位没准备好，照旧原地试", exc_info=True)
        return None


def _with_port(port, riding, moved=0.):
    """交给 catch() 的那几样：它在镜头哪边、住着谁；悬着的还有退路。"""
    try:
        return dict(facing=port.start(moved), **port.told(), **(dict(perch=True, glide=port.glide, rise=port.rise) if riding else {}))
    except TROUBLE:
        logger.warning("它在哪边、住着谁没查出来，照旧原地试", exc_info=True)
        return {}


def _restand(port, cards, end):
    try:
        return port.restand(cards, end)
    except TROUBLE:
        logger.warning("换站位的时候出了点错", exc_info=True)
        return "换站位的时候软件出了点错，没有接着挪。"


def errand(hands, ticket="", kibo="", special="", away=False):
    """作业「用星结卡抓眼前这一只」，第一次实机从这里试。ticket 是界面上点了头拿到的凭证，kibo 是只许抓哪种（名字），special 填了就按特殊奇波认。
    away 是用户说自己的奇波已经收好了：停在空中的时候画面上不写它收没收好，不说就不开始。"""
    from src.kibo.channel import work
    from src.kibo.species_index import SPECIES
    from src.tasks import route_catch
    codes = tuple(code for code, row in SPECIES.items() if row[0] == kibo)
    if kibo and not codes:
        return work.Report(False, f"不认识「{kibo}」这种奇波，没有开始。")
    route = hands.task.executor.get_task_by_class_name("KiboRouteTask")
    try:                                            # 凭证只能用一次：都问清楚了、人也站好了，才拿它换卡包
        quick, bank = ready(hands, capture_plan.peek(ticket).listed)
        look = work.twice(hands, hands.look, work.riding, work.riding)
        from src.kibo import guard11
        if why := guard11.waiting("catch"):
            raise work.Halted(why)
        placed = work.clear_of_bosses(hands, look)
        riding = look is not None and work.riding(look) == "空中"
        if riding and not away:
            raise work.Halted("人在空中，看不出自己的奇波收好了没有。它会跟着飞，到时候自己冲上去打，特殊的会被它打死，所以没有开始。请先落到地上，按 Z 把它收回来，走到那只特殊奇波跟前站好，再点一次。")
        if not riding:                              # 骑着坐骑站在地上的先下来：骑着的时候也不写它收没收好，步行一样能投
            _put_away(hands, work.on_foot(hands))
        purse = capture_plan.Purse(ticket, lambda: capture_plan.rules(route.config))
    except Refused as refusal:
        return work.Report(False, str(refusal))
    diary, port, again, restands = play.Diary(work.USER / "captures"), _port(hands) if special else None, True, RESTANDS
    try:
        while True:
            stuck, was = _give_room(hands, purse.offer.listed) if riding and special else ("", None)
            if was:                                 # 自己挪开过：再照旧位置量的，差的要把挪开的算进去
                placed = was[0], GIVE_M * SLIDE
            roam, more = _elbow_room(placed, was[1] if was else 0.)
            given = dict(ways=MANUAL, solo=True, **(_with_port(port, riding, was[1] if was else 0.) if port else {})) if special else {}
            end = start(quick, bank, purse, Target(f"errand:{diary.folder and diary.folder.name}", special=special), codes=codes, diary=diary, riding=riding, low=_low_here(placed), roam=roam, more=more, **given)
            if given.get("perch") and end.restand and end.how == "escaped" and end.back and not (end.thrown or end.stirred):
                here, why = _here()[1], ""
                if restands and not (why := _restand(port, purse.offer.listed, end)):
                    restands, placed = restands - 1, (here or placed and placed[0], route_catch.HOP_M) if here or placed else None          # 挪以前在哪、最多挪开了多远：位置还没认出来的，照它量离首领多远
                    quick, bank = ready(hands, purse.offer.listed)
                    continue
                end = replace(end, why=end.why + why + ("" if "请" in end.why else ADVICE))
                break
            if not (riding and special and end.how == "escaped" and end.back) or end.thrown or end.stirred or end.reached or end.away:
                break
            if not stuck and again:                 # 只有一次。一眼都没看到它：进去以后它才凑到脚底下来的？出来等小地图画回来，再问一眼
                hands.sleep(1.5)
                again = False
                if _under_us():
                    placed = placed and (placed[0], placed[1] + roam + more)          # 里面也许走过
                    quick, bank = ready(hands, purse.offer.listed)
                    continue
            end = replace(end, why=stuck or end.why)
            break
    finally:
        diary.close()
    if special and end.how in ("caught", "gone"):
        _tell_mark(end)
    loose = end.thrown and special and end.how not in ("caught", "gone")
    return work.Report(end.how == "caught", end.why + (f"这一回用掉 {end.thrown} 张卡。" if end.thrown else "") + end.stuck +
                       ("它要是还在附近，今天先别在这里反复打奇波：打起来以后它头上没有标记，软件不一定认得出，可能把它打死。" if loose else ""),
                       {"how": end.how, "thrown": end.thrown, "folder": str(diary.folder or "")})
