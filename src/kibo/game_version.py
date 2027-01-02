"""本机游戏装的是哪个资源版本，和本机的真实地形数据包是不是同一版。每个服各记各的，不同服的号不能比大小。

只看游戏目录里资源清单的文件名（国服 00_<包>_<版本号>.bytes，外服开头是 0release_），不打开任何游戏文件；而且只在游戏没在运行的时候看：软件自己拉起游戏之前、
软件刚打开、发现游戏关了以后（game_launcher.py）。结果记在 user_data/game_version.json。游戏进去以后如果又下载了更新，要到关掉它才看得到。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from src.kibo import servers
from src.kibo.servers import CN, JA, MADE, NAMES, PACKAGE, TW, manifest

STORE = Path(__file__).resolve().parents[2] / "user_data" / "game_version.json"      # 每个服上回看到的版本号
CHOICE = STORE.with_name("game_server_choice.json")     # 他自己选的是哪个服。没有这份就是自动认
SERVER = STORE.with_name("game_server.json")            # 上回在画面上认出是哪个服、哪几个程序是外服的。一直是国服的不写
_NAME = re.compile(rf"^\d+_{PACKAGE}_(\d+)\.bytes$")
# 游戏小更新，地图没动：新版本号 → 我们的数据是照哪一版做的。逐个文件比过地形、碰撞、导航和配置表才许写进来
SAME = {36013498: 35614636, 36293921: 35614636, 36930472: 35614636}  # 2026-12-24、12-29、12-31 的更新
# 每个服哪几版的地形、点位和我们的数据比过、是一样的。我们的数据换了一版，外服这几行要重新比
CHECKED = {CN: {*SAME, *SAME.values()}, JA: {36073714}, TW: {36053139}}


def installed(game_exe):
    """国服的游戏目录里现在生效的资源版本号；看不出来、是外服的返回 None。更新过的优先，没更新过就是安装时自带的。各服都要的用 manifest。"""
    folder = Path(game_exe).parent / (Path(game_exe).stem + "_Data")
    for place in (folder / ".res" / PACKAGE / "ManifestFiles", folder / "StreamingAssets" / ".res" / PACKAGE):
        try:
            found = [int(m[1]) for name in os.listdir(place) if (m := _NAME.match(name))]
        except OSError:
            continue
        if found:
            return max(found)
    return None


def note(game_exe, store=None):
    """拉起游戏前记下版本，记在它自己那个服下面。认不出是哪个服、文件夹里的名字和那个服对不上的不记。出任何问题都不影响启动。"""
    try:
        seen, lang = manifest(game_exe), servers.of_game(game_exe).lang
        if not (seen and lang) or (seen[0] == servers.FOREIGN) != (lang != CN) or lang == CN and foreign(game_exe):
            return None
        version, store = seen[1], Path(store or STORE)
        book, now = _seen(store), time.time()
        row = {"version": version, "seen_at": now}
        if lang == CN:
            from src.kibo.maintenance import JAN_UPDATE
            cut = JAN_UPDATE[0].timestamp()
            old = book.get(CN, {})
            before = old.get("before_update")
            before = before if type(before) is int else 0
            # 覆盖旧缓存前先保留维护前见过的最大号。旧版记录没有这一格。
            if isinstance(old.get("seen_at", 0), (int, float)) and old.get("seen_at", 0) < cut:
                before = max(before, old.get("version", 0))
            row["before_update"] = max(before, version if now < cut else 0)
        _keep(store, {**book, lang: row})
        return version
    except Exception:
        return None


def _keep(store, book):
    store.parent.mkdir(parents=True, exist_ok=True)
    temp = store.with_name(store.name + ".tmp")
    temp.write_text(json.dumps({"v": 2, "servers": book}), encoding="utf-8")
    os.replace(temp, store)


def _seen(store=None):
    """{服: {"version": 版本号, "seen_at": 几时}}。以前的文件里只有一个版本号，是国服的。"""
    try:
        data = json.loads(Path(store or STORE).read_text(encoding="utf-8"))
        book = data["servers"] if "servers" in data else {CN: data}
        return {lang: one for lang, one in book.items() if lang in (CN, *NAMES) and isinstance(one, dict) and type(one.get("version")) is int and one["version"] > 0}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _servers():
    try:
        data = json.loads(SERVER.read_text(encoding="utf-8"))
        return data["lang"], {str(one) for one in data["foreign"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None, set()


def abroad_at():
    """最近一次真的认出是外服，是什么时候（time.time）。没有过、没记下的是 0。"""
    try:
        return float(json.loads(SERVER.read_text(encoding="utf-8"))["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.


def server():
    """是哪个服：他自己选的，没选就是上回认出来的。zh-CN、zh-TW、ja。没选、也没碰到过外服的是 None。
    他强制按别的服跑的，还是上回认出来的那个：地形、点位、开放哪些功能都照游戏文件，不照他选的。"""
    seen = _servers()[0]
    return seen if seen and forced(seen) else chosen() or seen


def forced(lang):
    """开着的游戏文件是 lang，他选的是另一个服，还点过「我知道，就按我选的跑」：返回他选的那个，不是这样的是空串（主人 2026-12-30）。"""
    from src.kibo import consent
    return pick if (pick := chosen()) not in ("", lang) and consent.given("force_server", f"{pick}:{lang}") else ""


def clash():
    """(他选的服, 上回开着的游戏是哪个外服)，两个不一样的时候。一样、没选、没碰到过外服的是空的。界面照它给「就按我选的跑」。"""
    pick, seen = chosen(), _servers()[0]
    return (pick, seen) if pick and seen in MADE and pick != seen else ()


def chosen():
    """他在设置里选的是哪个服，自动认的是空串。每认一回字都要问，所以只看文件变没变，没变就用上次读的（主人 2026-12-25：允许玩家自己换）。"""
    global _chosen
    try:
        at = CHOICE.stat().st_mtime_ns
    except OSError:
        _chosen = None, ""      # 文件没了，上回读的也不算数：同一瞬间再冒出来一份，文件时间会一样
        return ""
    if _chosen[0] != (CHOICE, at):
        try:
            lang = json.loads(CHOICE.read_text(encoding="utf-8"))["lang"]
        except (OSError, ValueError, KeyError, TypeError):
            lang = ""
        _chosen = (CHOICE, at), lang if lang in (CN, *MADE) else ""
    return _chosen[1]


_chosen = None, ""


def choose(lang):
    """lang 空的是自动认。换过以后，上回认出来的不算数：自动认的从头认，不然他改回自动，写着的还是认错的那个。写不进去往外抛 OSError。"""
    global _chosen
    SERVER.unlink(missing_ok=True)
    if not lang:
        return CHOICE.unlink(missing_ok=True)
    CHOICE.parent.mkdir(parents=True, exist_ok=True)
    temp = CHOICE.with_name(CHOICE.name + ".tmp")
    temp.write_text(json.dumps({"lang": lang}), encoding="utf-8")
    os.replace(temp, CHOICE)
    _chosen = None, ""          # 一瞬间换两次，文件时间会一样，光看时间分不出来


def foreign(game_exe):
    """这个程序在画面上认出过是外服的。台服的程序名和国服一样，光看名字分不开。"""
    return str(game_exe).lower() in _servers()[1]


def met(lang, game_exe=""):
    """在画面上认出了是哪个服。认错过、刚才把外服的版本号当成国服的记下了，一并去掉。韩服软件没有做，不记。出任何问题都不影响跑图。"""
    if lang not in (CN, *MADE):
        return
    try:
        was, known = _servers()
        path, home = str(game_exe).lower(), lang == CN
        same = Path(path).name == servers.EXE        # 程序名和国服一样的才会记错。日服有自己的名字，这时拿到的多半是另外装着的国服
        now = known - {path} if home else known | {path} if lang == TW and same else known
        at = abroad_at() if home else round(time.time())        # 大家的统计要问：在外服的那天不传
        if (lang, now) == (was, known) and at - abroad_at() < 60 or home and was is None and not known:
            return
        _mark(lang, now, at, text(lang))
        if path in now - known and CN in (book := _seen()):         # 国服那一条多半就是照它记的；国服另外装着的话，下一眼会补记
            del book[CN]
            _keep(STORE, book)
    except Exception:
        return


def _mark(lang, foreign, at, text=()):
    SERVER.parent.mkdir(parents=True, exist_ok=True)
    temp = SERVER.with_name(SERVER.name + ".tmp")
    temp.write_text(json.dumps({"lang": lang, "foreign": sorted(foreign), "at": at} | ({"text": list(text)} if text else {}), ensure_ascii=False), encoding="utf-8")
    os.replace(temp, SERVER)


def text(lang):
    """上回在这个外服的画面上看到的是什么文字（game_locale.written），没记过的是 ()。界面没有画面可看，照它写设置的名字。"""
    try:
        data = json.loads(SERVER.read_text(encoding="utf-8"))
        return tuple(one for one in data["text"] if one in (CN, *MADE)) if data["lang"] == lang else ()
    except (OSError, ValueError, KeyError, TypeError):
        return ()


def note_text(lang, seen):
    """记下这个外服的画面上是什么文字，和上回一样的不写。出任何问题都不影响跑图。"""
    try:
        was, known = _servers()
        if was == lang and seen and tuple(seen) != text(lang):
            _mark(lang, known, abroad_at(), seen)
    except Exception:
        return


def same(version):
    """地图和哪一版一样，就当哪一版。资料、游戏两边都这样换算过再比，换新数据包时忘了清空也不会说错。"""
    return SAME.get(int(version), int(version))


def last_seen(store=None, lang=CN):
    """上次拉起游戏前看到的版本号；没看过返回 None。国服地图没动的小更新，当成我们数据的那一版；外服给的就是它自己的号。"""
    version = _seen(store).get(lang, {}).get("version")
    return same(version) if lang == CN and version is not None else version


def ground(lang, store=None):
    """这个服现在这一版的地形核对过没有："same" 和我们的数据一样，"unknown" 没核对过、没看过、认不出是哪个服。外服只分这两种，不说新旧。"""
    return "same" if _seen(store).get(lang, {}).get("version") in CHECKED.get(lang, ()) else "unknown"


def outdated(package_version, store=None):
    """数据包和国服的游戏对不上时返回游戏的版本号；对得上或没看过返回 None。外服看 ground。"""
    seen = last_seen(store)
    try:
        return seen if seen is not None and seen != same(package_version) else None
    except (TypeError, ValueError):
        return None
