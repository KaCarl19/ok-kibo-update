"""每趟一行：什么时候跑的、跑到哪、发现几只、怎么结束的，存在 user_data/runs/index.jsonl。「上一趟」「每趟结果」「大约还要多久」都从这里来。

界面在一趟结束时 append() 一行；软件打开时在后台线程里 fill() 一次，把没记上的旧趟从日志补出来。只读日志，不读画面，不碰游戏。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timedelta
from functools import lru_cache
import json
import logging
import math
from pathlib import Path
import re
from statistics import median
from threading import Lock
import time

from src.kibo import account, catch_skips, scan_range
from src.kibo.game_launcher import ASKS
from src.kibo.place_text import MAPS
from src.kibo.plain_words import classify
from src.kibo.records import BEIJING, game_day
from src.kibo.run_summary import BACK, CLOSED as REFILL_OFF, UNCLEAR, UNSURE

ROOT = Path("user_data") / "runs"
BOTH = "两图都跑"
# 没跑过时先估飞一遍几分钟，补漏另算。2026-12-24、25 飞齐的八趟：新芽山谷骑蝴蝶 16.9、17.3，骑别的 21.3；弗利斯城邦骑蝴蝶 23.8、25.8，骑别的 31.2、31.4。
# 骑什么都用这一个数，取在中间偏多：宁可多说两三分钟
BUNDLED = {"xysg": 20, "fls": 30}
TAIL, TAIL_MIN = 5, 1.                 # 先估的补漏分钟数，那几趟是 2 到 3 分钟；飞完以后还忙了这么久，才算补过漏
PUT_BACK = 12                          # 打开软件时，最近这么多趟没记下用了几分钟的，再从日志补一次
HABIT_UNTIL = .25                      # 这趟跑了不到这么多，快慢还说明不了什么
LIVE_S = 180.                          # 日志这么久没动静，才当作那一趟断了
TIME = "%Y-%m-%d %H:%M:%S"
FOLDER = re.compile(r"\d{8}_\d{6}")
CODES = {name: code for code, name in MAPS.items()}
ASIDE = ("eggs", "goto", "hunt", "chest", "look")       # Run.route 里不是跑图的那几种：去捡蛋、去一个地方、反复打奇波、去捡宝箱、只回头看没看清的那几只。它们没动过那张图飞到第几段了
logger = logging.getLogger(__name__)


def day_of(now: datetime) -> str:
    """游戏日：北京时间凌晨 4 点换。"""
    return game_day(now.astimezone(BEIJING).strftime(TIME))


@dataclass(frozen=True)
class Run:
    id: str                            # 画面和日志在 user_data/runs/<id>/
    day: str = ""                      # 游戏日
    start: str = ""                    # 北京时间，end 也是
    end: str = ""
    choice: str = ""                   # 选的是哪张图：新芽山谷、弗利斯城邦、两图都跑。不是整图的、补不出来的空着
    regions: tuple = ()                # 跑过哪几张图，按先后
    first: int = 1                     # 从第几段开始，文件里叫 from
    seg: int | None = None             # 最后在那张图的第几段
    total: int | None = None
    ended: str = ""                    # done 跑完、stopped 人停的、help 要帮忙、error 断了
    why: str = ""                      # 帮忙的编号；stopped 时 found 是发现了就停、taken 是别的程序接手
    found: int | None = None
    missed: int | None = None          # 漏了几个点
    blocked: int | None = None
    reopened: int | None = None
    height: tuple = ()                 # 离地几米：(四分之一的时候比它低, 一半的时候比它低)
    frames: bool = False               # 画面还在不在
    minutes: dict = field(default_factory=dict)      # 从头到尾飞完的图各飞了几分钟，不算最后的补漏
    tail: float | None = None          # 飞完最后一段以后又用了几分钟，主要是回头补漏
    whole: bool = True                 # 飞的是随包的整图路线。画的线、录的路线是假：它的第几段和整图的对不上，不能接着跑
    route: str = ""                    # ASIDE 里的一种；auto 是「让软件规划」，飞的也是那张图，只是只飞没看过的；别的跑图的空着
    kills: int | None = None           # 反复打奇波的那种打掉了几只
    daily: tuple = ()                  # 从「每天刷新」开始的：(做哪张图, 勾着的几样…)，照它接着做剩下的。别处开始的空着
    who: str = ""                      # 哪个游戏号跑的，见 account.py。软件还不认得号的时候跑的空着
    scan: int | None = None            # 照几米的扫描范围飞的，100 米的空着。范围不一样，飞一遍的时间差好几倍，不能拿来互相估

    @property
    def ended_day(self) -> str:
        """停下来的时候是哪个游戏日。3 点 50 开始、4 点 10 被月卡画面挡住的那趟，当天还能接着跑。"""
        return game_day(self.end) if self.end else self.day

    def row(self) -> dict:
        return {"from" if key == "first" else key: value for key, value in asdict(self).items() if key != "scan" or value is not None}

    @classmethod
    def of(cls, row) -> "Run":
        """一行文字变回一趟。不认识的字段不管，类型不对就是坏行。"""
        if not isinstance(row, dict):
            raise ValueError("不是一趟")
        names = {"from" if f.name == "first" else f.name: f.name for f in fields(cls)}
        data = {names[key]: value for key, value in row.items() if key in names}
        whole = lambda value: type(value) is int
        kinds = {**dict.fromkeys(("id", "day", "start", "end", "choice", "ended", "why", "route", "who"), lambda v: isinstance(v, str)),
                 **dict.fromkeys(("seg", "total", "found", "missed", "blocked", "reopened", "kills", "scan"), lambda v: v is None or whole(v)),
                 "tail": lambda v: v is None or isinstance(v, (int, float)),
                 "first": whole, "frames": lambda v: isinstance(v, bool), "whole": lambda v: isinstance(v, bool),
                 **dict.fromkeys(("regions", "daily"), lambda v: isinstance(v, list) and all(isinstance(r, str) for r in v)),
                 "height": lambda v: isinstance(v, list) and all(isinstance(h, (int, float)) for h in v),
                 "minutes": lambda v: isinstance(v, dict) and all(isinstance(m, (int, float)) for m in v.values())}
        if not data.get("id") or not all(kinds[key](value) for key, value in data.items()):
            raise ValueError("字段不对")
        for key in ("start", "end"):
            if data.get(key):
                datetime.strptime(data[key], TIME)
        return cls(**{key: tuple(value) if isinstance(value, list) else value for key, value in data.items()})


# 换新线（2026-12-26）以前，随包那套自动排的路线每段几个点。停在那一套半路的，段号和现在的对不上
BEFORE = {"xysg": (15, 10, 13, 11, 24, 5, 6, 12, 5), "fls": (10, 42, 9, 5, 11, 13, 19, 6, 15, 13, 3)}


def scan_now() -> int | None:
    """Run.scan 该写几：现在的扫描范围，100 米的空着。"""
    metres = round(scan_range.metres())
    return None if metres == scan_range.LOW_M else metres




def _planned(region, text):
    """日志里最后飞的那一段，是哪一套照扫描范围现排的（sweep_plan 写在文件名里的记号）；飞随包的是空的。"""
    found = re.findall(rf"段：full-{region}-(?:(r\d+[0-9a-f]{{6}})-)?\d+\.json", text)
    return found[-1] if found else ""


def same_set(region, files, root=ROOT) -> bool:
    """要飞的 files，和这张图上一回飞的是不是同一套。不是的话，存着的段号对不上，接着跑会漏掉前面几段。以前没飞过、看不出来的当是。"""
    try:
        folders = sorted((p for p in Path(root).iterdir() if FOLDER.fullmatch(p.name)), reverse=True)[:30]
    except OSError:
        return True
    for folder in folders:
        try:
            text = (folder / "log.jsonl").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if f"段：full-{region}-" in text:
            return _planned(region, text) == _planned(region, f"段：{Path(files[0]).name}")
    return True


@lru_cache(maxsize=32)
def _mark(region, log):
    """那一趟飞的是哪一套现排的，见 _planned。日志不在了当是随包的。"""
    try:
        return _planned(region, Path(log).read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        return ""


@lru_cache(maxsize=32)
def _old_set(region, log, plan="", same=True):
    """这一趟飞的是不是换新线以前随包的那套，或者不是现在这一套现排的（plan 是现在那一套的记号，飞随包的是空的）。
    same：那一趟和现在是同一个扫描范围。范围一样、飞的却不是现排的，是他自己放的、录制的那套：不当成换过，真换了由任务拿到文件再认（same_set）。
    认日志里写的段数、文件名、几个点；日志不在了、飞自己的、飞录制的当不是。"""
    was = BEFORE.get(region, ())
    try:
        text = Path(log).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    if (mark := _planned(region, text)) != plan and (mark or not same):
        return True
    return any(int(total) == len(was) and (int(k), int(points)) in enumerate(was, 1)
               for total, k, points in re.findall(rf"第 \d+/(\d+) 段：full-{region}-(\d+)\.json，(\d+) 个点", text))


@dataclass(frozen=True)
class Flown:
    done: bool = False                 # 今天这张图从头到尾飞齐了没有，几趟拼起来算
    seg: int = 1                       # 没齐的，下一次从第几段起


class RunIndex:
    def __init__(self, root: Path | str = ROOT):
        self.root = Path(root)
        self.path = self.root / "index.jsonl"
        self._lock = Lock()            # 界面线程读和记，后台线程补旧趟
        self._plans = {}               # 图 → (那时的范围、排过几回, 排好存着的那一套)
        self.version = 0               # 记一次加一，界面靠它知道要不要重新算
        self._runs, self._newest, bad = {}, (), 0
        self._account = account.at(self.root.parent)
        try:
            lines = self.path.read_bytes().splitlines()
        except OSError:
            lines = []
        for line in filter(None, lines):
            try:
                run = Run.of(json.loads(line))
            except ValueError:
                bad += 1
            else:
                self._runs[run.id] = run
        if bad:
            logger.warning("每趟的索引有 %d 行读不出来，跳过了", bad)
        self._sort()
        self.ran_before = bool(self._runs or self._folders(""))      # 以前跑过图没有。旧趟还没补完也答得上来

    def _sort(self) -> None:
        """界面每半秒问一次「上一趟」，排好放着。"""
        self._newest = tuple(sorted(self._runs.values(), key=lambda run: (run.start, run.id), reverse=True))
        self._at = self._account.version
        self._mine = tuple(run for run in self._newest if self._account.owns(run.who, run.start))

    def recent(self, count: int) -> tuple:
        """最近几趟，新的在前。只说现在这个游戏号的。"""
        if self._at != self._account.version:                  # 换了号
            with self._lock:
                self._sort()
                self.version += 1
        return self._mine[:count]

    def last(self) -> Run | None:
        return self._from_top(next(iter(self.recent(1)), None))

    def last_map(self) -> Run | None:
        """最近一趟跑图的。中间去捡过蛋、去过一个地方、反复打过奇波的跳过，它们没动过那张图飞到哪了。"""
        return self._from_top(next((run for run in self.recent(50) if run.route not in ASIDE), None))

    def _from_top(self, run):
        """首页「接着上次跑」照这个段号：停在换新线以前那套半路的，从头。"""
        return replace(run, seg=1) if run is not None and self._other_order(run) else run

    def _kept(self, region):
        """现在这个范围排好存着的那一套；飞随包的、还没排的是 None。界面每半秒问几次，范围没改、没重排就不再读盘。"""
        from src.kibo import sweep_plan
        if not sweep_plan.wanted():
            return None
        key = scan_range.metres(), sweep_plan.made()
        if self._plans.get(region, (None,))[0] != key:
            self._plans[region] = key, sweep_plan.current(region)
        return self._plans[region][1]

    def _plan_now(self, region):
        kept = self._kept(region)
        return kept.tag if kept else ""

    def _other_order(self, run):
        """停在半路的这一趟，飞的是换新线以前的那套：段数、每段看哪里都不一样，照老的段号接着跑会漏一大片，所以从头跑。"""
        return bool(run.whole and run.regions) and run.ended != "done" and (run.seg or 0) > 1 and _old_set(run.regions[-1], self.root / run.id / "log.jsonl", self._plan_now(run.regions[-1]), run.scan == scan_now())

    def flown(self, region, day) -> Flown:
        """这个游戏日里，这张图飞到哪了。停在第 5 段、再从第 5 段接着跑完，也算飞齐；4 点以前开始的不算，那几段已经换了一批。"""
        rows = []
        for run in self.recent(len(self._newest)):
            if run.day != day or not run.whole or run.route or region not in run.regions or (run.scan or scan_range.LOW_M) > scan_range.metres():
                continue                                       # 照更大的范围飞的，照现在的算没看全
            rows.append(run)
        # 同一个范围里分几次飞齐的就是飞齐了，后来路线重排过也算：排几段变了，看过的地方没变。没齐的，才照现在这一套说从第几段接着
        for scan in {run.scan for run in rows}:
            if self._reached(region, [run for run in rows if run.scan == scan], lambda run: False) == math.inf:
                return Flown(True)
        mark = lambda run: _mark(region, self.root / run.id / "log.jsonl") if run.scan else ""          # 一百米的飞的都是随包那套，不用看日志
        newest = mark(rows[0]) if rows else ""                                    # 新的在前。和它不是一套的，停下的段号接不到一起
        seg = self._reached(region, rows, lambda run: mark(run) != newest or self._other_order(run))
        return Flown(True) if seg == math.inf else Flown(False, seg)

    @staticmethod
    def _reached(region, rows, other):
        """这几趟接起来，飞到第几段了；飞到头是无穷大。other(哪一趟)：它停下的段号和现在的对不上。"""
        legs, sizes = [], []
        for run in rows:
            last = region == run.regions[-1]
            reached = math.inf if run.ended == "done" or not last else 1 if other(run) else run.seg or 0      # 飞完了它前面的那几段
            legs.append((run.first if region == run.regions[0] else 1, reached, run.total if last else None))
            sizes += [run.total] if last and run.total else []
        seg = 1
        for first, reached, total in sorted(legs, key=lambda leg: leg[0]):
            alone = first == 1 and reached == math.inf                                   # 一口气飞完的不用拼
            if alone or first <= seg and total in (None, *sizes[:1]):                    # 换过版本，分的段不一样，就接不到一起
                seg = max(seg, reached)
        return seg

    def append(self, *runs: Run) -> None:
        """记下来。同一趟再记一次就换成新的。写不进磁盘也先留在内存里，这次开着的时候照样看得到。"""
        runs = [run if run.who else replace(run, who=account.of_run(self.root / run.id)) for run in runs]
        with self._lock:
            self._runs.update((run.id, run) for run in runs)
            self._sort()
            self.version += 1
            self.ran_before = True
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                with self.path.open("ab+") as file:
                    if file.tell():
                        file.seek(-1, 2)
                        if file.read(1) != b"\n":              # 上次断电留下半行，另起一行，不接在它后面
                            file.write(b"\n")
                    file.write("".join(json.dumps(run.row(), ensure_ascii=False) + "\n" for run in runs).encode("utf-8"))
            except OSError:
                logger.warning("每趟的索引没写进去", exc_info=True)

    def fill(self, rest: float = 0.) -> int:
        """把索引里没有的旧趟从日志补出来，返回补了几趟。只看比最新一条还新的文件夹；最近几趟飞齐了、没记下用了几分钟的，也照日志补上。
        两百趟约一两秒，放在后台线程里叫，rest 是每看完一趟歇几秒，免得软件刚打开时界面发卡。"""
        with self._lock:
            newest = max(self._runs, default="")
            short = [run for run in self._newest if run.whole and not run.route and run.first == 1 and set(run.regions) - set(run.minutes)
                     and (run.ended == "done" or len(run.regions) > 1)][:PUT_BACK]
        found = []
        for run in short:
            time.sleep(rest)
            if (seen := read_run(self.root / run.id)) is not None and set(seen.minutes) - set(run.minutes):
                found.append(replace(run, minutes=seen.minutes | run.minutes))
        for folder in self._folders(newest):
            time.sleep(rest)
            run = read_run(folder)
            if run is None:
                continue
            if run.ended == "error" and time.time() - (folder / "log.jsonl").stat().st_mtime < LIVE_S:
                continue                                       # 可能还在飞
            found.append(run)
        if found:
            self.append(*found)
        return len(found)

    def _folders(self, after: str) -> list:
        try:
            return sorted(p for p in self.root.iterdir() if FOLDER.fullmatch(p.name) and p.name > after and (p / "log.jsonl").is_file())
        except OSError:
            return []

    def folder_since(self, start: datetime) -> str:
        """这个时刻以后开始的那一趟，记录存在哪个文件夹。还没建就是空的。"""
        found = self._folders((start - timedelta(seconds=1)).astimezone(BEIJING).strftime("%Y%m%d_%H%M%S"))
        return found[-1].name if found else ""

    # ---- 还要多久 ----
    def _flown(self, region, fill) -> tuple:
        """飞一遍这张图要几分钟，是不是量出来的：同一种飞法、同一个扫描范围，最近三趟的中间那个。没有就照排路线时估的。
        只看飞整张图的：「让软件规划」那几分钟是飞剩下的几处用的，算进来就成了整张图只要十分钟。"""
        scan = scan_now()
        spent = [run.minutes[region] for run in self._newest
                 if run.whole and region in run.minutes and run.scan == scan and ((run.tail or 0) >= TAIL_MIN) == bool(fill)][:3]
        if spent:
            return median(spent), True
        kept = self._kept(region) if scan else None
        return (max(1, math.ceil(kept.minutes)) if kept else BUNDLED.get(region)), False

    def _tail(self, fill) -> tuple:
        """飞完以后补漏要几分钟。fill 是设置里最长给几分钟，0 是不补。"""
        spent = [run.tail for run in self._newest if run.whole and run.minutes and (run.tail or 0) >= TAIL_MIN][:3]
        return (min(median(spent) if spent else TAIL, fill), bool(spent) or not fill)

    def typical(self, regions, *, fill: float = 0) -> tuple:
        """从头跑完这几张图大约几分钟，是不是量出来的。说不出来是 (None, False)。"""
        flown = [self._flown(region, fill) for region in regions]
        if not flown or any(minutes is None for minutes, _ in flown):
            return None, False
        tail, sure = self._tail(fill)
        return round(sum(minutes for minutes, _ in flown) + tail), sure and all(sure for _, sure in flown)

    def left(self, region, done: float, used: float, *, begun: float = 0., later=(), fill: float = 0, filling: float | None = None) -> tuple:
        """还要几分钟，是不是量出来的。done 这张图飞了多少（0 到 1），used 这趟在这张图上用了几分钟，
        begun 从多少开始飞的（接着上次跑时不是 0），later 后面还要跑的图，filling 已经补漏了几分钟（还没开始补是 None）。"""
        tail, sure = self._tail(fill)
        if filling is not None:
            return (max(0., tail - filling), sure) if fill else (None, False)       # 补漏关着，是去看没看清的特殊奇波：说不准要多久
        flown = [self._flown(name, fill) for name in (region, *later)]
        if any(minutes is None for minutes, _ in flown):
            return None, False
        minutes = flown[0][0] * (1 - done)
        if done - begun >= HABIT_UNTIL:
            minutes = (minutes + used * (1 - done) / (done - begun)) / 2
        return minutes + sum(more for more, _ in flown[1:]) + tail, sure and all(sure for _, sure in flown)


# ---- 怎么结束的 ----
FINISHED, PARTLY, REOPENED = "整图全部跑完", "整图已跑到末段", "游戏已重开"
EGG_SUMMARY = EGGS_DONE, _ = "捡蛋结束：", "没捡完（"            # 去捡蛋的那种趟，总结是另一种写法，见 run_summary.headline
CHESTS_DONE = "捡宝箱结束："                                    # 没捡完的那句和捡蛋的开头一样，靠后面的「开了几个」分
SUMMARY = ("跑完了", "没跑完", *EGG_SUMMARY, CHESTS_DONE)
COSTS = "要花东西才能开"
SHUT = f"有宝箱{COSTS}"                                       # 不再开宝箱了，蛋照样捡完：自己收的尾，不是断了
CHEST_HEAD = re.compile(r"(?:捡宝箱结束|没捡完（.+?）)：[^，]+，用时 \d+ 分钟，开了 (\d+) 个")


def ending(lines, *, reached=None, last_reached=True) -> tuple:
    """停下来以前说过的话（从新到旧）→ (怎么结束的, 帮忙的编号)。

    不能只看总结：坐骑饿了停下来，总结写的是「跑完了，但有路段没到终点」。
    也不能只看有没有跑到末段：后台桌面断了的那趟，每一段都跳过，照样「跑到末段」。reached 是几段到了终点，last_reached 是最后一段到没到。"""
    partly = False
    head = next((text for text in lines if text.startswith(SUMMARY)), "")
    short = head.startswith("没跑完（")                         # 两张图只跑成一张：任务也走到了末段，总结里写着哪张没跑成
    if any(text.startswith((EGGS_DONE, CHESTS_DONE, f"没捡完（{SHUT}）")) for text in lines):
        return "done", ""                                      # 有几个没捡成也算捡完了一遍。没捡成的原因都是那一处的，不是要人帮忙
    for text in lines:
        if text.startswith((*SUMMARY, catch_skips.SAYS)) or text in ASKS:          # 开头等他看完剧情、登录说过的，后来都过去了；有一只没抓成的缘故，也不是停下来的缘故
            continue
        if not short and (FINISHED in text or PARTLY in text and last_reached):
            return "done", ""
        if REOPENED in text:
            break                                              # 掉线那一次已经接回来了，更早的话不算数
        partly = partly or PARTLY in text
        case = classify(text)
        if case != "other":
            return "help", case
    if head.startswith("跑完了：") or partly and reached and not short:
        return "done", ""
    return ("stopped", "") if "中途停止了" in head else ("help", "other")


LEFT, LEFT_ONE = re.compile(r"没跑完（([^，）]+)没跑成"), re.compile(r"(.+?)(?:第 (\d+) 段起)?")


def left_behind(head) -> dict:
    """总结里写着的、直到最后都没起飞的：{哪张图: 从第几段起}。写它的是 run_summary.headline。没有这回事是空的。"""
    match = LEFT.match(head or "")
    rows = [LEFT_ONE.fullmatch(one) for one in match[1].split("、")] if match else []
    return {CODES[row[1]]: int(row[2] or 1) for row in rows if row and row[1] in CODES}


WENT = re.compile(r"(?:跑完了|没跑完（.+?）)：(?:到了|没到)")          # 「去一个地方」最后那句（goto.ending）
HEAD = re.compile(r"(?:跑完了|没跑完)[^：]*：.+?，用时 \d+ 分钟，(\d+)/(\d+) 段到了终点，(?:发现特殊奇波 (\d+) 只|这趟没发现特殊奇波)"
                  r"(?:，有 (\d+) 个点没飞到)?")


def head_numbers(text: str):
    """总结那句里的数：(几段到了终点, 飞了几段, 发现几只, 漏了几个点)。不是总结返回 None。"""
    match = HEAD.match(text)
    return match and tuple(int(value or 0) for value in match.groups())


def unsure(text: str) -> int:
    """总结那句里写的，这一趟看到过、没看清的几只。"""
    match = re.search(UNSURE.format(r"(\d+)"), text or "")
    return int(match[1]) if match else 0


# ---- 从旧日志补 ----
STARTED = re.compile(r"(\S+) 第 (\d+)/(\d+) 段：(\S+)，\d+ 个点")
CLOSED = re.compile(r"(\S+) 第 (\d+)/\d+ 段结束")
LAID, PICKS_NEXT = re.compile(r"(\S+) 第 \d+/\d+ (?:个蛋|处(宝)箱)"), ("，接着去捡蛋", "，接着去捡宝箱")       # 去捡第几个；整图跑完了，后面是接着捡的
SKIPPED = re.compile(r"跳过(\S+) 第 (\d+)/\d+ 段(?:（[^）]*）)?：(.+)")
MARKED = re.compile(r"([^：；]+?) 第 (\d+)/\d+ 段（(未?)到段尾）")
FINAL = ("暂停跑图", "已自动松开按键并停止", "松键未确认", "不再重试", "自动重开游戏没成功", "用完游戏重开次数")
STOPPED = ("跑图停止：", "游戏准备暂停：")
HEIGHTS = tuple(re.compile(rb'"%s": (-?\d+(?:\.\d+)?)' % name) for name in (b"floor_agl_m", b"visual_height"))


def _reason(text: str) -> str:
    """日志里天天有「被地形困住：传送脱困」这类话，只有这几种写法才是真停下来的原因。"""
    for prefix in STOPPED:
        if text.startswith(prefix):
            return text.removeprefix(prefix)
    skipped = SKIPPED.fullmatch(text)
    return skipped[3] if skipped else text if text.startswith((FINISHED, PARTLY, REOPENED)) or any(word in text for word in FINAL) else ""


def _with_field(data, field):
    """日志里绝大多数行都是定位。先找字段再取整行，避免整晚的记录拆成几十万个副本。"""
    start = 0
    while (at := data.find(field, start)) >= 0:
        left = data.rfind(b"\n", 0, at) + 1
        right = data.find(b"\n", at)
        if right < 0:
            right = len(data)
        # 老记录里单独的回车也认作分行，和原来的 splitlines 一样。
        for line in data[left:right].splitlines():
            if field in line:
                yield line
        start = right + 1


def _events(data: bytes):
    """(第几秒, 那句话)，和最后一行有时刻的记录是第几秒。"""
    events = []
    for line in _with_field(data, b'"event"'):
        try:
            row = json.loads(line)
            events.append((float(row["t"]), str(row["event"])))
        except (ValueError, KeyError, TypeError):
            continue
    end = len(data)
    while end > 0:
        start = data.rfind(b"\n", 0, end) + 1
        for line in reversed(data[start:end].splitlines()):
            try:
                return events, float(json.loads(line)["t"])
            except (ValueError, KeyError, TypeError):
                continue
        end = start - 1
    return events, 0.


def _daily(data: bytes) -> tuple:
    """这一趟是从「每天刷新」开始的话，做哪张图、勾着哪几样。任务开跑时写在记录里。"""
    for line in _with_field(data, b'"daily"'):
        try:
            row = json.loads(line).get("daily")
        except (ValueError, AttributeError):
            continue
        if isinstance(row, list) and all(isinstance(one, str) for one in row):
            return tuple(row)
    return ()


def _scan_of(data: bytes) -> int | None:
    """头一行写着照几米飞的（run_recorder 写的），没写就是 100 米，空着。"""
    try:
        metres = json.loads(data[:data.find(b"\n")]).get("scan_m")
    except (ValueError, AttributeError):
        return None
    return metres if type(metres) is int else None


def read_run(folder: Path) -> Run | None:
    """从一趟的 log.jsonl 补出那一行。没真正跑起来的返回 None，补不出的字段空着。"""
    folder = Path(folder)
    try:
        data = (folder / "log.jsonl").read_bytes()
        start = datetime.strptime(folder.name, "%Y%m%d_%H%M%S")
    except (OSError, ValueError):
        return None
    events, end = _events(data)
    begun, sizes, names, skipped, closed, marked, whole_map = {}, {}, [], set(), {}, {}, True
    head = numbers = picked = None
    planned = False
    daily, picking = _daily(data), ""                          # picking：只去捡的一趟，最后在捡哪一样
    for t, text in events:
        if match := STARTED.fullmatch(text):
            name, k, total = match[1], int(match[2]), int(match[3])
            if name not in names:
                names.append(name)
            begun.setdefault((name, k), t)
            sizes[name], last, whole_map = total, (name, k), whole_map and match[4].startswith("full-")
            planned = planned or match[4].startswith("left-")          # 「让软件规划」现排的几段
        elif match := CLOSED.match(text):
            closed[match[1], int(match[2])] = t
        elif match := SKIPPED.fullmatch(text):
            skipped.add((match[1], int(match[2])))
        elif text.startswith("分段记录："):
            marked |= {(name, int(k)): not missed for name, k, missed in MARKED.findall(text.removeprefix("分段记录："))}
        elif text.startswith(SUMMARY) and head is None:
            head, numbers = text, head_numbers(text)
        elif text.startswith("## ") and head and not begun and text[3:] in CODES and text[3:] not in names:
            names.append(text[3:])                             # 自己画的路线没有段号，图名只在总结里
        elif text.endswith(PICKS_NEXT):
            picked = t
        elif not begun and (match := LAID.match(text)) and match[1] in CODES:
            picking = "chest" if match[2] else "eggs"
            if match[1] not in names:
                names.append(match[1])                         # 只去捡的，总结里没有单独一行图名
    if not begun and not head and not (daily and picking):     # 从「每天刷新」开始、捡到一半软件崩了的，没有总结也要认得出：靠它接着做剩下的
        return None
    ok = lambda key: marked.get(key, key in closed and key not in skipped)
    left = left_behind(head) if begun else {}
    if left:                                                   # 停在头一张没飞齐的那里，它排最后；飞齐了的排前面。别的没飞齐的不写，免得记成飞齐了
        last = MAPS[next(iter(left))], next(iter(left.values()))
        names = [name for name in names if CODES.get(name) not in left] + [last[0]]
    regions = tuple(CODES[name] for name in names if name in CODES)
    first = min((k for name, k in begun if name == names[0]), default=1)
    lines = [reason for _t, text in reversed(events) if (reason := _reason(text))] + ([head] if head else [])
    ended, why = ending(lines, reached=numbers and numbers[0], last_reached=not begun or ok(last))
    if (ended, why) == ("help", "other"):
        ended, why = "error", ""                               # 日志里没写为什么，不瞎猜
    if picked is not None and begun and not left and ok(last):
        ended, why = "done", ""                                # 整图跑完以后，捡的时候怎么停的都不算没跑完
    # 开头没写是哪个号的，是 1.0.8 那时候跑的：整图分的段和现在的不是一套，写出段号就会接错地方，漏掉前面几段
    seg = last[1] if begun and b'"account"' in data else None
    while ended != "done" and seg and {(last[0], seg), (last[0], seg - 1)} <= skipped:
        seg -= 1                                               # 一断开，后面几段没起飞就全跳过了，要从头一个没飞成的接着
    minutes = {}
    for name in names if begun else ():
        keys = [(name, k) for k in range(1, sizes[name] + 1)]
        if name in CODES and all(key in begun and key in closed and ok(key) for key in keys):
            minutes[CODES[name]] = round((closed[keys[-1]] - begun[keys[0]]) / 60, 1)
    said = [text for _t, text in events]
    height = next((sorted(map(float, rows)) for rows in (pattern.findall(data) for pattern in HEIGHTS) if len(rows) >= 20), ())
    stamp = start.strftime(TIME)
    return Run(id=folder.name, day=game_day(stamp), start=stamp, end=(start + timedelta(seconds=round(end))).strftime(TIME),
               choice=(BOTH if len(regions) > 1 else names[0] if ended == "done" else "") if begun and whole_map else "",
               regions=regions, first=first, seg=seg, total=sizes.get(last[0]) if begun else None, ended=ended, why=why,
               found=numbers[2] if numbers else sum(text.startswith("发现特殊奇波 @") for text in said), missed=numbers[3] if numbers else None,
               blocked=sum(text.startswith("被地形困住：传送脱困") for text in said),
               reopened=sum("自动重开游戏，之后从" in text for text in said),
               height=(round(height[len(height) // 4]), round(median(height))) if height else (),
               frames=next((folder / "frames").glob("*.jpg"), None) is not None, minutes=minutes, whole=bool(begun) and whole_map,
               tail=0. if any(text.startswith(REFILL_OFF) for text in said) else round(((end if picked is None else picked) - max(closed.values())) / 60, 1) if ended == "done" and closed else None,
               daily=daily, scan=_scan_of(data),
               route="chest" if head and CHEST_HEAD.match(head) else "eggs" if head and head.startswith(EGG_SUMMARY) else "goto" if head and WENT.match(head) else "look" if head and f"，{BACK}{UNCLEAR}，" in head else "auto" if planned else "" if head else picking)
