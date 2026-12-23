"""角色循环档案：一个人有哪些招、多久能再放、放完多久能动、叠或耗哪种印记。只读文件，不产生键鼠输入。

从本机解包出来的战斗数据生成。每一项都记着出处：表、时间轴、说明文字是数据里有的，推断是程序自己猜的。
数据只留本机、不提交；没有数据时用 basic() 的通用档案，照样能打。约定见 docs/spec/battle.md。
"""
from __future__ import annotations

import gzip
import json
import os
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path

HARVEST = Path(os.environ.get("KIBO_HARVEST") or "harvest")
TABLE, TRACK, TEXT, GUESS, OWNER = "表", "时间轴", "说明文字", "推断", "用户改的"
SAME = "同上次"      # 有人的技能是「再得一枚队里上次得到的印记」，得哪种要看当时
SLOTS = {"attack": "普攻", "heavy_attack": "重击", "skill": "星鸣技", "ultimate": "星决技", "entry": "入场星携技",
         "exit": "留场星携技", "counter": "反制技", "dodge_forward": "闪避", "limit_evade": "完美闪避",
         "extreme_counter": "极限反击", "coop": "星结合击", "command_kibo": "奇波技"}
TRIGGERS = {0: "按下", 1: "按住", 2: "松开"}
# 说明文字写在谁那里、哪个小标题下面。星携技那一段里还写着极限反击和反制。
SWAP = ("entry", "exit")
SECTION = {"attack": (("attack",), "普攻"), "heavy_attack": (("attack",), "重击"), "skill": (("skill",), "星鸣技"),
           "coop": (("skill",), "星结合击"), "ultimate": (("ultimate",), "星决技"), "entry": (SWAP, "星携技"), "exit": (SWAP, "星携技"),
           "extreme_counter": (SWAP, "极限反击"), "counter": (SWAP, "精准防御|完美招架")}
ALLOW = {"allowAttack": "attack", "allowSkill1": "heavy_attack", "allowSkill2": "skill", "allowSkill3": "ultimate",
         "allowDodge": "dodge_forward", "allowCountermeasuresSkill": "counter"}
INVINCIBLE = 700000     # 「技能无敌状态」元素：免疫伤害和控制，时长就是这条轨的长度
FPS = 60.
# 查不到真实时长的强化招式，按每秒最多打出这么多倍率反推最少要多久。星鸣技和星决技每秒大约 200 到 320。
FASTEST = {"heavy_attack": 350., "attack": 180.}
# 没有时间轴时的通用时间：(动作全长, 多久能接普攻, 多久能闪和反制)，取现有角色的中间值。
USUAL = {"attack": (2.4, .6, 0.), "heavy_attack": (3.5, 1.1, 0.), "skill": (4.2, 1.4, 0.), "ultimate": (5.6, 4., 4.), "entry": (4.9, 1.8, 1.8),
         "exit": (2., 0., 0.), "counter": (2.7, .42, 0.), "dodge_forward": (.5, .05, .05), "limit_evade": (2.8, .7, .7),
         "extreme_counter": (3.5, .8, .1), "coop": (3.9, .85, .85), "command_kibo": (2.8, .6, 0.)}
# 预警特效的名字 → 颜色。看特效不看音效：红色特效有的配着黄色的声音。
COLOURS = (("attackhint_1", "黄"), ("ring01", "黄"), ("attackhint", "红"), ("ring02", "红"), ("warning", "地面"))
GAINS = ("energy", "kibo_energy", "stance")
PER_SECOND = (1.5, 5.9, .38)    # 普攻每秒回星决能量、奇波能量和削架势的中间值，命中条目没填时用
AMOUNT = re.compile(r"(?:(\d+)次)?((?:\d+(?:\.\d+)?%/)*\d+(?:\.\d+)?%)(?:攻击力|防御力|的?.属性伤害)")
MARKS = r"(?:至多)?\d+枚.印记"


@dataclass(frozen=True, slots=True)
class Move:
    """一招。时间都从按下算起，单位秒；倍率是一级时打满的合计（% 攻击力）。"""
    slot: str
    name: str = ""
    skill_id: int = 0
    cooldown_s: float = 0.
    charges: int = 1                # 能存几次
    cost: float = 0.                # 要多少星决能量
    trigger: str = "按下"
    hold_s: float = 0.              # 按住多久才触发
    full_s: float = 0.              # 蓄满要按住多久；不用蓄力的和 hold_s 一样
    length_s: float = 0.            # 整个动作多长；普攻是打完一整轮
    free_s: dict = field(default_factory=dict)      # 多久以后能接哪种动作
    safe_s: float = 0.              # 从按下起无敌到第几秒
    swap_s: float = 0.              # 这段时间内换人，这招照样打完
    hits_s: tuple = ()
    steps_s: tuple = (0.,)          # 普攻每一段从第几秒开始
    power: float = 0.
    energy: float = 0.              # 全打中回多少星决能量
    kibo_energy: float = 0.
    stance: float = 0.              # 削架势的相对大小，只能拿来互相比
    gains: dict = field(default_factory=dict)       # 得到哪种印记、几枚
    spends: dict = field(default_factory=dict)
    effect_s: float = 0.            # 增益持续多久
    basis: dict = field(default_factory=dict)       # 每一项的出处，没写的就是推断

    def free(self, kind):
        """多久以后能接这种动作。数据漏写的按已知里最晚的算；同一招再放要等它做完。"""
        if kind in self.free_s or kind == self.slot or not self.free_s:
            return self.free_s.get(kind, self.length_s)
        return max(self.free_s.values())


@dataclass(frozen=True, slots=True)
class Profile:
    id: int
    name: str
    element: int | None = None
    sub_element: int | None = None
    profession: str = ""
    swap: str = "entry"             # entry 入场型，exit 留场型
    moves: dict = field(default_factory=dict)
    order: tuple = ()               # 好了就先放哪个
    follow: dict = field(default_factory=dict)      # 放完这招马上接什么：{招: (动作, 倍率, 要占几秒)}
    versus: dict = field(default_factory=dict)      # 打哪种属性多疼：{对方属性: 伤害加减}
    basis: dict = field(default_factory=dict)

    def rate(self):
        """一直普攻每秒打多少倍率。"""
        a = self.moves.get("attack")
        return a.power / a.length_s if a and a.length_s else 0.


@dataclass
class Sources:
    characters: list
    skills: dict
    tracks: dict = field(default_factory=dict)      # 技能时间轴
    opens: dict = field(default_factory=dict)       # {(技能, 第几段): [(第几秒起, 能接哪些动作)]}
    chain: dict = field(default_factory=dict)       # {(技能, 第几段): (第几秒, 下一个技能, 第几段)}
    hits: dict = field(default_factory=dict)        # 伤害条目 → (星决能量, 奇波能量, 削架势)
    charge: dict = field(default_factory=dict)      # 重击 → 蓄满要几秒
    versus: dict = field(default_factory=dict)      # {我方属性: {对方属性: 伤害加减}}


# ---------------------------------------------------------------- 说明文字

def _sections(text):
    parts = re.split(r"(?m)^【([^】]+)】", text or "")
    return dict(zip(parts[1::2], parts[2::2]))


def _sentences(text):
    return [s for s in re.split(r"[。；\n]", text) if s]


def _amount(sentence):
    sentence = sentence.partition("可提前结束")[0]     # 提前松手是另一种打法，不能和蓄满的加在一起
    return sum(int(n or 1) * sum(float(v.rstrip("%")) for v in values.split("/")) for n, values in AMOUNT.findall(sentence))


def _first_amount(text):
    """第一句写了倍率的话。后面的多半是派生、强化这类有条件的，不能加在一起。"""
    return next((v for v in map(_amount, _sentences(text)) if v), 0.)


def _marks(text, verb):
    """「获得／消耗 N 枚某印记」。同一种只取第一次出现的，后面的是强化以后的数。"""
    found = {}
    for group in re.findall(rf"{verb}({MARKS}(?:[与或和]{MARKS})*)", text):
        for count, element in re.findall(r"(\d+)枚(.)印记", group):
            found.setdefault(element, int(count))
    if verb == "获得" and (same := re.search(r"再次获得(\d+)枚全队上次获得的印记", text)):
        found[SAME] = int(same[1])
    return found


def _follow(slot, text, attack, heavy, others):
    """放完这招马上接什么最值。照说明文字里的几种写法找，找不到就是没有。"""
    full = max(map(_amount, _sentences(heavy)), default=0.)
    for state in re.findall(r"(?:获得|赋予敌方)(?:\d+层)?「(.+?)」", text):
        used = re.search(rf"(?:拥有|被赋予)「{re.escape(state)}」|「{re.escape(state)}」效果持续期间", heavy)
        if used:
            return "heavy_attack", _first_amount(heavy[used.start():]) or full
    if kind := re.search(r"重击第(.)型", text):
        return "heavy_attack", _first_amount(heavy.partition(f"重击第{kind[1]}型：")[2]) or full
    if "长按攻击键" in text and "重击" in text:
        return "heavy_attack", full
    title = SECTION[slot][1]
    for s in _sentences(heavy):
        if title in s and re.search("长按攻击键|重击蓄力", s) and not re.search("若|拥有", s):
            return "heavy_attack", _amount(s) or full
    if more := re.search(r"(?:按攻击键|普攻)[^。]{0,16}?(追击|强化普攻|重击第三段)[^。]*", text):
        pool = [heavy] if more[1] == "重击第三段" else [attack, others]
        named = [_amount(s) for t in pool for s in _sentences(t) if pool == [heavy] or more[1] in s]
        return "attack", _amount(more[0]) or max(named, default=0.)
    return None


# ---------------------------------------------------------------- 时间轴

def _first_part(track):
    """一个技能常带几套动作，第一套才是直接按出来的那套，编号是 0 或者 sub_skills 的头一个。"""
    subs = {row["sub"] for key in ("anim", "hits", "bullets", "other_states") for row in track.get(key) or ()}
    return 0 if 0 in subs or not track.get("sub_skills") else track["sub_skills"][0]


def _follow_time(src, move, power):
    """接的这一下从按下到能再普攻要多久（推断）：蓄力加收招、时间轴上最慢的那套动作、按倍率反推，取最长的。"""
    slowest = 0.
    if move.slot == "heavy_attack":
        parts = [node for node in src.opens if node[0] == move.skill_id]
        slowest = max((_free(src.opens, node).get("attack", 0.) for node in parts), default=0.)
    return round(max(1., move.full_s + .6, slowest, power / FASTEST[move.slot]), 2)


def _track_hits(track, part, values):
    """这一套里每次命中的时刻和回能、削架势。子弹按发射时刻算，飞行时间要看距离，这里不知道。"""
    out = []
    for row in track.get("hits") or ():
        if row["sub"] == part:
            start, end = row["t"]
            gap = (row.get("interval") or 9999) / FPS
            times = [start + k * gap for k in range(int(max(0., end - start - .001) / gap) + 1)]
            out += [(t, d["id"]) for t in times for d in row["damage"][:1]]
    for row in track.get("bullets") or ():
        if row["sub"] == part:
            out += [(row["t"][0], d["id"]) for b in row["bullets"] for d in b["damage"][:1]]
    # 不回能、削架势又高得离谱（0.5 以上，正常一下不到 0.5）的条目是没填的默认值，当不知道
    known = {uid: v for uid, v in values.items() if v[0] or v[2] < .5}
    return sorted(((round(t, 3), known.get(uid)) for t, uid in out), key=lambda h: h[0])


def _free(opens, node):
    earliest = {}
    for start, kinds in opens.get(node, ()):
        for kind in kinds:
            earliest[kind] = min(start, earliest.get(kind, start))
    return earliest


def _timing(slot, uid, src):
    """从时间轴取这招的时间和回能；没有时间轴返回空。普攻沿连段一直接到最后一段。"""
    track = src.tracks.get(str(uid))
    if not track or not track.get("duration_s"):
        return {}
    part = _first_part(track)
    states = [r for r in track.get("other_states") or () if r["sub"] == part and r["t"][0] < .1]
    free = _free(src.opens, (uid, 0))
    if ends := [r["t"][1] for r in track.get("input_ignore") or () if "SwitchHero" in r["ignore"]]:
        free["swap"] = max(ends)
    got = {"length_s": track["duration_s"], "free_s": free,
           "safe_s": max((r["t"][1] for r in states if r.get("int") == INVINCIBLE), default=0.),
           "swap_s": max((r["t"][1] for r in states if r["state"] == "SwapCancel"), default=0.)}
    hits, steps = _track_hits(track, part, src.hits), [0.]
    if slot == "attack":
        node, start, seen = (uid, 0), 0., {(uid, 0)}
        while node in src.chain:
            gap, *after = src.chain[node]
            node = tuple(after)
            nxt = src.tracks.get(str(node[0]))
            if node in seen or nxt is None:
                break
            seen.add(node)
            start = round(start + gap, 3)
            steps.append(start)
            # 前一段后半截的命中会被下一段打断，不算
            hits = [h for h in hits if h[0] < start]
            sub = _first_part(nxt) if node[1] == 0 else node[1]
            hits += [(round(start + t, 3), v) for t, v in _track_hits(nxt, sub, src.hits)]
        last = _free(src.opens, node).get("attack") or 1.
        got["length_s"] = round(start + last, 3)
        got["steps_s"] = tuple(steps)
        hits = [h for h in hits if h[0] < got["length_s"]]
        # 每一段出手后都能随时闪和反制，只有接下一段普攻要等
        free["attack"] = steps[1] if len(steps) > 1 else last
    got["hits_s"] = tuple(t for t, _ in hits)
    known = [v for _, v in hits if v]
    if len(known) * 2 >= len(hits) > 0:
        got.update({name: round(sum(v[i] for v in known) * len(hits) / len(known), 3) for i, name in enumerate(GAINS)})
    return got


def _usual(slot):
    length, attack, defend = USUAL[slot]
    late = {k: attack for k in ("attack", "heavy_attack", "skill", "ultimate")}
    return {"length_s": length, "free_s": {**late, "counter": defend, "dodge_forward": defend}, "hits_s": (attack / 2,)}


# ---------------------------------------------------------------- 生成

def _move(slot, uid, src, texts):
    raw = src.skills.get(str(uid))
    if raw is None:
        return None
    logic = raw.get("logic") or {}
    row = {"name": raw.get("name_zh") or "", "skill_id": int(uid), "cooldown_s": (logic.get("cool_down_ms") or 0) / 1000,
           "charges": logic.get("cool_down_count") or 1, "cost": logic.get("sp_cost") or 0,
           "trigger": TRIGGERS.get(logic.get("input_trigger_type"), "按下"), "hold_s": (logic.get("hold_trigger_time_ms") or 0) / 1000}
    basis = dict.fromkeys(row, TABLE)
    row["full_s"], basis["full_s"] = max(row["hold_s"], src.charge.get(uid, 0.)), TRACK if uid in src.charge else TABLE
    timing = _timing(slot, uid, src)
    basis.update(dict.fromkeys(timing, TRACK))
    row.update(timing or _usual(slot))
    if text := texts.get(slot):
        # 「在某状态期间」「拥有某状态时」才有的伤害，按下去不一定有，不算
        always = "。".join(x for x in _sentences(text) if not re.match("在「|(?:若|如)?拥有", x))
        said = {"power": _first_amount(always), "gains": _marks(text, "获得"), "spends": _marks(text, "消耗"),
                "effect_s": max(map(float, re.findall(r"持续(\d+(?:\.\d+)?)秒", text)), default=0.)}
        basis.update(dict.fromkeys(said, TEXT))
        row.update(said)
    move = Move(slot, basis=basis, **row)
    if move.power and "energy" not in row:      # 有伤害却没有能用的命中条目
        busy = move.length_s if slot == "attack" else min(move.length_s, max(1., move.free("attack")))
        move = replace(move, **{name: round(rate * busy, 3) for name, rate in zip(GAINS, PER_SECOND)})
    # 所有人的星决技都不给自己回能
    return replace(move, energy=0., kibo_energy=0.) if slot == "ultimate" else move


def _order(moves, texts):
    """好了就先放哪个。合击能直接打空架势，永远最先；星鸣技攒的印记归星决技用时，先放星鸣技。"""
    skill, ultimate = moves.get("skill"), moves.get("ultimate")
    first = ["ultimate", "skill"]
    if skill and ultimate and (skill.gains.keys() & ultimate.spends.keys() or "刷新星鸣技" in texts.get("ultimate", "")):
        first.reverse()
    return tuple(s for s in ("coop", *first, "command_kibo") if s in moves)


def build(src):
    """全部角色的档案：{角色 ID: Profile}。缺一项就少一项，不报错。"""
    out = {}
    for c in src.characters:
        ids = {s["role"]: s["skill"] for s in c["slots"]}
        said = {}
        for role in ("attack", "skill", "ultimate", *SWAP):
            levels = (src.skills.get(str(ids.get(role))) or {}).get("levels") or [{}]
            said[role] = _sections(levels[0].get("description_plain_filled"))
        texts = {}
        for slot, (roles, title) in SECTION.items():
            for role in roles:
                for name, body in said[role].items():
                    if re.fullmatch(title, name):
                        texts[slot] = body
        moves = {slot: m for slot in SLOTS if slot in ids and (m := _move(slot, ids[slot], src, texts))}
        attack, heavy = texts.get("attack", ""), texts.get("heavy_attack", "")
        follow = {}
        for slot in ("skill", "ultimate", *SWAP):
            if slot in moves and slot in texts and (found := _follow(slot, texts[slot], attack, heavy, texts.get("skill", ""))) and found[1]:
                follow[slot] = (*found, _follow_time(src, moves[found[0]], found[1]))
        basis = {**dict.fromkeys(("id", "name", "element", "sub_element", "profession", "swap", "versus"), TABLE), "follow": TEXT, "order": GUESS}
        out[c["id"]] = Profile(c["id"], c["name"], c.get("element"), c.get("sub_element"), c.get("profession_name") or "",
                               c.get("swap_skill_type") or "entry", moves, _order(moves, texts), follow, src.versus.get(c.get("element"), {}), basis)
    return out


def basic(uid=0, name="不认识的角色"):
    """不知道是谁时用的通用档案：时间取中间值，冷却往长里估，不假设有无敌。全部是推断。"""
    cooldown = {"skill": 24., "entry": 24., "command_kibo": 24., "dodge_forward": 1.}
    power = {"attack": 300., "heavy_attack": 90., "skill": 200., "ultimate": 700., "entry": 150., "counter": 90., "extreme_counter": 90.}
    extra = {"ultimate": {"cost": 100}, "dodge_forward": {"charges": 3}, "heavy_attack": {"hold_s": .25, "trigger": "按住"}}
    moves = {slot: Move(slot, SLOTS[slot], cooldown_s=cooldown.get(slot, 0.), power=power.get(slot, 0.), **extra.get(slot, {}), **_usual(slot))
             for slot in SLOTS if slot != "exit"}
    return Profile(uid, name, moves=moves, order=("coop", "ultimate", "skill", "command_kibo"))


def explain(profile):
    """逐项列出 (招, 项目, 值, 出处)，给界面和核对用。招为空的是角色本身的项目。"""
    rows = [("", f.name, getattr(profile, f.name), profile.basis.get(f.name, GUESS))
            for f in fields(Profile) if f.name not in ("moves", "basis")]
    for slot, m in profile.moves.items():
        rows += [(slot, f.name, getattr(m, f.name), m.basis.get(f.name, GUESS)) for f in fields(Move) if f.name not in ("slot", "basis")]
    return rows


# ---------------------------------------------------------------- 存取和用户改动

def _from_dict(row):
    moves = {slot: Move(**{**m, "hits_s": tuple(m["hits_s"]), "steps_s": tuple(m["steps_s"])}) for slot, m in row["moves"].items()}
    return Profile(**{**row, "moves": moves, "order": tuple(row["order"]), "follow": {k: tuple(v) for k, v in row["follow"].items()},
                      "versus": {int(k): v for k, v in row["versus"].items()}})


def save(profiles, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(p) for p in profiles.values()], ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")


def load(path):
    return {p.id: p for p in map(_from_dict, json.loads(Path(path).read_text(encoding="utf-8")))}


def edit(profile, change):
    """照用户的改动另出一份：{"order": [...], "moves": {"skill": {"cooldown_s": 12}}}。写错了就报错，不悄悄忽略。"""
    if unknown := change.keys() - {"order", "moves"}:
        raise ValueError(f"档案里没有这些可改的项目：{'、'.join(sorted(unknown))}")
    basis, moves = dict(profile.basis), dict(profile.moves)
    order = tuple(change.get("order", profile.order))
    if wrong := [s for s in order if s not in moves]:
        raise ValueError(f"{profile.name} 没有这些招：{'、'.join(map(str, wrong))}")
    if "order" in change:
        basis["order"] = OWNER
    kinds = {f.name: {"float": float, "int": int}[f.type] for f in fields(Move) if f.type in ("float", "int") and f.name != "skill_id"}
    for slot, row in change.get("moves", {}).items():
        if slot not in moves:
            raise ValueError(f"{profile.name} 没有这一招：{slot}")
        for name, value in row.items():
            good = name in kinds and type(value) in (int, float) and 0 <= value < 1e6 and kinds[name](value) == value
            if not good:
                raise ValueError(f"{SLOTS[slot]}的「{name}」要填 0 以上的{'整数' if kinds.get(name) is int else '数字'}")
        old = moves[slot]
        moves[slot] = replace(old, **{k: kinds[k](v) for k, v in row.items()}, basis={**old.basis, **dict.fromkeys(row, OWNER)})
    return replace(profile, order=order, moves=moves, basis=basis)


# ---------------------------------------------------------------- 读本机数据

def _lines(path):
    if path.is_file():
        with gzip.open(path, "rt", encoding="utf-8") as file:
            yield from file


def _nodes(path, wanted):
    """动作文件 → (技能, 第几段)。文件有几万行，只解析用得着的。"""
    nodes = {}
    for line in _lines(path):
        found = re.search(r"skill_control_(\d+)\.asset", line[:300])
        if found and int(found[1]) in wanted:
            for index, player in enumerate(json.loads(line).get("skillControlData", {}).get("skillPlayers", ())):
                for track in player.get("skillTrackDatas", ()):
                    nodes[track.split("#")[0]] = (int(found[1]), index)
    return nodes


def alert_colour(effect):
    return next((colour for key, colour in COLOURS if key in (effect or "")), None)


def leads(pairs):
    """一种敌人的预警提前量：{颜色: (几秒后打到, …)}。相差 0.25 秒以内的并成一档，最多留最常见的三档。"""
    groups = defaultdict(list)
    for colour, lead in sorted(pairs):
        if lead < .35:      # 从看见到按下就要 0.2 秒，这么短来不及
            continue
        if not groups[colour] or lead - groups[colour][-1][0] > .25:
            groups[colour].append([])
        groups[colour][-1].append(lead)
    return {colour: tuple(sorted(round(sum(g) / len(g), 3) for g in sorted(found, key=len)[-3:])) for colour, found in groups.items()}


def read_leads(root=HARVEST):
    """{敌人 ID: leads}，没有数据返回空。只发子弹的招要看距离，这里不算。"""
    try:
        line = json.loads((Path(root) / "gapfill/battle/out/battle_timeline.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out = {}
    for enemy in line["enemies"]:
        pairs = []
        for track in (line["skills"].get(str(s["skill_id"])) or {} for s in enemy["skills"]):
            for w in track.get("warnings") or ():
                hits = [h["t"][0] for h in track.get("hits") or () if h["sub"] == w["sub"] and h["t"][0] >= w["t"][0]]
                if hits and (colour := alert_colour(w.get("fx"))):
                    pairs.append((colour, min(hits) - w["t"][0]))
        out[enemy["enemy_id"]] = leads(pairs)
    return out


def read_sources(root=HARVEST):
    """读解包产物。主表没有或坏了返回 None；时间轴那几份没有也能用，只是时间都变成推断。"""
    root = Path(root)
    try:
        main = json.loads((root / "combat/combat.json").read_text(encoding="utf-8"))
        characters, skills = main["characters"], main["skills"]
    except (OSError, ValueError, KeyError):
        return None
    try:
        tracks = json.loads((root / "gapfill/battle/out/skill_summary_all.json").read_text(encoding="utf-8"))["skills"]
    except (OSError, ValueError, KeyError):
        tracks = {}
    wanted = {s["skill"] for c in characters for s in c["slots"]} | {s for c in characters for s in c.get("backup_skills") or ()}
    objects = root / "gapfill/tables/azurconfig/objects"
    nodes = _nodes(objects / "ConfigSkillControlConfig.jsonl.gz", wanted)
    opens, links, charge = defaultdict(list), defaultdict(list), {}
    for line in _lines(objects / "ConfigEventBridgeBehaviorData.jsonl.gz"):
        row = json.loads(line)
        node = nodes.get(row["_path"])
        if node is None:
            continue
        at = round(row.get("startFrame", 0) / FPS, 3)
        if row["bridge"] == "InterruptSkill" and (kinds := {kind for flag, kind in ALLOW.items() if row.get(flag)}):
            opens[node].append((at, kinds))
        if row["bridge"] == "Charging" and at:      # 最后一档蓄力从这时开始
            charge[node[0]] = max(at, charge.get(node[0], 0.))
        chained = row["bridge"] == "ContinuousAttack"
        if row.get("skillId") and (chained or row.get("interruptBehavior") == "CastSkill" and row.get("allowAttack")):
            links[node].append((not chained, at, row["skillId"], row.get("skillIndex", 0)))
    hits = {}
    for line in _lines(objects / "ConfigTDamageElementParams.jsonl.gz"):
        row = json.loads(line)
        hits[row.get("elementConfigId")] = tuple(row.get(k, 0) / 10000 for k in ("recoverSP", "petRecoverSP", "weakBreakDamageRate"))
    return Sources(characters, skills, tracks, {k: sorted(v, key=lambda r: r[0]) for k, v in opens.items()},
                   {k: min(v)[1:] for k, v in links.items()}, hits, charge,
                   {e["id"]: {int(k): v / 10000 for k, v in e.get("restraint_permyriad", {}).items() if v} for e in main.get("elements", ())})
