"""特殊奇波发现记录：user_data/kibo_records.jsonl（只存本地，不提交）。"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timedelta, timezone
from math import hypot
from pathlib import Path

BEIJING = timezone(timedelta(hours=8))
DEFAULT_PATH = Path("user_data") / "kibo_records.jsonl"
# 同一位置短时间内的重复提示只记一次
DEDUP_SECONDS = 60
DEDUP_PX = 120  # 约 30–37 米；飞行中每次刷新都会顺着玩家位置往前挪
# 同一游戏日（北京时间 04:00 刷新）里离已有记录这么近的，算同一只（两次跑图记到同一只相差约 15–25 米）
SAME_KIBO_M = 40
RESET_HOUR_BEIJING = 4
_FILE_LOCK = threading.Lock()  # 大地图页和跑图任务在不同线程各有一个 RecordBook，写文件要互斥


def game_day(time_bj: str) -> str:
    dt = datetime.strptime(time_bj, "%Y-%m-%d %H:%M:%S")
    return (dt - timedelta(hours=RESET_HOUR_BEIJING)).strftime("%Y-%m-%d")


def meters_per_px(region):
    try:
        from apmap.bsm.render import METERS_PER_PIXEL
    except ImportError:
        return None
    return METERS_PER_PIXEL.get(region)


def same_kibo(a: "KiboRecord", b: "KiboRecord", meters=SAME_KIBO_M) -> bool:
    if a.region != b.region or None in (a.x, a.y, b.x, b.y):
        return False
    try:
        if game_day(a.time_bj) != game_day(b.time_bj):
            return False
    except ValueError:
        return False
    scale = meters_per_px(a.region)
    gap = hypot(a.x - b.x, a.y - b.y)
    return gap * scale <= meters if scale else gap <= DEDUP_PX


def merge_into(old: "KiboRecord", new: "KiboRecord") -> "KiboRecord":
    """保留首次发现及旧版截图引用，补全路线名。"""
    fill = {}
    if new.accuracy_m is not None and (old.accuracy_m is None or new.accuracy_m < old.accuracy_m):
        fill.update(x=new.x, y=new.y, accuracy_m=new.accuracy_m, note=new.note)
    if not old.screenshot and new.screenshot:
        fill["screenshot"] = new.screenshot
    if not old.route and new.route:
        fill["route"] = new.route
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


def record_fields(record):
    fields = asdict(record)
    if not fields["screenshot"]:
        del fields["screenshot"]
    return fields


class RecordBook:
    def __init__(self, path: str | Path = DEFAULT_PATH):
        self.path = Path(path)
        self._recent: list[tuple[float, float | None, float | None]] = []

    def is_duplicate(self, x, y, now: float) -> bool:
        """同一只奇波会在飞过时连续提示：每次看到都刷新那条的时间和位置，
        所以只要一直看得见就只记一次；断开 DEDUP_SECONDS 以上或离开 DEDUP_PX 才算新的一只。"""
        self._recent = [r for r in self._recent if now - r[0] < DEDUP_SECONDS]
        for i, (_, rx, ry) in enumerate(self._recent):
            if x is None or rx is None or (abs(rx - x) <= DEDUP_PX and abs(ry - y) <= DEDUP_PX):
                self._recent[i] = (now, rx if x is None else x, ry if y is None else y)
                return True
        return False

    def add(self, region, x, y, route, source, note="", screenshot="", now: float | None = None, accuracy_m=None):
        """记一只特殊奇波。返回新记录；同一只已记过时返回 None，
        首次补齐跑图路线也会返回记录，让任务执行发现后的配置。"""
        now = time.time() if now is None else now
        if source == "map_catch" or x is None or y is None:
            return None
        key = (region, game_day(datetime.fromtimestamp(now, BEIJING).strftime("%Y-%m-%d %H:%M:%S")))
        if key != getattr(self, "_recent_key", None):
            self._recent.clear()
            self._recent_key = key
        if meters_per_px(region) is None and self.is_duplicate(x, y, now):
            return None
        if meters_per_px(region) is None:
            self._recent.append((now, x, y))
        record = KiboRecord(datetime.fromtimestamp(now, BEIJING).strftime("%Y-%m-%d %H:%M:%S"),
                            region, x, y, route, source, note, screenshot, accuracy_m)
        with _FILE_LOCK:
            records = self._read_all()
            for i, old in enumerate(records):
                if old.source != "map_catch" and same_kibo(old, record):
                    merged = merge_into(old, record)
                    if merged == old:
                        return None
                    new_route = not old.route and bool(merged.route)
                    records[i] = merged
                    self._write(records)
                    return merged if new_route else None
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record_fields(record), ensure_ascii=False) + "\n")
        return record

    def _write(self, records):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(record_fields(r), ensure_ascii=False) + "\n" for r in records),
                       encoding="utf-8")
        os.replace(tmp, self.path)

    def all(self) -> list[KiboRecord]:
        return [record for record in self._read_all() if record.source != "map_catch"]

    def _read_all(self) -> list[KiboRecord]:
        if not self.path.exists():
            return []
        known = {field.name for field in fields(KiboRecord)}
        rows = (json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip())
        return [KiboRecord(**{k:v for k,v in row.items() if k in known}) for row in rows]
