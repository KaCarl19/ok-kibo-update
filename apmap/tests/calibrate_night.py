"""固定种子合成验收，项目根目录运行 .venv/Scripts/python.exe apmap/tests/calibrate_night.py。"""
from collections import Counter, defaultdict
from itertools import product
from math import dist

import cv2
import numpy as np

from replay_night import baseline, loc, probe
from test_night_locator import twins, wide_twins, challenge, fog_sequence, stationary, terrain, minimap


def correct(hit):
    return hit and hit.region == "fls" and dist((hit.x, hit.y), (512, 512)) <= 5


def matrix():
    totals = defaultdict(lambda: np.zeros(6, int))
    correlations = defaultdict(list)

    def evaluate(matcher, frame, labels):
        tpl = matcher.template(frame, 1.74, 2, "gray")
        for region in ("fls", "xysg"):
            peak = matcher.peaks(region, 2, 1.74, tpl, (512, 512, 30))[0]
            correlations[labels[0], region].append(matcher.detail_correlation(peak, tpl))
        for mode in ("ncc", "loose", "130", "new"):
            with baseline(matcher, mode):
                _, auto = probe(matcher, frame, None)
                _, forced = probe(matcher, frame, "xysg")
                local = [matcher.local(frame, loc.Fix(r, 512, 512, 1.74, .8), 30)
                         for r in ("fls", "xysg")]
            for label in labels:
                totals[label, mode] += [1, bool(correct(auto)), bool(auto and not correct(auto)),
                                        bool(forced), bool(correct(local[0]) and local[0].score >= loc.TRACK_SCORE),
                                        bool(local[1] and local[1].score >= loc.TRACK_SCORE)]

    for seed in (12, 42, 72):
        day, matcher = twins(seed)
        for gain, obstruction, error in product((1., .42, .3, .25, .2), range(3), (0, -.03, .03, -.06, .06)):
            labels = ["twins", "day" if gain == 1 else "dark" if gain <= .25 else "night",
                      ("clean", "fog", "icons")[obstruction], f"scale{abs(error):.2f}"]
            evaluate(matcher, challenge(day, gain, obstruction, error), labels)

        # 两幅图的纹理同时透入。故意让错误图略占优，检验 .01 放宽的后果。
        broad = cv2.GaussianBlur(terrain(seed), (0, 0), 24)
        broad = 118 + 29 * broad / broad.std()
        mixed = np.clip(broad + 5 * terrain(seed+1) + 6 * terrain(seed+2), 20, 210).astype(np.uint8)
        for gain in (.25, .2):
            frame = minimap(mixed, gain, (88, 55, 18))
            for mode in ("ncc", "loose", "130", "new"):
                with baseline(matcher, mode):
                    vote, auto = probe(matcher, frame, None)
                assert .01 <= vote.margin < .02, vote
                totals["ambiguous-auto", mode][:3] += [1, bool(correct(auto)), bool(auto and not correct(auto))]

    for key, values in sorted(correlations.items()):
        print(key, "min/max", round(min(values), 4), round(max(values), 4))
    print("group mode | total auto-ok auto-wrong forced-wrong local-ok local-wrong")
    for key, values in sorted(totals.items()):
        print(*key, *values)
    matcher, frame = fog_sequence()
    for mode in ("130", "new"):
        with baseline(matcher, mode):
            states = Counter(state for _, state in stationary(matcher, frame))
            print("5 Hz", mode, states)


def extra_controls():
    for seed in (12, 42, 72):
        day, model = wide_twins(seed)
        frame = challenge(day, .25, 2, 0)
        template = model.template(frame, 1.74, 2, "gray")
        wrong, right = [model.detail_correlation(loc.Fix(r, 512, 512, 1.74, .9), template)
                        for r in ("xysg", "fls")]
        print("wide", seed, "wrong/true", round(wrong, 4), round(right, 4))
        assert wrong < loc.DETAIL_MIN_CORRELATION and right > .99
        assert probe(model, frame, "xysg")[1] is None
    counts = np.zeros(5, int)
    for seed in (101, 201, 301, 401):
        day, model = twins(seed)
        for gain, error in product((.25, .2), (0, .06, -.06)):
            frame = challenge(day, gain, 2, error)
            auto, forced = [probe(model, frame, r)[1] for r in (None, "xysg")]
            local, wrong = [model.local(frame, loc.Fix(r, 512, 512, 1.74, .9), 30)
                            for r in ("fls", "xysg")]
            counts += [1, bool(correct(auto)), bool(forced),
                       bool(correct(local) and local.score >= loc.TRACK_SCORE),
                       bool(wrong and wrong.score >= loc.TRACK_SCORE)]
    print("extra total auto-ok forced-wrong local-ok local-wrong", *counts)
    assert tuple(counts) == (24, 24, 0, 24, 0)


if __name__ == "__main__":
    cv2.setNumThreads(2)
    matrix()
    extra_controls()
