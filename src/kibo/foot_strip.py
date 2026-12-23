"""原生 PC 短距离地面核对。仅消费目录、网格和体素，无输入通道。"""
from math import ceil, cos, dist, sin, tau
from unicodedata import normalize

from . import foot_kernel, patrol
from .air_line import crosses_caution, projected
from .patrol_mesh.apc_flight import coordinate, finite, require
from .patrol_mesh.corridor import bands as voxel_bands, overlap
from .patrol_mesh.guard import intervals, subtract

TYPES = ("transfer", "subTransfer")


def stopped():
    return False


def name_key(text):
    require(isinstance(text, str) and text.isprintable(), "站点名称无效")
    return "".join(c for c in normalize("NFKC", text).casefold() if c.isalnum())


def unique_station(catalog, region, sid):
    """仅判断静态目录身份。不从相似名字、缺字或同名条目推断真实菜单选项。"""
    require(region in patrol.REGIONS and isinstance(sid, str) and sid.strip(), "区域或编号不明")
    records = [p for p in catalog.points if p.region == region and p.category == "transfer"]
    selected = [p for p in records if p.sid == sid]
    require(len(selected) == 1, "站点编号缺失或重复")
    station = selected[0]
    require(station.sub in TYPES and coordinate((station.x, station.y)), "过图入口或无效站点")
    key = name_key(station.name)
    require(key and sum(name_key(p.name) == key for p in records) == 1, "站点名称缺失或不唯一")
    return station


def ring(center, scale, radius):
    require(coordinate(center) and finite(scale, radius) and scale > 0 and 0 <= radius <= 15., "偏移参数无效")
    if radius == 0.:
        return (tuple(center),)
    return tuple((center[0] + radius*cos(k*tau/8)/scale, center[1] + radius*sin(k*tau/8)/scale)
                 for k in range(8))


def dry(t, blocked, point):
    require(coordinate(point) and t.allowed(point, point), "超出允许范围")
    require(not crosses_caution(t, blocked, point, point), "与避让区相交")
    return t.ground(point)  # 所有命中必须是同一高度的非水面。


def walk_strip(t, volumes, blocked, start, end, cancel=stopped):
    """中心脚下或短步行带。横向每半米、纵向每四分之一米检查，逐米查三角面及体素。"""
    require(coordinate(start) and coordinate(end), "起终点无效")
    length = dist(start, end) * t.scale
    require(0 <= length <= 15.000001 and t.allowed(start, end), "地面核对范围无效")
    require(not crosses_caution(t, blocked, start, end), "步行带与避让区相交")
    rows = []
    steps = ceil(length*4)
    sx, sy = (0., 0.) if not steps else ((end[0]-start[0])/steps, (end[1]-start[1])/steps)
    dx, dy = (1./t.scale, 0.) if not steps else ((end[0]-start[0])/length, (end[1]-start[1])/length)
    centers = []
    for i in range(steps+1):
        require(not cancel(), "已取消")
        x, y = start[0]+sx*i, start[1]+sy*i
        centers.append(projected(t.mesh, (x, y)))
        samples = [(x-dy*d, y+dx*d) for d in (-1., -.5, 0., .5, 1.)]
        if not steps:
            samples.extend([(x-dx*d, y-dy*d) for d in (-1., -.5, .5, 1.)])
        heights = [dry(t, blocked, p) for p in samples]
        require(all(abs(a-b) <= .32 for a, b in zip(heights[:4], heights[1:5])), "横坡或台阶")
        if not steps:
            require(max(heights)-min(heights) <= .5, "脚下高差")
        if rows:
            require(all(abs(a-b) <= .64*length/steps for a, b in zip(heights, rows[-1])), "纵坡或台阶")
        rows.append(heights)
    for i in range(0, max(1, steps), 4):
        require(not cancel(), "已取消")
        j = min(steps, i+4)
        lo, hi = min(map(min, rows[i:j+1])), max(map(max, rows[i:j+1]))
        raw_sets = [voxel_bands(v, centers[i], centers[j], 1.) for v in volumes]
        require(all(spans is not None for spans in raw_sets), "近地体素缺失")
        faces = intervals(t.mesh, centers[i], centers[j], 1.)
        patch = foot_kernel.Patch(None, lo, hi, 0.)
        sets = []
        for v, spans in zip(volumes, raw_sets, strict=True):
            if any(a <= lo+.5 and b >= hi+2.5 for a, b in spans or ()):
                sets.append(spans)
                continue
            adjusted = foot_kernel.quantized_spans(v, spans, patch,
                                                   centers[i], centers[j], 1., faces)
            sets.append(spans if adjusted is None else adjusted)
        open_bands = subtract(overlap(sets), faces)
        require(any(foot_kernel.fits_clearance((a, b), lo+.5, hi+2.5)
                    for a, b in open_bands or ()), "近地净空不足")
