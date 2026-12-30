"""装安装版的，在软件里就从 Mirror酱 换成新版。约定见 docs/spec/ui-settings.md「Mirror酱 的 CDK」。

安装版的文件归 git 管：…/ok-kibo/repo 是版本库，…/ok-kibo/working 是软件。启动器每一步都要连 GitHub，塞给它也没用。
Mirror酱 上放的更新包里，working 和版本库里这一版逐字节一样，清单里又带着这一版的 git 记录（标签、提交、文件夹，见 tools/flat_update_zip.py）。
这里下那个包，把新版放进本地的版本库，再叫 mirror_swap（外面一层是 pyappify 自带的 standalone_updater）：等软件关掉、换文件、装依赖、出错退回去、把软件重新打开，不连 GitHub。

哪一步不成都抛 Failed，话能直接给用户看；mirror.py 接住以后走原来那条路（请启动器从 GitHub 换）。
"""
from __future__ import annotations

import base64
from contextlib import suppress
from functools import lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import time
import urllib.request
import zipfile

import psutil

from src.kibo import mirror_swap

logger = logging.getLogger(__name__)
ON = True                               # 关掉就和以前一样：问到安装包的地址，交给浏览器去下
PACK, MARK, READY = "mirror.zip", "mirror.json", "ready"        # 都放在 …/ok-kibo/pyappify-update 里
CHUNK, WAIT_S = 256 << 10, 60.
QUIT_S = 30.                            # 等软件自己收拾完退出，超过了 standalone_updater 才结束它：后台桌面注销要好几秒
KINDS = b"100644", b"100755"
ROOM_B = 300 << 20                      # 除了包本身，还要空出这么多：放进版本库、换下来的都要地方
START_S = 30.                           # 更新程序多久没准备好就算没起来
FULL = "磁盘满了，没换成。腾出一些地方再试。"
doing = ""                              # 正在做哪一步，设置页每一拍来看


class Failed(RuntimeError):
    """没换成。str() 能直接给用户看。"""


class NoRoom(Failed):
    """磁盘满了。改请启动器换也要地方，它还会先把软件关掉：别请，就停在这里。"""
    def __init__(self):
        super().__init__(FULL)


@lru_cache(maxsize=1)
def home() -> str | None:
    """这一份的版本库。不是启动器装的（便携版、开发环境）返回 None。软件开着的时候不会变，只看一次。"""
    if not ON:
        return None
    try:
        import dulwich                      # noqa: F401  少了它换不了
        from pyappify import standalone
        return standalone.find_launcher_layout(str(Path(__file__).parents[2]))
    except Exception as error:
        logger.warning("看不出版本库在哪：%s", type(error).__name__)
        return None


def now(repo_path: str) -> str:
    """现在是哪一版，带 v。看的是版本库，不是环境变量：从图标打开的没有人给。"""
    from pyappify import standalone
    with standalone.open_repo(repo_path) as repo:
        return standalone.head_version(repo) or ""


# ---- 把新版放进本地的版本库 ----
def _missing(repo, commit, made: dict) -> list:
    """这一版里哪些文件版本库里还没有：[(路径, 编号)]。文件夹、提交不全的抛 KeyError。made 是刚读到、还没放进去的。"""
    def look(name):
        return made[name] if name in made else repo[name]
    lacking, todo = [], [("", look(commit).tree)]
    while todo:
        folder, name = todo.pop()
        for item in look(name).items():
            path = f"{folder}{item.path.decode('utf-8')}"
            if stat.S_ISDIR(item.mode):
                todo.append((path + "/", item.sha))
            elif b"%o" % item.mode not in KINDS:
                raise KeyError(path)                    # 子模块、快捷方式，这里没有这种
            elif item.sha not in repo.object_store:
                lacking.append((path, item.sha))
    return lacking


def have(repo_path: str, version: str) -> bool:
    """这一版已经整个在本地了：启动器查新版时会顺手从 GitHub 取回来。"""
    from pyappify import standalone
    try:
        with standalone.open_repo(repo_path) as repo:
            return not _missing(repo, standalone.tag_commit(repo, version), {})
    except (KeyError, standalone.StandaloneUpdateError):
        return False


def put(package: str, repo_path: str, version: str) -> None:
    """把包里的这一版放进版本库，标上标签。每一样都照 git 的编号核对，差一个字节都不收。软件这时照常开着，working 一个文件都不动。"""
    from dulwich.objects import Blob, ShaFile, Tag, object_class
    from pyappify import standalone
    with zipfile.ZipFile(package) as pack, standalone.open_repo(repo_path) as repo:
        listed = json.loads(pack.read("pyappify-package.json").decode("utf-8-sig"))
        record = listed.get("git")
        if listed.get("version") != version or not record:
            raise Failed("Mirror酱 上的这一份用不了。")
        made = {}
        for kind, text in record["objects"]:
            one = ShaFile.from_raw_string(object_class(kind.encode()).type_num, base64.b64decode(text))
            made[one.id] = one
        tag, commit = record["tag"].encode(), record["commit"].encode()
        head = made[tag]
        if made[commit].type_name != b"commit" or (head.name != version.encode() or head.object[1] != commit if isinstance(head, Tag) else tag != commit):
            raise Failed("Mirror酱 上的这一份对不上。")
        for path, name in _missing(repo, commit, made):
            blob = Blob.from_string(pack.read(f"working/{path}"))
            if blob.id != name:
                raise Failed("Mirror酱 上的这一份对不上。")
            made[name] = blob
        old = {parent for parent in made[commit].parents if parent not in repo.object_store}
        repo.object_store.add_objects([(one, None) for name, one in made.items() if name not in repo.object_store])
        if old:                                         # 跳着升的，中间那几版不在这里：不说一声，git 会以为库坏了
            repo.update_shallow({commit}, None)
        standalone.set_ref(repo, standalone.TAG_PREFIX + version.encode(), tag)


def download(url: str, target: Path, sha256: str, stop=None, tell=lambda part: None) -> None:
    """下载地址里带着 CDK，出错时只说是哪一类。"""
    partial, digest = target.with_name(target.name + ".part"), hashlib.sha256()
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "ok-kibo"})
        with urllib.request.urlopen(request, timeout=WAIT_S) as reply, open(partial, "wb") as out:
            total, done = int(reply.headers.get("Content-Length") or 0), 0
            if total and shutil.disk_usage(target.parent).free < total + ROOM_B:
                raise NoRoom
            while data := reply.read(CHUNK):
                if stop is not None and stop.is_set():
                    raise InterruptedError("软件在退出")
                out.write(data)
                digest.update(data)
                done += len(data)
                tell(done / total if total else 0.)
        if total and done != total or sha256 and digest.hexdigest().lower() != sha256.lower():
            raise Failed("从 Mirror酱 下的包不完整。")
        os.replace(partial, target)
    except (InterruptedError, Failed):
        raise
    except Exception as error:
        logger.warning("从 Mirror酱 下包没下成：%s", type(error).__name__)
        raise (NoRoom() if isinstance(error, OSError) and error.errno == 28 else Failed("从 Mirror酱 下到一半断了。")) from None
    finally:
        _drop(partial)


def _drop(file: Path) -> None:
    """用完的删掉。杀毒正看着、删不掉的先放着，下次打开软件再删：不能因为这个把做成了的事当没做成。"""
    with suppress(OSError):
        file.unlink(missing_ok=True)


def going() -> bool:
    """软件手上有没有事：在跑图、群落循环、捡蛋。新旧两种界面都从这里看。"""
    from ok import og
    executor = getattr(og, "executor", None)
    return executor is not None and any(task.enabled or getattr(task, "running", False) for task in list(executor.onetime_tasks))


def wait_idle(version: str, stop=None) -> None:
    """换的时候软件要关掉：手上有事的等它停下来。下整包要几分钟，这中间他可能又跑起来了。"""
    global doing
    while going():
        doing = f"{version.lstrip('v')} 下好了，等手上这件事停下来就换。"
        if stop is not None and stop.wait(1.):
            raise InterruptedError("软件在退出")
        if stop is None:
            time.sleep(1.)


# ---- 交给更新程序 ----
def _app_json(repo_path: str) -> Path:
    return Path(repo_path).with_name("app.json")


def _close_launcher() -> None:
    """我们自己的启动器还开着的先关掉：它记着旧版号，过后会写回 app.json。只认完整路径。"""
    import pyappify
    mine = pyappify.pyappify_executable
    if not mine:
        return
    pyappify.pid = None                                 # 框架退出时还会照这个号再结束一次
    mine = os.path.normcase(os.path.abspath(mine))
    for one in psutil.process_iter(["exe"]):
        if one.info["exe"] and os.path.normcase(one.info["exe"]) == mine:
            try:
                one.terminate()
                one.wait(5)
            except psutil.Error as error:
                logger.warning("启动器没关掉：%s", type(error).__name__)


def _started(job: Path) -> None:
    """等更新程序说准备好了。没等到就停掉它、抛 Failed：软件要是先退了，就再也没有人把它打开。"""
    ready = job.with_name(READY)
    _drop(ready)
    updater, until = mirror_swap.start(str(job)), time.monotonic() + START_S
    while not ready.exists():
        if updater.poll() is not None or time.monotonic() > until:
            with suppress(OSError):
                updater.kill()
            _drop(job)
            _drop(job.with_name(MARK))
            raise Failed("更新程序没起来。")
        time.sleep(.1)
    _drop(ready)


def hand_over(repo_path: str, version: str) -> list:
    """把活交给更新程序，它在等软件退出。返回这一版改了什么。"""
    from pyappify import standalone
    with standalone.open_repo(repo_path) as repo:
        commit, current, before = standalone.tag_commit(repo, version), repo.head(), standalone.head_version(repo)
        try:
            notes = standalone.notes_for_update(repo, commit, current)
        except Exception as error:                      # 只是换完以后给他看的话，没有也能换
            logger.warning("这一版改了什么没读出来：%s", type(error).__name__)
            notes = []
    try:
        profile = json.loads(_app_json(repo_path).read_text("utf-8")).get("current_profile")
    except (OSError, ValueError):
        profile = None                                  # 没有就当第一套，和启动器一样
    job = {"repo_path": repo_path, "version": version, "previous_version": before, "previous_commit": current.decode("ascii"), "previous_ref": None,
           "update_note": notes, "profile": profile, "pid": os.getpid(), "exit_timeout": QUIT_S, "relaunch": standalone.relaunch_info(), "refresh_shortcuts": False}
    path = Path(standalone.write_update_job(job))
    path.with_name(MARK).write_text(json.dumps({"from": before, "to": version, "notes": notes}), "utf-8")
    kept = {name: os.environ.pop(name) for name in ("PYAPPIFY_PID", "PYAPPIFY_VERSION") if name in os.environ}       # 重开的那一个不是启动器开的。留着旧的进程号，它退出时会去结束一个不相干的程序
    try:
        _started(path)
    except BaseException:
        os.environ.update(kept)
        raise
    _close_launcher()
    return notes


def settle() -> None:
    """打开软件时叫一次。刚这样换过版本的，把启动器那张 app.json 里的版本号改成现在的：不改，它下次打开会当成没更新完，退回旧版再从 GitHub 装一遍。"""
    repo_path = home()
    if repo_path is None:
        return
    from pyappify import standalone
    folder = Path(standalone.state_dir(repo_path))
    mark = folder / MARK
    _drop(folder / PACK)
    if not mark.exists() or mirror_swap.busy(folder) or (folder / mirror_swap.LEFT).exists():         # 还在换、没换完：文件、依赖没都弄好，版本库可能已经先改口了。留着，弄好以后再改
        return
    try:
        told, version = json.loads(mark.read_text("utf-8")), now(repo_path)
        if version == told["to"]:
            file = _app_json(repo_path)
            app = json.loads(file.read_text("utf-8"))
            app.update(current_version=version, app_starting_version=told["from"] or version, update_note=told.get("notes") or [], update_state="idle", update_target_version=None, update_error=None)
            part = file.with_name("app.json.part")
            part.write_text(json.dumps(app, ensure_ascii=False, indent=2), "utf-8")
            os.replace(part, file)
            logger.info("换成 %s 了", version)
        elif (folder / standalone.JOB_FILE_NAME).exists():      # 更新程序还没动手：他等不及，又双击了一次图标
            return
        else:
            logger.warning("没换成 %s，还是 %s", told["to"], version)
    except OSError as error:                                    # 那张表正被占着，下次打开再改
        logger.warning("启动器那张表没改成：%s", type(error).__name__)
        return
    except Exception as error:
        logger.warning("启动器那张表读不懂：%s", type(error).__name__)
    _drop(mark)


def update(version: str, ask, stop=None) -> dict:
    """换成 version。ask(现在这一版) 带着 CDK 问一次，返回 mirror.Answer。回的样子和 pyappify.update_to_version 一样：框架那张卡接到以后让软件退出。"""
    global doing
    from pyappify import standalone
    repo_path = home()
    try:
        if repo_path is None:
            raise Failed("这一份找不到版本库。")
        if not have(repo_path, version):
            doing = "正在问 Mirror酱…"
            answer = ask(now(repo_path))
            if not answer.good:
                raise Failed(answer.text)
            if answer.version != version or not answer.url:
                raise Failed(f"Mirror酱 上还没有 {version.lstrip('v')}。")
            folder = Path(standalone.state_dir(repo_path))
            folder.mkdir(parents=True, exist_ok=True)

            def tell(part):
                global doing
                doing = f"正在从 Mirror酱 下 {version.lstrip('v')}" + (f"：{part:.0%}" if part else "") + "。好了以后软件会自己重开。"
            tell(0.)
            try:
                download(answer.url, folder / PACK, answer.sha256, stop, tell)
                doing = "下好了，正在核对…"
                put(str(folder / PACK), repo_path, version)
            finally:
                _drop(folder / PACK)
        wait_idle(version, stop)
        doing = "正在准备换，好了软件会自己重开。"
        return {"updated": True, "version": version, "restart_required": True, "update_note": hand_over(repo_path, version)}
    except (Failed, InterruptedError):
        raise
    except Exception as error:                          # 磁盘满、包坏了、版本库被别人占着
        logger.warning("从 Mirror酱 换新版没换成", exc_info=True)
        raise (NoRoom() if isinstance(error, OSError) and error.errno == 28 else Failed("从 Mirror酱 下的包装不上。")) from None
    finally:
        doing = ""
