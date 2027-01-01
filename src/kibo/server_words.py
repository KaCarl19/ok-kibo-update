"""外服的字在国服叫什么。词表随包，在 assets/servers，是 tools/build_server_words.py 照各服官方文件做的。约定见 docs/spec/servers.md。

只管日服、繁中服；国服不走这里。给的要是画面上原来的字，不能是框架转过简体的。
外服的画面也可能是简体的（自己打了翻译补丁，或者调过文字），还可能只翻了一半：外文先查，查不到、它本身又是国服的叫法，就是它自己。
"""
from functools import lru_cache
import gzip
import json
import logging
from pathlib import Path
import re
from typing import NamedTuple
import unicodedata

from src.kibo.servers import JA, MADE, TW

FOLDER = Path(__file__).resolve().parents[2] / "assets" / "servers"
_TAG = re.compile(r"<[^<>]*>")                          # 颜色这些记号
_MARK = re.compile(r"[^\w%+×/¥$€~.,:-]|_")              # 剩下的标点、花样
_LOOSE = re.compile(r"(?<!\d)[.,:/~-]|[.,:/~-](?!\d)")   # 这几个夹在数字中间才留着：1.5 去掉点就成了 15
_DASH = re.compile("(?<=[^\\W\\d_])[-‐‑–—―─−]")          # 日文的长音常读成横杠
# 样子差不多、认字常认混的，两边都并成一个再比。并了以后没有多出一对意思不同的（整张表查过）
_ALIKE = {JA: str.maketrans("カーエロニハヘタトプポパピペべぺシしッャュョァィゥェォヮ", "力一工口二八へ夕卜ブボバビベベベレレツヤユヨアイウ工オワ")}
_KEYS = re.compile(r"[a-z0-9]|f\d\d?|space|空格|ctrl|shift|alt|tab|enter|esc|caps|uid\d*|lv\d*|hp|ui|npc|[\d.,:/%+×x~m-]+")


class Found(NamedTuple):
    words: tuple = ()               # 国服的叫法：一个是说得准，几个是分不清，空的是认不出
    how: str = ""                   # "must" 人工核过的；"whole" 整句；"pattern" 带数字、名字的句子；"part" 句子里有这一截


@lru_cache(maxsize=1)
def _simple():
    from opencc import OpenCC
    return OpenCC("t2s")


def fold(text, lang):
    """比之前先弄成一个样子。繁中服顺便转成简体：识字常把「鍵」读成「键」。"""
    text = unicodedata.normalize("NFKC", _TAG.sub("", text)).lower()
    if lang == JA:
        text = _DASH.sub("ー", "".join(text.split()))
    text = text.translate(_ALIKE.get(lang, {}))
    text = _LOOSE.sub("", _MARK.sub("", text))
    return _simple().convert(text) if lang == TW else text


def _writable(text):
    """日文也写得出这几个字（日文字符集里都有）。"""
    try:
        return bool(text.encode("cp932"))
    except UnicodeEncodeError:
        return False


class _Book:
    def __init__(self, lang):
        data = json.loads(gzip.decompress((FOLDER / f"{lang}.json.gz").read_bytes()))
        self.kinds, self.must = data["kinds"], {}
        for cn, some in data["must"].items():
            for key in {fold(one, lang) for one in some}:
                self.must.setdefault(key, []).append(cn)
        self.cuts = sorted(data["parts"], key=lambda row: -len(fold(row[0], lang)))       # 原来的写法，swap 用
        self.parts = [(fold(one, lang), cn) for one, cn in self.cuts]
        self.parts += sorted({(fold(cn, lang), cn) for _, cn in self.cuts} - {*self.parts}, key=lambda row: (-len(row[0]), row))       # 画面是简体的，国服写的那一截也认：「Lv.68掉落奖励」
        # 先看最长的那一截字在不在，再拿整条去套，不然一块字要套几千条
        self.patterns = [(re.sub(r"\\(.)", r"\1", max(re.split(r"\([^)]*\)", rule), key=len)), rule, cn) for rule, cn in data["patterns"]]
        # 国服的叫法本身：人工核过的全收。别的，日文也写得出的不收：官方日文里有两处碰巧一样、意思不同（「防御」「切断」）
        whole = _several(one for table in data["kinds"].values() for one in table.values() if one)
        self.own = {fold(cn, lang): Found((cn,), "whole") for cn in reversed(whole) if lang != JA or not _writable(cn)}
        self.own |= {fold(cn, lang): Found((cn,), "must") for cn in data["must"]}


@lru_cache(maxsize=3)
def book(lang):
    return _Book(lang)


def _several(values):
    return tuple(dict.fromkeys(one for value in values for one in ([value] if isinstance(value, str) else value)))


def _pattern(text, lang, words):
    best, size = [], 0
    for piece, rule, cn in words.patterns:
        if len(piece) < size or piece not in text or not (match := re.fullmatch(rule, text)):
            continue
        for i, one in enumerate(match.groups()):             # 夹着的是名字的，名字也换成国服的
            cn = cn.replace(f"{{{i}}}", one if one[0].isdigit() else next(iter(look(one, lang).words), one))
        best, size = [*(best if len(piece) == size else ()), cn], len(piece)
    return tuple(dict.fromkeys(best))


@lru_cache(maxsize=4096)
def look(text, lang, kind=None):
    """这块字在国服叫什么。kind 是先查哪一类（"ui"、"error"、"option"、"pet"、"hero"、"item"、"place"、"level"），那一类里没有再查全部。"""
    if lang not in MADE or not (key := fold(text or "", lang)):
        return Found()
    words = book(lang)
    if key in words.must:
        return Found(tuple(words.must[key]), "must")
    hits = [table[key] for name, table in words.kinds.items() if key in table and kind in (None, name)]
    hits = hits or [table[key] for table in words.kinds.values() if key in table]
    if hits:
        return Found(_several([one or _simple().convert(_TAG.sub("", text).strip()) for one in hits]), "whole")      # 空的是：转成简体就和国服一样
    if key in words.own:
        return words.own[key]
    if several := _pattern(key, lang, words):
        return Found(several, "pattern")
    part = next((cn for one, cn in words.parts if one in key), "")
    return Found((part,), "part") if part else Found()


def known(text, lang):
    """这块字认得：词表里有，或者只是数字、键帽、游戏号。"""
    key = lang in MADE and fold(text or "", lang)
    return bool(key) and bool(_KEYS.fullmatch(key) or look(text, lang).words)


@lru_cache(maxsize=3)
def _cuts(lang, turn):
    return [(fold(turn(one), lang), cn) for one, cn in book(lang).cuts]


def swap(text, lang, turn=str):
    """把句子里认得的那几截换成国服的叫法，别的原样留着。turn：text 已经转过一道的，那几截也要照样转一道才对得上。"""
    whole = fold(text, lang)
    for one, cn in _cuts(lang, turn):
        if one in whole:                                    # 比的是弄成一个样子以后的字，换的是原来那几个字
            spots = [(char, i) for i, raw in enumerate(text) for char in fold(raw, lang)]
            if (at := "".join(char for char, _ in spots).find(one)) >= 0:
                text = text[:spots[at][1]] + cn + text[spots[at + len(one) - 1][1] + 1:]
    return text


def ready(lang):
    """这个服的词表在不在、读不读得出。读不出的照原来的转法，不能让整个认字停下来。"""
    try:
        return lang in MADE and bool(book(lang))
    except (OSError, ValueError, KeyError, ImportError):
        logging.getLogger(__name__).warning("外服的词表读不出来：%s", lang, exc_info=True)
        return False
