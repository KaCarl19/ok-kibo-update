"""按北京时间游戏日保存小地图特殊奇波标点。"""
from datetime import datetime
import json
from statistics import median
from copy import deepcopy
from math import hypot, sin, cos, radians
from pathlib import Path
from threading import Lock, RLock
import time
from uuid import uuid4

from apmap.bsm.render import METERS_PER_PIXEL
from apmap.bsm.sweep import sweep_day_key
from src.kibo.records import BEIJING

MERGE_M = 40


class KiboMarks:
    _shared = None
    _shared_lock = Lock()

    @classmethod
    def shared(cls):
        with cls._shared_lock:
            if cls._shared is None:
                cls._shared = cls()
            return cls._shared

    def __init__(self, path=Path("user_data/kibo_marks.json"), clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.lock = RLock()
        self.version = 0
        self.saved = {}
        try:
            self.data = json.loads(self.path.read_text(encoding="utf8"))
            if not isinstance(self.data, dict) or not isinstance(self.data.get("marks"), list):
                raise ValueError("标点存档格式错误")
            self.data.setdefault("deleted", [])
        except (OSError, ValueError):
            self.data = dict(day=self._day(clock()), marks=[], deleted=[])
        self.ensure_day()

    @staticmethod
    def _day(now):
        return sweep_day_key(datetime.fromtimestamp(now, BEIJING))

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf8")
        temp.replace(self.path)

    def ensure_day(self, now=None):
        with self.lock:
            day = self._day(self.clock() if now is None else now)
            if self.data.get("day") == day:
                return False
            self.data = dict(day=day, marks=[], deleted=[])
            self.saved.clear()
            self.version += 1
            self._save()
            return True

    def marks(self, region=None, include_suspect=False):
        """默认只返回已确认的标记；只靠小地图边缘方向推算、从未精确命中的是「疑似」。"""
        with self.lock:
            self.ensure_day()
            return [deepcopy(m) for m in self.data["marks"] if (region is None or m["region"] == region)
                    and (include_suspect or is_confirmed(m))]

    def suspect_count(self, region=None):
        with self.lock:
            self.ensure_day()
            return sum(1 for m in self.data["marks"] if (region is None or m["region"] == region)
                       and not is_confirmed(m))

    def observe(self, region, x, y, edge, now=None, *, source=None, radius=None, ray=None):
        with self.lock:
            now = self.clock() if now is None else now
            self.ensure_day(now)
            def distance(m):
                if region != m["region"]:
                    return float("inf")
                return hypot(m["x"] - x, m["y"] - y) * METERS_PER_PIXEL[region]

            if any(distance(m) <= MERGE_M for m in self.data["deleted"]):
                return None
            mark = min(self.data["marks"], key=distance, default=None)
            source = source or ("小地图边缘方向" if edge else "小地图图标推算")
            radius = radius or (55 if edge else 8)
            changed = True
            if edge and ray and (mark is None or distance(mark) > MERGE_M):
                # 2026-12-08 实测：同一只奇波飞离时图标退到小地图边缘，边缘推算点离精确点约 97 米，
                # 超过 MERGE_M 被当成第二只（主人发现两个标识离得很近）。边缘观测只知道方向：
                # 射线方向上已有标点（横向偏差在精度内、前方 150 米内）就并进去。
                ox, oy, angle = ray
                scale = METERS_PER_PIXEL[region]
                def on_ray(m):
                    if m["region"] != region:
                        return None
                    dx, dy = m["x"] - ox, m["y"] - oy
                    ahead = (dx * sin(angle) - dy * cos(angle)) * scale
                    side = abs(dx * cos(angle) + dy * sin(angle)) * scale
                    return side if 0 < ahead <= 150 and side <= max(15, radius) else None
                hits = [(on_ray(m), m) for m in self.data["marks"]]
                hits = [h for h in hits if h[0] is not None]
                if hits:
                    mark = min(hits, key=lambda h: h[0])[1]
                    mark["hits"] += 1
                    mark["last"] = now
                    return deepcopy(mark)
            if mark is None or distance(mark) > MERGE_M:
                mark = dict(id=uuid4().hex, region=region, x=x, y=y, edge=edge,
                            rays=[ray] if ray else [], best_radius=radius, samples=[[x, y]], sample_radii=[radius], source=source, radius=radius, hits=1, first=now, last=now, precise_hits=int(not edge))
                self.data["marks"].append(mark)
            else:
                prior = mark["x"], mark["y"], mark["edge"], mark.get("source"), mark.get("radius")
                previous_radius = mark.get("best_radius", mark.get("radius", 55 if mark["edge"] else 8))
                if ray:
                    rays = mark.setdefault("rays", [])
                    if not rays or hypot(ray[0]-rays[-1][0], ray[1]-rays[-1][1])*METERS_PER_PIXEL[region] >= 2:
                        rays[:] = (rays+[ray])[-24:]
                        crossing = intersect(rays, METERS_PER_PIXEL[region])
                        if crossing and crossing[2] < radius:
                            x, y, radius = crossing
                            source = "小地图多方位交会"
                if radius <= previous_radius * 1.25 and (mark["edge"] or not edge):
                    mark["best_radius"] = min(previous_radius, radius)
                    samples = mark.get("samples", [[mark["x"], mark["y"]]])
                    qualities = mark.get("sample_radii", [previous_radius]*len(samples))
                    eligible = [(r, point) for r,point in zip(qualities, samples)
                                if r <= mark["best_radius"]*1.25 and not (mark["edge"] and not edge)]
                    # 保留最好的九次观测，同精度优先保留新观测。
                    eligible.insert(0, (radius, [x,y]))
                    best = sorted(eligible, key=lambda sample: sample[0])[:9]
                    mark["sample_radii"] = [r for r,_ in best]
                    samples = [point for _,point in best]
                    mark.update(x=median(p[0] for p in samples), y=median(p[1] for p in samples),
                                samples=samples, edge=edge, source=source, radius=radius)
                mark["precise_hits"] += int(not edge)
                mark["hits"] += 1
                mark["last"] = now
                changed = prior != (mark["x"], mark["y"], mark["edge"], mark.get("source"), mark.get("radius"))
            self.version += 1
            if changed or now - self.saved.get(mark["id"], float("-inf")) >= 2:
                self._save()
                self.saved[mark["id"]] = now
            return deepcopy(mark)

    def delete(self, mark_id):
        with self.lock:
            self.ensure_day()
            for mark in self.data["marks"]:
                if mark["id"] == mark_id:
                    self.data["deleted"].append(mark)
                    self.data["marks"].remove(mark)
                    self.saved.pop(mark_id, None)
                    self.version += 1
                    self._save()
                    return True
            return False


    def restore_deleted(self):
        with self.lock:
            self.ensure_day()
            for m in self.data["deleted"]:
                if "id" not in m:
                    # 旧黑名单仅存坐标，恢复时标明原始时间与精度未知。
                    now = self.clock()
                    m.update(id=uuid4().hex, first=now, last=now, hits=0, precise_hits=0,
                             edge=True, source="旧版删除记录恢复（原精度未知）", restored=True,
                             radius=55, best_radius=55, samples=[[m["x"], m["y"]]])
                self.data["marks"].append(m)
            self.data["deleted"].clear()
            self.version += 1
            self._save()


def intersect(rays, scale):
    # 法向量投影最小二乘，排除近平行、背向和超出扫描球的解。
    if not any(abs(sin(a[2]-b[2])) >= sin(radians(15)) for i,a in enumerate(rays) for b in rays[:i]):
        return None
    xx = xy = yy = bx = by = 0.
    for ox, oy, angle in rays:
        nx, ny = cos(angle), sin(angle)
        d = nx*ox + ny*oy
        xx += nx*nx
        xy += nx*ny
        yy += ny*ny
        bx += nx*d
        by += ny*d
    det = xx*yy-xy*xy
    x, y = (yy*bx-xy*by)/det, (xx*by-xy*bx)/det
    errors = []
    for ox, oy, angle in rays:
        dx, dy = x-ox, y-oy
        if dx*sin(angle)-dy*cos(angle) <= 0 or hypot(dx,dy)*scale > 100:
            return None
        errors.append(abs(dx*cos(angle)+dy*sin(angle))*scale)
    return (x, y, max(8, 2*max(errors))) if max(errors) < 10 else None


def is_confirmed(mark):
    """主人 2026-12-10 实地核对：精确命中过的 7/7 都对，只有边缘推算（precise_hits=0）的 7/7 都不对。
    玩家手动恢复的删除记录视为确认。"""
    return mark.get("precise_hits", 0) > 0 or bool(mark.get("restored"))


def recent_mark(state, store=None):
    if not state.fix:
        return None
    if state.region in METERS_PER_PIXEL and state.x is not None and state.y is not None:
        store = store or KiboMarks.shared()
        now = store.clock()
        nearby = [m for m in store.marks(state.region) if 0 <= now - m["last"] <= 10
                  and hypot(m["x"] - state.x, m["y"] - state.y) * METERS_PER_PIXEL[state.region] <= 150]
        if nearby:
            return max(nearby, key=lambda m: m["last"])
    return None


def record_position(state, fallback_note, store=None):
    mark = recent_mark(state, store)
    if mark:
        return mark["x"], mark["y"], mark.get("source", "小地图图标推算")
    return None, None, fallback_note
