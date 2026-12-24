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

STORE = Path(__file__).resolve().parents[2] / "user_data" / "game_version.json"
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
