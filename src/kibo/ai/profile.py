"""发给 AI 的资料。只挑白名单里的几样：角色练度、奇波、背包材料；名字一律从游戏资料里取，不用用户文件里写的。

多一个字段、多一个不认识的词都抛 Leak，不是悄悄发出去。往外发的别的话（问题、算好的、工具查到的）也要过 scan。
不发的：账号、UID、玩家名、家园名、给奇波起的名字、坐标、电脑名、用户名、文件路径、截图。约定见 docs/spec/ai-host.md。
"""
from __future__ import annotations

import getpass
import json
import logging
import os
import platform
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from src.kibo.battle import data as battle_data
from src.kibo.battle import roster as rosters
from src.kibo.channel import tools
from src.kibo.growth.data import NoData, Unknown, open_data
from src.kibo.petbox import data as petbox_data
from src.kibo.petbox.store import GRADES, SPECIALS

logger = logging.getLogger(__name__)
ROWS, ITEMS = 40, 60            # 奇波最多列几种，材料最多列几样
# 谁都可能说的词：拿来当用户名、昵称的，不能照着拦
COMMON = set("""admin administrator user users guest default public owner home windows desktop laptop workgroup test game gamer gaming player boss master kibo
    用户 玩家 游戏 电脑 主人 管理员 主力 输出 辅助 队长""".split())
PRIVATE = {
    "文件路径": re.compile(r"(?<![a-z])[a-z]:[\\/]|\\\\\w|/(?:users|home)/|(?<!\d)%[a-z_][a-z0-9_()]*%", re.I),        # 百分号跟在数字后面的是几率，不是路径
    "账号或者 UID": re.compile(r"\buid\b|(?<!\d)\d{9,12}(?!\d)|[\w.+-]+@[\w-]+\.\w", re.I),
    "坐标": re.compile(r"坐标\D{0,4}\d"),
}


class Leak(Exception):
    """混进了不能发的。写的话直接给用户看，只说是哪一类，不重复那个词。"""


def _whole(low, high):
    return lambda value, _: type(value) is int and low <= value <= high


def _named(value, names):
    return type(value) is str and value in names


def _counts(keys, high):
    return lambda value, _: type(value) is dict and all(key in keys and type(n) is int and 1 <= n <= high for key, n in value.items())


SHAPES = {                      # 能发的就这几样，每一样长什么样也定死
    "heroes": {"name": _named, **{key: _whole(low, high) for key, (_, low, high) in rosters.RANGES.items()}, "skills": _counts(rosters.SKILLS, rosters.SKILL_RANGE[1])},
    "kibo": {"name": _named, "count": _whole(1, 9999), "level": _whole(1, 999), "grade": lambda value, _: value in GRADES, "special": _counts(SPECIALS[1:], 9999),
             "factors": lambda value, names: type(value) is list and all(_named(name, names) for name in value)},
}


def check(data, names):
    """names 是游戏资料里有的名字。不合白名单就抛 Leak。日志只写是哪一部分，不写那个值。"""
    def bad(where):
        logger.warning("要发给 AI 的资料里有不该发的，没有发：%s", where)
        raise Leak("软件整理的资料里混进了不该发的东西，这次一个字都没有发。请告诉作者。")
    for part, rows in data.items():
        if part == "stock":
            if type(rows) is not dict or not all(_named(name, names) and _whole(0, 10 ** 8)(n, names) for name, n in rows.items()):
                bad("stock")
            continue
        shape = SHAPES.get(part)
        if shape is None or type(rows) is not list:
            bad(part if shape else "多出来的一部分")
        for row in rows:
            if type(row) is not dict or "name" not in row:
                bad(part)
            for key, value in row.items():
                if key not in shape or not shape[key](value, names):
                    bad(f"{part} 里的 {key if key in shape else '多出来的一项'}")


@dataclass(frozen=True)
class Profile:
    data: dict                  # 过了 check 的
    notes: tuple = ()           # 缺什么、为什么，一起告诉对方，免得它乱猜
    own: frozenset = frozenset()        # 电脑的名字、给奇波起的名字：往外发的话里一个都不许有
    typos: tuple = ()           # 名单里认不出来的词。主角在游戏里显示的是玩家自己的名字，手填名单时常照着写

    def scan(self, text, where):
        """要发的一段话里有没有私人的东西。有就抛 Leak。"""
        if found := self._private(text, self.own):
            raise Leak(f"{where}里有{found}，没有发出去。去掉再试一次。")

    def safe(self, text):
        """工具查到的一段话，能给对方看的样子。工具会念出名单里写错的词，换成「某某」；有别的不能发的，返回 None，整段不给。

        两个字的昵称太容易和平常的话撞上，这里不查：工具本来就不念昵称，这一道只是防着以后谁改了它。"""
        for word in self.typos:
            text = text.replace(f"「{word}」", "「某某」")
        return None if self._private(text, {word for word in self.own if len(word) > 2}) else text

    @staticmethod
    def _private(text, own):
        return next((kind for kind, sign in PRIVATE.items() if sign.search(text)), "") or (
            "电脑的名字，或者你给奇波起的名字" if any(re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text, re.I) for word in own) else "")

    @property
    def text(self):
        """写成给 AI 看的几行。"""
        lines = []
        if heroes := self.data.get("heroes"):
            lines += [f"角色 {len(heroes)} 个：", *map(_hero, heroes)]
        if kibo := self.data.get("kibo"):
            lines += ["奇波，每种只写最好的那只：", *map(_pet, kibo)]
        if stock := self.data.get("stock"):
            lines.append("背包里的材料：" + "、".join(f"{name} {count}" for name, count in stock.items()))
        return "\n".join((*lines, *self.notes))


def _hero(row):
    levels = [f"{label} {row[key]}" for key, (label, _, _) in rosters.RANGES.items() if key in row and key != "level"]
    return "，".join([row["name"] + (f" {row['level']} 级" if "level" in row else ""), *levels, *(f"{name} {n}" for name, n in row.get("skills", {}).items())])


def _pet(row):
    return "，".join(filter(None, (
        f"{row['name']} {row['count']} 只", f"{row['level']} 级" if "level" in row else "", f"评分 {row['grade']}" if "grade" in row else "",
        "因子 " + "、".join(row["factors"]) if row.get("factors") else "", "、".join(f"{kind} {n} 只" for kind, n in row.get("special", {}).items()))))


def build(desk, stock=None) -> Profile:
    """照用户存在本机的名单、仓库和背包整理一份。desk 是 channel.tools.Desk；stock 是 {材料: 数量}，不给就用上次读背包存下来的。只读，不改文件。"""
    notes, battle, facts = [], battle_data.load(desk.packs), petbox_data.load(desk.packs)
    pets, nicks = (tools._box(desk, facts, lambda book: (book.pets(), _nicknames(book))) if desk.box.exists() else None) or (None, ())
    team = rosters.load(battle, desk.roster) if battle else rosters.Roster()
    data = {"heroes": _heroes(battle, team, notes), "kibo": _kibo(battle, team, facts, pets, notes), "stock": _stock(desk, stock, notes)}
    data, names = {part: rows for part, rows in data.items() if rows}, _names(desk, battle, facts)
    check(data, names)
    typos = {word for said in team.problems for word in re.findall("「(.*?)」", said)} - names
    return Profile(data, tuple(notes), frozenset(_machine() | _distinct(nicks, names)), tuple(typos))


def _nicknames(book):
    """给奇波起过的名字。没找到的、放走的也算：正是这些会被问起。"""
    return [json.loads(text) for row in book.db.execute("SELECT read, mine FROM cells WHERE name = 'nickname'") for text in row if text]


def _names(desk, battle, facts):
    """游戏资料里有的名字。"""
    names = {row.name for row in (*(battle.characters.values() if battle else ()), *(battle.kibo.values() if battle else ()), *facts.everyone())}
    names |= set(facts._labels.get("factor", {}).values())
    try:
        growth = open_data(desk.packs)
    except NoData:
        return names
    try:
        return names | {row["name"] for row in growth.part("items").values()}
    finally:
        growth.close()


def _heroes(battle, team, notes):
    if battle is None:
        notes.append("本机没有战斗资料，角色的名字核对不了，没有写。")
        return []
    rows = []
    for c in team.characters:
        if one := battle.characters.get(c.id):
            levels = {key: value for key in rosters.RANGES if (value := getattr(c, key)) is not None}
            rows.append({"name": one.name, **levels, **({"skills": dict(c.skills)} if c.skills else {})})
    if not rows:
        notes.append("还没读过用户有哪些角色。")
    return rows


def _kibo(battle, team, facts, pets, notes):
    if pets is None:                            # 没读过仓库，用手填的那几只
        notes += [] if team.kibo else ["还没读过用户的奇波仓库。"]
        return [{"name": battle.kibo[k.id].name, "count": 1, **({"level": k.level} if k.level else {})} for k in team.kibo or () if k.id in battle.kibo]
    groups, dim = defaultdict(list), 0
    for pet in pets:
        one = facts.species(pet.known("species"))
        if one is None:
            dim += 1
        else:
            groups[one.name].append(pet)
    rows = []
    for name, same in groups.items():
        best = max(same, key=lambda p: tuple(p.known(key) or 0 for key in ("grade", "aptitude", "level")))
        special = Counter(SPECIALS[kind] for p in same if (kind := p.known("special")))
        factors = [label for n in best.known("factors") or () if (label := facts.label("factor", n))]
        rows.append({"name": name, "count": len(same), **{key: value for key, value in (
            ("level", best.known("level")), ("grade", best.known("grade") and GRADES[best.known("grade") - 1]), ("special", dict(special)), ("factors", factors)) if value}})
    rows.sort(key=lambda row: (-sum(row.get("special", {}).values()), -GRADES.index(row.get("grade", GRADES[0])), -row["count"], row["name"]))
    notes += [f"奇波还有 {len(rows) - ROWS} 种没列。"] * (len(rows) > ROWS) + [f"仓库里有 {dim} 只没认清是哪一种，没列。"] * (dim > 0)
    return rows[:ROWS]


def _stock(desk, stock, notes):
    from src.kibo.channel.work import GROWTH_FILE
    if stock is None:
        try:
            stock = dict(json.loads(GROWTH_FILE.read_text(encoding="utf-8"))["stock"])
        except (OSError, ValueError, KeyError, TypeError):
            notes.append("还没读过用户的背包，有多少材料不知道。")
            return {}
    try:
        growth = open_data(desk.packs)
    except NoData:
        notes.append("本机没有养成资料，材料的名字核对不了，没有写。")
        return {}
    try:
        rows = {growth.name(growth.item(name)): count for name, count in stock.items()}
    except Unknown:
        raise Leak("背包清单里有不认识的名字，这次一个字都没有发。重新读一遍背包再试。") from None
    finally:
        growth.close()
    notes += [f"材料还有 {len(rows) - ITEMS} 样没列。"] * (len(rows) > ITEMS)
    return dict(list(rows.items())[:ITEMS])


def _distinct(words, names=()):
    """只留拿得准是名字的：太短的、纯数字的、谁都可能说的、软件和游戏里就有的都不算，不然什么话都发不出去。"""
    plain = "".join(map(tools.describe, tools.TOOLS.values())).lower()
    return {word for word in (str(word).strip().lower() for word in words)
            if len(word) > (3 if word.isascii() else 1) and not word.isdigit() and word not in COMMON and word not in plain and not any(word in name.lower() for name in names)}


def _machine():
    """这台电脑和登录的人叫什么。"""
    words = {platform.node(), os.environ.get("USERDOMAIN", "")}
    for ask in (getpass.getuser, lambda: Path.home().name):
        try:
            words.add(ask())
        except Exception:                       # 问不出来就算了
            pass
    return _distinct(words)
