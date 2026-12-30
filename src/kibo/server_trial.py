"""外服没人试过的功能：先只做一个，停下来问他做对了没有。每按一下以前「这会儿为什么不能做」也在这里答。约定见 docs/spec/servers.md「动手」。

记在 user_data/server_trial.json：{"zh-TW:egg": {"at": 几时, "version": 游戏的版本号, "app": 软件的版本, "tries": 1, "ok": 没答是 null，true，false}}。
任务只能记「用掉了」；做对了没有，只有界面上点了才写。读不出来的当没试过：没点过头的照样过不了 consent 那一关。
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
from threading import RLock

from src.kibo import consent, game_version, servers
from src.kibo.records import BEIJING
from src.kibo.servers import CHEST, CN, EGG, HUNT, NAMES

STORE = Path(__file__).resolve().parents[2] / "user_data" / "server_trial.json"
MISSES = 3                                              # 连着这么多处一下都没按成，就停
FIRST = {EGG: ("first_r2", "捡蛋"), CHEST: ("first_r2", "捡宝箱"), HUNT: ("first_r2", "打群落")}      # 这一样原来的点头，国服也要的那个
UNIT = {EGG: "1 个蛋", CHEST: "1 个箱子", HUNT: "1 圈"}
WRONG = "你说过上回没做对，这一样先关着，等软件更新了再试"
_lock = RLock()


def _app():
    from src.config import version
    return version


def _read():
    try:
        data = json.loads(STORE.read_text(encoding="utf-8"))
        return {who: row for who, row in data.items() if isinstance(row, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


def _write(who, row):
    with _lock:
        data = _read()
        if row:
            data[who] = row
        else:
            data.pop(who, None)
        STORE.parent.mkdir(parents=True, exist_ok=True)
        temp = STORE.with_name(STORE.name + ".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, STORE)


def _row(lang, job):
    """还算数的那一条，没有是空的。游戏换了我们没核对过的一版、说没做对以后软件更新过，都从头来。"""
    row = _read().get(f"{lang}:{job}", {})
    now = game_version.last_seen(lang=lang)
    if row and None not in (now, row.get("version")) and now != row["version"] and now not in game_version.CHECKED.get(lang, ()):
        return {}
    return {} if row.get("ok") is False and row.get("app") != _app() else row


def agreed(lang, job):
    """「这个服没人试过」点过头，还算数。说过没做对以后软件更新了、游戏换成没核对过的一版，以前那次不算，要重新问。"""
    return consent.given("new_server", f"{lang}:{job}") and (bool(_row(lang, job)) or f"{lang}:{job}" not in _read())


def renew(who):
    """他对「服:功能」重新点了头：作废的那条试过的记录去掉。只有界面叫。存不下来往外抛 OSError。"""
    consent._only_the_interface()
    if not _row(*who.split(":")) and who in _read():
        _write(who, None)


def left(lang, job):
    """这个服的这一样还许做几个：不限是 None（开着的、他说做对了的），没试过是 1，别的是 0。"""
    if (gate := servers.gate(lang, job)) != servers.TRY:
        return None if gate == servers.OPEN else 0
    row = _row(lang, job)
    return 1 if not row else None if row.get("ok") is True else 0


def pending(lang, job):
    """试过了，他还没说做对没有。"""
    return servers.gate(lang, job) == servers.TRY and (row := _row(lang, job)) != {} and row.get("ok") is None


def wrong(lang, job):
    """他说过没做对，还关着。"""
    return servers.gate(lang, job) == servers.TRY and _row(lang, job).get("ok") is False


def answer(lang, job, ok):
    """他点的「做对了」「没做对」。只有界面叫。那个服没有等着他答的，不写。存不下来往外抛 OSError。"""
    consent._only_the_interface()
    if pending(lang, job):
        _write(f"{lang}:{job}", {**_row(lang, job), "ok": bool(ok), "app": _app()})


# ---- 任务里用的 ----
def begin(task, lang, job):
    """真要按下去了：先记成用掉一个再按。记不下来的抛 OSError，那就不按。不限的什么都不记。"""
    if left(lang, job) == 1:
        _write(f"{lang}:{job}", {"at": f"{datetime.now(BEIJING):%Y-%m-%d %H:%M}", "version": game_version.last_seen(lang=lang), "app": _app(), "tries": 1, "ok": None})
        task._trial = lang, job, True                   # 第三样：刚刚才记的，没发出去还能收回来


def settle(task, sent):
    """那一下发出去没有。没发出去的不算用掉。"""
    if trial := vars(task).get("_trial"):
        if trial[2] and not sent:
            task._trial = None
            _write(f"{trial[0]}:{trial[1]}", None)
        elif trial[2]:
            task._trial = *trial[:2], False


def using(task, lang, job):
    """手上这一个就是先试的那一个：同一个上面没反应的，还许再按一下。"""
    return (vars(task).get("_trial") or ())[:2] == (lang, job)


def foreign(task):
    """玩的是哪个外服，不是的空串。他选了国服、画面头几块字认岔成国服，游戏文件却说是外服的，也算：要动手的都照外服查。"""
    lang, proof = vars(task).get("_game_lang"), vars(task).get("_server_proof")
    return lang if lang in NAMES else proof.lang if proof is not None and proof.lang in NAMES else ""


def why(task, job):
    """这会儿为什么不能做这件事，能做是空串。国服的规矩不归这里管；还没认出是哪个服的也是空串，照旧往下走，要按的时候再拦（_may_act）。"""
    seen = vars(task)
    lang, proof = seen.get("_game_lang"), seen.get("_server_proof") or servers.Proof(None, "", False)
    if lang is None or lang == CN and proof.lang not in NAMES:         # 文件像外服的，不确凿也算对不上
        return ""
    settled, clash = servers.settle(game_version.chosen(), proof, seen.get("_screen_lang"))
    lang = settled or lang
    if stop := clash or servers.may(lang, job, agreed=agreed(lang, job), screen=seen.get("_screen_lang")):
        return stop
    if not consent.given(*FIRST[job]):
        return f"你收回了「{FIRST[job][1]}」的同意"
    if left(lang, job) == 0 and not using(task, lang, job):
        return WRONG if wrong(lang, job) else f"{NAMES[lang]}先试的那一个做过了，你还没说做对没有，先不接着做"
    return ""


def rest(task, job, done=False):
    """一处弄完了叫一次，不是空串就停在这里，那句话给他看。done：今天本来就没有的，不算没弄成。"""
    lang = vars(task).get("_game_lang")
    if lang not in NAMES or left(lang, job) is None:
        return ""
    if using(task, lang, job):
        task._trial = None
        return f"{NAMES[lang]}先试的 {UNIT[job]}做完了，停在这里。请看看做对了没有，再到「每天刷新」告诉软件"
    task._trial_missed = vars(task).get("_trial_missed", 0) + (not done)
    if task._trial_missed < MISSES:
        return ""
    return f"连着 {MISSES} 处都没做成，先停下。一下都没按，不算试过，可以再来一次"
