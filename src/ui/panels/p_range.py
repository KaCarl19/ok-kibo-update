"""「游戏扫一次能看多远」那几行：改数、照它排路线、说大约要飞几分钟，看着像变大了的提示一句。放在「路线和高度」里，约定见 docs/spec/scan-range.md。

改了马上存，路线在后台现排，排好说一声几分钟。正在跑图时不给改：账本、路线都是开跑那一刻定的。
"""
from __future__ import annotations

import logging
import math
from threading import Lock, Thread

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QVBoxLayout, QWidget

from src.kibo import range_watch, scan_auto, scan_range, swept, sweep_plan
from src.kibo.place_text import MAPS
from src.ui.panels import Text
from src.ui.panels.p_set import Line, small
from src.ui.texts import t

logger = logging.getLogger(__name__)
WAIT_MS = 900                           # 数字停下来不动这么久，才去排路线：按着加号一路加上去的，不用每一步都排
STEP = 10


class Planner:
    """后台排路线。同时只有一条线在排，排到一半又改了的，排完手上这张图就去排新的。
    results 是排好的 {图: Kept，没排成是 None}，of 是照什么排的：(几米, 哪几张图, 离地几米)。hush：开始跑图了，手上这张排完就停，不和飞行抢电脑。"""

    def __init__(self):
        self._lock, self._next, self.busy, self.hush, self.results, self.of = Lock(), None, False, False, {}, None

    def want(self, regions, clearance):
        with self._lock:
            self._next, self.results, self.of = (tuple(regions), float(clearance)), {}, None
            if self.busy:
                return
            self.busy = True
        Thread(target=self._run, name="range-plan", daemon=True).start()

    def show(self, results, of):
        """以前排好存着的，直接拿来说。"""
        with self._lock:
            if not self.busy:
                self.results, self.of = results, of

    def _run(self):
        while True:
            with self._lock:
                job, self._next = self._next, None
                if job is None:
                    self.busy = False
                    return
            metres, found = scan_range.metres(), {}
            for region in job[0]:
                if self._next is None and not self.hush and sweep_plan.wanted():
                    found[region] = self._one(region, job[1])
            with self._lock:
                if self._next is None and metres == scan_range.metres() and len(found) == len(job[0]):
                    self.results, self.of = found, (metres, *job)

    @staticmethod
    def _one(region, clearance):
        from src.ui.line_layer import _in_turn
        try:
            with _in_turn():                                # 后台算的时候不许收垃圾，见 line_layer
                return sweep_plan.make(region, clearance)
        except Exception:
            logger.warning("照扫描范围排路线出错", exc_info=True)
            return None


_planner = Planner()


class RangeLine(QWidget):
    """number、show_number 是 p_auto 那两个。maps() 给要跑的图，clearance() 给离地几米：都照「路线和高度」现在设的。"""

    def __init__(self, number, show_number, maps, clearance):
        super().__init__()
        self.maps, self.clearance, self._show = maps, clearance, show_number
        self._hint, self._saved, self._flying, self._whole, self._seen = None, True, False, True, None
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(6)
        self.box = number(round(scan_range.metres()), scan_range.LOW_M, scan_range.HIGH_M, STEP, lambda n: self._set(int(n)))
        self.line = Line(t("range.name"), self.box, t("range.note", n=scan_range.game()))
        self.back = small(t("range.back", n=scan_range.game()), lambda: self._set(None))
        self._was = scan_range.metres()
        self.warn, self.said = Text(face="small", ink="warn"), Text(face="small", ink="text2")
        self.grew, self.agree = Text(face="small", ink="warn"), small("", lambda: self._hint and self._set(self._hint[2]))
        for widget in (self.line, self.warn, self.said, self.back, self.grew, self.agree):
            column.addWidget(widget)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(WAIT_MS)
        self.timer.timeout.connect(self._plan)

    def _set(self, metres: int | None) -> None:
        metres = None if metres == scan_range.game() else metres
        if self._flying or metres == scan_range.chosen():
            return
        self._saved = scan_range.choose(metres)
        swept.renew()                                       # 「看过的地方」下次照新的数算；正有账在记的，等它记完
        self.timer.start()
        self.sync(self._flying, self._whole)

    def _plan(self) -> None:
        if sweep_plan.wanted() and self._whole and not self._flying:
            _planner.want(self.maps(), self.clearance())
        self.sync(self._flying, self._whole)

    def _asked(self):
        """现在的设置要排的是哪一套，和 Planner.of 比。"""
        return scan_range.metres(), tuple(self.maps()), float(self.clearance())

    def look(self) -> None:
        """翻到这一页的时候看一次：最近几趟有没有看到更远的。"""
        ours = scan_auto.AUTO and (scan_range.chosen() is None or scan_auto.exact())          # 软件自己会跟上，或者这一版查过准数：不用劝他改
        self._hint, self._seen = None if ours else range_watch.hint(), None

    def _find(self) -> None:
        """要的那一套排过没有，排过就拿来说。要的没变、没新排过就不再读盘。"""
        asked = self._asked()
        if self._seen == (asked, sweep_plan.made()) or _planner.busy or not sweep_plan.wanted():
            return
        self._seen = asked, sweep_plan.made()
        if _planner.of != asked or None in _planner.results.values():
            kept = {region: sweep_plan.current(region) for region in asked[1]}
            if kept and all(one is not None and one.clearance == asked[2] for one in kept.values()):
                _planner.show(kept, asked)

    def sync(self, flying: bool, whole: bool) -> None:
        """flying：正在跑图。whole：飞的是「默认路线」、又贴着地面飞，别的飞法不照它排。"""
        self._flying, self._whole = flying, whole
        _planner.hush = flying
        if whole:
            self._find()
        now, game = round(scan_range.metres()), scan_range.game()
        if now != self._was:                                # 他没动，是自动跟上了游戏的新范围：路线也要照着重排
            self._was = now
            if not self.timer.isActive():
                swept.renew()
                self.timer.start()
        self.back.setText(t("range.back", n=game))
        self._show(self.box, now)
        self.line.tell(t("range.wait") if flying else t("range.note", n=game), works=not flying)
        self.warn.say(t("range.unsaved") if not self._saved else t("range.more", n=game) if now > game else "")
        self.said.say(self._told(now) if whole and sweep_plan.wanted() else "")
        self.back.setVisible(now != game and not flying)
        hint = self._hint if self._hint is not None and self._hint[2] > now else None
        self.grew.say(t("range.grew", times=hint[0], far=hint[1], n=now) if hint else "")
        if hint:
            self.agree.setText(t("range.agree", n=hint[2]))
        self.agree.setVisible(hint is not None and not flying)

    def _told(self, now: int) -> str:
        if _planner.busy or self.timer.isActive():
            return t("range.plan", n=now)
        if _planner.of != self._asked() or not _planner.results:
            return t("range.later")
        kept = [one for one in _planner.results.values() if one is not None]
        failed = [MAPS[region] for region, one in _planner.results.items() if one is None]
        blind = sum(len(one.missed) for one in kept)
        return "".join((*(t("range.planned", map=MAPS[one.region], n=max(1, math.ceil(one.minutes)), parts=len(one.files)) for one in kept),
                        t("range.blind", n=blind) if blind else "", t("range.failed", maps="、".join(failed)) if failed else ""))
