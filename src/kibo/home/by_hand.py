"""照着方案自己动手摆：不想动的几处照旧、别的重算，每座建筑一天多出多少，先做什么后做什么。

只算，不碰游戏、不碰界面。这里给的是人照着做的单子，软件替人摆的在 dispatch.py。约定见 docs/spec/ui-box.md。
"""
from __future__ import annotations

from collections import Counter, namedtuple
from dataclasses import dataclass, replace
from datetime import datetime
import json
from pathlib import Path
import re

from .read import leavers, swaps

HUB = "中枢"                # 现状里的编号，中枢里的那几只都这样开头（read.merge）
_Crew = namedtuple("_Crew", "room used")
_Seen = namedtuple("_Seen", "crews")


class Broken(ValueError):
    """上次看到的家园读不出来，要重新看一遍。"""


@dataclass(frozen=True)
class Saved:
    at: str                 # 什么时候看的，北京时间
    home: dict              # 现状，用 model.read_home 读
    missing: tuple          # 没看清、没看到的，一条一句


def saved(path) -> Saved | None:
    """上次看到的家园。没看过是 None。"""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        datetime.strptime(raw["at"], "%Y-%m-%d %H:%M:%S")
        if not isinstance(raw["home"], dict):
            raise ValueError("家园现状不是一份字典")
        return Saved(raw["at"], raw["home"], tuple(map(str, raw["missing"])))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise Broken(str(error)) from error


def leave(home, posts):
    """posts 里这几个岗位照现在的样子不动，别的照排。用户把哪几条勾掉了，拿它重算。

    只定住那一个岗位：一座建筑有好几个岗位的，别的岗位还能换。"""
    still = set(posts)
    return replace(home, posts=tuple(replace(post, building=replace(post.building, frozen=True)) if post.id in still else post for post in home.posts))


# ---- 多多少 ----

@dataclass(frozen=True)
class Gain:
    """一座建筑换了人，和现在差多少。都是估的。"""
    items: tuple            # ((东西, 每天多几个), …)，多得多的在前；做东西的建筑没有
    seconds: tuple | None   # 做一件：(现在几秒, 换了以后几秒)。不知道在做什么是 None
    faster: float           # 现在做一件的工夫，换了以后能做几件；现在停着是 0
    idle: bool              # 现在没人，停着


def gains(now, chosen) -> dict:
    """建筑编号 → Gain，只有变了的。now、chosen 都是 assign.plan() 里的一种派法。"""
    before, found = {line.building.id: line for line in now.report.lines}, {}
    for line in chosen.report.lines:
        old = before[line.building.id]
        if line == old:
            continue
        more = Counter(line.per_day)
        more.subtract(old.per_day)
        found[line.building.id] = Gain(tuple(more.most_common()), (old.seconds[1], line.seconds[1]) if line.seconds else None,
                                       line.speed / old.speed if old.speed else 0., not old.speed)
    return found


def together(found) -> tuple:
    """所有建筑加起来，一天多几个什么：((东西, 几个), …)，多得多的在前。"""
    total = Counter()
    for gain in found.values():
        total.update(dict(gain.items))
    return tuple(total.most_common())


# ---- 先做什么后做什么 ----

@dataclass(frozen=True)
class Step:
    """要动手的一步。"""
    id: str                 # 打勾按它记
    do: str                 # out 撤出中枢，in 叫进中枢，clear 从这座撤下来，put 派到这座
    pet: object = None      # 动哪一只；clear 是空的，看 before
    post: object = None
    before: object = None   # 这座现在是谁，没人是 None


def steps(chosen, home) -> tuple:
    """照着做就能摆成 chosen 的样子，每一步都做得到：中枢满了先腾位置，在小屋里的先叫进来，正在别处干活的先换那一处。"""
    idle = sum(pet.id.startswith(HUB) and not pet.busy for pet in home.pets.values())      # 现状里的名额已经去掉了没弄清的那几只，两边都不算它们
    out = sorted(leavers(chosen, home, _Seen([_Crew(home.workers, idle)])), key=_from_the_back)
    come = sorted((row.into for row in swaps(chosen, home) if row.fetch), key=_from_the_back)
    return (*(Step(f"out:{pet.id}", "out", pet) for pet in out), *(Step(f"in:{pet.id}", "in", pet) for pet in come),
            *_one_by_one(chosen, home, {pet.id for pet in out}))


def _from_the_back(pet) -> tuple:
    """「第 9 间小屋第 2 行第 1 只」「中枢第 3 只」：一间一间来，同一间里从后往前。拿走一只以后，排在它后面的可能往前挪一格，
    先拿后面的，单子上写的位置就一直是对的。"""
    numbers = [int(number) for number in re.findall(r"\d+", pet.id)]
    first = numbers[:1] if len(numbers) > 1 else []
    return (*first, *(-number for number in numbers[len(first):]))


def _one_by_one(chosen, home, gone) -> list:
    """一座一座换的先后。几只绕成一圈对调的，先撤下来一只，不然谁都换不上去。"""
    rows, at = {change.post.id: change for change in chosen.changes}, {uid: post for post, uid in home.now.items()}
    going, found = set(), []

    def clear(change):
        found.append(Step(f"clear:{change.post.id}", "clear", None, change.post, change.before))

    def visit(key):
        if key in going:
            return
        going.add(key)
        change = rows[key]
        if change.after is None:
            if change.before.id not in gone:            # 撤出中枢的，那座自己就空出来了
                clear(change)
            return
        source = at.get(change.after.id)                # 换上去的这只，现在在哪座干活
        if source is not None:
            if source in going and not any(step.post.id == source for step in found):
                clear(rows[source])
            else:
                visit(source)
        found.append(Step(f"put:{key}", "put", change.after, change.post, change.before))

    for change in chosen.changes:
        visit(change.post.id)
    return found
