"""镜头压到最低往下看：画面上的一个点，在人的正下方偏前后左右几米。只做计算，不读画面、不发按键。

小地图定位一直会偏一米上下，照它落下去常落在蛋巢外面。悬在上空往下看，蛋图标在画面哪里是准的，照它能落到半米以内。
2026-12-22 标定：骑蝴蝶悬着不动，六个高度各转一圈，24 个读数一起拟合，每个差 1 像素左右。别的坐骑镜头离人远近可能不同，
差两米时算出来的位置偏 0.3 米，不碍事。"""
import math

PITCH = math.radians(73.3)   # 压到底时低头多少
BEHIND_M = 3.87              # 镜头在人后上方多远
FOCAL = .5 / .488            # 焦距是画面高的多少倍
RIM = .578, .325             # 图标只在这个椭圆里跟着东西走，东西在外面时钉在椭圆边上（按画面高算的半宽、半高）
_S, _C = math.sin(PITCH), math.cos(PITCH)


def project(right, ahead, below):
    """人的右边 right 米、前面 ahead 米、下面 below 米的东西，在画面哪里：离正中多远，按画面高算 (往右, 往下)。"""
    deep = BEHIND_M + below * _S + ahead * _C
    return FOCAL * right / deep, FOCAL * (below * _C - ahead * _S) / deep


def offset(u, v, below):
    """反过来：画面上离正中 (u, v) 的那一点，在下面 below 米处，它在人的 (右边几米, 前面几米)。"""
    v /= FOCAL
    ahead = (below * _C - v * (BEHIND_M + below * _S)) / (_S + v * _C)
    return u / FOCAL * (BEHIND_M + below * _S + ahead * _C), ahead


def pinned(u, v):
    """图标是不是钉在椭圆边上：东西的真位置在外面，只有方向大致可信。"""
    return math.hypot(u / RIM[0], v / RIM[1]) > .97
