"""特殊奇波发现记录：user_data/kibo_records.jsonl（只存本地，不提交）。

x、y 是认出来的原始坐标；对到了哪个刷新点、准坐标、可能是哪几种奇波在 snap 里。约定见 docs/spec/special-kibo.md。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timedelta, timezone
from math import hypot, isfinite
from pathlib import Path

from apmap.bsm.fsutil import replace as replace_file

BEIJING = timezone(timedelta(hours=8))
DEFAULT_PATH = Path("user_data") / "kibo_records.jsonl"
# 同一位置短时间内的重复提示只记一次
DEDUP_SECONDS = 60
DEDUP_PX = 120  # 约 30–37 米；飞行中每次刷新都会顺着玩家位置往前挪
# 同一游戏日（北京时间 04:00 刷新）里离已有记录这么近的，算同一只（两次跑图记到同一只相差约 15–25 米）
SAME_KIBO_M = 40
RESET_HOUR_BEIJING = 4
KINDS = ("异色", "闪光", "异色闪光", "星彩", "星彩闪光")  # 和 odds.py 里的写法一样
_FILE_LOCK = threading.Lock()  # 地图和跑图各持有一个记录簿，读取、判重和替换共用锁。
logger = logging.getLogger(__name__)


def game_day(time_bj: str) -> str:
    dt = datetime.strptime(time_bj, "%Y-%m-%d %H:%M:%S")
    return (dt - timedelta(hours=RESET_HOUR_BEIJING)).strftime("%Y-%m-%d")


def meters_per_px(region):
    try:
        from apmap.bsm.render import METERS_PER_PIXEL
    except ImportError:
        return None
    return METERS_PER_PIXEL.get(region)


def point_of(record):
    """对上了哪个刷新点；没对上是 None。"""
    return (record.snap or {}).get("id")


def _sure(got):
    return got.get("sure", 0) if got and got.get("id") else 0


def _player_snapper(region, spots):
    from src.kibo import snap
    return snap.fix(region, spots)


def same_kibo(a: "KiboRecord", b: "KiboRecord", meters=SAME_KIBO_M) -> bool:
    if a.region != b.region or None in (a.x, a.y, b.x, b.y):
        return False
    try:
        if game_day(a.time_bj) != game_day(b.time_bj):
            return False
    except ValueError:
        return False
    if a.mark_id and a.mark_id == b.mark_id:
        return True
    # 都对到了刷新点：同一个点就是同一只，两种都认出了类型又不一样才是两只。
    if point_of(a) and point_of(b):
        return point_of(a) == point_of(b) and (not a.kind or not b.kind or a.kind == b.kind)
    # 地图已对多帧目标逐个分配 ID。两个独立 ID 不能再用旧距离阈值压成一条。
    if a.mark_id and b.mark_id:
        return False
    scale = meters_per_px(a.region)
    gap = hypot(a.x - b.x, a.y - b.y)
    return gap * scale <= meters if scale else gap <= DEDUP_PX


MIMIC = "mimic"          # 来源的一种：每日宝箱里开出来的特殊宝箱怪。也不是刷新点上刷出来的，算每天的机会时要排除
HUNT = "hunt"            # 来源的一种：「反复打一种奇波」一遍遍打出来的。不是每天刷出来的那批，算每天的机会时要排除（docs/spec/stats-cloud.md）


LOOSE = {"why": "没看准过", "loose": True}           # 记录里的 snap 写这个：永远不去对刷新点


def source_of(mark, usual="map_minimap") -> str:
    """地图上的一条标记写进长期记录，来源写哪一种。"""
    return MIMIC if mark.get("mimic") else usual


def merge_into(old: "KiboRecord", new: "KiboRecord") -> "KiboRecord":
    """保留首次发现及旧版截图引用，补全路线名。"""
    fill = {}
    if new.source in (HUNT, MIMIC):             # 大地图页往往先记下来，写的是它自己的来源
        fill["source"] = new.source
        if new.source == MIMIC:                 # 先前不知道是宝箱怪，可能对到旁边的刷新点上去了
            old = replace(old, x=new.x, y=new.y, snap=new.snap)
    if new.mark_id and not old.mark_id:
        fill["mark_id"] = new.mark_id
    if new.accuracy_m is not None and (old.accuracy_m is None or new.accuracy_m < old.accuracy_m):
        fill.update(x=new.x, y=new.y, accuracy_m=new.accuracy_m, note=new.note)
    if not old.screenshot and new.screenshot:
        fill["screenshot"] = new.screenshot
    if not old.route and new.route:
        fill["route"] = new.route
    if not old.kind and new.kind:
        fill["kind"] = new.kind
    if new.snap and (not old.snap or _sure(new.snap) > _sure(old.snap) or old.snap.get("loose") and not new.snap.get("loose")):          # 先照标记推的、后来看准了：不能一直写着没看准过
        fill["snap"] = new.snap
    return replace(old, **fill)


@dataclass
class KiboRecord:
    time_bj: str
    region: str | None
    x: float | None
    y: float | None
    route: str | None
    source: str  # "apmap_notice" / "screen" 等
    note: str = ""
    screenshot: str = ""
    accuracy_m: float | None = None
    mark_id: str | None = None
    kind: str | None = None  # 异色、闪光……读到才有，不猜
    snap: dict | None = None  # 对到哪个刷新点，内容见 snap.fix
    wrong: bool = False  # 那天标成了看错了：记录留着，不算进只数
    over: str | None = None  # 那天标成不在了的：caught 抓到了、gone 它跑了、away 去了没有。只是给人看的，不影响只数和统计


_KNOWN = frozenset(field.name for field in fields(KiboRecord))


def _validate(record):
    game_day(record.time_bj)
    if not isinstance(record.source, str) or not record.source:
        raise ValueError("记录缺少来源")
    for text in (record.region, record.route, record.note, record.screenshot, record.mark_id, record.kind, record.over):
        if text is not None and not isinstance(text, str):
            raise ValueError("记录文字格式不正确")
    if record.snap is not None and not isinstance(record.snap, dict):
        raise ValueError("记录的刷新点格式不正确")
    if not isinstance(record.wrong, bool):
        raise ValueError("记录里看没看错的格式不正确")
    for value in (record.x, record.y, record.accuracy_m):
        if value is not None and (isinstance(value, bool) or not isinstance(value, (float, int))
                                  or not isfinite(value)):
            raise ValueError("记录坐标或精度不是有效数字")
    if (record.x is None) != (record.y is None) or record.accuracy_m is not None and record.accuracy_m < 0:
        raise ValueError("记录坐标不完整或精度无效")


def record_fields(record):
    fields = asdict(record)
    for name in ("mark_id", "screenshot", "kind", "snap", "wrong", "over"):
        if not fields[name]:
            del fields[name]
    return fields


class RecordBook:
    snapper = None  # 把坐标对到刷新点的函数，和 snap.fix 一样；没有就不对

    def __init__(self, path: str | Path = DEFAULT_PATH, snapper=None):
        self.path = Path(path)
        self.snapper = snapper or (_player_snapper if self.path == DEFAULT_PATH else None)
        self._recent: list[tuple[float, float | None, float | None]] = []
        self._bad_lines = ()

    def is_duplicate(self, x, y, now: float) -> bool:
        """同一只奇波会在飞过时连续提示：每次看到都刷新那条的时间和位置，
        所以只要一直看得见就只记一次；断开 DEDUP_SECONDS 以上或离开 DEDUP_PX 才算新的一只。"""
        with _FILE_LOCK:
            return self._is_duplicate(x, y, now)

    def _is_duplicate(self, x, y, now):
        self._recent = [r for r in self._recent if 0 <= now - r[0] < DEDUP_SECONDS]
        for i, (_, rx, ry) in enumerate(self._recent):
            if x is None or rx is None or (abs(rx - x) <= DEDUP_PX and abs(ry - y) <= DEDUP_PX):
                self._recent[i] = (now, rx if x is None else x, ry if y is None else y)
                return True
        return False

    def mimic(self, mark) -> None:
        """认准了是开出来的宝箱怪：没写过的补上，写过的改成它。"""
        self.add(mark["region"], mark["x"], mark["y"], None, MIMIC, note=str(mark.get("source") or ""), accuracy_m=mark.get("radius"),
                 now=mark.get("first"), mark_id=mark["id"], snap=mark.get("snap") or {})

    def add(self, region, x, y, route, source, note="", screenshot="", now: float | None = None,
            accuracy_m=None, *, mark_id: str | None = None, screenshot_factory=None, kind: str | None = None, snap=None):
        """记一只特殊奇波。返回新记录；同一只已记过时返回 None，
        首次补齐跑图路线也会返回记录，让任务执行发现后的配置。
        snap 是地图标记里已经对好的刷新点，比这里只看一眼的准；不给就按 x、y 自己对。"""
        now = time.time() if now is None else now
        if source == "map_catch" or x is None or y is None:
            return None
        if kind is not None and kind not in KINDS:
            raise ValueError(f"没有「{kind}」这种特殊类型，只有：{'、'.join(KINDS)}")
        record = KiboRecord(datetime.fromtimestamp(now, BEIJING).strftime("%Y-%m-%d %H:%M:%S"),
                            region, x, y, route, source, note, screenshot, accuracy_m, mark_id, kind, snap)
        _validate(record)
        if snap is None:
            record = self._placed(record)
        key = (region, game_day(record.time_bj))
        track = not mark_id and meters_per_px(region) is None
        with _FILE_LOCK:
            source_data = self._snapshot()
            records = self._parse(source_data)        # 坏掉的行原样留着，不耽误记新的
            if key != getattr(self, "_recent_key", None):
                self._recent.clear()
                self._recent_key = key
            if track and self._is_duplicate(x, y, now):
                return None
            # 先匹配同一编号，再按最近距离兼容旧记录，避免旧行抢走后面的准确匹配。
            matches = ((i, old) for i, old in records
                       if old.source != "map_catch" and same_kibo(old, record))
            match = min(matches, default=None, key=lambda pair: (
                not (mark_id and pair[1].mark_id == mark_id), hypot(pair[1].x - x, pair[1].y - y)))
            if match is not None:
                i, old = match
                merged = merge_into(old, record)
                if merged == old:
                    if track:
                        self._recent.append((now, x, y))
                    return None
                new_route = not old.route and bool(merged.route)
                # 同一编号优先匹配完成后再生成图，不为已有路线或已有图的记录重复写盘。
                if new_route and not merged.screenshot and screenshot_factory is not None:
                    merged = replace(merged, screenshot=screenshot_factory())
                self._write(source_data, merged, i)
                result = merged if new_route else None
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if not record.screenshot and screenshot_factory is not None:
                    record = replace(record, screenshot=screenshot_factory())
                self._write(source_data, record)
                result = record
            if track:
                self._recent.append((now, x, y))
            return result

    def _snapshot(self):
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return b""

    def _write(self, original, record, index=None):
        """只改目标行，保留其他行的原字节以及新版本写入的未知字段。"""
        _validate(record)
        rows = original.split(b"\n")
        row = {} if index is None else json.loads(rows[index].decode("utf-8-sig"))
        row.update(record_fields(record))
        encoded = json.dumps(row, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if index is None:
            rows[-1:] = ([rows[-1]] if rows[-1] else []) + [encoded, b""]
        else:
            rows[index] = encoded
        self._replace(original, rows)

    def _replace(self, original, rows):
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".kibo-", delete=False) as stream:
                temp = Path(stream.name)
                stream.write(b"\n".join(rows))
                stream.flush()
                os.fsync(stream.fileno())
            if self._snapshot() != original:
                raise OSError("记录在保存期间被修改，本次没有覆盖")
            replace_file(temp, self.path)
            temp = None
        finally:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    logger.warning("未能清理特殊奇波记录的临时文件")

    def all(self) -> list[KiboRecord]:
        return [self._placed(record) for record in self._read_all() if record.source != "map_catch"]

    def _placed(self, record):
        """对到刷新点。已经用这一版资料对过的不动；没有资料也不动。宝箱里开出来的、只凭他一句「抓到了」的（LOOSE）不对：位置靠不住，会算到旁边的刷新点头上。"""
        if self.snapper is None or record.x is None or record.source == MIMIC or (record.snap or {}).get("loose"):
            return record
        got = self.snapper(record.region, [(record.x, record.y)])
        if "version" not in got or (record.snap or {}).get("version") == got["version"]:
            return record
        return replace(record, snap=got)

    def upgrade(self):
        """旧记录补上刷新点；换了新版资料，就按原来的坐标重新对。只写 snap 这一项。返回 (改了几条, 其中对上几条)。"""
        with _FILE_LOCK:
            original = self._snapshot()
            rows, placed = original.split(b"\n"), []
            for i, old in self._parse(original):
                new = self._placed(old)
                if new is not old:
                    row = {**json.loads(rows[i].decode("utf-8-sig")), "snap": new.snap}
                    rows[i] = json.dumps(row, ensure_ascii=False, allow_nan=False).encode("utf-8")
                    placed.append(new)
            if placed:
                self._replace(original, rows)
        return len(placed), sum(bool(point_of(r)) for r in placed)

    def mark_wrong(self, day, ids) -> int:
        """照地图标记把这一天的对一遍：ids 里的记成看错了，后来找回来的去掉。返回改了几条，没有要改的不写文件。"""
        return self._put(day, "wrong", lambda id: id in ids)

    def mark_over(self, day, over) -> int:
        """和上面一样，写的是这一天哪几只不在了：over 是 {标记的编号: 怎么样了}，KiboMarks.over_today 给的。改回还在的去掉。"""
        return self._put(day, "over", over.get)

    def _put(self, day, name, want):
        """这一天有编号的每一条，name 那一项改成 want(编号)，空的就去掉。别的一个字节都不动。"""
        with _FILE_LOCK:
            original = self._snapshot()
            rows, changed = original.split(b"\n"), 0
            for i, old in self._parse(original):
                if old.mark_id and game_day(old.time_bj) == day and (value := want(old.mark_id) or None) != (getattr(old, name) or None):
                    row = json.loads(rows[i].decode("utf-8-sig"))
                    row.pop(name, None)
                    if value:
                        row[name] = value
                    rows[i] = json.dumps(row, ensure_ascii=False, allow_nan=False).encode("utf-8")
                    changed += 1
            if changed:
                self._replace(original, rows)
        return changed

    def bring_back(self, marks) -> int:
        """他亲手找回来的那几只，还没写过的补上一条，返回补了几条。软件认定看错的那种从来没写进过这里，
        不补的话，凌晨 4 点标记一清空就再也没有了。"""
        known = {one.mark_id for one in self.all()}
        return sum(self.add(m["region"], m["x"], m["y"], None, source_of(m), note=str(m.get("source") or ""), accuracy_m=m.get("radius"),
                            now=m.get("first"), mark_id=m["id"], snap=m.get("snap")) is not None for m in marks if m["id"] not in known)

    def _read_all(self) -> list[KiboRecord]:
        with _FILE_LOCK:
            return [record for _, record in self._parse(self._snapshot())]

    def _parse(self, data):
        records, bad = [], []
        for i, line in enumerate(data.split(b"\n")):
            if not line.strip():
                continue
            try:
                row = json.loads(line.decode("utf-8-sig"))
                if not isinstance(row, dict):
                    raise ValueError("记录不是对象")
                record = KiboRecord(**{k: v for k, v in row.items() if k in _KNOWN})
                _validate(record)
            except (ValueError, TypeError, OverflowError, RecursionError):
                bad.append(i + 1)
            else:
                records.append((i, record))
        if bad:
            if tuple(bad) != self._bad_lines:
                logger.warning("特殊奇波记录有 %d 行损坏，首处为第 %d 行，都原样留着，只显示完整的", len(bad), bad[0])
        self._bad_lines = tuple(bad)
        return records
