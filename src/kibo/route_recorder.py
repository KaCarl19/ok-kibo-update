"""手飞轨迹的分段、折线简化及路线导出。"""
import json
import math
import re
from pathlib import Path


def build_strokes(samples, m_per_px):
    strokes = []
    split = True
    region = None
    for sample in samples:
        if sample.get("loading"):
            split = True
            continue
        if not sample.get("located") or not sample.get("region"):
            continue
        region = region or sample["region"]
        if sample["region"] != region:
            continue
        point = (sample["x"], sample["y"])
        if split or math.dist(strokes[-1][-1], point) * m_per_px > 150:
            strokes.append([])
            split = False
        if not strokes[-1] or point != strokes[-1][-1]:
            strokes[-1].append(point)
    return strokes


def simplify(points, m_per_px):
    """以有限线段计算 Douglas–Peucker 误差，保留折返；稀疏区间补点。"""
    if len(points) < 2:
        return list(points)
    keep = {0, len(points) - 1}
    stack = [(0, len(points) - 1)]
    while stack:
        first, last = stack.pop()
        x, y = points[first]
        dx, dy = points[last][0] - x, points[last][1] - y
        length2 = dx * dx + dy * dy
        worst = 8 / m_per_px
        corner = None
        for i in range(first + 1, last):
            px, py = points[i]
            u = min(1, max(0, ((px-x)*dx + (py-y)*dy) / length2)) if length2 else 0
            error = math.hypot(px-x-u*dx, py-y-u*dy)
            if error > worst:
                worst, corner = error, i
        if corner is not None:
            keep.add(corner)
            stack.extend(((first, corner), (corner, last)))
    result = [points[0]]
    for i in sorted(keep)[1:]:
        a, b = result[-1], points[i]
        steps = math.ceil(math.dist(a, b) * m_per_px / 60)
        for j in range(1, steps):
            result.append((a[0]+(b[0]-a[0])*j/steps, a[1]+(b[1]-a[1])*j/steps))
        if a != b:
            result.append(b)
    return result


def to_route_dict(name, region, strokes, m_per_px):
    return {"name": name, "source": "drawn", "region": region, "waypoints": [
        dict(x=x, y=y, stroke_start=i == 0, scan=False, mount=True)
        for stroke in strokes for i, (x, y) in enumerate(simplify(stroke, m_per_px))
    ]}


def _write_new(path, data):
    stream = path.open("x", encoding="utf8")
    try:
        with stream:
            json.dump(data, stream, ensure_ascii=False)
    except BaseException:
        path.unlink()
        raise


def save_recording(folder, name, region, samples, scale):
    strokes = build_strokes(samples, scale)
    route = to_route_dict(name, region, strokes, scale)
    count = len(route["waypoints"])
    if count < 2:
        return None
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)[:100].strip(" .") or "录制"
    if Path(stem).is_reserved():
        stem = "_" + stem
    index = 1
    while True:
        base = stem if index == 1 else f"{stem}_{index}"
        path = folder / (base + ".json")
        track = folder / (base + ".track.json")
        index += 1
        if path.exists():
            continue
        try:
            _write_new(track, {"region": region, "m_per_px": scale, "samples": samples})
        except FileExistsError:
            continue
        try:
            _write_new(path, route)
        except FileExistsError:
            track.unlink()
            continue
        except BaseException:
            track.unlink()
            raise
        distance = sum(math.dist(a, b) for stroke in strokes for a, b in zip(stroke, stroke[1:]))
        return path, count, distance * scale
