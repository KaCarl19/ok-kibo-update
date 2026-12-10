"""生成 B站 视频封面（1920x1080，16:9）。

背景用本地录制的游戏画面截帧（不入库），左下角 UID 区域整块涂黑。
    python tools/video/cover.py --bg <游戏截帧 2560x1440 png> --ui docs/screenshot-main.png --out <目录>
"""
import argparse
import math
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parents[2]
W, H = 1920, 1080
GOLD = (235, 197, 122)
FONT = r"C:\Windows\Fonts\msyhbd.ttc"
FONT_REGULAR = r"C:\Windows\Fonts\msyh.ttc"


def font(size, bold=True):
    return ImageFont.truetype(FONT if bold else FONT_REGULAR, size)


def rounded(image, radius):
    mask = Image.new("L", image.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, image.width - 1, image.height - 1), radius, fill=255)
    out = image.convert("RGBA")
    out.putalpha(mask)
    return out


def shadow_of(card, blur, opacity, grow=0):
    alpha = card.getchannel("A").point(lambda v: v * opacity / 255)
    pad = blur * 3 + grow
    canvas = Image.new("L", (card.width + pad * 2, card.height + pad * 2), 0)
    canvas.paste(alpha, (pad, pad))
    if grow:
        canvas = canvas.filter(ImageFilter.MaxFilter(grow * 2 + 1))
    return canvas.filter(ImageFilter.GaussianBlur(blur)), pad


def background(path):
    bg = Image.open(path).convert("RGB")
    # 先在原图上把左下角 HUD（延迟 + UID）整块涂黑，再缩放，保证不会泄露。
    ImageDraw.Draw(bg).rectangle((0, 1370, 640, 1440), fill=(0, 0, 0))
    bg = bg.resize((W, H), Image.Resampling.LANCZOS).convert("RGBA")
    # 左侧压暗渐变（给标题留位置）+ 底部压暗
    shade = Image.new("L", (W, H))
    px = shade.load()
    for x in range(W):
        left = max(0.0, 1 - x / 1250) ** 1.1 * 250
        for y in range(H):
            bottom = max(0.0, (y - H * .58) / (H * .42)) ** 1.4 * 230
            top = max(0.0, 1 - y / (H * .22)) ** 1.5 * 150
            px[x, y] = int(min(248, left + bottom + top))
    dark = Image.new("RGBA", (W, H), (8, 13, 24, 255))
    bg = Image.composite(dark, bg, shade)
    # 左下角再盖一层实色，双保险
    ImageDraw.Draw(bg).rectangle((0, H - 70, 520, H), fill=(8, 13, 24, 255))
    raw = Image.open(path).convert("RGB").resize((W, H), Image.Resampling.LANCZOS).convert("RGBA")
    mx, my, mr = 193 * .75, 165 * .75, 123 * .75
    hole = Image.new("L", (W, H), 0)
    ImageDraw.Draw(hole).ellipse((mx - mr, my - mr, mx + mr, my + mr), fill=255)
    bg = Image.composite(raw, bg, hole)
    return bg


def pill(draw, xy, text, size=34):
    f = font(size)
    x, y = xy
    w = draw.textlength(text, font=f) + 56
    h = size + 30
    draw.rounded_rectangle((x, y, x + w, y + h), h // 2, fill=(19, 26, 38, 225), outline=GOLD, width=3)
    draw.ellipse((x + 20, y + h / 2 - 6, x + 32, y + h / 2 + 6), fill=GOLD)
    draw.text((x + 42, y + h / 2), text, font=f, fill=(240, 243, 248), anchor="lm")
    return x + w


def glow_text(base, xy, text, f, fill, glow=(0, 0, 0), radius=10, stroke=0, stroke_fill=None, anchor="la"):
    layer = Image.new("RGBA", base.size)
    ImageDraw.Draw(layer).text(xy, text, font=f, fill=glow + (220,), anchor=anchor,
                               stroke_width=stroke + 6, stroke_fill=glow + (220,))
    base.alpha_composite(layer.filter(ImageFilter.GaussianBlur(radius)))
    ImageDraw.Draw(base).text(xy, text, font=f, fill=fill, anchor=anchor,
                              stroke_width=stroke, stroke_fill=stroke_fill)


def dashed_curve(draw, points, width, color, dash=22, gap=14):
    seg, on, left = [], True, dash
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        length = math.dist((x1, y1), (x2, y2))
        t = 0.0
        while t < length:
            step = min(left, length - t)
            a = (x1 + (x2 - x1) * t / length, y1 + (y2 - y1) * t / length)
            b = (x1 + (x2 - x1) * (t + step) / length, y1 + (y2 - y1) * (t + step) / length)
            if on:
                draw.line((a, b), fill=color, width=width)
            t += step
            left -= step
            if left <= 0:
                on = not on
                left = dash if on else gap


def bezier(p0, p1, p2, n=60):
    return [((1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t * t * p2[0],
             (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t * t * p2[1])
            for t in (i / n for i in range(n + 1))]


def build(bg_path, ui_path):
    cover = background(bg_path)
    draw = ImageDraw.Draw(cover)

    # 游戏小地图：1440p 下圆心 (193,165) 半径 123 -> 1080p 缩放 0.75
    mx, my, mr = 193 * .75, 165 * .75, 123 * .75 + 10
    ring = Image.new("RGBA", (W, H))
    ImageDraw.Draw(ring).ellipse((mx - mr, my - mr, mx + mr, my + mr), outline=GOLD + (255,), width=14)
    cover.alpha_composite(ring.filter(ImageFilter.GaussianBlur(8)))
    draw.ellipse((mx - mr, my - mr, mx + mr, my + mr), outline=GOLD, width=6)

    # 右侧：倾斜的软件界面卡片
    ui = Image.open(ui_path).convert("RGB")
    ui = ui.resize((820, round(820 * ui.height / ui.width)), Image.Resampling.LANCZOS)
    card = Image.new("RGB", (ui.width + 12, ui.height + 12), GOLD)
    card.paste(ui, (6, 6))
    card = rounded(card, 22)
    card = card.rotate(-5, resample=Image.Resampling.BICUBIC, expand=True)
    cx, cy = W - card.width - 26, 318
    sh, pad = shadow_of(card, 26, 200, grow=6)
    black = Image.new("RGBA", sh.size, (0, 0, 0, 255))
    black.putalpha(sh)
    cover.alpha_composite(black, (cx - pad + 18, cy - pad + 26))
    cover.alpha_composite(card, (cx, cy))

    # 虚线箭头：小地图 -> 大地图卡片
    path = bezier((mx + mr + 14, my + 30), (760, 120), (cx + 140, cy + 70))
    dashed_curve(draw, path, 7, GOLD)
    (ex, ey), (px, py) = path[-1], path[-4]
    ang = math.atan2(ey - py, ex - px)
    tip = [(ex + 10 * math.cos(ang), ey + 10 * math.sin(ang)),
           (ex - 34 * math.cos(ang - .5), ey - 34 * math.sin(ang - .5)),
           (ex - 34 * math.cos(ang + .5), ey - 34 * math.sin(ang + .5))]
    draw.polygon(tip, fill=GOLD)
    glow_text(cover, (mx + mr + 30, my + 92), "读取小地图", font(40), (255, 236, 190), radius=8)

    # 左侧标题区
    icon = Image.open(ROOT / "assets" / "app.png").convert("RGBA").resize((150, 150), Image.Resampling.LANCZOS)
    cover.alpha_composite(icon, (90, 400))
    glow_text(cover, (260, 418), "APbetterMap", font(46), GOLD, radius=6)
    glow_text(cover, (82, 575), "蓝原更好的地图", font(124), (255, 255, 255),
              glow=(10, 20, 40), radius=16, stroke=4, stroke_fill=(10, 18, 34))
    glow_text(cover, (92, 740), "《蓝色星原：旅谣》外置实时大地图", font(46, bold=False), (225, 232, 245),
              radius=8)
    x = 92
    for text in ("小地图实时定位", "互动地图点位", "免费开源"):
        x = pill(draw, (x, 830), text, size=30) + 16

    # 右上角角标
    tag = "只读截屏 · 不抢焦点"
    tf = font(30)
    tw = draw.textlength(tag, font=tf)
    draw.rounded_rectangle((W - tw - 90, 44, W - 40, 102), 29, fill=GOLD)
    draw.text((W - 65 - tw / 2 - 0, 73), tag, font=tf, fill=(27, 20, 8), anchor="mm")
    return cover.convert("RGB")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bg", type=Path, required=True)
    parser.add_argument("--ui", type=Path, default=ROOT / "docs" / "screenshot-main.png")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    cover = build(args.bg, args.ui)
    cover.save(args.out / "cover_1920x1080.jpg", quality=95)
    print("封面已生成：", args.out)


if __name__ == "__main__":
    main()
