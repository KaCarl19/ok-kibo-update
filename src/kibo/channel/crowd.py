"""弗利斯城里的「单人模式 / 多人模式」：看现在是哪一种，切成单人。

多人模式下城里不让骑坐骑、不让用星结卡，飞进去当场被放下来，游戏说「联机模式下，当前区域禁止使用坐骑」；单人模式照飞。
人在城里，小地图右边有个圆钮：多人的旁边写着「当前线路： 8」，单人的是一个小人。出了城没有这个钮，看不出是哪一种。
按住 Alt 露出鼠标点它，出来「模式选择」：左边单人、右边多人，选中的那张是彩色的，另一张是线稿；点「确认」，一秒就换好，不用加载。
2026-12-30 实机站着、飞着各切过一回，来回都行。

和 tier.py 一样是一步一步的状态机：每次给它看一眼，它说接下来点哪里；自己不截图、不发输入。只认国服的字。约定见 docs/spec/city-mode.md。
"""
from __future__ import annotations

from collections import Counter
from functools import lru_cache, partial
from pathlib import Path

import cv2
import numpy as np

from src.kibo.channel import scenes as s
from src.kibo.channel.navigate import BUSY, NO_PICTURE, STALE_S
from src.kibo.channel.pages import recognise, within
from src.kibo.channel.tier import Done, Rest, Tap

ALONE, CROWD = "alone", "crowd"
PICKED_ALONE, PICKED_CROWD = "page:alone", "page:crowd"           # 「模式选择」开着，选中的是哪一张
LABEL_ZONE = (.15, .015, .27, .075)     # 「当前线路： 8」，真图在 (.197, .044)
DISC = (.130, .010, .176, .080)         # 圆钮在这一块里找，真图圆心在 (.152, .044)
BUTTON, CARD, SURE = (.152, .044), (.36, .45), (.5, .84)            # 圆钮、单人那张卡、「确认」。实机点的就是这三处
CARDS = (.28, .25, .44, .60), (.56, .25, .72, .60)                 # 两张卡上画画的地方
TOLD = 1.25                             # 彩色的那张比线稿的鲜艳这么多倍才算选中。真图上是 1.5 和 1.7 倍
STEADY = .8                             # 圆钮连同旁边的字，和刚才认字的那张像到这个程度，才算还在那里
LOOK_LIKE = .72                         # 小人图标像到这个程度才算。真图 .99，多人那个圆钮、别处的画面都不到 .5
SAME, OTHER, TRIES = 2, 4, 3            # 连着几眼一样才算数；连着几眼都不在该在的画面才停；同一步最多点几次
WAIT_S, LOST_S = 4., 12.                # 点下去以后最多等这么久；一直看不清，这么久就停
OPEN, PICK, CONFIRM = "点左上角的模式按钮", "选单人模式", "点「确认」"
PICTURE = Path(__file__).resolve().parents[3] / "assets" / "images" / "mode_alone.png"


@lru_cache(maxsize=1)
def _person():
    data = np.fromfile(PICTURE, np.uint8) if PICTURE.is_file() else np.empty(0, np.uint8)
    return cv2.imdecode(data, cv2.IMREAD_GRAYSCALE) if data.size else None


def _cut(frame, zone):
    h, w = frame.shape[:2]
    x, y, right, bottom = (round(v * size) for v, size in zip(zone, (w, h, w, h)))
    return cv2.cvtColor(frame[y:bottom, x:right, :3], cv2.COLOR_BGR2GRAY)


def _there(before, now) -> bool:
    """认完字、点下去以前再看一眼：圆钮和旁边的字还在老地方。认字要半秒多，这中间可能打起来了、弹出了别的画面。"""
    zone = (*DISC[:2], *LABEL_ZONE[2:])
    return before.shape == now.shape and float(cv2.matchTemplate(_cut(now, zone), _cut(before, zone), cv2.TM_CCOEFF_NORMED)[0, 0]) >= STEADY


def _alone(frame) -> bool:
    """左上角是不是那个小人。"""
    person, h = _person(), frame.shape[0]
    if person is None:
        return False
    part = _cut(frame, DISC)
    part = cv2.resize(part, None, fx=1080 / h, fy=1080 / h, interpolation=cv2.INTER_AREA if h > 1080 else cv2.INTER_LINEAR)
    return min(part.shape) >= max(person.shape) and float(cv2.matchTemplate(part, person, cv2.TM_CCOEFF_NORMED).max()) >= LOOK_LIKE


def mode(look, frame) -> str:
    """大世界里现在是哪一种，看不出（不在城里、那个钮被挡着）是空串。"""
    if "线路" in "".join(within(look, LABEL_ZONE)):
        return CROWD
    return ALONE if frame is not None and _alone(frame) else ""


def picked(frame) -> str:
    """「模式选择」里选中的是哪一张，看不清是空串。"""
    h, w = frame.shape[:2]
    left, right = (float(cv2.cvtColor(frame[round(y * h):round(bottom * h), round(x * w):round(end * w), :3], cv2.COLOR_BGR2HSV)[..., 1].mean())
                   for x, y, end, bottom in CARDS)
    return PICKED_ALONE if left > right * TOLD else PICKED_CROWD if right > left * TOLD else ""


class Alone:
    """切成单人模式。value 是真的换了没有（本来就是单人的是假）。note：foreign 外服，unseen 看不出是哪一种（人不在城里），stuck 点了没用。"""

    def __init__(self, *, log=lambda row: None):
        self.log, self.tries, self.end, self.changed, self.doing = log, Counter(), None, False, ""
        self._last = self._since = self._sent = None          # 上一眼；从什么时候起一直没看清；(哪一步, 那时在哪, 等到几时)
        self._here, self._same = "", 0

    def step(self, look, frame, now):
        if self.end is None:
            move = self._step(look, frame, now)
            if isinstance(move, Done):
                self.end = move
            return move
        return self.end

    def _step(self, look, frame, now):
        if self._since is None:
            self._since = now
        if look is not None:
            self._last = look, frame, now
        elif self._last is None or now - self._last[2] > STALE_S:
            return Rest() if now - self._since <= STALE_S else self._stop("", NO_PICTURE)
        look, frame, _ = self._last                             # 没有新画面就是没变
        if look.user:
            return self._stop("", BUSY)
        if look.lang and look.lang != "zh-CN":
            return self._stop("foreign", "软件还认不准外服的画面，没有动游戏。")
        here = self._where(look, frame)
        self._same, self._here = self._same + 1 if here == self._here else 1, here
        if here == "other" and self._same >= OTHER:
            return self._stop("", f"{s.SCENES[recognise(look).scene].head}，没有切成单人模式。")
        if here in ("", "other") or self._same < SAME:
            return Rest() if now - self._since <= LOST_S else self._stop("unseen", "左上角没看到单人、多人模式的按钮。")
        self._since = now
        if here == ALONE:
            return Done(True, self.changed)
        if self._sent and here == self._sent[1] and now < self._sent[2]:
            return Rest()                                       # 刚点下去，还没见效
        step, at, holding = {CROWD: (OPEN, BUTTON, True), PICKED_CROWD: (PICK, CARD, False), PICKED_ALONE: (CONFIRM, SURE, False)}[here]
        if self.tries[step] >= TRIES:
            return self._stop("stuck", f"{step}试了 {TRIES} 次都不行，没有切成单人模式。")
        self.tries[step] += 1
        self.changed |= step == CONFIRM
        self.doing, self._sent = step, (step, here, now + WAIT_S)
        self.log(dict(event="city_mode", step=step, nth=self.tries[step]))
        return Tap(*at, step, loose=holding, still=partial(_there, frame) if holding else None)

    def _where(self, look, frame):
        scene = recognise(look).scene
        if scene == "play_mode":
            return picked(frame) if frame is not None else ""
        if scene in s.WORLD:
            return mode(look, frame)
        return "" if scene in ("unknown", "loading") else "other"

    def _stop(self, note, message):
        return Done(False, None, note, message)
