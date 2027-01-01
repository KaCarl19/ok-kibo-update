"""同意过的事，记在 configs/kibo_consent.json。只有界面上点了才写得进，任务和 AI 只能读。

- 一条一件事：KINDS 里的编号，加上给谁（哪家 AI、哪个功能、哪种推送）。哪天同意、哪天收回都留着。
- 那段说明改了（会发的东西变多了），就把 KINDS 里的版本号加一，以前的同意不算数，重新问。
- 收回马上生效：given() 答的永远是这一刻。要动手、要往外发的，每一次之前都问一遍，别存起来用。
- 文件读不出来，就当什么都没同意过，坏的那份留着不删。不留备份：备份里可能是已经收回的。
- 自动跑图、AI 操控的风险勾不归这里管，以任务设置里那一项为准。这里只记哪天打的勾，给人看。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import threading

from src.kibo.records import BEIJING

PATH, VERSION = Path("configs") / "kibo_consent.json", 1
KINDS = {                      # 编号 → 说明是第几版
    "act_ai": 1,               # 让 AI 操作，按用途
    "send_ai_text": 1,         # 发资料给 AI，按哪一家
    "send_ai_image": 1,        # 发截图给 AI，按哪一家
    "upload_farm": 1,          # 群落次数和间隔，和扫图分开点头
    "upload_found": 2,         # 匿名参加大家的统计。第 2 版起写着：结果放在网页上，谁都看得到
    "send_phone": 1,           # 发到手机，按哪种推送
    "first_r2": 1,             # 会打怪、拾蛋、派驻的功能，第一次用的说明
    "new_server": 1,           # 在没人试过的外服上做这样功能，写成「服:功能」，像 ja:egg
    "force_server": 1,         # 选的服和游戏文件不是一个，还是照他选的跑，写成「选的:文件」，像 zh-CN:ja。换了哪一头都重新问
}
RISK = "我已了解键鼠模拟的封号风险"
KEEP_BROKEN = 3
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Item:
    id: str
    who: str
    text: int                  # 同意的是第几版说明
    at: str                    # 北京时间
    off: str | None = None     # 哪天收回的，没收回是 None


@dataclass
class _Book:
    items: list = field(default_factory=list)
    risk: dict = field(default_factory=dict)       # 任务类名 → 哪天打的风险勾


_lock = threading.RLock()
_book: _Book | None = None


def now() -> str:
    return f"{datetime.now(BEIJING):%Y-%m-%d %H:%M}"


def reload() -> None:
    """忘掉内存里的，下次用时重新读文件。"""
    global _book
    with _lock:
        _book = None


# ---- 读：哪个线程都行 ----
def given(kind: str, who: str = "") -> bool:
    """这件事现在能不能做：同意过、没收回、说明也还是那一版。"""
    version = KINDS[kind]
    with _lock:
        return any((item.id, item.who, item.text, item.off) == (kind, who, version, None) for item in _open().items)


def outdated(kind: str, who: str = "") -> bool:
    """同意过，可是说明后来改了。界面要说清是重新问，不是忘了。"""
    with _lock:
        return not given(kind, who) and any((item.id, item.who, item.off) == (kind, who, None) for item in _open().items)


def ever(kind: str) -> bool:
    """以前点过头没有，收回了的也算。主动去问他之前看这个：点过又收回的，不再去劝。"""
    with _lock:
        return any(item.id == kind for item in _open().items)


def standing() -> list:
    """现在还算数的，新的在前。"""
    with _lock:
        return [item for item in reversed(_open().items) if item.off is None and item.text == KINDS.get(item.id)]


def risk(task) -> bool:
    """这个任务的风险勾打了没有。每次都从任务设置读。"""
    return (getattr(task, "config", None) or {}).get(RISK) is True


def risk_since(task) -> str:
    """哪天打的勾。在别处打的说不出来，是空的。"""
    name = type(task).__name__
    with _lock:
        if risk(task):
            return _open().risk.get(name, "")
        if _open().risk.pop(name, None) and threading.current_thread() is threading.main_thread():
            _save()                                    # 在别处取消过。以后再打勾，就不是原来那天了
        return ""


# ---- 写：只有界面能叫 ----
def agree(kind: str, who: str = "") -> bool:
    """本人点了同意。存不进去就不算，返回 False。"""
    version = KINDS[kind]
    _only_the_interface()
    with _lock:
        if given(kind, who):
            return True
        items = _open().items
        items.append(Item(kind, who, version, now()))
        if _save():
            return True
        items.pop()
        return False


def withdraw(kind: str, who: str = "") -> bool:
    """收回，从这一刻起不算数。返回原来有没有可收回的。"""
    KINDS[kind]
    _only_the_interface()
    with _lock:
        items, had = _open().items, False
        for i, item in enumerate(items):
            if (item.id, item.who, item.off) == (kind, who, None):
                items[i], had = replace(item, off=now()), True
        if had and not _save():
            _discard()                                 # 硬盘上还写着同意，重开软件就又算数了。宁可全部重新问
        return had


def set_risk(task, on: bool) -> None:
    """本人打勾或者取消。写的还是任务设置里那一项，顺手记下是哪天。"""
    _only_the_interface()
    task.config[RISK] = bool(on)
    name = type(task).__name__
    with _lock:
        days = _open().risk
        if risk(task):
            days.setdefault(name, now())
        else:
            days.pop(name, None)
        _save()


def _only_the_interface() -> None:
    """任务、AI 通道、MCP 都在别的线程里跑，它们不能替人同意，也不能替人收回。"""
    if threading.current_thread() is not threading.main_thread():
        raise PermissionError("只有本人在界面上点了才能改「我同意过的事」")


# ---- 文件 ----
def _open() -> _Book:
    global _book
    if _book is None:
        _book = _load()
    return _book


def _load() -> _Book:
    try:
        raw = PATH.read_bytes()
    except FileNotFoundError:
        return _Book()
    except OSError as error:
        logger.warning("同意过的事读不出来，这次当没同意过：%s", error)
        return _Book()
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        if type(data["version"]) is not int or data["version"] > VERSION:
            raise ValueError("版本不对，或者是更新的软件写的")
        return _Book([_item(row) for row in data["items"]], _days(data.get("risk", {})))
    except (ValueError, KeyError, TypeError) as error:
        logger.warning("同意过的事读不出来，坏的那份留着，这次当没同意过：%s", error)
        _set_aside()
        return _Book()


def _item(row) -> Item:
    item = Item(**row)
    if not (all(isinstance(text, str) for text in (item.id, item.who, item.at)) and type(item.text) is int
            and (item.off is None or isinstance(item.off, str))):
        raise ValueError("有一条不对")
    return item


def _days(data) -> dict:
    if not (isinstance(data, dict) and all(isinstance(value, str) for value in data.values())):
        raise ValueError("打勾的日子不对")
    return data


def _save() -> bool:
    temp = PATH.with_suffix(".tmp")
    data = {"version": VERSION, "items": [asdict(item) for item in _book.items], "risk": _book.risk}
    try:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        temp.write_bytes(json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))
        os.replace(temp, PATH)                         # 写到一半断电，原来那份还在
        return True
    except OSError as error:
        logger.warning("同意过的事没存上：%s", error)
        return False


def _discard() -> None:
    try:
        PATH.unlink(missing_ok=True)
    except OSError as error:
        logger.error("收回的事没能写进硬盘，重开软件以后可能又算数：%s", error)


def _set_aside() -> None:
    try:
        os.replace(PATH, PATH.with_name(f"{PATH.stem}.broken-{datetime.now(BEIJING):%Y%m%d-%H%M%S}.json"))
        for old in sorted(PATH.parent.glob(f"{PATH.stem}.broken-*.json"))[:-KEEP_BROKEN]:
            old.unlink()
    except OSError as error:
        logger.warning("坏的那份没能留下来：%s", error)
