"""挂机单子做到哪了，随时存一份：软件崩了、电脑重启了，还能从断的那一样接着做。约定见 docs/spec/unattended.md。

只管存和读，不决定接不接着做。只用 Python 自带的，看着软件的那个小程序（guardian.py）也读它。
存两份：chain.json 和上一回的 chain.json.old。写到一半断了电，读得回上一回的。
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import math
import os
from pathlib import Path
from threading import RLock
import time
import uuid

from apmap.bsm.fsutil import RETRIES, discard, replace

logger = logging.getLogger(__name__)
VERSION = 1                             # 存的样子是第几版。样子一改就加一，旧的不硬读
USER = Path(__file__).resolve().parents[2] / "user_data"
FOLDER = USER / "unattended"
FILE, OLD, SIGNED_OUT = "chain.json", "chain.json.old", "kicked.json"          # 最后一个是 kicked.py 记的那份，在 user_data 里
OUT = "kicked", "barred", "signed_out"  # 停的缘故是这几种的，就是被退出来了
# 单子现在怎样，由叫的人给。没给的照默认，多给的原样留着
STATE = {
    "id": "",                           # 这一张单子的编号，new_id() 给的。重开的次数、被退出来的记号都认它
    "list": {},                         # 整张单子：chain.Plan.row()
    "index": 0,                         # 做到第几样，从 0 数
    "progress": {},                     # 这一样做到哪了：第几段、打了几分钟，随叫的人放什么
    "hours_left": None,                 # 这一样还剩几小时，说不出来的是 None
    "deadline": None,                   # 整张最晚做到几时，time.time() 那样的秒数。没有是 None
    "rescues": 0,                       # 自己想办法救过几回
    "restarts": 0,                      # 其中关掉重开过几回
    "ended": "",                        # 做完了、不做了：为什么
    "halted": "",                       # 全停了：为什么。空的才许接着做
}
QUICK = 2                               # 平时那几份被别的程序占着，试几下就算，过一会儿再来：在界面线程里，每试满一回要卡将近一秒
_lock = RLock()
_grumbled = ""                          # 没存成的那句写过了，存成一回再重新写


@dataclass(frozen=True)
class Saved:
    """读回来的。why 是空的才能接着做；别的是为什么不能：
    none 没有存着的，broken 两份都读不懂，version 别的版本存的，kicked 号被退出来过，ended 做完了，halted 全停了，account 是另一个游戏号的。"""
    why: str = "none"
    state: dict = field(default_factory=dict)
    account: str = ""
    at: float = 0.                      # 几时存的，time.time()
    older: bool = False                 # 新的那份坏了，这是上一回的


def new_id() -> str:
    return uuid.uuid4().hex


def _bad(state) -> str:
    """哪一格不对，都对是空的。"""
    if type(state) is not dict:
        return "不是一份单子"
    for key, plain in STATE.items():
        value = state.get(key, plain)
        number = type(value) in (int, float) and math.isfinite(value)
        good = (value is None or number) if plain is None else type(value) is type(plain) and (type(plain) is not int or value >= 0)
        if not good:
            return key
    return ""


def _read(path: Path):
    """一份存着的。读不懂是 None，没有是空的，别的版本的只有 version。占着、读不了的抛 OSError。"""
    try:
        row = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:                  # 写到一半断了电的：半截的、全是零的
        return None
    if type(row) is not dict or type(row.get("version")) is not int:
        return None
    if row["version"] != VERSION:
        return {"version": row["version"], "kicked": "?" if row.get("kicked") else ""}
    good = not _bad(row.get("state")) and all(type(row.get(key)) is str for key in ("account", "kicked")) and type(row.get("at")) in (int, float)
    return row if good else None


def _look(path: Path):
    """同上，读不了的当坏了：一份占着，另一份多半好好的。"""
    try:
        return _read(path)
    except OSError:
        return None


def _write(path: Path, text: str, tries: int = RETRIES) -> None:
    """先在旁边写好、落到盘上，再一下换过去。"""
    part = path.with_name(path.name + ".part")
    try:
        with part.open("w", encoding="utf-8", newline="\n") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        replace(part, path, tries)
    finally:
        discard(part)


def _put(folder: Path, row: dict, both: bool, tries: int = RETRIES) -> None:
    """both：两份写成一样的。不许再接着做的一定要两份都写：只写一份的话，那一份坏了，旧的那份会说还能接着做。
    换了一张单子的也两份都写：不然新的那份坏了，会读回上一张。"""
    folder.mkdir(parents=True, exist_ok=True)
    file, old, text = folder / FILE, folder / OLD, json.dumps(row, ensure_ascii=False)
    last, other = _look(file), _look(old)
    same = lambda one: bool(one) and one["version"] == VERSION and one["state"].get("id", "") == row["state"]["id"]
    if both or not (same(last) or last is None and same(other)):
        _write(old, text, tries)
    elif last:                                                  # 坏了的不留：会把好的那份旧的盖掉
        _write(old, json.dumps(last, ensure_ascii=False), tries)
    _write(file, text, tries)


def save(state: dict, account: str = "", folder: Path | None = None, now=time.time, quick: bool = False) -> bool:
    """存一份。account 是这张单子的游戏号的几位编号（Runner.who），还没认准是空的。存成了返回真，不抛错：存不成也得接着做。quick：文件被占着的不多等，过一会儿再来。
    同一张单子被退出来的记号留着，存多少次都不会没；要清只有 clear()。"""
    global _grumbled
    folder = FOLDER if folder is None else Path(folder)
    if bad := _bad(state):
        logger.error("单子没存：%s 不对", bad)
        return False
    state = {**STATE, **state}
    with _lock:
        try:
            before = [one for one in (_look(folder / FILE), _look(folder / OLD)) if one and one["version"] == VERSION and one["kicked"] and one["state"].get("id", "") == state["id"]]
            kicked = before[0]["kicked"] if before else state["halted"] if state["halted"] in OUT else ""
            _put(folder, {"version": VERSION, "account": account or "", "at": now(), "kicked": kicked, "state": state}, bool(kicked or state["ended"] or state["halted"]), QUICK if quick else RETRIES)
        except (OSError, TypeError, ValueError) as error:
            if _grumbled != repr(error):                        # 硬盘满了的一晚上要试几千回，同一句只写一次
                logger.warning("单子没存成：%s", error)
            _grumbled = repr(error)
            return False
        _grumbled = ""
    return True


def load(account: str | None = None, folder: Path | None = None) -> Saved:
    """读回来。account 是现在这个号；None 是不管是哪个号的。存的时候没认出号来的，哪个号都收。"""
    folder = FOLDER if folder is None else Path(folder)
    with _lock:
        rows = [_look(folder / FILE), _look(folder / OLD)]
    good = [row for row in rows if row and row["version"] == VERSION]
    if not good:
        odd = [row for row in rows if row]
        return Saved("kicked" if any(row["kicked"] for row in odd) else "version" if odd else "broken" if None in rows else "none")
    row = good[0]
    state, why = {**STATE, **row["state"]}, ""
    if any(one["kicked"] and one["state"].get("id", "") == state["id"] for one in good) or state["halted"] in OUT or out(folder):
        why = "kicked"
    elif state["ended"] or state["halted"]:
        why = "ended" if state["ended"] else "halted"
    elif account is not None and row["account"] and row["account"] != account:
        why = "account"
    return Saved(why, state, row["account"], row["at"], row is not rows[0])


def out(folder: Path | None = None) -> bool:
    """软件记着号被游戏退出来了，他还没亲手再点开始（kicked.py 的那份）。看不出来的当是。"""
    try:
        return (Path(FOLDER if folder is None else folder).parent / SIGNED_OUT).exists()
    except OSError:
        return True


def mark_kicked(why: str = "kicked", folder: Path | None = None, now=time.time) -> bool:
    """号被退出来了：这一张单子以后谁都不许自己接着做，软件重开、电脑重启也一样。没有存着的单子也记一份。"""
    folder = FOLDER if folder is None else Path(folder)
    with _lock:
        saved = load(folder=folder)
        state = {**STATE, **saved.state, "halted": why or "kicked"}
        try:
            _put(folder, {"version": VERSION, "account": saved.account, "at": now(), "kicked": why or "kicked", "state": state}, True)
        except OSError as error:
            logger.error("被退出来的记号没写成：%s", error)
            return False
    return True


def clear(folder: Path | None = None) -> bool:
    """做完了、他不做了。先都写成「完了」再删：删不掉的（正被占着）也不会再接着做。旧的那份先删，断在中间不会只剩它。"""
    folder = FOLDER if folder is None else Path(folder)
    with _lock:
        if not (folder / FILE).exists() and not (folder / OLD).exists():
            return True
        try:
            _put(folder, {"version": VERSION, "account": "", "at": 0., "kicked": "", "state": {**STATE, "ended": "cleared"}}, True)
        except OSError as error:
            logger.warning("单子没清成：%s", error)
        gone = True
        for name in (OLD, FILE):
            try:
                (folder / name).unlink(missing_ok=True)
            except OSError:
                gone = False
        return gone or load(folder=folder).why != ""
