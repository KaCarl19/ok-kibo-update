"""对本次可见的指定群落各做一次独立的合成遭遇演练。"""
from dataclasses import dataclass, field, replace
import time

from . import habitat_patrol, susu
from .patrol import REGIONS, require
from .patrol_mesh.apc_flight import coordinate, finite


MAX_POINTS = 767 + 815  # 当前新芽山谷、弗利斯城邦的公开群落容量
ROUND_SECONDS = 20.


@dataclass(frozen=True, slots=True)
class RoundDecision:
    """普通和特殊分别来自两个独立情景，均不代表实际战果。"""
    point: susu.SusuPoint
    attack: bool
    capture: bool
    executable: bool = field(default=False, init=False)
    defeated: int = field(default=0, init=False)
    caught: int = field(default=0, init=False)


def _catalog_points(catalog):
    rows = getattr(catalog, "points", None)
    require(isinstance(rows, (list, tuple)), "公开群落目录不可用")
    return tuple(rows)


def _check_selection(points, policy, rows):
    selected = {}
    for point in points:
        require(type(point) is susu.SusuPoint and type(point.region) is str and point.region in REGIONS
                and type(point.sid) is str and 0 < len(point.sid) <= 200 and point.sid.isprintable()
                and point.sid == point.sid.strip() and coordinate((point.x, point.y)),
                "群落区域、编号或位置无效")
        require(policy.matches(point), "群落与指定物种、同源或指定群落范围不符")
        key = point.region, point.sid
        require(key not in selected, "本轮群落编号重复")
        selected[key] = point

    found = set()
    for row in rows:
        require(type(row) is susu.SusuPoint and type(row.region) is str and type(row.sid) is str,
                "公开目录点位无效")
        key = row.region, row.sid
        if key in selected:
            require(key not in found and row == selected[key] and coordinate((row.x, row.y)),
                    "公开目录中的群落身份不符或编号不唯一")
            found.add(key)
    require(len(found) == len(selected), "所选群落不在公开目录中")


def rehearse_round(points: tuple[susu.SusuPoint, ...], targets: habitat_patrol.Targets, *,
                   stopped=lambda: False, progress=lambda text: None) -> tuple[RoundDecision, ...]:
    """按传入顺序核对一轮。范围或目录变化、超时、取消时整轮作废。"""
    require(type(points) is tuple and 0 < len(points) <= MAX_POINTS, "请选择有效数量的群落")
    require(type(targets) is habitat_patrol.Targets and targets.species, "请先指定普通目标物种")
    policy = replace(targets)
    allowed = policy.allowed
    start = previous = time.monotonic()

    def check():
        nonlocal previous
        require(stopped() is False, "群落演练已取消")
        now = time.monotonic()
        require(finite(start, now) and previous <= now < start + ROUND_SECONDS, "群落演练超时或时钟异常")
        previous = now
        require(targets == policy and policy.allowed == allowed, "群落演练范围已变化")

    check()
    catalog = susu.load()
    original = _catalog_points(catalog)
    _check_selection(points, policy, original)
    decisions = []
    for index, point in enumerate(points, 1):
        check()
        progress(f"群落演练 {index}/{len(points)} · {REGIONS[point.region]} · {point.name}")
        check()
        result = habitat_patrol.rehearse(policy, point)
        # matches 只接受可攻且可捕物种。变为特殊、缺卡、未知三个反例均须停手。
        require(type(result) is tuple and result == ("attack", "capture", None, None, None),
                "普通目标或特殊保护演练未通过")
        decisions.append(RoundDecision(point, result[0] == "attack", result[1] == "capture"))

    check()
    # 同时核对本批持有的目录及新读的公开目录，防止旧、新点位混用。
    current = _catalog_points(susu.load())
    check()
    require(original == _catalog_points(catalog) == current, "演练期间公开群落目录已变化")
    return tuple(decisions)
