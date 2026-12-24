"""家园资料的读取层：建筑、工种评分表、配方、物种、加成。

资料由 tools/build_home_data.py 从本机解包产物生成，放在 user_data/game_data/<资源版本>/home.json，只留本机。
别的模块只用 load() 和下面这些数据类。以后换成知识库，写一个返回同样字典的函数传给 load() 就行。
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "user_data" / "game_data"
SCHEMA = 1
DAY = 86400


class NoHomeData(RuntimeError):
    """本机没有家园资料，或者资料读不懂。"""


@dataclass(frozen=True)
class Curve:
    buff: int         # 和哪一号加成加在一起算；0 = 单独再乘一次
    table: tuple      # 评分 1 到 100 对应的万分比


@dataclass(frozen=True)
class Output:
    """每隔 seconds 秒出 count 个 item。"""
    item: str
    count: float
    seconds: float
    price: float | None = None    # 交易站基础售价；没有售价是 None
    element: int = 0

    @property
    def per_day(self):
        return DAY / self.seconds * self.count


@dataclass(frozen=True)
class PostKind:
    role: str           # 加工、锻造、采集、孵化、拾取、播种、浇水、收获、放养
    labors: tuple       # 收哪些工种；空的表示谁都行
    sizes: tuple        # 收哪些体型
    many: bool = False  # 牧场放养：一座建筑有很多个


@dataclass(frozen=True)
class Recipe:
    id: int
    name: str
    seconds: float


@dataclass(frozen=True)
class BuildingKind:
    id: int
    name: str
    kind: str           # 产出大类：加工、料理、装备、采集、孵化、耕作、牧场
    tags: dict          # line、group、type：加成用它们认建筑
    posts: tuple
    limit: tuple        # (家园几级, 再多几座)
    recipes: tuple
    output: tuple


@dataclass(frozen=True)
class Species:
    id: int
    name: str
    size: int
    labors: dict        # 工种 → (得到时最低分, 最高分)，世界 1 的；再高的用 work_score.span 加
    graze: tuple        # 放养在牧场的产物
    recommended: bool   # 游戏自带的推荐名单里有没有它


@dataclass(frozen=True)
class Bonus:
    """一条加成。同一个心得或野外设施可以带好几条，它们的 id 相同。"""
    id: int             # 心得、野外设施或天赋自己的编号
    source: str         # 心得、野外、天赋
    name: str
    effect: str         # 用时、翻倍、多得、产物
    buff: int
    merge: int          # 同一号加成有几个来源时怎么合，编号照资料里的写
    value: float
    roles: tuple
    on: tuple           # ((line/group/type/element, 编号), ...)；空的表示都算
    every: bool         # True：on 里每一条都要对上；False：对上一条就算
    output: Output | None


@dataclass(frozen=True)
class HomeData:
    version: str
    sizes: dict
    labors: dict
    curves: dict
    levels: tuple           # 每级 (家园中枢能放几只, 牧场能放几只)
    tired_below: int        # 饱腹值低于它，评分带来的加成打折
    tired_keep: float       # 打折后还剩几成
    shortest: int           # 做一件东西最少要几秒
    recommend_max: int
    quality: tuple          # 锻造：(最低分, 最高分, 能做到第几档品质)
    buildings: dict
    recipes: dict
    species: dict
    bonuses: tuple

    @classmethod
    def from_dict(cls, raw):
        try:
            if raw["kind"] != "home" or raw["schema"] != SCHEMA:
                raise ValueError("格式版本不对")
            return cls(
                str(raw["version"]), _numbered(raw["sizes"]), _numbered(raw["labors"]),
                {role: Curve(row["buff"], tuple(row["table"])) for role, row in raw["curves"].items()},
                tuple(map(tuple, raw["levels"])), raw["tired_below"], raw["tired_keep"] / 10000, raw["shortest"],
                raw["recommend_max"], tuple(map(tuple, raw["quality"])),
                {row["id"]: _building(row) for row in raw["buildings"]},
                {int(key): Recipe(int(key), row["name"], row["seconds"]) for key, row in raw["recipes"].items()},
                {row["id"]: Species(row["id"], row["name"], row["size"],
                                    {int(k): tuple(v) for k, v in row["labors"].items()},
                                    tuple(Output(**out) for out in row["graze"]), bool(row["recommended"]))
                 for row in raw["species"]},
                tuple(_bonus(row) for row in raw["bonuses"]))
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise NoHomeData(f"家园资料读不懂（{error!r}），请用 tools/build_home_data.py 重新生成。") from error


def _numbered(row):
    return {int(key): value for key, value in row.items()}


def _building(row):
    return BuildingKind(
        row["id"], row["name"], row["kind"], {key: row.get(key, 0) for key in ("line", "group", "type")},
        tuple(PostKind(p["role"], tuple(p["labors"]), tuple(p["sizes"]), bool(p.get("many"))) for p in row["posts"]),
        tuple(map(tuple, row["limit"])), tuple(row.get("recipes", ())),
        tuple(Output(**out) for out in row.get("output", ())))


def _bonus(row):
    out = row.get("output")
    return Bonus(row["id"], row["from"], row["name"], row["effect"], row["buff"], row["merge"], row["value"],
                 tuple(row["roles"]), tuple(map(tuple, row["on"])), bool(row.get("every")), Output(**out) if out else None)


def from_file(root=None):
    """默认来源：本机数据包里最新一版的 home.json；没有就是 None。"""
    root = Path(ROOT if root is None else root)
    try:
        folders = sorted((p for p in root.iterdir() if p.name.isdigit()), key=lambda p: -int(p.name))
    except OSError:
        return None
    for folder in folders:
        try:
            return json.loads((folder / "home.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            raise NoHomeData(f"家园资料读不出来（{folder / 'home.json'}），请重新生成。") from error
    return None


def load(source=from_file):
    raw = source()
    if raw is None:
        raise NoHomeData("本机没有家园资料，算不了怎么派。先用 tools/build_home_data.py 从本机解包产物生成。")
    return HomeData.from_dict(raw)
