"""子会话启动流程：看启动器和标题页，决定下一步点哪里。画面判定与操作分开，键鼠由 camera.enter_world 发（docs/spec/start.md）。"""
from collections import Counter, deque
from contextvars import ContextVar
from pathlib import Path
import logging
import math
import re
from threading import Lock
import time
from typing import NamedTuple
import unicodedata

from src.kibo import game_screen, game_version, kicked, servers
from src.kibo.game_locale import GAME_EXES, PAID_WORDS, PRICE, _written_here, canonical, detect, game_exe
from src.kibo.channel.scenes import LOGIN_HARD, activity, free_login, intro_reward, login_button
from src.kibo.run_recorder import keep_newest
from src.kibo.servers import CN, JA, KO, NAMES, NOT_MADE, Proof, of_game

RISK = "我已了解键鼠模拟的封号风险"
PAID = "允许处理氪金相关画面"
MONTHLY = "自动关掉每日月卡和奖励画面"
ENTER = "自动启动并进入大世界"             # 跑图设置里的开关，默认开：能不能替用户开启动器、点「启动游戏」和「开始旅程」
BY_HIM = "没找到游戏，「自动启动游戏」又关着。请自己打开游戏，走到能走动的画面，再点开始。"
# 已购月卡与获得物品可能分两层显示，分别识别后关闭。出现这些词说明是购买/续费界面，一律不点。
_PAYMENT_WORDS = (*PAID_WORDS, "付费", "付款", "扣款", "金额", "订阅")
BUY_WORDS = tuple(w for w in _PAYMENT_WORDS if w != "月卡") + ("前往",)
LOCK = Lock()
logger = logging.getLogger("ok.kibo.game_launcher")


class LaunchPaused(Exception):
    """结束本次准备，保留现场。"""


class UpdateRequired(LaunchPaused):
    """更新只能由玩家处理。"""
    def __init__(self, message="请在游戏中处理资源更新，再回到大世界。"):
        super().__init__(message)


class PageUnclear(LaunchPaused):
    """启动器上有没见过的字，不敢点。多半是新闻标题只读出半截，多看几眼（start_via_launcher）；登录、付费、弹窗不算，当场停。"""


class SignedOut(LaunchPaused):
    """游戏自己把号退出来了（kicked.py）。那句话已经说全了，别再往后添字。"""


class LauncherClickStale(Exception):
    """输入助手关遮挡窗口用的时间超过了点击请求的有效期，没有点。可以重新看画面再点。"""


STARTERS = {JA: "日服的启动器（Yostar公式ランチャー）"}       # 名字来自第三方资料，没有亲眼看过


def refusal(proof=None, chosen="", screen=None, *, opened=False):
    """为什么不替他开、不替他点。空串是没有理由不行。

    proof 是 servers.of_game 说的，给了却认不出的也不行；chosen 是他在设置里选的；screen 是画面上看着是哪个服，不给就不看。opened：游戏已经开着，只差进去。"""
    if KO in (proof and proof.lang, screen):
        return f"{NOT_MADE}。请改开国服、日服或者繁中服的游戏，再点开始。"
    if chosen in NAMES:
        lang, said = chosen, f"你在设置里选的是{NAMES[chosen]}（选错了可以去改）"
    elif proof and proof.lang in NAMES:
        lang, said = proof.lang, f"{'开着' if opened else '找到'}的游戏{'' if proof.sure else '像'}是{NAMES[proof.lang]}的"
    elif screen in NAMES:
        lang, said, opened = screen, f"画面上看着是{NAMES[screen]}", True
    elif proof and proof.lang != CN:
        lang, said = None, "没认出这个游戏是哪个服的"
    else:
        return ""
    if opened:
        return f"{said}，软件不会替你点启动器和「开始旅程」。请自己登录，进到大世界，再点开始。"
    return f"{said}，软件不会替你开。请用{STARTERS.get(lang, '它自己的启动器')}打开游戏、登录，进到大世界，再点开始。"


def raw_texts(boxes):
    """没转成国服用词以前的字。认是哪个服只能看这个：转过的「開始旅程」和国服一个字不差。"""
    return [raw if isinstance(raw := getattr(box, "raw_name", None), str) else box.name for box in boxes]


def looks_abroad(texts):
    """这一屏原来的字像哪个外服，不像是 None。国服偶尔会有一块读成繁体，所以外服的写法比国服独有的写法多才算。「公告」哪个服都这么写，两边都不算。"""
    said = Counter(lang for text in texts if (lang := detect(text)) != CN or _written_here(text))
    abroad = [lang for lang in NAMES if said[lang]]
    return (JA if JA in abroad else abroad[0]) if sum(said[lang] for lang in abroad) > said[CN] else None


LAUNCHER_STALE_LIMIT = 3
# 游戏或启动器开在用户自己的桌面上。同一个服的启动器，一台电脑只能开一个（它占着 Global\\LauncherMutex_品牌_游戏号_渠道号，点叉也只是缩到右下角），
# 后台再开，后开的那个自己就退了；它管的那份游戏在哪个桌面上开着，它都写「运行中」，不给再开。maybe_here 是说不准的，只提醒
HERE = {
    "game_here": "游戏在你自己的桌面上开着，后台开不了第二个。请先把它关掉，启动器也退出（右下角找到它的图标，点右键，选「退出启动器」），再点开始。",
    "launcher_here": "启动器在你自己的桌面上开着，后台开不了第二个。请在右下角找到它的图标，点右键，选「退出启动器」，再点开始。",
    "maybe_here": "自己桌面上好像也开着这个游戏，后台那个可能开不起来。等很久都没动静的话，请把它退出，右下角的图标也看一眼，再点一次开始。",
}
# 等启动器没等到：看到的是什么，就说什么。键是日志里写的代号
NOT_OPENED = {
    "no_window": "启动器在后台桌面里没有出现。请到「后台桌面」里看看有没有弹出来的框挡着，自己打开启动器，点「启动游戏」，进到大世界，再点开始。",
    "window_here": "启动器在后台桌面里没有出现，多半是你自己的桌面上还开着游戏或启动器。请把游戏关掉，再看看右下角有没有启动器的图标，有就点右键，选「退出启动器」，再点开始。",
    "no_picture": "启动器打开了，可是一直截不到它的画面。请到「后台桌面」里自己点「启动游戏」，进到大世界，再点开始。",
    "no_button": "启动器打开了，可是认不出「启动游戏」那个按钮。请到「后台桌面」里看看它写着什么，自己点「启动游戏」，进到大世界，再点开始。",
    "checking": "启动器一直在检查版本，等了很久还没好。请到「后台桌面」里看看，等它出现「启动游戏」，再点开始。",
    "running": "启动器写着游戏正在运行，可是后台桌面里没有游戏。请看看你自己的桌面上是不是开着，把它关掉，再点开始。",
    "no_reaction": "点了「启动游戏」，启动器没有反应。请到「后台桌面」里自己点一次「启动游戏」，进到大世界，再点开始。",
    "no_game": "点了「启动游戏」，等了很久游戏也没有出来。请到「后台桌面」里看看启动器写着什么，把游戏开到大世界，再点开始。",
}
UPDATE_FIRST = "启动器要先更新游戏。请到「后台桌面」里点「更新」，等它装完、出现「启动游戏」，再点开始。"
# 启动器自己要更新：那个框上写着「退出启动器」「立即更新」，游戏的更新没有前一个（2026-12-31 实机）
UPDATE_LAUNCHER = "启动器自己要更新，不是游戏要更新。请到「后台桌面」里点「立即更新」，等启动器自己重新打开、出现「启动游戏」，再点开始。"
LAUNCH_UNCLEAR = "未能确认官方启动器状态"      # 不知道启动器开没开成。不能再开一次


def try_again(reason) -> str:
    """停下来的话大多是写给跑图看的。作业和软件打开时没有「开始跑图」，换成「再试一次」；只报了状态的，补上该怎么办。"""
    if isinstance(reason, SignedOut):
        return re.sub("再点(?:一次)?开始", "再试一次", str(reason))
    text = re.sub("(?:再|重新)(?:点开始|开始跑图|开始|开跑)", "再试一次", str(reason)).replace("子会话", "后台桌面").rstrip("。")
    return text + ("。" if "请" in text else "。请到后台桌面里弄好，再试一次。")


PAID_PAGE = "遇到氪金画面"
OUT = "游戏把号退出来了"            # 那个「退出登录」的框，是哪一种、怎么说的跟在后面（kicked.Out）
NOT_FRONT = "游戏不在后台桌面的最前面，软件没有动它。请到后台桌面里点一下游戏，再点继续。"
STILL_THERE = "游戏里弹出了一个要你自己点的提示框，软件没能关掉。请到后台桌面里点它右上角的 ×，再点开始。"
BOXES, FADE_S = 2, 5.               # 断线的框最多替他关这么多次；点了 × 以后，这么久还在才算没关掉
INSIDE, STRANGE = "停在游戏里的某一页", "停在没见过的一页"      # 不用重开游戏，关掉那一页就是大世界。怎么走由外面定（camera.enter_world）
LOADING = "游戏自己的加载画面"               # 只等。它说明用户已经登好了
STORY = "正在放剧情"
WAIT_S, SURE_S = 180, 8                         # 下面几种等这么久；一直是它，过了这么久才算数：标题页淡入、刚进大世界的那几眼也很像
# 已经在游戏里面、只能等的几种：(刚看到时说什么, 等过了头说什么)。认是哪一种在 channel/lost.py
WAITS = {
    "正在打架": ("有奇波在打你，软件先等着。请打完或者跑开，之后会自己接着走，最多等 3 分钟", "角色还在打架，等了 3 分钟也没停。请打完或者跑开，再点继续。"),
    STORY: ("游戏像是正在放剧情，软件不会乱点。请看完这段剧情，看完会自己接着走；要是停在别的画面，请关掉它。最多等 3 分钟",
            "游戏像是还在放剧情，已经等了 3 分钟。请看完这段剧情，再点继续。"),
    "小地图认不出": ("看着已经在大世界了，可是左上角的小地图认不出来，软件先等着。请看看它是不是被挡住了", "看着已经在大世界了，可是左上角的小地图一直认不出来。请看看它是不是被挡住了，再点继续。"),
}
SIGN_IN = "游戏要登录。请到「后台桌面」里登录，登好以后会自己接着进大世界，最多等 10 分钟"
DESK_SIGN_IN = "后台桌面还没登录进去。请到「后台桌面」页看看，是不是停在输密码那一步（填 Windows 的登录密码，不是 PIN）。进到桌面以后会自己接着走"
DESK_LATE = "后台桌面登录好了，正在等软件的助手起来，和密码没关系。Windows 问要不要允许的，点「是」。起来以后会自己接着走"
DESK_UNSURE = "后台桌面连上了，说不准停在哪一步。请到「后台桌面」页看一眼：停在输密码的，填 Windows 的登录密码（不是 PIN）；已经看到桌面的，点「再试一次」。弄好以后会自己接着走"
ASKS = {SIGN_IN, DESK_SIGN_IN, DESK_LATE, DESK_UNSURE, *(note for note, _ in WAITS.values())}        # 要用户动手的几句。光写进日志他看不到
LOOKED = (INSIDE, STRANGE, LOADING, *WAITS)      # 照场景表再认一遍才有的几种（channel/lost.py）。只看不动的地方都当「未知」
RESOURCE_PROMPTS = ("需要更新", "需更新", "本地资源需要", "本地資源需要",
                    "发现新版本", "发现更新", "立即更新", "更新资源", "资源更新", "资源需下载",
                    "资源下载", "下载资源", "下载中", "正在下载", "暂停下载", "下载游戏",
                    "更新中", "更新游戏", "版本过低", "版本不一致", "安装中", "正在安装",
                    "修复中", "需要修复", "检查更新", "正在校验", "更新客户端",
                    "立即下载", "开始下载", "开始更新", "立即安装", "立即修复", "资源合并中")


# 头一次进游戏要下载、校验、编译画面，常常超过 3 分钟。画面上的数字还在变就接着等：每变一次最多再等 PROGRESS_S，一共不超过 PROGRESS_MOST_S。后一个写 0 就是老样子
PROGRESS_S, PROGRESS_MOST_S = 120., 2400.
# 看着像没见过的一页、像剧情，上面却写着数字的：头一回见先等 FIRST_S 看它变不变；变过的，停了 STILL_S 才不当成在准备资源。后一个要比 PROGRESS_S 短，到点以前还轮得到去按 Esc
FIRST_S, STILL_S = 10., 90.
_NUMBERS = re.compile(r"(?:\d+(?:\.\d+)?(?:[KMGT]i?B)?/)?\d+(?:\.\d+)?[KMGT]i?B|\d{1,3}(?:\.\d+)?%", re.IGNORECASE)


def progress_text(boxes) -> str:
    """这一眼写着的进度：百分之几、几 MB、几 GB，连成一小串。没有是空串。"""
    names = (unicodedata.normalize("NFKC", "".join(str(box.name).split())) for box in boxes or ())
    return " ".join(one for name in names for one in _NUMBERS.findall(name))[:60]


class Progress:
    """进度还在不在走。两种桌面都用，钟由外面给：prepare 给的是电脑的钟，_until_title 给的是等了多少秒。"""

    def __init__(self, began):
        self.most, self.until, self.at = began + PROGRESS_MOST_S, -math.inf, -math.inf         # until：凭进度最多等到什么时候；at：最近一次变
        self.seen, self.changes, self.next_say = deque(maxlen=4), 0, math.inf       # 停在一个数上、这一眼那一眼认成两三样的，不算在走

    def see(self, text, now):
        if text and text not in self.seen:
            self.seen.append(text)
            self.changes += 1
            self.at = now
            self.until = max(self.until, min(now + PROGRESS_S, self.most))
            if self.changes == 1:
                self.next_say = now + 20.       # 平常进游戏也闪过几个百分数，不用说

    def moving(self, now):
        """真的变过，而且没停多久。画面上本来就写着一个数的不算。"""
        return self.changes > 1 and now < self.until

    def busy(self, text, now):
        """这一眼就写着数字（text），而且刚变过：这一屏是在准备资源。画面上已经没有数字了的，前面走得再欢也不算。"""
        return bool(text) and now < self.most and now - self.at < (STILL_S if self.changes > 1 else FIRST_S)

    def due(self, now):
        """该不该说一声到哪了。半分钟最多一句。"""
        if not self.moving(now) or now < self.next_say:
            return False
        self.next_say = now + 30.
        return True


def _normalised_names(names: list[str]) -> list[str]:
    return ["".join(name.split()).strip(" ·•∙.。・-—")
            for name in names if isinstance(name, str)]


def _resource_matches(names: list[str]) -> tuple[str, ...]:
    """返回触发资源阻断的本地文本线索，供诊断日志使用。"""
    parts = _normalised_names(names)
    text = "".join(parts)
    matches = [word for word in RESOURCE_PROMPTS if word in text]
    matches.extend(name for name in parts if name in ("更新", "下载", "安装", "修复"))
    if ("本地资源" in text and "更新" in text
            and any(word in text for word in ("提示", "确定", "退出"))):
        matches.append("本地资源+更新+操作词")
    return tuple(dict.fromkeys(matches))


def resource_prompt(names: list[str]) -> bool:
    """合并相邻 OCR 框，避免「需要」「更新」在遮罩里被各自漏掉。"""
    return bool(_resource_matches(names))


WORLD_WORDS = ("编队", "骑乘", "开启骑乘轮盘", "星结奇波", "唤回奇波", "动作表情")
HOME_WORDS = ("家园中枢",)


def world_text(names):
    """技能栏被跟随的奇波或景物挡住时（2026-12-10 实测卡 3 分钟），用大世界界面才有的文字判断：
    右侧「编队 / 骑乘 / 开启骑乘轮盘 / 星结奇波 / 动作表情」至少认出三项。只读画面文字。
    不看左上角 Esc：实测会被读成「Eso」。"""
    names = [canonical(name).replace(" ", "").strip() for name in names]
    return sum(any(word in name for name in names) for word in WORLD_WORDS) >= 3


def home_text(names):
    """家园右侧固定入口。这个证据只表示已进入家园，不能单独放行菜单画面。"""
    names = [canonical(name).replace(" ", "").strip() for name in names]
    return any(word in names for word in HOME_WORDS)


def home_confirm_box(boxes):
    """返回家园退出确认框中的唯一确认按钮，无法唯一确认时返回 None。
    要认到「是否…离开家园」这句问话：家园画面上一直写着「离开家园」，光凑得出这几个字会把退出游戏的框也点掉。"""
    names = [canonical(getattr(box, "name", "")).replace(" ", "").strip()
             for box in boxes]
    candidates = [box for box, name in zip(boxes, names) if name in ("确认", "确定")]
    if len(candidates) == 1 and re.search("是否.{0,2}(?:退出|离开)家园", "".join(names)):
        return candidates[0]
    return None


# Esc 主菜单底部的固定入口（OCR 名字两端的「·」已去掉）。Claude
MENU_WORDS = ("帮助", "心得", "家园中枢", "家园", "背包", "星临图志", "星源之庭", "成就")

# 标题画面进入按钮：现版本是「开始旅程」。Claude
ENTRY_WORDS = ("点击进入", "进入游戏", "开始游戏", "点击进入游戏", "开始旅程", "重新连接", "重新连接游戏")


_PASSIVE_CHECKS = ("检查中", "正在检查", "正在校验", "校验中")
UPDATE_WORDS = ("更新", "下载", "修复", "安装", "暂停")
_RESOURCE_ACTIONS = (*UPDATE_WORDS, "校验", "检查中", "正在检查")
_STATIC_UPDATE_WORDS = ("更新说明", "任务已更新", "活动更新", "版本说明", "公告更新")
_LOGIN_WORDS = ("登录", "登陆", "密码", "验证码", "手机号", "账号", "帐号", "扫码", "授权",
                "实名认证", "身份证", "用户协议", "隐私政策")
_LAUNCHER_ACTIONS = ("立即", "允许", "跳过", "重启", "前往", "打开", "关闭", "选择", "切换", "同意", "检查")
_MODAL_WORDS = ("确定", "确认", "取消", "退出", "同意", "拒绝", "继续", "重试", "知道了",
                "弹窗", "提示", "警告", "异常", "错误", "失败", "是否", "稍后", "返回登录")


def _passive_check(names: list[str]) -> bool:
    """只有整帧唯一一个无操作的检查状态可等待。标题、启动按钮和其它框都不豁免。"""
    return len(names) == 1 and names[0].rstrip("…") in _PASSIVE_CHECKS


def _startup_matches(names: list[str]) -> tuple[str, ...]:
    # 启动比大世界内的普通任务文字更严格。合框只用于否决，不能拼出可点的按钮。
    if _passive_check(names):
        return ()
    joined = "".join(names)
    rules = list(_resource_matches(names))
    # 启动器的静态公告经常带「更新」字样。单独出现这些标签时，不能把已完成的资源更新再次拦下。
    for word in _RESOURCE_ACTIONS:
        if word == "更新" and any(static in joined for static in _STATIC_UPDATE_WORDS):
            continue
        if word in joined:
            rules.append(word)
    if rules:
        rules.extend(word for word in ("确定", "确认", "取消", "退出") if word in joined)
    return tuple(dict.fromkeys(rules))


def _context_resource_prompt(names: list[str]) -> bool:
    """保留原诊断入口。标题页没有独立豁免。"""
    return bool(_startup_matches(_normalised_names(names)))


def _paid(names: list[str], *, exempt: str = "") -> bool:
    # 保留原框边界和合框两种读法。例如「6元」「素材」合并后会变成「6元素材」。
    text = "".join(names)
    return bool(PRICE.search("\n".join(names)) or PRICE.search(text)
                or any(word != exempt and word in text for word in _PAYMENT_WORDS))


def daily_claim(boxes) -> bool:
    """每天头一次进游戏时领月卡的那一屏，自己会倒数过去。同一屏上还有别的付费字样、价格、「前往」的，不算。"""
    names = _normalised_names([canonical(box.name) for box in boxes])
    text = "".join(names)
    return (("任意处领取今日订阅" in text or "累计订阅剩余" in text) and "前往" not in text
            and not (PRICE.search("\n".join(names)) or PRICE.search(text))
            and not any(word in text for word in _PAYMENT_WORDS if word not in ("订阅", "月卡")))


def _modal(text: str) -> bool:
    # 开场厂商画面的健康忠告「抵制不良游戏，拒绝盗版游戏…」是固定文字，没有按钮（2026-12-21 实测被当成弹窗）。
    text = text.replace("适龄提示", "").replace("退出骑乘", "").replace("拒绝盗版游戏", "")
    return any(word in text for word in _MODAL_WORDS)


# 标题页底部两行版权信息的字段名。2026-12-20 实测第二行以「审批文号」开头，不在原名单里，
# 整行被当成未知文字，「开始旅程」因此从未被点击。OCR 也可能把一行拆成几个字段。
_TITLE_FOOTER_FIELDS = ("游戏著作权人", "著作权人", "出版单位", "出版服务单位", "运营单位", "批准文号", "审批文号",
                        "著作权登记号", "出版物号", "网络游戏出版物号", "ISBN", "©", "Copyright")


def _title_label(name: str) -> bool:
    """入口周围只接受静态标题、版本和备案信息，未知文字不能与入口一起放行。"""
    return (name in ("蓝色星原", "蓝色星原：旅谣", "蓝色星原:旅谣", "旅谣", "适龄提示", "16+", "CADPA")
            or name.upper() == "AZURPROMILIA"
            or re.fullmatch(r"(?:AppVer|ResVer)(?:[:：]?[a-zA-Z0-9._-]+)?", name) is not None
            # 标题页淡入时版本号可能只读出开头几个字母（2026-12-21 实测「App」）。
            or (len(name) >= 3 and ("AppVer".startswith(name.rstrip(":：")) or "ResVer".startswith(name.rstrip(":："))))
            # 资源版本那行很淡，OCR 常丢掉「ResVer」前缀，只剩一长串数字、点和冒号（2026-12-21 实测）。
            or (len(name) >= 16 and re.fullmatch(r"[:：]?\d+(?:[.:：]\d+){2,}", name) is not None)
            or name.startswith(_TITLE_FOOTER_FIELDS)
            or re.fullmatch(r"国新出审[〔\[【(（]\d{4}[〕\]】)）]\d+号", name) is not None
            or "ICP备" in name or "公网安备" in name)


def _title_entry(names: list[str]) -> bool:
    """只供已有的标题诊断使用，不能授权忽略资源提示或点击。"""
    parts = _normalised_names(names)
    text = "\n".join(parts)
    return ((title_screen(text) or ("AppVer" in text and "ResVer" in text))
            and sum(name in ENTRY_WORDS for name in parts) == 1)


# 一两个字符也可能是按钮：关闭键、是/否、OK。这些永远不算图标碎片。
_CONTROL_GLYPHS = frozenset(("×", "✕", "✖", "X", "√", "✓", "是", "否", "OK", "NO", "GO", "ON"))
_ICON_NOISE_LIMIT = 6


_BUTTON_CHARS: frozenset[str] | None = None


def _button_chars() -> frozenset[str]:
    """按钮和提示里会出现的字。OCR 把按钮拆成单字、中间又隔着别的框时，合并读法查不到，靠这张表拦下。"""
    global _BUTTON_CHARS
    if _BUTTON_CHARS is None:
        _BUTTON_CHARS = frozenset("".join((
            *_MODAL_WORDS, *_LOGIN_WORDS, *RESOURCE_PROMPTS, *_RESOURCE_ACTIONS, *_PAYMENT_WORDS,
            *ENTRY_WORDS, *START_WORDS, "立即", "允许", "跳过", "重启", "前往", "打开", "关闭", "选择",
            "切换", "点击", "元円圆")))
    return _BUTTON_CHARS


def _icon_noise(name: str) -> bool:
    """标题页右侧一列图标会被 OCR 读成零碎字符（2026-12-20 实测「然」「G」「MJ」）。
    只放过：只剩装饰点的空框、单个字、两位英文数字。符号、是/否/OK 一类按钮、
    以及任何可能是按钮一半的单字都不放过。更长的未知文字照旧拦下。"""
    if not name:
        return True
    if not name.isalnum() or name.upper() in _CONTROL_GLYPHS:
        return False
    if len(name) == 1:
        return name not in _button_chars()
    return len(name) == 2 and name.isascii()


def _title_furniture(name: str, box, size) -> bool:
    """标题页上位置固定的那几样被认断、认错了：右边一列图标、左上角版本号、底下版权行、断成两截的「开始旅程」。

    2026-12-26 实测：背景在动，大约每八眼就有一眼把图标认成「中」、把版本号或版权行认断，连着三眼赶上就停在标题页。
    只看位置和大小，别处的字照旧算没见过的。size：这张图的（高, 宽）。"""
    h, w = size
    try:
        x, y, high, wide = (box.x + box.width / 2) / h, (box.y + box.height / 2) / h, box.height / h, box.width / h
    except (AttributeError, TypeError, ZeroDivisionError):
        return False
    if w / h - x < .12 and .38 < y < .78:
        return (max(high, wide) < .055 and len(name) <= 2 and name.upper() not in _CONTROL_GLYPHS
                and not set(name) & (_button_chars() - {"中"}))
    if y < .1 and x < .6:
        return re.fullmatch(r"[A-Za-z]{0,7}[:：]?[\d.,:：]{12,}", name) is not None
    if y > .9:
        return any(word in name for word in _TITLE_FOOTER_FIELDS)
    return abs(x - w / h / 2) < .1 and .78 < y < .86 and name in ("开始", "旅程", "开始旅", "始旅程")


def _ambiguous_entry(names: list[str], *, launcher: bool, on_title: bool | None = None) -> bool:
    """on_title：是不是标题页。先去掉过固定那几样的，照没去掉以前的字判，不然弹框盖住按钮时会当成没弹框。"""
    targets = START_WORDS if launcher else ENTRY_WORDS
    count = sum(name in targets for name in names)
    if on_title is None:
        on_title = title_screen("\n".join(names))
    if not count and (launcher or not on_title):
        return False
    if count > 1:
        return True
    unknown = [name for name in names
               if name not in targets and not _title_label(name)
               and not (launcher and (name == "公告" or name in _STATIC_UPDATE_WORDS))]
    if launcher:
        return bool(unknown)
    return len(unknown) > _ICON_NOISE_LIMIT or not all(_icon_noise(name) for name in unknown)


_UPDATE_BUTTON_WORDS = (*UPDATE_WORDS, "确定", "确认", "取消", "退出", "重试", "继续", "同意", "拒绝", "前往", "立即", "稍后")


def _update_button(names: list[str]) -> bool:
    """更新画面上有没有要玩家点的按钮。按钮是单独一小块短文字；「正在…」「…中」的进度行不算。"""
    return any(len(name) <= 6 and not name.startswith("正在") and not name.endswith("中")
               and any(word in name for word in _UPDATE_BUTTON_WORDS) for name in names)


def _boot_progress(names: list[str]) -> bool:
    """游戏进标题页前的自动检查进度：整帧除标题文字外只有一行「正在检查更新…(98.00%)」这类状态。

    2026-12-21 实测这一行被当成更新提示。没有按钮、没有别的文字才算；下载、失败、发现新版本都不算。
    """
    rest = [name for name in names if not _title_label(name)]
    return (len(rest) == 1 and re.fullmatch(
        r"正在(?:检查|校验)(?:更新|资源|文件)?[.…·]*(?:[（(]\d{1,3}(?:\.\d{1,2})?%[）)])?", rest[0]) is not None)


EXTRA_TITLE = False        # 新版两种桌面都验过再开
LOOSE_S = 8.
_watching = ContextVar("watching_title", default=None)


def loose_entry(boxes, size):
    """仅容许上方角落多一行字。只交出真实入口，不给猜测的位置。"""
    names = _normalised_names([canonical(b.name) for b in boxes])
    text = "".join(names)
    if (not title_screen(text) or names.count("开始旅程") != 1 or sum(n in ENTRY_WORDS for n in names) != 1
            or _paid(names) or _startup_matches(names) or _modal(text) or kicked.likely(names)
            or any(w in text for w in (*_LOGIN_WORDS, *_LAUNCHER_ACTIONS, "公告", "领取", "加载", "连接", "编译"))
            or any(n.upper() in _CONTROL_GLYPHS for n in names) or looks_abroad(raw_texts(boxes))
            or any(detect(b.name) in NAMES for b in boxes) or progress_text(boxes)):
        return None
    more = [b for n, b in zip(names, boxes) if n != "开始旅程" and not _title_label(n)]
    if len(more) != 1 or not re.fullmatch(r"[一-龥A-Za-z0-9·：.]{3,24}", more[0].name):
        return None
    h, w = size
    button, line = boxes[names.index("开始旅程")], more[0]
    if button.name.strip(" ·•∙.。・-—") != "开始旅程" or hasattr(button, "base"):
        return None
    try:
        if (all(0 <= b.x < b.x + b.width <= w and 0 <= b.y < b.y + b.height <= h for b in (button, line))
                and line.y + line.height <= .25 * h and (line.x + line.width < .35 * w or line.x > .65 * w)
                and .4 * w <= button.x + button.width / 2 <= .6 * w and .74 * h <= button.y + button.height / 2 <= .90 * h):
            return button
    except (AttributeError, TypeError):
        return None


class TitleWatch:
    """每次等标题独用一份。未满八秒还是原来的说不准，不带点击位置。"""
    def __init__(self):
        self.reset()

    def reset(self):
        self.first = None
        self.ready = False

    def saw(self, boxes, size, now):
        box = loose_entry(boxes, size)
        if box is None:
            self.reset()
            return None
        here = tuple(n for b in boxes for n in (b.x + b.width / 2, b.y + b.height / 2))
        key = (size, tuple(b.name for b in boxes))
        if self.first is None or self.key != key or max(abs(a - b) for a, b in zip(here, self.at)) > 4:
            self.first, self.key, self.at = now, key, here
        self.ready = now - self.first >= LOOSE_S
        return box

    def inspect(self, read, frame, review=False):
        # 不改相机的接口。仅这一次认字能用计时，仍从相机原有的外服、自动进入、重开次数检查走。
        self.review, self.target = review, None
        token = _watching.set(self)
        try:
            state, box = read(frame)
        finally:
            _watching.reset(token)
        if self.target is None or state != ("点击" if review else _TITLE_UNCLEAR):
            self.reset()
        if review and state == "点击" and not self.ready:
            return "未知", None
        if self.ready and not review:
            return "点击", self.target
        return state, box


def decision(boxes, world, allow_paid=False, close_monthly=False, *, lang=None, size=(1080, 1920), raw=None):
    """raw 是没转过的字，用来认是哪个服；给空的就是已经知道是国服，不用认。不给的只在标题页认，字从 boxes 里取。"""
    abroad = next((one for one in (lang, *(detect(b.name) for b in boxes)) if one in NAMES), None)
    # 标题按钮前后有装饰点，OCR 会读成「·开始旅程」（2026-12-10 1.0.4 实测停在标题画面）。Claude
    names = _normalised_names([canonical(box.name) for box in boxes])
    text = "\n".join(names)
    joined = "".join(names)
    if raw is None and (title_screen(text) or any(name in ENTRY_WORDS for name in names)):
        raw = raw_texts(boxes)
    abroad = abroad or raw and looks_abroad(raw)
    if _passive_check(names) or _boot_progress(names):
        return "等待", None
    # 自动登录成功后顶部闪过「…欢迎回来」和「切换账号」（2026-12-21 实测）。横幅自己会消失，只等不点；
    # 除这一个按钮外还有别的登录字样，仍按登录页停下。
    welcome = any("欢迎回来" in name for name in names) and names.count("切换账号") == 1
    login_names = [name for name in names if name != "切换账号"] if welcome else names
    before_login = "".join(login_names)
    login_text = free_login(login_names, before_login)
    if activity(names) and not any(word in login_text for word in LOGIN_HARD) and not any(login_button(n, suffix=False) for n in names):       # 游戏里的活跃页：「每日登录」「累计登录 5 天」是任务，不是要登录。盖着要密码、验证码的框的不算
        return "未知", None
    if any(word in login_text for word in _LOGIN_WORDS):
        return "需要手动登录", None
    if _startup_matches(names):
        # 主人 2026-12-21：「加载时间不是一直一模一样的，只要你识别到开始旅程就点击进入游戏」。
        # 进标题页前的检查、下载、更新完毕等进度和提示没有按钮，只等；有按钮要玩家点、
        # 或者和标题入口同屏出现时，照旧停下，不代点。
        if (_update_button(names) or _modal(joined) or _paid(names)
                or any(name in ENTRY_WORDS or name in START_WORDS for name in names)):
            return "需要手动处理游戏更新", None
        return "等待", None
    # 开机健康提示页（「警告：游戏前详阅读」加癫痫说明）是静态说明，没有按钮，几秒后自己消失。
    # 2026-12-20 实测它含「警告」被当成弹窗，启动准备因此暂停。登录和更新判断在前，不受影响。
    if "游戏前详阅读" in joined and "癫痫" in joined and not any(n in ("确定", "确认", "取消", "退出", "同意", "拒绝") for n in names):
        return "等待", None
    if _modal(joined):
        return "需要人工确认弹窗", None
    if intro_reward(joined):
        return ("遇到氪金画面" if _paid(names) else "需要人工确认弹窗"), None
    if before_login != login_text:
        return ("遇到氪金画面" if _paid(names) else "未知"), None
    if welcome and not _paid(names):
        return "等待", None
    close = ("×", "✕", "关闭")
    # 大世界 HUD 已可见且没有弹窗按钮 → 就绪。任务栏文字（如「元素微粒转化」）不能当氪金词（2026-12-08 误判）。
    entry = ENTRY_WORDS
    # 大世界就绪只是不点击，任务栏/活动文字含付费词也照旧判就绪（2026-12-08 误判过），付费词只拦后面的点击分支。Claude
    # 奖励遮罩后可能还能看到小地图，不能据此判定已回到大世界。
    reward = "获得" in text and "空白处关闭" in text
    card = "月卡" in text and any(word in text for word in ("今日奖励", "每日奖励", "空白处关闭"))
    if daily_claim(boxes):
        return "等待", None
    menu_count = sum(word in names for word in MENU_WORDS)
    if home_text(names) and menu_count < 4 and not any(name in entry + close for name in names):
        return "家园", None
    if world and not (reward or card) and menu_count < 4 and not any(name in entry + close for name in names):
        return "就绪", None
    paid = _paid(names)
    if abroad:
        return ("遇到氪金画面" if paid else refusal(screen=abroad)), None
    if _ambiguous_entry([name for name, box in zip(names, boxes) if not _title_furniture(name, box, size)],
                        launcher=False, on_title=title_screen(text)):
        watch = _watching.get()
        if watch is not None and not paid and not world:
            watch.target = watch.saw(boxes, size, time.monotonic())
            if watch.review and watch.ready:
                return "点击", watch.target
        return ("遇到氪金画面" if paid else "需要人工确认标题画面"), None
    # 每日 04:00 月卡奖励「获得 … 点击下方空白处关闭」（2026-12-10 04:00 实拍）：开关打开且无购买字样时点下方空白处。Claude
    if (reward or card) and (not close_monthly or "前往" in joined or _paid(names, exempt="月卡")):
        return ("遇到氪金画面" if paid else "请手动关闭每日奖励画面"), None
    if reward:
        from types import SimpleNamespace
        return "点击", SimpleNamespace(base=(1920, 1080), x=950, y=962, width=20, height=20, name="关闭获得奖励", daily_layer="items")
    # Esc 主菜单：底部一排固定入口，右侧有「商城」入口按钮但不是购买画面。只点右上角 ✕ 关掉（1080p 约 1868,44）。
    # 2026-12-10 实测：轮盘误判后按 Esc 打开了主菜单，被当成氪金画面停了整轮。有价格/购买/充值字样仍按氪金画面处理。Claude
    if (sum(word in names for word in MENU_WORDS) >= 4
            and not _paid(names, exempt="商城")):
        from types import SimpleNamespace
        return "点击", SimpleNamespace(base=(1920, 1080), x=1850, y=26, width=36, height=36, name="关闭主菜单")
    if paid:
        if card:
            # 只关闭：有关闭键点关闭键，没有就点画面上方空白处。Claude
            from types import SimpleNamespace
            box = next((b for n, b in zip(names, boxes) if n in close
                        and getattr(b, "y", 1e9) < 270 and getattr(b, "x", 0) > 1100
                        and getattr(b, "width", 99) < 90), None)  # 只认右上角的关闭键（1080p 坐标）
            if box is not None:
                return "点击", SimpleNamespace(x=box.x, y=box.y, width=box.width, height=box.height,
                                              name="关闭月卡画面", daily_layer="card")
            return "点击", SimpleNamespace(base=(1920, 1080), x=960, y=120, width=20, height=20,
                                         name="关闭月卡画面", daily_layer="card")
        # 保留旧参数，付费界面不能因允许处理月卡而获得点击权限。
        return "遇到氪金画面", None
    elif "公告" in text:
        if (sum(name in close for name in names) != 1
                or any(name not in close and name != "公告" and not _title_label(name) for name in names)):
            return NOTICE_PAGE, None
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


class Found(NamedTuple):
    exe: Path
    proof: Proof                    # 哪个服，凭什么（servers.of_game）
    launcher: Path | None           # 官方启动器，WeGame 版没有（它文件夹里也有个同名的，不是这个）


# 卸载信息里的名字。日服的来自第三方资料（azur-promilia-optimizer，作者说在日服上试过），韩服的是按官网的名字推的，都没有亲眼看过
GAME_NAMES = ("アズールプロミリア", "azupro", "azurpromilia", "藍色星原", "蓝色星原", "아주르프로밀리아")


def games(read_uninstall=None, registry=None):
    """这台电脑上装着的游戏，哪个服的都算（只读注册表和文件名）。国服在前，有官方启动器的最前，韩服、认不出是哪个服的最后。
    新装的软件没连过游戏，设备里没有路径（2026-12-10 实测），全靠这里找。"""
    registry = servers.installs() if registry is None else registry
    spots = []                                      # 每一份装在哪：(是不是官方启动器装的, [可能的文件夹, …])，从最准的找起
    for name, location, icon, uninstall in (read_uninstall or _read_uninstall)():
        if not any(word in f"{name.replace(' ', '')}{location}{icon}{uninstall}".lower() for word in GAME_NAMES):
            continue
        icon, uninstall = Path(icon.split(",")[0].strip('"')), Path(uninstall.strip('"').split('" ')[0].split(" /")[0])
        near = [file.parent for file in (icon, uninstall) if file.name]
        whole = icon.name.lower() == LAUNCHER_NAME                      # 官方启动器有直接装在盘符底下的，别的不整个盘翻
        spots.append((whole, [folder for folder in [*([Path(location.strip('"'))] if location else []), *near, *(one.parent for one in near)]
                              if folder.is_absolute() and (whole or len(folder.parts) > 1)]))
    spots += [(False, [root]) for lang, roots in registry.items() if lang != CN for root in map(Path, roots) if len(root.parts) > 1]
    found = {}
    for official, folders in sorted(spots, key=lambda one: not one[0]):
        if game := next(filter(None, map(_game_in, folders)), None):
            found.setdefault(str(game).lower(), Found(game, of_game(game, registry=registry), launcher_path(game) if official else None))
    return sorted(found.values(), key=lambda one: (one.proof.lang is None, one.proof.lang != CN, one.proof.lang == KO, one.launcher is None))


class NotOurs(LaunchPaused):
    """找到的游戏不替他开。game 是那个程序，没有是 None：版本号还是要记的。"""
    def __init__(self, message, game=None):
        super().__init__(message)
        self.game = game


def pick(found, chosen=""):
    """装着的里面该开哪个，只会是国服的。found 是 games() 的样子，chosen 是他在设置里选的服。没有能开的抛 LaunchPaused，那句话直接给他看。"""
    if chosen in NAMES:
        raise NotOurs(refusal(chosen=chosen), next((one.exe for one in found if one.proof.lang == chosen), None))
    if ours := next((one for one in found if one.proof.lang == CN), None):
        if ours.launcher is None:
            raise LaunchPaused("只找到 WeGame 版游戏：请先在 WeGame 里启动游戏并进入大世界，再开跑")
        return ours
    if found:
        raise NotOurs(refusal(found[0].proof), found[0].exe)
    raise LaunchPaused("没找到游戏：请先用官方启动器打开一次游戏并进入大世界，再开跑")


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


def _found():
    try:
        return games()
    except Exception:
        return []


HOME_TOO = "想玩国服的，先到「设置」里「是哪个服」选国服。"


def game_path(manager):
    """要开的国服游戏在哪：连过的先算，没连过的找一遍。玩的是外服、认不出是哪个服的，抛 LaunchPaused：不替人开。"""
    chosen, last = game_version.chosen(), None
    for value in (manager.config.get("pc_full_path"), *(one.get("full_path") for one in list(manager.device_dict.values()))):
        path = Path(value or "")
        if path.is_absolute() and game_exe(path.name) and path.is_file():
            last = Found(path, of_game(path), None)
            if last.proof.lang == CN and chosen not in NAMES:
                return path                         # 连过的 WeGame 版也算：它文件夹里有自己的启动器，开的是那个
            if chosen in ("", last.proof.lang):     # 上回连的是这个，玩的多半就是它。他在设置里选了别的服的，接着找
                try:
                    pick([last], chosen)
                except NotOurs as error:            # 国服也装着的，说一声怎么换过去
                    if not chosen and last.proof.lang in NAMES and any(one.proof.lang == CN for one in _found()):
                        raise NotOurs(f"{error}{HOME_TOO}", error.game) from None
                    raise
    found = _found()
    return pick(found or ([last] if last else []), chosen).exe


LOOK_S = 20.                                        # 隔这么久看一次游戏还在不在。只看进程名，一次两毫秒


def game_open():
    """游戏在不在运行，日服、繁中服的也算。只看进程名。"""
    import psutil
    return any(game_exe(one.info["name"] or "") for one in psutil.process_iter(["name"]))


def note_version(game):
    """记下游戏是哪一版，好和本机的地形数据核对。每个服各记各的，认不出的、对不上的不记，都由 game_version.note 分。"""
    return game_version.note(game)


def look_once(manager):
    """自己开游戏的人不走 prepare()，不看一眼就永远不知道游戏更新过。游戏开着的时候不看它的文件夹。返回记下的版本号，没记是 None。"""
    if game_open():
        return None
    try:
        game = game_path(manager)
    except LaunchPaused as error:
        game = getattr(error, "game", None)         # 外服的不替他开，版本照记。没找到游戏，当作没见过
    return note_version(game) if game else None


def watch_version(manager, leaving, each=lambda opened: None):
    """软件开着时守着：一打开看一眼，每次发现游戏关了再看一眼。在后台线程里叫，leaving 亮了就走。manager() 每次现要，设备会换。
    each(游戏开没开)：每看一回叫一次。"""
    from src.kibo import guard11
    was, closed = None, 0                           # 第一次看见游戏开着的，之前记下的外服版本未必还是这一版
    while not leaving.is_set():
        try:
            now = game_open()
            if was is not False and not now:
                closed = 0
                at, read = time.time(), None
                game_screen.back()
                try:
                    read = look_once(manager())
                finally:
                    guard11.game_closed(at, read=read is not None, initial=was is None)
            elif now:
                if not was:
                    guard11.foreign_start(None if was is None else time.time() - 3 * LOOK_S - 2.)
                game_screen.mind()
            else:
                closed += 1
                if not closed % 2 and game_version.server() in (game_version.JA, game_version.TW):
                    look_once(manager())           # 关着游戏也会在启动器里更新。仍然只在关着时看
            was = now
            each(now)
        except Exception:
            logger.exception("没看成游戏是哪一版，过一会儿再看")
        leaving.wait(LOOK_S)


# 游戏要求从官方启动器启动（直接运行 exe 会提示「请使用启动器启动游戏」，主人 2026-12-10：不能绕过启动器）。
LAUNCHER_NAME = "launcher.exe"
LAUNCHER_WINDOW = {"exe": [LAUNCHER_NAME], "hwnd_class": "Chrome_WidgetWin_1", "title": None}
GAME_WINDOW = {"exe": GAME_EXES, "hwnd_class": "UnityWndClass", "title": None}
START_WORDS = ("启动游戏", "开始游戏")


def launcher_path(game):
    """游戏目录旁边的官方启动器，如 D:\\AzurPromilia\\1.0.2.2\\launcher.exe（多个版本取最新）。
    好多游戏的启动器都叫这个名字：旁边的文件夹，名字是版本号的才算它自己的。"""
    home, beside = Path(game).parent, Path(game).parent.parent
    found = [p for p in (beside / LAUNCHER_NAME, home / LAUNCHER_NAME, *home.glob(f"*/{LAUNCHER_NAME}"),
                         *(p for p in beside.glob(f"*/{LAUNCHER_NAME}") if re.fullmatch(r"\d+(?:\.\d+)+", p.parent.name))) if p.is_file()]
    if any(of_game(p).lang in NAMES for p in beside.glob("*/*.exe") if game_exe(p.name) and p.parent != home):
        found = [p for p in found if home in p.parents or HOME_PRODUCT in product(p)]        # 旁边还装着外服的：那边的启动器也这么摆，只要国服的
    return max(found, key=lambda p: p.stat().st_mtime, default=None)


HOME_PRODUCT = "蓝色星原"                            # 国服启动器文件上写的产品名「蓝色星原：旅谣」，繁中服写的是「藍色星原：旅謠」（2026-12-26 看过两边的文件）


def product(path):
    """程序文件上写的产品名，看不出来是空串。"""
    import win32api
    try:
        return "".join(win32api.GetFileVersionInfo(str(path), rf"\StringFileInfo\{language:04X}{page:04X}\ProductName") or ""
                       for language, page in win32api.GetFileVersionInfo(str(path), r"\VarFileInfo\Translation"))
    except (win32api.error, TypeError):
        return ""


def _processes():
    """现在开着的程序：[(会话号, 进程号, 小写的名字)]。只问系统一次，用管理员身份开的也看得到名字。"""
    import win32ts
    return [(session, pid, name.lower()) for session, pid, name, _user in win32ts.WTSEnumerateProcesses(0)]


def _path_of(pid):
    """程序在哪个文件夹。刚退出的返回 None，看不到的返回空串。"""
    import psutil
    try:
        return psutil.Process(pid).exe()
    except psutil.NoSuchProcess:
        return None
    except (psutil.Error, OSError):
        return ""


def running(session):
    """那个桌面里开着的游戏是哪个服（servers.of_game）。没开着、文件认不出的是 None：交给画面认。"""
    try:
        for where, pid, name in _processes():
            if where == session and game_exe(name) and (path := _path_of(pid)) is not None:
                proof = of_game(path or name)       # 看不到在哪个文件夹的，日服的名字还认得出
                return proof if proof.lang else None
    except Exception:
        logger.warning("没看成开着的游戏是哪个服", exc_info=True)
    return None


def own_running():
    """用户自己的桌面上开着的游戏是哪个服，见 running。"""
    from ok.child_session import win_api
    return running(win_api.current_session_id())


def here():
    """游戏开在哪个桌面上，就看那边开着的是哪个服，见 running。"""
    from ok.child_session import win_api
    from src.kibo.map_service import uses_child_session
    return running(win_api.child_session_id() if uses_child_session() else win_api.current_session_id())


LISTEN_S = 5.                                       # 翻一遍所有的进程要十来毫秒，界面每一拍都问，隔这么久才真去翻
_heard = float("-inf"), None                        # 几时翻的，开着的是哪个服


def heard():
    """这会儿开着的游戏是哪个服，见 here，几秒才真去看一回。没开着、认不出的是 None。"""
    global _heard
    if time.monotonic() - _heard[0] >= LISTEN_S:
        try:
            _heard = time.monotonic(), here()
        except Exception:
            logger.warning("没看成开着的游戏是哪个服", exc_info=True)
            _heard = time.monotonic(), None
    return _heard[1]


def playing():
    """现在玩的是哪个服：游戏开着就听那个游戏的文件，没开着、认不出的照上回玩的（game_version.server）。没碰到过外服的是 None。"""
    proof = heard()
    return proof.lang if proof else game_version.server()


def korean_here():
    """用户自己的桌面上开着的是韩服，返回要给他看的那句，不是的空串。后台桌面的由 camera.enter_world 看。"""
    proof = own_running()
    return refusal(proof) if proof and proof.lang == KO else ""


def on_own_desktop(game=None):
    """用户自己的桌面上开没开着游戏、启动器，后台因此开不开得了。返回 HERE 里的代号，没有就是空串。只看，不关。
    game 是要开的那个游戏的路径。后台已经有游戏的不管自己桌面上有什么；看不了的当没有，照旧往下走。"""
    from ok.child_session import win_api
    try:
        rows, own, child = _processes(), win_api.current_session_id(), win_api.child_session_id()
        there = {name for session, _pid, name in rows if session == child}
        if any(map(game_exe, there)):
            return ""
        right = launcher_path(game) if game else None               # WeGame 版找到的是它自己的那个。一个都没找到的，能不能开两个不知道
        # 装在哪：启动器有的直接放在这一层，有的在版本号的文件夹里
        home = right and (right.parent if right.parent in Path(game).parents else right.parent.parent)
        found = ""
        for _session, pid, name in (row for row in rows if row[0] == own):
            if game_exe(name):
                path = _path_of(pid)
                if path is None:                                     # 刚关掉，正好退干净了
                    continue
                if right and name == Path(game).name.lower() and Path(path or game) == Path(game):      # 看不到在哪的，照名字算
                    return "game_here"
                found = found or "maybe_here"                        # 别的服的、另一处装的，能不能一起开没见过
            elif name == LAUNCHER_NAME and name not in there:
                path = _path_of(pid)
                if path and home and Path(path).is_relative_to(home):
                    found = "launcher_here"
                elif path == "" or path and "azurpromilia" in path.lower():      # 看不到在哪的；别的服、别的渠道的。别的游戏的启动器也叫这个名字，不算
                    found = found or "maybe_here"
        return found
    except Exception:
        logger.warning("没看成自己的桌面上开没开着游戏", exc_info=True)
        return ""


def only_on_own_desktop():
    """游戏只开在用户自己的桌面上，后台桌面里没有。只看名字和会话号，不管是哪个服、装在哪。看不了的当没有。"""
    from ok.child_session import win_api
    try:
        where = {session for session, _pid, name in _processes() if game_exe(name)}
        return win_api.current_session_id() in where and win_api.child_session_id() not in where
    except Exception:
        logger.warning("没看成游戏开在哪边", exc_info=True)
        return False


def here_first(manager):
    """点了开始、还没去连后台桌面时先看一眼：肯定开不了的返回代号，别的都是空串。"""
    try:
        game = game_path(manager)
    except LaunchPaused:
        return ""                                   # 没找到游戏、WeGame 版，后面有它自己的话
    code = on_own_desktop(game)
    return "" if code == "maybe_here" else code


_NEWS_TABS = ("新闻", "活动", "公告")
_NEWS_DATE = re.compile(r"\d{2}[-./]\d{2}")


def _news_headlines(names, regions):
    """启动器的新闻列表：每行是「标题 + 右侧日期」，排在「新闻 / 活动 / 公告」页签下面。
    标题是静态公告，常带「更新」「维护」字样。2026-12-20 实测「12月17日更新维护停机公告」
    被当成更新提示，「启动游戏」因此四次没有点出去。
    三个页签必须各出现一次并排成一行，日期在页签行下方，标题在日期同一行的左侧。
    按钮、进度和弹窗文字不在其内。"""
    tabs = [regions[i] for name in _NEWS_TABS for i, other in enumerate(names) if other == name]
    if len(tabs) != len(_NEWS_TABS):
        return set()
    xs, ys = [x for x, _ in tabs], [y for _, y in tabs]
    if xs != sorted(xs) or max(ys) - min(ys) > .02:
        return set()
    dates = [(x, y) for i, (x, y) in enumerate(regions) if _NEWS_DATE.fullmatch(names[i])
             and 0 < y - max(ys) <= .16 and xs[0] - .05 <= x <= xs[-1] + .10]
    rows = set()
    for i, name in enumerate(names):
        x, y = regions[i]
        if len(name) < 6 or any(word in name for word in RESOURCE_PROMPTS):
            continue
        if any(abs(dy - y) <= .012 and 0 < dx - x <= .30 for dx, dy in dates):
            rows.add(i)
    return rows


# 「几月几日……公告」整句。旧约定只认三种写死的停机公告；2026-12-31 官方换了标题（「1月5日版本更新停机维护公告」「12月31日外挂违规行为处理公告」），
# 旁边两个页签颜色又淡，读不出来，「启动游戏」就没点。像是叫人做什么的那几个字在里面的不算；「预下载」只是说有这回事。
_ASKS = re.compile(r"立即|点击|需要|请|(?<!预)下载|安装|登录|充值|支付|购买|付费|确认|确定|同意|正在|检查")
_STOP_NOTICE = re.compile(r"\d{1,2}月\d{1,2}日(?!.*(?:立即|点击|需要|请|(?<!预)下载|安装|登录|充值|支付|购买|付费|确认|确定|同意|正在|检查))[\u4e00-\u9fff]{2,20}公告")


def _stop_notices(names, regions, button):
    """「几月几日……公告」这种标题，页签没认全时也认得出。2026-12-24 四次：三个页签只读出一两个，它就被当成要更新。
    三样都要：整句一字不差；同一行右边不远有「月.日」；在画面左半边、和按钮差不多高的那几行（弹窗在正中，更新按钮在右边）。
    「新闻」页签读得出来、就在它上头的，不管标题怎么写、是不是只读出半截，都是新闻：官方的标题常换写法（「……预下载公告」「……处理情况」）。叫人做什么的照旧不算。"""
    east, south = button
    tabs = [at for name, at in zip(names, regions) if name == "新闻"]                    # 整页只许有一块，有两块就说不准哪块是页签

    def listed(i):
        return (len(tabs) == 1 and 0 < regions[i][1] - tabs[0][1] <= .16 and 0 <= regions[i][0] - tabs[0][0] <= .15 and len(names[i]) >= 4
                and not _ASKS.search(names[i]) and not any(word in names[i] for word in RESOURCE_PROMPTS))
    return {i for i, name in enumerate(names) if (_STOP_NOTICE.fullmatch(name) or listed(i))
            and regions[i][0] < min(.5, east - .3) and -.12 <= regions[i][1] - south <= .03
            and any(_NEWS_DATE.fullmatch(names[j]) and x < .5 and abs(y - regions[i][1]) <= .012 and 0 < x - regions[i][0] <= .30
                    for j, (x, y) in enumerate(regions))}


_told = None                                        # 这回开启动器，上一次写进日志的是哪一种情形


def _tell_why_not(boxes, names, regions, raw, unknown, button):
    """按钮认出来了却不敢点，在日志里写下为什么。画面上的字不写，里面可能有名字、号码：
    命中的只写词表里的词，没见过的只写在哪、几个字、多有把握、像哪一类。start_via_launcher 看到写了新的一行就存一张图，
    要看原文，看本机 user_data/launch_shots；有登录字样的不存。"""
    global _told
    joined = "".join(raw)
    hits = [*_startup_matches(raw), *(w for w in (*_PAYMENT_WORDS, *_LOGIN_WORDS, *_LAUNCHER_ACTIONS) if w in joined)]
    if _modal(joined):
        hits += [w for w in _MODAL_WORDS if w in joined]
    if PRICE.search("\n".join(raw)) or PRICE.search(joined):
        hits.append("价格")
    hits = "、".join(dict.fromkeys(hits)) or "无"

    def kind(i):
        if _STOP_NOTICE.fullmatch(names[i]):
            return "带日期的公告"
        x, y = regions[i]
        if any(_NEWS_DATE.fullmatch(names[j]) and abs(v - y) <= .012 and 0 < u - x <= .30 for j, (u, v) in enumerate(regions)):
            return "带日期的标题"
        return "中文" if re.search(r"[\u4e00-\u9fff]", names[i]) else "字母" if re.search(r"[^\W\d_]", names[i]) else "数字符号"

    sure = lambda i: f"{getattr(boxes[i], 'confidence', None) or 0:.2f}"
    tabs = " ".join(f"{tab}{'有' if tab in names else '无'}" for tab in _NEWS_TABS)
    same = hits, tabs, tuple((kind(i), len(names[i])) for i in unknown)
    if _told == same:                                   # 同一个画面连着看几眼，只写一次
        return
    _told = same
    strange = "；".join(f"{kind(i)} {len(names[i])} 字，在 {regions[i][0]:.2f},{regions[i][1]:.2f}，把握 {sure(i)}" for i in unknown) or "无"
    logger.info("启动器先不点：命中=%s，没见过的=%s，页签=%s，按钮把握=%s", hits, strange, tabs, sure(button))


def launcher_labels(boxes, frame):
    """从官方启动器 OCR 中剥离静态公告，窗口化桌面帧只保留保守局部区域。像外服的启动器的，原来的字全部照给，下一步就不会点。"""
    if looks_abroad(raw := raw_texts(boxes)):
        return raw
    names = [b.name.replace(" ", "").strip() for b in boxes]
    if not hasattr(frame, "shape"):
        return names
    height, width = frame.shape[:2]
    # ChildSession 默认是 1920×1080，启动器窗口也按 16:9 画面捕获。
    # 旧的上限 1.72 把所有 16:9 帧排除，导致静态过滤和唯一按钮核验永远不生效。
    if not (width >= 800 and height > 0 and 1.60 <= width / height <= 1.82):
        return names
    regions = []
    for b in boxes:
        x, y = (b.x + b.width / 2) / width, (b.y + b.height / 2) / height
        if not (0 < x < 1 and 0 < y < 1 and 0 < b.width <= width and 0 < b.height <= height):
            return names
        regions.append((x, y))

    def unique(pattern, x, y, dx, dy):
        indices = [i for i, (u, v) in enumerate(regions)
                   if abs(u-x) <= dx and abs(v-y) <= dy and re.fullmatch(pattern, names[i])]
        return indices[0] if len(indices) == 1 else None

    # OCR 可能同时扫到桌面上的同名文件或快捷方式。先按启动器按钮的下半区
    # 选唯一候选，不能因为桌面噪声而放行任意一个同名框。
    exact = [i for i, name in enumerate(names) if name in START_WORDS]
    windowed = [i for i in exact
                if .50 < regions[i][0] < .97 and .50 < regions[i][1] < .98]
    if len(windowed) != 1:
        if exact:
            return names
        # 按钮还没显示出来的一帧（页面还在加载）：新闻标题同样是静态的，剥掉后等下一帧。
        # 这里没有按钮，不会产生点击；按钮位置上的更新、登录等字样照旧拦下。
        news = _news_headlines(names, regions)
        return [name for i, name in enumerate(names) if i not in news]
    start = unique("启动游戏", .805, .895, .04, .035)
    # 先处理实机启动器常见的宣传横幅。公告日期或标签 OCR 缺失时，
    # 完整布局分支不能运行，但固定横幅仍能证明这是官方启动器页面。
    promo = {i for i, name in enumerate(names)
             if regions[i][0] < .35 and regions[i][1] > .60
             and ("点击就玩" in name or "云·蓝色星原" in name
                  or "云.蓝色星原" in name)}
    # 启动器可以是桌面上的窗口，按钮会落在完整桌面帧的中下部。
    # 只接受唯一精确文字，且必须在右下区域，避免把桌面其它文字当成目标。
    candidates = [start] if start is not None else []
    candidates.extend(i for i in windowed if i not in candidates)
    headlines = _news_headlines(names, regions)
    for candidate in candidates:
        # 完整布局仍要求左下固定宣传语作为来源证据。窗口化布局的宣传语
        # 可能在桌面合成或 OCR 中丢失，只要右下唯一按钮和敏感词门禁通过，
        # 仍允许这个受限候选继续做二次核对。
        if not promo and candidate not in windowed:
            continue
        sx, sy = regions[candidate]
        news = headlines | _stop_notices(names, regions, regions[candidate])
        # 完整桌面帧中的启动器通常约占屏幕的 16:9 中央区域。按钮右下锚点
        # 只能推出一个有上限的区域，避免把任务栏、桌面图标和其它窗口混进门禁。
        # 区域内未知文字仍保留，交给 block_sensitive 触发人工确认。
        local = (max(0.0, sx - .52), min(1.0, sx + .08),
                 max(0.0, sy - .52), min(1.0, sy + .10))
        inside = {i for i, (x, y) in enumerate(regions)
                  if local[0] <= x <= local[1] and local[2] <= y <= local[3]}
        inside.discard(candidate)
        static = {"新闻", "活动", "公告", *(_STATIC_UPDATE_WORDS),
                  "云·蓝色星原", "云.蓝色星原", "点击就玩"}
        unknown = [i for i in inside
                   if i not in news and names[i] not in static
                   and not ("点击就玩" in names[i] or "云·蓝色星原" in names[i]
                            or "云.蓝色星原" in names[i])
                   and not re.fullmatch(r"(?:游戏|当前)?版本[号:：]*[0-9.]+", names[i])
                   and not re.fullmatch(r"\d{2}[-./]\d{2}", names[i])]
        # 按钮在整窗布局的固定位置时，这一帧就是启动器窗口本身：敏感词查全页。
        # 桌面帧里按钮在别处，窗口之外是桌面图标和任务栏，只查按钮附近。
        # 没见过的普通文字两种情况都只看按钮附近。
        scope = range(len(names)) if candidate == start else inside
        raw = _normalised_names([canonical(n) for i, n in enumerate(names)
                                 if i in scope and i not in promo and i not in news and i != candidate])
        joined = "".join(raw)
        blocked = (_startup_matches(raw) or _paid(raw) or _modal(joined)
                   or any(word in joined for word in (*_LOGIN_WORDS, *_LAUNCHER_ACTIONS)))
        confidence = getattr(boxes[candidate], "confidence", None)
        if blocked or unknown:
            _tell_why_not(boxes, names, regions, raw, sorted(unknown), candidate)
        if not blocked and not unknown and (confidence is None or confidence >= .65):
            return [names[candidate]]
    tabs = [unique(label, x, .795, .025, .02)
            for label, x in zip(("新闻", "活动", "公告"), (.26, .335, .405))]
    headline = unique(r"\d{1,2}月\d{1,2}日(?:更新维护停机|停机维护更新|停机更新维护)公告",
                      .30, .85, .055, .018)
    date = unique(r"\d{2}[-./]\d{2}", .425, .85, .025, .018)
    if None in (start, headline, date, *tabs) or not .90 <= getattr(boxes[start], "confidence", 0) <= 1:
        return names
    if any(detect(name) in NAMES for name in names):
        return names
    # 官方启动器左下角固定宣传语不是操作提示。它含有“点击”二字，必须
    # 先按位置剥离，否则会把真实的“启动游戏”按钮误判为未知操作。
    promo = set()
    for i, name in enumerate(names):
        x, y = regions[i]
        if x < .28 and y > .68 and ("点击就玩" in name or "云·蓝色星原" in name
                                    or "云.蓝色星原" in name):
            promo.add(i)
    # 仅删静态公告和固定宣传语再做全屏敏感检查，其他分框操作词仍然生效。
    raw = _normalised_names([canonical(n) for i, n in enumerate(names)
                             if i != headline and i not in promo])
    joined = "".join(raw)
    if (_startup_matches(raw) or _paid(raw) or _modal(joined)
            or any(word in joined for word in (*_LOGIN_WORDS, "立即", "点击", "允许", "跳过", "重启",
                                               "前往", "打开", "关闭", "选择", "切换", "同意", "检查"))):
        return names
    static = {headline, date, *tabs, *promo}
    static.add(unique(r"(?:游戏|当前)?版本[号:：]*[0-9.]+", .8, .96, .05, .02))
    # 专题海报的两行标题必须同时出现在左下角，不能仅凭文字长度过滤弹窗。
    poster = (unique(r"专题.?", .07, .685, .025, .02),
              unique(r"[\u4e00-\u9fff]·蓝色星原", .085, .85, .03, .02),
              unique(r"[\u4e00-\u9fff]{4}", .08, .885, .03, .018))
    if None not in poster:
        static.update(poster)
    for i, (x, y) in enumerate(regions):
        if len(names[i]) == 1 and ((.85 < x < .99 and .08 < y < .13 and not re.search(
                r"[\u4e00-\u9fff]", names[i])) or (.95 < x < .99 and .30 < y < .38 and names[i].isdigit())):
            static.add(i)
    return [name for i, name in enumerate(names) if i not in static]


def _launcher_target_boxes(boxes, frame):
    """返回经过同一坐标边界筛选的启动按钮框，拒绝桌面同名噪声和重复目标。"""
    exact = [box for box in boxes
             if canonical(getattr(box, "name", "")).replace(" ", "").strip() in START_WORDS]
    if len(exact) == 1 or not hasattr(frame, "shape"):
        return exact
    height, width = frame.shape[:2]
    if not (width > 0 and height > 0 and 1.60 <= width / height <= 1.82):
        return []
    lower = [box for box in exact
             if .50 < (box.x + box.width / 2) / width < .97
             and .50 < (box.y + box.height / 2) / height < .98]
    return lower if len(lower) == 1 else []


def launcher_decision(names):
    """启动器画面：只在认到「启动游戏」按钮时点击；需要更新/下载时不点，交给玩家。"""
    if any(detect(name) in NAMES for name in names):
        return "手动"
    names = _normalised_names([canonical(name) for name in names])
    text = "".join(names)
    if _passive_check(names):
        return "等待"
    if _startup_matches(names):
        return "更新"
    if (_paid(names) or any(word in text for word in _LOGIN_WORDS)
            or _modal(text) or _ambiguous_entry(names, launcher=True)):
        return "手动"
    if "运行中" in text or "游戏中" in text:
        return "运行中"
    if any(name in START_WORDS for name in names):
        return "启动"
    return "等待"


def _same_session(info, session):
    if (type(session) is not int or session <= 0
            or not isinstance(info, dict) or type(info.get("session")) is not int
            or info["session"] != session):
        raise LaunchPaused("子会话已切换")


def _window_state(info, session):
    _same_session(info, session)
    if type(info.get("exists")) is not bool:
        raise LaunchPaused("窗口状态未确认")
    return info["exists"]


def block_sensitive(names: list[str], *, launcher: bool = False) -> None:
    names = _normalised_names([canonical(name) for name in names])
    text = "".join(names)
    matches = _startup_matches(names)
    if matches:                                 # 命中的都是上面词表里的词，不是画面上的原文
        logger.info("启动核验暂停，原因=要更新（%s），界面=%s", "、".join(matches), "启动器" if launcher else "游戏")
        raise UpdateRequired()
    for blocked, reason in ((_paid(names), "付费提示"), (any(word in text for word in _LOGIN_WORDS), "登录提示"),
                            (_modal(text), "弹窗遮挡"), (_ambiguous_entry(names, launcher=launcher), "按钮或页面不明确")):
        if blocked:
            logger.info("启动核验暂停，原因=%s，界面=%s", reason, "启动器" if launcher else "游戏")
            raise (PageUnclear if launcher and reason == "按钮或页面不明确" else LaunchPaused)("需要人工确认登录、付费或弹窗")


def _waiting_window(info: dict[str, object], *, foreground: bool = True) -> tuple[int, ...]:
    """等待不能跨窗口。旧代理仅提供句柄，提供尺寸时也必须始终一致。

    foreground=False 用在等游戏加载：这段时间不做任何输入，子会话前台常常还是启动器，
    只核对是不是同一个窗口。点击前的核对仍然要求前台。
    """
    if info.get("exists") is not True or (foreground and info.get("foreground") is not True):
        raise LaunchPaused("等待期间窗口不在前台")
    keys = ("hwnd", "width", "height") if "width" in info or "height" in info else ("hwnd",)
    values: list[int] = []
    for key in keys:
        value = info.get(key)
        if type(value) is not int or value <= 0:
            raise LaunchPaused("等待期间窗口身份不明确")
        values.append(value)
    return tuple(values)


def _window_geometry(info: dict[str, object]) -> tuple[int, ...]:
    if info.get("exists") is not True:
        raise LaunchPaused("启动器窗口不存在")
    keys = ("hwnd", "width", "height") if "width" in info or "height" in info else ("hwnd",)
    values: list[int] = []
    for key in keys:
        value = info.get(key)
        if type(value) is not int or value <= 0:
            raise LaunchPaused("启动器窗口身份不明确")
        values.append(value)
    return tuple(values)


def _keep_block_shot(frame, names):
    """启动器被门禁拦下时在本机留一张截图，事后能看清是哪段文字。登录画面不留，保存失败不影响流程。"""
    text = "".join(_normalised_names([canonical(name) for name in names]))
    if getattr(frame, "ndim", None) != 3 or any(word in text for word in _LOGIN_WORDS):
        return
    try:
        save_shot(frame)
    except Exception:
        logger.info("启动器截图没有保存成功")


def _check_launcher_page(names, frame, *, shot=True, update_shot=True):
    """shot=False：这个画面已经留过图了。update_shot=False：更新提示还在等它自己消失的那几帧先不留，真正停下的那一帧才留。"""
    try:
        block_sensitive(names, launcher=True)
    except LaunchPaused as error:
        if shot and (update_shot or not isinstance(error, UpdateRequired)):
            _keep_block_shot(frame, names)
        raise


# 启动器首页不动时截图接口没有新画面：每次约等 4 秒返回空，约 10 秒后重建截图才出下一帧。
# 一次重建偶尔会漏掉首帧，按两轮留出次数。
_REVIEW_FRAME_TRIES = 8


def review_launcher(agent, session, window, east, south, read_text, check, *, sleep=time.sleep):
    """点「启动游戏」前的第二次核对：同一会话、同一窗口，新的一帧里按钮还在原位，且没有任何提示。
    启动器在不在前台不管：按钮有没有被盖住，由输入助手的命中测试判断，盖住了由它关掉挡着的窗口（主人 2026-12-21）。"""
    def verify(info):
        _same_session(info, session)
        if info.get("exists") is not True:
            raise LaunchPaused("\u542f\u52a8\u5668\u7a97\u53e3\u4e0d\u5b58\u5728")
        if (_window_geometry(info) != _window_geometry(window)
                or not (0 < east < info["width"] and 0 < south < info["height"])):
            raise LaunchPaused("\u542f\u52a8\u5668\u7a97\u53e3\u6216\u5c3a\u5bf8\u5df2\u53d8\u5316")
        check()

    if not all(type(window.get(key)) is int for key in ("width", "height")):
        raise LaunchPaused("\u542f\u52a8\u5668\u7a97\u53e3\u5c3a\u5bf8\u672a\u786e\u8ba4")
    verify(window)
    current = agent.call("window_info")
    verify(current)
    frame = agent.frame()
    # 2026-12-20 04:04 实测：页面静止，第二帧为空，被当成画面变化而放弃。
    # 空帧时重新核对窗口再取，次数有上限，等不到就停下，不点击。
    for _ in range(_REVIEW_FRAME_TRIES - 1):
        if frame is not None:
            break
        sleep(1)
        current = agent.call("window_info")
        verify(current)
        frame = agent.frame()
    if frame is None:
        raise LaunchPaused("一直截不到启动器画面，没有点「启动游戏」。请到「子会话」里手动点「启动游戏」，进到大世界后再点开始。")
    if frame.shape[:2] != (window["height"], window["width"]):
        raise LaunchPaused("\u542f\u52a8\u5668\u753b\u9762\u5df2\u53d8\u5316")
    boxes = read_text(frame)
    if looks_abroad(raw_texts(boxes)):
        raise LauncherClickStale("这一眼的字像外服的")      # 不点，交给上层再看：真是外服的，那边连着几眼都会像
    names = launcher_labels(boxes, frame)
    _check_launcher_page(names, frame)
    matches = _launcher_target_boxes(boxes, frame)
    if launcher_decision(names) != "\u542f\u52a8" or len(matches) != 1:
        raise LaunchPaused("\u542f\u52a8\u6e38\u620f\u6309\u94ae\u672a\u786e\u8ba4")
    box = matches[0]
    if abs(box.x + box.width/2 - east) > 4 or abs(box.y + box.height/2 - south) > 4:
        # 2026-12-22 实测：启动器页面还在动，两帧里按钮差几个像素。没点，交给上层重新看画面（有次数上限）。
        raise LauncherClickStale("\u542f\u52a8\u6e38\u620f\u6309\u94ae\u5df2\u79fb\u52a8")
    final = agent.call("window_info")
    verify(final)
    if final.get("foreground") is not True:
        blocker = final.get("foreground_window")
        logger.info("启动器不在前台，前台窗口类=%r，按钮横向位置=%.3f，照常交给命中测试点击",
                    blocker.get("class") if isinstance(blocker, dict) else None, east / final["width"])


_UPDATE_FRAMES = 3
ABROAD_LOOKS = 3                                    # 连着这么多眼，原来的字都像外服的，才停下。像的那一眼一样不点


AGAIN_S = 45.                                       # 点过「启动游戏」这么久，游戏还没开、按钮也还在：那一下没点进去。点上了的，十几秒就看得到窗口


def start_via_launcher(agent, game, read_text, check, press, *, session, sleep=time.sleep, timeout=150, language=None):
    """打开官方启动器，认到「启动游戏」后交给 press(x, y, window=…) 点击（键鼠由 camera.enter_world 发），等到游戏窗口出现。
    press 为 None（用户关了「自动启动并进入大世界」）时不点，提示玩家自己点。"""
    if why := refusal(of_game(game), game_version.chosen()):       # 前面问过也再问一次：这里往下就真的开了
        raise LaunchPaused(why)
    path = launcher_path(game)
    if path is None:
        raise LaunchPaused("未找到游戏启动器 launcher.exe，请先用启动器打开游戏")
    global _told
    _told = None
    started = time.monotonic()
    deadline = started + timeout

    def before_action():
        check()
        if time.monotonic() >= deadline:
            raise LaunchPaused("启动器核验超时，未继续操作")

    opened = clicked = again = False
    seen = "no_window"                               # 最后看到启动器是什么样（NOT_OPENED 的键）
    stale, clicked_at = 0, 0.
    waiting = None
    update_frames = odd = 0                          # odd：连着几眼原来的字像外服
    pictured = None                                  # 最近存了图的那一眼，画面上是哪些字
    itself = False                                   # 最近一眼要更新的是启动器自己

    def still_loading():
        """启动器刚打开时新闻栏还没画完，新闻标题里的「更新」会被当成更新提示（2026-12-21 实测）。
        更新提示要连续 _UPDATE_FRAMES 帧都在才停下，期间不点击；真的要更新时提示不会自己消失。"""
        nonlocal update_frames
        update_frames += 1
        return update_frames < _UPDATE_FRAMES

    try:
        while time.monotonic() < deadline:
            check()
            agent.call("configure", window=GAME_WINDOW)
            game_info = agent.call("window_info")
            if _window_state(game_info, session):
                check()
                logger.info("已检测到游戏窗口，启动器阶段耗时 %.1f 秒", time.monotonic() - started)
                return True
            check()
            agent.call("configure", window=LAUNCHER_WINDOW)
            info = agent.call("window_info")
            exists = _window_state(info, session)
            check()
            if waiting is not None and _waiting_window(info, foreground=False) != waiting:
                raise LaunchPaused("检查期间启动器窗口已变化")
            if not exists:
                if not opened:
                    before_action()
                    reply = agent.call("launch", path=str(path), cwd=str(path.parent))
                    if type(reply) is not dict or reply.get("ok") is not True:
                        raise LaunchPaused(LAUNCH_UNCLEAR)
                    opened = True
            else:
                frame = agent.frame()
                boxes = read_text(frame) if frame is not None else ()
                # 开着的是外服的启动器。只有这一眼像的先不点，再看看：刚打开没画完，国服的也会只读到一块、还读岔了
                sure, looks = refusal(screen=language and language()), refusal(screen=looks_abroad(raw_texts(boxes)))
                if frame is not None:
                    odd = odd + 1 if looks else 0
                if why := sure or odd >= ABROAD_LOOKS and looks:
                    raise LaunchPaused(why)
                if looks:
                    sleep(2)
                    continue
                told = _told
                names = launcher_labels(boxes, frame)
                fresh = _told is not told                # 日志里写了新的一行，就留一张图：多半看一两眼就自己过去，等停下才存就没有了
                if frame is None and seen == "no_window":
                    seen = "no_picture"
                if fresh:
                    pictured = names
                    _keep_block_shot(frame, names)
                itself = "退出启动器" in "".join(_normalised_names(names))
                try:
                    _check_launcher_page(names, frame, shot=names != pictured, update_shot=update_frames + 1 >= _UPDATE_FRAMES)
                except (UpdateRequired, PageUnclear):
                    if not still_loading():
                        raise
                    sleep(2)
                    continue
                state = launcher_decision(names)
                if state == "手动":
                    raise LaunchPaused("请手动把游戏开到大世界后再开始跑图")
                if state == "更新":
                    if still_loading():
                        sleep(2)
                        continue
                    raise UpdateRequired()
                update_frames = 0
                checking = state == "等待" and _passive_check(_normalised_names(names))
                if checking:
                    waiting = _waiting_window(info, foreground=False)
                if frame is not None:                   # 页面不动时常常没有新画面，那就还是上一眼的样子
                    seen = (("no_reaction" if state == "启动" else "no_game") if clicked else
                            "checking" if checking else "running" if state == "运行中" else "no_button")
                if state == "启动" and clicked and not again and time.monotonic() - clicked_at >= AGAIN_S and not game_open():
                    again, clicked = True, False             # 只补这一次。12-23 实机：点击说是点到了，启动器却没有反应，干等两分钟就停了
                    logger.info("点过「启动游戏」%d 秒了，游戏没有开，启动器还停在原处：再点一次", AGAIN_S)
                if state == "启动" and not clicked:
                    if press is None:
                        raise LaunchPaused("已打开游戏启动器，请点「启动游戏」")
                    boxes = _launcher_target_boxes(boxes, frame)
                    if boxes:
                        box = boxes[0]
                        check()
                        east, south = int(box.x + box.width / 2), int(box.y + box.height / 2)
                        try:
                            try:
                                review_launcher(agent, session, info, east, south, read_text, check, sleep=sleep)
                            except UpdateRequired:
                                if not still_loading():
                                    raise
                                sleep(2)
                                continue
                            before_action()
                            press(east, south, window=info)
                        except LauncherClickStale as reason:
                            # 没有点下去：按钮还在动，或窗口刚被关掉、点击请求过期。下一轮重新识别、重新复核（审查 2026-12-21）。
                            stale += 1
                            if stale >= LAUNCHER_STALE_LIMIT:
                                raise LaunchPaused("启动器画面一直不稳定或按钮被盖住，请手动点「启动游戏」")
                            logger.info("启动器这一轮没有点（%s），重新看画面", reason or "点击请求过期")
                            sleep(2)
                            continue
                        clicked, clicked_at, seen = True, time.monotonic(), "no_game"
                        opened = True
                        logger.info("启动游戏回执已确认，耗时 %.1f 秒", time.monotonic() - started)
                        sleep(5)
            sleep(2)
        if seen == "no_reaction" and game_open():         # 启动器还停在原处，可是游戏的进程起来了
            seen = "no_game"
        if seen == "no_window" and on_own_desktop(game):  # 开以前看过、没有。这会儿有了才怪它，不然叫他去右下角找，找不到
            seen = "window_here"
        logger.info("启动器没有开出游戏：原因=%s", seen)
        raise LaunchPaused(NOT_OPENED[seen])
    except UpdateRequired:
        logger.info("启动器没有开出游戏：原因=updating")
        raise UpdateRequired(UPDATE_LAUNCHER if itself else UPDATE_FIRST) from None
    finally:
        agent.try_call("configure", window=GAME_WINDOW)


def save_shot(frame):
    """存不下（硬盘满了、被占着）只写日志：停下来的缘故比这张图要紧。"""
    import cv2
    folder = Path("user_data/launch_shots")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        ok, image = cv2.imencode(".jpg", frame)
        if ok:
            (folder / f"{time.time_ns()}.jpg").write_bytes(image.tobytes())
            keep_newest(folder, r"\d+\.jpg", 60)          # 以前只存不收，主人那台攒了 868 张
    except (OSError, cv2.error):
        logger.warning("画面没存下来", exc_info=True)


def _sent_out(out, frame=None, said=""):
    """游戏自己把号退出来了，怎么停。该拦的先记下来，再存图。"""
    told = kicked.stop(out, said=said)
    if frame is not None:
        save_shot(frame)
    return LaunchPaused(said) if said else UpdateRequired() if out.kind == kicked.UPDATE else SignedOut(told)


def _wait_for_slow_world(agent, session, hwnd, deadline, check, inspect, sleep, notify, puzzled):
    """过了原期限只观察当前窗口。没有点击、切前台或再启动操作。"""
    def current():
        check()
        info = agent.call("window_info")
        if not (info.get("session") == session and info.get("exists")
                and info.get("hwnd") == hwnd and info.get("foreground")):
            raise LaunchPaused("慢加载期间子会话或前台已变化，请确认后重新开始")

    ready, doubts, outs, still = False, 0, [], None
    current()
    if notify is not None:
        notify("加载已超过 3 分钟，继续观察最多 2 分钟，不再点击。可在任务界面停止。")
    while outs or time.monotonic() < deadline:
        current()
        frame = agent.frame()
        if frame is None and outs:                      # 那个框一动不动，十来秒才有一张新图
            frame = still
        state, box = inspect(frame) if frame is not None else (PAID_PAGE if doubts else "未知", None)
        if state in LOOKED:                             # 加载完冒出来的剧情、页面。这时只看不动，等过了头再说
            state = "未知"
        if state == OUT:
            outs, still = [*outs, box], frame
            kicked.glimpse(puzzled, box)
        else:
            outs = []
        doubts = doubts + 1 if state == PAID_PAGE else 0
        if 0 < max(doubts, len(outs)) < 3:              # 和外面一样，连着三眼都像付费画面、都是那个框，才停
            ready = False
            sleep(.5)
            continue
        if state == OUT:
            out = kicked.agree(outs)                    # 和外面一样，先闪过被顶的，跟着才断线的，照被顶停
            raise _sent_out(out.kind == kicked.DROPPED and kicked.glimpsed(puzzled) or out, frame)
        current()
        if time.monotonic() >= deadline:
            break
        if state == "家园":
            raise LaunchPaused("游戏加载好了，人在家园里。请离开家园，回到大世界后再点开始。")
        if box is not None or state not in ("就绪", "等待", "未知"):
            raise LaunchPaused(state if state not in ("点击", "就绪", "等待", "未知")
                               else "加载中出现新画面，请手动确认后再开始")
        if state == "就绪" and ready:
            return
        ready = state == "就绪"
        sleep(min(1.5, max(0., deadline - time.monotonic())))
    raise LaunchPaused("等待游戏进入大世界超时，请在小地图可见后再点开始")


_TITLE_UNCLEAR = "需要人工确认标题画面"
_TITLE_UNCLEAR_LIMIT = 3
_TITLE_UNCLEAR_S = 20.                           # 标题页上有说不准的字：背景在动，多半过一会儿就好，连着这么久都是才停
_LOGIN = "需要手动登录"
_LOGIN_WAIT_S = 600                              # 停在登录页就等用户登好，最多这么久
NOTICE_PAGE = "请手动关闭公告"
PASSING = (_TITLE_UNCLEAR, "需要人工确认弹窗", _LOGIN, "需要手动处理游戏更新", NOTICE_PAGE)       # 过场时常认错的几种，连着三眼都是才算


def _review_title(agent, info, frame, inspect, name, x, y, check):
    """标题页可在识别期间切到确认弹窗，第二帧只授权同一按钮。"""
    current = agent.call("window_info")
    _same_session(current, info["session"])
    if _waiting_window(current) != _waiting_window(info):
        raise LaunchPaused("标题窗口已变化")
    check()
    review = agent.frame()
    if review is None or review.shape[:2] != frame.shape[:2]:
        raise LaunchPaused("标题画面已变化")
    state, target = inspect(review)
    if state == "需要手动处理游戏更新":
        raise UpdateRequired()
    if state != "点击" or getattr(target, "name", "").strip(" ·•∙.。・-—") != name:
        # 标题页淡入时文字一帧一个样（2026-12-21 实测）。复核帧没认全只是这一轮不点，下一轮重新来；
        # 一直认不全时由等待大世界的总时限兜底（主人要求过场只等不停）。像登录、弹窗、付费画面的也不点，回去连着看三眼再说。
        if state in ("就绪", "等待", "未知", *LOOKED, PAID_PAGE, OUT, *PASSING):
            return False
        raise LaunchPaused("标题入口未确认，请检查当前画面")
    h, w = review.shape[:2]
    bw, bh = getattr(target, "base", (w, h))
    if not (bw > 0 and bh > 0):
        raise LaunchPaused("启动画面尺寸无效")
    if (abs((target.x + target.width / 2) / bw - x) * w > 4
            or abs((target.y + target.height / 2) / bh - y) * h > 4):
        # 窗口刚切到前台时按钮会差几个像素（2026-12-21 实测）。旧位置不点，下一轮按新位置重新认、重新复核。
        return False
    return True


def prepare(manager, session, check, inspect, click, *, read_text=None, press_launcher=None,
            press_home=None, home_confirm=None, sleep=time.sleep, notify=None, language=None,
            bound_agent=None, allow_entry=True, walk_back=None, began=None, puzzled=None, here=None, progress=None):
    """一眼一眼看到进了大世界为止。inspect(画面) 说现在怎么样、点哪里；walk_back() 在它说停在哪一页时把人走回大世界，
    返回有没有进展（按过键，或者看清已经在大世界了），走不了由它抛错。began 是自己用的：开过启动器再从头看时，记着最早是什么时候开始的。
    puzzled：[kicked.Out]，非空就是说不清怎么到的标题页：做到一半才来的，或者看到过「退出登录」的框、没等看清就没了。这时见到标题页不点，照它停。
    看到过框又没了的，最后不管凭什么停下，外面都要照它说（camera.enter_world）。
    here(游戏路径)：要开启动器以前先看一眼自己的桌面，见 on_own_desktop。
    progress()：刚才那一眼写着的进度（progress_text）。还在变就接着等，不给就只等 3 分钟。"""
    agent = bound_agent if bound_agent is not None else manager.child_session_client()
    next_shot = 0
    next_note = time.monotonic() + (10 if began is None else 90)       # 刚开起来的，加载要一分多钟，这时叫人关菜单只会让他糊涂
    started = time.monotonic() if began is None else began
    deadline = time.monotonic() + 180
    going = Progress(started)
    extra = TitleWatch() if EXTRA_TITLE and allow_entry is True and bound_agent is not None else None
    next_front_note = 0
    closed_layers = set()
    handled = set()
    daily_hwnd = None
    title_hwnd = None
    world_seen = False
    home_requested = False
    home_finished = False
    waiting = None
    extra_window = None
    notices = 0
    unclear, firm, unsure_from = 0, 0, 0.          # 连着几眼过场时常认错的；其中像登录、弹窗、更新的连着几眼；从什么时候起
    signing = False                             # 等用户登录，还没登好
    doubts, shop, walks = 0, None, 0            # 连着几眼像付费画面，和头一眼的图；走回来过几次
    outs, still, shut, shuts = [], None, None, 0        # 「退出登录」的框：连着几眼看到的，那张图；(什么时候点的 ×, 关的是哪一种)，关过几个
    puzzled = [] if puzzled is None else puzzled
    since, seen_at, missed = ("", 0.), 0., 0    # 只能等的那几种：(是哪一种, 从什么时候起)；最近真看到它是什么时候；连着几眼不像它了
    until, granted = {}, set()                  # 等用户动手的：每一种等到什么时候；给过时间的是哪几段 (哪一种, 从什么时候起)
    late = said = ""                            # 等过了头说什么：最近在等的那一种，和只管眼前这一眼的
    spoken = ""                                 # 最近说的一句。请用户做的事还没做完、中间说过别的，要再说一遍

    def tell(text):
        nonlocal spoken
        spoken = text
        if notify is not None:
            notify(text)

    def grant(spell, seconds):
        """又等起一段：说好等多久，就从现在起给足。来回变的，每一种只给三回，总得有头。"""
        if spell not in granted:
            granted.add(spell)
            if sum(kind == spell[0] for kind, _ in granted) <= 3:
                until[spell[0]] = time.monotonic() + seconds

    def over():
        """过没过时限。快到点才冒出来、还没认准的剧情，先认准了再说；「退出登录」的框也看满三眼。过了点才冒出来的不算，不然两种画面换来换去就没有头了。"""
        return len(outs) not in (1, 2) and time.monotonic() >= max(deadline, since[1] + SURE_S + 3 if since[0] and since[1] < deadline else 0.)
    while not over():
        check()
        info = agent.call("window_info")
        _window_state(info, session)
        if extra:
            identity = (_waiting_window(info, foreground=False), info.get("foreground")) if info["exists"] else None
            if identity != extra_window:
                extra.reset()
                extra_window = identity
        if waiting is not None and _waiting_window(info, foreground=False) != waiting:
            raise LaunchPaused("等待期间游戏窗口已变化")
        if title_hwnd and (not info["exists"] or info.get("hwnd") != title_hwnd
                           or not info.get("foreground")):
            title_hwnd = None
        if closed_layers and (not info["exists"] or info.get("hwnd") != daily_hwnd or not info.get("foreground")):
            raise LaunchPaused("奖励处理期间游戏窗口发生变化，请手动确认")
        if not info["exists"]:
            if gone := kicked.glimpsed(puzzled):        # 看到过那个框，跟着游戏没了：不是崩了，是有人关的
                raise _sent_out(gone)
            outs, shut = [], None
            puzzled.clear()                     # 再看到标题页，是新开的游戏的
            kicked.settled()
            if began is None:
                if why := refusal(screen=language and language()):
                    raise LaunchPaused(why)
                if read_text is None:
                    raise LaunchPaused("请先用启动器打开游戏")
                if allow_entry is not True:         # 主人 2026-12-25 要能关掉「自动启动游戏」：关了就连启动器也不开
                    raise LaunchPaused(BY_HIM)
                game = game_path(manager)
                note_version(game)               # 游戏还没开：记下资源版本，好和本机地形数据核对
                if code := here(game) if here is not None else "":
                    logger.info("自己的桌面上也开着：原因=%s", code)
                    if code != "maybe_here":
                        raise LaunchPaused(HERE[code])
                    tell(HERE[code])
                game_screen.fill()
                start_via_launcher(agent, game, read_text, check, press_launcher, session=session, sleep=sleep,
                                   language=language)
                tell("游戏开起来了，正在加载，等待进入大世界，一般要一两分钟")
                # 这是新开的游戏。半路闪退的，先前等的剧情、登录和点过的标题页都不算数，从头看起
                return prepare(manager, session, check, inspect, click, read_text=read_text, press_launcher=press_launcher, press_home=press_home,
                               home_confirm=home_confirm, sleep=sleep, notify=notify, language=language, bound_agent=bound_agent,
                               allow_entry=allow_entry, walk_back=walk_back, began=started, puzzled=puzzled, progress=progress)
            since, late = ("", 0.), ""          # 开起来又没了：等过了头，别说成还在放剧情
        else:
            frame = agent.frame()
            if extra and (frame is None or puzzled or closed_layers or home_requested or "标题" in handled):
                extra.reset()
            if frame is None and outs:          # 那个框一动不动，十来秒才有一张新图
                frame = still
            if frame is None:
                world_seen = False
                doubts += doubts > 0            # 截不到新图就是没变，还是刚才那一眼
                if doubts >= 3:
                    save_shot(shop)
                    raise LaunchPaused(PAID_PAGE)
            else:
                # H 后的确认框必须来自同一子会话当前帧，并且通过带上下文的唯一按钮识别。
                # 先于通用 inspect 处理，避免“确认”被普通弹窗安全门拦下或误点。
                home_confirmation = False
                if home_requested and home_confirm is not None:
                    confirmed = home_confirm(frame)
                    if confirmed is not None:
                        state, box = "点击", confirmed
                        home_confirmation = True
                    else:
                        state, box = inspect(frame)
                elif extra and not (puzzled or outs or closed_layers or home_requested or "标题" in handled):
                    state, box = extra.inspect(inspect, frame)
                else:
                    state, box = inspect(frame)
                notices = notices + 1 if state == NOTICE_PAGE else 0
                if state == OUT:                # 和付费画面一样，头一眼起就不按了，连着三眼都是才算
                    outs, still = [*outs, box], frame
                    out = kicked.agree(outs)
                    fading = shut is not None and out.kind in (shut[1], kicked.OTHER)       # 刚点掉的那个还在淡出，字只认得一半
                    if not fading:              # 没等看清就被人关掉的，后面要是标题页，不许去点
                        kicked.glimpse(puzzled, out)
                    if len(outs) < 3 or fading and time.monotonic() - shut[0] < FADE_S:
                        sleep(.5)
                        continue
                    if not fading:
                        shut = None             # 点掉的那个已经没了，这是紧跟着弹出来的另一种
                    if out.kind == kicked.DROPPED and (gone := kicked.glimpsed(puzzled)):       # 先闪过被顶的、没看清就被人关掉，跟着才断线的：不能关了这个就登回去
                        out = gone
                    # 每一眼都知道框在哪，才许关：外服的、同一屏上还有付费字样的，外面不给位置（camera.enter_world）
                    ours = allow_entry is True and all(one.at for one in outs) and (
                        out.kind == kicked.DROPPED and shuts < BOXES or out.kind in kicked.OURS and kicked.waiting(out))
                    keep = None if signing else frame       # 等他登录的时候，画面上可能有手机尾号，不留图
                    if shut is None and not ours:
                        raise _sent_out(out, keep)
                    if not info.get("foreground"):
                        said = NOT_FRONT
                        agent.try_call("front")
                        sleep(1.5)
                        continue
                    check()
                    if shut is not None or (at := kicked.cross(frame, out)) is None:
                        raise _sent_out(out, keep, STILL_THERE)
                    tell("游戏掉线了，先关掉提示再重新进去" if out.kind == kicked.DROPPED else "先关掉上次留下的提示，再重新进去")
                    click(*at)
                    kicked.settled()
                    puzzled.clear()
                    # 关掉以后回到标题页，从头再进一次：点过的、等过的都不算数
                    handled.clear()
                    closed_layers.clear()
                    signing = home_requested = home_finished = world_seen = False
                    title_hwnd, waiting, since, late, said = None, None, ("", 0.), "", ""
                    unclear = firm = 0
                    shut, shuts, outs, deadline = (time.monotonic(), out.kind), shuts + 1, [], time.monotonic() + 180
                    sleep(1.5)
                    continue
                if outs and shut is None and shuts < BOXES and kicked.agree(outs).kind == kicked.DROPPED:
                    handled.discard("标题")      # 断线的框被人点掉了：和软件自己关的一样，回到标题页再进一次
                    puzzled[:] = filter(None, [kicked.glimpsed(puzzled)])
                    shuts, deadline = shuts + 1, max(deadline, time.monotonic() + 180)
                if state != "未知":
                    kicked.settled()            # 认得出是别的画面，上次那个框就是没了，再弹出来的是新的一次
                outs, shut = [], None
                doubts = doubts + 1 if state == PAID_PAGE else 0
                if 0 < doubts < 3:              # 画面切换的那一眼常常只剩「商城」两个字。头一眼起就不按了，连着三眼都是才停
                    shop = frame
                    sleep(.5)
                    continue
                if state == "就绪" and not closed_layers:        # 先看结果，再看过没过时限：认字要一两秒，认完可能刚过点
                    logger.info("已识别大世界，游戏准备总耗时 %.1f 秒", time.monotonic() - started)
                    return
                now, inside = time.monotonic(), state in ("家园", INSIDE, LOADING)
                if signing and inside:          # 用户登好以后可能自己点了「开始旅程」，软件看不到标题页：认得出是游戏里面的，也算登好了
                    signing, deadline = False, now + 180
                    if state == LOADING:
                        tell("登好了，正在进入大世界")
                if progress is not None and not signing and state in ("等待", "未知", LOADING, STORY, STRANGE, _TITLE_UNCLEAR):
                    going.see(text := progress(), now)
                    deadline = max(deadline, going.until)
                    if going.busy(text, now):           # 字少的像剧情、字多的像没见过的一页、底下带着备案的像认不清的标题页，其实是在下载、编译：只等，不按 Esc
                        state = "未知" if state in (STORY, STRANGE, _TITLE_UNCLEAR) else state
                        next_note = max(next_note, now + 60)
                    if text and going.due(now):
                        tell(f"游戏在准备资源，已经到 {text}，软件接着等")
                said, late = "", late if state in ("未知", "等待") else ""
                if state == LOADING or signing and state in LOOKED:         # 滑块、选号这些没见过的小页面，用户正在上面点
                    state = "未知"
                if state in WAITS:
                    since, seen_at, missed = (state, since[1] if since[0] == state else now), now, 0
                elif since[0] and not inside and state in ("未知", "等待", STRANGE) and missed < 2:
                    state, missed = since[0], missed + 1                    # 过场换镜头黑一下、两句话之间没字幕：一两眼不像，还算它
                else:
                    since, missed = ("", 0.), 0
                if state in WAITS and seen_at - since[1] < SURE_S:          # 从头一眼算到真看见它的那一眼，中间画面卡住的不算
                    state = "未知"
                if state in LOOKED:
                    unclear, firm, world_seen = 0, 0, False
                if state in ("家园", INSIDE):    # 人在游戏里面：关掉框的那个人自己登进去了，看到过的不算了
                    puzzled[:] = [one for one in puzzled if one is kicked.UNSEEN]
                if state in (INSIDE, STRANGE):
                    if not info.get("foreground"):
                        said = NOT_FRONT
                        agent.try_call("front")
                        sleep(1.5)
                        continue
                    if walks >= 5:
                        save_shot(frame)
                        raise LaunchPaused("来回走了几次都没能回到大世界。请到后台桌面看一眼，回到大世界后再点继续。")
                    check()
                    spoken = ""                 # 走的时候它自己会说话
                    if walk_back():             # 没有进展就回来的不算：它看出是剧情、黑屏，或者游戏被挡住了，还在原来的时限里等
                        walks += 1
                        deadline = max(deadline, time.monotonic() + 60)
                    continue
                if state in WAITS:
                    note, late = WAITS[state]
                    if state not in until:
                        save_shot(frame)        # 剧情、打架都还没有真图，留一张好认
                    grant(since, WAIT_S)
                    if spoken != note:
                        tell(note)
                    if now >= until[state]:
                        raise LaunchPaused(late)
                    deadline = max(deadline, until[state], now + 60)        # 等他的工夫不算加载的时间。过场后半段常常没有字，说好的 3 分钟照样给足
                    sleep(1.5)
                    continue
                if state == "家园":
                    if home_finished or home_requested:
                        sleep(1.5)
                        continue
                    if press_home is None:
                        raise LaunchPaused("检测到家园，请手动退出家园后再开始跑图")
                    if not info.get("foreground"):
                        agent.try_call("front")  # 和标题页一样，先把游戏放到前台，下一眼再按
                        sleep(1.5)
                        continue
                    check()
                    press_home()
                    home_requested = True
                    tell("检测到家园中枢，已按 H 请求退出家园，等待确认")
                    sleep(1.5)
                    continue
                if state == "等待":
                    if box is not None:
                        raise LaunchPaused("等待状态与操作目标冲突")
                    waiting = _waiting_window(info, foreground=False)
                if over():
                    if puzzled and getattr(box, "name", "").strip(" ·•∙.。・-—") in ENTRY_WORDS:
                        raise _sent_out(puzzled[0])
                    if box is not None or state not in ("等待", "未知", "就绪"):
                        raise LaunchPaused(state if state not in ("等待", "未知", "点击", "就绪")
                                           else "已到等待期限，请确认游戏画面")
                    break
                if state == "就绪":
                    if not closed_layers or world_seen:
                        logger.info("已识别大世界，游戏准备总耗时 %.1f 秒", time.monotonic() - started)
                        return
                    world_seen = True
                    sleep(1.5)
                    continue
                world_seen = False
                layer = getattr(box, "daily_layer", None)
                if closed_layers and box is not None and not layer:
                    raise LaunchPaused("奖励画面已变化，请确认已回到大世界")
                if state in PASSING:
                    # 过场画面一帧一个样：标题页淡入时文字没显示完整、加载提示里带「提示」「失败」字样、
                    # 登录横幅一闪而过。这些状态要连续三轮都在才停下，期间不点击。付费画面不在此列。
                    unclear, firm = unclear + 1, 0 if state == _TITLE_UNCLEAR else firm + 1
                    if unclear == 1:
                        unsure_from = time.monotonic()
                    if (0 < notices < _TITLE_UNCLEAR_LIMIT or firm < _TITLE_UNCLEAR_LIMIT and (unclear < _TITLE_UNCLEAR_LIMIT or time.monotonic() - unsure_from < _TITLE_UNCLEAR_S)):
                        sleep(1.5)
                        continue
                    login = state == _LOGIN and not closed_layers       # 已经在关奖励了还冒出登录字样，是认错了，照旧停
                    if login and allow_entry is not True:               # 登好了也不会自己接着进，不用等
                        raise LaunchPaused("游戏要手动登录。请到后台桌面里登录，再点「开始旅程」，进到大世界后再点开始")
                    if login and not signing:                           # 换号、登录过期：我们不代填，等用户登好接着进
                        if gone := kicked.glimpsed(puzzled):            # 刚被顶下来的，别答应「登好以后会自己接着进」
                            raise _sent_out(gone)
                        signing = True
                        puzzled.clear()                                 # 他自己登好的，标题页就说得清了
                        handled.discard("标题")                          # 点了「开始旅程」才弹出来的，登好回到标题页还要再点一次
                        grant((_LOGIN, now), _LOGIN_WAIT_S)
                        deadline = max(deadline, until[_LOGIN] + 180)
                        tell(SIGN_IN)
                    # 登到一半弹出来的滑块、小框，用户正在上面点。更新照旧停
                    if (login or signing and state != "需要手动处理游戏更新") and now < until[_LOGIN]:
                        sleep(3.)
                        continue
                else:
                    unclear = firm = 0
                if state not in ("等待", "未知", "点击"):
                    if state != "需要手动登录" and not signing:
                        save_shot(frame)
                    raise LaunchPaused(state)
                if state == "未知" and time.monotonic() >= next_shot and not signing:       # 登录途中的画面不留：上面可能有手机尾号、昵称
                    save_shot(frame)
                    next_shot = time.monotonic() + 15
                if time.monotonic() >= next_note and not (signing or since[0]):         # 正等着他动手，就别叫他再等等
                    tell("还没看到大世界。正在加载就等一会儿；要是一直不动，请到后台桌面看一眼")
                    next_note = time.monotonic() + 30
                # 不盲点第二次。画面停留在刚处理的层时只等下一帧。
                if layer == "card" and "items" in closed_layers:
                    raise LaunchPaused("奖励画面顺序异常，请手动确认")
                if layer in closed_layers:
                    sleep(1.5)
                    continue
                name = getattr(box, "name", "").strip(" ·•∙.。・-—")
                kind = ("家园确认" if home_confirmation else
                        ("公告" if name in ("×", "✕", "关闭") else "标题"))
                once = box is not None and (name in ENTRY_WORDS or home_confirmation)
                if once and kind in handled and not (puzzled and kind == "标题"):         # 点进去以后框弹出来、又被人关掉的，要往下走，照它停
                    sleep(1.5)
                    continue
                if box is not None and not info.get("foreground"):
                    if time.monotonic() >= deadline:
                        break
                    # 启动器拉起游戏后，子会话前台常常还是启动器：游戏不在前台就不点，先把游戏窗口放到前台。Claude
                    agent.try_call("front")
                    if time.monotonic() >= next_front_note:
                        tell(f"游戏窗口不在前台，先切到前台再点「{getattr(box, 'name', '')}」")
                        next_front_note = time.monotonic() + 30
                if box is not None and info.get("foreground"):
                    h, w = frame.shape[:2]
                    # decision 里写死的兜底坐标按 1920×1080 给出（base），按实际分辨率换算。Claude
                    bw, bh = getattr(box, "base", (w, h))
                    if not (bw > 0 and bh > 0):
                        raise LaunchPaused("启动画面尺寸无效")
                    if (state == "点击"
                            and getattr(box, "name", "").strip(" ·•∙.。・-—") in ENTRY_WORDS
                            and allow_entry is not True):
                        raise LaunchPaused("已关闭自动进入大世界，请手动点击「开始旅程」后重新开始")
                    x, y = (box.x + box.width / 2) / bw, (box.y + box.height / 2) / bh
                    check()
                    if bound_agent is not None and once:
                        # 家园的确认框还得用认它的办法再认一遍。照一般画面看它只是个不认识的弹窗，家园就永远出不去。
                        def again(image, sure=home_confirmation):
                            target = home_confirm(image) if sure else None
                            if extra and extra.ready and not sure:
                                now, there = extra.inspect(inspect, image, review=True)
                            else:
                                now, there = ("点击", target) if target is not None else inspect(image)
                            if now == OUT:
                                kicked.glimpse(puzzled, there)
                            return now, there
                        if not _review_title(agent, info, frame, again, name, x, y, check):
                            sleep(1.5)  # 等画面稳定再认，不空转（审查 2026-12-21）
                            continue
                    if puzzled and once and kind == "标题":
                        raise _sent_out(puzzled[0])
                    fresh = agent.call("window_info")
                    if not _window_state(fresh, session) or _waiting_window(fresh) != _waiting_window(info):
                        raise LaunchPaused("游戏窗口或尺寸已变化")
                    check()
                    if 0 < x < 1 and 0 < y < 1:
                        if time.monotonic() >= deadline:
                            break
                        click(x, y)
                        if once:
                            handled.add(kind)
                            if kind == "标题":
                                going = Progress(time.monotonic())          # 点进去以后的另算：标题页以前走过的数字，不能说明现在这一屏还在下载
                            logger.info("已确认%s操作，累计耗时 %.1f 秒", kind, time.monotonic() - started)
                            if signing:         # 登好了，也点进去了。标题页在登录框后面露一眼的不算
                                signing, deadline = False, time.monotonic() + 180
                        title_hwnd = info['hwnd'] if name == "开始旅程" else None
                        if layer:
                            closed_layers.add(layer)
                            daily_hwnd = info['hwnd']
                            deadline = max(deadline, time.monotonic() + 30)     # 关掉它还要再看清两眼大世界
                        if home_confirmation:
                            home_requested = False
                            home_finished = True
                            tell("已确认退出家园，等待大世界画面")
                        if name == "开始旅程":
                            next_note = time.monotonic() + 60
                            tell("在标题画面点「开始旅程」，正在进入大世界")
        sleep(1.5)
    if said or late:
        raise LaunchPaused(said or late)
    if title_hwnd and not closed_layers:
        return _wait_for_slow_world(agent, session, title_hwnd, deadline + 120,
                                    check, inspect, sleep, notify, puzzled)
    raise LaunchPaused("等待游戏进入大世界超时，请在小地图可见后再点开始")
