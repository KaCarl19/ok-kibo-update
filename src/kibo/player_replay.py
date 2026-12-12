"""玩家自己的录制 → 可回放的分段路线。

「录制路线」存下飞行轨迹（.json + .track.json）、按键（.keys.json）和画面（frames_*）。这里把它转成和随包整图路线
同一种格式：沿玩家飞过的线走，按玩家的空格/Ctrl 在同样的位置升降，回放前把镜头低到玩家录制时的角度。
左右转向不照搬鼠标：回放按位置沿线自己转（照时间重放鼠标会越偏越远）。只读录制文件，结果写到 <录制名>.replay/。
"""
import bisect
import hashlib
import json
import math
import statistics
from pathlib import Path

from src.kibo.route import Route, Waypoint

VERSION = "1"            # 转换规则变了就改，旧缓存自动重建
MIN_STROKE_POINTS = 3
ACTION_NEAR_M = 40.      # 升降动作离线多远以内归到这一段
HEIGHT_NEAR_M = 40.
HORIZON_MIN_READINGS = 8
HORIZON_RANGE = (.15, .55)   # 画面高度比例；0.5 = 平视，越小越低头
MAX_PAIRS = 600          # 画面对上限（长录制抽样，转换控制在一分钟内）


def owner_actions(keys, samples, press_keys=("Space", "Ctrl"), merge_s=.25):
    """从 100 Hz 按键记录取出每次空格/Ctrl 按住的时段，配上当时的地图位置和是否按着 W。"""
    held, start, episodes = {"W": False}, {}, []
    for t, key, down in sorted(keys.get("events", []), key=lambda e: e[0]):
        if key == "W":
            held["W"] = bool(down)
        if key not in press_keys:
            continue
        if down and key not in start:
            start[key] = (t, not held["W"])
        elif not down and key in start:
            t0, hover = start.pop(key)
            last = next((e for e in reversed(episodes) if e[1] == key), None)
            if last and t0 - last[0] - last[2] <= merge_s:
                last[2] = t - last[0]
            else:
                episodes.append([t0, key, t - t0, hover])
    located = [(s["t"], s["x"], s["y"]) for s in samples if s.get("located") and s.get("x") is not None]
    times = [t for t, _, _ in located]
    result = []
    for t0, key, dur, hover in episodes:
        i = bisect.bisect_left(times, t0)
        near = [located[k] for k in (i-1, i) if 0 <= k < len(located)]
        if not near:
            continue
        nt, x, y = min(near, key=lambda r: abs(r[0]-t0))
        if abs(nt - t0) > 1.5 or dur < .05:
            continue
        result.append({"x": round(x, 1), "y": round(y, 1), "key": "up" if key == "Space" else "down",
                       "dur": round(dur, 2), "hover": bool(hover and key == "Space"), "t": round(t0, 2)})
    return result


def nearest(lines, target):
    """(距离, 第几条线, 第几条边, 垂足)。"""
    best = (math.inf, None, None, None)
    for i, line in enumerate(lines):
        for j, (a, b) in enumerate(zip(line, line[1:])):
            dx, dy = b[0]-a[0], b[1]-a[1]
            size = dx*dx + dy*dy
            t = min(1., max(0., ((target[0]-a[0])*dx + (target[1]-a[1])*dy)/size)) if size else 0.
            foot = a[0]+t*dx, a[1]+t*dy
            distance = math.dist(foot, target)
            if distance < best[0]:
                best = distance, i, j, foot
    return best


def assign_actions(lines, actions, scale, max_m=ACTION_NEAR_M):
    """每个动作归到离它最近的分段（40 米内）；保持录制时间顺序。"""
    out = [[] for _ in lines]
    for a in actions:
        d, i, _, _ = nearest(lines, (a["x"], a["y"]))
        if i is not None and d * scale <= max_m:
            out[i].append(a)
    return out


def held_spans(events, keys=("Space", "Ctrl")):
    """按住空格/Ctrl 的时段（前后放宽）：这时在升降，光流测高和地平线都不准。"""
    spans, down = [], {}
    for t, key, pressed in sorted(events, key=lambda e: e[0]):
        if key not in keys:
            continue
        if pressed:
            down.setdefault(key, t)
        elif key in down:
            spans.append((down.pop(key) - .3, t + .5))
    return spans


def flight_profile(samples, events, frames, m_per_px):
    """录制画面 → (离地读数 [{"x","y","m"}], 地平线比例列表)。与跑图时的视觉测高同一算法。"""
    import cv2
    import numpy as np
    from src.kibo.visual_height import estimate
    files = sorted(Path(frames).glob("*.jpg"))
    stamps = []
    for f in files:
        try:
            stamps.append(float(f.stem))
        except ValueError:
            stamps.append(None)
    pairs = [(f, t) for f, t in zip(files, stamps) if t is not None]
    if len(pairs) < 2:
        return [], []
    files, stamps = [f for f, _ in pairs], [t for _, t in pairs]
    gap = statistics.median(b - a for a, b in zip(stamps, stamps[1:])) or .5
    step = max(1, round(.5 / gap))       # 约 0.5 秒一对，光流才跟得上
    stride = max(1, (len(files) - step) // MAX_PAIRS)
    spans = held_spans(events)
    located = [s for s in samples if s.get("located") and s.get("x") is not None]
    times = [s["t"] for s in located]

    def where(t):
        i = bisect.bisect_left(times, t)
        near = [located[j] for j in (i - 1, i) if 0 <= j < len(located)]
        if not near:
            return None
        s = min(near, key=lambda s: abs(s["t"] - t))
        return (s["x"], s["y"]) if abs(s["t"] - t) < max(.3, gap) else None

    def gray(path):
        image = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return None
        return cv2.cvtColor(cv2.resize(image, (640, 360), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)

    heights, horizons = [], []
    for i in range(0, len(files) - step, stride):
        t0, t1 = stamps[i], stamps[i + step]
        a, b = where(t0), where(t1)
        if not a or not b or any(s < t1 and e > t0 for s, e in spans):
            continue
        distance = math.dist(a, b) * m_per_px
        if not 1 <= distance <= 35 * (t1 - t0):
            continue
        first, second = gray(files[i]), gray(files[i + step])
        if first is None or second is None:
            continue
        reading = estimate(first, second, distance, crop_fraction=1.)
        if reading is None or not math.isfinite(reading.meters):
            continue
        heights.append(dict(x=round(a[0], 1), y=round(a[1], 1), m=round(float(reading.meters), 1)))
        if reading.horizon is not None and HORIZON_RANGE[0] <= reading.horizon <= HORIZON_RANGE[1]:
            horizons.append(reading.horizon)
    return heights, horizons


def _frames_folder(recording, keys):
    name = keys.get("frames")
    if not name:
        return None
    path = Path(name)
    for candidate in (path, recording.parent / path.name):
        if candidate.is_dir():
            return candidate
    return None


def _fingerprint(*paths):
    digest = hashlib.sha1(VERSION.encode())
    for path in paths:
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes() if path.is_file() else b"-")
    return digest.hexdigest()


def build(recording, log=print):
    """转换（有缓存）。返回 (区域, [分段路线文件])；录制不能用时抛 ValueError（中文原因）。"""
    recording = Path(recording)
    if recording.name.endswith((".track.json", ".keys.json")):
        recording = recording.with_name(recording.name.split(".")[0] + ".json")
    if not recording.is_file():
        raise ValueError(f"找不到录制文件：{recording}")
    base = recording.with_suffix("")
    track_path = Path(f"{base}.track.json")
    keys_path = Path(f"{base}.keys.json")
    if not track_path.is_file():
        raise ValueError(f"缺少配套轨迹 {track_path.name}：请选「录制路线」保存的那个 .json")
    folder = recording.with_name(recording.stem + ".replay")
    marker = folder / "source.sha1"
    fingerprint = _fingerprint(recording, track_path, keys_path)
    route = Route.load(recording)
    if marker.is_file() and marker.read_text(encoding="utf-8").strip() == fingerprint:
        cached = sorted(folder.glob("[0-9][0-9].json"))
        if cached:
            return route.region, cached
    track = json.loads(track_path.read_text(encoding="utf-8"))
    scale = float(track.get("m_per_px") or 0)
    if not (scale > 0 and math.isfinite(scale)) or track.get("region") != route.region:
        raise ValueError("录制的地区或比例有误，请重新录制")
    samples = track.get("samples", [])
    keys = json.loads(keys_path.read_text(encoding="utf-8")) if keys_path.is_file() else {}
    lines = [[(w.x, w.y) for w in stroke] for _, stroke in route.strokes() if len(stroke) >= MIN_STROKE_POINTS]
    if not lines:
        raise ValueError("录制里能用的飞行线太短，请至少飞一小段再停止录制")
    actions = owner_actions(keys, samples)
    per_line = assign_actions(lines, actions, scale)
    heights, horizons = [], []
    frames = _frames_folder(recording, keys)
    if frames is not None:
        log("正在分析录制画面（低头角度和离地高度），只在第一次回放时做一次…")
        heights, horizons = flight_profile(samples, keys.get("events", []), frames, scale)
    horizon = round(statistics.median(horizons), 3) if len(horizons) >= HORIZON_MIN_READINGS else None
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.json"):
        old.unlink()
    paths = []
    for i, line in enumerate(lines, 1):
        near = [h for h in heights if nearest([line], (h["x"], h["y"]))[0] * scale <= HEIGHT_NEAR_M]
        path = folder / f"{i:02d}.json"
        Route(f"{recording.stem}-{i:02d}", route.region, [Waypoint(*xy) for xy in line], arrive_m=10.,
              actions=per_line[i-1], heights=near, replay=True, horizon=horizon).save(path)
        paths.append(path)
    marker.write_text(fingerprint, encoding="utf-8")
    angle = f"录制时地平线在画面 {horizon:.0%} 高度处" if horizon is not None else "没能从画面算出低头角度，用这张图的默认角度"
    log(f"录制已转成 {len(paths)} 段回放路线：升降操作 {sum(map(len, per_line))} 次，{angle}")
    return route.region, paths
