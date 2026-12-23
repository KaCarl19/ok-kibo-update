"""当前跑图的补飞清单和中文总结。不读取历史录像、玩家数据或控制游戏。"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import math
from statistics import mean, median
import time


TIME_UP = "补飞时间已到"
FOUND = "已按发现特殊奇波后的设置停止补飞"      # 画面没问题，只是不飞了


class BackfillEnd(Exception):
    """正常结束补飞，不能被导航当成可重试的传送故障。"""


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


class RunSummary:
    def __init__(self, clock=time.monotonic):
        self.maps = defaultdict(MapResult)
        self.gaps = {}
        self.clock = clock
        self.started = clock()
        self.deadline = None
        self.cancelled = None
        self.pass_started = False
        self.outcome = "未启动补飞"
        self.flown = False       # 路线飞完、漏的也补完了，后面只是顺便捡蛋
        self.eggs = []           # 去捡过的蛋巢：(图, 巢, 捡到的蛋叫什么, 没捡成是为什么)

    def begin(self, region, segment):
        """一段从头开始飞。前面飞过没成、又整段重来的，那一回没飞到的点不算数，这回飞到哪算哪。"""
        self.maps[region].segments[segment] = "未到段尾"
        self.gaps = {key: gap for key, gap in self.gaps.items() if key[:2] != (region, segment)}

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

    def backfill(self, minutes, books, navigate, make_point, origin=None, settle=None, covered=None, gaps=True, looks=(), tour=None):
        """先补所有地图的跳点，再去看没看清的特殊奇波，最后补当前路线涉及的未确认目标。任何位置至多飞一次。
        covered(book) 给出算作已覆盖的目标；不给时只认账本确认的。gaps=False 不补跳点（回放的跳点是卡住过的地方）。
        looks 是要再去看一眼的 (图, x, y)，这趟没跑的图不去。
        tour(图, {目标: (x, y)}) 把漏掉的排成几程：([(航点, 叫什么)], {去不了的: 为什么})，排不了给 None，就一个一个飞过去。"""
        from src.kibo.route_design import NO_TIME
        done = covered or (lambda book: book.scanned)
        if self.pass_started:
            return
        self.pass_started = True
        try:
            minutes = float(minutes)
        except (TypeError, ValueError, OverflowError):
            minutes = math.nan
        if not math.isfinite(minutes):
            self.outcome = "补飞时限无效，已跳过补飞"
            return
        if minutes <= 0:
            self.outcome = "已关闭补飞"
            return
        self.deadline = self.clock() + 60 * minutes
        self.outcome = "补飞中断，保留剩余点"
        visited = {}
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
                    gap.result = "边界限制，不补飞"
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
            for region, *xy in sorted(looks, key=lambda look: look[0] != current_region):      # 先看人在的这张图，换一次图要四五十秒
                self.check()
                if region in self.maps and (region, *xy) not in visited:
                    visited[(region, *xy)] = navigate(region, make_point(*xy), "没看清的特殊奇波")
                    if visited[(region, *xy)][0]:
                        current_region, last[region] = region, tuple(xy)
            regions = list(reversed(self.maps))
            if current_region in regions:
                regions.remove(current_region)
                regions.insert(0, current_region)
            for region in regions:
                result = self.maps[region]
                book = books.get(region)
                if book is None:
                    continue
                pending = result.targets - done(book)
                for _ in range(2):                  # 飞完还没确认的再排一次，再不成就算了
                    self.check()
                    plan = tour(region, {key: book.targets[key] for key in sorted(pending)}) if tour and pending else None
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
                    # 同一地图内就近补飞，途中顺带确认的目标不用专程再跑。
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
            self.outcome = "已完成一轮补飞"
        finally:
            self.deadline = None
            for region, result in self.maps.items():     # 写了「时间到」「去不了」以后，路上又看到了的，照看到的写
                if (book := books.get(region)) is not None:
                    result.attempts.update({key: "上界已确认" if key in book.scanned else "已到达，上界仍未确认" for key in result.attempts.keys() & done(book)})

    def headline(self, names, stopped=""):
        """给玩家看的一句话：跑了多久、到没到终点、发现几只、漏了几个点。"""
        minutes = max(0, round((self.clock() - self.started) / 60))
        total = sum(len(r.segments) for r in self.maps.values())
        if self.eggs and not total:
            return self._egg_line(names, minutes, stopped)
        maps = "、".join(names.get(region, region) for region in self.maps) or "地图"
        ended = sum(v == "到段尾" for r in self.maps.values() for v in r.segments.values())
        found = sum(len(r.sightings) for r in self.maps.values())
        missed = sum(1 for g in self.gaps.values() if not g.resolved)
        head = f"没跑完（{stopped}）" if stopped and not self.flown else ("跑完了" if total and ended == total else "跑完了，但有路段没到终点")
        parts = [f"{maps}，用时 {minutes} 分钟", f"{ended}/{total} 段到了终点",
                 f"发现特殊奇波 {found} 只" if found else "这趟没发现特殊奇波"]
        if missed:
            parts.append(f"有 {missed} 个点没飞到")
        if picked := sum(bool(egg) for _, _, egg, _ in self.eggs):
            parts.append(f"顺便捡到 {picked} 个蛋")
        if stopped and self.flown:
            parts.append(f"捡蛋半路停下了（{stopped}）")
        return f"{head}：" + "，".join(parts) + "。" + ("去「大地图」看位置。" if found else "")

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
        for region, nest, egg, why in self.eggs:
            yield f"- 蛋巢 {nest.id}（{names.get(region, region)} {nest.x:.0f}, {nest.y:.0f}）：" + (f"捡到「{egg}」" if egg else f"没捡成，{why}")
        for region, result in self.maps.items():
            yield f"## {names.get(region, region)}"
            segments = result.segments
            yield f"执行 {len(segments)} 段，跑到段尾 {sum(s == '到段尾' for s in segments.values())} 段。"
            yield "分段记录：" + "；".join(f"{k}（{v}）" for k, v in segments.items())
            gaps = [g for g in self.gaps.values() if g.region == region]
            remaining = [g for g in gaps if not g.resolved]
            yield f"跳点：补飞前 {len(gaps)}，补飞后剩余 {len(remaining)}。"
            for g in remaining:
                yield f"- {g.segment}第 {g.index} 点（{g.point.x:.0f}, {g.point.y:.0f}）：{g.reason}；{g.result}"
            if (book := books.get(region)) is not None:
                if book.replay:
                    yield book.replay_report()
                else:
                    estimated = book.scanned | (book.estimate.scanned if book.estimate is not None else set())
                    yield f"全图 {len(book.targets)} 个目标，按高度上界确认 {len(book.scanned)}，按估计高度含已确认 {len(estimated)}。"
                    yield f"本轮补飞范围仍有 {len(result.targets - book.scanned)} 个上界未确认目标。"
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
        yield "ok-kibo 免费开源。觉得好用可以在「关于」页赞助支持（爱发电 / GitHub Sponsors），赞助者每月投票决定下一个功能。"

    def write(self, folder, books, names, log):
        lines = list(self.lines(books, names))
        for line in lines:
            log(line)
        path = folder / "summary.md"
        tmp = path.with_suffix(".md.tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(path)
