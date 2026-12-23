"""本地回放。项目根目录运行 .venv/Scripts/python.exe apmap/tests/replay_night.py [--runs 目录]。"""
import argparse
from collections import Counter
from contextlib import contextmanager
import json
import math
from pathlib import Path
import sys
from unittest.mock import patch

import cv2
import numpy as np

APMAP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APMAP))
from bsm import capture, locator as loc, mapdata


def read_map(region):
    # 只读已有缓存。MapData 构造器在损坏时会自动重建。
    data = mapdata.MapData.__new__(mapdata.MapData)
    data.region = region
    data.cache = APMAP / "maps" / "cache"
    data.tiles = data.cache.parent / "tiles" / region
    data._load_cache()
    return data


def crop(image):
    with patch.object(capture, "load", return_value={"calibration": {}}):
        source = capture.ExternalFrameCapture(lambda: image, lambda: None)
    frame, error = source.grab(1.)
    if error:
        raise ValueError(error)
    return frame, source.circle


def probe(matcher, frame, region):
    tracker = loc.Tracker(matcher, region)
    # 静帧重复供给，分别检查强峰、配对和三次时序。只复用同一帧的全局票。
    for now in (0., 1., 2.):
        tracker.step(frame, now)
        if not tracker.matchable:
            return None, None
        if now == 0.:
            vote = matcher.global_search(frame, loc.SCALES, region, clean=tracker.prepared_clean)
        if tracker.search_due(now):
            fix = tracker.verify_search(vote, frame, now, now, region)
            if fix:
                return vote, fix
    return vote, None


def old_detail(matcher, hit, template):
    """130 的 G1–G6、绝对灰度下限和无遮罩卷积，仅供离线对照。"""
    if not hit:
        return None
    target, mask, half = template
    image, coverage, ox, oy = matcher.levels[hit.region][2]
    x, y = int(hit.x / 2) - ox - half, int(hit.y / 2) - oy - half
    window = np.s_[y:y+target.shape[0], x:x+target.shape[1]]
    valid = cv2.erode(mask & (coverage[window] != 0), np.ones((7, 7), np.uint8))
    if valid.sum() < loc.MIN_USABLE_FRACTION * mask.sum():
        return hit
    bands = []
    for pixels in (target, image[window]):
        gray = pixels.astype(np.float32)
        band = cv2.GaussianBlur(gray, (0, 0), 1) - cv2.GaussianBlur(gray, (0, 0), 6)
        mean, std = cv2.meanStdDev(band, mask=valid)
        if std.item() < 3:
            return hit
        bands.append((band - mean.item()) / std.item())
    return hit if cv2.mean(bands[0] * bands[1], mask=valid)[0] >= .15 else None


@contextmanager
def baseline(matcher, mode):
    if mode == "new":
        yield
        return

    def rank(candidates, *, unique=True, refine=None, tracking=False):
        ordered = sorted(candidates, key=lambda pair: pair[0].score, reverse=True)
        if not ordered:
            return None
        hit, tpl = ordered[0]
        if unique:
            hit = matcher.best([peak for peak, _ in ordered])
        return old_detail(matcher, hit, tpl) if mode == "130" else hit

    def eligible(fix):
        return bool(fix and fix.score >= loc.GLOBAL_SCORE
                    and (fix.margin is None or fix.margin >= loc.GLOBAL_MARGIN))

    margin = .01 if mode == "loose" else loc.GLOBAL_MARGIN
    with (patch.object(matcher, "_rank", rank),
          patch.object(loc, "eligible", eligible), patch.object(loc, "GLOBAL_MARGIN", margin)):
        yield


def compare(matcher, frame, region):
    results = []
    for mode in ("ncc", "loose", "130", "new"):
        with baseline(matcher, mode):
            results.append(probe(matcher, frame, region))
    return results


def describe(result):
    vote, fix = result
    if vote is None:
        return "无候选"
    gap = "无" if vote.margin is None else f"{vote.margin:.4f}"
    state = "定位" if fix else "拒绝"
    return f"{vote.region}({vote.x},{vote.y}) {vote.score:.4f}/{gap} {state}"


def texture(matcher, frame, hit):
    tpl = matcher.template(loc.normalized(frame), hit.scale, 2, matcher.kind)
    return matcher.detail_correlation(hit, tpl)


def check_casts(matcher, day, reference):
    for gain, bias in [(1., (10, -30, -75)), (.65, (70, 48, 0)), ((.75, .6, .5), (50, 50, 8))]:
        image = np.clip(day * np.float32(gain) + np.float32(bias), 0, 255).astype(np.uint8)
        frame, circle = crop(image)
        _, fix = probe(matcher, frame, None)
        if not circle or fix is None or fix.region != reference.region:
            raise AssertionError(f"校准或定位失败 {gain} {bias}")
        distance = math.hypot(fix.x-reference.x, fix.y-reference.y)
        print("白天叠加色偏", gain, bias, "偏差", distance)
        if distance > 4:
            raise AssertionError("偏差超过 4 区域像素")


def transition(matcher, day, night):
    """注入现场报告的旧锚点，按 8 Hz 静帧回放。同步搜索不模拟工作线程耗时。"""
    tracker = loc.Tracker(matcher)
    tracker.lock(loc.Fix("xysg", 6196, 3174, 1.78, .53), 0.)
    outcomes = []
    for i in range(1, 41):
        now = i / 8
        frame = day if i <= 16 else night
        fix, state, _ = tracker.step(frame, now)
        if tracker.matchable and not fix and tracker.search_due(now):
            scope = tracker.search_region
            vote = matcher.global_search(frame, loc.SCALES, scope, clean=tracker.prepared_clean)
            fix = tracker.verify_search(vote, frame, now, now, scope)
        if i in (1, 17, 25, 40):
            outcomes.append(fix.region if fix and state != "跟踪中(弱)" else state)
    return outcomes


def history(matcher, runs, before_run=None):
    counts = Counter()
    details = []
    for log in sorted(runs.glob("*/log.jsonl")):
        if before_run and log.parent.name >= before_run:
            continue
        with log.open(encoding="utf-8-sig") as stream:
            rows = [row for line in stream if line.strip() and (row := json.loads(line)).get("located")
                    and row.get("region") in ("xysg", "fls") and "frame" in row]
        if not rows:
            continue
        row = rows[len(rows)//2]
        path = log.parent / "frames" / f"{row['frame']:06d}.jpg"
        if not path.is_file():
            continue
        image = mapdata.read_image(path)
        frame, circle = crop(image)
        if circle is None or not loc.minimap_visible(frame):
            continue
        # 以游戏画面中部的亮度作日间代理，历史记录没有游戏时钟。
        h, w = image.shape[:2]
        light = cv2.cvtColor(image[h//5:4*h//5, w//5:4*w//5], cv2.COLOR_BGR2GRAY)
        group = "明亮" if light.mean() >= 120 else "其余"
        results = compare(matcher, frame, row["region"])
        outcomes = []
        for vote, fix in results:
            if not fix:
                outcomes.append("未确认")
                continue
            distance = math.hypot(fix.x-row["x"], fix.y-row["y"])
            outcomes.append("命中" if distance <= 5 else "远峰" if distance > 100 else "中间")
            if vote:
                details.append((outcomes[-1], texture(matcher, frame, vote)))
        old, new = results[2][1], results[3][1]
        if old and (not new or (old.region, old.x, old.y) != (new.region, new.x, new.y)):
            counts["坐标变化", tuple(outcomes)] += 1
        counts[group, tuple(outcomes)] += 1
    print("历史样本 原NCC/放宽/130/新版", dict(sorted(counts.items())))
    for label in sorted(set(k for k, v in details)):
        values = [v for k, v in details if k == label and v is not None]
        print(label, "生产复核范围", min(values), max(values))
    if not counts or any(group == "坐标变化" or row[-1] == "远峰"
                         or ("命中" in row[:-1] and row[-1] != "命中") for group, row in counts):
        raise AssertionError("历史样本缺失或丢失原命中")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path)
    parser.add_argument("--before-run", help="仅对照该趟之前的记录，避免运行中的新航段改变样本")
    args = parser.parse_args()
    cv2.setNumThreads(2)
    maps = {name: read_map(name) for name in mapdata.REGIONS}
    matcher = loc.Matcher(maps)
    folder = APMAP.parent / "ai" / "night_frames"
    print("帧 | 搜索范围 | 原NCC | 放宽 | 130 | 新版")
    reference = None
    dark = Counter()
    for name in ["day_ref_6196_3174", *(f"night_{i}" for i in range(1, 6))]:
        image = mapdata.read_image(folder / f"{name}.png")
        frame, circle = crop(image)
        normal = loc.normalized(frame)
        area = loc.clean_mask(normal, loc.fog_mask(normal)).sum() / loc.base_mask().sum()
        print(name, "圆", np.round(circle, 2), "可见", loc.minimap_visible(frame),
              "雾", loc.fog_fraction(frame), "可用", round(area, 3))
        for scope in ("xysg", None):
            results = compare(matcher, frame, scope)
            print(name, scope or "自动", *map(describe, results), sep=" | ", flush=True)
            if scope and results[-1][1]:
                raise AssertionError(f"{name} 误锁新芽")
        hit = results[-1][1]
        if not hit or (hit.region, hit.x, hit.y) != ("fls", 5762, 1886):
            raise AssertionError(f"{name} 自动定位失败")
        # 暗化包括 HUD 的整个裁剪。分开验证可见性和匹配，不放宽生产圆环门槛。
        for gain in (.25, .20):
            dim = np.clip(normal * gain + np.float32([88, 55, 18]), 0, 255).astype(np.uint8)
            if not loc.minimap_visible(dim):
                dark["new", "圆环不可见"] += 1
                raw = matcher.global_search(dim, loc.SCALES)
                if not loc.strong(raw) or (raw.region, raw.x, raw.y) != ("fls", 5762, 1886):
                    raise AssertionError("暗化裁剪的独立匹配失败")
            for scope in ("xysg", None):
                for mode, (_, result) in zip(("ncc", "loose", "130", "new"), compare(matcher, dim, scope)):
                    if scope:
                        dark[mode, "误锁"] += int(bool(result))
                    else:
                        dark[mode, "命中"] += int(bool(result and result.region == "fls"
                                                     and math.hypot(result.x-5762, result.y-1886) <= 5))
        print("生产细节相关性 指定新芽/自动",
              round(texture(matcher, frame, loc.Fix("xysg", 6196, 3174, 1.78, 0)), 3),
              round(texture(matcher, frame, hit), 3))
        if reference is None:
            reference, day = hit, frame
            check_casts(matcher, image, reference)
        elif (hit.region != reference.region or abs(hit.x-reference.x) > 6
              or abs(hit.y-reference.y) > 10):
            raise AssertionError(f"{name} 与白天自动定位不一致")
        if name == "night_1":
            with baseline(matcher, "130"):
                print("自动旧锚点过渡 修改前", transition(matcher, day, frame))
            print("自动旧锚点过渡 修改后", transition(matcher, day, frame))
    print("真实裁剪叠加暗夜", dict(dark))
    if (dark["new", "误锁"] or dark["new", "命中"] < dark["130", "命中"]
            or dark["new", "命中"] + dark["new", "圆环不可见"] != 12):
        raise AssertionError("暗夜复核失败")
    if args.runs:
        history(matcher, args.runs, args.before_run)


if __name__ == "__main__":
    main()
