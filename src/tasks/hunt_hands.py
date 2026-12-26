"""反复打一种奇波：群落循环（src/kibo/hunt_loop.py）要的眼睛和手，接在自动跑图任务上。约定见 docs/spec/hunt.md。

按键只走任务已有的出口：飞、落、上下坐骑是跑图那一套，打是战斗的快手，调档是作业的手。这里不导入输入库，也不直接叫输入助手。
流程一拍一拍地走；飞一趟、换一次档却是一口气做完才回来，那几分钟里由 _watching 替它看着：用户叫停、路上冒出特殊奇波，当场打断。
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from functools import lru_cache, partial, wraps
from math import dist
from pathlib import Path
from types import SimpleNamespace

import cv2
from ok.task.exceptions import CaptureBusyException, CaptureException, FinishedException, TaskDisabledException, WaitFailedException

from src.kibo import capture_plan, catch_skips, consent, game_settings, hunt_plan
from src.kibo.battle import data as battle_data
from src.kibo.battle import play, roster
from src.kibo.battle.heads import Names
from src.kibo.battle.arms import Arms
from src.kibo.battle.hud import ELEMENTS, BattleHud
from src.kibo.battle.team import WEIGHTS
from src.kibo.camera_agent import ChildInputError, his_keys
from src.kibo.channel import tier, work
from src.kibo.channel.pages import recognise
from src.kibo.channel.scenes import TIER_NAMES, WORLD
from src.kibo.game_launcher import LaunchPaused, try_again
from src.kibo.game_locale import only_runs
from src.kibo.hunt_loop import BROKEN, CHASED, HANDS, SOME, UNSURE, HuntLoop, Limits, Look, Result, Rules, Store
from src.kibo.records import BEIJING
from src.kibo.route import Waypoint, angle_diff, bearing
from src.kibo.run_summary import BackfillEnd
from src.kibo.species_index import SPECIES
from src.kibo.spot_approach import Approach
from src.tasks.AIControlTask import RISK, _Hands, look_at

logger = logging.getLogger(__name__)
ORDER, STATE, REACH = work.USER / "hunt_order.json", work.USER / "hunt_state.json", work.USER / "hunt_reach.json"
RANGED = False                           # 队里有够得着远处的，用她打天上的。隔得远，血条上的 SPECIAL 认不清：模拟 220 遍里 13 遍打到了特殊奇波，查清以前关着（2026-12-23）
AUTO, HERE = 0, -1                       # 单子上「谁上场打」不写几号位的两种：自动挑练度最高的；到了那里谁在场谁打
FAR_HEROES = frozenset((101003, 103002, 107001, 107002, 108002, 108003, 112002))        # 普攻够得着远处的：寒悠悠、红宝石、西芙莉雅、米砂、璐璐卡、米蒂、艾妮丝。客户端里她们普攻锁敌 25 米，别人 10 到 15 米（skillsub_logic.lockRange，资源版本 35614636）。新出的角色不在里面，就只按练度挑
HIGH_LEAST = .3                          # 先调高了的那一档，画面上最好的一张不到这么多，就一张不投，调回打的那一档再抓。打的那一档照旧（capture_plan.Rules.least，一成）。首席 2026-12-25 定
CLOSE = .9                               # 练度差不到一成的，当差不多
HUNTING = "first_r2", "打群落"            # 第一次用要点头，记在 consent 里的编号
FIRST = ("软件会自己飞到你选的奇波那里，把普通的打掉，等它们重生再打，一直等到出现特殊奇波（异色、闪光、星彩）。\n\n"
         "为了打得快，它会先把大世界等级调低；出了特殊奇波，先调到能选的最高档再抓（单子上可以关掉）；结束时调回原来的。打怪不能撤回。\n\n"
         "看到特殊奇波马上停手，绝不去打它，停在旁边叫你来。你另外看过用卡的清单、点了同意，它才会自己用星结卡抓。\n\n"
         "长时间挂着有封号风险。随时能点「停止」：它先离开战斗，把等级调回去再停，十几秒到一两分钟。等不及就再点一下「马上放手」；"
         "那样的话，等级要你自己在大地图左上角调回来。")
REGIONS = hunt_plan.MAPS
ANYWAY = {"sweep": "不扫了，直接刷", "leftover": "照样开始", "newday": "接着刷", "vanished": "知道了，接着刷"}      # 单子上写了 anyway 的，这几句照这样答
SCREENS = {**dict.fromkeys((*WORLD, "battle", "boss_battle"), "world"), "defeated": "down",
           **dict.fromkeys(("offline", "launcher", "title", "login", "update"), "lost"),
           **dict.fromkeys(("popup", "notice", "reward", "monthly_card", "home_exit", "home_enter", "dialogue"), "popup")}
# 一场没打成的缘故，接在「先跳过」后面。downs、retreat 是队伍打不下去了，由流程停下来请用户补血
OVER = {"none": "走近了又不见了", "stuck": "走不过去", "unsure": "小地图一直看不清", "miss": "打了一阵没掉血", "health": "看不清队伍的血量",
        "blind": "看不到战斗画面", "boss": "碰上首领了", "strong": "等级比队伍高太多", "timeout": "打了太久", "hidden": "一直在挨打，看不到是谁",
        "high": "它们飞得太高，近战够不着", "mixed": "和别的奇波挤在一起，怕打错", "busy": "跟前老有新的冒出来，一直没法动手", "unread": "有奇波，可是认不清是不是要打的，没敢打"}
TAKEN_BACK = "你收回了「打群落」的同意"
KIBO_OUT, PAUSED = "自己的奇波收不回来，或者看不清收好了没有", "你按了暂停"
AGAIN, STOLEN = 5, "别的程序老是跑到游戏前面，没做成"           # 自己的桌面：一件事因为他切走，最多从头再做几回
AWAY_LONG = "你切出去满 3 分钟了"         # 和跑图一样长：看门狗满 3 分钟停整趟
TROUBLE = (RuntimeError, ValueError, OSError, LookupError, CaptureException, CaptureBusyException, WaitFailedException, ChildInputError, cv2.error)
HELD_S = 10.                             # 用自己的桌面：他一直按着 Alt、Ctrl、Win 的，最多等他松这么久
ENOUGH = TaskDisabledException, FinishedException, LaunchPaused, BackfillEnd        # 任务停了、要人登录、付费画面、风险勾取消：不能再动手了

# 下面这些是猜的，第一次实机照记录改
BESIDE_M = 30.          # 站在地上、离最近的站位这么近，就算已经在旁边，不用再飞
STROLL_M = 45.          # 一路上没有别的奇波的，这么远也走过去
WIDE_M = 40.            # 只叫用户来抓的，特殊奇波旁边 25 米内没有平地，就放远到这里再找
CLOSE_M = 20.           # 离特殊奇波要更近：21 米以外看不清它旁边有没有挨着普通的，不投（capture_hands.py）
LEASH_M = 50.           # 追着打，离最近的站位这么远就不追了
FOLLOW_M = 15.          # 跟着飞得太高的走、闪着跑，最多离最近的站位这么远
DARK_S = 1.5            # 战斗界面不见了这么久，才去认是哪一屏
FAR_S = 1.              # 画面上的标记这么久没查过，就算看不清
SEEN_S, SEEN_M = 60., 150.      # 这么久以内、这么近看准过的标记，就是眼前这只。150 米和跑图记特殊奇波时一样
SAME_M = 40.            # 两个标记离这么近就是同一只，定位线程自己也这么算
HOVER_M, REACH_M, OFF_M = 5., 3., 2.5       # 挪到落点上空时离地这么高、偏这么远以内；离地这么高就下坐骑
SUNK_M = 20.            # 说碰到过一次、账上也到底了的，再往下按这么多米，一定踩到地了
NEAR_M = 12.            # 停下来的地方离落点这么近，就看看能不能就地落
SPARE_M, HIGH_M, TALL_M = 3., 22., 3.       # 一口气起飞：比算出来的多升一点，免得差半米又起飞一次；最多升这么高，再高的边飞边升，站着升是白等；头顶这么高以上有东西才算挡着
STEPS, LOST, CALM_S, CLIMBS, CLIMB_M = 24, 8, .7, 3, 6.     # 最多挪几步；几次认不出位置就算了；挪完等多久；前面有东西挡着，最多升几次、一次几米
TURN_S = .2             # 原地转镜头人不动，只等画面跟上
AIM_S, WALKED_M, STRODE_S = 8., 3., .8         # 小地图箭头是人脸朝哪边，往前走了这么久、走出去这么远，才和镜头一致；停下来以后，记下的方向加上自己转过的，这么久以内作数
SETTLE_S, LATE_S = .3, 6.       # 下了坐骑每隔这么久看一次站稳没有；定位那边改口「没骑着」最多晚这么久，这一阵按已经下来算
ASIDE_M, MOVED_M, ASIDE_S, NO_RIDE_M = 5., 2., 1.4, 5.          # 召不出坐骑：挪开这么远、真动了这么多才算、按着走多久；上回在这么近的地方没召出来，这回先挪再召
TRAIL_S, TRAIL_M, FREE_MPS = 2., 2.5, 2.5         # 照走过的路认镜头朝哪边：看最近这么久，要走出去这么远；和记着的对不上时，还要走得这么快才信它：贴着石头滑过去的方向是歪的，也慢（记录里放开走一秒四米上下，滑着走一两米）
SAME_WAY = 5.        # 小地图箭头两眼差不到这么多度，就是没动过
SHAKE_M = .5         # 站着不动，认出来的位置自己也会晃这么远
ASTRAY, FLIPPED = 60., 135.     # 和记着的方向差这么多度，就照走过的路改；和小地图箭头要差这么多才改：人滑着走最多偏九十度，差得更多的是箭头认反了（28 趟记录里往前走着、箭头认得出的 495 眼，认反的 5 眼都差 160 度以上，滑着走、镜头正在转的不到 135 度）
LAST_ON_S = 120.        # 这么久以内认出过人在哪张图上，就当还在那张图上：换图要传送，路上一定又会认出来
UNSURE_M = 4.           # 推算的高度误差比这大，就一直按到碰着地
LIMITS = Limits(beat=.05, watch=45.)        # 打的时候两段之间几乎不停：停着的那一会儿既不出手也不躲。走到站位、转一圈、认名字，要半分钟
MANY = 3000             # 图存到这么多张（约一百兆），以后十张只留一张


def beside_the_point(act):
    """记东西、存图、写卡片这类旁枝：做不成只写进日志，接着做正事，返回 None。同一种毛病只写一次完整的，一秒几十眼，不能把日志冲掉。
    任务停了、号被退出来这些（ENOUGH）不是旁枝，照样往外抛。"""
    told = set()

    @wraps(act)
    def tried(*args, **kwargs):
        try:
            return act(*args, **kwargs)
        except ENOUGH:
            raise
        except Exception as error:
            if (key := (id(args[0]) if args else 0, repr(error))) not in told:
                told.add(key)
                logger.warning("打群落的 %s 没做成，不耽误，接着往下做", act.__name__, exc_info=True)
    return tried


# ---- 单子 ----

@dataclass(frozen=True)
class Order:
    """这一趟打什么、在哪打、打多久、出了特殊奇波怎么办。界面、AI 通道、调试都写成同一个文件。"""
    region: str
    lines: tuple                    # 一系一系的 hunt_plan.Line：用户选的名字、要打的编号
    sites: tuple = ()               # 只去这几群，写「群落12」；空的由软件挑最划算的
    most: int = hunt_plan.MOST      # 最多几处轮着去。不写就放到顶，去几处由「一圈十分钟以内」那条管（hunt_plan.LAP_S）
    low: int | None = None          # 刷的时候用第几档；None 是能选的最低档
    high: int | None = None         # 出了特殊奇波以后调到第几档；None 是能选的最高档
    hours: float = 2.
    special: str = "remind"         # remind 只提醒；capture 自己抓，要有 ticket
    after: str = "continue"         # 处理完一只以后：stop 停，continue 接着刷
    anyway: bool = False            # 今天没扫过图、还有没抓的，也照样开始，不再问
    ticket: str = ""                # 自己抓要的凭证：本人在界面上看过用卡的清单、点了同意才有，只能用一次（capture_plan.agree）
    raise_first: bool = True        # 出了特殊奇波先调高再抓；假的就在打的那一档抓（docs/spec/capture.md）
    tiers: bool = True              # 要不要调大世界等级。新号地图左上角还没有那个按钮的写假：不读也不调
    who: int = AUTO                 # 几号位上场打，1 到 3；AUTO 从队里挑练度最高的；HERE 是到了那里谁在场就谁打

    @property
    def kinds(self):
        """要打的全部编号。"""
        return tuple(code for line in self.lines for code in line.codes)

    def text(self):
        names, then = "、".join(line.full for line in self.lines), "自己抓" if self.special == "capture" else "叫你来"
        names += "，谁在场谁打" if self.who == HERE else f"，{self.who} 号位上场" if self.who else ""
        if not self.tiers:
            return (f"打{names}，在{REGIONS[self.region]}{'的' + '、'.join(self.sites) if self.sites else ''}，不动大世界等级，出了特殊奇波{then}，"
                    f"最多 {self.hours:g} 小时，处理完一只以后{'停下' if self.after == 'stop' else '接着打'}")
        low, high = (f"「{TIER_NAMES[n - 1]}」" if n else other for n, other in ((self.low, "能选的最低档"), (self.high, "能选的最高档")))
        return (f"打{names}，在{REGIONS[self.region]}{'的' + '、'.join(self.sites) if self.sites else ''}，打的时候世界等级用{low}，出了特殊奇波{f'先调到{high}再' if self.raise_first else '不调高，'}{then}，"
                f"最多 {self.hours:g} 小时，处理完一只以后{'停下' if self.after == 'stop' else '接着打'}")


def places(kinds, family=False, *, region=None, low=None, sites=(), tiers=True):
    """填单子的时候当场问：选的这几种，每张图上各有几处能去。kinds、family 和下面几样的写法都和 write_order 一样，low、sites 只管 region 那张图。
    region 那张图照一张单子合着看；别的图要另开一单，一系一系单独看。
    返回 {Line: {图的代号: (几处, {去不了的缘故: 几处})}}，一系的用 hunt_plan.told() 说成一句话。没有资料的图不在里面。
    只照资料数：落点平不平、在不在首领领地里，要开跑看了地形才知道，真去的可能少几处。"""
    return _places(hunt_plan.pick(kinds, family), _code_of(region), low, sites, tiers)


def _places(lines, region, low, sites, tiers):
    rates, top, out = hunt_plan.load_rates(), cap(), {line: {} for line in lines}
    for name in REGIONS if rates else ():
        if book := hunt_plan.load(name):
            own = dict(tier=_lowest(low, tiers), sites=sites) if name == region else {}
            for some in [lines] if own else [(line,) for line in lines]:
                for line, found in hunt_plan.places(some, _merged(book.spots, some), rates, max_level=top, gates=book.gates, climb=tiers, **own).items():
                    out[line][name] = found
    return out


def _lowest(low, tiers):
    """刷的时候最低到第几档。不动档位的号就在最低那一档，单子上写了别的也不算。"""
    return low if low and tiers else 1


def _merged(spots, lines):
    """单子上有的那些，近的并成一处。旁边别的种类先拿掉再并：并进来的话，好好的一处会跟着它变成去不了。"""
    return hunt_plan.merge([s for s in spots if any(line.at(s) for line in lines)])


def _code_of(region):
    return {name: code for code, name in REGIONS.items()}.get(region, region)


def write_order(kinds, region, *, family=False, sites=(), **more):
    """写下单子，返回 Order。kinds 一种一种地列：[("苗鸡", True), ("嘟噜", False)]，名字或编号，后面是要不要连同进化形态；只写名字的照 family。
    region 写图名或代号。哪里不对、这几种在这张图上一处都没有、处数少得放不下，都抛 ValueError 说清楚，不写。"""
    order = _checked(dict(region=(region := _code_of(region)), lines=hunt_plan.pick(kinds, family), sites=tuple(sites), **more))
    found = {line: maps for line, maps in _places(order.lines, region, order.low, order.sites, order.tiers).items() if region in maps}       # 没有资料的先不拦，开跑的时候会说
    if found and not (going := [line for line, maps in found.items() if maps[region][0]]):
        raise ValueError(hunt_plan.nowhere(found))
    if found:
        hunt_plan.check_room(going, order.most)
    work.keep(ORDER, {"made": MADE, **asdict(order)})
    return order


MADE = 2            # 单子的写法。以前的没有这一项，里面写着「不先调高」，可那时候界面上没得选，不是他的意思


def read_order():
    """这一趟的单子。没有、写坏了都抛 ValueError，写明缘故。"""
    try:
        row = json.loads(ORDER.read_text(encoding="utf-8"))
        if row.pop("made", 1) < MADE:
            row.pop("raise_first", None)
        lines = hunt_plan.group(row.pop("kinds")) if "kinds" in row else tuple(       # 以前的单子只有一串编号
            hunt_plan.Line(one["name"], tuple(one["codes"]), one["family"]) for one in row["lines"])
        return _checked({**row, "lines": lines, "sites": tuple(row["sites"])})
    except FileNotFoundError:
        raise ValueError("还没有单子：先选好打哪种奇波、在哪张图、打多久。") from None
    except (OSError, TypeError, AttributeError, LookupError, json.JSONDecodeError):
        logger.warning("打群落的单子读不出来", exc_info=True)
        raise ValueError("单子读不出来，请重新选一遍。") from None


def _checked(row):
    """不对就抛 ValueError，写着哪里不对。先看写的是不是那种东西，再看数对不对。"""
    if strange := row.keys() - Order.__dataclass_fields__.keys():
        raise ValueError(f"单子上不认识「{'、'.join(sorted(map(str, strange)))}」这一项")
    order = Order(**row)
    level, number, words = (lambda v: v is None or type(v) is int), (lambda v: type(v) in (int, float)), (lambda v: all(isinstance(x, str) for x in v))
    for name, fits, why in (("low", level, "世界等级要写第几档"), ("high", level, "世界等级要写第几档"), ("hours", number, "最多打多久，要写几小时"),
                            ("most", lambda v: type(v) is int, "轮着去几处，要写个数"),
                            ("lines", lambda v: all(words((one.name, *one.codes)) and one.codes for one in v), "打哪几种，要写奇波的名字"),
                            ("sites", words, "只去哪几群，要写成「群落12」这样"), ("ticket", lambda v: isinstance(v, str), "用卡的凭证要写成字"),
                            ("raise_first", lambda v: type(v) is bool, "先不先调高，要写要或者不要"),
                            ("who", lambda v: type(v) is int and HERE <= v <= 3, "谁上场打，只能写 1、2、3 号位，0 自动挑练度最高的，-1 谁在场谁打")):
        if not fits(getattr(order, name)):
            raise ValueError(why)
    for bad, why in ((not order.lines, "还没选打哪种奇波"), (order.region not in REGIONS, f"「{order.region}」去不了，只能是{'、'.join(REGIONS.values())}"),
                     *((n is not None and n not in range(1, len(TIER_NAMES) + 1), f"没有第 {n} 档") for n in (order.low, order.high)),
                     (order.low and order.high and order.high < order.low, "抓的时候的世界等级不能比打的时候还低"),
                     (not 0 < order.hours <= 24, "最多打多久，要在 24 小时以内"), (order.most not in range(1, 25), "轮着去几处，要在 1 到 24 之间"),
                     (order.special not in ("remind", "capture"), "出了特殊奇波，要么提醒你，要么软件自己抓"),
                     (order.special == "capture" and not order.ticket, "要软件自己抓，得先看过用卡的清单、点了同意"),
                     (order.after not in ("stop", "continue"), "处理完一只以后要么停下，要么接着打"),
                     *((not re.fullmatch(r"群落\d+", site), f"「{site}」不是群落编号，要写成「群落12」这样") for site in order.sites)):
        if bad:
            raise ValueError(why)
    return order


def begin(task):
    """开跑之前查两样：点过头、有单子。后台桌面、自己的桌面都能打。返回单子；缺一样就说清楚，返回 None，任务什么都不做。"""
    why, order = "", None
    if not consent.given(*HUNTING):
        why = "让软件自己打群落，第一次要你点头，这次没有开始。"
    else:
        try:
            order = read_order()
            if order.special == "capture":          # 只看不取：开跑之前会问两遍，凭证只能用一次
                capture_plan.peek(order.ticket)
        except (ValueError, capture_plan.Refused) as error:
            order, why = None, f"没有开始打群落。{error}"
    if why:
        task.log_info(why, notify=True)
    return order


# ---- 计划 ----

@dataclass(frozen=True)
class Land:
    """这张图上往哪落：地形、哪里不许去、所有奇波的站位。"""
    data: object
    shut: object = None
    crowd: tuple = ()
    others: tuple = ()              # 单子上没有的那些站在哪：(横, 竖, 那一群里有哪几种)
    usual: tuple = ()               # 其中平常都在的（不用做任务、不分昼夜、不是首领）：(横, 竖, 这个站位平均几只)
    ports: tuple = ()               # 真能传过去的点，世界米；空是不知道，照地形资料里的落点
    ground: object = None           # ExactGround，算要爬多高；没有就当平地


def _bosses(task, region, data):
    """首领的领地：(横, 竖, 半径)，世界米。"""
    from src.kibo import boss_territory
    from src.tasks.KiboRouteTask import TERRITORY_FILE
    table = boss_territory.load(TERRITORY_FILE)
    return [(*data.world(*xy), boss_territory.radius(table, region, xy)) for xy in task._boss_points(region)]


def no_landing(task, region, data, spare=0.):
    """哪里不许落。返回 where(横, 竖)，世界米：为什么不许，能落的是空串。首领领地外面再多留 spare 米。"""
    from src.kibo import no_go
    from src.kibo.boundary import inside
    areas, bosses = no_go.zones(region, data.scale), _bosses(task, region, data)

    def where(x, z):
        at = data.pixel(x, z)
        return ("那里在地图边界外面，过不去。" if not inside(region, *at, data.scale) else "那里被空气墙围着，飞不进去。" if no_go.walled_off(region, *at) else
                "那里在城里，或者在不能飞的地方，不落。" if any(zone.contains(at) for zone in areas) else
                "那里在首领的地盘里，过去会把首领惹过来，没有去。" if any(dist((x, z), boss[:2]) <= boss[2] + spare for boss in bosses) else "")
    return where


class Site:
    """一张图上哪几处落得下去：资料、站位、首领领地、禁飞区、挑落点，都和开跑时（plan_for）用同一套，单子那一页说的几处才和开跑时一样。
    挑过的记着。地形不留在手上，要挑新的才去拿（game_data 记着，和跑图共用一份）：占着文件，坏了的数据包就换不了。
    要读盘、要算，只在后台线程里用；挑过的再问不读盘。没有资料、没有地形抛 LookupError。"""

    def __init__(self, region):
        from src.kibo import game_data, snap, susu, teleport
        from src.tasks.KiboRouteTask import KiboRouteTask
        book, data = hunt_plan.load(region), game_data.load(region)
        if book is None or data is None:
            raise LookupError(f"没有{REGIONS[region]}的{'奇波资料' if book is None else '地形'}")
        asked, light = SimpleNamespace(), replace(data, ground=None, surface=None, flags=None, solids=None)        # light：只拿来换算坐标
        asked._boss_points = partial(KiboRouteTask._boss_points, asked)
        self.region, self.spots, self.made = region, hunt_plan.with_stands(book.spots, snap.table_for(region), data), {}
        self.bosses, self.shut = _bosses(asked, region, light), no_landing(asked, region, light)
        self.crowd = tuple(at for s in self.spots for at in s.stands or ((s.x, s.z, None),))
        self.ports = tuple(light.world(*at) for at in teleport.transfers(susu.load(), region))

    def fit(self, spots):
        """并好的这几处，各自挑好落点。地形这会儿拿不到的，那几处原样还回来。"""
        from src.kibo import game_data
        key = lambda spot: (spot.key, spot.stands)
        fresh = [spot for spot in spots if key(spot) not in self.made]
        data = game_data.load(self.region) if fresh else None
        for spot in fresh if data is not None else ():
            one, = hunt_plan.with_ground([spot], data, shut=self.shut, others=self.crowd, ports=self.ports)
            self.made[key(spot)] = dict(land=one.land, rough=one.rough, cave=one.cave, station=one.station)
            time.sleep(.001)                        # 一整张图要挑几百处，让界面线程有空画
        return [replace(spot, **self.made.get(key(spot), {})) for spot in spots]


def site_of(region, mark=()):
    """这张图看过地形的 Site，一次打开软件只造一回。mark 是资料的样子，换了就重造；首领领地学到新的也重造。"""
    from src.tasks.KiboRouteTask import TERRITORY_FILE
    try:
        learned = TERRITORY_FILE.stat().st_mtime_ns
    except OSError:
        learned = 0
    return _site(region, mark, learned)


@lru_cache(maxsize=4)
def _site(region, mark, learned):
    return Site(region)


def plan_for(task, order, nav, state):
    """单子 → (计划, 这张图上往哪落)。缺资料、一处都不能去时抛 ValueError。"""
    from src.kibo import snap, susu, teleport
    region = order.region
    source, book, rates = getattr(nav, "exact_source", None), hunt_plan.load(region), hunt_plan.load_rates()
    ground = source(region) if source else None         # 没开贴地飞行的时候连问法都没有
    if ground is None:
        raise ValueError(f"没有{REGIONS[region]}的地形资料，或者没打开贴地飞行，不敢落到它们旁边。")
    if book is None:
        raise ValueError(f"本机没有{REGIONS[region]}的奇波资料，不知道去哪打。")
    if rates is None:
        raise ValueError("本机没有特殊奇波的概率资料，算不出打哪里划算。")
    data = ground.data
    bosses, shut = _bosses(task, region, data), no_landing(task, region, data)
    level = team_level() if order.low is None else None        # 用户自己选了档位的，不为多出几只往高调
    whole = hunt_plan.with_stands(book.spots, snap.table_for(region), data)
    where = [(at, _codes(s) - set(order.kinds)) for s in whole for at in s.stands or ((s.x, s.z, None),)]
    crowd, others = tuple(at for at, _ in where), tuple((*at[:2], codes) for at, codes in where if codes)
    usual = tuple((*at[:2], s.count / max(1, len(s.stands))) for s in whole if s.kind == "群落" and not s.quest and not s.appear and _codes(s) - set(order.kinds)
                  for at in s.stands or ((s.x, s.z, None),))
    mine = _merged(whole, order.lines)
    skip = [s for s in mine if order.sites and s.site not in order.sites]                   # 不去的那几群不用算落点，留着是为了说清楚为什么
    ports = tuple(data.world(*at) for at in teleport.transfers(susu.load(), region))
    spots = hunt_plan.with_ground([s for s in mine if s not in skip], data, shut=shut, others=crowd, ports=ports, ground=ground) + skip
    here = state()
    want = hunt_plan.Want(order.kinds, tier=_lowest(order.low, order.tiers), max_level=cap(), lines=order.lines, sites=order.sites)
    start = data.world(here.x, here.y) if here.located and here.region == region else None
    plan = hunt_plan.build(spots, want, rates, region=region, start=start, keep_out=bosses, avoid=shut, most=order.most, gates=book.gates, climb=order.tiers,
                           easy=level, swept=_swept_today(), pure=not order.sites, elsewhere=_places(order.lines, region, order.low, order.sites, order.tiers))
    return replace(plan.whole(), others=others), Land(data, shut, crowd, others, usual, ports, ground)


def _codes(spot):
    return {code for code, _ in spot.members}


def _others(order, plan):
    """这几处混着的、单子上没有的奇波叫什么。"""
    return sorted({SPECIES[code][0] for s in plan.spots for code in _codes(s) - set(order.kinds) if code in SPECIES})


def _late_forms(order, plan):
    """有的进化形态要到高一点的档才出现。为它们调高了的，说清楚整张单子为什么不在最低那一档刷；没调高的，说清楚这次碰不上谁。"""
    book, gone, out = hunt_plan.load(order.region), {code for line, _ in plan.absent for code in line.codes}, []

    def helps(code):                                    # 调上去就去得了它那里；只在夜里出现的、太强的，调上去也没用
        line = hunt_plan.Line("", (code,))
        return order.tiers and _places((line,), order.region, None, order.sites, True)[line].get(order.region, (0,))[0] > 0
    for first in sorted(set(book.gates.values())) if book else ():
        name, names = TIER_NAMES[first - 1], lambda codes: "、".join(SPECIES[code][0] for code in codes if book.gates.get(code) == first and code not in gone and code in SPECIES)
        if first == plan.min_tier > (order.low or 1):
            out.append(f"{names(plan.want.codes)}要到「{name}」才出现，所以这一单打的时候世界等级不会比这一档低。")
        if late := names(plan.want.late):
            able = names(filter(helps, plan.want.late))
            out.append(f"{late}要到「{name}」才出现，这次打的时候世界等级比它低，碰不上。" + f"想碰上{able}，就把打的时候的世界等级选成「{name}」。" * bool(able))
    return out


def _swept_today():
    """今天凌晨 4 点以后，两张图是不是都从头到尾扫过了。和首页「今天跑完过的图」同一个算法。"""
    from src.kibo.run_index import RunIndex, day_of
    today = day_of(datetime.now(BEIJING))
    return set(REGIONS) <= {region for run in RunIndex().recent(50) if run.whole and (run.day, run.ended, run.first) == (today, "done", 1)
                            for region in run.regions}


def team_level():
    """队伍大约几级：名单里没写谁在队里，拿等级最高的三个估。不够三个就不知道，不拿它和敌人比。"""
    from src.kibo.battle import data as battle, roster
    levels = sorted((one.level for one in roster.load(battle.load()).characters if one.level), reverse=True)
    return levels[2] if len(levels) > 2 else None


def strongest(members, owned, facts):
    """队里三个人谁上：(几号位, 是谁、为什么)。比不出来是 (0, 缘故)。members 是一到三号位 [(编号, 名字, 几级)]，owned 是名单 {编号: OwnedCharacter}。
    比的是等级给的攻击，乘上普攻等级、装备强化各多打多少（和配队同一套数）；有人没填的那一样，三个人都不比。练度差不多的，够得着远处的优先。"""
    if lost := [name for id, name, _ in members if id not in owned]:
        return 0, f"上回看角色的时候还没有{'、'.join(lost)}"
    rows, levels = [owned[id] for id, *_ in members], [level or owned[id].level for id, _, level in members]
    if None in levels:
        return 0, "没看清她们各是几级"
    marks, told = [facts.attack(level) for level in levels], [[f"{level} 级"] for level in levels]
    for step, first, got, words in ((WEIGHTS["技能每级"], 1, [one.skills.get("普攻") for one in rows], "普攻 {} 级"), (WEIGHTS["装备每级"], 0, [one.gear for one in rows], "装备 +{}")):
        if None not in got:
            marks = [mark * (1 + step * (n - first)) for mark, n in zip(marks, got)]
            told = [[*some, words.format(n)] for some, n in zip(told, got)]
    top = max(range(len(marks)), key=lambda i: marks[i])
    best = max(range(len(marks)), key=lambda i: (members[i][0] in FAR_HEROES and marks[i] >= CLOSE * marks[top], marks[i], -i))
    why = "队里她练度最高" if marks[best] == marks[top] else f"练度和{members[top][1]}差不多，又够得着远处"
    return best + 1, f"{best + 1} 号位的{members[best][1]}（{'、'.join(told[best])}），{why}"


def cap():
    """最高打多少级的。不知道队伍几级，就不按等级挑。"""
    level = team_level()
    return None if level is None else level + play.TOO_HIGH - 1


def loop_for(task, order, plan, port):
    """接好的流程。上次没跑完的进度、没调回去的档位都接着算。"""
    rules = Rules(risk_ok=task.config.get(RISK) is True, explained=True, swept=_swept_today(), on_special=order.special, after=order.after,
                  tiers=order.tiers, low=order.low, high=order.high, hours=order.hours, raise_first=order.raise_first)
    port.loop = HuntLoop(plan, port, rules, saved=Store(STATE).load(), limits=LIMITS)
    return port.loop


# ---- 任务线程上那一圈 ----

def run(task, order, nav, state, fly):
    """照单子打，到时间、用户叫停、做不下去了才回来。返回半路停下的缘故，好好结束的是空串。界面、调试从 task.hunt 拿流程：
    question 在等用户答什么、reply() 答、stop() 收好尾再停、pause()、resume()、status() 进度。"""
    task._transfer_failures = 0                         # 上一趟传送失败的次数别算到这一趟头上
    for _ in range(8):
        if (here := state()).located and here.mounted is not None:
            break
        task.sleep(.4)                              # 刚开始那几拍还认不出位置，也看不出骑没骑
    try:
        plan, land = plan_for(task, order, nav, state)
        purse = capture_plan.Purse(order.ticket, lambda: capture_plan.rules(task.config)) if order.special == "capture" else None
    except (ValueError, capture_plan.Refused) as error:
        task.log_info(str(error), notify=True)
        return str(error)
    record, shown = Record(task._recorder.folder), -math.inf
    going = plan.without(plan.later)
    record.say(f"单子：{order.text()}。{len(going.spots)} 处：" + "；".join(f"{s.site}「{s.name}」{s.count:g} 只" for s in going.spots) + f"。{going.lap_text()}")
    if plan.absent:
        elsewhere = any(n for _, found in plan.absent for n, _ in found.values())
        record.say(why := f"这次不打{hunt_plan.said(dict(plan.absent))}。" + "一趟只打一张图，别的图上有的要另开一单。" * elsewhere)
        task.log_info(f"打群落：{why}", notify=True)
    task.log_info(f"打群落：{going.lap_text()}")
    for why in _late_forms(order, plan):
        record.say(why)
        task.log_info(f"打群落：{why}")
    if others := _others(order, going):
        record.say(why := f"这几处还混着{'、'.join(others)}，挡在跟前的才顺手打。见到特殊的，不管是哪一种都停手。")
        task.log_info(f"打群落：{why}")
    port = HuntPort(task, nav, state, fly, plan, land, order=order, record=record, told=_told(), level=team_level(), purse=purse, arms=Arms(REACH) if RANGED else None)
    from src.kibo.map_service import MapService
    with MapService.icons_only():
        task.hunt = loop = loop_for(task, order, plan, port)
        try:
            if not (here.located and here.region == order.region) and (why := port.cross()):
                record.say(why := f"没能去到{REGIONS[order.region]}：{why}")
                task.log_info(why, notify=True)
                return why
            rounds = loop.run["rounds"]
            while (wait := loop.step()) is not None:
                task._stall.beat()
                if why := only_runs(getattr(task, "_game_lang", None)):       # 开头没认出来、半路才认出是外服：读等级、开打都过不去，别再飞了
                    raise BackfillEnd(why)
                if loop.run["rounds"] > rounds:
                    rounds = loop.run["rounds"]
                    port.lap_done(rounds)
                if not consent.given(*HUNTING):
                    if loop.question is not None and loop.question.key == "keep":       # 收尾时问的「调不调回去」：收回了同意，就不再等他答，也不再替他动
                        loop.let_go(TAKEN_BACK)
                    elif not loop.held:
                        loop.stop(TAKEN_BACK)
                if loop.phase == "paused" and not _paused(task):
                    task.pause()                        # 流程自己停下等人的，任务也跟着暂停：界面上的「继续」就能接着来
                if _paused(task):
                    _wait(task, loop)
                task.sleep(wait)
                if time.monotonic() - shown >= 5.:
                    shown = time.monotonic()
                    port.progress()
        except ENOUGH as error:
            port.enough(error)
            loop.step()
        except Exception as error:                      # 流程自己的错它自己接得住，这是外面这一圈断的。扔给框架的话，玩家看到的是一句英文，不知道还有一只特殊奇波在等他（2026-12-24）
            loop.crash(error)
            return f"{BROKEN}，停下了"
        finally:
            try:
                port.close()
            except Exception:                           # 助手断了，键松没松说不准，助手自己隔一会儿没消息也会松。后面的还得收拾完
                logger.exception("打群落收场的时候，快手没收好")
            record.close()
            task.hunt = None
            task._run_summary.maps.clear()              # 路上看到的已经记进记录簿了；留着的话，收尾会当成跑图没跑完来说
    if port.fatal is not None and not isinstance(port.fatal, BackfillEnd):
        raise port.fatal
    return str(port.fatal or "")


def _paused(task):
    """用户按了暂停。首页停的是任务，旧界面运行栏停的是整个软件。
    自己的桌面上窗口最小化、有一截出了屏幕，框架也会停掉整个软件（_frame_paused 记着是它停的）：那是切走，不是他按的。"""
    ours = vars(task).get("_child") is None and vars(task).get("_frame_paused") is not None
    return task.executor.blocked_by_pause() and not ours or task.paused


def _away(task) -> bool:
    """用自己的桌面、已经接管过，这会儿游戏不在最前面，或者窗口有一截出了屏幕、软件被框架停着。"""
    return vars(task).get("_child") is None and vars(task).get("_took_over") is True and (
        not task._game_front() or vars(task).get("_frame_paused") is not None and task.executor.paused is True)


def _wait(task, loop):
    """暂停着：松手等人。界面上点了「继续」就接着来，从 task.hunt 继续、叫停的也听。"""
    loop.pause()
    if loop.phase == "clean":                       # 收尾要开大地图，等继续了再做。快手记着是暂停停的，不收起来就再也不动了
        loop.port.release()
        loop._drop()                                # 交代了还没做的那件一起放下，继续以后重新交代，不当成做过、没做成
    else:
        loop.step()
    while _paused(task) and loop.waiting:
        task._stall.beat()
        task.sleep(.3)
    if _paused(task):
        task.unpause()
    loop.resume()                                   # 先放开：接下来要看人在哪，他还在别的窗口里的，从这里起照常最多等 3 分钟
    loop.port.afresh()


def _told():
    """返回一个问法：定位线程这会儿是不是在提醒附近有特殊奇波。打的时候每一帧都要问，所以只看一个数，不等它的锁（它存盘的时候会拿着）。"""
    from src.kibo.map_service import NOTICE_SECONDS, MapService
    service = MapService.instance()
    return lambda: 0 <= service.clock() - service.special_kibo_at < NOTICE_SECONDS


class Record(play.Diary):
    """这一趟的记录，放在跑图记录的文件夹里：hunt.md 给人看，hunt.jsonl 找毛病用，图和跑图的图放在一起，跟着它们一起清。"""
    stem = "hunt"

    def __init__(self, folder, clock=time.perf_counter):
        self.clock, self.began, self.last, self.shot_at, self.pictures = clock, clock(), None, -math.inf, 0
        self._begin(Path(folder), f"{self.stem}.jsonl", f"frames/{self.stem}_")

    def t(self):
        return round(self.clock() - self.began, 2)

    @beside_the_point
    def row(self, **fields):
        super().row(**{"t": self.t(), **fields})

    @beside_the_point
    def picture(self, frame, t):
        self.pictures += 1
        if self.pictures <= MANY or self.pictures % 10 == 0:
            super().picture(frame, t)

    @beside_the_point
    def say(self, text):
        self.row(say=text)
        self._put(partial(self._tell, f"{datetime.now(BEIJING):%H:%M:%S} {text}\n"))

    def _tell(self, line):
        with (self.folder / f"{self.stem}.md").open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(line)

    @beside_the_point
    def look(self, phase, look, frame):
        """每一眼看到什么，变了才写；图也是，最多两秒一张，一直没变的十秒一张。"""
        t = self.t()
        row = dict(phase=phase, scene=look.scene, special=[look.minimap, look.guide, look.head], edge=look.edge, fighting=look.fighting,
                   targets=look.targets, hp=None if look.hp is None else round(look.hp, 1), why=look.why)
        if changed := row != self.last:
            self.last = row
            self.row(t=t, look=row, place=look.place)
        if frame is not None and t - self.shot_at >= (2. if changed else 10.):
            self.shot_at = t
            self.picture(frame, t)


class _Page:
    """一场打斗写进这一趟的记录：时刻换成这一趟的，带上是第几场。"""

    def __init__(self, record, began, number):
        self.record, self.began, self.number, self.folder = record, began, number, record.folder

    def row(self, t=0., **fields):
        self.record.row(t=round(self.began + t, 3), fight=self.number, **fields)

    def picture(self, frame, t):
        self.record.shot_at = self.began + t        # 打的时候一秒一张都从这里来，外面那一眼不用再存
        self.record.picture(frame, self.began + t)

    def clip(self, *what):
        self.record.clip(*what)


# ---- 眼睛 ----

class Senses:
    """从画面上认东西的几样。测试里换成假的。"""
    watch, reader = play.Lookout, BattleHud

    def mounted(self, frame):
        """骑着、没骑；不像在大世界里是 None。"""
        import src.kibo.map_service  # noqa: F401  它会把 bsm 的位置加进搜索路径
        from bsm.mount import detect_mount_state
        state = detect_mount_state(frame)
        return None if state is None else bool(state.mounted)

    def scene(self, hands, frame):
        """认整屏的字，看是哪一屏。正在换的画面多看几眼。"""
        for _ in range(4):
            with hands.lent():
                name = recognise(look_at(hands.task, frame, hands.task._boxes(frame, fresh=True))).scene
            if name not in ("unknown", "loading"):
                break
            hands.sleep(.5)
            newer = hands.picture()
            frame = frame if newer is None else newer           # 静止的画面没有新的
        return SCREENS.get(name, "other")


class RouteHands(_Hands):
    """作业的手，用在跑图任务上：调档、关窗口。跑图时 AI 通道在后台桌面里是只读的，每一下借它的出口用一次，用完原样还回去。"""

    def __init__(self, task, record):
        self.task, self.frame, self.fresh, self.shots = task, None, False, SimpleNamespace(add=lambda note, frame: None)
        self.errand, self.record = SimpleNamespace(name="hunt", title="反复打一种奇波", said="", halt=False), record
        self.own = vars(task).get("_child") is None                 # 游戏开在用户自己的桌面上
        self.renew()

    def renew(self):
        """从这里重新算起：前面切走过几回，已经等过他、也重新看过了。"""
        self.aways = vars(self.task).get("_aways", 0)

    def strayed(self) -> bool:
        """自己的桌面上，从上次 renew() 到现在他切走过，不管回没回来：手上看到的都不作数。"""
        return self.own and vars(self.task).get("_took_over") is True and (vars(self.task).get("_aways", 0) != self.aways or not self.task._game_front())

    @contextmanager
    def lent(self):
        task, lent = self.task, dict(_ai_child=self.task._child, _child_readonly=False, allow_paid=False, held=set(), cache=None)
        kept = {name: vars(task)[name] for name in lent if name in vars(task)}
        vars(task).update(lent)
        try:
            yield
        finally:
            for name in lent:
                vars(task).pop(name, None)
            vars(task).update(kept)

    def _do(self, op, **args):
        with self.lent():
            return super()._do(op, **args)

    def look(self):
        with self.lent():
            return super().look()

    def quick(self, keys=None, **more):
        """他在游戏里把普攻、反制、闪避互相调换过的，照他的按。只信这一趟开跑前核对时读到的：以前存下来的，他可能已经改回去了。"""
        if keys is None and "table" not in more:
            keys = game_settings.fight_keys(vars(self.task).get("_settings_now") or {})
        with self.lent():
            return super().quick(keys, **more)

    def release(self):
        with self.lent():
            super().release()

    def open(self):
        """有个页面关不掉、一直进不了大世界：停下等人，不是整趟结束。任务停了、勾取消了的，任务自己下一拍就会停。
        游戏开在他自己的桌面上的，软件不替他走回去（那条路全靠后台桌面里的助手），说清停在哪一页、请他做什么。"""
        if self.own:
            from src.tasks.KiboRouteTask import KiboRouteTask
            raise work.Halted(KiboRouteTask._parked(self.task, self.frame))
        try:
            self.task._restore_game()
        except LaunchPaused as error:
            raise work.Halted(try_again(error)) from error

    def _mind(self):
        super()._mind()
        if _paused(self.task):
            raise work.Halted("你按了暂停")
        if self.strayed():
            raise work.Away(work.AWAY)


# ---- 端口 ----

class HuntPort:
    """hunt_loop.Port 的每一样，写在 docs/spec/hunt.md 的表里。看不清的一律填「?」或 None，绝不能填成没有。"""
    ring = hunt_plan.LAND_NEAR_M, hunt_plan.LAND_FAR_M           # 落在离它们多近到多远
    plain, sparing = None, True                                  # 用户的设置（每次现问）；要不要给低的那一档留一张卡，见 _card_rules
    lied = None                                                  # 小地图箭头被走过的路推翻的时候指着几度。没推翻过、又信得过了是 None
    trail = ()                                                   # 一直往前走着的这一小段路，人都在哪：(时刻, 在哪, 镜头转过几度)。转过大弯、横着走过就从头记
    last_on = "", -math.inf                                      # 最近一次认出人在哪张图上、什么时候
    no_ride = None                                               # 这一趟在哪几处没召出坐骑。空着的（跑图路上去抓的那个端口）召不出来不挪，照跑图的老办法

    def __init__(self, task, nav, state, fly, plan, land, *, order, record, told=lambda: False, level=None, hands=None, wings=None,
                 senses=None, marks=None, clock=time.perf_counter, purse=None, arms=None):
        from src.kibo.kibo_marks import KiboMarks
        self.task, self.nav, self.state, self.fly, self.plan, self.land, self.data = task, nav, state, fly, plan, land, land.data
        self.order, self.record, self.told, self.level, self.clock, self.purse = order, record, told, level, clock, self._lend(purse)
        self.hands, self.senses, self.marks = hands or RouteHands(task, record), senses or Senses(), marks or KiboMarks.shared()
        self.wings, self.arms = wings or self._wings, arms          # 队里谁够得着远处，一趟一份
        self.loop = self.job = self.fatal = None
        self.zero = time.time() - clock()       # 流程要的是能换算成日期的秒数，又不能跟着系统改时间跳
        self.quick = self.fight = None                              # 快手和这一场，只在要打的时候有
        self._know(order.kinds)
        self.number = self.room = 0                                 # 第几场；这一处有几个刷新点，数到打倒几只不会比它多（够数以后又找到的另算）
        self.seen_t = self.ui_at = self.got_at = -math.inf
        self.eyes, self.sentry = self.senses.reader(), self.senses.watch(told, keep=False)
        self.known = {mark["id"] for mark in self._today() or ()}   # 开刷之前就标过的
        self.hinted = set()                                         # 打的时候弹过提示的是哪几种话，一趟一种只弹一次
        self.said, self.passed = [], []                             # 告诉过流程的特殊奇波都在哪；为它掉过一次头的，飞着的时候不再拦
        self.edge, self.fresh, self.edge_at, self.waiting = 0, None, -math.inf, False
        self.apart = False                                          # 这一回只能停在特殊奇波几十米外
        self.off_at = self.blow_at = -math.inf                      # 上一次自己下坐骑、挥最后一刀是几时
        self.aim = self.stood = None                                # 还没转过的时候镜头朝哪边；落地时人在哪
        self.who, self.picks = max(0, order.who), 2 * (order.who == AUTO)           # 几号位上场打，0 是谁在场谁打；自动挑的还能看几回编队页，挑好了就不再看
        self.no_ride = []
        self.aim_at = -math.inf                                     # 上面那个方向是什么时候记的

    def _know(self, kinds=()):
        """认名牌、圆标、高低要的资料。kinds 是单子上的编号，空的就是没有单子，谁都一样。"""
        every = {row[0] for row in SPECIES.values()}
        self.names, facts = Names({SPECIES[code][0] for code in kinds if code in SPECIES}, every), battle_data.load()
        about = {name: facts.custom_stage([(name, 1)]).enemies[0] for name in every} if facts else {}
        self.badges = {name: {ELEMENTS.index(one) for one in row.elements} for name, row in about.items()}         # 每一种血条上是什么圆标
        self.anyone = Names(every, every, anyone=True, first=self.names.wanted, big=[name for name, row in about.items() if row.rank != "小怪"])
        sizes = capture_plan.load()
        self.tall = {code: row[0] for code, row in sizes.bodies.items()} if sizes else {}         # 奇波编号 → 名牌比身子正中高几米

    # ---- 流程要的 ----

    def now(self):
        return self.clock() + self.zero

    def look(self):
        try:
            try:
                return self._look()
            except work.Away:                       # 他切走了：等他回来。这一眼什么都不算看清，流程下一眼重新来
                self._front_again()
                return self._blur()
        except ENOUGH as error:
            self.enough(error)
            return self._blur()
        except work.Halted:                         # 认字的时候被叫停了，任务自己马上会停
            return self._blur()

    def peek(self):
        """停着等用户的时候看一眼：只看，不碰键鼠，那一问也照样挂着。整个软件暂停着的时候取画面会一直卡到继续，停止都听不见，所以不看。"""
        if _paused(self.task) or _away(self.task):          # 他正在别的窗口里：要画面就得等他，不看
            return None
        self._renew()
        try:
            return self._glance()[0]
        except ENOUGH as error:
            self.enough(error)
            return self._blur()
        except work.Halted:
            return self._blur()

    def rested(self) -> float:
        """用自己的桌面：停着等他切回来，一共等了几秒。流程照它把钟往后拨（HuntLoop._rest）。后台桌面没有这回事。"""
        return vars(self.task).get("_refresh_paused", 0.) if vars(self.task).get("_child") is None else 0.

    def _renew(self):
        getattr(self.hands, "renew", lambda: None)()

    def _front_again(self):
        """他切走了，或者切走过又回来：手收起来，等游戏回到最前面，先前看到的都不算数。满 3 分钟没回来的，看门狗整趟停，从这里抛出去。"""
        self._put_down()
        self.task._require_front()
        self.task.sleep(.3)                         # 刚切回来，松开 Alt、画面缓过来都要一会儿
        until = self.clock() + HELD_S
        while vars(self.task).get("_child") is None and his_keys() and self.clock() < until:
            self.task.sleep(.1)
        self._renew()
        self.aim, self.last_on = None, ("", -math.inf)          # 他可能自己传到别的图去了
        self.sentry = self.senses.watch(self.told, keep=False)

    def enough(self, error):
        """不能再动手了，连收尾都不做：下一步当场放手，把话说清楚。"""
        self.fatal = self.fatal or error
        why = str(error)
        if self.task.config.get(RISK) is not True:
            why = "你取消了「我已了解键鼠模拟的封号风险」"
        elif self.task._stall.fired:
            why = AWAY_LONG if _away(self.task) else "很久没有进展，软件自己停下了"
        elif not self.task.enabled:                 # 停了以后先冒出来的是哪种异常说不准，看任务还开着没有
            self.loop.stop()                        # 是用户要停的，这一趟就算完了，不留进度
            why = "你点了停止"
        self.loop.let_go(why or "软件停下了")

    def afresh(self):
        """用户可能动过手（暂停过、在等他回答）：骑着的话，高度账和人对不上了，下一程先传送、落地重新定。人在哪张图上也不能照先前的算。"""
        self.off_at, self.last_on = -math.inf, ("", -math.inf)
        if self.state().mounted is not False:
            self.task._backfill_relocate = True

    def _look(self):
        keen = self.loop.phase in ("watch", "fight") or self.quick is not None and self.loop.phase in ("leave", "clean")
        if self.waiting:
            self.waiting = False
            self._card("等你回答", "")
            self.afresh()
        mine = self.loop.run["special"]
        if mine and mine["place"] and not mine.get("guess") and not self._heard(dict(zip("xz", mine["place"]))):
            self.said.append(tuple(mine["place"]))      # 流程接手了才算说过：正忙着别的、还在等回答时看到的，不能就这么漏掉
        if not keen:
            self._put_down()
        look, frame = self._close_up() if keen else self._glance()
        if look.found:
            self._note_special()
        self.record.look(self.loop.phase, look, frame)
        return look

    def strike(self):
        if self.fight is not None:                  # 黑了一阵刚收起快手、战斗界面又回来了的那一眼，手里没有东西
            self.fight.strike()

    def cease(self):
        self.job = None
        if self.fight is not None:
            self.fight.cease()

    def release(self):
        self.cease()
        self._put_down()
        self.task._hold_forward(False)

    def start(self, name, **args):
        self.job = name, args

    def poll(self):
        """一口气做完。飞一趟要几分钟，流程就在这里等着。"""
        if self.job is None:
            return Result(False, note="没有在做的事")
        (name, args), self.job = self.job, None
        return self._run(name, **args)

    def notify(self, text):
        self.record.say(text)
        loud = self.loop.run["special"] or self.loop.held or self.loop.phase == "done"     # 跳过一处、调好了档，只写进日志
        self._log(f"打群落：{text}", bool(loud))

    @beside_the_point
    def _log(self, text, notify):
        self.task.log_info(text, notify=notify)

    @beside_the_point
    def _hint(self, key, text):
        """打的时候要让用户知道的一句。down 单子上写的那一位倒下了，weak 血太少，absent 叫了没上来，doubt 没敢换：每一处都记，提示一种只弹头一次；slow 打得太慢：一趟只说一次；who 自动挑了谁、为什么，roster 还没看过角色。"""
        if (again := key in self.hinted) and key == "slow":
            return
        self.hinted.add(key)
        self.record.say(text)
        self._log(f"打群落：{text}", not again)

    @beside_the_point
    def _card(self, key, text):
        self.task.info_set(key, text)

    @beside_the_point
    def progress(self):
        self.task.info_set("进度", self.loop.status())

    @beside_the_point
    def lap_done(self, rounds):
        self.record.say(f"转完 {rounds} 圈。{self.loop.lap_text()}。{self.loop.status()}")

    @beside_the_point
    def _told_him(self):
        """问到这一只了，就算说过了：他答完「抓到了」，标记还新着，不能又当成刚冒出来的再问一遍、多数一只。
        还说不出它在哪的，看眼前是不是正好只有一个新标记：是就先把真位置告诉流程，照那里封，再记成说过；有两个的分不清是哪只，都留着。"""
        if (mine := self.loop.run["special"]) is None:
            return
        if mine["place"] and not mine.get("guess"):
            self.said.append(tuple(mine["place"]))
            return
        now, here = self.marks.clock(), self._at()
        near = [(mark["x"], mark["z"]) for mark in self._new() if now - mark["last"] <= SEEN_S and here is not None and dist(here, (mark["x"], mark["z"])) <= SEEN_M]
        if len(near) == 1:
            self.loop.placed(near[0])
            self.said += near

    def ask(self, question):
        self._put_down()
        if self.order.anyway and question.key in ANYWAY and self.loop.reply(ANYWAY[question.key], question.key):
            self.record.say(f"{question.text}照单子上写的：{ANYWAY[question.key]}")
            return
        text = f"{question.text}（{' / '.join(question.options)}）"
        self.waiting = True
        self._told_him()
        self.record.say(f"等用户回答：{text}")
        self._card("等你回答", text)
        self._log(f"打群落：{text}", True)

    def save(self, doc):
        Store(STATE).save(doc)

    def close(self):
        self._put_down()
        self._card("等你回答", "")

    def cross(self):
        """人在另一张图：世界等级是各图各调的，得先过去再读。到了、路上看到了特殊奇波、用户叫停，都返回空串，由流程接着办。"""
        for _ in range(2):
            why = self._fly(self.plan.spots[0].where, f"先去{REGIONS[self.plan.region]}")
            if why in ("", PAUSED) or self.loop.held or self._near(self._new()) is not None:
                return ""
        return why

    # ---- 要花时间的事 ----

    def _run(self, name, **args):
        began, t = self.clock(), self.record.t()
        try:
            result = self._till_done(name, args)
        except ENOUGH as error:
            self.enough(error)
            result = Result(False, note=str(error))
        except work.Halted as halt:
            result = Result(False, note=str(halt))
        except TROUBLE as error:
            logger.warning("打群落的「%s」没做成", name, exc_info=True)
            result = Result(False, note=str(error) if any("一" <= ch <= "鿿" for ch in str(error)) else "中途出了点岔子")          # 识字库报的是英文，用户看不懂
        self.record.row(t=t, job=name, **{k: v for k, v in args.items() if v}, ok=result.ok, value=result.value, note=result.note,
                        seconds=round(self.clock() - began, 1))
        return result

    def _till_done(self, name, args):
        """做一件。自己的桌面上做到一半他切走了：等他回来，这一件从头做。调等级先读再调，从头做也不会多调。"""
        back = False                                # 上一回断在半路，说不准停在哪一页
        for left in reversed(range(1 + AGAIN)):
            try:
                if back and name not in ("read_tier", "set_tier"):          # 那两样自己会从手上这一页接着走
                    self._to_world()
                return getattr(self, "_" + name)(**args)
            except work.Away:
                self._front_again()
                if _paused(self.task) or self.loop.held and self.loop.phase != "clean":         # 收尾就是因为叫了停，那几件还要做完
                    return Result(False, note=PAUSED)
                back = True
        return Result(False, note=STOLEN)

    def _read_tier(self):
        return self._drive(tier.ReadTier)

    def _set_tier(self, **to):
        return self._drive(partial(tier.SetTier, to["tier"]))

    def _drive(self, job):
        """开大地图读档位、换档位。先把快手收起来、站住。"""
        from src.tasks.KiboRouteTask import KiboRouteTask
        self._put_down()
        self.task._hold_forward(False)
        outer = getattr(vars(self.task).get("_standing"), "key", "")
        outer = "" if outer == "busy" else outer    # 那是看门狗说上一步太久，不是在等的，不用还
        KiboRouteTask._stand(self.task, "tier")     # 十几秒，看门狗那条线会替它说话：说清楚在做这个
        try:
            done = work.drive(self.hands, job(self.plan.region, consent=True, standing=self._standing(), log=lambda row: self.record.row(**row)))
        finally:
            KiboRouteTask._stand(self.task, outer)
        return Result(done.ok, done.value, done.note or done.message)

    def _standing(self):
        """人是不是就站在要调等级的那张图上：现在认得出，或者两分钟内认出过、后来没认出在别的图上。都不是的，先站着等三秒。
        刚关掉大地图，小地图要几秒才认得出：以前只看那一眼，紧接着再开、图名又被首领的头像压住的，就什么都不敢动（20261225_194221 收尾，两回开着地图白等 8 秒）。"""
        for wait in (0., *(.5,) * 6):
            if wait:
                self.hands.sleep(wait)
            if self._at() is not None or self.last_on[0] == self.plan.region and self.clock() - self.last_on[1] <= LAST_ON_S:
                return True
        return False

    def _go(self, place, spot=""):
        """去一群旁边，或者一只特殊奇波旁边：飞过去、落下来、下坐骑、站稳，自己的奇波收好。已经站在旁边就不飞。"""
        if spot:
            self._pick()
        why = self._beside(place, spot)
        self._renew()                               # 飞的那一程自己等过他了，不再当成又切走一回
        why = why or ("" if self._kibo_in() else KIBO_OUT)
        if spot and not why:                        # 出发的时候骑着的，落了地再看：在空中打不开编队页
            self._pick()
        return Result(not why, "far" if self.apart and not why else None, why)

    def _pick(self):
        """单子写着自动的：站在地上时看一眼编队页，从队里三个人里挑一个，一整趟都用她。认不准就谁在场谁打，不瞎换。"""
        if not self.picks or not self._afoot():
            return
        facts = battle_data.load()
        owned = {one.id: one for one in roster.load(facts).characters} if facts else {}
        if not owned:
            self.picks = 0
            if facts:
                self._hint("roster", "谁上场打：还没看过你的角色，这一趟谁在场谁打。先看一遍角色和背包，软件就能挑最强的上。")
            return
        began, self.picks = self.clock(), self.picks - 1
        try:
            members, why = self._members()
        except work.Away:
            self.picks += 1                         # 看到一半他切走了，也不算看过
            raise
        except work.Halted:
            self.picks += _paused(self.task)        # 看到一半暂停的，不算看过
            raise
        finally:
            self.off_at += self.clock() - began     # 开着那一页的时候人没动、镜头没转：刚落地记的那几样照样作数
        slot, said = strongest(members, owned, facts) if members else (0, why)
        if members or not self.picks:
            self.picks, self.who = 0, slot
            self._hint("who", f"谁上场打：这一趟用 {said}。" if slot else f"谁上场打：{said}，挑不出来，这一趟谁在场谁打。")
        else:
            self.record.say(f"没认清队里是谁：{said}")

    def _members(self):
        """编队页上一到三号位各是谁：([(编号, 名字, 几级)], 没认清的缘故)。三个都认得、连着两眼一样才算。看完关掉那一页，关不掉的往外抛 Halted。
        开着那一页时被打了，关掉以后就是战斗画面：也算关掉了，认清的三个人照用。"""
        from src.kibo.growth import read
        if (know := read._local()).data is None:
            return (), "这台电脑上没有认名字用的资料"
        self._put_down()
        self.task._hold_forward(False)
        last, why, found = None, "", ()
        try:
            work.go(self.hands, "team")
            for _ in range(6):
                page = read.read_team(self.hands.picture(), self.hands.boxes, know)
                now, why = [one["hero"] and one["hero"]["id"] for one in page["members"]], "，".join(page["why"].values())
                if len(now) == 3 and now == last:
                    if all(now):                    # 读页面那边的编号是文字，名单里的是数字（20261225_164844：三个都在名单里，却说没有）
                        found = tuple((int(one["hero"]["id"]), one["hero"]["name"], one["hero"]["level"]) for one in page["members"])
                    self.picks = 0                  # 看清了，再看也一样：主角改过名字，认不出来
                    break
                last = now
                self.hands.sleep(.3)
        except (*ENOUGH, work.Away):
            raise
        except Exception as error:                  # 只是挑个人，看不成就照旧打
            logger.info("编队页没看成", exc_info=True)
            why = str(error).rstrip("。") if isinstance(error, work.Halted) else ""
        shut = lambda: work.go(self.hands, (*WORLD, "battle", "boss_battle"))
        try:
            shut()
        except (*ENOUGH, work.Away):
            raise
        except work.Halted as halt:                 # 关是关了，那一眼正好没认出来：再看一回。以前认清的三个人就这么丢了（20261225_155555）
            logger.info("编队页关了一回没认出来：%s", halt)
            self.hands.sleep(1.)
            shut()
        return found, why or "编队页没看清"

    def _beside(self, place, spot):
        """到了旁边返回空串，没到返回为什么。旁边没有平地、只能停在远处的，记在 apart。"""
        self._put_down()
        self.apart = False
        group = next((s for s in self.plan.spots if s.key == spot), None)
        stands = self._stands(group) if group else ((*place[:2], None),)
        here = self._here()
        if here is not None and (self._strolls(here, stands) if group else min(dist(here, at[:2]) for at in stands) <= CLOSE_M):
            return ""
        if group is None:
            place, _ = hunt_plan.landing(self.data, stands, shut=self.land.shut, others=self.land.crowd)
            if place is None and self.order.special != "capture":        # 只是停在旁边叫人来，不用走到它跟前：远一点也比把人丢在几百米外强。自己抓的要走过去，照旧交给用户
                place, _ = hunt_plan.landing(self.data, stands, shut=self.land.shut, others=self.land.crowd, far=WIDE_M, walk=False)
                self.apart = place is not None and dist(place, stands[0][:2]) > hunt_plan.LAND_FAR_M
            if place is None:
                return "它旁边没有能落脚的平地，请你自己过去"
        self.sentry = self.senses.watch(self.told, keep=False)
        why = self._fly(place, "第 {}/{} 处「{}」".format(*self.loop.at, group.name) if group else "特殊奇波旁边")
        return why or self._land(place, stands)

    def _strolls(self, here, stands):
        """走过去就行，不用飞：飞一程光起落就要十五秒，四十米走过去不到十秒。隔着坎、隔着水走不过去的，照样飞到落点；
        三十米以外的，路要有一人宽，十二米内不能有单子外的奇波，免得卡住、半路惹上。"""
        gap = min(dist(here, at[:2]) for at in stands)
        way = hunt_plan.posts(self.data, here, stands, shut=self.land.shut, edge=False) if gap <= STROLL_M else ()          # 只走得到它附近的不算：照样飞到落点
        if not way or gap <= BESIDE_M:
            return bool(way)
        there, far = way[0], dist(here, way[0])
        along = lambda at: max(0., min(1., sum((a - b) * (c - b) for a, b, c in zip(at, here, there)) / far ** 2))
        ux, uz = ((c - b) / far for b, c in zip(here, there))
        lane = [(here[0] + ux * m - uz * side, here[1] + uz * m + ux * side) for m in range(2, max(3, int(far) - 4)) for side in (-.7, .7)]          # 人有这么宽
        return hunt_plan._clear(self.data, lane) and all(
            dist(at, [b + (c - b) * along(at) for b, c in zip(here, there)]) >= hunt_plan.LAND_NEAR_M for at in (other[:2] for other in self.land.others))

    def _retreat(self):
        if self.state().mounted is True and not self._afoot() and self.wings().riding() is not False:       # 定位会慢几秒，提示写着没骑就照跑
            return Result(True)                     # 骑着就没有人在追
        self.task._recall_kibo()                    # 收不回来也照样跑开
        if self.quick is None and (why := self._take_up()):
            return Result(False, HANDS, why)
        gone, seen = self.fight.retreat(), self.fight.lookout.sure
        if gone:
            return Result(True, seen=seen)
        if why := self.quick.stopped():             # 跑到一半手被收走了：付费的字、游戏不在最前面。不是跑不开
            self._not_away()
            return Result(False, HANDS, why, seen)
        return Result(False, self.fight.pinned, seen=seen)

    def _escape(self, place):
        """跑不开，或者说不准甩开没有：先传送，再飞到那里上空，骑着停住。打着的时候大地图照样打得开、传得走（12-19 实机，首领战里两回）。
        传走了、没飞到的也算走成了。"""
        self._put_down()
        self.task._hold_forward(False)
        before, self.task._backfill_relocate = self._at(), True
        why = self._fly(place, "先离开这里")
        here = self._at()
        away = not why or self.state().mounted is True and not self._afoot() and self.wings().riding() is not False or before and here and dist(before, here) > LEASH_M
        return Result(bool(away), note=why)

    def _locate(self):
        """大地图上不标远处的特殊奇波（special-kibo.md），所以拿定位线程今天标过的，去掉已经告诉过流程的。"""
        new = [mark for mark in self._today() if not self._heard(mark)]
        return Result(True, [(mark["x"], mark["z"]) for mark in new])

    def _throw(self, kind, place):
        """把眼前这一只从认准抓到底，退回大世界才回来。value 是 capture_hands.Outcome 的每一样，由流程自己看。"""
        from src.kibo import kicked
        from src.tasks import capture_hands
        try:
            end = capture_hands.for_hunt(self, self.purse, kind, place)
        except (*ENOUGH, work.Away):                # 号被退出来了也是 Halted：整趟停下，不问他。拿起快手以前切走的：一个键都没按过，等他回来重来
            raise
        except work.Halted as halt:                 # 拿不起快手之类：一个键都没按过
            return Result(False, "untouched", str(halt))
        end, away, gone = self._home_again(end)
        if _paused(self.task):                      # 界面上的「暂停」停的是任务，流程还不知道：替它记上，继续以后接着抓这一只
            self.loop.pause()
        if end.how in ("caught", "gone"):
            self._tell_mark(place, end.how, end.why or "软件用星结卡抓过它。")
        over = gone or not self.task.enabled or kicked.held() is not None
        slim, kept = any(words in end.why for words in (capture_plan.NOT_WORTH, capture_plan.TOO_STRONG)), self._kept_one(end)          # 换一档再抓也许行的：把握太小、等级太高；高的这一档用完了，还留着一张
        why = f"{end.why[:end.why.index(capture_plan.ALL_USED)]}这一档用掉的卡到数了，留了一张到低的那一档用。" if kept else end.why
        return Result(True, {**asdict(end), "why": why, "over": over, **({"away": True} if away else {}), "poor": end.how == "left" and not end.unsure and (slim or kept)}, why)          # 点了停止的、号被退出来的，也先把账交回去：用掉几张、抓到没有都在里面。下一眼就整趟停下

    def _home_again(self, end):
        """抓到一半他切走了：等他回来，自己退出星结界面。用掉几张都在 end 里，这里出什么事都要还回去，账不能丢。
        返回 (end, 是不是瞄着的时候切走的, 等到一半整趟停了)。退不出来的照旧请他弄；有卡说不清的不碰；停在新奇波的介绍页上的也不碰，那里点空白，页面要是刚好关了就是投卡。"""
        strayed = getattr(self.hands, "strayed", lambda: False)()
        if end.unsure or end.page or not (strayed or work.AWAY in end.why):
            return end, False, False
        for _ in range(1 + AGAIN):
            try:
                self._front_again()
                self._to_world()
                return replace(end, back=True, stuck=""), end.how == "left", False
            except ENOUGH:                          # 满 3 分钟没回来、点了停止：下一眼整趟停下，先把账交回去
                return end, False, True
            except work.Away:
                continue
            except (work.Halted, *TROUBLE):         # 又按了暂停，或者走不回去
                break
        return end, False, False

    def _lend(self, purse):
        """卡包每投一张都现问一遍设置：换成先过 _card_rules。"""
        if purse is not None:
            self.plain, purse.rules = purse.rules, self._card_rules
        return purse

    def _card_rules(self):
        """用卡的设置。先调高了、还能调回来的那一档，门槛抬到 HIGH_LEAST，这一只最多用几张也少算一张，留给低的那一档（本来就只许一张的照用）。只会更紧，不会多投。"""
        rules = self.plain()
        if not self.sparing or self.loop is None or not self.loop.eases:
            return rules
        each = min(self.purse.offer.each, rules.each)
        return replace(rules, least=max(rules.least, HIGH_LEAST), each=each - (each > 1))

    def _kept_one(self, end):
        """高的这一档说张数用完了，照用户的设置却还能再用：就是留着的那一张。"""
        if capture_plan.ALL_USED not in end.why or not self.loop.eases:
            return False
        self.sparing = False
        try:
            return self.purse.left(self.loop.run["special"].get("target") or "", whole=True)[0] > 0
        finally:
            self.sparing = True

    def over(self, target, place):
        """用户自己把它抓到了：用卡的账上，同一处以后再出来的从头数；它那条标记也写明。没用过卡的 target 空着，不知道在哪的 place 是空的。"""
        self._tell_mark(place, "caught")
        if self.purse is not None and target:
            self.purse.over(target)

    def _tell_mark(self, place, how, text=""):
        """世界米 place 那里的一只怎么样了，写在它的标记上，「发现」里就看得到。text 空着是用户说的。15 米和 capture_hands.for_hunt 认同一只的一样。"""
        try:
            far, id = min(((dist((mark["x"], mark["z"]), place), mark["id"]) for mark in self._today()), default=(math.inf, "")) if place else (math.inf, "")
            if far <= 15.:
                self.marks.note_catch(id, how, text) if text else self.marks.say(id, how)
        except TROUBLE:                             # 存档一时写不进去，账和流程照走
            logger.warning("这一只怎么样了，没记到标记上", exc_info=True)

    def weigh(self, high):
        """调到第 high 档再抓，把握还够不够，加上两边的好处坏处一句话。缺资料就当不够，也没有话。"""
        from src.kibo.channel import knowledge
        try:
            spot = min(self.plan.spots, key=lambda spot: dist(spot.where, self.loop.run["special"]["place"]))        # 它是在哪一群旁边冒出来的
            code = next((code for code, _ in spot.members if code in self.order.kinds), "")
            only, vague = self.purse.named(code, catch_skips.could_be(self.loop.run["special"].get("kind"))) if self.purse is not None else ("", "")
            if vague:                               # 该用他指定的哪种卡还说不准，算不出把握
                return False, ""
            tiers = (knowledge.world_tier(self.plan.region, 0, spot.site).get("data") or {}).get("tiers") or ()
            return capture_plan.weigh(capture_plan.load(), code, tiers, self.plan.region, capture_plan.rules(self.task.config), self.loop.tier, high, only=only)
        except Exception:                           # 只是一句好处坏处，算不出来就不调高
            logger.warning("算不出调高以后好不好抓", exc_info=True)
            return False, ""

    def _reconnect(self):
        """游戏没了、掉线了：跑图自己有一套重开的办法，次数也由它管。"""
        if vars(self.task).get("_child") is None:       # 替他重新进游戏的那条路全靠后台桌面里的助手
            raise LaunchPaused("游戏掉线了。请重新进到大世界，再点开始。")
        self.last_on = "", -math.inf
        if not self.task._recover_game("这一处"):
            self.task._restore_game()
        return Result(True)

    def _to_world(self):
        work.go(self.hands, (*WORLD, "battle", "boss_battle"))      # 走不到会抛 Halted，写着请用户做什么。还在打也算回来了
        return Result(True)

    _revive = _dismiss = _home = _to_world

    # ---- 飞和落 ----

    def _fly(self, place, label):
        """飞到落点上空。没飞到返回为什么。"""
        task, wings = self.task, self.wings()
        if self.state().mounted is not False and wings.riding() is False:       # 人在地上，定位那边却说骑着：等它改口，不然不召坐骑、不记脚下，在地上按着空格乱跑（12-23 实机，14 秒）
            for _ in range(round(LATE_S / SETTLE_S)):
                wings.sleep(SETTLE_S)
                if self.state().mounted is False:
                    break
        self._ground_here()
        vars(task).pop("_backfill_blocked", None)   # 补飞受阻过的地方那一套不再去。这里同一处要来很多回，每回都重新试
        t, since = self.record.t(), self.clock() - self.blow_at
        task._face_first = (at := self._here()) is None or hunt_plan.flat(self.data, at)       # 打的时候、传送以后，镜头和身子都不在一个方向。坐骑一出来朝的是身子那边，小地图箭头也是，起飞前照它转向会兜个大弯（12-23 实机，最多白飞四十多米）：召之前先对齐
        way, direct = self._way(place)
        direct = direct and not vars(task).get("_backfill_relocate")          # 说死了先传送的，从这里起飞要升多高就不算数了
        if direct:
            first = way[0] if isinstance(way, list) else way
            goal = self.data.world(first.x, first.y)                    # 中间有拐弯的，先往拐弯那里去
            stuck = task._face_first and at is not None and any(dist(at, spot) <= NO_RIDE_M for spot in self.no_ride or ())    # 上回在这里没召出来
            if not (stuck and self._step_aside(goal, face=True)):
                self._spring(goal)
            if task._face_first and self.no_ride is not None:         # 召的时候身子会先转到镜头那边，才知道往哪边挪；站在崖边的不挪
                task._step_aside = partial(self._step_aside, goal)
        self.off_at = -math.inf                     # 这就骑上去了，不能再当站着
        with self._watching() as cut:
            try:
                ok, why = self.fly(self.plan.region, way, label, direct)
            except LaunchPaused as hold:
                if "饱腹" not in str(hold) and "召唤坐骑都没成功" not in str(hold):
                    raise
                self.loop.call_off(f"{hold}，请先喂一下坐骑" if "饱腹" in str(hold) else str(hold).rstrip("。"))        # 手还能用：好好收尾，把档位调回去
                ok, why = False, str(hold)
            except BackfillEnd as end:
                if "风险" in str(end) or "付费" in str(end) and not self._outdoors():
                    raise                           # 真的不能再动手了
                if "付费" in str(end):               # 再飞也是一样，别一处处白试
                    self.loop.call_off("左边追踪的任务或者聊天里有「购买」「星石」这类字，起飞前的检查当成了付费画面，飞不了。请先换一个追踪的任务")
                # 跑图设置里选了「记录并停止」的，看到特殊奇波会喊停；连着传送失败、有一眼认不出字，也喊停。这里都只当这一程没飞成
                ok, why = False, str(end).split("，")[0]
                cut += ["路上看到了特殊奇波"] if self._near(self._new()) is not None else []
                task._run_summary.cancelled, task._transfer_failures = None, 0     # 记号留着的话，以后松开前进时就不会取消自动往前跑
            finally:
                for name in ("_face_first", "_summon_to", "_step_aside"):         # 这一程没召坐骑的，别留给下一次
                    vars(task).pop(name, None)
        self.record.row(t=t, left_after=round(since, 1) if since < 3600. else None, ok=ok, note="" if ok else why)      # 打完多快就能召坐骑，要靠这些记录定
        if cut:
            task._backfill_relocate = cut[0] == PAUSED      # 自己掉头的不是卡住了。暂停的先传送：停着的时候用户可能自己飞走了
        return "" if ok else cut[0] if cut else why

    def _ground_here(self):
        """站在地上，不管刚才走了多远：高度从脚下的地面算起。"""
        here = self.state()
        if here.located and self._afoot():
            on_foot = SimpleNamespace(region=here.region, located=True, x=here.x, y=here.y, mounted=False)      # 刚下来的时候定位那边还说骑着
            self.task._mark_teleport_ground(on_foot, scan=False)

    def _step_aside(self, goal, face=False):
        """召不出坐骑（贴着树、石头）：挪开几步，好再召一回（KiboRouteTask._beside）。真挪开了返回真，要飞去 goal 的那一下空格也重新算好。
        先往落地时站过的那边挪。只走得过去、平、头顶和四周两米没有东西的才去，最多试两个方向。不挥刀。
        face：还没召过，身子朝哪边说不准，先点一下前进对齐；召过的不用，召之前刚点过。"""
        wings, here, tries = self.wings(), self._here(), 0
        if here is None or wings.riding():
            return False
        if face:
            wings.forward(.1)
            wings.sleep(CALM_S)
        else:
            self.no_ride.append(here)
        back = None if self.stood is None or dist(self.stood, here) < 1. else bearing(*self.data.pixel(*here), *self.data.pixel(*self.stood[:2]))
        ways = sorted(range(0, 360, 45), key=lambda way: 0. if back is None else abs(angle_diff(way, back)))
        for far, way in ((far, way) for far in (ASIDE_M, ASIDE_M - 1.) for way in ways):
            there = here[0] + far * math.sin(math.radians(way)), here[1] + far * math.cos(math.radians(way))
            if not (hunt_plan._walkable(self.data, here, there, self.land.shut) and hunt_plan.flat(self.data, there) and hunt_plan._open(self.data, there, ())):
                continue
            if tries == 2 or (heading := self.state().heading) is None:
                break
            tries += 1
            wings.turn(angle_diff(way, heading))
            wings.sleep(TURN_S)
            wings.forward(ASIDE_S * far / ASIDE_M)
            wings.sleep(CALM_S)
            if (now := self._here()) is not None and dist(now, here) >= MOVED_M:
                self.record.row(aside=[round(b - a, 1) for a, b in zip(here, now)], tries=tries)
                self._ground_here()
                self._spring(goal)
                return True
        self.record.row(aside=None, tries=tries)
        return False

    def _spring(self, place):
        """站在地上，要直接飞过去：算好召坐骑这一下空格要按多久。坐骑出来以后接着按就一直升，不用松开、放平、再起飞一次。
        头顶有东西的、还没认出是哪一类坐骑的，照老办法来。"""
        here, ground, rates = self._here(), self.land.ground, vars(self.task).get("_flight_rates")
        low = ground and here and ground.data.surface.at(*here)
        if low is None or not getattr(rates, "sure", False) or ground._ledges(*here, low + TALL_M):
            return
        self.task._summon_to = min(HIGH_M, hunt_plan.rise(ground, here, place) + SPARE_M)

    def _outdoors(self):
        """人就在大世界里，没有开着付费画面。起飞前的检查只看整屏有没有那些字，分不出是任务栏里的。"""
        frame = self.task._new_frame(.6)
        return frame is not None and self.senses.scene(self.hands, frame) == "world"

    def _way(self, place):
        """(飞的那边要的航点, 是不是从这里直接飞)。"""
        return Waypoint(*self.data.pixel(*place), mount=True), self._direct(place)

    def _direct(self, place):
        """从这里直接飞，还是先传送：哪样快选哪样。认不出位置、看不出骑没骑的先传送，落地以后重新定高度。"""
        here, pace = self._at(), self.plan.pace
        if here is None or self.state().mounted is None and not self._afoot():
            return False
        port = min(self.land.ports or [(p.x, p.z) for p in self.data.places], key=lambda at: dist(place, at), default=None)
        far = lambda a: dist(a, place) / pace.fly_mps + (hunt_plan.climb(self.land.ground, a, place) if self.land.ground else 0.)         # 四面高树的地方，直着飞也要先升八十米再降下来
        return port is None or far(here) <= pace.station_s + far(port)

    @contextmanager
    def _watching(self):
        """飞着的时候流程停在原地，导航每一拍替它看两样：用户叫停没有、有没有新冒出来的特殊奇波。有就打断这一程。"""
        base, cut = self.nav.observe, []

        def observe(*args, **kwargs):
            self.task._stall.beat()
            found = self._near([mark for mark in self._new() if not self._heard(mark, self.passed)])
            why = PAUSED if _paused(self.task) else "你按了停止" if self.loop.held else "路上看到了特殊奇波" if found is not None else ""
            if why := why or ("正在收尾" if self.loop.phase == "clean" else ""):         # 收尾只为离开原地：传走了、骑上去就停，不往下一处飞，那边又会出奇波
                self.passed += [found] if found is not None else []
                cut[:] = [why]
                raise RuntimeError(why)
            return base(*args, **kwargs)
        self.nav.observe = observe
        try:
            yield cut
        finally:
            self.nav.observe = base

    def _wings(self):
        from src.tasks.KiboRouteTask import _EggHands
        return _EggHands(self.task, self.nav, self.state, self.plan.region)

    def _land(self, place, stands=()):
        """停到落点上空，降到离地两三米，下坐骑，站稳。没落成返回为什么。stands 是这几只站在哪：旁边别的地方也能落的话就地落。
        镜头不在这里转：一下坐骑，它就甩回身子背后，这时候转的多半没转成（12-23 实机，16 回里 9 回）。开打的头一步再转（`play.Play._toward`）。"""
        task, wings = self.task, self.wings()
        task._in_navigation, task._exact_region = True, self.plan.region
        try:
            if not (landed := self._over(wings, place, stands)):
                self._lower(wings, landed is None)
            wings.dismount(self._go_on)
        except work.Halted as halt:
            task._backfill_relocate = True          # 还骑着，停在半路：下一程先传送走
            return str(halt)
        finally:
            task._in_navigation, task._exact_region = False, None
        if wings.mounted() is not False:            # 看眼前的按键提示。定位那边报的骑没骑会慢好几秒，已经下来了也当没下来，又去传送、召唤
            task._backfill_relocate = True
            wings.still("hunt_下不了坐骑")
            return "下不了坐骑"
        self.off_at, before = self.clock(), None
        for _ in range(2 * LOST):                   # 从两三米高落下去，再等定位跟上
            wings.sleep(SETTLE_S)
            here = self._here()
            if here is not None and before is not None and dist(here, before) <= .7:         # 定位一跳就是两个像素，半米多
                break
            before = here
        self.stood, self.aim = here, None
        return ""

    def _go_on(self):
        """落地的每一步之间问一次：用户按了暂停、停止就别再动。按着降的时候暂停，坐骑会停在半空，看起来像碰到了地。"""
        if _paused(self.task) or self.loop.held:
            raise work.Halted(PAUSED if _paused(self.task) else "你按了停止")

    def _over(self, wings, place, stands=()):
        """照定位挪到落点上空，再一口气降到两三米高。前面有东西挡着就升高一点再过去。
        停下来的地方离落点不远、又一样落得了脚，就地落，不再一步步挪过去：挪一步要一两秒。
        悬着的时候转镜头去对准它们是白转：坐骑的身子不跟着转，一下坐骑，镜头就甩回身子背后（12-23 录像，十四回里八回朝反了走）。
        踩到地了返回真；说碰到了东西、提示却写着还在天上的返回 None；别的返回假。"""
        wings.sleep(CALM_S)                         # 刚飞到，还在往前滑
        base = self.data.surface.at(*place)
        way = Approach(self.data.pixel(*place), base + HOVER_M, self.data.scale, wings.seconds, REACH_M)
        yaw, last, lost, climbs, bumped = wings.yaw(), None, 0, 0, False
        wings.gave_up()                             # 路上留下的不算
        for _ in range(STEPS):
            self._go_on()
            self.aim = yaw
            if (at := wings.where()) is None:
                lost += 1
                if lost >= LOST:
                    raise work.Halted("认不出自己在哪，没有落下去")
                wings.sleep(CALM_S)
                continue
            lost = 0
            if last is not None:
                went = dist(last[0], at) * self.data.scale
                if went >= 2.5:
                    yaw = bearing(*last[0], *at)    # 走出去的方向就是镜头的方向，比小地图箭头准
                elif last[1] >= 2.5 and went < .3 * last[1]:
                    climbs += 1
                    if climbs > CLIMBS:
                        raise work.Halted("落点前面有东西挡着，过不去")
                    wings.lift(1, wings.seconds(1, CLIMB_M))
                last = None
            here = self.data.world(*at)
            if stands and way.gap(*at) > REACH_M and dist(here, place) <= NEAR_M and self._fits(here, stands):
                place, base = here, self.data.surface.at(*here)
                way = Approach(at, base + HOVER_M, self.data.scale, wings.seconds, REACH_M)
            what, much = ("forward", .45) if yaw is None and way.gap(*at) > REACH_M else way.step(*at, yaw or 0., wings.height())
            wings.note(hunt_step=what, hunt_much=round(much, 2), hunt_at=list(at), hunt_high=(z := wings.height()) and round(z - base, 1))
            if what in ("there", "lost"):
                return None if bumped else False
            if what == "turn":
                wings.turn(much)
                yaw = (yaw + much) % 360
                wings.sleep(TURN_S)
                continue
            elif what == "forward":
                last = at, min(way.gap(*at), 12.)
                wings.forward(min(much, 1.6))       # 按满两三秒，游戏会自己一直往前跑
            else:
                z, sure = wings.height(), (self.nav._exact_book().sigma or 0.) <= UNSURE_M
                if what == "down" and sure and z is not None:       # 不在五米那里停一下再降：到了上空，前后不再挪了。照脚下的地算，和落点那里能差三米
                    foot = self.nav.exact_source(self.plan.region).footing(*at, below=z + 1.)
                    much = wings.seconds(-1, max(1., z - (base if foot is None else foot[0]) - OFF_M))
                hit = wings.lift(1 if what == "up" else -1, much)
                if what == "down":
                    if (on := wings.touched()):             # 高度认错一层的，照推算还差十几米，人早就踩在地上了
                        return True
                    bumped = bool(hit) and on is False
                if wings.gave_up():                     # 导航说了「人卡住了，换地方」。飞的时候主循环会听，这里不听的话，每两秒再试一次，走完步数才停
                    raise work.Halted("按了升降键，人没动，没有落下去")
            wings.sleep(CALM_S)
        raise work.Halted("绕来绕去，没停到落点上空")

    def _fits(self, here, stands):
        """就在这里落行不行：和挑落点时一样的规矩，脚下还要更平一点（定位会差一两米）。"""
        spot, rough = hunt_plan.landing(self.data, stands, shut=self.land.shut, others=self.land.crowd, here=here, near=self.ring[0], far=self.ring[1])
        return spot is not None and rough <= hunt_plan.FLAT_M + .5

    def _lower(self, wings, bumped=False):
        """降到离地两三米：骑着压到底，坐骑会被地上的东西顶到一旁。高度没把握的，才一口气按到一定碰得到地。
        说碰到了东西、右边却写着还在天上的，头一回不信（12-23 实机：离地五米就按了 T），连高度账也不信，再往下按一次；
        挂在下面的坐骑踩到地也这么写：连着两回说碰到了，或者连着两回按下去人都没动，就信。
        踩在坡上的，再按就顺着坡往下滑，看着一直在动：不信以后又往下按了二十米，也一定到底了（12-23 实机：滑了半分钟，这一处白飞）。"""
        ground, doubt, stuck, sunk = self.nav.exact_source(self.plan.region), bumped, 0, 0.         # doubt：误报过一次，这一回算出来的高度就都不信了
        for _ in range(2 * LOST):
            self._go_on()
            at, z = wings.where(), wings.height()
            if z is None:
                raise work.Halted("不知道离地多高，不敢下坐骑")
            foot = None if at is None else ground.footing(*at, below=z + 1.)
            if foot is not None:                    # 有一两眼认不出位置是常事，再看一眼
                high, sigma = z - foot[0], self.nav._exact_book().sigma or 0.
                if sigma > UNSURE_M:                # 短短按一下看不出碰没碰到地，要一次按够：往多里算，到了地面多按几秒也没事
                    wings.lift(-1, min(14., wings.seconds(-1, max(0., high) + 3. * sigma + 4.) + .8))
                    return
                if high <= OFF_M + .8 and not doubt:
                    return
                hit = wings.lift(-1, wings.seconds(-1, max(12. if doubt else 1., high - OFF_M)))
                on, stuck, sunk = wings.touched(), stuck + 1 if wings.idle() else 0, sunk + doubt * wings.sank()
                if on or hit and (on is None or bumped) or doubt and stuck > 1 or sunk >= SUNK_M and high <= OFF_M + .8:
                    return                          # 碰到地了
                bumped, doubt = bool(hit), doubt or bool(hit)
            wings.sleep(CALM_S)
        raise work.Halted("一直没降到地面，没有下坐骑")

    # ---- 位置和标记 ----

    def _at(self):
        """人在哪（世界米），认不出是 None。"""
        fix = self.state()
        if fix.located:
            self.last_on = fix.region, self.clock()
        return self.data.world(fix.x, fix.y) if fix.located and fix.region == self.plan.region else None

    def _here(self):
        """站在地上时人在哪；骑着、认不出都是 None。"""
        return self._at() if self._afoot() else None

    def _afoot(self):
        """站在地上。刚下坐骑那几秒，定位那边还说骑着、说不准，按已经下来算。"""
        return self.state().mounted is False or self.clock() - self.off_at < LATE_S

    def _today(self):
        """今天看准过的特殊奇波：标记里的 id、最近看到的时刻、最近在近处看准的时刻，加上世界坐标 x、z。"""
        from src.kibo.snap import where
        out = []
        for mark in self.marks.marks(self.plan.region):
            x, z = self.data.world(*where(mark["x"], mark["y"], mark.get("snap")))
            out.append(dict(id=mark["id"], x=x, z=z, last=mark["last"], near=mark.get("near_at", -math.inf)))
        return out

    def _heard(self, mark, told=None):
        return any(dist((mark["x"], mark["z"]), at) <= SAME_M for at in (self.said if told is None else told))

    def _new(self):
        """开刷以后才标出来、还没告诉过流程的。"""
        return [mark for mark in self._today() if mark["id"] not in self.known and not self._heard(mark)]

    def _near(self, marks):
        """这些标记里，刚看准过、就在眼前的那只站在哪；没有是 None。飞着的时候每一拍都问，没有标记就不去问自己在哪。"""
        now = self.marks.clock()
        at = [(mark["x"], mark["z"]) for mark in marks if now - mark["last"] <= SEEN_S]
        here = self._at() if at else None
        nearest = min(at, key=lambda place: dist(here, place)) if here is not None else None
        return nearest if nearest is not None and dist(here, nearest) <= SEEN_M else None

    def _count(self):
        """数一遍今天的标记，一秒最多一次：别处有几只新的（edge），眼前是不是有一只新的（fresh）。读不出来时 edge 是 None。"""
        if self.clock() - self.edge_at < 1.:
            return
        self.edge_at = self.clock()
        try:
            new, here = self._new(), self._at()
            self.fresh = self._near(new)
            self.edge = sum(here is None or dist(here, (mark["x"], mark["z"])) > SEEN_M for mark in new)
        except ENOUGH:
            raise
        except Exception:                           # 说不准有没有新的，都填看不清：那就不打
            logger.warning("今天的标记读不出来", exc_info=True)
            self.edge = self.fresh = None

    @beside_the_point
    def _note_special(self):
        """看准了一只：记进记录簿。记不进去也不耽误停手、叫人。"""
        self.task._check_kibo(self.state(), SimpleNamespace(name="反复打一种奇波"))

    @beside_the_point
    def _which(self, fresh):
        """看到的是哪一只：(在哪, 是不是今天开刷以前就标过的)。标记读不出来也还是看到了，只是说不出在哪。"""
        marks = self._today()
        place = fresh or self._near(marks)
        return place, any(mark["id"] in self.known and (mark["x"], mark["z"]) == place for mark in marks)

    # ---- 平常的一眼 ----

    def _glance(self):
        """飞着、站着等、收尾时看的一眼。返回 (Look, 画面)。像是看到了特殊奇波，就接着看满一秒：这会儿隔一两秒才看一眼，等下一眼太慢。"""
        until = self.clock() + play.Lookout.STAY + .3
        while True:
            frame, t = self.task._new_frame(.6), self.clock() - .05
            if frame is None:                       # 没有新画面，不知道有没有变
                gone = t - self.got_at > 10. and self.task._game_lost() is not None
                return self._blur("lost" if gone else "world"), None
            self.got_at = t
            self.sentry.far(frame, t)
            says = self.sentry.glance(frame, t)
            if says != play.MAYBE or self.clock() > until:
                break
        mounted = self.senses.mounted(frame)
        scene = self.senses.scene(self.hands, frame) if mounted is None else "world"
        look = dict(fighting=False, hp=None, targets=None)
        if mounted is not True and scene == "world":
            reading, foes = self._read(frame, t)
            look = dict(fighting=reading.in_battle, hp=self._health(reading), targets=len(foes) or None if foes is not None else None)
            if self.loop.phase == "rest" and any(self.names(self.eyes.label(frame, tag, self.hands.read)[1]) > 0 for tag in self.eyes.tags(frame) or ()):
                look["targets"] = look["targets"] or 1          # 没招惹过的没有血条：提前重生了，只看得到名牌
        return self._told_of(self.sentry, says, t, scene=scene, **look), frame

    def _blur(self, scene="world", why=""):
        """这一眼什么都没看清。"""
        return Look(self.got_at + self.zero, UNSURE, UNSURE, UNSURE, None, scene=scene, fighting=None, hp=None, targets=None, why=why)

    def _told_of(self, watch, says, t, **more):
        """放哨的话加上今天的标记 → Look。三样信号里，屏幕边的引导和头顶的标记在画面上是同一种，一起认，所以填一样的。
        定位线程自己也在认，它标出一只新的，就算这边还没看到，也是有。"""
        self._count()
        place, old, fresh = None, False, self.fresh if self.fresh is not None and not self._heard(dict(zip("xz", self.fresh))) else None
        if says == play.FOUND or fresh is not None:
            icon = far = SOME
            place, old = self._which(fresh) or (fresh, False)
        elif says != play.NONE:
            icon = far = UNSURE
        else:
            icon, far = "", "" if t - watch.far_at <= FAR_S else UNSURE
        return Look(t + self.zero, icon, far, far, edge=self.edge, place=place, old=old, **more)

    def _read(self, frame, t):
        """不借打的那一套读数：它要拿前后两帧对照，同一帧喂两遍会把一次看错当成两次。"""
        reading = self.eyes.read(frame, t, fast=False)
        foes = self.eyes.hud.foes
        return reading, None if foes is None else [foe for foe in foes if foe.kind != "首领"]

    @staticmethod
    def _health(reading):
        """正在打的那个人还剩多少血。不换人打，别人的血不影响。"""
        hp = reading.hp[reading.active - 1] if reading.active and len(reading.hp) >= reading.active else None
        return None if hp is None else hp / 100

    # ---- 要打的时候那一眼 ----

    def _kibo_in(self):
        """自己的奇波收好了没有。它在外面会自己接着打，手停了它停不下来，所以开打之前要亲眼看到「召出奇波」才算，看不清不算。
        别的提示都认得出、就是没有这一行，连着三眼都是，那是没带奇波。"""
        without = 0
        for _ in range(3):
            self.task._recall_kibo()
            hint = self.task._hint_text()
            if "召出" in hint:
                return True
            without += "唤回" not in hint and sum(word in hint for word in ("星结奇波", "动作表情", "轮盘")) >= 2
            self.hands.sleep(.5)
        return without == 3

    def _take_up(self):
        """拿起快手，准备打眼前这一群。拿不起来返回为什么。一群一个：上一群看到过什么、数到几只，不带到下一群。
        名牌十几米内才看得到，落点又在十二米外，所以先走到站位跟前再找；散得开的，几个站位都去看一圈。"""
        if why := self._grab():
            return why
        spot = self.loop.spot
        self.number, self.name, self.room = self.number + 1, spot.name, self.loop._room()
        if self.aim is None and self.clock() - self.off_at < AIM_S:          # 刚落地，镜头还在身子背后，和小地图箭头一个方向。箭头认不出就空着，照走出去的方向算
            self.aim, self.aim_at = self.state().heading, self.clock()
        posts = hunt_plan.posts(self.data, self._here() or spot.where, self._stands(spot), shut=self.land.shut)       # 刚落地，定位可能还没跟上
        # 主人 2026-12-23：只有特殊的不许打，打到别的普通的没关系。单子外的不专门去打，也不算在只数里；单子外的精英不碰
        count = math.ceil(self.plan.wanted(spot) - .01)
        ours = {SPECIES[code][0] for code in _codes(spot) if code in SPECIES} & self.names.wanted & set(self.badges)
        self._square_up(minutes=30., aloof=True, grand=True,
                        count=count, exact=len(spot.stands) == count,          # 刷新点有几个就是几只，不会多出来
                        goals=[partial(self._ahead, post, sure=True) for post in posts], clear=self._clear, post=self._post,
                        homes=[partial(self._ahead, at[:2]) for at in self._stands(spot)],
                        badges=[self.badges[name] for name in ours] or None, arms=None if self.who else self.arms, who=self.who, tell=self._hint)
        return ""

    def _grab(self):
        """拿起快手，拿不起来返回为什么。"""
        try:
            quick = self.hands.quick()
            quick.__enter__()
        except work.Away:
            raise
        except work.Halted as halt:
            return str(halt)
        self.quick = quick
        return ""

    def _square_up(self, **more):
        """快手已经在手上，摆好这一场。哪种场合都一样的几样在这里：只普攻、不挑种类、放哨、记录写进这一趟的文件夹。"""
        team, policy = play.careful()
        self.trail, self.lied = (), None
        self.fight = play.Play(self.quick, team, policy, level=self.level, lookout=self.senses.watch(self.told), reader=self.senses.reader(),
                               diary=_Page(self.record, self.record.t(), self.number), names=self.anyone, alone=True,
                               tall={SPECIES[code][0]: metres for code, metres in self.tall.items() if code in SPECIES}, **more)
        self.ui_at = self.clock()

    @staticmethod
    def _stands(spot):
        return spot.stands or ((spot.x, spot.z, None),)

    def _ahead(self, post, sure=False):
        """离那个站位还有几米、要往右转多少度（不知道朝哪边的是 None；sure：要照它转镜头，说不准的也是 None）。认不出自己在哪整个是 None。位置只用 here：定位是另一条线程在更新，前后两眼可能一眼有、一眼没有（12-23 22:38 实机，整趟停了）。"""
        fix, here = self.state(), self._here()
        if here is None:
            return None
        self._tread(here)
        look = self._facing(fix, sure)
        return dist(here, post), None if look is None else angle_diff(bearing(*self.data.pixel(*here), *self.data.pixel(*post)), look)

    def _facing(self, fix, sure=False):
        """镜头朝哪边（度），不知道是 None。小地图箭头是人脸朝哪边，正往前走着的才和镜头一致，这时候就信它，顺手记下来；没走起来的，信刚记下的加上自己转过的。
        sure：往站位走的时候问的，要照它转镜头。锁定带着镜头转过、记下的也旧了，就说不知道，不拿老箭头顶；不知道的、和刚走过的路差得太多的，照走过的路算，顺手记下来。
        水边、亮的地上箭头认不出，记着的又是锁定转镜头以前的：以前就这么背着它们走，一场从十三米走到四十七米，花了一百多秒（20261225_155555 第 18 场）。"""
        look, trod, arrow = self._reckoned(fix, sure), self._trod() if sure else None, fix.heading is not None
        if trod is None or arrow and self.fight.strode() <= STRODE_S:           # 箭头认得出的，等它走起来就准了
            return look
        aim, free = trod
        way = aim + self.fight.heads.pan
        doubt = self._lying(fix.heading)
        if look is not None and not (free and abs(angle_diff(way, look)) >= (FLIPPED if arrow and not doubt else ASTRAY)):
            self.aim_at = self.clock() if doubt and free else self.aim_at           # 还在照记着的走，走得也对：别让它过了时，又去信那个箭头
            return look
        if arrow and look is not None and not doubt:
            self.lied = fix.heading
        self.aim, self.aim_at = aim, self.clock()
        return way

    def _tread(self, here):
        """记一笔人走到哪了。刚转过大弯、刚横着走过、锁定刚带着镜头转过的那一会儿不记：人还没转过去，定位也慢半拍。"""
        now, since = self.clock(), self.fight.straight()
        since = math.inf if since is None else max(since, self.fight.heads.led_at) + STRODE_S
        self.trail = tuple(one for one in (*self.trail, (now, here, self.fight.heads.pan)) if since <= one[0] and now - one[0] <= TRAIL_S)

    def _trod(self):
        """照最近这一小段路，镜头没转过的时候朝哪边：(几度, 是不是放开了走的)。没走出去多远是 None。一边走一边十几度地转着的，每一步各减掉那时候转过的，再加起来。
        去掉挪得最远的那一步，剩下的也得是往那边去：定位跳了一下的，只有那一步是，人并没有走过去。"""
        steps = []
        for (_, a, _), (_, b, pan) in zip(self.trail, self.trail[1:]):
            step, way = dist(a, b), math.atan2(b[0] - a[0], b[1] - a[1]) - math.radians(pan)
            steps.append((step, step * math.sin(way), step * math.cos(way)))
        if not steps:
            return None
        (_, *leap), east, north = max(steps), sum(one[1] for one in steps), sum(one[2] for one in steps)
        far, rest, toward = math.hypot(east, north), (east - leap[0], north - leap[1]), math.degrees(math.atan2(east, north))
        if far < TRAIL_M or math.hypot(*rest) < SHAKE_M or abs(angle_diff(toward, math.degrees(math.atan2(*rest)))) > 45.:
            return None
        return (toward, far >= FREE_MPS * (self.trail[-1][0] - self.trail[0][0]))

    def _lying(self, heading):
        """小地图箭头刚让走过的路推翻过，还信不得：等它换了个数、又和记着的对得上。记着的方向旧了，没得比，就照旧信它。
        它会连着几眼停在一个错的数上（20261225_194221 第 5 场连着四眼 230.5 度），掉过头又信它，就来回转。"""
        now = self.clock()
        known = self.aim is not None and now - self.aim_at < AIM_S and self.fight.heads.led_at < self.aim_at
        if self.lied is None or not known or heading is not None and abs(angle_diff(heading, self.lied)) > SAME_WAY and abs(angle_diff(heading, self.aim + self.fight.heads.pan)) < ASTRAY:
            self.lied = None
        return self.lied is not None

    def _reckoned(self, fix, sure):
        """照小地图箭头、照记下的，镜头朝哪边。"""
        here, heads, now = self._at(), self.fight.heads, self.clock()
        if fix.heading is not None and self.fight.strode() > STRODE_S and not self._lying(fix.heading):
            self.aim, self.aim_at = fix.heading - heads.pan, now
            return fix.heading
        walked = here is not None and self.stood is not None and self._walked(here)
        if now - self.aim_at < AIM_S and (heads.led_at < self.aim_at if sure else now - self.off_at < AIM_S and not (walked and fix.heading is not None)):
            if self.aim is not None:
                return self.aim + heads.pan
            if walked and not heads.pan:            # 箭头认不出、又没记着的：没转过，走出去的方向就是镜头的方向
                return bearing(*self.data.pixel(*self.stood), *self.data.pixel(*here))
        return None if sure else fix.heading

    def _walked(self, here):
        """落地以后走开过没有：走了一会儿、走出去几米，小地图箭头才和镜头一致。"""
        return self.stood is None or self.clock() - self.off_at >= AIM_S or dist(here, self.stood) >= WALKED_M or self.fight.strode() > STRODE_S

    def _clear(self, way, metres):
        """从人这里往镜头的右边 way 度走这么几米，走不走得过去：没有坎、没有水、没有不许去的，也没有走得离这一群太远。认不出自己在哪、朝哪的，说不准，是 None。"""
        fix, here = self.state(), self._here()
        look = None if here is None or self._lying(fix.heading) else self._facing(fix)
        if here is not None and look is None:           # 箭头认不出、刚被走过的路推翻过：照刚记下的方向
            self._tread(here)
            look = self._facing(fix, sure=True)
        if look is None or not self._walked(here):          # 刚落地还没走开，朝哪边没核对过：问的可能是另一边
            return None
        a, stray = math.radians(look + way), lambda at: min(dist(at, stand[:2]) for stand in self._stands(self.loop.spot))
        ahead = lambda far: (here[0] + far * math.sin(a), here[1] + far * math.cos(a))
        return stray(ahead(metres)) <= max(FOLLOW_M, stray(here)) and hunt_plan._walkable(self.data, here, ahead(metres + hunt_plan.CLEAR_M), self.land.shut)

    def _post(self):
        """人在哪、小地图箭头朝哪、落地时镜头朝哪、每个刷新点还有几米、在哪个方位。只写进记录，以后对方向用。"""
        fix, here = self.state(), self._here()
        if here is None:
            return None
        self._tread(here)
        degrees = lambda way: None if way is None else round(float(way), 1)
        return dict(at=[round(v, 1) for v in here], arrow=degrees(fix.heading), aim=degrees(self.aim),
                    spots=[[round(dist(here, at[:2]), 1), round(bearing(*self.data.pixel(*here), *self.data.pixel(*at[:2])))] for at in self._stands(self.loop.spot)])

    def _felled(self, fight):
        """打倒几只：最多是这一处的刷新点数，加上够数以后转圈又找到的。"""
        return min(fight.tally.kills, self.room + fight.more())

    def _put_down(self):
        if self.quick is not None:
            quick, fight, self.quick, self.fight = self.quick, self.fight, None, None
            self.aim = None if self.aim is None else self.aim + fight.heads.pan         # 这一场转过的度数记着，下一场从零数
            try:
                fight.release()
            finally:
                quick.__exit__(None, None, None)
            self._card("正在做", "")                    # 快手写着「正在打」，收起来就不是了
            if fight.struck_at is not None:
                self.blow_at = fight.blow[0]
                self.record.say(f"第 {self.number} 场「{self.name}」：一共看到 {fight.most} 只，数出来打倒 {self._felled(fight)} 只，"
                                f"按了 {fight.fingers.count} 下。{fight.end.text if fight.end else '没打完就停手了。'}")

    def _close_up(self):
        """快手的一眼。返回 (Look, 画面)。"""
        if self.quick is None:
            self._renew()
            if not self._kibo_in():
                return self._blur(why=KIBO_OUT), None
            if why := self._take_up():
                return self._blur("user", why), None
        if self.loop.phase == "watch":
            self.fight.scout(.1)                    # 走到站位、转着找、认名字、锁定都在这里面，一下都不打
        shot = self.quick.shot(self.seen_t, .12)
        if not self.task.enabled:
            raise TaskDisabledException()
        if why := self.quick.stopped():             # 用户按了暂停、看到付费的字、助手没按成：快手不会再动了，停下等人
            self._not_away()
            self._put_down()
            return self._blur("user", why), None
        if shot is not None:
            self.seen_t = self.got_at = shot.t
        if shot is None or not shot.ui:
            if self.clock() - self.ui_at <= DARK_S:
                return self._blur(), None           # 特效盖住一下是常事
            self._put_down()
            return self._glance()
        t = self.ui_at = shot.t
        fight, says = self.fight, self.fight.lookout.glance(shot.frame, shot.t)
        reading, _ = self._read(shot.frame, t)
        targets, hp, why = fight.sight() if self.loop.phase == "watch" else fight.left(), self._health(reading), ""
        over = fight.end.why if fight.end is not None else ""
        if over in ("won", "fled"):
            targets = 0
        elif over in ("downs", "retreat"):          # 队伍打不下去了：由流程停下来，请用户补血
            targets, hp = fight.left(), 0.
            why = "队里有人倒下了，先停下。救起来、补好血再点继续" if over == "downs" else ""
        elif over in OVER:
            targets, why = None, OVER[over]
        elif (here := self._here()) is not None and self._astray(here):
            targets, why = None, "离它们太远了"
        elif fight.unread and not targets:
            targets, why = None, "它们头上的字一直认不出来，说不准是不是要打的"
        return self._told_of(fight.lookout, says, t, fighting=fight.chased() or reading.in_battle, hp=hp, targets=targets,
                             counted=(self.number, self._felled(fight), fight.most), enough=fight.full(), why=why, empty=over == "none" and getattr(self.hands, "own", False) is True, high=over == "high", hurt=fight.tally.kills > 0 or fight.tally.hurt_at > -math.inf), shot.frame

    def _not_away(self):
        """这只快手停了手。是因为他切走的就抛出去：等他回来就是，不能当成要停下来等人点「继续」。"""
        if getattr(self.quick, "away", False) is True:
            raise work.Away(work.AWAY)

    def _astray(self, here):
        return min(dist(here, at[:2]) for at in self._stands(self.loop.spot)) > LEASH_M
