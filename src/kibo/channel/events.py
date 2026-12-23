"""从连续的世界状态里找出「刚发生了什么」：换场景、进战、起飞、发现特殊奇波……同一件事只报一次。只读。

用法：finder = EventFinder()；每有一份新状态就 finder.feed(state)，返回这一刻新发生的事件列表。
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from math import hypot

HOLD_S = 1.             # 新情况要站稳这么久才报，免得一闪而过也算
AREA_HOLD_S = 3.        # 沿着两个区域的交界飞时，名字会来回跳
UNKNOWN_PAGE_S = 6.     # 认不出画面多半是在加载或放动画，久一点再说
SAME_SPECIAL_M = 40.    # 离报过的那只这么近，就当同一只（与 kibo_marks 的归并半径一致）
QUIET_S = 60.           # 同一条提醒消失后，隔这么久再出现才重新报
SAME_RARE_S = 20.       # 特殊奇波的提醒响了、和它在地图上标出来，前后差不到这么久的是同一只
LOW_HP, SAFE_HP = 30, 50
NAMES = {"page_changed": "换了画面", "combat_started": "进战", "combat_ended": "脱战", "mounted": "骑上", "dismounted": "下坐骑",
         "took_off": "起飞", "landed": "落地", "fix_lost": "定位丢了", "fix_back": "定位恢复", "area_changed": "换了区域",
         "special_found": "发现特殊奇波", "job_changed": "作业变化", "low_health": "血量低", "warning": "新提醒"}


@dataclass(frozen=True)
class Event:
    at: str             # 北京时间
    kind: str
    text: str

    def row(self):
        return asdict(self)


class EventFinder:
    def __init__(self):
        self._said, self._maybe = {}, {}     # 已经报过的值；还在等它站稳的新值和起始时刻
        self._specials, self._warned = [], {}
        self._lost_at = None
        self._low = False
        self._marks = None, 0                # 眼前这张图今天标出过几只特殊奇波：((哪个游戏号, 哪张图), 几只)
        self._rang = self._rose = -SAME_RARE_S      # 最近一次响了还没标出来、标出来了还没响，是什么时候

    def _turned(self, key, value, now, hold=HOLD_S):
        """换成了新值并且站稳了，返回 (旧值,)；否则返回 None。value 为 None 是不知道，不算变化。"""
        if value is None or key not in self._said or value == self._said[key]:
            self._maybe.pop(key, None)
            if value is not None:
                self._said[key] = value
            return None
        if self._maybe.get(key, (None,))[0] != value:
            self._maybe[key] = value, now
        if now - self._maybe[key][1] < hold:
            return None
        del self._maybe[key]
        old, self._said[key] = self._said[key], value
        return (old,)

    def feed(self, state):
        d, out = state.data, []
        now, p, seen = state.now, d["player"], d["nearby"]["seen"]

        def say(kind, text):
            out.append(Event(d["time"]["beijing"], kind, text))

        page = d["page"]
        if not page["away"] and (turned := self._turned("page", (page["id"], page["name"]), now, HOLD_S if page["id"] else UNKNOWN_PAGE_S)):
            say("page_changed", f"画面从{turned[0][1]}变成{page['name']}")
        if self._turned("combat", p["in_combat"], now):
            say("combat_started" if p["in_combat"] else "combat_ended",
                ("进入战斗" + (f"，对手是{p['foe']}" if p["foe"] else "")) if p["in_combat"] else "战斗结束")
        if self._turned("mounted", p["mounted"], now):
            say("mounted" if p["mounted"] else "dismounted", "骑上了坐骑" if p["mounted"] else "下了坐骑")
        if self._turned("flying", p["flying"], now):
            say("took_off" if p["flying"] else "landed", "起飞了" if p["flying"] else "落地了")
        if not page["away"]:
            self._position(p, now, say)
        self._found(p, seen, say)
        job = d["job"]
        if self._turned("job", job and (job["name"], job["detail"], job["state"], job["ask"]), now):
            word = {"running": "正在", "paused": "暂停了", "done": "做完了", "failed": "没做成"}.get(job["state"], "")
            say("job_changed", f"{job['name']}停着，在等用户回话：{job['ask']}" if job["state"] == "asking"
                else "：".join(filter(None, (word + job["name"], job["detail"], job["result"]))))
        self._health(p, say)
        for text in d["warnings"]:
            key, rare = re.sub(r"\d+", "", text), "特殊奇波" in text       # 只有数字在变的，还是同一条
            if "认不出位置" not in text and now - self._warned.get(key, -QUIET_S) >= QUIET_S and not (rare and now - self._rose < SAME_RARE_S):
                say("warning", text)
                self._rang = now if rare else self._rang
            self._warned[key] = now
        self._rare((state.who, p["scene"]), d["nearby"]["marked_today"], now, say)
        return out

    def _rare(self, where, marked, now, say):
        """提醒一分钟里只响一次，后来那只一声不响。所以看这张图上标出来的数：多了一只，又不是刚响过的那只，就报。换了号、换了图、换了天只对数。"""
        if marked is None:
            return
        (before, count), self._marks = self._marks, (where, marked)
        more = marked - count if where == before else 0
        if more > 0 and now - self._rang < SAME_RARE_S:
            more, self._rang = more - 1, -SAME_RARE_S
        if more > 0:
            say("warning", "附近又认准了一只特殊奇波")
            self._rose = now

    def _position(self, p, now, say):
        area = p["scene_name"] and (p["area"] or p["scene_name"])
        if p["fix"] is False and self._lost_at is None:
            self._lost_at = now - p["fix_age_s"]
            say("fix_lost", f"定位丢了，最后在{area or '不知道哪里'}" + (f"，{p['place']}" if p["place"] else ""))
        elif p["fix"] and self._lost_at is not None:
            say("fix_back", f"定位恢复了，丢了 {round(now - self._lost_at)} 秒，现在在{area}")
            self._lost_at = None
        if p["fix"] and (turned := self._turned("area", area, now, AREA_HOLD_S)):
            say("area_changed", f"从{turned[0]}到了{area}")

    def _found(self, p, seen, say):
        for s in (seen or {}).get("special_kibo", ()):
            here = p["scene"], s["x"], s["z"]
            if any(s["id"] == i or here[0] == r and None not in (here[1], x) and hypot(here[1] - x, here[2] - z) <= SAME_SPECIAL_M
                   for i, r, x, z in self._specials):
                continue
            self._specials.append((s["id"], *here))
            say("special_found", f"发现特殊奇波：{s['bearing']} {s['dist_m']} 米")

    def _health(self, p, say):
        worst = min(p["party_hp_pct"] or (100,))
        if worst < LOW_HP and not self._low:
            say("low_health", f"有人血量只剩 {worst}%")
        self._low = worst < (SAFE_HP if self._low else LOW_HP)
