"""跑图每一拍的时间花在哪：只记慢的那几拍。只计时，不读画面、不发按键。

2026-12-22 实飞里主循环偶尔两三秒不转，角色按着前进白飞三十米，醒来读到的还是旧位置。日志看不出是谁拖的，所以量一下。
"""
from __future__ import annotations

import time

SLOW_S = 1.2             # 平时一拍中位 0.5 秒
TINY_S = .05             # 不到这么久的不值得写


class TickTimer:
    def __init__(self, clock=time.monotonic, slow=SLOW_S):
        self.clock, self.slow = clock, slow
        self._began, self._parts, self._depth = None, {}, 0

    def wrap(self, name, call):
        """包一层，记下它用了多久。里面套着另一个也在计时的，只算在外面那个头上。"""
        def timed(*args, **kwargs):
            if self._depth:
                return call(*args, **kwargs)
            self._depth, began = 1, self.clock()
            try:
                return call(*args, **kwargs)
            finally:
                self._depth = 0
                self._parts[name] = self._parts.get(name, 0.) + self.clock() - began
        return timed

    def attach(self, owner, names):
        """names：属性名 → 中文说法。没有这个属性的跳过。"""
        for attribute, name in names.items():
            call = getattr(owner, attribute, None)
            if callable(call):
                setattr(owner, attribute, self.wrap(name, call))

    def tick(self):
        """新的一拍开始。上一拍太慢就返回 {"一共": 秒, 哪一样: 秒, …, "其余": 秒}，不慢返回 None。"""
        now, began, parts = self.clock(), self._began, self._parts
        self._began, self._parts = now, {}
        if began is None or now - began < self.slow:
            return None
        rows = {name: round(s, 2) for name, s in sorted(parts.items(), key=lambda row: -row[1]) if s >= TINY_S}
        return {"一共": round(now - began, 2), **rows, "其余": round(max(0., now - began - sum(parts.values())), 2)}

    def rest(self):
        """中间停下来做别的（传送、等加载）：下一拍重新开始算。"""
        self._began, self._parts = None, {}
