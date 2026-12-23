"""配队用的战斗资料：读本机数据包，把技能描述里的印记、入场留场、增益抽成能算的记录。

只读文件，不产生任何键鼠输入。打分（team.py）只认这里的 BattleData，自己不碰文件：以后改从资料库取数，
只要拼出同样的原始字典交给 BattleData，打分一行不用改。字典里有哪些键、抽取规则见 docs/spec/team.md。
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "user_data" / "game_data"
FILE = "battle.json"        # 由 tools/build_battle_data.py 生成，只留本机
SCHEMA = 1
ELEMENTS = "火风地木冰水雷光暗"
RANKS = ("小怪", "精英", "首领")

# 一轮里想放就能放的招；"" 是没有段名的被动。招架、极限反击、闪击、跃击、合击要看时机，算进来会把印记和伤害都夸大。
ROUND = {"普攻", "重击", "星鸣技", "星决技", "星携技", ""}
_MARK = rf"(?:至多)?(\d+)[枚个]([{ELEMENTS}])印记"
_PAIR = _MARK + rf"(?:(与|和|或){_MARK})?"
_GAIN = re.compile("(?:获得|添加)" + _PAIR)
_SPEND = re.compile("消耗" + _PAIR)
_HOLD = re.compile(rf"拥有(\d+)枚(?:及以上)?([{ELEMENTS}])印记(?:或(\d+)枚(?:及以上)?([{ELEMENTS}])印记)?")
_COPY = re.compile(r"再次获得(\d+)枚[^，。]*上次获得的印记")
_DAMAGE = re.compile(rf"([\d.%/]+)%(?:攻击力|防御力|生命值上限)?的?(?:多段)?([{ELEMENTS}无])属性伤害")
_BUFF = re.compile(rf"(?:([{ELEMENTS}])属性伤害(?:[和与]([{ELEMENTS}])属性伤害)?"
                   r"|(全属性伤害|超限强度|暴击率|暴击伤害|防御穿透|攻击力|重击伤害|普攻伤害"
                   r"|(?<![技击限])伤害))提高(\d+(?:\.\d+)?)%")       # 「星鸣技伤害」「超限伤害」只加一部分，不当成全都加
_SOFTEN = re.compile(r"敌方防御力(?:降低)?(\d+(?:\.\d+)?)%")
_WHO = re.compile("全队|友方全体|主控角色|敌方|自身|自己")
_STACK = re.compile(r"叠加(\d+)层")
_ELEMENT = re.compile(rf"[{ELEMENTS}](?=(?:[与和、][{ELEMENTS}])*属性)")      # 「暗与火属性」两个都要认


@dataclass(frozen=True)
class Marks:
    """一轮（每招各放一次）里叠出来、用掉、要留着的印记。"""
    gain: dict = field(default_factory=dict)    # {"风": 3}
    spend: tuple = ()                           # 一次消耗一项；((2, "地"), (2, "木")) 表示二选一
    hold: tuple = ()                            # 留着才有加成，写法同上，任一够数就行
    copy: int = 0                               # 「再次获得上次获得的印记」：上一次叠的是哪种就再来几枚


def plain(text):
    return re.sub(r"<[^>]+>", "", text or "")


def _round(texts):
    """技能描述 → 一轮里算数的 (段名, 文字)。被动升一档会整段再写一遍，同样的文字只算一次。"""
    for text in dict.fromkeys(plain(t) for t in texts):
        parts = re.split(r"【([^】]+)】", text)
        for name, body in zip([""] + parts[1::2], parts[0::2]):
            if name in ROUND and body.strip():
                yield name, body


def _options(match):
    """一处写法 → ([(枚数, 属性), …], 是不是二选一)。"""
    n, element, link, n2, element2 = match.groups()
    return [(int(n), element)] + ([(int(n2), element2)] if element2 else []), link == "或"


def marks(texts):
    gain, spend, hold, copy = Counter(), [], [], 0
    for name, body in _round(texts):
        here = Counter()
        for clause in re.split(r"[。；\n]", body):
            for m in _GAIN.finditer(clause):
                if "下次施放" in clause[:m.start()]:
                    continue        # 预告下一招会给的，那一招自己那段还会写一遍
                parts, either = _options(m)
                got = Counter({element: n for n, element in (parts[:1] if either else parts)})
                # 「可强化星鸣技，获得 2 枚」是换成 2 枚，不是在 1 枚上再加 2 枚
                here = here | got if name and f"强化{name}" in clause else here + got
            for m in _SPEND.finditer(clause):
                parts, either = _options(m)
                spend += [tuple(parts)] if either else [(p,) for p in parts]
            for m in _HOLD.finditer(clause):
                n, element, n2, element2 = m.groups()
                need = ((int(n), element),) + (((int(n2), element2),) if element2 else ())
                if need not in hold:
                    hold.append(need)
            copy += sum(int(m.group(1)) for m in _COPY.finditer(clause))
        gain += here
    return Marks(dict(gain), tuple(spend), tuple(hold), copy)


def swap(texts):
    """星携技是切上来时放（入场）还是切走时放（留场）；没写就是空。"""
    for name, body in _round(texts):
        if name == "星携技":
            return "入场" if "入场时触发" in body else "留场" if "离场时触发" in body else ""
    return ""


def damage_share(texts, fallback="无"):
    """一轮里各属性伤害占多少（按描述写的倍率相加，不管打几下）。一句都没写就按主属性。"""
    total = Counter()
    for _, body in _round(texts):
        for numbers, element in _DAMAGE.findall(body):
            total[element] += sum(float(n) for n in re.findall(r"\d+(?:\.\d+)?", numbers))
    whole = sum(total.values())
    return {element: n / whole for element, n in total.items()} if whole else {fallback: 1.}


def buffs(texts):
    """给全队、主控角色的加成和给敌人的减益：{"风": 20, "攻击力": 8}，名义百分比，叠层按叠满算。"""
    found = {}
    for name, body in _round(texts):
        for sentence in re.split(r"[。\n]", body):
            if "架势" in sentence:
                continue            # 只在破架势后有用的，归「破坏位」那一条，不在这里重复算
            stack = _STACK.search(sentence)
            times = int(stack.group(1)) if stack else 1
            effect = re.search("「([^」]+)」", sentence)
            for m in _BUFF.finditer(sentence):
                before = sentence[:m.start()]
                who = (_WHO.findall(before) or [""])[-1]
                if who in ("", "自身", "自己") or who == "敌方" and not re.search("受到的?$", before):
                    continue
                for stat in filter(None, m.groups()[:3]):
                    # 同名效果好几招都能挂，不会叠着加；没名字的按「哪一招、多少」区分
                    key = (stat, effect.group(1) if effect else (name, m.group(4)))
                    found[key] = max(found.get(key, 0), float(m.group(4)) * times)
            for m in _SOFTEN.finditer(sentence):
                found["敌方防御", m.group(1)] = float(m.group(1)) * times
    total = Counter()
    for (stat, _), value in found.items():
        total[stat] += value
    return dict(total)


def kibo_gives(texts):
    """奇波给队伍什么：{("印记", "风"), ("增益", "光"), ("增益", "通用")}。只给自己加的不算。"""
    got = set()
    for clause in re.split(r"[，。；\n]", "\n".join(plain(t) for t in texts)):
        for m in _GAIN.finditer(clause):
            got |= {("印记", element) for _, element in _options(m)[0]}
        if not re.search("提高|降低", clause) or "治疗" in clause:
            continue
        if re.search("友方|搭档|全队|队伍|持有者|敌方.*(?:受到|防御|被破坏)", clause):
            got |= {("增益", element) for element in _ELEMENT.findall(clause)} or {("增益", "通用")}
    return frozenset(got)


def kind_of(category):
    """官方推荐的类别名 → 同一种写法：「水/光增益辅助」→ {("增益", "水"), ("增益", "光")}。"""
    kind = "印记" if "印记" in category else "增益"
    return frozenset({(kind, "通用")} if "通用" in category else {(kind, c) for c in category if c in ELEMENTS})


@dataclass(frozen=True)
class Character:
    id: int
    name: str
    element: str
    sub_element: str
    profession: str
    tags: tuple             # 官方标签：生存治疗、重击伤害……
    swap: str               # 从描述里抽的；table_swap 是原始表写的，只用来核对
    table_swap: str
    damage: dict
    marks: Marks
    buffs: dict
    kibo: tuple             # 官方推荐的奇波：((类别名, 编号), …)
    own_kibo: int | None    # 原始表里挂在这个角色名下的奇波


@dataclass(frozen=True)
class Kibo:
    id: int
    name: str
    elements: tuple
    role: str               # 输出、击破、辅助、恢复
    gives: frozenset
    catchable: bool         # 能自己弄到（抓、孵、进化）
    how: str = ""           # 官方写的去哪弄


@dataclass(frozen=True)
class Enemy:
    name: str
    rank: str               # 首领、精英、小怪
    elements: tuple         # 空的表示没有资料
    stance: bool            # 有没有架势槽
    count: int = 1


@dataclass(frozen=True)
class Stage:
    id: int | None
    name: str
    kind: str
    level: int | None
    enemies: tuple = ()
    advice: tuple = ()      # 官方写的推荐属性，只用来核对
    levels: tuple = ()      # 世界首领：((世界难度, 等级), …)，用 at() 选一档

    @property
    def title(self):
        return f"{self.kind}·{self.name}" + (f"（{self.level} 级）" if self.level else "")

    def at(self, difficulty=None, level=None):
        return replace(self, level=dict(self.levels).get(difficulty) if level is None else level)


class BattleData:
    """打分要的全部资料。raw 是 docs/spec/team.md 写的那个字典，从哪里读来的都行。"""

    def __init__(self, raw):
        if raw["schema"] != SCHEMA:
            raise ValueError(f"战斗资料的格式是 {raw['schema']}，这个版本要 {SCHEMA}")
        self.version = str(raw["version"])
        self._restraint, self._pressure, self._hp = raw["restraint"], raw["pressure"], raw["enemy_hp"]
        self._hero, self._spirit, self._rank = raw["hero_attack"], raw["spirit_attack"], raw["rank_attack"]
        self.characters = {p["id"]: self._person(p) for p in sorted(raw["characters"], key=lambda p: p["id"])}
        self.kibo = {k["id"]: Kibo(k["id"], k["name"], tuple(k["elements"]), k["role"], kibo_gives(k["skills"]),
                                   bool(k["catchable"]), k.get("how", "")) for k in sorted(raw["kibo"], key=lambda k: k["id"])}
        self._enemies = {e["id"]: Enemy(e["name"], e["rank"], tuple(e["elements"]), bool(e["stance"])) for e in raw["enemies"]}
        self.stages = {s["id"]: self._stage(s) for s in sorted(raw["stages"], key=lambda s: s["id"])}
        self.trial_teams = tuple(tuple(t) for t in raw.get("trial_teams", ()))   # 官方试炼队，只用来核对打分

    @staticmethod
    def _person(p):
        texts = p["skills"]
        return Character(p["id"], p["name"], p["element"], p.get("sub_element") or "", p["profession"], tuple(p.get("tags", ())),
                         swap(texts), p.get("swap", ""), damage_share(texts, p["element"]), marks(texts), buffs(texts),
                         tuple((kind, i) for kind, i in p.get("kibo", ())), p.get("own_kibo"))

    def _stage(self, s):
        return Stage(s["id"], s["name"], s["kind"], s["level"], tuple(replace(self._enemies[i], count=n) for i, n in s["enemies"]),
                     tuple(s.get("advice", ())), tuple((a, b) for a, b in s.get("levels", ())))

    def restraint(self, attack, defend):
        """这种属性的伤害打它变成几倍。它有两个属性就把两边的加减合在一起。"""
        row = self._restraint.get(attack, {})
        return 1 + sum(row.get(element, 0) for element in defend) / 10000

    def pressure(self, gap):
        """等级比敌人低 gap 级时，伤害剩几成。"""
        return 1. if gap <= 0 else self._pressure[min(int(gap), len(self._pressure)) - 1]

    def attack(self, level, rank=0, spirit=None):
        """角色等级、突破、灵子等级各给多少攻击，加在一起。"""
        extra = self._spirit[min(int(spirit), len(self._spirit)) - 1] if spirit else 0
        return self._hero[min(int(level), len(self._hero)) - 1] + self._rank * rank + extra

    def toughness(self, rank, level=None):
        """血量是同级小怪的几倍，当作这个敌人的分量。没写等级按 50 级的比例。"""
        at = min(max(int(level or 50), 1), len(self._hp["小怪"])) - 1
        return self._hp[rank][at] / self._hp["小怪"][at]

    @staticmethod
    def _find(rows, key):
        """编号或名字都认；同名的给编号小的（按编号排好序了）。"""
        return rows.get(key) or next((r for r in rows.values() if r.name == key), None)

    def character(self, key):
        return self._find(self.characters, key)

    def find_kibo(self, key):
        return self._find(self.kibo, key)

    def find_stages(self, word, level=None):
        """先找名字一模一样的；没有再找名字或敌人里带这几个字的。"""
        rows = [s for s in self.stages.values() if level is None or s.level == level]
        return ([s for s in rows if s.name == word]
                or [s for s in rows if word in s.name or any(word in e.name for e in s.enemies)])

    def custom_stage(self, enemies, level=None, name="自己写的一场"):
        """野外的一群怪没有关卡编号：[(名字, 数量), …]。同名的取最弱的那种，不认识的留着名字、属性空着。"""
        rows = []
        for who, count in enemies:
            same = sorted((e for e in self._enemies.values() if e.name == who), key=lambda e: RANKS.index(e.rank))
            rows.append(replace(same[0] if same else Enemy(who, "小怪", (), False), count=count))
        return Stage(None, name, "自定", level, tuple(rows))


def load(root=None):
    """本机最新一版能用的资料；没有、坏了都返回 None。调用方拿到后自己留着，别每次重读。"""
    root = ROOT if root is None else Path(root)
    try:
        folders = [p for p in root.iterdir() if p.name.isdigit()]
    except OSError:
        return None
    for folder in sorted(folders, key=lambda p: -int(p.name)):
        try:
            return BattleData(json.loads((folder / FILE).read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue        # 截断、格式对不上的当作没有，看上一版
    return None
