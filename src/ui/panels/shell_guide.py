"""外壳里管新手引导的那一半：清单什么时候出、哪件做到了，每页那一小条，帮助页上「带我去」「再看一遍」。

这里没有一处开始、停止、改设置、打勾：按钮只翻页、收起来。小条和清单自己露面的时候不动焦点，不把窗口弹到前面。
"""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices

from src.ui import newbie
from src.ui.panels.p_help import GuidePanel, MorePanel, TroublePanel
from src.ui.panels.p_tip import PageTip
from src.ui.texts import t

PAGES = {"watch": "home", "goto": "map"}                       # 「还能做什么」里的功能 → 哪一页，不写的就是同名的那一页
README = "https://github.com/KaCarl19/ok-kibo#出了问题怎么说"
SEEN_H = 200                                                   # 「还能做什么」露出这么高，才算看到了
TIMES = 2                                                      # 没点「知道了」的，自己出过这么多次也不再出


class Guide:
    """混进 Shell。"""

    def _make_tip(self) -> PageTip:
        self.tip, self._tip_page = PageTip(), None
        self.tip.closed.connect(lambda: self._do_ok_tip(None))
        self.strip.how.clicked.connect(lambda: self._do_ask_tip(None))
        return self.tip

    def _begin_guide(self) -> None:
        """老用户、新用户只定这一次。装上这一版以后才头一次跑图的，一直算新用户。"""
        if not isinstance(self.prefs.data.get("newbie"), dict):
            self.prefs.put(newbie=newbie.first(self.state.index.ran_before))
        self._undo.append(lambda: setattr(newbie, "shown", False))
        kept = self._newbie()
        newbie.shown = kept["list"] and kept["begun"]

    def _newbie(self) -> dict:
        return newbie.read(self.prefs.data, self.state.index.ran_before)

    def _keep_newbie(self, **changes) -> None:
        old = self.prefs.data.get("newbie")
        self.prefs.put(newbie={**(old if isinstance(old, dict) else {}), **self._newbie(), **changes})

    # ---- 清单 ----
    def _finds_now(self) -> tuple:
        """找到过的每一只怎样了，见 newbie.items。以前的只问有没有。"""
        today = tuple(one.caught for one in self._today()[0] if not one.wrong)
        return today or (("old",) if self._old or any(run.found for run in self.state.index.recent(10 ** 6)) else ())

    def _guide_items(self) -> tuple:
        return newbie.items(self.state.facts, newbie.done(self._newbie()), self._finds_now()) if newbie.shown else ()

    def _mind_guide(self) -> None:
        """跟着拍子看：清单该不该露面、哪件做到了。"""
        facts, kept = self.state.facts, self._newbie()
        if facts is None:
            return
        self._show_tip()                                       # 换了在哪里跑，反复打奇波那句跟着换；整页拿出去了，收起来
        if not kept["list"]:
            return
        if not kept["begun"]:
            if not newbie.begins(facts):
                return
            self._keep_newbie(begun=True)
            with self.host.history.aside():
                self._put_list(True)
        elif "newbie" in self.bench.board().hid.get("home", ()) and not self.host.unlocked:
            self._drop_list()                                  # 他在「调整界面」里自己收起来的，也是不用了
            return
        before = newbie.done(kept)
        more = self.widgets.get("help/more")
        seen = isinstance(more, MorePanel) and more.isVisible() and more.visibleRegion().boundingRect().height() >= SEEN_H
        got = newbie.learned(facts, before, self.state.index.recent(10 ** 6), self._finds_now(), self.bench.current, self.window.isActiveWindow(), seen)
        if got != before:
            self._keep_newbie(got=[*kept["got"], *(one for one in newbie.IDS if one in got - before)])
        if got >= set(newbie.IDS):
            self._drop_list()
            self.toast(t("guide.done_note"))

    def _put_list(self, on: bool) -> None:
        """首页上摆出来，或者拿掉。他动过首页摆法的，加到最后一栏最下面；它在外面的小窗里也一起收。"""
        newbie.shown = on
        if on:
            for board in self.host.store.boards.values():          # 简易、进阶各有一份摆法。只改眼前的，换过去看到它收着，又当成不要了
                if "newbie" in board.hid.get("home", ()):
                    board.hid["home"] = [one for one in board.hid["home"] if one != "newbie"]
                    if not board.hid["home"]:
                        del board.hid["home"]
                self.bench.keep("home", "newbie", board)
            self.host.save_soon()
        else:
            self.host.put_away()
        self.host.relay()
        if on:
            self.host.restore()

    def _drop_list(self) -> None:
        self._keep_newbie(list=False)
        self._put_list(False)

    def _do_guide_go(self, id: str) -> None:
        if id == "more":
            self._do_see_block("more")
            return
        if id == "mark" and (one := next((one for one in self._today()[0] if not one.wrong and not one.over), None)) is not None:
            self._find = one.id
        self._do_open_page("found")

    def _do_guide_off(self, _arg) -> None:
        self._drop_list()
        self.toast(t("guide.hid"))

    def _do_guide_on(self, _arg) -> None:
        """「再看新手清单」：回首页看它。四件都做过的，从头再来一遍。"""
        got = [] if newbie.done(kept := self._newbie()) >= set(newbie.IDS) else kept["got"]
        self._keep_newbie(list=True, begun=True, got=got)
        with self.host.history.step():
            self._put_list(True)
        self._do_see_block("newbie")

    # ---- 每页一小条 ----
    def _tip_here(self):
        """眼前这一页的那一条。整页拿出去了的，主窗口里没有。"""
        page = self.host.current()[0]
        if page is None or self.host.is_out(page):
            return None
        tip = newbie.tip(self.bench.current, self.state.facts)
        if tip and self.bench.current == "hunt":
            retry = getattr(self.widgets.get("hunt"), "retry", None)
            # 后台读完才知道有没有资料。跟着单子上的按钮换说法，收起单子或正在打时不指向藏起来的按钮。
            if retry is not None and retry.isVisible():
                return replace(tip, words=t("tip.hunt_missing" if retry.isEnabled() else "set.data_hunting"))
        return tip

    def _show_tip(self) -> None:
        """翻了页、换了摆法。小条只在翻到这一页的那一刻自己出来，不在他看着的时候冒出来把按钮顶走。"""
        if not self.window.isVisible():
            return
        tip, page = self._tip_here(), self.bench.current
        self.strip.how.setVisible(tip is not None)
        if page == self._tip_page:
            if self.tip.shown is not None:
                self.tip.show_tip(tip)
            return
        self._tip_page, key, seen = page, f"tip_{page}", self._seen()
        times = seen.get(key) if type(seen.get(key)) is int else 0
        mine = tip is not None and tip.first and self._newbie()["tips"] and seen.get(key) is not True and times < TIMES
        if mine:
            self.prefs.put(seen={**seen, key: times + 1})
        self._hush_tip(tip if mine else None)

    def _hush_tip(self, tip) -> None:
        now = self.window.focusWidget()
        held = now is not None and self.tip.isAncestorOf(now)
        self.tip.show_tip(tip)
        if tip is None and held and self.strip.how.isVisible():
            self.strip.how.setFocus()

    def _do_ask_tip(self, _arg) -> None:
        """「这页怎么用」：点一下出来，再点收起。"""
        self.tip.show_tip(self._tip_here() if self.tip.shown is None else None)

    def _do_ok_tip(self, _arg) -> None:
        self.prefs.put(seen={**self._seen(), f"tip_{self.bench.current}": True})
        self._hush_tip(None)

    # ---- 帮助页带他去 ----
    def _do_open_page(self, id: str) -> None:
        """「带我去」，只翻页。在进阶里的，先换成进阶：按钮旁边写着。"""
        page = PAGES.get(id, id)
        if page not in self.bench.pages:
            self.toast(t("toast.not_ready"), "warning")
            return
        if not self.mode.advanced and "simple" not in self.bench.pages[page].modes:
            self.mode.choose("advanced")
        if id == "watch":
            self._do_see_block("watch")
            return
        self._come()
        self._nav_pressed(page)

    def _do_see_guide(self, page: str) -> None:
        """「新手引导」翻到哪一页：GuidePanel.PAGES 里的编号。"""
        if isinstance(block := self._lead("guide", 1), GuidePanel):
            block.open_at(page)

    def _do_see_readme(self, _arg) -> None:
        if not QDesktopServices.openUrl(QUrl(README)):
            self.toast(t("toast.no_browser", url=README), "warning")

    def _packed(self, packed, words: str, page: str) -> None:
        """首页上打的包打好了，翻到写着怎么发给作者的那张卡。这时他多半看着刚打开的文件夹：只翻页，不把窗口弹到前面；已经翻去别处、跑起来了的不翻。"""
        self.toast(t("help.pack_done") + packed.less, "success")
        if self.bench.current != page or self.now.stop:
            return
        self.go("help")
        if isinstance(block := self.widgets.get("help/trouble"), TroublePanel) and block.isVisible():
            block.sent(packed, words)
            self.bench.show_me(block)
