"""当前跑图的补飞清单和中文总结。不读取历史录像、玩家数据或控制游戏。"""
from collections import defaultdict
from dataclasses import dataclass, field
import math
from statistics import mean, median
import time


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
        self.deadline = None
        self.cancelled = None
        self.pass_started = False
        self.outcome = "未启动补飞"

    def gap(self, region, segment, index, point, reason, safe=True):
        key = region, segment, index, safe
        self.gaps.setdefault(key, Gap(region, segment, index, point, reason, safe))

    def check(self):
        if self.deadline is not None:
            if self.cancelled:
                raise BackfillEnd(self.cancelled)
            if self.clock() >= self.deadline:
                self.stop("补飞时间已到")

    def stop(self, message):
        self.cancelled = message
        raise BackfillEnd(message)

    def backfill(self, minutes, books, navigate, make_point, origin=None, settle=None):
        """先补所有地图的跳点，再补当前路线涉及的未确认目标。任何位置至多飞一次。"""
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
            regions = list(reversed(self.maps))
            if current_region in regions:
                regions.remove(current_region)
                regions.insert(0, current_region)
            for region in regions:
                result = self.maps[region]
                book = books.get(region)
                if book is None:
                    continue
                pending = result.targets - book.scanned
                while pending:
                    self.check()
                    pending.difference_update(book.scanned)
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
                result, key = active_target
                result.attempts[key] = self.outcome
        except Exception:
            if active_gap:
                active_gap.result = self.outcome
            if active_target:
                result, key = active_target
                result.attempts[key] = self.outcome
            raise
        else:
            self.outcome = "已完成一轮补飞"
        finally:
            self.deadline = None

    def lines(self, books, names):
        yield "# 跑图总结"
        yield self.outcome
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
