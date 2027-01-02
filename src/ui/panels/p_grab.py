"""「小工具」里的「抓眼前这一只」：说清什么时候用、用到哪种卡，点一下先给他看用卡的清单，他点了同意才动手。约定见 docs/spec/capture.md「界面上的按钮」。

真去抓的是作业 capture（src/tasks/capture_hands.py）：找位置、投几张、哪些卡不用，规矩全在那边，这里一样都不改。这里只列清单、换凭证、交代下去，再照它说的写做到哪了。
"""
from __future__ import annotations

from PySide6.QtWidgets import QApplication, QCheckBox, QFrame, QHBoxLayout, QVBoxLayout
from shiboken6 import isValid

from src.kibo import account, capture_plan, consent, servers
from src.kibo.capture_cards import TINTS
from src.ui import actions, hotkeys, look
from src.ui.panels import Text
from src.ui.panels.p_auto import flying, plan
from src.ui.panels.p_home import BigButton
from src.ui.panels.p_set import Line, Setting, choose, find, put, small
from src.ui.panels.p_tools import WIDE
from src.ui.texts import t
from src.ui.ui_state import Button as Press

ERRAND, SPECIAL = "capture", "特殊"      # 不说 SPECIAL，作业就当眼前是只普通的
SETTINGS = capture_plan.CAP, capture_plan.PER_DAY, capture_plan.EACH


class GrabPanel(Setting):
    """一颗大按钮，字跟着换：抓眼前这一只 → 同意，去抓 →（用自己的桌面）先不开始 → 停止。按不动的时候，上面那句写着接下来怎么办。"""

    def __init__(self):
        super().__init__()
        self.listed, self.changed, self.agreed = None, False, None       # listed：摊着的那张清单；changed：看着的时候变过；agreed：(点了头的那一张, 哪个游戏号)
        self.refused, self.gone, self._drawn = "", None, None            # gone：收起来了的那件作业，结果不再写
        self.settled = actions.Settled()
        column = self.roll()
        self.area = self.box.itemAt(0).widget()
        column.parentWidget().setMaximumWidth(WIDE)
        self.last = Text()
        self.what, self.need = Text(t("grab.what")), Text(t("grab.need"), "small", "text2")
        self.cap = choose(TINTS, lambda i: plan().put({capture_plan.CAP: TINTS[i]}, now=True))
        self.cap_line = Line(t("catch.cap"), self.cap, t("catch.cap_note"))
        self.danger, self.agree, self.same = Text(t("box.risk"), "small", "warn"), QCheckBox(t("first.risk_box")), Text(t("box.risk_same"), "note", "text3")
        self.agree.clicked.connect(self._agree)
        self._make_card()
        for widget in (self.last, self.what, self.need, self.cap_line, self.card, self.danger, self.agree, self.same):
            column.addWidget(widget)
        column.addStretch(1)
        self.status, self.go, self.no = Text(face="small"), BigButton(look.BIG_BUTTON_SHORT), small(t("set.no"), self._no)       # 不跟着中间滚：再矮也一直看得见
        self.go.clicked.connect(self._press)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.no)
        row.addWidget(self.go, 1)
        self.box.addWidget(self.status)
        self.box.addLayout(row)
        account.at().join(self.forget)
        self.paint_style()

    def _make_card(self) -> None:
        """用卡的清单。"""
        self.card = QFrame()
        self.card.setObjectName("card")
        box = QVBoxLayout(self.card)
        box.setContentsMargins(*look.CARD_PAD)
        box.setSpacing(6)
        self.fresh, self.told, self.how = Text(t("grab.changed"), "small", "warn"), Text(), Text(face="small", ink="text2")
        for widget in (self.fresh, self.told, self.how):
            box.addWidget(widget)

    def css(self) -> str:
        return super().css() + f"Button#stopNow, Button#bigGo {{border-radius:{look.RADIUS['big']}px;}}"

    def forget(self) -> None:
        """换了游戏号：摊着的清单、点过的头、上一回的结果都是上一个号的。正在抓的照旧写着：作业一开头就会认号。"""
        self._take_back()
        self.listed, self.refused = None, ""
        if (errand := self._errand()) is not None and errand.report is not None:
            self.gone = errand
        if self.isVisible():
            self.sync()

    # ---- 点了以后 ----
    def _press(self) -> None:
        if not self.settled:
            return
        errand = self._errand()
        if errand is not None and errand.report is None:
            self.ask(Press("", "stop_all", tone="stop"))
        elif self._mine():
            self._take_back()
        elif not self._cannot():
            self._yes() if self.listed is not None else self._open()
        self.sync()

    def _open(self) -> None:
        """摊开清单。列不出来的写为什么。上一回的结果收起来。"""
        self.gone, self.changed = self._errand() or self.gone, False         # 早收起来的还是那一件，别又放出来
        self.listed, self.refused = self._offer()
        self.sync()
        self.area.verticalScrollBar().setValue(0)
        if self.listed is not None:
            self.no.setFocus()                                 # 按回车不会误点成同意

    def _no(self) -> None:
        self.listed, self.refused = None, ""
        self.sync()
        self.go.setFocus()

    def _agree(self, on: bool) -> None:
        """只有本人点了才写。"""
        consent.set_risk(find("AIControlTask"), bool(on))
        self.sync()

    def _yes(self) -> None:
        if self._stale():                                      # 离上一拍的这一会儿也可能变了，变了的先给他看
            return
        from src.kibo import guard11
        from src.ui.guard11_ui import permit
        offered = self.listed, account.at().tag
        allowed = permit(self, "catch")
        if not isValid(self):
            return
        if not allowed:
            self.refused = guard11.waiting("catch") or t("guard11.wait")
            return
        # 确认版本的窗口开着时，界面照样会刷新，不能替换过的清单点头。
        if offered != (self.listed, account.at().tag) or self._stale():
            return
        self.agreed, self.listed, self.refused = offered, None, ""
        actions.when_ready(self._begin)                        # 在后台马上动；用自己的桌面，先数 5 秒让人把手拿开

    def _begin(self) -> None:
        """点了头的那一张还算数，才拿凭证，交代下去。没收下的，凭证收回来。"""
        (offer, who), self.agreed = self.agreed or (None, ""), None
        if offer is None or not isValid(self):
            return
        from src.kibo import guard11
        if not guard11.allowed("catch"):
            self.refused = guard11.waiting("catch") or t("guard11.wait")
        elif account.at().tag != who:
            self.refused = t("grab.account")
        elif not (why := self._cannot()):
            now, self.refused = self._offer()
            if now == offer:
                self._hand_over(offer)
            else:
                self.listed, self.changed = now, True
        else:
            self.refused = why
        self.sync()

    def _hand_over(self, offer) -> None:
        ticket, taken = capture_plan.agree(offer), False
        try:
            why = find("AIControlTask").run_errand(ERRAND, ticket=ticket, special=SPECIAL)
            taken = not why
            self.refused = "" if taken else {"risk": t("grab.risk"), "busy": t("grab.other"), "abroad": actions.abroad_words()}.get(why, t("box.not_yet"))
        finally:
            if not taken:
                capture_plan.withdraw(ticket)

    def _mine(self) -> bool:
        """正数着秒的是不是这一块的。全软件就一个倒数，别把跑图的掐掉。"""
        return actions._run.due is not None and actions._run.launch == self._begin

    def _take_back(self) -> None:
        if self._mine():
            actions.cancel_count()
        self.agreed = None

    # ---- 清单 ----
    def _offer(self) -> tuple:
        """照现在的设置、名单、账列一份：(清单, "")。列不出来是 (None, 为什么、接下来怎么办)。"""
        rules, book = capture_plan.rules({key: plan().get(key) for key in SETTINGS}), capture_plan.Book()
        if not (rules.per_day and rules.each):
            return None, t("grab.zero")
        try:
            return capture_plan.offer(t("grab.who"), None, rules, book), ""
        except capture_plan.Refused as error:
            return None, str(error) + t("grab.tomorrow" if self._spent(rules, book) else "grab.reopen")

    @staticmethod
    def _spent(rules, book) -> bool:
        try:
            return capture_plan.faces() is not None and book.used() >= rules.per_day
        except OSError:
            return False

    def _stale(self) -> bool:
        """摊着的时候设置、名单、账变了，换成新的给他看，不能让他照旧的点头。"""
        now, why = self._offer()
        if now == self.listed:
            return False
        self.listed, self.refused, self.changed = now, why, True
        return True

    # ---- 现在怎样 ----
    def _errand(self):
        """最近交代的作业是抓眼前这一只，就是它，做完了也是。收起来了的不算。"""
        errand = getattr(find("AIControlTask"), "errand", None)
        return errand if getattr(errand, "name", "") == ERRAND and errand is not self.gone else None

    def _cannot(self) -> str:
        """现在做不了：写接下来怎么办。做得了是空的。"""
        from ok import og
        from src.kibo.game_launcher import playing
        task, executor, manager = find("AIControlTask"), getattr(og, "executor", None), getattr(og, "device_manager", None)
        if task is None or find() is None or manager is None:
            return t("toast.not_ready")
        if getattr(executor, "exclusive_owner", None) is not None:
            return t("toast.remote")
        if (errand := getattr(task, "errand", None)) is not None and errand.report is None:
            return t("grab.chore", what=errand.title)
        if any(other is not task and (other.enabled or actions.waiting(other)) for other in list(getattr(executor, "onetime_tasks", ()))):
            return t("grab.running" if flying(self.fed) else "grab.other")
        if actions.counting() and not self._mine():
            return t("grab.soon")
        if playing() in servers.NAMES:
            return actions.abroad_words()
        back = self._back_desk()
        if not actions.game_open(manager):
            return t("grab.closed_back" if back else "grab.closed")
        if not back and not hotkeys.usable(getattr(getattr(og, "main_window", None), "run_bar", None), hotkeys.STOP):         # 抓的时候鼠标归软件，点不到「停止」，只剩这个键
            return t("grab.stop_key")
        return "" if consent.risk(task) else t("grab.risk")

    def sync(self) -> None:
        if self.listed is not None:
            self._stale()
        errand, cannot = self._errand(), self._cannot()
        doing = errand is not None and errand.report is None
        count = actions.counting() if self._mine() else 0
        if doing or count:
            self.listed = None
        risk, back = consent.risk(find("AIControlTask")), self._back_desk()
        cap = capture_plan.rules({capture_plan.CAP: plan().get(capture_plan.CAP)}).cap
        shown = self.listed, self.changed, self.refused, cannot, count, risk, back, cap, errand and (errand.said, errand.halt, errand.report)
        if shown != self._drawn:
            at, self._drawn = QApplication.focusWidget(), shown
            self._draw(errand, doing, count, cannot, risk, back, cap)
            if at is not None and self.isAncestorOf(at) and not (at.isVisible() and at.isEnabled()):
                # 键盘正落着的收起来、变灰了。不管的话会跳到标题旁边的「拿出去」上，再按一下回车整块就跑出去了
                next((one for one in (self.go, self.no) if one.isVisible() and one.isEnabled()), self).setFocus()

    @staticmethod
    def _back_desk() -> bool:
        from ok import og
        manager = getattr(og, "device_manager", None)
        return manager is None or manager.uses_child_session() is True

    def _draw(self, errand, doing: bool, count: int, cannot: str, risk: bool, back: bool, cap: int) -> None:
        nod, report = self.listed is not None, None if errand is None else errand.report
        self.last.say(report.text if report is not None else "")
        self.last.dress(ink="good" if report is not None and report.ok else "warn")
        for widget in (self.what, self.need):
            widget.setVisible(not nod)
        put(self.cap, cap)
        self.cap_line.setVisible(not nod and not doing and risk)          # 要他打勾的时候让出地方，不然矮一点那个勾就在底下看不见
        self.card.setVisible(nod)
        self.fresh.setVisible(self.changed)
        if nod:
            self.told.say(self.listed.text())
            self.how.say(t("box.in_back" if back else "box.on_desk"))
        for widget in (self.danger, self.agree, self.same):
            widget.setVisible(not risk)
        put(self.agree, risk)
        self.agree.setEnabled(find("AIControlTask") is not None)
        self.no.setVisible(nod)
        if doing:
            press = Press(t("tray.stop"), "stop_all", tone="stop", on=not errand.halt)
            said = t("start.stopping") if errand.halt else errand.said or t("state.chore.start")
            words, ink = said if errand.halt else t("grab.doing", said=said), "text"
        elif count:
            press, words, ink = Press(t("state.count.main"), "cancel_count", tone="plain"), t("state.count.say", n=count), "text"
        else:
            press = Press(t("grab.yes" if nod else "grab.go"), "grab", on=not cannot)
            words, ink = (cannot, "bad") if cannot else (self.refused, "bad") if self.refused else (t("grab.sure" if nod else "grab.ready"), "text2")
        self.status.say(words)
        self.status.dress(ink=ink)
        self.go.show_press(press)
        self.settled.show((press.text, self.listed))
