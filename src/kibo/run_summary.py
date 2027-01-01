"""当前跑图回头补漏的清单和中文总结。不读取历史录像、玩家数据或控制游戏。"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import takewhile
import math
import re
from statistics import mean, median
import time

from src.kibo import place_text
from src.kibo.chest_book import by_special, said


BACK, UNCLEAR = "回头看", "没看清的特殊奇波"         # 路线飞完以后单独去的每一程，段名、进度都这样开头：「回头看 没看清的特殊奇波」。界面、tools/run_report.py、shadow_run.py 照它认
TIME_UP = "回头看的时间到了"
LOOK_S = 70.                              # 去看一只没看清的特殊奇波平均要这么久（2026-12-23 实飞 8 只，平均 67 秒）
SPARE_S = 120.                            # 再加一笔：换图多花的（头一只 72 到 87 秒），和到点时正飞着、不打断的那一程（常要一分半）
LOOKS_MIN = 20.                           # 补漏关着时，去看没看清的特殊奇波最多花这么多分钟
CLOSED = "补漏关着，"                     # 开始去看以前、看完以后都是这么开头：那几分钟不算补漏用的，以后估时间不照它
UNSURE = "可能还有 {} 只没看清"
KEPT = "剩下的时间留给没看清的特殊奇波"
FOUND = "已按发现特殊奇波后的设置停下"      # 画面没问题，只是不飞了
BESIDE = "旁边有特殊奇波"                # 总结里单数的一种，账上没有


class Look(tuple):
    """要去看一眼的：(图, x, y)，另带那条标记的编号。看的眼数多了位置会挪，认是不是同一只只认编号，挨着的两只才不会混。"""
    def __new__(cls, region, x, y, id):
        look = super().__new__(cls, (region, x, y))
        look.id = id
        return look


def look_minutes(count):
    """飞过去看清这几只大约几分钟。"""
    return max(1, round(LOOK_S * count / 60))


def _id(look):
    return getattr(look, "id", look)


class BackfillEnd(Exception):
    """正常结束回头补漏，不能被导航当成可重试的传送故障。"""


@dataclass
class Gap:
    region: str
    segment: str
    index: int  # 玩家看到的点号，从 1 开始
    point: object
    reason: str
    safe: bool = True
    resolved: bool = False
    result: str = "未尝试"


@dataclass
class MapResult:
    segments: dict = field(default_factory=dict)
    sightings: dict = field(default_factory=dict)
    touches: list = field(default_factory=list)
    targets: set = field(default_factory=set)
    attempts: dict = field(default_factory=dict)
    flown: set = field(default_factory=set)      # 真起飞过的是哪几段。没起飞就跳过的，段名照样在 segments 里
    why: str = ""            # 最近一次起飞以后，头一回没飞成是为什么


class RunSummary:
    def __init__(self, clock=time.monotonic):
        self.maps = defaultdict(MapResult)
        self.gaps = {}
        self.planned = ()        # 这一趟要跑哪几张图，按先后。去捡蛋、打奇波的空着
        self.clock = clock
        self.started = clock()
        self.deadline = None
        self.cancelled = None
        self.pass_started = False
        self.outcome = "没有回头补漏"
        self.unseen = 0          # 回头看停下时还没去看成的特殊奇波有几只
        self.unsure = 0          # 这一趟看到过、到最后也没看清的特殊奇波几只，见 count_unsure
        self.unsure_at = []      # 它们在哪：(图, x, y)
        self.looks_only = False  # 这一趟一段路线都不飞，只回头看没看清的那几只
        self.looked = {}         # 专程去看过的：标记的编号 → 飞到了没有
        self.asides = 0, 0       # 路上当场拐过去看没看清的特殊奇波：(几次, 看清几次)，见 look_aside
        self.since = time.time()
        self.flown = False       # 路线飞完、漏的也补完了，后面只是顺便捡
        self.picking = "捡蛋"    # 顺便捡的是哪一样
        self.eggs = []           # 去捡过的蛋巢：(图, 巢, 捡到的蛋叫什么, 没捡成是为什么)
        self.chests = []         # 去看过的宝箱：(图, chest_book.Spot, 怎样, 为什么)。怎样空着的是没去
        self.chest_left = {}     # 图 → 还有几处没看
        self.chest_from = 0      # 从第几行起是今天这一批的：过了凌晨 4 点从头看，前一天去过的那几行不许盖
        self.chest_shut = ""     # 为什么这一趟不再开宝箱
        self.afar = {}           # 首领的名字 → 传送到它旁边转了一圈，围墙里还有几只只看到方向的
        self.catches = []        # 路上去抓过、或者碰到了没去抓的特殊奇波：catch_skips.Catch

    def only_look(self, regions):
        """这一趟一段路线都不飞，只回头看这几张图上没看清的特殊奇波。"""
        self.looks_only, self.planned = True, ()
        for region in regions:
            self.maps[region]                    # 只看 maps 里有的图

    def begin(self, region, segment):
        """一段从头开始飞。前面飞过没成、又整段重来的，那一回没飞到的点不算数，这回飞到哪算哪。"""
        self.maps[region].segments[segment] = "未到段尾"
        self.gaps = {key: gap for key, gap in self.gaps.items() if key[:2] != (region, segment)}

    def took_off(self, region, segment):
        self.maps[region].flown.add(segment)
        self.maps[region].why = ""

    def failed(self, region, segment, reason):
        """这一段还没起飞就不成。起飞以后才断的不记：总结里说的是没起飞的那几段。"""
        result = self.maps[region]
        if segment not in result.flown:
            result.why = result.why or reason

    def gap(self, region, segment, index, point, reason, safe=True):
        key = region, segment, index, safe
        self.gaps.setdefault(key, Gap(region, segment, index, point, reason, safe))

    def check(self):
        if self.deadline is not None:
            if self.cancelled:
                raise BackfillEnd(self.cancelled)
            if self.clock() >= self.deadline:
                self.stop(TIME_UP)

    def stop(self, message):
        self.cancelled = message
        raise BackfillEnd(message)

    def backfill(self, minutes, books, navigate, make_point, origin=None, settle=None, covered=None, gaps=True, looks=(), tour=None, more=None):
        """先补所有地图的跳点，再一张图一张图地来：先看这张图上没看清的特殊奇波，再补这趟路线漏掉的目标。人在的那张图排第一。任何位置至多飞一次。
        后面的图上还有特殊奇波没看的，一只留 LOOK_S 秒，另加 SPARE_S 秒，前面的图补漏时用不到这一段。
        covered(book) 给出算作已覆盖的目标；不给时只认账本确认的。gaps=False 不补跳点（回放的跳点是卡住过的地方）。
        looks 是要再去看一眼的 (图, x, y)，这趟没跑的图不去。补漏关着（minutes 是 0）的，只去看这几只，别的都不补。
        more() 给出飞完以后还没看清的，回头的路上新看到的再去看一眼。
        tour(图, {目标: (x, y)}) 把漏掉的排成几程：([(航点, 叫什么)], {去不了的: 为什么})，排不了给 None，就一个一个飞过去。"""
        from src.kibo.route_design import NO_TIME
        done = covered or (lambda book: book.scanned)
        if self.pass_started:
            return
        self.pass_started = True
        waiting = [look for look in dict.fromkeys(looks) if look[0] in self.maps]      # 没看清的特殊奇波里，还没轮到去看的
        try:
            minutes = float(minutes)
        except (TypeError, ValueError, OverflowError):
            minutes = math.nan
        if not math.isfinite(minutes):
            self.outcome = "「跑完回头补漏」的分钟数填得不对，没有回头补漏"
            return
        closed = minutes <= 0
        if closed and not waiting:
            self.outcome = "补漏关着，也没有没看清的特殊奇波"
            return
        if closed:
            minutes, books, gaps, tour = min(LOOKS_MIN, (LOOK_S * len(waiting) + SPARE_S) / 60), {}, False, None
        self.deadline = self.clock() + 60 * minutes
        self.outcome = "回头补漏半路断了，剩下的没去"
        visited = {}

        def see(look):
            """飞过去看一只。看准了就停的，停下时已经看到了，不算没去。"""
            self.check()
            if look in waiting:
                waiting.remove(look)
            try:
                visited[look] = navigate(look[0], make_point(*look[1:]), UNCLEAR)
            except BackfillEnd as end:
                if str(end) == TIME_UP:
                    waiting.append(look)
                raise
            self.looked[_id(look)] = visited[look][0]
        last = {origin[0]: origin[1:]} if origin else {}
        current_region = origin[0] if origin else None
        active_gap = active_target = None
        try:
            for gap in self.gaps.values():
                self.check()
                if not gaps:
                    gap.result = "回放不补点"
                    continue
                if not gap.safe:
                    gap.result = "在地图边界外，不去补"
                    continue
                xy = gap.region, gap.point.x, gap.point.y
                if xy not in visited:
                    active_gap = gap
                    visited[xy] = navigate(gap.region, gap.point, f"{gap.segment}第 {gap.index} 点")
                    active_gap = None
                gap.resolved, gap.result = visited[xy]
                if gap.resolved:
                    current_region = gap.region
                    last[current_region] = xy[1:]
            # 换一次图要四五十秒：人在的图先办，一张图的事一回办完
            regions = list(reversed(self.maps))
            if current_region in regions:
                regions.remove(current_region)
                regions.insert(0, current_region)
            self.looked.update({_id(look): visited[look][0] for look in waiting if look in visited})
            waiting[:] = [look for look in waiting if look not in visited]
            for region in regions:
                for look in [look for look in waiting if look[0] == region]:
                    see(look)
                    if visited[look][0]:
                        last[region] = look[1:]
                kept = LOOK_S * len(waiting) + SPARE_S if waiting else 0.
                result = self.maps[region]
                book = books.get(region)
                if book is None:
                    continue
                pending = result.targets - done(book)
                for _ in range(2):                  # 飞完还没确认的再排一次，再不成就算了
                    self.check()
                    plan = None
                    if tour and pending and not self._only(kept):
                        self.deadline -= kept               # 排的时候就当没有这一段
                        try:
                            plan = tour(region, {key: book.targets[key] for key in sorted(pending)})
                        finally:
                            self.deadline += kept
                    if plan is None:
                        break
                    legs, hopeless = plan
                    result.attempts.update(hopeless)
                    late = {key for key, reason in hopeless.items() if reason == NO_TIME}
                    pending -= hopeless.keys()
                    active_target = result, *pending
                    flown = []                          # [(这一程的航点, 飞到了，还是为什么没飞成)]
                    for points, label in legs:
                        self.check()
                        if pending <= done(book):
                            break
                        if self._only(kept):
                            flown.append((points, KEPT))
                            continue
                        flown.append((points, navigate(region, points, label)[1]))
                        last[region] = points[-1].x, points[-1].y
                    active_target = None
                    for key in pending:                 # 写离它最近的那一程怎样了：那一程没传送成，别的程飞到了也不算去过它那里。看到了的，最后统一写
                        _, why = min(flown, key=lambda leg: min(math.dist((p.x, p.y), book.targets[key]) for p in leg[0]), default=((), "没排进去"))
                        result.attempts[key] = "已到达，上界仍未确认" if why == "已到达" else why
                    pending = (pending | late) - done(book)     # 刚才说来不及去的，还有时间就再排一次
                else:
                    pending = set()
                while pending:
                    self.check()
                    pending.difference_update(done(book))
                    if not pending:
                        break
                    if self._only(kept):
                        for key in pending:
                            result.attempts.setdefault(key, KEPT)
                        break
                    # 同一地图内就近去补，途中顺带确认的目标不用专程再跑。
                    here = last.get(region)
                    key = min(pending, key=lambda k: (math.dist(here, book.targets[k]), k)) if here else min(pending)
                    pending.remove(key)
                    point = make_point(*book.targets[key])
                    xy = region, point.x, point.y
                    if xy not in visited:
                        active_target = result, key
                        visited[xy] = navigate(region, point, f"扫描目标 {key}")
                        if visited[xy][0] and key not in book.scanned and settle:
                            self.check()
                            settle(region, key)
                        active_target = None
                    ok, why = visited[xy]
                    if ok:
                        last[region] = xy[1:]
                    result.attempts[key] = ("上界已确认" if key in book.scanned else
                                            "已到达，上界仍未确认" if ok else why)
            for look in more() if more else ():
                if look[0] in self.maps and _id(look) not in self.looked:
                    see(look)
        except BackfillEnd as end:
            self.outcome = str(end)
            if active_gap is not None:
                active_gap.result = self.outcome
            if active_target:
                result, *keys = active_target
                result.attempts.update(dict.fromkeys(keys, self.outcome))
        except Exception:
            if active_gap:
                active_gap.result = self.outcome
            if active_target:
                result, *keys = active_target
                result.attempts.update(dict.fromkeys(keys, self.outcome))
            raise
        else:
            self.outcome = CLOSED + "只去看了没看清的特殊奇波" if closed else "回头补漏补完了一轮"
        finally:
            self.deadline = None
            self.unseen = len(waiting)
            for region, result in self.maps.items():     # 写了「时间到」「去不了」以后，路上又看到了的，照看到的写
                if (book := books.get(region)) is not None:
                    result.attempts.update({key: "上界已确认" if key in book.scanned else "已到达，上界仍未确认" for key in result.attempts.keys() & done(book)})

    def count_unsure(self, marks):
        """这一趟看到过、现在还没看清的几只。marks 是 KiboMarks：看准了的、多半看错的它自己不算。飞到跟前看过、还是说不准的不算，那是看错了还没判。"""
        from src.kibo.snap import where
        self.unsure_at = [(region, *where(mark["x"], mark["y"], mark.get("snap"))) for region, result in self.maps.items() if result.segments or self.looks_only
                          for mark in marks.likely(region) if (self.looks_only or mark["last"] >= self.since) and not self.looked.get(mark["id"])]
        self.unsure = len(self.unsure_at)
        same = marks.same()                  # 路上先当成另一只、后来算成同一只的，只数一次：要和地图上的星一样多
        for result in self.maps.values():
            for mark_id in [one for one in result.sightings if one in same]:
                star, seen = same[mark_id], result.sightings.pop(mark_id)
                result.sightings.setdefault(star["id"], (star["x"], star["y"], seen[2]))

    def _only(self, kept):
        """剩下的时间只够留给后面图上的特殊奇波了。"""
        return kept > 0 and self.clock() >= self.deadline - kept

    def left_over(self):
        """说好要跑、直到最后都没起飞的：{哪张图: 从第几段起}。中间漏一两段、后面又飞起来的不算。"""
        left = {}
        for region in self.planned:
            result = self.maps.get(region) or MapResult()
            tail = list(takewhile(lambda name: name not in result.flown and result.segments[name] != "到段尾", reversed(result.segments)))
            if tail or not result.segments:
                left[region] = int(match[1]) if tail and (match := re.search(r"第 (\d+)/", tail[-1])) else 1
        return left

    def _unflown(self):
        """说好要跑、一段都没飞成的图。"""
        return [region for region in self.planned if not (result := self.maps.get(region) or MapResult()).flown and "到段尾" not in result.segments.values()]

    def headline(self, names, stopped=""):
        """给玩家看的一句话：跑了多久、到没到终点、发现几只、漏了几个点。"""
        minutes = max(0, round((self.clock() - self.started) / 60))
        total = sum(len(r.segments) for r in self.maps.values())
        if self.looks_only:
            return self._look_line(names, minutes, stopped)
        if self.chests and not total:
            return self._chest_line(names, minutes, stopped or self.chest_shut)
        if self.eggs and not total:
            return self._egg_line(names, minutes, stopped)
        ran = [region for region, result in self.maps.items() if result.segments] or self.maps          # 只是去捡的那张图也会看到特殊奇波，没跑过不能说跑完了
        maps = "、".join(names.get(region, region) for region in ran) or "地图"
        ended = sum(v == "到段尾" for r in self.maps.values() for v in r.segments.values())
        found = sum(len(r.sightings) for r in self.maps.values())
        missed = sum(1 for g in self.gaps.values() if not g.resolved)
        left, rest = self._unflown(), self.left_over()
        why = stopped if not self.flown else ""
        if rest and not why:                                 # 有一张没跑成，或者后面几段都没飞成，不能说跑完了。写法和 run_index.left_behind 对着
            said = getattr(self.maps.get(next(iter(rest))), "why", "").replace("：", "，").rstrip("。")
            why = "、".join(names.get(region, region) + f"第 {seg} 段起" * (seg > 1) for region, seg in rest.items()) + "没跑成" + (f"，{said}" if any("一" <= ch <= "鿿" for ch in said) else "")
        head = f"没跑完（{why}）" if why else ("跑完了" if total and ended == total else "跑完了，但有路段没到终点")
        parts = [f"{maps}，用时 {minutes} 分钟", f"{ended}/{total} 段到了终点",
                 f"发现特殊奇波 {found} 只" if found else "这趟没发现特殊奇波"]
        if missed:
            parts.append(f"有 {missed} 个点没飞到")
        if stopped and not self.flown and 0 < len(left) < len(self.planned):
            parts.append("、".join(names.get(region, region) for region in left) + "没跑")
        if self.unsure:
            parts.append(UNSURE.format(self.unsure))
        got = self._chests()
        if got["开了"]:
            parts.append(f"顺便开了 {got['开了']} 个宝箱")
        if got[BESIDE]:
            parts.append(f"{got[BESIDE]} 处宝箱旁边有特殊奇波，没去开")
        parts += self._picked()
        if stopped and self.flown:
            parts.append(f"{self.picking}半路停下了（{stopped}）")
        parts += self._caught()
        return f"{head}：" + "，".join(parts) + "。" + ("去「地图」看位置。" if found or self.unsure else "") + self._far()

    def _look_line(self, names, minutes, stopped):
        """只回头看的那种：没有第几段。"""
        found = sum(len(result.sightings) for result in self.maps.values())
        return (f"没跑完（{stopped}）" if stopped else "跑完了") + "：" + "，".join(
            ["、".join(names.get(region, region) for region in self.maps), f"{BACK}{UNCLEAR}", f"用时 {minutes} 分钟",
             f"发现特殊奇波 {found} 只" if found else "这趟没发现特殊奇波", *([UNSURE.format(self.unsure)] if self.unsure else []), *self._caught()]) + "。"

    def _caught(self, what="只"):
        ends = Counter(one.how for one in self.catches)
        left = ends["spared"] + ends["left"] + ends["unsure"]           # 跑掉的不在了，不算留着的
        return [f"{said} {n} {what}" for said, n in (("抓到", ends["caught"]), ("留给你", left)) if n]

    def _far(self):
        return "".join(f"{name}那里面可能还有 {n} 只特殊奇波，只看到方向，要你自己进去看。" for name, n in self.afar.items() if n)

    def _chests(self):
        """每一种几处。旁边有特殊奇波、没去开的单数一种，不算在没看清里。"""
        return Counter(BESIDE if by_special(state, why) else state for _, _, state, why in self.chests)

    def _picked(self):
        picked = sum(bool(egg) for _, _, egg, _ in self.eggs)
        return [f"顺便捡到 {picked} 个蛋"] if picked else []

    def _chest_line(self, names, minutes, stopped):
        got, left = self._chests(), sum(self.chest_left.values())
        return (f"没捡完（{stopped}）" if stopped else "捡宝箱结束") + "：" + "，".join(
            ["、".join(dict.fromkeys(names.get(region, region) for region, *_ in (*self.chests, *self.eggs))), f"用时 {minutes} 分钟", f"开了 {got['开了']} 个",
             *(say.format(got[state]) for state, say in (("没有", "{} 处今天没有"), ("没看清", "{} 处没看清"), ("没开成", "{} 处没开成"),
                                                         (BESIDE, "{} 处旁边有特殊奇波，没去开"), ("宝箱怪", "碰到 {} 只宝箱怪" + "（没理它）" * (not self.catches))) if got[state]),
             *self._caught("只特殊奇波"), *([f"还有 {left} 处没看"] if left else []), *self._picked()]) + "。"

    def _egg_line(self, names, minutes, stopped):
        got = Counter(egg for _, _, egg, _ in self.eggs if egg)
        what = f"捡到 {got.total()} 个（{'、'.join(f'{egg} {n}' for egg, n in got.most_common())}）" if got else "一个都没捡到"
        left = len(self.eggs) - got.total()
        return (f"没捡完（{stopped}）" if stopped else "捡蛋结束") + "：" + "，".join(
            ["、".join(dict.fromkeys(names.get(region, region) for region, *_ in self.eggs)), f"用时 {minutes} 分钟", what,
             *([f"{left} 个没捡成"] if left else [])]) + "。"

    def lines(self, books, names):
        yield "# 跑图总结"
        yield self.outcome if self.maps else ""
        if self.unseen:
            yield f"还有 {self.unseen} 只没看清的特殊奇波没来得及去。"
        for region, x, y in self.unsure_at:
            yield f"- 没看清的在：{place_text.full(region, x, y)}"
        if self.asides[0]:
            yield "路上拐过去看了 {} 次，当场看清 {} 次。".format(*self.asides)
        if far := self._far():
            yield far
        for region, nest, egg, why in self.eggs:
            yield f"- 蛋巢 {nest.id}（{names.get(region, region)} {nest.x:.0f}, {nest.y:.0f}）：" + (f"捡到「{egg}」" if egg else f"没捡成，{why}")
        for region, spot, state, why in self.chests:
            how = {"没有": "今天没有", "宝箱怪": "这里有一只宝箱怪"}.get(state)
            yield f"- 宝箱 {spot.id}（{names.get(region, region)} {spot.x:.0f}, {spot.y:.0f}）：" + ("，".join(filter(None, (how, why))) if how else said(state, why))
        for region, result in self.maps.items():
            yield f"## {names.get(region, region)}"
            segments = result.segments
            yield f"执行 {len(segments)} 段，跑到段尾 {sum(s == '到段尾' for s in segments.values())} 段。"
            yield "分段记录：" + "；".join(f"{k}（{v}）" for k, v in segments.items())
            gaps = [g for g in self.gaps.values() if g.region == region]
            remaining = [g for g in gaps if not g.resolved]
            yield f"没飞到的点：回头补之前 {len(gaps)} 个，补完还剩 {len(remaining)} 个。"
            for g in remaining:
                yield f"- {g.segment}第 {g.index} 点（{g.point.x:.0f}, {g.point.y:.0f}）：{g.reason}；{g.result}"
            if (book := books.get(region)) is not None:
                if book.replay:
                    yield book.replay_report()
                else:
                    estimated = book.scanned | (book.estimate.scanned if book.estimate is not None else set())
                    yield f"全图 {len(book.targets)} 个目标，按高度上界确认 {len(book.scanned)}，按估计高度含已确认 {len(estimated)}。"
                    yield f"这一趟要看的里面，还有 {len(result.targets - book.scanned)} 个没确认看到。"
            for key, status in result.attempts.items():
                yield f"- 扫描目标 {key}：{status}"
            yield f"特殊奇波记录 {len(result.sightings)} 处。"
            for x, y, source in result.sightings.values():
                yield f"- 地图坐标（{x:.0f}, {y:.0f}），{source}"
            if result.touches:
                truths, estimates = zip(*result.touches)
                errors = [e - t for t, e in result.touches]
                yield (f"触地配对 {len(errors)} 次，实测中位数 {median(truths):.1f} 米，"
                       f"估算中位数 {median(estimates):.1f} 米，估算减实测中位数 {median(errors):+.1f} 米，"
                       f"平均绝对误差（MAE）{mean(map(abs, errors)):.1f} 米。")
            else:
                yield "本轮无触地配对，未计算中位数和平均绝对误差。"
        # 一行不打扰的赞助提示（主人 2026-12-10 要求软件里放赞助内容）
        yield ""
        yield "ok-kibo 免费，代码公开。觉得好用可以在「设置」的「更新和关于」里赞助支持（爱发电 / GitHub Sponsors），赞助者每月投票决定下一个功能。"

    def write(self, folder, books, names, log):
        lines = list(self.lines(books, names))
        for line in lines:
            log(line)
        path = folder / "summary.md"
        tmp = path.with_suffix(".md.tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(path)
