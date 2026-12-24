"""同一处一共最多升多少米。只做计算，不读画面、不发按键。

撞上山体时，软件会把推算的高度改低，再照低的升；换个航点次数又清零，所以在一处可以一直升到高度上限（用户反馈 2026-12-24）。
这里只算真按了多久、坐骑多快，不看账本：每撞一次账本就低一回，看账本等于没有上限。约定见 docs/spec/exact-terrain-flight.md。
"""
from __future__ import annotations

import math

MOST_M = 60.             # 一处最多升这么多。模拟里顶住的 122 处，真要的最多 34 米；真记录 25 处里 21 处在 52 米以内
BLIND_MOST_M = 80.       # 没有真实地形、不知道前面多高的，多给一点：沿录制的路线算，新芽会顶住的点里 7.2% 要升 60 米以上
APART_M = 30.            # 离开头的地方这么远，算另一处
SPARE_M = 25.            # 前面真有更高的崖：真要的再加这么多
LEAST_M = 3.             # 剩得比这还少就算用完了


class ClimbBudget:
    def __init__(self):
        self.clear()

    def clear(self):
        """传送落地、已经离开那一处：忘掉。"""
        self._from, self._scale = None, 1.       # 在哪里开的头（底图像素）、一个像素几米
        self._risen, self._most = 0., math.inf
        self.rounded = self.told = False         # 这一处已经退开绕过一次了；已经在日志里说过不再升了

    def begin(self, xy, scale, need_m=None):
        """顶住了、丢着定位要盲升、看见前面有崖要升，升以前叫。同一处再叫不重新开头。
        need_m：前面真要升这么多才过得去，要在账本被改低以前算；没有真实地形、说不出来的是 None。"""
        if self.left(xy) < math.inf:
            return
        self._from, self._scale = tuple(xy), scale
        self._most = BLIND_MOST_M if need_m is None else max(MOST_M, need_m + SPARE_M)

    def measured(self, xy, need_m):
        """开头以后真量出了高度（照蛋图标、碰到地面），才知道还差 need_m 米：开头时推算偏高的，那时算出来的就少了，照现在的补够。已经升的不清零。"""
        if self.left(xy) < math.inf:
            self._most = max(self._most, self._risen + need_m + SPARE_M)

    def add(self, hold):
        """升降键每次松开叫，收 flight_rates.Hold。没起作用的、顶到东西以后还按着的那一截不算。"""
        if self._from is not None and not hold.idle:
            self._risen += hold.metres if hold.went is None else hold.went

    def left(self, xy):
        """现在在这里，还能升几米。没开过头是无穷大；离开了也是，并且忘掉那一处：
        只在下一次顶住时才看离没离开的话，撞过一次以后几百米里正常爬的山全算进来了。"""
        if self._from is not None and math.dist(self._from, xy) * self._scale >= APART_M:
            self.clear()
        return math.inf if self._from is None else self._most - self._risen
