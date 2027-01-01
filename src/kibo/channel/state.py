"""世界状态：把软件这一刻知道的事整理成一份固定格式，再写成三档中文摘要。只读，不产生任何键鼠输入。

AI 通道和旁路实测（tools/shadow_run.py）都从这里取。三条规矩：不知道就写「未知」；
数据里登记的和画面上看到的分开写；两次之间只报变化。约定见 docs/spec/state.md。
"""
from __future__ import annotations

import math
import re
from collections import defaultdict, namedtuple
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

from apmap.bsm.mapdata import REGIONS
from apmap.bsm.render import METERS_PER_PIXEL
from src.kibo import boss_territory, place_text
from src.kibo.channel.scenes import ACTIONS, SCENES
from src.kibo.records import BEIJING
from src.kibo.teleport import BORDER_RADIUS

UNKNOWN = "未知"
BRIEF, STANDARD = 150, 400      # 两档摘要的字数上限，标点也算
MAP_PX = 8192
CENTRES = {"xysg": (11., -44.), "fls": (600., 600.)}   # 底图中心的世界坐标（米），与本机数据包的 manifest 一致
RIDING, WALKING, FIGHTING = ("world_ride",), ("world_walk",), ("battle", "boss_battle")   # 场景表里的编号
# 认出这几屏，就等于知道了骑没骑、打没打
SAYS = {"world_ride": {"mounted": True}, "world_walk": {"mounted": False}, "battle": {"combat": True}, "boss_battle": {"combat": True}}
KINDS = {"kiboHabitat": "clusters", "boss": "bosses", "transfer": "teleports", "eggNest": "eggs"}
REACH_M = {"clusters": 100, "bosses": 150, "teleports": 500, "eggs": 100, "no_go": 100}   # 各类登记点看多远
NEAREST = 5                     # 每类最多说这么多个
OLD_S = 5.                      # 位置、高度超过这么久没更新：位置注明是旧的，高度不再用
MOVED_M = 50                    # 挪开这么远才算换了地方
LOW_M = 1.                      # 离地不到这么多，分不清是贴着地面飞还是已经站在地上
SEEN_M, SEEN_S = 150., 600.     # 看到过的特殊奇波：这么远、这么久以内还值得说
WINDS = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")

Special = namedtuple("Special", "id x y at")                        # 画面上认出的特殊奇波：底图像素、看到的时刻
# state：running、paused、asking 停着等用户回话、done、failed。ask 先写能回哪几句，再写它问的话；more 是说得长一点的进度，要点在第一句
Job = namedtuple("Job", "name detail state progress eta_s result ask more", defaults=("", "running", None, None, None, "", ""))
# 摘要里的一句：要点、简要写法、标准写法、多要紧（字数不够先删大的）；back 只在变化里说，表示恢复平常了
Clause = namedtuple("Clause", "key sig short long rank back", defaults=("",))
Near = namedtuple("Near", "value within")                           # 差不到 within 就当没变


@dataclass(frozen=True)
class Observation:
    """某一刻看到、量到的事。没看到的留 None，不要拿 0 或 False 顶替。时刻都是 Unix 秒，x、y 是 8192 底图像素。"""
    now: float
    region: str | None = None
    x: float | None = None
    y: float | None = None
    fix_at: float | None = None         # 上次认出位置的时刻
    heading: float | None = None        # 正北 0，顺时针
    altitude: float | None = None       # 海拔（米）
    above: float | None = None          # 离地（米）
    above_err: float | None = None      # 离地最多差多少（米）
    above_at: float | None = None
    mounted: bool | None = None
    mount: str | None = None
    airborne: bool | None = None
    page: str | None = None             # 场景表里的编号，或者它的页面大类（world、map……）；认不出就是 None
    page_score: float | None = None
    away: bool = False                  # 没在看大世界：软件在翻页面，或者活干完了没在看。认不出人在哪、停在哪一屏是应该的，不当成丢了
    popup: str | None = None            # 弹窗标题；空串表示确实没有弹窗
    combat: bool | None = None
    foe: str | None = None
    party_hp: tuple | None = None       # 三个人的血量百分比
    active: int | None = None           # 当前主控是第几个
    specials: tuple | None = None       # Special 列表；空的表示看了、没有
    marked: int | None = None           # 今天在这张图上认准了几只特殊奇波。提醒只说「附近有」，靠它听出又多了一只
    who: str = ""                       # 是哪个游戏号的账、哪一份标记（tools.from_map）。不给 AI 看，只用来认出换了号
    territory: str | None = None        # 画面提示「已进入XX的领地」
    job: Job | None = None
    mount_hungry: bool | None = None
    cards: dict | None = None
    bag_full: bool | None = None
    alerts: tuple = ()
    actions: tuple | None = None        # 动作层现在登记了哪些动作；None 表示不过滤


def bearing(east, north):
    return WINDS[round(math.degrees(math.atan2(east, north)) / 45) % 8]


class Atlas:
    """数据里登记的东西：群落、首领、传送点、蛋巢、禁飞区、区域名。随包或本机已有，读一次留着用。"""

    def __init__(self, points=(), areas=None, zones=None, territory=None, name_place=place_text.near):
        self.name_place = name_place
        self.areas = {r: [(n, np.asarray(p, np.float32)) for n, p in rows] for r, rows in (areas or {}).items()}
        self._zones, self._territory = zones or (lambda region, scale: ()), territory or {}
        points = list(points)
        ways_out = [(p.region, p.x, p.y) for p in points if p.sub == "sceneBorderTransfer"]
        spots = defaultdict(dict)
        for p in points:
            kind = KINDS.get(p.category)
            # 通往别的图的出口，和紧挨着它的传送点，都会把人送进另一张图，不当传送点
            if kind is None or kind == "teleports" and any(
                    p.region == r and math.hypot(p.x - x, p.y - y) <= BORDER_RADIUS for r, x, y in ways_out):
                continue
            # 同一处登记了几种奇波的算一个群落，登记点的编号都留着
            key = (p.sid.split("~")[0], round(p.x), round(p.y)) if kind == "clusters" else p.sid
            sids, names, *_ = spots[p.region, kind].setdefault(key, ([], [], p.x, p.y))
            sids.append(p.sid)
            if p.name not in names:
                names.append(p.name)
        self._spots = {k: list(rows.values()) for k, rows in spots.items()}
        self._xy = {k: np.array([row[2:] for row in rows], np.float64) for k, rows in self._spots.items()}

    @classmethod
    @lru_cache(maxsize=1)
    def load(cls):
        from apmap.bsm import regions
        from src.kibo import no_go, susu
        try:
            areas = regions.decode_regions(regions.REGION_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            areas = {}
        table = boss_territory.load(Path(__file__).resolve().parents[3] / "user_data" / "boss_territory.json")

        def zones(region, scale):
            return [(d.get("name") or "", no_go.Zone(d, scale)) for d in no_go.definitions(region, True, True)]      # 地形晚一步才展开好，记着就一直是旧的
        return cls(susu.load().points, areas, zones, table)

    @staticmethod
    def world(region, x, y):
        """底图像素 → 世界坐标（米）；不认识的图返回 None。"""
        if region not in CENTRES:
            return None
        cx, cz = CENTRES[region]
        scale = METERS_PER_PIXEL[region]
        return cx + (x - MAP_PX / 2) * scale, cz + (MAP_PX / 2 - y) * scale

    def area(self, region, x, y):
        for name, polygon in self.areas.get(region, ()):
            if cv2.pointPolygonTest(polygon, (float(x), float(y)), False) >= 0:
                return name
        return None

    def spots(self, region, kind):
        """这张图登记的全部：[([编号], [名字], x, y)]。"""
        return self._spots.get((region, kind), [])

    def near(self, region, x, y, kind, limit=NEAREST):
        """由近到远：[(编号, [名字], 距离米, 方位, 底图坐标)]。"""
        xy = self._xy.get((region, kind))
        if xy is None:
            return []
        east, south = (xy - (x, y)).T * METERS_PER_PIXEL[region]
        far = np.hypot(east, south)
        found = []
        for i in np.argsort(far, kind="stable")[:limit]:
            if far[i] <= REACH_M[kind]:
                sids, names, px, py = self._spots[region, kind][i]
                found.append((sids[0], names, round(float(far[i])), bearing(east[i], -south[i]), (px, py)))
        return found

    def no_go(self, region, x, y):
        rows = []
        for name, zone in self._zones(region, METERS_PER_PIXEL[region]):
            edge = -cv2.pointPolygonTest(zone.contour, (float(x), float(y)), True) - zone.radius
            metres = max(0, round(edge * METERS_PER_PIXEL[region]))
            if metres <= REACH_M["no_go"]:
                east, south = zone.contour.reshape(-1, 2).mean(axis=0) - (x, y)
                # 名字后面的括号是开发时记的像素坐标和经过，说给模型听没有用
                rows.append({"name": re.sub(r"[（(].*", "", name).strip() or "禁飞区", "dist_m": metres,
                             "bearing": bearing(east, -south)})
        return sorted(rows, key=lambda row: row["dist_m"])[:NEAREST]

    def avoid_m(self, region, xy):
        return round(boss_territory.radius(self._territory, region, xy))


@dataclass(frozen=True)
class WorldState:
    data: dict          # 内部用 None 表示不知道
    clauses: tuple
    now: float = 0.
    who: str = ""       # 哪个游戏号，见 Observation.who

    def brief(self):
        return _fit(self.clauses, "short", BRIEF)

    def standard(self):
        return _fit(self.clauses, "long", STANDARD)

    def full(self):
        """整份 JSON。不知道的写「未知」，不用 null，免得模型当成没有。"""
        return _spell(self.data)


def _spell(value):
    if value is None:
        return UNKNOWN
    if isinstance(value, dict):
        return {k: _spell(v) for k, v in value.items()}
    return [_spell(v) for v in value] if isinstance(value, (list, tuple)) else value


def _cut(text, limit):
    """外面传来的名字、说明可能很长，截短了再用，免得把别的句子挤掉。"""
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _fit(clauses, size, limit):
    """按固定顺序拼成一段话。放不下就从最不要紧的一句开始删，最后一句再长也截断，保证不超字数。"""
    rows = [(c.rank, i, getattr(c, size)) for i, c in enumerate(clauses) if getattr(c, size)]
    while len(rows) > 1 and sum(len(text) + 1 for _, _, text in rows) > limit:
        rows.remove(max(rows))
    return _cut("".join(text + "。" for _, _, text in rows), limit)


def same(a, b):
    """两句话的要点一不一样；Near 的差得不多就当一样。"""
    if isinstance(a, Near) and isinstance(b, Near):
        return abs(a.value - b.value) < a.within
    if type(a) is type(b) is tuple:
        return len(a) == len(b) and all(map(same, a, b))
    return a == b


def changes(old, new):
    """两次之间变了的几句话；没变返回空串，第一次给整段简要。"""
    if old is None:
        return new.brief()
    before = {c.key: c for c in old.clauses}
    told = []
    for c in new.clauses:
        was, words = before.get(c.key), c.short or c.long or c.back
        # 要点变了、说出来的话也不一样，才值得再说
        if c.sig is not None and (was is None or not same(was.sig, c.sig) and words != (was.short or was.long or was.back)):
            told.append(c._replace(short=words))
    return _fit(told, "short", BRIEF)


# ---- 从观测到状态 ----

def build(obs, atlas=None):
    atlas, obs = atlas or Atlas.load(), _agree(obs)
    scenes = _scenes(obs)
    data = {"time": _time(obs.now), "page": _page(obs, scenes),
            "player": _player(obs, atlas), "nearby": _nearby(obs, atlas), "job": _job(obs.job),
            "resources": {"mount_hungry": obs.mount_hungry, "cards": obs.cards, "bag_full": obs.bag_full}}
    data["can_do"] = _can_do(obs, data["player"], scenes)
    data["warnings"] = _warnings(obs, data)
    return WorldState(data, tuple(_clauses(data, obs)), obs.now, obs.who)


def _agree(obs):
    """场景编号里带着的事（骑没骑、打没打）补进观测；和别的观测打架时，只当认出是大世界。"""
    said = SAYS.get(obs.page, {})
    if any(getattr(obs, key) not in (None, value) for key, value in said.items()):
        return replace(obs, page="world")
    return replace(obs, **said)


def _scenes(obs):
    """可能是场景表里的哪几屏。只知道在大世界时，骑没骑、打没打由别的观测来分；分不清就都留着。"""
    if obs.page != "world":
        return tuple(SCENES[p] for p in (obs.page,) if p in SCENES and p != "unknown")
    ids = FIGHTING if obs.combat else {True: RIDING, False: WALKING, None: RIDING + WALKING}[obs.mounted]
    return tuple(SCENES[i] for i in ids)


def _page(obs, scenes):
    first = scenes[0] if scenes else None
    group = first and (first.page or first.id)
    name = "未知页面" if first is None else "大世界" if group == "world" else first.name
    return {"id": group, "scene": first.id if len(scenes) == 1 else None, "name": name, "score": obs.page_score,
            "popup": "没有" if obs.popup == "" else obs.popup, "away": obs.away}


def _time(now):
    here = datetime.fromtimestamp(now, BEIJING)
    refresh = here.replace(hour=4, minute=0, second=0, microsecond=0)
    if refresh <= here:
        refresh += timedelta(days=1)
    return {"beijing": here.strftime("%Y-%m-%d %H:%M:%S"),
            "game_day": (here - timedelta(hours=4)).strftime("%Y-%m-%d"),
            "next_refresh_min": int((refresh - here).total_seconds() // 60)}


def _placed(obs):
    return obs.region in METERS_PER_PIXEL and obs.x is not None and obs.y is not None


def _player(obs, atlas):
    placed = _placed(obs)
    world = atlas.world(obs.region, obs.x, obs.y) if placed else None
    age = None if obs.fix_at is None else max(0., obs.now - obs.fix_at)
    flying, above = _height(obs)
    player = {"scene": obs.region, "scene_name": REGIONS.get(obs.region),
              "area": atlas.area(obs.region, obs.x, obs.y) if placed else None,
              "place": atlas.name_place(obs.region, obs.x, obs.y) if placed else None,
              "x": None if world is None else round(world[0]), "z": None if world is None else round(world[1]),
              "heading_deg": None if obs.heading is None else round(obs.heading) % 360,
              "heading": None if obs.heading is None else WINDS[round(obs.heading / 45) % 8],
              "fix": None if age is None else age <= OLD_S, "fix_age_s": None if age is None else round(age),
              "altitude_m": None if above is None or obs.altitude is None else round(obs.altitude),
              "above_ground_m": above,
              "above_ground_err_m": None if above is None or obs.above_err is None else math.ceil(obs.above_err),
              "mounted": obs.mounted, "mount": obs.mount, "flying": flying,
              "in_combat": obs.combat, "foe": "没有" if obs.combat is False else obs.foe,
              "party_hp_pct": None if obs.party_hp is None else list(obs.party_hp), "active": obs.active}
    if player["place"] == place_text.UNKNOWN:
        player["place"] = None
    return player


def _height(obs):
    """在不在飞、离地多少：两件事对得上才一起说。按键记录说在飞、离地却是 0，就只说不确定。"""
    above = obs.above
    if above is not None and obs.above_at is not None and obs.now - obs.above_at > OLD_S:
        above = None
    if obs.airborne is False:
        return False, 0              # 站在地上；推算的高度可能还没归零，不用它
    above = None if above is None else max(0, round(above))
    if obs.mounted is False:
        return None, above           # 没骑坐骑却在空中：可能在滑翔，不乱说
    if above is None:
        return obs.airborne, None
    if above < LOW_M:
        return None, above
    return (True if obs.airborne or obs.mounted else None), above


def _nearby(obs, atlas):
    if not _placed(obs):
        return {"radius_m": REACH_M["clusters"], "by_data": None, "seen": None if obs.specials is None else
                {"special_kibo": [], "territory": obs.territory or "没有"}, "marked_today": obs.marked}
    region, x, y = obs.region, obs.x, obs.y

    def rows(kind, more, extra=0):
        return [{"id": sid, **more(names, xy), "dist_m": far, "bearing": wind}
                for sid, names, far, wind, xy in atlas.near(region, x, y, kind, NEAREST + extra)]
    bosses = rows("bosses", lambda n, xy: {"name": n[0], "avoid_m": atlas.avoid_m(region, xy)})
    # 首领在群落表里也登记了一份，已经列在首领里的就不再算群落
    names, groups = {b["name"] for b in bosses}, rows("clusters", lambda n, _: {"species": n, "count": None, "can_special": None}, len(bosses))
    data = {"clusters": [g for g in groups if not names.issuperset(g["species"])][:NEAREST], "bosses": bosses,
            "teleports": rows("teleports", lambda n, _: {"name": n[0], "unlocked": None}),
            "eggs": rows("eggs", lambda n, _: {"name": n[0]}), "no_go": atlas.no_go(region, x, y)}
    seen = None
    if obs.specials is not None:
        scale, found = METERS_PER_PIXEL[region], []
        for s in obs.specials:
            east, north = (s.x - x) * scale, (y - s.y) * scale
            far, age = math.hypot(east, north), max(0, round(obs.now - s.at))
            if far <= SEEN_M and age <= SEEN_S:
                spot = Atlas.world(region, s.x, s.y) or (None, None)
                found.append({"id": s.id, "dist_m": round(far), "bearing": bearing(east, north), "age_s": age,
                              "x": spot[0] and round(spot[0]), "z": spot[1] and round(spot[1])})
        seen = {"special_kibo": sorted(found, key=lambda r: r["dist_m"])[:NEAREST], "territory": obs.territory or "没有"}
    return {"radius_m": REACH_M["clusters"], "by_data": data, "seen": seen, "marked_today": obs.marked}


def _job(job):
    if job is None:
        return None
    return {"name": job.name, "detail": job.detail, "state": job.state,
            "progress": None if job.progress is None else round(min(1., max(0., job.progress)), 2),
            "eta_s": None if job.eta_s is None else round(job.eta_s), "result": job.result, "ask": job.ask, "more": job.more}


def _can_do(obs, player, scenes):
    """场景表里写了每一屏能做什么，再去掉眼下条件不够的。认不出画面时，凡是要动键鼠的都不给。"""
    can = [a for a in scenes[0].can if all(a in s.can for s in scenes)] if scenes and not obs.popup else []
    if scenes and scenes[0].page == "world" and obs.combat is None:
        can = []                        # 说不准有没有在打，就不能当没在打
    if not player["fix"]:
        can = [a for a in can if a not in ("go_to", "follow_route")]
    if not player["flying"]:
        can = [a for a in can if a != "land"]
    can.append("stop")
    return can if obs.actions is None else [a for a in can if a in obs.actions]


def _warnings(obs, data):
    player, out = data["player"], []
    if player["fix"] is False:
        out.append(f"已经 {player['fix_age_s']} 秒认不出位置")
    if obs.territory:
        out.append(f"画面提示已进入{obs.territory}的领地")
    by_data = data["nearby"]["by_data"] or {}
    out += [f"在首领{b['name']}的避让范围里" for b in by_data.get("bosses", ()) if b["dist_m"] < b["avoid_m"]]
    out += [f"在禁飞区「{z['name']}」里" for z in by_data.get("no_go", ()) if z["dist_m"] == 0]
    return out + list(obs.alerts)


# ---- 从状态到一句句话 ----

def _clauses(data, obs):
    page, player, near, job = data["page"], data["player"], data["nearby"], data["job"]
    popup, missing = page["popup"] not in (None, "没有"), []
    text = "" if page["id"] == "world" or page["away"] else "认不出现在是哪一屏（未知页面）" if page["id"] is None else f"画面停在{page['name']}"
    text = "，".join(filter(None, (text, f"弹着窗口「{_cut(page['popup'], 20)}」" if popup else "")))
    yield Clause("page", (page["id"], page["popup"] if popup else None), text, text, 0, "回到大世界")
    yield _where(player, obs, missing)
    yield _moving(player, missing)
    foe = f"（对手{_cut(player['foe'], 12)}）" if player["in_combat"] and player["foe"] else ""
    text = {True: f"正在战斗{foe}", False: "不在战斗", None: ""}[player["in_combat"]]
    hp = "、".join(f"{v}%" for v in player["party_hp_pct"] or ())
    yield Clause("combat", (player["in_combat"], player["foe"]), text, text + (f"，三人血量 {hp}" if hp else ""),
                 1 if player["in_combat"] else 4)
    if player["in_combat"] is None:
        missing.append("有没有战斗")
    yield _on_screen(near["seen"])
    yield from _registered(near["by_data"])
    if job:
        step = "" if job["progress"] is None else f"，约完成 {round(job['progress'] * 100)}%"
        left = "" if job["eta_s"] is None else f"，约还要 {max(1, round(job['eta_s'] / 60))} 分钟"
        doing = {"running": "正在", "paused": "已暂停：", "done": "已完成：", "failed": "没做成："}.get(job["state"], "")
        text = f"{doing}{_cut(job['name'], 12)}" + (f"，{_cut(job['detail'], 14)}" if job["detail"] else "")
        short, long = text + step, text + step + left + (f"，上次结果：{_cut(job['result'].rstrip('。'), 90)}" if job["result"] else "")
        if job["more"]:
            short, long = f"{short}，{_cut(job['more'].split('。')[0], 40)}", f"{long}，{_cut(job['more'].rstrip('。'), 120)}"
        if asks := job["state"] == "asking":                # 不回话它就一直停着，所以哪句都能删，这句不能
            short, long = (f"{_cut(job['name'], 12)}停着，在等用户回话：{_cut(job['ask'].rstrip('。'), most)}" for most in (120, 240))
        yield Clause("job", (job["name"], job["detail"], job["state"], job["ask"]), short, long, 0 if asks else 3)
    short = "，".join(["坐骑饿了"] * (data["resources"]["mount_hungry"] is True) + ["背包快满了"] * (data["resources"]["bag_full"] is True))
    yield Clause("resources", short, short, short, 3)
    missing = [] if page["away"] else missing
    more = missing + ["画面上有没有特殊奇波"] * (near["seen"] is None and not page["away"])
    yield Clause("missing", tuple(missing), "未知：" + "、".join(missing) if missing else "", "未知：" + "、".join(more) if more else "", 2)
    # 位置有多旧已经写在位置那一句里，这里不重复
    warn = [w for w in data["warnings"] if "认不出位置" not in w]
    more = f"（共 {len(warn)} 条）" if len(warn) > 1 else ""
    yield Clause("warnings", re.sub(r"\d+", "", "".join(warn)),              # 只有数字在变的，不算新提醒
                 f"注意：{_cut(warn[0], 18)}{more}" if warn else "", "注意：" + "；".join(_cut(w, 40) for w in warn[:3]) if warn else "", 2)
    # 编号太长，七个就占掉简要的一半，所以简要用中文名，标准才用编号
    names = "、".join("停下" if a == "stop" else ACTIONS.get(a, a) for a in data["can_do"])
    yield Clause("can_do", tuple(data["can_do"]), "现在可以：" + names, "现在可以：" + "、".join(data["can_do"]), 2)
    clock = data["time"]
    yield Clause("time", None, "", f"北京时间 {clock['beijing'][11:16]}，离 4 点刷新还有 "
                 f"{clock['next_refresh_min'] // 60} 小时 {clock['next_refresh_min'] % 60} 分", 6)


def _where(player, obs, missing):
    if player["scene_name"] is None or not _placed(obs):
        missing.append("位置")
        return Clause("place", (None,), "", "", 1)
    scale = METERS_PER_PIXEL[obs.region]
    name = player["scene_name"] + (f"的{player['area']}" if player["area"] else "")
    head = "你在" if player["fix"] else f"最后认出的位置（{player['fix_age_s']} 秒前）："
    short = head + name + (f"，{player['place']}" if player["place"] else "")
    spot = "" if player["x"] is None else f"，坐标 {player['x']}, {player['z']}"
    face = f"，朝{player['heading']}" if player["heading"] else ""
    return Clause("place", (name, player["fix"], Near(obs.x * scale, MOVED_M), Near(obs.y * scale, MOVED_M)),
                  short, short + spot + face, 1)


def _moving(player, missing):
    mounted, above, flying = player["mounted"], player["above_ground_m"], player["flying"]
    ride = {True: f"骑着{player['mount'] or '坐骑'}", False: "没骑坐骑", None: ""}[mounted]
    err = player["above_ground_err_m"]
    far = "" if above is None else f"离地约 {above} 米"
    more = "" if above is None else "（粗估）" if err is None else f"（误差约 {err} 米）"
    high = "" if player["altitude_m"] is None else f"，海拔 {player['altitude_m']} 米"
    if mounted is None:
        missing.append("骑乘")
    if flying:
        text = ride + "在飞，" + (far or "离地多高未知")
    elif flying is False:
        text, more, high = "，".join(filter(None, (ride, "站在地上"))), "", ""
    elif above is not None and above < LOW_M:
        text, more, high = "，".join(filter(None, (ride, "紧贴地面"))), "", ""
    else:
        text = "，".join(filter(None, (ride, far)))
        missing.append("在不在空中")
    return Clause("moving", (mounted, flying, None if above is None else Near(above, 10)), text, text + (more + high if text else ""), 2)


def _on_screen(seen):
    if seen is None:
        return Clause("seen", None, "", "", 5)
    found = seen["special_kibo"]
    if not found:
        return Clause("seen", (), "画面上没看到特殊奇波", "画面上没看到特殊奇波", 5)
    text = "看到特殊奇波：" + "、".join(
        f"{s['bearing']} {s['dist_m']} 米" + (f"（{s['age_s']} 秒前）" if s["age_s"] > 10 else "") for s in found)
    return Clause("seen", tuple(s["id"] for s in found), text, "画面上" + text, 0)


def _registered(by_data):
    if by_data is None:
        return
    groups, bosses, eggs = by_data["clusters"], by_data["bosses"], by_data["eggs"]
    long = []
    if groups:
        kinds = ["和".join(g["species"][:2]) + "等" * (len(g["species"]) > 2) for g in groups]
        long.append("、".join(f"{g['bearing']} {g['dist_m']} 米{k}" for g, k in zip(groups, kinds)) + "（都是登记点，不代表眼前有）")
    long += [f"首领{b['name']}在{b['bearing']} {b['dist_m']} 米，离它 {b['avoid_m']} 米以内会被拉进战斗，软件自己会绕开" for b in bosses]
    if eggs:
        long.append("蛋巢：" + "、".join(f"{e['bearing']} {e['dist_m']} 米" for e in eggs))
    long += [f"禁飞区「{z['name']}」在{z['bearing']} {z['dist_m']} 米" for z in by_data["no_go"] if z["dist_m"]]
    short = "，".join(filter(None, (
        f"数据登记附近有 {len(groups)}{' 处以上' if len(groups) == NEAREST else ' 处'}奇波群落" if groups else "",
        f"首领{bosses[0]['name']}在{bosses[0]['bearing']} {bosses[0]['dist_m']} 米" if bosses else "")))
    # 飞着的时候群落一直在换，每次都说就没完了：只有首领换了才算变化
    yield Clause("nearby", tuple(b["id"] for b in bosses), short, "数据登记的：" + "；".join(long) if long else "", 5)


# ---- 自查 ----

def contradictions(state):
    """状态自己跟自己对不上的地方，中文列出来；没有就是空的。"""
    p, near, out = state.data["player"], state.data["nearby"], []
    above = p["above_ground_m"]
    if p["flying"] and above is not None and above < LOW_M:
        out.append(f"说在飞，离地却只有 {above} 米")
    if p["flying"] is False and above is not None and above > 5:
        out.append(f"说在地上，离地却有 {above} 米")
    if p["flying"] and p["mounted"] is False:
        out.append("说在飞，却没骑坐骑")
    if p["fix"] and p["scene_name"] is None:
        out.append("说认得位置，却不知道在哪张图")
    if p["foe"] not in (None, "没有") and not p["in_combat"]:
        out.append("没在战斗，却有对手")
    if near["by_data"] is not None and p["scene_name"] is None:
        out.append("不知道在哪，却列了附近的登记点")
    if state.data["page"]["id"] is None and set(state.data["can_do"]) - {"stop"}:
        out.append("认不出页面，却还给了要动键鼠的动作")
    if p["in_combat"] and "go_to" in state.data["can_do"]:
        out.append("在战斗，却说可以飞去别处")
    for name, text, limit in (("简要", state.brief(), BRIEF), ("标准", state.standard(), STANDARD)):
        if len(text) > limit:
            out.append(f"{name}摘要 {len(text)} 字，超过 {limit}")
        for a, b in (("在飞", "站在地上"), ("在飞", "离地约 0 米"), ("在飞", "没骑坐骑"), ("不在战斗", "正在战斗"),
                     ("未知：位置", "你在"), ("没看到特殊奇波", "看到特殊奇波：")):
            if a in text and b in text:
                out.append(f"{name}摘要里同时说「{a}」和「{b}」")
    return out
