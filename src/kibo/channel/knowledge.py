"""查本机资料库：角色、技能、奇波、敌人、关卡、材料、地点、坐骑、大世界难度、机制。只读，不联网，不产生任何键鼠输入。

库由 tools/build_knowledge.py 从本机解包产物生成，放在 user_data/game_data/<资源版本>/knowledge.sqlite，只留本机，
不提交、不随软件发布。每个函数都返回 {"ok", "summary", "data", "next"}：summary 是给模型看的小卡片，data 是程序用的数，
next 是接下来可以查什么。查不到就说没有，不猜。约定见 docs/spec/knowledge.md。
"""
from __future__ import annotations

import difflib
import json
import math
import re
import sqlite3
import threading
import unicodedata
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

from src.kibo import game_data, game_version
from src.kibo.game_locale import canonical

SCHEMA = 1
FILE = "knowledge.sqlite"
CARD, MORE = 200, 800      # 卡片最多多少个字（连标点、数字一起算）；要「更多」时放宽到后一个
ROWS = 5                   # 默认列几条
MAPS = {100: ("xysg", "新芽山谷"), 101: ("fls", "弗利斯城邦")}
# 同名时排前面的先当主角；后两类只在前面都没有时才用，免得教程标题抢了奇波的名字。
KINDS = ("角色", "奇波", "首领", "敌人", "坐骑", "关卡", "材料", "地点", "难度", "技能", "机制", "效果")
SECOND = ("机制", "效果")
KIND_WORDS = {"宠物": "奇波", "英雄": "角色", "人物": "角色", "怪物": "敌人", "怪": "敌人", "boss": "首领", "副本": "关卡", "本": "关卡",
              "道具": "材料", "物品": "材料", "装备": "材料", "地图": "地点", "区域": "地点", "传送点": "地点", "蛋巢": "地点",
              "大世界难度": "难度", "世界难度": "难度", "档位": "难度", "教程": "机制", "玩法": "机制", "buff": "效果", "状态": "效果"}
NEXT = {"奇波": ('kibo_spawns("{0}")', 'special_odds("{0}")'), "材料": ('where_to_get("{0}")',), "难度": ('world_tier("新芽山谷")', 'explain("大世界难度")')}
NAMELESS = "表里没有名字"       # 有些宝箱所在的副本查不到叫什么
NO_DATA = "本机没有这份资料：没有资料库，这些都查不了。没有资料时别凭印象回答。"          # 怎么生成见 docs/spec/knowledge.md，写在这里模型会念给用户听


def norm(text):
    """比名字用：繁体、日文转成国服写法，去掉标点、空格和「的」，英文小写。"""
    return re.sub(r"[\W_的]+", "", unicodedata.normalize("NFKC", canonical(str(text)))).lower()


def read_number(value, default=0):
    """模型常把数字写成文字。空着的用 default，读不成数的（包括 nan、inf）返回 None。"""
    try:
        value = float(default if value in (None, "") else value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def say(text):
    """对方写的名字要放进答复时用：去掉引号和换行，太长的截短，免得卡片超字数、建议没法照着调。"""
    text = re.sub(r'[\s"\\]+', " ", str(text)).strip()
    return text if len(text) <= 24 else text[:23] + "…"


class Base:
    """一份打开的资料库。整个读进内存，文件不占着，软件开着也能重建。"""

    def __init__(self, path):
        self.lock = threading.Lock()         # 界面、任务、AI 通道会同时来查，一个连接不能两边一起用
        self.con = sqlite3.connect(":memory:", check_same_thread=False)
        self.con.deserialize(Path(path).read_bytes())
        self.con.row_factory = sqlite3.Row
        self.meta = dict(self.con.execute("SELECT key, value FROM meta").fetchall())
        if self.meta["schema"] != str(SCHEMA):
            raise ValueError("资料库格式不认识")
        self.version = self.meta["version"]
        self.missing = json.loads(self.meta["missing"])
        self.kind = dict(self.con.execute("SELECT id, kind FROM entry").fetchall())
        self.rated = {key for key, in self.con.execute("SELECT key FROM odds")}      # 配了特殊刷新权重的
        self.names, self.letters = defaultdict(list), defaultdict(set)
        for key, item in self.con.execute("SELECT norm, entry FROM alias"):
            self.names[key].append(item)
            if not key.isdigit():            # 编号只认一字不差的，不参加「像不像」
                for letter in set(key):
                    self.letters[letter].add(key)

    def rows(self, sql, *args):
        with self.lock:
            return self.con.execute(sql, args).fetchall()

    def entry(self, item):
        return self.rows("SELECT * FROM entry WHERE id = ?", item)[0]


@lru_cache(maxsize=2)
def _open(path, stamp, size):
    return Base(path)


def base(root=None):
    """现在能用的资料库，新版本优先；没有、坏了、格式不认识都返回 None。重建过会自动换成新的。"""
    root = Path(root or game_data.ROOT)
    try:
        folders = sorted((p for p in root.iterdir() if p.name.isdigit()), key=lambda p: -int(p.name))
    except OSError:
        return None
    for folder in folders:
        try:
            path = folder / FILE
            stat = path.stat()
            return _open(str(path), stat.st_mtime_ns, stat.st_size)
        except (OSError, sqlite3.Error, ValueError, KeyError):
            continue
    return None


def reply(ok, summary, data=None, next=()):
    return {"ok": ok, "summary": summary, "data": data or {}, "next": list(next)}


def no_data():
    return reply(False, NO_DATA, {"status": "no_data"})


def old_note(db):
    """游戏已经更新、资料还是旧版时的提醒；对得上或没看过游戏版本时是空的。"""
    seen = game_version.outdated(db.version)
    return f"（资料是 {db.version} 版的，游戏已是 {seen} 版，数字可能变了）" if seen else ""


def _cut(line, room):
    """在标点处断开，别把半个词留在末尾。"""
    part = line[:room - 1]
    stop = max(part.rfind(mark) for mark in "，。；、）")
    return (part[:stop + 1] if stop > room // 2 else part) + "…"


def card(head, lines, more=False, note="", tail="（还有，加 more=true 看）"):
    """最常用的在前，装不下的截掉并说明还有；note 一定留着。总长不超过 CARD（更多时 MORE）。"""
    limit, tail = (MORE, "（太长，后面省了）") if more else (CARD, tail)
    limit -= len(note)
    text = head
    for i, line in enumerate(lines):
        spare = 0 if i == len(lines) - 1 else len(tail)
        if len(text) + 1 + len(line) + spare <= limit:
            text += "\n" + line
            continue
        room = limit - len(tail) - len(text) - 1
        if room >= 24:
            text += "\n" + _cut(line, room)
        return text + tail + note
    return text + note


def _kinds(kind):
    """要查哪几类：先查前一组，没有再查后一组。不认识的类名返回 None。"""
    if not kind:
        return [tuple(k for k in KINDS if k not in SECOND), SECOND]
    word = norm(kind)
    word = KIND_WORDS.get(word, word)
    return [(word,)] if word in KINDS else None


def _bad_kind(kind):
    return reply(False, f"没有「{say(kind)}」这一类。能查的有：{'、'.join(KINDS)}。", {"status": "bad_kind", "kinds": list(KINDS)})


def _bad_region(region):
    return reply(False, f"没有「{say(region)}」这张图。能查的有：{'、'.join(name for _, name in MAPS.values())}。", {"status": "bad_region"})


def _match(db, text, kinds):
    """按名字找条目编号，返回 (编号, 是不是一字不差)。先原样，再少字多字，最后错别字。"""
    key = norm(text)
    if not key:
        return [], False

    def pick(keys):
        for group in kinds:
            found = [i for k in keys for i in db.names[k] if db.kind[i] in group]
            if found:
                return list(dict.fromkeys(found))
        return []
    if key in db.names and (found := pick([key])):
        return found, True
    if key.isdigit():
        return [], False
    words = [k for k in db.names if not k.isdigit()]
    longer = sorted((k for k in words if key in k), key=len)
    if found := pick(longer):
        return found, False
    inside = [k for k in words if len(k) > 1 and k in key]
    if inside and (found := pick([k for k in inside if len(k) == max(map(len, inside))])):
        return found, False
    share = Counter(k for letter in set(key) for k in db.letters.get(letter, ()))
    close = [(difflib.SequenceMatcher(None, key, k).ratio(), k) for k, n in share.items()
             if n * 2 >= len(key) and abs(len(k) - len(key)) <= max(2, len(key) // 2)]
    top = max(close, default=(0, ""))[0]
    if top < .6:
        return [], False
    return pick([k for ratio, k in sorted(close, reverse=True) if ratio >= max(.6, top - .05)]), False


def _groups(db, items):
    """同一样东西的几条资料（奇波、敌人、坐骑同名）归一组，主角在前。"""
    groups = {}
    for item in items[:60]:
        row = db.entry(item)
        groups.setdefault(row["family"], []).append(row)
    return [sorted(rows, key=lambda r: KINDS.index(r["kind"])) for rows in groups.values()]


def _head(row):
    return f"{row['name']}｜{row['kind']}｜{row['brief']}"


def _choices(name, groups, tool="lookup"):
    """对得上好几样：列出来让对方挑，不替人选。"""
    groups = sorted(groups, key=lambda g: (KINDS.index(g[0]["kind"]), len(g[0]["name"])))
    rows = [g[0] for g in groups[:6]]
    lines = [f"{i}. {_head(r)}"[:60] for i, r in enumerate(rows, 1)]
    text = f"「{say(name)}」对得上 {len(groups)} 样，要哪一个？"
    while len(text) + sum(len(line) + 1 for line in lines) > CARD:
        lines.pop()
    ask = [f'{tool}("{r["name"]}"' + (f', kind="{r["kind"]}")' if tool == "lookup" else ")") for r in rows[:len(lines)]]
    return reply(False, "\n".join([text, *lines]), {"status": "ambiguous", "total": len(groups), "candidates": [
        {"name": r["name"], "kind": r["kind"], "code": r["code"], "brief": r["brief"]} for r in rows]}, ask)


def _unknown(db, name, kinds=()):
    lost = [m["lost"] for m in db.missing if not kinds or any(k in m["lost"] for k in kinds)]
    tail = f"（建库时少了这些：{'、'.join(lost)}）" if lost else "换个写法或用 search 搜关键字，别凭印象回答。"
    return reply(False, f"本机没有「{say(name)}」这份资料。{tail}"[:CARD], {"status": "not_found"}, [f'search("{say(name)}")'])


def _guess(name, row, exact):
    return "" if exact else f"没有叫「{say(name)}」的，按最像的「{row['name']}」查。\n"


def lookup(name, kind="", more=False, *, root=None):
    """按名字或编号查一样东西。名字对得上好几样时返回候选，用 kind 或全名再查一次。"""
    db = base(root)
    if db is None:
        return no_data()
    if code := re.fullmatch(r"(群落|站立)\s*(\d+)", str(name).strip()):
        return _site(db, code[1] + code[2])
    kinds = _kinds(kind)
    if kinds is None:
        return _bad_kind(kind)
    items, exact = _match(db, name, kinds)
    groups = _groups(db, items)
    if not groups:
        others = sorted({db.kind[i] for i in db.names.get(norm(name), ())}, key=KINDS.index)
        if others:
            return reply(False, f"「{say(name)}」在别的类里有：{'、'.join(others)}。", {"status": "wrong_kind", "kinds": others},
                         [f'lookup("{say(name)}", kind="{k}")' for k in others])
        return _unknown(db, name, kinds[0] if kind else ())
    if len(groups) > 1:
        return _choices(name, groups)
    row, *same = groups[0]
    lines = json.loads(row["lines"])
    data = json.loads(row["data"])
    extra = data.pop("more", {})
    note = old_note(db)
    near = [r for r in same if r["kind"] == row["kind"] and r["name"] != row["name"]]
    twins = [r["kind"] + (f" {r['code']}" if r["kind"] == row["kind"] else "") for r in same if r not in near]
    for title, found in (("相关资料还有：", [r["name"] for r in near if "内部分区" not in r["brief"]]), ("同名资料还有：", dict.fromkeys(twins))):
        if found:
            lines.insert(1, title + "、".join(found))
    data = {"status": "found", "kind": row["kind"], "code": row["code"], "name": row["name"], **data, **(extra if more else {})}
    if note:
        data["note"] = note
    ask = [tool.format(row["name"]) for tool in NEXT.get(row["kind"], ()) if "odds" not in tool or f"pet:{row['code']}" in db.rated]
    ask += list(dict.fromkeys(f'lookup("{r["name"]}", kind="{r["kind"]}")' for r in same if r["kind"] != row["kind"]))
    if data.get("described_in"):
        ask.append(f'lookup("{data["described_in"]}", kind="技能")')
    return reply(True, card(_guess(name, row, exact) + _head(row), lines, more, note), data, ask)


def _site(db, code):
    """一个群落：在哪、有什么、能不能出特殊、每档难度多少级。"""
    rows = db.rows("SELECT * FROM site WHERE code = ?", code)
    if not rows:
        return _unknown(db, code)
    site = dict(rows[0])
    heads, levels = {}, {}
    for r in db.rows("""SELECT name, count, special, moment, hidden, levels FROM habitat
        WHERE site = ? AND phase != 1 ORDER BY count DESC""", site["id"]):
        part = "hidden" if r["hidden"] else "still" if site["kind"] == "站立" else "special" if r["special"] else "plain"
        heads.setdefault(part, Counter())[r["name"] or "没名字的", r["moment"]] += r["count"]
        for no, value in json.loads(r["levels"]).items():
            low, high = levels.get(no, (value, value))
            levels[no] = [min(low, value), max(high, value)]

    def tell(part, title):
        found = (f"{who} {number(n)}" + (f"（{when}才有）" if when else "") for (who, when), n in heads.get(part, Counter()).most_common())
        return f"{title}：{'、'.join(found)}" if part in heads else ""
    lucky = heads.get("special", Counter()).total()
    lines = [tell("special", f"能出特殊的约 {number(lucky)} 只"),
             levels and "每档难度的等级：" + "、".join(f"{no} 档 {low if low == high else f'{low}–{high}'} 级" for no, (low, high) in levels.items()),
             site["boss"] and "世界首领在这里", tell("plain", "不出特殊的"), tell("still", "站着不动，出不出特殊没核实"),
             tell("hidden", "平时不出现（剧情或任务才有）"), site["switch"] and f"随机点按{site['switch']}以后的那一批算"]
    where = "·".join(filter(None, (MAPS[site["scene"]][1], site["area"], site["place"])))
    note = old_note(db)
    data = {"status": "found", "kind": "地点", "code": code, "name": code, "map": MAPS[site["scene"]][1], "area": site["area"], "place": site["place"],
            "x": round(site["x"], 1), "z": round(site["z"], 1), "levels": levels,
            "heads": [{"name": who, "count": n, "when": when, "hidden": part == "hidden",
                       "can_be_special": {"special": True, "plain": False}.get(part)}
                      for part, count in heads.items() for (who, when), n in count.items()]}
    return reply(True, card(f"{code}｜地点｜" + "，".join(filter(None, (where, _node(site)))), [line for line in lines if line], False, note, "…"), data,
                 [f'special_odds("{code}")', f'world_tier("{MAPS[site["scene"]][1]}", site="{code}")'] if lucky else [])


def search(keyword, kind="", limit=ROWS, *, root=None):
    """按关键字搜，最多 5 条，每条一行。几个词用空格隔开表示都要有。"""
    db = base(root)
    if db is None:
        return no_data()
    kinds = _kinds(kind)
    if kinds is None:
        return _bad_kind(kind)
    words = [w for w in map(norm, str(keyword).split()) if w]
    if not words:
        return reply(False, "要给一个关键字。", {"status": "not_found"})
    rows = [r for r in db.rows("SELECT id, kind, code, name, brief FROM entry WHERE " + " AND ".join(["body LIKE ?"] * len(words)),
                               *(f"%{w}%" for w in words)) if any(r["kind"] in group for group in kinds)]
    if not rows:
        return _unknown(db, keyword, kinds[0] if kind else ())
    rows.sort(key=lambda r: (not all(w in norm(r["name"]) for w in words), KINDS.index(r["kind"]), len(r["name"]), r["id"]))
    shown = rows[:max(1, min(int(read_number(limit, ROWS) or ROWS), ROWS))]
    head = f"「{say(keyword)}」共 {len(rows)} 条" + (f"，先列 {len(shown)} 条" if len(rows) > len(shown) else "") + "："
    each = (CARD - len(head)) // len(shown) - 1
    lines = [line if len(line) <= each else line[:each - 1] + "…" for line in map(_head, shown)]
    return reply(True, "\n".join([head, *lines]), {"status": "found", "total": len(rows), "hits": [
        {"name": r["name"], "kind": r["kind"], "code": r["code"], "brief": r["brief"]} for r in shown]},
        [f'lookup("{shown[0]["name"]}", kind="{shown[0]["kind"]}")'])


def _one(db, name, kinds, tool):
    """只能是一样东西的查询用：找到唯一一条返回 (条目, 是否一字不差, None)，否则返回要直接交回去的答复。"""
    items, exact = _match(db, name, [kinds])
    groups = _groups(db, items)
    if not groups:
        return None, False, _unknown(db, name, kinds)
    if len(groups) > 1:
        return None, False, _choices(name, groups, tool)
    return groups[0][0], exact, None


def number(value):
    """给人看的数：整数不带小数点，其余最多两位；很小的数留两位有效数字，免得变成 0。"""
    if 0 < value < .1:
        return f"{value:.2g}"
    return f"{value:.2f}".rstrip("0").rstrip(".") if value < 1000 else f"{value:.0f}"


def cost_text(cost):
    return "＋".join(f"{c['count']} {c['name']}" for c in cost)


def where_to_get(item, more=False, *, root=None):
    """某种材料从哪来：副本名、花多少体力、平均每次给几个。"""
    db = base(root)
    if db is None:
        return no_data()
    row, exact, stop = _one(db, item, ("材料",), "where_to_get")
    if stop:
        return stop
    ways = {}
    for w in db.rows("SELECT * FROM way WHERE item = ? ORDER BY once, rank, tier_no", row["id"]):
        way = ways.setdefault((w["name"], w["label"], w["once"]), {
            "name": w["name"], "type": w["label"], "once": bool(w["once"]), "cost": json.loads(w["cost"]), "tiers": []})
        way["tiers"].append({"tier": w["tier"], "level": w["level"], "expect": w["expect"]})

    def best(way):
        return max((t["expect"] or 0 for t in way["tiers"]), default=0)

    def worth(way):       # 能反复刷的在前；花同一种东西的，按平均每份能换几个排
        cost = way["cost"][0] if way["cost"] else None
        return way["once"], cost is None, cost["name"] if cost else "", -best(way) / (cost["count"] if cost else 1)
    ways = sorted(ways.values(), key=worth)
    unnamed = sum(way["type"] == NAMELESS for way in ways)
    ways = [way for way in ways if way["type"] != NAMELESS]
    lines = []
    for way in ways:
        top = max(way["tiers"], key=lambda t: t["expect"] or 0)
        field = way["type"] == "大世界"
        amount = f"平均每{'只' if field else '次'} {number(top['expect'])} 个" if top["expect"] else "给多少表里没写"
        amount = f"给 {number(top['expect'])} 个（只有一次）" if way["once"] and top["expect"] else amount
        tier = "" if not top["tier"] else f"{top['tier']}，" if field else f"第 {top['tier']} 档，"
        spend = f"，每次 {cost_text(way['cost'])}" if way["cost"] else ""
        lines.append(f"{len(lines) + 1}. {way['name']}（{way['type']}）{tier}{amount}{spend}")
    if unnamed:
        lines.append(f"还有 {unnamed} 个没名字的副本也给，表里查不到是哪里。")
    info = json.loads(row["data"])
    if info.get("official"):
        lines.append("游戏里写的途径：" + "、".join(info["official"]))
    if not lines:
        lines = ["表里没写它从哪来。"]
    note = old_note(db)
    keep = len(ways) if more else ROWS
    data = {"status": "found", "name": row["name"], "code": row["code"], "ways": ways[:keep], "total": len(ways), "unnamed": unnamed,
            "official": info.get("official", [])}
    return reply(True, card(_guess(item, row, exact) + f"{row['name']}从哪来：", lines, more, note), data,
                 [f'lookup("{w["name"]}", kind="关卡")' for w in ways[:1] if w["cost"]])


def _node(site):
    """「某某节点东北 120 米」：从最近的传送点往哪边走多远。"""
    return f"{site['port'].split('·')[0]}节点{site['port_way']} {site['port_m']} 米" if site["port"] else ""


def find_map(text):
    """地图名、代号或场景号 → 场景号；认不出返回 None。"""
    key = norm(text)
    return next((scene for scene, (code, name) in MAPS.items() if key and (key in (code, str(scene)) or key in name or name in key)), None)


def kibo_spawns(name, family=False, region="", more=False, *, root=None):
    """某种奇波（family=True 时连同进化系）在哪出没：哪张图、哪片区域、几只、能不能出特殊。"""
    db = base(root)
    if db is None:
        return no_data()
    scene = find_map(region) if region else None
    if region and scene is None:
        return _bad_region(region)
    row, exact, stop = _one(db, name, ("奇波",), "kibo_spawns")
    if stop:
        return stop
    info = json.loads(row["data"])
    line = [int(m["code"]) for m in info["line"]] if family else [int(row["code"])]
    marks = ",".join("?" * len(line))
    found = db.rows(f"""SELECT site.*, habitat.name AS who, habitat.count AS heads, special, phase, moment, hidden, levels
        FROM habitat JOIN site ON site.id = habitat.site WHERE pet IN ({marks}) ORDER BY hidden, phase DESC""", *line)
    sites = {}
    for r in found:
        if scene and r["scene"] != scene:
            continue
        s = sites.setdefault(r["id"], {
            "site": r["code"], "map": MAPS[r["scene"]][1], "area": r["area"], "place": r["place"], "fights": r["kind"] == "群落",
            "count": 0., "can_be_special": False if r["kind"] == "群落" else None, "kibo": {}, "when": r["moment"], "hidden": bool(r["hidden"]),
            "phase": r["phase"], "switch": r["switch"],
            "x": round(r["x"], 1), "z": round(r["z"], 1), "port": r["port"], "port_way": r["port_way"], "port_m": r["port_m"], "levels": {}})
        if r["phase"] < s["phase"] or bool(r["hidden"]) != s["hidden"]:      # 只数换过以后的那一批、平时就在的，免得多算
            continue
        s["count"] = round(s["count"] + r["heads"], 2)
        s["kibo"][r["who"]] = round(s["kibo"].get(r["who"], 0) + r["heads"], 2)
        s["when"] = s["when"] if s["when"] == r["moment"] else ""            # 都要等同一个条件才写
        s["can_be_special"] = bool(s["can_be_special"] or r["special"]) if s["fights"] else None
        for no, value in json.loads(r["levels"]).items():
            low, high = s["levels"].get(no, (value, value))
            s["levels"][no] = [min(low, value), max(high, value)]
    ranked = sorted(sites.values(), key=lambda s: (s["hidden"], not s["fights"], not s["can_be_special"], -s["count"]))
    who = row["name"] + ("和它的进化系" if family else "")
    note = old_note(db)
    data = {"status": "found", "name": row["name"], "line": info["line"], "total": len(ranked), "sites": ranked[:ROWS * 4 if more else ROWS]}
    usual = [s for s in ranked if not s["hidden"]]
    fights = [s for s in usual if s["fights"]]
    ask = [f'special_odds("{row["name"]}")'] if fights and f"pet:{row['code']}" in db.rated else []
    ask += [f'world_tier("{s["map"]}", site="{s["site"]}")' for s in fights[:1] if s["levels"]]
    if not family and len(info["line"]) > 1:
        ask.append(f'kibo_spawns("{row["name"]}", family=true)')
    if not ranked:
        where = f"在{MAPS[scene][1]}" if scene else ""
        return reply(True, card(_guess(name, row, exact) + f"表里{where}没有{who}的野外刷新点。", [info.get("hint", "")], more, note), data, ask)
    rare = len(ranked) - len(usual)
    head = (f"{who}：能打的群落 {len(fights)} 处（{sum(bool(s['can_be_special']) for s in fights)} 处能出特殊），站着不动的 {len(usual) - len(fights)} 处"
            + (f"；另有 {rare} 处平时不出现（剧情或任务才有）" if rare else "")) if usual else f"{who}：平时在野外见不到，剧情或任务里有 {rare} 处"
    lines = []
    for s in ranked:
        extra = [f"约 {number(s['count'])} 只" if s["count"] % 1 else f"{s['count']:.0f} 只"]
        extra += ["平时不出现" if s["hidden"] else {True: "能出特殊", False: "不出特殊", None: "站着不动"}[s["can_be_special"]],
                  s["when"] and f"{s['when']}才有", {1: f"{s['switch']}之前才有", 2: f"{s['switch']}以后才有"}.get(s["phase"]), _node(s)]
        lines.append(f"{s['site']} {s['map']}·{s['place'] or s['area'] or '没标区域'}：{'，'.join(e for e in extra if e)}")
    return reply(True, card(_guess(name, row, exact) + head, lines, more, note), data, ask)


def explain(topic, more=False, *, root=None):
    """某个玩法怎么回事（克制、印记、反制、星结……）。文字来自游戏自带的教程。"""
    db = base(root)
    if db is None:
        return no_data()
    items, exact = _match(db, topic, [("机制",), ("难度", "效果")])
    groups = _groups(db, items)
    if not groups:      # 标题里没有，再到教程正文里找
        rows = db.rows("SELECT * FROM entry WHERE kind = '机制' AND body LIKE ? ORDER BY LENGTH(body)", f"%{norm(topic)}%") if norm(topic) else []
        groups = [[r] for r in rows]
    if not groups:
        return _unknown(db, topic, ("机制",))
    if len(groups) > 1:
        return _choices(topic, groups, "explain")
    row = groups[0][0]
    data = json.loads(row["data"])
    extra = data.pop("more", {})
    return reply(True, card(_guess(topic, row, exact) + _head(row), json.loads(row["lines"]), more, old_note(db)),
                 {"status": "found", "kind": row["kind"], "name": row["name"], **data, **(extra if more else {})})


def world_tier(region, level=0, site="", *, root=None):
    """大世界难度选哪一档：怪最弱的、抓到的潜能上限最高的，以及怪不超过 level 级的最高一档。给了 site（群落编号）就按那一群的实际等级。"""
    db = base(root)
    if db is None:
        return no_data()
    scene, level = find_map(region), read_number(level)
    if scene is None:
        return _bad_region(region)
    if level is None:
        return reply(False, "怪最多多少级（level）要填数字。", {"status": "bad_number"})
    tiers = [dict(r) for r in db.rows("SELECT no, name, low, high, potential, potential_no, unlock FROM tier WHERE scene = ? ORDER BY no", scene)]
    if not tiers:
        return _unknown(db, f"{MAPS[scene][1]}的大世界难度", ("难度",))
    where = MAPS[scene][1]
    code = re.sub(r"\s", "", str(site or ""))
    if code:
        code = say(code if code.startswith(("群落", "站立")) else f"群落{code}")
        rows = db.rows("""SELECT levels FROM habitat JOIN site ON site.id = habitat.site
            WHERE code = ? AND scene = ? AND phase != 1 AND hidden = 0""", code, scene)
        levels = [json.loads(r["levels"]) for r in rows if r["levels"] not in ("", "{}")]
        if not levels:
            return reply(False, f"{where}的{code}查不到每一档多少级（没有这一群，或等级不跟难度走）。", {"status": "not_found"})
        for t in tiers:
            here = [v[str(t["no"])] for v in levels if str(t["no"]) in v]
            t["low"], t["high"] = min(here), max(here)
        where += f"的{code}"
    weakest = min(tiers, key=lambda t: (t["high"], t["low"], t["no"]))
    potent = max(tiers, key=lambda t: (t["potential_no"], -t["no"]))
    fit = [t for t in tiers if level and t["high"] <= level]
    best = fit[-1] if fit else None

    def says(t):
        around = t["low"] if t["low"] == t["high"] else f"{t['low']}–{t['high']}"
        return f"第 {t['no']} 档「{t['name']}」（怪 {around} 级，潜能最高 {t['potential']}）"
    lines = [f"怪最弱：{says(weakest)}", f"抓到的潜能上限最高：{says(potent)}"]
    if best is weakest:
        lines[0] = f"怪最弱的也是第 {weakest['no']} 档"
    if level:
        lines.insert(0, f"怪不超过 {number(level)} 级的最高一档：{says(best)}" if best else
                     f"没有哪一档的怪全在 {number(level)} 级以内，最弱的一档也到 {weakest['high']} 级。")
    lines.append("换档要先解锁，换完有冷却（多久表里没写清）；已经刷出来的奇波受不受影响，数据里没有，要实机看。")
    data = {"status": "found", "map": MAPS[scene][1], "site": code, "weakest": weakest["no"], "best_potential": potent["no"],
            "fit": best and best["no"], "tiers": tiers}
    return reply(True, card(f"{where}选哪一档难度：", lines, False, old_note(db)), data, [f'lookup("{(best or weakest)["name"]}", kind="难度")'])
