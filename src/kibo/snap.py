"""把认出来的特殊奇波对到游戏登记的刷新点上：准坐标、地面多高、在哪个群落、最可能是哪几种奇波。只算数，不看画面，不产生任何键鼠输入。
跑图要扫哪些地方也从这里拿（places）。

资料是本机的 user_data/game_data/<资源版本>/spawns.json，用下面这句从解包产物生成，只留本机，不提交：
    .venv/Scripts/python.exe -X utf8 -m src.kibo.snap --harvest harvest
没有资料时一律「没对上」，坐标照旧。误差怎么量的、规矩是什么，见 docs/spec/special-kibo.md。
"""
from __future__ import annotations

import argparse
import json
import math
import os
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import numpy as np

from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import game_data, susu
from src.kibo.records import BEIJING

FILE, SCHEMA = "spawns.json", 1
SLOTS = "gapfill/world/world/display_slots.json"
REGIONS = {100: "xysg", 101: "fls"}

ICON_PX = (9., 4.7)      # 认图标的模板没有裁在图标正中，认出的位置总是偏右、偏下这么多底图像素；换模板要重新量
TIGHT_M, LOOSE_M = .8, 3.5              # 图标停着时的误差；奇波在站位附近走动时的误差
# 图标停在刷新点正中、停在奇波站位上、跟着奇波走动，各占多少：奇波加载出来以前图标停在正中，所以刚飞近的第一眼和后来的不一样
FIRST, LATER = (.7, .05, .25), (.4, .3, .3)
GLITCH = 1e-5            # 定位偶尔会错一次，留一点「哪儿都有可能」，免得错一次就推翻别的几次
FAR_M = 10.              # 离哪个刷新点都比这远，就不对
AT_STAND_M = 2.5         # 最后一眼离站位这么近，就说它站在那里
SURE = .8                # 不到八成把握也不对
MOST = 3                 # 最多说几种奇波


@dataclass(frozen=True)
class Stand:
    """奇波站的一处。id 每处一个，写法和社区地图一样，中间那段是刷新点编号；x、y 是底图像素；z 是脚下多高（世界米），不知道是 None。"""
    id: str
    name: str
    x: float
    y: float
    z: float | None = None


class Table:
    """一张图能出特殊奇波的刷新点，摊成数组好算。每天换地方的奇波有几行，编号相同。"""

    def __init__(self, rows, scale, version):
        self.rows, self.scale, self.version = list(rows), scale, version
        if not all(row["stand"] and row["expect"] > 0 for row in self.rows):
            raise ValueError("刷新点资料缺了一块")            # 在这里就拦下，别等认出图标时才出错
        self.ids = np.array([row["id"] for row in self.rows])
        self.x, self.y = (np.array([row[k] for row in self.rows], float) for k in "xy")
        self.chance = np.log([row["expect"] for row in self.rows])
        count = [len(row["stand"]) for row in self.rows]
        self.owner = np.repeat(np.arange(len(count)), count)
        self.stand = np.array([place[:2] for row in self.rows for place in row["stand"]], float)
        self.share = np.repeat(1 / np.array(count, float), count)
        self.stands, nth = [], Counter()
        for row in self.rows:
            for x, y, z in row["stand"]:
                self.stands.append(Stand(f"kiboHabitat.{row['id']}~{nth[row['id']]}", max(row["kibo"], key=lambda k: k[1], default=("",))[0], x, y, z))
                nth[row["id"]] += 1


@lru_cache(maxsize=4)
def _read(path, stamp, size):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data["schema"] != SCHEMA:
        raise ValueError("刷新点资料的格式不认识")
    return {region: Table(rows, METERS_PER_PIXEL[region], data["version"]) for region, rows in data["maps"].items() if rows}


def table_for(region, root=None):
    """这张图的刷新点，新版本优先；没有、坏了都返回 None。"""
    try:
        folders = sorted((p for p in Path(root or game_data.ROOT).iterdir() if p.name.isdigit()), key=lambda p: -int(p.name))
    except OSError:
        return None
    for folder in folders:
        try:
            stat = (folder / FILE).stat()
            return _read(str(folder / FILE), stat.st_mtime_ns, stat.st_size).get(region)
        except (OSError, ValueError, LookupError, TypeError, AttributeError):
            continue
    return None


def stands(region, root=None):
    """这张图能出特殊奇波的每一处站位。哪些刷新点算数只在 build 里定一次：记账、补漏、排整图路线都从这里拿，别另写一份。没有资料是空的。"""
    table = table_for(region, root)
    return tuple(table.stands) if table else ()


def places(region):
    """跑图要扫的地方。没有官方资料的电脑照旧用社区地图的点，脚下多高不知道。"""
    return stands(region) or tuple(Stand(p.sid, p.name, p.x, p.y) for p in susu.load().points if p.region == region and p.category == "kiboHabitat")


def _bell(metres, spread):
    return np.exp(-(metres / spread) ** 2 / 2) / (2 * math.pi * spread ** 2)


def fix(region, spots, table=None):
    """同一只在底图上被认出的几处位置 [(x, y), ...] → 对到哪个刷新点。返回能直接存盘的字典。

    几处位置：前面的是每次飞近时的第一眼，最后一处是现在的坐标；只有一处就当第一眼。
    对上了：id 刷新点编号，x、y、ground 它的坐标和地面高度，sure 把握，stand 奇波站的地方（看得出才有），version 资料版本。
    没对上：why 原因。知道的话都会带 site 在哪一群、kibo 最可能是哪几种 [[名字, 机会], ...]。
    """
    table = table_for(region) if table is None else table
    if table is None:
        return {"why": "本机没有刷新点资料"}
    fit, gap = table.chance.copy(), np.full(len(table.rows), np.inf)
    for i, spot in enumerate(spots):
        on_point, on_stand, roam = LATER if 0 < i == len(spots) - 1 else FIRST
        x, y = (v - off for v, off in zip(spot, ICON_PX))
        point = np.hypot(table.x - x, table.y - y) * table.scale
        stand = np.hypot(*(table.stand - (x, y)).T) * table.scale
        near = np.bincount(table.owner, table.share * (on_stand * _bell(stand, TIGHT_M) + roam * _bell(stand, LOOSE_M)))
        fit += np.log(on_point * _bell(point, TIGHT_M) + near + GLITCH)
        gap = np.minimum(gap, point)
        np.minimum.at(gap, table.owner, stand)
    around = gap <= FAR_M           # 只在附近的几个点里比：留给出错的那点余量，全图几百个点加起来会盖过真的
    if not around.any():
        return {"why": f"离最近的刷新点还有 {gap.min():.0f} 米，太远", "version": table.version}
    odds = np.where(around, np.exp(fit - fit[around].max()), 0)
    odds /= odds.sum()
    row = table.rows[int(odds.argmax())]
    sure = float(odds[table.ids == row["id"]].sum())
    if sure < SURE:
        return _unclear(table, odds)
    got = {"id": row["id"], "x": row["x"], "y": row["y"], "ground": row["ground"], "site": row["site"],
           "sure": round(sure, 3), "kibo": _top(row["kibo"]), "version": table.version}
    place = min(row["stand"], key=lambda p: math.dist(p[:2], (x, y)))
    if math.dist(place[:2], (x, y)) * table.scale <= AT_STAND_M:
        got["stand"] = list(place)
    return got


def nearest(region, x, y, table=None) -> float:
    """标记上写的这个位置，离最近的刷新点几米。没有资料是无穷远。"""
    table = table_for(region) if table is None else table
    if table is None or not len(table.x):
        return math.inf
    return float((np.hypot(table.x - (x - ICON_PX[0]), table.y - (y - ICON_PX[1])) * table.scale).min())


def _unclear(table, odds):
    """分不清是哪个点：几个点都在同一群就说是哪一群，奇波按各点的机会混着算。"""
    order = np.argsort(-odds)
    close = order[:max(2, int((np.cumsum(odds[order]) < .95).sum()) + 1)].tolist()
    kinds = Counter()
    for i in close:
        for name, share in table.rows[i]["kibo"]:
            kinds[name] += share * odds[i] / odds[close].sum()
    a, b = close[:2]
    apart = math.hypot(table.x[a] - table.x[b], table.y[a] - table.y[b]) * table.scale
    got = {"why": f"旁边有 {len(close)} 个刷新点分不清，最像的两个只隔 {apart:.0f} 米", "kibo": _top(kinds.items()), "version": table.version}
    sites = {table.rows[i]["site"] for i in close}
    return {**got, "site": sites.pop()} if len(sites) == 1 else got


def _top(kibo):
    return [[name, round(float(share), 3)] for name, share in sorted(kibo, key=lambda k: -k[1])[:MOST]]


def _tenths(p):
    return "九成五以上" if p >= .95 else "不到一成" if p < .1 else "一二三四五六七八九"[round(p * 10) - 1] + "成"


def words(got):
    """给人看的：「最可能是某某（六成），也可能是某某（三成）」。"""
    kibo = (got or {}).get("kibo")
    if not kibo:
        return "还说不出是哪种"
    if len(kibo) == 1:
        return f"应该是{kibo[0][0]}"
    first, *rest = (f"{name}（{_tenths(share)}）" for name, share in kibo)
    return f"最可能是{first}，也可能是{'、'.join(rest)}"


def where(x, y, got=None):
    """画在图上、飞过去时用的坐标：看得出站在哪就用那里，其次是刷新点；都没有就用认出的坐标，扣掉固定偏差。"""
    got = got or {}
    if got.get("stand"):
        return tuple(got["stand"][:2])
    return (got["x"], got["y"]) if got.get("id") else (x - ICON_PX[0], y - ICON_PX[1])


# ---- 生成资料 ----

def build(harvest, root=None):
    """解包产物 → spawns.json，返回文件路径。每个点有哪些奇波用建资料库的 members，概率用 odds.py，这里只另取站位。"""
    from src.kibo import odds
    from src.kibo.channel import knowledge
    from tools.build_knowledge import Sources, members
    root = Path(root or game_data.ROOT)
    db, src = knowledge.base(root), Sources(harvest)
    if db is None or db.version != src.version():
        raise FileNotFoundError("先用 tools/build_knowledge.py 建好同一版的资料库，概率要从那里取")
    chance = {row["key"]: odds.chance(json.loads(row["daily"]))[0] for row in db.rows("SELECT key, daily FROM odds")}
    slots = {(o["scene"], o["object"]): o["slots"]
             for o in json.loads((Path(harvest) / SLOTS).read_bytes())["objects"] if o["anchor"]}
    roaming = {}                    # 每天换地方的奇波：表里的坐标不算数，几处地方看随包点位表
    for p in susu.load().points:
        if p.sid.startswith("kiboHabitat."):
            roaming.setdefault((p.region, p.sid.split(".")[1].split("~")[0]), set()).add((p.x, p.y))
    maps = {}
    for p in src("spawns"):
        kibo = Counter()
        for share, phase, _, may, s in members(p):
            if may and phase != 1 and s["pet"]:         # 1 是做完条件任务以前的那一批
                kibo[s["name"]] += share * chance.get(f"enemy:{s['enemy']}", chance.get(f"pet:{s['pet']}", 0))
        expect = sum(kibo.values())
        if p["no_special"] or p["init_hidden"] or not expect:
            continue
        region = REGIONS[p["scene"]]
        data = game_data.load(region, root)
        spot = lambda q: [round(v, 1) for v in (*data.pixel(q["x"], q["z"]), q["y"])]
        if "specialRandomBornPos" in (p.get("expand_params") or {}):
            places = []
            for x, y in sorted(roaming.get((region, str(p["object"])), ())):
                ground = data.surface.at(*data.world(x, y))
                places.append(([round(x, 1), round(y, 1), None if ground is None else round(ground, 1)], None))
            places = places or [(spot(p), None)]        # 不知道它会在哪，先算表里写的那处
        else:
            places = [(spot(p), [spot(s["world"]) for s in slots.get((p["scene"], p["object"]), ()) if s.get("world")])]
        for at, stand in places:
            maps.setdefault(region, []).append({
                "id": p["object"], "x": at[0], "y": at[1], "ground": at[2], "site": f"群落{p['cluster']}",
                "expect": round(expect / len(places), 7), "kibo": [[name, round(v / expect, 4)] for name, v in kibo.most_common()],
                "stand": stand or [at]})
    path = root / db.version / FILE
    draft = path.with_suffix(".tmp")
    draft.write_text(json.dumps({"schema": SCHEMA, "version": db.version, "built_beijing": datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M"),
                                 "maps": maps}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8", newline="\n")
    os.replace(draft, path)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description="从本机解包产物生成刷新点资料。只读解包产物，不读游戏目录，不联网。")
    parser.add_argument("--harvest", required=True, help="解包产物目录")
    parser.add_argument("--out", help="数据包目录，默认 user_data/game_data")
    args = parser.parse_args(argv)
    path = build(args.harvest, args.out)
    for region in REGIONS.values():
        table = table_for(region, args.out)
        if table:
            print(f"{region}：{len(set(table.ids.tolist()))} 个刷新点，{len(table.owner)} 个站位，每天期望 {np.exp(table.chance).sum():.2f} 只")
    print(f"已写到 {path}，{path.stat().st_size / 1e3:.0f} KB")


if __name__ == "__main__":
    main()
