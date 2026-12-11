"""从跑图录像（user_data/runs/*/log.jsonl）找经常卡住的地方，给整图规划当「绕开区」。

录像每秒一条位置样本 + 日志事件。受阻/脱困事件取它之前最近一条已定位样本的位置，
按区域在 CLUSTER_M 米内聚类。只读录像，不碰游戏。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from math import dist
from pathlib import Path
from tempfile import NamedTemporaryFile

# 事件文字 → 权重（越严重权重越高）
WEIGHTS = (
    ("无法起飞", 3.0),
    ("定位丢失", 3.0),
    ("没有定位", 3.0),
    ("认不出位置", 3.0),
    ("判定被困", 3.0),
    ("传送脱困", 3.0),
    ("脱困失败", 2.0),
    ("上不了坐骑", 1.0),
    ("无法上坐骑", 1.0),
    # 撞墙（受阻）也算路线不稳定（主人 2026-12-09）：同一处撞 3 次左右就绕开
    ("L3", 2.0),
    ("L2", 1.5),
    ("检测到卡住", 1.0),
    ("L1", 1.0),
)
CLUSTER_M = 30.0
AVOID_SCORE = 3.0   # 累计权重达到这个值才给规划绕开
AVOID_M = 30.0      # 绕开半径（米）；扫描地面半径约 80 米，绕开 30 米不会漏扫


@dataclass
class Spot:
    region: str
    x: float
    y: float
    score: float = 0.0
    events: int = 0
    runs: set = field(default_factory=set)
    segments: set = field(default_factory=set)
    kinds: dict = field(default_factory=dict)

    def add(self, x, y, weight, run, seg, kind):
        n = self.events
        self.x, self.y = (self.x * n + x) / (n + 1), (self.y * n + y) / (n + 1)
        self.events += 1
        self.score += weight
        self.runs.add(run)
        if seg:
            self.segments.add(seg)
        self.kinds[kind] = self.kinds.get(kind, 0) + 1


def event_weight(text):
    for key, weight in WEIGHTS:
        if key in text:
            return key, weight
    return None, 0.0


def read_events(run_dir: Path):
    """[(region, x, y, weight, seg, kind)]：每个受阻/脱困事件配上之前最近的已定位位置。"""
    out = []
    last = None
    try:
        lines = (run_dir / "log.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if "event" in row:
            msg = str(row["event"])
            if "段：full-" in msg or "传送后暂未定位" in msg or "切换到" in msg:
                last = None
            kind, weight = event_weight(msg)
            if weight and last is not None:
                out.append((*last, weight, kind))
                if kind in ("传送脱困", "定位丢失", "没有定位", "认不出位置"):
                    last = None
        elif row.get("located") and row.get("x") is not None and row.get("region"):
            last = (row["region"], float(row["x"]), float(row["y"]), row.get("seg"))
    return [(r, x, y, w, seg, kind) for r, x, y, seg, w, kind in out]


def cluster(runs_root: Path, m_per_px: dict, cluster_m=CLUSTER_M):
    spots: list[Spot] = []
    for run_dir in sorted(p for p in Path(runs_root).iterdir() if p.is_dir()):
        for region, x, y, weight, seg, kind in read_events(run_dir):
            scale = m_per_px.get(region)
            if not scale:
                continue
            near = [s for s in spots if s.region == region and dist((s.x, s.y), (x, y)) * scale <= cluster_m]
            spot = min(near, key=lambda s: dist((s.x, s.y), (x, y))) if near else None
            if spot is None:
                spot = Spot(region, x, y)
                spots.append(spot)
            spot.add(x, y, weight, run_dir.name, seg, kind)
    return sorted(spots, key=lambda s: -s.score)


def save(spots, path: Path, min_score=AVOID_SCORE, avoid_m=AVOID_M):
    rows = [dict(region=s.region, x=round(s.x, 1), y=round(s.y, 1), radius_m=(45 if {"定位丢失", "没有定位", "认不出位置"} & s.kinds.keys()
                 else 35 if sum(s.kinds.get(k, 0) for k in ("上不了坐骑", "无法上坐骑")) >= 2 else avoid_m), score=round(s.score, 2),
                 events=s.events, runs=len(s.runs)) for s in spots if s.score >= min_score]
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        json.dump(rows, stream, ensure_ascii=False, indent=1)
    tmp.replace(path)  # 跑图任务/后台优化可能同时读，整体替换
    return rows


def planning_avoid(path, region):
    zones = load_avoid(path, region)
    # 主人离线匹配复核过的位置；此次录像没有留下可归因的失定位事件。
    if region == "xysg" and not any(dist((x, y), (4116, 5714)) < 1 for x, y, _ in zones):
        zones.append((4116., 5714., 45.))
    return zones


STATIC_FLIGHT_SPOTS = {
    "xysg": ((4408, 5212), (5226, 3976), (2450, 4165)),
    "fls": ((4264, 4110), (2412, 5022), (4230, 5798)),
}


def load_avoid(path: Path, region: str):
    """规划用：[(x, y, 半径米)]。文件没有或坏了就返回空。"""
    try:
        rows = json.loads(Path(path).read_text(encoding="utf-8"))
        return [(float(r["x"]), float(r["y"]), float(r.get("radius_m", AVOID_M)))
                for r in rows if r.get("region") == region]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def route_history(root, region):
    """旧日志仅在相同编号的存档路线一致时归属到有向边。"""
    import re
    from src.kibo.run_stats import HEADER
    from collections import Counter, defaultdict
    from src.kibo.route import Route
    routes = root / "routes"
    versions = defaultdict(list)
    for f in routes.rglob(f"full-{region}-*.json"):
        if "staging" in f.parts:
            continue
        try:
            versions[f.stem].append([(p.x,p.y) for p in Route.load(f).waypoints])
        except ValueError as error:
            if not isinstance(error.__cause__, PermissionError):
                raise
    walls, traps, narrow = Counter(), Counter(), set()
    hazards = set()
    for log in (root/"runs").glob("*/log.jsonl"):
        edge = None
        count = None
        direct = False
        trapped_episode = None
        last_xy = None
        for line in log.read_text(encoding="utf8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            header = HEADER.search(row.get("event", ""))
            if header:
                count = int(header[4])
                trapped_episode = None
                edge = None
            if row.get("type") == "route_obstacle":
                direct = True
                if row.get("region") == region:
                    observed = tuple(map(tuple,row["edge"]))
                    if row["kind"] in ("L1","L2"):
                        walls[observed] += 1
                    elif row["kind"] == "narrow":
                        narrow.add(observed[1])
                    hazards.add((row["x"],row["y"]))
                continue
            if row.get("type") == "flight":
                edge = tuple(map(tuple,row["edge"])) if row.get("region")==region and row.get("edge") else None
            elif "located" in row:
                edge = None
                last_xy = (row["x"],row["y"]) if row.get("located") and row.get("region")==region else None
                idx = row.get("target")
                seg = re.search(r"第 (\d+)/\d+ 段",row.get("seg") or "")
                if row.get("located") and row.get("region")==region and seg and isinstance(idx,int) and idx>0:
                    lines = versions[f"full-{region}-{int(seg[1]):02d}"]
                    choices = {tuple(path[idx-1:idx+1]) for path in lines if idx<len(path) and len(path)==count}
                    if len(choices)==1:
                        edge = choices.pop()
            msg = row.get("event","")
            if last_xy and event_weight(msg)[1]:
                hazards.add(last_xy)
            if edge != trapped_episode:
                trapped_episode = None
            if not edge or not msg:
                continue
            if not direct and msg.startswith(("L1","L2")):
                walls[edge] += 1
            elif "窄缝无法骑乘" in msg:
                narrow.add(edge[1])
            elif "被困" in msg and ("跳过" in msg or "判定被困" in msg or "传送脱困" in msg):
                if trapped_episode != edge:
                    traps[edge[1]] += 1
                    trapped_episode = edge
    cells_file = root/"terrain_learned"/f"{region}.json"
    if cells_file.exists():
        learned = json.loads(cells_file.read_text(encoding="utf8"))
        cell = learned.get("cell",50)
        hazards.update((c["x"]+cell/2,c["y"]+cell/2) for c in learned["cells"])
    return {e for e,n in walls.items() if n>=5}, narrow | {p for p,n in traps.items() if n>=2}, hazards
