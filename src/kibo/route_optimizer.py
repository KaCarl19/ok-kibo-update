"""跑图时在后台优化整图路线：跑第一张图时优化第二张图，第一张跑完后优化第一张（下次开跑换上）。

优化在低优先级、无窗口的子进程里做（tools/optimize_region.py），结果先放暂存目录，
写好 READY 标记后由跑图任务在进这张图前、或下次开跑时换上；旧路线移到 routes/old/。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NO_WINDOW = 0x08000000
BELOW_NORMAL = 0x00004000


def meta_file(folder: Path, region: str) -> Path:
    """这套路线规划时绕开了哪些常卡点（用来判断要不要重新规划）。"""
    return Path(folder) / f"full-{region}.avoid.json"


def avoid_key(avoid):
    return sorted([round(x), round(y), round(r)] for x, y, r in avoid)


class RouteOptimizer:
    def __init__(self, root: Path = ROOT, popen=subprocess.Popen, log=print):
        self.root = Path(root)
        self.routes = self.root / "user_data" / "routes"
        self.popen, self.log = popen, log
        self.jobs = {}

    def staging(self, region):
        return self.routes / "staging" / region

    def replay(self, region):
        """随包路线是主人手飞录制（带 actions）：不用自动规划去换它（源码环境跑完一圈会被换回旧式路线，2026-12-11 审查）。"""
        for f in (self.root / "assets" / "routes" / "full").glob(f"full-{region}-*.json"):
            try:
                if '"actions"' in f.read_text(encoding="utf-8"):
                    return True
            except OSError:
                continue
        return False

    def start(self, region):
        """后台开始优化这张图；已经在跑就不重复开。安装包不带 tools/plan_full.py，不优化。"""
        if self.replay(region):
            return False
        if not (self.root / "tools" / "plan_full.py").is_file():
            return False
        if (self.staging(region) / "READY").is_file():
            return False
        job = self.jobs.get(region)
        if job is not None and job.poll() is None:
            return False
        python = self.root / ".venv" / "Scripts" / "python.exe"
        if not python.exists():
            python = Path(sys.executable)
        self.jobs[region] = self.popen(
            [str(python), "-m", "src.kibo.route_optimizer", region],
            cwd=str(self.root), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=NO_WINDOW | BELOW_NORMAL)
        return True

    def busy(self, region):
        job = self.jobs.get(region)
        return job is not None and job.poll() is None

    def apply(self, region) -> bool:
        """暂存目录里有做好的新路线就换上（旧的移到 routes/old/），返回是否换了。"""
        staging = self.staging(region)
        if self.replay(region) or self.busy(region) or not (staging / "READY").exists():
            return False
        new = sorted(staging.glob(f"full-{region}-*.json"))
        if not new:
            return False
        backup = self.routes / "old" / f"{region}_{time.strftime('%Y%m%d_%H%M%S')}"
        backup.mkdir(parents=True, exist_ok=True)
        for old in [*self.routes.glob(f"full-{region}-*.json"), self.routes / f"full-{region}.png",
                    meta_file(self.routes, region)]:
            if old.exists():
                shutil.move(str(old), str(backup / old.name))
        for f in staging.iterdir():
            if f.name != "READY":
                shutil.move(str(f), str(self.routes / f.name))
        (staging / "READY").unlink()
        return True

def planning_key(region, avoid):
    from src.kibo.no_go import definitions
    from src.kibo.terrain import CACHE, approved
    terrain = CACHE / f"{region}.npz"
    from src.kibo.stuck_points import route_history
    blocked,trapped,hazards = route_history(ROOT/"user_data", region)
    import hashlib
    history = json.dumps([sorted(v) for v in (blocked,trapped,hazards)]).encode()
    return {"history": hashlib.sha256(history).hexdigest(), "version": 9, "avoid": avoid_key(avoid), "no_go": definitions(region),
            "terrain": terrain.stat().st_mtime_ns if approved(region) is not None else 0}


def optimize(region):
    from tools import plan_full
    from src.kibo.stuck_points import cluster, planning_avoid, save

    routes = ROOT / "user_data/routes"
    stuck = ROOT / "user_data/stuck_points.json"
    save(cluster(ROOT / "user_data/runs", plan_full.METERS_PER_PIXEL), stuck)
    key = planning_key(region, planning_avoid(stuck, region))
    try:
        previous = json.loads(meta_file(routes, region).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    if previous != key or not any(routes.glob(f"full-{region}-*.json")):
        plan_full.main([region])


if __name__ == "__main__":
    optimize(sys.argv[1])
