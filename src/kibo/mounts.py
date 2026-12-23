"""骑乘轮盘的离线布局、画面判断与每格飞行参数。这里不发送输入。"""
import json
import hashlib
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import cv2
import numpy as np


ROOT = Path("user_data/mounts")
DIRECTIONS = ("上", "右上", "右", "右下", "下", "左下", "左", "左上")
CENTRES = .5393, .48        # 轮盘中心在画面多高。2026-12 中旬游戏改版，整个往下挪了 64 像素（1080p），页签没动；两种都认
USE = "使用坐骑格"
BATCH = "逐只坐骑标定(调试)"
SLOTS = "标定坐骑格(逗号分隔方向，空=全部橙色格)"
METHOD = "轮盘选择方式"
AUTO, MOVE, CLICK = "先指向，失败后点击", "仅指向", "仅点击"
NONE = "不切换"
AUTOMATIC = "自动"
CAPABILITIES = {"地面": "能跑能飞", "空中": "只能飞", "陆行": "只能跑"}


class Unconfirmed(RuntimeError):
    """未取得换乘证据，本次不能写入参数。"""


@dataclass
class WheelReference:
    icons: dict
    shape: tuple
    x: int
    y: int
    label: np.ndarray

    @classmethod
    def capture(cls, frame, icons, box):
        x, y = max(0, int(box.x)), max(0, int(box.y))
        label = frame[y:y+int(box.height), x:x+int(box.width), :3].copy()
        if not label.size or label.std() < 8:
            raise ValueError("轮盘界面文字不清晰")
        return cls(icons, frame.shape[:2], x, y, label)

    def visible(self, frame):
        if frame.shape[:2] != self.shape:
            return False
        h, w = self.label.shape[:2]
        crop = frame[self.y:self.y+h, self.x:self.x+w, :3]
        return cv2.matchTemplate(crop, self.label, cv2.TM_CCOEFF_NORMED)[0,0] >= .80
SUMMON, LEVEL = "长按空格时长(秒)", "视角放平(像素)"
UP, DOWN, GAP = "爬升速度(米/秒)", "下降速度(米/秒)", "双击起飞间隔(秒)"
DEFAULTS = {SUMMON: 1.5, LEVEL: 1040, UP: 8., DOWN: 8., GAP: .5}  # 视角放平取开发实测值


@dataclass(frozen=True)
class Slot:
    direction: str
    x: float
    y: float
    orange: bool
    ground: bool = True  # 右上角绿色（陆地）徽章；绿+橙 = 能跑能飞，只有橙 = 只能飞

    def delta(self, width, height):
        return round((self.x - .5) * width), round((self.y - .5) * height)


def load_wheel(root):
    data = json.loads((root / "wheel.json").read_text(encoding="utf-8-sig"))
    slots = {}
    for row in data["slots"]:
        name, x, y = row["dir"], row["x"], row["y"]
        if name not in DIRECTIONS or name in slots:
            raise ValueError("轮盘方向重复或无效")
        angle = math.radians(45 * DIRECTIONS.index(name))
        # 仅允许截图中八个头像范围；错位数据不能把点击引向编辑、标签或加号。
        if not (abs(x - (.5 + .125*math.sin(angle))) < .021
                and min(abs(y - (centre - .211*math.cos(angle))) for centre in CENTRES) < .03):
            raise ValueError(f"坐骑格「{name}」不在轮盘对应方向")
        slots[name] = Slot(name, x, y, "橙" in row["badges"], "绿" in row["badges"])
    name = Path(str(data.get("image", "wheel.png"))).name  # 只接受同目录文件名
    file = root / name
    ref = cv2.imdecode(np.frombuffer(file.read_bytes(), np.uint8), cv2.IMREAD_GRAYSCALE)
    if ref is None or list(ref.shape[::-1]) != data["screen"] or len(slots) < 2:
        raise ValueError("轮盘参考截图与布局不符")
    return slots, ref


def calibration_slots(slots, text):
    names = ([s.strip() for s in text.replace("，", ",").split(",")]
             if text.strip() else [d for d in DIRECTIONS if d in slots and slots[d].orange])
    if not names or any(d not in slots for d in names):
        raise ValueError("标定列表没有可用坐骑格，或包含未配置的方向")
    return list(dict.fromkeys(names))


def methods(mode):
    if mode == AUTO:
        return MOVE, CLICK
    if mode in (MOVE, CLICK):
        return mode, mode  # HUD 短暂遮挡时，限定方式也允许重试一次
    raise ValueError("未知的轮盘选择方式")


def matches_wheel(frame, reference, slots, target):
    """新帧必须同时匹配目标头像和其他轮盘头像，空格/载具/其他界面不点击。"""
    if frame is None or not frame.size or not target.orange:
        return False
    if isinstance(reference, WheelReference):
        if not reference.visible(frame):
            return False
        current = live_icon(frame, target)
        return current is not None and icon_distance(current, reference.icons[target.direction]) <= .027
    rh, rw = reference.shape
    h, w = frame.shape[:2]
    if abs(w/h / (rw/rh) - 1) > .02:
        return False
    gray = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (rw, rh))
    def matches(slot):
        x, y, r = round(slot.x*rw), round(slot.y*rh), round(.022*rh)
        a = reference[y-r:y+r, x-r:x+r]
        b = gray[y-r:y+r, x-r:x+r]
        return min(a.std(), b.std()) > 8 and cv2.matchTemplate(b, a, cv2.TM_CCOEFF_NORMED)[0, 0] >= .76
    return matches(target) and any(matches(s) for s in slots.values() if s != target)


def live_slots(frame):
    # 轮盘以屏高为尺度居中。只识别安全头像区右上角的小橙色能力徽章。
    h, w = frame.shape[:2]
    points = ((0,-.21),(.157,-.17),(.22,0),(.157,.15),(0,.21),
              (-.157,.15),(-.22,0),(-.157,-.17))

    def around(centre):
        slots, icons = {}, {}
        for name, (dx, dy) in zip(DIRECTIONS, points):
            slot = Slot(name, .5 + dx*h/w, centre + dy, True)
            icon = live_icon(frame, slot)
            if icon is not None:
                slots[name] = Slot(slot.direction, slot.x, slot.y, True, ground_badge(frame, slot))
                icons[name] = icon
        return slots, icons
    return max(map(around, CENTRES), key=lambda found: len(found[1]))


def wheel_open(frame):
    """骑乘轮盘是否开着：顶部「坐骑 | 载具」页签 + 至少一个格位上有橙色飞行徽章。
    只看徽章会把城里的橙色灯火当成轮盘（2026-12-10 弗利斯城邦：误按 Esc 打开了主菜单，之后传送全失败）。"""
    if frame is None or not getattr(frame, "size", 0):
        return False
    return wheel_tabs(frame) and len(live_slots(frame)[1]) >= 1


def wheel_tabs(frame):
    """轮盘顶部的页签条：选中的一侧是亮白圆角条，另一侧是暗色。按屏高居中量（1080p 实测选中侧 89% 白、另一侧 4%）。"""
    h, w = frame.shape[:2]
    cx = w / 2

    def white(top, bottom, left, right):
        roi = frame[round(top*h):round(bottom*h), max(0, round(cx+left*h)):round(cx+right*h), :3]
        if not roi.size:
            return 0.0
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        return float(((hsv[..., 2] > 215) & (hsv[..., 1] < 40)).mean())

    left, right = white(.143, .165, -.20, -.05), white(.143, .165, .05, .20)
    # 页签条上下边缘分明：上方、下方都不能是一片亮白（云、雪地）
    above, below = white(.105, .122, -.20, .20), white(.180, .195, -.20, .20)
    return max(left, right) > .6 and min(left, right) < .25 and above < .3 and below < .3


def ground_badge(frame, slot):
    """头像右上角的绿色陆地徽章（在橙色飞行徽章上方）。主人 2026-12-10：要用的坐骑是绿+橙两个都有的。
    按开发号轮盘截图量的：绿色条纹约 0.016h 宽，分成几段，合计 ≥ 约 60 像素（1080p）。"""
    h, w = frame.shape[:2]
    x, y = round(w*slot.x), round(h*slot.y)
    top, bottom = y - round(.085*h), y - round(.030*h)
    left, right = x + round(.030*h), x + round(.075*h)
    if top < 0 or left < 0 or right >= w:
        return False
    hsv = cv2.cvtColor(frame[top:bottom, left:right, :3], cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (40,120,120), (85,255,255))
    ys, xs = np.nonzero(mask)
    if len(xs) < 60 * (h/1080)**2:
        return False
    # 必须是一块小徽章，不能是一大片绿草
    return bool(np.ptp(xs) <= .024*h and np.ptp(ys) <= .024*h)


def live_icon(frame, slot):
    h, w = frame.shape[:2]
    x, y = round(w*slot.x), round(h*slot.y)
    r = round(.024*h)
    if r < 3 or x-.08*h < 0 or x+.08*h >= w or y-.08*h < 0 or y+r >= h:
        return None
    badge = frame[y-round(.073*h):y-round(.010*h), x+round(.032*h):x+round(.078*h), :3]
    hsv = cv2.cvtColor(badge, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (4,140,160), (26,255,255))
    stats = cv2.connectedComponentsWithStats(mask)[2][1:]
    if not any(.010*h <= bw <= .020*h and .010*h <= bh <= .020*h
               and .17 <= area/(bw*bh) <= .65 for _,_,bw,bh,area in stats):
        return None
    portrait = cv2.resize(frame[y-r:y+r,x-r:x+r,:3], (32,32), interpolation=cv2.INTER_AREA)
    if cv2.cvtColor(portrait, cv2.COLOR_BGR2GRAY).std() < 9:
        return None
    return portrait.tobytes().hex()


def icon_distance(left, right):
    # 留出少量格心偏移；颜色和空间分布都参与比较。
    a, b = (np.frombuffer(bytes.fromhex(s), np.uint8).reshape(32,32,3) for s in (left,right))
    template = a[6:-6,6:-6]
    _, _, (x,y), _ = cv2.minMaxLoc(cv2.matchTemplate(b, template, cv2.TM_SQDIFF))
    diff = cv2.absdiff(template, b[y:y+20,x:x+20]).max(axis=2)
    local = cv2.blur(diff.astype(np.float32), (4,4)).max()
    return float((diff.mean() + np.percentile(diff,95) + local) / 765)


def profile_key(icon):
    return "icon-" + hashlib.sha256(bytes.fromhex(icon)).hexdigest()


def profile_order(icons, saved, ground=None):
    """ground：允许的方向（一般是带绿色陆地徽章的格；没有时调用方传只能飞的格）；不在里面的跳过。"""
    result = []
    for slot, icon in icons.items():
        if ground is not None and slot not in ground:
            continue
        scores = sorted((icon_distance(icon,row["图标"]),key) for key,row in saved.items()
                        if key.startswith("icon-") and row.get("图标"))
        key = None
        if scores and scores[0][0] <= .027 and (len(scores)==1 or scores[1][0]-scores[0][0] >= .035):
            if all(other == slot or icon_distance(icon,value) >= .062 for other,value in icons.items()):
                key = scores[0][1]
        row = saved.get(key, {})
        ability = row.get("能力")
        if ability == "只能跑":
            continue
        verified = ability in ("能跑能飞","只能飞") and bool(row.get("calibration", {}).get("fit"))
        if ability == "只能飞":
            verified = verified and row.get("贴地验证次数",0) >= 2
        priority = (0 if ability == "能跑能飞" else 1) if verified else 2
        result.append((priority,slot,key if verified else None))
    return sorted(result, key=lambda item:item[0])


def highlighted(frame):
    """在头像内侧比较八个扇区的光锥。没有明显亮区则不猜方向。"""
    if frame is None or not frame.size:
        return None
    h, w = frame.shape[:2]
    radius = np.linspace(.111, .136, 8)[:, None] * h

    def around(centre):
        scores = []
        for i in range(8):
            angle = np.deg2rad(i * 45 + np.arange(-10, 11, 2))
            x = np.rint(w*.5 + radius*np.sin(angle)).astype(int)
            y = np.rint(h*centre - radius*np.cos(angle)).astype(int)
            scores.append(float(np.median(frame[y, x, :3].mean(axis=2))))
        best, second = sorted(scores, reverse=True)[:2]
        return best - second, best, DIRECTIONS[scores.index(best)]
    gap, best, name = max(map(around, CENTRES))
    return name if best >= 115 and gap >= 25 else None


def flight_hud(text, *, allow_short=False):
    """只根据同帧按键提示分类。路线已确认骑乘时才接受简短的起飞或升降提示。"""
    text = "".join(text.split()).lower()
    height = "提升高度" in text or "降低高度" in text
    vertical = "上升" in text or "下降" in text
    if "起飞" in text:
        # OCR 可能将禁飞提示和骑乘按键拼在一起，或在过渡时同时读到空中与地面提示。
        if height or vertical or any(s in text for s in (
                "不能", "无法", "不可", "禁止", "不允许", "不支持", "未能", "失败",
                "できません", "できない")):
            return None
        if "双击" in text or allow_short and text == "起飞":
            return "地面"
        return None
    if height or allow_short and vertical:
        return "空中"
    if "退出骑乘" in text and any(s in text for s in ("跳跃", "奔跑", "疾跑")):
        return "陆行"
    if "退出骑乘" in text:
        # 已上坐骑但坐骑还在出现（2026-12-10 实测约 1–2 秒后才显示「起飞 双击 Space」），不是步行。Claude
        return "上马中"
    if "骑乘轮盘" in text or "开启骑乘" in text:
        return "步行"
    return None


def read_params(root):
    file = root / "params.json"
    if not file.exists():
        return {}
    try:
        data = json.loads(file.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict) and all(isinstance(row, dict) for row in data.values()):
            return data
    except ValueError:
        pass
    kept = file.with_name(f"params.broken-{uuid4().hex[:8]}.json")
    logging.getLogger(__name__).warning("坐骑量过的数读不出来，收到 %s，重新量", kept.name)
    file.replace(kept)
    return {}


def effective(config, row):
    result = {k: (row.get(k) if row.get(k) is not None else config.get(k, v)) for k, v in DEFAULTS.items()}
    for k, value in result.items():
        if (type(value) not in (int, float) or not math.isfinite(value)
                or value < 0 or (value == 0 and k != LEVEL)):
            raise ValueError(f"坐骑参数「{k}」无效")
    if not (2 <= result[UP] <= 30 and 2 <= result[DOWN] <= 30):
        raise ValueError("坐骑升降速度超出合理范围（2–30 米/秒）")
    if result[GAP] > 2 or result[SUMMON] > 10 or result[LEVEL] > 6000:
        raise ValueError("坐骑按键时长或放平像素超过可用范围")
    return result


def save_params(root, direction, updates):
    data = read_params(root)
    data[direction] = {**data.get(direction, {}), **updates}
    path = root / "params.json"
    tmp = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
