"""随软件带的数据包：没有本机资料的电脑，靠它贴地飞、看蛋巢、配队养成。只读写自己的文件，不碰游戏，不产生任何键鼠输入。

一个文件 ok-kibo-data-<资源版本>.zip，由 tools/build_data_pack.py 从本机数据压成。第一次用的时候展开成 user_data/game_data/<资源版本>/，
和本机自己做的同一种格式，读的人不用管是哪来的。展开来的多一个 pack.json，清单里写着是包来的；本机自己做的，好的坏的都不动。
装了什么、怎么核对、怎么退回去，见 docs/spec/data-pack.md。
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import lzma
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from collections import namedtuple
from contextlib import closing, suppress
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np

from src.kibo import game_data, game_version
from src.kibo.servers import NAMES
from src.kibo.colliders import Table
from src.kibo.game_data import NODATA, NO_TERRAIN, SOLID, UNIT_M

ROOT = Path(__file__).resolve().parents[2]
SHIPPED, FETCHED = ROOT / "assets" / "game_data", ROOT / "user_data" / "data_pack"       # 随安装包带来的放这里；下载来的放这里
FORMAT = 1                      # 包的写法变了就加一：旧软件碰到新写法会说清楚，不硬读
NAME = re.compile(r"ok-kibo-data-(\d+)\.zip")
TABLE = re.compile(r"[a-z]+\.(json|sqlite)|[a-z]+_icons\.npz")            # 数值表、读画面的小图只认这样的名字，别的一律不往外写
UNDER = -32767                  # 底埋在地下的石头，底到底多深没有人问，一律写成这个
EDGE_M = .001                   # 碰撞体取整到 2 厘米，展开时上下各让出这么多：正好压在门槛上的（够不够 3 米高、钻不钻得过去）一律按挡路算
OURS = "随软件带的数据包"        # 清单的 source 写着这句的，是包展开来的
WAITS = (.1, .2, .4, .8, 1.5, 3., 5.)                   # 文件正被别的程序看着：隔几秒再试，前后等十来秒
AGAIN = "再找一次，或者重开软件。"                       # 界面上的按钮就叫「再找一次」；日志和别处没有按钮，也说得通
BROKEN = (zipfile.BadZipFile, lzma.LZMAError, ValueError, LookupError, TypeError, AttributeError, EOFError, RuntimeError)     # 包坏了会碰上的
SIDE, MOST = 4096, 400_000_000  # 一张图最大多少格、整个包展开前一共多少字节。现在是 2597 格、0.87 亿；大得离谱的是坏包，不能照着去要内存
TRIES, WAIT_S, SLOW_S, PIECE = 3, 2., 20., 1 << 16      # 每个地址试几遍、隔几秒；几秒没动静算断；一口取多少
logger = logging.getLogger(__name__)
_lock, _tried, _failed = threading.Lock(), set(), {}     # 这次打开软件看完了的文件夹；没装成的是为什么
_mended, _torn = {}, {}                                  # 这次打开软件核过的文件夹：哪几张图值得再读一次；有图坏了的：(给用户看的话, 文件夹, 哪张图)
_changes = 0

State = namedtuple("State", "kind version game words")


class Trouble(RuntimeError):
    """没装成、没下成。那句话可以直接给用户看。"""


class Stopped(Exception):
    """用户叫停了。下了一半的留着，下次接着下。"""


class _Short(OSError):
    """没下完就断了。"""


class _Other(OSError):
    """那边给的不是这个文件，多半是一张网页。"""


@dataclass(frozen=True)
class Source:
    """去哪下载。大小和 sha256 写死在软件里，下来的东西对不上就不要，所以放在谁那里都不怕被换。"""
    version: str
    bytes: int
    sha256: str
    urls: tuple                 # https 开头，前面的不行就换后面的


SOURCE = Source("", 0, "", ())  # 放哪里主人还没定。空着时没有「下载」这回事


# ---- 展开 ----

def _numbers(raw):
    """一串 16 位的数。压的时候低 8 位排一起、高 8 位排一起，正负交错着编号，这样最好压。"""
    low, high = np.frombuffer(raw, np.uint8).reshape(2, -1)
    mixed = low | high.astype(np.uint16) << 8
    return mixed >> 1 ^ (0 - (mixed & 1))


def _walk(raw):
    """每个数只记比前一个多多少。"""
    return np.cumsum(_numbers(raw), dtype=np.uint16).view(np.int16)


def _grid(raw, shape):
    """一张高度图，横竖两个方向都只记差多少。按 16 位绕着圈加，中间绕出去的会绕回来。"""
    return np.cumsum(np.cumsum(_numbers(raw).reshape(shape), 1, np.uint16), 0, np.uint16).view(np.int16)


def marks(ground, surface):
    """从两张高度图猜每格的标记：没有地形、顶上是宽的石头或屋顶。水面和猜错的另外记。"""
    bare = ground == NODATA
    roof = ~bare & (surface != NODATA) & (surface.astype(np.int32) - ground > round(.5 / UNIT_M))
    return np.where(bare, NO_TERRAIN, np.where(roof, SOLID, 0)).astype(np.uint8)


def unfold(read, row):
    """一张图：包里的几段 → (ground, surface, flags, solids)，和 game_data 要的一样。read(哪一段) 给字节。"""
    h, w = shape = tuple(row["shape"])
    known, seen = np.unpackbits(np.frombuffer(read("known"), np.uint8), count=2 * h * w).reshape(2, h, w).astype(bool)
    ground, rise = _grid(read("ground"), shape), _grid(read("rise"), shape)
    surface = np.where(seen, np.where(known, ground + rise, rise), NODATA).astype(np.int16)      # 没有地形的格，rise 记的就是高度
    ground = np.where(known, ground, NODATA).astype(np.int16)
    flags = marks(ground, surface) ^ np.frombuffer(read("flags"), np.uint8).reshape(shape)
    return ground, surface, flags, _solids(read, row, surface)


def _solids(read, row, surface):
    """碰撞体表。每格先是底埋在地下的那一段（只记顶比地面高多少），再从低到高是悬着的几段。格子先走 x 再走 z。"""
    h, w = surface.shape
    rest = np.unpackbits(np.frombuffer(read("rest"), np.uint8), count=h * w).astype(bool)
    over, lows = np.frombuffer(read("over"), np.uint8), _walk(read("lows"))
    if over.sum(dtype=np.int64) != len(lows):           # 先对上再要内存
        raise ValueError("悬着的段数对不上")
    starts = np.r_[0, np.cumsum(rest + over.astype(np.int32))]
    lo, hi = np.full((2, starts[-1]), UNDER, np.int16)
    first, base = starts[:-1], np.where(surface == NODATA, 0, surface).T.ravel()
    hi[first[rest]] = base[rest] + _numbers(read("tops")).view(np.int16)
    at = np.concatenate([(first + rest)[over > k] + k for k in range(over.max(initial=0))] or [first[:0]])
    lo[at], hi[at] = lows, _walk(read("highs"))
    metres = [(v * UNIT_M + more).astype(np.float32) for v, more in ((lo, -EDGE_M), (hi, EDGE_M))]
    return Table(float(row["x0"]), float(row["z0"]), w, h, float(row["cell"]), starts.astype(np.int32), *metres)


# ---- 装 ----

def _card(path):
    """包的清单，和它的指纹（用来认是不是同一个包）。"""
    with zipfile.ZipFile(path) as pack:
        raw = pack.read("manifest.json")
    told = json.loads(raw)
    if (told["format"], told["schema"]) != (FORMAT, game_data.SCHEMA):
        raise Trouble("这个数据包和现在的软件对不上，把软件更新到最新。")
    if (not told["version"].isdigit() or not all(re.fullmatch("[a-z]+", region) and max(row["shape"]) <= SIDE for region, row in told["regions"].items())
            or sum(row["bytes"] for row in told["files"].values()) > MOST):
        raise ValueError("清单写得不对")
    return told, hashlib.sha256(raw).hexdigest()


def install(path, root=None, bad=()):
    """装一个包，返回展开好的文件夹。同一版本机自己做过的原样留着。装不成抛 Trouble，什么都不留下。bad：已经装着这个包，只重装这几个坏了的文件。"""
    root = Path(root or game_data.ROOT)
    work = None
    try:
        told, mark = _card(path)
        target = root / told["version"]
        if _mine(target):
            return target
        root.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(root)[2] < told["unpacked"] * 1.1:
            raise OSError(errno.ENOSPC, "")
        work = root / f"_unpacking-{told['version']}-{os.getpid()}"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        _unpack(path, told, mark, work, bad)
        _slip(work, target, bad) if bad else _swap(work, target)
        return target
    except OSError as error:
        if error.errno == errno.ENOSPC:
            raise Trouble(f"硬盘满了，游戏数据展开要 {told['unpacked'] / 1e6:.0f} MB。腾出地方以后{AGAIN}") from error
        raise Trouble(f"游戏数据没装上：文件正被别的程序占着，或者写不进去。过一会儿{AGAIN}") from error
    except MemoryError as error:
        raise Trouble(f"内存不够，游戏数据没展开。关掉几个别的软件以后{AGAIN}") from error
    except Trouble:                                     # 它也算 RuntimeError，别被下面那句改了说法
        raise
    except BROKEN as error:
        raise Trouble("数据包坏了，重新装一次软件就好。") from error
    finally:
        if work is not None:
            _discard(work)


def _unpack(path, told, mark, work, bad=()):
    with zipfile.ZipFile(path) as pack:
        def read(name):
            if pack.getinfo(name).file_size != told["files"][name]["bytes"]:
                raise ValueError(f"{name} 的大小和清单对不上")
            raw = pack.read(name)
            if hashlib.sha256(raw).hexdigest() != told["files"][name]["sha256"]:
                raise ValueError(f"{name} 和清单对不上")
            return raw
        for region, row in told["regions"].items():
            if not bad or any(name.startswith(f"{region}-") for name in bad):
                _spread(read, region, row, work)
        for name in filter(TABLE.fullmatch, told["files"]):
            if not bad or name in bad:
                (work / name).write_bytes(read(name))
    files = {p.name: {"bytes": p.stat().st_size, "sha256": _print(p)} for p in sorted(work.iterdir())}
    _write(work / "manifest.json", {
        "schema": told["schema"], "version": told["version"], "built_beijing": told["built_beijing"], "source": OURS,
        "regions": {region: {k: v for k, v in row.items() if k != "shape"} for region, row in told["regions"].items()},
        "files": {name: row for name, row in files.items() if not TABLE.fullmatch(name)}})      # 数值表、小图用户可以换成自己的，大小不写死
    _write(work / "pack.json", {"id": mark, "files": files})


def _spread(read, region, row, work):
    """一张图展开、写到盘上。单独一个函数：做完就放掉，不和下一张图一起压在内存里。"""
    *grids, solids = unfold(lambda name: read(f"{region}/{name}"), row)
    for name, grid in zip(("ground", "surface", "flags"), grids):
        np.save(work / f"{region}-{name}.npy", grid)
    solids.save(work / f"{region}-solids.npz")


def _print(path):
    """指纹。一段一段地读：几十兆整个读进来，内存紧的时候会要不到。"""
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _write(path, card):
    path.write_text(json.dumps(card, ensure_ascii=False, indent=1), encoding="utf-8")


def _copy(path, to):
    """用户自己的东西拷过去，真的落到盘上才算：原来那份马上要删。"""
    with open(path, "rb") as source, open(to, "wb") as target:
        shutil.copyfileobj(source, target)
        target.flush()
        os.fsync(target.fileno())
    shutil.copystat(path, to)


def _flush(path):
    with open(path, "rb+") as file:
        os.fsync(file.fileno())


def _discard(folder):
    """整个扔掉。用户的只读文件也扔：要留的已经拷走了。正被占着的先留着，过一天 _tidy 再收。"""
    def push(call, path, _):
        with suppress(OSError):
            os.chmod(path, stat.S_IWRITE)
            call(path)
    shutil.rmtree(folder, onexc=push)


def _patient(call, *args):
    """网盘、杀毒、索引会把刚写好的文件打开看一眼，这时 Windows 不让改它所在文件夹的名字，有的还不让写它：等它看完。"""
    for wait in WAITS:
        try:
            return call(*args)
        except PermissionError:
            time.sleep(wait)
    return call(*args)


def _mine(folder):
    """本机自己做的。看清单是谁写的：用工具重做、从别处拷回来的，旁边会留着以前那个包的 pack.json，不能只看它在不在。"""
    try:
        return json.loads((folder / "manifest.json").read_text(encoding="utf-8")).get("source") != OURS
    except FileNotFoundError:
        return False
    except (OSError, ValueError, AttributeError):
        return not (folder / "pack.json").exists()      # 清单坏了，看不出是谁写的


def _unpacked(folder):
    """包展开来的那些文件：{名字: 大小和 sha256}。不是包展开来的、单子坏了的是空的。"""
    try:
        return dict(json.loads((folder / "pack.json").read_text(encoding="utf-8"))["files"])
    except (OSError, ValueError, LookupError, TypeError):
        return {}


def _ours(folder):
    """包展开来的那些里面，能扔、能换的：还是原样的，没了的，坏了的。用户重做、手改过的不算，写错了一个逗号也留着让他自己改。"""
    return {name for name, row in _unpacked(folder).items() if not (path := folder / Path(name).name).is_file() or _print(path) == row["sha256"] or _ruined(path)}


def _ruined(path):
    """蓝屏以后全是零，或者资料库、小图坏了一截：谁也改不好，不会是用户想留的。"""
    if not path.read_bytes().strip(b"\0"):
        return True
    if path.suffix == ".npz":
        try:
            with zipfile.ZipFile(path) as box:
                return box.testzip() is not None
        except (*BROKEN, zlib.error):
            return True
    if path.suffix != ".sqlite":
        return False
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as con:
            return con.execute("PRAGMA quick_check").fetchone()[0] != "ok"
    except sqlite3.DatabaseError as error:
        return not isinstance(error, sqlite3.OperationalError)      # 打不开（正被占着）不等于坏了


def _swap(work, target):
    """换上去。用户自己的东西（自己重做的小图、数值表，子文件夹）都留着，同名的也以它们为准。断在哪一步都不丢：见 _tidy。"""
    old = None
    if target.exists():
        made, gone = _unpacked(work), {"manifest.json", "pack.json", *_ours(target)}
        for path in target.iterdir():
            if path.is_dir():
                shutil.copytree(path, work / path.name, copy_function=_copy)
            elif path.name not in gone and (TABLE.fullmatch(path.name) or path.name not in made):
                if path.name in made and (made[path.name]["sha256"] == _print(path) or _ruined(path)):
                    continue                            # 和新包里的一模一样，算包的：单子坏过一次，以后还能跟着包换新。坏了的也用包里的
                _copy(path, work / path.name)
                made.pop(path.name, None)
        _write(work / "pack.json", json.loads((work / "pack.json").read_text(encoding="utf-8")) | {"files": made})
        old = target.with_name(f"_unpacking-old-{target.name}-{os.getpid()}")
    for name in (*_unpacked(work), "manifest.json", "pack.json"):       # 刚写完就蓝屏的话，会留下大小对、里面全是零的文件：先真的落到盘上，再换名字
        _patient(_flush, work / name)
    if old is not None:
        _patient(os.replace, target, old)
    try:
        _patient(os.replace, work, target)
    except OSError:
        if old is not None:
            _patient(os.replace, old, target)           # 换不上，把原来的放回去
        raise
    if old is not None:
        _discard(old)


def _slip(work, target, bad):
    """只把坏了的几个换进去。另一张图的文件软件自己多半正开着，这时整个文件夹改不了名字。有的换不进去，别的照换，换完再抛。
    单子最后换：换到一半断了，大小对不上的，下次打开软件时会整个重装。"""
    made, put, stuck = _unpacked(work), [], None
    for name in bad:
        _patient(_flush, work / name)
    for name in bad:
        with suppress(OSError):
            os.chmod(target / name, stat.S_IWRITE)      # 带着「只读」的，Windows 不让换
        try:
            os.replace(work / name, target / name) if stuck else _patient(os.replace, work / name, target / name)       # 等过一回了，别每个都等十来秒
            put.append(name)
        except OSError as error:
            stuck = error
    for name in ("pack.json", "manifest.json") if put else ():
        card = json.loads((target / name).read_text(encoding="utf-8"))
        card["files"].update({one: made[one] for one in put if one in card["files"]})
        _write(work / name, card)
        _patient(_flush, work / name)
        _patient(os.replace, work / name, target / name)
    if stuck:
        raise stuck


def _tidy(root):
    """上次没做完留下的，先收拾再看地方够不够：半截自己就占着几十兆。换到一半断了的，把原来的放回去，里面有用户自己的东西。
    放不回去就抛 OSError，这次什么都不装：装了新的，下次就会把它当成垃圾收掉。"""
    for left in root.glob("_unpacking-*"):
        home = root / left.name.split("-")[2] if left.name.startswith("_unpacking-old-") else None
        try:
            if home is not None and not home.exists():
                _patient(os.replace, left, home)
            elif time.time() - left.stat().st_mtime > 86400:                # 今天的先留着，可能是另一个窗口正在展开
                _discard(left)
        except FileNotFoundError:
            pass                                        # 另一个窗口刚收拾掉


def _settled(folder, mark):
    """不用再装：本机自己做的；或者就是这个包展开来的，一个文件都没坏。"""
    if _mine(folder):
        return True
    try:
        card = json.loads((folder / "pack.json").read_text(encoding="utf-8"))
        return (card["id"] == mark and game_data._manifest(folder) is not None
                and all((folder / name).stat().st_size == row["bytes"] for name, row in card["files"].items()))
    except (OSError, ValueError, LookupError, TypeError):
        return False


def _retire(root, version):
    """换了新版，以前的包和它展开来的就用不着了。只删自己写的、没人改过的那些文件，别的留着。"""
    for folder in root.iterdir():
        try:
            if folder.name.isdigit() and int(folder.name) < version and _unpacked(folder) and not _mine(folder):
                for name in (*_ours(folder), "manifest.json", "pack.json"):
                    (folder / Path(name).name).unlink(missing_ok=True)
                folder.rmdir()
        except OSError:
            pass                                        # 正被占着的下次再说；里面还有别人的东西，文件夹就留着
    for path in FETCHED.glob("*.zip"):
        if (found := NAME.fullmatch(path.name)) and int(found[1]) < version:
            path.unlink(missing_ok=True)


def prepare():
    """软件带着的、下载来的包里挑最新的，没展开过就展开，处理器要算五秒左右。一次打开软件只试一遍，别的线程等它做完。这次装上了返回 True。
    装不成只写日志，照没有数据那样用，不能让软件打不开。"""
    root = game_data.ROOT
    if root in _tried:                                  # 早做完了的不碰锁：mend 可能正拿着它重装一张图，界面来问另一张，不能陪着等
        return False
    with _lock:
        if root in _tried:
            return False
        try:
            return _prepare(root)
        except Exception as error:
            _failed[root] = (f"游戏数据没装上：文件正被别的程序占着，或者写不进去。过一会儿{AGAIN}" if isinstance(error, OSError)
                             else f"游戏数据没装上，软件自己出了错，缘故写在日志里。{AGAIN}")
            logger.exception("看有没有新的数据包时出错，照没有那样用")
            return False
        finally:
            _tried.add(root)


def mend(folder, region):
    """清单说有这张图，却读不出来，叫一声：照装的时候记下的指纹核一遍，坏了的重装。这张图值得再读一次的返回 True。
    一次打开软件只做一遍，别的线程等它做完。界面线程不等，放到后台去做，这次先当没有。平时不核：打开软件时只比大小。
    自己出了什么错都不往外抛：问的人照没有数据那样飞，不能因为它停下。"""
    try:
        if _mine(folder) or not _unpacked(folder):
            return False
        if threading.current_thread() is threading.main_thread():
            if folder not in _mended and not busy():
                threading.Thread(target=mend, args=(folder, region), name="kibo-data-mend", daemon=True).start()
        else:
            with _lock:
                if folder not in _mended:
                    _mended[folder] = _mend(folder, region)
                    if _mended[folder]:
                        _fresh()
    except Exception as error:
        logger.exception("核 %s 的数据时出错，照没有那样用", region)
        _mended[folder] = ()
        _torn[folder.parent] = f"{_called([region])}的地形数据没读出来，那里先照录制好的路线飞，不贴地。{_because(error)}", folder, region
    return region in _mended.get(folder, ())


def _mend(folder, region):
    """返回值得再读一次的那几张图。"""
    root = folder.parent
    bad = sorted(_broken(folder), key=lambda name: name != "places.json" and not name.startswith(f"{region}-"))        # 先换问的这张图的
    if not bad:                                         # 一时没读成，或者另一个窗口刚修好
        logger.warning("%s 的数据读不出来，可是文件没有坏，不重装", region)
        return region,
    hurt = _needing(folder, bad)
    what = f"{_called(hurt)}的地形数据坏了"
    _torn[root] = f"{what}，正在重装，等十来秒。", folder, region
    logger.warning("%s，正在重装：%s", what, "、".join(bad))
    left = []
    try:
        mark = json.loads((folder / "pack.json").read_text(encoding="utf-8"))["id"]
        path = next((path for path in _packs() if _same(path, mark)), None)
        if path is None:
            raise Trouble("重装要用的那一份也找不到了，重新装一次软件就好。")
        game_data._load.cache_clear()                   # 坏的那几个可能还开着
        install(path, root, bad)
    except Exception as error:
        logger.warning("%s，没全装好", what, exc_info=True)
        left, why = bad, _because(error)
        with suppress(Exception):
            left = [name for name in _broken(folder, True) if name in bad]              # 有的可能已经换好了，只说还坏着的
    still = _needing(folder, left)
    if still:
        _torn[root] = f"{_called(still)}的地形数据坏了，没能重装好，那里先照录制好的路线飞，不贴地。{why}", folder, region if region in still else still[0]
        logger.warning("%s", _torn[root][0])
    else:
        _torn.pop(root, None)
        logger.info("%s，重装好了", what)
    return tuple({region, *hurt}.difference(still))


def _broken(folder, unseen=False):
    """展开来的里面，读地形要用、又坏了的那几个文件。unseen：正被占着、看不了的算不算坏。"""
    return [name for name, row in _unpacked(folder).items()
            if (name == "places.json" or not TABLE.fullmatch(name)) and _spoiled(folder / Path(name).name, row, unseen)]


def _needing(folder, names):
    """这几个文件坏了，哪几张图读不出来。传送点那张表每张图都要用。"""
    maps = dict.fromkeys(name.partition("-")[0] for name in _unpacked(folder) if not TABLE.fullmatch(name))
    return [one for one in maps if any(name == "places.json" or name.startswith(f"{one}-") for name in names)]


def _called(maps):
    from src.kibo.place_text import MAPS
    return "、".join(MAPS.get(one, one) for one in maps)


def _because(error):
    if isinstance(error, Trouble):
        return str(error)
    return f"内存不够，关掉几个别的软件以后{AGAIN}" if isinstance(error, MemoryError) else f"软件自己出了错，缘故写在日志里。{AGAIN}"


def _spoiled(path, row, unseen):
    """展开来的这个文件坏没坏。传送点那张表用户可以自己改，整个是零的才算坏。"""
    try:
        return _print(path) != row["sha256"] and (not TABLE.fullmatch(path.name) or _ruined(path))
    except PermissionError:
        return unseen                                   # 正被别的程序占着，看不了，不等于坏了；本来就坏着的，也不等于好了
    except (OSError, LookupError, TypeError):
        return True                                     # 没了，硬盘读不出来，或者单子上这一行坏了


def _same(path, mark):
    try:
        return _card(path)[1] == mark
    except (OSError, *BROKEN):
        return False


def torn():
    """有图的数据坏了：正在重装，或者为什么没重装好，一句能直接给用户看的话；没有这回事是空的。不读盘，界面线程可以叫。"""
    return _torn.get(game_data.ROOT, ("",))[0]


def busy():
    """别的线程正在展开。界面线程看到是真，就先别要数据：要陪着等十来秒。"""
    return _lock.locked()


def why():
    """这次为什么没有数据，写在「没有资料」下面；没出过岔子是空的。不读盘，界面线程可以叫。"""
    return _failed.get(game_data.ROOT, "")


def again():
    """用户点了「再找一次」：腾出地方、别的程序放开文件以后，不用重开软件。这次装上了返回 True。可能要等十来秒，在后台线程里叫。"""
    with _lock:
        _tried.discard(game_data.ROOT)
        _failed.pop(game_data.ROOT, None)
        _, *sick = _torn.pop(game_data.ROOT, ("",))
        if sick:
            _mended.pop(sick[0], None)
    came = prepare()
    healed = bool(sick) and mend(*sick)
    if came or sick:                                    # 没装成也清：可能是另一个窗口修好的，这里还记着「没有」
        _fresh()
    return healed or came


def changes():
    """这次打开软件，数据装上、重装过几回。自己记着「没有」的，看它变了就再问一次。"""
    return _changes


def _fresh():
    """刚装上、重装过：以前问到的「没有」都不算了。"""
    global _changes
    from src.kibo import exact_ground, no_go, swept
    _changes += 1
    game_data._load.cache_clear()                       # 换到一半时来读的，也会记着「没有」
    exact_ground.forget()                               # 跑图和「看过的地方」整个会话只问一次，刚才问到的是「没有」
    no_go.forget()                                      # 以前手画的圈放不放开，看的是那一块有没有地形
    swept.renew()                                       # 正有一本按没有地形记的账，等它记完再换


def _packs():
    return [p for folder in (FETCHED, SHIPPED) if folder.is_dir() for p in folder.iterdir() if NAME.fullmatch(p.name)]


def _prepare(root):
    _tidy(root)
    found = []
    for path in _packs():
        try:
            told, mark = _card(path)
            found.append((int(told["version"]), told["built_beijing"], path, mark))
            continue
        except Trouble as error:
            _failed[root] = str(error)
        except OSError:
            _failed[root] = f"数据包正被别的程序占着，这次没读成。过一会儿{AGAIN}"
        except BROKEN:
            _failed[root] = "数据包坏了，重新装一次软件就好。"
        logger.warning("数据包 %s 用不了：%s", path.name, _failed[root], exc_info=True)
    have = max((version for version, *_ in game_data._scan(root)), default=0)
    for version, _, path, mark in sorted(found, reverse=True):
        if version < have:
            break                                       # 本机已经有更新的
        try:
            if fresh := not _settled(root / str(version), mark):
                install(path, root)
            _failed.pop(root, None)                     # 前面有一个用不了也没关系，这个装上了
            _retire(root, version)
            return fresh
        except Trouble as error:
            _failed[root] = str(error)
            logger.warning("数据包 %s 没装上：%s", path.name, error)
    return False


# ---- 现在怎样 ----

def state():
    """有没有数据、和游戏是不是同一版，给界面说的一句话。kind：none 没有；fits 对得上，或者还没见过游戏的版本；old 游戏更新过了；ahead 数据比游戏新；
    abroad 上回玩的是外服，它现在这一版的地形没和我们的比过（game_version.ground）：数据照用，飞高一点。比过的就是 fits。外服不说谁新谁旧。"""
    packs, seen = game_data.packages(), game_version.last_seen()
    if not packs:
        return State("none", None, seen, (why() or "这台电脑上没有游戏数据。") + "跑图照录制好的路线飞，不贴地；蛋巢、反复打一种奇波、配队养成、仓库家园这几样先用不了。")
    version = packs[0][0]
    if (lang := game_version.server()) in NAMES:
        if game_version.ground(lang) == "same":
            return State("fits", version, game_version.last_seen(lang=lang), "")
        return State("abroad", version, game_version.last_seen(lang=lang), f"你上回玩的是{NAMES[lang]}。它现在这一版的地形还没核对过，照样能飞，会飞高一点，请在旁边看着。")
    if seen is None or seen == (fits := game_version.same(version)):
        return State("fits", version, seen, "")
    if seen > fits:
        stuck = why()                            # 新的一份已经带来了，只是没装上
        return State("old", version, seen, "游戏更新过了，软件带的地形资料还是上一版的，照样能用，飞的时候高一点。地图要是有改动，可能会撞上新加的东西，碰到了请告诉我们；刷新点、配队养成的数字也可能对不上。"
                                           + (f"新的一份没装上：{stuck}" if stuck else "软件更新以后会自己换上新资料。"))
    return State("ahead", version, seen, "软件带的资料比你的游戏新，照样能用。先把游戏更新好会更准。")


# ---- 下载 ----

def can_fetch():
    """界面上该不该有「下载数据」：定了放哪里，本机又没有这一版。"""
    return bool(SOURCE.urls) and int(SOURCE.version) > max((version for version, *_ in game_data.packages()), default=0)


def fetch(source=None, progress=lambda done, total: None, stop=lambda: False):
    """把数据包下载下来，返回文件，下次打开软件时展开。断了接着下，一个地址不行换下一个。要在后台线程里叫。
    没下成抛 Trouble；stop() 说停就抛 Stopped。"""
    source = source or SOURCE
    if not source.urls:
        raise Trouble("还没有可以下载数据的地方，等软件更新。")
    for url in source.urls:
        spot = urlsplit(url)
        if spot.scheme != "https" and (spot.scheme, spot.hostname) != ("http", "127.0.0.1"):
            raise Trouble("下载数据的网址不对，等软件更新。")
    done = FETCHED / f"ok-kibo-data-{source.version}.zip"
    part, why = done.with_name(done.name + ".part"), ""
    if _right(done, source):
        return done
    for turn in range(TRIES):
        for url in source.urls:
            if why:
                _rest(WAIT_S * (turn + 1), stop)
            try:
                FETCHED.mkdir(parents=True, exist_ok=True)
                for _ in range(2 if part.is_file() else 1):         # 半截可能是别的地址给的一张网页：接上以后对不上，就在这个地址从头再下一次
                    _pull(url, part, source, progress, stop)
                    if _right(part, source):
                        os.replace(part, done)
                        return done
                    part.unlink()                       # 从头到尾有一处不对，说不清是哪一处，只能重来
                why = "下载来的文件和说好的对不上，已经删掉了。"
            except (OSError, HTTPException) as error:
                why = _plain(error, source)
    raise Trouble(why + "过一会儿再试，会接着上次的下。")


def _rest(seconds, stop):
    until = time.monotonic() + seconds
    while (left := until - time.monotonic()) > 0:
        if stop():
            raise Stopped
        time.sleep(min(.2, left))


def _right(path, source):
    if not path.is_file() or path.stat().st_size != source.bytes:
        return False
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest() == source.sha256


def _pull(url, part, source, progress, stop):
    """接着 part 往下取，取满为止。取不满抛 OSError；多出来的说明不是那个文件，留给外面对指纹。"""
    have = part.stat().st_size if part.is_file() else 0
    if have >= source.bytes:
        return
    here = [urllib.request.ProxyHandler({})] if urlsplit(url).hostname == "127.0.0.1" else []
    asked = urllib.request.Request(url, headers={"User-Agent": "ok-kibo", **({"Range": f"bytes={have}-"} if have else {})})
    with urllib.request.build_opener(*here).open(asked, timeout=SLOW_S) as answer:
        span = answer.headers.get("Content-Range") or ""
        total = span.rpartition("/")[2] if answer.status == 206 else answer.headers.get("Content-Length") or ""
        if total.isdigit() and int(total) != source.bytes:
            raise _Other                                # 一看大小就知道不是它，别动已经下了的那一截
        if have and not (answer.status == 206 and span.startswith(f"bytes {have}-")):
            have = 0                                    # 那边不认「从中间接着」，只好从头来
        with part.open("ab" if have else "wb") as file:
            while have <= source.bytes:
                if stop():
                    raise Stopped
                if not (piece := answer.read(PIECE)):
                    break
                file.write(piece)
                have += len(piece)
                progress(min(have, source.bytes), source.bytes)
    if have < source.bytes:
        raise _Short


def _plain(error, source):
    if isinstance(error, urllib.error.HTTPError):
        return ("放数据的地方找不到这个文件了。" if error.code in (404, 410) else "放数据的地方不让下。" if error.code in (401, 403, 451)
                else "放数据的地方现在忙不过来。")
    if getattr(error, "errno", None) == errno.ENOSPC:
        return f"硬盘满了，要腾出 {source.bytes / 1e6:.0f} MB。"
    if isinstance(error, _Other):
        return "放数据的地方给的不是这个文件。"
    return "网断了，没下完。" if isinstance(error, _Short) else "网连不上，或者放数据的地方打不开。"
