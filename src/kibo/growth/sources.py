"""每种材料从哪来：副本每次期望得多少、花多少体力、每天每周有没有次数限制；还有合成、兑换和不花体力的来源。

期望值按掉落表的权重算，生成资料时已经和游戏里显示的奖励逐条对过（见 docs/spec/growth.md）。
"""
from __future__ import annotations

from dataclasses import dataclass, replace

PERIODS = {"day": "每天", "week": "每周", "month": "每月", "once": "一共"}


@dataclass(frozen=True)
class Drop:
    mean: float
    low: float
    high: float
    spread: float       # 方差，用来估手气差时要多打几次

    def times(self, n):
        return Drop(self.mean * n, self.low * n, self.high * n, self.spread * n * n)

    def __add__(self, other):
        return Drop(self.mean + other.mean, self.low + other.low, self.high + other.high, self.spread + other.spread)


@dataclass(frozen=True, eq=False)
class Stage:
    id: str
    name: str
    kind: str
    stamina: int
    tickets: dict       # 每次另外要的限次票
    player: int         # 要求的账号等级
    story: int          # 要先通关主线委托第几关
    recommend: int
    before: str         # 要先通关的上一难度
    free_first: bool    # 第一次领奖不花体力
    drops: dict         # 材料 -> Drop，原样
    gain: dict          # 同上，但经验道具折成经验池


@dataclass(frozen=True)
class Way:
    kind: str           # stage 副本、recipe 合成、shop 兑换、other 不花体力的来源、none 没有
    text: str
    id: str = ""
    gain: Drop | None = None
    stamina: int = 0
    limit: tuple | None = None      # (次数, day/week/month/once)


def stages(data):
    """全部副本。算一次就记在 data 上，同一份资料里每个副本只有一个对象。"""
    if "stages" in data.memo:
        return data.memo["stages"]
    found = data.memo["stages"] = []
    for row in data.part("stages"):
        drops, gain = {key: Drop(*value) for key, value in row["drops"].items()}, {}
        for key, drop in drops.items():
            pool = data.pool(key)
            key, drop = (pool[0], drop.times(pool[1])) if pool else (key, drop)
            gain[key] = gain[key] + drop if key in gain else drop
        found.append(Stage(row["id"], row["name"], row["kind"], row["stamina"], row["tickets"], row["player"], row.get("story", 0),
                           row["recommend"], row.get("before", ""), row.get("free_first", False), drops, gain))
    return found


def stages_for(data, request):
    """现在能排进计划的副本，和排不了的（附原因）。"""
    ready, locked = [], []
    for stage in stages(data):
        if stage.id in request.options.skip:
            why = "你选了不打"
        elif request.level is not None and stage.player > request.level:
            why = f"要{data.term('player')} {stage.player}"
        elif request.story is not None and stage.story > request.story:
            why = f"要先通关主线 {story_label(data, stage.story)}"
        elif request.options.max_recommend is not None and stage.recommend > request.options.max_recommend:
            why = f"推荐等级 {stage.recommend}，超过你设的 {request.options.max_recommend}"
        elif any(count < stage.tickets[ticket] for ticket, count in allowance(data, stage, request.options.weekly).items()):
            why = "你填的每周次数不够打一次"
        else:
            ready.append(stage)
            continue
        locked.append((stage, why))
    return ready, locked


def story_label(data, number):
    """主线委托第几关 -> 「2-3」这种编号。"""
    return next((row["label"] for row in data.part("stages") if row["id"] == f"story:{number}"), f"第 {number} 关")


def recipes_for(data, request):
    return [row for row in data.part("recipes") if request.story is None or row.get("story", 0) <= request.story]


def amount(value):
    """给人看的数量：整数不带小数，零头最多两位。"""
    return f"{value:,.0f}".replace(",", "") if abs(value - round(value)) < 1e-9 else f"{value:.2f}".rstrip("0").rstrip(".")


def allowance(data, stage, weekly=()):
    """这个副本用的限次票，每周能用几张：玩家填了就按填的（weekly），没填按游戏给的。"""
    given = {ticket: row["per_week"] for ticket, row in data.part("tickets").items()} | dict(weekly)
    return {ticket: given[ticket] for ticket in stage.tickets if ticket in given}


def stage_limit(data, stage, weekly=()):
    """这个副本每周最多打几次；不限次返回 None。"""
    counts = [count // stage.tickets[ticket] for ticket, count in allowance(data, stage, weekly).items()]
    return (min(counts), "week") if counts else None


def ways(data, key):
    """一种材料的全部来源，省体力的副本在前。没有常驻来源时也返回一条，直说没有。"""
    unit, found = "点" if key.startswith("exp:") else "个", []
    for stage in stages(data):
        drop = stage.gain.get(key) or stage.drops.get(key)
        if not drop or drop.mean <= 0:
            continue
        limit = stage_limit(data, stage)
        each = (f"每次 {amount(drop.mean)} {unit}" if drop.low == drop.high else
                f"每次平均 {amount(drop.mean)} {unit}（{amount(drop.low)} 到 {amount(drop.high)}）")
        text = "，".join(filter(None, (f"{stage.name}：{each}", f"{stage.stamina} 体力" if stage.stamina else "不花体力",
                                      f"每周最多 {limit[0]} 次" if limit else "", "第一次不花体力" if stage.free_first else "")))
        found.append(Way("stage", text, stage.id, drop, stage.stamina, limit))
    found.sort(key=lambda way: way.stamina / way.gain.mean)
    if key.startswith("exp:"):      # 经验池：把能顶替的每种经验道具都列出来
        for book, _ in data.books(key):
            found += [replace(way, text=f"{data.name(book)}：{way.text}") for way in _other_ways(data, book)]
    else:
        found += _other_ways(data, key)
    return found or [Way("none", "没有常驻来源")]


def _other_ways(data, key):
    """副本以外的来源：合成、兑换、不花体力就能收集的。"""
    found = [Way("recipe", f"合成：{_goods(data, row['use'])}换 {row['count']} 个") for row in data.part("recipes") if row["make"] == key]
    for row in data.part("shops"):
        if row["make"] == key:
            limit = (row["stock"], row["per"]) if row["stock"] else None
            found.append(Way("shop", f"{row['shop']}：{_goods(data, row['use'])}换 {row['count']} 个"
                             + (f"，{PERIODS[limit[1]]}最多换 {limit[0]} 次" if limit else ""), limit=limit))
    if key in data.part("tickets"):
        found.append(Way("other", f"每周一恢复 {data.part('tickets')[key]['per_week']} 个"))
    row = data.part("items").get(key, {})
    return found + [Way("other", text) for text in (*row.get("where", ()), *row.get("other", ()))]


def _goods(data, use):
    return "、".join(f"{count} 个{data.name(key)}" for key, count in use.items())


def gatherable(data, key):
    """平时不花体力就能收集的：有野外、家园这类来源，或者根本没有副本产出。默认不为它们专门刷本。"""
    if key.startswith("exp:"):
        return not any(key in stage.gain for stage in stages(data))
    return bool(data.part("items").get(key, {}).get("where")) or not _from_stages(data, key, set())


def _from_stages(data, key, seen):
    """能不能靠刷本得到，合成的原料也算。"""
    if any(stage["drops"].get(key) for stage in data.part("stages")):
        return True
    seen.add(key)
    return any(_from_stages(data, item, seen) for row in data.part("recipes") if row["make"] == key for item in row["use"] if item not in seen)
