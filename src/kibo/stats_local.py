"""本机统计：每个刷新点、群落、每张图、每一天扫过几次、出过几只特殊奇波、什么类型。只算数，不联网，不产生任何键鼠输入。

扫过几次来自 swept.py，出过几只来自长期记录 records.py，按表该出几只来自 snap.py 的刷新点资料。
observations 给出能传到云端的那几列，check 管每一格只许是什么样：导出（tools/export_obs.py）和上传（stats_cloud.py）都从这里拿。约定见 docs/spec/special-kibo.md。
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import numpy as np

from src.kibo import snap, swept
from src.kibo.records import HUNT, KINDS, MIMIC, game_day, point_of

UNNAMED = "没认出类型"
ENOUGH = 5               # 出过、或者按表该出不到这么多只时，不下结论
FIELDS = ("version", "day", "map", "point", "kind", "looks")
# 每一列只许长这样。编号和版本最多八位：UID 有九位，混进来也过不去。[0-9] 不写成 \d，那个连全角数字都认
RULES = {"version": "[0-9]{1,8}", "day": "[0-9]{4}-[0-9]{2}-[0-9]{2}", "map": "|".join(snap.REGIONS.values()), "point": "[1-9][0-9]{0,7}",
         "kind": "|".join(("", *KINDS, UNNAMED)), "looks": "[01]"}


@dataclass(frozen=True)
class Day:
    """一个游戏日的一张图。seen：每个刷新点扫到什么程度（swept 的四种）；found：在哪个点出过哪些类型；loose：没对上刷新点的有几只。"""
    day: str
    region: str
    seen: dict
    found: dict
    loose: int = 0


def read(day, region, records, root=None, runs=None):
    """root、runs 是扫过的地方的存档和跑图记录放在哪，默认用玩家的。"""
    book, seen = swept.open_day(day, region, root, runs), {}
    for sid, state in zip(book.spots.ids, book.seen.tolist()):
        point = int(sid.split(".")[1].split("~")[0])
        seen[point] = min(state, seen.get(point, state))        # 每天换地方的奇波有好几处，都扫到才算扫到
    found, loose = {}, 0
    for record in records:
        if record.region == region and game_day(record.time_bj) == day and record.source not in (HUNT, MIMIC):      # 反复打出来的、宝箱里开出来的，不是每天刷出来的那批
            if point_of(record):
                found.setdefault(point_of(record), set()).add(record.kind)
            else:
                loose += 1
    # 同一个点上没认出类型的，和认出来的那只是同一只
    return Day(day, region, seen, {point: sorted(filter(None, kinds)) or [UNNAMED] for point, kinds in found.items()}, loose)


def history(records, root=None, runs=None, since="", until="9999", rest=lambda: None):
    """有跑图记录、扫过的存档、发现记录的每一天、每张图。标成看错了的不算。没存过档的天要从跑图记录重建，每趟零点几秒，放后台线程。
    自己玩时看过的（watch.HandTracker）只有存档：出没出过都要算进来，只在出过的那天算，机会就偏高了。
    rest 每数一天一张图之前叫一次：让一让界面，或者抛个错不数了。数完的都存着档，下次接着来很快。"""
    records = [one for one in records if not one.wrong]
    try:
        starts = [swept.started(p.name) for p in Path(runs or swept.RUNS).iterdir()]
    except OSError:
        starts = []
    flown = {swept.game_day(t + timedelta(days=n)) for t in starts if t for n in (0, 1)}       # 跨凌晨 4 点的要算两天
    days = {(day, region) for day in flown if swept.runs_of(day, runs) for region in snap.REGIONS.values()}
    days |= {(day, region) for day, region in (*swept.kept(root), *((game_day(r.time_bj), r.region) for r in records)) if region in snap.REGIONS.values()}
    got = []
    for key in sorted(days):
        if since <= key[0] <= until:
            rest()
            got.append(read(*key, records, root, runs))
    return [d for d in got if d.found or d.loose or any(state >= swept.MAYBE for state in d.seen.values())]


def interval(count):
    """看到 count 只时，真正的平均数有 95% 的把握落在哪两个数之间（精确泊松区间）。"""
    def at_most(k, mean):
        return math.fsum(math.exp(j * math.log(mean) - mean - math.lgamma(j + 1)) for j in range(k + 1))

    def solve(k, share):
        low, high = 1e-9, 2 * k + 20.
        for _ in range(60):
            mean = (low + high) / 2
            low, high = (mean, high) if at_most(k, mean) > share else (low, mean)
        return low
    return (solve(count - 1, .975) if count else 0.), solve(count, .025)


def _span(low, high):
    return f"每天 {low:.1f} 到 {high:.1f} 只" if high >= 1 else f"每天出一只的机会 {low:.1%} 到 {high:.1%}"


@dataclass
class Tally:
    """一处的账。一个刷新点一个游戏日算扫过一次：4 点才换一批，当天飞几趟看到的都是同一批。"""
    points: set = field(default_factory=set)
    looks: int = 0
    maybe: int = 0           # 其中有几次只是可能扫到
    found: int = 0           # 扫过的时候出过几只
    extra: int = 0           # 没有扫到的记录、或者没对上刷新点的：不能算进概率
    kinds: Counter = field(default_factory=Counter)
    expect: float = 0.       # 扫过这么多次，按刷新表该出几只

    @property
    def enough(self):
        return max(self.found, self.expect) >= ENOUGH

    def per_day(self):
        """这一处全扫一遍，每天平均出几只：(最少, 最多, 按刷新表)。"""
        share = len(self.points) / self.looks
        return tuple(v * share for v in (*interval(self.found), self.expect))

    def words(self):
        if not self.looks:
            return f"没有扫过的记录，碰巧看到过 {self.extra} 只。"
        text = f"扫过 {self.looks} 次" + (f"（{self.maybe} 次只是可能扫到）" if self.maybe else "") + f"，出过 {self.found} 只"
        if self.kinds:
            text += "（" + "、".join(f"{name} {n}" for name, n in self.kinds.most_common()) + "）"
        if self.extra:
            text += f"，另有 {self.extra} 只没有扫过的记录或对不上刷新点，不算进概率"
        if not self.enough:
            return text + "。看得还太少，说不出多久出一只。"
        low, high, usual = self.per_day()
        table = f"{usual:.1f} 只" if high >= 1 else f"{usual:.1%}"
        verdict = "比表里少" if usual > high else "比表里多" if usual < low else "对得上"
        return text + f"。{_span(low, high)}（95% 把握），按刷新表是 {table}，{verdict}。"


def tally(days, by="图"):
    """按「图」「游戏日」「群落」「刷新点」归总：{哪一处: Tally}。本机没有刷新点资料时是空的。"""
    found, tables = {}, {}
    for d in days:
        table = tables.setdefault(d.region, snap.table_for(d.region))
        if table is None:
            continue
        def at(point, site):
            key = {"图": d.region, "游戏日": d.day, "群落": (d.region, site), "刷新点": (d.region, point)}[by]
            return found.setdefault(key, Tally())
        for point, (site, expect) in _points(table).items():
            looked, kinds = d.seen.get(point, 0) >= swept.MAYBE, d.found.get(point, ())
            if not looked and not kinds:
                continue
            spot = at(point, site)
            if looked:
                spot.kinds.update(kinds)
                spot.points.add((d.region, point))
                spot.looks += 1
                spot.maybe += d.seen[point] == swept.MAYBE
                spot.found += len(kinds)
                spot.expect += expect
            else:
                spot.extra += len(kinds)
        if d.loose and by in ("图", "游戏日"):
            at(None, None).extra += d.loose
    return found


def _points(table):
    """{刷新点编号: (群落, 每天按表该出几只)}。每天换地方的几行合成一个。"""
    points = {}
    for row, expect in zip(table.rows, np.exp(table.chance).tolist()):
        points[row["id"]] = row["site"], points.get(row["id"], ("", 0.))[1] + expect
    return points


def observations(days):
    """能给云端的匿名记录，一行是 FIELDS 那六样：资料版本、游戏日、图、刷新点编号、特殊类型、这天扫过几次（0 或 1）。

    扫过没出的类型留空，也要有一行，算概率时当分母；同一天同一个点出过两种就是两行。
    扫过 0 次的是没有跑图记录、碰巧看到的，算概率时不能用。
    """
    rows = []
    for d in days:
        table = snap.table_for(d.region)
        for point in sorted(_points(table)) if table else ():
            looks = int(d.seen.get(point, 0) >= swept.MAYBE)
            rows += [(table.version, d.day, d.region, point, kind, looks) for kind in d.found.get(point) or ([""] if looks else ())]
    return rows


def check(rows):
    """每一格都要是约定好的样子，有一格不对就抛错。云端那边不收别的，所以宁可整份不要，也不漏一格出去。错里不带那个值：它会进日志。"""
    for row in rows:
        if len(row) != len(FIELDS):
            raise ValueError("多了或少了一列")
        for name, value in zip(FIELDS, row):
            if not re.fullmatch(RULES[name], str(value)):
                raise ValueError(f"「{name}」这一列有不该出现的内容")
