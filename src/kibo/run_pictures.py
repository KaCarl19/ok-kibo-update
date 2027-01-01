"""一趟共用的录像额度。只收自己写完的图片，永远不扫描其他趟或碰文字记录。"""
from __future__ import annotations

import logging
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic

MAX_BYTES = 256 << 20
MAX_FILES = 12_000
RECENT_S = 120.
AROUND_S = 3.
CHECK_S = 10.
STOP_BYTES, WARN_BYTES = 3 << 30, 1 << 30
LOW = "磁盘剩余空间不到 1 GB，已暂停保存录像画面，请腾出空间。"
logger = logging.getLogger(__name__)
_guard, _open, _warned = Lock(), {}, set()


def _warn():
    logger.warning(LOW)
    try:
        from ok.core.events import communicate
        communicate.notification.emit(LOW, None, False, True, None, None, [])
    except Exception:
        logger.warning("没能发出磁盘空间提醒", exc_info=True)


def share(folder):
    """跑图先开始，反复打奇波的记录也会写进这趟。最后一个写手收工才停。"""
    folder = Path(folder).absolute()
    with _guard:
        if folder in _open:
            store = _open[folder]
            store.users += 1
            return store
        store = _open[folder] = Pictures(folder)
    store.maintain()              # 开趟时查一次。之后只在后台查
    try:
        store.thread.start()
    except RuntimeError:              # 线程建不起来也能继续记文字
        store.free = 0
        logger.warning("没能开始检查磁盘空间，这一趟不存录像画面", exc_info=True)
    return store


@dataclass(slots=True)
class _Picture:
    path: Path
    size: int
    stamp: int
    at: float
    number: int
    event: bool
    marked: bool


class Pictures:
    def __init__(self, folder):
        self.folder, self.users = folder, 1
        self.lock, self.stop = Lock(), Event()
        self.thread = Thread(target=self._watch, daemon=True, name="run-pictures")
        self.used = self.free = self.number = 0
        self.checked = self.event_until = self.mark_until = -float("inf")
        self.saved, self.busy = {}, set()

    def release(self):
        with _guard:
            self.users -= 1
            if self.users:
                return
            del _open[self.folder]
            self.stop.set()
        if self.thread.is_alive():
            self.thread.join(timeout=.1)
        if not self.thread.is_alive():
            self.saved.clear()

    def _watch(self):
        while not self.stop.wait(CHECK_S):
            try:
                self.maintain()
            except Exception:
                logger.warning("这次没能整理录像画面", exc_info=True)

    def note(self, *, marked=False):
        """标记和前后几秒的画面一起留；普通事件附近的优先留。"""
        now = monotonic()
        with self.lock:
            self.event_until = now + AROUND_S
            if marked:
                self.mark_until = self.event_until
            for picture in reversed(self.saved.values()):
                if picture.at < now - AROUND_S:
                    break
                picture.event = True
                picture.marked |= marked

    def ready(self):
        return self.free >= STOP_BYTES and monotonic() - self.checked <= 3 * CHECK_S

    def write(self, path, data, *, event=False, marked=False):
        """在锁里只占名额。写盘和删除都不带锁，同名的图不同时动。"""
        path, size = path.absolute(), len(data)
        parent = path.parent
        if parent != self.folder and (parent.parent != self.folder or
                                      parent.name != "frames" and not re.fullmatch(r"probe_\d+_burst", parent.name)):
            return False
        with self.lock:
            if not self.ready() or self.free - size < STOP_BYTES or path in self.busy:
                return False
            old = self.saved.get(path)
            extra = size - (old.size if old else 0)
            if self.used + extra > MAX_BYTES or len(self.saved) + len(self.busy) >= MAX_FILES:
                return False
            self.busy.add(path)
            self.used += max(0, extra)    # 同名覆盖要等写完了，才能把省下来的份额交给另一个写手
            self.free -= size
        try:
            path.write_bytes(data)
            stamp = path.stat().st_mtime_ns
        except OSError:
            with self.lock:
                self.busy.remove(path)
                # 写到一半失败也可能已经占地方，宁可保守地算整张，旧图也不能再当作可删。
                self.saved.pop(path, None)
            raise
        with self.lock:
            self.busy.remove(path)
            self.used += min(0, extra)
            self.number += 1
            now = monotonic()
            self.saved.pop(path, None)
            self.saved[path] = _Picture(path, size, stamp, now, self.number,
                                        event or now <= self.event_until,
                                        marked or self.number <= 3 or now <= self.mark_until or bool(old and old.marked))
        return True

    def maintain(self):
        try:
            free = shutil.disk_usage(self.folder).free
        except OSError:
            with self.lock:
                self.free = 0
            return
        with self.lock:
            self.checked, self.free = monotonic(), free
            full = self.used >= MAX_BYTES * 7 // 8 or len(self.saved) >= MAX_FILES * 7 // 8
            pictures = list(self.saved.values()) if full else []
        with _guard:                         # 一张单子接着做下一趟也别重复提醒
            drive = self.folder.anchor
            warn = free < WARN_BYTES and drive not in _warned
            if warn:
                _warned.add(drive)
            elif free >= STOP_BYTES:
                _warned.discard(drive)
        if warn:
            _warn()
        if not pictures:
            return
        # 先去奇数号，再去只能除一次 2 的号……这样很早的一段也能留下一些画面。
        before = self.checked - RECENT_S
        # 暂停很久、后来又没有空间拍新图，最后几张也不能因此变成可删的旧图。
        candidates = (p for p in pictures[:-3] if not p.marked and p.at < before)
        for picture in sorted(candidates, key=lambda p: (p.event, p.number & -p.number)):
            if self.stop.is_set() or (self.folder / "keep.txt").exists():
                return
            with self.lock:
                if self.used <= MAX_BYTES * 3 // 4 and len(self.saved) <= MAX_FILES * 3 // 4:
                    return
                path = picture.path
                if self.saved.get(path) is not picture or path in self.busy or picture.marked:
                    continue
                self.busy.add(path)
            removed = False
            try:
                # 文件被换过、目录指向别处或正在被看，都不删。
                if (self.folder.is_symlink() or self.folder.is_junction()
                        or path.parent.is_symlink() or path.parent.is_junction() or path.is_symlink()):
                    continue
                info = path.stat()
                if info.st_mtime_ns != picture.stamp or info.st_size != picture.size or self.stop.is_set():
                    continue
                path.unlink()
                removed = True
            except FileNotFoundError:
                removed = True
            except OSError:
                continue
            finally:
                with self.lock:
                    self.busy.remove(path)
                    if removed:
                        del self.saved[path]
                        self.used -= picture.size
