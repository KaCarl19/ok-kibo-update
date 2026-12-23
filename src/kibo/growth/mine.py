"""配队养成那一页要记住的：练谁、练到哪一步、自己填的数、今天刷完了哪几样、要打哪一关。

存 user_data/growth/plan.json，只留本机。读游戏的作业写的是旁边的 now.json，从来不碰这一份，所以手填的不会被下一次读冲掉。
只有界面线程改它；后台算的时候拿的是 copy()。
"""
from __future__ import annotations

import json
import logging
import os
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path

PATH = Path(__file__).resolve().parents[3] / "user_data" / "growth" / "plan.json"
KEEP_DAYS = 60          # 勾掉的留这么多天。背包隔一阵总要重读，读过以后以前勾的就不算了
logger = logging.getLogger(__name__)


@dataclass
class Mine:
    wishes: list = field(default_factory=list)       # 练谁，前面的先练：{"hero": 编号, "goal": 哪一种目标, "own": 自己填的目标, "kibo", "gears": 要不要一起练}
    heroes: dict = field(default_factory=dict)       # 自己填的角色：{编号: {"level": [几级, 几时填的], …}}。named 是看的时候认不出、由用户说了是谁的
    stock: dict = field(default_factory=dict)        # 自己填的材料：{材料: [多少, 几时填的]}
    set: dict = field(default_factory=dict)          # 怎么算：per_day、reach、player、crisis，和只管一天的 spare: [哪天, 多少, 几时填的]
    ticks: list = field(default_factory=list)        # 刷完的：{"id": 副本, "times": 几次, "at": 几时, "day": 游戏日}
    today: dict = field(default_factory=dict)        # 今天这一份：{"day", "of": 照什么算的, "rows": […]}
    home: bool = False                               # 首页上摆不摆「今天该刷」
    fight: dict = field(default_factory=dict)        # 推荐队伍选的关：{"id": 关卡, "tier": 世界等级}

    def copy(self) -> Mine:
        return deepcopy(self)

    def fill_hero(self, key: str, values: dict, at: str) -> None:
        """记下一个角色的几样。值是 None 的那一样不再自己填，听读到的。"""
        rows = self.heroes.setdefault(key, {})
        for name, value in values.items():
            rows.pop(name, None)
            if value is not None:
                rows[name] = [value, at]
        if not rows:
            del self.heroes[key]

    def fill_stock(self, key: str, count: int | None, at: str) -> None:
        self.stock.pop(key, None)
        if count is not None:
            self.stock[key] = [int(count), at]


def _filled(rows) -> dict:
    """「值加上几时填的」这种写法，不对的那几条去掉。"""
    return {key: row for key, row in rows.items() if isinstance(row, list) and len(row) == 2 and type(row[0]) is int and isinstance(row[1], str)}


def load(path=None) -> Mine:
    """存过的那份。没存过是空的；读不出来就挪到旁边留着（里面有手填的数），从空的开始。"""
    path, mine = Path(path or PATH), Mine()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("不是一份名单")
    except FileNotFoundError:
        return mine
    except (OSError, ValueError):
        logger.warning("养成那一份读不出来，挪到旁边，从空的开始", exc_info=True)
        try:
            os.replace(path, path.with_name(f"{path.stem}.坏了{datetime.now():%Y%m%d%H%M%S}.json"))
        except OSError:
            pass
        return mine
    for each in fields(Mine):
        value = raw.get(each.name)
        if type(value) is type(getattr(mine, each.name)):
            setattr(mine, each.name, value)
    mine.stock = _filled(mine.stock)
    mine.heroes = {key: rows for key, given in mine.heroes.items() if isinstance(given, dict) and (rows := _filled(given))}
    mine.wishes = [one for one in mine.wishes if isinstance(one, dict) and isinstance(one.get("hero"), str) and isinstance(one.get("goal"), str)]
    mine.ticks = [one for one in mine.ticks if isinstance(one, dict) and {"id", "times", "at", "day"} <= one.keys()]
    if not isinstance(mine.today.get("rows"), list):
        mine.today = {}
    return mine


def save(mine: Mine, path=None) -> None:
    """先写到旁边再换过去，写到一半断电也不会丢掉原来的。"""
    path = Path(path or PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name(path.name + ".tmp")
    fresh.write_text(json.dumps(asdict(mine), ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
    os.replace(fresh, path)
