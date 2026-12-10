"""跑图录像：每隔 interval 秒存一帧缩小画面 + 一行状态，事件（日志）也写进同一个 jsonl。

只存本地 `user_data/runs/<北京时间>/`（不提交），供事后逐段分析绕行、受阻、战斗。
frames/000123.jpg 与 log.jsonl 里 {"t":..., "frame":123, ...} 对应。
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from src.kibo.records import BEIJING

ROOT = Path("user_data") / "runs"


class RunRecorder:
    def __init__(self, root: Path | str = ROOT, interval: float = 1.0, width: int = 640,
                 clock=time.monotonic, now=None):
        stamp = (now or datetime.now(BEIJING)).strftime("%Y%m%d_%H%M%S")
        self.folder = Path(root) / stamp
        (self.folder / "frames").mkdir(parents=True, exist_ok=True)
        self.interval, self.width, self.clock = interval, width, clock
        self.start = clock()
        self.next = 0.0
        self.count = 0
        self.probe_count = 0
        self._log = (self.folder / "log.jsonl").open("a", encoding="utf-8")

    def _write(self, row):
        row = {"t": round(self.clock() - self.start, 2), **row}
        self._log.write(json.dumps(row, ensure_ascii=False) + "\n")
        self._log.flush()

    def route_obstacle(self, kind, region, a, b, x, y):
        self._write({"type":"route_obstacle", "kind":kind, "region":region, "edge":[a,b], "x":x, "y":y})

    def flight(self, **fields):
        self._write({"type": "flight", **fields})

    def event(self, message: str):
        self._write({"event": message})

    def save_probe_frame(self, frame_bgr, probe_id):
        """记录按下降键前的原尺寸画面。"""
        import cv2
        t = round(self.clock() - self.start, 2)
        name = f"probe_{probe_id:04d}.jpg"
        ok, buf = cv2.imencode(".jpg", frame_bgr, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            raise OSError("下探截图编码失败")
        (self.folder / name).write_bytes(buf.tobytes())
        self._write({"t": t, "probe_frame": name})

    def still(self, name: str, frame):
        """存一张带名字的诊断截图（如传送拖动前后），并在日志里记一笔。"""
        import cv2
        h, w = frame.shape[:2]
        if w > self.width:
            frame = cv2.resize(frame, (self.width, round(h * self.width / w)), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
        if not ok:
            raise OSError("诊断截图编码失败")
        (self.folder / f"{name}.jpg").write_bytes(buf.tobytes())
        self._write({"still": name})

    def tick(self, sample, frame=None, **extra):
        """到时间就存一帧和一行状态；返回是否存了。"""
        now = self.clock()
        if now < self.next:
            return False
        self.next = now + self.interval
        row = {"frame": self.count if frame is not None else None,
               "located": bool(getattr(sample, "located", False)),
               "region": getattr(sample, "region", None),
               "x": _round(getattr(sample, "x", None)), "y": _round(getattr(sample, "y", None)),
               "heading": _round(getattr(sample, "heading", None)),
               "mounted": getattr(sample, "mounted", None), **extra}
        if frame is not None:
            import cv2
            h, w = frame.shape[:2]
            if w > self.width:
                frame = cv2.resize(frame, (self.width, round(h * self.width / w)), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
            if ok:
                (self.folder / "frames" / f"{self.count:06d}.jpg").write_bytes(buf.tobytes())
                self.count += 1
            else:
                row["frame"] = None
        self._write(row)
        return True

    def close(self):
        if not self._log.closed:
            self._log.close()


def _round(v):
    return None if v is None else round(float(v), 1)
