"""星结卡菜单的独立只读复核。无状态，不保留图片，不生成清单或投卡许可。

位置沿用 card_menu 的 1080p 参考坐标。单帧缺证和明确冲突分开报告，
后者不能靠多数投票覆盖。颜色、槽位、数量均不用于指定卡种。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import lru_cache
from hashlib import blake2b
import re

import cv2
import numpy as np

from src.kibo.card_menu import MenuRead, clear_card_menu, expanded_row, expected_rows, spacing_row
from src.kibo.capture_cards import forbidden_card


_DIGITS = re.compile(r"0|[1-9][0-9]{0,4}")
_KINDS = ("standard", "gold", "rainbow")


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class CardReference:
    """外部人工核验的卡片内图及完整名称。必须显式标注可信，不能取自待测帧自证。"""

    name: str
    kind: str
    icon: np.ndarray
    verified: bool = False
    rarity: int | None = None


@dataclass(frozen=True, slots=True)
class NumberEvidence:
    """通过的读数、支持视图数和独立的冲突标志。空白、弱证或截断均为未知。"""

    value: int | None = field(default=None, repr=False)
    support: int = 0
    conflict: bool = False
    guarded: bool = False


@dataclass(frozen=True, slots=True)
class IdentityEvidence:
    """完整名称和图案互证才给出卡种候选。彩色及其疑似命中一律排除。"""

    name: str | None = field(default=None, repr=False)
    kind: str | None = field(default=None, repr=False)
    visible: bool = False
    named: bool = False
    matched: bool = False
    excluded: bool = False
    conflict: bool = False
    shape_score: float = 0.
    edge_score: float = 0.
    margin: float = 0.
    rarity: int | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class CardEvidence:
    """仅本帧的证据。主读数不会被补入第二证据，不能把两份相同输入算作两帧。"""

    rows: tuple[int, ...]
    selected: int
    badges: tuple[NumberEvidence, ...]
    quantities: tuple[NumberEvidence, ...]
    identities: tuple[IdentityEvidence, ...]
    executable: bool = field(default=False, init=False)

    @property
    def slots(self):
        return tuple(not badge.conflict and badge.value == index
                     for index, badge in enumerate(self.badges, 1))

    @property
    def counts(self):
        return tuple(number.value if confirmed and not number.conflict else None
                     for number, confirmed in zip(self.quantities, self.slots))

    @property
    def conflict(self):
        return any(item.conflict for item in self.badges + self.quantities + self.identities)

    def summary(self):
        return dict(badges=sum(self.slots), quantities=sum(value is not None for value in self.counts),
                    identities=sum(item.kind is not None for item in self.identities),
                    conflicts=sum(any(part.conflict for part in line) for line in
                                  zip(self.badges, self.quantities, self.identities)))


def _score(value):
    return (isinstance(value, (int, float, np.integer, np.floating))
            and not isinstance(value, bool) and 0 <= value <= 1)


def _menu(image, recognize):
    try:
        return clear_card_menu(recognize(image, cls=False)[0])
    except (IndexError, TypeError, ValueError, RuntimeError, cv2.error):
        return False


def _layout(rows, selected):
    return (type(selected) is int and 1 <= selected <= 5
            and isinstance(rows, (list, tuple)) and len(rows) == 5
            and all(type(row) is int and abs(row - expected) <= 5
                    for row, expected in zip(rows, expected_rows(selected))))


def _positions(image, rows, selected):
    """主识别缺行时，展开框只定位候选区域，各编号仍须逐个独立读出。"""
    if selected is not None and (type(selected) is not int or not 1 <= selected <= 5):
        raise ValueError("展开行不合法")
    if rows is not None and (type(rows) not in (tuple, list) or len(rows) not in (0, 5)):
        raise ValueError("行位置不完整")
    if selected is not None and not rows:
        raise ValueError("指定展开行须同时提供五行位置")
    candidates = []
    for index in range(1, 6):
        if selected is not None and index != selected:
            continue
        trial = tuple(rows) if rows else expected_rows(index)
        if _layout(trial, index) and expanded_row(image, trial) == index:
            candidates.append((trial, index))
    if len(candidates) != 1:
        raise ValueError("无法核实唯一展开行")
    return candidates[0]


def _patch(image, column, row, half_width, half_height):
    scale = image.shape[0] / 1080
    left, top = round((column - half_width) * scale), round((row - half_height) * scale)
    right, bottom = round((column + half_width) * scale), round((row + half_height) * scale)
    return cv2.resize(image[top:bottom, left:right], (half_width * 2, half_height * 2),
                      interpolation=cv2.INTER_CUBIC)


@dataclass(frozen=True, slots=True, repr=False)
class _Line:
    box: tuple[int, int, int, int]
    length: int
    ink: np.ndarray
    gray: np.ndarray


def _components(mask, badge):
    """先看整条数字带，避免将邻位被裁掉的多位数误当作一位。"""
    height, width = mask.shape
    components = cv2.connectedComponentsWithStats(mask, connectivity=8)[2][1:]
    parts = []
    for left, top, span, extent, area in components:
        if abs(top + extent / 2 - height / 2) > 5 or abs(left + span / 2 - width / 2) > (8 if badge else 28):
            continue
        if not (2 <= span <= 18 and 8 <= extent <= 21 and area >= 12):
            continue
        if left <= 0 or top <= 0 or left + span >= width or top + extent >= height:
            return None
        parts.append((int(left), int(top), int(span), int(extent)))
    if not 1 <= len(parts) <= (1 if badge else 5):
        return None
    parts.sort()
    left = parts[0][0]
    right = max(start + span for start, top, span, extent in parts)
    top = min(start for left_edge, start, span, extent in parts)
    bottom = max(start + extent for left_edge, start, span, extent in parts)
    if (not 9 <= bottom - top <= 20 or abs((top + bottom - height) / 2) > 4
            or abs((left + right - width) / 2) > 4 or not .20 <= (right - left) / (bottom - top) / len(parts) <= 1.07):
        return None
    if any(extent < .72 * (bottom - top) for start, upper, span, extent in parts):
        return None
    if any(not 0 <= following[0] - previous[0] - previous[2] <= 6
           for previous, following in zip(parts, parts[1:])):
        return None
    region = mask[top:bottom, left:right]
    if not .16 <= region.mean() <= .84:
        return None
    return (left, top, right, bottom), len(parts)


def _line(crop, badge):
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    height, width = gray.shape
    center = gray[height // 2 - 9:height // 2 + 9, width // 2 - 10:width // 2 + 10]
    low, high = np.percentile(center, (12, 96))
    if high - low < 24:
        return None
    # 灰度和最亮通道分别寻找一段稳定阈值区间，卡图的高光不能单独作为数字。
    candidates = []
    for channel in (gray, crop.max(axis=2)):
        core = channel[height // 2 - 9:height // 2 + 9, width // 2 - 10:width // 2 + 10]
        lower, upper = np.percentile(core, (10, 96))
        variants = []
        for threshold in np.linspace(lower + (upper - lower) * .08, upper, 42, endpoint=False):
            mask = (channel > threshold).astype(np.uint8)
            result = _components(mask, badge)
            if result is not None:
                box, length = result
                variants.append((box, length, mask))
        if len(variants) < 3:
            continue
        box, length, mask = variants[len(variants) // 2]
        stable = [entry for entry in variants if entry[1] == length
                  and max(abs(value - other) for value, other in zip(entry[0], box)) <= 2]
        if len(stable) < 3:
            continue
        left, top, right, bottom = box
        candidates.append(_Line(box, length, mask[top:bottom, left:right] * 255,
                                channel[top:bottom, left:right]))
    if not candidates:
        return None
    primary = candidates[0]
    if any(other.length != primary.length or max(abs(first - second) for first, second in
           zip(primary.box, other.box)) > 2 for other in candidates[1:]):
        return None
    left, top, right, bottom = primary.box
    spread = np.ptp(crop[top:bottom, left:right], axis=2)
    if np.mean(spread > 105) > .075 or np.mean(spread[primary.ink > 0] > 95) > .08:
        return None
    # 彩色块覆盖和黑条截断都不可退化成短数字。
    if not primary.ink.any(axis=1).all():
        return None
    return primary


def _views(line):
    # 两类输入共享完整边界，避免依靠缩小裁剪取得虚假的一致结果。
    contrast = cv2.normalize(line.gray, None, 0, 255, cv2.NORM_MINMAX)
    for source in (contrast, line.ink):
        height, width = source.shape
        for padding, ratio, reverse in ((15, 1., False), (21, 1., True),
                                        (10, 1.12, False), (16, 1.12, True)):
            larger = cv2.resize(source, (round(width * 80 * ratio / height), 80),
                                interpolation=cv2.INTER_CUBIC)
            larger = cv2.copyMakeBorder(larger, 12, 12, padding, padding, cv2.BORDER_CONSTANT, value=0)
            yield cv2.cvtColor(255 - larger if reverse else larger, cv2.COLOR_GRAY2BGR)


def _agreement(line, predictions, expected=None):
    if len(predictions) != 8:
        return NumberEvidence(conflict=True)
    accepted = []
    for index, pair in enumerate(predictions):
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return NumberEvidence(conflict=True)
        text, score = pair
        if type(text) is not str or not _score(score):
            return NumberEvidence(conflict=True)
        text = text.strip()
        if score < .95 or not text:
            continue
        if (not _DIGITS.fullmatch(text) or len(text) != line.length
                or (expected is not None and int(text) != expected)):
            return NumberEvidence(conflict=True)
        accepted.append((index, int(text)))
    if len({value for index, value in accepted}) > 1:
        return NumberEvidence(conflict=True)
    if (len(accepted) < 5 or len({index // 4 for index, value in accepted}) != 2
            or len({index % 2 for index, value in accepted}) != 2):
        return NumberEvidence(support=len(accepted))
    return NumberEvidence(accepted[0][1], len(accepted))


def _numbers(lines, recognize, badge):
    """每次只提交同一行的八个视图，避免跨行错序。缺行不改变其余编号。"""
    readings = []
    for index, line in enumerate(lines, 1):
        if line is None:
            readings.append(NumberEvidence())
            continue
        try:
            predictions = recognize(list(_views(line)), cls=False, det=False)[0]
        except Exception:
            # 识别后端也可能抛出自己的异常。只标记本行，不把异常文本带入结果。
            predictions = None
        if not isinstance(predictions, (list, tuple)):
            readings.append(NumberEvidence(conflict=True))
            continue
        readings.append(_agreement(line, predictions, index if badge else None))
    return tuple(readings)


@lru_cache(maxsize=8)
def _guard(character):
    """仅缓存人工绘制的左右校验字符，绝不缓存输入画面。"""
    canvas = np.zeros((140, 120), np.uint8)
    cv2.putText(canvas, character, (10, 105), cv2.FONT_HERSHEY_DUPLEX, 3.8, 255, 6, cv2.LINE_AA)
    left, top, width, height = cv2.boundingRect(canvas)
    return cv2.resize(canvas[top:top + height, left:left + width], (64, 96))


def _guard_views(line):
    """让单个字形置于已知数字之间。校验位不参与库存，禁止从长串截取。"""
    gray = cv2.normalize(line.gray, None, 0, 255, cv2.NORM_MINMAX)
    height, width = gray.shape
    gap = np.zeros((96, 12), np.uint8)
    for method in (cv2.INTER_CUBIC, cv2.INTER_LINEAR):
        for ratio in (.70, .88, 1.08):
            enlarged = cv2.resize(gray, (round(width * 6 * ratio), height * 6), interpolation=method)
            scaled = cv2.resize(enlarged, (round(enlarged.shape[1] * 96 / enlarged.shape[0]), 96),
                                interpolation=cv2.INTER_CUBIC)
            for left, right in (("2", "7"), ("9", "4"), ("5", "8"), ("3", "6")):
                context = np.hstack((_guard(left), gap, scaled, gap, _guard(right)))
                padded = cv2.copyMakeBorder(context, 17, 17, 12, 12, cv2.BORDER_CONSTANT, value=0)
                for reverse in (False, True):
                    image = cv2.cvtColor(255 - padded if reverse else padded, cv2.COLOR_GRAY2BGR)
                    yield (method, ratio, left, right, reverse), image


def _single_digit(line, recognize):
    left, top, right, bottom = line.box
    if (line.length != 1 or abs((left + right) / 2 - 35) > 3 or not 9 <= bottom - top <= 19
            or not .22 <= (right - left) / (bottom - top) <= .96 or np.ptp(line.gray) < 24
            or not .20 <= np.mean(line.ink > 0) <= .80):
        return NumberEvidence()
    markers, views = zip(*_guard_views(line))
    try:
        results = recognize(list(views), cls=False, det=False)[0]
        if not isinstance(results, (tuple, list)) or len(results) != len(views):
            return NumberEvidence(conflict=True)
    except (IndexError, TypeError, ValueError, RuntimeError, cv2.error):
        return NumberEvidence(conflict=True)
    votes = set()
    supported = []
    for marker, pair in zip(markers, results):
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2 or type(pair[0]) is not str
                or not _score(pair[1])):
            return NumberEvidence(conflict=True)
        text, score = pair
        text = text.strip()
        if score < .95 or not text.startswith(marker[2]) or not text.endswith(marker[3]):
            continue
        if not re.fullmatch("[0-9]{3}", text):
            continue
        votes.add(int(text[1]))
        if score >= .965:
            supported.append(marker)
    if len(votes) > 1:
        return NumberEvidence(conflict=True)
    for method in (cv2.INTER_CUBIC, cv2.INTER_LINEAR):
        group = [marker for marker in supported if marker[0] == method]
        if (len(group) < 6 or len({marker[1] for marker in group}) < 2
                or len({marker[2] for marker in group}) < 3 or len({marker[4] for marker in group}) < 2):
            return NumberEvidence()
    return NumberEvidence(votes.pop(), len(supported), guarded=True)


def _read_lines(frame, rows, selected, recognize, badge):
    def bands(source):
        result = []
        for index, row in enumerate(rows, 1):
            active = index == selected
            # 展开行的数量略靠图案左侧。偏右会丢掉完整三位数，只剩高阈值下的末两位。
            column = 43 if badge else 140 if active else 127
            center = row + (0 if badge else 43 if active else 36)
            crop = _patch(source, column, center, 19 if badge else 35, 18)
            result.append(_line(crop, badge))
        return result

    original = bands(frame)
    readings = list(_numbers(original, recognize, badge))
    # 单一预处理已有读数时保留弱证，不能让补读覆盖尚未核实的结果。
    unresolved = [index for index, item in enumerate(readings)
                  if item.value is None and not item.conflict and item.support == 0]
    if not unresolved:
        return tuple(readings)
    # 仅重新采样左侧栏，保持坐标比例。不同尺度不是不同帧。
    height = 1080 if frame.shape[0] < 900 else 900
    cropped = frame[:, :frame.shape[1] // 4]
    alternate = bands(cv2.resize(cropped, (height * 4 // 9, height)))
    retries = [line if index in unresolved else None for index, line in enumerate(alternate)]
    extra = _numbers(retries, recognize, badge)
    for index in unresolved:
        line = alternate[index]
        if line is None:
            continue
        initial = original[index]
        if initial is not None and initial.length != line.length:
            readings[index] = NumberEvidence(conflict=True)
            continue
        number = extra[index]
        if (not badge and number.value is None and not number.conflict
                and number.support == 0 and line.length == 1):
            number = _single_digit(line, recognize)
        readings[index] = number
    return tuple(readings)


def _icon_features(icon):
    """只比较亮度结构和边缘，不把色相或行号作为正向卡种证据。"""
    if (not isinstance(icon, np.ndarray) or icon.dtype != np.uint8 or icon.ndim != 3
            or icon.shape[2] != 3 or not 24 <= min(icon.shape[:2]) <= max(icon.shape[:2]) <= 512):
        return None
    gray = cv2.cvtColor(cv2.resize(icon, (48, 48), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (3, 3), .8)
    if np.std(gray) < 12:
        return None
    edges = cv2.Canny(gray, 35, 95)
    if not .026 <= np.mean(edges > 0) <= .34:
        return None
    shape = gray.astype(np.float32)
    shape -= cv2.GaussianBlur(shape, (0, 0), 5)
    norm = float(np.linalg.norm(shape))
    if norm < 1:
        return None
    return shape / norm, edges


def _multicolor(icon):
    # 只作保守排除。未触发此条件也不能证明普通卡或金卡。
    hue, saturation, intensity = cv2.split(cv2.cvtColor(icon, cv2.COLOR_BGR2HSV))
    vivid = hue[(saturation > 104) & (intensity >= 105)]
    if len(vivid) < .10 * hue.size:
        return False
    bins = np.bincount(vivid // 20, minlength=9)
    return np.count_nonzero(bins > .075 * len(vivid)) >= 4


def _similarity(observed, known):
    shape, edges = observed
    template, boundary = known
    kernel = np.ones((3, 3), np.uint8)
    overlap = np.count_nonzero(edges & cv2.dilate(boundary, kernel))
    overlap += np.count_nonzero(boundary & cv2.dilate(edges, kernel))
    return float(np.sum(shape * template).clip(-1, 1)), overlap / (
        np.count_nonzero(edges) + np.count_nonzero(boundary)
    )


def _catalog(references):
    if not isinstance(references, (list, tuple)) or len(references) > 32:
        raise ValueError("参考卡片无效")
    catalog = {}
    for item in references:
        if (type(item) is not CardReference or item.verified is not True or item.kind not in _KINDS
                or (item.rarity is not None and (type(item.rarity) is not int or item.rarity < 0))
                or type(item.name) is not str or not item.name.endswith("星结卡")
                or not 4 <= len(item.name) <= 24 or item.name != item.name.strip()
                or not item.name.isprintable() or item.name in catalog
                or (forbidden_card(item.name) and item.kind != "rainbow")):
            raise ValueError("参考卡片缺证或冲突")
        features = _icon_features(item.icon)
        if features is None:
            raise ValueError("参考图案无法核实")
        catalog[item.name] = (item.kind, features, item.rarity)
    return catalog


def _identity(icon, catalog, labels):
    features = _icon_features(icon)
    values = set()
    excluded = bool(_multicolor(icon))
    for pair in labels:
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2 or type(pair[0]) is not str
                or not _score(pair[1])):
            return IdentityEvidence(conflict=True, excluded=True)
        name = pair[0].strip()
        # 弱读数不能确认卡种，但一旦疑似禁用卡也不能丢弃。
        if name:
            excluded |= forbidden_card(name) or (name in catalog and catalog[name][0] == "rainbow")
            if pair[1] >= .95:
                values.add(name)
    named = len(labels) == 2 and len(values) == 1 and all(
        text.strip() in catalog and score >= .97 for text, score in labels
    )
    evidence = IdentityEvidence(visible=features is not None, named=named, excluded=excluded,
                                conflict=len(values) > 1)
    if features is None or not catalog:
        return evidence
    scores = []
    for name, (kind, known, _) in catalog.items():
        shape, edges = _similarity(features, known)
        if kind == "rainbow" and shape >= .74 and edges >= .66:
            excluded = True
        scores.append(((shape + edges) / 2, shape, edges, name))
    scores.sort(reverse=True)
    best, shape, edges, candidate = scores[0]
    margin = best - scores[1][0] if len(scores) >= 2 else 0.
    matched = shape >= .89 and edges >= .82 and margin >= .095
    conflict = evidence.conflict or bool(matched and values and values != {candidate})
    kind = catalog[candidate][0]
    # 参考库必须含已核实的禁用卡，以便同时复核负例。
    complete = any(item[0] == "rainbow" for item in catalog.values())
    supported = (matched and named and complete and not conflict and not excluded
                 and kind != "rainbow" and values == {candidate})
    return replace(evidence, name=candidate if supported else None, kind=kind if supported else None,
                   rarity=catalog[candidate][2] if supported else None,
                   shape_score=shape, edge_score=edges, matched=matched, margin=margin,
                   conflict=conflict, excluded=bool(excluded))


def _read_names(frame, recognize, rows, regions):
    if regions is None:
        return ((),) * 5
    if not isinstance(regions, (list, tuple)) or len(regions) != 5:
        raise ValueError("名称区域须与五行对应")
    crops = []
    indices = []
    for index, (region, row) in enumerate(zip(regions, rows)):
        if region is None:
            continue
        if (not isinstance(region, (list, tuple)) or len(region) != 4
                or any(type(value) is not int for value in region)):
            raise ValueError("名称区域坐标无效")
        left, top, right, bottom = region
        if (not 180 <= left < right <= 960 or not 40 <= right - left <= 520
                or not row - 48 <= top < bottom <= row + 48 or not 12 <= bottom - top <= 64):
            raise ValueError("名称与卡片行位置不符")
        scale = frame.shape[0] / 1080
        crop = frame[round(top * scale):round(bottom * scale), round(left * scale):round(right * scale)]
        color = cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
        gray = cv2.cvtColor(color, cv2.COLOR_BGR2GRAY)
        binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]
        crops.extend((color, cv2.cvtColor(binary, cv2.COLOR_GRAY2BGR)))
        indices.append(index)
    result = [()] * 5
    if crops:
        try:
            pairs = recognize(crops, cls=False, det=False)[0]
            if not isinstance(pairs, (tuple, list)) or len(pairs) != len(crops):
                raise ValueError
        except (IndexError, ValueError, TypeError, RuntimeError, cv2.error):
            pairs = [None] * len(crops)
        for offset, index in enumerate(indices):
            result[index] = pairs[2 * offset:2 * offset + 2]
    return tuple(result)


def _check_primary(primary, frame, rows, selected):
    if primary is None:
        return
    if (not isinstance(primary, MenuRead) or type(primary.fingerprint) is not bytes
            or primary.fingerprint != blake2b(np.ascontiguousarray(frame), digest_size=16).digest()
            or type(primary.counts) is not tuple or len(primary.counts) != 5
            or any(value is not None and (type(value) is not int or not 0 <= value <= 99999)
                   for value in primary.counts)
            or type(primary.slots) is not tuple or len(primary.slots) != 5
            or any(type(slot) is not bool for slot in primary.slots)
            or (primary.selected is not None and (type(primary.selected) is not int or primary.selected != selected))
            or type(primary.rows) is not tuple or (primary.rows and (
                not _layout(primary.rows, selected)
                or any(abs(first - second) > 4 for first, second in zip(rows, primary.rows))))):
        raise ValueError("主证据与当前画面不一致")


def inspect_card_evidence(frame, recognize, rows=(), selected=None, *, primary=None,
                          references=(), name_regions=None):
    """输入完整 BGR、现有 onnxocr 的 ocr、五个参考行中心与展开行（1 起算）。

    先核对菜单标题和唯一展开框。传入同帧 MenuRead 时交叉检查，冲突保留未知。
    若有同排名称，可传五个 1080p 参考框 (左, 上, 右, 下)，缺失用 None。
    参考卡图取中心图案，排除编号和库存。无可信参考库或名称时仅返回结构证据。
    """
    if (type(frame) is not np.ndarray or frame.dtype != np.uint8 or frame.ndim != 3
            or frame.shape[2] != 3 or not 720 <= frame.shape[0] <= 2160
            or frame.shape[1] * 9 != frame.shape[0] * 16 or not callable(recognize)):
        raise ValueError("需要完整的 16∶9 彩色画面和本机识别器")
    image = cv2.resize(frame, (1920, 1080))
    if not _menu(image, recognize):
        raise ValueError("无法核实菜单")
    if isinstance(primary, MenuRead) and primary.diagnostic:
        # 实测编号中心和理论中心相差几像素，可能刚好裁掉亮框。
        # 独立复核仍须在标准布局上找到唯一亮框，不把间距本身当作第二份证据。
        if (not _layout(rows, selected) or spacing_row(rows) != selected
                or primary.rows != tuple(rows) or primary.selected != selected
                or primary.slots != (True,) * 5 or any(primary.conflicts)):
            raise ValueError("无法复核选卡行距")
        _check_primary(primary, frame, rows, selected)
        rows, highlighted = _positions(image, (), None)
        if highlighted != selected:
            raise ValueError("选卡亮框与编号位置不符")
    else:
        rows, selected = _positions(image, rows, selected)
        _check_primary(primary, frame, rows, selected)
    catalog = _catalog(references)
    icons = []
    for index, row in enumerate(rows, 1):
        active = index == selected
        column = 141 if active else 127
        radius = 34 if active else 27
        icons.append(_patch(frame, column, row - 6, radius, radius))
    badges = _read_lines(frame, rows, selected, recognize, True)
    quantities = list(_read_lines(frame, rows, selected, recognize, False))
    if primary is not None:
        for index, (number, original) in enumerate(zip(quantities, primary.counts)):
            if number.value is not None and original is not None and number.value != original:
                quantities[index] = replace(number, value=None, conflict=True)
    names = _read_names(frame, recognize, rows, name_regions)
    identities = [_identity(icon, catalog, labels) for icon, labels in zip(icons, names)]
    # 第五槽只作额外否决。换页或换序后，其他行仍逐一检查禁用卡。
    identities[4] = replace(identities[4], excluded=True, name=None, kind=None, rarity=None)
    return CardEvidence(rows, selected, badges, tuple(quantities), tuple(identities))


def audit_series(frames, recognize, *, references=(), name_regions=None):
    """三张独立同屏画面，只返回覆盖数。临时遮挡或换序不能由另两帧补票。"""
    from src.kibo import card_pages
    if not isinstance(frames, (list, tuple)) or len(frames) != 3:
        raise ValueError("需要三张不同的星结卡画面")
    views = [card_pages.snapshot(image) for image in frames]
    if len({v.fingerprint for v in views}) != 3 or any(
            not card_pages._stable(views[i], views[j]) for i, j in ((0, 1), (1, 2), (0, 2))):
        raise ValueError("画面重复、图案或高亮行发生变化")
    evidence = [inspect_card_evidence(image, recognize, references=references, name_regions=name_regions)
                for image in frames]
    if any(e.conflict or e.selected != views[0].selected for e in evidence):
        raise ValueError("多帧星结卡证据冲突")
    badges = quantities = identities = rarities = 0
    for i in range(5):
        if not all(e.slots[i] for e in evidence):
            continue
        badges += 1
        numbers = {e.counts[i] for e in evidence}
        if len(numbers) != 1 or None in numbers:
            continue
        quantities += 1
        cards = [e.identities[i] for e in evidence]
        if i == 4 or any(c.excluded or not c.kind or not c.name for c in cards):
            continue
        if len({(c.name, c.kind, c.rarity) for c in cards}) == 1:
            identities += 1
            rarities += int(cards[0].rarity is not None)
    return dict(badges=badges, quantities=quantities, identities=identities, rarities=rarities,
                executable=False)
