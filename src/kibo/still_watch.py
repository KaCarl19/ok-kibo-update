"""按着键，画面却停住了：人已经碰到东西。只读画面，不发按键。

2026-12-22 标定飞行（2112 帧，六次降到地面）量到的：升降时左右两侧的景物每 0.25 秒移动 15–60 像素；
碰到平地后镜头要 0.6–0.9 秒才停稳，之后不到 1 像素。速度读数这时仍显示全速，不能拿来判断。
落在坡上会一直顺着坡往下滑，画面不会停，所以没认出「停住」不等于没碰到。
"""
from __future__ import annotations

from collections import deque

from src.kibo.descent_stall import DescentStall

GAP_S = .25              # 和这么久之前的画面比
STILL_PX = 1.2           # 移动不到这么多像素算停住
MOVING_PX = 5.           # 先看到过这么大的移动，才谈得上「停下来」
SLOWED = .25             # 比刚才慢到这个比例以下也算停住：镜头是慢慢停稳的
RECENT_S = 1.5
SETTLE_S = .75           # 碰到地面以后镜头大约过这么久才停稳：真正碰到的时刻要往前推这么多


class StillWatch:
    def __init__(self, shift=None, slowed=SLOWED):
        """shift(旧灰度图, 新灰度图) 返回移动了多少像素，看不出来返回 None；测试时可以换掉。
        slowed=0：只认真的停住。往前飞时用：刚停下来升完重新起步，画面比刚才慢得多，但没有停。"""
        self._tool, self._slowed = DescentStall(), slowed
        self._shift = shift or self._tool.shift
        self._frames = deque()
        self._recent = deque()
        self.since = None        # 从什么时候开始停住的
        self.stopped = False     # 是真停死了，不只是比刚才慢得多
        self.moved = False       # 看到过明显的移动
        self.shift = None        # 最近一次量到移动了多少像素（每 0.25 秒），写进记录里事后好查

    def feed(self, frame, now):
        """喂一帧，返回画面已经停住多少秒；还在动返回 0，这一帧看不出来返回 None。"""
        self.shift = None
        if frame is None:
            return None
        gray = self._tool._gray(frame)
        while self._frames and now - self._frames[0][0] > 3 * GAP_S + .4:
            self._frames.popleft()
        old = next((row for row in reversed(self._frames) if now - row[0] >= GAP_S), None)
        self._frames.append((now, gray))
        if old is None or old[1].shape != gray.shape:
            return None
        shift = self._shift(old[1], gray)
        if shift is None:
            return None
        self.shift = shift = shift * GAP_S / (now - old[0])
        while self._recent and now - self._recent[0][0] > RECENT_S:
            self._recent.popleft()
        peak = max((v for _, v in self._recent), default=0.)
        self._recent.append((now, shift))
        self.moved, self.stopped = self.moved or shift >= MOVING_PX, shift < STILL_PX
        if shift >= max(STILL_PX, self._slowed * peak if peak >= MOVING_PX else 0.):
            self.since = None
            return 0.
        if self.since is None:
            self.since = now
        return now - self.since
