"""骑乘直行时的画面运动分析。只接收像素、时间及定位。"""
import math

import cv2
import numpy as np


def thumbnail(frame):
    h, w = frame.shape[:2]
    crop = frame[h//6:5*h//6, w//6:5*w//6]
    small = cv2.resize(crop, (160, 90), interpolation=cv2.INTER_AREA)
    if small.ndim == 2:
        return small
    hue, sat, value = cv2.split(cv2.cvtColor(small, cv2.COLOR_BGR2HSV))
    # 中下部身体固定占位；两翼在阴影里常呈暗蓝紫，阳光下呈橙红色。
    warm = ((hue < 22) | (hue > 163)) & (sat > 35)
    shadow = (hue >= 99) & (value < 148) & (sat > 22)
    upper = np.s_[:45, :]
    orange = (hue < 20) & (sat > 60)
    violet = (hue >= 120) & (sat > 35) & (value < 150)
    mixed_wings = orange[upper].mean() > .10 and violet[upper].mean() > .07
    masked_colors = warm | shadow if mixed_wings else (hue < 12) & (sat > 110)
    mask = cv2.dilate(masked_colors.astype(np.uint8), np.ones((3, 3), np.uint8))
    mask[50:] = 1
    mask[42:50, 48:112] = 1
    return np.ma.array(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), mask=mask)


class WallSense:
    def __init__(self):
        self.reset()

    def reset(self):
        self.previous = None
        self.quiet = 0.

    def update(self, gray, now, x, y, scale, heading):
        """有纹理的前景几乎停止、侧面仍在动，且定位前进速度很低。"""
        visible = ~np.ma.getmaskarray(gray)
        gray = np.asarray(gray)
        if visible.mean() < .25:
            self.reset()
            return "看不清"
        old = self.previous
        self.previous = (gray, now, x, y, heading, visible)
        if old is None:
            return False
        before, then, ox, oy, direction, previous_visible = old
        dt = now - then
        if (not .08 <= dt <= 2.5 or heading is None or direction is None
                or abs((heading-direction+180) % 360-180) > 8):
            self.quiet = 0.
            return False
        speed = math.hypot(x-ox, y-oy)*scale/dt
        # 上半部中央避开角色，左右两侧用来排除重复帧、菜单和静止镜头。
        diff = cv2.absdiff(gray, before)
        center = gray[8:47, 42:118]
        valid = visible & previous_visible
        middle = valid[8:47, 42:118]
        sides = valid.copy()
        sides[:, 34:-34] = False
        if middle.sum() < 100 or sides.sum() < 100:
            self.quiet = 0.
            return False
        motion = diff[8:47, 42:118][middle].mean()
        peripheral = diff[sides].mean()
        textured = 20 < center[middle].mean() < 230 and center[middle].std() >= 9
        good = False
        if speed <= 1.8 and textured and .15 <= motion <= 18 and peripheral >= max(2., 1.4*motion):
            # 允许岩壁受光、坐骑动画改变灰度；前景纹理仍须与上帧对齐。
            similarity = cv2.matchTemplate(center[middle], before[8:47, 42:118][middle], cv2.TM_CCOEFF_NORMED)
            good = similarity.item() >= .70
        self.quiet = self.quiet + dt if good else 0.
        if self.quiet >= .65:
            return True
        if not textured or not 1.8 < speed < 30 or motion < 4:
            return False
        # 同一前景平面逼近时，左右纹理应同时向外分离。
        shifts = []
        for x0 in (38, 101):
            patch = before[23:41, x0:x0+21]
            if not previous_visible[23:41, x0:x0+21].all() or patch.std() < 10:
                return False
            scores = cv2.matchTemplate(gray[16:48, x0-12:x0+33], patch, cv2.TM_CCOEFF_NORMED)
            _, quality, _, (dx, dy) = cv2.minMaxLoc(scores)
            if not visible[16+dy:34+dy, x0-12+dx:x0+9+dx].all():
                return False
            if quality < .88 or abs(dy-7) > 4:
                return False
            shifts.append(dx-12)
        left, right = shifts
        return left <= -2 and right >= 2 and abs(left+right) <= 3 and (right-left)/63/dt >= .25
