"""小地图边上、画面上看到的那只特殊奇波，是不是离得很远。只算数，不看画面，不产生任何键鼠输入。约定见 docs/spec/special-kibo.md「远处那只」。

游戏 1.1 版起，骑着坐骑几百米外就看得到特殊奇波，图标只在小地图边上露个方向。反复打奇波以前把它当成就在跟前，一处接一处停。
分远近靠走过的路：人横着挪开几十米，近的那只方向会变很多，远的几乎不变。证明得出它在 FAR_M 以外的才算远；说不准的一律不算，照旧停。
方向：0 是正北，往东转为正，弧度。位置是底图像素。
"""
from __future__ import annotations

from collections import deque
import json
import logging
import math
from pathlib import Path
from threading import Lock
import time
from typing import NamedTuple

import numpy as np

from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo.bearing import ICON_PX, true_way
from src.kibo.kibo_marks import FLOATS, METRED

ON = True                               # 退回：改成 False，谁都不算远，和以前一样。不发新版也能关：见 PATH
PATH = Path("configs") / "kibo_far.json"        # 这台电脑上的开关，写 {"on": false} 就全关掉，写 {"on": true, "side": false} 只关侧飞那一段。没有这个文件是开着，读不懂当关着
LOOK_S = 10.                            # 隔这么久看一眼开关改了没有
FAR_M, NUMBER_M, HIGH_M = 130., 150., 60.       # 平面上至少这么远才算远；画面上写着这么多米才拿来当证据；它比人高、低最多这么多（米数是斜着量的）
KEEP_M = 120.                           # 证明过以后人朝它走近了：说得通的远近里只要有一种离人不到这么远，就不再当它远。比 FAR_M 松十米，人在原地打架会挪几步；改版以前一百米外的本来就不亮
KEEP_S, STEP_M = 30., 1.5               # 看最近这么久走过的路；人没挪这么多的不重复记
JUMP_M, SPURT_M, FAST_MPS = 60., 25., 40.       # 和上一拍隔开这么远，或者挪开这么多、快得不可能是飞的：是传送，走过的路从头记
WIDE_M, BASE_M, LEAST = 15., 25., 6     # 横着挪开这么多的那几眼才说明得了远近；至少要挪到这么多；至少要有几眼
OFF_DEG, MISS_DEG, MOST = 5., 4., .75   # 方向差到几度以内算对得上；近处的每一种假设都要差出这么多度；远处的要有几成的眼对得上
TURNS = -2., 0., 2.                     # 眼前这一眼的方向自己也会偏，左右各让一点
NEARER = tuple(float(m) for m in range(45, 130, 10)) + (FAR_M,)         # 近处的假设。再近图标就不夹在边上了
FARTHER = 140., 160., 185., 215., 250., 300., 400., 550., 750., 1000.   # 远处的假设
PROOFS, PROOF_S = 3, 5.                 # 这么久以内接连几眼都证明得出来才作数
SAME_DEG, STALE_DEG, LOOSE_DEG = 7., 5., 10.            # 以后认它时方向放宽到几度：图标；好一阵没看到的图标收紧；浮标（镜头朝哪边也量得不准）、证明以前的那几眼、同一只重新证明
SPAN_DEG = 15.                          # 人横着挪开以后，说得通的那几种远近各指一边：张开到这么大就认不准了，不认
APART_DEG, CLOSE_DEG = 12., 15.         # 两个图标挨得比这近，分不清谁是谁，都不算；看准了的那只在这么近的方向上，也不算
TRACK_S = 5.                            # 这么久以内刚看到过它：方向只许差 SAME_DEG 加上人挪这几步该差的。图标一灭两到四秒
FRESH_S, LAST_S, OLD_S = 300., 1800., 1800.     # 这么久没看到算「好一阵」；再久就忘掉：转一圈常常要十来分钟，只记五分钟的话每圈都要重新停一回；一直看得到的，证明过以后最多管这么久
ROAM_M, BACK_M = 100., 300.             # 人离证明时站的地方多远以内还认它；证明以前的那几眼放宽到多远。眼前这一眼一律按前一个
READ_S, AGAIN_S, READ_OFF, STEADY_DEG = 10., 1., .15, 10.       # 照画面上的米数：这么久以内、隔开这么久的两次读得差不多，镜头也差不多朝着一边，才信。镜头正在转的时候方向是旧的，连着两张一起错
FLOAT_S = 120.                          # 只凭浮标记下的方向管这么久，读到再续
SAY_S = 30.                             # 同一只，隔这么久才再记一条
logger = logging.getLogger(__name__)
_switch = -math.inf, True, True


def _now_switch():
    """每一帧都会问，所以不是每次都去读文件。"""
    global _switch
    now = time.monotonic()
    if now - _switch[0] >= LOOK_S:
        _switch = now, *_read_switch()
    return _switch


def on() -> bool:
    """这一套用不用。"""
    return ON and _now_switch()[1]


def side() -> bool:
    """叫他以前往旁边飞一小段，用不用。整套关着的也不飞。"""
    _, whole, aside = _now_switch()
    return ON and whole and aside


def _read_switch() -> tuple:
    try:
        said = json.loads(PATH.read_text(encoding="utf-8-sig"))
        return said["on"] is True, said.get("side", True) is True
    except FileNotFoundError:
        return True, True
    except (OSError, ValueError, LookupError, TypeError):
        if _switch[1]:
            logger.warning("远处特殊奇波的开关读不懂，先当关着")
        return False, False


def _turn(a, b) -> float:
    """两个方向差几度，不分左右。"""
    return math.degrees(abs(math.remainder(a - b, math.tau)))


def reach(one) -> float:
    """定位线程报来的一眼（格式同 special_kibo_seen），画面上量出来它离人几米。没有量到的是无穷大。"""
    if len(one) < 8 or one[7] is None or one[5] != METRED:
        return math.inf
    return math.hypot(one[1] - one[7][0], one[2] - one[7][1]) * METERS_PER_PIXEL[one[0]]


def looked(one):
    """同上的一眼 → (图, 人x, 人y, 方向)。没有方向的、只凭画面上浮标的、量出来就在近处的是 None：这几种不拿来说远。"""
    if len(one) < 8 or one[7] is None or one[5] in FLOATS or not one[3] or reach(one) < FAR_M:
        return None
    return one[0], *one[7][:3]


class Far(NamedTuple):
    """证明在远处的一只。不存它在哪一点：横着挪二三十米，分不清两百米和一千米，只知道从几米到几米都说得通。"""
    region: str
    x: float                # 证明的时候人站在哪
    y: float
    way: float              # 那时朝哪边看到它，扣过偏差
    low: float              # 说得通的远近，从几米到几米
    high: float
    at: float               # 最近一次看到它
    born: float             # 最近一次证明它
    first: float            # 头一次证明它
    last: tuple | None = None       # 最近一次看到它的图标：(什么时候, 人x, 人y, 方向)。只凭浮标的没有


class FarSight:
    """定位线程一拍拍喂给 see，别处问 beyond、which、covers。记着的几条是不可改的一组，整组换掉：读的不用等锁，打的时候每一帧都问。"""
    scales = METERS_PER_PIXEL                   # 一个底图像素几米

    def __init__(self, clock=time.time):
        self.clock, self._lock = clock, Lock()
        self.count = 0                          # 一共记过几条，news 用
        self.met = False                        # 见没见过远的：证明过一只，或者两回读到过一百五十米以上。是说这台电脑上的游戏看得到那么远，换天、换号都不清
        self._known, self._floats, self._notes = (), (), deque(maxlen=60)               # _floats：只凭浮标上的米数记下的方向，不拿来认图标
        self._beats, self._hits = deque(maxlen=160), deque(maxlen=20)
        self._reads, self._marks, self._metres = (deque(maxlen=90) for _ in range(3))   # 读到过的米数：对上了图标的；看得出浮标朝哪边的；不管朝哪边的 (什么时候, 图, 几米)
        self._latest = -math.inf

    def reset(self) -> None:
        """换了一天、换了号、换了服、电脑时间往回调：以前的都不算。"""
        with self._lock:
            self._known = self._floats = ()
            self._afresh()
            self._latest = -math.inf

    def _afresh(self):
        for rows in (self._beats, self._hits, self._reads, self._marks, self._metres):
            rows.clear()

    def moved(self) -> None:
        """传送走了、换了图：走过的路从头记，不然传送前远的那只和传送后近的那只会连成一条视线。证明过的还在原处，留着。"""
        with self._lock:
            self._afresh()

    # ---- 定位线程 ----

    def see(self, looks, near=()) -> tuple:
        """looks：同一拍里小地图边上的每个图标 (图, 人x, 人y, 量出来的方向)。near：同一拍里知道就在近处的几只 (x, y)，量出来的原样。
        返回和 looks 一样长，真是证明了它在 FAR_M 以外，或者就是先前证明过的那一只。"""
        if not looks or not on():
            return (False,) * len(looks)
        now, (region, x, y, _) = self.clock(), looks[0]
        if now < self._latest - 1.:
            self.reset()
        self._latest = now
        ways = [true_way(way) for *_, way in looks]
        self._keep(now, region, x, y, tuple(ways))
        close = [self._beside(x, y, at, self.scales[region]) for at in near]
        proved, out = set(), set()
        for n, way in enumerate(ways):
            if not self._alone(ways, n) or any(_turn(way, at) <= wide for at, wide in close):
                out.add(n)
                continue
            said = self._prove(now, region, x, y, way)
            if said is None:                    # 走过的路说它就在近处：先前在远处证明过的、后来走到跟前了，不能再当它远
                self._drop(now, region, x, y, way)
                out.add(n)
            elif said:
                proved.add(n)
        mine = self._claimed(now, region, x, y, ways)
        for n, one in enumerate(mine):
            if one is not None and n not in out and n not in proved:
                self._renew(now, one, x, y, ways[n])
        return tuple(n in proved or n not in out and one is not None for n, one in enumerate(mine))

    @staticmethod
    def _beside(x, y, at, scale):
        """看准了的那只在哪个方向、这个方向左右几度都算它的。离得近的走几步方向就全变了。"""
        east, north = at[0] - ICON_PX[0] - x, y - at[1] + ICON_PX[1]
        return math.atan2(east, north), max(CLOSE_DEG, math.degrees(math.atan2(12., max(1., math.hypot(east, north) * scale))))

    @staticmethod
    def _alone(ways, n):
        return all(k == n or _turn(way, ways[n]) > APART_DEG for k, way in enumerate(ways))

    def _keep(self, now, region, x, y, ways):
        beats = self._beats
        while beats and not 0. <= now - beats[0][0] <= KEEP_S:
            beats.popleft()
        if beats:
            then, where, was_x, was_y, _ = beats[-1]
            gone = math.hypot(x - was_x, y - was_y) * self.scales[region] if where == region else math.inf
            if gone < STEP_M:
                return                          # 站着不动的那几眼说明不了远近，记多了反而把走过的挤掉
            if gone > JUMP_M or gone > SPURT_M and gone > FAST_MPS * (now - then):
                self.moved()                    # 有的传送不经过 _next_generation
        beats.append((now, region, x, y, ways))

    def _measure(self, region, x, y, way):
        """走过的这一段路说明它多远：(方向, 最近几米, 最远几米)。说不准是 None，看得出就在近处是空的。
        两条都要成立：近处的每一种远近都对不上；远处的有一种，前面走过的多半也对得上。
        只看头一条不行：刚冒出来的近的一只，以前那几眼里没有它，也是哪里都对不上。"""
        rows = [row for row in tuple(self._beats) if row[1] == region]
        if len(rows) < LEAST:
            return None
        scale = self.scales[region]
        east, north = np.array([(row[2] - x) * scale for row in rows]), np.array([(y - row[3]) * scale for row in rows])
        side = np.abs(east * math.cos(way) - north * math.sin(way))             # 横着挪开了几米
        wide = side >= WIDE_M
        if wide.sum() < LEAST or side.max() < BASE_M:
            return None
        most = max(len(row[4]) for row in rows)
        seen = np.array([[*row[4], *(math.nan,) * (most - len(row[4]))] for row in rows])
        metres = np.repeat(NEARER + FARTHER, len(TURNS))
        ways = way + np.tile(np.radians(TURNS), len(NEARER + FARTHER))
        expect = np.arctan2(metres * np.sin(ways) - east[:, None], metres * np.cos(ways) - north[:, None])
        off = np.nanmin(np.degrees(np.abs(np.remainder(seen[:, None, :] - expect[:, :, None] + math.pi, math.tau) - math.pi)), axis=2)
        near = metres <= FAR_M
        fits = ((off <= OFF_DEG).mean(axis=0) >= MOST) & ((off[wide] <= OFF_DEG).mean(axis=0) >= MOST)
        if (fits & near).any() and not (fits & ~near).any():
            return ()
        fits &= ~near
        if not fits.any() or not (np.median(off[wide][:, near], axis=0) > MISS_DEG).all():
            return None
        best = np.flatnonzero(fits)[off[:, fits].mean(axis=0).argmin()]
        return float(ways[best]), float(metres[fits].min()), float(metres[fits].max())

    def _prove(self, now, region, x, y, way):
        """真是证明了远，假是说不准，None 是就在近处。"""
        if not (got := self._measure(region, x, y, way)):
            return None if got == () else False
        agree = sum(0. <= now - at <= PROOF_S and where == region and _turn(way, then) <= LOOSE_DEG for at, where, then in tuple(self._hits))
        self._hits.append((now, region, way))
        if agree + 1 < PROOFS:
            return False
        self._add(now, region, x, y, *got, "方向", way)
        return True

    # ---- 记着的几条 ----

    def _add(self, now, region, x, y, way, low, high, by, seen=None):
        """seen：这一眼图标量出来的方向，way 是照走过的路修过的。"""
        seen = way if seen is None else seen
        with self._lock:
            olds = [one for one in self._known if self._like(one, now, region, x, y, way)]
            for one in olds:                    # 一路看着没断过的：先前知道它至少几米、最多几米，接着用
                if now - one.at <= TRACK_S and (fits := self._fits(one, now, region, x, y, seen)):
                    near, away = min(gap for _, gap in fits), max(gap for _, gap in fits)
                    if max(low, near) <= min(high, away):
                        low, high = max(low, near), min(high, away)
            new = Far(region, x, y, way, low, high, now, now, min((one.first for one in olds), default=now), (now, x, y, seen))
            self._known = (*(one for one in self._known if all(one is not old for old in olds) and now - one.at <= LAST_S), new)[-12:]
            self.met = True
            said = next((note["t"] for _, note in reversed(self._notes) if note["first"] == new.first), -math.inf)
            if now - said >= SAY_S:
                self.count += 1
                self._notes.append((self.count, dict(t=now, first=new.first, new=not olds, region=region, x=x, y=y, way=round(math.degrees(way) % 360., 1),
                                                     low=round(low), high=round(high), by=by)))
        if not olds:
            logger.info("远处有一只特殊奇波：朝 %.0f 度，离人 %.0f 到 %.0f 米，照%s看出来的。太远，不当成就在跟前", math.degrees(way) % 360., low, high, by)

    def _drop(self, now, region, x, y, way):
        with self._lock:
            self._known = tuple(one for one in self._known if not self._like(one, now, region, x, y, way, BACK_M))

    @staticmethod
    def _spread(one):
        """说得通的远近里挑几个：近的密、远的疏。"""
        ratio = one.high / one.low
        return [one.low * ratio ** (k / 7) for k in range(8)] if ratio > 1.01 else [one.low]

    def _off(self, one, x, y):
        """离证明它的地方几米。"""
        return math.hypot(x - one.x, y - one.y) * self.scales[one.region]

    def _from(self, one, x, y):
        """它要是在说得通的那几种远近上，从 x、y 看：[(证明时离人几米, 朝哪边, 离这里几米)]。"""
        scale, rows = self.scales[one.region], []
        east, north = (x - one.x) * scale, (one.y - y) * scale
        for metres in self._spread(one):
            e, n = metres * math.sin(one.way) - east, metres * math.cos(one.way) - north
            rows.append((metres, math.atan2(e, n), math.hypot(e, n)))
        return rows

    @staticmethod
    def _alive(one, now, region):
        """还记不记得它。别的线程刚续过的，时刻会比这边问的时候晚一点点。"""
        return one.region == region and -1. <= now - one.at <= LAST_S and now - one.born <= OLD_S

    def _like(self, one, now, region, x, y, way, roam=ROAM_M):
        """像不像说的是它，松着认：重新证明了换掉哪几条、看出在近处了忘掉哪几条。"""
        return self._alive(one, now, region) and self._off(one, x, y) <= roam and any(_turn(to, way) <= LOOSE_DEG for _, to, _ in self._from(one, x, y))

    def _fits(self, one, now, region, x, y, way, *, at=None, loose=None):
        """站在 x、y 朝 way（扣过偏差）看到的是不是它：返回说得通的是哪几种远近 [(证明时离人几米, 离这里几米)]，不是它、说不准就是空的。
        at 是哪一刻看到的，眼前这一眼不填。证明它以前的那几眼，证明的时候都对过了，放宽着认；以后的一律照眼前的认。loose 见 SAME_DEG，画面上的浮标才填。
        方向对得上的那几种远近，只要有一种离这里不到 KEEP_M 就说不准：正对着它飞过去方向一直不变，只拿最远的那种算，飞到跟前还当它远。"""
        if not self._alive(one, now, region):
            return []
        before = at is not None and one.first - KEEP_S <= at < one.born
        if self._off(one, x, y) > (BACK_M if before else ROAM_M):
            return []
        rows = self._from(one, x, y)
        turns = [math.remainder(to - rows[0][1], math.tau) for _, to, _ in rows]
        if not before and math.degrees(max(turns) - min(turns)) > SPAN_DEG:
            return []
        if at is None and loose is None and one.last is not None and -1. <= now - one.last[0] <= TRACK_S:           # 刚刚还看着它：不能一下跳到扇面的另一头
            step = math.hypot(x - one.last[1], y - one.last[2]) * self.scales[region]
            if _turn(way, one.last[3]) > SAME_DEG + math.degrees(math.atan2(step, KEEP_M)):
                return []
        wide = LOOSE_DEG if before else loose or (SAME_DEG if now - one.at <= FRESH_S else STALE_DEG)
        fits = [(metres, gap) for metres, to, gap in rows if _turn(to, way) <= wide]
        return [] if any(gap < KEEP_M for _, gap in fits) else fits

    def _claimed(self, now, region, x, y, ways, *, rows=None, **how):
        """同一拍的这几个方向，各认到哪一条上，没认到的是 None。一条记的只是一只：两个都像它，说不准哪个才是，两个都不算。"""
        rows = self._known if rows is None else rows
        mine = [[one for one in rows if way is not None and self._fits(one, now, region, x, y, way, **how)] for way in ways]
        alone = lambda n, one: all(k == n or all(one is not other for other in others) for k, others in enumerate(mine))
        return [next((one for one in own if alone(n, one)), None) for n, own in enumerate(mine)]

    def _renew(self, now, one, x, y, way):
        """还看得到它：时刻续上，远近也照这一眼收窄。站着等重生要十来分钟，不续的话等到一半它又不算远了。"""
        with self._lock:
            fits = [metres for metres, _ in self._fits(one, now, one.region, x, y, way)]
            if fits:
                new = one._replace(at=max(one.at, now), low=min(fits), high=max(fits), last=(now, x, y, way))
                self._known = tuple(new if row is one else row for row in self._known)

    # ---- 别处问的 ----

    def beyond(self, region, x, y, ways) -> tuple:
        """站在 x、y，小地图边上这一拍的每个图标（量出来的方向）是不是证明过在远处的。看到了就续上。"""
        if not on():
            return (False,) * len(ways)
        now, true = self.clock(), [true_way(way) for way in ways]
        mine = [one if self._alone(true, n) else None for n, one in enumerate(self._claimed(now, region, x, y, true))]
        for one, way in zip(mine, true):
            if one is not None:
                self._renew(now, one, x, y, way)
        return tuple(one is not None for one in mine)

    def covers(self, region, x, y, way, *_, at=None) -> bool:
        """在 x、y 朝 way（量出来的原样）看到的那一眼，是不是证明过在远处的。at 是哪一刻看到的，眼前这一眼不填。只问，不续。"""
        now, way = self.clock(), true_way(way)
        return on() and any(self._fits(one, now, region, x, y, way, at=at) for one in self._known)

    def which(self, edges, at=None) -> tuple:
        """早先同一拍里的几个图标（格式同 special_kibo_seen），各是不是在远处。挨得太近、两个都像同一只的不算。at 同上。只问，不续。"""
        looks = [looked(one) for one in edges]
        if not on() or not any(looks):
            return (False,) * len(looks)
        region, x, y, _ = next(look for look in looks if look)
        ways = [look and true_way(look[3]) for look in looks]
        mine = self._claimed(self.clock(), region, x, y, ways, at=at)
        return tuple(one is not None and all(k == n or way is None or _turn(way, ways[n]) > APART_DEG for k, way in enumerate(ways)) for n, one in enumerate(mine))

    def all_far(self, edges, at=None) -> bool:
        """同上，是不是个个都在远处。一个图标都没有的不拦。"""
        return all(self.which(edges, at))

    # ---- 画面上的浮标 ----

    def told(self, region, x, y, way, metres, view=None) -> bool:
        """照画面上写着的米数证明：浮标和图标是不是同一只由叫的人先对好。读错一次不能当真，要隔开一会儿又读到差不多的。way 是量出来的原样，view 是那时镜头朝哪边。"""
        if not on() or metres is None or metres < NUMBER_M:
            return False
        now, way = self.clock(), true_way(way)
        again = self._twice(self._reads, now, region, way, metres, view)
        if again:
            self._add(now, region, x, y, way, math.sqrt(metres ** 2 - HIGH_M ** 2), float(metres), "画面上的米数")
        return again

    @staticmethod
    def _twice(reads, now, region, way, metres, view):
        """同一个方向上，隔开一会儿的两回都读到差不多的米数。这一回也记下。"""
        again = any(AGAIN_S - .01 <= now - at <= READ_S and where == region and _turn(way, then) <= LOOSE_DEG and abs(metres - read) <= READ_OFF * metres
                    and (view is None or looking is None or _turn(view, looking) <= STEADY_DEG) for at, where, then, read, looking in tuple(reads))
        reads.append((now, region, way, metres, view))
        return again

    def read(self, region, x, y, way, metres, view=None) -> bool:
        """画面上的一个浮标写着这么多米，有没有图标都算。way 是它朝哪边（没有认图标的那个偏差），不知道的是 None。
        同一个方向两回读到一百五十米以上，就记下这个方向，过一会儿读不出来了也认得；以后读到一回续一回。返回记着没有。和图标那份分开：只凭它不能说小地图上的哪个图标远。"""
        if not on() or metres is None or metres < NUMBER_M:
            return False
        now = self.clock()
        with self._lock:
            self._metres.append((now, region, metres))
            kept = [one for one in self._floats if now - one.at <= FLOAT_S]
            alike = [one for one in kept if one.region == region and abs(metres - one.high) <= READ_OFF * metres]
            if way is None:                     # 钉在画面边上的：还是那几米的那只，续上，方向不改
                self._floats = tuple(one._replace(at=now) if any(one is other for other in alike) else one for one in kept)
                return bool(alike)
            again = self._twice(self._marks, now, region, way, metres, view)
            if not again and not any(self._like(one, now, region, x, y, way) for one in alike):
                self._floats = tuple(kept)
                return False
            new = Far(region, x, y, way, math.sqrt(metres ** 2 - HIGH_M ** 2), float(metres), now, now, now)
            self._floats = (*(one for one in kept if not self._like(one, now, region, x, y, way)), new)[-12:]
            self.met = True
        return True

    def marked(self, region, x, y, ways) -> tuple:
        """画面上同一张里的每个浮标（朝哪边，不知道的是 None），是不是朝着远处的哪一只：证明过的，或者刚读到过米数的。两个浮标朝着同一只的，都不算。"""
        if not on():
            return (False,) * len(ways)
        now = self.clock()
        mine = self._claimed(now, region, x, y, ways, rows=(*self._known, *(one for one in self._floats if now - one.at <= FLOAT_S)), loose=LOOSE_DEG)
        with self._lock:                        # 只续时刻。浮标的方向量得粗，不拿它收窄远近；只凭浮标记下的，读到米数才续
            self._known = tuple(row._replace(at=max(row.at, now)) if any(row is one for one in mine) else row for row in self._known)
        return tuple(one is not None for one in mine)

    def still(self, region, x, y, way) -> bool:
        """同上，只问一个。"""
        return self.marked(region, x, y, [way])[0]

    def lately(self, region, x, y, seconds=60.) -> int:
        """这么久以内还看到过的远处那几只，一共几只：图标、浮标各记各的，朝着同一边的是一只。说不出朝哪边的浮标，最多拿这么多只去抵。
        一只都没有、可是隔开一会儿的两回都读到过一百五十米以上的（浮标一直钉在画面边上，记不下方向），算一只。"""
        now, ways = self.clock(), []
        for one in (*self._known, *self._floats):
            if not self._alive(one, now, region) or now - one.at > seconds or self._off(one, x, y) > ROAM_M:
                continue
            rows = self._from(one, x, y)
            way = rows[len(rows) // 2][1]
            if min(gap for *_, gap in rows) >= KEEP_M and all(_turn(way, other) > APART_DEG for other in ways):
                ways.append(way)
        reads = [(at, metres) for at, where, metres in tuple(self._metres) if where == region and now - at <= seconds]
        twice = bool(reads) and any(reads[-1][0] - at >= AGAIN_S - .01 and abs(reads[-1][1] - metres) <= READ_OFF * metres for at, metres in reads)
        return max(len(ways), int(twice))

    def news(self, since):
        """since 以后记下的几条：[(第几条, 那时候人在哪、朝哪边、几米到几米)]。写进这一趟的记录，以后好拿看准了的位置去核对。"""
        return [row for row in tuple(self._notes) if row[0] > since]
