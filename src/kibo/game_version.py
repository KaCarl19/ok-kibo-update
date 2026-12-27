"""本机游戏装的是哪个资源版本，和本机的真实地形数据包是不是同一版。

只看游戏目录里资源清单的文件名（00_<包>_<版本号>.bytes），不打开任何游戏文件；而且只在游戏没在运行的时候看：软件自己拉起游戏之前、
软件刚打开、发现游戏关了以后（game_launcher.py）。结果记在 user_data/game_version.json。游戏进去以后如果又下载了更新，要到关掉它才看得到。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

STORE = Path(__file__).resolve().parents[2] / "user_data" / "game_version.json"      # 只记国服的
CHOICE = STORE.with_name("game_server_choice.json")     # 他自己选的是哪个服。没有这份就是自动认
SERVER = STORE.with_name("game_server.json")            # 上回在画面上认出是哪个服、哪几个程序是外服的。一直是国服的不写
PACKAGE = "raw_streaming_package"      # 地形、碰撞、配置表都在这个包里
_NAME = re.compile(rf"^\d+_{PACKAGE}_(\d+)\.bytes$")
# 游戏小更新，地图没动：新版本号 → 我们的数据是照哪一版做的。逐个文件比过地形、碰撞、导航和配置表才许写进来
SAME = {36013498: 35614636}            # 2026-12-24 的更新


def installed(game_exe):
    """游戏目录里现在生效的资源版本号；看不出来返回 None。更新过的优先，没更新过就是安装时自带的。"""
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
    """拉起游戏前记下版本。出任何问题都不影响启动。"""
    try:
        version = installed(game_exe)
        if version is None:
            return None
        store = Path(store or STORE)
        store.parent.mkdir(parents=True, exist_ok=True)
        temp = store.with_name(store.name + ".tmp")
        temp.write_text(json.dumps({"version": version, "seen_at": round(time.time())}), encoding="utf-8")
        os.replace(temp, store)
        return version
    except Exception:
        return None


def _servers():
    try:
        data = json.loads(SERVER.read_text(encoding="utf-8"))
        return data["lang"], {str(one) for one in data["foreign"]}
    except (OSError, ValueError, KeyError, TypeError):
        return None, set()


def server():
    """是哪个服：他自己选的，没选就是上回在画面上认出来的。ja、zh-TW、zh-CN。没选、也没碰到过外服的是 None。"""
    return chosen() or _servers()[0]


def odd_digits():
    """现在玩的服，游戏里的数字是不是另一种字体。日服是圆体，拿国服的样子去认，速度 923 会读成 28：人明明在往上飞，被当成按了没动，
    到处传送，最后说坐骑不会飞（玩家 2026-12-27）。速度有日服自己的样板（speed_gauge）；蛋和特殊奇波离多远没有真画面可核，当看不清，不猜。
    繁中服的字和国服差不多，照旧。"""
    return server() == "ja"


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
        _chosen = (CHOICE, at), lang if lang in ("zh-CN", "ja", "zh-TW") else ""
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
    """这个程序在画面上认出过是外服的。台服的程序名可能和国服一样，光看名字分不开。"""
    return str(game_exe).lower() in _servers()[1]


def met(lang, game_exe=""):
    """在画面上认出了是哪个服。认错过、刚才把外服的版本号当成国服的记下了，一并去掉。出任何问题都不影响跑图。"""
    try:
        was, known = _servers()
        path, home = str(game_exe).lower(), lang == "zh-CN"
        same = Path(path).name == "azurpromilia.exe"        # 程序名和国服一样的才会记错。日服有自己的名字，这时拿到的多半是另外装着的国服
        now = known - {path} if home else known | {path} if lang == "zh-TW" and same else known
        if (lang, now) == (was, known) or home and was is None and not known:
            return
        SERVER.parent.mkdir(parents=True, exist_ok=True)
        temp = SERVER.with_name(SERVER.name + ".tmp")
        temp.write_text(json.dumps({"lang": lang, "foreign": sorted(now)}, ensure_ascii=False), encoding="utf-8")
        for left in (3, 2, 1, 0):           # 读数字的每一眼都要问是哪个服，正好在读的那一下换不了文件
            try:
                os.replace(temp, SERVER)
                break
            except PermissionError:
                if not left:
                    raise
                time.sleep(.02)
        if path in now - known:             # 记下来的那一条多半就是它的；国服另外装着的话，下一眼会补记
            STORE.unlink(missing_ok=True)
    except Exception:
        return


def same(version):
    """地图和哪一版一样，就当哪一版。资料、游戏两边都这样换算过再比，换新数据包时忘了清空也不会说错。"""
    return SAME.get(int(version), int(version))


def last_seen(store=None):
    """上次拉起游戏前看到的版本号；没看过返回 None。地图没动的小更新，当成我们数据的那一版。"""
    try:
        version = json.loads(Path(store or STORE).read_text(encoding="utf-8"))["version"]
        return same(version) if type(version) is int and version > 0 else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def outdated(package_version, store=None):
    """数据包和游戏对不上时返回游戏的版本号；对得上或没看过返回 None。"""
    seen = last_seen(store)
    try:
        return seen if seen is not None and seen != same(package_version) else None
    except (TypeError, ValueError):
        return None
