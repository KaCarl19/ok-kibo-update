"""切人扫描调度：游戏里切换角色会自动扫描一次，并重置该角色 15 秒的扫描冷却。

所以跑图时只需按 1→2→3→1… 定时轮流切人，不按任何扫描键。
"""
import math
import time


class ScanCycler:
    def __init__(self, keys=("1", "2", "3"), interval=4.0, clock=time.monotonic):
        self.keys = tuple(dict.fromkeys(key.strip() for key in keys if key.strip()))
        if len(self.keys) < 2 or not (math.isfinite(interval) and interval > 0):
            raise ValueError("切人键至少要两个，切人间隔需大于 0")
        self.clock = clock
        self.interval = interval
        self.index = -1   # 不知道当前是谁：第一次切到 keys[0]
        self.due = -math.inf

    def tick(self, now=None):
        """到时间就返回 [("switch", key)]（切人即扫描），否则 []。"""
        now = self.clock() if now is None else now
        if now < self.due:
            return []
        self.index = (self.index + 1) % len(self.keys)
        self.due = now + self.interval
        return [("switch", self.keys[self.index])]
