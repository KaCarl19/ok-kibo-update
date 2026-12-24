"""奇波资料：名字、进化、推荐因子、工种评分区间（世界 1 的）、评分档。只读本机一个文件，不碰游戏，不产生键鼠输入。

规则和清单只认下面 Facts 这几样。以后换成 AI 通道的资料库（src/kibo/channel/knowledge.py），照着实现一份就能换。
资料由 tools/build_petbox_data.py 从本机解包产物整理，只留本机；没有就是 NOTHING，问什么都答「不知道」，不猜。
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

ROOT = Path(__file__).resolve().parents[3] / "user_data" / "game_data"
FILE, SCHEMA = "petbox.json", 1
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


class Facts(Protocol):
    version: str                    # 哪个游戏版本的资料，"" = 没有资料
    per_box: int                    # 一间小屋几格，0 = 不知道

    def species(self, sid) -> Species | None: ...
    def everyone(self) -> tuple[Species, ...]: ...
    def named(self, name: str) -> tuple[int, ...]: ...    # 叫这个名字的全给出来，同名的不替你挑
    def label(self, kind: str, key: int) -> str: ...      # labour/talent/element/role/aptitude/hobby/factor 的中文名
    def floor(self, species: Species, grade: int) -> int: ...   # 评分字母换成最低分，跨物种才能比


class Book:
    """一份读进内存的资料。"""

    def __init__(self, raw):
        self.version = str(raw.get("version") or "")
        self.per_box = int(raw.get("per_box") or 0)
        self._labels = {kind: {int(k): str(v) for k, v in names.items()} for kind, names in raw.get("labels", {}).items()}
        self._tiers = {key: tuple(map(int, lows)) for key, lows in raw.get("tiers", {}).items()}
        self._species, self._names = {}, defaultdict(list)
        for row in raw.get("species", ()):
            row = dict(row)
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
            book = Book(raw)
            if raw["schema"] == SCHEMA and book.version and book.everyone():
                return book
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return NOTHING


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
