"""给定一种派法，估算各建筑的产出。算式和依据见 docs/spec/home.md。

数字都是估算：哪几步在游戏代码里看到了原样的算法，哪几步是推的，分开写在 GUESSES 里，用到哪条就带上哪条。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from math import floor, prod

from .model import score_of

GUESSES = {
    "gather": "采集：心得的加成和奇波的加成怎么合，是照加工建筑的算法推的，没和游戏核对。",
    "extra": "采集：心得和野外设施额外给的那几样东西，按不受奇波加速算（往少里算）。",
    "process": "加工：用时取整到秒、最少 1 秒，是游戏界面的算法；服务器是不是也这样没核对。",
    "forge": "锻造：资料里的用时按分钟算，没和游戏核对。",
    "hatch": "孵化：游戏代码里有两处用了不同的评分表，这里按孵化专用的那一列算。",
    "pasture": "牧场：拾取奇波的加成和心得加在一起算；最后怎么折成用时没看到代码。",
    "field": "耕作：浇水、天赋、心得几种加速怎么合是推的。",
    "talent": "天赋：现在的奇波还有没有家园天赋没核实，填了才算。",
}
SEEDS = {"播种": "播种不耗种子", "收获": "收获多得种子"}      # 这两个岗位的评分换来的是概率，不是用时
NOT_COUNTED = "没算进去的：吃饭和走路的时间、材料够不够、仓库满了会停、交易站的涨跌价。"


@dataclass(frozen=True)
class Used:
    """用到的一条加成，给人核对用。value 是比例，0.25 = 25%。"""
    source: str
    name: str
    effect: str
    value: float


@dataclass(frozen=True)
class Effect:
    score: int
    left: float           # 用时还剩原来的几成；1 = 没有加成
    double: dict          # 元素 → 翻倍概率；键 0 是不分元素的
    more: float           # 多做出一个的概率
    chance: float         # 种子类岗位的概率
    used: tuple

    def twice(self, out):
        """这样产物翻倍的概率。"""
        return self.double.get(0, 0) + (self.double.get(out.element, 0) if out.element else 0)


@dataclass(frozen=True)
class Line:
    building: object
    staff: tuple          # ((岗位, 奇波或 None), ...)
    speed: float          # 是没有任何加成时的几倍；0 = 停产
    text: str
    per_day: dict = field(default_factory=dict)     # 东西 → 每天几个
    value_per_day: float | None = None              # 按交易站基础售价；都没有售价是 None
    seconds: tuple | None = None                    # 做一件：(原来几秒, 现在几秒)
    chances: dict = field(default_factory=dict)
    used: tuple = ()


@dataclass(frozen=True)
class Report:
    title: str
    lines: tuple
    guesses: tuple        # 这份估算里靠推断的地方


def merge(values, how):
    """同一号加成有几个来源时合成一个数。how 是资料里写的编号。"""
    if how == 3:
        return sum(values)
    if how == 5:
        return prod(1 + v for v in values) - 1
    if how == 6:
        return 1 - prod(1 - v for v in values)
    if how == 7:
        return min(values, default=0)
    if how in (1, 2, 4, 9):     # 不可叠加、取最大、按优先级取一个：都只算最大的那个
        return max(values, default=0)
    raise ValueError(f"第 {how} 种加成合不成一个数")


def shown_percent(data, role, score):
    """游戏界面上这个评分会显示「效率+百分之几」，拿来和画面对照。"""
    cut = data.curves[role].table[score - 1] / 10000
    return floor((cut if role in SEEDS else 1 / (1 - cut) - 1) * 100 + 1e-9)


def applies(bonus, building, role):
    """这条加成管不管这个岗位。只管某种元素的，这座建筑要出那种元素的东西才算。"""
    if role not in bonus.roles:
        return False
    checks = [any(o.element == key for o in building.kind.output) if tag == "element" else building.kind.tags.get(tag) == key
              for tag, key in bonus.on]
    return not checks or (all(checks) if bonus.every else any(checks))


def effect(post, pet, home, hungry=False):
    """一只奇波（可以是 None）放在一个岗位上，加上家园已有的加成，效果是多少。"""
    data, building, role = home.data, post.building, post.role
    active = [b for b in home.bonuses + (pet.talents if pet else ()) if applies(b, building, role)]
    used = [Used(b.source, b.name, b.effect, b.value / 10000) for b in active if b.effect != "产物"]
    pools, double, more = defaultdict(list), defaultdict(list), []
    how = {b.buff: b.merge for b in active}
    for b in active:
        if b.effect == "用时":
            pools[b.buff].append(b.value / 10000)
        elif b.effect == "多得":
            more.append((b.value / 10000, b.merge))
        elif b.effect == "翻倍":
            for element in [key for tag, key in b.on if tag == "element"] or [0]:
                double[element].append((b.value / 10000, b.merge))

    score = score_of(post, pet) if pet else 0
    curve, cut = data.curves.get(role), 0.
    if score and curve:
        cut = curve.table[score - 1] / 10000
        if hungry and pet.satiety is not None and pet.satiety < data.tired_below:
            cut *= data.tired_keep
        labor = max((k for k in post.labors if k in pet.labors), key=pet.labors.get)
        used.append(Used("评分", f"{pet.name} {data.labors[labor]} {score} 分", "概率" if role in SEEDS else "用时", cut))
    chance = 0.
    if role in SEEDS:
        chance, cut = cut, 0.
    elif curve and curve.buff:         # 和心得同一号加成的，先加在一起
        pools[curve.buff].append(cut)
        how.setdefault(curve.buff, 3)
        cut = 0.
    left = (1 - cut) * prod(1 - merge(values, how[buff]) for buff, values in pools.items())

    def joined(rows):
        return merge([v for v, _ in rows], rows[0][1]) if rows else 0.
    return Effect(score, max(left, .01), {key: joined(rows) for key, rows in double.items()}, joined(more), chance, tuple(used))


def make_seconds(seconds, left, data):
    """做一件要几秒：去掉零头，最少 1 秒。加 1e-9 是防止 60×0.5 这类算成 29.999…。"""
    return max(data.shortest, floor(seconds * left + 1e-9))


def _times(what, speed):
    if abs(speed - 1) < .005:
        return f"{what}没有加成"
    return f"{what}是没有加成时的 {speed:.2f} 倍".replace(".00 ", " ")


def _gather(building, posts, home, hungry):
    post, pet = posts[0]
    e = effect(post, pet, home, hungry)
    if pet is None:
        return Line(building, posts, 0, "没人，停产。", used=e.used)
    per_day, value, priced = defaultdict(float), 0., False
    amounts = [(o, o.per_day / e.left * (1 + e.twice(o))) for o in building.kind.output]
    amounts += [(b.output, b.output.per_day) for b in home.bonuses if b.effect == "产物" and applies(b, building, post.role)]
    for out, amount in amounts:
        per_day[out.item] += amount
        if out.price is not None:
            value, priced = value + amount * out.price, True
    return Line(building, posts, 1 / e.left, _times("产量", 1 / e.left) + "。", dict(per_day),
                value if priced else None, used=e.used)


def _make(building, posts, home, hungry):
    post, pet = posts[0]
    e = effect(post, pet, home, hungry)
    seconds, speed = None, 1 / e.left
    if building.seconds:
        seconds = (building.seconds, make_seconds(building.seconds, e.left, home.data))
        speed = seconds[0] / seconds[1]
    text = ("没人也能做，只是慢；" if pet is None else "") + _times("速度", speed)
    if seconds:
        what = f"个「{building.recipe.name}」" if building.recipe else "件"
        text += f"，做一{what}从 {seconds[0]:g} 秒到 {seconds[1]:g} 秒"
    if post.role == "锻造" and pet:
        best = next((q for low, high, q in home.data.quality if low <= e.score <= high), None)
        text += "" if best is None else f"，{e.score} 分最高能做第 {best} 档品质"
    return Line(building, posts, speed, text + "。", seconds=seconds, used=e.used,
                chances={"多做出一个": e.more} if e.more else {})


def _field(building, posts, home, hungry):
    speed, chances, used, idle = 1., {}, [], []
    for post, pet in posts:
        e = effect(post, pet, home, hungry)
        used += e.used
        if pet is None:
            idle.append(post.role)
        elif post.role in SEEDS:
            chances[SEEDS[post.role]] = e.chance
        speed /= e.left
    text = _times("作物生长速度", speed)
    text += "".join(f"，{name}的机会 {value:.1%}" for name, value in chances.items())
    return Line(building, posts, speed, text + (f"；{'、'.join(idle)}没人，要自己动手。" if idle else "。"),
                chances=chances, used=tuple(used))


def _pasture(building, posts, home, hungry):
    picker = next(((post, pet) for post, pet in posts if post.role == "拾取"), None)
    e = effect(*picker, home, hungry) if picker else None
    left = e.left if e else 1.
    per_day, value, priced, grazing = defaultdict(float), 0., False, 0
    for post, pet in posts:
        if post.role != "放养" or pet is None:
            continue
        grazing += 1
        kind = home.data.species.get(pet.species)
        for out in kind.graze if kind else ():
            per_day[out.item] += out.per_day / left
            if out.price is not None:
                value, priced = value + out.per_day / left * out.price, True
    text = f"放养了 {grazing} 只，" + _times("产出速度", 1 / left)
    if picker and picker[1] is None and grazing:
        text += "；没派拾取的奇波，东西要自己去捡"
    return Line(building, posts, 1 / left if grazing else 0, text + "。", dict(per_day), value if priced else None,
                used=e.used if e else ())


ROLES = {"采集": (_gather, "gather"), "加工": (_make, "process"), "锻造": (_make, "forge"), "孵化": (_make, "hatch"),
         "播种": (_field, "field"), "浇水": (_field, "field"), "收获": (_field, "field"),
         "拾取": (_pasture, "pasture"), "放养": (_pasture, "pasture")}


def estimate(home, layout=None, hungry=False):
    """layout：岗位编号 → 奇波编号；不给就算现在的派法。hungry=True 时把正饿着的打折，用来和此刻的画面对照。"""
    layout = home.now if layout is None else layout
    staff = defaultdict(list)
    for post in home.posts:
        staff[post.building.id].append((post, home.pets.get(layout.get(post.id))))
    lines, guesses = [], []
    for building in home.buildings:
        posts = tuple(staff[building.id])
        if not posts:
            continue
        work, guess = ROLES[posts[0][0].role]
        line = work(building, posts, home, hungry)
        lines.append(line)
        guesses.append(guess)
        if any(u.source == "天赋" for u in line.used):
            guesses.append("talent")
        if guess == "gather" and line.per_day and any(
                b.effect == "产物" and applies(b, building, "采集") for b in home.bonuses):
            guesses.append("extra")
    return Report("各建筑产出（估算）", tuple(lines), tuple(GUESSES[key] for key in dict.fromkeys(guesses)))
