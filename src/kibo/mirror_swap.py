"""安装版从 Mirror酱 换新版的最后一步，单独一个进程：python -m src.kibo.mirror_swap 活儿.json。约定见 docs/spec/ui-settings.md「Mirror酱 的 CDK」。

等软件退出、装依赖、重开、那个进度窗口，都是 pyappify 自带的（updater_ui、standalone_updater），只有换文件这一下用自己的。
它原来那一下（dulwich 的 checkout）换到一半出了错就退不回去：版本库还记着是旧版，照「旧版和旧版差在哪」去退，差别是空的，什么都没退，软件一半新一半旧，再也打不开。
它也不会再试，杀毒正看着一个文件就算失败。

这里不看版本库记着是哪一版，只看每个文件现在是不是该有的样子：不是的先全写到旁边（磁盘满、断电都碰不到软件），写齐了再一个一个换过去；退回也是同一套。
动软件以前留一张条子（LEFT），换完了、退干净了才撕掉。换到一半断电、蓝屏、被结束的，下次打开软件看见条子，先接着换完（resume，main.py 头一件事就问）。
这个进程跑着的时候会把自己这份文件也换掉，所以要用的东西都在开头装好。软件打开时也要先装这份文件，那时别的可能一半新一半旧：开头只许用 Python 自带的。
"""
from __future__ import annotations

from contextlib import suppress
import json
import os
from os import replace
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

READY = "ready"                         # 起来了、要用的都装好了，就写这个空文件：软件看到它才退出
ROOM, OLD = "swap", "swap-old"          # 都在 …/ok-kibo/pyappify-update 里：新的先写在这；换下来又删不掉的挪到这
LEFT, LOCK = "swap.json", "swap.lock"   # 还没换完的条子：就是那张活儿；正在换的占着这个文件
TRIES, PAUSE_S = 20, .5                 # 一个文件被占着，最多等这么多回
AGAIN = 2                               # 没换完的，打开软件时最多接着换这么多回，再不成就照常打开
STALE_S = 60.                           # 版本库的锁放了这么久，是上回断在半路留下的


def files(repo, commit) -> dict:
    """这一版有哪些文件：{路径: (编号, 权限)}。"""
    out, todo = {}, [("", repo[commit].tree)]
    while todo:
        folder, name = todo.pop()
        for item in repo[name].items():
            path = f"{folder}{item.path.decode('utf-8')}"
            if stat.S_ISDIR(item.mode):
                todo.append((path + "/", item.sha))
            else:
                out[path] = item.sha, item.mode
    return out


def _same(path: Path, name: bytes, blob_id) -> bool | None:
    """是不是该有的样子。正被别人占着、读不了的是 None。"""
    try:
        return path.is_file() and blob_id(path.read_bytes()) == name
    except OSError:
        return None


def _spelt(work: Path, want) -> list:
    """名字只差大小写的：[(现在的, 该有的)]，外面的文件夹在前。Windows 当它们是同一个，Python 导入时不当：不改过来，软件打不开。"""
    out, listed, seen = [], {}, set()
    for path in want:
        folder = ""
        for part in path.split("/"):
            if (folder, part) not in seen:
                seen.add((folder, part))
                if folder not in listed:
                    with suppress(OSError):
                        listed[folder] = {name.lower(): name for name in os.listdir(work / folder)}
                if (real := listed.get(folder, {}).get(part.lower(), part)) != part:
                    out.append((work / folder / real, work / folder / part))
            folder = f"{folder}{part}/"
    return out


def _insist(act, sleep=time.sleep, also=()):
    """杀毒、索引常常只占着一小会儿。"""
    for left in range(TRIES, 0, -1):
        try:
            return act()
        except (OSError, *also):
            if left == 1:
                raise
            sleep(PAUSE_S)


def _put(new: Path, path: Path, aside: Path, moved=lambda: None) -> None:
    """换上新的。正被装着用的（.pyd、.dll）盖不掉，可是挪得开。动过它就叫一声 moved。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        replace(new, path)
    except PermissionError:
        aside.parent.mkdir(parents=True, exist_ok=True)
        replace(path, aside)
        moved()
        replace(new, path)
    moved()


def _take(path: Path, aside: Path) -> None:
    """删掉这一版没有的。只读的、正被用着的先挪开。"""
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        aside.parent.mkdir(parents=True, exist_ok=True)
        replace(path, aside)


def _clear(folder: Path) -> None:
    """只读的也删得掉；还被用着的留着，下次再删。"""
    def writable(act, path, _error):
        with suppress(OSError):
            os.chmod(path, stat.S_IWRITE)
            act(path)
    shutil.rmtree(folder, onexc=writable)


def _index(repo, work: Path, want: dict) -> None:
    """版本库的那张文件清单。旧的不读：反正要重写，断过电的可能是坏的。"""
    from dulwich.index import Index, index_entry_from_stat
    index = Index(repo.index_path(), read=False)
    for path, (name, mode) in want.items():
        index[path.encode("utf-8")] = index_entry_from_stat((work / path).stat(), name, mode)
    index.write()


def _unlock(repo) -> None:
    """上回断在半路留下的锁：不去掉，清单永远写不成。启动器这时已经关了，不会有别人在用。"""
    lock = Path(os.fsdecode(repo.index_path()) + ".lock")
    with suppress(OSError):
        if time.time() - lock.stat().st_mtime > STALE_S:
            lock.unlink()


def _head(repo, commit: bytes) -> None:
    """改口说现在是这一版。一下换过去：先删再写的话，断在中间整个版本库就废了。"""
    file = Path(repo.controldir()) / "HEAD"
    part = file.with_name("HEAD.new")
    part.write_bytes(commit + b"\n")
    replace(part, file)


def lay(repo, commit, others, back=False, moved=None, sleep=time.sleep) -> tuple:
    """把软件的文件摆成 commit 那一版的样子，返回 (换了几个, 删了几个)。others 是牵涉到的别的版本：它们有、这一版没有的，删掉。用户自己的文件哪一版都没有，不碰。
    moved 是这一趟动过哪些文件，换的时候往里记，退回时拿来用。back 是在退回：一个不成接着退别的，最后才说没退干净；本来就没动过、又读不了的那个不算，它还是旧的。"""
    from dulwich.file import FileLocked
    from dulwich.objects import Blob
    blob_id, work, room = lambda data: Blob.from_string(data).id, Path(repo.path), Path(repo.controldir()).with_name("pyappify-update")
    moved, stuck = set() if moved is None else moved, []
    want, had = files(repo, commit), {path for other in others for path in files(repo, other)}
    _clear(room / ROOM)
    _clear(room / OLD)
    _unlock(repo)
    found = {path: _same(work / path, name, blob_id) for path, (name, _mode) in want.items()}
    wrong = [path for path, good in found.items() if not good]
    (room / ROOM).mkdir(parents=True, exist_ok=True)
    for n, path in enumerate(wrong):                    # 全写齐了才动软件
        (room / ROOM / str(n)).write_bytes(repo[want[path][0]].data)

    def each(act, matters):
        try:
            _insist(act, sleep)
        except OSError as error:
            if not back:
                raise
            if matters():
                stuck.append(error)
    aside = lambda n: room / OLD / f"{n}-{time.monotonic_ns()}"
    for now, right in _spelt(work, want):
        each(lambda: os.rename(now, right), lambda: True)
    for n, path in enumerate(wrong):
        each(lambda: _put(room / ROOM / str(n), work / path, aside(n), lambda: moved.add(path)), lambda: path in moved or found[path] is not None)
    kept = {path.lower() for path in want}              # 只改了大小写的，在 Windows 上是同一个文件
    gone = [path for path in sorted(had - want.keys()) if path.lower() not in kept and (work / path).is_file()]
    for path in gone:
        each(lambda: _take(work / path, aside("x")), lambda: False)             # 退回时多出来一个新版的，不碍事
    for folder in sorted({parent for path in gone for parent in Path(path).parents if parent != Path(".")}, key=lambda one: -len(one.parts)):
        left = [*(work / folder).iterdir()] if (work / folder).is_dir() else ["有"]
        if all(getattr(one, "name", "") == "__pycache__" for one in left):          # 空了的，和只剩编译缓存的
            shutil.rmtree(work / folder, ignore_errors=True)
    if stuck:
        raise stuck[0]
    try:
        _insist(lambda: _index(repo, work, want), sleep, (FileLocked,))
    except (OSError, FileLocked):
        if not back:                                    # 软件用不着这张清单：退回时写不成也算退好了
            raise
    _clear(room / ROOM)
    _clear(room / OLD)
    return len(wrong), len(gone)


# ---- 条子 ----
def _write(file: Path, job: dict) -> None:
    part = file.with_name(file.name + ".part")
    with open(part, "w", encoding="utf-8") as out:
        json.dump(job, out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())                          # 蓝屏也要留得住
    replace(part, file)


def _tear(room: Path) -> None:
    with suppress(OSError):
        _insist(lambda: (room / LEFT).unlink(missing_ok=True))


def hold(room: Path):
    """占住：同一时间只有一个在换。返回占着的那个文件，关掉它就让出来，进程没了也会让出来。已经有人占着是 None。"""
    import msvcrt
    file = open(room / LOCK, "a+b")
    try:
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        return file
    except OSError:
        file.close()
        return None


def busy(room: Path) -> bool:
    """有没有人正在换。"""
    if not (room / LOCK).exists():
        return False
    try:
        held = hold(room)
    except OSError:
        return True
    if held is not None:
        held.close()
    return held is None


def _overtaken(room: Path, job: dict) -> bool:
    """条子写了以后，启动器自己已经装好了这一版，或者更新的：再照条子换，会把软件拉回去。我们自己换的，换完才改启动器那张表。"""
    number = lambda text: [int(part) for part in str(text).lstrip("v").split(".")]
    try:
        return number(json.loads((room.parent / "app.json").read_text("utf-8"))["current_version"]) >= number(job["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def resume(room: Path) -> bool:
    """打开软件的头一件事：上回换到一半断了（断电、蓝屏、被结束）的，先接着换完。返回真：这一次别打开了，换完它会把软件打开。正在换的时候他又点了图标，也是真。
    那时软件可能一半新一半旧，别的都先不装。接着换了两回还不成，这一次照常打开，条子留着，下次再试：撕掉的话，它就一直一半新一半旧了。"""
    left = room / LEFT
    if not left.exists():
        return False
    try:
        if busy(room):
            return True
        try:
            job = json.loads(_insist(lambda: left.read_text("utf-8")))
            job.update(tries=job.get("tries", 0) + 1, pid=os.getpid())
        except (ValueError, AttributeError, TypeError):         # 条子自己坏了，不知道该换成哪一版
            _tear(room)
            return False
        if _overtaken(room, job):
            _tear(room)
            return False
        if job["tries"] > AGAIN:
            _insist(lambda: _write(left, {**job, "tries": 0}))
            return False
        _insist(lambda: _write(left, job))
        _insist(lambda: _write(room / "update-job.json", job))
        for name in ("PYAPPIFY_PID", "PYAPPIFY_VERSION"):       # 见 mirror_git.hand_over
            os.environ.pop(name, None)
        start(str(room / "update-job.json"))
        return True
    except Exception:                                   # 文件一直被占着、更新程序起不来：能不能打开，总要试一试。条子留着，下次再接
        return False


def start(job: str) -> subprocess.Popen:
    """起换文件的那个进程，它自己等软件退出。和 pyappify 的 standalone._start_updater 一样，只是先换掉它换文件那一下。"""
    from pyappify import standalone, updater_ui
    window = updater_ui.can_show_window()
    python = standalone._gui_python() if window else standalone._console_python()
    quiet = window and os.path.basename(python).lower() == "pythonw.exe"
    os.environ.setdefault("PYAPPIFY_LOCALE", "zh_CN")            # 那个窗口上的字：启动器开的已经写着，从图标开的没有，照系统的话会出来英文
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": os.pathsep.join(filter(None, (str(Path(__file__).parents[2]), os.environ.get("PYTHONPATH"))))}
    return subprocess.Popen([python, "-m", "src.kibo.mirror_swap", job], cwd=os.path.dirname(job), env=env, close_fds=True,
                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | (subprocess.DETACHED_PROCESS if quiet else subprocess.CREATE_NEW_CONSOLE))


# ---- 更新程序那边 ----
def arm(job: dict, room: Path) -> None:
    """把 standalone_updater 的三下换掉：换文件走 lay；整件事占着锁做；重开软件以前撕掉条子（条子还在的话，它一打开又会来接着换）。"""
    from dulwich import file, index, objects             # noqa: F401  换文件以前全装好
    from pyappify import standalone, standalone_updater
    before, moved = job["previous_commit"].encode("ascii"), set()
    run_job, relaunch = standalone_updater.run_job, standalone_updater.relaunch

    def checkout(repo, commit, log, force=False):
        others, back = {before, standalone.tag_commit(repo, job["version"])} - {commit}, commit == before
        with suppress(KeyError):
            others |= {repo.head()} - {commit}
        if not back:
            _write(room / LEFT, job)
        changed, gone = lay(repo, commit, others, back, moved)
        _insist(lambda: _head(repo, commit))                        # 文件都对了才改口
        if back:
            _tear(room)
        log.info("换了 %d 个文件，删了 %d 个", changed, gone)

    def alone(*args, **more):
        if (held := hold(room)) is None:
            os._exit(0)                                             # 另一个正在换，这一个不用做
        try:
            if job.get("tries"):                                    # 上回可能断在装依赖那里：让它从旧版重新比一遍，不然会以为依赖不用装
                with standalone.open_repo(job["repo_path"]) as repo:
                    _insist(lambda: _head(repo, before))
            return run_job(*args, **more)
        finally:
            held.close()

    def again(*args, **more):
        _tear(room)
        return relaunch(*args, **more)
    standalone_updater._checkout, standalone_updater.run_job, standalone_updater.relaunch = checkout, alone, again


def main(argv=None) -> int:
    from pyappify import standalone_updater, updater_ui
    path = Path(os.path.abspath((sys.argv[1:] if argv is None else argv)[0]))
    arm(json.loads(path.read_text("utf-8")), path.parent)
    window = updater_ui.can_show_window()
    if window:
        from pyappify import _tk_updater                 # noqa: F401  画窗口的也先装好
    path.with_name(READY).touch()
    if window:
        return updater_ui.main(["--job", str(path)])
    return standalone_updater.main([str(path)])


if __name__ == "__main__":
    sys.exit(main())
