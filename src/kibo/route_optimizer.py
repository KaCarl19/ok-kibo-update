"""整图路线用哪一套（pick）；跑图时在后台优化整图路线：跑第一张图时优化第二张图，第一张跑完后优化第一张（下次开跑换上）。

优化在低优先级、无窗口的子进程里做（tools/optimize_region.py），结果先放暂存目录，
写好 READY 标记后由跑图任务在进这张图前、或下次开跑时换上；旧路线移到 routes/old/。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from src.kibo.ai_control import retry_busy
from src.kibo.place_text import MAPS

ROOT = Path(__file__).resolve().parents[2]
NO_WINDOW = 0x08000000
BELOW_NORMAL = 0x00004000
RECORDED, DESIGNED = "full", "designed"     # 随包的两套整图路线：主人手飞录制的；自动排好的，要有真实地形才飞得准
REPLAY = re.compile(r'"replay"\s*:\s*true')
SEGMENTS = "segments.json"                  # 随包那套每张图一共几段
HALF = "收到一半"                            # 跟在标记后面：正把用户的那套收起来，还没收完


def _text(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def replayed(path):
    """照着线飞的：主人手飞录制的（带 actions），或者自动排好的（replay）。不拿自动规划的去换它，跑的时候也不换坐骑。"""
    text = _text(path)
    return '"actions"' in text or REPLAY.search(text) is not None


def _blind(text):
    """只有航点、没录升降的：没有真实地形就不知道该飞多高。玩家自己录的带着离地高度、低头角度，一路平飞也算录过，照飞。"""
    return re.search(r'"(actions|heights|horizon)"', text) is None and REPLAY.search(text) is not None


def shipped(root, kind, region):
    """随包的一套。盖着装、升级时旧版多出来的分段文件不会被删掉（旧版弗利斯 22 段、新版 5 段），不混用：只认照着线飞的那几段；
    同一个文件夹的 segments.json 写着这张图一共几段的，后面的都是旧版剩下的（1.2.5 新芽 9 段、1.2.6 是 5 段）。"""
    folder = Path(root) / "assets" / "routes" / kind
    files = sorted(folder.glob(f"full-{region}-*.json"))
    try:
        whole = json.loads(_text(folder / SEGMENTS) or "{}").get(region)
    except (ValueError, AttributeError):
        whole = None
    if type(whole) is int and whole > 0:
        ours = {f"full-{region}-{k:02d}.json" for k in range(1, whole + 1)}
        files = [f for f in files if f.name in ours]
    return [f for f in files if replayed(f)] or files


def _stamp(files, newline=b"\n"):
    """一套路线的指纹，写在 full-<图>.bundled 里：记着软件上次放进来的是哪一套、哪一版。不管换行：同一个提交检出两份，换行可以不一样。"""
    digest = hashlib.sha1()
    for f in files:
        digest.update(f.name.encode("utf-8"))
        digest.update(f.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", newline))
    return digest.hexdigest()


def _stamps(files):
    """认标记时两种都算：以前的标记是照文件原样的换行算的。"""
    return {_stamp(files, newline) for newline in (b"\n", b"\r\n")}


def _same(some, others):
    """是不是同一套。按内容比，不管换行写成哪种：主人电脑上的是 CRLF，随包的是 LF。"""
    read = lambda files: {f.name: f.read_bytes().replace(b"\r\n", b"\n") for f in files}
    return read(some) == read(others)


def _shelve(files, old, region):
    """收进 old/。那里有同名的就另开一个带时间的文件夹：收起来的东西永远不覆盖。"""
    target, day, n = old, f"{region}_{time.strftime('%Y%m%d_%H%M%S')}", 1
    while any((target / f.name).exists() for f in files):
        target, n = old / (day if n == 1 else f"{day}-{n}"), n + 1
    _move(files, target)


def _move(files, target):
    """只改名，不拷：被别的程序占着就停在这一个，不会两边各留一份。"""
    for f in files:
        target.mkdir(parents=True, exist_ok=True)
        retry_busy(os.replace, f, target / f.name)


def _put(files, folder):
    """一个一个写全了再改成正式的名字：断在哪，都不会留下半个文件。"""
    folder.mkdir(parents=True, exist_ok=True)
    for f in files:
        shutil.copy2(f, folder / f"{f.name}.new")
        retry_busy(os.replace, folder / f"{f.name}.new", folder / f.name)


def _note(mark, text):
    """标记也是写全了再换名：只写了一半的，会被当成旧版的。"""
    draft = mark.with_name(f"{mark.name}.new")
    draft.write_text(text, encoding="utf-8")
    retry_busy(os.replace, draft, mark)


def _noted(mark):
    """(放进来的是哪一套, 是不是正收到一半)。读不出来要抛出去，不能当成没有：那样用户的那套会被当成旧的收走。"""
    try:
        seen, _, half = retry_busy(mark.read_text, encoding="utf-8", errors="ignore").strip().partition(" ")
        return seen, half == HALF
    except FileNotFoundError:
        return "", False


def _drop(files):
    for f in files:
        retry_busy(f.unlink)


def pick(root, region, exact, log=print):
    """这张图这一趟飞随包的哪一套，放进 user_data/routes，返回每段的文件；没有随包路线就原样返回现在放着的。

    exact：这一趟真的会按真实地形飞。是就用自动排好的，不是就用录制的，所以数据包后来才装好，会自己换过来。
    用户自己放的、改过的：飞得了就照飞；没有地形飞不准的先收起来，有了再放回去。随包路线出了新版照旧换上，用户的收进 old/，不删。
    断在哪一步，下一趟都接得上：标记后面跟着「收到一半」，是用户的还没收完；没有标记，是用户的已经收好、正在换。"""
    folder = Path(root) / "user_data" / "routes"
    sets = {kind: shipped(root, kind, region) for kind in (DESIGNED, RECORDED)}
    now, want = sorted(folder.glob(f"full-{region}-*.json")), DESIGNED if exact and sets[DESIGNED] else RECORDED
    if not sets[want]:
        return now
    mark, old, name = folder / f"full-{region}.bundled", folder / "old", MAPS[region]
    aside, (seen, half) = old / f"{region}-mine", _noted(mark)
    if half:                                        # 上次把用户的收到一半就断了：接着收完，再照常挑
        _shelve([aside / f.name for f in now if (aside / f.name).exists()], old, region)       # 断了以后用户又放过一遍：先收着的让开，不盖掉
        _move(now, aside)
        _drop([mark])
        seen, now = "", []
    current = any(seen in _stamps(files) for files in sets.values() if files)                  # 随包的没出新版
    copied, touched = any(_same(now, files) for files in sets.values()), seen not in _stamps(now)          # 放着的和随包的一样；放着的不是软件上次放的
    kept, back = sorted(aside.glob("*.json")), []
    if seen and kept and _same(kept, [folder / f.name for f in kept if (folder / f.name).exists()]):       # 上次已经放回去了，只是没收拾完
        _drop(kept)
        kept = []
    due = bool(kept and exact and (current or not seen))        # 收着的该放回来了
    if now and _same(now, sets[want]) and not due:
        if not current or want == DESIGNED and touched:         # 没有地形、放着的正好是用户自己换回来的录制那套：标记不动，有地形了照样飞他的
            _note(mark, _stamp(sets[want]))
        return now
    if now and current and touched and (exact or not copied):   # 用户改过，或者能贴地飞却自己换回了录制的
        blind = any(_blind(_text(f)) for f in now)
        if exact or not blind:
            if want == DESIGNED and not blind:
                log(f"{name}的整图路线你改过或者换过，照你的飞。想用自动排好的那套，把 user_data/routes 里的 full-{region}-*.json 挪走。")
            return now
        _shelve(kept, old, region)                  # 上次收着没放回去的
        _note(mark, f"{seen} {HALF}")
        _move(now, aside)
        said, now, kept = f"{name}：你放的整图路线要有真实地形才飞得准，这一趟先收进 routes/old/{aside.name}，照录制的飞。有地形了会自己放回来。", [], []
    elif due:
        back, said = kept, f"{name}又能按真实地形飞了，把你放的整图路线放回来。"
    elif now and not copied and seen:
        said = f"软件带的{name}整图路线换了新的，旧的 {len(now)} 段收进 routes/old。"
    else:
        said = f"{name}的整图路线用{'自动排好的那套，按真实地形飞' if want == DESIGNED else '录制好的那套'}（{len(sets[want])} 段）。"
        if now and not copied:
            said += f"原来放着的 {len(now)} 段收进 routes/old。"
    mark.unlink(missing_ok=True)                    # 先撕掉标记：换到一半断电，下次从头来
    if copied and any(_same(now, [place / f.name for f in now if (place / f.name).exists()]) for place in (old, *old.glob("*/"))):
        _drop(now)                                  # old/ 里已经有一模一样的一份，不用再收
    else:
        _shelve(now, old, region)
    if kept and seen and not current:               # 录制的那套出了新版：替用户收着的也不再自动放回来，要告诉他
        _shelve(kept, old, region)
        said += f"替你收着的那 {len(kept)} 段也挪进了 routes/old，不会再自己放回来，要飞就再拷一次。"
    _put(back or sets[want], folder)
    _note(mark, _stamp(sets[want]))
    _drop(back)
    log(said)
    return sorted(folder.glob(f"full-{region}-*.json"))


def choose(root, region, exact, log=print, clearance=None):
    """这一趟飞哪几个文件。扫描范围和随包那套排的时候不一样、又真能按真实地形飞的，照现在的范围现排（sweep_plan）；
    用户自己放的、改过的照旧飞他的。没排成的照旧飞随包那套。clearance：设的离地几米。"""
    from src.kibo import sweep_plan
    files = pick(root, region, exact, log)
    if not exact or not sweep_plan.wanted() or not files or not _same(files, shipped(root, DESIGNED, region)):
        return files
    return sweep_plan.files(region, min(80., max(5., float(clearance or 15.))), log) or files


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
        """整图路线是照着线飞的，录制的、自动排好的都算：不用自动规划去换它（源码环境跑完一圈会被换回旧式路线，2026-12-11 审查）。"""
        folders = [self.root / "assets" / "routes" / kind for kind in (RECORDED, DESIGNED)] + [self.routes]
        return any(replayed(f) for folder in folders for f in folder.glob(f"full-{region}-*.json"))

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
