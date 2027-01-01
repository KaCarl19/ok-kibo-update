"""独立功能包。只接收首席审核过的来源。语法检查不能隔离恶意代码。"""
from __future__ import annotations

import ast
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
import errno
from functools import wraps
import hashlib
import importlib
from importlib.util import spec_from_loader
import io
import json
import logging
import os
from math import inf, isfinite, nan
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
from threading import Lock, RLock
from time import perf_counter as _clock, time
from types import ModuleType
from urllib.parse import urlsplit
from uuid import uuid4
import weakref
import zipfile

import numpy as np

from src.kibo import data_pack

READY = True                         # 只开放管理页。执行开关仍然全关。
NAMES = {"battle": "Session", "explore": "Trip", "daily": "Job", "events": "Events"}
SWITCHES = dict.fromkeys(NAMES, False)
INDEX_URL = ""
ROOT = Path(__file__).resolve().parents[2] / "user_data" / "modules"
APP_VERSION, GAME_VERSION = "0.0.0", ""
CONFIGURED = False
API = 1
MAX_ARCHIVE, MAX_TOTAL, MAX_FILES, MAX_MANIFEST = 128 << 20, 192 << 20, 1024, 1 << 20
_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}(?:\+[a-z0-9]{1,24})?")
_PART = re.compile(r"\.[0-9a-f]{32}\.part")               # _atomic 写到一半的
_ASIDE = re.compile(r"(.+)\.old-[0-9a-f]{8}")               # 坏了的那一版，换新时先挪到旁边
_BAD = "功能包有损坏，请重新下载。"
_BROKEN = "装好的文件坏了或者少了，先不用它。"
_OFF = "这项功能还没有打开。"
_NONE = "暂时没有可下载的功能包。"
_BUSY = "文件正被占用或写不进去，请稍后再试。"
_FULL = "硬盘满了，腾出地方以后再试。"
_MEMORY = "内存不够，关掉几个别的软件以后再试。"
_STOPPED = "这项功能出了问题，先停用了。重开软件可以再试。"
_STUCK = "这项功能卡住了，还没有停下来。请重开软件再用。"
_DATA = "这项功能要用的资料没找到，或者版本对不上，先不开始。"
WAIT_S = 3.                         # 同一项功能上一件还没做完，最多等这么久
STALE_S = 86400.                    # 装到一半断掉的，放了这么久才收走。新一点的可能还有人在装
logger = logging.getLogger(__name__)
# 三把锁各管各的，模块里的代码只在自己那一把里面跑：卡死了也不挡别的功能、查版本、安装和退出。
# 要拿两把时先拿 _running、_installing，再拿 _lock。
_lock = RLock()                     # 盘上的清单，和下面这几张表
_installing = Lock()                # 一次只装一个包
_running = {name: RLock() for name in NAMES}
_timer_lock = Lock()
_started = {}                       # 正在跑的那一次：功能名 → (几时开始, 哪一版)
_hung = set()                       # 等不到、放弃了的那几项。等它真的回来才能再用
_active = {}
_disabled = set()


class Trouble(RuntimeError):
    """只把这里的话给玩家看，不透出路径、异常或代码。"""


class Unfit(Trouble):
    """包是好的，只是和现在的软件或游戏资料对不上。不停用，也不换版：对上了马上就能用。"""


def _require(condition, message=_BAD, kind=Trouble):
    if not condition:
        raise kind(message)


def _public(fn):
    @wraps(fn)
    def call(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Trouble:
            raise
        except OSError as exc:
            raise Trouble(_FULL if exc.errno == errno.ENOSPC else _BUSY) from exc
        except MemoryError as exc:
            raise Trouble(_MEMORY) from exc
        except Exception as exc:
            raise Trouble(_BAD) from exc
    return call


def _version(s):
    _require(type(s) is str and _VERSION.fullmatch(s))
    return tuple(map(int, s.partition("+")[0].split(".")))


def configure(version, game_version=""):
    global APP_VERSION, GAME_VERSION, CONFIGURED
    version = "0.0.0" if version == "dev" else version.removeprefix("v").partition("-")[0]     # 测试版的尾巴不比
    _version(version)
    APP_VERSION, GAME_VERSION = version, str(game_version or "")
    CONFIGURED = True


def _identity(name, version):
    _require(type(name) is str and name in NAMES, "没有这项功能。")
    _version(version)
    return f"ok-kibo-module-{name}-{version}.zip"


def _json(raw):
    def unique(items):
        result = dict(items)
        _require(len(result) == len(items))
        return result
    _require(0 < len(raw) <= MAX_MANIFEST)
    return json.loads(raw.decode("utf8"), object_pairs_hook=unique)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf8")


def _hash(blob):
    return hashlib.sha256(blob).hexdigest()


def _size(row, limit):
    _require(type(row["size"]) is int and 0 < row["size"] <= limit)
    _require(type(row["sha256"]) is str and re.fullmatch("[a-f0-9]{64}", row["sha256"]))


def _file(name, path):
    parts = path.split("/")
    _require(2 <= len(parts) <= 6 and len(path) <= 160)
    for part in parts:
        _require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,70}", part) and not part.endswith("."))
        first = part.partition(".")[0].lower()
        _require(first not in {"packs", "local", "out", "tests", "__pycache__"}
                 and part.lower() not in {"test", "test.py"} and not first.startswith("test_")
                 and not re.fullmatch(r"aux|prn|con|nul|com[0-9]|lpt[0-9]", first))
    if parts[0] == "ok_kibo_" + name:
        _require(len(parts) == 2 and (parts[1] in ("LICENSE", "NOTICE.md")
                 or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\.py", parts[1])))
    else:
        suffixes = {"combos": {".json"}, "models": {".npz", ".onnx", ".bin", ".xml", ".json"}}
        _require(Path(path).suffix in suffixes.get(parts[0], ()))


def _manifest(card, *, compatibility=True):
    _require(type(card) is dict and set(card) - {"needs"} == {
        "name", "version", "API", "min_app", "needs_game_data", "game_version", "files"})
    _require(type(card.get("needs", {})) is dict)
    for needed in card.get("needs", {}).values():
        _version(needed)
    name, version, files = card["name"], card["version"], card["files"]
    _identity(name, version)
    _require(type(card["API"]) is int)
    _require(card["API"] <= API, "软件版本太旧，请先更新软件。", Unfit)
    _require(card["API"] == API, "这项功能的版本太旧，和现在的软件配不上，请更新这项功能。", Unfit)
    minimum = _version(card["min_app"])
    game = card["game_version"]
    _require(type(card["needs_game_data"]) is bool and type(game) is str
             and bool(game) == card["needs_game_data"] and re.fullmatch("[a-zA-Z0-9_.-]{0,48}", game))
    if compatibility:
        _require(_version(APP_VERSION) >= minimum, "软件版本太旧，请先更新软件。", Unfit)
        _require(not game or GAME_VERSION, "游戏资料还没准备好，请稍后再试。", Unfit)
        _require(not game or game == GAME_VERSION, "这项功能和现在的游戏资料不是同一版，请把软件和这项功能都更新到最新。", Unfit)
    _require(type(files) is dict and 0 < len(files) <= MAX_FILES
             and f"ok_kibo_{name}/__init__.py" in files)
    seen, total = {}, 0
    for path, row in files.items():
        _file(name, path)
        _require(set(row) == {"size", "sha256"})
        _size(row, (2 << 20) if path.endswith(".py") else MAX_TOTAL)
        total += row["size"]
        _require(total <= MAX_TOTAL, "功能包太大，不能安装。")
        # Windows 不分大小写，目录也不能与普通文件重名。
        for part in [*reversed(Path(path).parents[:-1]), Path(path)]:
            key = part.as_posix().lower()
            value = (part.as_posix(), part.as_posix() == path)
            _require(key not in seen or (seen[key] == value and not value[1]))
            seen[key] = value


# 四份模块使用的标准库子集。外部包一律不接受通过子包绕进来。
_FROM = {
    "__future__": "annotations", "collections": "Counter deque defaultdict namedtuple",
    "collections.abc": "Callable Iterable Mapping", "copy": "deepcopy",
    "dataclasses": "dataclass field fields asdict replace", "datetime": "date datetime timedelta",
    "enum": "Enum IntEnum auto", "functools": "lru_cache cache partial reduce",
    "hashlib": "sha256", "heapq": "heappop heappush heapify nsmallest nlargest",
    "itertools": "count combinations permutations product chain groupby islice",
    "json": "dumps loads", "math": "atan2 ceil cos degrees dist floor hypot inf isfinite log sin sqrt pi",
    "pathlib": "Path", "statistics": "mean median median_low fmean",
    "time": "monotonic perf_counter", "typing": "Callable NamedTuple Iterable Mapping Sequence",
    "unicodedata": "normalize", "operator": "itemgetter",
}
_IMPORT = set("cv2 difflib hashlib heapq itertools json math numpy random re statistics time unicodedata".split())
_DANGER = set("""
eval exec compile open input print vars globals locals dir help license credits copyright quit exit breakpoint getattr setattr delattr hasattr
memoryview write writelines write_bytes write_text mkdir makedirs rmdir rename replace unlink remove touch chmod
lchmod symlink_to hardlink_to link_to readlink glob rglob iterdir walk chown move copyfile truncate
load_module exec_module run_module import_module system popen startfile spawn connect urlopen request socket
subprocess send click press imread imreadmulti imwrite imwritemulti imshow waitKey namedWindow destroyAllWindows
VideoCapture VideoWriter FileStorage load loadtxt genfromtxt savetxt save savez savez_compressed save_model
fromfile tofile memmap ctypes ctypeslib load_library load_extension dump dumps_to_file redirect_stdout
format format_map attrgetter methodcaller mro subclasses os sys builtins importlib pickle inspect
_os _sys _io shutil read_bytes read_text stdout stderr stdin read_model add_extension export_model compile_model
""".split())
_BATTLE_FIELDS = {
    "policy.py": {"self, f.name", "default, name"}, "profile.py": {"profile, f.name", "m, f.name"},
    "roster.py": {"c, name", "seen, f.name"}, "sim.py": {"r, key"},
    "team.py": {"self.owned[i], name", "owned, name"},
}


# 允许的库里套着别的库：np.testing 能执行一段字，random._os 就是系统本身。只许直接用库自己的函数和数值，
# 库整个不许改名、不许传来传去，也不许往上面写：主程序和它用的是同一份，json.loads 换掉了，主程序读回来的点头就不作数了。
_ONLY = {"threading": {"Event", "Lock", "Thread"}, "openvino": {"Core"}, "io": {"BytesIO"}}
_INNER = {"numpy.linalg", "numpy.fft", "numpy.random"}
_OUTSIDE = {
    "numpy": re.compile("fromregex|DataSource|test|info|set_.*|seterr.*|setbufsize|show_.*"),
    # 存取文件、开窗口、摄像头、从文件装模型、改整个进程的设置
    "cv2": re.compile("(?i).*(?:read|write|save|load|file|video|window|trackbar|mouse|button|display|selectroi|classifier|stream"
                      "|dnn|tracker|facedetect|facerecog|lightglue|registerlayer|setuse|setlog|redirect).*|(?:DISK|ALIKED)_.*"),
}
# 正在跑的函数、生成器身上连着所有东西。
_FRAME = re.compile("(?:gi|cr|ag|tb)_.*|f_(?:back|globals|locals|builtins|code|trace.*|generator)|co_.*|func_(?:globals|code)|with_traceback")


_MISSING = object()


def _within(library, words):
    """从 library 顺着 words 走下去，碰到的是不是它自己的函数和数值。"""
    if library in _ONLY:
        return words[0] in _ONLY[library]
    at, path = importlib.import_module(library), library
    for word in words:
        if word.startswith("_") or library in _OUTSIDE and _OUTSIDE[library].fullmatch(word):
            return False
        at, path = getattr(at, word, _MISSING), path + "." + word
        if at is _MISSING:                     # 现在没有，跑起来时别处引用过就有了（json.tool）
            return False
        if not isinstance(at, ModuleType):
            return True
        if path not in _INNER:
            return False
    return False


def _stem(node):
    """a.b[0].c 是 a，后面跟着的几个名字也给出来。中间隔着下标的，名字从头数到下标为止。"""
    words = []
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        words = [node.attr, *words] if isinstance(node, ast.Attribute) else []
        node = node.value
    return node, words


def _borrowed(tree):
    """借来的库绕没绕到别处、有没有被动过。有就返回那一处。"""
    whole = {a.asname or a.name: a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    parts = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and not n.level for a in n.names}
    held = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    for node in ast.walk(tree):
        # 类的式子按名字取东西，名字可以藏在字符串里（namedtuple），看不出来取的是什么。
        if isinstance(node, ast.MatchClass) and (node.patterns or node.kwd_attrs):
            return node
        if isinstance(node, ast.Name) and node.id in whole and id(node) not in held:
            return node
        if not isinstance(node, ast.Attribute):
            continue
        root, words = _stem(node)
        if _FRAME.fullmatch(node.attr):
            return node
        if not isinstance(node.ctx, ast.Load) and (
                isinstance(root, ast.Call) or isinstance(root, ast.Name) and root.id in {*whole, *parts}):
            return node
        if (id(node) not in held and isinstance(root, ast.Name) and root.id in whole
                and not _within(whole[root.id], words)):
            return node
    return None


def _path_class(tree):
    """文件搬家也能写成 Path.replace(从, 到)，和换字一个样。所以不许拿到类本身：Path 只许当场造一个路径、写在类型说明和
    isinstance 里，type(x) 只许拿来比较，字段的 .type 只许比较或者当下标。有别的用法就返回那一处。"""
    fine = set()

    def named(part):
        """这一段只是在说类型。夹着 := 的不算，那是顺手改名。"""
        inside = list(ast.walk(part))
        if not any(isinstance(n, ast.NamedExpr) for n in inside):
            fine.update(map(id, inside))

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fine.add(id(node.func))
            if isinstance(node.func, ast.Name) and node.func.id == "isinstance" and len(node.args) == 2:
                named(node.args[1])
        elif isinstance(node, ast.Compare):
            fine.update(map(id, (node.left, *node.comparators)))
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and isinstance(node.slice, ast.Attribute):
            fine.add(id(node.slice))
        for note in (getattr(node, "annotation", None), getattr(node, "returns", None)):
            if note is not None:
                named(note)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if any(a.name == "Path" and a.asname for a in node.names):
                return node
        elif isinstance(node, ast.Attribute):
            if node.attr == "Path" or node.attr == "type" and id(node) not in fine:
                return node
        elif isinstance(node, ast.Name) and node.id in ("Path", "type") and id(node) not in fine:
            return node
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "type"
                and id(node) not in fine):
            return node
    return None


def _permitted_call(name, file, call):
    f = call.func
    if isinstance(f, ast.Name):
        if f.id == "hasattr":
            return name == "explore" and ast.unparse(call) == "hasattr(cost, 'within')"
        if f.id != "getattr" or not 2 <= len(call.args) <= 3:
            return False
        key = call.args[1]
        if isinstance(key, ast.Constant):
            return ((name == "events" and key.value in ("text", "raw", "box", "score"))
                    or (name == "battle" and key.value == "ndim"))
        return (name == "battle" and len(call.args) == 2 and not call.keywords
                and ", ".join(map(ast.unparse, call.args)) in _BATTLE_FIELDS.get(file, ()))
    if not isinstance(f, ast.Attribute):
        return False
    attr = f.attr
    if attr == "__init__":
        return isinstance(f.value, ast.Call) and ast.unparse(f.value) == "super()"
    if attr == "compile":
        return isinstance(f.value, ast.Name) and f.value.id == "re"
    # 换字、从清单里去掉一样。文件的同名办法只收一个参数，或者在没放行的库里。写成 Path.replace(从, 到) 的由 _path_class 拦。
    if not call.keywords and not any(isinstance(a, ast.Starred) for a in call.args) and (
            attr, len(call.args)) in (("replace", 2), ("remove", 1)):
        return True
    if name == "battle":
        return ((attr == "read_text" and file in {"combos.py", "data.py", "profile.py", "sim.py"})
                or (file == "data.py" and attr == "iterdir")
                or (file == "combos.py" and ast.unparse(call) == "Path(folder).glob('*.json')"))
    if name == "daily":
        return ((attr == "read_text" and file == "data.py")
                or (file in ("listener.py", "rbt.py") and ast.unparse(call) == "model.read_bytes()")
                or (file == "listener.py" and ast.unparse(call) == "np.load(io.BytesIO(payload), allow_pickle=False)")
                or (file == "rbt.py" and attr == "read_model"
                    and ast.unparse(call) == "core.read_model(model=graph)")
                or (file == "rbt.py" and attr == "compile_model" and isinstance(f.value, ast.Name)
                    and f.value.id == "core" and call.args and ast.unparse(call.args[0]) == "net"))
    return name == "explore" and file == "pack.py" and attr == "read_bytes"


def _refused(reason, file, node):
    error = Trouble(reason + "，请换用审过的版本。")
    error.location = (file, node.lineno)
    return error


def check_code(name, file, source, siblings):
    """只接受本包的相对引用。检查名称本身，包括先取出函数再调用的写法。"""
    try:
        tree = ast.parse(source, filename=file)
        compiled = compile(tree, file, "exec", dont_inherit=True)
    except (ValueError, SyntaxError, TypeError, RecursionError) as exc:
        raise Trouble("功能包里的程序有语法错误。") from exc
    allowed = _IMPORT.copy()
    if name == "daily" and file == "listener.py":
        allowed.add("io")
    if name == "daily" and file == "rbt.py":
        allowed.update(("threading", "openvino"))
    safe, declarations = set(), []
    # 动作记录和发送时刻是普通数据。只认约定位置，不把它们当作可调用的函数。
    for field in ast.walk(tree):
        if (isinstance(field, ast.AnnAssign) and file == "plan.py" and name == "daily"
                and isinstance(field.target, ast.Name) and field.target.id == "help"):
            safe.add(field.target)
        # 主程序给的存盘函数，存下来到时候叫一声，写不写、写到哪都由主程序定。
        if (name == "daily" and file == "journal.py" and isinstance(field, (ast.Name, ast.Attribute))
                and ast.unparse(field) in ("write", "self.write")):
            safe.add(field)
        if (isinstance(field, ast.Attribute) and field.attr == "move" and name == "events"
                and file in ("journey.py", "__init__.py")
                and ast.unparse(field.value) in ("self", "flow", "self._whole")):
            safe.add(field)
    for node in ast.walk(tree):
        reason = "功能包用了不允许的操作"
        if isinstance(node, ast.Import):
            reason = "功能包引用了不允许的程序"
            bad = any(a.name not in allowed or (a.asname or "").startswith("__") for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            reason = "功能包引用了不允许的内容"
            _require(all(not (a.asname or "").startswith("__") for a in node.names),
                     "功能包用了不允许的别名。")
            if node.level == 1:
                bad = (node.module is not None and node.module not in siblings) or any(
                    a.name.startswith("__") or a.name == "*" or
                    (node.module is None and a.name not in siblings and a.name != "API")
                    for a in node.names)
            else:
                bad = node.level != 0 or any(
                    a.name not in _FROM.get(node.module, "").split()
                    and not (node.module in _OUTSIDE and a.name not in _DANGER and _within(node.module, [a.name]))
                    for a in node.names)
        elif isinstance(node, ast.Call):
            if ((isinstance(node.func, ast.Name) and node.func.id in ("move", "send"))
                    or (isinstance(node.func, ast.Attribute) and node.func.attr in ("move", "send"))):
                raise Trouble("功能包试图直接操作设备。")
            if isinstance(node.func, ast.Call) and isinstance(node.func.func, ast.Name):
                _require(node.func.func.id != "getattr", "功能包试图间接执行操作。")
            if _permitted_call(name, file, node):
                safe.add(node.func)
            continue
        elif isinstance(node, (ast.Name, ast.Attribute)):
            word = node.id if isinstance(node, ast.Name) else node.attr
            if isinstance(node, ast.Name) and word == "API" and isinstance(node.ctx, ast.Store):
                declarations.append(node)
            local = isinstance(node, ast.Name) and (word in {"replace", "__all__", "inspect"}
                     or (word == "load" and name in {"battle", "explore"})
                     or (word == "move" and name in {"battle", "events"})
                     or (word == "send" and name == "battle" and file == "sim.py"))
            # 战斗练习把虚拟的一步排进自己的队列，不允许其他对象借此操作。
            simulated = (word == "press" and name == "battle" and file == "sim.py"
                         and isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                         and node.value.id == "self")
            bad = not local and not simulated and node not in safe and (word in _DANGER or word.startswith("__"))
        else:
            continue
        if bad:
            raise _refused(reason, file, node)
    if (node := _borrowed(tree) or _path_class(tree)) is not None:
        raise _refused("功能包用了不允许的操作", file, node)
    if file == "__init__.py":
        _require(len(declarations) == 1 and any(
            isinstance(s, ast.Assign) and declarations[0] in s.targets and isinstance(s.value, ast.Constant)
            and type(s.value.value) is int and s.value.value == API for s in tree.body),
            "功能包的接口版本不对。")
    return compiled


def _check_file(card, path, raw, compiled):
    row = card["files"][path]
    _require(len(raw) == row["size"] and raw.count(0) != len(raw) and _hash(raw) == row["sha256"])
    if path.endswith(".py"):
        siblings = {Path(p).stem for p in card["files"] if p.endswith(".py")}
        compiled[Path(path).stem] = check_code(card["name"], Path(path).name, raw.decode("utf-8-sig"), siblings)


def _unzip(z, path):
    """只解开写明的那么多。大小是包自己写的，写小了、里头塞着几个 G 的，照着整个解开会把内存吃光。"""
    with z.open(path) as f:
        return f.read(z.getinfo(path).file_size)


def _zip(blob, filename, work=None, *, compatibility=True, stop=None):
    _require(0 < len(blob) <= MAX_ARCHIVE)
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        entries = z.infolist()
        _require(len(entries) <= MAX_FILES + 1 and len(set(z.namelist())) == len(entries))
        for i in entries:
            kind = stat.S_IFMT(i.external_attr >> 16)
            _require(i.filename == i.orig_filename and not i.is_dir() and kind in (0, stat.S_IFREG)
                     and not i.flag_bits & 1 and i.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED))
        _require(z.getinfo("module.json").file_size <= MAX_MANIFEST)
        raw = _unzip(z, "module.json")
        card = _json(raw)
        _manifest(card, compatibility=compatibility)
        _require(filename == _identity(card["name"], card["version"]))
        _require(set(z.namelist()) == {"module.json", *card["files"]})
        for path, row in card["files"].items():
            _idle(stop)
            _require(z.getinfo(path).file_size == row["size"])
            data = _unzip(z, path)
            _check_file(card, path, data, {})
            if work is not None:
                _put(work / path, data)
        if work is not None:
            _idle(stop)
            _put(work / "module.json", raw)
        return card, _hash(raw)


def _real(path):
    _require(not path.is_symlink() and not path.is_junction(), "功能目录里有不安全的链接。")


def _read(path, limit):
    """文件正被杀毒、网盘看着的，等它看完。"""
    return data_pack._patient(_read_now, path, limit)


def _read_now(path, limit):
    _real(path)
    _require(path.is_file())
    size = path.stat().st_size
    _require(0 < size <= limit)
    with path.open("rb") as f:
        raw = f.read(size+1)                   # 照上限要的话，再小的包也先占一百多兆
    _require(len(raw) == size)
    return raw


def _verified(name, ref, *, stop=None):
    version, mark = ref
    _identity(name, version)
    base = ROOT / name / version
    for p in (ROOT, base.parent, base):
        _real(p)
    raw = _read(base / "module.json", MAX_MANIFEST)
    _require(_hash(raw) == mark)
    card = _json(raw)
    _manifest(card)
    _require((card["name"], card["version"]) == (name, version))
    files = set(card["files"]) | {"module.json"}
    folders = {parent for p in files for parent in Path(p).parents}
    for parent in sorted(folders, key=lambda p: len(p.parts)):
        _idle(stop)
        _real(base / parent)
        for path in (base / parent).iterdir():
            _real(path)
            part = path.relative_to(base)
            _require(part in folders if path.is_dir() else part.as_posix() in files)
    compiled = {}
    size = len(raw)
    for path, row in card["files"].items():
        _idle(stop)
        data = _read(base / path, row["size"])
        _check_file(card, path, data, compiled)
        size += len(data)
    # 清单是安装时最后新建的文件，不沿用压缩包里的固定日期。
    stamp = (base / "module.json").stat()
    created = getattr(stamp, "st_birthtime", stamp.st_mtime)
    installed = datetime.fromtimestamp(created, timezone(timedelta(hours=8)))
    return dict(card, size=size, installed_at=installed.isoformat(timespec="seconds")), compiled


def _checkpoint(label):
    """测试在这里模拟断电。"""


def _put(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as f:
        f.write(raw)
    _checkpoint("写完文件")
    data_pack._patient(data_pack._flush, path)
    _checkpoint("文件落盘")


def _sync(folder):
    if os.name != "nt":
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _atomic(path, raw):
    temp = path.with_name("." + uuid4().hex + ".part")
    try:
        _put(temp, raw)
        data_pack._patient(os.replace, temp, path)
        _sync(path.parent)
        _checkpoint("切换" + path.name)
    finally:
        with suppress(OSError):
            temp.unlink()


def _parse_state(raw):
    state = _json(raw)
    _require(type(state) is dict and set(state) <= NAMES.keys())
    for name, entry in state.items():
        _require(set(entry) == {"current", "previous", "fresh"} and type(entry["fresh"]) is bool)
        for ref in (entry["current"], entry["previous"]):
            if ref is not None:
                _require(type(ref) is list and len(ref) == 2)
                _identity(name, ref[0])
                _require(re.fullmatch("[a-f0-9]{64}", ref[1]))
    return state


def _state(*, anew=False):
    """anew：两份记录都坏了就当什么都没装过，只有重新安装时这样用。"""
    _real(ROOT)
    main, backup = ROOT/"state.json", ROOT/"state.bak"
    if not main.exists() and not backup.exists():
        return {}
    for path in (main, backup):
        try:
            raw = _read(path, MAX_MANIFEST)
            state = _parse_state(raw)
        except OSError:
            if path.exists():               # 只是读不到，没坏。拿备用的顶上，版本就悄悄换掉了
                raise
            continue
        except (TypeError, ValueError, KeyError, IndexError, Trouble, RecursionError):
            continue
        if path == backup:
            _atomic(main, raw)
        return state
    if anew:
        return {}
    raise Trouble("功能清单损坏，请重新安装功能包。")


def _save(state, *, replacing_bad=False):
    raw = encode(state)
    _parse_state(raw)
    main = ROOT/"state.json"
    # 已知旧记录指向失效版本、或者旧记录本身坏了，备用记录直接用已核实的那版。
    before = raw
    if main.exists() and not replacing_bad:
        with suppress(TypeError, ValueError, KeyError, IndexError, Trouble, RecursionError):
            old = _read(main, MAX_MANIFEST)
            _parse_state(old)
            before = old
    _atomic(ROOT/"state.bak", before)
    _atomic(main, raw)


@_public
def state(name):
    with _lock:
        _require(name in NAMES, "没有这项功能。")
        e = _state().get(name, {})
        return {key: e[key][0] if e.get(key) else "" for key in ("current", "previous")}


def _sound(name, ref):
    """装好的这一版还是不是原样。杀毒删掉了一个文件的，重新装就换成新的。只是正被占着的不算坏。"""
    try:
        _verified(name, ref)
    except (PermissionError, MemoryError):
        raise
    except Exception:
        return False
    return True


def _tidy():
    """上回装到一半断电、被结束的，留下的半份没人用，收走。"""
    for folder in ROOT.glob(".install-*"):
        with suppress(OSError):
            if not folder.is_symlink() and not folder.is_junction() and time() - folder.stat().st_mtime > STALE_S:
                shutil.rmtree(folder, ignore_errors=True)
    # 下到一半断电的半截，和下好了没装成的包。只认自己起的名字，别人放的不动。
    downloads = ROOT/"_downloads"
    for folder in (ROOT, downloads):
        if folder.is_symlink() or folder.is_junction():
            continue
        for path in folder.glob("*"):
            with suppress(OSError):
                if ((_PART.fullmatch(path.name) or folder == downloads and _package(path.name)) and path.is_file()
                        and time() - path.lstat().st_mtime > STALE_S):
                    path.unlink()


def _package(filename):
    """是不是我们下载的包，是就给出功能名。"""
    found = re.fullmatch(r"ok-kibo-module-([a-z]+)-(.+)\.zip", filename)
    return found[1] if found and found[1] in NAMES and _VERSION.fullmatch(found[2]) else ""


def _switch(contents, name, ref, *, static=False):
    entry = contents.get(name, {})
    now, old = entry.get("current"), entry.get("previous")
    if now == ref:
        return
    # 现在这版还没顺利跑完过一趟的，留着再往前那一版：要退就退到确实能用的。
    order = (old, now) if entry.get("fresh") and not static else (now, old)
    contents[name] = dict(current=ref, previous=next((r for r in order if r and r != ref), None), fresh=True)
    _save(contents)


def _idle(stop):
    _require(not stop or not stop(), "请等任务停了再试。", Unfit)


@_public
def install(path, *, stop=None, expected=None):
    """只有签过的、仍列在清单上的包能走这条路。"""
    _idle(stop)
    path = Path(path)
    blob = _read(path, MAX_ARCHIVE)
    row = next((r for r in catalogue().values() if _identity(r["name"], r["version"]) == path.name), None)
    _require(expected is None or expected == row, "版本已经变化，请重新确认。")
    _require(row and row["size"] == len(blob) and row["sha256"] == _hash(blob), "下载的文件变了，请重新检查。")
    _fit(row)
    return _place(path, blob, row, stop)


@_public
def _install_local(path):
    _require(APP_VERSION == "0.0.0", "请从功能包页安装。")
    return _place(Path(path), _read(Path(path), MAX_ARCHIVE))


@_public
def _place(path, blob, row=None, stop=None):
    with _installing:
        _idle(stop)
        _real(ROOT)
        ROOT.mkdir(parents=True, exist_ok=True)
        _tidy()
        with tempfile.TemporaryDirectory(prefix=".install-", dir=ROOT, ignore_cleanup_errors=True) as tmp:
            # 拆包、落盘要好几秒，这时不占清单那把锁，正在跑的照样跑。
            work = Path(tmp) / "new"
            card, mark = _zip(blob, path.name, work, stop=stop)
            _idle(stop)
            if row:
                _same(row, card)
            name, version = card["name"], card["version"]
            ref = [version, mark]
            with _lock:
                entry = _state(anew=True).get(name, {})
            for key in ("current", "previous"):
                pinned = entry.get(key)
                _require(not pinned or pinned[0] != version or pinned == ref,
                         "这份功能包和已经装着的同一版内容不一样，没有装。请从别处重新下载。")
            target = ROOT/name/version
            _real(target.parent)
            _real(target)
            target.parent.mkdir(exist_ok=True)
            # 装过的坏了：挪到旁边，换上这份好的。里面可能有玩家自己放的东西，不能整个扔掉。
            if target.exists() and not _sound(name, ref):
                data_pack._patient(os.rename, target, target.with_name(f"{version}.old-{uuid4().hex[:8]}"))
            if not target.exists():
                for directory, _, _ in os.walk(work, topdown=False):
                    _sync(directory)
                data_pack._patient(os.rename, work, target)
                _sync(target.parent)
                _checkpoint("整版就位")
            _verified(name, ref, stop=stop)
            with _lock:
                contents = _state(anew=True)
                if row:
                    _require(catalogue().get(name) == row, "版本已经变化，请重新确认。")
                _idle(stop)
                _switch(contents, name, ref, static=bool(row))
                _disabled.discard((ROOT, name, version))        # 他又装了一次，就再给一次机会
            for old in target.parent.iterdir():
                if (left := _ASIDE.fullmatch(old.name)) and old.is_dir():
                    with suppress(OSError, Trouble):            # 新的已经能用了，旧的收不干净不算没装上
                        _remove_files(name, left[1], old, stop, card if left[1] == version else None)
    return "功能包已装好。"


def _back(contents, name, automatic, stop=None):
    entry = contents.get(name, {})
    old = entry.get("previous")
    if not old or (ROOT, name, old[0]) in _disabled:
        return False
    card, _ = _verified(name, old, stop=stop)
    _idle(stop)
    contents[name] = dict(current=old, previous=None if automatic else entry["current"], fresh=False)
    _save(contents, replacing_bad=automatic)
    return card


@_public
def rollback(name, *, stop=None):
    with _installing, _lock:
        _idle(stop)
        contents = _state()
        old = contents.get(name, {}).get("previous")
        _require(not old or not withdrawn(name, old[0]), "这一版已经撤回，不能再装。")
        _require(_back(contents, name, False, stop), "没有可以退回的旧版。")
    return "已退回上一版。"


@_public
def inspect(name, *, stop=None):
    """只核对文件。损坏或撤回才换版，读不到、缺资料、软件太旧都不换。"""
    with _installing, _lock:
        _idle(stop)
        contents = _state()
        entry = contents.get(name, {})
        if not (ref := entry.get("current")):
            return {}
        old = entry.get("previous")
        if old and withdrawn(name, old[0]):
            old = None
        why = withdrawn(name, ref[0])
        if not why:
            try:
                card, _ = _verified(name, ref, stop=stop)
                return dict(version=ref[0], size=card["size"], installed_at=card["installed_at"],
                            previous=old[0] if old else "")
            except (FileNotFoundError, NotADirectoryError):
                pass
            except (Unfit, OSError, MemoryError):
                raise
            except Exception:
                pass
        if old:
            try:
                if card := _back(contents, name, True, stop):
                    return dict(version=old[0], size=card["size"], installed_at=card["installed_at"],
                                failed=ref[0], previous="")
            except (Trouble, ValueError, KeyError, OSError):
                _idle(stop)
        return dict(version=ref[0], disabled=why or _BROKEN)


def _remove_files(name, version, folder, stop, card=None):
    """只认我们清单里登记过的相对路径。不认识的目录、文件和链接一律留着。
    先照它自己那份清单，坏了才照 card（手上另有的同一版清单）。"""
    if folder.is_symlink() or folder.is_junction():
        return
    manifest = folder/"module.json"
    try:
        own = _json(_read(manifest, MAX_MANIFEST))
        _manifest(own, compatibility=False)
        _require((own["name"], own["version"]) == (name, version))
        card = own
    except (FileNotFoundError, Trouble, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        if card is None:
            return
    dirs = {folder}
    for relative in card["files"]:
        _idle(stop)
        path = folder
        for part in Path(relative).parts:
            dirs.add(path)
            path /= part
            if path.is_symlink() or path.is_junction():         # 指着别处，那边的东西不是我们的
                break
        else:
            with suppress(FileNotFoundError, NotADirectoryError):
                path.unlink()
    manifest.unlink(missing_ok=True)
    for path in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        with suppress(OSError):
            path.rmdir()                         # 只收空目录


@_public
def uninstall(name, *, stop=None):
    """先撤掉记录，再清掉软件自己写的版本目录。设置和用户记录另存，不能删整个功能目录。"""
    with _installing, _lock:
        _require(name in NAMES)
        _idle(stop)
        contents = _state()
        folder = ROOT/name
        _real(folder)
        entry = contents.pop(name, None)
        if entry:
            _save(contents, replacing_bad=True)
        if folder.is_dir():
            for path in folder.iterdir():
                left = _ASIDE.fullmatch(path.name)
                version = left[1] if left else path.name
                if _VERSION.fullmatch(version) and path.is_dir():
                    _remove_files(name, version, path, stop)
        downloads = ROOT/"_downloads"
        _real(downloads)
        for path in downloads.glob("*.zip"):
            if _package(path.name) == name:
                path.unlink()
    return "已卸掉，设置和记录都留着。"


# 只执行已经逐字节验过的源码。不给解释器磁盘搜索路径，也不接受旧缓存。
class _Sources:
    def __init__(self, name, version, code):
        self.prefix = "_kibo_" + name + "_" + re.sub("[.+]", "_", version) + "_" + uuid4().hex
        self.code = {self.prefix + ("" if p == "__init__" else "."+p): c for p, c in code.items()}

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.code:
            return spec_from_loader(fullname, self, is_package=fullname == self.prefix)

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        exec(self.code[module.__name__], module.__dict__)

    def drop(self):
        if self in sys.meta_path:
            sys.meta_path.remove(self)
        for key in self.code:
            sys.modules.pop(key, None)
        self.code.clear()


def usable():
    """这一版软件有没有哪项功能真的跑得起来。页面照它写「现在只能先装好」。"""
    return any(SWITCHES.values())


def _enabled(name):
    _require(name in NAMES and READY is True and SWITCHES.get(name) is True, _OFF)


@contextmanager
def _turn(name):
    """同一项功能一次只做一件事。上一件一直不回来就说清楚，不跟着一起等。"""
    _require(name in NAMES, "没有这项功能。")
    lock = _running[name]
    if not lock.acquire(timeout=0 if name in _hung else WAIT_S):
        raise Trouble(_STUCK if name in _hung else "这项功能还在忙，请稍后再试。")
    try:
        _hung.discard(name)
        yield
    finally:
        lock.release()


@contextmanager
def _timed(key):
    # 调用期间一直持有这项功能的执行锁，主程序看时间不能等这把锁。
    name, start = key[1], _clock()
    with _timer_lock:
        outer = name not in _started
        if outer:
            _started[name] = start, key
    try:
        yield start
    finally:
        if outer:
            with _timer_lock:
                del _started[name]


def stuck(name: str) -> float:
    """这项功能本次连续运行了多少秒。只读，空闲返回零。"""
    _require(name in NAMES, "没有这项功能。")
    with _timer_lock:
        start = _started.get(name)
        return 0. if start is None else max(0., _clock() - start[0])


@_public
def give_up(name):
    """主程序等不下去了就叫这一句，不会跟着一起等。停用卡住的那一版，还没跑顺过的退回上一版，迟到的答复一律不要。

    返回给玩家看的一句话。这会儿没有在跑的，什么也不做，返回空字。模块那一下没法硬停，重开软件才能再用这项功能。
    """
    _require(name in NAMES, "没有这项功能。")
    with _timer_lock:
        start = _started.get(name)
        if start is None:
            return ""
        _hung.add(name)
    return str(_failure(start[1], "这项功能一直没有反应"))


def _given_up(key):
    """正在跑的这一下是不是已经不要了。他中途又装了一遍，停用的记号就清掉了，所以还得看 _hung。"""
    return key in _disabled or key[1] in _hung


# 头一趟还没跑顺的，打开和建会话前在盘上留一张条子，走完就撕。下次打开还在，说明上次软件跟着它一起停了。
def _opening(key, fresh):
    if fresh:
        with suppress(OSError):
            (key[0]/key[1]/"opening").write_text(key[2], encoding="ascii")


def _opened(key):
    with suppress(OSError):
        (key[0]/key[1]/"opening").unlink(missing_ok=True)


def _crashed(key):
    try:
        return (key[0]/key[1]/"opening").read_text(encoding="ascii") == key[2]
    except (OSError, ValueError):
        return False


def _failure(key, reason, *, loading=False, cure="重开软件可以再试。"):
    root, name, version = key
    logger.warning("功能包 %s %s 停用：%s", name, version, reason, exc_info=sys.exc_info()[0] is not None)
    with _lock:
        _disabled.add(key)
        loaded = _active.pop(key, None)
        if loaded:
            loaded._drop()
        if root == ROOT:
            try:
                contents = _state()
                e = contents.get(name)
                if (e and e["current"][0] == version and (loading or e["fresh"])
                        and _back(contents, name, True)):
                    return Trouble(reason + "，已退回上一版。")
            except Exception:
                logger.warning("功能包 %s 没能退回上一版", name, exc_info=True)
                return Trouble(reason + "，上一版也用不了。请重新安装这项功能。")
    return Trouble(reason + "，先停用了。" + cure)


@dataclass(frozen=True)
class Intent:
    """模块的一条打算，抄成主程序自己的一份。字段照四个模块共用的约定，战斗多出来的也在。
    里头没有哪一样能当「他点过头了」「不花钱」用：查付费、查点头，都由主程序看画面、看自己的设置。"""
    key: str = ""
    action: str = ""
    at: float | None = None
    until: float = inf
    hold_s: float = 0.
    x: float | None = None
    y: float | None = None
    to: tuple | None = None
    page: str = ""
    says: tuple = ()
    costs: dict = field(default_factory=dict)
    why: str = ""
    slot: int | None = None
    degrees: float = 0.
    hit: float | None = None
    frame_t: float | None = None


@dataclass(frozen=True)
class Step:
    kind: str = ""
    key: str = ""
    note: str = ""
    args: dict = field(default_factory=dict)


class Answer(tuple):
    """一次看画面给出的全部打算。frame_t 是照哪一刻的截图说的，模块没写就是 nan。"""
    frame_t = nan


def _plain(value):
    """只收普通的字、数和装它们的盒子，另抄一份。带着自己代码的东西，查的时候是一个样，用的时候能变成另一个样。"""
    kind = type(value)
    if value is None or kind in (bool, int, float, str, date, datetime):
        return value
    if isinstance(value, np.generic) and not isinstance(value, (np.object_, np.void)):
        return _plain(value.item())
    if kind in (tuple, list, set, frozenset):
        return kind(map(_plain, value))
    if kind is dict:
        return {_plain(k): _plain(v) for k, v in value.items()}
    raise TypeError(kind.__name__)


def _snapshot(cls, value):
    """每个字段只问一次：先问有没有、再取，两回能答得不一样。"""
    got = {f.name: getattr(value, f.name, _MISSING) for f in fields(cls)}
    return cls(**{name: _plain(one) for name, one in got.items() if one is not _MISSING})


def _honest(costs):
    """花掉多少只能是不小于零的数。负数、nan 会让「超没超」那一问答错。"""
    return type(costs) is dict and all(type(k) is str and type(v) in (int, float) and isfinite(v) and v >= 0
                                       for k, v in costs.items())


def _taken(package, method, result):
    """把模块交回来的打算抄成主程序自己的。抄不成的返回 None，由 _right 判成不对。"""
    try:
        if method == "next" and type(result) is package.Step:
            return _snapshot(Step, result)
        if method == "see" and isinstance(result, tuple):
            rows = tuple(result)
            if all(type(i) is package.Intent for i in rows):
                answer = Answer(_snapshot(Intent, i) for i in rows)
                answer.frame_t = float(_plain(getattr(result, "frame_t", nan)))
                return answer if all(_honest(i.costs) for i in answer) else None
    except (TypeError, ValueError):
        return None
    return None if method in ("see", "next") else result


def _right(package, method, result):
    if method == "see":
        return type(result) is Answer
    if method == "next":
        return type(result) is Step
    if method == "report":
        return (type(result) is dict and type(result.get("rows")) in (list, tuple)
                and all(type(row) is dict for row in result["rows"]) and type(result.get("total")) is dict)
    if method == "left":
        return type(result) is dict
    if method in ("now", "learned", "calendar"):
        return type(result) is tuple
    return method in ("pressed", "lost") and result is None


class _Session:
    def __init__(self, host, raw):
        self._host, self._raw = host, raw

    def __getattr__(self, method):
        if method not in self._host._methods:
            raise AttributeError(method)

        def invoke(*args, **kwargs):
            with _turn(self._host.name):
                raw = self._raw
                _require(raw is not None, "这次已经结束。")
                return self._host._guard(
                    lambda: _taken(self._host._package, method, getattr(raw, method)(*args, **kwargs)),
                    lambda value: _right(self._host._package, method, value))
        return invoke

    @_public
    def close(self):
        """正常结束第一趟才算新版通过。程序中断、出错时不提前签收。"""
        with _lock:
            if self._raw is None:
                return
            self._raw = None
            h = self._host
            if h._key[0] != ROOT or h._key in _disabled:
                return
            try:
                contents = _state()
                entry = contents.get(h.name)
                if entry and entry["current"] == h._ref and entry["fresh"]:
                    entry["fresh"] = False
                    _save(contents)
            except (OSError, Trouble):      # 这一趟已经好好做完了，没记上也不必吓他，下一趟再记
                logger.warning("功能包 %s 跑顺了，没记上", h.name, exc_info=True)


_PARTS = {"View", "Word", "State", "Step", "Intent", "Item"}


class Module:
    def __init__(self, key, card, ref, sources, package):
        self._key, self._card, self._ref = key, card, ref
        self.name, self.version, self.api = key[1], key[2], API
        self._sources, self._package = sources, package
        self._sessions = weakref.WeakSet()
        self._slow = 0
        self._methods = {"see", "report", "lost", "pressed"}
        if self.name != "battle":
            self._methods.add("next")
        if self.name == "explore":
            self._methods.add("left")
        if self.name == "events":
            self._methods.update(("now", "learned", "calendar"))

    def _drop(self):
        for session in list(self._sessions):
            session._raw = None
        self._sources.drop()
        self._package = None

    def info(self):
        return {k: v for k, v in self._card.items() if k != "files"}

    def part(self, kind):
        """这一版自己的数据格式，主程序照着填画面、现状，再交给会话。只给下面这几样，不给能干活的。"""
        value = getattr(self._package, kind, None) if kind in _PARTS else None
        _require(isinstance(value, type), "这一版功能里没有这样东西，请更新这项功能。")
        return value

    def _guard(self, call, valid, making=False):
        _enabled(self.name)
        _require(self._package is not None and self._key not in _disabled, _STOPPED)

        def unwanted():                     # 他正好在这时关软件，包被收走了，后面的出错不怪这一版
            return self._package is None or _given_up(self._key)

        try:
            with _timed(self._key) as start:
                value = call()
                _require(not unwanted(), _STOPPED)                  # 等不及放弃了才回来的，不要
                correct = valid(value)
                elapsed = _clock() - start
        except BaseException as exc:
            if unwanted():
                raise Trouble(_STOPPED) from exc
            if making and isinstance(exc, (OSError, ValueError)):   # 多半是缺资料、资料换了版，不怪这一版
                logger.warning("功能包 %s 没能开始", self.name, exc_info=True)
                raise Trouble(_DATA) from exc
            raise _failure(self._key, "这项功能运行出错") from exc
        if not correct:
            raise _failure(self._key, "这项功能给出的结果不对")
        if making:                          # 头一次要读资料，十几秒也正常，不算答得慢
            return value
        limit = .15 if self.name == "battle" else .5
        self._slow = self._slow + 1 if elapsed > limit else 0
        if self._slow >= 3:
            raise _failure(self._key, "这项功能连续三次反应太慢")
        return value

    @_public
    def make(self, setup):
        with _turn(self.name):
            def start():
                p = self._package
                options = p.Setup(**setup) if type(setup) is dict else setup
                return getattr(p, NAMES[self.name])(options)

            def valid(session):
                return type(session) is getattr(self._package, NAMES[self.name]) and all(
                    callable(getattr(session, method, None)) for method in self._methods)

            with _lock:
                fresh = self._key[0] == ROOT and _state().get(self.name, {}).get("fresh", False)
            _opening(self._key, fresh)
            try:
                raw = self._guard(start, valid, True)
            finally:
                _opened(self._key)
            wrapped = _Session(self, raw)
            self._sessions.add(wrapped)
            return wrapped


@_public
def load(name):
    """新版有问题时只换回记录，不擅自重发旧动作。下一次显式装载才用旧版。"""
    with _turn(name):
        _enabled(name)
        with _lock:
            entry = _state().get(name)
        _require(entry and entry["current"], "请先安装这项功能。")
        ref = entry["current"]
        _require(not withdrawn(name, ref[0]), "这一版已经撤回，不能再用。")
        key = ROOT, name, ref[0]
        _require(key not in _disabled, _STOPPED)
        if key not in _active and _crashed(key):
            _opened(key)
            raise _failure(key, "上次打开这项功能时软件停住了", loading=True)
        try:
            card, code = _verified(name, ref)
        except (FileNotFoundError, NotADirectoryError) as exc:      # 整个文件夹没了，等多久也不会好
            raise _failure(key, "功能包有损坏", loading=True, cure="请重新安装这项功能。") from exc
        except (Unfit, OSError, MemoryError):       # 对不上、正被占着、内存不够：这一版没坏，不退
            raise
        except Exception as exc:
            raise _failure(key, "功能包有损坏", loading=True, cure="请重新安装这项功能。") from exc
        if key in _active:
            return _active[key]
        sources = _Sources(name, ref[0], code)
        sys.meta_path.insert(0, sources)
        _opening(key, entry["fresh"])
        try:
            with _timed(key):
                package = importlib.import_module(sources.prefix)
                _require(type(package.API) is int and package.API == API and
                         all(isinstance(getattr(package, attr, None), type) for attr in
                             ("Setup", NAMES[name], "Intent", *(() if name == "battle" else ("Step",)))))
            with _lock:
                _require(not _given_up(key), _STOPPED)              # 等不及放弃了才回来的，不要
                _active[key] = h = Module(key, card, ref, sources, package)
            return h
        except BaseException as exc:
            sources.drop()
            if _given_up(key):
                raise Trouble(_STOPPED) from exc
            raise _failure(key, "这项功能打不开", loading=True) from exc
        finally:
            _opened(key)


def release_all():
    """退出软件时叫。只拿清单那把锁，有功能卡着也马上走得掉。"""
    with _lock:
        with _timer_lock:
            running = [key for _, key in _started.values()]
        for key in running:                 # 开到一半他自己关的，不是跟着一起停的
            _opened(key)
        for h in _active.values():
            h._drop()
        _active.clear()


# 只认外面网站的名字。数字地址、没有点的名字、家里路由器和本机用的几种结尾，一律不去：跳转是别人给的。
_HOST = re.compile(r"(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
_HOME = re.compile(r"\.(?:localhost|localdomain|local|lan|home|internal|intranet|arpa)$")


def _address(url):
    _require(type(url) is str and len(url) <= 4096 and url.isascii() and not re.search(r"[\s\\\x00-\x1f\x7f]", url))
    parts = urlsplit(url)
    _require(parts.scheme == "https" and parts.hostname and "@" not in parts.netloc
             and "#" not in url and parts.port in (None, 443)
             and _HOST.fullmatch(parts.hostname.lower()) and not _HOME.search(parts.hostname.lower()))


def withdrawn(name, version):
    from src.kibo import module_sign
    body = module_sign.kept() or {}
    for item in body.get("revoked", []):
        if (item["name"], item["version"]) == (name, version):
            return item["why"] or "这一版已经撤回。"
    return ""


def _fit(row):
    _require(_version(row["min_app"]) <= _version(APP_VERSION) and row["API"] == API,
             "软件版本太旧，请先更新软件。", Unfit)


def _same(row, card):
    _require(all(row[key] == card[key] for key in ("name", "version", "API", "min_app"))
             and row.get("needs", {}) == card.get("needs", {}))


@_public
def catalogue():
    """每次从签名原文重建，不沿用页面可改的字典。一个包可以有好几个版本。"""
    from src.kibo import module_sign
    if not module_sign.available():
        return {}
    with _lock:
        body = module_sign.kept() or {}
        contents = _state(anew=True)
    banned = {(item["name"], item["version"]) for item in body.get("revoked", [])}
    result = {}
    for name in NAMES:
        current = contents.get(name, {}).get("current")
        choices = [r for r in body.get("modules", []) if r["name"] == name and (name, r["version"]) not in banned
                   and (not current or _version(r["version"]) >= _version(current[0]))]
        if not choices:
            continue
        choices.sort(key=lambda r: _version(r["version"]), reverse=True)
        latest = choices[0]
        take = next((r for r in choices if _version(r["min_app"]) <= _version(APP_VERSION) and r["API"] == API), latest)
        result[name] = dict(take, urls=tuple(take["urls"]), later=latest if take is not latest else None)
    return result


@_public
def look(fetch, *, stop=None):
    from src.kibo import module_sign
    _require(module_sign.available(), module_sign.problem() or _NONE)
    _idle(stop)
    _address(INDEX_URL)
    raw = fetch(INDEX_URL, module_sign.LIMIT)
    _idle(stop)
    module_sign.keep(raw)
    return tuple(catalogue().values())


@_public
def get(fetch, name, *, stop=None, expected=None):
    """每个地址只试一次。下载时和安装前各自核对签过的清单。"""
    from src.kibo import module_net
    offer = catalogue().get(name)
    _require(offer and (expected is None or expected == offer), "请先检查有没有新版。")
    _fit(offer)
    filename = _identity(name, offer["version"])
    missing = 0
    for url in offer["urls"]:
        _idle(stop)
        try:
            raw = fetch(url, offer["size"])
        except module_net.Cancelled:
            raise
        except module_net.Missing:
            missing += 1
            continue
        except (OSError, module_net.Bad):
            continue
        if type(raw) is not bytes or len(raw) != offer["size"] or _hash(raw) != offer["sha256"]:
            continue
        _idle(stop)
        card, _ = _zip(raw, filename, stop=stop)
        _same(offer, card)
        _require(catalogue().get(name) == offer, "版本已经变化，请重新确认。")
        path = ROOT / "_downloads" / filename
        _real(ROOT)
        _real(path.parent)
        path.parent.mkdir(parents=True, exist_ok=True)
        _idle(stop)
        _atomic(path, raw)
        return path
    if missing == len(offer["urls"]):
        raise module_net.Missing()
    raise Trouble("下载没有成功或文件有损坏，请稍后再试。")
