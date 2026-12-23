"""小规模整数规划：在够用的次数组合里找花费最小的一种。只用 numpy，不需要另外的求解库。

题目：每一列是一种做法（打一次本、合成一次），每一行是一种材料；做法的次数要是整数，材料要够，总花费最小。
办法：先当成可以打半次的题算出下限，再用割平面和分支把次数逼成整数。下限追上手里的排法，就证明它是最省的。
"""
from __future__ import annotations

import heapq
import itertools
import math
import time
from dataclasses import dataclass

import numpy as np

EPS = 1e-9
FEASIBLE = 1e-7         # 表里的常数项负到这么多才算不够
NUDGE = 1e-6            # 花费相同的做法加一点点差别，免得单纯形原地打转
SLACK = .01             # 上面那点差别累计起来远小于它；算下限时先扣掉
CUT_ROUNDS = 40
STALL_ROUNDS = 6        # 割平面连续这么多轮没把下限抬起来就改用分支


@dataclass(frozen=True)
class Answer:
    counts: tuple       # 每种做法几次
    cost: float
    bound: float        # 再怎么排也不会比它少

    @property
    def proven(self):
        return self.bound >= self.cost - EPS


class _Table:
    """单纯形字典：基变量 = 常数 + 系数 × 非基变量（都 >= 0，非基变量取 0）。最后一行是花费，最后一列是常数。"""

    def __init__(self, body, basic, free, whole):
        self.body, self.basic, self.free, self.whole = body, basic, free, whole

    def copy(self):
        return _Table(self.body.copy(), self.basic.copy(), self.free.copy(), self.whole)

    def add(self, rows, whole):
        """加几条「>= 0」的约束。whole：这条约束的余量是不是一定为整数。"""
        first = len(self.whole)
        self.whole = self.whole + [whole] * len(rows)
        self.body = np.vstack([self.body[:-1], rows, self.body[-1:]])
        self.basic = np.append(self.basic, np.arange(first, first + len(rows)))

    def settle(self, stop=math.inf):
        """对偶单纯形：花费行一直 >= 0，把负的常数项逐个补上。返回 False 表示怎么都不够，或者已经超过 stop。"""
        body = self.body
        for step in itertools.count():
            constants = body[:-1, -1]
            r = int(constants.argmin()) if len(constants) else -1
            if r < 0 or constants[r] >= -FEASIBLE:
                return True
            if body[-1, -1] > stop:
                return False
            usable = np.flatnonzero(body[r, :-1] > EPS * 10)
            if not len(usable):
                return False
            ratio = body[-1, usable] / body[r, usable]
            near = usable[ratio <= ratio.min() + EPS]
            # 比值相同时挑系数最大的，数值最稳；转了太久就按编号挑，保证能停下来
            c = near[body[r, near].argmax()] if step < 2000 else near[self.free[near].argmin()]
            pivot = body[r, c]
            row = body[r] / -pivot
            row[c] = 1 / pivot
            column = body[:, c].copy()
            column[r] = 0
            body[:, c] = 0
            body += np.outer(column, row)
            body[r] = row
            self.basic[r], self.free[c] = self.free[c], self.basic[r]

    def values(self, n):
        x = np.zeros(n)
        for value, name in zip(self.body[:-1, -1], self.basic):
            if name < n:
                x[name] = value
        return x

    def total(self, chosen):
        """几种做法的次数加起来，写成和表里一样的一行。"""
        n, line = len(chosen), np.zeros(self.body.shape[1])
        line += self.body[:-1][[name < n and chosen[name] for name in self.basic]].sum(axis=0)
        line[:-1] += [name < n and chosen[name] for name in self.free]
        return line

    def fractional(self, n):
        """取了小数的次数在哪几行。"""
        part = self.body[:-1, -1] % 1
        return np.flatnonzero((self.basic < n) & (part > 1e-6) & (part < 1 - 1e-6))

    def cuts(self, n, most=25):
        """戈莫里混合整数割：从取了小数的行推出「整数解都满足、现在这个小数解不满足」的约束。"""
        rows = self.fractional(n)
        part = self.body[rows, -1] % 1
        rows = rows[(part > .01) & (part < .99)]
        if not len(rows):
            return 0
        part = self.body[rows, -1] % 1
        best = np.abs(part - .5).argsort()[:most]
        rows, f0 = rows[best], part[best][:, None]
        a = -self.body[rows, :-1]
        whole = np.array([self.whole[name] for name in self.free])
        f = a % 1
        f[f > 1 - 1e-9] = 0
        as_whole = np.where(f <= f0, f, f0 * (1 - f) / (1 - f0))
        as_real = np.where(a > 0, a, -a * f0 / (1 - f0))
        line = np.where(whole, as_whole, as_real)
        line[line < 1e-10] = 0
        size = line.max(axis=1, keepdims=True)
        good = (size[:, 0] > 1e-6) & (size[:, 0] < 1e6)
        if not good.any():
            return 0
        line, size, f0 = line[good], size[good], f0[good]
        self.add(np.hstack([line / size, -(f0 - 1e-9) / size]), False)
        return len(line)

    def drop_idle(self, first):
        """后加的约束里已经不起作用的删掉，表不会越来越大。"""
        keep = np.ones(len(self.body), bool)
        keep[:-1] = (self.basic < first) | (self.body[:-1, -1] < 1e-6)
        self.body, self.basic = self.body[keep], self.basic[keep[:-1]]


def _tidy(row, need):
    """能化成小整数的行就化掉：余量也一定是整数，割平面才有力；其余的只缩放到 1 左右。"""
    for scale in (1, 2, 4, 5, 10, 20, 100):
        a = row * scale
        if np.abs(a - a.round()).max() < 1e-9:
            whole = [int(v) for v in a.round()]
            divisor = math.gcd(*whole) or 1
            return np.array(whole, float) / divisor, float(math.ceil(need * scale / divisor - 1e-9)), True
    size = np.abs(row).max()
    return row / size, need / size, False


class _Fit:
    """原题：检查一组次数够不够、把小数次数补成能用的整数次数。"""

    def __init__(self, cost, gain, need, limit):
        self.cost, self.gain, self.need, self.limit = cost, gain, need, limit
        self.swap = np.flatnonzero((gain < 0).any(axis=0))      # 会消耗材料的做法（合成、兑换）
        self.plain = np.flatnonzero(~(gain < 0).any(axis=0))

    def enough(self, x):
        return bool((self.gain @ x >= self.need - 1e-6).all())

    def craft(self, x):
        """打本次数定了以后，用多出来的材料能换多少换多少（做法按低级到高级排好）。"""
        x = x.copy()
        x[self.swap] = 0
        spare = self.gain @ x - self.need
        for j in self.swap:
            using = self.gain[:, j] < 0
            most = min(self.limit[j], float((spare[using] / -self.gain[using, j]).min()))
            x[j] = max(0, math.floor(most + 1e-9))
            spare += self.gain[:, j] * x[j]
        return x

    def round_up(self, x):
        x = np.minimum(np.ceil(x - 1e-6), self.limit)
        for _ in range(60):
            full = self.craft(x)
            short = self.need - self.gain @ full
            if short.max() <= 1e-6:
                return self.trim(full)
            row = int((short / np.maximum(np.abs(self.gain).max(axis=1), EPS)).argmax())
            able = [j for j in self.plain if x[j] < self.limit[j]]
            feeds = [j for j in able if self.gain[row, j] > 0]
            if not feeds:       # 本身刷不到，只能多刷能合成它的低一级
                makes = [j for j in self.swap if self.gain[row, j] > 0]
                inputs = np.flatnonzero((self.gain[:, makes] < 0).any(axis=1)) if makes else []
                feeds = [j for j in able if any(self.gain[i, j] > 0 for i in inputs)]
            if not feeds:
                return None
            pick = max(feeds, key=lambda j: (self.gain[row, j] / (self.cost[j] + 1), -self.cost[j]))
            x[pick] += max(1, min(self.limit[pick] - x[pick],
                                  math.floor(short[row] / self.gain[row, pick]) if self.gain[row, pick] > 0 else 1))
        return None

    def trim(self, x):
        """去掉多打的次数：贵的先试着减。"""
        for j in sorted(self.plain, key=lambda j: -self.cost[j]):
            while x[j] > 0 and self.cost[j] > 0:
                less = x.copy()
                less[j] -= 1
                less = self.craft(less)
                if not self.enough(less):
                    break
                x = less
        return x

    def least_crafts(self, x):
        """够用就行：把没必要的合成次数减掉，高级的先减。"""
        for j in self.swap[::-1]:
            making = self.gain[:, j] > 0
            spare = (self.gain @ x - self.need)[making] / self.gain[making, j]
            x[j] -= min(x[j], max(0, math.floor(spare.min() + 1e-9))) if len(spare) else x[j]
        return x


def solve(cost, gain, need, limit, seconds=.8):
    """cost[j]：做法 j 一次的花费（>= 0）；gain[i][j]：做法 j 一次得到多少材料 i，负数是消耗；need[i]：至少要多少；
    limit[j]：最多几次。返回 Answer；怎么都不够时返回 None。到时间还没证明最省，就给手里最好的排法和下限。"""
    n = len(cost)
    if not n:
        return Answer((), 0, 0) if all(b <= 0 for b in need) else None
    cost, limit = np.array(cost, float), np.array(limit, float)
    gain, need = np.array(gain, float).reshape(-1, n), np.array(need, float)
    fit = _Fit(cost, gain, need, limit)
    if fit.enough(np.zeros(n)):
        return Answer((0,) * n, 0, 0)
    deadline = time.perf_counter() + seconds
    prices, times = np.unique(cost[cost > 0], return_counts=True)
    unit = math.gcd(*(int(c) for c in prices)) if len(prices) and (prices == prices.round()).all() else 0
    usual = prices[times.argmax()] if len(prices) else 0
    odd = (cost > 0) & (cost != usual) if unit and len(prices) == 2 else None     # 价钱特别的那几种（比如 40 体力的）

    def floor_of(value, fixed=None):
        """小数解的花费 -> 整数解至少要多少。花费都是 10 的倍数时，1234 就等于 1240。
        fixed：价钱特别的那几种已经定死要花多少，余下的只能是平常价的整数倍。"""
        value = max(0., value - SLACK)
        if fixed is not None:
            return fixed + math.ceil(max(0., value - fixed) / usual - 1e-9) * usual
        return math.ceil(value / unit - 1e-9) * unit if unit else value

    rows = [_tidy(a, b) for a, b in zip(gain, need) if b > 0 or (a < 0).any()]
    body = [np.append(a, -b) for a, b, _ in rows]
    whole = [True] * n + [w for _, _, w in rows]
    for j in np.flatnonzero(np.isfinite(limit)):
        line = np.zeros(n + 1)
        line[j], line[-1] = -1, limit[j]
        body.append(line)
        whole.append(True)
    # 差别加起来要远小于 SLACK：先粗估最多会有多少次
    most = sum(b / a[a > 0].min() for a, b in zip(gain, need) if b > 0 and (a > 0).any())
    nudge = min(NUDGE, SLACK / 10 / max(1, most))
    body.append(np.append(cost + nudge * (1 + np.arange(n) / n), 0))
    table = _Table(np.array(body), np.arange(n, n + len(body) - 1), np.arange(n), whole)
    if not table.settle():
        return None
    best, best_cost = None, math.inf

    def offer(x):
        nonlocal best, best_cost
        if x is not None and float(cost @ x) < best_cost - EPS:
            best, best_cost = x, float(cost @ x)

    offer(fit.round_up(table.values(n)))
    first, stalled, bound = len(table.whole), 0, floor_of(table.body[-1, -1])
    for _ in range(CUT_ROUNDS):
        if bound >= best_cost - EPS or stalled >= STALL_ROUNDS or time.perf_counter() > deadline or not table.cuts(n):
            break
        before = table.body[-1, -1]
        if not table.settle():      # 割平面不会割掉整数解：手里有排法还走到这里只能是误差，就如实给出没证完的结果
            return None if best is None else _answer(fit, best, best_cost, bound)
        table.drop_idle(first)
        stalled = stalled + 1 if table.body[-1, -1] - before < .05 * max(unit, 1) else 0
        bound = floor_of(table.body[-1, -1])
        offer(fit.round_up(table.values(n)))

    order = itertools.count()
    heap = [(bound, next(order), table, None)]
    while heap and heap[0][0] < best_cost - EPS:
        bound, _, table, fixed = heap[0]
        if time.perf_counter() > deadline and best is not None:
            return _answer(fit, best, best_cost, bound)
        heapq.heappop(heap)
        rows = table.fractional(n)
        if not len(rows):
            offer(table.values(n).round())
            continue
        by_price = odd is not None and fixed is None
        for child, spent in _split_by_price(table, odd, best_cost) if by_price else ((c, fixed) for c in _split(table, rows, n, best_cost)):
            spent = spent * float(cost[odd][0]) if by_price and spent is not None else spent
            low = floor_of(child.body[-1, -1], spent)
            if low < best_cost - EPS:
                offer(fit.round_up(child.values(n)))
                heapq.heappush(heap, (max(low, bound), next(order), child, spent))
    return None if best is None else _answer(fit, best, best_cost, best_cost)


def _split_by_price(table, odd, stop):
    """价钱特别的做法一共打几次：分成更少、正好、更多三种情况。返回 [(表, 正好几次或 None)]。"""
    line = table.total(odd)
    middle = round(line[-1])

    def limit(sign, edge):
        row = sign * line
        row[-1] = sign * (line[-1] - edge)
        return row

    found = []
    for rows, exact in (([limit(-1, middle - 1)], None), ([limit(-1, middle), limit(1, middle)], middle), ([limit(1, middle + 1)], None)):
        child = table.copy()
        child.add(np.array(rows), True)
        if child.settle(stop + 1):
            found.append((child, exact))
    return found


def _split(table, rows, n, stop, tries=4):
    """挑一个取了小数的次数，分成「不超过」和「至少」两种情况。先各试几个，挑下限抬得最高的。"""
    part = table.body[rows, -1] % 1
    chosen, best = [], -1.
    for r in rows[np.abs(part - .5).argsort()[:tries]]:
        value, line = table.body[r, -1], table.body[r]
        children, rise = [], []
        for sign, edge in ((-1, math.floor(value)), (1, math.ceil(value))):
            child = table.copy()
            extra = sign * line
            extra[-1] = sign * (value - edge)
            child.add(extra[None], True)
            if child.settle(stop + 1):
                children.append(child)
                rise.append(child.body[-1, -1] - table.body[-1, -1])
            else:
                rise.append(1e9)
        score = min(rise) * 10 + max(rise)
        if score > best:
            chosen, best = children, score
    return chosen


def _answer(fit, x, cost, bound):
    x = fit.least_crafts(x.round())
    return Answer(tuple(int(v) for v in x), round(cost, 6), min(round(bound, 6), round(cost, 6)))
