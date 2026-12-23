"""现状、目标、库存的数据结构，以及从用户手填的内容（或 AI 给的 JSON）建出来。

填错了不猜：把每一处不对的地方都列出来，一次说完。格式见 docs/spec/growth.md。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date

from .data import KINDS, Unknown

WORDS = {word: kind for kind, (_, word) in KINDS.items()}      # 种类写中文也认
DAY_S = 86400


class BadInput(ValueError):
    """problems：每条一句话，说清哪里不对、该填什么。"""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("\n".join(self.problems))


@dataclass(frozen=True)
class Hero:
    level: int = 1
    exp: int = 0                        # 这一级已经攒了多少经验
    rank: int = 1                       # 星赐到第几阶
    filled: frozenset = frozenset()     # 这一阶的 5 个位置里已经赋予的，从 0 数起
    skills: tuple = ()                  # 只在目标里用：((第几个技能, 等级), ...)。技能等级由星赐决定


@dataclass(frozen=True)
class Soul:
    level: int = 1
    exp: int = 0
    rank: int = 1                       # 突破到第几阶


@dataclass(frozen=True)
class Gear:
    level: int = 0
    star: int = 0


@dataclass(frozen=True)
class Kibo:
    form: str = ""                      # 奇波编号；进化就是换编号
    level: int = 1
    exp: int = 0
    source: int = 0                     # 源脉点亮了几个节点
    potential: dict = field(default_factory=dict)   # 属性名 -> 潜能等级
    factors: tuple = ()


@dataclass(frozen=True)
class Goal:
    kind: str
    key: str
    name: str
    now: object
    want: object


@dataclass(frozen=True)
class Options:
    per_day: int = 0                    # 每天能用多少体力
    fuel: int = 0                       # 手里现有的体力
    weekday: int = 1                    # 从星期几开始，1 是周一；没填日期就当刚刷新
    skip: frozenset = frozenset()       # 打不过、不想打的副本
    max_recommend: int | None = None    # 只排推荐等级不超过这么多的副本
    farm_free: bool = False             # 不花体力就能收集的材料，也用副本刷
    weekly: dict = field(default_factory=dict)      # 每周限次的票，这周打算用几张


@dataclass(frozen=True)
class Request:
    goals: tuple
    stock: dict
    level: int | None                   # 账号等级；不知道就当副本都开了
    story: int | None                   # 主线委托打到第几关
    options: Options


FIELDS = {"level": "等级", "exp": "经验", "star": "星级", "rank": "突破"}


class _Reader:
    def __init__(self, data):
        self.data, self.problems = data, []

    def bad(self, text):
        self.problems.append(text)

    def number(self, where, value, low, high, default):
        """认整数和写成文字的整数；不对就记一条，返回 default 让后面接着查。"""
        try:
            if isinstance(value, bool) or isinstance(value, float) and value != int(value):
                raise ValueError
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            self.bad(f"{where}：要填整数，填的是「{value}」")
            return default
        if low <= number <= high:
            return number
        self.bad(f"{where}：{number} 不对，" + ("不能是负数" if number < 0 and high > 10 ** 8 else f"要在 {low} 到 {high} 之间"))
        return default

    def table(self, where, raw, allowed):
        """raw 应该是一组「名字: 值」，名字只能在 allowed 里。"""
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            self.bad(f"{where}：要按「名字: 值」填")
            return {}
        for key in raw:
            if key not in allowed:
                self.bad(f"{where}：不认识「{key}」，能填的有：{'、'.join(allowed)}")
        return {key: value for key, value in raw.items() if key in allowed}

    def pick(self, where, look, value):
        try:
            return look(value)
        except Unknown as error:
            self.bad(f"{where}：{error}")

    # ---- 四种目标 ----

    def hero(self, who, key, raw, base, goal):
        ranks = self.data.row("hero", key)["ranks"]
        gift = self.data.term("rank")
        if isinstance(raw, dict) and {"突破", "breakthrough"} & set(raw):
            self.bad(f"{who}：角色没有突破，等级上限只看{self.data.term('player')}；{gift}请填 rank")
            raw = {k: v for k, v in raw.items() if k not in ("突破", "breakthrough")}
        raw = self.table(who, raw, ("level", "rank", "filled", "skills" if goal else "exp"))
        exp = self.data.part("levels")["hero"]["exp"]
        state = replace(base, skills=())
        if "level" in raw:
            state = replace(state, level=self.number(f"{who}的等级", raw["level"], 1, len(exp), state.level), exp=0)
        if "exp" in raw:
            state = replace(state, exp=self.number(f"{who}的经验", raw["exp"], 0, max(0, exp[state.level - 1] - 1), 0))
        if "rank" in raw:
            rank = self.number(f"{who}的{gift}", raw["rank"], 1, len(ranks), state.rank)
            state = replace(state, rank=rank, filled=state.filled if rank == base.rank else frozenset())
        if "filled" in raw:
            state = replace(state, filled=self.filled(who, raw["filled"], len(ranks[state.rank - 1]["runes"])))
        if "skills" in raw:
            state = replace(state, skills=self.skills(who, ranks, raw["skills"]))
        need = ranks[state.rank - 1]["level"]
        if not goal and state.level < need:
            self.bad(f"{who}：{gift} {state.rank} 至少要 {need} 级，现在填的是 {state.level} 级")
        return state

    def filled(self, who, raw, size):
        if isinstance(raw, (list, tuple, set, frozenset)):
            return frozenset(self.number(f"{who}已赋予的位置", slot, 1, size, 1) - 1 for slot in raw)
        return frozenset(range(self.number(f"{who}已赋予的个数", raw, 0, size, 0)))

    def skills(self, who, ranks, raw):
        names = self.data.part("skills")
        raw = raw if isinstance(raw, dict) else self.table(f"{who}的技能", raw, names)
        found = {}
        for name, level in raw.items():
            if name not in names:
                self.bad(f"{who}：没有叫「{name}」的技能，能填的有：{'、'.join(names)}")
                continue
            index = names.index(name)
            top = 1 + sum(plus for rank in ranks for rune in rank["runes"] for skill, plus in rune["skill"] if skill == index)
            found[index] = self.number(f"{who}的{name}等级", level, 1, top, 1)
        return tuple(sorted(found.items()))

    def soul(self, who, key, raw, base, goal):
        row = self.data.row("soul", key)
        raw = self.table(who, raw, ("level", "rank") if goal else ("level", "exp", "rank"))
        caps = [rank["cap"] for rank in row["ranks"]]
        exp = self.data.part("levels")[row["table"]]["exp"]
        level = self.number(f"{who}的等级", raw["level"], 1, caps[-1], base.level) if "level" in raw else base.level
        rank = next(i for i, cap in enumerate(caps, 1) if cap >= level)
        rank = max(rank, base.rank) if goal else rank
        if "rank" in raw:
            asked = self.number(f"{who}的突破", raw["rank"], 1, len(caps), rank)
            if level > caps[asked - 1]:
                self.bad(f"{who}：突破 {asked} 最高 {caps[asked - 1]} 级，现在填的是 {level} 级")
            elif not goal and asked > 1 and level < caps[asked - 2]:
                self.bad(f"{who}：突破 {asked} 至少要 {caps[asked - 2]} 级，现在填的是 {level} 级")
            else:
                rank = asked
        done = base.exp if level == base.level else 0
        if "exp" in raw:
            done = self.number(f"{who}的经验", raw["exp"], 0, max(0, exp[level - 1] - 1), 0)
        return Soul(level, done, rank)

    def gear(self, who, key, raw, base, goal):
        row = self.data.row("gear", key)
        raw = self.table(who, raw, ("level", "star"))
        return Gear(*(self.number(f"{who}的{FIELDS[name]}", raw[name], 0, len(row[part]), getattr(base, name)) if name in raw
                      else getattr(base, name) for name, part in (("level", "levels"), ("star", "stars"))))

    def kibo(self, who, key, raw, base, goal):
        raw = self.table(who, raw, ("level", "source", "potential", "factors", "form" if goal else "exp"))
        exp = self.data.part("levels")["kibo"]["exp"]
        state = replace(base, form=base.form or key)
        if "level" in raw:
            state = replace(state, level=self.number(f"{who}的等级", raw["level"], 1, len(exp), state.level), exp=0)
        if "exp" in raw:
            state = replace(state, exp=self.number(f"{who}的经验", raw["exp"], 0, max(0, exp[state.level - 1] - 1), 0))
        if "form" in raw:
            state = replace(state, form=self.form(who, state.form, raw["form"]))
        if "source" in raw:
            state = replace(state, source=self.source(who, key, raw["source"]))
        if "potential" in raw:
            rule = self.data.part("potential")
            levels = self.table(f"{who}的{self.data.term('potential')}", raw["potential"], tuple(rule["fruit"]))
            state = replace(state, potential={**state.potential, **{
                name: self.number(f"{who}的{name}{self.data.term('potential')}", level, 1, rule["max"], 1) for name, level in levels.items()}})
        if "factors" in raw:
            state = replace(state, factors=self.factors(who, raw["factors"]))
        return state

    def form(self, who, now, value):
        want = self.pick(who, lambda v: self.data.find("kibo", v), value)
        step = now
        while want and step and step != want:
            following = self.data.row("kibo", step)["next"]
            step = following and following["to"]
        if want and not step:
            self.bad(f"{who}：{self.data.row('kibo', now)['name']} 进化不到「{self.data.row('kibo', want)['name']}」")
        return step or now

    def source(self, who, key, value):
        """填点亮的节点数，或者「阶-节点」。"""
        nodes = self.data.part("source_lines").get(self.data.row("kibo", key)["line"], [])
        if isinstance(value, str) and "-" in value:
            names = [f"{node['stage']}-{node['node']}" for node in nodes]
            if value.replace(" ", "") in names:
                return names.index(value.replace(" ", "")) + 1
            self.bad(f"{who}的{self.data.term('source')}：没有「{value}」这个节点")
            return 0
        return self.number(f"{who}的{self.data.term('source')}", value, 0, len(nodes), 0)

    def factors(self, who, raw):
        rows, found = self.data.part("factors"), []
        if not isinstance(raw, (list, tuple)):
            self.bad(f"{who}的因子：要填一串名字")
            return ()
        for name in raw:
            key = self.pick(f"{who}的因子", lambda v: self.data._pick(rows, v, "因子"), name)
            if key and key not in found:
                found.append(key)
        slots = self.data.part("factor_slots") or 8
        if len(found) > slots:
            self.bad(f"{who}的因子：最多 {slots} 个，填了 {len(found)} 个")
        return tuple(found)

    def story(self, value):
        """主线委托打到哪：填第几关，或者「2-3」这种编号。"""
        labels = {row["label"]: int(row["id"].split(":")[1]) for row in self.data.part("stages") if row.get("label")}
        if isinstance(value, str) and "-" in value:
            if value.strip() not in labels:
                self.bad(f"主线委托打到哪：没有「{value}」这一关")
            return labels.get(value.strip(), 0)
        return self.number("主线委托打到第几关", value, 0, max(labels.values(), default=999), 0)

    # ---- 整份 ----

    def goal(self, number, raw):
        where = f"第 {number} 个目标"
        if not isinstance(raw, dict):
            return self.bad(f"{where}：要按「名字: 值」填")
        kind = WORDS.get(raw.get("kind"), raw.get("kind"))
        if kind not in KINDS:
            return self.bad(f"{where}：种类「{raw.get('kind')}」不对，能填的有：{'、'.join(WORDS)}")
        key = self.pick(where, lambda v: self.data.find(kind, v), raw.get("name", ""))
        if key is None:
            return None
        name = self.data.row(kind, key)["name"]
        self.table(name, {k: v for k, v in raw.items() if k not in ("kind", "name")}, ("now", "goal"))
        if not raw.get("goal"):
            return self.bad(f"{name}：没写目标")
        read = getattr(self, kind)
        now = read(f"{name} 现在", key, raw.get("now"), {"hero": Hero, "soul": Soul, "gear": Gear, "kibo": Kibo}[kind](), False)
        return Goal(kind, key, name, now, read(f"{name} 目标", key, raw["goal"], now, True))

    def stock(self, raw):
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            self.bad("库存：要按「材料: 数量」填")
            return {}
        found = {}
        for name, count in raw.items():
            key = self.pick("库存", self.data.item, name)
            if key:
                found[key] = found.get(key, 0) + self.number(f"库存「{name}」", count, 0, 10 ** 10, 0)
        return found

    def options(self, raw):
        raw = self.table("选项", raw, ("per_day", "fuel", "start", "skip", "max_recommend", "farm_free", "weekly"))
        rule = self.data.part("stamina")
        made = {"per_day": DAY_S // rule.get("seconds", 360)}
        for name, word, low, high in (("per_day", "每天可用的体力", 1, 5000), ("fuel", "现有的体力", 0, 100000),
                                      ("max_recommend", "推荐等级上限", 1, 1000)):
            if raw.get(name) is not None:
                made[name] = self.number(word, raw[name], low, high, low)
        if raw.get("start"):
            try:
                made["weekday"] = date.fromisoformat(str(raw["start"])).isoweekday()
            except ValueError:
                self.bad(f"开始日期：要写成 2026-01-31 这样，填的是「{raw['start']}」")
        made["farm_free"] = raw.get("farm_free") is True
        stages = {str(row["id"]): row for row in self.data.part("stages")}
        skip = raw.get("skip") or ()
        made["skip"] = frozenset(filter(None, (self.pick("不打的副本", lambda v: self.data._pick(stages, v, "副本"), name)
                                               for name in ([skip] if isinstance(skip, str) else skip))))
        made["weekly"] = self.weekly(raw.get("weekly"))
        return Options(**made)

    def weekly(self, raw):
        found = {}
        for name, count in (raw.items() if isinstance(raw, dict) else ()):
            key = self.pick("每周次数", self.data.item, name)
            rule = self.data.part("tickets").get(key)
            if key and not rule:
                self.bad(f"每周次数：「{self.data.name(key)}」不是每周限次的票")
            elif key:
                most = rule.get("most", rule["per_week"])
                if self.number(f"每周次数「{name}」", count, 0, 10 ** 10, 0) > most:
                    self.bad(f"每周次数：「{name}」一周最多 {most}")
                else:
                    found[key] = int(count)
        return found


def read_request(raw, data):
    """把手填的内容建成 Request；有不对的地方就抛 BadInput，里面是全部问题。"""
    if not isinstance(raw, dict):
        raise BadInput(["整份内容要按「名字: 值」填，至少要有 goals"])
    reader = _Reader(data)
    raw = reader.table("整份内容", raw, ("goals", "stock", "player", "options"))
    rows = raw.get("goals")
    if not isinstance(rows, (list, tuple)) or not rows:
        reader.bad("一个目标都没填")
        rows = ()
    goals = [goal for number, row in enumerate(rows, 1) if (goal := reader.goal(number, row))]
    heroes = [goal.name for goal in goals if goal.kind == "hero"]       # 装备、奇波、灵子可以有好几个一样的
    for name in dict.fromkeys(heroes):
        if heroes.count(name) > 1:
            reader.bad(f"{name} 填了两次，请合成一条")
    stock = reader.stock(raw.get("stock"))
    player = reader.table("账号", raw.get("player"), ("level", "story"))
    level = player.get("level")
    level = None if level is None else reader.number(data.term("player"), level, 1, len(data.part("stamina").get("cap") or [0] * 999), 1)
    story = player.get("story")
    story = None if story is None else reader.story(story)
    options = reader.options(raw.get("options"))
    if reader.problems:
        raise BadInput(reader.problems)
    return Request(tuple(goals), stock, level, story, options)
