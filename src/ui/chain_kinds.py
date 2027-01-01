"""挂机单子能排哪几样：登记表 KINDS，和「现在差什么」。约定见 docs/spec/chain.md。

加一样：在 KINDS 里添一条 Kind，texts.py 里写上 chain.kind_<编号>。别处都从这张表出。
开始走的是 actions 里人点的那几个函数，不另写一套。门还关着的（放生、派驻）不登记；以后要登记，shown 写它的总开关。
碰到特殊奇波去不去抓，也写在表里（catches）：跑图、反复打奇波会，捡蛋、捡宝箱只记位置。用卡的头整张单子点一次，见 docs/spec/list-cards.md。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import json
import logging
from threading import Thread
import time

from src.kibo import capture_plan, catch_skips, chain, chest_book, consent, day_plan, list_cards
from src.kibo.chain import CATCH, CHEST, EGG, HUNT, RUN, WAIT
from src.kibo.place_text import MAPS
from src.kibo.records import BEIJING
from src.kibo.run_index import BOTH, day_of
from src.ui import actions
from src.ui.texts import t
from src.ui.ui_state import Button as Press, barred_words, why_not

logger = logging.getLogger(__name__)
FOUND_GO, FOUND_STOP = "记录并继续", "记录并停止"          # 「发现后」这一项的两个值，和跑图任务里的一样，测试会对
SOON = "wait", "busy", "owner", "update", "none"          # 差的是这几样的，等一会儿可能自己就好了
GIVE_H = .02                           # 只回去调世界等级、换编队的那一趟写打几小时：一分多钟，到了就收尾，收尾时流程照账调回去
TRIED = "tried"                        # 外服这一样先试过一个了，等他说做对没有：轮到它就跳过，不算没做成


@dataclass(frozen=True)
class Rest:
    """停在半路、接着做的那一样还剩什么。空的就是从头。"""
    regions: tuple = ()                # 跑图：还剩哪几张，头一张是停着的那张
    seg: int = 1
    minutes: int = 0                   # 反复打奇波：已经打了几分钟
    day: str = field(default="", compare=False)              # 跑图：停下来是哪个游戏日。过了凌晨 4 点又换了一批，从头跑
    give: bool = False                 # 反复打奇波：活做过了，这一趟只是回去把世界等级、编队调回原来的


@dataclass(frozen=True)
class Trouble:
    """差的一样。press 是点了去补的那个按钮，没有的只能等，或者把这一样拿掉。"""
    key: str
    words: str
    press: Press | None = None
    at: int | None = None              # 是单子上第几样的，整张的是 None


@dataclass(frozen=True)
class Kind:
    id: str
    start: Callable                    # (item, plan, rest, window) → 空串是开始了，不然是 actions 那几个编号；单子不对的抛 ValueError
    lacks: Callable                    # (item, facts) → 差什么，(Trouble, …)，不写第几样
    minutes: Callable                  # (item, facts, fresh) → 大约几分钟，说不出来是 None。fresh：做到它的时候已经过了凌晨 4 点，换过一批
    told: Callable                     # facts → 做成什么样，一句话
    hours: bool = False                # 有没有「几小时」和自己的单子；没有的就是选哪几张图
    shown: Callable = lambda: True     # 现在能不能排
    daily: bool = True                 # 一天只用做一回：循环的时候今天做过了就跳过，等凌晨 4 点换了新的一批再做
    catches: bool = False              # 碰到特殊奇波会不会去抓。会的，start 多收一样 ticket：用卡的凭证

    @property
    def name(self) -> str:
        return t(f"chain.kind_{self.id}")


# ---- 跑图 ----
def _run(item, plan, rest, window, ticket="") -> str:
    if rest.day and rest.day != day_of(datetime.now(BEIJING)):              # 停着等他的时候过了 4 点：昨天飞过的今天不算数
        rest = Rest()
    return actions.fly_maps(item.map, rest.regions, rest.seg, window, ticket=ticket)


def _run_minutes(item, f, fresh):
    return next((minutes for value, minutes, _sure in f.spent if value == item.map and minutes), None)


def _run_told(f) -> str:
    some, tried = f.reached or (0, 0)
    said = [t("chain.did_part", k=some, rest=tried - some)] if tried > some else []
    return "，".join(said + ([] if f.missed is None else [t("chain.did_missed", n=f.missed) if f.missed else t("start.no_miss")])) or t("chain.did")


# ---- 捡蛋、捡宝箱 ----
def _egg(item, plan, rest, window) -> str:
    return actions.fetch_eggs(item.map, window)


def _chest(item, plan, rest, window) -> str:
    return actions.do_daily(item.map, (day_plan.CHEST,), window, ticket={"run": "", "chest": ""})          # 用卡的清单留不到半夜，开出来的特殊宝箱怪一律只记不抓


def _pick_lacks(kind: str, who: tuple):
    def lacks(item, f) -> tuple:
        if kind == CHEST and not chest_book.READY:
            return Trouble("shut", t("chain.need_shut")),
        if why_not(f, kind, item.map):
            return Trouble("barred", barred_words(f, kind, item.map) or t("chain.need_shut")),
        if actions.newcomer(kind):                                 # 没人试过的先请他自己点
            return Trouble("trial", t("chain.need_trial"), Press(t("chain.go_daily"), "see_block", "daily", "plain")),
        if actions.doubt(kind):                                    # 先试过一个的，等他说做对了没有
            return Trouble(TRIED, t("chain.need_right"), Press(t("chain.go_daily"), "say_right", None, "plain")),
        if not consent.given(*who):
            return Trouble("nod", t("chain.need_nod"), Press(t("chain.go_nod"), "chain_nod", kind, "plain")),
        return ()
    return lacks


def _chest_minutes(item, f, fresh):
    from src.ui.panels.p_daily import chest_min
    rows = [(region, one) for region, one in f.stock if region in day_plan.maps_of(item.map)]
    return max(1, round(sum(chest_min(region, one, one.reach if fresh else one.left) for region, one in rows))) if rows else None


def _egg_minutes(item, f, fresh):
    from src.ui.egg_layer import MINUTES
    count = sum(count for region, count, _took in f.nests if region in day_plan.maps_of(item.map))
    return max(1, round(count * MINUTES)) if count else None


def _pick_told(f) -> str:
    return (f.told.partition("）：")[2] or f.told.partition("：")[2] or f.told).rstrip("。") or t("chain.did")


# ---- 反复打奇波 ----
def draft_of(item):
    """单子上抄来的那一份，写成 p_hunt.Draft。"""
    from src.ui.panels.p_hunt import Draft
    return Draft.of(item.order)


def hunt_words(item) -> str:
    """「苗鸡一系、嘟噜，新芽山谷」。还没选过的是空的。"""
    from src.ui import hunting
    draft = draft_of(item)
    if not draft.wants:
        return ""
    said = t("chain.hunt_what", names=hunting.called([one.line for one in draft.wants]), map=MAPS[draft.region])
    return said + t("chain.hunt_low", n=draft.at()) if draft.tiers and draft.at() > 1 else said


def order_of(item, special: str, rest: Rest = Rest(), live=None, ticket: str = "") -> dict:
    """actions.hunt 要的那几样。没人在的时候只提醒、不先调高等级、接着打：碰到一只以后停不停由单子管（chain_run）。
    anyway：没扫过图、有没抓的、过了 4 点，都在排单子的时候写明白了，进了游戏没有人答。
    waits：选了「停下来等我」的，碰到特殊奇波一直等他，流程自己那条「十分钟没人答」不管它。
    ticket：整张单子点过用卡的头，这一样拿到的凭证：有它才自己抓，就在打的那一级抓，照旧不先调高。"""
    from src.ui.panels.p_hunt import _round
    draft, waits = draft_of(item), special == WAIT
    live = live or draft                                       # 群落页上现在的开关：排进单子以后他把换编队关掉了的，不能还照排的时候换。只听关，不听开
    dress = draft.dress and live.dress
    return dict(kinds=[(one.code, one.family) for one in draft.wants], region=draft.region, hours=GIVE_H if rest.give else max(.25, item.hours - rest.minutes / 60), after=draft.after if waits else "continue",
                tiers=draft.tiers, low=draft.low if draft.tiers else None, past=draft.region in (*draft.done, *live.done),          # 打第几级、主线做没做完，和群落页点开始时写的一样
                who=draft.who, raise_first=waits and draft.raise_first, dress=dress, squads=dress and draft.squads and live.squads, most=_round(), anyway=True,
                **({"waits": True} if waits else {}), **({"special": "capture", "ticket": ticket} if ticket else {}))


def _hunt(item, plan, rest, window, ticket="") -> str:
    return actions.hunt(window, **order_of(item, plan.special, rest, _live(window), ticket))


def owes(item) -> bool:
    """反复打奇波换过的世界等级、编队，账上还欠着，照单子上这一样又还得了。看不出来的当没有。"""
    from src.kibo import account, hunt_loop, outfit
    from src.tasks import hunt_hands
    try:
        draft = draft_of(item)
        if draft.tiers and draft.region in hunt_loop.owed(hunt_hands.STATE):
            return True
        dress = draft.dress and (_live() or draft).dress and draft.who != hunt_hands.HERE
        return dress and consent.given(*actions.DRESSING) and bool(outfit.Wardrobe(None, None, who=account.proven() or account.at().tag).owed()[0])
    except Exception:
        logger.warning("看不出世界等级、编队还欠不欠着", exc_info=True)
        return False


def _live(window=None):
    """「反复打奇波」那一页现在填着的。没填过、窗口还没好是 None。"""
    from ok import og
    from src.ui.panels.p_hunt import Draft
    prefs = getattr(getattr(window or getattr(og, "main_window", None), "_kibo_shell", None), "prefs", None)
    saved = prefs.data.get("hunt") if prefs is not None else None
    return Draft.of(saved) if saved else None


class _Fits:
    """单子上那几种在那张图上去不去得了。要读本机资料，半秒到一秒，放后台；同一张单子只问一次。"""

    def __init__(self):
        self.known, self.worker = {}, None

    def ask(self, item) -> str | None:
        """去不了是为什么，去得了是空串，还没问出来是 None。"""
        draft, live = draft_of(item), _live()
        if live is not None and draft.region in live.done:                      # 排进单子以后他又勾了「主线做完了」
            draft = replace(draft, done=tuple(dict.fromkeys((*draft.done, draft.region))))
        key = json.dumps([draft.region, [[one.code, one.family] for one in draft.wants], draft.tiers, draft.low, draft.done, files()["stamp"]], default=str)
        if key not in self.known and (self.worker is None or not self.worker.is_alive()):
            self.worker = Thread(target=self._work, args=(key, draft), name="KiboChain", daemon=True)
            self.worker.start()
        return self.known.get(key)

    def _work(self, key, draft) -> None:
        try:
            self.known[key] = self.look(draft)
        except Exception:
            logger.exception("看不出这张打奇波的单子去不去得了，开始的时候流程自己会说")
            self.known[key] = ""

    @staticmethod
    def look(draft) -> str:
        from src.kibo import hunt_plan
        from src.tasks import hunt_hands
        from src.ui.panels.p_hunt import _round
        found = hunt_hands.places([(one.code, one.family) for one in draft.wants], region=draft.region, low=draft.low if draft.tiers else None, tiers=draft.tiers, past={draft.region: draft.past})
        if not any(draft.region in maps for maps in found.values()):
            return t("hunt.no_data")
        going = [line for line, maps in found.items() if maps.get(draft.region, (0,))[0]]
        try:
            if not going:
                return hunt_plan.nowhere(found)
            hunt_plan.check_room(going, _round())
        except ValueError as error:
            return str(error)
        return ""


FITS = _Fits()
LOOK_S = 5.                            # 本机资料变没变、哪张图没有地形，隔这么久看一眼。界面每一拍都要问，不能每次都去翻盘
_files = {"at": float("-inf")}


def files() -> dict:
    """本机的资料：stamp 有哪几版，grounds 哪几张图没有地形（p_hunt 那两个函数的结果）。"""
    from src.ui.panels import p_hunt
    if (clock := time.monotonic()) - _files["at"] >= LOOK_S:
        _files.update(at=clock, stamp=p_hunt.stamp(), grounds=p_hunt.grounds())
    return _files


def _hunt_lacks(item, f) -> tuple:
    from src.ui.panels import p_hunt
    draft, see = draft_of(item), Press(t("chain.go_hunt"), "see_block", "hunt", "plain")
    if why := p_hunt.barred(draft.region, f, files()["grounds"])[0]:
        return Trouble("barred", why),
    if not draft.wants:
        return Trouble("order", t("chain.need_order"), see),
    if actions.newcomer(HUNT) or actions.doubt(HUNT):
        return Trouble("trial", t("chain.need_trial"), see),
    if not consent.given(*actions.HUNTING):
        return Trouble("nod", t("chain.need_nod"), Press(t("chain.go_nod"), "chain_nod", HUNT, "plain")),
    if why := p_hunt.unfit(False)[0]:
        return Trouble("keys", why, Press(t("chain.go_auto"), "see_block", "habits", "plain")),
    why = FITS.ask(item)
    return (Trouble("wait", t("chain.need_wait")),) if why is None else (Trouble("order", why, see),) if why else ()


def _hunt_told(f) -> str:
    """打了几只，和流程那句话里头一句：为什么停的。世界等级没调回去的，也要写上。"""
    if f.hunt is None:
        return f.told.rstrip("。") or t("chain.did")
    said = f.told.partition("。")[0]
    team = next((f.told[f.told.index(word):].rstrip("。") for word in ("编队没换回去", "记着编队原来") if word in f.told), "")          # 换过的队没还原：没人在旁边，只有这里看得到
    return "，".join(filter(None, (t("chain.did_hunt", n=f.hunt.kills), said if "编队" not in said else "", t("state.hunt.left_low", tier=f.hunt.tier) if f.hunt.tier else "", team)))


KINDS = {one.id: one for one in (
    Kind(RUN, _run, lambda item, f: (), _run_minutes, _run_told, catches=True),
    Kind(EGG, _egg, _pick_lacks(EGG, actions.PICKING), _egg_minutes, _pick_told),
    Kind(CHEST, _chest, _pick_lacks(CHEST, actions.CHESTING), _chest_minutes, _pick_told, shown=lambda: chest_book.READY),
    Kind(HUNT, _hunt, _hunt_lacks, lambda item, f, fresh: item.hours * 60, _hunt_told, hours=True, daily=False, catches=True))}


def known() -> tuple:
    """现在能排的几样。"""
    return tuple(id for id, kind in KINDS.items() if kind.shown())


def called(item) -> str:
    """单子上的这一样叫什么：「跑图：两张都跑」。"""
    kind = KINDS[item.kind]
    what = (hunt_words(item) or t("chain.hunt_none")) if kind.hours else t({BOTH: "start.map_both", "新芽山谷": "start.map_xysg", "弗利斯城邦": "start.map_fls"}[item.map])
    return t("chain.called_hours", name=kind.name, what=what, n=item.hours) if kind.hours else t("chain.called", name=kind.name, what=what)


def also(plan, catches: str = "") -> dict:
    """每一样都另外借的设置：碰到特殊奇波照单子上选的；捡蛋单子上另有一样，跑图不顺便捡。
    catches：拿着用卡的凭证开始的是哪一样。跑图要去抓的，连贴着地面飞一起借上：不贴地不敢落。没拿到凭证的照旧只记。"""
    if catches == RUN:
        return {actions.ON_FOUND: actions.CATCH, actions.EGGS_AFTER: False, actions.FOLLOW: True, actions.CLIMB: True}
    return {actions.ON_FOUND: FOUND_STOP if plan.special == WAIT else FOUND_GO, actions.EGGS_AFTER: False}


# ---- 用星结卡抓：整张单子点一次头 ----
def catching(id: str) -> bool:
    """这一样碰到特殊奇波，软件现在会不会去抓。外服只记不抓。"""
    from src.kibo import servers
    from src.kibo.game_launcher import playing
    return list_cards.READY and KINDS[id].catches and (id != RUN or catch_skips.READY) and (playing() or servers.CN) == servers.CN


def can_catch() -> bool:
    """「自动抓」那一格现在摆不摆。"""
    return any(map(catching, known()))


def who_catches(items) -> tuple:
    """单子上的这几样：(会去抓的叫什么, 只记位置的叫什么)，一样写一遍。"""
    ids = tuple(dict.fromkeys(one.kind for one in items))
    return tuple(KINDS[id].name for id in ids if catching(id)), tuple(KINDS[id].name for id in ids if not catching(id))


def no_ground(items) -> str:
    """要跑的图里有没有地形数据的：软件不敢落地，那张图只记不抓。都有是空的。"""
    bare = [region for region in files()["grounds"] if any(one.kind == RUN and region in day_plan.maps_of(one.map) for one in items)]
    return t("cards.some", maps="、".join(MAPS[region] for region in bare)) if bare and catching(RUN) else ""


def card_rules():
    """「自动抓特殊奇波」那一页现在写的。"""
    return capture_plan.rules(getattr(actions._task(), "config", None))


def last_s(plan) -> float:
    """点的头最晚管到几时，time.time() 那样的秒数；只做一遍的是 0：做完为止。"""
    return plan.ends.timestamp() if plan.ends else 0.


def cards_list(plan, id: str):
    """用卡的清单，还没点头（list_cards.Nod）。列不出来抛 capture_plan.Refused，写着为什么。id 是这张单子的编号。"""
    where, marks = who_catches(plan.items)
    return list_cards.draft(id, where, plan.cap, plan.each, plan.total, card_rules(), marks=marks, until=last_s(plan))


def lend(nod, id: str, clock) -> str:
    """单子要开始一样了：拿整张点过的那个头换一张凭证。换不到的是空的：照样开始，只记位置。为什么写进日志。"""
    from src.ui.panels import p_hunt
    try:
        if why := p_hunt.unfit(True)[0]:                       # 星结键在游戏里改过：带着去抓的，任务会停在那里请他改，别的也做不了
            raise capture_plan.Refused(why)
        return list_cards.lend(nod, id, card_rules(), clock=clock, who=t("chain.cards_who"))
    except capture_plan.Refused as why:
        logger.info("单子上这一样碰到特殊奇波只记位置：%s", why)
        return ""


def cards_used(id: str, since: datetime) -> int:
    """从这时候起，这张单子名下用掉了几张卡。id 是那个头的编号。读不出来的当 0，只拿来写小结。"""
    if not id:
        return 0
    try:
        began = f"{since.astimezone(BEIJING):%Y-%m-%d %H:%M:%S}"
        return sum((row.get("at") or "") >= began for row in capture_plan.Book().nod(id)[2])
    except OSError:
        logger.warning("用卡的账读不出来，小结里的张数不准", exc_info=True)
        return 0


def met(since: datetime) -> dict:
    """从这时候起标出来的、去抓过的每一只特殊奇波：{标记的编号: (chain.CAUGHT 这几种, 像是哪种, 在哪, 哪个游戏日)}。说过看错了的不算。"""
    from src.kibo.map_service import MapService
    from src.ui.panels.p_found import today_of
    if MapService._instance is None:                           # 地图还没起来：不为了写小结去开它
        return {}
    store, made = MapService.instance().kibo_marks, {}
    tried = {mark["id"] for mark in store.marks() if (mark.get("catch") or {}).get("at", 0) >= since.timestamp()}
    for one in today_of(store):
        if not one.wrong and (one.at >= since or one.id in tried):
            how = chain.CAUGHT if one.caught == "caught" else chain.GONE if one.over else chain.LEFT
            made[one.id] = how, one.guess, f"{MAPS[one.region]}，{one.place}".rstrip("，"), chain.day_at(one.at)
    return made


def unset(plan, now) -> tuple:
    """定下来以前还要看的两样：循环到几时选得对不对，选了自动抓的抓不抓得了。做到一半换下一样的时候不看：单子是一样一样交过去的。"""
    made = []
    if why := chain.until_wrong(plan, now):
        made.append(Trouble("until", t(f"chain.need_until_{why}", days=chain.DAYS, n=chain.SHORT_M)))
    if plan.special == CATCH and plan.items:
        from src.ui.panels import p_hunt
        if not who_catches(plan.items)[0]:
            made.append(Trouble("cards", t("chain.need_catch")))
        elif why := p_hunt.unfit(True)[0]:
            made.append(Trouble("link", why, Press(t("chain.go_auto"), "see_block", "habits", "plain")))
    return tuple(made)


def rest_of(item, f, spent: int = 0, old: Rest = Rest()) -> Rest:
    """这一样停在了半路，接着做还剩什么。跑图照停在哪一段；别的几样开始的时候自己会照账、照时间算。
    old：这一回是照什么接着做的。一段都没飞就又停了的，还是它；早先飞完的那张不再算进来。"""
    if item.kind == HUNT:
        return Rest(minutes=spent)
    if item.kind != RUN:
        return Rest()
    today = day_of(datetime.now(BEIJING))
    old = old if old.day in ("", today) else Rest()
    maps = old.regions or day_plan.maps_of(item.map)
    if not f.maps or not f.seg or f.maps[-1] not in maps:
        return old
    return Rest((f.maps[-1], *(region for region in maps if region not in f.maps)), f.seg, day=today)


# ---- 差什么 ----
def _whole(plan, f, timed: bool) -> list:
    """整张单子都要的。"""
    task, home = actions._task(), Press(t("chain.go_home"), "go_home", None, "plain")
    if f is None or task is None:
        return [Trouble("none", t("toast.not_ready"))]
    made = []
    if not f.ran_before and not f.setup >= {"where", "game"}:
        return [Trouble("first", t("chain.need_first"), home)]
    if f.where is None:
        return [Trouble("where", t("state.need.where"), home)]
    if not f.risk:
        made.append(Trouble("risk", t("chain.need_risk"), Press(t("chain.go_risk"), "show_risk", None, "plain")))
    if f.out is not None:
        made.append(Trouble("out", t("chain.need_out", why=t(f"case.{f.out.case}.short")), home))
    if f.where == "desk" and not (f.hotkey and f.hotkey_ok):
        made.append(Trouble("hotkey", t("start.hotkey_need_note", key=f.hotkey) if f.hotkey else t("state.need.hotkey_none"), Press(t("state.need.hotkey"), "pick_hotkey", None, "plain")))
    if f.where == "desk" and f.link != "on":
        made.append(Trouble("open", t("chain.need_open"), Press(t("state.open.look"), "look_game", None, "plain")))
    if timed and f.where == "back" and f.desk.on is not None and not f.desk.live:
        made.append(Trouble("login", t("chain.need_login"), Press(t("chain.go_login"), "see_desk", None, "plain")))
    why = actions.refusal()
    if why == "admin":
        made.append(Trouble("admin", t("chain.need_admin"), Press(t("child.admin_go"), "restart_admin", None, "plain")))
    elif why in SOON and not timed:
        made.append(Trouble(why, why_words(why)))
    if getattr(task, "first_run_alert", None) and not task.config.get("_first_run_alert"):
        made.append(Trouble("alert", t("chain.need_alert"), home))
    if f.risk and why in ("", "busy") and any(actions.to_ask(own=any(one.kind == RUN for one in plan.items))):
        made.append(Trouble("tested", t("chain.need_tested"), Press(t("chain.go_tested"), "chain_tested", None, "plain")))
    return made


def troubles(plan, f, timed: bool = False) -> tuple:
    """现在差什么，一样不差是空的。timed：不是现在就开始，要在旁边没人的时候开始，查得严一点；这会儿正忙着的不拦。"""
    if not plan.items:
        return Trouble("empty", t("chain.need_items")),
    made = _whole(plan, f, timed)
    if f is None or any(one.key in ("none", "first", "where") for one in made):
        return tuple(made)
    for i, item in enumerate(plan.items):
        kind = KINDS.get(item.kind)
        made += [replace(one, at=i) for one in (kind.lacks(item, f) if kind is not None and kind.shown() else (Trouble("shut", t("chain.need_shut")),))]
    return tuple(made)


def why_words(why: str) -> str:
    """没开始成的缘故（actions 里那几个编号），说给人听。"""
    if why == "abroad":
        return actions.abroad_words()
    return t({"wait": "daily.wait", "soon": "toast.wait_a_sec", "busy": "toast.one_only", "none": "toast.not_ready", "owner": "toast.remote", "update": "set.updating", "risk": "first.risk_wait",
              "hotkey": "state.need.hotkey_none", "admin": "chain.need_admin", "tested": "chain.need_tested"}.get(why, "chain.need_nod" if why.startswith("first") else "chain.not_begun"))


def total(plan, f, now, begin) -> tuple:
    """(一共大约几分钟, 哪几样估不出来)。begin 是几时开始，北京时间。"""
    sum_, unknown = 0, []
    for item in plan.items:
        minutes = KINDS[item.kind].minutes(item, f, chain.crosses(now, begin + timedelta(minutes=sum_)))
        sum_ += minutes or 0
        if minutes is None and KINDS[item.kind].name not in unknown:
            unknown.append(KINDS[item.kind].name)
    return sum_, tuple(unknown)
