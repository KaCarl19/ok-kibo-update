"""「帮我盯着」：你自己玩，软件只看画面，见到特殊奇波就记到地图上。不碰鼠标键盘，所以不用勾风险。

认位置、认奇波、记下来，都是大地图那条线在做，这里只管开、关，和说清楚现在看不看得见。界面线程里用。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import time

from src.kibo.map_service import MapService, uses_child_session
from src.kibo.records import BEIJING

BLIND_S, LOST_S = 3., 30.              # 一两帧没截到、打开菜单看一眼，都不算
NO_PICTURE = ("抓屏失败", "未找到游戏")


@dataclass(frozen=True)
class Watching:
    on: bool = False
    since: datetime | None = None      # 北京时间
    why: str = ""                      # 开着却看不成：blind 看不到游戏，lost 认不出你在哪


class Watch:
    def __init__(self, *, clock=time.monotonic, now=lambda: datetime.now(BEIJING)):
        self.daily = None              # 大地图页的 daily_marking：游戏在后台桌面时走它，后台断开它会自己停
        self.in_use = lambda: False    # 大地图页是不是正看着：看着就不能替它关掉定位
        self._clock, self._now = clock, now
        self._since = None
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
        return ""

    def stop(self, *, handover: bool = False) -> None:
        """不盯了。定位是这里开的才关。handover：马上要开始跑图，留给它接着用，省得重新加载地图。"""
        on, self._since = self._since is not None, None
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
