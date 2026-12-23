"""离线量测 5 Hz 细节保持。合成局部地形，异步全局搜索只读现有城邦缓存。"""
from time import perf_counter, sleep
from unittest.mock import Mock, patch

import cv2
import numpy as np

from replay_night import loc, read_map
from test_detail_track import app, anchored, overlay, map_levels


def measure(full, enabled):
    ticks, searches = [], []

    def search(*args, **kwargs):
        start = perf_counter()
        result = full.global_search(*args, **kwargs)
        searches.append((perf_counter() - start) * 1000)
        return result

    for seed in (12, 33):
        gray, _, weak = overlay(seed)
        model = loc.Matcher({"fls": map_levels(gray)})
        model.global_search = search
        tracker = anchored(model)
        worker = app.LiveWorker(5, "fls", include_pois=False)
        worker.tracking_selection = app.TrackingSelection(3, "fls", True)
        worker.special_kibo_enabled = False
        source = Mock(circle=None, client_key=None, circle_source="prior", last_good=perf_counter(),
                      is_foreground=True, window_snapshot=(1, None, None))
        source.grab.return_value = weak, None
        if not enabled:
            tracker.next_global = float("inf")
        samples = []

        def finish(delay):
            nonlocal start
            samples.append((perf_counter() - start) * 1000)
            assert tracker.anchor and not tracker.provisional and tracker.detail_recovery is not None
            if len(samples) >= 38:
                worker.stop.set()
            else:
                sleep(delay)
                start = perf_counter()

        with (patch.object(app, "SweepSampler"), patch.object(app, "Tracker", return_value=tracker),
              patch.object(worker.stop, "wait", finish)):
            start = perf_counter()
            tracker.lock(tracker.confirmed_fix, start - .2)
            worker.track(source, model)
        ticks.extend(samples[2:])
    assert not searches, "正式锚细节保持期间不应启动全局搜索"
    print("默认" if enabled else "禁搜", len(ticks), "拍 中位/P95/最大毫秒",
          np.round(np.percentile(ticks, [50, 95, 100]), 2), "超时", sum(t > 200 for t in ticks),
          "搜索次数", len(searches), "搜索中位/P95毫秒",
          np.round(np.percentile(searches, [50, 95]), 2) if searches else "无", flush=True)


if __name__ == "__main__":
    cv2.setNumThreads(2)
    atlas = loc.Matcher({"fls": read_map("fls")})
    for enabled in (False, True):
        measure(atlas, enabled)
