"""「帮我盯着」：你自己玩，软件只看画面，见到特殊奇波就记到地图上。不碰鼠标键盘，所以不用勾风险。

认位置、认奇波、记下来，都是大地图那条线在做，这里只管开、关，和说清楚现在看不看得见。界面线程里用。
另外有一条自己的线（HandTracker），把你走过、飞过的地方也涂成「可能看过」，约定见 docs/spec/swept.md。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging
from threading import Event, Lock, Thread
import time

from src.kibo import account, swept
from src.kibo.map_service import MapService, uses_child_session
from src.kibo.records import BEIJING

logger = logging.getLogger(__name__)
BLIND_S, LOST_S = 3., 30.              # 一两帧没截到、打开菜单看一眼，都不算
NO_PICTURE = ("抓屏失败", "未找到游戏")
MAPS = ("xysg", "fls")                 # 会涂「看过的地方」的两张图
BEAT_S, KEEP_S, WAIT_S = .5, 30., 1.   # 多久取一次位置，多久存一次；交给跑图时最多等它存多久


@dataclass(frozen=True)
class Watching:
    on: bool = False
    since: datetime | None = None      # 北京时间
    why: str = ""                      # 开着却看不成：blind 看不到游戏，lost 认不出你在哪


class HandTracker:
    """自己玩的时候看过哪里。自己一条线程，每半秒取一次定位算出来的位置，记进和跑图同一种账。离地多高不知道，所以只会是「可能看过」。
    跑图的账一登记就让开；没有跑图记录可以重算，所以边记边存。"""

    def __init__(self, clock=time.time):
        self._clock, self._lock, self._over = clock, Lock(), Event()
        self._thread = self._tracker = self._region = self._look = None
        self._kept_at = self._again_at = 0.

    def start(self):
        """在界面线程里叫。"""
        account.at().join(self.back, self.leave)
        self._thread = Thread(target=self._run, name="swept-hand", daemon=True)
        self._thread.start()

    def stop(self, *, wait=False):
        """马上不记了。存盘、让出登记在自己那条线程里做。wait：跑图马上要读同一份存档，或者软件要关了，等它存好，最多一秒。"""
        self._over.set()
        if self._thread is None:
            self._end()
        elif wait:
            self._thread.join(WAIT_S)

    def _run(self):
        try:
            swept.prepare(*MAPS)
            while not self._over.wait(BEAT_S):
                self.tick()
        except Exception:
            logger.exception("自己玩时看过的地方涂不了，别的照常")
        self._end()

    def _end(self):
        """最后存一次。存不下来也要让出登记，不然再开就登记不上了。"""
        tracker = self._tracker
        try:
            self.leave()
        except Exception:
            logger.warning("自己玩时看过的地方，最后几秒没存下来", exc_info=True)
        finally:
            swept.release(tracker)

    def leave(self):
        """存好、丢开这一本：不盯了、要换游戏号、跑图的账来了、地形换过了。还盯着的话，下一眼重新开一本，从存档接着记。
        先存好再放手：没有跑图记录可以重算，存不下来就还拿着，下回接着存。"""
        with self._lock:
            if self._tracker is not None:
                self._tracker.keep()
                swept.release(self._tracker)
                self._tracker = None

    def _put(self, save, now):
        """存一次，返回存下来没有。存不下来的隔一阵再试，不一拍一拍地去撞。"""
        if now < self._again_at:
            return False
        try:
            save()
        except OSError:
            self._again_at = now + KEEP_S
            logger.warning("自己玩时看过的地方没存下来，过一会儿再存", exc_info=True)
            return False
        return True

    def back(self):
        """换完号了。leave 时已经丢开，没有别的要做。"""

    def tick(self):
        if self._over.is_set():
            return
        now = self._clock()
        if self._tracker is not None and (swept.live() is not self._tracker or swept.due()) and not self._put(self.leave, now):
            return                             # 登记已经不是自己的了，不能再往手上这本里记
        keeper = account.kept()
        doubt = keeper is not None and bool(keeper.book.now) and not keeper.sure        # 说不准是哪个号：先不记
        service = MapService.running()
        state = None if service is None or doubt else service.state()
        known = state is not None and state.fix and state.region in MAPS and not getattr(state, "provisional", False)
        with self._lock:
            if known and state.fix_at != self._look and self._ready(state.fix_at):
                self._look, self._region = state.fix_at, state.region
                self._feed(state.fix_at, located_fix=True, x=state.x, y=state.y)
            elif not known and self._tracker is not None:
                self._feed(now, located_fix=False)
            tracker = self._tracker
        if tracker is not None and now - self._kept_at >= KEEP_S:
            self._kept_at = now
            self._put(tracker.keep, now)

    def _ready(self, at):
        """有没有账可记。没有就开一本：正在跑图的话不开。"""
        if self._tracker is None:
            tracker = swept.Tracker(f"{datetime.fromtimestamp(at, BEIJING):%Y%m%d_%H%M%S}-hand", hand=True)
            if not swept.claim(tracker):
                return False
            self._tracker, self._kept_at = tracker, self._clock()
        return True

    def _feed(self, at, **row):
        """写成和跑图记录一样的一行。height_integral 说明不是站在地上：不写的话会当成离地 0 米。"""
        self._tracker.feed(dict(type="flight", t=at - self._tracker.start.timestamp(), region=self._region, height_integral=0., **row))


class Watch:
    def __init__(self, *, clock=time.monotonic, now=lambda: datetime.now(BEIJING), hand=HandTracker):
        self.daily = None              # 大地图页的 daily_marking：游戏在后台桌面时走它，后台断开它会自己停
        self.in_use = lambda: False    # 大地图页是不是正看着：看着就不能替它关掉定位
        self._clock, self._now, self._new_hand = clock, now, hand
        self._since = self._hand = None
        self._ours = False
        self._blind = self._lost = None

    def start(self) -> str:
        """开好了返回空串。busy 正在跑图（跑图时本来就在看），desk 后台桌面没开，failed 没开成。"""
        if self._since is not None:
            return ""
        service = MapService.running()
        if service is not None and service.route_region is not None:
            return "busy"
        if uses_child_session() and self.daily is not None:
            ok, said = self.daily(start=True)
            if not ok:
                return "desk" if "子会话" in said else "failed"
        elif MapService.ensure_running(timeout=0) is None:     # 不等：这里是界面线程，等就是卡住
            return "failed"
        self._ours, self._since = service is None, self._now()
        self._blind = self._lost = None
        self._hand = self._new_hand()
        self._hand.start()
        return ""

    def stop(self, *, handover: bool = False) -> None:
        """不盯了。定位是这里开的才关。handover：马上要开始跑图，留给它接着用，省得重新加载地图。"""
        on, self._since = self._since is not None, None
        hand, self._hand = self._hand, None
        if hand is not None:
            hand.stop(wait=handover)
        service = MapService.running()
        if on and self._ours and service is not None and not handover and not self.in_use():
            service.stop()

    def state(self) -> Watching:
        if self._since is None:
            return Watching()
        service, now = MapService.running(), self._clock()
        located = service is not None and bool(service.state().fix)
        self._blind = None if service is not None and service.status not in NO_PICTURE else self._blind if self._blind is not None else now
        self._lost = None if located else self._lost if self._lost is not None else now
        why = ("blind" if self._blind is not None and now - self._blind >= BLIND_S
               else "lost" if self._lost is not None and now - self._lost >= LOST_S else "")
        return Watching(True, self._since, why)


_shared = Watch()


def shared() -> Watch:
    """整个软件只有一个：首页的开关、状态条、开始跑图说的是同一件事。"""
    return _shared
