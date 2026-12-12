"""仅在玩家主动开启并确认风险后接收本地 AI 命令。"""
import json
import os
import secrets
import time
from contextlib import ExitStack
from pathlib import Path

import cv2
import numpy as np
from ok import BaseTask

from src.kibo import ai_control as protocol
from src.kibo.game_locale import LocaleOCR, observe
from src.kibo.camera import move_mouse_relative, turn_steps

RISK = "我已了解键鼠模拟的封号风险"
PAID = "允许操作氪金内容"
IDLE = "无命令自动结束(分钟)"
DIR = "通道目录"
AUTO = "程序打开时自动打开 AI 通道"


def _lang_refusal(task):
    if getattr(task, "_game_lang", None) is None:
        return "还没从画面认出游戏语言（画面上没有可读文字），暂时 AI 操控只读"
    return "当前游戏语言的付费画面识别还没验证，AI 操控只读"


class AIControlMixin(LocaleOCR):
    """AI 命令处理；AIControlTask 单独运行，自动跑图任务也可在等待间隙顺带处理。"""

    _child_readonly = False
    _ai_child = None  # Claude 2026-12-08：子会话模式下 AI 通道的键鼠走子会话输入助手（只限游戏窗口内）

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
        h, w = crop.shape[:2]
        return f"{path} {w}x{h}", {"path": str(path), "width": w, "height": h}

    def _child_input(self, op, a, size):
        """子会话：只允许按键、相对移动、窗口内（0–1）点击/拖动；不支持滚轮、鼠标按住。"""
        w, h = size
        key = a.get("key", "left")
        if op == "key":
            self._ai_child.call("tap", key=key, seconds=a.get("duration", .05))
        elif op == "down":
            if key.startswith("mouse_"):
                raise ValueError("子会话不支持按住鼠标键")
            self.held.add(key)
            self._ai_child.call("key_down", key=key)
        elif op == "mouse":
            self._ai_child.call("move_relative", dx=int(a["dx"]), dy=int(a.get("dy", 0)))
        elif op == "click":
            if key != "left":
                raise ValueError("子会话只支持左键点击")
            self._ai_child.call("click", x=a["x"] / w, y=a["y"] / h)
        elif op == "drag":
            self._ai_child.call("drag", x1=a["x1"] / w, y1=a["y1"] / h, x2=a["x2"] / w, y2=a["y2"] / h,
                                seconds=a.get("duration", .5))
        else:
            raise ValueError(f"子会话不支持 {op}")

    def _input(self, op, a):
        key = a.get("key", "left")
        if op in ("key", "down") and not key.startswith("mouse_"):
            self.validate_key(key)
        if self._ai_child is not None:
            return self._child_input(op, a, self._ai_size)
        if op in ("click", "drag", "key", "down"):
            held = {"click": "mouse_" + key, "drag": "mouse_left"}.get(op, key)
            self.held.add(held)  # 即使框架在按下后抛错，也能补发释放。
        if op == "click":
            self.click(a["x"], a["y"], key=key)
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
            for dx in turn_steps(a["dx"], 1):
                move_mouse_relative(dx)
                time.sleep(.01)
            move_mouse_relative(0, a.get("dy", 0))
        if op in ("click", "drag", "key"):
            self.held.discard(held)

    def _execute(self, op, a, cid):
        if op in ("stop", "release_all"):
            self._release_all()
        elif op == "up":
            if getattr(self, "_game_lang", None) != "zh-CN":
                self._release_all()
                raise ValueError(_lang_refusal(self))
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
            if op in protocol.INPUT and getattr(self, "_game_lang", None) in ("ja", "zh-TW"):
                raise ValueError(_lang_refusal(self))
            if self._child_readonly:
                if op not in ("shot", "ocr"):
                    raise ValueError("子会话 AI 通道仅支持读取画面和定位")
            frame = self._frame()
            if op in ("shot", "ocr"):
                return self._read_image(op, a, frame, cid)
            h, w = frame.shape[:2]
            for field in ("x", "y", "x1", "y1", "x2", "y2"):
                if field in a:
                    a[field] = protocol.pixel(a[field], w if field.startswith("x") else h)
            boxes = None
            if (not self.allow_paid or getattr(self, "_game_lang", None) != "zh-CN"
                    or not np.array_equal(vars(self).get("_locale_frame"), frame)):
                boxes = self._boxes(frame)
                observe(self, [b.name for b in boxes])
            if getattr(self, "_game_lang", None) != "zh-CN":
                raise ValueError(_lang_refusal(self))
            if self._ai_child is None and not self.hwnd.is_foreground():
                self._front()
                boxes = self._boxes(self._frame(), fresh=True)
                if getattr(self, "_game_lang", None) != "zh-CN":
                    raise ValueError(_lang_refusal(self))
            if not self.allow_paid:
                point = (a["x1"], a["y1"]) if op == "drag" else (a["x"], a["y"]) if "x" in a else None
                protocol.guard(op, a, boxes, w, point, h)
            front = self._ai_child is not None or self.hwnd.is_foreground()
            if not self.enabled or self.exit_is_set() or not front:
                raise ValueError("任务已停止或游戏已失去焦点")
            self._ai_size = (w, h)
            self._input(op, a)
            if not self.allow_paid:
                time.sleep(.15)
                boxes = self._boxes(self._frame(), fresh=True)
                if hit := protocol.paid_screen(boxes):
                    self._release_all()
                    if self._ai_child is None and not self.hwnd.is_foreground():
                        raise ValueError("检测到氪金界面，失去焦点，无法退出")
                    if getattr(self, "_game_lang", None) != "zh-CN":
                        raise ValueError(_lang_refusal(self))
                    if not (op == "key" and a["key"] == "esc"):
                        self._input("key", {"key": "esc"})
                    self.cache = None
                    return f"检测到「{hit}」，已发送 Esc", {}
                if not boxes:
                    raise ValueError("输入已执行，随后未识别到文字")
        return "完成", {}

    def ai_open(self, folder, allow_paid=False):
        self.held, self.cache = set(), None
        self.allow_paid = allow_paid
        self.directory = (protocol.DEFAULT_DIR.parents[1] / folder).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self._ai_stack = ExitStack()
        self._ai_stack.enter_context(protocol.lock(self.directory / "server.lock"))
        try:
            self._ai_token = secrets.token_hex(32)
            self._ai_seen = set()
            self._ai_last = time.monotonic()
            (self.directory / "cmd.json").unlink(missing_ok=True)
            protocol.write_json(self.directory / "session.json",
                                dict(token=self._ai_token, pid=os.getpid(), started=protocol.now(),
                                     allow_paid=self.allow_paid,
                                     hwnd=self.hwnd.hwnd if not self._child_readonly and self.hwnd else 0))
        except Exception:
            self._ai_stack.close()
            raise

    def ai_close(self):
        if getattr(self, "_ai_stack", None) is None:
            return
        try:
            self._release_all()
        finally:
            (self.directory / "session.json").unlink(missing_ok=True)
            self.cache = None
            self._ai_stack.close()
            self._ai_stack = None

    def ai_serve(self):
        """处理至多一条命令：无命令返回 None，否则返回 op（"stop" 表示要求结束通道）。"""
        path = self.directory / "cmd.json"
        try:
            raw = path.read_bytes()
            path.unlink()
        except FileNotFoundError:
            return None
        except PermissionError:
            return None  # 客户端还在写（Windows 文件被占用）：下一轮再读
        if not raw:
            return None
        cmd, op, cid = {}, None, None
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("命令必须为对象")
            cmd = parsed
            cid = cmd.get("id") if type(cmd.get("id")) is int else None
            op, args = protocol.validate(cmd, self._ai_token)
            if cid in self._ai_seen:
                raise ValueError("命令编号重复")
            self._ai_seen.add(cid)
            self._ai_last = time.monotonic()
            msg, data = self._execute(op, args, cid)
            ok = True
        except Exception as error:
            if op is not None:
                self._release_all()
            ok, msg, data = False, str(error), {}
        if self.allow_paid:
            msg += "（已允许氪金）"
        result = dict(id=cid, ok=ok, msg=msg, t=time.time(), **data)
        params = {k: v for k, v in cmd.items() if k not in ("id", "op", "token")}
        with (self.directory / "log.jsonl").open("a", encoding="utf8") as log:
            log.write(json.dumps(dict(time=protocol.now(), op=cmd.get("op"), params=params, result=result),
                                 ensure_ascii=False) + "\n")
        protocol.write_json(self.directory / "result.json", result)
        return "stop" if ok and op == "stop" else (op or "invalid")


class AIControlTask(AIControlMixin, BaseTask):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "AI 操控通道"
        self.description = "允许本机 AI 截图、读取定位和操作游戏。"
        self.default_config.update({RISK: False, PAID: False, IDLE: 30, DIR: "user_data/ai_control", AUTO: False})
        self.config_description.update({RISK: "开启后本机程序可模拟键鼠。", PAID: "高风险：允许抽卡、充值和购买，可能消耗货币或真实资金。重启任务生效。",
                                        AUTO: "程序每次打开、游戏进入大世界后自动打开 AI 通道；开始跑图等其他任务时自动让出，任务结束后再打开。"})

    def run(self):
        if self.config.get(RISK) is not True:
            self.log_info("请先勾选「我已了解键鼠模拟的封号风险」")
            return
        self._game_lang = None
        vars(self).pop("_server_votes", None)
        from src.kibo.map_service import uses_child_session
        if uses_child_session():
            from src.kibo.camera_agent import ChildInputClient
            client = ChildInputClient()
            info = client.ensure()
            self._ai_child = client
            self.log_info(f"子会话模式：AI 通道键鼠走子会话输入助手（会话 {info.get('session')}）")
        limit = protocol.number(self.config.get(IDLE), .01, 525600) * 60
        if self.config.get(AUTO) is True:
            limit = float("inf")  # 常开：只在其他任务开始时让出
        self.ai_open(self.config.get(DIR), self.config.get(PAID) is True)
        last_ping = 0.
        try:
            while self.enabled and not self.exit_is_set() and time.monotonic() - self._ai_last < limit:
                if any(t is not self and t.enabled for t in list(getattr(vars(self).get("executor"), "onetime_tasks", ()))):
                    self.log_info("其他任务开始，AI 通道先让出，任务结束后自动再打开")
                    break
                op = self.ai_serve()
                if op == "stop":
                    break
                # 助手有键按着时 2 秒没命令会自动松开：按住期间每 0.5 秒 ping 一次保持。
                if self._ai_child is not None and self.held and time.monotonic() - last_ping > .5:
                    self._ai_child.call("ping")
                    last_ping = time.monotonic()
                if op is None:
                    time.sleep(.08)
        finally:
            try:
                self.ai_close()
            finally:
                if self._ai_child is not None:
                    try:
                        self._ai_child.call("release_all")
                    finally:
                        self._ai_child.close()
                        self._ai_child = None
