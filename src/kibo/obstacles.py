"""离线硬障碍。坐标为素素地图像素，缓冲距离为米。"""
from functools import lru_cache
from heapq import heappop, heappush
from math import ceil, dist
from pathlib import Path

import cv2
import numpy as np

from src.kibo.terrain import STEP, Terrain

ROOT = Path(__file__).resolve().parents[2]
BUFFER_M = 15


def compact_roofs(candidate, cell_m):
    # Opening removes narrow approaches even when a road touches a broad roof.
    radius = max(1, int(6 / cell_m))
    disk = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2*radius+1,)*2)
    opened = cv2.morphologyEx(candidate.astype(np.uint8), cv2.MORPH_OPEN, disk)
    result = np.zeros_like(opened)
    contours, _ = cv2.findContours(opened, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in contours:
        area = cv2.contourArea(contour)
        if area * cell_m**2 < 400:
            continue
        _, (w,h), _ = cv2.minAreaRect(contour)
        polygon = cv2.approxPolyDP(contour, .025*cv2.arcLength(contour,True), True)
        if (area >= .82*cv2.contourArea(cv2.convexHull(contour))
                and area >= .70*w*h and max(w,h) <= 5*min(w,h) and len(polygon)<=8):
            cv2.drawContours(result,[contour],-1,1,-1)
    return result & opened


class Obstacles:
    def __init__(self, mask, scale):
        self.mask = mask
        self.scale = scale

    @classmethod
    def extract(cls, image, valid, scale, buffer_m=BUFFER_M, targets=(), region=None):
        cell = STEP*scale
        blue,green,red = cv2.split(cv2.medianBlur(image,3).astype(np.int16))
        gray = (abs(red-green)<=14) & (abs(blue-green)<=22) & (green>40) & (green<175)
        wood = (red-green>=7)&(red-green<=36)&(green-blue>=10)&(green-blue<=38)&(green>93)&(green<184)
        local = cv2.blur(green.astype(np.float32),(21,21))
        buildings = compact_roofs(gray & valid,cell) | compact_roofs(wood & valid,cell)
        levels = Terrain.extract(image,valid).levels.astype(np.int16)
        water = (blue>red+20)&(green>red+12)
        shore = cv2.dilate(water.astype(np.uint8),np.ones((7,7),np.uint8))
        rock = (green<125)&(abs(red-green)<=16)&(abs(blue-green)<=36)&(green<local-9)
        jump = np.zeros(valid.shape,bool)
        h,w = valid.shape
        for reach in {max(4,ceil(m/cell)) for m in (8,16)}:
            padded = np.pad(levels,reach,constant_values=255)
            for dx,dy in ((reach,0),(0,reach),(reach,reach),(reach,-reach)):
                a = padded[reach+dy:reach+dy+h,reach+dx:reach+dx+w]
                b = padded[reach-dy:reach-dy+h,reach-dx:reach-dx+w]
                jump |= (a<=5)&(b<=5)&(abs(a-b)>=2)
        cliffs = cv2.morphologyEx((rock & jump & valid & (shore==0)).astype(np.uint8),
                                  cv2.MORPH_OPEN,np.ones((3,3),np.uint8))
        known = np.zeros_like(buildings)
        if region == "fls":
            # 参考图配准后的塔身轮廓，避开外围道路。
            tower = np.array([(1027,506),(1047,506),(1055,515),(1055,528),
                              (1049,536),(1047,580),(1024,578),(1024,537),
                              (1019,527),(1020,514)],np.int32)
            cv2.fillPoly(known,[tower],1)
            wall = np.zeros_like(buildings)
            line = np.array([(378,548),(390,551),(402,554),(414,557),(423,560),
                             (431,555),(442,551)],np.int32)
            cv2.polylines(wall,[line],False,1,3)
            cliffs |= wall & rock & jump & (shore==0) & valid
            for center,radius in (((609,549),13),((631,590),22)):
                cv2.circle(known,center,radius,1,-1)
        observed = np.zeros_like(known)
        if region:
            from src.kibo.no_go import zones
            for zone in zones(region,scale):
                cv2.fillPoly(observed if zone.observed_building else known,
                             [np.rint(zone.contour/STEP).astype(np.int32)],1)
        _,labels = cv2.connectedComponents(buildings | cliffs)
        rejected = np.zeros(labels.max()+1,bool)
        clearance = np.zeros_like(buildings)
        known_holes = np.zeros_like(buildings)
        for px,py in targets:
            x,y = int(px//STEP),int(py//STEP)
            if 0<=x<w and 0<=y<h:
                rejected[labels[y,x]] = True
                cv2.circle(clearance,(x,y),ceil(10/cell)+1,1,-1)
                if labels[y,x] or known[y,x]:
                    cv2.circle(known_holes,(x,y),ceil(25/cell)+1,1,-1)
        rejected[0] = False
        removed = rejected[labels]
        buildings = (buildings & ~removed) | (known & ~known_holes)
        cliffs &= ~removed
        r = ceil(buffer_m/cell)
        disk = cv2.getStructuringElement(cv2.MORPH_ELLIPSE,(2*r+1,)*2)
        free = valid & (clearance==0) & (known_holes==0) & ~removed
        buildings = (cv2.dilate(buildings,disk)>0) & free
        buildings |= (cv2.dilate(observed,disk)>0) & valid
        cliffs = (cv2.dilate(cliffs,disk)>0) & free
        if region == "fls":
            # 实跑岩壁位于已提取边缘外约两米。
            wall = np.zeros_like(known)
            cv2.circle(wall,(1470//STEP,5902//STEP),ceil(15/cell),1,-1)
            cliffs |= wall.astype(bool) & valid
        grid = cls(buildings|cliffs,scale)
        grid.buildings,grid.cliffs,grid.rejected = buildings,cliffs,removed | ((known & known_holes)>0)
        return grid

    def contains(self, p):
        x,y = (int(v//STEP) for v in p)
        return 0<=y<self.mask.shape[0] and 0<=x<self.mask.shape[1] and bool(self.mask[y,x])

    def crosses(self, a, b):
        if self.contains(a) or self.contains(b):
            return True
        # Split at cell boundaries so even a short diagonal through a corner is detected.
        breaks = [[0., 1.]]
        for start, end in zip(a, b):
            if start != end:
                low, high = sorted((start, end))
                lines = np.arange(np.floor(low/STEP)+1, np.ceil(high/STEP))*STEP
                breaks.append((lines-start)/(end-start))
        edges = np.unique(np.concatenate(breaks))
        t = (edges[1:]+edges[:-1])/2
        x = np.floor((a[0]+(b[0]-a[0])*t)/STEP).astype(int)
        y = np.floor((a[1]+(b[1]-a[1])*t)/STEP).astype(int)
        valid = (x>=0)&(x<self.mask.shape[1])&(y>=0)&(y<self.mask.shape[0])
        return bool(self.mask[y[valid],x[valid]].any())


def raster(region):
    # 门槛是照原来那套瓦片的颜色调的。底图换过以后障碍还认这一张，一格都不变（docs/spec/base-map.md）。
    frozen = ROOT/"assets/terrain"/f"{region}_colour.webp"
    if frozen.is_file():
        image = cv2.imdecode(np.fromfile(frozen,np.uint8),1)
        return image, np.ones(image.shape[:2],bool)
    cache = ROOT/"apmap/maps/cache"
    # 首次运行时地图页可能尚未打开，障碍检测也需要完整的底图和覆盖掩码。
    if not all((cache/f"{region}_z7_d2{s}.png").is_file() for s in ("", "_mask")):
        from apmap.bsm.mapdata import build_maps
        build_maps(cache.parent, regions=[region])
    def read(suffix, mode):
        return cv2.imdecode(np.fromfile(cache/f"{region}_z7_d2{suffix}.png",np.uint8),mode)
    return (cv2.resize(read("",1),None,fx=.5,fy=.5,interpolation=cv2.INTER_AREA),
            read("_mask",0)[::2,::2]>0)


@lru_cache(maxsize=3)
def regional(region, scale, buffer_m=BUFFER_M, colony_points=()):
    if region not in ("xysg","fls","xll"):
        return None
    image, valid = raster(region)
    from src.kibo import susu
    targets = [(p.x,p.y) for p in susu.load().points
               if p.region==region and p.category=="kiboHabitat"]
    return Obstacles.extract(image,valid,scale,buffer_m,[*targets,*colony_points],region)


def grid_detour(a,b,allowed,step, *, follow_line=False):
    """局部八邻域 A*；每条连接及简化后的捷径均经过同一判定。"""
    dx_line, dy_line = b[0]-a[0], b[1]-a[1]
    line_length = max(dist(a,b), 1e-9)
    queue = [(dist(a,b),0.,a)]
    parent = {a:None}
    best = {a:0.}
    while queue and len(best)<18000:
        _,g,u = heappop(queue)
        if g != best[u]:
            continue
        if dist(u,b)<step*3 and allowed(u,b):
            path = [b,u]
            while parent[u] is not None:
                u = parent[u]
                path.append(u)
            path.reverse()
            result = []
            i = 0
            while i<len(path)-1:
                j = len(path)-1
                while j>i+1 and not allowed(path[i],path[j]):
                    j -= 1
                result.append(path[j])
                i = j
            return result[:-1]
        for dx,dy in ((1,0),(-1,0),(0,1),(0,-1),(1,1),(1,-1),(-1,1),(-1,-1)):
            v = (u[0]+dx*step,u[1]+dy*step)
            cost = dist(u,v)
            if follow_line:
                offset = abs(dx_line*(v[1]-a[1]) - dy_line*(v[0]-a[0]))/line_length
                cost *= 1 + offset/step
            new = g+cost
            if new < best.get(v,float("inf")) and allowed(u,v):
                parent[v],best[v] = u,new
                heappush(queue,(new+dist(v,b),new,v))
    return None
