"""新手清单四件，和每一页顶上那一小条说什么。只算，不碰 Qt，也不碰设置：该存什么由外壳存（panels/shell_guide.py）。

存在 configs/kibo_ui.json 的 newbie 里：tips 小条自己出不出，list 清单开着没有，begun 清单露过面没有，got 做到过哪几件。
做到过就算，不按游戏号分：学会了的是人。
"""
from __future__ import annotations

from dataclasses import dataclass

from src.kibo import chest_book
from src.kibo.kibo_marks import OVER
from src.ui.texts import t
from src.ui.ui_state import Button, blind, view

IDS = ("run", "look", "mark", "more")
shown = False                          # 首页上摆不摆清单，外壳定。登记表的 when 只能叫没有参数的函数，所以放在这里


def at_home() -> bool:
    return shown


# ---- 存着的那一份 ----
def first(ran_before: bool) -> dict:
    """头一次有这一项时定下来。以前跑过图的，什么都不自己出。"""
    return {"tips": not ran_before, "list": not ran_before, "begun": False, "got": []}


def read(data: dict, ran_before: bool) -> dict:
    """坏了、没有就重新定。got 里不认识的留着：可能是以后的版本写的。"""
    kept = data.get("newbie")
    if not isinstance(kept, dict):
        return first(ran_before)
    got = kept.get("got")
    return {**{key: kept.get(key) is True for key in ("tips", "list", "begun")}, "got": [one for one in got if isinstance(one, str)] if isinstance(got, list) else []}


def done(kept: dict) -> frozenset:
    return frozenset(kept["got"]) & set(IDS)


# ---- 清单 ----
@dataclass(frozen=True)
class Item:
    id: str
    name: str
    done: bool
    now: bool = False                  # 现在该做的，最多一件
    busy: bool = False                 # 正在做，等着就行，不用他点
    note: str = ""
    go: Button | None = None


def begins(f) -> bool:
    """清单头一次露面：走完三步点了开始，或者开了「帮我盯着」。"""
    return "risk" in f.setup or f.ran_before or f.watch.on


ELSE = "", "stop_all", "cancel_count", "hunt_again", "go_again", "fetch_eggs", "look_rest"          # 大按钮是这些的，点了跑不完头一趟


def _first_run(f) -> tuple:
    """「跑完头一趟」那张卡：(名字, 说明, 是不是等着就行)。照首页那一块正说着的说，两边不能说反话：停着等他动手的时候，不能写「什么都不用点」。
    捡蛋、反复打奇波、只量一次的不算在跑：跑完了那件也不会打勾。"""
    home = view(f)
    if home.id in ("count", "boot", "run", "self") and not (f.testing or f.picking or f.flown in ("hunt", "goto", "chest")):
        return t("guide.run"), t("guide.run_on"), True
    if home.id == "watch":                 # 开着「帮我盯着」的人不点开始
        return t("guide.watch"), blind(f) or t("guide.watch_note"), not blind(f)
    return t("guide.run"), "" if home.main is None or home.main.do in ELSE or home.id == "away" else t("guide.run_note"), False


def items(f, got: frozenset, finds: tuple) -> tuple:
    """四件现在各是什么样。finds：找到过的每一只现在怎样了，是 Find.caught；以前的写 old。不在 OVER 里的都还能去抓：软件没抓成、留给他的那几种也是。
    一只都没有的，「看看找到了什么」「自己去抓一只」先跳过，不带他去看空页；以后找到了再轮到。"""
    able = {"run": True, "look": bool(finds), "mark": any(one not in (*OVER, "old") for one in finds), "more": True}
    now = next((one for one in IDS if one not in got and able[one]), "")
    rows = []
    for one in IDS:
        name, note, go, busy = t(f"guide.{one}"), "", None, False
        if one == now == "run":
            name, note, busy = _first_run(f)
        elif one == now:
            note, go = t(f"guide.{one}_note"), Button(t(f"guide.{one}_go"), "guide_go", one)
        rows.append(Item(one, name, one in got, one == now, busy, note, go))
    return tuple(rows)


def learned(f, got: frozenset, runs: tuple, finds: tuple, page: str, active: bool, seen_more: bool) -> frozenset:
    """做到了哪几件。runs 是以前到现在的每一趟，active 是主窗口在最前面，seen_more 是「还能做什么」那张表露着。"""
    got = set(got)
    if f.watch.on and finds or any(run.whole and (run.ended == "done" or run.ended == "stopped" and run.why == "found") for run in runs):
        got.add("run")
    if "run" in got and finds and page == "found" and active:
        got.add("look")
    if {"caught", "away"} & set(finds):
        got.add("mark")
    if seen_more and active:
        got.add("more")
    return frozenset(got)


# ---- 每页一小条 ----
@dataclass(frozen=True)
class Tip:
    words: str
    label: str                         # 挂哪个牌子，label.<编号>
    first: bool = False                # 头一次翻到这一页时自己出来。只有会抢鼠标的那两页


TIPS = {"map": ("tap", True), "found": ("look", False), "daily": ("move", False), "tools": ("tap", False), "chain": ("move", False), "raise": ("tap", False), "auto": ("move", False), "hunt": ("move", True), "box": ("tap", False), "ai": ("send", False),
        "stats": ("look", False), "mods": ("look", False)}


def tip(page: str, f) -> Tip | None:
    """这一页怎么用。首页、帮助、设置、工具那几页、用户自己建的页都没有。"""
    if page not in TIPS:
        return None
    label, first_time = TIPS[page]
    key = "tip.hunt_desk" if page == "hunt" and f is not None and f.where == "desk" else "tip.daily_plain" if page == "daily" and not chest_book.READY else f"tip.{page}"          # 捡宝箱关回去的时候，哪里都不提它
    return Tip(t(key), label, first_time)
