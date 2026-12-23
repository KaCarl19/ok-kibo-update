"""把几只特殊奇波存成一份清单，每张地图再画一张图，标好编号，给人拿着去找。只写本机文件，不读画面。"""
from __future__ import annotations

from datetime import datetime
from functools import lru_cache
from math import hypot
from pathlib import Path
import re

import cv2
from PIL import Image, ImageDraw, ImageFont

from src.kibo import place_text, snap
from src.kibo.records import BEIJING

SIZE, PAD = 8192, 420            # 底图多大；总图四周多留多少（底图像素）
WIDE, TALL = 1500, 1100          # 总图最大多大
NEAR, CELL = (230, 160), (470, 400)      # 细看图往左右、上下各看多远；每张占多大，下面留着写字
PAPER, STAR, PORT = (24, 26, 34), (214, 40, 80), (40, 120, 230)


def save(who, day, marks, folder, *, kinds=None, maps=None) -> Path:
    """存进 folder/<日子>_<谁>/，返回那个文件夹；存过的换成新的。kinds 是 {标记编号: 认出来是闪光还是异色}，maps 是已经读好的底图。
    一张图一两秒，放在后台叫。"""
    out = Path(folder) / re.sub(r'[\\/:*?"<>|]', "_", f"{day}_{who}").rstrip(". ")
    out.mkdir(parents=True, exist_ok=True)
    rows, clock = [], lambda at: f"{datetime.fromtimestamp(at, BEIJING):%H:%M}"
    for region in place_text.MAPS:
        for mark in sorted((mark for mark in marks if mark["region"] == region), key=lambda mark: mark["first"]):
            x, y = snap.where(mark["x"], mark["y"], mark.get("snap"))
            rows.append(dict(n=len(rows) + 1, region=region, x=x, y=y, place=place_text.near(region, x, y),
                             what="，".join(filter(None, ((kinds or {}).get(mark["id"]), snap.words(mark.get("snap"))))),
                             seen=f"第一次看到 {clock(mark['first'])}，最后看到 {clock(mark['last'])}"))
    text = [f"「{who}」{day} 这一天找到的特殊奇波，一共 {len(rows)} 只。", "凌晨 4 点整张图会刷新，刷新以后就不一定还在了。时间都是北京时间。", ""]
    for row in rows:
        text += [f"{row['n']}　{place_text.MAPS[row['region']]}　{row['place']}", f"　　{row['what']}", f"　　{row['seen']}　大地图上的坐标 ({row['x']:.0f}, {row['y']:.0f})", ""]
    (out / "清单.txt").write_text("\n".join([*text, "图在同一个文件夹里，圈里的数就是编号，蓝色方块是传送点。"]) + "\n", encoding="utf-8")
    for region in dict.fromkeys(row["region"] for row in rows):
        _draw(region, [row for row in rows if row["region"] == region], (maps or {}).get(region) or _map(region)).save(
            out / f"{place_text.MAPS[region]}.jpg", quality=90)
    return out


def _map(region):
    from src.kibo.map_service import APMAP_DIR  # noqa: F401  带上底图模块的位置
    from bsm.mapdata import MapData
    return MapData(region)


@lru_cache(maxsize=8)
def _font(size):
    for name in ("msyhbd.ttc", "msyh.ttc", "simhei.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _star(draw, x, y, radius, n):
    draw.ellipse([x - radius, y - radius, x + radius, y + radius], fill=STAR, outline="white", width=3)
    draw.text((x, y), str(n), font=_font(round(radius * 1.2)), fill="white", anchor="mm")


def _draw(region, rows, data):
    """上面一张总图，框进这几只和去它们最近的传送点；下面一只一张细看图。"""
    doors = {min(place_text.portals().get(region, ()), key=lambda door: hypot(door[1] - row["x"], door[2] - row["y"]), default=None) for row in rows} - {None}
    xs, ys = ([row[key] for row in rows] + [door[i] for door in doors] for i, key in ((1, "x"), (2, "y")))
    left, top = (max(0, min(SIZE - 1, round(min(values) - PAD))) for values in (xs, ys))
    right, bottom = (max(1, min(SIZE, round(max(values) + PAD))) for values in (xs, ys))
    scale = min(WIDE / (right - left), TALL / (bottom - top))
    if scale < .5:                          # 框得很大的，用缩过一半的底图，不用把上千块瓦片都读一遍
        part = data.display[2][top // 2:bottom // 2, left // 2:right // 2]
    else:
        part = data.original_crop(left, top, right, bottom)
    size = round((right - left) * scale), round((bottom - top) * scale)
    big = Image.fromarray(cv2.resize(part, size, interpolation=cv2.INTER_AREA)[:, :, ::-1])
    draw = ImageDraw.Draw(big)
    for name, x, y in doors:
        x, y = (x - left) * scale, (y - top) * scale
        draw.rectangle([x - 7, y - 7, x + 7, y + 7], fill=PORT, outline="white", width=2)
        draw.text((x + 12, y), name, font=_font(20), fill="white", anchor="lm", stroke_width=3, stroke_fill=PAPER)
    for row in rows:
        _star(draw, (row["x"] - left) * scale, (row["y"] - top) * scale, 20, row["n"])
    across = min(len(rows), max(1, WIDE // CELL[0]))
    sheet = Image.new("RGB", (max(big.width, across * CELL[0]), big.height + -(-len(rows) // across) * CELL[1]), PAPER)
    sheet.paste(big, (0, 0))
    draw = ImageDraw.Draw(sheet)
    for i, row in enumerate(rows):
        x, y = i % across * CELL[0], big.height + i // across * CELL[1]
        at = [max(0, min(SIZE - 2 * reach, round(row[key]) - reach)) for key, reach in (("x", NEAR[0]), ("y", NEAR[1]))]
        near = data.original_crop(at[0], at[1], at[0] + 2 * NEAR[0], at[1] + 2 * NEAR[1])
        sheet.paste(Image.fromarray(near[:, :, ::-1]), (x + 5, y + 5))
        _star(draw, x + 5 + row["x"] - at[0], y + 5 + row["y"] - at[1], 14, row["n"])
        draw.text((x + 8, y + 2 * NEAR[1] + 12), f"{row['n']}. {row['place']}\n{row['what'][:26]}", font=_font(17), fill="white", spacing=6)
    return sheet
