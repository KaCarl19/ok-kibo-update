"""运行 .venv/Scripts/python.exe apmap/tests/bench_live_locator.py。合成输入，真实 5 Hz 时钟。"""
from pathlib import Path
import sys
from time import perf_counter, sleep
from unittest.mock import Mock, patch

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
from test_night_locator import challenge, minimap, terrain, twins


def measure(label, frames, matcher):
    worker = app.LiveWorker(5, None, include_pois=False)
    worker.special_kibo_enabled = False
    capture = Mock(circle=None, client_key=None, circle_source="prior", last_good=perf_counter(),
                   is_foreground=True, window_snapshot=(1, None, None))
    ticks = []
    capture.grab.side_effect = lambda *args, **kw: (frames[len(ticks)], None)

    def finish_tick(delay):
        # LiveWorker 在调用 wait 之前已从周期扣除整拍时间。超时拍另用墙钟计量。
        nonlocal start
        ticks.append(1000 * (perf_counter()-start))
        if len(ticks) == len(frames):
            worker.stop.set()
        else:
            sleep(delay)
            start = perf_counter()

    with patch.object(app, "SweepSampler"), patch.object(worker.stop, "wait", finish_tick):
        start = perf_counter()
        worker.track(capture, matcher)
    samples = np.asarray(ticks[5:])
    print(label, len(samples), "中位/P95/最大值 (ms)", np.round(np.percentile(samples, [50, 95, 100]), 2),
          "超过 200ms", np.count_nonzero(samples > 200), flush=True)


if __name__ == "__main__":
    cv2.setNumThreads(2)
    day, model = twins(12)
    measure("暗夜雾边图标", [challenge(day, .2, 2, 0)]*106, model)
    measure("交替尺度", [challenge(day, .2, 2, e) for e in (.06, -.06)]*53, model)
    lost = minimap(np.clip(118+25*terrain(999), 25, 210).astype(np.uint8))
    measure("失锁与重获搜索", [minimap(day)]*6 + [lost]*100, model)
