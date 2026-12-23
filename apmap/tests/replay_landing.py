"""传送先验专项。无参数仅跑合成，--runs 和 --cases 只读本机 ana1215 清单及已有缓存。"""
import argparse
from collections import Counter
from itertools import product
import json
from math import hypot
from pathlib import Path

import cv2
import numpy as np

from replay_night import loc, mapdata
from test_night_locator import challenge, twins, wide_twins
from bsm.calibrate import calibrate_minimap, crop_roi, roi_bounds


def pair(matcher, region, xy, frames, dt):
    tracker = loc.Tracker(matcher, region)
    tracker.set_landing_prior(*xy, 0.)
    assert tracker.step(frames[0], 0.)[0] is None
    hit = tracker.step(frames[1], dt)[0]
    assert not hit or (tracker.provisional and tracker.confirmed_fix is None)
    return hit


def synthetic(factory, seeds, gains, errors):
    counts = Counter()
    for seed in seeds:
        day, matcher = factory(seed)
        for gain, obstruction, error in product(gains, range(3), errors):
            first = challenge(day, gain, obstruction, error)
            static = first.copy()
            static[140:150, 145:155] = 42
            # 保留 141 静止对照，再将地形向左移 3 个底图像素，HUD 和遮挡不动。
            moving = challenge(np.roll(day, -3, axis=1), gain, obstruction, error)
            counts["样本"] += 1
            for region, x in (("xysg", 512), ("fls", 360), ("fls", 300), ("fls", 512)):
                for second, dt in ((static, .25), (static, .8), (moving, .8)):
                    hit = pair(matcher, region, (x, 512), (first, second), dt)
                    if hit is not None:
                        good = (second is moving and region == "fls" and x == 512
                                and hypot(hit.x-518, hit.y-512) <= 5)
                        counts["正确" if good else "误锁"] += 1
    print(factory.__name__, dict(counts), flush=True)
    assert not counts["误锁"] and counts["正确"] > 0


def recovery(runs, cases):
    atlas = mapdata.MapData.__new__(mapdata.MapData)
    atlas.region = "fls"
    atlas.cache = runs.parents[1] / "apmap/maps/cache"
    atlas._load_cache()
    matcher = loc.Matcher({"fls": atlas})
    groups = {}
    for _, name, *_ in json.loads(cases.read_text(encoding="utf8")):
        path = runs / name
        if not path.name.startswith("recovery_"):
            continue
        image = cv2.imread(str(path))
        if image.shape[1] != 1920:
            image = cv2.resize(image, (1920, 1080), interpolation=cv2.INTER_CUBIC)
        circle, _ = calibrate_minimap(image)
        frame = loc.normalized(crop_roi(image, roi_bounds(*circle[:3])))
        groups.setdefault(path.parent, {})[path.stem] = frame
    counts = Counter()
    for folder, frames in groups.items():
        previous = None
        for line in (folder / "log.jsonl").read_text(encoding="utf8").splitlines():
            row = json.loads(line)
            name = row.get("still")
            if name not in frames:
                continue
            t = row["t"]
            if previous is None or t - previous[0] > .75:
                previous = t, frames[name]
                continue
            dt = t - previous[0]
            images = previous[1], frames[name]
            previous = None
            counts["帧组"] += 1
            assert 0 <= dt < loc.LANDING_MIN_GAP
            hit = pair(matcher, "fls", (4346.69, 2482.64), images, dt)
            if hit:
                assert hypot(hit.x - 4275, hit.y - 2390) <= 10
                counts["真点"] += 1
                print("间隔、末票分数、分差", round(dt, 3), round(hit.score, 4), round(hit.margin, 4))
            for wrong in ((4500, 2500), (4110, 2390), (4270, 2540), (418, 1836)):
                counts["错误先验"] += 1
                assert pair(matcher, "fls", wrong, images, dt) is None
                assert pair(matcher, "fls", wrong, images, .8) is None
    print("落地复算", dict(counts))
    assert counts["帧组"] == 4 and not counts["真点"]  # 四组原始间隔都不足 0.6 秒


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path)
    parser.add_argument("--cases", type=Path)
    args = parser.parse_args()
    cv2.setNumThreads(2)
    if args.runs and args.cases:
        recovery(args.runs, args.cases)
    elif args.runs or args.cases:
        parser.error("请同时指定 --runs 和 --cases")
    else:
        synthetic(twins, (12, 42, 72), (1., .42, .3, .25, .2), (0, .03, -.03, .06, -.06))
        synthetic(wide_twins, range(200, 280), (1., .25), (0,))
