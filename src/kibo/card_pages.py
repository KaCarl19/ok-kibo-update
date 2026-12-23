"""比较左侧星结卡列表。图案只能追踪行，不赋予卡种、品级或投掷许可。"""
from dataclasses import dataclass, field
from hashlib import blake2b

import cv2
import numpy as np

from .card_evidence import _patch, _positions
from .card_menu import CardObstruction, MenuProblem, menu_quality, observed_quantity


@dataclass(frozen=True, eq=False, repr=False)
class View:
    selected: int
    patterns: tuple
    fingerprint: bytes
    size: tuple
    color: tuple = ()


@dataclass(frozen=True, eq=False, repr=False)
class Page:
    views: tuple
    counts: tuple
    badges: tuple
    diagnostic: bool = True
    verified_counts: tuple = ()
    veto_counts: tuple = field(default=(), repr=False)
    excluded_rows: tuple = ()
    identities: tuple = field(default=(), repr=False)
    executable: bool = field(default=False, init=False)

    @property
    def selected(self):
        return self.views[0].selected


def _pattern(icon):
    # 只取图标内部，避开左栏编号、外围高亮边框和下方库存。
    gray = cv2.cvtColor(icon, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, (40, 40), interpolation=cv2.INTER_AREA)[4:-4, 4:-4]
    current = cv2.GaussianBlur(gray.astype(np.float32), (3, 3), .8)
    detail = current - cv2.GaussianBlur(current, (0, 0), 4.)
    if current.std() < 10 or detail.std() < 5:
        return None
    vector = detail.ravel()
    return vector / np.linalg.norm(vector)


def _color(icon):
    """全部色道共同归一，保留同轮廓异色和图标内部的小块差异。"""
    sample = cv2.resize(icon, (40, 40), interpolation=cv2.INTER_AREA).astype(np.float32)
    inside = sample[4:-4,4:-4]
    return (sample - inside.mean()) / max(10., float(inside.std()))


def _local_change(a, b):
    """局部差异不能用整张图标共用的位移解释时，拒绝将其当作同一图案。"""
    delta = a[4:-4, 4:-4] - b[4:-4, 4:-4]
    delta -= np.median(delta, axis=(0, 1))
    power = np.einsum("ijk,ijk->ij", delta, delta) / 3
    peak = cv2.boxFilter(power, -1, (5, 5), normalize=False, borderType=cv2.BORDER_CONSTANT)
    if float(peak.max()) < max(1., .60 * float(power.sum())):
        return False

    # 高亮放大及取整可造成细窄笔画平移。检查两幅图平均梯度与差值的一阶关系。
    mid = (a + b) * .5
    x = cv2.Sobel(mid, -1, 1, 0, scale=.125)[4:-4, 4:-4].ravel()
    y = cv2.Sobel(mid, -1, 0, 1, scale=.125)[4:-4, 4:-4].ravel()
    d = delta.ravel()
    xy = x @ y
    system = np.array([[x @ x + 1.e-5, xy], [xy, y @ y + 1.e-5]], dtype=np.float64)
    try:
        dx, dy = np.linalg.solve(system, [x @ d, y @ d]).clip(-1.5, 1.5)
    except np.linalg.LinAlgError:
        return True
    residual = d - dx*x - dy*y
    return not (residual @ residual < .50 * (d @ d))


def _consistent(a, b):
    # 仅用作否决。匹配时微调缩放和高亮造成的不到两个像素的偏移。
    if np.array_equal(a,b):
        return True
    if np.max(np.abs((a[4:-4,4:-4]-b[4:-4,4:-4]).mean(axis=(0,1)))) > .035:
        return False
    # 高亮放大时锐利边缘会偏半格。只拒绝明显超出相邻像素范围的局部增删。
    kernel = np.ones((3,3), np.uint8)
    for u,v in ((a,b),(b,a)):
        delta = np.maximum(u-cv2.dilate(v,kernel),cv2.erode(v,kernel)-u)
        if np.max(delta[5:-5,5:-5]) > .85:
            return False
    def enlarged(image):
        return cv2.resize(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), (160,160), interpolation=cv2.INTER_CUBIC)
    result = cv2.matchTemplate(enlarged(b)[10:-10,10:-10], enlarged(a)[16:-16,16:-16], cv2.TM_CCOEFF_NORMED)
    x, y = cv2.minMaxLoc(result)[3]
    def align(icon, factor):
        transform = np.float32(((1,0,(x-6)*factor), (0,1,(y-6)*factor)))
        return cv2.warpAffine(icon, transform, (40,40), flags=cv2.INTER_CUBIC)[4:-4,4:-4]
    error = cv2.blur(align(a,.125)-align(b,-.125), (3,3))[1:-1,1:-1]
    return (np.max(np.abs(error)) <= 1.6 and np.max(np.abs(error.mean(axis=(0,1)))) <= .08
            and not _local_change(a, b))


def _obscured(icon, active):
    """小块白芯深边可能是图案上的鼠标指针。只否决，不能证明没有其他遮挡。"""
    inset = 7 if active else 6
    inner = icon[inset:-inset, inset:-inset]
    low, high = inner.min(axis=2), inner.max(axis=2)
    light = (low >= 196) & (high-low < 22)
    adjacent = cv2.dilate((high < 55).astype(np.uint8), np.ones((7,7), np.uint8))
    return 2 <= np.count_nonzero(light & (adjacent > 0)) <= 145


def snapshot(frame):
    if (not isinstance(frame, np.ndarray) or frame.dtype != np.uint8 or frame.ndim != 3
            or frame.shape[2] != 3 or frame.shape[0] < 720 or frame.shape[1]*9 != frame.shape[0]*16):
        raise MenuProblem("请使用完整的 16∶9 星结卡菜单画面。")
    try:
        rows, selected = _positions(cv2.resize(frame, (1920,1080)), (), None)
    except ValueError:
        raise MenuProblem("未确认唯一的星结卡展开行。") from None
    patterns, color = [], []
    for i, row in enumerate(rows, 1):
        column, radius = (141,34) if i == selected else (127,27)
        icon = _patch(frame, column, row-6, radius, radius)
        if _obscured(icon, i == selected):
            raise CardObstruction("星结卡图案可能被遮挡，请将指针移到卡栏空白处。禁止投掷。", row=i)
        patterns.append(_pattern(icon))
        color.append(_color(icon))
    digest = blake2b(np.ascontiguousarray(frame), digest_size=16).digest()
    return View(selected, tuple(patterns), digest, frame.shape[:2], tuple(color))


def signature(frame):
    """临时校验五个图标的明暗与色调。不能恢复画面，也不用于识别品级。"""
    view = snapshot(frame)
    if len(_pairs(view, view)) != 5:
        raise MenuProblem("左侧星结卡图案不清或有重复。")
    from .card_menu import expected_rows
    result = [view.selected]
    for i, row in enumerate(expected_rows(view.selected), 1):
        x, r = (141, 27) if i == view.selected else (127, 21)
        icon = _patch(frame, x, row-6, r, r)
        gray = cv2.cvtColor(icon, cv2.COLOR_BGR2GRAY)
        grid = cv2.resize(gray, (9,8), interpolation=cv2.INTER_AREA)
        chroma = cv2.resize(icon, (4,4), interpolation=cv2.INTER_AREA).astype(np.int16)
        b, g, red = cv2.split(chroma)
        bits = np.concatenate(((grid[:,1:] > grid[:,:-1]).ravel(), (red-g > 10).ravel(),
                               (g-red > 10).ravel(), (b-g > 10).ravel(), (g-b > 10).ravel()))
        result.append(int.from_bytes(np.packbits(bits).tobytes()))
    return result


def _match(a, b):
    return -1. if a is None or b is None else float(np.dot(a, b))


def _stable(a, b):
    return (a.size == b.size and a.selected == b.selected and
            len(a.patterns) == len(b.patterns) == len(a.color) == len(b.color) == 5 and
            all((x is None and y is None) or _match(x, y) >= .9 for x, y in zip(a.patterns, b.patterns))
            and all(_consistent(x,y) for x,y in zip(a.color,b.color)))


def page(views, readings):
    quality = menu_quality(readings)
    if (len(views) != 3 or len(readings) != 3 or not quality["same_layout"] or quality["conflicts"]
            or any(not r._valid_exclusions() or r.excluded_rows != readings[0].excluded_rows
                   or type(r.identities) is not tuple or len(r.identities) not in (0, 5)
                   or r.identities != readings[0].identities for r in readings)
            or any(len(r.slots) != 5 or len(r.counts) != 5 for r in readings)
            or not all(v.fingerprint == r.fingerprint and v.selected == r.selected and _stable(views[0], v)
                       for v, r in zip(views, readings)) or not _stable(views[1], views[2])):
        raise MenuProblem("三张画面的位置、图案或数量不一致，已停止核对。")
    badges = tuple(all(r.slots[i] is True for r in readings) for i in range(5))
    counts = tuple(readings[0].counts[i] if badges[i] and all(
        len(r.counts) == 5 and type(r.counts[i]) is int and 0 <= r.counts[i] <= 99999
        and r.counts[i] == readings[0].counts[i] for r in readings) else None for i in range(5))
    verified = tuple(counts[i] is not None and all(r.verified(i) for r in readings) for i in range(5))
    # 三帧只读到一两次的值也能否决另一屏，不可补入 counts 或用于 can_probe。
    observed = tuple(observed_quantity(readings, i)[0] for i in range(5))
    return Page(tuple(views), counts, badges, not quality["same_selection"], verified, observed,
                readings[0].excluded_rows, readings[0].identities)


def _consistent_row(left, right, i, j):
    for a, b in ((left.excluded_rows, right.excluded_rows), (left.identities, right.identities)):
        if type(a) is not tuple or type(b) is not tuple or len(a) != len(b) or len(a) not in (0, 5):
            return False
        if a and a[i] != b[j]:
            return False
    return True


def _pairs(a, b):
    """两端都须唯一最佳。重复图案即使库存一致也不能充当锚点。"""
    matrix = np.array([[_match(x, y) for y in b.patterns] for x in a.patterns])
    pairs = []
    for i, row in enumerate(matrix):
        j = int(row.argmax())
        score = row[j]
        if (score >= .86 and score >= np.delete(row, j).max()+.06
                and score >= np.delete(matrix[:, j], i).max()+.06):
            pairs.append((i, j))
    return tuple(pairs)


def difference(a, b):
    """区分换行与列表平移，不根据滚轮次数推断变化。"""
    if (a.size != b.size or a.fingerprint == b.fingerprint or len(a.color) != 5 or len(b.color) != 5
            or len(_pairs(a,a)) != 5 or len(_pairs(b,b)) != 5):
        return "unknown"
    pairs = _pairs(a, b)
    if not all(_consistent(a.color[i], b.color[j]) for i,j in pairs):
        return "unknown"
    if len(pairs) == 5 and all(i == j for i, j in pairs):
        shift = b.selected - a.selected
        return {0:"same", 1:"down", -1:"up"}.get(shift, "unknown")
    for offset in (-1, 1):
        expected = tuple((i, i+offset) for i in range(5) if 0 <= i+offset < 5)
        if pairs == expected:
            return "forward" if offset == -1 else "backward"
    return "unknown"


def compare(first, second):
    if (any(len(p.views) != 3 or len(p.counts) != 5 or len(p.badges) != 5 for p in (first, second))
            or len({v.fingerprint for v in first.views + second.views}) != 6):
        return "unknown"
    results = {difference(a, b) for a in first.views for b in second.views}
    if len(results) != 1:
        return "unknown"
    effect = results.pop()
    if effect == "unknown":
        return effect
    for i, j in _pairs(first.views[0], second.views[0]):
        if not _consistent_row(first, second, i, j):
            return "unknown"
        if first.badges[i] != second.badges[j] or first.counts[i] != second.counts[j]:
            return "unknown"
        a, bad_a = observed_quantity((first,), i)
        b, bad_b = observed_quantity((second,), j)
        if bad_a or bad_b or (a is not None and b is not None and a != b):
            return "unknown"
    return effect


def can_probe(before, *, reverse=False):
    """单格滚动只作诊断。必须有完整图案及相邻两项的独立库存读数。"""
    if (type(before) is not Page or type(reverse) is not bool or len(before.views) != 3
            or type(before.selected) is not int or len(before.badges) != 5 or len(before.counts) != 5):
        return False
    index = before.selected - (2 if reverse else 1)
    return (before.diagnostic is False and 0 <= index < 3
            and type(before.excluded_rows) is tuple and len(before.excluded_rows) in (0, 5)
            and all(type(v) is bool for v in before.excluded_rows)
            and not any(before.excluded_rows[index:index+2])
            and len({v.fingerprint for v in before.views}) == 3
            and all(v.selected == before.selected and v.size == before.views[0].size for v in before.views)
            and not any(observed_quantity((before,), i)[1] for i in range(5))
            and type(before.verified_counts) is tuple and len(before.verified_counts) == 5
            and all(before.verified_counts[i] is True and before.badges[i] is True
                    and type(before.counts[i]) is int and 0 < before.counts[i] <= 99999
            for i in (index, index+1)) and all(len(_pairs(v, v)) == 5 for v in before.views))


def summary(effect):
    result = {"same":"当前五行未变", "down":"图案顺序未变，高亮下移一行",
              "up":"图案顺序未变，高亮上移一行", "forward":"列表向上滚动了一行",
              "backward":"列表向下滚动了一行"}.get(effect, "无法确认翻页或高亮变化")
    return result + "。未核实全部卡种与品级，禁止投掷。"
