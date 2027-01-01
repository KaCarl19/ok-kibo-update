"""仅在玩家主动开启并确认风险后接收本地 AI 命令。"""
import json
import logging
import math
import os
import secrets
import time
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Condition, Event, Lock, RLock, Thread
from types import SimpleNamespace

import cv2
import numpy as np
from ok import BaseTask

from src.kibo import account, ai_control as protocol, camera_rate, kicked, server_trial, servers
from src.kibo.game_locale import LocaleOCR, canonical, observe, observe_boxes
from src.kibo.camera import FRAME_S, pieces, push_view
from src.kibo.camera_pitch import view_of
from src.kibo.run_recorder import keep_newest
from src.kibo.camera_agent import ChildInputAway, ChildInputError, ChildInputLost, OwnInput, his_keys, tap_seconds, VERSION

RISK = "我已了解键鼠模拟的封号风险"
SETTLE = 1.5                                # 按完一下看到付费的字，画面可能还没展开完：最多再看这么久（秒）
STILL_S = .5                                # 点之前最后看一眼的，从去要那张画面算起，过了这么久还没点下去就不点了
PAID = "允许操作氪金内容"
IDLE = "无命令自动结束(分钟)"
DIR = "通道目录"
AUTO = "程序打开时自动打开 AI 通道"
ASK_S = 5.                                  # AI 通道隔几秒问一次开着的是哪个服
HUNT_SHUTS = "map", "world_map", "teleport", "difficulty", "menu"          # 外服反复打奇波，软件许按 Esc 关掉的几页（scenes 的编号）：认它们靠的字都人工核过。别的页面请他自己关
logger = logging.getLogger(__name__)


def _map_frame_ms(mark, started, binding):
    """仅计开图的首个读帧请求。总耗时包含取帧及两端核验，分项不能与总数相加。"""
    finished = time.perf_counter()
    timing = getattr(binding, "timing_ms", None)
    if (type(timing) is not tuple or len(timing) != 2
            or not all(type(n) is int and 0 <= n <= 60_000 for n in timing)
            or not 0 <= mark <= started <= finished or finished-mark > 60.):
        return None
    waited, total = round((started-mark)*1000), round((finished-started)*1000)
    # 每个分项分别四舍五入。缺失或矛盾的读数不要写进回执。
    if sum(timing) <= total+2:
        return waited, total, *timing
    return None


def own_input(task) -> OwnInput:
    """游戏开在用户自己的桌面上时，快手用的输入口。只在这里造。不该造的抛 Halted，写着为什么。"""
    from src.kibo import map_service, pc_look, tested
    from src.kibo.channel.work import Halted
    try:
        back = map_service.uses_child_session()
    except Exception:                           # 问不出来的当该走后台：绝不能错按到他正用着的桌面上
        back = True
    if back:
        raise Halted("后台桌面里的输入助手没连上，没有动手。请到「后台桌面」页看一眼，再试一次。")
    if task.config.get(RISK) is not True:
        raise Halted(f"请先勾选「{RISK}」，再试一次。")
    window = getattr(task, "hwnd", None)
    if not getattr(window, "hwnd", 0):
        raise Halted("没有找到游戏窗口，没有动手。请先打开游戏，进到大世界，再试一次。")
    try:
        higher = pc_look.higher(window) is True
    except Exception:                           # 问不出来的放行：真按不进去，画面不会动，外面看得出来
        higher = False
    if higher:
        raise Halted(tested.STOPS["p.admin"])

    def may():
        """还许不许按着：任务开着、没暂停、整个软件没暂停、风险没取消。看守的那条线每一拍都问。"""
        return (bool(task.enabled) and getattr(task, "paused", False) is not True and task.config.get(RISK) is True
                and getattr(getattr(task, "executor", None), "paused", False) is not True)
    return OwnInput(window.hwnd, may)


def _met(lang):
    """记下在画面上认出的是哪个服，和它是哪个程序。"""
    from src.kibo import game_version
    try:
        from ok import og
        window = getattr(og.device_manager, "hwnd_window", None)
        exe = getattr(window, "exe_full_path", None) or og.device_manager.config.get("pc_full_path") or ""
    except Exception:
        exe = ""
    game_version.met(lang, exe if isinstance(exe, str) else "")


def know_server(task, proof):
    """开着的游戏是哪个服（game_launcher.running），写在任务上。确凿是外服的，马上照它读字、记下来，不等画面。
    和上次问的不是一个服：游戏换过了，以前在画面上认出来的都不算，从头认。"""
    before = vars(task).get("_server_proof")
    if proof is None or before == proof:
        return
    if before is not None and before.lang != proof.lang:
        vars(task).pop("_server_votes", None)
        task._game_lang = task._screen_lang = None
        if vars(task).get("_met_home"):                # 换走又换回国服的，再记一次「玩的是国服」
            task._met_home = False
    task._server_proof = proof
    if proof.lang == servers.KO or proof.sure and proof.lang in servers.MADE:
        observe(task, [])
        use_digits(_digit_lang(task))
        _met(proof.lang)


def _digit_lang(task):
    """读数字用哪个服的样板：文件确凿的听文件。他在设置里选错了服，字照他选的读，数字不能跟着错：国服的样板会把日服的 3 读成 8。"""
    proof = vars(task).get("_server_proof")
    return proof.lang if proof and proof.sure else vars(task).get("_game_lang")


_digits = servers.CN


def use_digits(lang):
    """三种读数换成这个服的数字样板。整个软件一份，跑完换回 rest_digits 说的那个。没认出是哪个服的照国服。"""
    global _digits
    if (lang := lang or servers.CN) != _digits:
        from src.kibo import nest_gauge, screen_marker, speed_gauge
        for gauge in (speed_gauge, nest_gauge, screen_marker):
            gauge.use_server(lang)
        _digits = lang


def rest_digits(opened=True):
    """没有任务在认字的时候用哪个服的数字样板：地图、「帮我盯着」一直在读离多远。照开着的游戏的文件；没开、认不出的，照上回玩的。"""
    from ok import og
    from src.kibo import game_launcher, game_version
    if getattr(getattr(og, "executor", None), "current_task", None) is None:
        proof = game_launcher.here() if opened else None
        use_digits(proof.lang if proof else game_version.server())


def _lang_refusal(task):
    if getattr(task, "_game_lang", None) is None:
        return "还没从画面认出是不是国服，暂时 AI 操控只读"
    return "你玩的是外服，这一样软件还不会做"


def _map_context(frame, boxes, engine, deadline):
    """只描述已拒绝的原图。固定区域的识字不能补入正式文字框或产生操作凭据。"""
    from apmap.bsm.calibrate import detect_minimap
    from src.kibo.game_launcher import world_text
    from src.kibo.teleport import normalized_title

    def names(roi):
        if not time.monotonic() + .25 < deadline:
            raise ValueError("诊断时间不足")
        result = engine.ocr(roi, cls=False)[0]
        return normalized_title("".join(word for _, (word, score) in result or ()
                                        if type(word) is str and type(score) is not bool and .85 <= score <= 1.))

    h, w = frame.shape[:2]
    left = names(frame[:round(.085*h), :round(.29*w)])
    right = names(frame[round(.88*h):, round(.84*w):])
    return dict(corner_title="冒险地图" in left, corner_switch=right == "世界地图",
                minimap=detect_minimap(frame) is not None, hud=bool(world_text([b.name for b in boxes])))


class AIControlMixin(LocaleOCR):
    """AI 命令处理；AIControlTask 单独运行，自动跑图任务也可在等待间隙顺带处理。"""

    _met_home = None        # 开始一趟时设成 False：认出是国服就记一次，上回的外服、认岔的都改回来
    _child_readonly = False
    _ai_child = None  # Claude 2026-12-08：子会话模式下 AI 通道的键鼠走子会话输入助手（只限游戏窗口内）

    def fix_texts(self, detected_boxes):
        result = super().fix_texts(detected_boxes)
        lang = getattr(self, "_game_lang", None)
        if self._met_home is False and lang == "zh-CN" and server_trial.real(self) == lang:           # 他强制按国服跑的外服，不算玩的是国服
            self._met_home = True
            _met("zh-CN")
        use_digits(_digit_lang(self))
        return result

    def _may_act(self):
        """这会儿许不许按：空串能按，不然是为什么。国服照旧。外服只有正借着手做一件放开了的事（_lent_hands），几样都对得上才许；
        外面的 AI、作业没有这件事，在外服只看不动。每按一下以前都问。"""
        lang, job = server_trial.real(self), vars(self).get("_job")          # 他强制按别的服跑的，也照游戏文件是哪个服
        if lang == "zh-CN":
            return _lang_refusal(self) if server_trial.foreign(self) else ""         # 文件像外服的，不确凿也不按：国服自己的文件不会这么说
        if lang not in servers.MADE or not job:
            return _lang_refusal(self)
        return server_trial.why(self, job)

    def _ask_server(self):
        """AI 通道开着的时候，隔几秒问一次开着的是哪个服：画面上看不出韩服，他也可能关掉换了一个服。只有通道自己问，跑图开跑时问过。"""
        if (asked := vars(self).get("_server_asked")) is not None and time.monotonic() - asked >= ASK_S:
            from src.kibo.game_launcher import here
            self._server_asked = time.monotonic()
            know_server(self, here())

    def _foreign_check(self, op, a, boxes, frame):
        """外服按下去以前看整屏：只许按 F 和 Esc，要按的那一行得整块认得，还不能有要花钱的字。不行就抛。
        反复打奇波的返回按以前是哪一屏，按完再看的时候要用（_after_foreign）。"""
        if vars(self).get("_job") == servers.HUNT:
            return self._hunt_check(op, a, boxes, frame)
        want, at = vars(self).get("_want") or ((), None)
        if op != "key" or a["key"] not in ("f", "esc") or not want or a["key"] == "f" and at is None:
            raise ValueError("外服只替你按捡东西的那一下，别的都不按")
        why = protocol.foreign_stop(boxes, frame.shape[1::-1], server_trial.paid_in(self), want=want, at=at)
        if why == protocol.PAYING:
            self._paying(boxes, frame)
        if why:
            self._stopped_by = frame
            raise ValueError(why)

    def _hunt_check(self, op, a, boxes, frame):
        """外服反复打奇波，调世界等级、关页面的那几下，按下去以前看整屏。只许三样：大世界里按地图键；认得的那几页上按 Esc；
        点大地图上的等级按钮、等级面板上的四个小球和「启用该难度」，都只点那几个定好的地方。别的键、别的地方、认不出的画面，一律不发。有要花钱的字，整趟停。
        返回按以前是哪一屏。"""
        from src.kibo.channel import pages, scenes, tier
        (w, h), lang = frame.shape[1::-1], server_trial.real(self)
        look = look_at(self, frame, boxes)
        scene = pages.recognise(look).scene
        spots = {"map": (tier.BUTTON,), "difficulty": (tier.ENABLE, *((x, tier.SEAT_Y) for x in tier.SEATS.values()))}.get(scene, ())
        spot = next((spot for spot in spots if op == "click" and a.get("key", "left") == "left" and not a.get("alt") and math.dist((a["x"] / w, a["y"] / h), spot) < .01), None)
        # 「启用该难度」要整块认得，而且点的就是那一块
        want, at = (("启用该难度",), spot) if spot == tier.ENABLE else ((), None)
        why = protocol.foreign_stop(self._hunt_rows(boxes, frame, scene in scenes.WORLD), (w, h), server_trial.paid_in(self), want=want, at=at)
        # 别的几处，画面上得认得出一档的名字。和调等级的（tier）同一个认法，认错一个字也行：那边认得、这里不认的话，调低了就再也调不回去
        if not why and spot and spot != tier.ENABLE and not pages.tier(look, scenes.TIER_ZONE if scene == "map" else tier.NAME_ZONE):
            why = "没认出世界等级写的是哪一档，先不动手"
        if why:
            if why == protocol.PAYING:
                self._paying(boxes, frame)
            self._stopped_by = frame
            raise ValueError(why)
        keys = {scenes.KEYS["map"][0]: (*scenes.WORLD, "battle"), scenes.KEYS["back"][0]: HUNT_SHUTS}
        if lang not in servers.HUNTED or not spot and not (op == "key" and scene in keys.get(a["key"], ())):
            self._stopped_by = frame
            raise ValueError("外服反复打奇波，只替你开关大地图、换世界等级，这一下不在里面")
        return scene

    @staticmethod
    def _hunt_rows(boxes, frame, world):
        """外服反复打奇波，查要花钱的字看哪几块：认准了人在大世界的（world），或者战斗界面还在的，不看左边任务那一栏，那里写什么都有（国服也不看）；别的时候整屏都看。
        骑着坐骑没有战斗界面。那时候也看那一栏的话，任务里写着「購買」的人按不开大地图，调低了的世界等级就调不回去。"""
        from src.kibo.battle import hud
        return _Quick._beside_the_tasks(boxes, frame) if world or hud.fighting_ui(frame) else boxes

    def _hunt_paid(self, boxes, frame, before):
        """反复打奇波按完以后，这一眼有没有要花钱的字：没有是空串，有是 "sure"。before 是按以前认成的哪一屏。
        "fading" 是说不准的，再看几眼：刚关掉大地图，任务那一栏先画出来，别的还没有；主菜单刚关掉还没消失、或者 Esc 多按了一下正冒出来的，只看得到「商城」「觀測」「遊記」这几个入口。别的字一冒出来就是 "sure"。"""
        from src.kibo.channel import pages, scenes
        paid = lambda rows, **more: protocol.foreign_paid(rows, frame.shape[1::-1], server_trial.paid_in(self), **more)
        if not paid(boxes):
            return ""
        scene = pages.recognise(look_at(self, frame, boxes)).scene
        if not paid(self._hunt_rows(boxes, frame, scene in (*scenes.WORLD, "battle")), near_entry=scene == "menu"):          # 认准了是主菜单的，入口上的字和按以前一样放过
            return ""
        return "sure" if paid(_Quick._beside_the_tasks(boxes, frame), near_entry=before in HUNT_SHUTS) else "fading"

    def _paying(self, boxes, frame):
        """外服看到要花钱的字：松手，抛 Paying，由外面停整趟。"""
        self._stopped_by, self.cache = frame, None
        self._log_paid(boxes, frame)
        self._release_all()
        raise protocol.Paying(f"{protocol.PAYING}，已经停手，请你自己看一眼")

    def _after_foreign(self, before=None):
        """外服按完再看两眼整屏，返回画面上的字。before 是按以前认成的哪一屏，反复打奇波才有。"""
        time.sleep(.15)
        frame, until, looks, boxes, fading = self._frame(), time.monotonic() + SETTLE, 0, (), 0          # fading：说不准的看过几张。慢电脑认一张就过了时限，至少看两张
        hunting = vars(self).get("_job") == servers.HUNT
        while True:
            boxes = self._boxes(frame, fresh=True)
            if paid := self._hunt_paid(boxes, frame, before) if hunting else protocol.foreign_paid(boxes, frame.shape[1::-1], server_trial.paid_in(self)):
                if paid != "fading" or fading and time.monotonic() >= until:          # 说不准的才再看几眼，别的当场停
                    self._paying(boxes, frame)
            else:
                looks += bool(boxes)
                if looks > 1 or not self.enabled or self.exit_is_set() or time.monotonic() >= until:
                    return boxes
            time.sleep(.1)
            newer = self._new_frame(.3)
            fading += bool(paid) and newer is not None
            frame = frame if newer is None else newer

    def _yield_control(self):
        """独立通道在耗时的取帧或识别期间也可能被要求让出。"""
        if not isinstance(self, AIControlTask):
            return False
        executor = getattr(self, "executor", None)
        return (getattr(executor, "exclusive_owner", None) is not None
                or any(t is not self and t.enabled for t in tuple(getattr(executor, "onetime_tasks", ()))))

    def _check_owner(self):
        if (not self.enabled or self.exit_is_set() or self._yield_control()
                or self.config.get(RISK) is not True):
            raise ValueError("任务已停止、授权已撤销或通道正在让出，禁止重试")

    def _new_reader(self, shared):
        # 同一官方代理的独立只读连接，避免与框架持续取帧共用客户端锁。
        from ok.child_session.client import AgentClient
        from src.kibo.map_service import _child_project_dir

        # Use the logical project spelling that owns the active registration.
        # Resolving a junction here can silently select another checkout agent.
        root = Path(_child_project_dir()).absolute()
        if Path(shared.project_dir).absolute() != root:
            raise ValueError("原生取帧路径已变化")
        return AgentClient(str(root))

    def _action_labels(self, image):
        return [(b.name, getattr(b, "confidence", None)) for b in self.ocr(frame=image, threshold=.5)]

    def _guard_child(self, proof, *, before):
        """严格模式仅绑定现有、空闲的原生子会话。绝不在请求中启动或切换助手。"""
        from ok import og
        from ok.child_session import win_api
        from src.kibo.patrol_mesh.apc_observer import BoundFrames
        from src.kibo.patrol_mesh.apc_flight import finite, require

        manager = og.device_manager
        session = proof["session"]
        executor = getattr(self, "executor", None)
        current = getattr(executor, "current_task", None)
        require(self._ai_child is not None and not self._child_readonly and not self.allow_paid
                and self.config.get(RISK) is True and self.config.get(PAID) is False
                and self.enabled and not self.exit_is_set() and not self.held
                and (current is None or current is self) and getattr(executor, "exclusive_owner", None) is None
                and not any(t is not self and t.enabled for t in getattr(executor, "onetime_tasks", ()))
                and manager is not None and manager.uses_child_session() and session != win_api.current_session_id()
                and win_api.child_session_id() == session, "子会话占用、授权或状态变化")
        shared = manager.child_session_client()
        if before:
            self._guard_shared = shared
            self._guard_reader = self._new_reader(shared)
            self._guard_frames = BoundFrames(self._guard_reader, session, win_api.child_session_id)
        bound = self._guard_frames
        require(shared is self._guard_shared and bound.session == session, "原生取帧连接已变化")
        require(tuple(proof["source"]) == bound.source and tuple(proof["window"]) == bound.window,
                "原生游戏窗口或会话已变化")
        connection = self._ai_child.sock
        require(connection is not None, "输入助手未连接")
        if before:
            self._guard_connection = connection
        status = self._ai_child.call("ping")
        require(status.get("ok") is True and status.get("session") == session and status.get("admin") is True
                and status.get("version") == VERSION and status.get("held") == []
                and status.get("window_guard_v1") is True and status.get("precise_timer_v1") is True
                and self._ai_child.sock is connection is self._guard_connection, "输入助手非原连接或仍在忙")
        if before:
            self._guard_page_capable = status.get("card_page_v1") is True
        if proof["intent"] in ("card_hover", "card_down", "card_back"):
            require(self._guard_page_capable and status.get("card_page_v1") is True, "助手不支持左栏核对")
        bound.guard()
        # 单张取帧的 150ms 约束不能覆盖等待、OCR 或两帧之间的跳钟。
        now = time.perf_counter(), time.time(), time.monotonic()
        if before:
            require(finite(*now), "子会话时钟异常")
            self._guard_origin = self._guard_last = now
        else:
            for start in (self._guard_origin, self._guard_last):
                spans = tuple(a-b for a,b in zip(now,start))
                require(finite(*spans) and min(spans) >= 0 and max(spans)-min(spans) <= .025,
                        "核验时钟跳变或倒退")
            self._guard_last = now
        return bound

    def _before_card(self, proof, frame, sampled):
        from src.kibo import card_pages
        from src.kibo.patrol_mesh.apc_flight import require

        intent = proof["intent"]
        grant, self._card_grant = self._card_grant, None
        binding = proof["session"], tuple(proof["source"]), tuple(proof["window"])
        require(grant is not None and grant[0] == intent and grant[1] == binding
                and grant[2] is self._guard_connection and grant[3] < proof["stamp"] <= sampled <= grant[3]+24.,
                "未确认本次左栏核对步骤或已过期")
        before = card_pages.snapshot(frame)
        if intent == "card_hover":
            require(before.selected < 5, "已在末行，停止滚动")
        else:
            require(all(card_pages.difference(old, before) == "same" for old in grant[4]),
                    "左栏画面与上次核对不一致")
        self._card_before = before
        self._card_origin = grant[5] or before
        self._card_expires = min(proof["stamp"]+2., sampled+1., self._ai_deadline, grant[3]+24.)

    def _after_card(self, proof, receipt, stamp):
        from src.kibo import card_pages, mesh_station
        from src.kibo.patrol_mesh.apc_flight import require

        intent = proof["intent"]
        if intent != "open_cards" and intent not in mesh_station.CARD_ACTIONS:
            return
        if not self._guard_page_capable:
            return
        receipt["card_page_v1"] = True
        views = ()
        origin = None
        if intent in mesh_station.CARD_ACTIONS:
            views = tuple(self._card_after)
            origin = self._card_origin
            require(len(views) == 2 and card_pages.difference(*views) == "same",
                    "滚动后左栏未稳定")
            changes = {card_pages.difference(self._card_before, v) for v in views}
            require(len(changes) == 1 and "unknown" not in changes, "滚动结果不明确")
            effect = changes.pop()
            receipt["effect"] = effect
            if intent == "card_hover":
                require(effect == "same", "悬停改变了左栏，禁止滚动")
            elif intent == "card_back":
                require(effect == "up" and all(card_pages.difference(origin, v) == "same" for v in views),
                        "未确认左栏已恢复")
                return
            elif effect != "down":
                return
        binding = proof["session"], tuple(proof["source"]), tuple(proof["window"])
        self._card_grant = (mesh_station.CARD_STEPS[intent], binding, self._guard_connection, stamp, views, origin)

    def _preview_identity(self, proof):
        return proof["session"], tuple(proof["source"]), tuple(proof["window"])

    def _return_sample(self, proof, frame, boxes, stamp, original=None):
        from src.kibo.mesh_station import return_observation
        from src.kibo.patrol_mesh.apc_flight import require

        def read(image):
            require(stamp <= time.monotonic() < min(stamp+1., self._ai_deadline), "关图识字已超时")
            return self.ocr(frame=image, threshold=.5)

        result = return_observation(frame, boxes, read, original)
        self._guard_child(proof, before=False)
        now = time.monotonic()
        require(self._game_lang == "zh-CN" and stamp <= now <= stamp+1. and now < self._ai_deadline,
                "关图识字语言或时限不符")
        return result

    def _verify_return(self, proof, frame, boxes, sampled):
        from src.kibo import mesh_station
        from src.kibo.patrol_mesh.apc_flight import finite, require

        # 每次认领命令已经消费上次的核对机会，任何失败都不重新登记。
        prior = vars(self).pop("_claimed_return", None)
        require(prior is not None and self._preview_page is None and self._preview_grant is None
                and prior[0] == proof["preview_return_v1"], "没有该次失败预览的独立核对")
        _, clocks, original = prior

        def check_time():
            now = time.perf_counter(), time.time(), time.monotonic()
            spans = tuple(a-b for a, b in zip(now, clocks, strict=True))
            require(finite(*spans) and 0 < min(spans) <= max(spans) <= 600.
                    and max(spans)-min(spans) <= .025 and clocks[2] < proof["stamp"] <= sampled,
                    "独立关图计时或证据失效")

        check_time()
        first = self._return_sample(proof, frame, boxes, sampled, original)
        time.sleep(.10)
        self._guard_child(proof, before=False)
        check_time()
        mesh_station.validate(proof, "key", {"key": "esc", "duration": .065}, time.monotonic())
        require(time.monotonic() < self._ai_deadline, "独立关图已过期")
        frame, _, stamp, _ = self._guard_frames.read()
        require(stamp > sampled, "关图复核时钟未前进")
        boxes = self._boxes(frame, fresh=True)
        mesh_station.check_screen(proof, frame, boxes)
        second = self._return_sample(proof, frame, boxes, stamp, original)
        require(first.frame_id != second.frame_id and first.title_bounds == second.title_bounds,
                "独立关图画面重复或标题位置变化")
        check_time()
        return stamp

    def _before_preview(self, proof, frame, boxes, arguments, sampled):
        from src.kibo import mesh_station
        from src.kibo.patrol_mesh.apc_flight import require

        if proof["intent"] == "open_map":
            require(not self._preview_used and self._preview_binding is None, "本次平移预览已使用")
            return sampled
        active = self._preview_binding
        require(active is not None and active[0] == self._preview_identity(proof)
                and active[1] is self._guard_shared and active[2] is self._guard_connection,
                "平移预览绑定变化或未开图")
        if "preview_return_v1" in proof:
            return self._verify_return(proof, frame, boxes, sampled)
        require(self._preview_page is not None, "预览未确认，不能使用常规操作")
        mesh_station.check_opened("open_map", frame, boxes)
        page = mesh_station.map_page_signature(frame, boxes)
        require(page[1] and page == self._preview_page, "平移预览标题、按钮或楼层提示变化")
        if proof["intent"] == "pan":
            opened = self._preview_grant
            require(opened is not None and opened < proof["stamp"] <= sampled <= opened+20.,
                    "平移证据已失效或非本次开图")
            signature = mesh_station.preview_band(frame, arguments)
            require(secrets.compare_digest(signature, proof["band_v1"]), "服务端平移带画面变化")
        return sampled

    def _consume_proof(self, proof):
        # 在发送前消费，断线、后续 OCR 失败或换客户端都不能重新确认。
        from src.kibo.patrol_mesh.apc_flight import require
        stamp = proof["stamp"]
        require(stamp > self._guard_stamp, "本帧证据已使用或已过期")
        intent = proof["intent"]
        binding = proof["session"], tuple(proof["source"]), tuple(proof["window"])
        if proof.get("pan_preview_v1"):
            if intent == "open_map":
                require(not self._preview_used, "本次平移预览已使用")
                self._preview_used = True
                self._preview_binding = (binding, self._guard_shared, self._guard_connection)
            else:
                opened, self._preview_grant = self._preview_grant, None
                require(opened is not None and opened < stamp <= time.monotonic() <= opened+20.,
                        "平移许可已过期或已消费")
        if intent == "transfer":
            require(self._guard_station == binding, "没有本次站点选择或确认已消费")
        self._guard_station = None
        self._guard_stamp = stamp

    def _post_frame(self, proof, original):
        """只等界面呈现。计时从助手松键回执后开始，期间不采旧帧、不再发按键。"""
        from src.kibo.mesh_station import WORLD
        from src.kibo.patrol_mesh.apc_flight import finite, require

        self._guard_phase = "settle"
        if proof["intent"] in WORLD or proof["intent"] in ("exit_map", "exit_cards", "card_hover", "card_down", "card_back"):
            mark = time.perf_counter()
            start, wall = time.monotonic(), time.time()
            # 开图后曾在过渡期读帧超时，只推迟首次采样，严禁丢弃慢帧后再取。
            settle = 1.12 if proof["intent"] in ("open_map", "exit_map") else .60
            last = -1.
            for _ in range(14 if settle > .60 else 8):
                self._guard_child(proof, before=False)
                now = time.monotonic()
                elapsed = time.perf_counter()-mark
                spans = (elapsed, now-start, time.time()-wall)
                require(finite(*spans) and elapsed > last and min(spans) >= 0
                        and max(spans)-min(spans) <= .025, "菜单过渡时钟变化")
                require(now < self._ai_deadline and elapsed <= 1.2, "菜单等待已过期")
                if elapsed >= settle:
                    break
                last = elapsed
                time.sleep(min(.10, settle-elapsed))
            else:
                raise ValueError("菜单等待时钟停滞")
            # 沿用按键前绑定的取帧器，以便同时拒绝重复的世界画面。
            binding = original
        else:
            time.sleep(.15)
            self._guard_child(proof, before=False)
            binding = original
        require(time.monotonic() < self._ai_deadline, "操作后命令已过期")
        self._guard_phase = "post_frame"
        try:
            started = time.perf_counter() if proof["intent"] == "open_map" else None
        except Exception:
            started = None
        try:
            frame, _, stamp, _ = binding.read()
        finally:
            # 即使计时失败也须保留原异常，不能补取下一张。
            if started is not None:
                try:
                    self._guard_map_ms = _map_frame_ms(mark, started, binding)
                except Exception:
                    pass
        self._guard_phase = "post_review"
        return frame, stamp

    def _review_menu(self, proof, binding):
        """只读取不同新帧。任一检查失败都不能用后一个样本覆盖。"""
        from src.kibo import mesh_station
        intent = proof["intent"]
        preview = proof.get("pan_preview_v1") is True
        count = 2 if preview or intent in mesh_station.KEYS or intent in mesh_station.CARD_ACTIONS else 1
        self._card_after = []
        previous = None
        for index in range(count):
            if index == 0:
                frame, stamp = self._post_frame(proof, binding)
            else:
                time.sleep(.1)
                self._guard_child(proof, before=False)
                if time.monotonic() >= self._ai_deadline:
                    raise ValueError("操作后命令已过期")
                self._guard_phase = "post_frame"
                frame, _, stamp, _ = binding.read()
                self._guard_phase = "post_review"
                if stamp <= previous:
                    raise ValueError("菜单复核时钟未前进")
            if not index and count == 2:
                self._guard_first_ms = getattr(binding, "timing_ms", None)
            else:
                vars(self).pop("_guard_first_ms", None)
            boxes = self._boxes(frame, fresh=True)
            if not boxes or protocol.paid_screen(boxes):
                raise ValueError("操作后文字缺失或交易提示，已停止")
            if intent in mesh_station.WORLD or preview:
                opened = "open_map" if preview else intent
                try:
                    mesh_station.check_opened(opened, frame, boxes, review_index=index+1)
                except mesh_station.Hold as error:
                    if (intent == "open_map" and str(error) == "开图后未确认冒险地图首页"
                            and vars(error).get("map_page_v1") is not None):
                        try:
                            if time.monotonic() + .6 < self._ai_deadline:
                                engine = self.executor.ocr_lib("default")
                                error.map_context_v1 = _map_context(frame, boxes, engine, self._ai_deadline)
                        except Exception:
                            pass  # 严禁诊断替换正式失败或触发第二次采样。
                    raise
                if opened == "open_map":
                    try:
                        page = mesh_station.map_page_signature(frame, boxes, review_index=index+1)
                    except mesh_station.Hold as error:
                        if (preview and intent == "open_map" and not index
                                and str(error) == "冒险地图标题不完整"):
                            try:
                                sample = self._return_sample(proof, frame, boxes, stamp)
                                error.return_review = (self._guard_last, sample)
                            except Exception:
                                pass  # 不改变首次拒绝，也不追加取帧或操作。
                        raise
                    if index and page != map_page:
                        raise ValueError("两张地图的标题或页面不一致")
                    if preview and (not page[1] or (intent == "pan" and page != self._preview_page)):
                        raise ValueError("平移复核未确认原地图页及切换按钮")
                    map_page = page
            elif intent in mesh_station.CARD_ACTIONS:
                from src.kibo import card_pages
                mesh_station.check_opened("open_cards", frame, boxes)
                self._card_after.append(card_pages.snapshot(frame))
            elif intent in ("exit_map", "exit_cards"):
                mesh_station.world(frame, "".join(b.name for b in boxes), recognize=self._action_labels)
            self._guard_child(proof, before=False)
            now = time.monotonic()
            if not (stamp <= now <= stamp+1. and now < self._ai_deadline):
                raise ValueError("操作后核验已过期")
            previous = stamp
        if preview and intent == "open_map":
            self._preview_page = map_page
        return boxes, stamp

    def _front(self):
        if self._ai_child is not None:
            return
        if self.hwnd and not self.hwnd.is_foreground():
            self.hwnd.bring_to_front()
            time.sleep(.3)
        if not self.hwnd or not self.hwnd.is_foreground():
            raise ValueError("游戏未在前台")

    def _release(self, key):
        if self._ai_child is not None:
            if not key.startswith("mouse_"):
                self._ai_child.call("key_up", key=key)
            self.held.discard(key)
            return
        if key.startswith("mouse_"):
            self.mouse_up(key=key[6:])
        else:
            self.send_key_up(key)
        self.held.discard(key)

    def _release_all(self):
        errors = []
        for key in tuple(self.held):
            try:
                self._release(key)
            except Exception as error:
                errors.append(str(error))
        if errors:
            raise RuntimeError("松键失败：" + "，".join(errors))

    def _frame(self):
        frame = self.next_frame()
        if frame is None or not frame.size:
            raise ValueError("游戏画面不可用")
        return frame

    def _boxes(self, frame, fresh=False):
        if self.cache and not fresh:
            stamp, old, boxes = self.cache
            if time.monotonic() - stamp <= .5 and np.array_equal(frame, old):
                return boxes
        boxes = self.ocr(frame=frame)
        self._locale_frame = frame.copy()
        self.cache = time.monotonic(), self._locale_frame, boxes
        return boxes

    def _read_image(self, op, a, frame, cid):
        h, w = frame.shape[:2]
        x, y, right, bottom = [protocol.pixel(v, size, edge=True) for v, size in
                                zip(a.get("region", [0, 0, 1, 1]), (w, h, w, h))]
        if right <= x or bottom <= y:
            raise ValueError("区域为空")
        crop = frame[y:bottom, x:right]
        if op == "ocr":
            boxes = [{"text": b.name, "region": [(x+b.x)/w, (y+b.y)/h,
                      (x+b.x+b.width)/w, (y+b.y+b.height)/h]} for b in self.ocr(frame=crop)]
            return "识别完成", {"boxes": boxes}
        if "w" in a:
            height = max(1, round(crop.shape[0] * a["w"] / crop.shape[1]))
            if height * a["w"] > 32_000_000:
                raise ValueError("截图尺寸过大")
            crop = cv2.resize(crop, (a["w"], height))
        path = self.directory / f"shot_{cid}.png"
        success, png = cv2.imencode(".png", crop)
        if not success:
            raise ValueError("截图编码失败")
        path.write_bytes(png.tobytes())
        keep_newest(self.directory, r"shot_\d+\.png", 200, 500 << 20, young=600)          # 刚给出去的，AI 可能还没打开
        h, w = crop.shape[:2]
        return f"{path} {w}x{h}", {"path": str(path), "width": w, "height": h}

    def _child_input(self, op, a, size):
        """通用滚轮和鼠标按住不可用。左栏仅支持带证明的受限步骤。"""
        w, h = size
        key = a.get("key", "left")
        proof = vars(self).get("_child_proof")
        binding = {"expected_window": proof["window"]} if proof is not None else {}
        if op == "card_page":
            if proof is None or a or self._ai_child.sock is not self._guard_connection:
                raise ValueError("缺少左栏核验或助手已变化")
            action = proof["intent"]
            answer = self._ai_child.call("card_page", action=action, expires=self._card_expires, **binding)
            if (answer.get("ok") is not True or "error" in answer or answer.get("card_page_v1") is not True
                    or answer.get("action") != action or self._ai_child.sock is not self._guard_connection):
                raise ValueError("助手未明确确认左栏操作")
            return {"action": action}
        if op == "key":
            seconds = a.get("duration", .05)
            result = self._ai_child.call("tap", key=key, seconds=seconds, **binding)
            return {"held_seconds": tap_seconds(result, seconds)}
        elif op == "down":
            if key.startswith("mouse_"):
                raise ValueError("子会话不支持按住鼠标键")
            self.held.add(key)
            self._ai_child.call("key_down", key=key)
        elif op == "mouse":
            push_view(self._ai_child, int(a["dx"]), int(a.get("dy", 0)))
        elif op == "click":
            if key != "left":
                raise ValueError("子会话只支持左键点击")
            more = {name: a[name] for name in ("alt", "expires") if name in a} | binding
            answer = self._ai_child.call("click", x=a["x"] / w, y=a["y"] / h, **more)
            if "expires" in a:
                return {"late": answer.get("late", False)}
        elif op == "move":
            self._ai_child.call("hover", x=a["x"] / w, y=a["y"] / h)
        elif op == "drag":
            answer = self._ai_child.call("drag", x1=a["x1"] / w, y1=a["y1"] / h, x2=a["x2"] / w, y2=a["y2"] / h,
                                         seconds=a.get("duration", .5), **binding)
            if proof and proof.get("pan_preview_v1") and (not isinstance(answer, dict) or answer.get("ok") is not True
                    or "error" in answer or self._ai_child.sock is not self._guard_connection):
                raise ValueError("平移未收到同一助手的成功回执，禁止重试")
        else:
            raise ValueError(f"子会话不支持 {op}")

    def _input(self, op, a):
        self._check_owner()
        if op == "card_page" and (self._ai_child is None or "_child_proof" not in vars(self)):
            raise ValueError("左栏核对必须绑定原生子会话")
        key = a.get("key", "left")
        if op in ("key", "down") and not key.startswith("mouse_"):
            self.validate_key(key)
        if self._ai_child is not None:
            return self._child_input(op, a, self._ai_size)
        if time.monotonic() >= a.get("expires", float("inf")):
            return {"late": True}
        at = {"click": ("x", "y"), "scroll": ("x", "y"), "drag": ("x1", "y1")}.get(op)
        if at or op == "down" and key.startswith("mouse_"):             # 按住鼠标的，按在它现在停着的地方
            from src.kibo.pc_look import covering, under_mouse
            window = getattr(self, "hwnd", None)
            if name := covering(window, a[at[0]], a[at[1]]) if at else under_mouse(window):
                raise ValueError(f"要点的地方被其他窗口挡住了，挡着的是「{name}」")
        if op in ("click", "drag", "key", "down"):
            held = {"click": "mouse_" + key, "drag": "mouse_left"}.get(op, key)
            self.held.add(held)  # 即使框架在按下后抛错，也能补发释放。
        if op == "click":
            until = vars(self).get("_wheel_click_until", float("inf"))
            self._wheel_click_until = min(until, a.get("expires", float("inf")))          # 真要点下去的那一刻再看一遍时限（KiboRouteTask.click）：等小窗让开也会耗掉几秒
            try:
                sent = self._alt_click(a["x"], a["y"], key) if a.get("alt") else self.click(a["x"], a["y"], key=key)
            finally:
                self._wheel_click_until = until
            if sent is False:                   # 没有点：晚了，或者正好弹出了月卡
                self.held.discard(held)
                return {"late": True}
        elif op == "drag":
            self.swipe(a["x1"], a["y1"], a["x2"], a["y2"], duration=a.get("duration", .5))
        elif op == "move":
            self.move(a["x"], a["y"])
        elif op == "scroll":
            self.scroll(a["x"], a["y"], a["count"])
        elif op == "key":
            self.send_key(key, down_time=a.get("duration", .05))
        elif op == "down":
            if key.startswith("mouse_"):
                self.mouse_down(key=key[6:])
            else:
                self.send_key_down(key)
        elif op == "mouse":
            push_view(None, a["dx"], a.get("dy", 0))
        if op in ("click", "drag", "key"):
            self.held.discard(held)

    def _alt_click(self, x, y, key):
        """自己的桌面上，大世界里露出鼠标点一下，和助手里那一个一样（camera_agent._alt_click）：按住 Alt、点、松开，中间不去认字。
        他自己按着 Alt 的，在这以前就拦下了（his_keys）；等鼠标露出来的这一下他切走了、叫停了，不点。"""
        from src.kibo.camera_agent import ALT_S
        self.held.add("alt")
        self._alt_held = True
        try:
            self.send_key_down("alt")
            time.sleep(ALT_S[0])
            self._check_owner()
            if not self.hwnd.is_foreground():
                raise ValueError("游戏已失去焦点，没有按")
            self._wheel_click_until += ALT_S[0]
            sent = self.click(x, y, key=key)
            time.sleep(ALT_S[1])
            return sent
        finally:
            # 这时候正好点了停止的，框架自己的松键会先抛「已经停了」，键还按着：绕过它直接松
            getattr(self, "_force_release", self._release)("alt")
            vars(self).get("_pressed", set()).discard("alt")
            self.held.discard("alt")
            self._alt_held = False

    def _known(self, boxes, frame):
        """有付费的字、但认准了是哪一屏，又不是付费画面。有的画面本来就写着这些字：背包的「礼包」分类、主菜单的「商城」入口、
        大世界左侧的任务和队友说话。没有可疑的字就不用费事去认。"""
        if not protocol.paid_screen(boxes):
            return False
        from src.kibo.channel import pages
        return pages.recognise(look_at(self, frame, boxes)).scene not in ("paid", "unknown")

    def _log_paid(self, boxes, frame):
        """因为付费的字停手时，记下是哪几块字、在画面哪里：认错了才查得出来。"""
        from src.kibo.channel import lost, pages
        if words := lost.paid_words(pages.Look(pages.read(boxes, frame.shape[1], frame.shape[0]), lang=server_trial.real(self) or "")):
            self.log_info(f"像付费画面，凭的是这几块字（字，横，竖）：{words}")

    def _sent_out(self, boxes, frame, look=None):
        """画面上是不是游戏自己把号退出来的那个框（kicked.py）。是就记下来、抛 SignedOut：一下都不许再按，作业、打群落、外面的 AI 都停在这里。
        断线、要更新的不归这里管。_out 留着：半路上哪里把它吞掉了，下一个键照样发不出去。"""
        if look is None and not kicked.likely(b.name for b in boxes):
            return
        from src.kibo.channel import pages, work
        out = pages.signed_out(look or look_at(self, frame, boxes))
        doing = getattr(self, "errand", None)
        back = self._ai_child is not None or vars(self).get("_child") is not None
        ours = self._ai_child is not None and doing is not None and doing.report is None        # 用户又点了开始，这件作业正要去把上次留下的框关掉
        if out is not None and out.kind in kicked.STOPS and not (ours and out.kind in kicked.OURS and kicked.waiting(out)):
            self._stopped_by, self._out = frame, work.SignedOut(kicked.stop(out, back))
            raise self._out

    def _new_frame(self, seconds):
        """等一张新画面。画面静止时截图接口不给新的，返回 None。"""
        executor = getattr(self, "executor", None)
        frame = executor.next_frame(time_out=seconds) if executor is not None else self.next_frame()
        return frame if frame is not None and frame.size else None

    def _after_input(self):
        """按完一下看看结果，返回 (付费画面上的那个字，不是就是空串, 画面上的字)。画面展开、收起的那一下字不全：主菜单会只显出
        一个「商城」，大世界会只剩左侧任务里的「购买」。所以先什么都不按，再看几眼，一直是、一直认不出才算。正在付钱的画面不等。
        一个字都没有的也再看几眼：页面淡出的那一瞬间就是这样（20261225_155555，关编队页，当成出错停了手）。"""
        from src.kibo.channel import pages
        time.sleep(.15)
        frame, until = self._frame(), time.monotonic() + SETTLE
        while True:
            boxes, newer = self._boxes(frame, fresh=True), None
            if not (hit := protocol.paid_screen(boxes)):
                if boxes or not self.enabled or self.exit_is_set() or time.monotonic() >= until:
                    return "", boxes
                time.sleep(.1)
                newer = self._new_frame(.3)
                frame = frame if newer is None else newer
                continue
            seen = pages.recognise(look_at(self, frame, boxes))
            if seen.scene not in ("paid", "unknown"):
                return "", boxes
            while newer is None and not seen.hot and self.enabled and not self.exit_is_set() and time.monotonic() < until:
                time.sleep(.1)
                newer = self._new_frame(.3)
            if newer is None:
                self._stopped_by = frame
                self._log_paid(boxes, frame)
                return hit, boxes
            frame = newer

    def _execute(self, op, a, cid, still=None):
        """still(画面)：点之前最后看一眼，画面还是不是要点的那一张。不是，或者隔得太久，就不点，回执里写 late。
        _went：这一下发出去没有。出错抛出去的，外面照它分「没按」和「按了，不知道怎么样」。"""
        receipt, self._went = {}, False
        if op in protocol.INPUT:
            self._ask_server()
        proof = vars(self).get("_child_proof")
        strict = proof is not None
        preview = strict and proof.get("pan_preview_v1") is True
        active = vars(self).get("_preview_binding") is not None
        preview_exit = active and strict and proof.get("intent") == "exit_map"
        if not (preview and proof.get("intent") == "pan"):
            self._preview_grant = None
        if active and op in protocol.INPUT and not (preview_exit or preview and proof.get("intent") == "pan"):
            raise ValueError("预览中只允许本次短拖与独立确认的退出")
        if op != "card_page":
            self._card_grant = None
        elif not strict:
            self._card_grant = None
            raise ValueError("左栏核对缺少证明")
        if strict:
            from src.kibo import mesh_station
            self._guard_phase = "before"
            mesh_station.validate(proof, op, a, time.monotonic())
            if "preview_return_v1" in proof and not preview_exit:
                raise ValueError("没有原平移预览绑定")
            guarded_args = a.copy()
            binding = self._guard_child(proof, before=True)
        if op in ("stop", "release_all"):
            self._release_all()
        elif op == "up":
            if why := self._may_act():
                self._release_all()
                raise ValueError(why)
            if a["key"] not in self.held:
                raise ValueError("此键未被通道按下")
            self._release(a["key"])
        elif op == "wait":
            until = time.monotonic() + a["seconds"]
            while self.enabled and not self.exit_is_set() and time.monotonic() < until:
                time.sleep(min(.1, max(0, until-time.monotonic())))
        elif op == "state":
            from src.kibo.map_service import MapService
            service = MapService.running()
            if service is None:
                raise ValueError("地图定位服务未运行")
            state = service.state()
            if not state.fix:
                raise ValueError("尚未定位：" + str(service.status))
            return "已定位", {k: getattr(state, k) for k in ("region", "x", "y", "heading", "m_per_px")}
        else:
            if op in protocol.INPUT and server_trial.real(self) in servers.NAMES and (why := self._may_act()):
                raise ValueError(why)
            if self._child_readonly:
                if op not in ("shot", "ocr"):
                    raise ValueError("子会话 AI 通道仅支持读取画面和定位")
            if strict:
                frame, _, sampled, _ = binding.read()
            else:
                frame = self._frame()
            if op in ("shot", "ocr"):
                return self._read_image(op, a, frame, cid)
            h, w = frame.shape[:2]
            for field in ("x", "y", "x1", "y1", "x2", "y2"):
                if field in a:
                    a[field] = protocol.pixel(a[field], w if field.startswith("x") else h)
            boxes = None
            if (not self.allow_paid or server_trial.real(self) != "zh-CN"
                    or not np.array_equal(vars(self).get("_locale_frame"), frame)):
                boxes = self._boxes(frame, fresh=strict)
                observe_boxes(self, boxes)
                self._sent_out(boxes, frame)
            if why := self._may_act():
                raise ValueError(why)
            if self._ai_child is None and not self.hwnd.is_foreground():
                self._front()
                frame = self._frame()
                boxes = self._boxes(frame, fresh=True)
                self._sent_out(boxes, frame)
                if why := self._may_act():
                    raise ValueError(why)
            if foreign := server_trial.real(self) != "zh-CN":           # 走到这里的外服，都是放开了的那件事
                before = self._foreign_check(op, a, boxes, frame)
            elif not self.allow_paid:
                point = (a["x1"], a["y1"]) if op == "drag" else (a["x"], a["y"]) if "x" in a else None
                try:
                    protocol.guard(op, a, boxes, w, point, h, known=not strict and self._known(boxes, frame))
                except ValueError:
                    self._log_paid(boxes, frame)
                    raise
            if strict:
                mesh_station.check_screen(proof, frame, boxes, recognize=self._action_labels)
                if preview or preview_exit:
                    sampled = self._before_preview(proof, frame, boxes, guarded_args, sampled)
                if op == "card_page":
                    self._before_card(proof, frame, sampled)
                self._guard_child(proof, before=False)
                mesh_station.validate(proof, op, guarded_args, time.monotonic())
                if not 0 <= time.monotonic()-sampled <= 1.:
                    raise ValueError("服务端画面过期")
            front = self._ai_child is not None or self.hwnd.is_foreground()
            if not self.enabled or self.exit_is_set() or not front:
                raise ValueError("任务已停止或游戏已失去焦点")
            self._ai_size = (w, h)
            # 认领后 OCR 和前台检查也可能耗尽客户端的等待时间。
            if time.monotonic() >= vars(self).get("_ai_deadline", float("inf")):
                raise ValueError("命令已过期，未执行")
            if strict:
                self._consume_proof(proof)
                self._guard_phase = "input"
            else:
                self._guard_station = None
            if still is not None:               # 认整屏的字要半秒多，这中间画面可能换了：点之前再取一张，由它只认那一小块
                asked, frame = time.monotonic(), self._new_frame(.5)
                if frame is None or not still(frame):
                    return "画面已经换了，没有点", {"late": True}
                a = {**a, "expires": asked + STILL_S}
            if self._ai_child is None and not self.hwnd.is_foreground():        # 最后那一眼里他切走了：框架不按，也不说，下面会写成「完成」
                raise ValueError("游戏已失去焦点，没有按")
            if self._ai_child is None and vars(self).get("_took_over") is True and op in ("key", "click", "drag", "down") and his_keys():
                self._aways = vars(self).get("_aways", 0) + 1           # 算切走过一回：等他松开，这一件从头做
                raise ValueError("你正按着 Alt、Ctrl 或 Win，没有按")
            if foreign and vars(self).get("_counts"):
                self._check_owner()             # 这时候才停的，没按，不算试过
                try:
                    server_trial.begin(self, server_trial.real(self), self._job)
                except OSError as error:
                    raise ValueError("这一个没记下来，没有按：看看硬盘满没满") from error
            self._went = True
            try:
                receipt = self._input(op, a) or {}
            except Exception as error:
                self._went = getattr(error, "sent", True) is not False
                if foreign:                     # 说不准发没发出去的，当用掉了
                    server_trial.settle(self, self._went)
                raise
            if foreign:
                server_trial.settle(self, not receipt.get("late"))
            if receipt.get("late"):
                return "隔得太久了，画面可能已经换了，没有点", receipt
            if foreign:
                from ok.task.exceptions import CaptureBusyException, CaptureException
                try:
                    seen = self._after_foreign(before)
                except protocol.Paying:
                    raise
                except (ValueError, CaptureException, CaptureBusyException) as error:
                    raise ValueError(f"输入已执行，随后没看清画面：{error}") from error
                if not seen:
                    raise ValueError("输入已执行，随后未识别到文字")
            elif strict or not self.allow_paid:
                if strict:
                    boxes, review_stamp = self._review_menu(proof, binding)
                    hit = protocol.paid_screen(boxes)
                else:
                    hit, boxes = self._after_input()
                if hit:
                    self._release_all()
                    if self._ai_child is None and not self.hwnd.is_foreground():
                        raise ValueError("检测到氪金界面，失去焦点，无法退出")
                    if server_trial.real(self) != "zh-CN":
                        raise ValueError(_lang_refusal(self))
                    if not (op == "key" and a["key"] == "esc"):
                        try:
                            self._input("key", {"key": "esc"})
                        except ChildInputError as error:
                            # 保护性退出属于另一条命令，不能把它的时长归给原按键。
                            raise ValueError(f"检测到「{hit}」，退出失败") from error
                    self.cache = None
                    if op == "key" and self._ai_child is not None:
                        raise ValueError(f"检测到「{hit}」，已发送 Esc，本次按键结果作废")
                    return f"检测到「{hit}」，已发送 Esc", {}
                if not boxes:
                    raise ValueError("输入已执行，随后未识别到文字")
                if strict:
                    self._guard_child(proof, before=False)
                    now = time.monotonic()
                    if not (0 <= now-review_stamp <= 1. and now < self._ai_deadline):
                        raise ValueError("操作后核验已过期")
                    if proof["intent"] == "select":
                        self._guard_station = (proof["session"], tuple(proof["source"]), tuple(proof["window"]))
                    self._after_card(proof, receipt, review_stamp)
                    if preview:
                        if proof["intent"] == "open_map":
                            if self._preview_page is None:
                                raise ValueError("预览页面缺少双帧确认")
                            self._preview_grant = review_stamp
                        receipt["pan_preview_v1"] = True
                    if preview_exit:
                        self._preview_binding = self._preview_page = None
                        if "preview_return_v1" in proof:
                            receipt["preview_return_v1"] = True
                    receipt.update(child_guard_v1=True, helper_version=VERSION, idle=True)
        return "完成", receipt

    def ai_open(self, folder, allow_paid=False):
        if vars(self).get("_ai_stack") is not None:
            raise BlockingIOError("AI 通道已打开")
        directory = (protocol.DEFAULT_DIR.parents[1] / folder).resolve()
        directory.mkdir(parents=True, exist_ok=True)
        stack = ExitStack()
        stack.enter_context(protocol.lock(directory / "server.lock"))
        self.held, self.cache = set(), None
        self.allow_paid = allow_paid
        self.directory, self._ai_stack = directory, stack
        try:
            self._ai_token = secrets.token_hex(32)
            self._ai_seen = set()
            self._guard_stamp = 0.
            self._guard_station = None
            self._preview_used = False
            self._preview_binding = self._preview_grant = self._preview_page = None
            self._preview_return = None
            self._card_grant = None
            self._ai_last = time.monotonic()
            self._ai_publish_after = 0.
            self._publish_session()
        except Exception:
            self._ai_stack = self._ai_token = None
            stack.close()
            raise

    def _publish_session(self):
        # 先清上次会话的残留。未成功发布新令牌前只保留服务锁，绝不收命令。
        try:
            protocol.retry_busy((self.directory / "session.json").unlink, missing_ok=True)
            for name in ("cmd.json", "cmd.claim"):
                path = self.directory / name
                if path.exists():
                    # 旧客户端可能已读到令牌，或旧会话文件本身曾被占用。
                    try:
                        old = json.loads(path.read_bytes())
                    except ValueError:
                        old = None
                    if isinstance(old, dict) and type(old.get("id")) is int:
                        protocol.write_json(self.directory / "result.json",
                                            dict(id=old["id"], ok=False, t=time.time(),
                                                 msg="通道会话已更换，命令未执行"))
                    path.unlink(missing_ok=True)
            protocol.write_json(self.directory / "session.json",
                                dict(token=self._ai_token, pid=os.getpid(), started=protocol.now(),
                                     allow_paid=self.allow_paid, supports_ttl=True,
                                     child_guard_v1=(self._ai_child is not None and not self._child_readonly
                                                     and not self.allow_paid),
                                     hwnd=self.hwnd.hwnd if not self._child_readonly and self.hwnd else 0))
        except PermissionError as error:
            if not self._ai_publish_after:
                self.log_info(f"AI 会话文件被占用，暂不接收命令：{error}")
            self._ai_publish_after = time.monotonic() + 2.
        else:
            self._ai_publish_after = None

    def ai_close(self):
        self._preview_binding = self._preview_grant = self._preview_page = None
        self._preview_return = self._card_grant = self._guard_station = self._ai_token = None
        if getattr(self, "_ai_stack", None) is None:
            return
        try:
            self._release_all()
        finally:
            try:
                protocol.retry_busy((self.directory / "session.json").unlink, missing_ok=True)
            except OSError as error:
                self.log_info(f"AI 会话文件清理失败：{error}")
            finally:
                self.cache = None
                self._ai_stack.close()
                self._ai_stack = None

    def _release_after_failure(self, cid):
        try:
            self._release_all()
        except RuntimeError as error:
            self.log_info(f"AI 命令 {cid} 异常后松键失败：{error}")

    def ai_serve(self):
        """处理至多一条命令：无命令返回 None，否则返回 op（"stop" 表示要求结束通道）。"""
        token = vars(self).get("_ai_token")
        if not token:
            return None
        if self._ai_publish_after is not None:
            if time.monotonic() >= self._ai_publish_after:
                self._publish_session()
            return None
        path = self.directory / "cmd.claim"
        try:
            # 单服务锁下先认领，避免读取与删除之间误删后来投递的 cmd.json。
            # 认领后若读或删除被拒，下轮仍先处理该文件，删除成功前不执行。
            if not path.exists():
                (self.directory / "cmd.json").rename(path)
            raw = path.read_bytes()
            modified = path.stat().st_mtime
            path.unlink()
        except FileNotFoundError:
            return None
        except PermissionError:
            return None  # 客户端还在写（Windows 文件被占用）：下一轮再读
        previous_return = vars(self).pop("_preview_return", None)
        if not raw:
            self._preview_grant = None
            return None
        cmd, op, cid, strict = {}, None, None, False
        return_review = None
        vars(self).pop("_guard_map_ms", None)
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("命令必须为对象")
            cmd = parsed
            cid = cmd.get("id") if type(cmd.get("id")) is int else None
            strict = "child_guard" in cmd
            if strict:
                proof = cmd.pop("child_guard")
                if not isinstance(proof, dict) or "ttl_s" not in cmd or cmd.get("op") not in ("key", "click", "drag", "card_page"):
                    raise ValueError("无效的子会话核验请求")
                self._child_proof = proof
                if "preview_return_v1" in proof:
                    self._claimed_return = previous_return
            deadline = float("inf")
            if cmd.get("op") in protocol.RELEASE_OPS:
                # 旧信封也不能因超时卡键。仍须通过下方令牌、参数与去重检查。
                cmd.pop("deadline", None)
                cmd.pop("ttl_s", None)
            elif "ttl_s" in cmd:
                ttl = protocol.number(cmd.pop("ttl_s"), 0, float("inf"))
                # 原子改名保留写入时间，排队和文件占用都消耗预算。此后只看服务端单调钟。
                deadline = time.monotonic() + ttl - max(0., time.time() - modified)
            if strict and cmd.get("op") == "card_page":
                op, args = protocol.validate(cmd, self._ai_token, guarded=True)
            else:
                op, args = protocol.validate(cmd, self._ai_token)
            if cid in self._ai_seen:
                op = None  # 重复的 stop 不能退出宿主，也不能释放后续命令按下的键。
                raise ValueError("命令编号重复")
            self._ai_seen.add(cid)
            if time.monotonic() >= deadline:
                op = None  # 未执行，不通知宿主发生了输入。
                raise ValueError("命令已过期，未执行")
            self._ai_deadline = deadline
            self._ai_last = time.monotonic()
            msg, data = self._execute(op, args, cid)
            if op not in protocol.RELEASE_OPS:
                self._check_owner()
                if time.monotonic() >= deadline:
                    raise ValueError("执行后回执已过期，结果作废，禁止重试")
            ok = True
        except Exception as error:
            self._card_grant = None
            self._preview_grant = None
            if op is not None and self._ai_token == token:
                self._release_after_failure(cid)
            ok, msg, data = False, str(error), {}
            if strict:
                data["guard_phase"] = vars(self).get("_guard_phase", "before")
                if (data["guard_phase"] == "post_review" and msg == "冒险地图标题不完整"
                        and proof.get("pan_preview_v1") is True and proof.get("intent") == "open_map"
                        and vars(error).get("return_review") is not None):
                    return_review = (cid, *error.return_review)
                if data["guard_phase"] == "post_review" and msg == "地图标题位置冲突":
                    detail = getattr(error, "map_row_v1", None)
                    if detail is not None:
                        data["map_row_v1"] = detail
                if (data["guard_phase"] == "post_review" and msg == "开图后未确认冒险地图首页"
                        and proof.get("intent") == "open_map"):
                    detail = vars(error).get("map_page_v1")
                    if (type(detail) is dict and set(detail) == {
                            "frame", "left", "title", "switch", "cards", "panel", "transfer"}
                            and type(detail["frame"]) is int and detail["frame"] in (1, 2)
                            and all(type(v) is bool for k, v in detail.items() if k != "frame")):
                        data["map_page_v1"] = detail
                        context = vars(error).get("map_context_v1")
                        if (type(context) is dict and set(context) == {
                                "corner_title", "corner_switch", "minimap", "hud"}
                                and all(type(v) is bool for v in context.values())):
                            data["map_context_v1"] = context
                timing = getattr(vars(self).get("_guard_frames"), "timing_ms", None)
                if timing is not None and data["guard_phase"] == "post_frame":
                    data["frame_ms"] = timing
                    data["review_index"] = 2 if "_guard_first_ms" in vars(self) else 1
                    if vars(self).get("_guard_first_ms") is not None:
                        data["first_frame_ms"] = self._guard_first_ms
                self._guard_station = None
            if op == "key" and isinstance(error, ChildInputError) and hasattr(error, "held_seconds"):
                data["held_seconds"] = error.held_seconds  # 失败仅用于诊断
        finally:
            map_timing = vars(self).pop("_guard_map_ms", None)
            for name in ("_card_before", "_card_after", "_card_origin", "_card_expires", "_guard_page_capable",
                         "_guard_origin", "_guard_last", "_guard_first_ms"):
                vars(self).pop(name, None)
            vars(self).pop("_ai_deadline", None)
            vars(self).pop("_child_proof", None)
            vars(self).pop("_claimed_return", None)
            vars(self).pop("_guard_connection", None)
            vars(self).pop("_guard_phase", None)
            vars(self).pop("_guard_frames", None)
            vars(self).pop("_guard_shared", None)
            reader = vars(self).pop("_guard_reader", None)
            if reader is not None:
                try:
                    reader.close()
                except Exception:
                    ok, msg, data = False, "关闭独立取帧连接异常，禁止重试", {"guard_phase":"post_review"}
                    return_review = None
                if ok and time.monotonic() >= deadline:
                    ok, msg, data = False, "关闭取帧连接后命令已过期", {"guard_phase":"post_review"}
                if not ok:
                    self._card_grant = self._guard_station = None
                    self._preview_grant = None
        if self._ai_token != token:
            return "invalid"
        if strict and map_timing is not None and (ok or data.get("guard_phase") in ("post_frame", "post_review")):
            data["map_frame_v1"] = map_timing
        if return_review is not None and not ok and time.monotonic() < deadline:
            data["preview_review_v1"] = True
        if self.allow_paid:
            msg += "（已允许氪金）"
        result = dict(id=cid, ok=ok, msg=msg, t=time.time(), **data)
        params = {} if strict else {k: v for k, v in cmd.items() if k not in ("id", "op", "token")}
        try:
            with (self.directory / "log.jsonl").open("a", encoding="utf8") as log:
                log.write(json.dumps(dict(time=protocol.now(), op=cmd.get("op"), params=params, result=result),
                                     ensure_ascii=False) + "\n")
        except OSError as error:
            self.log_info(f"AI 命令 {cid} 日志写入失败：{error}")
        if self._ai_token != token:
            return "invalid"
        if ok and op not in protocol.RELEASE_OPS:
            try:
                self._check_owner()
                if time.monotonic() >= deadline:
                    raise ValueError("写入前回执已过期，禁止重试")
            except ValueError as error:
                self._card_grant = self._guard_station = self._preview_grant = None
                self._release_after_failure(cid)
                return_review = None
                result = dict(id=cid, ok=False, msg=str(error), t=time.time())
                if strict:
                    result["guard_phase"] = "post_review"
        try:
            protocol.write_json(self.directory / "result.json", result)
            if result.get("preview_review_v1") is True and time.monotonic() < deadline:
                self._preview_return = return_review
        except (OSError, ValueError, TypeError) as error:
            self._card_grant = self._guard_station = None
            self._preview_grant = None
            self.log_info(f"AI 命令 {cid} 结果写入失败，不重放：{error}")
            self._release_after_failure(cid)  # 客户端可能一直等到超时，不能继续按住。
        return "stop" if ok and op == "stop" else (op or "invalid")


@dataclass
class Errand:
    """交代给通道的一件作业（src/kibo/channel/work.py），从收下到做完，界面和接口都看它。"""
    name: str
    title: str
    options: dict = field(default_factory=dict)
    said: str = ""                          # 正在做哪一步
    halt: bool = False                      # 有人叫停
    began: bool = False                     # 轮到它了，已经开始做
    report: object = None                   # 做完了，或者停下了：work.Report
    tail: str = ""                          # 不管怎么结束，最后那句话后面都接上的一句


def placed(rows):
    """识字引擎给的 [(四个角, (字, 把握))] → 一块一块带位置的：name、x、y、width、height。"""
    rows = [(text, *zip(*corners)) for corners, (text, _) in rows]
    return [SimpleNamespace(name=text, x=min(xs), y=min(ys), width=max(xs) - min(xs), height=max(ys) - min(ys)) for text, xs, ys in rows]


def look_at(task, frame, boxes):
    """一张画面和它上面的字 → pages.Look，认是哪一屏用。还没认出是哪个服的，lang 是空串：要动手的地方都接着等，不当成国服，也不当成外服。
    他强制按国服跑的外服，lang 照游戏文件：付费的原字照查，家园、仓库那些照旧不动。"""
    import src.kibo.map_service  # noqa: F401  它会把 bsm 的位置加进搜索路径
    from bsm.calibrate import detect_minimap
    from bsm.mount import detect_mount_state
    from src.kibo.channel import pages
    from src.tasks.KiboRouteTask import KiboRouteTask as route
    mount, (h, w) = detect_mount_state(frame), frame.shape[:2]
    signs = {name for name, there in (("加载", lambda: route._loading_screen(frame) or pages.paper(frame)),
                                      ("传送面板", lambda: route._panel_visible(frame)), ("首领血条", lambda: route._boss_bar(frame))) if there()}
    return pages.Look(pages.read(boxes, w, h), detect_minimap(frame) is not None, None if mount is None else bool(mount.mounted),
                      signs=frozenset(signs), lang=server_trial.real(task) or "")


def _past_the_box(look):
    """他又点了开始，这一眼上已经不是上次那个框：人在游戏里面的，他点的就算数了；认得出是别的画面的，再弹出来的都是新的一次。"""
    from src.kibo import game_launcher as launch
    from src.kibo.channel import lost, pages, scenes
    if lost.better("未知", look) in ("就绪", "家园", launch.INSIDE):
        kicked.entered()
    elif pages.recognise(look).scene not in (*scenes.SENT_OUT, "offline", "update", "unknown", "loading"):
        kicked.settled()


class _Hands:
    """作业的眼睛和手（work.Hands）。每一下都走 _execute：发之前、发之后各查一次付费画面，和外面 AI 的命令同一个出口。"""
    inside = False                          # 见过大世界了。再到了标题页，就是半路被退出来的
    job = ""                                # 替外服做哪一样（servers.JOBS 的编号）。作业没有，在外服一下都不许按

    def __init__(self, task, errand):
        from src.kibo.channel.work import Shots
        self.task, self.errand, self.frame, self.shots = task, errand, None, Shots(errand.name)
        self.own = getattr(task, "_ai_child", None) is None         # 游戏开在用户自己的桌面上，软件没法替他开

    def _mind(self):
        from src.kibo.channel.work import Halted
        if self.errand.halt:
            raise Halted("已经停下了。")
        try:
            self.task._check_owner()
        except ValueError:
            raise Halted("已经停下了：你点了停止，或者别的任务要用游戏。") from None

    def _do(self, op, **args):
        from src.kibo.channel.work import Halted
        self._mind()
        self.task._stopped_by = None
        look = {"still": args.pop("still")} if "still" in args else {}          # 只有要「最后再看一眼」的才多传这一样
        try:
            said, receipt = self.task._execute(op, args, None, **look)
        except (ValueError, ChildInputError) as error:
            self._mind()                    # 停下来引出的错，照停下说
            if isinstance(error, ChildInputLost):
                raise Halted("后台桌面的助手断了一下，这件事停在半路了。它会自己接上，等一会儿再点一次。") from error
            raise Halted(f"{error}，没有再动，先停下了。") from error
        finally:
            if self.task._stopped_by is not None:
                self.frame = self.task._stopped_by          # 让它停下的那一眼，跟着这一步的图存下来
        if said.startswith("检测到"):
            raise Halted(f"{said}，先停下了。")
        return receipt

    def picture(self):
        self._mind()
        frame = self.task._new_frame(.6)
        self.fresh = frame is not None
        if self.fresh:
            self.frame = frame
        return self.frame

    def look(self):
        """新的一眼。画面静止时截图接口不给新的，返回 None，由作业自己决定还能不能照旧图做。游戏没开时 window 是空的。"""
        from src.kibo.channel.pages import Look, recognise
        from src.kibo.channel.scenes import WORLD
        frame = self.picture()
        if not self.fresh:
            return Look(window="") if self._closed() else None
        boxes = self.task._boxes(frame, fresh=True)
        boxes = [*boxes, *self._missed_yes(frame, boxes), *self._missed_hint(frame, boxes)]
        observe_boxes(self.task, boxes)
        look = look_at(self.task, frame, boxes)
        self.task._sent_out(boxes, frame, look)
        if look.minimap and recognise(look).scene in (*WORLD, "battle", "boss_battle", "home"):           # 头像、小球也会当成小地图，要认准是哪一屏
            self.inside = True
            kicked.entered()
        elif kicked.pending() is not None:
            _past_the_box(look)
        return look

    def really(self, report):
        """没做成的，再看一眼是不是号被退出来了。是的话，「没认出来」「画面换了」都不是真正的缘故。
        凭哪一眼停的已经清楚了的（付费画面、说得出缘故的）不用再看。说不清的要：框正淡出来的那一眼，缘故只认得一半。"""
        if vars(self.task).get("_stopped_by") is not None and getattr(kicked.held(), "kind", "") != kicked.OTHER:
            return report
        from src.kibo.channel.work import SignedOut
        try:
            if self.look() is None and self.frame is not None:          # 那个框一动不动，没有新的一张：手里这张就是
                self.task._sent_out(self.task._boxes(self.frame, fresh=True), self.frame)
        except SignedOut as out:
            return replace(report, text=str(out))
        except Exception:                   # 任务停了、截不到画面：照原来的说
            logger.debug("没做成以后再看的那一眼出错", exc_info=True)
        return report

    def _missed_yes(self, frame, boxes):
        """有「取消」没有「确认」：背景花的时候，整屏识字会连着几次都漏掉它。把「取消」右边那一块放大再读一遍，读到什么就是什么，不猜。"""
        no = next((b for b in boxes if b.name.strip() == "取消"), None)
        if no is None or any(b.name.strip() == "确认" for b in boxes):
            return ()
        x, y = int(no.x + 1.5 * no.width), max(0, int(no.y - no.height))
        return self._closer(frame, x, y, x + frame.shape[1] // 5, int(no.y + 2 * no.height))

    def _missed_hint(self, frame, boxes):
        """骑着坐骑，可是「退出骑乘」上面写的是起飞还是升降没读到：旁边飘着带米数的标记时，整屏识字老漏掉它。
        把上面那两行放大再读一遍，不然分不清人在天上还是地上。"""
        off = next((b for b in boxes if "退出骑乘" in b.name), None)
        if off is None or any(word in b.name for b in boxes for word in ("起飞", "高度", "跳跃", "奔跑", "疾跑")):
            return ()
        h, w = frame.shape[:2]
        return self._closer(frame, int(off.x - .04 * w), max(0, int(off.y - .083 * h)), w, int(off.y - .004 * h))

    def _closer(self, frame, x, y, right, bottom):
        """这一块放大一倍，单独读一遍。"""
        part = frame[y:bottom, x:right]
        if not part.size:
            return ()
        return [SimpleNamespace(name=b.name, x=x + b.x / 2, y=y + b.y / 2, width=b.width / 2, height=b.height / 2)
                for b in self.boxes(cv2.resize(part, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC))]

    @staticmethod
    def _closed():
        """框架明确说游戏窗口不在才算没开；后台桌面的助手一时没回话不算。自己桌面上的窗口，框架记的是系统回的 1 和 0，不是真和假。"""
        from ok import og
        window = getattr(getattr(og, "device_manager", None), "hwnd_window", None)
        asked = window.info().get("exists") if getattr(window, "is_child_session", False) else getattr(window, "exists", None)
        return asked is not None and not asked

    def _chosen(self):
        """用户在跑图设置里选的那些。"""
        return getattr(self.task.executor.get_task_by_class_name("KiboRouteTask"), "config", None) or {}

    @property
    def monthly(self):
        """每天的奖励画面能不能替他关掉（work.go 看它）。和 open() 看的是同一个开关。"""
        from src.kibo.game_launcher import MONTHLY
        return self._chosen().get(MONTHLY) is True

    def open(self):
        """把游戏带进大世界：没开就开，停在标题页就进去。和跑图开头是同一条路，约定见 docs/spec/start.md。
        能不能替用户点那两个按钮、每天的月卡画面关不关，照他在跑图设置里选的。"""
        from ok import og
        from ok.child_session import win_api
        from src.kibo import game_launcher as launch
        from src.kibo.camera import enter_world
        from src.kibo.channel import work
        from src.kibo.channel.work import Halted
        if self.task._ai_child is None:
            raise Halted(work.again(kicked.why()) or "游戏开在你自己的桌面上，软件不替你开。请自己进到大世界，再试一次。")

        def check():
            self._mind()
            self.task.executor.check_enabled()      # 暂停时在这里等

        self.say("正在打开游戏")
        try:
            enter_world(self.task, og.device_manager, win_api.child_session_id(), check, self.task._ai_child,
                        entry=self._chosen().get(launch.ENTER, True) is True, monthly=self.monthly,
                        notify=self.say, sleep=self.sleep, midway=self.inside)
        except (launch.LaunchPaused, ChildInputError) as error:
            self.frame = None                   # 手里那张是进去之前的。没做成以后再看的那一眼（really）要是没有新图，不能拿它当现在的样子
            if isinstance(error, launch.SignedOut):
                raise work.SignedOut(str(error)) from error
            raise Halted(launch.try_again(error)) from error
        self.inside = True

    def _rows(self, part):
        return self.task.executor.ocr_lib("default").ocr(part, cls=False)[0] or ()

    def _named(self, text):
        """外服的字换成国服的叫法。直接问识字引擎的，没经过 fix_texts。"""
        lang = server_trial.real(self.task)
        return canonical(text, lang) if lang in servers.NAMES else text

    def raw(self, part):
        """一小块上认出来的几块原字，从左到右。"""
        return [text for _, (text, _) in sorted(self._rows(part), key=lambda row: row[0][0][0])]

    def read(self, part):
        return "".join(map(self._named, self.raw(part)))

    def boxes(self, part):
        found = placed(self._rows(part))
        if server_trial.real(self.task) in servers.NAMES:
            for box in found:
                box.raw_name, box.name = box.name, self._named(box.name)
        return found

    def key(self, name, hold=.05):
        self._do("key", key=name, duration=hold)

    def spot(self, x, y, what="", still=None, **more):
        """点一下。still(画面) 是点之前的最后一眼：画面已经不是要点的那张、隔得太久，就不点。给了它，就返回点出去没有，没有回执的当点出去了。"""
        if still is None:
            self._do("click", x=x, y=y, **more)
            return None
        return not (self._do("click", x=x, y=y, still=still, **more) or {}).get("late")

    def loose(self, x, y, what="", still=None):
        """大世界里鼠标是锁着的，直接点就是挥一刀：按住 Alt 露出来，点一下，再松开。三下是一条命令，中间不去认字，也没有别的插得进来。"""
        return self.spot(x, y, what, still, alt=True)

    def pull(self, start, end, what=""):
        self._do("drag", x1=start[0], y1=start[1], x2=end[0], y2=end[1], duration=.8)

    def hover(self, x, y):
        self._do("move", x=x, y=y)

    def aside(self):
        for _ in range(2):                  # 助手一次最多挪 2000
            self._do("mouse", dx=1900, dy=1900)

    def release(self):
        self.task._release_all()

    def now(self):
        return time.monotonic()

    def sleep(self, seconds):
        until = time.monotonic() + seconds
        while (left := until - time.monotonic()) > 0:
            self._mind()
            time.sleep(min(.1, left))

    def say(self, text):
        self.shots.add(self.errand.said, self.frame)            # 上一步做完时的画面
        self.errand.said = text
        self.task.info_set("正在做", f"{self.errand.title}：{text}")

    def tail(self, text):
        self.errand.tail = text

    def quick(self, keys=None, **more):
        """战斗用的快手，用 with 打开。键鼠从后台桌面的输入助手出去，游戏开在用户自己桌面上的从 own_input() 出去；两样都没有就停下。
        more 是给自动星结换的那几样。"""
        return _Quick(self, keys, **more)


class _Quick:
    """战斗用的眼睛和手（battle/play.Port），比 _Hands 快得多，所以换一种把关：不等整屏识字。

    - 最新那张画面上队伍栏和步行的技能栏都认得出、而且不到 0.3 秒，才发。菜单、对话、付费页、骑着坐骑都没有这两样，自然一个键都发不出去。
    - 另一条线程每两秒认一遍整屏的字。看到付费的字，或者认不成，当场松手。
    - 只认 play.KEYS 里的名字。用户叫停、暂停、别的任务要用、后台桌面断了、助手说没按成，都从 stopped() 说出来，循环下一拍就停。
    - 自己的桌面（own）：用户切走了，当场全松、停手，这只快手作废（away）。等他回来是外面的事，回来重新拿一只。

    不是打架的（capture_hands.py）可以换三样：table 键表，{名字: (键, 中文名)}，玩家改过的键不管它；screen(画面) 把关，返回真假，
    或者这张画面上许按的那几个名字，转镜头叫 turn；tilt 许不许抬头低头。
    """
    FRESH, PAID_EVERY, FRONT_EVERY, ALIVE = .3, 2., 1., .5      # 画面多新才算数；多久认一遍付费的字、看一眼游戏在不在最前面；按着键时多久和助手打一次招呼（它两秒没消息就松键）
    FAINT = 4.                                  # 星结界面里孤零零一个「￥」、后面没有数字：抓到以后飞过去的花体字「STARLINK」会认成它（12-31 实机，抓到了却说没看清），放完就没了
    DOUBT = 1.5                                 # 战斗界面还在、字却不对劲：先不许按，最多再看这么久
    ASK_S = 12.                                 # 名字是什么文字一直说不准（asks），想出手又没出手这么久，就停下来请他看一眼
    GRAB = .05                                  # 从游戏画出来到拿到手大约这么久。等新画面的时间不算在里面

    def __init__(self, hands, keys=None, *, table=None, screen=None, tilt=False):
        from src.kibo import game_launcher as launch
        from src.kibo.battle import hud, play
        from src.kibo.channel.work import Halted
        self.hands, self.task, self.Shot, self.hurts = hands, hands.task, play.Shot, (*play.HURTS, "command_kibo")          # 奇波技是自己的奇波去打，一样会打到
        self.job = getattr(hands, "job", "") if table is None and screen is None else ""          # 换了键表、换了把关的（投卡）不是打架，外服不许
        self.own, self.away = self.task._ai_child is None, False                # 游戏开在用户自己的桌面上；因为他切走停的手
        self.client = own_input(self.task) if self.own else self.task._ai_child
        if self.own:
            self._face_him()
        elif self._covered():                   # 一开始就问：下坐骑那几下也会打给前面那个窗口
            raise Halted("游戏不在后台桌面的最前面，没有开打。请到后台桌面里点一下游戏，再试一次。")
        self.screen, self.tilt = screen or hud.fighting_ui, tilt
        self.keys = {name: play.key_for(name, keys) for name in play.KEYS} if table is None else {name: row[0] for name, row in table.items()}
        others = [key for name, key in self.keys.items() if name not in ("attack", "heavy_attack")]     # 普攻和重击本来就是同一个键
        if len(set(others)) < len(others) or {self.keys.get("attack"), self.keys.get("heavy_attack")} & set(others):
            raise ValueError("有两个动作改到了同一个键上，不能按")
        try:
            able = self.client.call("ping").get("mouse_buttons_v1") is True
        except ChildInputError as error:
            raise Halted(f"没有开打：{launch.try_again(error)}") from error
        if not able:
            raise Halted("输入助手还是旧的，不会按鼠标键，没有开打。请把软件关掉重新打开，再试一次。")
        route = getattr(self.task.executor, "get_task_by_class_name", lambda name: None)("KiboRouteTask")
        self.view = view_of(camera_rate.load(account.at().now), (getattr(route, "config", None) or {}).get("转向灵敏度(像素/度)"))
        self.last, self.asked, self.sent_at, self.why = None, 0., 0., ""         # asked：最新那张画面是什么时候去要的
        self.out = None                         # 号被退出来了：work.SignedOut
        self.wary = self.lost = False           # 字不对劲，先不许按；助手连不上了
        self.unsure = False                     # 有一下发出去了、回话丢了：按没按下去不知道
        self.asks = self.strange = self.held_off = None         # asks(名牌上的几块原字)：奇波的名字读不读得懂，懂、不懂、说不准（None），每一块都问；strange(是不是日文)：报一只看不懂的，返回该不该停；从什么时候起想打没让打
        self.plain, self.knows = None, False    # 刚问的那一块是什么答案；读懂过一个没有，没有的时候会打到东西的键都不发
        self.held, self.news, self.over, self.reading = set(), Condition(), Event(), Lock()
        self.hand = RLock()                     # 按下和松开不能叠在一起：别的线程叫停时，松键要排在正发着的「按下」后面

    def _face_him(self):
        """自己的桌面，拿起快手以前：跑图按着的前进先松开（那是另一条路按的，这边松不掉）；游戏要在最前面。
        接管过的不去拽窗口，抛 Away 等他回来；还没接管的作业，是他刚点的，切过去一次。"""
        from src.kibo.channel.work import AWAY, Away, Halted
        if vars(self.task).get("_holding") is True:
            self.task._hold_forward(False)
        if self.client.front():
            return
        if vars(self.task).get("_took_over") is True:
            raise Away(AWAY)
        try:
            self.task._front()
        except ValueError as error:
            raise Halted(f"{error}，没有开打。请从任务栏切到游戏，再试一次。") from error

    def _abroad(self):
        """不是国服，或者说不准：没认出来的、游戏文件像外服的都算。"""
        return getattr(self.task, "_game_lang", None) != "zh-CN" or bool(server_trial.foreign(self.task))

    def _barred(self):
        """这个服为什么不许用快手打，许是空串。国服照旧。外服只许反复打奇波自己的手，字核过的服，点头、文件、画面都对得上；
        捡东西时还手、路上去抓、投卡的一律不许。拿起来的时候问一次，打着的时候每两秒又问一次。"""
        if not self._abroad():
            return ""
        return server_trial.why(self.task, self.job) if self.job == servers.HUNT and server_trial.real(self.task) in servers.HUNTED else _lang_refusal(self.task)

    def __enter__(self):
        from src.kibo.channel.work import Halted
        if why := self._barred():               # 快手不走 _execute，文件说的也要自己问
            raise Halted(f"{why}，没有开打。")
        if self.own:
            self.client.open()
        try:
            Thread(target=self._grab, daemon=True, name="fight-frames").start()
            self.aside(self.PAID_EVERY, self._paid)
            if not self.own:                    # 自己的桌面由输入口自己看着，一秒几十回
                self.aside(self.FRONT_EVERY, lambda frame, t: self._covered() and self._stop("游戏不在后台桌面的最前面了，已经停手。"))
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        self.over.set()
        try:
            self.release()
        finally:
            if self.own:
                self.client.close()

    # ---- 眼睛 ----

    def _grab(self):
        """一张接一张地取画面，每张先看战斗界面在不在。取不到就是没有新画面，循环自己会松手。"""
        told = False
        while not self.over.is_set():
            began = time.perf_counter()
            try:
                frame = self.task.executor.method.get_frame(busy_wait=.25)
                taken = max(began, time.perf_counter() - self.GRAB)
                ui = frame is not None and self.screen(frame)
            except Exception:
                logger.log(logging.DEBUG if told else logging.WARNING, "战斗时取画面出错", exc_info=True)      # 窗口没了会一直错，只大声说一次
                frame, told = None, True
            if frame is None:
                self.over.wait(.03)
                continue
            with self.news:
                self.last, self.asked = self.Shot(frame, taken, ui, began), began
                self.news.notify_all()

    def shot(self, after, wait):
        def fresh():
            return self.last is not None and self.last.t > after
        with self.news:
            newer = self.out is None and self.news.wait_for(fresh, wait)
        if self.out is not None:                # 不是停下来等人的事，整件都到此为止。等着的时候才看见的也算
            raise self.out
        return self.last if newer else None

    def aside(self, every, job):
        """别的线程里反复拿最新一帧做一件慢事。出了错记下来，接着做下一次。"""
        def run():
            seen, told = None, False
            while not self.over.is_set():
                shot = self.last
                if shot is not None and shot is not seen:
                    seen = shot
                    try:
                        job(shot.frame, shot.t)
                    except Exception:
                        logger.log(logging.DEBUG if told else logging.WARNING, "战斗时旁边的线程出错", exc_info=True)
                        told = True
                self.over.wait(every if seen else .02)
        Thread(target=run, daemon=True, name="fight-aside").start()

    def read(self, part):
        with self.reading:
            return self.hands.read(part)

    def read_name(self, part):
        """认一块名牌。有 asks 的，每一块都拿原字去问，答案留在 plain，打法照它定这一只打不打。按键提示那些不走这里：汉化没翻到的提示不是奇波的名字。"""
        if self.asks is None:
            return self.read(part)
        with self.reading:
            rows = self.hands.raw(part)
        self.plain = self.asks(rows)
        if self.plain:
            self.knows = True
        elif self.plain is False and not self.knows:
            self._stop("奇波的名字是日文的，一下都没打，已经停手。")
        return "".join(map(self.hands._named, rows))

    def odd_name(self, odd):
        """打法那边报来的：眼前有一只，名字怎么都没读懂（odd：是日文的），没打它。攒了几只就停手。"""
        if self.strange is not None and self.strange(odd):
            self._stop("好几只奇波的名字都看不懂，已经停手。")

    def _hold_off(self):
        """还不知道奇波的名字读不读得懂：这一下不发。等太久了停下来说一声，不站着白挨打。"""
        self.held_off = self.held_off or time.perf_counter()
        if time.perf_counter() - self.held_off > self.ASK_S:
            self._stop("一直没看清奇波的名字是不是简体中文，一下都没打，已经停手。请站到看得见奇波名字的地方，再点继续。")
        return False

    def boxes(self, part):
        with self.reading:
            return self.hands.boxes(part)

    def _covered(self):
        """游戏是不是被别的窗口盖住了。截图是按窗口抓的，盖住也照样有画面，按键却会打给前面那个窗口。助手没回话不算。"""
        return self.task.hwnd.info(refresh=True).get("foreground") is False

    def _paid(self, frame, t):
        """认一遍整屏的字。不对劲就当场松手、先不许按，再看几眼，一直这样才停下：左边任务里本来就可能写着「购买」，
        特效盖住小地图的那一眼会认不准是哪一屏。战斗界面都不在了，就不用再看。"""
        until = None
        while True:
            why, sure = self._wrong(frame)
            if self.over.is_set():              # 认一遍要一秒左右，这一场可能早结束了：松键会松掉下一件作业正按着的
                return
            self.wary = bool(why)
            if not why:
                return
            self.release()
            until = until or time.perf_counter() + (self.FAINT if sure is None else self.DOUBT)       # 从起疑那一刻算：认一遍也许就要一两秒，至少再看一眼新的
            if sure or time.perf_counter() > until:
                return self._stop(why)
            shot = self.shot(t, .3)
            frame, t = (frame, t) if shot is None else (shot.frame, shot.t)

    @staticmethod
    def _beside_the_tasks(boxes, frame):
        """去掉大世界左边任务那一栏里的字。付费的页面、弹出来的框都不会只写在那一小块里。"""
        from src.kibo.channel.scenes import TRACKER
        (h, w), (left, top, right, bottom) = frame.shape[:2], TRACKER
        inside = lambda box: left * w <= box.x + box.width / 2 <= right * w and top * h <= box.y + box.height / 2 <= bottom * h
        return [box for box in boxes if not inside(box)]

    def _wrong(self, frame):
        """这张画面上的字哪里不对，返回 (给用户的话, 是不是这一眼就定了；None 是多半认岔了，多看一阵)。认不成就当看到了付费的字：这一道关不能悄悄没了。"""
        from src.kibo.channel.work import SignedOut
        if self._left():                        # 他切走了，手已经松了：这时候去认字，框架会让这条线一直睡
            return "", False
        try:
            with self.reading:
                boxes = self.task.ocr(frame=frame)
            try:
                self.task._sent_out(boxes, frame)
            except SignedOut as out:
                self.out = out
                return str(out), True
            if self._abroad():                  # 外服照外服查：信用卡、外币的价钱国服那一份里没有。战斗界面还在的，照样不看左边任务那一栏。不许打的当场停
                if why := self._barred():
                    return f"{why}，已经停手。", True
                if protocol.foreign_paid(self._beside_the_tasks(boxes, frame) if self.screen(frame) else boxes, frame.shape[1::-1], server_trial.paid_in(self.task, self.job)):
                    return f"{protocol.PAYING}，已经停手，请你自己看一眼。", False
            else:
                hit = protocol.paid_screen(boxes)
                if hit and not self.tilt and self.screen(frame):          # 只管打斗（自动星结的 screen 是另一套把关）。战斗界面还在：左边那一栏任务写什么都有（「进行1次元素微粒转化」让狐狸尾巴挡住半截，认成了「2元」，整趟停下：20261229_192440 第 10 场），不看它
                    hit = protocol.paid_screen(self._beside_the_tasks(boxes, frame))
                if hit and not self.task._known(boxes, frame):
                    return f"画面上出现了「{hit}」，已经停手，什么都没点。", None if self.tilt and hit in ("￥", "¥") else not self.screen(frame)
            if not boxes and self.screen(frame):            # 闪白、过场里本来就没有字
                return "画面上一个字都认不出来，没法确认有没有付费画面，已经停手。", False
        except Exception:
            logger.warning("战斗时认整屏的字出错", exc_info=True)
            return "认不出画面上的字，没法确认有没有付费画面，已经停手。", False
        return "", False

    # ---- 手 ----

    def now(self):
        return time.perf_counter()

    def _left(self) -> bool:
        """自己的桌面上，他是不是切走了：输入口说作废了、游戏不在最前面，或者窗口最小化、出了屏幕，框架自己停了。"""
        return self.own and (self.client.away or not self.client.front()
                             or vars(self.task).get("_frame_paused") is not None and getattr(self.task.executor, "paused", False) is True)

    def _gone(self):
        from src.kibo.channel.work import AWAY
        self.away = True
        self._stop(AWAY)

    def stopped(self):
        from src.kibo.channel.work import Away, Halted
        if not self.why and self._left():       # 排在暂停前面：最小化的时候框架会停掉整个软件，那不是他按的
            self._gone()
        if not self.why:
            paused = getattr(self.task.executor, "blocked_by_pause", None)
            try:
                self.hands._mind()
            except Away:                        # 切走过又回来了的，也是
                self._gone()
            except Halted as halt:
                self.why = str(halt)
            else:
                if paused is not None and paused() or getattr(self.task, "paused", False) is True:      # 任务页的「暂停」只记在任务自己身上
                    self.why = "你按了暂停，已经停手。"
                elif self.held and time.perf_counter() - self.sent_at > self.ALIVE:
                    self._send("ping")
        return self.why

    def _may(self, name):
        shot = self.last
        return (not self.stopped() and not self.wary and shot is not None and time.perf_counter() - shot.t <= self.FRESH
                and (name in shot.ui if isinstance(shot.ui, (set, frozenset)) else bool(shot.ui)))

    def down(self, name, within=None):
        """按住。within：过了这么多秒还没真的按下去，就别按了，那时候画面已经不是刚才看的那张。
        取画面的那一头卡住过，到手的是老早以前的样子，带着 within 的也不按。"""
        limit = {} if within is None else {"expires": time.monotonic() + within}
        if limit and time.perf_counter() - self.asked > self.FRESH:
            return False
        if name not in self.keys:
            raise ValueError(f"战斗里不许发「{name}」")
        with self.hand:
            if not self._may(name) or limit and time.monotonic() >= limit["expires"]:
                return False
            if self.keys[name] in self.held:
                return True
            if self.asks is not None and not self.knows and name in self.hurts:
                return self._hold_off()
            self.held.add(self.keys[name])      # 先记下再发：发到一半出错，也知道要松哪个
            pressed = self._send("key_down", key=self.keys[name], **limit)
            if not pressed and not self.why:    # 助手说晚了，没有按
                self.held.discard(self.keys[name])
            return pressed

    def up(self, name):
        with self.hand:
            if self.keys[name] in self.held and self._send("key_up", key=self.keys[name]):
                self.held.discard(self.keys[name])

    def turn(self, degrees, up=0.):
        """镜头往右转、往上抬几度，返回转了几成：画面一花，把关会挡掉后面几下。"""
        if up and not self.tilt:
            raise ValueError("这时候不许抬头低头")
        moves = pieces(degrees * self.view.yaw, -up * self.view.pitch)
        for n, (dx, dy) in enumerate(moves):
            if not self._may("turn") or not self._send("move_relative", dx=dx, dy=dy):
                return n / len(moves)
            time.sleep(FRAME_S)
        return 1.

    def release(self):
        with self.hand:
            if self._send("release_all"):
                self.held.clear()

    def _stop(self, why):
        self.why = self.why or why
        self.release()

    def _send(self, cmd, **more):
        """发给助手。它回 error（没按成）、断了，都算出错：记下缘故、全部松开，不再按。带了时限、晚了没按的不算出错。"""
        if self.lost:
            return False
        try:
            reply = self.client.call(cmd, **more)
        except ChildInputAway:                  # 他切走了，这一下一定没发：不是助手出错，也没有说不准的
            self._gone()
            return False
        except ChildInputError as error:
            from src.kibo.game_launcher import try_again
            logger.warning("战斗时输入助手出错：%s %s", cmd, error)
            self.unsure = self.unsure or getattr(error, "sent", False)
            self.why = self.why or f"已经停手：{try_again(error)}"
            if cmd == "release_all":
                self.lost = True                # 连松键都发不出去就别再连了，每次要一两秒才报错。断开时助手自己会全部松开
            else:
                self.release()
            return False
        self.sent_at = time.perf_counter()
        return not (more.get("expires") and reply.get("late"))

    def say(self, text):
        """不走 _Hands.say：它顺手存一张大图，要几十毫秒。每场战斗自己有记录。"""
        self.hands.errand.said = text
        self.task.info_set("正在做", f"{self.hands.errand.title}：{text}")


class AIControlTask(AIControlMixin, BaseTask):
    ENTERS_GAME = True                      # 见 KiboRouteTask
    errand = None                           # 最近交代的一件作业

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "AI 操控通道"
        self.description = "允许本机 AI 截图、读取定位和操作游戏。"
        self.default_config.update({RISK: False, PAID: False, IDLE: 30, DIR: "user_data/ai_control", AUTO: False})
        self.config_description.update({RISK: "开启后本机程序可模拟键鼠。", PAID: "高风险：允许抽卡、充值和购买，可能消耗货币或真实资金。重启任务生效。",
                                        AUTO: "程序每次打开时，先把后台桌面里的游戏带进大世界，再打开 AI 通道；开始跑图等其他任务时自动让出，任务结束后再打开。"})

    def run_errand(self, name, **options):
        """用户在界面上交代一件作业，马上返回：空串是收下了，risk 没勾风险，busy 在忙别的，abroad 玩的是外服、做不了。不认得的抛 ValueError。
        通道开着就在里面做；没开就为这一件开起来，不收外面的命令，做完就关。
        号被退出来以后，用户亲手交代的，就算他又点了开始（kicked.py）。软件自己、外面的 AI 交代的，一律走 offer_errand。"""
        return self._take(name, options, kicked.go_on)

    def offer_errand(self, name, **options):
        """软件自己、外面的 AI 交代的。号被退出来、用户还没亲手再点开始的，不收，返回 held。别的和 run_errand 一样。"""
        return "held" if kicked.held() is not None else self._take(name, options)

    def _take(self, name, options, agreed=lambda going: None):
        from src.kibo.channel import work
        work.check(name, options)
        if self.config.get(RISK) is not True:
            return "risk"
        if self.errand is not None and self.errand.report is None or self._yield_control():
            return "busy"
        if name != "world" and self._only_home():
            return "abroad"
        errand = Errand(name, work.KINDS[name].title, options)
        agreed(lambda: errand.report is None or errand.report.text)         # 放行只管这一件。要赶在开始做之前：另一条线马上就去进游戏了
        self.errand, self._errand_alone = errand, not self.enabled
        if self._errand_alone:
            self._paused = False                # 上一件按过「暂停」的，框架不会清。留着的话，战斗一开打就停
            self.start()
        return ""

    @staticmethod
    def _only_home():
        """作业（看家园、换奇波、整理仓库、放生这些）外服一样都不做：进去了每按一下也会被 _may_act 拦下，不白开一趟。看的是现在开着的，没开着的看上回玩的。"""
        from src.kibo.game_launcher import playing
        return playing() in servers.NAMES

    def world_first(self):
        """游戏还没开，用户就点开了通道：先把游戏带进大世界，再收外面的命令。"""
        if self.errand is None or self.errand.report is not None:
            from src.kibo.channel import work
            self.errand = Errand("world", work.KINDS["world"].title)

    def _do_errand(self):
        """有交代下来还没做的就做掉。作业不看「允许操作氪金内容」：付费画面一律不碰。"""
        errand = self.errand
        if errand is None or errand.report is not None:
            return False
        errand.began = True
        from src.kibo.channel import work
        allowed, self.allow_paid, before = self.allow_paid, False, self.config.get(PAID)
        self._stopped_by = None                 # 上一件是凭哪一眼停的，跟这一件没关系
        self.log_info(f"开始：{errand.title}")
        try:
            hands = _Hands(self, errand)
            report = work.begin(errand.name, hands, errand.options)
            if isinstance(report, work.Report) and not report.ok and not errand.halt:
                report = hands.really(report)
            errand.report = replace(report, text=work.again(report.text) + errand.tail) if isinstance(report, work.Report) else report
            hands.shots.add(errand.said, hands.frame)
        finally:
            self.allow_paid = allowed and self.config.get(PAID) == before       # 做到一半用户改过，就听用户的
            self._close_errand(errand)
        return True

    def _close_errand(self, errand):
        """怎么结束都要有交代，不然界面会一直写着「正在做」。收的是哪一件要说清楚：这会儿界面可能已经交代了下一件。"""
        if errand.report is None:
            from src.kibo.channel import work
            errand.report = work.Report(False, f"「{errand.title}」没做：任务停了，或者别的任务要用游戏。{errand.tail}")
        self.info_set("正在做", "")
        self.info_set("作业结果", errand.report.text)
        self.log_info(errand.report.text, notify=True)

    def run(self):
        if self.config.get(RISK) is not True:
            self.log_info("请先勾选「我已了解键鼠模拟的封号风险」")
            self._drop_errand()
            return
        from src.kibo.stall_watch import control_turn
        try:
            with control_turn(self) as acquired:
                if not acquired or self._yield_control():
                    self.log_info("其他任务正在使用或释放按键，AI 通道先让出")
                    return
                self._serve_channel(vars(self).get("_errand_alone") is True)
        finally:
            self._drop_errand()

    def disable(self):
        """框架要先等到一张画面（用自己的桌面，还要等游戏切到前面）才叫 run()。这时候被停掉的，run() 不会再进来，要在这里替它交代：
        不然界面一直写着「正在停下」，下一件也接不了；不是用户叫停的，下回打开通道它还会自己做起来。"""
        super().disable()
        if self.errand is not None and not self.errand.began:
            self._drop_errand()

    def _drop_errand(self):
        """任务要退了：收下还没做的那件，说明没做。"""
        self._errand_alone = False
        if self.errand is not None and self.errand.report is None:
            self._close_errand(self.errand)

    def _take_back(self):
        """输入助手断过：等它接上，通道接着开着，不用人管。接不上就说清楚，返回 False，通道关掉。"""
        from src.kibo import helpers_alive
        self.held.clear()                       # 断的时候都松掉了
        try:
            self._ai_child.regain(self._check_owner)
        except ValueError:
            return True                         # 被叫停、要让出：回到循环里照平常收
        except helpers_alive.HelperGone as gone:
            self.log_info(str(gone), notify=True)
            return False
        self.log_info(helpers_alive.BACK)
        return True

    def _serve_channel(self, alone=False):
        """alone：只为做一件交代下来的作业，不开文件通道，做完就收。"""
        self._game_lang, self._met_home, self._server_proof = None, False, None
        vars(self).pop("_server_votes", None)
        from src.kibo import game_version
        from src.kibo.map_service import uses_child_session
        limit = protocol.number(self.config.get(IDLE), .01, 525600) * 60
        if self.config.get(AUTO) is True:
            limit = float("inf")  # 常开：只在其他任务开始时让出
        last_ping = 0.
        opened = False
        try:
            if uses_child_session():
                from src.kibo.camera_agent import ChildInputClient
                self._ai_child = ChildInputClient()
                info = self._ai_child.ensure()
                self.log_info(f"子会话模式：AI 通道键鼠走子会话输入助手（会话 {info.get('session')}）")
            if not self.enabled or self.exit_is_set() or self.config.get(RISK) is not True or self._yield_control():
                return
            self._server_asked = -math.inf
            self._ask_server()
            if alone:
                self.held, self.cache, self.allow_paid, self._ai_last = set(), None, False, time.monotonic()
            else:
                self.ai_open(self.config.get(DIR), self.config.get(PAID) is True)
                if kicked.pending() is not None:            # 停下的缘故用户听过了，又亲手打开的。软件自己打开的不会到这里：还拦着
                    if self._ai_child is not None:
                        self.world_first()      # 先把人带回大世界（那个框归它关），再收外面的命令
                    else:
                        kicked.entered()        # 游戏开在他自己的桌面上，软件不会替他登，打开了就算数
            opened = True
            while (self.enabled and not self.exit_is_set() and self.config.get(RISK) is True
                   and time.monotonic() - self._ai_last < limit):
                if self._yield_control():
                    self.log_info("其他任务开始，AI 通道先让出，任务结束后自动再打开")
                    break
                self._ask_server()              # 没人发命令也问：通道一直开着的，地图也照这个服的数字读
                if self._ai_child is not None and self._ai_child.lost and not self._take_back():
                    break
                if self._do_errand():
                    self._ai_last = time.monotonic()
                    continue
                if alone:
                    break
                if why := kicked.why():         # 外面的 AI 也不许把它登回去。开着没有用，用户亲手打开过再说
                    self.log_info(f"AI 通道先关掉。{why}", notify=True)
                    break
                op = self.ai_serve()
                if op == "stop":
                    break
                # 助手有键按着时 2 秒没命令会自动松开：按住期间每 0.5 秒 ping 一次保持。
                if self._ai_child is not None and self.held and time.monotonic() - last_ping > .5:
                    with suppress(ChildInputLost):          # 断了的，下一轮开头去接
                        self._ai_child.call("ping")
                    last_ping = time.monotonic()
                if op is None:
                    time.sleep(.08)
        finally:
            self._server_asked = None
            use_digits(game_version.server())
            try:
                if opened and alone:
                    self._release_all()
                elif opened:
                    self.ai_close()
            finally:
                if self._ai_child is not None:
                    client, self._ai_child = self._ai_child, None
                    try:
                        if opened:
                            client.call("release_all")
                    except Exception as error:
                        self.log_info(f"AI 通道关闭时子会话松键未确认（{type(error).__name__}）")
                        raise
                    finally:
                        client.close()
