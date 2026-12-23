"""只读诊断星结卡菜单。行号不代表卡种，缺失数字不代表没有库存。"""
from dataclasses import dataclass, field, replace
from hashlib import blake2b
from math import isfinite
import re

import cv2
import numpy as np
from src.kibo.capture_cards import CardWheel


class MenuProblem(ValueError):
    """只含固定的可展示说明，不拼接实机文字或数量。"""


class CardObstruction(MenuProblem):
    """图案可能被覆盖，允许报告同屏读数，不可再比较页面或操作。"""

    def __init__(self, message="星结卡图案可能被遮挡。", *, row=None):
        super().__init__(message)
        self.row = row if type(row) is int and 1 <= row <= 5 else None


@dataclass(frozen=True)
class MenuRead:
    slots: tuple
    counts: tuple
    selected: int | None = None
    rows: tuple = ()
    fingerprint: bytes = b""
    wheel: CardWheel | None = None
    missing: tuple = ()
    diagnostic: bool = False
    conflicts: tuple = ()
    identities: tuple = ()
    direct_counts: tuple = ()
    # 只有实际主读和独立字形都确认同一行才允许用作操作依据。
    verified_counts: tuple = ()
    # 单路读到、未核实编号的数字只用于发现矛盾，禁止补入可用库存。
    veto_counts: tuple = field(default=(), repr=False)
    excluded_rows: tuple = ()

    def _valid_exclusions(self):
        return (type(self.excluded_rows) is tuple and len(self.excluded_rows) in (0, 5)
                and all(type(flag) is bool for flag in self.excluded_rows))

    def verified(self, index):
        return (type(index) is int and 0 <= index < 5
                and type(self.verified_counts) is tuple and len(self.verified_counts) == 5
                and self.verified_counts[index] is True and self.diagnostic is False
                and not any(self.conflicts) and len(self.slots) == len(self.counts) == 5
                and self.slots[index] is True and type(self.counts[index]) is int
                and 0 <= self.counts[index] <= 99999
                and (self.missing == () or (len(self.missing) == 5 and self.missing[index] is False)))

    def summary(self):
        read = sum(count is not None for count in self.counts)
        selected = "仅定位展开行" if self.diagnostic else "检测到选中框" if self.selected else "选中行未确认"
        blocked = f"{_lines(self.excluded_rows)}已排除。" if any(self.excluded_rows) else ""
        return (f"快捷编号识别 {sum(self.slots)}/5，数量读到 {read}/5，{selected}。{blocked}"
                "尚未核实卡种，禁止投掷。")

    def can_probe(self, expected):
        wheel = self.wheel
        if (self.diagnostic is not False or any(self.conflicts) or self.slots != (True,)*5
                or not self._valid_exclusions() or any(self.excluded_rows[:2])
                or not all(value is True for value in self.slots)
                or type(expected) is not int or expected not in (1, 2)
                or type(self.selected) is not int or self.selected != expected
                or type(wheel) is not CardWheel or not wheel.complete()
                or len(wheel.cards) != 5 or wheel.selected != wheel.cards[expected-1].key
                or self.identities != tuple(card.key for card in wheel.cards)
                or not all(self.verified(i) for i in range(5))
                or any(type(value) is not int for value in self.counts)
                or self.counts != tuple(card.count for card in wheel.cards)):
            return False
        return all(card.kind == "standard" and card.count > 0 for card in wheel.cards[:2])


def expected_rows(selected):
    return tuple(305+112*(index-1)+(0 if index < selected else 28 if index == selected else 56)
                 for index in range(1, 6))


def badges(image, recognize):
    observations = {index: [] for index in range(1, 6)}
    for top, scale, bright in ((195, 2, False), (230, 3, False), (279, 2, False),
                               (256, 3, True), (270, 2, True), (230, 3, True),
                               (200, 3, True), (245, 3, True)):
        panel = image[top:top+650, :90]
        # 12-20 实测亮雪地背景：第 1 行编号只在一部分增亮档位里读得出，多给两档增亮取样。只读编号，不改判定门槛。
        if bright:
            gray = cv2.cvtColor(panel, cv2.COLOR_BGR2GRAY)
            boosted = np.clip((gray.astype(np.float32)-120)*255/135, 0, 255).astype(np.uint8)
            panel = cv2.cvtColor(boosted, cv2.COLOR_GRAY2BGR)
        panel = cv2.resize(panel, None, fx=scale, fy=scale,
                           interpolation=cv2.INTER_CUBIC if bright else cv2.INTER_LINEAR)
        seen = set()
        for points, (text, score) in recognize(panel, cls=False)[0]:
            if not .90 <= score <= 1. or not re.fullmatch("[1-5]", text.strip()):
                continue
            east, south = np.asarray(points, dtype=float).mean(axis=0)/scale
            index = int(text)
            if abs(east-43) <= 9 and 290 <= south+top <= 845:
                if index in seen:
                    return ()
                seen.add(index)
                observations[index].append(float(south+top))
        if all(len(values) >= 2 for values in observations.values()):
            if any(max(values)-min(values) > 4 for values in observations.values()):
                return ()
            return tuple(round(float(np.median(values))) for values in observations.values())
    return ()


def spacing_row(rows):
    """五个编号都读到时，按实测编号位置反推展开的是哪一行：展开行之后的编号会整体下移。

    只有恰好一种排布与五个读数都相差 4 像素以内才采信。编号读不全时不推断。
    """
    if len(rows) != 5:
        return None
    hits = [selected for selected in range(1, 6)
            if max(abs(a - b) for a, b in zip(rows, expected_rows(selected))) <= 4]
    return hits[0] if len(hits) == 1 else None


def expanded_row(image, rows):
    if len(rows) != 5:
        return None
    expanded = []
    for index, top in enumerate(rows, 1):
        band = image[top-57:top+50, 60:210]
        if band.shape[:2] != (107, 150):
            return None
        hsv = cv2.cvtColor(band, cv2.COLOR_BGR2HSV)
        light = (hsv[:, :, 1] < 50) & (cv2.cvtColor(band, cv2.COLOR_BGR2GRAY) > 190)
        columns = light.sum(axis=0)
        if max(columns[25:52]) >= 25 and max(columns[96:124]) >= 23:
            expanded.append(index)
    if len(expanded) != 1:
        return None
    selected = expanded[0]
    if all(abs(measured-expected) <= 5 for measured, expected in zip(rows, expected_rows(selected))):
        return selected
    return None


def stable_menu(readings):
    if not isinstance(readings, (list, tuple)) or len(readings) < 3:
        return None
    first = readings[0]
    if not isinstance(first, MenuRead) or type(first.selected) is not int or not 1 <= first.selected <= 5:
        return None
    seen = set()
    for item in readings:
        if (not isinstance(item, MenuRead) or item.diagnostic is not False or any(item.conflicts)
                or type(item.selected) is not int or item.selected != first.selected
                or type(item.fingerprint) is not bytes or len(item.fingerprint) != 16 or item.fingerprint in seen
                or item.wheel != first.wheel or item.identities != first.identities
                or not item._valid_exclusions() or item.excluded_rows != first.excluded_rows
                or type(item.verified_counts) is not tuple or len(item.verified_counts) not in (0,5)
                or any(type(value) is not bool for value in item.verified_counts)
                or item.verified_counts != first.verified_counts or item.missing != first.missing
                or len(item.slots) != 5 or not all(slot is True for slot in item.slots)
                or len(item.counts) != 5 or item.counts != first.counts
                or any(value is not None and (type(value) is not int or value < 0) for value in item.counts)
                or len(item.rows) != 5 or any(type(value) is not int or abs(value-expected) > 5
                                             for value, expected in zip(item.rows, expected_rows(item.selected)))):
            return None
        seen.add(item.fingerprint)
    return None if any(observed_quantity(readings, i)[1] for i in range(5)) else first


def observed_quantity(readings, index):
    """保留同位置的单次读数以供否决。空白没有票，异常值与相异值均有冲突。"""
    if type(index) is not int or not 0 <= index < 5:
        return None, True
    seen = None
    for item in readings:
        if type(item.veto_counts) is not tuple:
            return None, True
        groups = (item.counts, item.veto_counts) if item.veto_counts else (item.counts,)
        for numbers in groups:
            if type(numbers) is not tuple or len(numbers) != 5:
                return None, True
            value = numbers[index]
            if value is None:
                continue
            if type(value) is not int or not 0 <= value <= 99999 or seen not in (None, value):
                return None, True
            seen = value
    return seen, False


def menu_quality(readings):
    """只汇总同一布局、互异画面中逐行一致的读数。不能由各帧总数取最小值。"""
    def badge(item, i):
        return len(item.slots) == 5 and item.slots[i] is True

    def quantity(item, i):
        if badge(item, i) and len(item.counts) == 5:
            value = item.counts[i]
            if type(value) is int and 0 <= value <= 99999:
                return value
        return None

    distinct = (len(readings) >= 3
                and all(type(item.fingerprint) is bytes and len(item.fingerprint) == 16 for item in readings)
                and len({item.fingerprint for item in readings}) == len(readings))
    layout = (distinct and all(type(item.selected) is int and 1 <= item.selected <= 5
               and item.selected == readings[0].selected and len(item.rows) == 5
               and all(type(a) is int and abs(a-b) <= 5 for a, b in zip(item.rows, expected_rows(item.selected)))
               for item in readings))
    slots = numbers = conflicts = verified = 0
    if layout:
        for index in range(5):
            values = {quantity(item, index) for item in readings}
            _, inconsistent = observed_quantity(readings, index)
            disputed = (inconsistent or any(item.conflicts and
                         (len(item.conflicts) != 5 or item.conflicts[index]) for item in readings))
            conflicts += int(disputed)
            if all(badge(item, index) for item in readings):
                slots += 1
                if not disputed and None not in values and len(values) == 1:
                    numbers += 1
                    verified += int(all(item.verified(index) for item in readings))
    return dict(badges=[sum(badge(item, i) for i in range(5)) for item in readings],
                highlight=[item.selected is not None and not item.diagnostic for item in readings],
                quantities=[sum(quantity(item, i) is not None for i in range(5)) for item in readings],
                same_selection=layout and all(not item.diagnostic for item in readings),
                same_counts=numbers == 5, distinct=distinct, same_layout=layout,
                agreed_badges=slots, agreed_quantities=numbers, verified_quantities=verified, conflicts=conflicts)


def _lines(flags):
    """只有枚举产生的 1 至 5 行号能进入界面。"""
    lines = [str(i) for i, bad in enumerate(flags, 1) if bad and i <= 5]
    if not lines:
        return "列表"
    return "第" + "、".join(lines) + "行" if len(lines) < 5 else "全部五行"


def reading_detail(readings):
    """同一屏上不可互相覆盖的失败原因。仅生成固定说明，不提供补读值或翻页资格。"""
    try:
        return _reading_detail(readings)
    except Exception:
        # 附加提示不能取代原有拒绝或生成成功结果。
        return ""


def _reading_detail(readings):
    if (type(readings) not in (tuple, list) or len(readings) != 3
            or not all(type(r) is MenuRead for r in readings)):
        return ""
    for item in readings:
        if (type(item.diagnostic) is not bool or type(item.slots) is not tuple or len(item.slots) != 5
                or type(item.rows) is not tuple or type(item.counts) is not tuple or len(item.counts) != 5
                or any(type(seq) is not tuple or len(seq) not in (0, 5)
                       or any(type(v) is not bool for v in seq)
                       for seq in (item.slots, item.missing, item.conflicts, item.direct_counts, item.verified_counts))):
            return ""
    if not menu_quality(readings)["same_layout"]:
        return ""
    parts = []
    if any(r.diagnostic for r in readings):
        parts.append("主读未稳定确认展开行，副读仅供参考")
    issues = {key: [False]*5 for key in ("读数冲突", "编号缺失", "主读缺字", "主读未双重确认", "独立复读不足", "数量缺失")}
    for i in range(5):
        _, conflict = observed_quantity(readings, i)
        if conflict or any(item.conflicts and item.conflicts[i] for item in readings):
            issues["读数冲突"][i] = True
            continue
        for item in readings:
            if not item.slots[i]:
                issues["编号缺失"][i] = True
            if item.diagnostic:
                if item.counts[i] is None:
                    issues["数量缺失"][i] = True
            elif item.missing and item.missing[i]:
                issues["主读缺字"][i] = True
            elif item.direct_counts and not item.direct_counts[i]:
                issues["主读未双重确认"][i] = True
            elif item.counts[i] is None:
                issues["数量缺失"][i] = True
            elif item.direct_counts and item.verified_counts and not item.verified_counts[i]:
                issues["独立复读不足"][i] = True
    parts.extend(_lines(flags)+label for label, flags in issues.items() if any(flags))
    return "。".join(parts) + "。" if parts else ""


def describe_menu(readings):
    quality = menu_quality(readings)
    if not quality["distinct"]:
        raise MenuProblem("缺少三张不同的选卡画面，禁止投掷。")
    if not quality["same_layout"]:
        raise MenuProblem("选卡布局发生变化，请保持菜单不动。禁止投掷。")
    prefix = "三帧一致" if stable_menu(readings) and quality["same_counts"] else "三帧核对"
    conflicts = quality["conflicts"]
    extra = f"，{conflicts} 行读数冲突" if conflicts else ""
    return (f"{prefix} · 编号 {quality['agreed_badges']}/5，数量 {quality['agreed_quantities']}/5{extra}，"
            f"双重核实 {quality['verified_quantities']}/5。{reading_detail(readings)}卡种与品级未核实，禁止投掷。")


def _local_read(boxes, scale, index):
    """按固定局部坐标检查编号和数量，保留缺字、冲突的区别。"""
    invalid = (False, None, False, True)
    if not isinstance(boxes, (tuple, list)) or not isfinite(scale) or scale <= 0:
        return invalid
    labels = []
    counts = []
    for box in boxes:
        try:
            points, (text, score) = box
            corners = np.asarray(points, dtype=float)/scale
        except (ValueError, TypeError, OverflowError):
            return invalid
        if (corners.shape != (4, 2) or not np.isfinite(corners).all() or type(text) is not str
                or isinstance(score, bool) or not isinstance(score, (int, float, np.integer, np.floating))
                or not 0 <= score <= 1.):
            return invalid
        east, south = corners.mean(axis=0)
        if abs(east-23) < 12 and abs(south-80) < 9:
            if labels or (score >= .90 and text.strip() != str(index)):
                return invalid
            labels.append(text.strip() if .90 <= score <= 1. else None)
        elif 75 < east < 145 and 105 < south < 135:
            digits = text.strip()
            if counts or (score >= .95 and not re.fullmatch(r"0|[1-9][0-9]{0,4}", digits)):
                return labels == [str(index)], None, False, True
            counts.append(int(digits) if score >= .95 else None)
        else:
            continue
        if (corners.min() <= 0 or corners[:, 0].max() >= 225 or corners[:, 1].max() >= 163
                or np.any(np.ptp(corners, axis=0) <= 0)):
            return invalid
    return labels == [str(index)], counts[0] if counts else None, not counts, False


def row_evidence(boxes, scale, index):
    return _local_read(boxes, scale, index)[:3]


def row_read(boxes, scale, index):
    return row_evidence(boxes, scale, index)[:2]


def small_digit(image, recognize):
    crops = []
    for width in (14, 18, 23, 28):
        for height in (9, 12):
            crop = image[12-height:12+height, 28-width:28+width]
            enlarged = cv2.resize(crop, None, fx=5, fy=5, interpolation=cv2.INTER_CUBIC)
            gray = cv2.cvtColor(enlarged, cv2.COLOR_BGR2GRAY)
            binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY+cv2.THRESH_OTSU)[1]
            crops.extend((enlarged, cv2.cvtColor(binary, cv2.COLOR_GRAY2BGR)))
    results = recognize(crops, det=False, cls=False)[0]
    accepted = [(index, text.strip()) for index, (text, score) in enumerate(results)
                if .96 <= score <= 1. and text.strip()]
    votes = [text for _, text in accepted]
    if (len(votes) >= 8 and len(set(votes)) == 1 and re.fullmatch("[0-9]", votes[0])
            and len({index % 2 for index, _ in accepted}) == 2 and any(index >= 8 for index, _ in accepted)):
        return int(votes[0])
    return None


def read_amount(image, recognize, column, row):
    crops = []
    for width in (18, 22, 28):
        for height in (9, 11):
            patch = image[row-height:row+height, column-width:column+width]
            color = cv2.resize(patch, None, fx=5, fy=5, interpolation=cv2.INTER_CUBIC)
            gray = cv2.cvtColor(color, cv2.COLOR_BGR2GRAY)
            light = np.clip((gray.astype(np.float32)-120)*2, 0, 255).astype(np.uint8)
            crops.extend((color, cv2.cvtColor(light, cv2.COLOR_GRAY2BGR)))
    results = recognize(crops, det=False, cls=False)[0]
    if len(results) != len(crops):
        return None
    votes = [(index, text.strip()) for index, (text, score) in enumerate(results)
             if .96 <= score <= 1. and text.strip()]
    numbers = {text for _, text in votes}
    if (len(votes) < 8 or len(numbers) != 1 or len({index % 2 for index, _ in votes}) < 2
            or len({index//4 for index, _ in votes}) < 3):
        return None
    value = numbers.pop()
    return int(value) if re.fullmatch("0|[1-9][0-9]{0,4}", value) else None


def clear_card_menu(boxes):
    """完整标题需要强证据，弱读的交易、登录、更新及确认词也足以否决。"""
    from src.kibo import game_launcher as launch
    from src.kibo.mesh_station import cards_page
    strong, seen = [], []
    for _, (text, score) in boxes:
        if (not isinstance(text, str) or isinstance(score, (bool, np.bool_))
                or not isinstance(score, (int, float, np.integer, np.floating)) or not 0 <= score <= 1):
            return False
        name = "".join(text.split())
        if score >= .85:
            strong.append(name)
        if score >= .5:
            seen.append(name)
    if not cards_page("".join(strong)):
        return False
    text = "".join(seen)
    if not cards_page(text):
        return False
    if seen.count("退出星结模式") == 1:
        text = "".join(label for label in seen if label != "退出星结模式")
    return not (launch._paid(seen) or launch._modal(text) or launch._startup_matches(seen)
                or any(word in text for word in launch._LOGIN_WORDS))


def inspect_menu(frame, recognize, *, require_layout=False):
    if (not isinstance(frame, np.ndarray) or frame.dtype != np.uint8 or frame.ndim != 3
            or frame.shape[2] != 3 or frame.shape[0] < 720 or frame.shape[1]*9 != frame.shape[0]*16):
        raise ValueError("需要 16∶9 的完整游戏画面，至少 720p")
    image = cv2.resize(frame, (1920, 1080))
    try:
        clear = clear_card_menu(recognize(image, cls=False)[0] or ())
    except (IndexError, TypeError, ValueError, RuntimeError, cv2.error):
        clear = False
    if not clear:
        raise MenuProblem("选卡界面有其他提示，已停止核对，禁止投掷。")
    rows = badges(image, recognize)
    selected = expanded_row(image, rows)
    spacing_only = selected is None
    if selected is None:
        selected = spacing_row(rows)
    digest = blake2b(np.ascontiguousarray(frame), digest_size=16).digest()
    if require_layout and selected is None:
        # 不能用默认展开第 1 行的读数补齐实际布局。
        return MenuRead((False,)*5, (None,)*5, rows=rows, fingerprint=digest, diagnostic=True)
    slots, counts, missing, conflicts, direct, partial = [], [], [], [], [], []
    for index, top in enumerate(expected_rows(selected or 1), 1):
        crop = image[top-80:top+83, 20:245]
        reads = []
        for scale in (3, 5):
            enlarged = cv2.resize(crop, None, fx=scale, fy=scale)
            boxes = recognize(enlarged, cls=False)[0]
            reads.append(_local_read(boxes, scale, index))
        observed = {value for _, value, _, _ in reads if value is not None}
        partial.append(next(iter(observed)) if len(observed) == 1 else None)
        conflict = any(bad for _, _, _, bad in reads) or len(observed) > 1
        both = all(found for found, _, _, _ in reads)
        confirmed = not conflict and (both or bool(selected))
        missing.append(all(empty for _, _, empty, _ in reads))
        slots.append(confirmed)
        count = reads[0][1] if confirmed and reads[0][1] == reads[1][1] else None
        direct.append(both and count is not None)
        if confirmed and selected and count is None and all(empty or value is not None
                                                          for _, value, empty, _ in reads):
            active = index == selected
            alternate = read_amount(image, recognize, 141 if active else 127, top+(43 if active else 36))
            if alternate is not None and observed and alternate not in observed:
                conflict = True
            else:
                count = alternate
        conflicts.append(conflict)
        counts.append(count)
    return MenuRead(tuple(slots), tuple(counts), selected, rows, digest, missing=tuple(missing),
                    diagnostic=spacing_only and selected is not None,
                    conflicts=tuple(conflicts), direct_counts=tuple(direct), veto_counts=tuple(partial))


def verify_menu(frame, recognize):
    """同帧复查字形和编号。未知不补零，冲突不取多数，永不由诊断产生可投掷清单。"""
    from .card_evidence import inspect_card_evidence
    primary = inspect_menu(frame, recognize, require_layout=True)
    if not primary.selected or len(primary.rows) != 5:
        try:
            secondary = inspect_card_evidence(frame, recognize)
        except ValueError as error:
            raise MenuProblem("已看到选卡菜单，未核实唯一展开行。请保持菜单不动，禁止投掷。") from error
        if primary.rows and (len(primary.rows) != 5 or any(abs(x-y) > 5 for x, y in zip(primary.rows, secondary.rows))):
            raise MenuProblem("选卡行位置有冲突，禁止投掷。")
        conflicts = tuple(any(value.conflict for value in line)
                          for line in zip(secondary.badges, secondary.quantities, secondary.identities))
        return MenuRead(secondary.slots, secondary.counts, secondary.selected, secondary.rows,
                        primary.fingerprint, diagnostic=True, conflicts=conflicts,
                        excluded_rows=tuple(item.excluded for item in secondary.identities),
                        veto_counts=tuple(number.value for number in secondary.quantities))
    if any(primary.conflicts):
        raise MenuProblem("星结卡局部编号或数量有冲突，" + _lines(primary.conflicts) + "待核。禁止投掷。")
    secondary = inspect_card_evidence(frame, recognize, primary.rows, primary.selected, primary=primary)
    if secondary.conflict:
        # 行号缺失或异常仍要保留同一拒绝，不能因说明不完整掩盖冲突。
        detail = ""
        try:
            flags = tuple(any(part.conflict is True for part in row)
                          for row in zip(secondary.badges, secondary.quantities, secondary.identities, strict=True))
            if len(flags) == 5 and any(flags):
                detail = _lines(flags) + "待核。"
        except (AttributeError, TypeError, ValueError):
            pass
        raise MenuProblem("星结卡编号、数量或卡种有冲突。" + detail + "禁止投掷。")
    values, verified, partial = [], [], []
    for index, (first, second) in enumerate(zip(primary.counts, secondary.counts)):
        seen, disputed = observed_quantity((primary,), index)
        raw = secondary.quantities[index].value if hasattr(secondary, "quantities") else second
        candidates = (seen, second, raw)
        if (disputed or any(value is not None and (type(value) is not int or not 0 <= value <= 99999)
                            for value in candidates) or len(set(candidates) - {None}) > 1):
            raise MenuProblem(f"星结卡数量有冲突，第{index+1}行待核。禁止投掷。")
        partial.append(seen if seen is not None else raw)
        # 主识别返回空值也可能是其内部两个尺度互相矛盾。只在主识别明确缺字时补读。
        absent = len(primary.missing) == 5 and primary.missing[index] is True
        values.append(second if first is None and absent else first)
        verified.append(len(primary.direct_counts) == 5 and primary.direct_counts[index] is True
                        and not absent and type(first) is int and type(second) is int and first == second)
    return replace(primary, counts=tuple(values), wheel=None, verified_counts=tuple(verified),
                   excluded_rows=tuple(item.excluded for item in getattr(secondary, "identities", ())),
                   veto_counts=tuple(partial))
