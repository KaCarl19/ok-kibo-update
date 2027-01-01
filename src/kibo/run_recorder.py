"""跑图录像：每隔 interval 秒存一帧缩小画面 + 一行状态，事件（日志）也写进同一个 jsonl。

只存本地 `user_data/runs/<北京时间>/`（不提交），供事后逐段分析绕行、受阻、战斗。
frames/000123.jpg 与 log.jsonl 里 {"t":..., "frame":123, ...} 对应。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import deque
from contextlib import suppress
from itertools import islice
from queue import Empty, Full, Queue
from threading import Lock, Thread, current_thread
from types import SimpleNamespace
from datetime import datetime
from pathlib import Path

from src.kibo import run_pictures, scan_range
from src.kibo.records import BEIJING

ROOT = Path("user_data") / "runs"
logger = logging.getLogger(__name__)
_CLOSE_SECONDS = 2.0
KEEP_RUNS = 5            # 画面只留最近这么多趟（主人 2026-12-22 定），日志和小结一直留着


def pictures_of(folder):
    """一趟里存着的画面，一张一张给（os.DirEntry）：趟文件夹、frames、每次下探的 probe_0001_burst。数占多少（p_found.disk_use）和清，都只认这一份。"""
    places = [folder, os.path.join(folder, "frames")]
    try:
        with os.scandir(folder) as found:
            places += [one.path for one in found if re.fullmatch(r"probe_\d+_burst", one.name) and one.is_dir(follow_symlinks=False)]
    except OSError:
        return
    for place in places:
        try:
            with os.scandir(place) as files:
                yield from (one for one in files if os.path.splitext(one.name)[1].lower() in (".jpg", ".png"))
        except OSError:
            continue


def prune(root=ROOT, keep=KEEP_RUNS, writing=None):
    """删掉旧趟的画面，返回 (删了几张, 省了多少字节)。没有画面的趟不占名额；正在写的、放了 keep.txt 的、
    文件夹名不是时间的都不动。2026-12-23 以前每趟另存在旁边 visual_height 里的测高样张，现在没人用，一起删。"""
    root, count, size = Path(root), 0, 0
    if not root.is_dir():
        return 0, 0
    runs = []
    for folder in sorted(root.iterdir(), reverse=True):
        if not re.fullmatch(r"\d{8}_\d{6}", folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        marked = folder / "keep.txt"
        if (writing and folder == Path(writing)) or marked.exists():
            continue
        # 留下的趟只需确认有画面，别把整夜几千张图的路径全存下来。
        limit = 1 if len(runs) < keep else None
        pictures = [Path(one.path) for one in islice(pictures_of(folder), limit)]
        if pictures and not marked.exists():
            runs.append(pictures)
    samples = root.parent / "visual_height"
    spare = [p for p in samples.iterdir() if p.suffix in (".png", ".json")] if samples.is_dir() and not samples.is_symlink() else []
    for pictures in (*runs[keep:], spare):
        for path in pictures:
            try:
                bytes_ = path.stat().st_size
                path.unlink()
            except OSError:
                continue                         # 有人正看着这张：下次再删
            count, size = count + 1, size + bytes_
    if spare:
        with suppress(OSError):                  # 里面还有别的就留着
            samples.rmdir()
    return count, size


def keep_newest(folder, pattern, most, bytes_=None, *, young=0., at_once=50):
    """软件自己一张一张存下来、没有人收的图，只留最近的 most 张，bytes_ 给了的合起来也不超过它。返回删了几张。
    只认名字整个对得上 pattern 的文件；不到 young 秒的不删；删不掉的跳过。一次最多删 at_once 张：攒了几千张的电脑分几次收，免得正开着的游戏卡住。"""
    try:
        with os.scandir(folder) as found:
            files = [(one.stat(), one.path) for one in found if re.fullmatch(pattern, one.name) and one.is_file(follow_symlinks=False)]
    except OSError:
        return 0
    now = time.time()
    # 校时回拨后，原来存的图可能日期在将来。暂时不碰，也别让它们挤掉回拨后新存的图。
    # 文件时刻可能比刚读的系统时钟快十几毫秒。这种要占名额，仍要过了保护时间才能删。
    files = [file for file in files if file[0].st_mtime <= now + 1.]
    files.sort(key=lambda file: file[0].st_mtime, reverse=True)
    spare, total, before = [], 0, now - young
    for n, (stat, path) in enumerate(files):
        total += stat.st_size
        if (n >= most or bytes_ is not None and total > bytes_) and stat.st_mtime <= before:
            spare.append(path)
    gone = 0
    for path in reversed(spare):
        if gone >= at_once:
            break
        with suppress(OSError):
            os.unlink(path)
            gone += 1
    return gone


def _burst_image(frame):
    import cv2
    h, w = frame.shape[:2]
    scale = min(1280 / w, 720 / h)
    if scale >= 1:
        return frame.copy()
    return cv2.resize(frame, (round(w * scale), round(h * scale)))


def _burst_jpeg(image):
    import cv2
    ok, data = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise OSError("密帧编码失败")
    return data.tobytes()


class RunRecorder:
    def __init__(self, root: Path | str = ROOT, interval: float = 1.0, width: int = 640,
                 clock=time.monotonic, now=None):
        stamp = (now or datetime.now(BEIJING)).strftime("%Y%m%d_%H%M%S")
        self.folder = Path(root) / stamp
        (self.folder / "frames").mkdir(parents=True, exist_ok=True)
        self.interval, self.width, self.clock = interval, width, clock
        self.start = clock()
        self.next = 0.0
        self.count = 0
        self.probe_count = 0
        self._loss_start = self._loss_last = None
        self._loss_armed = False
        self._loss_index = self._loss_total = 0
        self._write_lock = Lock()
        self._tick_lock = Lock()
        self._feed_lock = Lock()
        self._hook = None
        self._stopping = False
        self._jobs = Queue(maxsize=3)
        self._worker = None
        self._finisher = None
        self._write_failed = False
        self.listen = None                      # 每写成功一行就把同一个字典交给它，几个线程写也排好了队；它出错就不再叫它
        self._burst = deque(maxlen=30)
        self._burst_next = self.start
        self._log = (self.folder / "log.jsonl").open("a", encoding="utf-8")
        self._storage = run_pictures.share(self.folder)
        if (reach := scan_range.metres()) != scan_range.LOW_M:         # 这一趟按多少米算扫到，头一行写着；没写的是 100。以后从记录补算要看它
            self._write({"scan_m": round(reach)})

    def _write(self, row, *, image=None):
        if self._write_failed or self._stopping and current_thread() is not self._worker:
            return False
        row = {"t": round(self.clock() - self.start, 2), **row}
        with self._write_lock:
            if (self._write_failed or self._log.closed
                    or self._stopping and current_thread() is not self._worker):
                return False
            if image is not None:
                path, data = image
                try:
                    saved = self._storage.write(path, data, event="frame" not in row)
                except OSError:
                    logger.warning("跑图截图未能保存，不写入失效的图片引用", exc_info=True)
                    saved = False
                if not saved:
                    if "frame" not in row:
                        return False
                    row["frame"] = None
                elif "frame" in row:
                    self.count += 1
            if "marked" in row or "special" in row or "kibo_likely" in row:
                self._storage.note(marked=True)
            elif "event" in row or "egg_done" in row or "chest_done" in row or "still" in row or "probe_frame" in row:
                self._storage.note()
            line = json.dumps(row, ensure_ascii=False) + "\n"
            try:
                self._log.write(line)
                self._log.flush()
            except OSError:
                # 尾行可能没有写完。继续追加会把后面的完整记录也拼到这一行。
                self._write_failed = True
                logger.warning("本趟录像日志写入失败，已停止追加，请检查磁盘空间和权限", exc_info=True)
                return False
            if self.listen is not None:
                try:
                    self.listen(row)
                except Exception:
                    self.listen = None
                    logger.warning("旁听跑图记录的出错了，这一趟不再叫它", exc_info=True)
            return True

    def attach_capture(self, service, source=None):
        """旁听本次游戏窗口已发生的取帧；定位线程和任务共享此实例。"""
        try:
            if source is None:
                from src.kibo.map_service import ok_capture
                source = ok_capture()
            if source is None:
                return

            def read(*args, **kwargs):
                frame = original(*args, **kwargs)
                try:
                    self._feed(self.clock(), None, frame, service)
                except Exception:
                    logger.warning("旁听游戏画面失败", exc_info=True)
                return frame

            with self._feed_lock:
                if self._hook or self._stopping:
                    return
                original = source.get_frame
                previous = vars(source).get("get_frame")
                source.get_frame = read
                self._hook = source, read, previous
        except Exception:
            logger.warning("无法旁听游戏画面，使用导航采样", exc_info=True)

    def _feed(self, now, sample, frame, service=None):
        # 留一个位置给下探请求。只传独立副本，后台不访问任务。
        if frame is None or not self._storage.ready() or not self._feed_lock.acquire(False):
            return
        try:
            if self._stopping or self._write_failed or now + 1e-6 < self._burst_next or self._jobs.qsize() >= 2:
                return
            self._burst_next = now + .1
        finally:
            self._feed_lock.release()
        try:
            age = None
            if service is not None:
                from src.kibo.map_service import FIX_STALE_SECONDS
                # 只读最近已发布的定位，不触发 state 的跨日处理或等待地图锁。
                if service._lock.acquire(False):
                    try:
                        fix = service.fix
                        age = time.time() - service.fix_at
                        if fix is not None and service.status == "已定位" and 0 <= age <= FIX_STALE_SECONDS:
                            sample = SimpleNamespace(located=True, region=fix.region,
                                                     x=float(fix.x), y=float(fix.y))
                    finally:
                        service._lock.release()
            meta = dict(t=now - self.start, located=bool(getattr(sample, "located", False)),
                        region=getattr(sample, "region", None),
                        x=getattr(sample, "x", None), y=getattr(sample, "y", None))
            if service is not None:
                meta["fix_age_s"] = age if sample else None
            image = _burst_image(frame)
            with self._feed_lock:
                if (self._stopping or self._write_failed or now + .1 < self._burst_next
                        or self._jobs.qsize() >= 2):
                    return
                if self._worker is None:
                    worker = Thread(target=self._consume, daemon=True, name="probe-burst")
                    worker.start()
                    self._worker = worker
                self._jobs.put_nowait((meta, image, None))
        except Exception:
            logger.warning("下探密帧采样失败", exc_info=True)

    def save_probe_burst(self, probe_id):
        with self._feed_lock:
            if self._worker is None or self._stopping or self._write_failed or not self._storage.ready():
                return
            try:
                self._jobs.put_nowait(({"t": self.clock() - self.start}, None, probe_id))
            except Full:
                logger.warning("下探密帧队列已满，本次请求未保存")

    def _consume(self):
        try:
            self._drain()
        finally:
            self._burst.clear()
            self._finish_close()

    def _drain(self):
        # 空闲时由收工信号唤醒。队列满时不塞信号，照样写完余下的就退。
        while not self._stopping or not self._jobs.empty():
            try:
                job = self._jobs.get(timeout=.1)
            except Empty:
                continue
            image = None
            try:
                if job is None:
                    return
                if self._write_failed:
                    continue
                meta, image, probe = job
                while self._burst and self._burst[0][0]["t"] < meta["t"] - 3:
                    self._burst.popleft()
                if probe is None:
                    self._burst.append((meta, _burst_jpeg(image)))
                elif self._storage.ready():
                    folder = self.folder / f"probe_{probe:04d}_burst"
                    folder.mkdir()
                    frames = []
                    for i, (row, data) in enumerate(self._burst):
                        name = f"{i:04d}.jpg"
                        if not self._storage.write(folder / name, data, event=True):
                            break
                        frames.append(dict(row, file=name))
                    self._write(dict(meta, probe_burst=folder.name, frames=frames))
            except Exception:
                logger.warning("下探密帧处理失败", exc_info=True)
            finally:
                del job, image
                self._jobs.task_done()

    def route_obstacle(self, kind, region, a, b, x, y):
        self._write({"type":"route_obstacle", "kind":kind, "region":region, "edge":[a,b], "x":x, "y":y})

    def flight(self, **fields):
        self._write({"type": "flight", **fields})

    def event(self, message: str):
        self._write({"event": message})

    def save_probe_frame(self, frame_bgr, probe_id):
        """记录按下降键前的原尺寸画面。"""
        if self._stopping or self._write_failed or not self._storage.ready():
            return
        import cv2
        t = round(self.clock() - self.start, 2)
        name = f"probe_{probe_id:04d}.jpg"
        ok, buf = cv2.imencode(".jpg", frame_bgr, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            raise OSError("下探截图编码失败")
        self._write({"t": t, "probe_frame": name}, image=(self.folder / name, buf.tobytes()))

    def loss_sample(self, now, located, get_frame):
        """只在导航中补存小地图裁剪，3/6/10 秒各一次，每趟至多 12 张。"""
        if self._stopping or self._write_failed or self._loss_total >= 12:
            return
        # 放平镜头可能间隔约 4 秒才再次观测，超过 6 秒才按中断处理。
        if located or self._loss_last is None or not 0 <= now - self._loss_last <= 6:
            self._loss_start = None
            self._loss_index = 0
            self._loss_armed = located
        self._loss_last = now
        if located or not self._loss_armed or self._loss_index >= 3:
            return
        if self._loss_start is None:
            self._loss_start = now
        if now - self._loss_start < (3, 6, 10)[self._loss_index]:
            return
        self._loss_index += 1
        self._loss_total += 1
        frame = get_frame()  # 让框架的任务停止异常正常传出
        try:
            from apmap.bsm.calibrate import prior_circle
            if frame is None or not frame.size:
                return
            h, w = frame.shape[:2]
            x, y, r = map(int, prior_circle(w, h)[:3])
            tile = frame[max(0, y-r):y+r, max(0, x-r):x+r]
            if tile.size:
                self.still(f"loss_map_{self._loss_total:02d}", tile)
        except Exception:
            pass  # 诊断失败不得中断导航

    def still(self, name: str, frame):
        """存一张带名字的诊断截图（如传送拖动前后），并在日志里记一笔。"""
        if self._stopping or self._write_failed or not self._storage.ready():
            return
        import cv2
        h, w = frame.shape[:2]
        if w > self.width:
            frame = cv2.resize(frame, (self.width, round(h * self.width / w)), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
        if not ok:
            raise OSError("诊断截图编码失败")
        self._write({"still": name}, image=(self.folder / f"{name}.jpg", buf.tobytes()))

    def tick(self, sample, frame=None, **extra):
        """到时间就存一帧和一行状态；返回是否存了。"""
        if self._stopping or self._write_failed or not self._tick_lock.acquire(False):
            return False
        try:
            return self._tick(sample, frame, **extra)
        finally:
            self._tick_lock.release()

    def _tick(self, sample, frame, **extra):
        now = self.clock()
        if not self._storage.ready():
            frame = None
        self._feed(now, sample, frame)
        if now < self.next:
            return False
        self.next = now + self.interval
        row = {"frame": self.count if frame is not None else None,
               "located": bool(getattr(sample, "located", False)),
               "region": getattr(sample, "region", None),
               "x": _round(getattr(sample, "x", None)), "y": _round(getattr(sample, "y", None)),
               "heading": _round(getattr(sample, "heading", None)),
               "mounted": getattr(sample, "mounted", None), **extra}
        image = None
        if frame is not None:
            import cv2
            h, w = frame.shape[:2]
            if w > self.width:
                frame = cv2.resize(frame, (self.width, round(h * self.width / w)), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
            if ok:
                image = self.folder / "frames" / f"{self.count:06d}.jpg", buf.tobytes()
            else:
                row["frame"] = None
        return self._write(row, image=image)

    def _finish_close(self):
        with self._write_lock:
            try:
                self._log.close()
            except OSError:
                logger.warning("录像日志关闭时刷新失败，尾行可能不完整", exc_info=True)
        self._storage.release()

    def close(self):
        with self._feed_lock:
            if not self._stopping:
                # 持锁期间不会有新任务排到它后面。先唤醒再置位，避免线程已经退了才加一条。
                if self._worker is not None and self._worker.is_alive():
                    with suppress(Full):
                        self._jobs.put_nowait(None)
                self._stopping = True
                if self._hook:
                    source, read, previous = self._hook
                    self._hook = None
                    try:
                        if source.get_frame is read:
                            if previous is None:
                                del source.get_frame
                            else:
                                source.get_frame = previous
                    except Exception:
                        logger.warning("录像已停止，取帧旁听未能解绑", exc_info=True)
                self._finisher = self._worker
                if self._finisher is None:
                    # 尚未启用密帧时，普通日志写入也可能阻塞在磁盘上。
                    self._finisher = Thread(target=self._finish_close, daemon=True, name="run-log-close")
                    self._finisher.start()
            finisher = self._finisher
        if finisher is not current_thread():
            finisher.join(timeout=_CLOSE_SECONDS)
            if finisher.is_alive():
                logger.warning("录像仍在后台收尾，等待已结束，未确认写入完成")


def _round(v):
    return None if v is None else round(float(v), 1)
