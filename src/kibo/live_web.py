"""从界面线程发布只读地图快照，扫图存档由大地图页统一维护。"""
from collections import deque
from dataclasses import asdict
import time
from threading import Lock

import cv2

from src.kibo import scan_range
from src.kibo.kibo_marks import is_over
from src.kibo.map_service import APMAP_DIR
from src.kibo.live_debug import DebugImages, live, metrics
from src.kibo.susu import icon_file
from src.kibo.sweep_store import region_index
from bsm.sweep import spawn_layer
from bsm.lan import LanServer
from bsm.mapdata import REGIONS
from bsm.regions import region_revision
from bsm.render import METERS_PER_PIXEL


from functools import lru_cache
from io import BytesIO
from src.kibo.terrain import overlay


@lru_cache(maxsize=3)
def terrain_png(region):
    image = overlay(region)
    if image is not None:
        out = BytesIO()
        image.save(out, format="PNG")
        return out.getvalue()


class LiveFrame:
    """按访问需求编码，所有手机共用同一张内存 JPEG。"""

    def __init__(self, service):
        self.service = service
        self.lock = Lock()
        self.next_check = 0
        self.latest = None

    def __call__(self):
        from ok import og

        with self.lock:
            now = time.monotonic()
            wall = time.time()
            if self.latest and self.latest[1] > wall:
                self.latest = None            # 校时回拨后，不能用未来的时间挡住新图
            if now < self.next_check:
                return self.latest
            self.next_check = now + 1
            executor = og.executor
            if executor is None:
                return self.latest
            # next_frame 已持有完整客户区，即使 reset_scene 也保留最近一帧。
            stamp = executor._last_frame_time
            frame = executor._last_frame if stamp <= wall else None
            if not 0 <= wall - stamp <= 1 and self.service.route_region is None and executor.current_task is None:
                try:
                    if executor.can_capture():
                        frame = executor.method.get_frame()
                        stamp = time.time()
                except (OSError, RuntimeError, cv2.error):
                    # 窗口关闭或子会话断开时，沿用上一帧及其原始时间。
                    return self.latest
            if frame is None or (self.latest and stamp <= self.latest[1]):
                return self.latest
            h, w = frame.shape[:2]
            if w > 960:
                frame = cv2.resize(frame, (960, max(1, round(h * 960 / w))), interpolation=cv2.INTER_AREA)
            ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 60])
            if ok:
                self.latest = jpg.tobytes(), stamp
            return self.latest


class LiveWeb:
    def __init__(self, service, store=None, data=None, book=None,
                 token_path=APMAP_DIR.parent / "user_data/live_web.json"):
        self.service, self.store, self.data = service, store, data
        self.maps = {}
        self.server = LanServer(lambda: self.maps, token_path, kibo_mark_action=service.kibo_marks.delete)
        self.server.terrain_png = terrain_png
        self.server.route_spans = service.route_snapshot
        self.server.read_only = True
        self.server.live_frame = LiveFrame(service)
        self.server.debug_state = lambda: metrics(live.read())
        self.server.debug_image = DebugImages(live, lambda region: self.maps.get(region)).get
        self.catalog = {}
        self.icon_files = {}
        self.coverage_keys = {}
        self.coverage_payloads = {}
        if data:
            names = {c.key: c for c in data.categories}
            for region in REGIONS:
                records = []
                for p in data.points:
                    if p.region != region:
                        continue
                    category = names[p.category]
                    path = p.icon_path or category.icon_path
                    icon = None
                    if path:
                        file = icon_file(path)
                        icon = file.relative_to(file.parents[1]).as_posix()
                        self.icon_files[icon] = file
                    records.append(dict(id=p.sid, name=p.name, x=p.x, y=p.y, category=category.name,
                                        sub=data.sub_names.get(data.filter_key(p)), icon=icon, prereq=p.prereq))
                categories = {c.name: dict(on=c.default_on, color="#68aebb") for c in data.categories}
                self.catalog[region] = dict(version=0, points=records, categories=categories)
            self.server.susu_catalog = self.catalog
            self.server.susu_icons = self.icon_files
            self.server.susu_spawn = lambda region, theme: spawn_layer(region, region_index(data, region))[1][theme]
        self.next_state = 0
        self.day = None
        self.trail = deque(maxlen=240)
        self.region = None

    def start(self, port=8765, host="0.0.0.0"):
        self.next_state = 0
        self.publish()
        return self.server.start(port, host)

    def stop(self):
        self.server.stop()

    def publish(self):
        now = time.monotonic()
        if now < self.next_state:
            return
        self.next_state = now + .2
        sample = self.service.state()
        region = sample.region or self.service.region or next(iter(REGIONS))
        day = self.service._day
        if day != self.day or region != self.region or not sample.located:
            self.trail.clear()
        self.day, self.region = day, region
        point = (sample.x, sample.y)
        if sample.located and (not self.trail or self.trail[-1] != point):
            self.trail.append(point)
        self.maps = dict(self.service.maps)
        if self.store and self.data:
            tracker = self.store.tracker
            for area in REGIONS:
                key = tracker.day, tracker.grid(area).version
                if self.coverage_keys.get(area) != key:
                    stats = tracker.stats(area, region_index(self.data, area).points)
                    payload = dict(unseen=[p.id for p in stats["uncovered"]], day=tracker.day,
                                   stats={k: stats[k] for k in ("kibo", "boss")})
                    if payload != self.coverage_payloads.get(area):
                        self.server.publish_sweep(area, payload)
                        self.coverage_payloads[area] = payload
                    self.coverage_keys[area] = key
        scale = sample.m_per_px or METERS_PER_PIXEL.get(region)
        marks = [{k: m[k] for k in ("id","region","x","y","edge","hits","first","last","source","radius") if k in m} | ({"over": True} if is_over(m) else {})
                 for m in self.service.kibo_marks.marks()]
        route = self.service.route_snapshot(region)
        route.pop("mountains")  # 静态航段按版本单独传送。
        route.pop("events")
        self.server.publish_state(dict(asdict(sample), region=region, region_name=REGIONS.get(region, "地图"),
            state=self.service.status, read_only=True, live_frame=True, live_debug=True, trail=self.trail, map_ready=region in self.maps,
            tiles=self.server.tile_revision, icons=self.server.icon_revision, game_icons=False,
            region_layers=[True, True, True], region_revision=region_revision(), m_per_px=scale,
            scan_radius_px=scan_range.metres() / scale if scale else None,
            no_go={r: self.service.no_go(r) for r in REGIONS},
            regions=REGIONS, available_maps=list(self.maps), scales=METERS_PER_PIXEL,
            all_marks=marks, special_kibo=[{k:v for k,v in m.items() if k != "region"}
                                          for m in marks if m["region"] == region],
            region_events=self.service.events_by_region(), **route))
