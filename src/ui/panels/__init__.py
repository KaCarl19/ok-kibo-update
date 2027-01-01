"""新外壳：状态条、提醒条、左栏、台面、右下角图标，和首页、发现这几页的每一块。怎么装、怎么退、加一块要写什么，看 docs/spec/ui-shell.md。

这里放每一块都要用的几样：取字、按钮、一块内容的底子 Body、外壳喂给它们的 Feed。
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QAbstractButton, QLabel, QPushButton, QSizePolicy, QWidget
from ok.ui.qt.kit import buttons as kit
from ok.ui.qt.kit.theme import set_style_property, theme

from src.ui import look
from src.ui.line_breaks import WrappedLabel
from src.ui.texts import TEXTS, t

WORDS = {}                  # 话都在 src/ui/texts.py。哪一步多出来、还没来得及放过去的话先写在这里，写法和那边一样


def say(key: str, /, **fill) -> str:
    """和 texts.t 一样取一句话，多认 WORDS 里那几句。"""
    return WORDS[key].format_map(fill) if key in WORDS else t(key, **fill)


def named(name: str) -> str:
    """登记表里的名字：是编号就取那句话，不是就原样用（用户自己导入的脚本页，名字是他起的）。"""
    return say(name) if name in WORDS or name in TEXTS else name


def link_rules() -> str:
    """Link 的样子。不是新外壳的那几块也要用的（大地图页），单拿这几条。"""
    return f"""
        QPushButton#link {{color:{look.color('accent_text')}; background:transparent; border:1px solid transparent; border-radius:6px;
                           font-size:{look.FONTS['small'][0]}px; padding:0; text-align:left;}}
        QPushButton#link:hover {{text-decoration:underline;}}
        QPushButton#link:disabled {{color:{look.color('disabled')};}}"""


def rules() -> str:
    """每一块都要的几条样式。框架的主按钮一律白字，压在浅蓝上看不清，这里换成深色字。"""
    faces = "".join(f'QLabel[face="{name}"] {{font-size:{size}px; font-weight:{weight};}}' for name, (size, weight) in look.FONTS.items())
    inks = "".join(f'QLabel[ink="{name}"] {{color:{look.color(name)};}}' for name in ("text", "text2", "text3", "accent_text", "bad", "found", "good"))
    return faces + inks + link_rules() + f"""
        Button[variant="primary"] QLabel#buttonText {{color:{look.color('on_accent')};}}
        Button#stopNow {{background:{look.color('stop')}; border-color:{look.color('stop')};}}
        Button#stopNow:hover {{border-color:{look.color('text')};}}
        Button#stopNow:disabled {{background:{look.color('control_hover')}; border-color:{look.color('border')};}}
        Button#stopNow QLabel#buttonText {{color:{look.color('on_stop')};}}
        Button#stopNow QLabel#buttonText:disabled {{color:{look.color('disabled')};}}
        Button#stopNow QLabel[role="kbd"] {{color:{look.color('on_stop')}; background:rgba(0,0,0,70);}}
        Button:focus, QPushButton:focus {{border:{look.FOCUS_WIDTH}px solid {look.color('accent')};}}"""


def repolish(*widgets) -> None:
    """改了名字、改了样式里用到的属性以后，样式不会自己重算，要叫一声。"""
    for widget in widgets:
        widget.style().unpolish(widget)
        widget.style().polish(widget)


def style(widget: QWidget, extra: str = "") -> None:
    """框架的样式，加上自己的几条。台面和主窗口都不带样式，所以状态条、提醒条、每一块各挂一份，拿到小窗里也不用再管。"""
    widget.setPalette(theme.palette())
    widget.setStyleSheet(theme.stylesheet() + rules() + extra)


class Button(kit.Button):
    """框架的按钮把字写在里面的小标签上，自己是空的，读屏软件和自动化都念不出来。这里写着什么字就叫什么名字，
    只有图标的造的时候给 name。键盘走到上面，回车和空格都能点。"""

    given = ""

    def __init__(self, text: str = "", icon=None, variant: str = "secondary", size: str = "normal", name: str = "", **more):
        super().__init__(text, icon, variant, size, **more)
        self.setAutoDefault(True)
        self.name_it(name or text)
        self.given = name

    def keyPressEvent(self, event) -> None:
        if not event.isAutoRepeat():                            # 按住回车不放只算点一下，不然「开始」「停止」来回换
            super().keyPressEvent(event)

    def name_it(self, name: str) -> None:
        self.setAccessibleName(name)

    def setText(self, text: str) -> None:
        super().setText(text)
        if not self.given:
            self.name_it(text)


def name_all(root: QWidget) -> None:
    """框架自己的按钮（对话框、小窗标题栏上的）不会报名字，自动化只看得到一段字，点不到。还没名字的都照上面写的补上。"""
    for button in root.findChildren(QAbstractButton):
        if button.text() and not button.accessibleName():
            button.setAccessibleName(button.text())


class Link(QPushButton):
    """看着是一行字，点得到，也能用键盘走到。"""

    def __init__(self, text: str = ""):
        super().__init__(text)
        self.setAutoDefault(True)
        self.setObjectName("link")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(look.BUTTON_SMALL)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)


class Text(WrappedLabel):
    """一行或几行字。face 是 look.FONTS 里的大小，ink 是 look.COLORS 里的颜色。换主题时由所在那一块统一换。
    能换行的，一行最多 look.LINE_CHARS 个字，地方再宽也不拉长。"""

    def __init__(self, text: str = "", face: str = "body", ink: str = "text", wrap: bool = True):
        super().__init__(text)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(wrap)
        self.setProperty("face", face)
        self.setProperty("ink", ink)
        if face in ("percent", "number", "today"):              # 每个数字一样宽，跳动时后面的字不左右晃
            font = self.font()
            font.setFeature(QFont.Tag("tnum"), 1)
            self.setFont(font)

    def dress(self, face: str = "", ink: str = "") -> None:
        for name, value in (("face", face), ("ink", ink)):
            if value and value != self.property(name):
                set_style_property(self, name, value)

    @property
    def most(self) -> int:
        return look.LINE_CHARS * look.FONTS[self.property("face")][0] if self.wordWrap() else 10 ** 6

    def heightForWidth(self, width: int) -> int:
        return super().heightForWidth(min(width, self.most) + self.contentsMargins().right())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        spare = max(0, self.width() - self.most)
        if spare != self.contentsMargins().right():
            self.setContentsMargins(0, 0, spare, 0)

    def say(self, text: str) -> None:
        """写上去，空的就不占地方。"""
        if text != self.text():
            self.setText(text)
        self.setVisible(bool(text))


@dataclass(frozen=True)
class Feed:
    """外壳喂给每一块的东西，每一拍一份。没变的部分还是同一个对象，块自己比一下就知道要不要重画。"""
    view: object = None                # ui_state.View
    facts: object = None               # ui_state.Facts
    today: tuple = ()                  # 今天的发现，p_found.Find，还在的在前。标过的、说过看错了的也在里面
    doubted: int = 0                   # 软件自己认定看错了、收起来的有几只
    places: str = ""                   # 会刷新奇波的地方今天看过多少，一句话。还说不出来是空的
    eggs: tuple = ()                   # 知道有蛋、还没捡的：((哪张图, 几处), ...)
    daily_here: bool = False           # 首页的「每天刷新」那一小块现在真摆着，拿成小窗的也算：蛋它写着，别的块不再写一遍
    finds: tuple | None = None         # 从以前到现在的每一只，还没读出来是 None
    find: object = None                # 正在看哪一只
    shot: object = None                # 它的截图，QImage。没有、还没读出来是 None
    runs: tuple = ()                   # 每一趟，run_index.Run，新的在前
    run: str = ""                      # 正在看哪一趟
    disk: object = None                # p_found.Disk，还没数出来是 None
    asking: tuple = ()                 # 问要不要清掉的是哪几趟，清单出来那一刻定下的
    cleaning: bool = False
    clean: bool | None = None          # 旧画面自动删不删，还没问过是 None
    advanced: bool = False
    tested: object = None              # 和测过的样子比出来什么，p_tested.Told。正在跑、还没准备好的是 None
    guide: tuple = ()                  # 新手清单那四件，newbie.Item
    chain: object = None               # 挂机单子现在怎样，chain_run.Now。没装上的是 None
    map: tuple | None = None           # 摆在旁边的那张地图现在画着什么，MapTab.shown()。眼前没有的是 None


# 登记表的构造函数一直不带参数。只把这一块的外壳交给相应的类，里面套的别的块、旧页面照旧。
_building = ContextVar("building_panel", default=None)


class Body(QWidget):
    """一块里面的东西。外壳每一拍、每次翻到这一页都叫 feed()；按了什么就发 pressed，由外壳去办。
    不自己开定时器，不自己读任务，不自己拼状态的话，这样同一块在两页上、在小窗里说的都一样。"""

    pressed = Signal(object)           # ui_state.Button
    seek = Signal(object)              # 请台面滚到看得见这个控件：自己变高了，要点的东西掉到外面去了
    NEVER = object()                   # 还没画过。不能用 None：「还没跑过」喂进来的就是 None，会被当成没变
    gives = 0                          # 里面有多高是让得出来的，比如剩多少地方画多大的截图。算小窗最矮多高时不算它

    def __init__(self):
        shell = _building.get()
        parent = shell if shell is not None and type(self) is shell.spec.make else None
        super().__init__(parent)
        if parent is not None:
            self.hide()                   # 到 put 才露面。此时还不知道它是留在台面，还是要去小窗
        self._seen = self.NEVER
        theme.changed.connect(self.paint_style)

    def paint_style(self) -> None:
        """造好以后叫一次，换了主题再叫。"""
        style(self, self.css())

    def css(self) -> str:
        return ""

    def ask(self, press) -> None:
        """按了什么，交给外壳。勾、开关、选项按下去自己先变了样，办没办成要等外壳说，所以下一次喂进来一定重画一遍。"""
        self._seen = self.NEVER
        self.pressed.emit(press)

    def feed(self, feed: Feed) -> None:
        """没变就什么都不做：在跑时半秒一次，每次都重画会占着界面。"""
        cares = self.cares(feed)
        if cares != self._seen:
            self._seen = cares
            self.fill(feed)

    def cares(self, feed: Feed):
        """这一块看哪几样。这几样没变就不用重画。"""
        return feed

    def fill(self, feed: Feed) -> None:
        raise NotImplementedError
