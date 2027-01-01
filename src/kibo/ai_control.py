"""本地 AI 通道的文件协议和付费保护。此模块不发送输入。"""
import json
import math
import re
import secrets
import tempfile
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

from src.kibo import hotkeys
from src.kibo.channel.scenes import BANNED_KEYS, MENU_PAID, PAID, PAID_TITLES, TITLE_ZONE
from src.kibo.game_locale import JAPANESE_PAID, PAID_WORDS as WORDS, PRICE, canonical
from src.kibo.servers import JA, KO, MADE, NOT_MADE, TW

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

# 外服付费的字，照官方原文收的，人工核过：(按含有的，可以是式子, 只认整块的)。和国服写得一样的不用收，转成国服的字以后照查。
# 不能单收的：日文「契約」任务里到处是，募集 是主菜单上的「集结」
RAW_PAID = {
    TW: (("購買", "購入", "儲值", "首儲", "課金", "決濟", "付款", "訂閱", "限購", "禮包", "通行證", "簽訂", "飛信訂約", "契約特典", "單次觀測", "定向觀測", "結帳"),
         ("觀測", "遊記", "星願家居", "星願家私", "角色造型", "角色裝扮", "星臨者造型", "星臨者裝扮", "奇波裝扮", "主角時裝")),
    JA: (("購入", "決済", "决济", "支払", "クレジットカード", "契约特典", "抽選券", "課金", "有償", "チャージ", "ガチャ", "スカウト", "ショップ", "パック", "プレミアム", "マンスリー",
          "月パス", "月額パス", "月間パス", "上級パス", "豪華パス", "パス経験値", "漫遊記", "伝書契約", "契約特典", "契約後", "契約の残り日数", "観測特典", "観測結果", "単発観測", "追憶観測",
          r"\d+回の?観測", r"期間限定:\d", "注文番号", "注文情報", "注文キー", "商品情報を取得", "募集はまだ", "募集中では"),
         ("観測", "契約", *JAPANESE_ALONE))}
MENU_ENTRY = {*MENU_PAID, "觀測", "遊記", "ショップ", "観測", "漫遊記"}        # 主菜单上「商城」「观测」「游记」的入口，整块字才算
COSTS = {TW: ("消耗", "原初之流", "花費"), JA: ("消費", "原初の潮")}      # 写着要花东西的字，去掉空白再比
PAY_PAGE = re.compile(r"信用卡|(?:TWD|HKD|JPY)\d", re.I)       # 另外弹出来的付款页上才有，价钱的写法在 PRICE 里没有。国服不查这几个
PAYING, NO_WORDS = "画面上有要花钱的字，软件没有碰它", "这个服的字还没有对照表，先不动手"


class Paying(ValueError):
    """外服画面上有要花钱的字：手已经松了，整趟到此为止，Esc 也不替他按。"""


_KANA = str.maketrans("力一工口二ブボツヤユヨ", "カーエロニプポッャュョ")          # 日文里常互相读错的，比之前并成一个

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
    hit = hit or next((name for b, name in zip(boxes, names) if name in PAID_TITLES
                       and (name not in entry or size and in_zone(b, size, TITLE_ZONE))), None)
    return hit or own_paid([_raw(b) for b in boxes if not (near_entry and _entry(b, size))], *RAW_PAID) or None


def _raw(box):
    """框架和我们都还没转过的字；没有就用现在的。"""
    return raw if isinstance(raw := getattr(box, "raw_name", None), str) else box.name


def _flat(text, lang=""):
    text = "".join(unicodedata.normalize("NFKC", text).split())
    return text.translate(_KANA) if lang == JA else text


_RAW = {lang: (re.compile("|".join(_flat(word, lang) for word in inside)), {_flat(word, lang): word for word in alone}) for lang, (inside, alone) in RAW_PAID.items()}
_ENTRY = {_flat(word, lang) for word in MENU_ENTRY for lang in ("", JA)}


def own_paid(texts, *langs):
    """外服的原字里有没有付费的，有就返回是哪个（表里的词，不是画面原文），没有是空串。约定见 docs/spec/servers.md。
    几块拼起来的，四个字以上才算。短的，里头有一块只有一个字才算：那是一个词被切开了（「購」「買」），不是两个词碰巧挨着。"""
    for lang in langs:
        inside, alone = _RAW[lang]
        flats = [_flat(text, lang) for text in texts]
        for text in flats:
            if text in alone:
                return alone[text]
            if hit := inside.search(text):
                return hit.group()
        single = {sum(map(len, flats[:i])) for i, text in enumerate(flats) if len(text) == 1}          # 只有一个字的块，在拼起来的话里排第几
        if hit := next((hit for hit in inside.finditer("".join(flats)) if len(hit.group()) >= 4 or single & {*range(*hit.span())}), None):
            return hit.group()
    return ""


def _entry(box, size):
    """是不是主菜单上本来就有的付费入口：整块字就是它，又不在写页面标题的地方。"""
    return not (size and in_zone(box, size, TITLE_ZONE)) and bool({_flat(_raw(box)), _flat(_raw(box), JA)} & _ENTRY)


def paid_entry(name):
    """这一块字是不是付费入口：带付费词，或者整块就是抽卡、通行证这类页面的名字。"""
    name = "".join(canonical(name).split())
    word = next((word for word in (*WORDS, *PAGE_WORDS) if word in name), None)
    return word or (name if name.removeprefix("前往") in PAID_TITLES else None)


# ---- 外服：付费和动手前后的检查。国服不走这里 ----

def _words(name):
    """外服词表里的函数，没有词表是 None。"""
    try:
        from src.kibo import server_words
    except ImportError:
        return None
    return getattr(server_words, name)


@lru_cache(maxsize=4096)
def _means_paid(word):
    return bool(paid_screen([SimpleNamespace(name=word)]))


def foreign_paid(boxes, size, lang, *, near_entry=False, look=None):
    """外服画面上有没有付费的字。空串是没有，不然是给他看的缘故。原字、转成国服的字、词表给的几个意思，有一样是就算。
    lang 是 None 的两个服都查。near_entry 放过主菜单上本来就有的入口。"""
    if (look := look or _words("look")) is None:
        return NO_WORDS
    rest = [b for b in boxes if not (near_entry and _entry(b, size))]
    texts = [_raw(b) for b in rest]
    if PAY_PAGE.search(_flat("".join(texts))):
        return PAYING
    for one in (lang,) if lang in MADE else MADE:
        turned = [SimpleNamespace(name=canonical(text, one), x=b.x, y=b.y, width=b.width, height=b.height) for b, text in zip(rest, texts)]
        if own_paid(texts, one) or paid_screen(turned, size=size) or any(
                _means_paid(word) for text in texts for word in look(text, one).words):
            return PAYING
    return ""


def foreign_stop(boxes, size, lang, *, want=(), at=None, look=None, known=None):
    """外服每按一下前后都问：空串才放行，不然是给他看的缘故。
    want 是要按的那块字在国服叫什么，at 是要按的地方（0–1）。不给 at，整屏至少有一块对得上；都不给就不对字。"""
    if lang == KO:
        return NOT_MADE
    boxes = [b for b in boxes or () if _raw(b).strip()]
    if not boxes:
        return "画面上一个字都没认出来，先不动手"
    look, known = look or _words("look"), known or _words("known")
    if look is None or known is None:
        return NO_WORDS
    if why := foreign_paid(boxes, size, lang, near_entry=True, look=look):
        return why
    langs, want = (lang,) if lang in MADE else MADE, {want} if isinstance(want, str) else set(want)
    means = [[found for one in langs if (found := look(_raw(b), one)).words] for b in boxes]
    if not any(means) or sum(any(known(_raw(b), one) for one in langs) for b in boxes) < 2:
        return "画面上的字大半认不出来，先不动手"
    if at is None and not want:
        return ""
    fits = [bool(found) and all(one.how == "must" and set(one.words) <= want for one in found) for found in means]
    if at is None:
        return "" if any(fits) else "没看到要认的那几个字，先不动手"
    x, y = at[0] * size[0], at[1] * size[1]
    here = [fit for b, fit in zip(boxes, fits) if b.x <= x <= b.x + b.width and b.y <= y <= b.y + b.height]
    if not here or not all(here):
        return "要按的地方写的不是要按的字，先不动手"
    if foreign_paid([b for b in boxes if near(b, x, y, size[0])], size, lang, look=look):
        return "要按的地方紧挨着要花钱的入口，先不动手"
    return ""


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
    if args.get("key") in hotkeys.mine:
        raise ValueError("这是软件自己的停止键、暂停键，按了会把正在做的停下，不按")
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
