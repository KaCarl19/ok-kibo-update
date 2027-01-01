"""游戏的扫描范围是不是变大了：看奇波蛋的图标第一次冒出来时离人多远。只读跑图记录，要不要跟着改由 scan_auto 定。约定见 docs/spec/scan-range.md。

切人扫一下，范围里的蛋才冒出图标，图标下面写着米数，所以头一眼的米数就在范围的边以内。2026-12-24 到 27 九趟真记录 121 回，范围是 100 米，最远 115 米（冒出来到读出数，人还在往外飞）。
只认得出两百米以内的数（nest_gauge.TOP_M），所以只能说「至少有这么远」。特殊奇波太少，不拿来当证据。
"""
from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path

from src.kibo import game_version, scan_range

logger = logging.getLogger(__name__)
FILE = Path(__file__).resolve().parents[2] / "user_data" / "scan_seen.json"
FIT_M, APART_M = 6., 12.                # 米数和算出来的差不到这么多才算是那个蛋；第二像的还得差这么多，不然说不准是哪个
OVER_M, NEED = 30., 3                   # 比设的远这么多，有这么多回，才说范围变大了
KEEP, STEP_M = 8, 50                    # 记最近几趟；提议的数凑成整五十
EARLY_S = 6.                            # 开跑头几秒就看到的，是上一趟留下的图标，不是刚冒出来的


def firsts(run, light=None, nests=None):
    """这一趟里每个蛋头一回冒出来，写着几米。只算头一回：冒出来以后飞远了，图标到 150 米还在，隔一阵再看到的说明不了什么。
    分不清是哪个的那几眼，有可能的几个都算看到了：不然飞远了才分得清，就成了头一眼一百四十米。light、nests 测试用：这张图的数据包，它的蛋点 [(编号, x, y, 高)]，底图像素、世界米。"""
    met, spots, region, found = set(), {}, None, []
    with open(Path(run) / "log.jsonl", "rb") as stream:
        for line in stream:
            if not line.endswith(b"\n") or b'"nest_at"' not in line and b'"located_fix"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if "nest_at" not in row:
                region = row.get("region") or region
                continue
            if region not in spots:
                spots[region] = nests(region) if nests else _nests(region)
            for metres in row["nest"].get("eggs", ()):
                egg, near = _which(spots[region], row["nest_at"], row["nest_guess"][0], metres)
                if egg is not None and (region, egg) not in met and row.get("t", EARLY_S) >= EARLY_S:
                    found.append(metres)
                met.update((region, one) for one in near)
    return found


def _nests(region):
    from src.kibo import egg_sightings
    known = egg_sightings._map(region)
    if known is None:
        return None
    data, rows = known
    return data.scale, [(row["id"], *data.pixel(row["x"], row["z"]), row["y"]) for row in rows]


def _which(known, at, height, metres):
    """写着这个米数的是哪个蛋（说不准是 None），和有可能的那几个。"""
    if known is None or metres is None:
        return None, ()
    scale, rows = known
    off = sorted((abs(math.hypot(math.dist((x, y), at) * scale, z - height) - metres), egg) for egg, x, y, z in rows)
    return (off[0][1] if off and off[0][0] <= FIT_M and (len(off) < 2 or off[1][0] >= APART_M) else None), [egg for gap, egg in off if gap < APART_M]


def _version():
    """现在玩的那个服，游戏是哪一版。"""
    return game_version.last_seen(lang=game_version.server() or game_version.CN)


def _read(path):
    try:
        kept = json.loads(Path(path).read_text(encoding="utf-8"))
        return [one for one in kept if isinstance(one, dict) and isinstance(one.get("far"), list) and all(type(m) in (int, float) for m in one["far"])]
    except (OSError, ValueError, TypeError):
        return []


def learn(run, path=None, **known) -> None:
    """一趟跑完，把远的那几回记下来。出错只记日志，不影响跑图。"""
    path = Path(FILE if path is None else path)
    try:
        far = sorted(firsts(run, **known), reverse=True)[:10]
        if not far:
            return
        name = Path(run).name
        kept = [one for one in _read(path) if one.get("run") != name][1 - KEEP:] + [{"run": name, "far": far, "game": _version()}]
        path.parent.mkdir(parents=True, exist_ok=True)
        draft = path.with_suffix(".tmp")
        draft.write_text(json.dumps(kept), encoding="utf-8")
        os.replace(draft, path)
    except Exception:
        logger.warning("没看成扫描范围变没变", exc_info=True)


def seen(version, base, path=None) -> int | None:
    """游戏是这一版的时候，稳稳看到过多远：第 NEED 远的那一回，往小里凑成整十。没比 base 远出 OVER_M 米的是 None。
    以前记的没写哪一版，那时候范围是 100 米，不算。"""
    far = sorted((m for one in _read(FILE if path is None else path) if one.get("game") == version for m in one["far"] if m > base + OVER_M), reverse=True)
    return min(scan_range.HIGH_M, int(far[NEED - 1] // 10 * 10)) if len(far) >= NEED else None


def hint(path=None) -> tuple | None:
    """范围多半变大了：(看到过几回, 最远几米, 提议改成几米)；没有证据是 None。只看现在这一版游戏的。照现在设的数比，所以改过以后自己就不再说。"""
    now = _version()
    over = [m for one in _read(FILE if path is None else path) if one.get("game") == now for m in one["far"] if m > scan_range.metres() + OVER_M]
    if len(over) < NEED:
        return None
    return len(over), round(max(over)), min(scan_range.HIGH_M, STEP_M * math.ceil(max(over) / STEP_M))
