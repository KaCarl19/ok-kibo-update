"""外服的数字样板从哪读。样板是 tools/build_digit_glyphs.py 用系统字体（日服是真字体）画好的小图，约定见 docs/spec/servers.md「三种数字样板」。

国服的样板写在各个读数的文件里，不从这里走。"""
import logging
from pathlib import Path

import numpy as np

from src.kibo.servers import CN, MADE

FOLDER = Path(__file__).resolve().parents[2] / "assets" / "servers"
SPEED, NEST, MARK = "speed", "nest", "mark"         # 坐骑速度、蛋离多远、特殊奇波离多远


def load(lang, part):
    """这个服这一种读数的样板：{"glyphs", "ratios", "match"}。CN 是和国服一样，用原来的；None 是没有，一律读不出来。"""
    if lang is None or lang == CN:
        return CN
    if lang not in MADE:
        return None
    try:
        with np.load(FOLDER / f"digits_{lang}.npz", allow_pickle=False) as book:
            if part in book["same"].tolist():
                return CN
            if f"{part}_glyphs" not in book:
                return None
            found = {name: book[f"{part}_{name}"].astype(np.float32) for name in ("glyphs", "ratios", "match")}
        ok = found["glyphs"].ndim == 3 and len(found["glyphs"]) == (11 if part == NEST else 10) and found["ratios"].shape == (10,) and found["match"].shape in {SPEED: ((3,), (4,)), NEST: ((2,), (3,))}.get(part, ((2,),))
        return found if ok else None
    except FileNotFoundError:
        return None                     # 还没有样板的服
    except Exception:
        logging.getLogger(__name__).warning("数字样板读不出来，这几处当看不清", exc_info=True)
        return None
