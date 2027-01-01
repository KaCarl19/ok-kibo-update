"""群落账。只记有把握的整只，日子按北京凌晨四点换。这里不碰网络和界面。"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import wraps
import json
import logging
from math import dist
from pathlib import Path
import re
from threading import RLock
from uuid import uuid4

from . import account
from .ai_control import write_json
from .lineage import SPECIES, attackable, lineage
from .records import BEIJING, KINDS, RecordBook

PATH = Path(__file__).resolve().parents[2] / "user_data" / "farm_tally.json"
TYPES = (*KINDS, "没认出类型", "没认出")
BATCHES = ("first", "again")
REAL = ("caught", "gone", "lost", "left", "killed")
BASE = {code: lineage(code, True)[0] for code in SPECIES if attackable(code)}
NAMES = {code: SPECIES[code][0] for code in set(BASE.values())}
# 社区图还没有这两系。包和网页必须认同一张名单，生成网页时由测试逐项核对。
NEAR, SOON = 50., 45.          # 离一处这么近才算那一处的；离重生这么近时冒出来的，算重生的。和 hunt_loop 里的 NEAR_M、SOON_S 一样，测试会对
PUBLIC = frozenset(code for code, name in NAMES.items() if name not in {"土灵仔", "游星天马"})
logger = logging.getLogger(__name__)
_lock = RLock()


def family_of(members, known=None):
    """共栖时只认确切的编号，不照平均几只去分。"""
    codes = {code for code, count in members if count > 0}
    if known:
        return BASE.get(known) if known in codes else None
    families = {BASE.get(code) for code in codes}
    return families.pop() if len(families) == 1 else None


@dataclass(frozen=True)
class Entry:
    path: Path
    day: str
    run: str
    bout: str
    site: str
    share: bool = True
    mark: str = ""
    sure: bool = False          # 看准了是新出的：地图上和早先那只并成一条标记，也算另一只

    @property
    def key(self):
        return f"{self.run}/{self.bout}"


def _empty():
    return {"schema": 1, "imported": False, "days": {}}


def _load(path):
    try:
        book = json.loads(path.read_text("utf-8"))
        if book["schema"] != 1 or type(book["imported"]) is not bool:
            raise ValueError
        for day, data in book["days"].items():
            datetime.strptime(day, "%Y-%m-%d")
            if not isinstance(data["cleared"], list) or not all(isinstance(s, str) for s in data["cleared"]):
                raise ValueError
            for key, row in data["events"].items():
                if not re.fullmatch(r"[ks]/[^/]+/[^/]+(?:/[^/]+)?", key):
                    raise ValueError
                family, n, kind, batch_, share, mark = row
                if (family not in NAMES and family is not None or type(n) is not int or n < 0 or
                        kind not in ("", *TYPES) or batch_ not in BATCHES or type(share) is not bool or type(mark) is not str):
                    raise ValueError
        return book
    except FileNotFoundError:
        return _empty()
    except (AttributeError, TypeError, ValueError, KeyError):
        path.rename(path.with_suffix(f".broken-{uuid4().hex}.json"))
        notice = "以前打了多少只的记录坏了。原件已另存，从现在重新数。"
        logger.warning(notice)
        book = dict(_empty(), notice=notice, imported=True)
        _save(path, book)
        return book


def _save(path, book):
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, book)


def _day(book, day):
    days = book["days"]
    if days and day > (last := max(days)):         # 换天了：前天以前的不会再改，每打倒一只都要整本写一遍，合起来才不越写越慢
        for old in days:
            if old < last:
                _pack(days[old])
    return days.setdefault(day, {"cleared": [], "events": {}})


def _pack(data):
    """一趟里两只特殊奇波之间的各场合成一笔。趟名和能不能传都留着，间隔算出来一只不差；合过的再合一遍还是原样。"""
    events, part = {}, 0
    for key, row in data["events"].items():
        if key[0] == "s":
            events[key], part = row, part + 1
            continue
        family, n, kind, when, share, mark = row
        name = f"k/{key.split('/')[1]}/+{part}/{family}{when}{share:d}"
        events[name] = [family, n + events.get(name, (0, 0))[1], kind, when, share, mark]
    data["events"] = events


def _batch(data, site):
    return "again" if site in data["cleared"] else "first"


def batch(state):
    with _lock:
        return _batch(_day(_load(state.path), state.day), state.site)


def clear(state):
    with _lock:
        book = _load(state.path)
        sites = _day(book, state.day)["cleared"]
        if state.site not in sites:
            sites.append(state.site)
            _save(state.path, book)


def _note(state, family, n, kind, when):
    if type(n) is not int or n < 0 or when not in (*BATCHES, None) or family is not None and family not in NAMES:
        raise ValueError("群落只数、批次或种类不对")
    with _lock:
        book = _load(state.path)
        data = _day(book, state.day)
        events = data["events"]
        key = ("s/" if kind else "k/") + state.key
        old = events.get(key)
        if kind and (old or state.mark and not state.sure and any(row[5] == state.mark for row in events.values())):
            return
        # 同场的每一眼都是覆盖。补看的时候也不把已经记过的头一批挪到再生里。
        events[key] = [family, n, kind, old[3] if old else when or _batch(data, state.site), state.share, state.mark]
        _save(state.path, book)


def note_kills(state, family, n, batch):
    if family:
        _note(state, family, n, "", batch)


def undo(state, n):
    """本场往回改几只。流程直接拿改过的总数调 note_kills，重放多次也一样。"""
    if type(n) is not int or n < 0:
        raise ValueError("只数不对")
    with _lock:
        book = _load(state.path)
        row = _day(book, state.day)["events"].get("k/" + state.key)
        if row:
            row[1] = max(0, row[1] - n)
            _save(state.path, book)


def note_special(state, family, kind, batch, how):
    if how in REAL:
        kind = {"闪光异色": "异色闪光", "闪光星彩": "星彩闪光"}.get(kind, kind)
        _note(state, family, 0, kind if kind in TYPES else "没认出", batch)


@dataclass
class Count:
    kills: int = 0
    hits: int = 0
    since: int = 0
    first: int = 0                  # 凌晨四点那一批另数的：打了几只、出过几只
    luck: int = 0
    gaps: list = field(default_factory=list)


@dataclass
class Report:
    days: dict = field(default_factory=dict)
    families: dict = field(default_factory=dict)
    unknown: Counter = field(default_factory=Counter)
    notice: str = ""


def read(path=PATH, *, wrong=(), upload=False, since="", exclude="", until="", book=None):
    """重放时才算间隔。头一批、未确认、错标的都不会把中间截断。"""
    if book is None:
        with _lock:
            book = _load(path)
    report = Report(notice=book.get("notice", ""))
    flagged = {}
    for day, data in sorted(book["days"].items()):
        if day < since or day <= exclude or until and day > until:
            continue
        rows = {}
        for key, (family, n, kind, when, share, mark) in data["events"].items():
            if upload and not share or mark and mark in wrong:
                continue
            if upload:
                run = key.split("/")[1]
                if run not in flagged:
                    flagged[run] = _skip_run(path.parent, run)
                if flagged[run]:
                    continue
            if not family:
                report.unknown[kind] += 1
                continue
            if not n and not kind:
                continue
            count = report.families.setdefault(family, Count())
            row = rows.setdefault(family, [family, 0, 0, []])
            again = when == "again"
            row[1 if again else 2] += n
            if again:
                count.kills += n
                count.since += n
            else:
                count.first += n
                count.luck += bool(kind)
            if kind:
                row[3].append([count.since if again else 0, kind, int(again and not count.hits), when])
                if again:
                    count.gaps.append(count.since)
                    count.since = 0
                    count.hits += 1
        if rows:
            report.days[day] = [rows[key] for key in sorted(rows)]
    return report


def day_rows(day, path=PATH, **options):
    return read(path, **options).days.get(day, [])


def streaks(family, path=PATH, **options):
    return read(path, **options).families.get(family, Count()).gaps


def history(path=PATH, wrong=(), **options):
    """后台读，错标以长期记录为准，再加上今天刚改的。"""
    with account.at(path.parent).lock:                      # 换号也要这把锁，在界面线程里等：只管把两份读进来，翻每趟的记录放到外面
        bad = {one.mark_id for one in RecordBook(path.parent / "kibo_records.jsonl").all() if one.wrong}
        with _lock:
            book = _load(path)
    return read(path, wrong=bad.union(wrong), book=book, **options)


def _date(when):
    return (datetime.fromtimestamp(when, BEIJING) - timedelta(hours=4)).date().isoformat()


def _flagged(row):
    flags = row.get("flags", {})
    names = ("anyway", "test", "simulated", "simulation", "foreign", "abroad")
    return any(row.get(k) or (flags.get(k) if isinstance(flags, dict) else k in (flags or ())) for k in names)


def tool_order(order, prepared):
    """两个真界面的单子也会代答。没有来源的代答才是工具的。开跑前没点过头的、点了「谁在场谁打」的会改成不换编队（hunt_hands.begin），还是那一张。"""
    flags = vars(order).copy()
    if prepared is not None and order == replace(prepared, dress=order.dress, squads=order.squads):
        flags.pop("anyway", None)
    return _flagged(flags)


def _skip_run(root, run):
    """工具可以在趟末补记测试标志。只有本机记录的目录名能用，不沿文件里的路径读。"""
    return not re.fullmatch(r"[A-Za-z0-9_-]+", run) or any(_marked(root / "runs" / run / name) for name in ("hunt.jsonl", "log.jsonl"))


_seen_files = {}


def _marked(file):
    """一趟的记录有几兆，没变过的不重翻。"""
    try:
        stamp = (now := file.stat()).st_size, now.st_mtime_ns
    except FileNotFoundError:
        return False                                # 旧趟已清理，账上开跑时记的仍然有效
    except OSError:
        return True
    if _seen_files.get(file, (None,))[0] != stamp:
        _seen_files[file] = stamp, _look_through(file)
    return _seen_files[file][1]


def _look_through(file):
    try:
        with file.open(encoding="utf-8") as stream:
            for line in stream:
                if any(key in line for key in ('"anyway"', '"test"', '"simulated"', '"simulation"', '"foreign"', '"abroad"', '"flags"')):
                    if _flagged(json.loads(line)):
                        return True
    except (OSError, ValueError, TypeError, AttributeError):
        return True
    return False


def _old_rows(file, start):
    """旧的「第几场…」只写了名字，看不出是否清完、是否同一处，不能把每场都当一次再生。
    只收有完整场次和批次的记录。背景补的永远不往外发。"""
    rows, spots, seen = [], {}, set()
    with file.open(encoding="utf-8") as stream:
        for line in stream:
            item = json.loads(line)
            if item.get("farm_live") or _flagged(item):
                return []
            say = item.get("say", "")
            if say.startswith("单子："):
                # 只认计划里名字唯一、整群一种、场末确实打够全群的。缺一项不补。
                places = re.findall(r"(群落[^「；。]+)「([^」]+)」(\d+) 只", say)
                names = Counter(name for _, name, _ in places)
                for site, name, n in places:
                    species = name.partition("（")[0]
                    matches = {BASE[c] for c in BASE if SPECIES[c][0] == species}
                    if names[name] == 1 and len(matches) == 1:
                        spots[name] = (site + name, matches.pop(), int(n))
                continue
            match = re.match(r"第 (\d+) 场「([^」]+)」：一共看到 (\d+) 只，数出来打倒 (\d+) 只，", say)
            if match and match[2] in spots and type(item.get("t")) in (float, int):
                site, family, size = spots[match[2]]
                if int(match[3]) == int(match[4]) == size and size:
                    day = _date(start.timestamp() + item["t"])
                    key = f"k/{file.parent.name}/{match[1]}"
                    if key not in seen:
                        rows.append((day, key, dict(family=family, site=site, kills=size, cleared=True)))
                        seen.add(key)
                continue
            info = item.get("farm")
            if not isinstance(info, dict) or _flagged(info) or item.get("guard"):
                continue
            if (type(item.get("fight")) is int and type(item.get("t")) in (int, float) and item["t"] >= 0
                    and type(info.get("kills")) is int and info["kills"] > 0 and info.get("family") in NAMES
                    and info.get("batch") in BATCHES and type(info.get("site")) is str and info["site"]):
                rows.append((_date(start.timestamp() + item["t"]), f"k/{file.parent.name}/{item['fight']}", info))
    return rows


def import_once(path=PATH, stop=lambda: False):
    from .swept import started
    owner = account.at(path.parent)
    with owner.lock, _lock:
        if _load(path)["imported"]:
            return
        version = owner.version
    old = []
    for file in sorted((path.parent / "runs").glob("*/hunt.jsonl")):
        if stop():
            return
        start = started(file.parent.name)
        if start and owner.owns(account.of_run(file.parent), f"{start:{account.TIME}}"):
            try:
                old.extend(_old_rows(file, start))
            except (OSError, ValueError, TypeError, AttributeError, OverflowError):
                continue
    with owner.lock, _lock:
        book = _load(path)
        if version != owner.version or book["imported"] or stop():
            return
        before = defaultdict(dict)
        for day, key, info in old:
            data = _day(book, day)
            when = info.get("batch", _batch(data, info["site"]))
            before[day][key] = [info["family"], info["kills"], "", when, False, ""]
            if info.get("cleared") is True and info["site"] not in data["cleared"]:
                data["cleared"].append(info["site"])
        for day, events in before.items():
            data = _day(book, day)
            data["events"] = {**events, **data["events"]}
            if day < max(book["days"]):
                _pack(data)
        book["imported"] = True
        _save(path, book)


# 只有真的群落端口才会交来这一趟的编号。记录写不成不打断停手、存档或处理特殊奇波。
def _hook(act):
    @wraps(act)
    def keep(loop, *args):
        run = getattr(loop.port, "farm_run", None)
        if not isinstance(run, str) or not run:
            return
        try:
            act(loop, *args)
        except Exception:
            logger.warning("这次群落的只数没能记下来。", exc_info=True)
    return keep


def _path(port):
    return getattr(port, "farm_path", PATH)


def _share(loop):
    return not (loop.rules.hands_off or getattr(loop.port, "farm_test", False))


def _entry(loop, now):
    """同一场报的是累计数。打到四点时仍覆盖原来那一场，下场才换日。"""
    port, bout = loop.port, loop._bout
    key = port.farm_run, bout, loop.spot.key
    if getattr(port, "_farm_bout", None) != key:
        port._farm_bout, port._farm_day, port._farm_batch = key, _date(now), None
    return Entry(_path(port), port._farm_day, port.farm_run, str(bout), loop.spot.key, _share(loop))


def _which(loop, data, day, site, now, kill=True):
    """站在哪一批里。每一处记着上回那一批、头一只几时重生，跟着流程的检查点存。
    过了那时候的是重新出现的，上回没清完也是。还没到的，回来补的、上回剩下的、走开时才看见的，仍是上回那一批。"""
    last = loop.run.get("farm", {}).get(site)
    if not last or last[0] != day:
        return _batch(data, site)
    if now >= last[2]:
        return "again"
    early = now < last[2] - SOON
    if early if not kill else loop._redo or site not in data["cleared"] or early and loop.run["stood"].get(site):
        return last[1]
    return "again"


def _stand(loop, data, e, now, felled=True):
    """这一场打的是哪一批，头一只倒下时定，后面的跟着。一只都没倒成的（数错了改回来），那一处照旧算没打过。"""
    port, book = loop.port, loop.run.setdefault("farm", {})
    if port._farm_batch is None:
        last, when = book.get(e.site), _which(loop, data, e.day, e.site, now)
        kept = last and last[0] == e.day and last[1] == when and now < last[2]         # 剩下的几只另算，那一处几时重生还照头一只
        port._farm_batch = when, last, last if kept else [e.day, when, (loop._falls or [now])[0] + (loop.spot.respawn_s or 0.)]
    when, before, after = port._farm_batch
    if felled:
        book[e.site] = after
    elif before:
        book[e.site] = before
    else:
        book.pop(e.site, None)
    return when


def _wanted(loop):
    return {BASE[c] for c in loop.plan.want.codes if c in BASE}


def _members(loop, spot):
    return [(c, n) for c, n in spot.members if c not in loop.plan.want.late]


@_hook
def fell(loop, ours):
    if not ours or loop.port.fending or loop.phase == "guard":
        return
    members, wanted, now = _members(loop, loop.spot), _wanted(loop), loop.port.now()
    e = _entry(loop, now)
    total = max(0, loop._felled - max(0, loop._got - loop._room()))
    with _lock:
        book = _load(e.path)
        data = _day(book, e.day)
        when = _stand(loop, data, e, now, total > 0)
        if family := family_of(members):
            if family in wanted:
                data["events"]["k/" + e.key] = [family, total, "", when, e.share, ""]
                _save(e.path, book)
            return
        # 共栖：把本场仍算倒的那些名牌一次换完，改少的和没认出的都不分给别人。
        tally = getattr(getattr(loop.port, "fight", None), "tally", None)
        if tally is None:
            return
        counts = Counter()
        for item in tally.gone[:total]:
            name = tally.fallen_names.get(item)
            same = {BASE[c] for c, _ in members if c in BASE and SPECIES[c][0] == name}
            if len(same) == 1 and (family := same.pop()) in wanted:
                counts[family] += 1
        events, prefix = data["events"], "k/" + e.key + "/"
        for key in [key for key in events if key.startswith(prefix)]:
            del events[key]
        for family, n in counts.items():
            events[prefix + family] = [family, n, "", when, e.share, ""]
        _save(e.path, book)


@_hook
def cleared(loop, now):
    e = _entry(loop, now)
    with _lock:
        data = _day(_load(e.path), e.day)
        if loop.port._farm_batch is None:           # 一只都没倒就算清完的，也从这时起等重生
            _stand(loop, data, e, now)
        clear(e)


def _mark(port, s):
    if not s.get("place"):
        return ""
    marks = [str(m["id"]) for m in port._today() if dist((m["x"], m["z"]), s["place"]) <= 15]
    return marks[0] if len(marks) == 1 else ""


@_hook
def spotted(loop):
    """只记几时看到的。站在哪一处、哪一批，等处理完、位置看准了再算：路上、走开时看到的，常常不是正要去的那一处的。"""
    s = loop.run["special"]
    if not s["old"]:
        s["farm"] = [loop.port.farm_run, uuid4().hex, loop.port.now(), _share(loop), _mark(loop.port, s)]


def identified(s, end):
    """投卡结果带回了种类。只认抓到或跑掉那一次，不能用旁边另一只的。"""
    if s.get("farm") and end.get("how") in ("caught", "gone") and end.get("code"):
        s["species"] = end["code"]


def only_a_way(s, how):
    """没人去看过、软件也说不出它在哪，从头到尾只在小地图边上露过方向（或者只有一百米开外的浮标）：可能在几百米外，不能算这一处刷出来的。
    近处看准过的、头上写着 SPECIAL 的、投过卡的照记。退回：一律返回假。"""
    return how == "left" and bool(s.get("brink") and (s.get("guess") or not s.get("place"))) and not s.get("rough") and not s.get("used")


@_hook
def resolved(loop, s, how):
    if not s.get("farm") or how not in REAL or s["old"] or loop._left_before(s) or only_a_way(s, how):
        return
    if how == "gone" and not (s["used"] or s["here"]):
        return
    if how == "left" and (s.get("faint") or not (s.get("seen") or s["here"])):         # 从头到尾没看清过，他也没去看：说不准有没有
        return
    gap, spot = loop._beside(s)
    if gap > NEAR or spot.key in loop.run.get("out", ()) or any(dist(p[:2], s["place"]) < gap for p in loop.plan.others):
        return
    family = family_of(_members(loop, spot), s.get("species"))
    if family and family not in _wanted(loop):              # 混在一起、单子上没有的那一种：没数过它打了几只
        return
    run, bout, when, share, mark = s["farm"]
    target = s.get("target") or ""
    mark = mark or _mark(loop.port, s) or (target if ":" not in target else "")
    e = Entry(_path(loop.port), _date(when), run, bout, spot.key, share, mark, s["old"] is False)
    with _lock:
        stood = _which(loop, _day(_load(e.path), e.day), e.day, spot.key, when, kill=False)
        note_special(e, family, s["kind"], stood, how)
