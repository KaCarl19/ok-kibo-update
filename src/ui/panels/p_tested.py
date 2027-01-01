"""首页「和测过的比一比」：平时那一行、点开的清单、开始前要他自己对的三样。清单和比法在 src/kibo/tested.py，这里只管收齐、挑话、摆出来。

算的这一半：soft、look、read 收齐现在是什么，say 照设计的那张表挑一句，都不动游戏。问不问在 actions.to_ask，摊开、记下在外壳。约定见 docs/spec/ui-shell.md。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
import time

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import QApplication, QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from src.kibo import account, game_version, tested
from src.kibo.records import BEIJING
from src.kibo.servers import MADE, of_game
from src.kibo.tested import EGGS, RUN
from src.ui import actions, look as looks
from src.ui.panels import Link, Text, p_auto
from src.ui.panels.p_set import small
from src.ui.texts import t
from src.ui.ui_state import Button as Press

OWN = "start_run", "resume_run"         # 这两种跑的是他自己选的路线。别的都是软件借好的，不问「让软件规划」
ADMIN, BLANK = "p.admin", ""            # 软件不是管理员身份的那一行，按钮是重开；没看清的，编号空着，也就不记「知道了」
FRESH_S = 10.                           # 现成的画面隔了这么久，就不当成现在的样子
OPENED = datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M:%S")          # 这次几时开的软件，和 game_settings.save 写的一个样子
SHEETS = "self", "ran"                  # 不用再请他对三样的，给他留一个「再对一遍」


def owns(press) -> bool:
    """先问的时候要不要连他自己选的路线、坐骑一起问。挂机单子里有跑图的也要。"""
    return press.do in OWN or press.arg == "own"


# ---- 现在是什么 ----
@dataclass(frozen=True)
class Looked:
    """后台问来的：这台电脑现在什么样，和上次读到的游戏设置、是哪个号的。"""
    pc: dict
    who: str
    settings: dict
    fresh: bool = False                 # 游戏设置是这次开着软件读的。更早读的，他后来改没改过不知道
    size: tuple = ()                    # 游戏画面该有多大，手上没有画面时也问得到


@dataclass(frozen=True)
class Told:
    """平时那一行怎么说，和点开以后列哪几样。"""
    line: str
    tone: str = ""                      # good 绿勾、warn 琥珀色小圆点，空的是灰色小圆点
    rows: tuple = ()                    # tested.Row，没看清的排最后
    go: str = ""                        # 后面那个链接：see 看看、sheet 再对一遍
    again: bool = False                 # 游戏里的改好以后，软件会自己再看一遍
    undo: bool = False
    sight: str = "look"                 # 软件看不看得到游戏里的设置，见 say


def look(manager, executor) -> Looked:
    """放在后台做：Windows、文件都在这里问。画面只拿现成的，不为它去截一张。"""
    from src.kibo import game_settings, map_service, pc_look
    at, who, settings = game_settings.last()
    frame = map_service.latest(FRESH_S)
    if frame is None and time.time() - (getattr(executor, "_last_frame_time", 0) or 0) <= FRESH_S:
        frame = getattr(executor, "_last_frame", None)
    window = getattr(manager, "hwnd_window", None)
    return Looked(pc_look.look(manager, frame), who, settings, at >= OPENED, (getattr(window, "width", 0), getattr(window, "height", 0)))


def keep(old: Looked | None, new: Looked) -> Looked:
    """这一眼手上没有画面的，画面多大还用上一眼的：没在跑、没在认位置的时候本来就没有新画面。换了在哪里跑的、游戏画面换过大小的不算。"""
    if old is None or "frame" in new.pc or old.pc.get("child") != new.pc.get("child") or old.size != new.size:
        return new
    return replace(new, pc={key: old.pc[key] for key in ("frame", "window", "screen") if key in old.pc} | new.pc)


def tongue(manager) -> str:
    """现在玩的是哪个外服：先看正开着的那个程序的文件，再看他选的、上回认出来的。国服、看不出来的是空的。"""
    path = str(getattr(getattr(manager, "hwnd_window", None), "exe_full_path", "") or "")
    lang = of_game(path).lang if path else None
    return lang if lang in MADE else "" if lang == "zh-CN" else game_version.server() or ""


def blind(lang: str, back: bool, get) -> bool:
    """软件看不到他的游戏设置：外服；用自己的桌面跑；或者把开跑前的核对关了。"""
    return lang in MADE or not back and not tested.DESK or get(p_auto.CHECK) is False


def proved(runs) -> bool:
    """跑完过一整张图，游戏里的设置就是对的。后来又叫不出坐骑、认不出位置的，不算了。runs 新的在前。"""
    for run in runs:
        if run.whole and not run.route and (run.ended == "done" or run.minutes):
            return True
        if run.ended == "help" and run.why in ("mount", "lost"):
            return False
    return False


def soft() -> dict:
    """软件自己的设置。没认出哪类坐骑的不写。"""
    plan = p_auto.plan()
    return tested.soft(plan.get, plan.default, tested.notes().kind(account.at().tag))


def jobs() -> tuple:
    """首页比的是要跑的这几件事。打群落要紧的那几样归反复打奇波页。"""
    return (RUN, EGGS) if p_auto.plan().get(actions.EGGS_AFTER) is True else (RUN,)


def unclear(settings: dict, doing) -> tuple:
    """上次翻设置页没看清的，一样一行。打群落才用的、怎样都行的不提。"""
    from src.kibo import game_settings as gs
    need = [(rule.tab, rule.name, str(rule.want)) for rule in gs.RULES if rule.want is not None and not rule.maybe and set(rule.jobs) & set(doing)]
    need += [(gs.KEYPAD, name, key.upper()) for name, (key, used) in gs.KEYS.items() if set(used) & set(doing)] + [(gs.KEYPAD, name, name[-1]) for name in gs.SWAPS]
    return tuple(tested.Row(BLANK, name, t("tested.blank"), want, tested.NOTE, "", t("tested.blank_fix", tab=tab), {}) for tab, name, want in need if name not in settings)


def read(facts, looked: Looked | None, runs, undo: bool) -> Told | None:
    """现在该说什么。游戏没连上的只说软件设置，别的不猜。跑图任务还没准备好的是 None。"""
    from ok import og
    plan, notes, who, seen, doing = p_auto.plan(), tested.notes(), account.at().tag, soft(), jobs()
    if not seen:
        return None
    lang = tongue(og.device_manager)
    sees, blank, whole = not blind(lang, facts.where == "back", plan.get), (), False
    if facts.link == "on" and looked is not None:
        seen |= tested.pc(looked.pc, lang)
        if sees and who and looked.who == who:                      # 软件不会再去翻的，上次读到的就不拿来说：他改好了也一直写着不一样
            from src.kibo import game_settings
            seen |= game_settings.as_tested(looked.settings, doing, {key: plan.get(key) for key in (p_auto.RIDE, p_auto.GO_KEY, p_auto.SWAP_KEYS)})
            blank, whole = unclear(looked.settings, doing), "p.shape" in seen and looked.fresh and not notes.again
    notes.tidy(seen)
    sight = "look" if sees else "self" if notes.checked(who) else "ran" if proved(runs) else "ask"
    return say(tested.compare(seen, doing), notes, sight=sight, blank=blank, whole=whole, undo=undo)


def say(rows, notes, *, sight: str, blank: tuple = (), whole: bool = False, undo: bool = False) -> Told:
    """平时那一行。sight：look 软件自己会看、self 他自己对过、ran 没对过但是跑完过一整张图、ask 软件看不到他还没对过。whole：游戏里的、电脑的都看过了。
    软件看不到的，绝不给绿勾。不改好就跑不起来的，点过「知道了」也照样亮着。"""
    more = dict(rows=(*rows, *blank), sight=sight, again=sight == "look", undo=undo)
    if rows:
        known = all(row.act != tested.STOP and notes.has("known", row) for row in rows)
        return Told(t("tested.some_known" if known else "tested.some", n=len(rows)), "" if known else "warn", go="see", **more)
    if undo:
        return Told(t("tested.put_back"), go="see" if blank else "", **more)
    if blank:
        return Told(t("tested.unclear", n=len(blank)), go="see", **more)
    if whole and sight == "look":
        return Told(t("tested.same"), "good", **more)
    return Told(t(f"tested.soft_{sight}"), go="sheet" if sight in SHEETS else "", **more)


# ---- 摆出来 ----
class Line(QWidget):
    """大按钮下面那一行。放得下就排成一行，链接紧跟着字；窄了字自己换行。"""

    def __init__(self, ask):
        super().__init__()
        self.told, self.mark, self.words = None, QLabel(), Text(face="small", ink="text2")
        self.mark.setFixedSize(16, 16)
        self.go, self.undo = Link(""), Link(t("edit.undo"))
        self.undo.clicked.connect(lambda: ask(Press("", "undo_plan")))
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(6)
        for widget in (self.mark, self.words, self.go, self.undo):
            self.row.addWidget(widget)
        self.row.insertSpacing(2, 6)
        self.row.addStretch(1)

    def show_told(self, told: Told) -> None:
        from src.ui.panels.p_home import glyph_of, spot
        self.told, ratio = told, self.devicePixelRatioF()
        self.mark.setPixmap(glyph_of("check", "good", 15, ratio) if told.tone == "good" else spot(ratio, told.tone or "text2"))
        self.words.setText(told.line)
        self.words.dress(ink=told.tone or "text2")
        self.go.setText(t("tested.soft_again" if told.go == "sheet" else "start.plan_see"))
        self.go.setVisible(bool(told.go))
        self.undo.setVisible(told.undo)
        self._fit()

    def _fit(self) -> None:
        font = self.words.font()
        font.setPixelSize(looks.FONTS["small"][0])
        rest = 16 + 6 + sum(12 + link.sizeHint().width() for link in (self.go, self.undo) if not link.isHidden())
        wraps = QFontMetrics(font).horizontalAdvance(self.words.text()) + 4 + rest > self.width()
        self.words.setWordWrap(wraps)
        self.row.setStretch(1, int(wraps))
        self.row.setStretch(self.row.count() - 1, int(not wraps))         # 折行时后面不留空白，不然字只分到一半宽

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit()


class Row(QWidget):
    """一样：叫什么、现在是什么、会怎样、怎么改，右边最多一个按钮。"""

    def __init__(self, ask, first: bool = False):
        super().__init__()
        self.press = None
        self.name, self.now, self.will, self.fix = Text(), Text(face="note", ink="text2"), Text(face="note", ink="text2"), Text(face="note")
        self.button = small(t("tested.put"), lambda: ask(self.press))
        rule = QFrame()
        rule.setObjectName("rule")
        rule.setFixedHeight(1)
        if first:                                               # 还没有上家的时候叫它露出来，会自己弹成一个窗口
            rule.hide()
        words = QVBoxLayout()
        words.setSpacing(1)
        for label in (self.name, self.now, self.will, self.fix):
            words.addWidget(label)
        side = QHBoxLayout()
        side.setSpacing(12)
        side.addLayout(words, 1)
        side.addWidget(self.button, 0, Qt.AlignmentFlag.AlignVCenter)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(6)
        column.addWidget(rule)
        column.addLayout(side)

    def write(self, name: str, now: str, will: str, fix: str = "", press: Press | None = None, stops: bool = False) -> None:
        """stops：不改好就跑不起来。"""
        self.press = press
        self.name.setText(name)
        self.now.setText(now)
        self.will.say(t("tested.must", say=will) if stops else will)
        self.will.dress(ink="warn" if stops else "text2")
        self.fix.say(fix)
        self.button.setVisible(press is not None)
        if press is not None:
            self.button.setText(press.text)
            self.button.name_it(f"{press.text}：{name}")
        self.setVisible(True)


def now_words(row) -> str:
    return t("tested.line", now=row.now, tested=row.tested)


class Rows(QFrame):
    """点开的清单。软件自己的一下能换回来，游戏里的写在哪改。几样变了只换字，正按着的按钮不会被换掉。"""

    def __init__(self, ask):
        super().__init__()
        self.setObjectName("card")
        self.asks, self.shown, self.rows = ask, (), []
        self.title = Text(face="panel")
        self.all, self.ok = small(t("tested.put_all"), self._put_all), small(t("tested.ok"), lambda: ask(Press("", "ok_tested", tuple(row for row in self.shown if row.id != BLANK))))
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(self.title, 1)
        head.addWidget(self.all)
        head.addWidget(self.ok)
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(14, 10, 14, 12)
        self.box.setSpacing(6)
        self.box.addLayout(head)
        self.what = Text(face="note", ink="text2")
        self.box.addWidget(self.what)
        self.foot, self.blind, self.sheet = QWidget(), Text(face="note", ink="text2"), Link(t("tested.soft_again"))          # 软件看不到游戏设置的人，清单里没有那几样，要说清楚：不说就像都查过、都一样
        self.sheet.clicked.connect(lambda: ask(Press("", "see_sheet")))
        foot = QHBoxLayout(self.foot)
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(12)
        foot.addWidget(self.blind, 1)
        foot.addWidget(self.sheet)
        self.box.addWidget(self.foot)

    def _put_all(self) -> None:
        self.asks(Press("", "put_tested", {key: value for row in self.shown for key, value in row.put.items()}))

    def list(self, told: Told) -> None:
        self.shown = told.rows
        while len(self.rows) < len(told.rows):
            self.rows.append(Row(self.asks))
            self.box.insertWidget(self.box.count() - 1, self.rows[-1])
        self.title.setText(told.line)
        self.what.setText(t("tested.what_must" if any(row.act == tested.STOP for row in told.rows) else "tested.what"))
        self.foot.setVisible(told.sight != "look")
        self.blind.setText(t(f"tested.blind_{told.sight}") if told.sight != "look" else "")
        self.sheet.setVisible(told.sight in SHEETS)
        self.all.setVisible(sum(bool(row.put) for row in told.rows) > 1)
        focus = QApplication.focusWidget()
        for widget, row in zip(self.rows, told.rows):
            admin = row.id == ADMIN
            press = Press(t("child.admin_go"), "restart_admin") if admin else Press(t("tested.put"), "put_tested", row.put) if row.put else None
            more = t("tested.again") if row.id.startswith("g.") and told.again else t("tested.fit_first") if row.id == "p.shape" else ""
            widget.write(row.name, now_words(row), row.say, "" if admin else row.fix + more, press, row.act == tested.STOP)
        for widget in self.rows[len(told.rows):]:
            if focus is not None and widget.isAncestorOf(focus):
                self.ok.setFocus()                              # 正点着的那一行没了，键盘别自己跳到「拿出去」上
            widget.hide()


class Asked(QFrame):
    """点开始时先问的：有人跑坏过的那几样，或者请他自己对的三样。"""

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        self.rows = [Row(None, first=not i) for i in range(3)]
        box = QVBoxLayout(self)
        box.setContentsMargins(14, 10, 14, 12)
        box.setSpacing(8)
        for row in self.rows:
            box.addWidget(row)

    def ask(self, rows: tuple, lang: str) -> None:
        for widget in self.rows:
            widget.hide()
        for widget, row in zip(self.rows, rows):
            widget.write(row.name, now_words(row), row.say)
        if not rows:
            for widget, (tab, name, want, bad) in zip(self.rows, tested.sheet(lang, game_version.text(lang))):
                widget.write(name, t("tested.sheet_to" if want.isdigit() else "tested.sheet_in", tab=tab, want=want), bad)
        for widget in self.rows:                                # 要问的字大一点，是正文；单子上的和清单里的一样小
            widget.name.dress(face="panel" if rows else "body")
            widget.now.dress(face="small" if rows else "note")
            widget.will.dress(face="body" if rows else "note", ink="text" if rows else "text2")
