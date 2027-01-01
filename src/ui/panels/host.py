"""新外壳里，把一块或者一整页拿出去变成小窗、再放回来。摆在哪、怎么记、盖在游戏上怎么办，都在 floating.Host 里，
这里答两件事：内容平时待在台面的哪一块，和一个动作算撤销里的哪一步。

- 一块最多一个小窗。「今天的发现」哪一页上拿的都是 panel:today；已经有了再点别的页上那份的「拿出去」，亮出来的还是那一个。
- 一页只有一块的，拿整页就是拿那一块。有好几块的，小窗里放另一个台面（bench.PageBench），主窗口那一页整个写着它在哪。
- 大地图这种全软件只有一份的，哪个整页的小窗里看得见就在哪个里面，别处写「在外面的小窗里」。
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import chain, count

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer
from PySide6.QtWidgets import QApplication
from ok import Logger
from ok.ui.qt.kit.feedback import Pill
from shiboken6 import isValid

from src.ui import look
from src.ui.floating import LEAVE, TITLE_BAR_HEIGHT, Host, Placeholder, StopStrip, _Quiet, stable_key
from src.ui.layout_store import OWN, Board
from src.ui.panels import Body, name_all, named
from src.ui.panels.bench import LABELS, PageBench, house
from src.ui.panels.edit import History, Strip
from src.ui.panels.p_home import SMALL_H, StartPanel
from src.ui.panels.registry import PANELS
from src.ui.texts import t

logger = Logger.get_logger(__name__)
LEAST, PAGE = QSize(300, 150), QSize(420, 320)      # 一块、一整页的小窗最小多大，含标题栏
ROOM = 60                              # 主窗口旁边空出这么宽，才算还有「外面」


@dataclass
class Look:
    """撤销记的一份样子。那时看着哪一页只用来把人带回去，不算变没变。"""
    board: Board
    spots: dict                                     # 每个小窗的记录：开没开、在哪
    page: str = field(compare=False)


class PanelHost(Host):
    def __init__(self, shell, store):
        self.shell, self.bench, self.nav = shell, shell.bench, shell.nav
        self.history = History(self._look, self._put_back, self._kept, lambda: (self.bench.board(), set(self._outs)))
        self.wholes, self.notes = {}, {}            # 页 → 整页拿出去时小窗里的台面、原处那张说明
        self._taking = None                         # 正要拿出去的那一块，量它多大用
        self._names = {}                            # 没登记的页（导入的脚本、插件）→ 这次打开叫它什么
        self.lost = False                           # 存不进去，已经说过一声
        super().__init__(shell.window, store)

    def _hook(self) -> None:
        bench, old = self.bench, self.strip
        self.strip = Strip(self)
        old.deleteLater()
        for key in self.nav.keys():
            self.watch_item(key)
        bench.gone, bench.house, bench.step = self._note, self.rehouse, self.history.step
        self._listen_to(bench)
        bench.changed.connect(self._refresh)

    def _listen_to(self, bench) -> None:
        widgets = self.shell.widgets
        bench.out.connect(lambda slot: self.detach(widgets[slot], user=True))
        bench.back.connect(lambda slot: self.dock(widgets[slot], show=True))
        bench.find.connect(lambda slot: self.reveal(widgets[slot]))

    def watch_item(self, key: str) -> None:
        """左栏的这一项能按住往外拖，点右键有「整页拿出去」。"""
        self.nav.item(key).installEventFilter(self._drag)

    def windows(self) -> list:
        """看得见的小窗，提醒条也要出在它们上面。"""
        return [out.frame for out in self._outs.values() if out.frame.isVisible() and not out.frame.isMinimized()]

    def ink(self) -> str:
        return look.color("on_accent")

    # ---- 页面在哪 ----
    def slot(self, page) -> str:
        """这一块在台面上叫什么，见 bench.slot。不归台面管的是空的。"""
        return next((slot for slot, widget in self.shell.widgets.items() if widget is page), "")

    def stable_key(self, page) -> str:
        """存盘用的名字：panel:哪一块，或者 page:哪一页。从哪一页拿的另外记在 Spot.page。搬来的旧页面和旧界面用同一个名字。"""
        if isinstance(page, PageBench):
            return f"page:{page.current}"
        panel = self.bench.panels.get(self.slot(page).rpartition("/")[2])
        if panel is not None and not panel.old:
            return f"panel:{panel.id}"
        name = stable_key(self.window, page, self.title(page))
        return name if panel is None or panel.id in PANELS else self._one_name(page, name)

    def _one_name(self, page, name: str) -> str:
        """两个脚本取了一样的名字，后来的编个号，不然点这一页亮出来的是另一页的小窗。编好了就不改。"""
        if page not in self._names:
            taken = set(self._names.values())
            self._names[page] = next(one for one in chain([name], (f"{name}:{n}" for n in count(2))) if one not in taken)
        return self._names[page]

    _key = stable_key

    def _item(self, key: str):
        """左栏里代表它的那一项：整页就是它的那一页，不管现在正看着哪一页。一页上有好几块的，拿走一块不等于拿走那一页，左栏上不标。"""
        kind, _, id = key.partition(":")
        if kind == "panel":
            here = self._outs.get(key)                                   # 好几页上各有一份的，看在外面的是哪一份
            slot = self.slot(here.page) if here is not None else next((slot for slot, widget in self.shell.widgets.items() if self._key(widget) == key), "")
            home, _, panel = slot.rpartition("/")
            id = next((page for page in ([home] if home else self.bench.pages) if panel and self.shell.alone(page) == panel), "")
        return self.nav.item(id) if self.nav.has_item(id) else None

    def _mark(self, _key: str, _title: str, _out: bool) -> None:
        self.mark_pages()

    def mark_pages(self) -> None:
        """左栏上，整个在外面的页名字后面带小箭头。每次照现在的样子全写一遍：收起一块、加回一块以后，哪一页算「整个」会变。"""
        out = self.pages_out()
        for key in (key for key in self.nav.keys() if key in self.bench.pages):
            item, name = self.nav.item(key), self.shell.page_name(key)
            self.nav.rename(key, name, key in out)
            item.setToolTip(t("win.away", name=name) + t("win.away_find_it") if key in out else name)

    def _refresh(self) -> None:
        super()._refresh()
        if not self.quitting:
            self.mark_pages()

    def title(self, page) -> str:
        if isinstance(page, PageBench):
            return self.shell.page_name(page.current)
        slot = self.slot(page)
        return named(self.bench.panels[slot.rpartition("/")[2]].name) if slot else ""

    def alone_out(self, page) -> bool:
        """它自己有一个小窗，不是跟着整页出去的。"""
        return self._own(page) is not None

    def _on_page(self, key):
        """拿这一整页，拿的是什么：只有一块的就是那一块，有好几块的是小窗里用的那个台面。"""
        if key not in self.bench.pages:
            return None
        if only := self.shell.alone(key):
            return self.shell.content(self.bench.slot(only, key))
        if key not in self.wholes:
            whole = self.wholes[key] = PageBench(self.bench, key)
            whole.setParent(self.bench)             # 先挂着，不然它自己是个窗口
            whole.hide()                            # 不说藏，主窗口露面时它跟着露面，盖住半页
            whole.house = self.rehouse
            self._listen_to(whole)
        return self.wholes[key]

    def current(self) -> tuple:
        page = self._on_page(self.bench.current)
        return page, self.title(page) if page is not None else ""

    def page_for(self, source):
        return self._on_page(self.bench.current if source is self.strip else getattr(source, "key", None))

    def _home(self, page) -> bool:
        return isinstance(page, PageBench) or bool(self.slot(page))

    def frame_of(self, page):
        """它在哪个小窗里：它自己的，或者装着它那一整页的。"""
        return super().frame_of(page) or next((out.frame for out in self._outs.values() if isinstance(out.page, PageBench)
                                               and page is not None and out.page.isAncestorOf(page)), None)

    def _fits(self, page) -> bool:
        """这种模式里有没有它。"""
        if isinstance(page, PageBench):
            return self.shell.mode.advanced or "simple" in self.bench.pages[page.current].modes
        return self.shell.allowed(self.slot(page).rpartition("/")[2])

    def _parts(self, page) -> list:
        """这一整页上现在造好了的内容。"""
        slots = [self.bench.slot(key, page.current) for key in self.bench.keys(page.current)]
        return [self.shell.widgets[slot] for slot in slots if slot in self.shell.widgets]

    def find(self, key: str):
        """存盘的名字 → 现在的那一份，没造的先造。没有这一块、这种模式里没有的是 None。"""
        kind, _, id = key.partition(":")
        if kind == "page" and id in self.bench.pages:
            usual = self.shell.mode.advanced or "simple" in self.bench.pages[id].modes
            return self._on_page(id) if usual else None       # 简易里没有的那几页，剩一块简易也有的，也不拿那一块来顶
        if kind == "panel" and id in self.bench.panels:
            if not self.shell.allowed(id):
                return None
            spot = self.store.spots.get(key)
            page = spot.page if spot is not None and spot.page in self.bench.pages and id in self.bench.keys(spot.page) else self.shell.page_with(id)
            return self.shell.content(self.bench.slot(id, page)) if page is not None else None
        return next((widget for widget in self.shell.widgets.values() if self._key(widget) == key and self._fits(widget)), None)

    def _waiting(self) -> list:
        waiting = []
        for key, spot in list(self.store.spots.items()):
            if spot.open and key not in self._outs:
                try:
                    page = self.find(key)
                except Exception as error:
                    logger.error(f"小窗没摆出来：{key}", error)
                    continue
                if page is not None and (now := self._key(page)) != key:       # 那一页现在只剩一块了：记到这一块名下，不然放回去以后还算开着，下次又冒出来
                    one, spot.open = self.store.spot(now), False
                    one.open, one.rect = True, one.rect or list(spot.rect)
                    page = None if now in self._outs else page
                waiting.append(page)
        return [page for page in dict.fromkeys(waiting) if page is not None]

    def benches(self) -> list:
        """现在摆着东西的台面：主窗口的，和每个整页小窗里的。"""
        return [self.bench, *(out.page for out in self._outs.values() if isinstance(out.page, PageBench))]

    def pages_out(self) -> set:
        """哪几页整个在外面，一页就是一块的也算。一页一页看它自己那一份：同一块在好几页上的，别标到别的页上。"""
        if not self._outs:
            return set()

        def gone(page) -> bool:
            only = self.shell.alone(page)
            block = self.shell.widgets.get(self.bench.slot(only, page)) if only else None
            away = block is not None and self.alone_out(block)
            return f"page:{page}" in self._outs or away and not (self.bench.visiting(page) and self._fits(block))       # 这种模式里没有这一页，那一块在别的页上找得到的，不为它露出来
        return {page for page in self.bench.pages if gone(page)}

    def blocked(self, page) -> str:
        """整页里有一块现在搬不得的，整页也搬不得。在外面的看小窗里真装着什么，摆法会跟着换模式、撤销先变。还没出去的，已经在哪个小窗里的那几块不算，碰不到它。"""
        why = super().blocked
        if not isinstance(page, PageBench):
            return why(page)
        inside = ([shell.content for shell in page.made.values() if shell.content is not None] if self._own(page) is not None
                  else [one for one in self._parts(page) if self.frame_of(one) is None])
        return next(filter(None, map(why, inside)), "")

    # ---- 多大 ----
    def _size(self) -> QSize:
        """第一次拿出去多大：一块现在多大就多大，不超过屏幕的八成。一整页连标题栏和台面一样大：旁边放不下、叠在主窗口上时，左栏和状态条还露着。"""
        taking = self._taking
        if isinstance(taking, PageBench) or not isinstance(taking, Body) and (self.bench.whole() or not taking.isVisible()):
            return self.bench.size() - QSize(0, TITLE_BAR_HEIGHT)
        most = self.window.screen().availableGeometry().size() * .8
        return (taking.size().expandedTo(taking.sizeHint()) if isinstance(taking, Body) else taking.size()).boundedTo(most)

    def least(self, page) -> QSize:
        """最窄照登记表，最矮按里面的字算，窄了折行就跟着长高。已经算上「停止」那一条，「开始跑图」自己写着停止，没有那一条。"""
        if isinstance(page, PageBench):
            return PAGE.expandedTo(page.minimumSizeHint() + QSize(0, TITLE_BAR_HEIGHT + StopStrip.HEIGHT))
        panel = self.bench.panels.get(self.slot(page).rpartition("/")[2])
        if panel is None:
            return super().least(page)
        if panel.old:
            # 框架按里面的滚动区量，往往比实际内容窄。旧页面拿出去也要遵守登记的最小宽度。
            return super().least(page).expandedTo(QSize(panel.min_w, 0))
        if panel.float_min:
            return QSize(*panel.float_min)
        wide, box = max(LEAST.width(), panel.min_w), page.layout()
        tall = box.totalMinimumHeightForWidth(wide) if box is not None and box.hasHeightForWidth() else page.minimumSizeHint().height()
        return LEAST.expandedTo(QSize(wide, tall - page.gives + TITLE_BAR_HEIGHT + StopStrip.HEIGHT))

    def spare(self, page) -> int:
        return 0 if isinstance(page, StartPanel) else super().spare(page)

    def _side(self):
        return self.nav

    # ---- 用鼠标拖 ----
    explains = True

    def explain(self) -> None:
        self.shell.say_locked()

    def fills_screen(self) -> bool:
        """主窗口周围没有能放小窗的空地了。最大化的一定没有；自己拉得很大、又只有一块屏幕的也没有。"""
        window, rect = self.window, self.window.frameGeometry()
        return window.isMaximized() or window.isFullScreen() or not any(
            room >= ROOM for area in self.areas() for room in (rect.left() - area.left(), area.right() - rect.right(),
                                                              rect.top() - area.top(), area.bottom() - rect.bottom()))

    def leaves(self, pos, source) -> bool:
        """左栏的页名拖到这里松手，算不算拿出整页。没有外面的时候，拖过左栏、到了页面上就算。"""
        if not self.fills_screen():
            return not self.window.frameGeometry().contains(pos)
        return not self.window.frameGeometry().contains(pos) or self.nav.mapFromGlobal(pos).x() > self.nav.width() + LEAVE

    def not_yet(self) -> str:
        return t("edit.drop_side" if self.fills_screen() else "edit.drop_more")

    def sorts(self, source) -> bool:
        return self.shell.mode.advanced and getattr(source, "key", None) in self.shell.pages.visible()

    def _seat(self, pos, source):
        """在左栏里松手会排在第几个（先把它自己拿走再数）。不能排的那几页、简易里、没在左栏里的是 None。"""
        key, seen = getattr(source, "key", None), self.shell.pages.visible()
        if not self.sorts(source) or not self.nav.rect().contains(self.nav.mapFromGlobal(pos)):
            return None
        items = (self.nav.item(one) for one in seen if one != key)
        return sum(pos.y() > item.mapToGlobal(item.rect().center()).y() for item in items)

    def over_side(self, pos, source) -> bool:
        at = self._seat(pos, source)
        self.nav.show_seat(None if at is None else [one for one in self.shell.pages.visible() if one != source.key], at)
        return at is not None

    def drop_side(self, pos, source) -> bool:
        at = self._seat(pos, source)
        return at is not None and self.shell.pages.place(source.key, at)

    def clear_side(self) -> None:
        self.nav.show_seat(None)

    def more_rows(self, source) -> list:
        key = getattr(source, "key", None)
        return self.shell.pages.menu(key) if key in self.bench.pages else []

    # ---- 自己建的页 ----
    def _from(self, page: str) -> list:
        """从这一页拿出去的：整页的那个，和单拿的几块。"""
        return [out for out in self._outs.values() if isinstance(out.page, PageBench) and out.page.current == page or self.slot(out.page).startswith(f"{page}/")]

    def empty_page(self, page: str) -> bool:
        """从这一页拿出去的都放回来。里面有问题没回答的放不回来，返回 False。"""
        return all([self.dock(out.page) for out in self._from(page)])

    def forget_page(self, page: str) -> None:
        """这一页没有了。拿出去的一定得先回来，里面没答的问题先收掉：留着的话，下面把台面删了，外面剩一个关不掉的空壳。
        小窗只藏着，不销毁：后台画面可能还挂在上面。"""
        for out in self._from(page):
            for dialog in out.frame.dialogs():
                dialog.reject()
            self._dock(out, False)
        whole = self.wholes.pop(page, None)
        if whole is not None:
            for slot in [slot for slot, shell in whole.made.items() if shell.content is not None]:
                self.bench.panel(slot)                      # 连着的后台桌面平时不搬，还留在这个台面里。台面要扔了，只好搬
            self.rehouse()
        for made in (whole, self.notes.pop(page, None)):
            if made is not None:
                made.hide()
                made.deleteLater()
        if OWN.fullmatch(page):
            self.store.spots.pop(f"page:{page}", None)
        for slot in [slot for slot in self.shell.widgets if slot.startswith(f"{page}/")]:
            del self.shell.widgets[slot]

    def rename(self) -> None:
        """有的页改了名：外面的小窗、原处那张说明跟着换。"""
        for out in self._outs.values():
            out.title = self.title(out.page)
            out.frame.rename(out.title)
        for page, note in self.notes.items():
            note.rename(self.shell.page_name(page))

    def home_rect(self, page):
        if isinstance(page, PageBench):
            if self.bench.current != page.current:              # 放回去不翻页，它不会出现在眼前这一页上
                return None
            widget, seen = self.bench, None
        else:
            widget = self.bench.made.get(self.slot(page))
            if widget not in self.bench.shells.values():
                return None
            seen = next((column.rect for column, keys in zip(self.bench.columns, self.bench.shape) if widget.spec.id in keys), None)
        rect = QRect(widget.mapTo(self.window, QPoint(0, 0)), widget.size())
        return rect if seen is None else rect & seen.translated(self.bench.mapTo(self.window, QPoint(0, 0)))

    # ---- 内容该待在哪 ----
    def _holder(self, slot: str):
        """这一块的内容现在该在哪个台面上。自己在外面的是 None。搬不得的（后台桌面正连着），眼下在哪就留在哪，摆法怎么换都不动它。"""
        widget, page = self.shell.widgets.get(slot), slot.rpartition("/")[0]
        if widget is not None and self._own(widget) is not None:
            return None
        if widget is not None and not self.quitting and self.blocked(widget):
            for bench in (self.bench, *self.wholes.values()):
                if (shell := bench.made.get(slot)) is not None and shell.content is not None:
                    return bench
        for out in self._outs.values():
            if isinstance(out.page, PageBench) and (out.page.current == page if page else slot in (out.page.shells or ())):
                return out.page
        return self.bench

    def rehouse(self) -> None:
        house([self.bench, *self.wholes.values()], self._holder)

    def _note(self, page: str):
        """这一整页在外面时，原处摆的那张说明。"""
        out = self._outs.get(f"page:{page}")
        if out is None or not isinstance(out.page, PageBench):
            return None
        if page not in self.notes:
            note = self.notes[page] = Placeholder(out.title)
            note.setParent(self.bench)
            note.back.connect(partial(self.dock, out.page, show=True))
            note.find.connect(partial(self.reveal, out.page))
            name_all(note)
        return self.notes[page]

    # ---- 拿起来、放回去 ----
    def detach(self, page, at=None, *, user: bool = False):
        """同一块最多一个小窗：别的页上那份已经在外面，就把它亮出来。"""
        key = self._key(page)
        if (out := self._outs.get(key)) is not None:
            self.reveal(out.page)
            return out.frame
        self._taking = page
        try:
            with self.history.step() if user else nullcontext():
                frame = super().detach(page, at, user=user)
                if frame is not None:
                    self.store.spot(key).page = page.current if isinstance(page, PageBench) else self.slot(page).rpartition("/")[0] or self.bench.current
        finally:
            self._taking = None
        if frame is not None and user:
            self._offer_undo(page, frame)
        return frame

    def _offer_undo(self, page, frame) -> None:
        """刚拿出来的十秒里，小窗顶上写着「拿出去了　撤销」。缩得很小的「开始跑图」放不下这一条，就不写，「放回去」就在上面。"""
        mark = self.history.steps[-1] if self.history.steps else None

        def undo():
            if self.history.steps and self.history.steps[-1] is mark:
                self.history.undo()
            else:                                   # 又做过别的了，撤销会退错，只把它放回去
                self.dock(page)
        if not (isinstance(page, StartPanel) and page.height() - StopStrip.HEIGHT < SMALL_H):
            frame.stop_strip.offer(undo)
            self.tick()

    def _make_frame(self, key: str, title: str):
        frame = super()._make_frame(key, title)
        self.shell.dress_frame(frame)
        kind, _, id = key.partition(":")
        if kind == "panel" and id in self.bench.panels and (label := self.bench.panels[id].label):
            frame.set_label(Pill(t(f"label.{label}"), LABELS[label]))
        return frame

    @contextmanager
    def _hush(self, page, quiet: bool = True):
        """整页的每一块都不让它听见。小窗里那个台面露面以后照自己的大小摆一次，也算在搬的这一会儿里。"""
        if not isinstance(page, PageBench):
            with super()._hush(page, quiet):
                yield
            return
        with ExitStack() as stack:
            for part in self._parts(page):
                stack.enter_context(_Quiet(part, part.isVisible()))
            yield
            if self._own(page) is not None and page.shape is None:
                page.lay()

    def _lift(self, page, _title: str):
        if isinstance(page, PageBench):
            frame = self._outs[self._key(page)].frame
            page.shape, page.above = None, frame.top.parentWidget()
            if self.bench.current == page.current:
                self.bench.lay()
        else:
            self.rehouse()
        return page

    def _watched(self, out) -> bool:
        if isinstance(out.page, PageBench):
            return self.bench.current == out.page.current
        slot = self.slot(out.page)
        return any(bench.made.get(slot) in bench.shells.values() for bench in (self.bench, *self.wholes.values())
                   if bench is self.bench or self._own(bench) is not None)

    def _lower(self, out, stay: bool) -> None:
        if isinstance(out.page, PageBench):
            page = out.page.current
        else:
            slot = self.slot(out.page)
            page = self.shell.page_of(slot)
            if slot:
                self.bench.panel(slot)                                # 那一页这次还没看过，先给它造个外壳，内容才有地方回，不会留在小窗里
            if "/" in slot:
                self.bench.keep(page, slot.rpartition("/")[2])        # 它原来那一栏已经没了，加到最后一栏最下面
        if stay and not self._watched(out) and page is not None:
            self.shell.go(page)
        elif self.bench.current is not None:
            self.relay()                                              # 它可能是回到哪个整页的小窗里，那边也要重摆
        else:
            self.rehouse()

    def dock(self, page, *, show: bool = False) -> bool:
        """几种放回去的办法结果都一样，主窗口不翻页，所以不看 show。它在整页的小窗里时，「放回这里」就是把那一整页放回来。"""
        if self._own(page) is None and (frame := self.frame_of(page)) is not None:
            page = frame.page
        item, out, now = self._item(self._key(page)), self._own(page), QApplication.focusWidget()
        pressed = out is not None and now is not None and (now is out.frame.back_button or any(
            note.isAncestorOf(now) for bench in self.benches() for note in bench.findChildren(Placeholder)))
        with self.history.step():
            if not super().dock(page):
                return False
        if pressed:
            self._hold(page, item)
        QTimer.singleShot(40, self, partial(self._point_at, page, item))
        return True

    def _hold(self, page, item) -> None:
        """刚按的「放回去」跟着小窗一起没了。键盘停到那一块的「拿出去」上，整页的停到左栏那一项上，接着按得动。不激活窗口，不抢焦点。"""
        slot = self.slot(page)
        shell = self._holder(slot).made.get(slot) if slot else None              # 整页在外面的，那一块在小窗里的台面上
        button = next((one for one in ((shell.corner, shell.out_button) if shell is not None else ()) if one is not None and one.isVisible()), item)
        if button is not None:
            button.setFocus(Qt.FocusReason.OtherFocusReason)

    def _point_at(self, page, item) -> None:
        """放回来以后闪一下，看得见它回到了哪：眼前有就闪那一块，不在眼前就闪左栏上那一页。等的这一会儿窗口可能已经没了、收起来了。"""
        if self.quitting or not isValid(page) or not self.window.isVisible() or self.window.isMinimized() or self.frame_of(page) is not None:
            return
        if item is None and not isinstance(page, PageBench) and (slot := self.slot(page)):
            item = self.nav.item(self.shell.page_of(slot))
        if page.isVisible():
            self.shell.flash(page)
        elif item is not None and isValid(item) and item.isVisible():
            self.shell.flash(item)

    def dock_all(self) -> int:
        with self.history.step():
            return super().dock_all()

    def reveal(self, page) -> None:
        """亮出那个小窗。它在整页的小窗里、那一栏又滚开了的，先滚到看得见。"""
        super().reveal(page)
        for bench in self.benches():
            bench.show_me(page)

    def set_unlocked(self, on: bool) -> None:
        """锁上以后「挪动」、小卡、上面那一条都没了。焦点还在那上面的，先停到「调整界面」上：不管的话 Qt 递给下一个按钮，
        接着按回车，整块就跑出去了，或者换了要跑哪张图。"""
        now = self.window.focusWidget()
        if self.unlocked and not on and now is not None:
            gone = self.strip, self.shell.edit.card, self.shell.drawer, *self.bench.gaps, *(block.head for block in self.bench.shells.values())
            if any(part is now or part.isAncestorOf(now) for part in gone):
                self.lock_button.setFocus()
        super().set_unlocked(on)

    def put_away(self) -> int:
        """换成简易：进阶才有的小窗先收起来，返回收了几个。记录里仍然算开着，换回进阶时 restore() 原样摆出来。不是他调的，不占一步撤销。"""
        with self.history.aside():
            return super().put_away([page for page in self.outside() if not self._fits(page)])

    def forget(self, page) -> None:
        super().forget(page)
        self._names.pop(page, None)
        if isinstance(page, PageBench):
            self.wholes.pop(page.current, None)

    def _tell(self, frame) -> None:
        self.shell.tell(frame)

    def save_soon(self) -> None:
        """停手 0.6 秒以后存盘。"""
        if not self.quitting:
            self._save.start()

    # ---- 撤销、恢复 ----
    def _kept(self) -> None:
        """他调了一下，或者退了一步。刚才说的那句说的是更早的一步：弹着的，点「撤销」会退错；写在调整条上的，和眼前正相反。都收掉。"""
        self.save_soon()
        self.shell.close_edited()
        self.strip.quiet()
        self._refresh()                             # 这一步刚记下，「撤销」马上亮起来，不等下一拍

    def _look(self) -> Look:
        spots = {key: replace(spot, rect=list(spot.rect)) for key, spot in self.store.spots.items()}
        return Look(deepcopy(self.bench.board()), spots, self.bench.current)

    def _put_back(self, was: Look) -> bool | None:
        """整份换回去。小窗只管开没开，位置用最近的，他后来挪过的不会跳回去；恢复默认把位置忘了的，照那时候记的补上。
        该放回来的里面有现在搬不得的，一样都不动，小窗上写着为什么，返回 False。"""
        for key, out in self._outs.items():
            if (key not in was.spots or not was.spots[key].open) and self.blocked(out.page):
                return self.dock(out.page)
        turned = was.board != self.bench.board()
        self.store.boards[self.shell.mode.current] = deepcopy(was.board)
        self.shell.pages.sync()                     # 自己建的页可能多了、少了，先有页，小窗才摆得出来
        for key, spot in was.spots.items():
            now = self.store.spots.get(key)
            self.store.spots[key] = replace(now, open=spot.open) if now is not None and now.rect else spot
        for key in self.store.spots.keys() - was.spots.keys():
            self.store.spots[key].open = False      # 那一步之后才拿出去的。软件后来自己收了的也还写着开着，不改的话又冒出来
        for key, out in list(self._outs.items()):
            if key not in was.spots or not was.spots[key].open:
                self.dock(out.page)
        self.restore()
        if turned and was.page in self.bench.pages:
            self.shell.go(was.page)                 # 退的是别的页上的，带他去看，不然像没反应
        self.relay()

    def relay(self) -> None:
        """摆法换了一份，主窗口和每个整页的小窗都照它重摆。"""
        for bench in self.benches():
            if bench.current is not None:
                bench.lay()

    def reset(self, page: str = "") -> None:
        """恢复默认样子。page：只恢复这一页，小窗不动。不然是现在这种模式的全部：小窗收回来，位置也忘掉。撤销退得回来。"""
        with self.history.step():
            if not page:
                self.dock_all()
                self.store.spots = {key: spot for key, spot in self.store.spots.items() if spot.open or not self._mine(key)}
                board = self.bench.board()
                board.order, board.away = [], []
                board.names = {key: name for key, name in board.names.items() if OWN.fullmatch(key)}
            self.bench.reset(page)
            self.shell.pages.sync()
            self.relay()
        self.save()

    def _mine(self, key: str) -> bool:
        """这条小窗记录归现在这种模式管。进阶才有的那些，在简易里恢复默认时不动。"""
        kind, _, id = key.partition(":")
        spec = (self.bench.pages if kind == "page" else self.bench.panels).get(id)
        return self.shell.mode.advanced or spec is not None and "simple" in spec.modes

    def save(self) -> bool:
        done = super().save()
        if not done and not self.lost and not self.quitting:
            self.lost = True
            self.shell.note("layout_lost", t("edit.lost"), t("edit.lost_line"))
        return done
