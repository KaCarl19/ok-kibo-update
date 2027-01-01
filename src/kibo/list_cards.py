"""挂机单子用星结卡，整张点一次头：最高用到哪种、一只几张、整张单子几张。约定见 docs/spec/list-cards.md。

别处还是老规矩：一趟点一次头、半小时作废（capture_plan.agree）。单子是半夜没人的时候做的，那样的凭证留不到，所以另有这一种：跟着单子存盘，
每开始一样拿它换一张老样子的凭证（lend），每投一张卡包都重新问它还算不算（look）。点头的那一刻记进账本，张数也从账本数：
软件崩了、设置文件改了，都多不出卡来。只算数和记账，不看画面，也不动手。
"""
from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import dataclass, fields, replace
from datetime import datetime
from secrets import token_hex

from . import account, capture_plan as plan, catch_cards, catch_skips
from .capture_cards import GOLD, KINDS, TINTS, WHITE
from .capture_plan import Book, Offer, Refused, Rules
from .catch_cards import Picks
from .catch_skips import Skips
from .records import BEIJING

logger = logging.getLogger(__name__)
READY = True                            # 挂机单子上「自动抓」那一格的总开关。False 是不露、存着选过的也不算，和没有这回事一样
MOST = 200                              # 整张单子最多填到几张
DONE, BACK = "这张单子做完了，给它点的头也到此为止。", "你收回了这张单子用卡的同意，不再投。"          # end() 的缘故，直接给用户看。别的自己写一句
UNSEEN = "这会儿认不出是哪个游戏号，先不投。"            # 只是这会儿，认出来了照旧算数。别的缘故都是作废了
LATE, OTHER = "到了你定的时间，这张单子不再用卡。", "这张单子是给另一个游戏号点的头，不再投。要用卡请重新看一遍清单。"
SWAPPED = "你看这份清单的时候是另一个游戏号，卡不一样。请重新看一遍，再点同意。"
_ended = {}                             # 作废了的：编号 → 为什么。账一时写不上、换过号的，也得马上算数


@dataclass(frozen=True)
class Nod:
    """他给一张单子点的头。draft() 出来的还没点，id 是空的。"""
    list: str                           # 哪一张单子
    where: tuple                        # 会去抓的是哪几样：「跑图」……
    marks: tuple                        # 只记位置的是哪几样
    cap: int                            # 最高用到哪个颜色，TINTS 的下标
    each: int                           # 一只最多几张
    total: int                          # 整张单子一共最多几张，重复做几遍也是这么多
    until: float                        # 到几时为止，秒数；0 是做完为止
    had: tuple                          # 点头时「自动抓特殊奇波」那一页上的最高用到哪种、一只几张：后来调得更低了的，照低的
    skips: Skips                        # 点头时看到的不抓的名单
    picks: Picks                        # 点头时看到的、指定用哪种卡的
    id: str = ""
    who: str = ""                       # 哪个游戏号。draft() 就写上：摊开的时候是谁，点同意的时候还得是谁

    # ---- 存取 ----
    def row(self) -> dict:
        """跟着单子存的样子，账本里也是这一份。"""
        plain = {one.name: list(value) if isinstance(value := getattr(self, one.name), tuple) else value for one in fields(self)}
        return {**plain, "skips": catch_skips._data(self.skips), "picks": catch_cards._data(self.picks)}

    @classmethod
    def of(cls, saved):
        """存过的变回来。有一处不对就是 None，当没点过：说不准他同意的是什么。"""
        try:
            raw = lambda name: json.dumps(saved[name], ensure_ascii=False).encode("utf-8")
            made = cls(**{**saved, **{name: tuple(saved[name]) for name in ("where", "marks", "had")}, "skips": catch_skips._read(raw("skips")), "picks": catch_cards._read(raw("picks"))})
            words = all(isinstance(word, str) and word for word in (made.list, made.id, made.who, *made.where, *made.marks))
            cap, each = made.had
            fits = words and not made._wrong() and type(cap) is int and type(each) is int and made.row() == saved
        except (TypeError, LookupError, ValueError, AttributeError):
            return None
        return made if fits else None

    def _wrong(self) -> str:
        """填得不对的是哪一样，都对是空串。"""
        whole = lambda n, low, high: type(n) is int and low <= n <= high
        return ("最高用到哪种卡没选对，幻彩卡不能选。" if not whole(self.cap, WHITE, GOLD) else
                f"每只最多几张，要在 1 到 {plan.MOST_EACH} 之间。" if not whole(self.each, 1, plan.MOST_EACH) else
                f"整张单子一共最多几张，要在 1 到 {MOST} 之间。" if not whole(self.total, 1, MOST) else
                "单子上没有会去抓的，用不着点这个头。" if not self.where else
                "做到什么时间为止没写对。" if type(self.until) not in (int, float) or not math.isfinite(self.until) or self.until < 0 else "")

    # ---- 给他看的 ----
    @property
    def cards(self) -> tuple:
        """许用的卡，从便宜到贵。"""
        return _cheapest(self.cap)

    def text(self, per_day: int) -> str:
        """排单子的时候给他看的。per_day 是设置里一天最多几张，改了设置要重新写。"""
        when = datetime.fromtimestamp(self.until, BEIJING)
        until = f"，最晚到北京时间 {when.month} 月 {when.day} 日 {when:%H:%M}" if self.until else ""
        rows = (f"打算抓：做这张单子的时候（{'、'.join(self.where)}）碰到的特殊奇波。普通的一张都不投。",
                f"{'、'.join(self.marks)}的时候碰到的，只记下位置，不去抓。" if self.marks else "",
                f"用的卡：{'、'.join(f'「{KINDS[key].name}」' for key in self.cards)}。从便宜的用起，够用就不用更好的。",
                f"每只最多 {self.each} 张，整张单子一共最多 {self.total} 张{'，重复做几遍也一共这么多' if self.until else ''}。"
                f"设置里写的一天最多 {per_day} 张，照旧管着。",
                "没抓成的，记下位置接着做，不停下来问你。", self.picks.words(), self.skips.words(),
                f"点这一次头，管这一整张单子：做完了、取消了就作废{until}。只管现在这个游戏号，换了号马上作废。",
                "随时能收回，收回以后马上不再投。星结卡用掉就没了，不能撤回。幻彩卡不会用。")
        return "\n".join(filter(None, rows))

    # ---- 还算不算 ----
    def off(self, clock=time.time) -> str:
        """不翻账本就知道作废了的，写为什么；没有是空串。瞄着的时候一眼问一次也不费事。"""
        if self.id not in _ended and (now := account.at().tag) != self.who:
            if not now:
                return UNSEEN
            _ended[self.id] = OTHER                         # 再换回来也不算
        return _ended.get(self.id) or (LATE if self.until and clock() >= self.until else "")

    def gone(self, clock=time.time) -> str:
        """真的作废了没有，写为什么。这会儿认不出号的不算作废。单子那一头每一拍问一次。"""
        why = self.off(clock)
        return "" if why == UNSEEN else why

    def look(self, book=None, clock=time.time) -> tuple:
        """(还许用几张, 一张都不许的是为什么, 在它名下用掉的那几张)。"""
        if not self.id:
            return 0, "这张单子用卡还没点过头，先不投。", []
        if why := self.off(clock):
            return 0, why, []
        try:
            given, over, used = (book or Book()).nod(self.id)
        except OSError as error:
            logger.warning("用卡的账读不出来：%s", error)
            return 0, "用卡的账读不出来，不知道这张单子用了几张，先不投。", []
        if given is None:
            why = "账上找不到你给这张单子点的头，先不投。请重新看一遍用卡清单。"
        elif given != self.row():
            why = "存着的单子和你点头时的不一样，先不投。请重新看一遍用卡清单。"
        elif over or len(used) >= self.total:
            why = over or f"说好整张单子一共最多 {self.total} 张，用完了。"
        return (0, why, used) if why else (self.total - len(used), "", used)

    def rules(self, now: Rules) -> Rules:
        """照点头时写的来，now 是「自动抓特殊奇波」那一页现在的设置：点头以后又调低了的照低的，调高的不算。一天几张、别的都照那一页。"""
        cap, each = self.had
        return replace(now, cap=min(self.cap, now.cap) if now.cap < cap else self.cap, each=min(self.each, now.each) if now.each < each else self.each)


def _cheapest(cap) -> tuple:
    return tuple(sorted((key for key, kind in KINDS.items() if kind.tint <= cap), key=lambda key: KINDS[key].power))


def draft(list, where, cap, each, total, rules, *, marks=(), until=0.) -> Nod:
    """列给他看，还没点头。list 是哪一张单子，where、marks 是单子上会去抓的、只记位置的各是哪几样，rules 是设置里现在写的，until 是重复到几时（秒数）。
    填得不对、分不清幻彩卡、两张名单读不出来、一天一张都不许用的，抛 Refused，写着为什么。今天的用完了不拦：单子多半是排给过了凌晨 4 点的。"""
    plan._recognisable()
    made = Nod(list, tuple(where), tuple(marks), cap, each, total, until, (rules.cap, rules.each), catch_skips.load(), catch_cards.load(), who=account.at().tag)
    if why := made._wrong() or made.skips.broken and catch_skips.UNREAD or made.picks.broken and catch_cards.UNREAD or rules.per_day <= 0 and plan._spent(rules):
        raise Refused(why)
    return replace(made, each=min(each, total))


def give(draft: Nod, book=None, clock=time.time) -> Nod:
    """本人在界面上看过、点了同意。记进账本才算点过，返回的那一份跟着单子存。"""
    plan._only_the_interface()
    who = account.at().tag
    if not who:
        raise Refused("还没认出你现在是哪个游戏号。请先打开游戏进到大世界，让软件认一下，再来点。")
    if draft.who != who:                                # 清单摊着的时候换了号
        raise Refused(SWAPPED if draft.who else "你看清单的时候还没认出是哪个游戏号，现在认出来了。请重新看一遍，再点同意。")
    if draft.until and clock() >= draft.until:
        raise Refused("你定的时间已经过了，请重新选一个。")
    nod = replace(draft, id=token_hex(8))
    try:
        (book or Book()).agreed(nod.id, nod.row())
    except OSError as error:
        logger.warning("给单子点的头记不上：%s", error)
        raise Refused("用卡的账记不上，这次点的头不算。") from error
    return nod


def end(nod: Nod, why: str, book=None) -> None:
    """到此为止：做完了、取消了、他收回了。马上算数，正在瞄的也不投。哪个线程都能叫：只会少用。"""
    _ended.setdefault(nod.id, why)
    try:
        (book or Book()).ended(nod.id, why)
    except OSError as error:                            # 存着的单子里也会去掉它；没去掉的，重开以后才会又算数
        logger.warning("给单子点的头作废了，没记到账上：%s", error)


def lend(nod: Nod, list: str, rules: Rules, book=None, clock=time.time, *, who: str, codes=(), mimics=False) -> str:
    """单子要开始做一样了：换一张凭证交给它，和本人当面点的一样用，一次、半小时。每开始一次换一张。
    list 是现在做的是哪一张单子，who、codes、mimics 见 capture_plan.Offer。今天的用完了也给：做到一半可能就过了凌晨 4 点，没过之前卡包不投。"""
    plan._only_the_interface()
    plan._recognisable()
    if nod.list != list:
        raise Refused("这次点的头是给另一张单子的，先不投。")
    left, why, _ = nod.look(book, clock)
    now = nod.rules(rules)
    if why := why or (plan._spent(now) if now.per_day <= 0 else "设置里每只最多用 0 张，等于不用。" if now.each <= 0 else ""):
        raise Refused(why)
    cards = _cheapest(now.cap)
    return plan.agree(Offer(who, tuple(codes), cards, now.each, left, (None,) * len(cards), skips=nod.skips, picks=nod.picks, mimics=mimics, account=nod.who, nod=nod), clock)
