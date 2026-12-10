"""生成软件图标 assets/app.ico / app.png（纯 PIL 绘制，无外部素材）。"""
import math
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
S = 1024  # 画布尺寸，最后缩小得到各尺寸


def lerp(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def vertical_gradient(size, top, bottom):
    image = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(image)
    for y in range(size):
        draw.line([(0, y), (size, y)], fill=lerp(top, bottom, y / (size - 1)) + (255,))
    return image


def rounded_mask(size, radius, inset=0):
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((inset, inset, size - 1 - inset, size - 1 - inset),
                                           radius=radius, fill=255)
    return mask


def circle_mask(size, cx, cy, r):
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((cx - r, cy - r, cx + r, cy + r), fill=255)
    return mask


def blob(draw, cx, cy, r, color, seed, points=14, wobble=.22):
    pts = []
    for i in range(points):
        a = 2 * math.pi * i / points
        k = 1 + wobble * math.sin(a * 3 + seed) * math.cos(a * 2 - seed * .7)
        pts.append((cx + r * k * math.cos(a), cy + r * k * math.sin(a)))
    draw.polygon(pts, fill=color)


def terrain(size, cx, cy, r):
    """圆形小地图里的地形：草地、山地、湖泊、河流、道路、等高线。"""
    image = Image.new("RGBA", (size, size), (44, 104, 86, 255))
    draw = ImageDraw.Draw(image)
    blob(draw, cx - r * .35, cy - r * .30, r * .55, (66, 132, 96, 255), 1.3)
    blob(draw, cx + r * .40, cy + r * .35, r * .50, (78, 145, 101, 255), 2.1)
    blob(draw, cx + r * .10, cy - r * .55, r * .35, (104, 160, 104, 255), .4)
    blob(draw, cx - r * .45, cy + r * .45, r * .38, (58, 120, 92, 255), 3.3)
    # 湖泊 + 河流
    blob(draw, cx + r * .52, cy - r * .40, r * .30, (56, 178, 196, 255), 5.0, wobble=.3)
    river = [(cx + r * .35, cy - r * .25), (cx + r * .15, cy + r * .05), (cx + r * .25, cy + r * .30),
             (cx + r * .05, cy + r * .62), (cx - r * .10, cy + r * 1.1)]
    draw.line(river, fill=(56, 178, 196, 255), width=round(r * .09), joint="curve")
    image = image.filter(ImageFilter.GaussianBlur(r * .012))
    draw = ImageDraw.Draw(image)
    # 等高线
    for i, (ox, oy, rr) in enumerate(((-.35, -.30, .42), (-.35, -.30, .28), (.40, .35, .38),
                                      (.40, .35, .22), (-.45, .45, .25))):
        x, y, q = cx + r * ox, cy + r * oy, r * rr
        draw.ellipse((x - q, y - q * .8, x + q, y + q * .8), outline=(255, 255, 255, 40),
                     width=max(2, round(r * .012)))
    # 小路
    road = [(cx - r * 1.1, cy + r * .10), (cx - r * .55, cy + r * .02), (cx - r * .15, cy + r * .16),
            (cx + r * .05, cy + r * .02), (cx + r * .45, cy + r * .12), (cx + r * 1.1, cy - r * .05)]
    draw.line(road, fill=(226, 205, 150, 230), width=round(r * .055), joint="curve")
    return image


def star(draw, cx, cy, r, color):
    inner = r * .28
    pts = []
    for i in range(8):
        a = -math.pi / 2 + i * math.pi / 4
        q = r if i % 2 == 0 else inner
        pts.append((cx + q * math.cos(a), cy + q * math.sin(a)))
    draw.polygon(pts, fill=color)


def build():
    base = vertical_gradient(S, (30, 62, 104), (12, 22, 42))
    icon = Image.new("RGBA", (S, S))
    icon.paste(base, (0, 0), rounded_mask(S, 230, inset=24))
    # 顶部柔光
    glow = Image.new("RGBA", (S, S))
    ImageDraw.Draw(glow).ellipse((S * .05, -S * .35, S * .95, S * .45), fill=(120, 170, 230, 70))
    glow = glow.filter(ImageFilter.GaussianBlur(60))
    icon.alpha_composite(Image.composite(glow, Image.new("RGBA", (S, S)), rounded_mask(S, 230, inset=24)))

    cx, cy, r = S * .5, S * .53, S * .33
    # 圆形小地图阴影
    shadow = Image.new("RGBA", (S, S))
    ImageDraw.Draw(shadow).ellipse((cx - r, cy - r + 22, cx + r, cy + r + 22), fill=(0, 0, 0, 140))
    icon.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(28)))
    land = terrain(S, cx, cy, r)
    # 边缘暗角，像游戏小地图
    vignette = Image.new("L", (S, S), 0)
    ImageDraw.Draw(vignette).ellipse((cx - r, cy - r, cx + r, cy + r), fill=255)
    vignette = ImageChops.multiply(vignette, Image.radial_gradient("L").resize((S, S)).point(lambda v: 255 - v * .5))
    dark = Image.new("RGBA", (S, S), (8, 20, 30, 255))
    land = Image.composite(land, dark, vignette.filter(ImageFilter.GaussianBlur(30)))
    icon.paste(land, (0, 0), circle_mask(S, cx, cy, r))
    ring = ImageDraw.Draw(icon)
    ring.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(236, 244, 255, 235), width=18)
    ring.ellipse((cx - r - 16, cy - r - 16, cx + r + 16, cy + r + 16), outline=(140, 190, 240, 90), width=6)

    # 视野扇形
    cone = Image.new("RGBA", (S, S))
    ImageDraw.Draw(cone).pieslice((cx - r * .8, cy - r * .8, cx + r * .8, cy + r * .8), -130, -50,
                                  fill=(255, 255, 255, 60))
    icon.alpha_composite(Image.composite(cone.filter(ImageFilter.GaussianBlur(10)),
                                         Image.new("RGBA", (S, S)), circle_mask(S, cx, cy, r)))

    # 金色玩家箭头（带阴影、高光面）
    k = S / 1024
    arrow = [(cx, cy - 150 * k), (cx + 100 * k, cy + 105 * k), (cx, cy + 55 * k), (cx - 100 * k, cy + 105 * k)]
    sh = Image.new("RGBA", (S, S))
    ImageDraw.Draw(sh).polygon([(x + 10 * k, y + 18 * k) for x, y in arrow], fill=(0, 0, 0, 160))
    icon.alpha_composite(sh.filter(ImageFilter.GaussianBlur(14)))
    d = ImageDraw.Draw(icon)
    d.polygon(arrow, fill=(246, 200, 110, 255))
    d.polygon([arrow[0], arrow[2], arrow[3]], fill=(214, 158, 64, 255))
    d.line(arrow + [arrow[0]], fill=(255, 247, 226, 255), width=round(14 * k), joint="curve")

    # 右上角四角星 + 小星
    sparkle = Image.new("RGBA", (S, S))
    sd = ImageDraw.Draw(sparkle)
    star(sd, S * .79, S * .21, S * .105, (255, 236, 180, 255))
    star(sd, S * .885, S * .335, S * .04, (200, 225, 255, 230))
    halo = Image.new("RGBA", (S, S))
    ImageDraw.Draw(halo).ellipse((S * .69, S * .11, S * .89, S * .31), fill=(255, 220, 140, 110))
    icon.alpha_composite(halo.filter(ImageFilter.GaussianBlur(30)))
    icon.alpha_composite(sparkle)
    return icon


def main():
    out = ROOT / "assets"
    out.mkdir(exist_ok=True)
    icon = build()
    icon.resize((512, 512), Image.Resampling.LANCZOS).save(out / "app.png")
    sizes = [(s, s) for s in (16, 20, 24, 32, 40, 48, 64, 128, 256)]
    icon.resize((256, 256), Image.Resampling.LANCZOS).save(out / "app.ico", sizes=sizes)
    print("已生成", out / "app.ico")


if __name__ == "__main__":
    main()
