"""推多少像素鼠标，镜头转一度：量出来，不靠猜。只做计算，不推鼠标、不截图。约定见 docs/spec/calibrate.md。

每个人的「镜头灵敏度」不一样。只看前后两张画面挪了多少会偏：镜头绕着人转，近处的东西转得比远处少，焦距也说不准。
2026-12-22 同一个号这样量到 13.9，照整圈算是 12.6。所以两个方向都凑一个知道有多大的角：
- 左右：转满一圈，拿停下来的样子和开头那几张比还差几度。一圈就是 360 度。
- 上下：没有整圈，但是骑着会飞的坐骑，镜头只能从仰 70 度转到俯 70 度（游戏数据里 17 只都一样）。
  从最低往上抬、从最高往下压，停在同一处，两段合起来就是 140 度。
同样推这么多，游戏里每一下真转多少有一成上下的出入（同一天两份实机录像：0.84 到 1.2 倍），大下小下都这样。
所以拆成很多小下推，来回多走几趟取平均。飞的时候转向也是小下小下推的，量的和用的是同一回事。
用法：follow(推鼠标, 等几秒, 取画面)；也可以自己拿 measure() 一步一步走。
"""
from __future__ import annotations

from collections import deque
import json
import math
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from statistics import median

import cv2
import numpy as np

from src.kibo.records import BEIJING

STORE = Path("user_data/camera_rates.json")
SLOWEST, FASTEST = 2., 80.       # 每度几像素，超出这个范围的不信
RANGE = 140.                     # 镜头从最低到最高一共几度
PUSH_MAX = 2000                  # 一下最多推这么多像素：输入助手的上限
STEP_DEG = 7.                    # 开头几个方向每隔几度记一张：真画面隔 13 度以内个个认得出，隔 20 度就认不出了
PIECE_DEG = 4.                   # 来回量的时候，一小下推几度
GAP_S, WAIT_S = .015, .3         # 连着推两下隔多久，差不多一帧；推完等多久再看
LATE_S = 1.                      # 一步比说好的多花这么久：电脑卡住了，推出去的可能没算数，这一轮作废
AGAIN, ENOUGH_S = 3, 15.         # 最多从头来几次；已经花了这么久还没量成就不再来，过一会儿换个地方更有用
CLOSE, TRIPS = .035, 5           # 两趟差这么多以内算一样；最多走几趟
SEEK_DEG = 20.                   # 停下来认不出在哪儿，每隔这么多度找一处
LIFT_DEG = 56.                   # 从最低往上抬几度去认景物
NEAR_BY = .95                    # 近处的东西转得少：画面上看到的转角平均是真的这么多倍。只拿来估个大概，好知道往哪儿转
BACK_PX = 200                    # 没量成时，每下推这么多转回去

# ---- 两张画面之间镜头转了几度 ----
FOCAL = .5 / math.tan(math.radians(30))     # 焦距是画面高的几倍：游戏镜头竖直视场 60 度。只影响小步估的数
HIGH = 540                       # 先缩到这么高
SIDES = ((.02, .42, .36, .88), (.24, .11, .36, .42), (.64, .12, .83, .88))   # 只看两侧：中间是角色和坐骑，四角是界面
EDGE = 40                        # 找角点要看周围一圈，裁的时候多带这么宽的边
NEED, CELLS = 14, 5              # 至少这么多处景物说法一致，还要分在这么多小块里，不然是碰巧
FIT_DEG, FIT_SHARE = .16, .04    # 差多少度以内算一致；转得多时近处远处差得也多，按转角再放宽这么多
STILL_PX = .7                    # 推过鼠标还贴在原处的是界面，不是景物
LEAN_DEG = 60.                   # 镜头低头、抬头不到这么多：量的时候都在平视附近
AGREE_DEG, APART_DEG = 2.2, 3.5  # 对着几张算出来的差在这么多度以内算一样；那几张至少错开这么多度
STAY_PX, STAYS, GOES = 2.5, .6, .2       # 镜头挪没挪：差这么多像素以内算还在原处；两张都认得出的里头，在原处的占到这么多是没挪，不到后一个数是挪了
STAY_POINTS, GO_POINTS = 40, 25  # 在原处的至少这么多处，才敢说没挪；两张都认得出的至少这么多处，才敢说挪了
STILL_POINTS, STILL_DEG = 60, .5 # 一动没动：这么多处景物都说转了不到这么多度（真画面没动时 498 到 1308 处）


@dataclass(frozen=True, eq=False)
class Seen:
    """一张画面两侧认得出的角点：离画面正中几像素，各长什么样。"""
    points: np.ndarray
    codes: np.ndarray


@dataclass(frozen=True)
class Turn:
    yaw: float                   # 往右转了几度
    pitch: float                 # 往下低了几度
    points: int                  # 几处景物说法一致
    sure: float                  # 多大把握，0 到 1


def see(frame):
    """记下一张画面里的景物。没有画面、一片空白时是 None。"""
    if frame is None or not getattr(frame, "size", 0):
        return None
    gray = cv2.cvtColor(frame[:, :, :3], cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    if gray.shape[0] != HIGH:
        size = round(gray.shape[1] * HIGH / gray.shape[0]), HIGH
        gray = cv2.resize(gray, size, interpolation=cv2.INTER_AREA if gray.shape[0] > HIGH else cv2.INTER_CUBIC)
    high, wide = gray.shape
    gray = cv2.createCLAHE(3., (8, 8)).apply(cv2.GaussianBlur(gray, (0, 0), 1.2))      # 雾里、夜里反差小，先拉开
    finder, spots, codes = cv2.ORB_create(700, nlevels=5, fastThreshold=7), [], []
    for x0, y0, x1, y1 in SIDES:             # 三块各有名额，不让翅膀占满；只裁出要看的，比整张找快四倍
        x0, y0, x1, y1 = int(x0 * wide), int(y0 * high), int(x1 * wide), int(y1 * high)
        left, top = max(0, x0 - EDGE), max(0, y0 - EDGE)
        part = gray[top:y1 + EDGE, left:x1 + EDGE]
        mask = np.zeros_like(part)
        mask[y0 - top:y1 - top, x0 - left:x1 - left] = 255
        found, code = finder.detectAndCompute(part, mask)
        if code is not None:
            spots += [(p.pt[0] + left, p.pt[1] + top) for p in found]
            codes.append(code)
    if len(spots) < NEED:
        return None
    return Seen(np.float64(spots) - ((wide - 1) / 2, (high - 1) / 2), np.vstack(codes))


def _match(a, b):
    """两张画面里长得一样的点：(在 a 里第几个, 在 b 里第几个)。"""
    best = {}
    for row in cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(a.codes, b.codes, k=2):
        if len(row) == 2 and row[0].distance < .78 * row[1].distance:
            old = best.get(row[0].trainIdx)
            if old is None or row[0].distance < old.distance:
                best[row[0].trainIdx] = row[0]
    rows = [(m.queryIdx, m.trainIdx) for m in best.values()]
    return np.array(rows, int).reshape(-1, 2).T


def _rays(points):
    rays = np.column_stack((points, np.full(len(points), FOCAL * HIGH)))
    return rays / np.linalg.norm(rays, axis=1)[:, None]


def _frame(u, v):
    """两个方向定出一副架子，两张画面的架子一对，就知道镜头怎么转的。"""
    middle, normal = u + v, np.cross(u, v)
    middle /= np.linalg.norm(middle, axis=1)[:, None]
    normal /= np.linalg.norm(normal, axis=1)[:, None] + 1e-12
    return np.stack((middle, np.cross(normal, middle), normal), -1)


def _spin(a, b):
    """多数景物说的是哪一种转法。返回 (转动矩阵, 哪些说得通)，说不清是 None。a、b 是同一批景物前后的方向。"""
    i, j = np.random.default_rng(0).integers(0, len(a), (2, 600))
    apart = np.sum(a[i] * a[j], 1)
    use = (apart < math.cos(math.radians(4))) & (abs(apart - np.sum(b[i] * b[j], 1)) < .02)
    i, j = i[use], j[use]
    if not len(i):
        return None
    turns = np.einsum("nij,nkj->nik", _frame(b[i], b[j]), _frame(a[i], a[j]))

    def near(turn):
        angle = np.arccos(np.clip((np.trace(turn, axis1=-2, axis2=-1) - 1) / 2, -1, 1))
        return np.cos(math.radians(FIT_DEG) + FIT_SHARE * angle)
    fits = np.einsum("nij,mj,mi->nm", turns, a, b) > near(turns)[:, None]
    fit = fits[int(np.argmax(fits.sum(1)))]
    for _ in range(3):
        if fit.sum() < NEED:
            return None
        u, _, v = np.linalg.svd(b[fit].T @ a[fit])
        turn = u @ np.diag((1., 1., np.sign(np.linalg.det(u @ v)))) @ v
        fit = np.sum(a @ turn.T * b, 1) > near(turn)
    return (turn, fit) if fit.sum() >= NEED else None


def _angles(turn):
    """转动 → (往右转几度, 往下低几度)。镜头不会歪头：要歪着头才说得通的不是镜头在转，是翅膀在扇，返回 None。"""
    side = math.hypot(turn[0, 1], turn[0, 2])
    yaw = math.degrees(math.atan2(math.copysign(side, -turn[0, 2]), turn[0, 0]))      # 左右转了几度，和当时低头多少没关系
    pitch = math.degrees(math.atan2(turn[2, 1] - turn[1, 2], turn[1, 1] + turn[2, 2]))
    if abs(yaw) <= max(1., .5 * abs(pitch)):
        return math.degrees(math.atan2(-turn[0, 2], turn[0, 0])), pitch               # 左右几乎没转：歪的那一点是点位误差，不算进来
    return None if abs(turn[0, 1]) > side * math.sin(math.radians(LEAN_DEG)) else (yaw, pitch)


def turns(a, b, pushed=False):
    """看过 a 以后镜头转到了 b，可能是怎么转的，说法一致的景物多的在前。常常不止一种：
    翅膀和人一直在镜头前面，会凑成一伙说「没转」；近处的东西又转得比远处少。pushed：中间推过鼠标，贴着没动的点是界面。"""
    if a is None or b is None:
        return []
    i, j = _match(a, b)
    p, q = a.points[i], b.points[j]
    if pushed:
        moved = np.linalg.norm(p - q, axis=1) > STILL_PX
        p, q = p[moved], q[moved]
    out = []
    for _ in range(4):
        found = _spin(_rays(p), _rays(q)) if len(p) >= NEED else None
        if found is None:
            break
        turn, fit = found
        count, angles = int(fit.sum()), _angles(turn)
        if angles and len(np.unique(p[fit] // 60, axis=0)) >= CELLS:
            out.append(Turn(*angles, count, count / (count + 20)))
        p, q = p[~fit], q[~fit]
    return sorted(out, key=lambda one: -one.points)


def turned(a, b, pushed=""):
    """最可能的那一种。景物太少、说法不一是 None。
    pushed 写推的是「左右」还是「上下」：就挑往那边转得多的一伙，人和坐骑怎么转都差不多在原处，越远的景物转得越足。
    这样也只能准到一成上下。"""
    ways = turns(a, b, bool(pushed))
    if not pushed or not ways:
        return ways[0] if ways else None

    def far(one):
        return abs(one.yaw if pushed == "左右" else one.pitch)
    ways = [one for one in ways if abs(one.pitch if pushed == "左右" else one.yaw) < .3 + .35 * far(one)]
    ways = [one for one in ways if far(one) >= .6 * max(map(far, ways))]          # 人和坐骑那一伙几乎没动，先去掉
    ways = [one for one in ways if one.points >= .25 * ways[0].points]
    return max(ways, key=far, default=None)


def still(a, b):
    """两张画面之间镜头一动没动：看得到的景物多半说「没转」。认不出景物不算没动。"""
    ways = turns(a, b)
    return bool(ways) and ways[0].points >= STILL_POINTS and max(abs(ways[0].yaw), abs(ways[0].pitch)) < STILL_DEG


def stays(a, b):
    """上下推过以后，镜头还在原处是真，挪过是假，景物太少说不准是 None。人贴着地、镜头朝下时，近处的地面跟着镜头挪，算不出转了几度，
    挪没挪照样看得出来。只在两张都认得出的那些里数：大翅膀一直在扇，占了画面一多半，拿全部的点当分母，没挪也只剩两成半（2026-12-23 实飞）。
    真画面 93 对没挪的最低 82%，挪过两度以上的 304 对最高 2%。翅膀碰巧扇回同一个样子也会有两三成看着没动，所以算得出转了的先信它。"""
    if a is None or b is None:
        return None
    i, j = _match(a, b)
    here = np.sum(np.linalg.norm(a.points[i] - b.points[j], axis=1) <= STAY_PX)
    turn = turned(a, b, "上下")
    if turn is not None and abs(turn.pitch) >= STILL_DEG and turn.points > GOES * here:      # 一二十处说转了，盖不过几百处没动的
        return False
    if here >= max(STAY_POINTS, STAYS * len(i)):
        return True
    return False if len(i) >= GO_POINTS and here <= GOES * len(i) else None


def _without_fixed(seen, later):
    """镜头转开以后还贴在原处的，是界面和人身上的，去掉。"""
    if seen is None or later is None:
        return seen
    i, j = _match(seen, later)
    stuck = i[np.linalg.norm(seen.points[i] - later.points[j], axis=1) <= STILL_PX]
    return Seen(np.delete(seen.points, stuck, 0), np.delete(seen.codes, stuck, 0))


# ---- 照着做的步骤 ----
POOR = "四周景物太少（天上、水面、大雾里），或者旁边有东西一直在动（比如正在挨打），这次量不出镜头转得多快"
BLIND = "拿不到游戏画面，这次没量成"
STUCK = "电脑中间卡住了，这次没量成"
SOFT = "镜头跟得太慢，量不准。请到游戏设置里把「柔和镜头」调小，再试一次"
LOST = "来回量了几趟，每趟都不一样，可能是游戏太忙，这次没量成"
BACKWARDS = "推鼠标的方向和镜头转的方向是反的。请到游戏设置里看看是不是打开了镜头反转，关掉再试"


@dataclass(frozen=True)
class Step:
    """推鼠标 (dx, dy)，等 wait 秒，look 是真的就取一张画面。右、下为正。"""
    dx: int = 0
    dy: int = 0
    wait: float = GAP_S
    look: bool = False


@dataclass(frozen=True)
class Rates:
    yaw: float                   # 左右，每度几像素
    pitch: float                 # 上下，每度几像素
    spread: float                # 几趟之间最多差多少（比例）
    times: int                   # 一共几趟
    focal: float | None = None   # 顺便量的：焦距大约是画面高的几倍。只准到一成，只拿来核对，不拿来算
    each: tuple = ()             # 每一趟各量到多少：左右的几趟、上下的几趟。只留着查


class _Again(Exception):
    """这一轮不算，从头来。"""


class _GiveUp(Exception):
    """再来也一样。"""


class _Hand:
    """away：离出发的方向还差几像素。lag：开了「柔和镜头」的人，镜头慢慢才跟上，每过这么多秒还差的只剩三分之一多。
    spent：一共花了多久，电脑卡住的那些不算。"""

    def __init__(self, late, piece):
        self.away, self.last, self.lag, self.gap, self.late, self.piece, self.spent = 0, None, 0., 0., late, piece, 0.

    def _do(self, step):
        self.away += step.dx
        frame, took = yield step
        self.spent += min(took, step.wait + self.late)
        if took > step.wait + self.late:
            raise _Again(STUCK)
        self.gap = took
        return frame

    def push(self, dx=0, dy=0, piece=PUSH_MAX):
        """拆成几下推，每下最多 piece 像素。"""
        dx, dy = round(dx), round(dy)
        count = math.ceil(max(abs(dx), abs(dy)) / max(1, min(PUSH_MAX, piece)))
        for k in range(count):
            x, y = (v * (k + 1) // count - v * k // count for v in (dx, dy))
            yield from self._do(Step(x, y))

    def turn(self, way, degrees, rate):
        """拆成很多小下，转这么多度。返回一共推了几像素。"""
        px = round(degrees * rate)
        yield from self.push(*((px, 0) if way == "左右" else (0, px)), piece=self.piece * rate)
        return px

    def slam(self, px):
        """上下推到头。推多了也停在头上，所以多推一倍，丢一下也到得了；等游戏算完再往回推，不然一来一回会在同一帧里抵掉。"""
        for _ in range(3):
            yield from self.push(0, px * .7)
        yield from self._do(Step(wait=WAIT_S))

    def look(self, turned=STEP_DEG):
        """等镜头停稳，取一张。turned：刚才大约转了几度。和上一张一模一样是画面没更新，再等等。"""
        wait = max(WAIT_S, self.lag * math.log(max(1., abs(turned)) / .1))
        for _ in range(4):
            frame = yield from self._do(Step(wait=wait, look=True))
            if frame is not None and (self.last is None or not np.array_equal(frame[::8, ::8], self.last)):
                self.last = np.array(frame[::8, ::8])
                return see(frame)
            wait = WAIT_S
        raise _Again(BLIND if frame is None else STUCK)


def _start(hand):
    """找一个景物够多的方向，推一小步看看转了几度。返回 (推之前的样子, 推了多少, 推完的样子, 看着转了几度)。"""
    for dx, dy, px in ((0, 0, 30), (0, 200, 30), (600, 0, 12), (1100, 0, 30), (2300, 0, 30)):
        yield from hand.push(dx, dy)
        before = yield from hand.look()
        yield from hand.push(px)
        after = yield from hand.look()
        got = turned(before, after, "左右")
        if got is not None and abs(got.yaw) > .15:
            if got.yaw < 0:
                raise _GiveUp(BACKWARDS)
            return before, px, after, got.yaw
    raise _GiveUp(POOR)


def _where(way, marks, here):
    """现在这个样子在开头那几张 [(离第一张几度, 样子)] 的哪儿：离第一张几度，都照画面上看到的算。认不出是 None。
    对着每一张各算一遍，几张说的是同一处才信，而且那几张要错得开：翅膀和人对着哪一张都说「没转」，算出来各不相同。"""
    rows = []
    for at, seen in marks:
        for one in turns(seen, here):
            main, other = (one.yaw, one.pitch) if way == "左右" else (one.pitch, one.yaw)
            if abs(other) < .5 + .35 * abs(main):                        # 多半是往别的方向转的，不是推出来的
                rows.append((at, one.points, abs(main), at + main))
    best = 0, 0, None
    for *_, spot in rows:
        group = {row[0]: row for row in sorted(rows) if abs(row[3] - spot) < AGREE_DEG}      # 每一张留景物最多的那个说法
        if group and max(group) - min(group) > APART_DEG:
            best = max(best, (len(group), sum(row[1] for row in group.values()), min(row[2:] for row in group.values())[1]))
    return best[2]                                                       # 差得越少，近处景物带来的偏差越小，用离得最近的那一张说的


def _go(hand, way, marks, degrees, rate):
    """转 degrees 度，看停在开头那几张的哪儿，认不出就前后找一找。返回 (一共推了几像素, 离第一张几度)。
    前后都找过了还认不出，从头再来也一样：2026-12-22 实机，一只精英奇波正在打人，来回三遍花了 42 秒。"""
    gone, at = 0, 0.
    for place in (0, -1, 1, -2, -3, 2, -4):                      # 四周东西近的时候多半转过了头，所以往回多找几处
        goal = degrees + math.copysign(SEEK_DEG, degrees) * place
        gone += yield from hand.turn(way, goal - at, rate)
        spot, at = _where(way, marks, (yield from hand.look(goal - at))), goal
        if spot is not None:
            return gone, spot
    raise _GiveUp(POOR)


def _settled(rates):
    """多数几趟说的那个数。只有一趟，或者各说各的，是 None。"""
    middle = median(rates)
    near = [rate for rate in rates if abs(rate / middle - 1) < (CLOSE / 2 if len(rates) == 2 else CLOSE)]
    return sum(near) / len(near) if len(near) > max(1, len(rates) / 2) else None


def _round(hand):
    """左右：一圈一圈来回转，一圈就是 360 度。返回 (每度几像素, 每趟各说多少, 焦距)。"""
    first, px, here, spot = yield from _start(hand)
    began = hand.away - px                                       # 第一张离出发的方向几像素：为了找景物，或者前一轮不算，可能已经转开了
    marks, pushed = [(0., first), (spot, here)], px              # 开头这几个方向都记下来，转回来时对上哪几个都行
    for step in range(3):
        more = round(STEP_DEG * NEAR_BY * pushed / marks[-1][0])
        yield from hand.push(more)
        here = yield from hand.look()
        if not step and not hand.lag:                            # 没推鼠标再看一眼：还在转，说明开了「柔和镜头」，前面几张都不算
            before, here = here, (yield from hand.look())
            drift, got = turned(before, here, "左右"), turned(marks[-1][1], before, "左右")
            if drift is not None and drift.yaw > .5 and got is not None:
                hand.lag = 1.3 * hand.gap / math.log(max(1.01, got.yaw / drift.yaw))
                raise _Again(SOFT) if hand.lag < .6 else _GiveUp(SOFT)
        got = turned(marks[-1][1], here, "左右")
        if got is None or got.yaw < 2:
            raise _Again(POOR)
        pushed += more
        marks.append((marks[-1][0] + got.yaw, here))
    spot = saw = marks[-1][0]
    marks = [(at, _without_fixed(seen, here)) for at, seen in marks[:-1]] + marks[-1:]
    each = pushed / saw                                          # 画面上每挪一度推了几像素。近处景物转得少，所以比真的偏大，只拿来折算停下后还差的那几度
    rate, rates, way = NEAR_BY * each, [], 1
    while len(rates) < TRIPS:
        gone, now = yield from _go(hand, "左右", marks, way * 360 + saw / 2 - spot, rate)       # 停在那几张正中间，前后都有得对
        rates.append((gone - (now - spot) * each) / (way * 360))
        spot, way, rate = now, -way, sum(rates) / len(rates)
        if done := _settled(rates):
            hand.away = began + round(spot * each)
            return done, rates, FOCAL * saw * done / pushed
    raise _Again(LOST)


def _tilt(hand, across):
    """上下：从最低抬起来、从最高压下来，停在同一处，两段合起来就是 140 度。返回 (每度几像素, 每趟各说多少)。
    across 是左右每度几像素。总是先压到底，所以一开始低头多少都行。要骑着会飞的坐骑：站在地上时上下限不一样。"""
    rate = across                                                # 两个方向多半一样快，先照左右的来
    for _ in range(2):
        yield from hand.slam(RANGE * rate)
        low = yield from hand.turn("上下", -LIFT_DEG, rate)      # 从低头 70 度抬到十几度：看得见地面，也看得见远处
        marks, pushed = [(0., (yield from hand.look(LIFT_DEG)))], 0
        for _ in range(2):
            more = round(STEP_DEG * rate)
            yield from hand.push(0, -more)
            here = yield from hand.look()
            got = turned(marks[-1][1], here, "上下")
            if got is None or abs(got.pitch) < 1:
                raise _Again(POOR)
            if got.pitch > 0:
                raise _GiveUp(BACKWARDS)
            pushed += more
            marks.append((marks[-1][0] + got.pitch, here))
        each = pushed / -marks[-1][0]
        if .78 < NEAR_BY * each / rate < 1.28:
            break
        rate = NEAR_BY * each                                    # 和左右明显不一样快：照看到的再抬一次
    marks = [(at, _without_fixed(seen, here)) for at, seen in marks[:-1]] + marks[-1:]
    spot, rates = 0., []
    while len(rates) < TRIPS:
        yield from hand.slam(-RANGE * rate)
        high, now = yield from _go(hand, "上下", marks, RANGE - LIFT_DEG + spot, rate)
        rates.append((high - low - (now - spot) * each) / RANGE)
        if done := _settled(rates):
            if abs(done / across - 1) > .06 and not .85 < NEAR_BY * each / done < 1.18:         # 和左右不一样快，小步看到的又不是这个数：上下限不是 70 度，比如没骑着
                break
            return done, rates
        rate = sum(rates) / len(rates)
        yield from hand.slam(RANGE * rate)
        low, spot = yield from _go(hand, "上下", marks, -LIFT_DEG - STEP_DEG, rate)
    raise _Again(LOST)


def measure(late=LATE_S, piece=PIECE_DEG):
    """一步一步量。每拿到一个 Step 就照着做，把 (画面或 None, 这一步实际花了几秒) 交回来；比说好的多花 late 秒以上，算电脑卡住了。
    piece：一小下推几度。推得慢的通道（一下要大半秒）改大一点，不然要好几分钟，也更不准。
    做完返回 (Rates, "")，没量成返回 (None, 为什么)。不管成没成，左右都转回出发的方向（差一两度）；上下要自己重新放平。"""
    hand, across, up, why = _Hand(late, piece), None, None, ""
    for _ in range(AGAIN):
        try:
            if across is None:
                across = yield from _round(hand)
            up = yield from _tilt(hand, across[0])
            break
        except _Again as stop:
            why, hand.last = str(stop), None
            if hand.spent > ENOUGH_S:
                break
        except _GiveUp as stop:
            why = str(stop)
            break
    back, small = -hand.away, piece * across[0] if across else BACK_PX
    count = math.ceil(abs(back) / min(PUSH_MAX, max(1, small)))
    for k in range(count):                                       # 转回原来的方向，中间卡住了也要推完
        yield Step(back * (k + 1) // count - back * k // count)
    if up is None:
        return None, why
    (yaw, sides, focal), (pitch, ups) = across, up
    if abs(pitch / yaw - 1) < CLOSE:                             # 游戏里只有一个「镜头灵敏度」，管两个方向。差得不多就是同一个数，合起来出入更小
        far = len(sides) * 360, len(ups) * RANGE
        yaw = pitch = (yaw * far[0] + pitch * far[1]) / sum(far)
    spread = max((max(row) - min(row)) / median(row) for row in (sides, ups))
    each = tuple(tuple(round(float(rate), 2) for rate in row) for row in (sides, ups))
    found = Rates(round(float(yaw), 3), round(float(pitch), 3), round(float(spread), 4), len(sides) + len(ups), round(float(focal), 3), each)
    return (found, "") if sane(found) else (None, LOST)


def follow(push, sleep, grab, clock=time.monotonic, late=LATE_S, piece=PIECE_DEG):
    """替人走完 measure()。push(dx, dy) 推鼠标，sleep(秒) 等，grab() 取一张新画面。"""
    plan = measure(late, piece)
    step = next(plan)
    while True:
        began = clock()
        if step.dx or step.dy:
            push(step.dx, step.dy)
        sleep(step.wait)
        frame = grab() if step.look else None
        try:
            step = plan.send((frame, clock() - began))
        except StopIteration as done:
            return done.value


# ---- 飞着的时候核对 ----

TURN_DEG, TURN_MOST = 45., 120.  # 两段直飞之间差这么多度才比：航迹有几度误差，转得太少看不出来；转得太多分不清转了几圈
TURN_OFF, TURNS = .12, 4         # 连着这么多次都往同一边差出这么多，才算量的数不对了


class TurnWatch:
    """叫镜头转了多少度，人的航迹真的转了多少度。"""

    def __init__(self):
        self.base, self.asked, self.off = None, 0., deque(maxlen=TURNS)

    def sent(self, degrees):
        self.asked += degrees

    def lost(self):
        """传送、游戏自己动过镜头：前后接不上了，从下一段直飞重新算起。"""
        self.base = None

    def feed(self, track):
        """每一拍给一次现在往哪边飞（没飞稳是 None）。对不上了返回 (叫它转几度, 真转了几度)，不然是 None。"""
        if track is None or self.base is not None and abs(self.asked) < TURN_DEG:
            return None
        base, asked, self.base, self.asked = self.base, self.asked, track, 0.
        if base is None or abs(asked) > TURN_MOST:
            return None
        real = asked + (track - base - asked + 180) % 360 - 180
        self.off.append(real / asked - 1)
        if len(self.off) < TURNS or not (min(self.off) > TURN_OFF or max(self.off) < -TURN_OFF):
            return None
        self.off.clear()
        return asked, real


# ---- 存起来 ----

ABOUT = ("镜头灵敏度",)            # 游戏设置里这一项变了，就得重新量。帧数不用：2026-12-22 实机，30 帧量到 12.504，60 帧 12.521


def sane(rates):
    return all(type(v) in (int, float) and SLOWEST <= v <= FASTEST for v in (rates.yaw, rates.pitch))


def _kept(path):
    try:
        rows = json.loads(Path(path).read_text(encoding="utf-8"))
        return rows if isinstance(rows, dict) else {}
    except (OSError, ValueError):
        return {}


def load(who="", about=None, path=STORE):
    """这个号量过的数。没量过、文件坏了、数不像话，都是 None。who 是账号的编号，还不认得号时是空的。
    about 是现在游戏里那几项设置 {「镜头灵敏度」: 5, …}，不知道的不写；有一项和量的时候不一样，就当没量过。"""
    row = _kept(path).get(who)
    try:
        rates = Rates(row["yaw"], row["pitch"], row.get("spread", 0.), row.get("times", 0), row.get("focal"))
        moved = any((about or {}).get(name, then) != then for name, then in (row.get("about") or {}).items())
        return rates if sane(rates) and not moved else None
    except (TypeError, KeyError, AttributeError):
        return None


def save(rates, who="", about=None, path=STORE):
    """存不下只是下次重新量。"""
    if not sane(rates):
        return
    path = Path(path)
    rows = _kept(path) | {who: asdict(rates) | {"about": about or {}, "at": datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M:%S")}}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        pass
