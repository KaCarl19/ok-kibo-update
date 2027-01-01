"""「每天刷新」：跑图、捡宝箱、捡蛋今天各做到哪了，挑几样一起做完；和首页上的那一小块。约定见 docs/spec/daily.md。

写什么都照 ui_state.Facts 算，不存「做到哪」。不按任何键：开始走 actions.do_daily，第一次要点头的、要用卡的，都在这一块里一样一样问完才开始。
捡宝箱没在游戏里试过以前（chest_book.READY 是假）整块不露，别的字里也没有它。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from itertools import pairwise
import json

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QApplication, QBoxLayout, QCheckBox, QFrame, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget
from ok.ui.qt.kit.layout import FlowLayout
from ok.ui.qt.kit.tabs import TabStrip

from src.kibo import chest_book, consent, day_plan, egg_sightings, side_way
from src.kibo.day_plan import ALL, CHEST, EGG, RUN
from src.kibo.place_text import MAPS
from src.kibo.run_index import BOTH
from src.ui import actions, look
from src.ui.egg_layer import MINUTES, first_words
from src.ui.panels import Body, Button, Feed, Link, Text
from src.ui.panels.p_home import BigButton, DeskLeft, glyph_of
from src.ui.panels.p_set import Ask, Setting, find, going, put, small
from src.ui.texts import t
from src.ui.ui_state import Button as Press, CHOICES, barred_words, day_left, day_now, far_words, has_chests, nothing_words, rest_words, stands, why_not

ICONS = {RUN: "play", CHEST: "box", EGG: "egg"}
PACE = {"xysg": (1.6, 1.6), "fls": (1.6, 1.6)}       # 一处宝箱大约几分钟：选「不管它」，选「特殊的就抓」。2026-12-24 实机连飞带看，一处平均不到 2 分钟。走远看一眼宝箱怪的那一阵另算，见 chest_min
FOLD = 150                             # 问话的时候，上面那几块剩不到这么高就先让开
GONE = "stop_all", "cancel_count"
WHYS = "abroad", "ground", "far"              # stands 说的里头，去不了的那几种，各有一句短的（daily.tick_…）


# ---- 只算，不画 ----
def shown() -> tuple:
    """现在有哪几样。"""
    return tuple(kind for kind in ALL if kind != CHEST or chest_book.READY)


def picked_this_round() -> dict:
    """这一轮在每张图上捡了几个蛋。只看记着的，不读地形。"""
    try:
        start, kept = egg_sightings.round_of(egg_sightings.now()), json.loads(egg_sightings.FILE.read_text(encoding="utf-8"))
        return {region: sum(state == egg_sightings.TAKEN and datetime.fromisoformat(at) >= start for state, at in rows.values()) for region, rows in kept.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def time_words(minutes: int) -> str:
    if not minutes:
        return ""
    return t("daily.minutes", n=minutes) if minutes < 60 or not minutes % 60 else t("daily.hours", h=minutes // 60, n=minutes % 60)


def _run_minutes(f, name: str, runs) -> int:
    """跑这几张图（(图, 从第几段), …）大约几分钟，停在半路的按还剩几段折算。说不出来是 0。"""
    spent = {value: minutes or 0 for value, minutes, _sure in f.spent}
    totals = {region: total for region, _one, total in f.flights}
    if len(runs) > 1 and all(seg <= 1 for _region, seg in runs):
        return spent.get(BOTH, 0)
    share = lambda region, seg: (totals[region] - seg + 1) / totals[region] if seg > 1 and totals.get(region, 0) >= seg else 1.
    each = [spent.get(MAPS[region], 0) * share(region, seg) for region, seg in runs]
    return round(sum(each)) if all(each) else 0


def chest_min(region, one, count, slow=False) -> float:
    """这张图上 count 处宝箱大约几分钟。one 是 chest_book.Tally，碰到宝箱怪走远看一眼的那一阵平均到每一处记在它的 look 里。"""
    return (PACE[region][slow] + one.look) * count


def minutes_of(f, name: str) -> dict:
    """还剩的每一样大约几分钟。"""
    left, slow = day_left(f, name), f.mimic != "leave"
    chest = sum(chest_min(region, one, one.left, slow) for region, one in f.stock if region in left.chest)
    egg = sum(count for region, count, _took in f.nests if region in left.egg) * MINUTES
    return {RUN: _run_minutes(f, name, left.run), CHEST: max(1, round(chest)) if chest else 0, EGG: max(1, round(egg)) if egg else 0}


@dataclass(frozen=True)
class Card:
    """一样写什么。go 是空的就没有按钮。"""
    say: str
    what: str
    time: str = ""
    go: Press | None = None


def _press(text: str, name: str, kind: str, on: bool = True, again: bool = False) -> Press:
    return Press(text, "look_again" if again else "do_daily", (name, kind), "plain", on)


def run_card(f, name: str) -> Card:
    maps, left = day_plan.maps_of(name), day_left(f, name).run
    halted, fresh, done = [row for row in left if row[1] > 1], [region for region, seg in left if seg <= 1], [region for region in maps if region not in dict(left)]
    if not left:
        say, runs = t("daily.run_all"), tuple((region, 1) for region in maps)
        go = _press(t("daily.run_again_both") if len(maps) > 1 else t("daily.run_again", map=MAPS[maps[0]]), name, RUN, again=True)
    else:
        runs, way = left, "on" if halted else "go"
        say = (t("daily.run_part", done=MAPS[done[0]], left=MAPS[fresh[0]]) if done and fresh else
               t("daily.run_part_stopped", done=MAPS[done[0]], map=MAPS[halted[0][0]], seg=halted[0][1]) if done and halted else
               "，".join(t("daily.run_stopped", map=MAPS[region], seg=seg) for region, seg in halted) or t("daily.run_none"))
        go = _press(t(f"daily.run_{way}_both") if len(left) > 1 else t(f"daily.run_{way}", map=MAPS[left[0][0]]), name, RUN)
    time = time_words(_run_minutes(f, name, runs))
    if working(f) and f.at == RUN and f.seg and f.total and f.maps:                # 正飞着，不能写「还没跑」「停在」
        flown = "、".join(MAPS[region] for region in done if region != f.maps[-1] and not f.again)
        say = t("daily.run_now_done" if flown else "daily.run_now", done=flown, map=MAPS.get(f.maps[-1], ""), seg=f.seg, total=f.total)
        return Card(say, t("daily.run_what"), time, go)
    return Card(say, t("daily.run_what"), t("daily.run_from", seg=halted[0][1], time=time) if time and len(left) == 1 and halted else time, go)


def chest_map(f, name: str) -> str:
    """「看在哪」开哪张图：两张一起的，开还没看完的头一张。"""
    left = {region: one.left for region, one in f.stock}
    maps = day_plan.maps_of(name)
    return next((region for region in maps if left.get(region)), maps[0])


def chest_card(f, name: str) -> Card:
    if not has_chests(f, name):
        return Card(t("daily.chest_unknown"), barred_words(f, CHEST, name), "", _press(t("daily.chest_go"), name, CHEST, on=False))
    rows = [one for region, one in f.stock if region in day_plan.maps_of(name)]
    total = lambda key: sum(getattr(one, key) for one in rows)
    opened, left, odd = total("opened"), total("left"), total("odd")
    say = t("daily.chest_none", left=left) if not total("looked") and left else t("daily.chest_some", n=opened, left=left) if left else t("daily.chest_all", n=opened)
    for key, n in (("daily.chest_odd", odd - total("special")), ("daily.chest_special", total("special"))):           # 旁边有特殊奇波的单说：不是没看清，他多半要自己去
        if n:
            say += "，" + t(key, n=n)
    why = barred_words(f, CHEST, name)
    look = not left and odd > 0
    go = _press(t("daily.chest_look" if look else "daily.chest_over" if not left else "daily.chest_on" if total("looked") else "daily.chest_go"), name, CHEST,
                on=bool(left or look) and not why_not(f, CHEST, name), again=look)
    return Card(say, why or t("daily.chest_what", n=round(total("daily"))), time_words(minutes_of(f, name)[CHEST]), go)


def on_map(f, now, name: str, kind: str) -> tuple:
    """宝箱、蛋后面那两行字：(第一行写什么, 点了看哪张图, 有没有「不画了」)。now 是旁边那张地图现在的样子（MapTab.shown），眼前没有是 None。
    正看着这一样的，第一行换成看另一张。"""
    maps = [region for region in MAPS if region in ({region for region, _one in f.stock} if kind == CHEST else {row[0] for row in f.nests if row[1]} | {region for region, _why in f.far})]
    if not maps:
        return "", "", False
    here, looked, drawn = now or (None, "", ())
    others = [region for region in maps if region != here]
    if kind == looked and others:
        return t("daily.other_map"), others[0], True
    first = chest_map(f, name) if kind == CHEST else next((region for region in day_plan.maps_of(name) if region in maps), maps[0])
    return t("daily.chest_where"), first, kind in drawn


def _where(rows) -> str:
    return "，".join(t("daily.egg_at", map=MAPS[region], n=left) for region, left, _took in rows if left)


def egg_card(f, name: str) -> Card:
    rows = [row for row in f.nests if row[0] in day_plan.maps_of(name)]
    left, took = sum(row[1] for row in rows), sum(row[2] for row in rows)
    how, far = stands(f, EGG, name), sum(region in day_plan.maps_of(name) and region not in f.bare for region, _why in f.far)
    say = (t("daily.egg_known", n=left, where=_where(rows)) if left else t("daily.egg_done", n=took) if took else t("daily.egg_only_far", n=far) if how == "far" else
           t("daily.egg_more", n=far) if how == "unknown" and far else t("daily.egg_unknown" if day_left(f, name).run else "daily.egg_unseen", when=egg_sightings.next_day()))
    able = not why_not(f, EGG, name) and EGG in _todo(day_now(f, name, (EGG,)))
    return Card(say, barred_words(f, EGG, name) or far_words(f, name) or t("daily.egg_what"), time_words(minutes_of(f, name)[EGG]), _press(t("daily.egg_go"), name, EGG, on=able and not f.unpacking))


CARDS = {RUN: run_card, CHEST: chest_card, EGG: egg_card}


def _todo(day) -> tuple:
    """这一趟真有事做的是哪几样。"""
    return tuple(kind for kind, maps in zip(ALL, (day.runs, day.chest, day.egg)) if maps) if day is not None else ()


def working(f) -> bool:
    """正在做的就是这一页开始的那一趟，数着秒、正在停也算。"""
    return f.phase != "idle" and bool(f.daily)


def taken(f) -> bool:
    """在忙别的，这会儿开始不了。"""
    return f.phase != "idle" or f.chore is not None and f.chore.ok is None or bool(f.owner or f.ai)


@dataclass(frozen=True)
class Bottom:
    """最下面那一截。ticks：哪一样 → (勾没勾, 能不能动, 旁边写什么, 那几个字的颜色)。"""
    ticks: dict
    line: str
    foot: str
    go: Press


def bottom(f, view, name: str, want) -> Bottom:
    kinds = shown()

    def idle(kind: str) -> tuple:
        """没有要做的那一样，勾旁边写什么。真做过、一处都没剩的才写「做完了」。"""
        how = stands(f, kind, name)
        return (t("daily.did"), "good") if how == "did" else (t(f"daily.tick_{how}", server=f.server), "text2") if how in WHYS else ("", "text2")
    if working(f):
        doing = f.daily[1:]
        todo = _todo(day_now(f, f.daily[0], doing))
        missed = lambda kind: kind == RUN and f.at not in ("", RUN)               # 有几段没飞成，这一趟已经在捡东西了，不会再回去飞
        mark = lambda kind: (("", "text2") if kind not in doing else (t("daily.doing"), "accent_text") if kind == f.at else
                             ("" if missed(kind) else t("daily.next"), "text2") if kind in todo or f.again else idle(kind))
        halt = next((press for press in (view.main, view.second) if press is not None and press.do in GONE), view.main)
        if view.stay is not None:                                                   # 点了停止，先问一句：同一个位置再点就真停
            stay = view.stay
            return Bottom({kind: (kind in doing, False, *mark(kind)) for kind in kinds}, f"{stay.title}。{stay.line}", "", replace(stay.buttons[1], tone="stop"))
        if halt.do == "stop_all":
            halt = Press("　".join(filter(None, (t("daily.all_stop"), f.hotkey if f.hotkey_ok else ""))), halt.do, halt.arg, halt.tone, halt.on)
        return Bottom({kind: (kind in doing, False, *mark(kind)) for kind in kinds}, "".join(f"{text.rstrip('。')}。" for text in (view.say, view.line if view.id not in ("run", "self") or f.at != RUN else "") if text), t("daily.all_stops" if f.again else "daily.all_note") + (t("state.run.pause", key=f.pause_key) if f.pause_key and f.phase == "run" and not f.hold else ""), halt)
    barred = {kind: why for kind in kinds if (why := why_not(f, kind, name))}
    want = tuple(kind for kind in kinds if kind in want and kind not in barred)
    todo, left, busy = _todo(day_now(f, name, want)), day_left(f, name), taken(f)
    note = lambda kind: idle(kind) if kind in barred or kind in want and kind not in todo else ("", "text2")
    ticks = {kind: (kind in want, not busy and kind not in barred, *note(kind)) for kind in kinds}
    called, how = lambda some: "、".join(t(f"daily.{kind}") for kind in some), day_plan.big(left, todo or want)
    if steps := [step for step in ("where", "game") if not f.ran_before and step not in f.setup]:
        go = Press(t("first.need_n", n=len(steps) + (not f.risk)), "go_home", None, "plain")
        return Bottom(ticks, t("daily.all_order", names=called(todo)) if todo else t("daily.all_none"), "", go)
    go = Press(t("daily.all_on" if how == "on" else "daily.all_go"), "do_daily", (name, *want), on=bool(todo) and f.risk and not busy)
    if busy:
        return Bottom(ticks, t("daily.busy"), "", go)
    if not todo:
        return Bottom(ticks, nothing_words(f, name, want) if want else t("daily.all_none"), "", go)
    if how == "on":
        line = t("daily.all_left", rest=rest_words(f, name, want))
    else:
        line = t("daily.all_order", names=called(todo)) + (t("daily.all_why") if RUN in todo and EGG in todo else "")
    spent = minutes_of(f, name)
    time = time_words(sum(spent[kind] for kind in todo)) if all(spent[kind] for kind in todo if kind != EGG) else ""
    later = EGG in todo and not spent[EGG]
    foot = "。".join(filter(None, (time, t("daily.all_egg_later" if later else "daily.all_note")))) + (t("daily.desk_note") if f.where == "desk" else "")
    if f.unpacking and set(todo) != {RUN}:
        go, foot = Press(go.text, go.do, go.arg, go.tone, False), t("daily.wait")
    return Bottom(ticks, line, foot if f.risk else t("daily.risk_first"), go)


# ---- 画 ----
class Block(QFrame):
    """一样：叫什么、哪天换、今天怎样、大约几分钟、一个按钮。"""

    def __init__(self, kind: str, ask):
        super().__init__()
        self.setObjectName("card")
        self.kind, self.press = kind, None
        self.icon, self.name, self.when = QLabel(), Text(t(f"daily.{kind}"), "panel", wrap=False), Text(t("daily.three" if kind == EGG else "daily.four"), "note", "text2", wrap=False)
        self.icon.setFixedSize(18, 18)
        self.say, self.what, self.time = Text(face="body"), Text(face="small", ink="text2"), Text(face="note", ink="text2", wrap=False)
        self.say.setObjectName("strong")
        self.go = small("", lambda: ask(self.press))
        head = QHBoxLayout()
        head.setSpacing(8)
        for widget in (self.icon, self.name):
            head.addWidget(widget)
        head.addStretch(1)
        head.addWidget(self.when)
        words, right = QVBoxLayout(), QVBoxLayout()
        for column, widgets in ((words, (self.say, self.what)), (right, (self.go, self.time))):
            column.setSpacing(2)
            for widget in widgets:
                column.addWidget(widget, 0, Qt.AlignmentFlag.AlignRight if column is right else Qt.AlignmentFlag(0))
            column.addStretch(1)
        self.row = QHBoxLayout()
        self.row.setSpacing(12)
        self.row.addLayout(words, 1)
        self.row.addLayout(right)
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(12, 7, 12, 8)
        self.box.setSpacing(3)
        self.box.addLayout(head)
        self.box.addLayout(self.row)
        self.box.addSpacing(2)

    def show_card(self, card: Card, on: bool) -> None:
        self.press = card.go
        self.icon.setPixmap(glyph_of(ICONS[self.kind], "accent", 18, self.devicePixelRatioF()))
        self.say.say(card.say)
        self.what.say(card.what)
        self.time.say(card.time)
        self.go.setVisible(card.go is not None)
        if card.go is not None:
            self.go.setText(card.go.text)
            self.go.setEnabled(card.go.on and on)


class Tick(QWidget):
    """一个勾，右边写做完了、正在做，或者为什么勾不了。"""

    def __init__(self, kind: str, act):
        super().__init__()
        self.box, self.note = QCheckBox(t(f"daily.{kind}")), Text(face="note", ink="text2", wrap=False)
        self.box.clicked.connect(lambda on: act(kind, bool(on)))
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(self.box)
        row.addWidget(self.note)

    def show_tick(self, on: bool, works: bool, note: str, ink: str) -> None:
        put(self.box, on)
        self.box.setEnabled(works)
        self.box.setAccessibleDescription(note)
        self.note.dress(ink=ink)
        self.note.say(note)


class DailyPanel(Setting):
    """今天的几样各做到哪了，挑几样一起做完。"""

    def __init__(self):
        super().__init__()
        left, _top, right, low = look.PANEL_PAD
        self.box.setContentsMargins(left, 6, right, low)        # 拿成小窗以后上面没有标题那一行，留一点空，字才不贴着边
        self.unfolded, self.refused, self._drawn = False, "", None
        self._asked, self._open = set(), ()                       # 外服先试过的：问过做对了没有的是哪几样；正摆着、还没答的是哪几样
        self.order, self.answers, self.firsts = None, {}, 0       # 正要开始的是哪一趟 (做哪张图, 勾着的几样, again)；几张用卡的清单他怎么答的；第一次要点头的一共几件
        self.settled = actions.Settled()
        self.region = TabStrip()
        for name, text in (("新芽山谷", "start.map_xysg"), ("弗利斯城邦", "start.map_fls"), (BOTH, "daily.map_both")):
            self.region.add_tab(name, t(text)).setAccessibleName(f"{t('daily.map')}：{t(text)}")
        self.region.current_changed.connect(lambda name: self._keep(map=name))
        self.where, holder = QBoxLayout(QBoxLayout.Direction.LeftToRight), QWidget()
        holder.setLayout(self.where)
        self.where.setContentsMargins(0, 0, 0, 0)
        self.where.setSpacing(4)
        self.where.addWidget(Text(t("daily.map"), "panel", wrap=False))
        self.where.addStretch(1)
        self.where.addWidget(self.region, 0, Qt.AlignmentFlag.AlignLeft)
        self.cards = {kind: Block(kind, self._pressed) for kind in ALL}
        self._make_mimic(self.cards[CHEST])
        self.sees, self.offs = {}, {}                             # 只是看，不动游戏：忙着、没点过头，都点得了
        for kind, do in ((CHEST, "see_day_chests"), (EGG, "see_day_eggs")):
            see, off = self.sees[kind], self.offs[kind] = Link(), Link(t("daily.map_off"))
            see.clicked.connect(lambda _on, kind=kind, do=do: self.ask(Press("", do, on_map(self.fed.facts, self.fed.map, self.region.current_key(), kind)[1])))
            off.clicked.connect(lambda _on, kind=kind: self.ask(Press("", "hide_day", kind)))
            off.setAccessibleName(f"{t(f'daily.{kind}')}：{t('daily.map_off')}")
            links = QVBoxLayout()
            links.setSpacing(0)
            for link in (see, off):
                link.setMinimumHeight(24)                         # 两行合起来和右边的按钮、时间一样高，这一块不会变高
                links.addWidget(link, 0, Qt.AlignmentFlag.AlignRight)
            links.addStretch(1)
            self.cards[kind].row.insertLayout(1, links)
        self.offs[CHEST].setToolTip(t("daily.map_key"))
        self.area, inside = QScrollArea(), QWidget()
        self.area.setWidgetResizable(True)
        self.area.setFrameShape(QFrame.Shape.NoFrame)
        self.area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        inside.setObjectName("inside")
        column = QVBoxLayout(inside)
        column.setContentsMargins(0, 0, 4, 0)
        column.setSpacing(look.ROW_GAP)
        for widget in (holder, *self.cards.values()):
            column.addWidget(widget)
        column.addStretch(1)
        self.area.setWidget(inside)
        for before, kind in ((RUN, CHEST), (CHEST, EGG)):          # 按 Tab 走的先后照眼前看到的
            for one, after in pairwise((self.edit if before == CHEST else self.cards[before].go, self.sees[kind], self.offs[kind], self.cards[kind].go)):
                QWidget.setTabOrder(one, after)
        self.box.addWidget(self.area, 1)
        self._make_bottom()
        self.question, self.talk = Ask(), QScrollArea()           # 小窗里一屏放不下的问话，自己滚
        self.talk.setWidgetResizable(True)
        self.talk.setFrameShape(QFrame.Shape.NoFrame)
        self.talk.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.talk.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        paper = QWidget()
        paper.setObjectName("inside")
        inner = QVBoxLayout(paper)
        inner.setContentsMargins(0, 0, 4, 0)
        inner.addWidget(self.question)
        inner.addStretch(1)
        self.talk.setWidget(paper)
        self.talk.hide()
        self.box.addWidget(self.talk)
        self.paint_style()

    def _make_mimic(self, block: Block) -> None:
        """碰到宝箱怪怎么办：平时一行，点「改」在原地摊开二选一。"""
        line = QFrame()
        line.setObjectName("line")
        line.setFixedHeight(1)
        self.mimic_line, self.mimic_now, self.edit = QWidget(), Text(face="small", ink="text2"), Link(t("daily.mimic_edit"))
        self.edit.setAccessibleName(f"{t('daily.mimic')}：{t('daily.mimic_edit')}")
        row = QHBoxLayout(self.mimic_line)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.mimic_now, 1)
        row.addWidget(self.edit)
        self.mimic_all, self.mimics, self.fold = QWidget(), TabStrip(), Link(t("daily.mimic_fold"))
        for key in actions.MIMICS:
            self.mimics.add_tab(key, t(f"daily.mimic_{key}")).setAccessibleName(f"{t('daily.mimic')}：{t(f'daily.mimic_{key}')}")
        self.mimics.current_changed.connect(self._pick_mimic)
        self.mimic_note = Text(face="small", ink="text2")
        flow = QWidget()
        choices = FlowLayout(flow, spacing=10)
        choices.addWidget(Text(t("daily.mimic"), "body", wrap=False))
        choices.addWidget(self.mimics)
        every = QVBoxLayout(self.mimic_all)
        every.setContentsMargins(0, 4, 0, 0)
        every.setSpacing(2)
        for widget in (flow, self.mimic_note):
            every.addWidget(widget)
        every.addWidget(self.fold, 0, Qt.AlignmentFlag.AlignLeft)
        self.edit.clicked.connect(lambda: self._unfold(True))
        self.fold.clicked.connect(lambda: self._unfold(False))
        for widget in (line, self.mimic_line, self.mimic_all):
            block.box.addWidget(widget)

    def _make_bottom(self) -> None:
        self.under = QWidget()
        column = QVBoxLayout(self.under)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(5)
        line = QFrame()
        line.setObjectName("line")
        line.setFixedHeight(1)
        self.ticks = {kind: Tick(kind, self._tick) for kind in ALL}
        picks = QWidget()
        flow = FlowLayout(picks, spacing=10)
        title = Text(t("daily.all"), "panel", wrap=False)
        title.setMinimumHeight(24)
        for widget in (title, *self.ticks.values()):
            flow.addWidget(widget)
        self.line, self.foot = Text(face="small"), Text(face="small", ink="text2")
        self.danger, self.agree = Text(t("box.risk"), "small", "bad"), QCheckBox(t("first.risk_box"))
        self.agree.clicked.connect(lambda on: self.ask(Press("", "set_risk", bool(on))))         # 只有人亲手点才发
        self.go = BigButton(48, (18, 16, 15, 14))
        self.go.clicked.connect(lambda: (self.settled or self.go.press is not None and self.go.press.do == "leave_now"
                                         and self.go.press.arg == "stop") and self._pressed(self.go.press))
        self.clear_row, self.clear_see = QWidget(), Link(t("daily.clear_see"))          # 以前点过头的才有这一行，不拦着他开始
        self.clear_see.setAccessibleName(f"{t('daily.clear_offer')}{t('daily.clear_see')}")
        self.clear_see.clicked.connect(self._about_clear)
        beside = QHBoxLayout(self.clear_row)
        beside.setContentsMargins(0, 0, 0, 0)
        beside.addWidget(Text(t("daily.clear_offer"), "small", "text2"), 1)
        beside.addWidget(self.clear_see)
        self.desk_row = DeskLeft(self.ask)                    # 换成在后台跑以后，后台桌面还没弄好的，这里也要说
        for widget in (line, picks, self.line, self.danger, self.agree, self.go, self.foot, self.clear_row, self.desk_row):
            column.addWidget(widget)
        self.clear_row.hide()
        self.box.addWidget(self.under)

    def css(self) -> str:
        return super().css() + f"""
            QLabel#strong {{font-weight:600;}}
            QCheckBox::indicator:checked:disabled {{background:{look.color('text3')}; border-color:{look.color('text3')};}}
            QFrame#line {{background:{look.color('line')}; border:0;}}
            Button#stopNow, Button#bigGo {{border-radius:{look.RADIUS['card']}px;}}"""

    def minimumSizeHint(self) -> QSize:
        return QSize(300, 300)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        wide = self.region.sizeHint().width() + self.where.itemAt(0).widget().sizeHint().width() + 10 <= self.width() - 40
        self.where.setDirection(QBoxLayout.Direction.LeftToRight if wide else QBoxLayout.Direction.TopToBottom)
        self._make_room()

    # ---- 选着什么 ----
    def _prefs(self):
        return getattr(self.mode(), "prefs", None)

    def _saved(self) -> dict:
        prefs = self._prefs()
        saved = prefs.data.get("daily") if prefs is not None else None
        return saved if isinstance(saved, dict) else {}

    def _keep(self, **values) -> None:
        if (prefs := self._prefs()) is not None:
            prefs.put(daily={**self._saved(), **values})
        self.refused = ""
        self._hush()
        self.sync()

    @property
    def name(self) -> str:
        """做哪张图。在这里改过以前，照首页选着的那张。"""
        saved = self._saved().get("map")
        return next((name for name in (saved, self.fed.facts.choice if self.fed.facts else "") if isinstance(name, str) and name in CHOICES), BOTH)

    @property
    def want(self) -> tuple:
        saved = self._saved().get("want")
        return tuple(kind for kind in ALL if kind in saved) if isinstance(saved, list) else ALL

    def _tick(self, kind: str, on: bool) -> None:
        self._keep(want=[one for one in ALL if (on if one == kind else one in self.want)])

    # ---- 宝箱怪 ----
    def _unfold(self, on: bool) -> None:
        self.unfolded = on
        self.sync()
        (self.mimics.item(self.mimics.current_key()) if on else self.edit).setFocus()

    def _pick_mimic(self, key: str) -> None:
        """「特殊的就抓」第一次选的时候就问。不肯的跳回「不管它」。"""
        who = actions.CATCHING
        self.refused = ""
        self._hush()
        if key == "leave" or consent.given(*who):
            self._write_mimic(key)
            return
        back = self.mimics.item("leave")

        def yes() -> None:
            if consent.agree(*who):
                self._write_mimic(key)
            else:
                self.refused = t("daily.not_kept")
                self._write_mimic("leave")
        self.question.ask(t(f"daily.first_{key}"), t(f"daily.agree_{key}"), t("daily.keep_leave"), yes, lambda: self._write_mimic("leave"), back)
        self.sync()
        self.question.no.setFocus()

    def _write_mimic(self, key: str) -> None:
        from src.ui.panels.p_auto import plan
        plan().put({actions.ON_MIMIC: actions.MIMICS[key]}, now=True)       # 每开一个箱子以前任务现读：正在做的，从下一个起就算数
        put(self.mimics, key)
        self._drawn = None
        self.sync()

    # ---- 被奇波缠上 ----
    def _about_clear(self) -> None:
        """说明就在这一块里摊开，不弹窗。同意不同意都不影响捡。"""
        self.refused = ""
        self._hush()

        def yes() -> None:
            self.refused = "" if consent.agree(*actions.CLEARING) else t("daily.not_kept")
            self.sync()
            self._stay()
        self.question.ask(t("daily.clear_say"), t("daily.agree_clear"), t("daily.keep_clear"), yes, self.sync, self.clear_see)
        self.sync()
        self.talk.verticalScrollBar().setValue(0)
        self.question.no.setFocus()

    # ---- 开始以前，一样一样看 ----
    def _pressed(self, press) -> None:
        if press is not None and press.do in ("do_daily", "look_again"):
            self.begin(press)
        elif press is not None and press.do:
            self.ask(press)

    def begin(self, press, changed: str = "") -> None:
        """要开始这一趟：第一次要点头的、要用卡的，先在这里一样一样问完。都答过了才交给外壳。别处按的、还差点头的，外壳也带到这里来。
        changed：清单刚变过，要他重新看，先说这一句。"""
        self.order, self.answers, self.refused = actions.order_of(press), {}, changed
        self.firsts = sum(need.startswith("first_") for need in actions.day_ahead(*self.order)[1])
        self._next()

    def _next(self) -> None:
        name, want, again = self.order
        day, needs = actions.day_ahead(name, want, again)
        firsts = [need for need in needs if need.startswith("first_")]
        cards = [need.removeprefix("cards_") for need in needs if need.startswith("cards_") and need.removeprefix("cards_") not in self.answers]
        if day is None:
            self._stop(nothing_words(self.fed.facts, name, want))
        elif firsts:
            self._ask_first(day, firsts)
        elif cards:
            self._ask_cards(cards[0])
        else:
            order, answers, self.order = self.order, self.answers, None
            self._hush()
            self.ask(Press("", "daily_go", (Press("", "look_again" if again else "do_daily", (order[0], *order[1], *(again if isinstance(again, tuple) else ()))), answers)))
            self.sync()
            self._stay()

    def _ask_first(self, day, firsts: list) -> None:
        kind, f = firsts[0].removeprefix("first_"), self.fed.facts
        if kind.startswith("ok_"):                              # 外服先试过一个了，还没说做对没有
            return self._ask_right(kind.removeprefix("ok_"), self._next)
        nth = t("daily.ask_nth", all=self.firsts, n=self.firsts - len(firsts) + 1) + "\n\n" if self.firsts > 1 else ""
        fresh = kind.removeprefix("new_") if kind.startswith("new_") else ""         # 这个外服还没人试过
        who = actions.newcomer(fresh) if fresh else actions.CHESTING if kind == CHEST else actions.PICKING
        if fresh:
            words = actions.new_words(fresh)
        elif kind == CHEST:
            rows = [(region, one) for region, one in f.stock if region in day.chest]
            ahead = t("daily.first_chest_ahead", n=sum(one.left + (one.odd if self.order[2] else 0) for _region, one in rows),
                      min=max(1, round(sum(chest_min(region, one, one.left, f.mimic != "leave") for region, one in rows)))) + "\n\n" if actions.fights() else ""          # 不还手的外服头一回只先开一个，不说要走几处
            words = ahead + t("daily.first_chest", beset=t("daily.beset_hit" if actions.fights() else "daily.beset_leave"),
                              far=t("daily.far_chest" if side_way.able() else "daily.far_chest_up"),
                              mimic=t("daily.first_mimic", what=t(f"daily.mimic_{f.mimic}")) if actions.rare_on() else t("daily.first_leave"))
        else:
            known = [row for row in f.nests if row[0] in day.egg and row[1]]
            words = first_words("和".join(MAPS[row[0]] for row in known), sum(row[1] for row in known))

        def yes() -> None:
            if not who or actions.nod(*who):                    # 空的是摊着的时候在设置里换了服，下一步照新的再算
                fresh or actions.fights() and consent.agree(*actions.CLEARING)       # 刚看的那段说明里写着。存不下来也照样去捡，只是被缠上不还手
                self._next()
            else:
                self._stop(t("daily.not_kept"))

        def without() -> None:
            """不肯的这一样去掉勾，别的照做。"""
            name, want, again = self.order
            self.order = name, tuple(one for one in want if one != (fresh or kind)), again
            order, firsts_before = self.order, self.firsts
            self._keep(want=[one for one in self.want if one != (fresh or kind)])
            self.order, self.firsts = order, firsts_before
            self._next()
        more = len(_todo(day)) > 1
        self._say(nth + words, t("new.agree" if fresh else f"daily.agree_{kind}"), yes, t(f"daily.skip_{fresh or kind}") if more else "", without)

    def _ask_right(self, job: str, then) -> None:
        """先试的那一个做对了没有。没做对的那一样关着，别的照做。then：答完接着做什么。"""
        if not (doubt := actions.doubt(job)):                   # 就这一下换了服，没有要问的了
            return then()

        def said(ok: bool) -> None:
            if actions.judged(job, ok, doubt[1]):
                then()
            else:
                self._stop(t("daily.not_kept"))
        order = self.order
        self.question.ask(doubt[0], t("new.right"), t("new.later"), lambda: said(True), lambda: self._stop(""), self.go, t("new.wrong"), lambda: said(False))
        self.order = order
        self.sync()
        self.talk.verticalScrollBar().setValue(0)
        self.question.no.setFocus()

    @staticmethod
    def _doubts() -> list:
        """外服先试过、他还没说做对没有的是哪几样。"""
        return [kind for kind in (CHEST, EGG) if actions.doubt(kind)]

    def _just_tried(self) -> None:
        """外服先试过的，等手上的都做完了，这一块自己把那句话摆出来，一样只摆一次。挂机单子正往下做着的不算做完，两样之间那几秒不问；定了时间还没到点的、停下来等他的照问。"""
        f = self.fed.facts
        doubts = self._doubts() if f is not None else []
        self._asked &= {*doubts}
        fresh = [kind for kind in doubts if kind not in self._asked]           # 说过「先不说」的不再提，只问后来才试的
        if not fresh or self.asking or working(f) or taken(f) or getattr(self.fed.chain, "moving", False):
            return
        held = QApplication.focusWidget()
        self._asked |= {*fresh}
        self._ask_tried(fresh)
        if held is not None:                                    # 他可能正在别处打字：键盘不抢过来
            held.setFocus()

    def _ask_tried(self, jobs: list) -> None:
        """这几样一个接一个问，答完一个自己出下一个。"""
        if jobs:
            self._open = (*jobs,)
            self._ask_right(jobs[0], lambda: self._ask_tried(jobs[1:]))
        else:
            self._stop("")

    def ask_again(self) -> None:
        """他点了别处的「去「每天刷新」」来说做对了没有：以前问过的不算，下一眼再摆出来。"""
        self._asked.clear()

    def _ask_cards(self, kind: str) -> None:
        """用卡的清单，每一次开始以前都看。列不出来的写为什么，只能选不抓。"""
        offer, why = cards_for(kind)
        skip = t("cards.only")

        def answer(kept) -> None:
            self.answers[kind] = kept
            self.refused = ""
            self._next()
        head = f"{self.refused}\n\n" if self.refused else ""
        if offer is None:
            self._say(head + why, skip, lambda: answer(None))
        else:
            self._say(head + offer.text(), t("daily.cards_go"), lambda: answer(offer), skip, lambda: answer(None))

    def _say(self, text: str, yes: str, then, other: str = "", instead=None) -> None:
        self.question.ask(text, yes, t("daily.no"), then, lambda: self._stop(""), self.go, other, instead)
        self.sync()
        self.talk.verticalScrollBar().setValue(0)
        self.question.no.setFocus()

    def _stop(self, why: str) -> None:
        """什么都没开始。why 写在大按钮下面。"""
        self.order, self.refused = None, why
        self._hush()
        self.sync()
        self._stay()

    def _hush(self) -> None:
        """正问着的那一句收掉，也不当成他点了「不」。"""
        self.order, self._open = None, ()
        self.question.otherwise = self.question.back = None
        self.question.drop()

    # ---- 画 ----
    def _stay(self) -> None:
        """键盘留在这一块里。不管的话会跳到标题旁边的「拿出去」上，再按一下回车，整块就跑出去了。"""
        (self.go if self.go.isEnabled() else self.region.item(self.region.current_key())).setFocus()

    def sync(self) -> None:
        held = QApplication.focusWidget()
        held = held if held is not None and self.isAncestorOf(held) else None
        self._draw()
        if held is not None and QApplication.focusWidget() is not held:           # 手上的那个变灰了、收起来了
            self.question.no.setFocus() if self.asking else self._stay()

    def feed(self, feed: Feed) -> None:
        super().feed(feed)
        self._just_tried()

    @property
    def asking(self) -> bool:
        return not self.question.isHidden()

    def _draw(self) -> None:
        f, view = self.fed.facts, self.fed.view
        if f is None:
            return
        doing = working(f)
        if self.asking and (doing or taken(f)):                 # 别处已经开始了：不能还问着，停止要露出来
            self._asked -= {*self._open}                        # 先试的做对了没有，他还没来得及答：等做完了再摆一次
            self._hush()
        name, want, asking = f.daily[0] if doing else self.name, self.want, self.asking
        offers = not (doing or taken(f)) and actions.offers_clear()
        now = f, view, self.fed.map, name, want, asking, offers, self.unfolded, self.refused, chest_book.READY, actions.rare_on(), _listed(), look.color("text"), self.devicePixelRatioF()
        if now == self._drawn:
            return
        self._drawn = now
        self.under.setVisible(not asking)
        self.talk.setVisible(asking)
        put(self.region, name)
        ready, kinds = bottom(f, view, name, want), shown()
        steps = not f.ran_before and not f.setup >= {"where", "game"}
        on = not (doing or taken(f) or going(find()) or steps or not f.risk)
        for kind, block in self.cards.items():
            block.setVisible(kind in kinds)
            if kind in kinds:
                block.show_card(CARDS[kind](f, name), on)
        for kind, see in self.sees.items():
            text, _region, drawn = on_map(f, self.fed.map, name, kind)
            see.setText(text)
            see.setAccessibleName(f"{t(f'daily.{kind}')}：{text}")
            see.setVisible(bool(text))
            self.offs[kind].setVisible(drawn)
        if CHEST in kinds:
            self._draw_mimic(f, doing)
        for kind, tick in self.ticks.items():
            tick.setVisible(kind in kinds)
            if kind in kinds:
                tick.show_tick(*ready.ticks[kind])
        risky = not f.risk and not doing and not steps
        self.danger.setVisible(risky)
        self.agree.setVisible(risky)
        put(self.agree, f.risk)
        self.line.say(ready.line)
        self.go.show_press(ready.go)
        self.settled.show(None if asking else (ready.go.text, ready.go.do))
        self.foot.say(self.refused or ready.foot)
        self.foot.dress(ink="bad" if self.refused else "text2")
        self.clear_row.setVisible(offers)
        self.desk_row.show_left(f, not doing and f.where == "back")
        self._make_room()

    def _draw_mimic(self, f, doing: bool) -> None:
        on = actions.rare_on()
        self.edit.setVisible(on)
        self.mimic_line.setVisible(not self.unfolded or not on)
        self.mimic_all.setVisible(self.unfolded and on)
        if not on:
            self.mimic_now.say(t("daily.mimic_only"))
            return
        untried = t("daily.mimic_untried") if f.mimic != "leave" else ""
        self.mimic_now.say("　".join(filter(None, (t("daily.mimic_now", what=t(f"daily.mimic_{f.mimic}")), untried))))
        if not self.asking:
            put(self.mimics, f.mimic)
        self.mimic_note.say("\n".join(filter(None, (t("daily.mimic_leave_note"), t("daily.mimic_catch_note"), t("daily.mimic_never"), untried + (t("daily.mimic_later" if f.mimic == "leave" or _listed() else "daily.mimic_next") if doing else "")))))

    def _make_room(self) -> None:
        """问话的时候：上面那几块还剩得下就留着，剩不下就先让开。"""
        left, top, right, low = self.box.getContentsMargins()
        need = self.question.heightForWidth(max(1, self.width() - left - right - 4)) + 2 if self.asking else 0
        room = self.height() - top - low - self.box.spacing()
        roomy = room - need >= FOLD
        self.area.setVisible(not self.asking or roomy)
        self.talk.setMinimumHeight(need if roomy else 0)
        self.talk.setMaximumHeight(need if self.asking and roomy else 16777215)


def _listed() -> bool:
    """正在做的这一趟，他点过头的用卡清单上写没写宝箱怪。没写的，现在改成「特殊的就抓」要下一趟才算。"""
    catcher = getattr(find(), "_catcher", None)
    return catcher is not None and catcher.mimics is True


def cards_for(kind: str) -> tuple:
    """照现在的设置、名单、账列一份用卡的清单：(清单, "")。列不出来是 (None, 为什么)。kind：RUN 是路上碰到的特殊奇波，选了「特殊的就抓」的连开出来的宝箱怪一起；CHEST 是只抓开出来的特殊宝箱怪。"""
    from src.kibo import capture_plan as cards, mimics
    too = kind == CHEST or actions.mimic() == "catch"            # 清单上写没写宝箱怪，记在清单里跟着凭证走：跑到一半才选「特殊的就抓」的，任务照它认
    who = t("daily.cards_who") if kind == CHEST else t("cards.who") + t("daily.cards_too") * too
    try:
        return cards.offer(who, None, cards.rules(find().config), cards.Book(), codes=(mimics.CODE,) if kind == CHEST else (), kibos=cards.MOST_DAY, mimics=too), ""
    except cards.Refused as error:
        return None, str(error)


class _Row(QWidget):
    """首页那一小块里的一行：写着还剩几个，后面「去捡」。没有可捡的，没有「去捡」；有，可是去不了的，写为什么。"""

    def __init__(self, kind: str, ask):
        super().__init__()
        self.words, self.go = Text(face="body", wrap=False), Link(t("daily.home_go"))
        self.go.setAccessibleName(f"{t('daily.home_go')}：{t(f'daily.{kind}')}")
        self.go.clicked.connect(lambda: ask(Press("", "do_daily", (BOTH, kind))))
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        row.addWidget(self.words, 1)
        row.addWidget(self.go)
        self.setFixedHeight(look.BUTTON_SMALL)

    def show_row(self, words: str, on: bool) -> None:
        self.words.setText(words)
        self.go.setVisible(on)


class DailyHome(Body):
    """首页那一小块：两张图合起来说，「去捡」也去两张，不管那一页选的是哪张。"""

    def __init__(self):
        super().__init__()
        self.handle, self.all = Text(t("daily.title"), "panel", wrap=False), Link(t("daily.home_all"))
        self.all.clicked.connect(lambda: self.ask(Press("", "see_block", "daily")))
        head = QHBoxLayout()
        head.addWidget(self.handle)
        head.addStretch(1)
        head.addWidget(self.all)
        head.addSpacing(34)                                     # 右上角是「拿出去」
        self.chest, self.egg = _Row(CHEST, self.ask), _Row(EGG, self.ask)
        left, _top, right, _low = look.PANEL_PAD
        column = QVBoxLayout(self)
        column.setContentsMargins(left, 12, right, 8)            # 上面留 12，标题和右上角的「拿出去」才在一条线上
        column.setSpacing(0)
        column.addLayout(head)
        column.addWidget(self.chest)
        column.addWidget(self.egg)
        self.paint_style()

    def cares(self, feed: Feed):
        f = feed.facts
        return f.stock, f.nests, f.far, f.flights, f.bare, f.server, f.where, f.can_back, f.region, taken(f), chest_book.READY

    def fill(self, feed: Feed) -> None:
        f, free = feed.facts, not taken(feed.facts)

        def full(kind: str, words: str, some) -> str:
            how = stands(f, kind, BOTH)
            return t("daily.home_why", words=words, why=t(f"daily.tick_{how}", server=f.server)) if some and how in WHYS else words
        self.chest.setVisible(chest_book.READY)
        if chest_book.READY:
            total = lambda key: sum(getattr(one, key) for _region, one in f.stock)
            opened, left = total("opened"), total("left")
            words = t("daily.home_chest_none") if left and not total("looked") else t("daily.home_chest_some", n=opened, left=left) if left else t("daily.home_chest_all", n=opened)
            if not has_chests(f, BOTH):
                words = t("daily.home_chest_unknown")
            self.chest.show_row(full(CHEST, words, left), free and CHEST in _todo(day_now(f, BOTH, (CHEST,))))
        known, took = any(row[1] for row in f.nests), any(row[2] for row in f.nests)
        self.egg.show_row(full(EGG, t("daily.home_egg", where=_where(f.nests)), True) if known else
                          t("daily.home_egg_far", n=sum(region not in f.bare for region, _why in f.far)) if stands(f, EGG, BOTH) == "far" else
                          t("daily.home_egg_done" if took else "daily.home_egg_none" if day_left(f, BOTH).run else "daily.home_egg_unseen"), free and EGG in _todo(day_now(f, BOTH, (EGG,))))
