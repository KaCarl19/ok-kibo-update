"""Read-only discovery and loading of progress from previous installations."""
import ctypes
from dataclasses import dataclass
from io import BytesIO
import os
from pathlib import Path
import stat
from time import monotonic
from uuid import UUID

from PIL import Image

from . import config
from .explore import ExploreGrid
from .mapdata import REGIONS
from .store import PROGRESS_KEYS, _read_profile, sanitize

MAX_DIRS = 5000
KNOWN_FOLDERS = (
    ("Downloads", "374DE290-123F-4565-9164-39C4925E467B"),
    ("Desktop", "B4BFCC3A-DB2C-424C-B029-7FE99A87C641"),
)


@dataclass(frozen=True)
class Candidate:
    folder: Path
    done: int
    markers: int
    routes: int
    explored: int
    mtime: float
    catches: int = 0


def _user_folders():
    for name, guid in KNOWN_FOLDERS:
        value = ctypes.c_wchar_p()
        try:
            folder_id = (ctypes.c_ubyte * 16).from_buffer_copy(UUID(guid).bytes_le)
            result = ctypes.windll.shell32.SHGetKnownFolderPath(
                ctypes.byref(folder_id), 0x4000, None, ctypes.byref(value))
            path = value.value if result == 0 else None
        except (AttributeError, OSError):
            path = None
        finally:
            if value:
                ctypes.windll.ole32.CoTaskMemFree(ctypes.cast(value, ctypes.c_void_p))
        yield Path(path) if path else Path.home() / name


CLOUD_ONLY = 0x00040000 | 0x00400000  # FILE_ATTRIBUTE_RECALL_ON_OPEN | RECALL_ON_DATA_ACCESS


def _plain_stat(path, matches):
    try:
        info = path.lstat() if isinstance(path, Path) else path.stat(follow_symlinks=False)
        # Redirected Desktop may contain locally available OneDrive folders.
        if (matches(info.st_mode)
                and getattr(info, "st_reparse_tag", 0) != stat.IO_REPARSE_TAG_MOUNT_POINT
                # OneDrive「仅联机」占位文件一读就会去云端下载，扫描旧进度时跳过。
                and not getattr(info, "st_file_attributes", 0) & (stat.FILE_ATTRIBUTE_OFFLINE | CLOUD_ONLY)):
            return info
    except OSError:
        pass
    return None


def _read_progress(folder, deadline=float("inf")):
    data_dir = folder / "data"
    if not _plain_stat(data_dir, stat.S_ISDIR):
        return None
    for name in ("user.json", "user.json.bak"):
        path = data_dir / name
        if not (info := _plain_stat(path, stat.S_ISREG)):
            continue
        try:
            data = sanitize(_read_profile(path))
        except (OSError, ValueError, RecursionError):
            continue
        mtime = info.st_mtime
        break
    else:
        return None
    explored_dir = data_dir / "explored"
    explored = data["explored"]
    if not data["explore_day"] and _plain_stat(explored_dir, stat.S_ISDIR):
        for region in REGIONS:
            if monotonic() >= deadline:
                break
            path = explored_dir / f"{region}.png"
            if info := _plain_stat(path, stat.S_ISREG):
                grid = ExploreGrid(path)
                grid.merge(explored.get(region))
                if encoded := grid.export():
                    explored[region] = encoded
                    mtime = max(mtime, info.st_mtime)
    counts = [sum(map(len, data[key].values())) for key in PROGRESS_KEYS] + [len(explored)]
    catches = len(data["sweep"]["catches"])
    if any(counts) or catches:
        return Candidate(folder, *counts, mtime, catches), {**data, "explored": explored}
    return None


def find_previous(root, limit_seconds=2.0):
    deadline = monotonic() + limit_seconds
    root = Path(root).resolve()
    checked = {root}
    best = None
    visited = 0

    def in_budget():
        return visited < MAX_DIRS and monotonic() < deadline

    def check(folder):
        nonlocal best
        if folder in checked:
            return
        checked.add(folder)
        if not any(_plain_stat(folder / name, stat.S_ISREG) for name in ("APbetterMap.exe", "app.py")):
            return
        result = _read_progress(folder, deadline)
        if result and (best is None or result[0].mtime > best.mtime):
            best = result[0]

    def scan(parent, depth, siblings=False):
        nonlocal visited
        if not in_budget() or not _plain_stat(parent, stat.S_ISDIR):
            return
        try:
            with os.scandir(parent) as entries:
                for entry in entries:
                    if not in_budget():
                        break
                    if not _plain_stat(entry, stat.S_ISDIR):
                        continue
                    visited += 1
                    folder = Path(entry.path)
                    if folder == root:
                        continue
                    name = entry.name.casefold()
                    named = "apbettermap" in name or "蓝原" in name
                    if siblings or depth == 1 or named:
                        check(folder)
                    if siblings and in_budget():
                        nested = folder / "APbetterMap"
                        if _plain_stat(nested, stat.S_ISDIR):
                            visited += 1
                            check(nested)
                    elif not siblings and depth < 3 and (depth == 1 or named):
                        scan(folder, depth + 1)
        except OSError:
            pass

    for parent in dict.fromkeys((root.parent, root.parent.parent)):
        scan(parent, 1, siblings=True)
    if in_budget():
        for parent in _user_folders():
            if not in_budget():
                break
            try:
                parent = Path(os.path.abspath(parent))
                if parent.resolve() == parent:
                    scan(parent, 1)
            except OSError:
                continue
    return best


def load_previous(candidate):
    """Load the selected install again in case it changed since discovery."""
    folder = candidate.folder
    if (not _plain_stat(folder, stat.S_ISDIR) or folder.resolve() != folder
            or not (result := _read_progress(folder))):
        raise ValueError("旧版本进度已不可用")
    path = folder / "config.json"
    return result[1], config.read_settings(path) if _plain_stat(path, stat.S_ISREG) else {}


def copy_catch_image(relative, source_root, target_root):
    from .sweep import catch_image_path

    try:
        source = catch_image_path(relative, source_root)
        target = catch_image_path(relative, target_root)
        if (source is None or target is None
                or source != source_root.resolve() / relative
                or target != target_root.resolve() / relative
                or not _plain_stat(source, stat.S_ISREG)):
            return ""
        payload = source.read_bytes()
        with Image.open(BytesIO(payload)) as image:
            if image.format != "JPEG":
                return ""
            image.load()
        target.parent.mkdir(parents=True, exist_ok=True)
        output = target.open("xb")
        try:
            with output:
                output.write(payload)
                output.flush()
        except OSError:
            target.unlink(missing_ok=True)
            raise
        return relative
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return ""


def should_discover(store, settings):
    return settings.get("migration_handled") is not True and not store.has_progress()


def finish(settings, previous=None):
    updated = {**settings, "migration_handled": True}
    if previous is not None:
        old = config.sanitize_settings(previous)
        for key in ("last_region", "region", "zoom"):
            if key in previous:
                updated[key] = old[key]
        if not config.valid_geometry(config.read_settings().get("geometry")):
            if config.valid_geometry(previous.get("geometry")):
                updated["geometry"] = old["geometry"]
        updated["calibration"] = {**old["calibration"], **updated.get("calibration", {})}
    config.save(updated)
    settings.update(updated)
