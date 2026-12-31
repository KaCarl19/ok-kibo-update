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

from .hunt_plan import LOCKED, Meter, clock, leg, span, step
from .records import BEIJING, game_day

TIERS = ("初之星溯", "启之星泉", "跃之星涌", "莹之星洄", "灵之星流", "幽之星洋", "恒之星渊")   # 从低到高，第 1 到 7 档
KINDS = ("异色", "闪光", "星彩", "闪光异色", "闪光星彩")
SOME = "特殊"                          # 看得出是特殊奇波，分不清是哪一种
UNSURE = "?"                           # 这个信号没看清
SCHEMA = 1
ERRORS = 3                             # 端口连着出几次错就不再硬撑
NEAR_M = 50.                           # 离一只说好不管的特殊奇波这么近，就不在那里开打
FLEES = 2                               # 跑不开就传送走；连传送也走不成的，这么多回就收工
CHASED, HANDS = "chased", "hands"       # 没跑开的两种缘故（Result.value）：真有谁追着打，两样凭据都有；手用不了，note 写着为什么。别的都是说不准
UNSURE_RUN = "没看清旁边是不是还有奇波在追"
REFUSED = "先脱战"                       # 换不了等级、多半是在挨打：tier.CHASED 里有这几个字；游戏那句「战斗中」一闪就过、没看到的，说点不动的那一句里也有
NOT_YET = "这一档还没解锁"               # 游戏说换不了的缘故里有这几个字
LEVEL_SAYS = "世界等级："                # 他选的那一级打不了、换了一级打，这样开头：端口照弹（HuntPort.notify），界面也另弹一条（ui_state.HUNT_ALONE）
MAYBE_S = 2.                            # 要传送走了，这一眼却没看清有没有特殊奇波：最多再看这么久。放哨的看满一秒才说准
SPOT_S = 25., 12., 12.      # 一处最多耗这么久：开头这么多秒，每只再加这么多；最近这么久还倒下过一只的接着打
MAKE_UP_FIGHT_S = 15.        # 回去补一处，打的那一会儿估这么久
LATER_S = 120.               # 到了要比后面最早到点的那处多等这么久才重生的：先去后面，这一处等转完这一圈再来
MAKE_UP, MAKE_UP_S, MAKE_UP_LAP_S = True, 12., 470.          # 这一圈里没打够的几处，转完以前再去一回（填假就是老样子：等下一圈）
LESS, WORTH, STOOD_S = 3, 1.03, 10.          # 任何时候最多比开头少去这么多处（主人 2026-12-30）；少去一处，每小时真能多打这么多倍才先不去；一圈里站着等重生超过这么多秒的才算等过。LESS 填 0 就是一处都不减
BLANK_LAPS, LOOK_LAPS = 3, 5   # 连着这么多圈一只都没打到的先不去；放下的过这么多圈再去试一次
STALL_S = 3.                           # 两眼之间隔了这么久，是电脑或者画面卡住了：没在看，不能算「看不清」，也不算在打。平时最多两秒看一眼
STRAYS = 3                              # 瞄着的时候他切走了：同一只最多白送这么多回
BACK_S = 90.                            # 等重生的时候没打成的，离重生还有这么久以内就回去接着等，不走
KEPT_PROVEN = True                      # 调高世界等级以后特殊奇波还在，实机看清了：星彩长尾啾，第 2 档调到第 6 档，标着的还是同一只（2026-12-25）。所以不再问「请你看着」，直接调；不见了照旧记账，以后不先调高
READ_S = 90.                           # 开头看世界等级，没读成的话几回加起来最多花这么久。中间回过大世界、关过窗口的接着算，跑开甩掉奇波用的不算
SAME_M = 15.                           # 大地图上两个标记离这么近，当同一只

logger = logging.getLogger(__name__)
ROTATE = ("travel", "rest", "watch", "fight")          # 只有这几段算「在刷」，计入用时
BUSY = ("travel", "watch", "fight", "leave")           # 一圈忙了多久算这几段；等重生的不算
BEFORE = ("read", "marks", "lower")                    # 还没开刷。这时候冒出特殊奇波也要先管它，别急着调档
STILL = ("check", "ask", "paused", "clean", "done")    # 这几段里按暂停没有意义
HIDDEN = "碰过它以后看不到它了，说不准是走了，还是变成了敌人、头上没有标记"
DRAWN = "刚才打架时看到的它，走回来看不到了，说不准是走了，还是被带进来打、头上没有标记"
DEN = "den"                             # 没到那一处的缘故（Result.value）：在山洞里，接连几回没飞成，这一趟都不去了
NO_CAVE = "剩下的几处都在山洞里，飞不进去，没有地方可以打了"
NOWHERE = "能打的几处旁边都有还没处理完的特殊奇波，没有地方可以打了"
OLD = "碰到今天早先标过的那只"
BROKEN, GLITCH = "软件出了错", "软件刚才出了点错，已经停手"            # 界面照 BROKEN 开头这几个字认出是真出了错，不是打完了
BESIDE = "旁边还有一只特殊奇波，现在看不到它的标记，先跑开一次，再回来找它"
# 每件要花时间的事：(最多等几秒, 一共试几次)。都是建议值，实机后再改
JOBS = {"read_tier": (60., 3), "set_tier": (60., 3), "go": (240., 2), "retreat": (40., 2), "locate": (40., 2),
        "escape": (300., 1), "throw": (300., 1), "revive": (90., 2), "reconnect": (900., 1), "dismiss": (15., 2), "home": (40., 2),
        "undress": (420., 2)}
# 画面不对时：(找端口做什么, 告诉用户什么, 没弄好时说什么)
FIXES = {"down": ("revive", "角色倒下了，先复活", "角色倒下了，没能自己复活"),
         "lost": ("reconnect", "掉线了，先重新进游戏", "掉线以后没能回到游戏"),
         "popup": ("dismiss", "有个窗口挡着，先看能不能关", "有个窗口我不敢替你点，请你看一眼，处理好以后再点继续"),
         "other": ("home", "现在不在大世界，先回去", "没认出现在是什么画面，请回到大世界，再点继续")}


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
        self.alarm, self._seen, self._peeked = "", "", 0.    # 停着等用户的时候，他的角色出了什么事（给界面看的一句话）；上一眼看到的，连着两眼一样才算；几时看的
        self.tier = self.low = self.high = None              # 现在第几档（None 没读过）、刷的档位、抓的档位
        self._swept = rules.swept is True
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
        self._shaken = False                                 # 游戏说「战斗中」不让换等级，为这个传送走过一次了
        self._parting = ""                                   # 收尾时也碰上了：go 正要传送走，moved 传走了，stuck 没传成。一趟只传一回
        self._high = 0                                       # 从上一回打成到现在，有几处是飞得太高、够不着
        self._early = None                                   # 没到重生的时候就打起来的，记着原来几时重生
        self._bare, self._put_off = set(), set()             # 其中一只都没打着的；还没到重生的时候、先放着的
        self._owed, self._making, self._back_to = [], False, None                # 这一圈没打够的几处（第几处），转完以前再去一回；是不是正在补；补完接着去第几处，空的是这一圈转完了
        self._failed = set()                                 # 要打的就在眼前、上次却没打成的几处：在等的是再试一次的时候，不是重生
        self._start = self._after = self._was = None
        self._bout, self._felled = None, 0                   # 端口说的第几场、数到打倒了几只
        self._asked_at = 0.                                  # 上一次提问是什么时候
        self._low = 0                                        # 还没开打，连着几眼血都太少
        self._last, self._frame, self._fresh = None, 0., False
        self._since = self._clear_since = self._clear_at = self._good_at = None     # 这一段从何时开始、看清了多久
        self._fell = -inf
        self._rested = 0.
        self._rest()                                         # 以前等掉的，不算到这一趟头上
        for i, key in enumerate(key for key in self.run["out"] if key not in plan.later):          # 以前的检查点没记过几圈再去试
            self.run["away"].setdefault(key, LOOK_LAPS + i)
        going = {s.key for s in self.tour.spots}
        if self._full(going):                                # 以前减掉了不止 LESS 处的，接着做以前先补回来
            self._take(going)

    def _rest(self) -> float:
        """上回问过以后，端口又停着等了他几秒。等他的时间不算在刷、不算一圈的用时，也不算「多久没看清」。几时重生照旧，那是游戏里的钟。
        「看清了多久没有特殊奇波」从头数：他走开的时候谁也没看着。"""
        total = getattr(self.port, "rested", float)()
        more, self._rested = max(0., total - self._rested), total
        if more:
            self._since, self._good_at, self._read_at = (at and at + more for at in (self._since, self._good_at, self._read_at))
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
                            and row.get("original") in range(1, len(TIERS) + 1) and isinstance(row.get("ours"), list)}}

    def _resume(self, saved, today):
        """同一份计划、同一个游戏日、打多久也没改过，才接着做；存的东西对不上就从头来，不带着半截的数往下走。时长改短了再开还接着算以前的，一开始就到时间了。"""
        parts = [Meter() for _ in self.plan.lines] if len(self.plan.lines) > 1 else []
        fresh = {"plan": self.plan.signature, "day": today, "hours": float(self.rules.hours), "index": 0, "spot": self.plan.spots[0].key, "due": {}, "visited": [], "trialed": 0, "passed": [],
                 "meter": asdict(Meter()), "parts": [], "downs": 0, "special": None, "known": None, "left": [], "caught": 0, "found": [], "rounds": 0, "cards": 0,
                 "met": 0, "bare": [],                      # 碰到过几只早先标过的；这一趟走到跟前看清过、没有特殊奇波的几处
                 "lap": None, "here": 0., "last": None, "pace": 1., "took": {}, "out": [*self.plan.later], "size": 0, "stood": {},         # 这一圈忙了几秒，头一程还没走完的是空的；这一处花了几秒；上一圈忙了几秒、是估计的几倍；最近两回各处花了几秒；先不去的几处；上一圈几处；上回走的时候各处还剩几只站着
                 "plain": {}, "wait": 0., "whole": 0., "blank": {}, "away": {},          # 哪几处去、哪几处先不去照这几样算：最近两回各处花了几秒，补打的不算，没打成的照平常该花的；这一圈站着等了几秒；上一圈站着等过的，连等带忙几秒（没等过是 0）；连着几圈一只都没打到；放下的还要过几圈再去试
                 "again": "", "beside": None}               # 刚处理完一只，还没再看一眼就停下了：接着来先看，按说好的停还是接着打；旁边另外那一只在哪
        if isinstance(saved, dict) and "size" in saved and (saved.get("plan"), saved.get("day"), saved.get("hours", fresh["hours"])) == (fresh["plan"], today, fresh["hours"]):
            try:
                run = {**fresh, **saved}
                meter, kept = Meter(**run["meter"]), [Meter(**row) for row in run["parts"]]
                if len(kept) == len(parts) and all(type(run[k]) is type(v) for k, v in fresh.items() if v is not None):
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
        if special["place"] is None or special.get("guess"):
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
        self._hold, self._held_at = True, self._quit

    def resume(self):
        self._hold = False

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
        if self.phase == "ask":
            return self._answered()
        if self.phase == "paused":
            if self._hold:
                return 1.
            self._read_afresh()                              # 他弄好了才点的继续：几次、多久都从头数
            self._fixes.clear()
            return self._go("read" if self._checked else "check")
        if self._hold and self.phase not in STILL:
            stuck, self._stuck = self._stuck, ""             # 抓到一半暂停的，人还在星结界面里：他要是自己接着玩，得先知道
            return self._pause(f"已经暂停{f'。{stuck}' if stuck else '，'}点继续就接着来")
        look = self.port.look()
        if self._gone:                                       # 看这一眼的时候任务停了
            return self._give_up(self._gone)
        now, rest = self.port.now(), self._rest()
        spent = 0. if self._last is None else min(60., max(0., now - self._last - rest))          # 电脑睡过去的时间不算
        if self.phase in ROTATE:
            self.meter.seconds += spent
        self._spend(spent)
        if spent > STALL_S:                                  # 12-23 00:03 实机：打到一半卡住将近六秒，一回神就当成「打到一半看不清了」走掉，一只没打
            self._since, self._good_at = (at and at + spent for at in (self._since, self._good_at))
        self._last = now
        self._fresh = 0. <= now - look.frame <= self.limits.fresh and look.frame > self._frame
        self._frame = max(self._frame, look.frame)
        special = self.run["special"]
        if special and special.get("guess") and look.found and look.place:         # 刚停手的那一眼，多半还说不出它在哪
            special.update(place=list(look.place), guess=False, old=self._old(look) if special["old"] is None else special["old"])
        wait = self._interrupted(look) if self.phase != "check" else None
        if wait is None and (self.phase in ROTATE or self.phase in BEFORE and not self.run["special"]):
            wait = self._alarm(look)
        return getattr(self, "_p_" + self.phase)(look, now) if wait is None else wait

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
        spots, back = self.plan.spots, self.run["index"]
        if self._making and not self.run["special"]:         # 正在回去补的时候关掉了：下回从补完该去的那一处接着，不从补的那一处往后又打一遍
            back = self._back_to if self._back_to is not None else next((i for i, s in enumerate(spots) if s.key not in self.run["out"]), back)
        self.run.update(spot=spots[back].key, passed=sorted(self._passed & {"explain", "sweep", "leftover"}), **self._books())
        return self._quietly(self.port.save, {"schema": SCHEMA, "ledger": self.ledger, "run": self.run if back == self.run["index"] else {**self.run, "trialed": 0}})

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
        if name == "read_tier":
            self._unread = None if result.ok else result
        if not result.ok and result.note == "cooling" and job.coolings < self.limits.coolings:
            left = result.value if type(result.value) in (int, float) and result.value > 0 else self.limits.cooling
            if not job.coolings:
                self._say(f"游戏说调档还在冷却，过 {span(left)}再试")
            job.coolings, job.wait_until = job.coolings + 1, now + left
            return None
        if result.ok or result.note == "locked" or job.tries >= tries or result.seen and not self.run["special"]:          # 没跑开，可路上看到了一只：先交出去，再跑一回多半就看不到了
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
        self.question, self._answer = Question(key, text, options), None
        self.alarm = self._seen = ""
        if not self._quietly(self.port.ask, self.question):  # 通知没弹成也照样等：这一问界面自己看得到
            self._quietly(self.port.release)
        return 1.

    def _wait(self):
        """等用户答。不替他选；只有收尾时问调不调档位的那一句，人多半已经走开了，过一阵就照「先不调」收场。"""
        now, key = self.port.now(), self.question.key
        if key == "keep" and now - self._asked_at >= self.limits.keep:           # 当场结束，不回 clean 再看一眼：他多半正自己抓着，一脱战、一关窗口就搅了他
            return self._finish(f"{self._cleaning.rstrip('。')}，等了 {self.limits.keep / 60:.0f} 分钟没人选调不调世界等级")
        if self.run["special"] and not self._hold and now - self._peeked >= self.limits.peek and hasattr(self.port, "peek"):
            self._peeked = now if self._quietly(self._mind) else inf          # 看不成就不看了：等上几个钟头，不能几秒写一次错
        return 1.

    def _mind(self):
        """他来以前，角色一直站在特殊奇波旁边：倒下了、掉线了、血快没了，说一声。只看，不动手，免得和他抢鼠标键盘。"""
        if (look := self.port.peek()) is None:
            return
        seen = ("角色倒下了" if look.scene == "down" else "游戏掉线了" if look.scene == "lost" else
                "角色在挨打，血不多了" if look.scene == "world" and look.fighting and look.hp is not None and look.hp < self.rules.hp_floor else "")
        was, self._seen = self._seen, seen
        said = f"{seen}，快去看一眼" if seen else ""
        if seen == was and said != self.alarm:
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
            if scene == "world" or scene == "page" and self._doing is not None:
                return None
            self.port.cease()
            if scene == "user":
                if self._cleaning:
                    return self._give_up(look.why.rstrip("。") or "你在操作，我先放手")
                return self._pause(f"{look.why.rstrip('。') or '你在操作，我先停手'}。想接着打就点继续")
            scene = scene if scene in FIXES else "other"
            self._fixes[scene] += 1
            self.run["downs"] += scene == "down"
            if scene == "lost" and self._cleaning:
                return self._give_up("掉线了")
            self._drop()
            if scene in ("lost", "down"):
                self._read_afresh()                          # 重新进游戏要好几分钟，不算在看等级上
            self._fixing = scene
            self._say(FIXES[scene][1])
        name, _, failed = FIXES[self._fixing]
        result = self._do(name)
        if result is None:
            return self.limits.beat_go
        scene, self._fixing = self._fixing, None
        failed += self._because(result)
        if result.ok and scene == "other" and self._unread and self.phase in ("read", "clean"):  # 回得去大世界，是每回一读等级又停在那里：说读等级为什么不成，他才知道该弄什么
            failed = "读不出现在是哪一档" + self._because(self._unread)
        if not result.ok or self._fixes[scene] > self.limits.fixes:
            if self._cleaning or scene == "lost":
                return self._give_up(failed)
            return self._clean(failed) if scene == "down" else self._pause(failed)
        return self._fixed(scene)

    def _fixed(self, scene):
        """处理好了，回到能接着做的地方。人可能已经不在原地，所以要重新走过去。"""
        if scene == "lost":
            self.tier = None
        if self._cleaning:
            return self._go("clean")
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

    def _pause(self, text):
        self.port.cease()
        self.port.release()
        if (rare := self._rare()) and not self._hold:        # 不是用户按的暂停。先说有一只在等他：只说有个窗口要点，他不知道急不急
            text = f"有一只{rare['kind']}奇波在等你抓，它{self._where(rare)}。{text}"
        self.pause()
        if self.run["special"]:                              # 停着的时候，他可能自己投过
            self._touch()
            self.run["special"]["back"] = False
        self._closed()
        self._save()
        self._say(text)
        self._go("paused")
        return 1.

    # ---- 开始前 ----
    def _p_check(self, look, now):
        r = self.rules
        if not r.risk_ok:
            return self._finish("没有勾选「我已了解键鼠模拟的封号风险」，不开始")
        if not r.explained and "explain" not in self._passed:
            return self._ask("explain", "它会自己飞过去、自己打普通奇波，还会改大世界的等级；开了自动捕捉还会用掉星结卡。"
                             "打怪和用卡都不能撤回，长时间挂着也有封号风险。随时可以按停止。", "知道了，开始", "先不了")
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
            for spot in filter(self._off, self.plan.spots):
                for at in (*spot.stands, (spot.x, spot.z)):
                    self._free(at[:2], NEAR_M)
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

    # ---- 档位 ----
    def _restore(self):
        return self.ledger["restore"].get(self.plan.region)

    @property
    def original(self):
        """用户原来在第几档。上次没调回去的，以那时记下的为准。"""
        return (self._restore() or {}).get("original", self.tier)

    def _chased(self, look, sure=False):
        """开大地图以前先脱战：打到一半暂停又继续的，敌人还围着。脱不开就算了，读不成、调不成再说。sure：画面上看不出在打，可知道有谁追着。返回还在跑没有。"""
        if not (look.fighting or sure) or self._retreated:
            return False
        result, known = self._do("retreat"), self.run["special"]
        self._retreated = result is not None
        if result is not None and result.seen:               # 跑开的时候才看到一只特殊奇波
            seen = replace(look, minimap=SOME)
            if self.phase != "clean":
                return self._met(seen) is not None           # 停下了，不接着看等级
            self._heed(seen)
            self._retreated = result.ok or self.run["special"] is known             # 记下了一只新的，人还没跑开：接着跑
        return not self._retreated

    def _heed(self, look):
        """收尾的时候旁边冒出来一只特殊奇波：不去抓。记下来，调回等级以前照样先问，结束那句里告诉他。"""
        if self.run["special"] or not look.found or self._ignored(look):
            return
        self._found_one(look.found, look.place, guess=look.place is None, old=self._old(look))
        self._parting = "stuck" if self._parting == "go" else self._parting              # 它就在旁边，不走了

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
        if not done:
            return self._clean(f"世界等级没能调到「{TIERS[self.low - 1]}」{self._balk}")
        self._say(f"世界等级已经调到「{TIERS[self.low - 1]}」")
        return self._go("travel")

    # ---- 轮着打 ----
    def _p_travel(self, look, now):
        if not self._begun:
            self._begun = True
            rest = self.plan.rest()                          # 玩家问「蝙蝠为什么只有 2 处」：别的几处为什么不去
            self._say(f"开始打。{self._as_is and self._as_is + '。'}{self.forecast.text()}{self._each(begun=False)}" + ("" if self.high > self.low or not self.rules.tiers else
                      f"。抓的时候也在「{TIERS[self.tier - 1]}」，不会另外调高") + (f"。{rest}" if rest else ""))
        if self._doing is None:
            if self.meter.seconds >= self.rules.hours * 3600.:
                return self._clean(f"到了你设的时长，打了 {span(self.meter.seconds)}")
            if self.day_of(now) != self.run["day"]:
                self.run.update(day=self.day_of(now), visited=[], bare=[], trialed=0, known=None)
                self._swept = False
                self._save()
                return self._ask("newday", f"过了凌晨 4 点，新的一批出来了，出特殊奇波的机会{self._richer()}，先扫图划算得多。",
                                 "去扫图", "接着刷")
            if self._shut(self.spot):
                return self._skip("那里有一只碰过、没看清下落的特殊奇波，今天都不去" if self._off(self.spot) else "在山洞里，飞不进去", count=False)
        spot = self.spot
        before = self.plan.spots[self.run["index"] - 1]
        usual = 60. + 2 * leg(before, spot, self.plan.pace)
        fresh = self._doing is None
        result = self._do("go", max(JOBS["go"][0], usual), place=tuple(spot.where), spot=spot.key)
        if result is None:
            return self.limits.beat if fresh else self.limits.beat_go         # 刚交代下去，端口下一拍才动身：别让它干等一秒
        if not result.ok:
            if result.value == DEN and spot.den:              # 不是这一处运气不好：洞里的几处一起放下，不算进「连续几处没打成」
                self._dens.add(spot.den)
                return self._leave("closed", f"在{spot.den}里，飞不进去{self._because(result)}，这一趟都不去了")
            return self._leave("skip", "到不了" + self._because(result))
        return self._go("rest" if self.run["due"].get(spot.key, 0.) > now and not self._redo else "watch")          # 回来补的：打的就是刚才剩下的，不等重生

    def _on_newday(self, choice):
        return self._clean("先去扫图") if choice == "去扫图" else self._go(self._next())

    def _p_rest(self, look, now):
        left = self.run["due"].get(self.spot.key, 0.) - now
        if left <= 0 or look.fighting or look.targets and self.spot.key not in self._failed:         # 重生要多久没核实过：看到已经出来了、挨打了，就不等满。上次没打成的，那几只多半还站着，等够了再试
            return self._go("watch")
        return min(left, self.limits.beat_rest)

    def _p_watch(self, look, now):
        self._since = now if self._since is None else self._since
        waiting = self.run["due"].get(self.spot.key, 0.) > now and not self._redo       # 还没到重生的时候，刚才看到的是路过的：甩开它接着等，不算没打成
        if look.why and look.targets is None:
            return self._beaten(look.why.rstrip("。"), look.high)
        self._low = self._low + 1 if look.hp is not None and look.hp < self.rules.hp_floor else 0
        if self._low > 1:                                    # 还没找到要打的，也可能正被路过的精英怪咬着。要看这么多眼，一眼读错不算
            return self._tired(look)
        if not self._steady(look, now, self.limits.hush if look.targets and getattr(self.port, "soon", False) is True else self.limits.settle) or look.targets is None or look.hp is None:
            if now - (self._good_at or self._since) > self.limits.watch:
                return self._leave("rest" if waiting or self._premature() and not self._redo else "skip", "看不清楚眼前的情况，不打")
            return self.limits.beat
        self._good_at = now
        self.run["left"] = [p for p in self.run["left"] if dist(p, self.spot.where) > NEAR_M]     # 看清了没有，那只已经走了
        self.run["bare"] = sorted({*self.run["bare"], self.spot.key})
        if not look.targets:                                 # 还没重生。看得太疏会把「连续看清」断掉
            self._failed.discard(self.spot.key)
            late = self._redo or now - self.run["due"].get(self.spot.key, -inf) > self.limits.grace          # 回来补的，转一圈没有就是没有（20261229_191356 第 8 场，刚倒的那一处站着等了一分钟）；头一回来的、早就该出来了的：端口转满一圈说没有，就是没有。刚到点的才多等一会儿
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
            if now - (self._good_at or self._since) > self.limits.unsure:
                return self._beaten("打到一半看不清了")
            return self.limits.beat
        self._good_at = now
        if look.hp is not None and look.hp < self.rules.hp_floor:
            return self._tired(look)
        self._count(look)
        if not look.targets:
            return self._visited(now, look.fighting)
        most, brisk = self.limits.fight, self.limits.brisk
        if MAKE_UP and getattr(self.port, "along", False) is True and not look.fighting:          # 带着自己的奇波、没打够的圈末还会回来补：不在一处耗（20261229_204450 在沼泽那处耗了两分多钟）
            most, brisk = min(most, SPOT_S[0] + SPOT_S[1] * self.plan.wanted(self.spot)), min(brisk, SPOT_S[2])
        late = now - self._since > most and (now - self._since > self.limits.fight_max or now - self._fell > brisk)
        if late:                                             # 该有的早打够了，耗在旁边多出来的身上：这一处照样算清完
            return self._visited(now, look.fighting) if look.enough else self._beaten("打了太久还没打完")
        self._hit(look)
        return self.limits.beat

    def _hit(self, look):
        """唯一发出攻击的地方。条件在这里再查一遍，前面的判断写错了也打不出去。"""
        if (self.phase == "fight" and self._fresh and look.clear and look.scene == "world" and not self._quit
                and not self._hold and type(look.targets) is int and look.targets > 0 and not self._shut(self.spot)):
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
        self.meter.kills = max(0, self.meter.kills + n)
        ours = min(self._got, self._room()) - min(had, self._room())        # 旁边顺手打的别种，不记到这一系头上
        for part, _, share in self._split():
            part.kills = max(0., part.kills + ours * share)
        self._save()                                         # 每打倒一只就存：断在半路也不会少记、重记

    def _visited(self, now, chased=False):
        """这一处清完了。chased：要打的没了，还有别的在追（路过的精英怪、单子上没有的），先跑开再走，不然上不了坐骑。"""
        self.port.cease()
        key, stood, most = self.spot.key, self.run["stood"], floor(self.plan.wanted(self.spot))
        if self._early is not None:                          # 等的时候打的，也可能是上回够不着、留下来的那几只：打掉它们，这一处就算清完
            most = min(stood.get(key) or most, most)
        if self._early is not None and self._got < most:          # 还在等重生，打的是路过的：这一处的还没出来，回去接着等
            self.run["trialed"], self._got = 0, 0
            return self._leave("rest", "") if chased else self._go("rest")
        stood[key] = max(0, self.run["trialed"] - self._got)         # 照真看到的几只算，单子上写的是平均几只
        self.meter.visits += 1
        for part, _, share in self._split():
            part.visits += share > 0
        if not self._redo or self.run["index"] in self._bare or not self.run["due"].get(key):          # 回来补的那一两只重生得晚；头一回打掉的那几只照旧按那时候算，下一圈别为了晚的在这里站着等（20261229_214434，等了八分钟）
            self.run["due"][key] = now + self.spot.respawn_s
        if key not in self.run["visited"]:
            self.run["visited"].append(key)
        self.run["downs"], self._skips, self._blocked, self._weak, self._high = 0, 0, 0, 0, 0
        self._failed.discard(key)
        self._fixes.clear()
        return self._leave("done", "") if chased else self._onward()

    def _skip(self, reason, count=True, high=False):
        self.port.cease()
        key, now = self.spot.key, self.port.now()
        gone = getattr(self.port, "fell_there", lambda key: 0)(key)
        if self.run["due"].get(key, 0.) <= now:              # 还没到重生的时候就走的，几时重生照旧，不往后推。在挨着的那一群跟前就把它们打倒了，到这里是空的：等满重生再来。以前当成没打成、马上又能来，下一圈早到二十秒，扑了个空（20261229_210147 第 21 场）
            self.run["due"][key] = now + (self.spot.respawn_s if (gone or self._got) and self.spot.respawn_s else self.limits.retry)
        if high:                                             # 近战够不着天上的，不是出了岔子：下一处也许飞得低。转满一整圈全是这样才停
            self._blocked, self._high = 0, 0 if self._got else self._high + 1
            if self._high >= max(self.limits.skips, len(self.tour.spots)):
                self._save()
                return self._clean("转满一整圈，它们都飞得太高，近战够不着。换个会远程的，或者换一种奇波")
            self._say(f"「{self.spot.name}」先跳过：{reason}")
        elif self._redo:                                   # 回去补的，那里已经空了：多半是刚才少数了，不是没打成。以前三处算下来整趟就停了（20261229_202422）
            self._say(f"「{self.spot.name}」回来看过，没有剩下的")
        elif gone >= max(1, floor(self.plan.wanted(self.spot))):          # 该有的几只，在隔壁就打完了：不是没打成
            self._say(f"「{self.spot.name}」的几只刚才在旁边已经打倒了")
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
                return self._clean(NOWHERE if any(map(self._off, self.tour.spots)) else NO_CAVE)
        return self._onward(missed=count or high)            # 今天都不去的那几处，回回都是马上跳过，不是碰巧快

    def _room_for(self, k, first, away):
        """圈末回去补第 k 处，来不来得及在第一处重生以前赶回去。主人 2026-12-29：「只要从第一只杀的奇波开始算10分钟倒计时，能接上第一只奇波死亡后刷新的时间就可以」。
        还不知道第一处几时重生的，照这一圈忙了多久算。"""
        now, spots = self.port.now(), self.plan.spots
        until = self.run["due"].get(spots[first].key, 0.) if first is not None else 0.
        if until <= now:
            return self.run["lap"] + away <= MAKE_UP_LAP_S
        return now + away + MAKE_UP_FIGHT_S + leg(spots[k], spots[first], self.plan.pace) <= until

    def _wait_for(self, k, away):
        """走 away 秒到第 k 处，还要干等几秒才重生。早就到点了的是负数。"""
        return self.run["due"].get(self.plan.spots[k].key, 0.) - self.port.now() - away

    def _due_first(self, index, ahead, away):
        """接着该去第 index 处。到了还要干等很久、再后面那处却先到点的，先放一放，这一圈转完再来：上一圈末才补着打掉的就是这样。"""
        while MAKE_UP and getattr(self.port, "makes_up", False) and index is not None:
            rest, k = [], ahead(index + 1)
            while k is not None:
                rest += [] if self._shut(self.plan.spots[k]) else [max(0., self._wait_for(k, away(k)))]
                k = ahead(k + 1)
            if not rest or self._wait_for(index, away(index)) <= LATER_S + min(rest):
                break
            self._owed.append(index)
            self._bare.add(index)
            self._put_off.add(index)
            index = ahead(index + 1)
        return index

    def _onward(self, missed=False):
        """去下一处。missed：这一处没打成。真花了几秒照记，另外记下平常该花几秒，去不去它照那个算。"""
        key, plain, blank = self.spot.key, self.run["plain"], self.run["blank"]
        got = self._got + getattr(self.port, "fell_there", lambda key: 0)(self.spot.key)
        before = self.run["took"].get(key, ())
        redo = self._redo
        if self._making:                                     # 去过了，不再算先放着的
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
        if index is None:                                    # 圈末、不顺路的：一只都没打着的一定去；打掉过几只、多半只是没数清的，这一圈还有工夫才去
            owed = [k for k in owed if k in self._bare or self._room_for(k, ahead(0), away(k))]
        if owed and (index is None or away(min(owed, key=away)) <= MAKE_UP_S):          # 顺路的当场就去，不顺路的等这一圈转完
            self._back_to, index, self._making = index, min(owed, key=away), True
            self._owed.remove(index)
            self._say(f"「{self.plan.spots[index].name}」" + ("快重生了，现在过去" if index in self._put_off else "刚才没打够，再去一回"))
        if index is None:
            self._owed, self._bare, self._put_off = [], set(), set()
            self.run["rounds"] += 1
            self._lap()
            index = self._due_first(ahead(0), ahead, away)
        self.run["index"], self.run["trialed"], self._hurt, self._got = index, 0, False, 0
        self._after = None
        self._save()
        return self._go("travel")

    def _spend(self, seconds):
        """刚过去的这几秒记到这一处头上，去了没打成的也算。头一程不算：人原来在哪、离得多远，和转一圈多久没关系；头一回没去成、又去的那一回算。处理特殊奇波、等用户、掉了线重新进游戏的也不算。"""
        if self.run["lap"] is None and (self.phase in ("watch", "fight") or self.phase == "travel" and self._doing and self._doing.tries > 1):
            self.run["lap"] = 0.
        if self.phase in BUSY and self.run["lap"] is not None and not self.run["special"] and self._fixing != "lost":
            self.run["lap"] += seconds
            self.run["here"] += seconds
        elif self.phase == "rest" and self.run["lap"] is not None and not self.run["special"] and self._fixing != "lost":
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
        return self._leave("pause", look.why or self._low_blood())

    def _low_blood(self):
        return f"血量低于 {self.rules.hp_floor:.0%}，先停下。补好血再点继续" + "；老是这样的，下回把世界等级选低一点" * self.above

    def _beaten(self, reason, high=False):
        """要打的就在眼前，没打成：隔够了再来，它们还站着也不急着进去。high：飞得太高，够不着。
        这一处马上就重生的（BACK_S），打的是路过的、上回留下的：甩开它，回去接着等，不算没打成。等的时候打起来、收场时已经过了点的也一样：新的一批刚出来，回去从头打。"""
        self._failed.add(self.spot.key)
        left = self.run["due"].get(self.spot.key, 0.) - self.port.now()
        if not self._redo and (0. < left <= BACK_S or left <= 0. and self._premature()):          # 回来补的不在这里等下一批
            self.run["trialed"], self._got, self._hurt = 0, 0, False       # 新的一批从头数
            return self._leave("rest", reason)
        return self._leave("high" if high else "skip", reason)

    def _premature(self):
        """这一回是不是还没到重生的时候就开始找、开始打的。回去以后再开始的就过了点，再打不成照常跳过，不会来回转。"""
        return self._early is not None if self.phase == "fight" else self._since is not None and self._since < self.run["due"].get(self.spot.key, -inf)

    def _leave(self, then, reason):
        self.port.cease()
        self._after, self._fled, self._bled, self._there = (then, reason), 0, False, self.phase in ("rest", "watch", "fight")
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
        result = self._do("retreat", most=None if special else 1)             # 旁边没有特殊奇波的，一回跑不开就传送走，不用一直跑。投过卡、挨过打的，敌人可能只是在镜头外面，头上又没有标记：一眼没看到血条不算，要真的跑开一次
        if result is None:
            return self.limits.beat
        if result.seen and (wait := self._met(replace(look, minimap=SOME))) is not None:
            return wait
        if result.ok:
            if special:
                special["stirred"] = False
            return self._left()
        if result.value == HANDS:                            # 不是跑不开，是手用不了：照实说，别说成脱离不了战斗
            why = result.note.rstrip("。")
            return self._hand_over(why) if special else self._pause(f"{why}。想接着打就点继续")
        chased = result.value == CHASED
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
        result = self._do("escape", place=self._elsewhere())
        if result is None:
            return self.limits.beat_go
        if result.ok:
            return self._left()
        if self.held:                                        # 传到一半用户按了暂停、停止：下一步照他的办，不算没走成
            return self.limits.beat
        self._fled += 1
        if self._fled < FLEES:                               # 再看一眼：也许这会儿已经没有谁追着了
            return self._go("leave")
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
            wait = self._skip(reason, count=then == "skip", high=then == "high")
        return self._pause(self._low_blood()) if self._bled and not self._cleaning else wait          # 先把这一处记好再停：打完了的，接着来去下一处，不回来干等重生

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

    def _barred(self, at, within=SAME_M):
        now = self.port.now()
        return any(row["region"] == self.plan.region and row["until"] > now and dist(row["place"], at) <= within for row in self.ledger["off"])

    def _shut(self, spot):
        """这一处这一趟去不去：旁边有没处理完的特殊奇波的、在飞不进去的山洞里的不去。"""
        return spot.den in self._dens or self._off(spot)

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
        s.update(place=list(place), guess=False, old=bool(s["old"]))         # 端口只拿开刷以后才标出来的来说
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
        两档的好处坏处说过没有；调高以后把握太小，正要调回打的那一档；调回来了没有。"""
        return {"weighed": False, "easing": False, "eased": False, "old": False, "used": 0, "stirred": False, "drawn": False, "touched": False, "clean": True, "own": False, "first": None, "others": False, "alone": False, "end": None}

    def _spotted(self, look, place):
        if not self._quietly(self.port.cease):               # 停手没停成也要先记下这一只，接着去跑开；不记下就没人叫他来抓了
            self._quietly(self.port.release)
        # 上面先停手，别的都往后放。这一眼少掉的可能是变了身的，不算打倒
        if self.phase == "watch":
            self._trial(round(self.plan.wanted(self.spot)))
        self._arrows = None
        self._read_afresh()                                  # 处理它要好几分钟，不算在看等级上：回来还得真去读一次
        drawn = bool(look.found) and look.fighting is not False      # 多半已经被带进来打了：认得出它靠的是头上那行 SPECIAL，标记要等它消了气才有。打到一半停过、关过弹窗、救过人的，回来时在重新找，也一样
        old = self.run["special"]["old"] if self.run["special"] else self._old(look)         # 断了重来的，照停下来那时候说的
        self._found_one(look.found or SOME, place, seen=bool(look.found), guess=look.place is None, drawn=drawn, stirred=drawn, old=old)
        self._save()
        self._say(f"{OLD if old else '发现'}{look.found}奇波，已经停手" if look.found else "别处多了一只特殊奇波，先停手，看看它在哪")
        return self._go("leave")

    def _found_one(self, kind, place, **more):
        self.run.update(beside=None, special={"kind": kind, "place": list(place) if place else None, "here": False, "back": False,
                        "seen": True,                        # 是亲眼看见的，不是圆边上多了个箭头
                        "guess": False,                      # 还说不出它在哪，先当在这一处。看准了再改
                        "spot": self.spot.key if place and self.phase in ("rest", "watch", "fight", "leave", "again") else "",       # 那时候正在哪一处旁边；在别处的不写
                        "raised": False, "stay": False, "sure": False, "watched": False, "by_user": False, "misses": 0, "throws": 0, **self._fresh_marks(), **more})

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
        return self._ask("yours", f"{text}。处理完告诉我，我就{'接着打' if self.rules.after == 'continue' else '收尾'}：", "抓到了", "没抓到", "先不管它")

    def _on_yours(self, choice):
        return self._resolved({"抓到了": "caught", "没抓到": "lost"}.get(choice, "left"))

    def _resolved(self, how, why=None):
        """这一只处理完了。why 是我们自己抓的那一回怎么说的；用户说的、它自己走了的是 None。"""
        s = self.run["special"]
        place = s["place"] or list(self.spot.where)
        self.run["caught"] += how == "caught"
        if (how != "gone" or s["here"]) and not self._left_before(s):       # 回去一看就没有它的，多半是看错了，不算出过
            self._came(s)
        if how in ("left", "lost"):                          # 它多半还在原地：以后不再为它停下来。那里照样封着：他可能自己投过，标记没了也不是走了
            self.run["left"].append(place)
        elif not s["others"] and (why is None or s["alone"]):           # 只划掉为它封的。我们自己抓的，还要亲眼转过一圈
            for at in (place if s["own"] else None, s["first"]):
                if at:
                    self._free(at)
        if how == "caught" and why is None:
            self._quietly(self.port.over, s.get("target") or "", s["place"])
        nothing = how == "gone" and not s["used"]            # 用过卡的，跑掉了也算处理完一只
        beside = any(dist(at[:2], place) <= NEAR_M for spot in self.plan.spots for at in (*spot.stands, (spot.x, spot.z)))          # 它离要打的几处都远的，哪一处都照打
        shut = ("" if not self._barred(place) or why is not None and s["others"] or why is None and not beside else "，那一处今天都不去了" if why is None else
                "。先前碰过的那只说不准还在不在，那一处今天都不去了" if not s["clean"] else "。旁边可能还有别的特殊奇波，那一处今天都不去了")
        self._say({"caught": f"抓到了一只{s['kind']}奇波", "lost": "没抓到，记下了", "left": "好，先不管它",
                   "gone": f"那只{s['kind']}奇波不在了" if nothing else f"没抓住，那只{s['kind']}奇波跑了，用掉 {s['used']} 张卡"}[how] + shut)
        # 别处还有没有没抓的，换等级以前重新看一遍
        self.run.update(special=None, known=None, again="nothing" if nothing else "done", beside=[place, s["own"]] if why is not None and s["others"] else None)
        self._arrows = None
        self._save()
        return self._go("again")

    def _p_again(self, look, now):
        """再看一眼原地还有没有别的特殊奇波。没有才能动档位、接着打。"""
        self._since = now if self._since is None else self._since
        ignored, waited = bool(self.run["left"]) and self._ignored(look), now - self._since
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
        nothing, self.run["again"] = self.run["again"] == "nothing", ""
        self._save()
        return self._go(self._next()) if self.rules.after == "continue" or nothing else self._clean("特殊奇波处理完了")

    # ---- 收尾 ----
    def _clean(self, reason):
        if not self._checked:                                # 用户还没同意开始，就什么都不替他动
            return self._finish(reason)
        self.port.cease()
        self._cleaning, self._fixing, self._retreated = reason, None, False
        return self._go("clean")

    def _p_clean(self, look, now):
        """脱战、把档位调回去、松开按键。哪一步不成都接着往下做，最后说清楚。"""
        self._heed(look)                                     # 先记下再跑开：一跑开，它的标记就看不到了
        if self._chased(look):
            return self.limits.beat
        if self._last_thing:                                 # 走到最后一件了，不回头读等级：读不出来的会来回转，永远停不下来
            return self._put_back()
        restore = self._restore()
        if restore and not self._keep:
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
        return self._finish(self._cleaning)

    def _on_keep(self, choice):
        self._keep = choice != "调回去"
        return self._go("clean")

    def _give_up(self, reason):
        """发不了按键了（用户接管、掉线、又按了一次停止）：放手，把档位的情况说清楚。"""
        self._quietly(self.port.cease)
        return self._finish(reason, keep=not self._quit)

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
        if restore:
            now = f"现在是「{TIERS[self.tier - 1]}」" if self.tier else "现在是哪一档没读出来"
            text += (f"世界等级没调回「{TIERS[restore['original'] - 1]}」，{now}。请你在大地图左上角自己调回来；"
                     "下次开始我也记得原来是哪一档。")
        if self._parting == "moved":
            text += "为了调世界等级，人已经传送到别处。"
        if hasattr(self.port, "owed"):                       # 怎么结束都要说：马上放手、掉线、出错的没换回去，他得知道原来什么样
            text += self.port.owed()
        self._go("done")
        self._say(text)
        self.run.update(self._books())
        kept = self.run if keep or not self._checked else None                # 还没开始就结束的，以前的进度别丢
        self._quietly(self.port.save, {"schema": SCHEMA, "ledger": self.ledger, "run": kept})
        self._quietly(self.port.release)
        return self.limits.beat
