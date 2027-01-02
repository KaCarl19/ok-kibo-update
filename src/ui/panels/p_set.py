"""设置页的六块：外观、快捷键、通知、我同意过的事、软件和游戏、更新和关于。约定见 docs/spec/ui-settings.md。

写的都是框架和任务原来的设置项，键名不改。前面几样（Setting、Line、Ask）自动跑图、帮助那两页也用。
"""
from __future__ import annotations

from datetime import datetime
import re
import time

from PySide6.QtCore import QEvent, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLineEdit, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget
from ok.ui.qt.common.config import Language, cfg
from ok.ui.qt.kit.feedback import Pill, show_toast
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.layout import FlowLayout
from ok.ui.qt.kit.switch import Switch
from ok.ui.qt.kit.tabs import TabStrip
from ok.util import GlobalConfig as G

from src.kibo import consent, data_pack, game_version, hotkeys as rules, launcher_version, mirror_git, servers, stats_cloud
from src.kibo.records import BEIJING
from src.ui import actions, app_icons, chain_guard, hotkeys, look
from src.ui.floating import main_window
from src.ui.panels import Body, Button, Feed, Text, named
from src.ui.texts import t
from src.ui.ui_state import Button as Press, able

TEXT_SIZE_WORKS = False        # 字大小要 main.py 在建窗口之前先设好缩放，那一步做了再改成 True。现在露出来点了没反应


# ---- 软件和任务现在的样子 ----
def find(name: str = "KiboRouteTask"):
    """任务。软件还没准备好时是 None。"""
    from ok import og
    executor = getattr(og, "executor", None)
    return executor.get_task_by_class_name(name) if executor is not None else None


def _version() -> str:
    """这一版是几。测试版的带着横杠：1.1.0-beta.1。"""
    from ok import og
    return str((getattr(og, "config", None) or {}).get("version") or "").lstrip("v")


def going(task) -> bool:
    """正在跑，或者排着队马上要跑。"""
    return task is not None and bool(task.enabled or getattr(task, "running", False) or actions.waiting(task))


def options(name: str):
    """框架的一组设置：Basic Options、Notification、App Launcher。没有这一组是 None。"""
    from ok import og
    return getattr(getattr(getattr(og, "executor", None), "global_config", None), "configs", {}).get(name)


def tell(widget: QWidget, text: str) -> None:
    """弹一句小提示，出在主窗口上。"""
    window = main_window(widget)
    shell = getattr(window, "_kibo_shell", None)
    shell.toast(text) if shell is not None else show_toast(window, text, duration=8000)


# ---- 一块的底子 ----
def small(text: str, act, variant: str = "secondary", **more) -> Button:
    button = Button(text, variant=variant, size="small", **more)
    button.clicked.connect(lambda: act())
    return button


def flip(act) -> Switch:
    """开关。act(开没开)。只有人点了才叫，照着设置摆样子的时候不叫。"""
    switch = Switch()
    switch.clicked.connect(act)
    return switch


def choose(names, act) -> ComboBox:
    """下拉框。act(第几个)，只有人选了才叫。"""
    combo = ComboBox(names)
    combo.activated.connect(act)
    return combo


def put(control, value) -> None:
    """照着设置摆样子，不当成是人改的。没变就不动，每一拍都重画会占着界面。"""
    read, write = {ComboBox: ("currentIndex", "setCurrentIndex"), TabStrip: ("current_key", "set_current")}.get(type(control), ("isChecked", "setChecked"))
    if getattr(control, read)() != value:
        with QSignalBlocker(control):
            getattr(control, write)(value)
        control.update()


class Setting(Body):
    """设置这几块的底子。它们看的是框架和任务的设置，Feed 里没有，所以外壳喂一次就照着对一遍，别处改了这里也跟着变。"""

    def __init__(self, gap: int = look.ROW_GAP):
        super().__init__()
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(*look.PANEL_PAD)
        self.box.setSpacing(gap)
        self.fed = Feed()

    def feed(self, feed: Feed) -> None:
        self.fed = feed
        self.sync()

    def sync(self) -> None:
        raise NotImplementedError

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.sync()                                    # 刚露出来就是对的，不等下一拍

    def mode(self):
        return getattr(main_window(self), "_kibo_mode", None)

    def advanced(self) -> bool:
        mode = self.mode()
        return self.fed.advanced if mode is None else mode.advanced

    def css(self) -> str:
        return f"""
            QLabel[ink="warn"] {{color:{look.color('warn')};}}
            QLabel[ink]:disabled {{color:{look.color('disabled')};}}
            QFrame#card {{background:{look.color('soft')}; border:1px solid {look.color('line')}; border-radius:{look.RADIUS['card']}px;}}
            QScrollArea, QWidget#inside {{background:transparent; border:0;}}
            QSlider::groove:horizontal {{height:4px; border-radius:2px; background:{look.color('line')};}}
            QSlider::sub-page:horizontal {{height:4px; border-radius:2px; background:{look.color('accent')};}}
            QSlider::handle:horizontal {{width:16px; height:16px; margin:-6px 0; border-radius:8px; background:{look.color('accent')};}}
            QSlider::handle:horizontal:focus {{border:{look.FOCUS_WIDTH}px solid {look.color('text')};}}
            QSlider::handle:horizontal:disabled, QSlider::sub-page:horizontal:disabled {{background:{look.color('disabled')};}}"""

    def roll(self) -> QVBoxLayout:
        """能伸缩的几块，里面自己滚。返回往里放东西的那一列。"""
        area, inside = QScrollArea(), QWidget()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        inside.setObjectName("inside")
        column = QVBoxLayout(inside)
        column.setContentsMargins(0, 0, 4, 0)
        column.setSpacing(self.box.spacing())
        area.setWidget(inside)
        self.box.addWidget(area, 1)
        return column


class Line(QWidget):
    """一行设置：左边叫什么，右边是控件，下面一句小字。"""

    def __init__(self, name: str, control: QWidget, note: str = "", tag: str = "", under: bool = False, fill: bool = False):
        """tag 是名字后面的小牌子。under：控件太宽，放到名字下面。fill：里面的字有长有短，占大半行。"""
        super().__init__()
        self.control, grid = control, QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(8)
        self.name = Text(name, wrap=not tag)
        head.addWidget(self.name, 0 if tag else 1)
        if tag:
            head.addWidget(Pill(tag, "warning"))
            head.addStretch(1)
        self.when = Text(face="note", ink="text3", wrap=False)         # 跑着的时候写什么时候生效。放在同一行，不让整块长高
        self.when.hide()
        head.addWidget(self.when)
        grid.addLayout(head, 0, 0)
        grid.setColumnStretch(0, 1)
        if under:
            grid.addWidget(control, 1, 0, 1, 2, Qt.AlignmentFlag.AlignLeft)
        elif fill:
            control.setMinimumWidth(150)
            control.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            grid.addWidget(control, 0, 1)
            grid.setColumnStretch(1, 2)
        else:
            grid.addWidget(control, 0, 1, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        self.note = Text(face="small", ink="text2")
        grid.addWidget(self.note, 2, 0, 1, 2)
        control.setAccessibleName(name)
        self.tell(note)

    def tell(self, note: str = "", ink: str = "text2", works: bool = True) -> None:
        """下面那句小字。works=False 是现在不起作用，note 里要写为什么，不能只变灰。"""
        self.note.say(note)
        self.note.dress(ink=ink)
        self.control.setEnabled(works)
        self.control.setAccessibleDescription(note)


class Ask(QFrame):
    """在这一块里面问一句，不弹窗，拿到哪问到哪。焦点先在「算了」上，按回车不会误点。"""

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        box = QVBoxLayout(self)
        box.setContentsMargins(*look.CARD_PAD)
        box.setSpacing(look.ROW_GAP)
        self.text = Text()
        self.no, self.other, self.yes = small("", self.drop), small("", lambda: self._agree(False)), small("", self._agree, "primary")
        self.then = self.instead = self.otherwise = self.back = None
        self.settled = actions.Settled()                       # 一句接一句问的，两个「好」在同一个地方：双击会把没看过的下一句也点过去
        holder = QWidget()
        row = FlowLayout(holder, spacing=8)                    # 小窗里三个放不下一行，换行，不切字
        for button in (self.no, self.other, self.yes):
            row.addWidget(button)
        box.addWidget(self.text)
        box.addWidget(holder)
        self.hide()

    def ask(self, text: str, yes: str, no: str, then, otherwise=None, back: QWidget | None = None, other: str = "", instead=None) -> None:
        """点了 yes 做 then，点了 no 做 otherwise，中间还有一个 other 的做 instead。做的是问的时候定好的那件事，不在点的时候再看一遍选着什么。
        back：问完了键盘焦点回到哪。不管的话会跳到标题旁边的「拿出去」上，再按一下回车，整块就跑出去了。"""
        self.back = back
        self.text.setText(text)
        self.yes.setText(yes)
        self.no.setText(no)
        self.other.setText(other)
        self.other.setVisible(bool(other))
        self.then, self.otherwise, self.instead = then, otherwise, instead
        self.settled.show(object())
        self.show()
        self.no.setFocus()

    def _agree(self, all_of_it: bool = True) -> None:
        if not self.settled:
            return
        then, self.then, self.instead, self.otherwise = self.then if all_of_it else self.instead, None, None, None
        self._shut()
        if then is not None:
            then()

    def drop(self) -> None:
        otherwise, self.then, self.instead, self.otherwise = self.otherwise, None, None, None
        self._shut()
        if otherwise is not None:
            otherwise()

    def _shut(self) -> None:
        if self.back is not None and not self.isHidden():
            self.back.setFocus()
        self.hide()


# ---- 外观 ----
class LookPanel(Setting):
    """深色浅色，进阶多一个界面语言。都是框架自己的设置，马上生效。"""
    THEMES = (("auto", "set.theme_sys"), ("dark", "set.theme_dark"), ("light", "set.theme_light"))
    LANGUAGES = ("简体中文", "繁體中文", "English", "Español", "日本語", "한국어")       # 和框架 Language 的先后一样，最后一个是跟着系统

    def __init__(self):
        super().__init__()
        self.theme = TabStrip()
        for key, name in self.THEMES:
            self.theme.add_tab(key, t(name)).setAccessibleName(t(name))
        self.theme.current_changed.connect(cfg.set_theme_mode)
        self.box.addWidget(Line(t("set.theme"), self.theme, under=True))
        self.letters = TabStrip()
        for name in look.TEXT_SIZES:
            self.letters.add_tab(name, name).setAccessibleName(name)
        self.letters.current_changed.connect(lambda name: self.mode().prefs.put(text=name))
        self.size_line = Line(t("set.size"), self.letters, t("set.size_note"), under=True)
        self.box.addWidget(self.size_line)
        self.languages = list(Language)
        self.language = choose([*self.LANGUAGES, t("set_adv.lang_sys")], lambda i: cfg.set_language(self.languages[i]))
        self.language_line = Line(t("set_adv.language"), self.language)
        self.box.addWidget(self.language_line)
        self.box.addStretch(1)
        self.paint_style()

    def sync(self) -> None:
        put(self.theme, cfg.theme_mode)
        self.size_line.setVisible(TEXT_SIZE_WORKS)
        if TEXT_SIZE_WORKS:
            size = self.mode().prefs.data.get("text")
            put(self.letters, size if size in look.TEXT_SIZES else "中")
        self.language_line.setVisible(self.advanced())
        put(self.language, self.languages.index(cfg.language) if cfg.language in self.languages else len(self.languages) - 1)
        busy = going(find())
        self.language_line.tell(t("set.wait_run" if busy else "set_adv.lang_note"), works=not busy)


# ---- 快捷键 ----
class KeyPick(Button):
    """点一下，再按想要的键，像游戏里改按键那样。按 Esc、点别处就不换了。"""
    picked = Signal(str)                                       # 统一的写法；认不出的键是空的
    waiting = False                                            # 造到一半 Qt 就会来问 event，所以写在这里
    WIDE = 118
    SHORT = {"Return": "Enter", "PgUp": "Page Up", "PgDown": "Page Down", "Ins": "Insert", "Del": "Delete", "ScrollLock": "Scroll Lock", "Print": "Print Screen"}       # Qt 的叫法 → 我们的
    HELD = ((Qt.KeyboardModifier.ControlModifier, Qt.Key.Key_Control, "Ctrl"), (Qt.KeyboardModifier.AltModifier, Qt.Key.Key_Alt, "Alt"),
            (Qt.KeyboardModifier.ShiftModifier, Qt.Key.Key_Shift, "Shift"), (Qt.KeyboardModifier.MetaModifier, Qt.Key.Key_Meta, "Win"))

    def __init__(self, label: str):
        super().__init__(size="small", name=label)
        self.label, self.key = label, ""
        self.setToolTip(t("set.key_tip"))
        self.clicked.connect(self._wait)

    def sizeHint(self) -> QSize:
        return super().sizeHint().expandedTo(QSize(self.WIDE, 0))               # 两行的框一样宽，换了键也不跳。样式表里写着最窄多宽，setMinimumWidth 不管用

    minimumSizeHint = sizeHint

    def _wait(self) -> None:
        self.waiting = True
        hotkeys.waiting = self                                 # 现在用着的两个键 Windows 直接交给我们，这里收不到，由那边送过来
        self._ask_for("")
        self.setFocus()

    def rest(self) -> None:
        self.waiting = False
        if hotkeys.waiting is self:
            hotkeys.waiting = None
        self.show_key(self.key)

    def _ask_for(self, held: str) -> None:
        self.setText(f"{held}+…" if held else t("set.key_press"))

    def show_key(self, key: str) -> None:
        self.key = key
        if not self.waiting:
            self.setText(key or t("set.hotkey_none"))
            self.setAccessibleName(f"{self.label}：{key or t('set.hotkey_none')}")

    def take(self, key: str) -> None:
        self.rest()
        self.picked.emit(key)

    def event(self, event) -> bool:
        if self.waiting and event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress, QEvent.Type.KeyRelease):       # 不然 Tab 先被拿去换焦点，Alt 加字母先被菜单拿走
            event.accept()
            if event.type() != QEvent.Type.ShortcutOverride:
                self._hear(event)
            return True
        return super().event(event)

    def _hear(self, event) -> None:
        down, key = event.type() == QEvent.Type.KeyPress, event.key()
        held = [name for flag, own, name in self.HELD if (down if key == own else bool(event.modifiers() & flag))]          # 正按下、正松开的那一个，系统还没算进去
        if any(key == own for _flag, own, _name in self.HELD):
            self._ask_for("+".join(held))
        elif down and not event.isAutoRepeat():                # 按回车点开的，手还没松
            if key == Qt.Key.Key_Escape and not held:
                self.rest()
                return
            name = QKeySequence(key).toString()
            last = rules.named(event.nativeVirtualKey()) or rules.PLAIN.get(self.SHORT.get(name, name).lower(), "")          # 按着 Shift 的数字，Qt 说的是上面那个符号
            self.take("+".join((*held, last)) if last else "")

    def focusOutEvent(self, event) -> None:
        super().focusOutEvent(event)
        if self.waiting:
            self.rest()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if self.waiting:
            self.rest()


class HotkeyPanel(Setting):
    """暂停、停止两个键。停止键能存在框架里的照旧存在框架里，别的存在我们自己的文件里，见 docs/spec/hotkeys.md。"""
    KEY = hotkeys.START_STOP                                   # 框架要带人来改停止键的时候，说的是这个名字
    ROWS = ((hotkeys.PAUSE, "set.pause_line"), (hotkeys.STOP, "set.hotkey_line"))

    def __init__(self):
        super().__init__()
        self.picks, self.clears, self.lines, self.said = {}, {}, {}, {}
        for which, name in self.ROWS:
            holder, pick = QWidget(), KeyPick(t(name))
            pick.picked.connect(lambda key, which=which: self._pick(which, key))
            pick.clicked.connect(lambda _on=False, which=which: self._asking(which))
            clear = small("", lambda which=which: self._clear(which), "subtle", icon="x", name=f"{t('set.key_clear')}：{t(name)}")
            clear.setToolTip(t("set.key_clear"))
            row = QHBoxLayout(holder)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(4)
            row.addWidget(pick)
            row.addWidget(clear)
            self.picks[which], self.clears[which], self.lines[which] = pick, clear, Line(t(name), holder)
            self.box.addWidget(self.lines[which])
        self.key = self.picks[hotkeys.STOP]
        self.back = small(t("set.key_reset"), self._reset, "subtle")
        self.box.addWidget(self.back, 0, Qt.AlignmentFlag.AlignLeft)
        self.box.addStretch(1)
        self.paint_style()

    @staticmethod
    def _other(which: str) -> str:
        return hotkeys.PAUSE if which == hotkeys.STOP else hotkeys.STOP

    def _asking(self, which: str) -> None:
        self.said.pop(which, None)
        self.sync()

    def _pick(self, which: str, key: str) -> None:
        self.said[which] = self._try(which, key)
        self._shown()

    def _try(self, which: str, key: str) -> str:
        """换成这个键。没换成的返回为什么，原来那个照旧。"""
        now, other = hotkeys.key(which), hotkeys.key(self._other(which))
        if key and key == now:
            return ""
        if why := rules.why_not(key, other, getattr(find(), "config", None)):
            return t(f"set.key_{why}", key=key, last=rules.split(key)[1], other=t(dict(self.ROWS)[self._other(which)]))
        if rules.split(key)[1] != rules.split(now)[1] and not hotkeys.free(key):         # 先试占一下：跑到一半换成一个占不到的，就没有键能停了
            return t("set.key_kept" if now else "set.key_kept_none", key=key, now=now)
        return self._saved(hotkeys.book().put(hotkeys.basic_options(), which, key))

    @staticmethod
    def _saved(done: bool) -> str:
        return "" if done else t("set.key_unsaved")

    def _clear(self, which: str) -> None:
        manager = self._manager()
        if which == hotkeys.STOP and going(find()) and manager is not None and manager.uses_child_session() is not True:
            self.said[which] = t("set.key_keep")
        else:
            self.said[which] = self._saved(hotkeys.book().put(hotkeys.basic_options(), which, ""))
        self._shown()

    @staticmethod
    def _manager():
        from ok import og
        return getattr(og, "device_manager", None)

    def _reset(self) -> None:
        self.said = {hotkeys.STOP: self._saved(hotkeys.book().reset(hotkeys.basic_options()))}
        self._shown()
        self.key.setFocus()                                    # 这个按钮马上收起来，焦点别跳到标题旁边的「拿出去」上

    def _shown(self) -> None:
        self.sync()
        QTimer.singleShot(400, self, self.sync)                # 顶栏在另一个线程里换键，十分之一秒看一次，换完才知道有没有被占

    def sync(self) -> None:
        bar = getattr(main_window(self), "run_bar", None)
        for which, okay, none, note in ((hotkeys.PAUSE, "_kibo_pause_ok", "set.pause_none", "set.pause_note"), (hotkeys.STOP, "_kibo_hotkey_ok", "state.need.hotkey_none", "set.hotkey_note")):
            key, line = hotkeys.key(which), self.lines[which]
            self.picks[which].show_key(key)
            self.clears[which].setEnabled(bool(key))
            if self.picks[which].waiting:
                line.tell(t("set.key_press_note"))
            elif said := self.said.get(which):
                line.tell(said, "warn")
            elif not key:
                line.tell(t(none), "warn" if which == hotkeys.STOP else "text2")
            elif getattr(bar, okay, True) is False:
                line.tell(t("set.hotkey_busy", key=key), "warn")
            else:
                line.tell(t(note))
        self.back.setVisible(not hotkeys.book().plain(hotkeys.basic_options()))


# ---- 通知 ----
def _phones() -> tuple:
    """(叫什么, 开关, 要填的：(设置项, 叫什么, 是不是口令))。口令先照框架的老地方存，搬进系统的保管处是接 AI 那一步的事。"""
    def key(option: str, name: str) -> tuple:
        return option, t(f"set_adv.f_{name}"), name in ("key", "url", "pass")
    return (
        ("Bark", G.BARK_NOTIFICATION_ENABLED, (key(G.BARK_DEVICE_KEY, "key"),)),
        ("Telegram", G.TELEGRAM_NOTIFICATION_ENABLED, (key(G.TELEGRAM_BOT_TOKEN, "key"), key(G.TELEGRAM_CHAT_ID, "chat"))),
        ("Discord", G.DISCORD_NOTIFICATION_ENABLED, (key(G.DISCORD_WEBHOOK, "url"),)),
        (t("set_adv.phone_wecom"), G.WECOM_NOTIFICATION_ENABLED, (key(G.WECOM_WEBHOOK, "url"),)),
        (t("set_adv.phone_qq"), G.QQ_BOT_NOTIFICATION_ENABLED,
         (key(G.QQ_BOT_APP_ID, "app"), key(G.QQ_BOT_TOKEN, "key"), key(G.QQ_BOT_CHANNEL_ID, "channel"))),
        ("PushPlus", G.PUSHPLUS_NOTIFICATION_ENABLED, (key(G.PUSHPLUS_TOKEN, "key"),)),
        (t("set_adv.phone_mail"), G.SMTP_NOTIFICATION_ENABLED,
         (key(G.SMTP_HOST, "host"), key(G.SMTP_PORT, "port"), key(G.SMTP_USERNAME, "user"), key(G.SMTP_PASSWORD, "pass"),
          key(G.SMTP_DEFAULT_SENDER, "from"), key(G.SMTP_DEFAULT_RECIPIENT, "to"))),
    )


PHONES = _phones()


def phones_on() -> list:
    """现在往哪几家发，写的是名字。在旧的通知页开的也算。"""
    config = options(G.NOTIFICATION_OPTION_NAME) or {}
    return [name for name, switch, _fields in PHONES if config.get(switch) is True]


def phone_off(*keep) -> None:
    """不往手机发了，同意也一起收回。keep 里的几家留着。"""
    config = options(G.NOTIFICATION_OPTION_NAME)
    for name, switch, _fields in PHONES:
        if name in keep:
            continue
        if config is not None and config.get(switch):
            config[switch] = False
        consent.withdraw("send_phone", name)


class NotifyPanel(Setting):
    """电脑右下角的通知，进阶多一个发到手机。"""

    def __init__(self):
        super().__init__()
        self.pc = flip(self._pc)
        self.box.addWidget(Line(t("set.notify_pc"), self.pc, t("set.notify_note")))
        self.phone, self.ask = flip(self._turn), Ask()
        self.phone_line = Line(t("set_adv.phone"), self.phone, t("set_adv.phone_note"), tag=t("label.send"))
        self.which = choose([name for name, _switch, _fields in PHONES], self._pick)
        self.which_line = Line(t("set_adv.phone_pick"), self.which)
        self.fields = []
        for _name, _switch, fields in PHONES:
            self.fields.append([self._field(*field) for field in fields])
        self.try_it, self.told = small(t("set_adv.phone_try"), self._try), Text(face="small", ink="text2")
        for widget in (self.phone_line, self.ask, self.which_line, *(line for lines in self.fields for line in lines)):
            self.box.addWidget(widget)
        self.box.addWidget(self.try_it, 0, Qt.AlignmentFlag.AlignLeft)
        self.box.addWidget(self.told)
        self.box.addStretch(1)
        self.paint_style()
        self.told.hide()
        self.at = 0                                    # 下拉框上选着哪一家

    def _field(self, key: str, name: str, secret: bool) -> Line:
        box = QLineEdit()
        box.setMinimumWidth(130)
        if secret:
            box.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
        box.editingFinished.connect(lambda: self._save(key, box.text().strip()))
        box.setProperty("option", key)
        return Line(name, box)

    def _save(self, key: str, text: str) -> None:
        config = options(G.NOTIFICATION_OPTION_NAME)
        value = int(text) if text.isdigit() and isinstance(config.get(key), int) else text
        if type(value) is type(config.get(key)):       # 类型和默认不一样的，重开软件时框架会丢掉
            config[key] = value

    def _pc(self, on: bool) -> None:
        options(G.NOTIFICATION_OPTION_NAME)[G.SYSTEM_NOTIFICATION_ENABLED] = bool(on)
        self.sync()

    def _turn(self, on: bool) -> None:
        self.told.hide()
        if on:
            self._open(self.at)
        else:
            self.ask.drop()
            phone_off()
        self.sync()

    def _pick(self, i: int) -> None:
        self.told.hide()
        if phones_on():
            self._open(i)
        else:
            self.at = i
        self.sync()

    def _open(self, i: int) -> None:
        """改成发给这一家。没为它同意过就先问；没答应之前，原来往哪发还往哪发。"""
        name = PHONES[i][0]

        def go():
            if not consent.agree("send_phone", name):
                self._tell(t("set_adv.phone_unsaved"), "bad")
                return
            phone_off(name)
            options(G.NOTIFICATION_OPTION_NAME)[PHONES[i][1]] = True
            self.at = i
            self.sync()

        if consent.given("send_phone", name):
            go()
        else:
            self.ask.ask(t("set_adv.phone_ask", who=name), t("set_adv.phone_yes"), t("set.no"), go, self.sync, self.phone)

    def _try(self) -> None:
        manager = getattr(main_window(self), "notification_manager", None)
        if manager is not None:
            manager.submit(t("notify.title"), t("set_adv.phone_try"), None)
            self._tell(t("set_adv.phone_sent"))

    def _tell(self, text: str, ink: str = "text2") -> None:
        self.told.say(text)
        self.told.dress(ink=ink)

    def sync(self) -> None:
        config, on, advanced = options(G.NOTIFICATION_OPTION_NAME) or {}, phones_on(), self.advanced()
        put(self.pc, config.get(G.SYSTEM_NOTIFICATION_ENABLED, True) is not False)
        if on:
            self.at = next(i for i, phone in enumerate(PHONES) if phone[0] == on[0])
        self.phone_line.setVisible(advanced)
        put(self.phone, bool(on))
        if not advanced and self.ask.isVisible():
            self.ask.drop()
        asking = not self.ask.isHidden()
        self.phone_line.tell("" if asking else t("set_adv.phone_note"))         # 正问着的那几行里已经写了会发出去什么
        self.which_line.setVisible(advanced and (bool(on) or asking))
        if not asking:
            put(self.which, self.at)
        for i, lines in enumerate(self.fields):
            for line in lines:
                line.setVisible(advanced and bool(on) and i == self.at and not asking)
                if not line.control.hasFocus():
                    line.control.setText(str(config.get(line.control.property("option")) or ""))
        self.try_it.setVisible(advanced and bool(on) and not asking)


# ---- 我同意过的事 ----
def today() -> datetime:
    return datetime.now(BEIJING)


def agreed_on(at: str) -> str:
    """「12 月 22 日 同意的」。不知道哪天就不写日子，不编。"""
    if not at:
        return t("set.consent_no_date")
    day = datetime.strptime(at[:10], "%Y-%m-%d")
    key = "set.date" if day.year == today().year else "set.date_year"
    return t("set.consent_when", date=t(key, year=day.year, month=day.month, day=day.day))


RIDE = "跑图时开启 AI 操控通道"                                 # 跑图任务的一项设置
NAMES = {"act_ai": "set.consent_ai_for", "send_ai_text": "set.consent_text", "send_ai_image": "set.consent_image",
         "upload_found": "set.consent_found", "upload_farm": "set.consent_farm", "send_phone": "set.consent_phone", "first_r2": "set.consent_first", "new_server": "set.consent_new",
         "force_server": "set.consent_force"}


def _aiming() -> bool:
    """跑图的任务正在用星结卡抓：瞄着，或者卡还在飞。"""
    from src.tasks import route_catch
    return getattr(find(), "catching", "") == route_catch.AIMING


def _who(item) -> str:
    """同意给谁，给人看的写法：外服那一条记的是 ja:egg，写成「日服捡蛋」；强制按别的服跑的记的是 zh-CN:ja。"""
    lang, _, job = item.who.partition(":")
    if item.id == "force_server":
        return t("set.consent_pair", mine=servers.NAMES.get(lang, "国服"), file=servers.NAMES.get(job, "国服"))
    return servers.NAMES[lang] + servers.JOBS[job] if item.id == "new_server" and lang in servers.NAMES and job in servers.JOBS else item.who


class Row(QWidget):
    """同意过的一件事，和「收回」。other 是「收回」前面多出来的一个：(写什么, 点了做什么)。"""

    def __init__(self, title: str, note: str, button: str, act, other: tuple = ()):
        super().__init__()
        self.title, self.note, self.button = Text(title), Text(note, "note", "text3"), small(button, act, name=f"{button}：{title}")
        self.other = small(*other) if other else None
        column = QVBoxLayout()
        column.setSpacing(1)
        column.addWidget(self.title)
        column.addWidget(self.note)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        row.addLayout(column, 1)
        if self.other is not None:
            row.addWidget(self.other)
        row.addWidget(self.button)


class ConsentPanel(Setting):
    """打过的勾、答应过往外发的，都在这一处，随时收回，收回就停。付费那一项只在开着时露出来，只能关。"""

    def __init__(self):
        super().__init__()
        self.list = self.roll()
        self.none = Text(t("set.consent_none"), "small", "text2")
        self.list.addWidget(self.none)
        self.list.addStretch(1)
        self.foot = Text(t("set.consent_stop"), "note", "text3")
        self.box.addWidget(self.foot)
        self.rows, self._shown = [], None
        self.paint_style()

    def _agreed(self) -> list:
        """(叫什么, 小字, 按钮上的字, 点了做什么, 多一个按钮)。最要紧的排最前面，最后一样多半没有。"""
        route, ai, back = find(), find("AIControlTask"), t("set.consent_off")
        got = []
        if ai is not None and (ai.config.get(actions.PAID) is True or ai.enabled and getattr(ai, "allow_paid", False) is True):
            got.append((t("set.consent_paid"), t("set.consent_paid_note"), t("set.consent_paid_off"), self._forbid_paid))
        if consent.risk(route):
            got.append((t("set.consent_run"), agreed_on(consent.risk_since(route)), back, self._end_run))
        if consent.risk(ai) or route is not None and route.config.get(RIDE) is True:
            got.append((t("set.consent_ai"), agreed_on(consent.risk_since(ai)), back, self._end_ai))
        items = consent.standing()
        days = {item.who: item.at for item in items if item.id == "send_phone"}
        for name in dict.fromkeys((*phones_on(), *days)):
            title = t(NAMES["send_phone"], who=name)
            others = [other for other, _switch, _fields in PHONES if other != name]
            got.append((title, agreed_on(days.get(name, "")), back,
                        lambda others=others, title=title: self._done(lambda: phone_off(*others), title)))
        for item in items:
            if item.id != "send_phone":
                title = t("set.consent_hunt") if (item.id, item.who) == actions.HUNTING else t(NAMES[item.id], who=_who(item))
                got.append((title, agreed_on(item.at), back, lambda item=item, title=title: self._end(item, title),
                            *([(t("stats.sent"), self._see_share)] if item.id in (stats_cloud.KIND, stats_cloud.FARM_KIND) and stats_cloud.opened() else [])))
        if days := self._left_there():
            got.append((t("set.consent_left"), t("set.consent_left_note", n=days), t("set.consent_left_go"), self._see_share))
        return got

    # 「统计」那一页简易里没有，停和删都得在这里找得到
    def _left_there(self) -> int:
        """不参加大家的统计了，以前传过的还有几天在那边。正请那边删着的不算。"""
        from src.ui.panels import p_stats              # 它要用这里的小件，写在最上面会绕圈
        kinds = (stats_cloud.KIND, stats_cloud.FARM_KIND)
        if not stats_cloud.opened() or any(map(consent.given, kinds)) or not any(map(consent.ever, kinds)):
            return 0
        state = p_stats.desk().share.state()
        return 0 if state.erasing else state.sent

    def _see_share(self) -> None:
        self.ask(Press("", "see_share"))

    def _end(self, item, title: str) -> None:
        """正在做的就是这件事，马上停，不等它把眼前这一个也做完。反复打奇波的，停下以前还要把世界等级调回去。
        「抓宝箱怪」也一样：捡宝箱的这一趟说好了要抓的，停下。正瞄着、卡还在飞的不从外面硬停：任务每一眼都会问，自己收手，看完投出去的那一张，再整趟停（chest_hands._taken_back）。"""
        facts, one, errand = self.fed.facts, (item.id, item.who), getattr(find("AIControlTask"), "errand", None)
        job = item.who.partition(":")[2] if item.id == "new_server" else {actions.PICKING: "egg", actions.HUNTING: "hunt", actions.CHESTING: "chest"}.get(one)
        on = facts is not None and facts.phase != "idle"
        chests = on and bool(facts.flown == "chest" or facts.chest)
        catcher = getattr(find(), "_catcher", None) if on and one == actions.CATCHING and actions.mimic() == "catch" else None          # 这一趟去抓特殊奇波的那一位
        rare = catcher is not None and catcher.mimics
        doing = on and (job == "egg" and (facts.picking or facts.egg) or job == "hunt" and facts.flown == "hunt" or chests and (job == "chest" or rare)
                      or item.id == "force_server" and item.who == ":".join(game_version.clash()))
        hand = rare and catcher.hand
        only = not doing and bool(hand and hand.get("mimic"))          # 跑图路上正抓着的就是它：这只不抓了，图接着跑
        if doing and not (rare and _aiming()):
            actions.press_stop()                            # 先叫停再收回。反过来，流程自己查到没同意也会叫一次停，两次叠起来就成了「马上放手」
        elif one == actions.SENDING and errand is not None and errand.name in ("home_dispatch", "home_swap") and errand.report is None:
            doing = errand.halt = True                      # 只叫停这一件。照上面那样停，会把给别的 AI 用的接口一起关掉，还不让它自己再开
        consent.withdraw(item.id, item.who)
        if doing:
            self.ask(Press("", "game_up"))
        left = item.id in (stats_cloud.KIND, stats_cloud.FARM_KIND) and self._left_there()
        tell(self, t("toast.share_left") if left else t("toast.risk_off") if doing else t("toast.mimic_off") if only else t("toast.taken_back", name=title))
        self.sync()

    def _done(self, act, title: str) -> None:
        act()
        tell(self, t("toast.taken_back", name=title))
        self.sync()

    def _end_run(self) -> None:
        """正在跑的、倒数着的马上停。任务自己也会看这个勾，不让它再补按一下。"""
        task = find()
        consent.set_risk(task, False)
        if going(task) or actions.counting():
            actions.stop_all(at_once=True)             # 不许再按键了，打奇波的也不收尾
            tell(self, t("toast.risk_off"))
        else:
            tell(self, t("toast.taken_back", name=t("set.consent_run")))
        self.sync()

    def _end_ai(self) -> None:
        """跑图时 AI 也能按键的、这一趟就是外面的 AI 开的，要连跑图一起停；平时关掉它那个接口就行。"""
        from src.ui.panels import p_ai                 # 它要用这里的小件，写在最上面会绕圈
        ai, route, gate = find("AIControlTask"), find(), p_ai.door()
        rides, led = route is not None and route.config.get(RIDE) is True, gate is not None and gate.led()
        consent.set_risk(ai, False)
        if rides:
            route.config[RIDE] = False                 # 这一项不看上面那个勾。不关的话，下一趟它又能进来按键
        if (rides or led) and going(route):
            actions.stop_all(at_once=True)
            tell(self, t("toast.risk_off"))
        else:
            actions.close_channel()
            tell(self, t("toast.taken_back", name=t("set.consent_ai")))
        self.sync()

    def _forbid_paid(self) -> None:
        actions.forbid_paid()
        self.sync()

    def sync(self) -> None:
        got = self._agreed()
        shown = [row[:3] for row in got]
        if shown == self._shown:                       # 没变就不重画：正按着的「收回」会被换掉，这一下就白点了
            return
        self._shown = shown
        for row in self.rows:
            row.hide()
            row.deleteLater()
        self.rows = [Row(*row) for row in got]
        for i, row in enumerate(self.rows):
            self.list.insertWidget(i, row)
        self.none.setVisible(not got)
        self.foot.setVisible(bool(got))


# ---- 软件和游戏（进阶） ----
UPDATES = ((G.UPDATE_METHOD_VALUES["AUTO_UPDATE"], "set_adv.up_auto"), (G.UPDATE_METHOD_VALUES["AUTO_UPDATE_PRE_RELEASE"], "set_adv.up_beta"),
           (G.UPDATE_METHOD_VALUES["MANUAL_UPDATE"], "set_adv.up_self"))


class SoftwarePanel(Setting):
    TO_TRAY = "Minimize Window to System Tray when Closing"
    CLOSE = (("ask", "set_adv.close_ask"), ("tray", "set_adv.close_tray"), ("quit", "set_adv.close_quit"))

    def __init__(self):
        super().__init__(gap=6)
        self.close_way = choose([t(name) for _key, name in self.CLOSE], self._close)
        self.start_game = self._switch("Auto Start Game When App Starts")
        self.exit_game = self._switch("Exit App when Game Exits")
        self.menu = self._switch(G.CREATE_START_MENU_SHORTCUT)
        self.desk = self._switch(G.CREATE_DESKTOP_SHORTCUT)
        self.boot = flip(self._boot)
        self.opens = flip(lambda on: self._launcher(G.APP_LAUNCHER_AUTO_START, bool(on)))
        self.update_way = choose([t(name) for _value, name in UPDATES], lambda i: self._launcher(G.APP_LAUNCHER_UPDATE_METHOD, UPDATES[i][0]))
        self.menu_line, self.desk_line = Line(t("set_adv.icon_menu"), self.menu), Line(t("set_adv.icon_desk"), self.desk)
        self.boot_line, self.opens_line = Line(t("set_adv.boot"), self.boot, t("set_adv.boot_note")), Line(t("set_adv.with_launcher"), self.opens)
        self.update_line = Line(t("set_adv.update_way"), self.update_way)
        from src.kibo import pause_notice
        self.pause_notices = flip(lambda on: pause_notice.set_enabled(bool(on)))
        self.pause_line = Line(t("guard11.setting"), self.pause_notices, t("guard11.setting_help"))
        self.pause_line.setVisible(bool(pause_notice.URL))
        for line in (Line(t("set_adv.tray"), self.close_way), Line(t("set_adv.start_game"), self.start_game),
                     Line(t("set_adv.exit_game"), self.exit_game), self.menu_line, self.desk_line, self.boot_line, self.opens_line, self.update_line, self.pause_line):
            self.box.addWidget(line)
        self.box.addStretch(1)
        self.paint_style()

    def _switch(self, key: str) -> Switch:
        switch = flip(lambda on: self._save(key, bool(on)))
        switch.setProperty("option", key)
        return switch

    def _save(self, key: str, on: bool) -> None:
        config = options("Basic Options")
        config[key] = on
        if on and key in (G.CREATE_START_MENU_SHORTCUT, G.CREATE_DESKTOP_SHORTCUT):
            app_icons.put(key)                         # 当场就建，不等下次打开软件
        self.sync()

    def _launcher(self, key: str, value) -> None:
        if (config := options(G.APP_LAUNCHER_OPTION_NAME)) is not None:
            config[key] = value
        self.sync()

    def _boot(self, on: bool) -> None:
        """电脑重启以后接着做没做完的单子。只记下来：登记、删掉由 chain_guard 跟着单子做，单子没在做的时候什么都不登记。"""
        self.mode().prefs.put(**{chain_guard.BOOT: bool(on)})
        chain_guard.keep().boot_moved()
        self.sync()

    def _close(self, i: int) -> None:
        """和外壳点叉时的判断是同一套：收不收到右下角是框架的设置，问没问过记在 seen 里。"""
        way, prefs = self.CLOSE[i][0], self.mode().prefs
        options("Basic Options")[self.TO_TRAY] = way == "tray"
        seen = prefs.data.get("seen")
        prefs.put(seen={**(seen if isinstance(seen, dict) else {}), "close_ask": way != "ask"})
        self.sync()

    def sync(self) -> None:
        from src.kibo import pause_notice
        put(self.pause_notices, pause_notice.enabled())
        basic, seen = options("Basic Options") or {}, self.mode().prefs.data.get("seen")
        asked = isinstance(seen, dict) and seen.get("close_ask") is True
        put(self.close_way, 1 if basic.get(self.TO_TRAY) is True else 2 if asked else 0)
        for switch in (self.start_game, self.exit_game, self.menu, self.desk):
            put(switch, basic.get(switch.property("option")) is True)
        from ok import og
        kinds = getattr(og.executor.global_config.config_options.get("Basic Options"), "config_type", None) or {}
        for line, key in ((self.menu_line, G.CREATE_START_MENU_SHORTCUT), (self.desk_line, G.CREATE_DESKTOP_SHORTCUT)):
            # 从源码开的不建图标；框架自己建不了图标的电脑上，它也不给这一项
            line.setVisible(bool(app_icons.kind()) and not (kinds.get(key) or {}).get("hidden"))
            line.tell("" if basic.get(key) is True else t("set_adv.icon_off"))
        launcher = options(G.APP_LAUNCHER_OPTION_NAME)
        on = self.mode().prefs.data.get(chain_guard.BOOT) is True
        put(self.boot, on)
        why = chain_guard.keep().boot_said if on else ""
        self.boot_line.tell(t({"blocked": "set_adv.boot_blocked", "denied": "set_adv.boot_failed", "long": "set_adv.boot_failed"}.get(why, "set_adv.boot_note")), "warn" if why in ("blocked", "denied", "long") else "text2")
        for line in (self.opens_line, self.update_line):
            line.setVisible(launcher is not None)
        if launcher is not None:
            put(self.opens, launcher.get(G.APP_LAUNCHER_AUTO_START) is True)
            put(self.update_way, next((i for i, (value, _name) in enumerate(UPDATES) if value == launcher.get(G.APP_LAUNCHER_UPDATE_METHOD)), -1))


class ServerPanel(Setting):
    """是哪个服。平时软件看画面上的字认；认错了，他自己选（玩家 2026-12-25：国服一直被说成繁中服）。跑着的时候不换。"""
    WAYS = (("", "set.server_auto"), ("zh-CN", "set.server_cn"), ("ja", "set.server_ja"), ("zh-TW", "set.server_tw"))

    def __init__(self):
        super().__init__()
        self.failed = False
        self.way = choose([t(name) for _lang, name in self.WAYS], self._pick)
        self.line = Line(t("set.server_line"), self.way)
        self.box.addWidget(self.line)
        self.force = small(t("set.server_force"), self._force)         # 选的服和开着的游戏不是一个才露出来
        self.box.addWidget(self.force, 0, Qt.AlignmentFlag.AlignLeft)
        self.force.hide()
        self.box.addStretch(1)
        self.paint_style()

    def _force(self) -> None:
        """「我知道，就按我选的跑」和「不强制了」。记的是（他选的, 游戏文件是哪个）这一对，换了哪一头都重新问。"""
        if pair := game_version.clash():
            who = ":".join(pair)
            self.failed = not (consent.withdraw("force_server", who) if game_version.forced(pair[1]) else actions.nod("force_server", who))
        self.sync()

    def _pick(self, i: int) -> None:
        try:
            game_version.choose(self.WAYS[i][0])
            self.failed = False
        except OSError:
            self.failed = True
        self.sync()

    def sync(self) -> None:
        lang, busy = game_version.chosen(), going(find())
        put(self.way, next(i for i, (key, _name) in enumerate(self.WAYS) if key == lang))
        name = {key: t(words) for key, words in self.WAYS}.get(game_version.server(), "")
        pair = game_version.clash()
        forced = bool(pair) and bool(game_version.forced(pair[1]))
        self.force.setText(t("set.server_force_off" if forced else "set.server_force"))
        self.force.setVisible(bool(pair) and not busy)
        if busy or self.failed:
            self.line.tell(t("set.wait_run" if busy else "set.server_failed"), "text2" if busy else "warn", works=not busy)
        elif pair:
            mine, file = (servers.NAMES.get(one, "国服") for one in pair)
            self.line.tell(t("set.server_forced" if forced else "set.server_clash", mine=mine, file=file), "text2" if forced else "warn")
        elif lang in servers.MADE:
            self.line.tell(t("set.server_away_note", server=name, jobs=able(lang)))
        elif lang:
            self.line.tell(t("set.server_cn_note"))
        else:
            self.line.tell(t("set.server_was", server=name) if name and game_version.server() != "zh-CN" else t("set.server_auto_note"))


# ---- 更新和关于 ----
class AboutPanel(Setting):
    dev_asked = Signal()               # 连点了五下版本号，要看开发者选项。页面以后做，由外壳来接
    TIMES, SOON_S = 5, 3.

    def __init__(self):
        super().__init__()
        self.version = QPushButton()                   # 看着就是一行字：连点五下才有用，不画成按钮
        self.version.setObjectName("version")
        self.version.clicked.connect(self._count)
        self.check = small(t("set.check"), self._check)
        head = QHBoxLayout()
        head.addWidget(self.version)
        head.addStretch(1)
        head.addWidget(self.check)
        self.box.addLayout(head)
        self.news = Text(face="small", ink="text2")
        self.update_go = small(t("alert.update_go"), self._update, "primary")
        self.news.hide()
        self.update_go.hide()
        row = QHBoxLayout()
        row.addWidget(self.news, 1)
        row.addWidget(self.update_go)
        self.box.addLayout(row)
        from src.ui.panels.p_mirror import MirrorBlock
        self.mirror = MirrorBlock(small, _version)             # 填 Mirror酱 CDK 的地方
        self.mirror.looked.connect(lambda: self._card is not None and self._check())
        self.data, self.data_again = Text(face="small", ink="text2"), small(t("set.data_again"), self._find_data)        # 游戏数据现在怎样，data_pack 说的那句原样写
        found = QHBoxLayout()
        found.addWidget(self.data, 1)
        found.addWidget(self.data_again, 0, Qt.AlignmentFlag.AlignTop)
        self.box.addLayout(found)
        self.box.addWidget(Text(t("set.paid")))
        self.box.addWidget(Text(t("set.free"), "small", "text2"))
        buttons = QWidget()
        flow = FlowLayout(buttons, spacing=8)
        self.sponsor, self.source = small(t("set.sponsor"), lambda: self._link("sponsor")), small(t("set.source"), lambda: self._link("github"))
        self.old_look, self.reset = small("", self._old_look), small(t("tray.reset"), self._reset)
        for button in (self.sponsor, self.source, self.old_look, self.reset):
            flow.addWidget(button)
        self.box.addWidget(buttons)
        self.downloads = Button(t("mirror.alternative"), "chevron-right", size="small")
        self.downloads.setCheckable(True)
        self.downloads.toggled.connect(self._downloads)
        self.downloads.toggled.connect(lambda on: self.downloads.set_icon("chevron-down" if on else "chevron-right"))
        self.box.addWidget(self.downloads, 0, Qt.AlignmentFlag.AlignLeft)
        self.optional = QWidget()
        inside = QVBoxLayout(self.optional)
        inside.setContentsMargins(0, 0, 0, 0)
        inside.addWidget(self.mirror)
        self.box.addWidget(self.optional)
        from src.ui.panels.p_account import AccountsBlock      # 它要用这里的小件，写在最上面会绕圈
        self.accounts = AccountsBlock()                        # 用过的游戏号，只用过一个的不出现
        self.box.addWidget(self.accounts)
        self.later_title, self.later = Text(t("set.later"), "panel"), Text(face="small", ink="text2")
        self.box.addWidget(self.later_title)
        self.box.addWidget(self.later)
        for key in ("map.credit", "map.thanks"):
            self.box.addWidget(Text(t(key), "note", "text3"))
        self.box.addStretch(1)
        self.paint_style()
        self.new, self.said, self._card, self._taps, self._tapped = "", ("", "text2"), None, 0, 0.       # said：最近一次的结果，和颜色
        self._told = ""                                        # 从图标打开的：换哪一版时软件会先关掉，已经跟他说过了

    def css(self) -> str:
        return super().css() + f"""
            QPushButton#version {{background:transparent; border:1px solid transparent; border-radius:4px; padding:4px 0; text-align:left;
                                  color:{look.color('text')}; font-size:{look.FONTS['body'][0]}px;}}
            QPushButton#version:focus {{border-color:{look.color('accent')};}}"""

    def _downloads(self) -> None:
        """简易里先留免费的更新按钮。用过备用下载的人，保留原有入口和删除按钮。"""
        fold = not self.advanced() and not self.mirror.isHidden() and self.mirror.kept.isHidden() and not self.mirror.busy
        self.downloads.setVisible(fold)
        self.optional.setVisible(not self.mirror.isHidden() and (not fold or self.downloads.isChecked()))

    # ---- 版本 ----
    def _count(self) -> None:
        clock = time.monotonic()
        self._taps = 1 if clock - self._tapped > self.SOON_S else self._taps + 1
        self._tapped = clock
        if self._taps == self.TIMES:
            self._taps = 0
            self.dev_asked.emit()

    def _meet_card(self) -> None:
        """更新用框架的更新卡：它自己查、自己装。它那张卡最窄也放不进这一块，这里只借它干活。"""
        card = getattr(getattr(main_window(self), "about_tab", None), "update_card", None)
        if card is not None and card is not self._card:
            self._card = card
            card._versions_loaded.connect(self._loaded)        # 排在它自己后面，轮到这里时它已经算好了
            card._update_finished.connect(self._updated)
            if card.versions:                                  # 打开软件时已经查过一遍
                self._loaded((True, None))

    def _show_data(self, shell) -> None:
        """外壳在后台看，还没看好的先不写。没有数据的、没装上的才给「再找一次」：腾出地方、别的程序放开文件以后，不用重开软件。"""
        data, finding = getattr(shell, "game_data", None), getattr(shell, "finding_data", False) is True
        torn = data_pack.torn()                                                            # 有一张图坏了：正在重装，或者没重装好
        stuck = data is not None and data.kind == "old" and bool(data_pack.why()) or bool(torn) and not data_pack.busy()       # 新的那份带来了，没装上，缘故写在那句话里
        words = "" if data is None else data.words + torn
        self.data.say(t("set.data_hunting") if finding else "" if data is None else words or t("set.data_some" if data.game is None else "set.data_fits"))
        self.data.dress(ink="warn" if words and not finding else "text2")
        self.data_again.setVisible(finding or stuck or data is not None and data.kind == "none")
        self.data_again.setEnabled(not finding)

    def _find_data(self) -> None:
        main_window(self)._kibo_shell.look_at_data(again=True)
        self.sync()

    def _check(self) -> None:
        self._card.check_for_updates()
        self.sync()

    def _loaded(self, result) -> None:
        worked, error = result
        card, self.new = self._card, ""
        if worked:
            self.new = next((str(item["version"]) for item in card.versions
                             if item.get("kind") in (None, "tag", "branch") and (card._direction(item) or 0) > 0), "")
        self._result((t("set.can_update", ver=self.new), "text") if self.new else (t("set.beta"), "text2") if worked and "-" in _version() else (t("set.newest"), "good") if worked else
                     (t("set.check_icon" if "does not support checking" in str(error) else "set.check_failed"), "warn"), "" if worked else str(error or ""))

    def _update(self) -> None:
        """外壳来办：正在跑图时它会拦住，说先停下。从图标打开的，头一下只把软件会先关掉说清楚：摆在提醒条上，那里可能正收着，所以这里也写。"""
        if not launcher_version.by_launcher() or self._told == self.new:
            self.pressed.emit(Press("", "update", self.new))
        else:
            line = launcher_version.words()
            self._told = self.new if line == "alert.update_switch" else ""
            self.pressed.emit(Press("", "ask_update", self.new))
            self._result((t(line, ver=self.new), "text"))
        self.sync()

    def _updated(self, result) -> None:
        worked, error = result
        self.new = "" if worked else self.new
        self._result((t("set.updating_icon" if launcher_version.by_launcher() else "set.update_done"), "good") if worked else (str(error) if re.search(r"[\u4e00-\u9fff]", str(error or "")) else t("set.update_failed"), "warn"), "" if worked else str(error or ""))      # 中文的是我们自己写的，照说；框架报的是英文

    def _result(self, said: tuple, detail: str = "") -> None:
        self.said = said
        self.news.setToolTip(detail)
        self._show_news()

    def _show_news(self) -> None:
        """它忙着的时候说它在忙什么，不管是从哪里点的；闲着就说最近一次的结果。"""
        busy = getattr(self._card, "_busy", False) is True
        looking = busy and not self._card.check_progress.isHidden()
        text, ink = (t("set.checking"), "text2") if looking else (mirror_git.doing or t("set.updating_icon" if launcher_version.by_launcher() else "set.updating"), "text") if busy else self.said
        self.news.say(text)
        self.news.dress(ink=ink)
        self.update_go.setVisible(bool(self.new) and not busy)
        self.check.setEnabled(not busy)

    # ---- 其余几个按钮 ----
    def _link(self, key: str) -> None:
        main_window(self).about_tab.open_link(key)

    def _old_look(self) -> None:
        self.mode().change_look(not self.mode().prefs.next_old())
        self.sync()

    def _reset(self) -> None:
        main_window(self)._kibo_shell.edit.ask_reset(self.reset, page=False)

    def sync(self) -> None:
        from ok import og
        from src.ui.panels import registry
        window, mode = main_window(self), self.mode()
        self._meet_card()
        self.accounts.sync()
        self.mirror.sync()
        self._downloads()
        self.version.setText(t("set.ver", ver=_version()))
        self.check.setVisible(self._card is not None)
        self._show_news()
        self._show_data(getattr(window, "_kibo_shell", None))
        tab = getattr(window, "about_tab", None)
        for button, key in ((self.sponsor, "sponsor"), (self.source, "github")):
            button.setVisible(bool(tab is not None and tab.get_url(key)))
        self.old_look.setVisible(mode is not None)
        if mode is not None:
            self.old_look.setText(t("alert.crash_go" if mode.prefs.next_old() else "set.old_ui"))
        self.reset.setVisible(getattr(window, "_kibo_shell", None) is not None)
        now = "advanced" if self.advanced() else "simple"
        soon = [named(panel.name) for panel in registry.PANELS.values() if getattr(panel, "ready", True) is False and now in panel.modes]
        self.later_title.setVisible(bool(soon))
        self.later.say(t("edit_adv.add_later_note", names="、".join(soon)) if soon else "")
