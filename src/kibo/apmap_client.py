"""读取 APbetterMap 本机 LAN 接口 `/api/state`（只读）。

APbetterMap 负责小地图定位与特殊奇波小地图图标识别；ok-kibo 只消费结果。
"""

from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass

DEFAULT_URL = "http://127.0.0.1:8765"

# 不走系统代理：只连本机。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass(frozen=True)
class MapState:
    region: str | None
    x: float | None
    y: float | None
    heading: float | None  # 度，APbetterMap 的地图朝向
    score: float | None
    fix: bool
    m_per_px: float | None
    notice: str | None  # 发现特殊奇波时 APbetterMap 给出的提示
    t: float | None

    mounted: bool | None = None
    fix_at: float | None = None  # 对应定位帧时间。查询同一帧时不变。
    view: float | None = None  # 镜头朝哪边（度）。heading 是人脸朝哪边，站着、后退、刚转完镜头的时候两样不一样
    view_at: float | None = None  # 上面那个是哪一刻的画面

    @property
    def located(self) -> bool:
        return self.fix and self.x is not None and self.y is not None

    @property
    def special_kibo(self) -> bool:
        return bool(self.notice) and "奇波" in self.notice


def parse_state(payload: dict) -> MapState:
    def num(key):
        value = payload.get(key)
        return float(value) if isinstance(value, (int, float)) else None

    return MapState(
        region=payload.get("region"),
        x=num("x"), y=num("y"), heading=num("heading"), score=num("score"),
        fix=bool(payload.get("fix")), m_per_px=num("m_per_px"),
        mounted=payload.get("mounted") if isinstance(payload.get("mounted"), bool) else None,
        notice=payload.get("notice") or None, t=num("t"),
    )


class APMapClient:
    def __init__(self, base_url: str = DEFAULT_URL, token: str = "", timeout: float = 1.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def state(self) -> MapState:
        request = urllib.request.Request(f"{self.base_url}/api/state",
                                         headers={"Cookie": f"apk={self.token}"})
        with _OPENER.open(request, timeout=self.timeout) as response:
            return parse_state(json.loads(response.read().decode("utf-8")))
