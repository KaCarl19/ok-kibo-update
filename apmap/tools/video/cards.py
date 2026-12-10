"""生成标题、片尾、章节字幕和 README 横幅。"""
import argparse
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageColor, ImageDraw, ImageFont

from common import DOCS, ROOT, SIZE

GOLD = "#EBC57A"
TEXT = "#E8ECF3"
MUTED = "#AEBED3"
TITLE = "蓝原更好的地图"
SUBTITLE = "《蓝色星原：旅谣》外置实时大地图 · 只读截屏 · 不抢焦点"
CAPTIONS = {
    "locate": "读取小地图 · 实时定位",
    "follow": "跟随、朝向、轨迹",
    "layers": "点位图层 · 分类筛选",
    "search": "搜索点位 · 一键跳转",
    "nearby_done": "附近点位 · 标记完成",
    "marker": "自定义标记 · 地图缩放",
    "calibration": "自动适配分辨率与窗口",
}


@lru_cache
def font(size, bold=False):
    return ImageFont.truetype(f"C:/Windows/Fonts/msyh{'bd' if bold else ''}.ttc", size)


def background(size=SIZE):
    width, height = size
    start, end = map(ImageColor.getrgb, ("#0E1520", "#1B2B44"))
    image = Image.new("RGB", size)
    draw = ImageDraw.Draw(image)
    for y in range(height):
        color = tuple(round(a + (b - a) * y / (height - 1)) for a, b in zip(start, end))
        draw.line((0, y, width, y), fill=color)
    return image


def icon(image, xy, size):
    with Image.open(ROOT / "assets/app.png") as source:
        asset = source.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
    image.paste(asset, xy, asset)


def title_card():
    image = background()
    draw = ImageDraw.Draw(image)
    icon(image, (844, 185), 232)
    draw.text((960, 507), TITLE, font=font(106, True), fill=TEXT, anchor="mm")
    draw.text((960, 626), "APbetterMap", font=font(51, True), fill=GOLD, anchor="mm")
    draw.rounded_rectangle((915, 693, 1005, 698), 3, fill=GOLD)
    draw.text((960, 769), SUBTITLE, font=font(36), fill=MUTED, anchor="mm")
    return image


def end_card():
    image = background()
    draw = ImageDraw.Draw(image)
    icon(image, (305, 138), 106)
    draw.text((441, 190), "蓝原更好的地图", font=font(71, True), fill=TEXT, anchor="lm")
    features = (
        "实时定位、朝向与移动轨迹", "分类筛选、搜索与附近点位",
        "标记完成与自定义标记", "自动校准不同分辨率的小地图",
    )
    for i, feature in enumerate(features):
        x = 305 + i % 2 * 670
        y = 337 + i // 2 * 126
        draw.rounded_rectangle((x, y, x + 635, y + 100), 20, fill="#1B2331",
                               outline="#2C3849", width=2)
        draw.ellipse((x + 32, y + 45, x + 43, y + 56), fill=GOLD)
        draw.text((x + 62, y + 50), feature, font=font(36), fill=TEXT, anchor="lm")
    draw.text((960, 727), "github.com/KaCarl19/APbetterMap", font=font(49, True),
              fill=GOLD, anchor="mm")
    draw.text((960, 858), "非官方玩家工具 · 地图素材版权归原作者", font=font(30),
              fill=MUTED, anchor="mm")
    return image


def caption(label, left=56):
    image = Image.new("RGBA", SIZE)
    draw = ImageDraw.Draw(image)
    face = font(36, True)
    right = left + 79 + round(draw.textlength(label, font=face))
    draw.rounded_rectangle((left, 946, right, 1022), 24, fill=(19, 26, 38, 244),
                           outline="#2C3849", width=2)
    draw.rounded_rectangle((left + 22, 965, left + 29, 1003), 3, fill=GOLD)
    draw.text((left + 45, 984), label, font=face, fill=TEXT, anchor="lm")
    return image


def banner():
    image = background((1280, 400))
    draw = ImageDraw.Draw(image)
    icon(image, (99, 101), 198)
    draw.text((343, 145), TITLE, font=font(71, True), fill=TEXT, anchor="lm")
    draw.text((347, 225), "APbetterMap", font=font(35, True), fill=GOLD, anchor="lm")
    draw.text((347, 290), SUBTITLE, font=font(25), fill=MUTED, anchor="lm")
    return image


def write(out):
    out.mkdir(parents=True, exist_ok=True)
    title_card().save(out / "title.png")
    end_card().save(out / "end.png")
    for key, label in CAPTIONS.items():
        left = 240 if key in ("layers", "search", "nearby_done", "marker") else 56
        caption(label, left).save(out / f"caption_{key}.png")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--banner", action="store_true")
    args = parser.parse_args()
    if not args.out and not args.banner:
        parser.error("需要 --out 或 --banner")
    if args.out:
        write(args.out)
    if args.banner:
        DOCS.mkdir(exist_ok=True)
        banner().save(DOCS / "banner.png")
