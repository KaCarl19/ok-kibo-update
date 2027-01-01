"""今天开出来的宝箱怪里，有没有特殊的（闪光这些）。约定见 docs/spec/chests.md「特殊的宝箱怪」。

宝箱怪一跳出来软件就跑开，它归了位以后，头上照样有特殊奇波的图标。它不住在刷新点上，以前只会写成「没看清」。
这里拿今天的宝箱账（chest_book）去对标记本（kibo_marks）：开出过宝箱怪的地方，后来又在旁边看到了图标，就是它。只读账，不碰游戏。
"""
from __future__ import annotations

from src.kibo import chest_book

REGIONS = "xysg", "fls"
CODE = "500602"                  # 宝箱怪是哪种奇波（species_index）


def settle(store=None) -> list:
    """对一遍，返回新认准的那几条标记。跑着的时候每看完一处宝箱叫一次；界面上标记变了也叫一次，他自己走过去看到的也算。"""
    if store is None:
        from src.kibo.kibo_marks import KiboMarks
        store = KiboMarks.shared()
    made = []
    for region in REGIONS:
        if not store.waits_for_mimic(region):                  # 没有还没认准的，就不去读宝箱账
            continue
        spots = [(spot.id, spot.x, spot.y, spot.at.timestamp()) for spot in chest_book.known(region) if spot.state == chest_book.MIMIC and spot.at is not None]
        made += store.mimics(region, spots) if spots else []
    return made


def chest(mark):
    """这条标记是哪一处宝箱开出来的（chest_book.Spot）。不是宝箱怪、这一版没有那一处的，是 None。"""
    number = mark.get("mimic")
    return next((spot for spot in chest_book.spots(mark["region"]) if spot.id == number), None) if number else None
