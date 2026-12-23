"""帮助页的四块：新手引导、遇到问题、按键小抄、截图和认字检查的入口。

引导和「要你帮忙」的字都用现成的那一份，两边说的永远一样。打包给作者：默认不带截图，填过的口令先抹掉，打好了放进「下载」，不自己发出去。
"""
from __future__ import annotations

import logging
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import Thread
import time

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QSizePolicy, QToolButton, QVBoxLayout, QWidget
from ok.ui.qt.kit.icons import icon
from ok.ui.qt.kit.layout import FlowLayout
from ok.ui.qt.shell import diagnostics
from ok.util.explorer import reveal_in_explorer
from ok.util.file import get_downloads_folder
from ok.util.log_export import build_log_archive

from src.ui import look
from src.ui.floating import LAYOUT, main_window
from src.ui.panels import Text
from src.ui.panels.p_set import PHONES, G, Setting, find, options, small
from src.ui.texts import t
from src.ui.ui_state import Button as Press

COMMON = {"lost": "case.lost", "stuck": "case.stuck", "hungry": "case.hungry", "desk": "case.desk", "over": "help.over"}     # 常见的几件事：三步写在 texts 的哪里
BIG_BUTTON = "下面的大按钮", "首页的大按钮"               # 那三步是给首页写的，大按钮就在下面。这一页没有，要说清在哪
logger = logging.getLogger(__name__)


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
    """三步准备，随时能再看一遍。只是看，不动选好的、打过的勾。"""
    STEPS = (("where", "state.need.where"), ("game", "help.step_game"), ("risk", "first.risk_title"))
    PAGES = (
        ("first.where_title", ("first.where_back", "first.where_back_note", "first.where_desk", "first.where_desk_note")),
        ("first.game_title", ("first.game_one", "first.game_map", "first.game_view", "first.game_snap", "first.game_power",
                              "first.game_two", "first.game_two_note", "first.game_small")),
        ("first.risk_title", ("first.risk_text", "first.risk_full")))
    PLAIN = ("first.where_back", "first.where_desk", "first.game_one", "first.game_two", "first.risk_text")       # 每一段的头一句，写深一点

    def __init__(self):
        super().__init__()
        self.at = -1                                   # 正在看第几步，-1 是没在看
        self.front, self.reader = QWidget(), QWidget()
        front, reader = QVBoxLayout(self.front), QVBoxLayout(self.reader)
        for column in (front, reader):
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(look.ROW_GAP)
        self.marks = [Mark(i, t(text)) for i, (_step, text) in enumerate(self.STEPS, 1)]
        for mark in self.marks:
            front.addWidget(mark)
        self.again = small(t("help.guide_again"), lambda: self._turn(0), "tonal")
        front.addWidget(self.again, 0, Qt.AlignmentFlag.AlignLeft)
        self.title, self.lines = Text(face="line"), [Text(face="small") for _ in range(max(len(keys) for _title, keys in self.PAGES))]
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

    def _turn(self, at: int) -> None:
        """翻到第几步。第一步往回、最后一步往后，都是收起来。"""
        self.at = at if 0 <= at < len(self.PAGES) else -1
        self.front.setVisible(self.at < 0)
        self.reader.setVisible(self.at >= 0)
        if self.at < 0:
            return
        title, keys = self.PAGES[self.at]
        self.title.setText(t(title))
        for line, key in zip(self.lines, (*keys, *[""] * len(self.lines))):
            line.say(t(key) if key else "")
            line.dress(ink="text" if key in self.PLAIN else "text2")
        self.next.setText(t("help.read" if self.at == len(self.PAGES) - 1 else "help.next"))

    def sync(self) -> None:
        facts = self.fed.facts or getattr(getattr(main_window(self), "_kibo_state", None), "facts", None)
        done = {"where": getattr(facts, "where", None) is not None, "game": "game" in getattr(facts, "setup", ()), "risk": getattr(facts, "risk", False)}
        for mark, (step, _text) in zip(self.marks, self.STEPS):
            if mark.done != done[step]:
                mark.show_done(done[step])


# ---- 遇到问题 ----
def pack(with_shots: bool) -> Path:
    """最近一天的记录打成一个文件，放进「下载」，打开那个文件夹。要放在后台线程里做。

    另放一份界面摆法，作者看得到对方的界面长什么样。"""
    from ok import og
    logs, shots = diagnostics._export_sources()
    target = Path(get_downloads_folder()) / f"ok-kibo-log-{time.strftime('%Y%m%d-%H%M%S')}.zip"
    version = (getattr(og, "config", None) or {}).get("version") or ""
    with TemporaryDirectory(prefix="ok-kibo-pack-") as folder:
        copied = [(_clean(source, Path(folder) / str(i)), name) for i, (source, name) in enumerate(logs)]
        looks = Path(folder) / "looks"
        looks.mkdir()
        if Path(LAYOUT).is_file():
            shutil.copyfile(LAYOUT, looks / Path(LAYOUT).name)
        build_log_archive(target, [(looks, "界面"), *copied], shots if with_shots else [], info_lines=[f"app: ok-kibo {version}"])
    reveal_in_explorer(target)
    return target


def _clean(source: Path, to: Path) -> Path:
    """最近一天的日志抄一份，抹掉填过的口令：往手机发失败的时候，框架会把带口令的网址原样写进日志。"""
    config = options(G.NOTIFICATION_OPTION_NAME) or {}
    hidden = [str(config.get(key)).encode("utf-8") for _name, _switch, fields in PHONES for key, _label, secret in fields
              if secret and len(str(config.get(key) or "")) >= 4]
    to.mkdir()
    for path in Path(source).rglob("*"):
        try:
            if not path.is_file() or time.time() - path.stat().st_mtime > 24 * 3600:
                continue
            copy = to / path.relative_to(source)
            copy.parent.mkdir(parents=True, exist_ok=True)
            with path.open("rb") as old, copy.open("wb") as new:
                for line in old:
                    for word in hidden:
                        line = line.replace(word, "（口令）".encode("utf-8"))
                    new.write(line)
            shutil.copystat(path, copy)                # 压缩包按新旧挑，时间要留着
        except OSError as error:                       # 正被别的程序占着的，少一个没关系
            logger.warning("%s 没抄上：%s", path.name, error)
    return to


class Fold(QToolButton):
    """常见的一件事：点一下露出三步，再点收起来。"""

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
    """打包发给作者，和常见的几件事怎么办。"""
    finished = Signal(str)                             # 后台线程里打完了：空的是成了，不然是出了什么错

    def __init__(self):
        super().__init__(gap=6)
        self.busy = False
        self.note = Text(face="small", ink="text2")
        self.pack = small(t("help.pack_do"), lambda: self._ask(True), "primary", icon="download")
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
        self.box.addSpacing(4)
        self.box.addWidget(Text(t("help.qa"), "panel"))
        self.heads, self.steps = {}, {}
        for case in COMMON:
            head, card = Fold(t(f"help.common_{case}")), QFrame()
            card.setObjectName("card")
            head.clicked.connect(lambda on, case=case: self._open(case if on else ""))
            self.heads[case], self.steps[case] = head, [Text(face="small") for _ in "123"]
            lines = QVBoxLayout(card)
            lines.setContentsMargins(12, 8, 12, 9)
            lines.setSpacing(5)
            for step in self.steps[case]:
                lines.addWidget(step)
            self.box.addWidget(head)
            self.box.addWidget(card)
            head.card = card
        self.box.addStretch(1)
        self.finished.connect(self._finished)
        self._told = t("help.trouble_note")
        self._ask(False)
        self._open("")
        self.paint_style()

    def css(self) -> str:
        return super().css() + f"""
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
        self.busy, self._told = True, t("toast.packing")
        self._ask(False)
        self.pack.setEnabled(False)

        def work():
            try:
                pack(with_shots)
                done = ""
            except Exception as error:                 # 打不成要说出来，不能一直写着「正在打包」
                logger.exception("打包没成")
                done = str(error) or type(error).__name__
            try:
                self.finished.emit(done)
            except RuntimeError:                       # 打包的时候这一块没了，不用说了
                pass
        Thread(target=work, name="KiboPack", daemon=True).start()

    def _finished(self, error: str) -> None:
        self.busy, self._told = False, t("help.pack_failed") if error else t("help.pack_done") + t("help.pack_send")
        self.pack.setEnabled(True)
        self._ask(False)
        self.note.dress(ink="bad" if error else "good")
        self.note.setToolTip(error)

    # ---- 常见的几件事 ----
    def _open(self, case: str) -> None:
        go = t("state.help.go_desk" if self._desk() else "state.help.go_back")
        for name, head in self.heads.items():
            head.turn(name == case)
            head.card.setVisible(name == case)
            if name == case:
                for n, step in zip("123", self.steps[name]):
                    step.setText(f"{n}. " + t(f"{COMMON[name]}.{n}", go=go).replace(*BIG_BUTTON))

    @staticmethod
    def _desk() -> bool:
        """用自己的桌面跑的人，去的地方不一样。"""
        from ok import og
        manager = getattr(og, "device_manager", None)
        return manager is not None and manager.uses_child_session() is not True

    def sync(self) -> None:
        self.folder.setVisible(self.pack.isVisibleTo(self) and self.advanced())


# ---- 按键小抄（进阶） ----
class KeysPanel(Setting):
    """跑图用到哪些键。往前走、换角色、停止照设置里的写。"""

    def __init__(self):
        super().__init__(gap=6)
        grid, self.rows = QGridLayout(), []
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(0, 1)
        for i, name in enumerate(("help_adv.key_go", "help_adv.key_up", "help_adv.key_ride", "help_adv.key_swap", "tray.stop")):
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
        stop = (options("Basic Options") or {}).get("Start/Stop")
        words = (t("help_adv.key_go_is", key=str(config.get("前进键") or "w").upper()), t("help_adv.key_up_is"), t("help_adv.key_ride_is"),
                 swap or t("help_adv.key_none"), stop if stop and stop != "None" else t("help_adv.key_none"))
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
