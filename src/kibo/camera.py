"""前台相对鼠标移动（转视角）。用 Win32 SendInput，不加新依赖。

需要游戏窗口在前台、ok-kibo 以管理员身份运行。像素/度比例需在游戏里实测校准。
"""

from __future__ import annotations

import ctypes
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
import math
from pathlib import Path
import time
from typing import TYPE_CHECKING
from ctypes import wintypes

from src.kibo import helper_trail
from src.kibo.camera_agent import VERSION

if TYPE_CHECKING:
    import numpy as np
    from src.kibo.habitat_patrol import Targets
    from src.kibo.patrol_mesh.apc_observer import BoundFrames
    from src.kibo.patrol_mesh.apc_session import FieldReport
    from src.kibo.walk_session import Readings
    from src.tasks.AIControlTask import AIControlTask

INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG))]


class _INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("_pad", ctypes.c_byte * 32)]

    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def move_mouse_relative(dx: int, dy: int = 0) -> None:
    if not dx and not dy:
        return
    inp = _INPUT(type=INPUT_MOUSE)
    inp.mi = _MOUSEINPUT(dx, dy, 0, MOUSEEVENTF_MOVE, 0, None)
    if ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)) != 1:
        raise RuntimeError("Windows 未接收鼠标输入，请检查游戏和助手的权限")


PIECE_PX, PIECES, FRAME_S = 20, 12, .015      # 一小下推多少；最多拆几下；隔多久推下一下，差不多是游戏的一帧


def pieces(dx: float, dy: float = 0, most: int = PIECES) -> list[tuple[int, int]]:
    """转镜头的一段拆成很多小下。同样推这么多，游戏里每一下真转多少都有出入：2026-12-22 实机，100 像素一下推完，
    几次之间差 5.4%，拆成 5 小下只差 0.5%。出入大约只剩一小下的那么多，所以大转弯不用拆得更碎：
    90 度拆成 12 下差不到半度，0.2 秒转完；每下都只推 20 像素要将近一秒，人早飞过头了。"""
    dx, dy = round(dx), round(dy)
    count = min(most, math.ceil(max(abs(dx), abs(dy)) / PIECE_PX))
    return [(dx * (k + 1) // count - dx * k // count, dy * (k + 1) // count - dy * k // count) for k in range(count)]


def push_view(child, dx: float = 0, dy: float = 0, *, sleep=time.sleep, ready=None, done=None, most: int = PIECES) -> None:
    """转镜头、抬头低头都从这里走。child 是后台桌面的输入助手，没有就推自己桌面上的鼠标。
    每一小下之前先问 ready（不该推了由它抛出来），推完告诉 done 推了多少。"""
    for x, y in pieces(dx, dy, most):
        if ready is not None:
            ready()
        if child is not None:
            child.call("move_relative", dx=x, dy=y)
        else:
            move_mouse_relative(x, y)
        if done is not None:
            done(x, y)
        sleep(FRAME_S)


class EncounterPort:
    """群落动作的唯一提交处。当前只记录模拟事件，没有游戏输入后端。"""
    from threading import Lock
    _lock=Lock()
    _owner=None

    def __init__(self, encounter, read_frame, clock, active):
        self.encounter=encounter
        self.read_frame=read_frame
        self.clock=clock
        self.active=active
        self.events=[]
        self.capture_cards=[]

    @classmethod
    def for_site(cls, service, site, encounter, read_frame, clock, active, wall):
        from src.kibo.encounter import map_checked
        from src.kibo.lineage import GroupTarget
        selected=GroupTarget.select(site)
        if (selected.region,selected.site,selected.species)!=encounter.scope[2:]:
            raise ValueError("选定群落已改变")
        def read():
            return map_checked(read_frame(),service,site,wall())
        return cls(encounter,read,clock,active)

    def _in_session(self):
        try:
            if self.active() is True:
                return True
        except Exception:
            self._stop()
            raise
        self._stop()
        return False

    def _read_sight(self):
        from src.kibo.encounter import Sight
        sight = self.read_frame()
        if isinstance(sight, Sight) and sight.identity[:4] != self.encounter.scope[:4]:
            self._stop()
            return None
        return sight

    def step(self):
        with EncounterPort._lock:
            e=self.encounter
            if EncounterPort._owner not in (None,self) or e.closed:
                return None
            if not self._in_session():
                return None
            EncounterPort._owner=self
            try:
                s=self._read_sight()
                now=self.clock()
                if e.closed or not self._in_session():
                    return None
                if e.pending:
                    e.observe(s,now)
                    if e.closed:
                        self._stop()
                    return None
                action=e.observe(s,now)
                if not action:
                    if e.closed:
                        self._stop()
                    return None
                # 提交前独立重读，不能重复使用生成意图的那帧。
                fresh=self._read_sight()
                now=self.clock()
                if (e.closed or not self._in_session() or e.intent(fresh,now)!=action or
                        fresh.identity!=s.identity or not 0<fresh.frame-s.frame<=.25
                        or action=="capture" and fresh.wheel!=s.wheel
                        or action=="attack" and e.protected):
                    e.samples.clear()
                    e.protected=True
                    return None
                e.pending=(action,fresh.identity,now)
                e.last, e.checked_at = fresh.frame, now
                e.samples.clear()
                if action=="capture":
                    e.pending_wheel=fresh.wheel
                    self.capture_cards.append(fresh.wheel.selected)
                    e.throws+=1
                self.events.append(action)
                return action
            except Exception:
                self._stop()
                raise

    def receipt(self,identity,outcome,frame):
        with EncounterPort._lock:
            return self._receipt(identity, outcome, frame)

    def _receipt(self, identity, outcome, frame):
        if EncounterPort._owner is not self or self.encounter.closed or not self._in_session():
            return False
        try:
            now = self.clock()
            if not self._in_session():
                return False
            return self.encounter.acknowledge(identity,outcome,frame,now)
        except Exception:
            self._stop()
            raise
        finally:
            if self.encounter.closed:
                self._stop()

    def catch_result(self, identity, result, frame):
        with EncounterPort._lock:
            if EncounterPort._owner is not self or self.encounter.closed or not self._in_session():
                return False
            try:
                return self._catch_result(identity, result, frame)
            except Exception:
                self._stop()
                raise

    def _catch_result(self, identity, result, frame):
        from src.kibo.encounter import valid_identity
        from src.kibo.lineage import SPECIES
        pending = self.encounter.pending
        if not pending or pending[0] != "capture" or not valid_identity(identity) or pending[1] != identity:
            return False
        if result.is_catch_screen is not True or result.is_special is not True:
            return False
        name = SPECIES[identity[6]][0]
        if result.prefix not in ("异色", "星彩", "") or result.name != result.prefix+name:
            return False
        if not result.prefix and result.shiny is not True:
            return False
        if identity[7] in ("异色", "星彩") and result.prefix != identity[7]:
            return False
        if identity[7] in ("闪光", "shiny") and result.shiny is not True:
            return False
        return self._receipt(identity, "caught", frame)

    def _stop(self):
        self.encounter.cancel()
        if EncounterPort._owner is self:
            EncounterPort._owner=None

    def stop(self):
        with EncounterPort._lock:
            self._stop()


def auto_session_enabled(task):
    from src.tasks.AIControlTask import AUTO, RISK, PAID

    return bool(task is not None and task.config.get(AUTO) is True and task.config.get(RISK) is True
                and task.config.get(PAID) is False)


@contextmanager
def _boot_connection(shared, session):
    """原生助手断线后不重发。只在本次准备期间独占自己的连接。"""
    from math import isfinite
    from pathlib import Path
    from ok.child_session import host
    from ok.child_session.client import AgentClient
    from ok.child_session.protocol import AgentError
    from src.kibo import game_launcher as launch

    project = Path(host.project_dir()).absolute()
    if (project != Path(shared.project_dir).absolute() or project != Path(__file__).absolute().parents[2]
            or type(session) is not int or session <= 0):
        import logging
        logging.getLogger("ok.kibo.boot").warning(
            "boot binding rejected project=%s shared=%s source=%s session=%s",
            project, Path(shared.project_dir).absolute(),
            Path(__file__).absolute().parents[2], session)
        raise launch.LaunchPaused("启动助手项目或会话不符")

    # The framework client can outlive a project-path switch (for example when
    # the checkout is also reachable through an H: drive mapping). Read the
    # registration from the path we just validated, then reconcile it with the
    # shared client's active socket identity. This keeps one fixed project
    # binding without scanning unrelated registration files.
    project_client = AgentClient(str(project))
    initial = project_client.agent_info()
    import logging
    logging.getLogger("ok.kibo.boot").warning(
        "boot registration source host=%s shared=%s active=%s",
        host.project_dir(), getattr(shared, "project_dir", None),
        getattr(shared, "_agent", None))
    # 游戏内输入另有专用助手。框架助手可用普通权限，但不能中途换权限。
    elevated = initial.get("elevated") if type(initial) is dict else True

    def identity(info):
        valid = (type(info) is dict and type(elevated) is bool
                 and info.get("elevated") is elevated
                 and all(type(info.get(k)) is int and info[k] > 0
                         for k in ("pid", "port", "session"))
                 and info["port"] <= 65535 and info["session"] == session
                 and type(info.get("started")) in (int, float)
                 and isfinite(info["started"]) and info["started"] > 0)
        if not valid:
            import logging
            details = ({key: (type(info.get(key)).__name__, info.get(key))
                        for key in ("pid", "port", "session", "elevated", "started")}
                       if isinstance(info, dict) else {"type": type(info).__name__})
            logging.getLogger("ok.kibo.boot").warning(
                "boot registration rejected expected_session=%s expected_elevated=%s details=%s",
                session, elevated, details)
            raise launch.LaunchPaused("启动助手还没准备好（它登记在别的子会话上）。请到「后台桌面」页点一次「停止」再点「启动」，等画面出来后重新开始。")
        return info["pid"], info["port"], info["started"]

    original = identity(initial)
    active = getattr(shared, "_agent", None)
    if active is not None and active != original[:2]:
        logging.getLogger("ok.kibo.boot").warning(
            "boot registration does not match shared binding active=%s registration=%s",
            active, original[:2])
        raise launch.LaunchPaused("启动助手连接已变化")

    class BootClient(AgentClient):
        # 父类会在发送或读取失败时先 close()，再调用 _connect() 重放一次。
        # 将第二次建连拒绝在协议层发包之前，包括启动助手自己的 launch。
        connected = False
        launcher_selected = False

        def _connect(self):
            if identity(self.agent_info()) != original:
                raise AgentError("启动助手已更换")
            if self.connected:
                if self._sock is None or self._sock is not self.bound_socket:
                    raise AgentError("启动助手连接已中断")
                return
            self.connected = True
            super()._connect()
            if (self._sock is None or self._agent != original[:2]
                    or identity(self.agent_info()) != original):
                raise AgentError("启动助手身份未确认")
            self.bound_socket = self._sock

        def bind(self):
            ping = self.call("ping")
            launch._same_session(ping, session)
            if ping.get("ok") is not True or ping.get("elevated") is not elevated:
                raise launch.LaunchPaused("无法确认启动助手")

        def request(self, cmd, **kwargs):
            if cmd == "configure" and kwargs.get("window") == launch.LAUNCHER_WINDOW:
                self.launcher_selected = True
            try:
                reply, payload = super().request(cmd, **kwargs)
            except AgentError as exc:
                if cmd == "launch":
                    launch.logger.warning("启动器没开成，助手说：%s", helper_trail.plain(exc, project))
                    raise launch.LaunchPaused(launch.LAUNCH_UNCLEAR) from exc
                raise
            if cmd in ("configure", "launch"):
                if type(reply) is not dict or reply.get("ok") is not True:
                    if cmd == "launch":
                        launch.logger.warning("启动器开没开成说不清，助手回的是：%s", helper_trail.plain(reply, project))
                        raise launch.LaunchPaused(launch.LAUNCH_UNCLEAR)
                    raise AgentError("启动窗口选择未确认")
                if cmd == "configure" and kwargs.get("window") == launch.GAME_WINDOW:
                    self.launcher_selected = False
            return reply, payload

    agent = BootClient(str(project))
    try:
        agent.bind()
        yield agent
    finally:
        agent.close()
        # configure 修改整个子会话代理的目标。若原连接已断，仅恢复同一代
        # 助手的游戏选择器。不能把丢失的启动或取帧转到另一条连接。
        if agent.launcher_selected:
            restore = BootClient(str(project))
            try:
                restore.bind()
                restore.call("configure", window=launch.GAME_WINDOW)
            finally:
                restore.close()


HELPER_TURNS = 3        # 助手断了从头走，一共走几遍
CLAIM_S = 40            # 领月卡的那一屏自己会倒数过去，最多等这么多秒，还在就请用户自己点


def _helper_broke(error):
    """这一遍没走成，是不是因为助手断了：顺着「因为什么」往回找。"""
    from ok.child_session.protocol import AgentError
    from src.kibo.camera_agent import ChildInputLost
    while error is not None and not isinstance(error, (AgentError, ChildInputLost)):
        error = error.__cause__ or error.__context__
    return error is not None


def _shows_up(agent, windows, check, sleep):
    """断的那一刻正在打开启动器，或者正点着「启动游戏」，成没成不知道：等窗口出来，别又开一个。等不到就是没成，接着照常走。"""
    from src.kibo.game_launcher import GAME_WINDOW
    try:
        for _ in range(20):
            for window in windows:
                check()
                agent.call("configure", window=window)
                if agent.call("window_info").get("exists") is True:
                    return
            sleep(2)
    finally:
        agent.try_call("configure", window=GAME_WINDOW)


class _NotInGame(Exception):
    """往回走的时候又到了标题页、登录、更新这些进游戏之前的画面，或者窗口没了、被别的挡住了，交回给 game_launcher.prepare。"""


def enter_world(task, manager, session, check, client, *, entry=True, monthly=False, opening=None, seen=None,
                notify=None, sleep=time.sleep, midway=False):
    """把后台桌面里的游戏带进大世界。跑图、作业、软件打开时都走这一条路，约定见 docs/spec/start.md。

    没开就点启动器的「启动游戏」，停在标题页就点「开始旅程」，在家园就出来，挡路的公告、主菜单、地图只点关闭。
    停在背包、角色、设置这些页面里，照场景表（channel/scenes.py）自己走回来；没见过的页面按两三下 Esc 试试；像在放剧情、正在打架的只等。
    成不了抛 LaunchPaused，那句话直接给用户看。
    号被顶下线、被查了的，抛过一次以后，用户自己再点开始之前，不管谁叫都直接抛同一句（docs/spec/kicked.md）。
    task 借来认字、记语言、写日志。check() 每一步前后都叫，不能再做时由它抛错。client 是后台桌面的输入助手。
    entry 为假时不开启动器，也不点上面那两个按钮，停下请用户自己开。monthly：每天的月卡和奖励画面可以关。
    opening() 在真要点那两个按钮之前叫；seen(画面, 文字, 有没有小地图, 判断) 每看一眼叫一次；notify(一句话) 说走到哪了。
    midway：已经在大世界里做着事，半路又来的。这时见到标题页，不知道是怎么退出来的，不自己点进去。
    """
    from ok.child_session import win_api
    from ok.child_session.protocol import AgentError
    from ok.feature.Box import relative_box
    from src.kibo.map_service import APMAP_DIR  # noqa: F401  初始化定位模块搜索路径
    from bsm.calibrate import detect_minimap
    from bsm.mount import detect_mount_state
    from src.kibo import account, game_launcher as launch, game_version, helpers_alive, kicked, launcher_off, servers
    from src.kibo.camera_agent import ChildInputError
    from src.kibo.channel import lost, scenes
    from src.kibo.channel.navigate import Navigator, Options, Tools
    from src.kibo.channel.pages import paying, recognise, signed_out
    from src.tasks.AIControlTask import know_server, look_at
    if said := kicked.why():
        raise launch.SignedOut(said)
    puzzled = [kicked.UNSEEN] if midway else []                 # 助手断了从头再走的几遍，共用这一份
    last = [None, None]                 # 最近看到的画面，和它认成的样子（pages.Look）
    pressing = []                       # 点了「启动游戏」、还没等到回话
    say = notify or task.log_info

    def alive():
        check()
        if (not session or session == win_api.current_session_id() or session != win_api.child_session_id()
                or not manager.uses_child_session() or task.config.get(launch.RISK) is not True):
            raise launch.LaunchPaused("子会话准备已停止")

    def language():
        return getattr(task, "_game_lang", None)

    def placed(frame, boxes):
        """画面上还没认出是哪个服的（黑屏、加载）：文件确凿是外服的照它读，不然照国服的开法走，和以前一样；认出是外服的，下面当场交还用户。"""
        look, home = look_at(task, frame, boxes), asked[0]
        return look if look.lang else replace(look, lang=home.lang if home is not None and home.sure and home.lang in servers.MADE else servers.CN)

    def read_text(frame):
        h, w = frame.shape[:2]
        # 使用 ok 的 OCR 后端，待机时不等待任务执行器解除暂停。构造文本框时已调用任务自己的 fix_texts。
        boxes, _ = task.ocr_fun("default")(relative_box(w, h, 0, 0, 1, 1), frame, None, 1, task.ocr_default_threshold, "default")
        return boxes or ()

    claiming = {}                       # 领月卡的那一屏从什么时候起
    asked = [None, float("-inf")]       # 开着的游戏，文件说是哪个服；什么时候看的
    numbers = [""]                      # 刚才那一眼写着的进度：百分之几、几 MB
    odd = [0]                           # 文件认不出的：连着几眼，原来的字像外服

    def inspect(frame):
        if launch.time.monotonic() - asked[1] >= 5.:        # 翻一遍所有的进程要十来毫秒，不用每一眼都翻
            asked[:] = launch.running(session), launch.time.monotonic()
            know_server(task, asked[0])
        boxes, circle = read_text(frame), detect_minimap(frame) is not None
        numbers[0] = launch.progress_text(boxes)
        world = circle and (detect_mount_state(frame) is not None or launch.world_text([b.name for b in boxes]))
        home = asked[0] is not None and asked[0].lang == servers.CN       # 文件说是国服的，有一块字读岔了也不疑心
        raw = [] if home else launch.raw_texts(boxes)
        state, box = launch.decision(boxes, world, close_monthly=monthly and language() == "zh-CN", lang=language(), size=frame.shape[:2], raw=raw)
        # 外服的，除了已经在大世界、家园，什么都不点。还没认出来的（黑屏、加载）照国服流程走，真要点的时候画面上还得认出是国服
        looks = launch.refusal(screen=launch.looks_abroad(raw))
        odd[0] = odd[0] + 1 if looks else 0
        sure = launch.refusal(asked[0], game_version.chosen(), language(), opened=True)
        abroad = sure or looks
        if not abroad and state == "点击" and not home and language() != servers.CN:
            abroad = launch.refusal(servers.Proof(None, "", False), opened=True)
        if state != "等待" or not launch.daily_claim(boxes):
            claiming.clear()
        elif launch.time.monotonic() - claiming.setdefault("since", launch.time.monotonic()) > CLAIM_S:
            state = "请手动关闭每日奖励画面"
        if seen is not None:
            seen(frame, boxes, circle, state)
        if state not in ("就绪", "点击"):                    # 号被退出来的，哪个服都要说得出
            last[:] = frame, placed(frame, boxes)
            if out := signed_out(last[1]):
                hands_off = paying(last[1]) or abroad
                return launch.OUT, replace(out, at=()) if hands_off else out          # 不给位置，就不会去点 ×
        korean = servers.KO in (asked[0] and asked[0].lang, language())            # 韩服软件没有做，已经在大世界的也停
        if abroad and (korean or state not in ("就绪", "家园")):
            if looks and not sure and odd[0] < launch.ABROAD_LOOKS:     # 只有这一眼像：不点，再看看
                return "等待", None
            raise launch.LaunchPaused(abroad)
        if state == "点击" and getattr(box, "name", "").strip(" ·•∙.。・-—") in launch.ENTRY_WORDS:
            if not entry:
                raise launch.LaunchPaused("已关闭自动进入大世界，请手动点击「开始旅程」后重新开始")
            if opening is not None:
                opening()
        elif state not in ("就绪", "点击"):                  # 说不准、说要等、说要人处理的，照场景表再认一遍
            state = lost.better(state, last[1])
            if state == launch.PAID_PAGE:
                launch.logger.info("像付费画面，凭的是这几块字（字，横，竖）：%s", lost.paid_words(last[1]))
        return state, box

    def send(cmd, **args):
        """动手前再确认一遍：输入助手还在这块后台桌面里，也还允许做。"""
        if client.call("ping").get("session") != session:
            raise launch.LaunchPaused("输入助手的会话不匹配")
        alive()
        client.call(cmd, **args)

    def press_launcher(x, y, *, window):
        if why := launch.refusal(screen=language()):
            raise launch.LaunchPaused(why)
        alive()
        if opening is not None:
            opening()
        expected = [window.get(key) for key in ("hwnd", "width", "height")]
        if not all(type(value) is int and value > 0 for value in expected):
            raise launch.LaunchPaused("启动器窗口身份未确认")
        if client.call("ping").get("launcher_click_v1") is not True:
            raise launch.LaunchPaused("输入助手不支持受限启动器点击")
        try:
            pressing[:] = [launch.GAME_WINDOW]
            receipt = client.call("launcher_click", x=x / window["width"], y=y / window["height"],
                                  expected_window=expected, expires=time.monotonic() + 2.0)
        except Exception as error:
            if "已过期" in str(error):  # 助手没点，重新看画面
                pressing.clear()
                raise launch.LauncherClickStale() from error
            raise
        pressing.clear()
        if receipt.get("launcher_click_v1") is not True:
            raise launch.LaunchPaused("启动器点击回执未确认")
        if closed := receipt.get("closed"):
            task.log_info(f"「启动游戏」按钮被别的窗口盖住，已关闭 {len(closed)} 个窗口（类型：{'、'.join(map(str, closed))[:120]}）")
        task.log_info("启动器已通过命中测试点击「启动游戏」，等待游戏窗口")

    def press_home():
        send("tap", key="h", seconds=.05)
        task.log_info("已确认在家园，按 H 请求退出家园")

    def walk_back():
        """停在游戏里面的某一页：走回大世界，和作业用的是同一套导航（channel/navigate.py）。返回有没有进展：按过键，或者看清已经在大世界了。
        看出来是剧情、打架、黑屏、画面还在变的不停下，交回 prepare 照它的时限等。走不到才停下，说清停在哪、请用户做什么。"""
        ready, pressed = [last[1]], []   # 刚看过的那一眼先用上：静止的页面十来秒才有一张新画面

        def glance():
            alive()
            if not ready:
                if agent.call("window_info").get("exists") is not True:         # 窗口没了还去截图，助手会直接报错
                    raise _NotInGame()
                if (frame := agent.frame()) is None:
                    return None
                last[:] = frame, placed(frame, read_text(frame))
            else:
                ready.clear()
            if out := signed_out(last[1]):
                kicked.glimpse(puzzled, out)
            if out or recognise(last[1]).scene in ("launcher", "title", "login", "update"):
                raise _NotInGame()
            return last[1]

        def touch(cmd, **args):
            if agent.call("window_info").get("foreground") is not True:         # 按下去会打给挡在前面的那个程序
                agent.try_call("front")
                raise _NotInGame()
            scene = scenes.SCENES[recognise(last[1]).scene]
            say("停在一个没见过的画面，按一下 Esc 看看" if scene.id == "unknown" else f"{scene.head}，先回到大世界")
            pressed.append(cmd)
            send(cmd, **args)

        def keep(scene):
            launch.save_shot(last[0])
            return ""
        tools = Tools(look=glance, key=lambda key, hold: touch("tap", key=key, seconds=hold), spot=lambda x, y, what: touch("click", x=x, y=y),
                      now=lambda: launch.time.monotonic(), sleep=sleep, log=lambda row: launch.logger.info("走回大世界 %s", row), keep=keep)
        try:
            result = Navigator(tools, Options(consent=True, gates=frozenset(("daily",) if monthly else ()), trust=frozenset(scenes.IN_USE),
                                              escapes=3, leave_paid=False)).ensure("world")
        except _NotInGame:
            return bool(pressed)
        why = result.kind or ("" if result.scene == "unknown" else result.scene)       # 凭的是连着几眼，不看最后那一眼：它可能正好认岔了
        if not result.ok and (why or pressed) and why not in ("story", "dim", "blank", "changing", "battle", "boss_battle", "dialogue", "cutscene"):
            raise launch.LaunchPaused(result.message)
        return result.ok or bool(pressed)

    def own_up(error=None):
        """没进成大世界，路上又看到过「退出登录」的框、没等看清就没了的：不管最后凭什么停，缘故都是它。该拦的拦上，话也说它的。"""
        out = kicked.glimpsed(puzzled)
        if out is None or isinstance(error, launch.SignedOut):
            return
        said = kicked.stop(out)
        if isinstance(error, launch.LaunchPaused):
            raise launch.SignedOut(said) from error

    unsure = ()                         # 断的那一刻正等着哪个窗口出来
    for turn in range(HELPER_TURNS):    # 哪个助手断了，都等它接上再从头走一遍：游戏开没开、停在哪一页，全部重新看
        try:
            with launch.LOCK:
                alive()
                if client.ensure().get("session") != session:
                    raise launch.LaunchPaused("输入助手的会话不匹配")
                if turn:
                    manager.child_session_client().try_call("ping")          # 大家共用的那条连接还认着断了的那一个
                with _boot_connection(manager.child_session_client(), session) as agent:
                    if unsure:
                        _shows_up(agent, unsure, alive, sleep)
                    launch.prepare(manager, session, alive, inspect, lambda x, y: send("click", x=x, y=y), read_text=read_text,
                                   press_launcher=press_launcher if entry else None, press_home=press_home,
                                   home_confirm=lambda frame: launch.home_confirm_box(read_text(frame)),
                                   notify=say, language=language, sleep=sleep, bound_agent=agent, allow_entry=entry, walk_back=walk_back,
                                   puzzled=puzzled, here=launch.on_own_desktop, progress=lambda: numbers[0])
            kicked.entered()
            launcher_off.in_world()
            break
        except (AgentError, ChildInputError, launch.LaunchPaused) as error:
            if turn + 1 == HELPER_TURNS or not helpers_alive.KEEPER.watching or not _helper_broke(error):
                own_up(error)
                if isinstance(error, AgentError):
                    raise launch.LaunchPaused("启动助手连接已中断，请检查子会话") from error
                raise
            launch.logger.warning("开游戏、回大世界时助手断了（%s），等接上以后从头再走", error)
            unsure = tuple(pressing) or ((launch.GAME_WINDOW, launch.LAUNCHER_WINDOW) if str(error) == launch.LAUNCH_UNCLEAR else unsure)
        except Exception:                   # 用户点了停止。框是他关的，也得拦上：不然过一会儿软件自己又登回去了
            own_up()
            raise
        try:
            client.regain(check, sleep)
        except helpers_alive.HelperGone as gone:
            stuck = launch.LaunchPaused(str(gone))
            own_up(stuck)
            raise stuck from gone
        except Exception:                   # 等着接上的时候他点了停止，也一样
            own_up()
            raise
        say("后台桌面的助手断了一下，接上了，从头再看一遍游戏停在哪")
    try:
        account.entered(lambda seconds: (check(), sleep(seconds)))
    except account.Stuck as error:
        raise launch.LaunchPaused(str(error)) from error


def check_card_selection(project, *, switch=False, sample_view=None):
    """仅走已确认风险的 AI 任务。取样角度 -1/0/1 为稍抬、原位、稍低，不切卡。"""
    import json
    import logging
    from math import dist
    from pathlib import Path
    import time

    from ok.child_session.client import AgentClient
    from ok.child_session.win_api import child_session_id, current_session_id
    from onnxocr.onnx_paddleocr import ONNXPaddleOcr
    from src.kibo.ai_control import lock
    from src.kibo.card_menu import expanded_row, inspect_menu, menu_quality, stable_menu
    import cv2
    from src.kibo.game_locale import PAID_WORDS, PRICE
    from src.kibo.patrol_mesh.apc_flight import Hold, coordinate, finite, require
    from src.kibo.patrol_mesh.apc_observer import BoundFrames
    from src.tasks.AIControlTask import PAID, RISK
    from tools.kibo_ctl import Client, session_info

    sampling = sample_view is not None
    if sampling and (type(sample_view) is not int or sample_view not in (-1, 0, 1) or switch is not False):
        raise ValueError("取样只允许三个固定视角，不能与切卡同时使用")
    root = Path(project).absolute()
    require(root.is_dir(), "项目路径无效")
    session = child_session_id()
    require(session and session != current_session_id(), "需要原生子会话")
    channel = Client(root/"user_data"/"ai_control", timeout=3.)
    initial = session_info(channel.directory)
    from src.kibo.map_service import _child_project_dir
    registration_root = Path(_child_project_dir()).absolute()
    require(registration_root == root, "原生代理登记路径不匹配")
    client = AgentClient(str(registration_root))
    engine = ONNXPaddleOcr(use_angle_cls=False, use_npu=False, use_openvino=True,
                          logger=logging.getLogger("check_card_selection"))
    deadline = time.monotonic()+45.

    def guard():
        config = json.loads((root/"configs"/"AIControlTask.json").read_text("utf-8-sig"))
        info = session_info(channel.directory)
        require(config.get(RISK) is True and config.get(PAID) is False and info.get("allow_paid") is False
                and info.get("hwnd") == 0 and info.get("supports_ttl") is True and info == initial
                and time.monotonic() < deadline, "子会话控制条件不满足")
        frames.guard()

    def screen():
        from src.kibo import game_launcher as launch
        from src.kibo.mesh_station import allowed, cards_page
        guard()
        result = channel.ocr(front=False)
        require(result.get("ok") is True, "画面识别失败")
        names = ["".join(box["text"].split()) for box in result["boxes"]]
        text = "".join(names)
        if sampling:
            # 只认已核实的 G 页固定提示，不放过独立的退出或确认按钮。
            modal_text = text
            if cards_page(text) and names.count("退出星结模式") == 1:
                modal_text = "".join(name for name in names if name != "退出星结模式")
            require(allowed(text) and not launch._paid(names) and not launch._modal(modal_text)
                    and not launch._startup_matches(names) and not any(w in text for w in launch._LOGIN_WORDS),
                    "画面有登录、更新、交易或其他提示，停止取样")
        require(text and not PRICE.search(text) and not any(word in text for word in (
            *PAID_WORDS, "对话", "对决邀请", "设置", "退出游戏", "确认使用", "购买", "消耗", "结算")),
            "当前画面不适合核对星结卡")
        if cards_page(text):
            return "menu"
        if ("星结" in text and ("骑乘轮盘" in text or "开启骑乘" in text)
                and "切换星结卡" not in text and "冒险地图" not in text and "世界地图" not in text):
            return "world"
        return "unknown"

    def tilt(direction):
        require(sampling and direction in (-1, 1) and screen() == "world", "取样前画面变化")
        guard()
        reply = channel.mouse(0, 120*direction, front=False)
        require(reply.get("ok") is True and reply.get("msg") == "完成", "视角调整未确认，禁止重试")
        time.sleep(.55)

    def press(key, expected, current=None):
        require(key in ("g", "esc", "1", "2") and screen() == expected, "按键前画面变化")
        if key in ("1", "2"):
            selected = 3-int(key)
            require(current is not None and current.can_probe(selected), "卡片身份或所选行未确认")
            frame, _, stamp, _ = frames.read()
            image = cv2.resize(frame, (1920, 1080))
            require(expanded_row(image, current.rows) == selected and time.monotonic()-stamp <= .20,
                    "按键前选中框已变化")
        guard()
        if key == "g":
            result["requested"] = True
        response = channel.key(key, .065, front=False)
        require(response.get("ok") is True and response.get("msg") == "完成", "按键结果不明确，禁止重试")
        time.sleep(.55)

    def read_selection(stage):
        readings = []
        samples = []
        for _ in range(3):
            guard()
            if sampling:
                require(screen() == "menu", "选卡画面已变化，停止取样")
            frame = frames.read()[0]
            readings.append(inspect_menu(frame, engine.ocr, require_layout=sampling))
            if sampling:
                samples.append(frame)
        guard()
        if samples:
            from uuid import uuid4
            folder = root/"user_data"/"card_samples"/uuid4().hex
            require(root in folder.resolve().parents, "样本目录不在项目内")
            folder.mkdir(parents=True)
            for index, image in enumerate(samples, 1):
                ok, png = cv2.imencode(".png", image)
                require(ok, "无法保存本机卡栏样本")
                with (folder/f"{index}.png").open("xb") as output:
                    output.write(png.tobytes())
            result["samples"] = len(samples)
        result[stage] = menu_quality(readings)
        return stable_menu(readings)

    try:
        frames = BoundFrames(client, session, child_session_id)
        with lock(channel.directory/"card_check.lock"):
            guard()
            first = channel.state(front=False)
            require(screen() == "world" and screen() == "world", "未确认大世界")
            last = channel.state(front=False)
            for state in (first, last):
                require(state.get("ok") is True and finite(state.get("heading"), state.get("m_per_px"))
                        and state["m_per_px"] > 0 and coordinate((state.get("x"), state.get("y"))),
                        "无法确认定位")
            require(first["region"] == last["region"] and first["m_per_px"] == last["m_per_px"]
                    and dist((first["x"], first["y"]), (last["x"], last["y"]))*first["m_per_px"] <= 1.5,
                    "位置不稳定")
            result = dict(requested=False, opened=False, confirmed=False, switched=False, restored=False, world=False)
            if sample_view:
                tilt(sample_view)
            try:
                press("g", "world")
                require(screen() == "menu", "未确认选卡界面")
                result["opened"] = True
                before = read_selection("before")
                result["confirmed"] = before is not None
                if before is not None:
                    result["quantities"] = sum(count is not None for count in before.counts)
                if switch is True and before is not None and before.can_probe(1):
                    press("2", "menu", before)
                    current = read_selection("after")
                    result["switched"] = (current is not None and current.can_probe(2)
                                          and current.wheel.cards == before.wheel.cards)
                    if result["switched"]:
                        press("1", "menu", current)
                        restored = read_selection("returning")
                        result["restored"] = (restored is not None and restored.can_probe(1)
                                              and restored.wheel == before.wheel)
            finally:
                if not sampling:
                    if result["requested"] and screen() == "menu":
                        press("esc", "menu")
                    result["world"] = screen() == "world"
            if sampling:
                # 遇到交易、更新或回执异常直接停止，不在 finally 中再发一次 G。
                require(screen() == "menu", "取样后卡栏状态已变化")
                press("g", "menu")
                result["world"] = screen() == "world"
                if sample_view and result["world"]:
                    tilt(-sample_view)
                    result["world"] = screen() == "world"
            return result
    except (KeyError, TypeError, OSError, json.JSONDecodeError) as error:
        raise Hold("现有控制通道或识别证据缺失") from error
    finally:
        client.close()


class _CheckedMenu:
    """开发机专用，绑定一次独占与原生窗口。任何不明确回执都结束本次操作。"""

    def __init__(self, frames, engine, channel, guard, sleep, stage):
        self.frames, self.engine, self.channel = frames, engine, channel
        self.guard, self.sleep, self.stage = guard, sleep, stage
        self.open_ocr = None
        self.state = "idle"
        self.card_step = None
        self.card_effect = None
        self.pans = 0
        self.pan_preview = False
        self._return_checked = False
        self.preview_title = None
        self.preview_stamp = 0.
        self.sent = False
        self.pending = False
        self.report = dict(opened=False, matched=False, selected=False, panel_verified=False,
                           requested=False, response=False, world=False, near=False, grounded=False,
                           executable=False, scanned=0)

    def text(self, image, level=.85):
        return "".join(text for text, confidence in self.labels(image) if level <= confidence <= 1.)

    def labels(self, image):
        return [label for _, label in self.engine.ocr(image, cls=False)[0] or ()]

    def dispatch(self, intent, frame, stamp, *, args=None, name="", fresh_check=None, failed_preview=None):
        from src.kibo import mesh_station as station
        from src.kibo.patrol_mesh.apc_flight import require
        from src.kibo.camera_agent import tap_seconds

        transitions = {"open_map": ("idle", "map"), "open_cards": ("idle", "cards"),
                       "exit_map": ("map", "closed"), "exit_cards": ("cards", "closed"),
                       "pan": ("map", "map"), "select": ("map", "panel"), "transfer": ("panel", "arriving")}
        transitions.update({action: ("cards", "cards") for action in station.CARD_ACTIONS})
        require(not self.pending and not self.sent and intent in transitions
                and (self.state == transitions[intent][0] or (intent == "exit_map" and self.state == "panel")),
                "重复或不允许的菜单动作")
        if self.pan_preview:
            require(intent in ("open_map", "pan", "exit_map") and self.state != "panel",
                    "预览只允许开图、一次平移和关图")
        if intent == "pan":
            require(self.pans < (1 if self.pan_preview else 10), "地图偏移超出核对范围")
        if intent == "transfer":
            require(self.report["panel_verified"] and self.report["selected"], "尚未两次确认站点")
        if intent in station.KEYS:
            op = "key"
            args = dict(key=station.KEYS[intent], duration=.065)
        elif intent in station.CARD_ACTIONS:
            require(self.card_step == intent and args is None, "没有本次左栏核对许可")
            op, args = "card_page", {}
        else:
            op = "drag" if intent == "pan" else "click"
        self.guard()
        check = station.proof(self.frames, frame, stamp, intent, name)
        if failed_preview is not None:
            require(self._return_checked and self.pan_preview and not self.pans and intent == "exit_map"
                    and self.preview_title == "冒险地图" and self.preview_stamp == stamp
                    and type(failed_preview) is dict and failed_preview.get("ok") is False
                    and "error" not in failed_preview and failed_preview.get("guard_phase") == "post_review"
                    and failed_preview.get("msg") == "冒险地图标题不完整"
                    and failed_preview.get("preview_review_v1") is True, "没有可独立核对的失败预览")
            check["preview_return_v1"] = failed_preview.get("id")
        if self.pan_preview and intent in ("open_map", "pan"):
            check["pan_preview_v1"] = True
            if intent == "pan":
                check["band_v1"] = station.preview_band(frame, args)
        station.validate(check, op, args, self.frames.clock())
        self.stage(intent)
        if fresh_check is not None:
            self.guard()
            sent = fresh_check()
        self.pending = True
        self.card_step = self.card_effect = None
        if intent == "transfer":
            self.sent = self.report["requested"] = True
        if fresh_check is None:
            sent = self.frames.wall()
        if self.pan_preview and intent == "pan":
            self.report.update(pan_attempted=True, pan_verified=False)
        reply = self.channel.send(op, front=False, child_guard=check, **args)
        if not (reply.get("ok") is True and reply.get("msg") == "完成" and reply.get("idle") is True
                and reply.get("helper_version") == VERSION and reply.get("child_guard_v1") is True
                and ("pan_preview_v1" not in check or reply.get("pan_preview_v1") is True)
                and ("preview_return_v1" not in check or reply.get("preview_return_v1") is True)
                and "error" not in reply):
            # 只报告预设类别，不转出 OCR 内容或原始错误。
            why = str(reply.get("msg", ""))
            code = next((label for phrase, label in (
                ("取帧超时（", "slow_frame"),
                ("时长", "timing"), ("按住途中", "timing"), ("时钟", "clock"),
                ("助手", "helper"), ("过期", "expired"), ("失效", "expired"), ("核验", "guard"),
                ("窗口", "window"), ("步行", "pose"), ("地图", "map"), ("传送", "panel"),
                ("交易", "blocked"), ("执行间", "changed"), ("文字", "ocr"), ("语言", "language"),
                ("世界", "world"), ("连接", "link")) if phrase in why), "uncertain")
            phase = reply.get("guard_phase")
            if phase in ("before", "input", "settle", "post_frame", "post_review"):
                self.stage("guard_"+phase)
            self.stage("hold_"+code)
            require(False, "动作回执未确认，禁止重试")
        if op == "key":
            tap_seconds(reply, .065)
        if op == "card_page":
            require(reply.get("card_page_v1") is True and reply.get("action") == intent
                    and reply.get("effect") in ("same", "down", "up", "forward", "backward"),
                    "左栏回执不明确，禁止重试")
            self.card_effect = reply["effect"]
        if intent in station.CARD_STEPS and reply.get("card_page_v1") is True:
            if (intent == "open_cards" or intent == "card_hover" and self.card_effect == "same"
                    or intent == "card_down" and self.card_effect == "down"):
                self.card_step = station.CARD_STEPS[intent]
        self.guard()
        self.pending = False
        self.state = transitions[intent][1]
        self.report.update(v6_idle=True)
        if intent == "pan":
            self.pans += 1
        if intent == "transfer":
            self.report["response"] = True
        return sent

    def standby(self, reader, terrain):
        from src.kibo.patrol_mesh.apc_observer import Evidence
        from src.kibo.patrol_mesh.apc_flight import require
        from math import dist

        self.stage("standby")
        deadline = self.frames.clock()+12.
        evidence = Evidence(terrain, self.frames.changed, marker=getattr(reader, "marker", None))
        while True:
            self.guard()
            item = reader.read()
            require(not item.special and self.frames.clock() <= deadline, "疑似特殊图标或采样超时")
            if evidence.add(item, self.frames.wall(), self.frames.clock()) and item.label == "步行提示":
                break
            self.sleep(.12)
        latest = item.fix
        require(all(dist(fix.xy, latest.xy)*terrain.scale <= 1.5 for fix, _, _ in evidence.stream.samples),
                "当前位置不稳定")
        summary = evidence.finish(self.frames.wall())
        require(latest.mounted is False and summary["signals"] == 0 and summary["label"] == "步行提示"
                and summary["votes"] >= 8 and summary["continuous_frames"] >= 12 and summary["duration"] >= 3.,
                "未取得连续的步行静止证据")
        return latest, summary

    def open(self, fix, reader, *, cards=False):
        from math import dist
        from src.kibo.mesh_station import world
        from src.kibo.patrol_mesh.apc_flight import coordinate, finite, require
        self.stage("world")
        require(reader.frames is self.frames and fix.valid is True and fix.mounted is False
                and type(fix.generation) is int and type(self.frames.generation) is int
                and 0 < fix.generation == self.frames.generation and 0 <= self.frames.wall()-fix.frame <= .65,
                "开菜单前定位已过期")
        if self.open_ocr is not None:
            import time
            start = self.frames.wall(), self.frames.clock(), time.perf_counter()
            self.guard()
        frame, stamp, fresh = reader.menu_frame()
        require(fresh.valid is True and type(fresh.generation) is int
                and fresh.generation == fix.generation and fresh.region == fix.region
                and fresh.mounted is None and fresh.scale == fix.scale and finite(fresh.scale)
                and fresh.scale > 0 and coordinate(fix.xy) and coordinate(fresh.xy)
                and dist(fresh.xy, fix.xy)*fix.scale <= 1.5
                and fix.frame <= fix.received < fresh.frame <= fresh.received
                and fresh.frame-fix.frame <= .65 and fresh.received-fresh.frame <= .15,
                "开菜单前位置或定位代次变化")
        fresh_check = None
        if self.open_ocr is None:
            world(frame, self.text(frame, .50), recognize=self.labels)
        else:
            fresh_check = self.open_ocr.check(frame, self.frames, fresh, stamp, start)
            require(callable(fresh_check), "开菜单前缺少同帧核对")
        wall = self.frames.wall()
        require(fresh.received <= wall <= fresh.frame+.65 and 0 <= self.frames.clock()-stamp <= .65,
                "开菜单前新定位已过期")
        self.dispatch("open_cards" if cards else "open_map", frame, stamp, fresh_check=fresh_check)
        self.sleep(.75 if cards else 1.4)

    def map_frame(self, *, details=False):
        from src.kibo import mesh_station as station
        from src.kibo.patrol_mesh.apc_flight import require

        self.guard()
        frame, _, stamp, _ = self.frames.read()
        h, w = frame.shape[:2]
        header = self.text(frame[:round(.085*h), :round(.29*w)], .70)
        world_button = self.text(frame[round(.88*h):, round(.84*w):], .70)
        require(station.header(header, "", world_button), "未识别冒险地图")
        require(station.panel(frame) == details, "地图详情面板状态变化")
        if self.pan_preview:
            from src.kibo.teleport import normalized_title
            from src.kibo.patrol_mesh.apc_flight import finite
            title = normalized_title(header)
            require(not details and title.startswith("冒险地图") and title.count("地图") == 1
                    and normalized_title(world_button) == "世界地图"
                    and self.preview_title in (None, title), "平移预览地图标题或切换按钮变化")
            require(finite(stamp) and stamp > self.preview_stamp, "平移预览画面未更新")
            self.preview_stamp, self.preview_title = stamp, title
        self.report["opened"] = True
        return frame, stamp

    def register(self, maps, gate, fix, *, preview):
        from math import dist
        from src.kibo.mesh_station import Placement, selection_area, stable_pair, verify_pan, verify_region
        from src.kibo.patrol_mesh.apc_flight import finite, require

        require(fix.region == gate.region and fix.region in maps, "地图与站点地区不符")
        if self.pan_preview:
            require(preview is True and self.state == "map" and self.pans == 0 and not self.pending,
                    "只允许在本次预览中核对一次平移")
        atlas = maps[fix.region]
        expected = fix.xy
        previous = None
        for _ in range(2 if self.pan_preview else 11):
            self.stage("register")
            frame, start = self.map_frame()
            first_frame = frame if self.pan_preview else None
            # 每次拖动后重新全尺度粗搜。第一张只作验证，不能携带旧帧发出动作。
            coarse = Placement.resolve(frame, atlas, expected)
            if previous is None or self.pan_preview:
                self.stage("compare_regions")
                verify_region(frame, maps, fix.region, coarse, self.guard)
                self.report["region_checked"] = True
            initial = coarse.refine(frame, atlas, expected, trace=self.stage)
            self.sleep(.20)
            self.stage("recheck")
            frame, stamp = self.map_frame()
            require(finite(stamp, start) and stamp > start, "配准帧时间未前进")
            following = Placement.resolve(frame, atlas, coarse.center, coarse)
            aligned = following.refine(frame, atlas, coarse.center, trace=self.stage)
            require(stable_pair(initial, aligned), "两帧配准比例或中心不一致")
            if previous is None:
                require(all(dist(align.center, expected)*align.scale <= 48 for align in (initial, aligned)),
                        "地图中心与当前位置不符")
            else:
                verify_pan(previous, expected, initial, aligned)
            if self.pan_preview:
                from src.kibo.mesh_station import preview_drag, preview_projection
                require(first_frame.shape == frame.shape and first_frame is not frame, "平移预览需要两张新帧")
                visible = preview_projection(initial, aligned, gate, frame.shape[1::-1], previous=previous)
                if previous is not None or visible:
                    self.report.update(matched=True, in_view=visible, pans=self.pans,
                                       pan_verified=previous is not None, pan_attempted=self.pans == 1)
                    return
                args, target = preview_drag(first_frame, frame, initial, aligned, gate, atlas=atlas)
                self.dispatch("pan", frame, stamp, args=args)
                previous, expected = aligned, target
                self.sleep(.85)
                continue
            intent, args, target = aligned.action(frame, gate)
            size = frame.shape[1::-1]
            first = initial.locate(gate, size)
            require(selection_area(*first) == (intent == "select"), "两帧配准选点范围不一致")
            if intent == "select":
                pixels = tuple((x-args[key])*n for x, key, n in zip(first, ("x", "y"), size))
                require(dist(pixels, (0., 0.)) <= 3., "两帧配准目标投影不一致")
            self.report.update(matched=True, in_view=intent == "select", pans=self.pans)
            if preview:
                return
            self.dispatch(intent, frame, stamp, args=args)
            if intent == "select":
                self.report["selected"] = True
                self.sleep(1.25)
                return
            previous, expected = aligned, target
            self.sleep(.85)
        require(False, "地图偏移过多")

    def confirm(self, gate):
        from src.kibo.mesh_station import free_panel
        from src.kibo.patrol_mesh.apc_flight import finite, require
        self.stage("verify_panel")
        last = 0.
        for _ in range(2):
            self.sleep(.2)
            frame, stamp = self.map_frame(details=True)
            require(finite(stamp) and stamp > last, "面板帧时间未前进")
            last = stamp
            h, w = frame.shape[:2]
            title = self.text(frame[round(.045*h):round(.08*h), round(.77*w):round(.97*w)], .90)
            button = self.text(frame[round(.89*h):round(.96*h), round(.78*w):round(.97*w)], .90)
            context = self.text(frame[round(.03*h):round(.99*h), round(.74*w):], .50)
            free_panel(gate.name, title, button, context)
        self.report["panel_verified"] = True
        return self.dispatch("transfer", frame, stamp, args=dict(x=.871, y=.926), name=gate.name)

    def close_menu(self, *, failed_preview=None):
        from src.kibo.mesh_station import allowed, cards_page, world
        from src.kibo.patrol_mesh.apc_flight import require
        require(not self.pending and not self.sent and not self._return_checked, "回执不明确，禁止额外输入")
        if failed_preview is not None:
            # 只能由独立复核后的新独占段显式提交。原 open() 失败时 pending 仍保持。
            self._return_checked = True
            require(self.pan_preview and self.state == "map" and not self.pans,
                    "不属于本次独立关图核对")
        if self.state in ("map", "panel"):
            frame, stamp = self.map_frame(details=self.state == "panel")
            require(allowed(self.text(frame, .50)), "地图出现限制提示，停用自动退出")
            if failed_preview is None:
                self.dispatch("exit_map", frame, stamp)
            else:
                self.dispatch("exit_map", frame, stamp, failed_preview=failed_preview)
        else:
            require(self.state == "cards", "没有已确认的菜单")
            frame, _, stamp, _ = self.frames.read()
            text = self.text(frame, .5)
            require(cards_page(text), "星结卡菜单未确认")
            self.dispatch("exit_cards", frame, stamp)
        self.sleep(1.)
        frame = self.frames.read()[0]
        world(frame, self.text(frame, .5), recognize=self.labels)
        self.report["world"] = True

    def cards(self, fix, reader):
        from src.kibo.card_menu import verify_menu, menu_quality, stable_menu
        self.open(fix, reader, cards=True)
        try:
            self.stage("verify_cards")
            readings = []
            for _ in range(3):
                self.guard()
                readings.append(verify_menu(self.frames.read()[0], self.engine.ocr))
            self.report["opened"] = True
            result = stable_menu(readings)
            quality = menu_quality(readings)
            self.report.update(quality=quality, consistent=result is not None and quality["same_counts"], consumed=0)
        finally:
            self.close_menu()
        return self.report

    def _card_group(self):
        from src.kibo.card_menu import verify_menu, menu_quality
        from src.kibo import card_pages
        from src.kibo.patrol_mesh.apc_flight import require

        self.stage("verify_cards")
        views, readings = [], []
        start = self.frames.clock()
        for _ in range(3):
            self.guard()
            frame = self.frames.read()[0]
            readings.append(verify_menu(frame, self.engine.ocr))
            views.append(card_pages.snapshot(frame))
            self.guard()
            require(start <= self.frames.clock() <= start+15., "左栏核对超时")
        self.report["quality"] = menu_quality(readings)
        return card_pages.page(views, readings)

    def _card_action(self, action, before):
        from src.kibo import card_pages, mesh_station
        from src.kibo.patrol_mesh.apc_flight import require

        self.guard()
        frame, _, stamp, _ = self.frames.read()
        require(mesh_station.cards_page(self.text(frame, .50)), "未确认唯一星结卡菜单")
        view = card_pages.snapshot(frame)
        require(all(card_pages.difference(old, view) == "same" for old in before.views),
                "核对期间左栏发生变化")
        self.dispatch(action, frame, stamp)
        after = self._card_group()
        effect = card_pages.compare(before, after)
        require(effect != "unknown" and effect == self.card_effect, "左栏前后核对不一致")
        return after, effect

    def card_pages(self, fix, reader):
        """仅供 PC 开发机独占核对。没有通用滚轮、点击或投卡动作。"""
        from src.kibo import card_pages
        from src.kibo.patrol_mesh.apc_flight import require

        self.open(fix, reader, cards=True)
        self.report.update(opened=True, consumed=0, scrolled=False, restored=False)
        first = self._card_group()
        self.report["page_capable"] = self.card_step == "card_hover"
        self.report["probe_ready"] = card_pages.can_probe(first)
        if self.report["page_capable"] and self.report["probe_ready"]:
            hovered, effect = self._card_action("card_hover", first)
            require(effect == "same" and card_pages.can_probe(hovered), "悬停后变化，禁止滚动")
            moved, effect = self._card_action("card_down", hovered)
            require(card_pages.compare(first, moved) == effect, "初始与滚动后画面不一致，禁止返回")
            self.report.update(scrolled=True, effect=effect)
            if effect == "down":
                require(card_pages.can_probe(moved, reverse=True), "滚动后未核实高亮及相邻行数量，禁止返回")
                restored, effect = self._card_action("card_back", moved)
                require(effect == "up" and card_pages.can_probe(restored)
                        and card_pages.compare(first, restored) == "same"
                        and card_pages.compare(hovered, restored) == "same", "未确认左栏恢复")
                self.report["restored"] = True
        # 只有完整回执和已知画面才能退出。异常路径不在 finally 中发送任何补救输入。
        self.close_menu()
        return self.report


def _station_start(folder, survey, area):
    from src.kibo import mesh_station, patrol
    from src.kibo.patrol_mesh.apc_flight import require

    terrain = survey.t
    region = terrain.region
    _, candidates, routes = patrol.pilots(folder, survey.catalog)
    legs = [leg for leg in candidates[region]["legs"] if leg["area"] == area]
    choices = [route for route in routes.values() if route.region == region and route.area == area]
    require(type(area) is int and area > 0 and len(legs) == len(choices) == 1, "本区无唯一示例短线")
    leg = legs[0]
    gate = mesh_station.station(survey.catalog, region, leg["entry"]["station"])
    require((gate.x, gate.y) == tuple(choices[0].points[0]), "入口与当前目录不一致")
    require(survey.station(gate)["static"] is True, "入口附近步行和起飞空间未通过")
    patrol.preflight(folder, choices, survey.cancel, lambda *args: None)
    tests = survey.offsets(gate, leg, radii=(0., 1.5, 4.))
    require(tests["wide_entry"] and [(row["passed"], row["total"]) for row in tests["offsets"]]
            == [(1, 1), (8, 8), (8, 8)], "站点周围原高度接近测试不完整")
    return gate


def check_mesh_station(project, *, mode="inspect", area=2, stopped=lambda: False, stage=lambda label: None,
                       three_view=False, dedicated=False):
    """开发机核验。preview 仅开关图，pan_preview 至多短拖一次，只有 transfer 可选站。"""
    import json
    from math import dist
    from pathlib import Path
    import time

    from apmap.bsm.locator import Matcher
    from apmap.bsm.mapdata import MapData, REGIONS
    from src.kibo import mesh_station, patrol, susu
    from src.kibo.patrol_mesh.apc_flight import require
    from src.kibo.patrol_mesh.apc_local import load, cached
    from src.kibo.patrol_mesh.apc_observer import BoundFrames, FrameLocator
    from src.kibo.patrol_mesh.apc_session import connected
    from src.tasks.AIControlTask import PAID, RISK, AUTO, DIR
    from tools.check_mesh_approach import Survey, landing_review
    from tools.kibo_ctl import Client, session_info

    from contextlib import ExitStack

    require(mode in ("inspect", "preview", "pan_preview", "cards", "card_pages", "transfer"), "未知现场模式")
    stationary_menu = mode in ("preview", "pan_preview", "cards", "card_pages")
    require(type(three_view) is bool and (not three_view or stationary_menu),
            "并行识字仅用于原地菜单")
    require(type(dedicated) is bool and (not dedicated or three_view), "分路识字需要原地三图核对")
    require(mode != "pan_preview" or dedicated, "平移预览需要独立三路识字")
    root = Path(project).resolve(strict=True)
    folder = patrol.DATA / "terrain_local" / patrol.VERSION
    channel = Client(root/"user_data"/"ai_control", timeout=5.)
    deadline = time.monotonic()+150.

    def cancelled():
        return stopped() or time.monotonic() >= deadline

    def guard():
        config = json.loads((root/"configs"/"AIControlTask.json").read_text("utf-8-sig"))
        device = json.loads((root/"configs"/"devices.json").read_text("utf-8-sig"))
        require(not cancelled() and config.get(RISK) is True and config.get(PAID) is False
                and config.get(AUTO) is True and config.get(DIR) == "user_data/ai_control"
                and device.get("capture") == device.get("interaction") == "ChildSession"
                and session_info(channel.directory) == initial, "控制授权或原生会话已变化")
        frames.guard()

    stage("acquire")
    with connected(root, cancelled) as (frames, engine):
        maps = {key: MapData(key) for key in REGIONS}
        matcher = Matcher(maps)
        menu = _CheckedMenu(frames, engine, channel, guard, time.sleep, stage)
        menu.pan_preview = mode == "pan_preview"
        # 仅原地开关菜单允许用完全未动的中心图形核实静止。传送和到达保持有向定位。
        locator = FrameLocator(frames, matcher, menu.text, stationary_menu=stationary_menu)
        region = locator.acquire()
        stage("terrain")
        catalog = susu.load()
        terrain = load(folder, region, catalog)
        if mode not in ("cards", "card_pages"):
            survey = Survey(terrain, cached(folder, region), catalog, cancelled)
            gate = _station_start(folder, survey, area)
        stage("exclusive")
        with channel.exclusive() as initial, ExitStack() as resources:
            guard()
            if three_view:
                from src.kibo.menu_ocr import MenuOCR
                menu.open_ocr = MenuOCR(engine, deadline=deadline, dedicated=dedicated)
                resources.callback(menu.open_ocr.close)
                guard()
                menu.open_ocr.warm(frames.window, deadline - time.monotonic())
                guard()
            require(locator.acquire() == region, "检查期间区域已变化")
            before, evidence = menu.standby(locator, terrain)
            menu.report.update(samples=evidence["continuous_frames"], votes=evidence["votes"])
            if mode == "cards":
                return menu.cards(before, locator)
            if mode == "card_pages":
                return menu.card_pages(before, locator)
            require(dist(before.xy, (gate.x, gate.y))*terrain.scale >= 25., "距离站点太近，无法可靠核对传送结果")
            menu.report["candidate"] = True
            if mode == "inspect":
                return menu.report
            menu.open(before, locator)
            try:
                menu.register(maps, gate, before, preview=mode in ("preview", "pan_preview"))
            finally:
                if menu.state == "map" and not menu.pending:
                    menu.close_menu()
            if mode in ("preview", "pan_preview"):
                return menu.report
            try:
                clicked = menu.confirm(gate)
            finally:
                if menu.state == "panel" and not menu.pending and not menu.sent:
                    menu.close_menu()
            stage("arriving")
            time.sleep(2.)
            # 传送后不用原来的定位锚点或旧代。始终绑定最初的原生窗口，不继承实际地面结论。
            guard()
            fresh = BoundFrames(frames.client, frames.session, frames.current, stopped=cancelled)
            require(fresh.window == frames.window and fresh.source == frames.source
                    and fresh.generation > frames.generation, "传送后窗口或代理已变化")
            reader = FrameLocator(fresh, matcher, menu.text)
            # 加载期间常见静态黑帧，先等大世界画面出现，随后才允许采样定位。
            end = time.monotonic()+32.
            from apmap.bsm.calibrate import detect_minimap
            while time.monotonic() < end:
                guard()
                frame = frames.client.frame()
                guard()
                if (frame is not None and frame.shape[1::-1] == frames.window[1:]
                        and detect_minimap(frame) is not None):
                    break
                time.sleep(.5)
            require(time.monotonic() < end and reader.acquire() == region, "传送后未取得同区定位")
            current, after = menu.standby(reader, terrain)
            offset = mesh_station.arrived(before, current, clicked, time.time(), gate, terrain.scale)
            menu.report.update(world=True, near=True, offset_m=round(offset, 2),
                               fresh_samples=after["continuous_frames"])
        stage("review")
        result = landing_review(survey, region, gate.sid, current.xy)
        menu.report.update(geometry=result["geometry_consistent"], footing=result["footing"]["static"])
        if result.get("route"):
            route = result["route"]
            menu.report.update(wide=route["wide_entry"], passes=[row["passed"] for row in route["offsets"]])
        return menu.report


class _WalkBinding:
    """只借用本进程已运行的原生通道，不拉起新助手，也不触碰主桌面。"""

    def __init__(self, root: Path, task: AIControlTask, frames: BoundFrames,
                 stopped: Callable[[], bool]) -> None:
        from src.kibo.patrol import require

        self.root, self.task, self.frames, self.stopped = root, task, frames, stopped
        self.directory = root / "user_data" / "ai_control"
        self.child = getattr(task, "_ai_child", None)
        self.connection = getattr(self.child, "sock", None)
        self.executor = getattr(task, "executor", None)
        self.token = getattr(task, "_ai_token", None)
        require(self.executor is not None and self.connection is not None and type(self.token) is str and self.token,
                "原生 AI 通道尚未就绪，请在 AI 接入中检查状态")
        self.session = (self.directory / "session.json").read_bytes()
        self.deadline = time.monotonic() + 150.
        self.guard()

    def idle(self) -> None:
        from src.kibo.camera_agent import VERSION
        from src.kibo.patrol import require

        info = self.child.call_bound(self.connection, "ping")
        require(type(info) is dict and info.get("ok") is True and "error" not in info
                and type(info.get("version")) is int and info["version"] == VERSION
                and type(info.get("session")) is int and info["session"] == self.frames.session
                and info.get("admin") is True and info.get("held") == []
                and info.get("window_guard_v1") is True and info.get("precise_timer_v1") is True
                and info.get("walk_guard_v1") is True and self.child.sock is self.connection,
                "输入助手仍在忙或未更新，请检查原生子会话")

    def guard(self) -> None:
        import json
        import os
        from ok import og
        from src.kibo.patrol import require
        from src.tasks.AIControlTask import AUTO, DIR, PAID, RISK

        task, executor, manager = self.task, self.executor, og.device_manager
        require(not self.stopped() and time.monotonic() < self.deadline, "试走已停止或超时")
        require(manager is not None and manager.executor is executor and manager.uses_child_session()
                and executor.current_task is task and task.executor is executor
                and not executor.exit_event.is_set() and not task.exit_is_set()
                and task.enabled and not getattr(task, "paused", False)
                and getattr(executor, "exclusive_owner", None) is None
                and not any(item is not task and item.enabled for item in executor.onetime_tasks)
                and getattr(task, "_game_lang", None) in (None, "zh-CN")
                and getattr(task, "_preview_binding", None) is None and getattr(task, "_guard_station", None) is None
                and getattr(task, "_card_grant", None) is None and not task.held
                and not task._child_readonly and task.allow_paid is False and auto_session_enabled(task)
                and task._ai_child is self.child and self.child.sock is self.connection
                and task._ai_token == self.token and task.directory == self.directory,
                "当前有其他任务，或子会话和授权已变化")
        folder = self.directory
        config = json.loads((self.root / "configs" / "AIControlTask.json").read_text("utf-8-sig"))
        device = json.loads((self.root / "configs" / "devices.json").read_text("utf-8-sig"))
        session = json.loads(self.session)
        require(config.get(RISK) is True and config.get(AUTO) is True and config.get(PAID) is False
                and config.get(DIR) == "user_data/ai_control"
                and device.get("interaction") == device.get("capture") == "ChildSession"
                and session.get("pid") == os.getpid() and session.get("token") == self.token
                and type(session.get("hwnd")) is int and session["hwnd"] == 0
                and session.get("child_guard_v1") is True and session.get("supports_ttl") is True
                and session.get("allow_paid") is False and (folder / "session.json").read_bytes() == self.session
                and not any((folder / name).exists() for name in ("cmd.json", "cmd.claim")),
                "通道有待处理操作或控制设置已变化")
        self.frames.guard()
        self.idle()
        require(not self.stopped() and time.monotonic() < self.deadline, "试走已停止或超时")


class _WalkControls:
    def __init__(self, binding: _WalkBinding, readings: Readings, progress: Callable[[str], None]) -> None:
        self.binding, self.readings, self.progress = binding, readings, progress
        self.finished = self.sent = False
        self.moves = 0

    def fix(self) -> tuple[float, float, float]:
        sample = self.readings.read()
        return sample.fix.xy[0], sample.fix.xy[1], sample.heading

    def _send(self, command: str, **values: object) -> bool:
        from src.kibo.camera_agent import tap_seconds
        from src.kibo.patrol import require

        port = self.binding
        require(not self.finished, "本段试走已结束")
        sample = self.readings.take()
        end = min(sample.expires, port.deadline)
        require(not port.stopped() and time.monotonic() < end, "动作发出前已停止或读屏过期")
        self.sent = True
        reply = port.child.call_bound(port.connection, command, **values, walk_v1=True,
                                      expected_window=list(port.frames.window), expires=end)
        require(type(reply) is dict and reply.get("ok") is True and "error" not in reply
                and reply.get("walk_guard_v1") is True, "试走回执不明确，禁止重试")
        if command == "tap":
            tap_seconds(reply, values["seconds"])
        port.guard()
        return True

    def hold(self, name: str, seconds: float) -> bool:
        from src.kibo.foot_walk import NUDGE_SECONDS, STEP_MAX, STEP_MIN
        from src.kibo.patrol import require

        require(type(name) is str and name in ("w", "s") and type(seconds) is float
                and (STEP_MIN <= seconds <= STEP_MAX or (name == "w" and seconds == NUDGE_SECONDS)),
                "试走步长或方向异常")
        if seconds == NUDGE_SECONDS:
            self.progress("正在核对角色朝向，随时可以停止")
        else:
            self.moves += 1
            phase = "去程" if name == "w" else "返程"
            self.progress(f"{phase} · 第 {self.moves} 步，正在核对位置")
        return self._send("tap", key=name, seconds=seconds)

    def turn(self, pixels: int) -> bool:
        from src.kibo.foot_walk import TURN_LIMIT_PX
        from src.kibo.patrol import require

        require(type(pixels) is int and 0 < abs(pixels) <= TURN_LIMIT_PX, "试走转向超出范围")
        return self._send("move_relative", dx=pixels, dy=0)

    def release(self) -> bool:
        if self.finished:
            return False
        self.finished = True
        port = self.binding
        if self.sent:
            reply = port.child.call_bound(port.connection, "release_all")
            if type(reply) is not dict or reply.get("ok") is not True or "error" in reply:
                return False
        port.idle()
        return True


def try_walk_segment(project: Path, folder: Path, field: FieldReport, targets: Targets, *,
                     stopped: Callable[[], bool], progress: Callable[[str], None]) -> str:
    """仅执行本次选中群落的第一小段往返。预览、进入观察区和实扫分别计量。"""
    from contextlib import closing
    from ok import og
    from apmap.bsm.locator import Matcher
    from apmap.bsm.mapdata import MapData, REGIONS
    from src.kibo import ai_control, foot_walk, walk_session
    from src.kibo.camera_agent import ChildInputError
    from src.kibo.patrol import DATA, VERSION, Hold, require
    from src.kibo.patrol_mesh.apc_observer import FrameLocator
    from src.kibo.patrol_mesh.apc_session import connected

    review = walk_session.consume(field, targets)
    require(callable(stopped) and callable(progress) and stopped() is False, "已取消试走")
    require(isinstance(project, (str, Path)) and isinstance(folder, Path)
            and Path(project).resolve(strict=True) == DATA.parent
            and folder.resolve(strict=True) == DATA / "terrain_local" / VERSION,
            "请从当前安装版的「奇波栖息地」页点「核对现场」")
    manager = og.device_manager
    executor = getattr(manager, "executor", None)
    task = executor.get_task_by_class_name("AIControlTask") if executor is not None else None
    require(task is not None and auto_session_enabled(task) and getattr(task, "_ai_child", None) is not None,
            "请在 AI 接入里检查原生子会话、AI 通道和风险确认")
    progress("正在核对当前群落、子会话和三维地图…")
    try:
        with ai_control.lock(ai_control.DEFAULT_DIR / "client.lock"), connected(DATA.parent, stopped) as (frames, engine):
            review.verify(frames)
            port = _WalkBinding(DATA.parent, task, frames, stopped)
            prepared = walk_session.prepare(review, folder, stopped)
            maps = {region: MapData(region) for region in REGIONS}
            port.guard()

            def recognize(image: np.ndarray) -> str:
                boxes = engine.ocr(image, cls=False)[0]
                return "".join(text for _, (text, score) in boxes if .85 <= score <= 1.)

            reader = FrameLocator(frames, Matcher(maps), recognize)
            with closing(walk_session.WalkOCR(engine, deadline=port.deadline, dedicated=True)) as ocr:
                ocr.warm(frames.window, port.deadline - time.monotonic())
                port.guard()
                require(reader.acquire(progress=progress) == review.point.region, "角色已不在当前地图")
                progress("请保持角色静止，正在连续核对步行状态…")
                anchor = walk_session.stationary(reader, prepared.terrain, port.guard)
                progress("正在复核去程、返程和延迟情况下的通行空间…")
                line = walk_session.paired_line(review, prepared, anchor.xy, stopped)
                review.verify(frames)
                port.guard()
                port.deadline = min(port.deadline, time.monotonic() + foot_walk.TOTAL_SECONDS)
                readings = walk_session.Readings(reader, ocr, anchor, port.guard)
                controls = _WalkControls(port, readings, progress)
                result = foot_walk.walk(line, anchor.xy, anchor.scale, controls, stopped=stopped,
                                        clock=time.monotonic, sleep=time.sleep)
                require(controls.finished, "试走未完成释放核对")
                if result.code != "done":
                    raise Hold(result.issue or "未确认试走结果")
                port.guard()
                return result.summary() + "。已确认首段往返，尚未扫描群落。"
    except BlockingIOError:
        raise Hold("已有其他程序正在使用 AI 通道，请等待结束再核对") from None
    except ChildInputError:
        raise Hold("助手连接或输入回执未确认，已停止，禁止重放") from None
    except (OSError, TimeoutError):
        raise Hold("子会话连接或本机文件不可用，请检查 AI 接入和三维资源") from None
