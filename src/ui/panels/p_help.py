"""帮助页的五块：新手引导、遇到问题、还能做什么、按键小抄、截图和认字检查的入口。

引导和「要你帮忙」的字都用现成的那一份，两边说的永远一样。打包给作者：打出来是一张图片，记录接在图后面；默认不带截图，填过的口令、电脑用户名、UID 先抹掉，打好了放进「下载」，不自己发出去。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from threading import Thread
import time

from PySide6.QtCore import QBuffer, QIODevice, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QPainter
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QSizePolicy, QToolButton, QVBoxLayout, QWidget
from ok.ui.qt.kit.feedback import Pill
from ok.ui.qt.kit.icons import icon
from ok.ui.qt.kit.layout import FlowLayout
from ok.ui.qt.kit.theme import FONT_FAMILY
from ok.ui.qt.shell import diagnostics
from ok.util.explorer import reveal_in_explorer
from ok.util.file import get_downloads_folder
from ok.util.log_export import build_log_archive

from src.kibo import chest_book, stats_cloud
from src.kibo.records import BEIJING
from src.kibo.run_recorder import ROOT as RUNS
from src.ui import hotkeys, look
from src.ui.floating import LAYOUT, main_window
from src.ui.panels import Text
from src.ui.panels.bench import LABELS
from src.ui.panels.p_home import Count
from src.ui.panels.p_set import PHONES, G, Setting, find, options, small, tell
from src.ui.texts import TEXTS, t
from src.ui.ui_state import Button as Press, to_set


@dataclass(frozen=True)
class Trouble:
    """一个毛病。words 是它那几步写在 texts 的哪里：words.1、words.2 往后数；有 .1_at 的，前面写的是它，不是数字。"""
    id: str
    group: str                         # trouble.g_<编号>
    name: str
    words: str
    go: Press | None = None            # 能带他去的，一个按钮


def _trouble(id: str, group: str, *go) -> Trouble:
    return Trouble(id, group, f"trouble.{id}", f"trouble.{id}", Press(*go) if go else None)


# 「认不出你在哪」这几个和「要你帮忙」说的是同一份话，一个字不另写
TROUBLES = (
    _trouble("back", "start", "trouble.back.go", "see_desk"),
    _trouble("pass", "start", "trouble.back.go", "see_desk"),
    _trouble("login", "start", "trouble.back.go", "see_desk"),
    _trouble("still", "start", "start.see_game", "see_guide", "game"),
    _trouble("paused", "run", "trouble.paused.go", "open_page", "home"),
    _trouble("turn", "run", "trouble.turn.go", "see_block", "calib"),
    _trouble("stop", "run", "trouble.stop.go", "pick_hotkey"),
    Trouble("lost", "run", "help.common_lost", "case.lost"),
    Trouble("stuck", "run", "help.common_stuck", "case.stuck"),
    Trouble("hungry", "run", "help.common_hungry", "case.hungry"),
    Trouble("pad", "run", "help.common_pad", "help.pad"),
    _trouble("none", "after"),
    _trouble("where", "after", "trouble.where.go", "open_page", "found"),
    _trouble("lines", "soft", "trouble.lines.go", "open_page", "map"),
    _trouble("tray", "soft"),
    _trouble("read", "soft", "trouble.read.go", "see_block", "look"),
    Trouble("over", "soft", "help.common_over", "help.over"),
    Trouble("share", "soft", "help.common_share", "help.share"))
GROUP, AUTHOR = "", ""                 # QQ 群号、作者在群里叫什么。主人还没点头，空着就写「打开说明书」
BIG_BUTTON = "下面的大按钮", "首页的大按钮"               # 那三步是给首页写的，大按钮就在下面。这一页没有，要说清在哪
logger = logging.getLogger(__name__)


def on_my_desktop() -> bool:
    """用自己的桌面跑的人，去的地方不一样。"""
    from ok import og
    manager = getattr(og, "device_manager", None)
    return manager is not None and manager.uses_child_session() is not True


def stop_key() -> str:
    return hotkeys.key(hotkeys.STOP)


def pause_key() -> str:
    return hotkeys.key(hotkeys.PAUSE)


# ---- 新手引导 ----
class Mark(QWidget):
    """准备的一步，做没做。"""

    def __init__(self, number: int, text: str):
        super().__init__()
        self.done = None
        self.number, self.tick, self.left = Text(str(number), "step", "accent_text", wrap=False), QLabel(), Text(t("help.undone"), "note", "text3", wrap=False)
        self.number.setFixedWidth(18)
        self.tick.setFixedSize(18, 18)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 2, 0, 2)
        row.setSpacing(8)
        row.addWidget(self.number)
        row.addWidget(Text(text), 1)
        row.addWidget(self.left)
        row.addWidget(self.tick)

    def show_done(self, done: bool) -> None:
        self.done = done
        self.left.setVisible(not done)
        self.tick.setVisible(done)
        self.tick.setPixmap(icon("check", look.color("good"), 2.4).pixmap(QSize(16, 16), self.devicePixelRatioF()))


class GuidePanel(Setting):
    """三步准备、跑的时候、跑完以后，随时能再看一遍。只是看，不动选好的、打过的勾。"""
    STEPS = (("where", "state.need.where"), ("game", "help.step_game"), ("risk", "first.risk_title"))
    PAGES = {
        "where": ("first.where_title", ("first.where_desk", "first.where_desk_note", "first.where_back", "first.where_back_note")),
        "game": ("first.game_title", ("first.game_one", "first.game_where", "0", "first.game_ride_note", "1", "2", "first.game_more",        # 数字是单子上的第几样（ui_state.to_set）
                                      "first.game_two", "first.game_two_note", "first.game_points")),
        "risk": ("first.risk_title", ("first.risk_text", "first.risk_full")),
        "run": ("help.guide_run", ()),                 # 用自己的桌面和在后台跑，说的不一样，见 _keys
        "done": ("help.guide_done", ("trouble.where.1", "trouble.where.2", "trouble.where.3", "trouble.none.2"))}
    PLAIN = ("first.where_back", "first.where_desk", "first.game_one", "0", "1", "2", "first.game_two", "first.risk_text")       # 每一段的头一句，写深一点

    def __init__(self):
        super().__init__()
        self.at = -1                                   # 正在看第几页，-1 是没在看
        self.front, self.reader = QWidget(), QWidget()
        front, reader = QVBoxLayout(self.front), QVBoxLayout(self.reader)
        for column in (front, reader):
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(look.ROW_GAP)
        self.marks = [Mark(i, t(text)) for i, (_step, text) in enumerate(self.STEPS, 1)]
        for mark in self.marks:
            front.addWidget(mark)
        self.again, self.list = small(t("help.guide_again"), lambda: self._turn(0), "tonal"), small(t("help.guide_list"), lambda: self.pressed.emit(Press("", "guide_on")))
        doors = QWidget()
        flow = FlowLayout(doors, spacing=8)
        for button in (self.again, self.list):
            flow.addWidget(button)
        front.addWidget(doors)
        self.title, self.lines = Text(face="line"), [Text(face="small") for _ in range(max(len(keys) for _title, keys in self.PAGES.values()))]
        self.back, self.next = small(t("first.back"), lambda: self._turn(self.at - 1)), small("", lambda: self._turn(self.at + 1), "primary")
        for widget in (self.title, *self.lines):
            reader.addWidget(widget)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.back)
        row.addWidget(self.next)
        row.addStretch(1)
        reader.addLayout(row)
        self.box.addWidget(self.front)
        self.box.addWidget(self.reader)
        self.box.addStretch(1)
        self._turn(-1)
        self.paint_style()

    def open_at(self, page: str) -> None:
        """翻到哪一页，page 是 PAGES 里的编号。"""
        self._turn(list(self.PAGES).index(page))

    def _keys(self, page: str) -> tuple:
        if page != "run":
            return self.PAGES[page][1]
        if on_my_desktop():
            return "start.then_desk_1", "start.then_desk_2", "start.then_rates", *(("start.then_desk_stop",) if stop_key() else ()), "start.then_desk_done"
        return "start.then_back_1", "start.then_rates", "start.then_back_stop" if stop_key() else "start.then_back_nokey", "start.then_back_done"

    def _turn(self, at: int) -> None:
        """翻到第几页。第一页往回、最后一页往后，都是收起来。"""
        self.at = at if 0 <= at < len(self.PAGES) else -1
        self.front.setVisible(self.at < 0)
        self.reader.setVisible(self.at >= 0)
        if self.at < 0:
            return
        page = list(self.PAGES)[self.at]
        keys, sheet = self._keys(page), to_set(getattr(self._facts(), "server", ""), getattr(self._facts(), "wrote", ()))
        self.title.setText(t(self.PAGES[page][0]))
        for line, key in zip(self.lines, (*keys, *[""] * len(self.lines))):
            also = t("start.then_pause", key=pause_key()) if key.startswith(("start.then_desk_stop", "start.then_back_stop", "start.then_back_nokey")) and pause_key() else ""
            line.say(sheet[int(key)] if key.isdigit() else t(key, key=stop_key()) + also if key else "")
            line.dress(ink="text" if key in self.PLAIN or page in ("run", "done") else "text2")
        self.next.setText(t("help.read" if self.at == len(self.PAGES) - 1 else "help.next"))

    def _facts(self):
        return self.fed.facts or getattr(getattr(main_window(self), "_kibo_state", None), "facts", None)

    def sync(self) -> None:
        facts = self._facts()
        done = {"where": getattr(facts, "where", None) is not None, "game": "game" in getattr(facts, "setup", ()), "risk": getattr(facts, "risk", False)}
        for mark, (step, _text) in zip(self.marks, self.STEPS):
            if mark.done != done[step]:
                mark.show_done(done[step])


# ---- 遇到问题 ----
SEND_MOST = 30_000_000                 # QQ 发原图大约能发这么大。估的，没核实过
HUNTS, CLIPS = 3, 12                    # 反复打奇波的记录带最近几趟；「像特殊奇波」的那几小块画面带最近几张


@dataclass(frozen=True)
class Packed:
    """打好的那张图放在哪；太大装不下、少带了什么的那句话，都带上了就是空的。"""
    path: Path
    less: str = ""


def cover(now: datetime) -> bytes:
    """外面看得到的那张图，一张真的 PNG：QQ 不加好友只发得了图，打不开的图它不收。只写这是什么、几点打的、怎么发，用户的事一个字不放。"""
    image = QImage(1080, 720, QImage.Format.Format_RGB32)
    image.fill(QColor(look.color("window", False)))
    painter, top = QPainter(image), 100
    painter.fillRect(0, 0, 1080, 16, QColor(look.color("accent", False)))
    for key, size, weight, ink, gap in (("title", 64, 700, "text", 16), ("time", 30, 400, "text2", 64), ("send", 46, 700, "text", 12),
                                        ("whole", 46, 700, "bad", 64), ("why", 28, 400, "text2", 0)):
        font = QFont([name.strip(' "') for name in FONT_FAMILY.split(",")])
        font.setPixelSize(size)
        font.setWeight(QFont.Weight(weight))
        painter.setFont(font)
        painter.setPen(QColor(look.color(ink, False)))
        drawn = painter.drawText(QRect(80, top, 920, 720 - top), int(Qt.TextFlag.TextWordWrap), t(f"help.cover_{key}", time=f"{now:%Y-%m-%d %H:%M}"))
        top = drawn.bottom() + gap
    painter.end()
    out = QBuffer()
    out.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(out, "PNG"):
        raise OSError("图没存成")
    return bytes(out.data())


def pack(with_shots: bool) -> Packed:
    """最近一天的记录接在一张图后面，放进「下载」，打开那个文件夹。要放在后台线程里做。作者用 tools/open_pack.py 解开。

    另放一份界面摆法，作者看得到对方的界面长什么样；反复打奇波的，最近几趟的记录和「像特殊奇波」的那几小块画面也带上：说找到了、过去一看没有的，不看这个查不出认错了什么（12-30 玩家）。装不下时先少带截图，再不行记录只留最近的，是 build_log_archive 的规矩。"""
    from ok import og
    logs, shots = diagnostics._export_sources()
    now = datetime.now(BEIJING)
    target, front = Path(get_downloads_folder()) / f"ok-kibo-log-{now:%Y%m%d-%H%M%S}.png", cover(now)
    version = (getattr(og, "config", None) or {}).get("version") or ""
    with TemporaryDirectory(prefix="ok-kibo-pack-") as folder:
        copied = [(_clean(source, Path(folder) / str(i)), name) for i, (source, name) in enumerate(logs)]
        looks = Path(folder) / "looks"
        looks.mkdir()
        if Path(LAYOUT).is_file():
            shutil.copyfile(LAYOUT, looks / Path(LAYOUT).name)
        packed = build_log_archive(Path(folder) / "all", [(looks, "界面"), *copied, (_hunts(Path(folder) / "hunts"), "群落循环")], shots if with_shots else [], max_bytes=SEND_MOST - len(front),
                                   info_lines=[f"app: ok-kibo {version}"])
        half = target.with_suffix(".part")
        try:
            with half.open("wb") as out, packed.path.open("rb") as rest:
                out.write(front)
                shutil.copyfileobj(rest, out)
            os.replace(half, target)
        finally:
            half.unlink(missing_ok=True)
    reveal_in_explorer(target)
    pictures = sum(name.startswith(tuple(f"{root}/" for _folder, root in shots)) for name in packed.skipped_too_large)
    less = t("help.less_logs") if packed.truncated or len(packed.skipped_too_large) > pictures else ""
    return Packed(target, less + (t("help.less_shots", n=pictures) if pictures else ""))


# 盘符后面的 Users\某某：斜杠朝哪边、写一个还是两个都算
USERS = re.compile(rb"""[a-z]:[\\/]+users[\\/]+[^\\/:*?"'<>|\r\n]+(?=[\\/])""", re.IGNORECASE)
# UID 后面的号码，和 account.UID 一样容得下认错的字，前面粘着「36ms」的也算，guid、uuid 不是。字母常常认丢，所以认出来的字（后面跟着 _0.99）里八位以上的数字也算
NUMBER = re.compile(rb"(?<![gu])(u[i1l|][do0][^0-9a-z\r\n]{0,8}(?:[01]\.\d+, )?)\d{6,}|\d{8,}(?=_[01]\.\d)", re.IGNORECASE)


def _clean(source: Path, to: Path) -> Path:
    """最近一天的日志抄一份，抹掉填过的口令、电脑用户名、UID。"""
    to.mkdir()
    _scrub([(path, to / path.relative_to(source)) for path in Path(source).rglob("*")])
    return to


def _hunts(to: Path) -> Path:
    """反复打奇波最近几趟的记录，和「像特殊奇波」的那几小块画面。小块画面存的时候已经涂掉了左下角的 UID（battle.play.Diary._cut），整张的不带。"""
    to.mkdir()
    late = lambda pattern, most: sorted(RUNS.glob(pattern), key=lambda path: path.stat().st_mtime, reverse=True)[:most]
    try:
        _scrub([(path, to / path.parent.name / path.name) for path in late("*/hunt.jsonl", HUNTS)])
        for path in late("*/frames/hunt_像特殊奇波_*.png", CLIPS):
            copy = to / path.parents[1].name / path.name
            copy.parent.mkdir(exist_ok=True)
            shutil.copy2(path, copy)                  # 时间留着：打包只要最近一天的
    except OSError as error:                          # 正跑着的那一趟把旧画面清掉了：少几张没关系，日志照样打得成
        logger.warning("打奇波的记录没抄全：%s", error)
    return to


def _scrub(pairs) -> None:
    """(原来的, 抄到哪) 一份一份抄，抹掉个人的东西，一天以前的不抄：往手机发失败的时候，框架会把带口令的网址原样写进日志；路径里有用户名；认字记下来的里面有 UID。"""
    home = re.compile(rb"[\\/]+".join(re.escape(part.strip("\\/").encode("utf-8")) for part in Path.home().parts), re.IGNORECASE)   # 不在 Users 底下的、后面没有斜杠的
    config = options(G.NOTIFICATION_OPTION_NAME) or {}
    hidden = [str(config.get(key)).encode("utf-8") for _name, _switch, fields in PHONES for key, _label, secret in fields
              if secret and len(str(config.get(key) or "")) >= 4]
    for path, copy in pairs:
        try:
            if not path.is_file() or time.time() - path.stat().st_mtime > 24 * 3600:
                continue
            copy.parent.mkdir(parents=True, exist_ok=True)
            with path.open("rb") as old, copy.open("wb") as new:
                for line in old:
                    for word in hidden:
                        line = line.replace(word, "（口令）".encode("utf-8"))
                    line = home.sub(b"%USERPROFILE%", USERS.sub(b"%USERPROFILE%", line))
                    new.write(NUMBER.sub(r"\1（UID）".encode("utf-8"), line))
            shutil.copystat(path, copy)                # 打包按新旧挑，时间要留着
        except OSError as error:                       # 正被别的程序占着的，少一个没关系
            logger.warning("%s 没抄上：%s", path.name, error)


SAID = "stopped", "done", "found_stop", "unopened"       # 这几种的标题里没有地名、没有任务的原话，抄得


def report(facts, view, version: str) -> str:
    """和那个文件一起发给作者的一句话：哪一版、在哪里跑、首页写着什么。只抄标题，任务的原话一句不放：里面可能有电脑的用户名、去过的地方，打好的包里本来就有。"""
    where = getattr(facts, "where", None)
    fill = dict(ver=version, where=t(f"start.where_{where}" if where in ("back", "desk") else "help.send_nowhere"), time=f"{datetime.now(BEIJING):%H:%M}")
    said = ""
    if view is not None and view.id == "help":
        said = f"{t('state.help.title')}：{t(f'case.{view.case}.short')}"
    elif view is not None and view.id in SAID and getattr(facts, "flown", "") != "hunt":
        said = view.title
    return t("help.send_words", said=said, **fill) if said else t("help.send_plain", **fill)


def version() -> str:
    from ok import og
    return str((getattr(og, "config", None) or {}).get("version") or "")


class Steps(QWidget):
    """几步怎么做，一步一行。前面是圈着的数字，或者写着「2055」这样是哪一种。"""

    def __init__(self, count: int, names: tuple = ()):
        super().__init__()
        grid, self.lines = QGridLayout(self), []
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(7)
        grid.setColumnStretch(1, 1)
        for i in range(count):
            head = Count(str(i + 1)) if not names else Text(names[i], "small", "accent_text")
            if names:
                head.setFixedWidth(74)                 # 「516、264、1796、2308」折成两行
            line = Text(face="small")
            line.setMinimumHeight(0 if names else head.height())
            line.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft if names else Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
            grid.addWidget(head, i, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(line, i, 1)
            self.lines.append(line)

    @staticmethod
    def css() -> str:
        return f"""QLabel#count {{color:{look.color('text')}; border:1px solid {look.color('text3')}; border-radius:11px;
                                  font-size:{look.FONTS['note'][0]}px; font-weight:600;}}"""


class SendCard(QFrame):
    """打包以后：还没发出去，三步怎么发给作者。"""

    def __init__(self, ask):
        super().__init__()
        self.setObjectName("card")
        self.path, self.steps, self.words, self.less = None, Steps(3), Text(face="small"), Text(face="small", ink="warn")
        paper = QFrame()                               # 边距给外面这一层：写在字自己身上，折行的时候算不进去，会顶着边
        paper.setObjectName("paper")
        inner = QVBoxLayout(paper)
        inner.setContentsMargins(10, 7, 10, 7)
        inner.addWidget(self.words)
        self.words.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        known = bool(GROUP and AUTHOR)
        for line, text in zip(self.steps.lines, (t("help.send_1", group=GROUP, name=AUTHOR) if known else t("help.send_nogroup"), t("help.send_2"), t("help.send_3"))):
            line.setText(text)
        self.find = small(t("help.send_group"), lambda: self._copy(GROUP)) if known else small(t("help.send_readme"), lambda: ask(Press("", "see_readme")))
        self.copy, self.open = small(t("help.send_copy"), lambda: self._copy(self.words.text()), "primary"), small(t("help.send_open"), lambda: reveal_in_explorer(self.path))
        self.ok = small(t("alert.ok"), self.hide)
        buttons = QWidget()
        flow = FlowLayout(buttons, spacing=8)
        for button in (self.find, self.copy, self.open, self.ok):
            flow.addWidget(button)
        column = QVBoxLayout(self)
        column.setContentsMargins(12, 10, 12, 10)
        column.setSpacing(8)
        for widget in (Text(t("help.send_title"), "panel"), self.less, self.steps, paper, buttons, Text(t("help.send_day"), "note", "text2")):
            column.addWidget(widget)
        self.hide()

    def _copy(self, text: str) -> None:
        QGuiApplication.clipboard().setText(text)
        tell(self, t("toast.clipboard"))

    def show_sent(self, packed: Packed, words: str) -> None:
        self.path = packed.path
        self.less.setText(packed.less)
        self.less.setVisible(bool(packed.less))
        self.words.setText(words)
        self.show()


class Fold(QToolButton):
    """一个毛病：点一下露出那几步，再点收起来。"""

    def __init__(self, text: str):
        super().__init__()
        self.setText(text)
        self.setObjectName("fold")
        self.setCheckable(True)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(look.BUTTON_SMALL)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(text)

    def turn(self, on: bool) -> None:
        self.setChecked(on)
        self.setIcon(icon("chevron-down" if on else "chevron-right", "text_tertiary", 2))


class TroublePanel(Setting):
    """照毛病找办法，一次只开一个。都不是，再打包发给作者。毛病那一片自己滚，打包一直在最下面。"""
    finished = Signal(object, str)                     # 后台线程里打完了：(Packed, 出了什么错)。成了的后面是空的

    def __init__(self):
        super().__init__(gap=6)
        self.busy, self.sending = False, ""
        inside = self.roll()
        self.area = self.box.itemAt(0).widget()
        self.sent_card = SendCard(self.pressed.emit)
        inside.addWidget(self.sent_card)
        inside.addWidget(Text(t("trouble.pick"), "small", "text2"))
        self.heads, self.steps, self.doors, group = {}, {}, {}, ""
        for one in TROUBLES:
            if one.group != group:
                group = one.group
                inside.addWidget(Text(t(f"trouble.g_{group}"), "note", "text3"))
            head, card = Fold(t(one.name)), QFrame()
            card.setObjectName("card")
            head.clicked.connect(lambda on, id=one.id: self._open(id if on else ""))
            keys = [key for n in range(1, 10) if (key := f"{one.words}.{n}") in TEXTS]
            steps = Steps(len(keys), tuple(t(f"{key}_at") for key in keys) if f"{keys[0]}_at" in TEXTS else ())
            self.heads[one.id], self.steps[one.id] = head, list(zip(keys, steps.lines))
            lines = QVBoxLayout(card)
            lines.setContentsMargins(12, 9, 12, 10)
            lines.setSpacing(8)
            if f"{one.words}.line" in TEXTS:
                lines.addWidget(Text(t(f"{one.words}.line"), "small"))
            lines.addWidget(steps)
            if one.go is not None:
                door = self.doors[one.id] = small(t(one.go.text), lambda go=one.go: self.pressed.emit(Press("", go.do, go.arg)), "primary")
                lines.addWidget(door, 0, Qt.AlignmentFlag.AlignLeft)
            inside.addWidget(head)
            inside.addWidget(card)
            head.card = card
        inside.addStretch(1)
        self.rule = QFrame()
        self.rule.setObjectName("rule")
        self.rule.setFixedHeight(1)
        self.box.addWidget(self.rule)
        self.note = Text(face="small", ink="text2")
        self.pack = small(t("help.pack_do"), lambda: self._ask(True), "tonal", icon="download")
        self.folder = small(t("help_adv.folder"), lambda: diagnostics.open_install_folder(), icon="folder")
        self.without = small(t("help.pack_no"), lambda: self._go(False), "primary")
        self.with_shots, self.never = small(t("help.pack_yes"), lambda: self._go(True)), small(t("help.pack_back"), lambda: self._ask(False))
        first, second = QHBoxLayout(), QHBoxLayout()
        for row, buttons in ((first, (self.pack, self.folder)), (second, (self.without, self.with_shots, self.never))):
            row.setSpacing(8)
            for button in buttons:
                row.addWidget(button)
            row.addStretch(1)
        self.ask_title = Text(t("help.pack_ask"), "step")
        self.box.addWidget(self.ask_title)
        self.box.addWidget(self.note)
        self.box.addLayout(first)
        self.box.addLayout(second)
        self.finished.connect(self._finished)
        self._told = t("help.trouble_note")
        self._ask(False)
        self._open("")
        self.paint_style()

    def css(self) -> str:
        return super().css() + Steps.css() + f"""
            QFrame#rule {{background:{look.color('border')};}}
            QFrame#paper {{background:{look.color('surface')}; border:1px solid {look.color('line')}; border-radius:{look.RADIUS['tag']}px;}}
            QToolButton#fold:checked {{font-weight:600;}}
            QToolButton#fold {{background:transparent; border:1px solid transparent; border-radius:6px; text-align:left; padding:0 4px;
                               color:{look.color('text')}; font-size:{look.FONTS['body'][0]}px;}}
            QToolButton#fold:hover {{background:{look.color('control_hover')};}}
            QToolButton#fold:focus {{border-color:{look.color('accent')};}}"""

    # ---- 打包 ----
    def _ask(self, on: bool) -> None:
        self.ask_title.setVisible(on)
        for button in (self.without, self.with_shots, self.never):
            button.setVisible(on)
        self.pack.setVisible(not on)
        self.folder.setVisible(not on and self.advanced())
        self.note.say(t("help.pack_ask_note") if on else self._told)
        self.note.dress(ink="text2")
        if on:
            self.without.setFocus()                    # 默认不带：按回车打的是不带截图的那种

    def _go(self, with_shots: bool) -> None:
        self.busy, self._told, self.sending = True, t("toast.packing"), report(self.fed.facts, self.fed.view, version())          # 首页写着什么，照点的这一刻
        self.sent_card.hide()                          # 上一回的那张。这一回没打成，也不能留着它
        self._ask(False)
        self.pack.setEnabled(False)

        def work():
            packed, wrong = None, ""
            try:
                packed = pack(with_shots)
            except Exception as error:                 # 打不成要说出来，不能一直写着「正在打包」
                logger.exception("打包没成")
                wrong = str(error) or type(error).__name__
            try:
                self.finished.emit(packed, wrong)
            except RuntimeError:                       # 打包的时候这一块没了，不用说了
                pass
        Thread(target=work, name="KiboPack", daemon=True).start()

    def _finished(self, packed, error: str) -> None:
        self.busy, self._told = False, t("help.pack_failed" if error else "help.pack_done")
        self.pack.setEnabled(True)
        self._ask(False)
        self.note.dress(ink="bad" if error else "good")
        self.note.setToolTip(error)
        if not error:
            self.sent(packed, self.sending)

    def sent(self, packed: Packed, words: str) -> None:
        """打好了，写清楚怎么发给作者。首页上打的包也来这里。"""
        self._open("")
        self.sent_card.show_sent(packed, words)
        self.area.verticalScrollBar().setValue(0)

    # ---- 照毛病找 ----
    def _open(self, case: str) -> None:
        fill = dict(go=t("state.help.go_desk" if on_my_desktop() else "state.help.go_back"), key=stop_key(), pause=pause_key())
        for name, head in self.heads.items():
            head.turn(name == case)
            head.card.setVisible(name == case)
            if name == case:
                for key, step in self.steps[name]:
                    key = f"{key}_none" if key == "trouble.stop.1" and not fill["key"] or key == "trouble.paused.1" and not fill["pause"] else key
                    step.setText(t(key, **fill).replace(*BIG_BUTTON))
        if case:
            QTimer.singleShot(0, self, lambda: self._show(case))

    def _show(self, case: str) -> None:
        """点开的那一张滚进来，连它的名字一起。等字折好行、量出多高再滚。"""
        head = self.heads[case]
        if head.isChecked():
            self.area.widget().layout().activate()
            self.area.ensureWidgetVisible(head.card, 0, 6)
            self.area.ensureWidgetVisible(head, 0, 6)

    def sync(self) -> None:
        self.folder.setVisible(self.pack.isVisibleTo(self) and self.advanced())
        self.heads["share"].setVisible(stats_cloud.opened())     # 这一版没有「大家的统计」，就不提它
        there = getattr(main_window(self), "child_session_tab", None) is not None
        for one in TROUBLES:
            if one.go is not None and one.go.do == "see_desk":
                self.doors[one.id].setVisible(there)           # 没有「后台桌面」那一页的电脑，点了没地方去


# ---- 还能做什么 ----
MORE = (("daily", "move", False), ("tools", "tap", False), ("watch", "look", False), ("goto", "move", True), ("raise", "tap", False), ("hunt", "move", True), ("box", "tap", True), ("ai", "send", True), ("stats", "look", False))      # (哪个功能, 牌子, 试得少不少)
IN_ADVANCED = "hunt", "box", "ai", "stats"


class MorePanel(Setting):
    """每个功能一行：干什么的、会不会动鼠标键盘、带他去。只翻页，什么都不开始。"""

    def __init__(self):
        super().__init__(gap=6)
        self.box.addWidget(Text(t("more.line"), "small", "text2"))
        self.notes, self.doors = {}, {}
        for id, label, trial in MORE:
            rule, row, head = QFrame(), QHBoxLayout(), QWidget()
            rule.setObjectName("rule")
            rule.setFixedHeight(1)
            names = FlowLayout(head, spacing=6)
            names.addWidget(Text(t(f"more.{id}"), "panel", wrap=False))
            names.addWidget(Pill(t(f"label.{label}"), "warning" if label == "tap" else LABELS[label]))
            if trial:
                names.addWidget(Pill(t("more.trial")))
            self.notes[id] = Text(face="small", ink="text2")
            door = self.doors[id] = small(t("more.go"), lambda id=id: self.pressed.emit(Press("", "open_page", id)), name=f"{t('more.go')}：{t(f'more.{id}')}")
            words = QVBoxLayout()
            words.setSpacing(3)
            words.addWidget(head)
            words.addWidget(self.notes[id])
            row.setSpacing(10)
            row.addLayout(words, 1)
            row.addWidget(door, 0, Qt.AlignmentFlag.AlignVCenter)
            self.box.addWidget(rule)
            self.box.addLayout(row)
        self.box.addStretch(1)
        self.paint_style()

    def css(self) -> str:
        return super().css() + f"QFrame#rule {{background:{look.color('border')};}}"

    def sync(self) -> None:
        for id, note in self.notes.items():
            note.say(t("more.daily_plain" if id == "daily" and not chest_book.READY else f"more.{id}_note") + (t("more.adv") if id in IN_ADVANCED and not self.advanced() else ""))


# ---- 按键小抄（进阶） ----
class KeysPanel(Setting):
    """跑图用到哪些键。往前走、换角色、停止照设置里的写。"""

    def __init__(self):
        super().__init__(gap=6)
        grid, self.rows = QGridLayout(), []
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(0, 1)
        for i, name in enumerate(("help_adv.key_go", "help_adv.key_up", "help_adv.key_ride", "help_adv.key_swap", "help_adv.key_pause", "tray.stop")):
            pair = Text(t(name)), Text(face="panel", wrap=False)
            grid.addWidget(pair[0], i, 0)
            grid.addWidget(pair[1], i, 1, Qt.AlignmentFlag.AlignRight)
            self.rows.append(pair)
        self.box.addLayout(grid)
        self.box.addWidget(Text(t("help_adv.key_note"), "note", "text3"))
        self.box.addStretch(1)
        self.paint_style()

    def sync(self) -> None:
        config = getattr(find(), "config", None) or {}
        swap = "、".join(key.strip().upper() for key in str(config.get("切人键") or "").split(",") if key.strip())
        words = (t("help_adv.key_go_is", key=str(config.get("前进键") or "w").upper()), t("help_adv.key_up_is"), t("help_adv.key_ride_is"),
                 swap or t("help_adv.key_none"), pause_key() or t("help_adv.key_none"), stop_key() or t("help_adv.key_none"))
        for (_name, keys), text in zip(self.rows, words):
            if keys.text() != text:
                keys.setText(text)


# ---- 更多工具的入口（进阶） ----
class CheckPanel(Setting):
    """平时用不到的几整页（registry 里 tucked 的），不放左栏，从这里领过去。"""
    TOOLS = {"tasks": ("nav_adv.tasks", "tasks_page"), "log": ("help_adv.log", "log_page"), "diagnosis": ("help_adv.check", "diagnosis_page"),
             "childapps": ("child_adv.apps_title", "")}             # 登记表里的编号 → (叫什么, 在主窗口里的名字，没有这一页的机器上按不动)

    def __init__(self):
        super().__init__()
        self.box.addWidget(Text(t("help_adv.tools_line"), "small", "text2"))
        row, self.doors = QWidget(), {}
        flow = FlowLayout(row, spacing=8)
        for page, (name, _at) in self.TOOLS.items():
            self.doors[page] = small(t(name), lambda page=page: self.pressed.emit(Press("", "see_page", page)), "tonal", name=t(name))
            flow.addWidget(self.doors[page])
        self.box.addWidget(row)
        self.box.addStretch(1)
        self.paint_style()

    def sync(self) -> None:
        for page, (_name, at) in self.TOOLS.items():
            self.doors[page].setEnabled(not at or getattr(main_window(self), at, None) is not None)
