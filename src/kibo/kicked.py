"""游戏自己把号退出来的那个框：被顶下线、被查、维护、要更新、断线，各是哪一种，停下时怎么说。
被顶、被查、说不清缘故的，还要记着：用户自己再点开始之前，软件一次都不许进游戏。约定见 docs/spec/kicked.md。

框的标题都是「退出登录」，正文是服务器给的缘故，右上角一个 ×，没有别的按钮。缘故的原文在客户端的 errorCode 表里。
这里只看字、只记一个小文件；不截图、不发输入。
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
import json
import logging
import math
import os
from pathlib import Path
import re
from threading import RLock
import time

import numpy as np

from src.kibo import account
from src.kibo.ai_control import retry_busy
from src.kibo.game_locale import _cc
from src.kibo.records import BEIJING
from src.kibo.servers import CN, JA, TW

logger = logging.getLogger(__name__)
KICKED, BARRED, UPKEEP, UPDATE, DROPPED, OTHER = "kicked", "barred", "upkeep", "update", "dropped", "signed_out"
HOLDS = (KICKED, BARRED, OTHER)         # 要一直拦到用户自己再点开始的。说不清缘故的也算：不知道该不该自己登回去
STOPS = (*HOLDS, UPKEEP)                # 看到就当场停手的。断线、要更新的照原来的办法走
OURS = (KICKED, UPKEEP)                 # 用户听过、又点了开始以后，留在画面上的框软件替他关。说账号、客户端有问题的，留给他自己看
# (哪一种, 认哪几个字, 游戏的原文)，从上往下先中先算。断线的框上另写着原因，所以要紧的几种排在前面
REASONS = (
    (KICKED, "重复登录", "重复登录"), (KICKED, "已在其他设备上登录", "该账号已在其它设备上登录"), (KICKED, "被挤掉了", "你被挤掉了"),
    (BARRED, "行为检测异常", "客户端行为检测异常 断开连接"), (BARRED, "客户端环境异常", "客户端环境异常，请检查客户端完整性"),
    (BARRED, "账号已被封禁", "您的账号已被封禁，如有问题请联系客服"), (BARRED, "已被封禁", "已被封禁"), (BARRED, "速度范围检测异常", "速度范围检测异常"),
    (BARRED, "客户端加速", "客户端加速"), (BARRED, "客户端作弊", "客户端作弊"),
    (UPDATE, "检测到游戏更新", "检测到游戏更新，请重启游戏完成更新"), (UPDATE, "资源需要更新", "资源需要更新"), (UPDATE, "服务器版本号过时", "服务器版本号过时"),
    (UPKEEP, "服务器正在维护中", "服务器正在维护中"), (UPKEEP, "服务器维护中", "服务器维护中"), (UPKEEP, "暂时无法登录", "暂时无法登录，请稍后重试"),
    (DROPPED, "维护更新完成", "系统维护更新完成，请重新登录"), (DROPPED, "心跳超时", "链接心跳超时"), (DROPPED, "无法恢复上一次连接", "无法恢复上一次连接"),
)
# 繁中服的官方原文 → 国服原话，人工核过（2026-12-25）。去掉空白标点、转成简体再比，后半句没读到的也认。日服的在 game_locale.PHRASES
TAIWAN = tuple((re.compile(key), said) for key, said in (
    ("(?:侦测到)?用户端作弊(?:行为)?", "客户端作弊"), ("用户端加速(?:异常)?", "客户端加速"), ("(?:该[账帐]号)?已在其[他它]装置上登入", "该账号已在其它设备上登录"),
    ("速度范围侦测异常", "速度范围检测异常"), ("已被封锁", "已被封禁"),
    ("侦测到游戏更新", "检测到游戏更新"), ("档案需要更新", "资源需要更新"), ("(?:伺服器|服务器)版本号码?已过期", "服务器版本号过时"),
    ("(?:[连联]线|连接)?心跳逾时", "链接心跳超时"), ("中断[连联]线", "断开连接")))
CUT = "断开连接"                        # 「您已断开连接 / 原因：……」
# 断线的原因不在表里的：看着就是网络的事、又没有第二行这些字，才敢当成平常的断线自己登回去
PLAIN = re.compile("网络|网路|超时|逾时|重连|心跳|连接失败|连接中断|无法连接")
SHADY = re.compile("登|账号|设备|客户端|封|检测|作弊|违规|外挂|加速|踢|挤|管理|安全|风险|冻结|处罚|密码|限制|未成年|沉迷")
HEAD = re.compile("出登录|退.?登录|退出.?录|退出登")          # 标题「退出登录」，认错一个字、少一个字的也算
LIKELY = re.compile(HEAD.pattern + "|重复登|设备上登|挤掉|封禁|维护中|检测异常|环境异常|客户端加速|客户端作弊|无法登")          # 国服的框上一定有其中一样
SAME = (("登入", "登录"), ("装置", "设备"), ("伺服器", "服务器"), ("连线", "连接"), ("联线", "连接"), ("其它", "其他"), ("帐号", "账号"))        # 繁中服的说法，和两种写法
SAYS = {
    KICKED: "这个号在别的设备上登录了，软件已经停下，不会自己登回去，免得把那边挤下线。要接着用，先在那边退出，再点一次开始。",
    BARRED: "游戏断开了连接，说：『{said}』。软件已经停下。建议先别用自动操作，自己登录看一下账号有没有问题。",
    UPKEEP: "游戏服务器在维护，开了以后再点一次开始。",
    UPDATE: "请在游戏中处理资源更新，再回到大世界。",
    DROPPED: "游戏掉线了，说：『{said}』。软件没能自己回去，请看看网络，再点一次开始。",
    OTHER: "游戏把号退出来了，说：『{said}』。软件已经停下，不会自己登回去。弄清楚是怎么回事，再点一次开始。",
}
# 听过上面那句、又点了开始，框还在、软件又不关它的。不换一句的话，点多少次都是同一句，他不知道要先自己关掉
STILL = "上次弹出来的「退出登录」提示还在，软件没有关它。请{go}点它右上角的 ×，自己进到大世界，再点开始。"
# 他后来换了号：上面那几句说的是上一个号，跟现在这个没关系。闸还关着，得说清为什么软件不自己进去
ANOTHER = "上次被退出来的是另一个号。换了号以后软件还停着，不会自己进游戏。要用现在这个号，再点一次开始。"
# 他自己登回来在玩了：再说「先在那边退出」就不对了
AGAIN = "软件还停着，不会自己进游戏。要让它接着跑，再点一次开始。"
# 在画面上的哪一块（0–1）。真图：标题 (.309, .405)，正文 (.499, .496)，框是横 .25–.75、竖 .38–.61。字多的框高一些
TITLE, SIDES, DEEP = (.22, .15, .42, .47), (.27, .73), .30
MIDDLE = (.30, .72)                     # 没读到标题时，那句话要在正中间这一段
CENTRE, LINE = .06, .015                # 正文是居中排的；高低差这么一点的几块字是同一行
FILE = Path(__file__).resolve().parents[2] / "user_data" / "kicked.json"
FRESH_S = 300.                          # 用户点了开始以后，这么久以内进游戏时看到的框，才算是上一次留下的
JUST_S = 30.                            # 停下以后这么久以内又看到的，是刚说过的那一个


@dataclass(frozen=True)
class Out:
    """框上写的是哪一种、怎么说的。said 是客户端表里的原文，表里没有的才抄画面，去掉号码。"""
    kind: str
    said: str = ""
    at: tuple = field(default=(), compare=False)        # 标题在画面上哪里，找 × 用
    since: str = field(default="", compare=False)       # 头一回停下是几时（北京时间）。首页要认出是哪一趟被它停下的
    who: str = ""                                       # 停下的是哪个游戏号（account.Accounts.now），没认出来是空的

    @property
    def case(self):
        """首页「要你帮忙」里的哪一种（plain_words.CASES）。"""
        return BARRED if self.kind == OTHER else self.kind


UNSEEN = Out(OTHER)                     # 没看到那个框，可是做到一半人到了标题页：说不清是怎么出来的


# ---- 看字 ----

def _same(text):
    """两种写法、繁中服的说法、标点、空格，都当成一样的。"""
    for one, two in SAME:
        text = text.replace(one, two)
    return re.sub(r"[\s，。、,.!！:：;；]", "", text)


_ABROAD = re.compile("|".join(key.pattern for key, _ in TAIWAN))


def native(text, raw, lang):
    """繁中服这块字在国服的框上怎么写。text 是转过的字，raw 是没转过的；表里没有就还是 text。没认出是哪个服的也查，国服、日服原样还回去。"""
    if lang in (CN, JA):
        return text
    said = same = re.sub(r"[\s，。、,.!！:：;；]", "", _cc()[1].convert(raw) if _cc() else raw)
    for key, home in TAIWAN:
        said = key.sub(home, said)
    return text if said == same else said


def _loose(key):
    """六个字以上的，准认错一个。短的不行：「重复登录」错一个字就成了「重新登录」。"""
    ways = [key] if len(key) < 6 else [f"{key[:i]}.{key[i + 1:]}" for i in range(len(key))]
    return re.compile("|".join(ways))


_KEYS = tuple((kind, _loose(_same(key)), said) for kind, key, said in REASONS)
KNOWN = frozenset(said for _, _, said in REASONS)
_WHOLE = {_same(said): (kind, said) for kind, _, said in REASONS if kind != DROPPED} | {_same("服务器正在维护中，请星临者耐心等待"): (UPKEEP, "服务器正在维护中")}


def _reason(text):
    """正文说的是哪一条：(哪一种, 原文)。对不上的，原话照抄。"""
    same = _same(text)
    if hit := next(((kind, said) for kind, key, said in _KEYS if key.search(same)), None):
        return hit
    why = same.partition("原因")[2]                          # 没读到原因、只写着号码、没见过的说法，都不敢当成断线
    return DROPPED if CUT in same and PLAIN.search(why) and not SHADY.search(why) else OTHER, _quote(text)


def _whole(text):
    """没读到标题时，整句对得上哪一条：(哪一种, 原文)。六个字以上的准认错一个。"""
    same = _same(text)
    same = same.partition("原因")[2] or same
    return next((hit for want, hit in _WHOLE.items() if len(want) == len(same) and sum(map(str.__ne__, want, same)) <= (len(want) >= 6)), None)


def _lines(body):
    """[(竖, 横, 字)] 按行分开。长的一行常被认成左右两块，居不居中要一起看。"""
    lines = []
    for y, x, text in sorted(body):
        if not lines or y - lines[-1][-1][0] > LINE:
            lines.append([])
        lines[-1].append((y, x, text))
    return [sorted((x, text) for _, x, text in line) for line in lines]


def _quote(text):
    """画面上的话，说给用户听之前去掉个人的东西：UID、别的号码、封禁理由和期限。"""
    text = re.split("(?:封禁|处理|停止|处罚|解除|冻结|限制|结束|到期|截止).{0,3}(?:时间|日期)|.{0,2}(?:理由|(?<!连[接线])(?<!连[接线][，。：: ])原因)", text)[0]
    return re.sub(r"(?:UID|编号|ID)?[:：]?\d{4,}", "", text, flags=re.I).strip(" ，。、：:")[:40]


def read(rows, page=False, lang=CN):
    """是不是那个框。rows 是 [(字, 横, 竖, 没转过的原字), …]，字已经换成国服用词、去掉空白（pages.clean）。
    外服的一句话认成两块、两行的，一块一块换不成，拿原字拼起来再换一遍。
    page：左上角写着认得的标题，或者人在大世界。这时没读到「退出登录」就不算：邮件、公告里也写「服务器维护中」。"""
    left, top, right, bottom = TITLE
    head = next(((x, y) for text, x, y, _ in rows if left <= x <= right and top <= y <= bottom and len(text) <= 6 and HEAD.search(_same(text))), None)
    start, end = (head[1] + .02, head[1] + DEEP) if head else MIDDLE
    rows = [row for row in rows if SIDES[0] <= row[1] <= SIDES[1] and start <= row[2] <= end]
    body = _lines((y, x, text) for text, x, y, _ in rows)
    text = "".join(text for line in body for _, text in line)
    again = native(text, "".join(raw for line in _lines((y, x, raw) for _, x, y, raw in rows) for _, raw in line), lang)
    if head is None:
        hit = None if page else next(filter(None, map(_whole, (*(text for line in body for _, text in line), text, again))), None)
        return Out(*hit) if hit else None
    kind, said = _reason(text)
    if kind == OTHER and again != text and (other := _reason(again))[0] != OTHER:
        kind, said = other
    # 不在表里的要看着像那个框：正文居中，不是在问「是否确认要登出」。设置里也有一个「退出登录」的按钮
    centred = any(abs(sum(x for x, _ in line) / len(line) - .5) <= CENTRE and any(re.search("[㐀-鿿]", one) for _, one in line) for line in body)
    if kind == OTHER and (re.search("是否|[?？]", text) or not centred):
        return None
    return Out(kind, said, head)


def likely(names):
    """画面上的字像不像有那个框。每按一下之前都要问，先这样挑一遍，不像的不用细看。"""
    names = list(names)
    return any(map(LIKELY.search, names)) or bool(_ABROAD.search("".join("".join(names).split())))          # 外服的一句话常切成两块


def agree(outs):
    """连着看了几眼，照哪一眼算。有一眼没认出缘故的，照认出来的那一眼；像断线、可又有一眼说不清的，照说不清的。"""
    return max(reversed(outs), key=lambda one: (DROPPED, OTHER).index(one.kind) if one.kind in (DROPPED, OTHER) else 2)


def glimpse(seen, out):
    """看到过它一眼，记进 seen。没等看清就没了、又到了标题页，多半是有人把它关掉了，照它停。断线的、上次留下的不用记。"""
    if out.kind in STOPS and not waiting(out):
        seen[:] = [agree([*seen, out])]


def glimpsed(seen):
    """看到过又没了的是哪一种，没有是 None。"""
    return next((one for one in seen if one is not UNSEEN), None)


def words(out):
    """停下来以后说给用户听的那句。"""
    return SAYS[out.kind].replace("，说：『{said}』", "" if not out.said else f"，说：『{out.said}』")


def panel(frame):
    """正中间是不是有那么大一块白的。认一遍整屏的字要一两秒，先这样挑一遍。真图上这一块 96% 比 225 亮，左右两边不到 60。"""
    h, w = frame.shape[:2]
    part = frame[round(.40 * h):round(.54 * h):4, round(.30 * w):round(.70 * w):4].min(-1)
    return bool(part.size) and bool((part > 200).mean() > .85)


def cross(frame, out):
    """框右上角那个 × 的中心在哪（0–1），看不准是 None。它没有字，照标题的位置去找：斜着四片尖叶子是白的，上下左右都是暗的，才算。
    正中间不看：那里有个小白点，画面一缩小就糊了。"""
    if not out.at:
        return None
    (h, w), gray = frame.shape[:2], frame.min(-1)
    size = h / 1080
    spots = [(dx * 7, dy * 7) for dx in (-1, 1) for dy in (-1, 1)], [at for far in (6, 12) for at in ((-far, 0), (far, 0), (0, -far), (0, far))]
    x, y = out.at[0] * w + 836 * size, out.at[1] * h - 13 * size                    # 真图上量的
    best = 0, None
    for down in range(-10, 11):
        for side in range(-10, 11):
            at = x + side * size, y + down * size
            white, dark = ([(round(at[0] + dx * size), round(at[1] + dy * size)) for dx, dy in part] for part in spots)
            if any(not (0 <= px < w and 0 <= py < h) for px, py in (*white, *dark)):
                continue
            gap = min(int(gray[py, px]) for px, py in white) - max(int(gray[py, px]) for px, py in dark)
            best = max(best, (gap, (at[0] / w, at[1] / h)), key=lambda one: one[0])
    return best[1] if best[0] >= 90 else None


# ---- 记着：用户自己再点开始之前不许进游戏 ----

_lock = RLock()
_held = None            # 拦着的那一次：Out。用户再点了开始也先留着，真进了大世界才算完
_going = None           # 用户又点了开始：问那一次怎么样了的函数，还在做是 True，不在做了是最后怎么说的。没进去就完了的，接着拦
_told = None            # 最近一次告诉过用户的是哪一种。维护不拦，可他再点开始时，留在画面上的框也要能关
_said = "", -math.inf   # 那一次是怎么说的、几时说的。同一个框又看到一眼，还说那句
_left = None            # 用户听过以后又点了开始：(告诉过他的是哪一次, 几时点的)。那个框多半还在画面上
_file = None            # 记在哪。没人说过就只记在内存里：测试、调试脚本碰不到用户的那一份
_who = None             # 问现在是哪个游戏号的函数。没人给过就当认不出
_back = False           # 拦着的时候，他自己登回来在玩了
_not_him = False        # 现在走到开始按钮那条路上的不是用户


def remember(path=FILE, who=None):
    """程序入口（main.py）叫一次，要在窗口出来之前：记在哪。上次拦着的接着拦：崩了、关掉再开，都不算进去了。
    who：问现在是哪个号，不给就问 account。记在别处的（测试）不问：那是用户的名单。"""
    global _file, _held, _told, _who
    with _lock:
        _file = Path(path)
        _who = who or (_account if _file == FILE else None)
        if _held is not None:
            _write()
            return
        try:
            saved = json.loads(_file.read_text("utf-8"))
            out = Out(saved["kind"], str(saved.get("said") or ""), since=str(saved.get("at") or ""), who=str(saved.get("who") or ""))
            if out.kind not in STOPS:
                raise ValueError(out.kind)
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError):          # 有这个文件就是拦着的，读不出来也不能当没有
            logger.info("上次为什么停下没读出来，照样先不进游戏", exc_info=True)
            out = Out(OTHER)
        _held = _told = out


def _write():
    if _file is None:
        return
    spare = _file.with_name(_file.name + ".tmp")
    try:
        _file.parent.mkdir(parents=True, exist_ok=True)
        spare.write_text(json.dumps({"kind": _held.kind, "said": _held.said, "at": _held.since, "who": _held.who}, ensure_ascii=False), "utf-8")
        retry_busy(os.replace, spare, _file)                 # 刚写好的文件常被杀毒软件占着一下
    except OSError:
        logger.warning("没记下来，软件关掉再开就拦不住了", exc_info=True)
        with suppress(OSError):
            spare.unlink()


def _account():
    return account.at().now


def _now():
    """现在是哪个号，认不出是空的。问不出来也当认不出：闸不能因为它坏掉。"""
    try:
        return str(_who() or "") if _who is not None else ""
    except Exception:
        logger.warning("没问出现在是哪个号", exc_info=True)
        return ""


def another(out, now=None):
    """停下的是别的号：他后来换了号。被查、说不清的不管换没换：多半是这台电脑的事，换号一样有风险。现在是哪个号认不出的，当没换。"""
    now = _now() if now is None else now
    return out.case != BARRED and bool(out.who and now) and now != out.who


def _turned():
    """换了号的，上一个号听过的、说过的都不算了：这个号的框要先停下告诉他，不能当成上次留下的替他关掉。拦着的照拦。"""
    global _told, _said, _left, _going
    now = _now()
    if _told is not None and _told.who and now and now != _told.who:
        _told, _said, _left, _going = None, ("", -math.inf), None, _going if _on() else None


def stop(out, back=True, said=""):
    """因为它停下了：该拦的记下来。返回说给用户听的那句。back：游戏开在后台桌面里。said：不说平常那句，说这句。"""
    global _held, _told, _said, _left, _going, _back
    with _lock:
        _turned()
        _back = False
        out = replace(out, who=_now())
        before, now = _said[0], time.monotonic()
        if now - _said[1] <= JUST_S:                         # 还是刚说过的那个框，又看到一眼：认得清的那一眼算数，请他自己关的那句不换回去
            last, out = _told, agree((_told, out))
            said = said or (before if out.kind == last.kind and before != words(last) else "")
        said = said or (STILL.format(go="到后台桌面里" * back) if waiting(out) and out.kind != UPDATE else words(out))
        _told, _said, _left, _going = out, (said, now), None, None
        same = _held is not None and (not _held.who or not out.who or _held.who == out.who)          # 换了号的算新的一回
        # 本来就拦着的，他又点了开始、碰上维护：还没进去，接着拦，缘故换成新的。换了号才碰上的，拦着的还是上一个号那一回
        if out.kind in HOLDS or out.kind == UPKEEP and same:
            out = replace(out, since=_held.since if same else f"{datetime.now(BEIJING):%Y-%m-%d %H:%M:%S}", who=out.who or same and _held.who or "")
            if out != _held or _file is not None and not _file.exists():                # 上次没写成的，补写
                logger.info("游戏把号退出来了（%s：%s），用户自己再点开始之前不进游戏", out.kind, out.said)
                _held = out
                _write()
    return said


def _on():
    """他又点了开始，那一次还在做。"""
    going = _going
    return going is not None and going() is True


def held():
    """拦着没有：那一次的 Out，没拦是 None。软件自己要进游戏、外面的 AI 要做事之前，都先问它。"""
    return None if _on() else _held


def why():
    """为什么不进游戏，给用户看的那句；没拦着是空的。"""
    out = held()
    return "" if out is None else ANOTHER if another(out) else AGAIN if _back else words(out)


@dataclass
class Sight:
    """只管这一张单子。自己的桌面丢了画面，分不清是不是有人在别处登录。"""
    world: bool = False
    lost: bool = False
    waiting: bool = False

    def away(self, entered=False):
        self.world |= bool(entered)
        self.lost = self.world

    def finish(self):
        global sight
        if sight is self:
            sight = None


sight: Sight | None = None


def told():
    """上一回是怎么跟他说的：框的缘故，请他自己去点 ×，或者他又点了一次、没进去是为什么。软件刚打开、换了号、都不记得的，说拦着的缘故。"""
    with _lock:
        _turned()
    going = _going
    ended = _said[0] or going is not None and going()
    return ended if ended and ended is not True else why()


def unattended():
    """手机、外部控制和自动开始都不等人在电脑上回答问题。"""
    return _not_him


@contextmanager
def not_him():
    """外面的 AI 叫的开始，走的也是用户那个开始按钮。包在这里面的不算他点的，放行不算数。"""
    global _not_him
    before, _not_him = _not_him, True
    try:
        yield
    finally:
        _not_him = before


def go_on(going=lambda: True):
    """用户亲手点了开始，或者「再试一次」。放行只管他点的这一次，停了、没开成、没进去就完了的，接着拦。所以要给一个 going()：
    这一次还在做是 True，不在做了是最后怎么说的，没话说就空着。软件自己、外面的 AI、崩溃重开、定时的，一律不许叫 go_on。"""
    global _going, _said, _left, _back
    if _not_him:
        return
    with _lock:
        _turned()
        _back = False
        _going, _said, _left = going, ("", -math.inf), _told and (_told, time.monotonic())


def came_back(out):
    """拦着的时候他自己登回来在玩了，首页看得到位置才叫。out 是当时拦着的那一次。以前听过的、说过的都不算了：
    那个框早没了，以后再弹的是新的一次，要先停下告诉他，不能当成上次留下的替他关掉。拦着的照拦。"""
    global _told, _said, _left, _going, _back
    with _lock:
        if out is not None and out is _held and out.case != BARRED and not _back and not _on():
            _told, _said, _left, _going, _back = None, ("", -math.inf), None, None, True


def pending():
    """他听过缘故、又点了开始，那一次还在做、还没进到大世界：告诉过他的是哪一次。没有是 None。换了号才点的，是拦着的那一次。"""
    return (_told or _held) if _on() else None


def left_over():
    """告诉过用户、他又点了开始的那一次：Out。画面上要是还有那一种框，就是上次留下的。没有是 None。"""
    with _lock:
        _turned()
    left = _left
    return left[0] if left is not None and time.monotonic() - left[1] <= FRESH_S and _on() else None


def waiting(out):
    """画面上这个框是不是上次留下的那一个。"""
    left = left_over()
    return left is not None and left.kind == out.kind


def settled():
    """上次那个框已经不在了：关掉了，游戏是新开的，认出来的是别的画面。以后再弹的都是新的一次，要停下告诉他。"""
    global _left
    _left = None


def entered():
    """人已经在游戏里了：他点的那一次算数，拦着的到此为止。不是他点的（软件自己、外面的 AI）不算：他自己登进去看账号的时候，也别去动。"""
    global _held, _told, _said, _left, _going, _back
    if all(one is None for one in (_held, _told, _left, _going)):
        return
    with _lock:
        if _held is not None and not _on():
            return
        was, _held, _told, _said, _left, _going, _back = _held, None, None, ("", -math.inf), None, None, False
        if was is not None and _file is not None:
            try:
                _file.unlink(missing_ok=True)
            except OSError:
                logger.warning("记着停下的那个文件没删掉，软件下次打开还会先拦一次", exc_info=True)
