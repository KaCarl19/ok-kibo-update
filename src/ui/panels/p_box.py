"""仓库家园页的两块：整理仓库、家园分工。约定见 docs/spec/ui-box.md。

上半截是算的：读清单、分类、出单子，家园怎么摆、先做什么后做什么。只算不画，在后台叫。规则在 src/kibo/petbox/，派法在 src/kibo/home/。
下半截是界面。列表一行一行现画，一两千只也只画看得见的那几行。这里不按任何键：要去游戏里看，交代给 AIControlTask.run_errand。
整理仓库、家园分工都能让软件照单子做（试验，默认收着）。怎么点由 petbox/hands.py、home/dispatch.py 和作业管，这里只摊开单子、等人点头。
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
import logging
from pathlib import Path
import re
import sqlite3
from threading import Thread
import time
import weakref

from PySide6.QtCore import QEvent, QObject, QRect, QRectF, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import QBoxLayout, QCheckBox, QFrame, QHBoxLayout, QLineEdit, QListView, QPushButton, QSizePolicy, QStyle, QVBoxLayout, QWidget
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.layout import FlowLayout
from shiboken6 import isValid

from src.kibo import account, consent, data_pack, petbox
from src.kibo.petbox import data as pets, plan as sheets, rules, store
from src.kibo.records import BEIJING
from src.kibo.run_index import day_of
from src.ui import actions, look
from src.ui.layout_store import JsonFile
from src.ui.panels import Button, Link, Text
from src.ui.panels.bench import Panel
from src.ui.panels.p_auto import flying, number, show_number
from src.ui.panels.p_found import List, ROWS, _font, _Paint, day_words
from src.ui.panels.p_home import Choice
from src.ui.panels.p_set import Ask, Line, Setting, choose, find, flip, put, small, tell
from src.ui.panels.tray import mark
from src.ui.texts import t
from src.ui.ui_state import Button as Press

ROOMS, PER_ROOM = 20, 30               # 一共几间小屋、一间几格，和 petbox/read.py 的一样。那边要认画面，导入得慢，不为两个数去导入它
BANDS = ((1, 20), (21, 40), (41, 60), (61, 80), (81, 999))       # 按等级挑的几档
HANDS = ("lock", "release")            # 照着自己做的两张单子
DO = "warehouse_do"                    # 照单子上锁、放生的那件作业
SECONDS_LOCK, SECONDS_LET = 12, 30     # 一只大约几秒，都是估的，没有实测
SEND, SWAP = "home_dispatch", "home_swap"                 # 照单子派驻家园的两件作业：一座一座精确派驻（旧），在家园中枢里撤一只补一只（现在用的）
LOCK_ON, SEND_ON = True, False         # 软件自己动手锁（放）、派驻的入口露不露，各开各的。锁：主人 2026-12-25「要一起放」，主号上锁过三只又解开。派驻没在真游戏里试过，先不给。放生另外还要 petbox.hands.PROVEN
LOCK_FEW = 10                          # 上锁单一摊开先勾几只：一两分钟一批，锁错了也好找。要多锁的点「全勾上」
FIRST = {rules.CHECK: lambda one: (len(one.dim), one.spot), rules.RELEASE: lambda one: (one.grade, one.aptitude, one.level, one.pet)}      # 软件排的先后，别的按在哪排
ORDERS = {"place": lambda one: one.spot, "kind": lambda one: (one.kin, -one.grade, one.spot),
          "level": lambda one: (-one.level, one.spot), "grade": lambda one: (-one.grade, -one.aptitude, one.spot),
          "special": lambda one: (not one.special, one.spot)}
logger = logging.getLogger(__name__)


# ---- 仓库 ----
@dataclass(frozen=True)
class Kibo:
    """清单上的一只。要写的字都拼好了，画的时候不用再算。没看清的数是 0。"""
    id: str                            # 列表按它认
    pet: int
    group: str                         # rules 的四类
    name: str                          # 起过名字的后面写着是哪一种
    kind: str
    about: str                         # 12 级，评分 B，充满潜力
    place: str                         # 第 3 间第 4 格
    spot: tuple
    why: tuple                         # 为什么这么分，一条一句，至少一条
    dim: tuple = ()                    # 要紧的里面没看清的是哪几样，不拦着放的（rules.MAYBE）不算
    more: tuple = ()                   # 点开以后多写的：因子、会干的活
    special: str | None = ""           # 特殊的是哪一种，普通的是空的，没认过是 None
    unseen: str = ""                   # 能放的里面，有几样没看过：一句话，放之前要看得见
    pinned: bool = False               # 标了别动
    doubt: bool = False                # 说不准是不是标过的那只，要人看一眼
    element: str = ""
    kin: tuple = (0, 0, 0)             # 哪一系、长到第几步、哪一种：同一系的排在一起
    level: int = 0
    grade: int = 0
    aptitude: int = 0


@dataclass(frozen=True)
class Box:
    """仓库现在的样子。state：nodata 这台电脑没有奇波资料，never 没看过，broken 清单坏了，newer 是更新的软件写的，
    failed 清单好好的、这会儿没读出来，ready 能看。"""
    state: str
    rows: tuple = ()
    counts: dict = field(default_factory=dict)       # 每一类几只
    kinds: dict = field(default_factory=dict)        # 能按什么挑：element、band、special → ((值, 几只), …)
    boxes: tuple = ()                  # ((第几间, 什么时候看的), …)
    at: float = 0.                     # 最近一次看的时刻
    lost: tuple = ()                   # 标过、改过却没找到的：((编号, 叫什么, 原来在哪), …)
    sheets: dict = field(default_factory=dict)       # lock、release → 单子上是哪几只
    note: str = ""                     # 放生单子为什么是空的；不空的时候，是放之前要留意什么
    rare: str = ""                     # 特殊的有几只、各是哪种，一句话
    left: int = 0                      # 也能放、这张单子排不上的有几只
    most: int = 0                      # 连这张在内，今天一共还能放几只
    today: int = 0                     # 今天已经放了几只
    settings: dict = field(default_factory=dict)
    blind: tuple = ()                  # 一只都没看清过的是哪几样
    icons: bool = True                 # 有没有认奇波用的小图，没有就不用去看了
    unsaved: bool = False              # 刚点的没存进去
    shown: int | None = None           # 二十间都看全时数出来一共几只，没看全是 None
    stamp: int = field(default=0, compare=False)     # 读的是文件哪个时候的
    plans: dict = field(default_factory=dict, compare=False)       # 交给软件的只从这两张里挑
    past: str = ""                     # 软件上一回做了几只

    @property
    def whole(self) -> bool:
        """一只都没漏。"""
        return self.shown == len(self.rows)


def rooms(text: str) -> str:
    """算的那边写「第 3 屋」，界面上一律叫「第 3 间」。"""
    return re.sub(r"第 (\d+) 屋", r"第 \1 间", text)


class _Easy(tuple):
    """一个一个拿的时候，连着算了 20 毫秒就歇 8 毫秒，够界面画完一帧。后台一口气算完两千只的话，正在滚的那一帧要等一两百毫秒。"""

    def __iter__(self):
        since = time.perf_counter()
        for one in super().__iter__():
            if time.perf_counter() - since > .02:
                time.sleep(.008)
                since = time.perf_counter()
            yield one


def look_in(path, root=None, writes=(), *, ticked=None, now=None) -> Box:
    """先把用户刚点的几样写进清单，再整个读出来分好。两千只要四五百毫秒，在后台叫。

    writes 是 [(store.Store 的方法名, 参数), …]。ticked 是照单子自己放掉的：{编号: 什么时候勾的}。"""
    path, root, now = Path(path), Path(pets.ROOT if root is None else root), time.time() if now is None else now
    facts = pets.load(root)
    unsaved = bool(writes) and not _write(path, facts, writes)
    stamp = changed_at(path)                           # 先记时间再读。读的时候文件又变了，下一拍就看得出来
    return replace(_sorted_box(path, facts, ticked or {}, now, root), icons=any(root.glob("*/petbox_icons.npz")), unsaved=unsaved, stamp=stamp)


def _sorted_box(path, facts, ticked, now, root) -> Box:
    try:
        got = _peek(path, facts, lambda book: (book.snapshot(now), book.settings()))
    except store.StoreError:
        return Box("newer")
    except sqlite3.OperationalError:                   # 多半是别处正在写。清单没坏，不能叫人收起来
        logger.warning("本机的奇波清单这会儿读不了", exc_info=True)
        return Box("failed")
    except (sqlite3.Error, ValueError):
        logger.warning("本机的奇波清单坏了", exc_info=True)
        return Box("broken")
    snap, settings = got or (store.Snapshot(()), None)
    settings = rules.tidy(settings)
    if not facts.version or not snap.boxes:
        return Box("never" if facts.version else "nodata", settings=settings)
    here = {pet.id for pet in snap.pets}
    gone = sum(pet not in here and store.game_day(at) == store.game_day(now) for pet, at in ticked.items())
    snap = replace(snap, released=snap.released + gone, pets=_Easy(snap.pets))
    needs = _home_first(path, root, snap, now)
    sorted_out = _Easy(rules.sort_out(snap, facts, settings, needs, now))
    rows, made = tuple(_kibo(one, facts) for one in sorted_out), sheets.draw_up(sorted_out, snap, facts, settings, now, HANDS, needs)
    return Box("ready", rows, dict(Counter(one.group for one in rows)), _kinds(rows), tuple(sorted(snap.boxes.items())), max(snap.boxes.values()),
               lost=tuple((pet.id, _name(pet, facts), rooms(pet.where)) for pet in snap.lost),
               sheets={op: tuple(item.pet for item in made[op].items) for op in HANDS}, note=rooms(made["release"].note), left=made["release"].left,
               most=sheets.today(made["release"], snap, settings),
               plans={op: made[op] for op in HANDS}, past=_past(path),
               today=snap.released, settings=settings, shown=snap.shown, rare=store.rare(snap.pets),
               blind=tuple(rule.label for name, rule in store.FIELDS.items() if name not in rules.MAYBE and snap.pets and not any(pet.cell(name).clear for pet in snap.pets)))


def _home_first(path, root, snap, now) -> rules.Needs:
    """家园换好了没有，哪几只先留着：没换好就出不了放生的单子。「家园分工」劝换谁，这里就等换了谁。"""
    from src.kibo.channel import work
    return sheets.home_first(work.saved_home(path.parents[1] / "home" / HomeworkPanel.PATH.name), snap, root, now)


def _past(path) -> str:
    from src.kibo.petbox import hands               # 连同认画面的代码一起导入，只在后台做
    return hands.story(Path(path).with_name(hands.NOTES.name))


def chosen(plan, pets) -> sheets.Plan:
    """只从原单里减，不改次序，也不重排今天的名额。"""
    items = tuple(item for item in plan.items if item.pet in pets)
    return replace(plan, items=items, count=len(items))


def _peek(path, facts, look):
    """抄一份进内存再看。直接用 Store 打开会建表、会动文件的时间，软件就以为清单又变了。没有清单是 None。"""
    if not path.is_file():
        return None
    with closing(store.Store(":memory:", facts)) as book, closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as file:
        file.backup(book.db)
        if book.db.execute("PRAGMA user_version").fetchone()[0] > store.SCHEMA:
            raise store.StoreError("更新的软件写的")
        return look(book) if book.db.execute("SELECT 1 FROM sqlite_master WHERE name = 'pets'").fetchone() else None


def _write(path, facts, writes) -> bool:
    """一样一样写，全存上了返回 True。那一只刚好不在了（软件正好重读完）不算没存上。"""
    try:
        with closing(store.Store(path, facts)) as book:
            for name, args in writes:
                try:
                    getattr(book, name)(*args)
                except (KeyError, ValueError):
                    logger.info("这一只已经不在清单里了：%s", name)
        return True
    except (store.StoreError, sqlite3.Error, OSError):
        logger.warning("奇波清单没存上", exc_info=True)
        return False


def set_aside(path) -> Path:
    """坏的清单收到一边，不删。再去看一遍就有新的。"""
    path = Path(path)
    kept = path.with_name(f"{path.stem}.broken-{time.strftime('%Y%m%d-%H%M%S')}{path.suffix}")
    path.replace(kept)
    return kept


def _name(pet, facts) -> str:
    kind, own = pet.words("species", facts) if pet.known("species") is not None else "", pet.known("nickname")
    return f"{own}（{kind}）" if own and kind else own or kind or t("box.unknown")


def _special(pet) -> str | None:
    """特殊的是哪一种，普通的是空的，没认过是 None。把握不够的，是在一张单子上看到了、别的单子没看全：一定特殊，只是说不准还带不带别的。"""
    cell = pet.cell("special")
    if not cell.value:
        return "" if cell.clear else None
    return store.SPECIALS[cell.value] if cell.clear else t("box.half", kind=store.SPECIALS[cell.value])


def _kibo(verdict, facts) -> Kibo:
    pet = verdict.pet
    species = facts.species(pet.known("species"))
    said = [t("box.grade", grade=words) if name == "grade" else words for name in ("level", "grade", "aptitude") if pet.known(name) is not None
            and (words := pet.words(name, facts))]
    more = [t("box.about", name=store.FIELDS[name].label, value=pet.words(name, facts)) for name in ("factors", "labour", "talents") if pet.known(name)]
    return Kibo(str(pet.id), pet.id, verdict.group, _name(pet, facts), pet.words("species", facts) if pet.known("species") is not None else "",
                "，".join(said), rooms(pet.where), (pet.box, pet.slot), tuple(rooms(why) for why in verdict.reasons),
                tuple(rule.label for name, rule in store.FIELDS.items() if name not in rules.MAYBE and not pet.cell(name).clear), tuple(more),
                _special(pet), rules.unseen(verdict.look) if verdict.group == rules.RELEASE else "", pet.pinned, bool(pet.doubt),
                facts.label("element", species.element) if species else "", (species.line, species.stage, species.id) if species else (0, 0, 0),
                pet.known("level") or 0, pet.known("grade") or 0, pet.known("aptitude") or 0)


def _kinds(rows) -> dict:
    """能按什么挑，每样几只。属性多的在前，等级从低到高、没看清的在最后。"""
    levels = Counter(next((band for band in BANDS if band[0] <= one.level <= band[1]), (0, 0)) for one in rows)
    special = Counter("dim" if one.special is None else "yes" if one.special else "no" for one in rows)
    return {"element": tuple(Counter(one.element for one in rows if one.element).most_common()),
            "band": tuple((band, levels[band]) for band in (*BANDS, (0, 0)) if levels[band]), "special": tuple((kind, special[kind]) for kind in ("yes", "no", "dim") if special[kind])}


def sift(rows, group="", word="", element="", band=None, special="", order="") -> list:
    """挑出来排好。band 是 (几级, 到几级)，(0, 0) 是没看清几级的；special 是 yes、no、dim（没看清）；order 是 ORDERS 里的，空的是软件排的先后。"""
    word = word.strip()
    kinds = {"yes": bool, "no": lambda value: value == "", "dim": lambda value: value is None}
    found = [one for one in rows if (not group or one.group == group) and (not word or word in one.name) and (not element or one.element == element)
             and (band is None or band[0] <= one.level <= band[1]) and (not special or kinds[special](one.special))]
    return sorted(found, key=ORDERS.get(order) or FIRST.get(group) or ORDERS["place"])


# ---- 家园 ----
@dataclass(frozen=True)
class Place:
    """单子上的一条：哪座建筑换谁，或者照着做的一步。lines 是 ((写什么, 字号, 颜色), …)。"""
    id: str
    title: str
    lines: tuple = ()
    on: bool = True
    mark: str | None = None            # 左边写什么：第几个、OK 是做好了、空着。None 是能打的勾


@dataclass(frozen=True)
class Way:
    """一套摆法。"""
    count: int                         # 要改几处，勾掉的不算
    rows: tuple                        # Place，勾掉的也留在上面
    todo: tuple                        # 照着做的一步一步，也是 Place
    total: str                         # 一天一共多出什么
    share: float                       # 拿到了最好那套的几成好处
    card: object = None                # 交给软件派的那一张，dispatch.Offer


@dataclass(frozen=True)
class Work:
    """家园现在的样子，和两套摆法。state：nodata 这台电脑没有家园资料，never 没看过，broken 看到的对不上，ready 能排。"""
    state: str
    at: str = ""                       # 什么时候看的，北京时间
    buildings: int = 0
    pets: int = 0
    stray: int = 0                     # 中枢里没弄清在哪座干活的有几只
    anyone: bool = True                # 有没有能派的
    ways: dict = field(default_factory=dict)         # small 改动少的、best 最好的
    missing: tuple = ()                # 没看清、没看到的，一条一句
    guesses: tuple = ()                # 靠估的，一条一句
    icons: bool = True
    home: object = field(default=None, compare=False)      # model.Home，重排的时候用
    plans: object = field(default=None, compare=False)     # 一处都没勾掉时排出来的，assign.Plans
    past: str = ""                     # 软件上一回换到哪了，没换过是空的
    back: object = None                # 上一回换过的怎么换回去，也是 dispatch.Offer
    hole: str = ""                     # 上一回撤了一只没见到补上：空着谁的位置，要他自己补


SPOT = r"(?:第 \d+ 间小屋第 \d+ 行第 \d+ 只|中枢第 \d+ 只)"


def arrange(path, root=None, skip=()) -> Work:
    """读上次看到的家园，排两套摆法。几十毫秒，在后台叫。skip 是用户勾掉的那几处。"""
    from src.kibo.home import assign, by_hand, data as homes, model, read
    root = Path(homes.ROOT if root is None else root)
    icons = any(root.glob(f"*/{read.ICONS}"))
    try:
        data = homes.load(lambda: homes.from_file(root))
    except homes.NoHomeData:
        logger.info("这台电脑上没有家园资料", exc_info=True)
        return Work("nodata", icons=icons)
    try:
        if (seen := by_hand.saved(path)) is None:
            return Work("never", icons=icons)
        home = model.read_home(seen.home, data)
    except (by_hand.Broken, model.BadHome):
        logger.warning("上次看到的家园对不上", exc_info=True)
        return Work("broken", icons=icons)
    plans = assign.plan(home)
    work = Work("ready", seen.at, len(home.buildings), len(home.pets), sum(pet.busy == read.ELSEWHERE for pet in home.pets.values()),
                bool(plans.best.layout), missing=tuple(map(_shorter, seen.missing)), guesses=(*plans.best.report.guesses, *plans.notes), icons=icons,
                home=home, plans=plans)
    return again(work, skip, path)


def again(work, skip, path) -> Work:
    """勾掉了几处，照剩下的重排。勾掉的那几处照现在的样子不动。"""
    from src.kibo.home import assign, by_hand, dispatch
    home, moves = by_hand.leave(work.home, skip) if skip else work.home, Path(path).with_name(dispatch.MOVES.name)
    plans = assign.plan(home) if skip else work.plans
    return replace(work, ways={name: _way(name, plans, work.plans, home, set(skip)) for name in ("small", "best")}, past=dispatch.story(moves), back=dispatch.undo(moves))


def _way(name, plans, first, home, skip) -> Way:
    from src.kibo.home import by_hand, dispatch
    chosen = getattr(plans, name)
    changes, gains = {change.post.id: change for change in chosen.changes}, by_hand.gains(plans.now, chosen)
    wanted = {change.post.id: change for plan in (first.best, getattr(first, name)) for change in plan.changes}
    rows, told = [], set()
    for post in home.posts:
        if post.id in skip:
            rows.append(_left(post, home, wanted.get(post.id)))
        elif post.id in changes:                       # 一座有好几个岗位的，多多少只写在头一条上
            gain = None if post.building.id in told else gains.get(post.building.id)
            told.add(post.building.id)
            rows.append(_change(changes[post.id], home, gain))
    rise = plans.best.score - plans.now.score
    return Way(len(changes), tuple(rows), tuple(_step(step, home) for step in by_hand.steps(chosen, home)), total_words(gains),
               (chosen.score - plans.now.score) / rise if rise > 0 else 1., dispatch.offer(chosen, home))


OK = "ok"                              # Place.mark：软件替他换好了


def sheet(card, went=()) -> tuple:
    """交给软件派的那一张，一处一条：软件换的照先后编了号，要他自己来的跟在后面、写着为什么。went 是做完以后每一处怎么样了（作业的 report.value）。"""
    from src.kibo.home import dispatch
    ends = {dispatch.DONE: ("homework.s_done", "good"), dispatch.THERE: ("homework.s_there", "good"), dispatch.KEPT: ("homework.s_kept", "warn"),
            dispatch.HOT: ("homework.s_hot", "warn"), dispatch.WAIT: ("homework.s_wait", "text2")}
    found = []
    for i, move in enumerate(card.moves):
        end = went[i] if went else {"state": ""}
        into, out = (one and t("homework.who", name=one.name, jobs=t("homework.job", job=move.labor_name, score=one.score)) for one in (move.into, move.out))
        was = t("homework.s_was" if went else "homework.was", who=out) if out else t("homework.s_was_none" if went else "homework.was_none")
        lines = [(t("homework.to" if out else "homework.send", who=into, where=move.into.id), "small", "text"), (was, "note", "text2")]
        if went:                                               # 先说原来是谁，再说换成谁，最后说怎么样了：「它」指的才是换上去的那只
            words, ink = ends[end["state"]]
            lines = [*reversed(lines), (t(words, why=end["why"]), "small", ink)]
        found.append(Place(f"move:{i}", move.building, tuple(lines), mark=OK if end["state"] in (dispatch.DONE, dispatch.THERE) else str(i + 1)))
    return (*found, *_left_to_him(card))


def _left_to_him(card):
    """单子上要他自己来的几条，跟在最后。"""
    for i, text in enumerate(card.left):
        place, _, what = text.partition("：")
        what = "。".join(part for part in what.split("。") if "%" not in part)       # 那边写着「用时一共减少 7%」，这里不写百分比
        yield Place(f"left:{i}", place, ((t("homework.s_own"), "small", "warn"), (what, "note", "text2")), mark="")


def line_up(path, root=None, skip=()) -> Work:
    """读上次看到的家园中枢，排该换谁。在后台叫。skip 是用户勾掉的那几条。"""
    from src.kibo.channel import work
    from src.kibo.home import crew, data as homes, dispatch, read
    root, skip = Path(homes.ROOT if root is None else root), set(skip)
    icons, moves = any(root.glob(f"*/{read.ICONS}")), Path(path).with_name(crew.MOVES.name)
    try:
        data = homes.load(lambda: homes.from_file(root))
        saved = crew.load(path)
        if saved is None:
            return Work("never", icons=icons)
        with suppress(store.StoreError, sqlite3.Error, OSError, ValueError):       # 看完家园以后才标「别动」的也算。读不出来就照看的时候那一份。只看不写：动了清单的时间，两块都要重读
            saved.kept = _peek(Path(path).parents[1] / "petbox" / store.PATH.name, pets.NOTHING, lambda book: crew.kept(book.snapshot().pets)) or []
        swaps, notes = crew.choose(saved, data, skip)
        crossed = [next((one for one in crew.choose(saved, data, skip - {id})[0] if one.id == id), None) for id in sorted(skip)]        # 勾掉的写着勾回来会换谁
    except homes.NoHomeData:
        logger.info("这台电脑上没有家园资料", exc_info=True)
        return Work("nodata", icons=icons)
    except (crew.Broken, LookupError, TypeError, StopIteration):
        logger.warning("上次看到的家园中枢对不上", exc_info=True)
        return Work("broken", icons=icons)
    rows = [_swap(one) for one in swaps] + [_swap(one, on=False) for one in crossed if one]
    todo = tuple(place for one in swaps for place in (
        Place(f"out:{one.id}", t("homework.c_out", name=one.out.name), ((t("homework.c_out_at", where=one.out.id, who=_job(one, one.out)), "note", "text2"),), on=False),
        Place(f"in:{one.id}", t("homework.c_in", name=one.into.name), ((t("homework.c_in_at", job=one.labor_name, who=_job(one, one.into)), "note", "text2"),), on=False)))
    way = Way(len(swaps), tuple(rows), todo, "", 1., dispatch.Offer(tuple(swaps)))
    houses = sum(data.buildings[key].kind not in ("耕作", "牧场") for key, *_ in saved.places)
    hole = crew.hole(saved, moves)
    return Work("ready", saved.at, houses, saved.used, ways={"small": way, "best": way}, missing=tuple(notes), guesses=(t("homework.c_guess"), t("homework.c_guess_talent")),
                icons=icons, past=crew.story(moves), back=crew.undo(moves, hole), hole=hole)


def _job(swap, one) -> str:
    return t("homework.job", job=swap.labor_name, score=one.at(swap.labor)[0])


def _swap(one, on=True, mark=None, end=()) -> Place:
    return Place(one.id, one.building, ((one.why, "small", "text" if on else "text2"), *end), on=on, mark=mark)


def swap_sheet(card, went=()) -> tuple:
    """在中枢里换的那一张，一只一条，照先后编了号。went 是做完以后每一只怎么样了。"""
    from src.kibo.home import dispatch
    ends = {dispatch.DONE: ("homework.s_done", "good"), dispatch.KEPT: ("homework.s_kept", "warn"), dispatch.HOT: ("homework.c_hot", "warn"), dispatch.WAIT: ("homework.s_wait", "text2")}
    found = []
    for i, move in enumerate(card.moves):
        end = went[i] if went else None
        words, ink = ends[end["state"]] if end else ("", "")
        found.append(_swap(move, mark=OK if end and end["state"] == dispatch.DONE else str(i + 1), end=((t(words, why=end["why"]), "small", ink),) if end else ()))
    return (*found, *_left_to_him(card))


def _where(post, home) -> str:
    several = sum(other.building.id == post.building.id for other in home.posts) > 1
    return t("homework.post", place=post.building.id, role=post.role) if several else post.building.id


def _who(pet, home, post=None) -> str:
    """「毛团（砍树 70 分）」。给了岗位就只写那里用得上的那一样，不然会的都写上，照着找的时候好认。"""
    jobs = sorted((job for job in pet.labors if post is None or job in post.labors), key=pet.labors.get, reverse=True)[:1 if post else None]
    said = "、".join(t("homework.job", job=home.data.labors[job], score=pet.labors[job]) for job in jobs)
    return t("homework.who", name=pet.name, jobs=said) if said else pet.name


def _change(change, home, gain) -> Place:
    post, before, after = change.post, change.before, change.after
    new = t("homework.empty") if after is None else t("homework.to" if before else "homework.send", who=_who(after, home, post), where=after.id)
    old = t("homework.was", who=_who(before, home, post)) if before else t("homework.was_none")
    more = gain_words(gain, post.role) if gain else ""
    less = gain is not None and (gain.faster < 1 and not gain.idle)
    return Place(post.id, _where(post, home), ((new, "small", "text"), (old, "note", "text2"), *(((more, "small", "text2" if less else "good"),) if more else ())))


def _left(post, home, wanted) -> Place:
    """用户勾掉的那一处。"""
    now = home.pets.get(home.now.get(post.id))
    lines = [(t("homework.stay", who=_who(now, home, post)) if now else t("homework.stay_none"), "small", "text2")]
    if wanted is not None:
        lines.append((t("homework.would", who=_who(wanted.after, home, post)) if wanted.after else t("homework.would_none"), "note", "text3"))
    return Place(post.id, _where(post, home), tuple(lines), on=False)


def _step(step, home) -> Place:
    if step.do in ("out", "in"):
        title, line = t(f"homework.h_{step.do}", who=_who(step.pet, home)), t("homework.h_at", where=step.pet.id)
    elif step.do == "clear":
        title, line = t("homework.h_clear", place=_where(step.post, home), who=_who(step.before, home, step.post)), ""
    else:
        title = t("homework.h_put" if step.before else "homework.h_send", place=_where(step.post, home), who=_who(step.pet, home, step.post))
        line = t("homework.was", who=_who(step.before, home, step.post)) if step.before else t("homework.was_none")
    return Place(step.id, title, ((line, "note", "text2"),) if line else (), on=False)


def _things(items, most: int = 3) -> str:
    """「127 个风铜矿、63 个尘石」。"""
    return "、".join(t("homework.thing", n=count, item=item) for item, count in items[:most])


def _rounded(items) -> tuple:
    """多出来的、少掉的，都凑成整个的；不到一个的不写。"""
    whole = [(item, round(count)) for item, count in items]
    return [one for one in whole if one[1] > 0], [(item, -count) for item, count in whole if count < 0]


def gain_words(gain, role: str) -> str:
    """这一座多多少，说人话，不写百分之几。gain 是 home.by_hand.Gain。"""
    if gain.items:
        more, less = _rounded(gain.items)
        if more:
            things = _things(more) if len(more) <= 3 else t("homework.more_of", things=_things(more, 2), n=len(more))
            return t("homework.wakes" if gain.idle else "homework.more", things=things)
        return t("homework.less", things=_things(less)) if less else t("homework.little")
    if gain.seconds and gain.seconds[0] != gain.seconds[1]:
        return t("homework.seconds", a=f"{gain.seconds[0]:g}", b=f"{gain.seconds[1]:g}")
    if (count := round(10 * gain.faster)) > 10:
        return t("homework.hatch" if role == "孵化" else "homework.faster", n=count)
    return t("homework.bit") if gain.faster > 1 else t("homework.slower") if gain.faster < 1 else ""


def total_words(gains) -> str:
    """一天一共多出什么。做东西的建筑数不出几个，只说有几座会快。"""
    from src.kibo.home import by_hand
    more, less = _rounded(by_hand.together(gains))
    quick = sum(not gain.items and gain.faster > 1 for gain in gains.values())
    fast = t("homework.total_fast", n=quick) if quick else ""
    if not more:
        return t("homework.total_plain", fast=fast) if fast else ""
    things = _things(more)
    if len(more) > 3:
        things = t("homework.total_more", things=things, n=len(more) - 3)
    if less:
        things = t("homework.total_less", things=things, less=_things(less))
    total = t("homework.total", things=things)
    return t("homework.total_both", total=total, fast=fast) if fast else total


def _shorter(text: str) -> str:
    """没看清的位置有时一口气列二三十处，只写前三处。"""
    found = re.match(rf"({SPOT}(?:、{SPOT})*)(.+)$", text)
    places = found[1].split("、") if found else ()
    return t("homework.crowd", places="、".join(places[:3]), n=len(places), why=found[2]) if len(places) > 3 else text


# ---- 后台 ----
class _Door(QObject):
    """后台做完了，回到界面线程再接着办。全软件一个，在界面线程里造。"""
    came = Signal(object)

    def __init__(self):
        super().__init__()
        self.came.connect(self._in)

    @Slot(object)
    def _in(self, call) -> None:
        call()


_door: _Door | None = None


class Behind:
    """慢的放到后台做，一块一个。正在做的时候又要做，做完这次再照新的做一次。

    后台线程里不许留着这一块：最后一个引用要是在那边放掉，窗口部件就在那个线程里销毁，Qt 会直接崩。所以那边只有弱引用和纯数据。"""

    def __init__(self):
        global _door
        _door = _door or _Door()
        self.busy, self.next = False, None

    def run(self, make, done) -> None:
        """make() 在界面线程里叫，返回要放到后台做的那件事，里面只带数据；done(结果) 是这一块自己的方法，出了错结果是 None。"""
        if self.busy:
            self.next = make, done
            return
        self.busy = True
        work, door, me, told = make(), _door, weakref.ref(self), weakref.WeakMethod(done)

        def back(got):
            mine, call = me(), told()
            if mine is None:
                return
            mine.busy = False
            if call is not None and isValid(call.__self__):
                call(got)
                if mine.next is not None and not mine.busy:
                    (after, mine.next) = (mine.next, None)
                    mine.run(*after)

        def go():
            try:
                got = work()
            except Exception:
                logger.exception("后台没算成")
                got = None
            try:
                door.came.emit(partial(back, got))
            except RuntimeError:                       # 软件正在关，界面已经没了
                return
            import src.kibo.channel.work  # noqa: F401  点「去看一遍」时要用，头一次导入要八九十毫秒，趁现在
        Thread(target=go, name="KiboBox", daemon=True).start()


def hunted(work) -> Callable:
    """先把没装上的数据包重装一遍（硬盘满了、文件被占着，现在可能行了），再做 work。"""
    def run():
        data_pack.again()
        return work()
    return run


def when(at: float) -> str:
    """「今天 16:40」。"""
    moment = datetime.fromtimestamp(at, BEIJING)
    return t("box.when", day=day_words(day_of(moment), day_of(datetime.now(BEIJING))), time=f"{moment:%H:%M}")


def changed_at(path) -> int:
    """文件什么时候变的，没有是 0。"""
    try:
        return Path(path).stat().st_mtime_ns
    except OSError:
        return 0


def row_of(*widgets, stretch: int = -1) -> QWidget:
    """横着一排。stretch 是第几个占满剩下的，-1 是都不占、靠左。"""
    line = QWidget()
    box = QHBoxLayout(line)
    box.setContentsMargins(0, 0, 0, 0)
    box.setSpacing(8)
    for i, widget in enumerate(widgets):
        box.addWidget(widget, int(i == stretch), Qt.AlignmentFlag.AlignVCenter)
    if stretch < 0:
        box.addStretch(1)
    return line


# ---- 画 ----
def tick(painter, rect: QRect, on: bool) -> None:
    """单子上每条左边的勾。没勾是空框，不只靠颜色分。"""
    box = QRectF(rect.left() + 10, rect.top() + 9, 18, 18)
    painter.setPen(QColor(look.color("accent" if on else "text3")))
    painter.setBrush(QColor(look.color("accent")) if on else Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(box, 5, 5)
    if on:
        sign(painter, "check", "on_accent", box.adjusted(3, 3, -3, -3).toRect())


def sign(painter, name: str, ink: str, rect: QRect) -> None:
    ratio = painter.device().devicePixelRatioF()
    pixmap = mark(name, look.color(ink), round(rect.width() * ratio))
    pixmap.setDevicePixelRatio(ratio)
    painter.drawPixmap(rect.topLeft(), pixmap)


class KiboPaint(_Paint):
    """每只两行：叫什么、几级、好不好；在哪、为什么。右边「别动」点一下就标上。点开的那只，下面接着写细的。
    照单子做的时候（ticks 不是 None），左边换成勾，右边不放「别动」。"""
    picking = False                    # 勾着的是要做的，和照单子自己做的勾正好相反
    PILL = 62                          # 右边这么宽都算点在「别动」上

    def __init__(self):
        super().__init__()
        self.on_pill = False           # 刚才那一下点在「别动」上
        self.open, self.wide, self.grouped, self.ticks, self.pins = "", 0, False, None, {}      # pins：刚点的，还没存好，先照点的画

    def is_pinned(self, one) -> bool:
        return self.pins.get(one.pet, one.pinned)

    def lines(self, one) -> list:
        """点开以后写的。"""
        said = list(one.why)
        if one.dim and one.group != rules.CHECK:
            said.append(t("box.dim_what", names="、".join(one.dim)))
        return [*said, *one.more]

    def under_words(self, one) -> str:
        """第二行：在哪，为什么。全都看的时候，前面写上是哪一类。"""
        why = (one.unseen or one.why[0]) if self.ticks is not None else one.why[0]
        if not self.picking and one.group == rules.CHECK and one.dim:
            why = t("box.dim", n=len(one.dim))
        return "　".join((one.place, why if self.grouped or self.ticks is not None else t("box.about", name=t(f"box.g_{one.group}"), value=why)))

    def _more(self, metrics, one) -> int:
        return metrics.boundingRect(QRect(0, 0, max(40, self.wide - 28), 10 ** 5), int(Qt.TextFlag.TextWordWrap), "\n".join(self.lines(one))).height()

    def sizeHint(self, option, index) -> QSize:
        one = index.model().rows[index.row()]
        return QSize(0, self.TALL + (self._more(QFontMetrics(_font(option.font, "small")), one) + 12 if one.id == self.open else 0))

    def editorEvent(self, event, _model, option, _index) -> bool:
        """松手时先到这里，列表接着才说点了哪一行。记下是不是点在右边「别动」上，press 里再分。"""
        if event.type() == QEvent.Type.MouseButtonRelease:
            rect = option.rect
            self.on_pill = self.ticks is None and QRect(rect.right() - self.PILL, rect.top(), self.PILL, self.TALL).contains(event.position().toPoint())
        return False

    def paint(self, painter, option, index) -> None:
        one, rect = index.model().rows[index.row()], option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.under(painter, rect)
        self.back(painter, option)
        body = QRect(rect.left() + 10, rect.top() + 6, rect.width() - 20, self.TALL - 12)
        done = self.ticks is not None and one.pet in self.ticks
        if self.ticks is not None:
            tick(painter, rect, done)
            body.setLeft(body.left() + 28)
        else:
            body.setRight(rect.right() - self.PILL - 4)
            self._pill(painter, QRect(rect.right() - self.PILL, rect.top(), self.PILL - 4, self.TALL), self.is_pinned(one))
        half = QRect(body.left(), body.top(), body.width(), body.height() // 2)
        if self.picking and not done:
            painter.setOpacity(.55)
        x = self.line(painter, half, one.name, "panel", "text3" if done and not self.picking else "text") + 10
        if one.special:
            sign(painter, "star", "found", QRect(half.left() + x, half.center().y() - 7, 14, 14))
            x += 18
            x += self.line(painter, half.adjusted(x, 0, 0, 0), one.special, "small", "found") + 10
        self.line(painter, half.adjusted(x, 0, 0, 0), one.about, "small", "text2")
        self.line(painter, half.translated(0, half.height()), self.under_words(one), "note", "text2")
        if one.id == self.open:
            painter.setFont(_font(painter.font(), "small"))
            painter.setPen(QColor(look.color("text2")))
            painter.drawText(QRect(rect.left() + 10, rect.top() + self.TALL, self.wide - 28, rect.height() - self.TALL),
                             int(Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignTop), "\n".join(self.lines(one)))
        painter.restore()

    def _pill(self, painter, rect: QRect, on: bool) -> None:
        """「别动」。标上了的前面有勾，底色也深一点。"""
        painter.setFont(_font(painter.font(), "note"))
        words = painter.fontMetrics().horizontalAdvance(t("box.pin"))
        wide = words + (32 if on else 18)
        box = QRect(rect.right() - wide - 4, rect.center().y() - 11, wide, 22)
        ink = QColor(look.color("accent_text" if on else "text2"))
        painter.setPen(ink)
        paper = QColor(look.color("accent"))
        paper.setAlphaF(.18)
        painter.setBrush(paper if on else Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(box).adjusted(.5, .5, -.5, -.5), look.RADIUS["tag"], look.RADIUS["tag"])
        if on:
            sign(painter, "check", "accent_text", QRect(box.left() + 8, box.center().y() - 5, 11, 11))
        painter.drawText(QRect(box.right() - words - 9, box.top(), words + 2, box.height()), Qt.AlignmentFlag.AlignCenter, t("box.pin"))


class PlacePaint(_Paint):
    """一条几行，左边一个勾。字多就往下折，不省略：照着做的时候，一个字都不能少。"""

    def __init__(self):
        super().__init__()
        self.wide, self.ticks = 0, None                # ticks：做好了哪几步。平时是 None，勾没勾看 Place.on

    def on(self, one) -> bool:
        return one.on if self.ticks is None else one.id in self.ticks

    def _lay(self, font, one) -> tuple:
        """每一行放哪。返回 ([(位置, 写什么, 字号, 颜色), …], 一共多高)。"""
        y, room, laid = 7, max(60, self.wide - 52), []
        for words, face, ink in ((one.title, "panel", "text"), *one.lines):
            tall = QFontMetrics(_font(font, face)).boundingRect(QRect(0, 0, room, 10 ** 5), int(Qt.TextFlag.TextWordWrap), words).height()
            laid.append((QRect(38, y, room, tall), words, face, ink))
            y += tall + 2
        return laid, y + 7

    def sizeHint(self, option, index) -> QSize:
        return QSize(0, self._lay(option.font, index.model().rows[index.row()])[1])

    def paint(self, painter, option, index) -> None:
        one, rect = index.model().rows[index.row()], option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.under(painter, rect)
        on = self.on(one)
        if one.mark is None or option.state & QStyle.StateFlag.State_HasFocus:
            self.back(painter, option)                 # 点不动的，鼠标停着不亮
        if one.mark is None or one.mark == OK:
            tick(painter, rect, on)
        else:
            painter.setFont(_font(option.font, "small"))
            painter.setPen(QColor(look.color("text2")))
            painter.drawText(QRect(rect.left() + 6, rect.top() + 7, 26, 20), Qt.AlignmentFlag.AlignCenter, one.mark)
        faded = on if self.ticks is not None else not on       # 做好了的、勾掉了的，字淡一点
        for spot, words, face, ink in self._lay(option.font, one)[0]:
            painter.setFont(_font(option.font, face))
            painter.setPen(QColor(look.color("text2" if faded and ink in ("text", "good") else ink)))
            painter.drawText(spot.translated(rect.topLeft()), int(Qt.TextFlag.TextWordWrap), words)
        painter.restore()


class Tile(QPushButton):
    """一类有几只。点一下只看这一类，再点一下全都看。地方矮的时候，字和数排成一行。"""

    def __init__(self, name: str):
        super().__init__()
        self.setObjectName("tile")
        self.setCheckable(True)
        self.setAutoDefault(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.count, self.name, self.number, self.word = 0, name, Text("0", "number", wrap=False), Text(name, "small", "text2", wrap=False)
        self.lay = QBoxLayout(QBoxLayout.Direction.TopToBottom, self)
        self.lay.setSpacing(0)
        for label in (self.number, self.word):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.lay.addWidget(label)
        self.squash(False)

    def squash(self, short: bool) -> None:
        self.lay.setDirection(QBoxLayout.Direction.RightToLeft if short else QBoxLayout.Direction.TopToBottom)
        self.lay.setSpacing(4 if short else 0)
        self.lay.setContentsMargins(*((4, 0, 4, 0) if short else (4, 5, 4, 6)))
        self.number.dress(face="panel" if short else "number")
        self.word.dress(face="note" if short else "small")
        self.setFixedHeight(30 if short else 56)

    def show_count(self, count: int, picked: bool) -> None:
        self.count = count
        if self.number.text() != str(count):
            self.number.setText(str(count))
        self.setAccessibleName(f"{self.name}，{t('box.count', n=count)}")
        put(self, picked)
        self.word.dress(ink="accent_text" if picked else "text2")


class PackNotice(QObject):
    """同一页上，缺资料的几块共用一次说明和「再找一次」。拿出去的块、整页的小窗各算各的。"""

    def __init__(self, body, keys):
        super().__init__(body)
        self.keys, self.on, self.role = keys, False, ""
        self.later = QTimer(self, singleShot=True)
        self.later.timeout.connect(self._choose)

    def peers(self):
        """只看这个台面正在摆的几块。拿出去以后，原来那块的 content 是空的。"""
        panel = self.parent().parentWidget()
        if not isinstance(panel, Panel):
            return []
        here = getattr(panel.parentWidget(), "shells", {})  # 单独摆的一块没有台面
        return [body for key in self.keys if key in here and (body := here[key].content) is not None
                and body.isVisible() and getattr(body, "notice", None) and body.notice.on]

    def _changed(self):
        # 滚动时先挪动再裁掉栏外的部分，等这一轮都摆好再算一次。
        self.later.start()
        for body in self.peers():
            body.notice.later.start()

    def _watch(self, on):
        panel = self.parent().parentWidget()
        if isinstance(panel, Panel):
            (panel.installEventFilter if on else panel.removeEventFilter)(self)
        self._changed()

    def need(self, on: bool):
        if on != self.on:
            self.on, self.role = on, ""
            body = self.parent()
            (body.installEventFilter if on else body.removeEventFilter)(self)
            self._watch(on)

    def eventFilter(self, obj, event):
        kind = event.type()
        if obj is self.parent() and kind in (QEvent.Type.ParentAboutToChange, QEvent.Type.ParentChange):
            self._watch(kind == QEvent.Type.ParentChange)
        elif obj is not self.parent() and kind in (QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.Hide):
            self._changed()
        return False

    @staticmethod
    def _room(body):
        """只看标题往下还能露出多少。读背包收起按钮后自己会变矮，用它现在的高度来挑会来回跳。"""
        panel = body.parentWidget()
        room = panel.parentWidget().rect().adjusted(0, look.BENCH_EDGE, 0, -look.BENCH_EDGE)
        return (room & QRect(panel.pos(), QSize(panel.width(), 160))).height()

    def _choose(self):
        body = self.parent()
        if not self.on or not body.isVisible():
            return
        peers = self.peers()
        role = "" if len(peers) < 2 else "main" if max(peers, key=self._room) is body else "other"
        if role != self.role:
            self.role = role
            body.sync()


# ---- 去游戏里看一遍，两块都一样 ----
class Reading(Setting):
    """去游戏里看一遍：点之前说清楚会怎样，看的时候写做到哪、能停，没看完写为什么。看完了，新的自己出来。

    view 是正摊着哪一张：空的是平时，ask 是点之前那一张，别的由两块自己加。data 是后台算好的那一份，还没算出来是 None。"""
    ERRAND, NAME, WHAT, TIME = "", "", "", "box.time"
    MORE = ()                          # 这一块还会交代的别的作业
    ASKS = ("ask",)                    # 摊着这几张的时候，随时要看现在能不能开始
    PATH = ROOT = None                 # 看到的东西存在哪、资料包在哪。资料包不写就是老地方
    NEAR = ()                          # 还照着哪几份别处写的来算，写的是在存档文件夹里的哪儿。它们变了也要重读
    ROW = 56                           # 列表再矮也留这么高

    def __init__(self):
        super().__init__()
        self.behind, self.view, self.data = Behind(), "", None
        self.reading, self.stamp, self._drawn, self.refused = False, None, None, ""
        self.near = None                                       # 手上这份是 NEAR 那几份哪个时候的
        self.hunting = False                                   # 用户点了「再找一次」，正在重新找资料
        self.notice = PackNotice(self, ("boxes", "homework"))
        self.settled = actions.Settled()                       # 「停止」刚冒出来、「开始看」刚摊开的那一会儿，点了不算
        self.line, self.again = Text(face="small", ink="text2"), small(t("box.again"), lambda: self.turn("ask"))
        self.big, self.sub, self.warn = Text(face="line"), Text(face="small", ink="text2"), Text(face="small", ink="warn")
        self.doing, self.stop = Text(), Button(t("tray.stop"), "stop", "primary", "small")
        self.stop.setObjectName("stopNow")
        self.stop.clicked.connect(self._stop)
        self.busy = row_of(self.doing, self.stop, stretch=0)
        self.no, self.go = small(t("set.no"), self._no), small(t("box.start"), self._go, "primary")
        self.first, self.retry = small(t("box.go"), lambda: self.turn("ask"), "primary"), small(t("box.look_again"), self.look_again)
        self.shut = small(t("box.less"), lambda: self.turn(""))
        self._make_card()
        account.at().join(self.forget, busy=self.saving)

    # ---- 换游戏号，见 account.py ----
    def saving(self) -> bool:
        return self.behind.busy

    def forget(self) -> None:
        """换了号：清单、做到哪一步、点开了哪一个，都是上一个号的，照这个号的重来。"""
        self.data = self.stamp = self._drawn = None
        self.view = self.refused = ""
        self.recall()
        if self.isVisible():
            self.sync()

    def recall(self) -> None:
        """上次做到哪了。"""
        raise NotImplementedError

    def _make_card(self) -> None:
        self.what, self.time, self.place = Text(t(self.WHAT)), Text(face="small", ink="text2"), Text(face="small", ink="text2")
        self.danger, self.agree = Text(t("box.risk"), "small", "warn"), QCheckBox(t("first.risk_box"))
        self.same, self.need = Text(t("box.risk_same"), "note", "text3"), Text(face="small", ink="bad")
        self.agree.clicked.connect(self._agree)
        self.card = QFrame()
        self.card.setObjectName("card")
        inside = QVBoxLayout(self.card)
        inside.setContentsMargins(*look.CARD_PAD)
        inside.setSpacing(6)
        for widget in (self.need, self.what, self.time, *self.choices(), self.place, self.danger, self.agree, self.same):
            inside.addWidget(widget)

    def _lay(self, above, middle, paint, buttons) -> None:
        """从上到下：几行字，中间那一张（放不下时自己滚），列表，一排按钮。"""
        for widget in above:
            self.box.addWidget(widget)
        self.page = self.roll()
        self.area = self.box.itemAt(self.box.count() - 1).widget()
        self.box.setStretchFactor(self.area, 1000)             # 它有多高占多高，剩下的才归 low
        for widget in (self.card, *middle):
            self.page.addWidget(widget)
        self.page.addStretch(1)
        self.paint, self.list = paint, List(paint, self.said, t(self.NAME))
        paint.setParent(self.list)
        self.list.setMinimumHeight(self.ROW)
        self.list.setLayoutMode(QListView.LayoutMode.SinglePass)       # 分批排的话，换一批时有一两帧是空的，会闪
        self.list.pressed_row.connect(self.press)
        self.gap, self.foot, self.low = QWidget(), QWidget(), QWidget()
        flow = FlowLayout(self.foot, spacing=8)
        for button in buttons:
            flow.addWidget(button)
        for widget, share in ((self.list, 1), (self.gap, 1), (self.foot, 0), (self.low, 1)):
            self.box.addWidget(widget, share)
        self.paint_style()

    @property
    def go_look(self) -> Button:
        """「去游戏里看一遍」。看过以后它在最上面那一行，写着「再看一遍」。"""
        return self.again if self.again.isVisibleTo(self) else self.first

    def choices(self) -> tuple:
        """点之前那一张上，这一块自己多出来的几样。"""
        return ()

    def options(self) -> dict:
        """交代作业时带什么选项。"""
        return {}

    def minutes(self) -> int:
        from src.kibo.channel import work
        return work.KINDS[self.ERRAND].minutes

    def how_long(self) -> str:
        return t(self.TIME, n=self.minutes())

    def css(self) -> str:
        return super().css() + ROWS + f"""
            QPushButton#tile, QPushButton#choice {{background:{look.color('soft')}; border:2px solid {look.color('line')}; border-radius:{look.RADIUS['card']}px;}}
            QPushButton#tile:hover, QPushButton#tile:checked, QPushButton#tile:focus, QPushButton#choice:hover, QPushButton#choice[lit="true"],
            QPushButton#choice:focus {{border-color:{look.color('accent')};}}
            QLabel#choiceName {{font-weight:600;}}
            QLabel#choiceName[lit="true"] {{color:{look.color('accent_text')}; font-weight:700;}}"""

    # ---- 点了以后 ----
    def turn(self, view: str) -> None:
        """摊开哪一张。键盘跟进去；收起来就回到原来那个按钮，不管的话会跳到标题旁边的「拿出去」上，再按一下回车整块就跑出去了。"""
        was, self.view, self.refused = self.view, view, ""
        self.sync()
        door, inside = self.doors().get(view or was, (None, None))
        if (there := inside if view else door) is not None and there.isVisible():
            there.setFocus()

    def doors(self) -> dict:
        """每一张：(从哪个按钮摊开的, 摊开以后键盘先落在哪)。去看之前先落在「算了」上，按回车不会误点。"""
        return {"ask": (self.go_look, self.no)}

    def press(self, one) -> None:
        """点了列表上的一行。"""
        raise NotImplementedError

    def said(self, one) -> str:
        """读屏软件怎么念这一行。"""
        raise NotImplementedError

    def _agree(self, on: bool) -> None:
        """只有本人点了才写。"""
        consent.set_risk(find("AIControlTask"), bool(on))
        self.sync()

    def _no(self) -> None:
        actions.cancel_count()
        self.turn("")

    def _go(self) -> None:
        if self.settled and not self._cannot():
            self.refused = ""
            actions.when_ready(self._begin)                    # 在后台马上动；用自己的桌面，先数 5 秒让人把手拿开
            self.sync()

    def _begin(self) -> None:
        self.refused = self._cannot()                          # 数数的这几秒里，别的事可能先开始了
        if not self.refused:
            self.refused = self._refusal(find("AIControlTask").run_errand(self.ERRAND, **self.options()))
        if isValid(self):
            self.sync()

    @staticmethod
    def _refusal(why: str) -> str:
        return {"": "", "risk": t("first.risk_wait"), "busy": t("box.busy_other"), "abroad": actions.abroad_words()}.get(why, t("box.not_yet"))

    def _stop(self) -> None:
        if self.settled:
            self.ask(Press("", "stop_all", tone="stop"))

    # ---- 现在怎样 ----
    def _cannot(self) -> str:
        """现在不能开始的原因，能开始是空的。"""
        from ok import og
        task, executor, manager = find("AIControlTask"), getattr(og, "executor", None), getattr(og, "device_manager", None)
        if task is None or manager is None:
            return t("toast.not_ready")
        if getattr(executor, "exclusive_owner", None) is not None:
            return t("toast.remote")
        errand = getattr(task, "errand", None)
        if errand is not None and errand.report is None:
            return t("box.busy_chore", what=errand.title)
        if any(other is not task and (other.enabled or actions.waiting(other)) for other in list(getattr(executor, "onetime_tasks", ()))):
            return t("box.busy_run" if flying(self.fed) else "box.busy_other")
        return "" if self._back_desk() or actions.game_open(manager) else t("box.desk_closed")

    @staticmethod
    def _back_desk() -> bool:
        from ok import og
        manager = getattr(og, "device_manager", None)
        return manager is None or manager.uses_child_session() is True

    def _errand(self):
        """我交代的那件作业，做完了也还是它；最近做的是别的就是 None。"""
        errand = getattr(find("AIControlTask"), "errand", None)
        return errand if getattr(errand, "name", "") in (self.ERRAND, *self.MORE) else None

    @property
    def state(self) -> str:
        return self.data.state if self.data is not None else "reading"

    def _near(self) -> tuple:
        return tuple(changed_at(Path(self.PATH).parents[1] / name) for name in self.NEAR)

    def load(self) -> None:
        self.near = self._near()                               # 先记时间再读，和 stamp 一样
        self.stamp, self.hunting = changed_at(self.PATH), False        # 排着队的那次重装会被这次顶掉，别还写着「正在找」
        self.behind.run(self.job, self.loaded)

    def data_came(self) -> None:
        """刚有了游戏数据，外壳叫一声：写着没有资料、没有小图的，正读到一半的重来，读好了的不动。"""
        if self.behind.busy or self.state == "nodata" or not getattr(self.data, "icons", True):
            self.load()

    def look_again(self) -> None:
        """「再找一次」「再试一次」。没有资料的时候，没装上的数据包先重装一遍，要十来秒，都在后台。"""
        if self.state != "nodata":
            self.load()
            return
        self.hunting, self.stamp, self.near = True, changed_at(self.PATH), self._near()
        # 重新找资料要好几秒，记住点下去时一起缺资料的块。中途切页、拿出去也要刷新。
        self._waiting = [weakref.ref(body) for body in self.notice.peers() if body is not self]
        self.behind.run(lambda: hunted(self.job()), self._hunted)
        self.sync()

    def _hunted(self, got) -> None:
        self.hunting = False
        for ref in self._waiting:
            body = ref()
            if body is not None and isValid(body) and body.state == "nodata" and not body.hunting:
                body.load()
        self._waiting = []
        self.loaded(got)

    def lacking(self, note: str) -> str:
        """没有资料的时候，下面那行小字。没装成的说真正的缘故：叫他「放好以后再找」，怎么点都没用。"""
        self.retry.setEnabled(not self.hunting)
        return t("box.hunting") if self.hunting else data_pack.why() or t("box.missing_note" if self.notice.role == "main" else note)

    def _no_data(self, name: str, other: str) -> None:
        if self.notice.role == "other":
            self.big.say(t(other))
            self.sub.say("")
        else:
            self.big.say(t("box.missing_title" if self.notice.role else name))
            self.sub.say(self.lacking(name + "_note"))

    def job(self):
        """放到后台做的那件事，里面只带数据。"""
        raise NotImplementedError

    def loaded(self, got) -> None:
        """后台算好了。"""
        raise NotImplementedError

    def sync(self) -> None:
        errand = self._errand()
        going_on, was = errand is not None and errand.report is None, self.reading
        self.reading = going_on
        if going_on and self.view == "ask":
            self.view = ""
        changed = not going_on and not self.behind.busy and (changed_at(self.PATH) != self.stamp or self._near() != self.near)       # 正在看的时候不读，会一直重读；正在存的时候，那是自己改的
        if was and not going_on or changed:
            self.load()
        self.notice.need(self.state == "nodata" and not self.reading)
        shown = self.seen(errand), self.notice.role
        if shown != self._drawn:
            at, self._drawn = self.window().focusWidget(), shown
            self.draw(errand)
            if self.isVisible() and (at is self or at is not None and self.isAncestorOf(at) and not (at.isVisible() and at.isEnabled())):
                # 键盘正落着的按钮收起来、变灰了。不管的话会跳到标题旁边的「拿出去」上，再按一下回车整块就跑出去了。没有别的按钮，先停在这一块自己身上
                next((button for button in (self.stop, self.no, self.shut, self.go_look) if button.isVisible() and button.isEnabled()), self).setFocus()

    def seen(self, errand) -> tuple:
        """画出来要看的几样，没变就不重画。"""
        return (self.view, self.data, self.refused, self.hunting, data_pack.why(), errand and (errand.said, errand.halt, errand.report), actions.counting(),
                day_of(datetime.now(BEIJING)), self._cannot() if self.view in self.ASKS else "", consent.risk(find("AIControlTask")), self.size().toTuple())

    def draw(self, errand) -> None:
        raise NotImplementedError

    def _draw_reading(self, errand) -> bool:
        """正在看、点之前那几样，两块一样。返回点之前那一张是不是摊着。"""
        asking, count = self.view in ("ask", "nod"), actions.counting()
        self.busy.setVisible(self.reading)
        if self.reading:
            self.doing.setText(t("start.stopping") if errand.halt else self.progress(errand))
            self.stop.setEnabled(not errand.halt)
        self.again.setVisible(not self.reading)
        for button in (self.again, self.first):
            button.setEnabled(self.data is not None and self.data.icons)
        for widget in (self.card, self.go):
            widget.setVisible(asking)
        self.no.setVisible(asking or self.hot() is not None)   # 一次定好。先藏再露的话，键盘就从它身上跑掉了
        self.settled.show("stop" if self.reading else "go" if asking else self.hot())
        if not asking:
            return False
        task, cannot = find("AIControlTask"), self._cannot()
        risk = consent.risk(task)
        self.need.say(t("state.count.say", n=count) if count else self.refused or cannot or ("" if risk else t("box.risk_first")))
        self.need.dress(ink="bad" if (self.refused or cannot) and not count else "text")
        self.time.setText(self.how_long())
        self.place.say(t("box.in_back" if self._back_desk() else "box.on_desk"))
        for widget in (self.danger, self.agree, self.same):
            widget.setVisible(not risk)
        put(self.agree, risk)
        self.agree.setEnabled(task is not None)
        self.go.setEnabled(risk and not count and not cannot)
        return True

    def hot(self):
        """点之前那一张以外，还有没有「算了」和要动手的按钮摆在一起的。有就返回上面写的是什么：变了以后的一小会儿点了不算。"""
        return None

    def progress(self, errand) -> str:
        """正在做什么、做到哪了。"""
        said = t("state.chore.say", what=errand.title)
        return f"{said}：{errand.said.rstrip('。')}" if errand.said else said

    def _missed(self, errand) -> str:
        """上次没看完是为什么，看完了是空的。"""
        report = errand.report if errand is not None and errand.name == self.ERRAND else None
        return t("box.halted", why=report.text) if report is not None and not report.ok else ""

    def _room(self, *spare) -> None:
        """剩下的地方给谁。有列表就给列表；中间那一张有多高占多高，放不下才滚；都没有就空在最下面，按钮紧挨着上面的字。
        spare 是地方不够时可以收起的，最不要紧的在前。"""
        self.foot.setVisible(any(not button.isHidden() for button in self.foot.findChildren(QPushButton)))
        main = self.state == "ready" and not self.view
        self.gap.setVisible(main and self.list.isHidden())     # 筛得一只不剩的时候，下面那排按钮不跟着往上跳
        self.low.setVisible(not main and self.list.isHidden())
        if not self.area.isHidden():
            self.area.setMaximumHeight(max(60, self.area.widget().heightForWidth(self.width() - 2 * look.PANEL_PAD[0])))
        for part in spare:
            if self.box.minimumHeightForWidth(self.width()) <= self.height():
                break
            part.hide()
            part.parentWidget().updateGeometry()               # 收的是下面那一排里的，那一排变矮了要马上算进来，不然会多收一个

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.isVisible():
            self.sync()


def lines(*said) -> str:
    return "\n".join(filter(None, said))


# ---- 整理仓库 ----
PRESETS = {"many": "保守", "some": "均衡", "few": "激进"}       # 按钮 → rules.PRESETS 里的名字
SECONDS_EACH = 5                       # 点开看一只大约几秒，先估的：点一下、等画面、认两遍字


class BoxesPanel(Reading):
    """整理仓库：四类各几只，点一类看清单，每只都写着在哪、为什么。能找、能排、能标「别动」，留放的规矩能改。
    该上锁的、可以放的各出一张单子。照着自己做，做一只勾一只；交给软件做，先勾好要做的，再点头。"""
    ERRAND, NAME, WHAT, TIME = "warehouse_read", "box.title", "box.ask_what", "box.time_guess"
    MORE, ASKS = (DO,), ("ask", "do", "nod")
    PATH = store.PATH
    NEAR = "home/now.json", "home/crew.json", "home/crew_moves.json"         # 放生拦不拦、留谁照家园那边的说法（plan.home_first），文件名和 work.py、crew.py 的一样，测试会对

    def __init__(self):
        self.each = flip(lambda _on: self.sync())
        self.each_line = Line(t("box.ask_open"), self.each, t("box.ask_open_note"))
        super().__init__()
        self.recall()
        self.rules = small(t("box.rules"), lambda: self.turn("rules"))
        self.top = row_of(self.line, self.rules, self.again, stretch=0)
        self.give_up = Link(t("box.lost_go"))
        self.give_up.clicked.connect(self._give_up)
        self.tiles, self.groups = {group: Tile(t(f"box.g_{group}")) for group in rules.GROUPS}, QWidget()
        tiles = QHBoxLayout(self.groups)
        tiles.setContentsMargins(0, 0, 0, 0)
        tiles.setSpacing(8)
        for group, tile in self.tiles.items():
            tile.clicked.connect(lambda _=False, group=group: self._pick_group(group))
            tiles.addWidget(tile, 1)
        self.note, self.open_all = Text(face="small", ink="text2"), Link(t("box.n_check_open"))
        self.open_all.clicked.connect(self._open_all)
        self.note_row = row_of(self.note, self.open_all, stretch=0)
        self._make_finder()
        self.none, self.question = Text(face="small", ink="text2"), Ask()
        self.controls, self.presets, self.rule_page = {}, {}, None
        self.lock, self.release = (small("", lambda op=op: self.turn(op)) for op in HANDS)
        self.let, self.told = Link(), Text(face="small", ink="text2")
        self.let.clicked.connect(self._let)
        self.send, self.tick_all = small("", self._send, "primary"), small(t("box.s_all"), self._all)
        self.pin_one = small("", lambda: self._pin(self._one()))
        self.settle_one = small(t("box.settle"), lambda: self._save(("settle", (self._one().pet,))))
        self.default, self.done = small(t("box.r_default"), lambda: self._set(None)), small(t("box.r_done"), lambda: self.turn(""), "primary")
        self.set_aside = small(t("box.broken_go"), self._set_aside, "primary")
        self._lay((self.top, self.big, self.busy, self.sub, self.warn, self.give_up, self.groups, self.note_row, self.finder, self.sieve, self.none),
                  (self.question, self.told), KiboPaint(), (self.pin_one, self.settle_one, self.lock, self.release, self.default, self.done, self.set_aside, self.first, self.retry,
                                       self.no, self.go, self.send, self.tick_all, self.shut, self.let))

    def _make_finder(self) -> None:
        self.word = QLineEdit()
        self.word.setPlaceholderText(t("box.find"))
        self.word.setAccessibleName(t("box.find"))
        self.word.setClearButtonEnabled(True)
        self.word.textChanged.connect(lambda _text: self._sift())
        self.sift = small(t("box.sift"), self._toggle_sieve)
        self.finder = row_of(self.word, self.sift, stretch=0)
        self.element, self.band, self.special, self.order = (choose((), lambda _i: self._sift()) for _ in range(4))
        for combo, name in ((self.element, "box.f_element"), (self.band, "box.f_level"), (self.special, "box.f_special"), (self.order, "box.f_order")):
            combo.setAccessibleName(t(name))
            combo.setSizeAdjustPolicy(ComboBox.SizeAdjustPolicy.AdjustToContents)
        for name in ("", *ORDERS):
            self.order.addItem(t(f"box.o_{name or 'best'}"), name)
        self.clear = Link(t("box.sift_clear"))
        self.clear.clicked.connect(self._unsift)
        self.sieve, self.sieving = QWidget(), False
        flow = FlowLayout(self.sieve, spacing=8)
        for widget in (self.element, self.band, self.special, self.order, self.clear):
            flow.addWidget(widget)

    def choices(self) -> tuple:
        return (self.each_line,)

    def doors(self) -> dict:
        return super().doors() | {"rules": (self.rules, self.done), "lost": (self.give_up, self.question.no),
                                  "lock": (self.lock, self.list), "release": (self.release, self.list),
                                  "do": (self.let, self.list), "nod": (self.send, self.no)}

    def options(self) -> dict:
        """details 是最多点开几只。给到装满时那么多，就是全点开。"""
        return {"details": ROOMS * PER_ROOM if self.each.isChecked() else 0}

    def minutes(self) -> int:
        box = self.data or Box("never")
        count = box.shown or max(len(box.rows), ROOMS * PER_ROOM // 2)      # 没看全过，不知道有几只，先按装了一半算
        return round(super().minutes() + (count * SECONDS_EACH / 60 if self.each.isChecked() else 0))

    def recall(self) -> None:
        self._put_away()
        self.view = self.group = self.picked = self.at = ""                # 看哪一类、点开了哪一只、单子上最后点的是哪一行
        self.writes, self.settings, self._sifted = [], rules.tidy(None), None
        self.file = JsonFile(Path(self.PATH).with_name("by_hand.json"), 1)       # 照单子做到哪了
        saved = self.file.load()
        self.ticks = {op: {int(pet): at for pet, at in rows.items() if str(pet).isdigit() and type(at) in (int, float)}
                      if isinstance(rows := saved.get(op), dict) else {} for op in HANDS}

    # ---- 后台读 ----
    def job(self):
        writes, self.writes = self.writes, []
        return partial(look_in, self.PATH, self.ROOT, writes, ticked=dict(self.ticks["release"]))

    def loaded(self, got) -> None:
        got = got or Box("failed", stamp=changed_at(self.PATH))
        if got.unsaved:
            tell(self, t("box.unsaved"))
        if self.behind.next is not None or self.writes:        # 后面还有刚点的没存，等那一次的
            return
        self.stamp, self.paint.pins = got.stamp, {}
        self.data, self.settings = got, got.settings or self.settings
        if got.state == "ready":
            self._forget_ticks(got)
        self._offer()
        if self.op and self.sent is None:
            self.wanted.intersection_update(self._available())
            if not self.wanted:
                self.turn("")
                return
            if self.view == "nod" and not actions.counting() and self._card().digest != self.agreed.digest:
                self._changed()
        self.sync()

    def _forget_ticks(self, box) -> None:
        """勾完又去看过一遍的，单子是新的，勾也重来。今天勾了放掉、也真不在了的还留着，要拿它数上限。"""
        here, today = {one.pet for one in box.rows}, store.game_day(time.time())
        kept = {op: {pet: at for pet, at in rows.items() if at > box.at or op == "release" and pet not in here and store.game_day(at) == today}
                for op, rows in self.ticks.items()}
        if kept != self.ticks:
            self._keep(kept)

    def _keep(self, ticks: dict) -> None:
        self.ticks = ticks
        self.file.save({op: {str(pet): at for pet, at in rows.items()} for op, rows in ticks.items()})

    def _save(self, *writes) -> None:
        """用户点的几样，放到后台写进清单，写完重新分一遍。每样是 (store.Store 的方法名, 参数)。"""
        for write in writes:
            if write[0] == "save_settings":                    # 数字一格一格点上去的，只存最后那个
                self.writes = [one for one in self.writes if one[0] != write[0]]
            self.writes.append(write)
        self.load()

    # ---- 点了以后 ----
    def _pick_group(self, group: str) -> None:
        self.group, self.picked = "" if self.group == group else group, ""
        self._drawn = None                                     # 点一下它自己先翻过去了，照选着的重画
        self.sync()

    def _toggle_sieve(self) -> None:
        self.sieving = not self.sieving
        self.sync()

    def _unsift(self) -> None:
        for combo in (self.element, self.band, self.special, self.order):
            combo.setCurrentIndex(0)
        self.word.clear()
        self._sift()

    def press(self, one) -> None:
        pill, self.paint.on_pill = self.paint.on_pill, False
        if self.view == "do":
            if self.sent is None:
                self.wanted ^= {one.pet}
                self.sync()
            return
        if pill:
            self._pin(one)
            return
        if self.view in HANDS:
            rows, self.at = dict(self.ticks[self.view]), one.id
            if rows.pop(one.pet, None) is None:
                rows[one.pet] = time.time()
            self._keep(self.ticks | {self.view: rows})
        else:
            self.picked = "" if self.picked == one.id else one.id
        self.sync()

    def _one(self):
        """点开的那一只。"""
        return next((one for one in self.data.rows if one.id == self.picked), None) if self.data is not None and self.picked else None

    def _pin(self, one) -> None:
        if one is None or self.view:
            return
        on = not self.paint.is_pinned(one)
        self.paint.pins[one.pet] = on
        self.list.viewport().update()                          # 先照点的画，不等存好
        self._save(("pin", (one.pet, on)))
        tell(self, t("box.pin_done" if on else "box.unpin_done"))
        self._drawn = None
        self.sync()

    def _open_all(self) -> None:
        put(self.each, True)
        self.turn("ask")

    def _give_up(self) -> None:
        lost = self.data.lost

        def forget():
            self._save(*(("forget", (pet,)) for pet, _name, _place in lost))
            self.turn("")
        self.question.ask(t("box.lost_ask", n=len(lost)), t("box.lost_go"), t("set.no"), forget, lambda: self.turn(""))
        self.turn("lost")

    def _set_aside(self) -> None:
        try:
            set_aside(self.PATH)
        except OSError:
            logger.warning("坏的清单没能收起来", exc_info=True)
            tell(self, t("box.unsaved"))
        self.load()

    # ---- 留放的规矩 ----
    def set_rule(self, name: str, key: str, value) -> None:
        """改一条。「一天最多放几只」下面没有别的项，key 写空的。"""
        settings = {rule: dict(one) if isinstance(one, dict) else one for rule, one in self.settings.items()}
        if key:
            settings[name][key] = value
        else:
            settings[name] = value
        self._set(settings)

    def _set(self, settings) -> None:
        """None 是改回默认。"""
        self.settings = rules.tidy(settings)
        self._save(("save_settings", (settings and self.settings,)))
        self.sync()

    def _preset(self, name: str) -> None:
        self._set(self.settings | {rule: dict(rules.PRESETS[PRESETS[name]][rule]) for rule in rules.RULES})

    def _make_rules(self) -> None:
        """第一次点开才造，二十来个控件。"""
        self.rule_page = QWidget()
        column = QVBoxLayout(self.rule_page)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(look.ROW_GAP)
        column.addWidget(Text(t("box.r_never"), "small", "text2"))
        column.addWidget(Text(t("box.r_how"), "panel"))
        self.presets = {name: small(t(f"box.p_{name}"), lambda name=name: self._preset(name)) for name in PRESETS}
        column.addWidget(row_of(*self.presets.values()))
        self.own, facts, self.under = Text(t("box.r_own"), "small", "text2"), pets.load(self.ROOT), {}
        column.addWidget(self.own)
        scales = {"grade": store.GRADES, "aptitude": [facts.label("aptitude", n) or str(n) for n in range(1, 6)]}
        for name, rule in rules.RULES.items():
            switch = self.controls[name] = flip(lambda on, name=name: self.set_rule(name, "on", bool(on)))
            column.addWidget(Line(t(f"box.r_{name}"), switch, rule.why))
            for key, (_label, low, high) in rule.numbers.items():
                if key in scales:                              # 0 是不看这样
                    control = choose((t("box.r_any"), *scales[key]), lambda i, name=name, key=key: self.set_rule(name, key, i))
                else:
                    control = number(low, low, high, 1, lambda n, name=name, key=key: self.set_rule(name, key, int(n)))
                line = Line(t(f"box.r_{name}_{key}"), control)
                line.setContentsMargins(26, 0, 0, 0)
                column.addWidget(line)
                self.controls[name, key] = control
                self.under.setdefault(name, []).append(line)
        self.controls["daily"] = number(0, 0, rules.DAILY_CAP, 1, lambda n: self.set_rule("daily", "", int(n)))
        column.addWidget(Line(t("box.r_daily"), self.controls["daily"], t("box.r_daily_note")))
        self.page.insertWidget(0, self.rule_page)

    def _draw_rules(self) -> None:
        if self.rule_page is None:
            self._make_rules()
        now = self.settings
        like = next((name for name, preset in PRESETS.items() if all(now[rule] == rules.PRESETS[preset][rule] for rule in rules.RULES)), "")
        for name, button in self.presets.items():
            if button.variant != (variant := "tonal" if name == like else "secondary"):
                button.set_variant(variant)
                button.set_icon("check" if name == like else None)
        self.own.setVisible(not like)
        for name, rule in rules.RULES.items():
            put(self.controls[name], now[name]["on"])
            for line in self.under.get(name, ()):
                line.setVisible(now[name]["on"])
            for key in rule.numbers:
                control = self.controls[name, key]
                (put if isinstance(control, ComboBox) else show_number)(control, now[name][key])
        show_number(self.controls["daily"], now["daily"])
        self.default.setEnabled(now != rules.tidy(None))

    # ---- 让软件照单子做 ----
    def _put_away(self) -> None:
        if actions._run.launch == self._begin_send:            # 只停自己的倒数：全软件就一个，别把跑图的掐掉
            actions.cancel_count()
        self.op, self.agreed, self.sent = "", None, None
        self.wanted: set[int] = set()

    def _over(self) -> bool:
        """软件做完了，结果还摆着。"""
        return self.sent is not None and self.sent.report is not None

    def turn(self, view: str) -> None:
        op = self.op
        if view not in ("do", "nod") and not (view == "ask" and self._over()):      # 点了「去看一遍」又算了，结果还要在
            self._put_away()
        super().turn(view)
        if not view and op:
            button = self.lock if op == "lock" else self.release
            if button.isVisible():
                button.setFocus()

    def _available(self) -> set[int]:
        """手动勾过的不再交给软件，点「全勾上」也一样。"""
        return set(self.data.sheets.get(self.op, ())).difference(self.ticks[self.op])

    @staticmethod
    def _allowed(op) -> bool:
        # 能摊开单子的时候，后台读上一回的账已经导入了 hands。
        return op == "lock" or op == "release" and petbox.hands.PROVEN

    def _let(self) -> None:
        if not self._allowed(op := self.view):
            return
        self._put_away()
        self.op = op
        left = self._available()
        self.wanted = left if op != "lock" else set([item.pet for item in self.data.plans[op].items if item.pet in left][:LOCK_FEW])
        self.turn("do")
        self.load()                        # 上一回可能是别的页上的那一份交代的，仓库清单没变，这一份还不知道
        self.sync()

    def _all(self) -> None:
        self.wanted = self._available()
        self.sync()

    def _card(self):
        return chosen(self.data.plans[self.op], self.wanted)

    def _send(self) -> None:
        if self.view != "do" or self.sent is not None or not self.settled or not self.wanted:
            return
        if self._cannot() or actions.counting() or self.behind.busy or not self.data.icons or not self._allowed(self.op):
            return
        self.agreed = self._card()
        if self.op == "lock" and consent.risk(find("AIControlTask")):
            self._off()
        else:
            self.turn("nod")

    def _go(self) -> None:
        if self.view != "nod":
            super()._go()
        elif self.settled and not self._cannot() and not actions.counting() and consent.risk(find("AIControlTask")):
            self._off()

    def _no(self) -> None:
        actions.cancel_count()
        self.agreed = None
        self.turn("do" if self.view == "nod" or self.view == "ask" and self._over() else "")

    def _begin(self) -> None:
        super()._begin()
        if isValid(self) and self._over() and not self.refused:                     # 真的又去看了，上一批的结果才收
            self._put_away()
            self.sync()

    def sync(self) -> None:
        was = self.reading
        super().sync()
        errand = self._errand()
        if was and not self.reading and errand is not None and errand.name == DO and errand is not self.sent:
            tell(self, errand.report.text)                     # 做的时候换了游戏号，或者是别的一份界面交代的：这一页别处没写，说一声

    def _off(self) -> None:
        from src.kibo import guard11
        from src.ui.guard11_ui import permit
        allowed = self.op != "lock" or permit(self, "lock")
        if not isValid(self):
            return
        if not allowed:
            self.refused = guard11.waiting("lock") or t("guard11.wait")
            self.sync()
            return
        self.refused = ""
        actions.when_ready(self._begin_send)
        self.sync()

    def _changed(self) -> None:
        self.agreed, self.view, self.refused = None, "do", t("box.s_changed")

    def _begin_send(self) -> None:
        """点头后才拿凭证。数秒时换号会清掉 agreed，重读或改勾要再看一次。"""
        from src.kibo import guard11, nod
        if not isValid(self) or self.agreed is None or self.sent is not None:
            return
        if self.op == "lock" and not guard11.allowed("lock"):
            self.refused = guard11.waiting("lock") or t("guard11.wait")
            self.sync()
            return
        task, self.refused = find("AIControlTask"), self._cannot()
        if (self.behind.busy or changed_at(self.PATH) != self.stamp or self._near() != self.near or not self._allowed(self.op)
                or self._card().digest != self.agreed.digest):
            self._changed()
        elif not self.refused and not consent.risk(task):
            self.refused = t("first.risk_wait")
        elif not self.refused:
            try:
                ticket = nod.agree(self.agreed)
            except nod.Refused as why:
                self.refused = str(why)
            else:
                try:
                    self.refused = self._refusal(task.run_errand(DO, ticket=ticket))
                    if not self.refused:
                        self.view, self.sent = "do", task.errand
                finally:
                    if self.sent is None:
                        nod.withdraw(ticket)
        self.sync()

    def hot(self):
        return ("do", self._card()) if self.view == "do" and self.sent is None else None

    def _seconds(self) -> int:
        return len(self.wanted) * (SECONDS_LOCK if self.op == "lock" else SECONDS_LET)

    def how_long(self) -> str:
        return t("box.time_guess", n=self._estimate()) if self.view == "nod" else super().how_long()

    def _estimate(self) -> int:
        return round(1 + self._seconds() / 60)

    def progress(self, errand) -> str:
        if errand is not self.sent:
            return super().progress(errand)
        return t(f"box.s_doing_{self.op}", said=errand.said.rstrip("。") or t("state.chore.start").rstrip("。"))

    # ---- 找和排 ----
    def _offer(self) -> None:
        """有哪几种能挑，后面写几只。选过的还在就接着选着。"""
        box = self.data
        words = {"element": lambda value: value, "special": lambda value: t(f"box.f_{value}"),
                 "band": lambda value: t("box.f_no_level") if value == (0, 0) else t("box.f_band_top" if value == BANDS[-1] else "box.f_band", a=value[0], b=value[1])}
        for name, first in (("element", "box.f_any_element"), ("band", "box.f_any_level"), ("special", "box.f_any_special")):
            combo = getattr(self, name)
            chosen, some = combo.currentData(), box.kinds.get(name, ())
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(t(first))
            for value, count in some:
                combo.addItem(t("box.f_n", name=words[name](value), n=count), value)
            combo.setCurrentIndex(next((i for i, (value, _count) in enumerate(some, 1) if chosen is not None and value == (tuple(chosen) if name == "band" else chosen)), 0))
            combo.blockSignals(False)

    def _asked(self) -> int:
        """筛着几样，搜名字也算一样。"""
        return sum(combo.currentIndex() > 0 for combo in (self.element, self.band, self.special)) + bool(self.word.text().strip())

    def _sift(self) -> None:
        """挑出来摆上去。两千只也就几毫秒，在界面线程里做。"""
        if self.data is None:
            return
        view, ready, asked = self.view, self.state == "ready", self._asked()
        band = self.band.currentData()
        how = dict(group=self.group, word=self.word.text(), element=self.element.currentData() or "", band=tuple(band) if band else None,
                   special=self.special.currentData() or "", order=self.order.currentData() or "")
        picking = view == "do" and (self.sent is None or self.sent.report is None)
        opened, wide = "" if view in HANDS or picking else self.picked, self.list.viewport().width()
        key = id(self.data), view, picking, self.op, tuple(how.values()), opened, wide
        if key != self._sifted:                                # 只是窗口拉高、勾了一只，不用重新挑
            self._sifted, rows = key, self.data.rows
            if view in HANDS or picking:                       # 照着做的，一间一间走最省事
                wanted = self._available() if picking else set(self.data.sheets.get(view, ()))
                found = sorted((one for one in rows if one.pet in wanted), key=ORDERS["place"])
            elif view == "do":                               # 结果那一张只写作业的回话
                found = []
            else:
                found = sift(rows, **how)
            moved = (opened, wide) != (self.paint.open, self.paint.wide)
            self.paint.open, self.paint.wide, self.paint.grouped = opened, wide, bool(self.group)
            self.list.setUniformItemSizes(not opened)          # 没有点开的，每行一样高，两千行也只量一次
            self.list.show_rows(found, opened)
            if moved:
                self.list.doItemsLayout()
                if opened:
                    self.list.scrollTo(self.list.currentIndex())
        self.paint.picking = picking
        self.paint.ticks = self.wanted if picking else self.ticks[view] if view in HANDS else None
        if view in HANDS:
            self.list.pick(self.at)
        elif picking and not self.list.currentIndex().isValid():
            self.list.setCurrentIndex(self.list.rows.index(0, 0))
        self.list.viewport().update()
        listed, some = ready and (view in ("", *HANDS) or picking), bool(self.list.rows.rows)
        self.list.setVisible(listed and some)
        self.none.say(t("box.no_match" if asked else "box.none_here") if listed and not some else "")
        self.sift.setText(t("box.sift_on", n=asked) if asked else t("box.sift"))
        self.clear.setVisible(bool(asked))
        self.gap.setVisible(ready and not view and not some)

    def said(self, one) -> str:
        """读屏软件念的，点开了就把细的也念出来。"""
        words = [one.name, one.special or "", one.about, one.place, t(f"box.g_{one.group}")]
        if self.view in HANDS:
            words.append(t("box.h_done" if one.pet in self.ticks[self.view] else "box.h_todo"))
        elif self.view == "do":
            words.append(t(f"box.s_on_{self.op}" if one.pet in self.wanted else f"box.s_off_{self.op}"))
        elif self.paint.is_pinned(one):
            words.append(t("box.pin"))
        return "，".join(filter(None, words)) + "。" + "；".join(self.paint.lines(one) if one.id == self.picked else one.why[:1])

    # ---- 照着现在的样子画 ----
    def seen(self, errand) -> tuple:
        return (*super().seen(errand), self.group, self.picked, self.sieving, str(self.settings), str(self.ticks), self.each.isChecked(),
                self.op, sorted(self.wanted), self.sent and self.sent.report, self.view == "do" and self.behind.busy,
                self._allowed(self.op or self.view))

    def draw(self, errand) -> None:
        box, state = self.data, self.state
        if self.sent is None and self.view and state != "reading" and (state in ("nodata", "broken", "newer", "failed")
                or self.view != "ask" and state != "ready" or self.view in HANDS and not box.sheets[self.view]):
            self.view = ""
            self._put_away()
        nod = self.view == "nod"
        self.what.setText(t(f"box.s_first_{self.op}", n=self.agreed.count) if nod else t(self.WHAT))
        self.go.setText(t(f"box.s_yes_{self.op}", n=self.agreed.count) if nod else t("box.start"))
        self.each_line.setVisible(not nod)
        asking, view, ready = self._draw_reading(errand), self.view, state == "ready"
        hand, main, doing = view in HANDS, ready and not view, view == "do"
        plan, over = doing and self.sent is None, doing and self._over()
        # 作业回话也会逐只列原因，和下面的明细一起滚，不能把「收起来」挤出去。
        if over and self.box.indexOf(self.sub) >= 0:
            self.page.insertWidget(self.page.indexOf(self.told), self.sub)
        elif not over and self.page.indexOf(self.sub) >= 0:
            self.box.insertWidget(self.box.indexOf(self.warn), self.sub)
        self.top.setVisible(over or ready and not hand and not asking and not doing)
        self.line.setVisible(not over)
        self.again.setText(t("box.go" if over else "box.again"))
        self.rules.setVisible(view != "rules" and not over)
        if state == "nodata":
            self._no_data("box.nodata", "box.missing_boxes")
        else:
            self.big.say("" if asking or ready and not hand or self.reading and state == "never" else t(f"box.h_{view}_title" if hand else f"box.{state}"))
            self.sub.say("" if asking else self._sub(state, hand))
        self.warn.say(lines(self._missed(errand), *self._warnings(box)) if main or state == "never" and not asking else "")
        self.give_up.setVisible(main and bool(box.lost))
        if ready:
            self.line.setText(t("box.seen", when=when(box.at), n=len(box.boxes), k=len(box.rows)) + box.rare + "。")
            for group, tile in self.tiles.items():
                tile.show_count(box.counts.get(group, 0), self.group == group)
                tile.squash(self.height() < 420)
        self.groups.setVisible(main or view == "rules")
        self.note.setText(self._note(box) if main else "")
        self.open_all.setVisible(main and self.group == rules.CHECK and box.icons and not self.reading)
        self.note_row.setVisible(main)
        self.finder.setVisible(main and bool(box.rows))
        self.sieve.setVisible(main and self.sieving)
        self.told.say("")
        if doing:
            self._draw_send(box)
        self.area.setVisible(asking or over or view in ("rules", "lost") or bool(self.told.text()))
        self.question.setVisible(view == "lost")
        if view == "rules":
            self._draw_rules()
        if self.rule_page is not None:
            self.rule_page.setVisible(view == "rules")
        one = self._one() if main else None
        self.pin_one.setVisible(one is not None)
        if one is not None:
            self.pin_one.setText(t("box.unpin_one" if self.paint.is_pinned(one) else "box.pin_one"))
        self.settle_one.setVisible(one is not None and one.doubt)
        for op, button in zip(HANDS, (self.lock, self.release)):
            count = len(box.sheets[op]) if main and one is None else 0
            button.setVisible(count > 0)
            button.setText(t(f"box.h_{op}", n=count))
        for button in (self.default, self.done):
            button.setVisible(view == "rules")
        self.set_aside.setVisible(state == "broken" and not doing)
        self.first.setVisible(state == "never" and not view and not self.reading)
        self.retry.setVisible(state in ("nodata", "failed") and not doing and self.notice.role != "other")
        self.retry.setText(t("box.try_again" if state == "failed" else "box.look_again"))
        offer = LOCK_ON and hand and self._allowed(view) and any(pet not in self.ticks[view] for pet in box.sheets[view])
        self.let.setText(t(f"box.s_open_{view}") if offer else "")
        self.let.setVisible(offer)
        self.send.setVisible(plan)
        self.tick_all.setVisible(plan and not actions.counting() and self.wanted != self._available())
        self.shut.setVisible(hand or over)
        self._sift()
        self._room(*((self.note_row, self.warn, self.foot) if main else (self.area,) if plan else ()))

    def _draw_send(self, box) -> None:
        """交给软件的那张：挑、正在做、做完以后。"""
        report = self.sent and self.sent.report
        if report is not None:
            self.big.say(t("box.s_over" if report.ok else "box.s_part"))
            self.sub.say(report.text)
            self.told.say("\n".join(report.missing))
            return
        self.big.say(t(f"box.s_title_{self.op}"))
        if self.sent is not None:
            return
        n, count, cannot = len(self.wanted), actions.counting(), self._cannot()
        old = int((time.time() - box.at) // 86400)
        what = f"box.s_what_{self.op}" if self._back_desk() else f"box.s_what_desk_{self.op}"
        self.sub.say(t("state.count.say", n=count) if count else t(what, n=n, k=self._estimate()) if n else t("box.s_none"))
        self.warn.say(lines(t("box.s_trial"), t("box.old", n=old) if old > 0 else "", self.refused or cannot, "" if box.icons else t("box.noicons")))
        self.told.say(box.past)
        self.send.setText(t(f"box.s_go_{self.op}", n=n))
        self.send.setEnabled(bool(n) and not count and not cannot and box.icons and not self.behind.busy and self._allowed(self.op))

    def _sub(self, state: str, hand: bool) -> str:
        """大一点的那句下面的说明。"""
        if self.reading and state == "never":
            return t("box.wait")
        self.retry.setEnabled(True)
        if state in ("never", "broken", "failed"):
            return t(f"box.{state}_note")
        if not hand:
            return ""
        wanted, done, cap = self.data.sheets[self.view], self.ticks[self.view], self.settings["daily"]
        left = sum(pet not in done for pet in wanted)
        room = t("box.h_cap", n=max(0, cap - self.data.today - len(wanted) + left), cap=cap) if self.view == "release" else ""       # 刚勾的也算放掉了
        mind = self.data.note + "。" if self.view == "release" and self.data.note else ""
        return t("box.h_left", n=left) + "。" + room + mind + t(f"box.h_{self.view}_note") if left else t("box.h_all")

    def _warnings(self, box) -> list:
        if box is None or box.state != "ready":
            return [t("box.noicons")] if box is not None and not box.icons else []
        seen, now, said = dict(box.boxes), time.time(), []
        old = [room for room, at in seen.items() if now - at > rules.FRESH_S]
        if len(seen) < ROOMS and not box.whole:
            said.append(t("box.unseen", n=len(seen), k=ROOMS - len(seen)))
        if len(old) == len(seen):
            said.append(t("box.old", n=max(1, int((now - box.at) // 86400))))
        elif old:
            said.append(t("box.old_some", n=len(old)))
        if box.lost:
            said.append(t("box.lost", n=len(box.lost), names="、".join(f"{name}（{place}）" for _pet, name, place in box.lost[:3])))
        return said + [t("box.noicons")] * (not box.icons)

    def _note(self, box) -> str:
        """这一类是怎么分出来的。"""
        if self.group != rules.RELEASE:
            return t(f"box.n_{self.group or 'all'}") + (t("box.n_keep_dim") if self.group == rules.KEEP and dict(box.kinds["special"]).get("dim") else "")
        if not box.counts.get(rules.RELEASE):
            busy = t("box.n_release_busy") if store.FIELDS["duty"].label in box.blind else ""
            return t("box.n_release_blind", names="、".join(box.blind), n=len(box.blind)) + busy if box.blind else t("box.n_release_none")
        if not (today := len(box.sheets["release"])):
            return t("box.n_release_hold", why=box.note)
        more, later = box.most - today, today + box.left - box.most
        rest = (t("box.n_release_more", n=more) if more else "") + (t("box.n_release_later", n=later) if later else "")
        return (t("box.n_release_left", n=today) + rest if rest else t("box.n_release")) + (box.note + "。" if box.note else "")


# ---- 家园分工 ----
class HomeworkPanel(Reading):
    """家园分工：两套摆法并排，选一套，逐条写着换谁、在哪、多多少。不要的勾掉，马上重排；照着自己摆的单子，做一步勾一步。
    让软件照单子派是试验，收在最下面一行：先摊开单子（send），点「照这个派」才动，第一次再说清楚一遍（nod）；做完写每一处怎么样了，能换回去。"""
    ERRAND, NAME, WHAT = "home_read", "homework.title", "homework.ask_what"
    SEND = SEND
    MORE, ASKS = (SEND,), ("ask", "send", "nod")
    HAND = "by_hand.json"              # 照着自己摆做到哪了，存在看到的家园旁边
    NEVER, WHERE, FIRST, BEST = "homework.never_note", "homework.h_where", "homework.s_first", "homework.best_now"        # 两条路说法不一样的几句
    sheet = staticmethod(sheet)
    PATH = store.PATH.parents[1] / "home" / "now.json"         # 和 channel/work.py 的 HOME_FILE 是同一个，测试会对
    ROW = 88                           # 一整条四行，露得出三行

    def __init__(self):
        super().__init__()
        self.recall()
        self.top = row_of(self.line, self.again, stretch=0)
        self.few, self.most, self.ways = Choice(), Choice(), QWidget()
        ways = QHBoxLayout(self.ways)
        ways.setContentsMargins(0, 0, 0, 0)
        ways.setSpacing(8)
        for button, way in ((self.few, "small"), (self.most, "best")):
            button.clicked.connect(lambda _=False, way=way: self._pick_way(way))
            ways.addWidget(button, 1)
        self.total, self.stray, self.where = Text(face="small"), Text(face="small", ink="text2"), Text(t(self.WHERE), "small", "text2")
        self.missing, self.guesses, self.unsure = Text(face="small", ink="text2"), Text(face="small", ink="text2"), QWidget()
        column = QVBoxLayout(self.unsure)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(6)
        for title, said in (("homework.doubts_title", self.missing), ("homework.guess_title", self.guesses)):
            column.addWidget(Text(t(title), "panel"))
            column.addWidget(said)
        self.hand, self.tick_all, self.doubts = small("", lambda: self.turn("hand"), "primary"), small(t("homework.tick_all"), lambda: self._skip(set())), Link()
        self.doubts.clicked.connect(lambda: self.turn("doubts"))
        self.trial, self.told = Link(t("homework.s_open")), Text(face="small", ink="text2")
        self.trial.clicked.connect(lambda: self.turn("send"))
        self.send, self.undo = small("", self._send, "primary"), small(t("homework.s_undo"), self._undo)
        self._lay((self.top, self.big, self.busy, self.sub, self.where, self.warn, self.ways, self.total, self.stray), (self.unsure, self.told), PlacePaint(),
                  (self.hand, self.tick_all, self.first, self.retry, self.no, self.go, self.send, self.undo, self.shut, self.trial, self.doubts))

    def recall(self) -> None:
        self.file = JsonFile(Path(self.PATH).with_name(self.HAND), 1)
        saved = self.file.load()
        words = lambda key: {str(one) for one in saved[key]} if isinstance(saved.get(key), list) else set()
        self.at, self.way = str(saved.get("at") or ""), "best" if saved.get("way") == "best" else "small"      # at：下面几样说的是哪一次看到的家园
        self.skip, self.done, self.view = words("skip"), words("done"), "hand" if saved.get("hand") is True else ""
        self.off, self.row, self._read = {}, "", None          # off：刚点的、还没重排好；row：最后点的那一行；_read：手上这份是文件哪个时候的
        self.undone, self.was = str(saved.get("undone") or ""), ""       # undone：哪一回是「换回去」，不再劝他把它也换回去；was：开始以前，账本上最近的是哪一回
        self._put_away()

    # ---- 后台排 ----
    def job(self):
        if self.state == "ready" and self.stamp == self._read:
            return partial(again, self.data, sorted(self.skip), self.PATH)
        return partial(arrange, self.PATH, self.ROOT, sorted(self.skip))

    def loaded(self, got) -> None:
        if self.behind.next is not None:
            return
        moved = self._read not in (None, self.stamp) or (self.view == "hand" and self.state == "ready" and got is not None and got.state == "ready"
                                                         and got.ways[self.way].card != self.data.ways[self.way].card)       # 摊着单子的时候在仓库里标了「别动」
        self.data, self._read, self.off = got or Work("broken"), self.stamp, {}
        if self.sent is not None and self.back and self.data.past not in ("", self.was):
            self.undone = self.data.past
            self._keep()
        if self.state == "ready" and self.data.at != self.at:
            self._new_list()
        elif moved:                                            # 没有重新看过，是软件替他换了几处：「照着自己摆」是新的一张，勾过的不算了
            self.done = set()
            self._keep()
        self.sync()

    def _new_list(self) -> None:
        """又看过一遍了。勾掉哪几处、做到哪一步，说的都是上一次的样子，重新来。"""
        over = self.sent is not None and self.sent.report is not None       # 软件派完的那一张写着哪处没换、为什么，等他自己收起来
        again_, told = bool(self.skip), self.view in ("hand", "send", "nod") and not over
        self.at, self.skip, self.done, self.view = self.data.at, set(), set(), "" if told else self.view
        if not over:
            self._put_away()
        self._keep()
        if told:
            tell(self, t("homework.h_new"))
        if again_:
            self.load()

    def _keep(self) -> None:
        self.file.save({"at": self.at, "way": self.way, "skip": sorted(self.skip), "done": sorted(self.done), "hand": self.view == "hand", "undone": self.undone})

    # ---- 点了以后 ----
    def turn(self, view: str) -> None:
        was = self.view
        if view not in ("send", "nod"):
            self._put_away()
        super().turn(view)
        if "hand" in (was, view):
            self._keep()                                       # 单子摊着的时候关了软件，下次打开还摊着
        if self.view == "send" and self.sent is None:
            self.behind.run(self.job, self.loaded)             # 上一回可能是别的页上的那一份派的，这一份还不知道

    def doors(self) -> dict:
        return super().doors() | {"hand": (self.hand, self.list), "doubts": (self.doubts, self.shut), "send": (self.trial, self.no), "nod": (self.send, self.no)}

    def _pick_way(self, way: str) -> None:
        if way != self.way:
            self.way, self.done = way, set()
            self._keep()
        self._drawn = None                                     # 点一下它自己先翻过去了，照选着的重画
        self.sync()

    def _skip(self, skip: set) -> None:
        self.off |= {id: id not in skip for id in skip ^ self.skip}
        self.skip, self.done = skip, set()
        self._keep()
        self.behind.run(self.job, self.loaded)
        self.sync()

    def press(self, one) -> None:
        if self.view == "send":                                # 交给软件的那一张只看，要去掉哪一处，回前面勾掉
            return
        self.row = one.id
        if self.view != "hand":
            self._skip(self.skip ^ {one.id})
            return
        self.done = self.done ^ {one.id}
        self._keep()
        self.sync()

    # ---- 让软件照单子派 ----
    def _put_away(self) -> None:
        """back：摊着的是「换回去」那一张；agreed：点了头的那一张；sent：交代下去的那件作业。收起来就都忘掉。"""
        if actions._run.launch == self._begin_send:            # 换了号，没数完的不用数了。别处正在数的不归这里管
            actions.cancel_count()
        self.back, self.agreed, self.sent = False, None, None

    def _card(self):
        """摊着的是哪一张：交代下去了就还是那一张，不然照现在选的那套，或者照上一回的换回去。没有是 None。"""
        if self.sent is not None:
            return self.agreed
        return None if self.state != "ready" else self.data.back if self.back else self.data.ways[self.way].card

    def _undo(self) -> None:
        """摊开「换回去」那一张，照样要他点头。"""
        self._put_away()
        self.back = True
        self.turn("send")

    def _send(self) -> None:
        """「照这个派」，派的就是眼前这一张。没打风险的勾、第一次用，先再说清楚一遍。"""
        if not self.settled or self._cannot():
            return
        self.agreed = self._card()
        if consent.risk(find("AIControlTask")) and consent.given(*actions.SENDING):
            self._off()
        else:
            self.turn("nod")

    def _go(self) -> None:
        if self.view != "nod":
            super()._go()
        elif self.settled and not self._cannot():
            if consent.agree(*actions.SENDING):
                self._off()
            else:
                self.refused = t("hunt.not_kept")
                self.sync()

    def _no(self) -> None:
        actions.cancel_count()
        self.turn("send" if self.view == "nod" else "")

    def _off(self) -> None:
        self.refused = ""
        actions.when_ready(self._begin_send)
        self.sync()

    def _begin_send(self) -> None:
        """拿一张凭证，交代下去。没收下的，凭证收回来。"""
        from src.kibo.home import dispatch
        self.refused = self._cannot()
        if self.agreed is not None and not self.refused and consent.given(*actions.SENDING):       # 数数的这几秒里换了游戏号、又看过一遍家园、收回了同意，点了头的那一张就不算了
            task, ticket, self.was = find("AIControlTask"), dispatch.agree(self.agreed), self.data.past
            self.refused = self._refusal(task.run_errand(self.SEND, ticket=ticket))
            if self.refused:
                dispatch.withdraw(ticket)
            else:
                self.view, self.sent = "send", task.errand
        if isValid(self):
            self.sync()

    def hot(self):
        return ("send", self._card()) if self.view == "send" and self.sent is None else None

    def how_long(self) -> str:
        return t("box.time_guess", n=self._spell(self.agreed)) if self.view == "nod" and self.agreed is not None else super().how_long()

    @staticmethod
    def _spell(card) -> int:
        """大约几分钟：打开家园、把建筑看一遍一分钟，每处一分钟，都是估的。"""
        return 1 + len(card.moves)

    @staticmethod
    def _told(rows) -> str:
        from src.kibo.home import dispatch
        return dispatch.told(rows)

    def progress(self, errand) -> str:
        if errand is not self.sent:
            return super().progress(errand)
        return t("homework.s_putting" if self.back else "homework.s_sending", said=errand.said.rstrip("。") or t("state.chore.start").rstrip("。"))

    def said(self, one) -> str:
        if self.view == "send":
            return "。".join((*((t("homework.s_nth", n=one.mark),) if one.mark not in ("", OK) else ()), one.title, *(words.rstrip("。") for words, _face, _ink in one.lines)))
        on = self.paint.on(one)
        state = t("box.h_done" if on else "box.h_todo") if self.view == "hand" else t("homework.s_on" if on else "homework.s_off")
        return "。".join((state, one.title, *(words for words, _face, _ink in one.lines)))

    # ---- 照着现在的样子画 ----
    def seen(self, errand) -> tuple:
        return (*super().seen(errand), self.way, sorted(self.skip), sorted(self.done), sorted(self.off.items()), self.back, self.sent and self.sent.report,
                self.view == "send" and self.behind.busy)

    def sync(self) -> None:
        was = self.reading
        super().sync()
        errand = self._errand()
        if was and not self.reading and errand is not None and errand.name == self.SEND and errand is not self.sent:
            tell(self, errand.report.text)                     # 做的时候换了游戏号，单子跟着收起来了：怎么收场的，别处也没写，这里说一声

    def draw(self, errand) -> None:
        work, state = self.data, self.state
        way = work.ways[self.way] if state == "ready" else None
        if self.view and state != "reading" and (state == "nodata" or self.view != "ask" and state != "ready" or self.view == "hand" and not way.todo
                                                 or self.view in ("send", "nod") and self._card() is None):
            self.view = ""
            self._put_away()
        self.what.setText(t(self.FIRST if self.view == "nod" else self.WHAT))
        self.go.setText(t("homework.s_yes" if self.view == "nod" else "box.start"))
        asking, view, ready = self._draw_reading(errand), self.view, state == "ready"
        hand, send, main = view == "hand" and ready, view == "send" and ready, ready and not view
        self.top.setVisible(main)
        left = sum(step.id not in self.done for step in way.todo) if hand else 0
        if state == "nodata":
            self._no_data("homework.nodata", "homework.missing")
        else:
            self.big.say("" if asking or ready and not hand or self.reading and state == "never" else t("homework.h_title" if hand else f"homework.{state}"))
            self.sub.say("" if asking else self._sub(work, way, main, hand, left))
        self.where.setVisible(hand and left > 0)
        at = datetime.strptime(work.at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BEIJING).timestamp() if ready else 0
        old = int((time.time() - at) // 86400)
        stale = t("homework.old", n=old) if old > 0 else ""
        self.warn.say(lines(self._missed(errand), work.hole if main else "", stale if main else "", "" if work.icons else t("homework.noicons"))
                      if main or state in ("never", "broken") and not asking else "")
        if ready:
            self.line.setText(t("homework.seen", when=when(at), n=work.buildings, k=work.pets))
        self._draw_ways(work, main)
        self.total.say(way.total if main else "")
        self.stray.say(t("homework.stray", n=work.stray) if main and work.stray else "")
        self.unsure.setVisible(ready and view == "doubts")
        self.told.say("")
        if ready:
            self.missing.setText("\n".join(work.missing) or t("homework.none_missing"))
            self.guesses.setText("\n".join(work.guesses))
            self.doubts.setText(t("homework.doubts", n=len(work.missing) + len(work.guesses)))
        rows = self._draw_send(work, stale) if send else ()
        self.area.setVisible(asking or ready and view == "doubts" or bool(self.told.text()))
        self._draw_list(way, main, hand, rows)
        self.hand.setText(t("homework.hand", n=way.count if ready else 0))
        self.hand.setVisible(main and way.count > 0)
        self.tick_all.setVisible(main and bool(self.skip))
        self.doubts.setVisible(main)
        self.first.setVisible(state in ("never", "broken") and not view and not self.reading)
        self.retry.setVisible(state == "nodata" and self.notice.role != "other")
        plan, over = send and self.sent is None, send and self.sent is not None and self.sent.report is not None
        self.trial.setVisible(SEND_ON and main and (way.count > 0 or work.back is not None))
        self.send.setVisible(plan and bool(self._card().moves))
        self.undo.setVisible((plan or over) and not self.back and work.back is not None and work.past != (self.was if over else self.undone)
                             and not self.behind.busy and not actions.counting())       # 这一回一处都没点的，账本上还是更早那一回
        self.undo.setText(t("homework.s_undo_now" if over else "homework.s_undo"))
        self.shut.setVisible(hand or ready and view == "doubts" or over)
        self._room(*((self.stray, self.total, self.trial, self.doubts) if main else (self.where,) if hand else (self.area,) if plan else ()))

    def _draw_send(self, work, stale: str) -> tuple:
        """交给软件派的那一张：点之前、正在做、做完了。返回要列的几条。"""
        from src.kibo.home import dispatch
        card, count, report = self._card(), actions.counting(), None if self.sent is None else self.sent.report
        went, yours = report.value or () if report is not None else (), t("homework.s_yours", n=len(card.left)) if card.left else ""
        self.big.say(t("homework.s_title_back" if self.back else "homework.s_title") if report is None else t("homework.s_over" if report.ok else "homework.s_part"))
        if self.sent is None:
            cannot = self._cannot()
            self.sub.say(t("state.count.say", n=count) if count else
                         t("homework.s_what" if self._back_desk() else "homework.s_what_desk", n=len(card.moves), k=self._spell(card)) + yours if card.moves else
                         t("homework.s_none" if card.left else "homework.s_nothing"))
            self.warn.say(lines(t("homework.s_trial_some" if work.past else "homework.s_trial") if card.moves else "", stale, self.refused or cannot if card.moves else "",
                                "" if work.icons else t("homework.noicons")))
            self.told.say(work.past)
            self.send.setText(t("homework.s_go_back" if self.back else "homework.s_go"))
            self.send.setEnabled(not count and not cannot and work.icons and not self.behind.busy)       # 正在重排的，眼前这一张马上要换
        elif went and report.ok:
            kept = sum(row["state"] == dispatch.KEPT for row in went)
            self.sub.say(self._told(went) + (t("homework.s_rest", n=kept) if kept else "") + yours)
        elif report is not None:
            self.told.say(report.text)
        return () if report is not None and not went else self.sheet(card, went)

    def _sub(self, work, way, main: bool, hand: bool, left: int) -> str:
        """大一点的那句下面的说明。平时没有要换的，在这里写为什么。"""
        if self.reading and self.state == "never":
            return t("box.wait")
        if self.state == "never":
            return t(self.NEVER)
        if hand:
            return t("homework.h_left", n=left) + "。" if left else t("homework.h_all")
        if not main or way.count:
            return ""
        return t("homework.all_off" if self.skip else self.BEST if work.anyone else "homework.no_pets")

    def _draw_ways(self, work, main: bool) -> None:
        few, most = (work.ways["small"], work.ways["best"]) if main else (None, None)
        self.ways.setVisible(main and most.count > 0)
        if not main or not most.count:
            return
        two = few.count < most.count                           # 两套要改的一样多，就只摆一张，不让人选两个一样的
        self.most.setVisible(two)
        if two:
            self.few.show_choice(t("homework.few", n=few.count), t("homework.few_most" if few.share >= .95 else "homework.few_note"), self.way == "small")
            self.most.show_choice(t("homework.most"), t("homework.most_note", n=most.count), self.way == "best")
        else:
            self.few.show_choice(t("homework.only", n=most.count), t("homework.only_note"), True)

    def _draw_list(self, way, main: bool, hand: bool, sent=()) -> None:
        """sent 是交给软件派的那一张上的几条，只看不能点。"""
        rows = way.todo if hand else [replace(one, on=self.off[one.id]) if one.id in self.off else one for one in way.rows] if main else sent
        self.paint.ticks, wide = self.done if hand else None, self.list.viewport().width()
        moved, self.paint.wide = wide != self.paint.wide, wide
        self.list.setVisible(bool(rows))
        self.list.viewport().setCursor(Qt.CursorShape.ArrowCursor if sent else Qt.CursorShape.PointingHandCursor)
        self.list.show_rows(list(rows), "" if sent else self.row)
        if moved:
            self.list.doItemsLayout()
        self.list.viewport().update()


class CrewPanel(HomeworkPanel):
    """家园分工，现在用的这一块：照主人的走法，只在家园中枢里撤一只、补一只，谁去哪座让游戏自己派（约定见 docs/spec/home.md「在中枢里换」）。
    一座一座精确派驻的老路还是 HomeworkPanel，退回去只要把 registry.py 里的这一块换回它。"""
    ERRAND, WHAT, SEND, HAND = "home_crew", "homework.c_ask", SWAP, "crew_hand.json"
    MORE = (SWAP,)
    PATH = store.PATH.parents[1] / "home" / "crew.json"        # 和 channel/work.py 的 CREW_FILE 是同一个，测试会对
    NEAR = "petbox/petbox.sqlite",     # 哪几种标了「别动」在仓库的清单里
    NEVER, WHERE, FIRST, BEST = "homework.c_never", "homework.c_where", "homework.c_first", "homework.c_best"
    sheet = staticmethod(swap_sheet)

    def __init__(self):
        self.whole = flip(lambda _on: self.sync())
        self.whole_line = Line(t("homework.c_whole"), self.whole, t("homework.c_whole_note"))
        super().__init__()
        self.beside = Behind()

    def turn(self, view: str) -> None:
        super().turn(view)
        self._unsettle()

    def press(self, one) -> None:
        super().press(one)
        self._unsettle()

    def _unsettle(self) -> None:
        """照着自己换的，软件看不到换没换：单子一摊开，就不再当要换上去的那几种闲着，放生的单子靠这个挡。"""
        if self.view == "hand":
            from src.kibo.channel import work
            species, root = {move.into.species for move in self.data.ways[self.way].card.moves}, Path(self.PATH).parents[1]
            self.beside.run(lambda: lambda: work.unsettle(species, root) or True, self._unsettled)

    def _unsettled(self, done) -> None:
        if not done:
            tell(self, t("homework.c_unsettled"))

    def choices(self) -> tuple:
        return (self.whole_line,)

    def options(self) -> dict:
        return {"whole": self.whole.isChecked()}

    def minutes(self) -> int:
        from src.kibo.channel import work
        return super().minutes() + (work.KINDS["home_read"].minutes if self.whole.isChecked() else 0)

    def job(self):
        return partial(line_up, self.PATH, self.ROOT, sorted(self.skip))

    @staticmethod
    def _told(rows) -> str:
        from src.kibo.home import crew
        return crew.told(rows)
