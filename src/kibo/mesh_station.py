"""同区站点与菜单的只读复核。仅用本次内存中的画面证据，绝不发送输入。"""
from dataclasses import dataclass
from hashlib import blake2b
from math import ceil, dist, floor, hypot
import re
import unicodedata

import cv2
import numpy as np

from src.kibo import teleport
from src.kibo.game_locale import PAID_WORDS, PRICE
from src.kibo.game_launcher import resource_prompt
from src.kibo.patrol_mesh.apc_flight import Hold, coordinate, finite, require

LIMIT = 2.
WORLD = {"open_map": "m", "open_cards": "g"}
KEYS = {**WORLD, "exit_map": "esc", "exit_cards": "esc"}
MAP = {"pan", "select", "transfer", "exit_map"}
CARD_STEPS = {"open_cards": "card_hover", "card_hover": "card_down", "card_down": "card_back"}
CARD_ACTIONS = frozenset(CARD_STEPS.values())


def selection_area(x, y):
    # 中心附近才选站。视口边缘、楼层栏和右侧菜单不作为选点区。
    return .36 <= x <= .60 and .33 <= y <= .67


def _preview_box(size, args):
    """预览只走地图内侧的短直线，整段留出图标和鼠标定位余量。"""
    w, h = size
    require(type(w) is int and type(h) is int and h >= 720 and w*9 == h*16
            and type(args) is dict and set(args) == {"x1", "y1", "x2", "y2", "duration"}
            and finite(*args.values()) and args["duration"] == .48, "平移预览参数无效")
    x, y, u, v = (args[k] for k in ("x1", "y1", "x2", "y2"))
    require(all(.20 <= a <= .62 for a in (x, u)) and all(.22 <= a <= .80 for a in (y, v))
            and abs(hypot((u-x)*w, (v-y)*h) - .11*h) <= 1., "平移预览超出内部范围")
    r = ceil(.022*h) + 2
    left, top = floor(min(x,u)*w)-r, floor(min(y,v)*h)-r
    right, bottom = ceil(max(x,u)*w)+r+1, ceil(max(y,v)*h)+r+1
    require(hypot(max(0, left-w/2, w/2-right), max(0, top-h/2, h/2-bottom)) > .07*h,
            "拖动区域靠近地图中心")
    return left, top, right, bottom


def preview_surface(frame, args):
    """检查完整拖动带的色差和边缘。没有足够平坦的区域就不拖。"""
    require(type(frame) is np.ndarray and frame.dtype == np.uint8 and frame.ndim == 3
            and frame.shape[2] == 3, "平移画面无效")
    x, y, u, v = _preview_box(frame.shape[1::-1], args)
    roi = frame[y:v, x:u]
    require(roi.shape[:2] == (v-y, u-x) and roi.min() >= 24 and roi.max() <= 232,
            "拖动带有高亮或暗边")
    # 分通道避免等亮异色图案在转灰度时消失。仅看平均值会漏掉小图标。
    span = 0
    for channel in cv2.split(roi):
        lo, hi, _, _ = cv2.minMaxLoc(channel)
        require(hi-lo <= 48, "拖动带与图案重叠")
        span = max(span, hi-lo)
    require(span >= 8, "拖动带缺少可辨地形")
    edges = cv2.morphologyEx(roi, cv2.MORPH_GRADIENT, np.ones((3,3), np.uint8))
    peak = int(edges.max())
    require(peak <= 22, "拖动带存在局部边缘")
    return peak


def preview_band(frame, args):
    """绑定实际端点和整段局部画面，不能由全图相似代替。"""
    preview_surface(frame, args)
    height, width = frame.shape[:2]
    bounds = _preview_box((width, height), args)
    left, top, right, bottom = bounds
    endpoints = tuple(round(args[key]*length) for key, length in (
        ("x1", width), ("y1", height), ("x2", width), ("y2", height)))
    signature = blake2b(repr((width, height, bounds, endpoints)).encode("ascii"), digest_size=16)
    signature.update(np.ascontiguousarray(frame[top:bottom, left:right]))
    return signature.hexdigest()


def _preview_residual(observed, expected):
    residual = cv2.absdiff(observed, expected)
    if residual.max() > 6 or residual.mean() > 2.:
        return False
    if residual.max() < 3:
        return True
    for channel in cv2.split(observed.astype(np.int16)-expected):
        for values in (channel, -channel):
            mask = (values >= 3).astype(np.uint8)
            if cv2.countNonZero(mask) < 6:
                continue
            total, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
            if total > 1 and stats[1:, cv2.CC_STAT_AREA].max() >= 6:
                return False
    return True


def preview_terrain(frame, args, placement, atlas):
    """在本帧精配的站图位置重建短拖带，排除静止遮挡和图标。"""
    height, width = frame.shape[:2]
    left, top, right, bottom = _preview_box((width, height), args)
    observed = frame[top:bottom, left:right]
    scale = placement.scale
    require(coordinate(placement.center) and finite(scale) and .19 <= scale <= 4.,
            "平移底图比例无效")
    origin_x = placement.center[0]+(left+.5-width/2)/scale-.5
    origin_y = placement.center[1]+(top+.5-height/2)/scale-.5
    margin = ceil(1.5/scale)+2
    source_x = floor(origin_x)-margin
    source_y = floor(origin_y)-margin
    end_x = ceil(origin_x+(right-left)/scale)+margin
    end_y = ceil(origin_y+(bottom-top)/scale)+margin
    require(min(source_x, source_y) >= 0 and max(end_x, end_y) <= teleport.SIZE,
            "平移带超出本区瓦片")
    source = atlas.original_crop(source_x, source_y, end_x, end_y)
    require(type(source) is np.ndarray and source.dtype == np.uint8
            and source.shape == (end_y-source_y, end_x-source_x, 3), "平移底图不可用")
    detail = cv2.cvtColor(observed, cv2.COLOR_BGR2GRAY)
    require(detail.std() >= 1., "平移带缺少可核对纹理")
    for offset_y in (0., -.5, .5, -1., 1.):
        for offset_x in (0., -.5, .5, -1., 1.):
            inverse = np.array([[1/scale, 0., origin_x-source_x+offset_x/scale],
                                [0., 1/scale, origin_y-source_y+offset_y/scale]])
            expected = cv2.warpAffine(source, inverse, (right-left, bottom-top),
                                      flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
            if not _preview_residual(observed, expected):
                continue
            terrain = cv2.cvtColor(expected, cv2.COLOR_BGR2GRAY)
            if terrain.std() >= 1. and cv2.matchTemplate(detail, terrain, cv2.TM_CCOEFF_NORMED)[0, 0] >= .90:
                return
    raise Hold("平移带与本区地形不一致")


def _preview_corridor(before, after, dx, dy):
    """在原候选范围内寻找距被遮挡区域最远的可用矩形中心。"""
    height, width = before.shape[:2]
    padding = ceil(.022*height)+2
    half_width = ceil(abs(dx)*width/2)+padding
    half_height = ceil(abs(dy)*height/2)+padding
    left, right = ceil(.28*width), floor(.58*width)+1
    top, bottom = ceil(.29*height), floor(.72*height)+1
    outer = np.s_[top-half_height:bottom+half_height, left-half_width:right+half_width]
    inner = np.s_[half_height:-half_height, half_width:-half_width]
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (2*half_width+1, 2*half_height+1))
    edge_kernel = np.ones((3, 3), np.uint8)
    allowed_centers = np.ones((bottom-top, right-left), np.uint8)
    for image in before[outer], after[outer]:
        if image.dtype != np.uint8 or image.shape[2] != 3:
            return None
        lowest = cv2.erode(image, kernel)[inner]
        highest = cv2.dilate(image, kernel)[inner]
        contrast = cv2.subtract(highest, lowest)
        valid = cv2.inRange(lowest, (24,)*3, (255,)*3)
        valid &= cv2.inRange(highest, (0,)*3, (232,)*3)
        valid &= cv2.inRange(contrast, (0,)*3, (48,)*3)
        valid &= cv2.bitwise_not(cv2.inRange(contrast, (0,)*3, (7,)*3))
        allowed_centers &= valid
        if not cv2.countNonZero(allowed_centers):
            return None
        edges = cv2.morphologyEx(image, cv2.MORPH_GRADIENT, edge_kernel)
        safe = cv2.inRange(edges, (0,)*3, (22,)*3)
        allowed_centers &= cv2.erode(safe, kernel)[inner]
        if not cv2.countNonZero(allowed_centers):
            return None
    change = cv2.absdiff(before[outer], after[outer])
    unchanged = cv2.inRange(change, (0,)*3, (6,)*3)
    allowed_centers &= cv2.erode(unchanged, kernel)[inner]
    columns = np.arange(left, right)
    rows = np.arange(top, bottom)[:, None]
    center_x = np.maximum(0., abs(columns-width/2)-half_width-1)
    center_y = np.maximum(0., abs(rows-height/2)-half_height-1)
    allowed_centers[center_x**2+center_y**2 <= (.07*height)**2] = 0
    if not cv2.countNonZero(allowed_centers):
        return None
    pad = cv2.copyMakeBorder(allowed_centers, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
    distances = cv2.distanceTransform(pad, cv2.DIST_L2, 5)
    _, components = cv2.connectedComponents(pad, connectivity=8)
    centers = []
    for _ in range(5):
        _, peak, _, (column, row) = cv2.minMaxLoc(distances)
        if peak <= 0:
            break
        centers.append(((left+column-1)/width, (top+row-1)/height))
        distances[components == components[row, column]] = 0.
    return centers


def preview_drag(before, after, first, second, gate, *, atlas=None):
    """只从两次新配准都支持的空白带中选择，找不到时不调用普通拖动兜底。"""
    require(type(before) is np.ndarray and type(after) is np.ndarray and before is not after
            and before.shape == after.shape and before.ndim == 3 and stable_pair(first, second),
            "平移前地图不稳定")
    size = w, h = after.shape[1::-1]
    a, b = first.locate(gate, size), second.locate(gate, size)
    require(finite(*a, *b) and not selection_area(*a) and not selection_area(*b), "目标已在可选区")
    vx, vy = (.5-b[0])*w, (.5-b[1])*h
    length = hypot(vx, vy)
    require(finite(length) and length >= .16*h
            and hypot((a[0]-b[0])*w, (a[1]-b[1])*h) <= max(3., .01*length),
            "平移目标过近或两帧投影不同")
    dx, dy = .11*h*vx/length/w, .11*vy/length
    require(h >= 720 and w*9 == h*16 and before.shape[2] == 3
            and before.dtype == after.dtype == np.uint8, "平移预览需要完整的宽屏画面")
    options = [(dx, dy)]
    if abs(dx)*w > 1. and abs(dy)*h > 1.:
        if abs(vx) >= abs(vy):
            options.append(((.11 if vx > 0 else -.11)*h/w, 0.))
        else:
            options.append((0., .11 if vy > 0 else -.11))
    for delta_x, delta_y in options:
        target = second.center[0]-delta_x*w/second.scale, second.center[1]-delta_y*h/second.scale
        if not coordinate(target) or length-hypot(vx-delta_x*w, vy-delta_y*h) < 10.:
            continue
        candidate = _preview_direction(before, after, first, second, atlas, delta_x, delta_y)
        if candidate is not None:
            return candidate, target
    raise Hold("未找到两帧都可用的平移区域")


def _preview_direction(before, after, first, second, atlas, dx, dy):
    size = before.shape[1::-1]
    proposals = _preview_corridor(before, after, dx, dy)
    centers = [(cx, cy) for cy in (.36, .64, .29, .72, .5) for cx in (.40, .46, .34, .52, .28, .58)]
    if proposals:
        centers[:0] = proposals
    best = None
    for cx, cy in centers:
        args = dict(x1=cx-dx/2, y1=cy-dy/2, x2=cx+dx/2, y2=cy+dy/2, duration=.48)
        try:
            score = max(preview_surface(before, args), preview_surface(after, args))
            left, top, right, bottom = _preview_box(size, args)
            change = cv2.absdiff(before[top:bottom, left:right], after[top:bottom, left:right])
            require(change.max() <= 6, "拖动带局部画面变化")
            if atlas is not None:
                preview_terrain(before, args, first, atlas)
                preview_terrain(after, args, second, atlas)
        except Hold:
            continue
        if best is None or score < best[0]:
            best = score, args
            if score == 0:
                break
    return best[1] if best else None


def preview_projection(first, second, gate, size, *, previous=None):
    """用同一目标的两次投影判断可见性和向目标接近的实际距离。"""
    require(stable_pair(first, second) and coordinate((gate.x, gate.y)), "平移目标或配准无效")
    point = gate.x, gate.y
    projected = first.locate(gate, size), second.locate(gate, size)
    require(all(finite(*values) for values in projected), "平移目标投影无效")
    visible = selection_area(*projected[0])
    drift = hypot(*(scale*(left-right) for left, right, scale in zip(*projected, size)))
    distance = dist(second.center, point)*second.scale
    require(selection_area(*projected[1]) == visible and finite(drift, distance)
            and drift <= (3. if visible else max(3., .01*distance)), "平移目标投影冲突")
    if previous is not None:
        require(coordinate(previous.center) and finite(previous.scale) and previous.scale > 0
                and all((dist(previous.center, point)-dist(sample.center, point))*previous.scale >= 10.
                        for sample in (first, second)), "地图未向目标接近")
    return visible


def pan_progress(expected, actual):
    """两个向量都是截图上的实际像素，不能用归一化分量代替。"""
    if not all(isinstance(v, (list, tuple)) and len(v) == 2 and finite(*v) for v in (expected, actual)):
        return False
    x, y = expected
    a, b = actual
    length = hypot(x, y)
    if not finite(length) or length < 10.:
        return False
    along = (x*a+y*b)/length
    across = abs(x*b-y*a)/length
    return (along >= 10. and .75*length <= along <= 1.25*length and across <= max(6., .05*along)
            and length-dist(expected, actual) >= 10.)


def stable_pair(first, second):
    return (all(coordinate(p.center) and finite(p.scale) and p.scale > 0 for p in (first, second))
            and .995*first.scale <= second.scale <= 1.005*first.scale
            and dist(first.center, second.center)*max(first.scale, second.scale) <= 6.)


def check_atlas(atlas, key):
    display = getattr(atlas, "display", None)
    require(getattr(atlas, "region", None) == key and isinstance(display, dict), "配准底图地区不符")
    for level in (2, 8):
        image = display.get(level)
        side = teleport.SIZE // level
        require(isinstance(image, np.ndarray) and image.shape == (side, side, 3) and image.dtype == np.uint8,
                "配准底图尺寸或格式异常")
    small = display[8]
    reference = cv2.resize(display[2], small.shape[1::-1], interpolation=cv2.INTER_AREA)
    require(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).std() >= 2.
            and cv2.norm(small, reference, cv2.NORM_INF) <= 1, "配准底图无效或图层不一致")


def _partition_peaks(scores, x, y):
    """以缩图内的模板左上角为原点，在全部有效匹配中分离近、远峰。会消费分数图。"""
    require(cv2.checkRange(scores, minVal=-1.001, maxVal=1.001)[0], "同区配准分数无效")
    # 8 倍缩图上的 16 格等于原图 128 像素。保留浮点中心，裁剪掩膜而不填边。
    left, top = max(0, ceil(x-16)), max(0, ceil(y-16))
    right, bottom = min(scores.shape[1], floor(x+16)+1), min(scores.shape[0], floor(y+16)+1)
    nearby = -1.
    if left < right and top < bottom:
        rows, cols = np.ogrid[top:bottom, left:right]
        disk = (cols-x)**2 + (rows-y)**2 <= 16**2
        view = scores[top:bottom, left:right]
        nearby = float(view[disk].max(initial=-1.))
        view[disk] = -1.
    return nearby, float(scores.max())


def verify_distant(frame, atlas, center, guard):
    """独立否决同一地区的远端重复地形，绝不依据竞争峰重定位。"""
    h, w = frame.shape[:2]
    rx, ry = int(w*500/2560), int(h*400/1440)
    require(min(rx, ry) >= 2 and coordinate(center), "同区配准范围无效")
    gray = cv2.cvtColor(frame[h//2-ry:h//2+ry, w//2-rx:w//2+rx], cv2.COLOR_BGR2GRAY)
    reference = cv2.cvtColor(atlas.display[8], cv2.COLOR_BGR2GRAY)
    near = far = -1.
    # 每一档都检查整张底图。远处另一种缩放的相似图案也必须参与竞争。
    for index in range(10, 41, 2):
        guard()
        scale = index / 20 * w / 2560
        tw, th = round(2*rx/(8*scale)), round(2*ry/(8*scale))
        require(min(tw, th) >= 8 and tw <= reference.shape[1] and th <= reference.shape[0],
                "同区配准尺度无效")
        patch = cv2.resize(gray, (tw, th), interpolation=cv2.INTER_AREA)
        if patch.std() < 2:
            continue
        scores = cv2.matchTemplate(reference, patch, cv2.TM_CCOEFF_NORMED)
        x = (center[0]-(w/2-w//2)/scale)/8 - tw/2
        y = (center[1]-(h/2-h//2)/scale)/8 - th/2
        local, other = _partition_peaks(scores, x, y)
        near, far = max(near, local), max(far, other)
    guard()
    require(near >= .30 and near >= far+.055, "同区配准远处存在相似地形或缺少主峰")


def verify_region(frame, maps, region, local, guard):
    """在无定位初值的情况下独立比对三张完整底图。只否决，不替换本次定位。"""
    from apmap.bsm.mapdata import REGIONS

    require(region in ("xysg", "fls") and set(maps) == set(REGIONS)
            and len({id(atlas) for atlas in maps.values()}) == len(REGIONS),
            "全区配准底图不完整")
    for key, atlas in maps.items():
        guard()
        check_atlas(atlas, key)
    winner = None
    competitor = 0.
    for key, atlas in maps.items():
        guard()
        match = teleport.register_global(frame, atlas)
        guard()
        if match is None:
            continue
        scale, center, score = match
        require(finite(scale, score) and scale > 0 and coordinate(center) and .45 <= score <= 1.001,
                "全区配准数值无效")
        if key == region:
            winner = Placement(scale, center, score)
        else:
            competitor = max(competitor, score)
    require(winner is not None and winner.score >= .52 and winner.score >= competitor+.055,
            "全区配准无法确定唯一地区")
    require(winner.scale == local.scale and stable_pair(winner, local),
            "全区配准与同区位置或比例矛盾")
    verify_distant(frame, maps[region], winner.center, guard)


def verify_pan(previous, target, first, second):
    """每一帧都要向本次预计中心前进，拒绝侧滑、惯性过冲、原地点击和变焦。"""
    scale = previous.scale
    require(finite(scale) and scale > 0 and coordinate(target) and coordinate(previous.center)
            and stable_pair(first, second) and dist(first.center, second.center)*scale <= 6., "地图未按预期移动")
    def vector(point):
        return tuple((a-b)*scale for a,b in zip(point, previous.center))
    for placement in first, second:
        require(.995*scale <= placement.scale <= 1.005*scale
                and pan_progress(vector(target), vector(placement.center)),
                "地图未按预期移动")


BLOCKERS = (*PAID_WORDS, "付费", "扣除", "扣费", "费用", "消耗", "消费", "消費", "解锁", "未激活", "未开启", "不足",
            "战斗中", "战斗状态", "匹配中", "复活", "无法传送", "禁止传送", "不可传送", "滑翔中",
            "正在传送", "确认使用", "对决邀请", "退出游戏", "返回登录", "结算", "重新连接",
            "验证码", "账号登录", "网络异常", "对话中", "发现特殊奇波", "附近有特殊奇波",
            "无法", "禁止", "不能", "不可", "失败", "已关闭", "已耗尽", "未开放", "教程", "未解锁")


def exact(text):
    """全名相等，兼容目录中的间隔点，禁止模糊匹配、子串或去掉其他符号。"""
    return re.sub("[·・•]", "", teleport.normalized_title(text)) if isinstance(text, str) else ""


def allowed(text):
    value = teleport.normalized_title(text) if isinstance(text, str) else ""
    return (bool(value) and not resource_prompt((value,)) and PRICE.search(value) is None
            and not any(word in value for word in BLOCKERS))


def station(catalog, region, sid):
    """仅匹配单一同区节点。全目录检查同名、场景入口和相邻的跨区节点。"""
    points = [p for p in catalog.points if p.category == "transfer"]
    matched = [p for p in points if p.sid == sid and p.region == region]
    require(region in ("xysg", "fls") and len(matched) == 1, "同区站点不唯一")
    gate = matched[0]
    name = exact(gate.name)
    require(gate.sub in ("transfer", "subTransfer") and coordinate((gate.x, gate.y))
            and len(name) >= 4 and allowed(name) and sum(exact(p.name) == name for p in points) == 1,
            "站点身份不明确")
    require(not any(p.sub == "sceneBorderTransfer" and p.region == region and
                    (not coordinate((p.x, p.y)) or dist((p.x, p.y), (gate.x, gate.y)) <= teleport.BORDER_RADIUS)
                    for p in points), "邻近场景边界")
    return gate


def panel(frame):
    h, w = frame.shape[:2]
    def mean(top, bottom, left, right):
        return float(frame[round(h*top):round(h*bottom), round(w*left):round(w*right)].mean())
    body = mean(.15, .8, .77, .97)
    return body >= 170 and mean(.91, .945, .78, .96) < 120 and body-mean(.15, .8, .72, .74) >= 15


def free_panel(name, title, button, context):
    require(all(allowed(text) for text in (name, title, button, context))
            and allowed(context+title+button), "费用、解锁或操作限制")
    require(len(exact(name)) >= 4 and exact(title) == exact(name), "站名未精确匹配")
    require(teleport.normalized_title(button) == "传送", "缺少明确传送按钮")


def _action_bar(frame, recognize):
    """整帧漏读星结时的补证。原图和放大图都要读到同一套完整中文动作。"""
    height, width = frame.shape[:2]
    require(callable(recognize) and height >= 720 and width*9 == height*16, "未确认完整动作栏")
    crop = frame[round(height*.45):round(height*.82), -round(height*.45):]
    wheel = None
    for image in (crop, cv2.resize(crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)):
        names, visible = [], []
        for label, score in recognize(image):
            require(type(label) is str and isinstance(score, (float, int, np.floating))
                    and type(score) is not bool and 0 <= score <= 1, "动作栏文字分数无效")
            value = teleport.normalized_title(label)
            if value and score >= .5:
                visible.append(value)
                require(allowed(value) and not any(word in value for word in
                        ("切换星结卡", "冒险地图", "世界地图", "设置", "确认", "确定", "取消", "退出骑乘", "起飞", "高度")),
                        "动作栏提示冲突")
            if score >= .90:
                names.append(value)
        require(not resource_prompt(visible), "游戏资源更新未处理")
        # PC 部分画幅会把“长按”组合到同一个文字框。只认两个完整名称。
        hits = [name for name in names if "开启骑乘轮盘" in name]
        require(len(hits) == 1 and hits[0] in ("开启骑乘轮盘", "开启骑乘轮盘长按")
                and (wheel is None or wheel == hits[0])
                and all(names.count(word) == 1 for word in ("星结奇波", "唤回奇波", "动作表情")),
                "未确认完整动作栏")
        wheel = hits[0]


def _world_text(text):
    text = teleport.normalized_title(text)
    require(allowed(text) and not any(word in text for word in
            ("切换星结卡", "冒险地图", "世界地图", "确认", "确定", "取消", "退出游戏")), "未确认可操作的大世界")
    return text


def _world_image(frame):
    """只读同一帧的姿态和小地图。尚须识字核验步行与界面。"""
    from apmap.bsm.calibrate import detect_minimap, roi_bounds, crop_roi
    from apmap.bsm.mount import detect_mount_state, detect_flight_keycaps
    from apmap.bsm.special_kibo import detect_location, load_template
    from src.kibo.patrol_mesh.apc_hud import foot_keycaps
    state = detect_mount_state(frame)
    require(foot_keycaps(frame) if state is None else state.mounted is False, "未确认步行状态")
    flight_keys = detect_flight_keycaps(frame, frame.shape[0])
    circle = detect_minimap(frame)
    require(circle is not None, "缺少大世界小地图")
    mini = crop_roi(frame, roi_bounds(*circle[:3]))
    require(detect_location(mini, load_template())[0] is False, "出现疑似特殊图标")
    return flight_keys


def _world_actions(frame, text, flight_keys, recognize):
    from src.kibo.patrol_mesh.apc_hud import classify
    require(classify(text, False, flight_keys) == "步行提示", "未确认步行状态")
    if "星结奇波" not in text:
        _action_bar(frame, recognize)


def world(frame, text, *, recognize=None):
    text = _world_text(text)
    _world_actions(frame, text, _world_image(frame), recognize)


def header(title, floor, other):
    return teleport.map_header(title, floor) or teleport.normalized_title(other) == "世界地图"


def screen_hash(frame):
    """局部差异位仅用于拒绝前后画面突变。不是站名或菜单身份凭据。"""
    h, w = frame.shape[:2]
    require(frame.dtype == np.uint8 and frame.shape == (h, w, 3) and h >= 360 and w >= 640,
            "游戏画面尺寸异常")
    values = []
    for x1, y1, x2, y2 in ((.09, .11, .68, .88), (.74, .04, .99, .98)):
        roi = frame[round(h*y1):round(h*y2), round(w*x1):round(w*x2)]
        scaled = cv2.resize(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY), (17, 8), interpolation=cv2.INTER_AREA)
        bits = np.packbits(scaled[:, 1:] > scaled[:, :-1])
        values.append(int.from_bytes(bits.tobytes()))
    return values


def proof(frames, frame, stamp, intent, name=""):
    result = dict(session=frames.session, source=list(frames.source), window=list(frames.window),
                  stamp=stamp, intent=intent, name=name, view=screen_hash(frame))
    if intent in CARD_ACTIONS:
        from .card_pages import signature
        result["left"] = signature(frame)
    return result


def validate(proof, op, args, now):
    """两端共用参数约束。按钮位置使用相对坐标，不能把像素数当成小数比例。"""
    require(type(proof) is dict and type(proof.get("intent")) is str, "核验证据格式不符")
    fields = {"session", "source", "window", "stamp", "intent", "name", "view"}
    if proof["intent"] in CARD_ACTIONS:
        fields.add("left")
    if "pan_preview_v1" in proof:
        require(proof["intent"] in ("open_map", "pan") and proof["pan_preview_v1"] is True,
                "非平移预览意图")
        fields.add("pan_preview_v1")
        if proof["intent"] == "pan":
            require(type(proof.get("band_v1")) is str and re.fullmatch("[0-9a-f]{32}", proof["band_v1"]),
                    "缺少平移带画面证据")
            fields.add("band_v1")
    if "preview_return_v1" in proof:
        prior = proof["preview_return_v1"]
        require(proof["intent"] == "exit_map" and type(prior) is int and 0 < prior < 2**128,
                "独立关图缺少原始失败编号")
        fields.add("preview_return_v1")
    require(set(proof) == fields, "核验证据格式不符")
    session, source, window, view = (proof[key] for key in ("session", "source", "window", "view"))
    require(type(session) is int and session > 0 and type(source) is list and len(source) == 2
            and type(source[0]) is int and source[0] > 0 and finite(source[1]) and source[1] > 0
            and type(window) is list and len(window) == 3 and all(type(v) is int and v > 0 for v in window)
            and type(view) is list and len(view) == 2 and all(type(v) is int and 0 <= v < 2**128 for v in view),
            "会话或画面证明无效")
    require(finite(proof["stamp"], now) and 0 < proof["stamp"] <= now <= proof["stamp"] + LIMIT,
            "操作前画面已失效")
    intent, name = proof["intent"], proof["name"]
    if proof.get("pan_preview_v1") or "preview_return_v1" in proof:
        require(window[2] >= 720 and window[1]*9 == window[2]*16, "预览要求完整的宽屏游戏画面")
    require(type(intent) is str and type(name) is str and
            (4 <= len(exact(name)) <= 48 and allowed(name) if intent == "transfer" else not name),
            "菜单意图不符")
    if intent in CARD_ACTIONS:
        left = proof["left"]
        require(op == "card_page" and args == {} and type(left) is list and len(left) == 6
                and type(left[0]) is int and 1 <= left[0] <= 5
                and all(type(value) is int and 0 <= value < 2**128 for value in left[1:])
                and window[2] >= 720 and window[1]*9 == window[2]*16, "左栏画面或操作不符")
    elif intent in KEYS:
        require(op == "key" and args == {"key": KEYS[intent], "duration": .065}, "按键意图不符")
    elif intent in ("select", "transfer"):
        require(op == "click" and set(args) == {"x", "y"} and finite(args["x"], args["y"]),
                "站点请求无效")
        x, y = args["x"], args["y"]
        require(selection_area(x, y) if intent == "select"
                else (.84 <= x <= .91 and .91 <= y <= .945), "超出目标区域")
    else:
        require(intent == "pan" and op == "drag" and set(args) == {"x1", "y1", "x2", "y2", "duration"}
                and finite(*args.values()) and args["duration"] == .48
                and all(.08 <= args[key] <= .665 for key in ("x1", "x2"))
                and all(.09 <= args[key] <= .91 for key in ("y1", "y2"))
                and .01 <= dist((args["x1"], args["y1"]), (args["x2"], args["y2"])) <= .66,
                "拖动范围或意图不符")
        if proof.get("pan_preview_v1"):
            _preview_box(window[1:], args)
    return intent


def same_view(proof, frame):
    require(frame.shape[1::-1] == tuple(proof["window"][1:]), "游戏窗口大小变化")
    hashes = screen_hash(frame)
    require(all((old ^ new).bit_count() <= 14 for old, new in zip(proof["view"], hashes)),
            "取帧至执行间画面已改变")


def _in_frame(frame, boxes):
    h, w = frame.shape[:2]

    def inside(x1, y1, x2, y2):
        return [b.name for b in boxes if x1*w <= b.x+b.width/2 <= x2*w and y1*h <= b.y+b.height/2 <= y2*h]

    return inside


def _map_header(inside):
    return header("".join(inside(0, 0, .30, .09)), "".join(inside(0, 0, .25, .38)),
                  "".join(inside(.84, .88, 1, 1)))


def cards_page(text):
    text = teleport.normalized_title(text)
    return (allowed(text) and text.count("切换星结卡") == 1
            and not any(word in text for word in ("骑乘轮盘", "冒险地图", "世界地图", "确定", "取消")))


def _title_gap(row, pair, width, review_index):
    """仅给开图失败附带数字分档。取不到统计也保持原拒绝。"""
    error = Hold("地图标题位置冲突")
    if type(review_index) is not int or review_index not in (1, 2):
        return error
    try:
        a, b = row[pair:pair+2]
        gap = b.x - (a.x+a.width)
        # 间距与重叠分别按高框和矮框缩放。计数、序号的上界含更大值。
        height = max(a.height, b.height) if gap > 0 else min(a.height, b.height)
        error.map_row_v1 = dict(
            frame=review_index, count=min(len(row), 8), pair=min(pair+1, 7),
            step=max(-100, min(100, round(10*gap/height))), side=int(gap > 0),
            bands=[min(5, max(0, int(20*box.x/width))) for box in (a, b)],
            complete=["冒险地图" in box.name for box in (a, b)],
        )
    except Exception:
        pass
    return error


def map_page_signature(frame, boxes, *, review_index=None):
    """开图的两次独立回读使用同一标题。正文地名、层数和切换键都不提供角色区域。"""
    normal = teleport.normalized_title
    h, w = frame.shape[:2]
    row = []
    for box in boxes:
        x, y, dx, dy = box.x, box.y, box.width, box.height
        require(finite(x, y, dx, dy) and 0 <= x < x+dx <= w and 0 <= y < y+dy <= h
                and isinstance(box.name, str), "地图文字位置无效")
        if x < .30*w and y < .09*h:
            require(x+dx <= .30*w and y+dy <= .09*h, "地图标题被截断")
            row.append(box)
    require(row, "缺少冒险地图标题")
    row.sort(key=lambda b: b.x)
    common = min(b.y+b.height for b in row) - max(b.y for b in row)
    require(common >= .55*max(b.height for b in row), "地图标题不在同一行")
    for pair, (a, b) in enumerate(zip(row, row[1:])):
        gap = b.x - (a.x+a.width)
        if not -.15*min(a.height, b.height) <= gap <= max(a.height, b.height):
            raise _title_gap(row, pair, w, review_index)
    title = normal("".join(b.name for b in row))
    require(title.startswith("冒险地图") and title.count("地图") == 1, "冒险地图标题不完整")
    tail = title[4:].lstrip("·・•")
    regions = ("新芽山谷", "弗利斯城邦", "夏露露村")
    require(not title.endswith(("·", "・", "•")) and sum(tail.count(r) for r in regions) <= 1
            and not any(tail and tail != r and r.startswith(tail) for r in regions), "地图标题地区冲突或残缺")
    text = normal("".join(b.name for b in boxes))
    require(not any(s in text for s in ("确定", "确认", "取消", "是否", "重新登录", "断开连接", "重试")),
            "地图显示待处理提示")
    inside = _in_frame(frame, boxes)
    require("传送" not in normal("".join(inside(.78, .89, .97, .96))), "地图首页已有传送按钮")
    buttons = [normal(token) for token in inside(.84, .88, 1., 1.)]
    switch = buttons.count("世界地图")
    require(switch <= 1 and text.count("冒险地图") == 1 and text.count("世界地图") == switch,
            "地图切换按钮或页面冲突")
    counters = re.findall(r"[0-9]+层", normal("".join(inside(0., 0., .25, .38))))
    require(len(counters) <= 1, "地图层数提示冲突")
    return title, bool(switch), tuple(counters)


def _home_rejection(frame, inside, text, review_index):
    """只读本次失败的同一张画面，任何诊断异常都不改变拒绝。"""
    error = Hold("开图后未确认冒险地图首页")
    if type(review_index) is not int or review_index not in (1, 2):
        return error
    try:
        title = "".join(inside(0, 0, .30, .09))
        floor = "".join(inside(0, 0, .25, .38))
        switch = "".join(inside(.84, .88, 1, 1))
        error.map_page_v1 = dict(
            frame=review_index, left=bool(teleport.map_header(title, floor)),
            title="冒险地图" in teleport.normalized_title(title),
            switch=teleport.normalized_title(switch) == "世界地图",
            cards="切换星结卡" in text, panel=bool(panel(frame)),
            transfer="传送" in inside(.78, .89, .97, .96),
        )
    except Exception:
        pass
    return error


def check_opened(intent, frame, boxes, *, review_index=None):
    """按键后另取新帧确认已进入目标菜单，不能用开菜单前的世界画面作为回执。"""
    text = teleport.normalized_title("".join(b.name for b in boxes))
    require(intent in WORLD and allowed(text) and "骑乘轮盘" not in text, "菜单切换后出现限制或冲突")
    inside = _in_frame(frame, boxes)
    is_map = _map_header(inside)
    if intent == "open_map":
        if not (is_map and "切换星结卡" not in text and not panel(frame)
                and "传送" not in inside(.78, .89, .97, .96)):
            raise _home_rejection(frame, inside, text, review_index)
    else:
        require(not is_map and cards_page(text), "未确认唯一星结卡菜单")


@dataclass(frozen=True, repr=False, eq=False)
class ReturnObservation:
    """失败后仅作比对。既不是开图成功回执，也不提供地图位置。"""
    prefix: tuple
    title_bounds: tuple
    icon: bytes
    view: tuple
    colors: bytes
    frame_id: bytes


def _return_row(frame, boxes):
    from src.kibo.ai_control import paid_screen

    h, w = frame.shape[:2]
    normal = teleport.normalized_title
    require(boxes and not paid_screen(boxes), "独立关图存在空白或交易提示")
    check_opened("open_map", frame, boxes)
    inside = _in_frame(frame, boxes)
    text = normal("".join(b.name for b in boxes))
    require(not any(s in text for s in ("确定", "确认", "取消", "是否", "传送", "重连", "重试", "断开",
                                         "重新登录", "设置", "特殊奇波", "详情", "教程", "对话", "退出"))
            and "层" not in normal("".join(inside(0., 0., .25, .38)))
            and [normal(s) for s in inside(.84, .88, 1., 1.)] == ["世界地图"],
            "未确认空白地图首页和切换按钮")
    row = sorted((b for b in boxes if b.x < .30*w and b.y < .09*h), key=lambda b: b.x)
    require(row and normal(row[-1].name) == "冒险地图" and _return_score(row[-1], .97),
            "独立关图缺少高置信度完整标题")
    return row


def _return_score(box, minimum):
    score = getattr(box, "confidence", None)
    return isinstance(score, (int, float, np.floating)) and type(score) is not bool and minimum <= score <= 1.


def return_observation(frame, boxes, read, original=None):
    """原图必须仍符合单行、合法边界与所有冲突检查。缩放和局部只用于独立退图。"""
    h, w = frame.shape[:2]
    require(frame.dtype == np.uint8 and frame.shape == (h, w, 3) and h >= 720 and w*9 == h*16,
            "预览画面尺寸不符")
    row = _return_row(frame, boxes)
    normal = teleport.normalized_title
    expected = ("冒险地图", True, ())
    try:
        page = map_page_signature(frame, boxes)
    except Hold as error:
        if str(error) != "冒险地图标题不完整" or len(row) != 2:
            raise
        a = row[0]
        glyph = normal(a.name)
        require(len(glyph) == 1 and unicodedata.category(glyph) == "Lo"
                and glyph not in "确认取消恢复是否返回交易购买支付充值传送登录退出重试层"
                and a.x+a.width <= .10*w and a.x+a.width <= row[1].x,
                "独立关图标题前缀不明确")
        prefix = glyph, a.x, a.y, a.width, a.height
        # 去掉单字仅作额外否决。原图全文已经独立检查，严禁覆盖正常页面签名。
        page = map_page_signature(frame, [box for box in boxes if box is not a])
    else:
        require(original is not None and len(row) == 1, "没有原始标题冲突")
        prefix = original.prefix
    require(page == expected, "独立关图页面不符")
    title = row[-1]
    bounds = title.x, title.y, title.width, title.height
    _, x, y, width, height = prefix
    mark = frame[int(y):int(y+height), int(x):int(x+width)]
    require(mark.size > 24 and cv2.cvtColor(mark, cv2.COLOR_BGR2GRAY).std() > 4.,
            "标题旁图形不可辨")
    icon = blake2b(np.ascontiguousarray(mark), digest_size=16).digest()
    view = tuple(screen_hash(frame))
    colors = cv2.resize(frame, (96, 54), interpolation=cv2.INTER_AREA)
    frame_id = blake2b(np.ascontiguousarray(frame), digest_size=16).digest()
    if original is not None:
        require(prefix == original.prefix and bounds == original.title_bounds and icon == original.icon
                and frame_id != original.frame_id
                and all((a ^ b).bit_count() <= 14 for a, b in zip(view, original.view, strict=True)),
                "预览标题、图标或视野变化")
        delta = cv2.absdiff(colors, np.frombuffer(original.colors, np.uint8).reshape(colors.shape))
        require(delta.mean() <= 1.2 and delta.max() <= 14, "预览页面已变化")
    small = cv2.resize(frame, None, fx=.75, fy=.75, interpolation=cv2.INTER_AREA)
    reduced = read(small)
    require(len(_return_row(small, reduced)) == 1 and map_page_signature(small, reduced) == expected,
            "独立关图缩图复核失败")
    for crop, want in ((frame[:round(.085*h), :round(.29*w)], expected[0]),
                       (frame[round(.88*h):, round(.84*w):], "世界地图")):
        items = read(crop)
        require(items and normal("".join(b.name for b in items)) == want
                and all(_return_score(b, .85) for b in items), "独立关图局部复核失败")
    return ReturnObservation(prefix, bounds, icon, view, colors.tobytes(), frame_id)


def check_screen(proof, frame, boxes, *, recognize=None):
    """服务端以实际命令前独立取得的同一帧再次核对。"""
    same_view(proof, frame)
    intent = proof["intent"]
    text = teleport.normalized_title("".join(b.name for b in boxes))
    require(allowed(text), "出现交易、解锁或限制提示")
    if intent in WORLD:
        world(frame, text, recognize=recognize)
        return
    if intent == "exit_cards" or intent in CARD_ACTIONS:
        check_opened("open_cards", frame, boxes)
        if intent in CARD_ACTIONS:
            from .card_pages import signature
            current = signature(frame)
            require(current[0] == proof["left"][0]
                    and all((a^b).bit_count() <= 8 for a,b in zip(proof["left"][1:], current[1:])),
                    "左栏图案或展开行已变化")
        return

    inside = _in_frame(frame, boxes)
    require(intent in MAP and _map_header(inside) and "切换星结卡" not in text, "未确认冒险地图")
    if intent == "transfer":
        title = inside(.755, .035, .98, .10)
        button = inside(.78, .89, .97, .96)
        require(panel(frame) and len(title) == len(button) == 1, "站点面板不完整或有冲突")
        free_panel(proof["name"], title[0], button[0], "".join(inside(.74, .03, 1, .99)))
    elif intent != "exit_map":
        require(not panel(frame) and "传送" not in inside(.78, .89, .97, .96), "已打开详情面板")


def _isolated(scores, x, y, radius):
    """排除主峰邻域后，剩余图案不能形成近似等分的另一个解。"""
    best = float(scores[y, x])
    scores[max(0, y-radius):y+radius+1, max(0, x-radius):x+radius+1] = -1.
    return best - float(scores.max()) >= .035


def _unique_peak(frame, atlas, approx, base):
    # 用与 teleport.register 相同的中心模板和搜索范围恢复同尺度响应，拒绝重复纹理。
    h, w = frame.shape[:2]
    x, y = map(round, approx)
    l, t = max(0, x-900), max(0, y-900)
    r, b = min(teleport.SIZE, x+900), min(teleport.SIZE, y+900)
    scale = base.scale
    rx, ry = int(min(w*500/2560, 600*scale)), int(min(h*400/1440, 500*scale))
    x0, y0 = w//2-rx, h//2-ry
    tw, th = round(2*rx/scale), round(2*ry/scale)
    require(min(rx, ry, tw, th) >= 2 and tw <= r-l and th <= b-t, "配准边界无效")
    center = cv2.cvtColor(frame[y0:y0+2*ry, x0:x0+2*rx], cv2.COLOR_BGR2GRAY)
    template = cv2.resize(center, (tw, th))
    require(template.std() >= 2., "配准地形细节不足")
    reference = cv2.cvtColor(atlas.original_crop(l, t, r, b), cv2.COLOR_BGR2GRAY)
    scores = cv2.matchTemplate(reference, template, cv2.TM_CCOEFF_NORMED)
    _, score, _, (px, py) = cv2.minMaxLoc(scores)
    found = l+px+(w/2-x0)/scale, t+py+(h/2-y0)/scale
    require(.52 <= score <= 1.001 and dist(found, base.center)*scale <= 1.
            and _isolated(scores, px, py, round(10/scale)), "配准主峰不唯一")


def _subpixel(values, i):
    left, mid, right = map(float, values[i-1:i+2])
    curvature = left + right - 2*mid
    return max(-.5, min(.5, (left-right)/(2*curvature))) if curvature < -1e-6 else 0.


def _landmarks(frame, atlas, base):
    """仅从中心粗配准没有使用的屏幕区域取证。图块要有独立的可辨细节。"""
    h, w = frame.shape[:2]
    scale = base.scale
    radius = max(16, round(.025*w))
    search = ceil(.026*w)+8
    side = 2*(radius+search)
    margin = ceil(side/(2*scale))+3
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    for xp in (.22, .29, .36, .43, .50, .57, .64):
        for yp in (.16, .33, .50, .67, .84):
            x, y = round(xp*w), round(yp*h)
            a, b = x-w/2, y-h/2
            if (abs(a)-radius < w*500/2560 and abs(b)-radius < h*400/1440
                    or min(x, y, w-x, h-y) < radius):
                continue
            observed = gray[y-radius:y+radius, x-radius:x+radius]
            if observed.std() < 3.:
                continue
            u, v = base.center[0]+a/scale, base.center[1]+b/scale
            left, top = floor(u)-margin, floor(v)-margin
            right, bottom = left+2*margin+2, top+2*margin+2
            if min(left, top) < 0 or max(right, bottom) > teleport.SIZE:
                continue
            tile = cv2.cvtColor(atlas.original_crop(left, top, right, bottom), cv2.COLOR_BGR2GRAY)
            # 将观察图块中心和原图像素中心对齐，不能混用整数像素与像素边界。
            shift = .5+(side-1)/(2*scale)
            inverse = np.array([[1/scale, 0., u-left-shift], [0., 1/scale, v-top-shift]])
            ref = cv2.warpAffine(tile, inverse, (side, side), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
            scores = cv2.matchTemplate(ref, observed, cv2.TM_CCOEFF_NORMED)
            _, score, _, (px, py) = cv2.minMaxLoc(scores)
            if not (.62 <= score <= 1.001 and 0 < px < 2*search and 0 < py < 2*search):
                continue
            dx = px-search+_subpixel(scores[py, :], px)
            dy = py-search+_subpixel(scores[:, px], py)
            if _isolated(scores, px, py, max(6, round(.006*w))):
                yield a, b, dx, dy


def _fit_landmarks(frame, atlas, base, trace):
    h, w = frame.shape[:2]
    points = np.asarray(list(_landmarks(frame, atlas, base)), dtype=float)
    trace("tiles_"+str(len(points)))
    require(len(points) >= 5 and np.isfinite(points).all(), "配准外围图块不足")
    pos, delta = points[:, :2], points[:, 2:]
    # 相距较远的图块对估算统一比例，避免被某个遮挡处的局部峰拖偏。
    i, j = np.triu_indices(len(points), 1)
    p, d = pos[i]-pos[j], delta[i]-delta[j]
    lengths = np.sum(p*p, axis=1)
    wide = lengths > (.2*w)**2
    require(wide.sum() >= 3, "配准图块过于集中")
    initial = float(np.median(np.sum(p[wide]*d[wide], axis=1)/lengths[wide]))
    offsets = delta-initial*pos
    errors = np.linalg.norm(offsets-np.median(offsets, axis=0), axis=1)
    require(np.count_nonzero(errors > 2.)*4 <= len(points), "配准外围图块矛盾")
    pos, delta = pos[errors < 1.], delta[errors < 1.]
    require(len(pos) >= 5 and np.ptp(pos[:, 0]) >= .23*w and np.ptp(pos[:, 1]) >= .4*h,
            "配准有效图块范围不足")
    centered = pos-pos.mean(axis=0)
    k = float(np.sum(centered*(delta-delta.mean(axis=0)))/np.sum(centered**2))
    offset = (delta-k*pos).mean(axis=0)
    residual = float(np.linalg.norm(delta-k*pos-offset, axis=1).max())
    require(abs(k) <= .07 and residual <= 1., "配准缩放或残差异常")
    center = tuple(float(v) for v in np.asarray(base.center)+offset/base.scale)
    require(coordinate(center), "配准超出地图边界")
    return Placement(base.scale/(1.+k), center, base.score), k


@dataclass(frozen=True)
class Placement:
    scale: float
    center: tuple
    score: float

    @classmethod
    def resolve(cls, frame, atlas, approx, previous=None, *, scale=None):
        require(coordinate(approx) and not panel(frame), "地图中心或面板异常")
        if previous is not None:
            require(scale is None or scale == previous.scale, "两次配准比例矛盾")
            scale = previous.scale
        require(scale is None or (finite(scale) and scale > 0), "地图配准比例无效")
        result = teleport.register(frame, atlas, approx, None if scale is None else (scale,))
        require(result is not None, "同区底图配准未通过")
        require(scale is None or result[0] == scale, "地图配准比例变化")
        scale, center, score = result
        require(finite(scale, score) and coordinate(center) and scale > 0 and .52 <= score <= 1.001,
                "同区配准可信度不足")
        if previous is not None:
            require(previous.scale == scale and dist(previous.center, center)*scale <= 6, "地图配准不稳定")
        return cls(scale, center, score)

    def refine(self, frame, atlas, approx, *, trace=lambda label: None):
        """次峰和独立图块只能否决错误主峰，禁止根据外围图块大幅跳转。"""
        require(coordinate(approx) and coordinate(self.center) and finite(self.scale, self.score)
                and self.scale > 0 and .52 <= self.score <= 1.001, "配准初值无效")
        _unique_peak(frame, atlas, approx, self)
        proposal, drift = _fit_landmarks(frame, atlas, self, trace)
        if abs(drift) > .012:
            refined, _ = _fit_landmarks(frame, atlas, proposal, trace)
            require(.9975*proposal.scale <= refined.scale <= 1.0025*proposal.scale
                    and dist(proposal.center, refined.center)*proposal.scale <= 1.5, "配准细比例矛盾")
            proposal = refined
        require(dist(proposal.center, self.center)*max(proposal.scale, self.scale) <= 6.,
                "配准外围图块与主峰矛盾")
        return proposal

    def locate(self, point, size):
        w, h = size
        x, y = teleport.world_to_screen((point.x, point.y), self.center, self.scale, size)
        return x/w, y/h

    def action(self, frame, point):
        """仅给出地图内候选位置和下次配准预期。任何输入均由另一个已授权端口控制。"""
        h, w = frame.shape[:2]
        x, y = self.locate(point, (w, h))
        if selection_area(x, y):
            return "select", dict(x=x, y=y), None
        dx, dy = .48-x, .5-y
        factor = max(1., abs(dx)/.40, abs(dy)/.47)
        dx, dy = dx/factor, dy/factor
        start_x, start_y = teleport.drag_origin(frame, dx, dy)
        target = self.center[0]-dx*w/self.scale, self.center[1]-dy*h/self.scale
        require(coordinate(target), "候选超出本区地图")
        return "pan", dict(x1=start_x, y1=start_y, x2=start_x+dx, y2=start_y+dy, duration=.48), target


def arrived(before, now, clicked, wall, point, scale):
    require(before.valid is True and now.valid is True and before.mounted is False and now.mounted is False
            and now.region == point.region == before.region
            and type(before.generation) is int and type(now.generation) is int
            and now.generation > before.generation > 0 and finite(clicked, wall, before.frame, before.received,
                    now.frame, now.received, before.scale, now.scale, scale)
            and before.frame <= before.received <= clicked < now.frame <= now.received <= wall
            and 0 <= wall-now.frame <= .65 and before.scale == now.scale and abs(now.scale-scale) < 1e-6
            and scale > 0 and coordinate(now.xy) and coordinate(before.xy),
            "传送后未取得本次新代同区定位")
    target = point.x, point.y
    offset = dist(now.xy, target)*scale
    travel = dist(before.xy, now.xy)*scale
    require(dist(before.xy, target)*scale >= 25. and offset <= 15. and travel >= 10. and travel > offset,
            "未确认到达同区目标附近")
    return offset
