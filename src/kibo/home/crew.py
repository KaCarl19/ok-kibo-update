"""家园中枢里换奇波：照主人的走法，只换中枢里的那三十来只，谁去哪座让游戏自己派，不进建筑、不点「精确派驻」。

用法：gather() 把中枢和建筑列表看到的收成一份 Saved；Look(份, 资料, 认字, 认一块块的字).steps() 按工种筛名单、停鼠标读卡，把份填满；
choose(份, 资料) 出清单，每条写着撤谁、换谁、为什么。用户点了头，凭证和账本都用 dispatch 那一套，Swaps(清单, …).steps() 一条一条换。
会改家园的只有两下，各有一个出口：Swaps._out() 说得出 OUT（手册里点「－」撤下），Swaps._in() 说得出 IN（名单里点那只补上）。
成没成只信右上角的数字：格子先变，服务器后认，有时还画回去。约定和怎么退回见 docs/spec/home.md「在中枢里换」。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import cache
import json
import logging
from math import inf, log
from pathlib import Path
import re
import time
from types import SimpleNamespace

import cv2
import numpy as np

from . import read
from .dispatch import ASIDE, DONE, HOPS, HOT, KEPT, LOOK, MOVES as OTHER_MOVES, WAIT, Offer, Refused, Step, Walk, _Skip, _Stop, where as other_pages
from .read import HUB, LABOR, LIST, TINTS
from .yield_calc import SEEDS, applies

logger = logging.getLogger(__name__)
MOVES = OTHER_MOVES.with_name("crew_moves.json")        # 上一回换到哪了，跟着游戏号走
SHEET, OUT, IN, REST = "筛选窗", "撤下", "补上", "停着"          # 多认的一屏；两个会改家园的动作；鼠标停过去不点
ORDER = "耕作", "伐木", "采矿", "照料", "浇水"         # 主人 2026-12-26：种地、砍树、采矿最要紧。别的跟在后面
MAKES = "加工", "锻造"                # 没在做东西的时候，换谁都不多产
ENOUGH, ENOUGH_FARM = 1.05, 1.008     # 算下来多产这么多才换。主人看过一只能多 4.7% 的没换；种地的分换来的是种子，本来就涨得慢，他换的那一下只多 1.2%
FASTER = {"蓝": .03, "紫": .05, "金": .1}           # 天赋的颜色就是等级，游戏资料里每一种都是这三个数
HATCH = "促进孵化"                    # 减的是固定的秒数，家园资料里没收，照同色的算；只在孵蛋的地方有用
IN_HUB = "派驻中"
# 筛选窗里九行各在哪，左边一列、右边一列；行里空白的那一段量颜色：没勾是白的，勾了是深灰
ROWS = {name: (x, .356 + .0605 * r) for x, names in ((.48, ("燃火", "伐木", "耕作", "采矿", "锻造")), (.743, ("手工", "元素", "浇水", "照料"))) for r, name in enumerate(names)}
FUNNEL, UNSIFT, SURE, SHUT = (.304, .947), (.037, .947), (.748, .809), (.874, .236)
CARD = .372, .2, .652, .86            # 停鼠标出来的那张卡最多占这么一块
HAND_MINUS = -39.4, -29.3             # 手册里「－」圆钮离奇波正中多远
FOOT = .044                           # 名单里点台子，在奇波正中往下一点
# 每一样只许点这一块，出去了就停
ZONES = {"奇波管理": (.9, .86, .97, .93), "漏斗": (.28, .92, .33, .975), "取消筛选": (.02, .92, .055, .975), SHEET: (.3, .33, .78, .62),
         "确认": (.68, .78, .82, .84), "关掉": (.86, .21, .89, .26), "名单": (.02, .12, .315, .9), "手册": (.66, .29, .9, .86)}


# ---- 看到的 ----

@dataclass(frozen=True)
class Kibo:
    """一只。labors 是 ((工种, 分, 天赋的颜色), …)；talents 是卡上写的 ((工种, 天赋名), …)，没看过卡是空的，看了没认出来名字是 None。"""
    species: int | None
    name: str
    special: bool
    labors: tuple
    id: str                 # 「中枢第 3 只」，给人看的
    busy: str = ""
    talents: tuple = ()

    @property
    def key(self):
        return self.species, self.special, self.labors

    def at(self, labor):
        """(几分, 天赋的颜色)；不会这样活的是 (None, "")。"""
        return next(((score, tint) for key, score, tint in self.labors if key == labor), (None, ""))

    def talent(self, labor):
        return dict(self.talents).get(labor)

    def unread(self, labor):
        """有天赋，还没看过卡，不知道是哪一种。"""
        return bool(self.at(labor)[1]) and labor not in dict(self.talents)

    @property
    def clear(self):
        return self.species is not None and bool(self.labors) and all(None not in row for row in self.labors)

    @classmethod
    def load(cls, row):
        return cls(**row | {key: tuple(map(tuple, row[key])) for key in ("labors", "talents")})


@dataclass
class Saved:
    """看过的一份，存成 crew.json。"""
    at: str
    used: int                                           # 中枢里几只、几个名额
    room: int
    places: list                                        # 每个岗位一条：[建筑编号, 岗位, 这会儿换了人有没有用]
    held: list = field(default_factory=list)            # 精确派驻锁着的几座里是哪几种，一律不撤
    frozen: list = field(default_factory=list)          # 锁着、又没认出里面是谁的，那几样活整样不动
    kept: list = field(default_factory=list)            # 仓库里标了「别动」的是哪几种
    hub: list = field(default_factory=list)
    lists: dict = field(default_factory=dict)           # 工种 → 筛出来的前几行，分高的在前
    notes: list = field(default_factory=list)

    @classmethod
    def load(cls, row):
        return cls(**row | {"hub": list(map(Kibo.load, row["hub"])), "lists": {int(key): list(map(Kibo.load, rows)) for key, rows in row["lists"].items()}})

    def seats(self, labor, data, all=False):
        """这样活一共几个位置：[(建筑, 岗位), …]。all：连这会儿换了也没用的都算，数「不能少于几只」用。"""
        found = []
        for key, role, useful in self.places:
            kind = data.buildings[key]
            post = next(post for post in kind.posts if post.role == role)
            if labor in post.labors and (useful or all):
                found.append((kind, post))
        return found

    def order(self, data):
        """先排哪样活后排哪样。"""
        known = [labor for labor in data.labors if self.seats(labor, data, all=True)]
        return sorted(known, key=lambda labor: ORDER.index(data.labors[labor]) if data.labors[labor] in ORDER else len(ORDER))


class Broken(ValueError):
    """上次看到的读不出来，要重新看一遍。"""


def load(path):
    """上次看到的一份；没看过是 None。"""
    try:
        return Saved.load(json.loads(Path(path).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as error:
        raise Broken(str(error)) from error


def _kibo(worker, data, id):
    kind = data.species.get(worker.species)
    return Kibo(worker.species, kind.name if kind else "没认出来的一只", worker.special,
                tuple(sorted((labor, score, worker.tints.get(labor)) for labor, score in worker.labors.items())), id, worker.busy)


def gather(seen, data, at, kept=()):
    """read.plan_walk(…, inside=False) 看完的收成一份。中枢里有几只、每样活要几只，差一点都不敢排，抛 Refused。"""
    rows, broken = read._join([crew.hub for crew in seen.crews])
    cells = [cell for row in rows for cell in row if cell]
    used, room = next(((crew.used, crew.room) for crew in seen.crews if crew.used), (None, None))
    if not used or broken or len(cells) != used:
        raise Refused(f"家园中枢里的没看全（写着 {used or '几'} 只，看清 {len(cells)} 只），不敢照着排。请再看一遍。")
    tiles, _, cut = read._numbered(seen.lists)
    if not tiles or cut or any(n not in tiles or not tiles[n].whole for n in range(1, max(tiles, default=0) + 1)):
        raise Refused("家园的建筑列表没看全，不知道每样活要几只，不敢照着排。请再看一遍。")
    saved = Saved(at, used, room, [], kept=sorted(kept))
    if room and used < room:
        saved.notes.append(f"家园中枢能放 {room} 只，现在 {used} 只，还空着 {room - used} 个位置。软件只一只换一只，不会添：请你在「劳作管理」左边点一只补上。")
    saved.hub = [replace(_kibo(cell, data, f"中枢第 {n} 只"), busy=IN_HUB) for n, cell in enumerate(cells, 1)]
    for number, tile in sorted(tiles.items()):
        kinds = [data.buildings[key] for key in tile.kinds if key in data.buildings]          # 几座矿场共用一张图，干的活一样就行
        if not kinds or len({(post.role, post.labors) for kind in kinds for post in kind.posts}) != len(kinds[0].posts):
            raise Refused(f"家园里第 {number} 座没认出是什么建筑，不知道每样活要几只，不敢照着排。请再看一遍。")
        for post in kinds[0].posts:
            if post.labors and not post.many:
                saved.places.append([kinds[0].id, post.role, post.role not in MAKES or tile.state == "工作中"])
                if tile.locked and tile.species is None:
                    saved.frozen += post.labors
        if tile.locked and tile.species is not None:
            saved.held.append(tile.species)
    built = {key for key, *_ in saved.places}
    for kind in data.buildings.values():        # 耕作小屋、奇波牧场不在列表里，照家园等级当成造好了
        if kind.kind in ("耕作", "牧场") and kind.id not in built and any(unlock <= (seen.level or 999) for unlock, _ in kind.limit):
            saved.places += [[kind.id, post.role, True] for post in kind.posts if post.labors and not post.many]
    return saved


# ---- 挑人 ----

@dataclass(frozen=True)
class Swap:
    """换一只。building 是这一条的名字，账本、界面照它写。"""
    building: str
    labor: int
    labor_name: str
    out: Kibo
    into: Kibo
    why: str
    used: int               # 列清单的时候中枢里几只

    @property
    def id(self):
        return f"{self.labor}:{self.out.id}"

    @property
    def text(self):
        return f"{self.building}。{self.why}"


def _talent_names(data):
    names = {re.sub(r" \d+ 级$", "", bonus.name) for bonus in data.bonuses if bonus.source == "天赋"}
    return sorted(names | {HATCH, "小胃口的好帮手"}, key=len, reverse=True)


def _boost(one, labor, seat, data, trust):
    """这只的天赋在这个位置能快几成，用不上是 0。trust：没看过卡、卡上没认出来的，算有用。

    耕作的几个岗位在一座里，种植先锋挂在播种上，收获那只也照算：主人两只都要带种植先锋的。"""
    (kind, post), tint, name = seat, one.at(labor)[1], one.talent(labor)
    fits = (trust if name is None else post.role == "孵化" if name == HATCH else
            any(re.sub(r" \d+ 级$", "", bonus.name) == name and applies(bonus, SimpleNamespace(kind=kind), other.role)
                for bonus in data.bonuses if bonus.source == "天赋" for other in kind.posts if labor in other.labors))
    return FASTER[tint] if tint and fits else 0


def _worth(one, labor, seats, data, trust):
    """这只干这样活，出东西是没人时的几倍，取对数。去哪座是游戏派的，不看天赋，所以拿它进得去的几个位置平均；一个都进不去是负无穷。"""
    found = []
    for kind, post in seats:
        if one.species not in data.species or data.species[one.species].size in post.sizes:
            cut = data.curves[post.role].table[one.at(labor)[0] - 1] / 10000
            found.append((log(1 + cut) if post.role in SEEDS else -log(1 - cut)) - log(1 - _boost(one, labor, (kind, post), data, trust)))
    return sum(found) / len(found) if found else -inf


def kept(pets):
    """仓库里标了「别动」的是哪几种。家园里认不出是哪一只，只好按种类躲开。看家园、排单子、挑放生都照这一份。"""
    return sorted({pet.known("species") for pet in pets if pet.pinned} - {None})


def choose(saved, data, skip=(), ask=None, thin=None):
    """换哪几只：([Swap, …], [说明, …])。skip 是用户勾掉的（Swap.id），那一只照旧。

    每样活只看用得上的那几只：撤一只补一只，哪一换多产得最多就先换哪一换，多不到一定的就不动。撤下的那只会的别的活，也不许因此变差。
    ask 给一个空列表的，是还在看：比到没看过卡的就记进去，等看了再比。
    thin 给一个空字典的，记下哪几样活没比成、或者人不够：{工种: (缘故, 哪几只说不准该不该换上)}。挑放生要给这几样留人。
    """
    thin = {} if thin is None else thin
    hub, taken, gone, found = list(saved.hub), set(), set(), []
    idle, notes = [], list(saved.notes)
    trust = lambda one, key: one.busy == IN_HUB or ask is not None and one.unread(key)

    @cache
    def worth(one, key, all=False, loose=False):
        return _worth(one, key, saved.seats(key, data, all), data, loose or trust(one, key))

    def lean(key, why, ones=()):
        was, them = thin.get(key, (why, ()))
        thin[key] = was, (*them, *ones)

    def spares(old, one, seats, loose=False):
        """撤了 old 换上 one 行不行：old 进得去的它都进得去，old 会的别的活，用得上的那几只不比原来差、也不少。"""
        size, was = (data.species[pet.species].size for pet in (one, old))
        for key in (key for key, *_ in old.labors if key != labor):
            n = len(saved.seats(key, data, all=True))
            now, then = (sorted((worth(pet, key, True, loose) for pet in them if pet.at(key)[0]), reverse=True)[:n] for them in (hub, [one if pet is old else pet for pet in hub]))
            if len(then) < len(now) or sum(then) < sum(now) - 1e-9:
                return False
        return all(size in post.sizes for _, post in seats if was in post.sizes)

    for labor in saved.order(data):
        name, seats = data.labors[labor], saved.seats(labor, data)
        if not seats:
            idle.append(name)
            lean(labor, "这会儿都停着，没比过")
            continue
        if labor in saved.frozen:
            lean(labor, "有一座锁着精确派驻、没认出里面是谁")
            notes.append(f"{name}：有一座锁着精确派驻，没认出里面是谁，怕撤错，这样活没动。")
            continue
        if labor not in saved.lists:
            lean(labor, "名单没看成")
            if ask is None:
                notes.append(f"{name}：名单没看成，没动。")
            continue
        able = [one for one in hub if one.id not in taken and one.at(labor)[0]]
        top = sorted(able, key=lambda one: worth(one, labor), reverse=True)[:len(seats)]
        if len(top) < len(seats):
            lean(labor, f"要 {len(seats)} 只，中枢里只有 {len(top)} 只会")
            notes.append(f"{name}：要 {len(seats)} 只，中枢里只有 {len(top)} 只会。软件只一只换一只，不会添。")
        spare = max((one for one in able if one not in top and worth(one, labor) > -inf), key=lambda one: one.at(labor)[0], default=None)
        need = log(ENOUGH_FARM if any(post.role in SEEDS for _, post in seats) else ENOUGH)
        new, low, blind = set(), [], [one for one in top if one.at(labor)[1] and one.talent(labor) is None]

        def pairs(loose=False):
            """值得的换法：(撤谁, 换谁)，最划算的在前。loose：标了「别动」的、刚换上来的也比，没看到的天赋都当有用。只用来看有没有说不准的，不照它换。"""
            olds = [old for old in top if old.clear and old not in blind and old.species in data.species and old.species not in saved.held
                    and (loose or old.species not in saved.kept and old.id not in new) and f"{labor}:{old.id}" not in skip]
            ones = [one for one in saved.lists[labor] if not one.busy and one.clear and one.species in data.species and (loose or one.species not in saved.kept) and one.key not in gone
                    and one not in low and worth(one, labor, loose=loose) > -inf]
            rows = [(round(worth(one, labor, loose=loose) - worth(old, labor), 9), len(one.labors), old, one) for old in sorted(olds, key=hub.index) for one in ones]
            return ((old, one) for gain, _, old, one in sorted(rows, key=lambda row: row[:2], reverse=True) if gain >= need and spares(old, one, seats, loose))

        def swap():
            """最划算的一换：(撤谁, 换谁)。"""
            if ask is not None and (blank := next((one for one in top if one.unread(labor)), None)):      # 在岗的先都看过卡，才知道该撤谁
                ask.append((labor, blank))
                return None
            return next(pairs(), None)
        while hit := swap():
            old, one = hit
            was, now = (any(_boost(pet, labor, seat, data, trust(pet, labor)) for seat in seats) for pet in hit)
            if spare and spare.at(labor)[0] > one.at(labor)[0]:          # 游戏自己派人多半只看分（推的，没核对）：分更高的还闲在中枢里，换上来的轮不到
                if not low:
                    notes.append(f"{name}：名单上的{one.name}（{_said(one, labor, now)}）更合适，可是中枢里还有一只 {spare.at(labor)[0]} 分的{spare.name}，游戏多半先派它，换了也白换，没动。")
                low.append(one)
                continue
            if ask is not None and any(one.unread(key) for key, *_ in one.labors):
                ask.append((labor, one))
                break
            one = replace(one, busy=IN_HUB)
            found.append(Swap(f"{name}：撤下{old.name}，换上{one.name}", labor, name, old, replace(one, busy=""), _why(old, one, was, now, labor), saved.used))
            hub[hub.index(old)] = top[top.index(old)] = one
            gone.add(one.key)
            new.add(one.id)
        if ask:
            break
        if blind:
            lean(labor, "中枢里有的天赋没看到，没法比")
        if blind and ask is None:
            notes.append(f"{name}：{'、'.join(one.name for one in blind)}的天赋没看到，先没动它。")
        if ask is None:
            unseen, marked = [], []         # 名单上天赋没看到的；因为标了「别动」没比的
            for old, one in pairs(loose=True):
                if spare and spare.at(labor)[0] > one.at(labor)[0]:
                    continue
                if one.species in saved.kept or old.species in saved.kept:
                    marked.append(one)
                elif one.at(labor)[1] and one.talent(labor) is None:
                    unseen.append(one)
            if marked:
                lean(labor, "有一种标了「别动」，没比", list(dict.fromkeys(marked))[:len(seats)])
            if unseen:
                lean(labor, "名单上有的天赋没看到，没法比", dict.fromkeys(unseen))
                notes.append(f"{name}：名单上{'、'.join(dict.fromkeys(one.name for one in unseen))}的天赋没看到，说不准该不该换上，没动。")
        if len(saved.seats(labor, data, all=True)) > len(seats):
            lean(labor, "有几座这会儿停着，没比过")
        taken.update(one.id for one in top)
    if idle and ask is None:
        notes.append(f"{'、'.join(idle)}：这些建筑现在都没在做东西，换了也不多产，没动。")
    if saved.kept and ask is None:
        notes.append(f"{'、'.join(data.species[key].name for key in saved.kept if key in data.species)}：仓库里标过「别动」，家园里认不出是哪一只，这几种不撤也不换上。")
    return found, notes


def _said(one, labor, useful):
    """「73 分，金色天赋「种植先锋」」。"""
    score, tint = one.at(labor)
    name = one.talent(labor)
    talent = f"{tint}色天赋" + (f"「{name}」" if name else "")
    return f"{score} 分，" + ("没有天赋" if not tint else talent if useful else f"{talent}在这儿用不上")


def _why(old, new, was, now, labor):
    """was、now：两只的天赋各用上没有。"""
    gap, up = new.at(labor)[0] - old.at(labor)[0], TINTS.index(new.at(labor)[1] if now else "") - TINTS.index(old.at(labor)[1] if was else "")
    talent = ("天赋更好" if up > 0 else "天赋差一点" if up < 0 else "天赋一样好" if now else "天赋都用不上" if old.at(labor)[1] or new.at(labor)[1] else "都没有天赋")
    score = f"分高 {gap}" if gap > 0 else f"分低 {-gap}" if gap else "分一样"
    more = "，还多会一样" if len(new.labors) > len(old.labors) else ""
    return f"换上的 {_said(new, labor, now)}；撤下的 {_said(old, labor, was)}。{score}，{talent}{'，算下来还是多产' if gap < 0 or up < 0 else ''}{more}。"


# ---- 换到哪了 ----

def told(rows):
    """换到哪了，说给人听。点了撤下还没见到补上的，把当时停在哪原话写出来。"""
    done, hot = sum(row["state"] == DONE for row in rows), [row for row in rows if row["state"] == HOT]
    return (f"已经换好 {done} 只。" if done else "" if hot else "一只都没换。") + "".join(f"「{row['building']}」没换完：{row['why']}。" for row in hot)


def _last(path):
    try:
        saved = json.loads(Path(path or MOVES).read_text(encoding="utf-8"))
        return saved["at"], [row | {"into": Kibo.load(row["into"]), "out": Kibo.load(row["out"])} for row in saved["rows"]]
    except FileNotFoundError:
        return "", []
    except (OSError, ValueError, LookupError, TypeError):
        logger.warning("上一回中枢里换到哪了读不出来", exc_info=True)
        return "", []


def story(path=None):
    """上一回什么时候换的、换到哪了；没换过是空的。"""
    at, rows = _last(path)
    rest = sum(row["state"] in (WAIT, KEPT) for row in rows)
    return f"{at} 那一回，{told(rows)}" + (f"有 {rest} 只没换。" if rest else "") if rows else ""


def hole(saved, path=None):
    """上一回撤了一只、没见到补上：说清楚空着的是谁的位置。看过这一份以后只数对了的，是空的。"""
    at, rows = _last(path)
    row = next((row for row in rows if row["state"] == HOT), None)
    if row is None or saved.at > at and saved.used >= row["used"]:
        return ""
    return f"上一回没换完：{row['why']}。请你去「劳作管理」看一眼，右上角不到 {row['used']} 只的话，在左边点一下{row['out'].name}（{row['labor_name']} {row['out'].at(row['labor'])[0]} 分）补上，再看一遍家园。"


def undo(path=None, hole=""):
    """上一回换好的倒着换回去。没有是 None。没换完的那条不算：不知道现在是谁在里面，hole 写着要用户先补上谁。"""
    rows = [row for row in _last(path)[1][::-1] if row["state"] == DONE]
    return Offer(tuple(Swap(f"{row['labor_name']}：撤下{row['into'].name}，换回{row['out'].name}", row["labor"], row["labor_name"], replace(row["into"], busy=IN_HUB),
                            replace(row["out"], busy=""), "上一回换掉的，换回来。", row["used"]) for row in rows), (hole,) if hole else ()) if rows else None


def moved(saved, rows):
    """换好的几只写进看过的那一份：不然界面照着旧的，还会再劝他换一遍。"""
    for row in (row for row in rows if row["state"] == DONE):
        out, into = Kibo.load(row["out"]), Kibo.load(row["into"])
        spot = next((i for i, one in enumerate(saved.hub) if one.key == out.key), None)
        if spot is None:
            continue
        saved.hub[spot] = replace(into, id=saved.hub[spot].id, busy=IN_HUB)
        for them in saved.lists.values():
            for key, was, now in ((into.key, "", IN_HUB), (out.key, IN_HUB, "")):
                hit = next((i for i, one in enumerate(them) if one.key == key and one.busy == was), None)
                if hit is not None:
                    them[hit] = replace(them[hit], busy=now)
    return saved


# ---- 认这几屏 ----

@dataclass(frozen=True)
class Sheet:
    on: frozenset           # 勾着哪几样


def read_sheet(frame, ocr, icons=None):
    """筛选窗；不是、或者没看准是 None。勾着几样，要和上面写的「工种 n/9」一样。"""
    view = read._fit(frame, ocr, icons)
    if view is None or "筛选" not in view.ask(290, 256, 360, 292):
        return None
    on, count = set(), re.search(r"(\d)/9", view.ask(470, 310, 610, 344))
    for name, (x, y) in ROWS.items():
        left = 680 if x < .6 else 1180
        shade = np.median(view.image[round(y * 1080) - 6:round(y * 1080) + 6, left:left + 120].reshape(-1, 3), 0)
        if shade.max() < 110:
            on.add(name)
        elif shade.min() < 190:
            return None
    return Sheet(frozenset(on)) if count and int(count[1]) == len(on) else None


def where(frame, ocr, icons=None):
    """停在哪一屏。筛选窗后面还透着「劳作管理」四个字，要先认它。"""
    view = read._fit(frame, ocr, icons)
    if view is None:
        return None
    return SHEET if "筛选" in view.ask(290, 256, 360, 292) else other_pages(frame, ocr, icons)


def read_used(frame, ocr, icons=None):
    """手册右上角「32/32」前面那个数；看不清、不在这一屏是 None。"""
    view = read._open(frame, ocr, icons, LABOR)
    return view and read._full(view)[0]


def read_names(frame, ocr, icons=None):
    """左边筛出来的名单，从左到右、从上到下；没在筛是 None。"""
    view = read._open(frame, ocr, icons, LABOR)
    if view is None or "筛选中" not in view.ask(95, 1002, 420, 1042) or "筛选" in view.ask(290, 256, 360, 292):         # 后一句：筛选窗还盖在上面
        return None
    return tuple(cell for row in read._cells(view, read.BOX) for cell in row if cell)


def read_hand(frame, ocr, icons=None, only=()):
    """右边手册里的。only：只看这一格（Worker.at），撤之前最后核对用，快得多。"""
    view = read._open(frame, ocr, icons, LABOR)
    if view is None:
        return None
    side = read.HAND
    if only:
        low = only[1] * 1080 - side.centre[1]
        side = side._replace(x=only[0] * 1920 - side.centre[0], columns=1, top=low - 118, bottom=low + 20)
    return tuple(cell for row in read._cells(view, side) for cell in row if cell)


def has_minus(frame, at, ocr, icons=None):
    """手册里这一格左上角有没有「－」。高个子的耳朵会压住一点边，差一个像素就认不出，上下左右各让一个。"""
    view = read._fit(frame, ocr, icons)
    return view is not None and any(read._minus(view, at[0] * 1920 + HAND_MINUS[0] + dx, at[1] * 1080 + HAND_MINUS[1] + dy) for dx in (0, -1, 1) for dy in (0, -1, 1))


def read_card(frame, boxes, data):
    """停着鼠标出来的那张卡：{工种: (分, 天赋名)}，天赋没有、没认出来是 None。没有卡是空的。

    boxes(一块画面) 返回一块一块的字（work.Hands.boxes）。卡上会两样的，哪个工种排前面没有规律，照黑条上的字认。"""
    h, w = frame.shape[:2]
    part, k = frame[round(CARD[1] * h):round(CARD[3] * h), round(CARD[0] * w):round(CARD[2] * w)], 1440 / h
    rows = []
    for box in sorted(boxes(cv2.resize(part, None, fx=k, fy=k) if k > 1.05 else part), key=lambda box: box.y + box.height / 2):
        y = box.y + box.height / 2
        if rows and y - rows[-1][0] < 12:
            rows[-1][1].append(box)
        else:
            rows.append((y, [box]))
    names, found, labor = _talent_names(data), {}, None
    for line in ("".join(re.sub(r"\s", "", box.name) for box in sorted(row, key=lambda box: box.x)) for _, row in rows):
        head = re.search(r"工种[^一-鿿]*([一-鿿]{2})\D*(\d{1,3})$", line)
        labor = next((key for key, name in data.labors.items() if head and name == head[1]), None if head else labor)
        if head and labor:
            found[labor] = int(head[2]), None
        elif labor and found[labor][1] is None:
            talent = next((name for name in names if name in line), None) or (re.search(r"[一-鿿]{2,6}天性", line) or [None])[0]
            found[labor] = found[labor][0], talent
    return found


# ---- 走 ----

def _twins(one):
    """画面上分不开的几只是一样的。在不在中枢里分得开。"""
    return one.key, one.busy == IN_HUB


def _keys(cells):
    return [(cell.species, cell.busy, sorted(cell.labors.items(), key=str)) for cell in cells]


class _Labor(Walk):
    """看和换都要的几步：走到「劳作管理」、按工种筛、在名单和手册里找。"""
    zones = ZONES

    def __init__(self, offer, data, ocr, icons=None, path=None, may=lambda: True):
        super().__init__(offer, ocr, icons, path or MOVES, may)
        self.data = data

    def _where(self):
        return where(self.frame, self.ocr, self.icons)

    def _sheet(self):
        return read_sheet(self.frame, self.ocr, self.icons)

    def _names(self):
        return read_names(self.frame, self.ocr, self.icons)

    def _hand(self):
        return read_hand(self.frame, self.ocr, self.icons)

    def _used(self):
        return read_used(self.frame, self.ocr, self.icons)

    def _survey(self):
        for _ in range(8):
            page = yield from self._until(LOOK, self._where)
            if page == LABOR:
                return
            step, to = {HUB: (self._tap("奇波管理", read.INTO[LABOR]["at"], "打开奇波管理"), LABOR), SHEET: (self._tap("关掉", SHUT, "关掉筛选"), LABOR),
                        LIST: (Step("按键", "退回家园中枢", key="esc"), HUB)}.get(page) or HOPS.get(page) or (None, None)
            if step is None:
                raise self._lost("走不到「劳作管理」")
            yield from self._until(step, lambda to=to: self._where() == to, page)
        raise _Stop("走不到「劳作管理」，没有再动。", stay=True)

    def _to_list(self):
        """走完、中途停下，都把筛选取消掉，别留着。取消不掉不要紧，关了这一屏就没了。"""
        if self._where() == LABOR and self._names() is not None:
            yield from self._until(self._tap("取消筛选", UNSIFT, "取消筛选"), lambda: self._where() == LABOR and self._names() is None)

    def _filter(self, labor):
        """按一样活筛名单，返回看到的几行。确认之前核对只勾着这一样，筛完再核对名单上个个都会。"""
        name = self.data.labors[labor]
        if name not in ROWS:
            raise _Skip(f"筛选窗里没有「{name}」")
        if (yield from self._until(self._tap("漏斗", FUNNEL, f"筛出会{name}的"), self._sheet, LABOR)) is None:
            raise self._lost("没能打开筛选")
        for _ in range(12):
            sheet = yield from self._until(LOOK, self._sheet)
            if sheet is None:
                raise self._lost("筛选窗看不清")
            if sheet.on == {name}:
                break
            row = min(sheet.on - {name}, default=name)
            yield from self._until(self._tap(SHEET, ROWS[row], f"{'去掉' if row in sheet.on else '勾上'}{row}"),
                                   lambda was=sheet.on: (now := self._sheet()) and now.on != was and now)
        else:
            raise _Skip(f"筛选窗里勾不上「{name}」")
        yield from self._look(self._tap("确认", SURE, "确认筛选"))
        yield from self._look(ASIDE)
        them = yield from self._until(LOOK, lambda: self._sifted(labor), key=_keys)
        if not them:
            raise self._lost(f"筛完「{name}」，名单没看清")
        return them

    def _sifted(self, labor):
        them = self._names()
        return them if them and all(labor in cell.labors for cell in them if cell.labors) else None

    def _find(self, see, part, good, name):
        """往下拖、再往上拖着找，返回 (画面上的那一格)。拖了两次没动算到头。"""
        drag = read.DRAG[part]
        for a, b in (("at", "to"), ("to", "at")):
            step, last, still = LOOK, None, 0
            for _ in range(15):
                them = yield from self._until(step, see, key=_keys)
                if not them:
                    raise self._lost(f"{'名单' if part == '小屋' else '手册'}看不清")
                if hit := next(filter(good, them), None):
                    return hit
                still = still + 1 if last == _keys(them) else 0
                if still > 1:
                    break
                last, step = _keys(them), Step("拖", f"找{name}", drag[a], drag[b])
        raise _Skip(f"没找到{name}，或者没看清")

    def _same(self, one):
        """画面上的一格是不是清单上那只：种类、外观、每样活的分和天赋颜色都一样。"""
        return lambda cell: _kibo(cell, self.data, "").key == one.key


class Look(_Labor):
    """按工种筛名单，记下前几行；比到谁就停鼠标看谁的卡。只看，不撤不补。看到的直接填进 saved。"""

    def __init__(self, saved, data, ocr, boxes, icons=None):
        super().__init__(Offer(()), data, ocr, icons)
        self.saved, self.boxes = saved, boxes

    def steps(self):
        try:
            yield from self._survey()
            for labor in self.saved.order(self.data):
                if self.saved.seats(labor, self.data) and labor not in self.saved.frozen:
                    try:
                        yield from self._one(labor)
                    except _Skip as skip:
                        self.saved.lists.pop(labor, None)
                        self.saved.notes.append(f"{self.data.labors[labor]}：{skip}。")
            yield from self._to_list()
        except (_Skip, _Stop) as stop:
            self.end, self.stay = str(stop), getattr(stop, "stay", False)

    def _one(self, labor):
        name = self.data.labors[labor]
        them = yield from self._filter(labor)
        self.saved.lists[labor] = [_kibo(cell, self.data, f"筛「{name}」以后第 {n} 只") for n, cell in enumerate(them, 1)]
        self._learn({_twins(one): one.talents for rows in (self.saved.hub, *self.saved.lists.values()) for one in rows if one.talents})
        for _ in range(60):
            choose(self.saved, self.data, ask=(ask := []))
            ask = [one for key, one in ask if key == labor]
            if not ask:
                return
            self._learn({_twins(ask[0]): (yield from self._cards(them, ask[0])) or tuple((key, None) for key, _, tint in ask[0].labors if tint)})

    def _learn(self, known):
        for rows in (self.saved.hub, *self.saved.lists.values()):
            rows[:] = [replace(one, talents=known[_twins(one)]) if _twins(one) in known else one for one in rows]

    def _cards(self, them, one):
        """一模一样的有几只，每只的卡都看：真换的时候碰到哪只点哪只。天赋不一样、有一只没看成的，都算没看清。
        在岗的排在名单后面、头一屏没有的，去右边手册里找，停上去出的是同一张卡。"""
        same = self._same(one)
        spots = [(cell.at[0], cell.at[1] + FOOT) for cell in them if (cell.busy == IN_HUB) == (one.busy == IN_HUB) and same(cell)]
        if one.busy == IN_HUB and len(spots) < sum(_twins(other) == _twins(one) for other in self.saved.hub):
            try:
                yield from self._find(self._hand, "手册", same, one.name)
                spots = [cell.at for cell in self._hand() or () if same(cell)]
            except _Skip:
                return None
        found = set()
        for at in spots:
            found.add((yield from self._card(at, one)))
        return found.pop() if len(found) == 1 else None

    def _card(self, at, one):
        """鼠标停上去看卡。分和格子上的一样才是它的卡；上一只的卡要先挪开鼠标收掉，不然同分的会认成上一只的。没看成是 None。"""
        yield from self._look(ASIDE)
        want = {labor: score for labor, score, _ in one.labors}

        def see():
            card = read_card(self.frame, self.boxes, self.data)
            return card if {labor: score for labor, (score, _) in card.items()} == want else None
        card = yield from self._until(Step(REST, f"看{one.name}的天赋", at), see)
        yield from self._look(ASIDE)
        return card and tuple((labor, card[labor][1]) for labor, _, tint in one.labors if tint)


class Swaps(_Labor):
    """照点过头的清单一只一只换：先看好要补的在哪，再撤，数字少了一才补，数字回来了才算。补不上就把撤下来的放回去。"""

    def told(self):
        return told(self.book.rows)

    def _to_list(self):
        yield from super()._to_list()
        want = next((swap.used for swap in self.offer.moves), None)
        if self.pressed and self._where() == LABOR and not (yield from self._until(LOOK, lambda: self._used() == want)):
            raise _Stop(f"最后再看，中枢里不是原来的 {want} 只了，请你去「劳作管理」看一眼。", stay=True)

    def _one(self, i, swap):
        yield from self._filter(swap.labor)
        if not (yield from self._until(LOOK, lambda: self._used() == swap.used)):
            raise _Stop(f"家园中枢里现在不是列清单时的 {swap.used} 只，或者没看清，没有再动。请重新看一遍，再照新的清单换。")
        yield from self._find(self._names, "小屋", self._free(swap.into), swap.into.name)          # 先看好补谁，再撤：找不到就一下都不动
        yield from self._out(i, swap)
        try:
            yield from self._in(swap.into, swap.used)
        except _Skip as skip:
            self.book.mark(i, HOT, f"撤下了{swap.out.name}，{swap.into.name}没补上")
            try:
                yield from self._in(swap.out, swap.used)
            except _Skip:
                raise _Stop(f"{skip}，撤下来的{swap.out.name}也没能放回去，中枢里现在少一只。请你在「劳作管理」左边点一下它。", stay=True) from skip
            raise _Skip(f"{skip}，已经把{swap.out.name}放回去了") from skip
        self.book.mark(i, DONE)

    def _free(self, one):
        same = self._same(one)
        return lambda cell: not cell.busy and same(cell)

    def _out(self, i, swap):
        """撤下的唯一出口。点之前重新看一眼那一格：是它、有「－」、数字没变；先把「正在撤」写到盘上，写盘要是慢了就重新核。"""
        cell = yield from self._find(self._hand, "手册", self._same(swap.out), swap.out.name)
        if not self.since:
            raise _Stop("游戏画面停住了，没有再动。", stay=True)
        yield from self._look(Step("看", f"撤下{swap.out.name}"))
        for _ in range(6):
            yield from self._look()
            now = self._there(swap.out, cell.at)
            if not self.new or now is None or self._used() != swap.used:
                continue
            if not self.may():
                raise _Stop("你收回了同意，没有再动。")
            began = time.monotonic()
            if self.book.rows[i]["state"] != HOT:
                try:
                    self.book.mark(i, HOT, f"点了撤下{swap.out.name}，没看到撤成没有")
                except OSError as error:
                    self.book.rows[i].update(state=WAIT, why="")
                    raise _Stop("记不下要撤的是谁，没有动手。") from error
            if time.monotonic() - began < 1:
                break
        else:
            raise _Skip(f"要撤的时候，手册里的{swap.out.name}看不清")
        self.pressed.add(i)
        at = now.at[0] + HAND_MINUS[0] / 1920, now.at[1] + HAND_MINUS[1] / 1080
        gone = yield from self._until(replace(self._tap("手册", at, ""), act=OUT), lambda: self._used() == swap.used - 1)
        if not gone:
            if (yield from self._until(LOOK, lambda: self._there(swap.out, now.at))) and self._used() == swap.used:         # 格子已经空了、数字还是老的，是游戏还没回过来
                raise _Skip(f"点了撤下{swap.out.name}，它还在，多半正在干活，游戏不让撤")
            raise _Stop(f"点了撤下{swap.out.name}，看不清撤成没有，没有再动。请你去「劳作管理」看一眼。", stay=True)
        self.book.mark(i, HOT, f"撤下了{swap.out.name}，{swap.into.name}还没补上，中枢里少一只")

    def _there(self, one, at):
        """手册里这一格还是不是它，有没有「－」。"""
        cell = next(filter(self._same(one), read_hand(self.frame, self.ocr, self.icons, only=at) or ()), None)
        return cell if cell and has_minus(self.frame, cell.at, self.ocr, self.icons) else None

    def _in(self, one, want):
        """补上的唯一出口。只点名单里没有「－」的那一格：有「－」的已经在中枢里，再点就成了撤。没反应再点一次，满员时多点的那一下游戏只飘一句话。"""
        for _ in range(2):
            cell = yield from self._find(self._names, "小屋", self._free(one), one.name)
            at = cell.at[0], cell.at[1] + FOOT
            back = yield from self._until(replace(self._tap("名单", at, f"补上{one.name}"), act=IN), lambda: self._used() == want)
            if back:
                yield from self._look(ASIDE)
                there = yield from self._until(LOOK, lambda: next((now for now in self._names() or () if now.busy == IN_HUB and self._same(one)(now)
                                                                   and abs(now.at[0] - cell.at[0]) + abs(now.at[1] - cell.at[1]) < .02), None))
                if there:
                    return
                raise _Stop(f"数字回到 {want} 了，可是没看清补上的是不是{one.name}。没有再动，请你去「劳作管理」看一眼。", stay=True)
            if self._used() != want - 1:
                raise _Stop(f"点了{one.name}，看不清补上没有，没有再动。请你去「劳作管理」看一眼。", stay=True)
        raise _Skip(f"点了两下{one.name}，都没补上")
