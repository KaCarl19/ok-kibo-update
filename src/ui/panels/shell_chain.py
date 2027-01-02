"""外壳里管挂机单子的那一半：跟着拍子叫它、存单子和小结、关软件以前问一句、按钮接到哪。约定见 docs/spec/chain.md。

怎么往下走在 src/ui/chain_run.py，怎么画在 p_chain.py。这里不关机：关机只有 power.shut_down，由 Runner 叫。
"""
from __future__ import annotations

from ok import Logger
from PySide6.QtCore import QTimer

from src.kibo import chain, guard_os, list_cards
from src.kibo.capture_plan import Refused
from src.ui import actions, chain_guard, chain_kinds, chain_run
from src.ui.panels import p_stats
from src.ui.panels.p_daily import DailyPanel
from src.ui.panels.p_home import StartPanel
from src.ui.texts import t
from src.ui.ui_state import Alert, Button as Press

logger = Logger.get_logger(__name__)
NOTE = "chain"                         # 要关机的那一条提醒，在 notes 里叫这个
DUE_S = 60.                            # 点了「定下来」、资料还没看完的，最多替他等这么久


class Chained:
    """混进 Shell。"""

    def _begin_chain(self) -> None:
        """打开软件、换语言重建了窗口。正做着的接着做，只换个外壳。"""
        data, self._kept, cut = self.prefs.data, chain_guard.keep(), None
        self._kept.boot = lambda: self.prefs.data.get(chain_guard.BOOT) is True
        if chain_run.runner().state == "idle":
            try:
                made, cut = self._kept.take_up(data.get("chain_on"))
            except Exception as error:                          # 接不上也不能让窗口打不开。没接上的，小程序过几分钟会当卡死：说一声不接了
                logger.error("上回的单子没接上", error)
                made = None
                self._kept.link.over("broken")
            if made is not None:
                chain_run.put(made)
        self._chain = chain_run.runner()
        self.state.for_him = lambda: chain_run.runner().halted() == chain_run.SPECIAL
        self._chain.host, self._chain.restart = self, lambda why: self._kept.fresh(self._chain, self.state.facts, why)
        self._chain.bring_back(data.get("chain_last"), data.get("chain_on"), self, cut)

    def _mind_chain(self) -> None:
        """每一拍叫一次。出了错记一笔，交给它自己收拾：以前单子就停在那里，一晚上白等。别的照常。"""
        try:
            self._chain.beat(self.state.facts)
        except Exception as error:
            if repr(error) != getattr(self, "_chain_odd", ""):
                logger.error("挂机单子出了错", error)
            self._chain_odd = repr(error)
            self._chain.broke(error, self.state.facts)
        if getattr(self, "_chain_due", None) is not None:
            self._mind_due()
        self._keep_chain()
        if self._chain.state in chain_run.LEAVING:
            self.notes[NOTE] = Alert("off", t("chain.off_alert_stuck" if self._chain.end != "done" else "chain.off_alert_timed" if self._chain.on_time else "chain.off_alert_partly" if self._chain.partly else "chain.off_alert"), t("chain.off_alert_line"), (Press(t("chain.stay"), "chain_stay"),))
        else:
            self.notes.pop(NOTE, None)

    def _keep_chain(self) -> None:
        """存盘、报平安。每一拍、点过按钮以后都叫：他点了停止的，当场就告诉看着软件的小程序。"""
        try:
            self._kept.look(self._chain, self.state.facts)
        except Exception as error:
            if repr(error) != getattr(self, "_keep_odd", ""):
                logger.error("单子没存好，或者看着软件的小程序没叫上", error)
            self._keep_odd = repr(error)

    def _chain_key(self) -> None:
        """按了停止键，在听键的那条线程里：不碰界面。"""
        self._kept.heard(self._chain)

    def _chain_now(self):
        return self._chain.look(self.state.facts)

    # ---- 单子要外壳做的 ----
    def chain_tell(self, text: str, go: Press) -> None:
        """电脑右下角弹一句。点了它做 go。"""
        self.on_notice(text, go)

    def chain_keep(self, **values) -> None:
        self.prefs.put(**values)

    def chain_once(self) -> None:
        """做完、停下、取消了：存着的那张单子上关机的两个勾去掉，下回要关得自己再勾。不去掉的话，几天以后随手点一次开始，人不在电脑就关了（2026-12-30 审查）。"""
        saved = self.prefs.data.get("chain")
        if isinstance(saved, dict) and (saved.get("off") or saved.get("off_anyway") or saved.get("until")):
            self.prefs.put(chain={**saved, "off": False, "off_anyway": False, "until": ""})          # 循环到几时也只管那一张：默认只做一遍

    def chain_save(self) -> None:
        """关机以前，还攒在内存里的都写到盘上。软件退出的时候框架也会写，这里先写一遍：关机不一定等它。"""
        from src.kibo.kibo_marks import KiboMarks
        from src.kibo.sweep_store import SweepStore
        for save in (KiboMarks.shared().save, SweepStore.shared().flush, self.host.save):
            try:
                save()
            except Exception as error:
                logger.error("关机以前有一样没存成", error)

    def chain_settled(self) -> bool:
        return p_stats.settled()

    def chain_leave(self) -> None:
        """关机已经交给 Windows 了，软件自己先退：等 Windows 来关窗口的话，会撞上「要不要退出」那一问，把关机拦住。"""
        self.window.tray_quit()

    # ---- 关软件以前 ----
    def _chain_yields(self) -> bool:
        """单子做到一半，Windows 正在关机、重启（半夜自己装更新）：不问，马上退。问了没有人答，还会把重启拦住。单子存着，登录以后接着做。"""
        if not self._chain.on or not guard_os.Os().going_down():
            return False
        self.window.tray_quit()
        return True

    def _chain_holds(self, quits: bool) -> bool:
        """单子还没做完就要关软件：先问一句，自己来办的返回真。quits：真的要退出，不是缩到右下角。"""
        if not quits or not self._chain.on or self._chain.state in (*chain_run.LEAVING, "off") or self._leaving or self.window.exit_event.is_set() or self.now.stop:
            return False                                        # 正做着的，原来那一问写着「停下并退出」，不问两遍
        if self._ask is not None:
            self._unfold()
            return True

        def picked(choice: str) -> None:
            if choice == "other":
                self._chain.cancel()
                self._keep_chain()                              # 当场告诉看着软件的小程序：退的时候卡住了，它会当软件崩了，又打开接着做
                self.quit()

        def ask() -> None:
            if self._ask is None:
                self.open_main()
                self._ask_two(t("chain.close_title"), t("chain.close_note"), t("chain.close_stay"), t("chain.close_go"), picked)
        QTimer.singleShot(0, self, ask)
        return True

    # ---- 按钮 ----
    def _after_chain(self) -> None:
        self.state.tick()
        self._keep_chain()
        self.refresh()

    def _do_see_chain(self, _arg) -> None:
        """首页小字「定时挂机」、点了通知、首页那一块的「看单子」都到这里。简易、进阶都有这一页。"""
        self._lead("chain", 1)

    def _do_say_right(self, _arg) -> None:
        """外服先试过的，请他去「每天刷新」说做对了没有。点过「先不说」的也再摆出来：是他自己点过来的，不能到了那里什么都没有。"""
        if isinstance(block := self._lead("daily", 1), DailyPanel):
            block.ask_again()

    def _do_chain_set(self, arg) -> None:
        """定下来，或者现在就开始。差什么那一页自己写着，这里再查一遍：离上一拍的这一会儿可能变了。
        arg 是单子；选了自动抓、看过清单点了同意的是 (单子, 那份清单)。只差资料还没看完的先记着，看完自己定（_mind_due）：以前那一下就白点了。"""
        plan, listed = arg if isinstance(arg, tuple) else (arg, None)
        self._chain_due = None
        from src.ui.guard11_ui import permit
        features = (("farm",) if any(item.kind == chain.HUNT for item in plan.items) else ()) + (("catch",) if listed else ())
        if not permit(self.window, "lists", *features):
            from src.kibo import guard11
            self.toast(guard11.waiting("lists", *features) or t("guard11.wait"), "warning")
            return
        if short := self._set_chain(plan, listed):
            if all(one.key == "wait" for one in short):
                self._chain_due = plan, listed, self._chain.clock() + DUE_S, self._kept_plan()
                self.toast(t("chain.due"))
            else:
                self.toast(short[0].words, "warning")
        self._after_chain()

    def _set_chain(self, plan, listed) -> tuple:
        """差什么就返回差什么。清单这一刻再列一遍，和他看到的不一样就不算，请他重看：头只按他看到的给。"""
        if listed is not None and (now := self._relist(plan, listed)) != listed:
            return chain_kinds.Trouble("cards", list_cards.SWAPPED if now is not None and listed.who and now.who != listed.who else t("cards.changed")),
        return self._chain.begin(plan, self.state.facts, self, listed)

    @staticmethod
    def _relist(plan, listed):
        try:
            return chain_kinds.cards_list(plan, listed.list)
        except Refused:
            return None

    def _kept_plan(self):
        """存着的那张单子。没存过是 None。"""
        saved = self.prefs.data.get("chain")
        return chain.Plan.of(saved, chain_kinds.known()) if isinstance(saved, dict) else None

    def _mind_due(self) -> None:
        """点过「定下来」、等资料看完的那一张：看完了自己定；看出来去不了的说为什么。等着的时候他又改了单子、开了别的，就不算。
        存着的那张拿他点的那一刻的来比，一格都不放过：点了「同意」又改成「只记位置」的，就是不要抓了。"""
        due = plan, listed, until, before = self._chain_due
        self._chain_due = None
        if self._chain.on or before is None or self._kept_plan() != before:
            return
        short = self._set_chain(plan, listed)
        if short and all(one.key == "wait" for one in short) and self._chain.clock() < until:
            self._chain_due = due
        elif short:
            self.toast(short[0].words, "warning")
        else:
            self._after_chain()

    def _do_chain_no_cards(self, _arg) -> None:
        """「先别抓了」：整张单子点过的头收回，马上算数，正瞄着的也不投。单子照做，只记位置。"""
        self._chain.hands_off()
        self._after_chain()

    def _do_chain_confirm_version(self, jobs) -> None:
        from src.ui.guard11_ui import permit
        if self._chain.can_confirm():
            permit(self.window, *jobs)
            self._after_chain()

    def _do_chain_cancel(self, _arg) -> None:
        self._chain.cancel()
        if actions.closing_hunt():
            self._game_up()                                     # 用自己的桌面收尾要切回游戏，和点停止一样
        self._after_chain()

    def _do_chain_skip(self, _arg) -> None:
        self._chain.skip()
        if actions.closing_hunt():
            self._game_up()
        self._after_chain()

    def _do_chain_go_on(self, _arg) -> None:
        if self._chain.state in ("stuck", "retry"):
            from src.kibo import guard11
            from src.ui.guard11_ui import permit
            jobs = {job for _, job in self._chain.version_jobs()}
            if jobs and not guard11.agreed(guard11.current()):
                permit(self.window, *sorted(jobs))          # 他说不用的也接着做：打奇波跳过，别的照做，抓的只记位置
        self._chain.go_on()
        self._after_chain()

    def _do_chain_stay(self, _arg) -> None:
        """别关机。通知、提醒条、首页那一块上都是它。"""
        self._chain.keep_on()
        self._after_chain()

    def _do_chain_ok(self, _arg) -> None:
        self._chain.ok()
        self._after_chain()

    def _do_chain_tested(self, _arg) -> None:
        """有人跑坏过要先问的、要他自己对的三样：和点「开始跑图」以前问的是同一块，答完回到单子那一页，不开始。"""
        if isinstance(self.start, StartPanel):
            self._show_tested(Press("", "see_chain", "own"))
