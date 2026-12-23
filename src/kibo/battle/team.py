"""自动配队：给手上的角色和要打的关卡，算出前三名队伍，每一项都说得出理由。

六项分用同一种单位：1 分约等于全队伤害多 1%，直接相加就是总分。纯计算，只认 data.BattleData 和 roster.Roster，
不读文件、不产生键鼠输入。怎么算、为什么、哪些是估的，见 docs/spec/team.md。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from itertools import combinations, product
from math import ceil, log
from typing import Callable

from src.kibo.battle.data import kind_of

PARTS = ("克制", "职业", "印记", "切人", "练度", "奇波")
MAIN, BREAKER = ("爆发", "猛攻"), "破坏"        # 其余两种（增幅、赋予）是辅助
OUTPUT = (*MAIN, BREAKER)
SIZE = 3
CLOSE = 3       # 差不到这么多分就当差不多：权重是估的，分不出这么细

# 调分只改这里。「表」= 原始表里有这个数；「估」= 照技能倍率、官方试炼队推的，还没有实战印证。
WEIGHTS = {
    # 谁的输出占多大分量。估：照描述的倍率，主力把一轮打满约 2360%，破坏位只放三个大招约 1410%，辅助约 700%
    "主力占比": 3.4, "副输出占比": 2, "辅助占比": 1,
    "没有输出": -42,        # 估：三个辅助的倍率合计约 2470%，正常一队约 3750%
    "破坏位当主力": -8,     # 估：倍率不低，但长处在打架势；官方试炼队从不让它单独当主力
    "多一个主力": -12,      # 估：抢站场时间。官方试炼队没有一支带两个主力
    "破坏位打首领": 10,     # 表：架势破了约 11 秒，这期间受 150% 伤害、不还手。估：有破坏位能多破几次
    "破坏位打精英": 4,      # 估：精英血少，破一次就差不多倒了
    "加成折算": .25,        # 估：名义加成约七成时间有效，又和装备上的同类加成相加而不是相乘
    "加成封顶": 15,         # 估：一个辅助最多记这么多，免得叠层加成算过头
    "用上一枚印记": 1,      # 表：每消耗 1 枚多打一次 40% 攻击力（参数是按位置对上的），是正常一队一轮的 1%
    "缺一枚印记": -1.5,     # 估：靠印记的角色倍率合计比不靠印记的低，缺了还丢掉附带效果
    "留住印记": 4, "留不住印记": -4,       # 估：「拥有 2 枚以上时」加伤两成到一倍，只作用在部分招式上
    "切人联动": 5,          # 估：离场和入场两招一次切人放完，一轮省一两秒
    "技能每级": .1,         # 表：倍率每级加 1 级时的一成，12 级是 1 级的 2.1 倍
    "装备每级": .03,        # 估：金色装备三件攻击、武器带属性伤害，主词条从 0 级强到 15 级约多 45%
    "官方点名的奇波": 4, "同类的奇波": 3,      # 估：一只奇波约给 1 枚印记加一份加成
    "专属奇波": 1,          # 估：没查到战斗加成，官方推荐名单里也一只都没有它
}
# 名义百分比折成伤害的几成（估）。元素伤害另按主力打这种属性的比例算。
BUFF_VALUE = {"伤害": 1, "全属性伤害": 1, "攻击力": 1, "防御穿透": .5, "敌方防御": .5, "暴击率": .5, "暴击伤害": .3}
SUITED, UNSUITED = .5, .1       # 超限强度、重击伤害、普攻伤害：主力正好靠这个打，和不靠这个打


def _points(times):
    """伤害变成几倍 → 分。取对数，本来要相乘的倍数就能直接相加。"""
    return 100 * log(max(times, .001))


def _dealt(data, damage, elements):
    """照这样的属性占比打这种属性的敌人，伤害是几倍。"""
    return sum(share * data.restraint(element, elements) for element, share in damage.items())


def _weight(data, stage, enemy):
    """敌人在这一关的分量：血量乘数量。"""
    return data.toughness(enemy.rank, stage.level) * enemy.count


def matchup(data, stage, damage):
    """照这样的属性占比打这一关，伤害平均变成几倍。"""
    weights = [(_weight(data, stage, e), e) for e in stage.enemies] if stage else []
    whole = sum(w for w, _ in weights)
    return sum(w * _dealt(data, damage, e.elements) for w, e in weights) / whole if whole else 1.


@dataclass(frozen=True)
class Part:
    points: float
    why: Callable[[], str] = field(repr=False, compare=False)   # 两千种组合只有前三名要说理由，用到才拼

    @property
    def reason(self):
        return self.why()


@dataclass(frozen=True)
class Team:
    members: tuple          # 角色编号，从小到大
    names: tuple
    lead: str               # 主力
    order: tuple            # 出场顺序：先叠印记的，主力最后
    kibo: dict              # {角色名: 奇波名}
    parts: dict             # {项目: Part}
    total: float
    reason: str
    lacks: tuple            # 缺什么：只说位置、印记和自己能弄到的奇波，不提名单以外的角色
    unsure: tuple           # 哪些是没填、按估的算的

    def to_dict(self):
        return {"names": list(self.names), "lead": self.lead, "order": list(self.order), "kibo": self.kibo, "total": round(self.total, 1),
                "reason": self.reason, "parts": [{"name": n, "points": round(float(p.points), 1), "reason": p.reason} for n, p in self.parts.items()],
                "lacks": list(self.lacks), "unsure": list(self.unsure)}


@dataclass(frozen=True)
class Recommendation:
    stage: str
    teams: tuple = ()
    missing: tuple = ()     # 为什么给不出、给不满，或者哪一项没算

    @property
    def note(self):
        near = sum(self.teams[0].total - t.total < CLOSE for t in self.teams)
        return f"前 {near} 队差不到 {CLOSE} 分，打起来差不多，挑顺手的就行" if near > 1 else ""

    def pick(self, rank):
        """用户接的 AI 只能从这里挑，挑不出第四队。"""
        if type(rank) is not int or not 1 <= rank <= len(self.teams):
            raise ValueError(f"只能从第 1 到第 {len(self.teams)} 队里选" if self.teams else "没有可选的队伍")
        return self.teams[rank - 1]

    def to_dict(self):
        return {"stage": self.stage, "teams": [{"rank": k, **t.to_dict()} for k, t in enumerate(self.teams, 1)],
                "note": self.note, "missing": list(self.missing)}


class Scorer:
    """一份名单打一关。六项分各有一个方法，参数都是（队员编号，主力编号），可以单独看。"""

    def __init__(self, roster, stage, data):
        self.roster, self.stage, self.data = roster, stage, data
        self.owned = {c.id: c for c in roster.characters if c.id in data.characters}
        self.people = {i: data.characters[i] for i in self.owned}
        self._match = {i: matchup(data, stage, p.damage) for i, p in self.people.items()}
        self._power = {i: self._trained(c) for i, c in self.owned.items()}
        self._bonus = {(i, lead): self._helps(i, lead) for i in self.people for lead in self.people if i != lead}
        self._carry = {i: self._options(i) for i in self.people}
        bars = {e.rank for e in stage.enemies if e.stance} if stage else set()
        self._stance = next((rank for rank in ("首领", "精英") if rank in bars), "")

    # ---- 六项分 ----

    def restraint(self, ids, lead):
        times = self._average(ids, lead, self._match)

        def why():
            if not (self.stage and self.stage.enemies):
                return "没有这一关的敌人资料，克制没算"
            damage = self.people[lead].damage
            beats, resists = self._foes(lead)
            said = [f"克制{beats}"] * bool(beats) + [f"被{resists}克制"] * bool(resists)
            change = f"，全队伤害约{'多' if times > 1 else '少'} {abs(times - 1):.0%}" if abs(times - 1) >= .005 else ""
            return f"{self._name(lead)}主要打{max(damage, key=damage.get)}属性伤害，{'，'.join(said) or '对这一关不克也不被克'}{change}"
        return Part(_points(times), why)

    def profession(self, ids, lead):
        job = {i: self.people[i].profession for i in ids}
        breakers = [i for i in ids if job[i] == BREAKER]
        points = 0. if job[lead] in MAIN else WEIGHTS["破坏位当主力"] if lead in breakers else WEIGHTS["没有输出"]
        # 主力之外可以再带一个破坏位；再多一个输出就抢站场时间了
        spare = {i for i in ids if i != lead and (job[i] in MAIN or lead in breakers and i in breakers)}
        spare |= set([i for i in breakers if i != lead][1:])
        points += WEIGHTS["多一个主力"] * len(spare)
        if breakers and self._stance:
            points += WEIGHTS["破坏位打" + self._stance]
        points += sum(self._bonus[i, lead][0] for i in ids if i != lead)

        def why():
            helpers = [i for i in ids if job[i] not in OUTPUT]
            if len(helpers) == len(ids):
                return f"{self._names(ids)}都是辅助，没有输出"
            said = f"{self._name(lead)}（{job[lead]}）当主力" + (f"，{self._names(helpers)}辅助" if helpers else "，没有辅助")
            if spare:
                said += f"，{self._names(spare)}也要站场输出，会抢时间"
            if breakers and self._stance:
                said += f"，{self._names(breakers)}能打掉{self._stance}的架势槽"
            useful, idle = self._useful(ids, lead)
            said += f"；{self._names(useful)}的加成主力用得上" if useful else ""
            return said + (f"；{self._names(idle)}的加成大半对不上主力" if idle else "")
        return Part(points, why)

    def marks(self, ids, lead):
        used, need, short, supply, kept, dropped = self._ledger(ids)

        def why():
            if not need and not kept and not dropped:
                return "叠得出印记，但这队没人用" if supply else "这队不靠印记"
            said = []
            if need:
                said.append(f"一轮要用 {need} 枚印记，" + (f"只叠得出 {used} 枚，缺 {self._lacking(short)}" if short else "队里叠得够"))
            for i, wants in kept + dropped:
                either = "或".join(element for _, element in wants)
                said.append(f"{self._name(i)}要留着 {wants[0][0]} 枚{either}印记，{'叠得出来' if (i, wants) in kept else '叠不出来'}")
            return "；".join(said)
        return Part(WEIGHTS["用上一枚印记"] * used + WEIGHTS["缺一枚印记"] * sum(short.values())
                    + WEIGHTS["留住印记"] * len(kept) + WEIGHTS["留不住印记"] * len(dropped), why)

    def swap(self, ids, lead):
        leaving, coming = ([i for i in ids if self.people[i].swap == kind] for kind in ("留场", "入场"))

        def why():
            if leaving and coming:
                return f"从{self._names(leaving)}切到{self._names(coming)}时，离场和入场两招一起放"
            return f"都是{'留场' if leaving else '入场'}型，切一次人只出一招" if leaving or coming else "技能说明里没写入场还是离场，没算"
        return Part(WEIGHTS["切人联动"] if leaving and coming else 0., why)

    def training(self, ids, lead):
        times = self._average(ids, lead, self._power)

        def why():
            if all(self.owned[i].level is None for i in ids) and self.roster.typical("level") is None:
                return "都没填等级，练度没算"
            said = "、".join(f"{self._name(i)} {self._level(i)} 级" + ("（没填，按中间值估）" if self.owned[i].level is None else "") for i in ids)
            if not (self.stage and self.stage.level):
                return f"{said}；没有这一关的等级，只比名单里的高低"
            return f"{said}，关卡 {self.stage.level} 级，{self._too_low(ids, lead) or '等级够'}"
        return Part(_points(times), why)

    def kibo(self, ids, lead):
        if self.roster.kibo is None:
            return Part(0., lambda: "没填奇波，这一项没算")
        value, carried = self._assign(ids)

        def why():
            return "、".join(f"{self._name(i)}带{self.data.kibo[k].name}（{word}）" for i, (_, _, k, word) in carried.items()) or "手上没有适合他们的奇波"
        return Part(value, why)

    # ---- 组队 ----

    def team(self, ids):
        return self._dress(*self._best(tuple(sorted(ids))))

    def everyone(self):
        """能上场的编号。主角男女两版名字一样、是同一个人，只留练得高的那个。"""
        chosen = {}
        for i in sorted(self.people, key=lambda i: (-self._power[i], i)):
            chosen.setdefault(self._name(i), i)
        return sorted(chosen.values())

    def _best(self, ids):
        """换着人当主力各算一遍，留总分最高的；打平给编号小的。"""
        fixed = {"印记": self.marks(ids, None), "切人": self.swap(ids, None), "奇波": self.kibo(ids, None)}
        best = None
        for lead in [i for i in ids if self.people[i].profession in OUTPUT] or ids:
            found = fixed | {"克制": self.restraint(ids, lead), "职业": self.profession(ids, lead), "练度": self.training(ids, lead)}
            parts = {name: found[name] for name in PARTS}
            total = sum(p.points for p in parts.values())
            if best is None or total > best[0] + 1e-9:
                best = total, ids, lead, parts
        return best

    def _dress(self, total, ids, lead, parts):
        """排定名次以后，再把理由、缺什么、没填什么写出来。"""
        def turn(i):
            return i == lead, self.people[i].profession == BREAKER, -sum(self.people[i].marks.gain.values()), i
        carried = self._assign(ids)[1] if self.roster.kibo else {}
        return Team(ids, tuple(self._name(i) for i in ids), self._name(lead), tuple(self._name(i) for i in sorted(ids, key=turn)),
                    {self._name(i): self.data.kibo[k].name for i, (_, _, k, _) in carried.items()},
                    parts, total, self._headline(ids, lead, parts), self._lacks(ids, carried), self._unsure(ids))

    def _headline(self, ids, lead, parts):
        beats, resists = self._foes(lead)
        _, need, short, _, kept, dropped = self._ledger(ids)
        breakers = [i for i in ids if self.people[i].profession == BREAKER]
        useful = self._useful(ids, lead)[0]
        good = [f"克制{beats}"] * (bool(beats) and parts["克制"].points > 0) + ["印记叠得够"] * bool((need or kept) and not short and not dropped)
        good += [("自己" if breakers == [lead] else self._names(breakers)) + "能破架势"] * bool(breakers and self._stance)
        good += [f"{self._names(useful)}的加成用得上"] * bool(useful)
        bad = [low] if (low := self._too_low(ids, lead)) else []
        bad += [f"被{resists}克制"] * (parts["克制"].points < 0 and bool(resists)) + [f"缺 {self._lacking(short)}"] * (sum(short.values()) >= 3)
        return (f"{self._name(lead)}当主力：" + ("，".join(good[:3]) or "没有特别合适的搭配")
                + (f"。要注意：{'，'.join(bad)}" if bad else ""))

    def _lacks(self, ids, carried):
        said = []
        if self._stance and not any(self.people[i].profession == BREAKER for i in ids):
            said.append(f"没有破坏职业的角色，{self._stance}的架势槽掉得慢")
        if not any(tag.startswith("生存") for i in ids for tag in self.people[i].tags):
            said.append("没有能回血或给盾的人，血少了要自己躲")
        short = self._ledger(ids)[2]
        if short:
            said.append(f"印记不够用，还缺 {self._lacking(short)}")
        if self.roster.kibo is not None:
            have, wish = self._kibo_names(k.id for k in self.roster.kibo), {}
            for i in ids:
                if i in carried and carried[i][3] == "官方推荐":
                    continue
                known = (self.data.kibo[k] for _, k in self.people[i].kibo if k in self.data.kibo)
                pick = next((k for k in known if k.catchable and k.name not in have), None)
                if pick:
                    wish.setdefault(pick, []).append(i)
            said += [f"还没有官方推荐给{self._names(who)}带的奇波{k.name}" + (f"，{k.how}" if k.how else "") for k, who in wish.items()]
        return tuple(said)

    def _unsure(self, ids):
        typical = self.roster.typical
        blank = [i for i in ids if self.owned[i].level is None]
        said = [f"{self._names(blank)}没填等级，" + ("先当够打" if typical("level") is None else f"先按其他角色的中间值 {typical('level')} 级算")] if blank else []
        labels = {"skill": "技能等级", "spirit": "灵子等级", "gear": "装备强化"}
        nobody = [label for name, label in labels.items() if typical(name) is None]
        holes = {i: "、".join(label for name, label in labels.items() if label not in nobody and getattr(self.owned[i], name) is None) for i in ids}
        some = "，".join(f"{self._name(i)}没填{what}" for i, what in holes.items() if what)
        return tuple(said + [some + "，先按其他角色的中间值算"] * bool(some) + [f"没填{'、'.join(nobody)}，没算进来"] * bool(nobody))

    # ---- 说话用的小件 ----

    def _name(self, i):
        return self.people[i].name

    def _names(self, ids):
        return "、".join(self._name(i) for i in sorted(ids))

    @staticmethod
    def _lacking(short):
        return "、".join(f"{n} 枚{element}印记" for element, n in short.items())

    def _foes(self, lead):
        """主力克制哪些敌人、被哪些敌人克制，各说分量最重的两种。"""
        beats, resists = [], []
        for enemy in sorted(self.stage.enemies if self.stage else (), key=lambda e: -_weight(self.data, self.stage, e)):
            times = _dealt(self.data, self.people[lead].damage, enemy.elements)
            if abs(times - 1) > .02:
                (beats if times > 1 else resists).append(f"{enemy.name}（{''.join(enemy.elements)}）")
        return tuple("、".join(rows[:2]) + ("等" if len(rows) > 2 else "") for rows in (beats, resists))

    def _useful(self, ids, lead):
        """谁的加成主力吃得到，谁有加成但对不上。"""
        others = [i for i in ids if i != lead and self.people[i].buffs]
        return [i for i in others if self._bonus[i, lead][1]], [i for i in others if not self._bonus[i, lead][1]]

    def _too_low(self, ids, lead):
        """等级不够的话：主力差一级都说；其他人差十级以上容易倒，也说。"""
        if not (self.stage and self.stage.level):
            return ""
        gap = {i: self.stage.level - self._level(i) for i in ids}
        if gap[lead] > 0:
            return f"主力低 {gap[lead]} 级，伤害只剩 {self.data.pressure(gap[lead]):.0%}"
        worst = max(ids, key=lambda i: (gap[i], -i))
        return f"{self._name(worst)}低 {gap[worst]} 级，容易倒下" if gap[worst] >= 10 else ""

    # ---- 算分用的小件 ----

    def _average(self, ids, lead, value):
        """按输出分量加权平均：主力最重，其他输出其次，辅助最轻。"""
        share = {i: WEIGHTS["主力占比" if i == lead else "副输出占比" if self.people[i].profession in OUTPUT else "辅助占比"] for i in ids}
        return sum(share[i] * value[i] for i in ids) / sum(share.values())

    def _level(self, i):
        """他的等级；没填按其他角色的中间值，谁都没填就当刚好够打。"""
        return self.owned[i].level or self.roster.typical("level") or (self.stage.level if self.stage else None)

    def _trained(self, owned):
        """练度让他的伤害变成几倍。1 = 等级够打，其余和名单里的中间水平一样；全员超出关卡等级也只算够，不再加分。"""
        level = self._level(owned.id)
        if level is None:
            return 1.
        target, usual = (self.stage.level if self.stage else None) or 0, self.roster.typical("level") or level
        middle = {name: self.roster.typical(name) for name in ("spirit", "skill", "gear")}
        mine = {name: value if (value := getattr(owned, name)) is not None else middle[name] for name in middle}

        def attack(at, rank, spirit):
            lowest = min(max(ceil((at - 50) / 10), 0), 5)       # 到得了这一级，至少突破过这么多次
            return self.data.attack(at, lowest if rank is None else rank, spirit)
        times = self.data.pressure(target - level) * attack(level, owned.rank, mine["spirit"]) / attack(max(target, usual), None, middle["spirit"])
        for name, step, start in (("skill", WEIGHTS["技能每级"], 1), ("gear", WEIGHTS["装备每级"], 0)):
            if middle[name] is not None:
                times *= (1 + step * (mine[name] - start)) / (1 + step * (middle[name] - start))
        return times

    def _helps(self, i, lead):
        """这个人给的加成 → (主力吃得到多少分, 对不对口)。吃得到三分之一以上算对口。"""
        main, value, full = self.people[lead], 0., 0.
        for stat, amount in self.people[i].buffs.items():
            if len(stat) == 1:              # 某一种属性的伤害
                best, real = 1, main.damage.get(stat, 0)
            elif stat in BUFF_VALUE:
                best = real = BUFF_VALUE[stat]
            else:
                best, real = SUITED, SUITED if (main.marks.spend if stat == "超限强度" else stat in main.tags) else UNSUITED
            value, full = value + amount * real, full + amount * best
        return min(WEIGHTS["加成封顶"], value * WEIGHTS["加成折算"]), value * 3 >= full

    def _ledger(self, ids):
        """印记收支：(用上几枚, 一共要几枚, {哪种: 缺几枚}, 叠得出的, 留得住的, 留不住的)。每一枚只抵一次消耗。"""
        supply, copies, used, short = Counter(), sum(self.people[i].marks.copy for i in ids), 0, Counter()
        for i in ids:
            supply.update(self.people[i].marks.gain)
        left = Counter(supply)
        spend = [options for i in ids for options in self.people[i].marks.spend]
        for options in sorted(spend, key=len):              # 只认一种印记的先挑，二选一的后挑
            n, element = max(options, key=lambda o: min(o[0], left[o[1]]))
            take = min(n, left[element])
            copied = min(n - take, copies) if supply[element] else 0    # 复制的是上一次得到的，没人叠过就没得复制
            left[element] -= take
            copies -= copied
            used += take + copied
            if n > take + copied:
                short["或".join(e for _, e in options)] += n - take - copied
        kept, dropped = [], []
        for i in ids:
            for wants in self.people[i].marks.hold:
                enough = any(left[element] + (copies if supply[element] else 0) >= n for n, element in wants)
                (kept if enough else dropped).append((i, wants))
        return used, used + sum(short.values()), short, supply, kept, dropped

    def _kibo_names(self, ids):
        """按名字认奇波：原始表里同名的可能有两个编号，玩家看到的是同一种。"""
        return {self.data.kibo[k].name for k in ids if k in self.data.kibo}

    def _options(self, i):
        """这个人带哪几只奇波合适：[(分, 第几只, 奇波编号, 说法)]，最多留三只，够三个人错开。"""
        person, found = self.people[i], []
        official, kinds = self._kibo_names(k for _, k in person.kibo), frozenset().union(*(kind_of(name) for name, _ in person.kibo))
        for at, owned in enumerate(self.roster.kibo or ()):
            kibo = self.data.kibo.get(owned.id)
            if kibo is None:
                continue
            if kibo.name in official:
                points, word = WEIGHTS["官方点名的奇波"], "官方推荐"
            elif kibo.gives & kinds or kibo.role == "击破" and person.profession == BREAKER:
                points, word = WEIGHTS["同类的奇波"], "和官方推荐的是一类"
            elif kibo.name in self._kibo_names([person.own_kibo]):
                points, word = WEIGHTS["专属奇波"], "专属奇波"
            else:
                continue
            if owned.level and self.stage and self.stage.level:
                points *= self.data.pressure(self.stage.level - owned.level)
            found.append((points, at, kibo.id, word))
        return sorted(found, key=lambda o: (-o[0], o[2], o[1]))[:SIZE]

    def _assign(self, ids):
        """奇波怎么分总分最高，一只只能给一个人 → (分, {角色: 选中的那条})。"""
        first = {i: self._carry[i][0] for i in ids if self._carry[i]}
        if len({o[1] for o in first.values()}) == len(first):
            return sum(o[0] for o in first.values()), first
        best, chosen = 0., {}
        for combo in product(*((*self._carry[i], None) for i in ids)):
            taken = {i: o for i, o in zip(ids, combo) if o}
            value = sum(o[0] for o in taken.values())
            if len({o[1] for o in taken.values()}) == len(taken) and value > best + 1e-9:
                best, chosen = value, taken
        return best, chosen


def recommend(roster, stage, data, top=3):
    """前三名队伍。给不出、给不满都照实说，不凑数。stage 从 data.stages、find_stages 或 custom_stage 拿。"""
    title = stage.title if stage else "没选关卡"
    if data is None:
        return Recommendation(title, missing=("本机没有战斗资料",))
    missing = list(roster.problems)
    missing += [f"本机资料里没有{c.name or c.id}，先跳过" for c in roster.characters if c.id not in data.characters]
    if not (stage and stage.enemies):
        missing.append("没有这一关的资料，克制没算，只看队伍本身配不配")
    else:
        unknown = [e.name for e in stage.enemies if not e.elements]
        if unknown:
            missing.append(f"没有{'、'.join(unknown)}的资料，按不克也不被克算")
        if not stage.level:
            missing.append("没有这一关的等级" + ("，先选世界难度" if stage.levels else "") + "，没算等级差")
    scorer = Scorer(roster, stage, data)
    people = scorer.everyone()
    if not people:
        return Recommendation(title, missing=(*missing, "还没填你有哪些角色"))
    if len(people) < SIZE:
        missing.append(f"只有 {len(people)} 个角色，凑不满三个人")
    ranked = sorted((scorer._best(ids) for ids in combinations(people, min(SIZE, len(people)))), key=lambda b: (-round(b[0], 6), b[1]))
    return Recommendation(title, tuple(scorer._dress(*b) for b in ranked[:top]), tuple(missing))
