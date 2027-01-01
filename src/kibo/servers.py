"""游戏的四个服：怎么认、叫什么、每样功能在哪个服能做。约定见 docs/spec/servers.md。

别的模块都从这里取，这里不引用项目里别的模块。认服只看程序名、文件在不在、注册表，不打开游戏文件，也不看画面。
没认出来的只许管得更紧，不许当成国服去点东西。国服什么都不拦：国服自己的规矩在各个功能里。
"""
from __future__ import annotations

import os
from pathlib import Path
import re
from typing import NamedTuple

CN, TW, JA, KO = "zh-CN", "zh-TW", "ja", "ko"
NAMES = {TW: "繁中服", JA: "日服", KO: "韩服"}          # 认得出的外服
MADE = TW, JA                                           # 软件做了的外服：能选、有词表。韩服只认得出来，什么都不做
NOT_MADE = "这是韩服，软件没有做韩服"
RUN, EGG, CHEST, HUNT = "run", "egg", "chest", "hunt"
SIDE = "side"                                           # 捡蛋、捡宝箱时从旁边飞进去。不是单独的一样功能，所以不在 JOBS 里
JOBS = {RUN: "跑图", EGG: "捡蛋", CHEST: "捡每日宝箱", HUNT: "反复打奇波"}
OPEN, TRY, SHUT = "open", "try", "shut"                 # 开着；他点了头先试一个；关着
# 外服每样功能开没开，没写的都是关着。放开一格要满足哪几条、谁来改，见 docs/spec/servers.md
CAN = {TW: {RUN: OPEN, EGG: TRY, CHEST: TRY, HUNT: TRY},
       JA: {RUN: OPEN, EGG: TRY, CHEST: TRY, HUNT: TRY}}
HUNTED = TW, JA                                         # 反复打奇波要的字核过的外服：调世界等级、关页面、打架的手只认这几个，别的服就算上面那格开了也不动
# 画面上是哪几种文字才动手。没写的：那个服自己的文字和简体都行。日服的等级面板有两处日文官方文字表里没有，日文原文的画面先不动
READS = {(JA, HUNT): (CN,)}
EXE, EXE_JA = "azurpromilia.exe", "azurpromiliajp.exe"               # 国服、台服、韩服的程序一个名字
TEXTS = {CN: "简体中文", TW: "繁体中文", JA: "日文"}      # 画面上是什么文字。和哪个服是两样：外服可以打翻译补丁、可以调文字
FOREIGN = "0release"                                    # 外服资源清单的名字开头，国服是数字
PACKAGE = "raw_streaming_package"
_NAME = re.compile(rf"(\d+|{FOREIGN})_{PACKAGE}_(\d+)\.bytes")


class Proof(NamedTuple):
    lang: str | None                # 哪个服，认不出是 None
    why: str                        # 凭什么这么说
    sure: bool                      # 确凿：不是猜的，别的几样证据也没有和它对不上的


def manifest(exe) -> tuple[str, int] | None:
    """现在生效的资源清单：(名字开头, 版本号)。更新过的优先，没更新过就是安装时自带的。没有，或者国服、外服两种写法都有，是 None。"""
    folder = Path(exe).parent / (Path(exe).stem + "_Data")
    for place in (folder / ".res" / PACKAGE / "ManifestFiles", folder / "StreamingAssets" / ".res" / PACKAGE):
        try:
            found = [(m[1], int(m[2])) for name in os.listdir(place) if (m := _NAME.fullmatch(name))]
        except OSError:
            continue
        if found:
            return max(found, key=lambda one: one[1]) if len({front == FOREIGN for front, _ in found}) == 1 else None
    return None


def installs() -> dict[str, list[Path]]:
    """注册表里写着各服的游戏装在哪个文件夹。日服不往这里写，不在里面。只读。"""
    found = {CN: [], TW: [], KO: []}
    try:
        import winreg as reg
    except ImportError:
        return found

    def read(key, name):
        try:
            return str(reg.QueryValueEx(key, name)[0]).strip().strip('"')
        except OSError:
            return ""
    for lang, path in ((CN, r"SOFTWARE\AzurPromilia\35_C000"), (TW, r"SOFTWARE\Azurpromilia_TC\43_C500")):
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, path) as key:
                found[lang] += [Path(where)] if (where := read(key, "Path")) else []
        except OSError:
            pass
    for half in (reg.KEY_WOW64_32KEY, reg.KEY_WOW64_64KEY):           # 键名里带编号，以后会变：一个一个看指着哪个程序
        try:
            with reg.OpenKey(reg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Nexon", 0, reg.KEY_READ | half) as root:
                for i in range(reg.QueryInfoKey(root)[0]):
                    with reg.OpenKey(root, reg.EnumKey(root, i), 0, reg.KEY_READ | half) as key:
                        home = read(key, "RootPath")
                        game = Path(home) / (read(key, "Executable") or EXE)
                    if game.name.lower() != EXE and home:
                        game = Path(home) / EXE                      # 写的是别的程序，再看文件夹里有没有
                        if not game.is_file():
                            continue
                    if game.name.lower() == EXE and game.is_absolute() and game.parent not in found[KO]:
                        found[KO].append(game.parent)
        except OSError:
            pass
    return found


def _owners(exe, registry) -> set:
    """这个程序在哪个服的安装文件夹里。一个装在另一个里面的，听离得最近的。整个盘不算。"""
    spots = [(len(spot.parts), lang) for lang, roots in registry.items() for root in roots
             if (spot := Path(root)).is_absolute() and len(spot.parts) > 1 and exe.is_relative_to(spot)]
    return {lang for depth, lang in spots if depth == max(spots)[0]}


def of_game(exe, *, registry=None) -> Proof:
    """这个游戏程序是哪个服。registry 是 {服: [安装文件夹…]}，不给就现读；一次要问好几个的，先读一回 installs() 传进来。"""
    nothing = Proof(None, "没有能认出是哪个服的东西", False)
    path = Path(exe or "")
    if not path.is_absolute():                      # 拿不到路径的只有名字：日服的名字是自己的，别的分不开
        return Proof(JA, "程序名是日服的", True) if path.name.lower() == EXE_JA else nothing
    path = Path(os.path.abspath(path))
    here, files = _owners(path, installs() if registry is None else registry), manifest(path)
    front, name = files and files[0], path.name.lower()

    def proof(lang, why):
        return Proof(lang, why, not here - {lang} and (front is None or (front == FOREIGN) == (lang != CN)))
    if name == EXE_JA:
        return proof(JA, "程序名是日服的")
    if (path.parent / f"{path.stem}_Data/Plugins/x86_64/NexonAnalytics64.dll").is_file():
        return proof(KO, "游戏文件夹里有韩服才有的文件")
    if name == EXE and len(here) == 1:
        lang = min(here)
        return proof(lang, f"它在{NAMES.get(lang, '国服')}的安装文件夹里")
    if name == EXE and front == FOREIGN:            # 排除出来的，不算确凿：韩服那个文件没下全、以后新开的服，都会落到这里
        return Proof(TW, "资源文件的名字是外服的写法，又不像日服、韩服", False)
    if name == EXE and front:
        return Proof(CN, "资源文件的名字是国服的写法", False)          # WeGame 版也是这种写法，注册表里没有它
    return nothing


def settle(chosen, proof, screen) -> tuple[str | None, str]:
    """他选的、游戏文件、画面，三样合起来：(按哪个服读字和提醒, 哪里对不上)。对不上的，除了跑图一律不做。
    chosen 没选是空串；screen 是光看画面认出来的，没认出是 None。先听他的，再听确凿的文件，再听画面。文件像韩服的，别的都不听。
    文件确凿是外服的，画面上是什么文字不当哪个服的证据：打了翻译补丁的日服，整屏都是简体（玩家 2026-12-30）。"""
    if proof.lang == KO:
        return KO, NOT_MADE
    lang = chosen or (proof.lang if proof.sure else None) or screen or proof.lang
    said = [(who, one) for who, one in (("你选的", chosen), ("游戏文件", proof.lang), ("画面上看", None if proof.sure and proof.lang in MADE else screen)) if one]
    if len({one for _, one in said}) > 1:
        return lang, "，".join(f"{who}是{NAMES.get(one, '国服')}" for who, one in said)
    if lang in NAMES and not (proof.lang and proof.sure):
        return lang, f"光看游戏文件，还说不准是不是{NAMES[lang]}"
    return lang, ""


def gate(lang, job) -> str:
    """这个服的这样功能开没开。国服都开着；没写的、没认出是哪个服的，都是关着。"""
    return OPEN if lang == CN else CAN.get(lang, {}).get(job, SHUT)


def unread(lang, screen) -> str:
    """这个外服的画面上是软件读不准的文字，说给他听的那句；读得了的是空串。它自己的文字和简体都读得了，没认出来的（None）不归这里说。"""
    if screen in (None, lang, CN):
        return ""
    return f"游戏里的文字是{TEXTS.get(screen, '别的')}，软件在{NAMES.get(lang, '这个服')}只读得了{TEXTS.get(lang, '它自己的文字')}和简体中文。这是文字的缘故，不是选错了服"


def may(lang, job, *, agreed: bool, screen: str | None) -> str:
    """这个服现在能不能做这样功能。空串是能，不然是给他看的缘故。每动一下以前都问。

    lang 是 settle 说的；agreed 是「这个服没人试过」点过头没有（consent 的 new_server）；screen 是光看画面认出来的文字。
    开没开看服，不看文字。外服的画面，它自己的文字和简体都读得了；别的读不准，不动手。只认得一种的写在 READS。"""
    who = lang or screen
    if who == KO:
        return NOT_MADE
    if who == CN and screen in (CN, None) or job == RUN and who in (CN, None):
        return ""                                   # 没认出来的照旧能跑
    name = NAMES.get(who, "这个服")
    if job == RUN:
        return "" if gate(who, RUN) == OPEN else f"{name}现在还不能跑图"
    if lang is None:
        return "还没认出游戏是哪个服，先不动手"
    if lang == CN:
        return f"说是国服，画面上看着是{NAMES.get(screen, '别的服')}，先不动手"
    what = JOBS.get(job, "这一样")
    if (now := gate(lang, job)) == SHUT:
        return f"{name}现在还不能{what}，这一样还没做好"
    only = "、".join(TEXTS[one] for one in READS.get((lang, job), ()))
    if screen is None and only:
        return f"画面上还没认出是{only}，先不{what}：{name}现在只有画面是{only}的才行。请把菜单、对话都关掉，站在大世界里，再点开始"
    if screen is None:
        return f"画面上还没认出是{name}，先不动手（游戏里的文字不是{TEXTS.get(lang, '它自己的')}、简体中文的，软件读不了）"
    if said := unread(lang, screen):
        return f"{said}，先不动手"
    if only and screen not in READS[lang, job]:
        return (f"游戏里有{TEXTS[screen]}，先不{what}。{name}{what}现在只认得{only}的画面（打了汉化的）：换世界等级要看的那几处{TEXTS[screen]}还没有核对过，怕按错。"
                f"汉化没翻全、旁边玩家的名字是{TEXTS[screen]}的，也会这样：走到没人的地方再点一次开始。跑图、捡蛋、捡宝箱不受影响")
    return "" if agreed or now == OPEN else f"{name}的{what}还没有人试过，要你先点头"
