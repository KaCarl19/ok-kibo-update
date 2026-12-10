"""用实录截图比较匹配算法并重放跟踪。"""
import argparse
import math
from pathlib import Path
from statistics import mean, median
import sys
from time import perf_counter

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import replay
from bsm.locator import GLOBAL_MARGIN, GLOBAL_SCORE, MAX_SPEED, Matcher, SCALES
from bsm.mapdata import ROOT, MapData, build_maps, read_image


def average(values):
    return f"{mean(values):.1f}" if values else "—"


def evaluate_spaced(maps, paths, wide):
    for kind in ("gray", "gradient", "color"):
        matcher = Matcher({"xysg": maps["xysg"]}, kind)
        timings, accepted, plausible_scales = [], [], []
        scales = np.geomspace(.5, 4, 22) if wide else SCALES
        for path in paths:
            start = perf_counter()
            fix = matcher.global_search(read_image(path), scales, refine_scale=wide)
            elapsed = (perf_counter()-start)*1000
            timings.append(elapsed)
            second = int(path.stem.split("_")[-1])/2
            if fix is None:
                print(f"{kind} {path.name} 无候选 {elapsed:.1f} 毫秒")
                continue
            strong = fix.score >= GLOBAL_SCORE and fix.margin >= GLOBAL_MARGIN
            if strong:
                accepted.append((second, fix))
                plausible_scales.append(fix.scale)
            print(f"{kind} {path.name} {fix.region} {fix.x:.0f},{fix.y:.0f} "
                  f"比例={fix.scale:.3f} 分数={fix.score:.3f} 差值={fix.margin:.3f} "
                  f"{'通过' if strong else '拒绝'} {elapsed:.1f} 毫秒")
        jumps = sum(math.hypot(b.x-a.x, b.y-a.y) > MAX_SPEED*(t2-t1)+10
                    for (t1, a), (t2, b) in zip(accepted, accepted[1:]))
        scale = f"{median(plausible_scales):.3f}" if plausible_scales else "—"
        print(f"{kind} 汇总 候选通过={len(accepted)}/{len(paths)} "
              f"异常跳变={jumps} 比例中位数={scale} 全图平均={average(timings)} 毫秒")


def evaluate_sequence(maps, folder):
    matcher = Matcher(maps)
    counts = dict(total=0, visible=0, locked=0, jumps=0)
    tracking, global_times = [], []
    previous = None
    max_speed = 0
    for path, now, fix, state, track_ms, global_ms in replay(folder, matcher):
        counts["total"] += 1
        counts["visible"] += state != "小地图不可见"
        counts["locked"] += fix is not None
        if track_ms is not None:
            tracking.append(track_ms)
        if global_ms is not None:
            global_times.append(global_ms)
        if previous is not None and fix is not None:
            before, old = previous
            dt = now-before
            if 0 < dt <= .21:
                distance = math.hypot(fix.x-old.x, fix.y-old.y)
                max_speed = max(max_speed, distance/dt)
                counts["jumps"] += old.region != fix.region or distance > MAX_SPEED*dt+10
        previous = (now, fix) if fix else None
        coords = f"{fix.region} {fix.x:.0f},{fix.y:.0f} 分数={fix.score:.3f}" if fix else "—"
        elapsed = global_ms if global_ms is not None else track_ms
        time_label = f" {elapsed:.1f} 毫秒" if elapsed is not None else ""
        print(f"{path.name} {state} {coords}{time_label}")

    total, visible, locked, jumps = counts.values()
    rate = 100*locked/visible if visible else 0
    print(f"序列汇总 总帧={total} 可见={visible} 锁定={locked} 可见锁定率={rate:.1f}% "
          f"疑似误锁跳变={jumps} 峰值速度={max_speed:.1f} 像素/秒 "
          f"跟踪平均={average(tracking)} 毫秒 ({len(tracking)} 次) "
          f"全图平均={average(global_times)} 毫秒 ({len(global_times)} 次)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wide", action="store_true", help="从 0.5 到 4 重测比例")
    args = parser.parse_args()
    cv2.setNumThreads(2)
    samples = ROOT / "samples"
    regions = build_maps(status=print)
    maps = {region: MapData(region) for region in regions}
    evaluate_spaced(maps, sorted(samples.glob("mini_*.png")), args.wide)
    evaluate_sequence(maps, samples / "seq5")


if __name__ == "__main__":
    main()
