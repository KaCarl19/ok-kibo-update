"""AI 页的五块：接入我的 AI、花了多少、发出去过什么、通用 AI 通道、等你点头的事。约定见 docs/spec/ui-ai.md。

问一句要等几十秒，都在后台等。接的是哪一家、走到第几步、问到哪了，都记在 mind() 里，全软件一份：
这几块翻走、拿出去、换主题、跟着窗口重造，照着它再画一遍就接上了。
口令只在「存好」那一下经过这里，存进 Windows 凭据管理器就从框里清掉，不进设置文件，也不进日志。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from html import escape
import json
import logging
from math import ceil
from pathlib import Path
import re
import sys
from threading import Thread
import time
import traceback
from types import SimpleNamespace

from PySide6.QtCore import QCoreApplication, QObject, QSize, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QGuiApplication, QPainter
from PySide6.QtWidgets import QApplication, QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QScrollArea, QVBoxLayout, QWidget
from ok.ui.qt.kit.icons import icon
from ok.ui.qt.kit.layout import FlowLayout
from ok.ui.qt.kit.tabs import TabStrip
from shiboken6 import isValid

from src.kibo import consent, data_pack, secret_store
from src.kibo.ai import ledger, providers
from src.kibo.records import BEIJING
from src.tasks.AIControlTask import AUTO
from src.ui import actions, look
from src.ui.ai_door import GUEST_S
from src.ui.layout_store import JsonFile
from src.ui.panels import Button, Link, Text
from src.ui.panels.p_auto import number, show_number
from src.ui.panels.p_found import List, ROWS, _Paint, day_words
from src.ui.panels.p_help import Fold
from src.ui.panels.p_set import RIDE, Ask, Line, Setting, choose, find, flip, going, put, small, tell
from src.ui.texts import TEXTS, t
from src.ui.ui_state import Alert, Button as Press

PATH, KIND = "configs/kibo_ai.json", "send_ai_text"
PRESETS, GOALS = ("team", "plan", "box", "home"), ("ten", "rank", "full")
STEPS = ("ai.pick", "ai.key", "ai.see", "ai.test", "ai.finish")
FIX = {providers.KEY: ("ai.key_again", 2), providers.AGREE: ("ai.see", 3), providers.MODEL: ("ai.model_again", 1), providers.FORMAT: ("ai.model_again", 1)}
KEPT = {"url": str, "model": str, "tools": bool, "price": dict, "nokey": bool, "tested": dict}         # 一家记哪几样
BIG_YUAN = .5                          # 一次估出来超过这么多钱，发之前再问一句
BACK = 120                             # 「发出去过什么」往回看多少回。一次提问要来回好几回
IDLE_S = 1800.                         # 通道这么久没人用，自己关。选了「打开软件就开」的不关
CALLS = 20                             # 「刚做了什么」列几条
LONG = 60                              # 外面的 AI 填的一样，最多给看这么多字
ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "src" / "kibo" / "channel" / "server_mcp.py"
logger = logging.getLogger(__name__)


# ---- 现成的四个问题：软件先算好，再请 AI 讲。都在后台叫 ----
class NoFacts(Exception):
    """软件自己没算出来，就不去问了。写的话直接给用户看。"""


def desk():
    """查资料要用的：用户的名单、仓库、背包、家园，都是本机存着的那几份。"""
    from src.kibo.channel import tools, work
    return tools.Desk(home=work.saved_home)


def _calc(tool: str, at=None, /, **given) -> str:
    """和给 AI 查的是同一个算法，软件写的、AI 自己查到的才对得上。"""
    from src.kibo.ai.host import _for_people
    from src.kibo.channel import tools
    got = tools.TOOLS[tool].run(at or desk(), **given)
    if not got["ok"]:
        raise NoFacts(t("ai.no_facts"))
    return _for_people(got["summary"])


def _grown() -> dict:
    """上次看角色和背包记下来的。没看过、坏了都是空的。"""
    from src.kibo.channel import work
    try:
        saved = json.loads(work.GROWTH_FILE.read_text(encoding="utf-8"))
        return saved if isinstance(saved, dict) else {}
    except (OSError, ValueError):
        return {}


def _hero(rows):
    """一个角色名下那几行（角色、装备、奇波）里，角色自己的那行。"""
    return next((row for row in rows if row.get("kind") == "角色"), None)


def _team(kind: str, name: str) -> tuple:
    stage = name if "·" in name else f"{kind}·{name}"              # 名字里自己带间隔号的，前面再加一截就找不到了
    return t("ai.say_team", stage=name), _calc("suggest_team", stage=stage, mine="", level=0)


def _plan(name: str, goal: str) -> tuple:
    from src.kibo.growth import open_data, plan_growth
    saved = _grown()
    data = open_data(desk().packs)
    try:
        row, top = _hero(saved["goals"][name]), len(data.part("levels")["hero"]["exp"])
        ranks = data.row("hero", data.find("hero", row["name"]))["ranks"]
        rank = min(row["now"].get("rank", 1), len(ranks))
        now = {"level": ranks[rank - 1]["level"], **row["now"]}    # 等级没看清的，按这一阶最低的算
        want = {"ten": {"level": min(top, now["level"] + 10)}, "rank": {"rank": min(len(ranks), rank + 1)},
                "full": {"level": top, "rank": len(ranks), "filled": len(ranks[-1]["runes"])}}[goal]
        got = plan_growth({"goals": [{**row, "now": now, "goal": want}], "stock": saved.get("stock")}, data)
    finally:
        data.close()
    if not got["ok"]:
        raise NoFacts(t("ai.no_facts"))
    if not got["runs"] and not got["missing"]:
        raise NoFacts(t("ai.at_goal"))                             # 什么都不用刷，别花钱去问
    return t("ai.say_plan", name=name, goal=t(f"ai.goal_{goal}")), got["text"]


def _box() -> tuple:
    return t("ai.say_box"), "\n".join(_calc("list_warehouse", show=show, name="") for show in ("总览", "可以放生", "派去家园"))


def _home() -> tuple:
    def nameless():
        """每一只自己的名字不带：可能是用户起的，发出去就漏了。只说是哪一种。"""
        home = here.home()
        pets = home.get("pets") if isinstance(home, dict) else None
        return {**home, "pets": [{key: value for key, value in pet.items() if key != "name"} for pet in pets]} if isinstance(pets, list) else home
    here = desk()
    return t("ai.say_home"), _calc("plan_home", replace(here, home=nameless), place="")


MAKE = dict(zip(PRESETS, (_team, _plan, _box, _home)))


@dataclass(frozen=True)
class Around:
    """这台电脑上有什么。要读盘才知道，后台看好了再给界面。"""
    sends: tuple                       # 查资料的工具会把什么带出去，一字不差照 host.SENDS
    lacks: dict                        # 现成的问题 → (缺什么, 去看哪一样；软件补不上的是空的)
    stages: dict                       # 种类 → 有哪几关
    heroes: tuple
    price: object = None               # 问一句大约多少钱，ledger.Spent。还没接好是 None


ICONS = {"roster_read": "growth", "warehouse_read": "petbox", "home_read": "home"}         # 去看哪一样要用哪一份小图


def _unread(place, why: str, errand: str) -> tuple:
    """还没看过：(缺什么, 去看哪一样)。没有认图用的小图（数据包没装上、是旧的）：去了也认不出来，不给「去看」。"""
    from src.kibo import game_data
    if any(Path(place.packs or game_data.ROOT).glob(f"*/{ICONS[errand]}_icons.npz")):
        return why, errand
    return why + t("ai.lack_icons"), ""


def _without(key: str) -> tuple:
    """没有资料，去看一遍也补不上。没装成的说真正的缘故，几样一起缺的时候只说一遍。"""
    return data_pack.why() or t(key), ""


def _for_team(place) -> tuple:
    """(缺什么, 有哪几关)。不缺的是空的。下面三个一样。"""
    from src.kibo.battle import data as battle, roster
    facts, stages = battle.load(place.packs), {}
    if facts is None:
        return _without("ai.lack_battle"), {}
    for one in facts.stages.values():
        stages.setdefault(one.kind, []).append(one.name)
    stages = {kind: tuple(dict.fromkeys(names)) for kind, names in stages.items()}
    return (() if roster.load(facts, place.roster).characters else _unread(place, t("ai.lack_roster"), "roster_read"),
            dict(sorted(stages.items(), key=lambda row: len(row[1]))))                # 少的在前：每周那几个首领比几十个材料副本常问


def _for_plan(place) -> tuple:
    from src.kibo.growth import NoData, open_data
    try:
        open_data(place.packs).close()
    except NoData:
        return _without("ai.lack_growth"), ()
    goals = _grown().get("goals")
    heroes = tuple(name for name, rows in goals.items() if _hero(rows)) if isinstance(goals, dict) else ()
    return () if heroes else _unread(place, t("ai.lack_roster"), "roster_read"), heroes


def _for_box(place) -> tuple:
    from src.kibo.petbox import data as pets
    return _without("ai.lack_pets") if not pets.load(place.packs).version else () if place.box.exists() else _unread(place, t("ai.lack_box"), "warehouse_read"), None


def _for_home(place) -> tuple:
    from src.kibo.home import data as home
    try:
        home.load(lambda: home.from_file(place.packs))
    except home.NoHomeData:
        return _without("ai.lack_home"), None
    return () if place.home() else _unread(place, t("ai.lack_house"), "home_read"), None


NEEDS = dict(zip(PRESETS, (_for_team, _for_plan, _for_box, _for_home)))


def look_around(who, allow) -> Around:
    from src.kibo.ai import host, profile
    place, lacks, found, price = desk(), {}, {}, None
    for key, have in NEEDS.items():
        try:
            lack, found[key] = have(place)
        except Exception as error:                                 # 一份坏了，别的三样照样能问
            _note_down(key, error)
            lack, found[key] = (t("ai.broke"), ""), None
        if lack:
            lacks[key] = lack
    if who is not None:
        try:
            price = host.estimate("", who, channel=_channel(), allow=allow)
        except profile.Leak:                                       # 真去问的时候会说清楚，这里只是估价
            pass
    return Around(tuple(dict.fromkeys(filter(None, host.SENDS.values()))), lacks, found["team"] or {}, found["plan"] or (), price)


def _note_down(name: str, error: Exception) -> None:
    """报错的原话里可能带着口令、昵称，日志里只记错在哪几行。"""
    logger.error("AI 页的「%s」出错：%s\n%s", name, type(error).__name__, "".join(traceback.format_tb(error.__traceback__)))


def _channel():
    from src.kibo.channel import audit, tools
    return tools.Channel(desk(), audit=audit.Audit())


def will_send(around: Around) -> tuple:
    """同意页左边那一栏。多一样、少一样，都要把 consent.KINDS 里的版本号加一，测试照着原文核对。"""
    return (t("ai.yes_ask"), *map(_rooms, around.sends), t("ai.yes_pets"), t("ai.yes_bag"), t("ai.yes_house"), t("ai.yes_goal"), t("ai.yes_game"))


# ---- 接的是哪一家、问到哪了 ----
@dataclass
class Talk:
    """问的一件事，从点下去到有回答。"""
    why: str                           # 现成的问题叫什么；自己问的是「问它一句」。记进「发出去过什么」
    about: str = ""                    # 问的是哪一关、哪个角色
    question: str = ""
    facts: str = ""                    # 软件先算好的，马上给看，不等 AI
    price: object = None
    stage: str = "facts"               # facts 软件在算、price 有点贵等用户点头、asking 在等 AI、done 有结果了
    answer: object = None              # host.Answer
    began: float = field(default_factory=time.monotonic)
    stop: providers.Stop = field(default_factory=providers.Stop)

    @property
    def over(self) -> bool:
        return self.stage == "done"


class Mind(QObject):
    """全软件一份，用 mind() 拿。慢的都在后台做，做完用信号回到界面线程再记下来；记下来的变了就发 changed。"""
    changed, notice = Signal(), Signal(str)                        # notice：该弹的电脑通知
    _back = Signal(object, object)

    def __init__(self):
        super().__init__()
        self.file = JsonFile(PATH, 1)
        self.saved = self.file.load()
        self.book = ledger.Ledger(month_yuan=self._cap("month_yuan", ledger.MONTH_YUAN), day_times=self._cap("day_times", ledger.DAY_TIMES))
        self.busy, self.next, self.threads = set(), {}, {}
        self.around = self.raw = self.tail = None                  # raw：发出去的资料原文。tail：口令最后 4 位，没存着是 None
        self.talk = self.trying = self.tried = None                # trying：正在试的那一回，和 Talk 一样能停；tried：上一回试成怎样
        self.said = {}                                             # 为了什么问的 → 最近一次问完的 Talk，别的页的「AI 说」从这里拿
        self.bill, self.trouble, self.day, self.rows = None, "", "", None
        self._gate = self._asks = None
        self._told = 0                                             # 要点头的事，通知过第几件了
        self._back.connect(self._came_back)
        QCoreApplication.instance().aboutToQuit.connect(self.leave)
        self.look_key()
        self.count()

    # ---- 后台 ----
    def later(self, name: str, work, done) -> None:
        """慢的放后台做，做完回到界面线程叫 done(结果)，出了错结果就是那个错。同一样还在做，就等它做完再照新的做一遍。"""
        if name in self.busy:
            self.next[name] = work, done
            return
        self.busy.add(name)

        def finish(got):
            self.busy.discard(name)
            done(got)
            if name in self.next:
                self.later(name, *self.next.pop(name))
            self.changed.emit()

        def run():
            try:
                got = work()
            except (NoFacts, ledger.Over) as error:                # 写的就是给用户看的话
                got = error
            except Exception as error:
                _note_down(name, error)
                got = error
            try:
                self._back.emit(finish, got)
            except RuntimeError:                                   # 软件正在关，界面已经没了
                pass
        self.threads[name] = Thread(target=run, name=f"KiboAI-{name}", daemon=True)
        self.threads[name].start()

    @Slot(object, object)
    def _came_back(self, finish, got) -> None:
        finish(got)

    def leave(self) -> None:
        """软件要关了：在等的马上断开，不让对方接着答、接着收钱。等它把账记完，最多一秒。"""
        for one in (self.talk, self.trying):
            if one is not None and not one.over:
                one.stop.cancel()
        for name in self.busy & {"talk", "try"}:
            self.threads[name].join(1.)

    # ---- 设置 ----
    def _cap(self, key: str, default):
        value = self.saved.get(key)
        return value if type(value) in (int, float) and 0 <= value < 10 ** 6 else default

    def set_cap(self, key: str, value: int) -> None:
        self.saved[key] = value
        setattr(self.book, key, value)
        self.file.save(self.saved)
        self.changed.emit()

    def shop(self, kind: str = "") -> dict:
        """设置里这一家的那几样。没有、写坏了的都当没填过：留着坏的单价，用户重选一遍也过不去。"""
        shops, kind = self.saved.get("shops"), kind or self.saved.get("who")
        one = shops.get(kind) if isinstance(shops, dict) and isinstance(kind, str) else None
        good = {key: value for key, value in one.items() if isinstance(value, KEPT.get(key, ()))} if isinstance(one, dict) else {}
        if "price" in good and not (good["price"].keys() == {"sent", "got", "day"} and ledger.Price(**good["price"])):
            del good["price"]
        return good

    def _keep(self, kind: str, one: dict) -> None:
        shops = self.saved.get("shops")
        self.saved["shops"] = {**(shops if isinstance(shops, dict) else {}), kind: {key: value for key, value in one.items() if value is not None}}
        self.file.save(self.saved)
        self.changed.emit()

    def put(self, **values) -> None:
        """改现在这一家的几样，给 None 就是去掉。"""
        self._keep(self.saved["who"], {**self.shop(), **values})

    @property
    def who(self):
        """接的是哪一家，providers.Provider。没选、填得不对是 None。"""
        try:
            return providers.pick({**self.shop(), "who": str(self.saved.get("who"))})
        except ValueError:
            return None

    def look_key(self) -> None:
        """看一眼口令存着没有。口令本身不留。"""
        who = self.who
        name = providers.secret_name(who) if who is not None else ""
        self.tail = secret_store.last4(name) if name and secret_store.load(name) is not None else None

    def agreed(self) -> bool:
        who = self.who
        return who is not None and consent.given(KIND, who.name)

    def tested(self) -> dict:
        one = self.shop().get("tested")
        return one if isinstance(one, dict) and one.get("ok") is True else {}

    def step(self) -> int:
        """该走第几步，0 是都走完了。前面哪一步后来不算数了（收回了同意、删了口令），就回到那一步。"""
        who = self.who
        if who is None:
            return 1
        if not (who.local or self.tail is not None or self.shop().get("nokey") is True):
            return 2
        if not consent.given(KIND, who.name):
            return 3
        return 4 if not self.tested() else 0 if self.saved.get("done") is True else 5

    def choose(self, kind: str, url: str = "", model: str = "") -> str:
        """用这一家。填得不对返回为什么，原来的不动。换了网址、型号就是另一样东西：试过的、单价都不算数了。"""
        try:
            who = providers.pick({"who": kind, "url": url, "model": model})
        except ValueError as error:
            return str(error)
        own = kind == "own" or who.local and url.strip()
        new = {"url": who.url if own else "", "model": "" if kind in providers.SHOPS and who.model == providers.SHOPS[kind].model else who.model}
        old = self.shop(kind)
        moved, renamed = ((old.get(key) or "") != value for key, value in new.items())
        kept = {key: value for key, value in old.items() if not moved and (key == "nokey" or not renamed)}
        self.saved["who"], self.tried = kind, None
        self._keep(kind, {**kept, **new})
        self.look_key()
        self.check()
        return ""

    def save_key(self, text: str) -> str:
        """存好返回空串，不然是为什么没存上。换了口令要重新试。"""
        try:
            kept = secret_store.save(providers.secret_name(self.who), text)
        except ValueError as error:
            return str(error)
        self.look_key()
        self.tried = None
        self.put(tested=None, nokey=None)
        return "" if kept else t("ai.key_unsaved")

    def drop_key(self) -> bool:
        gone = secret_store.delete(providers.secret_name(self.who))
        self.look_key()
        self.tried = None
        self.put(tested=None, nokey=None)
        return gone

    def cut(self) -> bool:
        """断开：在等的不等了，同意收回，口令删掉。返回口令是不是真的没了。"""
        self.halt()
        consent.withdraw(KIND, self.who.name)
        self.saved["done"], self.talk = False, None                # 上一家说的话不留着
        return self.drop_key()

    def finish(self) -> None:
        self.saved["done"] = True
        self.file.save(self.saved)
        self.check()
        self.changed.emit()

    # ---- 试一下、问一句 ----
    def _allow(self):
        """只会聊天、不会用工具的，一样工具都不给它：给了它也写不对，白花钱。"""
        from src.kibo.ai import host
        return frozenset() if self.tested().get("kind") == providers.FORMAT else host.LOOKS

    def _still(self, who):
        return lambda: consent.given(KIND, who.name)               # 每发一回都现问，收回马上生效

    def asking(self) -> bool:
        return self.talk is not None and not self.talk.over

    def try_out(self) -> None:
        if self.trying is not None:
            return
        who, one = self.who, Talk(t("ai.test"))
        self.trying, self.tried = one, None

        def work():
            from src.kibo.ai import host
            return host.try_out(who, agreed=self._still(who), ledger=self.book, stop=one.stop)

        def got(trial):
            self.trying = None
            self.tried = trial if not isinstance(trial, Exception) else SimpleNamespace(ok=False, kind="", text=t("ai.broke"))
            if self.tried.ok:
                self.put(tested=dict(at=consent.now(), ok=True, kind=trial.kind, text=trial.text), tools=trial.tools)
            self.count()
        self.later("try", work, got)
        self.changed.emit()

    def chat_only(self) -> None:
        """试出来只会聊天，用户点了「就这样用」。"""
        self.put(tested=dict(at=consent.now(), ok=True, kind=providers.FORMAT, text=t("ai.chat_is")), tools=None)

    def ask(self, why: str, make, about: str = "") -> str:
        """问一件事。make 在后台叫，返回 (问的话, 软件算好的)；算不出来抛 NoFacts，就不去问了。

        返回空串是收下了，问到哪了看 talk，问完放进 said[why]。busy 上一件还没完，setup 还没接好。"""
        if self.asking():
            return "busy"
        if self.step():
            return "setup"
        who, one = self.who, Talk(why, about)
        self.talk = one

        def work():
            from src.kibo.ai import host, profile
            one.question, one.facts = make()
            try:
                return host.estimate(one.question, who, channel=_channel(), facts=one.facts, allow=self._allow())
            except profile.Leak as leak:
                raise NoFacts(str(leak)) from None

        def got(price):
            if isinstance(price, Exception):
                self._end(one, price)
            elif one.stop.on:
                self._end(one, providers.Trouble(providers.STOPPED))
            else:
                one.price = price
                if price.yuan > BIG_YUAN:
                    one.stage = "price"
                else:
                    self.go()
        self.later("talk", work, got)
        self.changed.emit()
        return ""

    def go(self) -> None:
        """不贵，或者用户点过头了：真的去问。"""
        one, who = self.talk, self.who
        if who is None:
            self._end(one, providers.Trouble(providers.AGREE))
            return
        one.stage, one.began = "asking", time.monotonic()

        def work():
            from src.kibo.ai import host
            return host.ask(one.question, who, agreed=self._still(who), ledger=self.book, why=one.why, channel=_channel(), facts=one.facts,
                            allow=self._allow(), stop=one.stop)
        self.later("talk", work, lambda got: self._end(one, got))
        self.changed.emit()

    def again(self) -> str:
        """照刚才那样再问一次。软件算好的不用重算。"""
        one = self.talk
        return self.ask(one.why, lambda: (one.question, one.facts), one.about)

    def _end(self, one: Talk, got) -> None:
        if isinstance(got, Exception):
            told = isinstance(got, (NoFacts, ledger.Over, providers.Trouble))
            got = SimpleNamespace(ok=False, text=str(got) if told else t("ai.broke"), kind=getattr(got, "kind", ""), used=(), doubts=(), note="",
                                  spent=ledger.Spent(), seconds=0.)
        one.answer, one.stage = got, "done"
        self.said[one.why] = one
        self.count()
        if self.rows is not None:
            self.read_rows()
        self.changed.emit()

    def halt(self) -> None:
        """不等了。已经发出去的收不回来，可是马上断开，不再往下问。"""
        for one in (self.talk, self.trying):
            if one is None or one.over:
                continue
            one.stop.cancel()
            if one.stage == "price":                               # 还没发，没有谁会来说「停下了」
                self._end(one, NoFacts(t("ai.not_sent")))
        self.changed.emit()

    # ---- 看一眼本机有什么、账上怎样 ----
    def check(self) -> None:
        who = None if self.step() else self.who

        def got(around):
            if not isinstance(around, Exception):
                self.around = around
        self.later("check", lambda: look_around(who, self._allow()), got)

    def data_came(self) -> None:
        """刚有了游戏数据：看过的重看一遍，正在看的看完再来一遍。没人翻到过这一页的不看，翻到时自己会看，不然每次开软件都白算。"""
        if self.around is not None or "check" in self.busy:
            self.check()

    def show_raw(self) -> None:
        """问的时候会带上的那一段资料，原样。"""
        def work():
            from src.kibo.ai import profile
            try:
                return profile.build(desk()).text
            except profile.Leak as leak:
                return str(leak)

        def got(text):
            self.raw = text if isinstance(text, str) else t("ai.broke")
        self.raw = None
        self.later("raw", work, got)

    def count(self) -> None:
        """花了多少。每天头一次会顺手清掉 90 天以前的原文，可能要一会儿，所以放后台。"""
        def got(bill):
            self.day = f"{datetime.now(BEIJING):%Y-%m-%d}"
            self.trouble = str(bill) if isinstance(bill, ledger.Over) else t("ai.broke") if isinstance(bill, Exception) else ""
            self.bill = None if self.trouble else bill
        self.later("count", lambda: (self.book.month(), self.book.today()), got)

    def read_rows(self) -> None:
        def got(rows):
            self.rows = [] if isinstance(rows, Exception) else rows
        self.later("rows", lambda: self.book.rows(BACK), got)

    # ---- 外面的 AI 那条通道 ----
    def beat(self) -> None:
        """外壳每一拍叫一次，这几块没露出来也叫。"""
        gate = door()
        if gate is not None and gate is not self._gate:            # 换语言会重建窗口，门跟着换了一扇。旧的还开着的话要关上，不然看着没开、其实有人进得来
            old, self._gate = self._gate, gate
            if old is not None and old.service is not None:
                if old.by_hand:                                    # 先看再关：关一下，这个记号就没了
                    gate.turn(True)
                old.turn(False)
        if self.asking() and self.talk.stage != "facts" and not self.agreed():
            self.halt()                                            # 在「我同意过的事」里收回了
        if gate is None or gate.service is None:
            return
        if gate.led() and going(find()):                           # 它开的那一趟还没完：打群落停下来问用户时，只有它能回话。完了再从头数
            gate.used_at = time.monotonic()
        if not gate.turning and time.monotonic() - gate.used_at > IDLE_S and not self._always():
            gate.turn(False)
            gate.idled = True
            return
        asks, waiting = gate.channel.asks, gate.waiting()
        if asks is not self._asks:                                 # 门重开过，编号从头数
            self._asks, self._told = asks, 0
        fresh = [ask for ask in waiting if ask.id > self._told]
        if fresh:
            self._told = max(ask.id for ask in fresh)
            self.notice.emit(_nods_said(fresh))

    @staticmethod
    def _always() -> bool:
        return (getattr(find("AIControlTask"), "config", None) or {}).get(AUTO) is True


_mind: Mind | None = None


def mind() -> Mind:
    global _mind
    if _mind is None:
        _mind = Mind()
    return _mind


# ---- 小件 ----
def _rooms(text: str) -> str:
    """算的那边写「第 3 屋」，界面上一律叫「第 3 间」。发出去过的原文不改。"""
    return re.sub(r"(第 ?(?:\d+|几) ?)屋", r"\1间", text)


def _short(name: str, most: int = 24) -> str:
    """自己填的那一家叫它的网址，长的掐掉中间。"""
    return name if len(name) <= most else f"{name[:most - 9]}…{name[-8:]}"


def _day(at: str) -> str:
    """「今天 10:31」「12 月 20 日 04:10」。"""
    return f"{day_words(at[:10], f'{datetime.now(BEIJING):%Y-%m-%d}')} {at[11:16]}"


def _column(widget: QWidget, *edges, gap: int = look.ROW_GAP) -> QVBoxLayout:
    box = QVBoxLayout(widget)
    box.setContentsMargins(*(edges or (0, 0, 0, 0)))
    box.setSpacing(gap)
    return box


def _row(*widgets, stretch: bool = True) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(8)
    for widget in widgets:
        row.addWidget(widget)
    if stretch:
        row.addStretch(1)
    return row


def _field(tip: str, secret: bool = False) -> QLineEdit:
    box = QLineEdit()
    box.setPlaceholderText(tip)
    if secret:
        box.setEchoMode(QLineEdit.EchoMode.Password)
    return box


def _paper(tall: int = 0) -> QPlainTextEdit:
    """一大段原样的字，只能看、能选能抄。"""
    paper = QPlainTextEdit()
    paper.setReadOnly(True)
    paper.setTabChangesFocus(True)
    if tall:
        paper.setFixedHeight(tall)
    return paper


def _write(paper: QPlainTextEdit, text: str) -> None:
    if paper.toPlainText() != text:
        paper.setPlainText(text)


def _offer(combo, names) -> None:
    """换一批选项。没变就不动，选着的那个留着。"""
    if [combo.itemText(i) for i in range(combo.count())] != list(names):
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(list(names))
        combo.blockSignals(False)


def folds() -> str:
    """点一下露出来、再点收起来的那种标题，样子和「遇到问题」里的一样。"""
    return f"""
        QToolButton#fold {{background:transparent; border:1px solid transparent; border-radius:6px; text-align:left; padding:0 4px;
                           color:{look.color('text')}; font-size:{look.FONTS['body'][0]}px;}}
        QToolButton#fold:hover {{background:{look.color('control_hover')};}}
        QToolButton#fold:focus {{border-color:{look.color('accent')};}}"""


class Piece(Setting):
    """这一页每一块的底子：键盘焦点留在这一块里。手上的按钮收起来、变灰了，焦点会自己跳到标题旁边的「拿出去」上，再按一下回车整块就跑出去了。"""

    def _held(self) -> bool:
        now = QApplication.focusWidget()
        return now is not None and self.isAncestorOf(now)

    def sync(self) -> None:
        held = self._held()
        self.draw()
        if held and not self._held():
            self.land().setFocus()

    def draw(self) -> None:
        raise NotImplementedError

    def land(self) -> QWidget:
        """焦点没处放时放在哪。"""
        return self


class Unfold(QWidget):
    """一个标题，点开露出下面的东西。"""

    def __init__(self, title: str, *inside, on: bool = False, act=None):
        super().__init__()
        self.head, self.body = Fold(title), QWidget()
        box = _column(self, gap=4)
        within = _column(self.body, 22, 0, 0, 4)
        for one in inside:
            within.addWidget(one) if isinstance(one, QWidget) else within.addLayout(one)
        box.addWidget(self.head)
        box.addWidget(self.body)
        self.act = None
        self.turn(on)
        self.act = act                                             # 造的时候不算人点开的
        self.head.clicked.connect(self.turn)

    def turn(self, on: bool) -> None:
        self.head.turn(on)
        self.body.setVisible(on)
        if self.act is not None:
            self.act()

    @property
    def on(self) -> bool:
        return self.head.isChecked()


class Stage(QWidget):
    """五步里的一步。做完的收成一行，写着做成了什么；轮到的展开；还没轮到的只露名字。"""

    def __init__(self, number: int, title: str, again):
        super().__init__()
        self.state = ""
        self.number, self.tick = Text(str(number), "step", "accent_text", wrap=False), QLabel()
        self.title, self.said, self.redo = Text(title, "panel", wrap=False), Text(face="small", ink="text2"), Link(t("ai.redo"))
        self.redo.setAccessibleName(f"{t('ai.redo')}：{title}")
        self.redo.clicked.connect(lambda: again())
        for mark in (self.number, self.tick):
            mark.setFixedWidth(20)
        head = QHBoxLayout()
        head.setSpacing(8)
        for one in (self.number, self.tick, self.title):
            head.addWidget(one)
        head.addWidget(self.said, 1)
        head.addStretch(0)
        head.addWidget(self.redo)
        self.body = QWidget()
        self.box = _column(self.body, 28, 0, 0, 6)
        whole = _column(self, gap=6)
        whole.addLayout(head)
        whole.addWidget(self.body)

    def show_as(self, state: str, said: str = "") -> None:
        """done 做完了、now 轮到它、later 还没轮到。"""
        self.said.say(said if state == "done" else "")
        if state == self.state:
            return
        self.state = state
        self.number.setVisible(state != "done")
        self.tick.setVisible(state == "done")
        self.redo.setVisible(state == "done")
        self.body.setVisible(state == "now")
        self.title.dress(ink="text3" if state == "later" else "text")
        self.number.dress(ink="text3" if state == "later" else "accent_text")

    def paint_tick(self) -> None:
        self.tick.setPixmap(icon("check", look.color("good"), 2.4).pixmap(QSize(16, 16), self.devicePixelRatioF()))


def _own_desk() -> bool:
    """游戏在用户自己的桌面上跑，不在后台桌面里。"""
    from ok import og
    manager = getattr(og, "device_manager", None)
    return manager is not None and manager.uses_child_session() is not True


class Trip(Ask):
    """去游戏里看一遍之前：说清会怎样。没打过「让 AI 操作」的勾就在这里打，不打不能点。"""

    def __init__(self):
        super().__init__()
        self.hands, self.danger, self.risk = Text(t("ai.read_desk"), "small", "text2"), Text(t("ai.danger"), "small", "warn"), QCheckBox(t("first.risk_box"))
        self.due = False                                           # 用自己的桌面，点过了，正在倒数
        for i, one in enumerate((self.hands, self.danger, self.risk), 1):
            self.layout().insertWidget(i, one)
        self.risk.clicked.connect(self._tick)

    def offer(self, name: str, back: QWidget) -> None:
        """name 是哪一件作业（channel/work.py 的 KINDS）。"""
        from src.kibo.channel.work import KINDS
        self.ask(t("ai.read_ask", what=t(f"ai.what_{name}"), n=round(KINDS[name].minutes)), t("ai.read"), t("set.no"), lambda: self._set_off(name), back=back)
        self.look()

    def _tick(self, on: bool) -> None:
        if (task := find("AIControlTask")) is not None:
            consent.set_risk(task, bool(on))
        self.look()

    def look(self) -> None:
        risk = consent.risk(find("AIControlTask"))
        self.hands.setVisible(_own_desk())
        for one in (self.danger, self.risk):
            one.setVisible(not risk)
        put(self.risk, risk)
        self.yes.setEnabled(risk)

    def _set_off(self, name: str) -> None:
        """在后台马上动；用自己的桌面，先数几秒让人把手拿开，和首页开始跑图一样。"""
        if find("AIControlTask") is None:
            tell(self, t("toast.not_ready"))
            return
        self.due = True
        actions.when_ready(lambda: self._begin(name))

    def _begin(self, name: str) -> None:
        """交代给 AI 操控任务。真去动手的、查付费画面的、停得下来的都是它。"""
        from ok import og
        self.due = False
        why = "owner" if getattr(og.executor, "exclusive_owner", None) is not None else find("AIControlTask").run_errand(name)
        if why and isValid(self):                                  # 数数的时候这一块可能关掉了
            tell(self, {"risk": t("first.risk_wait"), "busy": t("ai.read_busy"), "owner": t("toast.remote"), "abroad": actions.abroad_words()}.get(why, t("toast.not_ready")))


# ---- 接入我的 AI ----
class Reply(QFrame):
    """一次问答：软件先算好的、AI 怎么说、对不上的数、它查过什么。"""

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        self._drawn = None
        box = _column(self, 12, 10, 12, 12)
        self.title, self.wait = Text(face="panel"), Text(face="small", ink="text2")
        self.halt = small(t("ai.halt"), lambda: mind().halt())
        self.said = Text()
        self.said.setTextFormat(Qt.TextFormat.RichText)            # 里面的字都转过，AI 写的网页代码只会照样显示出来
        self.odd, self.note = Text(face="small", ink="warn"), Text(face="small", ink="text2")
        self.facts, self.used = Text(face="small", ink="text2"), Text(face="small", ink="text2")
        for one in (self.said, self.facts, self.used):
            one.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.sums, self.basis = Unfold(t("ai.sums"), self.facts), Unfold(t("ai.basis"), self.used)
        self.unsure, self.paid = Text(t("ai.unsure"), "note", "text3"), Text(face="note", ink="text3")
        self.again = small(t("ai.again"), lambda: mind().again())
        self.fix = small("", lambda: None)
        for one in (self.title, self.wait):
            box.addWidget(one)
        box.addLayout(_row(self.halt))
        for one in (self.said, self.odd, self.note):
            box.addWidget(one)
        box.addLayout(_row(self.fix, self.again))
        for one in (self.sums, self.basis, self.unsure, self.paid):
            box.addWidget(one)

    def show_talk(self, one: Talk, who: str) -> None:
        self.wait.say({"facts": t("ai.sum_wait"), "price": t("ai.price_wait")}.get(one.stage) or (
            t("ai.halting") if one.stop.on else t("ai.wait", who=who, s=int(time.monotonic() - one.began)) + t("ai.wait_long")) if not one.over else "")
        self.halt.setVisible(one.stage in ("facts", "asking") and not one.stop.on)
        drawn = one, one.stage, one.facts, look.color("warn")
        if drawn == self._drawn:
            return
        fresh, self._drawn = self._drawn is None or self._drawn[:2] != drawn[:2], drawn
        got, ok = one.answer, one.over and one.answer.ok
        self.title.say("：".join(filter(None, (one.why, one.about or (one.question if not one.facts else "")))))
        self.said.say(rich(got.text, got.doubts) if one.over else "")
        self.said.dress(ink="text" if ok or not one.over else "text2")
        odd = list(dict.fromkeys(number for _sentence, numbers in got.doubts for number in numbers)) if one.over else []
        self.odd.say(t("ai.odd", n=len(odd), numbers="、".join(odd)) if odd else "")
        self.note.say(got.note if ok else t("ai.see_sums") if one.over and one.facts else "")
        words, _step = FIX.get(got.kind, ("", 0)) if one.over else ("", 0)
        self.fix.setVisible(bool(words))
        self.fix.setText(t(words) if words else "")
        self.again.setVisible(one.over and not ok and not words and bool(one.question))
        self.facts.say(_rooms(one.facts))
        self.sums.setVisible(bool(one.facts))
        self.used.say("\n\n".join(_basis(use) for use in got.used) if one.over else "")
        self.basis.setVisible(bool(self.used.text()))
        self.unsure.setVisible(ok)
        self.paid.say(t("ai.paid", s=max(1, round(got.seconds)), cost=got.spent.text) if one.over and got.spent.sent + got.spent.got else "")       # 对方报错的不收钱，就不提
        if fresh:                                                  # 等着的时候先看软件算的；答好了就收起来，回答不用往下找
            self.sums.turn(not ok)
            self.basis.turn(False)


def _basis(use) -> str:
    """它查过的一样：查的什么，查到什么。"""
    given = "、".join(str(value) for value in use.args.values() if not isinstance(value, bool) and value not in ("", None, 0))
    return f"{use.title}{f'（{given}）' if given else ''}\n{_rooms(use.text)}"


def _bare(text: str) -> str:
    """模型爱写的星号、井号这些排版记号去掉，不然照样露在字里。"""
    return _rooms(re.sub(r"(?m)^\s{0,3}#{1,6}\s+|\*\*|__|`", "", text))


def rich(text: str, doubts=()) -> str:
    """AI 的话写成能标黄的样子。每个字都转过，不会变成链接、图片或者别的东西。doubts 是核对不上的那几句。"""
    text, made, at = _bare(text), [], 0
    for sentence, _numbers in doubts:
        sentence = _bare(sentence)
        found = text.find(sentence, at) if sentence else -1
        if found < 0:
            continue
        made += [escape(text[at:found]), f'<span style="color:{look.color("warn")}; background-color:{look.color("warn_soft")};">{escape(sentence)}</span>']
        at = found + len(sentence)
    return "".join((*made, escape(text[at:]))).replace("\n", "<br>")


class MinePanel(Piece):
    """接入我的 AI。没接好时五步从上到下，做完一步才轮到下一步；接好以后一问一答。都照 mind() 画。"""

    def __init__(self):
        super().__init__()
        column = self.roll()
        self.at, self.picking, self.chore, self.model_shown = 0, "", None, False      # at：点了「改」的是第几步；picking：正在选哪一关、哪个角色
        self.setup, self.chat = QWidget(), QWidget()
        column.addWidget(self.setup)
        column.addWidget(self.chat)
        column.addStretch(1)
        self._make_setup(_column(self.setup, gap=10))
        self._make_chat(_column(self.chat, gap=10))
        mind().changed.connect(self.sync)
        self.paint_style()
        self._fill_pick()

    def css(self) -> str:
        return super().css() + folds()

    def paint_style(self) -> None:
        super().paint_style()
        for stage in self.stages:
            stage.paint_tick()
        if mind().talk is not None and not self.chat.isHidden():
            self.sync()                                            # 标黄用的颜色写在字里，换了主题要重写一遍

    def showEvent(self, event) -> None:
        mind().look_key()
        mind().check()
        super().showEvent(event)

    # ---- 五步 ----
    def _make_setup(self, box) -> None:
        box.addWidget(Text(t("ai.note"), "small", "text2"))
        self.stages = [Stage(i, t(name), lambda i=i: self.turn(i)) for i, name in enumerate(STEPS, 1)]
        for stage, make in zip(self.stages, (self._make_pick, self._make_key, self._make_see, self._make_test, self._make_end)):
            make(stage.box)
            box.addWidget(stage)
        self.back = small(t("ai.back"), lambda: self.turn(0))
        box.addWidget(self.back, 0, Qt.AlignmentFlag.AlignLeft)

    def _make_pick(self, box) -> None:
        self.kinds = (*providers.SHOPS, "own")
        self.kind = choose([t(f"ai.pick_{kind}") if f"ai.pick_{kind}" in TEXTS else providers.SHOPS[kind].name for kind in self.kinds], lambda _i: self._picked())
        self.url, self.model = _field(t("ai.url_tip")), _field(t("ai.model_tip"))
        self.kind_line = Line(t("ai.pick_which"), self.kind, fill=True)
        self.url_line, self.model_line = Line(t("ai.url"), self.url, fill=True), Line(t("ai.model"), self.model, fill=True)
        self.pick_note, self.pick_wrong = Text(face="small", ink="text2"), Text(face="small", ink="bad")
        self.use = small(t("ai.use"), self._use, "primary")
        for one in (self.kind_line, self.url_line, self.model_line, self.pick_note, self.pick_wrong):
            box.addWidget(one)
        box.addLayout(_row(self.use))
        for field_ in (self.url, self.model):
            field_.returnPressed.connect(self._use)

    def _make_key(self, box) -> None:
        self.key, self.key_wrong = _field(t("ai.key_tip"), secret=True), Text(face="small", ink="bad")
        self.key.setAccessibleName(t("ai.key"))
        self.key.returnPressed.connect(self._save_key)
        self.site = small(t("ai.get_key"), lambda: QDesktopServices.openUrl(QUrl(mind().who.site)), icon="link")
        self.key_put, self.key_none = small(t("ai.key_put"), self._save_key, "primary"), small(t("ai.key_none"), self._no_key)
        self.key_del = small(t("ai.key_del"), self._drop_key)
        self.key_have = Text(face="small", ink="text2")
        box.addWidget(Text(t("ai.key_note"), "small", "text2"))
        box.addWidget(self.key_have)
        box.addLayout(_row(self.site))
        box.addWidget(self.key)
        box.addWidget(self.key_wrong)
        box.addLayout(_row(self.key_put, self.key_none, self.key_del))

    def _make_see(self, box) -> None:
        self.yes, self.no, pair = Text(face="small"), Text(face="small", ink="text2"), QHBoxLayout()
        pair.setSpacing(16)
        for name, words in (("ai.send_yes", self.yes), ("ai.send_no", self.no)):
            side = QVBoxLayout()
            side.setSpacing(4)
            side.addWidget(Text(t(name), "panel"))
            side.addWidget(words)
            side.addStretch(1)
            pair.addLayout(side, 1)
        self.no.setText("\n".join(f"· {t(f'ai.no_{i}')}" for i in range(1, 6)))
        self.paper = _paper(150)
        self.paper.setAccessibleName(t("ai.send_raw"))
        self.raw = Unfold(t("ai.send_raw"), Text(t("ai.raw_note"), "small", "text2"), self.paper, act=self._raw)
        self.changed_note, self.near = Text(face="small", ink="warn"), Text(face="small", ink="good")
        self.agree, self.agree_wrong = QCheckBox(), Text(face="small", ink="bad")
        self.agree.clicked.connect(self._agree)
        box.addWidget(self.changed_note)
        box.addLayout(pair)
        for one in (self.raw, self.near, Text(t("ai.pay"), "note", "text3"), Text(t("ai.keep"), "note", "text3"), self.agree, self.agree_wrong):
            box.addWidget(one)

    def _make_test(self, box) -> None:
        self.try_go, self.try_halt = small(t("ai.test_go"), lambda: mind().try_out(), "primary"), small(t("ai.halt"), lambda: mind().halt())
        self.try_wait, self.try_said = Text(face="small", ink="text2"), Text()
        self.try_fix, self.try_chat = small("", self._fix_try), small(t("ai.chat_only"), lambda: (mind().chat_only(), self.turn(0)))
        for one in (Text(t("ai.test_note"), "small", "text2"), self.try_wait, self.try_said):
            box.addWidget(one)
        box.addLayout(_row(self.try_go, self.try_halt, self.try_fix, self.try_chat))

    def _make_end(self, box) -> None:
        self.start = small(t("ai.start"), self._start, "primary")
        box.addWidget(Text(t("ai.only_advice")))
        box.addLayout(_row(self.start))

    def turn(self, at: int) -> None:
        """回去改第几步，0 是不改了。"""
        self.at = at
        if at == 1:
            self._fill_pick()
        elif at == 4:
            mind().tried = None                                    # 上回试成什么样不算，重新试
        for words in (self.pick_wrong, self.key_wrong, self.agree_wrong):
            words.say("")
        self.sync()

    def _fill_pick(self) -> None:
        kind = mind().saved.get("who")
        put(self.kind, self.kinds.index(kind) if kind in self.kinds else 0)
        self._picked()

    def _picked(self) -> None:
        """换着看哪一家，还没点「就用这家」，什么都没改。"""
        kind = self.kinds[self.kind.currentIndex()]
        one = mind().shop(kind)
        self.url.setText(one.get("url") or "")
        self.model.setText(one.get("model") or "")
        self.pick_wrong.say("")
        self._show_pick()

    def _show_pick(self) -> None:
        kind = self.kinds[self.kind.currentIndex()]
        shop = providers.SHOPS.get(kind)
        self.url_line.setVisible(kind == "own")
        self.model_line.setVisible(shop is None or shop.local or self.model_shown or bool(self.model.text()))
        self.model.setPlaceholderText(t("ai.model_tip") if shop is None else t("ai.model_find") if shop.local else shop.model)
        self.pick_note.say(t("ai.own_note") if shop is None else t("ai.local_note") if shop.local else "" if shop.checked else t("ai.unchecked"))

    def _use(self) -> None:
        kind = self.kinds[self.kind.currentIndex()]
        wrong = mind().choose(kind, self.url.text() if kind == "own" else mind().shop(kind).get("url") or "", self.model.text())
        if wrong:
            self.pick_wrong.say(wrong)
        else:
            self.model_shown = False
            self.turn(0)

    def _save_key(self) -> None:
        wrong = mind().save_key(self.key.text())
        self.key_wrong.say(wrong)
        if not wrong:
            self.key.clear()
            self.turn(0)

    def _no_key(self) -> None:
        mind().put(nokey=True)
        self.turn(0)

    def _drop_key(self) -> None:
        self.key_wrong.say("" if mind().drop_key() else t("ai.cut_left"))
        self.at = 0
        self.sync()

    def _raw(self) -> None:
        if self.raw.on:
            mind().show_raw()
            self.sync()

    def _agree(self, on: bool) -> None:
        name = mind().who.name
        done = consent.agree(KIND, name) if on else consent.withdraw(KIND, name)
        self.agree_wrong.say(t("ai.agree_unsaved") if on and not done else "")
        self.at = 0 if on and done else 3
        self.raw.turn(False)
        mind().check()
        self.sync()

    def _fix_try(self) -> None:
        self._mend(mind().tried.kind)

    def _mend(self, kind: str) -> None:
        """没成，带他去改对应的那一步。"""
        self.model_shown = self.model_shown or kind in (providers.MODEL, providers.FORMAT)
        self.turn(FIX[kind][1])

    def _start(self) -> None:
        self.at = 0
        mind().finish()

    def _done_words(self, m, who) -> tuple:
        """做完的那几步各写什么。"""
        if who is None:
            return ("",) * 5
        name = t("ai.picked", who=_short(who.name), model=who.model) if m.shop().get("model") else who.name
        key = t("ai.key_skip") if m.tail is None else self._key_words(m.tail)
        return name, key, t("ai.agreed"), m.tested().get("text", ""), t("ai.advise")

    @staticmethod
    def _key_words(tail: str) -> str:
        return t("ai.key_saved", last4=tail) if tail else t("ai.key_hidden")

    def _show_setup(self, m, step: int, here: int) -> None:
        who, around = m.who, m.around
        for i, (stage, words) in enumerate(zip(self.stages, self._done_words(m, who)), 1):
            stage.show_as("now" if i == here else "done" if not step or i < step else "later", words)
            stage.redo.setEnabled(m.trying is None)                # 正在试的时候换了口令，试出来的就对不上了
        self.back.setVisible(here != step)                         # 点了「改」又不想改的，回得来
        self.use.setEnabled(m.trying is None and not m.asking())
        self._show_pick()
        if who is None:
            return
        # 贴口令
        self.site.setVisible(bool(who.site))
        self.key_none.setVisible(who.free and m.tail is None)
        self.key_del.setVisible(m.tail is not None)
        self.key_have.say("" if m.tail is None else self._key_words(m.tail))
        # 看清会发什么
        self.yes.say("\n".join(f"· {words}" for words in will_send(around)) if around is not None else t("ai.raw_wait"))
        self.near.say(t("ai.stays_here") if who.local else "")
        self.changed_note.say(t("ai.agree_again") if consent.outdated(KIND, who.name) else "")
        self.agree.setText(t("ai.agree", who=_short(who.name)))
        self.agree.setEnabled(around is not None)                  # 左边还没写出来，不能先打勾
        put(self.agree, m.agreed())
        if self.raw.on:
            _write(self.paper, t("ai.raw_wait") if m.raw is None else m.raw)
        # 试一下
        trying, tried = m.trying, m.tried
        failed = tried is not None and not tried.ok
        self.try_wait.say("" if trying is None else t("ai.halting") if trying.stop.on else t("ai.wait", who=_short(who.name), s=int(time.monotonic() - trying.began)))
        self.try_halt.setVisible(trying is not None and not trying.stop.on)
        self.try_said.say(tried.text if failed and trying is None else "")
        self.try_said.dress(ink="bad")
        fix = FIX.get(tried.kind) if failed else None
        self.try_fix.setVisible(fix is not None and trying is None)
        self.try_fix.setText(t(fix[0]) if fix else "")
        self.try_chat.setVisible(failed and tried.kind == providers.FORMAT and trying is None)
        self.try_go.setVisible(trying is None)
        self.try_go.setText(t("ai.again" if failed else "ai.test_go"))

    # ---- 接好以后 ----
    def _make_chat(self, box) -> None:
        self.on, self.ask = Text(face="line"), Ask()
        self.swap, self.cut = small(t("ai.swap"), lambda: self.turn(1)), small(t("ai.cut"), self._cut)
        self.presets = {key: small(t(f"ai.q_{key}"), lambda key=key: self._preset(key), "tonal") for key in PRESETS}
        ready, self.lacks, self.each = QWidget(), [], Text(face="small", ink="text2")
        flow = FlowLayout(ready, spacing=8)
        for button in self.presets.values():
            flow.addWidget(button)
        # 问之前先选：哪一关，哪个角色练到哪
        self.card = QFrame()
        self.card.setObjectName("card")
        inside = _column(self.card, 12, 10, 12, 12)
        self.first, self.second = choose((), lambda _i: self._show_card()), choose((), lambda _i: None)
        self.first_line, self.second_line = Line("·", self.first, fill=True), Line("·", self.second, fill=True)
        self.explain, self.never = small(t("ai.explain"), self._explain, "primary"), small(t("set.no"), lambda: self._pick_for(""))
        inside.addWidget(self.first_line)
        inside.addWidget(self.second_line)
        inside.addLayout(_row(self.never, self.explain))
        self.trip, self.price, self.reply = Trip(), Ask(), Reply()
        self.reply.fix.clicked.connect(lambda: self._mend(mind().talk.answer.kind))
        self.doing, self.stop = Text(face="small", ink="text2"), Button(t("tray.stop"), "stop", "primary", "small")
        self.stop.setObjectName("stopNow")
        self.stop.clicked.connect(lambda: actions.press_stop())
        self.words, self.send = _field(t("ai.ask_tip")), small("", self._send, "primary")
        self.words.setMaxLength(300)
        self.words.setAccessibleName(t("ai.ask"))
        self.words.returnPressed.connect(self._send)
        self.words.textChanged.connect(lambda _text: self._show_send())
        box.addWidget(self.on)
        box.addLayout(_row(self.swap, self.cut))
        for one in (self.ask, Text(t("ai.ready"), "panel"), self.each, ready, self.card):
            box.addWidget(one)
        for _ in PRESETS:                                          # 用不了的写为什么，能补的给一个按钮。最多四行，造好了一直用
            words, go = Text(face="small", ink="text2"), small(t("ai.read"), lambda: None)
            line = QWidget()
            row = QHBoxLayout(line)
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(words, 1)
            row.addWidget(go)
            line.words, line.go, line.errand = words, go, ""
            go.clicked.connect(lambda _=False, line=line: self.trip.offer(line.errand, line.go))
            self.lacks.append(line)
            box.addWidget(line)
        box.addWidget(self.trip)
        doing = QHBoxLayout()
        doing.addWidget(self.doing, 1)
        doing.addWidget(self.stop)
        box.addLayout(doing)
        box.addWidget(Text(t("ai.ask"), "panel"))
        box.addWidget(self.words)
        box.addLayout(_row(self.send))
        box.addWidget(self.price)
        box.addWidget(self.reply)
        box.addWidget(Text(t("ai.only_advice"), "note", "text3"))

    def _cut(self) -> None:
        def go():
            gone = mind().cut()
            self.turn(1)
            tell(self, t("ai.cut_done" if gone else "ai.cut_left"))
        self.ask.ask(t("ai.cut_ask", who=_short(mind().who.name)), t("ai.cut_yes"), t("set.no"), go, back=self.cut)

    def _preset(self, key: str) -> None:
        """要先选一样的露出那张小卡，不用选的马上就问。"""
        if key in ("team", "plan"):
            self._pick_for(key)
        else:
            self._pick_for("")
            self._consult(t(f"ai.q_{key}"), MAKE[key])

    def _pick_for(self, key: str) -> None:
        self.picking = key
        if key:
            around = mind().around
            self.first_line.name.setText(t(f"ai.{key}_first"))
            self.second_line.name.setText(t(f"ai.{key}_second"))
            for line in (self.first_line, self.second_line):
                line.control.setAccessibleName(line.name.text())
            _offer(self.first, around.stages if key == "team" else around.heroes)
            self._show_card()
            self.first.setFocus()
        self.sync()

    def _show_card(self) -> None:
        around = mind().around
        _offer(self.second, around.stages.get(self.first.currentText(), ()) if self.picking == "team" else [t(f"ai.goal_{goal}") for goal in GOALS])

    def _explain(self) -> None:
        key, first, second = self.picking, self.first.currentText(), self.second.currentText()
        given = (first, second) if key == "team" else (first, GOALS[self.second.currentIndex()])
        about = second if key == "team" else f"{first}，{second}"
        self._pick_for("")
        self._consult(t(f"ai.q_{key}"), lambda: MAKE[key](*given), about)

    def _send(self) -> None:
        words = self.words.text().strip()
        if words and self._consult(t("ai.ask"), lambda: (words, "")):
            self.words.clear()

    def _consult(self, why: str, make, about: str = "") -> bool:
        refused = mind().ask(why, make, about)
        if refused:
            tell(self, t("ai.busy_ask") if refused == "busy" else t("toast.not_ready"))
            return False
        self.sync()
        QTimer.singleShot(0, self, lambda: self.findChild(QScrollArea).ensureWidgetVisible(self.reply, 0, 40))        # 等它排好了再滚过去
        return True

    def _show_send(self) -> None:
        m = mind()
        price = getattr(m.around, "price", None)
        self.send.setText(t("ai.send", cost=price.money) if price is not None else t("ai.send_plain"))
        self.each.say("" if price is None else t("ai.each_blind") if price.blind else t("ai.each", cost=price.money))
        self.send.setEnabled(bool(self.words.text().strip()) and not m.asking())

    def _show_chat(self, m) -> None:
        around, asking, who, talk = m.around, m.asking(), _short(m.who.name), m.talk
        chore = getattr(self.fed.facts, "chore", None)
        self.on.setText(t("ai.on", who=who))
        self.swap.setEnabled(not asking)
        lacks, rows = getattr(around, "lacks", {}), {}
        for key, button in self.presets.items():
            button.setEnabled(around is not None and key not in lacks and not asking)
        for key, lack in lacks.items():
            rows.setdefault(lack, []).append(t(f"ai.q_{key}"))
        reading, count = chore is not None and chore.ok is None, actions.counting() if self.trip.due else 0
        before, self.chore, self.trip.due = self.chore, chore.key if reading else None, bool(count)
        if before is not None and before != self.chore:
            m.check()                                              # 看完一遍了，缺的可能补上了
        for line, (lack, names) in zip(self.lacks, [*rows.items(), *[(None, ())] * len(self.lacks)]):
            line.setVisible(lack is not None)
            if lack is not None:
                line.words.setText(t("ai.lack", names="".join(f"「{name}」" for name in names), why=lack[0]))
                line.errand = lack[1]
                line.go.setVisible(bool(lack[1]))
                line.go.setEnabled(not reading and not count)
                line.go.setAccessibleName(f"{t('ai.read')}：{lack[0]}")
        if not self.trip.isHidden():
            self.trip.look()
        failed = bool(lacks) and chore is not None and chore.ok is False       # 没看成，在原地说为什么
        self.doing.say(t("state.count.say", n=count) if count else t("ai.reading", title=chore.title, said=chore.said) if reading else chore.text if failed else "")
        self.doing.dress(ink="warn" if failed and not count else "text2")
        self.stop.setVisible(reading or bool(count))
        self.card.setVisible(bool(self.picking) and not asking)
        self._show_send()
        if talk is not None and talk.stage == "price" and self.price.isHidden():
            self.price.ask(t("ai.send_big", cost=talk.price.money), t("ai.send_yes_big"), t("set.no"), m.go, m.halt, back=self.words)
        elif talk is None or talk.stage != "price":
            self.price.hide()
        self.reply.setVisible(talk is not None)
        if talk is not None:
            self.reply.show_talk(talk, who)

    def land(self) -> QWidget:
        return (self.words, self.kind, self.key, self.raw.head, self.try_go, self.start)[self.at or mind().step()]

    def draw(self) -> None:
        m = mind()
        step = m.step()
        if self.at == 4 and m.tried is not None and m.tried.ok:
            self.at = 0                                            # 回来重新试的，试成了
            tell(self, m.tried.text)
        if step and self.at > step:
            self.at = 0                                            # 前面有一步不算数了，先去那一步
        here = self.at or step
        self.setup.setVisible(bool(here))
        self.chat.setVisible(not here)
        if here:
            self._show_setup(m, step, here)
        else:
            self._show_chat(m)


# ---- 花了多少 ----
class CostPanel(Piece):
    """这个月、今天花了多少，和两个上限。不知道单价时只写多少字，不编钱数。"""

    def __init__(self):
        super().__init__(gap=6)
        self.big, self.month, self.today = Text(face="number", wrap=False), Text(face="small"), Text(face="small", ink="text2")
        self.by = Text(face="note", ink="text3")
        self.edit, self.priced = small(t("ai.cap_edit"), lambda: self._open("cap")), small("", lambda: self._open("price"))
        self.month_cap = number(0, 0, 999, 5, lambda n: mind().set_cap("month_yuan", int(n)))
        self.day_cap = number(0, 0, 999, 10, lambda n: mind().set_cap("day_times", int(n)))
        for cap, name in ((self.month_cap, t("ai.cap_month")), (self.day_cap, t("ai.cap_day"))):
            for one, more in ((cap.spin_box, ""), (cap.minus_button, t("ai.less")), (cap.plus_button, t("ai.more"))):       # 框架的加减按钮没有名字，读屏念不出来
                one.setAccessibleName("：".join(filter(None, (name, more))))
        self.caps, self.prices = QFrame(), QFrame()
        box = _column(self.caps, 12, 10, 12, 12)
        for line in (Line(t("ai.cap_month"), self.month_cap), Line(t("ai.cap_day"), self.day_cap)):
            box.addWidget(line)
        box.addWidget(Text(t("ai.cap_note"), "small", "text2"))
        box.addLayout(_row(small(t("ai.shut"), lambda: self._open(""))))
        box = _column(self.prices, 12, 10, 12, 12)
        self.sent, self.got, self.wrong = _field("0"), _field("0"), Text(face="small", ink="bad")
        self.drop = small(t("ai.price_drop"), lambda: self._keep(None))
        for line in (Line(t("ai.price_sent"), self.sent, fill=True), Line(t("ai.price_got"), self.got, fill=True), Text(t("ai.price_note"), "small", "text2"), self.wrong):
            box.addWidget(line)
        box.addLayout(_row(small(t("set.no"), lambda: self._open("")), small(t("ai.key_put"), self._save, "primary"), self.drop))
        for card in (self.caps, self.prices):
            card.setObjectName("card")
            card.hide()
        self.box.addWidget(self.big)
        self.box.addWidget(self.month)
        self.box.addWidget(self.today)
        self.box.addWidget(self.by)
        self.box.addLayout(_row(self.edit, self.priced))
        self.box.addWidget(self.caps)
        self.box.addWidget(self.prices)
        self.box.addStretch(1)
        mind().changed.connect(self.sync)
        self.paint_style()

    def _open(self, which: str) -> None:
        self.caps.setVisible(which == "cap")
        self.prices.setVisible(which == "price")
        self.wrong.say("")
        price = mind().shop().get("price") or {}
        self.sent.setText(f"{price['sent']:g}" if price else "")
        self.got.setText(f"{price['got']:g}" if price else "")
        self.sync()

    def _save(self) -> None:
        try:
            sent, got = (float(box.text().strip()) for box in (self.sent, self.got))
        except ValueError:
            self.wrong.say(t("ai.price_wrong"))
            return
        price = ledger.Price(sent, got, f"{datetime.now(BEIJING):%Y-%m-%d}")
        self._keep(dict(sent=sent, got=got, day=price.day)) if price else self.wrong.say(t("ai.price_wrong"))

    def _keep(self, price) -> None:
        mind().put(price=price)
        mind().check()                                             # 按钮上写的钱数要跟着变
        self._open("")

    def showEvent(self, event) -> None:
        mind().count()
        super().showEvent(event)

    def draw(self) -> None:
        m, who = mind(), mind().who
        if m.day and m.day != f"{datetime.now(BEIJING):%Y-%m-%d}":
            m.count()                                              # 过了零点，今天的从头数
        month, today = m.bill or (ledger.Spent(), ledger.Spent())
        cap, times, price = m.book.month_yuan, m.book.day_times, who.price if who is not None else None
        words, blind = month.sent + month.got, month.blind and not month.yuan       # blind：一回都不知道单价，那就只写多少字，不编钱数
        rule = (t("ai.cost_blind") if blind or who is not None and not who.free and not price else "" if who is not None and who.free
                else t("ai.cost_cap_is", cap=f"{cap:g}"))
        if m.trouble or m.bill is None:
            big, line, day = "" if m.trouble else t("ai.cost_read"), m.trouble, ""
        else:
            big = t("ai.cost_none") if month == ledger.Spent() else t("ai.cost_words", n=words) if blind else month.money
            line = (t("ai.cost_since", n=words) if words else "") + (t("ai.cost_part") if month.blind and month.yuan else "") + rule
            day = (t("ai.cost_today", cost=today.money, n=today.times) if today.yuan else t("ai.cost_day", n=today.times)) + t("ai.cost_day_cap", cap=f"{times:g}")
        self.big.say(big)
        self.month.say(line)
        self.month.dress(ink="bad" if m.trouble else "text")
        self.today.say(day)
        date = day_words(price.day, m.day or price.day) if price else ""
        self.by.say(t("ai.cost_by", date=f" {date}" if date[0].isdigit() else date) if price else "")
        self.priced.setVisible(who is not None)
        self.priced.setText(t("ai.price_edit" if price else "ai.price_add"))
        self.drop.setVisible(bool(price))
        show_number(self.month_cap, int(cap))
        show_number(self.day_cap, int(times))
        for button, card in ((self.edit, self.caps), (self.priced, self.prices)):
            button.setEnabled(card.isHidden())


# ---- 发出去过什么 ----
@dataclass(frozen=True)
class Sent:
    """一次提问。来回发了几回，先发生的在前。"""
    id: str
    at: str
    why: str
    who: str
    cost: str
    end: str                           # 没成的原因
    rows: tuple


def talks(rows) -> list:
    """一回一行的原文 → 一次提问一行，新的在前。"""
    found = {}
    for row in rows:
        found.setdefault(row["talk"], []).append(row)
    made = []
    for id, some in found.items():
        some = tuple(reversed(some))
        spent = sum((ledger.Spent(0, *row["use"], row["yuan"] or 0., int(row["yuan"] is None)) for row in some), ledger.Spent())
        cost = spent.text if spent.sent + spent.got else ""        # 对方报错的那种不收钱，一个字都没算
        made.append(Sent(id, some[0]["at"], str(some[0].get("why") or ""), str(some[0].get("who") or ""), cost, str(some[-1].get("end") or ""), some))
    return made


def raw_text(one: Sent, side: str) -> str:
    """一个字没改的原文。side：sent 发出去的、got 收回来的。"""
    return "\n\n".join(f"—— {t('ai.sent_round', n=n)} ——\n{row[side] or t('ai.sent_nothing')}" for n, row in enumerate(one.rows, 1))


def neat_text(one: Sent, side: str) -> str:
    """整理成一段一段的，好读：里面的话一个字不动，只是去掉花括号这些。每一回都带着前面说过的，所以看最后一回就全了。"""
    try:
        if side == "got":
            return "\n\n".join(f"—— {t('ai.sent_round', n=n)} ——\n{_reply_said(row['got'])}" for n, row in enumerate(one.rows, 1))
        body, parts = json.loads(one.rows[-1]["sent"]), []
        for message in body["messages"]:
            role = message["role"]
            parts.append(f"—— {t(f'ai.role_{role}')} ——\n{_said(message)}")
        names = "、".join(_tool_title(tool["function"]["name"]) for tool in body.get("tools") or ())
        return "\n\n".join((*parts, *([t("ai.sent_tools", names=names)] if names else [])))
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        return raw_text(one, side)


def _reply_said(text: str) -> str:
    if not text:
        return t("ai.sent_nothing")
    try:
        return _said(json.loads(text)["choices"][0]["message"])
    except (ValueError, KeyError, TypeError, IndexError):
        return text                                                # 对方报的错，照样给看


def _said(message: dict) -> str:
    calls = [f"{t('ai.role_calls', name=_tool_title(call['function']['name']))}{call['function'].get('arguments') or ''}" for call in message.get("tool_calls") or ()]
    content = message.get("content")
    return "\n".join(filter(None, (content if isinstance(content, str) else json.dumps(content, ensure_ascii=False) if content else "", *calls))) or t("ai.sent_nothing")


def _tool_title(name: str) -> str:
    from src.kibo.channel import tools
    return tools.TOOLS[name].title if name in tools.TOOLS else name


class SentPaint(_Paint):
    """一次提问两行：几点、为了什么；发给谁、多少钱。后面挂「看原文」。"""

    def sizeHint(self, _option, _index) -> QSize:
        return QSize(0, self.TALL)

    def paint(self, painter, option, index) -> None:
        one, rect = index.model().rows[index.row()], option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.under(painter, rect)
        self.back(painter, option)
        body = rect.adjusted(10, 6, -8, -6)
        body.setRight(body.right() - self.tag(painter, body, t("ai.send_raw"), "accent_text"))
        half = body.adjusted(0, 0, 0, -body.height() // 2)
        self.line(painter, half, f"{_day(one.at)}　{one.why}", "body", "text")
        self.line(painter, half.translated(0, half.height()), self.under_line(one), "note", "text2")
        painter.restore()

    @staticmethod
    def under_line(one: Sent) -> str:
        return "，".join(filter(None, (_short(one.who), t("ai.sent_failed", why=one.end) if one.end else "", one.cost)))


class SentPanel(Piece):
    """发出去过什么：一次提问一行，点开看原文，发出去的、收回来的各一半。能全部删掉。"""

    def __init__(self):
        super().__init__()
        self.open_, self.side, self.raw, self._from = None, "sent", False, None
        self.note, self.wipe, self.ask = Text(face="small", ink="text2"), small(t("ai.sent_clear"), self._wipe), Ask()
        paint = SentPaint()
        self.list = List(paint, lambda one: f"{_day(one.at)}，{one.why}，{SentPaint.under_line(one)}", t("ai.sent"))
        paint.setParent(self.list)
        self.list.pressed_row.connect(self._open)
        head = QHBoxLayout()
        head.addWidget(self.note, 1)
        head.addWidget(self.wipe)
        self.front, self.reader = QWidget(), QWidget()
        front, reader = _column(self.front), _column(self.reader)
        front.addLayout(head)
        front.addWidget(self.ask)
        front.addWidget(self.list, 1)
        self.gap = QWidget()
        front.addWidget(self.gap, 1)
        self.back, self.title = small(t("ai.sent_back"), lambda: self._open(None), icon="chevron-left"), Text(face="small", ink="text2")
        self.sides, self.how, self.paper = TabStrip(), Link(), _paper()
        for key, name in (("sent", "ai.sent_out"), ("got", "ai.sent_in")):
            self.sides.add_tab(key, t(name)).setAccessibleName(t(name))
        self.sides.set_current("sent")
        self.sides.current_changed.connect(self._turn)
        self.how.clicked.connect(self._flip)
        self.paper.setAccessibleName(t("ai.send_raw"))
        top = QHBoxLayout()
        top.setSpacing(10)
        top.addWidget(self.back)
        top.addWidget(self.title, 1)
        reader.addLayout(top)
        reader.addLayout(_row(self.sides, self.how))
        reader.addWidget(self.paper, 1)
        self.box.addWidget(self.front, 1)
        self.box.addWidget(self.reader, 1)
        self.rows, self._shown = [], None
        mind().changed.connect(self.sync)
        self.paint_style()

    def css(self) -> str:
        return super().css() + ROWS

    def showEvent(self, event) -> None:
        mind().read_rows()
        super().showEvent(event)

    def _open(self, one) -> None:
        self.open_, self.raw = one, False
        self.sync()
        (self.back if one is not None else self.list).setFocus()

    def _turn(self, side: str) -> None:
        self.side = side
        self.sync()

    def _flip(self) -> None:
        self.raw = not self.raw
        self.sync()

    def _wipe(self) -> None:
        def go():
            tell(self, t("ai.sent_wiped" if mind().book.wipe() else "ai.sent_left"))
            mind().read_rows()                                     # 花了多少照样记着，所以那一块不用重数
            self.sync()
        self.ask.ask(t("ai.sent_ask"), t("ai.sent_clear"), t("set.no"), go, self.sync)
        self.sync()

    def land(self) -> QWidget:
        return next((one for one in (self.wipe, self.back) if one.isVisible()), self)

    def draw(self) -> None:
        rows, one, asking = mind().rows, self.open_, not self.ask.isHidden()       # 问的时候别的都让开，摆得最矮也放得下
        self.front.setVisible(one is None)
        self.reader.setVisible(one is not None)
        if one is not None:
            self.title.setText(f"{_day(one.at)}　{one.why}")
            put(self.sides, self.side)
            self.how.setText(t("ai.sent_neat" if self.raw else "ai.sent_plain"))
            if (shown := (one, self.side, self.raw)) != self._shown:                  # 原文可能有几十万字，不能每一拍都整理一遍
                self._shown = shown
                self.paper.setPlainText((raw_text if self.raw else neat_text)(one, self.side))
            return
        if rows is not self._from:                                 # 又问过、删过才重新整理
            self._from, self.rows = rows, talks(rows or ())
            self.list.show_rows(self.rows)
        shown = bool(self.rows) and not asking
        self.note.say("" if asking else t("ai.raw_wait") if rows is None else t("ai.sent_note") if self.rows else t("ai.sent_none"))
        self.list.setVisible(shown)
        self.gap.setVisible(not shown)
        self.wipe.setVisible(shown)


# ---- 通用 AI 通道 ----
def door():
    """给外面的 AI 用的那扇门（src/ui/ai_door.py）。软件刚打开的几秒里还没有。"""
    from ok import og
    return getattr(getattr(og, "main_window", None), "_kibo_door", None)


def open_now() -> bool:
    """外面的 AI 现在进不进得来。状态条上的「接口开着」要看它。"""
    gate = door()
    return gate is not None and gate.service is not None


def shut() -> None:
    """外面的 AI 一律出去：这条通道，和给编程助手用的老接口。没人再点开之前都不会自己开。"""
    gate = door()
    if gate is not None and gate.service is not None:
        gate.turn(False)
    actions.close_channel()


def python() -> Path | None:
    """客户端要拿哪个 python.exe 把脚本拉起来，核对过在不在。装好的版本是用 pythonw.exe 开的，它说不了话，要旁边那个 python.exe。"""
    here = Path(sys.executable or "python.exe")
    spots = (here.with_name("python.exe"), Path(sys.prefix) / "python.exe", Path(sys.prefix) / "Scripts" / "python.exe",
             ROOT / ".venv" / "Scripts" / "python.exe", ROOT.parent / "python" / "python.exe")
    return next((spot for spot in spots if spot.is_file()), None)


def recipe() -> str:
    """贴进客户端里的那一段。要用的文件不在是空的。"""
    program = python()
    if program is None or not SCRIPT.is_file():
        return ""
    return json.dumps({"mcpServers": {"ok-kibo": {"command": str(program), "args": [str(SCRIPT)]}}}, ensure_ascii=False, indent=2)


def copy(text: str) -> None:
    QGuiApplication.clipboard().setText(text)


class DoorPanel(Piece):
    """开关、谁连着、怎么连、风险勾、停止、刚做了什么。没开的时候只露开关。"""
    CLIENTS = (("claude", "Claude", 5), ("cherry", "Cherry Studio", 4), ("other", "door.other", 3))       # (编号, 叫什么, 几步)

    def __init__(self):
        super().__init__()
        column = self.roll()
        self.switch, self.boot = flip(self._turn), flip(self._boot)
        self.line, self.boot_line = Line(t("door.switch"), self.switch), Line(t("agent.at_start"), self.boot, t("door.boot_note"))
        self.more, self._calls, self.client = QWidget(), None, "claude"
        more = _column(self.more)
        for one in (Text(t("door.note"), "small", "text2"), self.line, self.more, self.boot_line):
            column.addWidget(one)
        column.addStretch(1)
        self.guests = Text(face="small")
        self.danger, self.risk, self.can = Text(t("agent.risk"), "small", "warn"), QCheckBox(t("first.risk_box")), Text(face="small", ink="text2")
        self.risk.clicked.connect(self._tick)
        self.go_risk = small(t("door.route_go"), lambda: self.pressed.emit(Press("", "show_risk")))
        self.stop = Button(t("tray.stop"), "stop", "primary", "small")
        self.stop.setObjectName("stopNow")
        self.stop.clicked.connect(self._stop)
        # 怎么连
        self.which, self.steps = TabStrip(), [Text(face="small") for _ in range(max(count for _key, _name, count in self.CLIENTS))]
        for key, name, _count in self.CLIENTS:
            name = t(name) if name in TEXTS else name
            self.which.add_tab(key, name).setAccessibleName(name)
        self.which.set_current(self.client)
        self.which.current_changed.connect(self._pick)
        self.paper, self.apart, self.missing = _paper(150), _paper(84), Text(face="small", ink="bad")
        self.paper.setAccessibleName(t("door.paper"))
        self.apart.setAccessibleName(t("door.paper_apart"))
        self.copy, self.copy_key, self.new_key = (small(t(name), act) for name, act in (("door.copy", self._copy), ("door.copy_key", self._copy_key), ("door.new_key", self._new_key)))
        self.how = Unfold(t("door.how"), Text(t("door.which"), "small", "text2"), _row(self.which), *self.steps, self.missing, self.paper, self.apart,
                          _row(self.copy, self.copy_key, self.new_key), act=lambda: self.sync())
        self.did = Text(face="small", ink="text2")
        self.done = Unfold(t("agent.did"), self.did, act=lambda: self._show_calls(door()))
        for one in (self.guests, self.how, self.danger, self.risk, self.can):       # 「还没有程序连上来」下面就是怎么连
            more.addWidget(one)
        more.addLayout(_row(self.stop, self.go_risk))
        more.addWidget(self.done)
        self.paint_style()

    def css(self) -> str:
        return super().css() + folds()

    # ---- 点了以后 ----
    def _turn(self, on: bool) -> None:
        gate = door()
        if gate is None:
            tell(self, t("toast.not_ready"))
        elif on:
            gate.turn(True)
        else:
            shut()
        self.sync()

    def _boot(self, on: bool) -> None:
        if (task := find("AIControlTask")) is not None:
            task.config[AUTO] = bool(on)
        self.sync()

    def _tick(self, on: bool) -> None:
        """打勾、收回都和「我同意过的事」里那一条是同一件：收回时跑图那边放 AI 进来的开关也一起关，正在做的停下。"""
        gate, control, route = door(), find("AIControlTask"), find()
        if control is None:
            tell(self, t("toast.not_ready"))
        elif on:
            consent.set_risk(control, True)
        else:
            rides, errand = route is not None and route.config.get(RIDE) is True, getattr(control, "errand", None)
            consent.set_risk(control, False)
            if rides:
                route.config[RIDE] = False
            if going(route) and (rides or gate is not None and gate.led()) or errand is not None and errand.report is None:       # 它开起来的、它能插手的，都停
                actions.stop_all(at_once=True)
                tell(self, t("toast.risk_off"))
            else:
                actions.close_channel()
                tell(self, t("toast.taken_back", name=t("set.consent_ai")))
        self.sync()

    def _stop(self) -> None:
        """反复打奇波已经在收尾的不再叫：再叫一次就是马上放手，世界等级调不回去。外面的 AI 照样关在门外。"""
        if closing := actions.closing_hunt():
            actions.close_channel()
        stopped = closing or actions.stop_all()
        tell(self, t("state.hunt.closing" if actions.closing_hunt() else "door.stopped" if stopped else "door.stopped_none"))
        self.ask(Press("", "game_up"))

    def _pick(self, key: str) -> None:
        self.client = key
        self.sync()

    def _copy(self) -> None:
        copy(self.paper.toPlainText())
        tell(self, t("toast.clipboard"))

    def _copy_key(self) -> None:
        gate = door()
        if (service := getattr(gate, "service", None)) is not None:                    # 点的那一下，它可能刚好自己关了
            copy(f"{service.url}\n{service.token}")
            tell(self, t("toast.clipboard"))

    def _new_key(self) -> None:
        """口令每次开门都换，所以关上再开一次就是新的。"""
        gate = door()
        gate.turn(False)
        mind().later("key", lambda: _wait_shut(gate), lambda _got: gate.turn(True))
        self.sync()

    # ---- 照着现在的样子画 ----
    def draw(self) -> None:
        gate, control, route = door(), find("AIControlTask"), find()
        on, busy = gate is not None and gate.service is not None, gate is not None and gate.turning
        put(self.switch, on or busy and gate.by_hand)
        always = (getattr(control, "config", None) or {}).get(AUTO) is True
        said = ("door.none" if gate is None else "door.busy" if busy else "door.on" if on else "door.failed" if gate.failed
                else "door.idled" if gate.idled else "door.off")
        self.line.tell(t(said) + (t("door.rule") if on and not busy and not always else ""), "bad" if said == "door.failed" else "text2",
                       works=not busy and gate is not None)
        self.more.setVisible(on)
        self.boot_line.setVisible(on or always)
        put(self.boot, always)
        if not on:
            return
        self.guests.say(self._who(gate.visitors()))
        risk, both = consent.risk(control), consent.risk(control) and consent.risk(route)
        put(self.risk, risk)
        self.can.say(t("door.look_only") if not risk else t("door.route_risk") if not both else t("door.desk") if _own_desk() else t("door.can", names=self._can(gate)))
        self.go_risk.setVisible(risk and not both)
        steps = next(count for key, _name, count in self.CLIENTS if key == self.client)
        for i, line in enumerate(self.steps, 1):
            line.say(f"{i}. {t(f'door.{self.client}_{i}')}" if i <= steps else "")
        if self.how.on:
            text, other = recipe(), self.client == "other"
            self.missing.say("" if text else t("door.missing", what="python.exe" if python() is None else SCRIPT.name))
            _write(self.paper, text)
            _write(self.apart, t("door.apart", command=python(), script=SCRIPT) if text else "")
            for one, shown in ((self.paper, text), (self.copy, text), (self.apart, text and other), (self.copy_key, other), (self.new_key, other)):
                one.setVisible(bool(shown))
        self._show_calls(gate)

    @staticmethod
    def _who(guests) -> str:
        """最近来过的写连着；都不在了，写最后一个是多久以前来的。"""
        if not guests:
            return t("door.nobody")
        now = time.monotonic()
        here = [guest for guest in guests if now - guest.last <= GUEST_S]
        if not here:
            return t("door.away", who=_guest(guests[0].who), n=max(1, round((now - guests[0].last) / 60)))
        return "\n".join(t("door.here", who=_guest(guest.who), time=f"{guest.since:%H:%M}") for guest in here[:3])

    @staticmethod
    def _can(gate) -> str:
        from src.kibo.channel.tools import TOOLS
        return "、".join(TOOLS[name].title for name in gate.channel.actions)

    def _show_calls(self, gate) -> None:
        """有人来用过才重读账本。用户自己问 AI 时查的也记在那里，那不是外面来的，不列。"""
        if gate is None or gate.service is None or not self.done.on or gate.calls == self._calls:
            return
        from src.kibo.ai.host import WHO
        self._calls = gate.calls
        lines = [line for line in gate.channel.audit.tell(CALLS * 3).splitlines() if f" {WHO} " not in line]
        self.did.say("\n".join(reversed(lines[-CALLS:])) or t("door.quiet"))


def _wait_shut(gate) -> None:
    for _ in range(100):
        if not gate.turning:
            return
        time.sleep(.05)


def _guest(who: str) -> str:
    """它自己报的名字，什么都可能写。"""
    return " ".join(str(who).split())[:40] or t("door.someone")


# ---- 等你点头的事 ----
def wish(ask) -> str:
    """它想做什么，一句话。"""
    return t(f"nod.do_{ask.tool}") if f"nod.do_{ask.tool}" in TEXTS else ask.title


def _given(ask) -> str:
    """它填了什么：水灵仔，60 分钟。"""
    from src.kibo.channel.tools import TOOLS
    units = {param.name: param.unit for param in TOOLS[ask.tool].params} if ask.tool in TOOLS else {}
    tidy = lambda value: str(int(value) if isinstance(value, float) and value.is_integer() else value)[:LONG]         # 有的模型把 2 填成 2.0
    return "，".join(f"{tidy(value)}{f' {units[key]}' if units.get(key) else ''}" for key, value in ask.args.items() if value not in ("", None, 0) and not isinstance(value, bool))


def _nods_said(asks) -> str:
    return t("nod.alert", what=wish(asks[0])) if len(asks) == 1 else t("nod.alert_many", n=len(asks))


def alerts() -> tuple:
    """给外壳的提醒条：有事等用户点头时有一条，按钮带他去那一块（see_nods）。"""
    gate = door()
    asks = gate.waiting() if gate is not None else ()
    if not asks:
        return ()
    from src.kibo.channel.guard import ASK_S
    who = _guest(gate.askers.get(asks[0].id, ""))
    return (Alert("say", _nods_said(asks), t("nod.alert_line", who=who, n=round(ASK_S / 60)), (Press(t("nod.alert_go"), "see_nods"),)),)


def _book():
    """记着要点头的事的那一本（guard.Asks）。门关着是 None：没有谁能来做了。"""
    gate = door()
    return gate.channel.asks if gate is not None and gate.service is not None else None


class Nod(QFrame):
    """一件等用户点头的事：谁想做什么、会怎样、同意以后管多久。"""

    def __init__(self, ask, book, who: str, answer):
        super().__init__()
        self.ask, self.book, self.agreed = ask, book, False
        self.setObjectName("card")
        from src.kibo.channel import guard, tools
        about, given = f"nod.why_{ask.tool}", _given(ask)
        effect = t(about) if about in TEXTS else tools.TOOLS[ask.tool].about if ask.tool in tools.TOOLS else ""       # 以后新接的动作，先用工具表里那句
        box = _column(self, 12, 10, 12, 12, gap=6)
        self.title = Text(t("nod.wants", who=who, what=wish(ask)), "panel")
        said = (t("nod.given", given=given) if given else "", "text"), (effect, "warn"), (t("nod.first" if ask.rule == guard.FIRST else "nod.once"), "text2")
        self.lines = [Text(words, "small", ink) for words, ink in said if words]
        self.left = Text(face="note", ink="text3")
        self.no, self.yes = small(t("nod.no"), lambda: answer(self, False), name=f"{t('nod.no')}：{wish(ask)}"), small(
            t("nod.yes"), lambda: answer(self, True), "primary", name=f"{t('nod.yes')}：{wish(ask)}")
        for one in (self.title, *self.lines, self.left):
            box.addWidget(one)
        box.addLayout(_row(self.no, self.yes))

    def show_left(self, seconds: float) -> None:
        self.left.setText(t("nod.said_yes") if self.agreed else t("nod.left", n=max(1, ceil(seconds / 60))))
        self.no.setText(t("set.consent_off") if self.agreed else t("nod.no"))
        self.yes.setVisible(not self.agreed)


class NodPanel(Piece):
    """外面的 AI 想做、要用户亲手点头的事。没点就过期的，照 guard.Asks 自己的来。能单独拿出去放在旁边。"""

    def __init__(self):
        super().__init__()
        column = self.roll()
        self.none, self.cards, self.settled = Text(face="small", ink="text2"), [], actions.Settled()
        self.list = _column(host := QWidget(), gap=10)
        for one in (self.none, host):
            column.addWidget(one)
        column.addStretch(1)
        self.paint_style()

    def look_here(self) -> None:
        """带用户来看的时候叫：键盘停在「不同意」上，按回车不会误点。"""
        self.sync()
        if self.cards:
            self.cards[0].no.setFocus()

    def _answer(self, card: Nod, yes: bool) -> None:
        if not self.settled:                                       # 上面那件刚没了、下面的补上来，这一下是冲着原来那件去的
            return
        book = _book()
        if book is not card.book or not (book.approve if yes else book.refuse)(card.ask.id):
            tell(self, t("nod.late"))
            self._drop(card)
        elif yes:
            card.agreed = True
        else:
            tell(self, t("nod.refused"))
            self._drop(card)
        self.sync()

    def _drop(self, card: Nod) -> None:
        self.cards.remove(card)
        card.hide()
        card.deleteLater()

    def draw(self) -> None:
        """一张卡管一件事，认的是那件事本身，不认编号：通道关了再开，编号从头数，不能让旧卡片替新的事点头。"""
        from src.kibo.channel.guard import ASK_S
        gate, book = door(), _book()
        asks = book.waiting() if book is not None else []
        for card in [*self.cards]:
            if not (book is not None and gate.holds(card.ask) if card.agreed else any(ask is card.ask for ask in asks)):
                self._drop(card)
        for ask in asks:
            card = next((card for card in self.cards if card.ask is ask), None)
            if card is None:
                self.cards.append(card := Nod(ask, book, _guest(gate.askers.get(ask.id, "")), self._answer))
                self.list.addWidget(card)
        for card in self.cards:
            card.show_left(card.ask.at + ASK_S - time.time())
        self.settled.show(tuple(self.cards) or None)
        self.none.say("" if self.cards else t("nod.shut" if book is None else "nod.none"))
