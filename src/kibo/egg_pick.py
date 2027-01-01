"""飞到蛋巢附近以后，把蛋捡起来。只决定下一步做什么；看画面、按键都由 port 去做，自动跑图任务给它。

照小地图定位飞到大约正上方，再把镜头压到底，照画面上的蛋图标一段一段往下降、挪准，停在蛋上面两三米下坐骑，人直直落进巢里。
从上面下不去的，从旁边开着的那一面平着飞进去（side_way），下坐骑以后是一样的。
不能骑着压到底：坐骑身子大，会被蛋顶到一旁，人就落在巢外面。蛋在背后时不给提示，要原地转身。看到「神秘的蛋？？」按 F，
三秒后全屏弹出「获得！」，按 Esc 关。实机怎么量的见 docs/spec/eggs.md。"""
import math
from typing import Protocol

from src.kibo import look_down
from src.kibo.route import angle_diff, bearing
from src.kibo.spot_approach import Approach, press_seconds

REACH_M = 1.2            # 照定位飞到这么近就低头看图标
HIGH_M, BAND_M = 12., 9.     # 比蛋高这么多再低头看：往前飞的时候会往下扎，要留地方；高出这个数再加 BAND_M 以内都行
STEPS, LOST = 24, 8      # 最多走几步；连着几次认不出位置就算了
CALM_S = .7              # 走一步、转一下以后，等人停稳、位置跟上
TURNED_S = .15           # 停着只转了镜头、人没挪，下一步又是往前的，等这么久就走：低头对准那几步一直是转完马上按前进
TRUST_M = 2.5            # 走出这么远，走的方向就是镜头的方向，比小地图箭头准
HOLD_S = 1.6             # 前进一次最多按这么久：按满两三秒，游戏会自己一直往前跑
STUCK_SHARE, OVER_M, CLIMBS = .3, 6., 3      # 只走了该走的三成：前面有东西，升这么多再走；最多升几次
ROOFS = 2                # 升的时候顶到东西，这么多次就不再试
AIMS, CLOSE_M, FLOOR_M = 12, .45, 4.         # 低头最多挪几次、降几次；偏这么近就不挪了；离蛋这么高以下不再往前扎
CLOSE_SHARE = .02        # 离得高的时候，偏不到高度的这么多就先降下去再细对：镜头俯角差半度，八十米高看着就偏七十厘米，怎么挪都对不进去
AHEAD, DOWN = .33, .94   # 镜头压到底时按前进：每飞 1 米往前这么多、往下这么多
NEXT_M, DROP_M = 6., 2.5     # 先降到比蛋高这么多，再看一眼；停在蛋上面这么高就下坐骑
SHY_M = 1.5              # 米数一次都没读出来，全凭推算：多留这么高，推算平常就差一两米
OUT_M = 1.2              # 看着还偏这么多就不下去：会落在巢外面，屋顶、石头顶上的会掉到街上
LOOKS, READS = 9, 3      # 图标最多找几眼；看到了但读不出米数，再看这么几眼
BLANKS = 60              # 没有画面的那几眼不算，最多等这么多眼
NEAR_M, GAZE = 8., .33   # 图标算出来离人这么近（米）才是这个巢的；读不出米数的，看它离「正下方」该在的地方多远（画面高的几倍）
RIM_M = 5.               # 钉在画面边缘的图标，写的米数和推算的高度差不到这么多才算这个巢的
UPS, LOW_OFF_M = 2, .7   # 已经很低了还偏这么多：升回去对准再下，最多几次
EARLY_S, OFFER_S = .9, .9    # 下来以后站稳要这么久，马上按 F 没反应；「神秘的蛋」等这么久，没有就转个身再等
TURNS = None, 180, 0, 270, 90    # 依次朝镜头的哪边转：先不动，再后、前、左、右，转完回到原处
FAR_STEPS = 8            # 从旁边进去的，下来的地方离得远一点，最多挪这么多下
BESIDE_M, STEP_M = .45, .35      # 下来之前看着还偏这么多，就先朝蛋那边挪；点一下大约挪多少
TAKES, WAIT_S, AGAIN_S = 3, 6., 2.           # F 最多按几次；「获得」最多等这么久；过这么久提示还在就是没按上
SPECIAL = "旁边有特殊奇波"                      # 一刀都不挥，走开，这一趟不再来
STRAYED = "缠上来的奇波打掉了，可是没能回到原来站的地方"            # 这种多给一回：重新飞过来捡
SILENT = "按了 F，没看到「获得」", "按了几次 F 都没反应"      # 够得着，按了却没捡起来的两种。连着好几个都这样，多半是蛋的背包满了
ROOFED, CAVED = "头顶有东西盖着，从旁边也飞不进去", "在山洞里，从旁边也飞不进去"
ROOF_M, CAVE_M = 1.5, 3.  # 有东西悬在蛋上面这么高以上，从上面下不去；地面比蛋还高出这么多，蛋在地底下
EGG = "蛋"
GATHER = ("灌木", "红果", "清月果", "苦阳果", "桃荔子", "汁石", "斑红菇", "雾荧蕈", "晶幽莓",       # 挡在蛋前面、采了也没关系的：灌木、浆果、
          "曼德龙草", "水霖花", "余烬菇", "空之莲", "霜狼茅", "震雷果", "喵须草", "夜明菇", "薰影草",      # 药材、
          "加杜莲", "岚灵花", "飞燕花", "金露花", "金麦", "玉米", "红萝", "新月薯", "狼椒", "红茄",        # 花和野菜（名字照游戏资料）
          "包菜", "鹰咬豆", "南瓜", "水灵瓜", "派派")


class Miss(Exception):
    """没捡成，话是给用户看的。gone：看过了，那里没有蛋。extra：不占试几回的名额，再来一回。"""

    def __init__(self, why, gone=False, extra=False):
        super().__init__(why)
        self.gone, self.extra = gone, extra


class Port(Protocol):
    def where(self): ...                    # 现在的底图像素 (x, y)，认不出是 None
    def yaw(self): ...                      # 镜头朝哪（度），不知道是 None
    def height(self): ...                   # 推算的绝对高度，不知道是 None
    def marks(self): ...                    # 画面上的蛋图标 [(离正中往右, 往下, 米或 None)]，按画面高算；没有画面是 None
    def mounted(self): ...
    def offers(self): ...                   # 能按 F 的几行字，从上到下。按 F 选中的是第一行
    def reward(self): ...                   # 弹出「获得」了就是上面写的蛋名，没弹是 None
    def seconds(self, way, metres): ...     # 悬着升（1）、降（-1）这么多要按多久
    def turn(self, degrees): ...
    def face(self, way): ...                # 站在地上，朝镜头的这一边（度，顺时针）转过去，会挪小半步
    def look_down(self): ...                # 镜头压到底
    def level(self): ...                    # 镜头放平
    def pitch(self): ...                    # 放平以后镜头还低着几度
    def scan(self): ...                     # 换个人，附近的蛋图标会冒出来
    def forward(self, seconds): ...
    def lift(self, way, seconds): ...       # 原地升降，中途碰到东西返回 True
    def gave_up(self): ...                  # 连着几次按了升降键，人都没动
    def dismount(self): ...
    def clear(self): ...                    # 被普通奇波缠上了就先打掉，打过返回真；没有被缠上是假；打不得、没打掉的抛 Miss
    def take(self): ...                     # 按 F
    def close(self): ...                    # 按 Esc 关掉「获得」
    def sleep(self, seconds): ...
    def say(self, text): ...
    def note(self, **fields): ...           # 记进跑图记录，事后好查
    def still(self, name): ...              # 现在这一眼存一张小图，放在跑图记录里


def closed(ground, nest, zones=(), bosses=()):
    """这个巢为什么不去，能去是空串。ground 是真实地面（exact_ground），zones 是禁飞区，bosses 是 [(位置, 领地半径)]，都按底图像素。
    知道从旁边哪一面进得去的（nest.side），地形就不拦了。"""
    x, y = nest.x, nest.y
    side = getattr(nest, "side", None)
    spots = [(x, y), *(side.path(nest, ground.scale) if side else ())]           # 从旁边进的，外头那一点、飞进去的那条线也不许碰着
    if any(zone.contains(at) for zone in zones for at in spots):
        return "在禁飞区里"
    if any(math.dist(at, xy) <= radius for xy, radius in bosses for at in spots):
        return "在首领的领地里"
    if side:
        return ""
    base = ground.surface(x, y)
    if base is None:
        return "没有那里的地形"
    if base > nest.height + CAVE_M:
        return CAVED
    if any(low > nest.height + ROOF_M for low, _ in ground.overhead(x, y)):
        return ROOFED
    return ""


def pick(port, nest, scale):
    """捡起来，返回是什么蛋；没捡成抛 Miss。nest 有 x、y（底图像素）和 height（绝对高度）；scale 是米每像素。"""
    if side := getattr(nest, "side", None):
        from src.kibo import side_way
        ways = _towards(*side_way.enter(port, nest, side, scale, settle=side_way.below), FAR_STEPS)
    else:
        _over(port, (nest.x, nest.y), nest.height, scale)
        ways = _towards(*_down(port, nest.height))
    port.dismount()
    if port.mounted() is not False:
        raise Miss("下不了坐骑")
    port.sleep(EARLY_S)
    fought = False
    for n in range(TAKES):
        fought |= (now := port.clear())                     # 按 F 以前，和上一下没捡成以后：有奇波在打人，捡的动作会被撞断
        if why := _offered(port, () if n or now else ways):        # 站在斜的地方会滑，刚看到的提示按之前可能又没了：转身找回来
            raise Miss(STRAYED, extra=True) if fought else Miss(SILENT[0] if n else why)
        port.take()
        port.still(f"egg_{nest.id}_f{n + 1}")
        if (name := _taken(port)) is not None:
            port.close()
            return name
    raise Miss(SILENT[1])


def _over(port, spot, height, scale, high=HIGH_M, band=BAND_M):
    """照定位飞到大约正上方，比蛋高十几米（high 到 high 加 band）。返回镜头朝哪，不知道是 None。"""
    port.sleep(CALM_S)                                      # 刚飞到，还在往前滑
    way, yaw = Approach(spot, height + high, scale, port.seconds, REACH_M, band), port.yaw()
    last, lost, climbs, roofs, short = None, 0, 0, 0, False         # last：上一步往前走之前在哪、该走多远；short：刚转完镜头，还没等满
    port.gave_up()                                          # 路上留下的不算
    for _ in range(STEPS):
        at = port.where()
        if at is None:
            lost += 1
            if lost >= LOST:
                raise Miss("认不出自己在哪")
            port.sleep(CALM_S)
            continue
        lost = 0
        if last is not None:
            went = math.dist(last[0], at) * scale
            if went >= TRUST_M or went >= 1.2 and yaw is not None and abs(angle_diff(bearing(*last[0], *at), yaw)) > 35:
                yaw = bearing(*last[0], *at)
            elif last[1] >= TRUST_M and went < STUCK_SHARE * last[1]:
                climbs += 1
                if climbs > CLIMBS:
                    raise Miss("前面有东西挡着，过不去")
                port.say("前面有东西挡着，升高一点再过去")
                port.lift(1, port.seconds(1, OVER_M))
            last = None
        z = port.height()
        if yaw is None:
            what, much = "forward", .45
        else:
            what, much = way.step(*at, yaw, z)
        if short and what != "forward":
            port.sleep(CALM_S - TURNED_S)
        short = what == "turn"
        port.note(egg_step=what, egg_much=round(much, 2), egg_at=list(at), egg_yaw=yaw and round(yaw), egg_high=None if z is None else round(z - height, 1))
        if what in ("there", "lost"):                       # 不知道多高也行：低头看图标上写的米数
            return yaw
        if what == "turn":
            port.turn(much)
            yaw = (yaw + much) % 360
        elif what == "forward":
            last = at, min(way.gap(*at), 12.) if yaw is not None else 0.
            port.forward(min(much, HOLD_S))
        elif port.lift(1 if what == "up" else -1, much):
            roofs += what == "up"
            if roofs >= ROOFS:                                  # 再按也一样，换个方向重新飞过来
                raise Miss("头顶有东西挡着，升不上去")
            if what == "down" and not high:                     # 从旁边进的要降到差不多高，先踩到地了：推算的比真的高
                return yaw
        if port.gave_up():                                      # 再按也一样，以前每两秒再试一次，走完步数才停（两回实飞各站了四十来秒）
            raise Miss("按了升降键，人没动，先放过这一个")
        port.sleep(TURNED_S if short else CALM_S)
    raise Miss("绕来绕去，没停到它上面")


def _find(port, high, looks=LOOKS):
    """低头看着，这个巢的蛋在哪：(在人右边几米, 前面几米, 下面几米, 米数读出来没有)。high 是大约比它高多少，不知道是 None。looks 不到三眼就不转身。
    图标写着的米数最准，推算的高度可能差十几米，不能拿它去否定图标。找了好几眼、换了方向都没有是 None。"""
    best, since, k, blanks = None, 0, 0, 0
    while k < looks:
        marks = port.marks()
        if marks is None:
            blanks += 1
            if blanks > BLANKS:
                raise Miss("一直没有画面，看不见蛋在哪")
            port.sleep(.25)
            continue
        for u, v, metres in marks:
            below = metres + .5 if metres is not None else HIGH_M if high is None else max(1., high)     # 都不知道就按平时那么高算
            (right, ahead), rim = look_down.offset(u, v, below), look_down.pinned(u, v)
            near = math.hypot(right, ahead) <= NEAR_M if metres is not None else math.dist((u, v), look_down.project(0., 0., below)) <= GAZE
            # 三十米外的巢，图标也会钉到这附近来：它写的米数一定比推算的高度大得多，读不出米数就不能认
            near &= not rim or None not in (metres, high) and below - high <= RIM_M
            rank = metres is None, rim, math.hypot(right, ahead)
            if near and (best is None or rank < best[0]):
                best, since = (rank, (right, ahead, below, metres is not None)), since or k
        if best is not None and (best[1][3] or k >= since + READS):
            return best[1]
        if best is None and k in (2, 5):
            port.turn(90)                                   # 图标压在翅膀上认不出来，换个方向看；转过半圈，本巢一定不在下缘了
        port.sleep(.25)
        k += 1
    return best and best[1]


def _down(port, height):
    """镜头压到底，照图标把剩下的一两米挪准，一段一段降到蛋上面两三米。返回蛋还在人的 (右边几米, 前面几米)。
    高度自己记：低着头往前会往下扎，按键推不出来。对不准就不下去。"""
    port.look_down()
    z = port.height()
    high, known, sure, ups = None if z is None else z - height, z is not None, False, 0        # sure：米数读出来过
    for n in range(AIMS):
        port.sleep(CALM_S)
        seen = _find(port, high)
        if seen is None and not n:
            raise Miss("飞到上面看过了，没有蛋", gone=True)
        right, ahead, high, read = seen or (0., 0., high, False)        # 刚才还看得见，现在被身子挡住了：按挪准了算
        known, sure = known or read, sure or read
        drop, away, low = DROP_M if sure else DROP_M + SHY_M, math.hypot(right, ahead), high <= FLOOR_M + 1.
        port.note(egg_aim=[round(right, 2), round(ahead, 2)], egg_high=round(high, 1), egg_read=read)
        if not low and away > max(CLOSE_M, CLOSE_SHARE * high):
            if abs(turn := math.degrees(math.atan2(right, ahead))) > 8:
                port.turn(turn)
            far = min(away / AHEAD, (high - FLOOR_M) / DOWN)
            port.forward(press_seconds(far))
            high -= far * DOWN
        elif low and away > LOW_OFF_M and ups < UPS:
            ups += 1
            port.lift(1, port.seconds(1, NEXT_M + 1. - high))
            high = NEXT_M + 1.
        elif low and away > OUT_M:
            raise Miss("对不准蛋巢，没有下去")
        elif high <= drop + 1.:
            break
        else:
            goal = drop if high <= NEXT_M + 2. else NEXT_M
            port.lift(-1, port.seconds(-1, high - goal))
            high = goal
    else:
        raise Miss("对不准蛋巢，没有下去")
    if known and not sure and seen is not None:
        # 全凭推算：转半圈再看一眼。高度对的话，算出来的前后正好反过来；两回都在身后，就是人比推算的高得多
        port.turn(180)
        port.sleep(CALM_S)
        back = _find(port, high)
        if back is not None and (back[2] > drop + 2. if back[3] else ahead + back[1] < -1.):
            known = False
        right, ahead = back[:2] if back is not None else (-right, -ahead)
    if not known:
        raise Miss("看不清离蛋还有多高，不敢下去")
    return right, ahead


def _towards(right, ahead, most=5):
    """落下来时蛋还在旁边：依次朝镜头的哪边点一下，能挪到它跟前。最多点几下。"""
    ways = []
    while math.hypot(right, ahead) > BESIDE_M and len(ways) < most:
        if abs(right) > abs(ahead):
            ways.append(90 if right > 0 else 270)
            right -= math.copysign(STEP_M, right)
        else:
            ways.append(0 if ahead > 0 else 180)
            ahead -= math.copysign(STEP_M, ahead)
    return ways


def _taken(port):
    """按了 F 以后等「获得」，返回蛋名（认不出是空串）。提示还在就是没按上，等太久也算没有，返回 None。"""
    for k in range(1, round(WAIT_S / .5) + 1):
        port.sleep(.5)
        if (name := port.reward()) is not None:
            if name:
                return name
            port.sleep(.6)                                  # 「获得！」先出来，蛋名晚一点
            return port.reward() or ""
        if k * .5 >= AGAIN_S and (rows := port.offers()) and EGG in rows[0]:
            return None
    return None


def _offered(port, ways=()):
    """下来以后，等「神秘的蛋」出现在第一行。蛋在背后就不出来：朝四面各转一下。等到了是空串，等不到返回为什么。
    ways：知道蛋在哪边，先往那边挪。"""
    seen = False
    for way in (None, *ways, *TURNS[1:]):
        if way is not None:
            port.face(way)
        hits = 0
        for _ in range(round(OFFER_S / .3) + (way is not None)):
            port.sleep(.3)
            rows = port.offers()
            for _ in range(2):                              # 花草排在前面，采掉它就轮到蛋了
                if not rows or not any(EGG in row for row in rows) or not any(word in rows[0] for word in GATHER):
                    break
                port.take()
                port.sleep(1.5)
                rows = port.offers()
            first = bool(rows) and EGG in rows[0]
            hits = hits + 1 if first else 0
            if hits > (way is not None):                    # 转身会挪半步，提示可能只闪一下：连着两眼都在才算
                return ""
            seen |= not first and any(EGG in row for row in rows)
        if seen:
            break
    return "能按 F 的第一样是别的东西，没有按" if seen else "落在蛋巢外面了，够不着蛋"
