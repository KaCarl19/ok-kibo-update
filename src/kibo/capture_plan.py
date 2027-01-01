"""自动星结的算盘：这张卡抓得住的机会、该用哪张、用掉了几张、这一回的清单和用户点的头。只做计算和记账，不看画面，也不动手。

机会照客户端还原出来的算式算；画面上写着成功率时一律以画面为准，两样都记进账里，以后好核对。
幻彩卡在任何设置下都不用。投卡只有一个出口 Purse.spend()：规矩从头查一遍、账先记到盘上，才许投。
算式要的数和卡面图样是本机的 user_data/game_data/<资源版本>/capture.json、capture_icons.npz，用下面这句从解包产物生成，不提交；别人的电脑靠随软件带的数据包：
    .venv/Scripts/python.exe -X utf8 -m src.kibo.capture_plan --harvest harvest
怎么接、有哪些规矩，见 docs/spec/capture.md。
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from secrets import token_hex

import cv2
import numpy as np

from . import account, catch_cards, catch_skips, game_data
from .capture_cards import BLUE, GOLD, KINDS, RAINBOW, TINTS, WHITE, forbidden_card
from .catch_cards import Picks
from .catch_skips import Skips
from .records import BEIJING, RESET_HOUR_BEIJING, game_day
from .species_index import SPECIES

logger = logging.getLogger(__name__)
PATH = game_data.ROOT.parent / "capture_log.jsonl"
RANKS = ("首领", "精英", "小怪")
FLOOR, HARDEST, TOP_LINK = .005, 310, 1.2           # 算式里的三个常数：最低的机会、最大的难度、连结力高出等级最多算几倍
NEAR = .03                                          # 两张卡的把握只差这么一点，就用便宜的那张
WORTH_HITTING = .15                                 # 把血打低能多出这么多把握，才值得先打
CAP, PER_DAY, EACH = "自动星结最高用到", "自动星结每天最多几张", "自动星结每只最多几张"      # 设置名，登记在任务的设置里
MOST_DAY, MOST_EACH = 50, 10                        # 用户把张数往上调，也到这里为止
NOT_WORTH = "不值得投"                               # choose() 说把握太小时，话里都有这几个字：群落循环靠它知道该调低世界等级再试（hunt_hands._throw）
TOO_STRONG = "等级太高"                              # 画面右边写着「等级过高」不让投的那一句里有（capture_view.SAID），也是调低了再试
ALL_USED = "在它身上已经用了"                          # Purse.left() 说这一只的张数用完了
TAKEN_BACK = "你刚去掉或者换过给它指定的卡，新的还没在清单上给你看过，这一趟不投它。"
RESULTS = ("caught", "escaped", "back", "fled", "unknown")      # 成了；投中没成；没碰到，卡退回来了；没成，它跑了；没看清


class Refused(Exception):
    """不许投。写的话直接给用户看。"""


# ---- 资料 ----

FILE, FACES, SCHEMA = "capture.json", "capture_icons.npz", 1
CAPTURE, PATCH, FOLDER, TABLES = "capture/capture.json", "gapfill/tables/capture/capture_patch.json", "capture/icons/cards/select_small", "tables/public/CN/tables"
PICTURES = {key: f"tex_battle_bg_card1_{face}" for key, face in (                  # 卡 → 选卡栏里的卡面
    ("1000001", 1), ("1000002", 2), ("1000007", 8), ("1000003", 3), ("1000008", 9), ("1000004", 4), ("1000006", 7), ("1000005", 5), ("1000009", 10),
    (RAINBOW, "starcolor"))}
_RANK_COLUMNS, _AREAS = {"首领": "boss", "精英": "elite", "小怪": "normal"}, {"100": "xysg", "101": "fls"}


@dataclass(frozen=True)
class Facts:
    """算机会要的数。列表都是第 1 到 7 档。"""
    version: str
    areas: dict                 # 图 → 卡 → 各档给这张卡加多少
    boost: dict                 # 卡 → 首领、精英、小怪 → 各档在同一只身上每多用一张，机会乘多少
    fade: dict                  # 首领、精英、小怪 → 等级比连结力高 1、2、3……级时，机会剩几成
    species: dict               # 奇波编号 → (难度系数, 血量系数)
    bosses: dict                # 首领的奇波编号 → 血要低到几成才能星结
    bodies: dict = field(default_factory=dict)      # 奇波编号 → [名牌比身子正中高几米, 身子多大]。以前生成的文件里没有


def _packs(root, name):
    """新版本在前。"""
    try:
        return [p / name for p in sorted((p for p in Path(root or game_data.ROOT).iterdir() if p.name.isdigit()), key=lambda p: -int(p.name))]
    except OSError:
        return []


def load(root=None):
    """没有、坏了都返回 None：没有算式也能投，只是要一张张选上看画面。"""
    for path in _packs(root, FILE):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            if doc.pop("schema") == SCHEMA:
                return Facts(**{**doc, "species": {code: tuple(row) for code, row in doc["species"].items()}})
        except (OSError, ValueError, LookupError, TypeError, AttributeError):
            continue
    return None


def faces(root=None):
    """卡 → 卡面图样。没有、缺了一种都返回 None：认不全就分不清幻彩卡，一张都不能投。"""
    for path in _packs(root, FACES):
        try:
            with np.load(path, allow_pickle=False) as pack:
                found = {key: pack[key] for key in PICTURES}
            if all(face.dtype == np.uint8 and face.ndim == 3 and face.shape[2] == 3 for face in found.values()):
                return found
        except (OSError, ValueError, LookupError, EOFError):
            continue
    return None


def _bodies(harvest):
    """名牌挂在哪根骨头上、再往上抬多少，表里都写着。脊背、胯就是身子正中；挂在头上的，再加上从头到身子正中那一段。"""
    pets, enemies, units = (json.loads((harvest / TABLES / f"{name}.json").read_bytes())["rows"] for name in ("pet", "enemy", "unit"))
    sizes, units, found = {row["id"]: row["size"] / 1e6 for row in pets}, {row["id"]: row for row in units}, {}
    for enemy in sorted(enemies, key=lambda row: row["enemyType"]):             # 首领、精英、小怪。同一种几样都有的，后面的盖掉前面的：野外的特殊奇波是小怪
        unit, size = units.get(enemy["unitId"], {}), sizes.get(enemy["petId"])
        place = (unit.get("bloodBarPos") or "").split("|")
        if size and len(place) == 5:
            found[str(enemy["petId"])] = [round(float(place[1]) + (float(place[4]) - size / 2 if unit["bloodBarNode"] == "Head" else 0), 2), round(size, 2)]
    return found


def write(harvest, root=None):
    """解包产物 → 两个文件，返回 capture.json 在哪。"""
    harvest = Path(harvest)
    capture, patch = (json.loads((harvest / name).read_bytes()) for name in (CAPTURE, PATCH))
    version = re.match(r"\d+", str(capture["resource_version"]))[0]
    cards = {str(row["item_id"]): row for row in capture["starlink_cards"]}
    for key, kind in KINDS.items():
        row = cards[key]
        if (row["name"]["zh-CN"], row["quality"], row["catch_value"]) != (kind.name, kind.tint, kind.power):
            raise ValueError(f"「{kind.name}」和 capture_cards.py 里写的对不上了，先改那张表")
    if set(cards) != set(PICTURES) or not cards[RAINBOW]["is_fixed"]:
        raise ValueError("星结卡的种类变了，先看清多出来的是什么卡，再改代码")
    mechanics, types = capture["catch_mechanics"], {row["card_type"]: key for key, row in cards.items() if key in KINDS}
    plus, bosses = defaultdict(list), {}
    for row in mechanics["pet_catchitem_world"]["rows"]:
        for area, n in row["areaPlus"].items():
            plus[_AREAS[area[:3]], types.get(row["type"]), row["worldDifficultyPlus"]].append(n)
    for row in mechanics["enemy_catch"]["rows"]:
        if row["enemy_type"] == 1 and row["catch_hp"] and row["pet_id"]:
            bosses[str(row["pet_id"])] = min(row["catch_hp"] / 10000, bosses.get(str(row["pet_id"]), 1.))
    doc = {"schema": SCHEMA, "version": version,
           "areas": {region: {key: [min(plus[region, key, tier]) for tier in range(1, 8)] for key in KINDS} for region in _AREAS.values()},
           "boost": {key: {rank: [up / 10000 if start == 1 else 1. for start, up in zip(cards[key]["pity"][column]["start_num"], cards[key]["pity"][column]["up_rate"])]
                           for rank, column in _RANK_COLUMNS.items()} for key in KINDS},
           "fade": {rank: [cut / 10000 for row in patch["catch_mechanics.level_decay"]["rows"] if (cut := row[column]["catch_decay"])]       # 后面全是零的不留
                    for rank, column in _RANK_COLUMNS.items()},
           "species": {str(row["id"]): (row["catch_modulus"], row["catch_radian_modulus"]) for row in capture["kibo_species"] if row["catchable"]},
           "bosses": bosses, "bodies": _bodies(harvest)}
    folder = Path(root or game_data.ROOT) / version
    folder.mkdir(parents=True, exist_ok=True)
    pictures = {key: _picture(harvest / FOLDER / f"{name}.png") for key, name in PICTURES.items()}
    draft = folder / "capture_icons.tmp.npz"
    np.savez_compressed(draft, **pictures)
    os.replace(draft, folder / FACES)
    draft = folder / "capture.tmp"
    draft.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")), encoding="utf-8", newline="\n")
    os.replace(draft, folder / FILE)
    return folder / FILE


def _picture(path):
    image = cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_UNCHANGED)
    return (image[..., :3] * (image[..., 3:] / 255.)).round().astype(np.uint8)


# ---- 机会 ----

@dataclass(frozen=True)
class Plus:
    """除了卡和奇波本身，还有什么影响机会。不知道的留着默认值，大多是往少里算。"""
    region: str = ""            # 哪张图、第几档，两样都知道才加得上那里的加成
    tier: int = 0
    link: int | None = None     # 连结力。不知道就当和奇波等级一样：可能算多，所以画面写的才作数
    survey: int = 1             # 这种奇波图鉴调查得多，难度减多少：调查第 1、3、5、7、9 级起是 1、6、11、16、21
    extra: int = 0              # 料理加的
    rank: str = "小怪"
    used: int = 0               # 这种卡在它身上已经用过几张


def chance(facts, card, code, level, hp=1., plus=Plus()):
    """用这种卡投中了，星结成功的机会，0 到 1。hp 是剩几成血。缺哪样算不了就返回 None，不编数。"""
    if facts is None or card not in KINDS or code not in facts.species or not level:
        return None
    ease, blood = facts.species[code]
    power = KINDS[card].power + plus.extra + (facts.areas[plus.region][card][plus.tier - 1] if plus.region in facts.areas and 1 <= plus.tier <= 7 else 0)
    hard = level + 1 + int(100 * hp * blood / 10000) - plus.survey
    if power > hard:
        p = max(FLOOR, 1 - (hard + level) / (2 * power))
    elif power < level:
        p = FLOOR * (1 - hard / HARDEST)
    else:
        p = (power - level) ** 2 / (2 * power * (hard - level) + 1) + FLOOR
    link, fade = level if plus.link is None else plus.link, facts.fade[plus.rank]
    behind = level - link
    p *= ease / 10000 * (min(link / level, TOP_LINK) if behind <= 0 else fade[behind - 1] if behind <= len(fade) else 0.)
    return min(1., min(1., p) * facts.boost[card][plus.rank][max(0, plus.tier - 1)] ** plus.used)


# ---- 挑哪张卡 ----

@dataclass(frozen=True)
class Rules:
    """用户的设置。前三样在界面上改。"""
    cap: int = BLUE             # 最高用到哪个颜色，TINTS 的下标
    per_day: int = 10
    each: int = 3               # 一只身上最多用几张
    enough: float = .8          # 一张有这么大的把握就算够用，不再换更好的
    least: float = .1           # 许可的里面最好的也不到这么多，就不值得投


def rules(config):
    """从任务的设置里读。没写、写坏了的按默认，张数写得再大也有个顶。"""
    config, plain = config or {}, Rules()
    count = lambda name, usual, most: min(most, max(0, config[name])) if type(config.get(name)) is int else usual
    return Rules(TINTS.index(config[CAP]) if config.get(CAP) in TINTS else plain.cap, count(PER_DAY, plain.per_day, MOST_DAY), count(EACH, plain.each, MOST_EACH))


@dataclass(frozen=True)
class Stock:
    """手上的一种卡。shown 是选上它、准心压住目标时画面写的成功率，worked 是照算式算的。"""
    key: str
    count: int
    shown: float | None = None
    worked: float | None = None

    @property
    def odds(self):
        return self.worked if self.shown is None else self.shown


@dataclass(frozen=True)
class Choice:
    do: str                     # throw 就用这张；look 先选上这张看画面写多少；weaken 先把血打低；leave 不投，交给用户
    why: str                    # 直接给用户看
    key: str = ""
    odds: float | None = None
    most: int = 0               # 最多投几张
    total: float = 0.           # 都投完，成一次的机会


def ran_out(key):
    return f"你给它指定的「{KINDS[key].name}」用完了，没有用别的卡顶替。"


def choose(stocks, rules, left, *, hp=None, line=1., special=True, softer=None, only=""):
    """从低到高，用把握够用的里面最便宜的一张；都不够就用许可的里面最好的；太渺茫就不投。看一眼画面、再问一次，直到说 throw 或者不投。
    太渺茫只照画面说：算式偏低（实机算 49% 的写着 75%），算出来不到，也先选上最好的那张看一眼。

    left 是还许用几张；line 是血低到几成才能星结，一般的奇波是 1；softer 是把血打低以后，许可的卡里最好的能有多大把握。
    特殊奇波不管怎样都不会叫人去打它。only 是用户给它指定的那种卡：只看这一种，不管最高用到哪种，没有了、没把握都不换别的。"""
    if only:
        stocks, rules = [s for s in stocks if s.key == only], replace(rules, cap=max(rules.cap, KINDS[only].tint))
    mine = sorted((s for s in stocks if s.count > 0 and s.key in KINDS), key=lambda s: KINDS[s.key].power)
    usable = [s for s in mine if KINDS[s.key].tint <= rules.cap]
    if left <= 0:
        return Choice("leave", "许用的张数用完了，不再投。")
    if only and not usable:
        return Choice("leave", ran_out(only))
    if not usable:
        return Choice("leave", f"只剩比{TINTS[rules.cap]}更好的卡，设置里没让用。" if mine else "没有能自动用的星结卡。幻彩卡从来不自动用。")
    if line < 1. and (hp is None or hp > line):
        if special:
            return Choice("leave", f"它要先打到只剩{_tenths(line)}血才能星结。它是特殊奇波，软件不动手打它，交给你。")
        return Choice("leave", "看不清它还剩多少血，先不投。") if hp is None else Choice("weaken", f"要先打到只剩{_tenths(line)}血才能星结，现在还有 {hp:.0%}。")
    best, why = None, ""
    for stock in usable:
        if stock.odds is None:
            return Choice("look", f"先选上「{KINDS[stock.key].name}」，看看画面上写的成功率。", stock.key)
        if stock.odds >= rules.enough:
            best, why = stock, "够用的里面，它最便宜。" if stock is not usable[0] else ""
            break
    if best is None:
        top = max(s.odds for s in usable)
        best, why = next(s for s in usable if s.odds >= top - NEAR), "你给它指定的就是这种卡。" if only else "许可的卡里没有更有把握的了。"
        if not special and softer is not None and softer - top >= WORTH_HITTING:
            return Choice("weaken", f"现在最多只有 {top:.0%} 的把握，把血打低能到 {softer:.0%} 左右，先打几下。")
        hope = max(usable, key=lambda s: (s.odds if s.worked is None else s.worked, KINDS[s.key].power))
        if top < rules.least and hope.shown is None:
            return Choice("look", f"算出来把握很小，先选上「{KINDS[hope.key].name}」，看看画面上写的成功率。", hope.key, hope.worked)
        if top < rules.least and only:
            return Choice("leave", f"你给它指定的「{KINDS[only].name}」只有 {top:.0%} 的把握，{NOT_WORTH}，也没有用别的卡顶替。")
        if top < rules.least:
            better = next((s for s in mine if KINDS[s.key].tint > rules.cap and (s.odds or 0) >= rules.least), None)
            return Choice("leave", f"许可的卡里最好的也只有 {top:.0%} 的把握，{NOT_WORTH}。"
                          + (f"把上限放宽到{TINTS[KINDS[better.key].tint]}，大约能到 {better.odds:.0%}。" if better else ""))
    most, name = min(left, best.count), f"「{KINDS[best.key].name}」"
    if best.shown is None:
        return Choice("look", f"先选上{name}，看看画面上写的成功率。算出来大约 {best.worked:.0%}。", best.key, best.worked, most)
    total = 1 - (1 - best.odds) ** most
    several = f"，平均要 {1 / best.odds:.1f} 张；最多投 {most} 张，加起来 {total:.0%}" if 0 < best.odds < .95 and most > 1 else ""
    return Choice("throw", f"用{name}，一张有 {best.odds:.0%} 的把握{several}。{why}", best.key, best.odds, most, total)


def by_tier(facts, code, levels, region, rules, plus=Plus(), only=""):
    """{第几档: 许用的卡里最好的一张有多大把握}，按满血算。levels 是群落资料里的 [[档, 等级], …]。only 是用户给它指定的那种卡，见 choose()。
    调高大世界档位，奇波的等级跟着涨，连结力不涨：高出 16 级，什么卡都抓不住。所以调之前先看这个。"""
    usable = [only] if only else [key for key, kind in KINDS.items() if kind.tint <= rules.cap]
    odds = {tier: [chance(facts, key, code, level, 1., replace(plus, region=region, tier=tier)) for key in usable] for tier, level in levels}
    return {tier: max(row) for tier, row in odds.items() if None not in row}


def weigh(facts, code, tiers, region, rules, now, high, plus=Plus(), only=""):
    """就在第 now 档抓，还是调到第 high 档再抓：(调高以后把握还够不够, 两边的好处坏处，一句话给用户看)。
    只拿来说话，不决定调不调（主人 2026-12-25）：这里算的比画面写的低，算不够的画面上常常够。
    tiers 是各档的 no、name、high（怪多少级）、potential（潜能最高到哪），channel/knowledge.world_tier 给的就是这样。"""
    rows, odds = {row["no"]: row for row in tiers}, by_tier(facts, code, [[row["no"], row["high"]] for row in tiers], region, rules, plus, only)
    if now not in rows or high not in rows:
        return False, ""

    def says(no):
        return f"第 {no} 档「{rows[no]['name']}」" + (f"抓，把握大约 {odds[no]:.0%}" if no in odds else "抓，把握算不出来") + f"，潜能最高到 {rows[no]['potential']}"
    return odds.get(high, 0.) >= rules.enough, f"就在{says(now)}；调到{says(high)}。"


def _tenths(line):
    return f"{line * 10:.0f} 成" if abs(line * 10 - round(line * 10)) < .01 else f" {line:.0%} "


# ---- 账 ----

class Book:
    """用卡的账，一行一件事，只往后添：投之前记一行，出了结果再记一行。断电、重开都照它数，所以记到盘上才算记了。"""
    _lock = threading.Lock()

    def __init__(self, path=None, clock=time.time):
        self.path, self.clock = Path(path or PATH), clock

    def _now(self):
        return datetime.fromtimestamp(self.clock(), BEIJING).strftime("%Y-%m-%d %H:%M:%S")

    def today(self):
        """今天（凌晨 4 点换日）用掉的，一张一条。没等到结果的也算用掉，没碰到、退回来的不算。
        读不出来抛 OSError：不知道用了几张，就不能当一张没用。"""
        since = f"{game_day(self._now())} {RESET_HOUR_BEIJING:02d}:00:00"
        return self._cards(lambda row, recent: row["at"] >= since)

    def nod(self, id):
        """给一张挂机单子点的头（list_cards.Nod）：(点头时写下的条件, 为什么作废了, 在它名下用掉的那几张)。没有这一个，条件是 None。照 today() 那样数，不分哪一天。"""
        given, over = None, ""

        def within(row, recent):
            nonlocal given, over
            if row["event"] == "over" and row.get("nod") == id:
                given, over = row.get("terms") or given, over or row.get("why", "")
            return given is not None
        cards = self._cards(within, lambda row: row.get("nod") == id, False)
        return given, over, cards

    def _cards(self, within, mine=lambda row: True, recent=True):
        """用掉的卡，一张一条，没碰到的不算。within(这一行, 上一行算不算) 说这一行在不在要数的那一段里，mine 说这张卡算不算它的，recent 是头一行以前算不算。"""
        found = {}
        try:
            lines = self.path.read_bytes().split(b"\n")
        except FileNotFoundError:
            return []
        for n, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                recent = within(row, recent)
                if row["event"] == "over":
                    found = {id: {**one, "target": ""} if _is_it(one.get("target"), row["target"]) else one for id, one in found.items()}
                elif row["event"] == "result":
                    if row["result"] == "back":
                        found.pop(row["id"], None)
                    elif row["id"] in found:
                        found[row["id"]] = {**found[row["id"]], "result": _how(row["result"], row.get("wrong"))}
                elif recent and mine(row):
                    found[row["id"]] = row
            except (ValueError, LookupError, TypeError):            # 断电写坏的半行：那一张多半已经投了，算在上一行那天
                if recent:
                    found[n] = {}
        return list(found.values())

    def used(self, target=None):
        """今天用掉几张；给了 target 就只数用在它身上的。"""
        return sum(target is None or row.get("target") == target for row in self.today())

    def begin(self, card, **facts):
        """要投了：记上，返回编号。存不上抛 OSError。"""
        id = f"{int(self.clock() * 1000)}-{token_hex(3)}"
        self._add(id=id, at=self._now(), event="throw", card=card, name=KINDS[card].name, **facts)
        return id

    def finish(self, id, result, **more):
        if result not in RESULTS:
            raise ValueError(f"没有「{result}」这种结果")
        self._add(id=id, at=self._now(), event="result", result=result, **more)

    def over(self, target):
        self._add(target=target, at=self._now(), event="over")

    def agreed(self, nod, terms):
        """给一张挂机单子点了头。借「处理完了」那种行来记：老版本读到，只当有一处没用过卡的处理完了，不会多算一张。"""
        self._add(target=f"list:{nod}", at=self._now(), event="over", nod=nod, terms=terms)

    def ended(self, nod, why):
        self._add(target=f"list:{nod}", at=self._now(), event="over", nod=nod, why=why)

    def _add(self, **row):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("ab+") as stream:
                size = stream.seek(0, os.SEEK_END)
                if size:
                    stream.seek(size - 1)
                    if stream.read(1) != b"\n":         # 上次断在半行上，另起一行
                        stream.write(b"\n")
                stream.write(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n")
                stream.flush()
                os.fsync(stream.fileno())

    def pairs(self):
        """画面写的和算出来的都有的那些，拿来核对算式。"""
        found = []
        for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines() if self.path.exists() else ():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and None not in (row.get("shown"), row.get("worked")):
                found.append(row)
        return found


# ---- 清单、凭证 ----

@dataclass(frozen=True)
class Offer:
    """这一回的清单：抓谁、用哪几种卡、最多几张、多大把握。用户照着它点头。"""
    who: str                    # 写给用户看的，「眼前这只异色猪古力」
    codes: tuple                # 只许抓这几种奇波；空的是不挑
    cards: tuple                # 许用的卡，从便宜到贵
    each: int
    most: int                   # 这一回一共最多几张
    odds: tuple = ()            # 和 cards 对着：一张大约多大把握，不知道是 None
    minutes: float = 30.        # 点了头以后，过这么久没开始就作废
    skips: Skips = Skips()      # 点头时看到的不抓的名单
    picks: Picks = Picks()      # 点头时看到的、指定用哪种卡的那几条。不并进 cards：那样别的奇波也能用上他只肯给这一种的好卡
    mimics: bool = False        # who 里写没写宝箱里开出来的特殊宝箱怪。没写的，跑到一半才选「特殊的就抓」也不许抓它
    account: str = ""           # 给哪个游戏号列的（account.at().tag），还没认出过号的是空的。两个号的张数正好一样，也不是同一张清单
    nod: object = None          # 照挂机单子上点的那一次头来的（list_cards.Nod）：每投一张都再问它还算不算。当面点的是 None

    @property
    def listed(self):
        """清单上写到的每一种卡，许用的加上指定的：手上有几张都要数，都选得上。哪一只能用哪种，投之前 Purse.spend() 照那一只查。"""
        return (*self.cards, *dict.fromkeys(row.card for row in self.picks.rows if row.card not in self.cards))

    def text(self):
        picks = f"{said}\n" if (said := self.picks.words()) else ""
        cards = "、".join(f"「{KINDS[key].name}」" + (f"（一张大约 {p:.0%}）" if p is not None else "") for key, p in zip(self.cards, self.odds))
        return (f"打算抓：{self.who}。\n用的卡：{cards}。从便宜的用起，够用就不用更好的。\n"
                f"每只最多 {self.each} 张，这一回一共最多 {self.most} 张。\n{picks}{self.skips.words()}\n星结卡用掉就没了，不能撤回。幻彩卡不会用。")


@dataclass(frozen=True)
class Target:
    """要抓的这一只。"""
    id: str                     # 这一回里认得出是同一只就行
    code: str = ""              # 奇波编号，没认出来是空的
    name: str = ""
    special: str = ""           # 异色、闪光……；空的是普通的


def _recognisable():
    """卡面图样在不在。别人的电脑上可能没带：分不清幻彩卡，一张都不能投，所以列清单、开跑之前就说，别等刷出特殊奇波才说。"""
    if faces() is None:
        raise Refused("本机没有星结卡的图样，分不清哪张是幻彩卡，软件投不了，出了特殊奇波只能叫你来抓。")


def offer(who, stocks, rules, book, *, codes=(), kibos=1, minutes=30., skips=None, picks=None, mimics=False):
    """列清单。stocks 填 None 是还没看过手上有什么卡。没有能用的卡、今天的用完了、分不清幻彩卡、两张单子有一张读不出来，抛 Refused，写着为什么。
    skips 是不抓的名单，picks 是指定用哪种卡的单子，不给就现读。mimics：who 里写了开出来的特殊宝箱怪。"""
    _recognisable()
    if (skips := catch_skips.load() if skips is None else skips).broken:
        raise Refused(catch_skips.UNREAD)
    if (picks := catch_cards.load() if picks is None else picks).broken:
        raise Refused(catch_cards.UNREAD)
    stocks = [Stock(key, MOST_DAY) for key in KINDS] if stocks is None else stocks
    mine = sorted((s for s in stocks if s.count > 0 and s.key in KINDS), key=lambda s: KINDS[s.key].power)
    usable = [s for s in mine if KINDS[s.key].tint <= rules.cap]
    if not usable:
        raise Refused(choose(stocks, rules, 1).why)
    left = rules.per_day - len(_today(book))
    most = min(rules.each * kibos, left, sum(s.count for s in usable))
    if most <= 0:
        raise Refused(_spent(rules) if left <= 0 else "设置里每只最多用 0 张，等于不用。")
    return Offer(who, tuple(codes), tuple(s.key for s in usable), min(rules.each, most), most, tuple(s.odds for s in usable), minutes, skips, picks, mimics, account.at().tag)


def _today(book):
    try:
        return book.today()
    except OSError as error:
        logger.warning("用卡的账读不出来：%s", error)
        raise Refused("用卡的账读不出来，不知道今天用了几张，先不投。") from error


def _how(result, wrong):
    """抓到的是旁边那只，另写成 wrong：卡用掉了，要抓的那只还在，不能当成换了一只。"""
    return "wrong" if wrong else result


def _on(target, rows, whole=False):
    """在它身上用掉几张。rows 照先后排好，一张一个 (用在谁身上, 结果, (几级, 哪一种特殊的))。抓到了、跑没了以后再出来的是另一只，从头数。
    同一处能有两只，编号一样：等级、种类对不上的那几张是用在另一只身上的，不跟着清。whole 是这条标记名下的几种都加起来。
    还没看清是哪一种就投了的（离得远，照标记投），账上只写着标记的编号：后来看清了是谁，那几张也是用在它身上的。"""
    bare, count = str(target).split("/")[0], defaultdict(int)
    for who, result, which in rows:
        if who in (target, bare) or whole and _is_it(who, target):
            count[who, which] = 0 if result in ("caught", "fled") else count[who, which] + 1
    return sum(count.values())


def _is_it(who, target):
    """记账用的编号后面可能还跟着是哪一种：「甲/500132」。"""
    return str(who).split("/")[0] == target


def _spent(rules):
    return f"到了每天 {rules.per_day} 张的上限，今天不再投。"


_tickets, _guard = {}, threading.Lock()             # 凭证 → (清单, 到什么时候作废, 哪个游戏号)，用掉的清单是 None。只放在内存里：软件重开过，就重新问


def agree(offer, clock=time.time):
    """本人在界面上看过清单、点了同意。返回一张只能用一次的凭证。凭证是看清单的那个号的：点头的时候已经换了号，用的时候照样不认。"""
    _only_the_interface()
    ticket = token_hex(8)
    with _guard:
        _tickets[ticket] = offer, clock() + 60 * offer.minutes, offer.account or account.at().tag
    return ticket


def _good(ticket, clock, book=None):
    if ticket not in _tickets:
        raise Refused("你还没看过这一回的用卡清单，先不投。")
    offer, until, who = _tickets[ticket]
    if offer is None:
        raise Refused("上次点的头已经用掉了，请重新看一遍用卡清单。")
    if clock() > until:
        raise Refused("清单是太久以前点的头，情况可能变了，请重新看一遍。")
    if who and account.at().tag != who:                 # 点头时还没认出过号的，不算换过
        raise Refused("清单是另一个游戏号的，先不投。请重新看一遍。")
    if offer.nod and (why := offer.nod.look(book, clock)[1]):
        raise Refused(why)
    return offer


def peek(ticket, clock=time.time):
    """这张凭证还能不能用，只看不取，返回清单。不能用抛 Refused，写着为什么。开跑之前先问它，凭证还在。"""
    _recognisable()
    with _guard:
        return _good(ticket, clock)


def on_list(ticket) -> bool:
    """这张凭证是不是照挂机单子上点的那一次头换来的。用掉了、收回了的说不出来，当不是。"""
    with _guard:
        return bool((_tickets.get(ticket) or (None,))[0] and _tickets[ticket][0].nod)


def withdraw(ticket):
    """还没用的收回来。"""
    _only_the_interface()
    with _guard:
        _tickets.pop(ticket, None)


def _only_the_interface():
    """任务、AI 通道都在别的线程里跑，它们不能替人点头（consent.py 也是这样）。"""
    if threading.current_thread() is not threading.main_thread():
        raise PermissionError("只有本人在界面上点了，才能用星结卡")


class Purse:
    """这一回的卡包，拿凭证换，一张凭证换一次。任务里投卡之前一律问它。"""

    def __init__(self, ticket, rules, book=None, clock=time.time, skips=catch_skips.load, picks=catch_cards.load):
        """rules 是个函数，每投一张都重新问：用户中途调低了，马上算数；调高了，也不超过清单上写的。
        skips 也是，读不抓的名单：中途多点一种马上算数；去掉的，点头时在名单上的这一回照样不抓。
        picks 也是，读指定用哪种卡的单子，见 named()。
        照挂机单子上那一次头来的，最高用到哪种、一只几张照点头时写的，见 list_cards.Nod.rules()。"""
        with _guard:
            self.offer = _good(ticket, clock, book)
            _tickets[ticket] = None, 0., ""
        self.nod, self.clock = self.offer.nod, clock
        self.rules = (lambda: self.nod.rules(rules())) if self.nod else rules
        self.skips, self.picks, self.book, self.spent = skips, picks, book or Book(), {}       # spent：这一回用掉的，编号 → (用在谁身上, 结果, (几级, 哪一种特殊的))
        self.held = None                            # 上次在星结界面里亲眼看到手上有哪几种卡，还没看过是 None
        self.counts = {}                            # 那时候各有几张；没点过头的只记个有

    def off(self) -> str:
        """挂机单子上点的那一次头作废了没有，写为什么。不翻账本，瞄着的时候一眼问一次也行。当面点的总是空串。"""
        return self.nod.off(self.clock) if self.nod else ""

    def left(self, target, whole=False):
        """在这一只身上还能用几张。返回 (张数, 用完了是因为哪一条)。今天的、它身上的都照账数，重开过也不会忘。
        whole：还没飞过去、不知道它是哪一种的，这条标记名下的都算。
        账到凌晨 4 点换日，它身上用过几张却不能清零，所以和这一回自己记的比，取多的。"""
        rules, listed, gone, under = self.rules(), math.inf, "", []
        each = min(self.offer.each, rules.each)
        if self.nod:                                # 一张单子前后换过好几个卡包，别处用掉的、软件重开以前用掉的都在账上
            listed, gone, under = self.nod.look(self.book, self.clock)
        try:
            today = _today(self.book)
        except Refused as error:
            return 0, str(error)
        booked = lambda rows: _on(target, [(row.get("target"), row.get("result"), (row.get("level"), row.get("special"))) for row in rows], whole)
        on_it = max(booked(today), booked(under), _on(target, self.spent.values(), whole))
        n, why = min((listed, gone), (rules.per_day - len(today), _spent(rules)), (each - on_it, f"{ALL_USED} {on_it} 张，每只最多 {each} 张。"),
                     (self.offer.most - len(self.spent), f"这一回说好最多 {self.offer.most} 张，用完了。"), key=lambda limit: limit[0])
        return max(0, n), "" if n > 0 else why

    def spared(self, code, kinds=()) -> str:
        """用户点过名不抓的，返回为什么，没点过是空串。kinds 是它可能是哪几种（catch_skips.could_be），看不清的不给。"""
        return (self.offer.skips | self.skips()).why(code, kinds)

    def named(self, code, kinds=()):
        """用户给它指定的是哪种卡：(卡, 为什么先不能投)。两样都空的是没有指定，照平常的规矩挑。
        只认点头时看过的那几条：后来加的、换上的没给他看过，不算。去掉的、换掉的马上不用了，也不退回去用别的卡：说不准他想怎样，留给他。"""
        now = self.picks()
        if now.broken:
            return "", catch_cards.UNREAD
        rows = self.offer.picks.rows_for(code, kinds)
        if any(row and row not in now.rows for row in rows):
            return "", TAKEN_BACK
        cards = {row.card if row else "" for row in rows}
        if len(cards) > 1:
            return "", f"没看清它是哪一种{'特殊' if code in SPECIES else ''}奇波，不知道该用你指定的哪种卡，没有投。"
        return cards.pop(), ""

    def saw(self, stock):
        """手上各有几张，亲眼看过、数过的：{卡: 张数}。"""
        self.held, self.counts = {key for key, n in stock.items() if n}, dict(stock)

    def hopeless(self, code) -> str:
        """还没飞过去就知道投不了的，返回为什么。code 空的是不知道那里住着谁。有一种可能还投得了、说不准的，都是空串：去看了才知道。"""
        now, cap = self.picks(), self.rules().cap
        if now.broken:
            return catch_cards.UNREAD

        def why(row):
            if row and row not in now.rows:
                return TAKEN_BACK
            if self.held is None or (row.card in self.held if row else any(key in self.held and KINDS[key].tint <= cap for key in self.offer.cards)):
                return ""
            return ran_out(row.card) if row else "许用的星结卡都用完了。"
        whys = {why(row) for row in self.offer.picks.rows_for(code)}
        return "" if "" in whys else whys.pop() if len(whys) == 1 else "它能用的星结卡，手上都没有了。"

    def spend(self, key, target, shown, *, kinds=(), seems=None, **facts):
        """许不许投这一张。许就先记账，返回这一张的编号；不许就抛 Refused。facts 是一起记下来的：算出来多少、几级、剩几成血。
        kinds 是它可能是哪几种，拿来比不抓的名单；seems 是挑指定的卡时当它是哪几种，可以比 kinds 认得宽，不给就照 kinds。"""
        rules, why, (named, vague) = self.rules(), "", self.named(target.code, kinds if seems is None else seems) if target.special else ("", "")
        cards = (named,) if named else self.offer.listed if vague else self.offer.cards             # vague：该用哪种说不准，下面另说
        if key not in KINDS or forbidden_card(key):
            why = "认不出这是什么卡，或者它是幻彩卡，不投。"
        elif key not in cards or self.offer.codes and target.code not in self.offer.codes:
            why = "这张卡或者这只奇波不在你点过头的清单上，不投。"
        elif not (named or vague) and not WHITE <= KINDS[key].tint <= min(rules.cap, GOLD):
            why = f"设置里最高只让用到{TINTS[rules.cap]}，不投。"
        elif type(shown) not in (int, float) or not 0 <= shown <= 1:
            why = "没看清成功率，不投。"
        elif self.nod and not target.special:
            why = "单子上点的头只管特殊奇波，普通的不投。"
        if not target.special and self.picks().broken:          # 界面上说的是「一张都不投」，普通的也算
            why = catch_cards.UNREAD
        whole = not target.code                     # 离得远、照标记投的，不知道是哪一种：头一回看清名字投过的那几张，多半也是它（2026-12-30 审查：每只 3 张，一只身上用了 5 张）
        if why := why or self.left(target.id, whole)[1] or target.special and self.spared(target.code, kinds) or vague:
            raise Refused(why)
        if kinds:
            facts["kinds"] = list(kinds)
        if self.nod:
            facts["nod"] = self.nod.id
        try:
            id = self.book.begin(key, target=target.id, code=target.code, kibo=target.name, special=target.special, shown=shown, **facts)
        except OSError as error:
            logger.warning("用卡的账记不上：%s", error)
            raise Refused("用卡的账记不上，先不投。") from error
        self.spent[id] = target.id, "", (facts.get("level"), target.special)
        return id

    def settle(self, id, result, **more):
        """这一张怎么样了。没碰到、退回来的不占张数。记不上也不要紧：没有结果的那张算用掉了。"""
        if result == "back":
            self.spent.pop(id, None)
        elif id in self.spent:
            who, _, which = self.spent[id]
            self.spent[id] = who, _how(result, more.get("wrong")), which
        try:
            self.book.finish(id, result, **more)
        except OSError as error:
            logger.warning("这张卡的结果记不上：%s", error)

    def over(self, target):
        """用户说它处理完了：同一处以后再出来的是另一只，从头数；今天一共用掉几张照旧。记不上就照旧算，只会少投，不会多投。"""
        try:
            self.book.over(target)
        except OSError as error:
            logger.warning("用卡的账记不上：%s", error)
            return
        self.spent = {id: ("" if _is_it(who, target) else who, *more) for id, (who, *more) in self.spent.items()}


def main(argv=None):
    parser = argparse.ArgumentParser(description="从本机解包产物生成星结资料；或者核对算式。只读解包产物，不读游戏目录，不联网。")
    parser.add_argument("--harvest", help="解包产物目录")
    parser.add_argument("--out", help="数据包目录，默认 user_data/game_data")
    args = parser.parse_args(argv)
    if args.harvest:
        path = write(args.harvest, args.out)
        facts = load(args.out)
        print(f"已写到 {path}：{len(facts.species)} 种奇波、{len(facts.bosses)} 种首领；卡面 {len(faces(args.out))} 张在 {FACES}")
    pairs = Book().pairs()
    print(f"账上有 {len(pairs)} 张同时记了画面写的和算出来的")
    for row in pairs:
        print(f"{row['at']}  {row['name']}  画面 {row['shown']:.1%}  算的 {row['worked']:.1%}  " + "  ".join(f"{k} {row[k]}" for k in ("kibo", "level", "link", "hp") if k in row))


if __name__ == "__main__":
    main()
