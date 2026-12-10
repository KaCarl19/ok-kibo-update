"""生成无窗口的地图预览。"""
import argparse
from collections import Counter
from pathlib import Path
import sys

import cv2
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bsm.mapdata import MapData, REGIONS
from bsm.poi import POIIndex, enabled
from bsm.render import BACKGROUND, pin, scale_pill, screen_point, ui_font, viewport_image
from bsm.theme import C
from bsm.widgets import ROW_HEIGHT, Row, layer_groups, row_color

TABS = ("图层", "搜索", "附近", "标记")


def render(region, center, zoom, width, height, index=None):
    output = Image.new("RGB", (width, height), BACKGROUND)
    visible = viewport_image(MapData(region), center, zoom, width, height)
    if visible:
        image, x, y = visible
        output.paste(image, (x, y))
    index = index if index is not None else POIIndex.load(region)
    points = index.visible(center, zoom, width, height, {}, set(), False)
    for point in reversed(points):
        x, y = screen_point(point.x, point.y, center, zoom, width, height)
        icon = pin(point.category)
        output.paste(icon, (round(x-icon.width/2), round(y-icon.height/2)), icon)
    scale = scale_pill(region, zoom)
    output.paste(scale, (10, height-9-scale.height), scale)
    return output


def mock_window(region, center, zoom, width, height, tab):
    index = POIIndex.load(region)
    sidebar, top, bottom = 282, 64, 28
    output = Image.new("RGB", (width+sidebar, height+top+bottom), C.PANEL)
    output.paste(render(region, center, zoom, width, height, index), (sidebar, top))
    draw = ImageDraw.Draw(output)
    font = ui_font(13)

    def label(x, y, value, color=C.TEXT):
        draw.text((x, y), value, font=font, fill=color, anchor="lm")

    def button(x, y, value, fill=C.FIELD):
        size = round(font.getlength(value))+20
        draw.rounded_rectangle((x, y, x+size, y+27), radius=9, fill=fill)
        label(x+10, y+14, value)
        return x+size+5

    draw.rectangle((0, 0, output.width, 24), fill=C.FIELD)
    label(10, 12, "蓝原更好的地图 · APbetterMap")
    x = 8
    for text in ("收起侧栏", "自动", "跟随：开", "回到当前位置", "−", "+"):
        x = button(x, 30, text, "#28574F" if text == "跟随：开" else C.FIELD)
    draw.ellipse((x+4, 39, x+13, 48), fill="#65D5A1")
    label(x+20, 44, "定位状态", C.MUTED)
    x = 8
    for name in TABS:
        x = button(x, top+3, name, C.SELECTED if name == tab else C.FIELD)

    totals = Counter(p.category for p in index.points)
    nearby = index.nearby(*center, {}, set())
    point = nearby[0][0] if nearby else index.points[0]
    rows = {
        "搜索": [Row(p.name, p.category, p.category) for p in index.search("传送")][:20],
        "附近": [Row(p.name, p.category, f"{d:.0f} 像素 · {a}") for p, d, a in nearby],
        "标记": [Row("探索路线", "自定义标记"), Row("回程入口", "自定义标记")],
    }
    y = top+35
    if tab == "图层":
        rows[tab] = [Row("隐藏已完成 (H)", toggle=False)]
        for header, group in layer_groups(totals.keys() | {"自定义标记"},
                                          totals, Counter(), lambda c: enabled(c, {})):
            rows[tab].extend((header, *group))
    else:
        button(8, y, {"搜索": "传送", "附近": "以玩家位置为准",
                      "标记": "在视图中心添加"}[tab])
        y += 32

    card = top+height-115
    draw.rectangle((8, y, sidebar-8, card-7), fill=C.FIELD)
    for i, row in enumerate(rows[tab][:max(0, (card-7-y)//ROW_HEIGHT)]):
        if i in (1, 2):
            draw.rounded_rectangle((11, y+1, sidebar-11, y+31), 7,
                                   fill=C.SELECTED if i == 1 else C.HOVER)
        right, left = sidebar-18, 18
        if row.toggle is not None:
            draw.rounded_rectangle((right-26, y+9, right, y+23), 7, fill=C.ON if row.toggle else C.OFF)
            knob = right-7 if row.toggle else right-19
            draw.ellipse((knob-4, y+12, knob+4, y+20), fill=C.TEXT)
            right -= 34
        if row.suffix:
            right -= round(font.getlength(row.suffix))
            label(right, y+16, row.suffix, C.MUTED)
            right -= 8
        if row.category:
            icon = pin(row.category)
            output.paste(icon, (15, y+6), icon)
            left = 41
        name = row.label
        if font.getlength(name) > right-left:
            while name and font.getlength(name+"…") > right-left:
                name = name[:-1]
            name += "…"
        label(left, y+16, name, row_color(row))
        y += ROW_HEIGHT

    draw.rectangle((8, card, sidebar-8, card+61), fill=C.FIELD)
    icon = pin(point.category)
    output.paste(icon, (15, card+8), icon)
    for i, text in enumerate((point.name, point.category, f"坐标 {point.x:.0f}, {point.y:.0f}")):
        label(42, card+12+i*18, text)
    x = button(8, card+65, "标记完成")
    button(x, card+65, "在地图上居中")
    label(10, top+height-10, "点位来自游戏配置，可能有未开放的", C.MUTED)
    label(10, top+height+14, f"{REGIONS[region]}  ·  已定位", C.MUTED)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成地图点位预览 PNG")
    parser.add_argument("region", choices=REGIONS)
    parser.add_argument("x", type=float)
    parser.add_argument("y", type=float)
    parser.add_argument("zoom", type=float)
    parser.add_argument("output", type=Path)
    parser.add_argument("--width", type=int, default=900)
    parser.add_argument("--height", type=int, default=650)
    parser.add_argument("--sidebar-dir", type=Path, help="为五个侧栏标签分别生成完整窗口模拟图")
    args = parser.parse_args()
    if min(args.zoom, args.width, args.height) <= 0:
        parser.error("缩放和图像宽高必须大于零")
    cv2.setNumThreads(2)
    render(args.region, (args.x, args.y), args.zoom, args.width, args.height).save(args.output)
    if args.sidebar_dir:
        args.sidebar_dir.mkdir(parents=True, exist_ok=True)
        for tab, stem in zip(TABS, ("layers", "search", "nearby", "markers")):
            mock_window(args.region, (args.x, args.y), args.zoom, args.width, args.height,
                        tab).save(args.sidebar_dir / f"preview_{stem}.png")
