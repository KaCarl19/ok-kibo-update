"""排期：缺的材料去哪个副本刷、各几次、共几天。总体力最省；每天的体力和每周的次数不会超。

先扣掉库存，剩下的分两类：要花体力刷的一起解一道整数题（副本次数、合成、兑换同时考虑）；不花体力就能收集的只列来源。
"""
from __future__ import annotations

import math
import time
from collections import Counter
from dataclasses import dataclass, field

from .cost import cost_of, total
from .data import GOLD
from .solver import solve
from .sources import Stage, allowance, gatherable, recipes_for, stage_limit, stages, stages_for, ways

SURE = 1.2816           # 正态分布九成把握对应的倍数
WEEKS = 60              # 不花体力的限次副本，最多等这么多周
LONGEST = 1000          # 日程最多列这么多天


@dataclass(frozen=True)
class Run:
    stage: Stage
    count: int          # 按平均掉落要打几次
    safe: int           # 手气差一些，约九成把握够用的次数
    why: tuple          # 主要是为了哪几种材料


@dataclass(frozen=True)
class Gather:
    key: str
    missing: int        # 还差多少；副本顺带掉的已经扣掉
    ways: tuple


@dataclass(frozen=True)
class Stuck:
    key: str
    missing: int
    why: str


@dataclass(frozen=True)
class Day:
    number: int
    runs: tuple         # ((副本, 次数), ...)
    left: int           # 打完还剩多少体力，留到第二天


@dataclass(frozen=True)
class Bottleneck:
    key: str
    kind: str           # week：卡在每周次数；stamina：不缺它最省体力；none：少缺哪一种都省不了
    saves: int          # 不缺它的话能省多少体力
    days: int           # 能省多少天


@dataclass
class Plan:
    request: object
    costs: list
    need: dict
    gap: dict                                       # 扣掉库存还差多少；能靠合成补上的也先算在里面
    runs: list = field(default_factory=list)
    crafts: list = field(default_factory=list)      # [(配方, 次数)]
    swaps: list = field(default_factory=list)       # [(兑换, 次数)]
    boxes: list = field(default_factory=list)       # [(盒子开成什么, 次数)]，写法和配方一样
    gather: list = field(default_factory=list)
    stuck: list = field(default_factory=list)
    daily: list = field(default_factory=list)
    stamina: int = 0
    bound: float = 0
    proven: bool = True
    safe_stamina: int = 0
    safe_days: int = 0
    bottleneck: Bottleneck | None = None

    @property
    def days(self):
        return len(self.daily)

    @property
    def cut(self):
        """日程没列完：按现在的体力要 LONGEST 天以上。"""
        return sum(n for day in self.daily for _, n in day.runs) < sum(run.count for run in self.runs)

    @property
    def complete(self):
        """刷完这份清单（加上自己收集的）目标就能达到；有刷不到的材料就是 False。"""
        return not self.stuck


def pooled(data, stock):
    """库存里的经验道具折成经验池。"""
    found = Counter()
    for key, count in stock.items():
        pool = data.pool(key)
        found[pool[0] if pool else key] += count * pool[1] if pool else count
    return found


class _Problem:
    """把一份缺口写成整数题。farm：要靠这道题凑够的材料；别的材料只有扣掉自己要用的以后还多出来的，才能拿去合成和兑换。"""

    def __init__(self, data, request, need, stock, ready, farm):
        self.data, self.request = data, request
        self.recipes = recipes_for(data, request)
        self.need = {key: need[key] - stock.get(key, 0) for key in farm}       # 都是正数
        self.spare = {key: max(0, count - need.get(key, 0)) for key, count in stock.items()}
        depth = {}

        def deep(key):
            if key not in depth:
                depth[key] = 0
                depth[key] = max((1 + deep(use) for row in self.recipes if row["make"] == key for use in row["use"]), default=0)
            return depth[key]

        free = {ticket for ticket, count in request.options.weekly.items() if count > 0}
        earned = {key for stage in ready if self.is_free(stage) and set(stage.tickets) <= free for key in stage.gain}
        wanted, self.swaps, self.boxes = set(farm), [], []
        while True:
            before = len(wanted)
            self.recipes_used = [row for row in self.recipes if row["make"] in wanted]
            self.swaps = [row for row in data.part("shops") if row["make"] in wanted and GOLD not in row["use"]
                          and all(self.spare.get(key, 0) >= count or key in earned for key, count in row["use"].items())
                          and (request.level is None or row.get("player", 0) <= request.level)]
            self.boxes = [{"use": {row["use"]: 1}, "make": make, "count": count} for row in data.part("boxes")
                          if self.spare.get(row["use"], 0) > 0 for make, count in row["choices"].items() if make in wanted]
            wanted |= {key for row in self.recipes_used + self.swaps + self.boxes for key in row["use"]}
            if len(wanted) == before:
                break
        self.keys = sorted(wanted)
        self.recipes_used.sort(key=lambda row: deep(row["make"]))
        useful = [stage for stage in ready if any(key in wanted for key in stage.gain)]
        self.free = self.best_only([stage for stage in useful if self.is_free(stage) and set(stage.tickets) <= free])
        self.paid = self.best_only([stage for stage in useful if not self.is_free(stage)])
        self.turns = self.boxes + self.swaps + self.recipes_used       # 不花体力、拿材料换材料的做法，低级的在前
        self.tickets = sorted({ticket for stage in self.free for ticket in stage.tickets})

    @staticmethod
    def is_free(stage):
        return stage.stamina == 0

    def best_only(self, found):
        """处处不如另一个的副本不用进题目；一样好时留容易的那个。"""
        def mean(stage, key):
            return stage.gain[key].mean if key in stage.gain else 0

        def worse(a, b):
            if a.stamina < b.stamina or any(n > a.tickets.get(ticket, 0) for ticket, n in b.tickets.items()):
                return False
            more = [mean(b, key) - mean(a, key) for key in self.keys]
            return min(more) > -1e-9 and (a.stamina > b.stamina or max(more) > 1e-9 or (a.recommend, a.id) > (b.recommend, b.id))
        return [a for a in found if not any(a is not b and worse(a, b) for b in found)]

    def solve(self, weeks=0, need=None, gain=None, least=(), seconds=.45):
        """weeks：不花体力的限次副本能用几周的票。gain(副本, 材料)：每次算多少。least：每个副本至少几次。"""
        need = {**self.need, **(need or {})}
        gain = gain or (lambda stage, key: stage.gain[key].mean if key in stage.gain else 0)
        rows = self.keys + self.tickets
        base = [need[key] if key in need else -self.spare.get(key, 0) for key in self.keys]
        base += [-weeks * self.request.options.weekly[ticket] for ticket in self.tickets]
        columns, cost, limit = [], [], []

        def add(change, price=0, most=math.inf):
            columns.append([change.get(key, 0) for key in rows])
            cost.append(price)
            limit.append(most)

        for stage in self.paid:
            add({key: gain(stage, key) for key in self.keys}, stage.stamina)
        for stage in self.free:
            add({**{key: gain(stage, key) for key in self.keys}, **{ticket: -count for ticket, count in stage.tickets.items()}})
        for row in self.turns:
            use = {key: -count for key, count in row["use"].items()}
            add({**use, row["make"]: use.get(row["make"], 0) + row["count"]}, 0, row.get("stock") or math.inf)
        for j, n in enumerate(least):
            for i in range(len(rows)):
                base[i] -= columns[j][i] * n
        answer = solve(cost, [list(row) for row in zip(*columns)] if columns else [[] for _ in rows], base, limit, seconds)
        if answer is None:
            return None
        counts = [n + (least[j] if j < len(least) else 0) for j, n in enumerate(answer.counts)]
        return _Answer(self, counts, answer)


class _Answer:
    def __init__(self, problem, counts, answer):
        a = len(problem.paid) + len(problem.free)
        b = a + len(problem.boxes)
        c = b + len(problem.swaps)
        self.runs = {stage: n for stage, n in zip(problem.paid + problem.free, counts) if n}
        self.paid = counts[:len(problem.paid)]
        self.boxes = [(row, n) for row, n in zip(problem.boxes, counts[a:b]) if n]
        self.swaps = [(row, n) for row, n in zip(problem.swaps, counts[b:c]) if n]
        self.crafts = [(row, n) for row, n in zip(problem.recipes_used, counts[c:]) if n]
        self.stamina = sum(stage.stamina * n for stage, n in self.runs.items())
        self.extra = self.stamina - answer.cost         # least 里先定下的那部分体力
        self.bound, self.proven = answer.bound + self.extra, answer.proven


def make_plan(request, data):
    costs = [cost_of(goal, data) for goal in request.goals]
    need, stock = total(costs), pooled(data, request.stock)
    plan = Plan(request, costs, need, {key: n - stock[key] for key, n in need.items() if n > stock[key]})
    if not plan.gap:
        return plan
    ready, locked = stages_for(data, request)
    given = {key for stage in ready for key in stage.gain}
    farm = {key for key in plan.gap if not gatherable(data, key) or request.options.farm_free and key in given}
    problem = _Problem(data, request, need, stock, ready, farm)
    answer, weeks = _least(problem, request)
    if answer is None:
        plan.stuck = [Stuck(key, plan.gap[key], _why_stuck(key, problem, locked, data)) for key in _out_of_reach(problem)]
        problem = _Problem(data, request, need, stock, ready, farm - {row.key for row in plan.stuck})
        answer, weeks = _least(problem, request)
    order = _order(answer, costs, problem, data)
    plan.daily = _calendar(order, request, data)
    safe = _safe(problem, answer, weeks) or answer
    why = {stage: _reasons(stage, answer, plan.gap, problem) for stage in answer.runs}
    plan.runs = [Run(stage, n, max(n, safe.runs.get(stage, 0)), why[stage]) for stage, n in order]
    more = [Run(stage, 0, n, _reasons(stage, safe, plan.gap, problem)) for stage, n in safe.runs.items() if stage not in answer.runs]
    plan.runs += more
    plan.crafts, plan.swaps, plan.boxes = answer.crafts, answer.swaps, answer.boxes
    plan.stamina, plan.bound, plan.proven = answer.stamina, answer.bound, answer.proven
    plan.safe_stamina = sum(run.stage.stamina * run.safe for run in plan.runs)
    plan.safe_days = len(_calendar([(run.stage, run.safe) for run in plan.runs], request, data))
    plan.gather = _gather(plan.gap, farm, answer, data)
    plan.bottleneck = _bottleneck(plan, problem, answer, weeks, request, data)
    return plan


def _least(problem, request):
    """总体力最省的排法，凑不够返回 None。用到每周限次、不花体力的副本时，等得越久票越多、体力越省，
    所以要定下等几周：取「这么多周正好排得完」的最小周数，折半找。"""
    if not problem.free:
        return problem.solve(), 0

    def days(answer):
        return len(_calendar(list(answer.runs.items()), request, problem.data))

    without = problem.solve(0, seconds=.05)         # 不靠限次副本要几天，就最多等这么久
    if not without and not problem.solve(WEEKS, seconds=.05):
        return None, 0
    low, high = 1, min(WEEKS, max(1, math.ceil(days(without) / 7))) if without else WEEKS
    while low < high:
        weeks = (low + high) // 2
        answer = problem.solve(weeks, seconds=.03)
        if answer and days(answer) <= 7 * weeks:
            high = weeks
        else:
            low = weeks + 1
    return problem.solve(high, seconds=.4), high


def _calendar(order, request, data):
    """按天排：每天先打每周限次的，再按目标的先后打；剩的体力留到第二天。order：[(副本, 次数)]。"""
    todo = [[stage, n] for stage, n in sorted(order, key=lambda row: not row[0].tickets) if n]
    each = {ticket: n for stage, _ in todo for ticket, n in allowance(data, stage, request.options.weekly).items()}
    left = {ticket: min(n, request.stock.get(ticket, n)) for ticket, n in each.items()}
    have, days = request.options.fuel, []
    while any(n for _, n in todo) and len(days) < LONGEST:
        number = len(days) + 1
        if number > 1 and (request.options.weekday - 2 + number) % 7 == 0:
            left = dict(each)
        have += request.options.per_day
        runs = []
        for row in todo:
            stage, n = row
            uses = {ticket: k for ticket, k in stage.tickets.items() if ticket in left}
            can = min([n] + ([have // stage.stamina] if stage.stamina else []) + [left[ticket] // k for ticket, k in uses.items()])
            if can > 0:
                row[1] -= can
                have -= can * stage.stamina
                for ticket, k in uses.items():
                    left[ticket] -= can * k
                runs.append((stage, can))
        days.append(Day(number, tuple(runs), have))
    return days


def _closure(keys, recipes):
    """这些材料，加上能合成、换成它们的材料。"""
    found = set(keys)
    while True:
        more = {use for row in recipes if row["make"] in found for use in row["use"]} - found
        if not more:
            return found
        found |= more


def _supply(answer, key):
    return sum(stage.gain[key].mean * n for stage, n in answer.runs.items() if key in stage.gain)


def _reasons(stage, answer, gap, problem):
    """打这个副本主要为了什么：缺的材料里，由它供了三成以上的；供得多的在前。"""
    wanted = _closure([key for key in gap if key in problem.keys], problem.turns)
    share = {key: stage.gain[key].mean * answer.runs.get(stage, 0) / _supply(answer, key)
             for key in wanted if key in stage.gain and _supply(answer, key) > 0}
    found = sorted((key for key in share if share[key] >= .3), key=lambda key: (key not in gap, -share[key], key))
    return tuple(found or sorted(share, key=lambda key: -share[key])[:1])


def _order(answer, costs, problem, data):
    """先打排在前面的目标要的。"""
    wants = [_closure([key for _, part in cost.parts for key in part], problem.turns) for cost in costs]
    names = [stage.id for stage in stages(data)]

    def rank(row):
        stage = row[0]
        gap = {key: 1 for key in problem.keys}
        why = _reasons(stage, answer, gap, problem)
        return min((i for i, want in enumerate(wants) if set(why) & want), default=len(wants)), names.index(stage.id)

    return sorted(answer.runs.items(), key=rank)


def _safe(problem, answer, weeks):
    """手气差一些也够用的次数：把随机掉落按「九成把握至少有这么多」折算，再解一遍，次数只多不少。"""
    if not any(stage.gain[key].spread > 0 for stage in answer.runs for key in problem.keys if key in stage.gain):
        return None

    def gain(stage, key):
        drop = stage.gain.get(key)
        want = problem.need.get(key, 0)
        if not drop or drop.spread <= 0 or drop.mean <= 0 or want <= 0:
            return drop.mean if drop else 0
        step = problem.data.smallest_book(key) if key.startswith("exp:") else 1
        want = max(want - step / 2, step / 2)       # 数量是一个一个的，用连续分布估要往回让半个
        noise = SURE * math.sqrt(drop.spread)
        times = ((noise + math.sqrt(noise ** 2 + 4 * drop.mean * want)) / (2 * drop.mean)) ** 2
        return max(drop.low, min(drop.mean, problem.need[key] / times)) if times > 1 else drop.low or drop.mean

    return problem.solve(weeks, gain=gain, least=answer.paid, seconds=.2)


def _gather(gap, farm, answer, data):
    found = []
    for key, missing in gap.items():
        if key in farm:
            continue
        missing -= math.floor(_supply(answer, key))
        if missing > 0:
            found.append(Gather(key, missing, tuple(ways(data, key))))
    return found


def _out_of_reach(problem):
    """哪些材料怎么都凑不够：一种一种加进来，加上就不够的那种不要，剩下的一定凑得齐。"""
    need, found = dict.fromkeys(problem.need, 0), []
    for key in sorted(problem.need):
        if problem.solve(WEEKS, {**need, key: problem.need[key]}, seconds=.02):
            need[key] = problem.need[key]
        else:
            found.append(key)
    return found


def _why_stuck(key, problem, locked, data):
    keys = _closure([key], data.part("recipes"))
    shut = sorted(((key not in stage.gain, stage.player, stage.recommend), why) for stage, why in locked if keys & set(stage.gain))
    if shut:
        return shut[0][1]
    if any(keys & set(stage.gain) for stage in stages(data)):
        return "能刷到它的副本每周要票，你没把票算进来"
    return "没有常驻来源"


def _bottleneck(plan, problem, answer, weeks, request, data):
    if not answer.runs:
        return None
    by_stamina = max(1, math.ceil((plan.stamina - request.options.fuel) / request.options.per_day))
    limits = [(run.count / limit[0], run.why[0]) for run in plan.runs if run.why and (limit := stage_limit(data, run.stage, request.options.weekly))]
    if limits and plan.days > by_stamina:
        return Bottleneck(max(limits)[1], "week", 0, plan.days - by_stamina)
    guess = {key: min((n * stage.stamina / stage.gain[key].mean for stage in problem.paid if key in stage.gain), default=0)
             for key, n in problem.need.items()}
    best, stop = None, time.perf_counter() + .15
    for tried, key in enumerate(sorted(guess, key=lambda key: -guess[key])):
        if tried >= 4 and time.perf_counter() > stop:
            break
        less = problem.solve(weeks, {key: 0}, seconds=.05)
        saves = plan.stamina - less.stamina if less else 0
        if best is None or saves > best.saves:
            days = len(_calendar(list(less.runs.items()), request, data)) if less else plan.days
            best = Bottleneck(key, "stamina" if saves > 0 else "none", max(0, saves), plan.days - days)
    return best
