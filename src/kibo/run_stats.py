"""离线录像分段、轨迹速度和整段耗时标定。"""
import json
import re
from dataclasses import dataclass, field
from math import dist
from statistics import median

HEADER = re.compile(r"第 (\d+)/(\d+) 段：full-([a-z]+)-\d+\.json，(\d+) 个点")


def records(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                yield json.loads(line)
            except ValueError:
                continue


@dataclass
class Attempt:
    run: str
    index: int
    total: int
    region: str
    count: int
    start: float
    end: float
    closed: bool = False
    samples: list = field(default_factory=list)
    events: list = field(default_factory=list)


def attempts(root):
    for log in sorted(root.glob("*/log.jsonl")):
        current = None
        for row in records(log):
            event = row.get("event", "")
            header = HEADER.search(event)
            if header:
                if current:
                    current.end = row["t"]
                    current.closed = True
                    yield current
                i, n, region, count = header.groups()
                current = Attempt(log.parent.name, int(i), int(n), region, int(count), row["t"], row["t"])
            elif current:
                current.end = row["t"]
                if event:
                    current.events.append((event, current.samples[-1] if current.samples else None))
                    current.closed |= "整图全部跑完" in event
                elif row.get("located") and row.get("region") == current.region:
                    current.samples.append(row)
        if current:
            yield current


def xy(row):
    return row["x"], row["y"]


def motion(attempt, scale):
    meters = seconds = 0.
    for a, b in zip(attempt.samples, attempt.samples[1:]):
        dt = b["t"] - a["t"]
        length = dist(xy(a), xy(b)) * scale
        if a.get("mounted") and b.get("mounted") and 0 < dt <= 3 and length <= 30 * dt:
            meters += length
            seconds += dt
    return meters, seconds


def geometry(coords, stations, scale):
    hop = min(dist(t, coords[0]) for t in stations) * scale
    return hop + sum(dist(a, b) * scale for a, b in zip(coords, coords[1:])), hop


def historical_lengths(attempts_, routes, stations, scale):
    result = {}
    folders = [routes, routes / "old", *sorted((routes / "old").glob("*/"))]
    for a in attempts_:
        key = a.total, a.index, a.count
        if key in result:
            continue
        for folder in folders:
            files = sorted(folder.glob(f"full-{a.region}-*.json"))
            if len(files) != a.total:
                continue
            path = folder / f"full-{a.region}-{a.index:02d}.json"
            if path in files:
                coords = [xy(w) for w in json.loads(path.read_text(encoding="utf-8"))["waypoints"]]
                if len(coords) == a.count and coords:
                    result[key] = geometry(coords, stations, scale)
                    break
    return result


def calibration(group, lengths):
    meters = seconds = 0.
    setup = []
    for a in group:
        length = lengths.get((a.total, a.index, a.count))
        if not (length and a.samples and a.closed and a.samples[-1]["target"] >= a.count - 1):
            continue
        startup = a.samples[0]["t"] - a.start
        elapsed = a.end - a.start - startup
        if elapsed > 0:
            meters += length[0]
            seconds += elapsed
            setup.append(startup)
    return (meters / seconds, median(setup)) if seconds and meters else (8., 10.)

