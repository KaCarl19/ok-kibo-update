"""根据小地图中心金色箭头估计顺时针航向，根据箭头外面那块浅色扇形估计镜头朝哪边。"""
import math
from functools import lru_cache

import cv2
import numpy as np

from .locator import CENTER, normalized


def estimate_heading(frame):
    frame = normalized(frame)
    x, y = CENTER
    crop = frame[y-14:y+15, x-14:x+15]
    if crop.shape[:2] != (29, 29):
        return None
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    gold = cv2.inRange(hsv, (12, 100, 185), (42, 255, 255))
    _, labels, stats, centroids = cv2.connectedComponentsWithStats(gold)
    near = [i for i in np.unique(labels[11:18, 11:18])
            if i and 24 <= stats[i, cv2.CC_STAT_AREA] <= 260]
    if not near:
        return None
    component = min(near, key=lambda i: math.dist(centroids[i], (14, 14)))
    rows, columns = np.where(labels == component)
    points = np.column_stack((columns, rows)).astype(np.float32)
    centered = points-points.mean(axis=0)
    values, vectors = np.linalg.eigh(centered.T @ centered)
    if values[1] < 1.22*values[0]:
        return None
    axis = vectors[:, 1]
    projections = centered @ axis
    if abs(projections.max()+projections.min()) < .35:
        return None
    if projections.max() < -projections.min():
        axis = -axis
    return math.degrees(math.atan2(float(axis[0]), -float(axis[1]))) % 360


# 镜头对着的那一面，小地图上盖着一块由里到外变淡的白色扇形，一共 99 度宽（2026-12-28 一圈实机录像 2100 张里量的）。
# 盖一层半透明的白，255 减亮度就按同一个比例变小：取对数以后只是减去一个数，和底下画着什么没关系。
# 扇边从圆心直着往外，每一圈该差多少是固定的；底图上的边差得多一截、少一截，都不算。
VIEW_HALF = 99              # 半边宽，半度一格
VIEW_RINGS = np.arange(12., 100., 4.)       # 离圆心多远的这几圈（归一以后的像素）
VIEW_FADE = np.interp(VIEW_RINGS, (12, 16, 20, 28, 36, 40, 48, 56, 60, 64, 70, 76, 82, 90, 96, 104),
                      (.10, .13, .15, .175, .18, .168, .147, .13, .105, .09, .075, .058, .045, .025, .02, 0.))[:, None]
VIEW_CLIP = .12             # 差得比这还多的不再多算
VIEW_SURE, VIEW_LEAST = .1, .15             # 最像的比第二像的至少高这么多、自己也至少像到这个份上才说（真画面一半在 0.44 以上；没有扇形的底图很少到 0.15）


@lru_cache(maxsize=1)
def _view_grid():
    turns = np.deg2rad(np.arange(720) / 2.)
    return (np.float32(CENTER[0] + VIEW_RINGS[:, None] * np.sin(turns)), np.float32(CENTER[1] - VIEW_RINGS[:, None] * np.cos(turns)),
            (np.arange(720)[None] - np.arange(720)[:, None] + 360) % 720 - 360)


def estimate_view(frame):
    """镜头朝哪边（度，北是 0，往右数），看不出来是 None。人脸朝哪边是箭头（estimate_heading），站着、往后退、刚转完镜头的时候两样不一样。"""
    xs, ys, apart = _view_grid()
    light = np.log(np.clip(262. - cv2.GaussianBlur(normalized(frame)[:, :, :3], (3, 3), 0).astype(np.float32), 4., None))
    rays = cv2.remap(light, xs, ys, cv2.INTER_LINEAR)
    step = np.median(np.roll(rays, 6, 1) - np.roll(rays, -6, 1), axis=2)       # 这条射线左边三度减右边三度：进扇形是正的，出扇形是负的
    cost = lambda gap: np.minimum(np.abs(gap), VIEW_CLIP)
    into, out = (cost(step) - cost(step - VIEW_FADE)).sum(0), (cost(step) - cost(step + VIEW_FADE)).sum(0)
    score = (np.roll(into, VIEW_HALF) + np.roll(out, -VIEW_HALF)) / (2 * VIEW_FADE.sum())
    best = int(score.argmax())
    rest = float(score[np.abs(apart[best]) >= 30].max())
    return best / 2. if score[best] >= VIEW_LEAST and score[best] - rest >= VIEW_SURE else None
