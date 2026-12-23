"""从现状到目标要多少材料。只看表里的数，不管材料从哪来。

规则（依据见 docs/spec/growth.md）：
- 第 N 行经验是从 N 级升到 N+1 级要的；喂经验道具按实际喂进去的经验收通用货币，每 10000 点收一份固定的数。
- 星赐：这一阶 5 个位置都赋予了才能进下一阶，花费写在这一阶那一行，等级要求写在下一阶那一行。技能等级只由星赐加。
- 灵子：到了当前突破阶的等级上限才能突破，花费写在当前阶那一行。
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field, replace
from itertools import combinations

from .data import GOLD


@dataclass
class Cost:
    goal: object
    want: object                                    # 补齐连带要求以后的目标，比如临阶要先升到多少级
    parts: list = field(default_factory=list)       # [(哪一部分, {材料: 数量})]
    player: int = 1                                 # 要做到这一步，账号等级至少多少
    notes: list = field(default_factory=list)

    @property
    def total(self):
        return total([self])

    def add(self, part, cost):
        cost = {key: count for key, count in cost.items() if count > 0}
        if cost:
            self.parts.append((part, cost))


def total(costs):
    found = Counter()
    for cost in costs:
        for _, part in cost.parts:
            found.update(part)
    return dict(found)


def cost_of(goal, data):
    cost = Cost(goal, goal.want)
    {"hero": _hero, "soul": _soul, "gear": _gear, "kibo": _kibo}[goal.kind](cost, goal.now, goal.want, data)
    if not cost.parts:
        cost.notes.append(f"{goal.name}：目标已经达到，什么都不用刷")
    return cost


def _feed(cost, data, table, now, level, pool):
    """升级：经验道具拆不开，喂进去的按最小那种进位；溢出的不退，钱也照收。"""
    rule = data.part("levels")[table]
    if level < now.level:
        cost.notes.append(f"{cost.goal.name}：目标 {level} 级比现在的 {now.level} 级低，不用练")
    if level <= now.level:
        return
    need = sum(rule["exp"][now.level - 1:level - 1]) - now.exp
    small = data.smallest_book(pool)
    fed = math.ceil(max(0, need) / small) * small
    cost.add(f"等级 {now.level}→{level}", {pool: fed, GOLD: fed * rule["gold"] // 10000})
    if rule["player"]:
        cost.player = max(cost.player, rule["player"][level - 1])


def _plus(rune, index):
    """一个位置给第 index 个技能加几级。"""
    return sum(n for skill, n in rune["skill"] if skill == index)


def skill_level(ranks, state, index):
    """技能现在几级：1 级加上已经赋予的位置给的。"""
    done = [rune for row in ranks[:state.rank - 1] for rune in row["runes"]] + [ranks[state.rank - 1]["runes"][slot] for slot in state.filled]
    return 1 + sum(_plus(rune, index) for rune in done)


def _skill_path(ranks, now, index, level):
    """要把一个技能升到 level 级，最近要到第几阶、那一阶赋予哪几个位置。"""
    def plus(rune):
        return _plus(rune, index)

    have = skill_level(ranks, replace(now, filled=frozenset()), index)
    for rank in range(now.rank, len(ranks) + 1):
        runes, filled = ranks[rank - 1]["runes"], now.filled if rank == now.rank else frozenset()
        have += sum(plus(runes[slot]) for slot in filled)
        ways = [slots for size in range(len(runes) + 1) for slots in combinations(sorted(set(range(len(runes))) - filled), size)
                if have + sum(plus(runes[slot]) for slot in slots) >= level]
        if ways:    # 位置最少的里面挑最便宜的
            return rank, filled | set(min(ways, key=lambda slots: (len(slots), sum(runes[s]["cost"].get(GOLD, 0) for s in slots))))
        have += sum(plus(rune) for slot, rune in enumerate(runes) if slot not in filled)
    raise ValueError("技能等级超出了星赐能加的上限")


def _hero(cost, now, want, data):
    name, gift = cost.goal.name, data.term("rank")
    ranks = data.row("hero", cost.goal.key)["ranks"]
    rank, filled = want.rank, want.filled
    if rank < now.rank:
        cost.notes.append(f"{name}：目标{gift} {rank} 比现在的 {now.rank} 低，不用练")
        rank, filled = now.rank, now.filled
    for index, goal in want.skills:
        need, slots = _skill_path(ranks, now, index, goal)
        if need > rank:
            rank, filled = need, frozenset()
        if need == rank:
            filled |= slots
    level = want.level
    if rank > now.rank and max(level, now.level) < ranks[rank - 1]["level"]:
        level = ranks[rank - 1]["level"]
        cost.notes.append(f"{name}：{gift} {rank} 要 {level} 级，等级一起算到 {level} 级")
    _feed(cost, data, "hero", now, level, "exp:hero")
    for i in range(now.rank, rank + 1):
        row = ranks[i - 1]
        have = now.filled if i == now.rank else frozenset()
        target = frozenset(range(len(row["runes"]))) if i < rank else filled
        spend = Counter()
        for slot in sorted(target - have):
            rune = row["runes"][slot]
            spend[rune["item"]] += 1
            spend.update(rune["cost"])
        cost.add(f"第 {i} 阶{data.term('gift')}", spend)
        if i < rank:
            cost.add(f"{gift} {i}→{i + 1}", row["cost"])
    cost.want = replace(want, level=max(level, now.level), rank=rank, filled=filled)


def _soul(cost, now, want, data):
    row, level = data.row("soul", cost.goal.key), want.level
    need = row["ranks"][want.rank - 2]["cap"] if want.rank > now.rank else 0
    if need > max(level, now.level):
        level = need
        cost.notes.append(f"{cost.goal.name}：突破 {want.rank} 要 {need} 级，等级一起算到 {need} 级")
    _feed(cost, data, row["table"], now, level, "exp:hero")
    for rank in range(now.rank, want.rank):
        step = row["ranks"][rank - 1]
        cost.add(f"突破 {rank}→{rank + 1}", step["cost"])
        cost.player = max(cost.player, step["player"])
    cost.want = replace(want, level=max(level, now.level))


def _gear(cost, now, want, data):
    row = data.row("gear", cost.goal.key)
    for word, have, goal, steps in (("强化", now.level, want.level, row["levels"]),
                                    ("升星", now.star, want.star, [{f"15:{cost.goal.key}": s["same"], **s["cost"]} for s in row["stars"]])):
        if goal < have:
            cost.notes.append(f"{cost.goal.name}：目标{word} {goal} 比现在的 {have} 低，不用练")
        spend = Counter()
        for step in steps[have:goal]:
            spend.update(step)
        cost.add(f"{word} {have}→{goal}", spend)


def _kibo(cost, now, want, data):
    name, row = cost.goal.name, data.row("kibo", cost.goal.key)
    level, steps = want.level, []
    form = now.form
    while form != want.form:
        following = data.row("kibo", form)["next"]
        steps.append((f"进化成{data.row('kibo', following['to'])['name']}", following["level"], following["cost"]))
        form = following["to"]
    source = data.term("source")
    if want.source < now.source:
        cost.notes.append(f"{name}：目标{source}比现在低，不用练")
    for node in data.part("source_lines").get(row["line"], [])[now.source:want.source]:
        steps.append((f"{source} {node['stage']}-{node['node']}", node["level"], {**node["cost"], row["echo"]: node["echo"]}))
    need = max((step[1] for step in steps), default=0)
    if need > max(level, now.level):
        level = need
        cost.notes.append(f"{name}：进化或{source}要 {need} 级，等级一起算到 {need} 级")
    _feed(cost, data, "kibo", now, level, "exp:kibo")
    for part, _, spend in steps:
        cost.add(part, spend)
    rule = data.part("potential")
    for attr, goal in want.potential.items():
        have = now.potential.get(attr, 1)
        if goal > have:
            cost.add(f"{attr}{data.term('potential')} {have}→{goal}",
                     {rule["fruit"][attr]: math.ceil((goal - have) * rule["need"] / rule["gives"])})
    for key in want.factors:
        factor = data.part("factors")[key]
        if key in now.factors:
            continue
        if factor["fruit"]:
            cost.add(f"因子 {factor['name']}", {factor["fruit"]: 1})
        else:
            cost.notes.append(f"{name}：因子「{factor['name']}」没有对应的果实，只能靠突变碰，算不出次数")
    cost.want = replace(want, level=max(level, now.level))
