"""本地 AI 通道的文件协议和付费保护。此模块不发送输入。"""
import json
import math
import re
import secrets
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.kibo.channel.scenes import BANNED_KEYS, MENU_PAID, PAID, PAID_TITLES, TITLE_ZONE
from src.kibo.game_locale import JAPANESE_PAID, PAID_WORDS as WORDS, PRICE, canonical

DEFAULT_DIR = Path(__file__).resolve().parents[2] / "user_data" / "ai_control"
DEFAULT_TIMEOUT = 20
RELEASE_OPS = {"up", "release_all", "stop"}
FIELDS = {
    "shot": ("region?", "w?"), "ocr": ("region?",), "state": (),
    "click": ("x", "y", "key?"), "move": ("x", "y"),
    "drag": ("x1", "y1", "x2", "y2", "duration?"),
    "scroll": ("x", "y", "count"), "mouse": ("dx", "dy?"),
    "key": ("key", "duration?"), "down": ("key",), "up": ("key",),
    "wait": ("seconds",), "release_all": (), "stop": (),
}
INPUT = {"click", "move", "drag", "scroll", "key", "down", "mouse", "card_page"}
BUTTONS = {"left", "right", "middle"}
PAID_KEYS = set(BANNED_KEYS)  # 在大世界会直接打开通行证、抽卡、商城。
# 抽卡在游戏里叫「观测」，通行证叫「普罗米利亚游记」，月卡叫「飞信订约」，WORDS 里都没有。这些词只在付费页面上出现，动手之前也拦。
PAGE_WORDS = tuple(word for word in PAID if word not in WORDS)
DRAW = re.compile(r"观测[\d一二三五十]{1,3}次")  # 抽一次、抽十次的按钮，数字写法不固定
# 日服「游记等级提升」写成「レベルアップ」，和角色升级一个字不差，分不清是哪一页：整块字就是它的，动手之前一律拦
JAPANESE_ALONE = ("レベルアップ",)

def now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def retry_busy(action, *args, **kwargs):
    """Windows 读句柄可能暂时禁止替换/删除。共尝试至多 9 次，退避合计 0.635 秒。"""
    for delay in (.005, .01, .02, .04, .08, .12, .16, .2):
        try:
            return action(*args, **kwargs)
        except PermissionError:
            time.sleep(delay)
    return action(*args, **kwargs)


def write_json(path, value):
    f = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf8")
    tmp = Path(f.name)
    try:
        with f:
            json.dump(value, f, ensure_ascii=False, allow_nan=False)
        retry_busy(tmp.replace, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except PermissionError:
            pass  # 临时文件清理不能掩盖投递状态。


@contextmanager
def lock(path):
    """进程退出时操作系统自动释放字节锁。"""
    import msvcrt
    with path.open("a+b") as f:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise BlockingIOError("通道正忙") from None
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def number(value, low, high):
    if type(value) not in (int, float) or not low <= value <= high or not math.isfinite(value):
        raise ValueError("数值超出范围")
    return value


def validate(cmd, token, *, guarded=False):
    supplied = cmd.get("token")
    if not isinstance(supplied, str) or not secrets.compare_digest(supplied.encode(), token.encode()):
        raise ValueError("会话令牌不匹配")
    if type(cmd.get("id")) is not int or not 0 < cmd["id"] < 2**128:
        raise ValueError("命令编号无效")
    op = cmd.get("op")
    if op == "card_page" and guarded is True:
        if set(cmd) != {"token", "id", "op"}:
            raise ValueError("左栏核对不接受坐标或滚轮参数")
        return op, {}
    if op not in FIELDS:
        raise ValueError("未知命令")
    fields = FIELDS[op]
    args = {k: v for k, v in cmd.items() if k not in ("op", "id", "token")}
    if args.keys() - {k.rstrip("?") for k in fields} or any(k not in args for k in fields if not k.endswith("?")):
        raise ValueError("参数缺失或包含未支持的参数")
    for k, v in args.items():
        if k == "key":
            if not isinstance(v, str) or not re.fullmatch(r"[a-z0-9_]{1,24}", v) or (op == "click" and v not in BUTTONS):
                raise ValueError("无效按键")
            if v.startswith("mouse_") and (op not in ("down", "up") or v[6:] not in BUTTONS):
                raise ValueError("无效鼠标按键")
        elif k == "region":
            if not isinstance(v, list) or len(v) != 4:
                raise ValueError("区域需要四个坐标")
            for n in v:
                number(n, 0, 65535)
        elif k in ("duration", "seconds"):
            number(v, 0, 60 if k == "seconds" else 5)
        elif k in ("count", "dx", "dy", "w"):
            if type(v) is not int:
                raise ValueError("需要整数")
            number(v, 1 if k == "w" else -8192, 8192)
        else:
            number(v, 0, 65535)
    return op, args


def pixel(v, size, edge=False):
    p = round(v * size) if v <= 1 else round(v)
    if p > size or (v > 1 and p == size and not edge):
        raise ValueError("坐标超出画面")
    return min(size if edge else size - 1, p)


def in_zone(box, size, zone):
    """这块字的中心在不在画面的这一块里。zone 是左、上、右、下，0–1。"""
    left, top, right, bottom = zone
    return left <= (box.x + box.width/2) / size[0] <= right and top <= (box.y + box.height/2) / size[1] <= bottom


def near(box, x, y, width):
    """这个位置是不是点在这块字上，或者紧挨着它。"""
    pad = width * 120 / 2560
    return box.x-pad <= x <= box.x+box.width+pad and box.y-pad <= y <= box.y+box.height+pad


def paid_screen(boxes, *, near_entry=False, size=None):
    """画面上有没有付费的字，有就返回是哪个。near_entry 是动手之前用的，放过主菜单上本来就有的「商城」「观测」「游记」；
    给了画面大小 size，才分得清那是入口还是页面标题。"""
    names = ["".join(canonical(b.name).split()) for b in boxes]
    text = "".join(names)
    raw = "".join("".join(b.name.split()) for b in boxes)
    for word in JAPANESE_PAID:
        if word in raw:
            return word
    for word in ("支付", "购买", "充值", "储值", *JAPANESE_PAID, *PAGE_WORDS):
        if word in text:
            return word
    match = PRICE.search(text) or DRAW.search(text)
    if match:
        return match.group()
    if alone := next((name for name in names if name in JAPANESE_ALONE), None):
        return alone
    hit = None if near_entry else next((word for word in WORDS if word in text), None)
    entry = MENU_PAID if near_entry else ()
    return hit or next((name for b, name in zip(boxes, names) if name in PAID_TITLES
                        and (name not in entry or size and in_zone(b, size, TITLE_ZONE))), None)


def paid_entry(name):
    """这一块字是不是付费入口：带付费词，或者整块就是抽卡、通行证这类页面的名字。"""
    name = "".join(canonical(name).split())
    word = next((word for word in (*WORDS, *PAGE_WORDS) if word in name), None)
    return word or (name if name.removeprefix("前往") in PAID_TITLES else None)


# 主菜单（Esc）右侧轮换横幅（如「星临旅记」「桃笺为契」）多为卡池/活动入口，文字不固定，整块拦截。
MENU_BANNER = (0.70, 0.60, 1.0, 0.77)  # 相对坐标：左、上、右、下


def main_menu(boxes):
    text = "".join("".join(canonical(b.name).split()) for b in boxes)
    return "商城" in text and "委托" in text


def guard(op, args, boxes, width, point=None, height=None, known=False):
    """这一下能不能发，不能就抛 ValueError。known：外面已经认准是哪一屏、不是付费画面（见 channel/pages.py），
    整屏的字就不再一票否决，只看点的地方：背包有「礼包」这一类，大世界左侧的任务会写「购买」，主菜单一直有「商城」。"""
    if op == "key" and args["key"] == "esc":
        return
    hit = None if known else paid_screen(boxes, near_entry=True, size=height and (width, height))
    if hit:
        raise ValueError(f"氪金界面，命中「{hit}」")
    if not boxes:
        raise ValueError("未识别到文字，无法确认输入安全")
    if args.get("key") in PAID_KEYS:
        raise ValueError("氪金快捷键已拦截")
    if op == "down" and args["key"].startswith("mouse_"):
        for b in boxes:
            if word := paid_entry(b.name):
                raise ValueError(f"鼠标按住位置未知，屏幕含「{word}」")
    if point and height and main_menu(boxes):
        left, top, right, bottom = MENU_BANNER
        if left * width <= point[0] <= right * width and top * height <= point[1] <= bottom * height:
            raise ValueError("主菜单横幅（卡池/活动入口）已拦截")
    if point:
        for b in boxes:
            if near(b, *point, width) and (word := paid_entry(b.name)):
                raise ValueError(f"操作位置靠近「{word}」")
