"""小地图云雾和世界画面运动的像素观测。"""
import cv2
import numpy as np

MOTION_THRESHOLD = 2.5


THUMB_W, THUMB_H = 64, 36
# 只看「世界背景」：去掉顶部 HUD/小地图、右下按键提示、以及画面中下部的坐骑/角色
# （翅膀扇动会让中间一直在动，不能拿来判断是否在前进）。Claude 2026-12-08
# 实测（run 055522）大翅膀坐骑的翅膀横跨整个画面中下部，只排除中间不够：
# 只看画面上部一条带（y 12%–36%，x 25%–85%），避开小地图/任务文字/队伍头像/坐骑翅膀。
_WORLD = np.s_[int(.12*THUMB_H):int(.36*THUMB_H), int(.25*THUMB_W):int(.85*THUMB_W)]


def thumbnail(frame):
    if frame is None or not frame.size:
        return None
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    return cv2.resize(gray, (THUMB_W, THUMB_H), interpolation=cv2.INTER_AREA)


def moving(frames):
    """背景在变 = 人其实在动。坐标不变但背景在动 → 定位冻结；背景也不动 → 真卡住。"""
    frames = [f for f in frames if f is not None]
    # 多数背景块必须同时变化；单条翅膀、局部特效不代表镜头在移动。
    for a,b in zip(frames,frames[1:]):
        diff = cv2.absdiff(a,b)
        columns = np.array_split(diff[_WORLD], 5, axis=1)
        if np.median([part.mean() for part in columns]) > MOTION_THRESHOLD:
            return True
    return False


class CloudWatch:
    def __init__(self):
        self.baseline = None

    def observe(self, roi, located):
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        h, w = roi.shape[:2]
        yy, xx = np.ogrid[:h, :w]
        mask = ((xx-w/2)**2 + (yy-h/2)**2) <= (.45*min(w,h))**2
        white = float(((hsv[:,:,1] < 45) & (hsv[:,:,2] > 210))[mask].mean())
        edges = cv2.Laplacian(hsv[:,:,2], cv2.CV_32F)
        sharp = float(edges[mask].var())
        drop = 1 - sharp / max(1., self.baseline) if self.baseline else 0.
        # 雪地小地图也是白的，但纹理还在、定位也正常：定位正常时必须「泛白 + 变糊」同时成立才算前兆，
        # 且最多只到前兆（边飞边短按 Ctrl）；只有定位已丢时才算严重（松 W 原地降）。Claude 2026-12-08
        if not located:
            severity = 2 if white > .18 or drop > .35 else 0
        else:
            severity = int(white > .18 and drop > .35)
        if not severity and located:
            self.baseline = sharp if self.baseline is None else .95*self.baseline + .05*sharp
        return severity, white, drop
