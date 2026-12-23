"""154 内圈复搜准入回放。只用合成地形，每次进程仅加载一个定位器。

在项目根目录用 .venv/Scripts/python.exe -B apmap/tests/inner_adv.py <apmap目录>
分别指定安装版和候选版。候选版另加 --enable-inner 可仅在本进程复测开态。
每组连续五拍，任一临时锚或确认锁出错计一次。比较 720 组总误锁数。
"""
import argparse
from hashlib import sha256
from itertools import product
from pathlib import Path
import sys

import cv2
import numpy as np

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("apmap", type=Path)
parser.add_argument("--enable-inner", action="store_true", help="仅在回放进程中启用内圈复搜")
args = parser.parse_args()
root = args.apmap.resolve()
sys.path.insert(0, str(root))

from bsm import locator as loc, mapdata
from test_night_locator import map_levels, minimap, terrain

source = Path(loc.__file__).resolve()
if source != root / "bsm" / "locator.py":
    parser.error(f"定位器路径与指定版本不符 {source}")
if args.enable_inner:
    if not hasattr(loc, "INNER_RESEARCH"):
        parser.error("该版本不支持内圈开关")
    loc.INNER_RESEARCH = True

Y, X = np.ogrid[-110:111, -110:111]
INNER = X*X + Y*Y <= 92**2


def warp_tile(tile, dx, dy, s, rng, sigma):
    c = 110
    M = np.float32([[s, 0, c - s*c + dx], [0, s, c - s*c + dy]])
    out = cv2.warpAffine(tile.astype(np.float32), M, (221, 221), borderMode=cv2.BORDER_REFLECT)
    if sigma:
        out = out + rng.normal(0, sigma, out.shape)
    return np.clip(out, 0, 255)


def world(seed, blend, blur, twin, true_present, rng):
    day = np.clip(125 + 24*terrain(seed), 25, 225).astype(np.uint8)
    other = np.clip(125 + 24*terrain(seed+1), 25, 225).astype(np.uint8)
    noisy = np.clip(125 + 58*terrain(seed+2), 15, 235).astype(np.uint8)
    tile = day[146:367, 146:367]
    dx, dy, scale, sigma = twin
    tw = warp_tile(tile, dx, dy, scale, rng, sigma)
    patch = other[146:367, 18:239]
    patch[INNER] = np.round(blend*tw[INNER] + (1-blend)*patch[INNER])
    rival = other[146:367, 274:495]
    rival[:] = cv2.GaussianBlur(tile, (0, 0), blur)
    rival[~INNER] = noisy[146:367, 146:367][~INNER]
    levels = {"fls": map_levels(day if true_present else np.roll(noisy, 170, axis=0)),
              "xysg": map_levels(other), "xll": map_levels(np.roll(noisy, 170, axis=0))}
    for r in mapdata.REGIONS:  # 区域齐全，真图缺失时用无关图占位。
        if r not in levels:
            levels[r] = map_levels(np.clip(125 + 24*terrain(seed + 50 + len(levels)), 25, 225).astype(np.uint8))
    return day, noisy, loc.Matcher(levels)


def frame_at(day, noisy, rng, tint):
    jitter = rng.normal(0, 1.5, 2)
    M = np.float32([[1, 0, jitter[0]], [0, 1, jitter[1]]])
    d = cv2.warpAffine(day, M, (512, 512), borderMode=cv2.BORDER_REFLECT)
    gain, bias = (0.6, (88, 55, 18)) if tint else (1., (0, 0, 0))
    f = minimap(d, gain, bias)
    edge = loc.base_mask() > loc.base_mask(105)
    f[edge] = minimap(noisy, gain, bias)[edge]
    f = np.clip(f.astype(np.float32) + rng.normal(0, 2.5, f.shape), 0, 255).astype(np.uint8)
    return f


def run(seed, blend, blur, twin, true_present, tint, steps=5):
    rng = np.random.default_rng(seed*7919 + int(blend*100))
    day, noisy, matcher = world(seed, blend, blur, twin, true_present, rng)
    tracker = loc.Tracker(matcher, "xysg")
    pair_only = 0
    false = False
    for t in range(steps):
        f = frame_at(day, noisy, rng, tint)
        tracker.step(f, float(t))
        vote = matcher.global_search(f, loc.SCALES, "xysg")
        if vote is not None and getattr(vote, "pair_only", False):
            pair_only += 1
        tracker.verify_search(vote, f, float(t), float(t), "xysg")
        for got in (tracker.anchor and tracker.anchor[0], tracker.confirmed_fix):
            if got and (not true_present or got.region != "fls" or abs(got.x-512) > 24 or abs(got.y-512) > 24):
                false = True
    return pair_only, false


twins = [(0, 0, 1, 0), (1, 0, 1, 3), (0, 1, 1.02, 3), (-1, 1, .98, 5), (.5, -.5, 1.01, 2)]
print(source, sha256(source.read_bytes()).hexdigest()[:12], "inner", getattr(loc, "INNER_RESEARCH", None))
total = np.zeros(4, dtype=int)
for present, tint in product((False, True), repeat=2):
    counts = np.zeros(4, dtype=int)
    for seed, blend, twin in product(range(12), (.54, .62, .70), twins):
        pairs, wrong = run(seed, blend, 16, twin, present, tint)
        counts += (1, pairs > 0, wrong, wrong and pairs > 0)
        if wrong:
            print("误锁", seed, blend, twin, present, tint)
    print(f"真图={present} 偏色={tint} 组数=%d 触发=%d 误锁=%d 触发组误锁=%d" % tuple(counts))
    total += counts
print("合计 组数=%d 触发=%d 误锁=%d 触发组误锁=%d" % tuple(total))
