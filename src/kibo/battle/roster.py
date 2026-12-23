"""我有哪些角色和奇波、练到什么程度。现在手填，以后由背包识别补上。

没填的一律是 None（不知道），不当成 0：打分时按其他角色的中间值估，并且说出来。只读写自己这份名单，不产生键鼠输入。
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from statistics import mean, median_low

PATH = Path(__file__).resolve().parents[3] / "user_data" / "battle_roster.json"     # 只留本机
SKILLS = ("普攻", "星鸣技", "星决技", "星携技")
SKILL_RANGE = (1, 12)
RANGES = {"level": ("等级", 1, 100), "rank": ("突破", 0, 5), "spirit": ("灵子等级", 1, 100), "gear": ("装备强化", 0, 15)}


@dataclass(frozen=True)
class OwnedCharacter:
    id: int
    name: str = ""
    level: int | None = None
    rank: int | None = None         # 突破了几次
    skills: dict = field(default_factory=dict)      # {"星鸣技": 6}，只放填了的
    spirit: int | None = None       # 灵子等级
    gear: int | None = None         # 五件装备强化等级的平均

    @property
    def skill(self):
        """填了的几个技能的平均等级；一个都没填是 None。"""
        return float(mean(self.skills.values())) if self.skills else None


@dataclass(frozen=True)
class OwnedKibo:
    id: int
    name: str = ""
    level: int | None = None


@dataclass(frozen=True)
class Roster:
    characters: tuple = ()
    kibo: tuple | None = None       # None 是没填；空的是一只都没有
    problems: tuple = field(default=(), compare=False)      # 填错、认不出的，照实告诉用户

    def typical(self, name):
        """填了的人里的中间值，拿来估没填的；谁都没填就是 None。"""
        return median_low(known) if (known := self._known(name)) else None

    def best(self, name):
        """最强的一队（三个人）大概是多少，没说打哪一档时拿来挑。大半角色没练是常事，全员的中间值会低得离谱。"""
        return median_low(sorted(known)[-3:]) if (known := self._known(name)) else None

    def _known(self, name):
        return [value for c in self.characters if (value := getattr(c, name)) is not None]

    def merged(self, newer):
        """背包识别的结果盖上来：它没读到的（None）不动手填的。"""
        rows = {c.id: c for c in self.characters}
        for seen in newer.characters:
            old = rows.get(seen.id)
            if old is None:
                rows[seen.id] = seen
                continue
            known = {f.name: v for f in fields(seen) if (v := getattr(seen, f.name)) not in (None, "", {})}
            rows[seen.id] = replace(old, **known | {"skills": old.skills | seen.skills})
        return Roster(tuple(rows.values()), self.kibo if newer.kibo is None else newer.kibo, newer.problems)

    def to_dict(self):
        return {"characters": [asdict(c) for c in self.characters], "kibo": None if self.kibo is None else [asdict(k) for k in self.kibo]}


def _number(value, label, low, high, problems):
    """填的数 → 整数；空着是 None；写错的说一声再当没填。"""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, bool) or float(value) != int(float(value)):
            raise ValueError
        if low <= (n := int(float(value))) <= high:
            return n
    except (TypeError, ValueError, OverflowError):
        pass
    problems.append(f"{label}要填 {low} 到 {high} 的整数，你填的是「{value}」，先当没填")
    return None


def _who(row, find, what, problems):
    """这一行说的是谁 → (编号, 名字, 这一行)。只写编号或名字也行；认不出返回 None。"""
    row = row if isinstance(row, dict) else {"id": row} if type(row) is int else {"name": row}
    key = row.get("id") or row.get("name")
    if find is None:
        if type(row.get("id")) is int:
            return row["id"], str(row.get("name") or ""), row       # 资料没了也别把存过的名单丢掉
        problems.append(f"本机没有战斗资料，认不出{what}「{key}」")
        return None
    found = next((hit for k in (row.get("id"), row.get("name")) if k and type(k) in (int, str) and (hit := find(k))), None)
    if found is None:
        problems.append(f"没认出{what}「{key}」，先跳过" if key else f"有一行没写是哪个{what}，先跳过")
        return None
    return found.id, found.name, row


def from_dict(raw, data):
    """{"characters": [{"name" 或 "id", "level", "rank", "skills", "spirit", "gear"}], "kibo": [编号、名字或 {"id", "level"}]}。"""
    problems, people, kibo = [], {}, None
    for row in raw.get("characters") or ():
        who = _who(row, data and data.character, "角色", problems)
        if who is None:
            continue
        i, name, row = who
        if i in people:
            problems.append(f"{name or i}填了两遍，只算第一遍")
            continue
        called, given, skills = name or i, row.get("skills") or {}, {}
        numbers = {key: _number(row.get(key), f"{called}的{label}", low, high, problems) for key, (label, low, high) in RANGES.items()}
        if not isinstance(given, dict):
            problems.append(f"{called}的技能要写成「技能名: 等级」，先当没填")
            given = {}
        for skill, value in given.items():
            if skill not in SKILLS:
                problems.append(f"{called}没有「{skill}」这一项，技能只有{'、'.join(SKILLS)}")
            elif (n := _number(value, f"{called}的{skill}等级", *SKILL_RANGE, problems)) is not None:
                skills[skill] = n
        people[i] = OwnedCharacter(i, name, skills=skills, **numbers)
    if raw.get("kibo") is not None:
        kibo = []
        for row in raw["kibo"]:
            who = _who(row, data and data.find_kibo, "奇波", problems)
            if who is not None:
                i, name, row = who
                kibo.append(OwnedKibo(i, name, _number(row.get("level"), f"{name or i}的等级", 1, 100, problems)))
        kibo = tuple(kibo)
    return Roster(tuple(people.values()), kibo, tuple(problems))


def load(data, path=PATH):
    """存过的名单；没存过是空名单，坏了也给空名单并说明。"""
    try:
        return from_dict(json.loads(Path(path).read_text(encoding="utf-8")), data)
    except FileNotFoundError:
        return Roster()
    except (OSError, ValueError, AttributeError, TypeError):
        return Roster(problems=("存过的角色名单读不出来，要重新填",))


def save(roster, path=PATH):
    """先写到旁边再换过去，写到一半断电也不会丢掉原来的名单。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(path.name + ".tmp")
    fresh.write_text(json.dumps(roster.to_dict(), ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
    os.replace(fresh, path)
