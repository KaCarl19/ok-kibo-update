"""奇波资料：名字、进化、推荐因子、工种评分区间（世界 1 的）、评分档。只读本机一个文件，不碰游戏，不产生键鼠输入。

规则和清单只认下面 Facts 这几样。以后换成 AI 通道的资料库（src/kibo/channel/knowledge.py），照着实现一份就能换。
资料由 tools/build_petbox_data.py 从本机解包产物整理，只留本机；没有就是 NOTHING，问什么都答「不知道」，不猜。
野外抓不抓得到，看同一个文件夹里的资料库（knowledge.sqlite 的 habitat），不另外存一份。
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

ROOT = Path(__file__).resolve().parents[3] / "user_data" / "game_data"
FILE, SCHEMA = "petbox.json", 1
LIBRARY = "knowledge.sqlite"
MAX_FORMS = 9           # 一条进化线最多走这么多步，资料写成一个圈也不会转不出来


@dataclass(frozen=True)
class Species:
    id: int
    name: str
    line: int = 0                   # 进化系，0 = 不知道
    stage: int = 0                  # 成长时期，越大越靠后
    next: int = 0                   # 下一个形态，0 = 没有
    rarity: int = 0                 # 阶别
    codex: bool = False             # 图鉴里有这一种
    unique: bool = False            # 物种本身就是特殊个体（剧情、活动给的）
    releasable: bool = True         # 游戏让不让放生
    element: int = 0                # 主属性
    role: int = 0                   # 战斗定位
    good: frozenset = frozenset()   # 推荐因子
    labour: tuple = ()              # ((工种, 最低分, 最高分), …)，世界 1 得到的；再高的用 work_score.span 加
    wild: bool | None = None        # 它，或者能长成它的，平时在野外（群落、站着的、首领）抓得到；None = 没有资料，不知道


class Facts(Protocol):
    version: str                    # 哪个游戏版本的资料，"" = 没有资料
    per_box: int                    # 一间小屋几格，0 = 不知道

    def species(self, sid) -> Species | None: ...
    def everyone(self) -> tuple[Species, ...]: ...
    def named(self, name: str) -> tuple[int, ...]: ...    # 叫这个名字的全给出来，同名的不替你挑
    def label(self, kind: str, key: int) -> str: ...      # labour/talent/element/role/aptitude/hobby/factor 的中文名
    def floor(self, species: Species, grade: int) -> int: ...   # 评分字母换成最低分，跨物种才能比


class Book:
    """一份读进内存的资料。wild 是野外抓得到的那些编号，None = 不知道。"""

    def __init__(self, raw, wild=None):
        self.version = str(raw.get("version") or "")
        self.per_box = int(raw.get("per_box") or 0)
        self._labels = {kind: {int(k): str(v) for k, v in names.items()} for kind, names in raw.get("labels", {}).items()}
        self._tiers = {key: tuple(map(int, lows)) for key, lows in raw.get("tiers", {}).items()}
        self._species, self._names = {}, defaultdict(list)
        grown = {row["id"]: row.get("next") for row in raw.get("species", ())}
        caught, fresh = set(wild or ()), set(wild or ())
        while fresh := {grown.get(sid) for sid in fresh} - caught - {None, 0}:          # 抓得到小的，就养得出大的
            caught |= fresh
        for row in raw.get("species", ()):
            row = {**row, "wild": None if wild is None else row["id"] in caught}
            names = [row["name"], *row.pop("also", ())]
            row["good"] = frozenset(row.get("good", ()))
            row["labour"] = tuple(tuple(job) for job in row.get("labour", ()))
            one = Species(**row)
            self._species[one.id] = one
            for name in names:
                self._names[name].append(one.id)

    def species(self, sid):
        return self._species.get(sid)

    def everyone(self):
        return tuple(self._species.values())

    def named(self, name):
        return tuple(self._names.get(name.strip(), ()))

    def label(self, kind, key):
        return self._labels.get(kind, {}).get(key, "")

    def floor(self, species, grade):
        lows = self._tiers.get(f"{species.stage}|{species.rarity}", ())
        return lows[grade - 1] if 1 <= grade <= len(lows) else 0


NOTHING = Book({})


def load(root=None) -> Book:
    """本机最新的一份资料；没有、写坏了、格式不认识，都当没有。"""
    try:
        folders = [p for p in Path(ROOT if root is None else root).iterdir() if p.name.isdigit()]
    except OSError:
        return NOTHING
    for folder in sorted(folders, key=lambda p: -int(p.name)):
        try:
            raw = json.loads((folder / FILE).read_text(encoding="utf-8"))
            book = Book(raw, _wild(folder / LIBRARY))
            if raw["schema"] == SCHEMA and book.version and book.everyone():
                return book
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return NOTHING


def _wild(path):
    """平时在野外抓得到的编号。剧情、任务里才出来的（hidden），做完任务就换掉的那一批（phase 1），都不算。读不了、是空的，是 None。"""
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as file:
            return frozenset(sid for sid, in file.execute("SELECT DISTINCT pet FROM habitat WHERE hidden = 0 AND phase != 1")) or None
    except sqlite3.Error:
        return None


def grows_into(facts: Facts, young, old) -> bool:
    """young 就是 old，或者以后能长成 old。"""
    for _ in range(MAX_FORMS):
        if young == old:
            return True
        one = facts.species(young)
        if one is None or not one.next:
            return False
        young = one.next
    return False
