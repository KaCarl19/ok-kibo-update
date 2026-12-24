"""护栏：要动手的事先过这里，过不了就用一句话说清为什么。只判断，不截图、不按键。

action 管「传送、打群落」这类高层动作，press 管真正要发的一个键或一次点击（给以后的统一输入出口用），返回空串才放行。
拿不准一律当「不许」：没给的情况、没看清的画面、没勾的开关，都不放行；只有「停下」什么时候都放行。
要记事的只有两个：Pace 数频率，Asks 记要用户点头的事。约定见 docs/spec/channel.md。
"""
from __future__ import annotations

import json
import time
from collections import deque
from dataclasses import dataclass, replace
from threading import Lock

from src.kibo import ai_control
from src.kibo.channel import pages

RISK, PAID = "我已了解键鼠模拟的封号风险", "允许操作氪金内容"     # AIControlTask 里的设置名
STOP = "stop"
# 从头做到尾的整件事：自己开游戏、走到该去的那一屏，每一下之前都看画面、查付费页
WHOLE = frozenset(("follow_route", "look_over", "go_to", "pick_egg", "hunt_species", "set_difficulty"))
ANSWER = "hunt_answer"      # 把用户的回话交给正在打的那一趟。它停下来问，往往正是因为画面不对，所以认不出停在哪一屏也能回
COVERED = {ANSWER: "hunt_species"}      # 让 AI 打群落点过头的，替用户回话不用再点
NEVER, FIRST, ALWAYS = "不用确认", "第一次要确认", "每次都要确认"
ACTIONS, PRESSES, CALLS = (12, 60.), (20, 1.), (120, 60.)      # 几秒里最多几次：高层动作；按键和点击；所有工具合起来
ASK_S = 300.                # 用户点的「同意」「不同意」管这么久，提出来没人理的也只等这么久
ASKS_MOST = 10              # 同时最多排这么多件，免得一个乱来的模型把列表塞满


@dataclass(frozen=True)
class Now:
    """软件给的此刻情况。没填的都按最保守的算：没勾、用户正在玩、没看到画面。"""
    consent: bool = False               # 用户勾了风险确认（RISK）
    playing: bool = True                # 用户正在玩
    look: pages.Look | None = None      # 刚看到的画面
    paid_ok: bool = False               # 开发者选项 PAID。只对 press 有用，高层动作不看它


class Pace:
    """一段时间里最多几次。"""

    def __init__(self, most, seconds, clock=time.monotonic):
        self.most, self.seconds, self._clock = most, seconds, clock
        self._times, self._lock = deque(), Lock()

    def take(self):
        """占一次。满了返回还要等多久，不占。"""
        with self._lock:
            now = self._clock()
            while self._times and now - self._times[0] >= self.seconds:
                self._times.popleft()
            if len(self._times) < self.most:
                self._times.append(now)
                return ""
            return f"太快了，{self.seconds:.0f} 秒里最多 {self.most} 次，过 {max(1, round(self.seconds - now + self._times[0]))} 秒再来。"


def _user(now):
    """用户那边让不让动。"""
    if now.consent is not True:
        return f"用户还没有在软件里勾选「{RISK}」，不能动手。只能由用户自己勾。"
    if now.playing is not False or now.look is not None and now.look.user:
        return "用户正在玩，先不动。等用户说可以了再来。"
    if now.look is not None and not now.look.lang:
        return "还没认出游戏是不是国服，先不动。画面上多半没什么字，过几秒再试。"
    if now.look is not None and now.look.lang != "zh-CN":
        return "只有国服简体中文能动手：别的客户端的付费画面还没核实过。"
    return ""


def action(name, now, pace):
    """这个高层动作现在能不能开始。"""
    if name == STOP:
        return ""
    if why := _user(now):
        return why
    seen = pages.recognise(now.look) if now.look is not None else None
    if seen is not None and seen.scene == "paid":
        return f"游戏停在付费画面（看到「{seen.words[0]}」），软件不碰。请用户自己关掉，回到大世界再来。"
    if name not in WHOLE and name != ANSWER:
        if seen is None:
            return "看不到游戏画面，先不动。"
        if seen.scene == "unknown":
            return "认不出游戏停在哪一屏，先不动。可能在加载，过几秒再试；还不行就请用户看一眼。"
    return pace.take()


def press(now, pace, boxes, size, *, key="", point=None):
    """这个键、这一下点击能不能发。boxes 是整屏的识字结果，size 是画面宽高，point 是窗口里的位置（0–1）。"""
    key = str(key).strip().lower()
    if bool(key) == (point is not None) and not key.startswith("mouse_"):
        raise ValueError("一次只问一样：要么一个键，要么点一个位置")       # 付费画面上放行 Esc，不能让它捎带一次点击
    if why := _user(now):
        return why
    if point is not None and not _inside(point):
        return "点的位置在游戏窗口外面，不点。"
    if now.look is None:
        return "看不到游戏画面，先不动。"
    if now.paid_ok is not True:
        if key in ai_control.PAID_KEYS:
            return "这个键会打开付费页面，不按。"
        seen, spot = pages.recognise(replace(now.look, words=pages.read(boxes, *size))), point and (point[0] * size[0], point[1] * size[1])
        if seen.hot:
            return "用户像是正在付款或验证，一个键都不发。"
        if seen.scene == "paid" and key != "esc":
            return f"游戏停在付费画面（看到「{seen.words[0]}」），只能按 Esc 离开。"
        if seen.scene == "unknown" and key != "esc":
            return "认不出游戏停在哪一屏，只能按 Esc 试着离开。"
        op = "click" if not key else "down" if key.startswith("mouse_") else "key"
        try:
            ai_control.guard(op, {"key": key}, boxes, size[0], spot, size[1], known=True)       # 上面两句已经挡掉付费画面和认不出的
        except ValueError as error:
            return f"{error}，不动手。"
    return pace.take()


def _inside(point):
    return (isinstance(point, (tuple, list)) and len(point) == 2
            and all(type(v) in (int, float) and 0 <= v <= 1 for v in point))


@dataclass(frozen=True)
class Ask:
    """等用户点的一件事。界面照着它写清楚要做什么。"""
    id: int
    tool: str
    title: str
    args: dict
    rule: str
    at: float


class Asks:
    """要用户点头的事。AI 只能把事情排进来（need）；approve、refuse 只给软件界面调，两个服务都没有这个入口。"""

    def __init__(self, known=(), clock=time.time):
        self.known = set(known)         # 「第一次要确认」里已经点过的动作名。界面负责存，下次启动传回来
        self._rows, self._last = {}, 0  # 动作名（「每次都要确认」的加上参数）→ [Ask, 同意没有, 什么时候点的]
        self._clock, self._lock = clock, Lock()

    def _tidy(self):
        now = self._clock()
        self._rows = {key: row for key, row in self._rows.items() if now - row[2] < ASK_S}

    def waiting(self):
        """还在等用户点的，先提的在前。"""
        with self._lock:
            self._tidy()
            return [ask for ask, said, _ in self._rows.values() if said is None]

    def approve(self, id):
        """用户点了同意。返回 False 说明这件事已经过期或者不存在。"""
        return self._answer(id, True)

    def refuse(self, id):
        """用户点了不同意。刚点过同意、还没做的，也能这样收回。"""
        return self._answer(id, False)

    def _answer(self, id, yes):
        with self._lock:
            self._tidy()
            open_to = (None,) if yes else (None, True)
            row = next((row for row in self._rows.values() if row[0].id == id and row[1] in open_to), None)
            if row is None:
                return False
            row[1:] = yes, self._clock()
            if row[0].rule == FIRST:
                (self.known.add if yes else self.known.discard)(row[0].tool)
            return True

    def forget(self):
        """点过同意、还没用掉的作废。用户是冲着当时那一幕点的：叫停过、去做了别的，眼前就不一样了。"""
        with self._lock:
            self._drop()

    def _drop(self):
        self._rows = {key: row for key, row in self._rows.items() if row[1] is not True}

    def need(self, tool, args):
        """这一次要不要等用户点头。返回空串就可以做；「每次都要确认」的同意用一次就没了，而且只管一模一样的参数。"""
        if tool.name == ANSWER and str(args.get("answer", "")).strip(" 「」『』“”。") == "暂停":
            return ""                                           # 用户自己开的那一趟也一样：停手总该放行
        key = tool.name, json.dumps(args, ensure_ascii=False, sort_keys=True) if tool.confirm == ALWAYS else ""
        with self._lock:
            self._tidy()
            _, said, _ = self._rows.get(key, (None, "没提过", None))
            agreed = tool.name in self.known or COVERED.get(tool.name, tool.name) in self.known
            if tool.confirm == NEVER or tool.confirm == FIRST and agreed or tool.confirm == ALWAYS and said is True:
                self._drop()
                return ""
            if said is False:
                return "用户没同意这件事。别再提了，换一件做，或者问用户想怎么办。"
            if said is None:
                return "还在等用户在软件里点确认。告诉用户一声就行，别反复调。"
            # 走到这里 said 还是 True 的：点过同意，又在「我同意过的事」里收回了，重新问
            if sum(row[1] is None for row in self._rows.values()) >= ASKS_MOST:
                return "等用户点确认的事太多了，先请用户处理完。"
            self._last += 1
            now = self._clock()
            self._rows[key] = [Ask(self._last, tool.name, tool.title, dict(args), tool.confirm, now), None, now]
        return "这件事要用户自己在软件里点确认，已经替你提上去了。先跟用户说清楚要做什么，等他点完，再用同样的参数调一次。"
