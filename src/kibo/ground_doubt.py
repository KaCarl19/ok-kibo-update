"""手上的地形数据是上一版的时候，看它和游戏对不对得上。只做计算。约定见 docs/spec/exact-terrain-flight.md「地形数据是上一版的」。"""
from __future__ import annotations

import math

GAP_M, SIGMAS = 8., 3.   # 量到的高度和推算差这么多、又超过自报误差的这么多倍，才算一次
NEAR_M = 4.              # 有一次差不到这么多：推算和地形都是对的，从头数
APART_M = 100.           # 两次要隔开这么远：同一处算错一次，后面几十米都错
CALM_S = 60.             # 前后这么久游戏卡住过的不算：卡一下推算的高度就会偏


class GroundDoubt:
    def __init__(self):
        self.region, self.rows, self.froze_t = None, [], -math.inf     # rows：[(时刻, 差多少, (x, y))]，米

    def feed(self, t, region, gap, error, spot, level):
        """碰到地面、照蛋图标量出来的高度和推算差 gap 米；error 当时自报的误差；level 镜头是看准放平的。"""
        if region != self.region or abs(gap) < NEAR_M:
            self.region, self.rows = region, []
        if level and abs(gap) >= GAP_M and abs(gap) > SIGMAS * error and t - self.froze_t > CALM_S:
            self.rows.append((t, gap, spot))

    def froze(self, t):
        self.froze_t = t
        self.rows = [row for row in self.rows if t - row[0] > CALM_S]

    def wrong(self, t):
        """隔开一百米以上、往同一边差的有两次，后一次过了一分钟游戏也没卡住过：那里的地形改过了。"""
        return any(a[1] * b[1] > 0 and math.dist(a[2], b[2]) >= APART_M and t - b[0] >= CALM_S
                   for k, b in enumerate(self.rows) for a in self.rows[:k])
