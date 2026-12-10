"""内置地图的奇波画面标记。模板、遮罩及距离字形在统一的 1080p 坐标系中处理。"""
from collections import Counter
from math import gcd
import re

import cv2
import numpy as np
from apmap.bsm import kibo_screen

REFERENCE_H = 1080


def _distance_strip(frame, cx, cy):
    """只重建数字附近的小块。裁切边缘对齐源像素网格，避免字条因四舍五入平移半个像素。"""
    h, w = frame.shape[:2]
    scale = h / REFERENCE_H
    width = round(w / scale)
    step = REFERENCE_H // gcd(REFERENCE_H, h)
    l, r, t, b = cx-37, cx+38, cy+16, cy+54
    left = max(0, (l-12)//step*step)
    right = min(width, (r+12+step-1)//step*step)
    top = max(0, (t-12)//step*step)
    bottom = min(REFERENCE_H, (b+12+step-1)//step*step)
    if top >= bottom or left >= right or t >= REFERENCE_H:
        return None
    raw = frame[round(top*scale):round(bottom*scale), round(left*scale):round(right*scale)]
    if not raw.size:
        return None
    restored = cv2.resize(raw, (right-left, bottom-top), interpolation=cv2.INTER_LANCZOS4)
    def crop(image):
        strip = image[max(0,t-top):b-top, max(0,l-left):r-left]
        return cv2.copyMakeBorder(strip, 0, max(0,b-REFERENCE_H), max(0,-l), max(0,r-width),
                                  cv2.BORDER_CONSTANT)
    original = crop(restored)
    if scale < 1:
        # 另留一条直接从原有像素裁切的读数，复核临界图标，避免补偿过程凭空连起笔画。
        nl, nr, nt, nb = (round(v*scale) for v in (l, r, t, b))
        native = frame[max(0,nt):nb, max(0,nl):nr]
        if not native.size:
            return None
        native = cv2.copyMakeBorder(native, 0, max(0,nb-h), max(0,-nl), max(0,nr-w), cv2.BORDER_CONSTANT)
        native = cv2.resize(native, (75, 38))
        # 小字放大会变糊。把重建图投回源网格，两轮补偿已知采样误差；不改变字形分类阈值。
        references = [original]
        for iteration in range(2):
            predicted = cv2.resize(restored, raw.shape[1::-1], interpolation=cv2.INTER_AREA)
            residual = np.subtract(raw, predicted, dtype=np.int16)
            correction = cv2.resize(residual, restored.shape[1::-1], interpolation=cv2.INTER_CUBIC)
            restored = np.clip(restored.astype(np.int16) + correction, 0, 255).astype(np.uint8)
            if iteration == 0:
                references.append(crop(restored))
        return crop(restored), [*references, native]
    return original, ()


def _distance(strip, references, score, recognize):
    value = kibo_screen.read_digits(strip)
    if references:
        # 图标本身仅擦过匹配门槛时，单次重建读数容易误报，
        # 需要原字条与补偿后的字条一致，或有另一种笔画对比度读出相同结果。
        weak = score < .55
        if value is not None and not weak:
            return value
        raw = kibo_screen.read_digits(references[0])
        native = kibo_screen.read_digits(references[-1]) if len(references) > 1 else raw
        if value is not None and value in (raw, native):
            return value
        blur = cv2.GaussianBlur(strip, (0, 0), .85)
        votes = Counter()
        corroborated = {raw, native}
        if score >= .51:  # 离原图标的 .50 匹配门槛仅有百分之一时，只信原字条的佐证。
            corroborated.add(value)
            corroborated.update(kibo_screen.read_digits(other) for other in references[1:-1])
        if not weak:
            # 高分图标也不能只靠锐化后才出现的数字：在未补偿的字条上做一次轻度锐化复核。
            base = references[0]
            corroborated.add(kibo_screen.read_digits(cv2.addWeighted(
                base, 1.5, cv2.GaussianBlur(base, (0, 0), .85), -.5, 0)))
        for strength in (.25, .5, 1.):
            v = kibo_screen.read_digits(cv2.addWeighted(strip, 1+strength, blur, -strength, 0))
            if v is not None:
                votes[v] += 1
                if v in corroborated and (weak or votes[v] >= 2):
                    return v
        value = None
    if value is None and recognize:
        match = re.fullmatch(r"\s*(\d{1,3})\s*[mM米]\s*", recognize(strip))
        value = int(match[1]) if match else None
    return value if value is not None and 0 < value <= 100 else None


def locate(frame, template, recognize=None, minimap_circle=None):
    """返回（横向比例、米数）和原图上的标记矩形；1080p 直接复用旧判定。"""
    if frame is None or frame.ndim != 3 or frame.shape[2] < 3 or not frame.size:
        return None, None
    h, w = frame.shape[:2]
    if h == REFERENCE_H:
        return kibo_screen.marker(frame, template, recognize, minimap_circle), None
    frame = frame[:, :, :3]
    scale = h / REFERENCE_H
    width = round(w / scale)
    if width < 40:
        return None, None
    normalized = cv2.resize(frame, (width, REFERENCE_H), interpolation=cv2.INTER_LANCZOS4)
    small = cv2.resize(normalized, (round(width/2), 540), interpolation=cv2.INTER_AREA)
    if minimap_circle is None:
        small[:125, :140] = 0
    else:
        mx, my, mr = minimap_circle[:3]
        cv2.circle(small, (round(mx/(2*scale)), round(my/(2*scale))),
                   round(mr/(2*scale))+10, (0,0,0), -1)
    scores = cv2.matchTemplate(small, cv2.resize(template[:, :, :3], (20,20)), cv2.TM_CCOEFF_NORMED)
    for _ in range(3):
        _, score, _, (x,y) = cv2.minMaxLoc(scores)
        if score < .50:
            break
        scores[max(0,y-12):y+13, max(0,x-12):x+13] = -1
        cx, cy = 2*(x+10), 2*(y+10)
        if min(cx, width-cx) < .012*width or min(cy, REFERENCE_H-cy) < .012*REFERENCE_H:
            continue
        strips = _distance_strip(frame, cx, cy)
        if strips is not None and (value := _distance(*strips, score, recognize)) is not None:
            return (cx/width, value), tuple(2*scale*v for v in (x,y,x+20,y+20))
    return None, None


def marker(frame, template, recognize=None, minimap_circle=None):
    return locate(frame, template, recognize, minimap_circle)[0]


class WorkerScreen:
    """仅替换内置 worker 的画面标记入口，不修改独立地图或 bsm 全局函数。"""
    marker = staticmethod(marker)

    def __init__(self, original):
        self.original = original

    def __getattr__(self, name):
        return getattr(self.original, name)
