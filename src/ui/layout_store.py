"""界面摆法的存档：每页怎么摆、小窗在哪、左栏先后；和「窗口不能跑到屏幕外」的计算。不碰任何页面，纯数据。

格式和每一种坏法怎么办，见 docs/spec/ui-layout.md。旧界面也用这一份，只看里面的小窗。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re

from PySide6.QtCore import QPoint, QRect, QSize
from ok import Logger

logger = Logger.get_logger(__name__)

PATH, VERSION = "configs/kibo_layout.json", 2
OLD_PATH = "configs/window_layout.json"      # 第 1 版，只记小窗。读一次就不再动它：换回以前的软件还能用
DEFAULT = "默认"                             # 进阶里现成的那套布局叫什么
KEEP_BROKEN = 3     # 读不出来的文件留几份
TITLE = 44          # KitWindow 标题栏高度
GRAB = 160          # 标题栏至少露出这么宽，才抓得住、点得到「放回去」
MIN_SIZE = QSize(360, 280)
MIN_OPACITY = 0.35  # 再低就看不见了，用户会以为小窗丢了
GAP, OFFSET = 12, 32   # 第一次拿出去：离主窗口多远；几个小窗互相错开多少
SHARE = 0.8         # 第一次拿出去最多占屏幕这么大


# 旧页面（类名，或者主窗口上的属性名）→ 小窗记录里叫什么。一页就是一块的按那一块记；换成新样子的，按现在那一页或那一块记。
# 和登记表里的 old、RETIRED 对得上，tests/test_layout_store.py 盯着
KEYS = {"HomeTab": "page:home", "MapTab": "panel:map", "DailyPatrolTab": "panel:find", "HabitatCycleTab": "panel:hunt", "EggsTab": "panel:eggs",
        "RoutePlanTab": "panel:routes", "GatherTab": "panel:gather", "child_session_tab": "panel:screen", "ChildAppsTab": "panel:childapps", "AgentPanel": "page:ai",
        "tasks_page": "panel:tasks", "log_page": "panel:log", "diagnosis_page": "panel:diagnosis", "setting_tab": "page:setting",
        "notification_tab": "panel:notify", "about_tab": "panel:about"}

MOVED = {"guard": "hunt"}           # 被新的顶替了的：以前的编号 → 现在的。存过的摆法照新的认，位置不丢


def now(form: str) -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime(form)      # 北京时间


def _dict(data) -> dict:
    return data if isinstance(data, dict) else {}


def _words(data) -> list:
    """一串编号。"""
    return list(dict.fromkeys(_moved(one) for one in data if isinstance(one, str))) if isinstance(data, list) else []


def _moved(key):
    """编号，或者 panel:编号 这样的键。"""
    kind, mark, name = str(key).rpartition(":")
    return f"{kind}{mark}{MOVED.get(name, name)}"


class JsonFile:
    """一个小的 JSON 文件。读坏了换上一份，再不行当作没有；先写临时文件再替换，写到一半断电也不会留半个文件。"""

    def __init__(self, path, version: int, steps: dict | None = None):
        """steps：旧格式怎么往上改，{从第几版: 函数(旧的) → 新的}，一级一级改。"""
        self.path, self.version, self.steps = Path(path), version, steps or {}
        self.problem = ""                # 读不出来的原因，界面要跟用户说一声
        self.older = False               # 坏了，这次用的是更早的一份
        self.shut = False                # 文件在，这会儿打不开。里面多半是好的，这次就不写它，免得用默认盖掉
        self._good = b""                 # 这次读成功的原文，第一次写之前留成 .bak
        own = self.path.with_suffix(f".v{version}.json")
        if own.is_file():                # 以前发现文件是更新的软件写的，自己的存在旁边
            self.path = own

    def _read(self, path: Path) -> dict:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8-sig"))      # 记事本可能在开头存了 BOM
        if not isinstance(data, dict) or type(data.get("version")) is not int:
            raise ValueError("不是自己存的格式")
        self._good = raw
        return data

    def load(self) -> dict:
        """读不出来返回空字典，用的人自己换成默认。"""
        try:
            data = self._read(self.path)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            self.problem = f"{type(error).__name__} {error}"
            logger.warning(f"{self.path.name} 读不出来，换成上一份或默认：{self.problem}")
            if isinstance(error, OSError):
                self.shut = True
                return {}
            self.set_aside()
            try:
                data, self.older = self._read(self._backup()), True
            except (OSError, ValueError):
                return {}
        if data["version"] > self.version:       # 更新的软件写的：不动它，自己的另存一份
            self.path, self._good, self.older = self.path.with_suffix(f".v{self.version}.json"), b"", False
            return {}
        return self._upgrade(data) if data["version"] < self.version else data

    def _upgrade(self, data: dict) -> dict:
        """旧格式：原样留一份，再改成现在的。改不了就当没有，那个文件不动，等下次存盘时才换掉。"""
        try:
            self.path.with_suffix(f".v{data['version']}.bak").write_bytes(self._good)
            for version in range(data["version"], self.version):
                data = {**self.steps[version](data), "version": version + 1}
            return data
        except Exception as error:
            self.problem, self.older = f"第 {data['version']} 版改不成现在的：{type(error).__name__} {error}", False
            logger.warning(f"{self.path.name} 换成默认：{self.problem}")
            return {}

    def save(self, data: dict) -> bool:
        if self.shut:
            return False
        temp = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self._good:
                self._backup().write_bytes(self._good)
                self._good = b""
            temp.write_text(json.dumps({**data, "version": self.version}, ensure_ascii=False, indent=1), "utf-8")
            os.replace(temp, self.path)
            return True
        except OSError as error:
            logger.warning(f"{self.path.name} 没存上，下次再试：{type(error).__name__} {error}")
            return False

    def _backup(self) -> Path:
        return self.path.with_name(self.path.name + ".bak")

    def set_aside(self) -> None:
        """坏的那份改个名留着，用户说不清怎么回事的时候还能拿来看。"""
        try:
            os.replace(self.path, self.path.with_name(f"{self.path.stem}.broken-{now('%Y%m%d-%H%M%S')}.json"))
            for old in sorted(self.path.parent.glob(f"{self.path.stem}.broken-*.json"))[:-KEEP_BROKEN]:
                old.unlink()
        except OSError as error:
            logger.warning(f"坏的 {self.path.name} 没能留下来：{error}")


# ---- 窗口不能跑到屏幕外 ----------------------------------------------------------
# screens 都是各块屏幕能用的区域，不含任务栏。

def reachable(rect: QRect, screens) -> bool:
    """标题栏有足够长的一段在某块屏幕里，用户就能把它拖回来。"""
    bar = QRect(rect.left(), rect.top(), rect.width(), TITLE)
    need = min(GRAB, rect.width())
    shown = [bar.intersected(area) for area in screens]
    return any(part.height() >= TITLE and part.width() >= need for part in shown)


def _overlap(rect: QRect, area: QRect) -> int:
    shown = rect.intersected(area)
    return max(0, shown.width()) * max(0, shown.height())


def _distance(rect: QRect, area: QRect) -> int:
    centre = rect.center()
    x = max(area.left() - centre.x(), 0, centre.x() - area.right())
    y = max(area.top() - centre.y(), 0, centre.y() - area.bottom())
    return x * x + y * y


def nearest(rect: QRect, screens) -> QRect:
    """它主要在哪块屏幕上；一点都不在的，挑最近的。"""
    return max(screens, key=lambda area: (_overlap(rect, area), -_distance(rect, area)))


def visible(rect: QRect, screens) -> bool:
    """整个窗口都看得见。横跨两块屏幕也算。"""
    return sum(_overlap(rect, area) for area in screens) >= rect.width() * rect.height()


def fit(rect: QRect, screens, *, whole: bool = False, minimum: QSize = MIN_SIZE) -> QRect:
    """把窗口留在屏幕里。算两次和算一次结果相同，不会每次打开挪一点。

    whole=False：屏幕没变，用户自己摆的位置照旧，只要标题栏还抓得住。
    whole=True：屏幕变了，整个窗口都得看得见，不然右上角的「放回去」可能在屏幕外。
    """
    screens = [area for area in screens if not area.isEmpty()]
    if not screens or (visible if whole else reachable)(rect, screens):
        return QRect(rect)
    best = nearest(rect, screens)
    width = min(max(rect.width(), minimum.width()), best.width())
    height = min(max(rect.height(), minimum.height()), best.height())
    x = min(max(rect.x(), best.left()), best.left() + best.width() - width)
    y = min(max(rect.y(), best.top()), best.top() + best.height() - height)
    return QRect(QPoint(x, y), QSize(width, height))


def beside(main: QRect, size: QSize, screens, count: int = 0) -> QRect:
    """第一次点「拿出去」放哪：主窗口右边，放不下放左边，再放不下叠在主窗口右下角。外面已经有 count 个时错开一点。"""
    screens = [area for area in screens if not area.isEmpty()]
    if not screens:
        return QRect(main.topLeft(), size)
    home = max(screens, key=lambda area: _overlap(main, area))
    size = size.boundedTo(QSize(int(home.width() * SHARE), int(home.height() * SHARE)))
    step = OFFSET * count
    right = QRect(QPoint(main.right() + 1 + GAP + step, main.top() + step), size)
    left = QRect(QPoint(main.left() - GAP - step - size.width(), main.top() + step), size)
    for rect in (right, left):
        if any(area.contains(rect) for area in screens):      # 整个在一块屏幕里才算放得下，不横跨两块
            return rect
    corner = QRect(QPoint(main.right() + 1 - step - size.width(), main.bottom() + 1 - step - size.height()), size)
    return fit(corner, [home], whole=True)


# ---- 记什么 --------------------------------------------------------------------

@dataclass
class Spot:
    """一个小窗的记录。放回主窗口后位置仍然留着，下次拿出去还在老地方。两种模式共用。"""
    open: bool = False
    rect: list = field(default_factory=list)
    maximized: bool = False
    pinned: bool = True              # 第一次就放在最前面：只有一块屏幕的人，不然一点游戏就看不见它了
    opacity: float = 1.0
    page: str = ""                   # 从哪一页拿出去的，放回去也回那里
    screens: list = field(default_factory=list, compare=False)       # 记下这个位置时接着哪几块屏幕

    def geometry(self) -> QRect | None:
        return QRect(*self.rect) if len(self.rect) == 4 else None

    def data(self) -> dict:
        return {"open": self.open, "from": self.page, "rect": self.rect, "maximized": self.maximized, "pinned": self.pinned, "opacity": self.opacity}


def _spot(data, screens: list) -> Spot | None:
    """逐项检查，坏一项只丢那一项。screens 是整个文件存盘时的屏幕；放回去很久的小窗可能是更早时候的，另外记着自己的。"""
    if not isinstance(data, dict):
        return None
    rect, opacity, page, own = data.get("rect"), data.get("opacity"), data.get("from"), data.get("screens")
    good = (isinstance(rect, list) and len(rect) == 4 and all(type(v) is int and abs(v) < 100_000 for v in rect)
            and rect[2] > 0 and rect[3] > 0)
    clear = type(opacity) in (int, float) and MIN_OPACITY <= opacity <= 1
    return Spot(open=data.get("open") is True, rect=list(rect) if good else [], maximized=data.get("maximized") is True,
                pinned=data.get("pinned") is not False, opacity=float(opacity) if clear else 1.0, page=_moved(page) if isinstance(page, str) else "",
                screens=own if isinstance(own, list) else screens)


@dataclass
class Board:
    """一套摆法。"""
    pages: dict = field(default_factory=dict)      # 动过的页 → [[栏宽比例, [面板编号, ...]], ...]。没动过的不写，跟着软件更新走
    order: list = field(default_factory=list)      # 左栏先后
    names: dict = field(default_factory=dict)      # 自己建的页、改过名的页叫什么
    away: list = field(default_factory=list)       # 从左栏藏起来的页
    open: list = field(default_factory=list)       # 换到这一套时要摆出来的小窗
    hid: dict = field(default_factory=dict)        # 页 → 他亲手从那一页收起来的


OWN = re.compile(r"my-\d+")               # 用户自己建的页的编号


def _columns(data) -> list:
    """一页的摆法。哪一栏坏了丢哪一栏，比例不对当成 4，重复的留第一个。不认识的编号留着：可能是新版本写的，或者那个功能暂时没数据。"""
    seen, columns = set(), []
    for column in data if isinstance(data, list) else ():
        if isinstance(column, list) and len(column) == 2 and (keys := [key for key in _words(column[1]) if not (key in seen or seen.add(key))]):
            share = column[0]
            columns.append([share if type(share) in (int, float) and .5 <= share <= 20 else 4, keys])
    return columns


def _board(data) -> Board:
    data = _dict(data)
    pages = {_moved(page): columns for page, one in _dict(data.get("pages")).items() if (columns := _columns(one))}
    names = {_moved(page): name for page, name in _dict(data.get("names")).items() if isinstance(name, str) and name.strip()}
    hid = {_moved(page): keys for page, one in _dict(data.get("hid")).items() if (keys := _words(one))}
    return Board(pages, _words(data.get("order")), names, _words(data.get("away")), _words(data.get("open")), hid)


def from_1(data: dict) -> dict:
    """第 1 版只记小窗。键是旧页面的名字，新做的几块写成「哪一页/哪一块」；两页上各有一份的留开着的那份。对不上的丢掉。"""
    windows = {}
    for old, one in _dict(data.get("pages")).items():
        page, _, panel = old.rpartition("/")
        key = f"panel:{panel}" if page else KEYS.get(old)
        if key is not None and isinstance(one, dict) and (key not in windows or one.get("open") is True):
            windows[key] = {**one, "from": page}
    return {"screens": data.get("screens"), "windows": windows}


class LayoutStore:
    """configs/kibo_layout.json。spots 是每个小窗，键是 panel:编号 或 page:编号；boards 是简易、进阶现在各用着哪套摆法。
    没用到的（别的布局、以后的版本多出来的项）原样存回去。"""

    def __init__(self, path=PATH, old=OLD_PATH):
        self.file, self.app = JsonFile(path, VERSION, {1: from_1}), ""
        first = not self.file.path.is_file()
        data = self.file.load()
        if first and Path(old).is_file():
            before = JsonFile(old, 1)
            data = from_1(before.load())
            self.file.problem, self.file.older = before.problem, before.older
            self.file.shut = before.shut               # 旧的正被占着：这次不写。写了就有了自己的，以后再也不看旧的
        screens = data.get("screens")
        self.screens = screens if isinstance(screens, list) else []      # 存盘时接着哪几块屏幕，用来判断这次变没变
        rows = {_moved(key): _spot(value, self.screens) for key, value in _dict(data.get("windows")).items()}
        self.spots = {key: spot for key, spot in rows.items() if spot is not None}
        self._data, self._simple, self._advanced = data, _dict(data.get("simple")), _dict(data.get("advanced"))
        self._sets = _dict(self._advanced.get("sets"))
        current = self._advanced.get("current")
        self.current = current if isinstance(current, str) and isinstance(self._sets.get(current), dict) else DEFAULT
        self.boards = {"simple": _board(self._simple), "advanced": _board(self._sets.get(self.current))}

    def spot(self, key: str) -> Spot:
        return self.spots.setdefault(key, Spot())

    def save(self) -> bool:
        simple, board = self.boards["simple"], self.boards["advanced"]
        used = {"order": board.order, "names": board.names, "away": board.away, "pages": board.pages, "open": board.open, "hid": board.hid}
        return self.file.save({
            **self._data, "app": self.app, "saved_at": now("%Y-%m-%d %H:%M:%S"), "screens": self.screens,
            "simple": {"nav_small": False, **self._simple, "pages": simple.pages, "hid": simple.hid},
            "advanced": {"nav_small": False, **self._advanced, "current": self.current,
                         "sets": {**self._sets, self.current: {**_dict(self._sets.get(self.current)), **used}}},
            "windows": {key: spot.data() | ({"screens": spot.screens} if spot.screens != self.screens else {}) for key, spot in self.spots.items()}})
