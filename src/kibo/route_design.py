"""给一张图排整图路线：能出特殊奇波的刷新点全扫到，总用时尽量短。只做计算，不读画面、不发按键。

走法是几块航线，每块从一个传送点起飞。先在 8 米格子上反复小改，找出最省时的一套；再一块一块放进模拟里真的飞，
哪些站位实际没扫到、扫得勉强，哪里擦碰过，就挪那里的航点，变好才留。跑完以后回头补漏也用这一套（catch_up）。约定见 docs/spec/route-design.md。
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from src.kibo import caves
from src.kibo.no_go import walled_off
from src.kibo.route import (BLOCK_APPROACH_COST, BLOCK_CUT_COST_M, BLOCK_FAR_COST, BLOCK_FREE_M, BLOCK_MIN_M, BLOCK_NEAR_M, BLOCK_OVER_COST, Route,
                            Waypoint)
from src.kibo.route_cost import CELL_M, NEVER, SINK, SPEED_MPS, WAYS, slow_start, transfer_s
from src.kibo.swept import DWELL_S, GAP_S, Rule, rule_now
from src.kibo.teleport import lookout

FIRST_M = (40., 30., 50., 20., 60., 80., 110., 140.)    # 第一个航点离落脚处多远，前面的优先：近了软件才会选这个传送点
APART_M = 80.            # 上一块的末尾离下一块的起点要比这远：不到 60 米软件不传送，却照样在空中按一次「退出骑乘」
SURE_M = 12.             # 修边时想让每个站位都富余这么多；太贵就少留一些
SWAY_M, LATE_S = 4., 60. # 实飞和模拟的富余会差几米到十几米：富余 0 米算一半会漏，每多 4 米可能性除以 2.7；漏一个折合多飞几秒（回头补飞）
HIT_S, STUCK_S = 15., 40.          # 模拟里擦碰一次、被困一次，折合多飞几秒
MEND_S = 4.              # 修边以前漏一个站位，补上它大约要多飞这么久；用来在几遍走法里挑一遍
MARK_S = 4.              # 别的趟在这里出过事：周围每 8 米折合多花几秒，穿过去约等于擦碰一次
MORE_M = 4.              # 别的趟漏过的站位，每漏一趟多留这么多余地
SHORT_S = 3.             # 修边的时候，没扫到的每差 1 米折合多飞几秒：差得越少罚得越少，一步一步挪过去才看得出变好
ASIDE_M = 14.            # 出过事的地方，往旁边让开这么远
BALK_M = 20.             # 飞到跟前才发现过不去，原地升了这么多，也算出事
POINT_S = .5             # 每个航点折合多飞几秒：点一多，绕来绕去容易打结，换一趟就不灵了
FIX_M, FAR_M = 50., 1e4  # 差得比前一个还远，靠修边挪不过去；后一个表示根本没看到
ARRIVE_M, LOOK_M = 10., 5.         # 离航点这么近就算到了；软件大约每飞这么远看一眼
STAY_S = 2.              # 补漏的每一程飞到头，软件悬停着再看这么久才传送走（KiboRouteTask._backfill_point）
SPARE_M, CLOSER_M = 15., 20.       # 补漏照估计飞，和模拟比，每个站位的富余 98% 最多乐观 17 米：修边时比平时多留 15 米。再去一遍的，再多留 20 米
ALMOST_M = 10.           # 补漏照估计飞，差这么多以内的真飞起来还可能看得到，差得更多的不去
NO_TIME = "剩下的时间不够了"
TOO_TIGHT = "只有很窄的一小块地方勉强看得到它，飞不准"


@dataclass(frozen=True)
class Spot:
    """一个要扫的站位。x、y 是底图像素，z 是脚下的高度（世界米）；同一个刷新点的几个站位 key 相同。"""
    key: str
    x: float
    y: float
    z: float
    name: str = ""


@dataclass(frozen=True)
class Options:
    rule: Rule | None = None     # 离多近算扫得到，不给就照现在的扫描范围
    transfer_s: float = None     # 传送一次几秒；不给就照这张图的（route_cost.transfer_s）
    block_m: float = 2500.       # 一块飞得比这远、中间又经过传送点附近，就在那里切开；0 是不管。弗利斯 2300 米的两段飞过八趟，高度只差 1 到 4 米
    margin_m: float = 14.        # 找走法时，离扫描范围的边要留多少余地：实际会切弯、往低处偏
    starts: int = 3              # 从头找几遍走法，挑最好的：一遍找得再久，也常常卡在一开始分块分得不好
    search: int = 200_000        # 每遍改多少次。按次数不按时间：同一个种子每次结果都一样
    trims: int = 3               # 放进模拟以后，所有的块修几遍
    tries: int = 15              # 第一遍每块最多改几次；后面几遍只修别的趟出的问题，减半
    run: int = 11                # 修的时候飞模拟里的哪一趟（随机数的种子）
    checks: tuple = (21, 22, 23) # 每修完一遍，换这几趟再飞，看哪里会漏、会出事
    seed: int = 1


def _filled(options, region):
    """没写明的，照这张图、照现在的扫描范围补上。"""
    return replace(options, rule=options.rule or rule_now(), transfer_s=transfer_s(region) if options.transfer_s is None else options.transfer_s)


CATCH_UP = Options(block_m=0., margin_m=30., starts=2, tries=8, search=0)       # 补漏：人在半空等着算，几秒里要排好。search 是 0：照有几处定


@dataclass(frozen=True)
class Block:
    station: object              # route_cost.Station
    points: tuple                # 航点，底图像素
    seconds: float               # 估计用时，含传送
    metres: float


@dataclass(frozen=True)
class Plan:
    region: str
    blocks: tuple
    missed: tuple                # 扫不到的 (Spot, 原因)
    late: tuple = ()             # 能扫到、但修完以后换几趟飞还会漏的 (Spot, 漏了几趟)
    log: tuple = ()              # 每一步的数字

    @property
    def seconds(self):
        return sum(b.seconds for b in self.blocks)

    def routes(self, **meta):
        """每块一个 Route，和随包的整图路线同一种格式。升降不写，按真实地形飞时用不上。"""
        return [Route(f"full-{self.region}-{k:02d}", self.region, [Waypoint(round(x, 1), round(y, 1)) for x, y in b.points],
                      arrive_m=10., replay=True, mesh_metadata={"planner": "route_design", "station": b.station.name, **meta})
                for k, b in enumerate(self.blocks, 1)]

    def save(self, folder, **meta):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for route in self.routes(**meta):
            paths.append(folder / f"{route.name}.json")
            route.save(paths[-1])
        return paths


# ---- 要扫哪些地方 ----


def spots_at(ground, places):
    """snap.stands、snap.places 给的地方，换成排线用的站位。不知道脚下多高的取地表；地表也没有数据的，算扫不到。"""
    def height(p):
        z = ground.surface(p.x, p.y) if p.z is None else p.z
        return math.nan if z is None else z
    return [Spot(p.id.split("~")[0].split(".")[-1], p.x, p.y, height(p), p.name) for p in places]


def shut_in(region, places):
    """places [(x, y)] 里，空气墙围着飞不进去、要传送到首领旁边去看的：[(BossPort, [第几个, …])]。一个首领旁边看不全就多去几个，
    哪个首领旁边都看不到的不在里面。"""
    left, looks = [k for k, at in enumerate(places) if walled_off(region, *at)], []
    while (found := lookout(region, [places[k] for k in left]))[1]:
        port, seen = found
        looks.append((port, [left[i] for i in seen]))
        left = [k for k in left if k not in looks[-1][1]]
    return looks


# ---- 看得到哪些站位 ----


def room(rule, far, high):
    """水平离 far 米、高差 high 米时，离「扫不到」还富余几米；负的是扫不到。"""
    reach = np.sqrt(np.maximum(0., rule.ball ** 2 - np.square(high))) if math.isfinite(rule.ball) else np.full(np.shape(high), np.inf)
    # 超过球半径或高差上限时，没有任何水平距离可达。填 0 会把正上方当成刚好够得着。
    inside = np.isfinite(high) & np.isfinite(far) & (np.abs(high) <= min(rule.ball, rule.tall))
    return np.where(inside, np.minimum(reach, rule.flat) - np.where(inside, far, 0.), -np.inf)


def moments(rule, spots, scale, looks):
    """照软件看的每一拍 [(秒, x, y, 高度)] 算：从哪一拍起接连看够了 1.5 秒，这期间每个站位最远时还富余几米。
    返回 (每一次的时刻, 那时在哪, 富余表)。规矩和 swept.py 的「确认扫到」、决定补飞的 coverage.py 一样：有一拍认不出位置（是空的），
    或者两拍隔了 1.5 秒以上，就重新等。"""
    at, known = np.array([(s.x * scale, s.y * scale, s.z) for s in spots]).reshape(-1, 3), np.isfinite(looks[:, :4]).all(axis=1)
    lost, looks = np.cumsum(~known)[known], looks[known]
    t, here = looks[:, 0], looks[:, 1:3] * scale
    least = room(rule, np.hypot(here[:, :1] - at[:, 0], here[:, 1:] - at[:, 1]), looks[:, 3, None] - at[:, 2])
    gap = np.diff(t, prepend=t[:1])
    part = lost + np.cumsum((gap > GAP_S) | (gap < 0.))                   # 同一个数的拍才是接连的
    first, last = np.arange(len(t)), np.empty(len(t), dtype=np.intp)
    # searchsorted 只能在有序的一段里找。时间倒退要分开查，不能把前后两眼拼起来。
    back = np.flatnonzero(gap < 0.)
    for start, end in zip(np.r_[0, back], np.r_[back, len(t)]):
        clock = t[start:end]
        last[start:end] = start + np.searchsorted(clock, clock + DWELL_S - 1e-6)
    good = part == np.append(part, -1)[last]
    first, last = first[good], last[good]
    whole = least[first]
    for k in range(1, (last - first).max(initial=0) + 1):
        more = first + k <= last
        whole[more] = np.minimum(whole[more], least[first[more] + k])
    return (t[first] + t[last]) / 2, (here[first] + here[last]) / 2, whole


def flown_room(rule, spots, scale, flights):
    """每个站位看得最清楚的那一次，最远时还富余几米；负的是没扫到。flights：每一块飞的时候软件看的那些拍。"""
    best = np.full(len(spots), -np.inf)
    for looks in flights:
        best = np.maximum(best, moments(rule, spots, scale, looks)[2].max(0, initial=-np.inf))
    return best


class Sight:
    """view[方向][格子]：飞过那里时看得到哪些站位，记成一个整数的各个二进制位；always[格子] 是不管朝哪边飞都看得到的。
    cells[站位]：停在哪些格子看得到它。离扫描范围的边都要富余 margin_m 米；那样能停的不到五格的，少留一些。reached：每格飞不飞得到。"""
    HIGH_M = 2.              # 高差多算这么多
    MOST = 4000              # 每个站位最多记几格：范围一大，看得到一处的有六万格，全记要占好几百兆，用的时候本来也只挑几十格

    def __init__(self, sky, spots, rule, margin_m, reached):
        self.sky, self.spots, self.rule, self.reached = sky, tuple(spots), rule, reached
        self.view, self.always, self.cells = [[0] * sky.size ** 2 for _ in range(WAYS)], [0] * sky.size ** 2, []
        if math.isfinite(rule.ball) and math.isinf(rule.flat) and math.isinf(rule.tall):
            self._look_round(margin_m)
            return
        for k in range(len(self.spots)):
            (cells, rooms), margin = self.window(k), margin_m
            free = reached[cells] & (not caves.room(sky.region, self.spots[k].x, self.spots[k].y, self.spots[k].z))      # 隔着空气墙、洞顶飞过，账上不算看过
            while True:
                seen = [free & (r >= margin) for r in rooms]
                some, every = np.logical_or.reduce(seen), np.logical_and.reduce(seen)
                if margin <= 0. or some.sum() >= 5:
                    break
                margin = max(0., margin - 1.)
            for side, on in zip((*self.view, self.always), (*seen, every)):
                for c in cells[on].tolist():
                    side[c] |= 1 << k
            self.cells.append(cells[every if every.sum() >= 5 else some])

    def _look_round(self, margin_m):
        """判据是个球的时候一次算一整片，和上面一格一格算的一样：范围一大，那样算一张图要几分钟。"""
        sky, n = self.sky, self.sky.size
        bits = np.zeros((WAYS + 1, n, n, len(self.spots) // 64 + 1), np.uint64)        # 最后一层是不管朝哪边飞都看得到的
        high, free, ball = np.stack(sky.high).astype(np.float32), self.reached.reshape(n, n), self.rule.ball ** 2
        for k, s in enumerate(self.spots):
            i0, i1, j0, j1, far = self._around(k)
            away = (high[:, j0:j1, i0:i1] - np.float32(s.z)).__abs__() + np.float32(self.HIGH_M)
            away *= away
            here = free[j0:j1, i0:i1] & (not caves.room(sky.region, s.x, s.y, s.z))              # 隔着空气墙、洞顶飞过，账上不算看过
            margin = margin_m
            while True:
                seen = (away + ((far + margin) ** 2).astype(np.float32) <= ball) & here
                some = seen.any(0)
                if margin <= 0. or np.count_nonzero(some) >= 5:
                    break
                margin = max(0., margin - 1.)
            every = seen.all(0)
            bits[:WAYS, j0:j1, i0:i1, k >> 6] |= seen.astype(np.uint64) << np.uint64(k & 63)
            bits[WAYS, j0:j1, i0:i1, k >> 6] |= every.astype(np.uint64) << np.uint64(k & 63)
            j, i = np.nonzero(every if np.count_nonzero(every) >= 5 else some)
            skip = len(j) // self.MOST + 1
            self.cells.append(((j + j0) * n + i + i0)[::skip])
        wide = bits.shape[3] * 8
        for side, layer in zip((*self.view, self.always), bits.reshape(WAYS + 1, n * n, -1)):
            rows, raw = np.flatnonzero(layer.any(1)), layer.tobytes()
            for c in rows.tolist():
                side[c] = int.from_bytes(raw[c * wide:(c + 1) * wide], "little")

    def _around(self, k):
        """站位 k 看得到的那一片：(左, 右, 上, 下) 第几格，每格平着离它几米。"""
        sky, s = self.sky, self.spots[k]
        u, v, reach = s.x * sky.scale, s.y * sky.scale, self.rule.reach
        i0, i1, j0, j1 = (min(sky.size, max(0, math.floor(p / CELL_M) + more)) for p, more in ((u - reach, 0), (u + reach, 1), (v - reach, 0), (v + reach, 1)))
        return i0, i1, j0, j1, np.hypot(((np.arange(i0, i1) + .5) * CELL_M - u)[None], ((np.arange(j0, j1) + .5) * CELL_M - v)[:, None])

    def window(self, k):
        """站位 k 周围的格子：(格子编号, 每个方向上离「扫不到」还富余几米)。"""
        sky, s = self.sky, self.spots[k]
        i0, i1, j0, j1, far = self._around(k)
        cells = np.arange(j0, j1)[:, None] * sky.size + np.arange(i0, i1)[None]
        return cells, [room(self.rule, far, np.abs(z[j0:j1, i0:i1] - s.z) + self.HIGH_M) for z in sky.high]


# ---- 找最省时的走法 ----


class Tour:
    """几块航线，每块是一串停靠的格子，从离第一站最省时的传送点飞过去。反复小改：挪一站、去掉、加一站、掉头、搬到别的块、
    两块换尾巴、接起来、拆一片重排。变好就留；开始时偶尔也留变差的，免得卡在半路。"""
    MISS_S = 200.            # 漏一个站位抵得上多飞这么久：再偏的地方专门传送飞一趟也用不了这么久，所以能扫到的一定会去扫
    SCATTER = 40             # 每改这么多次，拆一片重排一次
    CUT_S = 35.              # 太长的一块要在中间切开：每切一刀多传送一次，再从传送点飞回来

    def __init__(self, sky, spots, options, legal=None):
        options = _filled(options, sky.region)
        self.sky, self.rng, self.block_m = sky, random.Random(options.seed), options.block_m or math.inf
        self.toll = options.transfer_s + slow_start(self.block_m)
        # 头顶压着石头的传送点不用：模拟里弗利斯的瀑布湖起飞 12 次有 4 次被困，别的传送点 400 次一次没有
        self.gates = [None if sky.ground.overhead(*s.spot) or not first_point(sky, s, s.spot, legal) else sky.nearest_free(*s.spot) for s in sky.stations]
        if not any(g is not None for g in self.gates):
            raise ValueError("这张图没有能起飞的传送点")
        self.rise = [0. if g is None else sky.takeoff(s, g) for s, g in zip(sky.stations, self.gates)]
        gap = np.min([np.hypot(sky.x - s.icon[0] * sky.scale, sky.y - s.icon[1] * sky.scale) for s in sky.stations], axis=0)
        self._gap, self._legs, self._entries = np.where(gap <= BLOCK_NEAR_M, gap, np.inf).tolist(), {}, {}     # 离最近的传送点多远，远了不会在那里切
        cost, self._back = sky.spread({g: t for g, t in zip(self.gates, self.rise) if g is not None})
        self.inn = np.full(sky.size ** 2, np.inf)                                   # 从最近的传送点飞到每格要几秒，飞不到的是无穷大
        self.inn[list(cost)] = list(cost.values())
        self.sight = sight = Sight(sky, spots, options.rule, options.margin_m, np.isfinite(self.inn))
        # 飞过哪里看得到的。传送落地那几秒不算：人一直骑着，软件这时不记账（12-21、12-22 二十趟实飞两百多次传送，一次都没有）
        self.goal = sum((len(cells) > 0) << k for k, cells in enumerate(sight.cells))

    def leg(self, a, b):
        """直着飞 a 到 b：(几秒, 沿途看到的, 多少米)。"""
        found = self._legs.get((a, b))
        if found is None:
            way, offsets, share, metres = self.sky.stride(a, b)
            pace, view, seconds, seen = self.sky.pace[way], self.sight.view[way], 0., 0
            for o in offsets:
                seconds += pace[a + o]
                seen |= view[a + o]
            found = self._legs[a, b] = seconds * share, seen, metres
        return found

    def entry(self, cell):
        """传送过来再飞到 cell：(几秒, 看到的, 多少米, 第几个传送点, 中间的折点)。"""
        found = self._entries.get(cell)
        if found is None:
            best = math.inf, 0, 0., 0, ()
            for k, gate in enumerate(self.gates):
                if gate is not None:
                    seconds, seen, metres = self.leg(gate, cell)
                    if seconds < NEVER and seconds + self.rise[k] < best[0]:
                        best = seconds + self.rise[k], seen, metres, k, ()
            if best[0] > 1.1 * self.inn[cell] + 1. and cell in self._back:       # 直着飞不过去，或者绕开更快
                line = self.sky.taut(self._back, cell)
                k, legs = self.gates.index(line[0]), [self.leg(a, b) for a, b in zip(line, line[1:])]
                seconds, seen = self.rise[k] + sum(g[0] for g in legs), 0
                for g in legs:
                    seen |= g[1]
                if seconds < best[0]:
                    best = seconds, seen, sum(g[2] for g in legs), k, tuple(line[1:-1])
            found = self._entries[cell] = best
        return found

    def measure(self, run):
        """一块要多久、看得到哪些。"""
        seconds, seen, metres = self.entry(run[0])[:3]
        legs, a = self._legs, run[0]
        for b in run[1:]:
            t, view, far = legs.get((a, b)) or self.leg(a, b)
            seconds, seen, metres, a = seconds + t, seen | view, metres + far, b
        if metres > self.block_m:
            seconds += self.CUT_S * self._cuts(run, metres)
        return seconds + self.toll, seen

    def _cuts(self, run, metres):
        """这么长的一块要切几刀。和 route.block_cuts 同一套算法，先看切一刀划不划算，再按总长估几刀；它从第一个航点量起。"""
        gone, spots, worth = self.entry(run[0])[2] - FIRST_M[0], 0, False
        long = metres - FIRST_M[0]
        whole = BLOCK_OVER_COST * (long - self.block_m)
        for a, b in zip(run, run[1:]):
            front, gone, gap = gone, gone + self.leg(a, b)[2], self._gap[b]
            if gap < math.inf and front >= BLOCK_MIN_M and long - gone >= BLOCK_MIN_M:
                over = max(0., front - self.block_m) + max(0., gap + long - gone - self.block_m)
                spots += 1
                worth |= BLOCK_CUT_COST_M + BLOCK_APPROACH_COST * gap + BLOCK_FAR_COST * max(0., gap - BLOCK_FREE_M) + BLOCK_OVER_COST * over < whole
        return min(spots, max(1, int(long // self.block_m))) if worth else 0

    def total(self, runs):
        seconds, seen = 0., 0
        for run in runs:
            t, view = self.measure(run)
            seconds, seen = seconds + t, seen | view
        return seconds + self.MISS_S * (self.goal & ~seen).bit_count(), seen

    # ---- 补漏 ----

    def fill(self, runs, noise=.3):
        """把没看到的一处一处补上。有的地方要朝对方向飞才看得到，补一次不成就算了，留给后面慢慢改。"""
        parts, able = [self.measure(run) for run in runs], self.goal
        while True:
            left = able
            for part in parts:
                left &= ~part[1]
            if not left:
                return runs
            k = self.rng.choice([k for k, bit in enumerate(bin(left)[:1:-1]) if bit == "1"])
            b, run = self._insert(runs, k, left, noise)
            part = self.measure(run)
            if part[1] >> k & 1:
                runs[b:b + 1], parts[b:b + 1] = [run], [part]
            else:
                able &= ~(1 << k)

    def _rescue(self, runs):
        """改完了还是看不到的，多半要朝特定的方向飞才看得到（崖脚下的，直着过去已经在爬坡了）：另起一块，在旁边挑两格飞过去；比漏掉划算才加。"""
        n = self.sky.size
        for k, cells in enumerate(self.sight.cells):
            cost, seen = self.total(runs)
            if (self.goal & ~seen) >> k & 1 and len(cells) >= 5:                 # 不到五格的飞不准，不去
                ways = []
                for way in range(WAYS):                      # 看得到它的那几格常常是范围边上的一道弧，在弧上挑两格方向总是横着的：起点要顺着看得到的方向退到弧外面六格
                    angle = math.pi * way / WAYS
                    step = round(6 * math.sin(angle)) * n + round(6 * math.cos(angle))
                    for b in cells[::len(cells) // 40 + 1].tolist():
                        if self.sight.view[way][b] >> k & 1:
                            ways += [[a, b] for a in (b - step, b + step) if 0 <= a < n * n and self.sky.open[a]
                                     and self.leg(a, b)[0] < NEVER and self.leg(a, b)[1] >> k & 1]
                past = min(ways, key=lambda run: self.measure(run)[0], default=None)
                if past and self.total([*runs, past])[0] < cost:
                    runs = [*runs, past]
        return runs

    def _insert(self, runs, k, left, noise):
        """补站位 k：在看得到它的格子里挑多花时间最少、顺便看到最多的，插到最省的位置，或者另起一块。返回 (第几块, 那一块变成什么样)。"""
        sky, rng, cells = self.sky, self.rng, self.sight.cells[k]
        skip = len(cells) // 60 + 1
        cells = cells[rng.randrange(skip)::skip] if len(cells) > skip else cells
        x, y, most = sky.x[cells], sky.y[cells], self.toll + self.inn[cells]          # most：最多多花几秒，另起一块
        a, b = (np.array([c for run in runs for c in ends(run)], int) for ends in (lambda run: (-1, *run), lambda run: (*run, -1)))
        if len(a):                                           # 插在 a、b 两站之间；-1 是没有，也就是插在最前面、最后面
            gap = [np.where(q >= 0, np.hypot(sky.x[q] - x.mean(), sky.y[q] - y.mean()), np.inf) for q in (a, b)]
            near = np.argsort(np.minimum(*gap))[:10]
            a, b, speed = a[near], b[near], 9.               # 粗估，连上起伏
            into = np.where(a >= 0, np.hypot(x[:, None] - sky.x[a], y[:, None] - sky.y[a]) / speed, self.inn[cells][:, None])
            out = np.where(b >= 0, np.hypot(x[:, None] - sky.x[b], y[:, None] - sky.y[b]) / speed, 0.)
            extra = into + out - np.where((a >= 0) & (b >= 0), np.hypot(sky.x[a] - sky.x[b], sky.y[a] - sky.y[b]) / speed, np.where(a < 0, self.inn[b], 0.))
            where = extra.argmin(1)
            extra = extra[np.arange(len(cells)), where]
        else:
            extra = np.full(len(cells), np.inf)
        pick, least = (int(cells[most.argmin()]), None), math.inf
        for q in np.argsort(np.minimum(extra, most))[:12].tolist():
            cell = int(cells[q])
            score = (max(0., min(extra[q], most[q])) + 1.5) / max(1, (self.sight.always[cell] & left).bit_count()) ** .8 * (1. + noise * rng.random())
            slot = where[q] if extra[q] < most[q] else None
            if score < least and (slot is None or all(end < 0 or self.leg(end, cell)[0] < NEVER for end in (int(a[slot]), int(b[slot])))):
                pick, least = (cell, slot), score
        cell, slot = pick
        if slot is None:
            return len(runs), [cell]
        slot = int(near[slot])
        for n, run in enumerate(runs):
            if slot <= len(run):
                return n, [*run[:slot], cell, *run[slot:]]
            slot -= len(run) + 1

    # ---- 反复小改 ----

    def _vary(self, runs, stops):
        """随便改一处，返回 {第几块: 改成的样子}；-1 是新的一块，空的是去掉。改不成返回 None。"""
        rand, n = self.rng.random, self.sky.size
        kind, b = rand(), int(rand() * len(runs))
        run = runs[b]
        i = int(rand() * len(run))
        if kind < .6:
            if .42 <= kind < .5:
                return {b: run[:i] + run[i + 1:]}
            reach = 1 + int(4 * rand() ** 2) if kind < .42 else 8
            cell = run[i] + (int(rand() * (2 * reach + 1)) - reach) * n + int(rand() * (2 * reach + 1)) - reach
            if not (0 <= cell < n * n and self.sky.open[cell]):
                return None
            if kind < .42:
                return {b: [*run[:i], cell, *run[i + 1:]]}
            i += rand() < .5
            return {b: [*run[:i], cell, *run[i:]]}
        if kind < .68:
            j = i + 1 + int(rand() * 6)
            return {b: run[:i] + run[i:j][::-1] + run[j:]} if len(run) > 1 else None
        where, x, y = stops
        most = min(9, len(where))
        near = np.argpartition((x - self.sky.x[run[i]]) ** 2 + (y - self.sky.y[run[i]]) ** 2, most - 1)[:most]
        c, j = where[int(near[int(rand() * most)])]
        if (b, i) == (c, j):
            return None
        other, after = runs[c], rand() < .5
        if kind < .82:                                       # 一到三站搬过去
            size = 1 + int(rand() * 3)
            part = run[i:i + size] if rand() < .5 else run[i:i + size][::-1]
            if c != b:
                return {b: run[:i] + run[i + size:], c: other[:j + after] + part + other[j + after:]}
            if i <= j < i + size:
                return None
            rest, j = run[:i] + run[i + size:], j + after - (size if j > i else 0)
            return {b: rest[:j] + part + rest[j:]}
        if c == b:                                           # 切成两块
            return {b: run[:max(i, j)], -1: run[max(i, j):]}
        if kind < .87:
            return {b: run[:i + 1] + other[j + after:], c: other[:j + after] + run[i + 1:]}
        if kind < .93:
            return {b: run[:i + 1] + other[:j + 1][::-1], c: run[i + 1:][::-1] + other[j + 1:]}
        return {b: (run if rand() < .5 else run[::-1]) + (other if after else other[::-1]), c: []}

    def _scatter(self, runs, stops):
        """拆掉一片，重新补。"""
        where, x, y = stops
        if not where:
            return self.fill([])
        middle = self.rng.randrange(len(where))
        near = np.argsort((x - x[middle]) ** 2 + (y - y[middle]) ** 2)[:3 + self.rng.randrange(14)]
        gone = {where[k] for k in near.tolist()}
        rest = [[c for i, c in enumerate(run) if (b, i) not in gone] for b, run in enumerate(runs)]
        return self.fill([run for run in rest if run], .5)

    def _stops(self, runs):
        cells = [c for run in runs for c in run]
        return [(b, i) for b, run in enumerate(runs) for i in range(len(run))], self.sky.x[cells], self.sky.y[cells]

    def solve(self, runs, tries, hot=6., cold=.15):
        """从 runs 开始改 tries 次，返回最好的一套。"""
        rng, goal, miss = self.rng, self.goal, self.MISS_S
        runs = self.fill([list(r) for r in runs])
        if not runs:
            return self._rescue([])
        parts = [self.measure(r) for r in runs]
        flown, stops = sum(p[0] for p in parts), self._stops(runs)      # flown：只算飞和传送，不算漏的
        cost = self.total(runs)[0]
        best, least, heat = [list(r) for r in runs], cost, hot
        for turn in range(1, tries + 1):
            if turn % 64 == 1:
                heat = hot * (cold / hot) ** (turn / tries)
                if len(self._legs) > 2_000_000:
                    self._legs.clear()
            bar = cost - heat * math.log(1. - rng.random())             # 比这便宜就留下
            if not runs or turn % self.SCATTER == 0 and len(stops[0]) > 3:
                trial = self._scatter(runs, stops)
                value = self.total(trial)[0]
                if value >= bar + 2 * (bar - cost):
                    continue
                runs, cost, parts = trial, value, [self.measure(r) for r in trial]
            else:
                change = self._vary(runs, stops)
                if not change:
                    continue
                made = {b: self.measure(run) for b, run in change.items() if run}
                value = flown + sum(m[0] for m in made.values()) - sum(parts[b][0] for b in change if b >= 0)
                if value >= bar:
                    continue
                seen = 0
                for b, part in enumerate(parts):
                    if b not in change:
                        seen |= part[1]
                for part in made.values():
                    seen |= part[1]
                value += miss * (goal & ~seen).bit_count()
                if value >= bar:
                    continue
                cost = value
                pairs = [(change.get(b, run), made.get(b, part)) for b, (run, part) in enumerate(zip(runs, parts))]
                if -1 in made:
                    pairs.append((change[-1], made[-1]))
                pairs = [p for p in pairs if p[0]]
                runs, parts = [p[0] for p in pairs], [p[1] for p in pairs]
            flown, stops = sum(p[0] for p in parts), self._stops(runs)
            if cost < least - 1e-6:
                best, least = [list(r) for r in runs], cost
        return self._rescue(best)


# ---- 放进模拟里飞，照实际改 ----


def first_point(sky, station, goal, legal):
    """第一个航点：朝 goal 的方向，离落脚处几十米。软件是按它挑传送点、查连线的，那里不行就往两边偏一点再试；都不行返回 None。"""
    far, ahead = math.dist(station.spot, goal) * sky.scale, math.atan2(goal[1] - station.spot[1], goal[0] - station.spot[0])
    for turn in (0, 15, -15, 30, -30, 50, -50, 75, -75, 105, -105, 140, -140, 180):
        for metres in FIRST_M:
            if turn or metres < far:
                spot = tuple(a + metres / sky.scale * f(ahead + math.radians(turn)) for a, f in zip(station.spot, (math.cos, math.sin)))
                if sky.open[sky.cell(*spot)] and (legal is None or legal(station, spot)):
                    return spot
    return None


def outline(tour, run, legal=None):
    """一块的航点（底图像素）和从哪个传送点出发。legal(传送点, 点)：软件从那里起飞会不会选这个传送点。"""
    sky, (_, _, _, k, bends) = tour.sky, tour.entry(run[0])
    station, points = sky.stations[k], [sky.pixel(c) for c in (*bends, *run)]
    if math.dist(station.spot, points[0]) * sky.scale > FIRST_M[0] + 10. or legal and not legal(station, points[0]):
        points.insert(0, first_point(sky, station, points[0], legal) or first_point(sky, station, station.spot, legal))     # 后一个一定找得到，不然这个传送点不会用
    return tidy(points, station.spot, sky.scale), station


def tidy(points, spot, scale):
    """去掉挨在一起的点；只剩一个点时，在它后面几米再补一个：只有一个点、或者有重复点的，软件会当成坏路线。"""
    out = []
    for p in points:
        if not out or math.dist(p, out[-1]) * scale > 1.:
            out.append(tuple(p))
    if len(out) == 1:
        far = math.dist(spot, out[0]) * scale
        way = ((out[0][0] - spot[0]) * scale / far, (out[0][1] - spot[1]) * scale / far) if far > 1. else (1., 0.)
        out.append((out[0][0] + 5. * way[0] / scale, out[0][1] + 5. * way[1] / scale))
    return out


class _Line:
    """修边用的一块：航点（地图米）和它在模拟里飞的那一趟。"""

    def __init__(self, station, points, flight, trimmer, index=None):
        """index：改之前的第几个航点，现在是第几个。"""
        self.station, self.points, self.flight, self.index, sight, sky = station, points, flight, index, trimmer.sight, trimmer.sky
        shape = len(points), len(sight.spots)
        self.room, self.spot = np.full(shape, -FAR_M), np.zeros((*shape, 2))       # [航段, 站位]：飞这一段时最多富余几米、那时人在哪
        t, here, whole = moments(sight.rule, sight.spots, sky.scale, flight.looks)
        leg = np.searchsorted(flight.passed[:-1], t, side="right")
        for i in np.unique(leg):
            rows = np.nonzero(leg == i)[0]
            best = whole[rows].argmax(0)
            self.room[i], self.spot[i] = whole[rows][best, np.arange(shape[1])] - trimmer.more, here[rows][best]
        self.seen, self.danger = self.room.max(0), sky.danger(flight.track, trimmer.risk)

    def seconds(self, a=-1, b=-1):
        """从第 a 个航点（-1 是起飞）到第 b 个（-1 是最后一个）折合几秒：擦碰、被困、经过容易出事的地方都算上。"""
        f = self.flight
        begin, end = 0. if a < 0 else f.passed[a], f.passed[b]
        near = np.interp((begin, end), f.track[:, 0], self.danger)
        events = [(t, more) for t, more in f.jumps] + [(row[0], HIT_S) for row in f.hits] + [(row[0], STUCK_S) for row in f.stuck]      # jumps：中间传送比模拟里多花的
        return end - begin + near[1] - near[0] + sum(more for t, more in events if begin <= t < end)


class _Trimmer:
    """照实际航迹一块一块修：哪个站位差几米，就把旁边的航点往它那边挪，或者插一个看得到它的点；有富余的往里收，路就短了。
    每改一次都重新飞，真的变好才留。"""
    STEPS = (1., 0), (1., 1), (2., 0), (1., 2), (.5, 0), (1.5, 0)        # 一直没变好时依次试：（按算出来的几倍去挪，补漏时插几个点；0 是不插，挪旁边的）

    def __init__(self, sky, sight, goal, fly, legal, run):
        self.sky, self.sight, self.fly, self.legal, self.run = sky, sight, fly, legal, run
        self.goal = np.array([goal >> k & 1 for k in range(len(sight.spots))], bool)
        self.at = np.array([(s.x, s.y) for s in sight.spots]) * sky.scale
        self.risk, self.marks, self.more = sky.risk.copy(), [], np.zeros(len(sight.spots))      # 别的趟出过事的地方、每个站位多留几米
        self.extra = 0.                                      # more 里有几米是一律多留的：刚好看得到的也显得差很多，这几米不能算

    def line(self, station, points, index=None):
        return _Line(station, points, self.flight(station, points, self.run), self, index)

    def flight(self, station, points, run):
        return self.fly([tuple(p / self.sky.scale) for p in points], station, run)

    def check(self, lines, runs):
        """换几趟再飞：漏了的站位以后多留余地，出过事的地方记下来以后躲开。返回每一趟 (几秒, 漏了哪些, 擦碰和被困几次)。"""
        rows, sky = [], self.sky
        for run in runs:
            flights = [self.flight(l.station, l.points, run) for l in lines]
            late = self.goal & (flown_room(self.sight.rule, self.sight.spots, sky.scale, [f.looks for f in flights]) < 0.)
            self.more += MORE_M * late
            for _, x, y in [e for f in flights for e in self.trouble(f)]:
                near = np.hypot(sky.x - x * sky.scale, sky.y - y * sky.scale).reshape(self.risk.shape) <= ASIDE_M
                self.risk[near] = np.maximum(self.risk[near], sky.risk[near] + MARK_S)
                self.marks.append((x, y))
            rows.append((sum(f.seconds for f in flights), np.nonzero(late)[0].tolist(), sum(len(f.hits) + len(f.stuck) for f in flights)))
        return rows

    def trouble(self, flight):
        """这一趟出事的 [(秒, x, y)]：擦碰、被困、甩进不能进的地方（取中间那一刻）、被高墙挡住在原地猛升（取开始升的那一刻）。"""
        track, spans = flight.track[flight.track[:, 0] > 0.], lambda on: np.flatnonzero(np.diff(on.astype(int), prepend=0, append=0)).reshape(-1, 2)
        t = np.arange(0., track[-1, 0], .5)
        x, y, z = (np.interp(t, track[:, 0], track[:, k]) for k in (1, 2, 3))
        stuck = (np.hypot(np.diff(x), np.diff(y)) * self.sky.scale < 1.5) & (np.diff(z) > 2.)
        balked = [(t[a], x[a], y[a]) for a, b in spans(stuck) if z[b] - z[a] > BALK_M and z[a] - (self.sky.ground.surface(x[a], y[a]) or 0.) > 5.]       # 从地上起飞的不算
        return [*flight.hits, *flight.stuck, *(tuple(track[(a + b) // 2, :3]) for a, b in spans(self.sky.inside(track))), *balked]

    def late(self, room):
        """每个站位最多富余 room 米，漏扫折合罚几秒：富余得少也有可能漏，已经漏的重罚。"""
        room = room[self.goal]
        return (LATE_S / (1. + np.exp(np.clip(room / SWAY_M, -50., 50.))) + Tour.MISS_S * (room < 0.) + SHORT_S * np.clip(-room, 0., 30. + self.extra)).sum()

    def cost(self, line, others):
        """这一块折合几秒。others 是别的块扫到的。"""
        return line.seconds() + POINT_S * len(line.points) + self.late(np.maximum(line.seen, others))

    def improve(self, lines, tries, say=lambda text: None):
        """每一块试着改 tries 次。"""
        for n in range(len(lines)):
            say(f"修第 {n + 1}/{len(lines)} 块")
            others, idle = np.max([l.seen for k, l in enumerate(lines) if k != n] or [np.full_like(lines[n].seen, -FAR_M)], axis=0), 0
            for _ in range(tries):
                if idle == len(self.STEPS):
                    break
                step, stops = self.STEPS[idle]
                fixes = sum([self._dodge(lines[n], 1 if idle % 2 else -1), self._short(lines[n], others, stops)][::-1 if idle % 2 else 1], [])
                near = {e[1] + k for e in fixes for k in (-1, 0, 1)} if idle else ()       # 一起改没用，多半是旁边的点往里收，和躲、补漏抵消了：先不收
                edits = {}
                for e in fixes + [e for e in self._loose(lines[n], others, drop=not idle) if e[1] not in near]:
                    edits.setdefault((e[0] == "加", e[1]), e)               # 同一个地方一次只改一处；躲和补漏轮流优先
                trial = self._better(lines[n], list(edits.values()), step, others)
                lines[n], idle = (trial, 0) if trial else (lines[n], idle + 1)
        return lines

    def _better(self, line, edits, step, others):
        """几处一起改，飞一趟；有的地方改了没用就撤掉那几处，再飞一趟。整块真的变好就返回新的一块，否则 None。"""
        trial = self._changed(line, edits, step)
        good = [e for e in edits if trial and self._helps(line, trial, e, others)]
        if len(good) < len(edits):
            trial = self._changed(line, good, step)
        return trial if trial and self.cost(trial, others) < self.cost(line, others) - .1 else None

    def _changed(self, line, edits, step):
        points, index = self._apply(line, edits, step)
        return points and self.line(line.station, points, index)

    def _helps(self, line, trial, edit, others):
        """这一处改动在它前后几段里划不划算：省了几秒、扫得稳不稳，一起算。别的地方按没改时算。"""
        last = len(line.points) - 1
        lo, hi = max(-1, edit[1] - 2), min(last, edit[1] + 1)
        a, b = trial.index[lo] if lo >= 0 else -1, trial.index[hi] if hi < last else len(trial.points) - 1
        away = np.maximum(np.delete(line.room, np.s_[lo + 1:hi + 1], axis=0).max(0, initial=-FAR_M), others)
        was, now = (self.late(np.maximum(l.room[i + 1:j + 1].max(0, initial=-FAR_M), away)) + l.seconds(i, j) + POINT_S * (j - i)
                    for l, i, j in ((line, lo, hi), (trial, a, b)))
        return now < was

    # 下面几个各想一种改法，返回 [(挪、加还是去, 第几个点, 从哪里, 挪多少)]，「加」是加在那个点前面

    def _dodge(self, line, side):
        """出过事的地方（这一趟的，和别的趟在旁边出过的）：甩进不能进的地方，就把那里的航线往外推；别的就在那里加一个往旁边让开的点，
        先让一边，不行再让另一边。"""
        edits, points, track, scale = [], line.points, line.flight.track, self.sky.scale
        events = self.trouble(line.flight)
        for x, y in self.marks:
            far = np.hypot(track[:, 1] - x, track[:, 2] - y)
            if far.min() * scale < ASIDE_M:
                events.append((track[far.argmin(), 0], x, y))
        for t, x, y in events:
            spot, leg = np.array((x, y)) * scale, min(len(points) - 1, int(np.searchsorted(line.flight.passed, t, side="right")))
            shift = self.sky.way_out(*spot)
            if shift.any():
                shift *= 1. + 6. / np.hypot(*shift)
            else:
                along = points[leg] - (points[leg - 1] if leg else np.array(line.station.spot) * scale)
                shift = np.array((-along[1], along[0])) / max(1e-9, np.hypot(*along)) * side * ASIDE_M
            edits.append(self._push(line, leg, self._share(line, leg, spot), shift))
        return edits

    def _share(self, line, leg, spot):
        """spot 在这一段的几分之几。"""
        a, b = line.points[leg - 1] if leg else np.array(line.station.spot) * self.sky.scale, line.points[leg]
        return float(np.clip((spot - a) @ (b - a) / max(1e-9, (b - a) @ (b - a)), 0., 1.))

    def _push(self, line, leg, share, shift):
        """把这一段的几分之几那里挪 shift 米：离哪头近就挪哪头的航点，离两头都远就在中间加一个点。"""
        points = line.points
        if leg and .25 < share < .75 and math.dist(points[leg - 1], points[leg]) > 30.:       # 补漏时成对插进来的两个点，隔 36 到 70 米
            return "加", leg, points[leg - 1] + (points[leg] - points[leg - 1]) * share, shift
        i, share = (leg, share) if share >= .5 or not leg else (leg - 1, 1. - share)
        return "挪", i, points[i], shift / max(.4, share)                 # 挪的是一头，中间只动一部分，所以要多挪一些

    def _where(self, line, leg, k):
        """站位 k 在这一段上什么位置看得最清楚：(在这一段的几分之几, 往站位去的方向)。"""
        aim = self.at[k] - line.spot[leg, k]
        return self._share(line, leg, line.spot[leg, k]), aim / max(1e-9, np.hypot(*aim))

    def _needed(self, others):
        """只能靠这一块扫到的站位。"""
        return np.nonzero(self.goal & (others < SURE_M))[0]

    def _short(self, line, others, stops):
        """差几米的站位怎么补：挪最近的航点，在那一段中间加一个点，或者（stops 不是 0）插一两个看得到它的点。"""
        points, room, need, edits = line.points, line.room, self._needed(others), {}
        best = line.seen[need]
        for k in need[np.lexsort((-best, best >= 0.))]:      # 漏的先来，其中差得少的先来
            leg = int(room[:, k].argmax())
            short = SURE_M + 1. - room[leg, k]
            if not 1. < short < FIX_M + self.extra or room[leg, k] < others[k] - 10.:      # 差得太远、别的块更近的，不归这一块管
                continue
            if stops:
                if spot := self._insert(points, leg, k, stops):
                    edits.setdefault(spot[:2], spot)
                continue
            share, aim = self._where(line, leg, k)
            spot = self._push(line, leg, share, aim * min(18., short + 1.))
            was = edits.get(spot[:2])
            size = np.hypot(*spot[3])
            if was is None or size > np.hypot(*was[3]) and was[3] @ spot[3] > .5 * np.hypot(*was[3]) * size:       # 同一处朝同一边：照差得多的挪
                edits[spot[:2]] = spot
        return list(edits.values())

    def _insert(self, points, leg, k, stops):
        """在看得到站位 k 的格子里挑一处，加进附近最顺路的地方。加两个点就是沿着那里飞一小段：只加一个的话，没到跟前就转弯了；
        两个离得太近也不行，除掉转弯前后，中间要够接连看 1.5 秒。"""
        sky, (cells, rooms), ways = self.sky, self.sight.window(k), []
        left = np.where(self.sight.reached[cells], np.minimum.reduce(rooms), -FAR_M)
        fine = left > min(2., left.max() - 3.)               # 哪里都看不清楚的，挑最清楚的那几格
        at, bad = np.column_stack([sky.x[cells[fine]], sky.y[cells[fine]]]), 1.5 * np.maximum(0., SURE_M - left[fine])
        for i in range(max(1, leg - 1), min(len(points), leg + 2) + 1):
            into = np.hypot(*(at - points[i - 1]).T) + bad
            out = bad + (0. if i == len(points) else np.hypot(*(at - points[i]).T) - math.dist(points[i - 1], points[i]))
            near = np.argsort(into + out)[:40]
            gap = np.hypot(*(at[near][:, None] - at[near][None]).transpose(2, 0, 1))
            more = into[near][:, None] + gap + out[near][None] + (0. if stops == 1 else np.where((gap < 36.) | (gap > 70.), np.inf, 0.))
            more = np.diag(more) if stops == 1 else more
            for q in np.argsort(more, axis=None)[:12].tolist():
                if math.isfinite(more.flat[q]):
                    ways.append((float(more.flat[q]), i, at[near[[q] if stops == 1 else list(divmod(q, len(near)))]]))
        for _, i, spots in sorted(ways, key=lambda way: way[0]):
            line = [points[i - 1], *spots, *points[i:i + 1]]
            if all(sky.clear(a, b) for a, b in zip(line, line[1:])):
                return "加", i, spots, np.zeros(2)
        return None

    def _loose(self, line, others, drop):
        """有富余的航点往里收，路就短了；收多少看靠它的站位里谁最紧。没用的航点去掉。"""
        points, room, need, edits = line.points, line.room, self._needed(others), []
        for i in range(1, len(points)):
            a, p = points[i - 1], points[i]
            goal = a
            if i + 1 < len(points):
                along = points[i + 1] - a
                goal = a + along * float(np.clip((p - a) @ along / max(1e-9, along @ along), 0., 1.))
            far = math.dist(goal, p)
            if drop and (far < 3. or math.dist(a, p) < 10.):  # 差不多就在线上，或者紧挨着上一个点：去掉试试
                edits.append(("去", i, p, np.zeros(2)))
            if far < 1.:
                continue
            way, most, near = (goal - p) / far, min(far, 25.), [q for q in (i, i + 1) if q < len(points)]
            for k in need[np.isin(room[:, need].argmax(0), near)]:
                if np.delete(room[:, k], near).max(initial=-FAR_M) >= SURE_M:
                    continue
                leg = int(room[:, k].argmax())
                share, aim = self._where(line, leg, k)
                away = -float(way @ aim) * (share if leg == i else 1. - share)
                if away > 0.:
                    most = min(most, .6 * max(0., room[leg, k] - SURE_M) / max(away, .05))
            if most > .7:
                edits.append(("挪", i, p, way * most))
        return edits

    def _apply(self, line, edits, step):
        """(改过的航点, 原来的第几个现在是第几个)。哪一处改了以后要穿过不能进的地方，或者让软件选错传送点，就少挪一半再试，还不行就撤掉那一处；
        全撤掉了返回 (None, None)。"""
        plan = {(kind, i): (spot, shift * step, 2) for kind, i, spot, shift in edits}
        while plan:
            out, source, index = [np.array(line.station.spot) * self.sky.scale], [None], []      # source：这个点来自哪处改动，没改过是 None
            for i in range(len(line.points) + 1):
                for key in (("加", i), ("挪", i)):
                    if key[0] == "挪" and ("去", i) in plan:
                        source[-1] = source[-1] or ("去", i)                  # 前后两点直接连上，这一段也要查
                    elif key in plan:
                        added = np.atleast_2d(plan[key][0] + plan[key][1])
                        out += list(added)
                        source += [key] * len(added)
                    elif key[0] == "挪" and i < len(line.points):
                        out.append(line.points[i])
                        source.append(None)
                index.append(len(out) - 2)
            wrong = next((k for k in range(1, len(out)) if (source[k] or source[k - 1]) and not self._fits(line.station, out, k)), None)
            if wrong is None:
                return out[1:], index
            for key in dict.fromkeys(filter(None, source[wrong - 1:wrong + 1])):
                spot, shift, left = plan.pop(key)
                if left and np.hypot(*shift) > 2.:
                    plan[key] = spot, shift / 2, left - 1
        return None, None

    def _fits(self, station, points, k):
        """第 k 段能不能飞。第一段从传送点出发，由软件的规矩说了算。"""
        if k > 1:
            return self.sky.clear(points[k - 1], points[k])
        return self.sky.clear(points[1], points[1]) and (not self.legal or self.legal(station, tuple(points[1] / self.sky.scale)))


def design(sky, spots, options=Options(), fly=None, legal=None, cut=None, tell=None):
    """排一张图。fly(航点, 传送点, 第几趟) 在模拟里飞一块，返回带 seconds、metres、track、looks、passed、hits、stuck、jumps 的结果；不给就只按估计排。
    legal(传送点, 点)：软件从那里起飞会不会选这个传送点、连线合不合法。cut(航点)：太长的块该在哪几个航点之前切开，[(第几个, 从哪个传送点接着飞)]。"""
    say, scale, options = tell or (lambda text: None), sky.scale, _filled(options, sky.region)
    tour, best = Tour(sky, spots, options, legal), (math.inf, [])
    for turn in range(1, options.starts + 1):
        runs = tour.solve([], options.search)
        shapes, cost = [outline(tour, run, legal) for run in runs], tour.total(runs)[0]
        told = f"折合 {cost / 60:.1f} 分钟（容易出事的地方多算了几秒）"
        if fly and runs:                                     # 估的和实际飞的差不少，换几趟各飞一遍再挑：只飞一趟，运气好坏能差一分多钟
            times, misses = [], []
            for run in options.checks:
                flights = [fly(points, station, run) for points, station in shapes]
                late = np.flatnonzero(flown_room(options.rule, spots, scale, [f.looks for f in flights]) < 0.).tolist()
                times.append(sum(f.seconds + options.transfer_s for f in flights))
                misses.append(sum(tour.goal >> k & 1 for k in late))
            seconds, missing = float(np.mean(times)), float(np.mean(misses))
            cost, told = seconds + MEND_S * missing, f"模拟 {seconds / 60:.1f} 分钟，漏 {missing:.0f} 个站位"
        say(f"第 {turn}/{options.starts} 遍找走法：{len(runs)} 块，{told}")
        best = min(best, (cost, shapes), key=lambda pair: pair[0])
    shapes, log, late, blocks = best[1], [], (), []
    if fly and shapes:
        lines, late = _fit(_Trimmer(sky, tour.sight, tour.goal, fly, legal, options.run), shapes, options, say, log)
        shapes = [(tidy([tuple(p / scale) for p in l.points], l.station.spot, scale), l.station) for l in lines]
    for points, station in shapes:                           # 太长的切成几块，各写各的文件：每次传送都看得见，一块没进场也只丢一块
        ends = [(0, station), *(cut(points) if cut else ()), (len(points), None)]
        for (i, start), (j, _) in zip(ends, ends[1:]):
            part = points[i:j]
            if i and legal and not legal(start, part[0]) and (first := first_point(sky, start, part[0], legal)):
                part = [first, *part]
            part = tidy(part, start.spot, scale)
            if fly:                                          # 用时照换的那几趟算：修的那一趟专门调过，偏快
                flights = [fly(part, start, run) for run in options.checks]
                seconds, metres = (sum(getattr(f, key) for f in flights) / len(flights) for key in ("seconds", "metres"))
            else:
                cells = [sky.nearest_free(*p) for p in (start.spot, *part)]
                metres = sum(sky.stride(a, b)[3] for a, b in zip(cells, cells[1:]))
                seconds = sky.takeoff(start, cells[0]) + slow_start(metres) + sum(sky.way(a, b)[0] for a, b in zip(cells, cells[1:]))
            blocks.append(Block(start, tuple(part), seconds + options.transfer_s, metres))
    missed = tuple((s, why_not(sky, s, tour.sight.reached)) for k, s in enumerate(spots) if not tour.goal >> k & 1)
    return Plan(sky.region, tuple(in_order(blocks, scale)), missed, tuple((spots[k], times) for k, times in late), tuple(log))


# ---- 跑完以后回头补漏 ----


def coast(sky, station, points):
    """不进模拟，照估计的高度和用时飞一程补漏，返回的和模拟里飞的一样。离航点 10 米就转向下一个；到最后一个点跟前停下，再看两秒。"""
    at, t, gone = np.array(station.spot) * sky.scale, sky.takeoff(station, sky.cell(*station.spot)), 0.
    rows, passed = [[(0., *at, station.z)]], []
    for goal in np.array(points) * sky.scale:
        if (far := math.dist(at, goal) - ARRIVE_M) > 0.:
            way, n = round(math.atan2(goal[1] - at[1], goal[0] - at[0]) / (math.pi / WAYS)) % WAYS, math.ceil(far / LOOK_M)
            line = np.linspace(at, at + (goal - at) * far / (far + ARRIVE_M), n + 1)
            i, j = np.clip((line / CELL_M).astype(int), 0, sky.size - 1).T
            pace = [p if p < NEVER else CELL_M / SPEED_MPS for p in (sky.plain[way][c] for c in (j * sky.size + i).tolist())]       # 擦着禁区边的另外算（Sky.danger）
            late = [slow_start(gone + far * k / n) - slow_start(gone) for k in range(n + 1)]
            spent = t + np.cumsum([0., *pace[1:]]) * far / n / CELL_M + late
            high = np.maximum(sky.high[way][j, i], rows[-1][-1][3] - SINK * np.linspace(0., far, n + 1))      # 一转弯，表里的高度能一下子低几十米：人降不了那么快
            rows.append(np.column_stack([spent, line, high]))
            at, t, gone = line[-1], float(spent[-1]), gone + far
        passed.append(t)
    rows.append([(t + k * .5, *rows[-1][-1][1:]) for k in range(1, round(STAY_S / .5) + 1)])
    track = np.vstack(rows)
    track[:, 1:3] /= sky.scale
    return SimpleNamespace(seconds=t + STAY_S, metres=gone, track=track, looks=track[1:], passed=np.array(passed), hits=[], stuck=[], jumps=[])


def catch_up(sky, places, left_s=math.inf, legal=None, closer=False, options=CATCH_UP):
    """跑完以后回头补漏：places（snap.places 里的几处）排成几程，每秒新看到最多处的先去，left_s 秒里来不及的不去。
    人在半空等着，没工夫模拟，照估计飞（coast），所以每处多留些余地；closer：上一遍去过还不算扫到的，再靠近些。
    legal 和 design 的一样。返回 Plan，missed 是没去的 (Spot, 为什么)，Spot.key 是那一处的编号。"""
    spots, scale, closer = [replace(s, key=p.id) for s, p in zip(spots_at(sky.ground, places), places)], sky.scale, CLOSER_M * closer
    options = _filled(options, sky.region)
    tour = Tour(sky, spots, replace(options, margin_m=options.margin_m + closer), legal)
    search = options.search or min(9000, max(1500, 150 * len(spots)))      # 60 处找 9000 次比 3000 次多等两秒，省下二十秒；不到十处的，再找也省不了一两秒
    runs = min((tour.solve([], search) for _ in range(options.starts)), key=lambda runs: tour.total(runs)[0])
    aimed = tour.total(runs)[1]
    trimmer = _Trimmer(sky, tour.sight, aimed, lambda points, station, _: coast(sky, station, points), legal, None)
    trimmer.more += SPARE_M + closer
    trimmer.extra = SPARE_M + closer
    shapes = []
    for run in runs:
        points, station = outline(tour, run, legal)
        if math.dist(points[-1], station.spot) * scale < FIRST_M[1]:         # 在传送点跟前就看得到：也要飞出去一截，不然刚起飞就算到了，软件看不够一秒半
            seen = [(s.x, s.y) for k, s in enumerate(spots) if tour.measure(run)[1] >> k & 1]
            near = min(seen, key=lambda at: math.dist(at, station.spot), default=station.spot)
            points = [first_point(sky, station, near, legal) or first_point(sky, station, station.spot, legal)]
        shapes.append((points, station))
    drawn = [trimmer.line(station, [np.array(p) * scale for p in points]) for points, station in shapes]
    lines = trimmer.improve(list(drawn), options.tries)
    room = flown_room(options.rule, spots, scale, [l.flight.looks for l in lines])
    for k in np.flatnonzero(trimmer.goal & (room < 0.)).tolist():
        # 排的时候看得到、修完照着飞一遍却看不到：多半是刚从高台上起飞，还没降下来就到了，或者修的时候嫌它差得远，为了省时间把那几个点收掉了。
        # 没修过的、直接去看得到它的每一格的，各飞一遍，挑看得够清楚又最省时的，另排一程；原来那一程没有新看到的，_in_time 会去掉
        if room[k] < 0.:
            cells = tour.sight.cells[k]
            ways = [(l.station, l.points, l.flight) for l in drawn]
            for cell in cells[::len(cells) // 40 + 1].tolist():
                points, station = outline(tour, [cell], legal)
                ways.append((station, [np.array(p) * scale for p in points], coast(sky, station, points)))
            flown = [float(flown_room(options.rule, [spots[k]], scale, [flight.looks])[0]) for _, _, flight in ways]
            enough = min(SPARE_M + CLOSER_M, max(flown))
            if enough >= 0.:
                station, points, _ = min((way for way, spare in zip(ways, flown) if spare >= enough), key=lambda way: way[2].seconds)
                lines.append(trimmer.line(station, points))
                room = np.maximum(room, flown_room(options.rule, spots, scale, [lines[-1].flight.looks]))
    trimmer.goal &= room > -ALMOST_M                         # 怎么飞都差得远的不去：去了也是白飞
    legs = [(l.station, tidy([tuple(p / scale) for p in l.points], l.station.spot, scale)) for l in lines]
    blocks, late = _in_time(sky, spots, trimmer.goal, legs, left_s, options)
    missed = [(s, NO_TIME if late[k] else TOO_TIGHT if tour.goal >> k & 1 else why_not(sky, s, tour.sight.reached))
              for k, s in enumerate(spots) if late[k] or not trimmer.goal[k]]
    return Plan(sky.region, tuple(blocks), tuple(missed))


def _in_time(sky, spots, goal, legs, left_s, options):
    """每秒新看到最多处的那一程先去；来不及飞完的，飞到哪里算哪里。返回 ([Block], 哪些站位来不及去)。"""
    def fly(station, points):
        flight = coast(sky, station, points)
        room = flown_room(options.rule, spots, sky.scale, [flight.looks])
        return Block(station, tuple(points), flight.seconds + options.transfer_s, flight.metres), room, flight
    whole, blocks, done = [fly(*leg) for leg in legs], [], ~goal
    bar = np.minimum(0., np.max([room for _, room, _ in whole], axis=0, initial=-FAR_M))        # 怎么飞都差一点的，算在离它最近的那一程头上
    while whole:
        parts = []
        for block, room, flight in whole:
            last = int(np.searchsorted(flight.track[:, 0], left_s - options.transfer_s - STAY_S, side="right")) - 1
            if block.seconds > left_s and last > 0:
                stop, passed = tuple(flight.track[last, 1:3]), int(np.searchsorted(flight.passed, flight.track[last, 0], side="right"))
                block, room, _ = fly(block.station, tidy([*block.points[:passed], stop], block.station.spot, sky.scale))
            new = (room >= bar) & ~done
            parts.append((new.sum() / block.seconds if block.seconds <= left_s else 0., block, new))
        k = max(range(len(parts)), key=lambda k: parts[k][0])
        rate, block, new = parts[k]
        if not rate:
            break
        blocks.append(block)
        done, left_s = done | new, left_s - block.seconds
        del whole[k]
    return blocks, ~done


def _fit(trimmer, shapes, options, say, log):
    """在模拟里飞，照实际一块一块修；每修完一遍换几趟再飞，照出的问题接着修。返回换几趟飞下来最好的那一遍：(每一块, [(还会漏的站位, 漏了几趟)])。"""
    lines, best = [trimmer.line(station, [np.array(p) * trimmer.sky.scale for p in points]) for points, station in shapes], None
    for turn in range(options.trims + 1):
        if turn:
            lines = trimmer.improve(lines, options.tries if turn == 1 else options.tries // 2, say)
        rows = trimmer.check(lines, options.checks)
        if not turn:
            trimmer.more[:] = 0.                             # 还没修过，漏的本来就要补，不用另外多留
        lines = [_Line(l.station, l.points, l.flight, trimmer) for l in lines]           # 照新的余地、要躲的地方重新算
        minutes, missing, bumps = float(np.mean([r[0] for r in rows]) + options.transfer_s * len(lines)) / 60, [len(r[1]) for r in rows], [r[2] for r in rows]
        log.append(dict(trims=turn, minutes=round(minutes, 2), blocks=len(lines), missing=missing, bumps=bumps))
        each = lambda values: "、".join(map(str, values))
        say(f"{f'修过 {turn} 遍' if turn else '修边以前'}：{minutes:.1f} 分钟，{len(lines)} 块；换 {len(rows)} 趟飞，各漏 {each(missing)} 个站位，擦碰或被困 {each(bumps)} 次")
        score = minutes * 60 + LATE_S * np.mean(missing) + HIT_S * np.mean(bumps)
        if best is None or score < best[0]:
            late = [k for r in rows for k in r[1]]
            best = score, lines, [(k, late.count(k)) for k in sorted(set(late))]
    return best[1:]


def in_order(blocks, scale):
    """块的先后不影响用时，只要上一块的末尾别挨着下一块的起点。排不开就照原来的顺序。"""
    def follow(done, rest):
        if not rest:
            return done
        for k, b in enumerate(rest):
            if not done or math.dist(done[-1].points[-1], b.points[0]) * scale > APART_M:
                if found := follow([*done, b], rest[:k] + rest[k + 1:]):
                    return found
        return None
    return follow([], list(blocks)) or list(blocks)


def why_not(sky, spot, reached):
    """这个站位为什么扫不到。reached：每格飞不飞得到。"""
    if walled_off(sky.region, spot.x, spot.y):
        return "在空气墙围住的地方里，从外面看不到"
    if caves.room(sky.region, spot.x, spot.y, spot.z):
        return "在山洞里，从上面看不到，软件还不敢自己飞进去"
    near = float(np.hypot(sky.x - spot.x * sky.scale, sky.y - spot.y * sky.scale)[reached].min(initial=math.inf))
    return f"能飞到的地方离它最近 {near:.0f} 米，加上高度差就超出扫描范围"
