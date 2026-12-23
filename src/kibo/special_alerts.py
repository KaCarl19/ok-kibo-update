"""单次定位会话的只读提醒。UI 线程在定位开始后首次 poll 前调用 SpecialAlerts.attach(service)。
每次 service.poll() 后读 view()。按钮捕获当时的 Banner，调用 locate(banner, i) 或 acknowledge(banner)。
attach 返回 None 或 view().stopped 时撤下按钮，重连后显式重新挂载。
pause_requested 只请求暂停后续界面流程。标点数不是个体数，不恢复任务、不写记录或覆盖。
"""
from dataclasses import dataclass, field
from math import dist
from time import perf_counter

from apmap.bsm.special_kibo import REARM
from src.kibo.kibo_marks import KiboMarks, METERS_PER_PIXEL, RECENT_STEP_M, is_confirmed
from src.kibo.map_service import FIX_STALE_SECONDS, NOTICE_SECONDS


@dataclass(frozen=True)
class Banner:
    text: str
    session_marks: int
    review: object | None = field(default=None, repr=False)
    places: tuple = field(default=(), repr=False)  # 本拍可查看的标点键，绝不按名称匹配
    stopped: bool = False
    version: int | None = field(default=None, repr=False)
    scanned: int = field(default=0, init=False)
    executable: bool = field(default=False, init=False)

    @property
    def pause_requested(self):
        return self.stopped or self.review is not None


def _number(n):
    return type(n) in (int, float) and -1e20 < n < 1e20


def _running(s):
    w = s.worker
    return (w is not None and not s.restart_requested and s._pending_locator_reset is None
            and type(s.generation) is int and s.generation > 0
            and not any(flag.is_set() for flag in (getattr(w, "stop", None), getattr(w, "failed", None)) if flag)
            and getattr(w, "special_kibo_enabled", True) and not getattr(w, "special_kibo_failed", False))


def _precise(m):
    return (type(m.get("precise_hits")) is int and m["precise_hits"] > 0
            and m.get("edge") is False and m.get("verified_frames") is True
            and not m.get("review") and is_confirmed(m)
            and all(_number(m.get(k)) and 0 <= m[k] < 8192 for k in ("x", "y")))


def _evidence(obs, mark, stamp, wall):
    """仅接受本次 observe 的直接返回。边缘合并到旧星标时仍是边缘提示。"""
    if type(obs) not in (list, tuple) or len(obs) < 4 or type(obs[0]) is not str:
        return None, "位置待核", None
    region, x, y, edge = obs[:4]
    key = None
    if (type(mark) is dict and region in METERS_PER_PIXEL and mark.get("region") == region
            and type(mark.get("id")) is str and mark["id"] and mark["id"] == mark["id"].strip()
            and _number(mark.get("last"))
            and _number(wall) and 0 < mark["last"] <= wall <= mark["last"] + FIX_STALE_SECONDS
            and KiboMarks._day(mark["last"]) == KiboMarks._day(wall)):
        key = region, mark["id"]
    if edge is True and len(obs) == 8:
        return key, "仅边缘方向", None
    if (edge is not False or len(obs) != 9 or not _number(obs[8]) or obs[8] != stamp
            or not key or not _precise(mark) or not all(_number(v) and 0 <= v < 8192 for v in (x, y))):
        return key, "位置待核", None
    return key, "", (x, y)


class SpecialAlerts:
    @classmethod
    def attach(cls, service, *, clock=perf_counter):
        lock = getattr(service, "_lock", None)
        if lock is None or not hasattr(service, "special_alerts"):
            return None
        with lock:
            if service.special_alerts is not None and not isinstance(service.special_alerts, cls):
                return None
            if not service._check_day():
                return None
            current = service.special_alerts
            if current is not None and current._current():
                return current
            if not _running(service):
                return None
            service.special_alerts = cls(service, clock)
            return service.special_alerts

    def __init__(self, service, clock):
        self._svc, self._clock = service, clock
        self._worker, self._day, self._generation = service.worker, service._day, service.generation
        self._thread = getattr(service.worker, "thread", None)
        self._now = self._stamp = clock()
        # Qt 先挂提醒再排空队列。换日首拍可能已经拍完，仍须通过同日、同代与帧龄核验。
        if KiboMarks._day(service.clock() - FIX_STALE_SECONDS) != self._day:
            self._stamp = -float("inf")
        self._last, self._peaks, self._shown = {}, {}, set()
        self._review, self._places, self._text = None, {}, ""
        self._pending = set()
        self._version = None

    def stop(self):
        if self._svc.special_alerts is self:
            self._svc.special_alerts = None
        self._worker = self._thread = self._review = None
        self._places.clear()
        self._pending.clear()
        self._last.clear()
        self._peaks.clear()
        self._shown.clear()

    def _current(self):
        s, now = self._svc, self._clock()
        if (s.special_alerts is not self or s.worker is not self._worker or not _running(s)
                or getattr(s.worker, "thread", None) is not self._thread
                or s.generation != self._generation or s._day != self._day
                or KiboMarks._day(s.clock()) != self._day
                or not _number(now) or now < self._now):
            self.stop()
            return False
        self._now = now
        return True

    def changed_region(self):
        self._last.clear()
        self._peaks.clear()
        self._places.clear()
        if self._review:
            self._text = "区域已切换，原提示待查看"

    def receive(self, generation, stamp, pairs, alerted):
        """仅由 MapService 在锁内同步调用。每拍一次，不发广播，不缓存原始事件。"""
        if (type(generation) is not int or generation != self._generation or not self._current()
                or not _number(stamp) or stamp <= self._stamp or not 0 <= self._now - stamp <= FIX_STALE_SECONDS
                or not pairs and alerted is not True):
            return
        wall = self._svc.clock()
        if KiboMarks._day(wall - (self._now - stamp)) != self._day:
            return
        self._stamp = stamp
        current, owners, signals = {}, {}, set()
        for obs, mark in pairs:
            key, reason, xy = _evidence(obs, mark, stamp, wall)
            if reason:
                signals.add((reason, key))
                if key and reason != "仅边缘方向":
                    current[key] = None
                continue
            match = xy, mark["x"], mark["y"], mark["last"]
            # 同一峰不能归两个编号，同一编号也不能同时归两个峰。
            owner = owners.setdefault((key[0], xy), key)
            if owner != key or current.get(key, match) != match:
                current[owner] = current[key] = None
                signals.add(("位置待核", owner))
                signals.add(("位置待核", key))
            else:
                current[key] = match
        if not pairs:
            signals.add(("尚无可信位置", None))
        links = {}
        for key, result in current.items():
            if result is None:
                continue
            xy, x, y, last = result
            prior = self._peaks.get(key, xy)
            self._peaks[key] = xy
            if max(dist(prior, xy), dist((x, y), xy)) * METERS_PER_PIXEL[key[0]] > RECENT_STEP_M + 1e-9:
                signals.add(("附近信号有变化", key))
            else:
                links[key] = x, y, last
        self._places = links
        self._version = self._svc.marks_version if links else None
        # 允许本拍先于 frame 到达。此处只验存档，展示时再验当前地图。
        for key in links.keys() - self._matching():
            del links[key]
            signals.add(("位置待核", key))
        signals.update(("", key) for key in links)
        self._shown.update(links)
        if any(k not in self._last or stamp - self._last[k] >= REARM for k in signals):
            self._review = object()
        self._last.update(dict.fromkeys(signals, stamp))
        labels = {reason for reason, _ in signals if reason}
        if self._review:
            self._pending.update(labels)
        if links:
            labels.add(f"本拍确认标点 {len(links)} 处")
        self._text = " · ".join(sorted(labels))

    def _matching(self):
        if not self._places:
            return set()
        store = self._svc.kibo_marks
        with store.lock:
            if store.data["day"] != self._day or store.version != self._version:
                return set()
            valid = {}
            for m in store.data["marks"]:
                key = m.get("region"), m.get("id")
                if key in self._places:
                    valid[key] = (key not in valid and _precise(m)
                                  and (m["x"], m["y"], m.get("last")) == self._places[key])
            return {k for k in valid if valid[k]}

    def view(self):
        if not self._current():
            return Banner("提醒已停止", len(self._shown), stopped=True)
        if not self._review:
            return Banner("", len(self._shown))
        if self._now - self._stamp >= NOTICE_SECONDS:
            text, places = "上次提示已过时", ()
        else:
            places = tuple(sorted(k for k in self._matching() if self._svc.region in (None, k[0])))
            text = self._text if len(places) == len(self._places) else "标点已变化，请重新核对"
        earlier = sorted(label for label in self._pending if label not in text)
        if earlier:
            text += " · 此前" + "、".join(earlier)
        return Banner("特殊提示待查看 · " + text, len(self._shown), self._review, places,
                      version=self._version if places else None)

    def acknowledge(self, displayed):
        if type(displayed) is Banner and displayed.review is not None and displayed.review is self.view().review:
            self._review = None
            self._pending.clear()
            return True
        return False

    def locate(self, displayed, index=0):
        """仅玩家主动查看时返回 (区域, 地图中心)。不可把位置写入消息或日志。"""
        with self._svc._lock:
            active = self.view()
            if (type(displayed) is not Banner or not active.review or displayed.review is not active.review
                    or displayed.places != active.places or displayed.version != active.version
                    or type(index) is not int or not 0 <= index < len(active.places)):
                return None
            key = active.places[index]
            return key[0], self._places[key][:2]
