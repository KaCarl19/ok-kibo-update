"""145 离线矩阵，仅合成输入。在项目根运行 apmap/tests/calibrate_detail.py。"""
from collections import Counter
from itertools import product
from math import hypot

import cv2
import numpy as np

from replay_night import loc
from test_detail_track import anchored, gate_twins, overlay, provisional_track
from test_night_locator import challenge, map_levels, twins, wide_twins


def attempt(matcher, frame, region, x=512):
    tracker = anchored(matcher, region)
    tracker.lock(loc.Fix(region, x, 512, 1.74, .9, .2), 0.)
    fix, state, _ = tracker.step(frame, .2)
    # 原有的一秒弱保持只回显旧位置，不算新锁。
    return state == "已定位" and fix is not None


def controls(factory, seeds, gains, errors):
    counts = Counter()
    for seed in seeds:
        day, matcher = factory(seed)
        for gain, obstruction, error in product(gains, range(3), errors):
            frame = challenge(day, gain, obstruction, error)
            counts["样本"] += 1
            counts["错区"] += attempt(matcher, frame, "xysg")
            counts["错锚"] += attempt(matcher, frame, "fls", 360)
    print(factory.__name__, counts, flush=True)
    assert not counts["错区"] and not counts["错锚"]


def positive():
    counts = Counter()
    scores, details = [], []
    for seed in range(100, 160):
        gray, clear, frame = overlay(seed)
        wrong = overlay(seed + 500)[0]
        matcher = loc.Matcher({"fls": map_levels(gray), "xysg": map_levels(wrong)})
        counts["总样本"] += 1
        counts["错区"] += attempt(matcher, frame, "xysg")
        counts["错锚"] += attempt(matcher, frame, "fls", 360)
        tracker = anchored(matcher)
        fix, state, _ = tracker.step(frame, .2)
        peak = tracker.local_peak
        if peak.score < .25:
            counts["低于下限"] += 1
            continue
        if peak.score >= .40:
            counts["原分数范围"] += 1
            continue
        scores.append(peak.score)
        details.append(peak.correlation)
        counts["目标范围"] += 1
        if not (fix and not fix.provisional and state == "已定位"):
            continue
        counts["保持命中"] += 1
        if hypot(fix.x-512, fix.y-512) > 5:
            counts["错位"] += 1
        for i in range(2, 8):
            fix, state, _ = tracker.step(frame, i / 5)
            if state != "已定位" or fix.provisional or tracker.confirmed_fix_time != 0.:
                break
        else:
            counts["持续保持"] += 1
            tracker.step(clear, 1.6)
            counts["首拍恢复"] += tracker.confirmed_fix_time == 1.6
            fix, state, _ = tracker.step(clear, 1.8)
            if fix and not tracker.provisional and state == "已定位" and tracker.confirmed_fix_time == 1.8:
                counts["恢复"] += 1
    print(counts, min(scores), max(scores), min(details), flush=True)
    assert counts["首拍恢复"] == counts["恢复"] == counts["目标范围"] == 49
    assert not (counts["错区"] or counts["错锚"] or counts["错位"])


def noisy_hold():
    # 模拟城邦 1-83 的分数及细节相关区间，不使用实帧。
    mask = loc.base_mask().astype(bool)
    for seed in (12, 33):
        gray, clear, weak = overlay(seed)
        tracker = anchored(loc.Matcher({"fls": map_levels(gray)}))
        rng = np.random.default_rng(145)
        peaks = []
        for i in range(1, 41):
            frame = weak.copy()
            noise = rng.normal(0, 9.25, (np.count_nonzero(mask), 1))
            frame[mask] = np.clip(frame[mask].astype(float) + noise, 0, 255).astype(np.uint8)
            hit, state, _ = tracker.step(frame, i/5)
            assert state == "已定位" and hit and not (tracker.provisional or hit.provisional)
            assert tracker.confirmed_fix_time == 0. and hypot(hit.x-512, hit.y-512) <= 5
            assert .30 <= hit.score <= .36 and .92 <= tracker.local_peak.correlation <= .94
            peaks.append((hit.score, tracker.local_peak.correlation))
        tracker.step(clear, 8.2)
        assert tracker.confirmed_fix_time == 8.2
        print("连续弱帧", seed, len(peaks), np.min(peaks, axis=0), np.max(peaks, axis=0), flush=True)


def chain_controls():
    counts = Counter()
    for seed in (12, 33, 100, 103, 110, 121, 134, 150):
        gray, clear, weak = overlay(seed)
        matcher = loc.Matcher({"fls": map_levels(gray)})
        twin = gate_twins(gray)
        tpl = matcher.template(twin, 1.74, 2, "gray")
        peaks = matcher.peaks("fls", 2, 1.74, tpl, (512, 512, 24), count=2, distinct=10)
        assert len(peaks) == 2 and peaks[1].score >= loc.TRACK_SCORE
        assert peaks[0].score - peaks[1].score < loc.DETAIL_TRACK_MARGIN
        vote = matcher.global_search(twin, loc.SCALES, "fls")
        assert loc.strong(vote), seed
        for start in (anchored, provisional_track):
            tracker = start(matcher)
            for i in range(1, 8):
                assert tracker.step(weak, i/5)[1] == "已定位", seed
            assert tracker.detail_recovery == 0, seed
            counts["链"] += 1
            for i in range(8, 26):
                now = i/5
                hit, state, _ = tracker.step(twin, now)
                counts["孪生拍"] += 1
                counts["误锁"] += state == "已定位" or tracker.confirmed_fix_time != 0.
                if not tracker.anchor or tracker.provisional:
                    counts["验票"] += 1
                    counts["误收票"] += bool(tracker.verify_search(vote, twin, now, now, "fls"))
            for i in range(26, 32):
                tracker.step(clear, i/5)
                if tracker.confirmed_fix_time == i/5:
                    counts["恢复"] += hypot(tracker.confirmed_fix.x-512, tracker.confirmed_fix.y-512) <= 5
                    break
    print("门内孪生", counts, flush=True)
    assert counts["恢复"] == counts["链"] and not counts["误锁"] and not counts["误收票"]


if __name__ == "__main__":
    cv2.setNumThreads(2)
    noisy_hold()
    chain_controls()
    positive()
    controls(twins, (12, 42, 72), (1., .42, .3, .25, .2), (0, .03, -.03, .06, -.06))
    controls(wide_twins, range(200, 240), (1., .25), (0,))
