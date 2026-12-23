"""镜头怎么转：推几像素转一度，该推多少，现在低头多少度。只做计算。约定见 docs/spec/calibrate.md。

放平是先把镜头压到底，再往上抬固定的角度。游戏忙的时候会丢掉几下鼠标，2026-12-22 三趟四十多次放平里，
有一次多低了 7 度、一次少低了 4 度，其余都在 1 度以内。
俯角决定边飞边升降时有多少速度用在竖直方向，差 7 度，升降就差 8% 左右。
平飞时画面从一个点往四周散开，那个点就是飞行方向，它在画面里多高就说明镜头低了多少度，误差约半度。
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from statistics import median

RATE = 12.5              # 每度几像素，没量过时用的：主人的号（镜头灵敏度 5，60 帧）2026-12-22 量到 12.49，左右上下一样。
                         # 以前写的左右 13、上下 14.9 是照错的视场量的
LIMIT_DEG = 70.          # 骑着飞的时候，镜头最低俯 70 度、最高仰 70 度（游戏数据）
LEVEL_DEG = 69.2         # 放平时从最低往上抬这么多，所以还低着 0.8 度。实飞一直是这样（以前写成 865 像素），不改
BIAS_DEG = LIMIT_DEG - LEVEL_DEG
HALF_TAN = .586          # 竖直视场的一半，正切值。游戏配置写的是 60 度（0.577）；差 1.5% 量不出来，
                         # 取这个数，跑图低头还是实飞验证过的 104、212 像素。以前写的 0.488 不对：真的低头 8.3 度会算成 7 度
FLY_SHARE = 1.           # 边飞边升降推算高度时用的俯角，是镜头真俯角的这么多倍。以前乘 0.85，是写错视场那时候留下的，
                         # 账本每升降一百米偏高两米多。2026-12-23 专门飞了一趟，折合 0.95 到 1.1 倍，见 docs/spec/exact-terrain-flight.md
KEEP, NEED = 9, 3        # 记住最近几次读数；至少几次说法一致才信
AGREE_DEG = 3.           # 离中位数这么近算一致
OFF_DEG = 3.5            # 量出来和该有的差这么多：放平时丢了鼠标，要重来
LOW, HIGH = -24., 52.    # 不在这个范围的是读错了


def degrees(horizon):
    """画面里飞行方向在多高（0 是顶、1 是底）→ 镜头低头多少度。"""
    return math.degrees(math.atan((.5 - horizon) * 2 * HALF_TAN))


@dataclass(frozen=True)
class View:
    """推几像素镜头转一度。凡是「转多少度」「低多少头」要换成像素的，都从这里拿。"""
    yaw: float = RATE
    pitch: float = RATE
    measured: bool = False       # 是量出来的，不是写死的

    @property
    def level(self):
        """从最低抬到「放平」，几像素。"""
        return round(LEVEL_DEG * self.pitch)

    def look(self, horizon):
        """飞行方向要在画面里多高 → 放平以后再低头几像素。"""
        return round(degrees(horizon) * self.pitch)

    def scaled(self, px):
        """照每度 12.5 像素定下的数，这个号该推多少，转的角度才一样。"""
        return round(px * self.pitch / RATE)


def view_of(rates=None, setting=None):
    """rates 是量到的（camera_rate.Rates）。没量过就照设置里写的，两个方向一样快：游戏里只有一个「镜头灵敏度」。"""
    if rates is not None:
        return View(rates.yaw, rates.pitch, True)
    rate = float(setting or RATE)
    if not 0 < rate <= 1000:
        raise ValueError("转向灵敏度需大于零且不超过 1000 像素/度")
    return View(rate, rate)


class CameraPitch:
    def __init__(self):
        self.seen = deque(maxlen=KEEP)

    def levelled(self):
        """镜头重新摆过：之前量的不算了。"""
        self.seen.clear()

    def feed(self, value):
        if type(value) in (int, float) and LOW <= value <= HIGH:
            self.seen.append(float(value))

    def measured(self):
        """量到的俯角；说法不一致或者次数不够时是 None。"""
        if len(self.seen) < NEED:
            return None
        middle = median(self.seen)
        near = [v for v in self.seen if abs(v - middle) <= AGREE_DEG]
        return median(near) if len(near) >= max(NEED, len(self.seen) / 2) else None

    def now(self, nominal):
        """nominal：放平时设定的低头角度，0 是故意放平。"""
        if not nominal:
            return 0.
        found = self.measured()
        return nominal + BIAS_DEG if found is None else found

    def _gap(self, nominal):
        found = self.measured() if nominal else None
        return None if found is None else abs(found - nominal - BIAS_DEG)

    def off(self, nominal):
        gap = self._gap(nominal)
        return gap is not None and gap > OFF_DEG

    def proven(self, nominal):
        gap = self._gap(nominal)
        return gap is not None and gap <= OFF_DEG
