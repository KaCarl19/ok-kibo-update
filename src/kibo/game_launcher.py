"""子会话启动流程。画面判定与操作分开，键鼠由跑图任务发送。"""
from pathlib import Path
from threading import Lock
import time

RISK = "我已了解键鼠模拟的封号风险"
PAID = "允许处理氪金相关画面"
MONTHLY = "自动关闭每日月卡画面"
# 每日 04:00 已购月卡的领取动画只需点一下关闭（主人 2026-12-10）。出现这些词说明是购买/续费界面，一律不点。
BUY_WORDS = ("购买", "充值", "续费", "前往", "商城", "¥", "￥", "礼包", "首充")
LOCK = Lock()
GAME_NAMES = {"azurpromilia.exe", "azurpromiliajp.exe"}


class LaunchPaused(Exception):
    """结束本次准备，保留现场。"""


def decision(boxes, world, allow_paid=False, close_monthly=False):
    names = [box.name.replace(" ", "").strip() for box in boxes]
    text = "\n".join(names)  # 分隔各框，避免「10」+「元素…」拼出假价格。
    if any(word in text for word in ("密码", "验证码", "输入账号", "输入帐号", "输入手机号")):
        return "需要手动登录", None
    close = ("×", "✕", "关闭")
    # 大世界 HUD 已可见且没有弹窗按钮 → 就绪。任务栏文字（如「元素微粒转化」）不能当氪金词（2026-12-08 误判）。
    entry = ("点击进入", "进入游戏", "开始游戏", "点击进入游戏", "重新连接", "重新连接游戏")
    if world and not any(name in entry + ("×", "✕", "关闭") for name in names):
        return "就绪", None
    import re
    # 每日 04:00 月卡奖励「获得 … 点击下方空白处关闭」（2026-12-10 04:00 实拍）：开关打开且无购买字样时点下方空白处。Claude
    if (close_monthly and "获得" in text and "空白处关闭" in text and not any(w in text for w in BUY_WORDS)
            and not re.search(r"\d+(\.\d+)?\s*元(?![素纪单宵旦])", text)):
        from types import SimpleNamespace
        return "点击", SimpleNamespace(base=(1920, 1080), x=950, y=962, width=20, height=20, name="关闭获得奖励")
    if (any(word in text for word in ("充值", "购买", "月卡", "商城", "抽取", "祈愿", "礼包", "¥", "￥"))
            or re.search(r"\d+(\.\d+)?\s*元(?![素纪单宵旦])", text)):
        if (close_monthly and "月卡" in text and not any(w in text for w in BUY_WORDS)
                and not re.search(r"\d+(\.\d+)?\s*元(?![素纪单宵旦])", text)):
            # 只关闭：有关闭键点关闭键，没有就点画面上方空白处。Claude
            from types import SimpleNamespace
            box = next((b for n, b in zip(names, boxes) if n in close
                        and getattr(b, "y", 1e9) < 270 and getattr(b, "x", 0) > 1100
                        and getattr(b, "width", 99) < 90), None)  # 只认右上角的关闭键（1080p 坐标）
            return "点击", box or SimpleNamespace(base=(1920, 1080), x=960, y=120, width=20, height=20, name="关闭月卡画面")
        if not (allow_paid and "月卡" in text):
            return "遇到氪金画面", None
        targets = close
    elif "公告" in text:
        targets = close
    elif any(word in text for word in ("加载中", "正在加载", "连接中")):
        return "等待", None
    elif "世界地图" in text and "冒险地图" not in text:
        # 跨区切换途中重启会停在世界地图（2026-12-09 北京 15:26）：点右上角返回箭头。Claude
        from types import SimpleNamespace
        anchor = next((b for n, b in zip(names, boxes) if "世界地图" in n), None)
        if anchor is not None and getattr(anchor, "y", 0) < 200:
            return "点击", SimpleNamespace(base=(1920, 1080), x=1866, y=44, width=36, height=36, name="返回")
        return "未知", None
    elif "冒险地图" in text and "世界地图" not in text and "传送" in names:
        # 传送点详情面板挡住了右上角关闭键（2026-12-08 19:23 重启时卡住）：先点地图左侧空白处收起面板。Claude
        from types import SimpleNamespace
        return "点击", SimpleNamespace(base=(1920, 1080), x=420, y=560, width=20, height=20, name="收起传送面板")
    elif "冒险地图" in text and "世界地图" in text:
        # 上一轮跑图中途停止时地图可能还开着（2026-12-08 16:36 两次卡在这里）：点右上角关闭按钮。Claude
        from types import SimpleNamespace
        anchor = next((b for n, b in zip(names, boxes) if "冒险地图" in n), None)
        if anchor is not None and getattr(anchor, "y", 0) < 200:
            return "点击", SimpleNamespace(base=(1920, 1080), x=1846, y=27, width=36, height=36, name="关闭地图")
        return "未知", None
    else:
        targets = ("点击进入", "进入游戏", "开始游戏", "点击进入游戏", "重新连接", "重新连接游戏")
        if world and not any(name in targets for name in names):
            return "就绪", None
    for name, box in zip(names, boxes):
        if name in targets:
            return "点击", box
    return "未知", None


def game_path(manager):
    devices = list(manager.device_dict.values())
    paths = [manager.config.get("pc_full_path"), *(d.get("full_path") for d in devices)]
    for value in paths:
        if value:
            path = Path(value)
            if path.is_absolute() and path.name.lower() in GAME_NAMES and path.is_file():
                return path
    raise LaunchPaused("未找到设备记录的游戏程序路径")


def save_shot(frame):
    import cv2
    folder = Path("user_data/launch_shots")
    folder.mkdir(parents=True, exist_ok=True)
    ok, image = cv2.imencode(".jpg", frame)
    if ok:
        (folder / f"{time.time_ns()}.jpg").write_bytes(image.tobytes())


def prepare(manager, session, check, inspect, click, *, sleep=time.sleep):
    agent = manager.child_session_client()
    launched = False
    next_shot = 0
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        check()
        info = agent.call("window_info")
        if info.get("session") != session:
            raise LaunchPaused("子会话已切换")
        if not info["exists"]:
            if not launched:
                path = game_path(manager)
                agent.call("launch", path=str(path), cwd=str(path.parent))
                launched = True
        else:
            frame = agent.frame()
            if frame is not None:
                state, box = inspect(frame)
                if state == "就绪":
                    return
                if state not in ("等待", "未知", "点击"):
                    save_shot(frame)
                    raise LaunchPaused(state)
                if state == "未知" and time.monotonic() >= next_shot:
                    save_shot(frame)
                    next_shot = time.monotonic() + 15
                if box is not None and info.get("foreground"):
                    h, w = frame.shape[:2]
                    # decision 里写死的兜底坐标按 1920×1080 给出（base），按实际分辨率换算。Claude
                    bw, bh = getattr(box, "base", (w, h))
                    x, y = (box.x + box.width / 2) / bw, (box.y + box.height / 2) / bh
                    check()
                    fresh = agent.call("window_info")
                    if (0 < x < 1 and 0 < y < 1 and fresh.get("foreground")
                            and fresh.get("session") == session and fresh["hwnd"] == info["hwnd"]):
                        click(x, y)
        sleep(1.5)
    raise LaunchPaused("等待游戏进入大世界超时")
