"""小地图边上只看得出方向的特殊奇波，到底在哪：拿方向去对官方刷新点。只算数，不看画面，不产生任何键鼠输入。约定见 docs/spec/scan-range.md。

远处的图标停在刷新点正中（奇波到了几十米内才加载出来、才走动），所以方向线正好从它住的刷新点上过。
方向：0 是正北，顺时针，弧度。位置是底图像素。
"""
from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np

from src.kibo.snap import ICON_PX, SURE, table_for

RIM_PX = 160.           # 夹在边上的图标离人几个底图像素（四十多米）。认图标的模板没裁在正中，这么近差几个像素，方向就偏三度上下
STILL_DEG, ROAM_DEG, ROAM = .6, 4., .1  # 方向差几度：停着的；走动了、认错了的，占一成。2026-12-29 量的 326 条，停着的一多半只差 0.5 度以内
NEAR_M, OVER_M = 38., 5.                # 再近图标就不夹在边上了；范围的边放宽这么多：人自己的位置也有误差
METRE_M, HIGH_M = 3., 60.               # 浮标上的米数差几米；它比人高、低最多这么多，没有高度时拿来估平面上有多远
NOWHERE = 1e-6          # 定位偶尔错一次，不能一票就把真的那处否掉
CLOSE_M = 12.           # 准到这么近，就算知道在哪；它走动也差不多在这么大一圈里
STIR_M = 75.            # 这么近奇波才加载出来、才走动


def true_way(way):
    """小地图边上量出来的方向，扣掉认图标的固定偏差。"""
    return math.atan2(math.sin(way) * RIM_PX - ICON_PX[0], math.cos(way) * RIM_PX + ICON_PX[1])


def _turn(a, b):
    """两个方向差几度，不分左右。"""
    return np.degrees(np.abs(np.remainder(a - b + math.pi, 2 * math.pi) - math.pi))


@dataclass(frozen=True)
class Guess:
    """可能是哪几处，最像的在前。spots 每处 (刷新点编号, x, y)，odds 是各占几成，合起来是 1。spread 是照这几成算，离最像的那处平均差几米。"""
    spots: tuple = ()
    odds: tuple = ()
    spread: float = math.inf

    @property
    def best(self):
        return self.spots[0] if self.spots else None

    @property
    def sure(self):
        return bool(self.odds) and self.odds[0] >= SURE

    @property
    def radius(self):
        """差多少米：说得准的 12 米以内，说不准的照实写。"""
        return CLOSE_M if self.sure else max(CLOSE_M, self.spread)


def _bell(off):
    """方向差这么多度，有多说得通。"""
    bell = lambda wide: np.exp(-(off / wide) ** 2 / 2) / wide
    return (1. - ROAM) * bell(STILL_DEG) + ROAM * bell(ROAM_DEG)


def _reads(far, metres):
    """平面上隔这么远，浮标写着这个米数，有多说得通。米数是斜着量的：平面上不会比它远，也近不了太多。"""
    if metres is None:
        return 1.
    least = math.sqrt(max(0., metres ** 2 - HIGH_M ** 2))
    return np.exp(-(np.maximum(np.maximum(least - far, far - metres), 0.) / METRE_M) ** 2 / 2)


def fits(table, look, reach, metres=None):
    """在 look（x, y, 扣过偏差的方向）看过去，每个刷新点有多说得通，取对数。metres：画面上浮标写着的米数。"""
    x, y, way = look
    east, south = table.x - x, table.y - y
    far, off = np.hypot(east, south) * table.scale, _turn(np.arctan2(east, -south), way)
    likely = np.where((far >= NEAR_M) & (far <= reach + OVER_M), _bell(off) * _reads(far, metres), 0.)
    return np.log(likely + NOWHERE)


def takes(look, spot, scale, reach):
    """小地图上量出来的这一眼 (x, y, 方向[, 米数])，说的是不是 spot 那里的一只（底图像素，扣过偏差）：0 是绝不会，正对着大约 1.5。"""
    x, y, way, *metres = look
    east, south = spot[0] - x, spot[1] - y
    far = math.hypot(east, south) * scale
    if not NEAR_M - CLOSE_M <= far <= reach + OVER_M + CLOSE_M:
        return 0.
    off = float(_turn(math.atan2(east, -south), true_way(way)))
    off = max(0., off - math.degrees(math.atan2(CLOSE_M, far)) * (far < STIR_M))      # 近的时候它走动几步，方向就差很多
    return float(_bell(off) * _reads(far, metres[0] if metres else None))


def points_at(looks, spot, scale, reach):
    """这几眼有几成是指着 spot 的（底图像素，扣过偏差）。近处看准了一只以后，拿来看以前那条只有方向的是不是它。"""
    good = 0
    for x, y, way, *_ in looks:
        far = math.hypot(spot[0] - x, spot[1] - y) * scale
        wide = max(ROAM_DEG, math.degrees(math.atan2(CLOSE_M, max(far, 1.))))           # 近的时候它走几步，方向就差很多
        good += far <= reach + OVER_M and _turn(math.atan2(spot[0] - x, y - spot[1]), true_way(way)) <= wide
    return good / len(looks) if looks else 0.


def guess(region, looks, reach, table=None, most=8):
    """几眼合起来，它可能在哪几个刷新点。looks 每眼 (x, y, 方向) 或者 (x, y, 方向, 米数)，方向是小地图上量出来的原样。
    没有刷新点资料、哪一处都说不通的，是空的。"""
    table = table_for(region) if table is None else table
    looks = list(looks)
    if table is None or not looks:
        return Guess()
    each_look = np.array([fits(table, (x, y, true_way(way)), reach, more[0] if more else None) for x, y, way, *more in looks])
    score = table.chance + each_look.sum(0)
    if 2 * (each_look[:, score.argmax()] > math.log(NOWHERE) / 2).sum() < len(looks):         # 最像的那处，多半的眼里都不在那个方向上：不是登记过的刷新点
        return Guess()
    odds = np.exp(score - score.max())
    odds /= odds.sum()
    ids, each = np.unique(table.ids, return_inverse=True)
    whole = np.bincount(each, odds)             # 每天换地方的奇波有几行，编号相同
    order = np.argsort(-whole)[:most]
    rows = [int(np.flatnonzero(each == k)[odds[each == k].argmax()]) for k in order.tolist()]
    spots = tuple((int(table.ids[row]), float(table.x[row]), float(table.y[row])) for row in rows)
    away = np.hypot(table.x - spots[0][1], table.y - spots[0][2]) * table.scale
    return Guess(spots, tuple(float(whole[k]) for k in order.tolist()), float((odds * away).sum()))
