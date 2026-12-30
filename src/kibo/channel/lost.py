"""停在别处：认不出的画面上能不能按 Esc，开跑前停在游戏里的某一页要不要走回去，付费画面是凭哪几块字认的。

只看一眼画面上的字（pages.Look），不截图、不发输入。走路在 navigate.py，开游戏那条路在 camera.enter_world。约定见 docs/spec/start.md。
剧情对话、过场动画没有真图可对，像的就当是：宁可多等，不去按。
"""
from __future__ import annotations

from src.kibo import game_launcher as launch
from src.kibo.ai_control import DRAW, own_paid
from src.kibo.channel import pages
from src.kibo.channel import scenes as s
from src.kibo.game_locale import PRICE
from src.kibo.servers import MADE

# 有几块中文字。本机开游戏时存下的画面里，加载的最多 2 块，没见过的整页最少 7 块
FEW = 4                                 # 不超过这么多，多半是字幕或者加载，不当成一个页面
TALK, SAYS = (.25, .70, .75, .97), 10   # 台词写在正下方这一块。有台词的，连说话的人、几个选项都算上也到不了这么多
FIGHT, STORY, DIM = launch.WAITS
POPUP, NOTICE = "需要人工确认弹窗", "请手动关闭公告"
VAGUE = ("未知", "等待", NOTICE, *launch.PASSING)          # 光看有没有那几个字就会这么说：任务、台词里也有「修复」「继续」「公告」
# 停在这些地方，导航知道怎么走回大世界，走不了的也说得清为什么。别的照原来的办：还没进游戏、正在加载、付费的、要用户点的
WALKS = set(s.SCENES) - {"launcher", "title", "login", "update", "loading", "offline", "paid", "popup", "notice", "reward", "monthly_card",
                         "home", "unknown", "battle", "boss_battle", "dialogue", "cutscene", *s.SENT_OUT, *s.WORLD}


def hands_off(look):
    """认不出的画面上为什么一下都不能按：(哪一种, 为什么, 请用户做什么)。可以按 Esc 试试的返回 None。"""
    texts = [pages.clean(word.text, look.lang) for word in look.words]
    if risky := next((word for word in s.RISKY if word in "".join(texts)), ""):
        return "risky", f"画面上写着「{risky}」，软件没有碰它", "请自己关掉这个画面，回到大世界后再点继续。"
    if sum(any(hint in text for text in texts) for hint in s.HUD) >= 3:
        return "dim", "看着像在大世界，可是左上角的小地图认不出来", "请看看小地图是不是被挡住了，再点继续。"
    rows = [word for word, text in zip(look.words, texts) if not text.isascii()]          # 号码、键帽上的字母不算
    if not rows:
        return "blank", "画面上没有字", ""
    left, top, right, bottom = TALK
    says = any(word.x is not None and left <= word.x <= right and top <= word.y <= bottom for word in rows)
    if len(rows) <= (SAYS if says else FEW):
        return "story", "像是正在放剧情，软件没有动它", "请看完这段剧情，再点继续。"
    return None


def better(state, look):
    """launch.decision 说不准、说要等、说要人处理的，照场景表再认一遍。返回接着该怎么办：原来那句、launch.LOOKED 里的一种，或者「就绪」「家园」。
    背包里有「礼包」，任务栏里会写「继续」「修复」，光看有没有那几个字，会把它们当成付费画面、提示框、更新。"""
    seen = pages.recognise(look)
    scene, moving = seen.scene, {"battle": FIGHT, "boss_battle": FIGHT, "dialogue": STORY, "cutscene": STORY}
    if scene in ("world_walk", "world_ride"):
        return "就绪"
    if scene == "home":
        return "家园"
    if scene in WALKS:                      # 左上角只写着「返回」的说不准，登录时的小页面也这么写
        return launch.STRANGE if set(seen.words) == {"返回"} else launch.INSIDE
    kind = (hands_off(look) or ("",))[0] if scene in ("unknown", "loading", "update") else ""
    if kind == "dim" and state in VAGUE:                # 右侧的提示都在，就是大世界。任务里写着「修复」，不是在更新
        return DIM
    if scene == "loading" and state in ("未知", "等待", launch.PAID_PAGE, POPUP):          # 加载时的小提示里有「购买」
        # 只认小提示那几句：登录的小框会把背景压暗，光看像素也像在加载
        return launch.LOADING if "小提示" in seen.words else "等待" if state == "等待" else "未知"
    if scene == "login" and "设置" in pages.within(look, s.PAGE_ZONE):          # 设置里「账户」那一页，不是要人登录
        return "游戏停在设置里的「账户」那一页，上面有「切换账号」，软件没有碰它。请按 Esc 关掉设置，回到大世界后再点继续。"
    if scene in moving and state in VAGUE:              # 任务里写着「修复断桥」，不是游戏要更新
        return moving[scene]
    # 是台词、说明里带着「继续」「公告」，不是有个框。单独写着「公告」的说不准，还是交给他关
    if scene == "unknown" and (state == POPUP or state == NOTICE and all(pages.clean(word.text, look.lang) != "公告" for word in look.words)):
        state = "未知"
    if state != "未知":
        return state
    if scene != "unknown":
        return launch.PAID_PAGE if scene == "paid" else state
    return {"story": STORY, "blank": state}.get(kind, launch.STRANGE)


def parked(look):
    """停在哪、请用户做什么，一句话。软件不替他走回去的时候用；look 是 None 就是截不到画面。"""
    if look is None:
        return "截不到游戏画面。请看一眼游戏还在不在，回到大世界后再点继续。"
    scene = pages.recognise(look).scene
    if scene in s.WORLD:
        return "看着已经在大世界了，可是右侧那几个按键的提示认不全。请看看它们是不是被挡住了，再点继续。"
    page = s.SCENES[scene]
    _, why, ask = page.id == "unknown" and hands_off(look) or ("", "", "")
    return f"{why or page.head}。{ask or page.ask}"


def paid_words(look):
    """付费画面是凭哪几块字认的：[[字, 横, 竖], …]，位置 0–1。只写进日志，认错了好查。"""
    rows = [(pages.clean(word.text, look.lang), word) for word in look.words]
    langs = () if look.lang == "zh-CN" else (look.lang,) if look.lang in MADE else MADE

    def hit(text):
        return any(word in text for word in s.PAID) or text in s.PAID_TITLES or PRICE.search(text) or DRAW.search(text)
    for size in (1, 2, 3):              # 一块字里就有的先算；都没有，再看相邻几块拼起来像不像
        found = [("".join(text for text, _ in part), part[0][1]) for part in (rows[i:i + size] for i in range(len(rows) - size + 1))
                 if hit("".join(text for text, _ in part))]
        if not found and langs:         # 外服的看原字
            raws = [(word.raw or word.text, word) for _, word in rows]
            found = [("".join(text for text, _ in part), part[0][1]) for part in (raws[i:i + size] for i in range(len(raws) - size + 1))
                     if own_paid([text for text, _ in part], *langs)]
        if found:
            return [[text[:20], *(None if at is None else round(at, 2) for at in (word.x, word.y))] for text, word in found]
    return []
