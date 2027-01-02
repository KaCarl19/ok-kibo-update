"""每个服、每个资源版本只问一次。原有的用卡清单、风险勾选、第一次同意仍然都要过。"""
import json
from datetime import datetime
from threading import RLock
from time import time

from src.kibo import game_version, maintenance
from src.kibo.json_file import replace_json

FILE = game_version.STORE.with_name("checked_by_player.json")
UPDATED_AT = maintenance.JAN_UPDATE[0].timestamp()
# 1.3.1 发布时已核对过的最大国服旧号。另叠加每台电脑在维护前见过的最大号。
OLD_CN = 36930472
RISKY = frozenset(("catch", "farm", "lock"))
_session = set()
_closed_at = {}
_epoch = 0
_unsaved = set()
_lock = RLock()


def current():
    # 不用 last_seen：那是合并地形相同的小版本以后的数。
    lang = game_version.server() or game_version.CN
    seen = game_version._seen().get(lang, {})
    number, stamp = seen.get("version"), seen.get("seen_at")
    with _lock:
        period = _period(lang)
        before = seen.get("before_update")
        preloaded = period[1] and type(before) is int and number is not None and number <= before
        if period[1]:
            # 进游戏才更新的，关游戏前可能还写着旧号。预下载的大号也要维护后重读、重新确认。
            if type(stamp) not in (int, float) or not stamp >= UPDATED_AT or not number or number <= OLD_CN:
                return lang, None
            if period not in _session and number not in game_version.CHECKED[lang]:
                known = _unsaved | _read()
                if f"{lang}:after:{number}" not in known and (preloaded or f"{lang}:{number}" in known):
                    return lang, None
        if lang in _closed_at and (type(stamp) not in (int, float) or not stamp >= _closed_at[lang]):
            return lang, None
        if number is not None and period in _session:
            # 无法区分预下载和维护前的小更新。这个号记住，第一次读到更大的号再用掉答复。
            if not preloaded:
                _session.remove(period)
            elif _key(lang, number) in _unsaved or _key(lang, number) in _read():
                return lang, number
            if not _record(lang, number):
                _unsaved.add(_key(lang, number))
        return lang, number


def foreign_start(since=None):
    """先开游戏的，之前的号不作数。软件一直开着的也要有最近一两次轮询的读数。"""
    with _lock:
        for lang in (game_version.JA, game_version.TW):
            _closed_at[lang] = max(_closed_at.get(lang, 0), time() if since is None else since)


def game_closed(at=None, *, read=True, initial=False):
    """最后一次读号仍属刚结束的这一趟。国服维护后专为更新而关闭，读到旧号的还等新号。"""
    global _epoch
    with _lock:
        foreign_start(at)
        keep = set()
        if read and _session:
            lang, number = current()
            if (lang, True) in _session:
                old = game_version._seen().get(lang, {}).get("version")
                if number is not None or type(old) is int and old <= OLD_CN:
                    keep.add((lang, True))
        if initial:                             # 刚启动就看到没开游戏，不是又关了一次
            return
        _epoch += 1
        _session.intersection_update(keep)
        _unsaved.clear()


def _read():
    try:
        rows = json.loads(FILE.read_text(encoding="utf-8"))
        if isinstance(rows, list):
            return {s for s in rows if isinstance(s, str)}
    except (OSError, ValueError, RecursionError):
        pass
    return set()


def _period(lang):
    return lang, lang == game_version.CN and time() >= UPDATED_AT


def _saved_period(period):
    # 同一趟可以过夜，只有自救重开带回来的答复才核对日期。沿用旧存档的三格。
    return [*period, datetime.fromtimestamp(time(), maintenance.BEIJING).date().isoformat()]


def _key(lang, number):
    # 旧的国服确认只适用于维护前。同一个旧号刚才重新读过也不能带到新版本。
    return f"{lang}:after:{number}" if lang == game_version.CN and time() >= UPDATED_AT else f"{lang}:{number}"


def pending():
    """只带上还没读出版本号的那一次点头。仅供整套自救重开。"""
    with _lock:
        period = _period(game_version.server() or game_version.CN)
        if period in _session:
            return {"period": _saved_period(period), "read_after": _closed_at.get(period[0], 0)}
        return None


def resume_pending(saved):
    with _lock:
        period = _period(game_version.server() or game_version.CN)
        if not isinstance(saved, dict):
            return
        stamp = saved.get("read_after")
        if saved.get("period") == _saved_period(period) and saved["period"][1] is period[1] and type(stamp) in (int, float):
            if period[0] in (game_version.JA, game_version.TW):
                _closed_at[period[0]] = max(_closed_at.get(period[0], 0), stamp)
            _session.add(period)
            current()                           # 重开时已经读到了，就只记给它


def agreed(version):
    lang, number = version
    with _lock:
        if number is None:
            return _period(lang) in _session
        key = _key(lang, number)
        return key in _unsaved or number in game_version.CHECKED.get(lang, ()) or key in _read()


def _record(lang, number):
    try:
        FILE.parent.mkdir(parents=True, exist_ok=True)
        replace_json(FILE, sorted(_read() | {_key(lang, number)}))
        return True
    except OSError:
        return False


def question(lang):
    with _lock:
        return _epoch, _period(lang)


def remember(version, asked):
    """只记刚才他看到的那一版。看不清版本号时只给这一次游戏用。"""
    lang, number = version
    with _lock:
        if asked != question(lang) or version != current():
            return False
        if number is None:
            _session.add(_period(lang))
            current()                           # 已重读的预下载版本，现在就记给它
            return True
        if not _record(lang, number):
            _unsaved.add(_key(lang, number))
        return True


def allowed(*features):
    from src.kibo import pause_notice
    return not pause_notice.blocked(*features) and (not RISKY.intersection(features) or agreed(current()))


def for_server(words, lang=None):
    """外服的提示说清楚是哪个服，避免认错了服还让他点头。"""
    name = game_version.NAMES.get(lang or game_version.server())
    return f"{name}　{words}" if name else words


def waiting(*features):
    """排队、打开游戏以后重新看，不在任务线程弹框。"""
    from src.kibo import pause_notice
    from src.ui.texts import t
    if pause_notice.blocked(*features):
        return t("guard11.paused")
    if RISKY.intersection(features) and not agreed(version := current()):
        return for_server(t("guard11.wait"), version[0])
    return ""


def route(primary, day=None, eggs_after=False):
    """每一趟碰到的项目。单独飞到一个地方不算跑图。"""
    jobs = [primary] if primary else []
    if day:
        if day.egg:
            jobs.append("eggs")
        if day.chest:
            jobs.append("chests")
    elif primary == "run" and eggs_after:
        jobs.append("eggs")
    return tuple(dict.fromkeys(jobs))
