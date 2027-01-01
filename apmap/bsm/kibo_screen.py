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


def markers(frame, template, recognize=None, minimap_circle=None):
    """画面上的每一处：(横向比例, 米数)。这里的认法一张只认得出一处。"""
    reading = marker(frame, template, recognize, minimap_circle)
    return [reading] if reading else []


SCREEN_ONLY = "只有画面标记"          # 路过时顺眼看到的：先当「可能还有一只」
SCREEN_SEEN = "照画面标记推的位置"     # 专门去看的时候看到的：就算看到了
FLOATS = SCREEN_ONLY, SCREEN_SEEN
DROP_M = 18.
HIGH_M = 60.        # 它比人高、低最多这么多
RIM_MIN = .66
APART = 45          # 画面上的标记和小地图图标的方向最多差多少度。箭头跟着人转，不跟着镜头：飞着的时候差 20 度以内，转弯时能差 30 多度
CLEARLY = 15        # 换一种配法要多差这么多度，才算分得清
AHEAD = 35          # 浮标钉在画面左右两边的，那一只多半在镜头那一边这么多度以外
RIM_U = .325        # 钉着的浮标排在一个椭圆上，椭圆左右两头离画面正中这么远（占画面宽）
TOP_LOW = .4        # 离正中不到椭圆的这么多，算钉在上边、下边：那一只在正前方，只是太高、太低；或者在正后方
SINGLE = 20         # 小地图上只有一个颜色像的，钉在上下的浮标方向差不过这么多度才算
# 照浮标推位置用的镜头。数和 src/kibo/look_down.py、camera_pitch.py 一样，那边改了测试会失败
FOCAL, BEHIND_M, EDGE = .5 / .586, 3.87, (.578, .325)      # 焦距是画面高的几倍；镜头在人后面几米；浮标只在这个椭圆里跟着东西走（半宽、半高，按画面高算）
TILTS = 1., 9., 17., 30.            # 跑图时镜头低着几度，这几种都试
MISFIT = 4.                         # 平均一眼差到这么多，就不是世界里固定的一处。真航迹上造的 99% 在这以内，随便认错的 99% 在外面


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


def _facing(heading, horizontal, hfov):
    """画面上横向这一处朝哪边。"""
    return math.radians(heading) + math.atan((2*horizontal-1)*math.tan(math.radians(hfov/2)))


def _off(heading, reading, hfov, way):
    """画面上的浮标和小地图上那个方向差多少度。
    东西在镜头外面时，游戏把浮标钉在画面边上：照它在画面上的位置换算出来的方向能差出三五十度
    （2026-12-30 实飞：那一只在左后方，差 53 度没配上，倒配给了小地图边上一个认错的图案）。
    钉在左右两边的，只说得出「在那一边的外面」：那一边往外都算对得上，越靠正前方越不像，另一边的不像。
    钉在上边、下边的，是正前方太高、太低的那一只（60 米外低 23 米就这样），或者正后方的：横着的位置照样说得准。"""
    plain = math.degrees(abs(math.remainder(_facing(heading, reading[0], hfov)-way, 2*math.pi)))
    if not getattr(reading, "pinned", False):
        return plain
    side, turned = reading[0] - .5, math.degrees(math.remainder(way - math.radians(heading), 2*math.pi))
    if _upright(reading):
        return min(plain, 180. - abs(turned))
    out = math.copysign(turned, turned * side)             # 往钉着的那一边转了多少度，另一边的是负的
    return max(0., AHEAD - out) if out > -90 else max(0., 180. + out - AHEAD)


def _upright(reading):
    """钉在上边、下边，不是左右两边。"""
    return abs(reading[0] - .5) < TOP_LOW * RIM_U


def whereabouts(rows, scale):
    """几眼浮标合起来，那一只在哪：(x, y, 平均差几米)，底图像素。世界里没有哪一处对得上的是 None。
    rows 每眼 (人在哪, 镜头朝哪边几度, 浮标)，最后一眼是现在的；浮标的 at 是它离画面正中多远。
    米数最准，人挪开十几米，几眼的米数就把它夹在一处；画面上的位置用来分左右、高低。钉在椭圆边上的也照样算：跑图时它多半在脚下，十回有八回是钉着的。"""
    fix, _, now = rows[-1]
    way, below, tilt = np.meshgrid(np.radians(np.arange(0, 360, 4)), np.arange(-20., 62., 6.), np.radians(TILTS), indexing="ij")
    flat = np.sqrt(np.maximum(now[1]**2 - below**2, 0))
    east, north, off = flat * np.sin(way), flat * np.cos(way), np.zeros_like(flat)
    for at, view, reading in rows:
        e, n = east + (fix.x - at.x) * scale, north + (at.y - fix.y) * scale
        off += np.minimum(((np.sqrt(e*e + n*n + below**2) - reading[1]) / 3)**2, 16)
        seen = getattr(reading, "at", None)
        if view is None or seen is None:
            continue
        s, c = math.sin(math.radians(view)), math.cos(math.radians(view))
        ahead, right = n*c + e*s, e*c - n*s
        down, deep = below*np.cos(tilt) - ahead*np.sin(tilt), BEHIND_M + below*np.sin(tilt) + ahead*np.cos(tilt)
        rim = np.maximum(np.hypot(right/EDGE[0], down/EDGE[1]), 1e-6)
        size = np.where(FOCAL*rim <= deep, FOCAL / np.maximum(deep, 1e-6), 1 / rim)          # 椭圆外面、镜头后面的，顺着那个方向钉在边上
        off += np.minimum((np.hypot(right*size - seen[0], down*size - seen[1]) / .1)**2, 16)
    if off.min() > MISFIT * len(rows):
        return None
    share = np.exp((off.min() - off) / 2)
    share /= share.sum()
    x, y = float((share * east).sum()), float((share * north).sum())
    return fix.x + x / scale, fix.y - y / scale, float(np.sqrt((share * ((east - x)**2 + (north - y)**2)).sum()))


def pair(fix, minis, heading, readings, hfov=90):
    """哪个图标配哪一处标记，一个对一个。返回和 minis 一样长的 [(横向比例, 米数) 或 None]。
    总共差得最小的那种配法里，换一种就明显变差的才算；分不清的宁可不要米数，配错了会差几十米。读不出米数的（None）也占一个位置。"""
    if heading is None:
        # 不知道镜头朝哪边：两边都只有一个才配得上
        only = len(minis) == len(readings) == 1 and readings[0][1] is not None
        return [readings[0]] if only else [None] * len(minis)
    readings = readings[:6]
    scale = METERS_PER_PIXEL[fix.region]
    costs = {}
    for i, (x, y, _) in enumerate(minis):
        dx, dy = x-fix.x, y-fix.y
        for j, (_, distance) in enumerate(readings):
            off = _off(heading, readings[j], hfov, math.atan2(dx, -dy))
            if off <= APART and (distance is None or math.hypot(dx, dy)*scale <= distance + 12):
                costs[i, j] = off

    def best(banned=None, i=0, used=frozenset()):
        if i == len(minis):
            return 0., ()
        alone, rest = best(banned, i+1, used)
        found = alone + APART + CLEARLY, rest
        for j in range(len(readings)):
            if j not in used and (i, j) in costs and (i, j) != banned:
                more, rest = best(banned, i+1, used | {j})
                found = min(found, (more + costs[i, j], ((i, j), *rest)))
        return found

    total, chosen = best()
    paired = [None] * len(minis)
    for i, j in chosen:
        if readings[j][1] is not None and best((i, j))[0] - total >= CLEARLY:
            paired[i] = readings[j]
    return paired


def estimate(fix, mini, heading, reading, hfov=90, *, single_channel=False, reach=100):
    """reach：游戏扫一次最远扫到几米。只看得出方向的，猜在最近和最远的正中。"""
    x,y,edge = mini
    scale = METERS_PER_PIXEL[fix.region]
    source = "小地图边缘方向" if edge else "小地图图标推算"
    dx,dy = x-fix.x,y-fix.y
    angle = math.atan2(dx,-dy)
    lower = math.hypot(dx,dy)*scale
    if reading:
        distance = reading[1]
        paired = lower <= distance + 12
        if single_channel and getattr(reading, "pinned", False):          # 小地图上只有一个颜色像，浮标又只说得出「在镜头外面」：两样都说不准方向，不算
            paired &= (heading is not None and _upright(reading)             # 正后方的也不算：颜色像又正好在背后的，说不准是不是
                       and math.degrees(abs(math.remainder(_facing(heading, reading[0], hfov) - angle, 2*math.pi))) <= SINGLE)
        if heading is not None:
            paired &= _off(heading, reading, hfov, angle) <= APART
        if not paired:
            reading = None
    if single_channel and not reading:
        return None
    if edge:
        if reading:
            # 18 米是地形高差先验，精度圈保留至小地图距离下界的不确定性。
            ground = max(lower, math.sqrt(max(0, distance**2 - DROP_M**2)))
            radius = max(12, ground-lower, distance-ground)
            if reach > 100:     # 方向准到两三度，说不准的只剩它比人高低多少
                radius = max(12, ground*.05, distance - math.sqrt(max(0, distance**2 - HIGH_M**2)))
            source = "画面测距＋小地图"
        else:
            ground = (lower+reach)/2
            radius = max(12, abs(reach-lower)/2+8)
    else:
        ground = lower
        radius = 8
        if reading:
            source = "小地图位置＋画面标记"
            if distance-lower > 15:
                radius = max(radius, distance-lower)
    return (fix.x+math.sin(angle)*ground/scale, fix.y-math.cos(angle)*ground/scale,
            edge, source, radius)
