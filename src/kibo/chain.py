"""挂机单子：几点开始、依次做什么、碰到特殊奇波怎么办、做完关不关机。只算数，不碰界面、不碰游戏。约定见 docs/spec/chain.md。

默认只做一遍；他另外选了「一直循环到」几号几点的才一遍一遍做（主人 2027-01-01），没有「每天」这种没有头的。存的是北京时间几点几分；定下来以后只看单调时钟，改电脑时钟不会马上开跑，也不会跑两回。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
import re

from src.kibo.capture_cards import BLUE, GOLD, WHITE
from src.kibo.records import BEIJING, game_day
from src.kibo.run_index import BOTH, CODES

OFF = True                             # 「做完关机」的总开关。False 是两个勾都不露，存着的也不算数
KINDS = RUN, EGG, CHEST, HUNT = "run", "egg", "chest", "hunt"        # 怎么开始、差什么条件，登记在 src/ui/chain_kinds.py
SPECIAL = ON, CATCH, NEXT, WAIT = "on", "catch", "next", "wait"        # 碰到特殊奇波：记下来接着打、用星结卡抓、记下来做下一样、停下来等他。哪一种都不打它
FOUR = "04:05"                         # 默认几点：4 点刚换过一批
MAPS = (BOTH, *CODES)
HOURS, USUAL_H = tuple(range(1, 13)), 3
MOST = 12                              # 一张单子最多几样
LATE_S = 180.                          # 到点以后晚这么久以内还没开始成的照样开始，再晚就是错过了，不补
EACH_MOST, TOTAL_MOST = 10, 200        # 一只、整张单子最多填到几张。和 capture_plan.MOST_EACH、list_cards.MOST 一样，测试会对
DAYS = 7                               # 最多循环几天
SHORT_M = 30                           # 从开始到「循环到」的时候起码隔这么久，不然等于没做
UNTIL = "%Y-%m-%d %H:%M"               # 「循环到」怎么存，北京时间
CLOCK = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


# ---- 单子 ----
@dataclass(frozen=True)
class Item:
    """单子上的一样。用不着的那几格留着默认。"""
    kind: str
    map: str = BOTH                    # 去哪几张图，「整图地图」里的那三个名字
    hours: int = USUAL_H               # 反复打奇波打几小时
    order: dict = field(default_factory=dict)          # 反复打奇波的单子，加进来那一刻从那一页抄的（p_hunt.Draft.row）

    @classmethod
    def of(cls, saved, known):
        """存过的样子变回来。哪一格不对就用默认；不认识的、现在不能排的是 None。"""
        if not isinstance(saved, dict) or saved.get("kind") not in known:
            return None
        fits = {"map": lambda v: v in MAPS, "hours": lambda v: type(v) is int and v in HOURS, "order": lambda v: isinstance(v, dict)}
        return cls(saved["kind"], **{key: saved[key] for key, ok in fits.items() if key in saved and ok(saved[key])})


@dataclass(frozen=True)
class Plan:
    at: str = FOUR                     # 北京时间几点几分，空的是现在就开始
    items: tuple = ()
    special: str = ON
    off: bool = False                  # 都做完就关机：每一样都真的做完了才关
    off_anyway: bool = False           # 没做完也关（以前叫「出错了也关机」，存着的照旧算）
    until: str = ""                    # 一直循环到北京时间几号几点，空的是只做一遍
    cap: int = BLUE                    # 自动抓的：最高用到哪种卡（capture_cards.TINTS 的下标）、一只最多几张、整张单子一共最多几张。光写在这里不算点头，头在 list_cards
    each: int = 3
    total: int = 10

    @property
    def ends(self) -> datetime | None:
        """循环到几时，北京时间。只做一遍的是 None。"""
        return datetime.strptime(self.until, UNTIL).replace(tzinfo=BEIJING) if self.until else None

    @classmethod
    def of(cls, saved, known) -> "Plan":
        saved, plain = saved if isinstance(saved, dict) else {}, cls()
        rows = saved.get("items")
        items = [one for row in (rows if isinstance(rows, (list, tuple)) else ()) if (one := Item.of(row, known)) is not None]
        fits = {"at": lambda v: isinstance(v, str) and (not v or CLOCK.fullmatch(v) is not None), "special": lambda v: v in SPECIAL,
                "off": lambda v: type(v) is bool, "off_anyway": lambda v: type(v) is bool, "until": _is_when,
                "cap": lambda v: type(v) is int and WHITE <= v <= GOLD, "each": lambda v: type(v) is int and 1 <= v <= EACH_MOST, "total": lambda v: type(v) is int and 1 <= v <= TOTAL_MOST}
        return cls(items=tuple(items[:MOST]), **{key: saved[key] if key in saved and ok(saved[key]) else getattr(plain, key) for key, ok in fits.items()})

    def row(self) -> dict:
        return {**asdict(self), "items": [asdict(one) for one in self.items]}


def _is_when(text) -> bool:
    try:
        return text == "" or isinstance(text, str) and datetime.strptime(text, UNTIL).strftime(UNTIL) == text
    except ValueError:
        return False


def until_wrong(plan: Plan, now: datetime) -> str:
    """「循环到」选得不对的是哪一样：past 已经过了，soon 离开始太近，far 太远。没选、选得对的是空的。"""
    if plan.ends is None:
        return ""
    begin = next_at(plan.at, now) if plan.at else now.astimezone(BEIJING)
    return ("past" if plan.ends <= now else "soon" if plan.ends - begin < timedelta(minutes=SHORT_M) else
            "far" if plan.ends - now > timedelta(days=DAYS) else "")


def once(plan: Plan) -> Plan:
    """做过、取消了以后记着的样子：关机的两个勾只管那一次，去掉。"""
    return replace(plan, off=False, off_anyway=False)


def _all(*kinds) -> tuple:
    return tuple(map(Item, kinds))


PRESETS = {  # 现成的几张：名字的编号 → 单子。带关机的，名字上写着关机
    "night": Plan(FOUR, _all(RUN, EGG, CHEST, HUNT), off=True),
    "scan": Plan(FOUR, _all(RUN), off=True),
    "today": Plan("", _all(RUN, CHEST, EGG)),
}


# ---- 几点 ----
@dataclass(frozen=True)
class Alarm:
    due: float                         # 单调时钟走到几开始。Windows 上它连睡着的时间也算，醒来就知道过没过点
    at: datetime                       # 北京时间，只给人看

    def late(self, clock: float) -> float:
        """晚了几秒，负的是还没到。"""
        return clock - self.due


def next_at(at: str, now: datetime) -> datetime:
    """下一个北京时间 at。正好就是这一分钟的，算明天。"""
    now = now.astimezone(BEIJING)
    hour, minute = map(int, at.split(":"))
    when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return when if when > now else when + timedelta(days=1)


def set_alarm(at: str, now: datetime, clock: float) -> Alarm:
    when = next_at(at, now)
    return Alarm(clock + (when - now).total_seconds(), when)


def part_of(when: datetime) -> str:
    """一天里的哪一段，怎么叫在 texts.py 的 chain.part_…。"""
    return next(name for until, name in ((6, "dawn"), (11, "morning"), (14, "noon"), (18, "afternoon"), (24, "evening")) if when.hour < until)


def day_of(when: datetime, now: datetime) -> str:
    return "today" if when.date() == now.astimezone(when.tzinfo).date() else "tomorrow"


def day_at(when: datetime) -> str:
    """那一刻算哪个游戏日，凌晨 4 点换。"""
    return game_day(when.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S"))


def work_day(when: datetime) -> str:
    """循环着做的时候算哪一天：换新的一批以后晚几分钟（FOUR）才算，那一阵还在弹月卡、奖励。"""
    return day_at(when - timedelta(minutes=5))


def crosses(begin: datetime, end: datetime) -> bool:
    """中间过不过凌晨 4 点：过了，图、宝箱都换一批，现在的账不算数。"""
    return day_at(begin) != day_at(end)


# ---- 小结 ----
HOWS = DONE, FAILED, SKIPPED, HALTED, PART = "done", "failed", "skipped", "halted", "part"        # 一样做成什么样：做完了、没做成、跳过了、他按了停止、到了循环的时间才做到一半
ENDS = "done", "stopped", "stuck", "missed", "closed"         # 整张：做到了最后、他停的、停在半路没人来、错过了、软件中途关了
CAUGHT, GONE, LEFT = "caught", "gone", "left"                 # 一只特殊的后来怎样：抓到了、跑了、还留在那里


@dataclass(frozen=True)
class Done:
    """做过的一样。"""
    kind: str
    name: str                          # 「跑图：两张都跑」
    how: str = DONE
    why: str = ""                      # 做成什么样，或者为什么没做成
    minutes: int = 0
    found: int = 0                     # 新找到几只特殊奇波
    lap: int = 1                       # 第几遍
    at: str = ""                       # 几时开始做的，北京时间
    met: tuple = ()                    # 碰到的每一只特殊奇波：(CAUGHT、GONE、LEFT, 像是哪种, 在哪, 标记的编号, 哪个游戏日碰到的)。老存档没有最后一格
    cards: int = 0                     # 用掉几张星结卡


@dataclass(frozen=True)
class Report:
    how: str
    began: str = ""                    # 北京时间
    ended: str = ""
    rows: tuple = ()
    why: str = ""                      # 整张没做下去的缘故
    rescues: tuple = ()                # 没人在的时候自己想过的办法，一回一句（chain_run.Runner._rescue）
    timed: bool = False                # 一直循环的，到了他定的时间才停的

    @property
    def found(self) -> int:
        return sum(one.found for one in self.rows)

    @property
    def good(self) -> int:
        """做成了几样。"""
        return sum(one.how == DONE for one in self.rows)

    @property
    def laps(self) -> int:
        return max((one.lap for one in self.rows), default=1)

    @property
    def cards(self) -> int:
        return sum(one.cards for one in self.rows)

    @property
    def caught(self) -> int:
        return sum(how == CAUGHT for one in self.rows for how, *_ in one.met)

    def row(self) -> dict:
        return {**asdict(self), "rows": [asdict(one) for one in self.rows]}

    @classmethod
    def of(cls, saved):
        """存着的小结。读不懂的当没有。"""
        try:
            rows = tuple(map(done_of, saved["rows"]))
            made = cls(**{**saved, "rows": rows, "rescues": tuple(saved.get("rescues") or ())})
        except (TypeError, KeyError, AttributeError, ValueError):
            return None
        plain = all(isinstance(value, str) for value in (made.how, made.began, made.ended, made.why, *made.rescues))
        return made if plain and made.how in ENDS and type(made.timed) is bool else None


def done_of(saved) -> Done:
    """存着的一行变回来。哪一格不对抛 ValueError、TypeError。"""
    row = Done(**{**saved, "met": tuple(tuple(one) for one in saved.get("met") or ())})
    if not (all(isinstance(getattr(row, key), str) for key in ("kind", "name", "how", "why")) and _is_when(row.at) and row.how in HOWS and all(type(getattr(row, key)) is int for key in ("minutes", "found", "lap", "cards"))
            and all(len(one) in (4, 5) and all(isinstance(word, str) for word in one) for one in row.met)):
        raise ValueError("这一行读不懂")
    return row
