"""跑图时人停在原地等着：在等哪一样，等了多久。等满 SAY_S 秒说一句，走起来了再记一笔，好从玩家的日志里认出是哪一种。

只记账、只说话，不碰游戏。话走现有的口子：大地图那条线的飞行状态（首页照着写）和日志。约定见 docs/spec/standstill.md。
"""
from __future__ import annotations

import sys
import time
import traceback
from pathlib import Path
from threading import RLock

SAY_S = 15.
AT_ONCE = "window", "busy"              # 不用等满就说的：窗口不对，他一看就知道软件停了，得马上知道为什么；卡在一步里的，认出来时已经满了
HEAD = "停在原地等："                   # 飞行状态里这样开头的，首页认得是停着（told）
# 每一句都要有：在等什么，软件接下来怎么做，要不要他动手
WHY = {
    "lag": "网络卡，左下角的延迟是 {ms}。降下来就接着跑，最多等一分半。不用你动手。",
    "lost": "小地图认不出人在哪。再认不出，就传送到最近的点接着跑。不用你动手。",
    "frozen": "认出来的位置一直不变。再不变，就传送到最近的点接着跑。不用你动手。",
    "takeoff": "坐骑落了地，还没飞起来。再飞不起来，就换个地方接着跑。不用你动手。",
    "frame": "拿不到游戏画面。有画面了就接着飞。请看一眼游戏是不是卡住了。",
    "level": "正在把镜头放平，电脑慢的话要多试几次，好了就接着飞。不用你动手。",
    "load": "传送还没到。加载慢的话要几分钟，到了就接着跑。不用你动手。",
    "front": "后台桌面里有别的窗口跑到了游戏前面，按键进不去。软件正在请游戏回到最前面，不用你动手。",
    "window": "游戏被最小化了，或者有一截在屏幕外面。请把它放回来，软件自己接着跑。",
    "tier": "正在看、调世界等级，平常半分钟左右，好了就接着做。不用你动手。",
    "deaf": "游戏不理按键。先等一等，再请它重新接一回，好了就接着跑，不行就停下来说清楚。不用你动手。",
    "busy": "这一步做得有点久，还没做完。再过两三分钟还没动静，就自己停下来。不用你动手。",
}
NAMES = {"lag": "网络", "lost": "认位置", "frozen": "位置变化", "takeoff": "起飞", "frame": "画面", "level": "镜头放平", "load": "加载", "front": "游戏回到最前面",
         "window": "游戏窗口", "tier": "世界等级", "deaf": "游戏理按键", "busy": "这一步做完"}       # 写进日志的短名


def told(status: str) -> str:
    """飞行状态里停着的那一句。不是停着的，是空的。"""
    status = str(status or "")
    return status[len(HEAD):] if status.startswith(HEAD) else ""


def where(ident) -> str:
    """那条线程这一刻停在哪几行，从外往里。只写文件名、行号和函数名。"""
    frame = sys._current_frames().get(ident)
    if frame is None:
        return "线程已经没了"
    rows = traceback.extract_stack(frame, limit=None)[-8:]
    return " > ".join(f"{Path(row.filename).name}:{row.lineno} {row.name}" for row in rows)


class Standing:
    """一次站住从头到尾算一回：中间换着等别的，时间接着数。主线程等的每一圈都来说一声；看门狗那条线也会来看（look）。"""

    def __init__(self, say, ended, clock=time.monotonic, still=lambda: True):
        self._say, self._ended, self._clock = say, ended, clock      # say(那一句, 在等什么, 几秒了, 这一回是不是头一次说)；ended(等过哪几样, 一共几秒)
        self._still = still                     # 说过的那一句还挂着没有：中间别处也写飞行状态，会把它盖掉
        self._lock = RLock()
        self.key, self.since, self._fill, self._kinds, self._told, self._shown = "", 0., {}, [], set(), ""

    def wait(self, key, since=None, **fill):
        """since：早就停下了、现在才认出来的，从哪一刻算。"""
        with self._lock:
            if not self._kinds:
                self.since = self._clock() if since is None else since
            if key not in self._kinds:
                self._kinds.append(key)
            self.key, self._fill = key, fill
            self.look()

    def look(self):
        with self._lock:
            waited = self._clock() - self.since
            if not self.key or self._shown == self.key and self._still() or waited < SAY_S and self.key not in AT_ONCE:
                return
            first, self._shown = self.key not in self._told, self.key
            self._told.add(self.key)
            self._say(HEAD + WHY[self.key].format(**self._fill), self.key, waited, first)

    def go(self):
        with self._lock:
            kinds, waited, spoke = self._kinds, self._clock() - self.since, bool(self._told)
            self.key, self._fill, self._kinds, self._told, self._shown = "", {}, [], set(), ""
            if kinds and spoke:
                self._ended(tuple(kinds), waited)
