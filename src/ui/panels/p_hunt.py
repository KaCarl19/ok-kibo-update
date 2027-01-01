"""反复打奇波那一页：选图，一种一种往上加要打的，打多久，出了特殊奇波怎么办。约定见 docs/spec/ui-hunt.md。

上半截是算的：从本机群落资料里数每种有几处，粗算每小时打几只、多久出一只。只算不画，放在后台。选群落、排路线、算时间都是 src/kibo/hunt_plan.py 的事。
下半截是界面，不按任何键：开始走 actions.hunt；跑起来以后换成首页「开始跑图」那一块，正在打、停下来问话、收尾，说的和首页一字不差。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import timedelta
from functools import cached_property, lru_cache, partial
import logging
from math import dist, exp, isfinite
import time

from PySide6.QtCore import QEvent, QObject, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QBoxLayout, QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QListView, QScrollArea, QVBoxLayout, QWidget
from ok.ui.qt.kit.tabs import TabStrip

from src.kibo import account, consent, data_pack, game_data, outfit, servers, tested
from src.kibo.place_text import MAPS
from src.ui import actions, hunting, look
from src.ui.panels import Button, Link, Text, name_all, p_auto, style
from src.ui.panels.p_auto import Pick as Radio
from src.ui.panels.p_box import Behind, changed_at, hunted, row_of
from src.ui.panels.p_found import List, ROWS, _Paint
from src.ui.panels.p_home import BigButton, DeskLeft, StartPanel
from src.ui.panels.p_set import Ask, Line, Setting, choose, find, flip, going, put, small
from src.ui.texts import t
from src.ui.ui_state import Button as Press, FULL_ORDER, lang_of

logger = logging.getLogger(__name__)
HOURS, SIDE = (1, 2, 4, 8, 12), 44     # 能选打几小时；小图多大
TOP = 7                                # 世界等级一共几级（hunt_loop.TIERS）
WHO = (0, 1, 2, 3, -1)                 # 几号位上场打，0 是自动挑练度最高的，-1 是谁在场谁打（hunt_hands.AUTO、HERE）
WIDE = 760                             # 这一块有这么宽，单子和「大概会怎样」左右排
SHOW = 6                               # 选奇波的列表露几行
FOLD = 90                              # 问话的时候，单子剩不到这么高就先让开：不让的话，小窗里问的那段字会被切掉一截
LOOK_S = 5.                            # 本机资料变没变，隔这么久看一眼
_now = time.monotonic


# ---- 单子 ----
@dataclass(frozen=True)
class Want:
    """单子上的一种：奇波编号，带不带它的进化形态。"""
    code: str
    family: bool = True

    @cached_property
    def line(self):
        """流程管它叫一系（hunt_plan.Line）：怎么称呼，有哪几个编号。"""
        from src.kibo.hunt_plan import pick
        return pick([(self.code, self.family)])[0]


@dataclass(frozen=True)
class Draft:
    """单子现在填成什么样。改一下记一次，下次打开还在。"""
    region: str = FULL_ORDER[0]
    wants: tuple = ()
    hours: int = 2
    after: str = "continue"            # 处理完一只以后：stop 停下，continue 接着打。主人 2026-12-24 定的默认
    low: int = 1                       # 打的时候大世界用第几级，1 到 TOP（主人 2026-12-29：可以选，默认 1 级）。换图、关了「能调世界等级」都记着，真在第几级看 at()
    tiers: bool = True                 # 能不能调世界等级。新号大地图左上角还没有那个按钮，就是 False，流程当它在最低那一档
    who: int = 0                       # 几号位上场打，WHO 里的
    raise_first: bool = True           # 出了特殊奇波，抓之前先把世界等级调到最高档；假的就不调
    dress: bool = True                 # 开跑前替他换编队，跑完换回去。头一回开始时问过才换
    squads: bool = True                # 先从他编好的几队里挑一队。也是问过才换
    done: tuple = ()                   # 哪几张图的主线（hunt_plan.LOCKED）做完了：只在那以后才有奇波的地方也去
    guessed: tuple = ()                # 其中哪几张是软件替他勾的：他选了只在那以后才有的。那几种都去掉以后，跟着勾掉

    @property
    def past(self) -> bool:
        return self.region in self.done

    def at(self, region: str | None = None) -> int:
        """打的时候在这张图上真是第几级：弗利斯城邦没有 1 级，选 1 的在那里是 2 级。这个号还不能调的，当在最低那一级。"""
        from src.kibo.hunt_plan import step
        return step(region or self.region, self.low if self.tiers else 1)

    @classmethod
    def of(cls, saved) -> "Draft":
        """存过的样子变回单子。哪一项不对就当没填，别的照旧。"""
        saved, plain = saved if isinstance(saved, dict) else {}, cls()
        saved = {**saved, "after": saved["then"] if "then" in saved else "continue"}         # 1.1.1 以前存在 after 里，没动过也写着停下，分不出是不是他选的
        rows = saved.get("wants")
        wants = [Want(one[0], one[1]) for one in (rows if isinstance(rows, (list, tuple)) else ()) if isinstance(one, (list, tuple)) and len(one) == 2
                 and isinstance(one[0], str) and _fair(one[0]) and isinstance(one[1], bool)]
        fits = {"region": lambda v: v in FULL_ORDER, "hours": lambda v: type(v) is int and v in HOURS, "low": lambda v: type(v) is int and 1 <= v <= TOP,
                "after": lambda v: v in ("stop", "continue"), "tiers": lambda v: isinstance(v, bool), "raise_first": lambda v: isinstance(v, bool), "dress": lambda v: isinstance(v, bool), "squads": lambda v: isinstance(v, bool), "who": lambda v: type(v) is int and v in WHO}
        done, guessed = (tuple(one for one in FULL_ORDER if one in rows) if isinstance(rows := saved.get(key), (list, tuple)) else () for key in ("done", "guessed"))
        return cls(wants=tuple({one.code: one for one in wants}.values()), done=done, guessed=tuple(one for one in guessed if one in done),
                   **{key: saved[key] if key in saved and ok(saved[key]) else getattr(plain, key) for key, ok in fits.items()})

    def row(self) -> dict:
        return {"region": self.region, "wants": [[one.code, one.family] for one in self.wants], "hours": self.hours, "then": self.after, "low": self.low, "tiers": self.tiers, "who": self.who,
                "raise_first": self.raise_first, "dress": self.dress, "squads": self.squads, "done": [*self.done], "guessed": [*self.guessed]}


def _name(code: str) -> str:
    from src.kibo.species_index import SPECIES
    return SPECIES[code][0] if code in SPECIES else ""


def _fair(code: str) -> bool:
    """认识它，它也能打。"""
    from src.kibo.lineage import attackable
    return bool(_name(code)) and attackable(code)


# ---- 这台电脑上知道的：每种住在哪 ----
@dataclass(frozen=True)
class Land:
    """两张图上奇波都住在哪。没有资料的图不在里面。"""
    books: dict = field(default_factory=dict)          # 图 → hunt_plan.Book
    rates: object = None
    cap: int | None = None             # 照你的队伍，最高打多少级的；不知道几级是 None
    level: int | None = None           # 你的队伍几级
    stamp: tuple = ()
    ports: dict = field(default_factory=dict)          # 图 → 真能传过去的点，世界米：路上多久，要看能不能先传送
    kinds: dict = field(default_factory=dict)          # (图, 世界等级第几级) → {单打能去的每一种: 几处}，翻列表用。主线没勾做完的
    full: dict = field(default_factory=dict)           # 同 kinds，这张图的主线做完了的
    behind: dict = field(default_factory=dict)         # 图 → hunt_plan.behind：做完主线才有的那几处住着谁，别处住着谁
    sites: dict = field(default_factory=dict)          # 图 → 看过地形的 hunt_hands.Site，那张图的几处就是准的；没看成的是 None。还没看的不在里面

    def sure(self, region: str) -> bool:
        """这张图的几处看过地形没有：看过的和开跑时一样多，没看过的只能说「大约」。"""
        return self.sites.get(region) is not None

    def quest(self, region: str, codes) -> str:
        """这几种在这张图上要做完哪个主线才有。不用的、哪里都没有的是空串。"""
        from src.kibo.hunt_plan import LOCKED
        locked, free = self.behind.get(region, (frozenset(), frozenset()))
        return "" if locked.isdisjoint(codes) or not free.isdisjoint(codes) else LOCKED[region]

    def lock(self, region: str, codes) -> str:
        """这几种里有没有哪一种，在这张图上有几处要做完主线才有。有的话是哪个主线。"""
        from src.kibo.hunt_plan import LOCKED
        return "" if self.behind.get(region, (frozenset(),))[0].isdisjoint(codes) else LOCKED[region]

    def homes(self, region: str, fits) -> tuple:
        """这张图上 fits(刷新点) 的那几处，近的并好了：(这几处, 首领的领地, 哪里去不得)。看过地形的，落点也挑好了。"""
        from src.kibo.boss_territory import DEFAULT_M
        from src.kibo.hunt_plan import merge
        if (site := self.sites.get(region)) is not None:
            return site.fit(merge(filter(fits, site.spots))), site.bosses, site.shut
        spots = self.books[region].spots
        return merge(filter(fits, spots)), [(spot.x, spot.z, DEFAULT_M) for spot in spots if spot.kind == "首领"], None

    def every(self, region: str, level: int, past: bool) -> dict:
        """这张图上，这一级单打能去的每一种: 几处。"""
        return (self.full if past else self.kinds).get((region, level), {})

    def hidden(self, region: str, level: int) -> dict:
        """没勾做完就去不了、勾了才去得了的: 几处。别处也有它、可是落不下去的也在里面（火烈鹰）。"""
        return {code: n for code, n in self.every(region, level, True).items() if code not in self.every(region, level, False)}

    def veiled(self, region: str, code: str) -> bool:
        """有没有哪一级，它要勾了做完才去得了。替他勾的那一下还留不留，看这个：这会儿选的这一级碰不上它，不等于不要那个勾。"""
        return any(code in self.hidden(region, level) for level in _levels(region))

    def listed(self, region: str, level: int, done: bool, tiers: bool) -> dict:
        """列表里这张图上的每一种: (几处, 改成第几级才去得了, 要不要先做完主线)。这一级就去得了的，第二样是 0。别的级去得了的也摆出来，写明白：不然选高了，列表就快空了。"""
        others, out = [*range(level + 1, TOP + 1), *range(level - 1, 0, -1)] if tiers else [], {}
        for one in (level, *others):
            for past in (True,) if done else (False, True):
                for code, n in self.every(region, one, past).items():
                    out.setdefault(code, (n, one if one != level else 0, not done and (past or bool(self.quest(region, (code,))))))
        return out

    def alone(self, region: str, code: str, level: int, past: bool | None = None) -> tuple:
        """这一级单打这一种，这张图上怎样：(几处能去, {去不了的缘故: 几处})。和 hunt_hands.places 一个数法，只是不用每问一种都重读一遍资料；看过地形的，落不下去的、首领旁边的也去掉。"""
        line = Want(code, False).line
        return self._judged(region, line, self.homes(region, line.at), level, past)

    def _judged(self, region: str, line, found: tuple, level: int, past: bool | None) -> tuple:
        from src.kibo.hunt_plan import places
        (homes, bosses, shut), more = found, {"past": past}
        more |= dict(keep_out=bosses, avoid=shut) if self.sure(region) else {}
        return places([line], homes, self.rates, tier=level, max_level=self.cap, gates=self.books[region].gates, climb=False, **more)[line]

    def count(self, region: str) -> tuple:
        """这张图上每一级、每一种单打有几处，写成 kinds 里的样子和 full 里的样子。七级一次数好：地方是同一批，换一级不用重数。主线后面没有它的，两边一样，不用数两遍。"""
        kinds, full = ({(region, level): {} for level in _levels(region)} for _ in range(2))
        for code in dict.fromkeys(code for spot in self.books[region].spots for code, _n in spot.members if _fair(code)):
            line, locked = Want(code, False).line, code in self.behind[region][0]
            found = self.homes(region, line.at)
            for level in _levels(region):
                n = self._judged(region, line, found, level, None)[0]
                for book, some in ((kinds, n), (full, self._judged(region, line, found, level, True)[0] if locked else n)):
                    if some:
                        book[region, level][code] = some
        return kinds, full


def _levels(region: str) -> range:
    """这张图上有哪几级。"""
    from src.kibo.hunt_plan import step
    return range(step(region, 1), TOP + 1)


def _level_name(n: int) -> str:
    """「1 级 初之星溯」。"""
    from src.kibo.channel.scenes import TIER_NAMES
    return t("hunt.low_n", n=n, name=TIER_NAMES[n - 1])


def unlocked() -> dict:
    """上次看到这个号在每张图上最高能选第几级：图 → 第几级。没看过、那时候没看清的不在里面。只拿来提醒一句，不拿来拦：他可能刚解锁了新的。"""
    from src.kibo.channel import work
    return dict(_unlocked(str(work.TIER_FILE), changed_at(work.TIER_FILE)))


@lru_cache(maxsize=1)
def _unlocked(_path: str, _at) -> tuple:
    from src.kibo.channel import work
    saved = work.saved_tiers()
    return tuple((region, max(can)) for region in FULL_ORDER if (can := [n for n in saved.get(MAPS[region], {}).get("can") or () if type(n) is int]))


def stamp() -> tuple:
    """资料变没变：有哪几版、各是什么时候写的，还有你的队伍几级是什么时候看的。"""
    from src.kibo.battle import roster
    from src.kibo.hunt_plan import FILE
    return *((str(path), changed_at(path)) for path in sorted(game_data.ROOT.glob(f"*/{FILE}"))), changed_at(roster.PATH)


def grounds() -> dict:
    """哪几张图没有地形：图 → none。流程照地形挑落点，没有就不敢去。游戏更新过、资料是上一版的照样能打（主人 2026-12-24）。只看文件名，不打开。"""
    return {region: "none" for region in FULL_ORDER
            if not any(path.parent.name.isdigit() for path in game_data.ROOT.glob(f"*/{region}-ground.npy"))}


def barred(region: str, facts, bad: dict) -> tuple:
    """这张图现在为什么不能打：(写什么, 要不要给「回首页去选」)。能打是空串。bad 是 grounds() 看来的。后台和自己的桌面都能打（主人 2026-12-25），只有还没选过的拦住。"""
    if actions.gate(lang := lang_of(facts.server), servers.HUNT) == servers.SHUT:          # 还没做好的，和他说过没做对、先关着的
        return actions.no_hunt(lang, facts.server), False
    if region in bad:
        return data_pack.why() or t("hunt.no_ground", map=MAPS[region]), False
    return ("", False) if facts.where in ("back", "desk") else (t("hunt.back_pick"), True)


def closed(facts) -> str:
    """用自己的桌面，游戏还没开：软件不替他开，要他自己进去。开着的、在后台跑的是空串。"""
    return t("hunt.open_first") if facts.where == "desk" and facts.link != "on" else ""


def stop_key(facts) -> str:
    """停止键叫什么，后面跟着暂停键。停止键没设、被占了的点开始时会先请他定一个，这里先叫它「停止键」。"""
    stop = facts.hotkey if facts.hotkey and facts.hotkey_ok else t("hunt.stop_key")
    return t("hunt.both_keys", stop=stop, pause=facts.pause_key) if facts.pause_key else stop


def unfit(catches: bool) -> tuple:
    """按键对不上，打不了：(写什么, 是不是改好了还得软件再看一遍才知道)。打起来只按 W 往前走。
    catches：让软件自己抓的，还要按「星结奇波」，看的是这个号上次读到的；他说改好了的先放过去，任务开跑前自己会再看一遍。"""
    if str(p_auto.plan().get(p_auto.GO_KEY) or "w").upper() != "W":
        return tested.STOPS["s.go"], False
    if catches and not tested.notes().again:
        from src.kibo import game_settings as gs
        _at, who, seen = gs.last()
        if who and who == account.at().tag and (row := next((row for row in tested.compare(gs.as_tested(seen, (tested.CATCH,)), (tested.CATCH,)) if row.id == "g.link"), None)):
            return t("hunt.link", now=row.now, want=row.tested), True
    return "", False


def left_of(today, region: str) -> frozenset:
    """今天这张图上标出过哪几只。说过看错了的不算。"""
    return frozenset(one.id for one in today if one.region == region and not one.wrong)


def survey() -> Land:
    """读一遍本机资料。每一种单打有几处也先数好，翻列表的时候不用等。"""
    from src.kibo import hunt_plan
    seen, rates = stamp(), hunt_plan.load_rates()
    books = {region: book for region in FULL_ORDER if rates is not None and (book := hunt_plan.load(region)) is not None}
    if not books:                              # 没有群落资料就算不了，先不读队伍，也不载入整套任务
        return Land(rates=rates, stamp=seen)
    from src.tasks import hunt_hands           # 点「开始打」时也要用，头一次导入慢，趁在后台
    made = Land(books, rates, hunt_hands.cap(), hunt_hands.team_level(), seen, {region: _ports(region) for region in books},
                behind={region: hunt_plan.behind(book.spots) for region, book in books.items()})
    for region in books:
        for book, rows in zip((made.kinds, made.full), made.count(region)):
            book.update(rows)
    return made


def dig(land: Land, region: str) -> tuple:
    """看一遍这张图的地形，把每一种单打有几处重数一遍：(照哪份资料看的, 哪张图, Site, 每种几处)。在后台线程里叫，一张图五秒左右。没看成的 Site 是 None，照旧说「大约」，不再试。"""
    from src.tasks import hunt_hands
    try:
        site = hunt_hands.site_of(region, land.stamp[:-1])             # 最后一项是队伍几级，和地形没关系
        return land.stamp, region, site, replace(land, sites={region: site}).count(region)
    except Exception:
        logger.warning("%s的地形没看成，几处能去照资料说", MAPS[region], exc_info=True)
        return land.stamp, region, None, ({}, {})


def _ports(region: str) -> tuple:
    from src.kibo import susu, teleport
    from src.kibo.channel.state import CENTRES, METERS_PER_PIXEL, MAP_PX
    (x, z), scale = CENTRES[region], METERS_PER_PIXEL[region]
    try:
        points = teleport.transfers(susu.load(), region)
    except (OSError, LookupError, ValueError):             # 读不出来就当全程用飞的，不能整页空着
        return ()
    return tuple((x + (px - MAP_PX / 2) * scale, z + (MAP_PX / 2 - py) * scale) for px, py in points)


def _round() -> int:
    """一圈最多去几处：放到流程收得下的最多。真去几处由「一圈十分钟以内」那条管，它们十分钟就重生。"""
    from src.kibo.hunt_plan import MOST
    return MOST


# ---- 大概会怎样 ----
@dataclass(frozen=True)
class Share:
    """一种在这一圈里占多少。"""
    name: str                          # 「苗鸡一系」
    places: int                        # 去几处
    kills: int                         # 每小时打几只
    mean: str                          # 单算它，平均多久出一只


@dataclass(frozen=True)
class Rung:
    """同一张单子，换成某一级会怎样。只照单子上的几种各住在哪数，不排路线。"""
    codes: frozenset = frozenset()     # 打得到的是哪几种
    places: int = 0                    # 几处能去
    strong: int = 0                    # 几处只因为太强不去
    foes: tuple = ()                   # 能去的那几处，奇波从几级到几级


@dataclass(frozen=True)
class Guess:
    """照这张单子打，去得了哪几处、大概会怎样。kills 是 0 就是没有能去的，mean 是空的就是照概率出不了。"""
    draft: Draft = Draft()
    swept: bool = False                # 算的时候，今天两张图是不是都扫过了
    found: dict = field(default_factory=dict)          # 哪一系 → {图: (几处能去, {去不了的缘故: 几处})}
    why: str = ""                      # 开始不了的缘故：一种都去不了、种类太多
    kills: int = 0
    mean: str = ""
    most: str = ""
    chance: int = 0                    # 打这么久，出一只的机会，百分之几
    richer: int = 0                    # 凌晨 4 点那一批的机会是平时的几倍
    shares: tuple = ()
    others: tuple = ()                 # 去的那几处还混着的、单子上没有的几种。流程不碰它们，那几处可能就打不光
    needs: dict = field(default_factory=dict)          # 单子上有、这一级还不出现的：编号 → 要第几级
    vain: dict = field(default_factory=dict)           # 上面那几种里，换到哪一级都打不到的：编号 → 为什么（只在夜里、太强）
    better: int = 0                    # 改成第几级更合适：还不出现的就出现了，或者太强的就打得过了，原来打得到的一种不少。没有这样的是 0
    gains: tuple = ()                  # 往上改的，改了以后多打得到哪几种
    here: Rung = Rung()                # 现在选的这一级
    there: Rung = Rung()               # 改成 better 那一级
    calm: bool = False                 # 往下改的，改了以后单子上的真都打得过：没有太强的，也不比队伍高
    least: int = 1                     # 去的那几处，要到第几级才都出现。解锁不到这么高的，流程会停下来
    foes: tuple = ()                   # 要去打的那几处，奇波从几级到几级；一处都打不过的，是那几处太强的。查不到是空的
    own: frozenset = frozenset()       # 选的这张图上真打得到的是哪几种。他挑的那种不在里面，就是只打得到它的进化形态
    lap: str = ""                      # 一圈几处、几只、忙多久、在不在十分钟以内，带不进去的是哪几处
    sure: bool = False                 # 看过地形了，几处就是开跑时的几处，不用说「大约」

    def of(self, want: Want) -> dict | None:
        """单子上这一种在每张图上怎样。还没算过的是 None。两种的进化形态重了会合成一系，所以按编号找。"""
        return next((maps for line, maps in self.found.items() if want.code in line.codes), None)

    def fits(self, draft: Draft) -> bool:
        """去不去得了、为什么，是不是这张单子的。只跟哪张图、哪几种、世界等级第几级有关，打几小时不管。"""
        return (self.draft.region, self.draft.wants, self.draft.low, self.draft.tiers, self.draft.done) == (draft.region, draft.wants, draft.low, draft.tiers, draft.done)


def _foes(spots, level: int) -> tuple:
    """这几处的奇波在这一级从几级到几级。查不到是空的。"""
    got = [n for spot in spots if (n := spot.level(level))]
    return (min(got), max(got)) if got else ()


def _rungs(land: Land, draft: Draft, codes: tuple, homes: list, bosses, shut) -> dict:
    """每一级上，单子上打得到的是哪几种、几处、几级：第几级 → Rung。去的是同一批地方，只是出不出现、打不打得过不一样。这个号不能调的只有一级。"""
    from src.kibo.hunt_plan import Want, choose
    gates, out = land.books[draft.region].gates, {}
    for level in _levels(draft.region) if draft.tiers else (draft.at(),):
        late = tuple(code for code in codes if gates.get(code, 1) > level)
        want = Want(codes, tier=level, max_level=land.cap, late=late, past=draft.past)
        kept, _why = choose(homes, want, land.rates, keep_out=bosses, avoid=shut)
        every = kept if land.cap is None else choose(homes, replace(want, max_level=None), land.rates, keep_out=bosses, avoid=shut)[0]
        out[level] = Rung(frozenset(code for spot in kept for code, _n in spot.members if code in codes and code not in late), len(kept), len(every) - len(kept), _foes(kept, level))
    return out


def _best_level(rungs: dict, level: int, needs: dict, team: int | None) -> tuple:
    """改成第几级更合适：(第几级, 是不是真都打得过了)。没有是 0。原来打得到的都要一种不少。
    有还不出现的：往上最近的、碰得上它的那一级。有太强的：往下最高的、没有一处太强、也不比队伍高的那一级；没有那样的，就是最低的那一级，只能说打得到的多一些。"""
    now = rungs[level].codes
    if up := next((one for one in sorted(rungs) if one > level and rungs[one].codes >= now and rungs[one].codes & needs.keys()), 0):
        return up, False
    lower = sorted((one for one in rungs if one < level), reverse=True)
    strong = frozenset().union(*(rungs[one].codes for one in lower)) - now
    fit = [one for one in lower if rungs[one].codes >= strong | now] if strong else []
    calm = lambda rung: not rung.strong and team is not None and rung.foes and rung.foes[1] <= team
    return next(((one, True) for one in fit if calm(rungs[one])), (fit[-1] if fit else 0, False))


def _in_vain(land: Land, draft: Draft, homes: tuple, needs: dict, rungs: dict) -> dict:
    """这一级还不出现、换到哪一级都打不到的那几种，各为什么：编号 → 一句话。别叫他白换一趟。"""
    from src.kibo.hunt_plan import LATER, SKIPPED, Want, choose
    spots, bosses, shut = homes
    look, out = partial(choose, rates=land.rates, keep_out=bosses, avoid=shut), {}
    for code, gate in needs.items():
        if any(code in rung.codes for rung in rungs.values()):
            continue
        now = Want((code,), tier=draft.at(), max_level=land.cap, late=(code,), past=draft.past)
        waits = [spot for spot in spots if LATER in look([spot], now)[1]]                      # 只是还没出现的那几处。别的几处为什么不去，那一行里另有一句
        then = replace(now, tier=gate, late=())
        why = [f"{n} 处{SKIPPED.get(reason, reason)}" for reason, n in sorted(look(waits, then)[1].items(), key=lambda row: -row[1]) if reason != "等级太高"]
        if top := _foes(look(waits, replace(then, max_level=None))[0], gate):
            why.insert(0, t("hunt.vain_strong", at=_span(top)))
        out[code] = "；".join(why)
    return {code: why for code, why in out.items() if why}


def _span(foes: tuple) -> str:
    """「12 到 17 级」，只有一样的写「12 级」。"""
    return t("hunt.level_span" if foes[0] < foes[1] else "hunt.level_one", a=foes[0], b=foes[1])


def guess(land: Land, draft: Draft, swept: bool = False) -> Guess:
    """出发前的粗算。几处能去问 hunt_hands.places，去哪几处、转一圈多久由 hunt_plan.build 排，和真开跑时一样。看过地形的（Land.sites），去得了哪几处也和开跑时一样；没看过的只照资料。翻山要多久没算，打起来以后流程会按真实的快慢重算。"""
    if not draft.wants or draft.region not in land.books:
        return Guess(draft, swept)
    from src.kibo import hunt_plan
    from src.tasks import hunt_hands
    region, level = draft.region, draft.at()
    book, listed = land.books[region], hunt_plan.pick([(want.code, want.family) for want in draft.wants])
    found = hunt_hands.places([(want.code, want.family) for want in draft.wants], region=region, low=draft.low, tiers=draft.tiers, past={one: one in draft.done for one in FULL_ORDER})
    whole, all_homes = tuple(code for line in listed for code in line.codes), land.homes(region, lambda spot: any(line.at(spot) for line in listed))
    needs = {code: gate for code in whole if (gate := book.gates.get(code, 1)) > level}
    rungs = _rungs(land, draft, whole, *all_homes)
    better, calm = _best_level(rungs, level, needs, land.level)
    calm = calm and not any(better < book.gates.get(code, 1) <= level for code in whole)          # 低到有的都不出现了，不能说都打得过
    nowhere = t("hunt.need_higher", n=better) if better > level else t("hunt.need_weaker") if any(rung.codes for one, rung in rungs.items() if one < level) else t("hunt.need_here", map=MAPS[region])

    def strong() -> tuple:
        """一处都打不过：那几处从几级到几级。不按等级挑，剩下的就是只因为太强去不了的。"""
        return _foes(hunt_plan.choose(all_homes[0], hunt_plan.Want(whole, tier=level, late=tuple(needs), past=draft.past), land.rates, keep_out=all_homes[1], avoid=all_homes[2])[0], level)
    called = lambda codes: tuple(dict.fromkeys(filter(None, map(_name, codes))))       # 有的名字用着两个编号
    levels = dict(needs=needs, vain=_in_vain(land, draft, all_homes, needs, rungs) if draft.tiers else {}, better=better, calm=calm, here=rungs[level], there=rungs.get(better, Rung()),
                  gains=called(code for code in needs if better > level and code in rungs[better].codes))
    lines = tuple(line for line, maps in found.items() if maps[region][0])
    if not lines:
        return Guess(draft, swept, found, nowhere, foes=strong(), **levels)
    want = hunt_plan.Want(tuple(code for line in lines for code in line.codes), tier=level, max_level=land.cap, lines=lines,
                         past=draft.past)
    homes, bosses, shut = land.homes(region, lambda spot: any(line.at(spot) for line in lines))
    near, sure = [replace(spot, station=min((dist(spot.where, at) for at in land.ports.get(region, ())), default=None)) for spot in homes], land.sure(region)

    def seen(line, now) -> set:
        """去掉首领旁边的，这一系还剩几处，记进 found。返回真打得到的是哪几种。now：在哪一档打，那一档还有谁不出现。"""
        kept, why = hunt_plan.choose(filter(line.at, near), replace(now, codes=line.codes, lines=()), land.rates, keep_out=bosses, avoid=shut)
        found[line] = {**found[line], region: (len(kept), why)}
        return {code for spot in kept for code, _n in spot.members if code in line.codes and code not in now.late}
    try:
        plan = hunt_plan.build(near, want, land.rates, region=region, keep_out=bosses, avoid=shut, most=_round(), swept=swept, gates=book.gates,
                               climb=False, pure=True, elsewhere=found)
    except ValueError as error:                # 种类太多，或者几处全在首领旁边
        if len(lines) > hunt_plan.MOST:
            return Guess(draft, swept, found, str(error), sure=sure, **levels)
        for line in lines:
            seen(line, replace(want, late=tuple(needs)))
        return Guess(draft, swept, found, nowhere, sure=sure, foes=strong(), **levels)
    found.update(plan.absent)
    away = dict(plan.absent)
    own = frozenset(code for line in lines if line not in away for code in seen(line, plan.want))
    ahead, every, mine = plan.forecast, range(len(plan.spots)), {code for line in found for code in line.codes}
    long = lambda seconds: hunt_plan.span(seconds) if isfinite(seconds) else ""

    def share(line) -> Share:
        part = plan.part(line)
        return Share(line.text, sum(line.at(spot) > 0 for spot in plan.spots), round(part.kills_per_hour), long(part.mean_s))
    now, fresh = (sum(plan.due(i, first) for i in every) for first in (False, True))
    more = 0. if swept else max(0., fresh - now)               # 头一圈见到的是凌晨 4 点那一批，机会大得多。平均和九成把握里已经算了
    return Guess(draft, swept, found, "", round(ahead.kills_per_hour), long(ahead.mean_s), long(ahead.p90_s), round(100 * (1 - exp(-ahead.per_hour * draft.hours - more))),
                 round(fresh / now) if now else 0, tuple(map(share, plan.lines)),
                 called(code for spot in plan.spots for code, _n in spot.members if code not in mine), foes=_foes(plan.spots, level), own=own, lap=plan.lap_text(), sure=sure, least=plan.min_tier, **levels)


def order_of(draft: Draft, told: Guess) -> dict:
    """单子 → actions.hunt 要的那几样。这张图上去不了的那几种不带，那一行里写过了。anyway：没扫过图、有没抓的、过了 4 点，都在这一页问过、写明白了，
    进了游戏不用再问一遍，那时候人可能走开了，没人答它就一直干等。low：每次都写，流程就在那一级打，不替他往高调；这个号还不能调的不写。"""
    here = [want for want in draft.wants if (told.of(want) or {}).get(draft.region, (0,))[0]]
    return dict(kinds=[(want.code, want.family) for want in here], region=draft.region, hours=float(draft.hours),
                after=draft.after, low=draft.low if draft.tiers else None, tiers=draft.tiers, who=draft.who, raise_first=draft.raise_first, dress=draft.dress, squads=draft.dress and draft.squads, past=draft.past, most=_round(), anyway=True)


def past_four(now, hours: int) -> bool:
    """从现在起打这么久，中间过不过凌晨 4 点。now 是北京时间。"""
    four = now.replace(hour=4, minute=0, second=0, microsecond=0)
    return now + timedelta(hours=hours) > four + timedelta(days=now >= four)


# ---- 小图 ----
_faces = {}


def face(code: str, side: int, ratio: float) -> QPixmap:
    """这种奇波的小图，像素画，只按整数倍放大，不糊。没有的给一张空的。"""
    from src.kibo.susu import ROOT
    if (key := (code, side, ratio)) not in _faces:
        picture = QPixmap(str(ROOT / "icons" / "PetPixelIcon" / f"pet_{code}_1.webp"))
        if not picture.isNull():
            times = max(1, int(side * ratio) // max(picture.width(), picture.height()))
            picture = picture.scaled(picture.size() * times, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation)
            if max(picture.width(), picture.height()) > side * ratio:
                picture = picture.scaled(QSize(round(side * ratio), round(side * ratio)), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            picture.setDevicePixelRatio(ratio)
        _faces[key] = picture
    return _faces[key]


# ---- 选奇波的列表 ----
@dataclass(frozen=True)
class Kind:
    id: str                            # 奇波编号
    name: str
    here: int                          # 这张图上有几处
    there: str = ""                    # 这里没有的：哪张图上有
    have: bool = False                 # 单子上已经有它了
    sure: bool = False                 # 看过地形了，几处是准的
    locked: str = ""                   # 要做完哪张图的主线才有，写图的代号；不用的是空串
    other: int = 0                     # 这一级去不了，改成第几级就去得了；这一级就去得了的是 0
    level: int = 1                     # 这会儿选的是第几级


class KindCells(_Paint):
    """一行一种：小图、名字，右边写有几处。"""
    TALL, PIC = 44, 32

    def sizeHint(self, _option, _index) -> QSize:
        return QSize(0, self.TALL)

    def paint(self, painter, option, index) -> None:
        one, rect = index.model().rows[index.row()], option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.under(painter, rect)
        self.back(painter, option)
        picture = face(one.id, self.PIC, painter.device().devicePixelRatioF())
        if not picture.isNull():
            size = picture.deviceIndependentSize()
            painter.drawPixmap(round(rect.left() + 8 + (self.PIC - size.width()) / 2), round(rect.center().y() + 1 - size.height() / 2), picture)
        body = QRect(rect.left() + self.PIC + 18, rect.top(), rect.width() - self.PIC - 32, rect.height())
        wide = self.line(painter, body, said_places(one), "note", "text3" if one.have or one.there or one.other else "text2",
                         Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
        self.line(painter, body.adjusted(0, 0, -wide - 10, 0), one.name, "body", "text3" if one.have else "text")
        painter.restore()


def said_places(one: Kind) -> str:
    if one.have:
        return t("hunt.have")
    if one.there:
        there = t("hunt.only_locked" if one.locked else "hunt.only", map=one.there)
        return t("hunt.list_there", where=there, n=one.other) if one.other else there
    places = t("hunt.places_sure" if one.sure else "hunt.places", n=one.here) if not one.other else t("hunt.list_up" if one.other > one.level else "hunt.list_down", n=one.other)
    return t("hunt.places_locked" if one.locked else "hunt.place_n", places=places)


# ---- 单子上的一行 ----
class WantRow(QFrame):
    """一种：小图、名字、连同进化形态、去掉。下面一句写这张图上有几处，没有的当场写哪张图上有。"""

    def __init__(self, want: Want, change, drop):
        super().__init__()
        self.setObjectName("card")
        self.want, self._shown, self._dressed = want, None, None
        self.picture, self.name, self.note = QLabel(), Text(_name(want.code), "panel", wrap=False), Text(face="small", ink="text2")
        self.picture.setFixedSize(SIDE, SIDE)
        self.picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.family = QCheckBox(t("hunt.family"))
        self.family.setChecked(want.family)
        self.family.setAccessibleName(f"{self.name.text()}，{t('hunt.family')}")
        self.family.clicked.connect(lambda on: change(self.want, bool(on)))
        if len(Want(want.code).line.codes) < 2:                            # 只有一种样子的，没有这回事。这时候还没放进来，叫它露出来会先闪一个单独的小窗口
            self.family.hide()
        self.drop = Button(icon="x", variant="subtle", size="small", name=t("hunt.drop_one", name=self.name.text()))
        self.drop.setToolTip(t("hunt.drop"))
        self.drop.clicked.connect(lambda: drop(self.want))
        words = QVBoxLayout()
        words.setSpacing(1)
        words.addWidget(self.name)
        words.addWidget(self.note)
        self.streak = Text(face="small", ink="text2")
        words.addWidget(self.streak)
        words.addWidget(self.family)
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 8, 6, 8)
        row.setSpacing(10)
        row.addWidget(self.picture, 0, Qt.AlignmentFlag.AlignTop)
        row.addLayout(words, 1)
        row.addWidget(self.drop, 0, Qt.AlignmentFlag.AlignTop)

    def show_places(self, found: dict | None, region: str, own: frozenset, needs: dict | None = None, level: int = 0, sure: bool = False, vain: dict | None = None) -> None:
        """found：每张图上几处能去、去不了的为什么（Guess.of），还没算出来是 None，先照旧。own：这张图上真打得到的是哪几种。
        needs：这一级还不出现的，各要第几级（Guess.needs）；vain：其中换了等级也打不到的，为什么（Guess.vain）。level：现在选的是第几级；这个号还不能调的是 0，不叫他去选。sure：看过地形了，不说「大约」。"""
        if (looks := (self.want, self.devicePixelRatioF())) != self._dressed:
            self._dressed = looks
            put(self.family, self.want.family)
            self.picture.setPixmap(face(self.want.code, SIDE, looks[1]))
        own, (needs, vain) = own.intersection(self.want.line.codes), ({code: one for code, one in (some or {}).items() if code in self.want.line.codes} for some in (needs, vain))
        now = found, region, self.want, own, needs, level, sure, vain
        if found is None or now == self._shown:
            return
        self._shown = now
        kin = "、".join(_name(code) for code in self.want.line.codes if code != self.want.code and code in own)          # 跟着它打得到的那几种
        place, (n, why) = MAPS[region], found.get(region, (0, {}))
        lone = bool(kin) and self.want.code not in own                                  # 打得到的只有它的进化形态
        from src.kibo.hunt_plan import rest, told
        need, about, some = needs.get(self.want.code, 0), "" if sure else t("hunt.about"), t("hunt.there" if sure else "hunt.about")
        when = lambda code: (needs.get(code), vain.get(code, ""))                       # 要到第几级；换过去也打不到的，为什么
        mine = when(self.want.code)
        same = "、".join(dict.fromkeys(_name(code) for code in (self.want.code, *needs) if when(code) == mine))             # 和他挑的这一种一样要到那一级的
        if need and level:                                         # 他挑的这一种要高一级才出现，说清要第几级
            said = t("hunt.row_vain", names=same, n=need, why=mine[1]) if mine[1] else ""
            said += (t("hunt.row_only", names=kin, map=place, about=some, k=n) if n else t("hunt.row_drop")) if said else \
                t("hunt.row_part", name=same, n=need, names=kin, map=place, about=some, k=n) if n else t("hunt.row_need", name=same, n=need, now=level)
            needs = {code: one for code, one in needs.items() if when(code) != mine}
        elif n:
            said = t("hunt.row_kin", map=place, name=_name(self.want.code), names=kin, about=some, n=n) if lone else \
                t("hunt.row_family", names=kin, map=place, about=about, n=n) if kin else t("hunt.row", map=place, about=about, n=n)
        else:
            said = "" if need else t("hunt.row_out", told=told(found))
        if n or need:
            for one in dict.fromkeys(map(when, needs)) if level else (None,) * bool(needs):    # 带着的进化形态，这一级碰不上的
                names = "、".join(dict.fromkeys(_name(code) for code in needs if one in (None, when(code))))
                said += t("hunt.row_never", names=names) if one is None else t("hunt.row_vain", names=names, n=one[0], why=one[1]) if one[1] else t("hunt.row_missed", names=names, n=one[0])
            if others := rest(why):                                # 只有几处的，他会问别的为什么不去
                said += t("hunt.row_rest", why=others)
        if need and not n and (there := {one: row for one, row in found.items() if one != region and row[0]}):          # 另一张图上打得到的，也告诉他
            said += t("hunt.row_rest", why=told(there))
        self.note.say(said)
        self.note.dress(ink="warn" if lone or not n else "text2")


class _Steady(QObject):
    """滚轮从下拉框上面滚过，滚的是页面，不换选着的那一项：选完它还拿着键盘，不管的话往下翻一翻，存着的世界等级就悄悄变了。方向键照旧。"""

    def eventFilter(self, _combo, event) -> bool:
        if event.type() != QEvent.Type.Wheel:
            return False
        event.ignore()                                         # 没人要的滚轮会交给外面那一层
        return True


class HuntPanel(Setting):
    """单子，和跑起来以后的样子。"""

    def __init__(self):
        super().__init__()
        self.behind, self.land, self.draft, self.told = Behind(), None, None, Guess()
        self.first_read = QTimer(self, singleShot=True)
        self.first_read.timeout.connect(lambda: self._survey())
        self.digging = Behind()                                # 看地形要几秒，另开一路：先照资料说着，不等它
        self.finding, self.refused, self._sifted, self._barred = False, "", None, ("", False)
        self._about = None                                     # 正问着「先去跑图吗」，问的时候哪几张还没扫过
        self.files, self.files_at = ((), {}), float("-inf")    # 本机资料的样子：(哪几版, 哪几张图的地形用不了)，和几时看的
        self.tops = {}                                         # 上次看到这个号最高能选第几级（unlocked）
        self.now = None                                        # 只来填单时，不用连跑起来以后的整块也做好
        self.form = QWidget()
        self.box.addWidget(self.form, 1)
        form = QVBoxLayout(self.form)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(look.ROW_GAP)
        area, inside = QScrollArea(), QWidget()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        inside.setObjectName("inside")
        area.setWidget(inside)
        self.area, self.sides = area, QBoxLayout(QBoxLayout.Direction.TopToBottom, inside)
        self.sides.setContentsMargins(0, 0, 4, 0)
        self.sides.setSpacing(18)
        left, right = QVBoxLayout(), QVBoxLayout()
        for column in (left, right):
            column.setSpacing(look.ROW_GAP)
            self.sides.addLayout(column, 1)
        self._make_kinds(left)
        self._make_rest(right)
        form.addWidget(area, 1)
        self.question = Ask()
        form.addWidget(self.question)
        self.danger, self.agree = Text(t("box.risk"), "small", "warn"), QCheckBox(t("first.risk_box"))
        self.agree.clicked.connect(lambda on: self.ask(Press("", "set_risk", bool(on))))       # 只有人亲手点才发
        form.addWidget(self.danger)
        form.addWidget(self.agree)
        self.go, self.settled = BigButton(look.BIG_BUTTON_SHORT), actions.Settled()
        self.go.clicked.connect(self._go)
        self.why, self.back = Text(face="small", ink="text2"), Link(t("hunt.pick_go"))
        self.back.clicked.connect(lambda: self.pressed.emit(Press("", "go_home")))
        form.addWidget(self.go)
        self.retry = small(t("set.data_again"), self._retry)
        reason = QHBoxLayout()
        reason.addWidget(self.why, 1)
        reason.addWidget(self.retry)
        form.addLayout(reason)
        form.addWidget(self.back)
        self.fixed = Link(t("hunt.link_fixed"))
        self.fixed.clicked.connect(lambda: (tested.notes().look_again(True), self.sync()))
        form.addWidget(self.fixed)
        self.desk_row = DeskLeft(self.pressed.emit)            # 换成在后台跑以后，后台桌面还没弄好的，这里也要说
        form.addWidget(self.desk_row)
        self.paint_style()

    def _make_running(self) -> None:
        """头一次要显示进度、问话或求助时才建，停下来再开还用它。"""
        from src.ui.panels.bench import in_order
        self.now = StartPanel(self)
        self.now.shrinks = False                               # 它在这一块里，不是一个小窗：缩成小条的话，问的话、能选的都看不见了
        self.now.asks_where = False                            # 换在哪里跑在首页，这里正打着，不给换
        self.now.pressed.connect(self.pressed)
        self.parts = Text(face="small", ink="text2")           # 正打着的时候：一圈多久；不止一种的，再一种一句。放在它自己会滚的中间那一截里，种类再多也挤不走大按钮
        self.now.middle.insertWidget(self.now.middle.count() - 1, self.parts)
        self.box.insertWidget(0, self.now, 1)
        name_all(self.now)
        in_order([self.now], self.add)                       # 键盘仍按这块在台面上的位置走。跑起来时单子收着，借它的按钮排个位置

    def _make_kinds(self, column) -> None:
        """在哪张图、打哪几种。"""
        self.last = Text(face="small", ink="text2")
        column.addWidget(self.last)
        self.region = TabStrip()
        for region in FULL_ORDER:
            self.region.add_tab(region, MAPS[region]).setAccessibleName(MAPS[region])
        self.region.current_changed.connect(lambda region: self._set(region=region))
        column.addWidget(Line(t("hunt.where"), self.region, under=True))
        self.low = choose([_level_name(n) for n in range(1, TOP + 1)], lambda i: self._set(low=i + 1))        # 打的时候用第几级。排在奇波前面：有哪几种、有几处，跟着它变
        self.low.installEventFilter(_Steady(self.low))
        self.low_row, self.low_say, self.low_go, self.low_cost = Line(t("hunt.low"), self.low, t("hunt.low_note")), Text(face="small", ink="text2"), Link(), Text(face="small", ink="text2")
        self.low_go.clicked.connect(self._take_better)
        self._offered = 0                                      # 那个链接上写着改成第几级。没摆出来是 0
        for widget in (self.low_row, self.low_say, self.low_go, self.low_cost):
            column.addWidget(widget)
        self.tiers = flip(lambda on: self._set(tiers=not on))
        column.addWidget(Line(t("hunt.tiers"), self.tiers, t("hunt.tiers_note")))
        column.addWidget(Text(t("hunt.what"), "panel"))
        self.empty = Text(t("hunt.first"), "small", "text2")
        column.addWidget(self.empty)
        self.rows, self.kinds = [], QVBoxLayout()
        self.kinds.setSpacing(6)
        column.addLayout(self.kinds)
        self.chance = Text(t("farm.equal"), "small", "text2")
        column.addWidget(self.chance)
        self.done = QCheckBox()                                # 主线做完了没有：选的这几种有地方在主线后面时才摆出来
        self.done.clicked.connect(lambda on: self._set(done=[one for one in FULL_ORDER if one in self.draft.done and one != self.draft.region or on and one == self.draft.region],
                                                       guessed=[one for one in self.draft.guessed if one != self.draft.region]))
        self.done.setToolTip(t("hunt.quest_tip"))
        self.done.hide()
        column.addWidget(self.done)
        self.add = Button(t("hunt.add_first"), "plus", "tonal", "small")
        self.add.clicked.connect(lambda: self._find(True))
        column.addWidget(self.add, 0, Qt.AlignmentFlag.AlignLeft)
        self.finder = QFrame()
        self.finder.setObjectName("card")
        self.finder.hide()
        column.addWidget(self.finder)
        column.addStretch(1)

    def _make_finder(self) -> None:
        """第一次点「加一种」才需要搜索框和列表。"""
        box = QVBoxLayout(self.finder)
        box.setContentsMargins(10, 10, 6, 10)
        box.setSpacing(6)
        self.word, self.shut = QLineEdit(), small(t("set.no"), lambda: self._find(False))
        self.word.setPlaceholderText(t("hunt.find"))
        self.word.setAccessibleName(t("hunt.find"))
        self.word.setClearButtonEnabled(True)
        self.word.textChanged.connect(lambda _text: self._sift())
        self.word.returnPressed.connect(self._first)
        self.list = List(KindCells(), lambda one: f"{one.name}，{said_places(one)}", t("hunt.what"))
        self.list.itemDelegate().setParent(self.list)
        self.list.setLayoutMode(QListView.LayoutMode.SinglePass)
        self.list.setFixedHeight(SHOW * KindCells.TALL + 2)
        self.list.pressed_row.connect(self._pick)
        self.nothing = Text(t("hunt.find_none"), "small", "text2")
        box.addWidget(row_of(self.word, self.shut, stretch=0))
        box.addWidget(self.list)
        box.addWidget(self.nothing)
        self.left_out = Text(face="note", ink="text3")         # 没列出来的还有几种
        box.addWidget(self.left_out)
        QWidget.setTabOrder(self.add, self.word)
        QWidget.setTabOrder(self.word, self.shut)
        QWidget.setTabOrder(self.shut, self.list)

    def _make_rest(self, column) -> None:
        """打多久、出了特殊的怎么办、大概会怎样。"""
        self.hours = TabStrip()
        for n in HOURS:
            self.hours.add_tab(str(n), t("hunt.hours_n", n=n)).setAccessibleName(t("hunt.hours_n", n=n))
        self.hours.current_changed.connect(lambda n: self._set(hours=int(n)))
        column.addWidget(Line(t("hunt.hours"), self.hours, under=True))
        self.who = TabStrip()
        for n in WHO:
            word = t("hunt.who_n", n=n) if n > 0 else t("hunt.who_here") if n else t("hunt.who_0")
            self.who.add_tab(str(n), word).setAccessibleName(word if n else t("hunt.who_0_full"))
        self.who.current_changed.connect(lambda n: self._set(who=int(n)))
        column.addWidget(Line(t("hunt.who"), self.who, t("hunt.who_note"), under=True))
        self.dress = flip(self._set_dress)
        self.dress_row = Line(t("hunt.dress"), self.dress, t("hunt.dress_note"))
        column.addWidget(self.dress_row)
        self.squads = flip(lambda on: self._set(squads=on))
        self.squads_row = Line(t("hunt.squads"), self.squads, t("hunt.squads_note"))
        column.addWidget(self.squads_row)
        column.addWidget(Text(t("hunt.special"), "panel"))
        self.call, self.catch = Radio(t("hunt.call"), lambda: None), Radio(t("hunt.catch"), lambda: None)
        self.call.radio.setChecked(True)
        self.catch.setEnabled(False)
        column.addWidget(self.call)
        self.catch_row = row_of(self.catch, Text(t("hunt.catch_later"), "small", "text3", wrap=False))
        self.catch_row.hide()                                       # 「自动捕捉」还没做好，先不摆出来。做好了把这一行和上面那句去掉
        column.addWidget(self.catch_row)
        self.raising = TabStrip()
        for key, word in (("top", t("hunt.raise_top")), ("stay", t("hunt.raise_stay"))):
            self.raising.add_tab(key, word).setAccessibleName(word)
        self.raising.current_changed.connect(lambda key: self._set(raise_first=key == "top"))
        self.raise_row = Line(t("hunt.raise"), self.raising, t("hunt.raise_note"), under=True)
        column.addWidget(self.raise_row)
        self.after = TabStrip()
        for key in ("stop", "continue"):
            self.after.add_tab(key, t(f"hunt.after_{key}")).setAccessibleName(t(f"hunt.after_{key}"))
        self.after.current_changed.connect(lambda key: self._set(then=key))
        column.addWidget(Line(t("hunt.after"), self.after, under=True))
        self.card, inside = QFrame(), QVBoxLayout()
        self.card.setObjectName("card")
        self.card.setLayout(inside)
        inside.setContentsMargins(*look.CARD_PAD)
        inside.setSpacing(4)
        self.all, self.within = Text(), Text(face="small")
        self.each, self.higher, self.others, self.level, self.night = (Text(face="small", ink="text2") for _ in range(5))
        self.sweep, self.sweep_go = Text(face="small", ink="warn"), Link(t("hunt.sweep_go"))
        self.sweep_go.clicked.connect(self._sweep)
        for widget in (Text(t("hunt.guess"), "panel"), self.all, self.within, self.each, self.higher, self.others, self.level, self.night, self.sweep, self.sweep_go,
                       Text(t("hunt.guess_note"), "note", "text3")):
            inside.addWidget(widget)
        column.addWidget(self.card)
        column.addStretch(1)

    def css(self) -> str:
        return super().css() + ROWS + f"QFrame#card QListView#rows {{background:{look.color('surface')};}}"

    def paint_style(self) -> None:
        # 跑起来那一块自带样式，单子的只挂在单子上，装进来时就不用把两份重新套一遍。
        style(self.form, self.css())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        beside = self.width() >= WIDE
        self.sides.setDirection(QBoxLayout.Direction.LeftToRight if beside else QBoxLayout.Direction.TopToBottom)
        self.sides.setStretch(0, int(beside))                  # 上下排的时候，多出来的高都归下面那半，中间不空一截
        self._make_room()

    def _make_room(self) -> None:
        left, top, right, low = self.box.getContentsMargins()
        need = 0 if self.question.isHidden() else self.question.heightForWidth(max(1, self.width() - left - right)) + self.form.layout().spacing()
        self.area.setVisible(not need or self.height() - top - low - need >= FOLD)

    # ---- 单子 ----
    def _prefs(self):
        return getattr(self.mode(), "prefs", None)

    def _load(self) -> None:
        prefs = self._prefs()
        self.draft, self.told = Draft.of(prefs.data.get("hunt") if prefs is not None else None), Guess()

    def _set(self, **values) -> None:
        """改了一样：记下来，重算一遍，马上画。"""
        self.draft, self.refused = Draft.of(self.draft.row() | values), ""
        if (prefs := self._prefs()) is not None:
            prefs.put(hunt=self.draft.row())
        self._hush()
        self._reckon()
        self.sync()

    def _hush(self) -> None:
        """正问着的那一句不问了，也不当成他点了「不」。"""
        self._about = None
        self.question.otherwise = None
        self.question.drop()

    def _wants(self, wants) -> None:
        wants = [*wants]
        land = self.land                                              # 替他勾的，那几种都不要了就跟着勾掉。地形还没看好的说不准，先留着
        stay = lambda region: land is None or any(land.quest(region, (one.code,)) or land.veiled(region, one.code) or not land.sure(region) and land.lock(region, (one.code,)) for one in wants)
        done = [one for one in self.draft.done if one not in self.draft.guessed or stay(one)]
        self._set(wants=[[one.code, one.family] for one in wants], done=done, guessed=[one for one in self.draft.guessed if one in done])

    def _take_better(self) -> None:
        """「改成几级，……」：只有他点了才换，软件不替他换。换成链接上写着的那一级：正重算着的时候，算好的已经清空了。这一行跟着就收起来了，键盘先放到下拉框上。"""
        if self._offered:
            self.low.setFocus()
            self._set(low=self._offered)

    def _family(self, want: Want, on: bool) -> None:
        """勾上以后它带着的那几种，单独加过的收掉，和列表里写「加过了」是一个意思。"""
        mine = Want(want.code, on)
        self._wants(mine if one == want else one for one in self.draft.wants if one == want or one.code not in mine.line.codes)

    def _drop(self, want: Want) -> None:
        self._wants(one for one in self.draft.wants if one != want)
        (self.word if self.finding else self.add).setFocus()   # 按着的那一行没了。不管的话焦点会跳到这一块外面

    # ---- 找一种加上 ----
    def _find(self, on: bool) -> None:
        if self.finder.layout() is None:
            if not on:
                return
            self._make_finder()
        self.finding = on
        self.word.clear()
        self.sync()
        (self.word if on else self.add).setFocus()

    def _sift(self) -> None:
        """这张图上有的在前，处数多的在前；换一级才有的排在它们后面，只在另一张图上有的再后面，加了那一行会写明白。外壳每一拍都会叫，什么都没变就不动：重排一次，键盘选到哪就丢了。"""
        if self.land is None:
            return
        region, word, done = self.draft.region, self.word.text().strip(), self.draft.done
        if (now := (self.land.stamp, region, self.draft.low, self.draft.tiers, word, done, self.draft.wants, *map(self.land.sure, FULL_ORDER))) == self._sifted:
            return
        self._sifted = now
        have, rows = self._have(), []
        kinds = {one: self.land.listed(one, self.draft.at(one), one in done, self.draft.tiers) for one in FULL_ORDER}
        for where in (region, *(one for one in FULL_ORDER if one != region)):
            for code, (n, other, locked) in kinds[where].items():
                if where == region or code not in kinds[region]:
                    rows.append(Kind(code, _name(code), n if where == region else 0, "" if where == region else MAPS[where], code in have, self.land.sure(where), where if locked else "", other, self.draft.at(where)))
        rows = sorted((one for one in rows if word in one.name), key=lambda one: (bool(one.there), bool(one.other), -one.here, one.name))
        self.list.show_rows(rows)
        self.list.setVisible(bool(rows))
        self.nothing.say("" if rows else self._missing(word))
        can = {code for one in FULL_ORDER for code in kinds[one]}
        out = {_name(code) for book in self.land.books.values() for spot in book.spots for code, _n in spot.members if code not in can and _fair(code)} - set(map(_name, can))
        self.left_out.say(t("hunt.find_rest", n=len(out)) if out and rows else "")
        self.left_out.setVisible(bool(out and rows))

    def _missing(self, word: str) -> str:
        """搜不到的，为什么。认得这个名字、只是去不了的，说真正的缘故：他在游戏里见过它，说「没有这种」他不信。"""
        from src.kibo.hunt_plan import told
        books = self.land.books
        code = next((code for book in books.values() for spot in book.spots for code, _n in spot.members if word and word in _name(code) and _fair(code)), "")
        return t("hunt.find_out", name=_name(code), told=told({region: self.land.alone(region, code, self.draft.at(region), region in self.draft.done) for region in books})) if code else t("hunt.find_none")

    def _have(self) -> set:
        """单子上已经有的，连同各自带着的进化形态。"""
        return {code for want in self.draft.wants for code in want.line.codes}

    def _first(self) -> None:
        if one := next((one for one in self.list.rows.rows if not one.have), None):
            self._pick(one)

    def _pick(self, one: Kind) -> None:
        if one.have:
            return
        family = self._have().isdisjoint(Want(one.id).line.codes)          # 它的进化形态已经单独加过了，就只加它自己，不重复算
        self.finding = False
        if one.locked:                                                     # 只在主线后面才有的，选了它就是他见得到
            self.draft = replace(self.draft, done=(*self.draft.done, one.locked), guessed=(*self.draft.guessed, one.locked))
        self._wants((*self.draft.wants, Want(one.id, family)))
        self.add.setFocus()

    # ---- 后台算 ----
    def _retry(self) -> None:
        if self.behind.busy or self.land is None or self.land.books:
            return
        self._survey(again=True)
        self.sync()

    def _survey(self, again=False) -> None:
        def read():
            land = survey()
            return land, unlocked() if land.books else {}      # 有群落才读世界等级，和群落一起在后台读
        self.behind.run(lambda: hunted(read) if again else read, self._surveyed)

    def _surveyed(self, read) -> None:
        self.land, self.tops = read or (Land(stamp=stamp()), {})
        self.files_at = float("-inf")                         # 资料换过，马上再看哪张图有地形，别用上一次的
        self.told = Guess()
        self._reckon()
        self.sync()

    def _dig(self) -> None:
        """选着的这张图还没看过地形的，放到后台去看。一张图只看一回，没看成的也不再试。软件正在跑别的时候不看，不和它抢。"""
        region, land, facts = self.draft.region, self.land, self.fed.facts
        if self.digging.busy or land is None or region not in land.books or region in land.sites or region in self.files[1] or facts is None or facts.phase != "idle":
            return
        self.digging.run(lambda: partial(dig, land, region), self._dug)

    def _dug(self, got) -> None:
        """看好了：这张图的几处换成准的。看的时候资料换过的不要了，照新的再看。换到别的图去了也记着，换回来就有。"""
        if got is None or self.land is None or self.land.stamp != got[0]:
            return
        _stamp, region, site, (kinds, full) = got
        self.land = replace(self.land, sites={**self.land.sites, region: site}, kinds={**self.land.kinds, **kinds}, full={**self.land.full, **full})
        if site is not None and region == self.draft.region:
            self._reckon()
        self.sync()

    def _reckon(self) -> None:
        if self.land is None:
            return
        if not self.behind.busy and (not self.draft.wants or self.draft.region not in self.land.books):
            self.told = Guess(self.draft, self._swept())     # 没有要算的，省得再起一个线程。正算着的照旧排在它后边，以免旧结果盖掉新的
            return
        self.behind.run(lambda: partial(guess, self.land, self.draft, self._swept()), self._reckoned)

    def _reckoned(self, told) -> None:
        if self.behind.next is None:                           # 算的时候又改了单子的，等后面那一次的
            self.told = told or Guess(self.draft)
            self.sync()

    def _swept(self) -> bool:
        return self.fed.facts is not None and not self._unswept()

    # ---- 开始 ----
    def _trouble(self) -> tuple:
        """现在为什么开始不了：(写什么, 要不要给「回首页去选」)。能开始是空串。"""
        facts, land = self.fed.facts, self.land
        if facts is None or land is None:
            return t("hunt.reading"), False
        if self.draft.region not in land.books:
            return data_pack.why() or t("hunt.no_data"), False
        if (bar := barred(self.draft.region, facts, self.files[1]))[0]:          # 排在「先加一种」前面：没地形、还没选在哪里跑的，头一眼就知道
            return bar
        if not self.draft.wants:
            return t("hunt.need_one"), False
        if self.told.why:
            told, top = self.told, self._top()
            return t("hunt.need_unlock", n=told.better, top=top) if told.better > max(top, self.draft.at()) else told.why, False
        if facts.phase != "idle" or facts.chore is not None and facts.chore.ok is None or going(find()):      # 正看着家园、背包的，一开始打就把它挤掉了
            return t("hunt.busy"), False
        if why := closed(facts):
            return why, False
        if not facts.risk:
            return t("first.risk_wait"), False
        return unfit(self.catch.radio.isChecked())[0], False

    def _go(self) -> None:
        if self.settled and self.told.fits(self.draft) and not self._trouble()[0]:         # 单子刚改过、还没算完的，去不去得了还不知道
            self.ask_right()

    def ask_right(self) -> None:
        """外服先试过一回了，还没说做对没有：先问这一句，和「每天刷新」问的一样。做对了的接着开始；没做对的关上，按钮下面写着为什么；先不说的，下回点开始再问。"""
        if not (doubt := actions.doubt(servers.HUNT)):
            self._ask_sweep()
            return

        def said(ok: bool) -> None:
            if not actions.judged(servers.HUNT, ok, doubt[1]):
                self.refused = t("hunt.not_kept")
            elif ok and actions.untried(servers.HUNT):          # 上回一圈没打完就停了：说做对了也还要再试一圈
                self.refused = t("hunt.not_whole")
            elif ok:
                self._ask_sweep()
                return
            self._back()
        self.question.ask(doubt[0], t("new.right"), t("new.later"), lambda: said(True), self._back, other=t("new.wrong"), instead=lambda: said(False))
        self.sync()

    def _ask_sweep(self) -> None:
        """今天还没扫过图：开始以前就问，免得人走开了，软件开好游戏在里面干等。"""
        if self._unswept():
            self._about = self._unswept()
            self.question.ask(self._sweep_words(), t("hunt.sweep_no"), t("hunt.sweep_go"), self._ask_left, self._sweep)
            self.sync()
        else:
            self._ask_left()

    def _ask_left(self) -> None:
        """今天标出过特殊奇波：调了世界等级，没抓的会不会不见，没人试过。同样几只答过一次就不再问。"""
        self._about = None
        left = left_of(self.fed.today, self.draft.region)
        if not self.draft.tiers or left <= hunting.passed:
            self._ask_first()
            return

        def on():
            hunting.passed.update(left)
            self._ask_left()                               # 再看一眼：这一句没人答就一直挂着，这中间可能又标出来一只
        self.question.ask(t("hunt.left", map=MAPS[self.draft.region], n=len(left)), t("hunt.left_no"), t("hunt.left_go"), on, self._see_left)
        self.sync()

    def _see_left(self) -> None:
        self.sync()
        self.pressed.emit(Press("", "see_found"))

    def _ask_first(self) -> None:
        """第一次用，先把要做什么说清楚，点了同意才去。那段话写在流程那边，和它真做的事放在一起。外服还没人试过的，更早问。"""
        if who := actions.newcomer(servers.HUNT):
            self.question.ask(actions.new_words(servers.HUNT), t("new.agree"), t("set.no"), lambda: self._agree(who, self._ask_first), self._back)
            self.sync()
            return
        if consent.given(*actions.HUNTING):
            self._ask_dress()
            return
        from src.tasks.hunt_hands import FIRST
        facts = self.fed.facts
        more = "\n\n" + t("hunt.first_desk", key=stop_key(facts)) if facts.where == "desk" else ""
        self.question.ask(FIRST + more, t("hunt.agree"), t("set.no"), lambda: self._agree(then=self._ask_dress), self._back)
        self.sync()

    def _set_dress(self, on: bool) -> None:
        if on:
            outfit.forget()                        # 上回换不回去、一直拦着的那份账：他自己弄好了，从头来
        self._set(dress=on)

    def _can_dress(self) -> bool:
        """这张单子换不换得了编队：点了「谁在场谁打」的，队伍一点都不动；外服那几页的字没核对过，不换。"""
        return self.draft.who != -1 and lang_of(getattr(self.fed.facts, "server", None)) not in servers.NAMES

    def _ask_dress(self) -> None:
        """头一回要动他的编队，单独问一句。不让动的也照样开始，那个开关替他关上。"""
        if not self.draft.dress or not self._can_dress():
            self._off()
            return
        if consent.given(*actions.DRESSING):
            self._ask_squads()
            return

        def no():
            self._set(dress=False)
            self._off()
        self.question.ask(t("hunt.dress_ask"), t("hunt.dress_yes"), t("hunt.dress_no"), lambda: self._agree(actions.DRESSING, self._ask_squads), no)
        self.sync()

    def _ask_squads(self) -> None:
        """换到他编好的另一队，又单独问一句：上面那一句答应过不碰别的队。"""
        if not self.draft.squads or self.draft.who != 0 or consent.given(*actions.PICKING_SQUAD):
            self._off()
            return

        def no():
            self._set(squads=False)
            self._off()
        self.question.ask(t("hunt.squads_ask"), t("hunt.squads_yes"), t("hunt.squads_no"), lambda: self._agree(actions.PICKING_SQUAD), no)
        self.sync()

    def _agree(self, who=actions.HUNTING, then=None) -> None:
        if actions.nod(*who):
            (then or self._off)()
        else:
            self.refused = t("hunt.not_kept")
            self._back()

    def _back(self) -> None:
        """不问了，大按钮又露出来。键盘也回到它上面，不管的话会跳到标题旁边的「拿出去」上，再按一下回车，整块就跑出去了。"""
        self.sync()
        self.go.setFocus()

    def _off(self) -> None:
        if self._trouble()[0] or not self.told.fits(self.draft):           # 问着的时候把游戏关了、又做起别的来了、资料换了正重算。为什么开始不了，按钮下面写着
            self._back()
            return
        self.refused = ""                                  # 上一回为什么没开始成。这回又没成的，外壳马上会叫 refuse() 重新写
        self.ask(Press("", "start_hunt", order_of(self.draft, self.told)))
        self.sync()
        self._stay()                                       # 问的那一句先收起来的，这时焦点已经跳出去了

    def refuse(self, words: str) -> None:
        """外壳说没开始成，写在按钮下面。"""
        self.refused = words
        self.sync()

    def _unswept(self) -> list:
        """今天还没从头扫过的图。"""
        return [region for region in FULL_ORDER if region not in self.fed.facts.done_today]

    def _sweep_words(self) -> str:
        left = self._unswept()
        what = MAPS[left[0]] if len(left) == 1 else t("hunt.two_maps")
        return t("hunt.sweep", n=self.told.richer, map=what) if self.told.richer > 1 else t("hunt.sweep_plain", map=what)

    def _sweep(self) -> None:
        """先去跑图：带到「开始跑图」那一块，选好图他自己点，不替他开始。"""
        self._hush()
        self.sync()
        self.pressed.emit(Press("", "see_block", "start"))

    # ---- 画 ----
    def _held(self) -> bool:
        now = QApplication.focusWidget()
        return now is not None and self.isAncestorOf(now)

    def sync(self) -> None:
        held = self._held()
        self._draw()
        if held and not self._held():                          # 手上的按钮收起来、变灰了，焦点会自己跳到这一块外面，再按一下回车就误触
            self._stay()

    def _stay(self) -> None:
        """键盘留在这一块里，落在这时候最要紧的那一个上。"""
        (self.now.go if self.now is not None and not self.now.isHidden() else self.word if self.finding else self.go if self.go.isEnabled() else self.add).setFocus()

    def _draw(self) -> None:
        if self.draft is None:
            self._load()
        # 头一眼先让后台读。群落没读回来以前连按钮都不能用，主线程不必抢着读一遍。
        if self.land is not None and _now() - self.files_at >= LOOK_S:
            self.files, self.files_at = (stamp(), grounds()), _now()
            self.tops = unlocked() if self.land.books else {}
        if self.land is None and not self.behind.busy:
            if not self.first_read.isActive():
                self.first_read.start()
        elif self.land is not None and self.land.stamp != self.files[0] and not self.behind.busy:
            self._survey()
        elif self.land is not None and not self.behind.busy and self.draft.wants and self.told.swept != self._swept():
            self._reckon()                                     # 图扫完了，或者过了凌晨 4 点：头一圈的机会不一样了
        busy = hunting.on(self.fed.facts)
        if busy and self.now is None:
            self._make_running()
        if self.now is not None:
            self.now.setVisible(busy)
        self.form.setVisible(not busy)
        if busy:
            hunt = self.fed.facts.hunt
            going = hunt is not None and self.fed.view.id in ("run", "self")          # 停下来问的时候不写：地方留给问的话和能选的
            self.parts.say("\n".join((*([f"{hunt.lap}。"] if hunt.lap else ()), *hunt.each)) if going else "")
            self.now.feed(self.fed)
            self.now.pill.hide()                               # 这一块的标题旁边已经挂着「会动鼠标键盘」
            self.settled.show(None)
            return
        self._dig()
        facts, draft = self.fed.facts, self.draft
        over = facts is not None and facts.flown == "hunt" and bool(facts.ending)
        self.last.say(t("hunt.last", told=facts.told) if over and facts.told else "")
        self.last.dress(ink="warn" if over and facts.hunt and facts.hunt.tier else "text2")        # 世界等级没调回去，得他自己动手
        put(self.region, draft.region)
        put(self.hours, str(draft.hours))
        put(self.who, str(draft.who))
        put(self.dress, draft.dress)
        put(self.squads, draft.squads)
        self.dress_row.setVisible(self._can_dress())
        self.squads_row.setVisible(self._can_dress() and draft.dress and draft.who == 0)          # 点名几号位上的，说的是现在这一队的几号位
        put(self.raising, "top" if draft.raise_first else "stay")
        self.raise_row.setVisible(draft.tiers)                 # 这个号还不能调世界等级的，没有这回事
        put(self.after, draft.after)
        put(self.tiers, not draft.tiers)
        self._sync_level()
        self._sync_rows()
        self._sync_guess()
        if self.told.fits(draft) or self.land is None or not draft.wants:
            self._barred = self._trouble()
        why, back = self._barred                               # 单子刚改过、还没算完的那一眼照旧，不闪
        if why == self.refused:                                # 这一页自己写着同一句，外面带来的就不用留了
            self.refused = ""
        if self._about is not None and self._about != self._unswept():         # 问着的时候他自己去把图跑完了，不能还劝他先去
            self._about = None
            self._hush()
        asking = not self.question.isHidden()                  # 问的时候，下面那几样先让开：小窗里放不下两排大按钮
        abroad = bool(why) and why == actions.no_hunt(lang_of(facts.server), facts.server) if facts else False            # 写在按钮上：下面那行小灰字没人注意，当成软件坏了（玩家 12-30）
        self.go.show_press(Press(t("hunt.go_abroad", server=facts.server) if abroad else t("hunt.go"), "start_hunt", on=not why))
        self.go.setVisible(not asking)
        missing = self.land is not None and not self.land.books
        self.retry.setVisible(missing and not asking)
        self.retry.setEnabled(not self.behind.busy)
        if missing and self.behind.busy:
            why = t("set.data_hunting")
        self._make_room()
        risky = facts is not None and not facts.risk and not asking
        self.danger.setVisible(risky)
        self.agree.setVisible(risky)
        put(self.agree, not risky)
        self.settled.show(None if why or asking else "go")
        told = self.told if self.told.draft == draft else Guess()           # 单子刚改过、还没重算出来的那一眼，先不写数
        ahead = t("hunt.go_sum_high" if draft.at() > _levels(draft.region)[0] else "hunt.go_sum", mean=told.mean, n=told.kills) if told.mean else ""        # 「大概会怎样」在下面，窗口小的时候要翻才看得到。高一级的快慢没量过，这一句里就要说
        self.why.say("" if asking else why or self.refused or ahead + (t("hunt.go_note_desk", key=stop_key(facts)) if facts is not None and facts.where == "desk" else t("hunt.go_note" if facts is None or facts.enter or facts.link == "on" else "hunt.go_note_hand")))       # 以前点过同意的看不到 first_desk，要小心的都得写在这一句里
        self.why.dress(ink="bad" if self.refused and not why else "text2")
        self.back.setVisible(back and not asking)
        self.fixed.setText(t("hunt.link_fixed_off" if p_auto.plan().get(p_auto.CHECK) is False else "hunt.link_fixed"))        # 关了开跑前核对的，任务不会再看
        self.fixed.setVisible(bool(why) and not asking and unfit(self.catch.radio.isChecked()) == (why, True))
        self.desk_row.show_left(facts, not asking and facts is not None and facts.where == "back")

    def _top(self) -> int:
        """上次看到这个号在这张图上最高能选第几级。没看过的当都能选。"""
        return self.tops.get(self.draft.region, TOP)

    def _sync_level(self) -> None:
        """打的时候用第几级，下面那几句：到了这张图上是第几级；要去打的几级、比不比队伍高；上次看到最高能选到哪；改成几级更合适，会换来什么。只提醒，不拦、不替他换。"""
        draft, told, land = self.draft, self.told, self.land
        put(self.low, draft.low - 1)
        self.low_row.setVisible(draft.tiers)
        if not draft.tiers or land is None and not draft.wants:
            self._offered = 0
            for widget in (self.low_say, self.low_go, self.low_cost):
                widget.hide()
            return
        if draft.wants and land is not None and not told.fits(draft):           # 还没算完的那一眼照旧，不闪
            return
        note = t("hunt.low_note") + (t("hunt.low_floor", map=MAPS[draft.region], n=draft.at()) if draft.at() != draft.low else "")
        said, warns = self._level_words()
        self.low_row.note.say(note)
        self.low_say.say(said)
        self.low_say.dress(ink="warn" if warns else "text2")
        if (tale := said if warns else note + said) != self.low.accessibleDescription():         # 念给读屏软件的：要紧的先说，平常那句就不念了
            self.low.setAccessibleDescription(tale)
        self._offer()

    def _level_words(self) -> tuple:
        """下拉框下面那几句，最要紧的在前：(写什么, 是不是要提醒他)。"""
        draft, told, land = self.draft, self.told, self.land
        at, floor, top, team, said, warns = draft.at(), _levels(draft.region)[0], self._top(), land.level if land is not None else None, [], False
        if land is not None and land.books and team is None and at > floor:
            said, warns = [t("hunt.low_unknown")], True
        if told.foes:
            (a, b), lv = told.foes, _span(told.foes)
            if team is not None and b > team:
                warns = True
                said.append(t("hunt.low_beyond" if told.why else "hunt.low_hard" if a > team else "hunt.low_hard_some", at=lv, n=team) + (t("hunt.low_hard_floor") if at == floor else "" if told.why else t("hunt.low_hard_down")))
            else:
                over = t("hunt.low_over") if told.here.strong else ""
                said.append(t("hunt.low_foes", at=lv, over=over) if team is None else t("hunt.low_foes_team", at=lv, over=over, n=team))
        if top < at:
            stops = told.least > top                           # 解锁到的那一级还碰不上单子上的几种：流程不会低一级打，会停下
            warns |= stops
            said.insert(0 if stops else len(said), t("hunt.low_locked_stop", name=_level_name(top), n=told.least) if stops else t("hunt.low_locked", name=_level_name(top)))
        if told.better > max(at, top):
            said.append(t("hunt.low_locked_up", names=self._gains(), n=told.better, name=_level_name(top)))
        return "".join(said), warns

    def _gains(self) -> str:
        gains = self.told.gains
        return t("hunt.and_more", name=gains[0], n=len(gains)) if len(gains) > 1 else "".join(gains)

    def _offer(self) -> None:
        """「改成几级，……」那个链接，和换过去要付出什么。那一级上次看到还没解锁的不摆：换了也是白换。"""
        told, team = self.told, self.land.level if self.land is not None else None
        self._offered = told.better if told.better <= self._top() else 0
        self.low_go.setVisible(bool(self._offered))
        cost = []
        if self._offered and told.gains:                       # 往下改的只会更好打
            top, now = (rung.foes[1] if rung.foes else 0 for rung in (told.there, told.here))
            if top > now > 0 if team is None else top > team:
                cost.append(t("hunt.low_cost_up" if team is None else "hunt.low_cost_hard", n=top))
            if told.there.places < told.here.places:
                cost.append(t("hunt.low_cost_few", old=told.here.places, n=told.there.places))
        self.low_cost.say(t("hunt.low_cost", told="，".join(cost)) if cost else "")
        if self._offered:
            self.low_go.setText(t("hunt.low_go_up", n=self._offered, names=self._gains()) if told.gains else t("hunt.low_go_down" if told.calm else "hunt.low_go_more", n=self._offered))
            self.low_go.setAccessibleName(f"{t('hunt.low')}{self.low_go.text()}")
            self.low_go.setAccessibleDescription(self.low_cost.text())

    def _sync_rows(self) -> None:
        draft, land = self.draft, self.land or Land()
        if [row.want for row in self.rows] != list(draft.wants):
            kept, codes = {row.want.code: row for row in self.rows}, {want.code for want in draft.wants}
            for row in self.rows:
                self.kinds.removeWidget(row)
                if row.want.code not in codes:
                    row.hide()
                    row.deleteLater()
            self.rows = [kept.get(want.code) or WantRow(want, self._family, self._drop) for want in draft.wants]       # 照编号认：只改了勾的不重造，键盘还在那个勾上
            for row, want in zip(self.rows, draft.wants):
                row.want = want
                self.kinds.addWidget(row)
        self.chance.setVisible(bool(self.rows))
        if self.rows:
            from src.ui.panels import p_stats
        for row in self.rows:
            row.streak.say(p_stats.farm_line(row.want.code))
            row.show_places(self.told.of(row.want) if self.told.fits(draft) else None, draft.region, self.told.own,
                            self.told.needs, draft.at() if draft.tiers else 0, self.told.sure, self.told.vain)
        lock = land.lock(draft.region, [code for want in draft.wants for code in want.line.codes]) if draft.wants else ""
        self.done.setVisible(bool(lock))
        self.done.setText(t("hunt.quest_done", quest=lock))
        self.done.setAccessibleName(self.done.text())
        put(self.done, draft.past)
        self.empty.setVisible(not self.rows and bool(land.books))
        self.add.setVisible(not self.finding)
        self.add.setEnabled(bool(land.books))
        self.add.setText(t("hunt.add" if self.rows else "hunt.add_first"))
        self.finder.setVisible(self.finding)
        if self.finding:
            self._sift()
        else:
            self._sifted = None

    def _sync_guess(self) -> None:
        told = self.told
        self.card.setVisible(bool(told.kills))
        if not told.kills:
            return
        self.all.say((t("hunt.guess_all", n=told.kills, mean=told.mean, most=told.most) if told.mean else t("hunt.guess_never")) + (f"\n{told.lap}。" if told.lap else ""))
        self.within.say(t("hunt.guess_in" if told.chance else "hunt.guess_little", hours=told.draft.hours, chance=told.chance) if told.mean else "")
        facts = self.fed.facts
        self.each.say("\n".join(t("hunt.guess_one" if one.mean else "hunt.guess_one_never", name=one.name, k=one.places, n=one.kills, mean=one.mean)
                                for one in told.shares) if len(told.shares) > 1 else "")
        self.higher.say(t("hunt.guess_high") if told.draft.at() > _levels(told.draft.region)[0] else "")
        self.others.say(t("hunt.others", names="、".join(told.others)) if told.others else "")
        self.level.say(t("hunt.no_level") if self.land is not None and self.land.level is None else "")
        self.night.say(t("hunt.past_four") + (t("hunt.past_four_desk") if facts.where == "desk" else "") if facts is not None and past_four(facts.now, told.draft.hours) else "")
        tell = facts is not None and bool(self._unswept())
        self.sweep.say(self._sweep_words() if tell else "")
        self.sweep_go.setVisible(tell)
