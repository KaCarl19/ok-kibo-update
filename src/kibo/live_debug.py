"""跑图线程发布最近一次观测。网页线程在自己的图像副本上标注。"""
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
import math
from threading import Lock
import time
from weakref import ref

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


def scan_radius(height):
    if height is None or not math.isfinite(height) or height < 0:
        return 0.
    return math.sqrt(max(0., 96**2 - height**2))


def hint_boxes(boxes, words=()):
    return tuple((b.x, b.y, b.x+b.width, b.y+b.height, b.name) for b in boxes
                 if all(hasattr(b, k) for k in ("x","y","width","height"))
                 if not words or any(word in b.name for word in words))


@dataclass(frozen=True, eq=False)
class Snapshot:
    frame: object = None
    frame_time: float = 0.
    region: str | None = None
    xy: tuple | None = None
    heading: float | None = None
    score: float | None = None
    scale: float | None = None
    action: str = "定位中"
    progress: str = ""
    height: float | None = None
    bound: float | None = None
    trusted: bool | None = None
    zone: int = 0
    eta: float | None = None
    nominal: float | None = None
    route: tuple = ()
    index: int | None = None
    targets: tuple = ()  # (id, (x,y))；同一地区只转换一次
    scanned: frozenset = frozenset()
    estimated: frozenset = frozenset()
    segment_scanned: frozenset = frozenset()
    taboo: tuple = ()
    detour: tuple | None = None
    avoid: tuple = ()
    logs: tuple = ()
    circle: tuple | None = None  # 客户区相对坐标 cx/w, cy/h, r/h
    boxes: tuple = ()  # 当前帧 OCR 框 (left, top, right, bottom, 中文标签)
    map_title: bool = False
    special: bool = False
    horizon: object = None


class SnapshotStore:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = Lock()
        self.latest = None
        self.next_at = 0.
        self.generation = 0
        self.session = 0

    def publish(self, build):
        # 在锁外构造；慢读者（包括 JPEG 编码）不占用发布锁。
        now = self.clock()
        if now < self.next_at or not self.lock.acquire(blocking=False):
            return
        try:
            if now < self.next_at:
                return
            self.next_at = now + .5
            ticket = self.generation = self.generation + 1
        finally:
            self.lock.release()
        snap = build()
        if not self.lock.acquire(blocking=False):
            return
        try:
            if ticket == self.generation:
                self.latest = snap
        finally:
            self.lock.release()

    def read(self):
        with self.lock:
            return self.latest

    def image_source(self):
        with self.lock:
            return self.session, self.latest

    def clear(self):
        with self.lock:
            self.generation += 1
            self.session += 1
            self.latest = None
            self.next_at = 0.


live = SnapshotStore()


class RouteDebug:
    """仅跑图线程写。网页永远只读取冻结的 Snapshot。"""
    def __init__(self, service, avoid):
        self.service = service
        self.avoid = tuple((s["region"], s["x"], s["y"]) for s in (avoid if isinstance(avoid, list) else ())
                           if isinstance(s, dict) and all(k in s for k in ("region", "x", "y")))
        self.sample = self.nav = self.book = None
        self.book_region = None
        self.targets = ()
        self.zone = 0
        self.trusted = None
        self.logs = deque(maxlen=5)
        self.probing = self.transfer = self.blocked = False
        self.detour = self.box_frame = None
        self.horizon_frame = self.horizon = None
        self.box_time = 0.
        self.boxes = ()

    def observe(self, region, book, zone, trusted):
        if self.book is not book:
            self.targets = tuple(book.targets.items())
        self.book_region, self.book, self.zone, self.trusted = region, book, zone, trusted

    def note_boxes(self, frame, stamp, boxes):
        if self.box_frame is not frame:
            self.boxes = ()
        self.box_frame, self.box_time = frame, stamp
        self.boxes = tuple(dict.fromkeys((*self.boxes, *boxes)))

    def flight_event(self, fields):
        if "detour" in fields:
            if fields["detour"] == "选点":
                self.detour = tuple(fields["detour_xy"])
            elif fields["detour"] in ("到达", "超时", "绕行受阻", "无可行侧"):
                self.detour = None

    def snapshot(self, task):
        svc, sample, nav = self.service, self.sample, self.nav
        located = sample is not None and sample.located
        here = located and sample.region == svc.route_region
        book = self.book if here and sample.region == self.book_region else None
        vmg = getattr(nav, "vmg", None) if here else None
        taboo = getattr(nav, "taboo", None) if here else None
        flight = task._flight
        action = ("传送" if self.transfer or task._transfer_pending else "下探" if self.probing else
                  "脱困" if self.blocked else "爬升" if svc.climbing or "space" in task._pressed else
                  "巡航" if here else "定位中")
        frame = task.executor._last_frame
        stamp = task.executor._last_frame_time
        if self.boxes and time.time() - self.box_time < .5:
            frame, stamp = self.box_frame, self.box_time
        elif self.box_frame is not frame:
            self.boxes, self.box_frame = (), None
        if self.horizon_frame is not frame:
            self.horizon_frame = self.horizon = None
        diag = getattr(svc.worker, "diagnostic_snapshot", None)
        meta = diag[3] if diag else {}
        circle = meta.get("circle")
        size = meta.get("client_size")
        if circle and size and min(size) > 0:
            cx, cy, r = circle[:3]
            circle = cx/size[0], cy/size[1], r/size[1]
        else:
            circle = None
        reading = meta.get("recognition", {}).get("last_special_kibo_sample") or {}
        estimated = frozenset(book.estimate.scanned) if book else frozenset()
        airborne = located and flight and sample.mounted is True and not flight.awaiting_takeoff
        bound = flight.bound.height if airborne and flight.bound.region == sample.region else None
        return Snapshot(frame=frame, frame_time=stamp, region=sample.region if located else None,
            xy=(sample.x, sample.y) if located else None, heading=sample.heading if located else None,
            score=sample.score if located else None, scale=sample.m_per_px if located else None,
            action=action, progress=svc.progress_text, height=flight.cruise_height if airborne else None,
            bound=bound, trusted=self.trusted if airborne and here else None, zone=self.zone if here else 0,
            eta=vmg.eta if vmg else None, nominal=vmg.nominal if vmg else None,
            route=svc.route_points if here else (), index=svc.target_index if here else None,
            targets=self.targets if book else (), scanned=frozenset(book.scanned) if book else frozenset(),
            estimated=estimated, segment_scanned=frozenset(book.segment_scanned) if book else frozenset(),
            detour=self.detour if here else None,
            taboo=tuple((z.xy, taboo.radius_m) for z in taboo.zones if z.expires > nav.clock()) if taboo else (),
            avoid=tuple((x,y) for region,x,y in self.avoid if located and region == sample.region),
            logs=tuple(self.logs), circle=circle, boxes=self.boxes if self.box_frame is frame else (),
            map_title=self.transfer, special=bool(reading.get("hit") and reading.get("age_ms", 9999) < 1000),
            horizon=self.horizon if frame is self.horizon_frame else None)


@lru_cache(maxsize=4)
def segment_ids(route, targets, scale):
    """该段折线两侧扫描球可达的目标，计算只在网页线程进行。"""
    if not route or not scale or not targets:
        return frozenset()
    coords = np.array([xy for _, xy in targets])
    nearby = np.zeros(len(coords), dtype=bool)
    for a, b in zip(route, (*route[1:], route[-1])):
        delta = np.subtract(b, a)
        offset = coords - a
        t = np.clip((offset @ delta) / max(float(delta @ delta), 1e-12), 0, 1)
        nearby |= np.sum((offset - t[:, None]*delta)**2, axis=1) <= (96/scale)**2
    return frozenset(key for (key,_), hit in zip(targets, nearby) if hit)


def metrics(s):
    if s is None:
        return {"running": False}
    ids = segment_ids(s.route, s.targets, s.scale)
    confirmed = s.scanned & ids
    estimated = (s.estimated | confirmed) & ids
    return dict(running=True, action=s.action, progress=s.progress, height=s.height, bound=s.bound,
                trusted=s.trusted, zone=s.zone, eta=s.eta, nominal=s.nominal, radius=scan_radius(s.bound),
                coverage=[len(confirmed), len(estimated), len(ids)] if s.targets and s.route else None,
                pass_confirmed=len(s.segment_scanned & ids) if s.targets and s.route else None,
                logs=s.logs, frame_time=s.frame_time)


@lru_cache(maxsize=1)
def font():
    for name in ("msyh.ttc", "simhei.ttf", "NotoSansCJK-Regular.ttc"):
        try:
            return ImageFont.truetype(name, 16)
        except OSError:
            continue
    return ImageFont.load_default(size=16)


def caption(draw, xy, label, color):
    x, y = xy
    bbox = draw.textbbox((x,y), label, font=font())
    draw.rectangle((bbox[0]-2, bbox[1]-2, bbox[2]+2, bbox[3]+2), fill="#172333")
    draw.text((x,y), label, font=font(), fill=color)


@lru_cache(maxsize=1)
def special_template():
    from bsm.special_kibo import load_template
    try:
        return load_template()
    except (OSError, ValueError):
        return None


def screen_box(frame, template, reading):
    """APbetterMap 的读数只含横坐标，在已匹配的列上复核图标和相同米数。"""
    from bsm.kibo_screen import read_digits
    horizontal, meters = reading
    h,w = frame.shape[:2]
    scale = 540/h
    small = cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    x = round(horizontal*w*scale)-10
    if x < 0 or x+20 > small.shape[1]:
        return None
    scores = cv2.matchTemplate(small[:,x:x+20], cv2.resize(template[:,:,:3],(20,20)),
                               cv2.TM_CCOEFF_NORMED)[:,0]
    for _ in range(3):
        y = int(scores.argmax())
        if scores[y] < .5:
            break
        scores[max(0,y-12):y+13] = -1
        cx,cy = horizontal*w,(y+10)/scale
        unit = h/1080
        l,r = round(cx-37*unit),round(cx+38*unit)
        t,b = round(cy+16*unit),round(cy+54*unit)
        strip = frame[t:b,l:r] if 0 <= l < r <= w and b <= h else None
        if strip is not None and strip.size and read_digits(cv2.resize(strip,(75,38))) == meters:
            return x/scale,y/scale,(x+20)/scale,(y+20)/scale
    return None


def annotated(s):
    from bsm.calibrate import crop_roi, prior_circle, roi_bounds
    from bsm.special_kibo import detect_location
    from bsm.kibo_screen import rim_candidate
    from src.kibo.screen_marker import locate
    from src.kibo.camera_check import horizon
    if s.frame is None:
        return None
    frame = s.frame[:, :, :3]
    h, w = frame.shape[:2]
    H = max(1, round(h*960/w))
    img = Image.fromarray(cv2.cvtColor(cv2.resize(frame, (960,H)), cv2.COLOR_BGR2RGB))
    d = ImageDraw.Draw(img)
    sx, sy = 960/w, H/h
    def box(bounds, label, color):
        x,y,r,b = bounds
        d.rectangle((x,y,r,b), outline=color, width=2)
        caption(d, (max(2,x+2), min(H-25,max(1,y+2))), label, color)

    if s.map_title:
        box((0,0,240,H*.085), "地图标题", "#ffdc82")
        box((960*.68,0,959,H*.17), "地图楼层", "#ffdc82")
    else:
        circle = (s.circle[0]*w,s.circle[1]*h,s.circle[2]*h) if s.circle else prior_circle(w,h)
        left,top,right,bottom = roi_bounds(*circle)
        d.rectangle((left*sx,top*sy,right*sx,bottom*sy), outline="#54e5ce", width=2)
        pos = "定位中" if s.xy is None else f"位置 {s.xy[0]:.0f}, {s.xy[1]:.0f}"
        if s.heading is not None:
            pos += f"  朝向 {s.heading:.0f}°"
        if s.score is not None:
            pos += f"  匹配 {s.score:.2f}"
        caption(d,(3,max(2,bottom*sy)),pos,"#54e5ce")
        line = s.horizon or horizon(frame)
        if line.row is not None and line.row <= .1 and line.confidence == .82:
            # .05 是「判为下俯」的标记值，不是真的地平线位置；画成线会误导（主人 2026-12-10 指出）。Claude
            caption(d,(242,1),"判为下俯（只用来触发重新放平视角）","#ffdc82")
        elif line.row is not None:
            y = round(line.row*H)
            d.line((240,y,788,y), fill="#ffdc82", width=2)
            caption(d,(242,max(1,y-22)), f"地平线 {line.confidence:.0%}", "#ffdc82")
        else:
            caption(d,(242,1),"地平线未检出","#ffdc82")
        box((672,H*.5,959,H*.85), "落地提示 / 唤回奇波", "#b8ccff")
        if s.special and (template := special_template()) is not None:
            mini = crop_roi(frame, (left,top,right,bottom))
            hit, _, center = detect_location(mini, template)
            center = center if hit else rim_candidate(mini, template)
            if center is not None:
                from bsm.locator import FRAME_SIZE
                x,y = center
                r = template.shape[0]*mini.shape[0]/FRAME_SIZE[1]/2
                reading, bounds = locate(frame, template, minimap_circle=circle)
                label = f"特殊奇波 {reading[1]} 米" if reading else "特殊奇波"
                box(((left+x-r)*sx,(top+y-r)*sy,(left+x+r)*sx,(top+y+r)*sy),label,"#ff9cea")
                if reading and bounds is None:
                    bounds = screen_box(frame, template, reading)
                if bounds:
                    l,t,r,b = bounds
                    box((l*sx,t*sy,r*sx,b*sy),label,"#ff9cea")
    for x,y,r,b,label in s.boxes:
        box((x*sx,y*sy,r*sx,b*sy),label,"#ff9cea")
    if s.action in ("下探", "脱困"):
        caption(d,(400,H-32),"下探中" if s.action == "下探" else "受阻 · 脱困中","#ffba91")
    return cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)


def mini_map(s, atlas):
    if s.xy is None or not s.scale or s.scale <= 0:
        return None
    side = 480
    px = side*s.scale/600
    def point(xy):
        return tuple(round(side/2+(v-c)*px) for v,c in zip(xy,s.xy))
    if atlas is None:
        img = np.full((side,side,3), (47,37,29), np.uint8)
    else:
        factor = min(atlas.display)
        matrix = np.float64([[factor*px,0,side/2-s.xy[0]*px], [0,factor*px,side/2-s.xy[1]*px]])
        img = cv2.warpAffine(atlas.display[factor], matrix, (side,side))
    route = [point(xy) for xy in s.route]
    if len(route)>1:
        cv2.polylines(img,[np.int32(route)],False,(255,190,86),2,cv2.LINE_AA)
    for key,xy in s.targets:
        color = (134,223,76) if key in s.scanned else (62,201,255) if key in s.estimated else (215,215,215)
        cv2.circle(img,point(xy),3,color,-1)
    for xy,radius in s.taboo:
        cv2.circle(img,point(xy),max(1,round(radius*side/600)),(70,90,255),2)
    for xy in s.avoid:
        cv2.drawMarker(img,point(xy),(220,94,245),cv2.MARKER_TILTED_CROSS,11,2)
    if s.detour is not None:
        cv2.drawMarker(img,point(s.detour),(255,255,50),cv2.MARKER_DIAMOND,15,2)
    if s.index is not None and 0 <= s.index < len(route):
        cv2.circle(img,route[s.index],8,(255,190,86),3)
    center = point(s.xy)
    if s.bound is None:
        for a in range(0,360,60):
            cv2.ellipse(img,center,(7,7),0,a,a+30,(240,240,240),1)
    else:
        cv2.circle(img,center,round(scan_radius(s.bound)*side/600),(215,240,110),2)
    cv2.circle(img,center,3,(255,255,255),-1)
    if s.heading is not None:
        rad = math.radians(s.heading)
        end = round(center[0]+18*math.sin(rad)), round(center[1]-18*math.cos(rad))
        cv2.arrowedLine(img,center,end,(255,255,255),2,tipLength=.45)
    if atlas is None:
        overlay = Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
        caption(ImageDraw.Draw(overlay),(8,8),"区域底图未加载","#eeeeee")
        img = cv2.cvtColor(np.asarray(overlay),cv2.COLOR_RGB2BGR)
    return img


class DebugImages:
    """两个独立的请求端缓存。发布者从不获取渲染锁。"""
    def __init__(self, store, atlas_for, clock=time.monotonic):
        self.store, self.atlas_for, self.clock = store, atlas_for, clock
        self.locks = {kind: Lock() for kind in ("frame","map")}
        self.cache = {}

    def get(self, kind):
        with self.locks[kind]:
            session, s = self.store.image_source()
            if s is None or (kind == "map" and s.xy is None) or (kind == "frame" and s.frame is None):
                self.cache.pop(kind,None)
                return None
            now = self.clock()
            cached = self.cache.get(kind)
            if cached and cached[0] == session and (cached[1]() is s or now < cached[2]):
                return cached[3]
            image = annotated(s) if kind == "frame" else mini_map(s, self.atlas_for(s.region))
            jpg = None
            if image is not None:
                ok, data = cv2.imencode(".jpg",image,[cv2.IMWRITE_JPEG_QUALITY,70])
                if ok:
                    jpg = data.tobytes()
            self.cache[kind] = session, ref(s), now+(.5 if kind == "frame" else 1), jpg
            return jpg
