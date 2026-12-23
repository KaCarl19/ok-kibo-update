"""奇波蛋双图预览。只读目录和模拟结果都不产生游戏输入或实际获得记录。"""
from dataclasses import dataclass, field
from math import dist, hypot
from unicodedata import normalize

from .patrol import PROJECTIONS, REGIONS, VERSION
from .patrol_mesh.apc_flight import Hold, coordinate, finite, require
from .susu import SusuPoint


def _text(value):
    return type(value) is str and value.isprintable() and bool(value) and value == value.strip()


def _region(region):
    require(type(region) is str and region in REGIONS, "请选择新芽山谷或弗利斯城邦")


def renewable(point: SusuPoint) -> bool:
    """刷新巢与具名点分开显示。目录标记不代表当前一定有蛋。"""
    require(isinstance(point, SusuPoint) and point.category == "eggNest" and
            _text(point.name) and point.sub in (None, point.name), "奇波蛋名称或分类不符")
    return point.name == "神秘的蛋"


@dataclass(frozen=True, slots=True)
class EggCatalog:
    points: tuple[SusuPoint, ...]

    def __post_init__(self):
        require(type(self.points) is tuple and self.points, "没有找到奇波蛋目录")
        seen = set()
        for p in self.points:
            renewable(p)
            _region(p.region)
            require(_text(p.sid) and coordinate((p.x, p.y)), "蛋点编号或位置无效")
            key = p.region, p.sid
            require(key not in seen, "同一地图存在重复蛋点编号")
            seen.add(key)

    def in_region(self, region):
        _region(region)
        return tuple(p for p in self.points if p.region == region)

    def get(self, region, sid):
        _region(region)
        if _text(sid):
            return next((p for p in self.points if p.region == region and p.sid == sid), None)
        return None

    def summary(self, region=None):
        items = self.points if region is None else self.in_region(region)
        label = "双图" if region is None else REGIONS[region]
        nests = sum(map(renewable, items))
        return (f"{label}共 {len(items)} 个蛋点，会刷新的蛋窝 {nests} 个，固定蛋点 {len(items)-nests} 个。"
                "仅预览，未拾取。")

    def priorities(self, region, markers):
        """输入为 (地图, 地图像素坐标) 对。多解或跨图不提权，不改变目录。"""
        items = self.in_region(region)
        scale = PROJECTIONS[region][2]/8192
        hits = set()
        unmatched = 0
        for area, xy in markers:
            matches = [p for p in items if area == region and coordinate(xy)
                       and dist(xy, (p.x, p.y))*scale <= 8.]
            if len(matches) == 1:
                hits.add(matches[0].sid)
            else:
                unmatched += 1
        return tuple(p for p in items if p.sid in hits), unmatched


def catalog(susu_data) -> EggCatalog:
    points = getattr(susu_data, "points", None)
    require(isinstance(points, (tuple, list)), "请先加载地图目录")
    eggs = tuple(p for p in points if getattr(p, "category", None) == "eggNest")
    require(all(_text(getattr(p, "region", None)) for p in eggs), "蛋点缺少地图")
    return EggCatalog(tuple(p for p in eggs if p.region in REGIONS))


@dataclass(frozen=True, slots=True)
class EggFrame:
    """演练样本。frame 是采集时间，seen 是核验时间，单位为单调秒。"""
    version: str
    region: str
    sid: str
    session: int
    epoch: int
    frame: float
    seen: float
    xy: tuple[float, float]
    ground: float
    error: float
    prompts: tuple[str, ...]
    count: int
    landed: bool = False
    same_layer: bool = False
    clear: bool = False
    obtained: bool = False


@dataclass(frozen=True, slots=True)
class Result:
    status: str
    detail: str
    executable: bool = field(default=False, init=False)
    picked: int = field(default=0, init=False)

    def summary(self):
        return f"拾蛋演练 · {self.detail}。未实际拾取。"


def _label(f, point, ground, previous):
    require(type(f) is EggFrame and (f.version, f.region, f.sid) == (VERSION, point.region, point.sid)
            and type(f.session) is int and f.session > 0 and type(f.epoch) is int and f.epoch > 0,
            "版本、地图、蛋点或定位不符")
    require(f.landed is True and f.same_layer is True and f.clear is True and type(f.obtained) is bool
            and type(f.count) is int and f.count >= 0, "未确认触地、所在层、环境或背包")
    require(finite(f.frame, f.seen, f.ground, f.error, ground) and 0 < f.frame <= f.seen <= f.frame+.25
            and type(f.xy) is tuple and coordinate(f.xy) and 0 <= f.error <= .5, "定位已过期或误差不明")
    gap = dist(f.xy, (point.x, point.y)) * PROJECTIONS[point.region][2]/8192
    dy = abs(f.ground-ground)
    require(dy+f.error <= .5 and hypot(gap, dy)+f.error <= 1., "超出同层拾取范围")
    if previous is not None:
        require((f.session, f.epoch) == (previous.session, previous.epoch)
                and previous.frame < f.frame <= previous.frame+.5 and previous.seen <= f.seen,
                "会话或定位变化、重复帧或时钟异常")
    require(type(f.prompts) is tuple and len(f.prompts) <= 1, "交互列表不唯一")
    if not f.prompts:
        return None
    label = f.prompts[0]
    require(_text(label), "交互名称不明确")
    if renewable(point) and normalize("NFKC", label) == "神秘的蛋??":
        return "神秘的蛋？？"
    require(label in (point.name, "奇波蛋"), "交互名称不明确")
    return label


class Rehearsal:
    """一个点位的一次离线演练。没有按键、回调、数据库或实拾计数。"""
    _finished = frozenset(("empty", "unknown", "blocked", "unresolved", "simulated"))

    def __init__(self, directory: EggCatalog, region, sid, *, ground):
        point = directory.get(region, sid)
        require(point is not None and finite(ground), "缺少已核实的蛋点或地面高度")
        self._point, self._ground = point, ground
        self._others = tuple(p for p in directory.in_region(region) if p.sid != sid)
        self._first = self._last = self._prompt = None
        self._sent = self._completed = None
        self._result = Result("observing", "等待同层近地信息")

    @property
    def result(self):
        return self._result

    def _set(self, state, detail):
        self._result = Result(state, detail)
        return self._result

    def _stop(self, why):
        if self._sent is not None:
            return self._set("unresolved", f"{why}，待核且不重试")
        return self._set("blocked", str(why))

    def observe(self, f: EggFrame):
        if self.result.status in self._finished:
            return self.result
        try:
            label = _label(f, self._point, self._ground, self._last)
            scale = PROJECTIONS[f.region][2]/8192
            require(not any(dist(f.xy, (p.x, p.y))*scale <= 1.+f.error for p in self._others),
                    "附近还有其他蛋点")
            if self._sent is not None:
                return self._receipt(f, label)
            require(not f.obtained and (self._first is None or f.count == self._first.count),
                    "交互前已有获得提示或数量变化")
            if self._first is None:
                self._first = f
            if self._prompt is not None:
                require(label == self._prompt and f.frame <= self._last.frame+.25, "蛋提示已改变或过期")
                self._last = f
                return self._set("ready", "两帧交互一致，可模拟一次")
            self._last, self._prompt = f, label
            if label:
                return self._set("observing", "等待第二帧核对")
            if f.frame >= self._first.frame+2.5:
                if renewable(self._point):
                    return self._set("empty", "本轮模拟空巢")
                return self._set("unknown", "具名点未出现交互，状态未知")
            return self._set("observing", "未见交互，继续核对")
        except Hold as exc:
            return self._stop(exc)

    def simulate_once(self, sent, completed, *, authorized, exclusive, completed_ok):
        """只标记模拟提交的起止时间。第二次调用不会产生新尝试。"""
        if self.result.status in self._finished or self._sent is not None:
            return self.result
        if not (self.result.status == "ready" and authorized is True and exclusive is True
                and finite(sent) and self._last.seen <= sent <= self._last.frame+.25):
            return self._stop("模拟授权、独占或时效不足")
        self._sent = sent
        if completed_ok is not True or not finite(completed) or not sent <= completed < sent+5.:
            return self._stop("模拟交互未完成")
        self._completed = completed
        return self._set("pending", "等待独立获得提示和背包核对")

    def _receipt(self, f, label):
        require(self._completed < f.frame <= f.seen <= self._sent+5., "收到缓存帧或回执超时")
        require(self._last.count <= f.count <= self._first.count+1 and label in (None, self._prompt),
                "背包异常或交互目标变化")
        self._last = f
        if f.obtained and not label and f.count == self._first.count+1:
            return self._set("simulated", "模拟获得回执与数量一致")
        return self.result

    def finish(self):
        """输入样本耗尽或中断，未核实的提交保留待核。"""
        if self.result.status not in self._finished:
            return self._stop("演练中断或证据不足")
        return self.result
