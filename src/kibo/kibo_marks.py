"""按北京时间游戏日保存小地图特殊奇波标点。

标点的 x、y 永远是认出来的原始坐标；对到了哪个刷新点、准坐标、可能是哪几种奇波在 snap 里。约定见 docs/spec/special-kibo.md。
"""
from collections import deque
from datetime import date, datetime
import json
import logging
from statistics import median
from copy import deepcopy
from math import floor, hypot, inf, sin, cos, radians, isclose
from pathlib import Path
from threading import Lock, RLock
import time
from uuid import uuid4

from apmap.bsm.fsutil import replace as replace_file
from apmap.bsm.kibo_screen import SCREEN_ONLY
from apmap.bsm.render import METERS_PER_PIXEL
from apmap.bsm.sweep import sweep_day_key
from src.kibo import no_go
from src.kibo.records import BEIJING

logger = logging.getLogger(__name__)
MERGE_M = 40
LEGACY_PAIR_M = 25
# 只在小于近邻间距一半的范围内沿用刚见过的目标。不可把 40 米归档半径当作跟踪半径。
RECENT_STEP_M = 5
RECENT_SECONDS = 3
CROSSED, CROSSED_M = "小地图多方位交会", 12      # 只看到过方向、但几条方向线交得这么准的，也去对刷新点
AGAIN_S = 10             # 隔了这么久才又看到（或又飞近），算新的一次
PASS_M, PASS_S, PASS_GAP_S = 60, 3, 1.5           # 从多近飞过、看了多久都没再看到，就说多半看错了；两拍隔太久从头数
LIKELY = 10              # 没近处看准过的，看到过这么多眼才算像真的。只闪过一两眼的几乎都是看错（12-22 那天 8 条）
LINES = 4                # 眼数不够，但有这么多条方向线交得准、又正好落在一个刷新点上，也算
METRED, MEASURED = "画面测距＋小地图", 2             # 小地图边上的方向和画面上的米数对得上。站在空气墙里看到这么多眼，就算看准了：里面飞不近
OVER = ("caught", "gone", "away")                 # 不在了的几种：抓到了、它跑了、他去了没有
RIM_M, SIDE_M = 30, 15    # 图标夹在小地图边上，说明它在 43 米开外（留一点余地）；已经知道在哪的那只，方向线从它旁边多远以内过才算是它
SIGHT_M = 115            # 图标最远画到 100 米，留一点位置误差：再远的星，方向线指着它也不是它
TOGETHER = 3             # 离得比 MERGE_M 近的两条，同一拍里各认出过一个图标、有这么多拍，才是两只；没有的多半是同一只走开了
STRAY_M = 60             # 只看准过一眼、离哪个刷新点都太远的，这么近有一颗对得上的星，就是它。12-25 那颗假星离真的 40 来米
HELD = 4096              # 还没认准是哪个游戏号的时候，最多攒这么多眼。每秒最多八眼，够攒好几分钟


def review_legacy(marks):
    """旧档没有逐帧时间和同屏关系。只把弱证据降为待复核，保留原始 ID 和所有观测。"""
    candidates = [m for m in marks if not m.get("verified_frames") and not m.get("restored")
                  and not m.get("edge") and m.get("source") == "小地图图标推算"
                  and m.get("precise_hits", 0) and "first" in m and "last" in m]
    for m in candidates:
        if (m["precise_hits"] <= 3 and not m.get("rays")
                and m["last"] - m["first"] > 3):
            m["review"] = "历史零散命中"
            continue
        # 旧逻辑会先选最近的边缘推算点，再将它提升成第二颗星。仅折叠时间有
        # 交集、均有边缘历史且命中次数明显悬殊的旧候选，保留重新分辨的机会。
        for other in candidates:
            if (other is m or other["region"] != m["region"] or not other.get("rays")
                    or not m.get("rays") or other["precise_hits"] < 4*m["precise_hits"]
                    or min(other["last"], m["last"]) <= max(other["first"], m["first"])):
                continue
            if hypot(m["x"]-other["x"], m["y"]-other["y"])*METERS_PER_PIXEL[m["region"]] <= LEGACY_PAIR_M:
                m["review"] = "历史近邻待复核"
                break


class KiboMarks:
    snapper = None               # 把坐标对到刷新点的函数，和 snap.fix 一样；没有就不对
    _shared = None
    _shared_lock = Lock()

    @classmethod
    def shared(cls):
        with cls._shared_lock:
            if cls._shared is None:
                from src.kibo import snap
                cls._shared = cls(snapper=snap.fix)
            return cls._shared

    def __init__(self, path=Path("user_data/kibo_marks.json"), clock=time.time, snapper=None):
        self.path = Path(path)
        self.clock = clock
        self.snapper = snapper
        self.lock = RLock()
        self.version = 0
        self._held = None            # 还没认准现在是哪个游戏号：看到的先攒在这里
        self._read()

    def _read(self):
        self.saved = {}
        self._frame = None
        self._claimed = set()
        self._recent_precise = {}
        try:
            self.data = json.loads(self.path.read_text(encoding="utf8"))
            if not isinstance(self.data, dict) or not isinstance(self.data.get("marks"), list):
                raise ValueError("标点存档格式错误")
            self.data.setdefault("deleted", [])
            self._loaded_day = True
        except (OSError, ValueError):
            self.data = dict(day=self._day(self.clock()), marks=[], deleted=[])
            self._loaded_day = False
        for mark in (*self.data["marks"], *(m for m in self.data["deleted"] if "id" in m)):       # 很早的版本没写几时看到的：当很久以前。缺着的话，谁拿它算「多久没见了」谁就出错
            mark.setdefault("last", mark.get("first", 0))
        self.ensure_day()
        review_legacy(self.data["marks"])
        for mark in self.data["marks"]:       # 旧档没有刷新点，读进来时补上
            self._place(mark)

    # ---- 换游戏号，见 account.py ----
    def save(self):
        """换号之前，把还没写进磁盘的存下来。"""
        with self.lock:
            self._save()

    def reload(self):
        """换了游戏号，存档已经是另一个号的了，重新读。"""
        with self.lock:
            self._read()
            self.version += 1

    def hold(self):
        """说不准现在是哪个号：看到的先攒着，不记进存档。"""
        with self.lock:
            if self._held is None:
                self._held = deque(maxlen=HELD)

    def release(self) -> list:
        """认准了：攒着的照当时看到的时刻补记。返回其中够写进长期记录的（is_sure），那边也要补。"""
        with self.lock:
            held, self._held = self._held or (), None
            seen = [self.observe(*sight, **more) for sight, more in held]
            return list({mark["id"]: mark for mark in seen if mark and is_sure(mark)}.values())

    @staticmethod
    def _day(now: float) -> str:
        # 与寻踪按同一整秒换日，避免 04:00 前的最后一拍提前清空标记。
        return sweep_day_key(datetime.fromtimestamp(floor(now), BEIJING))

    @staticmethod
    def _older(day, previous):
        """只比较有效游戏日。损坏的旧日期不能阻止恢复。"""
        if not isinstance(previous, str) or day >= previous:
            return False
        try:
            return date.fromisoformat(day) < date.fromisoformat(previous)
        except ValueError:
            return False

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf8")
        try:
            replace_file(temp, self.path)
        except PermissionError:             # 内存里还在，下次存的时候一起写进去；抛出去会连累正在收的那一拍定位
            logger.warning("今天的特殊奇波标记没存下来，文件被别的程序占着，下次再存")

    def ensure_day(self, now=None):
        with self.lock:
            day = self._day(self.clock() if now is None else now)
            previous = self.data.get("day")
            if previous == day:
                return False
            # 新建且未落盘的空目录尚无有效日数据。已保存的空目录也要防止回拨。
            if self._older(day, previous) and (self.version or getattr(self, "_loaded_day", True)):
                return False
            self.data = dict(day=day, marks=[], deleted=[])
            self.saved.clear()
            self._claimed.clear()
            self._recent_precise.clear()
            self._frame = None
            self.version += 1
            self._save()
            return True

    def marks(self, region=None, include_suspect=False):
        """默认只返回已确认的标记；只靠小地图边缘方向推算、从未精确命中的是「疑似」。"""
        with self.lock:
            self.ensure_day()
            return [deepcopy(m) for m in self.data["marks"] if (region is None or m["region"] == region)
                    and not m.get("doubt") and not m.get("same_as") and (include_suspect or is_confirmed(m))]

    def latest(self, mark_id, seconds=RECENT_SECONDS):
        """这几秒里小地图上近处看准的图标在哪（底图坐标，没对刷新点的原样）：它会走开，标记写的是它住的地方。没有是 None。"""
        with self.lock:
            at = self._recent_precise.get(mark_id)
            return at[1:] if at is not None and 0 <= self.clock() - at[0] <= seconds else None

    def likely(self, region=None):
        """没近处看准过、但像真的（is_likely）。地图上写「可能还有」，跑图最后专程飞过去看一眼。
        同一只会同时画出两个图标，也会自己走开十来米，所以和一颗星、和另一条分不开的（_apart），只算一只。"""
        found = self.marks(region, include_suspect=True)
        kept = [m for m in found if is_confirmed(m)]
        sure = len(kept)
        for mark in filter(is_likely, found):
            if all(_apart(mark, other) for other in kept):
                kept.append(mark)
        return kept[sure:]

    def same(self):
        """算到别的一颗头上的那几条：{它的编号: 那一颗}。"""
        with self.lock:
            self.ensure_day()
            stars = {m["id"]: m for m in self.data["marks"]}
            return {m["id"]: deepcopy(stars[m["same_as"]]) for m in self.data["marks"] if m.get("same_as") in stars}

    def suspect_count(self, region=None):
        with self.lock:
            self.ensure_day()
            return sum(1 for m in self.data["marks"] if (region is None or m["region"] == region)
                       and not m.get("doubt") and not is_confirmed(m))

    def doubted(self, region=None):
        """多半看错了的：不显示、不计数，原因在 doubt 里，restore 能找回来。"""
        with self.lock:
            self.ensure_day()
            return [deepcopy(m) for m in self.data["marks"] if m.get("doubt") and (region is None or m["region"] == region)]

    def recheck(self, passes):
        """拿飞过的轨迹核对只在边上看到过的那些，返回新认定看错了几条。passes 见 judge。"""
        passes = [list(flight) for flight in passes]
        with self.lock:
            self.ensure_day()
            found = [(m, why) for m in self.data["marks"] if not m.get("doubt") and (why := judge(m, passes))]
            for m, why in found:
                m["doubt"] = why
            if found:
                self.version += 1
                self._save()
            return len(found)

    def _place(self, mark):
        """对到刷新点，再看哪几条是同一只。"""
        if self.snapper is None:
            return
        crossed = mark.get("source") == CROSSED and mark.get("radius", 55) <= CROSSED_M
        if is_confirmed(mark) and mark.get("precise_hits") or crossed:
            got = self.snapper(mark["region"], [*mark.get("arrivals", ()), (mark["x"], mark["y"])])
            if got.get("id") or not (mark.get("snap") or {}).get("id"):      # 已经对上的，不因为它走动几步就撤回
                mark["snap"] = got
        self._pair()

    def _pair(self):
        """同一个点上有两条的是同一只（同一只有时会同时画出两个图标），只算最早看到的那条。
        只看准过一眼、离哪个刷新点都太远的，旁边有一颗对得上的，也是同一只。"""
        first = {}
        for m in sorted(self.data["marks"], key=lambda m: m.get("first", 0)):
            m.pop("same_as", None)
            point = m["region"], (m.get("snap") or {}).get("id")
            if point[1] and is_confirmed(m) and first.setdefault(point, m["id"]) != m["id"]:
                m["same_as"] = first[point]
        stars = [m for m in self.data["marks"] if is_confirmed(m) and (m.get("snap") or {}).get("id") and not m.get("same_as")]
        for m in filter(_stray, self.data["marks"]):
            near = [(away, one["id"]) for one in stars if (away := _gap_m(m, one)) <= STRAY_M and _together(m, one) < TOGETHER and not _gone_before(one, m)]
            if near:
                m["same_as"] = min(near)[1]

    def _priority(self, mark, x, y, distance, now, edge, frame_key):
        # 归档坐标是多帧中位数，移动时有滞后。只用本次会话的精确帧延续短轨迹。
        previous = self._recent_precise.get(mark["id"])
        if not edge and frame_key is not None and previous and is_confirmed(mark):
            t, px, py = previous
            step = hypot(px - x, py - y) * METERS_PER_PIXEL[mark["region"]]
            # 地图像素换算恰好 5 米时可能有浮点舍入误差。
            within_step = step <= RECENT_STEP_M or isclose(step, RECENT_STEP_M, rel_tol=0., abs_tol=1e-9)
            if 0 <= now - t <= RECENT_SECONDS and within_step:
                return (0, step, distance)
        # 飞到「可能还有」跟前，看到的就是它：不能先算给旁边的星，那样星会被拖过来，这一只就没了
        known = edge or is_confirmed(mark) or distance <= SIDE_M and self._separate(mark)
        return (1 if known else 2, distance, 0)

    def _separate(self, mark):
        """「可能还有」的一条，而且不是旁边哪颗星走开了留下的。"""
        return is_likely(mark) and all(_apart(mark, m) for m in self.data["marks"] if is_confirmed(m) and not m.get("same_as"))

    def _claim(self, mark):
        """这一拍认出的图标算到它头上。同一拍里先认了别的，就是同时看到了两只，记一笔。"""
        for other in self._claimed - {mark["id"]}:
            together = mark.setdefault("together", {})
            together[other] = together.get(other, 0) + 1
        if self._claimed - {mark["id"]}:
            self._pair()
        self._claimed.add(mark["id"])

    def next_sighting(self, sightings, frame_key):
        """同帧先处理有短轨迹或最近旧点的峰，每次认领后重算剩余匹配。"""
        with self.lock:
            now = self.clock()
            self.ensure_day(now)

            def rank(i):
                region, x, y, edge = sightings[i][:4]
                best = (3, 0, 0)
                for mark in self.data["marks"]:
                    if mark["region"] != region or (self._frame == frame_key and mark["id"] in self._claimed):
                        continue
                    distance = hypot(mark["x"] - x, mark["y"] - y) * METERS_PER_PIXEL[region]
                    if distance <= MERGE_M:
                        best = min(best, self._priority(mark, x, y, distance, now, edge, frame_key))
                # 等距时只稳定顺序，不能从分数推断身份。
                return best, x, y

            return min(range(len(sightings)), key=rank)

    def next_edge(self, sightings, frame_key):
        """一拍里有几个方向：指着已经知道在哪的那只的先认，再看离哪条标记最准。"""
        with self.lock:
            def rank(i):
                region, x, y, _edge, _score, source, _radius, ray = (*sightings[i][:8], None, None, None)[:8]
                here = no_go.pocket(region, *ray[:2]) if ray else 0
                free = [m for m in self.data["marks"] if m["region"] == region and not (self._frame == frame_key and m["id"] in self._claimed)] if ray else []
                known = [side for m in free if (side := _at_star(m, x, y, source, ray, here)) is not None]
                sides = [side for m in free if (side := _on_way(m, ray, SIDE_M, here)) is not None]
                return not known, min(known or sides, default=inf), i
            return min(range(len(sightings)), key=rank)

    def observe(self, region, x, y, edge, now=None, *, source=None, radius=None, ray=None,
                frame_key=None):
        with self.lock:
            # 显式 now 是观测时刻，不能用一条迟到的观测倒拨或提前切换整个文件。
            wall = self.clock()
            now = wall if now is None else now
            if type(now) not in (int, float) or now < 0:
                return None
            if self._held is not None:
                self._held.append(((region, x, y, edge, now), dict(source=source, radius=radius, ray=ray, frame_key=frame_key)))
                return dict(id="", region=region, x=x, y=y, edge=edge, first=now, last=now, hits=1, precise_hits=0, review="还没认准是哪个游戏号")
            self.ensure_day(wall)
            try:
                day = self._day(now)
            except (OSError, OverflowError, ValueError):
                return None
            if day != self.data["day"] or self._day(wall) != day:
                return None
            here = no_go.pocket(region, ray[0], ray[1]) if edge and ray else 0       # 人在哪一块空气墙里看的
            measured = bool(here) and source == METRED
            if measured:
                radius = min(radius or CROSSED_M, CROSSED_M)                          # 人站在地上，高低差得不多，米数就是离它多远
            elif here:
                x, y = no_go.within(region, ray[:2], (x, y))                          # 多远是猜的，别猜到墙外面去

            def counted(m):
                if source == SCREEN_ONLY:
                    m["onscreen"] = m.get("onscreen", 0) + 1
                if here:
                    m["inside"] = m.get("inside", 0) + 1
                if measured:
                    m["measured"] = m.get("measured", 0) + 1

            def distance(m):
                if region != m["region"]:
                    return float("inf")
                return hypot(m["x"] - x, m["y"] - y) * METERS_PER_PIXEL[region]

            if any(distance(m) <= MERGE_M for m in self.data["deleted"]):
                return None
            if self._frame != frame_key:
                self._frame = frame_key
                self._claimed.clear()
                self._recent_precise = {k: v for k, v in self._recent_precise.items()
                                        if 0 <= now - v[0] <= RECENT_SECONDS}
            # 同一拍里的两个图标是两只，不能都算到一条上。没给 frame_key 的不知道是不是同一拍，不分
            free = [m for m in self.data["marks"] if m["id"] not in self._claimed]
            if edge and ray and not here:       # 知道在哪的那只，方向对不上就不是它：是它后面、旁边的另一只。空气墙里不这么分：位置也是远远量的，它走开几米方向就差出去了，会多出一颗星
                free = [m for m in free if not _placed(m) or m["region"] == region and _on_way(m, ray, SIDE_M) is not None]
            eligible_marks = [m for m in free if distance(m) <= MERGE_M]
            # 先延续已确认的移动目标；不能让更近的边缘候选抢走它的下一次精确观测。
            def priority(m):
                return self._priority(m, x, y, distance(m), now, edge, frame_key)

            mark = min(eligible_marks, key=priority, default=None)
            star = None
            if edge and ray:        # 多远是猜的，差几十米；方向准得多。先看它指着哪颗星，再看猜的地方旁边有什么
                stars = [(side, m["id"], m) for m in free if m["region"] == region and (side := _at_star(m, x, y, source, ray, here)) is not None]
                star = min(stars)[2] if stars else None
                mark = star or mark
            if source == SCREEN_ONLY and mark is not None and is_confirmed(mark):
                # 抓、打都用 last 判断它还在不在。远远看到浮标不能续这个时间。
                mark["float_at"] = now
                return deepcopy(mark)
            observed = now, x, y
            source = source or ("小地图边缘方向" if edge else "小地图图标推算")
            radius = radius or (55 if edge else 8)
            changed = True
            if edge and ray and (mark is None or distance(mark) > MERGE_M):      # star 就在猜的地方旁边的，照平常往下走
                # 2026-12-08 实测：同一只奇波飞离时图标退到小地图边缘，边缘推算点离精确点约 97 米，
                # 超过 MERGE_M 被当成第二只（主人发现两个标识离得很近）。边缘观测只知道方向：
                # 射线方向上已有标点（横向偏差在精度内、前方 150 米内）就并进去。
                hits = [(_on_way(m, ray, radius, here), m) for m in free if m["region"] == region and not m.get("doubt")]
                hits = [(0, star)] if star else [h for h in hits if h[0] is not None]
                if hits:
                    mark = min(hits, key=lambda h: h[0])[1]
                    if not measured or is_confirmed(mark):
                        mark["hits"] += 1
                        mark["last"] = now
                        counted(mark)
                        if frame_key is not None:
                            self._claim(mark)
                        return deepcopy(mark)
            if mark is None or distance(mark) > MERGE_M and not measured:      # 先前只知道方向的，量到了几米，还是它
                mark = dict(id=uuid4().hex, region=region, x=x, y=y, edge=edge,
                            rays=[ray] if ray else [], best_radius=radius, samples=[[x, y]], sample_radii=[radius], source=source, radius=radius, hits=1, first=now, last=now, precise_hits=int(not edge))
                self.data["marks"].append(mark)
            else:
                prior = mark["x"], mark["y"], mark["edge"], mark.get("source"), mark.get("radius")
                if not edge and not is_confirmed(mark) and self._separate(mark):
                    mark["early"] = True            # 地图上本来就画着它的问号，见 _stray
                previous_radius = mark.get("best_radius", mark.get("radius", 55 if mark["edge"] else 8))
                if ray:
                    rays = mark.setdefault("rays", [])
                    if not rays or hypot(ray[0]-rays[-1][0], ray[1]-rays[-1][1])*METERS_PER_PIXEL[region] >= 2:
                        rays[:] = (rays+[ray])[-24:]
                        crossing = intersect(rays, METERS_PER_PIXEL[region])
                        if crossing and crossing[2] < radius:
                            x, y, radius = crossing
                            source = "小地图多方位交会"
                # 边缘交会的半径可能小于带高差的近处测量。首次非边缘命中必须替换推算坐标。
                promoted = bool(mark["edge"] or mark.get("review")) and not edge
                if promoted or (radius <= previous_radius * 1.25 and (mark["edge"] or not edge)):
                    mark["best_radius"] = radius if promoted else min(previous_radius, radius)
                    samples = mark.get("samples", [[mark["x"], mark["y"]]])
                    qualities = mark.get("sample_radii", [previous_radius]*len(samples))
                    eligible = [(r, point) for r,point in zip(qualities, samples)
                                if r <= mark["best_radius"]*1.25 and not promoted]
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
            counted(mark)
            if mark.pop("doubt", None):
                changed = True                  # 又看到了，重新当线索
            if not edge:
                # 图标一开始停在刷新点正中，奇波加载出来以后才跟着它走，所以每次飞近时的第一眼最准，单独留着
                if now - mark.get("near_at", -inf) >= AGAIN_S:
                    if "arrivals" not in mark:
                        mark.pop("snap", None)          # 以前只是几条方向线交出来的，看准了就重新对
                    mark["arrivals"] = [*mark.get("arrivals", ()), [observed[1], observed[2]]][-8:]
                mark["near_at"] = now
            point = (mark.get("snap") or {}).get("id")
            self._place(mark)
            changed = changed or point != (mark.get("snap") or {}).get("id")
            if (not edge or measured) and self._still_there(mark, now):
                changed = True
            if frame_key is not None:
                self._claim(mark)
            if not edge and frame_key is not None:
                self._recent_precise[mark["id"]] = observed
                if not mark.get("verified_frames"):
                    mark["verified_frames"] = True
                    mark.pop("review", None)
                    changed = True
            self.version += 1
            if changed or now - self.saved.get(mark["id"], float("-inf")) >= 2:
                self._save()
                self.saved[mark["id"]] = now
            return deepcopy(mark)

    def _still_there(self, mark, now):
        """说过不在了的，隔一阵又在近处看准两眼：它还在，或者那里又来了一只，那句话收回。返回动没动过。
        反过来的没有：没看到不能说明不在，只有他说了、软件亲眼看着抓到或者跑掉的才算。算成同一只的两条，说的话都写在先看到的那条上，一起管。"""
        found, first = False, next((m for m in self.data["marks"] if m["id"] == mark.get("same_as")), None)
        for one in filter(None, (mark, first)):
            for key in ("mine", "catch"):
                said = one.get(key) or {}
                if said.get("how") in OVER and now - said.get("at", now) >= AGAIN_S:
                    found, said["again"] = True, said.get("again", 0) + 1
                    if said["again"] > 1:
                        del one[key]
        return found

    def say(self, mark_id: str, how: str) -> bool:
        """他说这一只怎么样了：caught 抓到了，away 去了没有，空串是点错了、改回还在。只写 mine 这一项，记录和只数都不动。今天没有这一只返回假。"""
        with self.lock:
            self.ensure_day()
            mark = next((m for m in self.data["marks"] if mark_id and m["id"] == mark_id), None)
            if mark is None:
                return False
            mark.pop("mine", None)
            if how or is_over(mark):            # 软件记着抓到了、他说还在的，要写下来，听他的
                mark["mine"] = {"how": how or "here", "at": self.clock()}
            self.version += 1
            self._save()
            return True

    def over_today(self) -> dict:
        """今天不在了的：{标记的编号: 怎么样了}，连同算成同一只的那几条。写进长期记录用。"""
        with self.lock:
            self.ensure_day()
            over = {m["id"]: outcome(m) for m in self.data["marks"] if is_over(m)}
            return over | {m["id"]: over[m["same_as"]] for m in self.data["marks"] if m.get("same_as") in over}

    def note_catch(self, mark_id: str, how: str, text: str) -> bool:
        """去抓过它，怎么样了：how 是 catch_skips.Catch.how，text 是给人看的那一整句。没有这条标记返回假。"""
        with self.lock:
            self.ensure_day()
            mark = next((m for m in self.data["marks"] if mark_id and m["id"] == mark_id), None)
            if mark is None:
                return False
            mark["catch"] = {"how": how, "text": text, "at": self.clock()}
            if how in OVER:                     # 亲眼看着抓到、跑掉的，比他先前点的新
                mark.pop("mine", None)
            self.version += 1
            self._save()
            return True

    def delete(self, mark_id):
        with self.lock:
            self.ensure_day()
            for mark in self.data["marks"]:
                if mark["id"] == mark_id:
                    point = (mark.get("snap") or {}).get("id")      # 同一个刷新点上的一起删。旁边只看准过一眼的（_stray）留着：说的不是它，删了那一带今天就再也不收了
                    gone = [mark, *(m for m in self.data["marks"] if point and m.get("same_as") == mark_id and (m.get("snap") or {}).get("id") == point)]
                    self.data["deleted"] += gone
                    self.data["marks"] = [m for m in self.data["marks"] if m not in gone]
                    self.saved.pop(mark_id, None)
                    self._recent_precise.pop(mark_id, None)
                    self._pair()
                    self.version += 1
                    self._save()
                    return True
            return False


    def restore(self, mark_id):
        """撤销删除，或者把认定看错了的找回来，只管这一只。今天没有这一只就什么都不动，返回 False。"""
        with self.lock:
            self.ensure_day()
            gone = [*self.data["deleted"], *(m for m in self.data["marks"] if m.get("doubt"))]
            mark = next((m for m in gone if mark_id and m.get("id") == mark_id), None)
            if mark is None:
                return False
            if mark in self.data["deleted"]:
                self.data["deleted"].remove(mark)
                self.data["marks"].append(mark)
            if any([mark.pop("review", None), mark.pop("doubt", None)]):
                mark["restored"] = True        # 人亲手找回来的算确认，和全部找回一样
            self._place(mark)
            self.version += 1
            self._save()
            return True

    def restore_deleted(self):
        with self.lock:
            self.ensure_day()
            for m in self.data["deleted"]:
                if m.pop("review", None):
                    m["restored"] = True
                if "id" not in m:
                    # 旧黑名单仅存坐标，恢复时标明原始时间与精度未知。
                    now = self.clock()
                    m.update(id=uuid4().hex, first=now, last=now, hits=0, precise_hits=0,
                             edge=True, source="旧版删除记录恢复（原精度未知）", restored=True,
                             radius=55, best_radius=55, samples=[[m["x"], m["y"]]])
                self.data["marks"].append(m)
                self._place(m)
            self.data["deleted"].clear()
            self.version += 1
            self._save()


def peek(path, now) -> list:
    """别的游戏号今天确认了的几只。只看，不写那边的文件；不是今天的、读不出来的当没有。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf8"))
        return [m for m in data["marks"] if is_confirmed(m) and not m.get("doubt") and not m.get("same_as")] if data["day"] == KiboMarks._day(now) else []
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


def joined(old, new):
    """同一个游戏号分两份记的标记合成一份。不是同一天的只要新的那天；同一天的以 old 为准，离得近的是同一只，不再加。"""
    if old["day"] != new["day"]:
        return max(old, new, key=lambda one: one["day"])
    have = [*old["marks"], *old.get("deleted", ())]

    def same(a, b):
        points = [(m.get("snap") or {}).get("id") for m in (a, b)]
        if a["region"] != b["region"]:
            return False
        if a.get("id") and a["id"] == b.get("id"):
            return True
        if all(points):
            return points[0] == points[1]
        return hypot(a["x"] - b["x"], a["y"] - b["y"]) * METERS_PER_PIXEL[a["region"]] <= MERGE_M

    return {**old, **{key: [*old.get(key, ()), *(m for m in new.get(key, ()) if not any(same(m, n) for n in have))] for key in ("marks", "deleted")}}


def _placed(mark):
    """知道它在哪、差不了几米的：近处看准过的。"""
    return is_confirmed(mark) and mark.get("best_radius", 55) <= CROSSED_M


def _at_star(mark, x, y, source, ray, here):
    """方向线指着这颗已经知道在哪的星：返回从它旁边几米过，不是它、它已经不在了，就返回 None。
    量到了米数的，算出来的地方（x, y）还得在它跟前：差得远就是同一个方向上的另一只。人在空气墙里、只看到画面上标记的不这么认。"""
    if here or not ray or mark.get("same_as") or not _placed(mark) or is_over(mark) or source == SCREEN_ONLY:
        return None
    if source == METRED and hypot(mark["x"] - x, mark["y"] - y) * METERS_PER_PIXEL[mark["region"]] > MERGE_M:
        return None
    return _on_way(mark, ray, SIDE_M, far=SIGHT_M)


def _on_way(mark, ray, wide, here=0, far=150):
    """人在 ray 那里、朝那个方向看，会不会是这一条：返回方向线从它旁边几米过，不会是它就返回 None。知道它在哪的要对得更准，人也得离得够远，图标才会夹在边上。
    here：人在哪一块空气墙里。在里面的一律照宽的认。"""
    ox, oy, angle = ray
    scale, placed = METERS_PER_PIXEL[mark["region"]], not here and _placed(mark)
    dx, dy = mark["x"] - ox, mark["y"] - oy
    ahead = (dx * sin(angle) - dy * cos(angle)) * scale
    side = abs(dx * cos(angle) + dy * sin(angle)) * scale
    return side if (RIM_M if placed else 0) < ahead <= far and side <= (SIDE_M if placed else max(SIDE_M, wide)) else None


def _gap_m(a, b):
    return hypot(a["x"] - b["x"], a["y"] - b["y"]) * METERS_PER_PIXEL[a["region"]] if a["region"] == b["region"] else inf


def _together(a, b):
    """同一拍里各认出过一个图标，有几拍。"""
    return sum((m.get("together") or {}).get(n["id"], 0) for m, n in ((a, b), (b, a)))


def _stray(mark):
    """只看准过一眼，离哪个刷新点都太远。几个刷新点里分不清是哪个的不算：那里真会出。
    看准以前地图上就画着问号的（early）也不算：是飞过去看它的，不能连问号一起没了。看准以后攒的不作数：那一眼要是错的，旁边那只的方向线会漏一些过来。"""
    snap = mark.get("snap")
    return is_confirmed(mark) and bool(mark.get("precise_hits")) and not is_sure(mark) and not mark.get("early") and snap is not None and not snap.get("id") and not snap.get("kibo")


def _gone_before(star, mark):
    """star 先不在了（抓到了、它跑了、他去了没有），后来才看准 mark：是另一只。"""
    return is_over(star) and mark.get("near_at", 0) > max((star.get(key) or {}).get("at", 0) for key in ("mine", "catch"))


def _beside(a, b):
    """对到同一个刷新点，或者挨得比看得准的程度还近。"""
    points = [(m.get("snap") or {}).get("id") for m in (a, b)]
    return a["region"] == b["region"] and (bool(points[0]) and points[0] == points[1]
                                           or _gap_m(a, b) <= SIDE_M)


def _apart(a, b):
    """分得开，是两只：离得够远，或者同一拍里各认出过一个图标。"""
    return not _beside(a, b) and (_gap_m(a, b) > MERGE_M or _together(a, b) >= TOGETHER)


def intersect(rays, scale):
    # 法向量投影最小二乘，排除近平行、背向和超出扫描球的解。
    if not any(abs(sin(a[2]-b[2])) >= sin(radians(15)) for i,a in enumerate(rays) for b in rays[:i]):
        return None
    xx = xy = yy = bx = by = 0.
    for ox, oy, angle, *_ in rays:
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
    for ox, oy, angle, *_ in rays:
        dx, dy = x-ox, y-oy
        if dx*sin(angle)-dy*cos(angle) <= 0 or hypot(dx,dy)*scale > 100:
            return None
        errors.append(abs(dx*cos(angle)+dy*sin(angle))*scale)
    return (x, y, max(8, 2*max(errors))) if max(errors) < 10 else None


def judge(mark, passes):
    """只在小地图边上看到过、后来从旁边飞过又没看到的，返回「多半看错了」和原因；说不准就返回空。

    passes：飞过的几趟，每趟是按时间排好的 [(几时, 图, x, y, 小地图看不看得见), ...]，几时和标记的 last 用同一个钟。
    真的奇波到了几十米内一定会画出图标，所以看了几秒都没有，就不是它。
    """
    if is_confirmed(mark) or mark.get("precise_hits") or "last" not in mark:
        return ""
    # 只有一个方向的，标的位置本身就可能差几十米，要飞得更近才算数
    reach = PASS_M - max(0, mark.get("radius", 55) - CROSSED_M)
    scale, shut = METERS_PER_PIXEL[mark["region"]], no_go.pocket(mark["region"], mark["x"], mark["y"])
    for flight in passes:
        since = before = None
        for t, region, x, y, clear in flight:
            if (not clear or region != mark["region"] or t < mark["last"] + AGAIN_S
                    or hypot(x - mark["x"], y - mark["y"]) * scale > reach
                    or shut and no_go.hidden(shut, no_go.pocket(region, x, y))):            # 它在空气墙里、人在外面飞过，说明不了什么
                since = None
                continue
            if since is None or t - before > PASS_GAP_S:
                since = t
            before = t
            if t - since >= PASS_S:
                seen = "只远远看到过它头上的标记" if mark.get("source") == SCREEN_ONLY else "只在小地图边上看到过"
                return f"多半看错了：{seen}，后来又从它 {reach:.0f} 米以内飞过，没再看到"
    return ""


def flown(folder):
    """一趟跑图记录 → judge 要的轨迹。认出了位置、小地图没被云雾盖住，才算看得见。没有日志的当没飞过。
    站着转圈看的那几行（looked）也算：不算的话，空气墙里的只有落完账那一秒半，永远看不够久。"""
    from src.kibo import swept
    start, log = swept.started(Path(folder).name), Path(folder) / "log.jsonl"
    if start is None or not log.is_file():
        return []
    rows = ((row, (row["t"], row["region"], (row["x"], row["y"])) if row.get("looked") else swept.reading(row)) for row in swept.rows(log, b'"looked"'))
    return [(start.timestamp() + tick[0], tick[1], *(tick[2] or (None, None)), tick[2] is not None and not row.get("cloud"))
            for row, tick in rows if tick]


def is_confirmed(mark):
    """主人 2026-12-10 实地核对：精确命中过的 7/7 都对，只有边缘推算（precise_hits=0）的 7/7 都不对。
    玩家手动恢复的删除记录视为确认。站在空气墙里、画面上量到过几米的（measured）也算：里面飞不到它跟前。"""
    return bool(mark.get("restored") or (not mark.get("review") and (mark.get("precise_hits", 0) > 0 or mark.get("measured", 0) >= MEASURED)))


def is_sure(mark):
    """可以写进长期记录：那一本擦不掉。要看准过两眼；只有一眼的，对上了刷新点、抓到了，也不会是晃到的假的。地图上的星、提醒只要 is_confirmed。"""
    return is_confirmed(mark) and (bool(mark.get("restored") or (mark.get("snap") or {}).get("id")) or outcome(mark) == "caught"
                                   or max(mark.get("precise_hits", 0), mark.get("measured", 0)) >= 2)


def outcome(mark) -> str:
    """这一只怎么样了。他点过的（mine）听他的，没点过的照软件去抓的那一回（catch）：OVER 里的是不在了，
    spared、left、unsure 是留给他的、还在，空的是没人说过。旧档没有这两项。"""
    mine, how = (mark.get("mine") or {}).get("how"), (mark.get("catch") or {}).get("how") or ""
    return mine if mine in OVER else "" if mine and how in OVER else how


def is_over(mark) -> bool:
    return outcome(mark) in OVER


def is_likely(mark):
    """还没确认，但多次靠浮标估到，或几个方向交在一处。站在空气墙里看的（inside）走不开，只看眼数。"""
    return not is_confirmed(mark) and (mark.get("onscreen", 0) >= 2 or mark.get("inside", 0) >= LIKELY
            or mark.get("source") == CROSSED and mark.get("radius", 55) <= CROSSED_M
            and (mark.get("hits", 0) >= LIKELY or len(mark.get("rays") or ()) >= LINES and bool((mark.get("snap") or {}).get("id"))))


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
