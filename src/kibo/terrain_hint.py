"""从地图配色估计相对地势。零表示证据不足。"""
from functools import lru_cache
from math import ceil, dist, isfinite

import cv2
import numpy as np

from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo.obstacles import compact_roofs, raster
from src.kibo.terrain import STEP

WINDOW_M = 120
ZONE_LIMIT = .20
MIN_SUPPORT = .45
MAX_UNKNOWN_CELLS = 32
GREEN_H = (40, 80)
GREEN_S = 60
DARK_V, LIGHT_V = 115, 130
GREY_S, GREY_MIN, GREY_MAX = 55, 80, 200
WHITE_S, WHITE_V = 60, 205
YELLOW_H = (15, 39)
# 灰台阶需有周围植被佐证，水域只提供弱低地证据。
GREY_WEIGHT, WATER_WEIGHT = .85, .28


def _score(image, valid, cell_m):
    smooth = cv2.medianBlur(image, 5)
    h, s, v = cv2.split(cv2.cvtColor(smooth, cv2.COLOR_BGR2HSV))
    b, g, r = cv2.split(smooth.astype(np.int16))
    water = (b > r+20) & (g > r+12) & (10*b > 8*g)
    grey = (s < GREY_S) & (v >= GREY_MIN) & (v <= GREY_MAX) & ~water
    buildings = compact_roofs(grey & valid, cell_m).astype(bool)
    usable = valid & ~buildings & ~((v >= WHITE_V) & (s <= WHITE_S))
    k = 2 * round(WINDOW_M / (2 * cell_m)) + 1

    def fraction(mask):
        return cv2.blur(mask.astype(np.float32), (k, k), borderType=cv2.BORDER_CONSTANT)

    support = fraction(usable)

    def density(mask):
        return fraction(mask & usable) / np.maximum(support, .001)

    green = (h >= GREEN_H[0]) & (h <= GREEN_H[1]) & (s >= GREEN_S) & ~water
    light = density(green & (v >= LIGHT_V))
    dark = density(green & (v < DARK_V))
    wet = density(water)
    yellow = (h >= YELLOW_H[0]) & (h <= YELLOW_H[1]) & (s >= GREY_S)
    # 黄色田块继承邻域信号。大片纯灰城区自身不能提供山体证据。
    terraces = density(grey) * np.clip(4 * (light + density(yellow)), 0, 1)
    context = light + GREY_WEIGHT * terraces - dark - WATER_WEIGHT * wet
    score = np.clip(context * (1 + density(yellow)), -1, 1)
    score[~usable | (support < MIN_SUPPORT)] = 0
    return score


@lru_cache(maxsize=3)
def highland_score(region):
    if region not in METERS_PER_PIXEL:
        raise ValueError("未知地图区域")
    image, valid = raster(region)
    result = _score(image, valid, STEP * METERS_PER_PIXEL[region])
    result.setflags(write=False)
    return result


def zone(region, x, y):
    if region not in METERS_PER_PIXEL or not all(isfinite(v) for v in (x, y)):
        return "unknown"
    score = highland_score(region)
    j, i = int(x // STEP), int(y // STEP)
    if not (0 <= i < score.shape[0] and 0 <= j < score.shape[1]):
        return "unknown"
    value = score[i, j]
    if value >= ZONE_LIMIT:
        return "mountain"
    if value <= -ZONE_LIMIT:
        return "plains"
    return "unknown"


def transition(region, a, b):
    start, end = zone(region, *a), zone(region, *b)
    if "unknown" in (start, end) or start == end:
        return None
    steps = ceil(dist(a, b) / STEP)
    gap = 0
    previous = start
    for i in range(1, steps + 1):
        pos = tuple(u + (v-u)*i/steps for u, v in zip(a, b))
        current = zone(region, *pos)
        if current == "unknown":
            gap += 1
            if gap > MAX_UNKNOWN_CELLS:
                return None
        else:
            if previous == end and current == start:
                return None
            previous, gap = current, 0
    return "descend" if end == "plains" else "climb"
