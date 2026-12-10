"""只能飞的坐骑贴地判断（Claude 2026-12-10）。

这类坐骑压到地面后右下提示仍是「提升高度/降低高度」，不会出现「起飞」。实测（右上蝴蝶、右、下三只，
user_data/mounts/descent/ 录像）：按住 Ctrl 下降时，画面两侧背景每 0.4 秒竖直移动约 10–24 像素（全分辨率），
贴地后立即降到 ±0.5 像素以内并保持。中间的坐骑翅膀和右侧按键提示不在取样区内。
只读画面，不做任何键鼠操作。"""
from __future__ import annotations

import cv2
import numpy as np

# 相对画面 (x0, y0, x1, y1)：左中（避开左上任务栏、左下聊天按钮）、右上中（避开右侧队伍头像与按键提示）
REGIONS = ((.02, .42, .26, .86), (.62, .14, .85, .50))
SCALE = .5
GAP = .35       # 与多久之前的帧比较（秒）
STILL_PX = 1.2  # 全分辨率下竖直移动小于此值算「没动」
MOVING_PX = 6.  # 先看到过下降移动才允许判定贴地（避免一开始就在地上或画面卡住时误判）


class DescentStall:
    def __init__(self, need=3, min_elapsed=.8, static_ok=False):
        """static_ok：标定起点专用——坐骑刚叫出来就贴在地面，按 Ctrl 从头到尾都不动，持续 1.5 秒也算贴地。"""
        self.need, self.min_elapsed, self.static_ok = need, min_elapsed, static_ok
        self.history: list[tuple[float, np.ndarray]] = []
        self.still = 0
        self.seen_motion = False
        self.start = None
        self.last_dy = None
        self.trace: list[tuple[float, float | None]] = []

    def _gray(self, frame):
        small = cv2.resize(frame, None, fx=SCALE, fy=SCALE, interpolation=cv2.INTER_AREA)
        return cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32) if small.ndim == 3 else small.astype(np.float32)

    def shift(self, a, b):
        """每个取样区切成 2×3 小块分别做相位相关；只用峰值集中（response≥0.15）的小块，
        有效小块不足 3 个或彼此不一致（离散>3 像素）时返回 None（11:14 实跑：近处摇动的叶子让单块结果乱跳 ±40）。"""
        h, w = a.shape
        values = []
        for x0, y0, x1, y1 in REGIONS:
            X0, X1, Y0, Y1 = int(x0*w), int(x1*w), int(y0*h), int(y1*h)
            for r in range(3):
                for c in range(2):
                    ya, yb = Y0 + (Y1-Y0)*r//3, Y0 + (Y1-Y0)*(r+1)//3
                    xa, xb = X0 + (X1-X0)*c//2, X0 + (X1-X0)*(c+1)//2
                    pa, pb = a[ya:yb, xa:xb], b[ya:yb, xa:xb]
                    if pa.size == 0 or pa.std() < 3:
                        continue
                    window = cv2.createHanningWindow(pa.shape[::-1], cv2.CV_32F)
                    (_, dy), response = cv2.phaseCorrelate(pa, pb, window)
                    if response >= .1:
                        values.append(abs(dy) / SCALE)
        if len(values) < 3:
            return None
        # 近景小块位移大、远景小块接近 0（深度不同），取 75 分位的位移量：下降时总有近景块在动，贴地后全部归零。
        return float(np.percentile(values, 75))

    def update(self, frame, now) -> bool:
        """喂入下降中的新帧；返回 True 表示已判定贴地（背景竖直位移持续接近 0）。"""
        if frame is None:
            return False
        if self.start is None:
            self.start = now
        gray = self._gray(frame)
        old = None
        for t, g in reversed(self.history):
            if now - t >= GAP:
                old = g
                break
        self.history.append((now, gray))
        self.history = [(t, g) for t, g in self.history if now - t <= 2 * GAP + .5]
        if old is None or old.shape != gray.shape:
            return False
        dy = self.shift(old, gray)
        self.last_dy = dy
        self.trace.append((round(now - self.start, 2), None if dy is None else round(dy, 1)))
        if dy is None:
            self.still = 0
            return False
        if abs(dy) >= MOVING_PX:
            self.seen_motion = True
        self.still = self.still + 1 if abs(dy) < STILL_PX else 0
        if self.static_ok and not self.seen_motion and self.still >= self.need + 2 and now - self.start >= 1.5:
            return True
        return (self.seen_motion and self.still >= self.need and now - self.start >= self.min_elapsed)
