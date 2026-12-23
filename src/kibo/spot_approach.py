"""最后十几米：停到一个点的正上方，再降到它旁边。捡蛋、下到群落旁边都用它。只说下一步做什么，不发按键。

骑着飞时按一下前进能走多远，看按了多久：起步和刹车都是 20 米每秒方，匀速 8.9 米每秒。2026-12-22 实机按 0.5 秒走 4.1 米，按 1 秒走 8.7 米。
停着转镜头时人不跟着转，小地图箭头还是老方向；按前进走的是镜头方向。所以 heading 要给镜头朝向，不是箭头。"""
import math

from src.kibo.route import angle_diff, bearing

ACCEL, SPEED = 20., 8.9
LOW_M = 1.2          # 比它高不到这么多就算降到了
OVER_M = 4.          # 没到正上方以前，至少比它高这么多：蛋常在石头顶上，矮了会一头撞在石头上


def press_seconds(metres, speed=SPEED):
    """停着按一下要走这么远该按多久，松键后滑的那一段算在内。悬着升降也是这个规矩，speed 换成升降的速度。"""
    ramp = speed ** 2 / ACCEL                    # 起步加刹车一共走这么远
    return math.sqrt(metres / ACCEL) if metres < ramp else speed / ACCEL + (metres - ramp) / speed


class Approach:
    """spot 是底图像素，height 是那里的绝对高度，seconds(方向, 米) 是升降这么多要按多久（方向 1 升 -1 降），reach_m 以内算在它上面，
    比它高不到 low_m 算降到了。"""

    def __init__(self, spot, height, m_per_px, seconds, reach_m=1., low_m=LOW_M):
        self.spot, self.height, self.scale, self.seconds, self.reach, self.low = spot, height, m_per_px, seconds, reach_m, low_m

    def gap(self, x, y):
        return math.dist((x, y), self.spot) * self.scale

    def step(self, x, y, heading, z, read=None):
        """下一步：("up", 秒)、("turn", 度)、("forward", 秒)、("down", 秒)、("there", 0)，高度不知道又读不到米数是 ("lost", 0)。
        z 是推算的绝对高度，read 是画面上它的图标写的米数（去尾的）。"""
        gap = self.gap(x, y)
        if gap > self.reach:
            if z is not None and z < self.height + OVER_M - 1.:
                return "up", self.seconds(1, self.height + OVER_M + 1. - z)
            turn = angle_diff(bearing(x, y, *self.spot), heading)
            if abs(turn) > max(6., math.degrees(math.asin(min(1., .5 * self.reach / gap)))):
                return "turn", turn
            return "forward", press_seconds(gap)
        if read is not None:
            above = math.sqrt(max(0., (read + .5) ** 2 - gap ** 2)) if read else 0.
        elif z is not None:
            above = z - self.height
        else:
            return "lost", 0.
        return ("down", self.seconds(-1, above)) if above > self.low else ("there", 0.)
