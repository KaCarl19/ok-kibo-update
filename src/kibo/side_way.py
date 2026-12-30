"""从上面下不去的蛋巢、宝箱，从旁边开着的那一面平着飞进去，停在它上面一点，后面照旧下坐骑、掉进去、按 F。

从哪一面、离多远开始、停在哪，是开发机照游戏的碰撞三角面算好随包带的（assets/side_ways.json，tools/build_side_ways.py）：
随包那份碰撞体粗一层，同一块石头凹进去的地方是填实的，现算会漏。学的是主人自己怎么拿的（2026-12-26 录像），约定见 docs/spec/eggs.md。
这里只决定下一步做什么；看画面、按键都由 port 去做，和 egg_pick 一样。"""
import json
import logging
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from src.kibo import egg_pick, look_down, servers
from src.kibo.egg_pick import CALM_S, HOLD_S, LOST, STUCK_SHARE, Miss
from src.kibo.route import angle_diff, bearing
from src.kibo.spot_approach import press_seconds

SHIPPED = Path(__file__).resolve().parents[2] / "assets" / "side_ways.json"
RAMP_M = 20.             # 起点比停的地方高的那几米，在最后这么远里降完
LEVEL_M = 1.2            # 高低差到这么多才升降
STRIDE_M, SHORT_M, SLOW_M = 12., 4., 14.     # 一下最多走多远；离得不到 SLOW_M 的（要边走边降的不到 RAMP_M），一下只走 SHORT_M
LAST_M, CLEAR_M = 6.5, 5.                    # 离得不到 LAST_M 就一下走完；在那以前每一下都要留出 CLEAR_M：再近，图标停到画面边上去，看不准了
STEPS, LIFTS, BUMPS = 30, 6, 2               # 最多走几步、升降几次；撞住几回就不再试
BACK_M, ASIDE = 3., 150  # 撞住了：侧着往后退这么远，换个角度再进
NOISE_M = 1.2            # 差走满不到这么多，是定位自己的误差，当走满
ENOUGH_M = 4.            # 撞住的时候离停的地方已经这么近：就在这里下，走过去。主人下坐骑多半隔着 1 到 3 米，最远 8 米
OUT_M, FAR_M = 1.2, 2.5  # 低头看偏了这么多就再挪一下；挪过还偏过后面这个数就不下去
FIT_M, FIT_SHARE = 3., .2                    # 图标算出来的地方和定位说的差到这么多（再加离它的两成），就是别的巢的
RIM_M, RIM_U, SLANT_DEG = 15., .2, 30.       # 停在上下边上的图标，米数最多说明高低差这么多；走的方向和镜头差到这么多，是贴着墙滑过去了
LOOKS, GLANCES = 5, (0, 0, 30, -60)          # 每个方向看几眼；没有就换个人扫一下再看，再左右转开看
BACKS = 8                # 退出去最多走几下
UNSEEN = "在旁边看不见蛋的图标，没有进去"
logger = logging.getLogger(__name__)


class Shut(Miss):
    """没进去。里头已经退出来再试过一回，传送走再来也一样，这一趟不再去。人动不了、认不出自己在哪的不算这种。"""
    again = False


@dataclass(frozen=True)
class Side:
    """开着的那一面。way：站在目标上往外看是哪个方向（度，0 是正北，顺时针）；start：从离停的地方几米开始往里飞，那里头上是空的；
    rise：开始的时候比停的时候高几米；停在目标的东边 east、北边 north、上面 high 米。"""
    way: float
    start: float
    rise: float
    east: float
    north: float
    high: float

    def at(self, spot, scale, metres=None):
        """那条线上离停的地方几米的一点（底图像素），不给就是起点。"""
        metres, a = self.start if metres is None else metres, math.radians(self.way)
        return spot.x + (self.east + metres * math.sin(a)) / scale, spot.y - (self.north + metres * math.cos(a)) / scale

    def path(self, spot, scale):
        """从停的地方到起点，隔 3 米一点（底图像素）：首领圈、禁飞区整条都要避开。"""
        return [self.at(spot, scale, metres) for metres in (*range(0, math.ceil(self.start), 3), self.start)]

    def above(self, metres):
        """离停的地方还有几米的时候，该比目标高几米。"""
        return self.high + self.rise * min(1., metres / RAMP_M)


@lru_cache(maxsize=1)
def _shipped():
    try:
        return json.loads(SHIPPED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("从哪一面进得去那张表读不出来，当一处都进不去", exc_info=True)
        return {}


def able():
    """玩的这个服许不许从旁边进。外服没放开：国服都还没实机飞过。"""
    from src.kibo.game_launcher import playing
    return servers.gate(playing() or servers.CN, servers.SIDE) == servers.OPEN


def sides(region, version):
    """这张图上从旁边进得去的：{编号: Side}。表不是照这一版地形算的、玩的这个服不许的，就是空的。"""
    table = _shipped() if able() else {}
    return {int(id): Side(*row) for id, row in table.get(region, {}).items()} if table.get("data") == str(version) else {}


def turned(east, north, yaw):
    """往东、往北几米 → 镜头的右边、前面几米。"""
    a = math.radians(yaw)
    return east * math.cos(a) - north * math.sin(a), east * math.sin(a) + north * math.cos(a)


def icon(port, spot, scale, yaw):
    """这个巢的蛋图标在人的 (右边几米, 前面几米, 下面几米)，这一眼没认出来是 None。远近、方向和定位都对得上的才是它的。"""
    marks, at = port.marks(), port.where()
    if not marks or at is None:
        return None
    gap, aim = math.dist(at, (spot.x, spot.y)) * scale, math.radians(angle_diff(bearing(*at, spot.x, spot.y), yaw))
    there = gap * math.sin(aim), gap * math.cos(aim)         # 照定位它该在哪
    best = None
    for u, v, metres in marks:
        if metres is None:
            continue
        far = metres + .5                                    # 写的米数是去尾的
        if rim := look_down.pinned(u, v):                    # 停在上下边上：方向看不准，只知道比人高还是低
            place = *there, math.copysign(math.sqrt(max(0., far ** 2 - gap ** 2)), v)
            if abs(u) > RIM_U or abs(place[2]) > RIM_M or gap < SHORT_M:
                continue
        else:
            place = look_down.level(u, v, far, port.pitch())
        off = math.dist(place[:2], there)
        if off <= FIT_M + FIT_SHARE * gap and (best is None or (rim, off) < best[0]):
            best = (rim, off), place
    return best and best[1]


def below(way, right, ahead):
    """停到巢上面了，低头看一眼图标，还偏一米多的再挪一下。看不见就照刚才推的算。"""
    port, side = way.port, way.side
    fine = max(OUT_M, math.hypot(side.east, side.north) + .5)     # 停的地方本来就不在正上方的
    for left in (1, 0):
        port.look_down()
        port.sleep(CALM_S)
        if (seen := egg_pick._find(port, side.high, 2)) is not None:
            right, ahead = seen[:2]
        off = math.hypot(right, ahead)
        port.note(egg_aim=[round(right, 2), round(ahead, 2)], egg_read=seen is not None)
        if off <= fine:
            break
        if not left:
            if off > max(FAR_M, fine):
                raise Shut("对不准蛋巢，没有下去")
            break
        port.level()                                         # 低着头往前是往下扎
        way.turn(math.degrees(math.atan2(right, ahead)))
        right, ahead = 0., off - way.ahead(off - fine + OUT_M / 2)
    return right, ahead


def enter(port, spot, side, scale, eye=icon, near=lambda: False, ready=lambda: None, settle=lambda way, right, ahead: (right, ahead)):
    """飞到那一面外头，降到差不多高，对准，平着飞进去。返回目标还在人的 (右边几米, 前面几米)。没进去的照原路退出来再试一回，还不行抛 Shut。
    eye 看目标在哪；near 说已经够得着、不用再走了；ready 是进去以前最后要看清的；settle 是停好以后再对一下。"""
    for left in (1, 0):
        way = _Way(port, spot, side, scale, eye)
        try:
            return settle(way, *way.fly(near, ready))
        except Shut as miss:
            port.say(f"{miss}，退出来{'再进一次' if left else ''}")
            if not way.back() or not left:                   # 退不出来也不硬退：站着、骑着都能开大地图传送，下一程先传送走
                raise


class _Way:
    def __init__(self, port, spot, side, scale, eye):
        self.port, self.spot, self.side, self.scale, self.eye, self.yaw = port, spot, side, scale, eye, None

    def turn(self, degrees):
        self.port.turn(degrees)
        self.yaw = (self.yaw + degrees) % 360

    def ahead(self, metres):
        """往前走这么远，返回真走了几米；认不出位置的当走到了。"""
        was = self.port.where()
        self.port.forward(min(press_seconds(metres), HOLD_S))
        self.port.sleep(CALM_S)
        now = self.port.where()
        if None in (was, now):
            return metres
        went = math.dist(was, now) * self.scale
        if went >= egg_pick.TRUST_M and abs(angle_diff(bearing(*was, *now), self.yaw)) < SLANT_DEG:         # 走的方向就是镜头的方向。差得多的是贴着墙滑过去了
            self.yaw = bearing(*was, *now)
        return metres if metres - went < NOISE_M else went

    def rise(self, metres):
        """升（正）降（负）这么多，升的时候碰到头是真。"""
        way = 1 if metres > 0 else -1
        hit = self.port.lift(way, self.port.seconds(way, abs(metres)))
        self.port.sleep(CALM_S)
        if self.port.gave_up():
            raise Miss("按了升降键，人没动")
        return hit and way > 0

    def look(self):
        for n, turn in enumerate(GLANCES):
            if n:
                self.port.scan()
                if turn:
                    self.turn(turn)
                self.port.sleep(CALM_S)
            for _ in range(LOOKS):
                if (seen := self.eye(self.port, self.spot, self.scale, self.yaw)) is not None:
                    return seen
                self.port.sleep(.25)
        raise Shut(UNSEEN)

    def fly(self, near, ready):
        port, side, spot = self.port, self.side, self.spot
        self.yaw = egg_pick._over(port, side.at(spot, self.scale), spot.height + side.above(side.start), self.scale, 0., LEVEL_M)
        port.level()
        at = port.where()
        self.yaw = port.yaw() if self.yaw is None else self.yaw
        if at is None or self.yaw is None:
            raise Miss("认不出自己在哪")
        self.turn(angle_diff(bearing(*at, spot.x, spot.y), self.yaw))
        port.sleep(CALM_S)
        ready()
        last, lifts, bumps = None, 0, 0                      # last：上一步以前离停的地方几米、该走几米
        for _ in range(STEPS):
            right, ahead, low = self.look()
            dx, dz = turned(side.east, side.north, self.yaw)
            away, turn = math.hypot(right + dx, ahead + dz), math.degrees(math.atan2(right + dx, ahead + dz))
            port.note(egg_side=round(away, 1), egg_aim=[round(right, 1), round(ahead, 1)], egg_high=round(low, 1))
            if near():
                return right, ahead
            if last is not None and last[0] - away < STUCK_SHARE * last[1]:
                if away <= ENOUGH_M:
                    return right, ahead
                bumps += 1
                if bumps > BUMPS:
                    raise Shut("旁边有东西挡着，进不去")
                port.say("前面有东西挡着，退一点换个角度")
                aside, last = ASIDE if bumps % 2 else -ASIDE, None
                self.turn(aside)
                self.ahead(BACK_M)
                self.turn(-aside)
                continue
            last = None
            slow = RAMP_M if side.rise else SLOW_M
            step = away if away <= LAST_M else min(SHORT_M, away - CLEAR_M) if away <= slow else min(STRIDE_M, away - slow + SHORT_M)
            rise = side.above(away - step / 2) - low
            if abs(rise) > LEVEL_M and lifts < LIFTS:
                lifts += 1
                if self.rise(rise):
                    raise Shut("头顶有东西挡着，进不去")
                continue
            if abs(rise) > 2 * LEVEL_M:
                raise Shut("和它对不到一样高，没有进去")
            if away <= .6:
                return right, ahead
            if abs(turn) > 3:
                self.turn(turn)
                right, ahead = turned(right, ahead, turn)
            went = self.ahead(step)
            if step == away and away - went <= ENOUGH_M:     # 最后一下：到了跟前图标会停到画面边上去，看不准，照真走了多远算
                return right, ahead - went
            last = away, step
        raise Shut("绕来绕去，没飞进去")

    def back(self):
        """照进来的那条线飞出去，到头上空的地方。退不动返回假。"""
        port, side = self.port, self.side
        if self.yaw is None:
            return False
        port.level()
        lost, goal = 0, side.at(self.spot, self.scale)
        for _ in range(BACKS):
            at = port.where()
            if at is None:
                lost += 1
                if lost >= LOST:
                    return False
                port.sleep(CALM_S)
                continue
            gap = math.dist(at, goal) * self.scale
            if gap <= SHORT_M:
                return True
            step = min(gap, STRIDE_M)
            self.turn(angle_diff(bearing(*at, *goal), self.yaw))
            up = side.above(side.start - gap + step) - side.above(side.start - gap)
            try:
                if up > .5 and self.rise(up) or self.ahead(step) < STUCK_SHARE * step:
                    return False
            except Miss:
                return False
        return False
