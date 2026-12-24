"""把地图坐标写成人话：「新芽山谷，唤雷遗迹传送点东边 120 米」。只读随包的点位表，界面和通知都用它，不把坐标数字给用户看。"""
from __future__ import annotations

from functools import lru_cache
import logging
from math import atan2, hypot, isfinite, pi

from apmap.bsm.render import METERS_PER_PIXEL

MAPS = {"xysg": "新芽山谷", "fls": "弗利斯城邦", "xll": "夏露露村"}
BESIDE_M = 20.
WAYS = ("东", "东南", "南", "西南", "西", "西北", "北", "东北")      # 大地图上 x 往东变大，y 往南变大
UNKNOWN = "还说不出地名"


@lru_cache(maxsize=1)
def portals() -> dict:
    """地图 → ((名字, x, y), …)。能传送过去的 28 个，不算通往别的图的出入口。第一次调用读盘约 50 毫秒，之后不再读。"""
    from src.kibo import susu
    found = {}
    try:
        for p in susu.load().points:
            if p.category == "transfer" and p.sub in ("transfer", "subTransfer"):
                found.setdefault(p.region, []).append((p.name.split("·")[0], p.x, p.y))
    except (OSError, ValueError, LookupError):
        logging.getLogger(__name__).warning("点位表读不出来，发现的地方先说不出地名", exc_info=True)
    return {region: tuple(rows) for region, rows in found.items()}


def length(metres: float) -> str:
    """120 米、1.2 公里。"""
    tens = int(metres / 10 + .5) * 10
    return f"{tens} 米" if tens < 1000 else f"{metres / 1000:.1f}".removesuffix(".0") + " 公里"


def near(region, x, y) -> str:
    """「唤雷遗迹传送点东边 120 米」。这张图里最近的传送点，不说是哪张图。"""
    rows = portals().get(region)
    if not rows or not all(isinstance(v, (int, float)) and isfinite(v) for v in (x, y)):
        return UNKNOWN
    name, px, py = min(rows, key=lambda row: hypot(x - row[1], y - row[2]))
    metres = hypot(x - px, y - py) * METERS_PER_PIXEL[region]
    if metres < BESIDE_M:
        return f"就在{name}传送点旁边"
    return f"{name}传送点{WAYS[round(atan2(y - py, x - px) / (pi / 4)) % 8]}边 {length(metres)}"


def beside(region, x, y) -> str:
    """最近的传送点叫什么，没有是空的。"""
    return min(portals().get(region, ()), key=lambda row: hypot(x - row[1], y - row[2]), default=("",))[0]


def full(region, x, y) -> str:
    """「新芽山谷，唤雷遗迹传送点东边 120 米」。"""
    return "，".join(filter(None, (MAPS.get(region), near(region, x, y))))
