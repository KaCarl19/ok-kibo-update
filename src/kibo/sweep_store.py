"""Qt 大地图的本地扫图存档与素素点位适配。"""
from dataclasses import dataclass
from functools import lru_cache
from concurrent.futures import Future, TimeoutError
from queue import Empty, SimpleQueue
from threading import Lock
import json
import logging
import os
from pathlib import Path
import shutil
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory

from src.kibo import scan_range
from src.kibo.map_service import APMAP_DIR

if str(APMAP_DIR) not in sys.path:
    sys.path.insert(0, str(APMAP_DIR))

from bsm.mapdata import REGIONS
from bsm.store import UserStore
from bsm.sweep import SweepTracker, save_catch_image, schedule_catch_prune, sweep_day_key

CATEGORIES = {"kiboHabitat": "可捕捉奇波", "boss": "地区首领", "eggNest": "奇波蛋"}


@dataclass(frozen=True)
class SweepPoint:
    id: str
    name: str
    x: float
    y: float
    category: str


@dataclass(frozen=True, eq=False)
class SweepIndex:
    points: tuple


@lru_cache(maxsize=12)
def region_index(data, region):
    return SweepIndex(tuple(SweepPoint(p.sid, p.name, p.x, p.y, CATEGORIES[p.category])
                            for p in (data.points if data else ())
                            if p.region == region and p.category in CATEGORIES))


def ground_radius():
    """这本老账按平面算：离人这么多米以内算看过。扫描范围的八成，给高低差留余地。"""
    return scan_range.metres() * .8


class _DailySweep(SweepTracker):
    """主程序只用当前游戏日的定位绘制覆盖。保留原网格、进度和旧存档格式。"""
    held = False                 # 说不准现在是哪个游戏号，先不记
    wide = False                 # 半径是照改过的扫描范围换上的

    def ensure_fresh_day(self, now=None):
        if sweep_day_key(now) < self.day:
            self.break_segment()
            return False
        return super().ensure_fresh_day(now)

    def record(self, region, x, y, now=None, mono=None, *, mounted=False):
        # 不能仅把旧日钳到今日，否则旧坐标仍会落在新网格上。
        today = sweep_day_key()
        if self.held or today < self.day or (now is not None and sweep_day_key(now) != today):
            self.break_segment()
            return self.ensure_fresh_day()
        if (wide := scan_range.metres() != scan_range.LOW_M) or self.wide:         # 扫描范围中途改了，下一拍就照新的；一直是 100 米的，存着多少就是多少
            self.wide, self.foot_radius = wide, ground_radius()
            self.mount_radius = self.foot_radius
        return super().record(region, x, y, now, mono, mounted=mounted)


class SweepStore:
    _shared = None
    _lock = Lock()

    @classmethod
    def shared(cls):
        with cls._lock:
            if cls._shared is None:
                cls._shared = cls(legacy=None)
            return cls._shared

    def uncovered(self, region, points):
        """任务线程只接收快照；等待 Qt 线程处理完本轮定位事件。"""
        day = sweep_day_key()
        result = Future()
        self.requests.put((region, points, result))
        try:
            uncovered = result.result(timeout=3)
        except TimeoutError:
            result.cancel()
            raise ValueError("请先打开内置大地图或副屏网页，并开启扫图") from None
        if day != sweep_day_key():
            raise ValueError("已跨过扫图刷新时间，请重新核对")
        return uncovered

    def answer_requests(self):
        while True:
            try:
                region, points, result = self.requests.get_nowait()
            except Empty:
                return
            if not result.set_running_or_notify_cancel():
                continue
            try:
                self.dirty |= self.tracker.ensure_fresh_day()
                if not self.tracker.enabled:
                    raise ValueError("请在大地图页开启扫图，以便每圈更新覆盖")
                if self.tracker.day != sweep_day_key():
                    raise ValueError("扫图日期与北京时间不符，请核对系统时钟")
                uncovered = tuple(self.tracker.stats(region, points)["uncovered"])
                if self.tracker.day != sweep_day_key():
                    self.dirty |= self.tracker.ensure_fresh_day()
                    raise ValueError("已跨过扫图刷新时间，请重新核对")
                result.set_result(uncovered)
            except Exception as exc:
                result.set_exception(exc)

    def __init__(self, path=APMAP_DIR.parent / "user_data/map_sweep.json",
                 legacy=APMAP_DIR / "data/user.json"):
        self.path = Path(path)
        self.requests = SimpleQueue()
        self._read(legacy)

    def _read(self, legacy):
        raw = {}
        self.dirty = False
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            else:
                self.dirty = True
                if legacy is not None and Path(legacy).is_file():
                    # UserStore may repair a broken primary, so give it a private copy.
                    with TemporaryDirectory() as folder:
                        copy = Path(folder) / "user.json"
                        shutil.copyfile(legacy, copy)
                        raw = UserStore(copy).data
        except (ValueError, OSError, RecursionError):
            logging.exception("读取扫图存档失败")
        raw = raw if isinstance(raw, dict) else {}
        sweep = raw.get("sweep", {})
        sweep = sweep if isinstance(sweep, dict) else {}
        self.tracker = _DailySweep.from_data(sweep)
        self.dirty |= bool(sweep.get("day") and sweep["day"] != self.tracker.day)
        self.show_spawn = raw.get("show_spawn_range") is True
        grids = sweep.get("explored", {})
        if self.tracker.day == sweep.get("day") and isinstance(grids, dict):
            for region in REGIONS.keys() & grids.keys():
                self.tracker.grid(region).merge(grids[region])
        self.pending_deletes = set()

    # ---- 换游戏号，见 account.py ----
    def reload(self):
        """换了游戏号，存档已经是另一个号的了，重新读。开没开、半径多大是软件的设置，照旧。在界面线程里叫。"""
        before, show = self.tracker, self.show_spawn
        self._read(None)
        for name in ("enabled", "visible", "mount_radius", "foot_radius", "held", "wide"):
            setattr(self.tracker, name, getattr(before, name))
        self.tracker.version, self.show_spawn, self.dirty = before.version + 1, show, True

    def hold(self):
        self.tracker.held = True

    def release(self) -> list:
        """认准了，接着记。中间那几秒不补：几秒的路，下一趟就盖上了。"""
        self.tracker.held = False
        return []

    def flush(self):
        self.dirty |= self.tracker.ensure_fresh_day()
        if not self.dirty:
            return
        sweep = self.tracker.to_data()
        sweep["explored"] = {r: encoded for r, grid in self.tracker.grids.items()
                             if (encoded := grid.export())}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
            tmp = Path(stream.name)
        try:
            tmp.write_text(json.dumps({"sweep": sweep, "show_spawn_range": self.show_spawn},
                                      ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)
        for rel in self.pending_deletes.copy():
            target = self.image_path(rel)
            if target:
                target.unlink(missing_ok=True)
            self.pending_deletes.discard(rel)
        self.dirty = False

    def image_path(self, rel):
        # Tracker validates image references in the old "data/catches/..." format.
        path = Path(rel)
        if path.parts[:2] == ("data", "catches") and ".." not in path.parts and path.suffix == ".jpg":
            root = (self.path.parent / "catches").resolve()
            target = root.joinpath(*path.parts[2:]).resolve()
            if target.is_relative_to(root):
                return target
        return None

    def record_catch(self, fix, catch_id, action, result, frame):
        tracker = self.tracker
        entry = next((c for c in tracker.today_catches() if c["id"] == catch_id), None)
        if entry is None:
            if action != "new":
                return None
            entry = tracker.add_catch(fix.region, fix.x, fix.y, result.name, result.prefix,
                                      result.shiny, catch_id=catch_id)
        image = entry["image"]
        if frame is not None and frame.size:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=self.path.parent) as stage:
                    rel = save_catch_image(frame, entry["day"], catch_id, fix.region,
                                           result.name, stage, image)
                    target = self.image_path(rel)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(Path(stage) / rel, target)
                    image = rel
                    schedule_catch_prune(self.path.parent / "catches", target)
            except OSError:
                logging.exception("保存抓捕截图失败")
        tracker.update_catch(catch_id, name=result.name, prefix=result.prefix,
                             shiny=result.shiny, image=image)
        self.dirty = True
        return entry

