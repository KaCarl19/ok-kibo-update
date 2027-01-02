"""认画面：把一次观察（文字和位置、小地图、骑乘图标）判成场景表里的一屏。纯函数，不截图、不发输入。

先后写在 ORDER：号被退出来的框最先，认得严，后面是什么画面都不管；然后付费，宁可错认也不能漏；再是登录、更新；再是确认框和提示框；最后才是大世界。
返回的依据只写词表里的词，不写画面原文，可以直接进日志。约定见 docs/spec/scenes.md。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import lru_cache, partial

import numpy as np

from src.kibo import boss_territory, kicked
from src.kibo.ai_control import DRAW, own_paid
from src.kibo.channel import scenes as s
from src.kibo.game_locale import PRICE, canonical
from src.kibo.servers import MADE


@dataclass(frozen=True)
class Word:
    text: str
    x: float | None = None      # 中心，0–1；不知道就留 None
    y: float | None = None
    raw: str = ""               # 没转过的原字，外服查付费、断线用；没有就看 text
    bounds: tuple | None = field(default=None, compare=False, repr=False)    # 旧记录只有中心。新画面还要看整个文字框


@dataclass(frozen=True)
class Look:
    """一次观察。看画面的人填，这里只读。"""
    words: tuple = ()
    minimap: bool = False               # 小地图认不认得出来（detect_minimap 找得到圆就算；角色页、等级面板上会误报，这里认得出来）
    mounted: bool | None = None         # 骑乘图标：骑着、没骑、看不清
    window: str = "game"                # 这一帧是谁的："game" 游戏，"launcher" 启动器，"" 两个都不在
    user: bool = False                  # 用户正在用：游戏不在前台，或者接入了后台桌面
    signs: frozenset = frozenset()      # 现成的像素检查认出的东西：加载、首领血条、传送面板、轮盘、对话……
    lang: str = "zh-CN"


@dataclass(frozen=True)
class Seen:
    scene: str
    sure: float                         # 把握：依据核实过 .9，没核实 .6，认不出 0
    words: tuple = ()                   # 依据了哪些字
    hot: bool = False                   # 付费画面正在等付款或验证，连 Esc 都不要按
    tier: int = 0                       # 大地图上写的是第几档难度，没认出是 0
    flying: bool | None = None          # 骑着时：右侧是飞行的提示、是地面的提示、看不出。只会飞的坐骑落了地也写「提升高度」，True 不等于离了地
    territory: bool = False             # 游戏提示进了首领的领地

    @property
    def name(self):
        return s.SCENES[self.scene].name


def read(boxes, width, height):
    """识字结果（带 name、x、y、width、height）换成 Word。"""
    # 有空白提示时，没读出字的框也可能挡着点击处。
    boxes = tuple(boxes)
    keep = "空白" in "".join(box.name or "" for box in boxes)
    words = []
    for box in boxes:
        if not box.name and not keep:
            continue
        bounds = (box.x / width, box.y / height, (box.x + box.width) / width, (box.y + box.height) / height)
        if box.name or _over_intro(*bounds):
            raw = getattr(box, "raw_name", None)
            words.append(Word(box.name or "", (box.x + box.width / 2) / width, (box.y + box.height / 2) / height,
                              raw if isinstance(raw, str) else "", bounds))
    return tuple(words)


def paper(frame):
    """进出家园的加载画面：下面整条是浅色的纸。刚出来时一个字都没有，只能看它。是的话往 Look.signs 里放「加载」。
    真图 5 张亮度 234、起伏不到 5；其余 52 张起伏都在 44 以上，另看了 1601 张跑图画面，没有误报。"""
    h, w = frame.shape[:2]
    sides = [frame[int(h * .85):int(h * .97), int(w * left):int(w * right)] for left, right in ((.02, .13), (.75, .98))]
    return all(side.min(axis=2).mean() > 215 and side.std() < 14 for side in sides)


@lru_cache(maxsize=4096)
def clean(text, lang="zh-CN"):
    """外服文字换成国服用词，去掉空白和两头的装饰点。"""
    text = "".join(canonical(text, lang).split()).strip(" ·•∙.。・-—")
    return s.JA.get(text, text)


def _inside(word, zone, unknown):
    """文字中心在不在这一块里。不知道位置时返回 unknown。"""
    if word.x is None or word.y is None:
        return unknown
    left, top, right, bottom = zone
    return left <= word.x <= right and top <= word.y <= bottom


def _any(words, text):
    return [word for word in words if word in text]


def _same(text, word):
    """整框相等。提示后面的键帽有时会连在一起，「家园中枢G」也算。"""
    return text == word or text[:-1] == word and text[-1].isascii() and text[-1].isalnum()


_TIPS = tuple(clean(tip) for tip in s.TIPS)


@lru_cache(maxsize=1024)
def _is_tip(text):
    """加载画面的小提示，容忍认错几个字；只有半句不算。"""
    return len(text) >= 12 and any(abs(len(tip) - len(text)) <= 3 and SequenceMatcher(None, text, tip).ratio() >= .85 for tip in _TIPS)


_KNOWN = {title for scene in s.SCENES.values() for mark in scene.marks for title in mark.title} - {"返回"}   # 登录页也有「返回」
_AT_HOME = ("家园中枢", "离开家园", "离开宿舍")
_UNTITLED = ("difficulty", "map_filter", "home_detail", "capture", "kibo_new")      # 左上角没有标题的页面


class _View:
    """整理好的一次观察。大世界左侧的任务追踪和加载小提示不参与判断：那里什么字都可能出现。"""

    def __init__(self, look):
        self.look = look
        rows = [(text, word) for word in look.words if (text := clean(word.text, look.lang))]
        tips = {text for text, _ in rows if _is_tip(text)}
        parts = [text for text, _ in rows if not text.isascii()]        # 加载画面上另有一行英文和进度
        if not tips and _is_tip("".join(parts)):                        # 一句话被拆成了几个框
            tips = set(parts)
        self.tip = bool(tips)
        rows = [row for row in rows if row[0] not in tips]
        self.titles, self.wide = ({re.sub(r"[A-Za-z]+$", "", text) for text, word in rows if _inside(word, zone, False)}
                                  for zone in (s.PAGE_ZONE, s.TITLE_ZONE))      # 页面的标题；付费的查宽一圈
        titled = bool(self.titles & _KNOWN) or any("险地图" in title for title in self.titles)
        self.minimap = look.minimap and not titled                      # 标题和小地图在同一个角上：写着认得的标题，那个圆就不是小地图
        self.hud = self.minimap and (look.mounted is not None or sum(any(hint in text for text, _ in rows) for hint in s.HUD) >= 3)
        near = self.minimap or look.mounted is not None and not titled  # 小地图、骑乘按键有一个看得到，多半就在大世界
        quiet = [(text, word) for text, word in rows if not _inside(word, s.TRACKER, False)]
        self.rows = quiet if near else rows
        self.names = [text for text, _ in self.rows]
        self.text = "".join(self.names)
        self.menu = _any(s.MENU, self.names)
        sure = len(self.menu) < 4 and (self.hud or self.minimap and _home(self))       # 查付费的字从严：小地图之外还要认准是大世界或家园，才放过任务栏
        self.priced_rows = quiet if sure else rows
        self.priced = [text for text, _ in self.priced_rows]
        # 已经进了游戏、而且认得是哪种页面。这时单独一个「修复」「确认」不能当成更新提示和提示框
        self.page = bool(near or titled or len(self.menu) >= 4 or any(_same(text, word) for text in self.names for word in _AT_HOME)
                         or any(self.match(mark) for scene in _UNTITLED for mark in s.SCENES[scene].marks))
        self.out = None if look.window != "game" else kicked.read(
            [(kicked.native(text, word.raw or word.text, look.lang), word.x, word.y, word.raw or word.text)
             for text, word in rows if word.x is not None and word.y is not None],
            self.page, look.lang)
        if self.out is not None and self.out.kind == kicked.OTHER and self.titles & {"设置", "设定"}:       # 设置里账户那一页也有「退出登录」，是个按钮
            self.out = None

    def match(self, mark):
        """满足这条依据就返回用了哪些字，不满足返回空。"""
        if mark.hud not in (None, self.minimap) or mark.sign and mark.sign not in self.look.signs:
            return ()
        inside = [text for text, word in self.rows if _inside(word, mark.zone, True)]
        if _any(mark.never, "".join(inside)) or not all(any(word in text for text in inside) for word in mark.every):
            return ()
        titles = [title for title in mark.title if title in self.titles]
        words = [word for word in mark.words if any(_same(text, word) if mark.exact else word in text for text in inside)]
        if mark.title and not titles or mark.words and len(words) < mark.need:
            return ()
        return (*filter(None, (mark.sign,)), *titles, *mark.every, *words)


# ---- 要多看几眼的场景，一个函数一种。返回依据了哪些字，空的表示不是 ----

_OUT = {kicked.KICKED: "kicked", kicked.BARRED: "barred", kicked.UPKEEP: "upkeep", kicked.OTHER: "signed_out", kicked.UPDATE: "update",
        kicked.DROPPED: "offline"}


def _sent_out(v, kind):
    """游戏自己把号退出来的那个框。表里没有的缘故是照抄画面的，不写进日志。"""
    return [] if v.out is None or v.out.kind != kind else ["退出登录", v.out.said] if v.out.said in kicked.KNOWN else ["退出登录"]


def _paid(v):
    fine = (s.MENU_PAID if len(v.menu) >= 4 else ()) + (s.BAG_PAID if "背包" in v.titles else ())      # 主菜单上本来就有商城入口，背包里有「礼包」这一类
    fine += ("￥", "¥") if any(map(v.match, s.SCENES["kibo_new"].marks)) else ()                         # 奇波介绍页上的小图标偶尔认成它，单独一块、没带数字
    names = [name for name in v.priced if name not in fine]
    text = "".join(names)
    card = (_any(s.CLAIM_PAGE, text) or "月卡" in text and _any(("今日奖励", "每日奖励", "空白处关闭"), text)) and "前往" not in text
    free = ("月卡", "订阅", "飞信订约") if card else ()         # 每天领取的那一屏，不是购买
    hits = [word for word in s.PAID if word not in free and word in text]
    if PRICE.search("\n".join(names)) or PRICE.search(text):    # 价格可能被拆成「6」「元」两个框
        hits.append("价格")
    if v.look.lang != "zh-CN" and not card:                     # 外服另查没转过的原字。没认出是哪个服的，两个服都查
        langs = (v.look.lang,) if v.look.lang in MADE else MADE
        raws = [word.raw or word.text for name, word in v.priced_rows if name not in fine]
        hits += [hit] if (hit := own_paid(raws, *langs)) else []
    if draw := DRAW.search(text):                               # 抽卡按钮，次数有时写成数字
        hits.append(draw.group())
    return hits + [title for title in s.PAID_TITLES if title in v.wide]


def _login(v):
    # 自动登录成功后顶部会闪过「…欢迎回来」和「切换账号」，自己会消失，不是登录画面
    welcome = "欢迎回来" in v.text and v.names.count("切换账号") == 1
    names = [name for name in v.names if not (welcome and name == "切换账号")]
    text = "".join(names)
    hard = _any(s.LOGIN_HARD, text)
    inside = v.page or s.activity(v.names)          # 活跃页里的「每日登录」「累计登录 5 天」是任务；要密码、验证码的框盖在上面，照样算
    # 设置页的「返回登录」是退出入口。盖在设置上的其他登录框仍然拦住。
    # 已认出的内页可能有任务名，派驻页右侧还有奇波昵称。明确的登录按钮仍然拦住。
    titled = v.page or v.hud or bool(v.titles & _KNOWN) or s.activity(v.names)

    def button(name, word):
        nick = _inside(word, (.57, .31, .79, .41), False) and _by_marks("home_station", v)
        return s.login_button(name, suffix=not (titled or nick))

    if not _offline(v) and any(button(name, word) for name, word in v.rows if name != "返回登录" or "设置" not in v.titles):
        return hard or ["登录"]
    return hard or ([] if inside or _offline(v) else _any(s.LOGIN_SOFT, s.free_login(names, text)))


_PASSIVE = ("检查中", "正在检查", "正在校验", "校验中")
_BOOT = re.compile(r"正在(?:检查|校验)(?:更新|资源|文件)?[.…·]*(?:[（(]\d{1,3}(?:\.\d{1,2})?%[）)])?")


def _progress(v):
    """进标题页前自己会走完的检查：整帧除了标题文字只有这一行。"""
    rest = [name for name in v.names if not _title_label(name)]
    return len(v.names) == 1 and v.names[0].rstrip("…") in _PASSIVE or len(rest) == 1 and bool(_BOOT.fullmatch(rest[0]))


def _startup_words(v):
    """更新、下载、修复这类字样。进了游戏以后只认整句。"""
    hits = _any(s.UPDATE_PROMPTS, v.text) + ["本地资源"] * ("本地资源" in v.text and "更新" in v.text)
    if not v.page and not s.activity(v.names):
        static = _any(s.UPDATE_STATIC, v.text)
        hits += [word for word in s.UPDATE_ACTIONS if word in v.text and not (word == "更新" and static)]
    return hits


def _update(v):
    hits = _startup_words(v)
    if not hits or _progress(v):
        return []
    # 没有按钮的进度自己会走完，算加载；有按钮要点、或者和入口同屏出现，才是要用户处理的更新
    button = any(len(name) <= 6 and not name.startswith("正在") and not name.endswith("中") and _any(s.UPDATE_BUTTONS, name) for name in v.names)
    asked = button or v.look.window == "launcher" or _modal(v.text) or "月卡" in v.text or _any((*s.ENTRY, *s.START), v.names)
    return hits if asked else []


def _letters(text):
    return re.sub(r"[^A-Z]", "", text.upper())


def _near(text, word, least=.75):
    """容忍认错几个字。"""
    return abs(len(text) - len(word)) <= len(word) // 3 and SequenceMatcher(None, text, word).ratio() >= least


def _fallen(v):
    """全队倒下那一屏的三样：标题、那句话（或者四个图标下面的字认出三个）、按钮。各返回依据了哪个字，没有是空串。
    标题是花体，那句话颜色很淡，都容忍认错几个；标题拆成两块的，连起来再比。按钮只有两个字，要一字不差。"""
    letters = [part for name in v.names if len(part := _letters(name)) > 3]
    title = next((word for word in s.FALLEN_TITLES for part in (*letters, *map("".join, zip(letters, letters[1:]))) if _near(part, word)), "")
    said = any(_near(name, s.FALLEN_SAYS, .7) for name in v.names) or sum(way in v.names for way in s.FALLEN_WAYS) >= 3
    return title, s.FALLEN_SAYS * said, next((name for name in v.names if name in s.STAND_UP), "")


def _defeated(v):
    """三样认出两样就是，差的那一样多半没读出来。真要点下去，还得三样都齐（stand_up）。小地图在不在不管：背景是糊掉的大世界，左上角那个圆偶尔还看得出来。"""
    found = [word for word in _fallen(v) if word]
    return found if len(found) > 1 else _by_marks("defeated", v)


def _loading(v):
    if _progress(v) or _startup_words(v):
        return ["更新进度"]
    if "欢迎回来" in v.text:
        return ["欢迎回来"]
    if "游戏前详阅读" in v.text and "癫痫" in v.text and not _any(("确定", "确认", "取消", "退出", "同意", "拒绝"), v.names):
        return ["健康提示"]
    if _popup(v):
        return []
    # 像素检查说是「加载」的，画面上有汉字就排到最后（见 ORDER）：字认得清的页面不听它的
    blank = "加载" in v.look.signs and all(name.isascii() for name in v.names)
    return ["小提示"] * v.tip or ["健康忠告"] * ("抵制不良游戏" in v.text) or ["加载"] * blank or list(v.match(s.SCENES["loading"].marks[0]))


def _loading_picture(v):
    return ["加载"] * ("加载" in v.look.signs)


def _offline(v):
    if not v.look.window:
        return ["游戏没开"]
    hits, soft = _any(s.LOST, v.text), _any(s.LOST_SOFT, v.text)
    if hits == ["重新连接"] and any(map(_title_label, v.names)):
        return []                       # 标题页的入口有时就写「重新连接」
    return hits or (soft if len(soft) >= 2 or set(soft) - {"返回登录"} and _any(("确认", "确定", "重试", "取消"), v.names) else [])


_LEAVING = re.compile(r"(?:是否)?要?(离开|退出)(家园|宿舍)[?？]?")


def _home_exit(v):
    # 这个框会自动点「确认」，所以只认正中间一整句问话。主菜单底部有「家园」，家园里一直写着它的名字和「离开家园」，凑几个字就算会点掉退出游戏的框
    asked = [_LEAVING.fullmatch(text) for text, word in v.rows if _inside(word, s.ASK_ZONE, True) and not any(_same(text, hint) for hint in _AT_HOME)]
    asked = [found for found in asked if found]
    return [*asked[0].groups()] if asked and sum(name in ("确认", "确定") for name in v.names) == 1 else []


def _without(text):
    for free in s.MODAL_FREE:
        text = text.replace(free, "")
    return text


def _modal(text):
    return _any(s.MODAL, _without(text))


def _popup(v):
    if control := s.intro_reward(v.text):
        return [control]
    if _any(s.CLOSE_HINT, v.text) and s.free_login(v.names, v.text) != v.text:
        return ["签到"]
    jump = ["前往"] * ("前往" in v.text and bool(_any(s.CLOSE_HINT, v.text)))      # 带跳转按钮的奖励画面不自动关
    if not v.page and any(word.x is None for word in v.look.words):             # 不知道字写在哪，有那几个字就算
        return _modal(v.text) + jump
    rows, asks = ([text for text, word in v.rows if _inside(word, zone, True)] for zone in (s.DIALOG_ZONE, s.ASK_ZONE))
    return [word for word in s.MODAL if word in rows] + [word for word in s.MODAL_ASK if any(word in text for text in asks)] + jump


_LEGAL = ("游戏著作权人", "ICP备", "AppVer", "适龄提示")
_FOOTER = ("游戏著作权人", "著作权人", "出版单位", "出版服务单位", "运营单位", "批准文号", "审批文号", "著作权登记号", "出版物号", "网络游戏出版物号",
           "ISBN", "©", "Copyright")
_CONTROLS = frozenset(("×", "✕", "✖", "X", "√", "✓", "是", "否", "OK", "NO", "GO", "ON"))
_BUTTON_CHARS = frozenset("".join((*s.MODAL, *s.LOGIN_HARD, *s.LOGIN_SOFT, *s.UPDATE_PROMPTS, *s.UPDATE_ACTIONS, *s.PAID, *s.ENTRY, *s.START,
                                   "立即允许跳过重启前往打开关闭选择切换点击元円圆")))


def _title_label(name):
    """标题页上本来就有的字：标题、版本号、备案。版本号很淡，常只读出一半。"""
    half = len(name) >= 3 and any(full.startswith(name.rstrip(":：")) for full in ("AppVer", "ResVer"))
    return (name in ("蓝色星原", "蓝色星原：旅谣", "蓝色星原:旅谣", "旅谣", "适龄提示", "16+", "CADPA") or name.upper() == "AZURPROMILIA" or half
            or re.fullmatch(r"(?:AppVer|ResVer)(?:[:：]?[a-zA-Z0-9._-]+)?", name) is not None
            or len(name) >= 16 and re.fullmatch(r"[:：]?\d+(?:[.:：]\d+){2,}", name) is not None
            or name.startswith(_FOOTER) or "ICP备" in name or "公网安备" in name
            or re.fullmatch(r"国新出审[〔\[【(（]\d{4}[〕\]】)）]\d+号", name) is not None)


def _icon_noise(name):
    """标题页右侧的图标会被读成零碎的字。可能是按钮一半的字不放过。"""
    if not name.isalnum() or name.upper() in _CONTROLS:
        return False
    return name not in _BUTTON_CHARS if len(name) == 1 else len(name) == 2 and name.isascii()


def _entry(v):
    """标题页的入口，以及画面上有没有解释不了的字。"""
    names = [] if v.titles & _KNOWN else [name for name in v.names if name in s.ENTRY]     # 活动、小游戏页上也有「开始游戏」
    strange = [name for name in v.names if name not in s.ENTRY and not _title_label(name)]
    return names, len(names) > 1 or len(strange) > 6 or not all(map(_icon_noise, strange))


def _title(v):
    names, unclear = _entry(v)
    legal = _any(_LEGAL, v.text)
    return [] if unclear or not names and len(legal) < 2 else names or legal


def _title_unclear(v):
    names, unclear = _entry(v)
    return ["标题页"] if unclear and (names or len(_any(_LEGAL, v.text)) >= 2) else []


def _sign_in(v):
    """短短四行的签到页像剧情。只让原来的导航按返回，不认任何领奖按钮。"""
    if (v.look.window == "game" and not v.minimap and not _any((*s.RISKY, *s.MODAL), v.text)
            and _any(("签到", "已领取", "可领取"), v.text) and re.search("第" + s.DAYS, v.text)
            and s.free_login(v.names, v.text) != v.text):
        return ["签到"]
    return []


def _notice(v):
    # 只有「公告」和一个关闭键才算认清了。带正文的公告没有样本，交给用户
    close = [name for name in v.names if name in ("×", "✕", "关闭")]
    rest = [name for name in v.names if name not in close and name != "公告" and not _title_label(name)]
    return ["公告", *close] if "公告" in v.names and len(close) == 1 and not rest else []


def _notice_unclear(v):
    return ["公告"] if "公告" in v.names and _any(("×", "✕", "关闭"), v.names) else []


def _map(v):
    title = "".join(text for text, word in v.rows if _inside(word, s.PAGE_ZONE, False))
    if not _any(("切换星结卡", "骑乘轮盘", *s.REFUSED), title) and (
            "地图" in title and "冒" in title[:3] or title[:1] == "冒" and "地" in title[1:4]):
        return ["冒险地图"]             # 标题压在地图花纹上，常读错一两个字
    return _by_marks("map", v)


def _home(v):
    hints = [name for name in ("家园中枢", "离开家园") if any(_same(text, name) and _inside(word, s.HINT_ZONE, True) for text, word in v.rows)]
    return hints or list(v.match(s.SCENES["home"].marks[1]))


def _battle(v):
    return [] if v.look.mounted else _by_marks("battle", v)


def _world(v, riding):
    if not v.hud or _any(("切换星结卡", "冒险地图", "世界地图"), v.text):
        return []
    hints = _any(("退出骑乘", "提升高度", "降低高度"), v.text)
    if "退出骑乘" not in hints and "骑乘" in v.names:          # 下了坐骑，游戏有时还留着「提升高度」那两行；单独一行「骑乘」就是站着
        hints = []
    if riding != (bool(hints) if v.look.mounted is None else v.look.mounted):
        return []
    return ["小地图", *(hints if riding else _any(s.HUD, v.text))]


def _by_marks(scene, v):
    return next((list(words) for mark in s.SCENES[scene].marks if (words := v.match(mark))), [])


def _launcher(v):
    strange = [name for name in v.names if name not in (*s.START, "公告", *s.UPDATE_STATIC) and not _title_label(name)]
    start = _any(s.START, v.names)
    return start if len(start) == 1 and v.names.count(start[0]) == 1 and not strange else []


_SPECIAL = {"paid": _paid, "login": _login, "update": _update, "loading": _loading, "offline": _offline,
            "defeated": _defeated, "home_exit": _home_exit, "popup": _popup,
            "title": _title, "notice": _notice, "map": _map, "home": _home, "battle": _battle, "launcher": _launcher,
            "world_ride": partial(_world, riding=True), "world_walk": partial(_world, riding=False),
            **{scene: partial(_sent_out, kind=kind) for kind, scene in _OUT.items() if scene in s.SENT_OUT}}


def _row(name):
    return name, _SPECIAL.get(name) or partial(_by_marks, name)


ORDER = (*((scene, partial(_sent_out, kind=kind)) for kind, scene in _OUT.items()),
         # 模式选择页正中有「确认」，要认在提示框前面
         *map(_row, ("paid", "login", "update", "loading", "offline", "home_enter", "home_exit", "dungeon", "defeated", "play_mode", "activity",
                     "popup", "title")),
        
         ("popup", _title_unclear), *map(_row, ("monthly_card", "reward", "notice")), ("popup", _notice_unclear),
         *map(_row, ("battle_settle", "dialogue", "cutscene", "menu", "wheel", "difficulty", "teleport", "map_filter", "map", "world_map",
                      "capture", "kibo_new")),
         ("other_page", _sign_in),
         *map(_row, ("bag", "hero", "team", "kibo_filter", "kibo_release", "kibo_house", "mail", "other_page")),
         *map(_row, ("home_hub", "home_manage", "home_building", "home_station", "home_detail", "home_dorm", "home_build", "home")),
         *map(_row, ("boss_battle", "world_glide", "world_swim", "battle", "world_ride", "world_walk")),
         ("loading", _loading_picture), _row("launcher"))
_LAUNCHER_ORDER = tuple(map(_row, ("paid", "login", "update", "loading", "launcher", "popup")))


def recognise(look):
    """这是哪一屏。"""
    v = _View(look)
    for scene, rule in _LAUNCHER_ORDER if look.window == "launcher" else ORDER:
        if words := rule(v):
            break
    else:
        if look.window != "launcher":
            return Seen("unknown", 0.)
        # 启动器上有「启动游戏」又有没见过的字，请用户看一眼；连按钮都还没画出来就等
        scene, words = ("popup", ["启动游戏"]) if _any(s.START, v.names) else ("loading", ["启动器"])
    marks = s.SCENES[scene].marks
    known = not look.window or (marks[0].verified if scene in _SPECIAL else any(mark.verified and v.match(mark) for mark in marks))
    flying = True if _any(("提升高度", "降低高度"), v.text) else False if "起飞" in v.text else None
    return Seen(scene, .9 if known else .6, tuple(dict.fromkeys(words)), scene == "paid" and bool(_any((*s.PAID_HOT, *s.LOGIN_HARD), v.text)),
                tier(look) if scene == "map" else 0, flying if scene == "world_ride" else None, boss_territory.prompt_name(v.names) is not None)


def signed_out(look):
    """是不是游戏自己把号退出来了：哪一种、怎么说的（kicked.Out）。不是就 None。"""
    return _View(look).out


def paying(look):
    """这一屏上有没有付费、验证的字样。「退出登录」的框排在付费前面认，它盖着的是什么要另外问。"""
    v = _View(look)
    return bool(_paid(v) or _any(s.PAID_HOT, v.text))


def _tier_of(text):
    """「莹之星洄」这类四个字里「之星」是共用的，要对上三个字才算，只有一档对得上才认。"""
    han = re.sub(r"[^㐀-鿿]", "", text)
    hits = [tier.level for tier in s.TIERS if len(han) in (3, 4) and max(
        sum(a == b for a, b in zip(han, tier.name)), sum(a == b for a, b in zip(han[::-1], tier.name[::-1]))) >= 3]
    return hits[0] if len(hits) == 1 else 0


def within(look, zone):
    """画面上这一块里有哪些字。"""
    return [clean(word.text, look.lang) for word in look.words if _inside(word, zone, False)]


def tier(look, zone=s.TIER_ZONE):
    """这一块里写的是第几档难度（1–7），认不出返回 0。不说在哪，看的就是大地图左上角的按钮。"""
    hits = set(map(_tier_of, within(look, zone))) - {0}
    return hits.pop() if len(hits) == 1 else 0


def _over_intro(left, top, right, bottom):
    return left <= .17 and right >= .07 and top <= .65 and bottom >= .55


def intro_covered(words):
    """首抓介绍页点 (.12, .60)。认字框碰到点击处就不点，旧记录只有中心。"""
    return any(_over_intro(*word.bounds) if word.bounds is not None else _inside(word, (.07, .55, .17, .65), False)
               for word in words)


def find(look, button, pick=""):
    """按文字找按钮，返回 (点哪里 x, y, 按钮上的字)。必须正好一个对得上、而且知道位置；pick 用来在几个候选里指定一个。
    点空白处的，还要那一块真的空着：上面有字，就说明不是平常那个样子，不点。"""
    if pick and pick not in button.words:
        raise ValueError(f"按钮上没有「{pick}」")
    hits = []
    for word in look.words:
        if not _inside(word, button.zone, False) or not (0 < word.x < 1 and 0 < word.y < 1):
            continue
        text = clean(word.text, look.lang)
        level = _tier_of(text)
        texts = (text, s.TIER_NAMES[level - 1]) if level else (text,)      # 难度名里有生僻字，常认错一个
        hits += [(word.x + button.shift[0], word.y + button.shift[1], want) for want in ((pick,) if pick else button.words)
                 if any(want == text if button.exact else want in text for text in texts)][:1]
    if len(hits) != 1 or button.blank and within(look, button.blank):
        return None
    if button == s.SCENES["kibo_new"].edges[0].send and intro_covered(look.words):
        return None
    left, top, right, bottom = button.blank or (0., 0., 0., 0.)
    return ((left + right) / 2, (top + bottom) / 2, hits[0][2]) if button.blank else hits[0]


def stand_up(look):
    """全队倒下那一屏上的「复苏」：(点哪里 x, y, 按钮上的字)、空串；不该点的是 None、为什么。
    只认见过的那一种：三样都齐、只有这一颗按钮、整屏没有一个没见过的字。复活要是要花道具、花钱，或者有框盖在上面，总会多出几个字。没写字的图标看不出来。"""
    v = _View(look)
    if _paid(v):
        return None, "画面上有要花钱的字，软件没有点"
    title, said, _ = _fallen(v)
    if not (title and said):
        return None, "没认准是不是全队倒下的那一屏，软件没有点"
    buttons = [(text, word) for text, word in v.rows if text in s.STAND_UP]
    if len(buttons) != 1:
        return None, "「复苏」不止一个，软件没有点" if buttons else "没找到「复苏」"
    text, button = buttons[0]
    if not _inside(button, s.STAND_UP_ZONE, False):
        return None, f"「{text}」不在平常的地方，软件没有点"
    odd = [(name, word) for word in look.words if word is not button and not _seen_there(name := clean(word.text, look.lang), word)]
    if odd:
        name, word = min(odd, key=lambda row: not _inside(row[1], s.STAND_UP_BESIDE, True))          # 先说按钮旁边的
        if _inside(word, s.STAND_UP_BESIDE, True):
            return None, f"「{text}」旁边还写着「{name[:12]}」，怕是要花东西，软件没有点"
        return None, f"除了「{text}」还写着「{name[:12]}」，软件没有点"
    return (button.x, button.y, text), ""


def _seen_there(text, word):
    """这几个字，真图上那一屏有没有：标题、那句话、四个图标的字、左下角的编号，都容忍认错几个。认出来的零碎笔画也算有。
    写成「只许有」，不写成「不许有哪些」：弹在上面的框，按钮常常漏读，只剩一句没见过的话。照整屏的字看，不照 _View 理过的：小地图认岔的时候，左边那一栏的字会被它丢掉。"""
    if not any(map(str.isalnum, text)):
        return True                                         # 标点、分隔线
    if text.isascii() and text.isalpha() and (len(text) <= 2 or _inside(word, s.FALLEN_TITLE_ZONE, False)):
        return True                                         # 按钮上的闪光、标题底下的装饰
    if len(text) == 1 and word.x and word.y and abs(word.y - s.FALLEN_ARROW_Y) < .012 and any(abs(word.x - x) < .012 for x in s.FALLEN_ARROWS):
        return True
    if text.isascii() and (_inside(word, s.FALLEN_ID_ZONE, False) or any(_near(_letters(text), title) for title in s.FALLEN_TITLES)):
        return True
    return _near(text, s.FALLEN_SAYS, .7) or len(text) > 3 and text in s.FALLEN_SAYS or any(_near(text, way) for way in s.FALLEN_WAYS)


CHECKS = {"复苏": stand_up}             # Edge.check → 函数：点以前整屏再过一遍，返回 (点哪里, 不点是为什么)


# ---- 设置页：主菜单左上角的齿轮点进去。读每一项在 src/kibo/game_settings.py ----

SETTING_TABS = ("控制", "按键", "图像", "声音", "语言", "账户", "其他")          # 下面那排图标，从左到右
TAB_X, TAB_STEP, TAB_PUSH, TAB_WORD, TAB_Y = .2323, .0732, .0890, .0562, .911      # 选中的那个变宽、带字，后面的往右挤。五页真图都差不到 .001


def gear(frame):
    """主菜单左上角的齿轮在哪，看不准是 None。它没有字，要和右边隔一格的信封两个都在、大小都对才算：同一排最后一个是退出游戏，不能点偏。"""
    (h, w), found = frame.shape[:2], []
    for x, wide, high in ((.0961, 40, 31), (.1466, 30, 23)):
        left, top = round((x - .020) * w), round(.080 * h)
        white = frame[top:round(.135 * h), left:round((x + .020) * w)].min(-1, initial=255) > 210
        ys, xs = np.nonzero(white)
        if not len(xs) or not 0 < xs.min() <= xs.max() < white.shape[1] - 1:       # 没有，或者只露出来半个
            return None
        if max(abs(np.ptp(xs) + 1 - wide * h / 1080), abs(np.ptp(ys) + 1 - high * h / 1080)) > 6 * h / 1080:
            return None
        found.append((float(left + (xs.min() + xs.max()) / 2) / w, float(top + (ys.min() + ys.max()) / 2) / h))
    return found[0]


def settings_tab(look):
    """设置页上选中的是哪个分页。不是设置页、字的位置和记下的对不上，都是空串：那时算不准图标在哪，不能点。"""
    if "设置" not in within(look, s.PAGE_ZONE):
        return ""
    found = [(text, word.x) for word in look.words if word.x is not None and abs(word.y - TAB_Y) < .02
             and (text := clean(word.text, look.lang)) in SETTING_TABS]
    return found[0][0] if len(found) == 1 and abs(found[0][1] - TAB_X - TAB_STEP * SETTING_TABS.index(found[0][0]) - TAB_WORD) < .012 else ""


def tab_spot(tab, now):
    """选中的是 now 时，tab 的图标在哪。"""
    if tab == "账户":
        raise ValueError("账户那一页不进")
    i = SETTING_TABS.index(tab)
    return TAB_X + TAB_STEP * i + TAB_PUSH * (i > SETTING_TABS.index(now)), TAB_Y


def refusal(look):
    """游戏弹出来的拒绝提示，换成平常话。没有就是空串。"""
    text = "".join(clean(word.text, look.lang) for word in look.words if not _inside(word, s.TRACKER, False))
    return next((reason for words, reason in s.REFUSALS if words in text), "")
