"""群落循环的流程：选好的群落轮着打，认出特殊奇波立刻停手，再按设置提醒或捕捉，最后把档位调回去。

这里只决定下一步做什么。看画面、飞、调档、打、投卡都由端口（Port）做，本模块不碰键鼠，也没有任何付费的步骤。
攻击只有一个出口 _hit()：同一拍刚看过画面、三个信号都看清了没有特殊奇波，才打一小段。
状态图、端口怎么接、第一次实机怎么验，见 docs/spec/hunt.md。
"""
from __future__ import annotations

import json
import logging
import os
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from math import ceil, dist, floor, inf
from pathlib import Path
from typing import NamedTuple, Protocol

from . import farm_tally
from .hunt_plan import LOCKED, Meter, clock, leg, span, step
from .records import BEIJING, game_day

TIERS = ("初之星溯", "启之星泉", "跃之星涌", "莹之星洄", "灵之星流", "幽之星洋", "恒之星渊")   # 从低到高，第 1 到 7 档
KINDS = ("异色", "闪光", "星彩", "闪光异色", "闪光星彩")
SOME = "特殊"                          # 看得出是特殊奇波，分不清是哪一种
UNSURE = "?"                           # 这个信号没看清
SCHEMA = 1
ERRORS = 3                             # 端口连着出几次错就不再硬撑
NEAR_M = 50.                           # 离一只说好不管的特殊奇波这么近，就不在那里开打
GONE_M, GONE_S = 30., 6.               # 人离它这么近、接连这么久看清了没有，才算它走了：小地图只照到四十来米，图标还会灭两到四秒（2026-12-31 实机）
FLEES = 2                               # 跑不开就传送走；连传送也走不成的，这么多回就收工
CHASED, HANDS = "chased", "hands"       # 没跑开的两种缘故（Result.value）：真有谁追着打，两样凭据都有；手用不了，note 写着为什么。别的都是说不准
UNSURE_RUN = "没看清旁边是不是还有奇波在追"
FIGHT_BACK = True                       # 挨打了当场还手，特殊奇波除外（主人 2026-12-30：「挨打了就要还击不然会死，除了特殊奇波」）。端口说得出挨没挨打（guards）的才照办。填假就回到老样子：先跑开，跑不开传送走
HIT = "hit"                             # 做到一半挨打了（Result.value）：这件事先放下，还了手从头做
GUARD_S, GUARD_FELL_S = 60., 20.        # 还手一回最多打这么久；最近这么久还倒下过一只的接着打
JUDGE_S, SURE_LOSS = 8., .9             # 还手打了这么久一只都没倒的，算一算照这样谁先倒：我撑到下限的时间，不到打掉它还要的时间的这么多，就趁血还多走开
SPARE = .05                             # 还手的时候，剩的血比最近十秒掉的多不出这么多，就走：开大地图、点传送那几秒还在挨打，等掉到下限才走，咬得狠的来不及
GUARDS, AGAIN_IN_S, FED_S = 3, 20., 30.          # 刚打完这么久以内又挨打的算同一阵，一阵最多还手几回；刚打过、没打成，这么久以内不再硬拼，直接走
REFUSED = "先脱战"                       # 换不了等级、多半是在挨打：tier.CHASED 里有这几个字；游戏那句「战斗中」一闪就过、没看到的，说点不动的那一句里也有
NOT_YET = "这一档还没解锁"               # 游戏说换不了的缘故里有这几个字
LEVEL_SAYS = "世界等级："                # 他选的那一级打不了、换了一级打，这样开头：端口照弹（HuntPort.notify），界面也另弹一条（ui_state.HUNT_ALONE）
MAYBE_S = 2.                            # 要传送走了，这一眼却没看清有没有特殊奇波：最多再看这么久。放哨的看满一秒才说准
SPOT_S = 25., 12., 12.      # 一处最多耗这么久：开头这么多秒，每只再加这么多；最近这么久还倒下过一只的接着打
WEARS_S, WEARS_MORE_S = 12., 25.          # 到了上面那个数还没打倒，可单子上的那只最近这么久以内还真掉过血：接着打，最多再多这么久。20261231_102056 第 9 场，一只从八成打到一成二，说「打了太久」走了。WEARS_S 填 0 就是老样子
UNSEEN_LOOKS, UNSEEN_S = 3, 20.          # 打到一半没拿到新画面的时候，不算「认不出战斗画面」：真看过这么多眼都认不出才算；一直没有新画面的，最多等这么久。UNSEEN_LOOKS 填 0 就是老样子
MAKE_UP_FIGHT_S = 15.        # 回去补一处，打的那一会儿估这么久
LATER_S = 120.               # 到了要比后面最早到点的那处多等这么久才重生的：先去后面，这一处等转完这一圈再来
MAKE_UP, MAKE_UP_S, MAKE_UP_LAP_S = True, 12., 470.          # 这一圈里没打够的几处，转完以前再去一回（填假就是老样子：等下一圈）
MAKE_UP_MORE_S = 40.         # 赶不回去接上重生、可一只都没打着的，一圈里为它们最多多花这么久。以前一定回去：网络卡、一圈已经超过十分钟的时候越回越多（20261231_222744 一圈从 12 分钟拖到 23 分钟，回去的 34 回里 27 回一只没有）。填 inf 就是老样子
FROM_VISIT = True         # 几时该回来，从去过那一处算起，不管有没有漏（主人 2026-12-31：「去过的刷新点后开始10分钟倒计时，不管有没有漏」）：打倒过的照记着的末一只倒下算，一只都没打着的照开始找它们的那一刻算。以前照走开的那一刻算，转圈找漏掉的那几秒、几十秒都白搭进去；一只都没打着的五分钟后就再来。不能照头一只算：后几只会在打着的时候冒出来，打着的时候小地图不画图标，正好是特殊的就会打到（2100 场 31 场，照末一只算 0 场）。填假就是老样子
LAST_S = 3.              # 照末一只算的再晚这么久：重生自己晚零到六秒、小地图图标还要晚几秒才亮，偶尔还记漏了最后一只（240 场里 5 场晚一秒以上）。以前从走开算，本来就晚这三秒上下。加上站着看的六秒正好九秒：漏记四秒的，2100 场误伤 0 场（老样子 4 场，只加两秒的 13 场）
SLOWER = 1.8             # 头一圈没量过，照估计乘这么多倍（17 处估 332 秒、真忙 591 秒）
LESS, WORTH, STOOD_S = 3, 1.03, 10.          # 任何时候最多比开头少去这么多处（主人 2026-12-30）；少去一处，每小时真能多打这么多倍才先不去；一圈里站着等重生超过这么多秒的才算等过。LESS 填 0 就是一处都不减
BLANK_LAPS, LOOK_LAPS = 3, 5   # 连着这么多圈一只都没打到的先不去；放下的过这么多圈再去试一次
AGAIN_S = 60.                          # 处理完一只，在原地再看有没有别的：不管多慢，最多这么久
STALL_S = 3.                           # 两眼之间隔了这么久，是电脑或者画面卡住了：没在看，不能算「看不清」，也不算在打。平时最多两秒看一眼
STRAYS = 3                              # 瞄着的时候他切走了：同一只最多白送这么多回
SOON_S = 45.                            # 离重生这么近的时候打倒的，算这一处的
BACK_S = 90.                            # 等重生的时候没打成的，离重生还有这么久以内就回去接着等，不走
KEPT_PROVEN = True                      # 调高世界等级以后特殊奇波还在，实机看清了：星彩长尾啾，第 2 档调到第 6 档，标着的还是同一只（2026-12-25）。所以不再问「请你看着」，直接调；不见了照旧记账，以后不先调高
READ_S = 90.                           # 开头看世界等级，没读成的话几回加起来最多花这么久。中间回过大世界、关过窗口的接着算，跑开甩掉奇波用的不算
SAME_M = 15.                           # 大地图上两个标记离这么近，当同一只
ALONE = True                           # 没人看着也接着打（hunt.md「没人看着也接着打」）：血少了自己传送回满，全队倒下自己复苏，问了没人答照最稳的办。端口做得到（heals）、说得出他在不在（attended）的才照办。填假就回到老样子：停下来一直等人
FULL_HP, FULL_LOOKS, HEAL_S = .8, 2, 60.          # 落了地，连着这么多眼读到这么多血才算回满；最多等这么久。实机四回都是一传送就满，25 秒内读得到
LOW_S, LOW_TIMES = 1200., 3            # 这么久以内血低了这么多回：这一级打着太吃力，调低一级；已经最低的，那一处今天不去了
WIPED_S, WIPES = 3600., 3              # 这么久以内全队倒下两回就调低一级，倒下这么多回就收尾
SPENT = 3                              # 这样放下了这么多处，就收尾：再去别处多半也一样
FIRM = "firm"                          # 没能复苏，人就停在那一屏上：点不动，或者不该点（Result.value）。别的缘故（助手断了、按了暂停）说不准站没站起来，再看一眼
LYING_S = 10.                          # 复苏断在半路、画面又像大世界的，最多等这么久看清血；停过又接着来的，先看一眼血也最多这么久
DUE_MOST_S = 3600.                     # 跨趟记着的重生时刻，比这还远的不信
SWAP_S, AWAY_CLEAR_S = 300., 20.             # 过了凌晨 4 点这么久，昨天那只特殊奇波才可能算换掉了；还要接连这么久看得清清楚楚、没有它
IDLE_S, IDLE_AGAIN_S = 600., 15.       # 问了他，这么久没人答、他又不在，就替他答；到点的时候他在，隔这么久再看一回他还在不在
NOBODY = "没人答："                     # 替他答的那几句这样开头：端口照弹，界面也另弹一条（和 LEVEL_SAYS 一样）
# 没人答的时候替他答什么，为什么见 hunt.md 那张表。yours、there、page 不在里面，另有办法；keep 自己有时限
UNANSWERED = {"explain": "先不了", "level": "先不打", "off": "还在，或者不知道", "switch": "不切，就在这一档处理",
              "sweep": "不扫了，直接刷", "leftover": "照样开始", "newday": "接着刷", "vanished": "知道了，接着刷"}

logger = logging.getLogger(__name__)
ROTATE = ("travel", "rest", "watch", "fight")          # 只有这几段算「在刷」，计入用时
BUSY = ("travel", "watch", "fight", "leave")           # 一圈忙了多久算这几段；等重生的不算
BEFORE = ("read", "marks", "lower")                    # 还没开刷。这时候冒出特殊奇波也要先管它，别急着调档
STILL = ("check", "ask", "paused", "clean", "done")    # 这几段里按暂停没有意义
HIDDEN = "碰过它以后看不到它了，说不准是走了，还是变成了敌人、头上没有标记"
DRAWN = "刚才打架时看到的它，走回来看不到了，说不准是走了，还是被带进来打、头上没有标记"
DEN = "den"                             # 没到那一处的缘故（Result.value）：在山洞里，接连几回没飞成，这一趟都不去了
BEYOND = "beyond"                       # 找过了，它在很远的地方，不在这一带（Result.note）：不叫人，接着打
NO_CAVE = "剩下的几处都在山洞里，飞不进去，没有地方可以打了"
NOWHERE = "能打的几处旁边都有还没处理完的特殊奇波，没有地方可以打了"
OLD = "碰到今天早先标过的那只"
BROKEN, GLITCH = "软件出了错", "软件刚才出了点错，已经停手"            # 界面照 BROKEN 开头这几个字认出是真出了错，不是打完了
BESIDE = "旁边还有一只特殊奇波，现在看不到它的标记，先跑开一次，再回来找它"
# 每件要花时间的事：(最多等几秒, 一共试几次)。都是建议值，实机后再改
JOBS = {"read_tier": (60., 3), "set_tier": (60., 3), "go": (240., 2), "retreat": (40., 2), "locate": (40., 2),
        "escape": (300., 1), "heal": (180., 2), "throw": (300., 1), "revive": (90., 2), "reconnect": (900., 1), "dismiss": (15., 2), "home": (40., 2),
        "undress": (420., 2)}
# 画面不对时：(找端口做什么, 告诉用户什么, 没弄好时说什么)
FIXES = {"down": ("revive", "角色倒下了，先复活", "角色倒下了，没能自己复活"),
         "lost": ("reconnect", "掉线了，先重新进游戏", "掉线以后没能回到游戏"),
         "popup": ("dismiss", "有个窗口挡着，先看能不能关", "有个窗口我不敢替你点，请你看一眼，处理好以后再点继续"),
         "other": ("home", "现在不在大世界，先回去", "没认出现在是什么画面，请回到大世界，再点继续"),
         "hit": ("escape", "这个画面关不掉，角色在挨打，先传送走", "有个画面关不掉，角色在挨打，也没能传送走。请你看一眼，处理好以后再点继续")}


def tier_number(text):
    """大地图左上角按钮上的字 → 第几档。认错一个字也行，头尾两个字指向不同的档就不猜。"""
    name = "".join(ch for ch in str(text or "") if "\u4e00" <= ch <= "\u9fff")
    found = [n for n, tier in enumerate(TIERS, 1) if tier in name] or [
        n for n, tier in enumerate(TIERS, 1) if len(name) == 4 and (tier[0] == name[0] or tier[-1] == name[-1])]
    return found[0] if len(found) == 1 else None


# ---- 端口：外面要提供的能力 ----

@dataclass(frozen=True)
class Look:
    """一眼看到的东西。没看清的填「?」或 None，不许猜成没有。"""
    frame: float                       # 这张画面是什么时候截的，和 now() 同一个钟
    minimap: str = ""                  # 小地图圆里的特殊标记：空是看清了没有；五种名字之一；SOME；UNSURE
    guide: str = ""                    # 屏幕边上的引导，同上
    head: str = ""                     # 头顶标记，同上
    edge: int | None = 0               # 小地图圆边上有几个特殊箭头（指着别处的）；None 是没看清
    place: tuple | None = None         # 眼前这只大概在哪（世界米），看不出就 None
    scene: str = "world"               # world 大世界、page 我们自己打开的页面或加载、down、lost、popup、user 用户在操作、other
    fighting: bool | None = False
    hp: float | None = 1.              # 正在打的那个人的血量，0 到 1；队伍打不下去了填 0
    targets: int | None = 0            # 面前还站着几只认准的普通目标；None 没认准
    counted: tuple | None = None       # (第几场, 这一场打倒了几只, 一共看到过几只)。端口自己数着的才填，不填就照 targets 少了几只算
    why: str = ""                      # 打不下去（targets 填 None）或者要停下等人（scene 填 user）的缘故，直接给用户看
    hurt: bool = False                 # 这一场打着过没有：要打的掉过血，或者倒过
    high: bool = False                 # 打不下去是因为它们飞得太高，近战够不着
    empty: bool = False                # 转了一圈又一圈，一只都没看到（why 也会写着没打成）
    enough: bool = False               # 这一处该有的只数打够了，这会儿打的是旁边多出来的
    old: bool = False                  # 眼前这只今天开刷之前就标过，不是刷出来的
    new: bool = False                  # 说过先不管的那几只以外的，或者说不准是不是：不能当成说好不管的
    took: float = 0.                   # 为了看清是不是先不管的那只，这一眼特意多看了几秒：不是卡住
    faint: bool = False                # 说有一只，只凭头上像写着那行字，一眼都没看清楚，那以后也没再挥过刀
    hit: str = ""                      # 自己正在挨打，凭哪一样说的（battle/blows.py）。画面说在打（fighting）、旁边有血条都不算：可能是别人在打
    wary: bool = False                 # 像是刚挨了一下，还没看准：早点再看一眼
    drain: float = 0.                  # 在场的这一位最近十秒掉了几成血
    worn: float = 0.                   # 上回打倒一只以后（还没倒过的从头算），一共打掉了几成血
    wears: float | None = None         # 要打的那只最近一次真掉血是多少秒以前（血低下去站住了才算，旁边别种的不算）；没掉过、不知道的是 None
    rough: bool = False                # place 是照人站的地方写的：只看到头上那行字，它就在旁边，差几米说不准。以后看准了再改
    brink: bool = False                # 说有一只，只凭它在小地图边上露了个方向，或者一百米开外的浮标：它可能在几百米外。端口说不出的填假

    @property
    def found(self):
        """三个信号命中一个就算。能说出是哪一种的优先。"""
        hits = [s for s in (self.head, self.guide, self.minimap) if s and s != UNSURE]
        return next((s for s in hits if s in KINDS), SOME if hits else "")

    @property
    def clear(self):
        """三个信号都看清了、都没有，才算没有。"""
        return self.minimap == self.guide == self.head == "" and self.edge is not None


@dataclass(frozen=True)
class Result:
    ok: bool
    value: object = None
    note: str = ""                     # set_tier 用 cooling（冷却，value 是还要等几秒）、locked（没解锁），read_tier 用 unseen（大地图左上角没有等级）；别的是给用户看的缘故
    # throw 的 value 是 capture_hands.Outcome 的每一样，任务已经停了的多一样 over，换一档再抓也许行的多一样 poor；没能动手的 ok 是假，value 填 untouched
    seen: bool = False                 # retreat 的路上看准过一只特殊奇波，成没成都要说：跑完那一眼多半又看不到了
    faint: bool = False                # 路上看准的那只，也只凭头上那行字、一眼都没看清楚（Look.faint）


@dataclass(frozen=True)
class Question:
    key: str
    text: str
    options: tuple


class Port(Protocol):
    """每一项的输入输出和怎么算成功，写在 docs/spec/hunt.md。"""
    def now(self) -> float: ...
    def look(self) -> Look: ...
    def strike(self) -> None: ...      # 打一小段（不超过 0.3 秒），只打锁定的普通目标
    def cease(self) -> None: ...       # 立刻停手：攻击、手上正做的事、我方奇波
    def release(self) -> None: ...     # 松开全部按键
    def start(self, name: str, **args) -> None: ...    # 开始 JOBS 里的一件事，自动取代上一件
    def poll(self) -> Result | None: ...               # 还在做返回 None
    def weigh(self, high: int) -> tuple: ...           # 调到第 high 档再抓，(把握还够不够, 两边的好处坏处一句话)。流程只说那句话：算的比画面写的低，不拿它决定调不调
    def over(self, target: str, place) -> None: ...    # 用户自己把它抓到了：用卡的账上，同一处以后再出来的从头数；那里的标记写明抓到了
    def peek(self) -> Look | None: ...                 # 停着等用户的时候看一眼：只看，不碰键鼠，也不算流程看过了。暂停着看不了的是 None。没有这一样的端口就不看
    # heals 是真的端口另外会做 heal：传送到离 place 最近的传送点，站着；revive 会自己点「复苏」。attended(秒数)：最近这么久他是不是在看着、在操作
    # 下面几样只有 guards 是真的端口要有（挨打就还手）：whereabouts() 人在哪；safe() 是不是骑着坐骑、在传送点旁边；his_turn() 他是不是正自己操作着；rile() 正打着的这一场里挨了咬，单子外的也还手
    def rested(self) -> float: ...                     # 用自己的桌面：他切到别的窗口去、端口停着等他，一共等了几秒。没有这一样的端口就当没等过
    def notify(self, text: str) -> None: ...
    def ask(self, question: Question) -> None: ...     # 用户选了以后调 HuntLoop.reply()
    def save(self, doc: dict) -> None: ...             # 存检查点；返回时必须已经写到盘上


@dataclass(frozen=True)
class Rules:
    """用户的设置。默认都往保守里取。"""
    risk_ok: bool = False              # 勾过「我已了解键鼠模拟的封号风险」
    explained: bool = False            # 看过第一次使用的说明
    swept: bool | None = None          # 今天凌晨 4 点后两张图扫过没有；None 是查不到
    leftover: int = 0                  # 今天发现了还没抓的特殊奇波
    on_special: str = "remind"         # remind 只提醒，capture 自动捕捉
    after: str = "stop"                # 处理完一只以后：stop 停，continue 接着刷
    tiers: bool = True                 # 要不要动大世界档位。新号还没有这个功能的写假：不读也不调
    low: int | None = None             # 刷的时候用第几档，写了就照它；没解锁的用能选的最高档。None 用计划里定的，默认是能选的最低档
    high: int | None = None            # 抓的时候用第几档；None 用能选的最高档
    raise_first: bool = True           # 先调高再抓：等级、潜能上限都高。自己抓的，画面上写的把握太小就调回打的那一档再抓一次
    hp_floor: float = .35
    hours: float = 3.                  # 最多刷多久
    waits: bool = False                # 挂机单子上选了「停下来等我」：手上有一只特殊奇波的时候问的，不设时限，一直等他来；全队倒下站起来以后也接着等，不替他答「先不管它」
    wary: bool = False                 # 不知道队伍几级（外服看不了角色）：世界等级也不知道的，先问一句再打
    hands_off: bool = False            # 外服：单子上不动世界等级的，上回调低了、没调回去的也不去翻地图，只说一声请他自己看。国服照旧替他调


@dataclass(frozen=True)
class Limits:
    """各处等多久（秒）、几次就停。都是建议值，实机后再改。"""
    beat: float = .2                   # 看信号、开打时多久看一眼
    beat_go: float = 1.
    beat_rest: float = 2.
    fresh: float = .35                 # 画面超过这么旧，不能拿来决定开打
    settle: float = 2.                 # 开打前要连续这么久看清没有特殊奇波：信号会比奇波晚出来一会儿
    hush: float = .3                   # 端口说来的路上一路看清了、眼前的本来就在这里（soon）：只要这么久。以前每一处落地都干等两秒，一圈白等半分钟（20261229_192440）。说一只都没有的不照这个：锁定刚亮、数还没出来，就当没有走了（20261229_194224 第 1 场）
    blur: float = 1.5                  # 中间糊一下不超过这么久，不算断；糊的那一眼照样不打
    watch: float = 20.                 # 到了以后一直看不清，最多等多久
    unsure: float = 5.                 # 打到一半一直看不清，多久就撤
    grace: float = 60.                 # 刚到点还没重生，再等多久
    fight: float = 150.                # 一群最多打多久
    brisk: float = 40.                 # 到了上面那个数，最近这么久还倒下过一只的，接着打：主人 2026-12-28「宁愿错杀也不要漏杀」。填 0 就是老样子
    fight_max: float = 300.
    retry: float = 300.                # 跳过的群落隔多久再来
    confirm: float = 8.                # 连续这么久看清没有它，才算不在了
    confirm_max: float = 40.
    linger: float = 10.                # 抓走以后标记可能还会留一会儿，过了这么久还在才算另一只
    cooling: float = 60.               # 调档冷却没写要多久时，隔多久再试
    coolings: int = 10
    skips: int = 3                     # 连续几处没打成就停
    downs: int = 2                     # 连续倒下几次就停
    fixes: int = 3                     # 同一处同一种岔子最多处理几次
    halves: int = 2                    # 档位只读到一半的，最多再读几次
    rounds: int = 3                    # 一只特殊奇波最多走回去抓几回。用几张卡由卡包管（capture_plan.Purse）
    keep: float = 300.                 # 收尾时问「世界等级调不调回去」，这么久没人答就照「先不调」收场
    peek: float = 3.                   # 停着等用户来抓的时候，隔多久看一眼他的角色
    calm: float = 40.                  # 碰过的那只看不到标记，等它消了气、标记又冒出来，最多等这么久再去问用户。真的要多久没量过


class Share(NamedTuple):
    """单子上一系自己的账，给界面、给说话用。"""
    name: str                          # 「苗鸡一系」
    spots: int                         # 轮着去的有几处是它的
    kills: int                         # 打倒了几只
    about: bool                        # 有一处和别的系住在一起，那里打倒的是照平均几只分的
    found: int                         # 在它那几处出过几只特殊奇波。说不准是哪一系的不算在里面，一共几只看 HuntLoop.found
    per_hour: float                    # 预计每小时打几只
    mean_s: float                      # 预计平均多久出一只特殊奇波

    @property
    def ahead(self):
        few = f"每小时约打 {self.per_hour:.{0 if self.per_hour >= 10 else 1}f} 只"
        return few + (f"、约 {span(self.mean_s)}出一只" if self.mean_s < inf else "、照概率表出不了特殊奇波")


@dataclass
class _Job:
    name: str
    args: dict
    started: float
    tries: int = 1
    coolings: int = 0
    wait_until: float = 0.


class _Held(NamedTuple):
    """挨打以前正做到哪一步，还完手照样接着来。"""
    phase: str
    at: float
    marks: tuple                       # _since、_good_at、_read_at、_again_at：打的那一会儿不算在里面
    after: tuple | None
    job: _Job | None                   # 只留着「还在冷却，等着再试」的那种，别的从头做


class Store:
    """检查点存成一个小文件：先写旁边的临时文件再换过去，断电也不会剩半截。"""
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
            return doc if isinstance(doc, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, doc):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_suffix(".part")
        with open(part, "w", encoding="utf-8", newline="\n") as out:
            json.dump(doc, out, ensure_ascii=False, indent=1)
            out.flush()
            os.fsync(out.fileno())
        os.replace(part, self.path)


# ---- 不许开打的地方：跑图路上碰过的特殊奇波也写进同一本账 ----

def till_four(now):
    """封到下一次凌晨 4 点；快到 4 点了的至少封一个小时，够它消了气、标记又冒出来。"""
    return max(now + 3600., now + 86400. - (now + 14400.) % 86400.)


def is_off(path, region, place, now):
    """那里是不是早就封着。"""
    return any(_there(row, region, place) for row in _ledger_at(path, now)[1]["off"])


def shut_off(path, region, place, now):
    """跑图路上碰过一只特殊奇波：那里到下一次凌晨 4 点不许开打。写到盘上了才返回真。早就封着的不重复写，也是真。"""
    try:
        Path(path).read_bytes()                              # 文件在、只是这会儿读不了的，不能当成空的盖掉：里面有没跑完的进度、没调回去的档位
    except FileNotFoundError:
        pass
    except OSError:
        return False
    doc, ledger = _ledger_at(path, now)
    if any(_there(row, region, place) for row in ledger["off"]):
        return True
    ledger["off"].append({"region": region, "place": list(place), "until": till_four(now)})
    return _keep(path, doc, ledger)


def open_up(path, region, place, now):
    """划掉那里的。写不上返回假，那就还封着。"""
    doc, ledger = _ledger_at(path, now)
    left = [row for row in ledger["off"] if not _there(row, region, place)]
    if len(left) == len(ledger["off"]):
        return True
    ledger["off"] = left
    return _keep(path, doc, ledger)


def owed(path):
    """换过世界等级、账上还没换回去的：{哪张图: 原来是第几档}。只读，界面要说给他听的时候用。"""
    return {region: row["original"] for region, row in _ledger_at(path, 0.)[1]["restore"].items()}


def _there(row, region, place):
    return row["region"] == region and dist(row["place"], place) <= SAME_M


def _ledger_at(path, now):
    doc = Store(path).load()
    doc = doc if doc.get("schema") == SCHEMA else {}
    return doc, HuntLoop._ledger(doc.get("ledger"), now)


def _keep(path, doc, ledger):
    try:
        Store(path).save({**doc, "schema": SCHEMA, "ledger": ledger})
        return True
    except OSError:
        logger.warning("不许开打的地方没写进账里", exc_info=True)
        return False


# ---- 流程 ----

class HuntLoop:
    """用法：loop = HuntLoop(plan, port, rules, saved=Store(...).load())；
    反复 wait = loop.step()，等 wait 秒再来，返回 None 就是结束了。reply、stop、pause、resume 可以从界面线程调。"""

    def __init__(self, plan, port, rules=Rules(), *, saved=None, limits=Limits()):
        self.plan, self.port, self.rules, self.limits = plan, port, rules, limits
        doc = saved if isinstance(saved, dict) and saved.get("schema") == SCHEMA else {}
        self.ledger = self._ledger(doc.get("ledger"), port.now())
        self.run, self.meter, self.parts = self._resume(doc.get("run"), self.day_of(port.now()))       # parts：不止一系的，一系一份账，照平均分的会带小数
        self.tour = plan.without(self.run["out"])            # 去掉先不去的那几处，这会儿真在转的
        self.phase, self.question, self.message = "check", None, ""
        self.errors, self.trouble = 0, ""                    # 端口抛过几次异常、最近一次是什么
        self._missing = None                                 # 停着等他的时候，过了凌晨 4 点看清楚没有它了：(手上那只, 头一眼, 最近一眼)
        self.alarm, self._seen, self._peeked = "", "", 0.    # 停着等用户的时候，他的角色出了什么事（给界面看的一句话）；上一眼看到的，连着两眼一样才算；几时看的
        self.tier = self.low = self.high = None              # 现在第几档（None 没读过）、刷的档位、抓的档位
        self._swept = rules.swept is True
        self.restore_only = False
        self._passed, self._answer, self._checked = set(self.run["passed"]), None, False
        self._quit, self._hold, self._gone, self._held_at = 0, False, "", 0
        self._why, self._options = "你按了停止", ()           # 为什么要停；上一次看清的、能选的几档
        self._inferred = False                               # 上面那几档不是看来的：点了他选的那一档说没解锁，只知道现在这一档能用
        self._unreached = False                              # 他选的最低那一级没能换过去，能选的里头也没看到它：在打得了的那一级打，别停下
        self._dens = set()                                   # 飞不进去的山洞：里面那几处这一趟都不去
        self._balk, self._stuck, self._told = "", "", set()  # 上一次没读成、没调成档位的缘故；抓到一半被打断时画面停在哪；哪几处说过今天不去
        self._doing, self._fixing, self._fixes = None, None, Counter()
        self._cleaning, self._keep, self._retreated, self._tried, self._undressed, self._last_thing = "", False, False, False, False, False
        self._read_afresh()
        self._as_is = ""                                     # 没看到世界等级、照现在的等级打的，他选的那一级没解锁的，这样说
        self._half = 0                                       # 只读到现在是第几档、没看到能选哪几档，连着几次了
        self._skips, self._blocked, self._arrows, self._no_marks, self._begun = 0, 0, None, False, False
        self._hurt, self._weak, self._got = False, 0, 0      # 这一处打着过没有；连着几处打着了、没打倒；这一处打倒了几只
        self._fled, self._pinned = 0, False                  # 这一回连传送也没走成，连着几次了；跑不开、说不准甩开没有，正要传送走
        self._bled, self._there = False, False               # 传送走的时候血太少，到了要停下叫人；这一回是从那一处旁边走的
        self._back, self._struck, self._hit_at, self._fed_at = None, False, -inf, -inf          # 还手、躲开以前正做到哪一步；路上做着事的时候挨了打；最近一回挨打、最近一回没打成，各是什么时候
        self._worn_at = None                                 # 还手的时候，眼前这一只从什么时候起开始掉血
        self._bouts, self._bout_at, self._guarded = 0, -inf, (None, 0)          # 这一阵还手几回了、最近一回是什么时候；(还手的是第几场, 打倒了几只)
        self._his, self._call, self._words = False, None, ""                  # 停着的这一回是不是他自己按的；停着的时候挨了打，要动手的那一眼；停下来时说的话
        self._refused, self._soon = False, False             # 游戏说正在打、换不了等级，为它还过手了；停着等人的时候，像是挨了一下，早点再看一眼
        self._outs, self._parked, self._shoved = 0, None, False               # 收尾时为挨打传送走几回了；最后停到安全的地方没有（没试过是 None，用不着动的是空串）；关不掉的画面，为它传送走过了
        self._shaken = False                                 # 游戏说「战斗中」不让换等级，为这个传送走过一次了
        self._parting = ""                                   # 收尾时也碰上了：go 正要传送走，moved 传走了，stuck 没传成。一趟只传一回
        self._from_key, self._carried = "", False            # 这一回是从哪一处走开的；已经传送到传送点站着了，不用再传一回
        self._heal_key, self._heal_to, self._healed, self._heal_at, self._brims = "", "travel", False, None, 0          # 血是在哪一处低的；回满以后接着做哪一步；传送过没有；从几时开始等血；连着几眼是满的
        self._filling = False                                # 传送以后读到过血没有：一眼都没读到的，不能说成没回满
        self._owes = ""                                      # 血还没回满就停下了：正在回血（heal）、正要走开（leave）。接着来先看一眼血
        self._eased = None                                   # 打不过、正要调低一级：原来在第几级、原来的 cap 和那句话、哪一处、为什么。没调成的照它退回去
        self._lying = None                                   # 复苏断在半路，还不知道站起来没有：从几时起
        self._alone_at = inf                                 # 这一问几时起可以替他答
        self._high = 0                                       # 从上一回打成到现在，有几处是飞得太高、够不着
        self._early = None                                   # 没到重生的时候就打起来的，记着原来几时重生
        self._bare, self._put_off = set(), set()             # 其中一只都没打着的；还没到重生的时候、先放着的
        self._warded = 0                                     # 还手的时候，在这一处跟前打倒了几只：多半就是它的
        self._nagged = -inf                                  # 他按着暂停、角色在挨打，上一回说是几时
        self._dear, self._strayed, self._late = False, 0., set()         # 正在补的这一处是不是赶不回去、照样去的；这一圈为这样的一共花了几秒（MAKE_UP_MORE_S）；这一圈先放着的、回去才打着的几处
        self._owed, self._making, self._back_to = [], False, None                # 这一圈没打够的几处（第几处），转完以前再去一回；是不是正在补；补完接着去第几处，空的是这一圈转完了
        self._failed = {}                                    # 要打的就在眼前、上次却没打成的几处，几时可以再去试：在等的是再试一次的时候，不是重生
        self._unstruck = set()                               # 几时再去照「到过那里」算的几处：上回一只都没打着，不是真的重生
        self._warm = None                                    # 这一回等着的时候打倒过几只，数已经清零了的是哪一处
        self._here_at = None                                 # 这一回是什么时候到了、开始找它们的
        self._start = self._after = self._was = None
        self._bout, self._felled = None, 0                   # 端口说的第几场、数到打倒了几只
        self._asked_at = 0.                                  # 上一次提问是什么时候
        self._low = 0                                        # 还没开打，连着几眼血都太少
        self._last, self._frame, self._fresh = None, 0., False
        self._murky, self._unfed = 0, 0.                     # 打着的时候，接连几眼有新画面却认不出；接连多久没有新画面
        self._since = self._clear_since = self._clear_at = self._good_at = None     # 这一段从何时开始、看清了多久
        self._fell = -inf
        self._falls = []                                     # 这一处这一回打倒的几只，各是什么时候倒的
        self._rested = self._again_at = 0.
        self._rest()                                         # 以前等掉的，不算到这一趟头上
        for i, key in enumerate(key for key in self.run["out"] if key not in plan.later):          # 以前的检查点没记过几圈再去试
            self.run["away"].setdefault(key, LOOK_LAPS + i)
        going = {s.key for s in self.tour.spots}
        if self._full(going):                                # 以前减掉了不止 LESS 处的，接着做以前先补回来
            self._take(going)
        self._due_from_before()

    def _rest(self) -> float:
        """上回问过以后，端口又停着等了他几秒。等他的时间不算在刷、不算一圈的用时，也不算「多久没看清」。几时重生照旧，那是游戏里的钟。
        「看清了多久没有特殊奇波」从头数：他走开的时候谁也没看着。"""
        total = getattr(self.port, "rested", float)()
        more, self._rested = max(0., total - self._rested), total
        if more:
            self._since, self._good_at, self._read_at, self._again_at = (at and at + more for at in (self._since, self._good_at, self._read_at, self._again_at))
            self._clear_since = self._clear_at = None
        return more

    @staticmethod
    def _ledger(saved, now):
        """跨次保存的账：先调高再抓行不行、哪张图的档位还没调回去、今天哪几个地方不许开打。残缺的那一条当没有。"""
        saved = saved if isinstance(saved, dict) else {}
        restore = saved.get("restore") if isinstance(saved.get("restore"), dict) else {}
        off = saved.get("off") if isinstance(saved.get("off"), list) else []
        return {"raise": saved.get("raise") if saved.get("raise") in ("kept", "vanished") else "unknown",
                "off": [row for row in off if isinstance(row, dict) and type(row.get("region")) is str and isinstance(row.get("place"), list)
                        and len(row["place"]) == 2 and all(type(v) in (int, float) for v in (*row["place"], row.get("until"))) and row["until"] > now],
                "restore": {region: row for region, row in restore.items() if isinstance(row, dict)
                            and row.get("original") in range(1, len(TIERS) + 1) and isinstance(row.get("ours"), list)},
                "due": {key: at for key, at in (saved["due"].items() if isinstance(saved.get("due"), dict) else ()) if type(at) in (int, float) and now < at <= now + DUE_MOST_S}}

    def _due_from_before(self):
        """上一趟刚打过的几处，几时重生还记着：从已经重生的那一处起，都没有就从最早重生的起。以前每一趟都从头一处打，三处都还空着就收工了（2027-01-01，循环的单子第 2 遍）。"""
        kept, now = self.ledger["due"], self.port.now()
        keys = [s.key for s in self.plan.spots]
        if self.run["due"] or not (due := {key: kept[key] for key in keys if key in kept}):
            return
        self.run["due"] = due
        ready = [k for k, key in enumerate(keys) if key not in (*due, *self.run["out"]) and not self._shut(self.plan.spots[k])]
        later = [k for k, key in enumerate(keys) if key in due and key not in self.run["out"] and not self._shut(self.plan.spots[k])]
        if ready or later:
            last = max(due, key=due.get)                     # 最晚重生的就是最后打的那一处：从它后面接着转
            first = keys.index(last) + 1
            self.run["index"] = min(ready, key=lambda k: (k - first) % len(keys)) if ready else min(later, key=lambda k: due[keys[k]])
            self.run["spot"] = keys[self.run["index"]]

    def _resume(self, saved, today):
        """同一份计划、同一个游戏日、打多久也没改过，才接着做；存的东西对不上就从头来，不带着半截的数往下走。时长改短了再开还接着算以前的，一开始就到时间了。"""
        parts = [Meter() for _ in self.plan.lines] if len(self.plan.lines) > 1 else []
        fresh = {"plan": self.plan.signature, "day": today, "hours": float(self.rules.hours), "index": 0, "spot": self.plan.spots[0].key, "due": {}, "visited": [], "trialed": 0, "passed": [],
                 "meter": asdict(Meter()), "parts": [], "downs": 0, "special": None, "known": None, "left": [], "placed": [], "caught": 0, "found": [], "rounds": 0, "cards": 0,
                 "met": 0, "bare": [],                      # 碰到过几只早先标过的；这一趟走到跟前看清过、没有特殊奇波的几处
                 "lap": None, "here": 0., "last": None, "pace": 1., "took": {}, "out": [*self.plan.later], "size": 0, "stood": {},         # 这一圈忙了几秒，头一程还没走完的是空的；这一处花了几秒；上一圈忙了几秒、是估计的几倍；最近两回各处花了几秒；先不去的几处；上一圈几处；上回走的时候各处还剩几只站着
                 "plain": {}, "wait": 0., "whole": 0., "blank": {}, "away": {},          # 哪几处去、哪几处先不去照这几样算：最近两回各处花了几秒，补打的不算，没打成的照平常该花的；这一圈站着等了几秒；上一圈站着等过的，连等带忙几秒（没等过是 0）；连着几圈一只都没打到；放下的还要过几圈再去试
                 "lows": [], "wipes": [], "spent": [], "cap": 0, "healed": 0, "filled": 0, "fell": 0, "unmet": [],          # 血低了、全队倒下了各是什么时候；打不过、今天不去的几处；打不过调低到了第几档，没调过是 0；血少了几次、其中看到回满了几次、倒下几次；没人答、先放着的几只（[怎么说, 哪一天碰到的]）
                 "again": "", "beside": None}               # 刚处理完一只，还没再看一眼就停下了：接着来先看，按说好的停还是接着打；旁边另外那一只在哪
        if isinstance(saved, dict) and "size" in saved and (saved.get("plan"), saved.get("day"), saved.get("hours", fresh["hours"])) == (fresh["plan"], today, fresh["hours"]):
            try:
                run = {**fresh, **saved}
                meter, kept = Meter(**run["meter"]), [Meter(**row) for row in run["parts"]]
                if len(kept) == len(parts) and all(type(run[k]) is type(v) for k, v in fresh.items() if v is not None):
                    for name in ("left", "placed"):          # 坏掉的几条不要，好的照留
                        run[name] = [at for at in run[name] if isinstance(at, (list, tuple)) and len(at) == 2 and all(type(v) in (int, float) and abs(v) < inf for v in at)]
                    for name in ("lows", "wipes"):
                        run[name] = [at for at in run[name] if type(at) in (int, float)]
                    run["unmet"] = [row for row in run["unmet"] if isinstance(row, list) and len(row) == 2 and all(type(v) is str for v in row)]
                    run["index"] = [s.key for s in self.plan.spots].index(run["spot"])      # 重开以后这一圈可能从别处排起，照名字找
                    run["found"] = run["found"] if "found" in saved else [None] * run["caught"]          # 以前只记抓到几只，没记出过几只
                    if run["special"]:                                                      # 以前的检查点没有这几样；试过的，当碰过它
                        tried = run["special"].get("throws", 0) > 0
                        run["special"] = {**self._fresh_marks(), "stirred": tried, "touched": tried, **run["special"]}
                    return run, meter, kept
            except (TypeError, ValueError):
                pass
        return fresh, Meter(), parts

    # ---- 界面用 ----
    @property
    def spot(self):
        return self.plan.spots[self.run["index"]]

    @property
    def at(self):
        """(第几处, 一圈几处)。先不去的那几处不算。"""
        keys = [s.key for s in self.tour.spots]
        return keys.index(self.spot.key) + 1 if self.spot.key in keys else 1, len(keys)

    @property
    def forecast(self):
        """按实测更新过的「从现在起还要多久」。"""
        return self.tour.forecast.updated(self.meter)

    def lap_text(self):
        """一圈几处、几只、忙多久，去得了、先不去的是哪几处。转完过一圈的照实测说。"""
        last, size = self.run["last"], self.run["size"]
        if last is None:
            return self.tour.lap_text()
        time = last if size in (0, len(self.tour.spots)) else self.tour.busy_s * self.run["pace"]
        tour, left = replace(self.tour, left=(), lap=self.plan.lap if time <= self.plan.lap else inf), self.tour.left          # 跑起来以后照每小时打几只选，超几分钟是算过的：不说「超过了」，也不说哪几处「10 分钟里带不进去」
        rest = f"。另外 {len(left)} 处先不去：" + "、".join(f"{s.site}「{s.name}」" for s in left[:5]) + "等" * (len(left) > 5) if left else ""
        if size in (0, len(self.tour.spots)):
            return tour.lap_text(last) + rest
        return f"上一圈 {size} 处，实测 {clock(last)}。这一圈起{tour.lap_text(pace=self.run['pace'])}{rest}"

    def status(self):
        m, f, found = self.meter, self.forecast, self.found
        return (f"第 {self.at[0]}/{self.at[1]} 处「{self.spot.name}」，已经打了 {m.kills} 只，"
                f"用了 {span(m.seconds)}。到现在出过{f' {found} 只特殊奇波' if found else f'一只的机会大约 {m.so_far:.0%}'}；"
                + (f"从现在起平均还要 {span(f.mean_s)}，九成把握要 {span(f.p90_s)}" if f.mean_s < inf else f.text()) + self._each())

    @property
    def found(self):
        """一共出过几只特殊奇波，正等着处理的也算；今天开刷之前就标过的不算。比 lines() 里各系加起来多的，是说不准哪一系的。"""
        return len(self._found())

    def lines(self):
        """按系分开的账 [Share, ...]，和单子上一样的顺序，去不了的不在里面。单子没分系的是空的。"""
        found, out = self._found(), []
        for i, line in enumerate(self.plan.lines):
            meter = replace(self.parts[i], seconds=self.meter.seconds) if self.parts else self.meter
            mine, ahead = [s for s in self.tour.spots if line.at(s)], self.tour.part(line).updated(meter)
            out.append(Share(line.text, len(mine), round(meter.kills), any(line.at(s) < self.plan.wanted(s) for s in mine),
                             found.count(i), ahead.kills_per_hour, ahead.mean_s))
        return out

    @property
    def strays(self):
        """总数里比各系加起来多的几只：旁边顺手打的别种。不说一句，总数和各系的加不起来。拿没取整的比：住在一起的，各系取整以后加起来会差一只。单子没分系的是 0。"""
        return max(0, round(self.meter.kills - sum(part.kills for part in self.parts))) if self.parts else 0

    def _each(self, begun=True):
        """总的说完，再一系一系地说。只有一系的，总的就是它的。"""
        if len(rows := self.lines()) < 2:
            return ""
        lost = begun and self._found().count(None)
        return "。分开看：" + "；".join([*(f"{row.name}打了{'约' * (row.about and row.kills > 0)} {row.kills} 只、出了 {row.found} 只，{row.ahead}" if begun else
                                    f"{row.name} {row.spots} 处，{row.ahead}" for row in rows), *([f"还有 {lost} 只说不准是哪一系的"] if lost else []),
                                   *([f"另外顺手打了 {self.strays} 只别的"] if begun and self.strays else [])])

    def _found(self):
        """出过的特殊奇波各是第几系的，说不准的是 None。"""
        return [*self.run["found"], *([self._whose(self.run["special"])] if self._waiting(False) else ())]

    def _waiting(self, old):
        """正等着处理的那只算不算进去：早先标过的（old）和刷出来的分开数。"""
        now = self.run["special"]
        return bool(now and bool(now.get("old")) == old and (now.get("seen") or now.get("here")) and not self._left_before(now))

    def _old(self, look):
        """眼前这只是不是今天开刷之前就标过的。说不出它在哪的先不定（None）。标记只认地方：那一处这一趟看过、明明没有，现在又有了，就是新刷出来的。"""
        return None if look.place is None else look.old and not any(
            spot.key in self.run["bare"] and dist(spot.where, look.place) <= NEAR_M for spot in self.plan.spots)

    def _left_before(self, special):
        """是说好先不管的那只：头几眼没认出来，又为它停下来问了一遍，也还是一只。"""
        return special["place"] is not None and any(dist(special["place"], p) <= SAME_M for p in self.run["left"])

    def _whose(self, special):
        """看它在哪一处。不在这几处旁边的、那一处住着两系的、混着单子上没有的、离别种奇波的站位更近的，说不准是谁的：普通的都打，别种的也会重生。"""
        gap, spot = self._beside(special)
        there = {code for code, _ in spot.members} - set(self.plan.want.late)
        mine = [i for i, line in enumerate(self.plan.lines) if there & set(line.codes)]
        if gap > NEAR_M or len(mine) != 1 or any(dist(at[:2], special["place"]) < gap for at in self.plan.others):
            return None
        return None if there - set(self.plan.want.codes) else mine[0]

    def _beside(self, special):
        """这只特殊奇波离哪一处最近、隔几米。量到它们站的地方：落点离着十几二十米，两群挨得近就认错了。只知道在正打着的那一处的，就是那一处。"""
        if special["place"] is None or special.get("guess") and not special.get("rough"):
            return next(((0., s) for s in self.plan.spots if s.key == special.get("spot")), (inf, self.spot))
        return min(((min(dist(at[:2], special["place"]) for at in (*s.stands, (s.x, s.z))), s) for s in self.plan.spots), key=lambda row: row[0])

    def reply(self, choice, key=None):
        """用户点了哪一项。给了 key 就要和现在这一题对得上，免得旧窗口答到新问题上。返回收下没有。"""
        question = self.question
        if question is None or choice not in question.options or key not in (None, question.key):
            return False
        self._answer = choice
        return True

    def stop(self, why="你按了停止"):
        """按一次：停手、把档位调回去再结束。再按一次：立刻放手。"""
        self._why = why
        self._quit += 1

    def call_off(self, why):
        """软件自己发现飞不下去了（坐骑饿了这类），整趟停下。已经叫停的、正在收尾的不再叫一次：那算第二次按停止，会当场放手，等级就不调回去了。"""
        if not (self._quit or self._gone or self._cleaning):
            self.stop(why)

    def let_go(self, reason):
        """手用不了了（任务停了、付费画面、风险勾取消）：不去收尾，下一步当场放手，只把档位的情况说清楚。"""
        self._gone = self._gone or reason

    @property
    def held(self):
        """用户按了停止、暂停，或者手用不了了。端口在做长事的时候看着它，好当场打断。"""
        return bool(self._quit or self._hold or self._gone)

    @property
    def hasty(self):
        """他点了「马上放手」（停止点了第二回），或者手用不了了：收尾的事都别做了。"""
        return bool(self._gone) or self._quit > 1 or self.phase == "done"

    @property
    def eases(self):
        """眼前这一只在高的那一档抓不成，还能不能调回打的那一档再抓：一只只调回来一次。能的时候，端口把门槛抬高、留一张卡（HuntPort._card_rules）。"""
        s = self.run["special"]
        return bool(s and self.rules.raise_first and not s.get("eased") and self.ledger["raise"] != "vanished" and self.tier and self.low and self.tier > self.low)

    @property
    def above(self):
        """打的这一档是他自己选的，还有更低的能选：打不过、打得慢的时候，说一声可以选低一点。"""
        least = step(self.plan.region, 1)
        return bool(self.rules.low and self.low and self.low > least and step(self.plan.region, self.rules.low) > least)          # 选的就是最低那一级、没能换过去的，叫他选低也没用

    @property
    def waiting(self):
        """停在原地等人点继续。停下以后又按了停止的、已经结束了的不算。"""
        return self._hold and self.phase != "done" and self._quit <= self._held_at and not self._gone

    @property
    def still(self):
        """真在等他：停着等他点继续，或者问着他。叫了停、点过继续的不算；收尾时问的那一句照旧算。"""
        return self.waiting if self.phase == "paused" else self.phase == "ask" and not (self._gone or self._quit and not self._cleaning)

    def pause(self):
        if not self._hold:                                   # 已经停下等人的，外面跟着又叫一次暂停：这中间按的停止照样算数，不盖过去，不然一直等他点「继续」
            self._hold, self._held_at = True, self._quit

    def resume(self):
        self._hold = False
        if self.question is not None:                        # 他刚点了继续（也可能是在手机上点的）：没人答的那十分钟从头数
            self._alone_at = max(self._alone_at, self.port.now() + IDLE_S)

    @staticmethod
    def day_of(t):
        """游戏日，北京时间凌晨 4 点换。"""
        return game_day(datetime.fromtimestamp(int(t), BEIJING).strftime("%Y-%m-%d %H:%M:%S"))

    # ---- 主循环 ----
    def step(self):
        """看一眼，走一步。返回多少秒后再来；结束了返回 None。端口抛异常也不往外扔：停手，有特殊奇波的叫用户来抓，没有的去把档位调回来。"""
        try:
            return self._step()
        except Exception as error:
            return self._trip(error)

    def crash(self, error):
        """流程外面那一圈断了，不会再叫 step() 了：当场放手，把话说清楚，进度留着。"""
        if self.phase == "done":
            logger.error("群落循环已经结束了，外面那一圈又出了错", exc_info=error)
            return
        self.errors = ERRORS
        self._trip(error)

    def _trip(self, error):
        self.errors, self.trouble = self.errors + 1, f"{type(error).__name__}: {error}"
        logger.error("群落循环出错，第 %d 次。正在 %s，手上的事 %s，第 %s 处，特殊奇波 %s", self.errors, self.phase, self._doing, self.run["spot"], self.run["special"], exc_info=error)
        loose = [self._quietly(let_go) for let_go in (self.port.cease, self.port.release)]
        try:
            return self._broken(BROKEN + ("，停下了，按键都松开了" if all(loose) else "，停下了，可能还有按键没松开，请去游戏里看一眼"))
        except Exception:                                    # 连话都算不出来：只求停得下来、松得开键
            logger.exception("群落循环出错以后，收场的话也没说成")
            self._doing = self.question = None
            self.phase = "done"
            self._say(f"{BROKEN}，停下了。请去游戏里看一眼：旁边有没有特殊奇波，大地图左上角的世界等级是不是原来那一档。")
            self._quietly(self.port.save, {"schema": SCHEMA, "ledger": self.ledger, "run": self.run})
            self._quietly(self.port.release)
            return self.limits.beat

    def _broken(self, end):
        self._fixing = self.question = None
        if self.errors > ERRORS or not self._checked:
            return self._finish(end, keep=True)
        if self._rare() and not (self._cleaning or self._quit or self._gone):           # 眼前有一只：叫他来抓最要紧，别转头去收尾。这条路只停手、问话，不打、不用卡
            try:
                return self._hand_over(GLITCH)
            except Exception:
                logger.exception("要把特殊奇波交给用户，又出了错")
        self._cleaning = self._cleaning or f"{BROKEN}，先停下"
        self._go("clean")
        return self.limits.beat_go

    def _rare(self):
        """正等着处理的那只特殊奇波：亲眼看见过的才算，说好先不管的不算。没有是 None。"""
        s = self.run["special"]
        return s if s and (s["seen"] or s["here"]) and not self._left_before(s) else None

    @staticmethod
    def _quietly(act, *args):
        """这几件事做不成也不能挡住后面的：松键、通知、存盘。返回做成了没有。"""
        try:
            act(*args)
            return True
        except Exception:
            logger.exception("端口的 %s 没做成", getattr(act, "__name__", act))
            return False

    def _step(self):
        if self.phase == "done":
            return None
        if self._gone or self._quit > 1:
            return self._give_up(self._gone or "已经放手")
        if self._quit and not self._cleaning:
            self.question = self._answer = None
            return self._clean(self._why)
        if self._call is not None:                           # 停着等人的时候挨了打，外面已经放开了暂停
            look, self._call = self._call, None
            return self._blow(look, self.port.now())
        if self.phase == "ask":
            return self._answered()
        if self.phase == "paused":
            if self._hold:
                return 1.
            self._read_afresh()                              # 他弄好了才点的继续：几次、多久都从头数
            self._fixes.clear()
            if self._owes and self._checked:
                return self._thirsty()
            return self._go("read" if self._checked else "check")
        if self._hold and self.phase not in STILL:
            stuck, self._stuck = self._stuck, ""             # 抓到一半暂停的，人还在星结界面里：他要是自己接着玩，得先知道
            return self._pause(f"已经暂停{f'。{stuck}' if stuck else '，'}点继续就接着来")
        look = self.port.look()
        if self._gone:                                       # 看这一眼的时候任务停了
            return self._give_up(self._gone)
        now, rest = self.port.now(), self._rest()
        spent = 0. if self._last is None else min(60., max(0., now - self._last - rest))          # 电脑睡过去的时间不算
        if self._step_of in ROTATE:
            self.meter.seconds += spent
        self._spend(max(0., spent))
        if spent - look.took > STALL_S:                                  # 12-23 00:03 实机：打到一半卡住将近六秒，一回神就当成「打到一半看不清了」走掉，一只没打
            self._since, self._good_at = (at and at + spent for at in (self._since, self._good_at))
        self._last = now
        self._fresh = 0. <= now - look.frame <= self.limits.fresh and look.frame > self._frame
        if self.phase == "fight" and UNSEEN_LOOKS:           # 电脑忙得一秒多才来一张画面：没在看，和「看了认不出」是两回事（20261231_102056 第 3 场，4.8 秒一张新的都没有，一回神就走了，那只还剩满血）
            self._unfed = 0. if self._fresh else self._unfed + spent
            if not self._fresh and spent - look.took <= STALL_S and self._unfed <= UNSEEN_S:
                self._since, self._good_at = (at and at + spent for at in (self._since, self._good_at))
        self._frame = max(self._frame, look.frame)
        special = self.run["special"] if self.phase != "heal" else None          # 站在传送点等血，离手上那只远着：这里看到的是别的，不往它头上记
        if special and special["kind"] == SOME and look.found in KINDS and (look.place is None or special["place"] is None or dist(look.place, special["place"]) <= NEAR_M):          # 头一眼只看得出「特殊」，这一眼看清了是哪一种
            special["kind"] = look.found
        if special and special.get("guess") and look.found and look.place and not look.rough and not (special.get("apart") and any(dist(look.place, p) <= NEAR_M for p in self.run["left"])):          # 刚停手的那一眼，多半还说不出它在哪
            special.update(place=list(look.place), guess=False, rough=False, old=self._old(look) if special["old"] is None else special["old"])
        elif special and special.get("guess") and not special.get("rough") and look.found and look.place and look.rough:           # 说得出大概在哪了：比拿这一处的正中顶着准，以后看准了照样再改
            special.update(place=list(look.place), rough=True)
        if special and look.found and not look.faint:        # 后来又看到了：看清楚了，或者图标、标记也说有
            special["faint"] = False
        if special and look.found and not look.brink:        # 后来在近处看到过
            special["brink"] = False
        wait = self._interrupted(look) if self.phase != "check" else None
        if wait is None and (self.phase in ROTATE or self.phase in (*BEFORE, "heal") and not self.run["special"]):          # heal：手上已经有一只的，别让这里的另一只、多出来的箭头把它的账盖掉
            wait = self._alarm(look)
        if wait is None:
            wait = self._beset(look, now)
        wait = getattr(self, "_p_" + self.phase)(look, now) if wait is None else wait
        return min(wait, .25) if look.wary and wait and self.phase != "done" else wait          # 像是挨了一下：这一阵看勤一点，反正是站着等

    def _drop(self):
        """丢下正在做的事。切档切到一半的，点没点下去说不准，现在是第几档要重新读。"""
        if self._doing is not None and self._doing.name == "set_tier":
            self.tier = None
        self._doing = None

    def _go(self, phase):
        self._drop()
        self.phase, self._retreated, self._pinned = phase, False, False
        if phase in ("ask", "paused"):
            self._last = None                                # 等人的时间不算在刷
        self._since = self._clear_since = self._clear_at = self._good_at = None
        self._murky, self._unfed = 0, 0.
        return self.limits.beat

    def _say(self, text):
        self.message = text
        self._quietly(self.port.notify, text)

    @property
    def _redo(self):
        """是不是真的回来补打。先放着的那处这一圈还没去过，照头一回办：没到点就等，花的时间单算，没打够还能再补。"""
        return self._making and self.run["index"] not in self._put_off

    def _save(self):
        """存检查点。返回存上没有：没存上，调档、投卡这种不能重来的事就不做。"""
        self._keep_due()
        spots, back = self.plan.spots, self.run["index"]
        if self._making and not self.run["special"]:         # 正在回去补的时候关掉了：下回从补完该去的那一处接着，不从补的那一处往后又打一遍
            back = self._back_to if self._back_to is not None else next((i for i, s in enumerate(spots) if s.key not in self.run["out"]), back)
        self.run.update(spot=spots[back].key, passed=sorted(self._passed & {"explain", "sweep", "leftover"}), **self._books())
        return self._quietly(self.port.save, {"schema": SCHEMA, "ledger": self.ledger, "run": self.run if back == self.run["index"] else {**self.run, "trialed": 0}})

    def _keep_due(self):
        """哪一处几时重生，记进跨次的账：下一趟接着等，不去空的地方。"""
        now = self.port.now()
        self.ledger["due"] = {key: at for key, at in {**self.ledger["due"], **self.run["due"]}.items() if now < at <= now + DUE_MOST_S}

    def _books(self):
        return {"meter": asdict(self.meter), "parts": [asdict(part) for part in self.parts]}

    def _do(self, name, limit=None, most=None, **args):
        """做一件要花时间的事。还在做返回 None，做完返回 Result；失败、超时按次数重来（most 是最多做几次，不给就照 JOBS），冷却就等一等再试。"""
        now, job = self.port.now(), self._doing
        if job is None or (job.name, job.args) != (name, args):
            self._doing = _Job(name, args, now)
            self.port.start(name, **args)
            return None
        if job.wait_until:
            if now >= job.wait_until:
                job.wait_until, job.started = 0., now
                self.port.start(name, **args)
            return None
        result = self.port.poll()
        seconds, tries = JOBS[name]
        tries = most or tries
        self._took(limit or seconds)
        if result is None:
            if now - job.started <= (limit or seconds):
                return None
            result = Result(False, note="超时")
        level = name in ("read_tier", "set_tier")
        refused = level and not result.ok and REFUSED in result.note and not self._refused
        self._refused = refused or self._refused and not (level and result.ok)
        if self.guards and (result.value == HIT or refused) and not (self._cleaning and self._outs > 1):          # 路上挨了打，或者游戏说正在打、换不了等级：先还手，这件事等下从头做，不接着试（20261230_163218：挨着打连试两回，各二十几秒）。换不了等级的只为它还手一阵，又说一回的照旧往下走
            self._doing, self._struck = None, True           # 游戏说换不了的，还在原来那一级，不用重新读
            return None
        if result.seen and not result.faint and self.run["special"]:           # 跑开是一口气跑完的，路上看清楚了一眼，流程自己看不到：算数
            self.run["special"]["faint"] = False
        if name == "read_tier":
            self._unread = None if result.ok else result
        if not result.ok and result.note == "cooling" and job.coolings < self.limits.coolings:
            left = result.value if type(result.value) in (int, float) and result.value > 0 else self.limits.cooling
            if not job.coolings:
                self._say(f"游戏说调档还在冷却，过 {span(left)}再试")
            job.coolings, job.wait_until = job.coolings + 1, now + left
            return None
        if result.ok or result.note == "locked" or job.tries >= tries or self.guards and level and REFUSED in result.note or result.seen and not self.run["special"]:          # 没跑开，可路上看到了一只：先交出去，再跑一回多半就看不到了
            self._doing = None
            return result
        job.tries, job.started = job.tries + 1, now
        self.port.start(name, **args)
        return None

    def _took(self, most):
        """端口可能一口气做完才回来，飞一趟就是好几分钟：这段时间也在刷，不受一拍最多算一分钟的限制。"""
        now = self.port.now()
        if self.phase in ROTATE and self._last is not None:
            spent = min(most, max(0., now - self._last - self._rest()))
            self.meter.seconds += spent
            self._spend(spent)
            self._last = now

    def _steady(self, look, now, seconds):
        """这一眼看清了没有特殊奇波，而且已经连续这么久都是。糊得太久就从头算。"""
        if not (look.clear and self._fresh):
            return False
        if self._clear_at is None or now - self._clear_at > self.limits.blur:
            self._clear_since = now
        self._clear_at = now
        return now - self._clear_since >= seconds

    # ---- 提问 ----
    def _ask(self, key, text, *options):
        self._go("ask")
        self._asked_at = self._peeked = self.port.now()
        self._alone_at = self._asked_at + IDLE_S
        self.question, self._answer = Question(key, text, options), None
        self.alarm = self._seen = ""
        if not self._quietly(self.port.ask, self.question):  # 通知没弹成也照样等：这一问界面自己看得到
            self._quietly(self.port.release)
        return 1.

    def _wait(self):
        """等用户答。收尾时问调不调档位的那一句，过一阵就照「先不调」收场；别的满十分钟、他又不在，照最稳的办（_alone）。"""
        now, key = self.port.now(), self.question.key
        if key == "keep" and now - self._asked_at >= self.limits.keep:           # 当场结束，不回 clean 再看一眼：他多半正自己抓着，一脱战、一关窗口就搅了他
            return self._finish(f"{self._cleaning.rstrip('。')}，等了 {self.limits.keep / 60:.0f} 分钟没人选调不调世界等级")
        if self._nobody(now):
            return self._alone(key)
        if (self.run["special"] or self.guards) and not self._hold and now - self._peeked >= self.limits.peek and hasattr(self.port, "peek"):
            self._soon = False
            self._peeked = now - self._soon_s() if self._quietly(self._mind) else inf          # 看不成就不看了：等上几个钟头，不能几秒写一次错
            if self._call is not None or self._soon:         # 要动手，或者像是挨了一下：别隔一秒才来
                return .25
        return 1.

    @property
    def _times_out(self):
        """问了没人答，会不会自己接着打：端口说得出他在不在的才会。"""
        return ALONE and hasattr(self.port, "attended")

    @property
    def _for_him(self):
        """手上有一只特殊奇波，他说好了自己来：多久都等。别的几问和它没关系，照旧满十分钟照最稳的办，不然单子停在那里一整夜。过了凌晨 4 点它换掉了的不等了。"""
        return self.rules.waits and bool(self.run["special"]) and not self._swapped

    @property
    def _swapped(self):
        """手上那只过了凌晨 4 点已经换掉了：是昨天碰到的，4:05 以后接连看清楚都没有它。糊的、旧的、没画面的那几眼不作数，接着等。"""
        gone = self._missing
        return gone is not None and gone[0] is self.run["special"] and gone[2] - gone[1] >= AWAY_CLEAR_S and self.port.now() - gone[2] <= 2 * self.limits.peek

    def _still(self, look):
        """停着等他的时候看到的这一眼，那只还在不在。中间有一眼没看清、没画面，或者隔久了，就从头数。"""
        s, was, self._missing = self.run["special"], self._missing, None
        if (look is not None and look.scene == "world" and look.clear and 0. <= self.port.now() - look.frame <= self.limits.fresh
                and s and s.get("day") and s["day"] < self.day_of(look.frame - SWAP_S)):
            goes_on = was is not None and was[0] is s and look.frame - was[2] <= 2 * self.limits.peek
            self._missing = s, was[1] if goes_on else look.frame, look.frame

    def _nobody(self, now):
        """这一问问了满十分钟，他又不在。他按着暂停的不算：那是他自己要停的。"""
        if not self._times_out or self._for_him or self._hold or self._answer is not None or now < self._alone_at:
            return False
        try:
            there = self.port.attended(IDLE_S)
        except Exception:                                    # 看不出他在不在：只照时间算
            logger.exception("没看出他在不在")
            there = False
        self._alone_at = now + IDLE_AGAIN_S
        return not there

    def _alone(self, key):
        """没人答，照最稳的办（hunt.md 那张表）。特殊奇波的几问都照「先不管它」：记下在哪，走开，绝不打它。"""
        question, self.question = self.question, None        # 先收起来再看一眼：正好这一下他点了的，照他的
        if self._answer is not None:
            self.question = question
            return self._answered()
        waited, s = f"等了 {IDLE_S / 60:.0f} 分钟，", self.run["special"]
        self._passed.add(key)
        if key in ("yours", "there", "page"):
            if key == "page" and s["end"] and s["end"][0] in ("caught", "gone"):          # 抓到了、跑掉了是看清楚了的，只差关掉那一页：走回大世界的那一套会关，认不出的它不碰
                self._say(f"{NOBODY}{waited}先照看到的记下来，接着打")
                return self._ended()
            return self._let_be(f"{NOBODY}{waited}")
        if key == "explain":                                 # 同意只能他自己给
            return self._finish(f"{NOBODY}{waited}这次不开始")
        if key == "level":
            return self._clean(f"{NOBODY}{waited}不知道打不打得过，先不打了")
        choice = UNANSWERED[key]
        self._say(f"{NOBODY}{waited}照「{choice}」接着做")
        return getattr(self, "_on_" + key)(choice)

    def _let_be(self, why):
        """替他答「先不管它」：位置记下，那一处今天不去，绝不打它。结尾那句里再说一遍有哪几只在等他。"""
        s = self.run["special"]
        self._touch()
        text = f"等到了凌晨 4 点，那只{s['kind']}奇波已经换掉了，没等到你来抓，接着打" if self.rules.waits and self._swapped else f"{why}先不管那只{s['kind']}奇波，它{self._where(s)}，位置记下了，今天不去那里，也不会打它"
        self.run["unmet"].append([f"{s['kind']}奇波{self._where(s)}", s.get("day") or self.run["day"]])
        self._say(text)                                      # 趁它还记在手上说：端口看有没有特殊奇波，决定弹不弹
        wait = self._resolved("left")
        self.run["again"] = "unmet"
        self._save()
        self.message = text if self.phase != "done" else self.message
        return wait

    def _mind(self):
        """他来以前，角色一直站在特殊奇波旁边：倒下了、掉线了、血快没了，说一声。只看，不动手，免得和他抢鼠标键盘。"""
        look = self.port.peek()
        self._still(look)
        if look is None:
            return
        his = self._watch_over(look)
        if self._call is not None:
            return
        seen = "角色在挨打" if his else ("角色倒下了" if look.scene == "down" else "游戏掉线了" if look.scene == "lost" else
                "角色在挨打，血不多了" if look.scene == "world" and look.fighting and look.hp is not None and look.hp < self.rules.hp_floor else "")
        was, self._seen = self._seen, seen
        said = f"{seen}，快去看一眼" if seen else ""
        if (seen == was or his) and said != self.alarm:
            self.alarm = said
            if said:
                self._say(said)

    def _answered(self):
        if self._answer is None:
            return self._wait()
        key, choice = self.question.key, self._answer
        self.question = self._answer = None
        self._passed.add(key)
        return getattr(self, "_on_" + key)(choice)

    # ---- 岔子 ----
    def _interrupted(self, look):
        """画面不是该有的样子：先停手，再找端口处理。返回 None 表示一切正常。"""
        if self._fixing is None:
            scene = look.scene
            if self._lying is not None and scene == "world":          # 复苏断在半路的：血看得到了，就是站起来了。一直没看清的，当站起来了走，还躺着的下一眼照样认得出
                return self._fixed("down") if look.hp or self.port.now() - self._lying > LYING_S else self.limits.beat_go
            if scene == "world" or scene == "page" and self._doing is not None:
                return None
            self.port.cease()
            if scene == "user":
                if self._cleaning:
                    return self._give_up(look.why.rstrip("。") or "你在操作，我先放手")
                return self._pause(f"{look.why.rstrip('。') or '你在操作，我先停手'}。想接着打就点继续", his=True)
            scene = scene if scene in FIXES else "other"
            self._fixes[scene] += 1
            self.run["downs"] += scene == "down"
            if scene == "down" and self.heals and self._lying is None:           # 上一回复苏断在半路的，还是同一次倒下
                self.run["fell"] += 1
                self.run["wipes"] = self._lately("wipes", WIPED_S)
                self._save()
            if scene == "lost" and self._cleaning:
                return self._give_up("掉线了")
            self._drop()
            if scene in ("lost", "down"):
                self._read_afresh()                          # 重新进游戏要好几分钟，不算在看等级上
            self._fixing = scene
            self._say(FIXES[scene][1])
        name, _, failed = FIXES[self._fixing]
        result = self._do(name, most=1 if name == "revive" and self.heals else None, **{"place": self._elsewhere()} if name == "escape" else {})          # 一回里头自己会点两下：两下都没用的，不再点
        if result is None:
            return self.limits.beat_go
        scene, self._fixing = self._fixing, None
        if scene == "down" and self.heals and not result.ok and result.value != FIRM and self._fixes[scene] <= self.limits.fixes:
            return self._look_again()
        failed += self._because(result)
        if result.ok and scene == "other" and self._unread and self.phase in ("read", "clean"):  # 回得去大世界，是每回一读等级又停在那里：说读等级为什么不成，他才知道该弄什么
            failed = "读不出现在是哪一档" + self._because(self._unread)
        if not result.ok or self._fixes[scene] > self.limits.fixes:
            if self.guards and scene in ("popup", "other") and self.port.now() - self._hit_at < FED_S and not self._shoved and not self._cleaning:          # 关不掉的画面底下，人还在挨打：传送走再说
                self._shoved, self._fixing = True, "hit"
                self._say(FIXES["hit"][1])
                return self.limits.beat
            if self._cleaning or scene == "lost" or scene == "down" and self.heals and result.value == FIRM:          # 人还躺着，那一屏盖住了一切：等级也调不回去，别再去按
                return self._give_up(failed)
            return self._clean(failed) if scene == "down" else self._pause(failed)
        return self._fixed(scene)

    def _fixed(self, scene):
        """处理好了，回到能接着做的地方。人可能已经不在原地，所以要重新走过去。"""
        self._struck = False                                 # 出岔子以前路上挨的那一下，不作数了
        self._lying = None if scene == "down" else self._lying
        if self._back is not None and not self._cleaning:    # 正还着手、正躲开的时候出的岔子：照原来那一步接
            if self._back.phase in ("ask", "paused"):
                return self._go_back(True)
            self.phase, self._after, self._back = self._back.phase, self._back.after, None
        if scene == "lost":
            self.tier = None
        if self._cleaning:
            return self._go("clean")
        if scene == "down" and self.heals:
            return self._stood_up()
        self._closed()
        if scene == "down" and self.run["downs"] >= self.limits.downs:
            return self._clean(f"连续倒下 {self.run['downs']} 次，这一片打不过" + "，可以把世界等级选低一点" * self.above)
        special = self.run["special"]
        if special:
            special["back"] = False
        if self.tier is None:
            return self._go("read")
        if special:
            return self._go(self._special_next())
        if self._fled and self.phase == "leave" and scene != "down":          # 没传走，大地图还开着：人没动过，接着想办法离开，别回去再打
            return self._go("leave")
        return self._go("travel" if self.phase in (*ROTATE, "leave") else self.phase)

    # ---- 没人看着也接着打：血少了自己回满，倒下了自己复苏 ----
    @property
    def heals(self):
        return ALONE and getattr(self.port, "heals", False) is True

    def _lately(self, name, within):
        """lows、wipes：太久以前的不算了，添上现在这一回。"""
        now = self.port.now()
        return [*(at for at in self.run[name] if 0. <= now - at < within), now]

    def _look_again(self):
        """复苏断在半路：助手断了一下、他按了暂停，说不准站起来没有。再看一眼，还躺着的再来一回。手上那一步先当成走开：一直停在「打」上，看一眼就又把手拿起来了。"""
        if self.phase in ROTATE:
            self._after = "tired", "全队倒下了"
        if self.phase in (*ROTATE, "guard"):                 # 还着手的，原来那一步记在 _back 里，_fixed 照它接
            self.phase = "leave"
        self._lying = self.port.now()
        return self.limits.beat_go

    def _note_low(self):
        """血低了一回：记下时候、在哪一处。"""
        self.run["lows"] = self._lately("lows", LOW_S)
        self.run["healed"] += 1
        self._heal_key, self._bled = self._from_key, False
        self._save()

    def _rest_up(self):
        """血少了，人已经走开、手上的也记好了：传送到传送点回满血，再接着做 self.phase 那一步。"""
        self._note_low()
        self._heal_to, self._healed, self._brims, self._filling = self.phase, self._carried, 0, False
        self._heal_at = self.port.now() if self._carried else None
        self._carried = False
        self._say("血不多了，先传送到传送点回满血，再接着打")
        return self._go("heal")

    def _thirsty(self):
        """血还没回满他就按了暂停，现在接着来：先看一眼血，满了往下走，没满的再传送一回。以前按一下就忘了，带着两成血去下一处，到了又算一回血低，那一处也白白跳过。"""
        if self._owes == "leave":                            # 还没走开就停了的，这一回还没记
            self._note_low()
        self._owes, self._heal_to, self._healed, self._heal_at, self._brims, self._filling = "", "read", None, None, 0, False
        return self._go("heal")

    def _p_heal(self, look, now):
        """传送到传送点，站着看血：连着两眼都满了才算。等满一分钟还没满的，照打不过办。"""
        if self._healed is None:                             # 停过又接着来的：先看一眼，他可能自己补满了
            self._since = now if self._since is None else self._since
            if self._fresh and look.hp is not None:
                self._healed = look.hp >= FULL_HP
            elif now - self._since > LYING_S:                # 骑着的看不到血
                self._healed = False
            return self.limits.beat
        if not self._healed:
            result = self._do("heal", place=tuple(self.spot.where))
            if result is None:
                return self.limits.beat_go
            if not result.ok and self.held:                  # 传到一半他按了暂停、停止：下一步照他的办
                return self.limits.beat
            self._healed, self._heal_at = True, self.port.now()          # 没传成的也看一眼血：也许已经满了
            return self.limits.beat
        self._heal_at = now if self._heal_at is None else self._heal_at
        if self._fresh and look.hp is not None:
            self._filling = True
            self._brims = self._brims + 1 if look.hp >= FULL_HP else 0
        if self._brims >= FULL_LOOKS:
            return self._recovered(True)
        return self._recovered(False if self._filling else None) if now - self._heal_at > HEAL_S else self.limits.beat_go

    def _recovered(self, full):
        """full：看到回满了；看到一直没满是假；一眼血都没读到是 None，那不算打不过。"""
        times = len(self.run["lows"])
        self.run["filled"] += full is True
        if full is not False and times < LOW_TIMES:
            self._say("血回满了，接着打" if full else "没看清血满没满，接着打")
        elif end := self._soften(self._heal_key, "血一直没有回满" if full is False else f"{LOW_S / 60:.0f} 分钟里血低了 {times} 回"):
            return self._clean(end)
        return self._carry_on(self._heal_to)

    def _carry_on(self, phase):
        """接着做那一步。等级要换的先换。"""
        return self._go(self._next() if phase == "travel" and self.tier != self.low else phase)

    def _soften(self, key, why):
        """打不过：世界等级调低一级，结束时照旧调回原来的。已经最低的、不动等级的，那一处今天不去了；这样放下三处，返回收尾要说的话。"""
        self.run["lows"] = []
        if self.low is None:                                 # 等级都还没看，谈不上打不打得过
            return ""
        least = max(step(self.plan.region, 1), self.plan.min_tier)
        lower = max((t for t in self._options or range(1, self.low) if least <= t < self.low), default=0) if self.rules.tiers else 0
        if lower:
            self._eased = self.low, self.run["cap"], self._as_is, key, why
            self.run["cap"] = self.low = lower
            self._save()
            self._as_is = f"{why}，打着太吃力，世界等级调低到「{TIERS[lower - 1]}」接着打"
            self._say(LEVEL_SAYS + self._as_is)
            return ""
        return self._leave_out(key, f"{why}，{'世界等级已经是能打的里头最低的' if self.rules.tiers else '这一趟不动世界等级'}")

    def _leave_out(self, key, why):
        """这一处今天不去了。放下三处的，返回收尾要说的话。"""
        spent, spot = self.run["spent"], next((s for s in self.plan.spots if s.key == key), self.spot)
        if spot.key not in spent:
            spent.append(spot.key)
        self._save()
        self._say(f"「{spot.name}」今天先不去了：{why}")
        return f"{self._too_hard()}。换练度高一点的角色，或者换一种奇波再打" if len(spent) >= SPENT else ""

    def _stay_up(self):
        """因为打不过才调低的，没调成：退回原来那一级，只放下那一处。原来那一级本来就接着打得下去，不为这个收工。"""
        (self.low, self.run["cap"], self._as_is, key, why), self._eased = self._eased, None
        end = self._leave_out(key, f"{why}，世界等级没能调低{self._balk}")
        return self._clean(end) if end else self._go(self._next())

    def _too_hard(self):
        names = {s.key: s.name for s in self.plan.spots}
        return "、".join(f"「{names[key]}」" for key in self.run["spent"] if key in names) + "都打不过，今天先不去了"

    def _stood_up(self):
        """全队倒下，已经复苏了：站在最近的传送点，血是满的。接着去下一处；老是倒下的调低一级，再倒下就收尾。正处理着一只特殊奇波的，照「先不管它」：记下在哪，不再走过去。"""
        times, phase, after = len(self.run["wipes"]), self.phase, (self._after or ("",))[0]
        end = f"一小时里全队倒下了 {times} 回，这里打不过，先停下" + "，可以把世界等级选低一点" * self.above if times >= WIPES else ""
        end = end or (self._soften(self.spot.key, "一小时里全队倒下两回") if times > 1 else "")
        if self._for_him:                                    # 站起来了，人在传送点。他约好了自己来：说清它在哪，接着等
            return self._hand_over("全队倒下过，已经自己复苏，站在最近的传送点")
        if self.run["special"]:
            wait = self._let_be("全队倒下过，已经自己复苏。")
            return self._clean(end) if end else wait
        if end:
            return self._clean(end)
        if phase == "heal":
            phase = self._heal_to
        elif phase == "leave" and after == "tier":
            phase = "read"
        elif phase in (*ROTATE, "leave"):
            if phase == "leave" and after == "done":
                self._onward()                               # 那一处早打完了，不算没打成
            else:
                self._skip("在那里全队倒下了，已经自己复苏", tired=True)
            phase = self.phase
        return self._go("read") if self.tier is None else self._carry_on(phase)

    def _pause(self, text, his=False):
        """停下等人。his：手已经不归我们（他在操作、游戏被盖住了），停着的时候挨打也不动手，和他自己按的一样。"""
        asked, step = self._hold, self._step_of
        self._owes = "" if not self.heals or self._lying is not None else "heal" if step == "heal" else "leave" if self.phase == "leave" and self._bled else ""
        self._his, self._back, self.question = asked or his, None, None
        self.pause()                                         # 先记下，再松键、存盘、弹提醒：这一会儿里按的停止才算数
        if self._quit and not self._cleaning:                # 停止是在跑开的那几秒里按的：照停，别改口叫他「点继续」一直挂着（2026-12-31 实机）
            self._hold = asked
            return self._clean(self._why)
        self.port.cease()
        self.port.release()
        if (rare := self._rare()) and not asked:             # 不是用户按的暂停。先说有一只在等他：只说有个窗口要点，他不知道急不急
            text = f"有一只{rare['kind']}奇波在等你抓，它{self._where(rare)}。{text}"
        if self.run["special"]:                              # 停着的时候，他可能自己投过
            self._touch()
            self.run["special"]["back"] = False
        self._closed()
        self._save()
        self._say(text)
        self._go("paused")
        self._words, self.alarm, self._peeked = text, "", self.port.now()
        return 1.

    # ---- 开始前 ----
    def _p_check(self, look, now):
        r = self.rules
        if not r.risk_ok:
            return self._finish("没有勾选「我已了解键鼠模拟的封号风险」，不开始")
        if not r.explained and "explain" not in self._passed:
            return self._ask("explain", "它会自己飞过去、自己打普通奇波，还会改大世界的等级；开了自动捕捉还会用掉星结卡。"
                             "打怪和用卡都不能撤回，长时间挂着也有封号风险。随时可以按停止。", "知道了，开始", "先不了")
        if self.restore_only:                     # 还账不进打怪、用卡和调低世界等级的流程
            from src.ui.texts import t
            self._checked = True
            return self._clean(t("guard11.restore"))
        if not self._swept and "sweep" not in self._passed:
            return self._ask("sweep", f"今天凌晨 4 点以后还没把两张图扫过一遍。4 点那一批出特殊奇波的机会{self._richer()}，"
                             "先扫图划算得多。", "先去扫图", "不扫了，直接刷")
        if r.leftover and "leftover" not in self._passed:
            return self._ask_leftover(r.leftover)
        shut = [spot for spot in self.plan.spots if self._off(spot)]
        if shut and not self.run["special"] and "off" not in self._passed:
            names = "、".join(f"「{spot.name}」" for spot in shut[:3]) + "等几处" * (len(shut) > 3)
            return self._ask("off", f"今天在{names}旁边碰过一只特殊奇波，没看清它后来怎么样了。没抓到的会变成敌人，头上没有标记，再开打就可能把它打死，所以那里先不打。"
                             "它现在怎么样了？", "处理完了，那里照打", "还在，或者不知道")
        if len(shut) == len(self.plan.spots) and not self.run["special"]:
            return self._finish(NOWHERE)
        self._checked = True
        if look.found and look.scene == "world" and not self._ignored(look):
            return self._spotted(look, look.place or self.spot.where)
        return self._go("read")

    def _richer(self):
        now = sum(self.plan.due(i) for i in range(len(self.plan.spots)))
        fresh = sum(self.plan.due(i, first=True) for i in range(len(self.plan.spots)))
        return f"大约是平时的 {fresh / now:.0f} 倍" if now else "比平时大得多"

    def _ask_leftover(self, n):
        return self._ask("leftover", f"今天标出过 {n} 只特殊奇波。接下来要调世界等级，它们会不会因此消失没人试过。要是还有没抓的，建议先抓完。",
                         "先去抓", "照样开始")

    def _on_off(self, choice):
        if choice.startswith("处理完了"):
            for spot in list(filter(self._off, self.plan.spots)):
                for at in (*spot.stands, (spot.x, spot.z)):
                    self._free(at[:2], NEAR_M)
                    self._forget(at[:2], NEAR_M)
            self._save()
        return self._go("check")

    def _on_explain(self, choice):
        return self._go("check") if choice == "知道了，开始" else self._finish("好，这次不开始")

    def _on_sweep(self, choice):
        return self._finish("先去扫图。扫完再来打") if choice == "先去扫图" else self._go("check")

    def _on_leftover(self, choice):
        if choice == "先去抓":
            return self._clean("先去把没抓完的特殊奇波抓了")
        if self.tier is not None and self.port.now() - self._asked_at < 30.:
            return self._go(self._next())                    # 刚读过，马上就答了：不用再开一次大地图
        return self._go("read" if self._checked else "check")

    def _on_level(self, choice):
        return self._go("travel") if choice.startswith("打得过") else self._clean("好，先不打")

    # ---- 档位 ----
    def _restore(self):
        return self.ledger["restore"].get(self.plan.region)

    @property
    def original(self):
        """用户原来在第几档。上次没调回去的，以那时记下的为准。"""
        return (self._restore() or {}).get("original", self.tier)

    @property
    def leaves(self):
        """世界等级这一趟一下都不碰，欠着的也不还。账留着：下回单子上让动了，照原来的调回去。"""
        return self.rules.hands_off and not self.rules.tiers

    def _chased(self, look, sure=False):
        """开大地图以前先脱战：打到一半暂停又继续的，敌人还围着。脱不开就算了，读不成、调不成再说。sure：画面上看不出在打，可知道有谁追着。返回还在跑没有。"""
        if not (look.fighting or sure) or self._retreated:
            return False
        result, known = self._do("retreat"), self.run["special"]
        self._retreated = result is not None
        if result is not None and result.seen:               # 跑开的时候才看到一只特殊奇波
            seen = replace(look, minimap=SOME, faint=result.faint)
            if self.phase != "clean":
                return self._met(seen) is not None           # 停下了，不接着看等级
            self._heed(seen)
            self._retreated = result.ok or self.run["special"] is known             # 记下了一只新的，人还没跑开：接着跑
        return not self._retreated

    def _heed(self, look):
        """收尾的时候旁边冒出来一只特殊奇波：不去抓。记下来，调回等级以前照样先问，结束那句里告诉他。"""
        if self.run["special"] or not look.found or self._ignored(look):
            return
        self._found_one(look.found, look.place, guess=look.place is None or look.rough, rough=look.rough, old=self._old(look), brink=look.brink)
        if not (self.guards and look.hit):                   # 它就在旁边，不走了。正咬着人的照走
            self._parting = "stuck" if self._parting == "go" else self._parting

    def _read_afresh(self):
        """看等级从头数起。"""
        self._unread, self._partly = None, None              # 最近一次没读成的结果；最近一次只读到一半的
        self._read_at, self._read_for = None, 0.             # 这一回从几时开始读的；前面几回一共花了几秒

    def _p_read(self, look, now):
        if not self.rules.tiers:
            self.tier = self.low = self.high = 1             # 没有这个功能的号，就是最低那一档
            return self._go(self._next())
        if self._chased(look, 0 < self._half <= self.limits.halves):
            if self._read_at is not None:                    # 跑开用的时间不算：不然甩掉奇波回来，一次都不读就说读不出
                self._read_for, self._read_at = self._read_for + now - self._read_at, None
            return self.limits.beat
        self._read_at = now if self._read_at is None else self._read_at
        if self._unread and self._read_for + now - self._read_at > READ_S:           # 不再试了，照最近那一次说
            self._drop()
            result = self._partly or self._unread
        else:
            result = self._do("read_tier")
        if result is None:
            return self.limits.beat_go
        tier, options = result.value if result.ok else (None, None)
        if tier not in range(1, len(TIERS) + 1):
            return self._unreadable(result, look, now)
        blind = not (options or self._options)               # 旁边有奇波在打的时候，那一页点不开：能选哪几档不知道，该调到哪一档就定不下来。当没读到，跑开再读
        self._half = self._half + 1 if blind else 0
        if 0 < self._half <= self.limits.halves and result is not self._partly:
            self._retreated, self._partly = False, result
            return self.limits.beat
        self._read_afresh()
        self._know(tier, tuple(options or ()))
        if blind and not self._unreached:
            self._say("能选哪几档一直没看到，先" + (f"在「{TIERS[self.low - 1]}」打" if self.low == tier else f"试着调到「{TIERS[self.low - 1]}」"))
        if not (why := self._beyond()):
            self._lowered()
        elif not self.run["special"]:                        # 旁边正有一只特殊奇波的，先管它：处理完、换等级以前还会再看（_p_marks）
            return self._clean(why)
        self._save()
        return self._go(self._next())

    def _unreadable(self, result, look, now):
        """没读成。左上角没有等级、又用不着知道的，照现在的等级打；别的停下，说该做什么。"""
        restore = self._restore()
        self._read_afresh()
        if result.note != "unseen" or restore:               # 上回调过、没调回去的，明明有那个按钮
            return self._clean("读不出现在是哪一档" + self._because(result))
        if max(self.plan.min_tier, self.rules.low or 1) > step(self.plan.region, 1):         # 有的要高一档才出现，或者他选了高的。选的就是最低那一级的照打：没动过那一项的人写着的也是它
            return self._clean("大地图左上角没看到世界等级，不知道打的时候是哪一档。要是没有那个按钮，就在「反复打奇波」那一页打开「这个号还不能调世界等级」，再重新开始")
        self.rules, self._as_is = replace(self.rules, tiers=False), "大地图左上角没看到世界等级，就照现在的等级打"
        self._say(self._as_is)
        return self._p_read(look, now)

    def _know(self, tier, options=()):
        """记下读到的档位。不是我们调的、也不是原来的，就是用户自己改过，以后按用户的来。这一眼看不出能选哪几档的，照上次看清的算。"""
        self._options, self._inferred = options or self._options, self._inferred and not options
        self._unreached = self._unreached and self._chosen not in options
        restore, special = self._restore(), self.run["special"]
        if special and special["by_user"]:
            changed = tier != self.tier                      # 说切好了其实没变：再问一次，不自作主张去切；两次都没变就不调了
            special["misses"] += not changed
            stay = special["misses"] > 1
            special.update(by_user=False, raised=changed, watched=changed or stay, stay=stay, back=False, sure=False)
            restore["ours"].append(tier)
            self._say(f"我看到世界等级是「{TIERS[tier - 1]}」" + ("" if changed else "，没有变，就在这一档处理" if stay else "，没有变"))
        elif restore and tier not in (*restore["ours"], restore["original"]):
            self.ledger["restore"].pop(self.plan.region)
            self._say(f"你把世界等级改成了「{TIERS[tier - 1]}」，结束时就留在这一档")
        self.tier = tier
        if tier == self.original:
            self.ledger["restore"].pop(self.plan.region, None)
        self._aim()

    def _aim(self):
        """刷用哪一档、抓用哪一档。单子上写了刷哪一档的就照它，不替他往高调；没解锁的用能选的最高那一档，不是现在这一档。
        一档一档解锁的：看到更高的能选，他选的那一档就也能选，那个小球没看清也照样去调。真没调过去的（_unreached），用看到的里头最低的；一档都没看到，就在现在这一档。"""
        options, r = self._options, self.rules
        if r.low and self._unreached:
            self.low = min((t for t in options if t > self._chosen), default=self.tier)
        elif r.low:
            self.low = self._chosen if not options or max(options) >= self._chosen else max(options)
        else:
            self.low = min((t for t in options if t >= self.plan.want.tier), default=max(self.plan.min_tier, self.original))
        if (cap := self.run["cap"]) and self.low > cap:      # 打不过、自己调低过：掉线重进再看一遍等级，也还在那一级打
            self.low = max(cap, self.plan.min_tier)
        self.high = max(self.low, r.high if r.high and (not options or r.high in options) else max((*options, self.original)))

    @property
    def _chosen(self):
        """他选的那一级，在这张图上是第几档。"""
        return max(step(self.plan.region, self.rules.low), self.plan.min_tier)

    def _beyond(self):
        """他选的那一级没解锁，能用的又碰不上单子上的几种：这样说，停下来让他改。不是这么回事的是空串。"""
        if not self.rules.low or self.low >= self.plan.min_tier:
            return ""
        head = f"你选的是「{TIERS[self._chosen - 1]}」，这个号{'还没解锁' if self._inferred else f'最高只能选到「{TIERS[self.low - 1]}」'}，单子上"
        if (first := self.plan.first_tier) > self.low:       # 选低了一种都不出现：别叫他去选，选了那一页又会叫他选回来
            return f"{head}的奇波要到「{TIERS[first - 1]}」才出现。先在游戏里解锁「{TIERS[first - 1]}」，或者换几种再开始"
        return f"{head}有的奇波要到「{TIERS[self.plan.min_tier - 1]}」才出现。把世界等级选成 {self.low} 级再开始"

    def _lowered(self):
        """他选的那一级没解锁、没能换过去，这一趟在别的一级打：说一次，开始打那句、停下来那句里也带着。掉线重进再看一遍等级，还是一样的就不再说。"""
        if self.run["cap"] and self.low == self.run["cap"]:          # 打不过、自己调低的，_soften 已经说过
            if not self._as_is:                              # 上回半路给关掉的（断电、软件被关）：他选的不是这一级，开头得说
                self._as_is = f"上回打着太吃力，这一趟先在「{TIERS[self.low - 1]}」打"
                self._say(LEVEL_SAYS + self._as_is)
            return
        if not self.rules.low:
            return
        chosen, now = (TIERS[n - 1] for n in (self._chosen, self.low))
        said = "" if self.low == self._chosen else f"你选的是「{chosen}」，" + (f"能选哪几档没看清，没能换过去，这一趟就在「{now}」打" if self.low > self._chosen else
                                                                            f"这个号还没解锁，能选哪几档没看清，这一趟就在现在的「{now}」打" if self._inferred else
                                                                            f"这个号最高只能选到「{now}」，这一趟就在「{now}」打")
        if said and said != self._as_is:
            self._say(LEVEL_SAYS + said)
        self._as_is = said

    def _next(self):
        """档位读到以后，接着做什么。"""
        if self.run["special"]:
            return self._special_next()
        if self.tier is None:                                # 等级还没读就碰上一只、传送走叫了他的：处理完先读
            return "read"
        if self.run["again"]:
            return "again"
        if self._after == ("done", ""):                      # 打完了正要走，冒出来一只特殊奇波：处理完接着去下一处，不回来干等重生
            self._onward()
        if self.run["known"] is None:
            return "marks"
        return "travel" if self.tier == self.low else "lower"

    def _p_marks(self, look, now):
        """调档以前先在大地图上看一眼有没有别的特殊奇波：调档会不会弄没它们，没人试过。"""
        if why := self._beyond():
            return self._clean(why)
        result = self._do("locate")
        if result is None:
            return self.limits.beat_go
        self.run["known"] = [list(p) for p in result.value or ()] if result.ok else []
        self._save()
        if self.run["known"] and self.tier != self.low and "leftover" not in self._passed:
            return self._ask_leftover(len(self.run["known"]))
        return self._go(self._next())

    def _set_tier(self, target):
        """调到第几档：先把原来的记下来存盘，再动手，最后以读回来的为准。还在调返回 None。"""
        if self.tier == target:
            return True
        if self._doing is None or self._doing.name != "set_tier":          # 正在脱战、血条刚好没了的，也从这里开始记
            self._was, known = self.tier, self._restore()
            restore = self.ledger["restore"].setdefault(self.plan.region, {"original": self.tier, "ours": []})
            if target not in restore["ours"]:
                restore["ours"].append(target)
            if not self._save() and not self._cleaning:      # 记不下原来是哪档，断电以后就调不回去了
                if known is None:
                    self.ledger["restore"].pop(self.plan.region)
                self._say("进度存不进去，不敢动世界等级")
                return False
        result = self._do("set_tier", tier=target)
        if result is None:
            return None
        self._balk = self._because(result)
        self.tier = result.value if result.ok and result.value in range(1, len(TIERS) + 1) else None
        if result.note == "locked":
            self.tier = self._was                            # 没解锁，还在原来那档
        if self.tier == self.original:
            self.ledger["restore"].pop(self.plan.region, None)
        self._save()
        return self.tier == target

    @staticmethod
    def _because(result):
        """没做成的缘故，接在话后面。"""
        note = {"locked": NOT_YET, "cooling": "一直在冷却", "unseen": "大地图左上角没看到世界等级", "超时": ""}.get(result.note, result.note)
        return f"：{note.rstrip('。')}" if note and not result.ok else ""

    def _p_lower(self, look, now):
        if self._chased(look):
            return self.limits.beat
        done = self._set_tier(self.low)
        if done is None:
            return self.limits.beat_go
        if not done and REFUSED in self._balk and not self._shaken:          # 画面上看不出在打，可游戏自己说在打：站着等不来，传送走再调
            self._leave("tier", "")
            self._pinned = True
            return self.limits.beat
        if not done and NOT_YET in self._balk and self.rules.low and not self._options and self.tier and self.tier < self.low:          # 能选哪几档一直没看到，点了才知道没解锁。一档一档往上解锁的，现在这一档比它低，就在这里打
            self._options, self._inferred = tuple(range(1, self.tier + 1)), True
            self._aim()
            if why := self._beyond():
                return self._clean(why)
            self._lowered()
            self._save()
            return self._go("travel")
        if not done and self.rules.low and not self._unreached and self.low == self._chosen == step(self.plan.region, 1) and self.low not in self._options:          # 没动过那一项的人写着的也是最低那一级：等级那一页一直看不清，以前照现在的打，不能因为单子上多了个 1 就停下
            self._unreached = True
            return self._go("read")                          # 点没点下去说不准，再看一眼现在是第几档
        if not done and self._eased and self.low == self.run["cap"]:
            return self._stay_up()
        if not done:
            return self._clean(f"世界等级没能调到「{TIERS[self.low - 1]}」{self._balk}")
        self._eased = None
        self._say(f"世界等级已经调到「{TIERS[self.low - 1]}」")
        return self._go("travel")

    # ---- 轮着打 ----
    def _p_travel(self, look, now):
        if self.rules.wary and not self.rules.tiers and "level" not in self._passed:
            return self._ask("level", "不知道现在是第几级世界等级，也不知道你的队伍几级，碰上打不过的，软件看不出来。请先看一眼大地图左上角的世界等级，打得过再开始。",
                             "打得过，开始", "先不打")
        if not self._begun:
            self._begun = True
            rest = self.plan.rest()                          # 玩家问「蝙蝠为什么只有 2 处」：别的几处为什么不去
            self._say(f"开始打。{self._as_is and self._as_is + '。'}{self.forecast.text()}{self._each(begun=False)}" + ("" if self.high > self.low or not self.rules.tiers else
                      f"。抓的时候也在「{TIERS[self.tier - 1]}」，不会另外调高") + (f"。{rest}" if rest else ""))
        # start 只排队，下一拍 poll 才出发。出发前和重试时都能撤下这趟。
        from src.kibo import pause_notice
        if pause_notice.blocked("farm"):
            from src.ui.texts import t
            return self._clean(t("guard11.no_spot"))
        if self._doing is None:
            if self.meter.seconds >= self.rules.hours * 3600.:
                return self._clean(f"到了你设的时长，打了 {span(self.meter.seconds)}")
            if self.day_of(now) != self.run["day"]:
                self.run.update(day=self.day_of(now), visited=[], bare=[], trialed=0, known=None, left=[], placed=[], spent=[])          # 放着的那只跟着换掉了
                self._swept = False
                self._save()
                return self._ask("newday", f"过了凌晨 4 点，新的一批出来了，出特殊奇波的机会{self._richer()}，先扫图划算得多。",
                                 "去扫图", "接着刷")
            if self._shut(self.spot):
                return self._skip("那里有一只碰过、没看清下落的特殊奇波，今天都不去" if self._off(self.spot) else "那里打不过，今天先不去了" if self.spot.key in self.run["spent"] else "在山洞里，飞不进去", count=False)
        spot = self.spot
        before = self.plan.spots[self.run["index"] - 1]
        usual = 60. + 2 * leg(before, spot, self.plan.pace)
        fresh = self._doing is None
        self._here_at = None if fresh else self._here_at
        result = self._do("go", max(JOBS["go"][0], usual), place=tuple(spot.where), spot=spot.key)
        if result is None:
            return self.limits.beat if fresh else self.limits.beat_go         # 刚交代下去，端口下一拍才动身：别让它干等一秒
        if not result.ok:
            if result.value == DEN and spot.den:              # 不是这一处运气不好：洞里的几处一起放下，不算进「连续几处没打成」
                self._dens.add(spot.den)
                return self._leave("closed", f"在{spot.den}里，飞不进去{self._because(result)}，这一趟都不去了")
            return self._leave("skip", "到不了" + self._because(result))
        now = self.port.now()                                # 端口一口气飞完才回来：到没到重生，照到了的这一刻算。以前拿动身以前的钟比，动身时差几秒、到的时候早过了点的，也进去歇一下，又从头把小地图站满六秒（20261230_071853 第 57 场：2092 动身，2095 该重生，2125 到，2134 才拿起手；一趟白站 65 秒）
        if self.run["due"].get(self.spot.key, 0.) > now and not self._redo and not self._stands(now):          # 回来补的：打的就是刚才剩下的，不等重生
            return self._go("rest")
        self._here_at = now
        return self._go("watch")

    def _on_newday(self, choice):
        return self._clean("先去扫图") if choice == "去扫图" else self._go(self._next())

    def _p_rest(self, look, now):
        if self._doing is None and not look.fighting and self.meter.seconds >= self.rules.hours * 3600.:      # 等重生最多十来分钟：时间到了还站着等，后面排着的事、关机都晚了（2026-12-31 实机）
            return self._go("travel")                        # 收工的话在那边说
        left = self.run["due"].get(self.spot.key, 0.) - now
        if left <= 0 or look.fighting or look.targets and not self._hatching(now) and (self.spot.key not in self._failed or self._stands(now)):         # 重生要多久没核实过：看到已经出来了、挨打了，就不等满。上次没打成的，那几只多半还站着，隔够了再试
            self._here_at = now
            return self._go("watch")
        return min(left, self.limits.beat_rest)

    def _stands(self, now):
        """上次就在眼前、没打成的那几只多半还站着：隔够了（Limits.retry）就直接去打，不站着等满十分钟。早重生了的不看这个，到了就打。"""
        return FROM_VISIT and now >= self._failed.get(self.spot.key, inf) and not self._hatching(now)

    def _hatching(self, now):
        """上回打倒的那几只马上就要出来了：先倒的先出来，等它们都出来、小地图看清了再打。打着的时候小地图不画图标，这时候冒出一只特殊的谁也不知道。上回一只都没打着的没有谁要等。"""
        return FROM_VISIT and self.spot.key not in self._unstruck and 0. < self.run["due"].get(self.spot.key, 0.) - now <= SOON_S

    def _p_watch(self, look, now):
        self._since = now if self._since is None else self._since
        waiting = self.run["due"].get(self.spot.key, 0.) > now and not self._redo       # 还没到重生的时候，刚才看到的是路过的：甩开它接着等，不算没打成
        if look.why and look.targets is None:
            return self._beaten(look.why.rstrip("。"), look.high)
        self._low = self._low + 1 if look.hp is not None and look.hp < self.rules.hp_floor else 0
        if self._low > 1:                                    # 还没找到要打的，也可能正被路过的精英怪咬着。要看这么多眼，一眼读错不算
            return self._tired(look)
        if self.guards and look.hit and not self._low and look.clear and self._fresh:          # 正找着就挨打了：不等看满两秒，当场打。看清楚了没有特殊奇波才挥，打法自己还要再看（play.Play._beat）
            self._good_at, self._early, self._start = now, self.run["due"][self.spot.key] if waiting else None, None
            return self._go("fight")
        if self.guards and look.hit and not look.clear and now - (self._good_at or self._since) > self.limits.unsure:          # 挨着打，又一直看不清是不是特殊的：走开，不站满四十五秒
            wait = self._leave("rest" if waiting else "skip", "看不清楚眼前的情况，不打")
            self._pinned = True
            return wait
        born = 0. <= now - self.run["due"].get(self.spot.key, -inf) < self.limits.settle and not self._redo          # 这一批正在冒出来：来路上看清了的不管它们，照旧看满两秒
        if not self._steady(look, now, self.limits.hush if look.targets and not born and getattr(self.port, "soon", False) is True else self.limits.settle) or look.targets is None or look.hp is None:
            if now - (self._good_at or self._since) > self.limits.watch:
                return self._leave("rest" if waiting or self._premature() and not self._redo else "skip", "看不清楚眼前的情况，不打")
            return self.limits.beat
        self._good_at = now
        if self.run["left"] and (getattr(self.port, "soon", False) is True or now - self._since >= GONE_S):          # 真走近看过没有了，才划掉。以前离落点不到 50 米的都划，隔得远的那只根本没照到，下一圈又为它停一回、问一次
            here = getattr(self.port, "whereabouts", lambda: self.spot.where)()          # 说不出自己在哪的不划
            self.run["left"] = [p for p in self.run["left"] if here is None or dist(p, here) > GONE_M]
        self.run["bare"] = sorted({*self.run["bare"], self.spot.key})
        if not look.targets:                                 # 还没重生。看得太疏会把「连续看清」断掉
            self._failed.pop(self.spot.key, None)
            late = self._redo or self.spot.key in self._unstruck or now - self.run["due"].get(self.spot.key, -inf) > self.limits.grace          # 回来补的，转一圈没有就是没有（20261229_191356 第 8 场，刚倒的那一处站着等了一分钟）；上回一只都没有的也一样，那十分钟是从到那里算的，不是真的重生；头一回来的、早就该出来了的：端口转满一圈说没有，就是没有。刚到点的才多等一会儿
            if waiting or late or now - self._since > self.limits.grace:
                return self._leave("rest" if waiting else "skip", "没有重生，或者这个时段不出现" + f"，也可能是主线「{LOCKED[self.plan.region]}」还没做完" * self.spot.quest)
            if look.counted is not None:                     # 端口自己会走去别的站位找、自己会歇，别打断它
                return self.limits.beat
            self.port.cease()                                # 歇着的时候别按着往前走
            return min(self.limits.beat_rest, self.limits.blur)
        self._early = self.run["due"][self.spot.key] if waiting else None
        self._trial(look.targets)
        self._start = look.targets if look.counted is None else None
        return self._go("fight")

    def _trial(self, n):
        """这一处的这一批一共看到 n 只，按概率该出几只记进账里。走近了又看到几只，只补多出来的。旁边顺手打的别种也数在 n 里，机会和各系的账只算到这一处住得下的那几只。"""
        more, had = n - self.run["trialed"], self.run["trialed"]
        if more > 0:
            due = lambda line=None: self.plan.due(self.run["index"], self.spot.key not in self.run["visited"], self._swept, line)
            ours = min(n, self._room()) - min(had, self._room())
            self.meter.seen += more
            self.meter.due += due() * ours / (self.plan.wanted(self.spot) or n)
            for part, line, share in self._split():
                part.seen += ours * share
                part.due += due(line) * ours / self.plan.wanted(self.spot)
            self.run["trialed"] = n

    def _room(self):
        """这一处住得下几只。"""
        return max(ceil(self.plan.wanted(self.spot)), len(self.spot.stands))

    def _split(self):
        """眼前这一处，各系的 (账, 哪一系, 占几成)。"""
        return zip(self.parts, self.plan.lines, self.plan.shares(self.spot))

    def _p_fight(self, look, now):
        self._since = now if self._since is None else self._since
        self._hurt |= look.hurt
        if look.why and look.targets is None:
            self._count(look)                                # 最后一只刚倒、这一场就收了的，也要算上
            if look.empty and self._got >= max(1, floor(self.plan.wanted(self.spot))):       # 打够了、正四处找漏的时候他切走了：回来重新找，当然没有。这一处是清完，不是没打成
                return self._visited(now, look.fighting)
            return self._beaten(look.why.rstrip("。"), look.high)
        if not self._steady(look, now, 0.) or look.targets is None:
            self.port.cease()                                # 正走着的也站住：前面可能就是一只特殊的
            self._murky += self._fresh
            if now - (self._good_at or self._since) > self.limits.unsure and (self._murky >= UNSEEN_LOOKS or self._unfed > UNSEEN_S):
                return self._beaten("打到一半认不出战斗画面了" if self._murky else "电脑太忙，一直没有新画面")
            return self.limits.beat
        self._good_at, self._murky = now, 0
        self._low = self._low + 1 if look.hp is not None and look.hp < self.rules.hp_floor else 0
        if self._low > self.heals:                           # 自己去回血的要记次数、会调低等级：一眼读错不算，先停手再看一眼
            return self._tired(look)
        if self._low:
            self.port.cease()
            return self.limits.beat
        self._count(look)
        if not look.targets:
            return self._visited(now, look.fighting)
        most, brisk = self.limits.fight, self.limits.brisk
        if MAKE_UP and getattr(self.port, "along", False) is True and not look.fighting:          # 带着自己的奇波、没打够的圈末还会回来补：不在一处耗（20261229_204450 在沼泽那处耗了两分多钟）
            most, brisk = min(most, SPOT_S[0] + SPOT_S[1] * self.plan.wanted(self.spot)), min(brisk, SPOT_S[2])
        late = now - self._since > most and (now - self._since > self.limits.fight_max or now - self._fell > brisk)
        if late and not look.enough and look.wears is not None and look.wears <= WEARS_S and now - max(self._since + most, self._fell + brisk) <= WEARS_MORE_S and now - self._since <= self.limits.fight_max:
            late = False                                     # 正打着、血还在往下掉：再给它一会儿
        if late:                                             # 该有的早打够了，耗在旁边多出来的身上：这一处照样算清完
            return self._visited(now, look.fighting) if look.enough else self._beaten("打了太久还没打完")
        self._hit(look)
        return self.limits.beat

    def _hit(self, look):
        """唯一发出攻击的地方。条件在这里再查一遍，前面的判断写错了也打不出去。"""
        if ((self.phase == "fight" and not self._shut(self.spot) or self.phase == "guard" and not self._rare_near()) and self._fresh and look.clear and look.scene == "world"
                and not self._quit and not self._hold and type(look.targets) is int and look.targets > 0):
            self.port.strike()

    def _count(self, look):
        """打倒了几只：端口数着的照它的数，它发现数错了会往回改；不数的，面前少了几只就是几只。"""
        if look.counted is not None:
            bout, felled, seen = look.counted
            self._start = None                               # 端口会数：哪一眼没带着数，也别自己再数一遍
            if bout != self._bout:                           # 半路画面断过，重新拿起手的，又从零数起
                self._bout, self._felled = bout, 0
            self._trial(seen)
            if felled != self._felled:
                more, self._felled = felled - self._felled, felled
                self._killed(more)
        elif type(look.targets) is int and type(self._start) is int and look.targets < self._start:
            more, self._start = self._start - look.targets, look.targets
            self._killed(more)

    def _killed(self, n):
        had, self._got = self._got, max(0, self._got + n)
        self._fell = self.port.now() if n > 0 else self._fell         # 最近倒下一只是什么时候
        self._falls = [*self._falls, *[self._fell] * n] if n > 0 else self._falls[:max(0, len(self._falls) + n)]          # 往回改的，去掉最晚的
        self.meter.kills = max(0, self.meter.kills + n)
        ours = min(self._got, self._room()) - min(had, self._room())        # 旁边顺手打的别种，不记到这一系头上
        for part, _, share in self._split():
            part.kills = max(0., part.kills + ours * share)
        farm_tally.fell(self, ours)
        self._save()                                         # 每打倒一只就存：断在半路也不会少记、重记

    def _visited(self, now, chased=False):
        """这一处清完了。chased：要打的没了，还有别的在追（路过的精英怪、单子上没有的），先跑开再走，不然上不了坐骑。"""
        self.port.cease()
        key, stood, most = self.spot.key, self.run["stood"], floor(self.plan.wanted(self.spot))
        if self._early is not None:                          # 等的时候打的，也可能是上回够不着、留下来的那几只：打掉它们，这一处就算清完
            most = min(stood.get(key) or most, most)
        if self._early is not None and self._got < most:          # 还在等重生，打的是路过的：这一处的还没出来，回去接着等
            if self._got and self._early - now <= SOON_S:    # 快到点了才冒出来的，多半是这一处先倒的那几只：记下还差几只，后几只打掉就算清完。以前一直站着等一批已经打完的
                stood[key] = most - self._got
            self._warm = key if self._got else self._warm
            self.run["trialed"], self._got, self._falls = 0, 0, []
            return self._leave("rest", "") if chased else self._go("rest")
        stood[key] = max(0, self.run["trialed"] - self._got)         # 照真看到的几只算，单子上写的是平均几只
        self.meter.visits += 1
        farm_tally.cleared(self, now)
        for part, _, share in self._split():
            part.visits += share > 0
        if not self._redo or self.run["index"] in self._bare or not self.run["due"].get(key):          # 回来补的那一两只重生得晚；头一回打掉的那几只照旧按那时候算，下一圈别为了晚的在这里站着等（20261229_214434，等了八分钟）
            self._down_at(key, now)
        if key not in self.run["visited"]:
            self.run["visited"].append(key)
        self.run["downs"], self._skips, self._blocked, self._weak, self._high = 0, 0, 0, 0, 0
        self._failed.pop(key, None)
        self._fixes.clear()
        return self._leave("done", "") if chased else self._onward()

    def _down_at(self, key, now):
        """记下这一处几时重生：照记着的末一只倒下算起。没有记录的照现在算。"""
        self._unstruck.discard(key)
        self.run["due"][key] = (self._falls[-1] + LAST_S if FROM_VISIT and self._falls else now) + self.spot.respawn_s

    def soon_at(self):
        """这一处几时重生，端口拿起手的时候问（要在这一回记账以前）：还没到点就打起来的，打着打着这一批就冒出来了，新露面的要看满两秒。还早着的、不知道的是 -inf。"""
        due = self.run["due"].get(self.spot.key, inf)
        return due if FROM_VISIT and due <= self.port.now() + BACK_S else -inf

    def _skip(self, reason, count=True, high=False, tired=False):
        """tired：血少了、倒下了走的。不算没打成，另外数（_soften）。"""
        self.port.cease()
        key, now = self.spot.key, self.port.now()
        gone = max(getattr(self.port, "fell_there", lambda key: 0)(key), self._warded)
        gone = gone or self._warm == key
        if self.run["due"].get(key, 0.) <= now or key in self._unstruck and (not self._redo or self._got or gone):              # 还没到重生的时候就走的，几时重生照旧，不往后推。在挨着的那一群跟前就把它们打倒了，到这里是空的：等满重生再来。以前当成没打成、马上又能来，下一圈早到二十秒，扑了个空（20261229_210147 第 21 场）
            if self._got and self.spot.respawn_s:
                self._down_at(key, now)
            else:
                since = now if gone else self._here_at if FROM_VISIT else None          # 倒下过的（在隔壁、还手的时候、等着的时候）照现在算，照到那里算会早几十秒。没去成的不算去过，隔一会儿再试
                self.run["due"][key] = since + self.spot.respawn_s if since is not None and self.spot.respawn_s else now + self.limits.retry
                (self._unstruck.discard if gone else self._unstruck.add)(key)
        if high:                                             # 近战够不着天上的，不是出了岔子：下一处也许飞得低。转满一整圈全是这样才停
            self._blocked, self._high = 0, 0 if self._got else self._high + 1
            if self._high >= max(self.limits.skips, len(self.tour.spots)):
                self._save()
                return self._clean("转满一整圈，它们都飞得太高，近战够不着。换个会远程的，或者换一种奇波")
            self._say(f"「{self.spot.name}」先跳过：{reason}")
        elif self._redo:                                   # 回去补的，那里已经空了：多半是刚才少数了，不是没打成。以前三处算下来整趟就停了（20261229_202422）
            self._say(f"「{self.spot.name}」回来看过，没有剩下的")
        elif self._warded or gone >= max(1, floor(self.plan.wanted(self.spot))):          # 该有的几只，在隔壁、在路上还手的时候就打完了：不是没打成
            self._say(f"「{self.spot.name}」的几只刚才在旁边已经打倒了")
        elif tired:
            self._blocked = 0
            self._say(f"「{self.spot.name}」先跳过：{reason}")
        elif count:
            self._blocked = 0                                # 去得了，只是这一回没打成
            if self._got:                                    # 打倒过的，没白来：剩下的不敢打，下回再说
                self._skips = self._weak = 0
            else:
                self._skips, self._weak = self._skips + (not self._hurt), self._weak + self._hurt       # 打着过、没打倒的，和没找到、去不了不是一回事：另外数，多试几处再停
            if self._skips >= self.limits.skips or self._weak >= 2 * self.limits.skips:
                self._save()
                return self._clean(f"连续 {self._weak} 处都打着了、没打倒（{reason}）" + "，可以把世界等级选低一点" * self.above if self._hurt else f"连续 {self._skips} 处都没打成（{reason}）")
            self._say(f"「{self.spot.name}」先跳过：{reason}")
        else:
            if self._shut(self.spot) and self.spot.key not in self._told:
                self._told.add(self.spot.key)
                self._say(f"「{self.spot.name}」先不去：{reason}")
            self._blocked += 1
            if self._blocked >= len(self.tour.spots):
                return self._clean(NOWHERE if any(map(self._off, self.tour.spots)) else self._too_hard() if self.run["spent"] else NO_CAVE)
        return self._onward(missed=count or high or tired)            # 今天都不去的那几处，回回都是马上跳过，不是碰巧快

    def _room_for(self, k, first, away):
        """回去补第 k 处，来不来得及在第一处重生以前赶回去。away 是到那里几秒，这一圈还没转完的，连后面几处要的也算上（_ahead_s）。主人 2026-12-29：「只要从第一只杀的奇波开始算10分钟倒计时，能接上第一只奇波死亡后刷新的时间就可以」。
        还不知道第一处几时重生的，照这一圈忙了多久算。"""
        now, spots = self.port.now(), self.plan.spots
        until = self.run["due"].get(spots[first].key, 0.) if first is not None else 0.
        if until <= now:
            return self.run["lap"] + away <= MAKE_UP_LAP_S
        return now + away + MAKE_UP_FIGHT_S + leg(spots[k], spots[first], self.plan.pace) <= until

    def _ahead_s(self, index):
        """从第 index 处起，这一圈剩下的几处还要几秒：照各处最近一回花的，没去过的照估计、宁可估慢。这一圈转完了（None）的是 0。"""
        slow = max(1., self.run["pace"]) if self.run["last"] else SLOWER
        rest = {s.key for s in self.plan.spots[index:] if not self._shut(s)} if index is not None else ()
        return sum((self.run["plain"].get(s.key) or [guess * slow])[0] for s, guess in zip(self.tour.spots, self.tour.each_s) if s.key in rest)

    def _wait_for(self, k, away):
        """走 away 秒到第 k 处，还要干等几秒才重生。早就到点了的是负数。"""
        return self.run["due"].get(self.plan.spots[k].key, 0.) - self.port.now() - away

    def _next_up(self, index, ahead, away):
        """接着该去第几处、要先放一放哪几处：(第几处, [先放着的])。到了还要干等很久、再后面那处却先到点的，先放一放。只算，不记账。"""
        passed = []
        while MAKE_UP and getattr(self.port, "makes_up", False) and index is not None:
            rest, k = [], ahead(index + 1)
            while k is not None:
                rest += [] if self._shut(self.plan.spots[k]) else [max(0., self._wait_for(k, away(k)))]
                k = ahead(k + 1)
            if not rest or self._wait_for(index, away(index)) <= LATER_S + min(rest):
                break
            passed.append(index)
            index = ahead(index + 1)
        return index, passed

    def _due_first(self, index, ahead, away):
        """接着该去第 index 处。先放一放的，这一圈转完再来：上一圈末才补着打掉的就是这样。"""
        index, passed = self._next_up(index, ahead, away)
        self._owed += passed
        self._bare.update(passed)
        self._put_off.update(passed)
        self._late.update(passed)
        return index

    def _onward(self, missed=False):
        """去下一处。missed：这一处没打成。真花了几秒照记，另外记下平常该花几秒，去不去它照那个算。"""
        key, plain, blank = self.spot.key, self.run["plain"], self.run["blank"]
        got = self._got + max(getattr(self.port, "fell_there", lambda key: 0)(self.spot.key), self._warded)
        before = self.run["took"].get(key, ())
        redo = self._redo
        self._strayed += self.run["here"] if redo and self._dear else 0.
        self._dear = False
        if self._making:                                     # 去过了，不再算先放着的
            self._late |= {self.run["index"]} if got and self.run["index"] in self._bare else set()          # 头一回一只没打着、这回才打掉的：重生往后推了十分钟。打掉过几只的不推，还拿得来算
            self._bare.discard(self.run["index"])
            self._put_off.discard(self.run["index"])
        if got:
            blank.pop(key, None)
        elif not redo and not self._shut(self.spot):
            blank[key] = blank.get(key, 0) + 1
        if redo and before:                                  # 回来补的：花的几秒加在这一圈头一回那一笔上，不另算一圈，也不当成这一处平常要花的
            self.run["here"], before = self.run["here"] + before[0], before[1:]
        else:
            guess = dict(zip((s.key for s in self.tour.spots), self.tour.each_s)).get(key, 0.) if missed else 0.
            plain[key] = [max(self.run["here"], guess * max(1., self.run["pace"])), *plain.get(key, ())][:2]          # 没打成就走的，走得快是白捡的，下一回不一定
        self.run["took"][key] = [self.run["here"], *before][:2]
        self.run["here"], self.run["lap"] = 0., self.run["lap"] or 0.
        ahead = lambda start: next((i for i in range(start, len(self.plan.spots)) if self.plan.spots[i].key not in self.run["out"]), None)
        if MAKE_UP and getattr(self.port, "makes_up", False) and not redo and self.run["index"] not in self._owed and not self._shut(self.spot) and (
                (missed or self._got < floor(self.plan.wanted(self.spot))) and self._got + getattr(self.port, "fell_there", lambda key: 0)(self.spot.key) < floor(self.plan.wanted(self.spot))):          # 在挨着的那一群跟前已经打倒的也算
            self._bare |= {self.run["index"]} if not self._got else set()
            self._owed.append(self.run["index"])             # 主人 12-28：一只都不漏。没打够的，这一圈转完以前再去一回
        index = self._back_to if self._making else ahead(self.run["index"] + 1)
        self._making = False
        away = lambda k: leg(self.spot, self.plan.spots[k], self.plan.pace)
        index = self._due_first(index, ahead, away)
        owed = [k for k in self._owed if k != self.run["index"] and self.plan.spots[k].key not in self.run["out"]]          # 就是刚离开的这一处：马上再去也是一样
        owed = [k for k in owed if k not in self._put_off or self._wait_for(k, away(k)) <= 10.]          # 先放着的，到了点才去
        owed = [k for k in owed if k in self._put_off or self.plan.spots[k].key in self._unstruck or not FROM_VISIT or not -self.limits.settle - LAST_S < self._wait_for(k, away(k)) <= SOON_S]          # 正赶上打掉的那几只重生的不回去补：边打边冒（_hatching）
        rest = self._ahead_s(index)                          # 这一圈还有工夫才去，顺路的也一样：多半本来就没出满，回去三回空两回，五十几秒才多打一只，去下一处二十秒就一只（玩家 1.2.8 两晚，2026-12-31）。一只都没打着的，没工夫也去，一圈里为它们最多多花 MAKE_UP_MORE_S
        after = index if index is not None else self._next_up(ahead(0), ahead, away)[0]          # 不回去的话，马上去的是这一处
        first = next((i for i in range(len(self.plan.spots) if index is None else index) if i not in self._late and self.plan.spots[i].key not in self.run["out"] and not self._shut(self.plan.spots[i])), after if index is None else ahead(0))          # 赶得回哪一处：圈首的。先放着、圈末才打的，圈末回去才打着的，都不能拿来算：它们离重生还有十分钟，算出来总是有工夫，越补越长（20261231_222744 第 5 到 7 圈）
        room = {k: self._room_for(k, first, away(k) + rest) for k in owed}
        more = lambda k: away(k) + MAKE_UP_FIGHT_S + (leg(self.plan.spots[k], self.plan.spots[after], self.plan.pace) - away(after) if after is not None else 0.)
        owed = [k for k in owed if k in self._put_off or room[k] or k in self._bare and self._strayed + more(k) <= MAKE_UP_MORE_S]
        if owed and (index is None or away(min(owed, key=away)) <= MAKE_UP_S):          # 顺路的当场就去，不顺路的等这一圈转完
            self._back_to, index, self._making = index, min(owed, key=away), True
            self._owed.remove(index)
            self._dear = index not in self._put_off and not room[index]
            self._say(f"「{self.plan.spots[index].name}」" + ("快重生了，现在过去" if index in self._put_off else "刚才没打够，再去一回"))
        if index is None:
            self._owed, self._bare, self._put_off, self._late, self._strayed = [], set(), set(), set(), 0.
            self.run["rounds"] += 1
            self._lap()
            index = self._due_first(ahead(0), ahead, away)
        self.run["index"], self.run["trialed"], self._hurt, self._got, self._falls = index, 0, False, 0, []
        self._after, self._warded, self._warm = None, 0, None
        self._save()
        return self._go("travel")

    def _spend(self, seconds):
        """刚过去的这几秒记到这一处头上，去了没打成的也算。头一程不算：人原来在哪、离得多远，和转一圈多久没关系；头一回没去成、又去的那一回算。处理特殊奇波、等用户、掉了线重新进游戏的也不算。"""
        if self.run["lap"] is None and (self.phase in ("watch", "fight") or self.phase == "travel" and self._doing and self._doing.tries > 1):
            self.run["lap"] = 0.
        if self._step_of in BUSY and self.run["lap"] is not None and not self.run["special"] and self._fixing != "lost":
            self.run["lap"] += seconds
            self.run["here"] += seconds
        elif self._step_of == "rest" and self.run["lap"] is not None and not self.run["special"] and self._fixing != "lost":
            self.run["wait"] += seconds

    def _rates(self):
        """算「哪几处去、哪几处先不去」的三样：rate(去的几处) 每小时该出几只特殊奇波、打倒几只，waits(去的几处) 转完一圈还要不要站着等，usual 各处平常去一趟要几秒。
        平常几秒：最近两回里快的那回，补打的不算；只去过一回的，另一回照估计。偶然慢一回的不当成慢，两圈都慢才是真慢。放下的照它平常花的，不跟着这一圈放大。"""
        run, plan, pace, slow = self.run, self.plan, self.plan.pace, max(1., self.run["pace"])
        usual, came = {}, {}
        for s in plan.spots:
            tour = self.tour if s.key not in run["out"] else replace(plan, spots=tuple(o for o in plan.spots if o is s or o.key not in run["out"]))
            k = [o.key for o in tour.spots].index(s.key)
            came[s.key] = leg(tour.spots[k - 1], s, pace)
            usual[s.key] = min([*run["plain"].get(s.key, ()), tour.each_s[k] * slow][:2])
        due = {s.key: (0., 0.) if self._shut(s) else (plan.due(i), plan.wanted(s)) for i, s in enumerate(plan.spots)}
        if not any(special for special, _ in due.values()):  # 都不出特殊奇波的，照只数
            due = {key: (kills, kills) for key, (_, kills) in due.items()}
        stay = {key: max(0., usual[key] - came[key]) for key in usual}

        def busy(going):
            """少了一处，它后面那处就得从前一处过去：路上照估计的差几秒补上。"""
            order = [s for s in plan.spots if s.key in going]
            return sum(usual[s.key] + leg(before, s, pace) - came[s.key] for before, s in zip((order[-1], *order[:-1]), order))

        # 每一处从走开那一刻起算重生：在哪处待得最久，一圈就至少比十分钟长多久，不去它就不用等那么久。真的没有那么长的（先倒的先出来，到了就看得见），照上一圈量到的往回扣
        now = [s.key for s in self.tour.spots]
        early = max(0., plan.lap + max(stay[key] for key in now) - (run["whole"] or busy(now)))
        turn = lambda going: plan.lap + max(0., max(stay[key] for key in going) - early)

        def rate(going):
            time = max(1., turn(going), busy(going))
            return tuple(sum(due[key][k] for key in going) / time for k in (0, 1))

        return rate, lambda going: busy(going) < turn(going), usual

    def _full(self, going):
        """比开头少了不止 LESS 处的，把划算的补回来，补到只差这么多（主人 2026-12-30：「最多减 3 处」）。今天去不了的也算少了的。返回补了哪几处。"""
        away, blank, back = self.run["away"], self.run["blank"], []
        shut, rate = {s.key for s in self.plan.spots if self._shut(s)}, self._rates()[0]
        least = len(self.plan.spots) - len(self.plan.later) - LESS
        while len(going - shut) < least and (rest := [s.key for s in self.plan.spots if s.key not in going and s.key not in shut]):
            back.append(max(rest, key=lambda key: (blank.get(key, 0) < BLANK_LAPS, rate(going | {key})[0])))          # 老是白跑的，没有别的了才拿它凑
            going.add(back[-1])
            away.pop(back[-1], None)
        return back

    def _lap(self):
        """转完一圈，看下一圈去哪几处每小时打得最多（hunt.md「哪几处先不去」）。少去一处真能多打 WORTH 倍才先不去，一圈最多减一处，任何时候最多比开头少 LESS 处，过 LOOK_LAPS 圈再去试一次；
        加回来用同一把尺子，站着等过的一直加到不用等。连着 BLANK_LAPS 圈一只都没打到的，不用站着等的时候先放下，也是过几圈再去看。"""
        run, plan, spots, took = self.run, self.plan, self.tour.spots, self.run["took"]
        lap = sum((took.get(s.key) or [guess])[0] for s, guess in zip(spots, self.tour.each_s))         # 一处一处加，不看这一圈从哪里数起：断了再开，可能从别处排起，还没去过的先照估计
        lap += 0. if run["last"] else leg(spots[-1], spots[0], plan.pace)              # 头一圈少了从最后一处回到头一处的那一程，照估计补上
        begun, waited = run["last"] is not None, run["wait"]
        run.update(lap=0., last=lap, size=len(spots), wait=0., whole=lap + waited if waited > STOOD_S else 0.)
        rate, waits, usual = self._rates()
        away, blank, named = run["away"], run["blank"], {s.key: s for s in plan.spots}
        going, shut = {s.key for s in spots}, {key for key, s in named.items() if self._shut(s)}
        called = lambda keys: "、".join(f"{named[key].site}「{named[key].name}」" for key in keys)
        again, look = [], []
        for key in [key for key in named if key in away]:
            away[key] -= 1
            if away[key] <= 0:                               # 放下几圈了，再去一次
                del away[key]
                (look if blank.get(key, 0) >= BLANK_LAPS else again).append(key)
                blank[key] = min(blank.get(key, 0), BLANK_LAPS - 1)          # 还是一只没有的，转完马上又放下
        going |= {*again, *look}
        more, fill = [], self._full(going)
        room = lambda: len(going - shut) > len(plan.spots) - len(plan.later) - LESS
        spare = lambda key: key not in shut and len(going) > 1 and all(any(line.at(named[k]) for k in going - {key} - shut) for line in plan.lines if line.at(named[key]))          # 不去它也行：它那几系，今天另外还有别处去得了
        better = lambda: max(((rate(going | {key})[0], -i, key) for i, key in enumerate(named) if key not in going | shut and blank.get(key, 0) < BLANK_LAPS), default=(0., 0, ""))
        dead = next((key for key in named if key in going and blank.get(key, 0) >= BLANK_LAPS and spare(key)), None) if not waits(going) else None          # 反正要站着等的，去看一眼不亏
        if dead and not room() and better()[2]:              # 已经不能再少了：拿放下的换它
            more.append(better()[2])
            going.add(more[-1])
        less = dead if dead and room() else None
        if less:
            going.remove(less)
            self._say(f"{called([less])}连着 {BLANK_LAPS} 圈一只都没打到，先不去，过几圈再去看一次")
        while (one := better())[0] > rate(going)[0] * (1. + 1e-9):
            more.append(one[2])
            going.add(one[2])
            if not waits(going):                             # 不用站着等了：还要不要再加，等量过这一圈再说
                break
        if again or look or more or fill:
            self._say("下一圈" + "，".join([f"再去{called(again)}试一次"] * bool(again) + [f"再去{called(look)}看一眼，前几回一只都没打到"] * bool(look) + [f"加上{called(more)}，每小时打得更多"] * bool(more) + [f"加上{called(fill)}"] * bool(fill)))          # fill 是凑数的（今天有几处去不了），不见得打得更多
        if begun and not less and not more and not fill and room() and (some := [key for key in named if key in going and spare(key) and key not in (*again, *look)]):          # 有别处要回来试的，也照样减：不然几处慢的轮着回来，每处都要多去几圈
            was, gain = rate(going), lambda key: min(new / old for new, old in zip(rate(going - {key}), was) if old) if any(was) else 0.          # 特殊奇波、只数都得更多才减：只多一样的不算
            less = max(some, key=gain)
            if gain(less) > WORTH:
                going.remove(less)
                self._say(f"从下一圈起先不去{called([less])}：来回一趟要 {clock(usual[less])}，只打得到 {plan.wanted(named[less]):g} 只左右，这点时间去别处打得更多。过几圈再去试一次")
            else:
                less = None
        if less:
            away[less] = LOOK_LAPS
        for key in more:
            away.pop(key, None)
        self._take(going)
        known = [(run["plain"][s.key][0], guess) for s, guess in zip(self.tour.spots, self.tour.each_s) if run["plain"].get(s.key)]
        if known:
            run["pace"] = max(.01, sum(real for real, _ in known) / max(1., sum(guess for _, guess in known)))

    def _take(self, going):
        """下一圈就去这几处。"""
        out = self.run["out"]
        out[:] = [*(key for key in out if key not in going), *(s.key for s in self.plan.spots if s.key not in going and s.key not in out)]
        self.tour = self.plan.without(out)

    def _closed(self):
        """这一处已经清完，正在甩掉追着的时候被打断了：接着来就从下一处开始，别在原地等它重生。"""
        if self.phase == "leave" and self._after == ("done", "") and not self.run["special"]:
            self._onward()

    def _tired(self, look):
        if self.heals:
            wait = self._leave("tired", "队里有人倒下了" if look.why else "血不多了")
            self._pinned = self._bled = True                 # 直接传送到传送点：血当场就满，用不着停下来叫人
            return wait
        wait = self._leave("pause", look.why or self._low_blood())
        self._pinned = self.guards                           # 停下来等人以前先到安全的地方：在它们跟前跑二十几秒，血还在掉（20261231_040905 从满血跑到三成）
        return wait

    def _low_blood(self):
        return f"血量低于 {self.rules.hp_floor:.0%}，先停下。补好血再点继续" + "；老是这样的，下回把世界等级选低一点" * self.above

    def _beaten(self, reason, high=False):
        """要打的就在眼前，没打成：隔够了再来，它们还站着也不急着进去。high：飞得太高，够不着。
        这一处马上就重生的（BACK_S），打的是路过的、上回留下的：甩开它，回去接着等，不算没打成。等的时候打起来、收场时已经过了点的也一样：新的一批刚出来，回去从头打。"""
        self._failed[self.spot.key] = self.port.now() + self.limits.retry
        self._fed_at = self.port.now()
        left = self.run["due"].get(self.spot.key, 0.) - self.port.now()
        if not self._redo and (0. < left <= BACK_S or left <= 0. and self._premature()):          # 回来补的不在这里等下一批
            self._failed[self.spot.key] = self.port.now() + left          # 到点就打，那以前看得到也不进去
            self._warm = self.spot.key if self._got else self._warm
            self.run["trialed"], self._got, self._hurt, self._falls = 0, 0, False, []       # 新的一批从头数
            return self._leave("rest", reason)
        return self._leave("high" if high else "skip", reason)

    def _premature(self):
        """这一回是不是还没到重生的时候就开始找、开始打的。回去以后再开始的就过了点，再打不成照常跳过，不会来回转。"""
        return self._early is not None if self.phase == "fight" else self._since is not None and self._since < self.run["due"].get(self.spot.key, -inf)

    def _leave(self, then, reason):
        self.port.cease()
        self._after, self._fled, self._bled, self._there = (then, reason), 0, False, self._step_of in ("rest", "watch", "fight")
        self._from_key, self._carried = self.spot.key, False
        return self._go("leave")

    def _p_leave(self, look, now):
        special = self.run["special"]
        if (wait := self._met(look)) is not None:
            return wait
        if self._pinned:
            self._since = now if self._since is None else self._since
            if self._doing is None and not look.clear and now - self._since < MAYBE_S:
                return self.limits.beat
            if self._doing is None and look.hp is not None and look.hp < self.rules.hp_floor:
                self._bled = True                            # 到了没人追的地方再停下叫人，不停在它们跟前挨打
            return self._escape()
        if self._doing is None and look.fighting is False and not (special and special["stirred"]):
            return self._left()
        result = self._do("retreat", most=None if special and not self.guards else 1)             # 旁边没有特殊奇波的，一回跑不开就传送走，不用一直跑。投过卡、挨过打的，敌人可能只是在镜头外面，头上又没有标记：一眼没看到血条不算，要真的跑开一次
        if result is None:
            return self.limits.beat
        if result.seen and (wait := self._met(replace(look, minimap=SOME, faint=result.faint))) is not None:
            return wait
        if result.ok:
            if special:
                special["stirred"] = False
            return self._left()
        if result.value == HANDS:                            # 不是跑不开，是手用不了：照实说，别说成脱离不了战斗
            why = result.note.rstrip("。")
            return self._hand_over(why) if special else self._pause(f"{why}。想接着打就点继续", his=True)
        chased = result.value == CHASED
        if special and self.guards:                          # 主人 2026-12-30：特殊的「必须标出然后跑走或者捕捉」。标好了，跑不开就传送走，不站在那里挨打
            return self._bolt(special)
        if special:                                          # 它还在旁边，不能传送走
            return self._hand_over("旁边有别的奇波一直追着，没跑开" if chased else UNSURE_RUN)
        if self._after and self._after[0] == "rest":       # 回原地等重生，多半又被追上：换一处，这里过一会儿再来
            self._after = "skip", "旁边一直有奇波追着" if chased else UNSURE_RUN
        self._say(("有奇波一直追着，跑不开" if chased else UNSURE_RUN) + "，先传送走")
        self._pinned = True
        return self.limits.beat

    def _met(self, look):
        """走开的时候才看到一只特殊奇波：停下，不走。说好先不管的不算。没有返回 None。"""
        if self.run["special"] or not look.found or self._ignored(look):
            return None
        return self._spotted(look, look.place or (self.spot.where if self._there else None))

    def _escape(self):
        """传送到下一处上空，骑着坐骑停着：在天上就没有谁追得着，接着该停的停、该去下一处的去。
        旧约定是再跑两回、还不行就整趟收工，人站在原地，还说「脱离不了战斗」，其实可能根本没打起来（两位玩家 2026-12-24）。退回去：_p_leave 里不设 _pinned，FLEES 改回 3。"""
        special = self.run["special"]
        was = self._back.phase if self._back is not None else ""
        rests = self.heals and (was == "heal" or self._bled and not special and was not in ("ask", "paused"))          # 血少的传送到传送点站着，血当场就满。正等着血又给咬走的也一样：骑到天上去就看不到血了。旁边有特殊奇波的、正停着等他的照旧
        result = self._do("heal" if rests else "escape", most=1, place=self._elsewhere())
        if result is None:
            return self.limits.beat_go
        self._carried = rests and result.ok
        if result.ok:
            if special and self.guards:
                special["stirred"] = False                   # 传走了，不用再跑开一回
            return self._left()
        if self.held:                                        # 传到一半用户按了暂停、停止：下一步照他的办，不算没走成
            return self.limits.beat
        self._fled += 1
        if self._fled < FLEES * (1 + rests):                 # 三位都倒下以后，那一屏要十几秒才出来，这中间大地图打不开：多试两回，等到它出来。再看一眼：也许这会儿已经没有谁追着了
            wait = self._go("leave")
            self._pinned = self.guards or rests
            return wait
        if self._back is not None and self._back.phase in ("ask", "paused"):          # 停着等他的时候走不成：接着等，说清楚
            wait = self._go_back(False)
            self.alarm, self._peeked = "角色在挨打，没能走开，快去看一眼", self.port.now() + FED_S
            self._say(self.alarm)
            return wait
        if special and self.guards:
            return self._hand_over(f"旁边有别的奇波在打，跑不开，也没能传送走{self._because(result)}")
        return self._clean(f"旁边可能还有奇波在追，跑不开，也没能传送走{self._because(result)}")

    def _elsewhere(self):
        """传送走去哪里：下一处上空。"""
        n, spots, out = self.run["index"], self.plan.spots, self.run["out"]
        ahead = [s for s in (*spots[n + 1:], *spots[:n]) if s.key not in out and not self._shut(s)]
        return tuple((ahead or [self.spot])[0].where)

    def _left(self):
        self._fled = 0
        special = self.run["special"]
        if special:
            special["back"] = False
        if self._back is not None and self._after and self._after[0] == "back":
            return self._go_back(True)
        if special:
            if special.get("shaken", 0) > (self.rules.on_special == "capture"):          # 要抓的回去再试一回；只提醒的、又被打跑的，在安全的地方叫他
                return self._hand_over("那里有奇波一直在打人，人先传送走了")
            if not self._checked:                            # 头一问还没答，它就来咬了：他还没同意开始，不调等级、不用卡，只叫他
                return self._hand_over("还没开始刷，它就来咬人了，人先走开了")
            return self._go(self._special_next())
        then, reason = self._after or ("skip", "")
        if then == "pause":
            return self._pause(reason)
        if then == "done":
            wait = self._onward()
        elif then == "tier":
            self._shaken, wait = True, self._go("read")
        elif then == "rest":
            wait = self._go("travel")                        # 跑远了的先回来；没到重生的时候，到了那里自己会歇着
        else:
            wait = self._skip(reason, count=then == "skip", high=then == "high", tired=then == "tired")
        if self.heals and self._bled and not self._cleaning:
            return self._rest_up()
        return self._pause(self._low_blood()) if self._bled and not self._cleaning else wait          # 先把这一处记好再停：打完了的，接着来去下一处，不回来干等重生

    # ---- 挨打就还手（主人 2026-12-30）----
    @property
    def guards(self):
        return FIGHT_BACK and getattr(self.port, "guards", False) is True

    @property
    def _step_of(self):
        """手上是哪一步。还手、躲开是插进来的，算原来那一步的。"""
        return self._back.phase if self._back is not None else self.phase

    def _rare_near(self):
        """旁边是不是有一只碰都不能碰的：正等着处理的、说好先不管的、碰过没看清下落的。认不出人在哪、账上又有的，当在旁边。"""
        s, here = self.run["special"], getattr(self.port, "whereabouts", lambda: None)()
        here = here or (tuple(self.spot.where) if self._step_of in ("rest", "watch", "fight") or self._there and self._step_of == "leave" else None)
        if s and (s["seen"] or s["here"]) and (here is None or s["place"] is None or dist(here, s["place"]) <= NEAR_M * (2 if s.get("guess") else 1)):
            return True
        if here is None:
            now = self.port.now()
            return bool(self.run["left"]) or any(row["region"] == self.plan.region and row["until"] > now for row in self.ledger["off"])
        return any(dist(here, p) <= NEAR_M for p in self.run["left"]) or self._barred(here, NEAR_M)

    def _beset(self, look, now):
        """每一步都先过这里：自己挨打了，先放下手上的，还手或者走开。没挨打的、这一步自己会办的，返回 None，一点工夫都不多花。"""
        if not self.guards or not (look.hit or self._struck) or look.scene != "world":
            return None
        self._struck, self._hit_at, special = False, now, self.run["special"]
        if self.phase in ("guard", "watch", "check", "ask", "paused", "done") or self.phase == "heal" and self._heal_at is not None and now - self._heal_at > HEAL_S:          # heal：传送到哪里都有谁跟着咬的，满一分钟就照没回满办，别一直传
            return None
        if self._cleaning:
            return self._get_out()
        if self.phase == "fight":
            self.port.rile()
            return None
        if self.phase == "leave":
            return self._hit_leaving(look, now)
        if special and (self._rare_near() or look.found):        # 离它几十米，小地图边上看得到它（追着咬过来的说不准也是它）：一样不打，只走。以前这时候什么都不做，一直挨打
            catch = self.rules.on_special == "capture" and not special["watched"] and (look.found or self._doing is not None and self._doing.name == "throw")
            return None if catch and self.phase in ("confirm", "act") else self._shake_off(special)          # 要抓的认准了就抓，抓它的那一套自己会躲
        if look.found and not self._ignored(look):           # 照看到特殊奇波的那一套走
            return None
        return self._blow(look, now)

    def _blow(self, look, now):
        """挨打了：还手，还是走开。血太少、刚才没打成、旁边有碰不得的，走开。"""
        self._hit_at, low = now, look.hp is not None and look.hp < self.rules.hp_floor
        if self._cleaning:
            self.question = None
            self._get_out()
            return self._go("clean")
        if look.found and not self.run["special"] and not self._ignored(look):           # 停着等人的时候来咬的就是一只特殊的：不先摆出还手的架势，直接走
            self._hold_on(now)
            return self._spotted(look, look.place)
        fed = now - self._fed_at < FED_S
        if fed and not low and self.phase == "travel" and getattr(self.port, "along", False) is True and self._doing is None:          # 够不着、没打完的，本来就要骑上坐骑走了
            return None
        if low or fed or self._rare_near():
            return self._dodge(low)
        if self.phase == "rest" and look.targets and self._hatching(now):          # 先出来的那几只咬上来了：不等了，照打这一处的办。当成路过的还手，打一半走开，白记一次没打成（20 秒里后几只还在冒，新露面的照旧看满两秒）
            self._here_at = now
            return self._go("watch")
        return self._guard(now)

    def _hold_on(self, now):
        """记下手上做到哪一步。已经记着的不改：还着手又要躲开，回的还是头一步。"""
        if self._back is None:
            job = self._doing if self._doing is not None and self._doing.wait_until else None
            if job is not None:
                self._doing = None
            self._back = _Held(self.phase, now, (self._since, self._good_at, self._read_at, self._again_at), self._after, job)

    def _guard(self, now):
        self._bouts = self._bouts + 1 if now - self._bout_at <= AGAIN_IN_S else 1
        self._bout_at = now
        if self._bouts > GUARDS:
            self._fed_at = now
            return self._dodge(False)
        self._hold_on(now)
        self._low = 0
        self.port.cease()
        self._quietly(self.port.notify, "挨打了，先还手")
        return self._go("guard")

    def _dodge(self, low):
        """不打，传送走。回来接着做原来那一步；人是在哪一处旁边等的，换一处。"""
        self._hold_on(self.port.now())
        back = self._back
        if back.phase in ("rest", "watch", "leave"):
            then, reason = back.after if back.phase == "leave" and back.after else ("tired", "血不多了") if low and self.heals else ("skip", "旁边一直有奇波追着")
            wait = self._leave(then, reason)
            self._back = None
        else:
            wait = self._leave("back", "")
        self._bled, self._pinned = low, True
        self._quietly(self.port.notify, "挨打了，" + ("血不多了" if low else "旁边有不能碰的特殊奇波" if self._rare_near() else "打不掉") + "，先传送走")
        return wait

    def _go_back(self, moved):
        """还完手、躲开了，接着做原来那一步。moved：人已经不在原地。在等的钟、花了多久都不重来。"""
        back, self._back, low, self._bled = self._back, None, self._bled, False
        now = self.port.now()
        lost, self._bout_at, self._after = now - back.at, now, back.after
        if back.phase in ("ask", "paused"):
            self._drop()
            self._quietly(self.port.release)                 # 又停下等人了：手收起来
            self.phase, self._last, self._peeked = back.phase, None, now
            self._pinned = self._retreated = False
            if back.phase == "paused":
                self._hold, self._held_at, self.message = True, self._quit, self._words
            return self.limits.beat
        if back.phase == "leave":                            # 正要走的时候还的手：已经没有谁追着了
            self._go("leave")
            self._after = back.after
            return self._left()
        phase = "travel" if moved and back.phase in ROTATE else "read" if self.tier is None and back.phase in ("lower", "raise", "ease") else back.phase
        wait = self._go(phase)
        if phase == back.phase:
            self._since, self._good_at, self._read_at, self._again_at = (at and at + lost for at in back.marks)
            self._doing = back.job
        self._retreated = True                               # 刚打完、刚走开，不用再跑一回
        if back.phase == "heal":                             # 站在传送点等血的时候又挨咬，已经又传送过一回：接着看血，那一分钟不重来
            self._healed = self._healed or self._carried
            return wait
        if low and self.heals:
            return self._rest_up()
        return self._pause(self._low_blood()) if low else wait

    def _p_guard(self, look, now):
        """还手：打到没有谁再打我为止。打不掉的、血太少的走开，不硬拼。"""
        self._since = now if self._since is None else self._since
        if look.found:
            return self._dodge(False) if self.run["special"] or self._ignored(look) else self._spotted(look, look.place or (self.spot.where if self._step_of in ("rest", "watch", "fight") else None))
        self._tell_fended(look)
        self._worn_at = max(self._worn_at or now, self._fell) if look.worn else None          # 刚倒过一只的从它倒下算：两眼之间又打着了下一只，看不到「一滴没掉」那一刻
        self._low = self._low + 1 if look.hp is not None and look.hp < self.rules.hp_floor or self._fading(look, now) else 0
        if self._low > 1:                                    # 一眼读错不算
            return self._dodge(True)
        if self._rare_near():
            return self._dodge(False)
        failed = bool(look.why) and look.targets is None
        if failed and look.clear and self._fresh and not look.hit and not look.fighting:          # 转了一圈谁都没有，也没再挨咬：多半是血看错了，接着做原来那一步，不为它传送走。真有谁远远地打的，过几秒又来，三回以后照样走
            self.port.cease()
            return self._go_back(False)
        if look.hit:                                         # 单子上那一位叫不上来的，不干等着挨打
            self.port.rile()
        if not failed and (not self._steady(look, now, 0.) or look.targets is None):
            self.port.cease()
            if now - (self._good_at or self._since) <= self.limits.unsure:
                return self.limits.beat
            failed = True                                    # 一直看不清是不是特殊奇波：一下都没打，走开
        if failed or look.targets and self._losing(look, now) or look.targets and now - self._since > GUARD_S and now - self._fell > GUARD_FELL_S:
            self._fed_at = now
            return self._dodge(False)
        self._good_at = now
        if not look.targets:
            self.port.cease()
            return self._go_back(False)
        self._hit(look)
        return self.limits.beat

    def _due_s(self, look, now):
        """照这样打，眼前这一只还要几秒倒。一滴血都没打掉、不知道的，是很久。"""
        return (now - self._worn_at) * max(0., 1. - look.worn) / look.worn if look.worn and self._worn_at else inf

    def _losing(self, look, now):
        """照这样打下去，是不是我先倒。"""
        if now - max(self._since, self._fell) < JUDGE_S or not look.drain or not look.worn or look.hp is None:
            return False
        return (look.hp - self.rules.hp_floor) / look.drain * 10. < SURE_LOSS * self._due_s(look, now)

    def _fading(self, look, now):
        """血还没到下限，可是再不走就走不掉了，在那以前又打不倒它。"""
        return look.hp is not None and look.drain > 0. and look.hp < SPARE + look.drain and look.hp - look.drain / 10. * self._due_s(look, now) < SPARE

    def _tell_fended(self, look):
        """还手打倒的记进总数，不算这一处的只数。在这一处跟前打倒的另记一笔（_warded）：到了那里空着的，多半就是打的这几只，不算没打成（_skip）。"""
        if look.counted is None:
            return
        bout, felled, _ = look.counted
        more = felled - (self._guarded[1] if self._guarded[0] == bout else 0)
        self._guarded = bout, felled
        if more:
            self.meter.kills = max(0, self.meter.kills + more)
            self._fell = self.port.now() if more > 0 else self._fell
            here = self.port.whereabouts()
            if here and min(dist(here, at[:2]) for at in (*self.spot.stands, (self.spot.x, self.spot.z))) <= NEAR_M:
                self._warded = max(0, self._warded + more)
                if FROM_VISIT and more > 0 and self._back is not None and self._back.after == ("done", "") and not self._redo and self.spot.respawn_s:          # 打完了正要走，又还手打倒一只：照它倒下算
                    self.run["due"][self.spot.key] = max(self.run["due"].get(self.spot.key, 0.), self._fell + LAST_S + self.spot.respawn_s)
            self._save()

    def _hit_leaving(self, look, now):
        """正要走开的时候挨打。打完了一处、还有别的追着咬的，打掉再走；刚才就没打成的、血少的、旁边有碰不得的，不跑了，直接传送走。"""
        if self.run["special"] or self._pinned:              # 特殊奇波旁边只跑不打
            return None
        low, then = look.hp is not None and look.hp < self.rules.hp_floor, (self._after or ("skip",))[0]
        fed = now - self._fed_at < FED_S
        if fed and not low and getattr(self.port, "along", False) is True:
            return None
        if low or fed or then in ("pause", "tired", "ignore") or self._rare_near():
            self._drop()
            self.port.cease()
            self._pinned = True
            return None
        return self._guard(now)

    def _shake_off(self, s):
        """特殊奇波旁边挨打，咬人的说不准就是它：一下都不打。先跑开看清楚，跑过一回又挨打的，传送走。"""
        if s.get("ran"):
            return self._bolt(s)
        self.port.cease()
        s.update(ran=True, stirred=True, back=False)
        self._save()
        return self._go("leave")

    def _bolt(self, s):
        self.port.cease()
        s.update(shaken=s.get("shaken", 0) + 1, back=False)
        self._save()
        self._say("它旁边有奇波一直在打，跑不开，先传送走")
        wait = self._go("leave")
        self._pinned = True
        return wait

    def _get_out(self):
        """收尾的时候挨打：不还手，传送走再接着收。最多两回。"""
        if self._outs < 2 and self._parting != "go":
            self._drop()
            self._outs, self._parting, self._parked = self._outs + 1, "go", None
        return None

    def _parks(self):
        """整趟结束以前，把人停到安全的地方：骑着坐骑、传送点旁边都算，不是的传送走。返回还在忙没有。
        还没开打就结束的不动他的人；旁边有一只特殊奇波等他去抓的，没在挨打就留在那里。"""
        if self._parked is not None or not self.guards:
            return False
        hot = self.port.now() - self._hit_at < FED_S
        if self._parting or not hot and (not self._begun or self._rare()) or self.port.safe():          # 收尾时已经传送过一回的（成没成都一样），不再传
            self._parked = ""
            return False
        result = self._do("escape", most=1, place=self._elsewhere())
        if result is None:
            return True
        self._parked = result.ok
        return False

    def _soon_s(self):
        """刚才那一眼要是像挨了一下，下一眼早这么多来。"""
        return self.limits.peek - .3 if self._soon else 0.

    def _watch_over(self, look):
        """停着等人的时候看了一眼，挨打了：是他自己按的、他正自己操作着的，返回真，只说一声；别的记进 _call，下一步就动手。"""
        if not self.guards or not look.hit or look.scene != "world":
            self._soon = look.wary
            return False
        if self.phase == "paused" and self._his or self.phase == "ask" and self._hold or self.phase == "ask" and self.question.key == "explain" or self.port.his_turn():          # explain：他还没同意软件替他动手
            return True
        self._call = look
        return False

    def mind(self):
        """任务停着的时候，外面隔一会儿来问一次（hunt_hands._wait）。返回真：停着的人在挨打、不是他自己按的暂停，外面放开暂停，接着叫 step()，办完了又停下来。"""
        now = self.port.now()
        if self.phase not in ("paused", "ask") or not self.waiting or not self.guards or now - self._peeked < self.limits.peek:
            return False
        self._peeked = now
        try:
            look = self.port.peek()
        except Exception:
            logger.exception("停着的时候没看成")
            self._peeked = inf
            return False
        if look is None:
            return False
        said = "角色在挨打，快去看一眼" if self._watch_over(look) else ""
        self._peeked, self._soon = now - self._soon_s(), False
        if self._call is not None:
            self._hold = False
            return True
        if said != self.alarm:
            self.alarm = said
            if self.phase == "paused":
                self.message = f"{self._words.rstrip('。')}。{said}" if said else self._words
            elif said and now - self._nagged >= 60.:         # 问着他的时候他按的暂停：那一问还挂着。一口一口慢慢咬的，别每一口都弹一次
                self._nagged = now
                self._say(said)
        return False

    # ---- 发现特殊奇波 ----
    def _alarm(self, look):
        """刷的时候每一眼都先过这里：三个信号命中一个，或者小地图边上多了箭头，就停手。"""
        there = self.phase in ("rest", "watch", "fight")     # 人就在这一处旁边
        if look.found:
            if self._ignored(look):
                return self._leave("ignore", "那里有一只你说先不管的特殊奇波") if there else None
            return self._spotted(look, look.place or (self.spot.where if there else None))
        if look.edge is None or self._no_marks:
            return None
        if self._arrows is None or look.edge < self._arrows:
            self._arrows = look.edge
        return self._spotted(look, None) if look.edge > self._arrows else None

    def _ignored(self, look):
        if look.new:
            return False
        at = look.place or self.spot.where
        return any(dist(at, p) <= NEAR_M for p in self.run["left"])

    def _bar(self, place):
        """那里的一只特殊奇波碰过了：它可能已经变成敌人，头上没有标记，看不到不算没有，所以不在它旁边开打。返回是不是这一回才封的：先前就封着的，不归这一只管。"""
        if self._barred(place):
            return False
        self.ledger["off"].append({"region": self.plan.region, "place": list(place), "until": till_four(self.port.now())})
        return True

    def _free(self, place, within=SAME_M):
        self.ledger["off"] = [row for row in self.ledger["off"] if row["region"] != self.plan.region or dist(row["place"], place) > within]

    def _forget(self, place, within=SAME_M):
        """放着没抓的那只处理完了，不记了：还记着的话，那里新出的一只会当成它，悄悄放过。"""
        for name in ("left", "placed"):
            self.run[name] = [at for at in self.run[name] if dist(at, place) > within]

    def _barred(self, at, within=SAME_M):
        now = self.port.now()
        return any(row["region"] == self.plan.region and row["until"] > now and dist(row["place"], at) <= within for row in self.ledger["off"])

    def _shut(self, spot):
        """这一处这一趟去不去：旁边有没处理完的特殊奇波的、在飞不进去的山洞里的、老是打不过的不去。"""
        return spot.den in self._dens or spot.key in self.run["spent"] or self._off(spot)

    def _off(self, spot):
        return any(self._barred(at[:2], NEAR_M) for at in (*spot.stands, (spot.x, spot.z)))

    def _touch(self):
        """这一只碰过了：我们投过，或者交给了用户、停着让他自己来，他可能投过。以后看不到它不算没有，那里也不许开打。"""
        s = self.run["special"]
        if s["seen"] or s["here"]:                           # 只看到圆边上多了个箭头的，还不知道有没有这一只
            s["touched"] = True
            s["own"] = self._bar(s["place"] or self.spot.where) or s["own"]

    def placed(self, place):
        """要问他的时候，端口才认出它站在哪，以前的位置是猜的（或者没有）。照真位置再封一次：它可能离下一处更近。猜的那里也还封着，万一认错了呢；他说抓到了才一起划掉。"""
        s = self.run["special"]
        guess = s["place"] or list(self.spot.where)
        if s["own"] and dist(guess, place) > SAME_M:
            s.update(own=False, first=guess)
        s.update(place=list(place), guess=False, rough=False, old=bool(s["old"]))         # 端口只拿开刷以后才标出来的来说
        if s["touched"]:                                     # 还没交给他、只在收尾的，和以前一样不封
            self._touch()
        self._save()

    def _untouch(self, s):
        """说清楚了没动过它，它也没理我们：和没碰过一样。"""
        if s["own"]:
            self._free(s["place"])
        s.update(touched=False, own=False)

    @staticmethod
    def _fresh_marks():
        """抓的时候要记的几样：用掉几张；要不要先真的跑开一次；是不是打着架时看到的，那以后还没见过它的标记；碰过它没有；这一回之前没碰过；
        那个地方是不是为它封的；位置猜错过的，猜的那里也为它封着，在哪；旁边还有没有别的；抓到以后转过一圈、旁边没有别的了；上一回怎么样，等用户把画面弄好再接着；是不是今天开刷之前就标过的，还说不准是 None；
        挨着打跑开过没有、为它传送走过几回；两档的好处坏处说过没有；调高以后把握太小，正要调回打的那一档；调回来了没有；是不是一眼都没看清楚的（Look.faint）。"""
        return {"ran": False, "shaken": 0, "faint": False, "weighed": False, "easing": False, "eased": False, "old": False, "used": 0, "stirred": False, "drawn": False, "touched": False, "clean": True, "own": False, "first": None, "others": False, "alone": False, "end": None}

    def _spotted(self, look, place):
        if self._back is not None:                           # 还手的时候冒出来的：算在原来那一步头上
            self.phase = self._back.phase if self._back.phase not in ("ask", "paused") else "leave"
            self._after, self._back, self.question = self._back.after, None, None
        if not self._quietly(self.port.cease):               # 停手没停成也要先记下这一只，接着去跑开；不记下就没人叫他来抓了
            self._quietly(self.port.release)
        # 上面先停手，别的都往后放。这一眼少掉的可能是变了身的，不算打倒
        if self.phase == "watch":
            self._trial(round(self.plan.wanted(self.spot)))
        self._arrows = None
        self._read_afresh()                                  # 处理它要好几分钟，不算在看等级上：回来还得真去读一次
        drawn = bool(look.found) and look.fighting is not False      # 多半已经被带进来打了：认得出它靠的是头上那行 SPECIAL，标记要等它消了气才有。打到一半停过、关过弹窗、救过人的，回来时在重新找，也一样
        known = self.run["special"]                          # 断了重来的，照停下来那时候说的：看清楚过的、交给他的，不因为这一眼没看清就改口说看错了
        old, faint = known["old"] if known else self._old(look), look.faint and (known is None or known["faint"] and not known["touched"])
        self._found_one(look.found or SOME, place, seen=bool(look.found), guess=look.place is None or look.rough, rough=look.rough, drawn=drawn, stirred=drawn, old=old, apart=look.new, faint=faint, brink=look.brink)
        self._save()
        self._say(f"{OLD if old else '发现'}{look.found}奇波，已经停手" if look.found else "别处多了一只特殊奇波，先停手，看看它在哪")
        return self._go("leave")

    def _found_one(self, kind, place, **more):
        self.run.update(beside=None, special={"kind": kind, "place": list(place) if place else None, "here": False, "back": False,
                        "day": self.day_of(self.port.now()),           # 哪一天碰到的：过了凌晨 4 点它就换掉了
                        "seen": True,                        # 是亲眼看见的，不是圆边上多了个箭头
                        "guess": False,                      # 还说不出它在哪，先当在这一处。看准了再改
                        "rough": False,                      # 位置是照人站的地方写的（Look.rough）
                        "brink": False,                      # 从头到尾只在边上露过方向（Look.brink）
                        "apart": False,                      # 端口说它不是先不管的那只（Look.new）：以后说出来的位置就在那只旁边的，说的是那只
                        "spot": self.spot.key if place and self.phase in ("rest", "watch", "fight", "leave", "again") else "",       # 那时候正在哪一处旁边；在别处的不写
                        "raised": False, "stay": False, "sure": False, "watched": False, "by_user": False, "misses": 0, "throws": 0, **self._fresh_marks(), **more})
        farm_tally.spotted(self)

    def _special_next(self):
        """这只特殊奇波处理到哪一步了。标记都存在检查点里，断了重来也从这里接着走。"""
        s = self.run["special"]
        if self.tier is None or s["by_user"]:                # 用户说自己切过了：先读一眼，别抢着替他切
            return "read"
        if s["stirred"]:
            return "leave"
        if s["easing"]:
            return "ease"
        if s["place"] is None:
            return "locate"
        if not s["here"]:                                    # 调档以前先确认它在，免得它自己跑了却怪到调档头上
            return "confirm" if s["back"] else "return"
        if not s["raised"] and not s["stay"] and self.ledger["raise"] != "vanished" and self.high > self.tier:
            both = "" if s["weighed"] else self.port.weigh(self.high)[1]           # 两边的好处坏处说一次
            s.update(weighed=True, stay=not self.rules.raise_first)
            self._save()
            if both:
                self._say(f"{both}这次不调高" if s["stay"] else f"{both}把握是估的，常常比画面写的低，投卡只看画面。先调高")
            if not s["stay"]:
                return "raise"
        if not s["back"]:
            return "return"
        return "act" if s["sure"] else "confirm"

    def _p_locate(self, look, now):
        result = self._do("locate")
        if result is None:
            return self.limits.beat_go
        old = [*(self.run["known"] or ()), *self.run["left"]]
        fresh = [p for p in result.value or () if all(dist(p, q) > SAME_M for q in old)] if result.ok else []
        if fresh:
            self.run["special"].update(place=list(min(fresh, key=lambda p: dist(p, self.spot.where))), guess=False)
            self._save()
            return self._go(self._special_next())
        if result.ok and result.note == BEYOND and self.run["special"].get("seen") and not self.run["special"]["touched"]:
            return self._resolved("gone")
        if result.ok and not self.run["special"].get("seen"):       # 是早就知道的那只，走远了才变成箭头
            self.run["special"], self._arrows = None, None
            self._save()
            return self._go(self._next())
        self._no_marks = self._no_marks or not result.ok     # 说不出在哪，以后箭头不再打断
        return self._hand_over("")           # 「它的位置没看出来」话里本来就有

    def _p_raise(self, look, now):
        s = self.run["special"]
        if self.ledger["raise"] == "unknown" and not KEPT_PROVEN and not s["watched"]:
            self._touch()                                    # 停着等他的时候，他可能自己投过：答了「不见了」，那里今天也不许开打
            self._save()
            return self._ask("switch", f"接下来要把世界等级调到「{TIERS[self.high - 1]}」再抓。调高以后它还在不在，没人试过，"
                             f"第一次请你看着。它{self._where(s)}。",
                             "我看着，你来切", "我自己切好了", "不切，就在这一档处理")
        if self._chased(look):
            return self.limits.beat
        done = self._set_tier(self.high)
        if done is None:
            return self.limits.beat_go
        s.update(raised=done, stay=not done, back=False, sure=False)
        self._save()
        if not done:
            self._say(f"世界等级没调上去{self._balk}。就在这一档处理")
        return self._go(self._special_next())

    def _p_ease(self, look, now):
        """高的那一档抓不成（把握太小、等级太高、留了一张卡）：调回打的那一档，走回去再抓一次。"""
        if self._chased(look):
            return self.limits.beat
        done = self._set_tier(self.low)
        if done is None:
            return self.limits.beat_go
        s = self.run["special"]
        s.update(easing=False, eased=done, raised=not done, stay=True, back=False, sure=False)
        self._save()
        return self._go(self._special_next()) if done else self._hand_over(f"{s['end'][1].rstrip('。')}。世界等级也没调回「{TIERS[self.low - 1]}」{self._balk}")

    def _on_switch(self, choice):
        s = self.run["special"]
        s["watched"] = True
        if choice.startswith("不切"):
            s["stay"] = True
        if choice == "我自己切好了":
            self.ledger["restore"].setdefault(self.plan.region, {"original": self.tier, "ours": []})
            s["by_user"] = True
            self._save()
            return self._go("read")
        self._save()
        return self._go(self._special_next())

    def _p_return(self, look, now):
        s, fresh = self.run["special"], self._doing is None
        result = self._do("go", place=tuple(s["place"]), spot="")
        if result is None:
            return self.limits.beat if fresh else self.limits.beat_go
        if not result.ok:
            return self._hand_over("回不到它那里" + self._because(result))
        if result.value == "far":                            # 站得远，看不到它不等于不在（奇波走近了才加载），所以不去看它还在不在，直接叫他来
            s.update(touched=True, own=self._bar(s["place"]) or s["own"])         # 只看到箭头、没亲眼看见过的，_touch 不封；他要去抓，可能投过，所以这里先封上
            return self._hand_over("它旁边没有平地，停在了几十米外，要你自己走过去")
        s["back"] = True
        return self._go(self._special_next())

    def _p_confirm(self, look, now):
        """看它还在不在。看见一眼就算在；连续一段时间都看清了没有，才算不在。"""
        self._since = now if self._since is None else self._since
        s = self.run["special"]
        wait = self.limits.calm if s["touched"] or s["drawn"] else 0.
        gone = self._quiet(look, now, wait)
        if not look.found and not gone and now - self._since <= self.limits.confirm_max + wait:
            return self.limits.beat
        if s["raised"] and s["watched"]:
            seen = "我看到它还在" if look.found else "我没看到它了" if gone else "我看不清它还在不在"
            return self._ask("there", f"世界等级已经调到「{TIERS[self.tier - 1]}」。{seen}，请你也看一眼：它还在吗？", "还在", "不见了")
        if look.found:
            if look.found in KINDS:
                s["kind"] = look.found
            s.update(here=True, sure=True)                   # 不当它消了气：定位线程的提醒会留好几秒，也算看到
            self._save()
            return self._go(self._special_next())
        if not gone:
            return self._hand_over("看不清它还在不在")
        if s["faint"] and not s["here"] and not s["touched"]:           # 从头到尾一眼都没看清楚，回来又什么都没有：不为它把人叫来（12-30 玩家白等十八分钟）
            s["own"] = self._bar(s["place"]) or s["own"]     # 说不准就是给打没了：那一处今天不去
            if not all(map(self._shut, self.tour.spots)):    # 封了这一处就没有别处可打的，还是叫他来看一眼：不叫，整趟当场就收工了
                return self._resolved("blur")
        drawn = s["drawn"] and not (s["raised"] and s["here"])          # 调高以前回来看准过它、调高以后又等它消了气还是没有的：是调没了，不用叫人来看
        if s["touched"] or drawn or self._barred(s["place"]):
            return self._hand_over(DRAWN if drawn and not s["touched"] else HIDDEN)
        return self._vanished() if s["raised"] or s["eased"] else self._resolved("gone")

    def _quiet(self, look, now, more=0.):
        """连着一段时间都看清了没有特殊奇波，也没有在打架。打架的时候它头上没有标记，看不到不算没有。"""
        if look.fighting is not False:
            self._clear_since = self._clear_at = None
            return False
        return self._steady(look, now, self.limits.confirm + more)

    def _on_there(self, choice):
        if choice == "不见了":
            return self._vanished()
        self.ledger["raise"] = "kept"
        self.run["special"].update(here=True, sure=True)
        self._save()
        self._say("记下了：调高世界等级以后它还在。以后可以自动先调高再抓")
        return self._go(self._special_next())

    def _vanished(self):
        """调高以后不见了：马上记账、告诉用户，以后不再先调高。"""
        kind, did = self.run["special"]["kind"], "调回" if self.run["special"]["eased"] else "调高"
        self.ledger["raise"] = "vanished"
        farm_tally.resolved(self, self.run["special"], "gone")
        self._came(self.run["special"])
        self.run["special"], self._arrows = None, None
        self._save()
        self._say(f"{did}世界等级以后，那只{kind}奇波不见了，已经记下来")
        return self._ask("vanished", f"{did}世界等级以后，那只{kind}奇波不见了。以后再发现，就在原来的等级直接处理，不再先调高。",
                         "知道了，接着刷", "先停下")

    def _came(self, s):
        """记进账里：刷出来的算在它那一系头上，早先标过的另外数。"""
        if s["old"]:
            self.run["met"] += 1
        else:
            self.run["found"].append(self._whose(s))

    def _on_vanished(self, choice):
        return self._go(self._next()) if choice == "知道了，接着刷" else self._clean("先停下")

    # ---- 捕捉或提醒 ----
    def _p_act(self, look, now):
        self._since = now if self._since is None else self._since
        s, r = self.run["special"], self.rules
        if s["watched"] or r.on_special != "capture":
            return self._hand_over("第一次先由你来抓" if s["watched"] else "")
        if self._doing is None:
            if self._quiet(look, now):
                return self._hand_over(DRAWN if s["drawn"] and not s["touched"] else HIDDEN) if s["touched"] or s["drawn"] or self._barred(s["place"]) else self._resolved("gone")
            if not look.found or not self._fresh:            # 看不清就不投
                return self.limits.beat if now - self._since <= self.limits.confirm_max else self._hand_over("看不清它还在不在")
            if s["throws"] >= self.limits.rounds:
                why = f"走回去试了 {s['throws']} 回，用掉 {s['used']} 张卡，都没抓到"
                return self._go_easy(s, why) if self.eases else self._hand_over(why)
            s.update(throws=s["throws"] + 1, clean=not s["touched"])        # 第几回。用卡的账在卡包那边，投之前先记
            self._touch()                                    # 断在半路，下次也不会在它旁边开打
            if not self._save():
                return self._hand_over("进度存不进去，先不投")
        result = self._do("throw", kind=s["kind"], place=tuple(s["place"]))
        if self._gone:                                       # 抓到一半任务停了：当场放手，不再问他
            return self._give_up(self._gone)
        if result is None:
            return self.limits.beat
        if not result.ok:                                    # 说清楚了没动过手的，和没碰过一样；半路断了、没有回音的，照碰过算
            if s["clean"] and result.value == "untouched":
                self._untouch(s)
            return self._hand_over(result.note.rstrip("。") or "没能开始抓")
        end = result.value
        self._book(s, end)
        if end.get("over"):                                  # 任务已经停了：账记好，把话说完，不再问他，下一眼就会放手
            if end["thrown"] or not end["back"]:
                self._say(end["why"] + end["stuck"])
            return self._resolved(*s["end"]) if end["how"] in ("caught", "gone") else self._retry(s)
        away = end.get("away") and s.get("strays", 0) < STRAYS        # 瞄着的时候他切到别的窗口去了，已经退回大世界。总有个头：老有别的程序抢到前面的，照平常的一回算
        if (self.held or away) and end["how"] == "left" and not end["unsure"]:          # 被暂停、停止打断的，没有卡在飞：不算一回，也不问他，接着来的时候自己退出星结界面
            s["throws"], self._stuck = s["throws"] - 1, end["stuck"]
            s["strays"] = s.get("strays", 0) + bool(away)
            return self._retry(s)
        if not end["back"]:                                  # 还停在介绍页、星结界面里：一个键都不按，先请他弄好
            return self._ask("page", f"{end['why']}{end['stuck']}弄好了、人回到大世界里，告诉我：", "弄好了")
        if end.get("poor") and self.eases:
            return self._go_easy(s, end["why"])
        if end.get("poor") and s["eased"]:
            s["end"][1] = f"高低两档都试过了。{end['why']}"
        return self._ended()

    def _book(self, s, end):
        """抓了一回，先记账、存盘。前几回碰过它的，这一回抓到的说不准就是它：走回来看到的也许是另一只，同一群里种类、等级都一样的分不出来。"""
        s.update(used=s["used"] + end["thrown"], stirred=s["stirred"] or end["stirred"], others=s["others"] or end["others"] > 0, alone=end["alone"] and s["clean"], end=[end["how"], end["why"]])
        farm_tally.identified(s, end)
        self.run["cards"] += end["thrown"]
        if s["clean"] and end["back"] and not (end["thrown"] or end["stirred"] or end["others"] or end.get("away")):          # 画面还停在星结界面里的，要请用户去弄，他可能顺手投一张；切走过的也是：点回画面的那一下就可能投出去一张
            self._untouch(s)
        self._save()

    def _go_easy(self, s, why):
        """高的那一档抓不成：调回打的那一档，走回去再抓，几回从头数。用几张卡照旧由卡包管，不会多投。"""
        s.update(throws=0, easing=True)
        self._say(f"{why.rstrip('。')}。先把世界等级调回「{TIERS[self.low - 1]}」，回去再抓一次")
        return self._retry(s)

    def _retry(self, s):
        """脱战，走回去，看清它还在，再来一回。"""
        s.update(back=False, sure=False)
        self._save()
        return self._go("leave")

    def _on_page(self, choice):
        return self._ended()

    def _ended(self):
        """抓完一回。只有亲眼看清抓到了、画面明写着它跑了，才算处理完；别的都还当它在。"""
        s = self.run["special"]
        how, why = s["end"]
        if how in ("caught", "gone"):
            return self._resolved(how, why)
        if how == "escaped":
            self._say(why or "没抓到，它还在")
            return self._retry(s)
        return self._hand_over(why.rstrip("。") or "没看清投卡的结果")

    def _where(self, s):
        gap, near = self._beside(s)
        if gap == inf:
            return "的位置没看出来"
        return f"在「{near.name}」" + ("旁边" if gap <= NEAR_M else f"往外约 {gap:.0f} 米")

    def _hand_over(self, reason):
        s = self.run["special"]
        self._touch()
        self._save()
        # 头一句就说找到了、在等他。以前走不到它旁边时开头是「回不到它那里」，玩家当成报错（2026-12-24）
        text = (f"{OLD if s['old'] else '找到一只' if self._rare() else '别处多了一只'}{s['kind']}奇波，软件停下来等你抓{'' if reason == GLITCH else '，不是出错'}。"
                f"它{self._where(s)}{f'。{reason}' if reason else ''}")
        self._say(text)
        then, away = ("接着打", "去打别处") if self.rules.after == "continue" else ("收尾", "收尾")
        left = f"（{IDLE_S / 60:.0f} 分钟没人理，就先不管它、{away}）" * (self._times_out and not self._for_him)
        return self._ask("yours", f"{text}。处理完告诉我，我就{then}{left}：", "抓到了", "没抓到", "先不管它", "看过了，没有")

    def _on_yours(self, choice):
        return self._resolved({"抓到了": "caught", "没抓到": "lost", "看过了，没有": "nobody"}.get(choice, "left"))

    def _resolved(self, how, why=None):
        """这一只处理完了。why 是我们自己抓的那一回怎么说的；用户说的、它自己走了的是 None。
        blur 是没看清楚、回去也没有的，nobody 是他去看过、说没有的：多半都是看错了，没投过卡的不算出过一只。blur 说不准就是给打没了，那一处今天不去；nobody 有人看过，照旧去。"""
        s = self.run["special"]
        place = s["place"] or list(self.spot.where)
        self.run["caught"] += how == "caught"
        wrong = how in ("blur", "nobody")
        farm_tally.resolved(self, s, how)
        if (s["used"] or not wrong) and (how != "gone" or s["here"]) and not self._left_before(s) and not farm_tally.only_a_way(s, how):       # 回去一看就没有它的，多半是看错了，不算出过。投过卡的一定真有过。没人去看、只露过方向的，可能在几百米外
            self._came(s)
        if how in ("left", "lost"):                          # 它多半还在原地：以后不再为它停下来。那里照样封着：他可能自己投过，标记没了也不是走了
            self.run["left"].append(place)
            if s["place"] and not s.get("guess"):            # 位置说得准的另外记着：断了接着跑，端口照样认得出它（HuntPort._ours）
                self.run["placed"].append(list(s["place"]))
        elif how != "blur" and not s["others"] and (why is None or s["alone"]):           # 只划掉为它封的。我们自己抓的，还要亲眼转过一圈
            for at in (place if s["own"] else None, s["first"]):
                if at:
                    self._free(at)
        if how in ("caught", "gone", "nobody") and s["place"] and not s.get("guess"):
            self._forget(s["place"])
        if how == "caught" and why is None:
            self._quietly(self.port.over, s.get("target") or "", s["place"])
        nothing = wrong or how == "gone" and not s["used"]            # 用过卡的，跑掉了也算处理完一只
        beside = any(dist(at[:2], place) <= NEAR_M for spot in self.plan.spots for at in (*spot.stands, (spot.x, spot.z)))          # 它离要打的几处都远的，哪一处都照打
        shut = ("" if not self._barred(place) or why is not None and s["others"] or why is None and not beside else "，那一处今天都不去了" if why is None else
                "。先前碰过的那只说不准还在不在，那一处今天都不去了" if not s["clean"] else "。旁边可能还有别的特殊奇波，那一处今天都不去了")
        self._say({"caught": f"抓到了一只{s['kind']}奇波", "lost": "没抓到，记下了", "left": "好，先不管它",
                   "blur": "刚才像有一只特殊奇波，回去看了没有，多半看错了", "nobody": "记下了，那里没有特殊奇波" + "，照旧去打" * (not shut),
                   "gone": f"那只{s['kind']}奇波不在了" if nothing else f"没抓住，那只{s['kind']}奇波跑了，用掉 {s['used']} 张卡"}[how] + shut)
        # 别处还有没有没抓的，换等级以前重新看一遍
        self.run.update(special=None, known=None, again="nothing" if nothing else "done", beside=[place, s["own"]] if why is not None and s["others"] else None)
        self._arrows = None
        self._save()
        return self._go("again")

    def _p_again(self, look, now):
        """再看一眼原地还有没有别的特殊奇波。没有才能动档位、接着打。"""
        if self._since is None:
            self._since = self._again_at = now
        ignored, waited = bool(self.run["left"]) and self._ignored(look), now - self._since
        waited = waited if now - self._again_at <= AGAIN_S else inf               # 每一眼都要三秒以上的电脑，_since 一直被往后推，永远等不到头
        if look.found and not ignored and waited > self.limits.linger:
            return self._spotted(look, look.place or self.spot.where)
        if not ignored and not self._steady(look, now, self.limits.settle) and waited <= self.limits.watch:
            return self.limits.beat
        if self.run["beside"]:                               # 别说处理完了：旁边那只看不到，也不能接着打，交给用户
            place, own = self.run["beside"]                  # 照走回去再抓的那一套：脱战，回来看清它的标记就抓，看不到就交给用户
            self._found_one(SOME, place, here=True, stirred=True, touched=True, own=own)
            self._save()
            self._say(BESIDE)
            return self._go("leave")
        nothing, unmet, self.run["again"] = self.run["again"] == "nothing", self.run["again"] == "unmet", ""
        self._save()
        if not self._checked:                                # 开始前的那一问还没答：接着问，别当他同意了
            return self._go("check")
        return self._go(self._next()) if self.rules.after == "continue" or nothing else self._clean("有一只特殊奇波没人管，先收尾" if unmet else "特殊奇波处理完了")

    # ---- 收尾 ----
    def _clean(self, reason):
        if not self._checked:                                # 用户还没同意开始，就什么都不替他动
            return self._finish(reason)
        self.port.cease()
        self._back, self._struck, self._call = None, False, None
        self._cleaning, self._fixing, self._retreated, self._hold = reason, None, False, self.waiting         # 叫停以前按的暂停不作数了，收尾时再按才算
        return self._go("clean")

    def _p_clean(self, look, now):
        """脱战、把档位调回去、松开按键。哪一步不成都接着往下做，最后说清楚。"""
        self._heed(look)                                     # 先记下再跑开：一跑开，它的标记就看不到了
        if self.guards and self._parting == "go":            # 正挨着打：不跑，不还手（多半是他叫停的），直接传送走
            result = self._do("escape", most=1, place=self._elsewhere())
            if result is None:
                return self.limits.beat_go
            self._parting, self._retreated = "moved" if result.ok else "stuck", result.ok
            return self.limits.beat
        if self._chased(look):
            return self.limits.beat
        if self._last_thing:                                 # 走到最后一件了，不回头读等级：读不出来的会来回转，永远停不下来
            return self._put_back()
        restore = self._restore()
        if restore and not self._keep and not self.leaves:
            if self._parting == "go":                        # 不走「离开」那一套：那边会停下来抓奇波、暂停以后又接着刷
                result = self._do("escape", most=1, place=self._elsewhere())
                if result is None:
                    return self.limits.beat_go
                self._parting = "moved" if result.ok else "stuck"
                return self.limits.beat
            if self.tier is None:
                result = self._do("read_tier")
                if result is None:
                    return self.limits.beat_go
                if not result.ok:
                    return self._put_back()
                self._know(result.value[0])
                return self.limits.beat
            special = self.run["special"]
            if special and self.tier != restore["original"] and "keep" not in self._passed:
                return self._ask("keep", f"那只{special['kind']}奇波还没处理。现在把世界等级调回「{TIERS[restore['original'] - 1]}」，"
                                 f"它会不会消失没人试过。{self.limits.keep / 60:.0f} 分钟没人选，就先不调。", "先不调，我自己处理", "调回去")
            if not self._tried:
                done = self._set_tier(restore["original"])
                if done is None:
                    return self.limits.beat_go
                if not done and REFUSED in self._balk and not self._parting and not special:       # 画面上看不出在打，游戏却说在打：原地等不来。旁边有一只没处理的不走
                    self._say("游戏说还在战斗中，换不了世界等级，先传送走，再调回去")
                    self._parting = "go"
                    return self.limits.beat
                self._tried = True                           # 调没调成都再看一眼，最后按实际的档位说
                return self.limits.beat
        return self._put_back()

    def _put_back(self):
        """收尾的最后一件：编队换回开跑前的样子（docs/spec/outfit.md）。端口说欠着才做；做没做成都结束，没做成的由 _finish 说清楚原来什么样。"""
        if not self._last_thing:
            self._last_thing, self._retreated = True, False              # 这一件也得先脱战：编队页打着的时候打不开。最多再跑开一回
        if not self._undressed and hasattr(self.port, "owes") and self.port.owes():         # 每一拍都问：点头收回了的，不动
            if self._do("undress") is None:
                return self.limits.beat_go
            self._undressed = True
        if self._parks():
            return self.limits.beat_go
        return self._finish(self._cleaning)

    def _on_keep(self, choice):
        self._keep = choice != "调回去"
        return self._go("clean")

    def _give_up(self, reason):
        """发不了按键了（用户接管、掉线、又按了一次停止）：放手，把档位的情况说清楚。"""
        self._quietly(self.port.cease)
        return self._finish(reason, keep=not self._quit)

    def _by_itself(self, reason):
        """没人看着的时候自己做了什么，结尾那句里说一遍。reason 里说过的不再说。"""
        run, today = self.run, self.day_of(self.port.now())
        left = [text for text, day in run["unmet"] if day == today]
        gone, healed, filled = len(run["unmet"]) - len(left), run["healed"], run["filled"]           # 凌晨 4 点换过一批的，叫他去看也是白跑
        return "".join([f"先放着没管的特殊奇波有 {len(left)} 只：{'；'.join(left[:5])}{'等' * (len(left) > 5)}，请你去看一眼。" if left else "",
                        f"凌晨 4 点以前还有 {gone} 只没人管，已经换掉了。" if gone else "",
                        "" if not healed else f"血不多了 {healed} 回，" + ("都先传送回血再接着打。" if filled >= healed else f"传送回血以后看到回满的有 {filled} 回。" if filled else "传送以后都没看到回满。"),
                        f"全队倒下过 {run['fell']} 回。" if run["fell"] else "",
                        f"{self._too_hard()}。" if run["spent"] and self._too_hard() not in reason else ""])

    def _finish(self, reason, keep=False):
        """结束。keep：不是用户要停的，进度留着，下次接着做。"""
        self._drop()                                         # 档位换到一半停的，现在是哪一档说不准，别照换之前的说
        restore, m, self.question = self._restore(), self.meter, None
        reason = reason.replace("再点继续", "再重新开始")     # 别处写的话是停下等人用的，这里已经结束了
        if self._as_is and m.kills:                          # 原来的等级要是高，打得慢，他得知道为什么
            reason = f"{reason.rstrip('。')}。{self._as_is}"
        came, met = f"出了 {self.found} 只、" if self.found else "", self.run["met"] + self._waiting(True)
        rare = f"还有一只{s['kind']}奇波没处理，它{self._where(s)}，请你自己去看一眼。" if (s := self._rare()) else ""
        text = f"{reason.rstrip('。')}。{rare}" + (f"这次用了 {span(m.seconds)}，打了 {m.kills} 只，{came}抓到 {self.run['caught']} 只特殊奇波{f"，用掉 {self.run['cards']} 张卡" if self.run['cards'] else ''}"
                               f"{f'，碰到 {met} 只今天早先标过的' if met else ''}{self._each()}。" if m.visits or m.kills or self.found or met else "")
        text += self._by_itself(reason)
        if restore and self.leaves:                          # 现在是哪一档没看过，不能说没调回去：他可能早就自己调好了。只说一回
            text += "" if restore.get("told") else (f"上回打的时候软件调过世界等级，原来是「{TIERS[restore['original'] - 1]}」。这一趟没动它，"
                                                    "请你看一眼大地图左上角，不对就自己调回来。")
            restore["told"] = True
        elif restore:
            now = f"现在是「{TIERS[self.tier - 1]}」" if self.tier else "现在是哪一档没读出来"
            text += (f"世界等级没调回「{TIERS[restore['original'] - 1]}」，{now}。请你在大地图左上角自己调回来；"
                     "下次开始我也记得原来是哪一档。")
        if self._parting == "moved":
            text += f"{'角色在挨打' if self._outs else '为了调世界等级'}，人已经传送到别处。"
        if self._parked is False or self._parting == "stuck" and self._outs:
            text += "没能走开，人还在原地" + "，旁边可能有奇波在打" * (self.port.now() - self._hit_at < FED_S) + "，请你去看一眼。"
        elif self._parked:
            text += "人已经停到没有奇波追的地方。"
        if hasattr(self.port, "owed"):                       # 怎么结束都要说：马上放手、掉线、出错的没换回去，他得知道原来什么样
            text += self.port.owed()
        self._go("done")
        self._say(text)
        self.run.update(self._books())
        self._keep_due()
        kept = {**self.run, "cap": 0, "spent": [], "lows": [], "wipes": []} if keep or not self._checked else None                # 还没开始就结束的，以前的进度别丢。打不过、自己调低的不留：话都说清楚了，他再开多半换了队伍，照他选的打
        self._quietly(self.port.save, {"schema": SCHEMA, "ledger": self.ledger, "run": kept})
        self._quietly(self.port.release)
        return self.limits.beat
