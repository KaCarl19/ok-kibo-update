"""Recognize the special-kibo icon in an existing minimap crop."""

from collections import deque
from datetime import datetime
from functools import lru_cache
from pathlib import Path
import sys
import time
from zlib import crc32

import cv2
import numpy as np

from math import hypot, radians, remainder, tau
from .locator import CENTER, FRAME_SIZE, RADIUS
from .kibo_screen import RIM_MIN, whereabouts
from .sweep import BEIJING, sweep_day_key

DETECT_INTERVAL = 0.25
# 与 KiboMarks 的短时续接范围一致。更远的峰独立积票，避免借用前一只
# 的确认票，仅凭一帧就改写附近的历史点。保留原轨迹处理下一帧折返。
TRACK_STEP_M = 5.
TRACK_NEIGHBOUR_M = 40.  # 与标记的归档半径一致，不干扰更远的独立轨迹
ALERT_WINDOW = 3
REARM = 60
SCREEN_S = 6.
SCREEN_LOOKS = 3
SCREEN_SLACK_M = 3.
SCREEN_MOVE_M = 12.
SCREEN_CHANGE_M = 4.
SCREEN_CHANGE_X = .04
SCREEN_TURN = 20            # 站着看的时候，镜头转过这么多度，和人挪过一样算
SCREEN_R, SCREEN_LOOSE, SCREEN_ROUGH = 15., 15., 20.        # 推出来的位置至少写差这么多米；平均差到这么多米的不标；只用来认朝哪边飞的，放宽到这么多
MIN_TEMPLATE_SIZE = 16
MIN_SCORE = 0.50
MIN_PURPLE = 40
MIN_WARM = 8
PURPLE_LOWER, PURPLE_UPPER = (115, 71, 121), (150, 255, 255)
WARM_LOWER, WARM_UPPER = (5, 121, 151), (28, 255, 255)


def load_template():
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    path = root / "assets" / "special_kibo_minimap.png"
    template = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
    if template is None:
        raise ValueError("无法读取特殊奇波模板")
    return template


def detect(frame_bgr, template):
    return detect_score(frame_bgr, template)[0]


def detect_score(frame_bgr, template, *, scaled_templates=None, circle=None):
    return detect_location(frame_bgr, template, scaled_templates=scaled_templates, circle=circle)[:2]


def ring(frame):
    """定位用的小地图裁片（locator.FRAME_SIZE 那个样子）里，圆在哪、多大。"""
    ratio = frame.shape[0] / FRAME_SIZE[1]
    return CENTER[0] * ratio, CENTER[1] * ratio, RADIUS * ratio


def icon_to_map(fix_x, fix_y, fix_scale, icon_xy, frame_h):
    scale = frame_h / FRAME_SIZE[1]
    dx = icon_xy[0] / scale - CENTER[0]
    dy = icon_xy[1] / scale - CENTER[1]
    return fix_x + dx * fix_scale, fix_y + dy * fix_scale, hypot(dx, dy) >= RIM_MIN * RADIUS


def _independent_colors(peaks, scale):
    """重叠处按最近的图标中心分配像素，等距像素弃用，防止重复计色。"""
    height, width = peaks[0][2].shape
    yy, xx = np.ogrid[:height, :width]
    xx, yy = 2*xx-width+1, 2*yy-height+1
    for x, y, purple, warm in peaks:
        unique = np.full_like(purple, 255)
        for ox, oy, other, _ in peaks:
            if other is purple:
                continue
            dx, dy = ox-x, oy-y
            if abs(dx) < width and abs(dy) < height:
                # 比较到两中心的距离平方，消去共同项。
                unique[xx*dx + yy*dy >= dx*dx + dy*dy] = 0
        if (cv2.countNonZero(cv2.bitwise_and(purple, unique)) < MIN_PURPLE * scale**2 or
                cv2.countNonZero(cv2.bitwise_and(warm, unique)) < MIN_WARM * scale**2):
            return False
    return True


def _visible_neighbour(frame, template, scores, primary, scale):
    """仅在一个强峰旁复核被遮住的局部峰，第一只的整块区域不提供证据。"""
    x, y = primary[:2]
    h, w = template.shape[:2]
    x0, y0 = max(0, x-w+1), max(0, y-h+1)
    roi = scores[y0:y+h, x0:x+w]
    # scores 已经只保留局部极大值，并且已剔除主峰附近的重复偏移。
    for _ in range(3):
        _, proposal, _, (u, v) = cv2.minMaxLoc(roi)
        if proposal < .35:
            break
        roi[v, u] = -1
        u, v = x0+u, y0+v
        visible = np.ones((h, w), dtype=bool)
        visible[max(0, y-v):h+y-v, max(0, x-u):w+x-u] = False
        if visible.sum() < .55*h*w:
            continue
        patch = frame[v:v+h, u:u+w]
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
        purple = cv2.inRange(hsv, PURPLE_LOWER, PURPLE_UPPER)
        warm = cv2.inRange(hsv, WARM_LOWER, WARM_UPPER)
        target_hsv = cv2.cvtColor(template, cv2.COLOR_BGR2HSV)
        purple &= cv2.inRange(target_hsv, PURPLE_LOWER, PURPLE_UPPER)
        warm &= cv2.inRange(target_hsv, WARM_LOWER, WARM_UPPER)
        if (np.count_nonzero(purple[visible]) < MIN_PURPLE * scale**2 or
                np.count_nonzero(warm[visible]) < MIN_WARM * scale**2):
            continue
        # 打包可见区域后逐通道去均值，避免遮挡物的颜色或形状抬高相关分。
        actual = patch[visible].reshape(-1, 1, 3)
        target = template[visible].reshape(-1, 1, 3)
        if not np.any(target != target[0]):
            continue
        score = float(cv2.matchTemplate(actual, target, cv2.TM_CCOEFF_NORMED)[0, 0])
        if .80 <= score <= 1.0:
            return score, (u+w/2, v+h/2)
    return None


def _supported_faded_icon(hsv, template, scale):
    """仅供强峰复核。压缩会降低饱和度，仍须符合双色位置、面积和色度结构。"""
    ref = cv2.cvtColor(template, cv2.COLOR_BGR2HSV)
    for low, high, minimum in ((PURPLE_LOWER, PURPLE_UPPER, MIN_PURPLE),
                               (WARM_LOWER, WARM_UPPER, MIN_WARM)):
        parts = cv2.inRange(ref, low, high)
        # 保持色相范围，在模板对应位置计数，不能从底图或另一图标借颜色。
        soft = cv2.inRange(hsv, (low[0], low[1]//2, low[2]-30), high)
        if cv2.countNonZero(parts & soft) < max(minimum*scale**2, .35*cv2.countNonZero(parts)):
            return False
    # 只比较色度变化，排除亮度轮廓相似、色块缺失或错位的图形。
    actual = cv2.cvtColor(cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR), cv2.COLOR_BGR2YCrCb)[:, :, 1:]
    expected = cv2.cvtColor(template, cv2.COLOR_BGR2YCrCb)[:, :, 1:]
    if not np.any(expected != expected[0, 0]):
        return False
    return float(cv2.matchTemplate(actual, expected, cv2.TM_CCOEFF_NORMED)[0, 0]) >= .75


ICON_REACH = .95          # 图标中心离圆心最多几个半径。核对过的 337 处真图标最远 .83；实机认错的两处在 1.08、1.10（20261225_065351）


@lru_cache(maxsize=4, typed=True)
def _outside(shape, width, height, cx, cy, reach):
    """只记小地图圆外的位置，换画幅、模板大小或圆就重算。每张画面的分数都重新比。"""
    ys, xs = np.ogrid[:shape[0], :shape[1]]
    mask = np.hypot(xs + width / 2 - cx, ys + height / 2 - cy) > reach
    mask.setflags(write=False)
    return mask


def detect_location(frame_bgr, template, *, scaled_templates=None, extra=None, circle=None):
    """circle 是小地图的圆（圆心、半径，照 frame_bgr 的像素）：给了就只认圆里的。游戏的图标中心最远到半径的八成多，再往外是游戏画面，紫色的光点会认错。"""
    frame_h, frame_w = frame_bgr.shape[:2]
    scale = frame_h / FRAME_SIZE[1]
    height, width = (round(size * scale) for size in template.shape[:2])
    if min(height, width) < MIN_TEMPLATE_SIZE or height > frame_h or width > frame_w:
        return False, 0.0, None
    size = width, height
    scaled = scaled_templates.get(size) if scaled_templates is not None else None
    if scaled is None:
        scaled = (template if size == template.shape[1::-1] else
                  cv2.resize(template, size, interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR))
        if scaled_templates is not None:
            scaled_templates[size] = scaled
    scores = cv2.matchTemplate(frame_bgr, scaled, cv2.TM_CCOEFF_NORMED)
    if circle is not None:
        scores[_outside(scores.shape, width, height, circle[0], circle[1], ICON_REACH * circle[2])] = -1
    _, best_score, _, _ = cv2.minMaxLoc(scores)
    first = None
    faded = None
    peaks = []
    for _ in range(4):
        _, score, _, (x, y) = cv2.minMaxLoc(scores)
        if score < MIN_SCORE:
            break
        hsv = cv2.cvtColor(frame_bgr[y:y + height, x:x + width], cv2.COLOR_BGR2HSV)
        purple = cv2.inRange(hsv, PURPLE_LOWER, PURPLE_UPPER)
        warm = cv2.inRange(hsv, WARM_LOWER, WARM_UPPER)
        colors_ok = (cv2.countNonZero(purple) >= MIN_PURPLE * scale**2 and
                     cv2.countNonZero(warm) >= MIN_WARM * scale**2)
        if colors_ok and score < .65:
            # 低分峰可能是底图的两片色块。除了总数，还须在图标对应部位同时见到两色。
            expected = cv2.cvtColor(scaled, cv2.COLOR_BGR2HSV)
            colors_ok = (np.any(purple & cv2.inRange(expected, PURPLE_LOWER, PURPLE_UPPER)) and
                         np.any(warm & cv2.inRange(expected, WARM_LOWER, WARM_UPPER)))
        if colors_ok:
            center = (x + width / 2, y + height / 2)
            if extra is None:
                return True, score, center
            peak = (x, y, purple, warm)
            if first is None:
                first = True, score, center
                # 只保留真正的局部极大值，避免挖去主峰后又把它的斜坡当成第二只。
                scores[scores < cv2.dilate(scores, None)] = -1
            elif _independent_colors([*peaks, peak], scale):
                extra.append((score, center))
            else:
                scores[y, x] = -1
                continue
            peaks.append(peak)
            # 按中心间距抑制，同样间距的斜向邻居不应比横向邻居更容易被吞掉。
            cv2.circle(scores, (x, y), round(min(width, height)/2), -1, -1)
            continue
        # 仅在没有常规命中时补回主峰，不补建邻居，不绕过多帧确认。
        if first is None and score >= .80 and score == best_score and _supported_faded_icon(hsv, scaled, scale):
            faded = True, score, (x + width / 2, y + height / 2)
        # Ignore adjacent offsets of the same rejected peak.
        dx, dy = width // 4, height // 4
        scores[max(0, y-dy):y+dy+1, max(0, x-dx):x+dx+1] = -1
    if len(peaks) == 1:
        neighbour = _visible_neighbour(frame_bgr, scaled, scores, peaks[0], scale)
        if neighbour is not None:
            extra.append(neighbour)
    return first or faded or (False, best_score, None)


BODY = ((9, 4), (14, 7), (21, 8), (25, 4), (29, 8), (27, 13), (23, 14), (23, 30), (9, 30), (5, 25), (5, 20), (9, 16))       # 图标身子的轮廓，样板里的像素。外面的光圈是半透明的，盖不住东西
UNDER_SHARE, UNDER_PURPLE, UNDER_APART = .25, 15, (8, 28)       # 露出来的那部分，紫、暖两色对得上这么多；紫色至少这么多点；两个图标中心隔这么远才会压着又没认出来


def one_under(frame_bgr, template, icon, circle):
    """边上这个图标底下，靠里一点是不是还压着另一个。两只在同一个方向、一前一后，图标画在一起，上面那个盖住一块，detect_location 就只认得出上面的。
    只看没被盖住的地方，宁可多说有：说好先不管的那只，靠它才敢接着打。真小地图上试（2026-12-31）：漏认的 509 回再认出 503 回，底下没有的 4832 回里错 61 回。"""
    scale = frame_bgr.shape[0] / FRAME_SIZE[1]
    height, width = (round(size * scale) for size in template.shape[:2])
    left, top = round(icon[0] - width / 2), round(icon[1] - height / 2)
    x0, y0 = max(0, left - width), max(0, top - height)
    part = frame_bgr[y0:top + 2 * height, x0:left + 2 * width]
    if min(height, width) < MIN_TEMPLATE_SIZE or part.shape[0] < height or part.shape[1] < width:
        return True
    seen = np.ones(part.shape[:2], np.uint8)
    cv2.fillPoly(seen, [np.round(np.array(BODY) * scale).astype(np.int32) + (left - x0, top - y0)], 0)
    seen = cv2.erode(seen, np.ones((5, 5), np.uint8))
    drawn, now = (cv2.cvtColor(image, cv2.COLOR_BGR2HSV) for image in (cv2.resize(template, (width, height), interpolation=cv2.INTER_AREA), part))
    match = lambda image, tile: cv2.matchTemplate(image.astype(np.float32), tile.astype(np.float32), cv2.TM_CCORR)
    want = have = purple = 0
    for low, high in ((PURPLE_LOWER, PURPLE_UPPER), (WARM_LOWER, WARM_UPPER)):
        tile = cv2.inRange(drawn, low, high) // 255
        shown = match(cv2.inRange(now, low, high) // 255 * seen, tile)
        want, have, purple = want + match(seen, tile), have + shown, shown if low is PURPLE_LOWER else purple
    ys, xs = np.ogrid[:want.shape[0], :want.shape[1]]
    x, y = xs + x0 + width / 2, ys + y0 + height / 2
    apart, inner = np.hypot(x - icon[0], y - icon[1]) / scale, np.hypot(x - circle[0], y - circle[1]) < RIM_MIN * circle[2]
    return bool(np.any(inner & (UNDER_APART[0] <= apart) & (apart <= UNDER_APART[1]) & (purple >= UNDER_PURPLE * scale**2) & (have >= UNDER_SHARE * want)))


def _enough_votes(track):
    paired = any(row[2][5] == "小地图位置＋画面标记" for row in track)
    return len(track) >= (2 if paired else 3)


def _isolated_votes(track, precise, assigned, scale):
    """原峰返回时，曾与它同屏或已经确认的近邻仍可短暂消失。"""
    if _enough_votes(track):
        return False
    prev = track[-1][2]
    for j, candidate in enumerate(precise):
        if prev[0] != candidate[0]:
            continue
        distance = hypot(prev[1]-candidate[1], prev[2]-candidate[2])*scale
        if distance > TRACK_NEIGHBOUR_M:
            continue
        frames = {(t, token) for t, token, _ in assigned.get(j, ())}
        if not any((t, token) in frames for t, token, _ in track):
            return True
    return False


class _DailySamples:
    """每个识别器独立换日，清除旧图标、方向票和提醒冷却。"""

    def __init__(self):
        self._started = time.perf_counter()
        self._day = None
        self.reset()

    def _current_day(self, stamp=None):
        wall = time.time()
        today = sweep_day_key(datetime.fromtimestamp(wall, BEIJING))
        if self._day is not None and today < self._day:
            return False
        if self._day != today:
            self.reset()
            self._day = today
        # 现场传入本拍开始的 perf_counter。独立回放可传从零起的相对秒。
        if stamp is not None and stamp >= self._started:
            age = time.perf_counter() - stamp
            if age < 0 or sweep_day_key(datetime.fromtimestamp(wall - age, BEIJING)) != today:
                return False
        return True


class IconTracks(_DailySamples):
    """同一张小地图的候选一对一关联，冻结帧和边缘推算不提供确认票。"""

    def reset(self):
        self.tracks = []
        self.looks = deque(maxlen=24)
        self.screen_stats = None
        self.screen_until = -1.
        self.rough = None           # 眼数还没凑够时，最近那处大概在哪：要飞过去的，先知道朝哪边。只在专门去看的时候算

    def on_screen(self, fix, view, readings, now, scale, *, still=False):
        """浮标算不算看到了三眼、它在哪：(算不算, (x, y, 差几米) 或 None)。view 是镜头朝哪边几度。每一拍只挑最近的一处。
        still：专门去看的，人不动、镜头转过去了也算。"""
        self.rough = None
        if not self._current_day(now):
            return False, None
        if self.looks and (self.looks[-1][1].region != fix.region or now < self.looks[-1][0]):
            self.looks.clear()
        while self.looks and now - self.looks[0][0] > SCREEN_S:
            self.looks.popleft()
        current = [r for r in readings if r[1] is not None and getattr(r, "inside", True)]
        if not current or self.looks and self.looks[-1][0] == now:
            return False, None
        self.looks.append((now, fix, view, current))

        def apart(a, b):
            return hypot(a.x-b.x, a.y-b.y) * scale

        def turned(rows):
            ways = [way for _, way, _ in rows if way is not None]
            return max((abs(remainder(a-b, 360)) for a in ways for b in ways), default=0) >= SCREEN_TURN

        heard, best = False, None
        for horizontal, metres in sorted(current, key=lambda r: r[1]):
            matched = []
            for _, old, way, choices in self.looks:
                reading = min(choices, key=lambda r: (abs(r[1]-metres), abs(r[0]-horizontal)))
                if abs(reading[1]-metres) <= apart(old, fix) + SCREEN_SLACK_M + 1e-9:
                    matched.append((old, way, reading))
            if still and self.rough is None and (guess := whereabouts(matched, scale)) and guess[2] <= SCREEN_ROUGH:
                self.rough = guess
            if len(matched) < SCREEN_LOOKS:
                continue
            # 第三眼就要挡住粘在屏幕上的图案，不能等到走够估位置的距离。
            xs, distances = zip(*(r for _, _, r in matched))
            if max(distances)-min(distances) < SCREEN_CHANGE_M and max(xs)-min(xs) + 1e-9 < SCREEN_CHANGE_X:
                continue
            moved = max(apart(a, b) for i, (a, _, _) in enumerate(matched) for b, _, _ in matched[:i])
            if moved + 1e-9 < SCREEN_MOVE_M and not (still and turned(matched)):
                continue
            spot = whereabouts(matched, scale)
            if spot is not None and spot[2] > SCREEN_LOOSE:
                spot = None
            if not heard or best is None and spot is not None:
                self.screen_stats = len(matched), distances[0], distances[-1], moved
            heard, best = True, best or spot
        return heard, best and (*best[:2], max(SCREEN_R, 2 * best[2]))

    def confirmed(self, candidates, frame, now, scale):
        if not self._current_day(now):
            return []
        self.tracks = [track for track in self.tracks if 0 <= now-track[-1][0] <= 1.5]
        precise = [c for c in candidates if not c[3]]
        if not precise:
            return []
        for track in self.tracks:
            while now-track[0][0] > 3:
                track.popleft()
        token = crc32(frame.tobytes())
        pairs = []
        for i, track in enumerate(self.tracks):
            prev = track[-1][2]
            for j, candidate in enumerate(precise):
                if prev[0] == candidate[0]:
                    d = hypot(prev[1]-candidate[1], prev[2]-candidate[2])*scale
                    if d <= TRACK_STEP_M + 1e-9:  # 像素换算到米时的舍入误差
                        pairs.append((d, i, j))
        used, assigned = set(), {}
        for _, i, j in sorted(pairs):
            if i not in used and j not in assigned:
                assigned[j] = self.tracks[i]
                used.add(i)
        # A、B 轮流单独出现时，未确认的 B 不能跨越 A 的回归反复积票。
        # 空帧不构成冲突，同屏证据使用时间和画面指纹共同判断。
        self.tracks = [track for i, track in enumerate(self.tracks)
                       if i in used or not _isolated_votes(track, precise, assigned, scale)]
        continued, newly_confirmed = [], []
        for j, candidate in enumerate(precise):
            track = assigned.get(j)
            if track is None:
                track = deque(maxlen=12)
                self.tracks.append(track)
            if track and (now-track[-1][0] < .2 or any(row[1] == token for row in track)):
                continue
            established = _enough_votes(track)
            track.append((now, token, candidate))
            if _enough_votes(track):
                (continued if established else newly_confirmed).append(candidate)
        # 标记按顺序认领。同屏新峰即使分数更高，也不能先占用已有目标的 ID。
        return continued + newly_confirmed


class SpecialKiboMonitor(_DailySamples):
    def __init__(self, window=ALERT_WINDOW, rearm=REARM):
        self.window, self.rearm = window, rearm
        super().__init__()

    def reset(self):
        self.last_rays = []
        self.last_hit = None
        self.alerted = False

    def stable_edges(self, region, angles):
        """这一拍边上的每个方向，上一拍有没有差不到 5 度的。一个对一个、差得小的先认：两只各记各的，轮流最像也不互相打断。"""
        stable = [False] * len(angles)
        if not self._current_day():
            return stable
        before, self.last_rays = self.last_rays, [(region, angle) for angle in angles]
        used = set()
        for gap, i, j in sorted((abs(remainder(angle-old, tau)), i, j) for i, angle in enumerate(angles)
                                for j, (where, old) in enumerate(before) if where == region):
            if gap < radians(5) and not stable[i] and j not in used:
                stable[i] = True
                used.add(j)
        return stable

    def stable_edge(self, region, angle):
        return self.stable_edges(region, [angle])[0]

    def interrupt(self):
        self.last_rays = []
        # An invisible HUD breaks an unconfirmed pair of hits, but does not
        # restart the cooldown for an icon we already announced.
        if not self.alerted:
            self.last_hit = None

    def once(self, now):
        """浮标自己已经凑够三眼。只有真正提醒才写冷却，不给图标续票。"""
        if not self._current_day(now):
            return False
        if self.alerted and now - self.last_hit < self.rearm:
            return False
        self.last_hit, self.alerted = now, True
        return True

    def update(self, hit, now, *, confirmed=False):
        if not self._current_day(now):
            self.last_rays = []  # stable_edges 先于 update 调用，撤下迟到帧的方向票
            return False
        if not hit:
            return False
        previous = self.last_hit
        self.last_hit = now
        if previous is None or now - previous >= self.rearm:
            self.alerted = confirmed
            return confirmed
        if not self.alerted and now - previous <= self.window:
            self.alerted = True
            return True
        return False
