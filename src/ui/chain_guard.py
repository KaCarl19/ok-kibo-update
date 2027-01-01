"""挂机单子和「没人看着也能接着做」那几个文件之间接线的一层：跟着单子的样子存盘、叫小程序看着、报平安、说不用看了；软件重新打开时把单子接回来。
约定见 docs/spec/unattended.md。

单子怎么往下走全在 chain_run.Runner，这里只看它的 snapshot()：有东西就存着、看着，空了（做完、他停了、正要关机）就收掉。所以哪里漏叫一声也不会一直错下去，下一拍自己对上。
号被退出来了的：单子上记死，小程序收掉，从此不存、不看、不接，到他自己进了游戏为止。
"""
from __future__ import annotations

from datetime import datetime
import logging
from math import inf
import os
from threading import Thread
import time

from src.kibo import chain_save, guardian, health, kicked
from src.kibo.records import BEIJING
from src.ui import actions, chain_run
from src.ui.texts import t

logger = logging.getLogger(__name__)
BOOT = "chain_boot"                     # 设置里「开机自动打开，接着做挂机单子」存在 prefs 的哪一格。没有就是关
SAVE_S, SAVE_AGAIN_S = 60., 20.         # 样子没变也隔这么久存一份：打了几分钟、几只；没存成的隔这么久再试
AGAIN_S = 30.                           # 小程序没起来的，隔这么久再试
OLD_S = 12 * 3600.                      # 断了这么久的不接，只说一声
HEALTH_S = 600.                         # 隔这么久往日志里写一行内存、硬盘、延迟
WHY = {"late": "chain.closed_late", "kicked": "chain.closed_kicked", "account": "chain.closed_account"}        # 为什么没接着做，要告诉他的几种


def _who() -> str:
    """名单上写着的现在这个号，几位编号，和单子上记的（Runner.who）一样长：刚打开软件时是上回那个，还没在画面上看过。"""
    from src.kibo import account
    return account.at().tag


class Keep:
    """全软件一份，用 keep() 拿。folder、link、who 是测试换的。"""

    def __init__(self, folder=None, link=None, clock=time.monotonic, wall=time.time, who=_who):
        self.folder, self.clock, self.wall, self.who = folder, clock, wall, who
        self._link = link
        self.boot = lambda: False               # 他勾没勾「开机自动打开」，外壳给
        self.boot_said = ""                         # 开机那一条登记成没有，boot_start.arm 给的编号，空的是好的
        self.mine = ""                          # 正存着、看着的是哪张单子
        self.out = False                        # 这张单子碰上号被退出来了
        self._mark, self._asked, self._how = None, None, None      # 上回存的是什么样；上回想存的是什么样；是照什么叫小程序看着的
        self._saved = self._tried = self._wait = -inf
        self._dead = None                       # 做事的那条线程从几时起就没了
        self._healthy = clock()

    @property
    def link(self):
        return self._link or guardian.link()

    @property
    def off(self) -> bool:
        """测试里关着、「没人的时候自己想办法」整个关掉了的：不存、不看、不接。"""
        return not chain_run.TRIES or self.folder is None and bool(os.environ.get(guardian.NEVER))

    # ---- 每一拍 ----
    def look(self, runner, facts=None) -> None:
        """界面那条线程里叫，单子自己那一拍走完以后、按钮点过以后都叫。"""
        if self.off:
            return
        if not runner.goes_on():
            return self._end(runner)
        if (held := kicked.held()) is not None:
            if not self.out or runner.id != self.mine:
                self.out = True
                self._save(runner)
                self.link.kicked(held.kind)     # 单子上记死，小程序收掉
            return
        if self.out:
            if runner.halted() or chain_save.out(self.folder):
                return                          # 他还没自己进过游戏
            logger.info("他自己又进了游戏，单子接着做，重新看着")
            chain_save.clear(self.folder)
            self.out, self._mark, self._tried = False, None, -inf
        mark = runner.mark()
        if (mark != self._mark or self.clock() - self._saved >= SAVE_S) and (mark != self._asked or self.clock() >= self._wait):          # 没存成的别每一拍都来：在界面线程里，卡着停止按钮
            self._mark, self._asked = mark if self._save(runner, quick=not runner.halted()) else None, mark
            self._wait = self.clock() + SAVE_AGAIN_S if self._mark is None else -inf
        if chain_save.out(self.folder):
            return                              # 号以前被退出来过，他刚自己点了开始、还在登录，这时候定的新单子：叫了小程序，它一看到那份记号就把新单子也记死了
        if actions.updating():
            return self.link.updating()         # 由更新程序重开，不插手。没换成的，下面再叫它看着
        self._watch(runner, facts)
        self.link.beat(None if runner.halted() else self._task(), facts is not None and facts.where != "desk" and facts.desk.live)
        if self.clock() - self._healthy >= HEALTH_S:
            self._healthy = self.clock()
            Thread(target=health.note, name="KiboHealth", daemon=True).start()

    def _save(self, runner, quick: bool = False) -> bool:
        self.mine, self._saved = runner.id, self.clock()
        return chain_save.save(runner.snapshot(), runner.who, self.folder, self.wall, quick)

    def _watch(self, runner, facts) -> None:
        how = runner.id, facts is None or facts.where != "desk", self.boot() is True
        if self.link.watching and how == self._how or runner.halted() and not self.link.watching or self.clock() - self._tried < AGAIN_S and how == self._how:
            return                              # 全停了的，等他点了「接着做」再看
        self._tried, self._how = self.clock(), how
        self.link.begin(how[0], back=how[1], boot=how[2])
        self.boot_said = self.link.armed

    def _end(self, runner) -> None:
        """单子没有可接着的了：他停的说停了，别的说做完了，存着的删掉。"""
        if not self.mine:
            return
        self.mine, self._mark, self._how = "", None, None
        if self.out:                            # 记号留着：重开、重启以后也认得
            self.out = False
            return
        how = runner.report.how if runner.report is not None else "stopped"
        self.link.stopped() if how == "stopped" else self.link.over(how)
        chain_save.clear(self.folder)

    def heard(self, runner) -> None:
        """按了停止键，从听键的那条线程里叫：界面卡死的时候，那一下到不了界面，软件会被关掉重开、接着做他叫停的事。
        只告诉小程序不用看了。界面好着的，下一拍照单子的样子对上。"""
        if not self.off and runner.state in chain_run.WORKING:
            self.link.stopped()

    def boot_moved(self) -> None:
        """他动了设置里那个开关。单子正做着的，下一拍就照新的登记或者删掉。"""
        from src.kibo import boot_start
        self.boot_said = "blocked" if not self.off and self.boot() is True and boot_start.blocked() else ""

    # ---- 做事的那条线程 ----
    def _task(self):
        """(还在不在, 几秒没动静了)。没在做事、暂停着的是 None。看的是跑图看门狗那块表：任务线程写日志、走一步都会动它。"""
        from ok import og
        thread = getattr(getattr(og, "executor", None), "thread", None)
        if thread is not None and hasattr(thread, "is_alive") and not thread.is_alive():
            self._dead = self.clock() if self._dead is None else self._dead
            return False, self.clock() - self._dead
        self._dead = None
        task = actions._task()
        watch = getattr(task, "__dict__", {}).get("_stall")
        if watch is None or watch.stopped or watch.paused():
            return None
        return True, max(0., watch.clock() - watch.last)

    # ---- 关掉重开 ----
    def fresh(self, runner, facts, reason: str) -> bool:
        """Runner.restart：整套重开。真就是正在退了。"""
        state = runner.snapshot()
        if self.off or self.out or not state or state["halted"] or kicked.held() is not None or actions.updating():
            return False
        desk = facts is not None and facts.where == "desk"
        return self.link.fresh_start(reason, state, runner.who, (lambda: self._let_go(runner, reason)) if desk else None)

    def _let_go(self, runner, reason: str) -> None:
        """用自己的桌面，手上可能正按着键：先停下、松开，再退。在后台跑的不用，注销那个桌面就都松了。"""
        try:
            actions.stop_all(at_once=True, why=reason)
            runner.ours = actions.stopped_at()  # 这一下是我们叫的。他在这前后按的照样算
            actions.release_keys()
        except Exception:
            logger.exception("退出以前没松开按键")
        self.link.leave_app()

    # ---- 软件刚打开 ----
    def take_up(self, left):
        """外壳起来以后叫一次，left 是 prefs 里的 chain_on。返回 (接着做的 Runner, 断在半路的小结)，两个最多有一个。
        只有带着「接着做」打开的才接：他自己打开软件的，人就在跟前，只说一声上回没做完。"""
        asked = self.link.resume and self.link.watching
        if self.off:
            if asked:
                self.link.over("off")
            return None, None
        if not asked and not isinstance(left, dict):
            return None, None
        saved, made = chain_save.load(self.who() if asked else None, self.folder), None
        age, today = self.wall() - saved.at, lambda: datetime.fromtimestamp(self.wall(), BEIJING)
        why = saved.why or ("late" if not -600 <= age < OLD_S else "" if asked else "his")
        if not why:
            made = chain_run.Runner.resume(saved.state, today(), clock=self.clock, today=today, who=saved.account)
            why = "" if made is not None else "broken"
        if not why:
            logger.info("软件重新打开了，上回的单子接着做第 %d 样：%s", made.i + 1, made.why)
            self.mine = made.id
            return made, None
        logger.info("上回的单子没做完，不接着做：%s", why)
        if asked:
            self.link.over(why)
        elif saved.why in ("", "halted"):
            guardian._boot().disarm()           # 他自己打开的：开机那一条用不着了
        words = t(WHY[why]) if why in WHY and (asked or why == "kicked") else t("chain.closed_special") if saved.state.get("halted") == chain_run.SPECIAL else ""
        report = chain_run.cut_report(saved.state, left, words, f"{datetime.fromtimestamp(saved.at, BEIJING):%Y-%m-%d %H:%M}") if saved.at > 0 and saved.why != "ended" else None
        if why != "kicked":                     # 被退出来的记号留着，到下一张单子
            chain_save.clear(self.folder)
        return None, report


_keep: Keep | None = None


def keep() -> Keep:
    global _keep
    if _keep is None:
        _keep = Keep()
    return _keep
