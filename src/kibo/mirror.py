"""从 Mirror酱 更新。它是收费的下载站：用户自己去它的网站买 CDK，填在「设置」的「更新和关于」里。约定见 docs/spec/ui-settings.md。

没填的人什么都不变，更新照旧从 GitHub 免费下。填了的分两种：
- 便携版：更新程序（pyappify）本来就会从 Mirror酱 下，缺的只是 CDK。arm() 让它来这里拿，并且排到 GitHub 前面；下不动时它自己换回 GitHub。
- 安装版：更新归启动器管，启动器只认 GitHub。arm() 换掉查新版、换新版那两下：先问 Mirror酱，下包、换文件都在 mirror_git.py，不成再请启动器。
- 找不到版本库的（开发环境）：替用户问一次最新的是几，拿到安装程序的下载地址，交给浏览器去下。

CDK 只存在 Windows 凭据管理器里，也不放进环境变量：那样从软件里开的游戏、浏览器都会带着一份。它和下载地址都写在网址上，所以网址不进日志，也不进报错的话。
带着 CDK 问，有新版时就算用掉当天的一次：只有保存、下载时才带。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import json
import logging
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request

from src.kibo import mirror_git, secret_store

logger = logging.getLogger(__name__)
API = "https://mirrorchyan.com/api/resources/ok-kibo/latest"
SITE = "https://mirrorchyan.com/zh/projects?rid=ok-kibo&source=ok-kibo"
NAME = "mirrorchyan/cdk"
SOURCE = "PYAPPIFY_UPDATE_SOURCE"       # pyappify.package_update 认的名字：先从哪里下
WAIT_S, GITHUB_S, LAUNCHER_S = 15., 20., 40.
PACKAGE, GIT, SETUP, NONE = "package", "git", "setup", "none"       # 这一份怎么从 Mirror酱 更新：更新程序自己下包；安装版，换版本库；下安装程序盖着装；用不上
_looking = threading.local()            # 这个线程正在查最新的是几，用不着 CDK
# 业务代码 → (给用户看的话, CDK 还留不留)。出处：MirrorChyan/docs 的 ErrorCode.md
WHY = {7001: ("这个 CDK 过期了，去 Mirror酱 续上，或者换一个。", False), 7002: ("CDK 不对，回 Mirror酱 再复制一次。", False),
       7003: ("这个 CDK 今天的下载次数用完了，明天再来。", True), 7004: ("这个 CDK 不能用来下这个软件，换一个。", False),
       7005: ("这个 CDK 被停用了，去问 Mirror酱 的客服。", False), 8001: ("Mirror酱 上还没有能下的，过一阵再来。", True),
       8009: ("这是测试用的 CDK，下不了东西。", False)}


@dataclass(frozen=True)
class Answer:
    good: bool                              # CDK 认了，也问到了
    text: str = ""                          # 没成的缘故，能直接给用户看
    keep: bool = True                       # 这个 CDK 留不留：明说不能用的才不留，网不通不能怪它
    version: str = ""                       # 上面最新的是几，带 v
    newer: bool = False                     # 比现在这一版新
    until: float | None = None              # CDK 用到什么时候
    url: str = field(default="", repr=False)        # 下载地址，过一会儿就失效；不许进日志
    sha256: str = ""                        # 那个包的校验值


def tidy(text) -> str:
    """贴进来的 CDK 去掉头尾空白。不像的抛 ValueError，话能直接给用户看。"""
    text = str(text).strip()
    if not text:
        raise ValueError("先贴上 CDK。")
    if not re.fullmatch(r"[!-~]{6,200}", text):
        raise ValueError("这不像 CDK：里面有空格、中文，或者长短不对。只复制那一串，再贴一次。")
    return text


@lru_cache(maxsize=1)
def way() -> str:
    """这一份怎么从 Mirror酱 更新。界面每一拍都来问，要读的那份清单有 2 MB；软件开着的时候它不会变，只看一次。
    老的 Global 便携版只认 GitHub，安装程序也盖不到便携版：下了会另装一份空的，用户以为记录丢了。"""
    try:
        from pyappify import package_update, updates
        if updates.uses_launcher() or not package_update.is_package_install():
            return GIT if mirror_git.home() else SETUP
        return PACKAGE if "mirrorchyan" in package_update.get_update_sources()["sources"] else NONE
    except Exception as error:
        logger.warning("看不出更新归谁管：%s", type(error).__name__)
        return NONE


def in_app() -> bool:
    """安装版，填了 CDK：换新版不用请启动器，软件会自己重开。"""
    return way() == GIT and secret_store.load(NAME) is not None


def arm() -> bool:
    """存着 CDK 的，交给 pyappify 用。打开软件时、存好以后各叫一次。返回有没有 CDK。"""
    if secret_store.load(NAME) is None:
        os.environ.pop(SOURCE, None)
        return False
    try:
        import pyappify
        from pyappify import package_update
        for place, name, make in ((pyappify, "get_version_list", _git_look), (pyappify, "update_to_version", _git_update)) if way() == GIT else \
                ((package_update, "_cdk", _with_cdk), (package_update, "get_version_list", _with_github)):
            usual = getattr(place, name)
            if not getattr(usual, "kibo", False):
                ours = make(usual)
                ours.kibo = True
                setattr(place, name, ours)
    except Exception as error:
        logger.warning("更新程序接不上 Mirror酱：%s", type(error).__name__)
        return False
    os.environ[SOURCE] = "mirrorchyan"
    return True


def _with_cdk(usual):
    """pyappify 只从 _cdk 这一处拿 CDK，下载时才给它。"""
    def cdk(app_dir):
        return "" if getattr(_looking, "on", False) else secret_store.load(NAME) or usual(app_dir)
    return cdk


def _with_github(usual):
    """pyappify 查新版只信头一个答得上来的。Mirror酱 排在前面，它还没传到新版时就会说已经是最新的：这时再问一次 GitHub。"""
    def look(*args, **kwargs):
        if os.environ.get(SOURCE) != "mirrorchyan":
            return usual(*args, **kwargs)
        _looking.on = True
        try:
            found = usual(*args, **kwargs)
            if any(one.get("relation") == "newer" for one in found):
                return found
            os.environ.pop(SOURCE, None)
            try:
                return usual(*args, **{**kwargs, "timeout": GITHUB_S})
            except InterruptedError:
                raise
            except Exception as error:              # GitHub 连不上，就听 Mirror酱 的
                logger.warning("Mirror酱 上没有更新的，GitHub 又没问成：%s", type(error).__name__)
                return found
        finally:
            _looking.on = False
            arm()                                   # 次序放回去，下载时还是 Mirror酱 在前
    return look


def _listed(version: str) -> list:
    """不带 CDK 问 Mirror酱 最新的是几，写成 pyappify 那样的一张单子。"""
    from pyappify import package_update
    data = package_update._mirrorchyan_query({"rid": "ok-kibo", "os": "win"}, None, version, "", WAIT_S)
    notes = {data["version_name"]: package_update._note_lines(data.get("release_note"))}
    notes.setdefault(version, [])
    return package_update._entries(notes, version, 10)


def _git_look(usual):
    """安装版查新版：先问 Mirror酱，有更新的就不再请启动器去问 GitHub。启动器查一次会把新版整个取回来，连不上时要等两分钟。"""
    def get_version_list(*args, **kwargs):
        if not in_app():
            return usual(*args, **kwargs)
        found = None
        try:
            found = _listed(mirror_git.now(mirror_git.home()))
            if any(one["relation"] == "newer" for one in found):
                return found
        except Exception as error:
            logger.warning("查新版，Mirror酱 没答上来：%s", type(error).__name__)
        try:
            return usual(*args, **{**kwargs, **({"timeout": LAUNCHER_S} if found else {})})
        except InterruptedError:
            raise
        except Exception as error:
            if found is None:
                raise
            logger.warning("Mirror酱 上没有更新的，GitHub 又没问成：%s", type(error).__name__)
            return found
    return get_version_list


def _git_update(usual):
    """安装版换新版：Mirror酱 那条路不成，说一声缘故，照旧请启动器从 GitHub 换。"""
    def update_to_version(version, **kwargs):
        if not in_app():
            return usual(version, **kwargs)

        def with_cdk(now):
            answer = ask(secret_store.load(NAME) or "", now, package=True)
            if not answer.good and not answer.keep:
                drop()
            return answer
        try:
            return mirror_git.update(version, with_cdk, kwargs.get("exit_event"))
        except mirror_git.NoRoom:
            raise                                       # 软件照常开着，他腾出地方再点
        except mirror_git.Failed as error:
            logger.warning("没从 Mirror酱 换成，改请启动器从 GitHub 换：%s", error)
            from src.kibo import launcher_version
            mirror_git.doing = f"{error}改从 GitHub 换" + ("：软件会先关掉，约一分钟换好，再在启动器里点「启动应用」。" if launcher_version.by_icon else "，好了以后软件会自己重开。")
        try:
            said = mirror_git.doing
            mirror_git.wait_idle(version, kwargs.get("exit_event"))        # 启动器是直接结束软件的
            mirror_git.doing = said
            return usual(version, **kwargs)
        finally:
            mirror_git.doing = ""
    return update_to_version


def keep(cdk: str) -> bool:
    return secret_store.save(NAME, cdk) and arm()


def drop() -> bool:
    gone = secret_store.delete(NAME)
    arm()
    return gone


def ask(cdk: str, now: str, *, package: bool, get=None) -> Answer:
    """带着 CDK 问一次最新的是几。now 是现在这一版。package 真的问更新包，假的问安装程序。要等网，别在界面线程里叫。"""
    query = {"os": "win", "arch": "" if package else "x64", "channel": "stable", "user_agent": "ok-kibo", "current_version": now if package else "", "cdk": cdk}
    try:
        reply = (get or _get)(f"{API}?{urllib.parse.urlencode(query)}")
        code, data = reply["code"], reply.get("data") or {}
        if code != 0:
            text, stays = WHY.get(code, (f"Mirror酱 没答上来（代码 {int(code)}），过一会儿再试。", True))
            return Answer(False, text, stays)
        from pyappify.versions import is_greater_version
        version, until, url = str(data["version_name"]), data.get("cdk_expired_time"), str(data.get("url") or "")
        if urllib.parse.urlsplit(url).scheme != "https":            # 要交给系统去打开，软件又是管理员身份：别的一律不认
            url = ""
        return Answer(True, version=version, newer=bool(is_greater_version(version, now)), url=url, sha256=str(data.get("sha256") or ""),
                      until=float(until) if isinstance(until, (int, float)) and 1e9 < until < 1e10 else None)      # 毫秒的、「永不过期」的算不出日子
    except Exception as error:                      # 断网、超时、回的不是那种东西。错误里可能带着网址，只记是哪一类
        logger.warning("问 Mirror酱 没问成：%s", type(error).__name__)
        return Answer(False, "连不上 Mirror酱，看看网，过一会儿再试。")


def _get(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "ok-kibo"})
    try:
        with urllib.request.urlopen(request, timeout=WAIT_S) as reply:
            return json.loads(reply.read().decode("utf-8-sig"))
    except urllib.error.HTTPError as error:         # CDK 不对也走这里，缘故写在正文里
        return json.loads(error.read().decode("utf-8-sig"))
