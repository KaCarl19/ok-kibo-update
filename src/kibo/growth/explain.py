"""把排期结果写成人话，也给出结构化结果供 AI 通道和界面用。两边的数字来自同一份 Plan，不会对不上。"""
from __future__ import annotations

import re

from .cost import skill_level
from .data import GOLD
from .sources import PERIODS, amount, stage_limit, ways

PAID = re.compile("抽卡|充值|商城|通行证|月卡|礼包|购买|付费")       # 最后一道关：带这些字的来源不说
DAY_LINES = 10          # 文字版最多列这么多行日程，后面的看结构化结果
MOST_WAYS = 5           # 自己收集的材料，最多说这么多种途径


def _names(data, keys):
    return [data.name(key) for key in keys]


def _unit(key):
    return "点" if key.startswith("exp:") else "个"


def _use(data, use, times=1):
    return {data.name(key): count * times for key, count in use.items()}


def _use_text(data, use, times):
    return "、".join(f"{count} 个{name}" for name, count in _use(data, use, times).items())


def _sort(keys):
    """通用货币和经验在前，其余按编号。"""
    return sorted(keys, key=lambda key: (key != GOLD, not key.startswith("exp:"), key.split(":")[0], int("0" + re.sub(r"\D", "", key.split(":")[1]))))


def goal_line(cost, data):
    """一个目标做了什么，比如「等级 60→80，星赐阶数 4→7」。"""
    now, want, kind = cost.goal.now, cost.want, cost.goal.kind
    found = []

    def step(word, a, b):
        if b > a:
            found.append(f"{word} {a}→{b}")

    if kind == "gear":
        step("强化", now.level, want.level)
        step("升星", now.star, want.star)
        return "，".join(found) or "已经达到"
    step("等级", now.level, want.level)
    if kind == "hero":
        step(data.term("rank"), now.rank, want.rank)
        new = len(want.filled - (now.filled if want.rank == now.rank else frozenset()))
        if new:
            found.append(f"第 {want.rank} 阶赋予 {new} 个{data.term('gift')}")
        for index, level in cost.goal.want.skills:
            step(data.part("skills")[index], skill_level(data.row("hero", cost.goal.key)["ranks"], now, index), level)
    elif kind == "soul":
        step("突破", now.rank, want.rank)
    else:
        if want.form != now.form:
            found.append(f"进化成{data.row('kibo', want.form)['name']}")
        step(f"{data.term('source')}节点", now.source, want.source)
        for attr, level in want.potential.items():
            step(f"{attr}{data.term('potential')}", now.potential.get(attr, 1), level)
        found += [f"因子 {data.part('factors')[key]['name']}" for key in want.factors if key not in now.factors]
    return "，".join(found) or "已经达到"


def factor_tips(data, key):
    """游戏给这只奇波推荐的因子：每一类取最高档，附怎么得到。只照搬游戏自己的推荐，没有另算伤害。"""
    found, seen = [], set()
    for factor in data.row("kibo", key)["factors"]:
        row = data.part("factors")[factor]
        family = row["name"].split("·")[0]
        if family in seen:
            continue
        seen.add(family)
        get = "没有对应的果实，靠突变碰"
        if row["fruit"]:
            get = f"喂{data.name(row['fruit'])}：" + "；".join(way.text for way in ways(data, row["fruit"]) if not PAID.search(way.text))
        found.append({"factor": row["name"], "effect": row["text"], "get": get})
    return found


def notes(plan, data):
    """要提醒的话：连带的要求、没填的东西、这份结果没算什么。"""
    request, player = plan.request, data.term("player")
    found = [note for cost in plan.costs for note in cost.notes]
    for cost in plan.costs:
        if request.level is not None and cost.player > request.level:
            found.append(f"{cost.goal.name}：{player}要到 {cost.player}，现在是 {request.level}，到了才能练到这一步")
    if plan.stuck:
        found.append("这份清单刷完还到不了目标：上面刷不到的材料要先解锁")
    if plan.runs:
        if request.level is None:
            found.append(f"没填{player}，先当副本都开了")
        if request.story is None and any(run.stage.kind == "story" for run in plan.runs):
            found.append("主线委托当作都打通了；没打通的，先打到那一关")
        for run in plan.runs:
            limit = stage_limit(data, run.stage, request.options.weekly)
            if limit and run.count > limit[0]:
                found.append(f"{run.stage.name}每周最多 {limit[0]} 次，{run.count} 次要跨 {-(-run.count // limit[0])} 周")
        hardest = max((run.stage for run in plan.runs), key=lambda stage: stage.recommend)
        if request.options.max_recommend is None and hardest.recommend:
            found.append(f"推荐等级最高的是{hardest.name}（{hardest.recommend} 级），打不过或还没开，就把「推荐等级上限」填低一点再算")
        found.append("没算每日活跃、首次三星这类顺手拿到的奖励，实际会稍快一点")
    if plan.swaps:
        found.append("兑换的数量按整个限购额度算，这期已经换过的要自己扣掉")
    if not plan.proven:
        found.append(f"时间不够，没能证明这是最省的排法；最多还能再省 {amount(plan.stamina - plan.bound)} 体力")
    return list(dict.fromkeys(found))


def _bottleneck(plan, data):
    neck = plan.bottleneck
    if not neck:
        return ""
    name = data.name(neck.key)
    if neck.kind == "week":
        return f"卡在每周次数：{name}要靠每周限次的副本，光等刷新就多出 {neck.days} 天"
    if neck.kind == "none":
        return "没有哪一种材料单独卡住，少缺哪一种都省不了体力"
    days = f"、{neck.days} 天" if neck.days > 0 else ""
    return f"主要卡在{name}：不缺它的话能少 {neck.saves} 体力{days}"


def _days(plan):
    return f"{plan.days} 天" + ("以上" if plan.cut else "")


def calendar(plan):
    """把一样的相邻几天合并：[(第几天, 到第几天, ((副本名, 次数), ...))]。"""
    found = []
    for day in plan.daily:
        runs = tuple((stage.name, n) for stage, n in day.runs)
        if found and found[-1][2] == runs:
            found[-1] = (found[-1][0], day.number, runs)
        else:
            found.append((day.number, day.number, runs))
    return found


def _limit_text(row):
    return f"{PERIODS[row['per']]}最多换 {row['stock']} 次" if row["stock"] else "不限次数"


def _gather_ways(gather):
    """自己收集的材料从哪来：先说白拿的，再说要拿东西换的；副本只提最划算的一个。"""
    free = sorted((way for way in gather.ways if way.kind != "stage" and not PAID.search(way.text)), key=lambda way: way.kind in ("recipe", "shop"))
    found = [way.text for way in free[:MOST_WAYS]]
    if len(free) > MOST_WAYS:
        found.append(f"另外还有 {len(free) - MOST_WAYS} 种途径")
    return found + [f"急的话刷{way.text}" for way in gather.ways if way.kind == "stage"][:1]


def _gather_line(gather, data):
    hold = data.part("items").get(gather.key, {}).get("hold")
    more = f"（一次最多带 {hold} 个，要分几次用掉）" if hold and gather.missing > hold else ""
    return f"- {data.name(gather.key)} 差 {gather.missing} {_unit(gather.key)}：{'；'.join(_gather_ways(gather))}{more}"


def to_text(plan, data):
    """给人看的整份说明，不出现材料编号。"""
    lines = ["目标："] + [f"- {cost.goal.name}：{goal_line(cost, data)}" for cost in plan.costs]
    if plan.gap:
        lines += ["", "还差：" + "、".join(f"{data.name(key)} {plan.gap[key]} {_unit(key)}" for key in _sort(plan.gap))]
    if plan.runs:
        lines += ["", f"去刷这些副本，一共 {plan.stamina} 体力，按每天 {plan.request.options.per_day} 体力要 {_days(plan)}："]
        for run in plan.runs:
            if run.count:
                lines.append(f"- {run.stage.name} ×{run.count}（{run.stage.stamina * run.count} 体力）：为了{'、'.join(_names(data, run.why))}")
        if plan.safe_stamina > plan.stamina:
            more = "、".join(f"{run.stage.name} {run.safe} 次" for run in plan.runs if run.safe > run.count)
            lines.append(f"  掉落有随机的。手气差一些（约九成把握够用）要 {plan.safe_stamina} 体力、{plan.safe_days} 天：{more}")
    elif not plan.stuck:
        lines += ["", "副本什么都不用刷。"]
    if plan.boxes or plan.swaps or plan.crafts:
        lines += ["", "合成和兑换："]
        lines += [f"- 打开 {_use_text(data, row['use'], n)}，选{data.name(row['make'])}，得 {row['count'] * n} 个" for row, n in plan.boxes]
        lines += [f"- {row['shop']}换 {row['count'] * n} 个{data.name(row['make'])}，用 {_use_text(data, row['use'], n)}（{_limit_text(row)}）"
                  for row, n in plan.swaps]
        lines += [f"- 合成 {row['count'] * n} 个{data.name(row['make'])}，用 {_use_text(data, row['use'], n)}" for row, n in plan.crafts]
    if plan.gather:
        lines += ["", "这些不花体力，要自己收集："]
        lines += [_gather_line(row, data) for row in plan.gather]
    if plan.stuck:
        lines += ["", "现在刷不到："] + [f"- {data.name(row.key)} 差 {row.missing} 个：{row.why}" for row in plan.stuck]
    if plan.bottleneck:
        lines += ["", _bottleneck(plan, data) + "。"]
    if plan.daily:
        rows = calendar(plan)
        lines += ["", "按天排："]
        for first, last, runs in rows[:DAY_LINES]:
            when = f"第 {first} 天" if first == last else f"第 {first}–{last} 天，每天"
            lines.append(f"- {when}：" + ("、".join(f"{name} ×{n}" for name, n in runs) or "攒体力"))
        if len(rows) > DAY_LINES:
            lines.append(f"- 后面还有 {plan.days - rows[DAY_LINES - 1][1]} 天，照上面的次数打完就行")
    if said := notes(plan, data):
        lines += ["", "说明："] + [f"- {note}" for note in said]
    return "\n".join(lines)


def summary(plan, data):
    """一句话结论，不超过 200 字。"""
    if plan.stuck and not plan.runs:
        text = f"有 {len(plan.stuck)} 种材料现在刷不到，先解锁"
    elif not plan.runs:
        text = "副本什么都不用刷" + (f"，还有 {len(plan.gather)} 种材料要自己收集" if plan.gather else "")
    else:
        top = sorted((run for run in plan.runs if run.count), key=lambda run: -run.stage.stamina * run.count)
        text = (f"共 {plan.stamina} 体力、{_days(plan)}，主要刷" + "、".join(f"{run.stage.name} ×{run.count}" for run in top[:3])
                + (f" 等 {len(top)} 个副本" if len(top) > 3 else "") + (f"。{_bottleneck(plan, data)}" if plan.bottleneck else "")
                + (f"。另有 {len(plan.stuck)} 种材料现在刷不到" if plan.stuck else ""))
    return text if len(text) <= 200 else text[:199] + "…"


def to_dict(plan, data):
    """结构化结果，全是能直接转成 JSON 的内容。材料都用名字，副本另给编号，方便再问或者填进「不打的副本」。"""
    wanted = set(plan.need) | {key for run in plan.runs for key in run.why}
    goals = []
    for cost in plan.costs:
        row = {"kind": cost.goal.kind, "name": cost.goal.name, "steps": goal_line(cost, data),
               "cost": [{"part": part, "materials": {data.name(key): n for key, n in spend.items()}} for part, spend in cost.parts]}
        if cost.goal.kind == "kibo":
            row["recommended_factors"] = factor_tips(data, cost.goal.key)
        goals.append(row)
    return {
        "ok": True, "summary": summary(plan, data), "goals": goals,
        "missing": {data.name(key): plan.gap[key] for key in _sort(plan.gap)},
        "runs": [{"id": run.stage.id, "stage": run.stage.name, "times": run.count, "times_if_unlucky": run.safe, "stamina_each": run.stage.stamina,
                  "for": _names(data, run.why), "recommended_level": run.stage.recommend,
                  "gives": {data.name(key): round(run.stage.gain[key].mean, 2) for key in _sort(set(run.stage.gain) & wanted)}} for run in plan.runs],
        "crafts": [{"make": data.name(row["make"]), "count": row["count"] * n, "use": _use(data, row["use"], n)} for row, n in plan.crafts],
        "exchanges": [{"shop": row["shop"], "make": data.name(row["make"]), "count": row["count"] * n, "use": _use(data, row["use"], n),
                       "limit": _limit_text(row)} for row, n in plan.swaps]
                     + [{"shop": "", "make": data.name(row["make"]), "count": row["count"] * n, "use": _use(data, row["use"], n),
                         "limit": "手里有的盒子"} for row, n in plan.boxes],
        "gather": [{"material": data.name(row.key), "missing": row.missing, "ways": _gather_ways(row)} for row in plan.gather],
        "stuck": [{"material": data.name(row.key), "missing": row.missing, "why": row.why} for row in plan.stuck],
        "stamina": plan.stamina, "days": plan.days, "unlucky": {"stamina": plan.safe_stamina, "days": plan.safe_days},
        "least_proven": plan.proven, "at_least": plan.bound, "bottleneck": _bottleneck(plan, data),
        "calendar": [{"days": str(a) if a == b else f"{a}-{b}", "runs": dict(runs)} for a, b, runs in calendar(plan)],
        "notes": notes(plan, data),
    }
