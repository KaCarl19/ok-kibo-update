"""场景表：游戏里每一屏叫什么、凭什么认出来、在那里能做什么、怎么去相邻的场景。

纯数据加少量校验，不看画面、不发输入。认画面在 pages.py，走路在 navigate.py，约定见 docs/spec/scenes.md。
三条硬规矩由 problems() 和 tests/test_scenes.py 守着：没有边指向付费画面；每条边都有到达证据和超时；
核实过的写依据，没见过样本的写 verified=False 并写明缺什么截图，默认不自动走。
"""
from __future__ import annotations

import re
from collections import namedtuple
from dataclasses import dataclass, replace

from src.kibo.game_locale import PAID_WORDS

NORMAL, ASK = "普通", "要用户确认"      # 风险级别。要用户确认的边，自动找路时不走
ANY = "*"                               # 到达证据写它：认出任何别的场景都算到了（付费画面和认不出的除外）

# 画面上的一块：左、上、右、下，0–1。只用来说「在哪一块里找字」，从不当点击坐标
WHOLE = (0., 0., 1., 1.)
TITLE_ZONE = (0., 0., .30, .10)         # 左上角一带。付费页面的标题在这一整块里找，宁可多认
PAGE_ZONE = (0., 0., .15, .10)          # 页面标题真正会在的地方，和小地图在同一个角上：真图都在 (.05–.08, .04)，八个字的也到不了 .12
HOME_BAR = (.15, .02, .36, .07)         # 家园里小地图右边写着家园的名字，真图在 (.22, .04)。大世界里这一块没有字
HINT_ZONE = (.80, .50, 1., .90)         # 家园右侧的三行提示，真图在 (.93, .67–.74)。主菜单底部也有「家园中枢」「离开家园」，不在这一块里
TIER_ZONE = (0., .10, .25, .22)         # 大地图左上角的等级按钮。字在 (.07–.08, .15)，右边的箭头在 (.155, .16)
SWITCH_ZONE = (.84, .88, 1., 1.)        # 大地图右下角的「世界地图」
TELEPORT_ZONE = (.78, .89, .97, .96)    # 传送点面板底部的「传送」。样本在 (.87, .92)
TRACKER = (0., .20, .26, .56)           # 大世界左侧：任务追踪和队友说话，什么字都可能出现
DIALOG_ZONE = (.22, .25, .76, .88)      # 提示框会出现的地方。背包详情、传送点说明在它右边，页面自己的按钮在它下面
ASK_ZONE = (.30, .30, .70, .62)         # 提示框里那句问话，真图在 (.50, .50)。角色页上角色说的话也带「吗？」，但在边上

# ---- 词表。旧代码里还各留着一份，接线时改成从这里取（见 docs/spec/scenes.md） ----
UPDATE_PROMPTS = ("需要更新", "需更新", "本地资源需要", "本地資源需要", "发现新版本", "发现更新", "立即更新", "更新资源", "资源更新",
                  "资源需下载", "资源下载", "下载资源", "下载中", "正在下载", "暂停下载", "下载游戏", "更新中", "更新游戏", "版本过低",
                  "版本不一致", "安装中", "正在安装", "修复中", "需要修复", "检查更新", "正在校验", "更新客户端", "立即下载", "开始下载",
                  "开始更新", "立即安装", "立即修复", "资源合并中")
UPDATE_ACTIONS = ("更新", "下载", "修复", "安装", "暂停", "校验", "检查中", "正在检查")   # 单独出现也算，只在进游戏之前用
UPDATE_STATIC = ("更新说明", "任务已更新", "活动更新", "版本说明", "公告更新")           # 启动器的静态标签
UPDATE_BUTTONS = ("更新", "下载", "修复", "安装", "暂停", "确定", "确认", "取消", "退出", "重试", "继续", "同意", "拒绝", "前往", "立即", "稍后")
LOGIN_HARD = ("密码", "验证码", "手机号", "扫码", "实名认证", "身份证", "账号", "帐号")
LOGIN_SOFT = ("登录", "登陆", "授权", "用户协议", "隐私政策")     # 进了游戏以后不算：活动页有「累计登录5天」，设置页有「隐私政策」
# 提示框上的字。只认画面中间（DIALOG_ZONE）单独成框的，或者一句问话：台词、任务和道具说明里常有「继续」「确认」
MODAL = ("确定", "确认", "取消", "退出", "同意", "拒绝", "继续", "重试", "知道了", "弹窗", "提示", "警告", "异常", "错误", "失败", "是否", "稍后", "返回登录")
MODAL_ASK = ("是否", "吗？", "吗?", "退出游戏")
MODAL_FREE = ("适龄提示", "拒绝盗版游戏", "退出骑乘", "退出星结模式", "退出耕作", "退出星巢", "取消布置", "取消追踪", "取消派驻", "退出建设模式")   # 平常就在画面上，不是提示框
LOST = ("连接已断开", "网络已断开", "与服务器断开", "网络连接失败", "连接超时", "重新连接", "已断开连接", "当前连接失效", "网络重连失败",
        "重连失败", "无法连接服务器", "网络状态不佳")
LOST_SOFT = ("返回登录", "网络异常", "网络错误", "网络超时")   # 设置页有「返回登录」，传图失败也写「网络异常」：要配上提示框的按钮才算
PAID = (*PAID_WORDS, "付费", "付款", "扣款", "金额", "订阅",
        # 下面这些取自客户端文字：抽卡在游戏里叫「观测」，通行证叫「普罗米利亚游记」，月卡叫「飞信订约」
        "观测一次", "观测十次", "定向观测", "定向映照", "追忆观测", "观测结果", "次观测", "普罗米利亚游记", "豪华版游记", "游记拾遗", "游记等级",
        "本期游记", "飞信订约", "签订", "概率公示", "限购")
PAID_TITLES = ("商城", "观测", "星沙通路", "游记", "普罗米利亚游记", "星光商店", "星愿家私", "定向映照", "角色装扮", "奇波装扮", "星临者装扮",
               "主角时装")
# 全队倒下的那一屏（真图 2026-12-31）。另一种标题写「BATTLE FAILED」，只在客户端预制体里见过；「复活」是客户端文字表里的叫法，画面上没见过
FALLEN_TITLES = ("CHALLENGEFAILED", "BATTLEFAILED")
FALLEN_SAYS = "通过以下途径提升队伍实力"
FALLEN_WAYS = ("角色等级", "奇波等级", "星赐等级", "灵子等级")
STAND_UP = ("复苏", "复活")
STAND_UP_ZONE = (.38, .66, .62, .82)    # 按钮上的字在哪一块。真图在 (.492, .741)
STAND_UP_BESIDE = (.12, .63, .88, .93)  # 按钮四周：四个图标的字在它上面（.598），左下角的编号在它下面。这一块里只许有按钮自己的字
FALLEN_TITLE_ZONE = (.30, .18, .70, .38)        # 花体标题和底下那行装饰：这一块里长一点的零碎字母不算多出来的字
FALLEN_ID_ZONE = (0., .93, .30, 1.)     # 左下角的编号、延迟
FALLEN_ARROWS, FALLEN_ARROW_Y = (.292, .349, .416, .471, .540, .595, .663, .719), .529      # 四个图标两边的小箭头：识字库偶尔读成一个字（L、2、人）
# 点了就收不回来、或者会把人弄出游戏的按钮。认不出的画面上有它们，连 Esc 都不按
RISKY = ("脱离卡死", "恢复默认", "切换账号", "切换帐号", "退出登录", "返回登录", "注销", "退出游戏", "确认放生", "一键放生")
PAID_HOT = ("支付", "付款", "扣款", "人脸", "指纹")     # 正在付钱或验证（LOGIN_HARD 也算）：连 Esc 都不按，免得搅了用户自己的操作
SENT_OUT = ("kicked", "barred", "upkeep", "signed_out")      # 游戏自己把号退出来的那个框，不许自己再进去的几种。认法和怎么说在 src/kibo/kicked.py
START = ("启动游戏", "开始游戏")
ENTRY = ("开始旅程", "点击进入", "进入游戏", "开始游戏", "点击进入游戏", "重新连接", "重新连接游戏")
HUD = ("编队", "骑乘", "开启骑乘轮盘", "星结奇波", "唤回奇波", "动作表情")     # 大世界右侧的提示，认出三项就算
MENU = ("帮助", "心得", "家园中枢", "家园", "背包", "星临图志", "星源之庭", "成就", "星之旅录", "帕米邮局", "地区委托", "心愿清单", "日常活跃",
        "离开家园")                      # 主菜单上的入口，整框相等的有四个就算
MENU_PAID = ("商城", "观测", "游记")   # 主菜单上本来就有的入口字样，不算付费画面。出现价格、购买照样算
BAG_PAID = ("礼包",)                   # 背包里道具的分类就叫「礼包」。标题是「背包」、整框只有这两个字时不算
REFUSED = ("无法", "禁止", "不能", "不可", "失败", "异常", "未开放", "教程", "未解锁")
TELEPORT_BLOCKERS = (*PAID_WORDS, "付费", "扣除", "扣费", "费用", "消耗", "消费", "消費", "解锁", "未激活", "未开启", "不足",
                     "战斗中", "战斗状态", "匹配中", "复活", "无法传送", "禁止传送", "不可传送", "滑翔中", "正在传送", "确认使用",
                     "对决邀请", "退出游戏", "返回登录", "结算", "重新连接", "验证码", "账号登录", "网络异常", "对话中",
                     "发现特殊奇波", "附近有特殊奇波", *REFUSED, "已关闭", "已耗尽")
# 发完按键以后游戏弹出来的拒绝提示（客户端文字表），看到就不用再试了
REFUSALS = (("难度切换冷却中", "难度刚换过，还在冷却"), ("等级还在冷却", "难度刚换过，还在冷却"), ("活跃度等级不够", "这一档还没解锁"),
            ("无法切换地图难度", "战斗中不能换难度"), ("不可切换星脉活跃等级", "变身的时候不能换难度"),
            ("无法打开地图", "这里打不开地图"), ("无法打开菜单", "现在打不开菜单"), ("水域中无法骑乘", "在水里上不了坐骑"), ("无法骑乘", "这里上不了坐骑"),
            ("不能骑乘", "现在上不了坐骑"), ("无法使用坐骑", "这里上不了坐骑"), ("无法召唤坐骑", "这里上不了坐骑"), ("无法进入家园", "这里进不了家园"),
            ("无法使用编队", "现在用不了编队"), ("不可调整编队", "战斗中不能调编队"), ("无法传送", "现在不能传送"), ("禁止传送", "这里不能传送"))
CLOSE_HINT = ("空白处关闭", "空白区域关闭", "任意位置关闭", "任意处关闭")
CLAIM_HINT = ("任意处领取今日订阅",)      # 月卡每天领取的那一屏，客户端原文「点击任意处领取今日订阅配送(29)」，括号里是倒数的秒数
CLAIM_PAGE = (*CLAIM_HINT, "累计订阅剩余")   # 上面那行字会淡掉，只剩「累计订阅剩余：151天」
# 加载画面底部的小提示（客户端 tips_group 表）。第二句里有「购买」，不先认出来会被当成付费画面
TIPS = ("闪亮的硬币可以在栗栗花或呱呱处换到好东西，快去交易站出售货物吧~", "闪亮的硬币可以在家园购买到好东西，快去交易站出售货物吧~",
        "菜鸡会飞，但不是靠翅膀，而是靠头顶的菜叶旋转起飞。", "加杜温顺而强壮，是大陆上最为可靠的货运奇波之一——在吃饱肚子的情况下。",
        "善用奇波伙伴的能力，可以更好地探索这个世界哦。", "通常情况下，星结时目标奇波的生命值越低，成功率就越高…但也不能下手过重哦。",
        "提升连结之力或者使用更高品质的星结卡都能提高星结奇波的成功率。", "探索时收集到的各类资源，都能够为家园建设添砖加瓦！",
        "相同属性的印记可以互相叠加，从而触发更强的印记效果。", "星云伊欧行踪难测，通常每周只会在新芽山谷的随机地点现身两次。",
        "绒心布里尼行踪难测，通常每周只会在弗利斯的随机地点现身两次。",
        "阿玛尔蒂亚、柯瑞夏等特殊存在也会回应星结，但一个周期内，最多只能成功缔结一次。",
        "阿玛尔蒂亚、柯瑞夏等特殊存在不会天然表现为闪光形态，星临者要多多注意哦。",
        "完成「星之旅录」任务，星结更多的奇波，通关委托副本，都能提升星识等级，星临者，快去试试吧！",
        "收集到的食材，可以用来烹制各种美味料理。", "奇波伙伴不仅能在战斗中提供协助，还能帮助更好地建设家园。",
        "激活野外的资源点，可以为家园中的采集设施带来各种增益。", "如果想获取更多稀有果实，可以尝试在家园中种植对应的果树。",
        "对抗强大的敌人时，先设法击破其架势槽，往往会是不错的选择。", "家园是获取星结卡和果实的重要途径，记得多多建设哦！",
        "只要广结善缘就能精进修为！小玉相信，终有一天自己能练成什么超厉害的绝招！",
        "源氏家训有言：「千日习练，万日臻善」。勤修苦练，必能夺下冠军！")
# 左上角的标题（客户端 ui_top_bar 表），没有单独一行的页面都归「别的页面」。付费的在 PAID_TITLES
ACTIVITY = ("日常活跃", "周常活跃")            # 活跃页上边的两个页签
ACTIVITY_JA = ("日常活跃", "ウィークリー")      # 日服写「デイリー」「ウィークリー」。后一个别处也当「每周」用，不放进词表，只在这里对


LOGIN_TASKS = ("每日登录", "累计登录", "连续登录", "七日登录", "首日登录", "初次登录")
DAYS = r"[0-9一二三四五六七八九十两]+天"


def intro_reward(text):
    """两种画面叠在一起时，不能照月卡奖励去点底下。"""
    if ("获得" in text and any(w in text for w in CLOSE_HINT) or "月卡" in text or any(w in text for w in CLAIM_PAGE)):
        return next((w for w in ("一键放生", "选择小屋", "奇波图鉴已解锁", "查看详情") if w in text), "")
    return ""


def _login_task(name):
    # 只在已有签到凭据时用。任务名常有一个错字，或尾巴多读出一个键名。
    label = re.sub(r"[a-zA-Z0-9]$", "", name)
    return len(label) == 4 and label.endswith(("登录", "登陆")) and any(
        sum(a != b for a, b in zip(label, task)) <= 1 for task in LOGIN_TASKS)


def login_button(name, *, suffix=True):
    # 登录框的提示和按钮可能被认成同一个框，如「登录已过期，请重新登录」。
    button = r"(?:请|先|点击|游客|快速|一键|立即|去|授权|短信|重新|再次|继续|微信|QQ|其他方式|前往|手机|邮箱|哔哩哔哩)登[录陆]"
    if re.search(button if suffix else button + r"(?:[a-zA-Z0-9]|[（(]推荐[）)])?$", name):
        # 认得出是哪一页的，长句子是邮件、滚动公告，如「请提前下线并于维护后重新登录」，不是按钮
        if suffix or len(re.sub(r"登录已(?:过期|失效)|\W", "", name)) <= 10:
            return True
    if re.fullmatch(r"[a-zA-Z0-9]?登[录陆][a-zA-Z0-9]?", name):
        return True
    return bool(suffix and len(name) <= 10 and re.search(r"登[录陆][a-zA-Z0-9]?$", name) and not _login_task(name))


def free_login(names, text: str) -> str:
    """只略过签到任务里的登录条件，不给别的按钮放行。"""
    if (any(word in text for word in LOGIN_HARD) or any(login_button(name) for name in names)
            or not (any(word in text for word in ("签到", "已领取", "可领取", "活动时间", "奖励"))
                    or re.search("第" + DAYS, text))):
        return text
    # 「游客登录」旁边写着「第 3 天」不能被拼成签到任务。只消去同一个框里的活动条件。
    task = re.compile("^(?:" + "|".join(LOGIN_TASKS) + r"|登录即可|登录第?" + DAYS + ")")
    return "".join(task.sub("", name) for name in names if not _login_task(name))


def activity(names):
    """两个页签都在，就是活跃页。"""
    return any(all(tab in names for tab in tabs) for tabs in (ACTIVITY, ACTIVITY_JA))

OTHER_TITLES = ("活动", "奇波预览", "奇波喂食", "星赐信息", "装备强化", "灵子", "帮助目录", "任务", "玩家名片", "星临图志", "委托", "危机讨伐",
                "自由劳作", "奇波对决", "奇波对决中心", "升级", "成就", "装备替换", "形象重塑", "星沙刻痕", "钓鱼", "家具商店", "帕米邮局",
                "星烁锦标赛", "情境模式", "牧场管理", "赠礼", "星源之庭", "交易站", "宿舍入住", "宿舍管理", "灵子预览", "立牌制作", "祖赞卡之梯",
                "异脉星巢", "宝箱开锁", "集结", "栗栗花的大计划", "日渡尘影", "奇波好伙伴", "货品出售", "订单看板", "入门训练", "主线委托",
                "日常委托", "对决中心", "定弦", "往厄残影", "单人挑战", "多人挑战", "花会缘结之约", "段位奖励",
                "星之旅录", "探索度", "祖灵战歌", "排行榜", "指引之路", "灵子分解", "缘起", "能力", "试炼", "修行任务", "邂逅", "追忆",
                "装备熔炼", "潜能训练", "闪亮奇珍", "展示台", "益友", "剑技", "大赛任务", "图腾", "出战成员", "启行", "修行", "冒险公会",
                "返回", "设置", "拍照")
# 日服页面标题的官方写法（经 game_locale 转成简体以后的样子）。外服没有样本，只用来认，不放行点击
JA = {"バッグ": "背包", "キボ小屋": "奇波小屋", "キャラクター": "角色", "メールボックス": "邮箱", "プロミリア漫游记": "普罗米利亚游记",
      "农园本部": "家园中枢", "农园を出る": "离开家园", "寮を出る": "离开宿舍"}

# 大世界奇波等级的七档，面板上写成罗马数字。难度数据：world_difficulty 表；弗利斯城邦没有第一档
Tier = namedtuple("Tier", "level name title")
TIERS = tuple(Tier(i, *row) for i, row in enumerate((
    ("初之星溯", "沉寂"), ("启之星泉", "平静"), ("跃之星涌", "活跃"), ("莹之星洄", "异动"), ("灵之星流", "紊乱"), ("幽之星洋", "狂躁"),
    ("恒之星渊", "暴走")), 1))
TIER_NAMES = tuple(tier.name for tier in TIERS)
REGIONS = ("新芽山谷", "弗利斯城邦", "夏露露村")      # 世界地图上能点的几张图，大地图顶上写的也是它

# 动作名 → (默认键, 中文名)。默认键取自客户端键位表。玩家改过键的，调用方用 overrides 换掉
KEYS = {"back": ("esc", "返回"), "map": ("m", "地图"), "bag": ("b", "背包"), "hero": ("c", "角色"), "team": ("l", "编队"),
        "kibo": ("p", "奇波小屋"), "home": ("h", "进出家园"), "hub": ("g", "家园中枢"), "link": ("g", "星结"), "mount": ("t", "坐骑"),
        "talk": ("f", "对话确认")}
BANNED_KEYS = frozenset(("f2", "f3", "f6"))     # 在大世界会打开通行证、抽卡、商城，改键改到它们上面也不按

JOBS = {"retreat": "跑开脱战", "dismount": "落地下坐骑", "restart": "重开游戏"}   # 交给外面现成的流程。重开游戏不代登录
GATES = {"launch": "「自动启动并进入大世界」没有打开", "daily": "「自动关掉每日月卡和奖励画面」没有打开", "talk": "你设了遇到剧情就停下"}

# 在一屏里能做什么。编号和规划 3.4 节的动作目录、AI 通道的工具名一致。中文名要短：状态摘要只有 150 字，大世界一屏就有九样
ACTIONS = {"go_to": "飞过去", "teleport_to": "传送", "follow_route": "沿线飞", "mount": "上坐骑", "land": "落地", "scan_here": "扫描",
           "open_page": "开页面", "close_page": "关掉这一屏", "read_map_marks": "读地图标记", "set_difficulty": "换世界难度",
           "read_mail_sightings": "读目击情报", "read_inventory": "读背包", "read_warehouse": "读奇波仓库", "read_roster": "读角色练度",
           "engage": "打", "retreat": "脱战", "assign_home": "家园派驻", "capture": "星结捕捉",
           "hunt_species": "刷怪", "pick_egg": "捡蛋", "tidy_warehouse": "整理仓库"}


@dataclass(frozen=True)
class Mark:
    """一条识别依据。写了的几项要同时满足；一个场景有几条时，满足任何一条就算。"""
    title: tuple = ()           # 左上角的标题，整框等于其中一个
    every: tuple = ()           # 每个词都要有
    words: tuple = ()           # 至少有 need 个
    need: int = 1
    exact: bool = False         # words 要整框相等；默认包含就算
    never: tuple = ()           # 有一个就不算
    sign: str = ""              # 外面的像素检查给的结论（Look.signs）
    zone: tuple = WHOLE         # every 和 words 的中心要在这一块里
    hud: bool | None = None     # 小地图在不在：True 必须在，False 必须不在
    verified: bool = False
    missing: str = ""           # 没核实时写缺什么样本
    source: str = ""            # 依据从哪来


@dataclass(frozen=True)
class Key:
    action: str                 # KEYS 里的动作名
    hold: float = .05


@dataclass(frozen=True)
class Button:
    words: tuple                # 按钮上的字。画面上唯一一个对得上的才算
    exact: bool = True
    zone: tuple = WHOLE
    name: str = ""              # 有几个候选时给它起个名，日志和编号用；不写就用第一个
    shift: tuple = (0., 0.)     # 实机点的是字旁边的图标时，写它离字多远。字还是要先找到
    blank: tuple = ()           # 写着「点空白处关闭」的，空白在哪一块：那句话找到了、这一块里一个字都没有，才点它正中间


@dataclass(frozen=True)
class Wait:
    """什么都不发，等画面自己变。"""


@dataclass(frozen=True)
class Job:
    name: str                   # JOBS 里的编号


@dataclass(frozen=True)
class Edge:
    to: str
    send: Key | Button | Wait | Job
    arrive: tuple               # 到达证据：连着几帧认出其中一个场景，才算到了
    timeout: float
    risk: str = NORMAL
    verified: bool = False
    missing: str = ""
    source: str = ""            # 核实过的写依据：哪天按过、点过
    proof: tuple = ()           # 另外还要看到的字。前后是同一屏的边靠它分辨
    unless: tuple = ()          # 画面上有这些字就不发
    every: float = 0.           # 大于 0：到达之前隔这么久再发一次。对话要一句一句按
    tries: int = 3              # 最多发几次：第一次加两次重试。只许点一次的写 1
    gate: str = ""              # 用户的哪个开关打开了才走（GATES）
    check: str = ""             # 点以前整屏还要过一遍的检查（pages.CHECKS 里的名字）：按钮在哪、该不该点，都由它说
    auto: bool = True           # False：会改变人物位置或游戏状态，自动找路不走，只给专门的动作用


@dataclass(frozen=True)
class Scene:
    id: str
    name: str
    ask: str                    # 停在这一屏时请用户做什么。直接显示给用户，别写「窗口」「子会话」（会被 plain_words 换掉）
    marks: tuple = ()
    can: tuple = ()
    edges: tuple = ()
    page: str = ""              # 世界状态（channel/state.py）里用的页面大类，不写就是自己的编号
    where: str = ""             # 停下时开头那半句，不写就是「游戏停在「名字」」

    @property
    def head(self):
        return self.where or f"游戏停在「{self.name}」"


BACK, WAIT = Key("back"), Wait()
WORLD = ("world_walk", "world_ride", "world_glide", "world_swim")
OUT = (*WORLD, "home", "home_dorm", "menu")     # 关掉一个页面以后会回到的地方：从哪打开的就回哪
YES, NO = Button(("确认", "确定"), zone=DIALOG_ZONE), Button(("取消",), zone=DIALOG_ZONE)
AGAIN = "回到大世界后再点继续。"
LEAVE_HOME = f"请按 Esc 一层层关掉，再按 H 退出家园，{AGAIN}"


# 核实过的边，依据多半是这三种之一
USED = "KiboRouteTask 跑图时一直在用"
TODAY = "2026-12-22 实机按过，前后都有截图"
WALKING = "2026-12-22 实机步行时按过，前后都有截图"


def _back(to="world_walk", arrive=OUT, source="", missing="在这一屏按一次 Esc 前后各一张截图"):
    """按 Esc 回去。没核实过也算安全动作：认错了最多多开一次主菜单。"""
    return Edge(to, BACK, arrive, 5., verified=bool(source), missing="" if source else missing, source=source)


def _open(to, action, source="", missing="", timeout=8.):
    """按快捷键打开一个页面。"""
    return Edge(to, Key(action), (to,), timeout, verified=bool(source), missing=missing, source=source)


def _region(name, source=""):
    """在世界地图上点图名。只看到大地图不算到了，顶上的图名要对。"""
    return Edge("map", Button((name,)), ("map",), 8., verified=bool(source), missing="" if source else f"在世界地图上点「{name}」前后各一张截图",
                source=source, proof=(name,), auto=False)


def _page(id, name, titles, key, can, words=(), need=1, more="", seen="", back=None, edges=(), ask=""):
    """左上角有标题的整屏页面。seen 写看过哪几张真图，写了才算核实过；back 是按 Esc 回去的那条边。
    标题和小地图在同一个角上，认出标题就不用再管小地图在不在：角色页的头像常被当成小地图。"""
    missing = "" if seen else f"按 {key} 打开{name}后的整屏截图{more}" if key else f"打开{name}后的整屏截图{more}"
    marks = (Mark(title=titles, verified=bool(seen), missing=missing, source=seen or "客户端 ui_top_bar 表的页面标题"),)
    if words:
        marks += (Mark(words=words, need=need, hud=False, verified=bool(seen), missing=missing, source=seen or "客户端文字表和界面预制体"),)
    return Scene(id, name, ask or f"请按 Esc 退出{name}，{AGAIN}", marks, (*can, "close_page"),
                 (back or _back(missing=f"在{name}里按一次 Esc 前后各一张截图"), *edges))


_ROWS = (
    Scene("launcher", "启动器", "请在启动器里点「启动游戏」，进到大世界后再点继续。",
          (Mark(words=START, exact=True, verified=True, source="game_launcher，冷启动 13 次成功 12 次"),), (),
          (Edge("loading", Button(START), ("loading", "title", "login", "update", "notice", *WORLD), 150., verified=True, tries=1,
                gate="launch", source="game_launcher，冷启动 13 次成功 12 次"),)),
    Scene("title", "标题页", "请点「开始旅程」进到大世界，再点继续。",
          (Mark(words=ENTRY, exact=True, verified=True, source="game_launcher，2026-12-20 实机两帧"),), (),
          (Edge("loading", Button(ENTRY), ("loading", "monthly_card", "reward", "home", *WORLD), 300., verified=True, tries=1,
                gate="launch", source="game_launcher，冷启动 13 次成功 12 次"),)),
    Scene("login", "登录画面", "请手动登录，进到大世界后再点继续。",
          (Mark(words=(*LOGIN_HARD, *LOGIN_SOFT), verified=True, source="game_launcher"),)),
    Scene("update", "更新提示", "请自己点更新，更新完进到大世界，再点继续。",
          (Mark(words=UPDATE_PROMPTS, verified=True, source="game_launcher"),), where="游戏需要更新"),
    Scene("loading", "加载画面", "请看一眼游戏是不是卡住了，回到大世界后再点继续。",
          (Mark(words=("加载中", "正在加载", "连接中", "正在进入"), verified=True, source="game_launcher"),
           Mark(sign="加载", verified=True, source="KiboRouteTask._loading_screen，传送时一直在用"),
           Mark(words=TIPS, verified=True, source="客户端 tips_group 表；进出家园的加载真图 5 张，写的就是其中两句")), (),
          (Edge("world_walk", WAIT, (ANY,), 300., verified=True, tries=1, source="传送时一直在用；进家园实测 25–34 秒，回大世界 22–30 秒"),)),

    Scene("world_walk", "大世界，步行", "请回到大世界，再点继续。",
          (Mark(words=HUD, need=3, hud=True, verified=True, source="小地图在，加上步行按键或界面文字；真图 2 张，本机画面 3 张"),),
          ("mount", "go_to", "teleport_to", "scan_here", "open_page", "hunt_species", "pick_egg"),
          (_open("map", "map", USED), _open("menu", "back", "game_launcher，2026-12-10 实机"),
           _open("hero", "hero", WALKING), _open("team", "team", WALKING), _open("kibo_house", "kibo", WALKING),
           _open("bag", "bag", missing="步行时按 B 之后的整屏截图（骑着按过，打得开）"),
           _open("home_enter", "home", missing="步行时按 H 之后的整屏截图（骑着按过，打得开）"),
           # 上下坐骑都写在最后：两条路一样长时，先走不改变人的那条
           Edge("world_ride", Key("mount", .08), ("world_ride",), 6., verified=True, source=USED)), "world"),
    Scene("world_ride", "大世界，骑着坐骑", "请回到大世界，再点继续。",
          (Mark(words=("退出骑乘", "提升高度", "降低高度"), hud=True, verified=True, source="骑乘图标或右侧提示；真图 7 张，本机画面 25 张"),),
          ("go_to", "follow_route", "teleport_to", "scan_here", "land", "open_page", "hunt_species", "pick_egg"),
          # 在空中按 L 没有反应，要先下坐骑，所以这里没有编队
          (_open("map", "map", USED), _open("menu", "back", TODAY), _open("bag", "bag", TODAY), _open("hero", "hero", TODAY),
           _open("home_enter", "home", TODAY), _open("kibo_house", "kibo", missing="骑着直接按 P 前后各一张截图。只在主菜单里和步行时按过"),
           Edge("world_walk", Job("dismount"), ("world_walk",), 40., verified=True, tries=1, source=USED)), "world"),
    Scene("world_glide", "大世界，滑翔", "请先落地，再点继续。",
          (Mark(sign="滑翔", missing="从高处跳下滑翔时的整屏截图，看右侧提示写什么", source="没有依据，等外面给"),), ("land",),
          (Edge("world_walk", WAIT, ("world_walk", "world_ride", "world_swim"), 40., missing="滑翔落地前后各一张截图", tries=1),), "world"),
    Scene("world_swim", "大世界，游泳", "请先上岸，再点继续。",
          (Mark(words=("游泳状态下",), missing="人在水里时的整屏截图，看右侧提示写什么", source="客户端文字表 notice_swimming_changePlayer"),
           Mark(sign="游泳", missing="同上", source="没有依据，等外面给")), ("mount",),
          (Edge("world_ride", Key("mount", .08), ("world_ride", "world_walk"), 6., missing="在水里按 T 前后各一张截图"),), "world"),
    Scene("battle", "战斗", "请打完或跑开，脱战后再点继续。",
          (Mark(sign="战斗", missing="和小怪打起来时的整屏截图", source="功能 8 以后给"),
           Mark(words=("星结奇波", "动作表情", "唤回奇波", "召出奇波"), need=2, hud=True, never=("骑乘", "轮盘", "编队"),
                missing="和小怪打起来时的整屏截图：首领战里右侧只剩这三行，小怪是不是也这样",
                source="本机首领战画面 3 段：骑乘、轮盘、编队三处文字都消失")),
          ("engage", "retreat"),
          (Edge("world_walk", Job("retreat"), WORLD, 45., missing="从小怪身边跑开、脱战前后各一张截图", tries=2),), "world"),
    Scene("boss_battle", "首领战", "请先离开首领的领地，再点继续。",
          (Mark(sign="首领血条", verified=True, source="battle/hud.boss_bar，真图 68 张、小图 60 张没有认错。名牌上的「Lv.」不算：野生奇波也有"),),
          ("retreat",), (Edge("world_walk", Job("retreat"), WORLD, 45., verified=True, tries=2, source="跑图日志 46 次脱战"),), "world"),
    Scene("battle_settle", "战斗结算", "请关掉结算画面，再点继续。",
          (Mark(words=("BATTLECLEAR", "领取结算", "结算退出"), missing="打完一场出结算时的整屏截图",
                source="界面预制体 pageBattleSettle 和客户端文字表"),), ("close_page",),
          (Edge("world_walk", WAIT, (ANY,), 10., missing="结算画面会不会自己消失", tries=1),
           Edge("world_walk", Button(CLOSE_HINT, exact=False), (ANY,), 8., missing="结算画面的整屏截图，看清关闭提示写在哪"))),

    Scene("home", "家园", f"请按 H 退出家园，{AGAIN}",
          (Mark(words=("家园中枢", "离开家园"), exact=True, verified=True, source="真图：右侧三行提示，家园中枢 G、动作表情 U、离开家园 H"),
           Mark(words=("家园",), zone=HOME_BAR, hud=True, verified=True,
                source="真图：刚进家园约十秒，右侧提示还没出来，只有小地图右边写着家园的名字。名字改成不带「家园」两个字的，要等提示出来才认得")),
          ("assign_home",),
          (Edge("home_exit", Key("home"), ("home_exit", "loading", *WORLD), 8., verified=True, source=TODAY),
           _open("home_hub", "hub", TODAY))),
    _page("home_hub", "家园中枢", ("家园中枢",), "G", ("assign_home",), seen="真图 3 张", ask=LEAVE_HOME,
          back=_back("home", ("home",), TODAY), edges=(
              Edge("home_manage", Button(("奇波管理",), zone=(.85, .85, 1., 1.), shift=(0., -.039)), ("home_manage",), 8., verified=True,
                   source="2026-12-22 实机点过字上面的图标"),
              Edge("home_building", Button(("建筑管理",), zone=(0., .55, .25, .75)), ("home_building",), 8., verified=True, source=TODAY))),
    _page("home_manage", "劳作管理", ("劳作管理",), "", ("assign_home",), seen="真图 1 张", ask=LEAVE_HOME,
          back=_back("home_hub", ("home_hub", "home"), TODAY)),
    _page("home_building", "建筑管理", ("建筑管理",), "", (), seen="真图 2 张", ask=LEAVE_HOME, back=_back("home_hub", ("home_hub", "home"), TODAY)),
    Scene("home_detail", "家园里的一座建筑", LEAVE_HOME,
          (Mark(words=("已建造增效设施", "采集清单预览", "奇波正在工作中", "经验产出"), need=2, verified=True, source="真图 12 张，采集的 8 种建筑"),
           # 「精确派驻」的「精」常认成「清」「青」，所以只找后三个字
           Mark(words=("生产效率提升", "采集效率提升", "孵化效率提升", "自由派驻", "确派驻", "未派驻", "开始生产", "开始孵化", "完成孵化", "添加心愿清单"), need=2,
                verified=True, source="真图 24 张，加工、孵化、锻造的 16 种建筑。牧场没看过，可能认不出"),
           Mark(words=("自动领取收获物",), verified=True, source="真图 1 张，耕作小屋")), ("close_page",),
          (_back("home_building", ("home_building", "home_hub", "home"), TODAY),)),
    # 标题「奇波管理手册·工种」在中间偏左，左上角没有字。这一页也写着「精确派驻」「生产效率提升」，所以 pages.ORDER 里排在上一屏前面
    Scene("home_station", "家园的派驻页", LEAVE_HOME,
          (Mark(words=("奇波管理手册", "派驻条件", "工种评分"), need=2, verified=True, source="真图 4 张，采矿、伐木、手工"),), ("close_page",),
          (_back("home_detail", ("home_detail", "home_building", "home_hub", "home"), "2026-12-23 首席实机按过，退回那一座的详情页"),)),
    Scene("home_build", "家园的建造模式", f"请退出建造模式，再按 H 退出家园，{AGAIN}",
          (Mark(words=("取消布置", "收入仓库", "改变朝向", "退出耕作", "即将退出建设模式"), missing="家园建造模式、耕作模式各一张整屏截图",
                source="客户端按键提示表 pc_button_hint"),), ("close_page",),
          (_back("home", ("home", *OUT)),)),
    Scene("home_dorm", "家园的宿舍", f"请按 H 离开宿舍，再退出家园，{AGAIN}",
          (Mark(words=("离开宿舍",), exact=True, missing="人在宿舍里的整屏截图", source="客户端按键提示表「离开宿舍 H」"),), (),
          (Edge("home_exit", Key("home"), ("home_exit", "home", "loading"), 8., missing="在宿舍里按一次 H 之后的整屏截图"),)),
    Scene("home_exit", "退出家园的确认框", "请点「确认」退出家园，回到大世界后再点继续。",
          (Mark(words=("家园", "宿舍"), verified=True, source="真图：「是否要离开家园？」。离开宿舍的那句取自客户端文字表，没有真图"),), (),
          (Edge("loading", YES, ("loading", "home", *WORLD), 60., verified=True, source=TODAY),
           Edge("home", NO, ("home", "home_dorm"), 8., verified=True, source=TODAY))),
    Scene("home_enter", "进家园的确认框", "请点「取消」回到大世界，再点继续。",
          (Mark(words=("是否要进入家园",), verified=True, source="真图：「是否要进入家园？」"),), (),
          (Edge("world_walk", NO, WORLD, 8., missing="点「取消」之后的截图。离开家园那个一模一样的框点过"),
           Edge("home", YES, ("home", "loading"), 60., verified=True, source=TODAY))),
    Scene("dungeon", "副本", "请自己打完或退出来，再点继续。",
          (Mark(words=("退出副本", "退出挑战", "重新挑战本关", "剩余层数"), missing="人在副本里的整屏截图，加上按 Esc 之后的一张",
                source="客户端文字表"),), (),
          (Edge("loading", Button(("退出副本", "退出挑战")), ("loading", *WORLD), 60., ASK, missing="副本里按 Esc 之后的菜单截图"),),
          where="你在副本里，退出会丢掉进度"),
    Scene("dialogue", "剧情对话", "请看完这段剧情，再点继续。",
          (Mark(sign="对话", missing="对话中的整屏截图：没有选项、有选项各一张", source="客户端里自动、跳过是图标，没有文字可认"),), (),
          (Edge("world_walk", Key("talk"), (ANY,), 120., missing="对话中按 F 前后各一张截图；有选项时按 F 会选中第一项，要先能认出选项", every=1.,
                tries=1, gate="talk"),)),
    Scene("cutscene", "过场动画", "请等动画放完，再点继续。",
          (Mark(sign="过场", missing="过场动画的整屏截图，看有没有跳过按钮", source="没有依据，等外面给"),), (),
          (Edge("world_walk", WAIT, (ANY,), 180., missing="过场动画结束前后各一张截图", tries=1),)),

    Scene("map", "大地图", f"请按 Esc 关掉地图，{AGAIN}",
          (Mark(words=("冒险地图",), zone=PAGE_ZONE, never=("切换星结卡", "骑乘轮盘", *REFUSED), verified=True, source="teleport.map_header；本机画面 1 张"),
           Mark(words=("世界地图",), exact=True, zone=SWITCH_ZONE, never=("切换星结卡", "骑乘轮盘", *REFUSED), verified=True,
                source="KiboRouteTask._map_title_visible")),
          ("teleport_to", "read_map_marks", "set_difficulty", "close_page"),
          (_back(source=USED),
           Edge("difficulty", Button(TIER_NAMES, exact=False, zone=TIER_ZONE, name="难度名", shift=(.074, .007)), ("difficulty",), 8., verified=True,
                source="2026-12-22 实机点过 4 次，点的是字右边的箭头"),
           Edge("world_map", Button(("世界地图",), zone=SWITCH_ZONE), ("world_map",), 8., verified=True, source=TODAY),
           Edge("map_filter", Button(("筛选",), zone=(.90, .50, 1., .66), shift=(0., -.029)), ("map_filter",), 8., verified=True,
                source="2026-12-22 实机点过字上面的图标")), "map"),
    # 和奇波小屋的筛选不一样：在这里按 Esc 只关筛选，回到大地图
    Scene("map_filter", "大地图的筛选", f"请按 Esc 关掉筛选和地图，{AGAIN}",
          (Mark(words=("全选标记点",), zone=(.70, .05, 1., .20), verified=True, source="真图 3 张。它开着时，左上角的标题和右下角的「世界地图」都被挡住了"),),
          ("close_page",), (_back("map", ("map", *OUT), TODAY),), "map"),
    Scene("world_map", "世界地图", f"请按 Esc 关掉地图，{AGAIN}",
          (Mark(title=("世界地图",), never=("切换星结卡", "骑乘轮盘"), verified=True, source="game_launcher.decision，2026-12-09 实机；真图 1 张"),),
          ("close_page",),
          (_back("map", ("map", *OUT)), _region("新芽山谷", "KiboRouteTask._open_region 就是这样点的，日志里换成功 11 次"),
           _region("弗利斯城邦", "KiboRouteTask._open_region 就是这样点的，日志里换成功 10 次"), _region("夏露露村")), "map"),
    Scene("teleport", "传送点面板", f"请按 Esc 关掉地图，{AGAIN}",
          (Mark(words=("传送",), exact=True, zone=TELEPORT_ZONE, hud=False, verified=True, source="KiboRouteTask._panel_visible；本机画面 1 张"),
           Mark(sign="传送面板", verified=True, source="KiboRouteTask._panel_visible")), ("teleport_to", "close_page"),
          (_back("map", ("map", *OUT), missing="点开传送点面板再按 Esc 前后各一张截图"),
           Edge("loading", Button(("传送",), zone=TELEPORT_ZONE), ("loading", *WORLD), 60., verified=True, unless=TELEPORT_BLOCKERS, auto=False,
                source=USED)),
          "map"),
    # 小球上只有罗马数字，按文字找不到。读档位、选档位、切换都在 tier.py
    Scene("difficulty", "世界等级面板", f"请按 Esc 关掉等级面板和地图，{AGAIN}",
          (Mark(every=("平均资质",), words=("敌人等级", "掉落奖励", "当前地图等级", "启用该难度"), verified=True,
                source="真图 4 张。小球是圆的，常被当成小地图，所以不看小地图在不在"),), ("set_difficulty", "close_page"),
          (_back("map", ("map", *OUT), missing="在等级面板上按一次 Esc 前后各一张截图（实机都是点「启用该难度」出来的）"),
           Edge("map", Button(("启用该难度",)), ("map",), 10., verified=True, auto=False,
                source="2026-12-22 实机点过 4 次：没有确认框，不用加载，直接回到大地图，动画约 4 秒"))),

    Scene("menu", "主菜单", f"请按 Esc 关掉主菜单，{AGAIN}",
          (Mark(words=MENU, need=4, exact=True, verified=True, source="game_launcher，2026-12-10 实机；真图 3 张"),), ("open_page", "close_page"),
          # 邮件入口是个信封图标，没有字，按文字点不到，所以没有去邮箱的边
          (_back(arrive=(*WORLD, "home", "home_dorm"), source=TODAY), _open("kibo_house", "kibo", TODAY))),
    _page("bag", "背包", ("背包",), "B", ("read_inventory",), ("灵子", "装备", "道具", "料理", "任务道具", "奇波蛋"), 4, seen="真图 1 张",
          back=_back(source=TODAY)),
    _page("hero", "角色页面", ("角色", "角色预览"), "C", ("read_roster",), seen="真图 4 张：详情、星赐、装备、定弦", back=_back(source=TODAY)),
    _page("team", "编队页面", ("编队", "快捷编队", "阵容编辑"), "L", (), ("启用编队", "快速编队", "预设编队"), seen="真图 1 张", back=_back(source=TODAY)),
    # 弗利斯城里左上角那个圆钮点出来的。选哪一张、点「确认」都在 crowd.py
    Scene("play_mode", "模式选择", f"请按 Esc 关掉模式选择，{AGAIN}",
          (Mark(title=("模式选择",), every=("单人模式", "多人模式"), verified=True, source="真图 4 张（2026-12-30）：站着、飞着各切过来回"),), ("close_page",),
          (_back(missing="在模式选择里按一次 Esc 前后各一张截图"),)),
    # 放生模式：点「放生」进去，右下角的叉退出来。没有写成边，要放生的走 petbox 那一套把关
    Scene("kibo_release", "奇波小屋的放生模式", f"请退出放生模式，再按 Esc 关掉奇波小屋，{AGAIN}",
          (Mark(title=("奇波小屋",), words=("快速选择", "确认放生", "已选"), need=2, verified=True, source="真图 1 张"),), ("tidy_warehouse", "close_page"),
          (_back("kibo_house", ("kibo_house", *OUT), missing="在放生模式里按一次 Esc 前后各一张截图（实机点的是右下角的叉）"),)),
    Scene("kibo_filter", "奇波小屋的筛选", f"请按 Esc 关掉奇波小屋，{AGAIN}",
          (Mark(title=("奇波小屋",), words=("筛选范围", "奇波资质", "奇波评分", "主元素属性"), need=2, verified=True, source="真图 2 张"),),
          ("read_warehouse", "close_page"),
          # 按 Esc 会把整个小屋一起关掉；只想关筛选要点右上角的箭头，它没有字，表里不写
          (_back(source=TODAY),)),
    _page("kibo_house", "奇波小屋", ("奇波小屋",), "P", ("read_warehouse", "tidy_warehouse"), seen="真图 8 张", edges=(
        Edge("kibo_filter", Button(("总评", "等级", "工种"), zone=(.24, .90, .40, .97), name="筛选", shift=(-.042, 0.)), ("kibo_filter",), 8.,
             verified=True, source="2026-12-22 实机点过 3 次「总评」左边的图标"),
        Edge("kibo_house", Button(("基础信息",)), ("kibo_house",), 5., proof=("体型",), verified=True, source=TODAY)),
          back=_back(source="2026-12-22 实机按过：从大世界打开的回大世界，从主菜单打开的回主菜单")),
    _page("mail", "邮箱", ("邮箱", "邮件"), "", ("read_mail_sightings",), ("删除已读", "删除邮件", "全部领取"), 2,
          "。规划写的是按 Y，但客户端设置表里 Y 现在是「星之旅录」，「邮箱」那一行已停用"),
    # 活跃页左上角没有标题，两个页签在上边正中。里面写着「每日登录」「累计登录 5 天」，别当成停在登录画面
    Scene("activity", "活跃页", f"请按 Esc 关掉活跃页，{AGAIN}",
          (Mark(every=ACTIVITY, exact=True, verified=True, source="真图 3 张（2026-12-31）：日常、周常两页，按 Esc 回到了主菜单"),
           Mark(every=ACTIVITY_JA, exact=True, verified=True, source="国服同一页真图，加上日服官方文字表")), ("close_page",),
          (_back(source="2026-12-31 实机按过：从主菜单打开的回主菜单"),), where="游戏里开着一个页面"),
    replace(_page("other_page", "别的页面", OTHER_TITLES, "", ()), ask=f"请按 Esc 关掉它，{AGAIN}", where="游戏里开着一个页面"),
    # 正打着的时候也能开着。瞄着不能抓的，画面上会写「无法星结」这类话，所以不能见到「无法」「不可」就不认
    Scene("capture", "星结界面", f"请按 G 退出星结界面，{AGAIN}",
          (Mark(words=("切换星结卡", "退出星结模式"), exact=True, never=("骑乘轮盘", "冒险地图", "世界地图", "异常", "教程", "未开放"), verified=True,
                source="真图 29 张：步行、骑着、悬在空中、正被追着打。大世界的图标全收起来了，右侧只剩这几行提示"),), ("capture", "close_page"),
          (Edge("world_walk", Key("link"), (*WORLD, "battle", "boss_battle"), 5., verified=True,
                source="2026-12-22 实机按过：按 G 进去、再按 G 出来，前后都有图"),)),
    # 头一次抓到一种，星结界面自己收起来，停在这一页。底下有「一键放生」，所以点左边中间那块空白。那句话比别的字晚半秒，出来了才关得掉
    Scene("kibo_new", "刚抓到的奇波的介绍页", f"请点一下左边空白的地方关掉它，别碰底下的「一键放生」，{AGAIN}",
          (Mark(words=("一键放生", "选择小屋", "查看详情"), need=2, exact=True, verified=True, source="真图 30 张，五种奇波"),
           Mark(every=("一键放生",), words=("空白区域关闭", "点击空白"), verified=True, source="同上，另外两个按钮没认出来的时候")), ("close_page",),
          (Edge("world_walk", Button(("空白区域关闭",), exact=False, name="左边的空白", blank=(.03, .48, .21, .72)),
                (*WORLD, "capture", "battle", "boss_battle"), 8., verified=True, source="2026-12-22 首席实机点过 2 次 (.12, .60)，都关掉了"),)),
    Scene("wheel", "骑乘轮盘", f"请按 Esc 关掉轮盘，{AGAIN}",
          (Mark(words=("编辑轮盘",), verified=True, source="KiboRouteTask._inspect_mount_wheel"),
           Mark(sign="轮盘", verified=True, source="mounts.wheel_open")), ("close_page",),
          (_back(arrive=WORLD, missing="长按 T 打开轮盘再按 Esc 前后各一张截图"),), where="游戏里开着选坐骑的轮盘"),

    Scene("monthly_card", "月卡领取画面", "请自己领取月卡奖励，回到大世界后再点继续。",
          (Mark(words=CLAIM_PAGE, verified=True, source="2026-12-24 04:44 主人的软件存下的真图和日志"),
           Mark(every=("月卡",), words=("今日奖励", "每日奖励", "空白处关闭"), missing="同上", source="game_launcher.decision")), ("close_page",),
          (Edge("reward", Button((*CLAIM_HINT, *CLOSE_HINT), exact=False), ("reward", "home", *WORLD), 8., tries=1, gate="daily",
                missing="月卡领取那一屏点一下前后各一张截图"),
           # 不点它也会倒数过去。开关关着、点那一下还没放行的，走这一条
           Edge("reward", WAIT, ("reward", "home", *WORLD), 40., verified=True, tries=1, source="2026-12-24 日志里从 5 数到 4"))),
    Scene("reward", "获得奖励的画面", "请自己关掉奖励画面，回到大世界后再点继续。",
          (Mark(every=("获得",), words=CLOSE_HINT, never=("前往",), verified=True, source="game_launcher.decision，2026-12-10 04:00 实拍"),),
          ("close_page",),
          (Edge("world_walk", Button(CLOSE_HINT, exact=False, blank=(.35, .82, .65, .97)),
                ("home", "monthly_card", "menu", *WORLD), 8., tries=1, gate="daily",
                missing="点奖励画面下方空白处前后各一张截图"),)),        # 主人 2026-12-24 的截图：写着「点击下方空白处关闭」，要点那行字下面的空白
    Scene("notice", "游戏公告", "请自己关掉公告，进到大世界后再点继续。",
          (Mark(every=("公告",), words=("×", "✕", "关闭"), exact=True, missing="上线弹出公告时的整屏截图", source="game_launcher.decision"),), ("close_page",),
          (Edge("title", Button(("×", "✕", "关闭")), (ANY,), 8., tries=1, missing="关掉公告前后各一张截图"),)),
    Scene("popup", "提示框", "请自己点一下，回到大世界后再点继续。",
          (Mark(words=MODAL, zone=DIALOG_ZONE, verified=True, source="game_launcher"),), (),
          (Edge("world_walk", BACK, (ANY,), 5., ASK, missing="每一种提示框的整屏截图，核实过的才能放进白名单"),),
          where="游戏里弹出了一个要你自己点的提示框"),
    Scene("defeated", "角色倒下的画面", "请自己点「复苏」，回到大世界后再点继续。",
          (Mark(words=(*FALLEN_TITLES, FALLEN_SAYS), verified=True,
                source="真图 1 张，2026-12-31 实机：标题 CHALLENGE FAILED，只有一颗「复苏」；另一种标题出自界面预制体 pageBattleFailed"),
           Mark(words=("复活",), exact=True, hud=False, never=("背包", "料理", "药剂", "恢复"),
                missing="写着「复活」的整屏截图：真图上写的是「复苏」", source="客户端文字表 ui_hintFight_02")),
          (), (Edge("loading", Button(STAND_UP), ("loading", *WORLD), 20., verified=True, tries=2, check="复苏",
                    source="2026-12-31 实机点过 1 次，前后都有图：四秒回到最近的传送点，不花东西"),),
          where="角色倒下了"),
    Scene("offline", "掉线或游戏没开", "请重新打开游戏进到大世界，再点继续。",
          (Mark(words=LOST, missing="断网时弹出的提示，整屏截图", source="KiboRouteTask.GAME_LOST_WORDS，客户端文字表 notice_network_*"),), (),
          (Edge("launcher", Job("restart"), ("launcher", "title", "loading", "home", *WORLD), 600., tries=2, missing="实机断一次网，看重开流程走不走得通"),),
          where="游戏掉线了，或者没有打开"),
    # 下面四屏是同一个框（标题「退出登录」，右上角一个 ×），看上面写的缘故分。一条路都没有：软件不关它，更不替他登回去
    Scene("kicked", "被顶下线的提示", "要接着用，先在那边退出，再点一次开始。",
          (Mark(words=("重复登录", "已在其它设备上登录", "被挤掉了"), verified=True, source="真图 1 张，2026-12-23 实机；客户端 errorCode 表 1901、1906、1907"),),
          where="这个号在别的设备上登录了，软件已经停下，不会自己登回去，免得把那边挤下线"),
    Scene("barred", "游戏自己断开连接的提示", "建议先别用自动操作，自己登录看一下账号有没有问题。",
          (Mark(words=("行为检测异常", "客户端环境异常", "已被封禁"), missing="不用特地去截，碰到了会留一张在本机",
                source="客户端 errorCode 表 103、1910、10009、10224、21114、21600、21601"),),
          where="游戏断开了连接，说账号或者客户端有问题，软件已经停下"),
    Scene("upkeep", "服务器维护的提示", "开了以后再点一次开始。",
          (Mark(words=("服务器维护中", "服务器正在维护中", "暂时无法登录"), missing="维护时点「开始旅程」弹出来的提示，整屏截图",
                source="客户端 errorCode 表 104、110、1026、1902、10205 到 10207"),), where="游戏服务器在维护"),
    Scene("signed_out", "号被退出来的提示", "弄清楚是怎么回事，再点一次开始。",
          (Mark(words=("退出登录",), missing="不用特地去截，碰到了会留一张在本机", source="同一个框，写的缘故不在表里"),),
          where="游戏把号退出来了，软件已经停下，不会自己登回去"),
    Scene("paid", "付费画面", "请自己关掉付费画面，回到大世界后再点继续。",
          (Mark(words=PAID, verified=True, source="game_locale.PAID_WORDS，ai_control.paid_screen"),
           Mark(title=PAID_TITLES, missing="不用特地去截，跑图时碰到了留一张就行", source="客户端 ui_top_bar 表")), (),
          (Edge("world_walk", BACK, (ANY,), 5., missing="不用特地去截"),)),
    Scene("unknown", "认不出的画面", "请看一眼游戏，回到大世界后再点继续。", (), (),
          (Edge("world_walk", BACK, (ANY,), 5., missing="停下时存在本机的那张画面", tries=1),), where="认不出游戏停在哪一屏"),
)
SCENES = {scene.id: scene for scene in _ROWS}


def label(send):
    """这条边发的是什么，给日志和编号用。"""
    if isinstance(send, Key):
        return KEYS[send.action][1]
    if isinstance(send, Button):
        return send.name or send.words[0]
    return JOBS[send.name] if isinstance(send, Job) else "等"


def edge_id(origin, edge):
    return f"{origin}>{edge.to}/{label(edge.send)}"


def arrived(edge, origin, scene):
    """看到 scene 算不算走完了这条边。付费画面和认不出的永远不算。"""
    if scene in ("paid", "unknown"):
        return False
    return scene in edge.arrive or ANY in edge.arrive and scene != origin


def key_for(action, overrides=None):
    """动作名换成按键。玩家改过键的写在 overrides。改到会打开付费页面的键上时拒绝。"""
    key = str((overrides or {}).get(action, KEYS[action][0])).strip().lower()
    if key in BANNED_KEYS:
        raise ValueError(f"「{KEYS[action][1]}」被改到了会打开付费页面的键上，不能按")
    return key


def problems(table):
    """场景表哪里写错了。没有问题返回空列表。"""
    found = []
    for id, scene in table.items():
        found += [f"{id} 编号不一致"] * (scene.id != id)
        found += [f"{id} 能做的事不在目录里"] * bool(set(scene.can) - set(ACTIONS))
        for edge in scene.edges:
            send = edge.send
            wrong = {
                "去处不在表里": edge.to not in table,
                "指向付费画面": edge.to == "paid" or "paid" in edge.arrive,
                "没有到达证据": not edge.arrive or bool(set(edge.arrive) - set(table) - {ANY}),
                "没有超时或次数": not (edge.timeout > 0 and edge.tries >= 1),
                "等的是自己": isinstance(send, Wait) and id in edge.arrive,
                "风险级别不认识": edge.risk not in (NORMAL, ASK),
                "没核实又没写缺什么": not edge.verified and not edge.missing,
                "核实过又没写依据": edge.verified and not edge.source,
                "开关不认识": bool(edge.gate) and edge.gate not in GATES,
                "发的东西不对": (send.action not in KEYS if isinstance(send, Key) else not send.words if isinstance(send, Button)
                           else send.name not in JOBS if isinstance(send, Job) else not isinstance(send, Wait)),
            }
            found += [f"{id} → {edge.to}：{text}" for text, bad in wrong.items() if bad]
    return found


if _found := problems(SCENES):
    raise ValueError("场景表有错：" + "；".join(_found))
EDGES = {edge_id(scene.id, edge): (scene.id, edge) for scene in _ROWS for edge in scene.edges}
# 现在的启动和重开流程本来就会自动走、但还没有实机走通过的边（SPEC 4.6、4.8）。接线时传给 Options.trust，就和现在的行为一致。
# 月卡领取那条不在里面：现在的代码认不出客户端的原文，放行以后才会真的去点，要负责人单独定
IN_USE = ("reward>world_walk/空白处关闭", "notice>title/×", "offline>launcher/重开游戏")
