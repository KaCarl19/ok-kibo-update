import ctypes
import time
import json
from collections import deque, namedtuple
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from functools import lru_cache
from itertools import combinations

import numpy as np
from threading import Event, RLock, Thread, Timer
import re
import struct
import threading
from dataclasses import dataclass, replace
from types import SimpleNamespace
import math
from math import dist
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from ok import BaseTask

from src.kibo.game_launcher import MONTHLY, LaunchPaused, SignedOut, UpdateRequired, korean_here, own_running, title_screen
from src.kibo import account, capture_plan, catch_skips, chest_book, day_plan, game_locale, game_version, helpers_alive, kicked, live_height, mounts, no_go, pc_look, plain_words, scan_auto, scan_range, server_trial, server_words, servers, speed_gauge, standing, tested
from src.kibo.live_debug import RouteDebug, hint_boxes, live
from src.kibo.json_file import replace_json
from src.kibo.apmap_client import DEFAULT_URL, APMapClient
from src.kibo.scan import ScanCycler
from statistics import median
from src.kibo.route import (FLY_WALL_BUDGET_M, SCAN_REACH_M, PROBE_RETURN_CAP_M, HIT_MARGIN_M,
                            TELEPORT_CAP_M, TELEPORT_SPOT_RADIUS_M, OWNER_TAKEOFF_M,
                            PROBE_RETURN_MARGIN_M)
from src.kibo.stuck_points import STATIC_FLIGHT_SPOTS, load_avoid
from src.kibo.route import (fit_climb, fit_climb_pair, TouchProbe, FlightHeight, MOUNT_DENIED, UNKNOWN_ZONE,
                            MOUNT_FAILED, Waypoint, flight_zone, flight_zones)
from src.kibo.wall_sense import WallSense, thumbnail
from src.tasks.AIControlTask import AIControlMixin, _met, know_server, use_digits
from src.kibo.ai_control import Paying, foreign_paid, lock as file_lock
from src.kibo.egg_pick import GATHER
from src.kibo.camera import PIECES, move_mouse_relative, push_view
from src.kibo.camera_pitch import FLY_SHARE, HALF_TAN, LIMIT_DEG, RATE, View, view_of
from src.kibo import game_settings
from src.tasks import city_hands, deaf_hands
from src.kibo.flight_motion import DOUBLE_TAP_S, HANG, summon_hold
from src.kibo.flight_rates import ClimbProof, Pace
from src.kibo.records import BEIJING, RecordBook
from src.kibo.run_summary import BACK, CLOSED, FOUND, TIME_UP, UNCLEAR, Look, RunSummary
from src.kibo.terrain import approved as approved_terrain, height_levels
from src.kibo.route import OBSTACLE_MERGE_M, OWNER_TREE_SPOTS, load_obstacles, merge_obstacles, obstacle_projection
from src.kibo.route import hover_gain, without_repeats
from src.kibo.route import BUNDLED_OBSTACLES
from src.kibo.route import (DIRECTION_SETTLE_S, MotionDirection, Navigator, Route, TransferRemainder,
                            angle_diff, bearing, calibrate_turn, cruise_turn, route_transfer)

SENSITIVITY = "转向灵敏度(像素/度)"


TAKEOFF_REVERIFY_S = 8
TAKEOFF_SPOT_M = 15
TAKEOFF_TRAP_M = 40


def _foreign_flight_hud(task, frame, text=""):
    if getattr(task, "_game_lang", None) not in game_locale.SERVERS or frame is None:
        return False
    # 已读到起飞字样但未能确定状态时，不用过渡帧的旧键帽反向确认飞行。
    if "起飞" in "".join(text.split()):
        return False
    # GPT：Space、Ctrl 和四个单键帽同时出现才是飞行提示，速度表单独无法区分悬停和落地。
    from bsm.mount import detect_flight_keycaps
    return detect_flight_keycaps(frame[:, :, :3], frame.shape[0])


def _same_takeoff_spot(a, b, scale, radius):
    if a[0] != b[0]:
        return False
    return None in (*a[1:], *b[1:]) or dist(a[1:], b[1:]) * scale <= radius


FAR_TRANSFER_M = 3000  # 1500 米时 fls 第 14 段第 8 点脱困找不到传送点只能跳过（2026-12-09），飞 3 公里约 3 分钟也比跳点好
GAME_LOST_WORDS = ("连接已断开", "网络已断开", "与服务器断开", "网络连接失败", "连接超时", "重新连接", "返回登录")
MAX_GAME_RECOVERY = 2
# 家园里派去干活的奇波饿了，提示里也写「饱腹值不足」，和坐骑没有关系。客户端原文：「奇波饱腹值不足，不能工作」「奇波的饱腹值不足，请先补充奇波餐桌」
HOME_HUNGRY = re.compile(r"奇波的?饱腹|饱腹.{0,12}(工作|餐桌)")
SNACKS_OUT = re.compile(r"零食袋.{0,9}不足")
CARD_LOOK_S = 1.5   # 4 点弹窗开着的时候，隔多久认一眼是不是月卡、奖励画面
BOX_EVERY_S, BOX_READ_S = 1.2, 4.           # 定不了位的时候，隔多久看一眼有没有「退出登录」的框；像是有、认了字又不是的，隔多久再认


class Rejoined(RuntimeError):
    """游戏掉线，已经接回大世界了。手上做到一半的接不上，这一段从头来，不算失败。"""


class SwitchedAway(RuntimeError):
    """开着大地图的时候用户切出去过。地图可能被他动过，先前认出来的位置一个都不能再点，从头再传。"""


class Covered(RuntimeError):
    """要点的地方盖着别的程序的窗口，没有点。"""


class NoHeadway(RuntimeError):
    """这一段一直被困，传送了几回都没往前走。换一段；连着两段都这样，整趟停。"""


class NoMount(RuntimeError):
    """连着几次都没召出坐骑。换一段；连着两段都这样，整趟停：别的段多半也一样。"""


class _Leaves:
    """这次传送里切出去过几回。框架每 0.2 秒看一次游戏在不在最前面，变了就来叫它：认字、配地图要一两秒，
    那时切走又回来的，到了要点的时候已经看不出来了。map 是打开大地图那一刻的回数，没开着地图是 None。"""

    def __init__(self):
        self.count, self.map = 0, None

    def on_visible(self, visible):
        self.count += not visible


def _check_route_active(task):
    """撤销授权、取消或超时后只允许清理，不能再次启动或补发输入。号被退出来了也一样：一个键都不许再发。"""
    if (out := vars(task).get("_out")) is not None:
        raise type(out)(str(out))
    watch = vars(task).get("_stall")
    if watch is not None and (watch.fired or watch.stopped or not getattr(task, "enabled", True)
                              or task.config.get("我已了解键鼠模拟的封号风险") is not True):
        raise LaunchPaused("跑图已停止或授权已撤销")


AWAKE, SCREEN_ON = 0x80000003, 0x80000002       # Windows：屏幕和系统都别睡；只有屏幕不许关，框架跑着的时候就是这样（ok.util.process）


def _stay_up(state):
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(state)
    except Exception:
        pass                                    # 问不动 Windows 也照跑


@contextmanager
def _awake():
    """跑的时候不让电脑自己睡：一趟四十多分钟，没人碰鼠标。只认叫它的这个线程，框架随后自己会放开。"""
    _stay_up(AWAKE)
    try:
        yield
    finally:
        _stay_up(SCREEN_ON)


def _rest_motion(task):
    if (watch := vars(task).get("_stall")) is not None:
        watch.rest()
BOSS_AVOID_M = 60  # 首领周围禁飞半径（米）
TURN_NOTE_DEG = 5  # 转这么多度以上才写进跑图记录
WAIT_STEP_S = 1.5  # 等落地时，隔多久看一眼最多算等了这么久
LAND_S, LOAD_S, AFTER_LOAD_S = 90, 300, 50  # 等落地最多多久；真在加载、取不到画面的，最多多久；加载完一般再留多久认落点（快到上限才加载完的不够这么久）
EGG_S = 20.  # 到了蛋巢旁边，捡一个蛋大约多久
LOOK_DOWN_PX = 1500  # 镜头往下压这么多，从哪开始都到底
WHEEL_HOLD = 3.6  # 长按 T 开轮盘最长按住多久（秒）；子会话里轮盘 1.3–1.9 秒才展开稳定
AUTO_PLAN = "自动规划未扫奇波"
FULL_MAP = "整图全覆盖"
LEFT_ONLY = "只飞今天没看过的"            # 「让软件规划」：照整图那样飞，飞的是现排的（sweep_plan.left_files）。界面开始那一下借上，跑完还回去
LOOKS_ONLY = "只去看没看清的"            # 照整图那样飞，可是一段路线都不飞，只回头看没看清的特殊奇波。同样是界面借的
MY_REPLAY = "回放我的录制"  # 玩家用「录制路线」飞一遍，这里照着复现（主人 2026-12-12）
MESH_ROUTE = "自主网格"
MESH_ENTRY_SMOKE = "单入口冒烟"
EGGS = "去捡蛋"             # 知道有蛋的蛋巢一个一个飞过去捡（docs/spec/eggs.md）
EGGS_AFTER = "跑完顺便捡蛋"
CLEAR = "被奇波缠上先打掉"  # 捡蛋、捡宝箱的时候（src/tasks/clear_hands.py）
BAG_FULL = 3                # 连着几个巢按了 F 都没捡起来，就当蛋的背包满了
BAG_SAYS = f"连着 {BAG_FULL} 个蛋按了 F 都没捡起来，多半是蛋的背包满了。请看一眼，清一清再来捡"
CHESTS, ON_MIMIC = "去捡宝箱", "碰到宝箱怪"      # 每天轮换的宝箱一处一处飞过去看（docs/spec/chests.md）。这几个名字 actions.py 里有同样的一份
FELL_WITHIN_S, FELL_MOST = 3600., 3        # 这么久以内全队倒下这么多回，就不再自己复苏接着跑
MIMICS = {"leave": "不管它", "catch": "特殊的就抓"}          # 普通的宝箱怪两样都是跑开。以前存着的「打掉」「抓」认不出，当「不管它」
CHESTING, CATCHING = ("first_r2", "捡宝箱"), ("first_r2", "抓宝箱怪")      # 第一次用要点头，记在 consent 里
CLEARING = "first_r2", "打掉缠上来的奇波"      # 单独一条：没点过这一条的，捡蛋、捡宝箱照旧，只是不还手
PICKS = {day_plan.CHEST: "捡宝箱", day_plan.EGG: "捡蛋"}
HUNT = "反复打一种奇波"     # 照单子轮着打群落，等特殊奇波刷出来（docs/spec/hunt.md）
GOTO = "去一个地方"         # 飞到说好的那一处停下（docs/spec/goto.md）
FLOWN = FULL_MAP, MY_REPLAY, AUTO_PLAN, EGGS, CHESTS, HUNT, GOTO      # 要骑着坐骑飞的几种，见 _ride_to_fly
ENTRY_ARRIVAL_RADIUS_M = 4.0
MESH_SOURCE = "mesh"
FULL_REGIONS = {"新芽山谷": "xysg", "弗利斯城邦": "fls"}
BOTH_MAPS = "两图都跑"
FOUND_ONE = "发现了特殊奇波，照你选的停下了"         # 「发现后」选了「记录并停止」，写在总结开头
REGION_NAMES = {"xysg": "新芽山谷", "fls": "弗利斯城邦", "xll": "夏露露村"}
ELSEWHERE, NEW_NAMES = "elsewhere", ("镜花洲", "壬阳关", "嘉木泾")        # 大地图顶上写着这几个名字的，是软件还没有的图：认得出不是要去的那张就行。REGION_NAMES 里有了的不算。NEW_NAMES 写空就是老样子
AI_SWITCH = "跑图时开启 AI 操控通道"
GRID_LANDING_GUARD = "智能三维落点校验"
GRID_RECOVERY = "智能三维脱困选路"
TITLE_LOOKS, ENTER_LOOKS = 12, 120      # 自己的桌面上停在标题页：最多看几眼认准「开始旅程」；点了以后最多看几眼等进到大世界，一眼不到两秒
LOCATE_S, LOCATE_LOAD_S = (16., 10.), 30.       # 开跑先等小地图认出人在哪：12-23 起 48 次，认得出的最久 13.2 秒，等满 25 秒的 17 次一次都没成。后一个是反正能传送到起点的，不能再短：没有画面的，定位线程八九秒才自己重开
LAND_WAIT_S, WALK_WAIT_S = 15., 8.       # 跑整张图，传送落地、技能栏稳定以后还认不出位置的，等这么久就自救（以前等到 45 秒）。313 次落地，认得出的最久 13 秒，其余都在 6 秒以内；后一个是往前走过一下以后再等多久
LOADING_S, LOADING_GONE_S = 300., 30.   # 自己的桌面上点开始时游戏还在加载：最多等这么久到标题页；加载时游戏会自己换窗口，没了这么久才算关了
LOADING_BLIND_S = 30.                   # 那时候这么久一张画面都没有的，是截不到，不是在加载：框架 10 秒没有新画面就会重开截图，重开以后头一张马上就有
UNREAD_LOOKS = 30   # 页脚在、按钮上的字一直没读到的，多看几眼：还没加载完的时候也是这样
TITLE_STUCK = 15    # 点了以后连着这么多眼（二十来秒）还是标题页、按钮也还在，就是没点成，不等了
COVER_S, COVER_TELL_S = 20., 8.      # 要点的地方被别的窗口盖着，最多等这么久；等到第几秒还没让开才弹出来说。右下角的提示几秒就自己收了，我们弹的那一条也在那里
NOT_IN_THE_WAY = ("unknown", "loading", "map", "map_filter", "world_map", "teleport", "difficulty", "battle", "boss_battle", "offline", "kicked", "barred", "upkeep", "signed_out")     # 传送没成时停在这些上的不用他关：传送自己开的、一会儿就过去的、别处另外管的
AWAY_TRIES = 10     # 同一次传送最多因为切出去从头来这么多回：有的程序会一直抢焦点，不能没完没了
AUTO_RUN_S = 2.5  # 长按前进键这么久后游戏可能已进入自动前进
BLIP_S, BLIP_UP_S = 2.1, .05     # 自己的桌面上，前进按住这么久就松一下再按：不让它进自动前进，切出去、按停止，一松手人就停
PAUSE_LIFT_S = (0., .4, .8)  # 按暂停后松键的时刻：那一刻任务可能正要按键，过一会儿再松两遍
LEVEL_REPEAT = "放平重复性测试(调试)"
MEASURES = "高度标定(调试)", "前进爬升对照(调试)", "低头测高实验(调试)", "仅校准转向"
MEASURE_ONLY = *MEASURES, LEVEL_REPEAT, mounts.BATCH        # 开着就是只量一次、测一次，不跑路线。界面那边是 window_fixes.TEST_ONLY，有测试对着
PITCH_WATCH = "俯仰漂移看门狗(试验)"
# 主人录制时一直略低头飞（低头前进会持续下降，再按空格补回）。录制画面光流地平线中位：弗利斯城邦 0.375、
# 新芽山谷 0.24（画面高度比例，0.5=水平）；程序放平后为 0.50，同样按空格就一路爬高，撞进飞空艇/风车塔。
# 回放时放平后照主人角度低头，再按视觉测高的地平线闭环微调。约 1100 像素 ≈ 90 度。Claude 2026-12-10
OWNER_HORIZON = {"fls": .375, "xysg": .24}
# 「压到底再上抬 1040」实际是仰视约 13 度：v1.0.8 实跑低头 199/98 像素后地平线 0.47/0.58（目标 0.24/0.375），
# 回放比主人平、少了低头前进的下沉，山地一路偏高（主人 2026-12-13 指出）。回放改用实测的水平点（camera_pitch.LEVEL_DEG）。Claude
LIFT_PIECES, PEEK_S, PEEK_DEG, PRESS_LOOKS = 16, .12, 8., 10  # 放平：往上抬拆成几小下；推完等多久看画面；再推几度看还动不动；压到底最多看几眼
PROOF_DEG, PROOF_LOOKS, LEVEL_TRIES, DEAF_S = 10., 3, 5, .2  # 试着推几度；最多看几眼；不对就从头再压，最多几遍；隔多久再压
RATES_AGAIN_S = 120.  # 镜头转速没量成，至少过这么久再试
GLIDER = "换了几处地方按上升，人都没往上飞。这只坐骑多半只能滑翔（苗鸡、菜鸡就是），不能用来跑图，请在骑乘轮盘里换一只会飞的"
LENS_STUCK = "镜头一直朝着天，放了几次都放不平，换个地方也一样，再飞会一路往上升，先停下了。请看看游戏里的镜头灵敏度，调回默认的 5，再做一次「重新校准」"
LENS_MISSES, LENS_MORE_M = 2, 5.     # 连着这么多处都没量成镜头转得多快：照设置里写的飞，飞高这么多米
OWNER_RELOOK_S = 12.  # 丢定位放平后隔这么久重新放平并低头（原来要等满 90 秒）
PITCH_TRUST, PITCH_SETTLE_S = .7, 2.5  # 画面量俯角：读数至少这么可信，松开升降键至少过这么久
PITCH_AGAIN_S = 20.   # 量出镜头摆偏了就重新放平，但离上次至少隔这么久


# 只认已核对走动位移的素素原站，键与 _last_transfer 一致。换站或新站默认不提前。
_EARLY_LANDING = {("xysg", 2665, 5254), ("fls", 4347, 2483)}


@dataclass
class _TransferWindow:
    name: str
    started: float
    failures: int = 0


def _end_transfer_window(task, confirmed=False):
    window = vars(task).pop("_transfer_window", None)
    if window is None:
        return
    result = "到确认骑乘" if confirmed else "未确认骑乘"
    try:
        task.log_info(f"{window.name}{result}耗时 {time.monotonic()-window.started:.2f} 秒，"
                      f"传送失败 {window.failures} 次")
    except Exception:
        pass  # 不覆盖原异常。


def _hint_category(text, key):
    if "退出骑乘" in text:
        return "退出骑乘"
    if key == "t" and "骑乘" in text:
        return "骑乘"
    if "唤回" in text:
        return "唤回奇波"
    if "召出" in text:
        return "召出奇波"
    return "其他" if text else "无文字"


def _short_capture(task):
    # .1 只缩短 ok 的重试等待，不能中断单次 get_frame；动作前仍须复核实际耗时。自己的桌面上它睡下去就醒不来（next_frame），一眼一眼地看。
    executor = getattr(task, "executor", None)
    if executor is None:
        return task.next_frame()
    KiboRouteTask._see_front(task)
    task._shooting = time.monotonic()            # 取了多久还没回来，_keep_forward 的线程看着
    try:
        return KiboRouteTask._glance(task, .1) if KiboRouteTask._own_desk(task) else executor.next_frame(time_out=.1)
    finally:
        task._shooting = None


def _observe_recall(task, key, before, seconds, *, check=False):
    """T 明确上下骑乘连续两拍一致才提前做终点复核；其余仍等到原截止时间。"""
    from ok.task.exceptions import CaptureBusyException, CaptureException, TaskDisabledException
    started = time.monotonic()
    task._tap(key, .08)
    deadline = time.monotonic() + seconds
    category = "无文字"
    elapsed = hint = None
    opposite = {"退出骑乘": "骑乘", "骑乘": "退出骑乘"}.get(before) if key == "t" and check else None
    streak = 0
    for _ in range(int(seconds / .2)):
        if deadline - time.monotonic() < .35:
            break
        task.sleep(.2)
        if time.monotonic() >= deadline:
            break
        previous, streak = streak, 0
        try:
            frame = _short_capture(task)
        except (CaptureBusyException, CaptureException):
            continue
        if not isinstance(frame, np.ndarray):
            continue
        captured = time.monotonic()
        try:
            boxes = list(task.ocr(.7, .5, 1., .85, frame=frame) or ())
            category = _hint_category("".join(b.name for b in boxes), key)
        except (TaskDisabledException, LaunchPaused):
            raise
        except Exception:
            continue
        if category in ("其他", "无文字"):
            continue
        changed = (category == "召出奇波" if key == "z" else
                   (category == "退出骑乘") != (before == "退出骑乘"))
        if changed:
            if elapsed is None:
                elapsed = captured - started
            if not opposite:
                break
            # “开启骑乘轮盘”等文字不能单独作为已下马的证据。
            if category == opposite and any(b.name.strip() == opposite for b in boxes):
                streak = previous + 1
                if streak >= 2 and time.monotonic() < deadline:
                    endpoint = task._hint_text()
                    if _hint_category(endpoint, key) == opposite:
                        hint = endpoint
                    break
    if hint is None:
        task.sleep(max(0., deadline - time.monotonic()))
        hint = task._hint_text() if check else None
    elif elapsed is not None:
        category = opposite
    if check and elapsed is None:
        category = _hint_category(hint, key)
        if category not in ("其他", "无文字") and (category == "退出骑乘") != (before == "退出骑乘"):
            elapsed = time.monotonic() - started
    result = f"{elapsed:.2f} 秒" if elapsed is not None else "未观测到变化"
    if opposite:
        result += f" 实等 {time.monotonic() - started:.2f} 秒"
    try:
        task.log_info(f"召回提示 {key.upper()} {before}→{category} {result}")
    except Exception:
        pass  # 统计失败不能跳过原检查或阻断骑回。
    return hint


class _TransferSteps:
    """仅记录已走过的阶段，重复拖图、加载与等待按实际区间累计。"""

    def __init__(self, started):
        self.phase = "开图"
        self.since = started
        self.cost = {}
        self.hud_frames = self.hud_hits = self.hud_loading = self.hud_title = 0
        self.hud_grab_s = self.hud_title_s = self.hud_detect_s = 0.

    def step(self, phase):
        if self.phase == phase:
            return
        now = time.monotonic()
        if self.phase:
            self.cost[self.phase] = self.cost.get(self.phase, 0.) + now - self.since
        self.phase, self.since = phase, now

    def finish(self, task, result):
        self.step(None)
        parts = " ".join(f"{name}={seconds:.2f}" for name, seconds in self.cost.items())
        try:
            if self.hud_frames:
                task.log_info(f"传送首轮等技能栏：取帧 {self.hud_frames} 拍 {self.hud_grab_s:.2f} 秒，"
                              f"缺帧或加载或面板 {self.hud_loading}，地图标题 {self.hud_title}，"
                              f"标题检查 {self.hud_title_s:.2f} 秒，技能栏命中 {self.hud_hits} 拍 "
                              f"检查 {self.hud_detect_s:.2f} 秒")
        except Exception:
            pass
        try:
            task.log_info(f"分步计时（秒）{result} {parts}")
        except Exception:
            pass  # 统计不能改变传送结果或覆盖原异常。


AIR_LOOK_S = 5.     # 先当只能飞的坐骑，隔这么久才看一眼右下写没写「双击起飞」：认字要花时间


def _hangs(task):
    """亲眼认出来是人挂在下面的坐骑：从来不落地，不用看右下写没写「双击起飞」。"""
    rates = vars(task).get("_flight_rates")
    return rates is not None and rates.sure and rates.kind == HANG


def _summon_step(task):
    steps = vars(task).get("_transfer_steps")
    if steps and steps.phase == "落地准备":
        steps.step("召唤")


def _takeoff_step(task, kind):
    if kind == "takeoff_start":
        task._takeoff_started_at = time.monotonic()
    else:
        started = vars(task).pop("_takeoff_started_at", None)
        if started is not None:
            elapsed = time.monotonic() - started
            try:
                task.log_info(f"分步计时（秒）独立爬升 起飞={elapsed:.2f}")
            except Exception:
                pass


FACE_S, TURNED_S = .1, .35      # 站在地上点一下前进，身子就转到镜头那边，人只挪半米；等它转完、站住再召，不等的话这一下召不出来（12-23 实机，白费 14 秒）
HIGH_TRIES = 3          # 一口气升高以后放平镜头，最多压几遍：底下是雾、是树顶的看不准，压五遍要八秒（12-23 实机）。没看准的，飞起来十来秒以后本来就会再放一次
BRISK, OUT_S, SETTLED_S, RISEN_S = True, .3, .25, 1.6        # 群落循环一口气升高的时候，顺手把镜头放平，不等升完再放（每回起飞省两秒）：坐骑出来以后再过多久开始压；压到底歇多久再抬；压和抬一共要这么久，升得更矮的来不及，照旧升完再放。BRISK 填假就是老样子
GLIDE_S = .45           # 松开空格以后，坐骑还往上滑这么久
AGAIN_S = .25           # 群落循环：坐骑按下 .35 秒就出来，.5 秒右下的字就换好了。到 .65 秒还写着步行的那几行，隔这么久再看一眼，还是的话这里就是召不出来：马上松手挪开，不按满、不再等（12-29 实机，一回白等六秒）
LOOKS_OFF, LOOKS_BRISK = 12, 5           # 按了 T 以后最多看这么多眼，一眼 0.2 秒上下（识字也要时间）；打群落的（_EggHands.brisk）只看五眼：按进去的半秒就离鞍；五眼还明明白白写着骑着，就是没按进去，马上补一下（以前看十二眼，在半空白挂四秒）


class _NoMount(Exception):
    """空格还按着，已经看明白这里召不出坐骑。"""


class _EggHands:
    """捡蛋用的眼睛和手（egg_pick.Port）。飞和转向走导航那一套，高度账照记；按 F、Esc 走 AI 操控任务的出口，前后都查付费画面。"""
    place, stood, swaps = "蛋巢旁边", None, 0
    fought, strayed = 0, False                                        # 被奇波缠上打过几场；打过、跑过以后人没走回原来的地方（clear_hands）
    OFFERS, REWARD = (.54, .50, .80, .66), (.35, .20, .65, .72)       # 能按 F 的那几行，头一行的字在 .525；「获得！」和蛋的名字
    COLUMN = .59, .64                                                 # 那几行字都从这里开始写
    FIRST = .525, .025                                                # 外服用：第一行的正中在这里，一行隔一行 .051，差过半行的就不是第一行
    HINTS = .72, .50, 1., .86                                         # 右边那几行按键提示
    FALLEN_M = 30                                                     # 图标写着的米数在这以内，才可能是眼前这个巢的
    JOB, PICKED, UNREAD = servers.EGG, ("神秘的蛋？？",), "没认出来的一行"             # 外服用：在做哪件事；整块就是它才是要捡的；认不出的那一行也要占着位置

    def __init__(self, task, nav, state, region):
        self.task, self.nav, self.state, self.region = task, nav, state, region
        self.sleep, self.say = task.sleep, lambda text: task.log_info(f"捡蛋：{text}")

    def _fix(self):
        fix = self.state()
        return fix if fix.located and fix.region == self.region else None

    def where(self):
        fix = self._fix()
        return fix and (fix.x, fix.y)

    def yaw(self):
        yaw, fix = self.nav.direction.yaw, self._fix()
        if isinstance(view := getattr(self.nav.direction, "view", None), float):         # 小地图上量出来的镜头方向，最准
            return view
        return yaw if yaw is not None or fix is None else fix.heading       # 飞过来的航迹比小地图箭头准

    def height(self):
        return self.nav._exact_book().value if self.nav._exact() is not None else None

    def marks(self):
        from src.kibo.nest_gauge import marks
        frame = self.task.next_frame()
        if frame is None:
            return None
        h, w = frame.shape[:2]
        return [(float(x - w / 2) / h, float(y - h / 2) / h, metres) for x, y, metres in marks(frame)]

    def riding(self):
        """只看右边那几行提示：骑着才有「退出骑乘」。认不出是 None。"""
        hints = "".join(self._lines(self.HINTS))
        return "退出" in hints if "轮盘" in hints else None

    def touched(self):
        """踩到地了是 True：右边写着「起飞 双击」。写着「降低高度」是 False：还在天上，挂在坐骑下面飞的踩到地也这么写。认不出是 None。"""
        return self.task._landed()

    def mounted(self):
        """定位那边报的会慢好几秒，提示认不出时才问它。"""
        ride = self.riding()
        return self.state().mounted if ride is None else ride

    def _lines(self, part):
        return [str(box.name) for box in sorted(self.task.ocr(*part) or (), key=lambda box: box.y)]

    def offers(self, **frame):
        """没有中文的不是东西的名字：按键上的字母、名字前面的小图标，有时会单独认成一行。
        不在那一列上的也不是：旁边奇波头上的名字会飘到这里来（实飞 2026-12-23，蛋在第一行，却当成它前面还有别的）。"""
        if self.abroad:
            return [name for name, _at in self._rows_abroad(**frame)]
        return [str(box.name) for box in self._column(**frame) if any("\u4e00" <= c <= "\u9fff" for c in str(box.name))]

    def _column(self, **frame):
        left, right = (part * self.task.width for part in self.COLUMN)
        return [box for box in sorted(self.task.ocr(*self.OFFERS, **frame) or (), key=lambda box: box.y) if left <= box.x <= right]

    @property
    def abroad(self):
        """玩的是软件做了的外服，返回哪个；国服、没认出来的是空串。"""
        lang = server_trial.real(self.task)
        return lang if lang in servers.MADE else ""

    def _rows_abroad(self, **frame):
        """外服能按 F 的那几行：[(国服叫什么, 那一行的正中在画面的哪里)]。整块认得的才写名字；日文名字常常一个汉字都没有，认不出的也不能当成没有这一行。"""
        rows = []
        for box in self._column(**frame):
            raw = getattr(box, "raw_name", box.name)
            found = server_words.look(raw, self.abroad)
            if not server_words.fold(raw, self.abroad) or not found.words and server_words.known(raw, self.abroad):          # 键帽、小图标
                continue
            sure = found.how == "must" and len(found.words) == 1
            rows.append((found.words[0] if sure else self.UNREAD, ((box.x + box.width / 2) / self.task.width, (box.y + box.height / 2) / self.task.height)))
        return rows

    def _first_abroad(self, rows):
        """第一行：(国服叫什么, 在哪里)。它和按键的图标读成了一块、只读出个标点的时候，rows 的头一样其实是第二行，按 F 按的不是它：看位置，不在第一行那里的不要。"""
        name, at = next(iter(rows), ("", None))
        return (name, at) if at and abs(at[1] - self.FIRST[0]) <= self.FIRST[1] else ("", None)

    def aim(self, key, same=None):
        """外服按 F、Esc 要带上的：做的是哪件事，要按的是哪个词、在哪里，发键以前再看一眼。第一行不是要捡的、也不是挡着的花草，抛 ValueError。国服是空的。"""
        if not self.abroad:
            return {}
        if key != "f":
            return dict(job=self.JOB, want=("获得",))
        name, at = self._first_abroad(self._rows_abroad())
        if name not in (*self.PICKED, *GATHER):
            raise ValueError("能按 F 的第一样不是要捡的，或者没认出来，没有按")

        def still(frame):
            rows = self._rows_abroad(frame=frame)
            return self._first_abroad(rows)[0] == name and (same is None or same([one for one, _at in rows]))
        return dict(job=self.JOB, want=(name,), at=at, counts=name in self.PICKED, still=still)

    def reward(self):
        if self.abroad and not any(server_words.look(getattr(box, "raw_name", box.name), self.abroad) == (("获得",), "must") for box in self.task.ocr(*self.REWARD) or ()):
            return None
        rows = self._lines(self.REWARD)
        return next((row for row in rows if "蛋" in row), "") if any("获得" in row for row in rows) else None

    def seconds(self, way, metres):
        from src.kibo.flight_motion import FIXED, FIXED_MPS
        from src.kibo.spot_approach import press_seconds
        rates = self.nav.flight_rates                                 # rates.seconds 算的是平飞中按，这里人是停着的
        return metres / FIXED_MPS if rates.model == FIXED else press_seconds(metres, rates.cap)

    def look_down(self):
        self.task._pitch(KiboRouteTask._view(self.task).scaled(LOOK_DOWN_PX))
        self.task._look_px, self.task._camera_leveled = None, False   # 接着飞之前要重新放平，压着镜头往前是往下扎

    def look_up(self, degrees):
        """下了坐骑，镜头抬高几度：头顶上飞的、坡上站的才看得见。接着飞之前照样要重新放平。"""
        self.task._pitch(-round(degrees * KiboRouteTask._view(self.task).pitch))
        self.task._look_px, self.task._camera_leveled = None, False

    def level(self):
        """镜头放平：压着底往前飞是往下扎，高度账也不记。"""
        self.task._level_camera()

    def pitch(self):
        return KiboRouteTask._pitch_watch(self.task).now(KiboRouteTask._nominal_pitch(self.task))

    def scan(self):
        """换个人：换的那一下会自动扫一圈，附近的蛋图标才冒出来。轮着换，正好按到场上这个的，下一回就换得动。"""
        keys = str(self.task.config.get("切人键") or "1,2,3").split(",")
        self.swaps += 1
        self.task._tap(keys[self.swaps % len(keys)].strip(), .08)

    def note(self, **fields):
        self.task._recorder.flight(**fields)

    def turn(self, degrees):
        self.nav._turn(degrees)

    def forward(self, seconds):
        self.task._tap(self.task.config.get("前进键"), seconds)

    def face(self, way):
        self.task._tap({0: self.task.config.get("前进键"), 90: "d", 180: "s", 270: "a"}[way], .1)

    def by_the_nest(self, nest):
        """站在地上时，人是不是还在蛋旁边：离得近画面上没有蛋的图标，从石头上掉下去了图标又出来。"""
        ground, lows = self.nav.exact_source(self.region), []
        if ground is not None:                           # 掉得越深写的米数越大：身边的地比巢低多少，就认到多少
            r = 6. / ground.scale
            lows = [ground.surface(nest.x + r * math.cos(k * math.pi / 4), nest.y + r * math.sin(k * math.pi / 4)) for k in range(8)]
        deep = max((nest.height - low for low in lows if low is not None), default=0.)
        return not any(metres is None or metres <= max(self.FALLEN_M, deep + 10.) for *_, metres in self.marks() or ())

    def lift(self, way, seconds):
        fix, ground = self._fix(), self.nav._exact()
        if fix is not None and ground is not None:
            self.nav._owner_xy = fix.x, fix.y                         # 头顶有没有东西照现在站的地方算：飞过来那一路上的，人早不在它下面了
            self.nav._exact_lid(ground, fix.x, fix.y)
        self.nav.exact_parking = True
        try:
            self.nav._exact_press(way, seconds, True, resume=False)
        finally:
            self.nav.exact_parking = False
        hold = self.nav._exact_hold
        if hold is None or not hold.blocked:
            return False
        if (fix := self._fix()) is not None and self.nav._exact() is not None:        # 碰到东西了：高度按碰到的那一层定准
            self.nav._exact_blocked(self.nav._exact(), fix.x, fix.y, SimpleNamespace(direction=way, hover=True))
        return True

    def sank(self):
        """刚按的那一下，按飞行的算法该降了几米。"""
        hold = self.nav._exact_hold
        return 0. if hold is None else abs(hold.metres)

    def idle(self):
        """刚按的那一下人没动：已经踩着地了，或者没按上。"""
        hold = self.nav._exact_hold
        return hold is not None and hold.idle

    def gave_up(self):
        """连着几次按了升降键，人都没动，导航说了「换地方」。看过一次就清掉。"""
        return self.nav.exact_gave_up()

    brisk = False                                                     # 打群落的：T 按下去少看几眼、多补一下

    def dismount(self, going=lambda: None):
        """going：补按之前问一次还做不做，不做了它自己抛异常。"""
        self.task._in_navigation = False                              # 下来以后不按飞着的规矩看卡顿、丢定位
        for _ in range(3 if self.brisk else 2):
            going()
            self.task._tap("t", .08)                                  # 按下去半秒就离鞍（手动试的，2026-12-23）
            sure = 0
            for _ in range(LOOKS_BRISK if self.brisk else LOOKS_OFF):
                self.sleep(.1)
                ride = self.riding()
                if ride is False or ride is None and self.state().mounted is False:
                    return
                sure = sure + 1 if ride else 0
            if sure < 3:                                              # 一直明明白白写着「退出骑乘」，才是没按进去。站着再按一下 T 会骑回去
                return

    def still(self, name):
        self.task._still(name, self.task.next_frame())

    def _key(self, key):
        try:
            self.task._guarded_key(key, **self.aim(key))
        except Paying as error:                                       # 外服：整趟停
            self.task._run_summary.stop(str(error))
        except ValueError as error:                                   # 没按成、按完认不出字都会来这里，成没成看「获得」弹没弹
            self.say(f"按 {key.upper()} 时：{error}")

    def take(self):
        self._key("f")

    def beset(self):
        """是不是正被奇波缠着：近处有血条，或者没看到是谁、游戏却说在打、人在掉血（要连着两眼）。看不清是 None。"""
        from src.kibo.battle import play
        from src.kibo.battle.hud import BattleHud
        reader, signs = BattleHud(), 0
        for _ in range(3):
            if (frame := self.task._new_frame(.6)) is not None:
                fighting, foes = reader.read(frame, time.perf_counter(), fast=False).in_battle, reader.hud.foes
                if any(foe.kind == "首领" or play.where(foe)[1] > play.OTHERS for foe in foes or ()):          # 再小的是远处另一群
                    return True
                signs += fighting is True and not foes
                if foes is not None and not signs:
                    return False
            self.sleep(.2)
        return True if signs > 1 else None

    def clear(self):
        """被普通奇波缠上了就先打掉。打过返回真，没有被缠上、不管这一样的是假；打不得、没打掉的抛 Miss。"""
        from src.tasks import clear_hands
        return clear_hands.step_back(self) if self.abroad else clear_hands.clear(self)

    def close(self):
        for _ in range(2):
            self._key("esc")
            for _ in range(6):
                self.sleep(.5)
                if self.reward() is None:                             # 关掉了。再按一下会打开主菜单
                    for _ in range(6):
                        if self.task._world_hud(self.task.next_frame()):
                            return
                        self.sleep(.5)
                    return


class _NoOptimizer:
    def apply(self, region):
        return False

    def start(self, region):
        pass

    def busy(self, region):
        return False



def _height_diagnostic(task, now, *, wait=None, miss=None):
    """等待配对与实际缺读分开。重复等待仅每秒留一次，不能按行数推算尝试数。"""
    recorder = getattr(task, "_recorder", None)
    if not recorder:
        return
    if wait:
        previous, stamp = getattr(task, "_vh_wait", (None, 0.))
        if previous == wait and 0 <= now-stamp < 1:
            return
        task._vh_wait = (wait, now)
    try:
        if wait:
            recorder.flight(visual_wait=wait)
        else:
            recorder.flight(visual_miss=miss)
    except (OSError, ValueError):
        # 诊断文件不可写或已关闭时不打断飞控。
        pass


EXACT_RISE_COST = .2   # 按真实地形绕山时，每起伏 1 米的代价；离线飞两张图比过，这个值覆盖最多、飞得最低


RerouteLimits = namedtuple("RerouteLimits", "ok_point ok_leg keep_out keep_near")


def _avoid_hills(route, terrain, ok_point=None, ok_leg=None, keep_out=(), keep_near=(), ground=None):
    """把路线航点往旁边挪开山体和首领领地（主人 2026-12-21）。直接改坐标，返回 (挪动个数, 最远挪了多少米)。
    挪动的航点在 origin 记下原位置，录制的升降仍按主人飞过的原线定位。没有网格或中途出错就不动。
    ground 是真实地形（exact_ground.ExactGround）：有就按它挑路，陡坡、树、石柱的高度都是准的。"""
    from src.kibo.exact_ground import Skyline
    from src.kibo.terrain_floor import Sampler, reroute
    source = terrain if ground is None else ground
    mesh, scale = getattr(source, "mesh", None), getattr(source, "scale", None)
    if ground is None and mesh is None or type(scale) not in (int, float) or not scale > 0:
        return 0, 0.
    before = [(float(w.x), float(w.y)) for w in route.waypoints]
    try:
        cost = {} if ground is None else dict(rise_cost=EXACT_RISE_COST)
        after = reroute(before, Sampler(mesh) if ground is None else Skyline(ground), scale, ok_point=ok_point,
                        ok_leg=ok_leg, keep_out=keep_out, keep_near=keep_near, **cost)
    except Exception:
        return 0, 0.
    shifts = [dist(a, b) * scale for a, b in zip(before, after)]
    if len(after) != len(before) or not any(s > 1 for s in shifts):
        return 0, 0.
    for point, (x, y) in zip(route.waypoints, after):
        if getattr(point, "origin", None) is None:
            point.origin = (point.x, point.y)
        point.x, point.y = x, y
    route.waypoints[:] = without_repeats(route.waypoints)        # 两个点可能挪到了同一处
    return sum(s > 1 for s in shifts), max(shifts)


def _rejoin_rise(terrain, a, b):
    """三维网格上从 a 飞到 b，沿途地面最高处比出发处高多少米。
    与回放的地形剖面用同一套选层规则：头顶的浮空岛、水面上方的短结构不算山（审查 2026-12-21）。
    网格只有导航表面，陡坡处没有面：缺口跳过；出发处读不到或读到的不足一半就不给结论。"""
    from src.kibo.terrain_floor import OBSTACLE_MARGIN_M, Sampler, build_profile, terrain_colliders, terrain_solid
    mesh, scale = getattr(terrain, "mesh", None), getattr(terrain, "scale", None)
    if mesh is None or type(scale) not in (int, float) or not scale > 0:
        return None
    try:
        profile = build_profile([a, b], Sampler(mesh, solid=terrain_solid(terrain),
                                                centre_solid=terrain_colliders(terrain)), scale, clearance=0.,
                                fill_extra=0., steep_extra=0., lateral_m=0.)
        if profile is None:
            return None
        real = [h for h, is_real in profile.ground_m if is_real and h is not None]
        # 游戏体素标出的树、石柱：剖面按「顶 + 余量」抬高了，这里换回顶本身（审查 2026-12-22）
        # 石柱、崖壁处导航网格是洞，那里的站也要算（审查 2026-12-22）；剖面的净空、余量这里都是 0，n > h 只会是体素抬的
        tops = [n - OBSTACLE_MARGIN_M for (h, _), n in zip(profile.ground_m, profile.need_m)
                if h is not None and n is not None and n > h]
        if 2 * len(real) < len(profile.ground_m):
            return None
        start = profile.ground_under(*a)
        if start is None:
            start = next((h for h, is_real in profile.ground_m[:3] if is_real and h is not None), None)
    except (TypeError, AttributeError, IndexError, OverflowError, ValueError, ArithmeticError):
        return None
    if start is None or not real:
        return None
    return max(0., max(real + tops) - start)


def _resume_transfer(task, flight, now, region):
    """段首先传送后创建飞行状态。传送起算点与可采信的地面参照分开。"""
    mark = getattr(task, "_arrival_mark", None)
    landing = getattr(task, "_last_landing", None)
    if not region or mark is None or not landing or landing[0] != region or not 0 <= now - mark <= 30:
        return
    flight.height = 0.  # 仅用于导航积分，不代表量到了离地高度
    flight.teleport_pending = True
    if getattr(task, "_ground_mark", None) == mark:
        flight.grounded = 1
        flight.ground_time = mark


def _unverified_arrival(task, flight):
    """传送后尚无触地或地标参照时，积分不能作为覆盖估高。"""
    return (getattr(task, "_arrival_mark", None) is not None
            and flight.ground_time is None and flight.anchor_time is None)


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


def _pitch_matches(before, after, look, view=View()):
    """同一悬停位置，检查两侧背景是否按预期俯角向上移动。证据不足时重新校平。"""
    import cv2
    if (before is None or after is None or not before.size or before.shape != after.shape
            or abs(before.shape[1] / before.shape[0] - 16/9) > .03):
        return False
    mask = np.zeros((360,640), np.uint8)
    mask[80:260, 130:525] = 255
    mask[117:, 228:412] = 0
    detector = cv2.SIFT_create(nfeatures=1200)
    def features(image):
        small = cv2.resize(image,(640,360),interpolation=cv2.INTER_AREA)
        if small.ndim == 3:
            small = cv2.cvtColor(small,cv2.COLOR_BGR2GRAY)
        return detector.detectAndCompute(small,mask)
    a, da = features(before)
    b, db = features(after)
    if min(len(a),len(b)) < 24:
        return False
    # 同一点可能有多个方向的描述子，只算一次。平移、掉帧、重发均不能当作恢复成功。
    matches = {}
    for m,n in cv2.BFMatcher().knnMatch(da,db,k=2):
        if m.distance < .70*n.distance:
            matches[tuple(round(v) for v in b[m.trainIdx].pt)] = a[m.queryIdx].pt
    if len(matches) < 20:
        return False
    start = np.array(list(matches.values())) - [320,180]
    end = np.array(list(matches)) - [320,180]
    focal = 180 / HALF_TAN
    pitch = np.deg2rad(look / view.pitch)
    z = np.cos(pitch) + start[:,1]/focal * np.sin(pitch)
    predicted = np.column_stack((start[:,0],start[:,1]*np.cos(pitch)-focal*np.sin(pitch))) / z[:,None]
    ok = np.linalg.norm(end-predicted,axis=1) <= 6
    return bool(ok.sum()>=16 and ok.mean()>=.65 and np.ptp(start[ok,0])>=210
                and np.ptp(start[ok,1])>=55)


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


class NoStation(RuntimeError):
    """没有能去的传送点，地图都还没打开。不算传送失败：连着五次失败会停下整趟，那是说传送坏了。"""


class NotLit(RuntimeError):
    """要去的传送点还没点亮，「传送」一下都没点。换一个就是，不算传送失败。"""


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


OBSTACLE_FILE = Path(__file__).resolve().parents[2] / "user_data" / "route_obstacles.json"
TERRITORY_FILE = Path(__file__).resolve().parents[2] / "user_data" / "boss_territory.json"
HOLD_BEAT_S = .35  # 按着升降键往前飞时，隔这么久转向、看前方一次
TOUCH_DRY_M = 15.  # 松开前进还会往前滑 8 到 11 米，落在坡上再滑几米：身边这么远以内有水就不降
STAND_S, STOOD_S = 1.5, .4  # 下了坐骑最多等这么久；画面停住这么久算站稳
STALL_S = .8       # 按着升降键时平时 0.1 秒看一眼，看前方那几拍最多 0.4 秒；隔这么久才取到下一张画面，是游戏卡住了，这时键已经替人松开
BLIND_STEP_S = .2  # 看不见的那 0.8 秒里，游戏可能停住了（只走 0.4 秒），也可能照样在走：取中间，两头都只差 0.2 秒的路
BLIND_FORWARD_S = 1.       # 只按着前进时，一次取画面这么久还没回来就松开前进，等看得见了再飞
BLIND_WAIT_S = 12.         # 看不见松了键以后，最多停着等这么久
LATE_FRAME_S = 3.          # 一张新画面等了这么久，算卡了一下。卡着的时候按键没反应，不算游戏不理按键（deaf_hands）
FRAME_S, FRAME_LOOK_S, FRAME_GAP_S = 6., .005, .05      # 自己的桌面上要一张画面最多等多久；让框架看一眼多久，两眼之间隔多久
STUCK_IN_ROW, HEADWAY = 6, 3      # 连着被困这么多次、中间没走过这么多个点，这一段就不飞了
DEAD_LEGS = 4              # 召不出坐骑、一直被困轮着来的，连着这么多段没飞成就停
# 游戏更新过、地图可能改了的，连着两段被困先跳过，满 DEAD_LEGS 段才停；填假就照旧两段停。
# 进了游戏才下载的更新，要到关掉它才看得到版本号（game_version）：1.1 版北京时间 1 月 5 日早上 8 点停机更新，这以前记下的、或者记着的还是更新前那一版的，都不作数
SKIP_WHEN_UPDATED, UPDATED_AT, BEFORE_UPDATE = True, datetime(2027, 1, 5, 8, tzinfo=BEIJING).timestamp(), 36930472
CLOSE_LOOKS = 12           # 关大地图：按一次 Esc 最多看这么多眼，约 4 秒，还没收才按下一次。写 4 就是以前等的那么久
OPEN_LOOKS, MENU_LOOKS = 6, 5      # 开跑定位按了 M，最多看几眼等标题出来，约 3 秒；收得慢、多按过一下 Esc 的，最多看几眼是不是叫出了主菜单。写 1 就是以前那样
WORLD_LOOKS, PANEL_LOOKS, UNLIT_LOOKS = 8, 10, 3        # 点了「世界地图」最多看几眼找图名；点了传送点最多看几眼等面板；「追踪」最多看几眼才认。以前是 3、5、1
STUCK_END_S = 60.          # 看门狗停了整趟，过这么久任务还没退出来，请他重开软件。存盘慢、硬盘停住的，收尾就要几十秒
LAG_QUIET_S = 300.         # 网络卡等满了还没好：照飞，这么久以后才再为它停；连着几回都没好，就按几倍算
GONE_S = 10.               # 等他切回来的时候，游戏窗口没了这么久，就是游戏关了
DESK_FRONT_EVERY_S, DESK_FRONT_S = 3., 20.      # 后台桌面里隔多久看一眼最前面是不是游戏；最多请它回来多久
GHOST = "Ghost"            # 游戏几秒没反应，Windows 盖在它上面的替身窗口是这一种：不是别的程序，请不走，等游戏自己缓过来
WINDOW_S = 1.              # 框架见窗口不对，先把软件停下，隔一会儿才记下窗口不对：这么久以内，记着「好好的」也不算数
BLIND_LATELY_S = 6.        # 看不见松过键以后这么久以内丢了定位，算是没有画面可认，不算飞进了认不出的地方
FORWARD_PING_S = .6     # 按着前进时，隔这么久和子会话输入助手打一次招呼（它 2 秒没消息会松开所有键）
FORWARD_KEEP_S = 6.     # 主线程这么久没动静就不再续：软件卡死时让助手照旧自己松键
# 助手断了最多等这么久。起两次、各等它登记，不到两分钟；崩掉的助手被 Windows 的报错程序拉着，量到过两分钟才放手；
# 两次都没起来时，还要给用户留出点「再试一次」的工夫。再久就和「三分钟没有进展」一样，停下来说清楚
HELPER_WAIT_S = 180.
UNREAD_S, UNREAD_TRIES = 8., 3      # 等起飞时右下的提示认不出来：隔多久照双击试一次，最多几次
DOUBT_SAY_S = 10.       # 助手没回话，问了这么久还没问出断没断，先说一声
HELPER_LOOK_S = 10.     # 接上以后，最多等这么久让定位重新认出人在哪
FLIGHT_RATES_FILE = Path(__file__).resolve().parents[2] / "user_data" / "flight_rates.json"  # 每只坐骑量到的升降速度
FOLLOW_SWITCH = "贴地 30 米（试验）"
FOLLOW_CLEARANCE = "贴地离地高度(米)"
ROUGH_CLEARANCE_M, ROUGH_MORE_M = 20., 10.      # 地形数据和游戏不是同一版的，至少飞这么高；路上量出来真的对不上，再加这么多
BLIND_SPEED_M = 15.     # 速度读不出的服：分不清坐骑升得快还是慢，高度会多算十来米（模拟里最多 15），多飞高这么多
AVOID_HILLS = "贴地时绕开山体"
NOT_LOW = {"foot": "不骑坐骑，在地上走", "off": "贴地飞没开", "none": "这台电脑没有这张图的地形数据，或者读不出来",
           "route": "这条路线不照地形飞"}        # _why_not_low 的几种，写日志用
BLOCK_SWITCH = "按传送点分块跑"
COLONY_REACH_M = 80.        # 航线离群落这么近算扫得到（与规划整图路线时一致）
FOLLOW_STEEP_EXTRA_M = 5.   # 贴地时陡坡只多留这么多（默认档 20）：多留的部分让目标离地中位多了一截（主人 2026-12-22「还是过高」）
FOLLOW_FILL_EXTRA_M = 10.   # 贴地时网格没有面处多留这么多（默认档 15）
LOOK_ASIDE = "路上拐过去看一眼"          # 就是 look_aside.SWITCH
OUT_OF_REPLAY = ("_owner_replay", "_owner_region", "_owner_horizon", "_exact_region", "_by_terrain", "_off_bosses", "_backfill_blocked", "_boss_looks", "_backfill_again",
                 "_backfill_relocate", "_transfer_failures")      # 半路去抓特殊奇波时要收起来、回来摆回去的（_out_of_replay）
BACKFILL_SAMPLE_M = 25.     # 补飞这一程按这么长切点给绕山挪线（_avoid_hills 首尾不动，至少要三个点）
BACKFILL_DETOUR_GAIN_M = 5. # 挪线后沿途所需高度至少低这么多，才改飞挪过的线
BOSS_LOOK_S = 46.           # 传送到首领旁边、往前挪一点、原地转一圈看，大约这么久
# 转一圈分几格、每格看几眼。画面横着有多宽量过两回：82 度（look_down.FOCAL）、92 度（camera_rate.FOCAL），按窄的算，一格 60 度，两格之间还叠着 22 度；
# 图标离画面正中 29 度以外就钉在边上，只剩大概方向（look_down.RIM），60 度一格正好处处都在 30 度以内。
# 定位那条线认出小地图上的图标以后，画面上的浮标半秒才读一次：一眼 0.4 秒，四眼够读两回
LOOK_WAYS, LOOK_BEATS, LOOK_BEAT_S = 6, 4, .4
BACKFILL_CLUSTER_M = 40.    # 贴地绕山补飞：离刚「补飞受阻」的群落这么近的就不再飞（第八趟同一簇四个相距 ≤38 米，连败 4 分 40 秒）


class BackfillPlan(tuple):
    """补飞这一程的三维计划：(折点, 巡航目标离地米数)。
    retarget(x, y)：这一程中途落地或重新骑乘后 flight.height 从新落地处算起，按那里的地面重算巡航目标；
    位置不明或那里没有地面时按沿途最低的地面算（估低了只会多爬）。"""

    def __new__(cls, bends, goal, retarget=None):
        plan = super().__new__(cls, (bends, goal))
        plan.retarget = retarget
        return plan


OBSTACLE_LIMIT = 128
OBSTACLE_TTL_DAYS = 30


def _recent_obstacles(rows, now):
    """138 没有独立运行证据，不能从旧次数推断趟数。保留最近两趟标识即可验真。"""
    recent = []
    for row in rows:
        runs = row.get("runs")
        if (not isinstance(row.get("segment"), str) or not row["segment"]
                or not isinstance(runs, list) or not 1 <= len(runs) <= 2
                or not all(isinstance(v, str) and v for v in runs)
                or len(set(runs)) != len(runs) or len(runs) != min(2, row.get("count", 0))):
            continue
        try:
            stamp = datetime.fromisoformat(row["time"])
            if not timedelta() <= now - stamp < timedelta(days=OBSTACLE_TTL_DAYS):
                continue
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        recent.append((stamp, row))
    recent.sort(key=lambda pair: pair[0])
    return [row for _, row in recent[-OBSTACLE_LIMIT:]]


def _save_obstacle(path, event, scale):
    """后台串行保存。只处理快照，导航状态和日志由任务线程接收。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 1.
    while True:
        try:
            with file_lock(path.with_suffix(".lock")):
                now = datetime.now(BEIJING)
                event = dict(event, time=now.isoformat(timespec="seconds"))
                rows = _recent_obstacles(load_obstacles(path, strict_io=True), now)
                updated = merge_obstacles(rows, event, scale)
                if updated is rows:
                    return rows, False
                updated = updated[-OBSTACLE_LIMIT:]
                tmp = path.with_suffix(f".{uuid4().hex}.tmp")
                try:
                    tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
                    tmp.replace(path)
                finally:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                return updated, True
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(.025, remaining))


def attach_obstacle_memory(nav, log):
    """每次任务只挂接一次，断点、重试和多圈复用同一标识。"""
    run_id = uuid4().hex
    expires = None

    def replace_rows(rows):
        nonlocal expires
        nav.local_obstacles = rows
        nav._obstacle_passes = None
        # 已按时间升序排好。长任务跨过到期时刻，也须撤掉已缓存的保护。
        expires = datetime.fromisoformat(rows[0]["time"]) + timedelta(days=OBSTACLE_TTL_DAYS) if rows else None

    writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="obstacle")
    pending = deque()

    def refresh():
        while pending and pending[0][0].done():
            job, event, scale = pending.popleft()
            try:
                rows, changed = job.result()
            except (OSError, ValueError, RecursionError) as error:
                replace_rows(merge_obstacles(nav.local_obstacles, event, scale)[-OBSTACLE_LIMIT:])
                log(f"障碍记忆保存失败，仅本趟保留（{type(error).__name__}）")
            else:
                replace_rows(rows)
                if changed:
                    log(f"记下回放障碍：{event['segment']} 第 {event['point']} 点，"
                        f"{event['reason']}，累计 {rows[-1]['count']} 趟")
        if expires is not None and (now := datetime.now(BEIJING)) >= expires:
            replace_rows(_recent_obstacles(nav.local_obstacles, now))

    def close():
        writer.shutdown()
        refresh()

    nav.close_obstacles = close
    nav.refresh_obstacles = refresh
    replace_rows(_recent_obstacles(load_obstacles(OBSTACLE_FILE), datetime.now(BEIJING)))
    active = sum(p["count"] >= 2 for p in nav.local_obstacles)
    log(f"回放障碍记忆共 {len(nav.local_obstacles)} 处，跨趟确认 {active} 处。"
        "清除方法：停止任务后删除 user_data/route_obstacles.json，再启动任务。内置点保留。")

    def remember(position, scale, segment, point, reason):
        region, x, y = position
        if (not region or not segment or region != nav.owner_route.region or segment != nav.owner_route.name
                or not scale or not math.isfinite(scale) or scale <= 0
                or not all(isinstance(v, (int, float)) and 0 <= v < 1e7 for v in (x, y))):
            return
        path, cum = nav._owner_polyline()
        if not path:
            return
        px, py, offset = obstacle_projection(path, cum, nav.remaining_index, (x, y), scale)
        if any(min(dist(tree, (x, y)), dist(tree, (px, py))) * scale <= OBSTACLE_MERGE_M
               for tree in OWNER_TREE_SPOTS.get(region, ())):
            return
        event = dict(region=region, x=px, y=py, offset_m=round(offset, 2), segment=segment, point=point,
                     reason=reason, time=datetime.now(BEIJING).isoformat(timespec="seconds"), count=1, runs=[run_id])
        job = writer.submit(_save_obstacle, OBSTACLE_FILE, event, scale)
        pending.append((job, event, scale))
        return job

    nav.on_owner_obstacle = remember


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
    """合并本机和随包危险点，兼容旧版本写入本机的随包点。"""
    spots = _read_spots(PROBE_AVOID_FILE) + _read_spots(PROBE_AVOID_BUNDLED)
    return list({(s["region"], s["x"], s["y"]): s for s in spots}.values())


def probe_avoided(region, x, y, m_per_px):
    # 下探落地后掉进窄缝、骑不上坐骑的地方：以后附近不再下探（xysg 第 4 段第 2 点连续两圈因此跳点）
    return any(s.get("region") == region and dist((s["x"], s["y"]), (x, y)) * m_per_px <= PROBE_AVOID_M
               for s in _probe_avoid_spots())


def add_probe_avoid(region, x, y):
    spot = {"region": region, "x": round(float(x)), "y": round(float(y))}
    if spot in _probe_avoid_spots():
        return
    spots = _read_spots(PROBE_AVOID_FILE)
    spots.append(spot)
    PROBE_AVOID_FILE.parent.mkdir(parents=True, exist_ok=True)
    replace_json(PROBE_AVOID_FILE, spots, indent=1)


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

ALTERNATE_STATION_M = 500
UNLIT_TRIES = 3         # 传送点没点亮的，一共试这么多个


@dataclass(frozen=True)
class _AlternateStation:
    point: object
    waypoint: object


def _way_rule(task, region, scale, spare=0.):
    """从传送点、落脚处照直飞到航点，让不让飞：返回 allowed(甲, 乙)。选传送点、进场问的是同一份。
    按真实地形飞的（_by_terrain）不查老的障碍图：它照地图颜色认，把路线自己走的地方也圈成障碍，弗利斯三十三个点因此说附近没有传送点。
    边界、城区、禁飞区照查。自动排好的整图一段（_off_bosses）还不许穿过首领领地，spare 是离领地边还要多留几米；补漏、捡蛋、去一个地方自己会绕，这里不替它们管。"""
    from src.kibo.planner import flight_edge_check
    exact = vars(task).get("_by_terrain") is True
    edge = flight_edge_check(region, scale, rocks=not exact)
    if not exact or vars(task).get("_off_bosses") is not True:
        return edge
    from src.kibo import goto
    grounds = goto._grounds(region)

    def allowed(a, b):
        return edge(a, b) and not goto._crossed(grounds, scale, a, b, spare)
    allowed.areas = getattr(edge, "areas", None)             # 选传送点照这一批筛，见 route.route_transfer
    return allowed


def _alternate_station(task, route, failed):
    """段首落地失锁后只换合法异站。第二航点仅供选站，不改变起跑索引。"""
    from src.kibo.teleport import METERS_PER_PIXEL

    region = route.region
    scale = METERS_PER_PIXEL[region]
    data, _ = _transfer_data(task, region, scale)
    # 必须保留跨场景标记，不能因排除失败站而解除边境限制。
    excluded = failed | {key for key, result in vars(task).get("_landing_history", {}).items() if result < 0}
    points = [p for p in data.points if p.region == region and p.category == "transfer"
              and (p.sub == "sceneBorderTransfer" or (region, round(p.x), round(p.y)) not in excluded)]
    allowed = _way_rule(task, region, scale)
    start = route.waypoints[0]
    for i, w in enumerate(route.waypoints[:2]):
        # 不跨笔画，不用录制路线允许穿障的例外。第二点必须有安全回程。
        if i and (w.stroke_start or not allowed((w.x, w.y), (start.x, start.y))):
            break
        point = _ranked_transfer(task, SimpleNamespace(points=points), region, w, scale,
                                 max_m=ALTERNATE_STATION_M, next_legal=True, allowed=allowed)
        if point is not None:
            return _AlternateStation(point, w)
    return None


def _ranked_transfer(task, data, region, start, scale_m, **kwargs):
    point = route_transfer(data, region, start.x, start.y, **kwargs)
    if point is not None:
        # 只在原近站集合内排序。保留边境节点参与排除，不让历史覆盖禁区/障碍约束。
        history = vars(task).get("_landing_history", {})
        if history and isinstance(getattr(data, "points", None), (tuple, list)):
            def outcome(p):
                return history.get((region, round(p.x), round(p.y)), 0)

            result = outcome(point)
            if result < 1:
                limit = dist((start.x, start.y), (point.x, point.y)) + 20 / scale_m
                options = dict(kwargs, into_obstacle=False)
                for rank in range(1, result, -1):
                    subset = [p for p in data.points if p.region == region and p.category == "transfer"
                              and (p.sub == "sceneBorderTransfer" or
                                   (outcome(p) == rank and dist((p.x, p.y), (start.x, start.y)) <= limit))]
                    better = route_transfer(SimpleNamespace(points=subset), region, start.x, start.y, **options)
                    if better is not None:
                        return better
    return point


def _select_transfer(task, region, start, scale_m, *, allow_far=True, **kwargs):
    filtered, original = _transfer_data(task, region, scale_m)
    rules = [kwargs]
    if vars(task).get("_by_terrain") is True and "allowed" not in kwargs:
        from src.kibo.line_route import BOSS_SPARE_M
        # 落脚处和图标差几米：先挑离首领领地边上还有几米的（排路线时也留这么多），一个都没有才用贴边的
        spares = (BOSS_SPARE_M, 0.) if vars(task).get("_off_bosses") is True else (0.,)
        rules = [dict(kwargs, allowed=_way_rule(task, region, scale_m, spare)) for spare in spares]
    for data in ([filtered] if filtered is original else [filtered, original]):
        if data is original and filtered is not original:
            task.log_info("起飞受困点已排除后无可用传送点，仍用最近点")
        for options in rules:
            point = _ranked_transfer(task, data, region, start, scale_m, **options)
            if point is not None:
                return point, False
            if allow_far:
                point = route_transfer(data, region, start.x, start.y, **dict(options, max_m=FAR_TRANSFER_M, next_legal=True))
                if point is not None:
                    return point, True
    return None, False


class KiboRouteTask(AIControlMixin, BaseTask):
    """按路线自动跑图；APbetterMap 提示发现特殊奇波时截图并记录坐标。"""

    ADVANCED = "显示高级设置"
    BASIC_SETTINGS = ("我已了解键鼠模拟的封号风险", "路线来源", "录制文件", "整图地图", "从第几段开始", "发现后", mounts.USE,
                      "骑乘方式", "前进键", "切人键", "跑完后补飞(分钟)", "自动关掉每日月卡和奖励画面")
    _previous_landing_unlocated = False
    ride_put_back = False               # 这一趟开跑时把「不骑乘」改回了「长按空格」，首页要一直写着
    plan_fell = False                   # 「让软件规划」这一趟一张图都没排成，飞的是默认路线（_run_route 数段数的时候定）
    flies_high = ""                     # 眼下这一程没贴着真实地形飞的缘故（_why_not_low），贴着是空的。首页一直写着
    flies_over = ""                     # 上面那句说的是哪张图：补漏、捡蛋会回到前一张图去
    asks = ""                           # 正停着等用户做什么（game_launcher.ASKS 里的一句），没在等是空的
    _route_locator = None
    _cross_target = None
    _shown_region = None                # 开始传送以后，大地图顶上写着人在哪张图，没读到是 None。传走了就清掉
    cards = ""                          # 界面在开始那一刻写：用户看过用卡清单、点过头的凭证。一开跑就取走，空的是没人点头
    daily = None                        # 同上：从「每天刷新」那一页开始的，这一趟要做什么（day_plan.Day）
    chest_cards = ""                    # 同上：选了「特殊的就抓」、路上又不去抓的，抓特殊宝箱怪的用卡凭证。路上也去抓的只有上面那一张，两样共用
    chest_only = None                   # 实机试验：只去点名的几处宝箱，没开通也肯开始。只有我们自己的脚本能设
    map_order = ()                      # 同上：接着跑的时候，还剩哪几张图、按什么先后跑。段号是照头一张给的，不能再按人在哪重排
    _day, _chest_cards, _map_order = None, "", ()       # 取走以后，这一趟自己用的
    catching = ""                       # 正在去抓路上的特殊奇波：做到哪一步
    catches = ()                        # 这一趟处理过的那几只（catch_skips.Catch）
    _catcher = None
    _kibo_stowed = False                # 亲眼看到自己的奇波收好了，那以后没停下来等过他（_see_stowed）
    glancing = False                    # 正拐过去看一只没看清的（look_aside），或者看完正飞回航线
    _looker = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "自动跑图"
        self.description = "先打开内置大地图定位；按路线跑图，发现异色/闪光奇波时记录位置和截图。"
        self.default_config.update({
            "传送先验重定位": True,         # 新装的默认打开（2026-12-23）：这两周实机一直开着飞
            "高度标定(调试)": False,
            mounts.USE: mounts.NONE,        # 实机一直是骑好了自己那只再跑。「自动」试过 6 趟，都没选成
            mounts.METHOD: mounts.CLICK,  # 实测「指向后松 T」不生效，点击格子有效（2026-12-10）
            mounts.BATCH: False,
            mounts.SLOTS: "",
            mounts.GAP: .5,
            "前进爬升对照(调试)": False,
            "低头测高实验(调试)": False,
            "我已了解键鼠模拟的封号风险": False,
            "自动启动并进入大世界": True,
            "自动关掉每日月卡和奖励画面": True,       # 主人 2026-12-24：每天都有，要点到空白处关掉。原来叫「自动关闭每日月卡画面」、默认关；换了名字，存着的旧值就不算数了
            game_settings.SWITCH: True,
            "跑图时循环扫描": True,
            "切人键": "1,2,3",
            "切人间隔(秒)": 4.0,
            "路线文件": "",
            "录制文件": "",
            "路线来源": FULL_MAP,  # 新装直接能跑：随包带整图路线（2026-12-10 玩家反馈）
            "单入口站点": "",
            "单入口最大距离(米)": 30.0,
            "旁路诊断模式": "off",
            "规划最长(分钟)": 20,        # 原来是 5：弗利斯大半张图不去，看着像扫不到（用户反馈 2026-12-24）
            "规划包含首领": False,
            "跑图录像(供分析)": True,
            "整图地图": BOTH_MAPS,  # 开发测试默认两图都跑
            "从第几段开始": 1,
            LEFT_ONLY: False,
            LOOKS_ONLY: False,
            "仅校准转向": False,
            "循环次数": 1,
            "发现后": "记录并继续",
            "APbetterMap 地址": DEFAULT_URL,
            "APbetterMap 令牌": "",
            SENSITIVITY: RATE,
            "自动传送到起点": True,
            "中途传送最少省时(秒)": 20,
            "传送点距航点(米)": 150,
            "前进键": "w",
            "骑乘方式": "长按空格",
            "长按空格时长(秒)": 1.5,
            "视角放平(像素)": 1040,  # 开发实测稳定值
            "跑完后补飞(分钟)": 20,
            LOOK_ASIDE: True,
            capture_plan.CAP: capture_plan.TINTS[capture_plan.BLUE],
            capture_plan.PER_DAY: 10,
            capture_plan.EACH: 3,
            EGGS_AFTER: False,
            CLEAR: True,
            **({ON_MIMIC: MIMICS["leave"]} if chest_book.READY and chest_book.can_catch() else {}),
            LEVEL_REPEAT: False,
            PITCH_WATCH: False,
            "按需点地校准高度": True,
            "启用避障": True,
            "画面预判撞墙": True,
            "地势提示(试验)": True,  # 开发实测稳定配置
            GRID_LANDING_GUARD: True,
            GRID_RECOVERY: True,
            "前进效率受阻判定(试验)": False,
            "受阻禁区绕行(试验)": False,
            "地形提前爬升": True,
            FOLLOW_SWITCH: True,         # 新装的默认就是它（2026-12-23）：这两周实机飞的都是这一种，要用的地形资料随包带着；没有资料时照录制的飞
            FOLLOW_CLEARANCE: 15.,
            AVOID_HILLS: True,
            BLOCK_SWITCH: True,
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
            "传送先验重定位": "传送后先核对登记的落点，站着不动也能认；对不上就照旧慢慢找。没有游戏数据包时，仍要小地图动过才认。",
            "仅校准转向": "请在开阔平地开始。共前进四次，每次约 1.4 秒。按 8 米/秒预留至少 45 米净空，另留惯性与定位延迟余量。",
            "跑完后补飞(分钟)": "路线飞完，回头去看没看清的特殊奇波，再补漏看的地方，最多这么多分钟。填 0：不补漏看的地方，没看清的特殊奇波照样去看。",
            LOOK_ASIDE: "跑整张图、贴着地面飞的时候，看到像特殊奇波、没看准在哪的，当场拐过去看一眼，看完飞回来接着跑。只拐离得近的，一趟最多 4 次，一次最多 25 秒。"
                        "关掉：等整张图跑完再回头去看。",
            EGGS_AFTER: "整张图跑完、补完漏以后，把一路上看到有蛋的蛋巢也去捡了，一个大约一分钟。第一次要先在「地图」点「去捡蛋」同意一次，还要开着贴地。",
            CLEAR: f"捡蛋{'、捡宝箱' if chest_book.READY else ''}的时候，有普通奇波追着打，按 F 会被撞断。打开：先用普通攻击打掉它们再捡，最多打半分钟。"
                   "特殊的、精英、首领、等级高太多的不打，走开，过一会儿再来一次。关掉：不还手，照旧按 F。你点头同意过以后才管用，后台和自己的桌面都行，说明在「每天刷新」那一页。",
            **({ON_MIMIC: "宝箱里有的其实是宝箱怪，打开才知道。普通的一律跑开，不打也不抓。不管它：特殊的只标在地图上，提醒你｜特殊的就抓：用星结卡抓，开始之前先给你看清单。只有国服能用。"}
               if chest_book.READY and chest_book.can_catch() else {}),
            capture_plan.CAP: "软件自己投星结卡时，最高用到哪种。每次都先把清单给你看，你点了同意才用。幻彩卡从来不自动用。",
            capture_plan.PER_DAY: f"软件一天最多自己用掉几张星结卡，凌晨 4 点重新算。填 0 就是一张也不用，最多 {capture_plan.MOST_DAY}。",
            capture_plan.EACH: f"一只奇波身上最多用几张。用完还没抓到就停下，交给你。最多 {capture_plan.MOST_EACH}。",
            mounts.USE: "默认不切换，用你骑着的那只。跑整张图时不看这一项，选了什么都不换。自动：按自己的路线跑时，骑着会飞的就不换，不然按头像挑一只能跑能飞的，第一次试骑请在认得出位置的开阔平地开始。捡蛋、打奇波、去一个地方这些都不挑：骑着的就用那只，没骑的按住空格召唤，只能滑翔的不行。也可以指定方向。",
            mounts.BATCH: "请在开阔平地开始。逐格换乘、起飞、放平、升降并触地，数据和三张截图存入 user_data/mounts，完成后结束任务。",
            mounts.SLOTS: "可填「上,右上」。留空按轮盘顺序尝试带橙色图标的已配置格，以实际飞行提示为准。",
            mounts.METHOD: "默认直接点击轮盘头像（实测指向后松开 T 不会切换）。",
            LEVEL_REPEAT: "请先骑上坐骑并原地悬停。放平六次，两侧截图存入 user_data/level_repeat 后结束。",
            PITCH_WATCH: "可信直飞地速连续四秒低于巡航速度的 94% 时，暂停前进并重新放平。",
            "低头测高实验(调试)": "请在开阔平地骑上飞行坐骑。悬停爬升不同高度后低头截图、放平再下探测真值，结果存 user_data/look_down 后结束任务。",
            "前进爬升对照(调试)": "请在开阔平地骑上飞行坐骑。交替测三组甲乙和四次往返漂移，连同悬停基线、前进下降对照保存后结束任务。",
            "地势提示(试验)": "按地图配色调整巡航高度与触地校准时机。",
            GRID_LANDING_GUARD: "传送或脱困后只用本次角色定位检查平地、水面、层一致和头顶净空。图标坐标不作为角色落点。证据不足会停止新增判断。",
            GRID_RECOVERY: "卡住时优先从三维网格寻找连续地面、头顶净空和可升空方向，再交给原执行器。网格给不出方向时按原来的左右顺序侧绕，不再原地停下。",
            "前进效率受阻判定(试验)": "连续直飞时，沿朝向的速度持续低于巡航速度的 35% 即按受阻处理。",
            "受阻禁区绕行(试验)": "暂记本段受阻位置，沿来路退回后尝试从侧面绕行，每个航点最多两次。",
            "地形提前爬升": "用已验证地图的地势层估算坡度和前方所需净空。",
            AVOID_HILLS: "只在贴地开关打开时生效。开飞前把每段路线的航点往旁边挪开山体（最多 45 米）"
                         "和首领领地（最多 90 米）；不进边界外、禁区和记过的障碍，绕不开的不动。",
            BLOCK_SWITCH: "整图全覆盖时把每段长路线切成不超过约 800 米的小块，切口放在路线离传送点最近的地方："
                          "飞到那里传送一次、落地重新定高度再接着飞，免得一口气飞太久高度越估越偏。每块多花约半分钟。",
            FOLLOW_CLEARANCE: "贴地开关打开时离地面保持多高，5–80 米。越低越容易擦到网格里没有的树和建筑。"
                              "下次开始跑图生效。",
            FOLLOW_SWITCH: "需要先开「地形提前爬升」。按三维地形贴地飞，高度用「贴地离地高度」，首领附近也不再爬高。"
                           "起飞时按脚下网格定高度、之后按升降键推算，蹭到地面会重新定准；"
                           "关闭时只会提前爬升、不主动下降。",
            "巡航离地高度(米)": "默认 50 米，低于目标时补升，高于目标时逐步下降。估值随地形和升降速度标定而变。",
            "我已了解键鼠模拟的封号风险": "自动跑图会模拟键盘和鼠标，可能违反游戏条款。只用地图功能不需要勾选。",
            "自动启动并进入大世界": "跑图开始前自动打开官方启动器，核对后点击一次启动游戏和标题页入口。遇到更新、登录、付费或不明确界面会停下等待处理。",
            "自动关掉每日月卡和奖励画面": "每天 4 点已购月卡的领取画面会挡住跑图。开启后在子会话准备时逐层识别月卡与获得奖励画面，每层最多关闭一次；画面里出现购买、充值、续费、价格等字样时一律不点，暂停等你处理。",
            game_settings.SWITCH: "游戏每次打开以后，第一次开跑前先把游戏的设置页看一遍，不到一分钟，只看不改。有会让软件跑不成的，说清楚在哪改，先不开跑。",
            "中途传送最少省时(秒)": "预计节省达到此值才传送，填 0 关闭。",
            "传送点距航点(米)": "允许的最大进场距离，填 0 关闭。",
            AI_SWITCH: "跑图时同时接收本机 AI 命令（截图、读定位、按键），方便 AI 边看边调；不能操作氪金内容",
            "跑图时循环扫描": "游戏里切人会自动扫描并重置 15 秒扫描冷却；跑图时按切人键轮流切人来连续扫描（不按 Tab）",
            "切人间隔(秒)": "多久切一次人（= 扫描一次）；飞行约 8 米/秒、扫描约 100 米，4 秒足够重叠",
            "路线文件": "user_data/routes 下的路线 JSON",
            "录制文件": f"（试验功能，建议先录一小段试回放）路线来源选「{MY_REPLAY}」时用：「录制路线」保存在 user_data/recorded_routes 下的 .json。"
                        "沿你飞过的线走，在同样的位置照你按的空格/Ctrl 升降，镜头低到你录制时的角度；要骑录制时那只坐骑",
            "路线来源": "选择已有路线、自主网格或按今日覆盖每圈重新规划。自主网格会先核对本机网格版本、净空和目标覆盖，失败时停止，不回退到录制路线。",
            "单入口站点": "仅用于单入口冒烟。必须选择当前区域的 transfer 站点，任务只走当前定位到该入口的两点短段。",
            "单入口最大距离(米)": "当前定位到入口站点的最大距离，硬上限 30 米。超过距离、审计或安全门失败时停止。",
            "旁路诊断模式": "只读旁路观察。可选 off、shadow 或 diagnostic。结果只进入内存诊断，不改变路线、目标、恢复、传送、控高或输入。",
            "规划最长(分钟)": "每圈最多排这么久，只去得了一部分地方。想整张图都去，「路线来源」选「整图全覆盖」",
            "规划包含首领": "一般不要开：首领周围 60 米是禁飞区（靠近会被拉进战斗），开了也只会绕开",
            "发现后": "碰到特殊奇波以后：记下来，继续跑｜记下来，飞过去用星结卡抓，抓完接着跑｜记下来就停。去抓只管跑整张图、贴着地面飞的时候，"
                      "开始之前要你看过用卡的清单、点了同意；不抓的那几种在名单里点。别的时候只记下来。" if catch_skips.READY else "碰到特殊奇波以后：记下来，继续跑｜记下来就停",
            "整图地图": "整图全覆盖：按顺序跑完这张图的全部分段（user_data/routes/full-<区域>-NN.json，没有就自动生成），每段先传送到起点。人要先在这张图里",
            "从第几段开始": "整图中途停了可以从这一段续跑",
            LEFT_ONLY: "整图时有效：不飞默认路线，只把今天还没看过的现排一遍去飞，一张图最多飞「规划最长(分钟)」那么久",
            LOOKS_ONLY: "整图时有效：路线不飞，只飞去看还没看清的特殊奇波。首页点「接着去看」的时候才打开，看完自己关",
            "跑图录像(供分析)": "每秒存一张缩小画面和位置/朝向/事件到 user_data/runs/（只在本地），用来分析绕行和受阻",
            "APbetterMap 令牌": "APbetterMap 手机同步链接里 ?k= 后面那串",
            "转向灵敏度(像素/度)": "鼠标移动多少像素，镜头转 1 度。软件第一次骑上坐骑时会自己量，量到了就不用这个数",
            "骑乘方式": "空中骑乘跑图：开始时和脱困后按此方式上坐骑",
            "到点半径(米)": "离途径点多近算到达；空中速度快，建议 8–15",
            "纠偏间隔(秒)": "多久读一次定位并修正方向；步行可用 0.7",
        })
        self.config_type.update({
            mounts.USE: {"type": "drop_down", "options": [mounts.AUTOMATIC, mounts.NONE, *mounts.DIRECTIONS]},
            mounts.METHOD: {"type": "drop_down", "options": [mounts.AUTO, mounts.MOVE, mounts.CLICK]},
            "路线来源": {"type": "drop_down", "options": ["路线文件", AUTO_PLAN, FULL_MAP, MY_REPLAY, EGGS, HUNT, GOTO, *((CHESTS,) if chest_book.READY else ()),
                                                            MESH_ROUTE, MESH_ENTRY_SMOKE]},
            **({ON_MIMIC: {"type": "drop_down", "options": [*MIMICS.values()]}} if chest_book.READY and chest_book.can_catch() else {}),
            "整图地图": {"type": "drop_down", "options": [*FULL_REGIONS, BOTH_MAPS]},
            "录制文件": {"type": "file_selector", "selector_type": "file",
                         "dialog_title": "选择录制", "filter": "录制 (*.json)"},
            "路线文件": {"type": "file_selector", "selector_type": "file",
                         "dialog_title": "选择路线", "filter": "路线 (*.json)"},
            "发现后": {"type": "drop_down", "options": ["记录并继续", *(["记录并去抓"] if catch_skips.READY else []), "记录并停止"]},          # 中间那一项是 route_catch.GO
            capture_plan.CAP: {"type": "drop_down", "options": [*capture_plan.TINTS]},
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
        self._grid_contexts = {}
        self._grid_unavailable_regions = set()
        self._grid_unavailable_notified = set()

    # ---- 输入 ----
    # 子会话模式：游戏在 ok 子会话里（截图方式 ChildSession）。键鼠全部交给子会话里的管理员输入助手
    # （src/kibo/camera_agent.py），不碰主人桌面，也不需要游戏在主桌面前台。
    _child = None

    def _refresh_guard(self, *, clicking=False):
        _check_route_active(self)
        if summary := vars(self).get("_run_summary"):
            summary.check()
        if not getattr(self, "_refresh_enabled", False) or getattr(self, "_checking_refresh", False):
            return
        local = datetime.now(BEIJING)
        refresh_window = local.hour == 4 and local.minute < 10
        now, skipped = time.monotonic(), vars(self).get("_refresh_paused", 0.)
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
            visible, cards, running = 0, 0, False
            # 用户让关的才替他关。自己的桌面上，正借着 AI 的出口按别的（_lent_hands）的时候不关：两件事会抢同一个出口。正点着大地图的不管：那一下点哪里是照旧画面定的
            may_shut = (not clicking and (self._child is not None or KiboRouteTask._own_desk(self) and "_ai_child" not in vars(self)) and self.config.get(MONTHLY) is True
                        and server_trial.real(self) == "zh-CN")
            card_next = 0.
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
                current = datetime.now(BEIJING)
                if current.hour == 4 and current.minute < 10 and (watch := vars(self).get("_stall")) is not None:
                    watch.beat()  # 4 点刷新窗口内等玩家处理是正常等待，窗口外仍受看门狗约束
                if not paused:
                    paused = self._card_up = True
                    running = vars(self).get("_holding") is True and time.monotonic() - vars(self).get("_forward_since", math.inf) >= AUTO_RUN_S
                    _rest_motion(self)
                    self._tap_interrupted = time.monotonic()
                    if getattr(self, "logger", None) is not None:
                        KiboRouteTask._jot(self, "画面像月卡或奖励提示，已松键暂停，等回到大世界")
                    self._holding = False            # 先记再松，见 _wait_front
                    if self._child:
                        self._child.call("release_all")
                    else:
                        for key in set(getattr(self, "_pressed", ())) | {self.config.get("前进键", "w")}:
                            self._force_release(key)
                    MapService.instance().set_flight_status("4 点刷新已暂停，请依次关闭月卡和奖励提示，返回大世界")
                KiboRouteTask._mind_box(self)           # 小地图没了，也可能是号被退出来了
                self.executor.check_enabled(check_pause=False)
                if may_shut and time.monotonic() >= card_next:
                    card_next = time.monotonic() + CARD_LOOK_S
                    cards = cards + 1 if KiboRouteTask._daily_card(self, frame) else 0
                    if cards >= 2:                      # 光凭小地图没了不动手，要连着两眼认准
                        cards, may_shut = 0, KiboRouteTask._shut_card(self, running)
                time.sleep(.4)
        finally:
            self._checking_refresh = self._card_up = False
            self._refresh_next = time.monotonic() + (.25 if refresh_window else 1.)
            if paused:
                self._refresh_paused = skipped + time.monotonic() - now          # 里面等他切回来的已经扣过，不能再扣一遍
                MapService.instance().set_flight_status("")
        _check_route_active(self)
        return paused

    def _daily_card(self, frame):
        """这一眼是不是每天的月卡、奖励画面。"""
        from src.kibo.channel import pages
        from src.kibo.map_service import newest
        from src.tasks.AIControlTask import look_at
        if frame is None:                       # 一动不动的画面不给新的
            frame = newest(self.executor)
        return frame is not None and pages.recognise(look_at(self, frame, self.ocr(frame=frame) or ())).scene in ("monthly_card", "reward")

    def _shut_card(self, running=False):
        """关掉它，回到大世界，等定位认出人来。关不掉的返回假，这一次弹窗里不再试，等用户自己关。running：弹出来以前正往前飞，游戏记着自动前进。
        不走 _back_in：花掉的时间由 _refresh_guard 收尾时一起算，两边都加就多扣一遍。"""
        self.log_info("弹出了每天的月卡、奖励画面，替你关掉")
        self._shutting = True
        try:
            self._restore_game() if self._child is not None else KiboRouteTask._walk_out(self)
        except (SignedOut, UpdateRequired):
            raise
        except LaunchPaused as error:
            _check_route_active(self)           # 用户点了停止的，照停
            self.info_set("游戏准备", "")         # 还没停，首页不能一直写着那句
            self.log_info(f"月卡、奖励画面没关成：{error}。请自己关掉，回到大世界会接着跑", notify=True)
            return False
        finally:
            self._shutting = False
        if running and self._child is not None:         # 自己的桌面每两秒松一下前进，游戏不会自己接着往前。要再点一下才停，不然没人转向、没人管高度地直飞。画面盖着的时候点会被吞掉，所以等回来了再点
            self._child.call("tap", key=str(self.config.get("前进键", "w")), seconds=.05)
        KiboRouteTask._await_fix(self, lambda: self.executor.check_enabled(check_pause=False))
        return True

    def _walk_out(self):
        """自己的桌面上关掉它：照作业走回大世界那一套，一屏一屏地关，关不关照「自动关闭每日月卡画面」。
        后台那条路（_restore_game）全靠后台桌面里的助手。中间他切走的，等他回来接着关。"""
        from src.kibo.channel import scenes, work
        from src.tasks.hunt_hands import AGAIN, STOLEN, RouteHands
        for _ in range(1 + AGAIN):
            try:
                work.go(RouteHands(self, None), (*scenes.WORLD, "battle", "boss_battle"))
                return
            except LaunchPaused:                # 号被退出来的也是 Halted：照原样往外抛
                raise
            except work.Away:
                self._require_front()
            except work.Halted as halt:
                raise LaunchPaused(str(halt).rstrip("。")) from halt
        raise LaunchPaused(STOLEN)

    def _lag_read(self, frame=None):
        from src.kibo.route import parse_latency
        frame = self.next_frame() if frame is None else frame
        if frame is None:
            return None
        boxes = self.ocr(0., .955, .16, 1., frame=frame) or ()
        return parse_latency("".join(b.name for b in boxes))

    def _lag_guard(self):
        """左下角延迟 ≥800ms 或「--ms」连续两次：松开按键原地等网络恢复（<500ms 连续两次，最多 90 秒），
        等待时间不计入导航时钟，免得把网络卡顿当成被困（主人 2026-12-11）。
        等满了还没好的先照飞，过一阵再为它停，一回比一回隔得久：延迟一直这么高的、字认错的，会等 90 秒、飞三四秒，没完没了。
        照飞的时候照样每两秒读一次，好过了就从头算。"""
        from src.kibo.route import LAG_BAD_MS, LAG_OK_MS
        now = time.monotonic()
        if getattr(self, "_checking_lag", False) or now < getattr(self, "_lag_next", 0.):
            return False
        self._lag_next = now + 2.
        self._checking_lag = True
        try:
            ms = self._lag_read()
            if ms is not None:
                self._lag_last = "--ms" if ms == float("inf") else f"{ms:.0f}ms", now
            if not getattr(self, "_lag_seen", False):
                self._lag_reads = getattr(self, "_lag_reads", 0) + 1
                if ms is not None or self._lag_reads == 10:
                    self._lag_seen = True
                    self.log_info(f"左下角延迟读数：{'读不到' if ms is None else ms}（网络卡顿检测）")
            self._lag_fine = vars(self).get("_lag_fine", 0) + 1 if ms is not None and ms < LAG_OK_MS else 0
            if self._lag_fine >= 2:                 # 好过了：下回再卡，照样停下来等
                self._lag_quiet, self._lag_rounds = 0., 0
            if ms is None or ms < LAG_BAD_MS or now < vars(self).get("_lag_quiet", 0.):
                self._lag_bad = 0
                return False
            self._lag_bad = getattr(self, "_lag_bad", 0) + 1
            if self._lag_bad < 2:
                return False
            self._lag_bad = 0
            shown = "--" if ms == float("inf") else f"{ms:.0f}"
            _rest_motion(self)
            self.log_info(f"网络卡顿（左下角延迟 {shown}ms），松开按键等网络恢复")
            if vars(self).get("_holding"):
                self._hold_forward(False)      # 按满三秒的前进光松开不会停，游戏自己接着往前走：先照规矩停下
            if self._child:
                self._child.call("release_all")
            else:
                for key in set(getattr(self, "_pressed", ())) | {self.config.get("前进键", "w")}:
                    self._force_release(key)
            self._holding = False
            start, good, back, skipped = time.monotonic(), 0, False, vars(self).get("_refresh_paused", 0.)
            while time.monotonic() - start < 90 and good < 2 and not back:
                self.executor.check_enabled(check_pause=False)
                time.sleep(1.)
                KiboRouteTask._stand(self, "lag", ms=self._lag_last[0])
                ms = self._lag_read()
                if ms is not None:
                    self._lag_last = "--ms" if ms == float("inf") else f"{ms:.0f}ms", time.monotonic()
                good = good + 1 if ms is not None and ms < LAG_OK_MS else 0
                back = KiboRouteTask._mind_box(self)            # 卡着卡着就断了线的，框上读不到延迟，干等没有用
            waited = time.monotonic() - start
            self._refresh_paused = skipped + waited          # 里面等他切回来的已经扣过，不能再扣一遍
            KiboRouteTask._stand(self)
            fine = back or good >= 2
            self._lag_rounds = 0 if fine else vars(self).get("_lag_rounds", 0) + 1
            quiet = LAG_QUIET_S * self._lag_rounds
            self._lag_next, self._lag_quiet = time.monotonic() + 2., time.monotonic() + quiet
            self.log_info(f"网络{'断过，重新进来了' if back else '已恢复' if fine else '仍不稳定'}，等了 {waited:.0f} 秒，继续跑图"
                          + ("" if fine else f"。{quiet / 60:.0f} 分钟内不再为这个停"))
            return True
        finally:
            self._checking_lag = False

    def _helpers_back(self, ask=False):
        """后台桌面的两个助手都在，才接着往下做。断了就松开键、停在原地等它们接上；等过返回 True。没断的时候只读几个现成的值。
        ask：取不到画面、按键没有回话时用，先问清楚是不是断了。等不回来就抛 LaunchPaused，整趟停在这里：接着往下跳，只会把剩下的一段段全跳完。"""
        child, keeper = vars(self).get("_child"), helpers_alive.KEEPER
        if child is None or vars(self).get("_mending"):
            return None
        seen, begun = vars(self).get("_breaks_seen", keeper.breaks), time.monotonic()

        def broke():
            return getattr(child, "lost", None) is True or keeper.broken or keeper.breaks != seen

        def check():
            self.executor.check_enabled(check_pause=False)
            _check_route_active(self)
            if summary := vars(self).get("_run_summary"):
                summary.check()
            if (watch := vars(self).get("_stall")) is not None:
                watch.beat()
        if ask and not broke():
            keeper.doubt("跑图取不到画面，或者按键没有回话", now=True)
            told = False
            while keeper.busy and not broke():
                check()
                time.sleep(.1)
                if not told and time.monotonic() - begun >= DOUBT_SAY_S:
                    told = True
                    self.log_info("后台桌面的助手没有回话，正在看是不是断了，先停在原地。不用你动手")
        if not broke():
            return None
        from src.kibo.camera_agent import ChildInputError
        from src.kibo.map_service import MapService
        self._mending = True
        try:
            self.log_info(f"后台桌面的助手断了，停在原地等它接上，最多等 {HELPER_WAIT_S / 60:.0f} 分钟")
            if sent := vars(self).get("_last_sent"):
                KiboRouteTask._jot(self, f"最后一次按键：{sent[0]}，{begun - sent[1]:.1f} 秒前，{sent[2]}")
            self.info_set("跑图状态", "后台桌面的助手断了，停在原地等它接上")
            MapService.instance().set_flight_status("后台桌面的助手断了，停在原地等它接上")
            _rest_motion(self)
            if getattr(child, "lost", None) is not True:     # 只是截图助手断了，键还松得开。输入助手断了的，那边已经松过
                running = self._holding and begun - vars(self).get("_forward_since", begun) >= AUTO_RUN_S
                with suppress(ChildInputError):
                    child.call("release_all")
                    if running:                              # 游戏的自动前进要再点一下才停
                        child.call("tap", key=str(self.config.get("前进键", "w")), seconds=.05)
            self._holding = False
            vars(self).get("_pressed", set()).clear()
            child.regain(check, time.sleep, HELPER_WAIT_S)
            KiboRouteTask._await_fix(self, check)
        except helpers_alive.HelperGone as gone:
            raise LaunchPaused(f"{gone}{KiboRouteTask._stopped_at(self)}") from gone
        finally:
            self._mending = False
            waited = time.monotonic() - begun
            self._refresh_paused = vars(self).get("_refresh_paused", 0.) + waited
            MapService.instance().set_flight_status("")
        self._breaks_seen, self._tap_interrupted = keeper.breaks, begun
        self._blind_t = self._helper_back_at = time.monotonic()
        if keys := vars(self).get("_flight_keys"):
            keys.clear()
        cut, child.cut = set(child.cut), set()
        if cut & {"space", "ctrl"}:                          # 升降键按了多久说不准，照按键推算的高度不能再信
            if book := getattr(getattr(vars(self).get("_debug"), "nav", None), "owner_alt", None):
                book.lose()
            if flight := vars(self).get("_flight"):
                flight.bound.invalidate()
        self.log_info(f"{helpers_alive.BACK}，等了 {waited:.0f} 秒，接着跑")
        self.info_set("跑图状态", "助手接上了，接着跑")
        return True

    def _await_fix(self, check):
        """刚接回来，定位要几秒才认得出人在哪。飞着的等一等它，不然马上又当成丢了定位。"""
        locator, until = vars(self).get("_route_locator"), time.monotonic() + HELPER_LOOK_S
        while locator and vars(self).get("_in_navigation") and time.monotonic() < until and not locator.state().located:
            check()
            time.sleep(.3)

    def _stopped_at(self):
        """停在哪一段、怎么接着跑，接在停下的原因后面。"""
        summary = vars(self).get("_run_summary")
        left = [name for result in summary.maps.values() for name, end in result.segments.items() if end == "未到段尾"] if summary else []
        return f"。停在{left[-1]}，接上以后从这一段接着跑就行" if left else ""

    def _through_break(self, do, fine=lambda result: True):
        """做一件事。做的时候助手断过、又没做成的，接上以后从头再做一遍，不算失败，也不往下跳。"""
        from ok.task.exceptions import CaptureException, CaptureBusyException, WaitFailedException
        from cv2 import error as VisionError

        def because():
            """刚断过，或者就是现在断着。里面自己等过的，也算在这两分钟里。"""
            return KiboRouteTask._helpers_back(self, ask=True) or time.monotonic() - vars(self).get("_helper_back_at", -math.inf) < 120
        try:
            result = do()
            if fine(result) or not because():
                return result
        except (RuntimeError, ValueError, OSError, CaptureException, CaptureBusyException, WaitFailedException, VisionError) as error:
            if not because():
                raise
            self._diagnostic(f"助手断过，没做成（{error}），从头再来一遍")
        return do()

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

    # ---- 停着不动：在等什么、等了多久（standing.py、docs/spec/standstill.md） ----

    def _stand(self, key="", **fill):
        """人停在原地等的时候，每一圈都来说一声在等哪一样；又走起来了传空的。满 15 秒，首页和日志各说一句。"""
        book = vars(self).get("_standing")
        if book is None:
            if not key:
                return
            from src.kibo.map_service import MapService
            book = self._standing = standing.Standing(lambda *args: KiboRouteTask._stand_say(self, *args), lambda *args: KiboRouteTask._stood(self, *args),
                                                      lambda: time.monotonic(), lambda: standing.told(MapService.instance().flight_status))
        book.wait(key, **fill) if key else book.go()

    def _stand_say(self, text, key, waited, first):
        from src.kibo.map_service import MapService
        MapService.instance().set_flight_status(text)
        if first:
            self.log_info(text)
            KiboRouteTask._jot(self, f"停了 {waited:.0f} 秒，在等{standing.NAMES[key]}。{KiboRouteTask._clues(self)}")

    def _stood(self, kinds, waited):
        from src.kibo.map_service import MapService
        service = MapService.instance()
        if standing.told(service.flight_status):
            service.set_flight_status("")
        KiboRouteTask._jot(self, f"又动起来了，一共停了 {waited:.0f} 秒，等过{'、'.join(standing.NAMES[key] for key in kinds)}")

    def _jot(self, text):
        """只写进日志和跑图记录，首页不显示。记不成也不能耽误手上的事。"""
        with suppress(Exception):
            self.logger.info(text)
        with suppress(Exception):
            if (recorder := vars(self).get("_recorder")) is not None:
                recorder.event(text)

    def _clues(self):
        """这一刻手上有什么线索，写成一行：玩家打包来的日志，靠它认出停下来是哪一种。问不出来的不写。"""
        mine, now, rows = vars(self), time.monotonic(), []
        if sent := mine.get("_last_sent"):
            rows.append(f"最后一次按键：{sent[0]}，{now - sent[1]:.1f} 秒前，{sent[2]}")
        with suppress(Exception):
            at = self.executor._last_frame_time
            rows.append(f"最近一帧：{time.time() - at:.1f} 秒前" if at else "最近一帧：还没有过")
        with suppress(Exception):
            rows.append(f"定位：{mine['_route_locator'].locator_facts()}")
        if lag := mine.get("_lag_last"):
            rows.append(f"左下角延迟：{lag[0]}，{now - lag[1]:.0f} 秒前读的")
        if hint := mine.get("_hint_last"):
            rows.append(f"右下角的字：「{hint[0][:40]}」，{now - hint[1]:.0f} 秒前读的")
        with suppress(Exception):
            if (child := mine.get("_child")) is None:
                rows.append(f"最前面的程序：{pc_look.in_front() or '问不出来'}")
                rows.append("游戏是管理员身份，软件不是，按键进不去" if pc_look.higher(self.hwnd) else "管理员身份：软件不比游戏低")
            else:
                keeper = helpers_alive.KEEPER
                rows.append(f"输入助手：{'断着' if getattr(child, 'lost', None) is True else '连着'}，截图助手：{'断着' if keeper.broken else '正在问' if keeper.busy else '好'}")
                if threading.get_ident() == mine.get("_main_thread"):          # 助手不说话时一问要等半分钟，不能把看门狗那条线也拖住
                    top = KiboRouteTask._desk_top(self)
                    bare = not top and self.hwnd.info().get("foreground") is False          # 一个窗口都没有，和游戏在最前面不是一回事
                    rows.append(f"后台桌面最前面：{'一个窗口都没有' if bare else top or '没有别的窗口'}")
        return "；".join(rows)

    def _from_outside(self):
        """看门狗那条线隔几秒来看一眼：主线程卡在一步里的时候，自己说不了话。只说话、替框架接着跑；窗口不对的替它把键松开，不按键。"""
        mine, now = vars(self), time.monotonic()
        book, watch = mine.get("_standing"), mine.get("_stall")
        if KiboRouteTask._window_out(self):
            if not mine.get("_fronting"):
                KiboRouteTask._out_alone(self)
            return
        if book is not None and book.key == "window" and not mine.get("_fronting"):
            KiboRouteTask._stand(self)
        if (mine.get("_fronting") or mine.get("_mending") or mine.get("_card_up")
                or getattr(self, "paused", False) is True or getattr(getattr(self, "executor", None), "paused", False) is True):
            return
        quiet = now - max(mine.get("_main_beat", now), watch.last)
        if book is not None and book.key:
            if book.key == "busy" and quiet < standing.SAY_S:
                book.go()
            book.look()
            return
        if quiet < standing.SAY_S:
            self._hung = None
            return
        away = mine.get("_child") is None and mine.get("_took_over") is True and not self._game_front()
        if mine.get("_hung") != watch.last:
            self._hung = watch.last
            KiboRouteTask._jot(self, f"{quiet:.0f} 秒没有动静。{KiboRouteTask._clues(self)}；停在 {standing.where(mine.get('_main_thread'))}")
            if away:
                self.log_info("游戏不在前台：切回游戏后自动继续")          # 卡在框架要画面那一步里：首页照这一句认
        if not away and not mine.get("asks") and (mine.get("_child") is not None or mine.get("_took_over") is True):
            KiboRouteTask._stand(self, "busy", since=now - quiet)

    def _out_alone(self):
        """窗口不对，框架把软件停了，主线程还卡在它里面：由看门狗这条线说话、松键。等掉的时间从框架停下的那一刻算（_out_over）。"""
        mine = vars(self)
        if mine.get("_outed") is None:
            self._outed = self._frame_paused
            self._tap_interrupted = time.monotonic()
            for key in set(mine.get("_pressed") or ()) | ({self.config.get("前进键")} if mine.get("_holding") else set()):
                KiboRouteTask._lift_stopped(self, key)
        KiboRouteTask._stand(self, "window", since=self._frame_paused)
        if mine.get("_fronting"):                # 主线程刚好自己走到了等的那一步，它会自己数
            self._outed = None

    def _out_over(self):
        """上面那一段过去了：导航的钟不走这一段。要赶在主线程接着跑以前算，不然它一回来就当成困住了。"""
        if (at := vars(self).pop("_outed", None)) is not None:
            self._main_beat = time.monotonic()               # 窗口不在的那一段不是它卡住了
            self._refresh_paused = vars(self).get("_refresh_paused", 0.) + self._main_beat - at

    def _desk_top(self, refresh=False):
        """后台桌面最前面是哪一种窗口，只问种类，不读标题。就是游戏、问不出来的，是空的。"""
        info = self.hwnd.info(refresh=refresh)
        if not isinstance(info, dict) or info.get("exists") is not True or info.get("foreground") is not False:
            return ""
        front = info.get("foreground_window")
        return str(front.get("class") or "") if isinstance(front, dict) else ""

    def _desk_blocker(self, refresh=False):
        """后台桌面里挡在游戏前面的是哪一种窗口。游戏没反应时 Windows 盖上来的替身不算：画面也停着，照丢了画面、丢了定位的规矩走。"""
        kind = KiboRouteTask._desk_top(self, refresh)
        return "" if kind == GHOST else kind

    def _front_is_game(self, who):
        """请游戏回到最前面，助手说已经是了，最前面却还是那个窗口：它是游戏自己另开的。助手按进程认，window_info 只比窗口号。"""
        return self.hwnd.bring_to_front() is True and KiboRouteTask._desk_blocker(self, True) == who

    def _picture_moves(self):
        from ok.task.exceptions import CaptureBusyException, CaptureException
        try:
            return _short_capture(self) is not None
        except (CaptureBusyException, CaptureException):
            return False

    def _desk_front(self):
        """后台桌面里别的窗口跑到最前面，按键就全打给它，助手照样回「按了」，人停在半空。飞的时候隔几秒看一眼，
        连着两眼都不是游戏，就松开键、请游戏回来，等过返回真。叫不回来的整趟停下说清楚。只在后台桌面里。"""
        if vars(self).get("_child") is None or time.monotonic() < vars(self).get("_front_next", -math.inf):
            return False
        fine, self._front_next = vars(self).get("_front_fine", -math.inf), time.monotonic() + DESK_FRONT_EVERY_S
        own = vars(self).setdefault("_own_windows", set())
        try:
            if not KiboRouteTask._desk_blocker(self):
                self._front_fine = time.monotonic()
                return False
            time.sleep(.3)
            who = KiboRouteTask._desk_blocker(self, True)
            if who in own and KiboRouteTask._front_is_game(self, who):       # 认过一回的，不松键，问一声就走。别的程序也会有同一种窗口，所以每回都问
                self._front_fine = time.monotonic()
                return False
        except Exception:                                    # 问不出来的，照旧飞
            return False
        if not who:
            return False
        begun, child, outer = time.monotonic(), self._child, getattr(vars(self).get("_standing"), "key", "")
        self.log_info("后台桌面里有别的窗口跑到了游戏前面，按键进不去：先停下，请游戏回到最前面")
        KiboRouteTask._jot(self, f"挡在前面的是 {who}")
        _rest_motion(self)
        running = self._holding and begun - vars(self).get("_forward_since", begun) >= AUTO_RUN_S
        self._holding, self._tap_interrupted = False, begun
        child.call("release_all")
        vars(self).get("_pressed", set()).clear()
        blocked, mine = 0., False
        while who:
            now = time.monotonic()
            self.executor.check_enabled(check_pause=False)
            _check_route_active(self)
            KiboRouteTask._stand(self, "front")
            if blocked >= DESK_FRONT_S:
                raise LaunchPaused(f"游戏不在后台桌面的最前面，请了 {DESK_FRONT_S:.0f} 秒也没回来。请到「后台桌面」页，把挡在游戏前面的窗口关掉，再点开始{KiboRouteTask._stopped_at(self)}")
            if mine := KiboRouteTask._front_is_game(self, who):
                own.add(who)
                break
            time.sleep(.5)
            if KiboRouteTask._picture_moves(self):           # 画面也停着的，是游戏自己没反应，请不回来不怪那个窗口。一直这样有看门狗管
                blocked += time.monotonic() - now
            who = KiboRouteTask._desk_blocker(self, True)
        KiboRouteTask._stand(self, outer)                    # 见 _wait_to_see
        child.call("release_all")
        if running:                                          # 游戏的自动前进要再点一下才停。挡着的时候点不进去
            child.call("tap", key=str(self.config.get("前进键", "w")), seconds=.05)
        keys, now = vars(self).get("_flight_keys"), time.monotonic()
        if keys and not mine and any((keys.pressed(name) or -math.inf) >= fine for name in ("up", "down")):       # 这一段里按的升降没进游戏，照按键推算的高度不能再信
            if book := getattr(getattr(vars(self).get("_debug"), "nav", None), "owner_alt", None):
                book.lose()
            if flight := vars(self).get("_flight"):
                flight.bound.invalidate()
        self._refresh_paused, self._front_fine = vars(self).get("_refresh_paused", 0.) + now - begun, now
        self.log_info(f"{'前面的是游戏自己开的窗口，不用管' if mine else '没有别的窗口挡着了'}，等了 {now - begun:.0f} 秒，接着跑")
        return True

    def _game_front(self):
        return self._child is not None or bool(self.hwnd and self.hwnd.is_foreground())

    def _invalidate_ascent(self, key):
        if key == "space" and getattr(self, "_owner_replay", False):
            callback = vars(self).get("_coverage_ascent")
            if callback:
                callback(time.monotonic())

    def send_key_down(self, key, after_sleep=0):
        self._invalidate_ascent(key)
        self._refresh_guard()
        if hasattr(self, "_pressed"):
            self._pressed.add(key)
        if self._child is None:
            done = super().send_key_down(key, after_sleep=after_sleep)
            KiboRouteTask._note_key(self, key, True)
            return done
        self._child.call("key_down", key=str(key))
        if after_sleep:
            self.sleep(after_sleep)

    def send_key_up(self, key, after_sleep=0):
        if key in ("space", "ctrl"):
            self._last_vertical_input = time.monotonic()
        if hasattr(self, "_pressed"):
            self._pressed.discard(key)
        if self._child is None:
            stopped = getattr(getattr(self, "executor", None), "paused", False) is True            # 软件被停下时框架先睡再松：升降键会一直按到窗口回来
            if self._game_front() and not stopped or not KiboRouteTask._let_go(self, key):       # 游戏不在前面时框架一声不吭地不松，键就一直按在他正用的程序里
                done = super().send_key_up(key, after_sleep=after_sleep)
            else:
                done = None
            KiboRouteTask._note_key(self, key, False)
            return done
        self._child.call("key_up", key=str(key))
        if after_sleep:
            self.sleep(after_sleep)

    def send_key(self, key, down_time=0.02, interval=-1, after_sleep=0):
        self._invalidate_ascent(key)
        self._refresh_guard()
        if self._child is None:
            KiboRouteTask._sent(self, f"点一下 {key}")
            return super().send_key(key, down_time=down_time, interval=interval, after_sleep=after_sleep)
        self._child.call("tap", key=str(key), seconds=down_time)
        if after_sleep:
            self.sleep(after_sleep)

    def click(self, x=-1, y=-1, *args, after_sleep=0, **kwargs):
        if self._child is None and (0 < x < 1 or 0 < y < 1):       # 框架见画面不是 16:9，会把点往四边挪。我们的点是照整张画面除出来的，自己乘回去，和后台的助手一样
            width, height = self.width, self.height
            x, y = min(width - 1, round(width * x)), min(height - 1, round(height * y))
        if self._refresh_guard(clicking=True):
            return False  # 弹窗前根据旧画面选定的坐标已过期
        KiboRouteTask._screen_before_click(self)
        self._guard_foreign_map_input()
        KiboRouteTask._uncovered(self, x, y)
        if time.monotonic() >= getattr(self, "_wheel_click_until", math.inf):
            return False
        _check_route_active(self)
        if self._child is None:
            return super().click(x, y, *args, after_sleep=after_sleep, **kwargs)
        if not (0 <= x <= 1 and 0 <= y <= 1):
            h, w = self.frame.shape[:2]
            x, y = x / w, y / h
        self._child.call("click", x=float(x), y=float(y))
        if after_sleep:
            self.sleep(after_sleep)

    def _uncovered(self, x, y, left=None):
        """自己的桌面上，真要点下去以前问一句 Windows：(x, y) 这个像素上是不是游戏。盖着别的程序的先等等，一直不走就不点，抛 Covered 说清是谁。
        返回等过没有。_covered_by 是弹出来说过、还没让开的那一个：让开了就清掉，下回再盖住再说。
        left(谁)：是不是他自己切走了，不是窗口挡路。是就不等了。"""
        if self._child is not None:
            return False
        from src.kibo.pc_look import covering
        begun, waited = time.monotonic(), False
        while name := covering(getattr(self, "hwnd", None), x, y):
            waited, spent = True, time.monotonic() - begun
            if left is not None and left(name):
                break
            if spent >= COVER_S:
                if (seen := kicked.sight) is not None:
                    seen.away(vars(self).get("_entered"))
                raise Covered(f"要点的地方被其他窗口挡住了，挡着的是「{name}」。请把它挪开或者关掉，再点开始。")
            if spent >= COVER_TELL_S and not vars(self).get("_covered_by"):
                self._covered_by = name
                self.log_info(f"「{name}」的窗口盖住了游戏里要点的地方，等它让开再点", notify=True)
            self.sleep(.5)
        self._covered_by = ""
        return waited

    def scroll_relative(self, x, y, count):
        KiboRouteTask._uncovered(self, round(self.width * x), round(self.height * y))
        return super().scroll_relative(x, y, count)

    def _note_scene(self, boxes, shape, circle, old):
        """新的认屏幕（channel/pages.py）和旧判断并排写进日志，只看不动。攒几趟，差别都说得清了再换过去。"""
        from src.kibo.channel import pages
        try:
            seen = pages.recognise(pages.Look(pages.read(boxes, shape[1], shape[0]), minimap=circle,
                                              lang=vars(self).get("_game_lang") or "zh-CN"))
        except Exception as error:
            self.logger.warning(f"场景核对失败：{error}")
            return
        if vars(self).get("_scene_pair") != (old, seen.scene):
            self._scene_pair = old, seen.scene
            self.log_info(f"场景核对：旧判断「{old}」，新判断「{seen.name}」，把握 {seen.sure:.1f}")

    def _prepare_game(self, manager, active, child=None, *, reserved=False, midway=False):
        """把游戏带进大世界。怎么走看 camera.enter_world，这里只有跑图自己的事：重开次数、总时限、卡死看守、画面留档。"""
        from ok.child_session import win_api
        from src.kibo.camera import enter_world
        from src.kibo import game_launcher as launch
        from src.kibo.camera_agent import ChildInputClient

        def reserve_restart():
            nonlocal reserved
            if child is not None and not reserved:
                used = vars(self).get("_game_recoveries", 0)
                if used >= MAX_GAME_RECOVERY:
                    raise launch.LaunchPaused("本趟已达到游戏重开上限，请手动检查游戏")
                self._game_recoveries = used + 1
                reserved = True
                self.log_info(f"恢复画面时需要重新进入游戏，本趟第 {used + 1} 次")

        def check():
            _check_route_active(self)
            if summary := vars(self).get("_run_summary"):
                summary.check()
            if not active():
                raise launch.LaunchPaused("子会话准备已停止")
            if (watch := vars(self).get("_stall")) is not None:
                watch.beat()  # 启动器与慢加载各有独立时限，观察仍在持续。

        def seen(frame, boxes, circle, state):
            if len({b.name for b in boxes}.intersection(launch.MENU_WORDS)) >= 4:
                self._feedback("esc_menu", frame)
            KiboRouteTask._note_scene(self, boxes, frame.shape, circle, state)
            if state == "遇到氪金画面":
                self._feedback("paid_screen", frame)

        def tell(text):
            self.asks = text if text in launch.ASKS else ""             # 正等着用户做什么。AI 问「好了没有」时说得出来（ai_door.job）
            self.log_info(text, notify=bool(self.asks) or text == launch.HERE["maybe_here"])       # 要他动手的弹出来：首页这时写着「不用管它」

        client = child or ChildInputClient()
        try:
            enter_world(self, manager, win_api.child_session_id(), check, client, notify=tell,
                        entry=self.config.get(launch.ENTER, True) is True,
                        monthly=self.config.get(launch.MONTHLY) is True, opening=reserve_restart, seen=seen, midway=midway)
        except launch.LaunchPaused as error:
            if isinstance(error, launch.SignedOut):
                self._out = type(error)(str(error))                     # 打群落的手把别的停法当成「等人帮一下」，这一种不等
            else:
                self._entered = False                                   # 请用户动过手了，再回来停在标题页就不奇怪
            self.info_set("游戏准备", str(error))
            if not vars(self).get("_shutting") or isinstance(error, (launch.SignedOut, launch.UpdateRequired)):      # 月卡画面没关成的还接着跑，不是停下来的缘故（run_index）
                self.log_info(f"游戏准备暂停：{error}")
            raise
        finally:
            self.asks = ""
            if child is None:
                client.close()

    def _game_lost(self):
        """游戏关掉或掉线时返回一句原因，否则返回 None。只读窗口信息和画面文字。
        号被顶下线、被查的不是掉线，不许重开：抛 SignedOut，整趟停在这里。用自己的桌面玩的也看，别的不管。"""
        from src.kibo.map_service import newest, uses_child_session
        from ok.task.exceptions import TaskDisabledException
        back = uses_child_session()
        try:
            from ok import og
            info = og.device_manager.child_session_client().call("window_info") if back else {"exists": True}
        except TaskDisabledException:
            raise
        except Exception:
            return None
        if not isinstance(info, dict) or type(info.get("exists")) is not bool:
            return None
        if not info["exists"]:
            return "游戏窗口不见了，可能崩溃或被关掉"
        try:
            frame = self.next_frame()
            if frame is None:                   # 一动不动的画面不给新的
                frame = newest(self.executor)
            boxes = self.ocr(0., 0., 1., 1., frame=frame) or ()
        except TaskDisabledException:
            raise
        except Exception:
            return None
        cut = frame is not None and KiboRouteTask._signed_out(self, boxes, frame)
        if not back:
            return None
        if cut:
            return "游戏掉线了"
        joined = "".join(b.name for b in boxes)
        lost = [word for word in GAME_LOST_WORDS if word in joined]
        if lost == ["重新连接"] and title_screen(joined):
            return None                         # 标题页的入口有时就写「重新连接」。怎么到的标题页说不清，不能当成掉线自己登回去
        return "游戏掉线了" if lost else None

    def _signed_out(self, boxes, frame):
        """这一眼上是不是游戏自己把号退出来的那个框（src/kibo/kicked.py）。断线的返回真，不是的返回假，别的几种都抛错：整趟停。"""
        if not kicked.likely(b.name for b in boxes):
            return False
        from src.kibo.channel import pages
        from src.tasks.AIControlTask import look_at
        self._sent_out(boxes, frame)
        out = pages.signed_out(look_at(self, frame, boxes))
        if out is not None and out.kind == kicked.UPDATE:
            self._out = UpdateRequired()
            _check_route_active(self)
        return out is not None

    def _box_up(self):
        """定不了位的时候隔一会儿看一眼，是不是游戏自己把号退出来了。正中间有那么大一块白的，才去认字。
        等满 12 秒再管就晚了：这期间会按空格、按 M，说不准会把那个框按掉，露出标题页。返回真是断线了，要重新进游戏。"""
        from ok.task.exceptions import CaptureBusyException, CaptureException
        from src.kibo.map_service import newest
        if time.monotonic() < vars(self).get("_box_next", -math.inf):
            return False
        try:
            frame = _short_capture(self)        # 飞着的时候也走这里：要记着正在取画面，卡住了才会松开前进
        except (CaptureBusyException, CaptureException):
            frame = None
        self._box_next = time.monotonic() + BOX_EVERY_S
        if frame is None:                       # 一动不动的画面不给新的：最后那张就是现在的样子
            frame = newest(self.executor)
        if frame is None or not kicked.panel(frame):
            return False
        self._box_next += BOX_READ_S - BOX_EVERY_S
        cut = KiboRouteTask._signed_out(self, self.ocr(frame=frame) or (), frame)
        if cut and self._child is None:
            self._out = LaunchPaused("游戏掉线了。请重新进到大世界，再点开始。")
            _check_route_active(self)
        return cut

    def _rejoin(self, redo=False):
        """断线了：接回大世界。正在传送的，还有 redo 的，手上这一步接不上了，抛 Rejoined，从头来。"""
        self._restore_game(known=True)
        if redo or vars(self).get("_moving"):
            raise Rejoined("游戏掉线重连过，这一步要重来")

    def _wake_child(self):
        """后台桌面里的游戏不理按键：请助手全部松一遍，让最前面离开游戏一下再回来（camera_agent 的 wake）。返回它动手以前看到的样子，没做成的只有 error。"""
        from ok.child_session import win_api
        from src.kibo.camera_agent import ChildInputError, ChildInputLost
        _rest_motion(self)
        self._holding, self._tap_interrupted = False, time.monotonic()
        try:
            self._child.call("release_all")
            vars(self).get("_pressed", set()).clear()
            seen = self._child.call("wake", session=win_api.child_session_id())
        except ChildInputLost:                               # 助手断了，照断了的规矩接
            raise
        except ChildInputError as error:
            return {"error": str(error)}
        if seen.get("back") is False:
            with suppress(Exception):
                self.hwnd.bring_to_front()
        return seen

    def _came_back(self, sample):
        """state() 每一眼都问。没定位的：号被退出来的当场停；断了线的接回大世界，返回真。
        打群落打着、等重生、等人回答的时候不接，照没定位说：它自己有一套接回来的办法，次数也由它数。"""
        if sample.located:                      # 人在大世界：他点的开始算数了；以后再停在标题页，就是半路被退出来的
            kicked.entered()
            if vars(self).get("_child") is None and (seen := kicked.sight) is not None:
                seen.world, seen.lost = True, False
            self._entered = True
            return False
        flying = getattr(self, "_in_navigation", False)
        if not KiboRouteTask._box_up(self) or getattr(self, "hunt", None) is not None and not (flying or vars(self).get("_moving")):
            return False
        KiboRouteTask._back_in(self, lambda: KiboRouteTask._rejoin(self))
        return True

    def _back_in(self, go):
        """飞着重新进一次游戏。等定位认出来再接着飞；那一两分钟不算在这一程头上，不然一回来就当成卡住了。"""
        begun = time.monotonic()
        go()
        KiboRouteTask._await_fix(self, lambda: self.executor.check_enabled(check_pause=False))
        self._refresh_paused = vars(self).get("_refresh_paused", 0.) + time.monotonic() - begun

    def _mind_box(self, redo=False):
        """等画面、又没在看定位的地方叫它。号被退出来的当场停；断线的接回大世界，返回真。"""
        if not KiboRouteTask._box_up(self):
            return False
        KiboRouteTask._rejoin(self, redo)
        return True

    def _recover_game(self, where):
        """跑图中游戏崩溃或掉线：重开游戏（不代登录）后从这一段重新开始。每趟最多 MAX_GAME_RECOVERY 次。"""
        from ok.task.exceptions import TaskDisabledException
        _check_route_active(self)
        reason = KiboRouteTask._game_lost(self)
        _check_route_active(self)
        if reason is None:
            return False
        used = vars(self).get("_game_recoveries", 0)
        if used >= MAX_GAME_RECOVERY:
            self.log_info(f"{reason}。本趟已自动重开 {used} 次，不再重试，请检查网络或游戏后再开始", notify=True)
            return False
        self._game_recoveries = used + 1
        self.log_info(f"{reason}，自动重开游戏，之后从{where}重新开始（第 {used + 1} 次）", notify=True)
        self.info_set("跑图状态", f"{reason}，正在重开游戏")
        try:
            _check_route_active(self)
            KiboRouteTask._restore_game(self, reserved=True)
            _check_route_active(self)
        except (LaunchPaused, TaskDisabledException):
            # 更新、登录或遮挡必须停止整趟，不能作为普通失败继续下一段。
            raise
        except Exception as error:
            self.log_info(f"自动重开游戏没成功：{error}。请手动把游戏开到大世界后再开始", notify=True)
            return False
        self._transfer_pending = False
        self.info_set("跑图状态", f"游戏已重开，从{where}接着跑")
        return True

    def _restore_game(self, *, reserved=False, known=False):
        """回到大世界。known：看见了断线的框，知道是怎么出来的。不知道的，半路上到了标题页就不自己进去。"""
        from ok import og
        _check_route_active(self)
        _rest_motion(self)
        city_hands.afresh(self)                 # 重新进的游戏，城里是哪一种模式要重新看
        def active():
            self.executor.check_enabled()
            return og.device_manager.uses_child_session()
        if self._child is not None:
            if vars(self).get("_holding"):
                self._hold_forward(False)
            self._child.call("release_all")
            self._holding = False
            self._pressed.clear()
        _check_route_active(self)               # 次数用完了也先看一眼：可能只是没定上位。真要重开时 _prepare_game 会拦
        self._prepare_game(og.device_manager, active, self._child, reserved=reserved,
                           midway=vars(self).get("_entered", False) and not (reserved or known))
        _check_route_active(self)
        self._entered, self._kibo_away, self._kibo_stowed, self._transfer_pending = True, False, False, False
        if known:
            self._helper_back_at = time.monotonic()         # 和助手断过一样：手上没做成的，从头再做一遍，不算失败（_through_break）
        if self._child is not None:
            self._vh_prev = self._vh_dir = self._vh_last = self._last_landing = None
            self._report_heights, self._report_height = [], None
            if direction := vars(self).get("_route_direction"):
                direction.reset()
            if flight := vars(self).get("_flight"):
                flight.bound.invalidate()
            if reset := vars(self).get("_reset_wall"):
                reset()

    def _pause_here(self, why):
        """还没起飞就停的没有总结，不在这里说出来，用户就不知道为什么停。"""
        self.info_set("游戏准备", why)
        self.log_info(f"游戏准备暂停：{why}")
        raise LaunchPaused(why)

    def _fresh_look(self):
        """现在的一张画面，取不到是 None。"""
        from ok.task.exceptions import TaskDisabledException
        try:
            return self.next_frame()
        except TaskDisabledException:
            raise
        except Exception:
            return None

    def _words(self, frame, *part, but=None):
        """这一块画面上的字，连成一串，中心落在 but（左、上、右、下，0–1）里的不要。认字出错的是空的。"""
        from ok.task.exceptions import TaskDisabledException

        def wanted(box):
            h, w = frame.shape[:2]
            return but is None or not (but[0] <= (box.x + box.width / 2) / w <= but[2] and but[1] <= (box.y + box.height / 2) / h <= but[3])
        try:
            return "".join("".join(str(box.name).split()) for box in self.ocr(*part, frame=frame) or () if wanted(box))
        except (TaskDisabledException, LaunchPaused):
            raise
        except Exception:
            return ""

    def _tested_screen(self, frame):
        """画面比例不对、只截到一角、管理员身份不够的，停下来说清楚。要赶在认大世界前面：比例不对，技能栏的位置就对不上，
        只会说「请回大世界」，他照着做永远没用。拦哪几样照清单（tested.ITEMS）。取不到画面不拦。"""
        if frame is None:
            return
        from ok import og
        seen = tested.pc(pc_look.look(getattr(og, "device_manager", None), frame))
        row = next((row for row in tested.compare(seen, (tested.RUN,)) if row.act == tested.STOP), None)
        if row is not None:
            KiboRouteTask._pause_here(self, tested.stop_shape((frame.shape[1], frame.shape[0]), seen.get("p.screen")) if row.id == "p.shape" else tested.STOPS[row.id])

    def _blame_screen(self, error):
        """没能回到大世界：缘故可能是画面不对。说清楚了别的事的（要登录、要他自己点进去、要更新、号被退出来、游戏没开）不改口：那时候也改不了分辨率。"""
        from ok import og
        with suppress(LaunchPaused):
            _check_route_active(self)
            window = getattr(getattr(og, "device_manager", None), "hwnd_window", None)
            if (not any(word in str(error) for word in ("登录", "开始旅程", "启动")) and plain_words.classify(str(error)) in ("manual", "popup", "covered", "lost", "other")
                    and getattr(window, "exists", False) is True):               # 游戏不在了的，手上那张是启动器
                KiboRouteTask._tested_screen(self, KiboRouteTask._fresh_look(self))

    def _soft_stop(self, doing):
        """开游戏之前先看软件自己的设置：一跑就报错的每次都拦；有人跑坏过、又是他自己选的，没问过的停一次，再点开始就照跑。
        首页点开始时已经问过，旧界面的任务页不经过那里，靠这里兜底。返回停下来的话，没有是空的。"""
        if any(self.config.get(key) for key in MEASURE_ONLY):
            return ""
        notes, lent = tested.notes(), self.config.get("路线来源") in (*tested.LENT, CHESTS)       # 这几样的路线是软件自己借好的，没什么可问
        for row in tested.compare(KiboRouteTask._soft_seen(self), doing):
            if row.act == tested.STOP:
                return tested.STOPS[row.id]
            if row.act == tested.ASK and not lent and not notes.has("asked", row):
                notes.add("asked", [row])
                return tested.STOPS[row.id]
        return ""

    def _soft_seen(self):
        return tested.soft(self.config.get, (vars(self).get("default_config") or {}).get, tested.notes().kind(account.at().tag))

    def _sheet_stop(self, look=False):
        """外服：软件看不到游戏里的设置，请他自己对过三样再跑。没对过的停一次，记下，再点开始就照跑。跑完过一整张图的不问，他那边已经证明是对的。
        只量不跑的也不问。look：还没认出是哪个服的多看几眼，自己的桌面用（后台走到这里早就看过很多眼）。返回停下来的话，没有是空的。"""
        notes, who = tested.notes(), account.at().tag
        if any(self.config.get(key) for key in MEASURE_ONLY) or notes.checked(who):
            return ""
        if look:
            KiboRouteTask._which_server(self)
        lang = server_trial.real(self)
        if lang not in game_locale.SERVERS:
            return ""
        from src.kibo import run_index
        notes.check(who)
        return "" if any(run.whole and run.minutes for run in run_index.RunIndex().recent(200)) else tested.stop_sheet(lang, game_locale.written(self))

    def _note_conditions(self, doing):
        """这一趟是什么样的，写在记录开头：玩家发来的包，看得出哪里和测过的不一样。不带路径、令牌、号码。写不成也照跑。"""
        from ok import og
        from src.kibo.map_service import newest
        try:
            read = vars(self).get("_settings_now") or {}         # 这一趟没核对的是空的：手上那份是以前的，不能当成这一趟的
            look = pc_look.look(getattr(og, "device_manager", None), newest(getattr(self, "executor", None)))
            old = vars(self).get("_settings_old") or ()                 # 这次开的游戏里早些时候看到的，也不能当成这一趟的
            now = {name: value for name, value in read.items() if name not in old}
            swapped = {"g.keys": f"照着按：{keys}"} if game_settings.HUNT in doing and (keys := game_settings.followed(read)) else {}     # 没实机打过，要看得出来
            tidy = game_settings.as_tested(now, doing, self.config)
            if tidy.get("g.keys") == tested.NO_KEY_CHANGED and any(
                    now.get(name) is None for name in (*game_settings.SWAPS, *(name for name, (_key, jobs) in game_settings.KEYS.items() if set(doing) & set(jobs)))):
                del tidy["g.keys"]                                      # 要用的键有没看清的，不能说都是默认的
            self._recorder.flight(conditions=KiboRouteTask._soft_seen(self) | tidy | swapped
                                  | tested.pc(look, server_trial.real(self) or ""))
        except Exception as error:
            self.log_info(f"这一趟是什么样的没记下来：{type(error).__name__}")

    def _start_child(self):
        from src.kibo.camera_agent import ChildInputClient
        self.log_info("子会话模式：启动子会话输入助手（管理员）")
        client = ChildInputClient()
        try:
            info = client.ensure()
            _check_route_active(self)
        except Exception:
            client.close()
            raise
        client.on_call = lambda cmd, kwargs: KiboRouteTask._child_called(self, cmd, kwargs)
        client.on_fail = lambda cmd, kwargs, error: KiboRouteTask._child_said(self, cmd, kwargs, f"没做成：{str(error)[:60]}")
        client.auto_run = str(self.config.get("前进键", "w")), AUTO_RUN_S
        self._breaks_seen = helpers_alive.KEEPER.breaks
        self._child = client
        self._child_readonly = True  # 跑图里的 AI 通道在子会话模式下只读（截图/OCR/定位），键鼠只走助手
        self.log_info(f"子会话输入助手已就绪（会话 {info.get('session')}），跑图不占用你的鼠标键盘")

    def _settings_fit(self, doing):
        """开跑之前核对游戏里的设置，返回能不能跑。不改就跑不成的，说清楚在哪改，不开跑；建议改的说一声，照跑；没看成也照跑。
        同一次开游戏、同一个号只看一回。约定见 docs/spec/game-settings.md。"""
        from ok import og
        from ok.task.exceptions import CaptureBusyException, CaptureException, WaitFailedException
        from src.kibo.channel import work
        from src.tasks.AIControlTask import Errand, _Hands
        if self.config.get(game_settings.SWITCH) is not True or KiboRouteTask._abroad(self):
            return True
        window = og.device_manager.hwnd_window
        window = window.info(refresh=True) if hasattr(window, "info") else {"session": None, "hwnd": getattr(window, "hwnd", 0)}          # 自己桌面上的窗口没有这一问，照窗口号认是不是同一次开的游戏

        def game():
            return window.get("hwnd") and (window.get("session"), window["hwnd"], account.at().tag)
        before, seen = vars(self).get("_settings_seen") or (None, {})
        notes = tested.notes()                  # again：他点开看过首页那张清单，多半去改了
        fresh = (notes.again or not game() or game() != before
                 or any(one.stop for one in game_settings.problems(seen, doing, self.config))       # 上回拦下的，多半已经改好了
                 or bool({game_settings.HUNT, game_settings.CATCH} & set(doing)) and not (
                     game_settings.fight_plain(seen) and vars(self).get("_fight_keys_read")))       # 换过的可能又改回去了；上回没看清、是补上的，再看一回
        missed = ""
        if fresh:
            self.log_info("开跑之前先核对游戏里的设置，不到一分钟")

            def do(name):
                try:
                    return work.begin(name, hands, {})
                except (CaptureException, CaptureBusyException, WaitFailedException) as error:
                    return work.Report(False, f"截不到游戏画面：{error}")
                finally:
                    hands.shots.add(hands.errand.said, hands.frame)
                    _check_route_active(self)           # 用户点了停止的，后面一下都不许再按
            try:
                with self._lent_hands():
                    hands = _Hands(self, Errand("settings", work.KINDS["settings"].title))
                    report = do("settings")
                    back = report if report.ok else do("world")
            except LaunchPaused:
                return False
            finally:
                self.info_set("正在做", "")
            if not back.ok:                             # 停在设置页、主菜单上，接着跑只会一直认不出位置
                self.log_info(f"还没开跑。{back.text}", notify=True)
                return False
            if report.ok:
                notes.look_again(False)
            missed, read = "" if report.ok else report.text, report.value if report.ok else {}
            seen = game_settings.carried(seen, read, report.ok) if game() and game() == before else read
            old = seen.keys() - read.keys()              # 这回没看清、说的是上次看到的
            if old & set(game_settings.SWAPS):
                old.add("切换角色")                       # 说的时候三个键算一样
            self._settings_old = frozenset(old)
            self._fight_keys_read = not old & game_settings.FIGHT.keys() and game_settings.fight_plain(seen)
            self._settings_seen = game(), seen           # 作业开头会认一遍是哪个号，认出来的可能和刚才不一样
            if (watch := vars(self).get("_stall")) is not None:
                watch.beat()
        self._settings_now = seen
        old = vars(self).get("_settings_old") or frozenset()
        # 建议改的，这回没看清就不说：他可能改过了。打架的键照说，不然打不着也不知道为什么
        found = [one if one.stop or one.name not in old else one._replace(say=f"（这回没看清，说的是上次看到的）{one.say}")
                 for one in game_settings.problems(seen, doing, self.config) if one.stop or one.name not in old or one.name in game_settings.FIGHT]
        stop = any(one.stop for one in found)
        if stop:
            stale = "这回没看清，说的是上次看到的；已经改好了还这样说，请关掉游戏重新开。" if any(one.stop and one.name in old for one in found) else ""
            self.log_info(f"还没开跑。{stale}{game_settings.tell(found)}" + ("\n游戏开在「后台桌面」那一页里。" if self._child is not None else ""), notify=True)
            return False
        if missed:
            self.log_info(f"没核对成游戏里的设置，照常开跑：{missed}")
        if game_settings.HUNT in doing and (keys := game_settings.followed(seen)):
            unsure = bool(old & game_settings.FIGHT.keys())
            self.log_info(f"这回没看清打架用的键，照上次看到的按：{keys}。要是已经改回去了，请停下来再点一次开始" if unsure else
                          f"你在游戏里换过打架的键：{keys}。软件照着按，不用改回来", notify=unsure)
        new = [one for one in found if not notes.has("told", one)]             # 只是提醒的，同一个值只弹一次
        for some, loud in ((new, True), ([one for one in found if one not in new], False)):
            if some:
                self.log_info(game_settings.tell(some), notify=loud)
        if new:
            notes.add("told", new)
        return True

    def _own_settings(self, doing):
        """自己的桌面上核对游戏里的设置，返回能不能跑。这一样实机没过以前关着（tested.DESK）：不翻设置页，打架照平常的键按，说一声。"""
        if tested.DESK:
            return KiboRouteTask._settings_fit(self, doing)
        if {game_settings.HUNT, game_settings.CHEST, game_settings.EGGS, game_settings.CATCH} & set(doing):
            self.log_info("用你自己的桌面跑，软件还不会去看你在游戏里换过哪些键，要打架的时候照游戏默认的键按。换过普攻、反制、闪避的，请先换回来")
        return True

    def _guard_foreign_map_input(self):
        """点地图、拖地图以前：外服的、文件说是外服的，整屏先看一眼，一个字都没有、有要花钱的字就停。"""
        if KiboRouteTask._foreign(self):
            if warning := self._route_screen_warning(self.next_frame(), strict=True):
                raise LaunchPaused(warning)

    def _screen_before_click(self):
        """补漏的时候，点以前整屏再看一遍。按着 Alt 的只看时间到没到：按下去以前刚认过整屏的字（_execute），再认一遍 Alt 要多按一两秒。"""
        if (summary := vars(self).get("_run_summary")) and summary.deadline is not None:
            if vars(self).get("_alt_held"):
                summary.check()
            else:
                self._verify_backfill_screen(summary)

    def swipe_relative(self, from_x, from_y, to_x, to_y, duration=0.5, settle_time=0):
        if self._refresh_guard():
            return
        if (summary := vars(self).get("_run_summary")) and summary.deadline is not None:
            self._verify_backfill_screen(summary)
        self._guard_foreign_map_input()
        _check_route_active(self)
        if self._child is None:
            KiboRouteTask._uncovered(self, round(self.width * from_x), round(self.height * from_y))
            return super().swipe_relative(from_x, from_y, to_x, to_y, duration=duration, settle_time=settle_time)
        self._child.call("drag", x1=from_x, y1=from_y, x2=to_x, y2=to_y, seconds=duration)
        if settle_time:
            self.sleep(settle_time)

    def _stop_child(self):
        if self._child is not None:
            client = self._child
            try:
                client.call("release_all")
            except Exception as error:
                self.log_info(f"子会话松键失败：{error}")
            else:
                self._pressed.clear()
            finally:
                self._child = None
                self._child_readonly = self._holding = False
                client.close()

    # ---- 按键记录：真实地形飞行照着它推算高度（flight_motion.FlightKeys） ----

    def _flight_role(self, key):
        return {"space": "up", "ctrl": "down", str(self.config.get("前进键", "w")): "forward"}.get(str(key))

    def _sent(self, what, always=False):
        """自己的桌面上最后一次按键，停下来的时候写进日志。只知道按了、那时谁在最前面，游戏收没收到问不出来，不能写成「发出去了」。
        always：松键不管前台是谁都发得出去。问不出来也不能耽误按键。"""
        with suppress(Exception):
            front = KiboRouteTask._game_front(self)
            self._last_sent = what, time.monotonic(), "按了，游戏在最前面" if front else "按了，游戏不在最前面" if always else "游戏不在最前面，没有按"

    def _note_key(self, key, on):
        KiboRouteTask._sent(self, f"{'按下' if on else '松开'} {key}", not on)
        keys, role = vars(self).get("_flight_keys"), KiboRouteTask._flight_role(self, key)
        if keys is not None and role:
            keys.key(role, on)

    def _child_said(self, cmd, kwargs, answer):
        self._last_sent = " ".join((cmd, str(kwargs.get("key") or ""))).strip(), time.monotonic(), answer

    def _child_called(self, cmd, kwargs):
        """子会话输入助手每执行一条命令都会到这里，不管是哪段代码发的。"""
        if cmd != "ping":
            KiboRouteTask._child_said(self, cmd, kwargs, "助手说做了")
        keys = vars(self).get("_flight_keys")
        if keys is None:
            return
        role = KiboRouteTask._flight_role(self, kwargs.get("key"))
        if cmd == "release_all":
            keys.clear()
        elif role and cmd in ("key_down", "key_up"):
            keys.key(role, cmd == "key_down")
        elif role and cmd == "tap":
            now = keys.clock()
            keys.key(role, True, now - float(kwargs.get("seconds", .08)))
            keys.key(role, False, now)
        else:
            keys.alive()

    def _open_flight_keys(self):
        """开始记按键；这会儿已经按着的也算上。后台桌面和前台窗口松键的规矩不同，换了就重新记。"""
        from src.kibo.camera_agent import HOLD_TIMEOUT
        from src.kibo.flight_motion import FlightKeys
        keys, drop_s = vars(self).get("_flight_keys"), HOLD_TIMEOUT if vars(self).get("_child") is not None else None
        if keys is None or keys.drop_s != drop_s:
            keys = FlightKeys(clock=lambda: time.monotonic(), drop_s=drop_s)
            for key in vars(self).get("_pressed") or ():
                if role := KiboRouteTask._flight_role(self, key):
                    keys.key(role, True)
            self._flight_keys = keys
        return keys

    def _release_forward_blind(self):
        """看不见的时候替主线程松开前进（在别的线程里叫）。看得见以后 _hold_forward 会重新按下。"""
        if vars(self).get("_lifted"):
            return
        key = str(self.config.get("前进键"))
        running = time.monotonic() - vars(self).get("_forward_since", 0.) >= AUTO_RUN_S
        KiboRouteTask._force_release(self, key)
        self._lifted = True
        if running and self._child is not None:
            self._child.call("tap", key=key, seconds=.05)    # 游戏的自动前进要再点一下才停

    def _let_go_blind(self, key, forward):
        """隔了 STALL_S 没有新画面：把升降键松开，往前飞着的连前进一起松。"""
        KiboRouteTask._force_release(self, key)
        self._blind_t = time.monotonic()
        if forward:
            KiboRouteTask._release_forward_blind(self)

    def _was_blind(self):
        """刚才有好几秒拿不到画面。这时丢了定位，是没有画面可认，人停在原地，不用先升高再闭着眼往前滑。"""
        return time.monotonic() - vars(self).get("_blind_t", -math.inf) <= BLIND_LATELY_S

    def next_frame(self):
        """自己的桌面上一眼一眼地要，中间自己等：框架等下一张的时候见游戏不在最前面、软件被停下，说好的几秒不算数，一直睡到他回来，
        不松键、不出声。所以只让它看一眼就回来，不给它睡的机会。"""
        begun = time.monotonic()
        if KiboRouteTask._own_desk(self):
            frame = KiboRouteTask._glance(self, FRAME_S)
        else:
            self._shooting = begun
            try:
                frame = super().next_frame()
            finally:
                self._shooting = None
        if frame is None or time.monotonic() - begun >= LATE_FRAME_S:
            self._late_at = time.monotonic()
        return frame

    def _glance(self, seconds):
        begun = time.monotonic()
        try:
            while True:
                if KiboRouteTask._see_front(self):
                    begun = time.monotonic()
                self._shooting = begun               # 从头一眼算起，两眼中间也算：取了一秒还没有，就该松开前进了
                frame = self.executor.next_frame(time_out=FRAME_LOOK_S)
                if frame is not None or time.monotonic() - begun >= seconds:
                    return frame
                time.sleep(FRAME_GAP_S)
        finally:
            self._shooting = None

    @property
    def frame(self):
        """手上这一张；没有就要一张。自己的桌面上不走框架的：软件被它停下、游戏不在最前面，它就一直睡，不松键、不出声。"""
        if not KiboRouteTask._own_desk(self):
            return super().frame
        came = KiboRouteTask._see_front(self)
        kept = None if came else getattr(self.executor, "_frame", None)          # 等过他回来的，手上那张是走开以前的
        return self.next_frame() if kept is None else kept

    def ocr(self, *args, frame=None, **kwargs):
        """不给画面的，框架自己去要，也会一直睡在里面。见 frame。"""
        if KiboRouteTask._own_desk(self):
            if frame is None:
                if (frame := self.frame) is None:
                    return []
            elif getattr(getattr(self, "executor", None), "paused", False) is True:                # 给了画面的，软件被停下时它照样睡
                KiboRouteTask._see_front(self)
        return super().ocr(*args, frame=frame, **kwargs)

    def _own_desk(self):
        return vars(self).get("_child") is None and vars(self).get("_took_over") is True          # 开跑接管以前是假：那时候还许把窗口切到前面来一次

    def _hands_off(self) -> bool:
        """打群落的停下来问他、等他：这时候不等游戏回到前面，也不按任何键，多久都行。他多半正点着我们的窗口。"""
        hunt = getattr(self, "hunt", None)
        return hunt is not None and getattr(hunt, "phase", "") in ("ask", "paused")

    def _front(self):
        """自己的桌面上接管过以后，绝不把游戏拽到他正用着的窗口上面：抛出去，由外面等他自己切回来。"""
        if not KiboRouteTask._own_desk(self):
            return super()._front()
        if not self._game_front():
            raise ValueError("游戏未在前台")

    def _new_frame(self, seconds):
        """自己的桌面上不直接叫框架：游戏不在前面时它一直睡，不松键。规矩和原来一样，没有新的就是 None。"""
        if not KiboRouteTask._own_desk(self):
            return super()._new_frame(seconds)
        frame = KiboRouteTask._glance(self, seconds)
        return frame if frame is not None and frame.size else None

    def _see_front(self):
        """自己的桌面上，要画面以前先看游戏在不在最前面。不在就松开键等他回来，等过返回真。开着大地图的抛 SwitchedAway，和 _require_front 一样。
        只有主线程才等：认付费的字、看门狗这些旁线进来，会和主线程一起等，等完还会按键。"""
        if (not KiboRouteTask._own_desk(self) or vars(self).get("_fronting") or vars(self).get("_main_thread") not in (None, threading.get_ident())
                or self._game_front() and not KiboRouteTask._window_out(self)):
            return False
        self._wait_front()
        return True

    def _window_out(self):
        """框架见游戏最小化、有一截出了屏幕，就把整个软件暂停，窗口回来了也不会自己继续。是它停的，窗口回来就替它接着跑；
        他自己按的暂停不动。是谁停的只认 _mind_pause 记的那一笔，不看窗口猜。主线程和看门狗那条线都会来看。"""
        executor, window, at = getattr(self, "executor", None), getattr(self, "hwnd", None), vars(self).get("_frame_paused")
        if vars(self).get("_child") is not None or getattr(executor, "paused", False) is not True or at is None:
            return False
        if (getattr(window, "pos_valid", True) is False or getattr(window, "exists", True) is False
                or time.monotonic() - at < WINDOW_S):
            return True
        self.log_info("游戏窗口回来了，接着跑")
        KiboRouteTask._out_over(self)
        executor.start()
        return False

    def _mind_pause(self):
        """整个软件的暂停只有一个开关，停下以后看不出是谁按的。跑的时候在它外面记一笔：看窗口的那条线叫的，是框架停的；别处叫的，是他按的。
        返回收回去的办法。"""
        executor = getattr(self, "executor", None)
        if not callable(plain := getattr(executor, "pause", None)):
            return lambda: None

        def pause(task=None):
            if task is None and getattr(executor, "paused", False) is not True:          # 先记再停：停下的那一刻别的线程就会来问
                here = threading.current_thread()
                framework = here is getattr(getattr(self, "hwnd", None), "thread", None) or here.ident == vars(self).get("_main_thread")
                self._frame_paused = time.monotonic() if framework else None
            return plain(task)
        executor.pause = pause

        def give_back():
            executor.pause = plain
        return give_back

    def _keep_forward(self):
        """按着前进时替主线程和助手打招呼：认字、重算路线要好几秒，助手会以为软件没了而松键，看起来像撞了墙。
        反过来，一次取画面久久不回来，是真的看不见了：松开前进。"""
        child = self._child
        token = self._forward_token = object()

        def run():
            while self._holding and vars(self).get("_forward_token") is token:
                time.sleep(FORWARD_PING_S)
                asked = vars(self).get("_shooting")
                try:
                    if asked is not None and time.monotonic() - asked > BLIND_FORWARD_S and self._holding:
                        self._blind_t = time.monotonic()
                        KiboRouteTask._release_forward_blind(self)
                        self.log_info("拿不到游戏画面，先松开前进等一等")
                        return
                    if time.monotonic() - vars(self).get("_main_beat", 0.) > FORWARD_KEEP_S:
                        return
                    if child is not None:
                        child.call("ping")
                except Exception:
                    return
        self._main_beat = time.monotonic()
        Thread(target=run, daemon=True).start()
        if child is None:
            Thread(target=lambda: KiboRouteTask._blip_forward(self, token), daemon=True).start()

    def _forward_lock(self):
        return vars(self).setdefault("_forward_guard", RLock())

    def _blip_forward(self, token):
        """自己的桌面上才用。前进按满三秒，游戏就自己接着往前飞，松开也不停，要再点一下；可是切出去、点停止的时候游戏多半已经不在前面，
        那一下点不进去，人就一直往前飞到撞上东西（2026-12-24 实机）。所以不让它满三秒：两秒松一下再按，松的那一下飞着看不出来。
        后台桌面有助手，随时点得进去，不用这样。松和按要在一把锁里：主线程这时松手，得排在这一按的后面，不然键就一直按着了。"""
        def flying():
            return (self._holding and vars(self).get("_forward_token") is token and not self.paused
                    and getattr(getattr(self, "executor", None), "paused", False) is not True and not vars(self).get("_lifted") and self._game_front())
        while True:
            time.sleep(.1)
            with KiboRouteTask._forward_lock(self):
                if not self._holding or vars(self).get("_forward_token") is not token:
                    return
                if getattr(getattr(self, "executor", None), "paused", False) is True:          # 整个软件停着，没人管往哪飞：窗口有一截出去的，游戏还在最前面，不松就一直往前
                    if not vars(self).get("_lifted"):
                        KiboRouteTask._lift_stopped(self, self.config.get("前进键"))
                    continue
                if time.monotonic() - vars(self).get("_main_beat", math.inf) > FORWARD_KEEP_S:       # 主线程卡在一步里，没人看路：和后台桌面一样，先松开
                    if not vars(self).get("_lifted"):
                        KiboRouteTask._lift_stopped(self, self.config.get("前进键"))
                    continue
                if KiboRouteTask._down_for(self) < BLIP_S or not flying():
                    continue
                try:
                    controller, key = self.executor.interaction._key_controller(self.config.get("前进键"))
                    controller.release(key)
                    time.sleep(BLIP_UP_S)
                    if not flying():                     # 就在这一下里他切走了：按下去是按进他正用的程序。人回来了，下一圈再补上
                        continue
                    controller.press(key)
                except Exception as error:
                    self._lifted = True                  # 说不准还按没按着：主线程下一拍重新按下
                    self.log_info(f"前进键没能松一下再按：{error}")
                    return
                self._blipped = time.monotonic()         # _forward_since 不动：人一直在往前飞，直飞满两秒才量速度、认方向的那几处照它算

    def _down_for(self):
        """前进键这一下按了多久。自己的桌面上隔两秒就松一下，比往前飞了多久短。"""
        return time.monotonic() - max(self._forward_since, vars(self).get("_blipped", -math.inf))

    KEYS_UP_ON_PAUSE = True      # 首页据此告诉用户「按键都松开了」
    ENTERS_GAME = True           # 会自己进游戏：号被退出来以后，用户点了它的开始才算放行（kicked.go_on）

    def pause(self):
        """用户按了暂停：先让任务停住，再把按着的键松开。继续以后 _hold_forward 会重新按下前进。"""
        self._pauses = vars(self).get("_pauses", 0) + 1         # 停过又继续了的，chest_hands 靠它认得出
        held = getattr(self, "_holding", False) and time.monotonic() - vars(self).get("_forward_since", 0.) >= AUTO_RUN_S       # 停住以后主线程自己也会松，那时就问不出来了
        self._paused_at = time.monotonic()
        KiboRouteTask._jot(self, "按了暂停")
        super().pause()

        def lift():
            for wait in PAUSE_LIFT_S:
                time.sleep(wait)
                if not self.paused:
                    return
                try:
                    if self._child is not None:
                        self._child.call("release_all")
                    else:
                        for key in tuple(vars(self).get("_pressed") or ()):
                            self._force_release(key)
                    self._lifted = True
                    if held and not wait and self._child is not None:
                        self._child.call("tap", key=str(self.config.get("前进键")), seconds=.05)   # 游戏的自动前进要再点一下才停
                except Exception as error:
                    self.log_info(f"暂停时松键失败：{error}")
                    return
        Thread(target=lift, daemon=True).start()

    def unpause(self):
        if (at := vars(self).pop("_paused_at", None)) is not None and self.paused:
            KiboRouteTask._jot(self, f"接着跑，暂停了 {time.monotonic() - at:.0f} 秒")
        super().unpause()

    def _on_pause(self):
        """用户按了暂停，手上的事要停在这里。框架的暂停不拦单个任务，不自己停的话，松开的前进马上又被按回去，按满三秒人就自己往前飞（2026-12-24）。
        打群落、去抓奇波的自己会停下来等，还要听别处来的「继续」「停止」，不在这里拦。"""
        return vars(self).get("_paused") is True and getattr(self, "hunt", None) is None and vars(self).get("_waits_itself") is not True

    def _hold_forward(self, on: bool):
        key = self.config.get("前进键")
        self._main_beat = time.monotonic()
        if vars(self).pop("_lifted", False):
            self._holding = False                # 暂停时松掉了：继续以后重新按下
            if not on and key in (vars(self).get("_pressed") or ()):
                self.send_key_up(key)            # 记着松过了，可后来说不定又按下过：真要松手的，再松一次
        keys = vars(self).get("_flight_keys")
        if on and self._holding and keys is not None and self._child is not None and not keys.forward_at(keys.clock()):
            self._holding = False                # 隔太久没消息，助手已经自己松了前进：重新按下
        if on != self._holding:
            self._vh_prev = self._vh_dir = None
            if direction := vars(self).get("_route_direction"):
                direction.interrupt()
        if on and not self._holding:
            self._require_front()
            if vars(self).get("_paused") is True:
                return
            self._holding = True
            self._forward_since = time.monotonic()
            self.send_key_down(key)
            KiboRouteTask._keep_forward(self)
        elif not on and self._holding:
            _rest_motion(self)
            with KiboRouteTask._forward_lock(self):
                self._holding = False
                self.send_key_up(key)
            if (summary := vars(self).get("_run_summary")) and summary.cancelled:
                return
            if KiboRouteTask._down_for(self) >= AUTO_RUN_S:
                # 游戏里长按 W 约 3 秒会进入自动前进，松开不会停：再轻点一下取消。
                time.sleep(.08)
                self.send_key_down(key)
                time.sleep(.05)
                self.send_key_up(key)
        self._holding = on

    def _take_over(self):
        """启动后等 2 秒，把游戏切到前台并点一下游戏画面接管输入。"""
        if self._child is None and vars(self).get("_let_in") is True:
            self._took_over = True                      # 等过加载、替他点过「开始旅程」的，窗口早就叫过一次：他这会儿切走了就等他，不再拽
        if self._child is not None or self._wheel_requested():
            # 轮盘可能已打开，不能用中央点击接管（那里是编辑入口）。
            self._require_front()
            if self._child is None:
                KiboRouteTask._tested_screen(self, KiboRouteTask._fresh_look(self))
            self._took_over = True
            return
        if not self.hwnd:
            raise RuntimeError("没有找到游戏窗口，请先打开游戏")
        self.log_info("2 秒后切到游戏并接管")
        self.sleep(2)
        if vars(self).get("_took_over") is not True and not self.hwnd.is_foreground():
            self.hwnd.bring_to_front()
            self.sleep(0.5)
        self._require_front()
        frame = self.next_frame()
        KiboRouteTask._tested_screen(self, frame)
        warning = self._route_screen_warning(frame)
        world = not warning and self._world_hud(frame)
        if not (warning or world or self._map_title_visible(frame)):
            world, frame = KiboRouteTask._look_again(self, frame)
            if not world:
                warning = "未确认大世界或冒险地图，暂停接管"
        if warning:
            self.log_info(warning)
            KiboRouteTask._pause_here(self, self._parked(frame))
        if world:
            kicked.entered()
            try:
                self.click(0.5, 0.5, after_sleep=0.5)
            except Covered as error:                    # 一开跑就盖着的，当场说清楚，不当成出错
                KiboRouteTask._not_ready(self, error)
                raise LaunchPaused(str(error)) from None
        self._took_over = True

    def _look_again(self, frame):
        """头一眼技能栏没认出来：再看两眼，亮的背景、特效一盖就会认漏。还认不出，照整屏认一回。返回 (是不是大世界, 最后看的那张)。
        不能只凭小地图就算：家园里也有小地图。"""
        for _ in range(2):
            self.sleep(.3)
            later = self.next_frame()
            if later is None:
                continue
            frame = later
            if self._world_hud(frame) and not self._route_screen_warning(frame):
                return True, frame
        if frame is None:
            return False, None
        from src.kibo.channel import pages, scenes
        from src.tasks.AIControlTask import look_at
        return pages.recognise(look_at(self, frame, self.ocr(frame=frame) or ())).scene in scenes.WORLD, frame

    def _title_entry(self, frame, boxes):
        """(「开始旅程」在画面的哪里（0–1）, 上面的字是不是真读到了)。不是标题页、上面弹着别的、是外服、说不准的，都是 (None, False)。
        认法和后台桌面那条路是同一份：发光的字常常读不到，那时位置是照页脚猜的。"""
        from src.kibo.game_launcher import ENTRY_WORDS, decision
        if kicked.likely(b.name for b in boxes) or KiboRouteTask._foreign(self):
            return None, False
        home = (proof := vars(self).get("_server_proof")) is not None and proof.lang == servers.CN       # 文件说是国服的，有一块字读岔了也不疑心，和 camera.enter_world 一样
        state, box = decision(boxes, False, lang=getattr(self, "_game_lang", None), size=frame.shape[:2], raw=[] if home else None)
        name = getattr(box, "name", "").strip(" ·•∙.。・-—")
        if state != "点击" or name not in ENTRY_WORDS or "重新连接" in name:         # 「重新连接」说不清是怎么退出来的，不替他点
            return None, False
        w, h = getattr(box, "base", frame.shape[1::-1])
        return ((box.x + box.width / 2) / w, (box.y + box.height / 2) / h), any(box is one for one in boxes)

    @staticmethod
    def _preparing(seen, look, numbers, going, now):
        """字多的一屏、标题页上多出几行字的，本来连着三眼就交还给他。写着的数字（numbers）还在走，就是在下载、编译，接着等。
        登录、付费、要更新、弹着框的，认出来是别的名字，不归这里。"""
        return going.busy(numbers, now) and (seen.scene == "unknown" and not look.minimap or seen.words == ("标题页",))

    def _until_title(self):
        """自己的桌面上，等到标题页。黑屏、加载只看不动，最多 LOADING_S 秒，画面上的进度还在走就接着等；中间他切走了不拽窗口，说一声，等他回来接着看。
        返回 (哪一种, 按钮在画面的哪里, 画面多大)。title：连着两眼认出「开始旅程」、位置没动、字至少真读到过一眼；world：已经在大世界；
        his：登录、更新、付费、弹窗、停在别的页面，连着三眼都是，交还给他；没等到的，直接是要告诉他的那句话。"""
        from ok.task.exceptions import CaptureException
        from src.kibo.channel import lost, pages, scenes
        from src.kibo.game_launcher import EXTRA_TITLE, PROGRESS_MOST_S, Progress, TitleWatch, progress_text
        from src.kibo.map_service import newest
        from src.tasks.AIControlTask import look_at

        def exists():
            return getattr(self.hwnd, "exists", True) is not False

        def there():
            return exists() and not KiboRouteTask._window_out(self) and self._game_front()

        def grab():
            """一眼一眼地要，每一眼以前先看他还在不在：直接叫框架，画面停着的时候他一切走，它就一直睡（见 next_frame）。走开了的是 False。"""
            until = time.monotonic() + FRAME_S
            while there():
                try:
                    frame = self.executor.next_frame(time_out=FRAME_LOOK_S)
                except CaptureException:                # 正好在换窗口
                    frame = None
                if frame is not None or time.monotonic() >= until:
                    return frame
                time.sleep(FRAME_GAP_S)
            return False
        begun, skipped, since = time.monotonic(), vars(self).get("_refresh_paused", 0.), time.time()
        spot, sure, titles, world, odd, blind, gone, told, look, first, calm = None, False, 0, False, 0, None, None, "", None, True, 0        # world：上一眼就在大世界
        going, limit = Progress(0.), LOADING_S
        extra = TitleWatch() if EXTRA_TITLE else None
        notices = 0

        def spent():
            return time.monotonic() - begun - vars(self).get("_refresh_paused", 0.) + skipped        # 他自己按了暂停的那一段不算
        while spent() < limit:
            if (watch := vars(self).get("_stall")) is not None:
                watch.beat()
            here = exists()
            gone = None if here else gone if gone is not None else time.monotonic()
            if gone is not None and time.monotonic() - gone >= LOADING_GONE_S:
                return "没有找到游戏窗口，游戏可能关掉了。请重新打开游戏，进到大世界，再点开始。", None, None
            if extra and not there():
                extra.reset()
            if not there():                             # 不在最前面时框架不给画面，一要就卡住
                spot, sure, titles, world, odd, blind, since = None, False, 0, False, 0, None, time.time()
                if here and told != "away":
                    if going.changes > 1:               # 下载到一半切走的，才开头几分钟也算：从这会儿起给满 5 分钟，不按两分钟没动静算
                        limit = max(limit, min(spent() + LOADING_S, PROGRESS_MOST_S))
                    told, self._let_in = "away", True
                    self.log_info("游戏不在前台：还在加载，软件不拽窗口，切回来就接着进游戏")          # 开头和「还在加载」首页都要认（ui_state 的 AWAY、LOADING）：那里换成「切到游戏」，满一分钟弹一次
                self.sleep(1.5)
                continue
            if told == "away":
                told = "back"
                self.log_info("切回来了，接着等游戏加载")
            frame = grab()
            if extra and (frame is False or frame is None):
                extra.reset()
            if frame is False:
                continue
            fresh = frame is not None
            if not fresh:                               # 一动不动的画面不给新的。上一回开着游戏时留下的不算
                frame = newest(self.executor, since)
            if frame is None:
                blind = time.monotonic() if blind is None else blind
                if time.monotonic() - blind >= LOADING_BLIND_S:
                    return "his", None, None
                self.sleep(1.5)
                continue
            blind = None
            hud = self._world_hud(frame)
            if hud and fresh and (first or world):
                return "world", None, None
            if not there():                             # 最小化了的，一认字就睡在框架里
                if extra:
                    extra.reset()
                continue
            boxes = () if hud else self.ocr(frame=frame) or ()
            going.see(numbers := progress_text(boxes), spent())       # 头一次进游戏要下载、编译，常常不止 5 分钟
            limit = max(limit, going.until)
            entry = KiboRouteTask._title_entry(self, frame, boxes)
            if extra:
                if entry[0] or hud or not fresh or KiboRouteTask._foreign(self):
                    extra.reset()
                elif (candidate := extra.saw(boxes, frame.shape[:2], spent())) is not None:
                    if extra.ready:
                        w, h = frame.shape[1::-1]
                        return "title", ((candidate.x + candidate.width / 2) / w, (candidate.y + candidate.height / 2) / h), (w, h)
                    spot, sure, titles, odd = None, False, 0, 0
                    self.sleep(1.5)
                    continue
            if not fresh and (hud or entry[0]):         # 还是先前那一张：是不是大世界、按钮动没动，等新的来了再说
                self.sleep(1.5)
                continue
            first = False
            before, (spot, read) = spot, entry
            sure, titles, size = spot is not None and (sure or read), titles + 1 if spot else 0, frame.shape[1::-1]
            if before and sure and max(abs(a - b) * whole for a, b, whole in zip(before, spot, size)) <= 4:
                return "title", spot, size
            if titles >= (TITLE_LOOKS if sure else UNREAD_LOOKS):
                return "his", None, None
            if hud or spot:
                world = hud
            else:
                look = look_at(self, frame, boxes)
                seen = pages.recognise(look)
                scene = seen.scene
                if scene in scenes.WORLD and world and fresh:       # 技能栏没认出来，照整屏认是大世界，也算
                    return "world", None, None
                world = scene in scenes.WORLD and (fresh or world)
                quiet = scene in ("loading", *scenes.WORLD) or scene == "unknown" and not look.minimap and lost.better("未知", look) in ("未知", lost.STORY)       # 黑屏、只有一两行字的，还在往里进；满屏是字的、有小地图的，已经在游戏里了
                quiet = quiet or KiboRouteTask._preparing(seen, look, numbers, going, spent())
                if KiboRouteTask._abroad(self) or any(game_locale.detect(b.name) in game_locale.SERVERS for b in boxes):       # 外服不替他进，用不着等
                    quiet = False
                notices = notices + 1 if scene == "notice" or seen.words == ("公告",) else 0
                odd = 0 if quiet else odd + 1
                if odd >= 3 and not 0 < notices < 3:
                    return "his", None, None
                if quiet and not told and not world:
                    told, self._let_in = "loading", True
                    self.log_info("游戏还在加载，软件等它到标题页，再替你点「开始旅程」。请让游戏留在最前面", notify=True)
                if quiet and numbers and told and going.due(spent()):
                    self.log_info(f"游戏还在加载：在准备资源，已经到 {numbers}，软件接着等")        # 「还在加载」首页要认（ui_state 的 LOADING）
                calm = calm + 1 if quiet else 0
                if calm >= 3:                           # 画面比例不对的，大世界也认不出来，看着就像一直在加载：缘故当场说，别叫他白等
                    KiboRouteTask._tested_screen(self, frame)
            self.sleep(1. if spot else 1.5)
        if told == "away":
            return "你切到别的窗口去了，等了 5 分钟没有切回来，没有开始。从任务栏切回游戏，再点开始。", None, None
        return f"等了 {round(limit / 60)} 分钟，游戏还没到标题页，没有开始。现在{lost.parked(look)}", None, None

    def _leave_title(self):
        """自己的桌面上，开跑时游戏还在加载的等到标题页，停在标题页的替他点一次「开始旅程」，等进到大世界。点完只看不动。
        返回还要不要往下跑。要他自己处理的照样往下：_take_over 会说清停在哪一页、请他做什么。跑到一半掉回标题页的不归这里（docs/spec/kicked.md）。
        只有刚点开始这一下许把游戏叫到最前面，和请他挪开盖着按钮的窗口以后；_let_in 是真的，后面都不许再叫。"""
        from src.kibo.channel import pages, scenes
        from src.kibo.game_launcher import ENTER, Progress, progress_text
        from src.tasks.AIControlTask import look_at
        self._let_in = False
        if not getattr(self, "hwnd", None) or self.config.get(ENTER, True) is not True:
            return True
        self._took_over = False
        if not self.hwnd.is_foreground():
            self.hwnd.bring_to_front()
            self.sleep(.5)
        if not self._game_front():
            return True
        blocker = []                                    # 游戏在最前面的时候，盖着按钮的头一个是谁

        def left(name):
            if self._game_front():
                blocker[:] = blocker or [name]
                return False
            return not blocker or pc_look.in_front() not in ("", *blocker)         # 他正点着那个小窗，或者刚关掉它，不算走开
        while True:
            try:
                came, spot, size = KiboRouteTask._until_title(self)
            except LaunchPaused:                        # 话已经说过了（_pause_here）
                _check_route_active(self)
                return False
            if came == "world" and self._let_in:
                KiboRouteTask._came_in(self)
            if came in ("world", "his"):
                return True
            if spot is None:
                if KiboRouteTask._window_out(self):     # 最小化着的，框架的暂停没人解：不解开，下一趟就睡在里面
                    self.executor.start()
                KiboRouteTask._not_ready(self, came)
                return False
            if (seen := kicked.sight) is not None and seen.lost:
                from src.ui.texts import t
                seen.waiting = True
                KiboRouteTask._not_ready(self, t("steady.title_wait"))
                return False
            blocker.clear()
            try:
                waited = self._game_front() and KiboRouteTask._uncovered(self, *(round(at * whole) for at, whole in zip(spot, size)), left)
            except Covered as error:
                KiboRouteTask._not_ready(self, error)
                return False
            if not waited and self._game_front():
                break
            if blocker and not self._game_front() and not left(""):        # 照我们说的把小窗挪开了，前台成了那个小窗：叫回来，重新认。别的都是他切走了，接着等他
                self.hwnd.bring_to_front()
                self.sleep(.5)
        self._let_in = True
        self.log_info("游戏停在标题页，替你点一下「开始旅程」，等它进到大世界")
        try:
            self.click(*spot)
        except Covered as error:
            KiboRouteTask._not_ready(self, error)
            return False
        self._took_over = True                          # 从这里起他切出去了，就等他回来
        world = odd = still = looks = notices = 0
        going = Progress(KiboRouteTask._nav_clock(self))
        while looks < ENTER_LOOKS:
            self.sleep(1.5)
            if (watch := vars(self).get("_stall")) is not None:
                watch.beat()
            looks += not going.moving(KiboRouteTask._nav_clock(self))         # 点进去才开始下载、编译的：数字还在走，这一眼不算在里面，一共不超过 PROGRESS_MOST_S
            if (frame := self.next_frame()) is None:
                continue
            world = world + 1 if self._world_hud(frame) else 0
            if world >= 2:
                KiboRouteTask._came_in(self)
                break
            boxes = () if world else self.ocr(frame=frame) or ()
            look = None if world else look_at(self, frame, boxes)
            seen = None if world else pages.recognise(look)
            scene, now = None if world else seen.scene, KiboRouteTask._nav_clock(self)
            going.see(numbers := progress_text(boxes), now)
            if numbers and going.due(now):
                self.log_info(f"游戏还在加载：在准备资源，已经到 {numbers}，软件接着等")
            still = still + 1 if not world and KiboRouteTask._title_entry(self, frame, boxes)[0] else 0
            if still >= TITLE_STUCK:
                self.log_info("点了「开始旅程」，二十来秒了还停在标题页")
                break
            odd = 0 if scene in (None, "title", "loading", "unknown", *scenes.WORLD) or KiboRouteTask._preparing(seen, look, numbers, going, now) else odd + 1
            notices = notices + 1 if scene == "notice" or seen and seen.words == ("公告",) else 0
            if odd >= 3 and not 0 < notices < 3:         # 登录、月卡、公告这些，要他自己弄
                break
        return True

    def _came_in(self):
        if (seen := kicked.sight) is not None:
            seen.world, seen.lost = True, False
        kicked.entered()
        with suppress(account.Stuck):                   # 可能是用另一个号登进去的。认不准的，马上还会再认一次，由那里说
            account.entered(self.sleep)

    def _not_ready(self, why):
        """还没起飞就停的没有总结，不在这里说出来，用户就不知道为什么停。"""
        self.info_set("游戏准备", str(why))
        self.log_info(f"游戏准备暂停：{why}")

    def _parked(self, frame):
        """停在哪一页、请他做什么。游戏开在他自己的桌面上，软件不替他走回大世界（docs/spec/start.md）。"""
        from src.kibo.channel import lost, pages
        from src.tasks.AIControlTask import look_at
        look = None if frame is None else look_at(self, frame, self.ocr(frame=frame) or ())
        out = look and pages.signed_out(look)
        return kicked.stop(out, back=False) if out else lost.parked(look)

    def _require_front(self):
        """每次要按键以前都先问。还没接管的，游戏不在前面就抛错；接管过的等人回来再做，不算失败。
        等过的返回 True：照先前那一眼定好要点哪里、要不要按 Esc 的，得重新看过。开着大地图的抛 SwitchedAway。"""
        _check_route_active(self)
        if summary := vars(self).get("_run_summary"):
            summary.check()
        waited = False
        while (paused := KiboRouteTask._on_pause(self)) or not self._game_front() or KiboRouteTask._own_desk(self) and KiboRouteTask._window_out(self):          # 有一截出了屏幕的，游戏还在最前面，软件却停着
            if not paused and vars(self).get("_took_over") is not True:
                raise RuntimeError("请将游戏切到前台后重试")
            self._wait_front()
            waited = True
        KiboRouteTask._same_map(self)
        return KiboRouteTask._helpers_back(self) or waited

    def _same_map(self):
        leaves = vars(self).get("_leaves")
        if leaves is not None and leaves.map not in (None, leaves.count):
            raise SwitchedAway("开着大地图的时候切出去过")

    def _pixels(self, pixels, *, navigation=False):
        # 仅小幅巡航修正保留视觉基线。俯仰看门狗仍记录每次实际转动。
        rate = KiboRouteTask._view(self).yaw
        major = not navigation or abs(round(pixels)) > 8 * rate

        def done(dx, _):
            self._last_route_turn = time.monotonic()
            if major:
                self._vh_turn = self._last_route_turn
                self._vh_prev = self._vh_dir = None
            if (watch := vars(self).get("_turn_watch")) is not None:
                watch.sent(dx / rate)
            if not navigation and (direction := vars(self).get("_route_direction")):
                direction.turn(dx / rate, KiboRouteTask._nav_clock(self))
        push_view(self._child, pixels, sleep=self.sleep, ready=self._require_front, done=done)

    def _note_turn(self, nav, degrees, index):
        """转了多少、朝第几个点（和录像里的 target 一样从 0 数）、是不是正照低处绕着走。只写进跑图记录，好查镜头为什么老转。"""
        if self._recorder and abs(degrees) >= TURN_NOTE_DEG:
            self._recorder.flight(turn=round(float(degrees), 1), turn_to=index, turn_way=bool(vars(nav).get("_exact_way")))

    def _whole_map_now(self):
        """正在飞整张图，漏的也还没补完。飞完接着捡宝箱、捡蛋的，路线来源还写着整图，不算。"""
        return self.config.get("路线来源") == FULL_MAP and getattr(vars(self).get("_run_summary"), "flown", False) is not True

    def _note_sights(self, sample, marks):
        """每秒最多一次，只写进跑图记录：这只坐骑是哪一类；哪个特殊奇波头一回像真的，那时离人多远（好算路上顺便去看来不来得及）。"""
        now = time.monotonic()
        if not self._recorder or now < self._sight_next:
            return
        self._sight_next = now + 1.
        rates = vars(self).get("_flight_rates")
        if rates is not None and rates.sure and not self._mount_told:
            self._mount_told = True
            self._recorder.flight(mount_kind=rates.model)
            tested.notes().rode(account.at().tag, rates.model)          # 下次开跑前就知道他骑的是哪一类
        # 只在跑整张图时记：捡蛋、打奇波飞得短，常常没到头就落地了
        if (rates is not None and rates.sure and (pace := vars(self).get("_pace")) is not None and KiboRouteTask._whole_map_now(self)
                and (speed := pace.feed(rates.level, rates.seen, rates.starts))):
            tested.notes().rode(account.at().tag, rates.model, speed)   # 也知道它飞多快，见 _say_mount
        if not sample.located or not sample.m_per_px:
            return
        from src.kibo.snap import where
        for mark in marks.likely(sample.region):
            if mark["id"] in self._likely_told or marks.clock() - mark["last"] > 5:         # 早先几趟留下的，这会儿又看到了才算
                continue
            self._likely_told.add(mark["id"])
            spot = where(mark["x"], mark["y"], mark.get("snap"))
            self._recorder.flight(kibo_likely=mark["id"], away_m=round(dist((sample.x, sample.y), spot) * sample.m_per_px))

    def _view(self):
        """推几像素镜头转一度：唯一的取数处。量过用量到的，没量过用设置里的。见 docs/spec/calibrate.md。"""
        return view_of(vars(self).get("_camera_rates"), (vars(self).get("config") or {}).get(SENSITIVITY))

    def _visual_height_tick(self, sample):
        """视觉测高（记录并否决明显偏低的覆盖高度）：全分辨率画面下方左右条带的地面光流 + 小地图位移 → 离地米数。
        录像 160×90 太糊读不出（GPT 37 评估），所以在跑图时用实时全分辨率帧测，写进飞行日志与 ok 日志供标定。"""
        import cv2, math
        from src.kibo.visual_height import estimate
        import json
        frame = self.frame
        now = time.monotonic()
        if frame is None or not frame.size or not sample.located or not sample.m_per_px or sample.mounted is False:
            self._vh_prev = self._vh_dir = None
            _height_diagnostic(self, now, wait=(
                "缺画面" if frame is None or not frame.size else "无定位" if not sample.located
                else "无比例尺" if not sample.m_per_px else "未骑乘"))
            return
        prev = getattr(self, "_vh_prev", None)
        # 机体箭头在悬停转镜时不变。即使节流也不能跨大转镜或停走取基线。
        turn = vars(self).get("_vh_turn", -math.inf)
        start = max(turn, vars(self).get("_forward_since", -math.inf))
        if prev is not None and prev[3] < start:
            self._vh_prev = self._vh_dir = prev = None
        leveled = bool(getattr(self, "_camera_leveled", False))
        qualified = (leveled and sample.mounted is True
                     and not ({"space","ctrl"} & self._pressed))
        if prev is not None and 0 <= now - prev[3] < .4:
            # 节流只跳过估算，不能漏掉两帧之间的升降、换区或转镜。
            if (not qualified or sample.region != prev[5]
                    or (prev[4] is not None and sample.heading is not None
                        and abs(angle_diff(sample.heading, prev[4])) > 8)):
                self._vh_prev = self._vh_dir = None
            return
        h, w = frame.shape[:2]
        gray = cv2.cvtColor(cv2.resize(frame, (640, round(640*h/w)), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        current = (gray, sample.x, sample.y, now, sample.heading, sample.region, qualified)
        if prev is None or not 0 <= now-prev[3] <= 4 or sample.region != prev[5] or gray.shape != prev[0].shape:
            self._vh_prev = current
            self._vh_dir = None
            _height_diagnostic(self, now, wait=(
                "首帧" if prev is None else "时间倒退" if now < prev[3] else "间隔过长" if now-prev[3] > 4
                else "区域变化" if sample.region != prev[5] else "画面尺寸变化"))
            return
        self._vh_wait = (None, now)
        distance = math.dist((prev[1], prev[2]), (sample.x, sample.y)) * sample.m_per_px
        baseline_ok = prev[6] and qualified and 1 <= distance <= 35*(now-prev[3])
        # 自动前进松键后仍可移动。仅大转镜未稳定时要求连续按住前进。
        pending = turn > vars(self).get("_vh_confirmed_turn", -math.inf)
        moving = not pending or vars(self).get("_holding", True)
        d = bearing(prev[1], prev[2], sample.x, sample.y) if baseline_ok and moving else None
        last = getattr(self, "_vh_dir", None)
        arrows = all(v is not None and math.isfinite(v) for v in (prev[4], sample.heading))
        rotating = arrows and abs(angle_diff(sample.heading, prev[4])) > 8
        # 转身弧线的单段弦也可能对准镜头。只有双箭头可验时才缩短稳定期。
        yaw = getattr(vars(self).get("_route_direction"), "yaw", None)
        known = pending and yaw is not None and math.isfinite(yaw)
        need_track = not arrows or (pending and not known)
        missing_direction = need_track and (last is None or d is None)
        consistent = d is not None and last is not None and abs(angle_diff(d, last)) <= 15
        if not consistent:
            self._vh_since = prev[3]
        settled = now - max(start, getattr(self, "_vh_since", prev[3])) >= DIRECTION_SETTLE_S
        if known and arrows:
            settled = now >= start + min(DIRECTION_SETTLE_S, .8)
        straight = not rotating and (not need_track or consistent)
        if pending:
            straight = straight and settled and d is not None and (not known or abs(angle_diff(d, yaw)) <= 15)
        if pending and straight:
            self._vh_confirmed_turn = turn
        self._vh_dir = None if rotating else d
        usable = baseline_ok and straight
        # 视觉测高缺读诊断（GPT 72：97 次下探里 67 次之前 5–20 秒没有读数）。每分钟汇总一次。Claude
        why = getattr(self, "_vh_why", None)
        if why is None:
            import collections
            why = self._vh_why = collections.Counter()
        if now - getattr(self, "_vh_why_logged", now) >= 60:
            self.log_info("视觉测高缺读统计（近 1 分钟）：" + "，".join(f"{k} {v}" for k, v in why.most_common()))
            why.clear()
        if not hasattr(self, "_vh_why_logged") or now - self._vh_why_logged >= 60:
            self._vh_why_logged = now
        # 慢速时积累基线。无朝向且坐标完全重复则从最后一帧重新计时，
        # 不能把停留时间算进下一次跳点的速度上限。
        if (distance >= 1 or not qualified or not prev[6] or now-prev[3] >= 2
                or (missing_direction and distance == 0) or (not straight and not missing_direction)):
            self._vh_prev = current
        if not usable:
            # 每对只计首个不满足的条件。前帧未放平或仍在升降时不能归因为位移过大。
            if not leveled:
                reason = "未放平"
            elif sample.mounted is not True:
                reason = "坐骑未确认"
            elif not qualified:
                reason = "正在升降"
            elif not prev[6]:
                reason = "前帧条件不符"
            elif distance < 1:
                reason = "位移过小"
            elif distance > 35*(now-prev[3]):
                reason = "位移过大"
            elif not moving:
                reason = "未持续前进"
            elif missing_direction and not rotating:
                reason = "缺方向参照"
            elif pending and not settled and not rotating and (not need_track or consistent):
                reason = "转向未稳定"
            else:
                reason = "方向变化" if not straight else "位移无效"
            why[reason] += 1
            _height_diagnostic(self, now, miss=reason)
            return
        try:
            reading = estimate(prev[0], gray, distance, crop_fraction=1.)
        except Exception:
            why["估计异常"] += 1
            _height_diagnostic(self, now, miss="估计异常")
            return
        if reading is None:
            why["画面无法估计"] += 1
            _height_diagnostic(self, now, miss="画面无法估计")
            return
        why["有读数"] += 1
        KiboRouteTask._note_pitch(self, reading, now)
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
                flight.replay_samples = ()
                self._vh_ground = ground_time
                self._vh_log = self._vh_log[-1:]
                flight.visual_high = False
            if getattr(self, "_vh_epoch", 0) != flight.visual_epoch:  # 回放起飞/按键/下降后，旧读数作废
                flight.replay_samples = ()
                self._vh_epoch = flight.visual_epoch
                self._vh_log = self._vh_log[-1:]
            stamp = time.monotonic() - getattr(self, "_refresh_paused", 0)
            if vars(self).get("_owner_replay"):
                flight.record_replay_height(stamp, reading.meters, gated)
            else:
                recent = sorted(self._vh_log[-10:])
                flight.visual_median = recent[len(recent)//2] if len(recent) >= 6 else None
                last3 = sorted(self._vh_log[-3:])
                flight.visual_recent = (stamp, last3[1]) if len(last3) >= 3 else None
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

    def _transfer_cuts(self, route, begin=0, keep_stops=False, blocks=False):
        if route.designed:
            return []           # 从哪里起飞、分几段都是排好的，中途再传送反而更慢
        try:
            from src.kibo import susu
            from src.kibo.route import transfer_splits, transfer_timing, travel_speed
            from src.kibo.run_stats import attempts
            from src.kibo.teleport import METERS_PER_PIXEL
            minimum = float(self.config.get("中途传送最少省时(秒)", 20))
            radius = float(self.config.get("传送点距航点(米)", 150))
            scale = METERS_PER_PIXEL[route.region]
            # 整图分段按传送点分块（主人 2026-12-22）：和省时传送是两回事，省时传送关了也照样分块。
            # 只有整图分段明确要（blocks=True）才分；自动规划也传 keep_stops，不分（审查 2026-12-22）
            self._block_cut_set = set()
            blocks = (blocks and keep_stops and route.source != "drawn"
                      and self.config.get(BLOCK_SWITCH, True) is True)
            if minimum <= 0 or radius <= 0:
                return KiboRouteTask._with_blocks(self, route, [], begin, scale) if blocks else []
            data = susu.load()
            if route.region not in self._travel_costs:
                group = [a for a in attempts(Path("user_data/runs")) if a.region == route.region]
                stations = [(p.x,p.y) for p in data.points if p.region == route.region
                            and p.category == "transfer" and p.sub in ("transfer","subTransfer")]
                speed = travel_speed(group, Path("user_data/routes"), stations, scale)
                setup, _ = transfer_timing(Path("logs/ok-script.log"), group)
                self._travel_costs[route.region] = speed, setup
            speed, setup = self._travel_costs[route.region]
            cuts = transfer_splits(route, data, scale, begin=begin, speed=speed, setup_s=setup,
                                   near_m=radius, min_save_s=minimum, keep_stops=keep_stops)
            return KiboRouteTask._with_blocks(self, route, cuts, begin, scale) if blocks else cuts
        except (OSError, ValueError, KeyError) as error:
            self.log_info(f"中途传送点计算失败，全程飞行：{error}")
            return []

    @staticmethod
    def _floor_agl(nav, sample):
        """跑图记录里按三维地形推算的离地高度，用来事后对照画面测高、标定升降速度（实跑 2026-12-22）。"""
        try:
            value = nav._owner_floor_agl(sample.x, sample.y) if nav.owner_replay else None
        except Exception:
            return None
        return round(value, 1) if type(value) is float and math.isfinite(value) else None

    def _with_blocks(self, route, cuts, begin, scale):
        """在省时传送的切口之外加上分块切口；传送点数据沿用选站时的过滤（排除起飞受困点、面板失败点）。"""
        from src.kibo.route import BLOCK_MAX_M, block_cuts, merge_cuts
        data, _ = _transfer_data(self, route.region, scale)
        try:
            context = self._grid_context(route.region)
        except Exception:
            context = None
        # 飞回路线的直线要越过的坡也算进切口代价：越过去要先原地升高（实跑 2026-12-22）
        rise = (lambda a, b: _rejoin_rise(context[0], a, b)) if context else None
        # 这里只有录制的、规划的路线会来（自动排好的在 _transfer_cuts 就回去了），所以查老的障碍图，不用 _way_rule。
        # 和真正传送（_transfer）同一套排序：只看 150 米内，排除穿禁区的连线；传送点只取一次、只用过滤后的
        # （审查 2026-12-22：原来每个航点重读一次地图数据，段首卡 3–7 秒，过滤空了还退回含起飞受困点的全集并刷日志）
        actions = bool(getattr(route, "actions", None))
        from src.kibo.planner import flight_edge_check
        allowed = flight_edge_check(route.region, scale)
        def station(w):
            # 带录制动作的路线选站会退回「连线不合法也用最近的」；分块是可选的，飞回去的连线不合法就不在这里切（审查 2026-12-22）
            point = _ranked_transfer(self, data, route.region, w, scale, into_obstacle=actions, allowed=allowed)
            return point if point is not None and allowed((point.x, point.y), (w.x, w.y)) else None
        merged = merge_cuts(cuts, block_cuts(route, data, scale, begin=begin, rise=rise, station=station))
        self._block_cut_set = set(merged) - set(cuts)
        added = len(merged) - len(cuts)
        if added:
            self.log_info(f"按传送点分成 {added + 1} 块跑：每块约 {BLOCK_MAX_M:.0f} 米以内，"
                          f"块与块之间传送落地重新定高度")
        return merged

    def _check_approach(self, route, index, state, detour=None, *, strict=False):
        from src.kibo.planner import grid_detour
        def usable(fix):
            if strict:
                return (self._confirmed_landing(fix, route.region)
                        and fix.m_per_px and fix.m_per_px > 0)
            return fix.located and fix.region == route.region and fix.m_per_px

        fix = state()
        for _ in range(6):
            if usable(fix):
                break
            self.sleep(.5)
            fix = state()
        if not usable(fix):
            self.log_info("认不出当前位置：开关地图、往前挪几步再试")
            if self._ensure_located(state, first_wait=3., retry_wait=10., required=False):
                fix = state()
        if not usable(fix):
            if strict:
                raise RuntimeError("换站后未取得正式定位，停止进场")
            raise RuntimeError("无法确认当前位置，停止飞往航点")
        point = route.waypoints[index]
        origin, target = (fix.x, fix.y), (point.x, point.y)
        allowed = _way_rule(self, route.region, fix.m_per_px)
        if not allowed(origin, target):
            if detour and allowed(origin, origin) and allowed(target, target):
                bends = grid_detour(origin, target, allowed, max(4, round(14 / fix.m_per_px)))
                if bends:
                    detour(bends)
                    return
            if not strict and getattr(route, "actions", None):
                # 主人手飞路线本来就穿过地图标的障碍区；绕不开也照飞，真撞上由受阻退出处理。Claude 2026-12-11
                self.log_info(f"当前位置到第 {index+1} 个航点之间有地图障碍，按主人路线回放照飞")
                return
            raise RuntimeError(f"当前位置到第 {index+1} 个航点之间存在障碍，停止直飞")

    def _walk_with_transfers(self, nav, route, laps, visit, progress, teleported, state,
                             stopped, begin=0, segment=None, keep_stops=False, blocks=False):
        drawn = route.source == "drawn"
        cuts = ([(i-1, i) for i, _ in route.strokes() if i > begin] if drawn
                else self._transfer_cuts(route, begin, keep_stops, blocks))
        block_set = set() if drawn else set(vars(self).get("_block_cut_set", ()))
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
                block = (origin, destination) in block_set
                try:
                    with KiboRouteTask._swapping(self, block):
                        jumped = self._transfer(sub, state, force=True)
                except LandingUnlocated:
                    # 分块传送落地认不出位置（审查、实跑 2026-12-22：原来直接抛出或只等 5 秒，整段剩下的块全跳过）。省时传送照旧。
                    if not block:
                        raise
                    jumped = self._block_landing_retry(sub, route.region, state)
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
                    nav.initial_denial = KiboRouteTask._mount_up(self) in (MOUNT_DENIED, MOUNT_FAILED)
                elif jumped:
                    nav.initial_denial = False
                    self._level_camera()
                self._finish_transfer_timing(state)
                try:
                    self._check_approach(route, start, state, detour=lambda bends:
                        self._fly_approach(nav, route, start, bends, visit, lambda: progress(lap, start)))
                except RuntimeError as error:
                    # 分块传送后认不出位置、进场检查没过：不丢掉整段，照路线接着飞，导航自己会重新定位（审查 2026-12-22）。
                    # 位置清楚时没过是真障碍（禁区、红线、绕行受阻），照旧往上抛。
                    fix = state()
                    known = (getattr(fix, "located", False) and getattr(fix, "region", None) == route.region
                             and getattr(fix, "m_per_px", None))
                    if not block or known or self._transfer_failures >= 5:
                        raise
                    self._diagnostic(f"分块传送后认不出位置，沿路线接着飞：{error}")
                if stopped():
                    return
            if walk(start, len(route.waypoints)):
                return
            if stopped():
                return

    def _block_landing_retry(self, sub, region, state):
        """分块传送落地认不出位置：先像段首一样换个合法传送点（没有就原点）再传一次；还不行就再定位，
        拿到同区正式定位才从这里接着飞，并照正常落地登记。都不行照旧抛出，交给上层跳过本段剩余部分。"""
        self._diagnostic("分块传送落地后认不出位置，换站或原站再传一次")
        station = _alternate_station(self, sub, {self._last_transfer})
        try:
            return self._transfer(sub, state, force=True, station=station)
        except RuntimeError:
            if self._transfer_failures >= 5:
                raise
            self._await_world_after_transfer()
            self._diagnostic("再传一次仍认不出位置，重新定位后接着飞")
            self._ensure_located(state, first_wait=3., retry_wait=10., required=False)
            fix = self._wait_landing_fix(state, region, 15)
            if fix is None:
                raise
        self._transfer_pending = False
        self._previous_landing_unlocated = False
        self._transfer_failures = 0
        if self._grid_landing_allows_ground(sub, fix):
            self._mark_teleport_ground(fix)
        else:
            self._mark_teleport_ground(fix, ground=False)
        if vars(self).get("_owner_replay"):
            self._owner_recall_kibo(force=True)
        return True

    def _fly_approach(self, nav, route, index, bends, visit, progress):
        from src.kibo.route import Waypoint
        mount = route.waypoints[index].mount
        approach = replace(route, source="drawn", waypoints=[
            Waypoint(x, y, scan=False, mount=mount) for x, y in bends])
        # 进场转折点不能跳过，否则下一条直线可能穿过刚绕开的障碍。
        self._walk(nav, approach, 1, visit, lambda *_: progress(), True)

    def _transfer_remainder(self, nav, route, start, visit, progress, state, stopped):
        from src.kibo.teleport import METERS_PER_PIXEL
        scale = METERS_PER_PIXEL[route.region]
        allowed = _way_rule(self, route.region, scale)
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
            nav.initial_denial = state().mounted is not True and KiboRouteTask._mount_up(self) in (MOUNT_DENIED, MOUNT_FAILED)
            self._finish_transfer_timing(state)
            self._check_approach(route, index, state, detour=lambda bends:
                self._fly_approach(nav, route, index, bends, visit, lambda: progress(0, index)))
            if stopped():
                return
            self._walk(nav, part, 1, visit, progress, True, start_index=index)
            if stopped():
                break

    def _rates_begin(self):
        """开跑时看这个号的镜头转速量过没有：没量过，或者游戏里的灵敏度和量的时候不一样了，等骑上坐骑停在空中时量。"""
        from src.kibo import account, camera_rate
        if self.config.get(SENSITIVITY) == 13.:                  # 以前写死的那个数
            self.config[SENSITIVITY] = RATE
        self._rates_who, self._rates_next = account.at().now, -math.inf
        seen = game_settings.load() or (vars(self).get("_settings_seen") or (None, {}))[1]     # 开跑前核对的、用户自己点「核对设置」的，都写在这份文件里
        self._rates_about = {name: seen[name] for name in camera_rate.ABOUT if name in seen}
        self._camera_rates = camera_rate.load(self._rates_who, self._rates_about)
        self._rates_due = "" if self._camera_rates else "游戏里的镜头设置和上次量的时候不一样了，重新量一下，十来秒" if camera_rate.load(
            self._rates_who) else "第一次用这个号，先花十来秒量一下镜头转得多快"
        self._turn_watch, self._pitch_off = camera_rate.TurnWatch(), 0
        self._climb_proof = ClimbProof()
        self._rates_misses, self._rates_here, self._rates_flown, self._ground_lens = 0, False, False, 0.

    def _rates_new(self):
        """这个号还没量过镜头转得多快（游戏里改过灵敏度的也算）：推几像素转几度是猜的，低头多少说不准，升降先都停下来做。
        连着两处都没量成的不再算，照设置里写的飞：骑在背上的停下来升降慢，整趟这样飞要多花七八分钟。"""
        new = "_rates_who" in vars(self) and vars(self).get("_camera_rates") is None and (vars(self).get("_rates_misses") or 0) < LENS_MISSES
        self._rates_flown = new or vars(self).get("_rates_flown", False)
        return new

    def _rates_missed(self):
        """这一处没量成。"""
        if vars(self).get("_rates_here") or vars(self).get("_camera_rates") is not None:
            return
        self._rates_here, self._rates_misses = True, (vars(self).get("_rates_misses") or 0) + 1
        if self._rates_misses == LENS_MISSES:
            self._ground_lens = LENS_MORE_M
            if fresh := vars(self).get("_ground_again"):
                fresh()
            said = f"镜头转得多快没量成，照设置里写的数飞，离地加高 {LENS_MORE_M:.0f} 米"
            self.log_info(said, notify=True)
            self.info_set("跑图状态", said)

    def _learn_rates(self):
        """该量镜头转速了、现在又正好停在空中，就量一次，十来秒。量不成先用现有的数，过一会儿再试。返回量成没有。
        正往前飞的时候不量；能跑能飞的坐骑从地上飞起来那一下也算停在空中。"""
        from src.kibo import camera_rate
        due, now = vars(self).get("_rates_due"), time.monotonic()
        if (not due or now < self._rates_next or vars(self).get("_holding") and not vars(self).get("_taking_off")
                or self._in_combat() or self._mounted() is not True or self._wheel_hud() != "空中"):
            return False
        self._rates_next = now + RATES_AGAIN_S
        self.log_info(due)
        skipped = vars(self).get("_refresh_paused", 0.)
        self._hold_forward(False)
        self.sleep(.6)
        aways = vars(self).get("_aways", 0)

        def push(dx, dy):                                        # 量的时候本来就是一小下一小下推的，不再拆
            self._require_front()
            if self._child is not None:
                self._child.call("move_relative", dx=dx, dy=dy)
            else:
                move_mouse_relative(dx, dy)
        rates, why = camera_rate.follow(push, self.sleep, self.next_frame)
        if vars(self).get("_aways", 0) != aways:                 # 切回来那一下，镜头多半被他带着转过
            rates, why = None, "量到一半切出去过"
        took = time.monotonic() - now
        if getattr(self, "_in_navigation", False):               # 导航的钟不走这一段，不然会当成困在原地十几秒
            self._refresh_paused = skipped + took                # 中间暂停过的已经扣过，不能再扣一遍
        if (recorder := vars(self).get("_recorder")) is not None:
            recorder.flight(camera_rate=vars(rates) if rates else why, camera_rate_s=round(took, 1))
        self._vh_prev = self._vh_dir = None
        self._last_route_turn = self._vh_turn = time.monotonic()
        if (direction := vars(self).get("_route_direction")) is not None:
            direction.interrupt()
        if rates is None:
            self.log_info(f"{why}。先照现在的数飞，过一会儿再试")
            KiboRouteTask._rates_missed(self)
            return False
        camera_rate.save(rates, self._rates_who, self._rates_about)
        self._camera_rates, self._rates_due = rates, ""
        self._turn_watch, self._pitch_off = camera_rate.TurnWatch(), 0
        if (nav := getattr(vars(self).get("_debug"), "nav", None)) is not None:
            nav.pixels_per_degree = rates.yaw
        self.log_info("量好了，以后直接用")
        return True

    def _calibrate_only(self, state):
        """只量不跑：骑上会飞的坐骑，停在空中量。骑不上，照老办法在地上走几步，只量左右。没量成是 None，为什么已经说过了。"""
        self._rates_due = "停在空中量一下镜头转得多快，十来秒"
        if state().mounted is not True:
            KiboRouteTask._mount_up(self)                        # 骑上去以后会放平，放平之前就量了
        if self._rates_due and self._rates_next == -math.inf and state().mounted is True:
            if (hint := self._wheel_hud()) == "地面":
                self._wheel_takeoff(hint, _flight_settings(self))
            self._level_camera()
        if not self._rates_due:
            return self._camera_rates.yaw
        if state().mounted is not True:
            return calibrate_turn(state, self._hold_forward, self._pixels, self.sleep)
        if self._rates_next == -math.inf:
            self.log_info("人没有停在空中，量不了。请骑上会飞的坐骑飞起来，停住不动，再开始一次")
        return None

    def _watch_turns(self):
        """飞着的时候核对：叫镜头转了多少，人真的转了多少。连着几次都差得多，下一段开头重新量。"""
        watch, direction = vars(self).get("_turn_watch"), vars(self).get("_route_direction")
        if watch is None or direction is None or vars(self).get("_rates_due"):
            return
        if off := watch.feed(None if direction.stale else direction.track):
            self._rates_due = "转向和量的时候对不上了，重新量一下镜头转得多快，十来秒"
            self.log_info(f"叫镜头转 {off[0]:.0f} 度，人其实转了 {off[1]:.0f} 度，连着几次都这样：下一段开头重新量")

    def _press_down(self, view):
        """镜头推到最低。返回 (推了几像素, 看准到底了没有)。推多了也停在底上，所以多推一倍，丢几下也到得了。
        到没到底看画面：再推一点，两侧景物一动不动才算。画面一张没更新是游戏卡住了，推的还没算数，等它动起来再看。
        一直看不准（水面、大雾）就当到了，和以前一样。"""
        from src.kibo.camera_rate import see, still
        peek, last, seen = round(PEEK_DEG * view.pitch), None, None
        down = round(4.2 * LIMIT_DEG * view.pitch)
        push_view(self._child, 0, down, sleep=self.sleep, ready=self._require_front)
        for _ in range(PRESS_LOOKS):
            self.sleep(PEEK_S)
            frame = self.next_frame()
            if frame is None or last is not None and np.array_equal(frame[::8, ::8], last):
                continue
            before, seen, last = seen, see(frame), frame[::8, ::8].copy()
            if still(before, seen):
                return down, True, seen
            push_view(self._child, 0, peek, sleep=self.sleep, ready=self._require_front, most=1)
            down += peek
        return down, False, seen

    def _lift_from_bottom(self, view, up):
        """压到底，再往上抬 up 像素。返回 (一共往下推了几像素, 画面不动了没有, 真到底了没有)。
        画面不动不等于到底了：刚骑上坐骑、电脑又忙的时候，游戏有一阵不理鼠标，推的全丢了。2026-12-23 实飞三趟都这样，
        没压下去就当到底了，再抬 69 度，成了仰头看天。所以要两样都看见才算：往上推一小截，景物挪开了（游戏理人了）；
        再照头一回那样使劲压一次，景物又回到刚才那一眼的原处（真是最底下，再压也低不下去）。少一样就从头再压。
        最底下是软的，压得越狠陷得越低：2026-12-24 自己的桌面上，只压回两截（250 像素）还差 7.6 度，1000 差 2.5，2000 才回得去。
        景物认不出来的（水面、大雾），压了十眼，早过了不理鼠标的那一阵，不用再看。"""
        from src.kibo.camera_rate import see, stays
        total, step = 0, round(PROOF_DEG * view.pitch)

        def then(px, bottom, back, most=2):
            """推一下，景物是不是回到了最底下那一眼的原处（back 真）、是不是挪开了（假）。电脑忙的时候画面晚一拍，多看一两眼。"""
            push_view(self._child, 0, px, sleep=self.sleep, ready=self._require_front, most=most)
            for _ in range(PROOF_LOOKS):
                self.sleep(PEEK_S)
                if stays(bottom, see(self.next_frame())) is back:
                    return True
            return False
        for left in reversed(range(vars(self).pop("_level_tries", None) or LEVEL_TRIES)):
            down, sure, bottom = KiboRouteTask._press_down(self, view)
            total += down
            if not sure:
                break
            stirred = then(-step, bottom, False)
            proven = then(max(2 * step, down), bottom, True, PIECES) and stirred       # 看没看出来都要压回去，不然接着抬就高了十度
            if proven or not left:
                break
            self.sleep(DEAF_S)
        push_view(self._child, 0, -up, sleep=self.sleep, ready=self._require_front, most=LIFT_PIECES)
        return total, sure, not sure or proven

    def _level_rising(self, base):
        """按着空格往上升的时候把镜头放平：画面一直在动，看不出到没到底，就使劲压两回再抬。头一回可能落在游戏不理鼠标的那一阵，第二回一样使劲，陷得一样深。"""
        view = KiboRouteTask._view(self)
        down = round(4.2 * LIMIT_DEG * view.pitch)
        push = lambda px, most: push_view(self._child, 0, px, sleep=self.sleep, ready=self._require_front, most=most)
        self.sleep(max(0., base + OUT_S))
        push(down, 12)
        self.sleep(SETTLED_S)
        push(down, 12)
        self.sleep(SETTLED_S)
        push(-view.level, LIFT_PIECES)

    def _level_camera(self, *, owner=True, risen=False):
        """悬停下压到硬限位，再精确上抬，约一秒。地平线仅供记录。risen：升的时候已经压过、抬过了（_level_rising），只剩低头和记账。"""
        from src.kibo.camera_check import horizon, yaw_offset
        self._camera_leveled = False
        KiboRouteTask._pitch_watch(self).levelled()
        if (turns := vars(self).get("_turn_watch")) is not None:
            turns.lost()                                         # 放平多半跟着上坐骑、传送，镜头可能被游戏转过
        up = int(_flight_settings(self).get(mounts.LEVEL) or 0)
        if up <= 0:
            return
        region, resume = KiboRouteTask._look_region(self), self._holding
        if owner:
            KiboRouteTask._learn_rates(self)
        view = KiboRouteTask._view(self)
        # 回放、按真实地形飞用实测的水平点，别的照设置里的像素。那个数是照每度 12.5 像素定的，灵敏度不一样时换算过来
        up = view.level if region is not None else view.scaled(up)
        self._flat_restore = self._vh_prev = self._vh_dir = None
        start = time.monotonic()
        self._hold_forward(False)
        outer = getattr(vars(self).get("_standing"), "key", "")
        KiboRouteTask._stand(self, "level")                      # 平常一两秒。慢电脑压不实要从头来几遍，由看门狗那条线说一声
        try:
            down, sure, proven = (0, True, True) if risen else KiboRouteTask._lift_from_bottom(self, view, up)
            self.sleep(PEEK_S)
            frame = self.next_frame()
            result = horizon(frame)
            if debug := getattr(self, "_debug", None):
                debug.horizon_frame, debug.horizon = frame, result
            offset = yaw_offset(frame)
            if recorder := getattr(self, "_recorder", None):
                recorder.flight(horizon=result.row, horizon_confidence=result.confidence,
                                camera_check=0, yaw_offset=offset, level_down_px=down,
                                level_limit_detected=sure, level_proven=proven, level_elapsed_s=time.monotonic()-start)
            if offset is not None and abs(offset) > 15:
                self.log_info(f"小地图视野与箭头偏差 {offset:.0f} 度")
            self._camera_leveled = True
            self._owner_pitch_px, self._look_px = 0, view.level - up         # 抬得比水平点多，镜头其实是仰着的
            target = (vars(self).get("_owner_horizon") or OWNER_HORIZON.get(region)) if owner and region is not None else None
            if target is not None:
                # 只做开环：光流地平线量的是镜头相对飞行方向的角度，坐骑下沉时会偏低，闭环会越压越低（审查 2026-12-10）。
                look = view.look(target)
                self._pitch(look)
                self._owner_pitch_px = self._look_px = look
                self._vh_prev = None
                self.log_info(f"按录制时的视角低头 {look} 像素")
            elif not owner and region is not None:  # 只限丢定位那次（Codex 审查：否则没有目标俯角的回放会每 12 秒放平一次）
                # 丢定位滑行前放平的那次不低头；别等满 90 秒，过一会儿就重新放平并低头
                self._last_full_level = time.monotonic() - 90 + OWNER_RELOOK_S
            if owner and region is not None:
                self._last_full_level = now = time.monotonic()
                again = None if proven else OWNER_RELOOK_S if vars(self).get("_level_doubt") is None else 90.
                if again == OWNER_RELOOK_S:                              # 连着两次都看不准就算了，照平常的间隔
                    self._last_full_level = now - 90 + again
                    self.log_info("镜头有没有放平没看准，过十来秒再放一次")
                self._leveled_at = now
                self._level_doubt = again and now + 93.                  # 到下一次放平为止。平直飞着才轮得到放平，说好十来秒，实飞隔过 39 到 90 秒
            return frame
        finally:
            KiboRouteTask._stand(self, outer)                    # 见 _wait_to_see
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
        images = []
        for index in range(1, 7):
            frame = self._level_camera()
            sample = state()
            if (not sample.located or sample.region != origin.region or sample.mounted is not True
                    or dist((sample.x, sample.y), (origin.x, origin.y))*origin.m_per_px > 3):
                raise ValueError("骑乘状态或位置已改变，停止放平重复性测试")
            sides = _level_sides(frame)
            if sides is None or (images and sides.shape != images[0].shape):
                raise ValueError("两侧截图缺失或尺寸改变，停止放平重复性测试")
            ok, data = cv2.imencode(".png", sides)
            if not ok:
                raise OSError("两侧截图编码失败")
            (out / f"{index}.png").write_bytes(data.tobytes())
            images.append(sides)
        difference, shift = _level_repeat_metrics(images)
        edge = "无可测边缘" if shift is None else f"{shift:.2f} 像素"
        self.log_info(f"放平重复性（6 次，15 对）：平均灰度差 {difference:.2f}，水平边缘平均行差 {edge}")
        self.log_info(f"放平重复性测试完成，截图已保存到 {out}")

    def _flatten_for_loss(self):
        self._flat_restore = None
        look = vars(self).get("_owner_pitch_px")
        if not look:
            return False
        frame = self._level_camera(owner=False)
        if self._camera_leveled and frame is not None:
            self._flat_restore = time.monotonic(), look, frame.copy()
        return self._camera_leveled

    def _restore_pitch(self):
        """只复用刚校平的镜头一次。中间没有升降、转向，也未切换航段。"""
        saved = vars(self).get("_flat_restore")
        self._flat_restore = None
        if not saved or not self._camera_leveled or self._owner_pitch_px != 0:
            return False
        t, look, flat = saved
        view = KiboRouteTask._view(self)
        if (not 0 <= time.monotonic()-t <= 5 or not 0 < look < view.level
                or not self._owner_replay or self._pressed.intersection({"space", "ctrl", "a", "d"})):
            return False
        if vars(self).get("_last_route_turn", -math.inf) >= t:
            return False
        self._vh_prev = self._vh_dir = None
        resume = self._holding
        self._hold_forward(False)
        try:
            self.sleep(.2)
            before = self.next_frame()
            if not _pitch_matches(flat, before, 0):
                self.log_info("定位恢复，背景已变或特征不足，重新校平")
                return False
            self._pitch(look)
            self.sleep(.3)
            if not _pitch_matches(flat, self.next_frame(), look, view):
                self.log_info("定位恢复，低头幅度未证实，重新校平")
                self._camera_leveled = False
                return False
        finally:
            if resume:
                self._hold_forward(True)
        self._owner_pitch_px = self._look_px = look
        self._last_full_level = t
        self.log_info(f"定位恢复，沿用刚放平的镜头，低头 {look} 像素")
        return True

    def _pitch_watch(self):
        watch = vars(self).get("_camera_pitch")
        if watch is None:
            from src.kibo.camera_pitch import CameraPitch
            watch = self._camera_pitch = CameraPitch()
        return watch

    def _camera_reset(self):
        """传送后镜头由游戏重新摆过（差不多是平的）：低头作废，之前量的俯角也不算。"""
        self._owner_pitch_px = self._look_px = 0
        KiboRouteTask._pitch_watch(self).levelled()
        if (turns := vars(self).get("_turn_watch")) is not None:
            turns.lost()
        if vars(self).get("_rates_flown"):                       # 没量过镜头就飞了一程：换了一处，马上再量一次
            KiboRouteTask._rates_missed(self)
            self._rates_here, self._rates_flown, self._rates_next = False, False, -math.inf

    def _look_region(self):
        """按录制时的视角低头飞的是哪张图：回放，和按真实地形补飞。其余时候返回 None。"""
        return vars(self).get("_owner_region") or "" if vars(self).get("_owner_replay") else vars(self).get("_exact_region")

    def _nominal_pitch(self):
        """放平时设定的低头角度；仰着是负数。传送后还没放平时，游戏把镜头摆得差不多是平的。"""
        return (vars(self).get("_look_px") or 0) / KiboRouteTask._view(self).pitch

    def _note_pitch(self, reading, now):
        """平飞时画面往外散开的中心就是飞行方向，由它量镜头低头多少度。刚升降完人还在往上往下走，不算。"""
        from src.kibo.camera_pitch import degrees
        keys = vars(self).get("_flight_keys")
        moved = max((t for t in (keys.let_go("up"), keys.let_go("down")) if t is not None), default=-math.inf) if keys else -math.inf
        if reading.confidence >= PITCH_TRUST and now - moved >= PITCH_SETTLE_S and vars(self).get("_camera_leveled"):
            KiboRouteTask._pitch_watch(self).feed(degrees(reading.horizon))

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
        else:
            watch, nominal = KiboRouteTask._pitch_watch(self), KiboRouteTask._nominal_pitch(self)
            if now - last >= PITCH_AGAIN_S and watch.off(nominal):
                self.log_info(f"镜头其实低头 {watch.now(nominal):.0f} 度，该是 {nominal:.0f} 度：重新放平")
                self._pitch_off = (vars(self).get("_pitch_off") or 0) + 1
                if self._pitch_off >= 3 and not vars(self).get("_rates_due", True):       # 重新放平三次还是偏：不是丢了几下鼠标，是量的数不对了
                    self._rates_due = "放平了几次镜头还是偏，重新量一下镜头转得多快，十来秒"
            elif now - last < 90:
                nominal = None
            elif watch.proven(nominal):
                self._last_full_level, nominal = now, None      # 刚量过，镜头没偏，不用停下来重摆
                self._pitch_off = 0
            if nominal is not None:
                self._last_full_level = now
                self._level_camera()
                return
        if vars(self).get("_owner_replay") or vars(self).get("_owner_pitch_px"):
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
                dy = KiboRouteTask._view(self).scaled(max(-100, min(100, (row-.35)*600)))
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
            self._pitch(dy)
            self._vh_prev = None
            self.sleep(.18)

    def _hold_watch(self, key):
        """按真实地形飞行时，边按升降键边认速度、看画面有没有停住（flight_rates.HoldWatch）。其余情况返回 None。"""
        self._last_hold = None
        ready = vars(self).get("_watch_ready")
        if key not in ("space", "ctrl") or ready is None or not getattr(self, "_in_navigation", False) or not ready():
            return None
        from src.kibo.flight_rates import HoldWatch
        near = vars(self).get("_roof_near") if key == "space" and not self._holding else None
        keys = vars(self).get("_flight_keys")
        return HoldWatch(self._flight_rates, 1 if key == "space" else -1, self._holding, roof=near is None or near(), rest=keys is None or keys.rested())

    def _watched_sleep(self, watch, start, duration, key=None):
        """边按边看画面，约每 0.1 秒一次。停下来升降时画面停住（碰到地面、到顶、顶住）就提前结束。
        边飞边升降时每 HOLD_BEAT_S 问一次导航（nav.exact_during）：它继续转向、看前方，决定要不要松键。
        隔了 STALL_S 没有新画面，另一个线程（blind_guard）先把键松开，不等画面回来；没有画面的那一段告诉导航（nav.exact_froze）。"""
        from src.kibo.altitude_ledger import GAME_STEP_S
        from src.kibo.blind_guard import BlindGuard
        if key is None or vars(self).get("_stall_hook") is None:
            return KiboRouteTask._watch_press(self, watch, start, duration, None)
        with BlindGuard(lambda: KiboRouteTask._let_go_blind(self, key, watch.forward), STALL_S) as guard:
            seen = KiboRouteTask._watch_press(self, watch, start, duration, guard)
        if guard.fired is not None:
            self._tap_interrupted = guard.fired
            KiboRouteTask._wait_to_see(self)
        now = time.monotonic() - start
        if now - seen >= STALL_S:                    # 按到最后也没有新画面
            froze = seen + (BLIND_STEP_S if guard.fired is not None else 0.)
            self._stall_hook(start + froze, start + now)
            end = now if guard.fired is None else min(now, guard.fired - start)      # 键已经替人松了：后面等画面的时候没按着，不能从按着的时间里扣
            watch.lost += max(0., end - froze - GAME_STEP_S)

    def _wait_to_see(self):
        """键已经松了，人停在空中：等到有新画面再往下走，不然回到主循环又会按下前进，还是看不见。"""
        from ok.task.exceptions import CaptureBusyException, CaptureException
        until, outer = time.monotonic() + BLIND_WAIT_S, getattr(vars(self).get("_standing"), "key", "")
        try:
            while time.monotonic() < until:
                try:
                    if _short_capture(self) is not None:
                        return True
                except (CaptureBusyException, CaptureException):
                    pass
                KiboRouteTask._stand(self, "frame")
                self.sleep(.1)
            return False
        finally:
            KiboRouteTask._stand(self, outer)          # 本来就在等别的，接着等；不然不收回，过一阵看门狗那条线会以为还在等画面

    def _watch_press(self, watch, start, duration, guard):
        """返回最后一次看到新画面是按下后第几秒（已经告诉过导航的卡顿不算）。"""
        from ok.task.exceptions import CaptureBusyException, CaptureException
        from src.kibo.speed_gauge import read_speed
        from src.kibo.still_watch import StillWatch
        watch.log, scene = [], None if watch.forward else StillWatch(slowed=watch.slowed)
        # 边飞边升降时问要不要松键；停着往下降时只问一件事：是不是已经挨着地、顺着坡在滑
        during = vars(self).get("_hold_hook") if watch.forward else vars(self).get("_slip_hook") if watch.direction < 0 else None
        beat = HOLD_BEAT_S
        froze, seen, pinged = vars(self).get("_stall_hook"), 0., None
        while True:
            if guard is not None and guard.fired is not None:
                return seen
            left = start + duration - time.monotonic()
            if left <= .05 or self._tap_interrupted is not None:
                self.sleep(max(0., left))
                return seen
            self.sleep(min(.06, left))
            try:
                frame = _short_capture(self)
            except (CaptureBusyException, CaptureException):
                frame = None                     # 这一拍没取到画面，键照按
            reading, t = read_speed(frame), time.monotonic() - start
            if frame is not None:
                if guard is not None:
                    guard.fed()
                if froze is not None and t - seen >= STALL_S:
                    more = froze(start + seen + (BLIND_STEP_S if guard is not None and guard.fired is not None else 0.), start + t)
                    if more is None:                 # 卡得太久，键已经松了
                        return t
                    duration, watch.lost, pinged = duration + more, watch.lost + more, -math.inf
                seen = t
            if pinged is not None and t - pinged > .5 and getattr(self, "_child", None) is not None:
                self._child.call("ping")             # 比原定按得久，保活的线程可能已经停了
                pinged = t
            still = None if scene is None else scene.feed(frame, t)
            watch.log.append((round(t, 2), reading) if scene is None else
                             (round(t, 2), reading, None if still is None else round(still, 2),
                              None if scene.shift is None else round(scene.shift, 1)))
            if watch.sample(reading, t, still, scene is not None and scene.moved, scene is None or scene.stopped):
                return seen
            if during is not None and t >= beat:
                beat = t + HOLD_BEAT_S
                if during(t):
                    return seen

    def _finish_watch(self, watch, key, elapsed):
        self._last_hold = hold = watch.finish(elapsed)
        recorder = getattr(self, "_recorder", None)
        if recorder:
            recorder.flight(hold_key=key, hold_s=round(elapsed, 2), hold_forward=hold.forward,
                            hold_m=round(hold.metres, 2), hold_cm=hold.reading, hold_blocked=hold.blocked,
                            hold_trace=watch.log[-60:])
        proof = vars(self).get("_climb_proof")
        if key != "space" or hold.forward or proof is None or proof.rose or not vars(self).get("_state"):
            return                                   # 这时键还没松：亲眼见它升过以后就不再问位置，免得多按一会儿
        fix = self._state()
        if fix.located and fix.m_per_px and proof.feed(hold, fix.x * fix.m_per_px, fix.y * fix.m_per_px):
            self.log_info(GLIDER, notify=True)
            raise LaunchPaused("坐骑不会往上飞")

    def _take_hold(self):
        hold, self._last_hold = vars(self).get("_last_hold"), None
        return hold

    def _tap(self, key, duration, *, forward_only=False, meanwhile=None):
        """meanwhile：键按下去以后先做的事，做完按满剩下的。它花的时间比 duration 长，就按那么久。"""
        self._require_front()
        self._last_hold = None
        try:
            if forward_only:
                self._hold_forward(True)
            else:
                self.send_key_down(key)
                if key == "t" and (direction := vars(self).get("_route_direction")):
                    direction.reset()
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
            watch = KiboRouteTask._hold_watch(self, key)
            if meanwhile is not None:
                meanwhile()
            if watch is None:
                self.sleep(duration if meanwhile is None else max(0., duration - (time.monotonic() - start)))
            else:
                KiboRouteTask._watched_sleep(self, watch, start, duration, key)
            end = self._tap_interrupted or time.monotonic()
            elapsed = max(0., end-start)
            if watch is not None:
                KiboRouteTask._finish_watch(self, watch, key, elapsed)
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

    def _nav_clock(self):
        return time.monotonic() - vars(self).get("_refresh_paused", 0.)

    def _leave_city(self, sample):
        from src.kibo.no_go import exit_target, walled_off, zones
        if not sample.located or not sample.m_per_px:
            return False
        if walled_off(sample.region, sample.x, sample.y):
            return False                                 # 空气墙围着的（山洞里）不是城区，走不出去：在里面召坐骑以前别先朝墙那边走
        if vars(self).get("_owner_replay"):
            # 主人骑着飞越城区上空；回放时不先步行出城（人在坐骑上时会朝城外飞 35 秒，绕着航点打转，实跑 2026-12-11）
            return False
        region = sample.region
        low = self.config.get("地形提前爬升", True) and self.config.get(FOLLOW_SWITCH) is True      # 贴着真实地形飞的，落进以前手画的圈里是常事，不用先走出来
        key = region, sample.m_per_px, bool(low), no_go.solo()          # 换成单人模式以后城里就开了：先前记着的不能用，不然刚换好又先走出城去
        if getattr(self, "_city_key", None) != key:
            self._city_areas = [area for area in zones(*key[:3]) if not area.field_obstacle]
            self._city_key = key
        target = exit_target(self._city_areas, (sample.x, sample.y))
        if target is None:
            return False
        self.log_info("在城区内，先走出城区")
        self._hold_forward(False)
        lost = 0
        direction = vars(self).get("_route_direction") or MotionDirection()
        try:
            for _ in range(60):
                if not sample.located or sample.region != region or not sample.m_per_px:
                    direction.interrupt()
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
                direction.observe(KiboRouteTask._nav_clock(self), sample, self._holding)
                # 步行起步可能顶墙，不能等位移才转向。优先机体箭头。
                heading = sample.heading
                if heading is not None:
                    diff = angle_diff(bearing(sample.x,sample.y,*target), heading)
                    if abs(diff) > 15:
                        turn = max(-30, min(30, diff * .5))
                        sensitivity = KiboRouteTask._view(self).yaw
                        self._pixels(turn*sensitivity, navigation=True)
                        direction.turn(round(turn*sensitivity) / sensitivity, KiboRouteTask._nav_clock(self))
                self._hold_forward(True)
                self.sleep(.55)
                sample = self._state()
            raise RuntimeError("步行出城区超时，仍在禁飞区")
        finally:
            self._hold_forward(False)

    def _wheel_requested(self):
        """要不要去开骑乘轮盘。跑整张图一律不换坐骑，选了哪一格都不看；回放自己录的，「自动」也不换：试骑会换上别的，高度就对不上了。"""
        if self.config.get(mounts.BATCH):
            return True
        source, slot = self.config.get("路线来源"), self.config.get(mounts.USE, mounts.NONE)
        return slot != mounts.NONE and source != FULL_MAP and not (source == MY_REPLAY and slot == mounts.AUTOMATIC)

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
                text = "".join(b.name for b in boxes)
                hint = mounts.flight_hud(text)
                if hint in (None, "上马中"):
                    if boxes and hint is None:
                        self._feedback("hint_unknown", frame)
                    if _foreign_flight_hud(self, frame, text):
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
                    if mounts.matches_wheel(self.next_frame(), wheel[1], wheel[0], slot) and self._require_front() is not True:
                        self.click(slot.x, slot.y)
            elif method == mounts.CLICK:
                # 部分轮盘可能松 T 后仍然打开，此时不会有步行 HUD，也不用再长按 T。
                frame = self.next_frame()
                if mounts.matches_wheel(frame, wheel[1], wheel[0], slot) and self._require_front() is not True:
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
                    if (hint is None and mounts.matches_wheel(self.next_frame(), wheel[1], wheel[0], slot)
                            and self._require_front() is not True):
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
                    if getattr(self, "_recorder", None):  # 每只坐骑升降速度不同；记下来供空间感知按坐骑换算参考高度
                        self._recorder.flight(mount_slot=slot.direction, mount_hint=hint,
                                              mount_up=params.get(mounts.UP), mount_down=params.get(mounts.DOWN))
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
            if self._require_front() is True:
                continue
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
        if (current is not None and (reference.visible(current) or mounts.wheel_open(current))
                and self._require_front() is not True):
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
                away = self._require_front() is True
                sample = state()
                reason = None
                if away:
                    reason = "切出去过"
                elif vars(self).get("_tap_interrupted") is not None:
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

    def _say_mount(self):
        """不换坐骑的几种路线，开头说一句骑哪只合适。只量不跑的不说。"""
        if any(self.config.get(key) for key in MEASURE_ONLY) or KiboRouteTask._wheel_requested(self):
            return
        if self.config.get("路线来源") == FULL_MAP:
            # 整图路线是照一种坐骑排的；自动选坐骑会试骑别的并留在上面（实跑弗利斯城邦因此换成别的坐骑，撞墙 12 次）
            self.log_info("不换坐骑，沿用你现在骑的那只。" + KiboRouteTask._which_mount(self))
            notes = tested.notes()
            if (speed := notes.speed(account.at().tag)) and (slow := tested.slower(speed, KiboRouteTask._full_regions(self, None)[KiboRouteTask._first_seg(self) > 1:])):       # 头一张从中间接着跑的，多几分钟说不准
                row = tested.Row("s.pace", "坐骑", f"{speed:g}", "", tested.WARN, slow, "", {})
                self.log_info(slow, notify=not notes.has("told", row))          # 弹一次就够
                notes.add("told", [row])
        elif self.config.get("路线来源") == MY_REPLAY:
            self.log_info("回放你自己的录制：不换坐骑，沿用你当前骑的那只（请骑录制时的同一只，按键时长才对得上高度；"
                          "也可以在「使用坐骑格」直接指定那一格）", notify=True)

    def _prepare_mounts(self, state, root=None):
        if not self._wheel_requested():
            return False
        if not self.config.get("我已了解键鼠模拟的封号风险"):
            raise RuntimeError("请先勾选键鼠模拟风险确认")
        root = mounts.ROOT if root is None else root
        if not self.config.get(mounts.BATCH) and self.config.get(mounts.USE) == mounts.AUTOMATIC:
            if self.config.get("骑乘方式") == "不骑乘":
                return False
            # 玩家骑好了蝴蝶去捡蛋，软件先把他赶下来开轮盘挑，没挑成，就起不了飞（1.1.2）。这几样都贴着真实地形飞，骑哪只会飞的都行，用不着挑
            if self.config.get("路线来源") in (EGGS, CHESTS, HUNT, GOTO):
                self.log_info("不换坐骑：骑着的就用这只，没骑的按住空格召唤。只能滑翔的不行。")
                return False
            root.mkdir(parents=True, exist_ok=True)
            try:
                if self._on_a_flyer() is True:
                    self.log_info("不换坐骑，你现在骑的这只会飞。")
                    return False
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

    def _on_a_flyer(self):
        """眼下骑着的这只飞得起来：右下写着提升、降低高度，或者双击起飞。只能跑的、站着的、看不清的都不算。"""
        return self._wheel_hud() in ("空中", "地面")

    def _which_mount(self):
        """整图路线骑哪只合适。按真实地形飞的，升降由软件边飞边算；照录制飞的，按多久是录的时候定死的，要骑同一种。"""
        choice = self.config.get("整图地图")
        regions = [FULL_REGIONS[choice]] if choice in FULL_REGIONS else list(FULL_REGIONS.values())
        recorded = [region for region in regions if not KiboRouteTask._will_fly_exact(self, region)]
        if not recorded:
            return ("这趟贴着真实地形飞，升降由软件边飞边算，不用和录制时骑同一只。推荐蝴蝶坐骑；"
                    "别的会飞的试过几只，能用，次数不多；只能滑翔的不行。")
        where = "" if len(recorded) == len(regions) else "、".join(REGION_NAMES[region] for region in recorded)
        return f"{where}照作者录制的路线飞，请骑录制时用的蝴蝶坐骑：换一只，同样按那么久，升降的高度不一样，没有试过。"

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
        _rest_motion(self)
        self._fly_only = None
        self._holding = False                    # 先记再松，见 _wait_front
        if self._child is not None:
            self._child.call("release_all")
        else:
            for key in tuple(self._pressed):
                self._force_release(key)
        self._pressed.clear()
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

    def _mount_up(self):
        """上坐骑。没经过传送、人就站在地上（段与段之间掉了下来）：先登记一次，高度从脚下重新定，不接着用上一段在空中的。
        看不出骑没骑时不登记，人可能正飞着。"""
        flight = vars(self).get("_flight")
        if flight is not None and not flight.teleport_pending:
            fix = self._state()
            if fix.mounted is False:
                self._mark_teleport_ground(fix)
        return self._mount()

    def _segment_mount(self, nav, mounted, replay):
        if mounted is not True:
            result = KiboRouteTask._mount_up(self)
            nav.initial_denial = result in (MOUNT_DENIED, MOUNT_FAILED)
            # 长按空格成功时 _mount 已放平。
            if result is not True or self.config.get("骑乘方式") != "连续跳跃":
                return
        if replay:
            self._level_camera()

    def _mount(self):
        mode = self.config.get("骑乘方式")
        ahead = vars(self).pop("_face_first", False)         # 打群落：召之前先点一下前进，身子转到镜头那边去
        if not ahead:
            vars(self).pop("_step_aside", None)              # 只管出发那一下：半路掉下来、传送以后再召的，身子没和镜头对齐，挪出去的不是查过的那条线
        high = vars(self).pop("_summon_to", None)            # 打群落：坐骑出来以后空格接着按，一口气升到离脚下这么高，不用松开再起飞一次
        if self._in_combat():  # 战斗中上不了坐骑，导航会先步行再试
            if vars(self).get("_owner_replay"):
                return MOUNT_DENIED
            self.log_info("战斗中无法上坐骑，先步行")
            return False
        if getattr(self, "_state", None):
            self._leave_city(self._state())
        if not vars(self).get("_kibo_along"):                # 打群落带着自己的奇波飞：主人自己也不收
            self._recall_kibo()
        KiboRouteTask._see_stowed(self)
        if mode == "长按空格":
            base = float(_flight_settings(self)[mounts.SUMMON])
            hold = max(base, summon_hold(self._flight_rates.model, high)) if high else base
            longer = hold > base
            _summon_step(self)
            self.log_info("长按空格召唤坐骑" + (f"，接着升到离地 {high:.0f} 米" if longer else ""))
            if ahead:
                self._tap(self.config.get("前进键"), FACE_S)
                self.sleep(TURNED_S)
            from src.kibo.flight_motion import SUMMON_S
            risen = bool(BRISK and "_kibo_along" in vars(self) and longer and ahead and hold >= SUMMON_S + OUT_S + RISEN_S and KiboRouteTask._look_region(self) is not None)
            swift = bool(BRISK and "_kibo_along" in vars(self) and ahead and not longer and KiboRouteTask._look_region(self) is not None)          # 群落循环、头顶有树升不高的：坐骑一出来就照样使劲压两回再抬，不停在那里反复看压没压到底（12-29 实机，低着头看了九秒草地）
            watched = bool(BRISK and "_step_aside" in vars(self))               # 有地方可挪的才提前松手
            def meanwhile():
                if watched:
                    self.sleep(SUMMON_S + OUT_S)
                    if self._wheel_hud() == "步行":
                        self.sleep(AGAIN_S)
                        if self._wheel_hud() == "步行":
                            raise _NoMount
                if risen:
                    KiboRouteTask._level_rising(self, -OUT_S if watched else SUMMON_S)
            try:
                held = self._tap("space", hold, **({"meanwhile": meanwhile} if watched or risen else {}))
            except _NoMount:
                again = KiboRouteTask._beside(self)
                return self._mount_failed(MOUNT_FAILED, hud="步行") if again is None else again
            if longer:
                base = min(held or hold, hold)           # 高度照真按了多久算；电脑卡住、切出去等着的不算
                self.sleep(0. if risen else GLIDE_S)     # 松手以后还要往上滑一小段：画面在动，放平镜头那一步看不出压没压到底，会从头再压一遍（12-23 实机，多花两秒）
            if swift:
                KiboRouteTask._level_rising(self, -OUT_S)
                risen = True
            if not ((longer or swift) and self._mounted() is True):              # 按得久的，松手时早就认出骑上了，不用再等
                self.sleep(.3)
                if self._cannot_mount_here():
                    again = KiboRouteTask._beside(self)
                    return self._mount_failed(MOUNT_DENIED) if again is None else again
                story = vars(self).get("_mount_fail_streak", 0) > 0 and KiboRouteTask._story_told(self)       # 那一句只亮两三秒，等断定没骑上就看不到了
                self.sleep(.6)
            else:
                story = False
            # 骑乘状态来自定位线程，比画面慢半拍（测试安装 2026-12-10：0.9 秒时还没更新，整段被误判跳过）：最多再等 3 秒。
            walking, until = 0, time.monotonic() + 4.
            for _ in range(6):
                if self._mounted() is True:
                    break
                if "_step_aside" in vars(self) and time.monotonic() < until:          # 打群落：右下连着两眼还写着步行的那几行，就是没召出来，不等满；「上马中」、认不出的照旧等
                    walking = walking + 1 if self._wheel_hud() == "步行" else 0
                    if walking == 2 and self._mounted() is not True and (again := KiboRouteTask._beside(self)) is not None:
                        return again
                self.sleep(.4 if walking else .5)
            if self._mounted() is not True:
                # 小地图认不出这只坐骑、但右下提示已是飞行中：只能飞的坐骑暂不支持（主人 2026-12-10），
                # 不能当成窄缝反复「下马→召唤」（新号实测无限循环）。连续两次都这样才下结论。Claude
                if (hud := self._wheel_hud()) == "空中":
                    self._unknown_air = getattr(self, "_unknown_air", 0) + 1
                    if self._unknown_air >= 2:
                        self._unknown_air = 0
                        raise RuntimeError("认不出当前坐骑的骑乘状态（右下提示是飞行中，但定位模块没认出骑乘）："
                                           "请在骑乘轮盘里换一只坐骑再开跑，并把截图反馈给作者")
                return self._mount_failed(MOUNT_FAILED, story, hud)
            self._unknown_air = 0
            self._mount_fail_streak = 0
            self._rode = True
            if self._mounted() is True:
                self._summon_held = base                 # 坐骑出来以后空格还按着，人已经被带高了一截，高度账要从那里算起
                # 不切换坐骑或自动选择失败时，只能靠右下的提示认它能不能跑（2026-12-10 新号实测）。空格按得久，能跑能飞的也一出来就在天上
                # （12-08、12-09 的旧日志 20 次全是这样）：没见过它落地的先当只能飞，老的下探要用；落了地写着「双击起飞」再改过来（_landed）
                hint = self._wheel_hud()
                if hint == "地面":
                    KiboRouteTask._can_run(self)
                elif hint == "空中" and getattr(self, "_fly_only", None) is not False:
                    self._fly_only = True
                if getattr(self, "_flight", None):
                    self._flight.awaiting_takeoff = False
                    self._flight.height = 0.
                    self._flight.level = self._flight.last_anchor = self._flight.anchor_time = None
                    # 传送/下马后召唤坐骑一定在地面附近（主人 2026-12-08）：算一次触地，重置触地校准计时
                    self._flight.grounded = getattr(self._flight, "grounded", 0) + 1
                    self._flight.ground_time = time.monotonic()
                direction = vars(self).get("_route_direction")
                spun = direction.spun if direction else 0.
                offset = self._align_mount_camera()
                if ahead and offset is None:             # 刚对齐过：小地图箭头就是镜头的方向，只差上面这一步自己转的。不说的话，起飞转过去以后箭头晚半秒才跟上，会当成没转、再转一遍
                    offset = direction.spun - spun if direction else 0.
                if direction:
                    direction.reset(offset=offset)
                if longer and not risen:
                    self._level_tries = HIGH_TRIES
                self._level_camera(**({"risen": True} if risen else {}))
                return True
            return MOUNT_FAILED
        elif mode == "连续跳跃":
            count = max(1, int(self.config.get("连续跳跃次数")))
            _summon_step(self)
            self.log_info(f"连续跳跃 {count} 次上空中坐骑")
            for _ in range(count):
                self._tap("space", 0.08)
                self.sleep(float(self.config.get("跳跃间隔(秒)")))
        else:
            return
        self.sleep(0.6)
        if self._mounted() is not True:
            return MOUNT_FAILED
        if direction := vars(self).get("_route_direction"):
            direction.reset()
        if getattr(self, "_flight", None):
            self._flight.height = 0.
            self._flight.level = self._flight.last_anchor = self._flight.anchor_time = None
        return True

    def _beside(self):
        """群落循环：这里召不出坐骑（贴着树、石头），挪几步再召一回，返回那一回怎么样。没给办法的（跑图、捡蛋）、挪不开的是 None。一程只挪一次。"""
        step = vars(self).pop("_step_aside", None)
        if step is None or not step():
            return None
        self.log_info("这里召不出坐骑，挪开几步再召")
        self._face_first = True
        return KiboRouteTask._mount(self)

    MOUNT_FAIL_LIMIT = 5
    NEVER_RODE = 3                      # 一次都没骑上过的，三回就停。我们自己的日志里约 430 回召唤，连着三回没成的只有 6 回

    def _story_told(self, frame=None):
        """画面上有没有「请继续推进主线任务」：主线没做到能用大地图、坐骑的地方，再试多少次都一样。frame 不给就现看一眼。
        这一趟骑上过坐骑的不看，他的主线早就做到了；左边任务追踪那一块也不看，那里什么字都可能有。认错了一停就是整趟。"""
        if vars(self).get("_rode"):
            return False
        from src.kibo.channel.scenes import TRACKER
        if frame is None:
            frame = KiboRouteTask._fresh_look(self)
        return frame is not None and "继续推进主线" in KiboRouteTask._words(self, frame, but=TRACKER)

    def _never_rode(self):
        """这一趟按足了空格、坐骑一回都没出来过：说给他听的话。骑上过、没召过的是空的。"""
        if vars(self).get("_rode") or not vars(self).get("_no_mount"):
            return ""
        name, now = "空中骑乘快捷操作", vars(self).get("_settings_now") or {}         # 只认这一趟看到的：上一趟可能是别的号、别的桌面
        return tested.stop_mount(server_trial.real(self), None if name in (vars(self).get("_settings_old") or ()) else now.get(name), game_locale.written(self))

    def _mount_failed(self, result, story=False, hud=None):
        """连续召唤失败太多次就停跑并说明原因，避免「步行退出→召唤」无限循环。story：刚才看见要他先做主线。hud：右下的提示写着什么。"""
        self._mount_fail_streak = getattr(self, "_mount_fail_streak", 0) + 1
        if result != MOUNT_DENIED and self._mount_fail_streak >= 2 and (story or KiboRouteTask._story_told(self)):       # 游戏说了这里不能骑的，不是主线的事
            KiboRouteTask._pause_here(self, tested.STOPS["story"])
        if result == MOUNT_FAILED and hud in (None, "步行"):        # 写着骑乘的，是坐骑出来了、小地图没认出来
            self._no_mount = vars(self).get("_no_mount", 0) + 1
            self._walking = vars(self).get("_walking", 0) + (hud == "步行")
            if self._walking >= self.NEVER_RODE and (why := KiboRouteTask._never_rode(self)):
                # 没改过设置的都召不出来，再试多少回都一样。走着去的会卡在水边，最后只说「路上有东西挡着」（玩家 2026-12-25）
                KiboRouteTask._pause_here(self, why)
        if self._mount_fail_streak >= self.MOUNT_FAIL_LIMIT:
            self._mount_fail_streak = 0
            raise NoMount(f"连续 {self.MOUNT_FAIL_LIMIT} 次召唤坐骑都没成功：请确认「骑乘方式」与游戏设置一致，"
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

    def _see_stowed(self):
        """站在地上，亲眼看自己的奇波收好了没有，记在 _kibo_stowed：骑着投（route_catch.WAYS.ride）只认这个，骑上去以后右边就不写了。这一趟不去抓的不看。
        写着「召出奇波」才算收好。别的提示都在、就是没有这一行，连着三眼都这样，是没带奇波，也算。看不清的不算。
        三眼要隔开看：不等一下，框架给的一直是同一张画面，正好挡住、认错一个字，三眼就全一样。「星结奇波」以外还有一行带「奇波」的，是那一行没认全，不算没有。"""
        if vars(self).get("_catcher") is None:
            return
        self._kibo_stowed, without = False, 0
        for n in range(3):
            if n:
                self.sleep(.4)
            hint = self._hint_text()
            if "召出" in hint or "唤回" in hint:
                self._kibo_stowed = "唤回" not in hint
                return
            without += hint.count("奇波") < 2 and sum(word in hint for word in ("星结奇波", "动作表情", "轮盘")) >= 2
        self._kibo_stowed = without == 3

    def _can_run(self):
        """右下写着「双击起飞」：这只坐骑能跑能飞。"""
        if getattr(self, "_fly_only", None) is not False:
            self._fly_only = False
            self.log_info("当前坐骑能跑能飞")

    def _landed(self):
        """能跑能飞的坐骑落地后，右下按键提示显示「双击空格起飞」（主人 2026-12-08）。"""
        self._ground_mount_only = False
        try:
            boxes = self.ocr(0.7, 0.5, 1.0, 0.85) or ()
            text = "".join(b.name for b in boxes)
        except Exception:
            return None
        self._hint_last = text, time.monotonic()
        if debug := getattr(self, "_debug", None):
            debug.note_boxes(self.executor._last_frame, self.executor._last_frame_time,
                             hint_boxes(boxes, ("起飞", "上升", "下降", "高度", "跳跃", "疾跑", "奔跑")))
        hint = mounts.flight_hud(text, allow_short=True)
        if getattr(self, "_game_lang", None) in game_locale.SERVERS and hint in (None, "上马中"):
            if text and "_feedback_sessions" in vars(self):
                self._feedback("hint_unknown")
            if _foreign_flight_hud(self, getattr(self.executor, "_last_frame", None), text):
                return False
        if hint == "地面":
            KiboRouteTask._can_run(self)
            return True
        if hint == "空中":
            return False
        if hint == "陆行":
            self._ground_mount_only = True
            return True
        return None

    def _book_hooks(self, current, ledger, flight, state):
        """扫图账的三个钩子。current() 是眼前这条路线；捡蛋从站着的地方出发时还没有路线，也就没有账可断、可记。"""
        def book(act):
            if (route := current()) is not None:
                act(ledger(route.region))

        def ground_scan(sample, teleport=False):
            if (route := current()) is None:
                return
            if sample.region == route.region:
                self._observe_landing(ledger(route.region), flight, route.region, state, teleport)
            else:
                flight.bound.invalidate()
        self._ground_scan = ground_scan
        self._coverage_break = lambda: book(lambda it: it.interrupt(time.monotonic()))
        self._coverage_ascent = lambda now: book(lambda it: it.invalidate_carry(now))

    def _observe_landing(self, book, flight, region, state, teleport=False):
        """停稳后每半秒复核落地和定位；跨层目标使用与飞行相同的判据。"""
        book.interrupt(time.monotonic())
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
                    or self._holding or not (teleport
                        or fix.mounted is True and self._landed() is True)
                    or dist((start.x, start.y), (fix.x, fix.y)) * fix.m_per_px > 5):
                book.interrupt(time.monotonic())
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
        if getattr(self, "_fly_only", None) is not False and _hangs(self):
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
            # 先当只能飞的那些，老的下探靠读数归零、画面停住认落地，人其实还在飞：右下写着「双击起飞」才双击。
            # 骑着开跑、还不知道的照旧直接双击：整图回放一个点都没跳的那几趟就是这样飞的，要改得重新试飞
            landed = True if confirmed and getattr(self, "_fly_only", None) is not True else self._landed()
            if landed is None:
                return KiboRouteTask._unread_takeoff(self, flight, now)
            self._unread = None
            transfer = getattr(self, "_transfer_takeoff", False) is True
            self._transfer_takeoff = False
            if landed is False and not getattr(flight, "awaiting_takeoff", False):
                self._landed_tries = 0
                return False
            spot = (getattr(sample, "region", None), getattr(sample, "x", None), getattr(sample, "y", None))
            scale = getattr(sample, "m_per_px", None) or 1.
            if landed:
                self._takeoff_lift = None                    # 还在地上：上一下没飞起来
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
                    self._takeoff_lift = summon_climb or None        # 骑乘状态、右下的提示都慢半拍，这一拍多半认不出来，下一拍还要用
                    self.sleep(0.8)
                else:
                    self.log_info("坐骑落地在跑，双击空格起飞")
                    KiboRouteTask._double_tap(self, flight)
                    self._transfer_takeoff = transfer
                if self._landed() is not False or self._mounted() is not True:
                    return False
            self._takeoff_claim = (time.monotonic(), *spot)
            self._landed_tries, self._summon_held = 0, vars(self).pop("_takeoff_lift", None)      # 起飞那一下人已经被带高了一截，和 _mount 一样告诉高度账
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
                offset = self._align_mount_camera()
                if direction := vars(self).get("_route_direction"):
                    direction.reset(offset=offset)
                self._align_after_mount = False
            self._level_camera()
            return True
        finally:
            self._landed_check = 0 if retry_immediately else time.monotonic() + (AIR_LOOK_S if getattr(self, "_fly_only", None) is True else 1.5)
            self._taking_off = False
            if resume:
                self._hold_forward(True)

    def _double_tap(self, flight):
        self._last_takeoff_method = "双击"
        self._require_front()
        if isinstance(flight, FlightHeight):
            flight.bound.integrate(1.2, flight.up, flight.down)
        # 间隔 0.1 秒时第二下还没离地就按了，几乎全失败（2026-12-09：57 次落地 52 次只能重新召唤）
        self.send_key("space", down_time=.06)
        time.sleep(_flight_settings(self).get(mounts.GAP, .5))
        self.send_key("space", down_time=.06)
        self.sleep(.8)
        self._takeoff_lift = DOUBLE_TAP_S

    def _unread_takeoff(self, flight, now):
        """落过地、正等着起飞，右下的提示却认不出来（草地、雪地上字看不清，别的分辨率字太小）。以前一声不吭站满三分钟。
        先等一阵，看得见技能栏（照键帽的样子认，不靠读字）再照落地的办法双击；几次都认不出，就当这里飞不起来，传送走。只双击，不按 T：说不准是不是已经飞起来了，在天上下坐骑会掉下去。"""
        if getattr(flight, "awaiting_takeoff", False) is not True:
            self._unread = None
            return False
        since, tries = vars(self).get("_unread") or (now, 0)
        self._unread = since, tries
        if now - since < UNREAD_S:
            return False
        read = (vars(self).get("_hint_last") or ("",))[0][:40]
        if tries >= UNREAD_TRIES:
            flight.takeoff_blocked, self._unread = True, None
            self.log_info(f"起飞试了 {tries} 次，右下角的提示一直认不出来（读到的是「{read}」），换传送点")
            return False
        self._unread = now, tries + 1
        self._hold_forward(False)
        self._require_front()
        frame = self.next_frame()
        if frame is None or not self._world_hud(frame):          # 多半弹着认不出的框，空格会按在它上面
            self.log_info(f"等着起飞，右下角读到的是「{read}」，技能栏也没看到，这一次不按键")
            return False
        self.log_info(f"等着起飞，右下角读到的是「{read}」，认不出来，照落地的办法双击空格")
        KiboRouteTask._double_tap(self, flight)
        return False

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
        direction = getattr(nav, "direction", None)
        intent = direction.correct(sample.heading) if direction else None
        if (frame is None or self._loading_screen(frame) or not probe.safe_ahead(sample, areas, points, intent=intent)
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
            self._last_touch_scale = sample.m_per_px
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

    def _nearest_boss(self, region, x, y, scale):
        """最近的地区首领：(米, (x, y))。只查随包点位，不读画面。"""
        if vars(self).get("_bosses") is None:
            from src.kibo import susu
            from src.kibo.sweep_store import region_index
            data = susu.load()
            self._bosses = {r: [(p.x, p.y) for p in region_index(data, r).points if p.category == "地区首领"]
                            for r in REGION_NAMES}
        bosses = self._bosses.get(region) or ()
        if not bosses or not scale:
            return None
        boss = min(bosses, key=lambda b: dist(b, (x, y)))
        return dist(boss, (x, y)) * scale, boss

    def _owner_near_boss(self, sample):
        if vars(self).get("_bosses") is None:
            from src.kibo import susu
            from src.kibo.sweep_store import region_index
            data = susu.load()
            self._bosses = {r: [(p.x, p.y) for p in region_index(data, r).points if p.category == "地区首领"]
                            for r in REGION_NAMES}
        if any(dist((sample.x, sample.y), boss) * sample.m_per_px <= BOSS_AVOID_M
               for boss in self._bosses.get(sample.region, ())):
            self.log_info("回放：附近有地区首领，跳过落地校准")
            return True
        return False

    def _learn_replay_stuck(self, position):
        touch = vars(self).get("_last_touch_spot")
        if not (vars(self).get("_owner_replay") and touch and position and position[0] == touch[0]):
            return
        if not 0 <= time.monotonic() - touch[3] <= 90:
            return
        scale = vars(self).get("_last_touch_scale")
        if not (scale and scale > 0 and dist(position[1:], touch[1:3]) * scale <= 60):
            return
        add_probe_avoid(*touch[:3])
        self._last_touch_spot = None
        if debug := vars(self).get("_debug"):
            debug.avoid += (touch[:3],)
        self.log_info("下探落地后起飞被卡：记下这个下探点，以后附近不再下探")

    def _owner_touch(self, nav):
        """回放持续偏高（主人 2026-12-12：飞太高扫不到特殊奇波）：原地降到落地，再按录制的起飞高度重新升起。
        建筑/陡崖禁飞区、水面、战斗中不做。返回是否做了下降。"""
        flight = nav.flight
        sample = nav.state()
        region = sample.region
        if (flight is None or getattr(self, "_transfer_pending", False) or not sample.located or not region
                or not sample.m_per_px or self._in_combat()):
            return False
        if KiboRouteTask._owner_near_boss(self, sample):
            return False
        if probe_avoided(region, sample.x, sample.y, sample.m_per_px) or over_water(region, sample.x, sample.y):
            return False
        calibrating = getattr(nav, "owner_calibrating", False) is True
        if calibrating and sample.mounted is not True:
            return False
        if not calibrating:
            self.log_info("回放：持续偏高，原地降到落地再重新起飞（回到录制时的高度）")
        self._hold_forward(False)
        self.sleep(1.)  # 等惯性滑行停下，下探要求原地不动
        sample = nav.state()
        if (not sample.located or sample.region != region or not sample.m_per_px
                or getattr(self, "_transfer_pending", False) or self._in_combat()
                or KiboRouteTask._owner_near_boss(self, sample)
                or probe_avoided(region, sample.x, sample.y, sample.m_per_px)
                or over_water(region, sample.x, sample.y)):
            self._hold_forward(True)
            return False
        if calibrating:
            if sample.mounted is not True:
                self._hold_forward(True)
                return False
            self.log_info(f"回放：定距落地校准（第 {nav.owner_cal_count + 1} 次，里程 {nav.owner_progress * sample.m_per_px:.0f} 米）")
        if self.config.get(GRID_LANDING_GUARD) is True:
            owner_route = getattr(nav, "owner_route", None)
            if owner_route is None:
                self._hold_forward(True)
                raise RuntimeError("三维落点校验缺少当前路线")
            landing = self._grid_landing_review(owner_route, sample,
                                                index=getattr(nav, "remaining_index", None))
            if (landing is None and not self._grid_is_unavailable(sample.region)) or (
                    landing is not None and landing.status != "accepted"):
                self._hold_forward(True)
                return False
        # 停稳后的定位。下降到树荫下时定位可能已经冻结。
        origin = (region, sample.x, sample.y)
        scale = sample.m_per_px
        result, held, sample = self._descend_probe(nav, sample, region)
        if calibrating:
            drop = held * flight.down
            if result == "下探已触地":
                self.log_info(f"落地校准：下降 {held:.2f} 秒触地，原先约高 {drop:.1f} 米")
            else:
                reason = "按满未触地" if result == "下探未触地" else "下探中断"
                self.log_info(f"落地校准：下降 {held:.2f} 秒，{reason}")
            if nav.record_flight:
                nav.record_flight(calibrate_held=held, calibrate_drop_m=drop, calibrate_result=result)
        if result in ("下探已触地", "下探未触地"):
            # 未触地 = 按满仍未认出落地，按在地面附近处理。
            flight.ground_time = time.monotonic()
            flight.grounded += 1
            flight.height = 0.
            nav.takeoff_pending = True
            if result == "下探已触地":
                self._last_touch_spot = (*origin, time.monotonic()) if calibrating else None
                self._last_touch_scale = scale
                self._takeoff_if_landed(sample, confirmed=True)
        else:
            if calibrating and result == "下探中止" and held > 0:
                rise = min(nav.owner_cal_goal, drop)  # Claude #121：中止下探按校准目标回升（无读数 10 米），不再固定 22 米
                before = flight.height
                # 按秒数爬的升幅要和记账一致：贴地档回放原地爬按实测倍率（审查 2026-12-22）
                nav._climb(rise / (flight.up * flight.climb_gain * hover_gain(nav)), hover=True)
                self.log_info(f"落地校准中断：已降 {held:.1f} 秒，回升 {flight.height - before:.1f} 米")
            self._hold_forward(True)
        return held > 0

    def _descend_probe(self, nav, sample, region, point=None, probe=None, areas=None, points=None, on_frame=None):
        replay = getattr(nav, "owner_replay", False) is True
        if replay and KiboRouteTask._owner_near_boss(self, sample):
            return "下探中止", 0., sample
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
        calibrating = stationary and getattr(nav, "owner_calibrating", False) is True
        fly_only = getattr(self, "_fly_only", False) is True
        if calibrating or fly_only:
            from src.kibo.descent_stall import DescentStall
            stall = DescentStall(static_ok=stationary)
        if fly_only:
            from src.kibo.speed_gauge import SpeedStop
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
                frame = self.next_frame()
                if hasattr(recorder, "save_probe_burst"):
                    recorder.save_probe_burst(recorder.probe_count)
                recorder.save_probe_frame(frame, recorder.probe_count)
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
        deadline = pressed + (12. if calibrating else PROBE_MAX_SECONDS if stationary else min(PROBE_MAX_SECONDS, PROBE_DEPTH_M / flight.down))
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
                drift_m = None
                if valid and stationary:
                    # 记录相对于松开前进、等待惯性结束后标定点的真实判定值。
                    # 越界时仍立即中止，不额外等待战斗识别。
                    drift_m = dist(origin, (sample.x, sample.y)) * sample.m_per_px
                    if not drift_m <= 5:
                        why = f"偏离标定点 {drift_m:.2f} 米"
                    else:
                        why = "战斗" if self._in_combat() else ""
                    valid = not why
                elif valid:
                    if not hover:
                        nav.direction.observe(nav.clock(), sample, self._holding)
                        intent = nav.direction.correct(sample.heading)
                    x, y = sample.x - origin[0], sample.y - origin[1]
                    along = max(0., (x*dx + y*dy) / length)
                    off = dist((x, y), (along*dx/length, along*dy/length)) * sample.m_per_px
                    # 悬停下探靠惯性滑过航点不要紧，只看是否偏离航线（20:11 实跑 0.9 秒就因过点中止）
                    why = ("过点" if along >= length and not hover else f"偏离 {off:.0f} 米" if off > 40 else
                           # 悬停不前进，前方禁飞区只在开始下探前查一次（20:51 实跑原地下降 1.1 秒就因此中止）
                           "前方禁飞" if not hover and not probe.safe_ahead(sample, areas, points, intent=intent) else
                           "战斗" if self._in_combat() else "")
                    valid = not why
                if valid and replay and KiboRouteTask._owner_near_boss(self, sample):
                    valid, why = False, "附近有地区首领"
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
                        turn = cruise_turn(angle_diff(bearing(sample.x, sample.y, point.x, point.y), intent))
                        if turn:
                            nav._turn(turn)
                    landed = self._landed()
                    if gauge is not None and landed is not True and gauge.update(frame, time.monotonic()):
                        landed = True  # 只能飞的坐骑：按住下降键时速度读数归零 = 贴地
                        self.log_info("速度读数归零，判定已贴地（只能飞的坐骑）")
                    if stall is not None and landed is not True and stall.update(frame, time.monotonic()):
                        landed = True  # 只能飞的坐骑：画面两侧背景停止下移 = 贴地
                        self.log_info("落地校准：画面停滞，判定已贴地" if calibrating else "画面停止下降，判定已贴地（只能飞的坐骑）")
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
                                          **({"probe_drift_m": drift_m, "probe_reject": why or None}
                                             if calibrating else {}),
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
                sens = KiboRouteTask._view(self).yaw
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
        """抬头低头。正数=低头。"""
        push_view(self._child, 0, dy, sleep=self.sleep, ready=self._require_front)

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
            replace_json(out / "samples.json", rows, indent=1)
            self.log_info(f"低头测高实验结束：{len(rows)} 组，保存在 {out}")

    def _climb_pair(self, nav, sample):
        region = sample.region
        origin = sample.x, sample.y
        rows = []
        heading = reference_end = takeoff = None
        sensitivity = KiboRouteTask._view(self).yaw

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
                offset = self._align_mount_camera()
                start = settle()
                xy = start.x, start.y
                if dist(origin, xy) * start.m_per_px > 15 or start.heading is None:
                    raise RuntimeError("起点偏离或朝向未知，停止对照")
                yaw = (start.heading + (offset or 0.)) % 360
                if heading is None:
                    heading = yaw
                self._pixels(angle_diff(heading, yaw) * sensitivity)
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
                        offset = self._align_mount_camera()
                        self._pixels(angle_diff(bearing(*turn_xy, *xy), turn.heading + (offset or 0.))*sensitivity)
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
                return offset
            if previous is not None and abs(offset) >= previous - 5:
                break
            previous = abs(offset)
            self._pixels(-max(-50., min(50., offset))*KiboRouteTask._view(self).yaw)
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
        if SNACKS_OUT.search(text) and not vars(self).get("_snacks_told"):
            self._snacks_told = True
            self.log_info("零食袋空了，坐骑会越飞越慢，请补料理", notify=True)
        if re.search(r"(饱腹|食物|饲料|口粮).{0,9}(不足|耗尽|用完|为零|为0|已空)|没有.{0,5}(食物|饲料|口粮)|饱腹值[:：]?0(?![0-9])", HOME_HUNGRY.sub("", text)):
            self.info_set("跑图状态", "坐骑食物或饱腹不足，已暂停")
            self.log_info("坐骑食物或饱腹不足，已暂停跑图", notify=True)
            raise LaunchPaused("坐骑饱腹不足")
        fed = "吃掉" in text and "恢复" in text and "饱腹" in text
        if fed and not self._fed_notice:
            self.log_info("坐骑已食用背包食物并恢复饱腹值")
        if text and not (fed or refused):
            self._feedback("toast")
        self._fed_notice = fed

    def _recall_kibo(self, *, observe=False):
        """上坐骑前把跟随的奇波召回：飞行时它会挡镜头、挡画面识别。最多试两次。返回它是不是不在身边了。"""
        for _ in range(2):
            if not self._kibo_summoned():
                return True
            self.log_info("身边有跟随的奇波，按 Z 召回")
            if observe:
                _observe_recall(self, "z", "唤回奇波", .8)
            else:
                self._tap("z", 0.08)
                self.sleep(0.8)
        if self._kibo_summoned():
            self.log_info("奇波召回失败，继续上坐骑")
            return False
        return True

    def _cannot_mount_here(self):
        try:
            text = "".join(b.name for b in self.ocr(0.3, 0.08, 0.7, 0.17) or ())
        except Exception:
            return False
        denied = "无法" in text and ("坐骑" in text or "无法骑乘" in text and server_trial.real(self) in game_locale.SERVERS)
        if denied:
            self.log_info(f"游戏提示：{text}")
        if text and not denied:
            self._feedback("toast")
        return denied

    def _full_regions(self, current_region):
        """整图模式要跑的区域。两图都跑时先跑人所在的图。"""
        if plan := vars(self).get("_replay_plan"):
            return [plan[0]]
        if (day := vars(self).get("_day")) and day.runs:
            return list(day.runs)
        choice = self.config.get("整图地图")
        if choice == BOTH_MAPS and isinstance(order := vars(self).get("_map_order"), tuple) and order:
            return list(order)
        if choice == BOTH_MAPS:
            return sorted(FULL_REGIONS.values(), key=lambda r: r != current_region)
        return [FULL_REGIONS[choice]]

    def _first_seg(self):
        """第一张图从第几段起，后面的图都从头。"""
        if vars(self).get("_from_top"):         # 设置里的数超过了段数
            return 1
        day = vars(self).get("_day")
        return day.seg if day and day.runs else max(1, int(self.config.get("从第几段开始")))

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
        from src.kibo.run_index import same_set
        for region in regions:
            if optimizer.apply(region):
                self.log_info(f"{REGION_NAMES[region]}的路线已按跑图录像优化（绕开常卡住的地方）")
        for later in regions[1:]:
            optimizer.start(later)
        self._from_top = False
        dead = []                                # 连着没飞成的几段，各是什么缘故
        start = KiboRouteTask._first_seg(self)
        for i, region in enumerate(regions):
            if i:
                if optimizer.apply(region):
                    self.log_info(f"{REGION_NAMES[region]}的路线已按录像优化好，换上新路线")
                elif optimizer.busy(region):
                    self.log_info(f"{REGION_NAMES[region]}的路线还在后台优化，这次先用现有路线")
            if i:
                KiboRouteTask._new_day(self, region)
            files = self._full_segments(region)
            skip = start - 1 if i == 0 else 0
            if (count := vars(self).get("_recount")) is not None:
                count(region, files)
            if not files and self.config.get(LEFT_ONLY) is True:
                KiboRouteTask._nothing_left(self, region)
                continue
            if not files:
                raise ValueError(f"{REGION_NAMES[region]}只有 0 段")
            if skip >= len(files):                  # 1.0.x 存着的旧数，那时分的段多
                self.log_info(f"{REGION_NAMES[region]}只有 {len(files)} 段，没有第 {start} 段，从头开始", notify=True)
                self._from_top, skip = True, 0
            elif skip and not vars(self).get("_replay_plan") and not same_set(region, files):
                self.log_info(f"{REGION_NAMES[region]}的路线重新排过，和上次分的段不一样，从头开始", notify=True)
                self._from_top, skip = True, 0
            for k, path in enumerate(files[skip:], skip + 1):
                self._stuck_row = None           # 上一段末尾被困的几回，不算在这一段头上
                try:
                    result = KiboRouteTask._through_break(self, lambda: run_segment(region, k, len(files), path))
                except (RuntimeError, ValueError, OSError, CaptureException, CaptureBusyException,
                        WaitFailedException, VisionError) as error:
                    if pending := getattr(self, "_segment_failed", None):
                        pending(region, str(error))
                    if isinstance(error, Rejoined) or KiboRouteTask._recover_game(self, f"{REGION_NAMES[region]}第 {k}/{len(files)} 段"):
                        try:
                            self._stuck_row = None
                            result = run_segment(region, k, len(files), path)
                        except (RuntimeError, ValueError, OSError, CaptureException, CaptureBusyException,
                                WaitFailedException, VisionError) as again:
                            self._note_skip(f"{REGION_NAMES[region]} 第 {k}/{len(files)} 段（重开游戏后）", str(again))
                            result = None
                        if result is False:
                            return False
                        continue
                    self._note_skip(f"{REGION_NAMES[region]} 第 {k}/{len(files)} 段", str(error))
                    if isinstance(error, (NoHeadway, NoMount)):
                        dead.append(type(error))
                        same = dead[-2:] == [type(error)] * 2
                        if same and isinstance(error, NoHeadway) and KiboRouteTask._map_may_differ(self, region):
                            same = False
                            if len(dead) < DEAD_LEGS:
                                self.log_info("游戏更新过，这一带可能改了，先跳过，接着飞下一段", notify=True)
                        if same or len(dead) >= DEAD_LEGS:
                            why = (f"连着 {len(dead)} 段都被地形困住，或者没召出坐骑" if not same else
                                   "连着两段召唤坐骑都没成功" if isinstance(error, NoMount) else "连着两段都被地形困住，传送了几回也没往前走")
                            self.log_info(f"{why}，先暂停跑图。" + (
                                "请看看骑乘轮盘里装的是不是能飞的坐骑，坐骑饿了没有" if isinstance(error, NoMount) else
                                "请看一眼游戏：按键管不管用，小地图清不清楚") + "，再点开始", notify=True)
                            KiboRouteTask._jot(self, KiboRouteTask._clues(self))
                            self._gave_up = why
                            return False
                        continue
                    dead.clear()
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
                            self._stuck_row = None
                            result = run_segment(region, k, len(files), path)
                        except (RuntimeError, ValueError, OSError, CaptureException, CaptureBusyException,
                                WaitFailedException, VisionError) as error:
                            self._note_skip(f"{REGION_NAMES[region]} 第 {k}/{len(files)} 段（自救后重试）", str(error))
                            result = None
                        if result is False:
                            return False
                        continue
                    if self._transfer_failures >= 5:
                        self.log_info("连续五次传送失败，暂停跑图", notify=True)
                        self._gave_up = "连续五次传送失败"
                        return False
                    continue
                finally:
                    _end_transfer_window(self)
                    if getattr(self, "_save_coverage", None):
                        self._save_coverage(region)
                if result is False:
                    return False
                dead.clear()
            optimizer.start(region)  # 这张图刚跑完：用这次录像在后台优化，下次开跑换上
        return True

    def _real_ground(self, region):
        """贴地开着时，这张图的真实地面，不管和游戏是不是同一版；贴地没开、没有数据是 None。条件和 _attach_terrain 一样，问的也是同一份。"""
        if not self.config.get("地形提前爬升", True) or self.config.get(FOLLOW_SWITCH) is not True:
            return None
        from src.kibo.terrain_floor import CLEARANCE_M
        try:
            clearance = min(80., max(5., float(self.config.get(FOLLOW_CLEARANCE, CLEARANCE_M))))
        except (TypeError, ValueError):
            clearance = CLEARANCE_M
        return KiboRouteTask._ground_by_age(self, region, clearance)[0]

    def _ground_by_age(self, region, clearance):
        """(这张图的真实地面, 和游戏是不是同一版)：old 对不上，abroad 外服、没核对过，对得上是空的。不是同一版的飞高一点。"""
        from src.kibo import game_version
        from src.kibo.exact_ground import ground_for
        ground = ground_for(region, clearance)
        if ground is None:
            return None, ""
        age = (("" if game_version.ground(KiboRouteTask._foreign(self)) == "same" else "abroad") if KiboRouteTask._abroad(self) else
               "" if game_version.outdated(ground.data.version) is None else "old")
        extra = vars(self).get("_ground_extra") or 0.               # 路上真的量出来对不上的，核对过的那一版也听它的
        need = (max(clearance, ROUGH_CLEARANCE_M) + extra if age else clearance + extra * KiboRouteTask._abroad(self)) + (vars(self).get("_ground_lens") or 0.) + BLIND_SPEED_M * speed_gauge.blind()
        if need != clearance and (higher := ground_for(region, need)) is not None:      # 内存不够、正在重装，高一点的那份做不出来的，用手上这份
            ground = higher
        return ground, age

    def _map_may_differ(self, region):
        """游戏更新过，这张图可能和我们的资料不一样。只用来决定连着两段被困要不要停，飞多高不问它。认不出版本的、出错的是假。"""
        if not SKIP_WHEN_UPDATED:
            return False
        try:
            if lang := KiboRouteTask._foreign(self):
                return game_version.ground(lang) != "same"
            seen = game_version._seen().get(servers.CN)
            if seen and time.time() >= UPDATED_AT and (seen.get("seen_at", 0) < UPDATED_AT or seen["version"] <= BEFORE_UPDATE):
                return True
            return KiboRouteTask._ground_by_age(self, region, ROUGH_CLEARANCE_M)[1] == "old"
        except Exception:
            return False

    def _will_fly_exact(self, region):
        """这一趟在这张图是不是真的按真实地形飞（和 _attach_exact 一样，地形是上一版的也照飞）。不是的话，自动排好的路线飞不准。"""
        return KiboRouteTask._rides(self) and KiboRouteTask._real_ground(self, region) is not None

    @staticmethod
    def _on_terrain(nav, route):
        """规划的、画的路线没有录过升降。这一趟真能按真实地形飞，就带上 replay，高度全归真实地形管；不带的话只照地图颜色认山，
        看见前面有崖就升，不看限高，山多的地方一路顶到上面去（用户反馈 2026-12-24）。
        没有真实地形的绝不能带：照回放飞、又没有地形可照，一次都不会升。所以问导航，不看设置：地形开跑时就接好了，设置半路上还能改。"""
        if route.replay or route.actions or route.source == MESH_SOURCE or not KiboRouteTask._exact_ready(nav, route.region):
            return route
        return replace(route, replay=True)

    @contextmanager
    def _low_lap(self, nav, route):
        """规划的、画的路线飞一圈：真按真实地形飞的，传送以前就要知道，镜头才会低着头，选传送点、进场才不查老的障碍图。和补漏（_backfill_point）一样。"""
        low = route.replay and KiboRouteTask._exact_ready(nav, route.region)
        self._exact_region, self._by_terrain = route.region if low else None, low
        try:
            yield low
        finally:
            self._exact_region, self._by_terrain = None, False

    def _no_ground(self, region):
        """这张图的地形数据为什么用不上：none，用得上是空的。和游戏不是同一版也照用。不管贴地开没开。
        只看清单，不展开、不读：关着贴地的人，数据还没读进来，飞在半路上读要卡住好几秒。"""
        from src.kibo import game_data
        return "" if any(region in data["regions"] for _, _, data in game_data.packages(game_data.ROOT)) else "none"

    def _why_not_low(self, nav, route, low):
        """这一程没贴着真实地形飞的缘故，low（真贴着）的是空的。编号就是首页那句 state.high.*。
        骑没骑、开没开都问导航，不看设置：半路上改了设置，这一趟也不认。「没开」排在数据后面：没有数据的，打开了也还是飞得高。"""
        if low:
            return ""
        if getattr(nav, "flight", None) is None:
            return "foot"
        if why := KiboRouteTask._no_ground(self, route.region):
            return why
        if route.source == MESH_SOURCE or KiboRouteTask._exact_ready(nav, route.region):
            return "route"
        return "none" if getattr(nav, "floor_follow", False) else "off"         # 开着、数据也在，还是用不上：文件坏了

    def _say_flight_way(self, nav, route, label=""):
        """日志里写明这趟怎么飞：用户说飞得太高的时候，先要知道他贴没贴着地面。要在这一段飞起来以后叫，那时导航才知道。"""
        from src.config import version
        why = KiboRouteTask._why_not_low(self, nav, route, nav._exact() is not None)
        self.flies_high, self.flies_over = why, route.region
        kind = "自动排好的" if route.designed else "录了升降的" if route.actions else "画的" if route.source == "drawn" else "只有航点的"
        way = (f"没贴着真实地形飞：{NOT_LOW[why]}" if why else f"贴着真实地形飞，离地 {nav._exact().clearance:.0f} 米"
               + ("，地形数据和游戏不是同一版" if (rough := getattr(nav, "exact_rough", None)) and rough(route.region) else ""))
        self.log_info(f"这趟怎么飞：软件 {version}，路线来源「{'让软件规划' if self.config.get(LEFT_ONLY) is True else self.config.get('路线来源')}」（{kind}），{label or route.name}，{way}")

    def _foreign(self):
        """玩的是哪个外服，不是的空串。画面和文件有一样说是外服就算，见 server_trial.foreign。"""
        return server_trial.foreign(self)

    def _abroad(self):
        """玩的是外服。地形照用；这个服现在这一版核对过没有，问 game_version.ground。"""
        return bool(KiboRouteTask._foreign(self))

    def _wrong_server(self):
        """他在设置里选的服，和开着的游戏不是一个（文件确凿的才算）：说一声。开着的是外服的不开跑，返回真：照选错的那个服去读，坐骑会读错。
        他点过「我知道，就按我选的跑」的照跑（主人 2026-12-30：「允许玩家强制切换服务器，玩家打了补丁」）。这里不替他点：手机、外面的 AI、定时开跑都停在这里。"""
        chosen, proof = game_version.chosen(), vars(self).get("_server_proof")
        if not chosen or proof is None or not proof.sure or proof.lang in (chosen, servers.KO):
            return False
        mine, name, stop = servers.NAMES.get(chosen, "国服"), servers.NAMES.get(proof.lang, "国服"), proof.lang in servers.NAMES
        if stop and game_version.forced(proof.lang):
            self.log_info(f"玩家强制按{mine}跑，游戏文件认出是{name}")
            return False
        why = (f"你选的是{mine}，开着的游戏是{name}。请到「设置」里「是哪个服」改选{name}"
               + (f"，画面换成简体的也选它；就要照{mine}跑的，在那里点「我知道，就按我选的跑」，再点开始" if stop else "") + "。")
        self.log_info(why, notify=True)
        if stop:
            self.info_set("游戏准备", why)
        return stop

    def _say_server(self):
        """日志里写一行：哪个服、画面上是什么文字、各是怎么认出来的。外服还没数出是什么文字的，看一眼整屏再写；顺手记下来，首页那张单子写他看得到的文字。"""
        lang = server_trial.real(self)
        if lang in servers.MADE and not vars(self).get("_screen_lang"):
            KiboRouteTask._read_all(self)
        self.log_info(server_trial.line(self))
        if lang in servers.MADE:
            if "_feedback_sessions" in vars(self):
                self._feedback_session(lang)
            game_version.note_text(lang, text := game_locale.written(self))
            if said := servers.unread(lang, text[0] if text else None):
                self.log_info(f"{said}。认不出的地方，软件会停下", notify=True)

    def _job_why(self, job):
        """捡蛋、捡宝箱、打群落开飞之前问一次：这个服能不能做，不能的返回为什么（server_trial.why）。
        认不出的照旧往下走，路上认出来了再停（_egg_round、hunt_hands.run）。外服的要画面上也认出是它，没认出来的多看几眼。"""
        for again in range(5):
            KiboRouteTask._which_server(self)
            if (lang := server_trial.real(self)) not in servers.MADE or servers.gate(lang, job) == servers.SHUT:
                break
            if (screen := server_trial.shown(self, lang, job)) and screen in servers.READS.get((lang, job), (screen,)):          # 只认简体的，头一眼像日文也多看几眼：补丁常常只翻了一半
                break
            if again:
                self.sleep(.5)
            KiboRouteTask._read_all(self)
        if not (why := server_trial.why(self, job)):
            server_trial.keep_text(self, job)          # 这时候就记下：路上碰到一群名字是汉字、假名的玩家，不能又变成「游戏里有日文」
        return why

    def _read_all(self):
        """认一遍整屏的字，只为了认是哪个服。取不到画面就算了。"""
        from ok.task.exceptions import CaptureBusyException, CaptureException
        with suppress(CaptureException, CaptureBusyException):
            if (frame := self.next_frame()) is not None:
                self.ocr(frame=frame)

    def _which_server(self):
        """是哪个服。还没认出来的多看几眼，还认不出是 None。"""
        for again in range(3):
            if vars(self).get("_game_lang"):
                break
            if again:
                self.sleep(.3)
            KiboRouteTask._read_all(self)
        return vars(self).get("_game_lang")

    @staticmethod
    def _game_day():
        from src.kibo import swept
        from src.kibo.records import BEIJING
        return swept.game_day(datetime.now(BEIJING))

    def _to_see(self, region):
        """「让软件规划」这一趟在这张图上要看的（sweep_plan.Left）。跑的不是它、没排成飞的是默认路线的，是 None。"""
        return (vars(self).get("_full_sets") or (None, {}))[1].get((region, "要看的")) if self.config.get(LEFT_ONLY) is True else None

    def _new_day(self, region):
        """「让软件规划」两张图开跑时一起排好。飞第一张的时候过了凌晨 4 点，第二张昨天看过的又要看了：重新排。"""
        chosen = (vars(self).get("_full_sets") or (None, {}))[1]
        if self.config.get(LEFT_ONLY) is True and chosen.get((region, "哪天"), day := KiboRouteTask._game_day()) != day:
            for name in ("现排", "要看的"):
                chosen.pop((region, name), None)
            self.log_info(f"过了凌晨 4 点，{REGION_NAMES[region]}重新排")

    def _nothing_left(self, region):
        """「让软件规划」在这张图上没有能飞的一段。不算没跑成：从说好要跑的里拿掉，不然首页说成出了岔子。"""
        run, about = vars(self).get("_run_summary"), KiboRouteTask._to_see(self, region)
        if region in getattr(run, "planned", ()):
            run.planned = tuple(one for one in run.planned if one != region)
        if about is None or not about.unseen:
            return self.log_info(f"{REGION_NAMES[region]}今天都看过了，没有要补的", notify=True)
        far = about.unseen - about.late
        why = ([f"{far} 处在山洞里、首领旁边，从天上看不到"] if far else []) + ([f"{about.late} 处这点时间来不及去"] if about.late else [])
        self.log_info(f"{REGION_NAMES[region]}还有 {about.unseen} 处没看过，这一趟去不了：{'，'.join(why)}", notify=True)

    def _full_segments(self, region):
        """某张图的全部分段文件：这一趟真的能按真实地形飞就用自动排好的那套，不能就用录制的（route_optimizer.pick）；
        随包的都没有时，源码环境用 tools/plan_full.py 生成。"""
        if plan := vars(self).get("_replay_plan"):
            return list(plan[1]) if region == plan[0] else []
        import importlib.util
        from pathlib import Path
        from src.kibo import route_optimizer, sweep_plan
        run = vars(self).get("_run_summary")
        flown_by, chosen = vars(self).get("_full_sets") or (None, {})
        if run is None or flown_by is not run:
            chosen = {}
        if region not in chosen:            # 一趟里只定一次：段数开跑时就数好了，中途数据包装好也等下一趟再换
            chosen[region] = KiboRouteTask._will_fly_exact(self, region)
        self._full_sets = run, chosen
        if (region, "现排") in chosen:       # 照扫描范围现排的也只定一次：飞到一半改了离地高度，再问就是另一套，段数对不上
            return list(chosen[region, "现排"])
        if (only := self.config.get(LEFT_ONLY) is True) and chosen[region]:
            about = sweep_plan.Left()
            chosen[region, "哪天"] = KiboRouteTask._game_day()
            left = sweep_plan.left_files(region, min(80., max(5., float(self.config.get(FOLLOW_CLEARANCE) or 15.))),
                                         float(self.config.get("规划最长(分钟)") or 20.), self.log_info, about=about)
            if left is not None:
                chosen[region, "现排"], chosen[region, "要看的"] = tuple(left), about
                return left
            self.log_info(f"{REGION_NAMES[region]}没看过的地方没排成路线，这一趟飞默认路线", notify=True)
        elif only:
            self.log_info(f"没有{REGION_NAMES[region]}的地形数据，或者没开「贴着地面飞」，没法只飞没看过的，这一趟飞默认路线", notify=True)
        root = Path(__file__).resolve().parents[2]
        folder = root / "user_data" / "routes"
        files = route_optimizer.choose(root, region, chosen[region], self.log_info, self.config.get(FOLLOW_CLEARANCE))
        if files and (sweep_plan.wanted() or only):          # 没排成的也只定一次：再问一回排成了，段数就和开跑时数的对不上
            chosen[region, "现排"] = tuple(files)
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

    def _ensure_located(self, state, first_wait=None, retry_wait=15.0, required=True, going_to=None):
        """开跑前自动取得定位：先等实时定位；等不到就开关一次游戏地图再等、往前挪几步再等。
        仍失败时：required 就报错；否则返回 False（整图模式会打开地图直接传送到起点）。
        going_to：反正能传送到这张图的起点，就不在原地挪来挪去；大地图标题写着别的图时马上去传送。
        first_wait 不给的照 LOCATE_S。地图还在读的不算在里面：读好了从头数，最多另等 LOCATE_LOAD_S 秒。"""
        def wait(seconds, loads=0.):
            looks = left = int(seconds / .5) + 1
            for _ in range(looks + int(loads / .5)):
                if state().located:
                    return True
                loading = loads and getattr(vars(self).get("_route_locator"), "status", "") == "正在加载地图"
                left = looks if loading else left - 1
                if not left:
                    break
                self.sleep(.5)
            return False

        if wait(1):
            return True
        self.log_info("正在自动定位（首次加载地图约需十几秒）…")
        if not wait(LOCATE_S[bool(going_to)] if first_wait is None else first_wait, LOCATE_LOAD_S if first_wait is None else 0.):
            self.log_info("还没定位上：自动打开一次游戏地图再关上")
            self._require_front()
            self.send_key("m")
            self.sleep(1.5)
            for look in range(OPEN_LOOKS):              # 开得慢的，标题还没出来就去关，会当成没开、一下不按：地图随后打开，一直盖着小地图
                if look:
                    self.sleep(.6)
                try:
                    frame = self.next_frame()
                    if frame is None or self._map_title_visible(frame):          # 一张新画面都没有的，再等也看不到别的
                        break
                except Exception:
                    break
            shown = self._map_region() if going_to else None
            self._close_map_ui()
            self.sleep(1)
            if shown and shown != going_to:
                self._cross_target = going_to
                self.log_info(f"人在{KiboRouteTask._map_name(shown)}，要跑的是{REGION_NAMES.get(going_to, going_to)}，直接传送过去")
                return False
            located = wait(min(retry_wait, 5.) if going_to else retry_wait)
            if not located and not going_to:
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

    def _still_in_world(self):
        """人还站在大世界里吗。技能栏、小地图认出一样就算，看三眼：只看一眼技能栏会认漏（实飞 2026-12-23），一个蛋就放过了。
        菜单、商城、大地图上两样都没有，不会往那些页面里多按一下。"""
        from bsm.calibrate import detect_minimap
        for attempt in range(3):
            if attempt:
                self.sleep(.3)
            frame = self.next_frame()
            if frame is not None and (self._world_hud(frame) or detect_minimap(frame) is not None):
                return True
        return False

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
        """开跑时若地图/世界地图界面还开着（左上角有「…地图」标题），按 Esc 关掉；认不出就不按，免得打开主菜单。
        等级面板也关：它盖着地图，标题认不出来，不关的话后面每一次传送都打不开地图（2026-12-30 实飞，一张图后面几段全跳过了）。
        按一次就看着它收，没收完不再按：收得慢的时候多按一下，正好把主菜单叫出来，后面几次传送都打不开地图。"""
        pressed = late = False                  # late：有一下等满了都没反应。后来才见效的话，再按的那一下就会叫出主菜单
        for _ in range(4):
            try:
                visible = self._map_title_visible()
                level = not visible and KiboRouteTask._level_open(self)
            except Exception:
                return
            if not visible and not level:
                break
            if self._require_front() is True:
                continue
            panel = atlas = False
            try:
                if visible:
                    panel, atlas = bool(self._panel_visible(self.frame)), KiboRouteTask._on_atlas(self, self.frame)
            except Exception:
                pass
            self.log_info("等级面板开着，按 Esc 关闭" if level else "地图界面还开着，按 Esc 关闭")
            self.send_key("esc")
            pressed = True
            shut = KiboRouteTask._map_shut(self, (bool(visible), bool(level), panel, atlas))
            if shut:
                break
            late = late or shut is None
        if pressed:
            KiboRouteTask._shut_menu(self, MENU_LOOKS if late else 1)

    def _on_atlas(self, frame):
        """左上角写的是「世界地图」：那一页按 Esc 只退回大地图，两页都算有标题，要分开认。"""
        from src.kibo.teleport import normalized_title
        return "世界地图" in normalized_title("".join(str(b.name) for b in self.ocr(0, 0, .25, .085, frame=frame) or ()))

    def _map_shut(self, before):
        """按了 Esc 以后看着它收：收干净了是真；只退了一层、地图还在的是假；等满了还是老样子的是 None。
        before：按以前是什么样（标题在不在、等级面板在不在、右边的详情在不在、是不是「世界地图」那一页）。
        只收掉上面那一层的（详情、等级面板、世界地图），地图还在，马上回去按下一次。头一眼隔 0.6 秒：收得快的，走得不比以前睡满 1.2 秒早多少，游戏来得及听下一个键。"""
        last, same = None, 0
        for look in range(CLOSE_LOOKS):
            self.sleep(.3 if look else .6)
            try:
                frame = self.next_frame()
                shown = frame is not None and bool(self._map_title_visible(frame))
                now = shown, frame is not None and not shown and KiboRouteTask._level_open(self), shown and bool(self._panel_visible(frame)), shown and KiboRouteTask._on_atlas(self, frame)
            except Exception:
                return True
            last, same = now, same + 1 if now == last else 1
            if same >= 2 and now != before:
                return not (now[0] or now[1])
        return None

    def _shut_menu(self, looks):
        """关地图时多按了一下 Esc，把主菜单叫出来了：再按一次关掉。底下那一排入口认出四样才算，别的页面不按。菜单的字也可能晚出来，最多看 looks 眼。"""
        from src.kibo.game_launcher import MENU_WORDS
        frame = None                                     # 头一眼看手上这一张
        while looks > 0:
            looks -= 1
            try:
                names = {str(b.name).strip(" ·•∙.。・-—") for b in self.ocr(0, .88, 1, .98, frame=frame) or ()}
            except Exception:
                return
            if len(names.intersection(MENU_WORDS)) < 4:
                if looks:
                    self.sleep(.5)
                    frame = self.next_frame()
                continue
            if self._require_front() is True:            # 等他回来过，先前看到的不算数
                looks, frame = max(looks, 1), self.next_frame()
                continue
            self.log_info("关地图时多按了一下，主菜单开了，按 Esc 关闭")
            self.send_key("esc")
            self.sleep(1.2)
            return

    def _level_open(self):
        """大地图左上角点出来的等级面板，是不是正开着。「掉落奖励」那几样看得到看不到不一定，认这两样。"""
        text = "".join(str(b.name) for b in self.ocr(.3, .45, .7, .86) or ())
        return "敌人等级" in text and "平均资质" in text

    def _map_region(self):
        """大地图顶上写的是哪张图；软件还没有的图是 ELSEWHERE，读不出来返回 None。"""
        try:
            text = "".join(str(b.name) for b in self.ocr(.35, 0, .65, .1) or ())
        except Exception:
            return None
        found = [region for region, name in REGION_NAMES.items() if name in text]
        if not found and any(name in text for name in NEW_NAMES if name not in REGION_NAMES.values()):
            return ELSEWHERE
        return found[0] if len(found) == 1 else None

    def _note_region(self):
        """读一眼大地图顶上的图名，读到了记下来：人就在那张图上。"""
        shown = KiboRouteTask._map_region(self)
        if shown is not None:
            self._shown_region = shown
        return shown

    @staticmethod
    def _map_name(region):
        return REGION_NAMES.get(region, "别的地图")

    def _switch_spot(self):
        """大地图右下角「世界地图」那几个字在哪（0–1）：多了筛选开关，按钮可能挪地方。看三眼没认准的，用一直点的那个位置。"""
        from src.kibo.channel.scenes import SWITCH_ZONE
        from src.kibo.teleport import normalized_title
        for look in range(3):
            if look:
                self.sleep(.3)
            frame = self.next_frame()
            if frame is None:
                continue
            found = [b for b in self.ocr(*SWITCH_ZONE, frame=frame) or () if normalized_title(b.name).strip("·•∙.。・-—") == "世界地图"]
            if len(found) == 1:
                h, w = frame.shape[:2]
                return (found[0].x + found[0].width / 2) / w, (found[0].y + found[0].height / 2) / h
        return .93, .958

    def _open_region(self, region):
        """大地图已打开：点「世界地图」，再点目标地图名（文字识别找位置）。"""
        name = REGION_NAMES[region]
        if not self._map_title_steady():
            raise RuntimeError("未确认地图标题，暂不切换区域")
        self._require_front()
        spot = KiboRouteTask._switch_spot(self)
        self._require_front()
        self.click(*spot, after_sleep=1.5)
        text = ""
        for look in range(WORLD_LOOKS):
            frame = self.next_frame()
            if frame is None or not self._map_title_visible(frame):
                self.sleep(.5)
                continue
            h, w = frame.shape[:2]
            read = self.ocr(frame=frame) or ()
            boxes = [b for b in read if name in b.name]
            low = [b for b in boxes if b.y + b.height / 2 >= .1 * h]       # 顶上那一处是标题：世界地图还没出来时，写的是现在这张图
            if low or boxes and look >= 2:
                b = (low or boxes)[0]
                self._require_front()
                self.click((b.x + b.width / 2) / w, (b.y + b.height / 2) / h, after_sleep=2)
                self._wait_still()  # 切区域有缩放动画，动画没停时拖动地图没反应
                return
            text = "、".join(str(b.name) for b in read)
            self.sleep(.7)
        self._feedback("world_map", frame)
        KiboRouteTask._still(self, "world_map_missing", frame)
        self.log_info(f"世界地图上没找到「{name}」，读到的是「{text[:200]}」")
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
            self._main_beat = time.monotonic()
            idle = KiboRouteTask._hands_off(self) and (not self._game_front() or KiboRouteTask._window_out(self))         # 正问着他：不看月卡（那要画面，会等游戏回来），也不等他
            if idle:
                _check_route_active(self)
            else:
                self._refresh_guard()
            self._serve_ai()
            if debug := getattr(self, "_debug", None):
                live.publish(lambda: debug.snapshot(self))
            if KiboRouteTask._on_pause(self) or self._took_over and not idle and not self._game_front():
                self._wait_front()
            left = end - time.monotonic()
            if left <= 0:
                return True
            time.sleep(min(left, .05))
            self.executor.check_enabled(check_pause=False)

    def _serve_ai(self):
        """处理外面的 AI 发来的命令。软件自己正借着手做事（_lent_hands、RouteHands.lent），半路等窗口的时候也会走到这里：
        那件事不是 AI 的，先收起来再处理，完了还回去。不收的话，外服只许软件自己按的那几下，AI 也按得出去。"""
        if self._ai_on:
            lent = {name: vars(self).pop(name) for name in ("_job", "_want", "_counts") if name in vars(self)}
            try:
                op = self.ai_serve()
                if op in ("mouse", "drag", "move", "key", "down", "up", "click"):
                    self._vh_prev = self._vh_dir = None
                    if direction := vars(self).get("_route_direction"):
                        if op in ("mouse", "drag", "move"):
                            direction.reset()
                            self._vh_turn = time.monotonic()
                        else:
                            direction.interrupt()
            except Exception as error:
                self.log_info(f"处理 AI 命令出错：{error}")
            finally:
                vars(self).update(lent)

    def _force_release(self, key):
        """ok 的 send_key_up 在游戏不在前台时会被直接丢掉，这里绕过检查直接松键。"""
        if self._child is not None:
            self._child.call("key_up", key=str(key))
            return
        if KiboRouteTask._let_go(self, key):
            KiboRouteTask._note_key(self, key, False)
        else:
            self.send_key_up(key)

    def _let_go(self, key):
        """不管游戏在不在前面，直接松开。返回松成了没有。"""
        try:
            controller, parsed = self.executor.interaction._key_controller(key)
            with KiboRouteTask._forward_lock(self):
                controller.release(parsed)
            return True
        except Exception:
            return False

    def _lift_stopped(self, key):
        """整个软件停着的时候，别的线程替主线程松键。不走框架的 send_key_up：停着时它也睡，看门狗那条线睡进去，就没人替它接着跑了。
        主线程可能正拿着锁睡在里面，锁也不能死等。"""
        lock = KiboRouteTask._forward_lock(self)
        if not lock.acquire(timeout=.5):
            return
        try:
            if KiboRouteTask._let_go(self, key):
                KiboRouteTask._note_key(self, key, False)
                if key == self.config.get("前进键"):
                    self._lifted = True          # 主线程回来，_hold_forward 会重新按下
        finally:
            lock.release()

    def _release_forward_hard(self):
        """结束时确保游戏收到松开前进键：在前台就补按一下再松开，不在前台就直接松。"""
        key = self.config.get("前进键")
        _rest_motion(self)
        with KiboRouteTask._forward_lock(self):         # 等「松一下再按」那条线把手上这一下做完，不然它那一按会落在下面这一松的后面
            self._holding = False
        try:
            if self._game_front() and getattr(self, "enabled", True):
                self.send_key_down(key)
                time.sleep(.05)
                self.send_key_up(key)
            else:
                self._force_release(key)
        except Exception as error:
            self.log_info(f"松开前进键失败：{error}")

    def _grid_is_unavailable(self, region):
        return region in getattr(self, "_grid_unavailable_regions", ())

    def _mark_grid_unavailable(self, region):
        unavailable = vars(self).setdefault("_grid_unavailable_regions", set())
        unavailable.add(region)
        notified = vars(self).setdefault("_grid_unavailable_notified", set())
        if region not in notified and KiboRouteTask._real_ground(self, region) is None:        # 有真实地形的，没有三维网格不影响
            notified.add(region)
            name = REGION_NAMES.get(region, region)
            self.log_info(
                f"本机没有{name}这张地图的三维地形数据，本趟按原来的方式飞，不影响跑图。",
                notify=True,
            )

    def _grid_context(self, region):
        """加载当前版本网格，并缓存同一轮只读上下文。"""
        if region in self._grid_contexts:
            return self._grid_contexts[region]
        try:
            from src.kibo import susu
            from src.kibo.patrol_mesh.apc_flight import Hold
            from src.kibo.patrol_mesh.apc_local import VERSION, load
            folder = Path(__file__).resolve().parents[2] / "user_data" / "terrain_local" / VERSION
            catalog = getattr(self, "_grid_catalog", None)
            if catalog is None:
                catalog = self._grid_catalog = susu.load()
            terrain = load(folder, region, catalog)
            context = (terrain, tuple(getattr(terrain, "volumes", ())))
        except (OSError, Hold):
            self._mark_grid_unavailable(region)
            self._grid_contexts[region] = None
            return None
        except (ValueError, KeyError, TypeError, ImportError) as error:
            # 数据在但读坏了，不算「没有数据」，照旧报错停下。
            raise RuntimeError(f"三维保护无法加载{REGION_NAMES.get(region, region)}网格：{error}") from error
        if not context[1]:
            self._mark_grid_unavailable(region)
            self._grid_contexts[region] = None
            return None
        self._grid_contexts[region] = context
        return context

    def _attach_terrain(self, nav, entry_smoke):
        """「地形提前爬升」开着时把三维地形接到导航上。贴地离地高度只在贴地开关打开时生效，
        默认档仍按 30 米（审查 2026-12-21：原来贴地的 15 米漏进了默认档，且整个会话只取一次）。"""
        self._watch_ready = self._hold_hook = self._slip_hook = self._stall_hook = self._roof_near = None    # 同一次会话里先开后关：上次挂的不能留着
        if not self.config.get("地形提前爬升", True) or entry_smoke:
            return
        from src.kibo.terrain_floor import CLEARANCE_M, make_builder

        def terrain(region):
            context = self._grid_context(region)
            return context[0] if context else None

        def rejoin_rise(region, a, b):
            context = self._grid_context(region)
            return _rejoin_rise(context[0], a, b) if context else None

        follow = self.config.get(FOLLOW_SWITCH) is True
        clearance, extras = CLEARANCE_M, {}
        if follow:
            extras = dict(steep_extra=FOLLOW_STEEP_EXTRA_M, fill_extra=FOLLOW_FILL_EXTRA_M)
            try:
                clearance = min(80., max(5., float(self.config.get(FOLLOW_CLEARANCE, CLEARANCE_M))))
            except (TypeError, ValueError):
                clearance = CLEARANCE_M
        builders = getattr(self, "_floor_builders", None)
        if builders is None:
            builders = self._floor_builders = {}
        key = (clearance, follow)
        if key not in builders:  # 每种设置每张图只取一次网格，各段共用
            builders[key] = make_builder(terrain, clearance=clearance, **extras)
        nav.rejoin_rise = rejoin_rise
        nav.floor_profile = builders[key]
        nav.floor_follow = follow
        if follow:
            KiboRouteTask._attach_exact(self, nav, clearance)

    def _attach_exact(self, nav, clearance):
        """贴地开关打开、本机有数据包时，改按真实地形飞（docs/spec/exact-terrain-flight.md）。
        没有数据包时 exact_source 返回 None，导航照原来的网格剖面飞。"""
        from src.kibo import game_version
        from src.kibo.flight_rates import FlightRates
        from src.kibo.speed_gauge import read_speed
        flight = getattr(nav, "flight", None)
        if flight is None:
            self.log_info("这趟不骑坐骑，在地上走：真实地形用不上，也不量离地多高。想飞的话，把界面切到「进阶」，在「自动跑图」里把「骑乘方式」改成「长按空格」。")
            return
        told, self._ground_extra = [], 0.

        def source(region):
            """这张图的真实地面。游戏更新过、和数据包不是同一版也照用，飞高一点，说一声（主人 2026-12-24：不要让游戏更新就用不了）。"""
            ground, age = KiboRouteTask._ground_by_age(self, region, clearance)
            newer = game_version.outdated(ground.data.version) if ground is not None and age == "old" else None
            if newer is not None and newer > int(ground.data.version) and not told:
                told.append(newer)
                self.log_info("游戏更新过了，地形资料还是上一版的，照样贴着地飞，飞高一点。地图要是有改动，可能会撞上新加的东西", notify=True)
            return ground
        if vars(self).get("_flight_rates") is None or speed_gauge.blind() or self._flight_rates.store is None:
            self._flight_rates = FlightRates(store=None if speed_gauge.blind() else FLIGHT_RATES_FILE)        # 读不出速度的服改不过来：上一趟、别的服骑的是哪一类，不能照用
        self._flight_rates.sure = False          # 每趟开头重新亲眼认一次是哪一类坐骑：用户可能换了一只
        nav.flight_rates, nav.flight_keys = self._flight_rates, KiboRouteTask._open_flight_keys(self)
        nav.fix_age = lambda fix: None if not getattr(fix, "fix_at", None) else max(0., time.time() - fix.fix_at)
        nav.exact_source = source
        nav.exact_rough = lambda region: KiboRouteTask._ground_by_age(self, region, clearance)[1]
        nav.exact_raise = lambda: KiboRouteTask._fly_higher(self)
        nav.take_hold = self._take_hold
        nav.speed_now = lambda: read_speed(self.frame)
        nav.scene_still = KiboRouteTask._scene_still(self)
        nav.pitch_now = lambda: FLY_SHARE * KiboRouteTask._pitch_watch(self).now(KiboRouteTask._nominal_pitch(self))
        nav.nest_height = KiboRouteTask._nest_height(self, nav)
        nav.summoned = lambda: vars(self).pop("_summon_held", None)
        nav.exact_touch_ok = lambda x, y: KiboRouteTask._exact_touch_ok(self, nav, x, y)
        nav.exact_level_sure = lambda: time.monotonic() >= (vars(self).get("_level_doubt") or 0.)     # 镜头仰着时推算的高度不准，不能闭着眼飞
        nav.exact_leveled = lambda: None if (at := vars(self).get("_leveled_at")) is None else (at, time.monotonic() - at)
        nav.exact_rates_new = lambda: KiboRouteTask._rates_new(self)
        nav.exact_sky_stop = lambda: KiboRouteTask._lens_stuck(self)
        self._ground_again = lambda: setattr(nav, "_exact_cache", None)
        nav.exact_leave_ground = lambda: KiboRouteTask._leave_ground(self)
        nav.exact_allowed = lambda a, b: KiboRouteTask._exact_allowed(self, nav, a, b)
        nav.exact_record = lambda **fields: self._recorder.flight(**fields) if getattr(self, "_recorder", None) else None
        self._watch_ready = lambda: nav._exact() is not None
        self._hold_hook, self._stall_hook, nav.exact_holds = nav.exact_during, nav.exact_froze, True
        self._slip_hook = getattr(nav, "exact_slipping", None)
        self._roof_near = nav.exact_roof_near

    def _lens_stuck(self):
        """镜头放不平，传送过也一样：停下这一趟，不带着仰着的镜头往前飞。"""
        self.log_info(LENS_STUCK, notify=True)
        raise LaunchPaused("镜头放不平")

    def _fly_higher(self):
        """路上两处量出来的高度都和地形对不上（ground_doubt）：游戏真的改过那里。这一趟再飞高一点，照样贴着地飞。"""
        self._ground_extra = ROUGH_MORE_M
        self.log_info(f"路上量出来的高度和地形数据对不上，这次更新多半改过地形。这趟再飞高 {ROUGH_MORE_M:.0f} 米。", notify=True)

    def _nest_height(self, nav):
        """奇波蛋测高（nest_gauge）接到导航上：每张图建一个，看的是现在的画面，看到什么都写进记录。只是帮手，出错就不再用，照常飞。"""
        gauges = vars(self).setdefault("_nest_gauges", {})

        def ask(x, y, scale, t, guess, sigma):
            ground = nav._exact()
            if ground is None:
                return None
            data = ground.data
            if data.region not in gauges:
                from src.kibo.nest_gauge import NestGauge
                gauges[data.region] = NestGauge(data)
            gauge = gauges[data.region]
            if gauge is None:
                return None
            try:
                got = gauge.feed(self.frame, x, y, scale, t, guess, sigma)
            except Exception as error:
                gauges[data.region] = None
                self.log_info(f"奇波蛋测高出错，这趟不用它：{type(error).__name__}")
                return None
            recorder = vars(self).get("_recorder")
            if gauge.note and recorder:
                recorder.flight(nest=dict(gauge.note), nest_at=[x, y], nest_guess=[round(guess, 1), round(sigma, 1)])
            if gauge.note.get("eggs"):
                vars(self).setdefault("_egg_looks", deque(maxlen=60)).append((data.region, (t, x, y, guess, gauge.note["eggs"])))
            return got
        return ask

    def _watch_slow_ticks(self, nav):
        """哪一拍特别慢，就在跑图记录里写下时间花在哪。升降本来就要按住几秒，也单列出来。"""
        from src.kibo.tick_timer import TickTimer
        timer = TickTimer()
        timer.attach(nav, {"state": "定位", "frame": "取画面", "cloud": "看云", "observe": "记账", "on_tick": "切人和查战斗",
                           "wall_sample": "看墙", "speed_now": "读速度", "scene_still": "看停没停", "climb": "升",
                           "cruise_descend": "降", "descend": "降", "reverse": "后退", "sleep": "等", "exact_aim": "选走法"})
        base = nav.observe

        def observe(*args, **kwargs):
            slow, recorder = timer.tick(), vars(self).get("_recorder")
            if slow and slow["一共"] < 10. and recorder is not None:      # 更久的是传送、等加载
                recorder.flight(slow_tick=slow)
            return base(*args, **kwargs)
        nav.observe = observe

    def _scene_still(self):
        """导航每一拍问一次：画面已经停住多少秒（往前飞却顶住了）。同一张画面不重复比。"""
        from src.kibo.still_watch import StillWatch
        scene, last = StillWatch(slowed=0.), [None, None]

        def ask():
            frame = self.frame
            if frame is not last[0]:
                last[:] = frame, scene.feed(frame, time.monotonic())
            return last[1]
        return ask

    def _exact_allowed(self, nav, a, b):
        """往旁边绕的点：不出边界，不进城区和禁飞区，不进首领领地。"""
        from src.kibo import boss_territory
        from src.kibo.boundary import inside
        from src.kibo.no_go import zones
        region, scale = nav.owner_route.region, nav.owner_scale
        if not scale:
            return True
        if not inside(region, b[0], b[1], scale) or any(area.crosses(a, b) for area in zones(region, scale, True)):
            return False
        cached = vars(self).get("_exact_circles")
        if cached is None or cached[0] != region:
            table = boss_territory.load(TERRITORY_FILE)
            circles = [(xy, boss_territory.radius(table, region, xy) / scale) for xy in KiboRouteTask._boss_points(self, region)]
            self._exact_circles = cached = region, circles
        return not any(dist(b, xy) <= radius < dist(a, xy) for xy, radius in cached[1])

    def _leave_ground(self):
        """点完地是不是已经在地上跑了（能跑能飞的坐骑一碰地就这样，右下马上变成「双击起飞」）。是就双击起飞，返回真。
        没当场认出飞起来也返回真：主循环停在原地接着试，这时按住空格只会跳。"""
        if self._landed() is not True:
            return False
        self._takeoff_if_landed(self._state(), confirmed=True)
        return True

    def _exact_touch_ok(self, nav, x, y):
        """能不能在这里垂直降到地面：城区、禁探点、水边、首领附近、战斗中都不降。
        水照真实地面的水面看：照地图颜色猜的那一份，新芽七百个点里多认了一百来处，一整片草地都不肯降（2026-12-23 实飞 014735）。"""
        region, scale, ground = nav.owner_route.region, nav.owner_scale, nav._exact()
        wet = over_water(region, x, y) if ground is None else ground.wet(x, y, TOUCH_DRY_M)
        if not scale or probe_avoided(region, x, y, scale) or wet or self._in_combat():
            return False
        if time.monotonic() < (vars(self).get("_level_doubt") or 0.):           # 镜头可能在看天：下降时画面不动，会当成碰到地面
            return False
        from src.kibo.no_go import zones
        if any(area.contains((x, y)) for area in zones(region, scale, ground is not None)):
            return False
        near = KiboRouteTask._nearest_boss(self, region, x, y, scale)
        return near is None or near[0] > BOSS_AVOID_M

    @staticmethod
    def _exact_height(nav, xy):
        """按真实地形飞时的 (绝对高度, 误差, 离地, 取地面高度的函数)；没有就返回 None。"""
        ground = nav._exact()
        book = getattr(nav, "owner_alt", None) if ground is not None else None
        value, sigma = getattr(book, "value", None), getattr(book, "sigma", None)
        base = ground.surface(*xy) if value is not None else None
        if base is None or sigma is None or not math.isfinite(sigma):
            return None
        return value, sigma, max(0., value - base), ground.surface

    def _show_height(self, nav, region, xy, exact, airborne=True):
        """把手上现成的高度放一份给地图画（live_height）。只是给人看：不加锁，出什么错都不碍着飞。"""
        shown = vars(self).get("_live_height")
        if shown is None:
            return
        try:
            if exact is not None:
                shown.put(live_height.of(nav, xy, exact, region))
            elif not airborne:
                shown.rest()
        except Exception:
            self._live_height = None

    def _book_while_holding(self, nav, region, book):
        """边飞边升降的键按着时主循环停着，可人照样在飞、照样看得见：拿导航刚读到的位置和推算的高度记一拍扫描账。"""
        fix = getattr(nav, "_exact_fix", None)
        if (fix is None or not fix.located or fix.region != region or fix.mounted is not True or not fix.m_per_px
                or (exact := KiboRouteTask._exact_height(nav, (fix.x, fix.y))) is None):
            return
        now, xy = time.monotonic(), (fix.x, fix.y)
        KiboRouteTask._show_height(self, nav, region, xy, exact)
        book.observe_fixed(now, xy, fix.m_per_px)
        book.observe_exact(now, xy, fix.m_per_px, exact[0], exact[1], book.replay_height(now, True, (now, exact[2])), exact[3])
        if self._recorder:
            self._recorder.flight(region=region, located_fix=True, x=fix.x, y=fix.y, exact_z=round(exact[0], 1),
                                  exact_sigma=round(exact[1], 1), w=True, held=True)

    def _exact_fields(self, nav, sample):
        """跑图记录：速度读数、按真实地形推算的高度和把握。"""
        ground = nav._exact()
        if ground is None:
            return {}
        from src.kibo.speed_gauge import read_speed
        book = getattr(nav, "owner_alt", None)
        value, sigma = getattr(book, "value", None), getattr(book, "sigma", None)
        base, age = ground.surface(sample.x, sample.y), nav.fix_age(sample) if nav.fix_age else None
        return dict(speed_cm=read_speed(self.frame), exact_z=None if value is None else round(value, 1),
                    exact_sigma=round(sigma, 1) if sigma is not None and math.isfinite(sigma) else None,
                    exact_ground=None if base is None else round(base, 1), fix_age=None if age is None else round(age, 2))

    def _leave_replay_for_backfill(self):
        """补飞按普通跑图飞：回放专用的状态（召回奇波、录制视角、不走出城）先清掉。
        回放里延后记录的最后一次扫描先记上，免得丢失（审查 2026-12-22）。"""
        pending = vars(self).get("_pending_scan")
        if pending is not None:
            service, position = pending
            service.record_scan(position)
        self._pending_scan = None
        self._owner_replay = False
        self._owner_region = self._owner_horizon = self._exact_region = None
        self._report_heights, self._report_height = [], None
        self._backfill_blocked = []  # 本轮补飞里「补飞受阻」的 (区域, 坐标)
        self._boss_looks = set()     # 本轮补飞里去看过的首领
        self._backfill_again = set()  # 本轮补飞里已经排过一遍的图

    @contextmanager
    def _out_of_replay(self):
        """半路离开回放去做别的：回放、补漏用的状态先收起来，回来原样摆回去。"""
        kept = {name: vars(self)[name] for name in OUT_OF_REPLAY if name in vars(self)}
        KiboRouteTask._leave_replay_for_backfill(self)
        self._by_terrain = self._off_bosses = False         # 飞一程（_backfill_point）完了会关掉前一个：不收起来，这一段后面就又照老的障碍图选传送点了
        try:
            yield
        finally:
            for name in OUT_OF_REPLAY:
                vars(self).pop(name, None)
            vars(self).update(kept)

    def _catcher_for(self, nav, state, fly, aside, regions, ticket, chests=()):
        """跑整张图的路上去抓特殊奇波的那一位（route_catch.Catcher）；这一趟只记不抓的是 None，说一次为什么。约定见 docs/spec/route-catch.md。
        chests 是这一趟要捡哪几张图的宝箱：选了「特殊的就抓」的，开出来的特殊宝箱怪也归它，用同一张清单。路上不去抓的只管宝箱怪，照「每天刷新」那一张清单；没点过头的不提，开出来了才说。"""
        from src.tasks import chest_hands, route_catch
        road, rare = KiboRouteTask._wants_catch(self), bool(chests) and chest_hands.mimic(self) == "catch"
        only = rare and not (road and ticket) and bool(self._chest_cards)
        if not (road or only):
            return None
        regions, ticket = (chests, self._chest_cards) if only else ([*dict.fromkeys((*regions, *chests))] if rare else regions, ticket)
        head = "开出来的特殊宝箱怪" if only else "这一趟"
        whys = {region: route_catch.why_not(self, nav, region, ticket) for region in regions}
        going = [region for region, why in whys.items() if not why]
        try:
            if going:
                purse = capture_plan.Purse(ticket, lambda: capture_plan.rules(self.config))
                catcher = route_catch.Catcher(self, nav, state, fly, aside, purse, going)
                if only:
                    catcher.only_rare, catcher.busy = True, route_catch.ERRAND
                for region, why in whys.items():
                    if why:
                        self.log_info(f"{REGION_NAMES.get(region, region)}{head}只记不抓：{why}", notify=True)
                return catcher
            why = next(iter(whys.values()), "没有要跑的图。")
        except capture_plan.Refused as refusal:
            why = str(refusal)
        except (RuntimeError, ValueError, OSError, LookupError, TypeError, AttributeError) as error:         # 去抓是顺带的，准备不好也照样跑图
            self.logger.warning(f"路上去抓特殊奇波没准备好：{error!r}")
            why = "软件没准备好，出了点岔子。"
        self.log_info(f"{head}只记不抓：{why}", notify=True)
        return None

    def _looker_for(self, nav, state):
        """跑整张图的路上，看到没看清的特殊奇波当场拐过去看的那一位（look_aside.Looker）；关着、照他自己录的线飞、没有真实地形的是 None。"""
        from src.tasks import look_aside
        if (self.config.get(LOOK_ASIDE, True) is not True or self.config.get("路线来源") != FULL_MAP or vars(self).get("_replay_plan")
                or not getattr(nav, "floor_follow", False)):
            return None
        return look_aside.Looker(self, nav, state)

    def _wants_catch(self):
        from src.tasks import route_catch
        return catch_skips.READY and not KiboRouteTask._abroad(self) and self.config.get("路线来源") == FULL_MAP and self.config.get("发现后") == route_catch.GO

    def _jobs(self, first, day, ticket):
        """这一趟要做哪几件事，开跑前照它核对游戏里的设置。路上真的会去抓的、开出来的特殊宝箱怪会去抓的（点过头、有一张图落得了地）才加上自动星结：
        只记不抓的人改过星结键也不碍事，不能拦着他不让跑。"""
        from src.tasks import chest_hands, route_catch
        after = (first == game_settings.RUN and self.config.get(EGGS_AFTER) is True, False) if day is None else (day.egg, day.chest)
        low = lambda regions: any(KiboRouteTask._will_fly_exact(self, region) for region in regions)
        catches = (first == game_settings.RUN and KiboRouteTask._wants_catch(self) and not route_catch.not_agreed(self, ticket)
                   and low(KiboRouteTask._full_regions(self, None)))
        chests = KiboRouteTask._full_regions(self, None) if day is None and first == game_settings.CHEST else day.chest if day else ()
        if not catches and chests and chest_hands.mimic(self) == "catch":
            catches = not route_catch.not_agreed(self, ticket or self._chest_cards) and low(chests)
        return tuple(dict.fromkeys((first, *(job for job, too in zip((game_settings.EGGS, game_settings.CHEST, game_settings.CATCH), (*after, catches)) if too))))

    def _back_on_route(self, nav, route, visit, by=None):
        """抓完了：上坐骑，飞回断开时要去的那个点。上不去、连线穿过不许飞的地方返回假，和被困一样传送过去：没骑上绝不往前走，旁边都是会打人的。
        by：先飞回航线上的这一点。只是拐过去看了一眼的（look_aside）用它，断开的那一截才不会漏扫。"""
        from ok.task.exceptions import CaptureException, CaptureBusyException, WaitFailedException
        from cv2 import error as VisionError
        looked = vars(self).get("glancing") is True                  # 只是去看了一眼，没有去抓
        done = "看完" if looked else "抓完"
        self.catching, terrain = "" if looked else "正在回到路线上", vars(self).get("_by_terrain", False)
        try:
            if self._state().mounted is not True:
                for last in (False, True):
                    if KiboRouteTask._mount_up(self) is True or self._state().mounted is True:
                        break
                    if last:
                        self._diagnostic(f"{done}以后没骑上坐骑，传送过去接着跑")
                        return False
                    self.sleep(2.)                  # 刚打完那几秒游戏不让上坐骑
                nav.initial_denial = False
            if not vars(self).get("_camera_leveled"):              # 「连续跳跃」召出来的，也要自己放平
                self._level_camera()
            self._by_terrain = True                 # 会去抓的图都有真实地形，山石归它管，不照地图颜色认的老障碍图拦
            by_ground = replace(route, actions=[], heights=[], replay=True, horizon=None)          # 拐弯的那几点上没有录过的升降，按真实地形飞
            if by is not None:
                self._fly_approach(nav, by_ground, 0, by if isinstance(by, list) else [by], visit, lambda: None)
            crossed = KiboRouteTask._past_bosses(self, nav, by_ground, visit)

            def bend(bends):
                if crossed(bends):
                    raise RuntimeError("绕开禁飞区要从首领的领地里过")
                self._fly_approach(nav, by_ground, 0, bends, visit, lambda: None)
            self._check_approach(route, 0, self._state, detour=bend, strict=True)          # 人已经离开路线了：带着录制按键的，穿过不许飞的地方也不能照飞
            return True
        except (RuntimeError, ValueError, OSError, CaptureException, CaptureBusyException, WaitFailedException, VisionError) as error:
            self._diagnostic(f"{done}以后接不上原来的路线，传送过去接着跑：{error}")
            return False
        finally:
            self.catching, self._by_terrain = "", terrain

    def _past_bosses(self, nav, route, visit):
        """从这里飞回路线的直线要从首领的领地里穿过的，先拐到它旁边；拐不开就抛错。正经路线是绕开首领的，断开以后这一段没人管。
        返回一个问法：再经过这几个折点飞过去，会不会穿过领地。"""
        from src.kibo import goto
        from src.kibo.planner import flight_edge_check
        from src.kibo.teleport import METERS_PER_PIXEL
        region, goal = route.region, (route.waypoints[0].x, route.waypoints[0].y)
        scale, grounds = METERS_PER_PIXEL[region], goto._grounds(region)

        def here():
            for _ in range(6):
                if (fix := self._state()).located and fix.region == region:
                    return fix.x, fix.y
                self.sleep(.5)
            raise RuntimeError("认不出人在哪")

        def crossed(bends=()):
            way = [here(), *bends, goal]
            return any(goto._crossed(grounds, scale, a, b) for a, b in zip(way, way[1:]))
        if grounds and crossed():
            turn = goto.around(goto.Goal(region, *goal, ""), here(), lambda spot: None, flight_edge_check(region, scale, rocks=False))
            if turn is None:
                raise RuntimeError("连线要从首领的领地里过，拐不开")
            self._fly_approach(nav, route, 0, [turn[0]], visit, lambda: None)
        return crossed

    def _backfill_minutes(self, replay):
        """跑完后补飞的时限。回放路线原来一律不补（主人 2026-12-10）；贴地绕山时，
        绕开后扫不到的群落传送过去补（主人 2026-12-22：「不能靠绕山覆盖到的群落就传送过去」）。"""
        minutes = self.config.get("跑完后补飞(分钟)", 20)
        if not replay:
            return minutes
        return minutes if KiboRouteTask._should_avoid_hills(self, True) else 0

    def _should_avoid_hills(self, replay, route=None):
        """只在回放路线、贴地开关和绕开山体都打开时，开飞前挪航点。排好的整图路线已经绕过了，不再挪。"""
        return bool(replay and not (route is not None and route.designed) and self.config.get("地形提前爬升", True)
                    and self.config.get(FOLLOW_SWITCH) is True and self.config.get(AVOID_HILLS, True))

    def _boss_points(self, region):
        if vars(self).get("_bosses") is None:
            from src.kibo import susu
            from src.kibo.sweep_store import region_index
            data = susu.load()
            self._bosses = {r: [(p.x, p.y) for p in region_index(data, r).points if p.category == "地区首领"]
                            for r in REGION_NAMES}
        return list(self._bosses.get(region) or ())

    def _colony_points(self, region):
        """这张图的群落位置（几种奇波共用的位置只算一次）。"""
        from src.kibo import susu
        from src.kibo.sweep_store import region_index
        points = {(round(p.x, 1), round(p.y, 1)) for p in region_index(susu.load(), region).points
                  if p.category == "可捕捉奇波"}
        return sorted(points)

    def _reroute_limits(self, region, scale, nav=None):
        """挪航点时不能去的地方、要绕开的首领领地、要保住的群落：RerouteLimits。
        边界、禁区、地图上的建筑悬崖、内置和本机跨趟确认的卡住点，都不放航点。"""
        from src.kibo import boss_territory
        from src.kibo.boundary import inside
        from src.kibo.no_go import zones
        from src.kibo.obstacles import regional
        areas, memory = zones(region, scale), regional(region, scale)
        spots = [(float(p["x"]), float(p["y"])) for p in BUNDLED_OBSTACLES if p.get("region") == region]
        spots += [(float(p["x"]), float(p["y"])) for p in (getattr(nav, "local_obstacles", None) or ())
                  if p.get("region") == region and p.get("count", 0) >= 2]
        near = OBSTACLE_MERGE_M / scale

        def gap(p, a, b):
            dx, dy = b[0] - a[0], b[1] - a[1]
            size = dx * dx + dy * dy
            t = 0. if not size else max(0., min(1., ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / size))
            return dist(p, (a[0] + t * dx, a[1] + t * dy))

        def ok_point(p):
            return (inside(region, p[0], p[1], scale)
                    and not any(z.contains(p) for z in areas)
                    and (memory is None or not memory.contains(p))
                    and all(dist(p, q) > near for q in spots))

        def ok_leg(a, b):
            return (not any(z.crosses(a, b) for z in areas)
                    and (memory is None or not memory.crosses(a, b))
                    and all(gap(q, a, b) > near for q in spots))

        table = boss_territory.load(TERRITORY_FILE)
        keep_out = [(bx, by, boss_territory.radius(table, region, (bx, by))) for bx, by in self._boss_points(region)]
        keep_near = [(cx, cy, COLONY_REACH_M) for cx, cy in self._colony_points(region)]
        return RerouteLimits(ok_point, ok_leg, keep_out, keep_near)

    def _avoid_hills(self, route, label, nav=None):
        """贴地飞行时，开飞前把这一段的航点往旁边挪开山体和首领领地。出任何问题都保持原路线。"""
        try:
            from src.kibo.teleport import METERS_PER_PIXEL
            ground = nav.exact_source(route.region) if KiboRouteTask._exact_ready(nav, route.region) else None
            context = self._grid_context(route.region) if ground is None else (None,)
            if not context:
                return
            scale = METERS_PER_PIXEL[route.region]
            limits = self._reroute_limits(route.region, scale, nav)
            moved, far = _avoid_hills(route, context[0], limits.ok_point, limits.ok_leg, limits.keep_out,
                                      limits.keep_near, ground=ground)
        except Exception as error:
            self.log_info(f"{label}：绕开山体没有算成，沿用原路线（{type(error).__name__}）")
            return
        if moved:
            self.log_info(f"{label}：{moved} 个航点往旁边挪开了山体和首领领地，最远挪 {far:.0f} 米")

    def _owner_side_selector(self, region, origin, scale, directions, distance_m):
        """为原回放侧绕提供只读网格筛选，不产生额外输入。"""
        from src.kibo.recovery_detour import make_owner_selector
        context = self._grid_context(region)
        if context is None:
            return None
        terrain, volumes = context
        selector = make_owner_selector(
            terrain, volumes,
            stopped=lambda: bool(getattr(getattr(self, "_stop_event", None),
                                         "is_set", lambda: False)()),
        )
        return selector(region, origin, scale, tuple(directions), distance_m)

    def _grid_landing_review(self, route, sample, index=None):
        """用同版原始网格检查独立定位及当前线段邻域，不确认触地。"""
        if self.config.get(GRID_LANDING_GUARD) is not True or not getattr(sample, "located", False):
            return None
        from src.kibo.landing_guard import review_landing
        context = self._grid_context(sample.region)
        if context is None:
            return None
        terrain, volumes = context
        points = tuple((float(p.x), float(p.y)) for p in route.waypoints)
        if not points:
            raise RuntimeError("三维落点校验没有路线点")
        origin = (float(sample.x), float(sample.y))
        if index is None:
            index = min(range(len(points)), key=lambda i: dist(origin, points[i]))
        if type(index) is not int or not 0 <= index < len(points):
            raise RuntimeError("三维落点校验缺少当前路线索引")
        result = review_landing(terrain, volumes, origin, points, index,
                                enabled=True, max_distance_m=30.0,
                                stopped=lambda: bool(getattr(getattr(self, "_stop_event", None), "is_set", lambda: False)()) )
        self._grid_landing_result = result
        if result.status == "rejected":
            self.log_info("三维落点校验：当前定位及同线邻点都不合格，禁止把落点当作已触地")
        elif result.status == "adjusted":
            self.log_info("三维落点校验：当前定位不合格，找到同线几何候选；仍需实际定位复核")
        else:
            self.log_info("三维落点校验：当前定位通过整盘地面、净空和连续面检查；未确认触地")
        return result

    def _grid_landing_allows_ground(self, route, sample, index=None):
        """只有当前实测点通过时才允许沿用底座的地面状态。"""
        if self.config.get(GRID_LANDING_GUARD) is not True:
            return True
        result = self._grid_landing_review(route, sample, index=index)
        if self._grid_is_unavailable(getattr(sample, "region", None) or getattr(route, "region", None)):
            return True
        return result is not None and result.status == "accepted"

    def _wait_front(self):
        self._fronting = True                    # 等的时候里面别再转进来等一遍
        KiboRouteTask._out_over(self)            # 看门狗那条线替它数的到此为止，下面自己数
        try:
            KiboRouteTask._until_front(self)
        finally:
            self._fronting = False
        KiboRouteTask._same_map(self)

    def _until_front(self):
        """游戏不在最前面，或者用户按了暂停：键都松开，停在这里等。停着的时候他可能动过，等过以后先前看到的都不算数。"""
        _rest_motion(self)
        self._kibo_stowed = False                # 停着的时候他可能自己召出来过
        held = self._holding
        self._vh_prev = self._vh_dir = None
        if direction := vars(self).get("_route_direction"):
            direction.interrupt()
        if held:
            self._holding = False                # 先记再松：不然别的线程正好在「松一下再按」，又给按回去
            self._force_release(self.config.get("前进键"))
        for key in set(vars(self).get("_pressed") or ()) - ({self.config.get("前进键")} if held else set()):      # 正按着别的键时切出去了：当场松开，不然按进他正用的程序里；高度也只算按到这一刻，不松的话，等了多久就当升了多久
            self._tap_interrupted = time.monotonic()
            self._force_release(key)
        self._aways = vars(self).get("_aways", 0) + 1
        if (leaves := vars(self).get("_leaves")) is not None:
            leaves.count += 1
        told, came, gone = False, time.monotonic(), 0

        def why():
            return ("window" if KiboRouteTask._window_out(self) else "pause" if KiboRouteTask._on_pause(self) else
                    "away" if vars(self).get("_took_over") is not False and not self._game_front() else "")
        while True:
            while waits := why():
                if waits in ("away", "window") and vars(self).get("_child") is None and (seen := kicked.sight) is not None:
                    seen.away(vars(self).get("_entered"))
                begun = time.monotonic()
                KiboRouteTask._stand(self, "window" if waits == "window" else "")          # 先前在等别的，那一句收回来：停着的时候它什么都不会做
                if waits == "away" and not told:             # 这里不看月卡：游戏不在最前面，框架不给画面，一要就卡住
                    told = True
                    self.log_info("游戏不在前台：已松开前进键，切回游戏后自动继续")
                    KiboRouteTask._jot(self, f"挡在前面的是「{pc_look.in_front() or '不知道哪个程序'}」")
                if KiboRouteTask._hands_off(self) and getattr(self.hunt, "still", True) is not False and (watch := vars(self).get("_stall")) is not None:
                    watch.beat()                             # 问着他的时候走开多久都行，不数满 3 分钟。已经叫停、点过继续的照数，不然一直等下去
                if not KiboRouteTask._on_pause(self):        # 他自己按的暂停，停多久都行
                    gone = gone + 1 if getattr(getattr(self, "hwnd", None), "exists", True) is False else 0
                    if gone * .2 >= GONE_S:
                        if waits == "window":
                            self.executor.start()            # 最小化着关掉的，框架的暂停没人解：不解开，收尾时又睡在里面
                        raise LaunchPaused("没有找到游戏窗口，游戏可能关掉了。请重新打开游戏，进到大世界，再点开始。")
                    _check_route_active(self)
                    if summary := vars(self).get("_run_summary"):
                        summary.check()
                self._serve_ai()
                time.sleep(.2)
                self.executor.check_enabled(check_pause=False)
                self._refresh_paused = vars(self).get("_refresh_paused", 0.) + time.monotonic() - begun       # 导航的钟不走这一段，不然一回来就当成困住了
            time.sleep(.5)
            if not why():                        # 半秒里又切走、窗口又出去了的，接着等
                break
        KiboRouteTask._stand(self)
        if told:
            self.log_info(f"切回来了，等了 {time.monotonic() - came:.0f} 秒，接着跑")
        vars(self).pop("_lifted", None)          # 切走的时候别的线程可能先松过一次。留着这一笔，「松一下再按」就一直不动，叫松手也当成早松了
        if held and vars(self).get("_paused") is not True:
            self.send_key_down(self.config.get("前进键"))
            self._forward_since = time.monotonic()
            self._holding = True
            KiboRouteTask._keep_forward(self)    # 切走的时候它停了。不重新起，切出去过一次以后又会按满三秒，人自己往前飞

    def _recover(self):
        if debug := getattr(self, "_debug", None):
            debug.blocked = True
        if self.config.get(GRID_RECOVERY) is True:
            region = None
            state = getattr(self, "_state", None)
            if callable(state):
                try:
                    region = getattr(state(), "region", None)
                except Exception:
                    region = None
            unavailable = self._grid_is_unavailable(region)
            if not unavailable and region:
                unavailable = self._grid_context(region) is None
            if not unavailable:
                self._release_forward_hard()
                raise RuntimeError("三维脱困方向未在原侧绕回执中确认，已停止盲目绕行")
        if KiboRouteTask._rides(self) and not self._avoid:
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
    def _boss_room(self):
        """去捡东西时，没学到领地多大的首领按多远绕。"""
        from src.kibo import boss_territory
        return boss_territory.ABROAD_M if KiboRouteTask._abroad(self) else boss_territory.DEFAULT_M

    @staticmethod
    def _boss_bar(frame):
        from src.kibo.battle.hud import boss_bar
        return boss_bar(frame)

    def _in_combat(self):
        """首领战才有顶上那条红血条。不认「Lv.」：野生奇波的名牌也这么写，飞低时会跑到画面顶上。"""
        return self._boss_bar(self.frame)

    def _combat_scan(self):
        """看画面顶部：(进了首领战没有, 「已进入XX的领地」里的 XX)。领地提示在血条下方一点，约 13% 高处。"""
        from src.kibo import boss_territory
        if self._boss_bar(self.frame):
            return True, None
        return False, boss_territory.prompt_name(b.name for b in self.ocr(.25, .02, .75, .18) or ())

    def _note_territory(self, sample, name):
        """记下在离首领多远处进了领地，下次排航线按这个半径绕开。每只首领每次任务只记一次。"""
        from src.kibo import boss_territory
        if not getattr(sample, "located", False) or getattr(sample, "region", None) is None:
            return
        found = self._nearest_boss(sample.region, sample.x, sample.y, getattr(sample, "m_per_px", None))
        if not found:
            return
        distance, boss = found
        seen = vars(self).get("_territory_seen")
        if seen is None:
            seen = self._territory_seen = set()
        if (sample.region, tuple(boss)) in seen:
            return
        seen.add((sample.region, tuple(boss)))
        try:
            changed = boss_territory.record(TERRITORY_FILE, sample.region, boss, distance)
        except OSError:
            changed = False
        self.log_info(f"已进入首领「{name}」的领地，离首领约 {distance:.0f} 米"
                      + ("，已记下，下次排航线绕开" if changed else ""))

    def _combat_tick(self, state, sensitivity):
        now = time.monotonic()
        if now < self._combat_next:
            return
        self._combat_next = now + 1.0
        combat, territory = self._combat_scan()
        if territory:
            self._note_territory(state, territory)
        if not combat:
            return
        self.log_info("进入首领战斗，背离首领跑开脱战", notify=True)
        from src.kibo import susu
        from src.kibo.sweep_store import region_index
        if self._bosses is None:
            data = susu.load()
            self._bosses = {r: [(p.x, p.y) for p in region_index(data, r).points if p.category == "地区首领"]
                            for r in REGION_NAMES}
        self._hold_forward(True)
        direction = vars(self).get("_route_direction") or MotionDirection()
        direction.interrupt()
        last = None
        deadline = now + 25
        try:
            while time.monotonic() < deadline:
                sample = state()
                direction.observe(KiboRouteTask._nav_clock(self), sample, self._holding)
                if sample.located and sample.region in self._bosses and self._bosses[sample.region]:
                    here = sample.x, sample.y
                    boss = min(self._bosses[sample.region], key=lambda b: dist(b, here))
                    heading = sample.heading
                    if (heading is None and last and last[0] == sample.region
                            and dist(last[1], here) * (sample.m_per_px or 1) >= .6):
                        heading = bearing(*last[1], *here)
                    heading = direction.correct(heading)
                    last = sample.region, here
                    if heading is not None:
                        diff = angle_diff(bearing(*boss, *here), heading)
                        if abs(diff) > 15:
                            turn = max(-90, min(90, diff))
                            self._pixels(turn * sensitivity, navigation=True)
                            direction.turn(round(turn*sensitivity) / sensitivity, KiboRouteTask._nav_clock(self))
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
        from src.kibo.kibo_marks import KiboMarks, by_eye, is_confirmed, recent_mark
        from src.kibo.records import HUNT as HUNT_SOURCE, LOOSE, source_of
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
                quality = "疑似" if not is_confirmed(mark) else "看到了它头上的标记" if mark.get("spotted") and not by_eye(mark) else "精确命中或手动确认"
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
            close = max(mark.get("precise_hits", 0), mark.get("measured", 0)) >= 2           # 不然就是照画面上它头上的标记算看到了的：先记下来，近处看准了再写一回，位置换成准的
            told = mark_id if close else (mark_id, "推的")
            if (told in recorded or not is_confirmed(mark) or not (close or mark.get("spotted"))
                    or not 0 <= now - mark["last"] <= 10
                    or dist((state.x, state.y), (x, y)) * state.m_per_px > 150):
                continue
            source = mark.get("source", "小地图图标推算")
            if summary:
                summary.maps[state.region].sightings[mark_id] = (x, y, f"精确命中或手动确认，{source}" if close else f"看到了它头上的标记，位置是推的，可能差 {mark['radius']:.0f} 米")
            # 暂停时取帧会等待，不能占着地图页也要用的记录簿锁。去重后才编码。
            frame = self.frame
            hunt = vars(self).get("hunt")       # 群落循环里新冒出来的另记一种来源：不是每天刷出来的那批，算机会时要分得开
            fresh = hunt and mark_id not in hunt.port.known and mark.get("spotted", hunt.port.opened) >= hunt.port.opened          # 开工以前照标记标的，是跑图时看到的；以后的是循环里照头上那行字标的
            record = self.book.add(state.region, x, y, route.name, HUNT_SOURCE if fresh else source_of(mark, "apmap_notice"),
                                   screenshot_factory=lambda frame=frame: KiboRouteTask._save_kibo_screenshot(self, frame),
                                   note=source, accuracy_m=mark.get("radius"), mark_id=mark_id, snap=mark.get("snap") if close else LOOSE)
            recorded.add(told)
            if recorder:
                recorder.flight(special=mark_id)          # 挂久了会抽稀旧画面，这前后几秒的留着
            if record:
                self.log_info(f"发现特殊奇波 @ ({x:.0f}, {y:.0f})，" + ("已记录" if close else f"位置是照它头上的标记推的，可能差 {mark['radius']:.0f} 米，已记录"), notify=True)
                catcher = vars(self).get("_catcher")
                stop = self.config.get("发现后") == "记录并停止" and not (catcher is not None and catcher.handles(mark))          # 开出来的特殊宝箱怪、说好去抓的：先去抓，没抓成再停
        return stop

    def _swept_start(self):
        """登记这一趟「扫过的地方」的账，大地图边飞边涂色。开不了只是少一层颜色，事后能从记录补算，不影响跑图。"""
        from src.kibo import swept
        try:
            swept.prepare(*FULL_REGIONS.values())             # 每张图约半秒，整个会话只算一次；漏了会卡在第一拍
            tracker = swept.Tracker(self._recorder.folder.name)
        except Exception as error:
            self.logger.warning(f"扫过的地方这一趟记不了：{error}")
            return
        swept.set_live(tracker)
        self._recorder.listen = tracker.feed

    def _swept_end(self):
        """记录关了以后再存。存不下来，下次翻到大地图会从跑图记录补算。"""
        from src.kibo import swept
        tracker = swept.live()
        try:
            if tracker is not None:
                tracker.save()
        except Exception as error:
            self.logger.warning(f"扫过的地方没存下来，下次从跑图记录补算：{error}")
        finally:
            swept.set_live(None)                              # 不撤掉，界面会一直当它还在跑

    def _count_eggs(self, folder):
        """这一趟路过的蛋巢哪些有蛋，从跑图记录里认出来，记进 user_data/eggs.json。认不了不影响跑图。"""
        from src.kibo import egg_sightings, range_watch
        range_watch.learn(folder)
        try:
            if grew := scan_auto.learn():
                self.log_info(grew, notify=True)
        except Exception as error:
            self.logger.warning(f"扫描范围没跟着看：{error}")
        try:
            told = egg_sightings.update(folder)
        except Exception as error:
            self.logger.warning(f"这一趟看到的蛋没记下来：{error}")
            return
        if said := "，".join(f"{REGION_NAMES.get(region, region)}看到 {has} 个蛋" for region, (has, _) in told.items() if has):
            self.log_info(f"一路上{said}")

    @staticmethod
    def _looks(marks, regions):
        """只在小地图边上看到过、但像真的特殊奇波都在哪。跑完飞过去看一眼：看到了就标上，没有就由 _recheck_marks 收掉。"""
        from src.kibo.snap import where
        return [Look(region, *where(mark["x"], mark["y"], mark.get("snap")), mark.get("id")) for region in regions for mark in marks.likely(region)]

    @contextmanager
    def _seek(self, region, point):
        """补飞的这一程是专程去看 region 上 point 那里没看清的一只（region 是空的：不是）。画面上它头上的标记当场算数；到了还看得见，就不走（_backfill_point）。"""
        if not region:
            yield
            return
        from src.kibo.kibo_marks import KiboMarks
        from src.kibo.map_service import MapService
        store = KiboMarks.shared()
        look = min(KiboRouteTask._looks(store, (region,)), key=lambda look: dist(look[1:], (point.x, point.y)), default=None)
        self._seeking = store.clock(), {"id": look and look.id}
        try:
            with MapService.looking():
                yield
        finally:
            self._seeking = None

    def _recheck_marks(self, folder):
        """跑完拿飞过的轨迹核对：只在小地图边上看到过、后来从旁边飞过又没再看到的，多半看错了，不再显示和计数。"""
        from src.kibo.kibo_marks import KiboMarks, flown
        try:
            wrong = KiboMarks.shared().recheck([flown(folder)])
        except Exception as error:               # 核对不成只是多留一个问号，不能影响收尾
            self.logger.warning(f"特殊奇波标点核对失败：{error}")
            return
        if wrong:
            self.log_info(f"有 {wrong} 处只在小地图边上闪过，后来飞近没再看到，多半看错了，不再标出来")

    def _save_kibo_screenshot(self, frame):
        import cv2
        path = self.book.path.parent / "kibo_screenshots" / f"{uuid4().hex}.jpg"
        try:
            ok, image = cv2.imencode(".jpg", frame)
            if not ok:
                raise OSError("截图编码失败")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(image.tobytes())
            return str(path)
        except (cv2.error, OSError) as error:
            self.log_info(f"特殊奇波截图保存失败：{error}")
            return ""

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

    def _backfill_tour(self, nav, region, targets, make_point):
        """漏掉的目标 {目标: (x, y)} 一起排成几程：传送到哪、怎么飞最省，绕开首领领地、禁飞区和刚卡住过的地方，进到看得见的距离就行，不飞到它头顶。
        每秒能看到最多处的先去，剩下的时间来不及的不去；四面是空气墙的先传送到首领旁边看。约定见 docs/spec/route-design.md「回头补漏」。
        返回 ([(航点, 叫什么)], {去不了的: 为什么})。没有真实地形、没排成的给 None，照原来一个一个飞。"""
        from apmap.bsm.render import METERS_PER_PIXEL
        from src.kibo import caves, route_cost, route_design, snap
        from src.kibo.planner import flight_edge_check
        from src.tasks import cave_hands
        if not KiboRouteTask._exact_ready(nav, region):
            return None
        looked, again = vars(self).setdefault("_boss_looks", set()), vars(self).setdefault("_backfill_again", set())
        try:
            left = self._run_summary.deadline - self._run_summary.clock()
            known = {place.id: place for place in snap.places(region)}
            places = [known[key] for key in targets]
            shut, been = route_design.shut_in(region, [(p.x, p.y) for p in places]), vars(self).get("_boss_seen") or {}
            looks = [(port, seen) for port, seen in shut if port not in looked and port not in been]      # 去看过一次的不再去：还没算数的是离得太远
            told = {places[k].id: "已到达，上界仍未确认" if been[port][0] else been[port][1] for port, seen in shut if port in been for k in seen}
            holes, once, version = {}, vars(self).get("_cave_swept", ()), caves.version_of(nav.exact_source(region))             # 不是墙围着的洞：没有首领能传送进去，只能从口上飞
            for k, p in enumerate(places):
                if p.id not in told and (cave := caves.way_in(region, p.x, p.y, p.z, version)) and not cave.walled:
                    if cave.name in once:
                        told[p.id] = "进洞看过了，还是没看到"
                    else:
                        holes.setdefault(cave.name, (cave, []))[1].append(k)
            rest = [p for k, p in enumerate(places) if p.id not in told and not any(k in seen for _, seen in (*looks, *holes.values()))]
            plan = None
            if rest:
                scale, stuck = METERS_PER_PIXEL[region], [at for where, at in vars(self).get("_backfill_blocked") or () if where == region]
                allowed = flight_edge_check(region, scale, rocks=False)
                doors = SimpleNamespace(points=[p for p in _transfer_data(self, region, scale)[0].points
                                                if p.region == region and p.category == "transfer"])       # 要问几百次，只读一遍点位表

                def legal(station, spot):
                    """第一个航点放在这里，软件（_select_transfer）会不会选这个传送点、从落脚处过去的连线让不让飞。"""
                    point = _ranked_transfer(self, doors, region, Waypoint(*spot), scale, allowed=allowed)
                    return point is not None and (point.x, point.y) == station.icon and allowed(station.spot, spot)
                plan = route_design.catch_up(route_cost.open_sky(region, nav.exact_source(region).clearance, avoid=[(*at, BACKFILL_CLUSTER_M) for at in stuck]), rest,
                                             left - BOSS_LOOK_S * len(looks) - sum(cave_hands.sweep_s(self, cave) for cave, _ in holes.values()), legal, closer=region in again)
        except Exception as error:
            self.log_info(f"回头补漏：没排成路线，一个一个飞过去（{type(error).__name__}）")
            return None
        looked.update(port for port, _ in looks)
        again.add(region)
        blocks, hopeless = (plan.blocks, told | {spot.key: why for spot, why in plan.missed}) if plan else ((), told)
        legs = [([make_point(*port.land)], f"漏掉的 山洞里的 {len(seen)} 处，去首领{port.name}那里看") for port, seen in looks]
        for cave, seen in holes.values():
            door = make_point(*cave.nodes[cave.mouths[0]][:2])
            door.cave = cave
            legs.append(([door], f"漏掉的 {cave.name}里的 {len(seen)} 处，飞进去看"))
        legs += [([make_point(x, y) for x, y in block.points], f"漏掉的 第 {i}/{len(blocks)} 程，从{block.station.name}出发")
                 for i, block in enumerate(blocks, 1)]
        late = sum(why == route_design.NO_TIME for why in hopeless.values())
        minutes = (BOSS_LOOK_S * len(looks) + sum(cave_hands.sweep_s(self, cave) for cave, _ in holes.values()) + sum(block.seconds for block in blocks)) / 60
        self.log_info(f"漏掉 {len(places)} 处，排成 {len(legs)} 程，约 {minutes:.1f} 分钟；去不了的 {len(hopeless) - late} 处，来不及去的 {late} 处")
        return legs, hopeless

    def _backfill_point(self, nav, route, state, visit, terrain=False, direct=False):
        """一个坐标、或者排好的一程（_backfill_tour），只尝试一次。复用传送、进场检查和导航，不进入断点重试分支。
        terrain：贴地绕山补飞时按三维地形定这一程的线和高度（_backfill_terrain），飞完还原。
        direct：离得近，从现在的地方直接飞过去；刚卡住过的话还是先传送走。"""
        from ok.task.exceptions import CaptureException, CaptureBusyException, WaitFailedException
        from cv2 import error as VisionError
        from src.kibo import caves
        from src.kibo.camera_agent import ChildInputError
        from src.kibo.no_go import in_city, walled_off
        from src.kibo.planner import flight_edge_check
        from src.kibo.teleport import lookout
        from apmap.bsm.render import METERS_PER_PIXEL
        city_hands.tidy(self, state)
        point = route.waypoints[0]
        pos = (point.x, point.y)
        port = lookout(route.region, [pos])[0] if walled_off(route.region, *pos) else None
        asked = port is not None and port in vars(self).get("_boss_looks", ())      # 排好的「到首领旁边看」：没看成的，下一遍还要去
        if port in (seen := vars(self).get("_boss_seen") or {}):
            return seen[port]
        blocked = None
        if terrain:
            blocked = vars(self).get("_backfill_blocked")
            if blocked is None:
                blocked = self._backfill_blocked = []
            scale_m = METERS_PER_PIXEL.get(route.region)
            if scale_m and not asked and any(region == route.region and dist(pos, xy) * scale_m <= BACKFILL_CLUSTER_M
                               for region, xy in blocked):
                return False, "刚才在旁边被东西挡着，先跳过"
        self._coverage_break()
        self._reset_wall()
        previous = nav.on_skip
        flight = getattr(nav, "flight", None) if terrain else None
        kept = (flight.target, nav.touch_probe) if flight is not None else None
        exact = kept is not None and KiboRouteTask._exact_ready(nav, route.region)
        def stuck_at():
            """卡在哪：一程有好几个点，记卡住的地方，不是这一程的起点。"""
            at = getattr(nav, "last_route_position", None) if len(route.waypoints) > 1 else None
            return tuple(at[1:]) if at else pos

        def lens():
            """镜头放不平才走的，不是那里过不去。"""
            return vars(nav).get("_exact_sky_out") is True

        def skip():
            if blocked is not None and not lens():
                blocked.append((route.region, stuck_at()))
            if kept is not None:
                # 顶住了：按键推算的高度不再可信，按顶住处从零算起。这个零点在空中、不是哪块地面，
                # 所以下一程一定先传送，落地后按真实地面重新定零点（审查 2026-12-22）
                flight.height = 0.
                self._backfill_relocate = True
            raise RuntimeError("路上有东西挡着")
        nav.on_skip = skip
        self._by_terrain = bool(exact)                     # 这一程的山石由地形数据管，进场、选传送点都不查老的障碍图
        before = getattr(nav, "last_route_position", None)
        try:
            self._verify_backfill_screen(self._run_summary)
            cave = getattr(point, "cave", None) or exact and caves.way_in(route.region, *pos, version=caves.version_of((source := getattr(nav, "exact_source", None)) and source(route.region)))
            if cave and cave.name not in vars(self).get("_cave_swept", ()):          # 山洞：真的飞进去看一遍，从口上出来。没飞成的，有首领的照老办法在它旁边看
                from src.tasks import cave_hands
                self._seeking = None                       # 先飞到洞口：洞里那只的标记隔着山也看得到，照着飞就离开洞口了
                why = cave_hands.sweep(self, nav, state, visit, cave, lambda door: KiboRouteTask._backfill_point(
                    self, nav, replace(route, waypoints=[door]), state, visit, terrain, direct)[1].removeprefix("已到达"))
                summary = vars(self).get("_run_summary")
                if summary:
                    summary.check()
                if not why:
                    if port is not None:
                        vars(self).setdefault("_boss_seen", {})[port] = True, "已到达"
                    return True, "已到达"
                self.log_info(f"{cave.name}没飞成（{why}）" + ("，传送到首领旁边看" if port is not None and why != cave_hands.FOUGHT else ""))
                if port is not None and why == cave_hands.FOUGHT:
                    vars(self).setdefault("_boss_seen", {})[port] = False, why       # 再去还是会打起来
                if port is None or why == cave_hands.FOUGHT:
                    return False, why
            if walled_off(route.region, *pos):
                if port is None:
                    return False, "在空气墙围住的地方里，飞不进去"
                self._backfill_relocate = True             # 站在洞里看的：看没看完，下一程都先传送走
                self._look_from_boss(nav, route, state, visit, port)
                return True, "已到达"
            if exact and in_city(route.region, *pos):
                before = no_go.solo()
                if why := city_hands.solo(self, state):
                    return False, why
                direct = direct or not before                    # 刚为它传送进城的：就从这里起飞，不再传送一遍
            if not flight_edge_check(route.region, METERS_PER_PIXEL[route.region], rocks=not exact)(pos, pos):
                return False, "边界或禁飞区限制"
            relocate, station = bool(vars(self).pop("_backfill_relocate", False)) or bool(vars(self).get("_adrift")), vars(self).pop("_by_station", None)       # station：说好点哪个首领图标传送
            if exact:
                self._exact_region = route.region  # 上坐骑时就会放平，那时就要知道镜头得低着
            if relocate or not direct:
                self._transfer(route, state, force=relocate or station is not None, **({} if station is None else dict(station=station)))
            rode = state().mounted is True or KiboRouteTask._mount_up(self)
            nav.initial_denial = rode in (MOUNT_DENIED, MOUNT_FAILED)
            if rode is not True and vars(self).get("_ride_only"):
                raise RuntimeError("坐骑叫不出来")          # 从宝箱怪旁边走开：不沿来路走出去，叫它的那边直接传送走
            if nav.initial_denial and (here := state()).located and in_city(here.region, here.x, here.y):
                city_hands.refused(self)                   # 在城里召不出坐骑，多半又成了多人模式：下一回重新看
            self._finish_transfer_timing(state)
            self._in_navigation = True
            leg, leg_visit = route, visit
            if exact:
                leg = replace(route, replay=True)  # 高度由真实地形管，直接飞过去，不用绕也不用另算巡航目标
                nav.touch_probe = None
                if not vars(self).get("_look_px") and state().mounted is True:
                    self._level_camera()           # 传送时没下坐骑，镜头还是游戏摆的；和回放一样低头，看得见地面
            plan = (KiboRouteTask._backfill_terrain(self, nav, route, state(), METERS_PER_PIXEL[route.region])
                    if kept is not None and not exact else None)
            if plan is not None:
                bends, goal = plan
                leg = replace(route, waypoints=[Waypoint(x, y, scan=False, mount=point.mount) for x, y in bends]
                              + [point])
                # 起飞升到 max(巡航目标, 保底)，巡航不会降到巡航目标 + 10 米以下：这一程的巡航目标换成三维剖面给的高度
                flight.target = max(kept[0], goal)
                nav.touch_probe = None  # 分段回放不点地；中途点地会把 flight.height 的参照换成点地处，和这一程按出发前参照算好的目标对不上
                retarget = getattr(plan, "retarget", None)
                if retarget is not None:
                    landed = [getattr(flight, "ground_time", None)]

                    def leg_visit(sample, base=visit):
                        # 中途落地、掉坐骑后重新骑乘：flight.height 改从新落地处算起，巡航目标跟着按那里的地面重算（审查 2026-12-22）
                        now = getattr(flight, "ground_time", None)
                        if now != landed[0]:
                            landed[0] = now
                            here = (sample.x, sample.y) if KiboRouteTask._confirmed_landing(sample, route.region) else None
                            new = retarget(*here) if here else retarget(None, None)
                            if new is not None:
                                flight.target = max(kept[0], new)
                                self.log_info(f"回头补漏：中途落地，按落地处地面重算巡航目标离地约 {new:.0f} 米")
                        return base(sample)
            self._check_approach(leg, 0, state, detour=lambda bends:
                nav.walk(replace(leg, source="drawn", waypoints=[
                    Waypoint(x, y, scan=False, mount=point.mount) for x, y in bends]),
                    1, leg_visit, teleported=True))
            nav.walk(leg, 1, leg_visit, teleported=True)
            if seeking := vars(self).get("_seeking"):
                from src.tasks import look_aside
                since, mark = seeking
                looker = look_aside.Looker(self, nav, state)
                looker.linger(route.region, lambda way: nav.walk(replace(leg, source="drawn", waypoints=[Waypoint(x, y, scan=False, mount=point.mount) for x, y in way]), 1, leg_visit, teleported=True),
                              leg_visit, since, looker.clock() + look_aside.STAY_S, mark)
            for _ in range(4 if len(route.waypoints) > 1 else 0):
                # 排好的一程飞到头，悬停着再看两秒：接连看够一秒半才算扫到，刚进范围就传送走等于白飞（12-22 实飞最后那处只看了 1.27 秒）
                self.sleep(.5)
                here = state()
                leg_visit(here)
                nav.observe(here, here.located and here.region == route.region, 0)
            return True, "已到达"
        except (RuntimeError, ValueError, OSError, CaptureException, CaptureBusyException,
                WaitFailedException, VisionError) as error:
            if getattr(self, "_transfer_failures", 0) >= 5:
                self._run_summary.stop("连续五次传送失败")
            if kept is not None:
                # 没飞到就停在半路，多半卡在夹角、枝叶里：旁边的目标不再试，下一个目标先传送走
                self._backfill_relocate = True
                flew = vars(self).get("_in_navigation") is True and (len(route.waypoints) == 1 or getattr(nav, "last_route_position", None) is not before)      # 没传送成的，哪儿也没飞到
                unseen = isinstance(error, (OSError, CaptureException, CaptureBusyException, WaitFailedException, VisionError, ChildInputError))      # 取不到画面、输入助手没回话，不是撞上了什么
                if asked:
                    self._boss_looks.discard(port)         # 没传送成，不算去看过，下一遍再去
                elif flew and not unseen and not lens() and (route.region, stuck_at()) not in blocked:       # 还没飞就失败的，人在上一程的末尾，那里没有卡住过
                    blocked.append((route.region, stuck_at()))
            return False, str(error)
        finally:
            KiboRouteTask._stand(self)
            self._in_navigation, self._exact_region, self._by_terrain = False, None, False
            nav.on_skip = previous
            if kept is not None:
                flight.target, nav.touch_probe = kept

    def _look_from_boss(self, nav, route, state, visit, port):
        """飞不进去的地方：大地图上点它附近的首领直接传送过去，往前挪十来米，原地转一圈看。主人 2026-12-22 提的办法。
        落点朝着首领。怯影之翼洞里最远的两处离落点 96、99 米，挪过以后都在 90 米以内；实机挪到离首领 35 米，它没有反应。
        洞里 40 米以外的，小地图上只有个方向，要靠画面上写着几米的浮标，浮标要镜头对着才看得到：只朝一边看，会漏掉身后的。"""
        from src.kibo.map_service import MapService
        here = Waypoint(*port.land, scan=False)
        self._transfer(route, state, force=True, station=SimpleNamespace(point=port, waypoint=here, scan=False))      # 转完一圈才记账，落地时先不记
        self._finish_transfer_timing(state)
        self._tap(self.config.get("前进键"), 1.5)
        self.sleep(.8)
        with MapService.looking():
            KiboRouteTask._look_round(self, nav, state, visit, port)
        vars(self).setdefault("_boss_seen", {})[port] = True, "已到达"

    def _look_round(self, nav, state, visit, port):
        """原地转一整圈，每个方向停一会儿，人不动。打起来、付费画面、叫停、发现了就停，都当场停；转完才记进扫描账。"""
        from src.kibo.kibo_marks import KiboMarks
        from src.kibo.no_go import pocket
        marks, recorder = KiboMarks.shared(), vars(self).get("_recorder")
        began, step = marks.clock(), 360. / LOOK_WAYS
        face = getattr(vars(self).get("_route_locator"), "face", None)
        for k in range(6):                                  # 定位、箭头都会断一两拍。开转以后箭头不跟着镜头动，要趁现在读准
            if k:
                self.sleep(.3)
            here = state()
            if here.located and here.heading is not None:
                break
        ahead = here.heading if here.located else None      # 刚往前走过，箭头就是镜头的方向
        if ahead is None:
            self.log_info("开始转圈看的时候没认出人朝哪边，远处的特殊奇波多半只看得到方向")
        else:
            nav.direction.yaw = ahead                       # 转到一半打起来，要知道镜头朝哪边才跑得对：箭头还指着原来那边
        try:
            for k in range(1, LOOK_WAYS + 1):
                nav._turn(step)
                if face is not None and ahead is not None:
                    face((ahead + k * step) % 360)
                if (warning := self._route_screen_warning(self.next_frame())) and "付费" in warning:
                    self._run_summary.stop(warning)
                for _ in range(LOOK_BEATS):
                    if self._in_combat():
                        vars(self).setdefault("_boss_seen", {})[port] = False, "首领打起来了，没看完"        # 再去还是会打起来
                        self._combat_next = 0.
                        KiboRouteTask._combat_tick(self, state, KiboRouteTask._view(self).yaw)
                        self._hold_forward(False)          # 脱了战就停下，不接着往前跑
                        raise RuntimeError("首领打起来了，没看完")
                    seen = state()
                    visit(seen)
                    if recorder and seen.located:
                        recorder.flight(looked=True, region=seen.region, x=seen.x, y=seen.y)       # 核对是不是看错了要用（kibo_marks.flown）；不记扫描账，还没转完
                    self.sleep(LOOK_BEAT_S)
        finally:
            if face is not None:
                face(None)
        self._ground_scan(state(), teleport=True)
        visit(state())                                      # 最后一个方向看到的，那边存下来要晚一点
        here = here if here.located else state()
        inside = pocket(here.region, here.x, here.y) if here.located else 0
        if inside and (summary := vars(self).get("_run_summary")):
            summary.afar[port.name] = sum(mark["last"] >= began and pocket(here.region, mark["x"], mark["y"]) == inside for mark in marks.likely(here.region))

    @contextmanager
    def _lent_hands(self, job="", want=(), at=None, counts=False):
        """借 AI 操控任务的出口用一下：按之前、按之后都认一遍整屏，有付费的字就不按、就退出。跑图时它在后台桌面里是只读的，用完原样还回去。
        外服一定要写明 job，在做哪件事（servers.JOBS 的编号）；want 是要按的那个词，at 在哪；counts 按下去就算试过一个了。"""
        lent = dict(_ai_child=self._child, _child_readonly=False, allow_paid=False, held=set(), cache=None, _job=job, _want=(want, at), _counts=counts)
        kept = {name: vars(self)[name] for name in lent if name in vars(self)}
        vars(self).update(lent)
        try:
            yield
        finally:
            for name in lent:
                vars(self).pop(name, None)
            vars(self).update(kept)

    def _guarded_key(self, key, *, job="", want=(), at=None, counts=False, **look):
        """会改动游戏的一下（捡起来、关掉奖励）。still=：发键之前的最后一眼，见 _execute。
        自己的桌面上，等过他切回来的就不按了：前面看清的都不作数，由捡蛋、捡宝箱重新看过再来。"""
        if KiboRouteTask._own_desk(self) and self._require_front():
            raise ValueError("刚才切出去过，没有按")
        with self._lent_hands(job, want, at, counts):
            return self._execute("key", {"key": key, "duration": .05}, None, **look)

    def _egg_trip(self, regions, nav, state, fly):
        """一张图一张图地捡。中途该停下的（风险勾取消了、画面上有付费的字、发现了就停）返回为什么。"""
        from src.kibo import egg_sightings
        from src.kibo.no_go import walled_off
        from src.kibo.run_summary import BackfillEnd
        self._backfill_blocked = []                      # 上一轮没飞到的，这一轮重新试
        regions = [region for region in regions if egg_sightings.todo(region)] or regions      # 接着捡的时候，捡完了的那张不去也不提；哪张都没有的，照样说为什么
        for _ in range(8):
            if (here := state()).located and here.mounted is not None:
                break
            self.sleep(.4)                               # 刚开始那几拍还看不出骑没骑
        if here.located and here.mounted is False:
            self._mark_teleport_ground(here)             # 第一个巢可能就在旁边，不用传送：从脚下的地面算高度
        if vars(self).get("_transfer_pending") or here.located and walled_off(here.region, here.x, here.y):
            self._backfill_relocate = True               # 补漏的时间正好在传送途中用完，旧高度不能用；或者停在空气墙围住的首领洞里，飞不出去：先传送走
        try:
            for region in regions:
                self._egg_round(region, nav, state, fly)
        except BackfillEnd as end:
            if str(end) == FOUND:
                self._release_forward_hard()             # 记着「已停」时松键不会取消游戏的自动前进，坐骑会自己一直往前飞
            return "" if server_trial.tried(self, servers.EGG) else str(end)        # 外服先试的那一个做完了：不是没捡完，总结里会请他看看
        return ""

    def _meet_account(self, order):
        """认准是哪个游戏号再动手，记在这一趟开头，见 account.py。打群落的单子跟着号走，认准了重新读；这个号没有单子就是 None。"""
        self._recorder.flight(account=account.meet(self.sleep))
        if order is None:
            return None
        from src.tasks import hunt_hands
        return hunt_hands.begin(self)

    def _picks_after(self, regions, nav, state, fly):
        """整图跑完接着捡：先把这一趟看到的蛋记下来，再去捡。捡的时候出了岔子不算跑图没跑完。
        从「每天刷新」那一页开始的照那一份（_day），捡哪几张图和跑哪张没关系；别的看「跑完顺便捡蛋」，只捡这一趟跑的图。返回去捡了、半路停下是为什么。"""
        from src.kibo import consent, egg_sightings
        day = vars(self).get("_day")
        if vars(self).get("_replay_plan") or not (self.config.get(EGGS_AFTER) is True if day is None else day.chest or day.egg):      # 回放录制、飞画的线，不是跑整张图
            return
        head = "跑完没有顺便捡蛋：" if day is None else "跑完没有接着捡："
        jobs = (servers.EGG,) if day is None else (servers.CHEST,) * bool(day.chest) + (servers.EGG,) * bool(day.egg)
        whys = [server_trial.why(self, job) for job in jobs]
        if all(whys):                                      # 有一样能做的照做，做不了的那一样 _day_trips 会说
            self.log_info(head + whys[0])
            return
        if day is None and KiboRouteTask._abroad(self) and server_trial.left(server_trial.real(self), servers.EGG) is not None:       # 外服没人试过的，不在跑完以后顺手试
            self.log_info(f"{head}这个服先到「地图」点「去捡蛋」，试过一个、说做对了再顺便捡")
            return
        if (summary := vars(self).get("_run_summary")) and summary.cancelled:                  # 发现了就停、付费画面、传送连着失败：这一趟到此为止
            self.log_info(head + summary.cancelled)
            return
        if day is None and not consent.given("first_r2", "捡蛋"):
            self.log_info("跑完没有顺便捡蛋：第一次要你点头，在「地图」点「去捡蛋」", notify=True)
            return
        if not getattr(nav, "floor_follow", False):
            self.log_info(f"{head}要先打开「地形提前爬升」和「{FOLLOW_SWITCH}」", notify=True)
            return
        self._count_eggs(self._recorder.folder)
        if day is None:
            known = tuple(region for region in regions if egg_sightings.todo(region))
            trips = [(day_plan.EGG, known)] if known else []
        else:
            here = state()
            trips = self._day_trips(day, here.region if here.located else regions[-1])
        if not trips:
            return
        KiboRouteTask._leave_replay_for_backfill(self)
        if summary:
            summary.flown = True
        self.log_info(("整图已跑到末段，部分点段已跳过" if vars(self).get("_skipped") else "整图全部跑完") + f"，接着去{PICKS[trips[0][0]]}")
        return self._pick_trips(trips, nav, state, fly, "跑完")

    def _day_trips(self, day, here):
        """「每天刷新」这一趟还捡得了的 [(哪一样, 哪几张图)]：一张图的宝箱、蛋，再换下一张，人在的那张先。做不了的说一声，别的照做。"""
        from src.kibo import consent, egg_sightings
        from src.tasks import chest_hands
        chest, egg = day.chest, day.egg
        if chest and (why := chest_hands.barred(self) or server_trial.why(self, servers.CHEST)):
            chest = ()
            if chest_hands.open_now(self):             # 还没开通的不提它的名字
                self.log_info(f"没有去捡宝箱：{why}", notify=True)
        if egg and not consent.given("first_r2", "捡蛋"):
            egg = ()
            self.log_info("没有去捡蛋：第一次要你点头，在「地图」点「去捡蛋」", notify=True)
        if egg and (why := server_trial.why(self, servers.EGG)):
            egg = ()
            self.log_info(f"没有去捡蛋：{why}", notify=True)
        egg = [region for region in egg if egg_sightings.todo(region)]
        return [(kind, (region,)) for region in sorted(dict.fromkeys((*chest, *egg)), key=lambda region: region != here)
                for kind, maps in ((day_plan.CHEST, chest), (day_plan.EGG, egg)) if region in maps]

    def _pick_trips(self, trips, nav, state, fly, head=""):
        """一样一样去捡，返回为什么没捡完。叫停的、付费画面、发现了就停，后面的都不做；只是这一样出了岔子，接着做下一样。
        蛋的背包满了的，别的图的蛋也不去了，宝箱照样去。外服先试的那一样到头了也一样：只停它，别的照做。"""
        from ok.task.exceptions import CaptureBusyException, CaptureException, WaitFailedException
        summary, broken, at, shut = vars(self).get("_run_summary"), "", "", set()          # shut：这一趟不再去的是哪几样
        if chest := [region for kind, regions in trips if kind == day_plan.CHEST for region in regions]:
            from src.tasks import chest_hands
            chest_hands.count(self, chest)             # 半路停下的话，没轮到的那张图还有几处也要说
        for kind, regions in trips:
            if kind in shut:
                continue
            if summary:
                summary.picking = PICKS[kind]
            go = self._egg_trip if kind == day_plan.EGG else lambda *args: chest_hands.trip(self, *args)
            try:
                why, over = go(list(regions), nav, state, fly), True
            except (RuntimeError, ValueError, OSError, CaptureException, CaptureBusyException, WaitFailedException) as error:
                why, over = str(error), False
            if why == BAG_SAYS or server_trial.over(self, kind):
                shut.add(kind)
            if why:
                broken, at = why, PICKS[kind]
                self.log_info(f"{head}去{PICKS[kind]}，中途停下了：{why}", notify=why == BAG_SAYS)          # 要他动手的才弹，别的总结里写着
                if over and (kind not in shut or summary and summary.cancelled):          # 刚按过先试的那一个就冒出付费的字、发现了就停：那是整趟停，不是这一样到头了
                    break
        if summary and broken:
            summary.picking = at                       # 总结里写的是停下的那一样，不是最后去捡的
        return broken

    def _egg_round(self, region, nav, state, fly):
        """知道有蛋的巢一个一个飞过去捡，捡不成就去下一个。fly(图, 航点, 叫什么, 直接飞) 返回 (到没到, 为什么)。"""
        from apmap.bsm.render import METERS_PER_PIXEL
        from src.kibo import boss_territory, consent, egg_pick, egg_sightings, egg_tour
        from src.kibo.no_go import zones
        from src.kibo.run_summary import BackfillEnd
        place, scale, eggs, known = REGION_NAMES[region], METERS_PER_PIXEL[region], self._run_summary.eggs, egg_sightings.todo(region)
        far = [nest for nest in egg_sightings.there(region) if nest.shut]
        if not known:
            self.log_info(f"{place}：剩下的 {len(far)} 个蛋软件去不了，要自己去捡。「地图」上画着" if far else
                          f"{place}：还不知道哪个蛋巢有蛋。先跑一趟这张图，路过时会认出来", notify=True)
            return
        if not KiboRouteTask._exact_ready(nav, region):
            self.log_info(f"{place}：没有这张图的地形资料，或者没打开贴地飞行，不敢降到蛋巢旁边，不捡了", notify=True)
            return
        table = boss_territory.load(TERRITORY_FILE)
        bosses = [(xy, boss_territory.radius(table, region, xy, KiboRouteTask._boss_room(self)) / scale) for xy in self._boss_points(region)]
        nests, shut = [], zones(region, scale, True, True)
        for nest in known:
            if why := egg_pick.closed(nav.exact_source(region), nest, shut, bosses):
                eggs.append((region, nest, "", why))
            else:
                nests.append(nest)
        doors = [(p.name, (p.x, p.y)) for p in _transfer_data(self, region, scale)[0].points
                 if p.region == region and p.category == "transfer" and p.sub != "sceneBorderTransfer"]
        from src.tasks import clear_hands
        clear_hands.ready(self, nav, state, region)
        rows, silent = {}, set()        # silent：最近连着按了 F 没反应的是哪几个巢

        def visit(nests, more=False):
            """排好顺序挨个去，记下结果，返回还有蛋、没捡成的。"""
            spots, here, left = [(nest.x, nest.y) for nest in nests], state(), []
            start = (here.x, here.y) if here.located and here.region == region else None
            legs = egg_tour.order(spots, doors, scale, start)
            minutes = max(1, round((egg_tour.seconds(legs, spots, scale, start) + EGG_S * len(legs)) / 60))
            self.log_info(f"{place}：{len(nests)} 个没捡成的再各去一次，大约 {minutes} 分钟" if more else
                          f"{place}：{len(known) + len(far)} 个蛋巢有蛋，去捡 {len(nests)} 个，大约 {minutes} 分钟"
                          + (f"，{len(known) + len(far) - len(nests)} 个去不了" if far or len(nests) < len(known) else ""))
            for i, leg in enumerate(legs, 1):
                nest, label = nests[leg.spot], f"{'补 ' if more else ''}第 {i}/{len(legs)} 个蛋"
                if not consent.given("first_r2", "捡蛋"):       # 每一个之前都问：收回了马上停
                    self._run_summary.stop("你收回了「捡蛋」的同意")
                if why := server_trial.why(self, servers.EGG):       # 开头没认出来，路上才认出是外服
                    self._run_summary.stop(why)
                self.info_set("进度", f"{place} {label}")
                egg, why, gone = self._fetch_egg(region, nest, label, leg.door is None, nav, state, fly, tries=1 if more else 2)
                if nest.id not in rows:
                    rows[nest.id] = len(eggs)
                    eggs.append(None)
                eggs[rows[nest.id]] = region, nest, egg, why
                left += [nest] * (not egg and not gone and why != egg_pick.SPECIAL)
                self.log_info(f"捡蛋：{label.removesuffix('蛋')}，" + (f"捡到「{egg}」" if egg else f"没捡成，{why}"))
                if why == egg_pick.SPECIAL:
                    from src.tasks import chest_hands
                    chest_hands._tell_special(self, state, "捡蛋")
                if stop := server_trial.rest(self, servers.EGG, gone):         # 外服先试的那一个做完了，或者连着几个都没捡成：蛋到这里，别的照做
                    self.log_info(stop, notify=not server_trial.tried(self, servers.EGG))         # 试过了的不当场弹：都做完了，总结里一起请他看
                    raise BackfillEnd(stop)
                if egg:
                    silent.clear()
                elif why in egg_pick.SILENT and not nest.fixed:                      # 固定的大巢有奇波守着，本来就常被打断
                    silent.add(nest.id)
                    if len(silent) >= BAG_FULL:
                        # 不用 stop()：停的只是捡蛋，这一趟别的照旧收尾
                        raise BackfillEnd(BAG_SAYS)
            return left

        if nests and (left := visit(nests)):
            self._backfill_blocked = []                         # 刚才没飞到的那一带，这回重新试
            visit(left, more=True)

    def _fetch_egg(self, region, nest, label, direct, nav, state, fly, tries=2):
        """飞到一个巢把蛋捡起来，返回 (是什么蛋, 没捡成是为什么, 是不是不用再去了：看清了没有蛋，或者从旁边进不去)。没捡成再试一回。
        被奇波缠住、没打掉的不当场再试；打掉了、人回不到原来地方的，多给一回。"""
        from apmap.bsm.render import METERS_PER_PIXEL
        from cv2 import error as VisionError
        from ok.task.exceptions import CaptureBusyException, CaptureException, WaitFailedException
        from src.kibo import egg_pick, egg_sightings, side_way
        egg = why = ""
        gone = shut = False
        looks = self._egg_looks = deque(maxlen=60)       # 飞过去的一路上看到的蛋图标（_nest_height）
        runs, more, left = ["", "，再试一次"][:tries], True, AWAY_TRIES            # more：多给的那一回还在不在；left：因为他切走从头来的，最多还有几回
        spot = nest.side.at(nest, METERS_PER_PIXEL[region]) if nest.side else (nest.x, nest.y)       # 从旁边进的，先飞到那一面外头
        while runs:
            again = runs.pop(0)
            ok, why = fly(region, Waypoint(*spot, mount=True), label + again, direct or bool(again))
            if not ok:
                return "", why, False
            self._in_navigation, self._exact_region = True, region
            hands, near, aways = _EggHands(self, nav, state, region), False, vars(self).get("_aways", 0)
            try:
                egg = egg_pick.pick(hands, nest, METERS_PER_PIXEL[region]) or "认不出是什么蛋"
            except (egg_pick.Miss, RuntimeError, ValueError, OSError, CaptureException, CaptureBusyException, WaitFailedException, VisionError) as miss:
                why, gone, shut = str(miss), getattr(miss, "gone", False), isinstance(miss, side_way.Shut)
                if KiboRouteTask._own_desk(self) and vars(self).get("_aways", 0) != aways and left:
                    left, gone, shut, why = left - 1, False, False, "刚才切出去过，这一个从头再来"        # 他走开的时候可能动过人、动过镜头：看到的都不算，也不占回数
                    runs.insert(0, again)
                elif getattr(miss, "extra", False):
                    runs, more = runs + ["，再试一次"] * more, False
                elif not getattr(miss, "again", True):
                    runs = []
                if gone and egg_sightings.glimpsed(region, nest.id, [look for where, look in looks if where == region]):
                    why, gone = "飞过来还看得见蛋的图标，到了上面就没了", False
                self.log_info(f"捡蛋：{why}")
                with suppress(CaptureException, CaptureBusyException):
                    self._still(f"egg_{nest.id}{'_2' if again else ''}", self.next_frame())
                    near = state().mounted is False and not hands.strayed and hands.by_the_nest(nest)
            finally:
                self._in_navigation, self._exact_region = False, None
            here = state()
            if here.mounted is False:                    # 站在地上，下一程从这里起飞。人在巢边，蛋巢多高是准的；滑下去了就按地面算
                self._mark_teleport_ground(here, scan=False)         # 不在原地多站一秒半记扫图账
                nav.exact_stood = (nest.x, nest.y, nest.height) if egg or near else None
            elif not gone:
                self._backfill_relocate = True           # 骑着卡在半路：下一程先传送走
            if nest.side:
                self._backfill_relocate = True           # 头顶盖着：在这里召坐骑会带着往上升十来米，顶上去。站着、骑着都能开大地图传送
            if egg or gone or server_trial.using(self, server_trial.real(self), servers.EGG):        # 外服先试的那一个按过了，成不成都不再飞第二回
                break
        if egg or gone:
            try:
                (egg_sightings.picked if egg else egg_sightings.gone)(region, nest.id)
            except OSError as error:                     # 后面的照样去捡
                self.log_info(f"这一处看过了，可是没存下来，看看硬盘满没满：{error}")
            self._recorder.flight(egg_done=nest.id)
        return egg, "" if egg else why, gone or shut

    @staticmethod
    def _exact_ready(nav, region):
        """这张图能不能按真实地形飞（补飞时回放标志还没打开，不能直接问导航）。和游戏不是同一版的也算能。"""
        source = getattr(nav, "exact_source", None)
        try:
            return bool(source and getattr(nav, "floor_follow", False) and source(region) is not None)
        except Exception:
            return False

    def _backfill_terrain(self, nav, route, fix, scale):
        """贴地绕山补飞这一程按三维地形定线和高度，和分段回放共用 nav.floor_profile（网格 + 飞行体素 + 碰撞体）
        与 _avoid_hills（2026-12-22 第八趟：补飞走普通跑图只看平面层级图，新芽西南台地四个群落连续「脱困失败」）。
        返回 (折点, 巡航目标离地米数)；没有网格、定位不对或出错返回 None，照原来直飞。

        巡航目标和 flight.height 用同一个参照：flight.height 是从上次触地（点地下探、传送落地、上坐骑）起按键累计的，
        直接飞过去时并不是出发处的离地高度（第八趟第一程：参照是 103.7 米的触地处，出发处地面 163 米，
        按出发处算只升到绝对约 197 米，照样撞 230 米的台地东崖）。参照取出发处和上次触地处（flight.ground_xy）
        里较低的地面：估低了只会多爬。"""
        from src.kibo.planner import flight_edge_check
        from src.kibo.route import DESIRED_CAP_M
        build = getattr(nav, "floor_profile", None)
        point = route.waypoints[0]
        if (build is None or not getattr(fix, "located", False) or getattr(fix, "region", None) != route.region
                or type(scale) not in (int, float) or not scale > 0):
            return None

        def finite_xy(xy):
            try:
                xy = (float(xy[0]), float(xy[1]))
            except (TypeError, ValueError, IndexError):
                return None
            return xy if all(math.isfinite(v) for v in xy) else None

        try:
            start, end = finite_xy((fix.x, fix.y)), finite_xy((point.x, point.y))
            if start is None or end is None or start == end:
                return None
            n = max(2, math.ceil(dist(start, end) * scale / BACKFILL_SAMPLE_M))
            line = [(start[0] + (end[0] - start[0]) * k / n, start[1] + (end[1] - start[1]) * k / n)
                    for k in range(n + 1)]
            touch = finite_xy(getattr(getattr(nav, "flight", None), "ground_xy", None) or ())

            def finite(value):
                return type(value) in (int, float) and math.isfinite(value)

            def highest(path):
                profile = build(route.region, path)
                known = [v for v in (profile.need_m if profile is not None else ()) if v is not None]
                if not known:
                    return None, None, None, None
                here = profile.ground_under(*start)
                refs = [g for g in (here, profile.ground_under(*touch) if touch else None) if finite(g)]
                return max(known), here, (min(refs) if refs else None), profile

            path, (top, here, ground, profile) = line, highest(line)
            context = self._grid_context(route.region) if top is not None else None
            if context:
                moved = Route(route.name, route.region, [Waypoint(x, y, scan=False) for x, y in line])
                if _avoid_hills(moved, context[0], *self._reroute_limits(route.region, scale, nav))[0]:
                    other = [(w.x, w.y) for w in moved.waypoints]
                    # 实际飞的线从真实出发处起（出发处在首领领地里时 reroute 会挪开起点），剖面也按这条线算；
                    # 每一段都要过禁飞区和障碍图，进场检查只查到第一个折点（审查 2026-12-22）
                    actual = [start, *other[1:-1], end]
                    if other[-1] == line[-1] and len(actual) > 2:
                        try:
                            allowed = flight_edge_check(route.region, scale)
                        except ValueError:
                            allowed = None
                        if allowed is not None and all(allowed(a, b) for a, b in zip(actual, actual[1:])):
                            lower, _, _, bent = highest(actual)
                            if lower is not None and lower <= top - BACKFILL_DETOUR_GAIN_M:
                                path, top, profile = actual, lower, bent
            lows = [g for g, _ in (profile.ground_m if profile is not None else ()) if finite(g)]
        except Exception as error:
            self.log_info(f"回头补漏：三维地形没有算成，照原来直飞（{type(error).__name__}）")
            return None
        if top is None or ground is None:
            return None
        goal = min(DESIRED_CAP_M, max(0., top - ground))
        lowest = min(lows + [ground])

        def retarget(x, y):
            g = None
            xy = finite_xy((x, y)) if x is not None and y is not None else None
            if xy is not None:
                try:
                    g = profile.ground_under(*xy)
                except Exception:
                    g = None
            g = g if finite(g) else lowest
            return min(DESIRED_CAP_M, max(0., top - g))
        self.log_info(f"回头补漏：三维地形显示沿途要飞到 {top:.0f} 米，出发处地面 {here if here is not None else math.nan:.0f} 米，"
                      f"高度参照地面 {ground:.0f} 米，巡航目标离地约 {goal:.0f} 米"
                      + (f"，绕开山体走 {len(path) - 2} 个折点" if path is not line else ""))
        return BackfillPlan(path[1:-1] if path is not line else [], goal, retarget)

    def _verify_backfill_screen(self, summary):
        from src.kibo.game_launcher import RISK
        summary.check()
        if self.config.get(RISK) is not True:
            summary.stop("风险确认已取消")
        KiboRouteTask._mind_box(self, redo=True)            # 正要按的那一下，是照断线以前的画面定的
        warning = self._route_screen_warning(self.next_frame())
        summary.check()
        if warning:
            summary.stop(warning)

    def _route_screen_warning(self, frame, strict=False):
        """这一屏为什么不能接着动，能动是 None。左侧任务里写着「购买」、又认准了是大世界的，照动。
        strict：外服要点下去以前用。那个服自己的付费说法（翻成国服的字里看不出来的），认准了是哪一屏也停。"""
        boxes = self.ocr(frame=frame) if frame is not None else ()
        if not boxes:
            return "无法确认当前界面"
        text = "\n".join("".join(b.name.split()) for b in boxes)
        from src.kibo.game_launcher import MENU_WORDS
        if len({b.name for b in boxes}.intersection(MENU_WORDS)) >= 4:
            self._feedback("esc_menu", frame)
        if any(word in text for word in game_locale.PAID_WORDS) or game_locale.PRICE.search(text):
            if self._known(boxes, frame):         # 认准了是大世界这类画面，只是左侧追踪的任务里写着「购买」
                return None
            self._feedback("paid_screen", frame)
            return "发现付费相关画面"
        if (strict or KiboRouteTask._foreign(self)) and foreign_paid(boxes, frame.shape[1::-1], server_trial.paid_in(self, servers.HUNT if vars(self).get("hunt") is not None else ""), near_entry=True) and (strict or not self._known(boxes, frame)):
            self._feedback("paid_screen", frame)
            return "发现付费相关画面"
        return None

    def _transfer(self, route, state, force=False, *, station=None):
        options = {"force": True} if force else {}
        if station is not None:
            options.update(force=True, station=station)

        def attempt(again=True):
            try:
                try:
                    return self._teleport_to_start(route, state, **options)
                finally:
                    KiboRouteTask._stand(self)
            except NoStation:
                raise
            except RuntimeError as error:
                # 传送到一半断了线、已经接回来了的，从头再传一次，不算失败。开着大地图时断的，报的是「没认出地图」这类，所以再看一眼有没有那个框
                if again and (isinstance(error, Rejoined) or KiboRouteTask._mind_box(self) or KiboRouteTask._stand_up(self)):
                    return attempt(False)
                if window := vars(self).get("_transfer_window"):
                    window.failures += 1
                raise

        try:
            result = attempt()
        except NoStation:
            raise
        except RuntimeError:
            self._transfer_failures = getattr(self, "_transfer_failures", 0) + 1
            KiboRouteTask._say_page(self)
            summary = vars(self).get("_run_summary")
            if (self._transfer_failures != 5 or getattr(self, "_child", None) is None
                    or summary and summary.deadline is not None):
                raise
            self._restore_game()
            result = attempt()
        self._transfer_failures = 0
        if vars(self).get("_owner_replay"):
            self._owner_recall_kibo()
        return result

    def _stand_up(self):
        """传送没成的时候看一眼：是不是全队倒下的那一屏。是就走回大世界那一套，点「复苏」站起来（该不该点见 pages.stand_up），返回真，手上这一步从头来。
        不是的、看不成的返回假，一下都不按。一小时里第三回的不再接着跑：再去也是倒下。打群落的归流程自己管，次数也由它数。"""
        if vars(self).get("hunt") is not None or vars(self).get("_child") is None and vars(self).get("_took_over") is not True:
            return False
        from ok.task.exceptions import TaskDisabledException
        from src.kibo.channel import pages
        from src.kibo.map_service import newest
        from src.tasks.AIControlTask import look_at
        try:
            frame = KiboRouteTask._fresh_look(self)
            frame = newest(self.executor) if frame is None else frame          # 那一屏一动不动，不给新的画面
            if frame is None or self._world_hud(frame) or pages.recognise(look_at(self, frame, self.ocr(frame=frame) or ())).scene != "defeated":
                return False
        except (TaskDisabledException, LaunchPaused):
            raise
        except Exception as error:
            self.logger.warning(f"传送没成，是不是倒下了没看成：{error}")
            return False
        now = time.monotonic()
        self._fell_at = [at for at in vars(self).get("_fell_at", ()) if now - at < FELL_WITHIN_S] + [now]
        if len(self._fell_at) >= FELL_MOST:
            raise LaunchPaused(f"一小时里全队倒下了 {len(self._fell_at)} 回，这里打不过，先停下了。请自己点「复苏」，换练度高一点的队伍再开始")
        self.log_info("全队倒下了，先自己复苏，再接着来", notify=True)
        from src.tasks.hunt_hands import PAUSED, _paused
        while True:
            try:
                self._restore_game() if self._child is not None else KiboRouteTask._walk_out(self)
                break
            except (SignedOut, UpdateRequired):
                raise
            except LaunchPaused as error:            # 自己的桌面上，点着「复苏」、等回大世界的时候他按了暂停：那是停一停，不是整趟结束。等他继续，再看一眼从头来
                _check_route_active(self)
                if self._child is not None or str(error) != PAUSED and not _paused(self):
                    raise
            while _paused(self):
                _check_route_active(self)
                self.executor.check_enabled(check_pause=False)
                time.sleep(.3)
            _check_route_active(self)
        self._kibo_away = self._kibo_stowed = False           # 站到最近的传送点去了，自己的奇波在不在身边重新看
        KiboRouteTask._await_fix(self, lambda: self.executor.check_enabled(check_pause=False))
        return True

    def _say_page(self):
        """自己的桌面上传送没成：多半是游戏里弹着框、停在别的页面，按键都被它吃了。软件不替他点，认得出的说清停在哪、请他关掉；
        关掉以后下一回传送自己就成了。同一页只说一次。认不出的不说，看不成也不耽误接着跑。"""
        if vars(self).get("_child") is not None or vars(self).get("_took_over") is not True:
            return
        from ok.task.exceptions import TaskDisabledException
        from src.kibo.channel import pages, scenes
        from src.tasks.AIControlTask import look_at
        try:
            frame = KiboRouteTask._fresh_look(self)
            if frame is None or self._world_hud(frame):
                return
            page = pages.recognise(look_at(self, frame, self.ocr(frame=frame) or ()))
        except (TaskDisabledException, LaunchPaused):
            raise
        except Exception as error:
            self.logger.warning(f"传送没成，停在哪一页没看成：{error}")
            return
        if page.scene in (*scenes.WORLD, *NOT_IN_THE_WAY) or vars(self).get("_page_told") == page.scene:
            return
        self._page_told = page.scene
        self.log_info(f"传送没成：游戏停在「{page.name}」。请把它关掉，回到大世界，软件自己接着跑", notify=True)

    def _hint_text(self):
        try:
            text = "".join(b.name for b in self.ocr(0.7, 0.5, 1.0, 0.85) or ())
            if text and mounts.flight_hud(text) is None:
                self._feedback("hint_unknown")
            return text
        except Exception:
            return ""

    def _owner_recall_kibo(self, force=False):
        """回放传送落地后召回跟随奇波（主人 2026-12-11：它挡小地图导致定位丢失）。
        骑着时右下看不到「唤回奇波」：先 T 退出骑乘，看到「唤回」按 Z，再 T 骑回同一只坐骑（实机验证）。
        看准它不在身边以后，这一趟不再查：59 趟、335 次检查里没有一趟要按第二次 Z，每查一次却要花 6 到 12 秒。
        force：落地认不出位置，可能就是它挡着，再查一次。"""
        if vars(self).get("_kibo_away") is True and not force:
            return
        if "退出骑乘" not in self._hint_text():
            self._kibo_away = self._recall_kibo(observe=True)
            KiboRouteTask._see_stowed(self)
            return
        hint = _observe_recall(self, "t", "退出骑乘", 2., check=True)
        if "退出骑乘" in hint:
            return  # 没下来（空中/不允许），不硬来
        self._kibo_away = self._recall_kibo(observe=True)
        KiboRouteTask._see_stowed(self)              # 骑着就开跑的，整趟只有这一回下来过：2026-12-27 实机两趟都是，没记下来，骑着投就一直不许
        KiboRouteTask._height_from_feet(self)
        hint = _observe_recall(self, "t", _hint_category(hint, "t"), 2., check=True)
        if "退出骑乘" not in hint:
            _observe_recall(self, "t", _hint_category(hint, "t"), 2.)

    def _height_from_feet(self):
        """没传送、骑着就开跑时，刚下了坐骑、马上又要骑回去：等人站稳，登记一次落地，高度就从脚下定。
        不登记的话，骑上去以后不知道有多高，要垂直降下去碰一次地，最久 14 秒。从高处下来的还在往下掉，等不到就骑回去，照旧由后面定。"""
        from ok.task.exceptions import CaptureBusyException, CaptureException
        from src.kibo.still_watch import StillWatch
        flight = vars(self).get("_flight")
        if flight is None or flight.teleport_pending:
            return
        scene, start = StillWatch(), time.monotonic()
        while (now := time.monotonic()) - start < STAND_S:
            try:
                frame = _short_capture(self)
            except (CaptureBusyException, CaptureException):
                frame = None
            if (scene.feed(frame, now) or 0.) >= STOOD_S:
                fix = self._state()
                if fix.mounted is False:         # 定位比画面慢半拍，还说骑着就再看一眼
                    self._mark_teleport_ground(fix)
                    return
            self.sleep(.06)

    @contextmanager
    def _swapping(self, may=True):
        """里面这一次传送要是落地认不出位置，外面会换附近别的传送点重传：自救少走两次，见 _other_station。"""
        self._may_swap = may
        try:
            yield
        finally:
            self._may_swap = False

    def _segment_start(self, route, state):
        """仅本航点落地失锁后的那次重试可换站。返回异站，其余沿用原来的 None。"""
        self._shown_region = None
        try:
            with KiboRouteTask._swapping(self):
                self._transfer(route, state)
            return None
        except RuntimeError as error:
            if self._transfer_failures >= 5:
                raise
            # 没有能去的传送点是算出来的，再问一遍还是没有：不重试，直接看能不能从站着的地方飞过去
            nowhere = isinstance(error, NoStation)
            failed = "没有能去的传送点" if nowhere else "传送重试失败"
            if not nowhere:
                self._diagnostic(f"起点传送失败，重试一次：{error}")
            station = None
            if isinstance(error, LandingUnlocated):
                station = _alternate_station(self, route, {self._last_transfer})
                if station is not None:
                    self.log_info("落地失锁，换用附近合法站点重试当前航点")
                else:
                    self.log_info("没有其他合法站点，按原方式重试当前航点")
            try:
                if nowhere:
                    raise error
                self._transfer(route, state, station=station)
                return station
            except RuntimeError as retry_error:
                if self._transfer_failures >= 5:
                    raise
                self._await_world_after_transfer()
                fix = state()
                other = self._shown_region not in (None, route.region)        # 大地图写着人在别的图：定位说在这张图是认错了，不能照它直飞
                if other or not (fix.located and fix.region == route.region and fix.m_per_px and fix.m_per_px > 0):
                    raise RuntimeError(f"{failed}，没有目标区域定位：{retry_error}") from retry_error
                frame = self.next_frame()
                if frame is None or self._panel_visible(frame) or self._loading_screen(frame) or self._map_title_visible():
                    raise RuntimeError(f"{failed}，仍显示地图、面板或加载画面，无法直飞") from retry_error
                # 直线穿过城区禁飞区会被强制下坐骑、走不出来（2026-12-08 实测），这种情况直接放弃这段起点。
                from src.kibo.no_go import zones
                start = route.waypoints[0]
                areas = zones(fix.region, fix.m_per_px, vars(self).get("_by_terrain") is True)
                if any(z.contains((fix.x + (start.x - fix.x) * t / 40, fix.y + (start.y - fix.y) * t / 40))
                       for t in range(41) for z in areas):
                    raise RuntimeError(f"{failed}，直飞会穿过城区：{retry_error}") from retry_error
                self._diagnostic(f"{failed}，从当前位置直接飞往起点：{retry_error}")

    def _not_lit(self, frame):
        """「传送」那个按钮写着「追踪」：这个传送点还没点亮，点了只会挂上追踪。清楚读到「追踪」、又没有「传送」才算；没认出来照旧点，识字漏一次不能就废了一个传送点。"""
        if lang := KiboRouteTask._foreign(self):
            return KiboRouteTask._not_lit_abroad(self, frame, lang)
        text = game_locale.canonical(KiboRouteTask._words(self, frame, .77, .88, .97, .97), vars(self).get("_game_lang"))
        if "传送" in text:
            return False
        if "追踪" not in text:
            self.log_info(f"「传送」那个按钮没认出来（读到「{text}」），照旧点")
        return "追踪" in text

    def _still_dark(self):
        """头一眼读到「追踪」以后隔一会儿再看：面板的字可能还没换好。又读到一次才算真没点亮；面板这时没了的，照头一眼算。"""
        for _ in range(UNLIT_LOOKS - 1):
            self.sleep(.4)
            frame = self.next_frame()
            if frame is None or not self._panel_visible(frame) or KiboRouteTask._not_lit(self, frame):
                return True
        return UNLIT_LOOKS < 2

    def _not_lit_abroad(self, frame, lang):
        """外服：读到「追踪」的不点（还没点亮），读到要花钱的不点，抛 RuntimeError。读不到的把那一块放大一倍再读，还是认不出就记下原字、存一张图，和国服一样照点：
        走到这里地图、右边的面板、点中的是哪一处都核对过了，这个钮只会是「传送」或者「追踪」，点错了也只是多挂一个追踪；点了没反应的，调用处自己会停。
        原来认不出就不点：2026-12-30 日服玩家两趟整图二十来次都停在这里，一段都没飞成。"""
        import cv2
        h, w = frame.shape[:2]
        part = frame[round(.88 * h):round(.97 * h), round(.77 * w):round(.97 * w)]
        seen = []
        for read in (lambda: self.ocr(.77, .88, .97, .97, frame=frame), lambda: self.ocr(frame=cv2.resize(part, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC))):
            raw = [str(getattr(box, "raw_name", box.name)) for box in read() or ()]
            words = {word for one in raw for found in (server_words.look(one, lang),) if found.how == "must" for word in found.words}
            if words & {"追踪", "取消追踪"} or set("追跡蹤踪") & set("".join(raw)):
                return True
            if "传送" in words:
                return False
            seen += ["".join(raw)]
        self._feedback("teleport_button", frame)
        text = "".join(seen)
        if game_locale.PRICE.search(text) or any(word in one for one in (text, game_locale.canonical(text, lang)) for word in game_locale.PAID_WORDS):
            raise RuntimeError(f"「传送」那个按钮上写着别的（「{'」「'.join(seen)}」），没有点")
        self.log_info(f"「传送」那个按钮没认出来（读到「{'」「'.join(seen)}」），照旧点")
        return False

    def _transfer_panel_confirmed(self, frame, title):
        """仅用于传送失败后收起右侧详情。调用方已在同帧核实面板形状；不改变外服启动限制。"""
        from src.kibo.game_launcher import ENTRY_WORDS, MENU_WORDS, title_screen
        from src.kibo.teleport import map_header, normalized_title
        boxes = self.ocr(frame=frame) or ()
        lang = getattr(self, "_game_lang", None)
        names = [normalized_title(game_locale.canonical(getattr(b, "raw_name", b.name) if lang in game_locale.SERVERS else b.name, lang)) for b in boxes]
        text = "\n".join(names)
        joined = "".join(names)
        # 全屏查遮罩，不能只看按钮。拆框的价格、登录词也应拦下。
        blocked = ("密码", "验证码", "账号", "帐号", "手机", "登录", "登入", "パスワード", "ログイン",
                   "認証", "认证", "アカウント", "確認", "确认", "取消", "公告", "加载", "连接中",
                   "获得", "奖励", "空白处关闭", "受取", "報酬", "报酬", "お知らせ", "世界地图")
        if (not names or game_locale.PRICE.search(text) or game_locale.PRICE.search(joined)
                or any(w in joined for w in game_locale.PAID_WORDS + ENTRY_WORDS + blocked)
                or title_screen(text) or len(set(names).intersection(MENU_WORDS)) >= 4):
            return False
        # 标题局部 OCR 可容忍「冒地图」等错字；若漏读，仅接受同帧全屏的左上角地图标题。
        h, w = frame.shape[:2]
        buttons = []
        for b, name in zip(boxes, names):
            if not all(hasattr(b, k) for k in ("x", "y", "width", "height")):
                continue
            x, y = (b.x + b.width / 2) / w, (b.y + b.height / 2) / h
            if 0 <= x < .25 and 0 <= y < .085 and map_header(name, ""):
                title = True
            if name == "传送":
                buttons.append(.77 <= x <= .97 and .89 <= y <= .965)
        return bool(title and buttons == [True] and names.count("传送") == 1)

    def _await_world_after_transfer(self):
        """上次点传送后报错。确认世界画面恢复，再让下一次传送或直飞发送输入。"""
        if not getattr(self, "_transfer_pending", False):
            return
        clear = False
        for _ in range(10):
            started = time.monotonic()
            frame = self.next_frame()
            if frame is None or self._loading_screen(frame):
                clear = False
                KiboRouteTask._mind_box(self)
                self.sleep(.5)
                continue
            title = self._map_title_visible(frame)
            if self._panel_visible(frame):
                if self._transfer_panel_confirmed(frame, title):
                    self._require_front()
                    if time.monotonic() - started < 1.:
                        self.send_key("m")
                        self.sleep(1.2)
                break
            if title:
                if not self._close_landing_map(reject=self._landing_rejections("残图收起")):
                    raise RuntimeError("传送后的地图、面板或加载画面尚未关闭")
                break
            if clear:  # 单拍漏读不能放行下一次传送。
                self._transfer_pending = False
                return
            clear = True
            self.sleep(.4)
        frame = self.next_frame()
        if frame is None or self._loading_screen(frame) or self._panel_visible(frame) or self._map_title_visible(frame):
            raise RuntimeError("传送后的地图、面板或加载画面尚未关闭")
        self._transfer_pending = False

    def _mark_teleport_ground(self, sample=None, *, ground=True, scan=True):
        """ground=False：三维落点校验不合格，只登记发生过传送（升高越障照常），不给触地信用。
        scan=False：不替「扫过哪些群落」的账站着再看一秒半，打群落用不着那本账。"""
        self._adrift = False                    # 落地了，高度又说得准
        _rest_motion(self)
        if direction := vars(self).get("_route_direction"):
            direction.reset()
        # 传送点在地面。保留骑乘或骑乘未判明时，不能据此给角色记一次触地。
        self._last_landing = ((sample.region, getattr(sample, "x", None), getattr(sample, "y", None))
                              if sample is not None and sample.located else None)
        self._takeoff_fail = self._takeoff_claim = None
        for name in ("_summon_held", "_takeoff_lift", "_summon_to"):
            vars(self).pop(name, None)
        self._transfer_takeoff = True
        self._landed_check = self._landed_tries = 0
        self._vh_prev = self._vh_dir = self._vh_last = None
        self._vh_confirmed_turn = self._vh_turn = -math.inf
        self._vh_log = []
        self._report_heights, self._report_height = [], None
        if getattr(self, "_coverage_break", None):
            self._coverage_break()
        self._probe_ground_recorded = False
        self._arrival_mark = time.monotonic()
        on_foot = (ground and sample is not None and sample.located is True
                   and getattr(sample, "mounted", None) is False
                   and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                           for v in self._last_landing[1:]))
        self._ground_mark = self._arrival_mark if on_foot else None
        flight = getattr(self, "_flight", None)
        if flight is not None:
            if isinstance(flight, FlightHeight):
                flight.floor, flight.floor_pending, flight.floor_xy = 0., 0., None
                flight.teleport_pending = True
                flight.hit_floor = 0.
                flight.takeoff_escape = flight.takeoff_blocked = False
                flight.visual_epoch += 1
                flight.replay_samples = flight.visual_window = ()
                flight.visual_ground = flight.visual_recent = flight.visual_median = None
                flight.visual_high = False
                flight.terrain_credit = 0.
                flight.ground_xy = flight.ground_xy_time = flight.moved_m = None
                flight.hint_mark = None
                flight.same_plain = flight.crossed_mountain = flight.terrain_invalid = False
                flight.calibration_zone = UNKNOWN_ZONE
                flight.plains_streak = 0
                flight.bound.invalidate()
                if on_foot:
                    zone = flight_zone(flight_zones(sample.region), sample.x, sample.y)
                    flight.bound.land(self._ground_mark, sample.region, (sample.x, sample.y), zone)
                    if scan and getattr(self, "_ground_scan", None):
                        self._ground_scan(sample, teleport=True)
            flight.height = 0.
            flight.awaiting_takeoff = False
            flight.record_ground_level(False, 255)
            flight.last_anchor = flight.anchor_time = None
            if on_foot:
                flight.grounded = getattr(flight, "grounded", 0) + 1
            flight.ground_time = self._ground_mark

    def _walk(self, nav, route, laps, visit, progress, teleported, segment=None, start_index=0):
        """被困后传送回断点重试一次，然后继续剩余航点。助手断过的，接上以后从断的那个点接着飞，不算被困。
        整图的分段（有 segment）路上看准了特殊奇波、说好去抓的，当场断开，办完也从断的那个点接着飞；像、没看准的，拐过去看一眼（look_aside）。"""
        from src.kibo.camera_agent import ChildInputLost
        from src.kibo.map_service import MapService
        from src.kibo.route import Stuck
        from ok.task.exceptions import CaptureException, CaptureBusyException, WaitFailedException
        from cv2 import error as VisionError
        catcher, Spotted = self._catcher, ()        # 这一趟不抓的，什么都不多接
        if catcher is not None:
            from src.tasks.route_catch import AGAIN_M, Spotted
        looker, Aside = self._looker, ()
        if looker is not None:
            from src.tasks.look_aside import Aside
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
                    # 断点切片的本地第 1 点并非整段起点，保留原录制编号供转弯与高度判断。
                    nav.owner_segment_offset = offset
                    if catcher is not None:
                        catcher.free = segment is not None and laps == 1 and route.source != "drawn"        # 绕路、传送、补漏时不断开
                    if looker is not None and segment is not None and laps == 1 and route.source != "drawn":
                        looker.ahead = lambda: route.waypoints[local_index:]
                    try:
                        if looker is None or looker.ahead is None:
                            done = nav.walk(route, laps, visit, checkpoint, teleported=teleported)
                            KiboRouteTask._headway(self, len(route.waypoints))
                            return done
                        done = nav.walk(route, laps, looker.watching(visit), checkpoint, teleported=teleported)
                        KiboRouteTask._headway(self, len(route.waypoints))
                        looker.ahead = None
                        looker.finish(nav, route, visit)            # 这一段飞到头，后面反正要传送走：旁边还有没看准的，顺路去看
                        while catcher is not None and catcher.queue and not looker.halt:         # 看清了、说好去抓的，就在旁边，抓完再看下一只
                            left = len(catcher.queue)
                            if not catcher.clear(AGAIN_M):
                                self._adrift = True         # 高度说不准了：不再去看别的，下一段离得再近也先传送。没办完的下一段接着办
                                break
                            if len(catcher.queue) >= left:
                                break
                            looker.finish(nav, route, visit)
                        return done
                    finally:
                        nav.owner_segment_offset = 0
                        if catcher is not None:
                            catcher.free = False
                        if looker is not None:
                            looker.ahead = None
                except TransferRemainder as recovery:
                    recovery.index += offset
                    raise
                except Stuck:
                    raise
                except Spotted:
                    self._in_navigation = False
                    self._hold_forward(False)
                    offset += local_index
                    route, teleported = replace(route, waypoints=route.waypoints[local_index:]), True
                    if not (catcher.clear(AGAIN_M) and KiboRouteTask._back_on_route(self, nav, route, visit)):
                        retried.discard(offset)     # 走开过一趟，不能当成在这个点上连着卡了两回
                        raise Stuck(1)
                    self._diagnostic(f"从第 {offset+1} 点接着飞")
                    continue
                except Aside:
                    self._in_navigation = False
                    self._hold_forward(False)
                    offset += local_index
                    route, teleported = replace(route, waypoints=route.waypoints[local_index:]), True
                    looker.go(nav, route, visit)
                    if looker.halt:             # 看准了就停的
                        return
                    if catcher is not None and catcher.queue:       # 看清了、说好去抓的，就在旁边，直接去
                        fine = catcher.clear(AGAIN_M) and KiboRouteTask._back_on_route(self, nav, route, visit)
                    else:
                        fine = looker.back(nav, route, visit)
                        if looker.halt:
                            return
                    if not fine:
                        retried.discard(offset)
                        raise Stuck(1)
                    self._diagnostic(f"从第 {offset+1} 点接着飞")
                    continue
                except (CaptureException, CaptureBusyException, WaitFailedException, VisionError, OSError, ChildInputLost) as error:
                    if laps == 1 and KiboRouteTask._helpers_back(self, ask=True):
                        offset += local_index
                        route, teleported = replace(route, waypoints=route.waypoints[local_index:]), True
                        if self._state().mounted is False:
                            nav.initial_denial = KiboRouteTask._mount_up(self) in (MOUNT_DENIED, MOUNT_FAILED)
                        self._diagnostic(f"从第 {offset+1} 点接着飞")
                        continue
                    if isinstance(error, ChildInputLost):
                        raise
                    self._diagnostic(f"第 {offset+local_index+1} 点画面读取失败，保留断点")
                    if getattr(self, "_child", None) is not None:
                        self._restore_game()
                    raise Stuck(local_index+1, nav.last_route_position) from error
                finally:
                    self._in_navigation = False
                    KiboRouteTask._stand(self)
            except Stuck as stuck:
                if route.source == "drawn":
                    raise RuntimeError("画线航点受阻，停止本次扫线") from stuck
                origin = stuck.position
                if origin:
                    if stuck.__cause__ is None and vars(nav).get("_exact_sky_out") is not True:       # 镜头放不平才传送走的，不是那里过不去
                        self._learn_replay_stuck(origin)
                    MapService.instance().add_route_event("stuck", *origin)
                if getattr(self,"_coverage_break",None):
                    self._coverage_break()
                if laps != 1:
                    raise RuntimeError("被地形困住，停止跑图") from stuck
                index = stuck.next_index - 1
                KiboRouteTask._headway(self, index, stuck=True)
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
                if not route.waypoints:
                    return
                self._transfer_window = _TransferWindow("脱困", time.monotonic())
                try:
                    while route.waypoints:
                        self._diagnostic(f"被地形困住：传送脱困，从第 {offset + 1} 个点接着跑")
                        try:
                            teleported = self._transfer(route, self._state, force=True)
                            if teleported and isinstance(vars(self).get("_flight"), FlightHeight):
                                self._flight.retry_transfer = True
                        except ChildInputLost:
                            if not KiboRouteTask._helpers_back(self, ask=True):
                                raise
                            continue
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
                    fix = self._state()
                    if fix.mounted is not True:
                        nav.initial_denial = KiboRouteTask._mount_up(self) in (MOUNT_DENIED, MOUNT_FAILED)
                        fix = self._state()
                    self._finish_transfer_timing(lambda: fix)
                finally:
                    _end_transfer_window(self)

    def _headway(self, passed, stuck=False):
        """又走过了几个点，是不是又被困了。连着被困 STUCK_IN_ROW 次、中间没走过 HEADWAY 个点，抛 NoHeadway：
        一个点最多传送两回就跳过，可是整片地方都认不出位置、按键没用的时候，几十个点能磨一个多小时，大半时间站着。
        按传送点分成的小块各走一次 _walk，所以接着数，不是每块从头数。"""
        row, some = vars(self).get("_stuck_row") or (0, 0)
        some += passed
        if some >= HEADWAY:
            row = some = 0
        row += stuck
        self._stuck_row = row, some
        if row >= STUCK_IN_ROW:
            self._stuck_row = None
            self._hold_forward(False)
            raise NoHeadway(f"连着被困 {row} 次，传送了几回都没往前走")

    def _finish_transfer_timing(self, state):
        started = getattr(self, "_transfer_landed_start", None)
        self._transfer_landed_start = None
        window = vars(self).get("_transfer_window")
        confirmed = (started is not None or window is not None) and state().mounted is True
        _end_transfer_window(self, confirmed)
        if started is not None and confirmed:
            kind = "脱困单次" if window and window.name == "脱困" else "传送"
            self.log_info(f"{kind}至确认骑乘耗时 {time.monotonic()-started:.2f} 秒")
            result = "已骑乘"
        else:
            result = "未确认骑乘"
        steps = vars(self).pop("_transfer_steps", None)
        if steps is not None:
            steps.finish(self, result)

    def _in_the_stack(self, frame, name):
        """要点的传送点和别的图标叠在一起的，游戏先弹出几行名字让人挑（2026-12-29 实机：弗利斯城的节点和「奇波对决」）。
        返回写着它的那一行在哪（0–1）；没弹出来、不止一行像它的是 None。"""
        from src.kibo.teleport import titles_match
        h, w = frame.shape[:2]
        rows = [box for box in self.ocr(.02, .12, .98, .95, frame=frame) or () if titles_match(box.name, name)]
        return ((rows[0].x + rows[0].width / 2) / w, (rows[0].y + rows[0].height / 2) / h) if len(rows) == 1 else None

    def _teleport_to_start(self, route, state, force=False, *, station=None):
        """传送到路线起点附近。用自己的桌面、中途切出去过的，等人回来从头再传，不算失败，几回都行。"""
        was, self._moving = vars(self).get("_moving", False), True         # 传送、落地做到一半断了线的，接回来也接不上（_rejoin）
        outer, leaves = vars(self).get("_leaves"), _Leaves()
        self._leaves = leaves
        if vars(self).get("_city_page"):
            city_hands.shut(self)
        watchers = getattr(getattr(self, "hwnd", None), "visible_monitors", None) if vars(self).get("_child") is None else None
        if isinstance(watchers, list):
            watchers.append(leaves)
        try:
            unlit, away = UNLIT_TRIES, AWAY_TRIES
            while True:
                before, leaves.map = leaves.count, None
                try:
                    return KiboRouteTask._teleport(self, route, state, force, station=station)
                except NotLit as error:                 # 记下来了，再选就不会选到它
                    self.log_info(f"{error}，换一个传送点")
                    if station is not None and getattr(station.point, "land", None) is not None:
                        raise NoStation(str(error)) from error          # 去首领旁边看一眼的，换一站就不是看那里了
                    station, unlit = None, unlit - 1
                    if not unlit:
                        raise NoStation("附近的传送点都还没点亮") from error
                except RuntimeError as error:
                    away -= 1
                    if leaves.count == before or not away:
                        raise
                    self.log_info(f"传送的时候切出去过，从头再传一次（{error}）")
        finally:
            self._moving, self._leaves = was, outer
            if isinstance(watchers, list):
                watchers.remove(leaves)

    def _panel_closes(self, most=1.5):
        """点了「传送」以后，等右边那块面板收起来：每 0.2 秒看一眼，接连两眼都没有了就走。最多等 most 秒，和从前睡满一样，收没收由后面那一眼说了算。
        20261230_071853 的二十回里，这一段回回 1.77 秒，就是写死的一秒半。"""
        until, gone = time.monotonic() + most, 0
        while gone < 2 and time.monotonic() < until:
            self.sleep(.2)
            frame = self.next_frame()
            gone = gone + 1 if frame is not None and not self._panel_visible(frame) else 0

    def _leaves_here(self, observed, state, region, landing, afar, most=2.5):
        """传送点下去了，等真的离开这里：亲眼见到加载的黑屏，或者定位从老远（afar）跳到了落点 150 米以内。返回见没见到黑屏。
        没见到的等满 most 秒，和从前一样：原来那个地方的技能栏也好端端亮着，看得太早会当成已经到了。"""
        from bsm.calibrate import detect_minimap
        until, frame = time.monotonic() + most, observed
        while True:
            if self._loading_screen(frame) and detect_minimap(frame) is None:
                return True
            sample = state()
            if afar and KiboRouteTask._confirmed_landing(sample, region) and dist((sample.x, sample.y), landing) <= 150:
                return False
            if time.monotonic() >= until:
                return False
            self.sleep(.2)
            frame = self.next_frame()

    def _teleport(self, route, state, force=False, *, station=None):
        from apmap.bsm.mapdata import MapData
        from bsm.calibrate import detect_minimap
        from src.kibo.teleport import (normalized_title, register, register_global, titles_match,
                                       world_to_screen, clickable, drag_origin, drag_step, in_view, under_level)

        quiet = {} if getattr(station, "scan", True) else {"scan": False}      # 去首领旁边看的，转完一圈才记扫描账
        previous_unlocated = self._previous_landing_unlocated
        self._previous_landing_unlocated = False  # 其他传送结果都会中断连续失败
        self._transfer_landed_start = None
        self._transfer_steps = None
        self._await_world_after_transfer()
        changing = self._cross_target == route.region       # 刚换过来、还没传送的：人还在另一张图，这时候说「在这张图」的一定认错了（2026-12-27 弗利斯瀑布的水面认成了新芽，连着五次没传成）
        for attempt in range(0 if changing else 11):  # 外区坐标不能用于这条路线，等最多 5 秒取得本区位置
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
        force = vars(self).get("_adrift", False) or force          # 真传送落地了才算数，见 _mark_teleport_ground
        if not force and dist(approx, (start.x, start.y)) * scale_m <= 60:
            return False
        if station is None:
            point, far_point = _select_transfer(self, route.region, start, scale_m, next_legal=drawn,
                                                 into_obstacle=bool(getattr(route, "actions", None)))
        else:
            point, far_point = station.point, False
        if far_point or point is None:
            if point is None:
                if not force and self.config.get("路线来源") == AUTO_PLAN:
                    self.log_info("规划起点附近没有传送点，从当前位置直接飞行")
                    return True
                raise NoStation("从附近的传送点照直飞过去，都要穿过城区、别的禁飞区或者首领领地" if vars(self).get("_off_bosses") is True
                                else f"路线起点 {FAR_TRANSFER_M} 米内没有可用传送点")
            far = dist((point.x, point.y), (start.x, start.y)) * scale_m
            here = dist(approx, (start.x, start.y)) * scale_m if approx else None
            if here is not None and here <= far and not force:
                self.log_info(f"离起点 {here:.0f} 米，比最近传送点（{far:.0f} 米）更近，直接飞过去")
                return True  # 返回 True 让导航跳过「离起点 60 米内」检查
            self.log_info(f"起点附近没有传送点，先传送到 {far:.0f} 米外最近的传送点再飞过去")
        target = point.x, point.y
        swift = vars(self).get("_swift_port") is True     # 只有打群落的开着：看到了就往下走，不睡满
        came = None if blind else (current.x, current.y)
        landing = getattr(point, "land", target)          # 首领的落点离图标几十米：点的是图标，认落点要去落点那里认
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
        self._require_front()                    # 看那一眼的工夫里也可能按了暂停
        started = time.monotonic()
        steps = _TransferSteps(started)
        leaves = self._leaves
        on_map = leaves.map = leaves.count
        self.send_key("m")
        map_open, left = True, False             # left：「传送」点下去了，人多半已经换了地方

        def pressed():
            nonlocal map_open, left
            map_open, left = False, True         # 从这里起，异常清理禁止按 Esc
            self._transfer_pending = True
            leaves.map = None                    # 点下去就开始加载了，加载时切出去的接着等就行，不用重传
            if debug:
                debug.transfer = False
        debug = getattr(self, "_debug", None)
        if debug:
            debug.transfer = True
        try:
            self.sleep(1.2)
            # 只认一次会在地图还没开完时误判（fls 第 18 段 2026-12-09 23:19 连续两次），改为连读三帧。Claude
            # 城区里开地图有时超过 1.2 秒（fls 第 18、21 段 2026-12-09），多等几帧（最多约 3 秒）。Claude
            opened, presses = self._map_title_steady(tries=8), 1
            for _ in range(2):
                if opened or not KiboRouteTask._still_in_world(self):
                    break
                presses += 1
                self.log_info("地图没打开，还在大世界里，再按一次")        # 刚关掉别的页面、刚捡完东西时，按键会被游戏吞掉
                self._require_front()
                self.send_key("m")
                self.sleep(1.2)
                shown = None if vars(self).get("_map_opened") else KiboRouteTask._fresh_look(self)       # 那一句只亮两三秒，先留一张；地图真没打开才拿它认字，城区里开得慢
                opened = self._map_title_steady(tries=8)
                if not opened and shown is not None and KiboRouteTask._story_told(self, shown):
                    KiboRouteTask._pause_here(self, tested.STOPS["story"])
            if not opened and presses == 3:
                opened = deaf_hands.settle(self, state, started)         # 按键一下都不理了的，别怪传送、怪地形
            if not opened:
                raise RuntimeError("未确认地图标题，停止传送")
            self._map_opened = True
            deaf_hands.opened(self)
            steps.step("选点")
            if blind and not select_destination:
                shown = KiboRouteTask._note_region(self)
                if shown is not None and shown != route.region:
                    self.log_info(f"大地图现在是{KiboRouteTask._map_name(shown)}，先换到{REGION_NAMES.get(route.region, route.region)}")
                    select_destination = True
            if select_destination:
                self._open_region(route.region)
            scales = None
            # 传送点可能在好几屏之外：一直拖到看见为止，不限次数；
            # 只有连续 3 次拖动都没让传送点靠近画面中心（拖不动/被挡住）才放弃。
            zoomed = False
            cleared_panel = False
            best_gap, stalls, drags = None, 0, 0
            zoom_clicks = 0
            bad_origins, last_origin, last_center, planned = [], None, None, None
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
                    if captured and not select_destination and (blind or KiboRouteTask._note_region(self) != route.region):
                        self._open_region(route.region)   # 拖过也可能是拿错图碰巧配上的：换到这张图从头再找。认错了位置的也一样，标题写着别的图、读不出来的都换一次，反正不换就是报错
                        select_destination, blind, approx = True, True, None
                        scales, best_gap, stalls, last_origin = None, None, 0, None
                        continue
                    raise RuntimeError("冒险地图配准失败")
                scale, center, _ = match
                if (last_origin is not None and last_center is not None and last_origin not in bad_origins
                        and dist(center, last_center) * scale < .03 * w):
                    bad_origins.append(last_origin)  # 上次拖动地图基本没动：这个起点不好用
                if planned is not None and getattr(self, "_recorder", None):
                    self._recorder.flight(map_drag_off=[round((a - b) * scale) for a, b in zip(center, planned)],   # 比该到的地方差几个屏幕像素
                                          map_drag_want=[round((a - b) * scale) for a, b in zip(planned, last_center)], map_drag_s=drag_s)      # 想走几个像素、这一下拖了几秒
                last_center, planned = center, None
                sx, sy = world_to_screen(target, center, scale, (w, h))
                x, y = sx / w, sy / h
                if clickable(x, y) or stalls and in_view(x, y):     # 地图拖到边了挪不动，压着缩放条也只好点
                    break
                gap = dist((x, y), (.5, .5))
                self.log_debug(f"传送拖图 {drags}：中心 ({center[0]:.0f},{center[1]:.0f}) 比例 {scale:.3f} 目标屏幕 ({x:.2f},{y:.2f})")
                if best_gap is None or gap < best_gap - .05:
                    best_gap, stalls = gap, 0
                else:
                    stalls += 1
                    # 传送点在地图边缘：地图拖到边就不再移动，目标一直在屏幕外（fls 第 10 段起点 y=1.22，
                    # 2026-12-09）。点地图底部的「−」缩小再找，最多两次。Claude
                    if stalls >= 2 and zoom_clicks < 2 and (not (0 <= x <= 1 and 0 <= y <= 1) or under_level(x, y)):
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
                # 起点 = 中心 − 位移/2，拖太长时起点会落到左上楼层面板上，拖动无效（v4 fls 13 段起点 6 次拖图中心不变，2026-12-08）。Claude
                dx, dy = drag_step(.5 - x, .5 - y, short=bool(bad_origins))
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
                steps.step("拖动")
                # 后台桌面的输入助手松手前会停一下，图不会滑，不用慢慢拖；上一下没拖动的，慢一点、多等一会儿
                quick = self._child is not None and not stalls
                drag_s = .25 if quick else .5
                self.swipe_relative(ox, oy, ox+dx, oy+dy, duration=drag_s, settle_time=.2 if quick else .5 + .5 * stalls)
                steps.step("选点")
                drags += 1
                approx = planned = center[0] - dx*w/scale, center[1] - dy*h/scale
                scales = (scale,)

            if not self._map_title_steady():
                raise RuntimeError("地图标题已消失，停止传送")
            self._require_front()
            self.click(x, y, after_sleep=.8)
            # 冷启动刚进大世界时面板 0.8 秒内常还没弹出（2026-12-10 fls 第 1 段连续两次「未确认传送点面板」，
            # 之前同一点都成功）：再等最多 2 秒，仍没有就补点一次。Claude
            # 补过以后再多等几眼，不再点：面板的内容可能来得慢。
            panel, row = self.next_frame(), None
            for retry in range(PANEL_LOOKS):
                if panel is not None and self._panel_visible(panel):
                    break
                if row is None and panel is not None and (row := KiboRouteTask._in_the_stack(self, panel, point.name)) is not None:
                    self._require_front()
                    self.log_info(f"「{point.name}」和别的图标叠在一起，在弹出来的那几行里点它")
                    self.click(*row, after_sleep=.8)
                elif retry == 3:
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
                raw = "".join(str(getattr(box, "raw_name", None) or box.name) for box in boxes)
                own = game_locale.detect(raw) not in game_locale.SERVERS and not game_locale._kana(raw)          # 名字是简体的。「芽吹の谷」只有一个假名，也是外文
                title = normalized_title("".join(box.name for box in boxes))
            except Exception:
                title, own = "", False
            self._feedback("teleport_panel", panel)
            lang = server_trial.real(self)
            plain = vars(self).get("_screen_lang") == servers.CN          # 外服打了汉化的：名字也对得了字，对不上照样停。只有名字还是外文的才照位置认
            matched = (lang != "ja" or plain) and title and titles_match(title, point.name)
            if title and not matched and (lang not in game_locale.SERVERS or plain and own):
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
            steps.step("确认")
            # 「传送」偶尔点了没反应（面板动画没完）：面板还在就再点，最多 3 次
            for attempt in range(3):
                frame = self.next_frame()
                if frame is None or not self._panel_visible(frame) or not self._map_title_visible(frame):
                    raise RuntimeError("未确认地图和传送点面板，停止传送")
                map_open = map_open or KiboRouteTask._abroad(self)        # 外服没认出按钮的，地图和面板都还开着，出错那里会关
                if KiboRouteTask._not_lit(self, frame) and KiboRouteTask._still_dark(self):
                    self.__dict__.setdefault("_panel_fail", {})[route.region, round(target[0]), round(target[1])] = 2         # 这一趟不再选它（_transfer_data）
                    map_open = True                    # 面板和地图都还开着，出错那里会关
                    raise NotLit(f"传送点「{point.name}」还没点亮")
                self._require_front()
                if self._child is not None:
                    pressed()                 # 助手断在这一下里的，点没点下去说不准，当点过了
                else:
                    map_open = True           # 刚看清面板还开着。自己的桌面上，click 里还要等盖着的窗口让开：那时切出去过的、最后没点成的，人都还在原处
                if self.click(.871, .926) is False and self._child is None:         # 弹出了月卡，没有点下去
                    self.sleep(.5)
                    continue
                pressed()
                KiboRouteTask._panel_closes(self) if swift else self.sleep(1.5)
                for _ in range(4):
                    observed = self.next_frame()
                    if observed is not None:
                        break
                    self.sleep(.3)
                else:
                    raise RuntimeError("传送后未取得面板画面")
                if not self._panel_visible(observed):
                    break
                left, leaves.map = False, on_map  # 面板还在：没点动，人还在原处，可能正悬在半空
                if attempt < 2:
                    self.log_info(f"「传送」没有反应，再点一次（第 {attempt + 2} 次）")
            else:
                raise RuntimeError("连续 3 次点「传送」都没有反应")
            self._shown_region = None            # 人已经不在原来那张图了
            steps.step("加载")
            gone = swift and KiboRouteTask._leaves_here(self, observed, state, route.region, landing, came is not None and dist(came, landing) > 150)
            if not swift:
                self.sleep(2.5)
            # 只算加载画面之外的时间：传送加载有时要二三十秒，加载中也不能按「前进」
            stable, ready, loading_logged = 0, 0.0, False
            saw_hud = prior_requested = False
            loaded = gone or self._loading_screen(observed) and detect_minimap(observed) is None        # 亲眼见过加载画面了。加载得快的，只有刚点完那一眼看得到
            restarted = False
            same_fixes, fix_at = 0, -math.inf

            def in_range(sample):
                if station is None:
                    return True
                waypoint = station.waypoint
                return dist((sample.x, sample.y), (waypoint.x, waypoint.y)) * scale_m <= ALTERNATE_STATION_M

            early_walk = False
            reject_early = self._landing_rejections("提前前进")
            eligible = (station is None and self._last_transfer in _EARLY_LANDING
                        and vars(self).get("_owner_replay") is True)
            hurry, hud_at = KiboRouteTask._whole_map_now(self), None      # 跑整张图的早点自救。别的照旧：捡蛋、捡宝箱、打群落没有人替它换站

            def patience():
                """还认不出位置的，有效等待到多少秒为止。"""
                if not hurry or hud_at is None:
                    return 45 if saw_hud else 25
                return min(45., hud_at + LAND_WAIT_S + (WALK_WAIT_S if early_walk else 0.))

            def reading():
                """定位线程正把地图重新读一遍（12 秒还认不出的，下面就叫它重开）：读好以前开图、往前走都没有用。"""
                locator = vars(self).get("_route_locator")
                return getattr(locator, "restart_requested", False) is True or getattr(locator, "status", "") == "正在加载地图"
            began = last = time.monotonic()
            give_up, asked, away = began + LAND_S, False, leaves.count

            def in_time():
                """切出去等人回来的那一段不算：回来从头数。"""
                nonlocal began, give_up, asked, away
                if leaves.count != away:
                    began, asked, away = time.monotonic(), False, leaves.count
                    give_up = began + LAND_S
                return time.monotonic() < give_up
            while ready < patience() and in_time():
                now = time.monotonic()
                step, last = min(now - last, WAIT_STEP_S), now        # 卡着没有新画面的那段不算等过
                KiboRouteTask._stand(self, "load")
                frame = self.next_frame()
                grabbed = time.monotonic()
                dark = self._loading_screen(frame)
                loading = frame is None or dark or self._panel_visible(frame)
                black = dark and detect_minimap(frame) is None
                if frame is None or black:      # 游戏卡住过两分半才加载完（2026-12-23）：接着等，别丢掉这个点。面板还开着的、落在黑地方的不算
                    give_up = min(began + LOAD_S, max(give_up, now + AFTER_LOAD_S))
                    if (watch := vars(self).get("_stall")) is not None:
                        watch.beat()
                    if KiboRouteTask._helpers_back(self):      # 取不到画面的，也可能是助手断了。等它接上花的不算，从头数
                        began, asked = time.monotonic(), False
                        give_up = began + LAND_S
                        continue
                    if self._child is not None and not asked and now - began >= LAND_S:
                        asked = True
                        if gone := KiboRouteTask._game_lost(self):
                            raise RuntimeError(f"传送的时候{gone}")
                before_title = time.monotonic()
                title = not loading and self._map_title_visible(frame)
                if not saw_hud:
                    steps.hud_frames += 1
                    steps.hud_grab_s += grabbed - now
                    steps.hud_loading += int(bool(loading))
                    steps.hud_title += int(bool(title))
                    if not loading:
                        steps.hud_title_s += time.monotonic() - before_title
                if loading or title:
                    steps.step("加载")
                    stable = same_fixes = 0
                    if not loading_logged:
                        loading_logged = True
                        # 加载画面出现前的等待不算：2026-12-10 fls 第 5 段，点传送后 25 秒才出加载画面，加载完 6 秒就判超时。Claude
                        ready = 0.0
                        self.log_info("传送加载中，等加载完再确认落点")
                    if black and not loaded:             # 前面可能只是卡了一下、没有画面
                        loaded, ready = True, 0.0
                    if loading:
                        KiboRouteTask._mind_box(self)
                    self.sleep(.2 if swift else .5)
                    continue
                steps.step("等技能栏" if not saw_hud else "等定位")
                ready += step
                before_hud = time.monotonic()
                hud = self._world_hud(frame)
                if not saw_hud:
                    steps.hud_hits += int(bool(hud))
                    steps.hud_detect_s += time.monotonic() - before_hud
                stable = stable + 1 if hud else 0
                saw_hud |= stable >= 2
                if loaded and stable >= 2 and (hud_at is None or reading()):         # 没见过加载画面的可能还没走，看到的技能栏是原来那个地方的
                    hud_at = ready
                if saw_hud:
                    steps.step("等定位")
                sample = state()
                same_region = self._confirmed_landing(sample, route.region)
                near = same_region and dist((sample.x, sample.y), landing) <= 150
                if not (same_region and in_range(sample)):
                    same_fixes = 0
                elif not swift or now - fix_at >= .5:            # 看得勤了，隔不到半秒的多半是同一次定位，不算两拍
                    same_fixes, fix_at = same_fixes + 1, now
                if (stable >= 2 and not same_region and not prior_requested and ready < 12
                        and self.config.get("传送先验重定位", False) is True):
                    prior_requested = True
                    request = getattr(self._route_locator, "request_landing_prior", None)
                    if callable(request):
                        request(route.region, *landing)
                if saw_hud and ready >= 12 and not same_region and not restarted:
                    from src.kibo.map_service import MapService
                    service = MapService.running()
                    if service is not None:
                        service.restart_requested = True
                    restarted = True
                # 超时最后一拍才见技能栏：只补一帧，不把它计入允许前进或开图的稳定帧数。
                if (not saw_hud and stable == 1 and ready >= 25 and not near
                        and same_fixes < 2 and time.monotonic() + .5 < give_up):
                    steps.step("等定位")
                    check = self._last_landing_check(frame, state, route.region, landing, give_up)
                    if check is None:
                        self.log_info("落地末帧复核未确认，保留原超时处理")
                        break
                    sample, near = check, True
                    self.log_info("落地末帧复核确认同区近点，免重传")
                # 异站偏离图标需连续两拍正式定位都在选站航点的进场范围内。
                if near or same_fixes >= 2:
                    self._cross_target = None
                    if near:
                        vars(self).setdefault("_landing_history", {})[self._last_transfer] = 1
                    else:
                        self.log_info("落点偏离传送目标，按当前同区定位继续")
                    self._transfer_pending = False
                    KiboRouteTask._camera_reset(self)
                    self._transfer_landed_start = started
                    if self._grid_landing_allows_ground(route, sample):
                        self._mark_teleport_ground(sample, **quiet)
                    else:
                        self._mark_teleport_ground(sample, ground=False)
                        self.log_info("三维落点校验未通过：不把传送点登记为已触地，传送后的升高越障照常")
                    steps.step("落地准备")
                    self._transfer_steps = steps
                    return True
                if (eligible and not early_walk and ready >= (25 if hud_at is None or not hurry else patience()) and stable >= 2 and not sample.located
                        and self._landing_action(state, walk=True, deadline=give_up, reject=reject_early)):
                    early_walk = True
                    self.log_info(f"落地后认不出位置，落地自救：有效等待 {ready:.2f} 秒，先前进 1.2 秒")
                self.sleep(.2 if swift else .5)
            if ready < min(25, patience()):
                raise RuntimeError(f"传送加载或等待画面超过 {time.monotonic() - began:.0f} 秒")
            if saw_hud:
                if not early_walk:
                    self.log_info("落地后认不出位置，复核画面后尝试开关地图和前进")
                window = vars(self).get("_transfer_window")
                first_city = (early_walk and not previous_unlocated
                              and self._last_transfer == ("fls", 4347, 2483)
                              and window is not None and window.name == "段首" and window.failures == 0
                              and not getattr(self, "_transfer_failures", 0))
                spare = hurry and station is None and KiboRouteTask._other_station(self, route)
                sample = self._landing_rescue(state, route.region, early_walk, first_city=first_city, **({"tries": 1} if spare else {}))
                locator = self._route_locator
                last_region = locator.region if locator is not None else None
                wrong_region = last_region is not None and last_region != route.region
                if (sample is None and locator is not None and (previous_unlocated or wrong_region) and not (spare and reading())
                        and locator.request_locator_reset(route.region)):
                    self.log_info("定位长时间失灵，重置定位模块")
                    sample = None if spare else self._wait_landing_fix(state, route.region, 30)      # 有别的站可换的，传过去的工夫它就好了
                if sample is not None and (in_range(sample) or dist((sample.x, sample.y), landing) <= 150):
                    self._cross_target = None
                    self._transfer_pending = False
                    KiboRouteTask._camera_reset(self)
                    self._transfer_landed_start = started
                    if self._grid_landing_allows_ground(route, sample):
                        self._mark_teleport_ground(sample, **quiet)
                    else:
                        self._mark_teleport_ground(sample, ground=False)
                        self.log_info("三维落点校验未通过：不把传送点登记为已触地，传送后的升高越障照常")
                    steps.step("落地准备")
                    self._transfer_steps = steps
                    return True
                vars(self).setdefault("_landing_history", {})[self._last_transfer] = -1
                self._previous_landing_unlocated = True
                KiboRouteTask._keep_minimap(self)
                raise LandingUnlocated("加载后仍未取得同区定位")
            raise RuntimeError("加载后 25 秒未等到稳定的大世界技能栏")
        except RuntimeError as error:
            leaves.map = None                # 下面要收地图，那时已经重新看过了
            self._transfer_pending = not map_open
            if left:                         # 上一段的高度、召唤带高的都不能再用
                self._mark_teleport_ground()
            if not isinstance(error, SwitchedAway):
                self._diagnostic(f"传送出错：{error}")
            if map_open and self._game_front():
                self._close_map_ui()
            raise
        finally:
            if self._transfer_steps is not steps:
                steps.finish(self, "中止")
            if debug:
                debug.transfer = False

    @staticmethod
    def _confirmed_landing(sample, region):
        return sample.located and sample.region == region and not getattr(sample, "provisional", False)

    def _last_landing_check(self, previous, state, region, target, give_up):
        """沿用原末次等待，只在两帧场景不同且第二帧定位可信时接受近点。"""
        from ok.task.exceptions import CaptureBusyException, CaptureException
        deadline = min(give_up, time.monotonic() + 2.5)
        self.sleep(.5)
        self._require_front()
        if time.monotonic() >= deadline:
            return None
        try:
            frame = _short_capture(self)
        except (CaptureBusyException, CaptureException):
            return None
        if (frame is None or frame.shape != previous.shape or time.monotonic() >= deadline
                or self._loading_screen(frame) or self._panel_visible(frame)):
            return None
        h, w = frame.shape[:2]
        center = np.s_[h//4:3*h//4, w//4:3*w//4]
        if (np.array_equal(previous[center], frame[center]) or self._map_title_visible(frame)
                or time.monotonic() >= deadline or not self._world_hud(frame)):
            return None
        sample = state()
        self._require_front()
        if (time.monotonic() < deadline and self._confirmed_landing(sample, region)
                and math.dist((sample.x, sample.y), target) <= 150):
            return sample
        return None

    def _landing_rejections(self, step):
        # 每步每种原因只记第一次，避免轮询淹没动作日志。
        seen = set()

        def reject(reason):
            if reason not in seen:
                seen.add(reason)
                self.log_info(f"落地自救：{step}拒绝，{reason}")
            return False

        return reject

    def _landing_frame(self):
        # 前进和开图要求两帧场景有变化。冒险地图本身可以完全静止，收图不走这里。
        from ok.task.exceptions import CaptureBusyException, CaptureException
        try:
            started = time.monotonic()
            first = _short_capture(self)
            if first is None:
                return None, "未取得画面"
            if self._loading_screen(first) or self._panel_visible(first):
                return None, "加载或详情面板"
            first = first.copy()
            self.sleep(.1)
            frame = _short_capture(self)
        except (CaptureBusyException, CaptureException):
            return None, "取帧失败"
        if frame is None or first.shape != frame.shape or time.monotonic() - started > 1.:
            return None, "缺帧、尺寸变化或取帧超时"
        if self._loading_screen(frame) or self._panel_visible(frame):
            return None, "加载或详情面板"
        # 只看场景中心，避免边角时钟或 HUD 动画把冻结的场景算成新画面。
        h, w = frame.shape[:2]
        scene = np.s_[h//4:3*h//4, w//4:3*w//4]
        if np.array_equal(first[scene], frame[scene]):
            return None, "场景静止"
        return frame, None

    def _landing_action(self, state, *, walk, deadline=math.inf, reject=None):
        from bsm.calibrate import detect_minimap
        reject = reject or self._landing_rejections("前进" if walk else "开图")
        started = time.monotonic()
        frame, reason = self._landing_frame()
        if frame is None:
            return reject(reason)
        if not self._world_hud(frame):
            return reject("未见技能栏")
        if detect_minimap(frame) is None:
            return reject("未见小地图")
        if self._map_title_visible(frame):
            return reject("地图标题可见")
        self._require_front()
        if state().located:
            return reject("定位已恢复")
        if time.monotonic() >= min(deadline, started + 1.):
            return reject("画面过期或本步超时")
        if walk:
            self._tap(self.config.get("前进键"), 1.2)
        else:
            self.send_key("m")
        return True

    def _close_landing_map(self, *, deadline=math.inf, reject=None):
        """只点同一新取帧上核实的普通地图关闭按钮。最多三次，最后两拍仅复核。"""
        from ok.task.exceptions import CaptureBusyException, CaptureException
        from src.kibo.game_launcher import decision
        reject = reject or self._landing_rejections("收图")
        absent = 0
        clicked = False
        for attempt in range(5):
            started = time.monotonic()
            if started >= deadline:
                break
            try:
                frame = _short_capture(self)
            except (CaptureBusyException, CaptureException):
                frame = None
            delay = .4
            if frame is None or self._loading_screen(frame) or self._panel_visible(frame):
                absent = 0
                reject("缺帧、加载或详情面板")
            elif not self._map_title_visible(frame):
                absent += 1
                # M 后标题可能迟到，点后也可能漏读一拍。缺帧、加载、面板不能证明收起。
                if absent >= 2 and (clicked or attempt >= 2):
                    return True
                if not clicked:
                    reject("暂未见地图标题，等待复核")
            else:
                absent = 0
                if attempt >= 3:
                    break
                action, box = decision(self.ocr(frame=frame) or (), world=False, size=frame.shape[:2])
                if action != "点击" or box.name != "关闭地图":
                    reject(f"未核实关闭地图（{action}）")
                else:
                    self._require_front()
                    if time.monotonic() >= min(deadline, started + 1.):
                        reject("画面过期或本步超时")
                    else:
                        self.click((box.x + box.width / 2) / box.base[0], (box.y + box.height / 2) / box.base[1])
                        clicked = True
                        delay = 1.2
            if attempt < 4:
                self.sleep(max(0., min(delay, deadline - time.monotonic())))
        return reject("地图未收起或无法复核")

    def _other_station(self, route):
        """落地认不出位置的话，外面那一层会不会换到附近别的传送点再传（_segment_start、_block_landing_retry）。看不出来的当没有。"""
        if vars(self).get("_may_swap") is not True:
            return False
        try:
            return _alternate_station(self, route, {self._last_transfer}) is not None
        except Exception as error:
            self.log_info(f"附近有没有别的传送点没查成：{error}")
            return False

    def _keep_minimap(self):
        """到最后也没认出来的，把这时候的小地图存一张在本机的跑图记录里，好查为什么。"""
        frame = KiboRouteTask._fresh_look(self)
        if frame is not None and frame.size:
            h, w = frame.shape[:2]
            KiboRouteTask._still(self, f"landing_lost_{datetime.now(BEIJING):%H%M%S}", frame[:round(h * .36), :round(w * .22)])

    def _landing_rescue(self, state, region, early_walk, *, first_city=False, tries=3):
        # 沿用前置等待 2 秒、开图等待 10 秒和三个 1.2 + 8 秒步长。重试共用本步截止时间。tries：最多往前走几次。
        for i in range(5):
            if i:
                self.sleep(.5)
            if state().located:
                return self._wait_landing_fix(state, region, 3)

        pending = closed = False
        walks = 0
        last_walk = None
        reject_close = self._landing_rejections("收图")
        for step in range(1 + tries):
            walk = step > 0
            number = step + int(early_walk)
            label = f"第 {number} 次前进" if walk else "开图"
            remaining = not walk or number <= 3
            deadline = time.monotonic() + (9.2 if walk else 10.)
            reject = self._landing_rejections(label)
            if not remaining:
                if first_city and closed and not pending and walks == 2 and last_walk is not None:
                    # 城邦 5 首次：已验证关图且三次前进全部执行，保留末步后的 8 秒。
                    # 之后仍走原来的同区检查、失败计数与重试，不直接发键。
                    deadline = min(deadline, last_walk + 8.)
                    self.log_info("落地自救：城邦首试已走满三次，末步后等足八秒即复核")
                else:
                    self.log_info("落地自救：已用完前进次数，仅等定位")
            elif pending:
                reject("地图未收起")
            while time.monotonic() < deadline:
                if pending:
                    if not walk and self._close_landing_map(deadline=deadline, reject=reject_close):
                        pending = False
                        closed = True
                        self.log_info("落地自救：复核地图标题已消失")
                elif state().located:
                    return self._wait_landing_fix(state, region, 3)
                elif remaining and self._landing_action(
                        state, walk=walk, deadline=deadline - (1.2 if walk else 0.), reject=reject):
                    remaining = False
                    self.log_info(f"落地自救：{label}已执行")
                    if walk:
                        walks += 1
                        last_walk = time.monotonic()
                    else:
                        # 原开图动画、点击后等待、收图缓冲各一次。后续重试不得续期。
                        deadline += 1.5 + 1.2 + 1.
                        pending = True
                        self.sleep(1.5)
                    continue
                self.sleep(max(0., min(.5, deadline - time.monotonic())))
            if not pending and state().located:
                return self._wait_landing_fix(state, region, 3)
        return None

    def _wait_landing_fix(self, state, region, seconds):
        deadline = time.monotonic() + seconds
        while True:
            sample = state()
            if self._confirmed_landing(sample, region):
                return sample
            if time.monotonic() >= deadline:
                return None
            self.sleep(.5)

    @staticmethod
    def _mesh_route_from_plan(plan):
        """Convert a verified mesh plan into one executable route.

        The planner remains pure and owns mesh validation. This adapter only
        preserves the ordered pixel path and metadata needed by the existing
        route task. It never falls back to a recorded route.
        """
        from collections.abc import Mapping
        from src.kibo.contracts import MeshRoutePlan

        if not isinstance(plan, MeshRoutePlan) or plan.executable is not True:
            raise RuntimeError(getattr(plan, "reason", "自主网格计划不可执行") or "自主网格计划不可执行")
        if len(plan.legs) != 1:
            raise RuntimeError("自主网格包含多个不连通航段，需分段传送执行")
        points = []
        windows = []
        visits = []
        for leg in plan.legs:
            windows.append(tuple(leg.altitude_window))
            visits.extend(leg.visits)
            for item in leg.points:
                if not isinstance(item, Mapping):
                    raise ValueError("自主网格计划点位格式错误")
                pixel = item.get("pixel")
                if pixel is not None:
                    if (not isinstance(pixel, (tuple, list)) or len(pixel) != 2):
                        raise ValueError("自主网格计划像素坐标错误")
                    x, y = pixel
                else:
                    x, y = item.get("x"), item.get("y")
                if type(x) not in (int, float) or type(y) not in (int, float):
                    raise ValueError("自主网格计划像素坐标缺失")
                if not (math.isfinite(float(x)) and math.isfinite(float(y))
                        and 0 <= float(x) < 8192 and 0 <= float(y) < 8192):
                    raise ValueError("自主网格计划像素坐标越界")
                point = (float(x), float(y))
                if points and point == (points[-1].x, points[-1].y):
                    continue
                points.append(Waypoint(*point, scan=bool(item.get("scan", True)), mount=True))
        if len(points) < 2:
            raise ValueError("自主网格计划没有足够航点")
        mesh_metadata = {
            "plan_schema": plan.schema,
            "mesh_version": plan.mesh_version,
            "mesh_digest": plan.mesh_digest,
            "executable": plan.executable,
            "altitude_windows": tuple(windows),
            "visits": tuple(dict.fromkeys(visits)),
        }
        return Route(f"自主网格 {plan.region}", plan.region, points,
                     source=MESH_SOURCE, mesh_metadata=mesh_metadata)

    @staticmethod
    def _reject_external_mesh_route(route):
        """A mesh route loaded from JSON is never trusted as an execution plan."""
        if getattr(route, "source", None) == MESH_SOURCE:
            raise RuntimeError("网格路线必须由当前规划器生成，不能从路线文件执行")
        return route

    def _load_mesh_route(self, state):
        """Build the opt-in mesh route or fail closed."""
        sample = state()
        if not sample.located or not sample.region:
            raise ValueError("自主网格需要先取得当前区域定位")
        from src.kibo import susu
        from src.kibo.contracts import MeshRouteRequest
        from src.kibo.patrol_mesh.apc_local import VERSION
        from src.kibo.mesh_route_planner import plan_mesh_route
        from src.kibo.mesh_execution_gate import DEFAULT_AUDIT, check_mesh_audit

        folder = Path(__file__).resolve().parents[2] / "user_data" / "terrain_local" / VERSION
        request = MeshRouteRequest(
            region=sample.region,
            mesh_version=VERSION,
            risk_ack=self.config.get("我已了解键鼠模拟的封号风险") is True,
            allow_input=True,
        )
        plan = plan_mesh_route(request, folder, susu.load())
        allowed, reason = check_mesh_audit(
            DEFAULT_AUDIT,
            region=plan.region,
            mesh_version=plan.mesh_version,
            mesh_digest=plan.mesh_digest,
        )
        if not allowed:
            raise RuntimeError(f"自主网格安全门未通过：{reason}")
        route = self._mesh_route_from_plan(plan)
        self.log_info(
            f"自主网格计划已加载：区域={plan.region} 网格={plan.mesh_version} "
            f"摘要={plan.mesh_digest[:12]} 航段={len(plan.legs)} 航点={len(route.waypoints)} "
            f"目标={len(route.mesh_metadata.get('visits', ())) }"
        )
        return route

    def _load_mesh_entry_route(self, state):
        """Build one explicitly selected, local entry smoke route."""
        from src.kibo import susu
        from src.kibo.contracts import MeshEntrySmokeRequest
        from src.kibo.mesh_entry_smoke import DEFAULT_AUDIT, plan_mesh_entry_smoke
        from src.kibo.patrol_mesh.apc_local import VERSION

        sample = state()
        if (not sample.located or not sample.region
                or not all(isinstance(value, (int, float)) and math.isfinite(float(value))
                           for value in (sample.x, sample.y))):
            raise RuntimeError("单入口冒烟需要当前已确认定位")
        if sample.mounted is not True:
            raise RuntimeError("单入口冒烟要求当前已经骑乘")
        station = str(self.config.get("单入口站点") or "").strip()
        if not station:
            raise RuntimeError("单入口冒烟必须选择入口站点")
        request = MeshEntrySmokeRequest(
            region=sample.region,
            station=station,
            origin_pixel=(float(sample.x), float(sample.y)),
            mesh_version=VERSION,
            risk_ack=self.config.get("我已了解键鼠模拟的封号风险") is True,
            allow_input=True,
            max_distance_m=float(self.config.get("单入口最大距离(米)", 30.0)),
        )
        folder = Path(__file__).resolve().parents[2] / "user_data" / "terrain_local" / VERSION
        project_root = Path(__file__).resolve().parents[2]
        plan = plan_mesh_entry_smoke(
            request, folder, susu.load(), audit_path=project_root / DEFAULT_AUDIT
        )
        route = self._mesh_route_from_plan(plan)
        route.mesh_metadata.update({
            "entry_smoke": True,
            "entry_station": station,
            "entry_origin": (float(sample.x), float(sample.y)),
            "entry_target": tuple((point["x"], point["y"]) for point in plan.legs[0].points)[-1],
            "entry_max_distance_m": request.max_distance_m,
            "mesh_folder": str(folder),
        })
        if len(route.waypoints) != 2 or route.mesh_metadata.get("visits"):
            raise RuntimeError("单入口冒烟计划不是两点无目标短段")
        self.log_info(
            f"单入口计划已加载：区域={plan.region} 站点={station} "
            f"网格={plan.mesh_version} 路径={len(route.waypoints)}"
        )
        return route

    @staticmethod
    def _entry_smoke_guard(route, sample, expected_child, current_child,
                           expected_generation, current_generation, *,
                           radius_m=None):
        """Return a fail-closed reason for one bounded entry sample."""
        if current_child is not expected_child or expected_child is None:
            return False, "子会话绑定已变化"
        if (expected_generation is not None
                and current_generation != expected_generation):
            return False, "定位服务代次已变化"
        if (getattr(route, "source", None) != MESH_SOURCE
                or len(getattr(route, "waypoints", ())) != 2
                or not getattr(route, "mesh_metadata", {}).get("entry_smoke")
                or getattr(route, "mesh_metadata", {}).get("visits")):
            return False, "单入口路线边界无效"
        if (not getattr(sample, "located", False)
                or getattr(sample, "region", None) != getattr(route, "region", None)
                or getattr(sample, "mounted", None) is not True):
            return False, "定位区域或骑乘状态已变化"
        metadata = getattr(route, "mesh_metadata", {})
        target = metadata.get("entry_target")
        try:
            x, y = float(sample.x), float(sample.y)
            tx, ty = float(target[0]), float(target[1])
            scale = float(sample.m_per_px)
            maximum = float(metadata["entry_max_distance_m"])
        except (KeyError, TypeError, ValueError):
            return False, "入口终点或比例尺无效"
        limit = maximum if radius_m is None else float(radius_m)
        if (not all(math.isfinite(value) for value in (x, y, tx, ty, scale, maximum, limit))
                or scale <= 0 or maximum <= 0 or limit <= 0):
            return False, "入口终点或比例尺无效"
        distance_m = math.dist((x, y), (tx, ty)) * scale
        if distance_m > limit + 1e-4:
            return False, (f"未在入口终点范围内（当前={distance_m:.2f}米，"
                           f"上限={limit:.2f}米）")
        return True, ""

    @staticmethod
    def _entry_smoke_mesh_snapshot_guard(route):
        """Recheck the exact local mesh that produced a bounded entry plan."""

        metadata = getattr(route, "mesh_metadata", {})
        folder = metadata.get("mesh_folder") if isinstance(metadata, dict) else None
        if not folder:
            return False, "\u5355\u5165\u53e3\u8def\u7ebf\u7f3a\u5c11\u7f51\u683c\u5feb\u7167\u76ee\u5f55"
        try:
            from src.kibo.mesh_execution_gate import check_mesh_snapshot
            return check_mesh_snapshot(
                folder,
                region=route.region,
                mesh_version=metadata["mesh_version"],
                mesh_digest=metadata["mesh_digest"],
            )
        except (KeyError, TypeError, ValueError, OSError):
            return False, "\u5355\u5165\u53e3\u7f51\u683c\u5feb\u7167\u65e0\u6cd5\u590d\u6838"

    def _absorb_tick(self, sample, generation):
        """Publish optional read-only observations without touching navigation."""

        diagnostics = vars(self).get("_absorb_diagnostics")
        if diagnostics is None or not diagnostics.enabled:
            return
        try:
            diagnostics.observe_frame(
                getattr(self, "frame", None),
                generation=generation,
            )
            x, y = getattr(sample, "x", None), getattr(sample, "y", None)
            if (getattr(sample, "located", False) and
                    isinstance(x, (int, float)) and isinstance(y, (int, float)) and
                    math.isfinite(float(x)) and math.isfinite(float(y))):
                diagnostics.observe_progress(
                    (float(x), float(y)),
                    generation=generation,
                )
        except Exception as error:
            # Diagnostic failures must never change a route or block cleanup.
            if not vars(self).get("_absorb_error_logged", False):
                self._absorb_error_logged = True
                self.log_info(f"\u65c1\u8def\u8bca\u65ad\u5df2\u505c\u7528: {type(error).__name__}")
                from src.kibo.absorb_diagnostics import AbsorbDiagnostics
                self._absorb_diagnostics = AbsorbDiagnostics()

    def _execute_entry_smoke(self, nav, route, state, service, show_route):
        """Execute one bounded entry segment without the generic route loop."""
        if self._child is None:
            raise RuntimeError("单入口冒烟要求绑定一个子会话输入助手")
        if route is None or route.source != MESH_SOURCE:
            raise RuntimeError("单入口冒烟没有网格路线")
        expected_child = self._child
        expected_generation = service.generation
        mesh_ok, mesh_reason = self._entry_smoke_mesh_snapshot_guard(route)
        if not mesh_ok:
            raise RuntimeError(f"\u5355\u5165\u53e3\u5192\u70df\u5b89\u5168\u95e8\uff1a{mesh_reason}")

        def entry_tick(sample):
            if getattr(self, "enabled", True) is not True:
                raise RuntimeError("单入口冒烟已取消")
            if self.config.get("我已了解键鼠模拟的封号风险") is not True:
                raise RuntimeError("风险确认已撤销，停止单入口冒烟")
            checker = getattr(getattr(self, "executor", None), "check_enabled", None)
            if callable(checker):
                checker()
            ok, reason = self._entry_smoke_guard(
                route, sample, expected_child, self._child,
                expected_generation, service.generation,
            )
            if not ok:
                raise RuntimeError(f"单入口冒烟安全门：{reason}")

        initial = state()
        ok, reason = self._entry_smoke_guard(
            route, initial, expected_child, self._child,
            expected_generation, service.generation,
        )
        if not ok:
            raise RuntimeError(f"单入口冒烟安全门：{reason}")
        show_route(route)
        # The existing Navigator is reused only for its bounded two-point
        # forward/turn primitive.  All recovery, scan and height hooks are
        # explicitly removed before it receives the route.
        nav.on_tick = entry_tick
        nav.observe = None
        nav.cloud = None
        nav.wall_sample = None
        nav.route_event = lambda *args: None
        nav.status = lambda *args: None
        nav.on_frozen = None
        nav.leave_city = None
        nav.over_water = lambda *args: False
        nav.owner_side_selector = None
        nav.vmg_enabled = False
        nav.taboo_enabled = False
        nav.vmg = None
        nav.taboo = None
        nav.marker = None
        nav.touch_probe = None
        nav.scan_near = lambda sample: False
        nav.scan_ahead = lambda sample, points, lead: False
        nav.owner_touch = None
        nav.camera_flat = None
        nav.restore_pitch = None
        nav.arrival_floor = None
        nav.cruise_descend = None
        nav.climb = None
        nav.descend = None
        nav.flight = None
        nav.arrive_m = 3.0
        try:
            nav.walk(route, 1, lambda sample: False,
                     lambda lap, index: None, teleported=False)
            final = state()
            ok, reason = self._entry_smoke_guard(
                route, final, expected_child, self._child,
                expected_generation, service.generation,
                radius_m=ENTRY_ARRIVAL_RADIUS_M,
            )
            if not ok:
                raise RuntimeError(f"单入口冒烟未通过终点复核：{reason}")
            mesh_ok, mesh_reason = self._entry_smoke_mesh_snapshot_guard(route)
            if not mesh_ok:
                raise RuntimeError(f"\u5355\u5165\u53e3\u5192\u70df\u7ec8\u70b9\u7f51\u683c\u5b89\u5168\u95e8: {mesh_reason}")
            self.log_info("单入口冒烟已到达入口节点", notify=True)
        finally:
            self._hold_forward(False)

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

    def info_set(self, key, value):
        if (watch := getattr(self, "_stall", None)) is not None:
            watch.beat()
        return super().info_set(key, value)

    def _on_stall(self, seconds):
        """先阻止新输入。助手应答可能很慢，绝不能等到收到松键回执才停。"""
        from src.kibo.stall_watch import MESSAGE
        watch, card = self._stall, vars(self).get("_card_up") is True      # 要在停用任务以前看：一停用，等着的那边就收场了
        child = getattr(self, "_child", None)
        held = set(vars(self).get("_pressed", ()))
        if vars(self).get("_holding"):
            held.add(self.config.get("前进键", "w"))
        self._holding = False
        try:
            self.disable()
        except Exception:
            self.logger.exception("跑图停用通知失败，已禁止继续输入")
        failures = []
        if child is not None:
            try:
                child.call("release_all")
            except Exception as error:
                failures.append(type(error).__name__)
        else:
            for key in held:
                try:
                    self._force_release(key)
                except Exception as error:
                    failures.append(type(error).__name__)
        away = child is None and vars(self).get("_took_over") is True and not self._game_front()
        text = ("4 点的月卡或奖励画面没关，已自动松开按键并停止。请关掉它，回到大世界再点开始。" if card else
                f"你切出去满 {seconds / 60:.0f} 分钟了，一直没有进展，已自动松开按键并停止。回到游戏，再点{'一次「开始打」' if getattr(self, 'hunt', None) is not None else '「开始跑图」接着跑'}。" if away else
                f"{watch.reason}。" + MESSAGE.format(seconds=seconds))
        if failures:
            text = f"{watch.reason}，已停止继续输入。松键未确认（{'、'.join(failures)}），请检查游戏。"
        self.logger.warning(text)
        with suppress(Exception):
            KiboRouteTask._jot(self, f"停下的时候，任务停在 {standing.where(vars(self).get('_main_thread'))}。{KiboRouteTask._clues(self)}")
        try:
            recorder = getattr(self, "_recorder", None)
            if recorder is not None:
                recorder.event(text)
        except Exception:
            self.logger.exception("跑图超时事件未能写入")
        try:
            self.info_set("跑图状态", "松键未确认，请检查游戏" if failures else "4 点的月卡或奖励画面没关，停下了" if card else "长时间没有进展，已自动停止")
            self.notification(text, error=True)
        except Exception:
            self.logger.exception("跑图超时通知失败")
        Thread(target=lambda: KiboRouteTask._still_stuck(self, watch), daemon=True).start()

    def _still_stuck(self, watch):
        """看门狗停过以后，任务还没退出来：卡在一步里回不来了，再点开始也起不来。"""
        if watch.wait_stopped(STUCK_END_S):
            return
        text = "跑图停下了，可是有一步卡住退不出来，再点开始也没有用。请把软件关掉重新打开。"
        KiboRouteTask._jot(self, f"{text}还停在 {standing.where(vars(self).get('_main_thread'))}")
        with suppress(Exception):
            self.notification(text, error=True)

    def log_info(self, message, *args, **kwargs):
        if (watch := getattr(self, "_stall", None)) is not None:
            watch.beat()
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
    MINUTES_MARK = DEFAULTS_MARK.with_name("plan_minutes_v1.1.2")

    def on_create(self):
        super().on_create()
        self._longer_plan()

    def _longer_plan(self):
        """「让软件规划」存着的还是旧默认 5 分钟的，换成现在的默认，只换一次，自己改过的不动。
        软件一打开就换，不等开跑：等到开跑才换，页面上写 5 分钟，飞起来却是 20。记不下换过的就不换，不然他改回 5 也留不住。"""
        key = "规划最长(分钟)"
        try:
            self.MINUTES_MARK.parent.mkdir(parents=True, exist_ok=True)
            self.MINUTES_MARK.open("x").close()
        except OSError:                     # 换过了，或者写不进去
            return
        if self.config.get(key) == 5:
            self.config[key] = self.default_config[key]

    # 第二批（1.1.2）：坐骑格「自动」是 1.1.1 以前的默认，试过 6 趟都没选成，2 趟还换上了别的；传送先验「关」是中间几版的默认
    NEWER_DEFAULTS = {mounts.USE: (mounts.AUTOMATIC, mounts.NONE), "传送先验重定位": (False, True)}
    NEWER_MARK = DEFAULTS_MARK.with_name("defaults_v1.1.2")

    def _migrate_defaults(self, mark=None, newer=None):
        return [*KiboRouteTask._swap_defaults(self, mark or self.DEFAULTS_MARK, self.STABLE_DEFAULTS, debug=True),
                *KiboRouteTask._swap_defaults(self, newer or self.NEWER_MARK, self.NEWER_DEFAULTS)]

    def _swap_defaults(self, mark, table, debug=False):
        mark = Path(mark)
        if mark.exists():
            return []
        changed = []
        for key, (old, new) in table.items():
            if key in self.config and self.config.get(key) == old:
                self.config[key] = new
                changed.append(key)
        # 调试实验开关现在收在「显示高级设置」里；之前误开的会让跑图一开始就停（测试安装实测「低头测高」），统一关掉一次。
        for key in list(self.config.keys()) if debug else ():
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

    def _rides(self):
        """这一趟骑不骑坐骑。不骑就不飞：不按升降，不算高度，真实地形也用不上。"""
        return self.config.get("骑乘方式") != "不骑乘"

    def _ride_to_fly(self):
        """「连续跳跃」一律改回「长按空格」：连跳几下、会带高多少，一趟实机都没有，高度账从那里起算，召不出来也不数次数，停不下来。
        「不骑乘」只在要骑着飞的路线上改：「路线文件」是用户自己画的、自己挑的，不动。
        从 1.0 升上来的有人留着这一项，软件一声不吭，每段只往前顶，一起飞就卡住（用户日志 2026-12-23）。
        只量不跑的（MEASURE_ONLY）不跑这条路线，也不动：改了还会多核对一项游戏设置，把量也拦下来。"""
        hops = self.config.get("骑乘方式") == "连续跳跃"
        if not hops and (KiboRouteTask._rides(self) or self.config.get("路线来源") not in FLOWN
                         or any(self.config.get(key) for key in MEASURE_ONLY)):
            return False
        self.config["骑乘方式"] = "长按空格"
        self.ride_put_back = True
        self.log_info("你的「骑乘方式」是「连续跳跃」，这样会飞多高没有量过，已经改成「长按空格」。游戏里的「空中骑乘快捷操作」也要选「长按跳跃」。" if hops else
                      "你的「骑乘方式」是「不骑乘」，这种路线要骑着坐骑飞，不骑飞不起来，已经改成「长按空格」。"
                      "以后也照这个来。要改的话，把界面切到「进阶」，去「自动跑图」里的「路线和高度」。", notify=True)
        return True

    def _cruise_height(self):
        """巡航离地多高：软件自己排的路线一律 50 米，测过的就是它；别的照设置，夹到能用的范围，超出的一开头就会报错。只管这一趟，不写回设置。"""
        asked = float(self.config.get("巡航离地高度(米)", 50))
        height = 50. if self.config.get("路线来源") in (FULL_MAP, EGGS, CHESTS, HUNT, GOTO) else min(55., max(10., asked))
        if height != asked:
            self.log_info(f"「巡航离地高度」设的是 {asked:g} 米，这一趟按 {height:g} 米飞，设置没有改")
        return height

    def fix_texts(self, detected_boxes):
        result = super().fix_texts(detected_boxes)
        if "_feedback_sessions" in vars(self) and (lang := server_trial.real(self)) in game_locale.SERVERS and (lang not in servers.MADE or game_locale.written(self)):
            self._feedback_session(lang)         # 里面要写设置的名字：等数出画面上是什么文字再说，最晚到 _say_server
        return result

    def _feedback_session(self, lang):
        if lang not in self._feedback_sessions:
            from src.kibo import game_version
            self._feedback_sessions[lang] = game_locale.FeedbackShots(Path("user_data/server_feedback"), lang)
            _met(lang)
            short, whole = game_settings.abroad(lang, game_locale.written(self))
            if tested.notes().checked(account.at().tag):        # 自己对过那三样的，别再叫他「先点停止」；要看哪几项，日志里照写
                short = ""
            same = game_version.ground(lang) == "same"
            self.log_info(f"认出是{game_locale.SERVERS[lang]}，这个服还没有实机试过。{short}"
                          + ("请在旁边看着。" if same else "地形数据是照国服做的，没在这个服核对过，请在旁边看着。"), notify=True)
            self.log_info(f"{whole}\n启动、登录、公告和付费画面也请自己处理。{server_trial.able(lang)}AI 操控和各种作业只看不动。认不出的画面会在本机留图。")
        return self._feedback_sessions[lang]

    def _feedback(self, kind, frame=None):
        lang = server_trial.real(self)
        if lang not in game_locale.SERVERS or "_feedback_sessions" not in vars(self):
            return False
        if frame is None:
            frame = getattr(self.executor, "_last_frame", None)
        return self._feedback_session(lang).save(kind, frame)

    def run(self):
        if self.config.get("我已了解键鼠模拟的封号风险") is not True:
            self.log_info("自动跑图会模拟键鼠：请先在任务设置里勾选「我已了解键鼠模拟的封号风险」", notify=True)
            self.cards, self.daily, self.chest_cards, self.map_order = "", None, "", ()        # 看过用卡清单、点过头，只管这一趟：没跑成也不留给下一趟
            return
        from src.kibo.stall_watch import control_turn
        with control_turn(self) as acquired:
            if not acquired:
                self.cards, self.daily, self.chest_cards, self.map_order = "", None, "", ()
                self.log_info("其他任务正在使用或释放按键，请稍后再开始跑图", notify=True)
                return
            return KiboRouteTask._run_watched(self)

    @_awake()
    def _run_watched(self):
        self._game_lang, self._met_home, self._server_proof = None, False, None
        self._trial, self._trial_ending, self._trial_missed, self._trial_over = None, None, {}, {}          # 外服先试的那一个（server_trial）
        self._plain_names, self._foreign_names = False, ""          # 日服打奇波：奇波的名字认出是简体的没有；认出是日文的，这是给他看的那句
        self._paused = False                    # 上一趟暂停着就停了的，框架不会清。留着的话，这一趟一开始就停在那里等「继续」
        self._took_over = self._fronting = False
        self._standing = self._frame_paused = self._unread = self._hung = self._stuck_row = None
        self._page_told, self._lag_rounds, self._lag_quiet, self._main_thread = "", 0, 0., threading.get_ident()
        self._outed, self._own_windows = None, set()
        self._deaf, self._late_at = None, -math.inf          # 按键不理的，一趟只请它接一回
        self._fell_at = []                                   # 倒下过几回从头数：上一趟倒了三回停下的，他多半换了队伍
        vars(self).pop("_server_votes", None)
        self._feedback_sessions = {}
        self._hud_saved = False
        from src.kibo.stall_watch import StallWatch
        def timeout(seconds):
            if vars(self).get("_stall") is watch and not watch.stopped:
                KiboRouteTask._on_stall(self, seconds)

        def paused():
            return bool(getattr(getattr(self, "executor", None), "paused", False)
                        or getattr(self, "paused", False))

        self._stall = watch = StallWatch(timeout, paused=paused, look=lambda: KiboRouteTask._from_outside(self))
        give_back = KiboRouteTask._mind_pause(self)
        watch.start()
        try:
            scan_auto.settle()                # 软件开着的时候游戏更新过的，照新的那一版算。开跑以后就不再变：进了游戏、认出是哪个服以后再定一次（_run_route）
            with scan_range.steady():
                return KiboRouteTask._run_route(self)
        finally:
            give_back()
            self.ride_put_back, self.flies_high, self.flies_over, self.plan_fell = False, "", "", False
            if (out := vars(self).get("_out")) is not None:     # 核对设置、认是哪个号的时候就停了的，没有总结可看。不在这里说，首页就不知道为什么停
                self.info_set("游戏准备", str(out))
            KiboRouteTask._stand(self)
            use_digits(game_version.server())
            self._stall.stop()
            # 定位、预检或初始化提前退出时也要关闭已连上的助手。
            try:
                if vars(self).get("_ai_on"):
                    self._ai_on = False
                    self.ai_close()
            finally:
                if vars(self).get("_child") is not None:
                    self._stop_child()
            for lang, shots in self._feedback_sessions.items():
                if shots.saved:
                    self.log_info(f"检测到你在用{game_locale.SERVERS[lang]}，这个服的部分界面文字还没适配。"
                                  f"已在 user_data/server_feedback/{lang}/ 保存 {shots.saved} 张截图"
                                  "（已遮住 UID，只存在你电脑上，没有上传）。方便的话请把这个文件夹发给作者："
                                  "在 B站私信作者，或到 https://github.com/KaCarl19/ok-kibo/issues 提交，帮助适配这个服。",
                                  notify=True)
            del self._feedback_sessions

    def _run_route(self):
        restore, self.guard_restore = vars(self).get("guard_restore") is True, False
        self._out, self._entered, self._box_next, self._covered_by = None, False, -math.inf, ""
        ticket, self.cards = self.cards, ""         # 点头只管这一趟，没跑成也不留给下一趟
        day, self.daily = self.daily if isinstance(self.daily, day_plan.Day) else None, None
        self._day, self._chest_cards, self.chest_cards = day, self.chest_cards, ""
        self._map_order, self.map_order = self.map_order, ()
        self._gave_up = ""
        whose = account.at().now if day else ""     # 这一份是照谁的账算的
        self.catches, self.catching, self._catcher, self.glancing, self._looker = (), "", None, False, None
        self._adrift = False
        if why := kicked.why():                 # 用户自己点的开始，走到这里已经放行了。还拦着的，是别处自己开起来的
            self.info_set("游戏准备", why)
            self.log_info(why, notify=True)
            return
        self._takeoff_fail = self._takeoff_claim = self._last_landing = self._last_transfer = None
        self._owner_replay = False
        from src.kibo import consent
        if (eggs := self.config.get("路线来源") == EGGS) and not consent.given("first_r2", "捡蛋"):      # 主人选的 D06：第一次用要用户点头
            self.log_info("让软件自己捡蛋，第一次要你点头：在「地图」点「去捡蛋」", notify=True)
            return
        if chests := self.config.get("路线来源") == CHESTS:
            from src.tasks import chest_hands
            if why := chest_hands.barred(self):
                self.info_set("游戏准备", why)
                self.log_info(why, notify=True)
                return
        hunt = None                     # 打群落的单子
        if self.config.get("路线来源") == HUNT:
            from src.tasks import hunt_hands
            if (hunt := hunt_hands.begin(self)) is None:
                return
        goal = None                     # 只去一个地方：去哪
        if self.config.get("路线来源") == GOTO:
            from src.tasks import goto_hands
            if (goal := goto_hands.begin(self)) is None:
                return
        self._report_heights, self._report_height = [], None
        self._owner_region = None
        self._owner_horizon = None
        self._takeoff_traps = []
        self._takeoff_bad = set()
        self._landing_history = {}
        self._panel_fail = {}                   # 上一趟没点亮的，他这会儿可能点亮了
        self._rode = self._map_opened = False   # 这一趟骑上过坐骑、开过大地图没有（_story_told）
        self._no_mount = self._walking = 0      # 还没骑上过的时候，按足了空格、坐骑没出来的有几回；里面右下清楚写着步行的有几回（_mount_failed）
        self._settings_now = {}                 # 这一趟核对时读到的游戏设置，写进记录用
        self._mount_params = None
        if getattr(self, "_fly_only", None) is not True:                   # 见过它落地跑的，每趟重新认：用户可能换了一只。先当只能飞的留着，落一次地就会改过来
            self._fly_only = None
        if (rates := vars(self).get("_flight_rates")) is not None:
            rates.sure = False
        self._migrate_defaults()
        self._default_route_source()
        self._ride_to_fly()
        first = game_settings.HUNT if hunt else game_settings.EGGS if eggs else game_settings.CHEST if chests else game_settings.RUN
        doing = KiboRouteTask._jobs(self, first, day, ticket) + (game_settings.CATCH,) * (getattr(hunt, "special", "") == "capture")
        if why := KiboRouteTask._soft_stop(self, doing):
            self.info_set("游戏准备", why)
            self.log_info(why, notify=True)
            return
        from src.kibo.absorb_diagnostics import AbsorbDiagnostics
        self._absorb_diagnostics = AbsorbDiagnostics.from_config(self.config)
        self._absorb_error_logged = False
        from src.kibo.map_service import MapService, uses_child_session
        if uses_child_session():
            try:
                self._restore_game()
            except LaunchPaused as error:
                KiboRouteTask._blame_screen(self, error)
                return
            try:
                KiboRouteTask._tested_screen(self, KiboRouteTask._fresh_look(self))
            except LaunchPaused:
                return
            if KiboRouteTask._wrong_server(self):
                return
            job = servers.EGG if eggs else servers.CHEST if chests else servers.HUNT if hunt else servers.RUN
            if (job == servers.RUN or servers.gate(server_trial.real(self), job) != servers.SHUT) and (why := KiboRouteTask._sheet_stop(self)):         # 外服还做不了的，下面会说（_job_why）
                self.info_set("游戏准备", why)
                self.log_info(why, notify=True)
                return
            self._start_child()
            doing = KiboRouteTask._jobs(self, first, day, ticket) + (game_settings.CATCH,) * (getattr(hunt, "special", "") == "capture")          # 会不会去抓，助手接上了才知道
            if not KiboRouteTask._settings_fit(self, doing):
                return
        elif why := korean_here():
            self.info_set("游戏准备", why)
            self.log_info(why, notify=True)
            return
        else:
            know_server(self, own_running())
            if KiboRouteTask._wrong_server(self):
                return
            if not KiboRouteTask._leave_title(self):      # 要赶在认是哪个游戏号前面：标题页上没有号
                return
        KiboRouteTask._say_server(self)
        # 启动器可能刚换了版本。两种桌面认准服以后再看一遍，单子没人看时不弹窗。
        from src.kibo import guard11
        from src.ui.texts import t as guard_text
        primary = "farm" if hunt else "eggs" if eggs else "chests" if chests else "" if goal else "run"
        from src.kibo import pause_notice
        restore = bool(restore and hunt and not (ticket or self._chest_cards or day))
        if not restore and pause_notice.blocked(*guard11.route(primary, day, self.config.get(EGGS_AFTER) is True)):
            self.log_info(guard_text("guard11.paused"), notify=True)
            return
        if hunt and not restore and not guard11.allowed("farm"):
            self.log_info(guard11.for_server(guard_text("guard11.wait")), notify=True)
            return
        if (ticket or self._chest_cards or getattr(hunt, "special", "") == "capture") and not guard11.allowed("catch"):
            ticket, self._chest_cards = "", ""
            self.guard_mark = "pause" if pause_notice.blocked("catch") else "version"
            self.log_info(guard_text("guard11.pause_mark" if self.guard_mark == "pause" else "guard11.mark"), notify=True)
        city_hands.afresh(self)      # 弗利斯城里是哪一种模式，这一趟自己看过才算
        scan_auto.settle(now=True)   # 游戏是刚才软件自己打开的，到这里才知道是哪个服、哪一版。段数还没数，换得了
        self._last_digit = self._pending_scan = None
        self._notice_due = self._switch_count = self._sight_next = 0
        self._mount_told, self._likely_told, self._pace = False, set(), Pace()
        self._boss_seen = {}         # 在哪个首领旁边转过一圈了：看完没有、为什么。这一趟不再去
        self._cave_bad_mouth = set()  # 从哪个洞口没飞成过
        self._cave_swept, self._cave_no_port, self._cave_stuck = set(), set(), {}         # 飞进去看过的洞；点首领图标传送不进去的洞，都只试一回；接连几回没飞成的洞
        self._switch_refused = self._fed_notice = self._align_after_mount = self._snacks_told = False
        self._ground_mark = self._arrival_mark = None
        self._flight = self._ground_scan = None
        self._transfer_takeoff = False
        auto = (self.config.get("路线来源") == AUTO_PLAN and not self.config.get("仅校准转向")
                and not self.config.get(mounts.BATCH))
        entry_smoke = self.config.get("路线来源") == MESH_ENTRY_SMOKE
        mesh_mode = self.config.get("路线来源") == MESH_ROUTE
        if auto:
            from src.kibo.sweep_store import SweepStore
            SweepStore.shared()
        # 不用玩家先点开「大地图」页：定位没开就自动开启。
        if MapService.ensure_running() is None and auto:
            self.log_info("内置大地图定位没能自动开启，请打开「地图」页后再开始自动规划", notify=True)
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
        full = self.config.get("路线来源") in (FULL_MAP, MY_REPLAY, EGGS, CHESTS, HUNT, GOTO)
        recording = self.config.get("跑图录像(供分析)")
        self._camera_leveled = self._rates_flown = False         # 上一趟没量成镜头的，不算到这一趟头上
        KiboRouteTask._camera_reset(self)
        self._vh_prev = None
        self._route_direction = None
        self._vh_confirmed_turn = self._vh_turn = -math.inf
        self._flight_row = None
        self._skipped = []
        self._run_summary = None
        self._segment_failed = None
        self._game_recoveries = 0
        self._transfer_recovered = False       # 传送连着失败，每趟都能自救一次
        self._kibo_away = self._kibo_stowed = False
        self._mount_fail_streak = self._unknown_air = 0  # 上一轮失败的计数不能带进新一轮（实跑：一次召唤就报「连续 5 次」）
        ledgers = {}
        self._transfer_pending = False
        self._took_over = False
        close_obstacles = None
        debug = self._debug = RouteDebug(service, _probe_avoid_spots())
        broken = ""           # 半路停下的缘故，写进结束时那句话
        try:
            live.publish(lambda: debug.snapshot(self))
            visual = self.config.get("画面预判撞墙", True)
            from src.kibo.run_recorder import RunRecorder
            self._recorder = RunRecorder()
            if (order := self._meet_account(hunt)) is None and hunt:
                return
            hunt = order
            if restore:
                hunt = replace(hunt, special="remind", ticket="", raise_first=False)
            if getattr(hunt, "special", "") == "capture" and not guard11.allowed("catch"):
                if not getattr(self, "guard_mark", ""):
                    self.guard_mark = "pause" if pause_notice.blocked("catch") else "version"
                    self.log_info(guard_text("guard11.pause_mark" if self.guard_mark == "pause" else "guard11.mark"), notify=True)
                hunt = replace(hunt, special="remind", ticket="")
            if day and whose and account.at().now != whose:       # 打开游戏才认出换了号：从第几段起、哪些捡完了都是原来那个号的。头一回认出号的不算换
                why = "现在开着的是另一个游戏号，还剩什么要照它重新算，没有开始。请再点一次。"
                self.info_set("游戏准备", why)
                self.log_info(why, notify=True)
                return
            if day:                             # 软件重开以后，靠这一行认出是从哪一页开始的、还勾着什么
                self._recorder.flight(daily=[day.map, *day.want])
            if recording and self._route_locator is not None:
                self._recorder.attach_capture(self._route_locator)
            self.log_info(f"跑图记录：{self._recorder.folder}")
            KiboRouteTask._rates_begin(self)
            KiboRouteTask._swept_start(self)
            self._refresh_enabled = True
            self._refresh_paused = 0.
            self._take_over()
            KiboRouteTask._note_conditions(self, doing)
            if (eggs or chests or hunt) and (why := KiboRouteTask._job_why(self, servers.EGG if eggs else servers.CHEST if chests else servers.HUNT)):
                why = f"{why.rstrip('。')}。这一趟没有开始。"
                if hunt:
                    self.info_set("跑图状态", f"没打成：{why}")           # 首页照这个开头找缘故（ui_state.NOT_HUNTED）
                self.info_set("游戏准备", why)           # 还没起飞就停的没有总结，不在这里说出来，用户就不知道为什么停
                self.log_info(why, notify=True)
                return
            if vars(self).get("_child") is None and (why := KiboRouteTask._sheet_stop(self, look=True)):
                self.info_set("游戏准备", why)
                self.log_info(why, notify=True)
                return
            if vars(self).get("_child") is None:
                if not KiboRouteTask._own_settings(self, doing):
                    return
                if vars(self).get("_settings_now"):
                    KiboRouteTask._note_conditions(self, doing)   # 自己的桌面接管以后才看设置，前面写的那份里还没有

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
                self._live_height = getattr(service, "height", None)

            lost_since = None
            looked = False                       # 这一回丢定位，回大世界看过一眼了
            def state():
                nonlocal lost_since, looked
                if self._require_front():
                    lost_since = None                # 刚等助手接上，丢定位从头算
                self._refresh_guard()
                if getattr(self, "_in_navigation", False):
                    if KiboRouteTask._desk_front(self):
                        lost_since = None
                    self._lag_guard()
                sample = client.state()
                if KiboRouteTask._came_back(self, sample):
                    lost_since, sample = None, client.state()
                if self._flight is not None and (not sample.located or sample.region != self._flight.bound.region):
                    self._flight.bound.invalidate()
                if (self._child is not None and not entry_smoke
                        and getattr(self, "_in_navigation", False) and not sample.located):
                    now = time.monotonic()
                    if lost_since is None:
                        lost_since = now
                    elif now - lost_since >= 12 and not looked:          # 一回只看一眼。看着人就在大世界的，再看也一样，导航「多久没定位」的钟却要停十来秒
                        looked = True
                        KiboRouteTask._back_in(self, self._restore_game)
                        lost_since = None
                        sample = client.state()
                else:
                    lost_since, looked = None, False
                # 独立地图的 HTTP 接口只读，不能指定匹配器；同样拒绝用外区坐标导航。
                if expected_region and sample.located and sample.region != expected_region:
                    sample = replace(sample, fix=False, region=None, x=None, y=None,
                                     m_per_px=None, heading=None, score=None)
                if sample.located and not self._hud_saved and server_trial.real(self) in game_locale.SERVERS:
                    self._feedback("hud", self.next_frame())
                    self._hud_saved = True
                debug.sample = sample
                live.publish(lambda: debug.snapshot(self))
                return sample

            self._state = state
            self._close_map_ui()
            KiboRouteTask._say_mount(self)
            if self._wheel_requested() and self._prepare_mounts(state):
                return
            if self.config.get(LEVEL_REPEAT, False):
                self._level_repeat_test(state)
                return
            calibration = any(self.config.get(key) for key in MEASURES)
            route = None
            if not calibration:
                if full:
                    bind_region(self._replay_plan[0] if self._replay_plan else (hunt or goal).region if hunt or goal else
                                FULL_REGIONS.get(self.config.get("整图地图")))
                elif entry_smoke:
                    self._ensure_located(state, required=True)
                    if state().mounted is not True:
                        raise RuntimeError("单入口冒烟要求当前已经骑乘")
                    route = self._load_mesh_entry_route(state)
                    bind_region(route.region)
                elif mesh_mode:
                    # Mesh planning is opt-in and fail-closed.  It runs only
                    # after run() has checked risk acknowledgement and the
                    # child-session guard above has restored/started the game.
                    self._ensure_located(state, required=True)
                    route = self._load_mesh_route(state)
                    bind_region(route.region)
                elif not auto:
                    route = KiboRouteTask._reject_external_mesh_route(Route.load(self.config.get("路线文件")))
                    bind_region(route.region)
            can_blind_transfer = full or (route is not None and self.config.get("自动传送到起点"))
            if not (can_blind_transfer and self._cross_target):
                self._ensure_located(state, required=not can_blind_transfer,
                                     going_to=expected_region if can_blind_transfer else None)
            if self.config.get(AI_SWITCH) and not entry_smoke:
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
                value = KiboRouteTask._calibrate_only(self, state)
                if value is not None:
                    self.config[SENSITIVITY] = round(value, 3)
                    self.log_info(f"转向校准完成，已保存 {value:.3f} 像素/度。关闭「仅校准转向」即可跑图")
                return
            if auto:
                from src.kibo import susu
                data = susu.load()
            if route is None and not (auto or full or mesh_mode):
                route = KiboRouteTask._reject_external_mesh_route(Route.load(self.config.get("路线文件")))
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
                if route.source == MESH_SOURCE:
                    # The mesh planner already checked the map boundary and
                    # corridor safety.  Keep its ordered path and metadata.
                    pass
                elif route.source == "drawn":
                    route.waypoints = [point for _, stroke in route.strokes()
                                       for point in safe_drawing(stroke, scale, allowed, follow_line=True)]
                else:
                    route.waypoints = safe_drawing(route.waypoints, scale, allowed)
            KiboRouteTask._view(self)                            # 设置里填得不对，这里就报
            # 单入口冒烟只验证已骑乘状态下的短地面段。强制关闭飞行导航，
            # 让控高、下降、触地校准和地形提前爬升保持旁路。
            flying = KiboRouteTask._rides(self) and not entry_smoke
            avoid = self.config.get("启用避障") and flying
            self._avoid = bool(avoid)  # 开避障时脱困只在步行状态发生：跳跃侧移，不上坐骑
            def remount():
                if state().mounted is True:
                    self._tap("t", .08)
                    self.sleep(.6)
                return self._mount()

            def entry_forbidden():
                raise RuntimeError("单入口冒烟不允许重新上坐骑或脱困")

            cycler = None
            if self.config.get("跑图时循环扫描") and not entry_smoke:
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
                KiboRouteTask._note_sights(self, sample, service.kibo_marks)
                self._absorb_tick(sample, service.generation)
                # 切人即扫描；掉坐骑由导航统一处理（上不了坐骑时会先步行）。
                if cycler:
                    for _, key in cycler.tick():
                        if (last := vars(self).get("_scan_last")) is not None and (key := last(sample, key)) is None:        # 打群落：快到了，要上场的那位已经换好
                            continue
                        self._tap(key, .08)
                        if getattr(self, "_owner_replay", False):
                            self._pending_scan = service, sample
                        else:
                            service.record_scan(sample)
                self._combat_tick(state, KiboRouteTask._view(self).yaw)
                KiboRouteTask._watch_turns(self)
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
            files_counted = {}                       # {哪张图: 数过的是哪几个文件}

            def points_of(region, files):
                made = []
                for path in files:
                    part = KiboRouteTask._reject_external_mesh_route(Route.load(path))
                    clip_route(part, METERS_PER_PIXEL[region])
                    made.append(len(part.waypoints))
                return made

            def recount(region, files):
                """真要飞的和开跑时数的不是同一套：这张图的段数重新数，排在它后面的跟着挪。"""
                if files_counted.get(region) == tuple(files) or region not in segment_offsets:
                    return
                begin, old, new = segment_offsets[region], len(files_counted[region]), points_of(region, files)
                plan_counts[begin:begin + old] = new
                order = list(segment_offsets)                  # 和飞的先后一样
                for other in order[order.index(region) + 1:]:
                    segment_offsets[other] += len(new) - old
                files_counted[region] = tuple(files)
            last_skip_count = 0
            reached = 0
            counted = True          # 眼前这个点算没算进 reached。去抓特殊奇波回来，同一个点会再报一次
            seg_label = None
            round_index = 0
            target_index = None
            way_said = None        # 哪张图、第几圈说过这趟怎么飞了

            def progress(lap, index):
                nonlocal target_index, last_skip_count, reached, counted, way_said
                debug.detour = None
                debug.blocked = False
                if index == 0:
                    reached = 0
                elif target_index is not None and len(self._skipped) == last_skip_count:
                    reached += 1
                counted = True
                last_skip_count = len(self._skipped)
                target_index = index
                if route is not None:
                    summary.took_off(route.region, seg_label)
                service.set_progress(index, segment_index, segment_total,
                                     plan_counts or [len(route.waypoints)], reached=reached)
                if index == len(route.waypoints):
                    return
                if way_said != (route.region, round_index + lap):
                    way_said = route.region, round_index + lap
                    KiboRouteTask._say_flight_way(self, nav, route, seg_label)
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
                    _takeoff_step(self, kind)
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
            flight = FlightHeight(KiboRouteTask._cruise_height(self),
                                  float(settings.get(mounts.UP, 8)), float(settings.get(mounts.DOWN, 8)))
            if self._recorder:
                self._recorder.flight(flight_up=flight.up, flight_down=flight.down)
            # 接手已经在飞的坐骑时，避免将未知高度当作地面再整段起飞。
            flight.height = flight.target
            _resume_transfer(self, flight, time.monotonic(), getattr(route, "region", None))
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
                return self._holding and time.monotonic() - last >= DIRECTION_SETTLE_S

            def turn(degrees):
                KiboRouteTask._note_turn(self, nav, degrees, target_index)
                self._pixels(degrees * KiboRouteTask._view(self).yaw, navigation=True)

            nav = Navigator(state, turn, self._hold_forward,
                            entry_forbidden if entry_smoke else self._recover,
                            self.sleep, self._nav_clock,
                            self._diagnostic if full else self.log_info,
                            on_tick=scan_tick, leave_city=self._leave_city,
                            wall_sample=wall_sample if visual and not entry_smoke else None,
                            route_event=(lambda *args: None) if entry_smoke else route_event,
                            vmg_enabled=self.config.get("前进效率受阻判定(试验)", False),
                            straight_controls=straight_controls,
                            pitch_relevel=self._level_camera if watch_pitch else None,
                            taboo_enabled=self.config.get("受阻禁区绕行(试验)", False),
                            over_water=over_water,
                            record_flight=record_navigation,
                            terrain=(approved_terrain
                                     if self.config.get("地形提前爬升", True) and not entry_smoke
                                     else None),
                            avoidance=bool(avoid) if not entry_smoke else False,
                            climb=(lambda seconds: self._tap("space", seconds)) if flying else None,
                            reverse=(lambda seconds: self._tap("s", seconds)) if not entry_smoke else None,
                            mount=remount if not entry_smoke else entry_forbidden,
                            flight=flight if flying else None,
                            descend=self._hover_descend if flying else None,
                            status=service.set_flight_status if not entry_smoke else (lambda *_: None),
                            marker=marker_height if not entry_smoke else None,
                            sensitivity=float(self.config.get("受阻灵敏度")),
                            tick=float(self.config.get("纠偏间隔(秒)")),
                            arrive_m=float(self.config.get("到点半径(米)")),
                            on_frozen=lambda: setattr(MapService.instance(), "restart_requested", True),
                            owner_side_selector=(self._owner_side_selector
                                                  if self.config.get(GRID_RECOVERY) is True else None))
            nav.stand = lambda key="": KiboRouteTask._stand(self, key)
            nav.recent_route_detail = getattr(service, "recent_route_detail", None)
            self._attach_terrain(nav, entry_smoke)
            attach_obstacle_memory(nav, self.log_info)
            close_obstacles = nav.close_obstacles
            self._route_direction = nav.direction
            nav.pixels_per_degree = KiboRouteTask._view(self).yaw

            if nav.terrain:
                nav.lookahead = lambda region: approved_terrain(region) or height_levels(region)
            nav.cruise_descend = lambda seconds: self._tap("ctrl", seconds) if not entry_smoke else None
            nav.arrival_floor = (lambda sample, points: _arrival_floor(flight, sample, points, self.log_info)
                                 if not entry_smoke else None)
            nav.scan_ahead = lambda sample, points, lead: TouchProbe.target_ahead(
                sample, points, ledger(sample.region), lead, SCAN_REACH_M)
            nav.scan_near = lambda sample: ledger(sample.region).near_left((sample.x, sample.y), sample.m_per_px, SCAN_REACH_M)
            nav.camera_level = lambda: bool(getattr(self, "_camera_leveled", False))
            nav.camera_flat = self._flatten_for_loss
            nav.restore_pitch = self._restore_pitch
            debug.nav = nav
            if flying:
                nav.owner_in_combat = self._in_combat
                nav.owner_boss = lambda region, x, y, scale: KiboRouteTask._nearest_boss(self, region, x, y, scale)
                nav.owner_touch = lambda: self._owner_touch(nav)  # 回放偏高修正和定距校准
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
                    ledgers[region] = Coverage.of(region)
                return ledgers[region]

            if (steer := self._hold_hook) is not None:
                def while_holding(t):
                    let_go = steer(t)
                    KiboRouteTask._book_while_holding(self, nav, route.region, ledger(route.region))
                    return let_go
                self._hold_hook = while_holding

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

            self._book_hooks(lambda: route, ledger, flight, state)

            from src.kibo.patrol_mesh.flight_profile import HeightReview
            height_review = HeightReview()

            def observe(sample, valid, severity):
                nonlocal observed_ground, observed_valid, observed_level
                now = time.monotonic()
                if (watch := vars(self).get("_stall")) is not None:
                    if self._holding and vars(self).get("_in_navigation"):
                        region = route.region if valid and sample.region == route.region else None
                        watch.travel(region, sample.x, sample.y, sample.m_per_px)
                    else:
                        watch.rest()
                        watch.beat()
                if recording and self._recorder is not None:
                    self._recorder.loss_sample(now, sample.located, lambda: self.frame)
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
                unverified = _unverified_arrival(self, flight)
                height = flight.cruise_height if airborne and not unverified else None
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
                exact = KiboRouteTask._exact_height(nav, xy) if airborne and valid else None
                KiboRouteTask._show_height(self, nav, route.region, xy, exact, airborne)
                if nav.owner_replay:
                    book = ledger(route.region)
                    recent = self._report_height if exact is None else (now, exact[2])
                    estimate = book.replay_height(now, airborne, recent)
                    book.observe_fixed(now, xy if airborne else None, sample.m_per_px)
                if exact is not None:
                    ledger(route.region).observe_exact(now, xy, sample.m_per_px, exact[0], exact[1], estimate, exact[3])
                else:
                    ledger(route.region).observe_bound(now, xy, sample.m_per_px, bound if airborne else None,
                                                       estimate, route.region, grid, labels)
                debug.observe(route.region, ledger(route.region), zone, trusted is not None)
                debug.blocked = False
                if self._recorder:
                    # 不在飞行采样回调里加载地形。仅复用已有同图网格，不改变飞控或覆盖统计。
                    context = self._grid_contexts.get(route.region)
                    usable = valid and not unverified and flight.ground_continuous and sample.region == route.region
                    review = height_review.update(
                        context[0] if context and usable and (airborne or new_ground) else None,
                        xy, now, flight.height, self._report_height if nav.owner_replay else None,
                        grounded=new_ground and not airborne)
                    self._flight_row = dict(region=route.region, located_fix=bool(valid), x=sample.x, y=sample.y,
                        mesh_agl_m=review[0] if review else None, mesh_anchor_age=review[1] if review else None,
                        position_present=bool(sample.located), observed_heading=sample.heading,
                        owner_pitch_px=vars(self).get("_owner_pitch_px") if nav.owner_replay else None,
                        edge=[(p.x,p.y) for p in route.waypoints[target_index-1:target_index+1]] if target_index else None,
                        ground_time_age=now-flight.ground_time if flight.ground_time is not None else None,
                        transfer_ground_unverified=unverified,
                        floor_agl_m=KiboRouteTask._floor_agl(nav, sample) if valid else None,
                        ground_level=flight.ground_level, terrain_level=level, ground_continuous=flight.ground_continuous,
                        replay_visual_height=estimate if nav.owner_replay else None, height=height, height_integral=flight.height if airborne else None,
                        height_bound=bound if airborne else None, height_trusted=trusted is not None,
                        anchor_age=age, w=self._holding, space="space" in self._pressed,
                        ctrl="ctrl" in self._pressed, cloud=severity, white=cloud_white, clarity_drop=cloud_drop)
                    if valid and nav.owner_replay:
                        self._flight_row.update(KiboRouteTask._exact_fields(self, nav, sample))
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
                    book.interrupt(time.monotonic())
                    self._flight_row = None
                if (rates := vars(self).get("_flight_rates")) is not None:
                    rates.save()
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
                self._learn_replay_stuck(nav.last_route_position)
                record_gap(target_index,"原地脱困失败")
                self._note_skip(f"{seg_label or route.name}第 {target_index+1} 点", "原地脱困失败")
            nav.on_skip = skip_point
            nav.owner_forward_key_held = lambda: self.config.get("前进键") in self._pressed
            nav.forward_held = lambda: self._holding and not vars(self).get("_lifted")
            nav.was_blind = lambda: KiboRouteTask._was_blind(self)
            nav.frame = self.next_frame
            nav.cloud = cloud
            nav.cruise_camera = self._cruise_camera
            nav.relevel = self._level_camera  # 受阻后退时重新放平：仰视/俯视时看不到挡路的东西
            nav.observe = observe

            if entry_smoke:
                self._execute_entry_smoke(nav, route, state, service, show_route)
                return
            KiboRouteTask._watch_slow_ticks(self, nav)

            self._travel_costs = {}
            stopped = low = False                   # low：规划的、画的路线贴着真实地形飞的
            catcher = looker = None                 # 路上去抓特殊奇波的那一位、拐过去看没看清的那一位；不抓、不看是 None

            def visit(sample):
                nonlocal stopped
                stopped = self._check_kibo(sample, route)
                if not stopped and catcher is not None:
                    catcher.look(sample)
                if not stopped and looker is not None:
                    looker.look(sample)
                return stopped

            @contextmanager
            def aside():
                """半路离开去抓一只：fly() 会改路线、段名、点号、贴没贴着飞那一句，补漏的时限也在走，先收好，回来原样摆回去。"""
                nonlocal route, seg_label, target_index, reached, counted
                kept, said, left = (route, seg_label, target_index), (self.flies_high, self.flies_over), None if summary.deadline is None else summary.deadline - summary.clock()
                summary.deadline = None             # 不收起来，正抓着的时候会当成补漏的时间到了
                try:
                    with self._out_of_replay():
                        yield
                finally:
                    route, seg_label, target_index = kept
                    self.flies_high, self.flies_over = said
                    summary.deadline = None if left is None else summary.clock() + left
                    show_route(route)
                    self._coverage_break()
                    self._reset_wall()
                    if counted:
                        reached, counted = max(0, reached - 1), False

            def register_segment():
                from src.kibo.live_debug import segment_ids
                result = summary.maps[route.region]
                result.segments[seg_label] = "未到段尾"
                targets = ledger(route.region).targets
                if (about := KiboRouteTask._to_see(self, route.region)) is not None:           # 补漏只补这一趟要看的：今天看过的不再去，来不及的也不去
                    result.targets.update(targets.keys() & about.ids)
                elif full and (route.region != regions[0] or KiboRouteTask._first_seg(self) <= 1):
                    result.targets.update(targets)
                else:
                    for _, stroke in route.strokes():
                        result.targets.update(segment_ids(tuple((p.x, p.y) for p in stroke),
                                              tuple(targets.items()), METERS_PER_PIXEL[route.region]))

            def retry_visit(sample):
                if visit(sample):
                    summary.stop(FOUND)
                return False

            def now_flying(way):
                """不经过 fly 自己飞的一程（山洞里的走廊），先说一声走的是哪条线。"""
                nonlocal route, seg_label, target_index
                route, seg_label, target_index = way, way.name, 0
                show_route(way)
            self._now_flying = now_flying

            def fly(region, point, label, terrain, direct=False, mend=True):
                """跑完以后单独去的一处（一个点、或者一串点）。返回 (到没到, 为什么)。mend 是假：助手断过也别在这里照原样重飞，叫它的那边自己重来。"""
                nonlocal route, seg_label, target_index
                seg_label = label
                if label.startswith(BACK):              # 不说的话界面一直停在「99%，大约还要 16 分钟」；捡蛋自己会说第几个
                    self.info_set("进度", re.sub("扫描目标 .*", "漏看的地方", label))
                route = Route(seg_label, region, point if isinstance(point, list) else [point])
                target_index = 0
                show_route(route)
                # 这里不经过 progress，得自己说。导航手上还是上一段的路线，不能问它的 _exact()
                self.flies_high, self.flies_over = KiboRouteTask._why_not_low(self, nav, route, terrain and KiboRouteTask._exact_ready(nav, region)), region
                self.log_info(f"{REGION_NAMES.get(region, region)} {seg_label}")

                def once():
                    return self._backfill_point(nav, route, state, retry_visit, terrain, direct)
                return KiboRouteTask._through_break(self, once, lambda done: done[0]) if mend else once()

            def finish():
                def catch_up():
                    """手上这一程飞完了，路上看准的去抓。骑着停在半路的，下一程先传送。"""
                    if catcher is not None and not catcher.clear():
                        self._backfill_relocate = True
                catch_up()

                def navigate(region, point, label):
                    # 贴地绕山补飞（回放且开了补飞）按三维地形定线和高度；普通跑图的补飞照旧
                    with KiboRouteTask._seek(self, region if label == UNCLEAR else "", point):          # RunSummary.backfill 那边起的名
                        done = fly(region, point, f"{BACK} {label}", by_ground)
                    catch_up()
                    return done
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
                    book.interrupt(time.monotonic())
                fix = debug.sample
                origin = (fix.region, fix.x, fix.y) if fix and fix.located else None
                # 主人 2026-12-10：按他录制的路线回放时不补扫（补飞会飞离他的线，实跑补飞中又被困）。
                replay = bool(vars(self).get("_owner_replay"))
                minutes, looks = KiboRouteTask._backfill_minutes(self, replay), KiboRouteTask._looks(service.kibo_marks, summary.maps)
                # 关了补漏，没看清的特殊奇波照样去看。只有跑整张图的这样：画一条短线去飞的、回放一条录制的，不满地图地去
                whole = self.config.get("路线来源") == FULL_MAP and not vars(self).get("_replay_plan")
                back = bool(minutes or whole and looks and (not replay or KiboRouteTask._should_avoid_hills(self, True)))
                looks = looks if back else []
                if back and not minutes:
                    self.log_info(f"{CLOSED}只飞过去看没看清的特殊奇波，{len(looks)} 只")
                elif replay and not minutes:
                    self.log_info("照录制的高度飞：跑完不回头补漏")
                elif replay:
                    self.log_info(f"贴地绕山：没扫到的群落传送过去再看，最多 {minutes} 分钟")
                by_ground = bool((replay or low) and back)      # 贴着飞完的补漏也贴着：不然后半程又飞到上面去了
                # 贴地绕山补飞：边上那几米账本确认不了（2026-12-22 实跑：原来 20 分钟全花在已飞过的群落上），
                # 按真实高度估、看够了的就不补。
                covered = (lambda book: book.covered()) if by_ground else None
                if by_ground:
                    KiboRouteTask._leave_replay_for_backfill(self)
                summary.backfill(minutes, ledgers, navigate,
                                 lambda x, y: Waypoint(x, y, mount=flying), origin, settle, covered=covered,
                                 gaps=not replay, looks=looks, more=lambda: KiboRouteTask._looks(service.kibo_marks, summary.maps),
                                 tour=(lambda region, targets: KiboRouteTask._backfill_tour(
                                     self, nav, region, targets, lambda x, y: Waypoint(x, y, mount=flying))) if by_ground else None)
                if summary.cancelled in (TIME_UP, FOUND):      # 停下的那一刻记着「已停」，松键没取消游戏的自动前进，补上
                    self._release_forward_hard()
                if summary.cancelled == TIME_UP:               # 只是时间到了：留着它，以后松开前进都不会取消
                    summary.cancelled = None
                if not summary.cancelled:                      # 时间正好到了的那一程看到的，也要去
                    catch_up()
                if ledgers:
                    save_coverage(self._recorder.folder, ledgers)

            if full:
                from src.kibo.route_optimizer import RouteOptimizer
                from src.kibo.route import avoid_field_obstacles
                here = state()
                def to_nest(region, point, label, direct):
                    return fly(region, point, label, True, direct)

                def to_spot(region, point, label, direct):
                    """去一个地方、去抓路上的特殊奇波：助手断过的由它们自己重来，照新的出发点重新算路。"""
                    return fly(region, point, label, True, direct, mend=False)
                if eggs or chests:
                    where = here.region if here.located else self._last_known_region()
                    if chests:                             # 只去捡的：开出来的特殊宝箱怪去不去抓
                        self._catcher = catcher = self._catcher_for(nav, state, to_spot, aside, (), "", day.chest if day else self._full_regions(where))
                    if eggs and day is None:
                        broken = self._egg_trip(self._full_regions(where), nav, state, to_nest)
                    elif trips := [(day_plan.CHEST, self._full_regions(where))] if day is None else self._day_trips(day, where):
                        broken = self._pick_trips(trips, nav, state, to_nest)
                    else:
                        self.log_info("现在没有要捡的。", notify=True)
                    return
                if hunt:
                    broken = hunt_hands.run(self, hunt, nav, state, to_nest, **({"restore_only": True} if restore else {}))
                    if broken:                     # 还没开打就停了的，缘故只在日志里，AI 问起来说不出
                        self.info_set("跑图状态", f"没打成：{broken}")
                    return
                if goal:
                    broken = goto_hands.run(self, goal, nav, state, to_spot, retry_visit)
                    return

                def run_segment(region, k, total, path):
                    try:
                        return fly_segment(region, k, total, path)
                    finally:
                        self._by_terrain = self._off_bosses = False      # 半路抛出来的也要关：后面的补漏、捡蛋各有各的规矩

                def fly_segment(region, k, total, path):
                    nonlocal seg_label, route  # progress()/录像都读外层的 route 和 seg_label
                    nonlocal segment_index, segment_total, target_index
                    self._segment_failed = None
                    target_index = 0
                    segment_index = segment_offsets[region] + k
                    segment_total = len(plan_counts)
                    probe.attempts = probe.misses = 0
                    probe.unknown_since = None
                    route = KiboRouteTask._reject_external_mesh_route(Route.load(path))
                    seg_label = f"{REGION_NAMES[region]} 第 {k}/{total} 段"
                    if route.region != region or not route.waypoints:
                        raise ValueError(f"{path.name} 的区域与分段不符或没有途径点")
                    # 自动排好的，绕山、绕首领都算过了；又真按真实地形飞，选传送点、进场就不查老的障碍图（_way_rule）
                    self._by_terrain = self._off_bosses = route.designed and KiboRouteTask._exact_ready(nav, region)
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
                        summary.failed(region, seg_label, reason)
                        for i in range(target_index or 0, len(route.waypoints)):
                            record_gap(i, reason)
                    self._segment_failed = segment_failed
                    summary.begin(region, seg_label)
                    self._report_heights, self._report_height = [], None
                    replay = bool(route.actions) or route.replay
                    self._owner_replay = replay
                    self._last_touch_spot = None
                    self._owner_region = route.region if replay else None
                    self._owner_horizon = route.horizon if replay else None
                    if not replay:  # 主人录制路线转换时已经避过障碍，不再按自动跑图的经验改线
                        avoid_field_obstacles(route, METERS_PER_PIXEL[region])
                    # 先按原线登记本段要扫的群落，挪线后扫不到的才会留给补飞（审查 2026-12-22）
                    register_segment()
                    if self._should_avoid_hills(replay, route):
                        self._avoid_hills(route, seg_label, nav)
                    plan_counts[segment_index-1] = len(route.waypoints)
                    # 五连败自救重跑同一段时沿用原起点，段末 finally 清理。
                    if not vars(self).get("_transfer_window"):
                        self._transfer_window = _TransferWindow("段首", time.monotonic())
                    self.log_info(f"{seg_label}：{path.name}，{len(route.waypoints)} 个点")
                    show_route(route)
                    self._hold_forward(False)
                    if not replay and self._mounted() is True:
                        self._level_camera()
                    begin = 0
                    while True:
                        try:
                            part = replace(route, waypoints=route.waypoints[begin:])
                            alternate = self._segment_start(part, state)
                            bends = []
                            if alternate is not None:
                                self._check_approach(route, begin, state, detour=bends.extend, strict=True)
                            else:
                                self._check_approach(route, begin, state)
                        except RuntimeError as error:
                            if self._transfer_failures >= 5:
                                raise
                            reason = str(error)
                        else:
                            self._segment_mount(nav, state().mounted, replay)
                            self._finish_transfer_timing(state)
                            if not bends:
                                break
                            # 只飞进场折点，不提前回放原段动作或记为到达。
                            # 照录制飞的，折点上没有录过的升降；按真实地形飞的，这几点也得按它飞：折点只避开了城区和首领，没避开山
                            approach = replace(route, actions=[], heights=[], replay=self._by_terrain, horizon=None)
                            try:
                                self._fly_approach(nav, approach, begin, bends, visit, lambda: None)
                                if stopped:
                                    return False
                                self._check_approach(route, begin, state, strict=True)
                                break
                            except RuntimeError as error:
                                if stopped:
                                    return False
                                if self._transfer_failures >= 5:
                                    raise
                                reason = str(error)
                        record_gap(begin, reason)
                        summary.failed(region, seg_label, reason)      # 认不出位置、没有能去的传送点：一个点一个点跳完，不经过 segment_failed
                        self._note_skip(f"{seg_label}第 {begin+1} 点", reason)
                        begin += 1
                        target_index = begin
                        if begin == len(route.waypoints):
                            return True
                    self._walk_with_transfers(nav, route, 1, visit, progress, True, state,
                                              lambda: stopped, begin, seg_label, keep_stops=True, blocks=True)
                    if not stopped:
                        progress(0, len(route.waypoints))
                        summary.maps[region].segments[seg_label] = "到段尾"
                    return not stopped


                regions = self._full_regions(here.region if here.located else self._last_known_region())
                summary.planned = tuple(regions)
                self._catcher = catcher = self._catcher_for(nav, state, to_spot, aside, regions, ticket, day.chest if day else ())
                self._looker = looker = self._looker_for(nav, state)
                if self.config.get(LOOKS_ONLY) is True:         # 停在回头看那一步的接着看：路线不飞，和跑完以后回头看走同一段
                    summary.only_look(regions)
                    self._transfer_failures, self._backfill_relocate, low = 0, True, True         # 不知道人停在哪、离地多高：头一只也先传送过去
                    finish()
                    broken = summary.cancelled or ""
                    return
                for region in regions:
                    ledger(region)
                    segment_offsets[region] = len(plan_counts)
                    files_counted[region] = tuple(self._full_segments(region))
                    plan_counts.extend(points_of(region, files_counted[region]))
                self.plan_fell = self.config.get(LEFT_ONLY) is True and all(KiboRouteTask._to_see(self, region) is None for region in regions)
                self._recount = recount
                # 回放玩家自己的录制：不拿跑图录像去改他的线
                optimizer = _NoOptimizer() if self._replay_plan or self.config.get(LEFT_ONLY) is True else RouteOptimizer(log=self.log_info)
                if self._run_full(regions, run_segment, optimizer):
                    finish()
                    if catcher is not None:         # 去捡东西的路上不去抓：一处一处停过去，半路走开就接不上了。开出来的特殊宝箱怪除外，见 Catcher.take
                        from src.tasks import route_catch
                        catcher.busy = route_catch.ERRAND
                    broken = self._picks_after(regions, nav, state, to_nest)
                    self.log_info("整图已跑到末段，部分点段已跳过" if self._skipped else "整图全部跑完", notify=not summary.left_over())       # 有没跑成的，紧跟着的总结会说没跑完，不先弹一条相反的
                else:
                    broken = FOUND_ONE if stopped else self._gave_up
                return
            laps = int(self.config.get("循环次数"))
            def verify_mesh_snapshot():
                if not mesh_mode or entry_smoke or route is None or route.source != MESH_SOURCE:
                    return
                from src.kibo.mesh_execution_gate import check_mesh_snapshot
                from src.kibo.patrol_mesh.apc_local import VERSION
                metadata = route.mesh_metadata
                allowed, reason = check_mesh_snapshot(
                    Path(__file__).resolve().parents[2] / "user_data" / "terrain_local" / VERSION,
                    region=route.region,
                    mesh_version=str(metadata.get("mesh_version", "")),
                    mesh_digest=str(metadata.get("mesh_digest", "")),
                )
                if not allowed:
                    raise RuntimeError(f"自主网格执行前复核失败：{reason}")

            for round_index in range(laps):
                if auto:
                    route = self._auto_route(state, data)
                    if route is None:
                        break
                route = KiboRouteTask._on_terrain(nav, route)          # 存下来的 auto-*.json 里没有 replay：以后可能在没有地形数据的时候拿来飞
                verify_mesh_snapshot()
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
                with KiboRouteTask._low_lap(self, nav, route) as low:
                    teleported = self.config.get("自动传送到起点") and KiboRouteTask._through_break(self, lambda: self._teleport_to_start(route, state))
                    KiboRouteTask._segment_mount(self, nav, state().mounted, low)       # 没下坐骑的，镜头还是游戏摆的，也要先低头
                    self._finish_transfer_timing(state)
                    self._check_approach(route, 0, state)
                    self._walk_with_transfers(nav, route, 1, visit, progress,
                                              auto or teleported, state, lambda: stopped, keep_stops=auto)
                flush(route.region)
                if stopped:
                    break
                summary.maps[route.region].segments[seg_label] = "到段尾"
            if stopped:
                broken = FOUND_ONE
            elif summary.maps:
                finish()
        except LaunchPaused as pause:
            broken = str(pause)
            return
        except (ValueError, RuntimeError, OSError) as error:
            broken = "出错停下了"
            self._diagnostic(f"跑图停止：{error}")
            raise
        except Exception:                                     # 没想到的那种错也不许写成跑完了。是用户点的停止，下面照样写「中途停止了」
            broken = "出错停下了"
            raise
        finally:
            broken = str(self._out or "") or broken           # 半路上被哪里吞掉了，最后停下的缘故也还是它
            self._looker, self.glancing = None, False
            if (busy := self._catcher) is not None:
                self._catcher, self.catching = None, ""
                try:
                    busy.close()
                except Exception as error:                    # 收尾还有一长串要做，不能停在这里
                    self.log_info(f"去抓特殊奇波的记录没收好：{error}")
            summary, self._run_summary = self._run_summary, None
            no_go.solo(False)                                 # 只在这一趟里算数：跑完了界面排路线，不能还当城里能飞
            self._segment_failed = self._recount = None
            self._debug = None
            live.clear()
            self._ground_scan = None
            self._coverage_ascent = self._coverage_break = self._record_gap = self._save_coverage = None
            if full:
                self.log_info("本轮跳过：" + ("；".join(self._skipped) or "无"))
            service.set_route(None)
            if self._took_over:
                if (self._holding and self._out is None and not (summary and summary.cancelled) and not self._stall.fired
                        and getattr(self, "enabled", True) and self.config.get("我已了解键鼠模拟的封号风险") is True):
                    self._release_forward_hard()
                else:
                    self._holding = False
                    if self._child is None:
                        self._force_release(self.config.get("前进键", "w"))
            self._refresh_enabled = False
            self._stop_child()
            if self._ai_on:
                self._ai_on = False
                self.ai_close()
            if close_obstacles:
                close_obstacles()
            if self._recorder is not None:
                try:
                    if summary and (summary.maps or summary.eggs or summary.chests):
                        stopped = "中途停止了" if not getattr(self, "enabled", True) else broken
                        try:
                            summary.count_unsure(service.kibo_marks)
                        except Exception as error:                  # 数不成就不说，不能耽误收尾
                            self.logger.warning(f"没看清的特殊奇波没数成：{error}")
                        line = summary.headline(REGION_NAMES, stopped) + server_trial.asks(self)
                        self.info_set("跑图状态", line)
                        self.log_info(line, notify=True)
                        summary.write(self._recorder.folder, ledgers, REGION_NAMES, self.log_info)
                except OSError as error:
                    self.log_info(f"跑图总结写入失败：{error}")
                finally:
                    recorder, self._recorder = self._recorder, None
                    recorder.close()
                    KiboRouteTask._swept_end(self)
                    KiboRouteTask._recheck_marks(self, recorder.folder)
                    KiboRouteTask._count_eggs(self, recorder.folder)
