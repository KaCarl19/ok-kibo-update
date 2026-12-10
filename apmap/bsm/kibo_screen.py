"""从内存中的游戏画面读取特殊奇波图标和米数。"""
from functools import cache
import math
import re

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .render import METERS_PER_PIXEL


@cache
def digits():
    bank = []
    for font_name in ("arial.ttf", "segoeui.ttf"):
        try:
            font = ImageFont.truetype(font_name, 20)
        except OSError:
            font = ImageFont.load_default(size=20)
        for digit in "0123456789":
            glyph = Image.new("L", (32, 32))
            ImageDraw.Draw(glyph).text((2, 0), digit, font=font, fill=255)
            bitmap = np.asarray(glyph) > 90
            ys, xs = np.where(bitmap)
            patch = bitmap[ys.min():ys.max()+1, xs.min():xs.max()+1]
            bank.append((digit, cv2.resize(patch.astype("float32"), (12, 18))))
    return bank


def read_digits(strip):
    """小号白色数字，右下还须有 m 的笔画。"""
    light = strip.min(axis=2)
    background = cv2.morphologyEx(light, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))
    mask = ((light >= np.maximum(110, background.astype(int) + 30)) &
            (light >= cv2.dilate(light, np.ones((3, 3), np.uint8)).astype(int)-65)).astype("uint8")
    masks = [mask, (light > max(175, np.percentile(light, 50)+30)).astype("uint8")]
    for candidate in masks:
        value = _decode_mask(candidate)
        if value is not None and 0 < value <= 100:
            return value
    return None


def _decode_mask(mask):
    stats = cv2.connectedComponentsWithStats(mask)[2][1:]
    parts = sorted((x,y,w,h) for x,y,w,h,area in stats
                   if 2 <= w <= 12 and 11 <= h <= 16 and area >= 23)
    if not 1 <= len(parts) <= 3 or not digits():
        return None
    result = ""
    for i,(x,y,w,h) in enumerate(parts):
        if i and (abs(y-parts[i-1][1]) > 2 or not 0 <= x-(parts[i-1][0] + parts[i-1][2]) <= 6):
            return None
        if h / w >= 2.8:
            result += "1"
            continue
        patch = cv2.resize(mask[y:y+h,x:x+w].astype("float32"), (12,18))
        errors = [(np.mean((patch-model)**2), digit) for digit, model in digits()]
        error, digit = min(errors)
        if error > .33:
            return None
        result += digit
    suffix = mask[y+h-8:y+h+1,x+w+1:x+w+14]
    if np.count_nonzero(suffix) < 12:
        return None
    return int(result)


def marker(frame, template, recognize=None, minimap_circle=None):
    if frame is None:
        return None
    if frame.ndim != 3 or frame.shape[2] < 3:
        return None
    frame = frame[:, :, :3]
    h,w = frame.shape[:2]
    scale = 540 / h
    small = cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    if minimap_circle:
        mx, my, mr = minimap_circle[:3]
        cv2.circle(small, (round(mx*scale), round(my*scale)), round(mr*scale)+10, (0,0,0), -1)
    else:
        small[:125,:140] = 0
    scores = cv2.matchTemplate(small, cv2.resize(template[:,:,:3],(20,20)), cv2.TM_CCOEFF_NORMED)
    for _ in range(3):
        _, score, _, (x,y) = cv2.minMaxLoc(scores)
        if score < .50:
            break
        scores[max(0,y-12):y+13,max(0,x-12):x+13] = -1
        cx,cy = (x+10)/scale,(y+10)/scale
        unit = h/1080
        if min(cx, w-cx) < .012*w or min(cy, h-cy) < .012*h:
            continue
        left, right = round(cx-37*unit), round(cx+38*unit)
        top, bottom = round(cy+16*unit), round(cy+54*unit)
        strip = frame[max(0,top):bottom, max(0,left):right]
        if not strip.size:
            continue
        strip = cv2.copyMakeBorder(strip, 0, max(0,bottom-h), max(0,-left), max(0,right-w),
                                   cv2.BORDER_CONSTANT)
        strip = cv2.resize(strip,(75,38))
        value = read_digits(strip)
        if value is None and recognize:
            match = re.fullmatch(r"\s*(\d{1,3})\s*[mM米]\s*", recognize(strip))
            value = int(match[1]) if match else None
        if value is not None and 0 < value <= 100:
            return cx/w, value
    return None


RIM_MIN = .66


def rim_candidate(minimap, template):
    """游戏将远处图标夹在环内，遮色时蓝通道仍保留图案。需要画面距离二次确认。"""
    from .locator import CENTER, FRAME_SIZE, RADIUS
    ratio = minimap.shape[0] / FRAME_SIZE[1]
    size = round(template.shape[0] * ratio)
    if size < 8 or size > min(minimap.shape[:2]):
        return None
    tile = cv2.resize(template[:, :, 0], (size, size), interpolation=cv2.INTER_AREA)
    scores = cv2.matchTemplate(minimap[:, :, 0], tile, cv2.TM_CCOEFF_NORMED)
    yy, xx = np.ogrid[:scores.shape[0], :scores.shape[1]]
    radius = np.hypot(xx + size/2 - CENTER[0]*ratio, yy + size/2 - CENTER[1]*ratio)
    scores[(radius < RIM_MIN*RADIUS*ratio) | (radius > .84*RADIUS*ratio)] = -1
    _, score, _, (x,y) = cv2.minMaxLoc(scores)
    return (x+size/2,y+size/2) if score >= .59 else None


def clamped(minimap, icon):
    from .locator import CENTER, FRAME_SIZE, RADIUS
    ratio = minimap.shape[0] / FRAME_SIZE[1]
    return math.hypot(icon[0]/ratio-CENTER[0], icon[1]/ratio-CENTER[1]) >= RIM_MIN*RADIUS


def estimate(fix, mini, heading, reading, hfov=90, *, single_channel=False):
    x,y,edge = mini
    scale = METERS_PER_PIXEL[fix.region]
    source = "小地图边缘方向" if edge else "小地图图标推算"
    dx,dy = x-fix.x,y-fix.y
    angle = math.atan2(dx,-dy)
    lower = math.hypot(dx,dy)*scale
    if reading:
        horizontal, distance = reading
        paired = lower <= distance + 12
        if heading is not None:
            camera = math.radians(heading) + math.atan((2*horizontal-1)*math.tan(math.radians(hfov/2)))
            paired &= abs(math.remainder(camera-angle, 2*math.pi)) <= math.radians(45)
        if not paired:
            reading = None
    if single_channel and not reading:
        return None
    if edge:
        if reading:
            # 18 米是地形高差先验，精度圈保留至小地图距离下界的不确定性。
            ground = max(lower, math.sqrt(max(0, distance**2 - 18**2)))
            radius = max(12, ground-lower, distance-ground)
            source = "画面测距＋小地图"
        else:
            ground = (lower+100)/2
            radius = max(12, abs(100-lower)/2+8)
    else:
        ground = lower
        radius = 8
        if reading:
            source = "小地图位置＋画面标记"
            if distance-lower > 15:
                radius = max(radius, distance-lower)
    return (fix.x+math.sin(angle)*ground/scale, fix.y-math.cos(angle)*ground/scale,
            edge, source, radius)
