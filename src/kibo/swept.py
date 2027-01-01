"""扫过的地方：跑图时哪里真的扫到了、哪里只是可能、哪里没扫到。只算数、存取和画图层，不读画面、不产生任何键鼠输入。

跑图线程每写一行记录就喂给 Tracker；事后用 rebuild_run 从 log.jsonl 重建，两边结果一样。
界面用 open_day 拿一天的结果，再用 count、missing、left_over_words、render 取数和图层。约定见 docs/spec/swept.md。
"""
from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import time
import zipfile
import zlib
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import lru_cache, wraps
from hashlib import sha1
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

import numpy as np

from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import account, caves, game_data, no_go, place_text, scan_range, snap, susu
from src.kibo.game_data import MAP_PX, NODATA, UNIT_M, WATER
from src.kibo.records import BEIJING

logger = logging.getLogger(__name__)
USER = Path(__file__).resolve().parents[2] / "user_data"
ROOT, RUNS = USER / "swept", USER / "runs"
SCHEMA = 1

CELL_M = 8               # 一格 8 米：定位误差一两米，登记点周围奇波还会走动几米，再细也不会更准；又正好是 1 米地形的整数倍
NONE, MISSED, MAYBE, SURE = range(4)     # 数字越大越好，几趟合起来取大的
WORDS = {SURE: "确认扫到", MAYBE: "可能扫到", MISSED: "没扫到", NONE: "没有数据"}

DWELL_S = 1.5            # 在范围里连续待满这么久，游戏才会显示（和 coverage.py 一样）
GAP_S = 1.5              # 两拍隔得比这久，中间发生了什么说不准：「确认」重新等
BRIDGE_S = 5.            # 「可能」最多接上这么久的中断：球是凸的，前后两处都在范围里，直着飞过去的中间也在
JUMP_MPS, JUMP_M = 30., 10.              # 前后两拍离得比这个速度还远：是传送或认错了位置，不接
SLACK_M, NEAR_M = 4., 5. # 「确认」时范围往里收 4 米、水平距离多算 5 米定位误差（和 coverage.py 的 96 米、5 米一样）
GUESS_AGL_M = 30.        # 离地多高一点都不知道时按这个算，只会是「可能」
GROUND_SIGMA_M = 2.      # 核对过的落地：人就站在地上，高度误差这么多
STEEP_M = 1.5            # 1 米之内高低差超过这么多的地方站不住（和游戏的导航网格对过，见约定）
STEP_M = 2.              # 站位比那一格的地面高出、低过不到这么多，就算站在地上

LINK_M, SPLIT_M = 100., 500.             # 没扫到的登记点：离得不到 100 米算同一处；一处最多 500 米大，再大就拆开
PER_MAP = {"xysg": 2.7, "fls": 2.7}      # 凌晨 4 点刷新后每张图期望几只特殊奇波：总体规划「功能 3」核对过的数，只算怪物组刷新点


@dataclass(frozen=True)
class Rule:
    """多近算在扫描范围里（米）：ball 三维距离、flat 水平距离、tall 高差，三样都要满足。"""
    ball: float = 100.
    flat: float = math.inf
    tall: float = math.inf

    def holds(self, flat, tall, slack=0.):
        return ((flat * flat + tall * tall <= (self.ball - slack) ** 2)
                & (flat <= self.flat - slack) & (tall <= self.tall - slack))

    @property
    def reach(self):
        return min(self.ball, self.flat)

    def words(self):
        parts = [f"{name}不超过 {value:.0f} 米" for name, value in
                 (("直线距离（算高度差）", self.ball), ("水平距离", self.flat), ("高度差", self.tall)) if math.isfinite(value)]
        return "、".join(parts)


def rule_now():
    """现在按什么算扫到。多少米听 scan_range 的：100 米的球，实机画面上浮标写的米数最远读到 98（2026-12-22 四趟）。换判据只改这里。"""
    return Rule(ball=scan_range.metres())


def _inside(outline, scale, n):
    """1 米一格：哪些地方在红线里。没有红线数据时全算在里面。"""
    if not outline:
        return np.ones((n, n), bool)
    import cv2
    mask = np.zeros((n, n), np.uint8)
    polygons = [np.round(np.asarray(p, np.float64).reshape(-1, 2) * scale * 16).astype(np.int32) for p in outline]
    cv2.fillPoly(mask, polygons, 1, shift=4)
    return mask > 0


class Cells:
    """一张图的格子：每格地面最低、最高多少（lo、hi，没有地面数据是 NaN），红线里能站人的面积（stand，平方米），在不在红线里（play）。
    第 [j, i] 格是底图上往南第 j 个、往东第 i 个 8 米。没有数据包时 version 是空的，地面全当成 0，只会给出「可能」。"""

    def __init__(self, region, version, scale, lo, hi, stand, play, data=None):
        self.region, self.version, self.scale, self.data = region, version, scale, data
        self.lo, self.hi, self.stand, self.play = lo, hi, stand, play
        self.size = lo.shape[0]

    @classmethod
    def build(cls, region, data, outline=None):
        side = data.side if data is not None else METERS_PER_PIXEL[region] * MAP_PX
        scale = side / MAP_PX
        size = math.ceil(side / CELL_M - 1e-6)
        n = size * CELL_M
        fold = lambda grid, how: how(grid.reshape(size, CELL_M, size, CELL_M), axis=(1, 3))
        inside = _inside(outline, scale, n)
        play = fold(inside, np.any)
        if data is None:
            flat = np.zeros((size, size), np.float32)
            return cls(region, "", scale, flat, flat, np.zeros((size, size), np.uint8), play)
        cx, cz = data.centre
        along, grid = np.arange(n) + .5, data.surface
        cols = np.floor((cx - side / 2 + along - grid.x0) / grid.cell).astype(np.int64)
        rows = np.floor((cz + side / 2 - along - grid.z0) / grid.cell).astype(np.int64)
        good_c = (cols >= 0) & (cols < grid.values.shape[1])
        good_r = (rows >= 0) & (rows < grid.values.shape[0])
        spot, take = np.ix_(good_r, good_c), np.ix_(rows[good_r], cols[good_c])
        height, wet = np.full((n, n), NODATA, np.int32), np.zeros((n, n), bool)
        height[spot] = grid.values[take]
        wet[spot] = (data.flags[take] & WATER) > 0
        known = height != NODATA
        steep, limit = np.zeros((n, n), bool), STEEP_M / UNIT_M
        across, down = np.abs(np.diff(height, axis=1)) > limit, np.abs(np.diff(height, axis=0)) > limit
        steep[:, 1:] |= across
        steep[:, :-1] |= across
        steep[1:] |= down
        steep[:-1] |= down
        level = known & ~wet & ~steep & inside
        stand = fold(level, np.sum).astype(np.uint8)
        # 格子的高低只看能站人的地方：崖壁上不会站奇波，一格里有半面崖也不该让整格永远确认不了
        use = np.where(np.repeat(np.repeat(stand > 0, CELL_M, 0), CELL_M, 1), level, known)
        low = fold(np.where(use, height, 1 << 30), np.min)
        high = fold(np.where(use, height, -(1 << 30)), np.max)
        empty = ~fold(use, np.any)
        lo, hi = (np.where(empty, np.nan, v * UNIT_M).astype(np.float32) for v in (low, high))
        return cls(region, data.version, scale, lo, hi, stand, play, data)

    def height(self, x, y):
        """(x, y) 脚下的地面多高（世界米）；没有数据包一律当 0，没有这一处的数据返回 None。"""
        return 0. if self.data is None else self.data.surface.at(*self.data.world(x, y))


class Spots:
    """登记点：会刷新奇波的地方，和 coverage.py 用的是同一批（snap.places）。base 是各处奇波脚下多高。
    pocket 是各处在哪一块空气墙、山洞里（caves.room），veil 是每一格在哪一块里、只管有登记点的那几块；一处都没有的，两样都是 None。"""

    def __init__(self, ids, names, x, y, u, v, base, digest, pocket=None, veil=None):
        self.pocket, self.veil = pocket, veil
        self.ids, self.names, self.x, self.y, self.u, self.v, self.base = ids, names, x, y, u, v, base
        self.digest = digest                     # 点位表换了，旧存档就对不上号

    @classmethod
    def build(cls, cells, rows):
        """rows 每行 (编号, 名字, x, y[, 脚下多高])。没写多高的取地表；没有地形数据时和格子一样，一律当 0。"""
        rows = [(*row, None)[:5] for row in rows]
        ids, names = (tuple(row[k] for row in rows) for k in (0, 1))
        x, y = (np.array([float(row[k]) for row in rows]) for k in (2, 3))
        base, told = np.zeros(len(rows)), [i for i, row in enumerate(rows) if row[4] is not None]
        if cells.data is not None:
            base = cells.data.surface.sample(*cells.data.world(x, y))
            base[told] = [rows[i][4] for i in told]
        region, pocket, veil = getattr(cells, "region", ""), None, None
        if any(shut := [caves.room(region, *at) for at in zip(x.tolist(), y.tolist(), base.tolist() if cells.data is not None else [None] * len(rows))]):
            middle = (np.arange(cells.size) + .5) * CELL_M / cells.scale
            pocket, veil = np.array(shut), no_go.pockets(region, sorted(k for k in {*shut} if 0 < k < caves.ID), middle, middle)       # 格子说的是地面，洞顶上面的照旧涂
        return cls(ids, names, x, y, x * cells.scale, y * cells.scale, base, _digest(rows if told else ids), pocket, veil)


def _digest(rows):
    return sha1("\n".join(map(str, rows)).encode()).hexdigest()[:16]


@lru_cache(maxsize=3)
def cells_for(region):
    """一张图的格子，整个会话只算一次（有数据包约半秒）。开飞前先调用一次，别等第一拍。"""
    from apmap.bsm.regions import load_game_boundary
    return Cells.build(region, game_data.light(region), load_game_boundary().get(region))        # 只用地面和水面


def prepare(*regions):
    """开飞前先算好这几张图的格子和登记点，第一拍才不会卡半秒。"""
    for region in regions:
        spots_for(region)


@lru_cache(maxsize=3)
def spots_for(region):
    return Spots.build(cells_for(region), [(p.id, p.name, p.x, p.y, p.z) for p in snap.places(region)])


class _Waits:
    """每个目标从什么时候起一直在范围里。beat 是这一拍的编号，和上一拍不连着就从头等。"""

    def __init__(self, shape):
        self.since, self.last = np.zeros(shape), np.full(shape, -9, np.int64)

    def enough(self, where, ok, beat, t):
        since = np.where(self.last[where] == beat - 1, self.since[where], t)
        self.since[where] = since
        self.last[where] = np.where(ok, beat, self.last[where])
        return ok & (t - since >= DWELL_S)


class Book:
    """一张图、一个游戏日的结果：state 每格一个状态，seen 每个登记点一个状态，runs 记着用到了哪几趟、各到第几秒。
    changes 每变一次加一，界面靠它决定要不要重画。"""

    carried = False           # 是从旧点位表、旧地形数据、更小的扫描范围的存档换算来的，还没按新的存过

    def __init__(self, region, day, cells=None, spots=None, rule=None):
        self.region, self.day = region, day
        self.cells = cells_for(region) if cells is None else cells
        self.spots = spots_for(region) if spots is None else spots
        self.rule = rule_now() if rule is None else rule
        self.state = np.where(np.isfinite(self.cells.lo), MISSED, NONE).astype(np.uint8)
        self.seen = np.where(np.isfinite(self.spots.base), MISSED, NONE).astype(np.uint8)
        self.runs, self.changes = {}, 0
        self.wiped = {}           # 用户清空的那一刻，各趟记到第几秒：从记录补算时，这以前的不算
        self._waits = [[_Waits(shape) for shape in (self.state.shape, self.seen.shape)] for _ in range(2)]
        self._beats = [0, 0]      # 「确认」「可能」各自的连续编号
        self.begin()

    def begin(self):
        """从头开始等：新的一趟、换了图。"""
        self._at, self._lost = None, False

    def wipe(self):
        """全部忘掉，从这一刻重新算。用到了哪几趟还记着，不然下次又从跑图记录里补回来。"""
        for state in (self.state, self.seen):
            np.minimum(state, MISSED, out=state)
        self.changes += 1
        self.begin()

    def lose(self, t):
        """这一拍没认出位置：「确认」要重新等，「可能」看断了多久。"""
        self._lost = True

    def observe(self, t, x, y, z=None, sigma=None, agl=None):
        """一拍。x、y 是底图像素，z 是角色的真实高度（世界米）、sigma 是它的误差；没有真实高度时给离地高度 agl。
        只有真实高度和误差都有，才会记「确认」。"""
        cells, firm = self.cells, sigma is not None and (z is not None or agl is not None)
        if cells.data is None:
            z, firm = GUESS_AGL_M if agl is None else agl, False      # 没有数据包：当成平地
        elif z is None:
            base = cells.height(x, y) if math.isfinite(x) and math.isfinite(y) else None
            z = None if base is None else base + (GUESS_AGL_M if agl is None else agl)
        if z is None or not all(math.isfinite(v) for v in (t, x, y, z)):
            return self.lose(t)
        firm = firm and math.isfinite(sigma)
        u, v = x * cells.scale, y * cells.scale
        self._step(t, u, v)
        reach, size, spots = self.rule.reach, cells.size, self.spots
        here = 0 if spots.pocket is None else caves.room(self.region, x, y, z)
        i0, i1 = max(0, int((u - reach) // CELL_M)), min(size, int((u + reach) // CELL_M) + 1)
        j0, j1 = max(0, int((v - reach) // CELL_M)), min(size, int((v + reach) // CELL_M) + 1)
        changed = False
        if i0 < i1 and j0 < j1:
            dx = (np.arange(i0, i1) + .5) * CELL_M - u
            dy = (np.arange(j0, j1) + .5) * CELL_M - v
            where = np.s_[j0:j1, i0:i1]
            far = np.sqrt(dx[None, :] ** 2 + dy[:, None] ** 2)
            if spots.pocket is not None and (shut := spots.veil[where]).any():
                far[no_go.hidden(shut, here)] = np.inf
            changed = self._mark(self.state, 0, where, far, cells.lo[where], cells.hi[where], CELL_M / math.sqrt(2), z, sigma, firm, t)
        if len(spots.ids):
            far = np.sqrt((spots.u - u) ** 2 + (spots.v - v) ** 2)
            if spots.pocket is not None:
                far[no_go.hidden(spots.pocket, here)] = np.inf
            changed = self._mark(self.seen, 1, np.s_[:], far, spots.base, spots.base, 0., z, sigma, firm, t) or changed
        self.changes += changed

    def _step(self, t, u, v):
        gap = math.inf if self._at is None else t - self._at[0]
        steady = gap >= 0 and (self._at is None or
                               math.hypot(u - self._at[1], v - self._at[2]) <= JUMP_MPS * gap + JUMP_M)
        self._beats[0] += 1 if steady and gap <= GAP_S and not self._lost else 2
        self._beats[1] += 1 if steady and gap <= BRIDGE_S else 2
        self._at, self._lost = (t, u, v), False

    def _mark(self, state, kind, where, far, lo, hi, half, z, sigma, firm, t):
        """far 是到格子中心的水平距离，half 是中心到角的距离。「确认」要求整格、算上误差都在范围里；「可能」只看最好的估计。"""
        sure, maybe = self._waits[0][kind], self._waits[1][kind]
        near = np.maximum(np.maximum(lo - z, z - hi), 0.)
        new = np.where(maybe.enough(where, self.rule.holds(far, near), self._beats[1], t), MAYBE, 0)
        if firm:
            most = np.maximum(z - lo, hi - z) + 2 * sigma
            ok = self.rule.holds(far + half + NEAR_M, most, SLACK_M)
            new = np.where(sure.enough(where, ok, self._beats[0], t), SURE, new)
        old = state[where]
        better = new > old
        if not better.any():
            return False
        state[where] = np.where(better, new, old)
        return True

    def merge(self, other):
        """把另一趟并进来：每格、每个登记点都留下好的那个。other 可以是跑图线程还在往里记的那本。"""
        if other.region != self.region or other.state.shape != self.state.shape or other.seen.shape != self.seen.shape:
            raise ValueError("不是同一张图的结果，不能合起来")
        np.maximum(self.state, other.state, out=self.state)
        np.maximum(self.seen, other.seen, out=self.seen)
        for name, t in list(other.runs.items()):     # 先抄一份：跑图线程这时可能正好记下一趟的名字
            self.runs[name] = max(self.runs.get(name, -1.), t)
        self.changes += 1


# ---- 跑图记录 ----

def _number(value):
    """记录里的一个数；没有、不是数、无穷大都算不知道。边飞边喂时可能是 numpy 的小数。"""
    good = isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, bool) and math.isfinite(value)
    return float(value) if good else None


def reading(row):
    """记录里的一行 → (秒, 图, 位置, 真实高度, 误差, 离地)。定位丢了位置是 None；不是新的一拍返回 None。"""
    t = _number(row.get("t"))
    if row.get("type") != "flight" or t is None or row.get("region") not in METERS_PER_PIXEL:
        return None
    at = _number(row.get("x")), _number(row.get("y"))
    if "ground_bound" in row:
        return t, row["region"], None if None in at else at, None, GROUND_SIGMA_M, 0.
    if "located_fix" not in row or row.get("space") or row.get("ctrl"):
        return None         # 按升降键时会把上一拍原样再写一行，不是又看了一眼
    if not row["located_fix"] or None in at:
        return t, row["region"], None, None, None, None
    z = _number(row.get("exact_z"))
    if z is not None:
        return t, row["region"], at, z, _number(row.get("exact_sigma")), None
    agl = _number(row.get("floor_agl_m"))
    if agl is None:
        agl = _number(row.get("replay_visual_height"))
    if agl is None and row.get("height_integral") is None:
        agl = 0.            # 没在飞：站在地上。飞着又什么都不知道的，留给 observe 按 30 米算
    return t, row["region"], at, None, None, agl


def rows(path, more=b""):
    """跑图记录里跟定位有关的行，写着 more 的也要。正在写的那趟也能读：一次读完就放手，没写完的半行不算。"""
    # 仍然一次取完、马上关文件。逐行看这份快照，不同时留着整份和拆好的所有行。
    for line in io.BytesIO(Path(path).read_bytes()):
        if not line.endswith(b"\n"):
            break
        if b'"located_fix"' in line or b'"ground_bound"' in line or more and line.find(more, 0, -1) >= 0:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def started(name):
    """跑图记录的文件夹名就是开跑的北京时间；看不懂返回 None。"""
    try:
        return datetime.strptime(str(name)[:15], "%Y%m%d_%H%M%S").replace(tzinfo=BEIJING)
    except ValueError:
        return None


def game_day(when):
    """北京时间凌晨 4 点换天。"""
    return (when.astimezone(BEIJING) - timedelta(hours=4)).strftime("%Y-%m-%d")


class Tracker:
    """一趟跑图的账。跑图线程每写一行记录就 feed 一次（同一个字典，t 是记录里的秒数），books 按 (游戏日, 图) 分开。
    平时接着当天的存档往上加；resume=False 时从空的开始。hand：不是跑图，是开着「帮我盯着」自己玩（watch.HandTracker）。"""

    def __init__(self, run, root=None, rule=None, resume=True, hand=False):
        self.run, self.root, self.rule, self.resume, self.hand = str(run), root, rule, resume, hand
        self._kept = {}           # keep 上一次存到哪一步，没变就不写
        self.start = started(self.run)
        if self.start is None:
            raise ValueError(f"跑图记录的名字不是时间：{run}")
        self.books, self._key = {}, None
        self._lock = Lock()       # 用户在界面上清空时，和正在记的那一拍错开

    def feed(self, row):
        tick = reading(row)
        if tick is not None:
            with self._lock:
                self._note(*tick)

    def wipe(self, key, runs):
        """用户清空了 key（游戏日, 图）：正在记的那本从头来。runs 是到这一刻为止已经算过的几趟。"""
        with self._lock:
            book = self.books.get(key)
            if book is not None:
                book.wipe()
                book.runs.update(runs)
                book.wiped.update(runs)

    def _note(self, t, region, at, z, sigma, agl):
        key = game_day(self.start + timedelta(seconds=t)), region
        if key != self._key:
            self._key = key
            if key not in self.books:
                saved = load(*key, self.root) if self.resume and self.rule is None else None
                self.books[key] = saved or Book(region, key[0], rule=self.rule)
            self.books[key].begin()
        book = self.books[key]
        book.runs[self.run] = max(book.runs.get(self.run, -1.), t)
        if at is None:
            book.lose(t)
        else:
            book.observe(t, *at, z=z, sigma=sigma, agl=agl)

    def save(self):
        """存盘。要几十毫秒，在段落之间或收尾时叫，不要放进每一拍。"""
        for book in self.books.values():
            save(book, self.root)

    def keep(self):
        """边记边存，手动的账用。它没有跑图记录可以重算，存以前先把存档里别人写的并进来，谁也不盖掉谁。没变化不写。"""
        with _files:
            for key, book in list(self.books.items()):
                if self._kept.get(key) == book.changes:
                    continue
                have = load(*key, self.root, book.rule)          # 记到一半改了范围的，也照这一本开头的算
                with self._lock:
                    if have is not None:
                        book.merge(have)
                        book.wiped = {**book.wiped, **have.wiped}
                    save(book, self.root)
                    self._kept[key] = book.changes


_live, _live_lock = None, Lock()
_due = False             # 地形数据、刷新点换过了，格子和登记点还欠着没重算


def renew():
    """地形数据、刷新点刚装上、换过：格子、登记点下次照新的算。正有账在记的先欠着：那本是照旧的建的，中途换了两边长短对不上。"""
    global _due
    with _live_lock:
        _due = True
        _forget()


def due():
    """欠着没重算。手动的账看到了就存好、放手，照新的重开一本。"""
    return _due


def _forget():
    """没有账在记了，欠着的现在做。拿着 _live_lock 叫。"""
    global _due
    if _due and _live is None:
        _due = False
        cells_for.cache_clear()
        spots_for.cache_clear()


def alike(a, b):
    """两本是不是照同一套地形、登记点、同一个扫描范围记的。不是就合不起来。"""
    return a.cells.version == b.cells.version and a.spots.digest == b.spots.digest and a.rule == b.rule


def set_live(tracker):
    """登记正在跑的这趟的账。跑图线程开跑时给 Tracker，收尾存好以后给 None。"""
    global _live
    with _live_lock:
        _live = tracker
        _forget()


def claim(tracker):
    """手动的账来登记：正有别的账在记就不登记，返回登记上没有。"""
    global _live
    with _live_lock:
        _live = tracker if _live is None else _live
        return _live is tracker


def release(tracker):
    """撤掉自己登记的。已经换成别的账了就不动。"""
    global _live
    with _live_lock:
        _live = None if _live is tracker else _live
        _forget()


def flying():
    """正在自动跑图的那本账，没在跑是 None：自己玩时记的不算。"""
    tracker = live()
    return None if getattr(tracker, "hand", False) else tracker


def live():
    """正在记的那本 Tracker（自动跑图，或者开着「帮我盯着」自己玩），没有是 None。另一个线程还在往里记：用 books.get 取一本，看 changes 变没变，自己另抄一份再画。"""
    with _live_lock:
        return _live


def _rule_of(log, now=None):
    """这一趟按什么算扫到：那时候的扫描范围和现在的，听小的。游戏刚改大的那天，改以前飞的照旧；自己填大了又改回来的，不留多算的。
    now：照这个算，不给就是现在的。补算到一半范围又改了的，也要照那一本开头的。"""
    try:
        with open(log, "rb") as stream:
            own = _number(json.loads(stream.readline()).get("scan_m"))
    except (OSError, ValueError, AttributeError):
        own = None
    now = now or rule_now()
    return now if math.isinf(now.ball) else replace(now, ball=min(now.ball, own or float(scan_range.LOW_M)))


def rebuild_run(folder, rule=None, until=None, since=-1.):
    """从一趟的 log.jsonl 重建，返回 {(游戏日, 图): Book}。since、until：只算第几秒以后、到第几秒。"""
    folder = Path(folder)
    tracker = Tracker(folder.name, rule=rule or _rule_of(folder / "log.jsonl"), resume=False)
    for row in rows(folder / "log.jsonl"):
        t = _number(row.get("t")) or 0.
        if until is not None and t > until:
            break
        if t > since:
            tracker.feed(row)
    return tracker.books


def _last_tick(log):
    """这趟记到第几秒了。先看文件末尾；收尾日志太长、末尾没有定位行时才整份找，不然整趟会被当成没记录。"""
    for reach in (1 << 16, None):
        with open(log, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(0 if reach is None else max(0, size - reach))
            tail = stream.read().split(b"\n")[:-1]
        for line in reversed(tail):
            if b'"located_fix"' in line or b'"ground_bound"' in line:
                try:
                    tick = reading(json.loads(line))
                except ValueError:
                    continue
                if tick is not None:
                    return tick[0]
        if reach is not None and size <= reach:
            break
    return 0.


def runs_of(day, runs=None):
    """这个游戏日里、现在这个游戏号跑的趟：[(文件夹, 记到第几秒，最多到这天结束)]，先跑的在前。"""
    begin = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=BEIJING) + timedelta(hours=4)
    end, found = begin + timedelta(days=1), []
    mine = account.at(Path(RUNS if runs is None else runs).parent)
    try:
        folders = sorted(Path(RUNS if runs is None else runs).iterdir())
    except OSError:
        return []
    for folder in folders:
        start = started(folder.name)
        if start is None or not begin - timedelta(days=1) < start < end or not (folder / "log.jsonl").is_file():
            continue
        if not mine.owns(account.of_run(folder), f"{start:{account.TIME}}"):
            continue
        last = _last_tick(folder / "log.jsonl")
        if last > 0 and start + timedelta(seconds=last) >= begin:
            found.append((folder, min(last, (end - start).total_seconds())))
    return found


# ---- 存取：每天每张图一个文件，几 KB ----

def _file(day, region, root, rule=None):
    """存在哪。扫描范围改过的，每种范围各存一份（后面多一截 .r300），改来改去谁也不盖掉谁；100 米的名字和以前一样。"""
    ball = (rule or rule_now()).ball
    return Path(ROOT if root is None else root) / (f"{day}-{region}.npz" + ("" if math.isinf(ball) or ball == scan_range.LOW_M else f".r{ball:.0f}"))


def _others(day, region, root, rule):
    """这一天这张图，照别的范围存着的几份：[(多少米, 文件)]，小的在前。"""
    mine, name, found = _file(day, region, root, rule), f"{day}-{region}.npz", []
    for path in mine.parent.glob(f"{name}*"):
        reach = re.fullmatch(r"(?:\.r(\d+))?", path.name[len(name):])
        if reach and path != mine:
            found.append((float(reach[1] or scan_range.LOW_M), path))
    return sorted(found)


def kept(root=None):
    """存着档的每一天每张图：{(游戏日, 图)}。只看文件名。"""
    try:
        return {(path.name[:10], path.name[11:].partition(".")[0]) for path in Path(ROOT if root is None else root).glob("[0-9]*-*.npz*") if path.name[10:11] == "-"}
    except OSError:
        return set()


def _tag(book):
    """换了判据，旧结果就不能接着用；换了地形数据、点位表，要先换算（_carry）。"""
    rule = [None if math.isinf(v) else v for v in (book.rule.ball, book.rule.flat, book.rule.tall)]
    return {"schema": SCHEMA, "cell": CELL_M, "day": book.day, "region": book.region, "ground": book.cells.version,
            "spots": book.spots.digest, "rule": rule}


def save(book, root=None):
    """存一天一张图的结果，返回文件路径。先写临时文件再换名，断电也不会留下半个。"""
    path = _file(book.day, book.region, root, book.rule)
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = json.dumps(dict(_tag(book), runs=book.runs, wiped=book.wiped), ensure_ascii=False).encode()
    pack = io.BytesIO()
    np.savez_compressed(pack, meta=np.frombuffer(meta, np.uint8), state=book.state.copy(), seen=book.seen.copy(), ids=np.array(book.spots.ids, str))
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
        stream.write(pack.getvalue())
    try:
        for attempt in range(3):
            try:
                os.replace(stream.name, path)
                return path
            except PermissionError:       # 别人正好在读，等一下再换
                if attempt == 2:
                    raise
                time.sleep(.05)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def load(day, region, root=None, rule=None):
    """读一天的存档，照 rule（不给就是现在的）记的那份。没有、坏了的返回 None，由 open_day 从记录重建。
    照更小的范围看过的，照现在的也算看过，并进来；照更大的不算，只认他在那时清空过。只有改过扫描范围的人才会有别的几份。"""
    rule = rule or rule_now()
    own, others = _file(day, region, root, rule), _others(day, region, root, rule)
    book = _read(own, day, region, rule)
    parts = [(reach, part) for reach, path in others if (part := _read(path, day, region, replace(rule, ball=reach))) is not None]
    less, wiped = [part for reach, part in parts if reach < rule.ball], {}
    for _, part in parts:
        for name, t in part.wiped.items():
            wiped[name] = max(wiped.get(name, -1.), t)
    if book is None:
        if not less and not wiped:
            return None
        book = Book(region, day, rule=rule)
        book.carried = True
        if less and not own.exists():            # 自己那份坏了的，几趟都从记录重算。照更大的范围飞过的那几趟，小的那份里截短了，也要重算
            longer = {name for reach, part in parts if reach > rule.ball for name in part.runs}
            book.runs = {name: t for name, t in less[-1].runs.items() if name not in longer}
    runs = dict(book.runs)
    for part in less:
        book.merge(part)
    book.runs = runs                             # 照更小的范围算过的那几趟，照现在的还没算：有自己那份的，留给 open_day 去补
    for name, t in wiped.items():
        book.wiped[name], book.runs[name] = max(book.wiped.get(name, -1.), t), max(book.runs.get(name, -1.), t)
    return book


def _read(path, day, region, rule):
    """一个存档文件。没有、坏了、不是照 rule 记的返回 None；点位表、地形数据换过的换算过来。zip 自带校验和，坏一个字节也认得出。"""
    try:
        with np.load(io.BytesIO(path.read_bytes()), allow_pickle=False) as pack:
            meta, state, seen = json.loads(pack["meta"].tobytes()), pack["state"], pack["seen"]
            runs, wiped = ({str(name): float(t) for name, t in part.items()} for part in (meta.pop("runs"), meta.pop("wiped", {})))
            ids = pack["ids"].tolist() if "ids" in pack.files else None
    except (OSError, ValueError, KeyError, EOFError, TypeError, AttributeError, RuntimeError, zipfile.BadZipFile, zlib.error):
        return None                              # RuntimeError：坏在文件头的标志位上，会被当成加了密、压法不认识
    book = Book(region, day, rule=rule)
    book.wiped, tag = wiped, _tag(book)
    if ({**meta, "ground": "", "spots": ""} != {**tag, "ground": "", "spots": ""} or state.dtype != np.uint8 or seen.dtype != np.uint8
            or state.shape != book.state.shape or max(state.max(), seen.max(initial=0)) > SURE):
        return None
    if meta != tag:
        if ids is None:                          # 2026-12-22 以前的存档没记编号，那时都是社区地图的点
            community = [p.sid for p in susu.load().points if p.region == region and p.category == "kiboHabitat"]
            ids = community if meta["spots"] == _digest(community) else []
        _carry(book, state, dict(zip(ids, seen.tolist())))
        book.runs = runs if len(ids) == len(seen) and meta["ground"] == tag["ground"] else dict(wiped)      # 换算不全的，再从记录补算
        return book
    if seen.shape != book.seen.shape:
        return None
    book.state[:], book.seen[:], book.runs = state, seen, runs
    return book


def _carry(book, state, old):
    """登记点、地形数据换过以后，把旧存档换算过来：看过的不能又变成没看过。old 是旧的 {编号: 状态}。
    格子照搬。登记点有同一个编号的照搬；没有的，看它那个刷新点以前是不是每一处都看过，再看它脚下那一格（在洞里、树上的，那一格说了不算），取好的。"""
    cells, spots, worst = book.cells, book.spots, {}
    book.state[:] = np.where(np.isfinite(cells.lo), np.maximum(state, MISSED), NONE)
    for sid, was in old.items():
        point = sid.split("~")[0]
        worst[point] = min(was, worst.get(point, SURE))
    i, j = (np.minimum((v // CELL_M).astype(np.int64), cells.size - 1) for v in (spots.u, spots.v))
    level = (spots.base >= cells.lo[j, i] - STEP_M) & (spots.base <= cells.hi[j, i] + STEP_M)
    was = np.array([old.get(sid, worst.get(sid.split("~")[0], MISSED)) for sid in spots.ids], np.uint8)
    book.seen[:] = np.where(np.isfinite(spots.base), np.maximum(np.maximum(was, np.where(level, book.state[j, i], MISSED)), MISSED), NONE)
    book.carried = True


_files = Lock()          # 读出来、补算、再存回去的，和清空的轮着来：不然清空以前读的那份会盖回去


def _in_turn(act):
    @wraps(act)
    def run(*args, **kwargs):
        with _files:
            return act(*args, **kwargs)
    return run


@_in_turn
def open_day(day, region, root=None, runs=None):
    """这一天这张图几趟合起来的结果。存档坏了、缺了哪一趟，就从跑图记录补上再存好。每补一趟约一两秒，放后台线程。"""
    book, path = load(day, region, root), _file(day, region, root)
    if book is None:
        if path.exists():
            logger.warning("扫过的地方：%s 的存档坏了或对不上现在的数据，从跑图记录重建", day)
        book, stale = Book(region, day), True
    else:
        stale = book.carried
    for folder, last in runs_of(day, runs):
        if last > book.runs.get(folder.name, -1.) + 1.:
            part = rebuild_run(folder, _rule_of(folder / "log.jsonl", book.rule), since=book.wiped.get(folder.name, -1.)).get((day, region))
            if part is not None:
                book.merge(part)
            book.runs[folder.name], stale = last, True
    if stale and (book.runs or path.exists()):       # 没跑过的一天不留空存档
        try:
            save(book, root)
        except OSError:
            logger.warning("扫过的地方：%s 的结果没存下来，下次再从跑图记录补算", day, exc_info=True)
    return book


@_in_turn
def wipe(day, region, root=None, runs=None):
    """清空这一天这张图，从这一刻重新算，返回那本空的。跑过的几趟都记成算过了：记录还留着，但不会再补回来。
    正在跑的那趟也从头记。要读一遍这天各趟的记录、再存盘，放后台线程。"""
    book, tracker = Book(region, day), live()
    book.runs = {folder.name: last for folder, last in runs_of(day, runs)}
    book.wiped = dict(book.runs)
    if tracker is not None:
        tracker.wipe((day, region), book.runs)
    save(book, root)
    for _, path in _others(day, region, root, book.rule):       # 照别的范围记的几份也一起清掉，不然改一下范围又冒出来
        path.unlink(missing_ok=True)
    return book


# ---- 给界面的数 ----

@dataclass(frozen=True)
class Counts:
    """points：每种状态几个登记点。area：每种状态有多少平方米能站人的地方，没有数据包时算不出，全是 0。"""
    points: dict
    area: dict

    def point_share(self, state):
        total = sum(self.points.values())
        return self.points[state] / total if total else None

    def area_share(self, state):
        total = sum(self.area.values())
        return self.area[state] / total if total else None


@dataclass(frozen=True)
class Unseen:
    id: str
    name: str
    x: float
    y: float
    state: int


@dataclass(frozen=True)
class Patch:
    """一处没扫到的地方。size 是东西、南北各多少米；box 是底图像素（左、上、右、下）；centre 是底图像素；spots 是登记点编号。"""
    name: str
    count: int
    size: tuple
    box: tuple
    centre: tuple
    spots: tuple


def count(book):
    points = {state: int((book.seen == state).sum()) for state in WORDS}
    area = np.bincount(book.state.ravel(), weights=book.cells.stand.ravel(), minlength=4)
    return Counts(points, {state: float(area[state]) for state in WORDS})


def unseen(book):
    """还没确认扫到的登记点，没扫到的在前、可能扫到的在后。"""
    spots = book.spots
    return [Unseen(spots.ids[i], spots.names[i], float(spots.x[i]), float(spots.y[i]), state)
            for state in (MISSED, MAYBE) for i in np.nonzero(book.seen == state)[0]]


@lru_cache(maxsize=1)
def _areas():
    """游戏自己划的地区：{图: [(名字, 底图像素多边形)]}。读不出来就只用传送点说地名。"""
    try:
        with susu.MAP_FILE.open(encoding="utf-8") as stream:
            rows_ = json.load(stream)["map"]["areas"]
        roots = {row["sceneId"]: row for row in rows_ if row["id"] == row["rootMainArea"] and row["sceneSize"]}
        found = {}
        for row in rows_:
            region, root = susu.REGIONS.get(row["sceneId"]), roots.get(row["sceneId"])
            if region and root and row["markAreaShow"] and row["name"] and row.get("vertices"):
                k = MAP_PX / root["sceneSize"][0]
                east, north = row["areaPos"][0] - root["areaPos"][0], row["areaPos"][2] - root["areaPos"][2]
                found.setdefault(region, []).append((row["name"], np.array(
                    [(MAP_PX / 2 + (east + p[0]) * k, MAP_PX / 2 - (north + p[2]) * k) for p in row["vertices"]], np.float32)))
        return found
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        logger.warning("地区划分读不出来，没扫到的地方只说离哪个传送点近", exc_info=True)
        return {}


def area(region, x, y):
    """在哪个地区里，都不在是空的。"""
    import cv2
    return next((name for name, shape in _areas().get(region, ()) if cv2.pointPolygonTest(shape, (float(x), float(y)), False) >= 0), "")


def by_area(book):
    """每个地区各有几个登记点、各是什么状态：[(地区名, {状态: 个数})]。不在任何地区里的归「其他地方」。"""
    names = [area(book.region, x, y) or "其他地方" for x, y in zip(book.spots.x, book.spots.y)]
    found = {}
    for name, state in zip(names, book.seen.tolist()):
        found.setdefault(name, dict.fromkeys(WORDS, 0))[state] += 1
    order = [name for name, _ in _areas().get(book.region, ())] + ["其他地方"]
    return [(name, found[name]) for name in order if name in found]


def place(region, x, y):
    """「狼嚎平原，唤雷遗迹传送点西边 300 米」。"""
    inside, near = area(region, x, y), place_text.near(region, x, y)
    return "，".join(filter(None, (inside, "" if near == place_text.UNKNOWN and inside else near)))


def _groups(u, v):
    """离得不到 LINK_M 的归一处，一处超过 SPLIT_M 从中间切开。返回下标数组。"""
    near = (u[:, None] - u) ** 2 + (v[:, None] - v) ** 2 <= LINK_M ** 2
    left, found = np.ones(len(u), bool), []
    for i in range(len(u)):
        if left[i]:
            group = near[i].copy()
            while True:
                more = near[group].any(0)
                if (more == group).all():
                    break
                group = more
            left &= ~group
            found.append(np.nonzero(group)[0])
    out = []
    while found:
        group = found.pop()
        axis = max((u[group], v[group]), key=np.ptp)
        if np.ptp(axis) <= SPLIT_M:
            out.append(group)
        else:
            low = axis <= (axis.min() + axis.max()) / 2
            found += [group[low], group[~low]]
    return out


def missing(book, here=None):
    """还没扫到的地方，按片区归好。here 给底图像素就近的在前，不给就登记点多的在前。"""
    spots, scale = book.spots, book.cells.scale
    index = np.nonzero(book.seen == MISSED)[0]
    patches = []
    for group in _groups(spots.u[index], spots.v[index]) if len(index) else ():
        x, y = spots.x[index[group]], spots.y[index[group]]
        box = tuple(float(v) for v in (x.min(), y.min(), x.max(), y.max()))
        centre = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        patches.append(Patch(place(book.region, *centre), len(group), ((box[2] - box[0]) * scale, (box[3] - box[1]) * scale),
                             box, centre, tuple(spots.ids[i] for i in index[group])))
    if here is None:
        return sorted(patches, key=lambda p: (-p.count, p.name))
    return sorted(patches, key=lambda p: math.dist(p.centre, here))


def left_over(book):
    """估计还有几只特殊奇波没看到：(可能的都看过了算, 可能的都没看到算)。没有核实过的概率返回 None。"""
    total = int((book.seen != NONE).sum())
    if book.region not in PER_MAP or not total:
        return None
    missed, maybe = (int((book.seen == state).sum()) for state in (MISSED, MAYBE))
    return PER_MAP[book.region] * missed / total, PER_MAP[book.region] * (missed + maybe) / total


def left_over_words(book):
    odds = left_over(book)
    if odds is None:
        return "估不出还有几只特殊奇波没看到：这张图的出现概率没核实。"
    low, high = (f"{v:.1f}" for v in odds)
    if high == "0.0":
        text = "差不多都看过了，估计没有漏下的特殊奇波。"
    elif low == "0.0":                  # 是平均数，不是上限，不能说「最多」
        text = f"把可能扫到的都当没看到，估计平均还有 {high} 只特殊奇波没看到。"
    else:
        text = f"估计平均还有 {low if low == high else f'{low} 到 {high}'} 只特殊奇波没看到。"
    return (text + f"按凌晨 4 点刷新后这张图平均 {PER_MAP[book.region]:.1f} 只、平分到每个会出奇波的点算；"
                   "站着不动的奇波会不会变特殊、每类最多几只、探索等级加成没核实，都没算。")


def _share(value):
    return "算不出" if value is None else f"{100 * value:.0f}%"


def report(book, title=None):
    """给人看的小结，一行一句。"""
    counts, names = count(book), place_text.MAPS
    total = sum(counts.points.values())
    lines = [title or f"{names.get(book.region, book.region)}　{book.day}（{len(book.runs)} 趟）"]
    if total:
        lines.append(f"{total} 个登记点：" + "，".join(
            f"{WORDS[s]} {counts.points[s]} 个（{_share(counts.point_share(s))}）" for s in (SURE, MAYBE, MISSED))
            + (f"，没有地面数据 {counts.points[NONE]} 个" if counts.points[NONE] else ""))
    else:
        lines.append("这张图没有登记点。")
    if sum(counts.area.values()):
        lines.append(f"能站人的地方 {sum(counts.area.values()) / 1e6:.2f} 平方公里：" + "，".join(
            f"{WORDS[s]} {_share(counts.area_share(s))}" for s in (SURE, MAYBE, MISSED)))
    else:
        lines.append("能站人的地方有多大算不出：本机没有这张图的地形数据，扫到的都只算「可能」。")
    if len(areas := by_area(book)) > 1:
        lines.append("按地区，确认加可能扫到的：" + "，".join(
            f"{name} {_share((states[SURE] + states[MAYBE]) / sum(states.values()))}" for name, states in areas))
    patches = missing(book)
    if patches:
        lines.append(f"还没扫到的地方有 {len(patches)} 处，登记点多的在前：")
        for i, patch in enumerate(patches[:12], 1):
            wide = " × ".join(f"{max(10, round(v, -1)):.0f}" for v in patch.size)
            lines.append(f"  {i}. {patch.name}，{patch.count} 个登记点，约 {wide} 米")
        if len(patches) > 12:
            lines.append(f"  还有 {len(patches) - 12} 处，一共 {sum(p.count for p in patches[12:])} 个登记点。")
    elif total:
        lines.append("登记点都扫到或可能扫到了。")
    lines.append(left_over_words(book))
    lines.append(f"算法：角色和地面{book.rule.words()}，连着待满 {DWELL_S:g} 秒。「确认」要有真实高度，误差按两倍放宽。")
    return lines


# ---- 图层 ----

HIDDEN = 4               # 红线外面不画
P = 16                   # 图案 16 像素一循环，粘在地图上，拖动时不闪


def _tiles():
    """确认是绿底斜线，可能是黄色平涂。绿和黄在色弱的人眼里很接近，要靠图案分；斜线一亮一暗并排，浅的深的底图上都看得见。
    没扫到的地面不画：那里多半不出奇波，标出来倒像漏了一大片（用户 2026-12-22）。漏没漏只看刷新点，由界面画红圈。"""
    a, b = np.meshgrid(np.arange(P) % 8, np.arange(P) % 8)
    slant = (a + b) % 8
    paint = {SURE: ((slant >= 0, (74, 222, 128), 61), (slant == 2, (20, 83, 45), 100), (slant < 2, (187, 247, 208), 125)),
             MAYBE: ((slant >= 0, (245, 184, 61), 46),)}
    tiles = np.zeros((HIDDEN + 1, P, P, 4), np.uint8)
    for state, layers in paint.items():
        for spot, colour, ink in layers:        # 后画的盖在上面
            tiles[state][spot] = (*colour, ink)
    return tiles.reshape(-1, 4).copy().view(np.uint32).ravel()


_TILES = _tiles()


def _paint(look, dx, dy):
    """look 每个像素是什么状态 → RGBA。dx、dy 是图案的起点。"""
    height, width = look.shape
    phase = ((np.arange(height, dtype=np.int32) - dy) % P)[:, None] * P + ((np.arange(width, dtype=np.int32) - dx) % P)[None, :]
    return np.take(_TILES, look.astype(np.int32) * (P * P) + phase).view(np.uint8).reshape(height, width, 4)


def render(book, view, width, height):
    """半透明图层，RGBA。view 是 (中心 x, 中心 y, 缩放)，和大地图画布一样：中心是底图像素，缩放是一个底图像素占几个屏幕像素。"""
    x, y, zoom = view
    cells, k = book.cells, book.cells.scale / CELL_M
    grid = np.full((cells.size + 2, cells.size + 2), HIDDEN, np.uint8)
    grid[1:-1, 1:-1] = np.where(cells.play, book.state, HIDDEN)

    def lines(middle, length):
        at = (middle + (np.arange(length) + .5 - length / 2) / zoom) * k
        return np.clip(np.floor(at), -1, cells.size).astype(np.int64) + 1
    look = np.take(np.take(grid, lines(y, height), axis=0), lines(x, width), axis=1)
    return _paint(look, round(width / 2 - x * zoom), round(height / 2 - y * zoom))


def swatch(state, width=28, height=16):
    """图例上的小方块，图案和图层一样。"""
    return _paint(np.full((height, width), state, np.uint8), 0, 0)
