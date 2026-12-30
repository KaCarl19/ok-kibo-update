"""首领领地记忆。只读写本机 user_data，不产生输入。

主人 2026-12-21：「绕开首领领地，一般进入首领领地上方会提示」。飞行中认出「已进入XX的领地」时，
记下当时离那只首领多远，下次开飞前排航线就按这个半径（再多留一截）绕开。没记过的首领按默认半径。
"""
from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path

DEFAULT_M = 60.   # 与规划时的首领禁飞半径一致
ABROAD_M = 120.   # 外服去捡东西时，没学到半径的按这么远绕：领地提示会读漏，学不到
MARGIN_M = 15.    # 实测的领地边界外再多留的距离
MAX_M = 250.      # 超过这么远还说「进入领地」多半是认错首领，不记
_PROMPT = re.compile(r"已进入(.{1,12}?)的领地")


def prompt_name(texts):
    """画面文字里有「已进入XX的领地」就返回 XX，否则 None。"""
    for text in texts or ():
        match = _PROMPT.search(str(text or ""))
        if match:
            return match.group(1)
    return None


def _key(xy):
    return f"{round(float(xy[0]))},{round(float(xy[1]))}"


def load(path):
    """{区域: {"x,y": 半径米}}；文件没有或坏了按空的。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    table = {}
    for region, rows in data.items():
        if isinstance(rows, dict):
            clean = {str(k): float(v) for k, v in rows.items()
                     if type(v) in (int, float) and math.isfinite(v) and 0 < v <= MAX_M}
            if clean:
                table[str(region)] = clean
    return table


def radius(table, region, boss_xy, default=DEFAULT_M):
    """这只首领要绕开的半径（米）。"""
    learned = (table or {}).get(region, {}).get(_key(boss_xy))
    return default if learned is None else max(default, learned + MARGIN_M)


def record(path, region, boss_xy, distance_m):
    """记下在离首领 distance_m 米处看到了领地提示；只会把半径往大改。返回是否改了文件。"""
    if type(distance_m) not in (int, float) or not math.isfinite(distance_m) or not 0 < distance_m <= MAX_M:
        return False
    table = load(path)
    rows = table.setdefault(str(region), {})
    key = _key(boss_xy)
    if rows.get(key, 0.) >= distance_m:
        return False
    rows[key] = round(float(distance_m), 1)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(target.suffix + ".tmp")
    temp.write_text(json.dumps(table, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temp, target)
    return True
