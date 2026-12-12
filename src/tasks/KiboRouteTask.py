import time
import json
from functools import lru_cache
from itertools import combinations

import numpy as np
from threading import Event, Thread, Timer
import re
import struct
from dataclasses import replace
from types import SimpleNamespace
import math
from math import dist
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from ok import BaseTask

from src.kibo.game_launcher import LaunchPaused
from src.kibo import game_locale, mounts
from src.kibo.live_debug import RouteDebug, hint_boxes, live
from src.kibo.apmap_client import DEFAULT_URL, APMapClient
from src.kibo.scan import ScanCycler
from statistics import median
from src.kibo.route import (FLY_WALL_BUDGET_M, SCAN_REACH_M, PROBE_RETURN_CAP_M, HIT_MARGIN_M,
                            TELEPORT_CAP_M, TELEPORT_SPOT_RADIUS_M,
                            PROBE_RETURN_MARGIN_M)
from src.kibo.stuck_points import STATIC_FLIGHT_SPOTS, load_avoid
from src.kibo.route import (fit_climb, fit_climb_pair, TouchProbe, FlightHeight, MOUNT_DENIED,
                            MOUNT_FAILED, Waypoint, flight_zone, flight_zones)
from src.kibo.wall_sense import WallSense, thumbnail
from src.tasks.AIControlTask import AIControlMixin
from src.kibo.camera import move_mouse_relative, turn_steps
from src.kibo.records import BEIJING, RecordBook
from src.kibo.run_summary import RunSummary
from src.kibo.terrain import approved as approved_terrain, height_levels
from src.kibo.route import Navigator, Route, TransferRemainder, angle_diff, bearing, calibrate_turn, cruise_turn, route_transfer

SENSITIVITY = "转向灵敏度(像素/度)"


TAKEOFF_REVERIFY_S = 8
TAKEOFF_SPOT_M = 15
TAKEOFF_TRAP_M = 40


def _foreign_flight_hud(task, frame):
    if getattr(task, "_game_lang", None) not in game_locale.SERVERS or frame is None:
        return False
    # GPT：Space、Ctrl 和四个单键帽同时出现才是飞行提示，速度表单独无法区分悬停和落地。
    from bsm.mount import detect_flight_keycaps
    return detect_flight_keycaps(frame[:, :, :3], frame.shape[0])


def _same_takeoff_spot(a, b, scale, radius):
    if a[0] != b[0]:
        return False
    return None in (*a[1:], *b[1:]) or dist(a[1:], b[1:]) * scale <= radius


FAR_TRANSFER_M = 3000  # 1500 米时 fls 第 14 段第 8 点脱困找不到传送点只能跳过（2026-12-09），飞 3 公里约 3 分钟也比跳点好
BOSS_AVOID_M = 60  # 首领周围禁飞半径（米）
WHEEL_HOLD = 3.6  # 长按 T 开轮盘最长按住多久（秒）；子会话里轮盘 1.3–1.9 秒才展开稳定
AUTO_PLAN = "自动规划未扫奇波"
FULL_MAP = "整图全覆盖"
MY_REPLAY = "回放我的录制"  # 玩家用「录制路线」飞一遍，这里照着复现（主人 2026-12-12）
FULL_REGIONS = {"新芽山谷": "xysg", "弗利斯城邦": "fls"}
BOTH_MAPS = "两图都跑"
REGION_NAMES = {"xysg": "新芽山谷", "fls": "弗利斯城邦", "xll": "夏露露村"}
AI_SWITCH = "跑图时开启 AI 操控通道"
AUTO_RUN_S = 2.5  # 长按前进键这么久后游戏可能已进入自动前进
LEVEL_PULSE = "放平脉冲(像素)"
LEVEL_INTERVAL = "放平脉冲间隔(毫秒)"
LEVEL_STILL = "放平静止阈值(灰度)"
LEVEL_REPEAT = "放平重复性测试(调试)"
PITCH_WATCH = "俯仰漂移看门狗(试验)"
# 主人录制时一直略低头飞（低头前进会持续下降，再按空格补回）。录制画面光流地平线中位：弗利斯城邦 0.375、
# 新芽山谷 0.24（画面高度比例，0.5=水平）；程序放平后为 0.50，同样按空格就一路爬高，撞进飞空艇/风车塔。
# 回放时放平后照主人角度低头，再按视觉测高的地平线闭环微调。约 1100 像素 ≈ 90 度。Claude 2026-12-10
OWNER_HORIZON = {"fls": .375, "xysg": .24}
PITCH_PX_PER_DEG = 1100 / 90
VFOV_HALF_TAN = 9 / 16  # 16:9、水平视场 90 度


class _NoOptimizer:
    def apply(self, region):
        return False

    def start(self, region):
        pass

    def busy(self, region):
        return False


def horizon_pitch_px(horizon):
    """画面地平线比例 → 相对水平的低头像素（正=低头）。"""
    return round(math.degrees(math.atan((.5 - horizon) * 2 * VFOV_HALF_TAN)) * PITCH_PX_PER_DEG)



def _flight_settings(task):
    # 不写 ok 的持久化 Config。下一次不切换坐骑时仍读取全局设置。
    return vars(task).get("_mount_params") or vars(task).get("config") or {}


PROBE_MISS_CLIMB_M = 10.


def _probe_return(flight, value):
    """点地下探后的回升高度：主人手飞贴着地形 10–30 米，不按下探前的估算爬回去。
    实跑 2026-12-10：回升到下探前高度（≤150 米）后估算一路偏高，一直在 150 米来回下探。
    上限 = 巡航目标 + 一次爬墙余量；前方真有高坡/岩壁时由地形前视再爬。Claude"""
    return max(0., min(PROBE_RETURN_CAP_M, float(flight.target) + FLY_WALL_BUDGET_M, float(value)))


def _transfer_target_matches(target, clicked, width, height):
    """面板可能将目标移到中央，也可能停在原点；容差按 1080p 的 40 像素换算。"""
    tolerance = 40 * height / 1080
    return (dist(target, (width * .5, height * .5)) <= tolerance
            or dist(target, (clicked[0] * width, clicked[1] * height)) <= tolerance)


def _level_sides(frame):
    """按原图尺度拼接两侧灰度区域，供限位检测和重复性对照使用。"""
    import cv2
    if frame is None or not frame.size:
        return None
    h, w = frame.shape[:2]
    band = frame[int(.15*h):int(.75*h)]
    left, right = int(.05*w), int(.30*w)
    if not band.size or right <= left:
        return None
    sides = np.concatenate((band[:, left:right], band[:, w-right:w-left]), axis=1)
    return cv2.cvtColor(sides, cv2.COLOR_BGR2GRAY) if sides.ndim == 3 else sides


def _level_difference(a, b):
    import cv2
    if a is None or b is None or a.shape != b.shape:
        return math.inf
    return cv2.mean(cv2.absdiff(a, b))[0]


def _level_repeat_metrics(images):
    """每组全部图对的灰度差和最强水平边缘行差。无边缘时不报零误差。"""
    import cv2
    rows = []
    for image in images:
        strength = np.mean(cv2.absdiff(image[1:], image[:-1]), axis=1)
        rows.append(int(np.argmax(strength)) if strength.size and strength.max() > 0 else None)
    differences = [_level_difference(a, b) for a, b in combinations(images, 2)]
    shifts = [abs(a-b) for a, b in combinations(rows, 2) if a is not None and b is not None]
    return sum(differences)/len(differences), sum(shifts)/len(shifts) if shifts else None


class LandingUnlocated(RuntimeError):
    """传送面板已关闭且大世界 HUD 已恢复，落点仍未确认。"""


class _WallArchive:
    limit = 49_000_000

    def __init__(self, recorder):
        self.path = recorder.folder / "wall.bin"
        self.start = recorder.start
        self.size = self.path.stat().st_size if self.path.exists() else 0
        self.next_sample = self.start

    def write(self, gray, now, sample, holding):
        if now < self.next_sample or self.size >= self.limit:
            return
        import cv2
        self.next_sample = now + .3
        ok, buf = cv2.imencode(".jpg", gray, [cv2.IMWRITE_JPEG_QUALITY, 65])
        if ok:
            pose = (sample.x, sample.y, sample.m_per_px, sample.heading)
            header = struct.pack("<d4fBBI", now - self.start,
                                 *(v if v is not None else float("nan") for v in pose),
                                 sample.mounted is True, holding, buf.size)
            packet = header + buf.tobytes()
            if self.size + len(packet) <= self.limit:
                with self.path.open("ab") as stream:
                    stream.write(packet)
            self.size += len(packet)


PROBE_DEPTH_M = 176.
def backfill_ground_level(flight, now, valid, level):
    """落地瞬间定位失效会漏记地形层级，有地形图时整段都不可信（2026-12-08 20:01 fls 第 20 段 0 确认）。
    落地 15 秒内、离地不到 10 米、定位恢复且层级已知 → 用当前格补记落地层级。Claude"""
    # 落地格常是未知格（255）：起飞后 20 秒内、离地 30 米内第一次碰到已知层就补记（fls 第 4 段落地后 3 分钟不可信）。
    if (not valid or level == 255 or flight.ground_time is None
            or not 0 <= now - flight.ground_time <= 20 or not flight.height <= 30):
        return False
    flight.record_ground_level(True, level)
    return True


@lru_cache(maxsize=3)
def _water_mask(region):
    import cv2
    from src.kibo.obstacles import raster
    try:
        image, valid = raster(region)
    except Exception:
        return None
    if image is None:
        return None
    b, g, r = cv2.split(cv2.medianBlur(image, 3).astype(np.int16))
    # 水是青蓝色（蓝≈绿）；深绿树林蓝明显低于绿，否则会被当成水（2026-12-09 fls 第 5 段误判）
    return (b > r + 20) & (g > r + 12) & (b * 10 > g * 8) & valid


def over_water(region, x, y, radius_px=120, share=.2):
    """坐骑落不到水面上：下面是水就不下探（2026-12-08 20:18 fls 水面上两次按满 22 秒未触地）。
    地图底图每像素 = 定位坐标 4 像素。Claude"""
    mask = _water_mask(region)
    if mask is None:
        return False
    i, j = int(y // 4), int(x // 4)
    r = max(1, radius_px // 4)
    patch = mask[max(0, i-r):i+r+1, max(0, j-r):j+r+1]
    # 半径约 36 米、水占 20% 以上就不下探：实跑 4 次水边未触地占比 0.25–0.72，5 次触地点都是 0。
    return bool(patch.size) and patch.mean() >= share


def _arrival_floor(flight, sample, waypoints, log):
    xy = (sample.x, sample.y)
    grid = approved_terrain(sample.region)
    path = [xy, *((wp.x, wp.y) for wp in waypoints)]
    cap = TELEPORT_CAP_M if grid else 80.
    grid = grid or height_levels(sample.region)
    rock_m, rise = grid.green_rise(path, 100., sample.m_per_px) if grid else (float("inf"), 0)
    rock = rock_m <= 30
    wall = rock or (grid and grid.green_rise(path, 50., sample.m_per_px)[1] >= 3)
    flight.arrival_hover = 3.5 if wall else 1.4
    spots = list(STATIC_FLIGHT_SPOTS.get(sample.region, ()))
    spots.extend((x, y) for x, y, _ in load_avoid(Path("user_data/stuck_points.json"), sample.region))
    near = any(dist(xy, p) * sample.m_per_px <= TELEPORT_SPOT_RADIUS_M for p in spots)
    desired = flight.target + FLY_WALL_BUDGET_M * (rock or rise >= 3)
    floor = min(cap, desired + HIT_MARGIN_M * (near or flight.retry_transfer))
    log(f"传送起飞：前方升层 {rise}，岩障 {bool(rock)}，目标 {desired:.0f} 米，保底 {floor:.0f} 米")
    return floor


PROBE_AVOID_FILE = Path(__file__).resolve().parents[2] / "user_data" / "probe_avoid.json"
PROBE_AVOID_M = 25.


PROBE_AVOID_BUNDLED = Path(__file__).resolve().parents[2] / "assets" / "probe_avoid.json"


def _read_spots(path):
    import json
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []


def _probe_avoid_spots():
    """本机记录的下探危险点；没有本机记录时用随包发布的实测点。"""
    spots = _read_spots(PROBE_AVOID_FILE)
    return spots if PROBE_AVOID_FILE.exists() else _read_spots(PROBE_AVOID_BUNDLED)


def probe_avoided(region, x, y, m_per_px):
    # 下探落地后掉进窄缝、骑不上坐骑的地方：以后附近不再下探（xysg 第 4 段第 2 点连续两圈因此跳点）
    return any(s.get("region") == region and dist((s["x"], s["y"]), (x, y)) * m_per_px <= PROBE_AVOID_M
               for s in _probe_avoid_spots())


def add_probe_avoid(region, x, y):
    import json
    spots = _probe_avoid_spots()
    spots.append({"region": region, "x": round(float(x)), "y": round(float(y))})
    PROBE_AVOID_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROBE_AVOID_FILE.write_text(json.dumps(spots, ensure_ascii=False, indent=1), encoding="utf-8")


MAP_ZOOM_OUT = (.392, .933)  # 冒险地图底部缩放条左端「−」按钮（窗口比例坐标）
WATER_PROBE = True  # 水面上也下探，按满时长当落到水面
PROBE_HOVER = True  # 下探时松开前进，原地垂直下降
PROBE_MAX_SECONDS = 22.  # 2026-12-08 19:58：保活后确实在降，但峡谷 11 秒仍未到底


def _transfer_data(task, region, scale_m):
    from src.kibo import susu
    data = susu.load()
    if not isinstance(getattr(data, "points", None), (list, tuple)):
        return data, data
    panel_bad = {k for k, n in vars(task).get("_panel_fail", {}).items() if n >= 2}
    if panel_bad:
        data = SimpleNamespace(points=[p for p in data.points if (p.region, round(p.x), round(p.y)) not in panel_bad])
    bad = vars(task).get("_takeoff_bad", set())
    traps = [t for t in vars(task).get("_takeoff_traps", []) if t[0] == region]
    if not bad and not traps:
        return data, data
    points = [p for p in data.points if getattr(p, "sub", None) == "sceneBorderTransfer"
              or (p.region, round(p.x), round(p.y)) not in bad
              and not any(_same_takeoff_spot((p.region, p.x, p.y), t, scale_m, TAKEOFF_TRAP_M) for t in traps)]
    return (SimpleNamespace(points=points) if len(points) < len(data.points) else data), data

def _select_transfer(task, region, start, scale_m, *, allow_far=True, **kwargs):
    filtered, original = _transfer_data(task, region, scale_m)
    for data in ([filtered] if filtered is original else [filtered, original]):
        if data is original and filtered is not original:
            task.log_info("起飞受困点已排除后无可用传送点，仍用最近点")
        point = route_transfer(data, region, start.x, start.y, **kwargs)
        if point is not None:
            return point, False
        if allow_far:
            options = dict(kwargs, max_m=FAR_TRANSFER_M, next_legal=True)
            point = route_transfer(data, region, start.x, start.y, **options)
            if point is not None:
                return point, True
    return None, False


class KiboRouteTask(AIControlMixin, BaseTask):
    """按路线自动跑图；APbetterMap 提示发现特殊奇波时截图并记录坐标。"""

    ADVANCED = "显示高级设置"
    BASIC_SETTINGS = ("我已了解键鼠模拟的封号风险", "路线来源", "录制文件", "整图地图", "从第几段开始", "发现后", mounts.USE,
                      "骑乘方式", "前进键", "切人键", "跑完后补飞(分钟)", "自动关闭每日月卡画面")
    _previous_landing_unlocated = False
    _route_locator = None
    _cross_target = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "自动跑图记录特殊奇波"
        self.description = "先打开内置大地图定位；按路线跑图，发现异色/闪光奇波时记录位置和截图。"
        self.default_config.update({
            "高度标定(调试)": False,
            mounts.USE: mounts.AUTOMATIC,
            mounts.METHOD: mounts.CLICK,  # 实测「指向后松 T」不生效，点击格子有效（2026-12-10）
            mounts.BATCH: False,
            mounts.SLOTS: "",
            mounts.GAP: .5,
            "前进爬升对照(调试)": False,
            "低头测高实验(调试)": False,
            "我已了解键鼠模拟的封号风险": False,
            "自动关闭每日月卡画面": False,
            "跑图时循环扫描": True,
            "切人键": "1,2,3",
            "切人间隔(秒)": 4.0,
            "路线文件": "",
            "录制文件": "",
            "路线来源": FULL_MAP,  # 新装直接能跑：随包带整图路线（2026-12-10 玩家反馈）
            "规划最长(分钟)": 5,
            "规划包含首领": False,
            "跑图录像(供分析)": True,
            "整图地图": BOTH_MAPS,  # 开发测试默认两图都跑
            "从第几段开始": 1,
            "仅校准转向": False,
            "循环次数": 1,
            "发现后": "记录并继续",
            "APbetterMap 地址": DEFAULT_URL,
            "APbetterMap 令牌": "",
            SENSITIVITY: 13.0,
            "自动传送到起点": True,
            "中途传送最少省时(秒)": 20,
            "传送点距航点(米)": 150,
            "前进键": "w",
            "骑乘方式": "长按空格",
            "长按空格时长(秒)": 1.5,
            "视角放平(像素)": 1040,  # 开发实测稳定值
            "跑完后补飞(分钟)": 20,
            LEVEL_PULSE: 24,
            LEVEL_INTERVAL: 10,
            LEVEL_STILL: 1.5,
            LEVEL_REPEAT: False,
            PITCH_WATCH: False,
            "按需点地校准高度": True,
            "启用避障": True,
            "画面预判撞墙": True,
            "地势提示(试验)": True,  # 开发实测稳定配置
            "前进效率受阻判定(试验)": False,
            "受阻禁区绕行(试验)": False,
            "地形提前爬升": True,
            AI_SWITCH: False,
            "巡航离地高度(米)": 50.,  # 开发实测稳定值（主人 2026-12-10：默认即开发配置）
            "爬升速度(米/秒)": 8.,
            "下降速度(米/秒)": 8.,
            "受阻灵敏度": 0.35,
            "连续跳跃次数": 2,
            "跳跃间隔(秒)": 0.25,
            "到点半径(米)": 10.0,
            "纠偏间隔(秒)": 0.35,
        })
        self.config_description.update({
            "跑完后补飞(分钟)": "跑到末段后优先补本轮跳点，再补航线附近上界未确认的扫描目标。只补一轮，填 0 关闭。",
            mounts.USE: "自动按头像找回标定，优先能跑能飞的坐骑。首次试骑请在已定位的开阔平地开始。也可指定方向或不切换。",
            mounts.BATCH: "请在开阔平地开始。逐格换乘、起飞、放平、升降并触地，数据和三张截图存入 user_data/mounts，完成后结束任务。",
            mounts.SLOTS: "可填「上,右上」。留空按轮盘顺序尝试带橙色图标的已配置格，以实际飞行提示为准。",
            mounts.METHOD: "默认直接点击轮盘头像（实测指向后松开 T 不会切换）。",
            LEVEL_PULSE: "每次下压或上抬的像素数，可调为 12 做细步放平。",
            LEVEL_INTERVAL: "每个脉冲间的等待毫秒数，可调为 8。",
            LEVEL_STILL: "两侧灰度平均绝对差连续两次低于此值时停止下压。",
            LEVEL_REPEAT: "请先骑上坐骑并原地悬停。交替放平各六次，两侧截图存入 user_data/level_repeat 后结束。",
            PITCH_WATCH: "可信直飞地速连续四秒低于巡航速度的 94% 时，暂停前进并重新放平。",
            "低头测高实验(调试)": "请在开阔平地骑上飞行坐骑。悬停爬升不同高度后低头截图、放平再下探测真值，结果存 user_data/look_down 后结束任务。",
            "前进爬升对照(调试)": "请在开阔平地骑上飞行坐骑。交替测三组甲乙和四次往返漂移，连同悬停基线、前进下降对照保存后结束任务。",
            "地势提示(试验)": "按地图配色调整巡航高度与触地校准时机。",
            "前进效率受阻判定(试验)": "连续直飞时，沿朝向的速度持续低于巡航速度的 35% 即按受阻处理。",
            "受阻禁区绕行(试验)": "暂记本段受阻位置，沿来路退回后尝试从侧面绕行，每个航点最多两次。",
            "地形提前爬升": "用已验证地图的地势层估算坡度和前方所需净空。",
            "巡航离地高度(米)": "默认 50 米，低于目标时补升，高于目标时逐步下降。估值随地形和升降速度标定而变。",
            "我已了解键鼠模拟的封号风险": "自动跑图会模拟键盘和鼠标，可能违反游戏条款。只用地图功能不需要勾选。",
            "自动关闭每日月卡画面": "每天 4 点已购月卡的领取画面会挡住跑图。开启后只点一下关闭；画面里出现购买、充值、续费、价格等字样时一律不点，暂停等你处理。",
            "中途传送最少省时(秒)": "预计节省达到此值才传送，填 0 关闭。",
            "传送点距航点(米)": "允许的最大进场距离，填 0 关闭。",
            AI_SWITCH: "跑图时同时接收本机 AI 命令（截图、读定位、按键），方便 AI 边看边调；不能操作氪金内容",
            "跑图时循环扫描": "游戏里切人会自动扫描并重置 15 秒扫描冷却；跑图时按切人键轮流切人来连续扫描（不按 Tab）",
            "切人间隔(秒)": "多久切一次人（= 扫描一次）；飞行约 8 米/秒、扫描约 100 米，4 秒足够重叠",
            "路线文件": "user_data/routes 下的路线 JSON",
            "录制文件": f"（试验功能，建议先录一小段试回放）路线来源选「{MY_REPLAY}」时用：「录制路线」保存在 user_data/recorded_routes 下的 .json。"
                        "沿你飞过的线走，在同样的位置照你按的空格/Ctrl 升降，镜头低到你录制时的角度；要骑录制时那只坐骑",
            "路线来源": "选择已有路线，或按今日覆盖每圈重新规划。自动规划前请打开内置大地图或副屏网页并开启扫图。",
            "规划最长(分钟)": "每圈预计飞行时间，至少保留一个可达航点",
            "规划包含首领": "一般不要开：首领周围 60 米是禁飞区（靠近会被拉进战斗），开了也只会绕开",
            "整图地图": "整图全覆盖：按顺序跑完这张图的全部分段（user_data/routes/full-<区域>-NN.json，没有就自动生成），每段先传送到起点。人要先在这张图里",
            "从第几段开始": "整图中途停了可以从这一段续跑",
            "跑图录像(供分析)": "每秒存一张缩小画面和位置/朝向/事件到 user_data/runs/（只在本地），用来分析绕行和受阻",
            "APbetterMap 令牌": "APbetterMap 手机同步链接里 ?k= 后面那串",
            "转向灵敏度(像素/度)": "鼠标水平移动多少像素等于视角转 1 度，需在游戏里实测",
            "骑乘方式": "空中骑乘跑图：开始时和脱困后按此方式上坐骑",
            "到点半径(米)": "离途径点多近算到达；空中速度快，建议 8–15",
            "纠偏间隔(秒)": "多久读一次定位并修正方向；步行可用 0.7",
        })
        self.config_type.update({
            mounts.USE: {"type": "drop_down", "options": [mounts.AUTOMATIC, mounts.NONE, *mounts.DIRECTIONS]},
            mounts.METHOD: {"type": "drop_down", "options": [mounts.AUTO, mounts.MOVE, mounts.CLICK]},
            "路线来源": {"type": "drop_down", "options": ["路线文件", AUTO_PLAN, FULL_MAP, MY_REPLAY]},
            "整图地图": {"type": "drop_down", "options": [*FULL_REGIONS, BOTH_MAPS]},
            "录制文件": {"type": "file_selector", "selector_type": "file",
                         "dialog_title": "选择录制", "filter": "录制 (*.json)"},
            "路线文件": {"type": "file_selector", "selector_type": "file",
                         "dialog_title": "选择路线", "filter": "路线 (*.json)"},
            "发现后": {"type": "drop_down", "options": ["记录并继续", "记录并停止"]},
            "骑乘方式": {"type": "drop_down", "options": ["长按空格", "连续跳跃", "不骑乘"]},
        })
        # 主人 2026-12-10「设置太复杂」：新手只看基本项，其余收进「显示高级设置」开关下面。
        advanced = [k for k in self.default_config if k not in self.BASIC_SETTINGS and k != self.ADVANCED]
        self.default_config[self.ADVANCED] = False
        ordered = {k: self.default_config[k] for k in self.BASIC_SETTINGS if k in self.default_config}
        ordered.update({k: v for k, v in self.default_config.items() if k not in ordered})
        self.default_config.clear()
        self.default_config.update(ordered)
        self.config_description[self.ADVANCED] = "调试、标定和手动微调项。不清楚用途时保持关闭，默认值就是开发测试的稳定配置。"
        self.config_type[self.ADVANCED] = {"sub_configs": {True: advanced}}
        self.book = RecordBook()
        self._holding = False
        self._ai_on = False
        self._pressed = set()
        self._state = None
        self._avoid = False
        self._forward_since = 0.0
        self._took_over = False

    # ---- 输入 ----
    # 子会话模式：游戏在 ok 子会话里（截图方式 ChildSession）。键鼠全部交给子会话里的管理员输入助手
    # （src/kibo/camera_agent.py），不碰主人桌面，也不需要游戏在主桌面前台。
    _child = None

    def _refresh_guard(self, *, clicking=False):
        if summary := vars(self).get("_run_summary"):
            summary.check()
        if not getattr(self, "_refresh_enabled", False) or getattr(self, "_checking_refresh", False):
            return
        local = datetime.now(BEIJING)
        refresh_window = local.hour == 4 and local.minute < 10
        now = time.monotonic()
        if not clicking and now < getattr(self, "_refresh_next", 0):
            return
        import cv2
        from bsm.calibrate import detect_minimap
        from src.kibo.map_service import MapService
        self._checking_refresh = True
        paused = False
        try:
            if not refresh_window and self._refresh_reference() is None:
                return
            visible = 0
            while True:
                if summary:
                    summary.check()
                frame = self.next_frame()
                ref = self._refresh_reference()
                small = cv2.resize(frame[:, :, :3], (96, 54)) if frame is not None else None
                match = False
                if small is not None and ref is not None:
                    diff = cv2.absdiff(small, ref)
                    match = diff.reshape(3,18,3,32,3).mean(axis=(1,3,4)).max() < 9
                check_hud = paused or refresh_window and (clicking or getattr(self, "_in_navigation", False))
                hud = not check_hud or (frame is not None and detect_minimap(frame) is not None)
                if clicking and not paused and not hud and frame is not None and not match:
                    hud = self._map_title_visible(frame)
                if not match and hud:
                    visible += 1
                    if not paused or visible >= 2:
                        break
                else:
                    visible = 0
                if not paused:
                    paused = True
                    self._tap_interrupted = time.monotonic()
                    if self._child:
                        self._child.call("release_all")
                    else:
                        for key in set(getattr(self, "_pressed", ())) | {self.config.get("前进键", "w")}:
                            self._force_release(key)
                    self._holding = False
                    MapService.instance().set_flight_status("4 点刷新弹窗，请点一下关闭")
                self.executor.check_enabled(check_pause=False)
                time.sleep(.4)
        finally:
            self._checking_refresh = False
            self._refresh_next = time.monotonic() + (.25 if refresh_window else 1.)
            if paused:
                self._refresh_paused += time.monotonic() - now
                MapService.instance().set_flight_status("")
        return paused

    def _lag_read(self, frame=None):
        from src.kibo.route import parse_latency
        frame = self.next_frame() if frame is None else frame
        if frame is None:
            return None
        boxes = self.ocr(0., .955, .16, 1., frame=frame) or ()
        return parse_latency("".join(b.name for b in boxes))

    def _lag_guard(self):
        """左下角延迟 ≥800ms 或「--ms」连续两次：松开按键原地等网络恢复（<500ms 连续两次，最多 90 秒），
        等待时间不计入导航时钟，免得把网络卡顿当成被困（主人 2026-12-11）。"""
        from src.kibo.route import LAG_BAD_MS, LAG_OK_MS
        now = time.monotonic()
        if getattr(self, "_checking_lag", False) or now < getattr(self, "_lag_next", 0.):
            return False
        self._lag_next = now + 2.
        self._checking_lag = True
        try:
            ms = self._lag_read()
            if not getattr(self, "_lag_seen", False):
                self._lag_reads = getattr(self, "_lag_reads", 0) + 1
                if ms is not None or self._lag_reads == 10:
                    self._lag_seen = True
                    self.log_info(f"左下角延迟读数：{'读不到' if ms is None else ms}（网络卡顿检测）")
            if ms is None or ms < LAG_BAD_MS:
                self._lag_bad = 0
                return False
            self._lag_bad = getattr(self, "_lag_bad", 0) + 1
            if self._lag_bad < 2:
                return False
            self._lag_bad = 0
            shown = "--" if ms == float("inf") else f"{ms:.0f}"
            self.log_info(f"网络卡顿（左下角延迟 {shown}ms），松开按键等网络恢复")
            if self._child:
                self._child.call("release_all")
            else:
                for key in set(getattr(self, "_pressed", ())) | {self.config.get("前进键", "w")}:
                    self._force_release(key)
            self._holding = False
            start, good = time.monotonic(), 0
            while time.monotonic() - start < 90 and good < 2:
                self.executor.check_enabled(check_pause=False)
                time.sleep(1.)
                ms = self._lag_read()
                good = good + 1 if ms is not None and ms < LAG_OK_MS else 0
            waited = time.monotonic() - start
            self._refresh_paused = getattr(self, "_refresh_paused", 0.) + waited
            self.log_info(f"网络{'已恢复' if good >= 2 else '仍不稳定'}，等了 {waited:.0f} 秒，继续跑图")
            return True
        finally:
            self._checking_lag = False

    def _refresh_reference(self):
        if not hasattr(self, "_monthly_ref"):
            import cv2
            import numpy as np
            path = Path("user_data/runs/20261209_035557/recovery_7c6ac9a517674ea98b6f8cde541636ee.jpg")
            self._monthly_ref = None
            if path.is_file():
                image = cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
                if image is not None:
                    self._monthly_ref = cv2.resize(image, (96, 54))
        return self._monthly_ref

    def _game_front(self):
        return self._child is not None or bool(self.hwnd and self.hwnd.is_foreground())

    def send_key_down(self, key, after_sleep=0):
        self._refresh_guard()
        if hasattr(self, "_pressed"):
            self._pressed.add(key)
        if self._child is None:
            return super().send_key_down(key, after_sleep=after_sleep)
        self._child.call("key_down", key=str(key))
        if after_sleep:
            self.sleep(after_sleep)

    def send_key_up(self, key, after_sleep=0):
        if key in ("space", "ctrl"):
            self._last_vertical_input = time.monotonic()
        if hasattr(self, "_pressed"):
            self._pressed.discard(key)
        if self._child is None:
            return super().send_key_up(key, after_sleep=after_sleep)
        self._child.call("key_up", key=str(key))
        if after_sleep:
            self.sleep(after_sleep)

    def send_key(self, key, down_time=0.02, interval=-1, after_sleep=0):
        self._refresh_guard()
        if self._child is None:
            return super().send_key(key, down_time=down_time, interval=interval, after_sleep=after_sleep)
        self._child.call("tap", key=str(key), seconds=down_time)
        if after_sleep:
            self.sleep(after_sleep)

    def click(self, x=-1, y=-1, *args, after_sleep=0, **kwargs):
        if self._refresh_guard(clicking=True):
            return False  # 弹窗前根据旧画面选定的坐标已过期
        if (summary := vars(self).get("_run_summary")) and summary.deadline is not None:
            self._verify_backfill_screen(summary)
        self._guard_foreign_map_input()
        if time.monotonic() >= getattr(self, "_wheel_click_until", math.inf):
            return False
        if self._child is None:
            return super().click(x, y, *args, after_sleep=after_sleep, **kwargs)
        if not (0 <= x <= 1 and 0 <= y <= 1):
            h, w = self.frame.shape[:2]
            x, y = x / w, y / h
        self._child.call("click", x=float(x), y=float(y))
        if after_sleep:
            self.sleep(after_sleep)

    def _prepare_game(self, manager, active, child=None):
        from ok.child_session import win_api
        from src.kibo.map_service import APMAP_DIR  # 初始化定位模块搜索路径
        from bsm.calibrate import detect_minimap
        from ok.feature.Box import relative_box
        from src.kibo import game_launcher as launch
        from src.kibo.camera_agent import ChildInputClient

        with launch.LOCK:
            session = win_api.child_session_id()
            def check():
                if summary := vars(self).get("_run_summary"):
                    summary.check()
                if (not session or session == win_api.current_session_id()
                        or session != win_api.child_session_id() or not active()
                        or not self.config.get(launch.RISK)):
                    raise launch.LaunchPaused("子会话准备已停止")

            def read_text(frame):
                h, w = frame.shape[:2]
                # 使用 ok 的 OCR 后端，待机时不等待任务执行器解除暂停。
                boxes, _ = self.ocr_fun("default")(relative_box(w, h, 0, 0, 1, 1), frame,
                                                    None, 1, self.ocr_default_threshold, "default")
                return boxes or ()  # GPT：ocr_fun 构造文本框时已调用本任务的 fix_texts。

            def inspect(frame):
                boxes = read_text(frame)
                world = detect_minimap(frame) is not None and (
                    self._world_hud(frame) or launch.world_text([b.name for b in boxes]))
                lang = getattr(self, "_game_lang", None)
                names = {b.name for b in boxes}
                if len(names.intersection(launch.MENU_WORDS)) >= 4:
                    self._feedback("esc_menu", frame)
                state, box = launch.decision(boxes, world, self.config.get(launch.PAID) and lang == "zh-CN",
                                             self.config.get(launch.MONTHLY) is True and lang == "zh-CN", lang=lang)
                if state == "遇到氪金画面":
                    self._feedback("paid_screen", frame)
                if lang in game_locale.SERVERS and state != "就绪":  # 还没认出语言（黑屏、加载）时照国服流程走
                    raise launch.LaunchPaused("请手动把游戏开到大世界后再开始跑图")
                return state, box

            client = child or ChildInputClient()
            def click(x, y):
                if client.call("ping").get("session") != session:
                    raise launch.LaunchPaused("输入助手的会话不匹配")
                check()
                client.call("click", x=x, y=y)

            try:
                check()
                if client.ensure().get("session") != session:
                    raise launch.LaunchPaused("输入助手的会话不匹配")
                agent = manager.child_session_client()

                def press_launcher(x, y):
                    # 只点启动器里已认出的「启动游戏」按钮（客户区像素），先把启动器放到前台。
                    if getattr(self, "_game_lang", None) in game_locale.SERVERS:
                        raise launch.LaunchPaused("请手动把游戏开到大世界后再开始跑图")
                    agent.try_call("front")
                    self.sleep(.5)
                    check()
                    agent.call("click", x=x, y=y)

                launch.prepare(manager, session, check, inspect, click, read_text=read_text,
                               press_launcher=press_launcher, notify=self.log_info,
                               language=lambda: getattr(self, "_game_lang", None))
            except launch.LaunchPaused as error:
                self.info_set("游戏准备", str(error))
                self.log_info(f"游戏准备暂停：{error}")
                raise
            finally:
                if child is None:
                    client.close()

    def _restore_game(self):
        from ok import og
        def active():
            self.executor.check_enabled()
            return og.device_manager.uses_child_session()
        if self._child is not None:
            self._child.call("release_all")
            self._holding = False
        self._prepare_game(og.device_manager, active, self._child)

    def _start_child(self):
        from src.kibo.camera_agent import ChildInputClient
        self.log_info("子会话模式：启动子会话输入助手（管理员）")
        client = ChildInputClient()
        info = client.ensure()
        self._child = client
        self._child_readonly = True  # 跑图里的 AI 通道在子会话模式下只读（截图/OCR/定位），键鼠只走助手
        self.log_info(f"子会话输入助手已就绪（会话 {info.get('session')}），跑图不占用你的鼠标键盘")

    def _guard_foreign_map_input(self):
        if getattr(self, "_game_lang", None) in game_locale.SERVERS:
            if warning := self._route_screen_warning(self.next_frame()):
                raise LaunchPaused(warning)

    def swipe_relative(self, from_x, from_y, to_x, to_y, duration=0.5, settle_time=0):
        if self._refresh_guard():
            return
        if (summary := vars(self).get("_run_summary")) and summary.deadline is not None:
            self._verify_backfill_screen(summary)
        self._guard_foreign_map_input()
        if self._child is None:
            return super().swipe_relative(from_x, from_y, to_x, to_y, duration=duration, settle_time=settle_time)
        self._child.call("drag", x1=from_x, y1=from_y, x2=to_x, y2=to_y, seconds=duration)
        if settle_time:
            self.sleep(settle_time)

    def _stop_child(self):
        if self._child is not None:
            try:
                self._child.call("release_all")
            except Exception as error:
                self.log_info(f"子会话松键失败：{error}")
            self._child.close()
            self._child = None
            self._child_readonly = False

    def _hold_forward(self, on: bool):
        key = self.config.get("前进键")
        if on and not self._holding:
            self._require_front()
            self._holding = True
            self._forward_since = time.monotonic()
            self.send_key_down(key)
        elif not on and self._holding:
            self.send_key_up(key)
            self._holding = False
            if (summary := vars(self).get("_run_summary")) and summary.cancelled:
                return
            if time.monotonic() - self._forward_since >= AUTO_RUN_S:
                # 游戏里长按 W 约 3 秒会进入自动前进，松开不会停：再轻点一下取消。
                time.sleep(.08)
                self.send_key_down(key)
                time.sleep(.05)
                self.send_key_up(key)
        self._holding = on

    def _take_over(self):
        """启动后等 2 秒，把游戏切到前台并点一下游戏画面接管输入。"""
        if self._child is not None or self._wheel_requested():
            # 轮盘可能已打开，不能用中央点击接管（那里是编辑入口）。
            self._require_front()
            self._took_over = True
            return
        if not self.hwnd:
            raise RuntimeError("没有找到游戏窗口，请先打开游戏")
        self.log_info("2 秒后切到游戏并接管")
        self.sleep(2)
        if not self.hwnd.is_foreground():
            self.hwnd.bring_to_front()
            self.sleep(0.5)
        self._require_front()
        frame = self.next_frame()
        warning = self._route_screen_warning(frame)
        world = not warning and self._world_hud(frame)
        if warning or not (world or self._map_title_visible(frame)):
            self.log_info(warning or "未确认大世界或冒险地图，暂停接管")
            raise LaunchPaused("未确认安全的接管画面")
        if world:
            self.click(0.5, 0.5, after_sleep=0.5)
        self._took_over = True

    def _require_front(self):
        if summary := vars(self).get("_run_summary"):
            summary.check()
        if not self._game_front():
            raise RuntimeError("请将游戏切到前台后重试")

    def _pixels(self, pixels):
        for dx in turn_steps(pixels, 1):
            self._last_route_turn = time.monotonic()
            self._require_front()
            if self._child is not None:
                self._child.call("move_relative", dx=int(dx), dy=0)
            else:
                move_mouse_relative(dx)
            self.sleep(0.01)

    def _visual_height_tick(self, sample):
        """视觉测高（记录并否决明显偏低的覆盖高度）：全分辨率画面下方左右条带的地面光流 + 小地图位移 → 离地米数。
        录像 160×90 太糊读不出（GPT 37 评估），所以在跑图时用实时全分辨率帧测，写进飞行日志与 ok 日志供标定。"""
        import cv2, math
        from src.kibo.visual_height import estimate
        import json
        frame = self.frame
        now = time.monotonic()
        if frame is None or not frame.size or not sample.located or not sample.m_per_px or sample.mounted is False:
            self._vh_prev = None
            return
        prev = getattr(self, "_vh_prev", None)
        if prev is not None and now - prev[3] < .4:
            return
        h, w = frame.shape[:2]
        gray = cv2.cvtColor(cv2.resize(frame, (640, round(640*h/w)), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        leveled = bool(getattr(self, "_camera_leveled", False))
        # 不再要求按住 W：长按 3 秒后游戏进入自动前进，任务会松开 W 但坐骑仍在平飞（缺读统计里「未按前进」占大头）。
        # 是否在移动由下面的位移门限（≥1 米）判断。Claude 2026-12-10
        qualified = (leveled and sample.mounted is True
                     and not ({"space","ctrl"} & self._pressed))
        current = (gray, sample.x, sample.y, now, sample.heading, sample.region, qualified)
        if prev is None or now-prev[3] > 4 or sample.region != prev[5] or gray.shape != prev[0].shape:
            self._vh_prev = current
            return
        distance = math.dist((prev[1], prev[2]), (sample.x, sample.y)) * sample.m_per_px
        # 小地图朝向大多数帧读不出（GPT 61：基线只有少数帧有朝向），以前「无朝向」一律算转向，视觉测高几乎从不出数。
        # 无朝向时改看位移方向：本次与上次位移方向差 ≤15° 视为直线。Claude 2026-12-10
        if prev[4] is not None and sample.heading is not None:
            straight = abs(angle_diff(sample.heading, prev[4])) <= 8
        else:
            last = getattr(self, "_vh_dir", None)
            d = math.degrees(math.atan2(sample.y - prev[2], sample.x - prev[1])) if (sample.x, sample.y) != (prev[1], prev[2]) else None
            straight = d is not None and last is not None and abs(angle_diff(d, last)) <= 15
            if d is not None:
                self._vh_dir = d
        usable = prev[6] and qualified and straight and 1 <= distance <= 35*(now-prev[3])
        # 视觉测高缺读诊断（GPT 72：97 次下探里 67 次之前 5–20 秒没有读数）。每分钟汇总一次。Claude
        why = getattr(self, "_vh_why", None)
        if why is None:
            import collections
            why = self._vh_why = collections.Counter()
        if not usable:
            why["未放平" if not leveled else "坐骑未确认" if sample.mounted is not True
                else "正在升降" if {"space","ctrl"} & self._pressed
                else "转向中" if not straight else "位移过小" if distance < 1 else "位移过大"] += 1
        if now - getattr(self, "_vh_why_logged", now) >= 60:
            self.log_info("视觉测高缺读统计（近 1 分钟）：" + "，".join(f"{k} {v}" for k, v in why.most_common()))
            why.clear()
        if not hasattr(self, "_vh_why_logged") or now - self._vh_why_logged >= 60:
            self._vh_why_logged = now
        # 慢速或重复定位时积累基线，不能每帧都把位移重新归零。
        if distance >= 1 or not straight or now-prev[3] >= 2:
            self._vh_prev = current
        if now - getattr(self, "_vh_saved", -math.inf) >= 20 and getattr(self, "_vh_dumps", 0) < 200:
            folder = Path("user_data/visual_height")
            recorder = getattr(self, "_recorder", None)
            stem = uuid4().hex
            try:
                folder.mkdir(parents=True, exist_ok=True)
                for suffix, image in (("a", prev[0]), ("b", gray)):
                    ok, encoded = cv2.imencode(".png", image)
                    if not ok:
                        raise OSError("测高帧编码失败")
                    (folder/f"{stem}_{suffix}.png").write_bytes(encoded.tobytes())
                metadata = dict(distance=distance, usable=bool(usable), leveled=leveled,
                                mounted=sample.mounted, dt=now-prev[3], heading_stable=straight,
                                baseline_qualified=bool(prev[6]), current_qualified=bool(qualified),
                                run=recorder.folder.name if recorder else None,
                                t=now-recorder.start if recorder else None)
                (folder/f"{stem}.json").write_text(json.dumps(metadata), encoding="utf8")
                self._vh_saved = now
                self._vh_dumps = getattr(self, "_vh_dumps", 0) + 1
            except OSError as error:
                self.logger.warning(f"视觉测高帧对写入失败：{error}")
        if not usable:
            return
        try:
            reading = estimate(prev[0], gray, distance, crop_fraction=1.)
        except Exception:
            why["估计异常"] += 1
            return
        if reading is None:
            why["画面无法估计"] += 1
            return
        why["有读数"] += 1
        self._vh_last = (now, reading.meters, reading.confidence)
        if getattr(self, "_owner_replay", False):
            history = getattr(self, "_report_heights", [])
            self._report_heights = [(t, v) for t, v in history if now - t <= 15][-2:]
            self._report_heights.append((now, reading.meters))
            if len(self._report_heights) == 3:
                self._report_height = now, median(v for _, v in self._report_heights)
        flight = getattr(self, "_flight", None)
        gated = "无飞行参照"
        if isinstance(flight, FlightHeight):
            flight.note_visual_height(now, reading.meters)
            gated = flight.record_visual(now, reading.meters, reading.confidence, reading.horizon)
        if self._recorder:
            self._recorder.flight(visual_height=reading.meters, visual_confidence=reading.confidence,
                                  visual_horizon=reading.horizon, visual_gated=gated)
        readings = getattr(self, "_vh_log", [])
        readings.append(reading.meters)
        self._vh_log = readings[-20:]
        if isinstance(flight, FlightHeight):
            ground_time = flight.ground_time
            if getattr(self, "_vh_ground", None) != ground_time:  # 触地后重新累计
                self._vh_ground = ground_time
                self._vh_log = self._vh_log[-1:]
                flight.visual_high = False
            if getattr(self, "_vh_epoch", 0) != flight.visual_epoch:  # 回放起飞/按键/下降后，旧读数作废
                self._vh_epoch = flight.visual_epoch
                self._vh_log = self._vh_log[-1:]
            recent = sorted(self._vh_log[-10:])
            # 先清旧读数再算中位（审查 2026-12-10：顺序反了会在传送起飞后沿用上一段 100 米的旧中位）
            flight.visual_median = recent[len(recent)//2] if len(recent) >= 6 else None
            last3 = sorted(self._vh_log[-3:])
            flight.visual_recent = ((time.monotonic() - getattr(self, "_refresh_paused", 0)), last3[len(last3)//2]) if len(last3) >= 3 else None  # 与导航时钟一致
            ordered = sorted(self._vh_log)
            high = len(ordered) >= 8 and ordered[len(ordered)//2] >= 95
            if high and not flight.visual_high:
                self.log_info(f"视觉测高中位 {ordered[len(ordered)//2]:.0f} 米，偏高，安排提前触地校准")
            flight.visual_high = high
        if now - getattr(self, "_vh_logged", 0) >= 10:
            self._vh_logged = now
            flight = getattr(self, "_flight", None)
            est = f"，估算 {flight.cruise_height:.0f} 米" if flight is not None else ""
            ordered = sorted(self._vh_log)
            self.log_info(f"视觉测高 中位 {ordered[len(ordered)//2]:.0f} 米（{len(ordered)} 个读数）{est}")
            if self._recorder:
                self._recorder.event(f"视觉测高 {ordered[len(ordered)//2]:.0f}{est}")
        return reading.meters

    def _transfer_cuts(self, route, begin=0, keep_stops=False):
        try:
            from src.kibo import susu
            from src.kibo.route import transfer_splits, transfer_timing, travel_speed
            from src.kibo.run_stats import attempts
            from src.kibo.teleport import METERS_PER_PIXEL
            minimum = float(self.config.get("中途传送最少省时(秒)", 20))
            radius = float(self.config.get("传送点距航点(米)", 150))
            if minimum <= 0 or radius <= 0:
                return []
            data = susu.load()
            scale = METERS_PER_PIXEL[route.region]
            if route.region not in self._travel_costs:
                group = [a for a in attempts(Path("user_data/runs")) if a.region == route.region]
                stations = [(p.x,p.y) for p in data.points if p.region == route.region
                            and p.category == "transfer" and p.sub in ("transfer","subTransfer")]
                speed = travel_speed(group, Path("user_data/routes"), stations, scale)
                setup, _ = transfer_timing(Path("logs/ok-script.log"), group)
                self._travel_costs[route.region] = speed, setup
            speed, setup = self._travel_costs[route.region]
            return transfer_splits(route, data, scale, begin=begin, speed=speed, setup_s=setup,
                                  near_m=radius, min_save_s=minimum, keep_stops=keep_stops)
        except (OSError, ValueError, KeyError) as error:
            self.log_info(f"中途传送点计算失败，全程飞行：{error}")
            return []

    def _check_approach(self, route, index, state, detour=None):
        from src.kibo.planner import flight_edge_check, grid_detour
        fix = state()
        for _ in range(6):
            if fix.located and fix.region == route.region and fix.m_per_px:
                break
            self.sleep(.5)
            fix = state()
        if not fix.located or fix.region != route.region or not fix.m_per_px:
            # 中途传送落地后偶尔 3 秒认不出（2026-12-09 北京 15:24 fls 第 21 段整段跳过）：先开关地图、挪几步自救。Claude
            self.log_info("认不出当前位置：开关地图、往前挪几步再试")
            if self._ensure_located(state, first_wait=3., retry_wait=10., required=False):
                fix = state()
        if not fix.located or fix.region != route.region or not fix.m_per_px:
            raise RuntimeError("无法确认当前位置，停止飞往航点")
        point = route.waypoints[index]
        origin, target = (fix.x, fix.y), (point.x, point.y)
        allowed = flight_edge_check(route.region, fix.m_per_px)
        if not allowed(origin, target):
            if detour and allowed(origin, origin) and allowed(target, target):
                bends = grid_detour(origin, target, allowed, max(4, round(14 / fix.m_per_px)))
                if bends:
                    detour(bends)
                    return
            if getattr(route, "actions", None):
                # 主人手飞路线本来就穿过地图标的障碍区；绕不开也照飞，真撞上由受阻退出处理。Claude 2026-12-11
                self.log_info(f"当前位置到第 {index+1} 个航点之间有地图障碍，按主人路线回放照飞")
                return
            raise RuntimeError(f"当前位置到第 {index+1} 个航点之间存在障碍，停止直飞")

    def _walk_with_transfers(self, nav, route, laps, visit, progress, teleported, state,
                             stopped, begin=0, segment=None, keep_stops=False):
        drawn = route.source == "drawn"
        cuts = ([(i-1, i) for i, _ in route.strokes() if i > begin] if drawn
                else self._transfer_cuts(route, begin, keep_stops))
        def walk(start, end, count=1):
            part = replace(route, waypoints=route.waypoints[start:end])
            try:
                self._walk(nav, part, count, visit, lambda n, i: progress(n + lap, i), teleported,
                           segment=segment, start_index=start)
            except TransferRemainder as recovery:
                for remaining_lap in range(lap + recovery.lap, laps):
                    first = recovery.index if remaining_lap == lap + recovery.lap else begin
                    self._transfer_remainder(nav, route, first, visit,
                                             lambda n, i: progress(remaining_lap, i), state, stopped)
                    if stopped():
                        break
                return True

        lap = 0
        if not cuts:
            return walk(begin, len(route.waypoints), laps)
        for lap in range(laps):
            start = begin
            for origin, destination in cuts:
                if walk(start, origin + 1):
                    return
                if stopped():
                    return
                sub = replace(route, waypoints=route.waypoints[destination:])
                if drawn:
                    from src.kibo.route import Waypoint
                    fix = state()
                    if not fix.located or fix.region != route.region:
                        raise RuntimeError("笔画转场前未取得本图定位")
                    gap = replace(route, waypoints=[Waypoint(fix.x, fix.y), sub.waypoints[0]])
                    if not self._transfer_cuts(gap):
                        self._check_approach(route, destination, state)
                        start, teleported = destination, True
                        continue
                try:
                    jumped = self._transfer(sub, state, force=True)
                except LandingUnlocated:
                    raise
                except RuntimeError as error:
                    if self._transfer_failures >= 5:
                        raise
                    self._await_world_after_transfer()
                    self._diagnostic(f"中途传送失败，沿原路线飞行：{error}")
                    jumped = False
                start = destination if jumped else origin + 1
                teleported = True
                if jumped:
                    if getattr(self, "_coverage_break", None):
                        self._coverage_break()
                    self._reset_wall()
                if state().mounted is not True:
                    nav.initial_denial = self._mount() in (MOUNT_DENIED, MOUNT_FAILED)
                elif jumped:
                    nav.initial_denial = False
                    self._level_camera()
                self._finish_transfer_timing(state)
                self._check_approach(route, start, state, detour=lambda bends:
                    self._fly_approach(nav, route, start, bends, visit, lambda: progress(lap, start)))
                if stopped():
                    return
            if walk(start, len(route.waypoints)):
                return
            if stopped():
                return

    def _fly_approach(self, nav, route, index, bends, visit, progress):
        from src.kibo.route import Waypoint
        mount = route.waypoints[index].mount
        approach = replace(route, source="drawn", waypoints=[
            Waypoint(x, y, scan=False, mount=mount) for x, y in bends])
        # 进场转折点不能跳过，否则下一条直线可能穿过刚绕开的障碍。
        self._walk(nav, approach, 1, visit, lambda *_: progress(), True)

    def _transfer_remainder(self, nav, route, start, visit, progress, state, stopped):
        from src.kibo.planner import flight_edge_check
        from src.kibo.teleport import METERS_PER_PIXEL
        scale = METERS_PER_PIXEL[route.region]
        allowed = flight_edge_check(route.region, scale)
        self.log_info("连续受阻，剩余航点改为从附近传送点进场")
        for index in range(start, len(route.waypoints)):
            point = route.waypoints[index]
            if _select_transfer(self, route.region, point, scale, allow_far=False, allowed=allowed)[0] is None:
                self._record_gap(index, "附近没有可达传送点")
                continue
            part = replace(route, waypoints=[point])
            if self._transfer(part, state, force=True) and isinstance(vars(self).get("_flight"), FlightHeight):
                self._flight.retry_transfer = True
            self._coverage_break()
            self._reset_wall()
            nav.initial_denial = state().mounted is not True and self._mount() in (MOUNT_DENIED, MOUNT_FAILED)
            self._finish_transfer_timing(state)
            self._check_approach(route, index, state, detour=lambda bends:
                self._fly_approach(nav, route, index, bends, visit, lambda: progress(0, index)))
            if stopped():
                return
            self._walk(nav, part, 1, visit, progress, True, start_index=index)
            if stopped():
                break

    def _level_camera(self, *, legacy=False, owner=True):
        """悬停下压到硬限位，再精确上抬。地平线仅供记录。"""
        from src.kibo.camera_check import horizon, yaw_offset
        self._camera_leveled = False
        up = int(_flight_settings(self).get(mounts.LEVEL) or 0)
        if up <= 0:
            return
        # ok 的 Config 会补齐新默认值；旧的独立调用者可能没有脉冲配置。
        legacy = legacy or LEVEL_PULSE not in self.config
        pulse = 120 if legacy else int(self.config[LEVEL_PULSE])
        interval = .01 if legacy else float(self.config.get(LEVEL_INTERVAL, 10)) / 1000
        threshold = float(self.config.get(LEVEL_STILL, 1.5))
        if not 1 <= pulse <= 2000 or not math.isfinite(interval) or interval <= 0:
            raise ValueError("放平脉冲须为 1–2000 像素，间隔须为正数")
        if not math.isfinite(threshold) or threshold < 0:
            raise ValueError("放平静止阈值须为非负有限数")
        self._vh_prev = None

        def move(dy):
            self._require_front()
            if self._child is not None:
                self._child.call("move_relative", dx=0, dy=dy)
            else:
                move_mouse_relative(0, dy)
            self.sleep(interval)

        start = time.monotonic()
        resume = self._holding
        down = quiet = 0
        self._hold_forward(False)
        try:
            previous = None if legacy else _level_sides(self.next_frame())
            for index, dy in enumerate(turn_steps(3120, 1, pulse), 1):
                move(dy)
                down += dy
                if not legacy and (index % 10 == 0 or down == 3120):
                    current = _level_sides(self.next_frame())
                    quiet = quiet + 1 if _level_difference(previous, current) < threshold else 0
                    previous = current
                    # 至少压 2000 像素才允许提前停：画面取帧滞后或景物单一时「静止」可能是假的，
                    # 停在半路再抬 1100 会变成仰视、前进时一直爬升。放平点到底部约 1100 像素。Claude
                    if quiet >= 2 and down >= 2000:
                        break
            for dy in turn_steps(-up, 1, 100 if legacy else pulse):
                move(dy)
            self.sleep(.18)
            frame = self.next_frame()
            result = horizon(frame)
            if debug := getattr(self, "_debug", None):
                debug.horizon_frame, debug.horizon = frame, result
            offset = yaw_offset(frame)
            if recorder := getattr(self, "_recorder", None):
                recorder.flight(horizon=result.row, horizon_confidence=result.confidence,
                                camera_check=0, yaw_offset=offset, level_down_px=down,
                                level_limit_detected=quiet >= 2, level_elapsed_s=time.monotonic()-start)
            if offset is not None and abs(offset) > 15:
                self.log_info(f"小地图视野与箭头偏差 {offset:.0f} 度")
            self._camera_leveled = True
            self._owner_pitch_px = 0
            target = ((vars(self).get("_owner_horizon") or OWNER_HORIZON.get(vars(self).get("_owner_region")))
                      if owner and vars(self).get("_owner_replay") else None)
            if target is not None:
                # 只做开环：光流地平线量的是镜头相对飞行方向的角度，坐骑下沉时会偏低，闭环会越压越低（审查 2026-12-10）。
                look = horizon_pitch_px(target)
                self._pitch(look)
                self._owner_pitch_px = look
                self._vh_prev = None
                self.log_info(f"按主人录制的视角低头 {look} 像素")
            return frame
        finally:
            if resume:
                self._hold_forward(True)

    def _level_repeat_test(self, state):
        import cv2
        if int(_flight_settings(self).get(mounts.LEVEL) or 0) <= 0:
            raise ValueError("重复性测试需要正的视角放平像素数")
        self._hold_forward(False)
        origin = state()
        if not origin.located or origin.mounted is not True or not origin.m_per_px:
            raise ValueError("放平重复性测试需要在定位可信时骑乘并原地悬停")
        out = Path("user_data/level_repeat") / datetime.now(BEIJING).strftime("%Y%m%d_%H%M%S_%f")
        out.mkdir(parents=True)
        groups = {"旧参数": [], "新参数": []}
        shape = None
        for index in range(1, 7):
            for name, images in groups.items():
                frame = self._level_camera(legacy=name == "旧参数")
                sample = state()
                if (not sample.located or sample.region != origin.region or sample.mounted is not True
                        or dist((sample.x, sample.y), (origin.x, origin.y))*origin.m_per_px > 3):
                    raise ValueError("骑乘状态或位置已改变，停止放平重复性测试")
                sides = _level_sides(frame)
                if sides is None or (shape is not None and sides.shape != shape):
                    raise ValueError("两侧截图缺失或尺寸改变，停止放平重复性测试")
                shape = sides.shape
                ok, data = cv2.imencode(".png", sides)
                if not ok:
                    raise OSError("两侧截图编码失败")
                (out / f"{name}-{index}.png").write_bytes(data.tobytes())
                images.append(sides)
        for name, images in groups.items():
            difference, shift = _level_repeat_metrics(images)
            edge = "无可测边缘" if shift is None else f"{shift:.2f} 像素"
            self.log_info(f"{name}放平重复性（6 次，15 对）：平均灰度差 {difference:.2f}，水平边缘平均行差 {edge}")
        self.log_info(f"放平重复性测试完成，截图已保存到 {out}")

    def _cruise_camera(self):
        from src.kibo.camera_check import horizon
        if not _flight_settings(self).get(mounts.LEVEL) or not self._holding:
            return
        # 地平线检测在「满屏天空」（镜头仰视）时没有置信度，fls 5 段整段仰视 5 分钟没被纠正（2026-12-08 v3d）。
        # 放平是绝对操作（先压到底再抬固定像素），与坐骑无关：飞行中每 90 秒强制做一次。Claude
        now = time.monotonic()
        last = getattr(self, "_last_full_level", None)
        last = last if isinstance(last, (int, float)) else None
        if last is None:
            self._last_full_level = now
        elif now - last >= 90:
            self._last_full_level = now
            self._level_camera()
            return
        if vars(self).get("_owner_pitch_px"):
            return  # 回放时故意低头（地平线偏上），「俯视就放平」的纠正会反复打断，只保留 90 秒强制放平
        for step in range(3):
            if self._pressed.intersection(("space", "ctrl")):
                return
            frame = self.next_frame()
            result = horizon(frame)
            if debug := getattr(self, "_debug", None):
                debug.horizon_frame, debug.horizon = frame, result
            row = result.row
            dy = 0
            if row is not None and result.confidence >= .65 and not .25 <= row <= .6:  # 下压只在明显上仰时做：误判下压会让坐骑下沉（Claude 留出样本复核 2026-12-08）
                dy = round(max(-100, min(100, (row-.35)*600)))
            if self._recorder:
                self._recorder.flight(horizon=row, horizon_confidence=result.confidence,
                                      cruise_camera_step=step+1, camera_dy=dy)
            if not dy:
                return
            # 判为俯视时不再一点点上抬：误判（夜空纹理）会越抬越高。改做一次绝对放平，最多 45 秒一次。Claude 2026-12-08
            # 「下俯」判定会被坐骑本身挡住画面中间而误报（主人 2026-12-10 截图；坐骑因人而异，不按坐骑外观特判）。
            # 误报的代价只是多一次绝对放平（与坐骑无关、不改变高度），所以保留，只把间隔从 20 秒放宽到 45 秒。Claude
            if dy < 0:
                up = getattr(self, "_last_up_level", None)
                if not isinstance(up, (int, float)) or now - up >= 45:
                    self._last_up_level = now
                    self._last_full_level = now
                    self._level_camera()
                return
            self._require_front()
            if self._child is not None:
                self._child.call("move_relative", dx=0, dy=dy)
            else:
                move_mouse_relative(0, dy)
            self._vh_prev = None
            self.sleep(.18)

    def _tap(self, key, duration, *, forward_only=False):
        self._require_front()
        try:
            if forward_only:
                self._hold_forward(True)
            else:
                self.send_key_down(key)
                if str(key).isdigit():
                    self._last_digit = key, time.monotonic()
            if key in ("space", "ctrl") and getattr(self, "_in_navigation", False) and getattr(self, "_flight_row", None):
                self._recorder.flight(**dict(self._flight_row, w=self._holding,
                    space="space" in self._pressed, ctrl="ctrl" in self._pressed))
            start = time.monotonic()
            self._tap_interrupted = None
            # 子会话输入助手 2 秒无命令会松开所有键：长按时保活。Claude
            child = getattr(self, "_child", None)
            if child is not None and duration > 1.5:
                stop = start + duration
                def keepalive():
                    while time.monotonic() < stop - .3 and key in getattr(self, "_pressed", ()):
                        time.sleep(.5)
                        try:
                            child.call("ping")
                        except Exception:
                            return
                Thread(target=keepalive, daemon=True).start()
            self.sleep(duration)
            end = self._tap_interrupted or time.monotonic()
            elapsed = max(0., end-start)
            flight = getattr(self, "_flight", None)
            if isinstance(flight, FlightHeight) and key in ("space", "ctrl"):
                flight.bound.integrate(elapsed if key == "space" else -elapsed,
                                       flight.up, flight.down, self._holding)
            return elapsed
        finally:
            if forward_only:
                self._hold_forward(False)
            else:
                self.send_key_up(key)

    def _leave_city(self, sample):
        from src.kibo.no_go import exit_target, zones
        if not sample.located or not sample.m_per_px:
            return False
        if vars(self).get("_owner_replay"):
            # 主人骑着飞越城区上空；回放时不先步行出城（人在坐骑上时会朝城外飞 35 秒，绕着航点打转，实跑 2026-12-11）
            return False
        region = sample.region
        key = region, sample.m_per_px
        if getattr(self, "_city_key", None) != key:
            self._city_areas = [area for area in zones(*key) if not area.field_obstacle]
            self._city_key = key
        target = exit_target(self._city_areas, (sample.x, sample.y))
        if target is None:
            return False
        self.log_info("在城区内，先走出城区")
        self._hold_forward(False)
        lost = 0
        try:
            for _ in range(60):
                if not sample.located or sample.region != region or not sample.m_per_px:
                    # 城区建筑多，小地图匹配常短暂丢失（2026-12-09 fls 第 17 段 1.4 秒就整段放弃）。
                    # 停步等最多约 5 秒重新定位；仍不行就不再步行，交给后续上坐骑/传送处理。Claude 2026-12-10
                    lost += 1
                    self._hold_forward(False)
                    if lost > 10:
                        self.log_info("步行出城区时定位丢失超过 5 秒，改为原地上坐骑继续")
                        return False
                    self.sleep(.5)
                    sample = self._state()
                    continue
                lost = 0
                if not any(z.contains((sample.x,sample.y)) for z in self._city_areas):
                    return True
                # 步行时小地图箭头是人物朝向，只有走起来才会转向相机方向；
                # 只转相机不走会原地一直转（2026-12-08 实测转了 3 分钟）。所以一直按前进，每步最多转 30°。
                if sample.heading is not None:
                    diff = angle_diff(bearing(sample.x,sample.y,*target),sample.heading)
                    if abs(diff) > 15:  # 人物转向有滞后，只补一半防止相机越转越多
                        self._pixels(max(-30,min(30,diff * .5))*float(self.config.get(SENSITIVITY)))
                self._hold_forward(True)
                self.sleep(.55)
                sample = self._state()
            raise RuntimeError("步行出城区超时，仍在禁飞区")
        finally:
            self._hold_forward(False)

    def _wheel_requested(self):
        return bool(self.config.get(mounts.BATCH) or self.config.get(mounts.USE, mounts.NONE) != mounts.NONE)

    def _wheel_hud(self):
        mounting = 0
        for i in range(16):
            if i >= 3 and not mounting:
                break
            if i:
                self.sleep(.25)
            frame = self.next_frame()
            if frame is not None:
                boxes = self.ocr(.7, .5, 1., .85, frame=frame) or ()
                hint = mounts.flight_hud("".join(b.name for b in boxes))
                if hint in (None, "上马中"):
                    if boxes and hint is None:
                        self._feedback("hint_unknown", frame)
                    if _foreign_flight_hud(self, frame):
                        return "空中"
                if hint == "上马中":
                    mounting += 1  # 最多再等约 3 秒坐骑出现
                    continue
                if hint:
                    return hint
        if mounting:
            self._feedback("hint_unknown", frame)
        return None

    def _wheel_walk(self, state):
        hint = self._wheel_hud()
        if self._in_combat():
            raise RuntimeError("战斗中不能切换坐骑")
        if hint == "空中":
            # 换坐骑不需要精确触地（主人 2026-12-10）：按住下降键直到提示变成地面/步行，最多 30 秒，
            # 然后按 T 退出骑乘再开轮盘。不依赖定位和水面判断（水面判断曾误报）。Claude
            self._hold_forward(False)
            deadline = time.monotonic() + 30
            try:
                self.send_key_down("ctrl")
                while time.monotonic() < deadline:
                    self.sleep(1.)
                    hint = self._wheel_hud()
                    if hint != "空中" and hint != "上马中":
                        break
            finally:
                self.send_key_up("ctrl")
            self.log_info(f"换坐骑前降落：{hint or '未识别'}")
            if hint == "空中":
                self._tap("t", .08)  # 仍在空中也直接退出骑乘
                self.sleep(2.)
                hint = self._wheel_hud()
        if hint in ("地面", "陆行"):
            self._tap("t", .08)
            self.sleep(.65)
            hint = self._wheel_hud()
        return hint == "步行"

    def _wheel_action(self, wheel, slot, method):
        """仅在本次长按期间的新帧上操作。method=None 时只读当前光锥。"""
        slots, reference = wheel
        self._require_front()
        self._tap_interrupted = None
        timer = None
        try:
            self.send_key_down("t")
            # 主桌面也有松键期限，截帧阻塞或失焦不能一直按住 T。
            deadline = time.monotonic() + WHEEL_HOLD
            timer = Timer(WHEEL_HOLD + .05, self._force_release, args=("t",))
            timer.start()
            self.sleep(.6)
            # 子会话里轮盘约 1.3 秒才展开、1.9 秒头像才稳定（2026-12-10 逐帧实测，原来固定等 1 秒总是认不出）：
            # 轮询到认出目标头像为止。
            for _ in range(20):
                frame = self.next_frame()
                if mounts.matches_wheel(frame, reference, slots, slot):
                    break
                if self._tap_interrupted is not None or time.monotonic() + .3 >= deadline:
                    return False
                self.sleep(.15)
            else:
                return False
            self._require_front()
            if self._tap_interrupted is not None or time.monotonic() >= deadline:
                return False
            if method is None:
                return mounts.highlighted(frame) == slot.direction
            if method == mounts.CLICK:
                self._wheel_click_until = deadline
                return self.click(slot.x, slot.y) is not False and time.monotonic() < deadline
            dx, dy = slot.delta(*frame.shape[1::-1])
            if self._child is not None:
                self._child.call("move_relative", dx=dx, dy=dy)
            else:
                move_mouse_relative(dx, dy)
            self.sleep(.12)
            frame = self.next_frame()
            return (mounts.matches_wheel(frame, reference, slots, slot)
                    and mounts.highlighted(frame) == slot.direction and time.monotonic() < deadline)
        finally:
            self._wheel_click_until = math.inf
            if timer is not None:
                timer.cancel()
                timer.join()
            try:
                self._force_release("t")
            finally:
                self._pressed.discard("t")

    def _switch_mount(self, state, wheel, slot, params, *, trial=False):
        self._hold_forward(False)
        for method in mounts.methods(self.config.get(mounts.METHOD, mounts.AUTO)):
            selected = False
            # 轮盘开着时右侧仍显示步行提示，会被当成「步行」再按 T（反而把轮盘关掉）：先看轮盘是不是已经开着。
            already_open = method == mounts.CLICK and mounts.matches_wheel(self.next_frame(), wheel[1], wheel[0], slot)
            walking = False if already_open else self._wheel_walk(state)
            if not walking and not already_open:
                self.log_info(f"坐骑格「{slot.direction}」（{method}）：未确认步行状态")
            if walking:
                self.log_info(f"选择坐骑格「{slot.direction}」（{method}）")
                selected = self._wheel_action(wheel, slot, method)
                if selected and method == mounts.CLICK:
                    # 子会话实测（2026-12-10）：按住 T 时点头像不生效，松开后轮盘停留打开，这时再点才选中。
                    self.sleep(.35)
                    if mounts.matches_wheel(self.next_frame(), wheel[1], wheel[0], slot):
                        self._require_front()
                        self.click(slot.x, slot.y)
            elif method == mounts.CLICK:
                # 部分轮盘可能松 T 后仍然打开，此时不会有步行 HUD，也不用再长按 T。
                frame = self.next_frame()
                if mounts.matches_wheel(frame, wheel[1], wheel[0], slot):
                    self._require_front()
                    self._wheel_click_until = time.monotonic() + .45
                    try:
                        selected = self.click(slot.x, slot.y) is not False
                    finally:
                        self._wheel_click_until = math.inf
            self.sleep(.55)
            if selected:
                hint = self._wheel_hud()
                if hint == "步行":
                    # 没有自动上马时，先复开确认选中方向。原坐骑的 HUD 同样会显示可飞。
                    if not self._wheel_action(wheel, slot, None):
                        continue
                    self.sleep(.4)
                    hint = self._wheel_hud()
                    if hint is None and mounts.matches_wheel(self.next_frame(), wheel[1], wheel[0], slot):
                        self._require_front()
                        self.send_key("esc")
                        self.sleep(.4)
                        hint = self._wheel_hud()
                    if hint != "步行" or self._in_combat():
                        continue
                    self._tap("space", params[mounts.SUMMON])
                    self.sleep(.8)
                    hint = self._wheel_hud()
                if trial and hint == "陆行":
                    return hint
                if hint in ("地面", "空中"):
                    self._mount_params = params
                    return hint
            self.log_info(f"未确认坐骑格「{slot.direction}」的选择或飞行提示")
        self._feedback("wheel")
        self._close_open_wheel(wheel, slot)
        raise mounts.Unconfirmed(f"坐骑格「{slot.direction}」两次未确认，停止任务")

    def _close_open_wheel(self, wheel, slot):
        """换坐骑失败后轮盘可能停留打开，挡住地图键（实跑：之后每次传送都「未确认地图标题」）。开着就按 Esc 关掉。"""
        for _ in range(2):
            frame = self.next_frame()
            if not (mounts.matches_wheel(frame, wheel[1], wheel[0], slot) or mounts.wheel_open(frame)):
                return
            self._require_front()
            self.send_key("esc")
            self.sleep(.5)
        self.log_info("骑乘轮盘关不掉，请手动关闭后再开跑")

    def _inspect_mount_wheel(self, state):
        if not self._wheel_walk(state):
            raise RuntimeError("未确认步行状态，请收起坐骑并关闭其他界面")
        self._require_front()
        self._tap_interrupted = None
        timer = Timer(WHEEL_HOLD + .7, self._force_release, args=("t",))
        frame, label, previous, stable = None, None, None, 0
        try:
            self.send_key_down("t")
            timer.start()
            self.sleep(.6)
            # 轮盘展开有动画，中心闪光会盖住「编辑轮盘」（2026-12-10 新号实测）。子会话里按下 T 后约 1.3 秒才开始展开、
            # 1.9 秒左右头像才稳定（2026-12-10 逐帧实测）：一直读到徽章和头像跟上一帧一致、并认出「编辑轮盘」为止。Claude
            for attempt in range(16):
                if attempt:
                    self.sleep(.2)
                frame = self.next_frame()
                if self._tap_interrupted is not None or not timer.is_alive():
                    raise RuntimeError("读取轮盘被打断，请重新开跑")
                self._require_front()
                if frame is None or not frame.size:
                    continue
                frame = frame.copy()
                icons = mounts.live_slots(frame)[1]
                same = previous is not None and set(icons) == set(previous) and all(
                    mounts.icon_distance(icons[d], previous[d]) <= .02 for d in icons)
                # 实跑 2026-12-10：展开前两帧都是 0 个头像也算「一样」，中心已显示「点击编辑轮盘」，于是在动画中途
                # 读成「没有飞行坐骑」。要求至少认出一个头像、且连续三帧一致才算展开。Claude
                opened = bool(icons)
                stable = stable + 1 if same and opened else 0
                previous = icons
                # 连续三帧一样才算展开完（只比两帧时曾截在动画中途，只认出 3 个格，「右上」被当成没有飞行坐骑）
                if stable < 2:
                    continue
                boxes = self.ocr(0., 0., 1., 1., frame=frame) or ()
                label = next((b for b in boxes if "编辑轮盘" in "".join(b.name.split())), None)
                if label is not None:
                    break
        finally:
            timer.cancel()
            if timer.ident is not None:
                timer.join()
            self._force_release("t")
            self._pressed.discard("t")
        if frame is None or not frame.size:
            raise RuntimeError("未取得轮盘画面")
        if label is None:
            self._feedback("wheel", frame)
            raise RuntimeError("未确认骑乘轮盘，请检查界面和分辨率")
        slots, icons = mounts.live_slots(frame)
        self._still("wheel", frame)
        reference = mounts.WheelReference.capture(frame, icons, label)
        current = self.next_frame()
        if current is not None and (reference.visible(current) or mounts.wheel_open(current)):
            self._require_front()
            self.send_key("esc")
            self.sleep(.4)
        return slots, reference

    def _mount_trial_site(self, sample):
        from src.kibo.no_go import zones
        from src.kibo.obstacles import regional
        from src.kibo.terrain import STEP
        if not sample.located or not sample.m_per_px or self._in_combat():
            return False
        x,y = sample.x,sample.y
        if any(z.contains((x,y)) for z in zones(sample.region, sample.m_per_px)):
            return False
        labels = flight_zones(sample.region)
        radius = max(1,math.ceil(16 / sample.m_per_px / STEP))
        i,j = int(y//STEP),int(x//STEP)
        if labels is None or min(i,j)<radius or i+radius>=labels.shape[0] or j+radius>=labels.shape[1]:
            return False
        area = labels[i-radius:i+radius+1,j-radius:j+radius+1]
        if labels[i,j] <= 0 or not np.all(area == labels[i,j]):
            return False
        obstacles = regional(sample.region, sample.m_per_px)
        return obstacles is not None and not obstacles.contains((x,y))

    def _auto_mount(self, state, root):
        wheel = self._inspect_mount_wheel(state)
        slots, reference = wheel
        if not any(slot.ground and slot.orange for slot in slots.values()):
            # 同一轮盘有时整格认不出（2026-12-10 H: 实跑：上、右下两格能跑能飞，冷启动后两次只认出右下或一个没认出），
            # 再开一次轮盘复核，合并两次结果。Claude
            self.sleep(.6)
            again, second = self._inspect_mount_wheel(state)
            if sum(s.orange for s in again.values()) > sum(s.orange for s in slots.values()):
                slots, reference = again, second
                wheel = slots, reference
        icons = reference.icons
        saved = mounts.read_params(root)
        ground = {d for d, slot in slots.items() if slot.ground and slot.orange}
        air = {d for d, slot in slots.items() if slot.orange and not slot.ground}
        self.log_info("轮盘里能跑能飞（绿+橙图标）的坐骑格：" + ("、".join(d for d in mounts.DIRECTIONS if d in ground) or "无"))
        if not ground and air:
            # 只能飞的坐骑也能跑（速度读数判断贴地，2026-12-10）；能跑能飞的优先，因为更稳。
            self.log_info("改用只能飞（只有橙色图标）的坐骑格：" + "、".join(d for d in mounts.DIRECTIONS if d in air))
        allowed = ground or air
        if not allowed:
            raise RuntimeError("轮盘里没有飞行坐骑（右上角带橙色图标），请放一只进轮盘")
        for _, direction, key in mounts.profile_order(icons, saved, allowed):
            slot = slots[direction]
            row = saved.get(key, {})
            cfg = mounts.effective(self.config, row)
            if key is None:
                origin = state()
                if not self._mount_trial_site(origin):
                    raise RuntimeError("首次坐骑标定已推迟，请移到已定位、远离建筑和悬崖的非战斗开阔平地")
                if cfg[mounts.LEVEL] < 1:
                    raise ValueError("首次坐骑标定需要正的视角放平像素数")
                if Path("user_data/exp_forward_climb").exists() and vars(self).get("_recorder") is not None:
                    raise RuntimeError("首次坐骑标定已推迟，请先结束前进爬升实验")
                paused = vars(self).get("_refresh_paused")
            try:
                hint = self._switch_mount(state, wheel, slot, cfg, trial=True)
            except mounts.Unconfirmed as error:
                self.log_info(f"{error}，跳过")
                continue
            ability = mounts.CAPABILITIES.get(hint)
            if not ability:
                self.log_info(f"坐骑格「{direction}」试骑后提示 {hint or '未识别'}，跳过")
                continue
            if key is not None:
                if ability != row["能力"]:
                    continue
                self._fly_only = ability == "只能飞"
                if self._fly_only:
                    self._level_camera()
                return False

            def checked_state():
                self.executor.check_enabled()
                self._require_front()
                sample = state()
                reason = None
                if vars(self).get("_tap_interrupted") is not None:
                    reason = "按键被打断"
                elif vars(self).get("_refresh_paused") != paused:
                    reason = "定位刷新状态变化"
                elif not sample.located or sample.region != origin.region:
                    reason = "定位丢失"
                elif dist((origin.x,origin.y),(sample.x,sample.y))*sample.m_per_px > 5:
                    reason = f"偏离起点 {dist((origin.x,origin.y),(sample.x,sample.y))*sample.m_per_px:.0f} 米"
                elif not self._mount_trial_site(sample):
                    reason = "当前位置不适合标定"
                if reason:
                    raise RuntimeError(f"试骑被打断或已离开开阔标定点（{reason}），已丢弃本次参数")
                return sample

            checked_state()
            updates = {"能力":ability, "图标":icons[direction]}
            if ability != "只能跑":
                stamp = datetime.now(BEIJING).strftime("%Y%m%d_%H%M%S_%f")
                try:
                    updates.update(self._collect_mount(checked_state, root, direction, stamp, hint, cfg,
                                                       lambda *args, **kwargs: None, persist=False))
                except mounts.Unconfirmed as error:
                    checked_state()
                    self.log_info(f"坐骑格「{direction}」暂记未知：{error}")
                    continue
                if ability == "只能飞" and updates["贴地验证次数"] < 2:
                    checked_state()
                    self.log_info(f"坐骑格「{direction}」贴地证据不足，暂记未知")
                    continue
            checked_state()
            mounts.save_params(root, mounts.profile_key(icons[direction]), updates)
            if ability != "只能跑":
                self._mount_params = mounts.effective(cfg, updates)
                self._fly_only = ability == "只能飞"
                return False
        raise RuntimeError("轮盘里没有可用的飞行坐骑标定")

    def _replay_routes(self):
        """整图路线是主人手飞录制（带 actions）时返回 True。"""
        from pathlib import Path
        base = Path(__file__).resolve().parents[2]
        for folder in (base / "user_data" / "routes", base / "assets" / "routes" / "full"):
            for f in folder.glob("full-*.json"):
                try:
                    if '"actions"' in f.read_text(encoding="utf-8"):
                        return True
                except OSError:
                    continue
        return False

    def _prepare_mounts(self, state, root=None):
        if not self._wheel_requested():
            return False
        if (self.config.get("路线来源") == MY_REPLAY and not self.config.get(mounts.BATCH)
                and self.config.get(mounts.USE) == mounts.AUTOMATIC):
            # 自动选坐骑会试骑别的坐骑并留在上面；玩家在「使用坐骑格」指定了格子就照常换到那一格
            self.log_info("回放你自己的录制：不换坐骑，沿用你当前骑的那只（请骑录制时的同一只，按键时长才对得上高度；"
                          "也可以在「使用坐骑格」直接指定那一格）", notify=True)
            return False
        if (self.config.get("路线来源") == FULL_MAP and not self.config.get(mounts.BATCH)
                and self._replay_routes()):
            # 只在真的跑整图回放时跳过：自己的路线文件 / 自动规划 / 逐只坐骑标定照常选坐骑（发版前审查 2026-12-11）
            # 主人 2026-12-10：回放他的录制要用他录制时的坐骑（同样按键时长才是同样高度）。
            # 自动选坐骑会试骑轮盘里别的坐骑并留在上面（实跑弗利斯城邦因此换成别的坐骑，撞墙 12 次）。
            self.log_info("整图路线是作者手飞录制的：不换坐骑，沿用你当前骑的那只。"
                          "请骑和录制时相同的蝴蝶飞行坐骑，别的坐骑同样按键时长高度不同，效果未实测", notify=True)
            return False
        if not self.config.get("我已了解键鼠模拟的封号风险"):
            raise RuntimeError("请先勾选键鼠模拟风险确认")
        root = mounts.ROOT if root is None else root
        if not self.config.get(mounts.BATCH) and self.config.get(mounts.USE) == mounts.AUTOMATIC:
            if self.config.get("骑乘方式") == "不骑乘":
                return False
            root.mkdir(parents=True, exist_ok=True)
            try:
                return self._auto_mount(state, root)
            except BaseException as error:
                self._mount_fallback(error, "自动选坐骑")
                return False
        batch = self.config.get(mounts.BATCH)
        if not batch:
            if self.config.get("骑乘方式") == "不骑乘":
                raise ValueError("指定坐骑格时请启用骑乘方式")
            try:
                return self._use_slot(state, root, self.config[mounts.USE])
            except BaseException as error:
                self._mount_fallback(error, f"换到坐骑格「{self.config[mounts.USE]}」")
                return False
        wheel = self._load_or_read_wheel(state, root)
        slots, _ = wheel
        names = (mounts.calibration_slots(slots, self.config.get(mounts.SLOTS, "")) if batch
                 else [self.config[mounts.USE]])
        saved = mounts.read_params(root)
        params = {d: mounts.effective(self.config, saved.get(d, {})) for d in names}
        if any(d not in slots for d in names):
            raise ValueError("使用坐骑格未放入轮盘")
        if any(p[mounts.LEVEL] < 1 for p in params.values()):
            raise ValueError("逐只标定需要正的视角放平像素数")
        if not state().located:
            raise RuntimeError("请在已定位的开阔平地开始逐只标定")
        stamp = datetime.now(BEIJING).strftime("%Y%m%d_%H%M%S_%f")
        failed = []
        with (root / f"calib_{stamp}.jsonl").open("x", encoding="utf-8") as log:
            for direction in names:
                def record(event, **fields):
                    row = dict(time=datetime.now(BEIJING).isoformat(), slot=direction, event=event, **fields)
                    log.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
                    log.flush()
                cfg = params[direction]
                record("开始", params=cfg)
                try:
                    hint = self._switch_mount(state, wheel, slots[direction], cfg)
                    self._collect_mount(state, root, direction, stamp, hint, cfg, record)
                except Exception as error:
                    record("中止", reason=str(error))
                    if type(error).__name__ == "TaskDisabledException" or "战斗" in str(error):
                        raise
                    # 一只坐骑标定失败（如挂在下方的坐骑落地没有提示）不影响其他坐骑。Claude 2026-12-10
                    failed.append(direction)
                    self.log_info(f"坐骑格「{direction}」标定失败，跳过：{error}")
                    continue
        self.log_info(f"已标定 {len(names) - len(failed)} 个坐骑格，结果存于 {root}"
                      + (f"；失败：{'、'.join(failed)}" if failed else ""))
        return True

    def _load_or_read_wheel(self, state, root):
        """开发机有手工记录的 wheel.json；安装版没有，直接按住 T 读当前轮盘（2026-12-10 实测报错）。Claude"""
        if (root / "wheel.json").is_file():
            try:
                return mounts.load_wheel(root)
            except (OSError, ValueError, KeyError) as error:
                self.log_info(f"手工轮盘记录不可用（{error}），改为读取当前轮盘")
        return self._inspect_mount_wheel(state)

    def _use_slot(self, state, root, direction):
        wheel = self._load_or_read_wheel(state, root)
        slots, _ = wheel
        if direction not in slots or not slots[direction].orange:
            raise ValueError(f"轮盘「{direction}」格没有飞行坐骑")
        saved = mounts.read_params(root)
        params = mounts.effective(self.config, saved.get(direction, {}))
        hint = self._switch_mount(state, wheel, slots[direction], params)
        self._fly_only = bool(saved.get(direction, {}).get("只能飞", not slots[direction].ground
                                                          or getattr(self, "_fly_only", False) is True))
        if hint == "空中":
            self._level_camera()
        return False

    def _mount_fallback(self, error, what):
        """选坐骑失败不停跑：松开按键，改用当前坐骑（长按空格召唤，召唤后按提示认出能否落地）。"""
        self._mount_params = None
        self._fly_only = False
        if self._child is not None:
            self._child.call("release_all")
        else:
            for key in tuple(self._pressed):
                self._force_release(key)
        self._pressed.clear()
        self._holding = False
        if not isinstance(error, (RuntimeError, ValueError, OSError, mounts.Unconfirmed)):
            raise error
        self.log_info(f"{what}没成功（{error}），本轮直接用当前坐骑")

    def _wheel_takeoff(self, hint, cfg):
        # 刚换上的坐骑 1–3 秒后提示才稳定（右下格 10:20 实跑：未等到「起飞」提示就放弃）。Claude 2026-12-10
        for _ in range(8):
            if hint in ("空中", "地面"):
                break
            self.sleep(.5)
            hint = self._wheel_hud()
        self.log_info(f"换上坐骑后提示：{hint or '未识别'}")
        # 换坐骑前已落地并下骑；新坐骑一出现就是「空中」提示的，是只能飞的坐骑（贴地也不出现「起飞」）。
        self._fly_only = hint == "空中"
        if hint == "地面":
            for gap in (cfg[mounts.GAP], .25, .4):
                if self._in_combat():
                    raise RuntimeError("战斗中停止坐骑标定")
                self._require_front()
                self.send_key("space", down_time=.06)
                self.sleep(gap)
                self._require_front()
                self.send_key("space", down_time=.06)
                self.sleep(.8)
                hint = self._wheel_hud()
                if hint != "地面":
                    break
        if hint != "空中":
            raise RuntimeError("未看到提升或降低高度提示，停止标定")

    def _collect_mount(self, state, root, direction, stamp, hint, cfg, record, *, persist=True):
        import cv2
        folder = root / direction
        folder.mkdir(exist_ok=True)

        def shot(stage, frame, **fields):
            if frame is None or not frame.size:
                raise RuntimeError(f"「{stage}」截图失败")
            ok, image = cv2.imencode(".png", frame)
            if not ok:
                raise RuntimeError(f"「{stage}」截图编码失败")
            path = folder / f"{stamp}_{stage}.png"
            path.write_bytes(image.tobytes())
            record("截图", stage=stage, file=path.relative_to(root).as_posix(), **fields)

        self._wheel_takeoff(hint, cfg)
        shot("起飞后", self.next_frame())
        shot("放平后", self._level_camera())
        descent = None

        def capture(frame, elapsed, target):
            nonlocal descent
            if descent is None:
                descent = frame.copy(), elapsed, target  # 松开 Ctrl 后才编码写盘

        contacts = 0
        def sample_result(row):
            nonlocal contacts
            record("升降", **row)
            if not persist and hint == "空中" and row.get("result") == "下探已触地":
                if self._wheel_hud() != "空中":
                    raise mounts.Unconfirmed("贴地后的骑乘提示未确认只能飞")
                contacts += 1

        try:
            result = self._calibrate_climb(state, on_frame=capture, on_sample=sample_result)
        finally:
            if descent is not None:
                frame, elapsed, target = descent
                shot("下探中", frame, ctrl_seconds=elapsed, target=target)
        if descent is None or "速度比和偏移" not in result["fits"]:
            raise mounts.Unconfirmed("下探画面或有效触地样本不足，保留原参数")
        fit = result["fits"]["速度比和偏移"]
        # 原地计时只能独立测出速度比。沿用下降米速作为基准，保留其来源供复算。
        calibrated = mounts.effective(cfg, {mounts.UP: cfg[mounts.DOWN] * fit["ratio"]})
        updates = dict(calibrated, calibration=dict(run=stamp, fit=fit, descent_reference=cfg[mounts.DOWN]),
                       只能飞=bool(getattr(self, "_fly_only", False) is True))
        updates["贴地验证次数"] = contacts
        if persist:
            mounts.save_params(root, direction, updates)
        record("完成", params=updates)
        return updates

    def _mount(self):
        mode = self.config.get("骑乘方式")
        if self._in_combat():  # 战斗中上不了坐骑，导航会先步行再试
            self.log_info("战斗中无法上坐骑，先步行")
            return False
        if getattr(self, "_state", None):
            self._leave_city(self._state())
        self._recall_kibo()
        if mode == "长按空格":
            base = float(_flight_settings(self)[mounts.SUMMON])
            self.log_info("长按空格召唤坐骑")
            self._tap("space", base)
            self.sleep(.3)
            if self._cannot_mount_here():
                return self._mount_failed(MOUNT_DENIED)
            self.sleep(.6)
            # 骑乘状态来自定位线程，比画面慢半拍（测试安装 2026-12-10：0.9 秒时还没更新，整段被误判跳过）：最多再等 3 秒。
            for _ in range(6):
                if self._mounted() is True:
                    break
                self.sleep(.5)
            if self._mounted() is not True:
                # 小地图认不出这只坐骑、但右下提示已是飞行中：只能飞的坐骑暂不支持（主人 2026-12-10），
                # 不能当成窄缝反复「下马→召唤」（新号实测无限循环）。连续两次都这样才下结论。Claude
                if self._wheel_hud() == "空中":
                    self._unknown_air = getattr(self, "_unknown_air", 0) + 1
                    if self._unknown_air >= 2:
                        self._unknown_air = 0
                        raise RuntimeError("认不出当前坐骑的骑乘状态（右下提示是飞行中，但定位模块没认出骑乘）："
                                           "请在骑乘轮盘里换一只坐骑再开跑，并把截图反馈给作者")
                return self._mount_failed(MOUNT_FAILED)
            self._unknown_air = 0
            self._mount_fail_streak = 0
            if self._mounted() is True:
                # 刚从地面召唤出来就是「空中」提示 = 只能飞的坐骑（贴地也不出现「起飞」）。
                # 不切换坐骑或自动选择失败时只能靠这里认出来（2026-12-10 新号实测）。Claude
                hint = self._wheel_hud()
                if hint in ("空中", "地面") and (hint == "空中") != (getattr(self, "_fly_only", False) is True):
                    self._fly_only = hint == "空中"
                    self.log_info("当前坐骑只能飞，不会落地" if self._fly_only else "当前坐骑能跑能飞")
                if getattr(self, "_flight", None):
                    self._flight.awaiting_takeoff = False
                    self._flight.height = 0.
                    self._flight.level = self._flight.last_anchor = self._flight.anchor_time = None
                    # 传送/下马后召唤坐骑一定在地面附近（主人 2026-12-08）：算一次触地，重置触地校准计时
                    self._flight.grounded = getattr(self._flight, "grounded", 0) + 1
                    self._flight.ground_time = time.monotonic()
                self._align_mount_camera()
                self._level_camera()
                return True
            return MOUNT_FAILED
        elif mode == "连续跳跃":
            count = max(1, int(self.config.get("连续跳跃次数")))
            self.log_info(f"连续跳跃 {count} 次上空中坐骑")
            for _ in range(count):
                self._tap("space", 0.08)
                self.sleep(float(self.config.get("跳跃间隔(秒)")))
        else:
            return
        self.sleep(0.6)
        if self._mounted() is not True:
            return MOUNT_FAILED
        if getattr(self, "_flight", None):
            self._flight.height = 0.
            self._flight.level = self._flight.last_anchor = self._flight.anchor_time = None
        return True

    MOUNT_FAIL_LIMIT = 5

    def _mount_failed(self, result):
        """连续召唤失败太多次就停跑并说明原因，避免「步行退出→召唤」无限循环。"""
        self._mount_fail_streak = getattr(self, "_mount_fail_streak", 0) + 1
        if self._mount_fail_streak >= self.MOUNT_FAIL_LIMIT:
            self._mount_fail_streak = 0
            raise RuntimeError(f"连续 {self.MOUNT_FAIL_LIMIT} 次召唤坐骑都没成功：请确认「骑乘方式」与游戏设置一致，"
                               "轮盘里装的是能飞的坐骑，再开跑")
        return result

    def _kibo_summoned(self):
        """步行时右下按键提示里有「唤回奇波」= 有奇波跟在身边（主人 2026-12-09）。"""
        try:
            boxes = self.ocr(0.7, 0.5, 1.0, 0.85) or ()
            text = "".join(b.name for b in boxes)
        except Exception:
            return False
        if debug := getattr(self, "_debug", None):
            debug.note_boxes(self.executor._last_frame, self.executor._last_frame_time,
                             hint_boxes(boxes, ("唤回",)))
        return "唤回" in text

    def _landed(self):
        """能跑能飞的坐骑落地后，右下按键提示显示「双击空格起飞」（主人 2026-12-08）。"""
        try:
            boxes = self.ocr(0.7, 0.5, 1.0, 0.85) or ()
            text = "".join(b.name for b in boxes)
        except Exception:
            return None
        if debug := getattr(self, "_debug", None):
            debug.note_boxes(self.executor._last_frame, self.executor._last_frame_time,
                             hint_boxes(boxes, ("起飞", "上升", "下降", "高度", "跳跃", "疾跑", "奔跑")))
        if getattr(self, "_game_lang", None) in game_locale.SERVERS and mounts.flight_hud(text) in (None, "上马中"):
            if text and "_feedback_sessions" in vars(self):
                self._feedback("hint_unknown")
            if _foreign_flight_hud(self, getattr(self.executor, "_last_frame", None)):
                return False
        self._ground_mount_only = False
        if "起飞" in text and not any(word in text for word in ("不能起飞", "无法起飞")):
            return True
        if any(word in text for word in ("提升高度", "降低高度", "上升", "下降")):
            return False
        if "退出骑乘" in text and any(word in text for word in ("跳跃", "奔跑", "疾跑")):
            self._ground_mount_only = True
            return True
        return None

    def _observe_landing(self, book, flight, region, state, teleport=False):
        """停稳后每半秒复核落地和定位；跨层目标使用与飞行相同的判据。"""
        book.interrupt()
        flight.bound.invalidate()
        start = state()
        if not start.located or start.region != region or not start.m_per_px:
            return
        labels = flight_zones(region)
        grid = approved_terrain(region)
        for i in range(4):
            if i:
                self.sleep(.5)
            fix = state()
            if (not fix.located or fix.region != region or not fix.m_per_px
                    or self._holding or not (teleport and fix.mounted is False
                        or fix.mounted is True and self._landed() is True)
                    or dist((start.x, start.y), (fix.x, fix.y)) * fix.m_per_px > 5):
                book.interrupt()
                flight.bound.invalidate()
                return
            now = time.monotonic()
            xy = fix.x, fix.y
            flight.bound.land(now, region, xy, flight_zone(labels, *xy))
            book.observe_bound(now, xy, fix.m_per_px, 0., None, region, grid, labels)
            if self._recorder:
                self._recorder.flight(ground_bound=True, ground_start=i == 0, region=region, x=fix.x, y=fix.y)

    def _takeoff_if_landed(self, sample, now=None, confirmed=False):
        now = time.monotonic() if now is None else now
        if getattr(self, "_fly_only", False) is True:
            return False  # 只能飞的坐骑贴地后仍在空中，不需要起飞
        if (sample.mounted is not True or getattr(self, "_taking_off", False) is True
                or not confirmed and now < getattr(self, "_landed_check", 0)):
            return False
        self._taking_off = True
        resume = False
        retry_immediately = False
        summon_climb = 0.
        try:
            flight = getattr(self, "_flight", None)
            landed = True if confirmed else self._landed()
            if landed is None:
                return False
            transfer = getattr(self, "_transfer_takeoff", False) is True
            self._transfer_takeoff = False
            if landed is False and not getattr(flight, "awaiting_takeoff", False):
                self._landed_tries = 0
                return False
            spot = (getattr(sample, "region", None), getattr(sample, "x", None), getattr(sample, "y", None))
            scale = getattr(sample, "m_per_px", None) or 1.
            if landed:
                if flight is not None:
                    flight.awaiting_takeoff = True
                resume = self._holding
                self._hold_forward(False)
                ground_scan = getattr(self, "_ground_scan", None)
                if ground_scan:
                    ground_scan(sample)
                record = vars(self).get("_takeoff_fail")
                if record is None or not _same_takeoff_spot(spot, record[1:4], scale, TAKEOFF_SPOT_M):
                    record = self._takeoff_fail = [0, *spot, transfer]
                claim = vars(self).pop("_takeoff_claim", None)
                if claim:
                    if now - claim[0] > TAKEOFF_REVERIFY_S:
                        record = self._takeoff_fail = [0, *spot, transfer]
                    elif _same_takeoff_spot(spot, claim[1:], scale, TAKEOFF_SPOT_M):
                        self.log_info("起飞后又落回原地，按跳跃算")
                record[0] += 1
                count = self._landed_tries = record[0]
                summon_at = 2 if record[4] else 3
                if count >= summon_at + 3:
                    if flight is not None:
                        flight.takeoff_blocked = True
                    if None not in spot:
                        vars(self).setdefault("_takeoff_traps", []).append(spot)
                        landing = vars(self).get("_last_landing")
                        point = vars(self).get("_last_transfer")
                        if landing and None not in landing and point and _same_takeoff_spot(spot, landing, scale, TAKEOFF_TRAP_M):
                            vars(self).setdefault("_takeoff_bad", set()).add(point)
                    self._takeoff_fail = None
                    self.log_info("此处无法起飞，换传送点")
                    return False
                if count == summon_at + 1:
                    if flight is not None:
                        flight.takeoff_escape = True
                    retry_immediately = True
                    self.log_info("起飞失败，先退出再起飞")
                    return False
                if getattr(self, "_ground_mount_only", False) is True or count == summon_at:
                    self._last_takeoff_method = "召唤"
                    self._landed_tries = 0
                    self.log_info("地面起飞未成功，重新召唤飞行坐骑")
                    self._align_after_mount = True
                    self.sleep(0.4)
                    self._tap("t", 0.08)
                    self.sleep(1.2)
                    # 贴墙时长按空格召不出飞行坐骑（2026-12-08 实测），先后退离开障碍再长按。
                    self._tap("s", 1.0)
                    self.sleep(0.3)
                    base = float(_flight_settings(self).get(mounts.SUMMON) or 1.0)
                    summon_climb = self._tap("space", base if vars(self).get("_mount_params") else max(1.5, base)) or 0.
                    self.sleep(0.8)
                else:
                    self._last_takeoff_method = "双击"
                    self.log_info("坐骑落地在跑，双击空格起飞")
                    self._require_front()
                    if isinstance(flight, FlightHeight):
                        flight.bound.integrate(1.2, flight.up, flight.down)
                    # 间隔 0.1 秒时第二下还没离地就按了，几乎全失败（2026-12-09：57 次落地 52 次只能重新召唤）
                    self.send_key("space", down_time=.06)
                    time.sleep(_flight_settings(self).get(mounts.GAP, .5))
                    self.send_key("space", down_time=.06)
                    self.sleep(.8)
                    self._transfer_takeoff = transfer
                if self._landed() is not False or self._mounted() is not True:
                    return False
            self._takeoff_claim = (time.monotonic(), *spot)
            self._landed_tries = 0
            if flight is not None:
                flight.awaiting_takeoff = False
                # 召唤飞行坐骑的长按空格本身就在爬升（2026-12-09 原地标定：下降时间 = 爬升时间 + 1.5 秒，正是这次长按）
                # 双击起飞本身会跃起约 1.2 下降秒的高度（2026-12-09 标定偏移 1.19 秒）
                climb = summon_climb if isinstance(summon_climb, (int, float)) and summon_climb else 1.2
                flight.height = max(0., float(climb)) * float(getattr(flight, "up", 8.))
                flight.level = flight.last_anchor = flight.anchor_time = None
                if getattr(self, "_probe_ground_recorded", False) is not True:
                    flight.grounded += 1
                    flight.ground_time = time.monotonic()
                self._probe_ground_recorded = False
            self._transfer_takeoff = False
            if getattr(self, "_align_after_mount", False) is True:
                self._align_mount_camera()
                self._align_after_mount = False
            self._level_camera()
            return True
        finally:
            self._landed_check = 0 if retry_immediately else time.monotonic() + 1.5
            self._taking_off = False
            if resume:
                self._hold_forward(True)

    # 点地下探最大下降量。v7 初版 45 m 在新芽山谷第 8 段连续两次未触地（实际离地常 >80 m，视觉校准后约 70–90 m），
    # 改为 90 m；下探全程保持前进并逐 0.2 s 检查受阻/定位/战斗，未触地不产生锚点。Claude 2026-12-08
    def _touch_probe(self, probe, nav, sample, route, index, book):
        from src.kibo.no_go import zones
        flight = nav.flight
        now = time.monotonic()
        if not getattr(probe, "_limit_set", False):
            probe.limit = max(6, min(10, math.ceil(len(route.waypoints) * .6)))
            probe._limit_set = True
        if self._transfer_pending or not probe.ready(now, flight):
            return False
        if probe_avoided(route.region, sample.x, sample.y, sample.m_per_px):
            return False
        points = route.waypoints[index:]
        if not probe.target_ahead(sample, points, book):
            return False
        areas = zones(route.region, sample.m_per_px)
        frame = self.next_frame()
        if (frame is None or self._loading_screen(frame) or not probe.safe_ahead(sample, areas, points)
                or self._in_combat()):
            return False
        point = points[0]
        if not dist((sample.x, sample.y), (point.x, point.y)):
            return False
        probe.last = time.monotonic()
        probe.attempts += 1
        # GPT 85：固定起探时的地表、原始积分和已发布估算；下探过程会改写积分。
        context = route.region, WATER_PROBE and over_water(route.region, sample.x, sample.y)
        flight.bias_context = context
        raw_initial, initial = flight.height, flight.cruise_height
        visual = flight.recent_median(time.monotonic(), 8, 30)
        origin = sample.x, sample.y
        result, held, sample = KiboRouteTask._descend_probe(self, nav, sample, route.region, point, probe, areas, points)
        if result == "下探到水面":
            flight.bound.invalidate()
            probe.last = -math.inf
            flight.ground_time = time.monotonic()
            flight.grounded += 1
            flight.height = 0.
            flight.floor_pending = _probe_return(flight, held * flight.down)
            flight.floor_xy = origin
            grid = approved_terrain(route.region)
            level = grid.point(sample.x, sample.y)[0] if grid else 255
            flight.record_ground_level(True, level)
            self.log_info(f"下探到水面：层级 {level}，前方升层 {flight.last_rise}，目标 {flight.desired:.0f} 米，"
                          f"估算 {initial:.0f} 米，下降行程 {held * flight.down:.0f} 米，待升 {flight.floor_pending:.0f} 米")
            self._probe_ground_recorded = True
            nav.takeoff_pending = True
        elif result == "下探已触地":
            flight.floor_xy = origin
            flight.floor_pending = _probe_return(flight, max(flight.target, visual or 0.))
            if held:
                lag = float(_flight_settings(self).get("_probe_lag", 1.3))
                truth = max(0., (float(held) - lag) * float(flight.down))
                # GPT 86：可疑计时仍是真实触地事件，保留落地归零和起飞流程。
                if flight.suspect_touch(truth, visual):
                    self.log_info(f"触地实测可疑，不计入：计时 {truth:.0f} 米，起探前视觉 {visual:.0f} 米")
                else:
                    flight.floor_pending = _probe_return(flight, truth + PROBE_RETURN_MARGIN_M)
                    flight.learn_cruise_bias(context, raw_initial, truth)
                    self.log_info(f"触地实测约 {truth:.0f} 米（估算 {initial:.0f} 米）")
                    if summary := vars(self).get("_run_summary"):
                        summary.maps[route.region].touches.append((truth, initial))
            grid = approved_terrain(route.region)
            grid_level = grid.point(sample.x, sample.y)[0] if grid else 255
            self.log_info(f"触地层级 {grid_level}，前方升层 {flight.last_rise}，目标 {flight.desired:.0f} 米，"
                          f"保底 {flight.floor:.0f} 米，待升 {flight.floor_pending:.0f} 米，"
                          f"实测 {truth if held else 0:.0f} 米，估算 {initial:.0f} 米")
            self._last_touch_spot = (route.region, *origin, time.monotonic())
            probe.misses = 0
            probe.last = -math.inf
            flight.ground_time = time.monotonic()
            flight.grounded += 1
            flight.height = 0.
            flight.record_ground_level(True, grid_level)
            self._probe_ground_recorded = True
            self._takeoff_if_landed(sample, confirmed=True)
            nav.takeoff_pending = True
        elif result == "下探未触地":
            probe.misses += 1
            self._hold_forward(False)
            # 没触地说明仍在空中、只是比原来低：不再爬回原高度（实跑 2026-12-10 一直在 150 米来回下探），
            # 只补一小段，后面由前方地形判断决定是否爬升。
            recovery = min(PROBE_MISS_CLIMB_M, held * flight.down) / flight.up
            if recovery > 0:
                nav._climb(recovery, hover=True)
            nav.takeoff_pending = True
        return True

    def _descend_probe(self, nav, sample, region, point=None, probe=None, areas=None, points=None, on_frame=None):
        stationary = point is None
        hover = stationary or PROBE_HOVER
        flight = nav.flight
        origin = sample.x, sample.y
        on_water = WATER_PROBE and over_water(region, *origin)
        if point is not None:
            dx, dy = point.x - sample.x, point.y - sample.y
            length = dist(origin, (point.x, point.y))
        if stationary:
            self.log_info(f"开始标定下探（{'水面' if on_water else '陆地'}）")
        else:
            self.log_info(f"开始按需点地下探（本段第 {probe.attempts} 次{'，水面' if on_water else ''}）")
        result = "下探中止"
        self._probe_hud_ok = None  # 每次下探重新确认
        stall = gauge = None
        if getattr(self, "_fly_only", False) is True:
            from src.kibo.descent_stall import DescentStall
            from src.kibo.speed_gauge import SpeedStop
            stall = DescentStall(static_ok=stationary)
            # 坐骑速度读数归零比画面位移更直接（只能飞坐骑贴地不出「起飞」提示）。Claude 2026-12-10
            gauge = SpeedStop(static_ok=stationary)
        abort_why = ""
        why = ""
        held = 0.
        last_xy = origin
        wall = WallSense() if nav.wall_sample and not hover else None  # 原地下降时不动，撞墙判断会误报
        # 实测（2026-12-08 19:19 截图）：按住前进时按 Ctrl 几乎不下降，11 秒后仍离地几十米。
        # 下探改为松开前进原地垂直下降，结束后再恢复前进。Claude
        self._hold_forward(not hover)
        recorder = getattr(self, "_recorder", None)
        if recorder:
            try:
                recorder.probe_count += 1
                recorder.save_probe_frame(self.next_frame(), recorder.probe_count)
            except Exception:
                pass
        self._require_front()
        released = None
        timer = None
        expired = Event()
        self._tap_interrupted = None

        def release(watchdog=False):
            nonlocal released
            if watchdog:
                expired.set()  # OCR 醒来时，即使系统定时器略早触发，也不能再认作按键期间触地
            if not watchdog and self._game_front():
                try:
                    self.send_key_up("ctrl")
                except Exception:
                    self._force_release("ctrl")
                    raise
            else:
                self._force_release("ctrl")
                self._pressed.discard("ctrl")
            released = time.monotonic()

        def integrate():
            nonlocal held
            end = released if released is not None else time.monotonic()
            if self._tap_interrupted is not None:
                end = min(end, self._tap_interrupted)
            elapsed = max(held, end - pressed)
            flight.integrate(held - elapsed)
            flight.bound.integrate(held - elapsed, flight.up, flight.down, not hover)
            held = elapsed

        pressed = time.monotonic()
        deadline = pressed + (PROBE_MAX_SECONDS if stationary else min(PROBE_MAX_SECONDS, PROBE_DEPTH_M / flight.down))
        moved_at = pressed
        try:
            self._flight_row = None
            debug = getattr(self, "_debug", None)
            if debug:
                debug.probing = True
            self.send_key_down("ctrl")
            # OCR、定位或前台等待可能阻塞，独立计时松键。
            timer = Timer(max(0., deadline - time.monotonic()), release, args=(True,))
            timer.start()
            # 子会话输入助手 2 秒没命令会松开所有键（安全看门狗）；原地下探不转向，必须保活，
            # 否则 Ctrl 只按住 2 秒（2026-12-08 19:53 截图：11 秒悬停高度不变）。Claude
            child = self._child
            if child is not None:
                def keepalive():
                    while released is None and time.monotonic() < deadline:
                        try:
                            child.call("ping")
                        except Exception:
                            return
                        time.sleep(.5)
                Thread(target=keepalive, daemon=True).start()
            check_at = pressed + .2
            prev_thumb = None
            while True:
                self.sleep(max(0., min(check_at, deadline) - time.monotonic()))
                if self._tap_interrupted is not None:
                    break
                if expired.is_set() or time.monotonic() >= deadline:
                    result = "下探到水面" if on_water else "下探未触地"
                    break
                check_at = time.monotonic() + .2
                self._require_front()
                sample = nav.state()
                frame = self.next_frame()
                frame_time = time.monotonic()
                loading = frame is None or self._loading_screen(frame)
                valid = (not loading
                         and sample.located and sample.region == region and sample.m_per_px
                         and sample.m_per_px > 0 and (hover or sample.heading is not None)
                         and sample.mounted is True)  # 原地下降不动，朝向常算不出（20:53 实跑因此中止）
                if (not valid and not loading and sample.located and getattr(sample, "mounted", None) is not True
                        and sample.region == region and sample.m_per_px and (hover or sample.heading is not None)):
                    # 「挂在下方」的坐骑技能栏不同，骑乘识别可能报 False；本次下探看一次右侧飞行提示文字确认。Claude 2026-12-10
                    if getattr(self, "_probe_hud_ok", None) is None:
                        self._probe_hud_ok = self._wheel_hud() in ("空中", "地面")
                    valid = self._probe_hud_ok
                if not valid:
                    why = ("画面" if loading else
                           "未定位" if not sample.located or sample.region != region or not sample.m_per_px else
                           "无朝向" if sample.heading is None and not hover else f"骑乘={sample.mounted}")
                if valid and stationary:
                    valid = dist(origin, (sample.x, sample.y)) * sample.m_per_px <= 5 and not self._in_combat()
                    why = "" if valid else "偏离标定点或战斗"
                elif valid:
                    x, y = sample.x - origin[0], sample.y - origin[1]
                    along = max(0., (x*dx + y*dy) / length)
                    off = dist((x, y), (along*dx/length, along*dy/length)) * sample.m_per_px
                    # 悬停下探靠惯性滑过航点不要紧，只看是否偏离航线（20:11 实跑 0.9 秒就因过点中止）
                    why = ("过点" if along >= length and not hover else f"偏离 {off:.0f} 米" if off > 40 else
                           # 悬停不前进，前方禁飞区只在开始下探前查一次（20:51 实跑原地下降 1.1 秒就因此中止）
                           "前方禁飞" if not hover and not probe.safe_ahead(sample, areas, points) else
                           "战斗" if self._in_combat() else "")
                    valid = not why
                if valid and wall:
                    valid = wall.update(thumbnail(frame), time.monotonic(), sample.x, sample.y,
                                        sample.m_per_px, sample.heading) is not True
                    why = "" if valid else "撞墙"
                landed = None
                visual = None
                # 记录画面变化量：水面下探按满时长后，用来核对坐骑是否已停住（停住时画面几乎不变）
                change = None
                if frame is not None and not loading:
                    try:
                        thumb = thumbnail(frame).astype(np.int16)
                        if prev_thumb is not None:
                            change = float(np.abs(thumb - prev_thumb).mean())
                        prev_thumb = thumb
                    except Exception:
                        prev_thumb = None
                if valid and time.monotonic() < deadline and self._tap_interrupted is None:
                    if not hover:
                        turn = cruise_turn(angle_diff(bearing(sample.x, sample.y, point.x, point.y), sample.heading))
                        if turn:
                            nav.turn(turn)
                    landed = self._landed()
                    if gauge is not None and landed is not True and gauge.update(frame, time.monotonic()):
                        landed = True  # 只能飞的坐骑：按住下降键时速度读数归零 = 贴地
                        self.log_info("速度读数归零，判定已贴地（只能飞的坐骑）")
                    if stall is not None and landed is not True and stall.update(frame, time.monotonic()):
                        landed = True  # 只能飞的坐骑：画面两侧背景停止下移 = 贴地
                        self.log_info("画面停止下降，判定已贴地（只能飞的坐骑）")
                    if on_frame is not None and landed is False and not expired.is_set():
                        on_frame(frame, frame_time - pressed)
                        on_frame = None
                    if not stationary and time.monotonic() < deadline:
                        visual = self._visual_height_tick(sample)
                integrate()
                if self._recorder:
                    self._recorder.flight(probe=True, x=getattr(sample, "x", None), y=getattr(sample, "y", None),
                                          height=flight.cruise_height, height_integral=flight.height,
                                          ctrl=True, landed=landed, frame_change=change,
                                          **({"visual_height": visual} if visual is not None else {}))
                if self._tap_interrupted is not None:
                    break
                if expired.is_set() or time.monotonic() >= deadline:
                    result = "下探到水面" if on_water else "下探未触地"
                    break
                if not valid:
                    flight.bound.invalidate()
                    abort_why = why
                    break
                if landed is True:
                    result = "下探已触地"
                    break
                if hover:
                    pass
                elif dist(last_xy, (sample.x, sample.y)) * sample.m_per_px >= 1.5:
                    last_xy = sample.x, sample.y
                    moved_at = time.monotonic()
                elif time.monotonic() - moved_at >= 1.2:
                    break
        finally:
            if debug:
                debug.probing = False
            if timer is not None:
                timer.cancel()
                timer.join()
            if released is None:
                release()
            integrate()
            if result != "下探已触地":
                flight.bound.invalidate()
            if hover and not stationary and result not in ("下探已触地", "下探到水面", "下探未触地"):
                self._hold_forward(True)
            if self._recorder:
                self._recorder.flight(probe=True, probe_result=result, ctrl=False, height=flight.cruise_height,
                                      height_integral=flight.height, held_seconds=held)
            self.log_info(f"{result}{f'（{abort_why}）' if abort_why else ''}，按住下降键 {held:.1f} 秒")
            if stall is not None:
                self.log_info("贴地检测位移序列 " + " ".join(f"{t}:{d}" for t, d in stall.trace[-60:]))
            if gauge is not None:
                self.log_info("速度读数位数序列 " + " ".join(f"{t}:{d}" for t, d in gauge.trace[-60:]))
        return result, held, sample

    def _calibration_takeoff(self, state, sample):
        if getattr(self, "_fly_only", False) is True:
            return
        self._ground_mount_only = False
        self._takeoff_fail = self._takeoff_claim = None
        self._landed_tries = 0
        for _ in range(3):
            if self._takeoff_if_landed(sample, confirmed=True):
                return
            self.sleep(1.)
            if self._landed() is False and self._mounted() is True:
                self._landed_tries = 0
                return
            sample = state()
        raise RuntimeError("未确认起飞成功，停止标定")

    def _calibrate_climb(self, state, paired=False, *, on_frame=None, on_sample=None):
        sample = state()
        # 技能栏键帽识别对「挂在下方」的坐骑（技能栏只有 Space/Shift）认不出骑乘，改看右侧按键提示文字。Claude 2026-12-10
        mounted = sample.mounted is True or self._wheel_hud() in ("空中", "地面")
        if not sample.located or not mounted or not sample.m_per_px:
            raise RuntimeError("高度标定需要在已定位的位置骑上飞行坐骑")
        region = sample.region
        origin = sample.x, sample.y
        cfg = _flight_settings(self)
        nav = SimpleNamespace(state=state, flight=FlightHeight(up=cfg.get(mounts.UP, 8.),
                                                               down=cfg.get(mounts.DOWN, 8.)), wall_sample=None)
        self._hold_forward(False)
        if self._in_combat():
            raise RuntimeError("战斗中不能开始高度标定")
        if paired:
            return self._climb_pair(nav, sample)
        rows = []
        path = Path("user_data/climb_calib.json")

        def descend(current, target):
            capture = (lambda frame, t: on_frame(frame, t, target)) if on_frame else None
            return self._descend_probe(nav, current, region, on_frame=capture)

        if (Path("user_data/exp_flyonly_descent").exists() and getattr(self, "_recorder", None) is not None
                and self._landed() is not True):
            self._record_descent_frames(sample)
        try:
            if self._landed() is True:
                surface = "下探已触地"
            else:
                surface, held, sample = descend(sample, 0)
                if on_sample:
                    on_sample(dict(target=0, held_seconds=held, result=surface, region=region))
            for duration in (2, 4, 6, 8):
                if surface not in ("下探已触地", "下探到水面") or (on_sample and surface != "下探已触地"):
                    raise RuntimeError("未确认标定起点，停止标定")
                if self._in_combat():
                    raise RuntimeError("战斗中停止标定")
                if surface == "下探已触地":
                    if on_sample is None or getattr(self, "_fly_only", False) is True:
                        self._calibration_takeoff(state, sample)
                    else:
                        hint = self._wheel_hud()
                        if hint != "地面":
                            raise RuntimeError("未复核到触地后的起飞提示，停止标定")
                        self._wheel_takeoff(hint, cfg)
                elapsed = self._tap("space", duration)
                if self._tap_interrupted is not None:
                    raise RuntimeError("爬升按键被中断，停止标定")
                result, held, sample = descend(sample, duration)
                same_spot = (sample.located and sample.region == region and sample.m_per_px
                             and dist(origin, (sample.x, sample.y))*sample.m_per_px <= 5)
                rows.append(dict(same_spot=bool(same_spot), target=duration, climb_seconds=elapsed, held_seconds=held,
                                 start=surface, result=result))
                if on_sample:
                    on_sample(rows[-1])
                self.log_info(f"高度标定：空格 {elapsed:.2f} 秒，下降 {held:.2f} 秒，{result}")
                if result != surface or not same_spot:
                    raise RuntimeError("标定中止：触地结果或位置不一致")
                surface = result
            if Path("user_data/exp_forward_climb").exists() and getattr(self, "_recorder", None) is not None:
                # 开发实验（Claude 2026-12-10）：跑图中下探实测比估算高约 30–45 米，怀疑前进中爬升更快或前飞自身爬高。
                # 比较：前进中按空格 5 秒 / 原地按空格 5 秒后前飞 15 秒，再原地下探计时。只按键+截屏。
                # 平地往返四组（GPT/Gemini 建议）：去程 T 秒做指定动作、掉头 180°、只按 W 飞回 T 秒（W 组同样往返），
                # 回到起点附近再下探，抵消地势。空等/原地 Space 组不移动。比较下探秒数即可分离各效应。
                T = 4.
                sens = float(self.config.get(SENSITIVITY))
                for mode in ("空等", "原地Space", "W往返", "W+Space去W回", "W往返", "W+Space去W回", "空等", "原地Space"):
                    if surface != "下探已触地" or self._in_combat():
                        break
                    if on_sample is None or getattr(self, "_fly_only", False) is True:
                        self._calibration_takeoff(state, sample)
                    else:
                        self._wheel_takeoff(self._wheel_hud(), cfg)
                    self.sleep(1.)
                    start_xy = state()
                    elapsed = 0.
                    if mode == "空等":
                        self.sleep(T)
                    elif mode == "原地Space":
                        elapsed = self._tap("space", T)
                    else:
                        self._hold_forward(True)
                        if mode.startswith("W+Space"):
                            elapsed = self._tap("space", T)
                        else:
                            self.sleep(T)
                        self._hold_forward(False)
                        self.sleep(.6)
                        self._pixels(180 * sens)
                        self.sleep(.4)
                        self._hold_forward(True)
                        self.sleep(T)
                        self._hold_forward(False)
                    self.sleep(1.5)
                    # 位置已变，不能用标定下探（要求原地）；直接按住 Ctrl 到出现「起飞」提示计时。
                    held, result = None, "下探未触地"
                    start = time.monotonic()
                    try:
                        self.send_key_down("ctrl")
                        while time.monotonic() - start < 30:
                            if self._landed() is True:
                                held, result = time.monotonic() - start, "下探已触地"
                                break
                            self.sleep(.1)
                    finally:
                        self.send_key_up("ctrl")
                    held = held if held is not None else time.monotonic() - start
                    sample = state()
                    back = (dist((start_xy.x, start_xy.y), (sample.x, sample.y)) * sample.m_per_px
                            if start_xy.located and sample.located and sample.m_per_px else None)
                    rows.append(dict(same_spot=False, target=T, climb_seconds=elapsed, held_seconds=held,
                                     start=surface, result=result, mode=mode, return_error_m=back))
                    self.log_info(f"往返实验 {mode}：下降 {held:.2f} 秒，{result}，离起点 {back if back is None else round(back)} 米")
                    self.log_info(f"爬升实验 {mode}：空格 {elapsed:.2f} 秒，下降 {held:.2f} 秒，{result}")
                    surface = result
        finally:
            pairs = [(r["climb_seconds"], r["held_seconds"]) for r in rows
                     if r["same_spot"] and r["start"] == r["result"] == "下探已触地"]
            fits = fit_climb(pairs) if pairs else {}
            if on_sample is None:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(dict(samples=rows, fits=fits), ensure_ascii=False, indent=2),
                               encoding="utf-8")
                tmp.replace(path)
            model = fits.get("速度比和偏移")
            if model:
                self.log_info(f"高度标定升降速度比 {model['ratio']:.3f}，等效偏移 "
                              f"{model['offset_seconds']:.2f} 下降秒（包含触地检测延迟）")
            else:
                self.log_info("高度标定缺少不同爬升时长的有效触地样本，无法估计速度比和偏移")
        return dict(samples=rows, fits=fits)

    def _record_descent_frames(self, sample):
        """开发实验（Claude 2026-12-10）：只能飞的坐骑贴地时提示不变，需要从画面判断「停止下降」。
        爬升 4 秒后按住 Ctrl 14 秒，约每 0.1 秒存一帧（半分辨率）到 user_data/mounts/descent/<时间>/，供离线分析。只按键+截屏。"""
        import cv2
        from datetime import datetime
        from src.kibo.records import BEIJING
        folder = Path("user_data/mounts/descent") / datetime.now(BEIJING).strftime("%Y%m%d_%H%M%S")
        folder.mkdir(parents=True, exist_ok=True)
        self._tap("space", 4)
        self.sleep(.8)
        start = time.monotonic()
        index = 0
        try:
            self.send_key_down("ctrl")
            while time.monotonic() - start < 14:
                frame = self.next_frame()
                if frame is not None:
                    small = cv2.resize(frame, (frame.shape[1] // 2, frame.shape[0] // 2))
                    cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tofile(
                        str(folder / f"{index:04d}_{time.monotonic() - start:06.2f}.jpg"))
                    index += 1
                self.sleep(.08)
        finally:
            self.send_key_up("ctrl")
        self.log_info(f"贴地实验：存了 {index} 帧到 {folder}")

    def _pitch(self, dy):
        """镜头俯仰相对移动，分 100 像素小步（一次太大游戏会丢弃）。正数=低头。"""
        for step in turn_steps(int(dy), 1, 100):
            self._require_front()
            if self._child is not None:
                self._child.call("move_relative", dx=0, dy=step)
            else:
                move_mouse_relative(0, step)
            self.sleep(.01)

    def _look_down_test(self, state):
        """悬停低头测高实验（单目深度离线评估用，2026-12-09 主人同意）：
        落地→起飞→悬停按空格 N 秒→截平视帧→低头 LOOK 像素→等 .8 秒截 3 帧→再悬停 2 秒截 1 帧（看低头是否掉高）
        →放平→悬停下探计时（真值）。另做不低头的对照组，比较下探秒数判断低头是否改变高度。只截屏和按键。Claude"""
        import cv2
        sample = state()
        if not sample.located or sample.mounted is not True or not sample.m_per_px:
            raise RuntimeError("低头测高需要在已定位的位置骑上飞行坐骑")
        region = sample.region
        origin = sample.x, sample.y
        nav = SimpleNamespace(state=state, flight=FlightHeight(), wall_sample=None)
        self._hold_forward(False)
        out = Path("user_data/look_down") / datetime.now().strftime("%Y%m%d_%H%M%S")
        out.mkdir(parents=True, exist_ok=True)
        rows = []

        def save(name):
            frame = self.next_frame()
            if frame is not None:
                cv2.imwrite(str(out / f"{name}.jpg"), frame)
            return name

        def land():
            result, held, s = self._descend_probe(nav, state(), region)
            return result, held, s

        try:
            if self._landed() is not True:
                result, _, _ = land()
                if result != "下探已触地":
                    raise RuntimeError(f"低头测高需要开阔平地，本次{result}")
            plan = [(2, 700), (4, 700), (4, 0), (6, 700), (8, 700), (8, 0), (3, 500), (6, 900), (10, 700)]
            for i, (climb, look) in enumerate(plan):
                if self._in_combat():
                    raise RuntimeError("战斗中停止实验")
                s = state()
                if s.located and s.region == region and s.m_per_px and dist(origin, (s.x, s.y))*s.m_per_px > 40:
                    raise RuntimeError("偏离实验起点超过 40 米，停止")
                for attempt in range(3):
                    try:
                        self._calibration_takeoff(state, state())
                        break
                    except RuntimeError:
                        if attempt == 2:
                            raise
                        # 起飞失败多是贴着树或墙：往前跑 1.5 秒换个开阔处再试。Claude
                        self.log_info("低头测高：起飞未成功，往前挪一点再试")
                        self._tap(self.config.get("前进键"), 1.5, forward_only=True)
                        self.sleep(.5)
                self._level_camera()
                climbed = self._tap("space", climb)
                if self._tap_interrupted is not None:
                    raise RuntimeError("爬升按键被中断")
                self.sleep(.8)
                tag = f"{i:02d}_c{climb}_l{look}"
                frames = [save(tag + "_level")]
                if look:
                    self._pitch(look)
                    self.sleep(.8)
                    for k in range(3):
                        frames.append(save(f"{tag}_down{k}"))
                        self.sleep(.25)
                    self.sleep(2.)
                    frames.append(save(tag + "_down_late"))
                    self._level_camera()
                else:
                    self.sleep(3.)
                result, held, s = land()
                rows.append(dict(i=i, climb_target=climb, climb_seconds=climbed, look_px=look,
                                 held_seconds=held, result=result, frames=frames,
                                 xy=[s.x, s.y] if s.located else None))
                self.log_info(f"低头测高 {tag}：空格 {climbed:.2f} 秒，下探 {held:.2f} 秒，{result}")
                if result != "下探已触地":
                    raise RuntimeError(f"低头测高需要陆地触地，本次{result}")
        finally:
            (out / "samples.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
            self.log_info(f"低头测高实验结束：{len(rows)} 组，保存在 {out}")

    def _climb_pair(self, nav, sample):
        region = sample.region
        origin = sample.x, sample.y
        rows = []
        heading = reference_end = takeoff = None
        sensitivity = float(self.config.get(SENSITIVITY))
        if not 0 < sensitivity <= 1000:
            raise ValueError("前进爬升对照需要有效的转向灵敏度")

        def fix():
            s = nav.state()
            if (not s.located or s.region != region or not s.m_per_px or s.mounted is not True
                    or self._in_combat()):
                raise RuntimeError("定位、坐骑或战斗状态变化，停止对照")
            return s

        def settle():
            a = fix()
            for _ in range(5):
                self.sleep(.5)
                b = fix()
                if dist((a.x, a.y), (b.x, b.y)) * b.m_per_px <= 1:
                    return b
                a = b
            raise RuntimeError("前进松键后未停稳，停止对照")

        def land():
            result, elapsed, end = self._descend_probe(nav, settle(), region)
            if result != "下探已触地":
                raise RuntimeError(f"对照需要开阔平地，本次{result}")
            return elapsed, end

        def hold(key, seconds, forward_only=False):
            elapsed = self._tap(key, seconds, forward_only=forward_only)
            if self._tap_interrupted is not None or abs(elapsed - seconds) > .3:
                raise RuntimeError("对照按键中断或超时")
            return elapsed

        def blocked():
            raise RuntimeError("返回实验起点时受阻")

        def fly_back(target):
            # 导航可能数次启停；只累计实际持键区间，避免将停稳、转身和定位等待算作漂移。
            seconds = 0.

            def forward(on):
                nonlocal seconds
                if not on and self._holding:
                    seconds += time.monotonic() - self._forward_since
                self._hold_forward(on)

            back = Navigator(fix, lambda deg: self._pixels(deg*sensitivity), forward,
                             blocked, self.sleep, time.monotonic, self.log_info, tick=.35,
                             arrive_m=5, avoidance=False,
                             on_tick=(lambda _: self._child.call("ping")) if self._child else None)
            back.walk(Route("返回爬升对照起点", region, [Waypoint(*target)]), teleported=True)
            if self._tap_interrupted is not None:
                raise RuntimeError("对照返程按键中断")
            return seconds

        try:
            if self._landed() is not True:
                land()
            pair = 0
            for name in ("悬停基线", "往返4", "甲", "乙", "往返8", "甲", "乙",
                         "往返4", "甲", "乙", "往返8", "前进下降"):
                if name == "甲":
                    pair += 1
                start = fix()
                if dist(origin, (start.x, start.y)) * start.m_per_px > 15:
                    self._calibration_takeoff(fix, start)
                    fly_back(origin)
                    _, start = land()
                    if dist(origin, (start.x, start.y)) * start.m_per_px > 15:
                        raise RuntimeError("飞回后仍偏离起点超过 15 米")
                self._calibration_takeoff(fix, start)
                if takeoff is None:
                    takeoff = self._last_takeoff_method
                if self._last_takeoff_method != takeoff:
                    raise RuntimeError("起飞方式变化，停止对照")
                self._align_mount_camera()
                start = settle()
                xy = start.x, start.y
                if dist(origin, xy) * start.m_per_px > 15 or start.heading is None:
                    raise RuntimeError("起点偏离或朝向未知，停止对照")
                if heading is None:
                    heading = start.heading
                self._pixels(angle_diff(heading, start.heading) * sensitivity)
                self.sleep(.3)
                climb_seconds = 0.
                if name == "乙":
                    self.sleep(5.)
                else:
                    climb_seconds = hold("space", 5.)
                fix()
                forward_seconds = 0.
                reason = ""
                trip = {}
                if name == "甲":
                    forward_seconds = hold(self.config.get("前进键"), 5., True)
                elif name in ("往返4", "往返8"):
                    outbound = hold(self.config.get("前进键"), 4. if name == "往返4" else 8., True)
                    turn = settle()
                    turn_xy = turn.x, turn.y
                    inbound = 0.
                    if dist(xy, turn_xy)*turn.m_per_px <= 5:
                        reason = "去程未飞离返航到点半径"
                    else:
                        if turn.heading is None:
                            raise RuntimeError("折返点朝向未知，停止对照")
                        self._align_mount_camera()
                        self._pixels(angle_diff(bearing(*turn_xy, *xy), turn.heading)*sensitivity)
                        self.sleep(.3)
                        inbound = fly_back(xy)
                        stopped = settle()
                        if dist(xy, (stopped.x, stopped.y))*stopped.m_per_px > 15:
                            raise RuntimeError("往返停稳后偏离本次起点超过 15 米")
                        if inbound <= 0:
                            reason = "返程未测得前进时长"
                    forward_seconds = outbound + inbound
                    trip = dict(turn=turn_xy, outbound_seconds=outbound, return_seconds=inbound)
                elif name in ("乙", "前进下降"):
                    seconds = 5. if name == "乙" else 4.
                    try:
                        self._hold_forward(True)
                        elapsed = hold("space" if name == "乙" else "ctrl", seconds)
                        if name == "乙":
                            climb_seconds = elapsed
                        forward_seconds = time.monotonic() - self._forward_since
                    finally:
                        self._hold_forward(False)
                    if abs(forward_seconds - seconds) > .3:
                        raise RuntimeError("前进与升降按键时长不匹配，停止对照")
                held, end = land()
                end_xy = end.x, end.y
                if name in ("甲", "乙", "前进下降"):
                    # 乙边飞边爬，水平路程较短；只需可辨认的前进方向，不要求到达甲的终点。
                    if xy == end_xy or abs(angle_diff(bearing(*xy, *end_xy), heading)) > 15:
                        reason = "未测得前进方向或实飞方向偏离"
                    elif name != "乙" and dist(xy, end_xy)*end.m_per_px < 5:
                        reason = "前进距离不足"
                if name == "甲" and not reason:
                    if reference_end is None:
                        reference_end = end_xy
                    if dist(reference_end, end_xy) * end.m_per_px > 15:
                        reason = "甲组重复终点偏离超过 15 米"
                if trip and dist(xy, end_xy)*end.m_per_px > 15:
                    reason = "往返落点偏离本次起点超过 15 米"
                row = dict(trial=name, start=xy, end=end_xy, heading=heading, takeoff=takeoff,
                           climb_seconds=climb_seconds, forward_seconds=forward_seconds,
                           held_seconds=held, valid=not reason, **trip)
                if name in ("甲", "乙"):
                    row["pair"] = pair
                if reason:
                    row["skip_reason"] = reason
                rows.append(row)
                self.log_info(f"前进爬升对照 {name}：前进 {forward_seconds:.2f} 秒，下探 {held:.2f} 秒"
                              + (f"，跳过本组：{reason}" if reason else ""))
        finally:
            self._hold_forward(False)
            fits = fit_climb_pair(rows)
            path = Path("user_data/climb_pair.json")
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(dict(region=region, samples=rows, fits=fits), ensure_ascii=False,
                                      indent=2), encoding="utf8")
            tmp.replace(path)

            def fmt(value):
                return f"{value:.3f}" if isinstance(value, (int, float)) else value

            differences = "、".join(fmt(v) for v in fits["differences"]) or "不足"
            significance = {True: "显著", False: "不显著"}.get(fits["significant"], "不足")
            self.log_info(f"前进爬升对照汇总：已测 {len(rows)} 组，跳过 {sum(not r['valid'] for r in rows)} 组，"
                          f"有效甲乙 {len(fits['differences'])} 对，乙−甲 {differences} 秒，"
                          f"配对标准差 {fmt(fits['paired_sd'])} 秒（95% 检验：{significance}），"
                          f"漂移 {fmt(fits['drift_per_forward_second'])} "
                          f"± {fmt(fits['drift_per_forward_second_sd'])} 下降秒/前飞秒，"
                          f"截距 {fmt(fits['drift_intercept_seconds'])} 秒，"
                          f"前进爬升倍率 {fmt(fits['k_forward'])}，前进下降与预期相差 "
                          f"{fmt(fits['ctrl_remaining_difference'])} 秒（{fits['ctrl_comparison']}）")

    def _align_mount_camera(self):
        from src.kibo.camera_check import yaw_offset
        previous = None
        for _ in range(4):
            offset = yaw_offset(self.next_frame(), filled=True)
            if offset is None or abs(offset) < 15:
                break
            if previous is not None and abs(offset) >= previous - 5:
                break
            previous = abs(offset)
            self._pixels(-max(-50., min(50., offset))*float(self.config.get(SENSITIVITY)))
            self.sleep(.2)

    def _route_notice(self, sample=None):
        now = time.monotonic()
        if now < self._notice_due:
            return
        self._notice_due = now + 1.
        boxes = self.ocr(.16, .07, .85, .55) or ()
        text = "".join("".join(b.name.split()) for b in boxes)
        refused = "当前无法切换角色" in text
        if refused and not self._switch_refused:
            self._switch_count += 1
        if sample is not None and getattr(self, "_owner_replay", False):
            if refused and not self._switch_refused:
                keys = sorted(self._pressed | ({"w"} if self._holding else set()))
                previous = self._last_digit
                last = f"{previous[0]}，间隔 {now-previous[1]:.2f} 秒" if previous else "无"
                self.log_info(f"切换角色被拒：位置 {sample.region} ({sample.x}, {sample.y})，按住 {keys}，上次数字键 {last}")
            if self._pending_scan is not None:
                service, position = self._pending_scan
                if not refused:
                    service.record_scan(position)
                self._pending_scan = None
        self._switch_refused = refused
        if re.search(r"(饱腹|食物|饲料|口粮).{0,9}(不足|耗尽|用完|为零|为0|已空)|没有.{0,5}(食物|饲料|口粮)|饱腹值[:：]?0(?![0-9])", text):
            self.info_set("跑图状态", "坐骑食物或饱腹不足，已暂停")
            self.log_info("坐骑食物或饱腹不足，已暂停跑图", notify=True)
            raise LaunchPaused("坐骑饱腹不足")
        fed = "吃掉" in text and "恢复" in text and "饱腹" in text
        if fed and not self._fed_notice:
            self.log_info("坐骑已食用背包食物并恢复饱腹值")
        if text and not (fed or refused):
            self._feedback("toast")
        self._fed_notice = fed

    def _recall_kibo(self):
        """上坐骑前把跟随的奇波召回：飞行时它会挡镜头、挡画面识别。最多试两次。"""
        for _ in range(2):
            if not self._kibo_summoned():
                return
            self.log_info("身边有跟随的奇波，按 Z 召回")
            self._tap("z", 0.08)
            self.sleep(0.8)
        if self._kibo_summoned():
            self.log_info("奇波召回失败，继续上坐骑")

    def _cannot_mount_here(self):
        try:
            text = "".join(b.name for b in self.ocr(0.3, 0.08, 0.7, 0.17) or ())
        except Exception:
            return False
        denied = "无法" in text and "坐骑" in text
        if denied:
            self.log_info(f"游戏提示：{text}")
        if text and not denied:
            self._feedback("toast")
        return denied

    def _full_regions(self, current_region):
        """整图模式要跑的区域。两图都跑时先跑人所在的图。"""
        if plan := vars(self).get("_replay_plan"):
            return [plan[0]]
        choice = self.config.get("整图地图")
        if choice == BOTH_MAPS:
            return sorted(FULL_REGIONS.values(), key=lambda r: r != current_region)
        return [FULL_REGIONS[choice]]

    @staticmethod
    def _last_known_region(root=Path("user_data/runs")):
        """定位不上时，用最近一次跑图录像里最后定位到的区域（人通常还在那里）。"""
        import json
        try:
            logs = sorted(root.glob("*/log.jsonl"), key=lambda path: (path.stat().st_mtime_ns, path), reverse=True)
        except OSError:
            return None
        for log in logs[:5]:
            try:
                lines = log.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("located") and row.get("region"):
                    return row["region"]
        return None

    def _run_full(self, regions, run_segment, optimizer):
        """按区域跑整图。跑第一张图时后台优化后面的图，进图前换上；每张跑完后台优化它（下次开跑换上）。
        「从第几段开始」只作用于第一张图。run_segment(region, k, total, path) 返回 False 表示停止。"""
        from ok.task.exceptions import CaptureException, CaptureBusyException, WaitFailedException
        from cv2 import error as VisionError
        self._transfer_failures = 0
        for region in regions:
            if optimizer.apply(region):
                self.log_info(f"{REGION_NAMES[region]}的路线已按跑图录像优化（绕开常卡住的地方）")
        for later in regions[1:]:
            optimizer.start(later)
        start = max(1, int(self.config.get("从第几段开始")))
        for i, region in enumerate(regions):
            if i:
                if optimizer.apply(region):
                    self.log_info(f"{REGION_NAMES[region]}的路线已按录像优化好，换上新路线")
                elif optimizer.busy(region):
                    self.log_info(f"{REGION_NAMES[region]}的路线还在后台优化，这次先用现有路线")
            files = self._full_segments(region)
            skip = start - 1 if i == 0 else 0
            if skip >= len(files):
                raise ValueError(f"{REGION_NAMES[region]}只有 {len(files)} 段")
            for k, path in enumerate(files[skip:], skip + 1):
                try:
                    result = run_segment(region, k, len(files), path)
                except (RuntimeError, OSError, CaptureException, CaptureBusyException,
                        WaitFailedException, VisionError) as error:
                    if pending := getattr(self, "_segment_failed", None):
                        pending(region, str(error))
                    self._note_skip(f"{REGION_NAMES[region]} 第 {k}/{len(files)} 段", str(error))
                    if self._transfer_failures >= 5 and not getattr(self, "_transfer_recovered", False):
                        # 2026-12-10 xysg 第 13 段连续 5 次「未确认传送点面板」后暂停；重启 ok 后同一传送立即成功，
                        # 说明是界面/定位状态卡住而非地点问题。先自救一次（关界面 + 重启定位），再从这一段重来。Claude
                        self._transfer_recovered = True
                        self.log_info("连续五次传送失败：关闭界面、重启定位后重试本段")
                        try:
                            self._close_map_ui()
                            from src.kibo.map_service import MapService
                            service = MapService.running()
                            if service is not None:
                                service.restart_requested = True
                            self.sleep(5)
                        except (RuntimeError, OSError) as error:
                            self.log_info(f"传送自救失败：{error}")
                        self._transfer_failures = 2
                        try:
                            result = run_segment(region, k, len(files), path)
                        except (RuntimeError, OSError, CaptureException, CaptureBusyException,
                                WaitFailedException, VisionError) as error:
                            self._note_skip(f"{REGION_NAMES[region]} 第 {k}/{len(files)} 段（自救后重试）", str(error))
                            result = None
                        if result is False:
                            return False
                        continue
                    if self._transfer_failures >= 5:
                        self.log_info("连续五次传送失败，暂停跑图", notify=True)
                        return False
                    continue
                finally:
                    if getattr(self, "_save_coverage", None):
                        self._save_coverage(region)
                if result is False:
                    return False
            optimizer.start(region)  # 这张图刚跑完：用这次录像在后台优化，下次开跑换上
        return True

    def _full_segments(self, region):
        """某张图的全部分段文件；没有就先用安装包自带的实测路线，源码环境再用 tools/plan_full.py 生成。"""
        if plan := vars(self).get("_replay_plan"):
            return list(plan[1]) if region == plan[0] else []
        import importlib.util
        import shutil
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        folder = root / "user_data" / "routes"
        files = sorted(folder.glob(f"full-{region}-*.json"))
        bundled = sorted((root / "assets" / "routes" / "full").glob(f"full-{region}-*.json"))
        recorded = [f for f in bundled if '"actions"' in f.read_text(encoding="utf-8", errors="ignore")]
        if recorded:
            # 升级时旧版的分段文件万一没被删掉（旧版弗利斯 22 段、新版 5 段），只认带主人录制操作的那几段，不混用
            bundled = recorded
        if bundled:
            # 升级后换上新版随包路线：老版本已经把旧的自动规划分段（弗利斯 22 段、新芽 15 段）复制进 user_data/routes，
            # 不换的话新版「照主人录制回放」的路线永远用不上。按随包路线内容的指纹判断，变了才换，旧的挪到 routes/old/。Claude 2026-12-11
            import hashlib
            digest = hashlib.sha1()
            for f in bundled:
                digest.update(f.name.encode("utf-8"))
                digest.update(f.read_bytes())
            marker = folder / f"full-{region}.bundled"
            stamp = digest.hexdigest()
            try:
                seen = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
            except OSError:
                seen = ""
            if seen != stamp:
                folder.mkdir(parents=True, exist_ok=True)
                if files:
                    old = folder / "old"
                    old.mkdir(parents=True, exist_ok=True)
                    for f in files:
                        shutil.move(str(f), str(old / f.name))
                    self.log_info(f"安装包里的 {region} 整图路线更新了：换上新路线，旧的 {len(files)} 段挪到 routes/old/")
                    files = []
                marker.write_text(stamp, encoding="utf-8")
        if not files and bundled:
            # 安装包不带 tools/ 和本机跑图统计（玩家反馈「找不到 plan_full.py」，Claude 2026-12-10），
            # 首次整图跑用随包发布的实测路线；之后的优化结果仍写在 user_data/routes。
            folder.mkdir(parents=True, exist_ok=True)
            for f in bundled:
                shutil.copy2(f, folder / f.name)
            self.log_info(f"使用安装包自带的 {region} 整图路线（{len(bundled)} 段）")
            files = sorted(folder.glob(f"full-{region}-*.json"))
        if not files and not (root / "tools" / "plan_full.py").is_file():
            raise ValueError("找不到整图路线：安装包缺少 assets/routes/full，请重新安装最新版")
        if not files:
            self.log_info(f"还没有 {region} 的整图路线，正在规划（约几十秒）…")
            spec = importlib.util.spec_from_file_location(
                "plan_full", Path(__file__).resolve().parents[2] / "tools" / "plan_full.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.main([region, "--out", str(folder)])
            files = sorted(folder.glob(f"full-{region}-*.json"))
        if not files:
            raise ValueError("整图规划没有生成任何路线")
        return files

    def _ensure_located(self, state, first_wait=25.0, retry_wait=15.0, required=True):
        """开跑前自动取得定位：先等实时定位；等不到就开关一次游戏地图再等、往前挪几步再等。
        仍失败时：required 就报错；否则返回 False（整图模式会打开地图直接传送到起点）。"""
        def wait(seconds):
            for i in range(int(seconds / .5) + 1):
                if i:
                    self.sleep(.5)
                if state().located:
                    return True
            return False

        if wait(1):
            return True
        self.log_info("正在自动定位（首次加载地图约需十几秒）…")
        if not wait(first_wait):
            self.log_info("还没定位上：自动打开一次游戏地图再关上")
            self._require_front()
            self.send_key("m")
            self.sleep(1.5)
            self._close_map_ui()
            self.sleep(1)
            located = wait(retry_wait)
            if not located:
                # 有些位置小地图本身认不出（纹理太少/图标遮挡）：往前走几秒换个地方再试
                for k in range(3):
                    self.log_info(f"这里认不出位置，往前移动几秒换个地方再试（第 {k + 1} 次）")
                    self._require_front()
                    self._tap(self.config.get("前进键"), 1.2)
                    if wait(8):
                        located = True
                        break
            if not located:
                if not required:
                    self.log_info("小地图认不出当前位置，改为打开地图直接传送到起点")
                    return False
                raise ValueError("自动定位失败：请确认游戏在大世界画面（不在菜单、对话或过场里），"
                                 "左上角小地图没被遮挡，然后重试")
        self.log_info("已定位")
        return True

    @staticmethod
    def _world_hud(frame):
        from bsm.mount import detect_mount_state
        return detect_mount_state(frame) is not None

    def _map_title_visible(self, frame=None):
        if frame is None:
            frame = self.next_frame()
        if frame is None:
            return False
        from src.kibo.teleport import map_header, normalized_title
        def read(left, right, bottom, top=0):
            boxes = self.ocr(left, top, right, bottom, frame=frame) or ()
            if debug := getattr(self, "_debug", None):
                debug.note_boxes(frame, self.executor._last_frame_time, hint_boxes(boxes))
            return "".join(b.name for b in boxes)
        title = read(0, .25, .085)
        if map_header(title, "") or map_header(title, read(.68, 1., .17)):
            return True
        # 左上标题压在地图花纹上常认错（实跑 2026-12-11 读成「ü除地含」）；右下「世界地图」按钮底色稳定，再认一次
        return "世界地图" in normalized_title(read(.84, 1., 1., top=.88))

    def _hover_descend(self, seconds):
        """巡航中降高度：先松前进再按 Ctrl。按住前进时 Ctrl 几乎不降（2026-12-08 截图），积分却照扣，
        程序随后又爬回目标——实际高度越垫越高（估算 50 米、下探实测中位 80 米，2026-12-09 Gemini 指出）。Claude"""
        resume = self._holding
        if resume:
            self._hold_forward(False)
            self.sleep(.15)
        try:
            return self._tap("ctrl", seconds)
        finally:
            if resume:
                self._hold_forward(True)

    def _map_title_steady(self, frame=None, tries=3):
        """标题文字识别偶尔失手（2026-12-09 fls 第 1 段：截图里「冒险地图」清楚可见却判为消失，连跳整段）：
        再取两帧重认，三次都认不出才算消失。Claude"""
        for attempt in range(tries):
            if self._map_title_visible(frame if attempt == 0 else None):
                return True
            self.sleep(.4)
        try:
            text = "".join(b.name for b in self.ocr(0, 0, .25, .085) or ())
        except Exception:
            text = "?"
        self._feedback("map_title")
        self.log_info(f"地图标题连续 {tries} 次认不出（读到「{text}」）")
        return False

    def _close_map_ui(self):
        """开跑时若地图/世界地图界面还开着（左上角有「…地图」标题），按 Esc 关掉；认不出就不按，免得打开主菜单。"""
        for _ in range(3):
            try:
                visible = self._map_title_visible()
            except Exception:
                return
            if not visible:
                return
            self.log_info("地图界面还开着，按 Esc 关闭")
            self._require_front()
            self.send_key("esc")
            self.sleep(1.2)

    def _open_region(self, region):
        """大地图已打开：点「世界地图」，再点目标地图名（文字识别找位置）。"""
        name = REGION_NAMES[region]
        if not self._map_title_steady():
            raise RuntimeError("未确认地图标题，暂不切换区域")
        self._require_front()
        self.click(.93, .958, after_sleep=1.5)
        for _ in range(3):
            frame = self.next_frame()
            if frame is None or not self._map_title_visible(frame):
                self.sleep(.5)
                continue
            h, w = frame.shape[:2]
            boxes = [b for b in (self.ocr(frame=frame) or ()) if name in b.name]
            if boxes:
                b = boxes[0]
                self._require_front()
                self.click((b.x + b.width / 2) / w, (b.y + b.height / 2) / h, after_sleep=2)
                self._wait_still()  # 切区域有缩放动画，动画没停时拖动地图没反应
                return
            self.sleep(1)
        self._feedback("world_map", frame)
        raise RuntimeError(f"世界地图上没找到「{name}」")

    @staticmethod
    def _loading_screen(frame):
        """传送加载画面：下方整条深色底栏（放提示文字）。黑屏过渡也算。"""
        if frame is None:
            return False
        h, w = frame.shape[:2]
        band = frame[int(h * .76):int(h * .84)]
        sides = [band[:, int(w * a):int(w * b)] for a, b in ((.05, .2), (.8, .95))]
        stride = max(1, round(16 * h / 1080))
        sample = frame[::stride, ::stride]
        if sample.min() >= 245:  # 近乎纯白的过渡帧
            return True
        return all(side.mean() < 35 and side.std() < 12 for side in sides)

    @staticmethod
    def _panel_visible(frame):
        """传送点面板开着：右侧浅色面板 + 底部深色「传送」按钮（排除白色加载画面）。"""
        if frame is None:
            return False
        h, w = frame.shape[:2]
        body = frame[int(h * .15):int(h * .8), int(w * .77):int(w * .97)].mean()
        button = frame[int(h * .91):int(h * .945), int(w * .78):int(w * .96)].mean()
        left = frame[int(h * .15):int(h * .8), int(w * .72):int(w * .74)].mean()
        return body >= 170 and button < 120 and body - left >= 15

    def _wait_still(self, timeout=8.0):
        """等画面停下来（连续两帧几乎一样），最多 timeout 秒。"""
        import cv2
        prev, end = None, time.monotonic() + timeout
        while time.monotonic() < end:
            frame = self.next_frame()
            if frame is None:
                self.sleep(.4)
                continue
            small = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (160, 90)).astype("float32")
            if prev is not None and float(abs(small - prev).mean()) < 1.5:
                return True
            prev = small
            self.sleep(.4)
        return False

    def _still(self, name, frame):
        if vars(self).get("_recorder") is not None:
            try:
                self._recorder.still(name, frame)
            except Exception:
                pass

    def _mounted(self):
        try:
            return self._state().mounted if self._state else None
        except Exception:
            return None

    def sleep(self, timeout):
        """等待时顺带处理 AI 命令；游戏不在前台就松开前进键，切回后再继续。"""
        end = time.monotonic() + max(0, timeout)
        # 和 ok 自带 sleep 一样丢掉缓存帧：否则 self.frame 一直是最后一次 next_frame 的旧画面
        # （战斗检测、「无法上坐骑」识别、跑图录像都会看错）。
        self.executor.reset_scene(check_enabled=False)
        while True:
            self._refresh_guard()
            self._serve_ai()
            if debug := getattr(self, "_debug", None):
                live.publish(lambda: debug.snapshot(self))
            if self._took_over and not self._game_front():
                self._wait_front()
            left = end - time.monotonic()
            if left <= 0:
                return True
            time.sleep(min(left, .05))
            self.executor.check_enabled(check_pause=False)

    def _serve_ai(self):
        if self._ai_on:
            try:
                self.ai_serve()
            except Exception as error:
                self.log_info(f"处理 AI 命令出错：{error}")

    def _force_release(self, key):
        """ok 的 send_key_up 在游戏不在前台时会被直接丢掉，这里绕过检查直接松键。"""
        if self._child is not None:
            self._child.call("key_up", key=str(key))
            return
        try:
            controller, parsed = self.executor.interaction._key_controller(key)
            controller.release(parsed)
        except Exception:
            self.send_key_up(key)

    def _release_forward_hard(self):
        """结束时确保游戏收到松开前进键：在前台就补按一下再松开，不在前台就直接松。"""
        key = self.config.get("前进键")
        self._holding = False
        try:
            if self._game_front():
                self.send_key_down(key)
                time.sleep(.05)
                self.send_key_up(key)
            else:
                self._force_release(key)
        except Exception as error:
            self.log_info(f"松开前进键失败：{error}")

    def _wait_front(self):
        held = self._holding
        if held:
            self._force_release(self.config.get("前进键"))
            self._holding = False
        self.log_info("游戏不在前台：已松开前进键，切回游戏后自动继续")
        while not self._game_front():
            self._refresh_guard()
            self._serve_ai()
            time.sleep(.2)
            self.executor.check_enabled(check_pause=False)
        time.sleep(.5)
        if held:
            self.send_key_down(self.config.get("前进键"))
            self._holding = True

    def _recover(self):
        if debug := getattr(self, "_debug", None):
            debug.blocked = True
        if self.config.get("骑乘方式") != "不骑乘" and not self._avoid:
            # 空中被挡住：侧移后重新上坐骑（落地或被打下来时也能恢复）
            self._tap("d", 0.4)
            self._mount()
            return
        for key, duration in (("space", 0.1), ("d", 0.4)):
            self._require_front()
            try:
                self.send_key_down(key)
                self.sleep(duration)
            finally:
                self.send_key_up(key)

    # ---- 战斗 ----
    @staticmethod
    def _boss_bar(frame):
        """顶部中间的首领红色血条（y 7%–12%，x 28%–70%）：某一行红像素占比 > 0.6。
        run 061615 实测战斗帧 0.72–0.76，1148 张非战斗帧最高 0.48。Claude 2026-12-08"""
        if frame is None or not getattr(frame, "size", 0):
            return False
        import numpy as np
        h, w = frame.shape[:2]
        roi = frame[int(.07*h):int(.12*h), int(.28*w):int(.70*w)].astype(np.int16)
        b, g, r = roi[..., 0], roi[..., 1], roi[..., 2]
        red = (r > 180) & (r - g > 60) & (r - b > 60)
        return bool(red.size) and float(red.mean(axis=1).max()) > .6

    def _in_combat(self):
        """首领血条在画面顶部中间：「Lv.84 环影狼」。先看红色血条像素，再 OCR（原 OCR 区域下沿 0.09 会切掉文字）。"""
        if self._boss_bar(self.frame):
            return True
        text = "".join(b.name for b in (self.ocr(.25, .02, .75, .13) or ()))
        return "Lv" in text or "LV" in text

    def _combat_tick(self, state, sensitivity):
        now = time.monotonic()
        if now < self._combat_next:
            return
        self._combat_next = now + 1.0
        if not self._in_combat():
            return
        self.log_info("进入首领战斗，背离首领跑开脱战", notify=True)
        from src.kibo import susu
        from src.kibo.sweep_store import region_index
        if self._bosses is None:
            data = susu.load()
            self._bosses = {r: [(p.x, p.y) for p in region_index(data, r).points if p.category == "地区首领"]
                            for r in REGION_NAMES}
        self._hold_forward(True)
        last = None
        deadline = now + 25
        try:
            while time.monotonic() < deadline:
                sample = state()
                if sample.located and sample.region in self._bosses and self._bosses[sample.region]:
                    here = sample.x, sample.y
                    boss = min(self._bosses[sample.region], key=lambda b: dist(b, here))
                    heading = sample.heading
                    if heading is None and last and dist(last, here) * (sample.m_per_px or 1) >= .6:
                        heading = bearing(*last, *here)
                    if heading is not None:
                        diff = angle_diff(bearing(*boss, *here), heading)
                        if abs(diff) > 15:
                            self._pixels(max(-90, min(90, diff)) * sensitivity)
                    last = here
                self.sleep(1.0)
                if not self._in_combat():
                    self.log_info("已脱战，继续跑图")
                    break
            else:
                self.log_info("25 秒内没能脱战，继续按路线走")
        finally:
            self._combat_next = time.monotonic() + 1.0

    # ---- 记录 ----
    def _check_kibo(self, state, route: Route):
        from src.kibo.kibo_marks import KiboMarks, is_confirmed, recent_mark
        recorder = vars(self).get("_recorder")
        locator = vars(self).get("_route_locator")
        snapshot = getattr(getattr(locator, "worker", None), "diagnostic_snapshot", None)
        if snapshot and recorder:
            sample = snapshot[3].get("recognition", {}).get("last_special_kibo_sample") or {}
            now = time.monotonic()
            if (not sample.get("hit") and sample.get("score", 0) >= .4 and sample.get("age_ms", 0) < 2000
                    and now >= vars(self).get("_next_kibo_score_log", 0)):
                recorder.event(f"特殊奇波未命中，检测分数 {sample['score']:.3f}")
                self._next_kibo_score_log = now + 10

        summary = vars(self).get("_run_summary")
        if summary and state.special_kibo:
            mark = recent_mark(state)
            if mark:
                quality = "精确命中或手动确认" if is_confirmed(mark) else "疑似"
                source = mark.get("source", "小地图图标推算")
                summary.maps[state.region].sightings[mark.get("id") or (mark["x"], mark["y"])] = (
                    mark["x"], mark["y"], f"{quality}，{source}")

        if not getattr(state, "located", False) or not state.m_per_px:
            return False
        recorded = vars(self).get("_kibo_recorded")
        if recorded is None:
            self._kibo_recorded = recorded = set()
        store = KiboMarks.shared()
        now = store.clock()
        stop = False
        for mark in store.marks(state.region):
            mark_id = mark["id"]
            x, y = mark["x"], mark["y"]
            if (mark_id in recorded or not is_confirmed(mark) or mark.get("precise_hits", 0) < 2
                    or not 0 <= now - mark["last"] <= 10
                    or dist((state.x, state.y), (x, y)) * state.m_per_px > 150):
                continue
            source = mark.get("source", "小地图图标推算")
            if summary:
                summary.maps[state.region].sightings[mark_id] = (x, y, f"精确命中或手动确认，{source}")
            import cv2
            path = self.book.path.parent / "kibo_screenshots" / f"{uuid4().hex}.jpg"
            screenshot = ""
            try:
                ok, image = cv2.imencode(".jpg", self.frame)
                if not ok:
                    raise OSError("截图编码失败")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(image.tobytes())
                screenshot = str(path)
            except (cv2.error, OSError) as error:
                self.log_info(f"特殊奇波截图保存失败：{error}")
            record = self.book.add(state.region, x, y, route.name, "apmap_notice", screenshot=screenshot,
                                   note=source, accuracy_m=mark.get("radius"))
            recorded.add(mark_id)
            if record:
                self.log_info(f"发现特殊奇波 @ ({x:.0f}, {y:.0f})，已记录", notify=True)
                stop = self.config.get("发现后") == "记录并停止"
        return stop

    def _diagnostic(self, message):
        self.log_info(message)
        if message.startswith("画面预判前方有墙"):
            return  # 高频缩略图已记录这一帧。
        recorder = getattr(self, "_recorder", None)
        if recorder is not None:
            try:
                recorder.still(f"recovery_{uuid4().hex}", self.frame)
            except Exception as error:
                self.logger.warning(f"诊断截图保存失败：{error}")

    def _note_skip(self, label, reason):
        self._skipped.append(f"{label}（{reason}）")
        self._diagnostic(f"跳过{label}：{reason}")

    def _backfill_point(self, nav, route, state, visit):
        """一个坐标只尝试一次。复用传送、进场检查和导航，不进入断点重试分支。"""
        from ok.task.exceptions import CaptureException, CaptureBusyException, WaitFailedException
        from cv2 import error as VisionError
        from src.kibo.planner import flight_edge_check
        from apmap.bsm.render import METERS_PER_PIXEL
        point = route.waypoints[0]
        pos = (point.x, point.y)
        self._coverage_break()
        self._reset_wall()
        previous = nav.on_skip
        def skip():
            raise RuntimeError("补飞受阻")
        nav.on_skip = skip
        try:
            self._verify_backfill_screen(self._run_summary)
            if not flight_edge_check(route.region, METERS_PER_PIXEL[route.region])(pos, pos):
                return False, "边界或禁飞区限制"
            self._transfer(route, state)
            nav.initial_denial = state().mounted is not True and self._mount() in (MOUNT_DENIED, MOUNT_FAILED)
            self._finish_transfer_timing(state)
            self._in_navigation = True
            self._check_approach(route, 0, state, detour=lambda bends:
                nav.walk(replace(route, source="drawn", waypoints=[
                    Waypoint(x, y, scan=False, mount=point.mount) for x, y in bends]),
                    1, visit, teleported=True))
            nav.walk(route, 1, visit, teleported=True)
            return True, "已到达"
        except (RuntimeError, ValueError, OSError, CaptureException, CaptureBusyException,
                WaitFailedException, VisionError) as error:
            if getattr(self, "_transfer_failures", 0) >= 5:
                self._run_summary.stop("连续五次传送失败，结束补飞")
            return False, str(error)
        finally:
            self._in_navigation = False
            nav.on_skip = previous

    def _verify_backfill_screen(self, summary):
        from src.kibo.game_launcher import RISK
        summary.check()
        if self.config.get(RISK) is not True:
            summary.stop("风险确认已取消，结束补飞")
        warning = self._route_screen_warning(self.next_frame())
        summary.check()
        if warning:
            summary.stop(f"{warning}，结束补飞")

    def _route_screen_warning(self, frame):
        boxes = self.ocr(frame=frame) if frame is not None else ()
        if not boxes:
            return "无法确认当前界面"
        text = "\n".join("".join(b.name.split()) for b in boxes)
        from src.kibo.game_launcher import MENU_WORDS
        if len({b.name for b in boxes}.intersection(MENU_WORDS)) >= 4:
            self._feedback("esc_menu", frame)
        if any(word in text for word in game_locale.PAID_WORDS) or game_locale.PRICE.search(text):
            self._feedback("paid_screen", frame)
            return "发现付费相关画面"
        return None

    def _transfer(self, route, state, force=False):
        try:
            result = self._teleport_to_start(route, state, force=True) if force else self._teleport_to_start(route, state)
        except LandingUnlocated:
            self._transfer_failures = 0
            raise
        except RuntimeError:
            self._transfer_failures = getattr(self, "_transfer_failures", 0) + 1
            summary = vars(self).get("_run_summary")
            if (self._transfer_failures != 5 or getattr(self, "_child", None) is None
                    or summary and summary.deadline is not None):
                raise
            self._restore_game()
            result = self._teleport_to_start(route, state, force=force)
        self._transfer_failures = 0
        if vars(self).get("_owner_replay"):
            self._owner_recall_kibo()
        return result

    def _hint_text(self):
        try:
            text = "".join(b.name for b in self.ocr(0.7, 0.5, 1.0, 0.85) or ())
            if text and mounts.flight_hud(text) is None:
                self._feedback("hint_unknown")
            return text
        except Exception:
            return ""

    def _owner_recall_kibo(self):
        """回放传送落地后召回跟随奇波（主人 2026-12-11：它挡小地图导致定位丢失）。
        骑着时右下看不到「唤回奇波」：先 T 退出骑乘，看到「唤回」按 Z，再 T 骑回同一只坐骑（实机验证）。"""
        if "退出骑乘" not in self._hint_text():
            if self._kibo_summoned():
                self._recall_kibo()
            return
        self._tap("t", 0.08)
        self.sleep(2.)
        if "退出骑乘" in self._hint_text():
            return  # 没下来（空中/不允许），不硬来
        if self._kibo_summoned():
            self.log_info("跟随奇波会挡小地图：退出骑乘，按 Z 召回")
            self._recall_kibo()
        self._tap("t", 0.08)
        self.sleep(2.)
        if "退出骑乘" not in self._hint_text():
            self._tap("t", 0.08)
            self.sleep(2.)

    def _segment_start(self, route, state):
        try:
            self._transfer(route, state)
        except RuntimeError as error:
            if self._transfer_failures >= 5:
                raise
            self._diagnostic(f"起点传送失败，重试一次：{error}")
            try:
                self._transfer(route, state)
            except RuntimeError as retry_error:
                if self._transfer_failures >= 5:
                    raise
                self._await_world_after_transfer()
                fix = state()
                if not (fix.located and fix.region == route.region and fix.m_per_px and fix.m_per_px > 0):
                    raise RuntimeError(f"传送重试失败，没有目标区域定位：{retry_error}") from retry_error
                frame = self.next_frame()
                if frame is None or self._panel_visible(frame) or self._loading_screen(frame) or self._map_title_visible():
                    raise RuntimeError("传送重试后仍显示地图、面板或加载画面，无法直飞") from retry_error
                # 直线穿过城区禁飞区会被强制下坐骑、走不出来（2026-12-08 实测），这种情况直接放弃这段起点。
                from src.kibo.no_go import zones
                start = route.waypoints[0]
                areas = zones(fix.region, fix.m_per_px)
                if any(z.contains((fix.x + (start.x - fix.x) * t / 40, fix.y + (start.y - fix.y) * t / 40))
                       for t in range(41) for z in areas):
                    raise RuntimeError(f"传送重试失败，直飞会穿过城区：{retry_error}") from retry_error
                self._diagnostic(f"传送重试失败，从当前位置直接飞往起点：{retry_error}")

    def _await_world_after_transfer(self):
        """上次点传送后报错。确认世界画面恢复，再让下一次传送或直飞发送输入。"""
        if not getattr(self, "_transfer_pending", False):
            return
        for _ in range(10):
            frame = self.next_frame()
            if frame is not None and not self._loading_screen(frame):
                if self._panel_visible(frame):
                    # 只用地图快捷键收起仍在的传送面板，绝不在点传送后发送 Esc。
                    if self._map_title_visible():
                        self._require_front()
                        self.send_key("m")
                        self.sleep(1.2)
                    break
                if not self._map_title_visible():
                    self._transfer_pending = False
                    return
            self.sleep(.5)
        frame = self.next_frame()
        if frame is None or self._loading_screen(frame) or self._panel_visible(frame) or self._map_title_visible():
            raise RuntimeError("传送后的地图、面板或加载画面尚未关闭")
        self._transfer_pending = False

    def _mark_teleport_ground(self, sample=None):
        # 传送落点一定在地面（主人 2026-12-08）：传送后骑乘状态可能保留、不会再召唤坐骑，在这里记一次触地。
        # 段首传送发生在新建 FlightHeight 之前，所以另存 _ground_mark 给新建时接上。
        self._last_landing = ((sample.region, getattr(sample, "x", None), getattr(sample, "y", None))
                              if sample is not None and sample.located else None)
        self._takeoff_fail = self._takeoff_claim = None
        self._transfer_takeoff = True
        self._landed_check = self._landed_tries = 0
        self._vh_prev = None
        self._probe_ground_recorded = False
        self._ground_mark = time.monotonic()
        flight = getattr(self, "_flight", None)
        if flight is not None:
            if isinstance(flight, FlightHeight):
                flight.floor, flight.floor_pending, flight.floor_xy = 0., 0., None
                flight.teleport_pending = True
                flight.hit_floor = 0.
                flight.takeoff_escape = flight.takeoff_blocked = False
                flight.bound.invalidate()
                if sample is not None and sample.located:
                    zone = flight_zone(flight_zones(sample.region), sample.x, sample.y)
                    flight.bound.land(self._ground_mark, sample.region, (sample.x, sample.y), zone)
                    if sample.mounted is False and getattr(self, "_ground_scan", None):
                        self._ground_scan(sample, teleport=True)
            flight.height = 0.
            flight.awaiting_takeoff = False
            flight.record_ground_level(False, 255)
            flight.last_anchor = flight.anchor_time = None
            flight.grounded = getattr(flight, "grounded", 0) + 1
            flight.ground_time = self._ground_mark

    def _walk(self, nav, route, laps, visit, progress, teleported, segment=None, start_index=0):
        """被困后传送回断点重试一次，然后继续剩余航点。"""
        from src.kibo.map_service import MapService
        from src.kibo.route import Stuck
        from ok.task.exceptions import CaptureException, CaptureBusyException, WaitFailedException
        from cv2 import error as VisionError
        offset = start_index
        retried = set()
        while True:
            try:
                self._in_navigation = True
                local_index = 0

                def checkpoint(lap, index):
                    nonlocal local_index
                    local_index = index
                    progress(lap, index + offset)

                try:
                    return nav.walk(route, laps, visit, checkpoint, teleported=teleported)
                except TransferRemainder as recovery:
                    recovery.index += offset
                    raise
                except Stuck:
                    raise
                except (CaptureException, CaptureBusyException, WaitFailedException, VisionError, OSError) as error:
                    self._diagnostic(f"第 {offset+local_index+1} 点画面读取失败，保留断点")
                    if getattr(self, "_child", None) is not None:
                        self._restore_game()
                    raise Stuck(local_index+1, nav.last_route_position) from error
                finally:
                    self._in_navigation = False
            except Stuck as stuck:
                if route.source == "drawn":
                    raise RuntimeError("画线航点受阻，停止本次扫线") from stuck
                origin = stuck.position
                if origin:
                    MapService.instance().add_route_event("stuck", *origin)
                if getattr(self,"_coverage_break",None):
                    self._coverage_break()
                if laps != 1:
                    raise RuntimeError("被地形困住，停止跑图") from stuck
                index = stuck.next_index - 1
                point = offset + index
                if point in retried:
                    if getattr(self,"_record_gap",None):
                        self._record_gap(point,"断点重试后仍被困")
                    if segment:
                        self._note_skip(f"{segment}第 {point + 1} 点", "断点重试后仍被困")
                    index += 1
                retried.add(point)
                offset += index
                route = replace(route, waypoints=route.waypoints[index:])
                self._hold_forward(False)
                while route.waypoints:
                    self._diagnostic(f"被地形困住：传送脱困，从第 {offset + 1} 个点接着跑")
                    try:
                        teleported = self._transfer(route, self._state, force=True)
                        if teleported and isinstance(vars(self).get("_flight"), FlightHeight):
                            self._flight.retry_transfer = True
                    except RuntimeError as error:
                        if self._transfer_failures >= 5:
                            raise
                        if getattr(self,"_record_gap",None):
                            self._record_gap(offset,"传送失败")
                        if segment:
                            self._note_skip(f"{segment}第 {offset + 1} 点", f"传送失败：{error}")
                        offset += 1
                        route = replace(route, waypoints=route.waypoints[1:])
                        continue
                    if teleported and origin:
                        MapService.instance().add_route_event("escape", *origin)
                    break
                else:
                    return
                if self._state().mounted is not True:
                    nav.initial_denial = self._mount() in (MOUNT_DENIED, MOUNT_FAILED)

    def _finish_transfer_timing(self, state):
        started = getattr(self, "_transfer_landed_start", None)
        self._transfer_landed_start = None
        if started is not None and state().mounted is True:
            self.log_info(f"传送至确认骑乘耗时 {time.monotonic()-started:.2f} 秒")

    def _teleport_to_start(self, route, state, force=False):
        from apmap.bsm.mapdata import MapData
        from src.kibo.teleport import (normalized_title, register, register_global, titles_match,
                                       world_to_screen, drag_origin)

        previous_unlocated = self._previous_landing_unlocated
        self._previous_landing_unlocated = False  # 其他传送结果都会中断连续失败
        self._transfer_landed_start = None
        self._await_world_after_transfer()
        for attempt in range(11):  # 外区坐标不能用于这条路线，等最多 5 秒取得本区位置
            if attempt:
                self.sleep(.5)
            current = state()
            if current.located and current.m_per_px and current.region == route.region:
                break
        else:
            current = None
        start = route.waypoints[0]
        drawn = getattr(route, "source", "planned") == "drawn"
        blind = current is None
        select_destination = blind and self._cross_target == route.region
        if blind:
            # 小地图认不出当前位置（有些地方小地图和地图数据对不上）：不靠定位，
            # 打开地图整图配准，直接传送到起点附近的传送点
            from bsm.render import METERS_PER_PIXEL
            if route.region not in METERS_PER_PIXEL:
                raise ValueError("请先取得路线所在区域的定位")
            if select_destination:
                self.log_info(f"打开世界地图，选择路线目标区域{REGION_NAMES.get(route.region, route.region)}")
            else:
                self.log_info("当前位置认不出，打开地图直接传送到起点附近")
            force = True
            scale_m = METERS_PER_PIXEL[route.region]
            approx = None
        else:
            self._cross_target = None
            scale_m = current.m_per_px
            approx = current.x, current.y
        if not force and dist(approx, (start.x, start.y)) * scale_m <= 60:
            return False
        point, far_point = _select_transfer(self, route.region, start, scale_m, next_legal=drawn,
                                             into_obstacle=bool(getattr(route, "actions", None)))
        if far_point or point is None:
            if point is None:
                if not force and self.config.get("路线来源") == AUTO_PLAN:
                    self.log_info("规划起点附近没有传送点，从当前位置直接飞行")
                    return True
                raise RuntimeError(f"路线起点 {FAR_TRANSFER_M} 米内没有可用传送点")
            far = dist((point.x, point.y), (start.x, start.y)) * scale_m
            here = dist(approx, (start.x, start.y)) * scale_m if approx else None
            if here is not None and here <= far and not force:
                self.log_info(f"离起点 {here:.0f} 米，比最近传送点（{far:.0f} 米）更近，直接飞过去")
                return True  # 返回 True 让导航跳过「离起点 60 米内」检查
            self.log_info(f"起点附近没有传送点，先传送到 {far:.0f} 米外最近的传送点再飞过去")
        target = point.x, point.y
        if (not force and self.config.get("路线来源") == AUTO_PLAN
                and dist(approx, (start.x, start.y)) <= dist(target, (start.x, start.y))):
            return True
        self._last_transfer = (route.region, round(point.x), round(point.y))
        atlas = MapData(route.region)
        self._require_front()
        # 骑乘轮盘停留打开时按 M 打不开地图（2026-12-10 实跑：之后每次传送都「未确认地图标题」）：先关掉。
        for _ in range(2):
            if not mounts.wheel_open(self.next_frame()):
                break
            self.log_info("骑乘轮盘还开着，先按 Esc 关掉再开地图")
            self.send_key("esc")
            self.sleep(.5)
        started = time.monotonic()
        self.send_key("m")
        map_open = True
        debug = getattr(self, "_debug", None)
        if debug:
            debug.transfer = True
        try:
            self.sleep(1.2)
            # 只认一次会在地图还没开完时误判（fls 第 18 段 2026-12-09 23:19 连续两次），改为连读三帧。Claude
            # 城区里开地图有时超过 1.2 秒（fls 第 18、21 段 2026-12-09），多等几帧（最多约 3 秒）。Claude
            if not self._map_title_steady(tries=8):
                raise RuntimeError("未确认地图标题，停止传送")
            if select_destination:
                self._open_region(route.region)
            scales = None
            # 传送点可能在好几屏之外：一直拖到看见为止，不限次数；
            # 只有连续 3 次拖动都没让传送点靠近画面中心（拖不动/被挡住）才放弃。
            zoomed = False
            cleared_panel = False
            best_gap, stalls, drags = None, 0, 0
            zoom_clicks = 0
            bad_origins, last_origin, last_center = [], None, None
            while True:
                match = None
                captured = False
                # 地图刚打开/刚切换区域时画面可能还在过渡（切区域的动画更长）；附近配不上再整图找
                for _ in range(10 if select_destination else 4):
                    frame = self.next_frame()
                    if frame is None:
                        self.sleep(.5)
                        continue
                    captured = True
                    h, w = frame.shape[:2]
                    if self._panel_visible(frame):
                        if cleared_panel or not self._map_title_visible(frame):
                            raise RuntimeError("未确认可收起的地图详情，停止传送")
                        self._require_front()
                        self.send_key("esc")
                        self.sleep(.5)
                        cleared_panel = True
                        if last_origin is not None and last_origin not in bad_origins:
                            # 刚拖完就弹出详情面板 = 起点压在图标上（如 BOSS），下次换地方按
                            bad_origins.append(last_origin)
                            self.log_info("拖地图时点到了图标，换个位置再拖")
                        continue
                    cleared_panel = False
                    if approx:
                        match = register(frame, atlas, approx, scales)
                    if match is None:  # 拖动的实际距离和预估差太多时附近找不到：整图重找
                        match = register_global(frame, atlas)
                    if match is not None:
                        break
                    self.sleep(1 if blind else .6)
                if match is None:
                    if captured and blind and not select_destination and not drags:
                        self._open_region(route.region)
                        select_destination = True
                        continue
                    raise RuntimeError("冒险地图配准失败")
                scale, center, _ = match
                if (last_origin is not None and last_center is not None and last_origin not in bad_origins
                        and dist(center, last_center) * scale < .03 * w):
                    bad_origins.append(last_origin)  # 上次拖动地图基本没动：这个起点不好用
                last_center = center
                sx, sy = world_to_screen(target, center, scale, (w, h))
                x, y = sx / w, sy / h
                if .08 <= x <= .665 and .08 <= y <= .92:
                    break
                gap = dist((x, y), (.5, .5))
                self.log_debug(f"传送拖图 {drags}：中心 ({center[0]:.0f},{center[1]:.0f}) 比例 {scale:.3f} 目标屏幕 ({x:.2f},{y:.2f})")
                if best_gap is None or gap < best_gap - .05:
                    best_gap, stalls = gap, 0
                else:
                    stalls += 1
                    # 传送点在地图边缘：地图拖到边就不再移动，目标一直在屏幕外（fls 第 10 段起点 y=1.22，
                    # 2026-12-09）。点地图底部的「−」缩小再找，最多两次。Claude
                    if stalls >= 2 and zoom_clicks < 2 and not (0 <= x <= 1 and 0 <= y <= 1):
                        if not self._map_title_steady(frame):
                            raise RuntimeError("地图标题已消失，停止传送")
                        self._require_front()
                        # 点一下「−」只缩小约 4%（2026-12-09 fls 第 10 段比例 0.900→0.863 仍拖不到），连点 5 下
                        for _ in range(5):
                            self.click(*MAP_ZOOM_OUT, after_sleep=.25)
                        self.sleep(.6)
                        zoom_clicks += 1
                        scales, approx, best_gap, stalls = None, center, None, 0
                        last_origin = None  # 缩放后中心不变是正常的，不算拖动失败
                        continue
                    if stalls >= 4:
                        self._still(f"teleport_stuck_{drags:02d}", frame)
                        raise RuntimeError("连续拖动地图都没有靠近传送点，可能被界面挡住了")
                dx, dy = .5 - x, .5 - y
                # 横向最多拖 0.45 屏、纵向最多 0.55 屏：起点 = 中心 − 位移/2，拖太长时起点会落到左上楼层面板上，
                # 拖动无效（v4 fls 13 段起点 6 次拖图中心不变，2026-12-08）。Claude
                divisor = max(1, abs(dx) / .45, abs(dy) / .55)
                dx, dy = dx / divisor, dy / divisor
                self._still(f"teleport_drag_{drags:02d}", frame)
                if not self._map_title_steady(frame):
                    raise RuntimeError("地图标题已消失，停止传送")
                self._require_front()
                if gap > 1.3 and not zoomed and self._child is None:
                    if self._refresh_guard(clicking=True):
                        continue
                    self._guard_foreign_map_input()
                    self.scroll_relative(.45, .5, -1)
                    self.sleep(.6)
                    scales, approx, zoomed = None, center, True
                    last_origin = None  # 缩放后中心不变是正常的，不算拖动失败
                    continue
                ox, oy = drag_origin(frame, dx, dy, bad_origins)
                last_origin = (ox, oy)
                self.swipe_relative(ox, oy, ox+dx, oy+dy, settle_time=.5 + .5 * stalls)
                drags += 1
                approx = center[0] - dx*w/scale, center[1] - dy*h/scale
                scales = (scale,)

            if not self._map_title_steady():
                raise RuntimeError("地图标题已消失，停止传送")
            self._require_front()
            self.click(x, y, after_sleep=.8)
            # 冷启动刚进大世界时面板 0.8 秒内常还没弹出（2026-12-10 fls 第 1 段连续两次「未确认传送点面板」，
            # 之前同一点都成功）：再等最多 2 秒，仍没有就补点一次。Claude
            panel = self.next_frame()
            for retry in range(5):
                if panel is not None and self._panel_visible(panel):
                    break
                if retry == 3:
                    self._require_front()
                    self.click(x, y, after_sleep=.6)
                else:
                    self.sleep(.5)
                panel = self.next_frame()
            if panel is None or not self._panel_visible(panel):
                fails = self.__dict__.setdefault("_panel_fail", {})
                key = (route.region, round(target[0]), round(target[1]))
                fails[key] = fails.get(key, 0) + 1
                raise RuntimeError("未确认传送点面板")
            try:
                boxes = self.ocr(.77, .045, .97, .08, frame=panel)
                title = normalized_title("".join(box.name for box in boxes))
            except Exception:
                title = ""
            self._feedback("teleport_panel", panel)
            lang = getattr(self, "_game_lang", None)
            matched = lang != "ja" and title and titles_match(title, point.name)
            if title and not matched and lang not in game_locale.SERVERS:
                raise RuntimeError(f"面板标题与目标传送点不符（识别到「{title}」，要去「{point.name}」）")
            if not matched:
                # 没有 OCR 结果：确认右侧面板已打开，且传送点就在刚点的位置附近
                # （地图会把点移到中心，但在地图边缘移不动，所以不能只看中心）。
                ph, pw = panel.shape[:2]
                match = register(panel, atlas, target, (scale,))
                if match is None:
                    raise RuntimeError("无法确认点中的传送点")
                tx, ty = world_to_screen(target, match[1], match[0], (pw, ph))
                if not _transfer_target_matches((tx, ty), (x, y), pw, ph):
                    raise RuntimeError("点中的不是目标传送点")
            # 「传送」偶尔点了没反应（面板动画没完）：面板还在就再点，最多 3 次
            for attempt in range(3):
                frame = self.next_frame()
                if frame is None or not self._panel_visible(frame) or not self._map_title_visible(frame):
                    raise RuntimeError("未确认地图和传送点面板，停止传送")
                self._require_front()
                map_open = False  # 从第一次尝试点传送开始，异常清理禁止按 Esc
                self._transfer_pending = True
                if debug:
                    debug.transfer = False
                self.click(.871, .926)
                self.sleep(1.5)
                for _ in range(4):
                    observed = self.next_frame()
                    if observed is not None:
                        break
                    self.sleep(.3)
                else:
                    raise RuntimeError("传送后未取得面板画面")
                if not self._panel_visible(observed):
                    break
                if attempt < 2:
                    self.log_info(f"「传送」没有反应，再点一次（第 {attempt + 2} 次）")
            else:
                raise RuntimeError("连续 3 次点「传送」都没有反应")
            self.sleep(2.5)
            # 只算加载画面之外的时间：传送加载有时要二三十秒，加载中也不能按「前进」
            stable, ready, loading_logged = 0, 0.0, False
            saw_hud = False
            restarted = False
            same_fixes = 0
            give_up = time.monotonic() + 90
            last = time.monotonic()
            while ready < (45 if saw_hud else 25) and time.monotonic() < give_up:
                now = time.monotonic()
                step, last = now - last, now
                frame = self.next_frame()
                if frame is None or self._loading_screen(frame) or self._panel_visible(frame) or self._map_title_visible(frame):
                    stable = same_fixes = 0
                    if not loading_logged:
                        loading_logged = True
                        # 加载画面出现前的等待不算：2026-12-10 fls 第 5 段，点传送后 25 秒才出加载画面，加载完 6 秒就判超时。Claude
                        ready = 0.0
                        self.log_info("传送加载中，等加载完再确认落点")
                    self.sleep(.5)
                    continue
                ready += step
                hud = self._world_hud(frame)
                stable = stable + 1 if hud else 0
                saw_hud |= stable >= 2
                sample = state()
                same_region = sample.located and sample.region == route.region
                near = same_region and dist((sample.x, sample.y), target) <= 150
                same_fixes = same_fixes + 1 if same_region else 0
                if saw_hud and ready >= 12 and not same_region and not restarted:
                    from src.kibo.map_service import MapService
                    service = MapService.running()
                    if service is not None:
                        service.restart_requested = True
                    restarted = True
                if near or same_fixes >= 2:
                    self._cross_target = None
                    if not near:
                        self.log_info("落点偏离传送目标，按当前同区定位继续")
                    self._transfer_pending = False
                    self._transfer_landed_start = started
                    self._mark_teleport_ground(sample)
                    return True
                self.sleep(.5)
            if ready < 25:
                raise RuntimeError("传送加载或等待画面超过 90 秒")
            if saw_hud:
                # 只重启定位线程不够：重开 ok 时是「开关一次地图 + 往前挪几步」才认出位置（2026-12-08 三次实跑）。
                # 落地认不出时先做同样的自救，再认不出才算失败。Claude
                self.log_info("落地后认不出位置：开关地图、往前挪几步再试")
                sample = None
                if self._ensure_located(state, first_wait=1., retry_wait=10., required=False):
                    sample = self._wait_landing_fix(state, route.region, 3)
                locator = self._route_locator
                last_region = locator.region if locator is not None else None
                wrong_region = last_region is not None and last_region != route.region
                if (sample is None and locator is not None and (previous_unlocated or wrong_region)
                        and locator.request_locator_reset(route.region)):
                    self.log_info("定位长时间失灵，重置定位模块")
                    sample = self._wait_landing_fix(state, route.region, 30)
                if sample is not None:
                    self._cross_target = None
                    self._transfer_pending = False
                    self._transfer_landed_start = started
                    self._mark_teleport_ground(sample)
                    return True
                self._previous_landing_unlocated = True
                raise LandingUnlocated("加载后仍未取得同区定位")
            raise RuntimeError("加载后 25 秒未等到稳定的大世界技能栏")
        except RuntimeError as error:
            self._transfer_pending = not map_open
            self._diagnostic(f"传送出错：{error}")
            if map_open and self._game_front():
                self._close_map_ui()
            raise
        finally:
            if debug:
                debug.transfer = False

    def _wait_landing_fix(self, state, region, seconds):
        deadline = time.monotonic() + seconds
        while True:
            sample = state()
            if sample.located and sample.region == region:
                return sample
            if time.monotonic() >= deadline:
                return None
            self.sleep(.5)

    def _auto_route(self, state, data):
        from src.kibo.boundary import inside
        from src.kibo.planner import plan
        from src.kibo.sweep_store import SweepStore, region_index

        store = SweepStore.shared()
        for _ in range(16):
            fix = state()
            if fix.located and fix.region and fix.m_per_px and fix.m_per_px > 0:
                break
            self.sleep(.3)
        else:
            raise ValueError("自动规划需要当前位置，请打开内置大地图或副屏网页并开启扫图")
        from src.kibo.no_go import zones
        if any(z.contains((fix.x,fix.y)) for z in zones(fix.region,fix.m_per_px)):
            self._leave_city(fix)
            fix = state()
            if not fix.located or not fix.m_per_px:
                raise ValueError("出城区后尚未取得定位，无法规划")
        region, scale = fix.region, fix.m_per_px
        all_points = region_index(data, region).points
        points = store.uncovered(region, all_points)
        bosses = [(p.x, p.y) for p in all_points if p.category == "地区首领"]
        if not self.config.get("规划包含首领"):
            points = [p for p in points if p.category != "地区首领"]
        boss_px = BOSS_AVOID_M / scale

        def safe(x, y):
            # 红线内，且离首领至少 BOSS_AVOID_M（飞近会被拉进战斗）
            return inside(region, x, y, scale) and all(dist((x, y), b) > boss_px for b in bosses)
        if not points:
            self.log_info("今天这片区域已扫完")
            return None
        origin = fix.x, fix.y
        def from_start(start):
            return plan(points, start, region, scale, inside=safe,
                        max_minutes=float(self.config.get("规划最长(分钟)")))

        result = from_start(origin)
        if not result.waypoints:
            self.log_info("没有可安全到达的未扫点，本圈结束")
            return None
        first = result.waypoints[0]
        here = dist(origin, (first.x, first.y)) * scale
        if self.config.get("自动传送到起点") and here > 600:
            transfer = route_transfer(data, region, first.x, first.y, max_m=FAR_TRANSFER_M)
            if transfer and dist((transfer.x, transfer.y), (first.x, first.y)) * scale < here:
                result = from_start((transfer.x, transfer.y))
        route = Route("自动规划未扫奇波", region, result.waypoints)
        folder = Path("user_data/routes")
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(BEIJING)
        path = folder / f"auto-{region}-{stamp:%Y%m%d_%H%M%S}.json"
        if path.exists():
            path = path.with_stem(f"{path.stem}-{stamp.microsecond:06}")
        route.save(path)
        self.log_info(f"自动规划：{len(points)} 个未扫点，覆盖 {len(result.covered_ids)} 个，"
                      f"航点 {len(route.waypoints)} 个，约 {result.est_seconds / 60:.1f} 分钟")
        if result.risky_segments:
            self.log_info(f"有 {result.risky_segments} 段直线穿过红线缓冲区，飞行时可能受阻")
        return route

    def log_info(self, message, *args, **kwargs):
        if debug := getattr(self, "_debug", None):
            debug.logs.append(f"{datetime.now(BEIJING):%H:%M:%S} {message}")
        recorder = getattr(self, "_recorder", None)
        if recorder is not None:
            try:
                recorder.event(message)
            except Exception:
                pass
        return super().log_info(message, *args, **kwargs)

    # 旧版默认值 → 开发实测稳定值。只改仍是旧默认的项，玩家自己改过的不动；每个安装只迁移一次。Claude 2026-12-10
    STABLE_DEFAULTS = {"巡航离地高度(米)": (40., 50.), "视角放平(像素)": (1100, 1040), "地势提示(试验)": (False, True)}
    DEFAULTS_MARK = Path(__file__).resolve().parents[2] / "user_data" / "defaults_v1.0.4"

    def _migrate_defaults(self, mark=None):
        mark = Path(mark or self.DEFAULTS_MARK)
        if mark.exists():
            return []
        changed = []
        for key, (old, new) in self.STABLE_DEFAULTS.items():
            if key in self.config and self.config.get(key) == old:
                self.config[key] = new
                changed.append(key)
        # 调试实验开关现在收在「显示高级设置」里；之前误开的会让跑图一开始就停（测试安装实测「低头测高」），统一关掉一次。
        for key in list(self.config.keys()):
            if key.endswith("(调试)") and self.config.get(key) is True:
                self.config[key] = False
                changed.append(key)
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text("ok", encoding="utf-8")
        if changed:
            self.log_info("已换成开发实测的稳定设置：" + "、".join(changed))
        return changed

    def _default_route_source(self):
        """旧版默认「路线文件」且没选文件，开跑即报「无法读取路线文件」（玩家日志 2026-12-10）：改为整图全覆盖。Claude"""
        if self.config.get("路线来源") == "路线文件" and not str(self.config.get("路线文件") or "").strip():
            self.config["路线来源"] = FULL_MAP
            self.log_info(f"没有选择路线文件，改为「{FULL_MAP}」：{self.config.get('整图地图')}", notify=True)
            return True
        return False

    def fix_texts(self, detected_boxes):
        result = super().fix_texts(detected_boxes)
        if "_feedback_sessions" in vars(self) and getattr(self, "_game_lang", None) in game_locale.SERVERS:
            self._feedback_session(self._game_lang)
        return result

    def _feedback_session(self, lang):
        if lang not in self._feedback_sessions:
            self._feedback_sessions[lang] = game_locale.FeedbackShots(Path("user_data/server_feedback"), lang)
            self.log_info(f"当前识别到{game_locale.SERVERS[lang]}。已适配地图名、步行提示和轮盘文字。"
                          "飞行提示、传送面板、限制提示和付费画面仍待确认，遇到时会在本机留图。"
                          "启动、登录和公告请手动处理。")
        return self._feedback_sessions[lang]

    def _feedback(self, kind, frame=None):
        lang = getattr(self, "_game_lang", None)
        if lang not in game_locale.SERVERS or "_feedback_sessions" not in vars(self):
            return False
        if frame is None:
            frame = getattr(self.executor, "_last_frame", None)
        return self._feedback_session(lang).save(kind, frame)

    def run(self):
        if self.config.get("我已了解键鼠模拟的封号风险") is not True:
            self.log_info("自动跑图会模拟键鼠：请先在任务设置里勾选「我已了解键鼠模拟的封号风险」", notify=True)
            return
        self._game_lang = None
        vars(self).pop("_server_votes", None)
        self._feedback_sessions = {}
        self._hud_saved = False
        try:
            return KiboRouteTask._run_route(self)
        finally:
            for lang, shots in self._feedback_sessions.items():
                if shots.saved:
                    self.log_info(f"检测到你在用{game_locale.SERVERS[lang]}，这个服的部分界面文字还没适配。"
                                  f"已在 user_data/server_feedback/{lang}/ 保存 {shots.saved} 张截图"
                                  "（已遮住 UID，只存在你电脑上，没有上传）。方便的话请把这个文件夹发给作者："
                                  "在 B站私信作者，或到 https://github.com/KaCarl19/ok-kibo/issues 提交，帮助适配这个服。",
                                  notify=True)
            del self._feedback_sessions

    def _run_route(self):
        self._takeoff_fail = self._takeoff_claim = self._last_landing = self._last_transfer = None
        self._owner_replay = False
        self._report_heights, self._report_height = [], None
        self._owner_region = None
        self._owner_horizon = None
        self._takeoff_traps = []
        self._takeoff_bad = set()
        self._mount_params = None
        self._migrate_defaults()
        self._default_route_source()
        from src.kibo.map_service import MapService, uses_child_session
        if uses_child_session():
            try:
                self._restore_game()
            except LaunchPaused:
                return
            self._start_child()
        self._last_digit = self._pending_scan = None
        self._notice_due = self._switch_count = 0
        self._switch_refused = self._fed_notice = self._align_after_mount = False
        self._ground_mark = None
        self._flight = self._ground_scan = None
        self._transfer_takeoff = False
        auto = (self.config.get("路线来源") == AUTO_PLAN and not self.config.get("仅校准转向")
                and not self.config.get(mounts.BATCH))
        if auto:
            from src.kibo.sweep_store import SweepStore
            SweepStore.shared()
        # 不用玩家先点开「大地图」页：定位没开就自动开启。
        if MapService.ensure_running() is None and auto:
            self.log_info("内置大地图定位没能自动开启，请打开「大地图」页后再开始自动规划", notify=True)
            return
        # 优先用 ok 内置「大地图」页的进程内定位；没开时退回独立地图的 /api/state。
        client = MapService.running() or APMapClient(self.config.get("APbetterMap 地址"),
                                                     self.config.get("APbetterMap 令牌"))
        service = MapService.instance()
        self._route_locator = client if client is service else None
        self._previous_landing_unlocated = False
        self._cross_target = None
        self._recorder = None
        self._replay_plan = None
        if self.config.get("路线来源") == MY_REPLAY and not self.config.get(mounts.BATCH):
            from src.kibo import player_replay
            recording = str(self.config.get("录制文件") or "").strip()
            if not recording:
                self.log_info(f"「{MY_REPLAY}」需要先在「录制文件」选一个录制（user_data/recorded_routes 下的 .json）", notify=True)
                return
            try:
                self._replay_plan = player_replay.build(recording, log=self.log_info)
            except (ValueError, OSError) as error:
                self.log_info(f"录制不能回放：{error}", notify=True)
                return
        full = self.config.get("路线来源") in (FULL_MAP, MY_REPLAY)
        recording = self.config.get("跑图录像(供分析)")
        self._camera_leveled = False
        self._vh_prev, self._vh_dumps, self._vh_saved = None, 0, -float("inf")
        self._flight_row = None
        self._skipped = []
        self._run_summary = None
        self._segment_failed = None
        self._mount_fail_streak = self._unknown_air = 0  # 上一轮失败的计数不能带进新一轮（实跑：一次召唤就报「连续 5 次」）
        ledgers = {}
        self._transfer_pending = False
        self._took_over = False
        debug = self._debug = RouteDebug(service, _probe_avoid_spots())
        try:
            live.publish(lambda: debug.snapshot(self))
            visual = self.config.get("画面预判撞墙", True)
            from src.kibo.run_recorder import RunRecorder
            self._recorder = RunRecorder()
            self.log_info(f"跑图记录：{self._recorder.folder}")
            self._refresh_enabled = True
            self._refresh_paused = 0.
            self._take_over()

            expected_region = None
            def bind_region(region):
                nonlocal expected_region
                if region == expected_region:
                    return
                origin = expected_region
                if origin is None:
                    # 首段在另一张图时直接选目的地。盲样本及历史区域都不能作为出发地。
                    first = client.state()
                    origin = first.region if first.located else None
                self._cross_target = region if origin and origin != region else None
                expected_region = region
                service.set_locator_region(region)

            def show_route(route):
                bind_region(route.region)
                service.set_route(route)

            lost_since = None
            def state():
                nonlocal lost_since
                self._require_front()
                self._refresh_guard()
                if getattr(self, "_in_navigation", False):
                    self._lag_guard()
                sample = client.state()
                if self._flight is not None and (not sample.located or sample.region != self._flight.bound.region):
                    self._flight.bound.invalidate()
                if self._child is not None and getattr(self, "_in_navigation", False) and not sample.located:
                    now = time.monotonic()
                    if lost_since is None:
                        lost_since = now
                    elif now - lost_since >= 12:
                        self._restore_game()
                        lost_since = None
                        sample = client.state()
                else:
                    lost_since = None
                # 独立地图的 HTTP 接口只读，不能指定匹配器；同样拒绝用外区坐标导航。
                if expected_region and sample.located and sample.region != expected_region:
                    sample = replace(sample, fix=False, region=None, x=None, y=None,
                                     m_per_px=None, heading=None, score=None)
                if sample.located and not self._hud_saved and self._game_lang in game_locale.SERVERS:
                    self._feedback("hud", self.next_frame())
                    self._hud_saved = True
                debug.sample = sample
                live.publish(lambda: debug.snapshot(self))
                return sample

            self._state = state
            self._close_map_ui()
            if self._wheel_requested() and self._prepare_mounts(state):
                return
            if self.config.get(LEVEL_REPEAT, False):
                self._level_repeat_test(state)
                return
            calibration = any(self.config.get(key) for key in (
                "高度标定(调试)", "前进爬升对照(调试)", "低头测高实验(调试)", "仅校准转向"))
            route = None
            if not calibration:
                if full:
                    bind_region(self._replay_plan[0] if self._replay_plan else FULL_REGIONS.get(self.config.get("整图地图")))
                elif not auto:
                    route = Route.load(self.config.get("路线文件"))
                    bind_region(route.region)
            can_blind_transfer = full or (route is not None and self.config.get("自动传送到起点"))
            if not (can_blind_transfer and self._cross_target):
                self._ensure_located(state, required=not can_blind_transfer)
            if self.config.get(AI_SWITCH):
                try:
                    self.ai_open("user_data/ai_control", allow_paid=False)
                    self._ai_on = True
                    self.log_info("AI 操控通道已随跑图开启")
                except BlockingIOError:
                    self.log_info("AI 操控通道已被占用，本次跑图不开")
            if self.config.get("高度标定(调试)"):
                self._calibrate_climb(state)
            if self.config.get("前进爬升对照(调试)"):
                self._calibrate_climb(state, paired=True)
                return
            if self.config.get("低头测高实验(调试)"):
                self._look_down_test(state)
                return
            if self.config.get("仅校准转向"):
                value = calibrate_turn(state, self._hold_forward, self._pixels, self.sleep)
                self.config[SENSITIVITY] = round(value, 3)
                self.log_info(f"转向校准完成，已保存 {value:.3f} 像素/度。关闭「仅校准转向」即可跑图")
                return
            if auto:
                from src.kibo import susu
                data = susu.load()
            if route is None and not (auto or full):
                route = Route.load(self.config.get("路线文件"))
                bind_region(route.region)
            from src.kibo.boundary import MARGIN_M, clip_route
            from bsm.render import METERS_PER_PIXEL
            clipped_points = []
            original = list(route.waypoints) if route and route.source == "planned" else []
            if route and route.source == "planned" and route.region in METERS_PER_PIXEL and (dropped := clip_route(route, METERS_PER_PIXEL[route.region])):
                kept = {id(p) for p in route.waypoints}
                clipped_points = [(i, p) for i, p in enumerate(original, 1) if id(p) not in kept]
                self.log_info(f"路线有 {dropped} 个点在地图红色边界外或离边界不到 {MARGIN_M:.0f} 米，已跳过")
            if route:
                from src.kibo.planner import flight_edge_check, safe_drawing
                scale = METERS_PER_PIXEL[route.region]
                allowed = flight_edge_check(route.region, scale)
                if route.source == "drawn":
                    route.waypoints = [point for _, stroke in route.strokes()
                                       for point in safe_drawing(stroke, scale, allowed, follow_line=True)]
                else:
                    route.waypoints = safe_drawing(route.waypoints, scale, allowed)
            sensitivity = float(self.config.get(SENSITIVITY))
            if not 0 < sensitivity <= 1000:
                raise ValueError("转向灵敏度需大于零且不超过 1000 像素/度")
            flying = self.config.get("骑乘方式") != "不骑乘"
            avoid = self.config.get("启用避障") and flying
            self._avoid = bool(avoid)  # 开避障时脱困只在步行状态发生：跳跃侧移，不上坐骑
            def remount():
                if state().mounted is True:
                    self._tap("t", .08)
                    self.sleep(.6)
                return self._mount()

            cycler = None
            if self.config.get("跑图时循环扫描"):
                cycler = ScanCycler(self.config.get("切人键").split(","),
                                    float(self.config.get("切人间隔(秒)")))

            self._combat_next = 0.0
            self._bosses = None
            sense = WallSense()
            self._reset_wall = sense.reset
            gray = None
            archive = _WallArchive(self._recorder) if visual else None

            def scan_tick(sample):
                nonlocal gray, archive, observed_ground
                self._route_notice(sample)
                # 切人即扫描；掉坐骑由导航统一处理（上不了坐骑时会先步行）。
                if cycler:
                    for _, key in cycler.tick():
                        self._tap(key, .08)
                        if getattr(self, "_owner_replay", False):
                            self._pending_scan = service, sample
                        else:
                            service.record_scan(sample)
                self._combat_tick(state, sensitivity)
                if flying and self._takeoff_if_landed(sample):
                    flight.record_ground_level(observed_valid, observed_level)
                    flight.terrain_xy = (sample.x, sample.y) if observed_valid else None
                    observed_ground = flight.grounded
                    route_event("landed", sample.region, sample.x, sample.y)
                if flying:
                    self._visual_height_tick(sample)
                if visual:
                    frame = self.frame
                    gray = thumbnail(frame) if frame is not None and frame.size else None
                    if archive is not None and gray is not None:
                        try:
                            archive.write(gray, time.monotonic(), sample, self._holding)
                        except OSError as error:
                            self.logger.warning(f"预判缩略图写入失败：{error}")
                            archive = None
                if recording and self._recorder is not None:
                    try:
                        self._recorder.tick(sample, self.frame, seg=seg_label, target=target_index)
                    except Exception as e:
                        self.logger.warning(f"录像写入失败：{e}")

            segment_index = segment_total = 1
            plan_counts = []
            segment_offsets = {}
            last_skip_count = 0
            reached = 0
            seg_label = None
            round_index = 0
            target_index = None

            def progress(lap, index):
                nonlocal target_index, last_skip_count, reached
                debug.detour = None
                debug.blocked = False
                if index == 0:
                    reached = 0
                elif target_index is not None and len(self._skipped) == last_skip_count:
                    reached += 1
                last_skip_count = len(self._skipped)
                target_index = index
                service.set_progress(index, segment_index, segment_total,
                                     plan_counts or [len(route.waypoints)], reached=reached)
                if index == len(route.waypoints):
                    return
                head = seg_label or f"第 {round_index + lap + 1} 圈"
                self.info_set("进度", f"{head} · 点 {index + 1}/{len(route.waypoints)}")

            def wall_sample(sample, continuous, now):
                if not continuous:
                    sense.reset()
                if gray is None or time.monotonic()-self._refresh_paused-now > .6 or not self._holding:
                    sense.reset()
                    return False
                return sense.update(gray, now, sample.x, sample.y, sample.m_per_px, sample.heading)

            def route_event(kind, region, x, y):
                if kind in ("L1", "L2", "L3", "narrow", "wall_ahead"):
                    debug.blocked = True
                if self._recorder and kind in ("probe", "landed"):
                    self._recorder.flight(calibration_event=kind)
                if kind in {"takeoff_start", "takeoff_end"}:
                    self.log_info("起飞爬升开始" if kind == "takeoff_start" else "起飞爬升结束")
                else:
                    touch = getattr(self, "_last_touch_spot", None)
                    if (kind == "narrow" and touch and touch[0] == region
                            and time.monotonic() - touch[3] <= 90):
                        add_probe_avoid(*touch[:3])
                        debug.avoid += (touch[:3],)
                        self._last_touch_spot = None
                        self.log_info("下探落地后进了窄缝：记下这个下探点，以后附近不再下探")
                    service.add_route_event(kind, region, x, y)
                    if self._recorder and kind in ("L1","L2","narrow") and target_index:
                        a,b = route.waypoints[target_index-1:target_index+1]
                        self._recorder.route_obstacle(kind, region, (a.x,a.y), (b.x,b.y),x,y)

            egg_points = {}
            next_distance = 0.

            def marker_height(sample, grid, flight):
                nonlocal next_distance
                now = time.monotonic()
                if now < next_distance:
                    return
                next_distance = now + 5.
                try:
                    labels = self.ocr(.15, .15, .85, .82) or ()
                except Exception:
                    labels = ()
                distances = [int(m[1]) for box in labels
                             if (m := re.fullmatch(r"奇波蛋\s*(\d{1,3})\s*[m米]", box.name.strip(), re.I))]
                if distances:
                    debug.note_boxes(self.executor._last_frame, self.executor._last_frame_time,
                                     hint_boxes(labels, ("奇波蛋",)))
                if len(distances) != 1 or not 5 <= distances[0] <= 120:
                    flight.last_anchor = None
                    return
                if sample.region not in egg_points:
                    from src.kibo.sweep_store import region_index
                    from src.kibo import susu
                    egg_points[sample.region] = [(p.x, p.y) for p in region_index(susu.load(), sample.region).points
                                                 if p.category == "奇波蛋"]
                flight.correct_marker(distances[0], (sample.x, sample.y), sample.m_per_px,
                                      egg_points[sample.region], lambda x,y: grid.point(x,y)[0])

            settings = _flight_settings(self)
            flight = FlightHeight(float(self.config.get("巡航离地高度(米)", 50)),
                                  float(settings.get(mounts.UP, 8)), float(settings.get(mounts.DOWN, 8)))
            # 接手已经在飞的坐骑时，避免将未知高度当作地面再整段起飞。
            flight.height = flight.target
            # 刚传送落地（段首传送在这之前完成）：从地面算起，触地时间接上，覆盖才有可信高度。Claude 2026-12-08（v3 实跑已扫一直 0）
            mark = getattr(self, "_ground_mark", None)
            if mark is not None and time.monotonic() - mark <= 30:
                flight.height = 0.
                flight.grounded = 1
                flight.ground_time = mark
                flight.teleport_pending = True
            self._flight = flight if flying else None
            def record_navigation(**fields):
                debug.flight_event(fields)
                if self._recorder:
                    self._recorder.flight(**fields)

            watch_pitch = flying and self.config.get(PITCH_WATCH, False) and int(settings.get(mounts.LEVEL) or 0) > 0

            def straight_controls():
                last = max(self._forward_since, getattr(self, "_last_route_turn", -math.inf))
                if watch_pitch:
                    if self._pressed.intersection(("space", "ctrl")):
                        return False
                    last = max(last, getattr(self, "_last_vertical_input", -math.inf))
                return self._holding and time.monotonic() - last >= 1.

            nav = Navigator(state, lambda deg: self._pixels(deg * sensitivity),
                            self._hold_forward, self._recover, self.sleep, lambda: time.monotonic() - self._refresh_paused,
                            self._diagnostic if full else self.log_info,
                            on_tick=scan_tick, leave_city=self._leave_city,
                            wall_sample=wall_sample if visual else None,
                            route_event=route_event,
                            vmg_enabled=self.config.get("前进效率受阻判定(试验)", False),
                            straight_controls=straight_controls,
                            pitch_relevel=self._level_camera if watch_pitch else None,
                            taboo_enabled=self.config.get("受阻禁区绕行(试验)", False),
                            over_water=over_water,
                            record_flight=record_navigation,
                            terrain=approved_terrain if self.config.get("地形提前爬升", True) else None,
                            avoidance=bool(avoid),
                            climb=(lambda seconds: self._tap("space", seconds)) if flying else None,
                            reverse=lambda seconds: self._tap("s", seconds), mount=remount,
                            flight=flight if flying else None, descend=self._hover_descend,
                            status=service.set_flight_status, marker=marker_height,
                            sensitivity=float(self.config.get("受阻灵敏度")),
                            tick=float(self.config.get("纠偏间隔(秒)")),
                            arrive_m=float(self.config.get("到点半径(米)")),
                            on_frozen=lambda: setattr(MapService.instance(), "restart_requested", True))
            def scan_near(sample):
                book = ledger(sample.region)
                return any(key not in book.scanned and dist((sample.x, sample.y), xy) * sample.m_per_px <= SCAN_REACH_M
                           for key, xy in book.targets.items())

            if nav.terrain:
                nav.lookahead = lambda region: approved_terrain(region) or height_levels(region)
            nav.cruise_descend = lambda seconds: self._tap("ctrl", seconds)
            nav.arrival_floor = lambda sample, points: _arrival_floor(flight, sample, points, self.log_info)
            nav.scan_ahead = lambda sample, points, lead: TouchProbe.target_ahead(
                sample, points, ledger(sample.region), lead, SCAN_REACH_M)
            nav.scan_near = scan_near
            nav.camera_level = lambda: bool(getattr(self, "_camera_leveled", False))
            nav.camera_flat = lambda: self._level_camera(owner=False) if vars(self).get("_owner_pitch_px") else None
            debug.nav = nav
            probe = TouchProbe()
            self._probe_ground_recorded = False
            if flying and self.config.get("按需点地校准高度", True):
                nav.touch_probe = lambda sample, path, index: self._touch_probe(
                    probe, nav, sample, path, index, ledger(path.region))
            from src.kibo.coverage import Coverage, save as save_coverage
            from src.kibo.minimap_cloud import CloudWatch
            from src.kibo.sweep_store import region_index
            from src.kibo import susu
            from bsm.calibrate import prior_circle
            summary = self._run_summary = RunSummary()
            watch = CloudWatch()
            cloud_white = cloud_drop = 0.

            def ledger(region):
                if region not in ledgers:
                    ledgers[region] = Coverage(p for p in region_index(susu.load(), region).points
                                               if p.category == "可捕捉奇波")
                return ledgers[region]

            def cloud(sample):
                nonlocal cloud_white, cloud_drop
                frame = self.frame
                if frame is None:
                    return 0
                h,w = frame.shape[:2]
                x,y,r = map(int, prior_circle(w,h)[:3])
                roi = frame[max(0,y-r):y+r,max(0,x-r):x+r]
                if not roi.size:
                    return 0
                level, cloud_white, cloud_drop = watch.observe(roi, sample.located)
                return level

            hints = flying and self.config.get("地势提示(试验)", False)
            # 整图模式下 route 每段才载入，这里还是 None：在 observe 里按当段区域取（flight_zones 有缓存）。Claude 2026-12-09
            observed_ground = 0
            observed_valid, observed_level = False, 255

            def ground_scan(sample, teleport=False):
                if sample.region == route.region:
                    self._observe_landing(ledger(route.region), flight, route.region, state, teleport)
                else:
                    flight.bound.invalidate()
            self._ground_scan = ground_scan

            def observe(sample, valid, severity):
                nonlocal observed_ground, observed_valid, observed_level
                now = time.monotonic()
                age = now-flight.anchor_time if flight.anchor_time is not None else None
                new_ground = observed_ground != flight.grounded
                observed_ground = flight.grounded
                # 新芽山谷层级颜色噪声大（50 px 内 0→255→4→0），只用审核过的地形判可信（v5 实测，Claude 2026-12-08）
                grid = approved_terrain(route.region) if valid and flying else None
                level = grid.point(sample.x, sample.y)[0] if grid is not None else 255
                observed_valid, observed_level = valid, level
                if new_ground:
                    flight.record_ground_level(valid, level)
                if not valid:
                    flight.last_bad_fix = now
                    flight.motion_samples = ()
                if grid is not None:
                    speeds = [v for t, v in nav.speeds if 0 <= nav.clock()-t <= 10]
                    straight = (self._holding and sample.mounted is True
                                and now - self._forward_since >= 2
                                and now - getattr(self, "_last_route_turn", -float("inf")) >= 2)
                    flight.track_speed(now, (sample.x, sample.y), sample.m_per_px,
                                       median(speeds) if speeds else None, straight)
                    flight.track_terrain(grid, (sample.x, sample.y))
                elif sample.located and sample.region != route.region:
                    # 只有换区才打断。短暂定位丢失不打断：下一个有效点会沿 crossed_levels 补查中间格
                    # （v4b 实跑：一次定位抖动就让整段 314 行都不可信）。Claude 2026-12-08
                    flight.ground_continuous = False
                    flight.terrain_xy = None
                airborne = flying and sample.mounted is True and not flight.awaiting_takeoff
                if valid and airborne:
                    flight.bias_context = route.region, WATER_PROBE and over_water(route.region, sample.x, sample.y)
                elif flight.bias_context and flight.bias_context[0] != route.region:
                    flight.bias_context = None
                height = flight.cruise_height if airborne else None
                trusted = None
                if (airborne and grid is not None and flight.ground_level is None
                        and backfill_ground_level(flight, now, valid, level)):
                    observed_ground = flight.grounded
                labels = flight_zones(route.region)
                zone = flight_zone(labels, sample.x, sample.y) if valid else 0
                if hints and labels is not None:
                    # 「前方进高山 +30 米」实测伤覆盖（fls 第 2/3 段 98→86%、98→88%，下探 16 秒≈130 米），关掉；
                    # 只保留「高山→平原让高度失效」。GPT/Gemini 2026-12-09 第二轮一致建议。Claude
                    climb = False
                    was_climbing = flight.terrain_climb
                    if flight.note_zone(route.region, zone, climb):
                        self.log_info("从高山飞进平原，高度需重新校准")
                    if climb and not was_climbing:
                        self.log_info("前方航线进入高山，提前提高巡航高度")
                if valid:
                    flight.note_position((sample.x, sample.y), sample.m_per_px)
                if airborne and (grid is None or flight.ground_level is not None):
                    trusted = flight.observed_height(now, valid, level)
                probe.observe(now, airborne and valid, trusted)
                xy = (sample.x,sample.y) if valid else None
                bound = flight.bound.advance(now, route.region, xy, sample.m_per_px, zone)
                estimate = height
                if nav.owner_replay:
                    estimate = ledger(route.region).replay_height(now, airborne, self._report_height)
                ledger(route.region).observe_bound(now, xy, sample.m_per_px, bound if airborne else None,
                                                   estimate, route.region, grid, labels)
                debug.observe(route.region, ledger(route.region), zone, trusted is not None)
                debug.blocked = False
                if self._recorder:
                    self._flight_row = dict(region=route.region, located_fix=bool(valid), x=sample.x, y=sample.y,
                        edge=[(p.x,p.y) for p in route.waypoints[target_index-1:target_index+1]] if target_index else None,
                        ground_time_age=now-flight.ground_time if flight.ground_time is not None else None,
                        ground_level=flight.ground_level, terrain_level=level, ground_continuous=flight.ground_continuous,
                        replay_visual_height=estimate if nav.owner_replay else None, height=height, height_integral=flight.height if airborne else None,
                        height_bound=bound if airborne else None, height_trusted=trusted is not None,
                        anchor_age=age, w=self._holding, space="space" in self._pressed,
                        ctrl="ctrl" in self._pressed, cloud=severity, white=cloud_white, clarity_drop=cloud_drop)
                    if nav.vmg:
                        self._flight_row.update(eta_vmg=nav.vmg.eta, v_nom=nav.vmg.nominal)
                    if nav.taboo:
                        self._flight_row["active_taboo_zones"] = nav.taboo_rows(nav.clock())
                    self._recorder.flight(**self._flight_row)

            def flush(region):
                self.log_info(f"{seg_label or region}结束，检测到「当前无法切换角色」{self._switch_count} 次")
                self._switch_count = 0
                if self._recorder and region in ledgers:
                    save_coverage(self._recorder.folder, ledgers)
                    book = ledgers[region]
                    est = len(book.estimate.scanned | book.scanned) if book.estimate is not None else len(book.scanned)
                    if book.replay:
                        self.log_info(book.replay_report())
                    else:
                        self.log_info(f"{region} 已扫 {len(book.scanned)}（按估计高度 {est}），共 {len(book.targets)} 个目标，"
                                      f"本段按上界确认 {len(book.segment_scanned)}")
                    book.segment_scanned.clear()
                    book.interrupt()
                    self._flight_row = None
            self._save_coverage = flush
            def record_gap(index, reason):
                if route is None or not 0 <= index < len(route.waypoints):
                    return
                point = route.waypoints[index]
                summary.gap(route.region, seg_label or route.name, index+1, point, reason)
                ledger(route.region).skipped.append(dict(segment=seg_label, index=index+1,
                                                        x=point.x, y=point.y, reason=reason))
            self._record_gap = record_gap

            def skip_point():
                record_gap(target_index,"原地脱困失败")
                self._note_skip(f"{seg_label or route.name}第 {target_index+1} 点", "原地脱困失败")
            self._coverage_break = lambda: ledger(route.region).interrupt()
            nav.on_skip = skip_point
            nav.owner_forward_key_held = lambda: self.config.get("前进键") in self._pressed
            nav.forward_held = lambda: self._holding
            nav.frame = self.next_frame
            nav.cloud = cloud
            nav.cruise_camera = self._cruise_camera
            nav.relevel = self._level_camera  # 受阻后退时重新放平：仰视/俯视时看不到挡路的东西
            nav.observe = observe

            self._travel_costs = {}
            stopped = False
            def visit(sample):
                nonlocal stopped
                stopped = self._check_kibo(sample, route)
                return stopped

            def register_segment():
                from src.kibo.live_debug import segment_ids
                result = summary.maps[route.region]
                result.segments[seg_label] = "未到段尾"
                targets = ledger(route.region).targets
                if full and (route.region != regions[0] or int(self.config.get("从第几段开始")) <= 1):
                    result.targets.update(targets)
                else:
                    for _, stroke in route.strokes():
                        result.targets.update(segment_ids(tuple((p.x, p.y) for p in stroke),
                                              tuple(targets.items()), METERS_PER_PIXEL[route.region]))

            def finish():
                nonlocal route, seg_label, target_index
                def retry_visit(sample):
                    if visit(sample):
                        summary.stop("已按发现特殊奇波后的设置停止补飞")
                    return False
                def navigate(region, point, label):
                    nonlocal route, seg_label, target_index
                    seg_label = f"补飞 {label}"
                    route = Route(seg_label, region, [point])
                    target_index = 0
                    show_route(route)
                    self.log_info(f"{REGION_NAMES.get(region, region)} {seg_label}")
                    return self._backfill_point(nav, route, state, retry_visit)
                def settle(region, key):
                    # 扫描账本需要连续 1.5 秒；抵达后用新定位观察，不凭到点或等待时长签发确认。
                    book = ledgers[region]
                    previous = None
                    for i in range(4):
                        if key in book.scanned:
                            return
                        if i:
                            self.sleep(.55)
                        fix = state()
                        if (not fix.located or fix.region != region or not fix.m_per_px
                                or fix.mounted is not True or not flying):
                            break
                        stamp = getattr(client, "fix_at", None) or (fix.x, fix.y, fix.heading)
                        if stamp == previous or dist((fix.x, fix.y), book.targets[key])*fix.m_per_px > nav.arrive_m:
                            break
                        previous = stamp
                        retry_visit(fix)
                        severity = cloud(fix)
                        nav.observe(fix, severity < 2, severity)
                    book.interrupt()
                fix = debug.sample
                origin = (fix.region, fix.x, fix.y) if fix and fix.located else None
                # 主人 2026-12-10：按他录制的路线回放时不补扫（补飞会飞离他的线，实跑补飞中又被困）。
                minutes = 0 if vars(self).get("_owner_replay") else self.config.get("跑完后补飞(分钟)", 20)
                if not minutes and vars(self).get("_owner_replay"):
                    self.log_info("按主人录制路线回放：不补飞")
                summary.backfill(minutes, ledgers, navigate,
                                 lambda x, y: Waypoint(x, y, mount=flying), origin, settle)
                if ledgers:
                    save_coverage(self._recorder.folder, ledgers)

            if full:
                from src.kibo.route_optimizer import RouteOptimizer
                from src.kibo.route import avoid_field_obstacles
                here = state()

                def run_segment(region, k, total, path):
                    nonlocal seg_label, route  # progress()/录像都读外层的 route 和 seg_label
                    nonlocal segment_index, segment_total, target_index
                    self._segment_failed = None
                    target_index = 0
                    segment_index = segment_offsets[region] + k
                    segment_total = len(plan_counts)
                    probe.attempts = probe.misses = 0
                    probe.unknown_since = None
                    route = Route.load(path)
                    seg_label = f"{REGION_NAMES[region]} 第 {k}/{total} 段"
                    if route.region != region or not route.waypoints:
                        raise ValueError(f"{path.name} 的区域与分段不符或没有途径点")
                    original = list(route.waypoints)
                    if clip_route(route, METERS_PER_PIXEL[route.region]):
                        kept = {id(point) for point in route.waypoints}
                        for i, point in enumerate(original, 1):
                            if id(point) not in kept:
                                summary.gap(region, seg_label + "原路线", i, point, "边界裁剪", safe=False)
                        dropped = "、".join(str(i) for i, point in enumerate(original, 1) if id(point) not in kept)
                        if not kept:
                            register_segment()
                            raise RuntimeError("全部点位于边界外或安全距离内")
                        self._note_skip(f"{seg_label}原路线第 {dropped} 点", "边界裁剪")
                    def segment_failed(_, reason):
                        for i in range(target_index or 0, len(route.waypoints)):
                            record_gap(i, reason)
                    self._segment_failed = segment_failed
                    summary.maps[region].segments[seg_label] = "未到段尾"
                    self._report_heights, self._report_height = [], None
                    replay = bool(route.actions) or route.replay
                    self._owner_replay = replay
                    self._owner_region = route.region if replay else None
                    self._owner_horizon = route.horizon if replay else None
                    if not replay:  # 主人录制路线转换时已经避过障碍，不再按自动跑图的经验改线
                        avoid_field_obstacles(route, METERS_PER_PIXEL[region])
                    register_segment()
                    plan_counts[segment_index-1] = len(route.waypoints)
                    self.log_info(f"{seg_label}：{path.name}，{len(route.waypoints)} 个点")
                    show_route(route)
                    self._hold_forward(False)
                    if self._mounted() is True:  # 已在坐骑上不会再走 _mount，也要放平视角
                        self._level_camera()
                    begin = 0
                    while True:
                        try:
                            self._segment_start(replace(route,waypoints=route.waypoints[begin:]), state)
                            self._check_approach(route, begin, state)
                            break
                        except RuntimeError as error:
                            if self._transfer_failures >= 5:
                                raise
                            record_gap(begin,str(error))
                            self._note_skip(f"{seg_label}第 {begin+1} 点", str(error))
                            begin += 1
                            target_index = begin
                            if begin == len(route.waypoints):
                                return True
                    if state().mounted is not True:
                        nav.initial_denial = self._mount() in (MOUNT_DENIED, MOUNT_FAILED)
                    self._finish_transfer_timing(state)
                    self._walk_with_transfers(nav, route, 1, visit, progress, True, state,
                                              lambda: stopped, begin, seg_label, keep_stops=True)
                    if not stopped:
                        progress(0, len(route.waypoints))
                        summary.maps[region].segments[seg_label] = "到段尾"
                    return not stopped


                regions = self._full_regions(here.region if here.located else self._last_known_region())
                for region in regions:
                    ledger(region)
                    segment_offsets[region] = len(plan_counts)
                    for path in self._full_segments(region):
                        part = Route.load(path)
                        clip_route(part, METERS_PER_PIXEL[region])
                        plan_counts.append(len(part.waypoints))
                # 回放玩家自己的录制：不拿跑图录像去改他的线
                optimizer = _NoOptimizer() if self._replay_plan else RouteOptimizer(log=self.log_info)
                if self._run_full(regions, run_segment, optimizer):
                    finish()
                    self.log_info("整图已跑到末段，部分点段已跳过" if self._skipped else "整图全部跑完", notify=True)
                return
            laps = int(self.config.get("循环次数"))
            for round_index in range(laps):
                if auto:
                    route = self._auto_route(state, data)
                    if route is None:
                        break
                if not route.waypoints:
                    raise ValueError("路线没有途径点")
                seg_label = f"{route.name} 第 {round_index+1} 圈"
                register_segment()
                if not round_index:
                    for i, p in clipped_points:
                        summary.gap(route.region, seg_label + "原路线", i, p, "边界裁剪", safe=False)
                if route.source == "drawn":
                    nav.drawn_allowed = allowed
                show_route(route)
                teleported = self.config.get("自动传送到起点") and self._teleport_to_start(route, state)
                if state().mounted is not True:
                    nav.initial_denial = self._mount() in (MOUNT_DENIED, MOUNT_FAILED)
                self._finish_transfer_timing(state)
                self._check_approach(route, 0, state)
                self._walk_with_transfers(nav, route, 1, visit, progress,
                                          auto or teleported, state, lambda: stopped, keep_stops=auto)
                flush(route.region)
                if stopped:
                    break
                summary.maps[route.region].segments[seg_label] = "到段尾"
            if not stopped and summary.maps:
                finish()
        except LaunchPaused:
            return
        except (ValueError, RuntimeError, OSError) as error:
            self._diagnostic(f"跑图停止：{error}")
            raise
        finally:
            summary, self._run_summary = self._run_summary, None
            self._segment_failed = None
            self._debug = None
            live.clear()
            self._ground_scan = None
            self._coverage_break = self._record_gap = self._save_coverage = None
            if full:
                self.log_info("本轮跳过：" + ("；".join(self._skipped) or "无"))
            service.set_route(None)
            if self._took_over:
                if self._holding and not (summary and summary.cancelled):
                    self._release_forward_hard()
                else:
                    self._force_release(self.config.get("前进键", "w"))
                    self._holding = False
            self._refresh_enabled = False
            self._stop_child()
            if self._ai_on:
                self._ai_on = False
                self.ai_close()
            if self._recorder is not None:
                try:
                    if summary and summary.maps:
                        summary.write(self._recorder.folder, ledgers, REGION_NAMES, self.log_info)
                except OSError as error:
                    self.log_info(f"跑图总结写入失败：{error}")
                finally:
                    self._recorder.close()
                    self._recorder = None
