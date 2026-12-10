"""根据小地图中心金色箭头估计顺时针航向。"""
import math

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
