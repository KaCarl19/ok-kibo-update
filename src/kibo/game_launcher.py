"""子会话启动流程。画面判定与操作分开，键鼠由跑图任务发送。"""
from pathlib import Path
from threading import Lock
import time

from src.kibo.game_locale import GAME_EXES, PAID_WORDS, PRICE, canonical, detect, game_exe

RISK = "我已了解键鼠模拟的封号风险"
PAID = "允许处理氪金相关画面"
MONTHLY = "自动关闭每日月卡画面"
# 每日 04:00 已购月卡的领取动画只需点一下关闭（主人 2026-12-10）。出现这些词说明是购买/续费界面，一律不点。
BUY_WORDS = tuple(w for w in PAID_WORDS if w != "月卡") + ("前往",)
LOCK = Lock()


class LaunchPaused(Exception):
    """结束本次准备，保留现场。"""


WORLD_WORDS = ("编队", "骑乘", "开启骑乘轮盘", "星结奇波", "唤回奇波", "动作表情")


def world_text(names):
    """技能栏被跟随的奇波或景物挡住时（2026-12-10 实测卡 3 分钟），用大世界界面才有的文字判断：
    右侧「编队 / 骑乘 / 开启骑乘轮盘 / 星结奇波 / 动作表情」至少认出三项。只读画面文字。
    不看左上角 Esc：实测会被读成「Eso」。"""
    names = [canonical(name).replace(" ", "").strip() for name in names]
    return sum(any(word in name for name in names) for word in WORLD_WORDS) >= 3


# Esc 主菜单底部的固定入口（OCR 名字两端的「·」已去掉）。Claude
MENU_WORDS = ("帮助", "心得", "家园中枢", "家园", "背包", "星临图志", "星源之庭", "成就")

# 标题画面进入按钮：现版本是「开始旅程」。Claude
ENTRY_WORDS = ("点击进入", "进入游戏", "开始游戏", "点击进入游戏", "开始旅程", "重新连接", "重新连接游戏")


def decision(boxes, world, allow_paid=False, close_monthly=False, *, lang=None):
    languages = {detect(b.name) for b in boxes}
    foreign = lang in ("ja", "zh-TW") or bool(languages.intersection(("ja", "zh-TW")))
    # 标题按钮前后有装饰点，OCR 会读成「·开始旅程」（2026-12-10 1.0.4 实测停在标题画面）。Claude
    names = [canonical(box.name).replace(" ", "").strip().strip("·•∙.。・-—") for box in boxes]
    text = "\n".join(names)  # 分隔各框，避免「10」+「元素…」拼出假价格。
    if any(word in text for word in ("密码", "验证码", "输入账号", "输入帐号", "输入手机号")):
        return "需要手动登录", None
    close = ("×", "✕", "关闭")
    # 大世界 HUD 已可见且没有弹窗按钮 → 就绪。任务栏文字（如「元素微粒转化」）不能当氪金词（2026-12-08 误判）。
    entry = ENTRY_WORDS
    # 大世界就绪只是不点击，任务栏/活动文字含付费词也照旧判就绪（2026-12-08 误判过），付费词只拦后面的点击分支。Claude
    if world and not any(name in entry + close for name in names):
        return "就绪", None
    paid = PRICE.search(text) or any(w in text for w in PAID_WORDS)
    if foreign:
        return ("遇到氪金画面" if paid else "请手动把游戏开到大世界后再开始跑图"), None
    # 每日 04:00 月卡奖励「获得 … 点击下方空白处关闭」（2026-12-10 04:00 实拍）：开关打开且无购买字样时点下方空白处。Claude
    if (close_monthly and "获得" in text and "空白处关闭" in text and not any(w in text for w in BUY_WORDS)
            and not PRICE.search(text)):
        from types import SimpleNamespace
        return "点击", SimpleNamespace(base=(1920, 1080), x=950, y=962, width=20, height=20, name="关闭获得奖励")
    # Esc 主菜单：底部一排固定入口，右侧有「商城」入口按钮但不是购买画面。只点右上角 ✕ 关掉（1080p 约 1868,44）。
    # 2026-12-10 实测：轮盘误判后按 Esc 打开了主菜单，被当成氪金画面停了整轮。有价格/购买/充值字样仍按氪金画面处理。Claude
    if (sum(word in names for word in MENU_WORDS) >= 4
            and not any(word in text for word in PAID_WORDS if word != "商城")
            and not PRICE.search(text)):
        from types import SimpleNamespace
        return "点击", SimpleNamespace(base=(1920, 1080), x=1850, y=26, width=36, height=36, name="关闭主菜单")
    if paid:
        if (close_monthly and "月卡" in text and not any(w in text for w in BUY_WORDS)
                and not PRICE.search(text)):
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
        targets = ENTRY_WORDS
        if world and not any(name in targets for name in names):
            return "就绪", None
    for name, box in zip(names, boxes):
        if name in targets:
            return "点击", box
    if not world and targets == ENTRY_WORDS and title_screen(text):
        # 「开始旅程」是发光白字，背景是动画，OCR 常常读不到（2026-12-10 实测 4 帧里只读到 1 次）。
        # 认出标题画面固定的版权行后点按钮的位置（1080p 下约 960,884）。Claude
        from types import SimpleNamespace
        return "点击", SimpleNamespace(base=(1920, 1080), x=930, y=870, width=60, height=28, name="开始旅程")
    return "未知", None


def title_screen(text):
    """标题画面：底部版权行和左上角版本号（不含氪金词，前面已排除）。"""
    return sum(word in text for word in ("游戏著作权人", "ICP备", "AppVer", "适龄提示")) >= 2


def _game_in(folder, depth=2):
    folder = Path(folder)
    if not folder.is_dir():
        return None
    for level in range(depth + 1):
        for path in sorted(folder.glob("/".join(["*"] * level + ["*.exe"]))):
            if game_exe(path.name):
                return path
    return None


def installed_games(read_uninstall=None):
    """从卸载信息找已安装的游戏（只读注册表）。返回 [(游戏 exe, 是否官方启动器版)]，官方版在前。
    新装的 ok 没连过游戏，设备里没有路径（2026-12-10 测试安装实测「未找到设备记录的游戏程序路径」）。Claude"""
    rows = (read_uninstall or _read_uninstall)()
    official, other = [], []
    for name, location, icon, uninstall in rows:
        text = f"{name}{location}{icon}{uninstall}"
        if not any(word in text for word in ("蓝色星原", "AzurPromilia")):
            continue
        if icon and Path(icon.split(",")[0].strip('"')).name.lower() == LAUNCHER_NAME:
            root = Path(location) if location else Path(icon.strip('"')).parent.parent
            game = _game_in(root)
            if game is not None:
                official.append((game, True))
        elif uninstall:
            folder = Path(uninstall.strip('"').split('" ')[0]).parent
            game = _game_in(folder, 0)
            if game is not None:
                other.append((game, False))
    seen, result = set(), []
    for game, is_official in official + other:
        if str(game).lower() not in seen:
            seen.add(str(game).lower())
            result.append((game, is_official))
    return result


def _read_uninstall():
    import winreg
    rows = []
    keys = ((winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"))
    for hive, path in keys:
        try:
            root = winreg.OpenKey(hive, path)
        except OSError:
            continue
        with root:
            for i in range(winreg.QueryInfoKey(root)[0]):
                try:
                    with winreg.OpenKey(root, winreg.EnumKey(root, i)) as key:
                        def value(name):
                            try:
                                return str(winreg.QueryValueEx(key, name)[0])
                            except OSError:
                                return ""
                        rows.append((value("DisplayName"), value("InstallLocation"),
                                     value("DisplayIcon"), value("UninstallString")))
                except OSError:
                    continue
    return rows


def game_path(manager, find_installed=installed_games):
    devices = list(manager.device_dict.values())
    paths = [manager.config.get("pc_full_path"), *(d.get("full_path") for d in devices)]
    for value in paths:
        if value:
            path = Path(value)
            if path.is_absolute() and game_exe(path.name) and path.is_file():
                return path
    try:
        found = find_installed()
    except Exception:
        found = []
    for game, official in found:
        if official and launcher_path(game) is not None:
            return game
    if found:
        raise LaunchPaused("只找到 WeGame 版游戏：请先在 WeGame 里启动游戏并进入大世界，再开跑")
    raise LaunchPaused("没找到游戏：请先用官方启动器打开一次游戏并进入大世界，再开跑")


# 游戏要求从官方启动器启动（直接运行 exe 会提示「请使用启动器启动游戏」，主人 2026-12-10：不能绕过启动器）。
LAUNCHER_NAME = "launcher.exe"
LAUNCHER_WINDOW = {"exe": [LAUNCHER_NAME], "hwnd_class": "Chrome_WidgetWin_1", "title": None}
GAME_WINDOW = {"exe": GAME_EXES, "hwnd_class": "UnityWndClass", "title": None}
START_WORDS = ("启动游戏", "开始游戏")
UPDATE_WORDS = ("更新", "下载", "修复", "安装", "暂停")


def launcher_path(game):
    """游戏目录旁边的官方启动器，如 H:\\AzurPromilia\\1.0.2.2\\launcher.exe（多个版本取最新）。"""
    game = Path(game)
    roots = [game.parent.parent, game.parent]
    found = [p for root in roots for p in [root / LAUNCHER_NAME, *root.glob(f"*/{LAUNCHER_NAME}")] if p.is_file()]
    if not found:
        return None
    return max(found, key=lambda p: p.stat().st_mtime)


def launcher_decision(names):
    """启动器画面：只在认到「启动游戏」按钮时点击；需要更新/下载时不点，交给玩家。"""
    if any(detect(name) in ("ja", "zh-TW") for name in names):
        return "手动"
    text = "\n".join(canonical(name) for name in names)
    if PRICE.search(text) or any(word in text for word in PAID_WORDS):
        return "手动"
    if any(name in START_WORDS for name in names):
        return "启动"
    if "运行中" in text or "游戏中" in text:
        return "运行中"
    if any(word in text for word in UPDATE_WORDS):
        return "更新"
    return "等待"


def start_via_launcher(agent, game, read_text, check, press=None, *, sleep=time.sleep, timeout=150, language=None):
    """打开官方启动器，认到「启动游戏」后交给 press(x, y) 点击（键鼠由跑图任务发送），等到游戏窗口出现。
    press 为 None（未勾选键鼠风险确认）时不点，提示玩家自己点。"""
    if game_exe(Path(game).name) and Path(game).name.lower() != GAME_EXES[0].lower():
        raise LaunchPaused("请手动把游戏开到大世界后再开始跑图")
    path = launcher_path(game)
    if path is None:
        raise LaunchPaused("未找到游戏启动器 launcher.exe，请先用启动器打开游戏")
    deadline = time.monotonic() + timeout
    opened = clicked = False
    update_since = None
    try:
        while time.monotonic() < deadline:
            check()
            agent.call("configure", window=GAME_WINDOW)
            if agent.call("window_info").get("exists"):
                return True
            agent.call("configure", window=LAUNCHER_WINDOW)
            info = agent.call("window_info")
            if not info.get("exists"):
                if not opened:
                    agent.call("launch", path=str(path), cwd=str(path.parent))
                    opened = True
            else:
                frame = agent.frame()
                boxes = read_text(frame) if frame is not None else ()
                names = [b.name.replace(" ", "").strip() for b in boxes]
                if language and language() in ("ja", "zh-TW"):
                    raise LaunchPaused("请手动把游戏开到大世界后再开始跑图")
                state = launcher_decision(names)
                if state == "手动":
                    raise LaunchPaused("请手动把游戏开到大世界后再开始跑图")
                if state == "更新":
                    update_since = update_since or time.monotonic()
                    if time.monotonic() - update_since > 20:
                        if frame is not None:
                            save_shot(frame)
                        raise LaunchPaused("启动器需要更新或下载游戏，请手动在启动器里完成后再开跑")
                else:
                    update_since = None
                if state == "启动" and not clicked:
                    if press is None:
                        raise LaunchPaused("已打开游戏启动器，请点「启动游戏」")
                    boxes = [b for b in boxes if b.name.replace(" ", "").strip() in START_WORDS]
                    if boxes:
                        box = boxes[0]
                        check()
                        press(int(box.x + box.width / 2), int(box.y + box.height / 2))
                        clicked = True
                        sleep(5)
            sleep(2)
        raise LaunchPaused("启动器没有启动游戏，请手动点「启动游戏」")
    finally:
        agent.try_call("configure", window=GAME_WINDOW)


def save_shot(frame):
    import cv2
    folder = Path("user_data/launch_shots")
    folder.mkdir(parents=True, exist_ok=True)
    ok, image = cv2.imencode(".jpg", frame)
    if ok:
        (folder / f"{time.time_ns()}.jpg").write_bytes(image.tobytes())


def prepare(manager, session, check, inspect, click, *, read_text=None, press_launcher=None, sleep=time.sleep,
            notify=None, language=None):
    agent = manager.child_session_client()
    launched = False
    next_shot = 0
    next_note = time.monotonic() + 10
    deadline = time.monotonic() + 180
    next_front_note = 0
    while time.monotonic() < deadline:
        check()
        info = agent.call("window_info")
        if info.get("session") != session:
            raise LaunchPaused("子会话已切换")
        if not info["exists"]:
            if not launched:
                if language and language() in ("ja", "zh-TW"):
                    raise LaunchPaused("请手动把游戏开到大世界后再开始跑图")
                if read_text is None:
                    raise LaunchPaused("请先用启动器打开游戏")
                start_via_launcher(agent, game_path(manager), read_text, check, press_launcher, sleep=sleep, language=language)
                launched = True
                continue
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
                if notify is not None and time.monotonic() >= next_note:
                    notify("还没认出大世界画面：请关掉菜单/地图/对话，回到能看到小地图的大世界（最多等 3 分钟）")
                    next_note = time.monotonic() + 30
                if box is not None and not info.get("foreground"):
                    # 启动器拉起游戏后，子会话前台常常还是启动器：游戏不在前台就不点，先把游戏窗口放到前台。Claude
                    agent.try_call("front")
                    if notify is not None and time.monotonic() >= next_front_note:
                        notify(f"游戏窗口不在前台，先切到前台再点「{getattr(box, 'name', '')}」")
                        next_front_note = time.monotonic() + 30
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
                        if notify is not None and getattr(box, "name", "") == "开始旅程":
                            notify("在标题画面点「开始旅程」")
        sleep(1.5)
    raise LaunchPaused("等待游戏进入大世界超时")
