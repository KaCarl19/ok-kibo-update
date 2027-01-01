"""外服没人试过的功能：先只做一个，这一样就到这里，等他说做对了没有。每按一下以前「这会儿为什么不能做」也在这里答。约定见 docs/spec/servers.md「动手」。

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
from src.kibo.servers import CHEST, CN, EGG, HUNT, JA, NAMES, TW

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
    """他点的「做对了」「没做对」。只有界面叫。那个服没有等着他答的，不写。存不下来往外抛 OSError。
    反复打奇波的一圈没打完就停了的，说做对了也不放开：那一条去掉，再试一圈。"""
    consent._only_the_interface()
    if pending(lang, job):
        if ok and job == HUNT and _row(lang, job).get("whole") is not True:
            return _write(f"{lang}:{job}", None)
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


def halfway(lang, job):
    """等着他答的那一回，是半路停的：说做对了也还要再试一圈。"""
    return job == HUNT and pending(lang, job) and _row(lang, job).get("whole") is not True


def whole(task, job):
    """先试的那一圈真打完了。没有这一笔的，他说做对了也要再试一圈（answer）。存不下来的照没打完算。"""
    lang = real(task)
    if using(task, lang, job) and (row := _row(lang, job)):
        try:
            _write(f"{lang}:{job}", {**row, "whole": True})
        except OSError:
            return


def using(task, lang, job):
    """手上这一个就是先试的那一个：同一个上面没反应的，还许再按一下。"""
    return (vars(task).get("_trial") or ())[:2] == (lang, job)


def real(task):
    """真玩的是哪个服：文件确凿是外服的听文件，不管他选了什么；别的就是按哪个服读字（_game_lang）。还没认出来是 None。
    开没开放、先试的那一个、按不按得下去都问它。怎么读字、怎么飞照 _game_lang，他强制按别的服跑的，两个不一样。"""
    lang, proof = vars(task).get("_game_lang"), vars(task).get("_server_proof")
    return proof.lang if lang and proof is not None and proof.sure and proof.lang in NAMES else lang


def foreign(task):
    """玩的是哪个外服，不是的空串。他选了国服、画面头几块字认岔成国服，游戏文件却说是外服的，也算：要动手的都照外服查。"""
    lang, proof = real(task), vars(task).get("_server_proof")
    return lang if lang in NAMES else proof.lang if proof is not None and proof.lang in NAMES else ""


def paid_in(task, job=""):
    """查要花钱的字照哪个外服，None 是两个服的都查。他选的和文件不是一个、画面上是另一个外服的文字，说不准会冒出哪一种，都查。简体的和国服那一份，照哪个都查。
    只认简体画面的（servers.READS）也都查：翻译补丁是别人做的，付费那几页剩着哪种文字说不准。"""
    lang = foreign(task)
    if (lang, job or vars(task).get("_job")) in servers.READS:
        return None
    return lang if vars(task).get("_game_lang") == lang and vars(task).get("_screen_lang") in (None, lang, CN) else None


def line(task):
    """日志开头那一行：玩的是哪个服、画面上是什么文字，各是怎么认出来的。玩家发来的包先看它。"""
    from src.kibo import game_locale
    lang, proof, chosen = real(task), vars(task).get("_server_proof"), game_version.chosen()
    by_file = f"游戏文件：{proof.why}{'' if proof.sure else '，说不准'}" if proof is not None and proof.lang else ""
    why = "，".join(filter(None, (by_file, f"设置里选的是{NAMES.get(chosen, '国服')}" if chosen else "", "" if by_file or chosen else "照画面认的"))) if lang else ""
    text = "和".join(servers.TEXTS[one] for one in game_locale.written(task))
    return f"玩的是哪个服：{NAMES.get(lang, '国服') + f'（{why}）' if lang else '还没认出来'}。画面上的文字：{text + '（照画面上的字数出来的）' if text else '还没认出来'}"


def shown(task, lang, job):
    """画面上是什么文字，给 servers.may 用。平常就是数票数出来的那个。
    确凿的日服，票数像繁体的就是日文：「報酬」「強化」、名字是汉字的玩家都算繁体票。
    只有画面是简体才动手的（servers.READS），要真读到几块国服才这么写的字，只翻了一半的也算，日文那几块自己认不出就不按；大世界里字少，凑不满几块的，一块日文都没有也算。认准过的这一趟不再改（keep_text）。"""
    seen = vars(task)
    screen, votes, proof = (seen.get(name) for name in ("_screen_lang", "_server_votes", "_server_proof"))
    if screen == TW and lang == JA and proof is not None and proof.sure and proof.lang == JA:
        screen = JA
    if CN not in servers.READS.get((lang, job), ()):
        return screen
    if votes is not None and seen.get("_plain_votes") is votes:
        return CN
    from src.kibo.game_locale import written
    if CN in (text := written(task)) or screen == CN and votes and JA not in votes.values():
        return CN
    return text[0] if text else None if screen == CN else screen


def keep_text(task, job):
    """认准了画面是简体的，这一趟不再改：打久了认岔的字越攒越多，半路说读不了，调低了的世界等级就调不回去。换了服、换了一趟的重新认（票是另一份）。
    why 是空串以后才叫。还没认出是哪个服、是什么文字的，不算。"""
    lang = real(task)
    if (lang, job) in servers.READS and shown(task, lang, job) == CN:
        task._plain_votes = vars(task).get("_server_votes")


def called(lang, job):
    """这一样给他看的叫法。只认得一种文字的写明白。日志、界面都用这一个，说的才一样。"""
    only = "、".join(servers.TEXTS[one] for one in servers.READS.get((lang, job), ()))
    return servers.JOBS[job] + (f"（游戏里的文字是{only}的才行）" if only else "")


def able(lang):
    """这个外服现在能做哪几样，和 gate 说的一致：写进日志。"""
    now, tried = ("、".join(called(lang, job) for job in servers.JOBS if servers.gate(lang, job) == gate) for gate in (servers.OPEN, servers.TRY))
    return f"这个服现在能做的：{now}{f'；{tried}，每样头一回都先试一个，你说做对了才接着做' if tried else ''}。"


def why(task, job):
    """这会儿为什么不能做这件事，能做是空串。国服的规矩不归这里管；还没认出是哪个服的也是空串，照旧往下走，要按的时候再拦（_may_act）。"""
    seen = vars(task)
    lang, proof = seen.get("_game_lang"), seen.get("_server_proof") or servers.Proof(None, "", False)
    if lang is None or lang == CN and proof.lang not in NAMES:         # 文件像外服的，不确凿也算对不上
        return ""
    forced = proof.sure and game_version.forced(proof.lang)            # 强制只管读字和飞：能不能做照文件是哪个服，和没强制的一样
    settled, clash = servers.settle("" if forced else game_version.chosen(), proof, seen.get("_screen_lang"))
    lang, leaving = settled or lang, seen.get("_trial_ending") == job
    if clash:                                                           # 说清楚去哪改：只写哪里对不上，玩家点了四次都不知道怎么办（12-31）
        return clash + ("。请到「设置」里「是哪个服」选你正在玩的那个服，再点开始" if "你选的是" in clash else "" if proof.lang == servers.KO else "。跑图照旧能用")
    if stop := servers.may(lang, job, agreed=leaving or agreed(lang, job), screen=shown(task, lang, job)):
        if servers.gate(lang, job) == servers.TRY and not servers.may(lang, job, agreed=True, screen=shown(task, lang, job)):          # 只差他点头
            return stop + "。请再点一次开始，会先说清楚要做什么、问你同不同意"
        return stop + (f"（你选了照{NAMES.get(forced, '国服')}跑，那只管认字和飞；{servers.JOBS.get(job, '这一样')}能不能做，看的是游戏文件是哪个服）" if forced and servers.gate(lang, job) == servers.SHUT else "")
    if not leaving and not consent.given(*FIRST[job]):
        return f"你收回了「{servers.JOBS[HUNT] if job == HUNT else FIRST[job][1]}」的同意"          # 点头存的还是老名字，给他看的是界面上的叫法
    if left(lang, job) == 0 and not using(task, lang, job):
        return WRONG if wrong(lang, job) else f"{NAMES[lang]}先试的那一个做过了，你还没说做对没有，先不接着做。请到「{'反复打奇波' if job == HUNT else '每天刷新'}」那一页说一声"
    return ""


def ending(task, job):
    """外服做到一半，他收回了点头没有。收回了的记在任务上：why 不再拿点头拦着，不然调低了的世界等级调不回去。
    别的一下都不许再做，由叫的人马上停（反复打奇波，hunt_hands.run）。国服不归这里管。
    「没人试过」的那一条，只有还在先试的才要（servers.may 也是这样）：门开着以后没人再问他，照要的话，没点过的人一开跑就停。"""
    lang = real(task)
    if lang in NAMES and not (consent.given(*FIRST[job]) and (agreed(lang, job) or servers.gate(lang, job) != servers.TRY)):
        task._trial_ending = job
    return vars(task).get("_trial_ending") == job


def rest(task, job, done=False):
    """一处弄完了叫一次，不是空串这一样就到这里，那句话是为什么。只停这一样，别的照做（over）。done：今天本来就没有的，不算没弄成。"""
    lang = real(task)
    if lang not in NAMES or left(lang, job) is None:
        return ""
    ended = vars(task).setdefault("_trial_over", {})
    if using(task, lang, job):
        task._trial, ended[job] = None, True
        if job == HUNT:                                                  # 一趟只做这一样，问的地方也不在「每天刷新」
            return f"{NAMES[lang]}的反复打奇波先试过一回了。请看看刚才有没有乱点别的，再到「反复打奇波」点一下开始，先答做对了没有"
        return f"{NAMES[lang]}先试的 {UNIT[job]}做完了，这一样先到这里，别的照做。都做完了再请你看看做对了没有"
    missed = vars(task).setdefault("_trial_missed", {})                  # 各数各的：两样夹着做，不能把蛋的没弄成算到宝箱头上
    missed[job] = missed.get(job, 0) + (not done)
    if missed[job] < MISSES:
        return ""
    ended[job] = False
    what = FIRST[job][1]                                                 # 写明是哪一样：别的还在做，这句话还会写进最后那句总结里
    return f"{what}连着 {MISSES} 处都没做成，先不{what}了。{what}一下都没按，不算试过，可以再来一次"


def over(task, job):
    """这一样这一趟到头了：先试的那一个用掉了，或者连着几处都没做成。换了图也不再去。
    按过以后出了岔子、没走到 rest 的也算用掉了：手上那一个要是还挂着，下一张图上的会当成同一个，又按一次。"""
    if (vars(task).get("_trial") or ("", ""))[1] == job:
        rest(task, job)
    return job in vars(task).get("_trial_over", {})


def tried(task, job):
    """这一趟里先试过一个了。"""
    return vars(task).get("_trial_over", {}).get(job) is True


def asks(task):
    """接在总结后面：这一趟先试过哪几样，请他去说做对了没有。没有的是空串。
    挂机单子里每做完一样都会弹这一句，后面还有没做的，那时候「每天刷新」不问：所以写「都忙完以后」。"""
    units = [UNIT[job] for job in (EGG, CHEST) if over(task, job) and tried(task, job)]
    return f"{NAMES.get(real(task), '这个服')}先试的 {'、'.join(units)}做完了，请看看做对了没有。软件都忙完以后，到「每天刷新」说一声。" if units else ""
