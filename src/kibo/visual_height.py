"""水平前飞时从地面光流拟合地平线和俯角，再计算相机高度。"""
from dataclasses import dataclass

import cv2
import numpy as np


@dataclass(frozen=True)
class Reading:
    meters: float
    confidence: float
    horizon: float | None = None


def estimate(first, second, distance, *, hfov=90., crop_fraction=2/3):
    """distance 为两帧间的水平前进米数。调用方负责飞行模式和姿态筛选。"""
    h, w = first.shape
    if second.shape != first.shape or not np.isfinite(distance) or distance <= 0:
        return None
    f = w / (2 * crop_fraction * np.tan(np.deg2rad(hfov / 2)))
    mask = np.zeros_like(first)
    for left, right in ((.14, .42), (.58, .84)):
        mask[int(.64*h):int(.87*h), int(left*w):int(right*w)] = 255
    points = cv2.goodFeaturesToTrack(first, 160, .015, 3, mask=mask)
    if points is None or len(points) < 8:
        return None
    opts = dict(winSize=(11, 11), maxLevel=2)
    nxt, ok, _ = cv2.calcOpticalFlowPyrLK(first, second, points, None, **opts)
    back, valid, _ = cv2.calcOpticalFlowPyrLK(second, first, nxt, None, **opts)
    p, q = points[:, 0], nxt[:, 0]
    # 水平航向约在画面中线，光流直线与中线的交点给出地平线。
    delta = q-p
    cx = (w-1)/2
    stable = (ok.ravel().astype(bool) & valid.ravel().astype(bool)
              & (np.linalg.norm(back[:,0]-p,axis=1)<.65))
    moving = stable & (abs(delta[:,0])>.35) & ((p[:,0]-cx)*delta[:,0]>0)
    if moving.sum()<8:
        return None
    rows = p[moving,1] - (p[moving,0]-cx)*delta[moving,1]/delta[moving,0]
    cy = np.median(rows)
    if not -.15*h < cy < .65*h:
        return None
    center = np.array([cx,cy])
    cos_pitch_sq = 1/(1+(((h-1)/2-cy)/f)**2)
    radial = p-center
    unit = radial / np.linalg.norm(radial, axis=1)[:, None]
    outward = (delta*unit).sum(axis=1)
    cross = abs(delta[:, 1]*unit[:, 0]-delta[:, 0]*unit[:, 1])
    good = (moving
            & (outward > .45) & (cross < .45+.15*outward)
            & (q[:, 0]>=0) & (q[:, 0]<w) & (q[:, 1]<h))
    # 沿水平地面前进时，光轴深度变化和地面法向投影各贡献一个 cos(俯角)。
    heights = distance * cos_pitch_sq * radial[:, 1]/f * (1+np.linalg.norm(radial, axis=1)/np.maximum(outward, .01))
    if good.sum() < 8:
        return None
    median = np.median(heights[good])
    good &= abs(heights-median) < .25*median
    if min((good & (radial[:, 0]<0)).sum(), (good & (radial[:, 0]>0)).sum()) < 3:
        return None
    confidence = good.sum()/moving.sum()
    if confidence < .45 or good.sum() < 8:
        return None
    return Reading(float(np.median(heights[good])), float(confidence), float(cy/h))
