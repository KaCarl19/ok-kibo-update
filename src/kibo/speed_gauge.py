"""坐骑速度读数（Claude 2026-12-10）。

骑乘时角色右下方有一个浅绿色叶子图标，右边是坐骑当前速度（实测下降时约 935，悬停/贴地为 0）。
所有坐骑（能跑能飞、只能飞）都显示。按住下降键时速度降到个位数 = 已经停住（贴地或水面）；
按住前进时速度是个位数 = 被挡住。

只数叶子图标右边的数字有几位（个位数 = 基本停住），不做 OCR：快，也不会把 0 认成 3。
只读画面，不做任何键鼠操作。"""
from __future__ import annotations

import cv2
import numpy as np

# 以画面高度为单位、相对画面水平中心的取样框（1920×1080 实测：图标约在 x=1095、数字 1120–1170、y≈795）
BOX_X = (.085, .29)
BOX_Y = (.70, .775)


def _mask(crop):
    b, g, r = (c.astype(np.int16) for c in cv2.split(crop[:, :, :3]))
    return ((g >= 130) & (g - r >= 12) & (g >= b - 35)).astype(np.uint8)


def speed_digits(frame):
    """返回速度读数的位数（0 表示图标在但没有数字）；找不到叶子图标（界面被挡/没骑乘）返回 None。"""
    if frame is None or frame.size == 0:
        return None
    h, w = frame.shape[:2]
    if h < 300:
        return None
    x0, x1 = int(w / 2 + BOX_X[0] * h), int(w / 2 + BOX_X[1] * h)
    y0, y1 = int(BOX_Y[0] * h), int(BOX_Y[1] * h)
    crop = frame[y0:y1, x0:x1]
    if crop.size == 0:
        return None
    n, _, stats, _ = cv2.connectedComponentsWithStats(_mask(crop), connectivity=8)
    blobs = sorted((x, y, bw, bh, area) for x, y, bw, bh, area in stats[1:] if area >= max(4, (.002 * h) ** 2))
    icon = None
    for x, y, bw, bh, area in blobs:
        # 叶子图标：近似正方形，高约 0.02–0.03 屏高，实心较多
        if .015 * h <= bh <= .034 * h and .015 * h <= bw <= .034 * h and area >= .25 * bw * bh:
            icon = (x, y, bw, bh)
            break
    if icon is None:
        return None
    ix, iy, iw, ih = icon
    center = iy + ih / 2
    digits = []
    right = ix + iw
    for x, y, bw, bh, area in blobs:
        if x < ix + iw:
            continue
        if not (.011 * h <= bh <= .026 * h and bw <= .02 * h and abs(y + bh / 2 - center) <= .012 * h):
            continue
        gap = x - right
        if gap > (.04 * h if not digits else .012 * h):
            break  # 数字紧跟图标，中间不会隔太远
        digits.append((x, bw))
        right = x + bw
    return len(digits)


def stopped(frame):
    """速度读数只有一位（< 10）= 基本停住。认不出返回 None。"""
    count = speed_digits(frame)
    if count is None or count == 0:
        return None
    return count == 1


class SpeedStop:
    """按住下降键时的贴地判断：先看到过两位以上的速度（确实在下降），之后连续两次读到个位数且相隔 ≥0.3 秒 = 停住。
    static_ok：标定起点专用——坐骑本来就贴在地面，按住下降键 1.5 秒内速度一直是个位数也算贴地。"""

    def __init__(self, need=2, static_ok=False):
        self.need, self.static_ok = need, static_ok
        self.start = None
        self.seen_motion = False
        self.still = 0
        self.still_since = None
        self.trace: list[tuple[float, int | None]] = []

    def update(self, frame, now) -> bool:
        if self.start is None:
            self.start = now
        count = speed_digits(frame)
        self.trace.append((round(now - self.start, 2), count))
        if not count:  # 认不出（被挡、界面切换）：不改变已有判断
            return False
        if count >= 2:
            self.seen_motion = True
            self.still, self.still_since = 0, None
            return False
        self.still += 1
        if self.still_since is None:
            self.still_since = now
        if self.seen_motion:
            return self.still >= self.need and now - self.still_since >= .3
        return self.static_ok and self.still >= self.need + 2 and now - self.start >= 1.5
