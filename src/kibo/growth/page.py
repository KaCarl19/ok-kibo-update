"""配队养成那一页一次要算的全部：养成方案、今天刷什么、推荐队伍、奇波和因子的卡片。界面放在后台线程里叫 Packs.work。

只读文件：本机资料、读游戏的作业存下来的 now.json 和名册、奇波仓库的清单。缺哪一样，靠它的那几样就空着，由界面说清缺什么。
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections import namedtuple
from contextlib import closing
from dataclasses import dataclass, field, replace
from pathlib import Path

from src.kibo.battle import data as battle, roster as rosters
from src.kibo.petbox import data as pet_facts, store as boxes

from . import fights, today
from .data import NoData, Unknown, open_data
from .mine import Mine

NOW = Path(__file__).resolve().parents[3] / "user_data" / "growth" / "now.json"        # channel/work.py 的 GROWTH_FILE，那边带着识图库，这里不拉进来
Near = namedtuple("Near", "name id")          # 今天要刷的一个副本，和它在配队这边是哪一关
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Pet:
    """一个角色的奇波和因子。推荐全照搬游戏自己的，没有比过伤害。"""
    hero: str
    has: tuple = ()             # 带着的：(名字, 等级)
    wish: tuple = ()            # 游戏推荐他带哪几只
    gap: int = 0                # 带着的比要练到的低几级
    of: str = ""                # 下面的因子说的是哪一只
    factors: tuple = ()         # ((哪一档, (因子, …)), …)，好的在前
    fruit: tuple = ()           # 因子从哪来
    boxed: tuple = ()           # 仓库里有的：((名字, 第几间, 第几格, 几级), …)


@dataclass(frozen=True)
class Made:
    growth: bool = False                # 有没有养成资料
    battle: bool = False                # 有没有战斗资料
    sheet: today.Sheet | None = None
    heroes: tuple = ()                  # 能选的角色：(编号, 名字)，同名的只留一个
    choices: dict = field(default_factory=dict)     # 角色编号 → 几种现成的目标
    skills: tuple = ()                  # 四个技能叫什么
    names: dict = field(default_factory=dict)       # 说不准有多少的材料叫什么
    books: dict = field(default_factory=dict)       # 经验 → 是哪几种书加起来的
    terms: dict = field(default_factory=dict)       # 游戏里的叫法：rank 第几阶叫什么、gift、player
    levels: tuple = ()                  # 副本分哪几级，选「最高打多少级」用
    reach: int = 0                      # 现在最高排到几级的副本
    per_day: int = 0
    regen: int = 0                      # 一天自己回多少体力
    pets: tuple = ()
    fights: tuple = ()
    known: int = 0                      # 配队那边知道你有几个角色
    near: tuple = ()
    answer: fights.Answer | None = None
    outfits: dict = field(default_factory=dict)     # 角色编号 → 游戏推荐的那一套
    player: int = 0                     # 账号等级，没填的是推出来的最低


class Packs:
    """本机资料读一次留着用。一次只许一个线程叫 work。"""

    def __init__(self, root=None, now=None, roster=None, box=None):
        self.root, self.now, self.roster, self.box = root, Path(now or NOW), Path(roster or rosters.PATH), Path(box or boxes.PATH)
        self.growth = self.battle = None
        self.mains, self.suits, self._last = {}, {}, (None, None)

    def _load(self) -> None:
        """没有的每次都再找一遍：资料可能刚放好。"""
        if self.growth is None:
            try:
                self.growth = open_data(self.root)
            except NoData:
                pass
        if self.battle is None and (found := battle.load(self.root)) is not None:
            self.battle, self.mains, self.suits = found, fights.mains(self.root), fights.outfits(self.root)

    def _seen(self):
        """读游戏的作业存下来的那份。没读过、坏了是 None。"""
        try:
            raw = json.loads(self.now.read_text(encoding="utf-8"))
            if all(isinstance(raw[name], kind) for name, kind in (("at", str), ("goals", dict), ("stock", dict), ("missing", list))):
                return raw
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            pass
        logger.warning("读过的角色和背包打不开，要重新看一遍")
        return None

    def work(self, mine, now) -> Made:
        """算一遍。养成那一份几百毫秒，没变就用上次的，换一关不用等它。"""
        self._load()
        team = rosters.load(self.battle, self.roster) if self.battle else None
        made = self._grow(mine, now, team) if self.growth else Made()
        if self.battle is None:
            return made
        near = self._near(made.sheet) if made.sheet else ()
        crew = fights.crew(self.growth, made.sheet.seen, team) if made.sheet else team
        chosen = mine.fight or ({"id": near[0].id} if near else {})
        return replace(made, battle=True, fights=fights.fights(self.battle), known=len(crew.characters), near=near,
                       answer=fights.answer(self.battle, crew, chosen["id"], chosen.get("tier")) if chosen else None,
                       outfits={key: suit for key in self.suits if (suit := fights.outfit_for(self.suits, key, made.player))})

    def _grow(self, mine, now, team) -> Made:
        data, raw = self.growth, self._seen()
        key = json.dumps([today.day_of(now), raw and raw["at"], raw and raw["stock"], mine.wishes, mine.heroes, mine.stock, mine.set, mine.ticks, mine.today,
                          team and team.to_dict()], ensure_ascii=False, sort_keys=True)
        if key != self._last[0]:
            self._last = key, today.work_out(data, mine, raw, now, team, self.mains)
        sheet, rows, heroes = self._last[1], data.part("heroes"), {}
        for who in sorted(rows, key=lambda who: sheet.seen.person(who) is None):         # 主角有两个编号，留看到过的那个
            heroes.setdefault(rows[who]["name"], who)
        cap = today.level_cap(data, sheet.seen.people, mine.set.get("player"))
        people = {who: sheet.seen.person(who) or today.Person(who, name, main=self.mains.get(who, ())) for name, who in heroes.items()}
        need, top = data.part("levels")["hero"]["player"], max((one.now.get("level", 1) for one in sheet.seen.people), default=1)
        books = {row.key: tuple(book for book, _exp in data.books(row.key)) for row in sheet.rows if row.key.startswith("exp:")}
        return Made(True, sheet=sheet, heroes=tuple((who, name) for name, who in sorted(heroes.items(), key=lambda row: list(rows).index(row[1]))),
                    choices={who: today.choices(data, one, cap) for who, one in people.items()}, skills=tuple(data.part("skills")),
                    names={key: data.name(key) for key in {*sheet.seen.unsure, *mine.stock, *(row.key for row in sheet.rows), *sum(books.values(), ())}}, books=books,
                    terms={name: data.term(name) for name in ("rank", "gift", "player")},
                    levels=tuple(sorted({row["recommend"] for row in data.part("stages") if row["recommend"]})),
                    reach=today.reach_of(mine, sheet.seen.people), per_day=today.per_day(data, mine), regen=today.per_day(data, Mine()), player=mine.set.get("player") or need[top - 1],
                    pets=self._pets(sheet, mine))

    def _near(self, sheet) -> tuple:
        levels, found = {str(row["id"]): row["recommend"] for row in self.growth.part("stages")}, []
        for row in sheet.today:
            if row["id"] in levels and (spot := fights.fight_of(self.battle, row["name"], levels[row["id"]])) and spot not in [one.id for one in found]:
                found.append(Near(row["name"], spot))
        return tuple(found)

    # ---- 奇波和因子 ----
    def _pets(self, sheet, mine) -> tuple:
        data, boxed = self.growth, _boxed(self.box, pet_facts.load(self.root))
        cards = []
        for who, name, _steps in sheet.wishes if sheet.ok else ():
            one = sheet.seen.person(who) or today.Person(who, name)
            hero = self.battle.character(int(who)) if self.battle else None
            wish = tuple(dict.fromkeys(self.battle.kibo[i].name for _kind, i in hero.kibo if i in self.battle.kibo)) if hero else ()
            has, of = one.kibo, one.kibo[0] if one.kibo and one.kibo[0] in (*wish, *(() if wish else one.kibo)) else next((pet for pet in wish if pet in boxed), next(iter(wish), ""))
            tiers, fruit = _factors(data, of)
            goal = next((goal for goal in sheet.plan["goals"] if goal["kind"] == "hero" and goal["name"] == name), None)
            level = self._target(goal, one)
            cards.append(Pet(name, has, wish, max(0, level - has[1]) if has else 0, of, tiers, fruit,
                             tuple((pet, *boxed[pet]) for pet in dict.fromkeys((*wish, *has[:1])) if pet in boxed)))
        return tuple(cards)

    @staticmethod
    def _target(goal, one) -> int:
        """这个角色要练到几级。从「等级 46→90」里拿，等级不变的就是现在这么高。"""
        head = (goal["steps"] if goal else "").split("，")[0]
        return int(head.rpartition("→")[2]) if head.startswith("等级 ") else one.now.get("level", 1)


def _factors(data, name) -> tuple:
    """游戏给这一只推荐的因子，按档分开：((档, (因子, …)), …) 头两档，和头一档从哪来。"""
    try:
        rows = [data.part("factors")[key] for key in data.row("kibo", data.find("kibo", name))["factors"]] if name else []
    except Unknown:
        return (), ()
    tiers = {}
    for row in rows:
        family, _dot, tier = row["name"].partition("·")
        tiers.setdefault(tier, []).append((family, row["fruit"]))
    found = list(tiers.items())[:2]
    fruit = dict.fromkeys(way for _family, key in (found[0][1] if found else ()) if key for way in data.part("items").get(key, {}).get("where", ()))
    return tuple((tier, tuple(family for family, _key in rows)) for tier, rows in found), tuple(fruit)


def _boxed(path, facts) -> dict:
    """奇波仓库里每种最高的那只在哪：{名字: (第几间, 第几格, 几级)}。抄一份进内存再看，不动用户的文件；没读过、打不开是空的。"""
    if not Path(path).is_file():
        return {}
    try:
        with closing(boxes.Store(":memory:", facts)) as book, closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as file:
            file.backup(book.db)
            pets = [(pet, facts.species(pet.known("species")), pet.known("level") or 0) for pet in book.pets()]
    except (sqlite3.Error, boxes.StoreError, ValueError):
        logger.warning("奇波仓库的清单打不开", exc_info=True)
        return {}
    found = {}
    for pet, kind, level in sorted(pets, key=lambda row: row[2]):
        if kind is not None:
            found[kind.name] = (pet.box, pet.slot, level)
    return found
