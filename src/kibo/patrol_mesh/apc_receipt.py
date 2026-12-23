"""开发机三维实测回执。没有网络请求，原始定位、目标编号、反馈均不落盘。"""
from dataclasses import dataclass
from hashlib import sha256
from math import dist, isfinite
from pathlib import Path
import json
import os
import time
import uuid


def check(ok):
    if not ok:
        raise ValueError("实测回执证据不足")


def enabled_folder():
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        return None
    config = Path(base) / "ok-kibo-progress" / "mesh-source.json"
    if not config.is_file() or config.is_symlink() or config.stat().st_size > 4096:
        return None
    data = json.loads(config.read_bytes())
    check(set(data) == {"schema", "folder"} and data["schema"] == "mesh-source-v1")
    folder = Path(data["folder"])
    check(folder.is_absolute() and folder.is_dir() and folder.resolve() == folder)
    return folder


def plan(folder):
    path = folder / "apc-network.json"
    check(not path.is_symlink() and 0 < path.stat().st_size <= 8 * 1024 * 1024)
    return path.read_bytes()


@dataclass(frozen=True)
class ScanFeedback:
    """现场识别器返回的正反馈。帧时间用与 Capture.frame 相同的时钟。"""
    generation: int
    region: str
    frame: float
    ids: tuple
    confirmed: bool
    before: float | None = None
    triggered: float | None = None
    lit_before: bool | None = None


class Receipt:
    @classmethod
    def open(cls, flight):
        if flight.simulation is not False or flight.cal.verified is not True:
            return None
        # 只有 apc_local.load 验过版本、网格和体素的地形才挂接来源目录。
        source = getattr(flight.terrain, "verified_folder", None)
        if source is None:
            return None
        folder = enabled_folder()
        if folder is None:
            return None
        raw = plan(folder)
        if source != folder:
            check(plan(source) == raw)
        network = json.loads(raw)
        check(network["executable"] is False and network["version"] == folder.name
              and flight.terrain.mesh.version == folder.name)
        return cls(folder, sha256(raw).hexdigest(), network)

    def __init__(self, folder, digest, network):
        self.folder, self.digest = folder, digest
        self.token = uuid.uuid4().hex
        self.sites = {}
        self.sections = []
        self.unplanned = {}
        self.scanned = set()
        self.started = False
        self.anchor = None
        self.last_feedback = 0.
        for region in ("xysg", "fls"):
            check(network[region]["region"] == region)
            self.unplanned[region]=len(network[region].get("missing",()))
            for index,leg in enumerate(network[region]["legs"]):
                indices=set()
                entry = leg["entry"]
                check(isinstance(entry["station"], str) and entry["station"]
                      and type(entry["y"]) in (float, int) and isfinite(entry["y"]))
                heights = {}
                for start, end, y in leg["spans"]:
                    for node in leg["route"][start:end+1]:
                        heights.setdefault(tuple(node), set()).add(y)
                for visit in leg["visits"]:
                    x, z = visit["node"]
                    for sid in visit["ids"]:
                        key = (region, sid)
                        check(key not in self.sites)
                        indices.add(len(self.sites))
                        self.sites[key] = (len(self.sites), (8*x + 4., 8*z + 4.), heights[x, z])

                self.sections.append((region,index,entry["station"],indices))

    def remaining(self, region, *, locked=(), failed=()):
        """只汇总当前轮次的待扫数。失败站和锁定站均不能记作已扫。"""
        check(region in self.unplanned)
        ready=[]
        deferred=confirmed=0
        for area,index,station,indices in self.sections:
            if area!=region:
                continue
            count=len(indices-self.scanned)
            confirmed+=len(indices)-count
            if not count:
                continue
            if station in locked or index in failed:
                deferred+=count
            else:
                ready.append((index,count))
        ready.sort(key=lambda pair:(-pair[1],pair[0]))
        missing=self.unplanned[region]
        pending=missing+deferred+sum(n for _,n in ready)
        return dict(ready=ready,deferred=deferred,unplanned=missing,confirmed=confirmed,
                    pending=pending,complete=pending==0 and confirmed>0,executable=False)

    def write(self, scanned):
        check(enabled_folder() == self.folder and sha256(plan(self.folder)).hexdigest() == self.digest)
        base = self.folder / "apc-flight-events"
        dest = base / self.digest
        for directory in (base, dest):
            directory.mkdir(exist_ok=True)
            check(directory.resolve() == directory)
        target = dest / (self.token + ".json")
        temp = dest / (uuid.uuid4().hex + ".pending")
        record = {"schema":"mesh-run-v1", "network_sha256":self.digest,
                  "at":int(time.time()), "scanned":sorted(scanned)}
        # 每趟各自原子替换，发布进程按趟次统计，跨进程无需争抢汇总文件。
        try:
            with temp.open("x", encoding="ascii") as stream:
                json.dump(record, stream, separators=(",", ":"))
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
        self.scanned = scanned
        self.started = True

    def action(self, flight):
        fix = flight.last
        check(flight.simulation is False and flight.cal.verified is True
              and type(fix.epoch) is int and fix.epoch > 0
              and 0 <= time.monotonic() - fix.time <= .65 and fix.time > flight.origin)
        if not self.started:
            self.write(set())
        self.anchor = (fix.epoch, flight.origin, fix.time)

    def scan(self, flight, observer, feedback):
        # 仅消费已通过实机观察器的连续定位。切人、到达或停留本身都不是扫描反馈。
        from .apc_entry import Stationary
        fix = flight.last
        check(self.started and flight.simulation is False and flight.cal.verified is True
              and fix is not None and flight.pending is None and fix.confirmed is True
              and self.anchor == (fix.epoch, flight.origin, fix.time))
        check(isinstance(feedback, ScanFeedback) and feedback.confirmed is True
              and feedback.region == fix.region and type(feedback.generation) is int
              and feedback.generation == fix.epoch and type(feedback.frame) in (float, int)
              and isfinite(feedback.frame) and feedback.frame > self.last_feedback
              and isinstance(feedback.ids, tuple) and feedback.ids
              and all(isinstance(k,str) and k.strip() for k in feedback.ids)
              and len(set(feedback.ids))==len(feedback.ids)
              and feedback.lit_before is False
              and all(type(x) in (float,int) and isfinite(x) for x in (feedback.before,feedback.triggered))
              and self.last_feedback<feedback.before<feedback.triggered<feedback.frame
              and feedback.frame-feedback.before<=.65)
        check(isinstance(observer, Stationary) and observer.terrains[fix.region] is flight.terrain)
        frames = list(observer.samples)
        wall, mono = time.time(), time.monotonic()
        observer.finish(wall)
        first, last = frames[0][0], frames[-1][0]
        check(first.generation == fix.epoch and first.region == fix.region and first.mounted is True
              and first.frame <= feedback.before and feedback.frame <= last.frame
              and {feedback.before,feedback.frame}.issubset({f.frame for f,_,_ in frames}) and 0 <= wall-feedback.frame <= .65
              and 0 <= frames[0][2]-fix.time <= .65 and 0 <= mono-frames[-1][2] <= .65
              and mono-flight.origin <= 60 and abs((wall-first.frame)-(mono-frames[0][2])) <= .75)
        error = flight.error + flight.drift*(mono-fix.time)
        check(0 <= error <= flight.max_error)
        hits = [self.sites[fix.region, sid] for sid in feedback.ids]
        for capture, _, _ in frames:
            check(capture.valid is True and dist(capture.xy, fix.xy)*fix.scale <= 1.5)
            xy = flight.terrain.mesh.world(*capture.xy)
            height = flight.y - flight.terrain.ground(capture.xy)
            check(flight.clearance <= height-error and height+error <= flight.limit)
            check(all(dist(xy, site) <= 2. and min(abs(y-flight.y) for y in levels) + error <= flight.max_error
                      for _,site,levels in hits))
        check(not observer.cancelled())
        updated = self.scanned.union(i for i,_,_ in hits)
        if updated != self.scanned:
            self.write(updated)
        self.last_feedback = feedback.frame
        return True
