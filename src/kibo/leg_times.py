"""群落循环里从一处到下一处，路上真花了几秒。每走成一程记一笔，下回排路线照实测的排，没走过的照估法（hunt_plan.leg）。

估法不知道翻一座小山要多花多久：估十六秒的一程真走了三十九秒，排出来的路线就绕（20261229_171455 第 11 处）。约定见 docs/spec/fight.md「路上」。
自己走过的存在本机 user_data/hunt_legs.json；assets/hunt_legs.json 是开发时量的，随包带着作底，自己走过的那一程就听自己的。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
SHIPPED, FILE = ROOT / "assets" / "hunt_legs.json", ROOT / "user_data" / "hunt_legs.json"
KEEP = 3                        # 一程留最近几回，取中间那个：偶尔认不出位置、绕了一圈的不算数
MOST_S = 150.                   # 比这还久的是中间出了别的事，不记


def _read(path):
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {region: {leg: [float(one) for one in some][-KEEP:] for leg, some in legs.items() if isinstance(some, list) and some and all(isinstance(one, (int, float)) for one in some)}
            for region, legs in found.items() if isinstance(legs, dict)} if isinstance(found, dict) else {}


class Book:
    """一张图上走过的那几程。"""

    def __init__(self, region):
        self.region = region

    def known(self):
        """{(从哪一处的 key, 到哪一处的 key): 几秒}。"""
        legs = {**_read(SHIPPED).get(self.region, {}), **_read(FILE).get(self.region, {})}
        return {tuple(leg.split(">", 1)): median(some) for leg, some in legs.items() if ">" in leg}

    def add(self, before, spot, seconds):
        """走成了一程，记下来。写不进去不要紧，下回照旧估。"""
        if before == spot or not 0. <= seconds <= MOST_S:
            return
        try:
            FILE.read_bytes()
        except FileNotFoundError:
            pass
        except OSError:             # 有这个文件、这一下读不了（别的程序占着）：不写，不然就把以前记的全盖掉了
            return
        whole = _read(FILE)
        legs = whole.setdefault(self.region, {})
        legs[f"{before}>{spot}"] = [*legs.get(f"{before}>{spot}", ()), round(seconds, 1)][-KEEP:]
        temp = FILE.with_suffix(".tmp")
        try:
            FILE.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps(whole, ensure_ascii=False), encoding="utf-8")
            os.replace(temp, FILE)
        except OSError:
            pass
