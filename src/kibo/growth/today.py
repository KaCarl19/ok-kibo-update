"""配队养成那一页背后的计算：读到的和自己填的合成一份，算出方案，挑出今天刷哪几样，摆成一张表。

纯计算，不画界面、不发按键、不读游戏。差多少、去哪刷、怎么排，还是 cost、sources、schedule 算的，这里只把它们接起来。
谁说了算、哪些数是估的、什么时候换新的一天，约定在 docs/spec/ui-raise.md。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, namedtuple
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

from src.kibo.records import BEIJING, game_day

from .cost import skill_level
from .data import Unknown
from .explain import to_dict, to_text
from .mine import KEEP_DAYS
from .model import DAY_S, BadInput, Hero, read_request
from .schedule import make_plan, pooled
from .sources import allowance, amount

CLOCK = "%Y-%m-%d %H:%M:%S"
EASIEST = 20            # 每种副本最容易的那一档差不多都在这一级以内，刚开始玩的也当他打得过
MANY = 1000             # 「都打得过」：比哪个副本都高
# 整块没看到的，才算没看全；「某人：……没读清」是一样一样的，另外列
NOT_WHOLE = re.compile(r"漏|没打开|没翻到底|没翻成|个页签没读|^背包没读|太多次|^一个角色都没读到")
STRANGER = re.compile(r"有个(\d*)\D*级的角色没算进去")
DOUBTED, MAYBE = re.compile(r"(.+?)：.*没算进去"), re.compile(r"可能是(.+?)(?:等)?，")
KNOWN = "level", "rank", "filled"          # 算差多少要知道的三样

Clash = namedtuple("Clash", "key what mine game")           # 自己填的和后来看到的不一样。what 是空的说的是材料
Choice = namedtuple("Choice", "id goal done")               # 一种现成的目标。叫什么由界面写


def count_of(filled) -> int:
    """这一阶点亮了几个。读到的是哪几个，自己填的是几个。"""
    return filled if isinstance(filled, int) else len(filled or ())


@dataclass(frozen=True)
class Person:
    """一个角色现在什么样。now 里只有知道的几样：level、exp、rank、filled，配队还看 spirit、gear。"""
    key: str
    name: str
    now: dict = field(default_factory=dict)
    read: bool = False                  # 游戏里看到过的
    kibo: tuple = ()                    # 带着的奇波：(名字, 等级)
    gears: tuple = ()                   # 身上的装备：((名字, 强化到几), …)
    main: tuple = ()                    # 主力技能是第几个，说不出来是空的
    game: dict = field(default_factory=dict)        # 游戏里看到的，没盖上自己填的

    @property
    def holes(self) -> tuple:
        return tuple(name for name in KNOWN if name not in self.now)


@dataclass(frozen=True)
class Now:
    """现在手上有什么。"""
    at: str = ""                        # 上次看是什么时候，没看过是空的
    people: tuple = ()                  # 等级高的在前
    stock: dict = field(default_factory=dict)       # 材料 → 有多少
    unsure: frozenset = frozenset()     # 说不准有多少的材料
    gaps: tuple = ()                    # 上次没看全的地方，一条一句
    strangers: tuple = ()               # 认不出是谁的几个角色各是几级，看不清几级是 0
    clashes: tuple = ()
    game: dict = field(default_factory=dict)        # 背包里读到的，没盖上自己填的，也没加刷完的

    def person(self, key) -> Person | None:
        return next((one for one in self.people if one.key == key), None)


@dataclass(frozen=True)
class Row:
    """表里的一行：一种材料。"""
    key: str
    name: str
    need: int
    have: int
    lack: int
    where: str = ""                     # 去哪刷，不用刷的写从哪来
    times: int = 0
    stamina: int = 0                    # 一共花多少
    stage: str = ""                     # 去的那个副本的编号
    also: bool = False                  # 和上面那样是同一个副本顺带的，次数写在上面
    unsure: bool = False                # 不知道有多少，先当没有


@dataclass(frozen=True)
class Sheet:
    """算好的一份。界面只照着画。"""
    day: str
    seen: Now
    ok: bool = True
    problems: tuple = ()                # 填得不对的，一条一句
    wishes: tuple = ()                  # 每个角色一句：(编号, 名字, 练什么)
    today: tuple = ()                   # 今天刷哪几样：{"id", "name", "times", "stamina": 一次多少, "done": 几时勾的}
    of: str = ""                        # 今天这一份是照什么算的
    budget: int = 0                     # 今天能用多少体力
    rows: tuple = ()
    steps: tuple = ()                   # 怎么算的：((小标题, (一句, …)), …)
    why: tuple = ()                     # 为什么这么排
    guess: tuple = ()                   # 哪些数是估的
    plan: dict = field(default_factory=dict)        # to_dict 那一份
    text: str = ""                      # 整份说明，请 AI 讲的时候带的也是它


# ---- 日子 ----
def clock(now) -> str:
    return f"{now.astimezone(BEIJING):{CLOCK}}"


def day_of(now) -> str:
    """游戏日，凌晨 4 点换。"""
    return game_day(clock(now))


def _week(day: str) -> date:
    """这一天所在那周的周一，每周的次数从它的凌晨 4 点算起。"""
    one = date.fromisoformat(day)
    return one - timedelta(days=one.weekday())


# ---- 现在手上有什么 ----
def look(data, mine, raw, now, team=None, mains=None) -> Now:
    """raw 是读游戏的作业存下来的那份，没读过是 None。team 是配队的名册，灵子和装备强化在它那里。
    自己填的盖在读到的上面；后来又看到、和填的不一样，记进 clashes，由用户选听谁的，不悄悄换掉。"""
    raw = raw or {"at": "", "goals": {}, "stock": {}, "missing": ["背包没读"]}
    at, missing, heroes, items = raw["at"], raw["missing"], data.part("heroes"), data.part("items")
    read = {}
    for label, goals in raw["goals"].items():
        try:
            key = data.find("hero", label)
        except Unknown:
            continue
        kinds = {kind: tuple((row["name"], row["now"]["level"]) for row in goals if row["kind"] == kind) for kind in ("奇波", "装备")}
        read[key] = Person(key, heroes[key]["name"], dict(goals[0]["now"]), True, next(iter(kinds["奇波"]), ()), kinds["装备"], (mains or {}).get(key, ()))
    for one in team.characters if team is not None else ():
        if (person := read.get(str(one.id))) is not None:
            person.now.update({name: value for name in ("spirit", "gear") if (value := getattr(one, name)) is not None})
    read = {key: replace(one, game=dict(one.now)) for key, one in read.items()}
    people, clashes = dict(read), []
    for key, rows in mine.heroes.items():
        if key not in heroes:
            continue
        one = read.get(key) or Person(key, heroes[key]["name"], main=(mains or {}).get(key, ()))
        told = {name: value for name, (value, _at) in rows.items() if name != "named"}
        old = {name: value for name, value in one.now.items() if not ("level" in told and name == "exp" or "rank" in told and name == "filled")}
        clashes += [Clash(key, name, value, _plain_count(one.now[name])) for name, (value, when) in rows.items()
                    if at > when and name in one.now and _plain_count(one.now[name]) != value]
        people[key] = replace(one, now=old | told)
    clashes += [Clash(key, "", n, raw["stock"][key]) for key, (n, when) in mine.stock.items() if at > when and raw["stock"].get(key, n) != n]
    gaps = tuple(line for line in missing if NOT_WHOLE.search(line) and line.partition("：")[0] not in {one.name for one in read.values()}) if at else ()
    stock = _stock(data, mine, raw, day_of(now))
    strangers = [int(found[1] or 0) for line in missing if (found := STRANGER.match(line))]
    clashes += _same_one(mine, read, strangers, at)
    return Now(at, tuple(sorted(people.values(), key=lambda one: -one.now.get("level", 0))), stock,
               frozenset(_unsure(items, stock, missing, not at or any("背包" in line for line in gaps)) - set(mine.stock)), gaps,
               tuple(strangers), tuple(clashes), raw["stock"])


def _same_one(mine, read, strangers, at) -> list:
    """认不出的那个，以前说过是谁的（named），就当还是他，从 strangers 里拿掉：主角写的是玩家起的名字，每次看都认不出，不能每次都问。
    几级对得上的先认；等级变了的返回出来，由用户选听谁的。"""
    told = {key: rows for key, rows in mine.heroes.items() if "named" in rows and key not in read}
    for key, rows in list(told.items()):
        if (level := rows.get("level", [None])[0]) in strangers:
            strangers.remove(level)
            del told[key]
    pairs = list(zip(told.items(), strangers))
    del strangers[:len(pairs)]
    return [Clash(key, "level", rows["level"][0], level) for (key, rows), level in pairs if level and "level" in rows and at > rows["level"][1]]


def _plain_count(value):
    return value if isinstance(value, int) else count_of(value)


def _stock(data, mine, raw, day) -> dict:
    """读到的，自己填的盖上去，再加上从那以后刷完的：一次平均掉几个就算几个，重新读过背包就不用估了。"""
    items, stages = data.part("items"), {str(row["id"]): row for row in data.part("stages")}
    ticks = [(tick, stages[tick["id"]]) for tick in mine.ticks if tick["id"] in stages]
    stock = {key: n for key, n in (raw["stock"] | {key: n for key, (n, _at) in mine.stock.items()}).items() if key in items}
    since = {key: when for key, (_n, when) in mine.stock.items()}
    gains = Counter()
    for tick, stage in ticks:
        for key, drop in stage["drops"].items():
            if key in items and tick["at"] > since.get(key, raw["at"]):
                gains[key] += tick["times"] * drop[0]
    for key, n in gains.items():
        stock[key] = stock.get(key, 0) + math.floor(n + 1e-9)
    for ticket, rule in data.part("tickets").items():       # 每周限次的票，这周打过几次就少几张
        used = sum(tick["times"] * stage["tickets"].get(ticket, 0) for tick, stage in ticks
                   if _week(tick["day"]) == _week(day) and tick["at"] > since.get(ticket, ""))
        if used:
            stock[ticket] = max(0, stock.get(ticket, rule["per_week"]) - used)
    return stock


def _unsure(items, stock, missing, blind) -> set:
    """说不准有多少的：背包里从来不显示的几种，认不准的，数量没读清的；背包没翻完时（blind），没看到的都算。
    翻完了还没看到的，就是真的没有。"""
    keys = {}
    for key, row in items.items():
        keys.setdefault(row["name"], []).append(key)
    named = {found[1] for line in missing if (found := DOUBTED.match(line))}
    named |= {name for line in missing if (found := MAYBE.search(line)) for name in found[1].split("、")}
    found = {key for name in named for key in keys.get(name, ())}
    found |= {key for key in items if key not in stock and (blind or key.startswith("10:"))}
    return found


# ---- 练到哪一步 ----
def level_cap(data, people, player=None) -> int:
    """现在最高能练到几级。它看账号等级；没填的话照最高的那个角色推：能练到那么高，账号至少有那么高。"""
    need = data.part("levels")["hero"]["player"]
    player = player or max((need[one.now["level"] - 1] for one in people if "level" in one.now), default=1)
    return max((level for level, least in enumerate(need, 1) if least <= player), default=1)


def reach_of(mine, people) -> int:
    """最高打多少级的副本。自己说过的听自己的，没说过照等级最高的角色估。"""
    return mine.set.get("reach") or max([EASIEST] + [one.now["level"] for one in people if "level" in one.now])


def choices(data, person, cap) -> tuple:
    """几种现成的目标。已经到了的照样给出来，界面写明。"""
    ranks, now = data.row("hero", person.key)["ranks"], person.now
    rank, last, full = now.get("rank", 1), len(ranks), len(ranks[-1]["runes"])
    lit = count_of(now.get("filled", 0))
    done, found = rank >= last and lit >= full, [Choice("cap", {"level": cap}, now.get("level", 0) >= cap)]
    found.append(Choice("next", {"rank": last, "filled": full} if rank >= last else {"rank": rank + 1}, done))
    if person.main:
        names, state = data.part("skills"), Hero(rank=rank, filled=frozenset(range(lit)))
        top = {i: 1 + sum(plus for row in ranks for rune in row["runes"] for skill, plus in rune["skill"] if skill == i) for i in person.main}
        found.append(Choice("skills", {"skills": {names[i]: n for i, n in top.items()}}, all(skill_level(ranks, state, i) >= n for i, n in top.items())))
    level = len(data.part("levels")["hero"]["exp"])
    found.append(Choice("full", {"level": level, "rank": last, "filled": full}, done and now.get("level", 0) >= level))
    return (*found, Choice("own", {}, False))


def _goal(data, wish, person, cap) -> dict:
    ready = next((one.goal for one in choices(data, person, cap) if one.id == wish["goal"]), None)
    return ready or {name: value for name, value in (wish.get("own") or {}).items() if value} or {"level": person.now.get("level", 1)}


def _ask(data, mine, seen, people, day) -> dict:
    """写成 plan_growth 认的样子。"""
    cap, goals = level_cap(data, seen.people, mine.set.get("player")), []
    for wish, one in people:
        goal = _goal(data, wish, one, cap)
        now = {name: one.now[name] for name in ("level", "exp", *KNOWN[1:]) if name in one.now}
        if "level" not in now and "rank" in now:
            now["level"] = data.row("hero", one.key)["ranks"][min(now["rank"], len(data.row("hero", one.key)["ranks"])) - 1]["level"]
        goals.append({"kind": "角色", "name": one.key, "now": now, "goal": goal})
        if wish.get("kibo") and one.kibo:
            name, level = one.kibo
            goals.append({"kind": "奇波", "name": name, "now": {"level": level}, "goal": {"level": max(level, goal.get("level", 0), now.get("level", 1))}})
        for name, level in one.gears if wish.get("gears") else ():
            goals.append({"kind": "装备", "name": name, "now": {"level": level}, "goal": {"level": len(data.row("gear", data.find("gear", name))["levels"])}})
    options = {"per_day": per_day(data, mine), "start": day, "max_recommend": min(MANY, reach_of(mine, seen.people))}
    if mine.set.get("crisis"):              # 不花体力、每周限次的，说了才排
        tickets = data.part("tickets")
        options["weekly"] = {ticket: tickets[ticket]["per_week"] for row in data.part("stages") if not row["stamina"] for ticket in row["tickets"] if ticket in tickets}
    return {"goals": goals, "stock": seen.stock, "options": options, "player": {"level": mine.set["player"]} if mine.set.get("player") else {}}


def per_day(data, mine) -> int:
    """一天用多少体力，没说过就按一天自己回的量。"""
    return mine.set.get("per_day") or DAY_S // data.part("stamina").get("seconds", 360)


# ---- 一整份 ----
def work_out(data, mine, raw, now, team=None, mains=None) -> Sheet:
    """算一份。几百毫秒，放在后台叫。mine 不改；今天这一份要不要记下来，由 keep_today 做。"""
    seen, day = look(data, mine, raw, now, team, mains), day_of(now)
    people = [(wish, seen.person(wish["hero"]) or Person(wish["hero"], data.row("hero", wish["hero"])["name"], main=(mains or {}).get(wish["hero"], ())))
              for wish in mine.wishes if wish["hero"] in data.part("heroes")]
    if not people:
        return Sheet(day, seen)
    try:
        plan = make_plan(read_request(_ask(data, mine, seen, people, day), data), data)
    except BadInput as error:               # 多半是自己填的几样互相对不上
        return Sheet(day, seen, False, tuple(_named(data, line) for line in error.problems), tuple((one.key, one.name, "") for _wish, one in people))
    told, spare = to_dict(plan, data), mine.set.get("spare") or ()
    text, of = _reword(to_text(plan, data)), _print(mine, seen, day)
    budget = spare[1] if spare and spare[0] == day else per_day(data, mine)
    rows = _table(data, plan, told, seen)
    heroes = [goal for goal in told["goals"] if goal["kind"] == "hero"]
    return Sheet(day, seen, True, (), tuple((one.key, one.name, goal["steps"]) for (_wish, one), goal in zip(people, heroes)),
                 _today(data, plan, mine, seen, day, of, budget, spare), of, budget, rows, _steps(told, text), _why(data, plan, told, people),
                 _guess(data, mine, seen, people, rows), told, text)


def _named(data, line) -> str:
    """填错的那几句里，角色写的是编号，换成名字。"""
    return re.sub(r"^\d+(?= |：)", lambda found: data.part("heroes").get(found[0], {}).get("name", found[0]), line)


def _print(mine, seen, day) -> str:
    """今天这一份是照什么算的。勾掉一样不算变：刷完的会从总数里扣掉，跟着重排的话，后面几样会跳来跳去。"""
    spare = mine.set.get("spare")
    what = [mine.wishes, {**mine.set, "spare": spare if spare and spare[0] == day else None}, mine.heroes, mine.stock, seen.at]
    return hashlib.md5(json.dumps(what, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


def _today(data, plan, mine, seen, day, of, budget, spare) -> tuple:
    """今天刷哪几样。每周限次的先打，再照排好的先后，把今天的体力用完。和 schedule 按天排的第一天是同一个办法，只是今天能用多少体力可以另外说。"""
    old = mine.today.get("rows", []) if mine.today.get("day") == day else []
    if old and mine.today.get("of") == of:
        return tuple(old)
    done = [row for row in old if row["done"]]
    since = spare[2] if spare and spare[0] == day else ""
    left, rows = budget - sum(row["times"] * row["stamina"] for row in done if row["done"] > since), []
    weekly = plan.request.options.weekly
    tickets = {ticket: min(n, seen.stock.get(ticket, n)) for run in plan.runs for ticket, n in allowance(data, run.stage, weekly).items()}
    for run in sorted((run for run in plan.runs if run.count), key=lambda run: not run.stage.tickets):
        stage, uses = run.stage, {ticket: n for ticket, n in run.stage.tickets.items() if ticket in tickets}
        times = min([run.count] + ([left // stage.stamina] if stage.stamina else []) + [tickets[ticket] // n for ticket, n in uses.items()])
        if times > 0:
            left -= times * stage.stamina
            for ticket, n in uses.items():
                tickets[ticket] -= n * times
            rows.append({"id": stage.id, "name": stage.name, "times": times, "stamina": stage.stamina, "done": ""})
    return (*done, *rows)


def keep_today(mine, sheet) -> None:
    """今天这一份定下来。太久以前勾的顺手清掉。"""
    mine.today = {"day": sheet.day, "of": sheet.of, "rows": [dict(row) for row in sheet.today]}
    oldest = (date.fromisoformat(sheet.day) - timedelta(days=KEEP_DAYS)).isoformat()
    mine.ticks = [tick for tick in mine.ticks if tick["day"] >= oldest]


def tick(mine, index: int, on: bool, now) -> None:
    """今天第几样刷完了，或者点错了取消。"""
    row = mine.today["rows"][index]
    if bool(row["done"]) == on:
        return
    if on:
        row["done"] = clock(now)
        mine.ticks.append({"id": row["id"], "times": row["times"], "at": row["done"], "day": mine.today["day"]})
    else:
        at = next((i for i, one in enumerate(mine.ticks) if (one["id"], one["times"], one["at"]) == (row["id"], row["times"], row["done"])), None)
        if at is not None:
            del mine.ticks[at]
        row["done"] = ""


# ---- 表 ----
def _inputs(key, recipes) -> set:
    """拿哪些材料能合成、换成它，一级一级往下找。"""
    found = {key}
    while more := {use for row in recipes if row["make"] in found for use in row["use"]} - found:
        found |= more
    return found - {key}


def _table(data, plan, told, seen) -> tuple:
    """每种材料一行。一个副本常常顺带出好几种，次数和体力只写在一行上，加起来正好是总数。"""
    have, runs = pooled(data, plan.request.stock), [run for run in plan.runs if run.count]
    recipes, made = [row for row, _n in (*plan.crafts, *plan.swaps, *plan.boxes)], {}
    for rows, how in ((plan.boxes, "手里的盒子打开选它"), (plan.swaps, ""), (plan.crafts, "拿低一级的合成")):
        made.update({row["make"]: how or f"去{row['shop']}换" for row, _n in rows})
    ways, stuck, listed, rows = {row["material"]: row["ways"] for row in told["gather"]}, {row.key: row for row in plan.stuck}, set(), []
    for key, need in plan.need.items():
        lack, row = plan.gap.get(key, 0), None
        base = dict(key=key, name=data.name(key), need=need, have=have.get(key, 0), lack=lack, unsure=bool(lack) and _dim(data, key, seen))
        if key in stuck:
            row = Row(**base, where=f"现在刷不到：{_reword(stuck[key].why)}")
        elif lack and base["name"] in ways:
            row = Row(**base, where=(ways[base["name"]] or ["没有常驻来源"])[0])
        elif lack:
            inputs = _inputs(key, recipes)
            some = ([run for run in runs if key in run.why] or [run for run in runs if inputs & set(run.why)]
                    or [run for run in runs if key in run.stage.gain])
            own = [run for run in some if run.stage.id not in listed]
            listed |= {run.stage.id for run in own}
            row = Row(**base, where=_where(own, some, made.get(key, "")), times=sum(run.count for run in own),
                      stamina=sum(run.count * run.stage.stamina for run in own), stage=some[0].stage.id if some else "", also=bool(some) and not own)
        rows.append(row or Row(**base))
    order = [run.stage.id for run in runs]
    return tuple(sorted(rows, key=lambda row: (not row.lack, order.index(row.stage) if row.stage in order else len(order), not row.times)))


def _where(own, some, how) -> str:
    if own:
        return "，".join(filter(None, ("、".join(run.stage.name + (f" {run.count} 次" if len(own) > 1 else "") for run in own), how)))
    if some:
        return "，".join(filter(None, (f"刷「{some[0].stage.name}」顺带就有", how)))
    return how


def _dim(data, key, seen) -> bool:
    """这一种说不准有多少。经验是好几种书加起来的，有一种说不准就算。"""
    return key in seen.unsure or key.startswith("exp:") and any(book in seen.unsure for book, _exp in data.books(key))


# ---- 说出来 ----
def _reword(text: str) -> str:
    """计算那边的叫法，换成界面上的。"""
    text = re.sub(r"推荐等级 (\d+)，超过你设的 (\d+)", r"要打 \1 级的副本，现在只排到 \2 级的", text)
    return text.replace("就把「推荐等级上限」填低一点再算", "就把「最高打多少级的副本」改低一点").replace("推荐等级", "建议等级")


def _steps(told, text) -> tuple:
    """「怎么算的」：从现在到目标每一步要什么，再是整份说明里的每一段，和每个副本一次给多少。"""
    found = []
    for block in text.split("\n\n"):
        first, *lines = block.split("\n")
        if not lines:                       # 一句话的那几段：冒号前面当小标题
            first, colon, rest = first.partition("：")
            first, lines = (first, [rest]) if colon else ("刷副本", [first])
        found.append((first.rstrip("："), tuple(line.strip().removeprefix("- ") for line in lines)))
    parts = tuple(f"{goal['name']}，{part['part']}：{_goods(part['materials'])}" for goal in told["goals"] for part in goal["cost"])
    if parts:
        found.insert(1, ("从现在练到那一步，每一步要什么", parts))
    if told["runs"]:
        gives = tuple(f"{run['stage']}：{run['stamina_each']} 体力，平均给{_goods(run['gives'])}" for run in told["runs"] if run["gives"])
        at = next(i for i, (title, _lines) in enumerate(found) if title.startswith("去刷")) if any(run["times"] for run in told["runs"]) else len(found) - 1
        found.insert(at + 1, ("这些副本打一次给多少", gives))
    return tuple(found)


def _goods(rows) -> str:
    return "、".join(f"{name} {amount(n)}" for name, n in rows.items())


def _why(data, plan, told, people) -> tuple:
    said = []
    weekly = [run.stage for run in plan.runs if run.count and allowance(data, run.stage, plan.request.options.weekly)]
    if weekly:
        said.append(f"「{weekly[0].name}」每周只能打几次，先打它，留到后面就少了。")
    if len(people) > 1:
        said.append(f"照你排的先后，先紧着「{people[0][1].name}」要的刷。")
    if told["bottleneck"]:
        said.append(told["bottleneck"] + "。")
    if plan.runs and plan.proven:
        said.append("次数是照一共花的体力最少来排的，能合成、能换的也算进去了。")
    if plan.safe_days > plan.days:
        said.append(f"掉落有多有少。平均要 {plan.days} 天，手气差一些要 {plan.safe_days} 天。")
    return tuple(said)


def _guess(data, mine, seen, people, rows) -> tuple:
    """哪些数是估的、先当成什么，都要说出来。"""
    said, dim = [], [row.name for row in rows if row.unsure]
    if dim:
        said.append(f"有 {len(dim)} 样材料不知道你有多少，先当一个都没有：{'、'.join(dim[:4])}{'等' if len(dim) > 4 else ''}。")
    for _wish, one in people:
        holes = [name for name, key in (("几级", "level"), ("第几阶", "rank"), ("这一阶点亮了几个", "filled")) if key in one.holes]
        if len(holes) == len(KNOWN) and not one.read:
            said.append(f"没看到「{one.name}」，先当刚拿到、1 级的算。")
        elif holes:
            said.append(f"「{one.name}」{'、'.join(holes)}没看清，先按最低的算。")
    if not mine.set.get("per_day"):
        said.append(f"每天按 {per_day(data, mine)} 体力排，是一天自己回的量。")
    if not mine.set.get("reach") and (reach := reach_of(mine, seen.people)) < max((row["recommend"] for row in data.part("stages")), default=0):
        said.append(f"最高只排到 {reach} 级的副本，是照你等级最高的角色估的。")
    if any(tick["at"] > seen.at for tick in mine.ticks):
        said.append("刷完的先按平均掉落加上去，再看一遍背包就准了。")
    return tuple(said)


def short(n: int) -> str:
    """给表里写的数：太长的写成几万、几亿。"""
    for unit, size in (("亿", 10 ** 8), ("万", 10 ** 4)):
        if n >= max(size, 10 ** 5):
            return f"{n / size:.1f} {unit}".replace(".0 ", " ")
    return str(n)
