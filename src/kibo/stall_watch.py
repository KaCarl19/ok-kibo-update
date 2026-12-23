"""跑图看门狗。任务线程长时间没有任何进展时，由旁路线程松键并停止任务。

本模块不发送输入。松键和停止由调用方传入的回调完成。
"""
from __future__ import annotations

import logging
import math
import time
from contextlib import contextmanager
from threading import Event, Lock, Thread, current_thread

LIMIT_SECONDS = 180.0
_log = logging.getLogger(__name__)
MESSAGE = ("跑图已经 {seconds:.0f} 秒没有任何进展，已自动松开按键并停止。"
           "多半是游戏弹出了窗口或画面卡住了。请看一眼游戏，回到大世界后重新点「开始跑图」。")

_control = Lock()
_finishing = None


@contextmanager
def control_turn(task):
    """跑图和独立 AI 通道互斥。旧看门狗若仍在松键，暂不交给新任务。"""
    global _finishing
    if not _control.acquire(blocking=False):
        yield False
        return
    try:
        if _finishing is not None and _finishing.is_alive():
            yield False
            return
        _finishing = None
        try:
            yield True
        finally:
            watch = vars(task).pop("_stall", None)
            if isinstance(watch, StallWatch):
                _finishing = watch._thread
    finally:
        _control.release()


class StallWatch:
    def __init__(self, on_stall, *, paused=lambda: False, limit=LIMIT_SECONDS, clock=time.monotonic):
        self.on_stall, self.paused, self.limit, self.clock = on_stall, paused, float(limit), clock
        if not math.isfinite(self.limit) or self.limit <= 0:
            raise ValueError("看门狗等待时间必须为正数")
        self.last = clock()
        self.fired = False
        self.reason = ""
        self._motion = self._origin = None
        self._lock = Lock()
        self._stop = Event()
        self._thread = None

    def beat(self) -> None:
        """普通状态和日志仅证明任务线程还在响应。"""
        with self._lock:
            self.last = self.clock()

    def rest(self) -> None:
        """松开前进或开始正常等待时废弃位移依据，不给线程续期。"""
        with self._lock:
            self._motion = self._origin = None

    def travel(self, region, x, y, scale) -> None:
        """仅在持续前进时采样。累计位移小于两米视为定位抖动。"""
        with self._lock:
            now = self.last = self.clock()
            if self._motion is None:
                self._motion = now
            if (not region or not all(type(v) in (float, int) and math.isfinite(v) for v in (x, y, scale))
                    or scale <= 0):
                return
            if self._origin is not None and self._origin[0] == region:
                if math.hypot(x - self._origin[1], y - self._origin[2]) * scale < 2:
                    return
            self._origin = (region, x, y)
            self._motion = now

    @property
    def stopped(self):
        return self._stop.is_set()

    def check(self) -> bool:
        """返回是否刚刚触发。暂停期间不计时，恢复后重新起算。"""
        if self.stopped or self.fired:
            return False
        try:
            waiting = self.paused()
        except Exception:
            _log.exception("跑图暂停状态读取失败，仍检查线程响应")
            waiting = False
        with self._lock:
            if self.stopped or self.fired:
                return False
            now = self.clock()
            if waiting:
                self.last = now
                self._motion = self._origin = None
                return False
            idle = now - self.last
            if idle >= self.limit:
                self.reason = "任务线程没有响应"
            elif self._motion is not None and now - self._motion >= self.limit:
                idle = now - self._motion
                self.reason = "持续前进但未确认位移"
            else:
                return False
            self.fired = True
        self.on_stall(idle)
        return True

    def start(self, interval=5.0) -> "StallWatch":
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("看门狗检查间隔必须为正数")

        def loop():
            while not self._stop.wait(interval):
                try:
                    if self.check():
                        return
                except Exception:
                    _log.exception("跑图看门狗检查或停止回调异常")
                    if self.fired:
                        return
        with self._lock:
            if self._thread is None and not self.fired and not self.stopped:
                self.last = self.clock()
                self._thread = Thread(target=loop, name="KiboStallWatch", daemon=True)
                self._thread.start()
        return self

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            thread = self._thread
        if thread and thread is not current_thread():
            thread.join(timeout=.5)
            if thread.is_alive():
                _log.warning("看门狗仍在收尾，旧回调不可接管下一趟")
