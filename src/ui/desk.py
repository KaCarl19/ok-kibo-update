"""后台桌面弄到哪一步了。只从框架那一页上读现成的，不登录、不启动，也不碰游戏。

登录没进去是为什么，照 Windows 给的代码说（FAILS、why_not）。代码的意思是微软写的（IMsTscAxEvents::OnDisconnected）。
每个代码怎么办只写一份，就是帮助页「后台桌面登录失败」那几行（texts 的 trouble.login），这里照抄，说明书的表由测试看着。

读出来的 Desk 放进 ui_state.Facts，首页那几步和「后台桌面」页顶上那一块照着它说同一份话（ui_state.desk_steps、desk_page）。
"""
from __future__ import annotations

from dataclasses import dataclass
import time

from src.kibo import child_apps, child_logon, helpers_alive
from src.ui.texts import TEXTS, t

SLOW_S = 25.                       # 平常十几秒就登录好、助手也进去了。过了这么久还没有，才说停在哪一步
KINDS = "password", "blank", "locked", "net", "expired", "off", "asked"  # 帮助页 trouble.login.1 到 .7，一行一种。asked 是本机自己断开的（代码 1）：没给密码、Windows 弹小窗来要，关掉了
# 断开的代码 → 哪一种。不在里面的，把代码写出来
FAILS = {int(code): kind for n, kind in enumerate(KINDS, 1) for code in t(f"trouble.login.{n}_at").split("、")}
LOOK_S = 5.                        # 自己的桌面上开没开着游戏，隔这么久再看一眼
APART_S = 10.                      # 选了在后台跑、里面没有游戏：隔这么久看一眼是不是开在自己的桌面上了


@dataclass(frozen=True)
class Desk:
    on: bool | None = None         # Windows 的那个功能开着没有，还没看是 None
    stage: str = ""                # 空的 没登录，going 正在登录，stuck 等了很久还没登录进去，late 登录好了、软件的助手没进去，unsure 等了很久、说不准是哪一种，password 不带密码没进去，saved 拿存着的密码没进去，in 登录进去了
    code: int = 0                  # 没进去的时候 Windows 给的代码
    fresh: bool = False            # 那个功能是这次开机以后才打开的，重启一次多半就不问密码了
    live: bool = False             # 连着，或者正在连：这时候要看得到画面
    game: bool = False             # 里面的游戏开着
    look_only: bool = True         # 「仅查看」开着，鼠标点不进画面
    own: str = ""                  # 他自己的桌面上开着什么，里面因此开不了：game_launcher.HERE 里的代号
    helper: str = ""               # late、unsure 的时候，软件的助手：starting 正在再起一次，denied Windows 问要不要允许、他点了「否」，tried 起了两次都没成，空的 还没到那一步
    apart: bool = False            # 游戏只开在他自己的桌面上，里面没有
    refused: str = ""              # 想打开那个功能、没开成：admin 要管理员身份，no Windows 不让
    barred: bool = False           # 这一次登录，Windows 不许在里面自己开要管理员身份的程序（child_logon.barred）。只有助手说得准的时候才是 True


class Here:
    """自己的桌面上开没开着游戏。看一眼要数一遍所有程序，由外壳在后台看，看完记在这里。"""
    own, at, apart = "", float("-inf"), False


HERE = Here()


def _now() -> float:
    return time.monotonic()


def look_here(manager) -> str:
    """看一眼自己的桌面，后台线程里叫。没找到游戏装在哪、WeGame 版，照样看名字。"""
    from src.kibo.game_launcher import LaunchPaused, game_path, on_own_desktop
    try:
        game = game_path(manager)
    except LaunchPaused:
        game = None
    return on_own_desktop(game)


def signed(tab) -> bool | None:
    """这一次连接，人登录进去没有。说不准是 None。Windows 怎么说由 ok_patches 每两秒记一次。"""
    if tab.view.is_connected is not True:                       # 还没连上，肯定没登录进去
        return False
    kept = getattr(tab, "_kibo_user", None)
    return child_apps.signed_in(kept[1] if kept and kept[0] == getattr(tab, "_launch_generation", 0) else None, getattr(tab, "_logged_in", False) is True)


def stage_of(tab) -> tuple:
    """(停在哪一步, 里面的游戏开着没有)，写法见 Desk。"""
    if not isinstance(getattr(tab, "_status", None), dict):
        return "", None
    linked, starting = tab.view.is_connected is True, getattr(tab, "_starting", False) is True
    game = _game(tab)
    if game is None and linked and (kept := getattr(tab, "_kibo_inside", None)) and kept[0] == getattr(tab, "_launch_generation", 0):
        game = kept[1]                                          # 助手断了一下，或者这一次没看成。人早就进去了，断着的话由 helpers_alive 说
    if game is not None:
        return "in", game
    if linked or starting:
        slow = _now() - getattr(tab, "_kibo_began", _now()) >= SLOW_S
        return "going" if not slow else {True: "late", False: "stuck", None: "unsure"}[signed(tab)], None
    return getattr(tab, "_kibo_signin", ""), None


def cure(kind: str) -> str:
    """这一种怎么办，抄帮助页那一行。那边叫人先去把存着的密码忘掉，这边的按钮自己会忘，不说两遍。"""
    key = f"trouble.login.{KINDS.index(kind) + 1}"
    return t(key).replace(t(f"{key}_forget"), "") if f"{key}_forget" in TEXTS else t(key)


def helper_of(stage: str) -> str:
    """登录进去了、或者说不准的时候，软件的助手起得怎样，写法见 Desk.helper。"""
    keeper = helpers_alive.KEEPER
    if stage not in ("late", "unsure"):
        return ""
    return "starting" if keeper.starting else "denied" if keeper.denied else "tried" if keeper.failed else ""


def halfway(stage: str, helper: str, here: bool) -> str:
    """连上了、还没弄完：停在哪、怎么办。here：人就在「后台桌面」页上。登录好了，只在 late 的时候说。"""
    if helper == "starting":
        return t("child.helper_again" if stage == "late" else "child.helper_starting")
    name = "_".join(filter(None, ("child.login", stage, helper, "here" if here else "")))
    return t(name) + (t(f"child.helper_{child_logon.account() or 'admin'}") if (stage, helper) == ("late", "tried") else "")


def read(tab) -> Desk:
    """tab 是框架的 ChildSessionTab。没有这一页、不是真的那一页，当作什么都不知道。"""
    status = getattr(tab, "_status", None)
    if not isinstance(status, dict):
        return Desk(refused=child_apps.refused, apart=HERE.apart)
    on, (stage, game) = status.get("enabled"), stage_of(tab)
    return Desk(on, stage, getattr(tab, "_kibo_code", 0) if stage in ("password", "saved") else 0, child_apps.just_opened() and not status.get("saved_user"),
                tab.view.is_connected is True or getattr(tab, "_starting", False) is True, bool(game), tab.view_only_switch.isChecked(), HERE.own, helper_of(stage), HERE.apart, "" if on else child_apps.refused,
                stage == "in" and (status.get("agent") or {}).get("barred") is True)


def kind_of(d: Desk) -> str:
    """登录没进去是哪一种。没有代码的当作要密码。"""
    return FAILS.get(d.code, "other") if d.code else "password"


def why_not(d: Desk, away: bool = False) -> tuple:
    """登录没进去：(说什么、怎么办, 按钮上写什么, 按了做什么, 带什么)。away：那个按钮不在眼前，要先去「后台桌面」页。"""
    kind, saved, at = kind_of(d), d.stage == "saved", t("child.fail_at") if away else ""
    if kind in ("password", "other") or kind == "expired" and saved or kind == "asked" and not saved:            # 改过密码，存着的那个就不对了
        go = t("child.password_again" if saved else "child.password_go"), "desk_password", None
    elif kind in ("blank", "locked"):                                           # 再拿存着的那个去试，只会锁得更久
        go = (t("child.fail_blank_go"), "desk_login", "blank") if saved else (t("child.login_go"), "desk_login", None)
    else:
        go = t("child.fail_go"), "desk_login", None
    if not d.code:
        return t("child.fail_fresh" if d.fresh else f"child.login_{'saved' if saved else 'password'}"), *go
    if kind == "other" or kind == "password" and d.fresh:
        words = t("child.fail_other" if kind == "other" else "child.fail_fresh")
    else:
        forgets = saved and (go[1] == "desk_password" or go[2] == "blank")      # 这两种按钮自己就会先忘掉存着的
        words = f"{cure(kind)}。" + t("child.fail_forget" if forgets else "child.fail_press" if kind == "password" or kind == "asked" and not saved else "child.fail_then", at=at, go=go[0])
    return t("child.fail_code", code=d.code) + words, *go


def turned_away(tab) -> str:
    """登录没进去的那一句，给点了开始、正在等后台桌面的那条线说。没有这回事、又去登录了的是空的。只读现成的值，不碰界面。"""
    stage, code = getattr(tab, "_kibo_signin", ""), getattr(tab, "_kibo_code", 0)
    if stage not in ("password", "saved") or not code or getattr(tab, "_starting", False) is True or tab.view.is_connected is True:
        return ""
    return t("nav.child") + why_not(Desk(True, stage, code, child_apps.just_opened() and stage != "saved"), away=True)[0]


def _game(tab) -> bool | None:
    """助手这一次回了话的，里面的游戏开着没有；没回话是 None。上一次登录留下的那个助手不算。"""
    helper = tab._status.get("agent") or {}
    if tab.view.is_connected is not True or not helper or helper.get("session") != tab._status.get("session"):
        return None
    return bool(helper.get("exists"))


def remember(tab) -> None:
    """记下这一次连接里已经进去过、游戏开没开。框架每看完一眼叫一次（ok_patches）；断开、重新登录，_launch_generation 就换了，记着的自己作废。"""
    if (game := _game(tab)) is not None:
        tab._kibo_inside = tab._launch_generation, game
