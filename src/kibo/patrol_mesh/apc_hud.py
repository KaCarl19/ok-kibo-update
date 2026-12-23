"""交叉核对 PC 端的动作提示和定位，不推断触地或高度。"""
from math import dist
import time

import cv2
import numpy as np

from apmap.bsm.mount import detect_flight_keycaps, detect_mount_state
from .apc_entry import snapshot
from .apc_flight import coordinate, finite, require


def foot_keycaps(frame):
    """字框外的亮点会拉宽 Q。仅在 Shift、Q、E 三个中心字形同时清晰时补充步行证据。"""
    from apmap.bsm.mount import KEYCAP_GAP, _keycap_span
    h, w = frame.shape[:2]
    if (h < 720 or w < h or detect_flight_keycaps(frame, h)
            or _keycap_span(frame, KEYCAP_GAP[0], w, h, KEYCAP_GAP[1]) > 0):
        return False
    row = round(h*.9685)
    radius = max(2, round(h*.003))
    kernel = np.ones((2*radius+1, 2*radius+1), np.uint8)
    side, top = round(h*.024), round(h*.015)
    for dx, low, high in ((.342, .021, .038), (.256, .007, .013), (.165, .004, .010)):
        center = round(w-h*dx)
        roi = frame[row-top:row+top, center-side:center+side]
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        mask = ((cv2.subtract(gray, cv2.erode(gray, kernel)) > 70)
                & (hsv[:, :, 2] > 185) & (hsv[:, :, 1] < 50)).astype(np.uint8)
        _, _, boxes, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        parts = [(x, x+width) for x, y, width, height, area in boxes[1:]
                 if .007 <= height/h <= .014 and abs((y+height/2-top)/h+.003) <= .003
                 and area >= .19*width*height and area >= .000011*h*h]
        if (dx == .342 and not 3 <= len(parts) <= 5) or (dx != .342 and len(parts) != 1):
            return False
        left = int(min(a for a, _ in parts))
        right = int(max(b for _, b in parts))
        if not low <= (right-left)/h <= high or abs((left+right)/2-side) > .003*h:
            return False
    return True


def classify(text, mounted, flight_keys):
    text = "".join(text.split())
    require(type(mounted) is bool and type(flight_keys) is bool, "骑乘状态缺失")
    require(not any(word in text for word in ("不可", "不能", "无法", "禁止", "失败", "教程", "说明", "设置")),
            "动作提示被遮挡或不可用")
    wheel = "骑乘轮盘" in text or "开启骑乘" in text
    leave = "退出骑乘" in text
    rise, drop = "提升高度" in text, "降低高度" in text
    takeoff = "起飞" in text
    if not mounted:
        require(wheel and not (leave or rise or drop or takeoff or flight_keys), "步行提示缺失或冲突")
        return "步行提示"
    require(not wheel, "骑乘提示冲突")
    if flight_keys:
        require(drop and not takeoff, "飞行提示缺失或冲突")
        return "升降提示" if rise else "下降提示"
    require(leave and not (rise or drop) and (not takeoff or "双击" in text), "骑乘提示缺失或冲突")
    return "起飞提示" if takeoff else "仅退出骑乘"


def checked_window(client, session, stopped):
    require(not stopped(), "定位会话已变化")
    info = client.call("window_info")
    require(isinstance(info, dict) and type(info.get("session")) is int and info["session"] == session
            and info.get("exists") is True and info.get("foreground") is True
            and all(type(info.get(key)) is int and info[key] > 0 for key in ("hwnd", "width", "height"))
            and not stopped(), "子会话游戏窗口不可用")
    return info["hwnd"], info["width"], info["height"]


def read_hint(frame, window, recognize):
    _, width, height = window
    require(isinstance(frame, np.ndarray) and frame.dtype == np.uint8
            and frame.shape == (height, width, 3), "动作栏画面无效")
    state = detect_mount_state(frame)
    require(state is not None or foot_keycaps(frame), "技能栏按键不可见")
    text = recognize(frame[int(height*.46):, int(width*.70):])
    if state is None:
        return classify(text, False, False), False
    return classify(text, state.mounted, detect_flight_keycaps(frame, height)), state.mounted


def sample_hud(service, anchor, client, session, window, stopped, recognize, sleep, clock=time.time):
    def guard():
        require(checked_window(client, session, stopped) == window, "核对期间窗口或尺寸变化")

    previous = anchor
    last_started = None
    labels = []
    require(anchor.valid is True and type(anchor.generation) is int and anchor.generation > 0
            and type(anchor.mounted) is bool and coordinate(anchor.xy)
            and finite(anchor.frame, anchor.received, anchor.scale) and anchor.scale > 0
            and 0 < anchor.frame <= anchor.received, "缺少有效的静止定位")
    for attempt in range(24):
        if attempt:
            sleep(.18)
        guard()
        started = clock()
        require(last_started is None or 0 < started-last_started <= .65, "动作采样时钟异常或中断")
        last_started = started
        frame = client.frame()
        guard()
        label, mounted = read_hint(frame, window, recognize)
        guard()
        current = snapshot(service)
        now = clock()
        require(current.valid is True and type(current.generation) is int and current.generation == anchor.generation
                and current.region == anchor.region
                and current.mounted is anchor.mounted and mounted is anchor.mounted and current.scale == anchor.scale
                and coordinate(current.xy) and dist(current.xy, anchor.xy)*anchor.scale <= 1.5
                and finite(current.frame, current.received, started, now) and anchor.frame <= started <= now
                and 0 <= now-started <= .65 and 0 <= now-current.frame <= .65
                and current.frame <= current.received <= now and 0 <= current.frame-previous.frame <= .65
                and not stopped(), "动作栏与定位不一致或已过期")
        if current.frame == previous.frame:
            require(current == previous and (not labels or labels[-1] == label), "同帧状态冲突")
            continue
        require(current.received > previous.received, "定位接收时间倒序")
        previous = current
        labels.append(label)
        if len(labels) == 8:
            return labels[0] if len(set(labels)) == 1 else "动作提示不稳定"
    require(False, "未获得八次独立定位对应的动作提示")
