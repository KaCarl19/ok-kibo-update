"""简易还是进阶，这次用新外壳还是旧界面。个人偏好存在 configs/kibo_ui.json，和小窗摆在哪分开存。"""
from __future__ import annotations

from functools import partial
import os

from PySide6.QtCore import QCoreApplication, QObject, QTimer, Signal
from ok import Logger
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import SettingGroup, SettingRow
from ok.ui.qt.kit.feedback import show_toast
from ok.ui.qt.kit.tabs import TabStrip
from shiboken6 import isValid

from src.ui.advanced_nav import AdvancedPages
from src.ui.layout_store import JsonFile
from src.ui.panels import say
from src.ui.texts import t

logger = Logger.get_logger(__name__)

PATH, VERSION = "configs/kibo_ui.json", 1
NAMES = {"simple": "简易", "advanced": "进阶"}
TIPS = {"simple": "只留常用的几页", "advanced": "左边多出自动跑图、反复打奇波、仓库家园、AI、统计这几页"}
FAILS = 2                # 连着这么多次没能正常打开，下一次先用旧界面
HEAR_MS = 1000           # 旧界面多久看一次反复打奇波有没有在问话
ALIVE_MS = 10_000        # 主窗口好好地开了这么久，才算正常打开
RULES = {                # 每一项的默认值，和什么样的值才认
    "mode": ("simple", lambda value: isinstance(value, str) and value in NAMES),
    "legacy": (False, lambda value: isinstance(value, bool)),
    "boot_fail": (0, lambda value: type(value) is int and value >= 0),
}


class Prefs:
    """读写 kibo_ui.json。文件坏了用默认，坏一项只丢那一项；不认识的项原样留着，可能是别的功能或更新的版本写的。"""

    def __init__(self, path=PATH):
        self.file = JsonFile(path, VERSION)
        self.data = self.file.load()
        self.why = None              # 这次要用旧界面的原因，begin() 定下来
        self.fails = 0               # 打开之前已经连着几次没打开

    def get(self, key: str):
        default, good = RULES[key]
        value = self.data.get(key, default)
        return value if good(value) else default

    def put(self, **values) -> bool:
        self.data.update(values)
        return self.file.save(self.data)

    def _flag(self):
        return self.file.path.with_name("old_ui.flag")

    def begin(self) -> str:
        """每次打开软件先记一笔「没打开」，正常了由 opened() 擦掉。返回这次要用旧界面的原因，空的就是不用。
        换语言会重建主窗口，再问一次。那不算又打开一次：答案照旧，也不再记。"""
        if self.why is not None:
            return self.why
        self.fails = self.get("boot_fail")
        if os.environ.get("KIBO_OLD_UI") == "1" or self._flag().is_file():
            self.why = "switch"      # 硬开关：界面坏得点不动时，设环境变量或者在 configs 里放一个空文件
        elif self.get("legacy"):
            self.why = "legacy"
        else:
            self.why = "crash" if self.fails >= FAILS else ""
        self.put(boot_fail=self.fails + 1)
        return self.why

    def opened(self) -> None:
        if self.get("boot_fail"):
            self.put(boot_fail=0)

    def next_old(self) -> bool:
        """下次打开是不是旧界面。"""
        return self.get("legacy") or os.environ.get("KIBO_OLD_UI") == "1" or self._flag().is_file()

    def choose_old(self, old: bool) -> bool:
        """用回旧界面，或者换回新界面，下次打开生效。返回下次是不是真会照办：环境变量软件自己去不掉。"""
        self.put(legacy=old, boot_fail=0)
        if not old:
            try:
                self._flag().unlink(missing_ok=True)      # 他点了「换回新界面」，那个空文件就不用留了
            except OSError as error:
                logger.warning(f"old_ui.flag 删不掉：{error}")
        return self.next_old() == old


class ModeSwitch(TabStrip):
    """「简易｜进阶」。旧界面放在标题栏右边，新外壳放在状态条右边。"""

    def __init__(self, mode: "Mode"):
        super().__init__("pill")
        for key, name in NAMES.items():
            item = self.add_tab(key, name)
            item.setAccessibleName(name)
            item.setToolTip(TIPS[key])
        self.set_current(mode.current)
        self.current_changed.connect(mode.choose)
        mode.changed.connect(self.set_current)       # 别处也会换模式，比如提示条上的按钮


class Mode(QObject):
    """主窗口一个，挂在 window._kibo_mode。左栏和小窗都听 changed，谁都不自己记现在是哪种模式。"""

    changed = Signal(str)

    def __init__(self, prefs: Prefs, window):
        super().__init__(window)
        self.window, self.prefs = window, prefs
        self.switch = self.pages = None
        self.old = prefs.begin()                 # 这次用旧界面的原因，空的就是用新外壳
        self.asked, self.toast, self.odd = (), None, ""        # 旧界面上摆着的那一问，和装它的那一条
        QTimer.singleShot(ALIVE_MS, self, prefs.opened)
        QCoreApplication.instance().aboutToQuit.connect(self._leaving)

    @property
    def current(self) -> str:
        return self.prefs.get("mode")

    @property
    def advanced(self) -> bool:
        return self.current == "advanced"

    def choose(self, name: str) -> None:
        if name in NAMES and name != self.current:
            self.prefs.put(mode=name)
            self.changed.emit(name)

    # ---- 旧界面 ----
    def fell_back(self) -> None:
        """新外壳这次没装上，已经还原。这次就用旧界面，换语言重建的窗口也一样，免得又失败一遍。"""
        self.old = self.prefs.why = "broken"

    def dress_old(self) -> bool:
        """旧界面：标题栏上放「简易｜进阶」，简易里从左栏藏起几页。返回要不要连小窗也装上：
        旧界面自己也连着打不开时，什么都不往框架上加，左边全部显示。"""
        if self.old in ("crash", "broken"):
            title, text = ((say("look.broken"), say("look.broken_line")) if self.old == "broken" else (t("alert.crash"), t("alert.crash_line")))
            show_toast(self.window, text, title, "warning", duration=0,
                       actions=[(t("alert.crash_go"), self.renew, "primary"), (t("alert.ok"), None)])
        if self.old == "crash" and self.prefs.fails >= 2 * FAILS:
            return False
        self.switch, bar = ModeSwitch(self), self.window.title_bar
        bar.content.addWidget(self.switch)
        row = bar.layout()
        row.setStretch(row.indexOf(bar.minimize_button) - 1, 0)      # 去掉右边那根弹簧，开关靠着最小化按钮
        self.ear = QTimer(self)
        self.ear.timeout.connect(self.hear)
        self.ear.start(HEAR_MS)
        self.pages = AdvancedPages(self.window, self)                # 最后才藏页：前面出了错，左边还是全的
        return True

    def hear(self) -> None:
        """旧界面的任务卡片上只写得出「等你回答」，没有地方点。反复打奇波停下来问什么，就在窗口上面摆一条能点的：没答就一直在，叉掉了也再摆出来。"""
        from src.ui import actions, hunting
        try:
            loop = getattr(actions._task(), "hunt", None)
            ask = hunting.asks(loop) if loop is not None else ()
            up = self.toast is not None and isValid(self.toast) and not self.toast.isHidden()      # 不能用 isVisible：窗口收起来的时候它一律是假，会当成叉掉了，一秒多摆一条
            if ask == self.asked and (up or not ask):
                return
            if up:
                self.toast.close()
            self.asked, self.toast = (), None
            if ask and self.window.isVisible():              # 收着的时候摆出来，位置是歪的：等他打开窗口
                self.asked = ask
                key, text, options = ask
                self.toast = show_toast(self.window, text, t("state.hunt.yours" if key == "yours" else "state.hunt.ask"), "warning", duration=0,
                                        actions=[(one, partial(actions.answer_hunt, key, one)) for one in options])
        except Exception as error:               # 少摆一条，窗口照样要能用。同一种毛病只记一次
            if repr(error) != self.odd:
                logger.error("反复打奇波问的话没摆出来", error)
            self.odd = repr(error)

    def renew(self) -> None:
        """下次打开换回新界面。"""
        self.change_look(False)

    def change_look(self, old: bool) -> None:
        done = self.prefs.choose_old(old)
        show_toast(self.window, t("set.old_ui_note") if done else say("look.env"), tone="neutral" if done else "warning", duration=8000)

    def add_row(self, page):
        """设置页「外观」那一组最下面加一行：现在是哪种界面，下次用哪种。"""
        group = page.appearance_section.findChild(SettingGroup)
        button = Button()
        row = SettingRow(" ", t("set.old_ui_note"), button)

        def sync():
            old = self.prefs.next_old()
            row.title_label.setText(say(f"look.{'now' if old == bool(self.old) else 'next'}_{'old' if old else 'new'}"))
            button.setText(t("alert.crash_go") if old or self.old else t("set.old_ui"))

        def press():
            self.change_look(not (self.prefs.next_old() or self.old))
            sync()
        button.clicked.connect(press)
        group.add_row(row)
        sync()
        self.look_button = button
        return page

    def _leaving(self) -> None:
        self.prefs.opened()                      # 正常退出也算打开过：看一眼就关，不能当成打不开


PARTS = ("title_bar", "navigation", "stack", "_pages", "switch_to")
_prefs = None                # 打开一次软件只读一份，换语言重建的主窗口接着用


def install(window) -> Mode | None:
    """离线试用窗口、测试用的假窗口缺这些部件，直接跳过，也不写文件。"""
    global _prefs
    if not all(hasattr(window, name) for name in PARTS):
        return None
    if getattr(window, "_kibo_mode", None) is None:
        try:
            _prefs = _prefs or Prefs(PATH)
            window._kibo_mode = mode = Mode(_prefs, window)
            lazy = getattr(window, "setting_tab", None)
            if (make := getattr(lazy, "_factory", None)) is not None:
                lazy._factory = lambda: mode.add_row(make())         # 设置页第一次打开才建，建好了再加那一行
        except Exception as error:               # 换不了模式也不能让窗口打不开，左边照旧全部显示
            logger.error("「简易｜进阶」没装上", error)
            return None
    return window._kibo_mode
