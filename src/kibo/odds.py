"""特殊奇波（异色、闪光、星彩和它们的组合）出现的概率、平均要几只、要花多久。只算数，不看画面，不产生任何键鼠输入。

数字来自本机资料库里的两套刷新权重：凌晨 4 点整图刷新用一套，其余时候（打掉后重生）用另一套。
没核实的规则一条都不算进去，只在结果里写明。约定见 docs/spec/knowledge.md。
"""
from __future__ import annotations

import json
import math
import re
import statistics

from src.kibo.channel import knowledge as K

NORMAL = "普通"
WHEN = ("daily", "respawn")          # 4 点整图刷新；其余时候（打掉后重生）
SURE = .9
NOT_COUNTED = ("探索等级能加多少闪光概率：没核实", "每类特殊奇波的数量上限怎么算：没核实", "保底（久不出会不会补一只）：没核实",
               "站着不动的奇波会不会变成特殊：没核实", "打掉以后隔多久重生：没核实")
SHORT_NOTE = "\n没核实、没算进去：保底、数量上限、探索加成、站着不动的奇波"


def chance(weights):
    """一套刷新权重 → (出特殊的概率, {哪种特殊: 概率})。有几种奇波的权重合计差一，所以除以实际合计。"""
    total = sum(weights.values())
    kinds = {name: value / total for name, value in weights.items() if name != NORMAL}
    return sum(kinds.values()), kinds


def heads_for(p, sure=SURE):
    """每只的概率是 p 时，要几只才有 sure 的把握至少见到一只。"""
    return math.ceil(math.log(1 - sure) / math.log(1 - p) - 1e-9)


def batch(parts, per_hour=0, seen=0):
    """一批奇波 [(只数, 权重)] 的账。只数可以带小数：随机点按机会折算。

    chance 每只的平均概率；one_in 平均几只出一只；expect 这一批期望几只；any 至少出一只的机会；ninety 九成把握要几只；
    hours、hours_90 按每小时 per_hour 只要几小时；none_yet 看了 seen 只一只都没有的概率。
    """
    heads = sum(n for n, _ in parts)
    each = [(n, *chance(weights)) for n, weights in parts]
    expect = sum(n * p for n, p, _ in each)
    p = expect / heads if heads else 0
    names = dict.fromkeys(name for _, _, k in each for name in k)
    kinds = {name: sum(n * k.get(name, 0) for n, _, k in each) / heads for name in names} if heads else {}
    need = heads_for(p) if 0 < p < 1 else None
    return {"chance": p, "one_in": 1 / p if p else None, "by_kind": kinds, "expect": expect,
            "any": 1 - math.prod((1 - q) ** n for n, q, _ in each), "ninety": need,
            "hours": 1 / p / per_hour if p and per_hour else None, "hours_90": need / per_hour if need and per_hour else None,
            "none_yet": (1 - p) ** seen}


def _percent(p, digits=3):
    return f"{p * 100:.{digits}g}%"


def _card(db, head, lines):
    return K.card(head, lines, False, SHORT_NOTE + K.old_note(db), "…")


def _refuse(text, status):
    return K.reply(False, text, {"status": status})


def _batches(rows, per_hour, seen):
    return {when: batch([(r["heads"], json.loads(r[when])) for r in rows], per_hour, seen) for when in WHEN}


def _living(db, where, *args):
    """能出特殊的奇波：只数和两套权重。平时不出现的不算；随机点只数换过以后的那一批。"""
    return db.rows(f"""SELECT habitat.count AS heads, habitat.name, pet, daily, respawn FROM habitat JOIN site ON site.id = habitat.site
        JOIN odds ON odds.key = habitat.odds WHERE special = 1 AND hidden = 0 AND phase != 1 AND {where}""", *args)


def _effort(result, per_hour, seen, sweep=False):
    """「按每小时几只」和「看了几只都没有」两行。4 点那批一天就那么多只，只有扫整张图时才值得按小时算。"""
    daily, again = result["daily"], result["respawn"]
    lines = []
    if per_hour and again["hours"]:
        lines.append(f"按每小时 {K.number(per_hour)} 只：打重生平均 {K.number(again['hours'])} 小时，九成把握 {K.number(again['hours_90'])} 小时"
                     + (f"；扫 4 点那批平均 {K.number(daily['hours'])} 小时" if sweep else ""))
    if seen:
        lines.append(f"{seen:.0f} 只全没有的机会：4 点那批 {_percent(daily['none_yet'])}，打重生 {_percent(again['none_yet'])}")
    return lines


def _overview(db):
    rows = [(json.loads(r["daily"]), json.loads(r["respawn"])) for r in db.rows("SELECT daily, respawn FROM odds WHERE key LIKE 'pet:%'")]
    data = {"status": "found", "species": len(rows), "not_counted": list(NOT_COUNTED), "maps": {}}
    for i, when in enumerate(WHEN):
        values = [chance(pair[i])[0] for pair in rows]
        data[when] = {"median": statistics.median(values), "lowest": min(values), "highest": max(values)}
    for scene, (code, name) in K.MAPS.items():
        if living := _living(db, "scene = ?", scene):
            got = _batches(living, 0, 0)
            data["maps"][code] = {"name": name, "heads": sum(r["heads"] for r in living), **{when: got[when]["expect"] for when in WHEN}}
    daily, again = data["daily"], data["respawn"]
    lines = [f"凌晨 4 点整图刷新：中位 {_percent(daily['median'], 2)}（{_percent(daily['lowest'], 2)}–{_percent(daily['highest'], 2)}）",
             f"打掉再重生：中位 {_percent(again['median'], 2)}（{_percent(again['lowest'], 2)}–{_percent(again['highest'], 2)}），"
             f"{1 / again['median']:.0f} 只出一只",
             "4 点刷新后平均有几只特殊：" + "，".join(f"{m['name']} {K.number(m['daily'])}" for m in data["maps"].values())]
    return K.reply(True, _card(db, f"{len(rows)} 种奇波有概率可查，每只是特殊奇波（异色、闪光、星彩）的机会：", lines), data, ['special_odds("奇波名")'])


def _group(db, code, per_hour, seen):
    site = db.rows("SELECT * FROM site WHERE code = ?", code)
    if not site:
        return _refuse(f"本机没有「{K.say(code)}」这一群。群落编号用 kibo_spawns 查。", "not_found")
    rows = _living(db, "site.id = ?", site[0]["id"])
    where = f"{code}（{K.MAPS[site[0]['scene']][1]}·{site[0]['area'] or '没标区域'}）"
    data = {"status": "found", "site": code, "heads": sum(r["heads"] for r in rows), "not_counted": list(NOT_COUNTED)}
    if not rows:
        return K.reply(True, _card(db, f"{where}：按刷新表，这一群不会出特殊。", []), data)
    data.update(_batches(rows, per_hour, seen), kibo=[{"name": r["name"], "heads": r["heads"]} for r in rows])
    daily, again = data["daily"], data["respawn"]
    lines = [f"凌晨 4 点整图刷新：至少出一只的机会 {_percent(daily['any'])}",
             f"打掉重生一轮：{_percent(again['any'])}，平均 {1 / again['expect']:.0f} 轮出一只", *_effort(data, per_hour, seen)]
    return K.reply(True, _card(db, f"{where}，能出特殊的 {K.number(data['heads'])} 只：", lines), data)


def _map(db, scene, per_hour, seen):
    code, name = K.MAPS[scene]
    rows = _living(db, "scene = ?", scene)
    if not rows:
        return _refuse(f"本机没有{name}的刷新点资料。", "not_found")
    still = db.rows("""SELECT habitat.count AS heads, hidden, daily FROM habitat JOIN site ON site.id = habitat.site
        LEFT JOIN odds ON odds.key = habitat.odds WHERE site.kind = '站立' AND scene = ?""", scene)
    data = {"status": "found", "map": name, "heads": sum(r["heads"] for r in rows), **_batches(rows, per_hour, seen),
            "not_counted": list(NOT_COUNTED),
            "standing": {"heads": sum(r["heads"] for r in still), "hidden": sum(r["heads"] for r in still if r["hidden"]), "verified": False,
                         "expect_if_counted": sum(r["heads"] * chance(json.loads(r["daily"]))[0] for r in still if r["daily"])}}
    lines = [f"凌晨 4 点整图刷新后，平均有 {K.number(data['daily']['expect'])} 只特殊",
             f"全部打掉重生一轮，平均出 {K.number(data['respawn']['expect'])} 只", *_effort(data, per_hour, seen, sweep=True)]
    return K.reply(True, _card(db, f"{name}，能出特殊的奇波约 {data['heads']:.0f} 只：", lines), data, ['special_odds("奇波名")'])


def _species(db, name, per_hour, seen, family):
    row, exact, stop = K._one(db, name, ("奇波",), "special_odds")
    if stop:
        return stop
    info = json.loads(row["data"])
    line = info["line"] if family else [{"code": row["code"], "name": row["name"]}]
    marks = ",".join("?" * len(line))
    base = db.rows(f"SELECT 1 AS heads, name, daily, respawn FROM odds WHERE key IN ({marks})", *(f"pet:{m['code']}" for m in line))
    if not base:
        return _refuse(f"表里没有给「{row['name']}」配特殊刷新的权重，算不了，也别猜。", "no_odds")
    found = _living(db, f"site.kind = '群落' AND pet IN ({marks})", *(int(m["code"]) for m in line))
    data = {"status": "found", "name": row["name"], "line": line, "heads": sum(r["heads"] for r in found), "not_counted": list(NOT_COUNTED),
            **_batches(found if family and found else base, per_hour, seen)}      # 一个系按野外实际各有多少只来混
    if found:
        for when, got in _batches(found, 0, 0).items():
            data[when].update(expect=got["expect"], any=got["any"])
    else:
        for when in WHEN:
            data[when].update(expect=0, any=0)
    daily, again = data["daily"], data["respawn"]
    who = row["name"] + ("和它的进化系" if family else "")
    if not daily["chance"] and not again["chance"]:
        return K.reply(True, _card(db, f"按刷新表，{who}不会出特殊。", []), data)
    there = f"野外 {K.number(data['heads'])} 只，平均每天出 {K.number(daily['expect'])} 只特殊" if found else "野外没有能出特殊的刷新点"
    lines = [f"4 点整图刷新：{_percent(daily['chance'])}，{daily['one_in']:.0f} 只出一只；{there}",
             f"打掉再重生：{_percent(again['chance'])}，{again['one_in']:.0f} 只出一只", *_effort(data, per_hour, seen)]
    return K.reply(True, _card(db, K._guess(name, row, exact) + f"{who}每只出特殊的机会：", lines), data, [f'kibo_spawns("{row["name"]}")'])


def special_odds(name="", per_hour=0, seen=0, family=False, *, root=None):
    """某种奇波、某个群落（写「群落12」）或某张图出特殊奇波的概率；不给名字就报全部奇波的范围。

    per_hour 每小时能看或能打几只，用来估要多久；seen 已经看了几只一只都没有；family 连同进化系一起算。
    """
    db = K.base(root)
    if db is None:
        return K.no_data()
    per_hour, seen = K.read_number(per_hour), K.read_number(seen)
    if per_hour is None or seen is None or min(per_hour, seen) < 0:
        return _refuse("每小时几只、看了几只要填数字，不能是负数。", "bad_number")
    text = str(name).strip()
    if not text:
        return _overview(db)
    if re.fullmatch(r"(群落|站立)\s*\d+", text):
        return _group(db, re.sub(r"\s", "", text), per_hour, seen)
    key = K.norm(text)
    scene = next((s for s, (code, title) in K.MAPS.items() if key in (code, K.norm(title))), None)
    return _map(db, scene, per_hour, seen) if scene else _species(db, text, per_hour, seen, family)
