"""冒险地图配准。scale 表示每个世界像素对应的截图像素数。"""
from dataclasses import dataclass
from math import dist
import unicodedata

import cv2

from apmap.bsm.mapdata import SIZE
from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import scan_range
from src.kibo.no_go import hidden, pocket


BORDER_RADIUS = 150  # 世界像素：离场景边界传送点这么近的传送点会把人送进另一个场景（如 新芽山谷「夏露露村」→ 夏露露村场景）


def transfers(data, region):
    """这张图上真能传过去的点，底图像素。通往别的图的出口、紧挨着它的、要先做任务才开的不算。"""
    ways_out = [(p.x, p.y) for p in data.points if p.region == region and p.sub == "sceneBorderTransfer"]
    return [(p.x, p.y) for p in data.points if p.region == region and p.category == "transfer" and p.sub in ("transfer", "subTransfer") and not p.prereq
            and not any(dist((p.x, p.y), way) <= BORDER_RADIUS for way in ways_out)]


def nearest_transfer(data, region, x, y, max_m=150):
    borders = [(p.x, p.y) for p in data.points if p.region == region and p.category == "transfer"
               and p.sub == "sceneBorderTransfer"]
    candidates = (p for p in data.points if p.region == region and p.category == "transfer"
                  and p.sub in ("transfer", "subTransfer")
                  and not any(dist((p.x, p.y), b) <= BORDER_RADIUS for b in borders))
    def distance(p):
        return dist((x, y), (p.x, p.y))

    point = min(candidates, key=distance, default=None)
    if point and distance(point) * METERS_PER_PIXEL[region] <= max_m:
        return point
    return None


@dataclass(frozen=True)
class BossPort:
    """大地图上点开能直接传送的首领。x、y 是图标，land 是落点（都是底图像素）：离首领 26 到 70 米，落地不会开打。"""
    name: str
    x: float
    y: float
    land: tuple


# 游戏里有「传送」按钮的首领就这九个，别的首领只能追踪。怯影之翼的洞四面都是空气墙，飞不进去，只能这样进（主人 2026-12-22）
BOSS_PORTS = {
    "xysg": (BossPort("铁鬃霸主", 3452, 5198, (3422, 5360)), BossPort("森彩灵蝶", 2877, 3272, (2878, 3546)),
             BossPort("巨刺凶鸟", 4861, 3267, (5103, 3331)), BossPort("角斗蜥", 4413, 5788, (4321, 5729)),
             BossPort("怯影之翼", 1322, 3160, (1298, 3360))),
    "fls": (BossPort("雷冠牦", 5343, 833, (5284, 966)), BossPort("柯瑞夏", 3268, 4636, (3277, 4552)),
            BossPort("阿玛尔蒂亚", 6535, 1424, (6372, 1526)), BossPort("炎鬃霸主", 3938, 5685, (3858, 5785))),
}


def lookout(region, spots, reach_m=None):
    """这些地方（底图像素）从哪个首领的落点看得到最多：(BossPort, 看得到的是第几个)。一处都看不到是 (None, ())。隔着空气墙的不算看得到。
    reach_m：多远以内看得到，不给就照扫描范围。"""
    reach_m = scan_range.metres() if reach_m is None else reach_m
    shut = [pocket(region, *spot) for spot in spots]

    def seen(port):
        here = pocket(region, *port.land)
        return tuple(i for i, spot in enumerate(spots) if dist(port.land, spot) * METERS_PER_PIXEL[region] <= reach_m and not hidden(shut[i], here))
    port = max(BOSS_PORTS.get(region, ()), key=lambda port: len(seen(port)), default=None)
    return (port, seen(port)) if port is not None and seen(port) else (None, ())


def normalized_title(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def map_header(title, floor):
    import re
    title = normalized_title(title)
    # 实跑 2026-12-10：「冒险地图·克大风车」被读成「冒地图克大风车」，传送连跳两点。左上角大世界 HUD 没有「地图」二字。
    return ("冒险地图" in title or "世界地图" in title or ("地图" in title and "冒" in title[:3])
            or (title.startswith("冒") and "地" in title[1:4])  # 2026-12-11 读成「冒检地扫克大风车」
            or (any(hint in title for hint in ("冒险地", "险地", "新芽山谷", "弗利斯城邦", "夏露露村"))
                and re.search(r"[0-9]+层", normalized_title(floor)) is not None))


def under_level(x, y):
    """压在左上角的等级按钮底下：点下去开的是等级面板，点几回都一样（2026-12-30 实飞）。按钮占 (.03–.17, .13–.19)，图标自己还有半径。"""
    return x < .2 and y < .22


def in_view(x, y):
    """在地图上、四周的面板和按钮以外。压着缩放条的也算，多半点不开。"""
    return .08 <= x <= .665 and .08 <= y <= .92 and not under_level(x, y)


def clickable(x, y):
    """大地图上这个位置点得到传送点：四周的面板和按钮以外，也不压着底下那条缩放条。缩放条上下一带都会把点击吃掉
    （2026-12-22 弗利斯，传送点在 (.42, .89)，两次都点不开）。"""
    return in_view(x, y) and not (.36 <= x <= .64 and y >= .85)


def drag_step(dx, dy, short=False):
    """还差 (dx, dy) 屏，这一下拖多少：横的最多 .45，竖的最多 .7。再长的话，往上拖的起点就压到底下的缩放条了。
    往右下斜着拖的，起点在左上角等级按钮那里，竖的只拖 .55；换过起点的（short）也是，好多留几个地方挑。"""
    for tall in (.55,) if short else (.7, .55):
        much = max(1, abs(dx) / .45, abs(dy) / tall)
        step = dx / much, dy / much
        if step[0] <= .3 or step[1] <= .55:
            break
    return step


def _on_a_button(x, y):
    """按在这里拖不动图：左上角的等级按钮，底下的缩放条。"""
    return x < .25 and y < .22 or .36 <= x <= .64 and y >= .85


def drag_origin(frame, dx, dy, avoid=()):
    """在可行拖动范围内优先选局部边缘最少的位置，避开文字及图标。

    avoid：之前按下去没拖动的起点（压在 BOSS/传送点图标上会弹详情，玩家反馈 2026-12-10：原地无限重复）。
    有坏点时扩大候选范围，并跳过离坏点 0.06 屏以内的位置。"""
    h, w = frame.shape[:2]
    gray = cv2.cvtColor(frame[:, :, :3], cv2.COLOR_BGR2GRAY)
    xs, ys = ((.4, .43, .46), (.48, .5, .52)) if not avoid else ((.34, .37, .4, .43, .46, .49, .52), (.4, .44, .48, .52, .56, .6))
    candidates = []
    for cx in xs:
        for cy in ys:
            x, y = cx-dx/2, cy-dy/2
            # 起点和终点都要留在地图可拖动区域内（左上楼层面板和右侧面板之外）
            if not (.12 <= y <= .9 and .12 <= y+dy <= .9) or _on_a_button(x, y):
                continue
            if avoid and not (.1 <= x <= .64 and .1 <= x+dx <= .64):
                continue
            if any(abs(x-ax) < .06 and abs(y-ay) < .06 for ax, ay in avoid):
                continue
            ix, iy = round(x*w), round(y*h)
            r = max(2, round(.014*h))
            patch = gray[max(0,iy-r):iy+r, max(0,ix-r):ix+r]
            candidates.append((cv2.Laplacian(patch, cv2.CV_32F).var(), x, y))
    if not candidates:  # 全被排除：退回默认做法。默认的也一个都不合适，就从正中间拖
        return drag_origin(frame, dx, dy) if avoid else (.43-dx/2, .5-dy/2)
    return min(candidates)[1:]


def titles_match(ocr_text, name):
    """面板标题（文字识别）和传送点名是否一致：忽略标点空格，容忍识别错一两个字。"""
    import difflib
    import re
    a, b = (re.sub(r"[^\w]", "", normalized_title(t)) for t in (ocr_text, name))
    if not a or not b:
        return False
    return a == b or b in a or difflib.SequenceMatcher(None, a, b).ratio() >= .75


def world_to_screen(world_xy, center_world, scale, frame_size):
    return tuple((v - c) * scale + n / 2 for v, c, n in zip(world_xy, center_world, frame_size))


def screen_to_world(screen_xy, center_world, scale, frame_size):
    return tuple((v - n / 2) / scale + c for v, c, n in zip(screen_xy, center_world, frame_size))


def register(screenshot_bgr, map_data, approx_world_xy, scales=None):
    h, w = screenshot_bgr.shape[:2]
    if scales is None:
        scales = [s / 20 * w / 2560 for s in range(10, 41)]
    x, y = map(round, approx_world_xy)
    left, top = max(0, x - 900), max(0, y - 900)
    right, bottom = min(SIZE, x + 900), min(SIZE, y + 900)
    if right <= left or bottom <= top:
        return None
    atlas = cv2.cvtColor(map_data.original_crop(left, top, right, bottom), cv2.COLOR_BGR2GRAY)
    best = None
    for scale in scales:
        # 保留中心地形，缩小低缩放下的取样范围，为搜索平移留出余量。
        rx = int(min(w * 500 / 2560, 600 * scale))
        ry = int(min(h * 400 / 1440, 500 * scale))
        if min(rx, ry) < 2:
            continue
        x0, y0 = w // 2 - rx, h // 2 - ry
        patch = screenshot_bgr[y0:y0 + 2*ry, x0:x0 + 2*rx]
        template = cv2.resize(cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY),
                              (round(2*rx/scale), round(2*ry/scale)))
        th, tw = template.shape
        if th > atlas.shape[0] or tw > atlas.shape[1] or template.std() < 2:
            continue
        scores = cv2.matchTemplate(atlas, template, cv2.TM_CCOEFF_NORMED)
        _, score, _, (dx, dy) = cv2.minMaxLoc(scores)
        if score >= .45 and (best is None or score > best[2]):
            center = left + dx + (w/2-x0)/scale, top + dy + (h/2-y0)/scale
            best = scale, center, score
    return best


def register_global(screenshot_bgr, map_data, factor=8, scales=None):
    """不知道画面在哪时，先在整张缩小地图上粗找，再用 register 精配。返回同 register 或 None。"""
    h, w = screenshot_bgr.shape[:2]
    small = cv2.cvtColor(map_data.display[factor], cv2.COLOR_BGR2GRAY)
    if scales is None:
        scales = [s / 20 * w / 2560 for s in range(10, 41, 2)]
    rx, ry = int(w * 500 / 2560), int(h * 400 / 1440)
    x0, y0 = w // 2 - rx, h // 2 - ry
    gray = cv2.cvtColor(screenshot_bgr[y0:y0 + 2*ry, x0:x0 + 2*rx], cv2.COLOR_BGR2GRAY)
    best = None
    for scale in scales:
        # 屏幕 1 像素 = 1/scale 世界像素 = 1/(scale*factor) 缩小图像素
        size = (round(2*rx / (scale*factor)), round(2*ry / (scale*factor)))
        if min(size) < 8:
            continue
        template = cv2.resize(gray, size, interpolation=cv2.INTER_AREA)
        if template.std() < 2 or size[1] > small.shape[0] or size[0] > small.shape[1]:
            continue
        scores = cv2.matchTemplate(small, template, cv2.TM_CCOEFF_NORMED)
        _, score, _, (dx, dy) = cv2.minMaxLoc(scores)
        if best is None or score > best[0]:
            center = ((dx + size[0] / 2) * factor + (w/2 - x0 - rx) / scale,
                      (dy + size[1] / 2) * factor + (h/2 - y0 - ry) / scale)
            best = score, center
    if best is None or best[0] < .3:
        return None
    return register(screenshot_bgr, map_data, best[1])
