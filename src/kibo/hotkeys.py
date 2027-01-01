"""停止、暂停用哪两个键：哪些能选、不能选的为什么、怎么写。不碰 Windows，不碰界面。约定见 docs/spec/hotkeys.md。

一个键写成 F9、Ctrl+Alt+K 这样，存文件、给人看都是这个写法。
"""
from __future__ import annotations

from src.kibo.channel.scenes import BANNED_KEYS

MODS = {"Ctrl": 2, "Alt": 1, "Shift": 4}                       # 先后就是写的先后；数是 RegisterHotKey 要的
FKEYS = tuple(f"F{n}" for n in range(1, 25))
LETTERS, DIGITS = tuple(map(chr, range(65, 91))), tuple("0123456789")
LONE = "Pause", "Scroll Lock"                                  # 平时没人用，单独一个就能选
PAGING = "Home", "End", "Page Up", "Page Down", "Insert"       # 加了 Alt 才能选
EDITING = "Left", "Right", "Up", "Down", "Backspace", "Delete", "Space", "Enter", "Tab", "Esc"        # 加什么都不行
CODES = {**{name: 0x70 + i for i, name in enumerate(FKEYS)}, **{name: ord(name) for name in (*LETTERS, *DIGITS)},
         "Pause": 0x13, "Scroll Lock": 0x91, "Home": 0x24, "End": 0x23, "Page Up": 0x21, "Page Down": 0x22, "Insert": 0x2D, "Left": 0x25, "Up": 0x26, "Right": 0x27, "Down": 0x28,
         "Backspace": 0x08, "Delete": 0x2E, "Space": 0x20, "Enter": 0x0D, "Tab": 0x09, "Esc": 0x1B, "Print Screen": 0x2C}
NAMES = {code: name for name, code in CODES.items()}
PLAIN = {name.lower(): name for name in CODES}
BREAK = 0x03                                                   # 按着 Ctrl 的时候，Pause、Scroll Lock 出来的是这个
DEFAULT_STOP, DEFAULT_PAUSE = "F9", ("F10", "F11")             # 暂停键的头一个被他的停止键占了，就用后一个
GAME = "F1", "F4", "F5"                                        # 游戏里的自动战斗、坐骑格、活动。F2、F3、F6 见 BANNED_KEYS
WINDOWS = {"Alt+Tab", "Alt+Esc", "Alt+F4", "Alt+Space", "Alt+Enter", "Ctrl+Esc", "Ctrl+Shift+Esc", "Ctrl+Alt+Delete", "Ctrl+Alt+Tab", "Alt+Shift+Tab", "Alt+Shift+Esc",
           "Ctrl+Pause", "Ctrl+Scroll Lock"}

mine = frozenset()      # 现在占着的两个，只写最后那个键、小写：f9、k。占键的那边写，接进来的 AI 要按键时看（ai_control.guard）


def split(key) -> tuple:
    """(按着的那几个, 最后那个)。写得不对的是 ((), "")。"""
    parts = [part.strip().lower() for part in key.split("+")] if isinstance(key, str) else []
    held = tuple(name for name in MODS if name.lower() in parts[:-1])
    return (held, PLAIN[parts[-1]]) if parts and parts[-1] in PLAIN and len(held) == len(parts) - 1 else ((), "")


def join(held, last: str) -> str:
    return "+".join((*(name for name in MODS if name in held), last))


def tidy(key) -> str:
    """统一成一种写法，不是一个键的是空的。"""
    held, last = split(key)
    return join(held, last) if last else ""


def code(key: str) -> tuple:
    """(按着的那几个加起来, 虚拟键码)，RegisterHotKey 要的那两个数。"""
    held, last = split(key)
    return sum(MODS[name] for name in held), CODES[last]


def named(vk: int) -> str:
    """虚拟键码叫什么，不认识的是空的。"""
    return NAMES.get(vk, "")


def ours(config=None) -> set:
    """软件自己会按的键，小写。照各处的键表取，别在这里手抄；config 是跑图任务的设置，「我改过游戏按键」在里面。"""
    from src.kibo import game_settings
    from src.kibo.battle import play
    from src.kibo.channel import scenes
    from src.tasks import capture_hands
    keys = {row[0] for table in (play.KEYS, scenes.KEYS, capture_hands.KEYS, game_settings.KEYS) for row in table.values()} | {name[-1] for name in game_settings.SWAPS}
    for name in ("前进键", "切人键"):
        keys |= {key.strip().lower() for key in str((config or {}).get(name) or "").split(",")}
    return {key for key in keys if key and not key.startswith("mouse_")}


def why_not(key: str, taken: str = "", config=None) -> str:
    """这个键为什么不能选，能选是空的。taken 是另一个键；config 同 ours。

    odd 不是能用的键   paid 会打开抽卡、商城   windows 归 Windows 管   ours 软件自己要按   game 游戏里要用
    typing 占了没法打字、翻页   daily 复制、粘贴这类天天在用   same 和另一个分不开"""
    held, last = split(key)
    if not last:
        return "windows" if isinstance(key, str) and "win" in key.lower().split("+") else "odd"
    key = join(held, last)
    if last.lower() in BANNED_KEYS:
        return "paid"
    if key in WINDOWS or last == "Print Screen":
        return "windows"
    if last in GAME and "Alt" not in held:
        return "game"
    if last not in FKEYS and last not in LONE:
        if last.lower() in ours(config):
            return "ours"
        if "Alt" not in held:
            return "daily" if "Ctrl" in held else "typing"
        if last in EDITING:
            return "daily"
    return "same" if last == split(taken)[1] else ""            # 软件按着 Ctrl 的时候，单按 F9 和 Ctrl+F9 分不出来，所以只比最后那个
