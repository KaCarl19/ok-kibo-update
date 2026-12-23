"""可选合成回放。在项目根目录运行 .venv/Scripts/python.exe apmap/tests/scan_wide_twins.py。"""
import argparse
from collections import Counter
from itertools import product
from math import dist

import cv2

from replay_night import loc, probe
from test_night_locator import challenge, wide_twins


def scan(seeds):
    counts = Counter({"自动错位": 0, "局部错位": 0})
    maxima = {}
    for seed in seeds:
        day, matcher = wide_twins(seed)
        for gain, obstruction in product((1., .25), range(3)):
            frame = challenge(day, gain, obstruction, 0)
            counts["样本"] += 1
            tpl = matcher.template(frame, 1.74, 2, "gray")
            right, wrong, peak = (matcher.peaks(r, 2, 1.74, tpl, (512, 512, radius))[0]
                                  for r, radius in (("fls", 0), ("xysg", 0), ("xysg", 30)))
            for label, hit in (("固定错点", wrong), ("局部错峰", peak), ("真点", right)):
                value = matcher.detail_correlation(hit, tpl)
                counts[label+"通过"] += int(value is not None and value >= loc.DETAIL_MIN_CORRELATION)
                if value is not None:
                    maxima[label] = max(maxima.get(label, -1.), value)
            local = matcher.local(frame, right, 30)
            foreign = matcher.local(frame, wrong, 30)
            vote, forced = probe(matcher, frame, "xysg")
            _, auto = probe(matcher, frame, None)
            for name, hit in (("自动", auto), ("局部", local)):
                if hit and hit.score >= loc.TRACK_SCORE:
                    ok = hit.region == "fls" and dist((hit.x, hit.y), (512, 512)) <= 5
                    counts[name+("命中" if ok else "错位")] += 1
            counts["局部错区"] += int(bool(foreign and foreign.score >= loc.TRACK_SCORE))
            counts["限区误锁"] += int(bool(forced))
            counts["限区无分差误锁"] += int(bool(forced and vote.margin is None))
            if forced:
                print("误锁 种子/增益/遮挡/分数/分差", seed, gain, obstruction, vote.score, vote.margin)
    print("通过与锁定分别统计", dict(counts))
    print("最大相关", maxima)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=int, default=200)
    parser.add_argument("--count", type=int, default=40)
    parser.add_argument("--broad-only", action="store_true", help="保留分差修复，仅关闭追加的窄带否决")
    args = parser.parse_args()
    cv2.setNumThreads(2)
    if args.broad_only:
        loc.Matcher.detail_correlation = lambda self, hit, tpl: self._band_correlation(
            hit, tpl, 6, loc.DETAIL_SUPPORT)
    scan(range(args.start, args.start + args.count))
