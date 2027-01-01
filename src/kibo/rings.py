"""特殊奇波提醒：60 秒里不为同一只再响一次，可是冒出来的另一只照样响。约定见 docs/spec/special-kibo.md「响不响」。

地图进程（apmap/bsm/special_kibo.py 的 SpecialKiboMonitor）不知道看到的是哪一只，冷却是一锅算的：刚响过一只，一分钟里再看到别的都不响。
玩家 2026-12-30：新芽山谷有三次没提醒，有两次就是这样。哪一眼是哪一只，要到标点那里（KiboMarks）才分得出，所以响不响最后在这里定。
"""
from __future__ import annotations

from math import cos, hypot, inf, sin

from src.kibo.kibo_marks import FLOATS, METERS_PER_PIXEL, SCREEN_SEEN, is_confirmed

REARM_S, TWICE_S = 60., 3.              # 隔这么久没再看见，才算又来一次；只看到方向的，这么近的两眼才算看见了。和地图进程那边一样
GUESS_M = 60.                           # 响的时候只看到方向的，多远是猜的，差三十来米，人又走了几步：后来在这么近看到的就是它
STEP_M, SIDE_M, FAR_M, RIM_M, TWIN_M = 30., 35., 150., 43., 20.       # 看准过的那只会走动，一只有时候还画成两个图标：离它这么近的就是它；只看到方向的，方向线从它旁边这么近过（人离它不到 FAR_M）也是它。人离它不到 RIM_M，它走几步方向就全变了，也先当是它。两个图标一个在小地图里、一个贴在边上，边上那个离它不到 TWIN_M，还是一只


class Rings:
    def __init__(self):
        self.blind = -inf                      # 没看出在哪就响了的那一声，是几时
        self.told, self.glimpsed = {}, {}      # 响过的：编号 → (最后看见, 标点)；只看到方向、还没响的：编号 → 上一眼
        self.floated = set()                   # 照画面上的浮标响过的编号

    def lost(self) -> None:
        """换了图、重新认位置：地图进程的冷却从头算，后面看到的不会是没定出位置的那一声。响过的那几只照旧记着。"""
        self.blind = -inf

    def ring(self, marks, sure, stamp: float, alerted: bool) -> bool:
        """这一拍响不响。marks 是这一拍每个图标算到了哪条标点上：说过看错了的是 None，还没认出是哪个号的没有编号；一个图标都没定出位置就是空的。source 是这一眼怎么看到的。
        sure 是其中近处看准的。alerted：地图进程说要响。"""
        self.told = {name: was for name, was in self.told.items() if 0. <= stamp - was[0] < REARM_S}
        self.glimpsed = {name: at for name, at in self.glimpsed.items() if 0. <= stamp - at <= TWICE_S}
        named, nameless = [mark for mark in marks if mark and mark.get("id")], [mark for mark in marks if mark and not mark.get("id")]
        waiting = 0. <= stamp - self.blind < REARM_S
        if not named:
            if alerted and (nameless or not marks) or waiting and nameless:       # 说过看错了的那一处又亮了，不算没看出在哪：不能拿它去挡后面真的那只
                self.blind = stamp
            return alerted
        if not (seen := [mark for mark in named if mark.get("source") not in FLOATS]):       # 只有画面上的浮标：一只只响一回，近处看准过的那颗星（float_at）不响。专门去看、算看到了的，不等地图进程的冷却：那是别的一只占着的
            new = [mark for mark in named if (alerted or mark["source"] == SCREEN_SEEN and self._same(mark, ()) is None) and not mark.get("float_at") and mark["id"] not in self.floated]
            for mark in new:
                self._keep(mark, stamp)
                self.floated.add(mark["id"])
            return bool(new)
        near, here = {mark["id"] for mark in sure if mark}, {name for mark in named for name in (mark["id"], mark.get("same_as")) if name}
        if waiting:                                                               # 刚才那一声就是它
            self._keep(next((mark for mark in seen if mark["id"] in near), seen[0]), stamp)
        self.blind, new = -inf, False
        for mark in seen:
            if (name := self._same(mark, here)) is not None:
                self.told[name] = stamp, mark if name == mark["id"] else self.told[name][1]
                continue
            before, self.glimpsed[mark["id"]] = self.glimpsed.get(mark["id"]), stamp
            if alerted or mark["id"] in near or before is not None and stamp > before:
                self._keep(mark, stamp)
                new = True
        return new

    def _keep(self, mark, stamp: float) -> None:
        self.told[mark["id"]] = stamp, mark
        self.glimpsed.pop(mark["id"], None)

    def _same(self, mark, here) -> str | None:
        """它是响过的哪一只（编号），都不是就是 None。here：这一拍里有哪几条。每一拍重新问，不记着：先前当是同一只的，后来看出是另一只，就响。"""
        for name in (mark["id"], mark.get("same_as")):
            if name in self.told:
                return name
        for name, (_seen, old) in self.told.items():
            if old["region"] != mark["region"]:
                continue
            scale = METERS_PER_PIXEL[mark["region"]]
            gap, both = hypot(old["x"] - mark["x"], old["y"] - mark["y"]) * scale, is_confirmed(old) and is_confirmed(mark)
            if both:
                if gap <= STEP_M:
                    return name
            elif name in here:                 # 一拍里两个图标，它又不在跟前：是两只
                if is_confirmed(old) and self._beside(old, (mark.get("rays") or [None])[-1], scale):
                    return name
            elif not is_confirmed(old):
                if gap <= GUESS_M:
                    return name
            elif self._towards(old, (mark.get("rays") or [None])[-1], scale):
                return name
        return None

    @staticmethod
    def _beside(old, ray, scale) -> bool:
        """ray 那个贴在小地图边上的图标，画在 old 旁边。"""
        return ray is not None and hypot((ray[0] - old["x"]) * scale + RIM_M * sin(ray[2]), (ray[1] - old["y"]) * scale - RIM_M * cos(ray[2])) <= TWIN_M

    @staticmethod
    def _towards(old, ray, scale) -> bool:
        """人在 ray 那里、朝那个方向看，会不会还是 old 那一只。"""
        if ray is None:
            return False
        dx, dy, angle = (old["x"] - ray[0]) * scale, (old["y"] - ray[1]) * scale, ray[2]
        return hypot(dx, dy) <= RIM_M or 0. < dx * sin(angle) - dy * cos(angle) <= FAR_M and abs(dx * cos(angle) + dy * sin(angle)) <= SIDE_M
