"""不抓的名单：哪种奇波的哪种特殊，用户点过名不要软件抓，只叫他来。跑图去抓、反复打奇波都照这一张。约定见 docs/spec/route-catch.md。

存在 configs/kibo_skips.json，只有界面线程能写，任务和 AI 只能读。
有一处看不懂，整张就当坏了，一只都不抓：丢掉的那一行，正好可能是他点过名的。也不自动换成备份，备份里少的那几样同样说不准。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import threading
import time

from apmap.bsm.fsutil import replace as replace_file
from src.kibo import place_text
from src.kibo.records import BEIJING
from src.kibo.species_index import SPECIES

logger = logging.getLogger(__name__)
READY = True                           # 跑图路上去抓的总开关，2027-01-01 主人定了打开。改回 False：首页、自动跑图页、挂机单子里的跑图哪里都不露，任务也不去抓。反复打奇波不看它。
                                       # 开着的时候，跑图核对游戏设置的 那几样（KiboRouteTask._jobs）会带上 game_settings.CATCH，星结键、准心吸附一起看
PATH, SCHEMA = Path("configs") / "kibo_skips.json", 1
KINDS = ("异色", "闪光", "闪光异色", "星彩", "闪光星彩")
SAYS = "抓奇波："                       # 任务说的话都带这个开头，界面认得出，不弹两遍
UNREAD = "不抓的名单读不出来，先一只都不抓。"
_ALSO = {"异色闪光": "闪光异色", "星彩闪光": "闪光星彩"}        # records.py、odds.py 的写法，主人也这么说
_PAIRS = {("异色", "闪光异色"): "异色", ("星彩", "闪光星彩"): "星彩"}       # 名牌上只写后面这两个字
_MAYBE = re.compile("也可能是你点过名的(.+?)，")          # why() 里的那一句，tell() 照它分说得准、说不准
_told = {}                             # 上次记进日志的：哪一份 → 怎么坏的


def kind_of(text: str) -> str:
    """「异色闪光」→「闪光异色」。认不出、只知道是特殊的，是空串。"""
    text = str(text or "").strip()
    return text if text in KINDS else _ALSO.get(text, "")


def could_be(written: str) -> tuple:
    """名牌上写着这个，可能是哪几种。头上从来不写「闪光」：写着「异色」的，也可能是闪光异色。空的是哪种都可能。"""
    kind = kind_of(written)
    return next((pair for pair, word in _PAIRS.items() if word == kind), (kind,) if kind else ())


def _kinds(kinds) -> tuple:
    """里头有一个认不出的，就当什么都没看清。"""
    known = {kind_of(kind) for kind in kinds or ()}
    return () if "" in known else tuple(kind for kind in KINDS if kind in known)


def called(name: str, kinds: tuple) -> str:
    """「异色加多利」「闪光加多利」；说不准的「特殊的加多利」；名字也没有的「特殊奇波」。"""
    kinds = _kinds(kinds)
    word = kinds[0] if len(kinds) == 1 else _PAIRS.get(kinds, "")
    return word + (name or "奇波") if word else f"特殊的{name}" if name else "特殊奇波"


def names_of(code: str, name: str = "") -> set:
    """有 7 个名字用着两个编号，所以编号一样、名字一样的都算同一种。"""
    return {one for one in (name, SPECIES[code][0] if code in SPECIES else "") if one}


def _say(who: str, kinds) -> str:
    return f"{who}（五种都算）" if len(kinds) == len(KINDS) else f"{who}的{'、'.join(kind for kind in KINDS if kind in kinds)}"


@dataclass(frozen=True)
class Row:
    code: str
    name: str
    kinds: frozenset

    def same(self, other: "Row") -> bool:
        return self.code == other.code or not names_of(self.code, self.name).isdisjoint(names_of(other.code, other.name))


@dataclass(frozen=True)
class Skips:
    every: frozenset = frozenset()      # 「所有奇波」那一行
    rows: tuple = ()
    broken: bool = False                # 读不出来：一只都不抓

    def why(self, code: str, kinds: tuple = ()) -> str:
        """点过名：为什么不抓，一句话带句号。没点过是空串。kinds 空的当五种都可能，code 空的当哪种奇波都可能。"""
        if self.broken:
            return UNREAD
        code, kinds = str(code or ""), _kinds(kinds)
        mine = [row for row in self.rows if row.code == code or not names_of(row.code, row.name).isdisjoint(names_of(code))]
        if not mine and code not in SPECIES:                   # 不知道是谁，名单上的哪一只都可能是它
            return "没看清它是哪一种奇波，你点过名的里头说不定就有它，没有抓。" if self.every or any(row.kinds for row in self.rows) else ""
        name, named = SPECIES[code][0] if code in SPECIES else mine[0].name, frozenset().union(*(row.kinds for row in mine))
        hit = [kind for kind in kinds or KINDS if kind in self.every | named]
        if not hit:
            return ""
        who = called(name, kinds)
        if len(hit) == len(kinds or KINDS) or kinds and hit[0] == kinds[0]:       # 头上写着的那种他就点过，不用再说「也可能」
            return f"它是{who}，你点过名不抓。"
        if len(kinds) > 1 and who != called(name, ()):
            return f"它头上写着{who}，也可能是你点过名的{'、'.join(hit)}，没有抓。"
        return f"没看清它是哪一种特殊奇波，你点过名的里头有{name if named else _say('所有奇波', hit)}，没有抓。"

    def surely(self, names) -> bool:
        """这几个名字，每一个都五样全点了：不用飞过去看，是哪一种都不抓。不知道是哪几种的（空的），要「所有奇波」那一行五样全点了才算。"""
        names = tuple(names)
        full = lambda name: self.every.union(*(row.kinds for row in self.rows if name in names_of(row.code, row.name))) >= set(KINDS)
        return not self.broken and (self.every >= set(KINDS) or bool(names) and all(map(full, names)))

    def words(self) -> str:
        """清单上那一行。"""
        if self.broken:
            return UNREAD
        said = [_say(who, kinds) for who, kinds in (*((row.name, row.kinds) for row in self.rows), ("所有奇波", self.every)) if kinds]
        return f"不抓、只叫你来的：{'；'.join(said)}。" if said else "没有点名不抓的，哪种特殊的都抓。"

    def __or__(self, other: "Skips") -> "Skips":
        """两张合起来：点过一边的都算，坏了一边的就是坏的。"""
        rows = list(self.rows)
        for row in other.rows:
            at = next((i for i, have in enumerate(rows) if have.same(row)), None)
            if at is None:
                rows.append(row)
            else:
                rows[at] = Row(rows[at].code, rows[at].name, rows[at].kinds | row.kinds)
        return Skips(self.every | other.every, tuple(rows), self.broken or other.broken)


# ---- 文件 ----
def load(path=None) -> Skips:
    """不抛错，哪个线程都行。没有文件是还没点过名；读不出来、有一处不对，整张是坏的。"""
    return load_sheet(Path(path or PATH), _read, Skips, UNREAD)


def save(skips: Skips, path=None) -> bool:
    """存上了没有。坏的那份还在的时候不许盖掉，要重写走 start_over。"""
    return save_sheet(skips, Path(path or PATH), load, _data)


def start_over(path=None) -> bool:
    """坏的改名留着，换一张空的。没坏的不动。"""
    return new_sheet(Skips(), Path(path or PATH), load, _data)


def _data(skips: Skips) -> dict:
    listed = lambda kinds: [kind for kind in KINDS if kind in kinds]
    return {"schema": SCHEMA, "every": listed(skips.every), "rows": [{"code": row.code, "name": row.name, "kinds": listed(row.kinds)} for row in skips.rows]}


def _read(raw: bytes) -> Skips:
    data = opened(raw, SCHEMA)
    rows = [Row(_word(row["code"]), _word(row["name"]), _ticked(row["kinds"])) for row in data["rows"]]
    if any(one.same(other) for i, one in enumerate(rows) for other in rows[:i]):
        raise ValueError("同一种奇波写了两行")
    return Skips(_ticked(data["every"]), tuple(rows))


def _word(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("少了编号或者名字")
    return value


def _ticked(values) -> frozenset:
    if not isinstance(values, list) or not all(isinstance(value, str) and kind_of(value) for value in values):
        raise ValueError(f"有不认识的叫法：{values!r}")
    return frozenset(map(kind_of, values))


# 用户自己写的单子怎么读、怎么存。指定用哪种卡（catch_cards.py）也走这几个
def opened(raw: bytes, schema: int) -> dict:
    data = json.loads(raw.decode("utf-8-sig"))
    if type(data["schema"]) is not int or data["schema"] != schema:
        raise ValueError("版本不对，或者是更新的软件写的")
    if not isinstance(data["rows"], list):
        raise ValueError("那几行不对")
    return data


def load_sheet(path, parse, blank, unread):
    """parse(文件里的字节) 给一张单子，看不懂就抛错；blank 造一张空的，坏了的是 blank(broken=True)；unread 是读不出来的时候怎么说。"""
    for wait in (.02, .05, .1, None):
        try:
            return parse(path.read_bytes())
        except FileNotFoundError:
            return blank()
        except PermissionError as error:                       # 界面正好在换新的，等一眨眼就好
            if wait is None:
                return _broken(path, error, blank, unread)
            time.sleep(wait)
        except Exception as error:                             # 哪种坏法都一样：不能当成一样都没写
            return _broken(path, error, blank, unread)


def _broken(path, error, blank, unread):
    if _told.get(path) != repr(error):                         # 摊着清单、投每一张之前都要读，同一句只记一次
        _told[path] = repr(error)
        logger.warning("%s%r", unread, error)
    return blank(broken=True)


def save_sheet(sheet, path, read, data) -> bool:
    """read(路径) 是读回来的办法，data(单子) 是要写进文件的样子。坏的那份还在的时候不许盖掉。"""
    _only_the_interface()
    if sheet.broken or read(path).broken:
        return False
    try:
        replace_file(_draft(data(sheet), path), path)
        return True
    except OSError as error:
        logger.warning("%s没存上：%s", path.name, error)
        return False


def new_sheet(empty, path, read, data) -> bool:
    """坏的改名留着，换一张空的。没坏的不动。"""
    _only_the_interface()
    if not read(path).broken:
        return True
    try:
        fresh = _draft(data(empty), path)                      # 新的先写好，写不下的时候旧的还在原处
        replace_file(path, path.with_name(f"{path.stem}.bad_{datetime.now(BEIJING):%Y%m%d_%H%M%S}.json"))
        replace_file(fresh, path)
    except OSError as error:
        logger.warning("%s没能重写：%s", path.name, error)
    return not read(path).broken


def _draft(data: dict, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_suffix(".tmp")
    with draft.open("wb") as stream:
        stream.write(json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())
    return draft


def _only_the_interface() -> None:
    """任务、AI 通道都在别的线程里跑，它们不能替人改单子（consent.py 也是这样）。"""
    if threading.current_thread() is not threading.main_thread():
        raise PermissionError("只有本人在界面上点了，才能改这张单子")


# ---- 一只处理完了怎么说 ----
@dataclass(frozen=True)
class Catch:
    """路上碰到的一只，处理完了怎么样。"""
    mark: str                           # KiboMarks 的编号
    region: str
    x: float                            # 底图坐标，snap.where 对准过的
    y: float
    how: str                            # caught、gone、spared 点过名、left 没抓成、unsure 投了没看清
    name: str = ""
    kinds: tuple = ()
    thrown: int = 0
    why: str = ""                       # 为什么，带句号。left 的原样写出来；spared 的照它分说得准、说不准，填 Skips.why() 那一句
    text: str = ""                      # tell() 给的那一整句


def tell(one: Catch, then: str = "接着跑图") -> str:
    """手机推送、电脑通知、日志同一句。then：办完了接着做什么。"""
    who, place = called(one.name, one.kinds), place_text.full(one.region, one.x, one.y).removesuffix(place_text.UNKNOWN).rstrip("，")
    where, used = f"它在{place}。" if place else "", f"用掉 {one.thrown} 张卡" if one.thrown else ""
    if one.how == "caught":
        return "，".join(filter(None, (f"抓到了{who}", used))) + f"。{then}。"
    if one.how == "gone":
        return "，".join(filter(None, (f"{who}跑了", used, "没抓到"))) + f"。{then}。"
    used = used and f"{used}。"
    if one.how == "spared":
        maybe = _MAYBE.search(one.why)
        left = (f"，也可能是你点过名的{maybe[1]}，没有抓" if maybe else "，没看清是哪一种，说不定你点过名，没有抓" if one.why.startswith("没看清") else
                "。不抓的名单读不出来，没有抓" if one.why == UNREAD else "，你点过名不抓")
        return f"碰到{who}{left}，留给你。{where}{used}"
    if one.how == "unsure" and (got := re.match(r"抓到了一只(.+?)，是头一次抓到的", one.why)):         # 停过介绍页，确实抓到了：闪光的名字前面游戏不写，只差是不是它
        return f"抓到了一只{got[1]}，用掉 {one.thrown} 张卡。游戏里不写它是不是闪光的，请到奇波小屋里看一眼是不是那只特殊的。{where}"
    if one.how == "unsure":
        return f"投出去{f' {one.thrown} 张，最后那张' if one.thrown > 1 else '一张，'}没看清抓没抓到，请到奇波小屋里看一眼。{where}"
    why = one.why.strip()
    return f"有一只{who}没抓成，留给你{f'：{why}' if why else ''}{'' if why.endswith(('。', '！', '？')) else '。'}{where}{used}"
