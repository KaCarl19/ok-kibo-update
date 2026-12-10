"""用游戏小地图样本生成三种分辨率的自动校准演示。"""
import argparse
from pathlib import Path
import sys
from time import perf_counter

import cv2
import numpy as np
from PIL import Image, ImageDraw

from cards import GOLD, MUTED, TEXT, background, font
from common import FPS, ROOT, SIZE, frames

sys.path.insert(0, str(ROOT))
from bsm.calibrate import detect_minimap
from bsm.mapdata import read_image

CASES = ((1280, 720, "16:9"), (2560, 1440, "16:9"), (3440, 1440, "超宽屏"))


def artwork(sample):
    hud = read_image(sample)
    if hud is None:
        raise ValueError(f"无法读取小地图样本：{sample}")
    image = background()
    draw = ImageDraw.Draw(image)
    draw.text((960, 132), "自动校准小地图", font=font(66, True), fill=TEXT, anchor="mm")
    draw.text((960, 226), "同一份 HUD 样本 · 三种模拟客户区", font=font(33), fill=MUTED,
              anchor="mm")
    rings = []
    for i, (width, height, label) in enumerate(CASES):
        scale = height / 1440
        resized = cv2.resize(hud, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        canvas = np.full((height, width, 3), 12, dtype=np.uint8)
        sh, sw = resized.shape[:2]
        canvas[:sh, :sw] = resized
        detected = detect_minimap(canvas)
        if detected is None:
            raise RuntimeError(f"未能检测 {width}×{height} 小地图")
        cx, cy, radius = detected[:3]
        x, y = 80 + i * 600, 320
        draw.rounded_rectangle((x, y, x + 560, y + 522), 28, fill="#1B2331",
                               outline="#2C3849", width=2)
        draw.text((x + 280, y + 66), f"{width} × {height}", font=font(42, True), fill=TEXT,
                  anchor="mm")
        draw.text((x + 280, y + 120), label, font=font(28), fill=MUTED, anchor="mm")
        extent = radius * 1.18
        crop_x, crop_y = max(0, round(cx - extent)), max(0, round(cy - extent))
        crop = resized[crop_y:round(cy + extent), crop_x:round(cx + extent)]
        ch, cw = crop.shape[:2]
        factor = min(470 / cw, 292 / ch)
        size = round(cw * factor), round(ch * factor)
        left, top = x + (560 - size[0]) // 2, y + 305 - size[1] // 2
        inset = Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))
        image.paste(inset.resize(size, Image.Resampling.LANCZOS), (left, top))
        draw.text((x + 280, y + 475), "左上角小地图 · 局部放大", font=font(26), fill=MUTED,
                  anchor="mm")
        center_x, center_y = left + (cx - crop_x) * factor, top + (cy - crop_y) * factor
        r = radius * factor
        rings.append(tuple(map(round, (center_x - r, center_y - r, center_x + r, center_y + r))))
        print(f"{width}×{height}: center=({cx:.1f}, {cy:.1f}), radius={radius:.1f}", flush=True)
    return image, rings


def render(sample, out):
    base, rings = artwork(sample)
    out.parent.mkdir(parents=True, exist_ok=True)
    with frames(out, SIZE) as write:
        for frame in range(6 * FPS):
            image = base.copy()
            draw = ImageDraw.Draw(image)
            for i, bounds in enumerate(rings):
                progress = min(1, max(0, (frame / FPS - .55 - i * .69) / .9))
                if progress:
                    draw.arc(bounds, -90, -90 + 360 * progress, fill=GOLD, width=5)
            write(image.tobytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sample", type=Path, default=ROOT / "samples/hud_topleft_2560.png")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    start = perf_counter()
    render(args.sample, args.out)
    print(f"{args.out.stat().st_size:,} B, render: {perf_counter() - start:.1f} s")
