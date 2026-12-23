"""看不见就松键：取游戏画面的那一下可能卡住好几秒，主线程在等，键还按着，人就一直升、一直掉，或者闭着眼往前飞。

另开一个线程看着：隔 limit 秒没有新画面，就替主线程把键松开。这里只管什么时候松，怎么松由用它的人给，自己不发按键。
2026-12-22 实飞 20261222_203539：电脑上同时开着别的游戏，三次各 6 到 12 秒拿不到画面，高度差出二十米，闭着眼飞了 86 米。
"""
from __future__ import annotations

import threading
import time


class BlindGuard:
    """let_go 真的去松键，出错就下一拍再试。fed() 报一次「看到新画面了」。fired 是替人松键的时刻，没松过是 None。"""

    def __init__(self, let_go, limit, clock=time.monotonic, beat=.05):
        self.let_go, self.limit, self.clock, self.beat = let_go, limit, clock, beat
        self.fired = None
        self._fed = clock()
        self._done = threading.Event()

    def fed(self):
        self._fed = self.clock()

    def check(self):
        """一拍。这一拍松了键返回 True。"""
        now = self.clock()
        if self.fired is not None or now - self._fed <= self.limit:
            return False
        try:
            self.let_go()
        except Exception:
            return False                     # 助手一时没回话：下一拍再松
        self.fired = now
        return True

    def _run(self):
        while not self._done.wait(self.beat):
            if self.check():
                return

    def start(self):
        threading.Thread(target=self._run, name="blind-guard", daemon=True).start()
        return self

    def stop(self):
        self._done.set()

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.stop()
