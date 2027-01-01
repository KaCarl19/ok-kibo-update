"""在洞里照走廊一段一段飞：转向、升降、前进，撞住了退一点再试一回，认不出位置就照原来的方向再飞一小段。约定见 docs/spec/caves.md。
只决定下一步做什么；眼睛和手由 port 给，和捡蛋（egg_pick）同一套：where、yaw、height、turn、lift、seconds、sleep、say、note，
另外 forward(秒, 看) 按着前进时隔一小会儿问一次「看」，它说真就松手。"""
import math

from src.kibo.caves import CALM_S, STRIDE_M
from src.kibo.egg_pick import LOST, STUCK_SHARE, TRUST_M
from src.kibo.route import angle_diff, bearing
from src.kibo.spot_approach import press_seconds

REACH_M, LAST_M = 2.5, 2.5       # 离拐弯的点这么近就去下一个；最后一个要近一些
LEVEL_M = 1.5                   # 高低差到这么多才升降
AIM_DEG, SLANT_DEG = 4., 30.    # 差这么多度就转；走的方向和镜头差得比后面这个还多，是贴着墙滑过去了
BRAKE_M = 6.5                   # 按着前进时，看到的位置离那一点还有这么远就松手：位置慢半拍，松手还要滑一截
STILL_S, STILL_M = 1.2, 1.5     # 按着前进，这么久没近这么多，就是顶住了
ASIDE_M = 4.                    # 看到的位置偏出那条线这么远，松手重新对
BLIND_M, BLINDS = 10., 2        # 认不出位置：照原来的方向再飞这么远，最多接着这么几回，到不了下一个弯
FIRST_M, SURE_M, SURE_DEG = 14., 6., 20.        # 刚拐过这么多度的弯、还没量准镜头朝哪：先飞这么远，照飞出去这么远的方向改准，再一口气飞
SHORT_M = 3.5                   # 不知道镜头朝哪：先飞这么一点，照飞出去的方向认
BACK_M, BUMPS = 4., 1           # 撞住了退这么远，重新对准再飞；一共只许这么几回，再撞就不来回磨了
BACKWARD_DEG = 120.             # 飞出去的方向和以为的差这么多度：贴着墙滑不会往回滑，是镜头朝哪认反了
STRAY_M = 20.                   # 偏出这一段这么远，当场停：再飞只会越走越远
STEPS = 90


class Shut(Exception):
    """飞不过去：撞住了、认不出位置、高度说不准。话是给人看的。人还停在洞里，由叫它的那边传送走。"""


def follow(port, path, scale, lid=math.inf, going=lambda: None, inside=False):
    """照 path [(x, y, 脚多高)] 从头飞到尾，人已经骑着、在头一点旁边。每一步以前问一次 going，不做了它自己抛异常。
    inside：人已经在洞里，去头一点以前先升到走廊那么高，不贴着地撞石头。"""
    return _Way(port, path, scale, lid, going, inside).fly()


class _Way:
    def __init__(self, port, path, scale, lid, going, inside=False):
        self.inside = inside
        self.port, self.path, self.scale, self.lid, self.going = port, [tuple(map(float, p)) for p in path], scale, lid, going
        self.sure = False                                    # 镜头朝哪是照飞出去的方向量过的，之后没有大转过
        self.yaw, self.bumps, self.last = port.yaw(), 0, None            # last：最近一次在哪，认不出的时候是推的
        self.first = None                                    # 头一眼在哪

    def fly(self):
        k, lost, blind = 0, 0, 0
        for _ in range(STEPS):
            self.going()
            goal, at = self.path[k], self.port.where()
            if at is None:
                lost += 1
                last = self.last
                left = 0. if last is None or self.yaw is None else self.gap(last, goal)
                if blind < BLINDS and left > REACH_M and abs(angle_diff(bearing(*last, *goal[:2]), self.yaw)) <= AIM_DEG + 2.:         # 直着飞到一半才丢的：洞里有一段底图没花纹，停着等不来
                    step, blind = min(BLIND_M, left - REACH_M / 2), blind + 1
                    self.port.forward(press_seconds(step), lambda _: False)
                    self.reckon(last, step)
                elif lost >= LOST:
                    raise Shut("在洞里认不出自己在哪")
                self.port.sleep(CALM_S)
                continue
            lost, blind, self.last, self.first = 0, 0, at, self.first or at
            gap = self.gap(at, goal)
            if self.strayed(at, self.path[k - 1] if k else self.first, goal) > STRAY_M:
                raise Shut("偏出洞里的走廊太远")
            if gap <= (LAST_M if k == len(self.path) - 1 else REACH_M):
                if k == len(self.path) - 1:
                    self.level(goal[2])
                    return
                k += 1
                continue
            aim = bearing(*at, *goal[:2])
            turn = 0. if self.yaw is None else angle_diff(aim, self.yaw)
            self.sure = self.sure and abs(turn) <= SURE_DEG
            step = min(gap, SHORT_M if self.yaw is None else STRIDE_M if self.sure else FIRST_M)
            if k or self.inside:                             # 从外面来的，头一点在口外面：先从上面飞到它那里再降，旁边可能就是山石
                self.level(max(self.high(k, at), self.high(k, tuple(p + (q - p) * step / gap for p, q in zip(at, goal)))))      # 先升后飞，先飞后降
            self.port.note(cave_at=list(at), cave_left=round(gap, 1), cave_next=k)
            if abs(turn) > AIM_DEG:
                self.port.turn(turn)
                self.port.sleep(CALM_S)
                self.yaw = aim
            if not self.ahead(at, goal, step):
                self.bumped()
        raise Shut("在洞里绕来绕去，没飞到头")

    def strayed(self, at, a, b):
        """离 a 到 b 这一段有几米。"""
        (x, y), (u, v) = ((q - p) * self.scale for p, q in zip(a[:2], at[:2])), ((q - p) * self.scale for p, q in zip(a[:2], b[:2]))
        along = max(0., min(1., (x * u + y * v) / max(1e-9, u * u + v * v)))
        return math.hypot(x - along * u, y - along * v)

    def reckon(self, at, step):
        """认不出位置的时候，照镜头的方向推现在在哪。"""
        a = math.radians(self.yaw)
        self.last = at[0] + step * math.sin(a) / self.scale, at[1] - step * math.cos(a) / self.scale

    def gap(self, a, b):
        return math.dist(a[:2], b[:2]) * self.scale

    def high(self, k, at):
        """走廊在这里脚该多高：前后两个点之间按远近算。"""
        a, b = self.path[max(0, k - 1)], self.path[k]
        whole = self.gap(a, b)
        share = min(1., self.gap(at, b) / whole) if whole else 0.
        return b[2] + (a[2] - b[2]) * share

    def level(self, want):
        want = min(want, self.lid - 2.)
        for _ in range(3):
            z = self.port.height()
            if z is None:
                raise Shut("在洞里说不准自己多高")
            if abs(want - z) <= LEVEL_M:
                return
            way = 1 if want > z else -1
            hit = self.port.lift(way, self.port.seconds(way, abs(want - z)))
            self.port.sleep(CALM_S)
            if self.port.gave_up():
                raise Shut("按了升降键，人没动")
            if hit:                                          # 踩到地了、顶到头了：高度账已经照碰到的那一层改准，再看一眼
                continue
        if self.port.height() - want > 2 * LEVEL_M or want - self.port.height() > 2 * LEVEL_M:
            raise Shut("高度对不上洞里的走廊")

    def ahead(self, at, goal, step):
        """往前飞这么远。顶住了返回假。"""
        port, whole, known = self.port, self.gap(at, goal), self.yaw is not None
        aim, best = bearing(*at, *goal[:2]), [whole, 0.]

        def look(seconds):
            """按着的时候隔一会儿看一眼，该松手了是真。seconds：按了多久。"""
            here = port.where()
            if here is None:
                return False                                 # 断一两眼接着飞，按的时间本来就算好了
            gap, a = self.gap(here, goal), math.radians(aim)
            if gap < best[0] - STILL_M:
                best[:] = gap, seconds
            off = ((here[0] - at[0]) * math.cos(a) + (here[1] - at[1]) * math.sin(a)) * self.scale
            return known and (step > 2 * BRAKE_M and gap <= whole - step + BRAKE_M or seconds - best[1] > STILL_S or abs(off) > ASIDE_M or gap > whole + ASIDE_M)
        port.forward(press_seconds(step), look)
        port.sleep(CALM_S)
        now = port.where()
        if now is None:
            if known:
                self.reckon(at, step)
            return True
        slant = abs(angle_diff(bearing(*at, *now), self.yaw)) if known else 0.
        if self.gap(at, now) >= TRUST_M and (slant < SLANT_DEG or slant > BACKWARD_DEG):
            self.yaw = bearing(*at, *now)                    # 走的方向就是镜头的方向，比小地图箭头准
            self.sure = self.gap(at, now) >= SURE_M
            if slant > BACKWARD_DEG:                         # 朝反方向飞出去了，不是撞住
                return True
            a, b = math.radians(aim), math.radians(self.yaw)
            if self.gap(at, now) * math.cos(a - b) >= whole:         # 滑过了那一点，离它反而没近多少：也不是撞住
                return True
        return not known and self.yaw is not None or whole - self.gap(now, goal) > STUCK_SHARE * min(step, BRAKE_M)

    def bumped(self):
        self.bumps += 1
        if self.bumps > BUMPS:
            raise Shut("洞里有东西挡着，过不去")
        self.port.say("洞里有东西挡着，退一点再试一回")
        self.port.turn(180.)
        self.port.sleep(CALM_S)
        self.port.forward(press_seconds(BACK_M), lambda _: False)
        self.port.sleep(CALM_S)
        self.yaw = self.port.yaw() if self.yaw is None else (self.yaw + 180.) % 360
