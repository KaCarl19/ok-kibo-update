"""练习场的地图：两张图上的群落、首领、传送点、蛋巢都在哪。从本机数据包里取；没有数据包就现编一份小的。只读，不联网。

现编的那份只借用随软件带着的传送点，群落、几率、关卡、材料、角色的数字全是编的，和游戏里的不一样。约定见 docs/spec/practice.md。
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import defaultdict
from contextlib import closing, contextmanager
from functools import cached_property
from pathlib import Path
from types import SimpleNamespace as NS
from typing import NamedTuple

from apmap.bsm import regions
from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import place_text, susu, swept
from src.kibo.channel import knowledge as K
from src.kibo.channel import scenes, state
from src.kibo.odds import chance

CODES = {scene: code for scene, (code, _) in K.MAPS.items()}            # 100 → xysg
LEGS = 8                        # 一张图最多分几段飞


class Spot(NamedTuple):
    """图上的一处。x、y 是底图像素，和世界状态里用的一样。"""
    id: str
    name: str
    region: str
    x: float
    y: float
    heads: tuple = ()           # 群落里能出特殊的：((奇波, 几只, {哪种特殊: 几率}), …)


def pixel(region, east, north):
    """世界坐标（米）→ 底图像素。"""
    (cx, cz), scale, half = state.CENTRES[region], METERS_PER_PIXEL[region], state.MAP_PX / 2
    return half + (east - cx) / scale, half - (north - cz) / scale


class Land:
    """clusters、bosses、ports、nests 都是 {图: [Spot, …]}。packs 是资料包放哪，made_up 是说它是现编的。"""

    def __init__(self, packs=None, made_up=False):
        db = K.base(packs)
        if db is None:
            raise ValueError(K.NO_DATA)
        self.packs, self.made_up = packs, made_up
        heads = defaultdict(list)
        for r in db.rows("""SELECT site, habitat.name, count, daily FROM habitat JOIN odds ON odds.key = habitat.odds
                            WHERE special = 1 AND hidden = 0 AND phase != 1"""):
            heads[r["site"]].append((r["name"], r["count"], chance(json.loads(r["daily"]))[1]))
        self.clusters = self._sort((r["code"], r["code"], r["scene"], r["x"], r["z"], tuple(heads[r["id"]]))
                                   for r in db.rows("SELECT * FROM site WHERE kind = '群落' ORDER BY id") if heads[r["id"]])
        self.nests = self._sort((f"蛋巢{r['id']}", "神秘的蛋", r["scene"], r["x"], r["z"]) for r in db.rows("SELECT * FROM nest ORDER BY id"))
        bosses = [(r["code"], r["name"], json.loads(r["data"])) for r in db.rows("SELECT * FROM entry WHERE kind = '首领' ORDER BY id")]
        self.bosses = self._sort((code, name, K.find_map(data["map"]), data["x"], data["z"]) for code, name, data in bosses if data.get("x") is not None)
        # 名字和图同名的是通往那张图的出口，不是能传过去的点
        self.ports = {region: [Spot(name, name, region, x, y) for name, x, y in rows if name not in place_text.MAPS.values()]
                      for region, rows in place_text.portals().items()}
        kinds = ("奇波", "首领", "角色", "敌人", "地点")
        self.names = frozenset(r["name"] for r in db.rows("SELECT kind, name FROM entry") if r["kind"] in kinds and len(r["name"]) > 1)
        self._legs = {}

    @staticmethod
    def _sort(rows):
        found = defaultdict(list)
        for code, name, scene, east, north, *heads in rows:
            if region := CODES.get(scene):
                found[region].append(Spot(code, name, region, *pixel(region, east, north), *heads))
        return found

    @cached_property
    def atlas(self):
        """世界状态要的「附近登记了什么」。有真资料时点位和软件用同一份；用户自己学来的首领范围、禁飞区不带，那是他本机的东西。"""
        if not self.made_up:
            return state.Atlas(susu.load().points, areas())
        kinds = (("kiboHabitat", self.clusters), ("boss", self.bosses), ("transfer", self.ports), ("eggNest", self.nests))
        points = [NS(sid=spot.id, name=spot.heads[0][0] if spot.heads else spot.name, category=kind, sub="", region=region, x=spot.x, y=spot.y)
                  for kind, spots in kinds for region, rows in spots.items() for spot in rows]
        return state.Atlas(points, areas())

    def find(self, word, region=""):
        """按名字找一处：传送点、首领、群落编号。「唤雷遗迹传送点」也认。没有就是 None。"""
        word = word.strip().removesuffix("传送点").split("·")[0]
        spots = [spot for kind in (self.ports, self.bosses, self.clusters) for rows in kind.values() for spot in rows]
        return min((spot for spot in spots if spot.name == word), key=lambda spot: spot.region != region, default=None)

    def legs(self, region):
        """这张图分几段飞，每段路过哪几群：总是去最近的那一群，一群只去一次。"""
        if region not in self._legs:
            left, order, at = list(self.clusters[region]), [], self.ports[region][0]
            while left:
                at = min(left, key=lambda spot: math.dist(spot[3:5], at[3:5]))
                left.remove(at)
                order.append(at)
            size = math.ceil(len(order) / min(LEGS, max(2, len(order) // 3)))
            self._legs[region] = [order[i:i + size] for i in range(0, len(order), size)]
        return self._legs[region]


    @cached_property
    def _ground(self):
        rows = {region: [(spot.id, spot.name, spot.x, spot.y) for spot in spots] for region, spots in self.clusters.items()}
        cells = {region: swept.Cells.build(region, None) for region in rows}
        return cells, {region: swept.Spots.build(cells[region], rows[region]) for region in rows}

    @contextmanager
    def own_ground(self):
        """「哪里没扫到」要看地形和登记点，它自己去读本机的。现编的地图没有地形，这会儿换成平地和现编的群落。"""
        if not self.made_up:
            yield
            return
        kept, (cells, spots) = (swept.cells_for, swept.spots_for), self._ground
        swept.cells_for, swept.spots_for = cells.__getitem__, spots.__getitem__
        try:
            yield
        finally:
            swept.cells_for, swept.spots_for = kept


def areas():
    """随软件带着的大区边界。"""
    return regions.decode_regions(regions.REGION_FILE.read_text(encoding="utf-8"))


# ---- 现编的小资料。格式和本机数据包一样，读的还是同一套代码 ----

VERSION = "现编"                # 不是数字，就不会拿去和本机游戏的版本比
KIBO = {9001: ("水灵仔", "水"), 9002: ("猪古力", "地"), 9003: ("焰羊羊", "火"), 9004: ("菜鸡", "风")}
# 群落、首领：名字, 图, 挨着哪个传送点, 在它东边几米, 北边几米；群落另写有哪几种、各几只
CLUSTERS = (("群落1", "xysg", "唤雷遗迹", 120, 30, {9001: 3, 9002: 2}), ("群落2", "xysg", "唤雷遗迹", -260, 90, {9003: 4}),
            ("群落3", "xysg", "风障山坞", 90, -140, {9001: 2}), ("群落4", "xysg", "风障山坞", -300, -60, {9004: 5}),
            ("群落5", "xysg", "沐风小径", 150, 200, {9002: 3}), ("群落6", "xysg", "灰石遗迹", 200, -50, {9003: 2, 9004: 2}),
            ("群落7", "xysg", "狼嚎平原", 60, 260, {9004: 3}), ("群落8", "fls", "弗利斯城", 180, 40, {9001: 4}),
            ("群落9", "fls", "弗利斯城", -90, -210, {9002: 2}), ("群落10", "fls", "融冬湖", 70, 120, {9003: 3}),
            ("群落11", "fls", "终战之痕", -150, 80, {9004: 4}))
BOSSES = (("铁鬃霸主", "xysg", "风障山坞", 250, 180), ("巨刺凶鸟", "fls", "融冬湖", -240, -160))
NESTS = (("xysg", "唤雷遗迹", 40, -90), ("xysg", "风障山坞", -120, 60), ("xysg", "沐风小径", -200, -30), ("fls", "弗利斯城", 90, 150), ("fls", "融冬湖", -60, 40))
DAILY, AGAIN = {"普通": 994000, "异色": 3000, "闪光": 2000, "星彩": 1000}, {"普通": 998800, "异色": 600, "闪光": 400, "星彩": 200}
TIERS = ((1, 1, 40, "C", 3), (2, 35, 65, "B", 4), (3, 60, 90, "A", 5))             # 第几档, 怪从几级到几级, 潜能最高到哪
HEROES = (                      # 名字, 属性, 职业, 几段技能说明
    ("兰香子", "火", "猛攻", "【普攻】连着挥，造成300%攻击力的火属性伤害，获得1枚火印记。", "【星鸣技】造成200%攻击力的火属性伤害，还能消耗1枚火印记。",
     "【星决技】造成400%攻击力的火属性伤害，还能消耗至多2枚火印记。", "【星携技】入场时触发。\n造成200%攻击力的火属性伤害。"),
    ("莉莉", "光", "爆发", "【普攻】造成250%攻击力的光属性伤害。", "【星决技】造成520%攻击力的光属性伤害，还能消耗至多2枚光印记。", "【星携技】入场时触发。\n造成150%攻击力的光属性伤害。"),
    ("寒悠悠", "冰", "增幅", "【星鸣技】造成60%攻击力的冰属性伤害。获得1枚光印记。让全队光属性伤害提高18%。", "【星携技】离场时触发。\n获得1枚光印记。"),
    ("小满", "地", "破坏", "【星决技】造成430%攻击力的地属性伤害，专砸架势。", "【星携技】入场时触发。\n造成90%攻击力的地属性伤害。"),
    ("阿岚", "风", "增幅", "【星鸣技】造成50%攻击力的风属性伤害。获得1枚火印记。让全队火属性伤害提高15%。", "【星携技】离场时触发。\n获得1枚火印记。"),
    ("石榴", "水", "增幅", "【星鸣技】造成55%攻击力的水属性伤害，全队攻击力提高6%。", "【星携技】离场时触发。\n获得1枚水印记。"))
TABLES = """
CREATE TABLE meta(key TEXT, value TEXT);
CREATE TABLE entry(id INTEGER PRIMARY KEY, kind TEXT, code TEXT, name TEXT, brief TEXT, lines TEXT, data TEXT, family TEXT, body TEXT);
CREATE TABLE alias(norm TEXT, entry INTEGER);
CREATE TABLE site(id INTEGER PRIMARY KEY, code TEXT, kind TEXT, scene INTEGER, area TEXT, place TEXT, x REAL, y REAL, z REAL,
    port TEXT, port_way TEXT, port_m INTEGER, points INTEGER, boss INTEGER, switch TEXT);
CREATE TABLE habitat(site INTEGER, pet INTEGER, name TEXT, special INTEGER, phase INTEGER, moment TEXT, hidden INTEGER, levels TEXT, odds TEXT, count REAL);
CREATE TABLE odds(key TEXT, name TEXT, daily TEXT, respawn TEXT);
CREATE TABLE way(item INTEGER, name TEXT, label TEXT, tier_no INTEGER, tier TEXT, level INTEGER, cost TEXT, expect REAL, once INTEGER, rank INTEGER);
CREATE TABLE tier(scene INTEGER, no INTEGER, name TEXT, low INTEGER, high INTEGER, unlock TEXT, star_level INTEGER, potential TEXT, potential_no INTEGER, genes INTEGER);
CREATE TABLE nest(id INTEGER PRIMARY KEY, scene INTEGER, place TEXT, x REAL, y REAL, z REAL);
"""


def small(folder):
    """把现编的小资料写到 folder/1 里，返回 folder。"""
    home = Path(folder) / "1"
    home.mkdir(parents=True, exist_ok=True)
    (home / K.FILE).write_bytes(_library())
    for name, raw in (("battle", _battle()), ("petbox", _petbox()), ("home", _home()), ("growth", _growth())):
        (home / f"{name}.json").write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8", newline="\n")
    return Path(folder)


def _library():
    dump = lambda value: json.dumps(value, ensure_ascii=False)
    frame, ports = state.Atlas((), areas()), {(region, name): (x, y) for region, rows in place_text.portals().items() for name, x, y in rows}
    scene = {code: number for number, code in CODES.items()}

    def beside(region, port, east, north):
        """传送点旁边的一处：(世界坐标东, 北, 大区, 「某某·简易节点」, 从它往哪边走, 几米)。"""
        x, y = frame.world(region, *ports[region, port])
        spot = x + east, y + north
        return *spot, frame.area(region, *pixel(region, *spot)) or "", f"{port}·简易节点", state.bearing(east, north), round(math.hypot(east, north))
    with closing(sqlite3.connect(":memory:")) as con:
        con.executescript(TABLES)

        def put(table, *row):
            con.execute(f"INSERT INTO {table} VALUES({','.join('?' * len(row))})", row)

        def tell(kind, code, name, brief, *lines, **data):
            number = con.execute("SELECT COUNT(*) FROM entry").fetchone()[0] + 1
            put("entry", number, kind, str(code), name, brief, dump(lines), dump(data), f"{kind}:{code}", K.norm(name + brief + "".join(lines)))
            put("alias", K.norm(name), number)
            return number
        for key, value in {"schema": str(K.SCHEMA), "version": VERSION, "missing": "[]"}.items():
            put("meta", key, value)
        near = defaultdict(list)
        for number, (code, region, port, east, north, kinds) in enumerate(CLUSTERS, 1):
            x, z, area, node, way, far = beside(region, port, east, north)
            put("site", number, code, "群落", scene[region], area, port, x, 100., z, node, way, far, len(kinds), 0, "")
            for pet, count in kinds.items():
                near[region, port].append((KIBO[pet][0], count))
                put("habitat", number, pet, KIBO[pet][0], 1, 0, "", 0, dump({str(no): (low + high) // 2 for no, low, high, *_ in TIERS}), f"pet:{pet}", count)
        for pet, (name, element) in KIBO.items():
            put("odds", f"pet:{pet}", name, dump(DAILY), dump(AGAIN))
            tell("奇波", pet, name, f"{element}属性，图鉴 {pet - 9000} 号，能星结", "没有进化", line=[{"code": str(pet), "name": name}], hint="还没见过，去找找吧")
        for number, (region, port, east, north) in enumerate(NESTS, 1):
            x, z, *_ = beside(region, port, east, north)
            put("nest", number, scene[region], port, x, 100., z)
        for number, (name, region, port, east, north) in enumerate(BOSSES, 1):
            x, z, area, node, way, far = beside(region, port, east, north)
            tell("首领", number, name, f"{K.MAPS[scene[region]][1]}·{area}，离{node}{way} {far} 米", "战场半径 25 米，走出去就脱战", map=K.MAPS[scene[region]][1], x=x, z=z)
        for (region, port), kinds in near.items():
            tell("地点", port, port, f"{K.MAPS[scene[region]][1]}，小地方", "能出特殊的奇波：" + "、".join(f"{name} {count}" for name, count in kinds), f"传送点：{port}·简易节点")
        for number, (_, name) in K.MAPS.items():
            tell("地点", number, name, "整张大地图")
            for no, low, high, letter, rank in TIERS:
                put("tier", number, no, scenes.TIER_NAMES[no - 1], low, high, "做完试炼任务", None, letter, rank, 200)
        for no, low, high, letter, _ in TIERS:
            tell("难度", no, scenes.TIER_NAMES[no - 1], f"第 {no} 档，怪 {low}–{high} 级，潜能最高 {letter}")
        for number, (name, element, job, *skills) in enumerate(HEROES, 1):
            tell("角色", number, name, f"{element}属性，{job}", *(re.sub(r"\s+", "", text) for text in skills))
        tell("关卡", 501, "暗焰兽", "周常，推荐 60–80 级", "敌人：暗焰兽，暗、火属性")
        tell("机制", 1, "印记", "游戏里的教程", "打出属性伤害会攒印记，有的招式会用掉印记，多打一段伤害。")
        dust = tell("材料", 71, "火尘", "升级装备用")
        put("way", dust, "看书副本", "材料副本", 1, "", 60, dump([{"name": "体力", "count": 30}]), 12., 0, 1)
        return con.serialize()


def _battle():
    levels = range(1, 111)
    foes = ((31, "暗焰兽", "首领", ["暗", "火"], True), (32, "纸妖", "小怪", ["风"], False))
    stages = ((501, "暗焰兽", "周常", 60, 31, 1), (502, "暗焰兽", "周常", 80, 31, 1), (503, "看书副本", "材料副本", 60, 32, 6))
    return {"schema": 1, "version": VERSION, "rank_attack": 20, "pressure": [round(.95 ** n, 6) for n in levels],
            "restraint": {"光": {"暗": 2500}, "水": {"火": 2500}, "地": {"火": 2500}, "火": {"风": 2500, "暗": -1500}},
            "hero_attack": [10 + 4 * n for n in levels], "spirit_attack": [5 + 4 * n for n in levels],
            "enemy_hp": {rank: [hp] * 100 for rank, hp in (("首领", 800), ("精英", 300), ("小怪", 100))},
            "characters": [{"id": i, "name": name, "element": element, "sub_element": "", "profession": job, "tags": [], "skills": skills, "kibo": [], "own_kibo": None}
                           for i, (name, element, job, *skills) in enumerate(HEROES, 1)],
            "kibo": [{"id": i, "name": name, "elements": [element], "role": "辅助", "catchable": True, "skills": [f"友方全体获得1枚{element}印记。"]}
                     for i, (name, element) in KIBO.items()],
            "enemies": [dict(zip(("id", "name", "rank", "elements", "stance"), row)) for row in foes],
            "stages": [{"id": i, "name": name, "kind": kind, "level": level, "advice": [], "enemies": [[foe, count]]} for i, name, kind, level, foe, count in stages]}


def _petbox():
    kinds = [{"id": i, "name": name, "line": i, "stage": 1, "next": 0, "rarity": 2, "codex": True, "element": n, "role": 2001 + n % 2, "good": [71, 72],
              "labour": [[1 + n % 2, 10, 60]]} for n, (i, (name, _)) in enumerate(KIBO.items(), 1)]
    return {"schema": 1, "version": VERSION, "boxes": 20, "per_box": 30, "species": kinds, "tiers": {"1|2": [n * 600 for n in range(9)]},
            "labels": {"labour": {"1": "伐木", "2": "浇水"}, "element": {str(n): element for n, (_, element) in enumerate(KIBO.values(), 1)},
                       "role": {"2001": "输出", "2002": "辅助"}, "hobby": {"1": "晒太阳"}, "aptitude": {str(n): f"第{n}档" for n in range(1, 6)},
                       "talent": {"601": "力气大 1 级"}, "factor": {"71": "硬壳", "72": "快手", "81": "打瞌睡"}}}


def _home():
    def building(i, name, kind, labour, **more):
        return {"id": i, "name": name, "kind": kind, "line": 6, "group": 100 * i, "type": i, "limit": [[1, 1]],
                "posts": [{"role": kind, "labors": [labour], "sizes": [1, 2, 3]}], **more}
    return {"kind": "home", "schema": 1, "version": VERSION, "sizes": {"1": "小个", "2": "中个", "3": "大个"}, "labors": {"1": "伐木", "2": "浇水"},
            "curves": {role: {"buff": 0, "table": [50 * n for n in range(1, 101)]} for role in ("采集", "浇水")}, "levels": [[2, 2], [4, 4]],
            "tired_below": 20, "tired_keep": 5000, "shortest": 1, "recommend_max": 2, "quality": [[1, 100, 1]], "recipes": {}, "bonuses": [],
            "buildings": [building(1, "林果园", "采集", 1, output=[{"item": "木头", "count": 4, "seconds": 100, "price": 2}]),
                          building(2, "菜地", "浇水", 2)],
            "species": [{"id": i, "name": name, "size": 1, "labors": {str(1 + n % 2): [10, 60]}, "graze": [], "recommended": True}
                        for n, (i, (name, _)) in enumerate(KIBO.items(), 1)]}


def _growth():
    gold, small_book, big_book = "10:2", "3:1", "3:2"
    drops = lambda n: [n, n, n, 0]
    stage = lambda i, name, gives: {"id": i, "name": name, "kind": "daily", "stamina": 30, "tickets": {}, "player": 1, "story": 0, "recommend": 40, "drops": gives}
    return {"meta": {"schema": 1, "version": VERSION}, "stamina": {"item": "10:3", "seconds": 360, "cap": [100] * 60, "hard_cap": 500},
            "items": {gold: {"name": "尤尼"}, small_book: {"name": "小本笔记", "exp": ["hero", 100]}, big_book: {"name": "大本笔记", "exp": ["hero", 1000]}},
            "levels": {"hero": {"exp": [500 + 40 * n for n in range(90)], "player": [1] * 90, "gold": 2000}}, "skills": ["普攻", "星鸣技", "星决技", "星携技"],
            "heroes": {str(i): {"name": name, "ranks": [{"level": 1, "world": 1, "cost": {}, "runes": []}]} for i, (name, *_) in enumerate(HEROES, 1)},
            "stages": [stage("daily:1", "日常·数钱", {gold: drops(9000)}), stage("daily:2", "日常·看书", {big_book: drops(3)})],
            "kibos": {str(i): {"name": name, "next": None, "line": "1", "echo": "", "factors": [], "attrs": []} for i, (name, _) in KIBO.items()}}
