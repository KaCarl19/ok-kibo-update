"""配队养成页的四块：养成方案、读背包、推荐队伍、今天该刷。约定见 docs/spec/ui-raise.md。

四块看的是同一份 desk()：读到的、自己填的、选的、算出来的。算的在 src/kibo/growth/page.py，放后台线程，做完用信号回到界面线程再换上。
这里不按任何键：要去游戏里看，交代给 AIControlTask.run_errand，它自己查风险勾和付费画面。推荐队伍、养成方案都只出主意，不动游戏。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
import logging
from threading import Thread
import time

from PySide6.QtCore import QEvent, QObject, QRect, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import (QAbstractScrollArea, QApplication, QCheckBox, QFrame, QHBoxLayout, QLineEdit, QScrollArea, QSizePolicy, QToolTip, QVBoxLayout,
                               QWidget)
from ok.ui.qt.kit.inputs import ComboBox, NumberBox
from ok.ui.qt.kit.layout import FlowLayout

from src.kibo import account, consent, data_pack
from src.kibo.growth import fights, mine as mines, page, today
from src.kibo.records import BEIJING
from src.ui import actions, look
from src.ui.panels import Button, Link, Text, repolish
from src.ui.panels.p_auto import number, show_number
from src.ui.panels.p_box import PackNotice
from src.ui.panels.p_found import List, ROWS, _font, _Paint, day_words
from src.ui.panels.p_set import Line, Setting, choose, find, flip, going, put, small, tell
from src.ui.texts import t
from src.ui.ui_state import Button as Press

AI, READ = "AIControlTask", "roster_read"
OLD_DAYS, HANDS_OFF_S, LATE_S = 3, 5., 3.      # 看过几天就说一声旧了；用自己的桌面看，先等几秒让人把手拿开；数过了头这么久就不开始了
FEW, ASK_AT_ONCE = 3, 6                # 没看清的先露几条；一次最多问几样材料
MOST = 9_999_999
logger = logging.getLogger(__name__)
_clock = time.monotonic


def _now() -> datetime:
    return datetime.now(BEIJING)


# ---- 四块共用的一份 ----
@dataclass(frozen=True)
class Said:
    """AI 说的一段，和它照着哪些数说的。"""
    text: str
    basis: tuple = ()
    doubts: tuple = ()                 # 数对不上的那几句


class Desk(QObject):
    """全软件一份，用 desk() 拿。哪一块关掉、换主题、拖成小窗都碰不到它；后台线程也只碰得到抄出去的那份。"""
    changed = Signal()
    _back = Signal(object)

    def __init__(self, packs=None):
        super().__init__()
        self.packs, self.mine = packs or page.Packs(), mines.load()
        self.made: page.Made | None = None             # 算好的，还没算出来是 None
        self.version, self.busy = 0, False
        self.unsaved = self.broken = False             # 选的没存上；上一回没算成
        self.words = {}                                # AI 说的：plan、team
        self.ai = ""                                   # 能不能请 AI 讲，外壳给：空的是还没接好，ready 能问，plan、team 是正在等它讲这一样
        self.cost = ""                                 # 问一次大约多少钱，外壳给。还不知道是空的
        self.held = False                              # 算出来有点贵，还没发，在等他点头
        self.editing = not self.mine.wishes            # 养成方案那一块是不是正在选练谁
        self.due = None                                # 用自己的桌面看：数到什么时候开始
        self.hunting = self._hunt = False              # 用户点了「再找一次」，正在重新找资料；这一轮要不要先重装数据包
        self.icons = True                              # 有没有认角色和材料用的小图，没有就不用去看了
        self._again, self._stamp, self._since = False, None, (None, 0.)
        self._came = False                             # 正算着的时候，游戏数据刚装好
        self._back.connect(self._got)
        account.at().join(self.forget)

    def forget(self) -> None:
        """换了游戏号，见 account.py：选的、算好的都是上一个号的，照这个号的重来。正算着的那份不要，不然会存进这个号里。"""
        self.mine, self.made, self.words, self.due = mines.load(), None, {}, None
        self.editing, self.unsaved, self.broken = not self.mine.wishes, False, False
        self.redraw()
        self.refresh()

    # ---- 算 ----
    def look(self) -> None:
        """每一拍看一眼：又读过一遍背包、换了新的一天，就重算。只看文件的时间，不打开。"""
        try:
            read = self.packs.now.stat().st_mtime_ns
        except OSError:
            read = 0
        if (stamp := (read, self.day)) != self._stamp:
            self._stamp = stamp
            self.refresh()

    @property
    def day(self) -> str:
        return today.day_of(_now())

    @property
    def trouble(self) -> str:
        """出了什么毛病，没有是空的。"""
        return t("raise.broken") if self.broken else t("raise.unsaved") if self.unsaved else ""

    @property
    def waiting(self) -> str:
        """一份都还没有的时候写什么。"""
        return t("raise.broken" if self.broken and not self.busy else "raise.working")

    def refresh(self) -> None:
        """重算一份。正算着又改了的，算完马上再来一次，中间那份不要。"""
        if self.busy:
            self._again = True
            return
        self.busy, self._again = True, False
        mine, now, packs, hunt, self._hunt = self.mine.copy(), _now(), self.packs, self._hunt, False
        root = packs.root or page.battle.ROOT

        def run():
            try:
                if hunt:
                    data_pack.again()                  # 上次没装成的（硬盘满、文件被占着），现在可能行了
                from src.kibo.channel import work  # noqa: F401  带着识图库，头一次导入慢，在这里先导好
                made = packs.work(mine, now)
                self.icons = any(root.glob("*/growth_icons.npz"))       # 算完再看：头一次开软件，小图跟着数据包刚展开
            except Exception:
                logger.exception("配队养成没算成")
                made = None
            try:
                self._back.emit(made)
            except RuntimeError:                       # 软件正在关，界面已经没了
                pass
        Thread(target=run, name="KiboRaise", daemon=True).start()

    def data_came(self) -> None:
        """刚有了游戏数据，外壳叫一声：写着没有资料、没有小图的重来，算好了的不动。正算着的，算完一看还是没有再来一次：开软件的时候多半正算着，不能每次都白算两遍。"""
        self._came = self.busy
        if not self.busy and self.made is not None and not (self.made.growth and self.made.battle and self.icons):
            self.refresh()

    def look_again(self) -> None:
        """「再找一次」。没装上的数据包先重装一遍，要十来秒，都在后台。"""
        self.hunting = self._hunt = True
        self.redraw()
        self.refresh()

    @property
    def lacking(self) -> tuple:
        """没有资料的时候写什么：(小字, 按钮)。没装成的说真正的缘故：叫他「放好以后再找」，怎么点都没用。"""
        return t("raise.hunting") if self.hunting else data_pack.why() or t("raise.no_pack_note"), t("raise.look_again")

    def _got(self, made) -> None:
        self.busy = False
        if self._again:
            self.refresh()
            return
        self.hunting = False
        self.broken = made is None                     # 上一份留着看，写明刚才没算成
        if self.broken:
            self.redraw()
            return
        before, self.made = self.made, made
        sheet = made.sheet
        if sheet is not None and sheet.ok:
            if (self.mine.today.get("day"), self.mine.today.get("of")) != (sheet.day, sheet.of) and (sheet.of or self.mine.today):
                if sheet.of:
                    today.keep_today(self.mine, sheet)
                else:                                  # 一个都不练了
                    self.mine.today = {}
                self._save()
            if before is None or before.sheet is None or before.sheet.of != sheet.of:
                self.words.pop("plan", None)           # AI 说的是上一份方案，留着会和表对不上
        if before is None or before.answer != made.answer:
            self.words.pop("team", None)
        self.redraw()
        if self._came:
            self.data_came()

    def redraw(self) -> None:
        self.version += 1
        self.changed.emit()

    def _save(self) -> None:
        try:
            mines.save(self.mine)
            self.unsaved = False
        except OSError:
            logger.warning("配队养成选的没存上", exc_info=True)
            self.unsaved = True

    def change(self, work: bool = True) -> None:
        """改过 mine 以后叫：存下来，重算，四块一起换。work=False 是不影响结果的（记不记到首页）。"""
        self._save()
        self.redraw()
        if work:
            self.refresh()

    # ---- 今天这一份 ----
    def rows(self) -> list | None:
        """今天刷哪几样。还没选练谁、还没算出来是 None，算出来不用刷是空的。"""
        kept = self.mine.today
        if not self.mine.wishes or kept.get("day") != self.day:
            return None
        return kept["rows"]

    def tick(self, index: int, on: bool) -> None:
        if self.rows() is not None:
            today.tick(self.mine, index, on, _now())
            self.change()

    # ---- AI 说 ----
    def hear(self, about: str, text: str, basis=(), doubts=()) -> None:
        """「AI 说」那一格放什么。about：plan 养成方案、team 推荐队伍。basis 是一条一句的依据，doubts 是数对不上的那几句。给空的就换回软件自己说的。
        在界面线程叫。方案、队伍重算过，这一段自己会收掉。"""
        self.words.pop(about, None)
        if text:
            self.words[about] = Said(text, tuple(basis), tuple(doubts))
        self.redraw()

    def brief(self, about: str) -> tuple:
        """请 AI 讲的时候带去的：(问的话, 软件算好的那一份)。还没有的是两个空的。"""
        made = self.made
        if about == "plan" and made is not None and made.sheet is not None and made.sheet.ok and made.sheet.wishes and made.sheet.text:
            return t("raise.say_plan"), made.sheet.text
        if about == "team" and made is not None and made.answer is not None and made.answer.squads:
            one = made.answer
            rows = [f"{i}. {'、'.join(who.name for who in squad.members)}。{squad.reason}" for i, squad in enumerate(one.squads, 1)]
            return t("ai.say_team", stage=one.title), "\n".join(filter(None, (f"{one.title}，从看过的角色里选：", *rows, one.note, "；".join(one.missing[:2]))))
        return "", ""

    def topic(self, about: str):
        """讲的是哪一份：方案看练谁、练到哪，勾掉一样不算变（和 _got 里收掉「AI 说」同一个标准）；推荐看是哪几队。"""
        made = self.made
        return None if made is None else made.answer if about == "team" else made.sheet and made.sheet.of

    # ---- 去游戏里看一遍 ----
    @property
    def errand(self):
        """正在做的，或者刚做完的那件作业。"""
        return getattr(find(AI), "errand", None)

    @property
    def minutes(self) -> int:
        """正在做的那件做了几分钟。"""
        errand = self.errand
        if self._since[0] is not errand:
            self._since = errand, _clock()
        return int((_clock() - self._since[1]) // 60)

    def read(self) -> str:
        """交代下去，马上返回：空串是收下了，不然是为什么没开成。"""
        task = find(AI)
        return "none" if task is None else task.run_errand(READ)


_desk: Desk | None = None


def desk() -> Desk:
    global _desk
    if _desk is None:
        _desk = Desk()
    return _desk


_ready = float("-inf"), False


def ready(_facts=None) -> bool:
    """本机有没有这一页要的资料。简易里没有资料就不出现这一页；左栏每一拍都问，隔一会儿才真的去看一眼。"""
    global _ready
    if _clock() - _ready[0] > 10:
        root = desk().packs.root or page.battle.ROOT
        _ready = _clock(), any(any(root.glob(f"*/{name}")) for name in ("growth.json", page.battle.FILE)) or bool(data_pack.why())      # 没装成的也要出现，不然没处看到缘故
    return _ready[1]


def at_home() -> bool:
    """首页上摆不摆「今天该刷」。"""
    return desk().mine.home


# ---- 四块的底子和几样小的 ----
class Block(Setting):
    """外壳喂一拍就对一遍，看的几样都没变就不重画。"""

    def __init__(self, gap: int = look.ROW_GAP):
        super().__init__(gap)
        self._was = None
        self.notice = PackNotice(self, ("plan", "bag", "team"))
        desk().changed.connect(self.sync)

    def css(self) -> str:
        return super().css() + ROWS + f"""
            QFrame#dim {{background:{look.color('warn_soft')}; border:1px solid {look.color('warn')}; border-radius:{look.RADIUS['card']}px;}}
            QFrame#mate {{background:{look.color('control')}; border:1px solid {look.color('line')}; border-radius:{look.RADIUS['control']}px;}}
            QFrame#mate[lead="true"] {{border:{look.BORDER_PICKED}px solid {look.color('accent')};}}
            QCheckBox#todo {{font-size:{look.FONTS['body'][0]}px; spacing:8px;}}
            QCheckBox#todo:checked {{color:{look.color('text2')};}}
            QCheckBox#todo:focus {{color:{look.color('accent_text')};}}"""

    def sync(self) -> None:
        one = desk()
        one.look()
        if self._was is not None and not self.isVisible():
            return                                     # 藏着的不画，露出来的时候会再叫一次
        seen = one.version, self.advanced(), self.notice.role, *self.sees()
        if seen == self._was:
            return
        self._was, held = seen, QApplication.focusWidget()
        held = held if held is not None and self.isAncestorOf(held) else None
        self.draw()
        if held is not None and not held.isVisibleTo(self) and (rest := next((one for one in self.rests() if one.isVisibleTo(self)), None)) is not None:
            rest.setFocus()                            # 正点着的那个收起来了。不管的话焦点会跳到「拿出去」上，再按一下回车整块就跑出去了

    def _no_data(self, title: str, other: str) -> tuple:
        if self.notice.role == "other":
            return t(other), "", ""
        made = desk().made
        if self.notice.role and not (made.growth or made.battle):
            title = "raise.missing_title"
        return t(title), *desk().lacking

    def sees(self) -> tuple:
        """除了 desk() 那一份，这一块还看哪几样。"""
        return ()

    def rests(self) -> tuple:
        """点着的那个收起来以后，焦点停在哪。前面的先挑。"""
        return ()

    def draw(self) -> None:
        raise NotImplementedError


def card(name: str = "card", gap: int = 6) -> tuple:
    frame = QFrame()
    frame.setObjectName(name)
    box = QVBoxLayout(frame)
    box.setContentsMargins(12, 9, 12, 11)
    box.setSpacing(gap)
    return frame, box


def across(*widgets, gap: int = 8, stretch: bool = True) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setSpacing(gap)
    for widget in widgets:
        row.addWidget(widget)
    if stretch:
        row.addStretch(1)
    return row


def clear(widgets: list) -> None:
    """不要了的几个。正在它自己的信号里也能叫：先藏起来，回头才真的删。"""
    for widget in widgets:
        widget.hide()
        widget.deleteLater()
    widgets.clear()


def fill(combo: ComboBox, names: list, at: int) -> None:
    if [combo.itemText(i) for i in range(combo.count())] != names:
        with QSignalBlocker(combo):
            combo.clear()
            combo.addItems(names)
    put(combo, at)


def some(names, most: int = 4) -> str:
    names = list(names)
    return t("raise.names_more", names="、".join(names[:most])) if len(names) > most else "、".join(names)


def bare(name: str) -> str:
    """副本名去掉前面那半截：基础材料·银光闪闪 Ⅵ → 银光闪闪 Ⅵ。大标题和窄的地方用，全名写在表里。"""
    return name.partition("·")[2].strip() or name


def term(name: str) -> str:
    """游戏里的叫法。"""
    made = desk().made
    return (made.terms if made else {}).get(name) or {"rank": "", "gift": "", "player": ""}[name]


def unsure_box(value: int | None, low: int, high: int, wide: int = 128) -> NumberBox:
    """能写「不知道」的数字框。最小的那一格就是不知道。"""
    box = number(low - 1 if value is None else value, low - 1, high, 1, lambda _n: None)
    box.setFixedWidth(wide)
    box.spin_box.setSpecialValueText(t("raise.unknown"))
    return box


# ---- 自己填 ----
class Fix(QFrame):
    """没看清的、看错了的，自己填。填了就记住，下次看游戏也不会冲掉。读背包、养成方案两块各有一张。"""
    PARTS = (("level", 1, 100), ("rank", 1, 12), ("filled", 0, 5), ("spirit", 1, 100), ("gear", 0, 15))

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        box = QVBoxLayout(self)
        box.setContentsMargins(*look.CARD_PAD)
        box.setSpacing(look.ROW_GAP)
        self.title, self.note, self.rest = Text(face="panel"), Text(t("raise.fix_note"), "note", "text2"), Text(face="note", ink="text2")
        self.lines, self.boxes, self.who, self.back = [], {}, None, None
        self.form = QVBoxLayout()
        self.form.setSpacing(6)
        self.no, self.game, self.yes = small(t("set.no"), self.shut), small(t("raise.fix_game"), self._game), small(t("raise.fix_save"), self._save, "primary")
        box.addWidget(self.title)
        box.addLayout(self.form)
        box.addWidget(self.rest)
        box.addWidget(self.note)
        box.addLayout(across(self.no, self.game, self.yes))
        self.hide()

    # ---- 打开 ----
    def _open(self, title: str, back, mine: bool = False) -> None:
        clear(self.lines)
        self.boxes, self.who, self.stuff, self.key, self.back = {}, None, (), "", back
        self.title.setText(title)
        self.rest.say("")
        self.game.setVisible(mine)
        self.show()

    def _add(self, key: str, name: str, value, low: int, high: int, wide: int = 128) -> NumberBox:
        self.boxes[key] = box = unsure_box(value, low, high, wide)
        line = Line(name, box)
        box.spin_box.setAccessibleName(name)
        self.lines.append(line)
        self.form.addWidget(line)
        return box

    def _parts(self, now: dict) -> None:
        for key, low, high in self.PARTS:
            value = now.get(key)
            self._add(key, t(f"raise.fix_{key}", rank=term("rank"), gift=term("gift")), today.count_of(value) if key == "filled" and value is not None else value,
                      low, high)
            if key == "filled":
                note = Text(t("raise.fix_team"), "note", "text2")
                self.lines.append(note)
                self.form.addWidget(note)

    def hero(self, key: str, back=None) -> None:
        """这个角色现在什么样。"""
        made = desk().made
        one = made.sheet.seen.person(key)
        self._open(t("raise.fix_hero", name=one.name if one else dict(made.heroes)[key]), back, key in desk().mine.heroes)
        self.key = key
        self._parts(one.now if one else {})
        self._first()

    def stranger(self, level: int, back=None) -> None:
        """认不出是谁的那个。主角在游戏里显示的是玩家起的名字，软件认不出来。"""
        made = desk().made
        self._open(t("raise.fix_who"), back)
        left = [(key, name) for key, name in made.heroes if made.sheet.seen.person(key) is None]
        self.who = choose([name for _key, name in left], lambda _i: None)
        self.who.keys = [key for key, _name in left]
        self.who.setCurrentIndex(next((i for i, (_key, name) in enumerate(left) if name == "星临者"), 0))
        line = Line(t("raise.pick_who"), self.who, fill=True)
        self.lines.append(line)
        self.form.addWidget(line)
        self._parts({"level": level} if level else {})
        self.who.setFocus()

    def goods(self, keys, back=None) -> None:
        """这几样材料各有多少。多的分几次问。"""
        made, mine = desk().made, desk().mine
        keys = [book for key in keys for book in made.books.get(key, (key,))]
        self._open(t("raise.fix_stuff"), back, any(key in mine.stock for key in keys))
        self.stuff, seen = tuple(keys[:ASK_AT_ONCE]), made.sheet.seen
        for key in self.stuff:
            self._add(key, made.names.get(key, key), None if key in seen.unsure else seen.stock.get(key, 0), 0, MOST, 176)
        self.rest.say(t("raise.fix_rest", n=len(keys) - len(self.stuff)) if len(keys) > len(self.stuff) else "")
        self._first()

    def _first(self) -> None:
        """光标先落在不知道的那一样上。"""
        blank = next((box for box in self.boxes.values() if box.value() == box.spin_box.minimum()), next(iter(self.boxes.values())))
        blank.spin_box.setFocus()
        blank.spin_box.selectAll()

    # ---- 关上 ----
    def shut(self) -> None:
        """收起来，焦点回到点开它的那个按钮上，不然会跳到标题旁边的「拿出去」上。"""
        if self.back is not None and not self.isHidden():
            self.back.setFocus()
        self.hide()

    def _values(self) -> dict:
        """只有和看到的不一样的才算自己填的：没改的继续听游戏里看到的。"""
        return {key: None if box.value() == box.spin_box.minimum() else int(box.value()) for key, box in self.boxes.items()}

    def _save(self) -> None:
        one, at = desk(), today.clock(_now())
        seen, values = one.made.sheet.seen, self._values()
        if self.stuff:
            for key, value in values.items():
                if value != (None if key in seen.unsure and key not in one.mine.stock else seen.stock.get(key, 0)):
                    one.mine.fill_stock(key, value, at)
        else:
            key = self.key or self.who.keys[self.who.currentIndex()]
            person = seen.person(key)
            game = {name: today.count_of(value) if name == "filled" else value for name, value in (person.game if person else {}).items()}
            one.mine.fill_hero(key, {name: None if value == game.get(name) else value for name, value in values.items()} | ({"named": 1} if self.who else {}), at)
        self.shut()
        one.change()

    def _game(self) -> None:
        """自己填的都不要了，照游戏里看到的。"""
        one = desk()
        if self.stuff:
            for key in self.stuff:
                one.mine.fill_stock(key, None, "")
        else:
            one.mine.heroes.pop(self.key, None)
        self.shut()
        one.change()


# ---- 读背包 ----
class Hole(QWidget):
    """一处没看清的，和「填上」。"""

    def __init__(self):
        super().__init__()
        self.text, self.do, self.other = Text(face="small"), small("", lambda: self.act(self.do)), small("", lambda: self.act2())
        self.act = self.act2 = lambda *_a: None
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(self.text, 1)
        row.addWidget(self.other)
        row.addWidget(self.do)

    def show_hole(self, text: str, button: str, act: Callable, other: str = "", act2: Callable | None = None) -> None:
        self.text.setText(text)
        self.act, self.act2 = act, act2 or (lambda: None)
        for widget, word in ((self.do, button), (self.other, other)):
            widget.setText(word)
            widget.setAccessibleName(f"{word}：{text}")
            widget.setVisible(bool(word))


class BagPanel(Block):
    """读背包：上次什么时候看的，看到多少，哪几处没看清。去看一遍之前说清要多久、这期间别碰什么。"""

    def __init__(self):
        super().__init__()
        self.asking, self.all, self.refused = False, False, ""
        self.line, self.note = Text(face="step"), Text(face="small", ink="text2")
        self.go = small(t("raise.read_go"), self._ask, "primary")
        self.settled, self.stop = actions.Settled(), Button(t("tray.stop"), "stop", "primary", "small")       # 「停止」刚冒出来的那一会儿，手还冲着「开始看」去
        self.stop.setObjectName("stopNow")
        self.stop.clicked.connect(self._stop)
        self.box.addWidget(self.line)
        self.box.addWidget(self.note)
        self.box.addLayout(across(self.go, self.stop))
        # 去看之前
        self.card, inside = card()
        self.what, self.hands = Text(face="body"), Text(face="small", ink="text2")
        self.danger, self.same = Text(t("raise.risk"), "small", "warn"), Text(t("raise.risk_same"), "note", "text2")
        self.risk = QCheckBox(t("first.risk_box"))
        self.risk.clicked.connect(self._tick_risk)
        self.need = Text(face="small", ink="text2")
        self.no, self.yes = small(t("set.no"), self._close), small(t("raise.read_start"), self._start, "primary")
        for widget in (self.what, self.hands, self.danger, self.risk, self.same, self.need):
            inside.addWidget(widget)
        inside.addLayout(across(self.no, self.yes))
        self.box.addWidget(self.card)
        # 没看清的
        self.holes, self.fix = [], Fix()
        self.list = QVBoxLayout()
        self.list.setSpacing(6)
        self.more, self.shots = Link(), Link(t("raise.shots"))
        self.more.clicked.connect(self._more)
        self.shots.setToolTip(t("raise.shots_tip"))
        self.shots.clicked.connect(self._open_shots)
        self.box.addLayout(self.list)
        self.box.addLayout(across(self.more, self.shots, gap=14))
        self.box.addWidget(self.fix)
        self.box.addStretch(1)
        self.paint_style()
        self.sync()

    def rests(self) -> tuple:
        return self.stop, self.no, self.go

    # ---- 去看 ----
    @staticmethod
    def _back_desk() -> bool:
        from ok import og
        manager = getattr(og, "device_manager", None)
        return manager is None or manager.uses_child_session() is True

    def _ask(self) -> None:
        made = desk().made
        if made is not None and not made.growth:
            desk().look_again()                        # 没有资料的时候，这个按钮写的是「再找一次」
            return
        self.asking, self.refused = True, ""
        self.sync()
        (self.no if consent.risk(find(AI)) else self.risk).setFocus()

    def _close(self) -> None:
        self.asking, desk().due = False, None
        self.sync()
        self.go.setFocus()

    def _tick_risk(self, on: bool) -> None:
        """只有本人点了才写。写的是任务设置里那一项，和「让 AI 操作」是同一个。"""
        if (task := find(AI)) is not None:
            consent.set_risk(task, bool(on))
        self.sync()

    def _start(self) -> None:
        if not consent.risk(find(AI)):
            self.sync()
        elif self._back_desk():
            self._go()
        else:
            desk().due = _clock() + HANDS_OFF_S        # 数到了由下一拍开始，不另开定时器
            self.sync()
            self.stop.setFocus()

    def _go(self) -> None:
        one = desk()
        one.due, why = None, one.read()
        self.asking = bool(why)
        self.refused = {"": "", "busy": self._busy() or t("raise.not_yet"), "none": t("toast.not_ready"), "abroad": actions.abroad_words()}.get(why, "")
        self.sync()

    def _stop(self) -> None:
        if not self.settled:
            return
        if desk().due is not None:
            self._close()
        else:
            actions.stop_all()
            self.sync()

    @staticmethod
    def _busy() -> str:
        """现在不能去看的原因，空的就是能。"""
        if find(AI) is None:
            return t("toast.not_ready")
        errand = desk().errand
        if errand is not None and errand.report is None:
            return "" if errand.name == READ else t("raise.busy_chore", what=errand.title)
        return t("raise.busy_run") if going(find()) else ""

    # ---- 画 ----
    def sync(self) -> None:
        one = desk()
        if one.due is not None and _clock() > one.due + LATE_S:
            one.due = None                             # 数着的时候这一块收起来了。等人再翻回来突然动鼠标，会吓一跳
        elif one.due is not None and _clock() >= one.due and self.isVisible():
            self._go()
            return
        super().sync()

    def sees(self) -> tuple:
        one, errand = desk(), desk().errand
        state = () if errand is None else (id(errand), errand.said, errand.halt, errand.report is None, one.minutes if errand.report is None else 0)
        left = None if one.due is None else int(one.due - _clock() + .999)
        return state, left, self.asking, self.refused, consent.risk(find(AI)), self._busy(), self._back_desk(), one.day

    def draw(self) -> None:
        one = desk()
        made, errand = one.made, one.errand
        reading = errand is not None and errand.report is None and errand.name == READ
        counting, pack = one.due is not None, made is None or made.growth
        self.notice.need(not pack and not (reading or counting))
        self.asking = asking = self.asking and not reading and not counting and pack
        busy = self._busy()
        self.go.setVisible(not (reading or counting or asking) and made is not None and self.notice.role != "other")
        self.stop.setVisible(reading and not errand.halt or counting)
        self.settled.show("stop" if reading or counting else None)
        if counting:
            self._say(t("raise.hands_off", n=max(1, int(one.due - _clock() + .999))))
        elif reading:
            self._say(t("raise.stopping" if errand.halt else "raise.reading"),
                      (t("raise.reading_step", what=errand.said.rstrip("。")) if errand.said else "") + t("raise.reading_time", n=one.minutes, all=self._length()))
        elif made is None:
            self._say(one.waiting)
        elif not pack:
            title, note, go = self._no_data("raise.no_pack", "raise.missing_bag")
            self._say(title, note)
            self.go.setText(go)
        else:
            self._say_seen(made.sheet.seen, errand)
        self.go.setEnabled(not busy and one.icons if pack else not one.hunting)
        if self.go.isVisibleTo(self) and pack and (busy or not one.icons):
            self.note.say(busy if one.icons else t("raise.noicons"))
        self._draw_card(asking, busy)
        self._draw_holes([] if made is None or not pack or reading or counting else self._found(made.sheet.seen))

    def _say(self, line: str, note: str = "", ink: str = "text2") -> None:
        self.line.setText(line)
        self.note.say(note)
        self.note.dress(ink=ink)

    @staticmethod
    def _length() -> int:
        from src.kibo.channel.work import KINDS
        return round(KINDS[READ].minutes)

    def _say_seen(self, seen, errand) -> None:
        halted = errand is not None and errand.name == READ and errand.report is not None and not errand.report.ok
        if not seen.at:
            self._say(t("raise.never"), t("raise.halted", why=errand.report.text) if halted else t("raise.never_note"), "warn" if halted else "text2")
            self.go.setText(t("raise.read_go"))
            return
        day = today.game_day(seen.at)
        days = (date.fromisoformat(desk().day) - date.fromisoformat(day)).days
        heroes, stuff = sum(one.read for one in seen.people), len(seen.game)
        note = (t("raise.halted", why=errand.report.text) if halted else t("raise.gap", what=some((gap.rstrip("。") for gap in seen.gaps), 1)) if seen.gaps
                else t("raise.old", n=days) if days >= OLD_DAYS else "" if self._found(seen) else t("raise.clear"))
        self._say(t("raise.seen", when=f"{day_words(day, desk().day)} {seen.at[11:16]} ", heroes=heroes, stuff=stuff), desk().trouble or note,
                  "warn" if desk().trouble or halted or seen.gaps or days >= OLD_DAYS else "text2")
        self.go.setText(t("raise.read_again"))

    def _draw_card(self, asking: bool, busy: str) -> None:
        self.card.setVisible(asking)
        if not asking:
            return
        risk = consent.risk(find(AI))
        self.what.setText(t("raise.read_what", n=self._length()))
        self.hands.setText(t("raise.read_back" if self._back_desk() else "raise.read_desk"))
        for widget in (self.danger, self.risk, self.same):
            widget.setVisible(not risk)
        put(self.risk, risk)
        self.yes.setEnabled(risk and not busy)
        self.need.say(t("first.risk_wait") if not risk else busy or self.refused)
        self.need.dress(ink="warn" if risk and (busy or self.refused) else "text2")

    # ---- 没看清的 ----
    def _found(self, seen) -> list:
        """(写什么, 按钮上的字, 点了做什么, 另一个按钮, 做什么)。要紧的在前；和算东西没关系的几样不拿来烦人。"""
        made, found = desk().made, []
        for level in seen.strangers if any(seen.person(key) is None for key, _name in made.heroes) else ():        # 名单上的都看到过了，就没有可选的
            found.append((t("raise.hole_who", n=level) if level else t("raise.hole_who_dim"), t("raise.pick_who"), lambda back, level=level: self.fix.stranger(level, back)))
        for clash in seen.clashes:
            found.append((self._clash(clash, seen), t("raise.clash_use"), lambda _b, clash=clash: self._settle(clash, False), t("raise.clash_keep"),
                          lambda clash=clash: self._settle(clash, True)))
        for person in seen.people:
            if person.read and person.holes:
                what = "、".join(t(f"raise.hole_{name}", gift=term("gift")) for name in person.holes)
                found.append((t("raise.hole_hero", name=person.name, what=what), t("raise.fill"), lambda back, key=person.key: self.fix.hero(key, back)))
        dim = [row.key for row in made.sheet.rows if row.unsure] or [key for key in seen.unsure if not key.startswith("10:") and not seen.gaps and seen.at]
        if dim:
            found.append((t("raise.hole_stuff", n=len(dim), names=some(made.names.get(key, key) for key in dim)), t("raise.fill"),
                          lambda back, dim=tuple(dim): self.fix.goods(dim, back)))
        return found

    @staticmethod
    def _clash(clash, seen) -> str:
        if not clash.what:
            name, word = desk().made.names.get(clash.key, ""), "raise.clash_stuff"
        else:
            name, word = seen.person(clash.key).name, f"raise.clash_{clash.what}"
        return t("raise.clash", name=name, mine=t(word, n=clash.mine), game=t(word, n=clash.game))

    @staticmethod
    def _settle(clash, keep: bool) -> None:
        """听谁的。还用自己填的，就当是现在填的，以后又看到不一样的再问。"""
        one, at = desk(), today.clock(_now())
        if clash.what:
            seen = None if one.made.sheet.seen.person(clash.key).read else clash.game      # 认不出的那个，看到的几级只有这一句里有
            one.mine.fill_hero(clash.key, {clash.what: clash.mine if keep else seen}, at)
        else:
            one.mine.fill_stock(clash.key, clash.mine if keep else None, at)
        one.change()

    @staticmethod
    def _shot_folder():
        """上次看的时候每一步留的图都在这。没留过就没有这个文件夹。"""
        from src.kibo.channel.work import SHOTS
        return SHOTS / READ

    def _open_shots(self) -> None:
        from ok.util.explorer import open_explorer_folder
        open_explorer_folder(str(self._shot_folder()))

    def _draw_holes(self, found: list) -> None:
        shown = found if self.all else found[:FEW]
        while len(self.holes) < len(shown):
            self.holes.append(Hole())
            self.list.addWidget(self.holes[-1])
        for i, hole in enumerate(self.holes):
            hole.setVisible(i < len(shown))
            if i < len(shown):
                hole.show_hole(*shown[i])
        rest = len(found) - len(shown)
        self.more.setVisible(bool(rest) or self.all and len(found) > FEW)
        self.more.setText(t("raise.more", n=rest) if rest else t("raise.less"))
        self.shots.setVisible(bool(found) and self._shot_folder().is_dir())
        if not found:
            self.fix.hide()

    def _more(self) -> None:
        self.all = not self.all
        self.draw()


# ---- 为什么这么排，AI 说 ----
class Say(QFrame):
    """一格话。平时是软件自己说的「为什么这么排」；接了 AI、它也说过这一份，就换成它说的，写明可能不准，点得开依据，也换得回来。
    接好了 AI 的，多一个「让 AI 讲讲」；点了去问由外壳办，要等一会儿，这一格写着在等。"""

    asked = Signal()
    going = Signal()                                   # 去 AI 页点头

    def __init__(self, about: str):
        super().__init__()
        self.setObjectName("card")
        self.about, self.mine, self.open, self.own, self._last = about, (), False, False, None
        self.title, self.body, self.note = Text(face="panel"), Text(face="small"), Text(t("raise.ai_note"), "note", "text2")
        self.doubt, self.basis = Text(face="small", ink="warn"), Text(face="small", ink="text2")
        self.wait = Text(t("raise.ai_wait"), "small", "text2")
        self.show_basis, self.swap, self.go, self.nod = Link(t("raise.basis")), Link(), Link(), Link(t("nod.alert_go"))
        self.nod.clicked.connect(self.going)
        self.show_basis.clicked.connect(self._basis)
        self.swap.clicked.connect(self._swap)
        self.go.clicked.connect(self.asked)
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 9, 12, 8)
        box.setSpacing(5)
        for widget in (self.title, self.body, self.doubt, self.basis, self.note, self.wait):
            box.addWidget(widget)
        box.addLayout(across(self.show_basis, self.swap, self.go, self.nod, gap=14))

    def _basis(self) -> None:
        self.open = not self.open
        self.show_words(self.mine)

    def _swap(self) -> None:
        self.own = not self.own
        self.show_words(self.mine)

    def show_words(self, mine) -> None:
        """mine 是软件自己说的，一条一句。"""
        self.mine, said = tuple(mine), desk().words.get(self.about)
        if said is not self._last:                     # 它又说了新的，先给看新的
            self._last, self.own, self.open = said, False, False
        ai = said is not None and not self.own
        able = bool(desk().ai) and bool(desk().brief(self.about)[0])
        self.title.say(t("raise.ai" if ai else "raise.why") if ai or self.mine else "")
        self.body.say(said.text if ai else "\n".join(self.mine))
        self.doubt.say("\n".join(t("raise.ai_doubt", text=text) for text in said.doubts) if ai else "")
        self.basis.say("\n".join((t("raise.basis_head"), *said.basis)) if ai and self.open else "")
        self.note.setVisible(ai)
        self.show_basis.setVisible(ai and bool(said.basis))
        self.show_basis.setText(t("raise.less" if self.open else "raise.basis"))
        self.swap.setVisible(said is not None and bool(self.mine))
        self.swap.setText(t("raise.own_words" if ai else "raise.ai_words"))
        waiting = able and desk().ai == self.about
        self.wait.setText(t("ai.price_wait" if desk().held else "raise.ai_wait"))
        self.wait.setVisible(waiting)
        self.nod.setVisible(waiting and desk().held)
        self.go.setVisible(able and desk().ai != self.about)
        words = t("raise.ai_go" if said is None else "raise.ai_again")
        self.go.setText(t("raise.ai_cost", do=words, cost=desk().cost) if desk().cost else words)
        self.setVisible(ai or bool(self.mine) or able)


# ---- 养成方案 ----
class Long(Text):
    """很多行的一段。排一次版要问它几十遍有多高，量过的记着，不然点开「怎么算的」会卡一下。"""

    def __init__(self, *args):
        self.known = {}
        super().__init__(*args)

    def heightForWidth(self, width: int) -> int:
        if width not in self.known:
            self.known[width] = super().heightForWidth(width)
        return self.known[width]

    def setText(self, text: str) -> None:
        self.known.clear()
        super().setText(text)

    def event(self, event) -> bool:
        if event.type() in (QEvent.Type.Polish, QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.known.clear()                         # 字的大小变了，量过的不算
        return super().event(event)


HEADS = tuple(f"raise.col_{name}" for name in ("name", "need", "have", "lack", "where", "times", "cost"))


class Cells(_Paint):
    """一种材料一行。够宽就一样一列；窄了换成两行字，写的是同样几样。不知道有多少的垫一层黄底，左边一道边，不只靠颜色分。"""
    TALL, HEAD, WIDE, NUMBER, TIMES, GAP = 34, 26, 520, 60, 44, 8

    def __init__(self, parent=None):
        super().__init__(parent)
        self.wide = True

    def sizeHint(self, _option, index) -> QSize:
        return QSize(0, self.HEAD if isinstance(index.model().rows[index.row()], tuple) else self.TALL if self.wide else 50)

    def spots(self, rect: QRect) -> list:
        """每列占哪一段：名字，三个数，去哪刷，两个数。"""
        name = 118 if rect.width() < 640 else 170
        where = rect.width() - name - 3 * self.NUMBER - 2 * self.TIMES - 6 * self.GAP
        found, x = [], rect.left()
        for wide in (name, self.NUMBER, self.NUMBER, self.NUMBER, where, self.TIMES, self.TIMES):
            found.append(QRect(x, rect.top(), max(0, wide), rect.height()))
            x += wide + self.GAP
        return found

    def paint(self, painter, option, index) -> None:
        row, rect = index.model().rows[index.row()], option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        body = rect.adjusted(8, 0, -8, 0)
        if isinstance(row, tuple):
            for i, (spot, text) in enumerate(zip(self.spots(body), row)):
                self.line(painter, spot, text, "note", "text2", self._side(i))
            self.under(painter, rect)
            painter.restore()
            return
        if row.unsure:
            painter.fillRect(rect.adjusted(0, 1, 0, -1), QColor(look.color("warn_soft")))
            painter.fillRect(QRect(rect.left(), rect.top() + 1, 3, rect.height() - 2), QColor(look.color("warn")))
        self.under(painter, rect)
        self.back(painter, option)
        (self._columns if self.wide else self._lines)(painter, body, row)
        painter.restore()

    @staticmethod
    def _side(i: int):
        return Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignLeft if i in (0, 4) else Qt.AlignmentFlag.AlignRight)

    def _columns(self, painter, body: QRect, row) -> None:
        spots = self.spots(body)
        where = t("raise.also") if row.also else row.where
        if row.times and QFontMetrics(_font(painter.font(), "small")).horizontalAdvance(where) > spots[4].width():
            where = bare(where)
        texts = (row.name, today.short(row.need), t("raise.unseen") if row.unsure and not row.have else today.short(row.have),
                 today.short(row.lack) if row.lack else t("raise.enough"), where if row.lack else "",
                 t("raise.times", n=row.times) if row.times else "", str(row.stamina) if row.stamina else "")
        inks = ("text", "text2", "warn" if row.unsure else "text2", "text" if row.lack else "good", "text", "text", "text2")
        for i, (spot, text, ink) in enumerate(zip(spots, texts, inks)):
            self.line(painter, spot, text, "panel" if i == 3 else "small", ink, self._side(i))

    def _lines(self, painter, body: QRect, row) -> None:
        body = body.adjusted(0, 6, 0, -6)
        half = QRect(body.left(), body.top(), body.width(), body.height() // 2)
        lack = t("raise.row_lack", n=today.short(row.lack)) if row.lack else t("raise.enough")
        self.line(painter, half, lack, "panel", "text" if row.lack else "good", self._side(3))
        self.line(painter, half.adjusted(0, 0, -110, 0), row.name, "panel", "text")
        self.line(painter, half.translated(0, half.height()), said_of(row), "note", "text2")


def said_of(row) -> str:
    """一行念出来，窄的时候第二行写的也是它。"""
    have = t("raise.row_dim" if row.unsure and not row.have else "raise.row_have", need=today.short(row.need), have=today.short(row.have))
    where = t("raise.row_runs", where=row.where, n=row.times, cost=row.stamina) if row.times else row.where
    return "　".join(filter(None, (have, where if row.lack else "")))


class Table(List):
    """材料表。有多高摆多高，自己不滚，跟着外面一起滚。"""

    def __init__(self):
        self.cells = Cells()
        super().__init__(self.cells, lambda row: "，".join(row) if isinstance(row, tuple) else
                         f"{row.name}，{t('raise.row_lack', n=row.lack) if row.lack else t('raise.enough')}，{said_of(row)}", t("raise.plan"))
        self.cells.setParent(self)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizeAdjustPolicy(QAbstractScrollArea.SizeAdjustPolicy.AdjustIgnored)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.goods = ()

    def show_goods(self, goods: tuple) -> None:
        self.goods = goods
        self.cells.wide = self.width() >= Cells.WIDE
        rows = [tuple(map(t, HEADS)), *goods] if self.cells.wide else list(goods)
        self.show_rows(rows)
        tall = sum(self.cells.sizeHint(None, self.rows.index(i, 0)).height() for i in range(len(rows)))
        self.setFixedHeight(tall + 2)
        self.setVisible(bool(goods))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.goods and self.cells.wide != (self.width() >= Cells.WIDE):
            self.show_goods(self.goods)

    def viewportEvent(self, event) -> bool:
        """放不下、省掉了的，鼠标停着看全。"""
        if event.type() == QEvent.Type.ToolTip:
            index = self.indexAt(event.pos())
            QToolTip.showText(event.globalPos(), self.rows.said(self.rows.rows[index.row()]) if index.isValid() else "", self)
            return True
        return super().viewportEvent(event)


class Wish(QFrame):
    """练一个角色：是谁、现在什么样、练到哪一步。"""

    def __init__(self, key: str, fix: Callable):
        super().__init__()
        self.setObjectName("card")
        self.key, self.ids = key, ()
        self.name, self.now = Text(face="panel", wrap=False), Text(face="small", ink="text2")
        self.fix = small(t("raise.fix"), lambda: fix(self.key, self.fix))
        self.up, self.out = small("", lambda: self._swap(), icon="chevron-up"), small("", lambda: self._drop(), icon="x")
        self.goal = choose((), self._pick)
        self.own = QWidget()
        own = FlowLayout(self.own, spacing=10)
        self.level, self.rank = (self._own(own, name, most) for name, most in (("level", 100), ("rank", 12)))
        self.kibo, self.gears = QCheckBox(), QCheckBox()
        for box, name in ((self.kibo, "kibo"), (self.gears, "gears")):
            box.clicked.connect(lambda on, name=name: self._put(**{name: bool(on)}))
        top = QHBoxLayout()
        top.setSpacing(8)
        for widget in (self.name, self.now, self.fix, self.up, self.out):
            top.addWidget(widget, int(widget is self.now))
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 8, 10, 10)
        box.setSpacing(6)
        box.addLayout(top)
        self.goal_line = Line(t("raise.to"), self.goal, fill=True)
        box.addWidget(self.goal_line)
        box.addWidget(self.own)
        box.addWidget(self.kibo)
        box.addWidget(self.gears)

    def _own(self, row, name: str, most: int) -> NumberBox:
        """自己填练到多少。最小那一格是不管。"""
        box = number(0, 0, most, 1, lambda n: self._put(own={**self.wish.get("own", {}), name: int(n)}))
        box.spin_box.setSpecialValueText(t("raise.own_any"))
        box.spin_box.setAccessibleName(t(f"raise.own_{name}"))
        holder = QWidget()
        line = QHBoxLayout(holder)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(8)
        line.addWidget(Text(t(f"raise.own_{name}"), "small", "text2", wrap=False))
        line.addWidget(box)
        row.addWidget(holder)
        return box

    # ---- 改 ----
    @property
    def wish(self) -> dict:
        return next((wish for wish in desk().mine.wishes if wish["hero"] == self.key), {})

    def _put(self, **values) -> None:
        if wish := self.wish:
            wish.update(values)
            desk().change()

    def _pick(self, i: int) -> None:
        """选「自己填」的，先填上比现在高 10 级，不是从头填。"""
        goal = self.ids[i]
        person = desk().made.sheet.seen.person(self.key)
        own = self.wish.get("own") or {}
        if goal == "own" and not any(own.values()):
            own = {"level": min(self.level.spin_box.maximum(), (person.now.get("level", 1) if person else 1) + 10)}
        self._put(goal=goal, own=own)

    def _swap(self) -> None:
        wishes = desk().mine.wishes
        i = next(i for i, wish in enumerate(wishes) if wish["hero"] == self.key)
        wishes.insert(0, wishes.pop(i))
        desk().change()

    def _drop(self) -> None:
        one = desk()
        one.mine.wishes = [wish for wish in one.mine.wishes if wish["hero"] != self.key]
        one.change()

    # ---- 画 ----
    def show_wish(self, i: int, wish: dict, made) -> None:
        person, name = made.sheet.seen.person(self.key), dict(made.heroes).get(self.key, "")
        now = person.now if person else {}
        self.name.setText(name)
        self.now.setText(t("raise.now", n=now["level"], rank=term("rank"), k=now["rank"]) if {"level", "rank"} <= now.keys()
                         else t("raise.now_dim", n=now["level"]) if "level" in now else t("raise.now_none"))
        self.fix.setAccessibleName(t("raise.fix_hero", name=name))
        self.up.setVisible(i > 0)
        for button, key in ((self.up, "raise.first"), (self.out, "raise.drop")):
            button.setToolTip(t(key, name=name))
            button.name_it(t(key, name=name))
        choices = made.choices.get(self.key, ())
        self.ids = tuple(choice.id for choice in choices)
        fill(self.goal, [goal_words(choice, made) for choice in choices], self.ids.index(wish["goal"]) if wish["goal"] in self.ids else -1)
        self.goal.setAccessibleName(f"{name}，{t('raise.to')}")
        self.own.setVisible(wish["goal"] == "own")
        most = next((choice.goal for choice in choices if choice.id == "full"), {})
        for box, key in ((self.level, "level"), (self.rank, "rank")):
            if box.spin_box.maximum() != most.get(key, box.spin_box.maximum()):
                box.setRange(0, most[key])
            show_number(box, (wish.get("own") or {}).get(key) or 0)
        kibo, gears = person.kibo if person else (), person.gears if person else ()
        for box, on, words in ((self.kibo, kibo, t("raise.with_kibo", name=kibo[0]) if kibo else ""), (self.gears, gears, t("raise.with_gears", n=len(gears)))):
            box.setVisible(bool(on))
            box.setText(words)
        put(self.kibo, wish.get("kibo") is True)
        put(self.gears, wish.get("gears") is True)


def goal_words(choice, made) -> str:
    """一种现成的目标叫什么，写清练到多少。"""
    goal, terms = choice.goal, {name: made.terms.get(name, "") for name in ("rank", "gift")}
    if choice.id == "next":
        words = t("raise.goal_lit", **terms) if "filled" in goal else t("raise.goal_next", n=goal["rank"], **terms)
    elif choice.id == "skills":
        words = t("raise.goal_skills", names="、".join(goal["skills"]))
    else:
        words = t(f"raise.goal_{choice.id}", n=goal.get("level", 0), **terms)
    return t("raise.goal_done", goal=words) if choice.done else words


class Guess(QFrame):
    """哪些数是先估的，一条一句，和改它们的地方。"""

    def __init__(self, fix: Callable):
        super().__init__()
        self.setObjectName("dim")
        self.fix, self.open = fix, False
        self.lines, self.fill = Text(face="small"), small(t("raise.guess_fill"), lambda: self.fix(self.fill))
        self.change = small(t("raise.guess_go"), self._open)
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 9, 12, 10)
        box.setSpacing(6)
        box.addWidget(Text(t("raise.guess"), "panel"))
        box.addWidget(self.lines)
        box.addLayout(across(self.fill, self.change))
        self.per_day = number(240, 10, 2000, 10, lambda n: self._put(per_day=int(n)))
        self.spare = number(0, 0, 2000, 10, self._spare)
        self.spare.spin_box.setSpecialValueText(t("raise.set_spare_all"))
        self.reach = choose((), self._reach)
        self.player = number(0, 0, 99, 1, lambda n: self._put(player=int(n) or None))
        self.player.spin_box.setSpecialValueText(t("raise.set_spare_all"))
        self.crisis = flip(lambda on: self._put(crisis=bool(on) or None))
        self.set_lines = [Line(t("raise.set_day"), self.per_day), Line(t("raise.set_spare"), self.spare, t("raise.set_spare_note")),
                          Line(t("raise.set_reach"), self.reach, fill=True), Line(t("raise.set_player", player=term("player")), self.player, t("raise.set_player_note")),
                          Line(t("raise.set_crisis"), self.crisis, t("raise.set_crisis_note"))]
        for line in self.set_lines:
            box.addWidget(line)

    def _open(self) -> None:
        self.open = not self.open
        self._show_lines()
        (self.per_day.spin_box if self.open else self.change).setFocus()

    def _show_lines(self) -> None:
        for line in self.set_lines:
            line.setVisible(self.open)
        self.change.setText(t("raise.less" if self.open else "raise.guess_go"))

    @staticmethod
    def _put(**values) -> None:
        one = desk()
        one.mine.set = {key: value for key, value in {**one.mine.set, **values}.items() if value is not None}
        one.change()

    def _spare(self, n) -> None:
        self._put(spare=[desk().day, int(n), today.clock(_now())] if n else None)

    def _reach(self, i: int) -> None:
        self._put(reach=(None, today.MANY, *desk().made.levels)[i])

    def show_guess(self, made, dim: bool) -> None:
        kept, lines = desk().mine.set, made.sheet.guess
        self.setVisible(bool(lines) or self.open or bool(kept))
        self.lines.say("\n".join(lines))
        self.fill.setVisible(dim)
        show_number(self.per_day, made.per_day)
        self.set_lines[0].tell(t("raise.set_day_note", n=made.regen))
        spare = kept.get("spare") or ("", 0)
        show_number(self.spare, spare[1] if spare[0] == made.sheet.day else 0)
        reach = kept.get("reach")
        fill(self.reach, [t("raise.set_reach_auto", n=made.reach if reach is None else today.reach_of(mines.Mine(), made.sheet.seen.people)), t("raise.set_reach_all"),
                          *(t("raise.set_reach_n", n=n) for n in made.levels)],
             0 if reach is None else 1 if reach not in made.levels else 2 + made.levels.index(reach))
        self.set_lines[3].name.setText(t("raise.set_player", player=term("player")))
        show_number(self.player, kept.get("player") or 0)
        put(self.crisis, kept.get("crisis") is True)
        self._show_lines()


class PetCard(QFrame):
    """一个角色带哪只奇波、因子怎么搭。照搬游戏自己的推荐。"""

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        self.title, self.lines = Text(face="panel"), Text(face="small")
        self.factor, self.best = Text(t("raise.factor"), "panel"), Text(face="small")
        self.note = Text(t("raise.factor_note"), "note", "text2")
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 9, 12, 10)
        box.setSpacing(5)
        for widget in (self.title, self.lines, self.factor, self.best, self.note):
            box.addWidget(widget)

    def show_pet(self, pet) -> None:
        self.title.setText(t("raise.pet", name=pet.hero))
        said = [t("raise.pet_has", name=pet.has[0], n=pet.has[1]) + (t("raise.pet_gap", n=pet.gap) if pet.gap else "") if pet.has else t("raise.pet_unseen")]
        if pet.wish:
            said.append(t("raise.pet_same") if pet.has and pet.has[0] in pet.wish else t("raise.pet_wish", names="、".join(pet.wish)))
        said += [t("raise.pet_box", name=name, box=box, slot=slot, n=level) for name, box, slot, level in pet.boxed]
        self.lines.setText("\n".join(said))
        best = [t("raise.factor_best", name=pet.of, tier=pet.factors[0][0], names="、".join(pet.factors[0][1]))] if pet.factors else []
        best += [t("raise.factor_next", tier=pet.factors[1][0])] if len(pet.factors) > 1 else []
        best += [t("raise.factor_from", where="、".join(pet.fruit))] if pet.fruit else []
        self.best.setText("".join(best))
        for widget in (self.factor, self.best):
            widget.setVisible(bool(best))
        self.note.setVisible(bool(best or pet.wish))


class PlanPanel(Block):
    """养成方案。最上面一句就是今天该刷什么；下面是材料表、怎么算的、为什么这么排、奇波带哪只。选过练谁以后，选的那几行收起来，点「换个目标」再打开。"""

    def __init__(self):
        super().__init__()
        self.column = column = self.roll()
        self.area = self.findChild(QScrollArea)
        self.title, self.line, self.aim = Text(face="title_narrow"), Text(face="body"), Text(face="small", ink="text2")
        self.swap, self.go = small(t("raise.change"), self._edit), small("", self._go, "primary")
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(self.title, 1)
        top.addWidget(self.swap, 0, Qt.AlignmentFlag.AlignTop)
        column.addLayout(top)
        self.home, self.see_home, self.drop = small(t("raise.home"), lambda: self._home(True), "primary"), Link(t("raise.home_go")), Link(t("raise.home_drop"))
        self.see_home.clicked.connect(lambda: self.pressed.emit(Press("", "see_block", "todo")))
        self.drop.clicked.connect(lambda: self._home(False))
        self.homed = Text(t("raise.home_on"), "small", "text2")
        for widget in (self.line, self.aim, self.homed):
            column.addWidget(widget)
        column.addLayout(across(self.go, self.home, self.see_home, self.drop, gap=12))
        self.wishes, self.picks = {}, QVBoxLayout()
        self.picks.setSpacing(look.ROW_GAP)
        column.addLayout(self.picks)
        self.add = choose((), self._add)
        self.add.setPlaceholderText(t("raise.add"))
        self.add.setMinimumWidth(180)
        self.add.setAccessibleName(t("raise.add"))
        column.addWidget(self.add, 0, Qt.AlignmentFlag.AlignLeft)
        self.fix, self.guess = Fix(), Guess(self._fill)
        self.table, self.all, self.rest, self.tip = Table(), False, Link(), Text(t("raise.table_tip"), "note", "text2")
        self.rest.clicked.connect(self._rest)
        self.table.pressed_row.connect(lambda row: self._goods((row.key,), self.table))
        self.table.selectionModel().currentChanged.connect(self._follow)
        self.counted, self.how = Text(t("raise.counted"), "note", "text2"), Link(t("raise.how"))
        self.how.clicked.connect(self._how)
        self.steps, self.told = QWidget(), []          # 一段两个：小标题，下面几行
        self.steps_box = QVBoxLayout(self.steps)
        self.steps_box.setContentsMargins(0, 0, 0, 0)
        self.steps_box.setSpacing(4)
        self.steps.hide()
        self.why, self.pets = Say("plan"), []
        self.why.asked.connect(lambda: self.pressed.emit(Press("", "ask_ai", "plan")))
        self.why.going.connect(lambda: self.pressed.emit(Press("", "see_block", "myai")))
        self.pet_box = QVBoxLayout()
        self.pet_box.setSpacing(look.ROW_GAP)
        for widget in (self.guess, self.fix, self.table, self.rest, self.tip, self.counted):
            column.addWidget(widget)
        column.addWidget(self.how, 0, Qt.AlignmentFlag.AlignLeft)
        column.addWidget(self.steps)
        column.addWidget(self.why)
        column.addLayout(self.pet_box)
        column.addStretch(1)
        self.paint_style()
        self.sync()

    def rests(self) -> tuple:
        return self.go, self.swap, self.add

    # ---- 点了以后 ----
    def _edit(self) -> None:
        one = desk()
        one.editing = not one.editing
        one.redraw()

    def _add(self, i: int) -> None:
        """加一个。读到过的一上来是「升到等级上限」，好歹先给个数；已经到顶的给下一样。"""
        one, key = desk(), self.add.keys[i]
        choices = [choice for choice in one.made.choices.get(key, ()) if choice.id != "own"]
        goal = next((choice.id for choice in choices if not choice.done), "own")
        one.mine.wishes.append({"hero": key, "goal": goal, "own": {}})
        one.editing = True
        one.change()

    def _go(self) -> None:
        """还没看过背包的、没有资料的：带人去「读背包」那一块，或者再找一次资料。"""
        if desk().made.growth:
            self.pressed.emit(Press("", "see_block", "bag"))
        else:
            desk().look_again()

    def _home(self, on: bool) -> None:
        one = desk()
        one.mine.home = on
        one.change(work=False)
        self.pressed.emit(Press("", "todo_home", on))

    def _hero(self, key: str, back) -> None:
        self.fix.hero(key, back)
        self._show(self.fix)

    def _goods(self, keys, back) -> None:
        self.fix.goods(keys, back)
        self._show(self.fix)

    def _fill(self, back) -> None:
        self._goods([row.key for row in desk().made.sheet.rows if row.unsure], back)

    def _show(self, widget) -> None:
        """滚到整张都看得见。"""
        self.column.activate()
        self.area.ensureWidgetVisible(widget, 0, 12)

    def _follow(self, now, _before) -> None:
        """用方向键在表里走，外面跟着滚。"""
        if self.table.hasFocus() and now.isValid():
            spot = self.table.visualRect(now)
            self.area.ensureVisible(0, self.table.y() + spot.center().y(), 0, spot.height())

    def _rest(self) -> None:
        self.all = not self.all
        self._draw_table(desk().made.sheet.rows)

    def _how(self) -> None:
        on = self.steps.isHidden()
        self.steps.setVisible(on)
        self.how.setText(t("raise.less" if on else "raise.how"))
        self._draw_steps(desk().made.sheet)

    # ---- 画 ----
    def draw(self) -> None:
        one = desk()
        made, mine = one.made, one.mine
        sheet = made.sheet if made else None
        self.swap.setVisible(sheet is not None and sheet.ok and bool(mine.wishes))
        self.swap.setText(t("raise.changed" if one.editing else "raise.change"))
        editing = sheet is not None and (one.editing or not mine.wishes or not sheet.ok)       # 填错了的，改的地方直接打开
        self._draw_picks(made, editing)
        self.aim.say("；".join(t("raise.aim", name=name, what=what) for _key, name, what in sheet.wishes if what) if sheet and not editing else "")
        self._draw_head(made)
        works = sheet is not None and sheet.ok and bool(sheet.wishes)
        self.guess.setVisible(works)
        if works:
            self.guess.show_guess(made, any(row.unsure for row in sheet.rows))
        self._draw_table(sheet.rows if works else ())
        for widget in (self.tip, self.counted, self.how):
            widget.setVisible(works and bool(sheet.rows))
        if not works:
            self.steps.hide()
            self.how.setText(t("raise.how"))
        self._draw_steps(sheet)
        self.why.show_words(sheet.why if works else ())
        self._draw_pets(made.pets if works else ())

    def _draw_table(self, rows: tuple) -> None:
        """够了的先收着，一眼只看到差的。"""
        enough = sum(not row.lack for row in rows)
        self.table.show_goods(rows if self.all else tuple(row for row in rows if row.lack))
        self.rest.setVisible(bool(enough))
        self.rest.setText(t("raise.less") if self.all else t("raise.rest_enough", n=enough))

    def _draw_picks(self, made, editing: bool) -> None:
        """一个角色一行，点了「换个目标」才造。留着的只换字，不重造：正点着的下拉框要是被换掉，焦点就没了。"""
        known = dict(made.heroes) if made else {}
        wishes = [wish for wish in desk().mine.wishes if wish["hero"] in known]
        keep = {wish["hero"] for wish in wishes}
        gone = [self.wishes.pop(key) for key in list(self.wishes) if key not in keep]
        if any(self.fix.back is row.fix for row in gone):
            self.fix.back = None                       # 正改着他，又不练他了
            self.fix.shut()
        clear(gone)
        for row in self.wishes.values():
            row.setVisible(editing)
        for i, wish in enumerate(wishes if editing else ()):
            row = self.wishes.get(wish["hero"])
            if row is None:
                row = self.wishes[wish["hero"]] = Wish(wish["hero"], self._hero)
            if self.picks.indexOf(row) != i:
                self.picks.insertWidget(i, row)
            row.show()
            row.show_wish(i, wish, made)
        self.add.setVisible(editing)
        if editing:
            seen = made.sheet.seen
            left = sorted((row for row in made.heroes if row[0] not in keep), key=lambda row: -(seen.person(row[0]) or today.Person("", "")).now.get("level", 0))
            self.add.keys = [key for key, _name in left]
            fill(self.add, [t("raise.add_row", name=name, n=one.now["level"]) if (one := seen.person(key)) and "level" in one.now else t("raise.add_dim", name=name)
                            for key, name in left], -1)

    def _draw_head(self, made) -> None:
        one = desk()
        self.notice.need(made is not None and not made.growth)
        sheet, wishes = made.sheet if made else None, one.mine.wishes
        title, line, go, ink = "", "", "", "text"
        if made is None:
            title = one.waiting
        elif not made.growth:
            title, line, go = self._no_data("raise.no_pack", "raise.missing_plan")
        elif not wishes:
            title, line = t("raise.start"), t("raise.start_line" if sheet.seen.at else "raise.start_blind" if one.icons else "raise.start_own")
            go = "" if sheet.seen.at or not one.icons else t("raise.go_bag")           # 没有小图，去了也认不出来：不往那颗灰的按钮上带
        elif not sheet.ok:
            title, line, ink = t("raise.wrong"), "\n".join(sheet.problems), "warn"
        elif not sheet.wishes:                         # 刚选上，还没算出来；或者换了资料，选的那个没有了
            title = t("raise.working" if one.busy else "raise.start")
        else:
            title, line = self._today(sheet)
        self.title.setText(title)
        self.line.say("\n".join(filter(None, (line, one.trouble if made else ""))))
        self.line.dress(ink=ink)
        self.go.setVisible(bool(go))
        self.go.setText(go)
        self.go.setEnabled(not one.hunting)
        works, homed = sheet is not None and sheet.ok and bool(sheet.wishes), one.mine.home
        self.home.setVisible(works and not homed)
        for widget in (self.homed, self.see_home, self.drop):
            widget.setVisible(works and homed)

    @staticmethod
    def _today(sheet) -> tuple:
        """大字那一句，和下面的几句。"""
        rows, plan = desk().rows() or [], sheet.plan
        left, days = [row for row in rows if not row["done"]], plan["days"]
        if left:
            runs = "、".join(t("raise.run", name=bare(row["name"]), n=row["times"]) for row in left[:3]) + (t("raise.run_more", n=len(left)) if len(left) > 3 else "")
            title = t("raise.today_left" if len(left) < len(rows) else "raise.today", runs=runs)
            started, cost, safe = len(left) < len(rows), sum(row["times"] * row["stamina"] for row in left), plan["unlucky"]["days"]
            if plan["stamina"] > cost:                 # 勾掉一些以后，剩下的可能一天就装得下，可后面几天的还排着
                days = max(2, days)
            line = [t("raise.cost_left", n=cost) if started and cost else t("raise.cost", n=cost, all=sheet.budget) if cost else "",
                    t("raise.days_long", n=days) if days >= 1000 else t("raise.days_left" if started else "raise.days_one") if days <= 1 and safe <= 1
                    else t("raise.days_more", n=days, k=safe) if safe > days else t("raise.days", n=days)]
        else:
            title = t("raise.today_done" if rows else "raise.today_none" if sheet.rows and any(row.lack for row in sheet.rows) else "raise.reached")
            line = [t("raise.tomorrow") if rows and plan["runs"] else ""]
        gather, stuck = len(plan["gather"]), len(plan["stuck"])
        line += [t("raise.gather", n=gather) if gather and not left else "", t("raise.stuck", n=stuck) if stuck else ""]
        return title, "".join(line)

    def _draw_steps(self, sheet) -> None:
        """「怎么算的」没点开就不造：练满的那种有上百行。"""
        steps = () if sheet is None or self.steps.isHidden() else sheet.steps
        while len(self.told) < 2 * len(steps):
            for widget in (Text(face="panel"), Long("", "small", "text2")):
                self.steps_box.addWidget(widget)
                self.told.append(widget)
        for i, widget in enumerate(self.told):
            step = steps[i // 2] if i < 2 * len(steps) else ("", ())
            widget.say("\n".join(step[1]) if i % 2 else step[0])

    def _draw_pets(self, pets: tuple) -> None:
        while len(self.pets) < len(pets):
            self.pets.append(PetCard())
            self.pet_box.addWidget(self.pets[-1])
        for i, widget in enumerate(self.pets):
            widget.setVisible(i < len(pets))
            if i < len(pets):
                widget.show_pet(pets[i])


# ---- 推荐队伍 ----
class Mate(QFrame):
    """队里的一个人：叫什么，干什么。主打的框是主色，下面也写着字，不只靠颜色分。"""

    def __init__(self):
        super().__init__()
        self.setObjectName("mate")
        self.name, self.role = Text(face="panel", wrap=False), Text(face="note", ink="text2", wrap=False)
        box = QVBoxLayout(self)
        box.setContentsMargins(4, 6, 4, 7)
        box.setSpacing(1)
        for label in (self.name, self.role):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            box.addWidget(label)

    def show_mate(self, member) -> None:
        self.name.setText(member.name)
        self.role.setText(t(f"raise.role_{member.role}"))
        lead = member.role == "lead"
        if self.property("lead") != lead:
            self.setProperty("lead", lead)
            repolish(self)


class TeamCard(QFrame):
    """一队：三个人、一句理由、缺什么。点「看细的」再露出出场先后、奇波、装备；进阶里还能看每一项怎么打的分。头一队先打开着。"""

    def __init__(self, n: int, raise_them: Callable):
        super().__init__()
        self.setObjectName("card")
        self.open, self.scored, self.squad = n == 1, False, None
        self.number, self.best = Text(t("raise.team_n", n=n), "panel", wrap=False), Text(t("raise.team_best") if n == 1 else "", "note", "accent_text", wrap=False)
        self.more = Link()
        self.more.clicked.connect(self._more)
        self.mates = [Mate() for _ in range(3)]
        self.reason, self.lacks, self.detail, self.parts = Text(face="body"), *(Text(face="small", ink="text2") for _ in range(3))
        self.score = Link()
        self.score.clicked.connect(self._score)
        self.low = small("", lambda: raise_them(self.squad))
        top = QHBoxLayout()
        top.setSpacing(8)
        for widget in (self.number, self.best):
            top.addWidget(widget)
        top.addStretch(1)
        top.addWidget(self.more)
        trio = QHBoxLayout()
        trio.setSpacing(8)
        for mate in self.mates:
            trio.addWidget(mate, 1)
        box = QVBoxLayout(self)
        box.setContentsMargins(12, 6, 12, 11)
        box.setSpacing(6)
        box.addLayout(top)
        box.addLayout(trio)
        for widget in (self.reason, self.lacks, self.detail, self.parts, self.score):
            box.addWidget(widget)
        box.addWidget(self.low, 0, Qt.AlignmentFlag.AlignLeft)

    def _more(self) -> None:
        self.open = not self.open
        self._draw_detail()

    def _score(self) -> None:
        self.scored = not self.scored
        self._draw_detail()

    def show_squad(self, squad, level, suits: dict, advanced: bool) -> None:
        self.squad, self.level, self.suits, self.advanced = squad, level, suits, advanced
        self.setAccessibleName(f"{self.number.text()}：{'、'.join(one.name for one in squad.members)}")
        for mate, one in zip(self.mates, squad.members):
            mate.show_mate(one)
        for i, mate in enumerate(self.mates):
            mate.setVisible(i < len(squad.members))
        self.reason.setText(squad.reason)
        self.lacks.say(t("raise.team_lacks", what="；".join(squad.lacks)) if squad.lacks else "")
        weak = [one.name for one in squad.members if one.low]
        self.low.setVisible(bool(weak))
        self.low.setText(t("raise.team_low", names="、".join(weak), n=level or 0))
        self._draw_detail()

    def _draw_detail(self) -> None:
        self.detail.say("\n".join(self._detail(self.squad, self.suits)) if self.open else "")
        scored = self.open and self.advanced and bool(self.squad.parts)
        self.parts.say("\n".join(t("raise.team_part", name=name, why=why) for name, why in self.squad.parts) if scored and self.scored else "")
        self.score.setVisible(scored)
        for link, word in ((self.more, "raise.less" if self.open else "raise.team_open"), (self.score, "raise.team_unscore" if self.scored else "raise.team_score")):
            link.setText(t(word))
            link.setAccessibleName(f"{t(word)}：{self.number.text()}")

    @staticmethod
    def _detail(squad, suits) -> list:
        said = [t("raise.team_order", names="、".join(squad.order))]
        for mine in (True, False):
            if names := "，".join(t("raise.team_with", who=who, name=name) for who, name, own in squad.kibo if own is mine):
                said.append(t("raise.team_kibo" if mine else "raise.team_kibo_wish", names=names))
        if suited := [(one.name, suits[one.key]) for one in squad.members if one.key in suits]:
            said += [t("raise.team_gear"), *(t("raise.team_gear_row", who=who, names="、".join(gears)) for who, gears in suited)]
        if squad.unsure:
            said.append(t("raise.team_unsure", what="；".join(squad.unsure)))
        return said


class FightCells(_Paint):
    """选关的一行：关名，后面小字写是哪一种。"""
    TALL = 32

    def sizeHint(self, _option, _index) -> QSize:
        return QSize(0, self.TALL)

    def paint(self, painter, option, index) -> None:
        one, rect = index.model().rows[index.row()], option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.under(painter, rect)
        self.back(painter, option)
        body = rect.adjusted(8, 0, -14, 0)
        wide = self.line(painter, body, one.kind, "note", "text2", Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        self.line(painter, body.adjusted(0, 0, -wide - 10, 0), one.name, "body", "text")
        painter.restore()


class TeamPanel(Block):
    """推荐队伍：选一关，出三队。没选过就先给今天要刷的那一关。"""

    def __init__(self):
        super().__init__()
        self.picking, self.kinds = False, ()
        column = self.roll()
        self.column, self.area = column, self.findChild(QScrollArea)
        self.title, self.line = Text(face="step"), Text(face="small", ink="text2")
        self.swap, self.go = small(t("raise.team_change"), self._swap), small("", self._go, "primary")
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(self.title, 1)
        top.addWidget(self.swap, 0, Qt.AlignmentFlag.AlignTop)
        column.addLayout(top)
        column.addWidget(self.line)
        column.addWidget(self.go, 0, Qt.AlignmentFlag.AlignLeft)
        self.level = choose((), self._level)
        self.level_line = Line(t("raise.team_level"), self.level, fill=True)
        column.addWidget(self.level_line)
        # 今天要刷的几关，点一下就换过去
        self.near, self.near_buttons = QWidget(), []
        self.near_row, said = FlowLayout(self.near, spacing=6), Text(t("raise.team_today"), "small", "text2", wrap=False)
        said.setMinimumHeight(look.BUTTON_SMALL)       # 和后面的按钮一样高，字才对得齐
        self.near_row.addWidget(said)
        column.addWidget(self.near)
        # 选一关
        self.finder = QWidget()
        inside = QVBoxLayout(self.finder)
        inside.setContentsMargins(0, 0, 0, 0)
        inside.setSpacing(6)
        self.kind, self.word = choose((), lambda _i: self._sift()), QLineEdit()
        self.kind.setAccessibleName(t("raise.team_kind"))
        self.word.setPlaceholderText(t("raise.team_find"))
        self.word.setAccessibleName(t("raise.team_find"))
        self.word.setClearButtonEnabled(True)
        self.word.textChanged.connect(lambda _text: self._sift())
        self.word.returnPressed.connect(self._first)
        self.found = List(FightCells(), lambda one: f"{one.name}，{one.kind}", t("raise.team_ask"))
        self.found.itemDelegate().setParent(self.found)
        self.found.pressed_row.connect(self._pick)
        self.nothing = Text(t("raise.team_none"), "small", "text2")
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.kind)
        row.addWidget(self.word, 1)
        inside.addLayout(row)
        inside.addWidget(self.found)
        inside.addWidget(self.nothing)
        column.addWidget(self.finder)
        # 三队
        self.missing, self.near_note = Text(face="small", ink="text2"), Text(face="small", ink="text2")
        column.addWidget(self.missing)
        column.addWidget(self.near_note)
        self.cards = [TeamCard(n, self._raise) for n in (1, 2, 3)]
        for one in self.cards:
            column.addWidget(one)
        self.why, self.note = Say("team"), Text(t("raise.team_note"), "note", "text2")
        self.why.asked.connect(lambda: self.pressed.emit(Press("", "ask_ai", "team")))
        self.why.going.connect(lambda: self.pressed.emit(Press("", "see_block", "myai")))
        column.addWidget(self.why)
        column.addWidget(self.note)
        column.addStretch(1)
        self.paint_style()
        self.sync()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.found.setFixedHeight(max(6 * FightCells.TALL, self.height() - 130) + 2)       # 地方大就多列几关，最少六行，外面自己滚

    def rests(self) -> tuple:
        return self.go, self.swap, self.word

    # ---- 点了以后 ----
    def _swap(self) -> None:
        self.picking = not self.picking
        self.draw()
        if self.picking:
            self.word.setFocus()

    def _go(self) -> None:
        if desk().made.battle:
            self.pressed.emit(Press("", "see_block", "bag"))
        else:
            desk().look_again()

    def _choose(self, id: int, tier) -> None:
        self.picking = False
        desk().mine.fight = {"id": id, "tier": tier}
        desk().change()

    def _pick(self, fight) -> None:
        """换了一关，档次尽量和刚才一样高；刚才没有的，挑不比最强的那个高的里面最难的。"""
        made = desk().made
        want = made.answer.level if made.answer and made.answer.level else made.reach or max((row.level or 0 for row in fight.levels), default=0)
        fits = [row for row in fight.levels if (row.level or 0) <= want] or fight.levels[:1]
        self._choose(fits[-1].id, fits[-1].tier)
        self.swap.setFocus()

    def _first(self) -> None:
        if self.found.rows.rows:
            self._pick(self.found.rows.rows[0])

    def _level(self, i: int) -> None:
        row = self.fight.levels[i]
        self._choose(row.id, row.tier)

    def _sift(self) -> None:
        kind = self.kinds[self.kind.currentIndex()] if self.kind.currentIndex() > 0 else ""
        rows = fights.sift(desk().made.fights, self.word.text(), kind)
        self.found.show_rows(rows)
        self.found.setVisible(bool(rows))
        self.nothing.setVisible(not rows)

    def _raise(self, squad) -> None:
        """等级不够的几个加进养成方案，练到这一关的等级。已经在里面的不动，免得把他选好的改了。"""
        one = desk()
        level, have = one.made.answer.level, {wish["hero"] for wish in one.mine.wishes}
        weak = [member for member in squad.members if member.low]
        fresh = [member for member in weak if member.key not in have]
        one.mine.wishes += [{"hero": member.key, "goal": "own", "own": {"level": level}} for member in fresh]
        one.change()
        tell(self, t("raise.team_added" if fresh else "raise.team_there", names="、".join(member.name for member in fresh or weak), n=level))
        self.pressed.emit(Press("", "see_block", "plan"))

    # ---- 画 ----
    @property
    def fight(self):
        """选着的是哪一关。"""
        made = desk().made
        answer = made.answer if made else None
        return next((one for one in made.fights if any(row.id == answer.id for row in one.levels)), None) if answer else None

    def _head(self, made, fight) -> tuple:
        """(大一点的那句, 小字, 按钮上写什么)。"""
        self.notice.need(made is not None and not made.battle)
        if made is None:
            return desk().waiting, "", ""
        if not made.battle:
            return self._no_data("raise.no_battle", "raise.missing_team")
        if not made.known:
            return (t("raise.team_nobody"), *((t("raise.team_nobody_note"), t("raise.go_bag")) if desk().icons else (t("raise.team_noicons"), "")))
        if fight is None or self.picking:
            return t("raise.team_ask"), t("raise.team_gone") if desk().mine.fight and made.answer is None else "", ""
        return fight.id, "", ""

    def draw(self) -> None:
        made, fight = desk().made, self.fight
        answer, (title, line, go) = made.answer if made else None, self._head(made, fight)
        ask = made is not None and made.battle and bool(made.known)          # 有关可选、有人可配
        picking = ask and (self.picking or fight is None)
        self.title.setText(title)
        self.line.say(line)
        self.go.setVisible(bool(go))
        self.go.setText(go)
        self.go.setEnabled(not desk().hunting)
        self.swap.setVisible(ask and fight is not None)
        self.swap.setText(t("set.no" if picking else "raise.team_change"))
        self._draw_finder(made, picking)
        self._draw_near(made if ask else None, answer)
        levels = fight.levels if fight and ask and not picking else ()
        self.level_line.setVisible(len(levels) > 1)
        if levels:
            fill(self.level, [row.text for row in levels], next((i for i, row in enumerate(levels) if (row.id, row.tier) == (answer.id, answer.tier)), -1))
        squads = answer.squads if answer and ask and not picking else ()
        said = answer is not None and ask and not picking
        self.missing.say("；".join(answer.missing) + "。" if said and answer.missing else "")
        self.near_note.say(answer.note + "。" if squads and answer.note else "")
        for i, one in enumerate(self.cards):
            one.setVisible(i < len(squads))
            if i < len(squads):
                one.show_squad(squads[i], answer.level, made.outfits, self.advanced())
        self.why.show_words(())                        # 每一队自己写着理由，这一格 AI 说过、或者能请它讲才露出来
        self.why.setVisible(bool(squads) and ("team" in desk().words or bool(desk().ai)))
        self.note.setVisible(bool(squads))

    def _draw_finder(self, made, picking: bool) -> None:
        self.finder.setVisible(picking)
        if not picking:
            return
        kinds = ("", *dict.fromkeys(one.kind for one in made.fights))
        if kinds != self.kinds:
            self.kinds = kinds
            fill(self.kind, [t("raise.team_any"), *kinds[1:]], 0)
        self._sift()

    def _draw_near(self, made, answer) -> None:
        near = [one for one in made.near if answer is None or one.id != answer.id][:3] if made else []
        while len(self.near_buttons) < len(near):
            button = small("", lambda i=len(self.near_buttons): self._choose(self.near_ids[i], None))
            self.near_buttons.append(button)
            self.near_row.addWidget(button)
        self.near_ids = [one.id for one in near]
        for i, button in enumerate(self.near_buttons):
            button.setVisible(i < len(near))
            if i < len(near):
                button.setText(bare(near[i].name))
        self.near.setVisible(bool(near))


# ---- 今天该刷 ----
class Todo(QWidget):
    """一样：刷哪个副本、几次。名字放不下就去掉前半截，再放不下才省略。"""

    def __init__(self, act: Callable):
        super().__init__()
        self.row = None
        self.box, self.cost = QCheckBox(), Text(face="small", ink="text2", wrap=False)
        self.box.setObjectName("todo")
        self.box.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.box.setMinimumHeight(look.BUTTON_SMALL)
        self.box.setCursor(Qt.CursorShape.PointingHandCursor)
        self.box.clicked.connect(lambda on: act(bool(on)))
        line = QHBoxLayout(self)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(8)
        line.addWidget(self.box, 1)
        line.addWidget(self.cost)

    def show_row(self, row: dict) -> None:
        self.row, cost = row, row["times"] * row["stamina"]
        self.cost.setText(t("raise.todo_cost" if cost else "raise.todo_free", n=row["times"], cost=cost))
        self.box.setToolTip(row["name"])
        put(self.box, bool(row["done"]))
        self._fit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        if self.row is None:
            return
        room, face = self.box.width() - 30, self.box.fontMetrics()
        name = next((name for name in (self.row["name"], bare(self.row["name"])) if face.horizontalAdvance(name) <= room), bare(self.row["name"]))
        self.box.setText(face.elidedText(name, Qt.TextElideMode.ElideRight, max(40, room)))
        self.box.setAccessibleName(f"{self.row['name']}，{self.cost.text()}")


class TodoPanel(Block):
    """今天该刷：小小一块，拿出去放在游戏旁边，刷完一样勾一样。凌晨 4 点自己换成新的一天。"""

    def __init__(self):
        super().__init__(gap=4)
        self.day, self.left = Text(face="panel", wrap=False), Text(face="small", ink="text2", wrap=False)
        top = QHBoxLayout()
        top.addWidget(self.day)
        top.addStretch(1)
        top.addWidget(self.left)
        self.box.addLayout(top)
        self.rows, self.list = [], QVBoxLayout()
        self.list.setSpacing(2)
        self.box.addLayout(self.list)
        self.foot, self.go = Text(face="note", ink="text2"), small(t("raise.todo_go"), lambda: self.pressed.emit(Press("", "see_block", "plan")), "tonal")
        self.box.addWidget(self.foot)
        self.box.addWidget(self.go, 0, Qt.AlignmentFlag.AlignLeft)
        self.box.addStretch(1)
        self.paint_style()
        self.sync()

    def sizeHint(self) -> QSize:
        """拿出去的时候就这么大，放在游戏旁边不挡什么。"""
        return QSize(320, max(150, self.minimumSizeHint().height()))

    def sees(self) -> tuple:
        return (desk().day,)

    def draw(self) -> None:
        rows, day = desk().rows(), date.fromisoformat(desk().day)
        left = [row for row in rows or () if not row["done"]]
        self.day.setText(t("raise.todo_day", month=day.month, day=day.day))
        self.left.setText(t("raise.todo_left", n=len(left)) if left else t("raise.todo_done") if rows else "")
        self.left.dress(ink="good" if rows and not left else "text2")
        while len(self.rows) < len(rows or ()):
            self.rows.append(Todo(lambda on, i=len(self.rows): desk().tick(i, on)))
            self.list.addWidget(self.rows[-1])
        for i, widget in enumerate(self.rows):
            widget.setVisible(i < len(rows or ()))
            if i < len(rows or ()):
                widget.show_row(rows[i])
        busy = rows is None and desk().busy and bool(desk().mine.wishes)
        self.foot.setText(desk().trouble or t("raise.working" if busy else "raise.todo_empty" if rows is None else "raise.todo_foot" if left else
                                              "raise.todo_all" if rows else "raise.todo_none"))
        self.go.setVisible(rows is None and not busy)
        self.updateGeometry()
