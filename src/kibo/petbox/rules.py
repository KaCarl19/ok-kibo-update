"""留、派、放：给仓库里每一只一个去处，每一只都说得出理由。只算不动手，不读画面、不产生键鼠输入。

先看「永远不放」（forbidden）和「说不准」（unclear）。这两关写死，连规则设置都不接收，所以哪个开关也动不了它们。
主人 2026-12-26 定的三条也写死：只能孵蛋得到的留；六维有一项 S 以上的留；家园没换好之前一只都不放（Needs.first）。
再看用户能开关、能调的五条规则。一条留下的理由都没有、又过了前面两关的，才算「可以放生」。约定见 docs/spec/petbox.md。
"""
from __future__ import annotations

import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import NamedTuple

from src.kibo.petbox.data import grows_into
from src.kibo.petbox.identity import clash, line_of
from src.kibo.petbox.store import DUTIES, FIELDS, GRADES, SPECIALS, Pet
from src.kibo.work_score import TOP, span

KEEP, HOME, RELEASE, CHECK = "keep", "home", "release", "check"
GROUPS = {KEEP: "留着", HOME: "派去家园", RELEASE: "可以放生", CHECK: "待核对"}
FRESH_S = 24 * 3600         # 放生不能撤回：读数超过一天就要重看，格子里可能早换了一只
CLOCK_SLIP_S = 60
# 现在的画面上读不到的几样。没看清也能进放生清单，写明白让用户放之前自己看一眼：每一张清单本来就要他点头。看清了该留的照旧留
MAYBE = {"labour": "在家园的工分", "talents": "家园天赋", "hobby": "爱好", "trained": "养没养过"}
TOP_LETTER = 7              # 六维字母的 S，1–9 对应 F 到 SSS（store.GRADES）
DAILY_CAP = 20              # 主人 2026-12-22 定，用户只能往小改。按游戏里的提示文字，它自己只限领奖励的次数，不限只数，指望不上


class Rule(NamedTuple):
    label: str
    why: str
    numbers: dict           # 名字 → (给人看的说法, 最小, 最大)


RULES = {
    "same": Rule("同种留最好的几只", "一只用，一只备着。万一哪只看错了，手里也还有", {"keep": ("每种留几只", 1, 30)}),
    "good": Rule("资质和因子好的留", "这几样抓的时候就定下大半，放了很难再碰上",
                 {"grade": ("评分不低于（0 = 不看）", 0, 9), "aptitude": ("资质不低于（0 = 不看）", 0, 5),
                  "factors": ("推荐因子不少于（0 = 不看）", 0, 8)}),
    "home": Rule("家园要用的留", "每个工种都得有人干，留工种评分最高的几只", {"keep": ("每个工种留几只", 1, 30)}),
    "team": Rule("配队要用的留", "换队伍的时候，每种属性、每种定位都有一只能上", {"keep": ("每种属性加定位留几只", 1, 10)}),
    "codex": Rule("图鉴缺的留", "图鉴里还没有的，留一只能长成它的", {}),
}


def _preset(same, grade, aptitude, factors, home, team):
    return {"same": {"on": True, "keep": same}, "good": {"on": True, "grade": grade, "aptitude": aptitude, "factors": factors},
            "home": {"on": True, "keep": home}, "team": {"on": True, "keep": team}, "codex": {"on": True}, "daily": DAILY_CAP,
            "boxes": {HOME: 0, RELEASE: 0}}         # 这两类归到第几屋，0 = 不挪


PRESETS = {"保守": _preset(3, 5, 3, 1, 8, 2), "均衡": _preset(2, 6, 4, 2, 5, 1), "激进": _preset(1, 7, 5, 3, 3, 1)}
DEFAULT = PRESETS["保守"]   # 认画面的准头还没在实机上核对过，先宁可多留


@dataclass(frozen=True)
class Needs:
    """别处算好的需要。没算过就空着，规则按自己的办法来。"""
    codex: frozenset | None = None              # 图鉴里已经有的物种；None = 没读过图鉴
    team: dict = field(default_factory=dict)    # 配队点名的物种 → 理由，留最好的一只
    home: dict | None = None                    # 家园方案点名的奇波编号 → 去做什么；None = 还没有方案
    first: str = "还没看过家园。先在「家园分工」里打开「把 20 间小屋和每座建筑也翻一遍」看一遍、换好，再来挑放生"         # 挑放生以前先要做的事，空 = 可以挑了；下面两样也由 plan.home_first 算
    hold: dict = field(default_factory=dict)    # 家园说不准用不用得上的奇波编号 → 理由，先留着
    note: str = ""                              # 家园哪几处没看清，写在单子上


@dataclass(frozen=True)
class Verdict:
    pet: Pet
    group: str
    reasons: tuple          # 给人看的理由，至少一条
    look: tuple = ()        # 要重新看一眼的项
    by: tuple = ()          # 是哪几条规则要留它的（RULES 的名字）


def tidy(settings=None) -> dict:
    """把存着的设置补齐、夹进允许的范围。认不出的按默认；每日上限认不出就是 0，不会放大。"""
    given = settings if isinstance(settings, dict) else {}
    out = {}
    for name, rule in RULES.items():
        mine = given.get(name) if isinstance(given.get(name), dict) else {}
        out[name] = {"on": mine["on"] if type(mine.get("on")) is bool else True}
        for key, (_, low, high) in rule.numbers.items():
            value = mine.get(key)
            out[name][key] = min(high, max(low, value)) if type(value) is int else DEFAULT[name][key]
    daily = given.get("daily", DAILY_CAP)
    out["daily"] = min(DAILY_CAP, max(0, daily)) if type(daily) is int else 0
    boxes = given.get("boxes") if isinstance(given.get("boxes"), dict) else {}
    out["boxes"] = {group: boxes[group] if type(boxes.get(group)) is int and boxes[group] > 0 else 0 for group in (HOME, RELEASE)}
    return out


# ---- 写死的两关 ----

def marks(snap, facts):
    """进化线 → 标了别动的，加上标过或改过却没找到的。"""
    out = defaultdict(list)
    for pet in (*(p for p in snap.pets if p.pinned), *snap.lost):
        for sid in pet.cell("species").voices:
            out[line_of(sid, facts)].append(pet)
    return out


def forbidden(pet, facts) -> tuple:
    """永远不放的原因，空 = 没有。

    用户说的和软件看清的，只要有一边说它该留就算：用户改成「没锁」、软件却看到锁着，也不放。"""
    def said(name):
        return [v for v in pet.cell(name).voices if v and v != "idle"]
    kinds = [kind for kind in map(facts.species, pet.cell("species").voices) if kind]
    out = [f"特殊奇波（{SPECIALS[v]}），永远不放" for v in said("special")[:1]]
    out += ["这一种本身就是特殊个体，永远不放"] * any(kind.unique for kind in kinds)
    out += ["你标了别动"] * pet.pinned
    out += ["上了锁"] * bool(said("locked"))
    out += [f"{DUTIES[v]}，正用着" for v in said("duty")[:1]]
    out += ["养过，放了可惜"] * bool(said("trained"))
    best = max((letter for v in said("potentials") for letter in v), default=0)
    out += [f"六维里有 {GRADES[min(best, len(GRADES)) - 1]}"] * (best >= TOP_LETTER)
    out += ["野外抓不到，只能孵蛋这类办法得到"] * any(kind.wild is False for kind in kinds)
    out += ["没有资料，看不出是不是只能孵蛋得到，先留着"] * any(kind.wild is None for kind in kinds)
    out += ["你给它起过名字"] * bool(said("nickname"))
    out += ["游戏不让放生这一种"] * any(not kind.releasable for kind in kinds)
    return tuple(out)


def stale(pet, now) -> tuple:
    """要重新看一眼的项：没看清的，加上读得太久的。"""
    fresh = {name for name in FIELDS if (cell := pet.cell(name)).by_user or -CLOCK_SLIP_S <= now - cell.at <= FRESH_S}
    return tuple(name for name in FIELDS if not (pet.cell(name).clear and name in fresh))


def unclear(pet, marked, facts, now) -> tuple:
    """要紧的里面还说不准的地方，空 = 都看清了。有一处说不准就不放，请人再看一眼。marked 是 marks() 的结果。"""
    again = [name for name in stale(pet, now) if name not in MAYBE]
    dim = [FIELDS[name].label for name in again if not pet.cell(name).clear]
    old = [FIELDS[name].label for name in again if pet.cell(name).clear]
    out = ["没看清：" + "、".join(dim)] * bool(dim) + ["读数超过一天，要重看：" + "、".join(old)] * bool(old)
    out += [pet.doubt] * bool(pet.doubt)
    kinds = pet.cell("species").voices
    if any(facts.species(sid) is None for sid in kinds):
        out.append("本机没有这一种的资料" if facts.version else "本机没有奇波资料，看不出能不能放")
    for sid in kinds[:1]:
        for other in marked.get(line_of(sid, facts), ()):
            if other.id != pet.id and not clash(other, pet, facts):
                out.append(f"和你标过的那只（{other.where}）分不清，先把那只的细节看一遍")
                break
    return tuple(out)


def unseen(names, count=0) -> str:
    """没看到、可是不拦着放的几样，说给用户听；没有就是空的。names 是要重看的项；count 是一共几只，0 就是说这一只。"""
    maybe = "、".join(words for name, words in MAYBE.items() if name in names)
    return f"{f'有 {count} 只' if count else ''}没看{'' if count else '它'}{maybe}，放之前自己看一眼" if maybe else ""


# ---- 用户能开关、能调的五条 ----

def _worth(pet, kind, facts, across=False):
    """同种比评分字母；不同种的字母不能直接比，换成分数再比。再往后比资质、推荐因子、等级，都一样就先来的在前。"""
    grade = pet.known("grade") or 0
    return (facts.floor(kind, grade) if across else grade, pet.known("aptitude") or 0, _good_factors(pet, kind),
            pet.known("level") or 0, -pet.id)


def _good_factors(pet, kind):
    return len(kind.good & set(pet.known("factors") or ())) if kind else 0


def _ranked(pets):
    """能拿来排名的：好坏看清了，又不是特殊的。看不清的不占名额，特殊的本来就不放，也不占。"""
    return [p for p in pets if p.known("special") == 0 and p.known("grade") and p.known("aptitude")]


def _same(pets, kinds, facts, numbers, needs):
    groups = defaultdict(list)
    for p in _ranked(pets):
        groups[p.known("species")].append(p)
    for group in groups.values():
        group.sort(key=lambda p: _worth(p, kinds[p.id], facts), reverse=True)
        for rank, p in enumerate(group[:numbers["keep"]], 1):
            yield p.id, "同种的只看清了这一只" if len(group) == 1 else f"同种里排第 {rank}，留最好的 {numbers['keep']} 只"


def _good(pets, kinds, facts, numbers, needs):
    for p in pets:
        grade, aptitude, factors = p.known("grade") or 0, p.known("aptitude") or 0, _good_factors(p, kinds[p.id])
        parts = [text for value, least, text in (
            (grade, numbers["grade"], f"评分 {p.words('grade', facts)}"), (aptitude, numbers["aptitude"], f"资质 {p.words('aptitude', facts)}"),
            (factors, numbers["factors"], f"有 {factors} 个推荐因子")) if 0 < least <= value]
        if parts:
            yield p.id, "、".join(parts)


def _home(pets, kinds, facts, numbers, needs):
    jobs = defaultdict(list)
    for p in pets:
        own, kind = p.known("labour"), kinds[p.id]
        if own is not None:
            for job, now, cap in own:
                jobs[job].append((now, cap, -p.id, True))
        elif kind:                      # 没看过它自己的，当它能到这一种最高的：宁可多留。什么时候得到的也不知道，世界等级按加满的算
            for job, *limits in kind.labour:
                high = span(*limits)[1]
                jobs[job].append((high, high, -p.id, False))
    for job, rows in sorted(jobs.items()):
        name, ahead = facts.label("labour", job) or f"工种 {job}", 0
        for rank, (now, _, pid, seen) in enumerate(sorted(rows, reverse=True), 1):
            ahead += seen
            if rank <= numbers["keep"]:
                yield -pid, f"{name} {now} 分，排第 {rank}" if seen else f"{name}最高能到 {now} 分（没看过它自己的，按世界等级开到第 {TOP} 档以后得到的算），排第 {rank}"
            elif seen and ahead <= numbers["keep"]:         # 没看过的不占看过的名额
                yield -pid, f"{name} {now} 分，看过的里面排第 {ahead}"


def _team(pets, kinds, facts, numbers, needs):
    seats, named = defaultdict(list), defaultdict(list)
    for p in _ranked(pets):
        if kind := kinds[p.id]:
            if kind.role:
                seats[kind.element, kind.role].append(p)
            if kind.id in needs.team:
                named[kind.id].append(p)
    for (element, role), group in seats.items():
        group.sort(key=lambda p: _worth(p, kinds[p.id], facts, across=True), reverse=True)
        for rank, p in enumerate(group[:numbers["keep"]], 1):
            yield p.id, f"{facts.label('element', element)}{facts.label('role', role)}里排第 {rank}"
    for sid, group in named.items():
        yield max(group, key=lambda p: _worth(p, kinds[p.id], facts)).id, needs.team[sid]


def _codex(pets, kinds, facts, numbers, needs):
    lines = defaultdict(list)
    for p in pets:
        if kinds[p.id]:
            lines[line_of(kinds[p.id].id, facts)].append(p)
    have = {kind.id for kind in kinds.values() if kind} if needs.codex is None else needs.codex
    for lack in facts.everyone():
        if not lack.codex or lack.id in have:
            continue
        ways = [p for p in lines.get(line_of(lack.id, facts), ()) if grows_into(facts, kinds[p.id].id, lack.id)]
        if ways:
            best = max(ways, key=lambda p: (kinds[p.id].stage, *_worth(p, kinds[p.id], facts)))
            yield best.id, (f"图鉴里还缺「{lack.name}」" if kinds[best.id].id == lack.id else
                            f"能长成仓库里还没有的「{lack.name}」（没读过图鉴，先按仓库算）" if needs.codex is None else
                            f"能长成图鉴里还缺的「{lack.name}」")


STEPS = {"same": _same, "good": _good, "home": _home, "team": _team, "codex": _codex}


def _why_not(pet, kind, facts, settings):
    """每条开着的规则为什么没留它。"""
    on = {name: numbers for name, numbers in settings.items() if name in RULES and numbers["on"]}
    lines = {"same": lambda n: f"同种已经留了 {n['keep']} 只不比它差的",
             "good": lambda n: f"评分 {pet.words('grade', facts)}、资质 {pet.words('aptitude', facts)}、推荐因子 {_good_factors(pet, kind)} 个，都没到线",
             "home": lambda n: f"没有哪个工种排进前 {n['keep']}", "team": lambda n: "同属性同定位的已经够了", "codex": lambda n: "补图鉴用不着它"}
    return tuple(lines[name](numbers) for name, numbers in on.items()) or ("规则全关着，没有要留的理由",)


def sort_out(snap, facts, settings=None, needs=Needs(), now=None) -> list:
    """给每一只一个去处。snap 是 store.snapshot()，结果和 snap.pets 一一对应。"""
    settings, now = tidy(settings), time.time() if now is None else now
    pets = [p for p in snap.pets if p.known("species") is not None]     # 是哪一种都没看清的，不参加排名
    kinds = {p.id: facts.species(p.known("species")) for p in pets}
    why, by = defaultdict(list), defaultdict(set)       # 奇波编号 → 理由；规则 → 它要留的
    for name, step in STEPS.items():
        if settings[name]["on"]:
            for pid, reason in step(pets, kinds, facts, settings[name], needs):
                why[pid].append(reason)
                by[name].add(pid)
    workers = by["home"]
    if needs.home is not None:                  # 有现成的方案就按方案派，排名靠前的只是先留着。方案点了名的一定留，关了那条规则也一样
        workers = set(needs.home)
        for pid, job in needs.home.items():
            why[pid].append(job)
    for pid, reason in needs.hold.items():
        why[pid].append(reason)
    marked, out = marks(snap, facts), []
    for p in snap.pets:
        hard, soft, look = forbidden(p, facts), unclear(p, marked, facts, now), stale(p, now)
        if p.id in workers and p.id not in by["team"] and p.known("duty") == "idle" and not p.pinned:
            group, reasons = HOME, why[p.id]
        elif hard or why[p.id]:
            group, reasons = KEEP, (*hard, *why[p.id])
        elif soft:
            group, reasons = CHECK, soft
        else:
            group, reasons = RELEASE, (*_why_not(p, kinds[p.id], facts, settings), *filter(None, [unseen(look)]))
        out.append(Verdict(p, group, tuple(reasons), look, tuple(name for name in RULES if p.id in by[name])))
    return out


def brief(verdicts) -> str:
    count = Counter(v.group for v in verdicts)
    return "，".join(f"{label} {count[group]} 只" for group, label in GROUPS.items())
