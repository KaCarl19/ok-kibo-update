"""群落循环的计划：选哪些群落、按什么顺序轮着打、落在哪、预计多久出一只。只做计算，不看画面，也不动手。

刷新点、概率、等级都由调用方从本机数据包传进来，这里不带任何游戏数据；缺哪样就说明原因，不编数字。
选好以后怎么一步一步打，在 hunt_loop.py；约定见 docs/spec/hunt.md。
群落资料是本机的 user_data/game_data/<资源版本>/hunt.json，用下面这句从解包产物生成，只留本机，不提交：
    .venv/Scripts/python.exe -X utf8 -m src.kibo.hunt_plan --harvest harvest
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import time
from collections import Counter
from dataclasses import asdict, dataclass, replace
from functools import lru_cache, partial
from hashlib import sha1
from math import atan2, ceil, cos, degrees, dist, exp, inf, isfinite, log, radians, sin
from pathlib import Path

import numpy as np

from . import caves, foot_lane, game_data, skim
from .boss_territory import DEFAULT_M, MARGIN_M
from .game_data import WATER
from .lineage import attackable, lineage
from .species_index import SPECIES

SCENES = {100: "xysg", 101: "fls"}
MAPS = {"xysg": "新芽山谷", "fls": "弗利斯城邦"}
LOCKED = {"xysg": "约定的夙愿之星", "fls": "风暴阴霾之下"}          # 做完这个主线，那张图上带任务条件的刷新点才有东西。能出特殊奇波的只有这一个条件（2026-12-29 数过解包资料）
FLOOR = {"xysg": 1, "fls": 2}          # 每张图最低是第几档：弗利斯城邦没有第 1 档（2026-12-29 数过本机资料，622 处都从第 2 档起）
FILE, SCHEMA = "hunt.json", 1
SPAWNS, LEVELS, CITY = ("gapfill/world/world/spawn_points.json", "tables/local/tables/world_difficulty_obj_level.json",
                        "tables/local/tables/world_difficulty_city.json")     # 刷新点；每档几级；哪一档起才出现
GROUP_M = 30.                          # 同一群里隔这么近的几个刷新点当一处打
FLAT_M, ROUGH_M = 1., 2.5              # 落点周围高低差：这以内算平；超过后一个数就不去
LAND_NEAR_M, LAND_FAR_M, CLOSER_M = 12., 25., 6.     # 落点离最近一只多远：太近一落地就开打，太远走不过去。远处没有平地的（水中间的一小块），排计划时近到这里也行
BESIDE_M, PER_M = 8., .12               # 群落循环在半空就下坐骑、边落边看：落点近到这里，少跑几步；每远一米算多不平这么多米（别的照旧 .05）。BESIDE_M 填 12 就是老样子
HERE_M = 2.                            # 已经停在那里了：近这么一点也算，挑好的落点本来就贴着边，滑过去一两米就进来了
HEADS_M = 7.                           # 离别的奇波也不能比这还近；到 12 米以内都算不好
STEEP = 1.                             # 从落点走过去，每 1 米升降超过这么多就算走不过去
COVER_M = 3.                           # 地面比它脚下高出这么多：在洞里、屋檐下，从天上下不去
CLEAR_M, STEP_M, TALL_M = 2., .6, 2.   # 落点四周这么宽、比地面高出这么多的东西都算挡着；人有这么高
SIGHT_M = 12.                          # 站在一个站位上，这么近的都看得到名牌。实机上隔十三米看得清
PERCH_M, PERCH_UP, PERCH_DEG = (14., 12., 16.), (4.5, 3., 6.), 25.       # 骑着投停在哪：离它平着几米、比它高几米，好的排前面；看下去的俯角最多这么多度，再陡它的名牌就被准心和成功率盖住
WIDE_M = 18., 20.                        # 它自己站在城区边上：旁边许停的地方离得远一些也行，进去以后再往前挪几米
SIDES, FULL_M, LONE_M = 12, 4., 60.    # 绕着它看几个方向；悬着的人头顶要空出这么高；旁边的离得比这还远，就当没有
HAND_M, CHEST_M, NOSE_M, GRAZE_M = 1.2, .8, 1.5, .3                # 卡从人身上这么高飞出去，朝它身上这么高；到它跟前这么近的东西不算挡着；离那条线这么近就算擦着
OWN_M = 4.                             # 离它这么近的站位就是它自己的，不算旁边那些
OFF_BY_M = 3.                          # 停下来离挑好的站位会差这么多：差这么多也看得见它的排前面
AROUND = (0., 0.), (CLEAR_M, 0.), (-CLEAR_M, 0.), (0., CLEAR_M), (0., -CLEAR_M)             # 人和翅膀占的这一圈
TOWARD_M = .5                          # 落点偏到来路的另一侧，算多不平这么多米，正好反着的算两倍：落在来的这一侧，下坐骑正朝着它们
TRIES = 200                            # 看着平的落点里，最多查这么多个有没有东西挡着
PRIOR_S = 1800.                        # 出发前的估计抵多少秒实测；跑得越久越听实测的
SEEDS, MOST = 6, 24                    # 从几处最划算的地方各试一次；一圈最多几处
LAP_S = 600.                           # 一圈最多忙这么久，不算等重生的：打完十分钟就重生，转得再慢，先打的那几处就白站着了
SPARE = 1.6                            # 带不进去的，也先排好位置放着，排到一圈的这么多倍：打得比估计快，转完一圈就加回来
RUN_FAR_M, DASH_MPS = 75., 6.8          # 直着跑不过去、绕几步就行的（foot_lane），最多跑这么远；闪着跑，一秒几米
SKIM_M, SKIM_MPS, SKIM_S = 175., 8.5, 3.8          # 贴着地骑过去（skim）：最远这么多米；一秒几米；边跑边召坐骑、到了跳下来一共几秒
DEN_FAR_M = 170.                        # 同一个洞里最多跑这么远：洞里上不了坐骑、飞不快，再远也是跑过去快（20261229_154854：隔着 79 米，飞进飞出花了 83 秒还没到）
STROLL_M, RUN_MPS, TURN_S = 60., 4.5, 1.        # 一路上没有单子外的，离这么近的下一处跑过去，不上坐骑；跑一秒几米；转过去、起步。主人自己最远跑 56 米，跑着的记录一秒四米上下
DEN_ROOM_M = 12.                       # 洞里从走廊落下来，离地这么高以内没有东西就行，再上面是洞顶
RIDES_S = 30.                          # 排路线的时候，算哪两处之间能贴着地骑，最多花这么久
CRUISE_M, SLANT, CLIMB_MPS = 15., .5, 6.                       # 平时离地这么高；往前一米能顺便升降几米；原地一秒升降几米
PAIRS = 10_000                         # 直着飞过去要爬多高，一共最多算这么多对，从近的算起：一对约 0.1 毫秒，全算满一秒左右。实际用不到：最多的 24 种，要算的不到六千对
CLASH = "和别的凑不到同一个世界等级，单独开一单能去"        # 去不了的缘故里的一种，后面接「几处」
CAVE, NO_LAND, LATER = "在洞里", "旁边没有能落脚的地方", "要到更高的世界等级才出现"
SKIPPED = {"首领": "是首领，不打", "任务怪": "是任务里的，不打", CAVE: "在洞里，头顶盖着，骑着坐骑落不下去", "落点太陡": "太陡，落不下脚"}          # rest() 里换个说法的几种
ROOF_M, ROOFED = 6., .8                # 站位四周这么远也看，盖着的占到这么多才说在洞里：一棵树不算
NINETY = log(10.)                      # 九成把握要平均时间的 2.3 倍


# ---- 概率 ----

@dataclass(frozen=True)
class Rates:
    """每一只是特殊奇波的概率。respawn 是打掉以后重生的，daily 是凌晨 4 点刷新的。"""
    respawn: dict
    daily: dict
    source: str = ""

    def of(self, code, daily=False):
        return (self.daily if daily else self.respawn).get(str(code))


def chance(weights):
    """一行刷新权重 → 是特殊奇波的概率。看不出普通的那一份时返回 None。"""
    total = sum(weights.values())
    return (total - weights["普通"]) / total if weights.get("普通") else None


def rates_from(doc):
    """从本机概率表（kibo_special.json 的格式）自己算。"""
    def column(name):
        found = {str(row["id"]): chance(row[name]) for row in doc.get("species", ()) if row.get(name)}
        return {code: value for code, value in found.items() if value is not None}
    return Rates(column("refresh_once_ppm"), column("refresh_daily_ppm"), "本机概率表")


def official_rates(root=None):
    """odds.py 是概率的正式出处：用它的算法、它的本机资料库。没有资料库返回 None。"""
    try:
        from .channel import knowledge
        from .odds import chance as official
        db = knowledge.base(root)
        rows = db.rows("SELECT key, daily, respawn FROM odds WHERE key LIKE 'pet:%'") if db else ()
        read = {row["key"][4:]: [official(json.loads(row[when]))[0] for when in ("respawn", "daily")] for row in rows}
    except (ImportError, AttributeError, LookupError, TypeError, ValueError, sqlite3.Error):
        return None                    # 那边还在改，对不上就退回自己算，不让计划做不成
    return Rates({c: p[0] for c, p in read.items()}, {c: p[1] for c, p in read.items()}, "odds.py") if read else None


def load_rates(path=None, *, root=None):
    """先用 odds.py 的；没有就从解包出来的概率表自己算；都没有返回 None，不编数字。"""
    rates = official_rates(root)
    if rates is None and path is not None:
        try:
            rates = rates_from(json.loads(Path(path).read_text(encoding="utf-8")))
        except (OSError, LookupError, TypeError, ValueError, AttributeError):
            return None
    return rates


# ---- 单子上的一系一系 ----

@dataclass(frozen=True)
class Line:
    """单子上的一系：用户选的那个名字，和要打的编号。"""
    name: str
    codes: tuple
    family: bool = False               # 连同进化形态

    @property
    def text(self):
        """「苗鸡一系」。有的形态这一档碰不上、编号拿掉了，也还是这么叫，免得只剩小的那种时叫成了大的。"""
        return self.name + "一系" * (self.family and max(len(self.codes), len(lineage(self.codes[0], True))) > 1)

    @property
    def full(self):
        """「苗鸡一系（苗鸡、菜鸡）」。"""
        return self.text if self.text == self.name else f"{self.text}（{_names(self.codes)}）"

    def at(self, spot):
        """这一处平均有几只是它的。"""
        return sum(n for code, n in spot.members if code in self.codes)


def pick(kinds, family=False):
    """用户选的几种 → 一系一系的 Line。每一种写奇波的名字或编号，要分开说的写成 (名字, 要不要连同进化形态)；没说的照 family。
    顿号隔开的当成几种，同一系的还算一系。选重了的合成一系。不认识的、不能打的抛 ValueError。"""
    lines, bare = [], []
    for kind in (kinds,) if isinstance(kinds, str) else kinds:
        names, whole = kind if isinstance(kind, (tuple, list)) and len(kind) == 2 else (kind, family)
        if type(names) is not str or type(whole) is not bool:
            raise ValueError("打哪几种，要写奇波的名字，或者写成（名字，要不要连同进化形态）")
        alone = []
        for name in names.split("、"):
            same = [code for code, row in SPECIES.items() if name in (code, row[0])]       # 有的名字有两个编号，一个是不能打的特殊个体
            if not same:
                raise ValueError(f"不认识「{name}」这种奇波")
            if not (fair := [code for code in same if attackable(code)]):
                raise ValueError(f"「{name}」是不能打的奇波")
            if whole:
                lines = _add(lines, Line(SPECIES[fair[0]][0], tuple(dict.fromkeys(member for code in fair for member in lineage(code, True))), True))
            else:
                alone += fair
        if isinstance(kind, str):
            bare += alone
        else:
            for some in group(alone):
                lines = _add(lines, Line(_names(some.codes), some.codes))
    for line in group(bare):
        lines = _add(lines, line)
    return tuple(lines)


def _add(lines, line):
    """和已经有的重了就合成一系，照编号多的那个叫，站先写的那个的位置。"""
    same = [one for one in lines if set(one.codes) & set(line.codes)]
    top, at = max([*same, line], key=lambda one: (len(one.codes), one.family)), lines.index(same[0]) if same else len(lines)
    rest = [one for one in lines if one not in same]
    return [*rest[:at], replace(top, codes=tuple(dict.fromkeys(code for one in (top, *same, line) for code in one.codes))), *rest[at:]]


def group(codes):
    """一串编号 → 一系一系的 Line。没说选的是哪个名字：一系里的都在，就当选的是连同进化形态。"""
    rows, home = {}, {}
    for code in dict.fromkeys(codes):
        rows.setdefault(home.setdefault(_names([code]), lineage(code, True) or (code,)), []).append(code)          # 有一个名字用着两个编号，那是一种
    return tuple(Line(_names(some[:1] if whole else some), tuple(some), whole) for line, some in rows.items() for whole in [1 < len(line) and set(line) <= set(some)])


def _names(codes):
    return "、".join(dict.fromkeys(SPECIES[code][0] if code in SPECIES else code for code in codes))


# ---- 群落 ----

@dataclass(frozen=True)
class Spot:
    key: str
    region: str
    name: str
    x: float                           # 世界坐标，米
    z: float
    members: tuple                     # ((奇波编号, 平均几只), ...)
    respawn_s: float | None = None     # 打掉以后多久重生；None 是没认出规则
    levels: tuple = ()                 # ((世界档位, 等级), ...)
    special: bool = True               # 这一处能不能出特殊奇波
    kind: str = "群落"                 # 群落、首领、任务
    appear: str = ""                   # 空是不分昼夜，否则「白天」「夜晚」
    quest: bool = False                # 做完那张图的主线（LOCKED）才有，做没做完我们查不到
    land: tuple | None = None          # 落点；没算过就落在群落中心
    rough: float | None = None         # 落点周围高低差几米；None 没算过
    station: float | None = None       # 最近的传送点离落点几米
    site: str = ""                     # 在哪一群，写成「群落12」，和奇波栖息地里的编号一样
    climbs: tuple = ()                 # 从旁边几处直着飞过来，要爬升、下降多花几秒：((那一处的 key, 几秒), ...)。没写的当平地
    port_climb: float = 0.             # 从最近的传送点飞过来，也是这个
    stands: tuple = ()                 # 每只站在哪：((x, z, 脚下多高或 None), ...)，世界米
    cave: bool = False                 # 挑不出落点，是因为它们在洞里：头顶全盖着
    den: str = ""                      # 在哪个飞得进去的洞里（caves.py），空的不在洞里。climbs、port_climb 里连走廊上要飞多久也算了
    port_run: float | None = None      # 传送到最近的传送点以后，跑过去、贴着地骑过去要几秒（起步、转身也算）。None 是都不行，得飞
    timed: tuple = ()                  # 从哪几处过来，路上实测几秒（leg_times）：((那一处的 key, 几秒), ...)
    walks: tuple = ()                  # 从旁边哪几处跑过来就行，不上坐骑：((那一处的 key, 几秒), ...)

    @property
    def count(self):
        return sum(n for _, n in self.members)

    @property
    def where(self):
        return self.land or (self.x, self.z)

    def level(self, tier):
        """那一档这里的等级。这张图没有那一档时，按往上最近的一档算；查不到返回 None。"""
        return next((level for t, level in sorted(self.levels) if t >= tier), None)


@dataclass(frozen=True)
class Want:
    """用户想刷什么。"""
    codes: tuple = ()                  # 奇波编号；空是什么都行
    tier: int = 1                      # 刷的时候用第几档
    max_level: int | None = None       # 最高能打多少级；None 不按等级排除
    daylight: bool | None = None       # 现在是不是白天；None 不知道
    lines: tuple = ()                  # codes 分成几系 (Line, ...)：每一系都要去到，分开记账。空是不分
    sites: tuple = ()                  # 只去这几群，写「群落12」；空是哪群都行
    late: tuple = ()                   # 选了、可是这一档还不会出现的编号
    past: bool | None = None           # 当他做完了主线，带任务条件的地方也去。None 是没说，照单子自己看，见 past()


def step(region, low) -> int:
    """用户选的「打第几级」，在这张图上是第几档：没有那么低的，就是这张图最低的那一档。界面、单子、计划、流程都问这一个。"""
    return max(low, FLOOR.get(region, 1))


def never(spot, past) -> bool:
    """不管哪一档、地形怎样都不会去的：首领、任务怪、不出特殊奇波的、没做完主线还没有的、只在白天或夜里出现的。
    排计划时不用给它们挑落点、算怎么过去：那些要在地形上找路，一对半秒到一秒多。和 _unfit 里头几条一样，缘故照样在那里说。"""
    return spot.kind != "群落" or not spot.special or bool(spot.quest and not past) or bool(spot.appear)


def choose(spots, want, rates, *, keep_out=(), avoid=None, can_fight=attackable):
    """去掉不该去的，返回 (留下的, {原因: 几处})。keep_out 是首领领地：(x, z, 半径米)；avoid(x, z) 说那里是不是城区这类禁飞区。"""
    kept, dropped = [], Counter()
    for spot in spots:
        reason = _unfit(spot, want, rates, keep_out, avoid, can_fight)
        if reason:
            dropped[reason] += 1
        else:
            kept.append(spot)
    return kept, dict(dropped)


def _unfit(spot, want, rates, keep_out, avoid, can_fight):
    codes = [code for code, _ in spot.members]
    mine = [code for code in codes if code in want.codes] if want.codes else codes
    if spot.kind != "群落":
        return "首领" if spot.kind == "首领" else "任务怪"
    if not mine:
        return "不是选的奇波"
    if want.sites and spot.site not in want.sites:
        return "不在选的那几群里"
    if not spot.special:
        return "不出特殊奇波"
    if not all(map(can_fight, codes)):
        return "有不能打的奇波"          # 要打光才会重生，所以混在一起的也不去
    if spot.quest and not want.past:
        return f"要做完主线「{LOCKED[spot.region]}」才出现"
    if all(code in want.late for code in mine):
        return LATER
    if spot.appear and want.daylight is not (spot.appear == "白天"):
        return "这会儿不出现" if want.daylight is not None else f"只在{spot.appear}出现，软件还不会挑时候"
    if want.max_level is not None:
        level = spot.level(want.tier)
        if level is None:
            return "查不到等级"
        if level > want.max_level:
            return "等级太高"
    if spot.cave:                                            # 洞常常也在首领领地底下：说落不下去，比说首领更像他在游戏里看到的
        return CAVE
    if not spot.den and any(dist((spot.x, spot.z), (x, z)) <= r for x, z, r in keep_out):          # 飞得进去的洞，离首领多远照洞那张表
        return "在首领领地里"
    if avoid is not None and avoid(spot.x, spot.z):
        return "在不能去的地方"
    if not spot.respawn_s:
        return "重生规则没认出来"
    if spot.rough == inf:
        return NO_LAND
    if spot.rough is not None and spot.rough > ROUGH_M:
        return "落点太陡"
    if all(rates.of(code) is None for code in codes):
        return "没有概率数据"
    return ""


def behind(spots) -> tuple:
    """能出特殊奇波的地方，(做完主线才有的那几处住着哪几种, 别处住着哪几种)。"""
    locked, free = set(), set()
    for spot in spots:
        if spot.kind == "群落" and spot.special:
            (locked if spot.quest else free).update(code for code, _ in spot.members)
    return frozenset(locked), frozenset(free)


def past(spots, lines, sites=()) -> bool:
    """单子上有没有哪一系，只在做完主线以后才有。选了它，就是他在游戏里见得到：那张图上带任务条件的地方都去。指定了只去哪几群的，只看那几群。"""
    locked, free = behind([spot for spot in spots if not sites or spot.site in sites])
    return any(not locked.isdisjoint(line.codes) and free.isdisjoint(line.codes) for line in lines)


def _looks(spots, want, gates, climb, fit):
    """能用的每一档各看一遍，留下去得了的系最多的那几档，从低到高：[(这一档的 Want, 留下的, {去掉的缘故: 几处}, 有地方去的几系, 没地方去的几系), ...]。
    有的进化形态要到高一点的档才出现。调高了碰得上它，别的可能就打不过了，所以高低都看，别让一种形态拖累整张单子。climb：能不能往高调。
    几系凑不到同一档，去得了的又一样多，就先顾排在前面的：填单子的时候和开跑的时候要说得一样。"""
    mine = set(want.codes) or {code for spot in spots for code, _ in spot.members}
    begins, looks = {code: tier for code, tier in (gates or {}).items() if code in mine}, []
    for tier in sorted({want.tier, *(tier for tier in begins.values() if climb and tier > want.tier)}):
        late = tuple(sorted(code for code in begins if begins[code] > tier))
        now = replace(want, tier=tier, late=late)
        kept, dropped = fit(spots, now)
        there = {line: replace(line, codes=tuple(code for code in line.codes if code not in late)) for line in want.lines}
        on = {line: some for line, some in there.items() if any(map(some.at, kept))}
        looks.append((now, kept, dropped, tuple(on.values()), tuple(line for line in want.lines if line not in on)))
    reach = [(len(on), [line not in gone for line in want.lines], bool(kept)) for _, kept, _, on, gone in looks]
    return [look for look, far in zip(looks, reach) if far == max(reach)]


def places(lines, spots, rates, *, tier=1, max_level=None, sites=(), gates=None, climb=True, keep_out=(), avoid=None, can_fight=attackable, past=None):
    """填单子的时候问：这几系放在一张单子上，在一张图上各有几处能去，{Line: (几处, {去不了的缘故: 几处})}。spots、gates 是那张图的。
    看哪一档和 build 一个道理。spots 没看过地形、没给首领领地和禁飞区（keep_out、avoid，同 choose）的，就是只照资料说。"""
    return _each(tuple(lines), list(spots), Want(tier=tier, max_level=max_level, sites=tuple(sites), past=past), gates, climb,
                 partial(choose, rates=rates, keep_out=keep_out, avoid=avoid, can_fight=can_fight))


def _each(lines, spots, want, gates, climb, fit):
    codes = tuple(code for line in lines for code in line.codes)
    want = replace(want, past=past(spots, lines, want.sites) if want.past is None else want.past)
    looks = _looks(spots, replace(want, codes=codes, lines=lines), gates, climb, fit)
    now, out = looks[0 if looks[0][1] else -1][0], {}        # 哪一档都去不了的，照高的那一档说为什么：照低的说「还不出现」，调高了还是去不了
    for line in lines:
        kept, dropped = fit(filter(line.at, spots), replace(now, codes=line.codes))
        out[line] = (len(kept), dropped) if kept or len(lines) == 1 else _apart(line, spots, want, gates, climb, fit)
    return out


def _apart(line, *rest):
    """放不进这张单子的一系：单独开一单去得了的就这么说，还是去不了的说为什么。"""
    n, why = _each((line,), *rest)[line]
    return 0, {**({CLASH: n} if n else {}), **why}


def told(found):
    """一系在几张图上各有几处 {图: (几处, {去不了的缘故: 几处})}，说给人听：「新芽山谷有 6 处能去，弗利斯城邦没有」。"""
    return "，".join(MAPS[region] + (f"有 {n} 处能去" if n else f"有 {sum(why.values())} 处，去不了（{_counted(why)}）" if why else "没有")
                    for region, (n, why) in found.items())


def rest(why):
    """去得了的说完以后，别的几处为什么不去：「另外 3 处在洞里……；1 处是首领，不打」。没有是空串。最多说三种缘故，剩下的只说几处。
    要高一档才出现的别处另有一句，他自己没选的那几群不用说。"""
    rows = sorted(((n, reason) for reason, n in why.items() if n > 0 and reason not in (LATER, CLASH, "不在选的那几群里")), key=lambda row: -row[0])
    said = [f"{n} 处{SKIPPED.get(reason, reason)}" for n, reason in rows[:3]] + [f"还有 {sum(n for n, _ in rows[3:])} 处也去不了"] * bool(rows[3:])
    return "另外 " + "；".join(said) if said else ""


def _counted(reasons):
    return "、".join(f"{reason} {n} 处" for reason, n in sorted(reasons.items(), key=lambda row: -row[1]))


# ---- 路上和打的时间 ----

@dataclass(frozen=True)
class Pace:
    """每一段花多少秒。12-23 量的（小浮蝶加小夜蝠）：起落是 18:40 那一圈改快以后的，找和打是 16:43 那一圈的。再改快了，飞过再改这里。
    宁可估慢：估慢了，转完一圈会照实测把放着的几处加回来（HuntPlan.later）；估快了，头一圈就超过十分钟。"""
    fly_mps: float = 8.5
    hop_s: float = 9.                  # 起飞加落地，平地上的；要爬多高另算（climb）。12-29 改成边升边放平、到了直接跳下去以前是 16
    station_s: float = 13.3            # 传送一次：开地图、选点、加载
    look_s: float = 6.                 # 走近、找、看清有没有特殊奇波，等飞得高的降下来
    kill_s: float = 4.                 # 打倒一只普通的，连走到它跟前
    rough_s: float = 10.               # 落点不太平，多花的时间


def climb(ground, a, b):
    """从 a 直着飞到 b，比平着飞多花几秒：原地升到越得过中间最高的地方，过去以后再降下来。边飞边升降得过来的不算。ground 是 ExactGround。
    12-23 16:43 那一圈的八程拿来对过，多数差几秒以内：四面都是八十米大树的那一处，180 米要飞一分多钟。看不出多高的当平地。"""
    return sum(_over(ground, a, b)) / CLIMB_MPS


def rise(ground, a, b):
    """站在 a，要飞去 b：骑上去以后原地升到离脚下多高（米），才够平时的净空，又越得过前面。边飞边升得过去的不算。"""
    return CRUISE_M + _over(ground, a, b)[0]


def _over(ground, a, b):
    """从 a 直着飞到 b，中间最高的地方要比平时多升几米、过去以后要多降几米。看不出多高的都是 0。"""
    gap = dist(a, b)
    share = np.linspace(0., 1., max(2, int(gap / 2.) + 1))
    need = ground.need_near(a[0] + (b[0] - a[0]) * share, a[1] + (b[1] - a[1]) * share)
    low, end = (ground.data.surface.at(*at) for at in (a, b))
    known = np.isfinite(need)
    if low is None or end is None or not isfinite(low + end) or not known.any():
        return 0., 0.
    need, along = need[known], share[known] * gap
    return max(0., float((need - low - CRUISE_M - SLANT * along).max())), max(0., float((need - end - CRUISE_M - SLANT * (gap - along)).max()))


def _ported(spot, pace):
    """先传送到它旁边、再飞过去，路上要多久。不知道哪里能传的，是无穷大。"""
    return inf if spot.station is None else pace.station_s + spot.station / pace.fly_mps + spot.port_climb


def leg(here, spot, pace):
    """从 here 到这一处要多久：直接飞，或者先传送到它旁边。here 是一处（Spot）的，连爬升下降也算；只是一个点的，当平地。"""
    before, here = (here, here.where) if isinstance(here, Spot) else (None, here)
    gap = dist(here, spot.where)
    if gap < 1.:
        return 0.                      # 本来就在这里，不用起飞
    if before is not None and (real := dict(spot.timed).get(before.key)) is not None:
        return real                    # 走过的听实测的
    time = gap / pace.fly_mps + (dict(spot.climbs).get(before.key, 0.) if before else 0.)
    if before is not None and before.den and before.den != spot.den and spot.station is not None:
        time = inf                     # 从洞里出来的都是传送走：洞里召不出坐骑、飞到口上又慢（20261229_160449：照直着飞出来估 34 秒，真走了 74 秒）
    ride = min(time, _ported(spot, pace)) + pace.hop_s + (pace.rough_s if spot.rough is not None and spot.rough > FLAT_M else 0.)
    if spot.port_run is not None:
        ported = pace.station_s + spot.port_run
        ride = ported if spot.den and (before is None or before.den != spot.den) else min(ride, ported)          # 洞里的都是传送进去、再跑过去：从口上飞进去的常常认不出位置
    return min(ride, dict(spot.walks).get(before.key, inf)) if before else ride


def _stay(spot, pace):
    return pace.look_s + pace.kill_s * spot.count


def _ours(spot, want):
    """这一处里要打的那几种：单子上没有的不打，也就不重生，不给新机会，也不花时间。没选种类就是全部。"""
    return tuple((code, n) for code, n in spot.members if (not want.codes or code in want.codes) and code not in want.late)


def _worth(spot, rates):
    """重生一次，期望出几只想要的特殊奇波。"""
    return sum(n * (rates.of(code) or 0.) for code, n in spot.members)


# ---- 预计时间 ----

def span(seconds):
    """给用户看的时长：不到一个半小时说分钟，不到两天说小时，再长说天。"""
    def number(value):
        return f"{value:.0f}" if value >= 9.95 else f"{value:.1f}".removesuffix(".0")
    if seconds < 5400:
        return f"{max(1, round(seconds / 60))} 分钟"
    return f"{number(seconds / 3600)} 小时" if seconds < 48 * 3600 else f"{number(seconds / 86400)} 天"


def clock(seconds):
    """给用户看的几分几秒。"""
    minutes, rest = divmod(round(seconds), 60)
    return f"{minutes} 分 {rest} 秒" if minutes and rest else f"{minutes} 分钟" if minutes else f"{rest} 秒"


def busy(order, pace):
    """转一圈要忙多久：路上加打，不算等重生的。order 里每一处只写要打的那几种。"""
    return sum(leg(before, spot, pace) + _stay(spot, pace) for before, spot in zip((order[-1], *order[:-1]), order))


@dataclass
class Meter:
    """跑起来以后的实测。due 是看过的这些按概率该出几只（期望），不是真的出了几只。"""
    seconds: float = 0.
    visits: int = 0
    seen: float = 0.
    kills: int = 0
    due: float = 0.

    @property
    def so_far(self):
        """到现在为止，至少出过一只的机会。"""
        return 1. - exp(-self.due)


@dataclass(frozen=True)
class Forecast:
    mean_s: float                      # 平均多久出一只特殊奇波
    p90_s: float                       # 九成把握要多久
    per_hour: float                    # 每小时期望几只
    kills_per_hour: float
    loop_s: float                      # 转一圈多久

    def text(self):
        if self.mean_s == inf:
            return "按概率表，这几处出不了特殊奇波"
        return f"预计 {span(self.mean_s)}左右出一只，九成把握要 {span(self.p90_s)}"

    def updated(self, meter):
        """按实测更新「从现在起还要多久」。每一只都是独立的，刷了很久没出不代表快出了，所以不减去已经花的时间。"""
        if meter.seconds <= 0:
            return self
        def blend(planned, counted):
            return 3600. * (planned / 3600. * PRIOR_S + counted) / (PRIOR_S + meter.seconds)
        rate = blend(self.per_hour, meter.due)
        mean = 3600. / rate if rate > 0 else inf
        return replace(self, mean_s=mean, p90_s=NINETY * mean, per_hour=rate,
                       kills_per_hour=blend(self.kills_per_hour, meter.kills))


def _any(spot, rates, daily=False):
    """这一群里至少有一只是特殊的机会。"""
    miss = 1.
    for code, n in spot.members:
        miss *= (1. - (rates.of(code, daily) or 0.)) ** n
    return 1. - miss


def forecast(order, rates, pace, *, swept=False):
    """照轮转顺序一处一处往前推，没重生好就等。swept：今天扫过图了，第一轮见到的都已经看过，不算新机会。"""
    again = [_any(s, rates) for s in order]
    first = [0.] * len(order) if swept else [_any(s, rates, True) for s in order]
    due, t, alive, mean, p90, loop, here = [0.] * len(order), 0., 1., 0., None, 0., order[-1]
    for k in range(400_000):
        i = k % len(order)
        if i == 0:
            loop, start = (t - start if k else 0.), t        # 第三圈起每圈一样长
            if k >= 3 * len(order) and not any(again):
                break
        spot = order[i]
        t = max(t + leg(here, spot, pace), due[i]) + pace.look_s
        q = (first if k < len(order) else again)[i]
        mean += alive * q * t
        alive *= 1. - q
        if p90 is None and alive <= .1:
            p90 = t
        if alive < 1e-5 and k >= 3 * len(order):
            break
        t += pace.kill_s * spot.count
        due[i], here = t + spot.respawn_s, spot
    gain = sum(n * (rates.of(code) or 0.) for s in order for code, n in s.members)
    if alive > 1e-3:                   # 太稀有，没推到头：后面每一圈都一样，直接补上
        mean = inf if not gain else mean + alive * (t + loop / gain)
    return Forecast(mean, p90 if p90 is not None else NINETY * mean, gain / loop * 3600. if loop else 0.,
                    sum(s.count for s in order) / loop * 3600. if loop else 0., loop)


# ---- 排顺序 ----

def _efficiency(spot, worth, pace):
    return worth[spot.key] / (_stay(spot, pace) + pace.hop_s)


def _seeds(spots, worth, pace):
    """附近也划算的地方才值得当起点：按 400 米内每分钟能换来的期望排，互相隔开 300 米。"""
    def density(spot):
        return sum(_efficiency(o, worth, pace) for o in spots if dist(o.where, spot.where) <= 400.)
    ranked = sorted(spots, key=lambda s: (-density(s), s.key))
    picked = []
    for spot in ranked:
        if all(dist(spot.where, other.where) >= 300. for other in picked):
            picked.append(spot)
        if len(picked) == SEEDS:
            break
    return picked


def _best(spots, worth, pace, most, lines, lap=inf):
    """去哪几处、按什么顺序转，每秒换来的期望最多：(换来多少, 新的一圈, 把带不进去的也插好位置的一圈，见 SPARE)。每一系至少一处，不管划不划算。一圈忙得超过 lap 秒的，先往短里减，再看划不划算。
    从几处划算的地方各试一次：还没去到的每一系先加上最不吃亏的一处，再加一处、去一处、换一处，哪样最划算做哪样，直到都不划算。"""
    legs = np.array([[leg(a, b, pace) for b in spots] for a in spots])
    stay, value, wait = (np.array(row, float) for row in zip(*((_stay(s, pace), worth[s.key], _stay(s, pace) + s.respawn_s) for s in spots)))
    lives = np.array([homes for line in lines if any(homes := [line.at(s) > 0 for s in spots])], bool).reshape(-1, len(spots))       # 哪一系住不住哪一处

    def seconds(order):
        return stay[order].sum() + legs[np.roll(order, 1), order].sum()

    def rate(order):
        """一圈转得比重生还快，就得停下来等：重生从打完那一刻算起。超过 lap 几秒就扣几：换来的每秒不到千分之一，怎么都抵不过。"""
        return value[order].sum() / max(seconds(order), wait[order].max()) - max(0., seconds(order) - lap)

    def add(order, short=(), lap=lap):
        """再加哪一处、插在哪里最划算：(每秒换来多少, 新的一圈)。short 是还没去到的那几系，加进来的要把它们都补上。"""
        before = np.roll(order, 1)
        extra = legs[before] + legs[:, order].T - legs[before, order][:, None]          # 插在第几个、插哪一处，路上多花几秒
        time = seconds(order) + extra.min(axis=0) + stay
        rates = (value[order].sum() + value) / np.maximum(time, np.maximum(wait[order].max(), wait)) - np.maximum(0., time - lap)
        rates[order] = rates[~lives[list(short)].all(axis=0)] = -inf
        k = int(rates.argmax())
        at = int(extra[:, k].argmin())
        return rates[k], [*order[:at], k, *order[at:]]

    def short_of(order):
        return np.flatnonzero(~lives[:, order].any(axis=1))

    def straighten(order):
        """两两翻转，走得更短就留下（2-opt）。"""
        best, improved = seconds(order), True
        while improved:
            improved = False
            for i in range(len(order) - 1):
                for j in range(i + 1, len(order)):
                    trial = order[:i] + order[i:j + 1][::-1] + order[j + 1:]
                    if (time := seconds(trial)) < best - 1e-6:
                        order, best, improved = trial, time, True
        return order

    tried = []
    for start in dict.fromkeys([*map(spots.index, _seeds(spots, worth, pace)), max(range(len(spots)), key=lambda k: rate([k]))]):
        order = [start]
        while len(short := short_of(order)):
            order = max((add(order, [line]) for line in short), key=lambda way: way[0])[1]
        now = rate(order)
        while True:
            ways = [add(order)] if len(order) < most else []
            for rest in (order[:i] + order[i + 1:] for i in range(len(order)) if len(order) > 1):
                ways += [add(rest, short := short_of(rest)), *([(rate(rest), rest)] if not len(short) else [])]
            top, better = max(ways, key=lambda way: way[0], default=(-inf, order))
            if top <= now + abs(now) * 1e-9:
                break
            order = straighten(better)
            now = rate(order)
        tried.append((now, order))
    now, order = max(tried, key=lambda way: way[0])
    wide = order
    while lap < inf and len(wide) < min(most, len(spots)) and seconds(more := add(wide, (), SPARE * lap)[1]) <= SPARE * lap:
        wide = more
    return now, [spots[i] for i in order], [spots[i] for i in wide]


@dataclass(frozen=True)
class HuntPlan:
    region: str
    want: Want
    spots: tuple                       # 轮转顺序
    pace: Pace
    rates: Rates
    forecast: Forecast
    dropped: dict                      # {原因: 几处}
    min_tier: int = 1                  # 低于这一档，表里没写这种奇波会出现
    first_tier: int = 1                # 低于这一档，要打的几种一种都不出现
    absent: tuple = ()                 # 单子上有、这次一处都去不了的几系：((哪一系, {图: (几处, {缘故: 几处})}), ...)
    others: tuple = ()                 # 单子上没有的那些站在哪：((x, z, ...), ...)。它们今天头一批里也会出特殊的，靠这个分清是谁的
    lap: float = LAP_S                 # 一圈最多忙几秒
    most: int = MOST                   # 最多去几处
    left: tuple = ()                   # 也去得了、没排进来的几处，划算的在前
    more: tuple = ()                   # spots 加上插好了位置、先不去的几处，照转的顺序
    later: tuple = ()                  # whole() 以后：spots 里先不去的是哪几处（写的是 key）

    @property
    def lines(self):
        """这次去的几系，一系都至少有一处。单子没分的是空的。"""
        return self.want.lines

    def rest(self):
        """这张图上另外几处为什么不去。整系都不打的另有一句，不在这里再说一遍。"""
        left = Counter(self.dropped)
        for _, maps in self.absent:
            left -= Counter(maps.get(self.region, (0, {}))[1])
        return rest(left)

    @property
    def signature(self):
        """同一份计划才能从检查点接着做。从哪一处排起不算：重开以后人站在别处，第一处就换了。各系分开记账，分法变了也不能接。"""
        text = json.dumps([self.region, list(self.want.codes), self.want.tier, sorted(s.key for s in self.spots),
                           *([line.codes for line in self.lines] if len(self.lines) > 1 else ())])
        return sha1(text.encode()).hexdigest()[:12]

    @property
    def busy_s(self):
        """照出发前的估计，转一圈要忙几秒，不算等重生的。"""
        return busy([replace(s, members=_ours(s, self.want)) for s in self.spots], self.pace)

    @property
    def each_s(self):
        """照估计，每一处要几秒：从前一处过去，加上在那里打。"""
        order = [replace(s, members=_ours(s, self.want)) for s in self.spots]
        return [leg(before, s, self.pace) + _stay(s, self.pace) for before, s in zip((order[-1], *order[:-1]), order)]

    def whole(self):
        """开跑用的：带不进去的几处也放进来，先不去（later）。打得比估计快，转完一圈一处一处加回来。预计还是先去的那几处的。"""
        if len(self.more) <= len(self.spots):
            return self
        mine, most = {s.key for s in self.spots}, {s.key for s in self.more}
        return replace(self, spots=self.more, later=tuple(s.key for s in self.more if s.key not in mine), left=tuple(s for s in self.left if s.key not in most), more=())

    def lap_text(self, seconds=None, pace=1.):
        """一圈几处、几只、多久、在不在上限以内，没排进来的是哪几处。seconds 是实测的一圈，不给就照出发前的估计；pace 是实测比估计慢了几倍。"""
        time = self.busy_s * pace if seconds is None else seconds
        text = f"一圈 {len(self.spots)} 处 {sum(map(self.wanted, self.spots)):g} 只，{'大约' if seconds is None else '上一圈实测'} {clock(time)}"
        if self.lap < inf:
            text += f"，在 {clock(self.lap)}以内" if time <= self.lap else f"，超过了 {clock(self.lap)}"
        if not self.left:
            return text
        names = "、".join(f"{s.site}「{s.name}」" for s in self.left[:5]) + "等" * (len(self.left) > 5)
        why = f"一圈最多去 {self.most} 处，" if len(self.spots) >= self.most else f"{clock(self.lap)}里" if self.lap < inf else "不划算，"
        return f"{text}。另外 {len(self.left)} 处也去得了，{why}带不进去：{names}"

    def without(self, out):
        """先不去 out 里那几处（写的是 key），剩下的重新算预计。"""
        spots = tuple(s for s in self.spots if s.key not in out)
        if len(spots) == len(self.spots) and not self.later:
            return self
        left = tuple(sorted((*(s for s in self.spots if s.key in out), *self.left), key=lambda s: (-_worth(replace(s, members=_ours(s, self.want)), self.rates), s.key)))
        if set(out) == set(self.later):
            return replace(self, spots=spots, left=left, later=())       # 出发时就这么算的
        order = [replace(s, members=_ours(s, self.want)) for s in spots]
        return replace(self, spots=spots, later=(), left=left, forecast=forecast(order, self.rates, self.pace, swept=True))

    def wanted(self, spot):
        """这一处平均有几只是选的那几种。"""
        return sum(n for _, n in _ours(spot, self.want))

    def due(self, index, first=False, swept=False, line=None):
        """去这一处看一次，期望见到几只特殊奇波。给了 line 就只算这一系的。"""
        if first and swept:
            return 0.
        spot = self.spots[index]                            # 今天头一回去，混着的别的种类也是新的
        return sum(n * (self.rates.of(code, first) or 0.) for code, n in (spot.members if first else _ours(spot, self.want))
                   if (line is None or code in line.codes) and code not in self.want.late)

    def shares(self, spot):
        """这一处的几只，各系占几成。血条上不写名字，住在一起的只能照平均几只分。"""
        return [line.at(spot) / self.wanted(spot) for line in self.lines]

    def part(self, line):
        """这一系自己的预计。转一圈多久是大家一起的，它的每小时几只跟着整圈走。"""
        rounds = 3600. / self.forecast.loop_s
        rate = rounds * sum(n * (self.rates.of(code) or 0.) for s in self.spots for code, n in s.members if code in line.codes)
        mean = 3600. / rate if rate else inf
        return replace(self.forecast, mean_s=mean, p90_s=NINETY * mean, per_hour=rate, kills_per_hour=rounds * sum(map(line.at, self.spots)))


def build(spots, want, rates, *, region, pace=Pace(), start=None, keep_out=(), avoid=None, most=MOST, swept=False,
          gates=None, climb=True, easy=None, can_fight=attackable, pure=False, elsewhere=None, lap=LAP_S):
    """选群落、排顺序、算预计时间。start 是现在的位置（世界米），给了就从离得最近的一处开始；gates 见 tier_gates()，climb 是能不能为它们调高档位。
    lap 是一圈最多忙几秒：照估计超了的不排进来，每一系至少一处还是超的，挑最短的。
    easy 是多少级以下的打着不吃力：高一档只是更划算，那里的怪又不超过它，才往高调；None 就不为划算往高调。
    want.lines 里的每一系，只要有去得了的就至少去一处，剩下的名额给最划算的；一处都去不了的写进 absent，别的照样开。
    elsewhere 是那几系在别的图上的情形 {Line: {图: (几处, {缘故: 几处})}}，说去不了的时候一起说。pure：有不混着别的种类的，就只去不混的。"""
    here = [s for s in spots if s.region == region]
    want = replace(want, past=past(here, want.lines or (Line("", want.codes),), want.sites) if want.past is None else want.past)
    fit = partial(choose, rates=rates, keep_out=keep_out, avoid=avoid, can_fight=can_fight)
    looks, best = _looks(here, want, gates, climb, fit), None
    for now, kept, dropped, on, gone in looks if easy is not None else looks[:1]:
        if not (on if want.lines else kept):
            continue
        check_room(on, most)
        now = replace(now, lines=on, codes=tuple(code for line in on for code in line.codes)) if on else now
        some = sorted((replace(s, members=_ours(s, now)) for s in (_unmixed(kept, now) if pure and now.codes else kept)), key=lambda s: s.key)
        rate, tour, wide = _best(some, {s.key: _worth(s, rates) for s in some}, pace, max(1, most), on, lap)
        if best is None or rate > best[0] + abs(best[0]) * 1e-9 and all((s.level(now.tier) or inf) <= easy for s in tour):
            best = rate, tour, kept, (now, dropped, gone), some, wide
    _, tour, kept, (now, dropped, gone), some, wide = best or (0., [], [], (looks[-1][0], looks[-1][2], want.lines), [], [])
    absent = {line: {region: _apart(line, here, want, gates, climb, fit), **{name: found for name, found in (elsewhere or {}).get(line, {}).items() if name != region}}
              for line in gone}
    if not tour:
        raise ValueError(nowhere(absent) if want.lines else f"没有能去打的地方（{_counted(dropped) or '这张图上没有'}）")
    whole = {s.key: s for s in kept}
    begins = [(gates or {}).get(code, 1) for code in {code for s in tour for code, _ in s.members}]
    least = max([1, *(tier for tier in begins if tier <= now.tier)])
    first = min(range(len(tour)), key=lambda i: (dist(start, tour[i].where) if start else 0., tour[i].key))
    order = tuple(tour[first:] + tour[:first])
    at = wide.index(order[0])
    left = tuple(whole[s.key] for s in sorted(some, key=lambda s: -_worth(s, rates)) if s not in tour)
    return HuntPlan(region, now, tuple(whole[s.key] for s in order), pace, rates, forecast(order, rates, pace, swept=swept), dropped, least, min(begins), tuple(absent.items()),
                    lap=lap, most=max(1, most), left=left, more=tuple(whole[s.key] for s in wide[at:] + wide[:at]))


def check_room(lines, most):
    """处数比系数还少就不开，说清楚怎么改。哪怕有两系住在一处也照这个数算：好记，界面当场也算得出来。"""
    if len(lines) > MOST:
        raise ValueError(f"一张单子最多放 {MOST} 种，现在有 {len(lines)} 种：少选几种")
    if len(lines) > most:
        raise ValueError(f"最多去 {most} 处，放不下 {len(lines)} 种：处数调到 {len(lines)} 以上，或者少选几种")


def nowhere(absent):
    return f"没有能去打的地方。{said(absent)}"


def said(absent):
    """{哪一系: {图: (几处, {缘故: 几处})}} → 「苗鸡一系：新芽山谷没有，弗利斯城邦有 2 处能去；嘟噜：……」。"""
    return "；".join(f"{line.text}：{told(found)}" for line, found in absent.items())


def _unmixed(spots, want):
    """混着单子上没有的打不光，可能就不重生。一系一系地看：有不混的，就只去不混的。"""
    clean, keep = {s.key for s in spots if all(code in (*want.codes, *want.late) for code, _ in s.members)}, set()
    for line in want.lines or (Line("", want.codes),):
        mine = {s.key for s in spots if line.at(s)}
        keep |= mine & clean or mine
    return [s for s in spots if s.key in keep]


# ---- 从本机数据包转换 ----

def spots_from(rows, level_rows=()):
    """本机刷新点表（spawn_points.json 的格式）→ Spot。只收新芽山谷和弗利斯城邦。"""
    table = {}
    for row in level_rows:
        table.setdefault((row["groupid"], row["mapid"]), {})[row["difficultLv"]] = row["monsterLevel"]
    return [_spot(row, table) for row in rows if row["scene"] in SCENES and row["species"]]


def _spot(row, table):
    packs, appear = _packs(row)
    members, levels = Counter(), None
    for entry, n in packs:
        members[str(entry.get("pet") or f"敌人{entry.get('enemy')}")] += n
        own = _levels(entry.get("level_policy"), row["areas"], table, row["scene"])
        # 一群里等级不一样时按最高的算；有一只查不到就整群当查不到
        levels = own if levels is None else {t: max(levels[t], own[t]) for t in levels.keys() & own.keys()}
    names = "、".join(dict.fromkeys(e.get("name") or "" for e, _ in packs))
    where = re.sub(r"[(（][^)）]*[)）]|[\d\-~]+", "", row["area_name"] or "").strip()       # 「丰饶谷地2-3(50-55)」里的编号、等级不给用户看
    kind = {"boss": "首领", "quest": "任务"}.get(row["category"], "群落")
    quest = bool(row["appear"]["raw"] or row["disappear"]["raw"] or row["init_hidden"] or row["task_related"])
    seconds = row["refresh"].get("seconds")
    return Spot(f"{SCENES[row['scene']]}:{row['object']}", SCENES[row["scene"]], f"{names}（{where}）" if where else names,
                float(row["x"]), float(row["z"]), tuple(sorted(members.items())), float(seconds) if seconds else None,
                tuple(sorted((levels or {}).items())), not row["no_special"], kind, appear, quest,
                site="" if row.get("cluster") is None else f"群落{row['cluster']}")


def _packs(row):
    """这一处平均各有几只。固定群按摆放数平分；随机群先按昼夜和权重挑组，有任务后的那套就用那套。"""
    shown = row["display_count"] or (row["group"] or {}).get("display_count") or len(row["species"])
    if row["category"] != "random" or not row["random"]:
        share = shown / len(row["species"])
        time = (row["group"] or {}).get("appear_time") or "不限"
        return [(entry, share) for entry in row["species"]], "" if time == "不限" else time
    parts = row["random"]["after_condition"] or row["random"]["by_time"]
    times = {part["time"] for part in parts}
    out = []
    for part in parts:
        weight = 1. if len(times) == 1 or not part["time"] else .5
        for group in part["groups"]:
            rows = [e for e in row["species"] if e["group"] == group["group"]]
            rows = [e for e in rows if e["time"] == part["time"]] or rows
            packs = list({e["pack"]: e for e in rows}.values())
            out += [(e, weight * group["prob"] * shown / len(packs)) for e in packs]
    return out, {1: "白天", 2: "夜晚"}.get(next(iter(times)), "") if len(times) == 1 else ""


def _levels(policy, areas, table, scene):
    if not policy:
        return {}
    override = dict(part.split("#", 1) for part in (policy.get("area_param") or "").split("|") if "#" in part)
    group = next((override[str(area)] for area in areas if str(area) in override), policy.get("param"))
    return table.get((int(group), scene), {}) if group is not None else {}


def tier_gates(rows, region):
    """每种奇波最低从第几档开始「新增」（world_difficulty_city 的格式）。档位调得比它低，可能就不出现了。"""
    gates = {}
    for row in sorted(rows, key=lambda r: r["difficultLv"]):
        if SCENES.get(row["mapid"]) == region:
            for code in filter(None, (row.get("addPet") or "").split("|")):
                gates.setdefault(code, row["difficultLv"])
    return gates


def boss_circles(rows, region, learned=()):
    """首领领地 (x, z, 半径米)。learned 是飞行中实际碰到过的领地边界，取大的。"""
    out = []
    for row in rows:
        if row["category"] == "boss" and SCENES.get(row["scene"]) == region:
            radius = max(DEFAULT_M, ((row.get("group") or {}).get("domain_range") or 0.) + MARGIN_M)
            radius = max([radius, *(r for x, z, r in learned if dist((x, z), (row["x"], row["z"])) <= 30.)])
            out.append((float(row["x"]), float(row["z"]), float(radius)))
    return out


def merge(spots):
    """同一群里隔得近的几个刷新点并成一处：人站在旁边，它们本来就会一起围上来。分开算的话，打完这一处，下一处早就没有了，要白等一分钟。"""
    out, groups = [], {}
    for spot in sorted(spots, key=lambda s: s.key):
        if not spot.site or spot.kind != "群落" or not spot.special or not spot.respawn_s:
            out.append(spot)
            continue
        near = groups.setdefault((spot.region, spot.site, spot.appear, spot.quest), [])          # 做完主线才有的，不和一直都有的并成一处：没做完的人去了只有一半
        room = next((group for group in near if all(dist((spot.x, spot.z), (o.x, o.z)) <= GROUP_M for o in group)), None)
        room.append(spot) if room else near.append([spot])
    return out + [_joined(group) for near in groups.values() for group in near]


def _joined(group):
    if len(group) == 1:
        return group[0]
    members, first = Counter(), group[0]
    for spot in group:
        members.update(dict(spot.members))
    levels = [dict(spot.levels) for spot in group]
    both = set.intersection(*map(set, levels))               # 有一处查不到等级的那一档，整处都当查不到
    names = dict.fromkeys(name for spot in group for name in spot.name.partition("（")[0].split("、"))
    return replace(first, name="、".join(names) + "".join(first.name.partition("（")[1:]),
                   x=sum(s.x for s in group) / len(group), z=sum(s.z for s in group) / len(group), members=tuple(sorted(members.items())),
                   respawn_s=max(spot.respawn_s for spot in group), levels=tuple((t, max(row[t] for row in levels)) for t in sorted(both)),
                   stands=tuple(at for spot in group for at in spot.stands))


def with_stands(spots, table, data):
    """每只站在哪，取自官方站位表（snap.table_for）。表里没有的留空，落点就照刷新点写的坐标算。"""
    at = {}
    for row in table.rows if table is not None else ():
        at.setdefault(row["id"], []).extend((*data.world(x, y), height) for x, y, height in row["stand"])
    return [replace(spot, stands=tuple(at.get(int(spot.key.split(":")[1]), ()))) for spot in spots]


def with_ground(spots, data, *, shut=None, others=(), ports=(), ground=None, pace=Pace(), strangers=None, near=LAND_NEAR_M):
    """按本机地形给每一处挑落点（landing），顺便算最近的传送点多远。没有数据包就原样返回。shut(x, z) 说那里不许落，others 是这张图上所有奇波的站位。
    ports 是真能传过去的点（世界米）；没给才用资料里的落点，那里头有一大半其实传不了。
    ground 是 ExactGround：给了就连要爬多高也算好。平地上直着飞都没有先传送快的（照 pace 算），翻不翻山用不上，不算。
    strangers：单子外的都站在哪 [(x, z, …)]，给了才算从哪几处跑过来就行（stroll）。
    near：落点离最近一只至少多远；群落循环的给 BESIDE_M，那么近都没有平地的（水中间的一小块）再近一点也行。
    飞得进去的洞里的（caves.py），落点挑在走廊旁边；过来、过去要多久照走廊算。"""
    if data is None:
        return list(spots)
    out, others, dens = [], np.array([at[:2] for at in others], float).reshape(-1, 2), {}
    ports = [tuple(at[:2]) for at in ports] or [(p.x, p.z) for p in data.places]
    for spot in spots:
        stands = spot.stands or ((spot.x, spot.z, None),)
        cave = den_of(data, *stands[0])
        land, rough = landing(data, stands, near=near, shut=shut if cave is None else lambda x, z, cave=cave: bool(shut and shut(x, z)) or lane_to(data, cave, (x, z)) is None,
                              others=others, roof=inf if cave is None else DEN_ROOM_M)
        if land is None and cave is None and near < LAND_NEAR_M:
            land, rough = landing(data, stands, shut=shut, others=others, near=CLOSER_M)
        spot = replace(spot, land=land, rough=rough, cave=land is None and _roofed(data, stands))
        if cave is not None and land is not None:
            dens[spot.key] = cave, lane_to(data, cave, land)
            out.append(replace(spot, den=cave.name, **_den_port(data, *dens[spot.key], land, pace),
                               port_run=None if strangers is None or cave.boss_port is None else _run_s(data, data.world(*cave.boss_port.land), spot, None, den_off(data, cave), DEN_FAR_M)))
            continue
        port = min(ports, key=lambda at: dist(spot.where, at), default=None)
        out.append(spot if port is None else replace(spot, station=dist(spot.where, port), port_climb=climb(ground, port, spot.where) if ground else 0.,
                                                     port_run=None if strangers is None else _off_port_s(data, port, spot, shut)))
    if strangers is not None:
        out = _walks(out, data, shut, strangers, {spot.key: dens[spot.key][0] for spot in out if spot.key in dens})
    if ground is None:
        return out
    at, over = np.array([spot.where for spot in out], float).reshape(-1, 2), [[] for _ in out]
    first, second = np.triu_indices(len(out), 1)
    gaps, ported = np.hypot(*(at[first] - at[second]).T), np.array([_ported(spot, pace) for spot in out])
    den = np.array([spot.key in dens for spot in out], bool)
    used = np.flatnonzero((gaps / pace.fly_mps < np.maximum(ported[first], ported[second])) | den[first] | den[second])
    for k in used[np.argsort(gaps[used], kind="stable")][:PAIRS]:
        i, j = int(first[k]), int(second[k])
        inside = [(out[a], *dens[out[a].key]) for a in (i, j) if den[a]]
        more = _den_way(data, ground, inside, out[j if den[i] else i], pace) - gaps[k] / pace.fly_mps if inside else climb(ground, out[i].where, out[j].where)
        if more := round(float(more), 1):          # 升多少降多少，从哪头飞过去都一样
            over[i].append((out[j].key, more))
            over[j].append((out[i].key, more))
    return [replace(spot, climbs=tuple(rows)) for spot, rows in zip(out, over)]


def den_of(data, x, z, feet=None):
    """这里是哪个飞得进去的洞里面（世界米）。不是、手上的地形和洞那张表不是同一版的，是 None。"""
    if (version := getattr(data, "version", None)) is None:
        return None
    return caves.way_in(data.region, *data.pixel(x, z), feet, version)


def lane_to(data, cave, at):
    """洞里从走廊上最近的点能不能直着飞到这里：是第几个点，不行是 None。"""
    k = cave.nearest(*data.pixel(*at))
    x, y, feet = cave.nodes[k]
    return k if caves.free(data, data.world(x, y), at, feet) else None


def _den_port(data, cave, k, land, pace):
    """点首领图标直接传送进洞里，再照走廊飞过来：填进 station、port_climb 的两样。没有这样的首领，就当传送不到。"""
    if (port := cave.boss_port) is None:
        return dict(station=None)
    x, y, _ = cave.nodes[k]
    return dict(station=dist(land, data.world(x, y)), port_climb=cave.seconds(cave.path(cave.nearest(*port.land), k)))


def _den_way(data, ground, inside, other, pace):
    """两处里至少一处在洞里，从一处飞到另一处要多久。inside：在洞里的 [(哪一处, 哪个洞, 走廊第几个点)]，other：不在洞里的那一处。"""
    spot, cave, k = inside[0]
    near = lambda s, k: dist(s.where, data.world(*cave.nodes[k][:2])) / pace.fly_mps
    if len(inside) == 2 and inside[1][1] is cave:
        return near(spot, k) + cave.seconds(cave.path(k, inside[1][2])) + near(inside[1][0], inside[1][2])
    out = [(cave.seconds(cave.path(k, m)), data.world(*cave.nodes[m][:2])) for m in cave.mouths]
    return near(spot, k) + min(seconds + dist(at, other.where) / pace.fly_mps + climb(ground, at, other.where) for seconds, at in out)


def den_off(data, cave):
    """洞里跑着走，离首领至少这么远：[(x, z, 几米)]。主人来回走过五趟，最近二十六米，都没惊动它。"""
    return ((*data.world(*cave.boss), cave.boss_m - 2.),) if cave.boss else ()


def _run_s(data, here, spot, shut, avoid=(), most=RUN_FAR_M):
    """从 here 绕几步跑到这一处最近的一只那里要几秒；跑不过去、太远的是 None。"""
    goal = min((at[:2] for at in spot.stands or ((spot.x, spot.z),)), key=lambda at: dist(here, at))
    way = foot_lane.lane(data, here, goal, shut=shut, avoid=avoid, most=most)
    return round(foot_lane.length(here, way) / DASH_MPS + TURN_S, 1) if way else None


def _off_port_s(data, port, spot, shut):
    """传送到 port 以后，跑过去、贴着地骑过去要几秒，哪样快算哪样；都不行的是 None。"""
    run = _run_s(data, port, spot, shut)
    goal = min((at[:2] for at in spot.stands or ((spot.x, spot.z),)), key=lambda at: dist(port, at))
    if not skim.ON or not 1. < dist(port, goal) <= SKIM_M or (got := skim.lane(data, port, goal, shut=shut, avoid=(), most=1.3 * SKIM_M)) is None:
        return run
    return min(run or inf, round(SKIM_S + float(got[1][-1]) / SKIM_MPS, 1))


def _rides(spots, data, shut, dens, clock=time.monotonic) -> dict:
    """哪两处之间贴着地骑得过去、几米，近的先算。一对要在地形上找半秒到一秒多的路，几十处挤在一片的有上百对：最多算 RIDES_S 秒，剩下的当骑不过去，照旧飞。"""
    known, until = {}, clock() + RIDES_S
    pairs = [(gap, i, j) for i, spot in enumerate(spots) for j in range(i + 1, len(spots)) if dens.get(spot.key) is dens.get(spots[j].key)
             and (gap := _ends(spots[j], spot)[0]) <= SKIM_M] if skim.ON else []
    for _gap, i, j in sorted(pairs):
        if clock() > until:
            known[frozenset((spots[i].key, spots[j].key))] = None
            continue
        den = dens.get(spots[i].key)
        _ride(data, spots[j], spots[i], None if den is not None else shut, () if den is None else den_off(data, den), known)
    return known


def _walks(spots, data, shut, strangers, dens={}):
    """从哪一处打完，跑过去就到下一处。人打完站在哪说不准，从那一处离得最近的站位算起。"""
    def feet(spot):
        return spot.stands or ((spot.x, spot.z, None),)
    out, rides = [], _rides(spots, data, shut, dens)
    for spot in spots:
        rows = []
        for before in spots:
            den = dens.get(spot.key)
            if before is not spot and den is dens.get(before.key) and (ride := _ride(data, before, spot, None if den is not None else shut, () if den is None else den_off(data, den), rides)) is not None:
                rows.append((before.key, ride))
            if before is spot or dist((before.x, before.z), (spot.x, spot.z)) > (STROLL_M if den is None else DEN_FAR_M) + 2 * GROUP_M:
                continue
            here = min((at[:2] for at in feet(before)), key=lambda at: min(dist(at, to[:2]) for to in feet(spot)))
            if spot.key in dens or before.key in dens:          # 洞里的：同一个洞才跑得过去，绕开首领
                run = _run_s(data, here, spot, None, den_off(data, den), DEN_FAR_M) if den is not None and den is dens.get(before.key) else None
                rows += [(before.key, run)] if run is not None else []
            elif metres := stroll(data, here, feet(spot), shut, strangers):
                rows.append((before.key, round(metres / RUN_MPS + TURN_S, 1)))
            elif (run := _run_s(data, here, spot, shut)) is not None:
                rows.append((before.key, run))
        best = {}
        for key, seconds in rows:                   # 跑过去、骑过去，哪样快算哪样
            best[key] = min(seconds, best.get(key, inf))
        out.append(replace(spot, walks=tuple(best.items())) if best else spot)
    return out


def _ends(before, spot) -> tuple:
    """两处离得最近的一对站位：(几米, (这头, 那头))。"""
    return min(((dist(a[:2], b[:2]), (a[:2], b[:2])) for a in before.stands or ((before.x, before.z),) for b in spot.stands or ((spot.x, spot.z),)), key=lambda one: one[0])


def _ride(data, before, spot, shut, avoid, known):
    """从 before 打完，贴着地骑到 spot 要几秒，骑不过去的是 None。来回走同一条线，算过一头就不再算；known 记着算过的。"""
    if not skim.ON:
        return None
    gap, ends = _ends(before, spot)
    if not 1. < gap <= SKIM_M:
        return None
    pair = frozenset((before.key, spot.key))
    if pair not in known:
        got = skim.lane(data, *ends, shut=shut, avoid=avoid, most=1.3 * SKIM_M)
        known[pair] = None if got is None else float(got[1][-1])
    if (metres := known[pair]) is None:
        return None
    low, high = (data.surface.at(*at) or 0. for at in ends)
    return round(SKIM_S + metres / SKIM_MPS + max(0., high - low - .5 * metres) / CLIMB_MPS, 1)


def stroll(data, here, stands, shut, strangers, beside=0.):
    """从 here 跑过去就到得了这一群，不用上坐骑：头一个站位有几米，去不了是 0。飞一程光起落就要十几秒。
    隔着坎、隔着水上不去的不去；往下跳可以，没有摔落伤害。比 beside 远的，路要有一人宽，十二米内不能有单子外的奇波，免得卡住、半路惹上。"""
    gap = min(dist(here, at[:2]) for at in stands)
    way = posts(data, here, stands, shut=shut, edge=False, drop=True) if gap <= STROLL_M else ()
    if not way or gap <= beside:
        return gap or .1 if way else 0.
    there, far = way[0], dist(here, way[0])
    along = lambda at: max(0., min(1., sum((a - b) * (c - b) for a, b, c in zip(at, here, there)) / far ** 2))
    ux, uz = ((c - b) / far for b, c in zip(here, there))
    lane = [(here[0] + ux * m - uz * side, here[1] + uz * m + ux * side) for m in range(2, max(3, int(far) - 4)) for side in (-.7, .7)]          # 人有这么宽
    clear = _clear(data, lane) and all(dist(at[:2], [b + (c - b) * along(at) for b, c in zip(here, there)]) >= LAND_NEAR_M for at in strangers)
    return far if clear else 0.


def landing(data, stands, *, shut=None, step=2., others=(), here=None, near=LAND_NEAR_M, far=LAND_FAR_M, walk=True, roof=inf, keep=0., come=None):
    """这几只旁边最好的落点：(位置, 周围高低差)，没有合适的是 (None, inf)。给了 here 就只看这一点合不合适。

    离最近一只 near 到 far 米，脚下平、没有水，头顶没有东西。落地以后人只会直着走过去、不绕路，
    所以从落点到最近那只中间也不能有水、坎、墙。others 是旁边别的奇波站在哪：不落在它们头上，能远就远。
    come：从哪里飞过来，给了就尽量落在那一侧（TOWARD_M）。
    far：最远离它几米。walk=False：不用软件自己走过去的（用户来抓），中间隔着什么不管。roof：头顶这么高以内没有东西就行，洞里才给。keep：至少离 others 这么远。
    """
    stands = [(x, z) for x, z, feet in stands if feet is None or (data.surface.at(x, z) or 0.) - feet <= COVER_M]
    if not stands:
        return None, inf
    at = np.array(stands, float)
    axes = [np.arange(low - far, high + far + step, step) for low, high in zip(at.min(axis=0), at.max(axis=0))]
    spots = np.stack(np.meshgrid(*axes, indexing="ij"), axis=-1).reshape(-1, 2) if here is None else np.array([here[:2]], float)
    gaps = np.hypot(spots[:, None, 0] - at[None, :, 0], spots[:, None, 1] - at[None, :, 1])
    ring = (gaps.min(axis=1) >= near - (0. if here is None else HERE_M)) & (gaps.min(axis=1) <= far)
    spots, gaps = spots[ring], gaps[ring]
    if not len(spots):
        return None, inf
    gap, goal = gaps.min(axis=1), at[gaps.argmin(axis=1)]

    around = np.array([(i * 1.5, j * 1.5) for i in (-1, 0, 1) for j in (-1, 0, 1)])
    rough = _spread(data, (spots[:, None, :] + around[None, :, :]))
    # 一米一站走到它跟前，隔两站比一次高低：一米一格的地形图上，紧挨着的两站常落在同一格或者隔着一格，单看一站会忽陡忽平
    metres = np.arange(0., far)
    way = spots[:, None, :] + ((goal - spots) / gap[:, None])[:, None, :] * np.minimum(metres[None, :], gap[:, None])[:, :, None]
    heights = _heights(data, way)
    steep = np.abs(heights[:, 2:] - heights[:, :-2]).max(axis=1) / 2. if walk else np.zeros(len(spots))
    fit = np.isfinite(rough) & (steep <= STEEP)              # 途中有水、没有数据的，steep 是 nan，也过不了
    score = np.where(fit, rough + .5 * steep + (.05 if near >= LAND_NEAR_M else PER_M) * gap, inf)
    if come is not None:                                     # 飞过来的方向，和从落点走过去的方向差多少
        flown, on = spots - np.asarray(come[:2], float), goal - spots
        score = score + TOWARD_M * (1. - (flown * on).sum(axis=1) / np.maximum(1e-6, np.hypot(*flown.T) * np.hypot(*on.T)))
    if len(rest := _nearby(at, others, max(2 * LAND_FAR_M, far + keep))):
        clear = np.hypot(spots[:, None, 0] - rest[None, :, 0], spots[:, None, 1] - rest[None, :, 1]).min(axis=1)
        score = np.where(clear < max(HEADS_M, keep), inf, score + np.maximum(0., near - clear))
    tries = 0
    for i in np.argsort(score, kind="stable"):
        x, z = map(float, spots[i])
        if score[i] == inf or tries >= TRIES:
            break
        if shut is not None and shut(x, z):
            continue
        tries += 1
        if _open(data, (x, z), way[i][metres < gap[i] - CLEAR_M] if walk else (), roof):
            return (x, z), float(rough[i])
    return None, inf


def perches(data, stand, *, shut=None, others=(), wide=False, roof=False):
    """骑着停在哪几处投得到它：[(横, 竖, 人在多高)]，一个方向最多一处。上面一直到天都没有盖的才算（人是从上面降下来的，有树冠、石头盖着的多半停不进去），处处都有盖的只给一处试试。
    停偏几米也看得见它的排前面，再是离旁边那些（others）远的。wide：近处没有的，远到 WIDE_M 也行。roof：上面有盖的也算，人就在旁边、从侧面挪过去的才这样。一处都没有是空的；看不出中间挡没挡着的（没有碰撞体、没有地面）是 None。
    2026-12-27 实机四次都中的站位：平着离它 11 到 18 米、比它高 0 到 6 米。停在它头顶上的，名牌被准心和「100%」盖住，套着也认不出是它。"""
    x, z, feet = stand
    feet = data.surface.at(x, z) if feet is None else feet
    if data.solids is None or feet is None:
        return None
    rest = _nearby(np.array([[x, z]], float), others)
    rest, out = rest[np.hypot(rest[:, 0] - x, rest[:, 1] - z) > OWN_M], []
    for k in range(SIDES):
        way, best = radians(360. * k / SIDES), None          # best：((上面没盖, 停偏了也行), 离旁边多远, 站位)
        for flat in PERCH_M + WIDE_M * wide:
            at = x + flat * sin(way), z + flat * cos(way)
            alone = min(LONE_M, float(np.hypot(rest[:, 0] - at[0], rest[:, 1] - at[1]).min(initial=inf)))
            if alone < HEADS_M or best and best[0] == (True, True) and alone <= best[1] + 3. or shut is not None and shut(*at):
                continue
            for up in PERCH_UP:
                spot = *at, feet + up
                if degrees(atan2(up, flat)) > PERCH_DEG or not _throws(data, spot, (x, z, feet)):
                    continue
                rank = roof or _bare(data, *spot), _loose(data, spot, (x, z, feet))
                if best is None or rank > best[0] or rank == best[0] and alone > best[1] + 3.:
                    best = rank, alone, spot
                if rank == (True, True):
                    break
        if best:
            out.append(best)
    out.sort(key=lambda one: one[:2], reverse=True)
    return [spot for (bare, _), _, spot in out if bare] or [spot for *_, spot in out[:1]]


def _throws(data, spot, stand):
    """停在 spot（横、竖、人在多高）碰不着东西，又看得见站在 stand 的那只。"""
    return _hangs(data, *spot) and _sees(data, (*spot[:2], spot[2] + HAND_M), (*stand[:2], stand[2] + CHEST_M))


def _bare(data, x, z, high):
    """这么高往上，一直到天都没有东西盖着。"""
    return not any(top > high for dx, dz in AROUND for _, top in data.solids.intervals(x + dx, z + dz))


def _loose(data, spot, stand):
    """停下来会差几米：往八个方向各偏 OFF_BY_M，八处里至少七处照样投得到。"""
    missed = 0
    for k in range(8):
        way = radians(45. * k)
        missed += not _throws(data, (spot[0] + OFF_BY_M * sin(way), spot[1] + OFF_BY_M * cos(way), spot[2]), stand)
        if missed > 1:
            return False
    return True


def _hangs(data, x, z, high):
    """人悬在这么高，四周有没有碰着什么：脚底下空出两米多，头上空出 FULL_M。"""
    for dx, dz in AROUND:
        ground = data.surface.at(x + dx, z + dz)
        if ground is None or ground > high - CLEAR_M or any(top > high - CLEAR_M and low < high + FULL_M for low, top in data.solids.intervals(x + dx, z + dz)):
            return False
    return True


def drift(data, spot, way, far, shut=None):
    """悬在 spot（横、竖、人在多高）照 way（弧度）直着平挪，一米一看，最多挪几米：不碰着东西、不进不许去的地方。看不出有没有东西挡着的是 0。"""
    if data.solids is None:
        return 0.
    for n in range(1, ceil(far) + 1):
        at = spot[0] + min(n, far) * sin(way), spot[1] + min(n, far) * cos(way)
        if not _hangs(data, *at, spot[2]) or shut is not None and shut(*at):
            return n - 1.
    return float(far)


def open_low(data, at, way, far):
    """人有多高不知道的时候，从 at 照 way（弧度）平着挪 far 米行不行，往坏里算：这一路的地都不比脚下的高半米以上，没有任何东西比脚下的地高出来。"""
    if data.solids is None or (foot := data.surface.at(*at)) is None:
        return False
    for n in range(1, ceil(far) + 1):
        for dx, dz in AROUND:
            x, z = at[0] + n * sin(way) + dx, at[1] + n * cos(way) + dz
            ground = data.surface.at(x, z)
            if ground is None or ground > foot + .5 or any(top > foot + .5 for _, top in data.solids.intervals(x, z)):
                return False
    return True


def _sees(data, a, b):
    """从 a 直着看到 b（都是横、竖、高），中间没有地面、碰撞体挡着。半米一站。"""
    flat = dist(a[:2], b[:2])
    part = np.arange(1., max(1., flat - NOSE_M), .5) / max(flat, 1e-6)
    xs, zs, high = (p + (q - p) * part for p, q in zip(a, b))
    ground = data.surface.sample(xs, zs)
    return (bool(np.all(ground < high - GRAZE_M))           # 没有数据的地方是 nan，算挡着
            and not any(low < line + GRAZE_M and top > line - GRAZE_M for x, z, line in zip(xs.tolist(), zs.tolist(), high.tolist()) for low, top in data.solids.intervals(x, z)))


def _roofed(data, stands):
    """它们是不是在洞里：站的地方和四周六米，头顶几乎都有石头、地面盖着。"""
    def covered(x, z, feet):
        ground = data.surface.at(x, z)
        feet = ground if feet is None else feet
        return ground is not None and (ground - feet > COVER_M or data.solids is not None and any(low > feet + TALL_M for low, _ in data.solids.intervals(x, z)))
    around = [(0., 0.), *((ROOF_M * dx, ROOF_M * dz) for dx, dz in ((1., 0.), (.7, .7), (0., 1.), (-.7, .7), (-1., 0.), (-.7, -.7), (0., -1.), (.7, -.7)))]
    looks = [covered(x + dx, z + dz, feet) for x, z, feet in stands for dx, dz in around]
    return sum(looks) >= ROOFED * len(looks)


def posts(data, start, stands, *, shut=None, edge=True, drop=False, around=0., avoid=()):
    """人在 start，要依次走到哪几个站位、各看一圈，才看得全这一群：先去离正中最近的，再去还没看到的里面最近的。
    人只会直着走，中间有水、有坎、有东西挡着、经过不许去的地方的，不去。一个都走不到跟前的，走到离它最近、看得到它名牌的干地；edge=False 就不去。
    drop：往下的坎直接跳，不算挡着。around：直着走不到、绕几步（最多这么多米）走得到的也去，绕着走的时候离 avoid 里的远一点。"""
    here = tuple(start[:2])
    if not all(map(isfinite, here)):
        return []
    left = [tuple(at[:2]) for at in stands if all(map(isfinite, at[:2]))]
    out = []
    middle = [sum(axis) / len(left) for axis in zip(*left)]
    while left:
        near = sorted(left, key=lambda at: dist(at, here if out else middle))
        go = next((at for at in near if _walkable(data, here, at, shut, drop)), None)
        if go is None and around:
            go = next((at for at in near if foot_lane.lane(data, here, at, shut=shut, avoid=avoid, most=around)), None)
        if go is None and edge:
            go = next((spot for at in near if (spot := _short(data, here, at, shut)) is not None), None)
        if go is None:
            break
        here = go
        out.append(here)
        left = [at for at in left if dist(at, here) > SIGHT_M]
    return out


def _short(data, a, b, shut):
    """走不到 b 跟前（在水里、坎上）：从它那头一米一米往回退，退到走得到、又看得到它名牌的地方。没有是 None。"""
    gap = dist(a, b)
    for m in np.arange(gap - 1., max(gap - SIGHT_M, 0.), -1.):
        spot = tuple(float(p + (q - p) * m / gap) for p, q in zip(a, b))
        if _walkable(data, a, spot, shut):
            return spot
    return None


def _walkable(data, a, b, shut, drop=False):
    """从 a 直着走得到 b 旁边。一米一站，隔两站比一次高低，和 landing 里走过去那一段一样算。人已经站着的地方不查。drop：往下跳可以，只看上不上得去。"""
    gap = dist(a, b)
    if not isfinite(gap):
        return False
    if gap <= CLEAR_M:
        way = np.asarray([b], dtype=float)  # 脚下不用重查，选来站的地方仍要是干地
    else:
        way = np.array(a) + (np.array(b) - np.array(a)) * np.minimum(1., np.arange(CLEAR_M, gap + 2.) / gap)[:, None]
    heights = _heights(data, way)
    if not np.isfinite(heights).all():       # 不足三站时高差数组为空，也会有水面或缺失高度
        return False
    steps = heights[2:] - heights[:-2]
    return (bool(np.all((steps if drop else np.abs(steps)) <= 2. * STEEP)) and not (shut is not None and any(shut(x, z) for x, z in way.tolist()))
            and _clear(data, way[np.arange(len(way)) < gap - 2 * CLEAR_M]))


def flat(data, at):
    """脚边一米平不平、有没有水：挪半米会不会掉下去、踩进水里。"""
    turns = np.linspace(0., 2 * np.pi, 9)[:-1]
    ring = np.array(at[:2], float) + np.vstack([np.zeros(2), np.stack([np.sin(turns), np.cos(turns)], axis=1)])
    return bool(_spread(data, ring[None])[0] <= 2.)


def _nearby(at, others, reach=2 * LAND_FAR_M):
    """落点范围里可能碰上的别的奇波。"""
    rest = others if isinstance(others, np.ndarray) else np.array([stand[:2] for stand in others], float).reshape(-1, 2)
    inside = ((rest >= at.min(axis=0) - reach) & (rest <= at.max(axis=0) + reach)).all(axis=1)
    return rest[inside]


def _heights(data, places):
    """这些地方多高；水面上、没有数据的是 nan。"""
    flat = places.reshape(-1, 2)
    heights = data.surface.sample(flat[:, 0], flat[:, 1])
    heights[_wet(data, flat)] = np.nan
    return heights.reshape(places.shape[:-1])


def _spread(data, places):
    """每一组里最高和最低差多少，有一处不能落脚就是 inf。"""
    heights = _heights(data, places)
    spread = heights.max(axis=1) - heights.min(axis=1)
    return np.where(np.isnan(spread), inf, spread)


def _open(data, spot, way, roof=inf):
    """从天上（洞里是从 roof 米高）直着降到这里、再走过去，有没有树、柱子、墙挡着。地形图上只看得出宽的石头，窄的要查碰撞体。"""
    x, z = spot
    sides = ((0., 0.), (CLEAR_M, 0.), (-CLEAR_M, 0.), (0., CLEAR_M), (0., -CLEAR_M))
    return _clear(data, [(x + dx, z + dz) for dx, dz in sides], roof) and _clear(data, way)


def _clear(data, places, tall=TALL_M):
    """这些地方从地面往上 tall 米都没有东西挡着。"""
    def above(x, z):
        ground = data.surface.at(x, z)
        return ground is None or any(high > ground + STEP_M and low < ground + tall for low, high in data.solids.intervals(x, z))
    return data.solids is None or not any(above(x, z) for x, z in places)


def _wet(data, samples):
    grid = data.ground
    i = np.floor((samples[:, 0] - grid.x0) / grid.cell).astype(int)
    j = np.floor((samples[:, 1] - grid.z0) / grid.cell).astype(int)
    inside = (i >= 0) & (j >= 0) & (i < data.flags.shape[1]) & (j < data.flags.shape[0])
    wet = np.ones(len(samples), bool)       # 出了数据范围当水面，不落
    wet[inside] = (np.asarray(data.flags[j[inside], i[inside]]) & WATER) != 0
    return wet


# ---- 存进本机数据包 ----

@dataclass(frozen=True)
class Book:
    """一张图的群落资料。gates 见 tier_gates()。"""
    version: str
    spots: tuple
    gates: dict


def write(harvest, root=None):
    """解包产物 → hunt.json，返回文件路径。跑的时候只读它，不读解包目录。"""
    from tools.build_knowledge import Sources
    harvest = Path(harvest)
    rows, levels, city = (json.loads((harvest / name).read_bytes()) for name in (SPAWNS, LEVELS, CITY))
    version = Sources(harvest).version()
    path = Path(root or game_data.ROOT) / version / FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_suffix(".tmp")
    draft.write_text(json.dumps({"schema": SCHEMA, "version": version, "spots": [asdict(s) for s in spots_from(rows, levels["rows"])],
                                 "gates": {region: tier_gates(city["rows"], region) for region in SCENES.values()}},
                                ensure_ascii=False, separators=(",", ":")), encoding="utf-8", newline="\n")
    os.replace(draft, path)
    return path


@lru_cache(maxsize=2)
def _read(path, stamp):
    """读一次要几十毫秒，填单子的时候每选一种都要问，所以记着。stamp 是文件什么时候改过的：变了就重读。"""
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc["schema"] != SCHEMA:
        raise ValueError("不是这一版的格式")
    return {region: Book(str(doc["version"]), tuple(_spot_back(row) for row in doc["spots"] if row["region"] == region), dict(doc["gates"].get(region, {})))
            for region in MAPS}


def load(region, root=None):
    """这张图的群落资料，新版本优先；没有、坏了都返回 None。"""
    try:
        folders = sorted((p for p in Path(root or game_data.ROOT).iterdir() if p.name.isdigit()), key=lambda p: -int(p.name))
    except OSError:
        return None
    for folder in folders:
        try:
            return _read(folder / FILE, (folder / FILE).stat().st_mtime_ns)[region]
        except (OSError, ValueError, LookupError, TypeError, AttributeError):
            continue
    return None


def _spot_back(row):
    pairs = {name: tuple(map(tuple, row[name])) for name in ("members", "levels", "stands", "climbs", "timed", "walks") if name in row}
    return Spot(**{**row, **pairs, "land": None if row["land"] is None else tuple(row["land"])})


def main(argv=None):
    parser = argparse.ArgumentParser(description="从本机解包产物生成群落资料。只读解包产物，不读游戏目录，不联网。")
    parser.add_argument("--harvest", required=True, help="解包产物目录")
    parser.add_argument("--out", help="数据包目录，默认 user_data/game_data")
    args = parser.parse_args(argv)
    path = write(args.harvest, args.out)
    for region in SCENES.values():
        book = load(region, args.out)
        print(f"{region}：{len(book.spots)} 个刷新点，{sum(s.special and s.kind == '群落' for s in book.spots)} 个能刷特殊奇波，做完主线才有的 {sum(s.special and s.kind == '群落' and s.quest for s in book.spots)} 个")
    print(f"已写到 {path}，{path.stat().st_size / 1e3:.0f} KB")


if __name__ == "__main__":
    main()
