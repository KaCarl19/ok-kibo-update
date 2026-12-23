"""推荐队伍那一块背后的计算：有哪些关能选，今天要刷的是哪几关，三队怎么说。

打分还是 battle/team.py，这里不改分，也不替用户挑第四队。装备只照搬游戏自己的推荐（outfits.json，tools/build_outfit_data.py 生成），没有就不写。
"""
from __future__ import annotations

import json
import re
from collections import namedtuple
from dataclasses import dataclass, replace
from pathlib import Path

from src.kibo.battle.data import FILE, ROOT
from src.kibo.battle.roster import SKILLS, OwnedCharacter
from src.kibo.battle.team import BREAKER, OUTPUT, SIZE, recommend

from .cost import skill_level
from .model import Hero

KINDS = "周常", "材料副本", "危机讨伐", "世界首领", "世界精英", "幻域兽", "委托"       # 常去的排前面，资料里多出来的接在后面
OUTFITS, SCHEMA = "outfits.json", 1
FAR = 30                    # 比关卡低这么多级，伤害只剩三成、一碰就倒，人手够的时候不排他
HIT = re.compile(r"([\d.%/]+)%(?:攻击力|防御力|生命值上限)?的?(?:多段)?[火风地木冰水雷光暗无]属性伤害")

Level = namedtuple("Level", "text id tier level")          # text 写在下拉框里：60 级；世界首领另写世界等级叫什么


@dataclass(frozen=True)
class Fight:
    """能选的一关。同一关分几档的合成一行。"""
    kind: str
    name: str
    levels: tuple
    words: str = ""             # 搜的时候看的：名字和里面的敌人

    @property
    def id(self) -> str:
        return f"{self.kind}·{self.name}"


@dataclass(frozen=True)
class Member:
    key: str
    name: str
    role: str                   # lead 主打、keep 保命、break 打架势、second 也打、help 帮手
    low: int = 0                # 比这一关低几级


@dataclass(frozen=True)
class Squad:
    """一队。"""
    lead: str
    members: tuple              # 主打的在最前面
    order: tuple                # 出场先后
    reason: str
    lacks: tuple = ()
    unsure: tuple = ()
    kibo: tuple = ()            # (谁, 带哪只, 是不是你有的)。不是的那些是游戏推荐的
    parts: tuple = ()           # ((哪一项, 一句), …)


@dataclass(frozen=True)
class Answer:
    title: str
    id: int
    tier: int | None
    level: int | None
    squads: tuple = ()
    note: str = ""
    missing: tuple = ()


# ---- 有哪些关 ----
def _bare(name: str) -> str:
    return re.sub(r"\s", "", name)


def fights(facts) -> tuple:
    from src.kibo.channel.scenes import TIER_NAMES
    found = {}
    for one in facts.stages.values():
        levels = [Level(f"{TIER_NAMES[tier - 1]}，{level} 级", one.id, tier, level) for tier, level in one.levels if tier <= len(TIER_NAMES)]
        same = found.setdefault((one.kind, one.name.strip()), ([], set()))
        same[0].extend(levels or [Level(f"{one.level} 级" if one.level else "", one.id, None, one.level)])
        same[1].update(enemy.name for enemy in one.enemies)
    kinds = [*KINDS, *(kind for kind, _name in found if kind not in KINDS)]
    return tuple(Fight(kind, name, tuple(sorted(levels, key=lambda row: row.level or 0)), " ".join((name, *sorted(foes))))
                 for (kind, name), (levels, foes) in sorted(found.items(), key=lambda row: kinds.index(row[0][0])))


def sift(rows, word: str = "", kind: str = "") -> list:
    """按种类、按名字找。记得首领、不记得关名的，写首领也找得到。"""
    word = _bare(word)
    return [one for one in rows if (not kind or one.kind == kind) and word in _bare(one.words)]


def fight_of(facts, name: str, level: int) -> int | None:
    """养成那边的副本就是配队这边的哪一关：名字里带着它、等级一样。好几个都带着的，挑名字最长的。"""
    hits = [one for one in facts.stages.values() if one.level == level and _bare(one.name) and _bare(one.name) in _bare(name)]
    return max(hits, key=lambda one: len(_bare(one.name))).id if hits else None


# ---- 手上有谁 ----
def crew(data, seen, team):
    """配队用的名册：读到的那份，盖上自己填的。技能没读清、第几阶和点亮几个都知道的，照规则推得出来：技能等级只由星赐加。"""
    rows = {one.id: one for one in team.characters}
    for one in seen.people:
        old = rows.get(int(one.key)) or OwnedCharacter(int(one.key), one.name)
        skills = dict(old.skills)
        if len(skills) < len(SKILLS) and {"rank", "filled"} <= one.now.keys():
            lit, ranks = one.now["filled"], data.row("hero", one.key)["ranks"]
            state = Hero(rank=min(one.now["rank"], len(ranks)), filled=frozenset(range(lit) if isinstance(lit, int) else (slot - 1 for slot in lit)))
            skills = {name: min(12, skill_level(ranks, state, i)) for i, name in enumerate(SKILLS)} | skills
        rows[old.id] = replace(old, skills=skills, **{name: one.now[name] for name in ("level", "spirit", "gear") if name in one.now})
    return replace(team, characters=tuple(rows.values()))


# ---- 三队 ----
def answer(facts, team, stage_id, tier=None) -> Answer | None:
    """这一关的前三队。没有这一关了是 None。"""
    stage = facts.stages.get(stage_id)
    if stage is None:
        return None
    stage = stage.at(tier) if stage.levels else stage
    fit = [one for one in team.characters if not (stage.level and one.level) or stage.level - one.level <= FAR]
    left = len(team.characters) - len(fit)
    team, few = (replace(team, characters=tuple(fit)), left) if len(fit) >= SIZE else (team, 0)
    got = recommend(team, stage, facts)
    missing = (*got.missing, *([f"有 {few} 个角色比这一关低 {FAR} 级以上，没排进来"] if few else []))
    return Answer(got.stage, stage_id, tier, stage.level, tuple(_squad(facts, team, stage, one) for one in got.teams), got.note, missing)


def _squad(facts, team, stage, one) -> Squad:
    levels = {row.id: row.level for row in team.characters}
    people = sorted((facts.characters[i] for i in one.members), key=lambda who: who.name != one.lead)
    members = tuple(Member(str(who.id), who.name, _role(who, one.lead), max(0, stage.level - levels[who.id]) if stage.level and levels.get(who.id) else 0)
                    for who in people)
    said = one.to_dict()
    return Squad(one.lead, members, one.order, one.reason, one.lacks, one.unsure, _kibo(facts, one, people),
                 tuple((part["name"], part["reason"]) for part in said["parts"]))


def _role(who, lead) -> str:
    if who.name == lead:
        return "lead"
    if any(tag.startswith("生存") for tag in who.tags):
        return "keep"
    return "break" if who.profession == BREAKER else "second" if who.profession in OUTPUT else "help"


def _kibo(facts, one, people) -> tuple:
    """带哪只奇波：手上有的照打分那边分好的写；没读过仓库的，写游戏给他推荐的，同一只只写给一个人。"""
    found, taken = [], set(one.kibo.values())
    for who in people:
        if own := one.kibo.get(who.name):
            found.append((who.name, own, True))
            continue
        names = (facts.kibo[i].name for _kind, i in who.kibo if i in facts.kibo)
        if name := next((name for name in names if name not in taken), ""):
            taken.add(name)
            found.append((who.name, name, False))
    return tuple(found)


# ---- 另外两份资料 ----
def _packs(root, name):
    """本机资料里的一个文件，新版本优先。没有、坏了的跳过。"""
    root = ROOT if root is None else Path(root)
    folders = [path for path in root.iterdir() if path.name.isdigit()] if root.is_dir() else []
    for folder in sorted(folders, key=lambda path: -int(path.name)):
        try:
            yield json.loads((folder / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue


def mains(root=None) -> dict:
    """每个角色的主力技能是第几个：输出看技能说明里写的伤害，最高的两个；帮手站场短，看星鸣技和星决技。是照说明估的。"""
    for raw in _packs(root, FILE):
        found = {}
        for who in raw["characters"]:
            power = [sum(float(n) for hit in HIT.findall(re.sub(r"<[^>]+>", "", text)) for n in re.findall(r"\d+(?:\.\d+)?", hit)) for text in who["skills"][:4]]
            if len(power) == len(SKILLS):
                found[str(who["id"])] = tuple(sorted(range(4), key=lambda i: -power[i])[:2]) if who["profession"] in OUTPUT else (1, 2)
        return found
    return {}


def outfits(root=None) -> dict:
    """游戏给每个角色推荐的装备：{角色编号: [{"level": 账号到几级用, "gears": [名字, …]}]}。没有这份资料是空的。"""
    for raw in _packs(root, OUTFITS):
        if raw.get("schema") == SCHEMA:
            return raw["heroes"]
    return {}


def outfit_for(suits, key, player) -> tuple:
    """账号这么高，该穿哪一套。"""
    rows = sorted(suits.get(key, ()), key=lambda row: row["level"])
    fits = [row for row in rows if row["level"] <= (player or 0)] or rows[:1]
    return tuple(fits[-1]["gears"]) if fits else ()
