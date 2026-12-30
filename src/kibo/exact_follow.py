"""按真实地形贴地飞：把 exact_ground、terrain_follow、altitude_ledger 接到导航上。

route.Navigator 继承 ExactFollow。只有贴地开关打开、是整图回放、本机有数据包时才生效；否则 _exact() 返回 None，
导航照原来的方式飞。这里不直接碰键鼠，升降和前进都走 Navigator 已有的 _climb、_descend、forward。
约定见 docs/spec/exact-terrain-flight.md。
"""
from __future__ import annotations

import cmath
import copy
import math
from collections import deque
from dataclasses import replace

import numpy as np

from src.kibo.altitude_ledger import ANCHOR_SIGMA_M, GAME_STEP_S, LID_SLACK_M, AltitudeLedger
from src.kibo.climb_budget import LEAST_M, ClimbBudget
from src.kibo.exact_ground import LOW_M, TALL_BODY_M, UNDER_M
from src.kibo.flight_motion import ACCEL, BRAKE, REST_GAP_S, summon_rise
from src.kibo.flight_rates import IDLE_CM
from src.kibo.ground_doubt import GroundDoubt
from src.kibo.still_watch import SETTLE_S
from src.kibo.terrain_follow import UP_MARGIN, can_touch, cautious, keep_going, plan
from src.kibo.weave import weave

REACH_M = 90.            # 往前看这么远
REACT_S = .5             # 从决定到真正开始升的时间
COURSE_M = 14.           # 转向要一会儿：照现在的航向再飞这么远，高度也要够
TURN_DELAY_M, TURN_PER_M = 4., 8.   # 其间先直着飞这么远，再每米转这么多度去对准要去的方向（模拟里擦碰少了一半多）
STALL_S = 1.2            # 按着前进时，看最近这么久实际走了多远
STALL_SHARE = .3         # 不到该走的这么多，就是没往前走
STALL_MIN_M = 6.         # 按算法至少该走这么远才下结论
STALL_BLIND_S = 2.5      # 画面看不出有没有停住时，要这么久没往前走才算
STALL_GAP_S = 1.5        # 两次看位置隔了这么久：多半是游戏或取画面卡住了，那段时间人没在飞，不能算「该走多远」
STILL_S = .3             # 位置不动、画面也停住这么久：顶住了
SLIDE_S, SLIDE_GAP_S = 4., 1.6   # 贴着墙慢慢蹭：画面还在动，但这么久没走出该走的三成；其间位置隔不到 1.6 秒就变一次，说明定位没卡住
LEVEL_WAIT_S = 1.2       # 平飞这么久之后的读数才用来认坐骑的速度
LID_LOOK_M = 4.          # 看到的位置慢半拍：头顶有没有东西，要连再往前这么远一起看
LID_PAST_S = 1.          # 这么久之内确实到过它底下，才算头顶的东西；桥面、木栈道在脚下时不算
ROOF_SIGMA_M = 3.        # 顶到头上的东西时，按碰到那一刻推算的高度大约准到这么多
ROOF_FIT_M = 5.          # 和数据里头顶那块的底面差不到这么多，就认定顶到的是它
IDLE_TRIES = 2           # 连着这么多次按键都没起作用：人卡住了，交给上一层换地方
BLIND_M, BLIND_SIDE_DEG, BLIND_OVER_M = 45., 10., 1.   # 丢了定位还会往前滑三秒多：前面这么远、左右各偏一点都要够高
PLACE_SIGMA_M = 2.       # 落脚处和登记的传送落点差几米远，坡上高度会差这么多
STOOD_NEAR_M = 6.        # 离刚才站过的地方这么近，就还算站在那一层
SUMMON_ERROR = .15       # 召唤坐骑带上去的高度大约准到这么多倍
SUMMON_SURE_M, HOLD_ERROR = 10., .05     # 差的主要是坐骑几时出来：头十米照上面算，之后接着按的那一截只看速度准不准
FLOOR_AROUND_M = 5.      # 人不会低于身边这么大一圈里最低的地面（定位有一两米误差，崖边不能只看脚下一点）
POSITION_LAG_S = .3      # 不知道位置有多旧时，当它比人慢这么多
FIX_OLD_S = 4.           # 位置是一小会儿以前的画面认出来的，按速度往前推到现在；最多推这么久
FIX_FRESH_S = .8         # 比这还旧的位置，不拿来判断是不是顶住了
NEST_WIDE, NEST_ERROR_M = 1.6, 1.5   # 奇波蛋图标测高自报的误差偏小：放大这么多倍，最少也按这么多米算
NEST_SHARE, NEST_SIGMA_M = .2, 1.    # 两边按把握加权，它占不到这么多就不动；加完最多准到这么多
NEST_TELL_M = 5.         # 和推算差这么多，才在日志里说一声
TOUCH_GAP_M = 60.        # 两次点地至少隔这么远
TOUCH_RETRY_M = 40.      # 点地没成，飞过这么远再试
TOUCH_SIGMAS, TOUCH_MORE_M = 3., 4.   # 点地往下按的时间按「推算离地 + 3 倍误差 + 4 米」算，按完必然到地
TOUCH_TURN_S = .8        # 从平飞转成往下、从往下转成往上各要多花的时间
LOST_TOUCH_S = 14.       # 高度完全不知道时，最多往下按这么久
SLIP_FROM_S, SLIP_M = 2., 3.     # 松开前进这么久以后就该停住了；之后还横着挪了这么远，是脚挨着地、顺着坡在滑
LATE_M = 4.              # 推算比脚下所有的面都低出这么多：碰到地面以后过了一阵才认出来
VISUAL_SIGMA_M = 15.     # 只有画面测高时的误差
LIFT_MIN_S, LIFT_MAX_S = .8, 4.
LIFT_AGAIN_M = 30.       # 离上次抬升这么远，算换了一处，重新数次数
LIFTS_MAX = 8            # 一个航点总共抬升这么多次还过不去，就换地方
WALL_OVER_M = 5.         # 抬升几次后已经比身边什么都高出这么多，还是过不去：看不见的墙
NEED_AHEAD_M = 60.       # 顶住时看前面这么远里最高的，算真要升多少
CEILING_NEAR_M = 20.     # 升不动又离限高面这么近：到顶了
AHEAD_CONTACT_M = 8.     # 顶住时，身前这么远之内的最高处就是撞上的东西
AROUND_CONTACT_M = 14.   # 定位慢半拍、人又在转弯：撞上的东西在这么大一圈里
CONTACT_SIGMAS = 3.      # 推算比圈里最高的东西还高出这么多倍误差：撞上的多半不是数据里的东西，不改高度
LOOK_S = .9              # 原地按这么久，看镜头是不是朝着天
RELEVEL_TRIES = 3        # 朝着天的，最多放平这么多次
FLAT_FOR_S = 12.         # 刚看准放平、刚看见画面在动，这么久以内画面不动不算朝天：多半是站在地上、顶着头
TRACK_DEAD_DEG = 4.      # 直飞时航迹量得很准，偏这么多就修；只有箭头可看时仍用 cruise_turn 的 14 度死区
AIM_M = 14.              # 照挑好的走法飞时，朝着这么远处的那一点转
SIDE_NEAR_M = 12.        # 离航点这么近就先过点，不再绕
SIDE_TELL_M = 8.         # 偏出这么多才在日志里说一声
TALL_M = 20.             # 顶住的东西比人高出这么多：先退开从旁边绕，不原地爬
VIEW_DEAD_DEG = 5.         # 刚转过弯、照量出来的镜头方向飞：偏不到这么多不转
FACE_DEG = 8.            # 起飞时镜头和目标差这么多就先转正再走
HOLD_MAX_S = 4.          # 边飞边升降一次最多连着按这么久，之后回到主循环做别的检查
HOLD_LOST_S = 1.2        # 按着的时候定位丢了这么久就松键
ROOF_S = 3.              # 原地升被头顶的东西挡住后，先往前飞这么久再试
ROOF_BACK_S = 8.         # 刚被头顶的东西挡过、又顶住了：先后退
BACK_S = 2.
KIND_LEARN_S = 1.8       # 第一次起飞至少升这么久，好认出是哪一类坐骑
SETTLE_MORE_S = .05     # 算出来停稳了，再多等一帧多
TAKEOFF_TRIES = 3        # 一次起飞最多原地升这么多次，还不够就先往前飞，由平时的升降接着管

# ---- 定位丢了，照推算的位置接着沿线飞 ----
DEAD_FROM_M, DEAD_DEG, DEAD_PER_TURN_M = 3., 10., .04     # 推算的位置能差多少：刚丢时 3 米，每飞 1 米按航向差 10 度张开，每转 1 度再加 4 厘米
DEAD_LATE_M, DEAD_HUNG_M = 10., 3.       # 两拍之间飞了 10 米以上：隔了一秒多才拿到画面，也许是游戏卡住了，只走了 3 米（真记录里平飞每分钟两三回）
DEAD_MAX_M, DEAD_MAX_S = 20., 10.        # 张到两边各 20 米（直飞约 95 米，拐过一个直角约 75 米）、或者丢了这么多秒就停下等。丢满 12 秒任务会恢复一次游戏，
                                         # 把按键全松开；前进按满三秒的光松开不会停，会没人看着自己往前飞，所以要赶在它前面
DEAD_OLD_M = 40.         # 最后一次认准以后已经飞出这么远（定位卡住了好几秒才丢的），就不用它起头了
DEAD_JUMP_M = 6.         # 这一眼的位置和照上一眼推过来的差这么多：先不当准
DEAD_BASE_M, DEAD_LONG_M = 18., 25.      # 至少三眼、前后隔开这么远才定镜头朝哪（只隔 9 米的，刚认回来又丢时会错到二十度）；最多用到这么远以前的
DEAD_NEW_M = 12.         # 刚开始记的头这么远不算：那时人也许还带着原来的速度往别处滑
DEAD_SLOW = 3.           # 平均每秒飞不到这么多米：停过。再走时直接朝镜头那边去
DEAD_FIT_M = 2.          # 定出来以后，这几眼都要和线上差不到这么多才算数（真记录里直飞的两千八百段，九成四在两米以内）：被挡住过、线画得不对的时候对不上
DEAD_AHEAD_M, DEAD_STEP_M = 36., 2.      # 每一拍看前面这么远，好早点升够
DEAD_STOP_M = 24.        # 飞不过去的东西离得还比这远就先飞着，到这么近才停：取画面卡一两秒也来得及
DEAD_OVER_M = 2.         # 在「再低就危险」上面至少再多留这么多；高度误差大时留两倍误差
DEAD_SIGMA_M = 10.       # 高度误差再大就不飞。到六米就该找平地点一下了，这时丢的不能还照老办法滑出去：照两倍误差留着飞更稳（模拟里报 6 到 8 米的，真的最多低 10.5 米）
DEAD_RISE_M, DEAD_LIFTS = 60., 3         # 前后一共最多原地升这么多；一口气最多按这么几次，还不够就停
DEAD_MORE_M = 5.         # 原地升时多升这么多：停着松键马上刹住，比飞着松键少升两三米，按少了还得再按一次
DEAD_ROSE_M = 1.         # 按了一次，账本上没升起这么多：头顶有东西，或者按键没起作用
DEAD_ROOF_M = 30.        # 头顶这么高以内有东西就不往底下飞：多半是建筑、石拱，不能闭着眼往里推
DEAD_ABOVE_M = 12.       # 要原地升的，头顶还要比升到的地方再空出这么多：按一次最少也升十来米
DEAD_STILL_S = .6        # 按着前进、画面却停住这么久：顶住了
DEAD_FREE_M = 8.         # 认出来的位置自己也有误差：和推算差得超过「推算的误差 + 这么多」才不信
DEAD_HELD, DEAD_BEHIND_M = ("拿不到新画面", "顶住了"), 40.     # 因为这两样停下的，人可能早一点就停了：落在线上后面这么远以内也算对得上
DEAD_DOUBT_S = 3.        # 一直对不上，等定位重启过（丢了 12 秒）以后又连着说了这么久同一处，才信它


class DeadTrack:
    """人大概在哪。照我们自己让镜头转过的度数、账本里飞过的路，画得出一条线，只是不知道哪边是北；认得出位置的那几眼把它摆到
    地图上：真挪的方向和线上挪的方向一比就知道了，正拐着弯也一样。
    拐弯照游戏自己的算法（见 flight_motion）：镜头转了，人还带着原来的速度，每秒往镜头那边加 20 米/秒，再压到全速。
    不用小地图上的箭头：真记录里它一成的时候偏 15 度以上，偶尔还整个反过来。"""

    def __init__(self, far, spun, scale, t=0.):
        self.far, self.spun, self.scale, self.t = far, spun, scale, t           # 镜头一共转了多少度
        self.push = self.aim                     # 人往哪边去、有多快（全速是 1）。拐弯时落在镜头后面
        self.north = self.odd = None             # 镜头一度没转的时候朝哪；跳得太远、先放着的那一眼
        self.turned = self.slip = 0.             # 最后一次认准以后，镜头转过多少度；游戏卡住时可能没走的路：人也许落在后面这么远
        self.hung = 0.                           # 上次这样隔了很久才有画面，是飞到多远的时候
        self.line = [(0., 0j)]                   # 一路经过的地方：(那时飞了多远, 在线上哪里)，米
        self.looks = []                          # 认准的几眼：(那时飞了多远, 在线上哪里, 在地图上哪里)

    aim = property(lambda self: cmath.rect(1., math.radians(self.spun - 90.)))
    known = property(lambda self: self.north is not None and bool(self.looks))
    yaw = property(lambda self: (self.north + self.spun) % 360)
    course = property(lambda self: (self.north + math.degrees(cmath.phase(self.push)) + 90.) % 360)
    x = property(lambda self: self.spot(self.line[-1][1]).real)
    y = property(lambda self: self.spot(self.line[-1][1]).imag)

    @property
    def flown(self):
        """最后一次认准以后飞了多少米。"""
        return max(0., self.line[-1][0] - self.looks[-1][0])

    @property
    def wide(self):
        """现在的位置大概准到多少米以内。"""
        early = self.slip * math.sin(math.radians(min(90., self.turned)))       # 人还落在后面就先拐了，会偏到旁边这么远
        return DEAD_FROM_M + math.tan(math.radians(DEAD_DEG)) * self.flown + DEAD_PER_TURN_M * self.turned + early

    def spot(self, at):
        """线上的一处在地图上的哪里。"""
        _, base, there = self.looks[-1]
        return there + (at - base) * cmath.rect(1 / self.scale, math.radians(self.north))

    def to(self, far, spun, t, cap):
        """镜头一共转了 spun 度，飞到了账本里的 far，全速是每秒 cap 米。游戏卡住过的话账本会退回来一截，跟着退。"""
        self.turned += abs(spun - self.spun)
        left, took, self.far, self.spun, self.t = far - self.far, t - self.t, far, spun, t
        flown, at = self.line[-1]
        if left > DEAD_LATE_M:
            self.slip, self.hung = self.slip + left - DEAD_HUNG_M, flown + left
        flying = left >= DEAD_SLOW * took        # 不然就是松过前进：照原来的方向滑完就停
        for _ in range(steps := math.ceil(abs(left))):
            step, was = left / steps, self.push
            if flying:
                push = was + self.aim * ACCEL / cap * took / steps
                self.push = push / max(1., abs(push))
            flown, at = flown + step, at + step * (was + self.push) / 2
            self.line.append((flown, at))
        if left >= 0. and not flying:
            self.push = self.aim
        return self

    def ago(self, metres):
        """飞到现在之前 metres 米的时候：(那时飞了多远, 在线上哪里)。"""
        return next((spot for spot in reversed(self.line) if spot[0] <= self.line[-1][0] - metres), self.line[0])

    def see(self, x, y, back=0.):
        """认出了位置，那张小地图是飞到现在之前 back 米取的。"""
        look = *self.ago(back), complex(x, y)
        if look[0] < DEAD_NEW_M:
            return
        jump = self.gap(self.looks[-1], look) if self.looks else 0.
        if DEAD_JUMP_M < jump <= DEAD_JUMP_M + self.slip:
            self.looks = []                      # 卡住那一下少走的路：从这一眼重新摆，朝哪还是知道的
        elif jump > DEAD_JUMP_M:
            if self.odd is None or self.gap(self.odd, look) > DEAD_JUMP_M:
                self.odd = look                  # 没有纹理的地方，丢之前那一两眼常常认错。下一眼还这么说才算
            if look[0] - self.odd[0] < 1.:       # 同一张图又读了一遍，不算下一眼
                return
            self.looks, self.north = [self.odd], None
        self.looks = [old for old in self.looks if 1. <= look[0] - old[0] <= DEAD_LONG_M] + [look]      # 停着看多少眼都只算一眼
        self.odd, self.turned = None, 0.
        if look[0] >= self.hung:                 # 这一眼认的要是卡住以前的图，走没走那一截还是不知道
            self.slip = 0.
        self.line = [spot for spot in self.line if spot[0] >= self.looks[0][0]]
        if len(self.looks) >= 3 and look[0] - self.looks[0][0] >= DEAD_BASE_M:
            self.fit()

    def fit(self):
        """最近这几眼真挪的方向和线上画的一比，就知道镜头朝哪。"""
        drawn, real = np.array([look[1] for look in self.looks]), np.array([look[2] for look in self.looks]) * self.scale
        drawn, real = drawn - drawn.mean(), real - real.mean()
        turn = np.exp(1j * np.angle(np.vdot(drawn, real)))
        if np.abs(real - drawn * turn).max() <= DEAD_FIT_M:
            self.north = float(np.degrees(np.angle(turn)))
        elif self.north is not None and np.abs(real - drawn * cmath.rect(1., math.radians(self.north))).max() > 2 * DEAD_FIT_M:
            self.north = None                    # 原来认准的方向，和这几眼也对不上了

    def gap(self, a, b):
        """这两眼之间，真挪的和线上画的差多少米。还不知道朝哪时只比长短。"""
        real, drawn = (b[2] - a[2]) * self.scale, b[1] - a[1]
        return abs(abs(real) - abs(drawn)) if self.north is None else abs(real - drawn * cmath.rect(1., math.radians(self.north)))

    def off(self, x, y, metres):
        """这一点离最近飞过的 metres 米那条线多远。"""
        since = min(max(self.looks[-1][0], self.line[-1][0] - metres), self.line[-1][0])
        return min(abs(self.spot(at) - complex(x, y)) for flown, at in self.line if flown >= since) * self.scale

    def miss(self, x, y, back):
        """这一点和飞到现在之前 back 米时推算的位置差多少米。"""
        return abs(self.spot(self.ago(back)[1]) - complex(x, y)) * self.scale


class ExactFollow:
    exact_source = None      # 图名 → ExactGround，没有返回 None
    flight_rates = None      # FlightRates
    flight_keys = None       # flight_motion.FlightKeys：前进和升降键什么时候按着
    take_hold = None         # 取走最近一次按键的结果（flight_rates.Hold），没有返回 None
    speed_now = None         # 现在画面上的速度读数（厘米/秒）
    scene_still = None       # 画面已经停住多少秒；还在动返回 0，看不出来返回 None
    pitch_now = None         # 镜头低头多少度
    nest_height = None       # (x, y, 米每像素, 时刻, 推算高度, 推算误差) → 画面上奇波蛋的距离量出来的 (现在的高度, 误差)，没有返回 None
    fix_age = None           # 定位结果 → 它是多少秒前的画面认出来的
    exact_record = None      # 诊断记录
    exact_target = None      # 现在飞向的点（可能是绕行点）
    exact_stood = None       # 刚才站在哪 (x, y, 高度)：捡蛋时站在蛋巢旁边，蛋巢多高是准的
    summoned = None          # 取走「刚才长按空格多少秒召唤的坐骑」，没有召唤过返回 None
    exact_leave_ground = None   # 点完地问一声：能跑能飞的坐骑已经自己落下来在地上跑了，就双击起飞，返回真；还在空中返回假
    exact_rough = None       # 图名 → 手上的地形和游戏不是同一版（old、abroad），是同一版、没有是空的
    exact_raise = None       # 地形真的对不上：叫一声，这一趟再飞高一点。一趟只叫一次
    exact_holds = False      # 任务会在按着升降键时每一拍调 exact_during
    _exact_drop = None       # 高度不知道、正停着往下降时：松开前进以后在哪几个地方。别的时候是 None
    _exact_slid = False      # 上一次这样降的时候，认出来在坡上滑了
    _exact_quit = False      # 这一段飞不下去了（看不见的墙、卡住按键没反应）：主循环看到就按被困处理
    exact_level_sure = None  # 镜头是不是真的放平了：没看准过返回假
    exact_leveled = None     # 最近一次放平：(哪一次, 多少秒以前)，没放过返回 None
    exact_rates_new = None   # 这个号还没量过镜头转得多快：推几像素转几度是照设置猜的
    exact_sky_stop = None    # 镜头怎么也放不平：说清楚，停下这一趟（抛出去，不返回）
    exact_parking = False    # 任务正在落点上空一点点挪（捡蛋、打群落）：镜头可能是特意压下去的，画面动不动、碰没碰到，照落地那边的规矩认
    _exact_skyward = False   # 刚才停着升降的时候看出镜头朝着天，还没放平
    _exact_seen = None       # 看得见画面在动的是哪一次放平、什么时候看见的
    _exact_sky_ports = 0     # 镜头放不平，已经传送过几次
    _exact_sky_out = False   # 这一次按被困处理，是因为镜头放不平，不是那里过不去
    _exact_dead = None       # DeadTrack：丢了定位，从最后一次认准的位置往前推
    _exact_cruise = None     # 丢了定位、照推算的位置飞：什么时候丢的、还在不在飞、照着飞过一拍没有、一共升了多少。认出位置以后是 None

    @property
    def climb_budget(self):
        """同一处一共还能升多少（climb_budget），贴不贴着真实地形飞都用它。"""
        return self.__dict__.setdefault("_climb_budget", ClimbBudget())

    def _exact_short(self, ground, x, y):
        """前面 60 米里最高的要求，比推算的高出多少米。要在账本被改低以前问。"""
        z = self._exact_book().settled()
        if z is None:
            return 0.
        view = self._exact_view(ground, x, y, z)
        need = view.need[(view.s <= NEED_AHEAD_M) & np.isfinite(view.need)]
        return max(0., float(need.max(initial=z)) - z)

    def _exact_measured(self, x, y):
        """真量出了高度：这一处还要升多少，照它重算。撞上东西推出来的不算，那只会一回回改低。"""
        if self.climb_budget.left((x, y)) < math.inf:
            self.climb_budget.measured((x, y), self._exact_short(self._exact(), x, y))

    def _exact_ration(self, seconds, xy):
        """停下来升以前问：同一处还能升这么久吗。返回能按几秒，这一处升够了是 0。"""
        left = self.climb_budget.left(xy)
        if left == math.inf:
            return seconds
        return 0. if left < LEAST_M else min(seconds, self.flight_rates.seconds(1, left, False, rest=self._exact_slow()))

    def _exact_spent(self, x, y):
        """这一处升够了还过不去：先退开从旁边绕一次，再来就放弃这一段，传送走。"""
        budget = self.climb_budget
        self._exact_note(exact_spent=[x, y])
        if budget.rounded or not self.reverse:
            self.log(f"真实地形：在这里升了又升还是过不去（{x:.0f}, {y:.0f}），不再升，换地方")
            self._exact_quit = True
            return True
        budget.rounded = True
        self.log(f"真实地形：在这里已经升得够多了（{x:.0f}, {y:.0f}），不再升，退开从旁边绕")
        self.forward(False)
        self.reverse(BACK_S)
        self.forward(True)
        return True

    def _exact(self):
        """本段的真实地面；这一段不能按真实地形飞时返回 None。"""
        if not (getattr(self, "floor_follow", False) and getattr(self, "owner_replay", False)
                and self.exact_source and self.flight_rates is not None and self.flight_keys is not None):
            return None
        region = getattr(getattr(self, "owner_route", None), "region", None)
        cached = getattr(self, "_exact_cache", None)
        if cached is None or cached[0] != region:
            try:
                ground = self.exact_source(region)
            except Exception:
                ground = None
            self._exact_cache = cached = (region, ground)
            self.log("真实地形：按游戏地形和碰撞体贴地飞，升降按游戏的飞行算法推算" if ground is not None
                     else "真实地形：本机没有这张图的数据包，按原来的方式飞")
        return cached[1]

    def _exact_weigh(self, gap, error, x, y):
        """手上的地形是上一版的时候，量到的高度和推算差多少记一笔。"""
        region = self.owner_route.region
        if self.exact_raise is None or not (self.exact_rough and self.exact_rough(region)):
            return
        scale = self._exact().scale
        level = self.exact_level_sure is None or self.exact_level_sure()
        self.__dict__.setdefault("_ground_doubt", GroundDoubt()).feed(self.flight_keys.clock(), region, gap, error, (x * scale, y * scale), level)

    def _exact_distrust(self, ground):
        """地形真的对不上了就再飞高一点，接着贴着飞。绝不半路换回老飞法：手上是自动排好的路线，不看地形飞它正好一路顶山。"""
        doubt = self.__dict__.get("_ground_doubt")
        if doubt is None or self.exact_raise is None or not doubt.wrong(self.flight_keys.clock()):
            return ground
        higher, self.exact_raise = self.exact_raise, None
        higher()
        try:
            again = self.exact_source(self.owner_route.region)
        except Exception as error:               # 内存不够、文件正在重装：照手上这份接着飞，不能断掉这一趟
            self.log(f"真实地形：高一点的那份没读出来，照原来的高度飞：{error}")
            again = None
        ground = ground if again is None else again
        self._exact_cache = self.owner_route.region, ground
        return ground

    def _exact_take_hold(self):
        hold = self.take_hold() if self.take_hold and self._exact() is not None else None
        self._exact_hold = hold
        return hold

    def _exact_reset(self):
        """换段、重试：点地和顶住的计时重来。
        没有传送、接着在空中飞下一段时，高度接着用；传送落地后会按落地处重新定准。"""
        book = getattr(self, "owner_alt", None)
        region = getattr(getattr(self, "owner_route", None), "region", None)
        self._exact_kept = (region, book) if isinstance(book, AltitudeLedger) and book.value is not None else None
        self._exact_touch_s = -math.inf
        self._exact_trail = deque()
        self._exact_takeoffs = 0
        self._exact_way = self._exact_course = self._exact_spot = None
        self._exact_dead = self._exact_cruise = None
        self._exact_roof_t = -math.inf
        self._exact_quit, self._exact_idle, self._exact_lift_at = False, 0, None
        self._exact_sky_out = False

    def _exact_book(self):
        if not isinstance(getattr(self, "owner_alt", None), AltitudeLedger):
            kept, self._exact_kept = getattr(self, "_exact_kept", None), None
            same = (kept is not None and kept[0] == self.owner_route.region
                    and kept[1].rates is self.flight_rates and kept[1].keys is self.flight_keys)
            self.owner_alt = kept[1] if same else AltitudeLedger(self.flight_rates, self.flight_keys)
        return self.owner_alt

    def _exact_note(self, **fields):
        if self.exact_record:
            self.exact_record(**fields)

    # ---- 定高度 ----

    def exact_begin(self, route, x, y):
        """不走主循环、自己一步一步飞的（cave_hands）：人刚从地上骑起来，高度从脚下定准。这张图没有真实地面返回假。"""
        self.owner_route, self.owner_replay, self.last_route_position = route, True, (route.region, x, y)
        self._exact_reset()
        self.owner_alt = self._exact_kept = None
        self._owner_landed = self.takeoff_pending = False
        if self.flight:
            self.flight.teleport_pending = self.flight.retry_transfer = False
        ground = self._exact()
        if ground is None:
            return False
        self._exact_anchor(ground, x, y)
        return self._exact_book().value is not None

    def _exact_anchor(self, ground, x, y, landed=None):
        """站在地上（传送落地、重新骑乘）：用脚下的地面；传送点附近有自带的落地高度，用它认准是哪一层。
        2026-12-22 核对 105 次传送：人站在登记落点 3–7 米外，脚下地面和登记高度大多只差 0.3 米。
        附近没有传送点时按脚下能走的地面认，不能认成头顶的屋檐、浮空岛（审查：沿路线有一成多的地方会认高 5 米以上）。
        landed：刚点完地就飞起来的，落地时认出来的 (高度, 误差)：不再按位置认一遍，丢了定位也不怕。"""
        self._exact_kept = None
        book = self._exact_book()
        place, stood = ground.place(x, y), self.exact_stood
        if stood is not None and math.dist((x, y), stood[:2]) * ground.scale <= STOOD_NEAR_M:
            place = stood[2]
        near = place if place is not None else ground.surface(x, y)
        found = landed or (ground.footing(x, y) if near is None else ground.footing(x, y, near=near, sigma=PLACE_SIGMA_M))
        if found is None:
            book.lose()
            self.log("真实地形：这里没有地面数据，起飞后找平地再定高度")
            return
        height, spread = found
        self.flight_rates.fresh_start()          # 坐骑又从最低一档速度起步，之前的读数不算
        held = self.summoned() if self.summoned else None
        lifted = (lambda: summon_rise(self.flight_rates.model, held)) if held else None
        rise = lifted() if lifted else 0.
        book.anchor(height, sigma=max(ANCHOR_SIGMA_M, min(spread, 6.), SUMMON_ERROR * min(rise, SUMMON_SURE_M) + HOLD_ERROR * max(0., rise - SUMMON_SURE_M)), rest=True, lifted=lifted)
        self._exact_measured(x, y)               # 被甩下来掉回崖脚的，还要升的又多了
        self.log(f"真实地形：从{'脚下地面' if place is None or stood is not None and place == stood[2] else '传送点'} {height:.0f} 米开始"
                 + (f"，召唤坐骑带上去 {rise:.0f} 米" if rise else ""))

    def _exact_visual(self, ground, x, y):
        """高度不知道时，拿两次一致的画面测高先顶上，误差按 15 米算，会很快触发点地。"""
        samples = tuple(getattr(getattr(self, "flight", None), "replay_samples", ()) or ())[-2:]
        base = ground.surface(x, y)
        if (base is None or len(samples) < 2 or not all(math.isfinite(v) for _, v in samples)
                or samples[1][0] - samples[0][0] > 8 or abs(samples[1][1] - samples[0][1]) > 15
                or not 0 <= self.clock() - samples[1][0] <= 3
                or samples[0][0] < getattr(self, "_owner_moved_t", -math.inf)):
            return False
        reading = (samples[0][1] + samples[1][1]) / 2
        self._exact_book().anchor(base + max(0., reading), sigma=VISUAL_SIGMA_M)
        self.log(f"真实地形：高度未知，先按画面测高离地约 {reading:.0f} 米算")
        return True

    # ---- 每一拍 ----

    def _exact_step(self, x, y, scale, ground):
        """回放每一拍的升降。返回是否按了键。"""
        here = self._owner_track(x, y)
        self._owner_xy = (x, y)
        actions = self.owner_actions or ()
        while self.owner_index < len(actions) and actions[self.owner_index]["_s"] <= here:
            self.owner_index += 1            # 录制的升降不用，但要跟着往前走，别的判断会看它
        if getattr(self, "owner_deferred_down", None):
            self.owner_deferred_down.clear()
        now, rates, book = self.clock(), self.flight_rates, self._exact_book()
        if (flat := self._exact_clear_sky()) is not None:
            if flat:
                self.forward(True)
                self._exact_flew_t = self.clock()
            return True
        seen, (x, y) = (x, y), self._exact_now(x, y, scale)
        pitch = self.pitch_now() if self.pitch_now else None
        if type(pitch) in (int, float) and math.isfinite(pitch):
            rates.pitch = float(pitch)
        self._exact_learn_speed(now)
        if self._exact_stalled(now, *seen, scale):
            return self._exact_lift(*seen, scale, ground)
        if book.value is None and not self._exact_visual(ground, x, y):
            return self._exact_touch(ground, x, y, scale, unknown=True)
        self._exact_nest(*seen, scale)
        ground = self._exact_distrust(ground)
        low = self._exact_floor(ground, x, y)
        if low is not None:
            book.at_least(low)
        self._exact_lid(ground, x, y)
        if self.flight:
            base = ground.surface(x, y)
            if base is not None:
                self.flight.height = max(0., book.value - base)   # 状态栏和旧判断用的离地高度跟着走
        if can_touch(ground, *self._exact_glide(x, y, scale), book.value, book.sigma) and self._exact_touch(ground, x, y, scale):
            return True
        end = book.settled()                     # 刚松过升降键的话，人还会接着升降一段
        move = plan(self._exact_view(ground, x, y, end), cautious(end, book.sigma), rates, limit_y=ground.data.limit_y,
                    still=self._exact_unsure())
        if move is None or move.hover and now - getattr(self, "_exact_roof_t", -math.inf) < ROOF_S:
            return False
        if move.hover and move.direction > 0:
            seconds = self._exact_ration(move.seconds, seen)
            if not seconds:
                return self._exact_spent(*seen)
            move = replace(move, seconds=seconds)
        self.log(f"真实地形：{move.why}" + (f" {move.seconds:.1f} 秒" if move.hover else ""))
        self._exact_press(move.direction, move.seconds, move.hover, watch=ground)
        hold = getattr(self, "_exact_hold", None)
        if hold is not None and hold.blocked:
            self._exact_blocked(ground, x, y, move)
        return True

    def _exact_nest(self, x, y, scale):
        """附近奇波蛋的图标下面写着直线距离，蛋点的坐标是准的：不用停下就能量出现在多高（docs/spec/nest-gauge.md）。
        量到的和账本推的都不全准，按各自的误差加权。x、y 要定位给的原样。"""
        book = self._exact_book()
        if self.nest_height is None or book.value is None:
            return
        height, sigma = book.value, book.sigma
        got = self.nest_height(x, y, scale, self.flight_keys.clock(), height, sigma)
        if not got:
            return
        gap, error = got[0] - height, max(NEST_ERROR_M, NEST_WIDE * got[1])
        share = sigma ** 2 / (sigma ** 2 + error ** 2)
        if share < NEST_SHARE:
            return
        self._exact_weigh(gap, math.hypot(sigma, max(NEST_ERROR_M, got[1])), x, y)
        book.anchor(height + share * gap, sigma=max(NEST_SIGMA_M, math.sqrt(share) * error))
        self._exact_note(exact_nest=round(got[0], 1), exact_nest_error=round(got[1], 1), exact_nest_gap=round(gap, 1), exact_nest_sigma=round(sigma, 1))
        self._exact_measured(x, y)
        if abs(gap) >= NEST_TELL_M:
            self.log(f"真实地形：旁边奇波蛋的距离量出现在高 {got[0]:.0f} 米，推算差 {gap:+.1f} 米，改了 {share * gap:+.1f} 米")

    def _exact_now(self, x, y, scale):
        """看到的位置平时就是半秒前的（人已经往前五米），主循环卡一下就是两三秒前的：按飞行速度和航向推到现在。
        多旧要到用的时候才量，取位置以后还要截图、记账。模拟里两张图 133 公里：不推撞 37 次，推了撞 22 次。
        边飞边升降时实际慢一两成，照样按全速推：看得远一点，撞得更少。"""
        far, course = self._exact_late(), getattr(self, "_exact_course", None)
        if not far or course is None or not scale:
            return x, y
        far, a = far / scale, math.radians(course)
        return x + far * math.sin(a), y - far * math.cos(a)

    def _exact_late(self, fix=None):
        """这一拍认出来的位置，是飞到现在之前多少米取的图。"""
        fix = fix or getattr(self, "_exact_fix", None)
        age = self.fix_age(fix) if self.fix_age and fix is not None else None
        if not age or self.forward_held and not self.forward_held():
            return 0.
        return min(age, FIX_OLD_S) * self.flight_rates.cap

    def _exact_learn_speed(self, now):
        """平飞一会儿以后的读数就是现在的飞行速度。"""
        held = self.forward_held() if self.forward_held else True
        if (held and self.speed_now
                and now - max(getattr(self, "last_climb_end", -math.inf), getattr(self, "_owner_moved_t", -math.inf)) >= LEVEL_WAIT_S):
            self.flight_rates.learn_level(self.speed_now())

    def _exact_lid(self, ground, x, y):
        """头顶有东西：高度推不过它的底面，也推不过飞行限高。原来账本照着按键一直往上加，偏高几十米，之后按错的高度往山里降。"""
        book = self._exact_book()
        z, spots = book.value, [(x, y)]
        if z is None:
            return
        course = getattr(self, "_exact_course", None)
        if course is not None and (self.forward_held is None or self.forward_held()):
            a = math.radians(course)
            spots.append((x + LID_LOOK_M * math.sin(a) / ground.scale, y - LID_LOOK_M * math.cos(a) / ground.scale))
        low = book.lowest(LID_PAST_S)
        lids = [next((lo - TALL_BODY_M for lo, _ in ground.overhead(*p)
                      if low <= lo - TALL_BODY_M and z <= lo - TALL_BODY_M + LID_SLACK_M), None) for p in spots]
        if ground.data.limit_y is not None:
            lids.append(ground.data.limit_y - 1.)
        book.lid(min((v for v in lids if v is not None), default=None))

    def exact_roof_near(self):
        """原地升之前任务问一次：再往上，数据里有没有东西挡着（包括限高）。位置、高度说不准时当有。"""
        ground, xy, book = self._exact(), getattr(self, "_owner_xy", None), self._exact_book()
        if ground is None or xy is None or book.value is None:
            return True
        limit, z = ground.data.limit_y, book.value
        return (limit is not None and z >= limit - CEILING_NEAR_M
                or any(lo - TALL_BODY_M >= z - max(ROOF_FIT_M, book.sigma) for lo, _ in ground.overhead(*xy)))

    # ---- 镜头朝哪 ----

    def _exact_unsure(self):
        """镜头放没放平没看准，或者还没量过镜头转得多快。"""
        return bool(self.exact_level_sure and not self.exact_level_sure() or self.exact_rates_new and self.exact_rates_new())

    def _exact_level_id(self):
        return got[0] if (got := self.exact_leveled and self.exact_leveled()) else None

    def _exact_sky(self, hold, direction):
        """这一按看出镜头朝着天。不会放平的（模拟、老接法）不看；往上升、头顶有东西的也说不准：顶着了，画面也不动。"""
        if hold.sky is not True or not getattr(self, "relevel", None) or direction > 0 and self.exact_roof_near():
            return False
        if self._exact_seen and self._exact_seen[0] == self._exact_level_id() and self.flight_keys.clock() - self._exact_seen[1] < FLAT_FOR_S:
            return False
        flat = self.exact_leveled() if self.exact_leveled else None
        return self._exact_unsure() or flat is None or flat[1] >= FLAT_FOR_S

    def _exact_look(self):
        """原地升或降一下（两样换着来），看镜头是不是朝着天。朝天返回真，看得见画面在动返回假，说不准返回 None。"""
        self._exact_look_up, self._exact_hold = not getattr(self, "_exact_look_up", False), None
        self.forward(False)
        if self.flight_rates.pauses and not self._exact_rested():
            self.sleep(REST_GAP_S)
        if self._exact_look_up:
            self._climb(LOOK_S, hover=True)
        else:
            self._descend(LOOK_S)
        sky = getattr(self._exact_hold, "sky", None)
        return self._exact_skyward or None if sky else sky

    def _exact_clear_sky(self):
        """往前飞以前叫。镜头没看准的先原地看一眼，朝着天的先放平：吊挂的坐骑仰过 30 度，按前进就照镜头方向往上升，软件却按平飞算
        （游戏代码是这样写的，没有实机试过）。返回 None：没事；真：看过了、放平了，可以往前飞；假：放不平，不许往前飞，这一段放弃。"""
        if self._exact_sky_out:
            self._exact_quit = True              # 已经说好要传送走，还没走成：丢着定位的时候发现的，认回来以后也不许往前飞
            return False
        if not getattr(self, "relevel", None) or self._exact() is None:
            return None
        sky = self._exact_skyward
        if not sky:
            if not self._exact_unsure() or self._exact_seen and self._exact_seen[0] == self._exact_level_id():
                return None
            sky = self._exact_look()
            if sky is None:
                sky = self._exact_look()         # 没看清，反过来再按一次
        for _ in range(RELEVEL_TRIES if sky else 0):
            self.log("真实地形：停着升降画面一点不动，镜头朝着天，先放平再往前飞")
            self._exact_note(exact_sky=True)
            self.forward(False)
            self.relevel()
            sky = self._exact_unsure() and self._exact_look()
            if not sky:
                break
        self._exact_skyward, at = False, self._exact_level_id()
        if self._exact_seen is None or self._exact_seen[0] != at:
            self._exact_seen = at, -math.inf
        if not sky:
            self._exact_sky_ports = 0
            return True
        self.forward(False)
        if self._exact_sky_ports and self.exact_sky_stop:
            self.exact_sky_stop()
        self.log("真实地形：镜头放了几次还是朝着天，传送一次，让游戏重新摆镜头")
        self._exact_sky_ports, self._exact_sky_out, self._exact_quit = self._exact_sky_ports + 1, True, True
        return False

    def _exact_after_hold(self, hold, direction):
        """升降键刚松开：没起作用的不记账；停下来升时顶到了东西，高度按碰到那一刻算（画面停稳要大半秒，那一段不算升）。"""
        if self._exact() is None:
            return
        book, name = self._exact_book(), "up" if direction > 0 else "down"
        if hold.sky is False:
            self._exact_seen, self._exact_sky_ports = (self._exact_level_id(), self.flight_keys.clock()), 0
        # 镜头没看准、朝着天的，画面不动不说明碰到了东西：不拿来定高度，账本只照真按了多久算。点地自己会一降一升再认，落地自己会看字、再按一次，不归这里管
        if not (hold.forward or self.exact_parking or getattr(self, "_exact_touching", False)) and (self._exact_unsure() or self._exact_sky(hold, direction)):
            self._exact_skyward, self._exact_look_up = self._exact_sky(hold, direction), direction > 0       # 要再看一眼的话，换个方向
            self._exact_hold = hold = replace(hold, blocked=False, went=None)
        self._exact_idle = getattr(self, "_exact_idle", 0) + 1 if hold.idle else 0
        if direction > 0 or hold.blocked or not getattr(self, "_exact_touching", False):       # 点地没看出是什么时候到的，往下那一段不算
            self.climb_budget.add(hold)
        if hold.idle:
            since = self.flight_keys.pressed(name)
            if since is not None:
                book.undo(since)
            self.log("真实地形：按了升降键人没动，这一按不算高度")
            if self._exact_idle >= IDLE_TRIES:
                self.log("真实地形：连着按键都没反应，人卡住了，换地方")
                self._exact_quit = True
            return
        # 点地时一降一升画面都没动，交给 _exact_saw_nothing，不能先把回升记成撞顶。
        if direction > 0 and getattr(self, "_exact_blank_drop", False) and hold.moved is False:
            return
        released = self.flight_keys.let_go(name)
        if not hold.blocked or hold.forward or direction < 0 or book.value is None or released is None:
            return
        height = min(book.value, book.at(released - hold.still_s - SETTLE_S))
        ground, xy = self._exact(), getattr(self, "_owner_xy", None)
        under = [lo - TALL_BODY_M for lo, _ in (ground.overhead(*xy) if xy else ())]
        near = min(under, key=lambda v: abs(v - height), default=math.inf)
        if abs(near - height) <= max(ROOF_FIT_M, book.sigma):
            book.bump(near, ROOF_SIGMA_M)
        else:
            book.bump(height, max(ROOF_SIGMA_M, book.sigma))
        self._exact_roof_t = self.clock()

    def _exact_blind(self, mounted=True):
        """定位刚丢：接下来三秒多凭惯性往前滑，照现在的方向滑过去要是不够高，先停下原地升够。
        这一处已经升得够多了的返回假：不升，也不能往前滑。mounted：人现在骑着。"""
        ground, xy, course = self._exact(), getattr(self, "_owner_xy", None), getattr(self, "_exact_course", None)
        book = self._exact_book() if ground is not None else None
        if xy is None or course is None or book is None or book.value is None:
            return not self._exact_sky_out       # 这一段还没认出过人在哪：不原地看镜头，升降要记在哪都说不出
        if mounted and self.last_route_position is not None and self._exact_clear_sky() is False:      # 刚放过平、没看准，就丢了定位：先看一眼再往前滑
            return False
        tops = [ground.straight(*xy, course + side, BLIND_M).highest() for side in (-BLIND_SIDE_DEG, 0., BLIND_SIDE_DEG)]
        need = max((v for v in tops if v is not None), default=-math.inf) + BLIND_OVER_M
        if ground.data.limit_y is not None:
            need = min(need, ground.data.limit_y - 2.)
        short = need - cautious(book.settled(), book.sigma)
        if short > 0:
            held = self.flight_rates.seconds(1, short, False, rest=self._exact_slow())
            self.climb_budget.begin(xy, ground.scale, short)
            seconds = self._exact_ration(min(LIFT_MAX_S, max(LIFT_MIN_S, held)), xy)
            if not seconds:
                self.log("真实地形：定位丢了，前面的地不够高，可在这里已经升得够多了，停下等")
                return False
            self.log(f"真实地形：定位丢了，前面的地还差 {short:.0f} 米才够高，先原地升 {seconds:.1f} 秒")
            self._exact_press(1, seconds, True)
        return not self._exact_sky_out

    # ---- 定位丢了，照推算的位置接着沿线飞 ----

    def _exact_mark(self, x, y, scale):
        """认得出位置时每一拍记下。"""
        if self._exact() is None or not scale:
            self._exact_dead = None
            return
        if self._exact_dead is None:
            self._exact_dead = DeadTrack(self._exact_book().far, self.direction.spun, scale, self.clock())
        self._exact_ahead().see(x, y, self._exact_late())

    def _exact_ahead(self):
        """照镜头一共转了多少度、账本里一共飞了多远，推到现在。每一拍都要叫一次：隔久了会当成游戏卡住过。"""
        return self._exact_dead.to(self._exact_book().far, self.direction.spun, self.clock(), self.flight_rates.cap)

    def _exact_cruise_from(self, now, state, able):
        """刚丢了定位（或者刚过了一个航点，还没认出来）：能不能照推算的位置接着飞。
        able：主循环那边许不许往前（拿不到画面、正在绕行时不许）。"""
        cruise, dead = self._exact_cruise, self._exact_dead
        if cruise is not None:
            if cruise["on"] and not able:
                cruise.update(on=False, held=True)        # 刚过航点就拿不到画面了：人已经停下，不能再当还在飞
            return cruise["on"]
        if (not able or self._exact() is None or dead is None or not dead.known or state.mounted is not True or self.takeoff_pending
                or self.denied is not None or self.flight and self.flight.awaiting_takeoff
                or self._exact_ahead().flown > DEAD_OLD_M):
            return False
        self._exact_cruise = dict(since=now, on=True, held=False, flew=False, rise=0.)
        return True

    def _exact_cruise_on(self, now, state, point, following, frozen):
        """照推算的位置接着沿线飞一拍。返回 "飞"；"过点"：推算已经过了眼前这个航点；"停"：不能再飞了，前进已经松开；
        "照旧"：一开始就说不准人在哪、多高，照原来的办法处理。"""
        from src.kibo.route import angle_diff, bearing, owner_passed
        cruise, book, spot = self._exact_cruise, self._exact_book(), None
        dead = self._exact_ahead()
        why = self._exact_cruise_stop(now, state, frozen, dead, book)
        old = why is not None and not cruise["flew"]
        if why is None and owner_passed(dead.x, dead.y, point, following, dead.scale):
            if following is not None:
                return "过点"
            why = "到最后一个点了"
        if why is None:
            why, spot = self._exact_cruise_way(self._exact(), book, dead, point)
        if why is not None:
            self._exact_note(exact_dead_m=round(dead.flown, 1), exact_dead_s=round(now - cruise["since"], 1), exact_dead_stop=why)
            if old:
                self._exact_cruise = None
                self.log(f"真实地形：定位丢了，不照推算的位置飞（{why}）")
                return "照旧"
            cruise.update(on=False, held=why in DEAD_HELD)
            self.forward(False)
            self.log(f"真实地形：照推算飞了 {dead.flown:.0f} 米还没认出位置，停下等（{why}）")
            return "停"
        turn = angle_diff(bearing(dead.x, dead.y, *spot), dead.yaw)
        if abs(turn) > TRACK_DEAD_DEG:
            self._turn(max(-45., min(45., turn)))
        if not cruise["flew"]:
            cruise["flew"] = True
            self.log("真实地形：定位丢了，照推算的位置接着沿线飞")
        self.forward(True)
        self._exact_flew_t = self.clock()
        return "飞"

    def _exact_cruise_stop(self, now, state, frozen, dead, book):
        """不用看地形就知道不能再照推算飞了：返回为什么，能飞返回 None。"""
        if frozen or self.was_blind and self.was_blind():
            return DEAD_HELD[0]
        if state.mounted is not True:
            return "不在坐骑上"
        if self._exact_unsure():
            return "镜头没放平"
        if book.value is None or book.sigma > DEAD_SIGMA_M:
            return "高度没把握"
        if self._exact_cruise.get("odd"):
            return "认出来的位置和推算对不上"
        if dead.wide > DEAD_MAX_M or now - self._exact_cruise["since"] > DEAD_MAX_S:
            return "再飞就说不准在哪了"
        started = self.flight_keys.since("forward")
        still = self.scene_still() if self.scene_still else None
        if started is not None and self.flight_keys.clock() - started > 1. + DEAD_STILL_S and still is not None and still >= DEAD_STILL_S:
            return DEAD_HELD[1]
        return None

    def _exact_cruise_way(self, ground, book, dead, point):
        """往哪边飞。平时那样挑的低处走法、直奔航点，哪样要升得少走哪样；不够高先原地升够。
        返回 (None, 朝哪一点飞)，都不行返回 (为什么, 随便)。"""
        self.exact_target = point.x, point.y
        self.exact_aim(dead.x, dead.y)
        ways = [list(self._exact_points(dead.x, dead.y))] + ([list(self._exact_way[1:])] if self._exact_way else [])
        cruise, stuck = self._exact_cruise, False
        for left in reversed(range(DEAD_LIFTS + 1)):
            short, why, way = min(((*self._exact_cruise_need(ground, book, dead, way), way) for way in ways), key=lambda row: row[0])
            if short and why is None and (not left or stuck):
                why = "升不上去"
            if not short or why is not None:
                break
            was, here = book.settled(), (dead.x, dead.y)
            self.climb_budget.begin(here, dead.scale, short)
            seconds = self.flight_rates.seconds(1, short + DEAD_MORE_M, False, rest=self._exact_slow())
            seconds = self._exact_ration(min(LIFT_MAX_S, max(LIFT_MIN_S, seconds)), here)
            if not seconds:
                why = "升不上去"
                break
            self.log(f"真实地形：定位丢了，前面的地还差 {short:.0f} 米才够高，先原地升")
            self._owner_xy, self._exact_course = here, dead.course     # 头顶有没有东西照推算到的地方看，不是照丢的那一点
            self._exact_lid(ground, dead.x, dead.y)
            self._exact_press(1, seconds, True, resume=False)
            if self._exact_sky_out:
                why = "镜头没放平"
                break
            self._exact_ahead()
            why = "高度没把握" if book.value is None else "再飞就说不准在哪了" if self.clock() - cruise["since"] > DEAD_MAX_S else None
            if why is not None:
                break
            rose, hold = book.settled() - was, getattr(self, "_exact_hold", None)
            stuck = rose < DEAD_ROSE_M or hold is not None and (hold.blocked or hold.idle)
            cruise["rise"] += max(0., rose)
        far = AIM_M / dead.scale
        return why, next((spot for spot in way if math.dist(spot, (dead.x, dead.y)) >= far), way[-1])

    def _exact_cruise_need(self, ground, book, dead, points):
        """照这条线飞，前面这一片（按推算的误差张开）还差多少米才够高：(米, None)；眼前就飞不过去是 (无穷大, 为什么)。"""
        rows = self._exact_fan(dead, points)
        allowed, here = getattr(self, "exact_allowed", None), (dead.x, dead.y)
        edge = [spots for far, spots in rows if 0. < far <= DEAD_STOP_M]
        if allowed and not all(allowed(here, spot) for spots in (edge[len(edge) // 2], edge[-1]) for spot in (spots[0], spots[len(spots) // 2], spots[-1])):
            return math.inf, "前面不让飞"
        world = np.array([ground.data.world(*spot) for _, spots in rows for spot in spots])
        far = np.array([far for far, spots in rows for _ in spots])
        near, low = far <= DEAD_STOP_M, ground._read(ground._low, world[:, 0], world[:, 1])
        if np.isnan(low[near]).any():
            return math.inf, "前面没有地形数据"
        z, room, over = book.settled(), DEAD_RISE_M - self._exact_cruise["rise"], max(DEAD_OVER_M, 2 * book.sigma - DEAD_OVER_M)
        if ground.data.limit_y is not None:
            room = min(room, ground.data.limit_y - 2. - z)
        who, lo, hi = self._exact_solids(ground, world, z - LOW_M - over)
        need, tops, rise, was = low + over, hi + LOW_M + over, 0., None
        while rise != was:                       # 升上去以后，原来在头顶的可能又碍事了：接着往上数
            was, hit = rise, (lo < z + rise + TALL_BODY_M + over) & (tops > z + rise)
            np.maximum.at(need, who[hit], tops[hit])
            high = need - z > max(0., room)
            if (high & near).any():
                return math.inf, "前面太高"
            rise = max(rise, float(np.nanmax(need[~high], initial=z)) - z)          # 太高的还远：先飞着，到跟前再停
        above = lo - z
        if ((above >= rise) & (above < rise + DEAD_ROOF_M) & near[who]).any() or rise and (
                (above >= 0.) & (above < rise + DEAD_ABOVE_M + over) & (far[who] <= dead.wide)).any():
            return math.inf, "头顶有东西"
        return rise, None

    @staticmethod
    def _exact_solids(ground, world, floor):
        """每一处（连身边一格）顶比 floor 高的碰撞体：(第几处, 底, 顶) 三个数组。"""
        table, out = ground.data.solids, [np.empty((3, 0))]
        i, j = (np.floor((world[:, n] - start) / table.cell).astype(int) for n, start in enumerate((table.x0, table.z0)))
        for a, b in ((i + di, j + dj) for di in (-1, 0, 1) for dj in (-1, 0, 1)):
            at = np.nonzero((a >= 0) & (b >= 0) & (a < table.nx) & (b < table.nz))[0]
            k = a[at] * table.nz + b[at]
            here, end = table.starts[k].astype(int), table.starts[k + 1]
            while len(at := at[more := here < end]):                 # 一格里从低到高排着，一层一层往上看
                here, end = here[more], end[more]
                out.append(np.stack([at, table.lo[here], table.hi[here]])[:, table.hi[here] > floor])
                here = here + 1
        who, lo, hi = np.concatenate(out, 1)
        return who.astype(int), lo, hi

    def _exact_fan(self, dead, points):
        """照推算往前飞会经过的一片：每 2 米一站，(离现在多远, 从左到右一排点（底图像素）)，宽窄按到那里时位置能差多少。
        points：接下来要过的点。人可能比推算的少飞了一截，所以从身后看起。"""
        from src.kibo.route import OWNER_PASS_M, angle_diff, bearing
        ahead, points = copy.copy(dead), list(points)
        ahead.line = dead.line[-1:]
        a, step, cap = math.radians(dead.course), DEAD_STEP_M / dead.scale, self.flight_rates.cap
        rows = [(-k * DEAD_STEP_M, dead.x - k * step * math.sin(a), dead.y + k * step * math.cos(a), dead.course, dead.wide)
                for k in range(math.ceil((dead.wide + dead.slip) / DEAD_STEP_M), -1, -1)]
        for k in range(round((DEAD_AHEAD_M + dead.wide) / DEAD_STEP_M)):
            while len(points) > 1 and math.dist((ahead.x, ahead.y), points[0]) * dead.scale <= OWNER_PASS_M:
                points.pop(0)
            aim = bearing(ahead.x, ahead.y, *points[0]) if math.dist((ahead.x, ahead.y), points[0]) * dead.scale > OWNER_PASS_M else ahead.yaw
            turn = angle_diff(aim, ahead.yaw)
            ahead.to(ahead.far + DEAD_STEP_M, ahead.spun + (turn if abs(turn) > TRACK_DEAD_DEG else 0.), ahead.t + DEAD_STEP_M / cap, cap)
            rows.append(((k + 1) * DEAD_STEP_M, ahead.x, ahead.y, ahead.course, ahead.wide))
        out = []
        for far, x, y, course, wide in rows:
            a, half = math.radians(course), math.ceil(wide / DEAD_STEP_M)
            out.append((far, [(x + k * step * math.cos(a), y + k * step * math.sin(a)) for k in range(-half, half + 1)]))
        return out

    def _exact_believe(self, state):
        """照推算飞过一段以后认出来的位置，要和推算对得上才收：没有纹理的地方会认到别处去，也常常错接回丢的那一点附近
        （重认就是围着那里找的），信了就会照错的地形飞。推算差得离谱的很少，真是那样也只是多等几秒。"""
        from src.kibo.route import OWNER_LOST_RESTART_S
        cruise, dead = self._exact_cruise, self._exact_dead and self._exact_ahead()
        if cruise is None or dead is None or not state.located or not state.m_per_px or state.region != self.owner_route.region:
            return state
        now, back = self.clock(), self._exact_late(state)
        miss = dead.miss(state.x, state.y, back)
        off = min(miss, dead.off(state.x, state.y, DEAD_BEHIND_M if cruise["held"] else dead.slip))
        if off > dead.wide + DEAD_FREE_M:
            look, shot = (*dead.ago(back), complex(state.x, state.y)), now - ((self.fix_age(state) if self.fix_age else None) or 0.)
            last, since, taken = cruise.get("doubt") or (None, now, None)
            if last is None:
                self.log(f"真实地形：认出来的位置和推算差 {off:.0f} 米，先不信")
            elif dead.gap(last, look) > DEAD_JUMP_M:
                since = now                      # 又说在别处了：从头数
            elif shot - taken > .1:
                cruise["odd"] = True             # 另一张图也这么说，挪的和我们飞的也一样：不知道谁对，先停下
            cruise["doubt"] = look, since, shot
            if cruise["on"] or now - max(since, cruise["since"] + OWNER_LOST_RESTART_S) < DEAD_DOUBT_S:
                return replace(state, fix=False, x=None, y=None, heading=None, score=None)
        self.log(f"真实地形：认出位置了，照推算飞了 {dead.flown:.0f} 米，和推算差 {miss:.0f} 米")
        self._exact_note(exact_dead_m=round(dead.flown, 1), exact_dead_s=round(now - cruise["since"], 1), exact_dead_gap=round(miss, 1))
        self._exact_cruise = None
        dead.looks = []                          # 从这一眼重新推：马上又丢的话，不能还从丢之前那一点算
        dead.see(state.x, state.y, back)
        return state

    def exact_gave_up(self):
        """这一段飞不下去了没有。看过一次就清掉。"""
        gave_up, self._exact_quit = self._exact_quit, False
        return gave_up

    def _exact_floor(self, ground, x, y):
        """人现在不可能低于这个高度：身边一小圈里最低的地面。"""
        r = FLOOR_AROUND_M / ground.scale
        around = [ground.surface(x + r * dx, y + r * dy) for dx, dy in
                  ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1), (.7, .7), (.7, -.7), (-.7, .7), (-.7, -.7))]
        return None if None in around else min(around)

    def _exact_glide(self, x, y, scale):
        """现在松开前进、改按升降，会滑到哪里停下：速度方向要转过去，大约滑 8 米。位置没有往前推过的话，再加上慢的那 3 米。
        2026-12-22 实飞：少算那 3 米，落点到了崖边，说不清落在崖上还是崖下。"""
        target = self.exact_target or (x, y)
        gap = math.dist((x, y), target)
        if gap <= 1e-6 or not scale:
            return x, y
        cap = self.flight_rates.cap
        far = min(gap, (cap ** 2 / ACCEL * math.pi / 2 + (0. if self.fix_age else cap * POSITION_LAG_S)) / scale)
        return x + (target[0] - x) / gap * far, y + (target[1] - y) / gap * far

    def _exact_points(self, x, y):
        """接下来要过的点。离眼前这个航点很近时直接看下一个，不然绕行会在每个航点前断掉。"""
        rest = [(w.x, w.y) for w in self.owner_route.waypoints[(self.remaining_index or 0) + 1:][:6]]
        target = self.exact_target
        if target is None or rest and math.dist((x, y), target) * self._exact().scale <= SIDE_NEAR_M:
            return rest
        return [target, *rest]

    def _exact_path(self, x, y):
        """接下来要飞的折线：挑好的走法，没有就是直奔接下来的航点。"""
        way = getattr(self, "_exact_way", None)
        return [(x, y), *(way[1:] if way else self._exact_points(x, y))]

    def exact_aim(self, x, y):
        """现在该朝哪里飞。能从低处穿过去时照挑好的走法转，否则就是航点。"""
        self._exact_spot = spot = self._exact_pick(x, y)
        return spot

    def _exact_pick(self, x, y):
        ground, target = self._exact(), self.exact_target
        book = getattr(self, "owner_alt", None)
        z = book.settled() if isinstance(book, AltitudeLedger) else None
        points = [] if ground is None or target is None or z is None else self._exact_points(x, y)
        before, self._exact_way = getattr(self, "_exact_way", None), None
        if not points or points[0] == target and math.dist((x, y), target) * ground.scale <= SIDE_NEAR_M:
            return target
        rates, line = self.flight_rates, [(x, y), *points]
        way = weave(ground, line, cautious(z, book.sigma), UP_MARGIN * rates.slope(1), rates.cap * REACT_S,
                    last=before, allowed=getattr(self, "exact_allowed", None))
        if way is None:
            self._exact_told = 0
            return points[0]
        self._exact_way = way
        self._exact_tell(ground, line, way)
        left = AIM_M / ground.scale
        for a, b in zip(way, way[1:]):
            gap = math.dist(a, b)
            if gap >= left:
                return a[0] + (b[0] - a[0]) * left / gap, a[1] + (b[1] - a[1]) * left / gap
            left -= gap
        return way[-1]

    def _exact_tell(self, ground, line, way):
        """日志里说一声往哪边绕、绕多远；同一边只说一次。"""
        (ax, ay), (bx, by) = line[0], line[1]
        size = max(1e-9, math.dist(line[0], line[1]))
        reach = [p for p in way if math.dist(p, line[0]) <= size]
        far = max((((bx - ax) * (py - ay) - (by - ay) * (px - ax)) / size * ground.scale for px, py in reach), key=abs, default=0.)
        side = 0 if abs(far) < SIDE_TELL_M else 1 if far > 0 else -1
        if side and side != getattr(self, "_exact_told", 0):
            self.log(f"真实地形：走{'右' if side > 0 else '左'}边低处绕过去，最多偏 {abs(far):.0f} 米")
        self._exact_told = side

    def _exact_press(self, direction, seconds, hover, resume=True, watch=None):
        """按一次升降键。hover：先松开前进。resume=False：按完也不往前走（刚碰到地面，马上要升）。
        watch（真实地面）：边飞边升降时一直按着，由 exact_during 每一拍决定要不要松键，同时继续转向。"""
        self._exact_hold = None
        self.forward(not hover)
        if hover and self.flight_rates.pauses and not self._exact_rested():         # 松开以后再问：松的时候可能又补点了一下前进
            self.sleep(REST_GAP_S)
        if watch is not None and not hover and getattr(self, "exact_holds", False):
            self._exact_watch, seconds = (watch, direction, self.clock()), HOLD_MAX_S
        try:
            if direction > 0:
                self._climb(seconds, hover=hover)
            else:
                self._descend(seconds, cruise=not hover)
        finally:
            self._exact_watch = None
        if hover and self._exact_skyward and not self.exact_parking and self._exact_clear_sky() is False:
            return                               # 不带着仰着的镜头往前飞
        if resume:
            self.forward(True)
            self._exact_flew_t = self.clock()
        self._owner_forget_height()

    def _exact_rested(self):
        """早就停稳了、没在往前飞。没有按键记录的当还在飞。"""
        return bool(self.flight_keys) and self.flight_keys.rested()

    def _exact_slow(self):
        """接下来停下来按升降，算不算停稳了才按的：骑在背上的每次都先空一下（_exact_press），所以总算。"""
        return self.flight_rates.pauses or self._exact_rested()

    def exact_turn(self, aim, heading):
        """朝 aim 飞该转多少度。直飞时用实际航迹，几度的偏差也修（14 度死区飞 40 米就偏 10 米，会擦到旁边的树）；
        刚转过弯只有小地图箭头可看，它有六七度的跳动，按原来的办法转。"""
        from src.kibo.route import angle_diff, cruise_turn
        track = None if self.direction.stale else self.direction.track
        if track is None and (view := self.direction.view) is not None:          # 刚转过弯：箭头是坐骑的身子，要一两秒才跟过来，照它就一遍遍补着转，兜个大圈（12-29 实机第 6、12 程）。镜头朝哪边是量出来的，差多少一次转够
            self._exact_course, diff = view, angle_diff(aim, view)
            return diff if abs(diff) > VIEW_DEAD_DEG else 0.
        self._exact_course = track if track is not None else heading
        if track is not None:
            diff = angle_diff(aim, track)
            return max(-45., min(45., diff)) if abs(diff) > TRACK_DEAD_DEG else 0.
        return cruise_turn(angle_diff(aim, heading)) if heading is not None else 0.

    def exact_face(self, state, target):
        """起飞前先把镜头转向目标：一按前进就朝着算好的方向走，不会先兜一个弯。"""
        from src.kibo.route import angle_diff, bearing
        self.direction.glance(self.clock(), state)
        heading = self.direction.correct(state.heading)
        if heading is None or self._exact() is None or math.dist((state.x, state.y), target) < 1e-6:
            return
        diff = angle_diff(bearing(state.x, state.y, *target), heading)
        if abs(diff) > FACE_DEG:
            self._turn(diff)

    def exact_during(self, elapsed):
        """边飞边升降的键按着时，任务每一拍调一次：照着路线转向，再看前方决定要不要松键。返回 True 就松。"""
        from src.kibo.route import OWNER_PASS_M, bearing, distance_m
        watch = getattr(self, "_exact_watch", None)
        if watch is None:
            return False
        ground, direction, started = watch
        fix, now = self.state(), self.clock()
        self._exact_fix, self._exact_age = fix, self.fix_age(fix) if self.fix_age else None
        if self._exact_dead is not None:
            self._exact_ahead()
        if not fix.located or fix.region != self.owner_route.region or not fix.m_per_px or fix.mounted is False:
            return now - max(started, getattr(self, "_exact_seen_t", -math.inf)) >= HOLD_LOST_S
        self._exact_seen_t = now
        self.direction.observe(now, fix, True)
        x, y, target = fix.x, fix.y, self.exact_target
        if target is not None:
            if distance_m(x, y, *target, fix.m_per_px) <= OWNER_PASS_M:
                return True                      # 到点了：回主循环换下一个航点
            turn = self.exact_turn(bearing(x, y, *self.exact_aim(x, y)), self.direction.correct(fix.heading))
            self._exact_mark(x, y, fix.m_per_px)
            if turn:
                self._turn(turn)
        if self._exact_stalled(now, x, y, fix.m_per_px):
            return True                          # 顶住了：松开，回主循环处理
        book = self._exact_book()
        self._exact_nest(x, y, fix.m_per_px)
        x, y = self._exact_now(x, y, fix.m_per_px)
        self._exact_lid(ground, x, y)
        end = book.settled()                     # 现在松键会停在多高
        if end is None:
            return True
        view = self._exact_view(ground, x, y, end)
        return not keep_going(view, cautious(end, book.sigma), self.flight_rates, direction, limit_y=ground.data.limit_y)

    def exact_slipping(self, elapsed):
        """高度不知道、停着往下降时，任务每一拍调一次。人在横着挪，就是脚已经挨着地、正顺着坡往下滑：
        画面一直在动，看不出停住（2026-12-23 实飞 014547，滑了 19 米）。返回 True 就松键。"""
        spots = self._exact_drop
        if spots is None:
            return False
        fix = self.state()
        if not fix.located or fix.region != self.owner_route.region or not fix.m_per_px:
            return False
        if elapsed - ((self.fix_age(fix) if self.fix_age else None) or 0.) < SLIP_FROM_S:
            return False                         # 刚松开前进，还在往前滑
        at = fix.x, fix.y
        if spots and math.dist(spots[-1], at) * fix.m_per_px > SLIP_M:
            spots.clear()                        # 滑得再快也没这么快：是认错了位置，从头看起
        spots.append(at)
        self._exact_slid = math.dist(spots[0], at) * fix.m_per_px >= SLIP_M
        return self._exact_slid

    def exact_froze(self, start, stop):
        """按着升降键时画面卡住了（start 到 stop，flight_keys 的钟）：游戏里的时间没走，高度从那一刻重推。
        返回要补按几秒；键已经松了返回 None。2026-12-22 实飞：不管的话，卡一次高度就偏十几米。"""
        lost = stop - start - GAME_STEP_S
        if self._exact() is None or not lost > 0:
            return 0.
        self._exact_book().froze(start, stop)
        if (doubt := self.__dict__.get("_ground_doubt")) is not None:
            doubt.froze(stop)
        self._exact_note(exact_froze=round(stop - start, 2))
        self.log(f"真实地形：游戏卡住了 {stop - start:.1f} 秒，这段时间不算升降")
        return lost if any(self.flight_keys.since(name) is not None for name in ("up", "down")) else None

    def _exact_view(self, ground, x, y, z):
        """接下来每一处要飞多高。除了要飞的折线，还看照现在的航向再飞一小段会碰到什么：
        转向要时间，刚决定绕开的东西还在正前方（审查：新芽的擦碰 12 次里 11 次都在绕行时）。"""
        rates = self.flight_rates
        look = dict(z=z, up=UP_MARGIN * rates.slope(1), down=.8 * rates.slope(-1))
        ahead = ground.ahead(self._exact_path(x, y), REACH_M, **look)
        course, spot = getattr(self, "_exact_course", None), getattr(self, "_exact_spot", None)
        if course is not None:
            from src.kibo.route import bearing
            aim = bearing(x, y, *spot) if spot is not None and math.dist((x, y), spot) > 1e-6 else None
            near = ground.straight(x, y, course, COURSE_M, aim_deg=aim, turn=TURN_PER_M, delay_m=TURN_DELAY_M)
            ahead = replace(ahead, **{k: np.concatenate([getattr(ahead, k), getattr(near, k)]) for k in ("s", "need", "surface", "cap", "floor")})
        return ahead

    def _exact_blocked(self, ground, x, y, move):
        """按着升降键中途停住了。"""
        book = self._exact_book()
        if move.direction < 0:
            if move.hover:
                self._exact_landed(ground, x, y)
            else:
                self._exact_contact(ground, x, y)
            return
        limit = ground.data.limit_y
        if move.hover and limit is not None and book.value is not None and limit - book.value <= CEILING_NEAR_M:
            book.anchor(limit - 1., sigma=2.)
            self.log("真实地形：已到飞行限高")
        elif move.hover:
            self.log("真实地形：头顶有东西挡着，先往前飞")      # 高度在松键时已经按碰到那一刻改过
        else:
            self._exact_contact(ground, x, y)

    def _exact_landed(self, ground, x, y):
        """垂直下降碰到了东西：脚下就是地面（或石头、树顶）。松开前进后滑了几米，按现在的位置认落脚的面。
        身边高低不平时说不准踩着哪个面，留着误差。"""
        book, hold = self._exact_book(), getattr(self, "_exact_hold", None)
        known, sigma, guess, top = book.value is not None, book.sigma, book.value, math.inf
        released, pressed = self.flight_keys.let_go("down"), self.flight_keys.pressed("down")
        if known and hold is not None and pressed is not None:
            top = book.at(pressed) + sigma                          # 从这么高降下来的
        if known and hold is not None and hold.blocked and released is not None:
            guess = book.at(released - hold.still_s - SETTLE_S)     # 碰到地面那一刻推算有多高
        fix = self.state()
        if fix.located and fix.region == self.owner_route.region:
            x, y = fix.x, fix.y
        found = ground.footing(x, y, near=guess, sigma=sigma, below=top)
        if found is not None and math.isfinite(top) and found[0] - guess > LATE_M:
            found = ground.footing(x, y, below=top)                 # 认出停住时早就到地了：推算降过了头，不能拿来挑
        if found is None:
            book.lose()
            return
        height, spread = found
        # 没看出是什么时候碰到的，推算早就降过头了，和地面一比没有意义
        gap = height - guess if known and (hold is None or hold.blocked) else None
        if gap is not None:
            self._exact_weigh(gap, sigma, x, y)
        book.land(height, sigma=max(ANCHOR_SIGMA_M, spread), stood=hold is not None and hold.last is not None and hold.last < IDLE_CM)
        self._exact_note(exact_fix=height, exact_fix_gap=gap, exact_fix_sigma=sigma if known else None, exact_fix_spread=spread,
                         exact_fix_at=[x, y])
        self._exact_measured(x, y)
        self.log(f"真实地形：碰到地面 {height:.0f} 米" + (f"，推算差 {gap:+.1f} 米，已校准" if gap is not None else "，高度已定准")
                 + (f"（身边高低不平，误差约 {spread:.0f} 米）" if spread > 1.5 else ""))

    # ---- 轻点地面 ----

    def _exact_touch(self, ground, x, y, scale, unknown=False):
        """松开前进垂直降到地面，按真实地面定准。画面停住就松键；落在坡上人会一直往下滑、画面不停，
        所以往下按的时间留足余量，按完必然已经到地。unknown：高度完全不知道时用，只认画面停住。"""
        here = self.owner_progress * scale
        if here - getattr(self, "_exact_touch_s", -math.inf) < TOUCH_GAP_M:
            return False
        if unknown:
            hit = ground.tagged(x, y)
            if not hit or hit[0][1] != 0 or ground.obstacle(x, y) is not None:
                return False
        safe = getattr(self, "exact_touch_ok", None)
        if self._exact_unsure() or safe is not None and not safe(x, y):
            self._exact_touch_s = here - TOUCH_GAP_M + TOUCH_RETRY_M
            return False
        book, rates = self._exact_book(), self.flight_rates
        base = ground.surface(x, y)
        height = None if book.value is None or base is None else book.value - base
        limit = LOST_TOUCH_S
        if height is not None:
            drop = max(0., height) + TOUCH_SIGMAS * book.sigma + TOUCH_MORE_M
            limit = min(LOST_TOUCH_S, rates.seconds(-1, drop, False, rest=True) + TOUCH_TURN_S)
        self._exact_touch_s = here
        self.log("真实地形：高度没把握了，在平地上轻点一下校准" if height is not None
                 else "真实地形：高度未知，垂直降到地面定准")
        self._exact_drop, self._exact_slid, self._exact_touching = [] if height is None else None, False, True
        try:
            self._exact_press(-1, limit, True, resume=False)
        finally:
            self._exact_drop, self._exact_touching = None, False
        hold = getattr(self, "_exact_hold", None)
        if height is None and not self._exact_slid and (hold is None or not hold.blocked):
            self._exact_touch_s = here - TOUCH_GAP_M + TOUCH_RETRY_M
            self.log("真实地形：没碰到地面，飞过去再试")
            self.forward(True)
            return True
        blank, falling, sigma = hold is not None and hold.blocked and hold.moved is False, book.settled(False), book.sigma
        self._exact_landed(ground, x, y)
        times, landed = self.flight.grounded if self.flight else 0, None if book.value is None else (book.value, book.sigma)
        if self.exact_leave_ground and self.exact_leave_ground():
            # 在地上按住空格只是跳，高度却照记，所以这里不升，交给主循环。当场就飞起来了的，马上从脚下重新定：
            # 主循环要隔两拍才定，这时正好丢了定位，刚升的那一截就漏记了
            if self.flight and self.flight.grounded != times:
                self._exact_anchor(ground, x, y, landed)
                self._exact_takeoffs, self.ground_seen, self.takeoff_pending = 0, self.flight.grounded, True
            return True
        landed = book.value
        self._exact_blank_drop = self._exact_touching = blank
        try:
            self._exact_press(1, rates.seconds(1, ground.clearance, False, rest=True) + TOUCH_TURN_S, True)
        finally:
            self._exact_blank_drop = self._exact_touching = False
        if blank and (hold := self._exact_hold) is not None and hold.moved is False:
            self._exact_saw_nothing(landed, falling, sigma)
        return True

    def _exact_saw_nothing(self, landed, falling, sigma):
        """点地时画面从头到尾没动，再升起来也没动：镜头多半朝着天，动没动都看不出来，刚才不算碰到地面，高度照推算的接着算。
        landed：当成碰到地面时定的高度；falling, sigma：没当成碰到的话，推算会停在多高、误差多少。
        2026-12-22 起点地 14 次：真碰到的 12 次，降和升都看得见画面动了 8 像素以上；朝着天的两次都不到 1 像素。"""
        book = self._exact_book()
        if None in (landed, falling, book.value):
            book.lose()
        else:
            book.anchor(falling + book.value - landed, sigma=math.hypot(sigma, ANCHOR_SIGMA_M))
        self._exact_touch_s += TOUCH_RETRY_M - TOUCH_GAP_M
        self.log("真实地形：一降一升画面都没动，镜头多半朝着天，刚才不算碰到地面，重新放平")
        if getattr(self, "relevel", None):
            self._exact_skyward = True
            self._exact_clear_sky()

    # ---- 顶住 ----

    def _exact_stalled(self, now, x, y, scale):
        """按着前进却没往前走。速度读数顶住时也不掉，所以看位置：最近走的路远不到该走的，画面也停住了。
        只有位置不动、画面还在走，多半是小地图定位卡住了，不算；位置一直在小步变，就是贴着墙在蹭，算。"""
        trail = getattr(self, "_exact_trail", None)
        if trail is None:
            trail = self._exact_trail = deque()
        held = self.forward_held() if self.forward_held else True
        if not held or not scale:
            trail.clear()
            return False
        if (getattr(self, "_exact_age", None) or 0.) > FIX_FRESH_S:
            return False                         # 旧位置当然没往前走，等新的
        now = self.flight_keys.clock()           # 和按键记录用同一个钟；导航的钟会扣掉暂停过的时间
        far = self._exact_book().far             # 按算法一共该走多远；停下来升降时不增加
        if trail and now - trail[-1][0] > STALL_GAP_S:
            trail.clear()
        trail.append((now, x, y, far))
        started = self.flight_keys.since("forward")
        while trail and (now - trail[0][0] > max(STALL_BLIND_S, SLIDE_S) + 1. or started is None or trail[0][0] < started):
            trail.popleft()                      # 中途松过前进的话，只看重新按下以后走的路
        if self._exact_sliding(trail, scale):
            return True
        still = self.scene_still() if self.scene_still else None
        if still is not None and still < STILL_S:
            return False
        wait = STALL_S if still is not None else STALL_BLIND_S
        old = next((row for row in reversed(trail) if now - row[0] >= wait), None)
        if old is None or far - old[3] < STALL_MIN_M:
            return False
        walked, due = math.dist((x, y), old[1:3]) * scale, far - old[3]
        self._exact_stall = dict(exact_walked=round(walked, 1), exact_due=round(due, 1), exact_still=still and round(still, 2))
        return walked < STALL_SHARE * due

    def _exact_sliding(self, trail, scale):
        """贴着墙慢慢蹭：几秒里走过的路（掉头也算走）不到该走的三成，位置却一直在小步变。"""
        now, far = trail[-1][0], trail[-1][3]
        rows = [row for row in trail if now - row[0] <= SLIDE_S + .6]
        if now - rows[0][0] < SLIDE_S or far - rows[0][3] < STALL_MIN_M:
            return False
        steps = [(b[0], math.dist(a[1:3], b[1:3]) * scale) for a, b in zip(rows, rows[1:]) if a[1:3] != b[1:3]]
        times = [rows[0][0], *(t for t, _ in steps), now]
        walked, due = sum(d for _, d in steps), far - rows[0][3]
        if max(b - a for a, b in zip(times, times[1:])) > SLIDE_GAP_S or walked >= STALL_SHARE * due:
            return False
        self._exact_stall = dict(exact_walked=round(walked, 1), exact_due=round(due, 1), exact_still=0.)
        return True

    def _exact_front(self, ground, x, y):
        """身前几米内最高的东西（绝对高度）。"""
        target = self.exact_target or (x, y)
        gap = math.dist((x, y), target)
        ux, uy = ((target[0] - x) / gap, (target[1] - y) / gap) if gap > 1e-6 else (0., 0.)
        tops = []
        for metres in (0., 2., 4., 6., AHEAD_CONTACT_M):
            px, py = x + ux * metres / ground.scale, y + uy * metres / ground.scale
            tops += [v for v in (ground.surface(px, py), ground.obstacle(px, py)) if v is not None]
        return max(tops) if tops else None

    def _exact_around(self, ground, x, y):
        """身边一圈里最低的地面和最高的东西（绝对高度）。"""
        lows, highs = [], []
        for metres in (0., 5., 10., AROUND_CONTACT_M):
            for k in range(1 if not metres else 8):
                px = x + metres * math.cos(k * math.pi / 4) / ground.scale
                py = y + metres * math.sin(k * math.pi / 4) / ground.scale
                base, top = ground.surface(px, py), ground.obstacle(px, py)
                lows += [base] if base is not None else []
                highs += [v for v in (base, top) if v is not None]
        return (min(lows), max(highs)) if lows else (None, None)

    def _exact_contact(self, ground, x, y):
        """顶住了：人在身边最低的地面和最高的东西之间。推算比最高的还高一点，说明推算偏高，挪下来；
        高出太多，撞上的多半是数据里没有的东西（空气墙、边界），高度不动，只记下没把握。"""
        book = self._exact_book()
        low, high = self._exact_around(ground, x, y)
        if low is None:
            book.disturb()
            return
        if book.value is None:
            book.anchor((low + high) / 2, sigma=max(3., (high - low) / 3))
        elif book.value < low:
            book.anchor(low, sigma=5.)
        elif high < book.value <= high + max(5., CONTACT_SIGMAS * book.sigma):
            book.anchor(high, sigma=5.)
        book.disturb()

    def _exact_lift(self, x, y, scale, ground):
        """顶住：按身前东西的高度算好要升多少，原地升上去。同一处最多三次，之后交给原有的侧绕和脱困；
        已经比身边什么都高还过不去，是看不见的墙（空气墙），直接放弃这一段。"""
        from src.kibo.route import OWNER_WALL_LIFTS
        key = getattr(self, "remaining_index", None)
        previous, used = getattr(self, "_wall_budget", (None, 0))
        last, lifts = getattr(self, "_exact_lift_at", None), 0
        if last is not None and last[0] == key:
            lifts = last[2]
        same = last is None or last[0] != key or math.dist(last[1], (x, y)) * scale < LIFT_AGAIN_M
        count = used if previous == key and same else 0
        if count >= OWNER_WALL_LIFTS or lifts >= LIFTS_MAX:
            book, (_, high) = self._exact_book(), self._exact_around(ground, x, y)
            if lifts < LIFTS_MAX and (high is None or book.value is None or book.value <= high + WALL_OVER_M):
                return False
            self.log(f"真实地形：升高也过不去（{x:.0f}, {y:.0f}），前面是看不见的墙，不再往这边飞")
            self._exact_note(exact_wall=[x, y])
            self._exact_quit = True
            return True
        self.climb_budget.begin((x, y), scale, self._exact_short(ground, x, y))
        if not self._exact_ration(LIFT_MAX_S, (x, y)):
            return self._exact_spent(x, y)
        self._wall_budget = (key, count + 1)
        self._exact_lift_at = (key, (x, y), lifts + 1)
        self.owner_wall_t = self.clock()
        self.owner_motion = None
        if getattr(self, "_exact_trail", None) is not None:
            self._exact_trail.clear()
        self._exact_contact(ground, x, y)
        if self.clock() - getattr(self, "_exact_roof_t", -math.inf) <= ROOF_BACK_S and self.reverse:
            self.log("真实地形：头顶和身前都有东西，退开几米再升")
            self.forward(False)
            self.reverse(BACK_S)
        book = self._exact_book()
        front = self._exact_front(ground, x, y)
        rise = 10. if front is None or book.value is None else front + ground.clearance * .6 - book.value
        if rise > TALL_M and not count and self.reverse:
            self.log(f"真实地形：顶住了，前面的东西还要升 {rise:.0f} 米才过得去，退开从旁边绕")
            self.forward(False)
            self.reverse(BACK_S)
            self.forward(True)
            return True
        rise += 8. * count                      # 上次没翻过去：这里比数据高
        rise = max(rise, LIFT_MIN_S * self.flight_rates.cap)        # 最少升这么多米，不按秒数：骑在背上的升得慢，同样 0.8 秒只有四米
        seconds = self._exact_ration(min(LIFT_MAX_S, rise / self.flight_rates.vertical(1, False, rest=self._exact_slow())), (x, y))
        self.log(f"真实地形：顶住了，原地升 {seconds:.1f} 秒（第 {count + 1} 次）")
        self._exact_note(exact_contact=[x, y], exact_front=front, **getattr(self, "_exact_stall", {}))
        self._exact_press(1, seconds, True)
        hold = getattr(self, "_exact_hold", None)
        if hold is not None and hold.blocked:
            self._exact_roof_t = self.clock()    # 头顶也有东西：下次先退开
        return True

    # ---- 起飞、显示 ----

    def exact_settle(self):
        """站着升完，等竖直方向停稳再往前飞：镜头刚转过、身子还没跟上的，马上走会多冲三四米。
        飞着停下来紧接着升的不等：身子本来就朝着前面，算法记得准。站没站稳看松开升的那一刻，松键以后空着的不算。"""
        up = self.flight_keys.let_go("up") if self.flight_keys and self._exact() is not None else None
        if up is None or not self.flight_keys.rested(up):
            return
        left = up + self.flight_rates.vertical(1, False, rest=True) / BRAKE + SETTLE_MORE_S - self.flight_keys.clock()
        if left > 0:
            self.sleep(left)

    def _exact_takeoff_goal(self, ground, x, y):
        """起飞（或在空中开始新的一段）先原地升到多高：够安全净空，也够之后边飞边升越过前面。
        返回值和 flight.cruise_height 用同一个零点，差多少就升多少；已经够高时返回现在的高度，不用升。"""
        if getattr(self, "_owner_landed", False):
            self._owner_landed = False
            self._exact_takeoffs = 0
            self._exact_anchor(ground, x, y)     # 先按脚下定准再算，不能拿上一段留下的高度
        book, rates, now = self._exact_book(), self.flight_rates, self.flight.cruise_height
        self._exact_takeoffs = getattr(self, "_exact_takeoffs", 0) + 1
        if self._exact_takeoffs > TAKEOFF_TRIES:
            self.log("真实地形：原地升了几次还不够高，先往前飞")
            return now
        base = ground.surface(x, y)
        if book.value is None or base is None:
            return max(now, ground.clearance)
        self.exact_aim(x, y)                     # 先挑好走法：能从旁边低处走就不用升那么高
        ahead = ground.ahead(self._exact_path(x, y), REACH_M).envelope(UP_MARGIN * rates.slope(1))
        need = max(base + ground.clearance, ahead if ahead is not None else -math.inf)
        self._owner_xy = (x, y)
        self._exact_lid(ground, x, y)
        overhead = ground._ledges(*ground.data.world(x, y), book.value + 1.)
        if overhead:
            need = min(need, overhead[0][0] - UNDER_M)      # 头顶有石板、屋檐：升到它底下就往前飞，出去再升
        if ground.data.limit_y is not None:
            need = min(need, ground.data.limit_y - 2.)
        return now + max(0., need - book.settled())

    def _exact_takeoff_seconds(self, metres):
        """原地升 metres 米按多久。这一趟还没亲眼认过是哪一类坐骑时多按一会儿，读数稳定下来才认得出：
        文件里记的是上一趟骑的，换了另一类，升降的快慢能差将近一倍。"""
        seconds = self.flight_rates.seconds(1, metres, False, rest=True)
        return max(seconds, KIND_LEARN_S) if seconds and not self.flight_rates.sure else seconds

    def _exact_agl(self, x, y):
        ground = self._exact()
        book = getattr(self, "owner_alt", None)
        if ground is None or not isinstance(book, AltitudeLedger) or book.value is None:
            return None
        base = ground.surface(x, y)
        return None if base is None else float(book.value - base)
