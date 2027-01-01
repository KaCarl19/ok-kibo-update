"""群落循环开跑前替用户换编队，跑完换回去。约定见 docs/spec/outfit.md。

主人 2026-12-29：「开跑前帮玩家换上，结束后帮玩家换回去」，换的是星云伊欧：人按左键它就跟着远程打，三十米外、飞在头顶上的都够得着；
「其次就是换编队，主控高练度远程角色」。

只在编队页里点，点一下当场就换上，游戏不再问。奇波是跟着角色走的，换了人，她自己那只跟着来。
动手以前先把原来的样子写进 FILE，换回去、亲眼看到了才删。中间断了、关了软件，下一趟开跑先照它换回去，换不回去就不再换：不拿换过的当原来的。
认不准的一律不点。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from contextlib import suppress
from itertools import count
from pathlib import Path

import cv2
import numpy as np

from src.kibo.account import _write
from src.kibo.battle.team import WEIGHTS
from src.kibo.channel import work
from src.kibo.growth import read
from src.kibo.growth.data import KINDS

logger = logging.getLogger(__name__)

FILE = Path(__file__).resolve().parents[2] / "user_data" / "outfit.json"
NEBULA, ELEMENTS = "星云伊欧", ("雷属性", "暗属性")          # 名字前面可能带异色、星彩、闪光。筛选里几样属性是「有一样就算」
LOOKS = "异色", "星彩", "闪光"
# 下面都是 1920×1080 的像素
XS, YS = [302 + 145.4 * k for k in range(10)], (546, 693, 842)              # 奇波那一页摊开以后一间三排十格，字条的正中
HXS, HYS = [310 + 143.1 * k for k in range(10)], (570, 716, 862)           # 角色那一页摊开以后，字条的正中
KIBO, HERO = "奇波", "角色"
SPREAD = {KIBO: (1632, 976), HERO: (1649, 964)}                             # 摊开、收起来是同一个地方
NAMES = {KIBO: (743, 975), HERO: (717, 961)}                                # 「显示名字」那个开关
KNOB = {KIBO: (752, 966, 772, 986), HERO: (726, 951, 746, 971)}             # 开着的时候圆钮停在这里，是金色的
SIFT, RESET, SURE, ALL = (284, 975), (1152, 875), (1434, 875), (710, 386)   # 筛选、重置筛选、确认、所有小屋
NEXT, PREVIOUS = (1845, 670), (73, 670)                                     # 下一间、上一间
CAPTION, INDEX = (850, 394, 1070, 422), (915, 366, 1000, 399)               # 摊开以后上面写着的小屋名字，和名字上面的号码
PLACE = (1740, 10, 1800, 85)                                                # 选奇波那一页右上角「No.3」的 3：是几号位的
QUICK, SIFTING, ADVICE, SQUAD = (1640, 960, 1830, 1024), (290, 255, 370, 292), (1530, 800, 1650, 850), (1630, 24, 1750, 68)
STRIP = (340, 985, 1580, 1025)                                              # 选角色那一页没摊开时，底下那一排卡片上的字
LIST, LISTED = (1771, 46), (15, 105, 230, 200)                               # 右上角那个钮，点开是一共几队；摊开以后左上角写着「预设编队」
ROWS, ROW_X, BLANK = (285, 513, 741, 897), 420, (1350, 540)                 # 四队各点哪里：最底下那一行的卡片贴着边，点不动，点它的名字。BLANK：点这里收起来
ENABLE, QUICK2 = (1569, 930, 1802, 1030), (1221, 930, 1455, 1030)           # 「启用编队」：正看着的不是在用的那一队才有，「快速编队」这时候挪到左边
EMPTY = (500, 425, 640, 485), (925, 425, 1065, 485), (1350, 425, 1490, 485)  # 空位子上写着「No.2」和一个加号；有人的位子这里什么字都没有
UNUSED, YES = (740, 495, 1250, 580), (1240, 661)                            # 摆着的不是在用的那一队，退出去要问「当前队伍预设尚未启用，您要直接退出吗」；它的「确认」
CLEARLY, NEARLY = 1.1, .9                                                   # 换一队要强出这么多；差不过这么多的几队，挑动得最少的
WAIT_S, HOUSES, PAGES, TRIES, FAILS = 4., 24, 8, 3, 4                       # FAILS：换了这么多回都没换回去的，不再动手，账留着等他自己弄好
STAND = {KIBO: ((365, 610), (850, 640), (1620, 440)), HERO: ((565, 620), (1100, 700), (1410, 640))}         # 总览上三位各站在哪。两块名牌叠在一起认不出的时候照这个点
AGAIN = "弄好以后把「开跑前替我换编队」关掉再打开"
CLOSE = .85                                                                 # 练度差不多：攻击有最高那位的这么多就算


class Astray(Exception):
    """没照着走成，说清楚停在哪一步。不是用户停的，也不耽误开跑。"""


class _Asking:
    """手上的每一下以前都先问一句还做不做（robe.go_on 自己抛）：按键、拖动、挪鼠标、走路都从这里过，叫停以后一下都不多按。"""
    ACTS = frozenset(("key", "spot", "pull", "hover", "aside", "picture", "look", "sleep", "open"))

    def __init__(self, robe, hands):
        vars(self).update(_robe=robe, _hands=hands)

    def __setattr__(self, name, value):
        setattr(self._hands, name, value)

    def __getattr__(self, name):
        real = getattr(self._hands, name)
        if name not in self.ACTS:
            return real

        def act(*args, **more):
            self._robe.go_on()
            return real(*args, **more)
        return act


def forget(path=None):
    """界面上把开关关掉又打开：换不回去、写坏了的那份账不再拦着，挪到旁边留底。还能还的、这会儿打不开的不动，照旧下回还。"""
    path = path or FILE
    try:
        stuck = _read(path.read_text("utf-8"))["fails"] >= FAILS
    except ValueError:
        stuck = True
    except OSError:
        return
    if stuck:
        kept = (path.with_name(f"{path.stem}.{time.strftime('%Y%m%d-%H%M%S')}-{k}.old.json") for k in count())
        with suppress(OSError):                     # 挪不走就还拦着，下回再点
            os.rename(path, next(one for one in kept if not one.exists()))             # 一秒里挪两份的，不能盖掉前一份


def _read(text):
    """一份账，每一样都对得上写法。写坏了的抛 ValueError。"""
    kept = json.loads(text)
    try:
        kept.setdefault("who", ""), kept.setdefault("fails", 0), kept.setdefault("after", []), kept.setdefault("home", None)
        whole = lambda n: type(n) is int
        fits = (type(kept["squad"]) is str and type(kept["who"]) is str and whole(kept["fails"]) and type(kept["after"]) is type(kept["team"]) is type(kept["pets"]) is list and len(kept["team"]) == 3
                and all(one is None or type(one["name"]) is str and (one["kibo"] is None or type(one["kibo"]["name"]) is str) for one in kept["team"])
                and all(type(pet[name]) is str for pet in kept["pets"] for name in ("hero", "house", "name"))
                and all(pet["number"] is None or whole(pet["number"]) for pet in kept["pets"])
                and all(not pet["name"] or whole(pet["level"]) and len(pet["spot"]) == 2 and all(map(whole, pet["spot"])) for pet in kept["pets"])
                and (kept["hero"] is None or whole(kept["hero"]["slot"]) and kept["hero"]["slot"] in (0, 1, 2) and type(kept["hero"]["out"]) is type(kept["hero"]["in"]) is str)
                and (kept["home"] is None or kept["home"]["row"] in range(len(ROWS)) and kept["home"]["to"] in range(len(ROWS)) and type(kept["home"]["squad"]) is str))
    except (LookupError, TypeError, AttributeError):
        fits = False
    if not fits:
        raise ValueError("不是换编队的账")
    return kept


def bare(name):
    """去掉「异色」「星彩」「闪光」这些前缀。"""
    while (short := next((name[len(look):] for look in LOOKS if name.startswith(look)), None)):
        name = short
    return name


def same_face(a, b):
    """两个小气泡里画的是不是同一个人。真图：同一个人在不同的格子里 0.92 以上，两个人最高 0.72（2026-12-31）。"""
    if a is None or b is None or a.shape != b.shape:
        return False
    a, b = (cv2.GaussianBlur(one.astype(np.float32), (0, 0), 1) for one in (a, b))          # 每一格落在半个像素上的位置不一样，先抹匀；上下能差两个像素
    core = a[6:24, 7:25].astype(float)
    core -= core.mean((0, 1))
    best = -1.
    for down in range(-2, 3):
        for right in range(-2, 3):
            other = b[6 + down:24 + down, 7 + right:25 + right].astype(float)
            other -= other.mean((0, 1))
            best = max(best, float((core * other).sum() / ((core * core).sum() * (other * other).sum() + 1e-9) ** .5))
    return best > .85


def is_nebula(name):
    return bool(name) and bare(name) == NEBULA


def alike(a, b):
    """认出来的两个名字是不是同一个：一模一样，或者三个字以上、一样长、只差一个字（「源千代」认成「源干代」）。"""
    return bool(a) and bool(b) and (a == b or len(a) == len(b) >= 3 and sum(x != y for x, y in zip(a, b)) == 1)


def cells(frame, ocr, kind=KIBO, rows=(0, 1, 2)):
    """摊开的一页，一格一格：{(排, 列): {"name", "level", "busy", "used", "lit"}}。显示名字的时候 level 是空的，显示等级的时候 name 是空的。
    busy 在家园干活、正骑着；used 右上角有小气泡，别人带着；lit 就是现在带着的这只。没有字条的格子不写。rows 只看这几排。"""
    img = read._open(frame)
    xs, ys = (XS, YS) if kind == KIBO else (HXS, HYS)
    out = {}
    if img is None:
        return out
    for row in rows:
        y, found = ys[row], {}
        for text, x, _, _ in read._words(img, ocr, (225, y - 16, 1700, y + 16), 2):          # 再宽就把「家园中」和名字连成一团，漏好几格
            column = min(range(10), key=lambda k: abs(xs[k] - x))
            if abs(xs[column] - x) > 62:
                continue
            cell = found.setdefault(column, dict(name="", level=None, busy=False, used=False, lit=False))
            if re.search(r"家园|骑乘", text):
                cell["busy"] = True
            elif level := re.search(r"[Ll][VvYy]\D{0,2}(\d{1,3})", text):
                cell["level"] = int(level[1])
            elif re.search(r"[一-鿿ぁ-ヿA-Za-z]", text) and _weight(text) > _weight(cell["name"]):           # 他自己起的名字什么字都有
                cell["name"] = text
        for column, cell in found.items():
            if not (cell["name"] or cell["level"]):
                continue
            x = round(xs[column])
            if kind == KIBO:
                blue = lambda left, right: float((img[y - 70:y - 20, x + left:x + right, 0].astype(int) - img[y - 70:y - 20, x + left:x + right, 2]).mean())
                # 亮着的那一格是一块蓝光，两边都比挨着的格子缝蓝得多。底下透着天，光看蓝不蓝的话，最左边那一格也会当成亮着（12-29 实机）
                cell["lit"] = min(blue(-66, -56) - blue(-79, -71), blue(56, 66) - blue(71, 79)) > 15
                cell["used"] = bool((img[y - 98:y - 66, x + 34:x + 66].min(axis=2) > 235).mean() > .05)
                if cell["used"]:                    # 气泡里画着是谁在用它。别的小队在用的也会有，那可能就是她自己
                    cell["face"] = img[y - 96:y - 68, x + 34:x + 64].copy()
            else:
                edge = img[y - 118:y - 6, x - 58:x - 53].reshape(-1, 3).astype(int)
                # 亮着的那一张两边都有一条亮金边。光看边上红不红，背后站着火红的奇波时，没亮的也会当成亮着，换成了还说没换成（2026-12-31 实机）
                gold = lambda left, right: (lambda p: ((p[:, :, 2] > 225) & (p[:, :, 1] > 165) & (p[:, :, 2] - p[:, :, 0] > 25)).any(1).mean())(
                    img[y - 118:y - 6, x + left:x + right].astype(int))
                cell["lit"] = bool((edge[:, 2] - edge[:, 0]).mean() > 25 and min(gold(-62, -50), gold(50, 62)) > .3)          # 真图：亮着的 0.45 以上，别的不到 0.16
            out[row, column] = cell
    return out


def _weight(text):
    """一格里认出好几样字的时候，哪个像名字：汉字多的，再看长短。"""
    return sum("一" <= ch <= "鿿" for ch in text), len(text)


def page(frame, ocr):
    """现在是编队里的哪一页：总览、角色、角色摊开、奇波、奇波摊开、筛选。都不像的是空串。"""
    img = read._open(frame)
    if img is None:
        return ""
    if "筛选" in read._text(img, ocr, SIFTING):
        return "筛选"
    if "编队" not in read._text(img, ocr, read.TITLE):
        return ""
    caption = read._text(img, ocr, CAPTION)
    if "角色选择" in caption:
        return "角色摊开"
    if "小屋" in caption or "显示名字" in read._text(img, ocr, (560, 955, 720, 995)):          # 小屋能改名，改过的看底下那个开关
        return "奇波摊开"
    if "快速编队" in read._text(img, ocr, QUICK) or "启用" in read._text(img, ocr, ENABLE):
        return "总览"
    if "推荐" in read._text(img, ocr, ADVICE) or "No" in read._text(img, ocr, (1660, 30, 1830, 80)):
        return "奇波"
    return "角色" if len(read._words(img, ocr, STRIP, 2)) >= 2 else ""              # 底下得真有一排卡片：总览上「快速编队」没认出来的时候也走到这里，当成角色页会点到它身上


def score(hero, owned, facts):
    """她现在大概打多疼，和 hunt_hands.strongest 同一套数。只知道等级的照等级算。"""
    level, row = hero.get("level"), owned.get(hero.get("id"))
    level = level or (row.level if row else None)
    if not level:
        return 0.
    mark = facts.attack(level) if facts else float(level)
    if row is not None:
        for step, first, got in ((WEIGHTS["技能每级"], 1, row.skills.get("普攻")), (WEIGHTS["装备每级"], 0, row.gear)):
            mark *= 1. if got is None else 1 + step * (got - first)
    return mark


def choose(team, others, far, mark):
    """这一趟谁上：(她, 要不要换进队里)。team、others 是 [{"id", "name", "level", "kibo"}]；far 是普攻够得着远处的编号；mark(她) 是练度。
    练度和最高的差不多（CLOSE）的远程角色里挑最高的，队里没有就从外面换进来。一个都没有的，用队里练度最高的。
    队里已经有人带着星云伊欧、练度也差不多的，就用她：能不换就不换。"""
    known = [one for one in (*team, *others) if one and mark(one)]
    mine = [one for one in team if one and mark(one)]
    if not mine:
        return None, False
    top = max(map(mark, known))
    ranged = [one for one in known if one["id"] in far and mark(one) >= CLOSE * top]
    best = max(ranged or mine, key=lambda one: (mark(one), one in mine))
    ready = [one for one in mine if is_nebula((one.get("kibo") or {}).get("name")) and mark(one) >= CLOSE * top and (one["id"] in far or best["id"] not in far)]
    if ready and best not in ready:
        best = max(ready, key=mark)
    return best, best not in mine


def best_squad(squads, others, far, mark):
    """用哪一队打：squads 是 [三位]，第 0 个是现在用着的，看不清的是 None。返回第几个，不用换是 0。
    上场的那一位最要紧，另外两位倒下了才轮得到，算她们四分之一。差不多强的几队里，挑动得最少的：不用换人的先，已经带着星云伊欧的先，现在这一队先。"""
    rows = []
    for index, team in enumerate(squads):
        ids = {one["id"] for one in team or () if one}
        best, outside = choose(team or (), [one for one in others if one["id"] not in ids], far, mark)
        if best is None or not all(team):                                   # 没编满的、有一位认不出来的不用
            if index == 0:
                return 0
            continue
        rest = sorted(mark(one) for one in team if one["id"] != best["id"])[-2:]          # 从外面换进来的，替下最弱的那位
        worth = mark(best) * (1. if best["id"] in far else CLOSE) + .25 * sum(rest)
        rows.append((index, worth, outside, is_nebula((best.get("kibo") or {}).get("name"))))
    top = max(row[1] for row in rows)
    if rows[0][1] * CLEARLY >= top and not rows[0][2]:                      # 现在这一队就差不多，人也不用换
        return 0
    return min((row for row in rows if row[1] >= NEARLY * top), key=lambda row: (row[2], not row[3], row[0]))[0]


class Wardrobe:
    """在编队页里动手。hands 是作业的手（channel/work.py 的 Hands），who 是现在哪个号。用户停了、切走了抛出来的照样往外抛，这里不接。
    认不准的一律不点，抛 Astray；账要亲眼看到换回去了才销。"""

    def __init__(self, hands, know, say=lambda text: None, path=None, who="", go_on=lambda: None):
        self.hands, self.know, self.say, self.path, self.who = _Asking(self, hands), know, say, path or FILE, who
        self.go_on = go_on                                                  # 看一眼、点一下以前都问它：用户叫停了就抛出来
        self.now, self.sure, self.pets = [None] * 3, {}, [None] * 3         # 三位各是谁；总览上名字被挡住、在角色页里认清的；三位各带着谁（不管她是谁认没认出来）
        self.plates = None                                                  # 选奇波那一页（没摊开时）看得到几块「Lv.」：只有她自己一块的，是没带奇波
        self.notes = []                                                     # 换回去的时候要告诉用户的
        self.inside, self.hits = None, {}                                   # 现在开着的是第几位的哪一页；每一位上回点哪里点开的

    # ---- 眼睛 ----
    def _frame(self):
        return self.hands.picture()

    def _page(self):
        return page(self._frame(), self.hands.boxes)

    def _until(self, want, what, most=WAIT_S):
        """等到了 want 里的哪一页。等不到就抛 Astray。"""
        until = self.hands.now() + most
        while True:
            self.hands.sleep(.35)
            seen = self._page()
            if seen in want:
                return seen
            if self.hands.now() > until:
                raise Astray(f"{what}以后没到「{'、'.join(want)}」，停在「{seen or '别的画面'}」")

    def team(self, tries=8):
        """编队里三位各是谁、带着谁。连着两眼一样才算。她和奇波的名牌会叠在一起（12-29 实机的 3 号位），盖住了的那一位是 None，在角色页里认清过的照那时候的。"""
        last = None
        for _ in range(tries):
            rows = read.read_team(self._frame(), self.hands.boxes, self.know)["members"]
            pets = [one["kibo"] and {"name": one["kibo"].get("prefix", "") + one["kibo"]["name"], "level": one["kibo"]["level"]} for one in rows]
            now = [one["hero"] and {"id": int(one["hero"]["id"]), "name": one["hero"]["name"], "level": one["hero"]["level"], "kibo": pet} for one, pet in zip(rows, pets)]
            told = [(one and one["id"], pet and pet["name"]) for one, pet in zip(now, pets)]
            if len(now) == 3 and told == last and (any(now) or self.sure):
                self.pets = pets
                return [one or (k in self.sure and {**self.sure[k], "kibo": pets[k]} or None) for k, one in enumerate(now)]
            last = told
            self.hands.sleep(.3)
        raise Astray("编队里是谁没看清")

    def squad(self):
        """现在用的是哪一小队。连着两眼一样才算：认错一个字，就会把换过的当成另一队原来的。"""
        last = None
        for _ in range(6):
            img = read._open(self._frame())
            now = "" if img is None else read._text(img, self.hands.boxes, SQUAD)
            if now and now == last:
                return now
            last = now
            self.hands.sleep(.25)
        raise Astray("现在用的是哪一小队没看清")

    # ---- 几队里挑一队 ----
    def _listed(self, frame=None):
        img = read._open(self._frame() if frame is None else frame)
        return img is not None and "预设" in read._text(img, self.hands.boxes, LISTED)

    def _show_squad(self, row):
        """把第 row 队（从 0 数）摆出来看。只是看，没点「启用编队」就还是原来那一队在用。"""
        for _ in range(TRIES):
            if self._listed():
                break
            self._tap(LIST, "预设编队", lambda frame: page(frame, self.hands.boxes) == "总览")
            self.hands.sleep(1.)
        else:
            raise Astray("编好的几队没摊开")
        self._tap((ROW_X, ROWS[row]), f"第 {row + 1} 队", self._listed)
        self.hands.sleep(1.)
        for _ in range(TRIES):                      # 点了别的一队自己收起来；点的就是正摆着的这一队，要点旁边才收
            if not self._listed():
                return
            self._tap(BLANK, "收起来", self._listed)
            self.hands.sleep(.8)
        raise Astray("编好的几队没收起来")

    def _using(self):
        """摆着的这一队是不是正在用的：右下角只有「快速编队」的是，旁边还有「启用编队」的不是。看不清是 None。"""
        for _ in range(6):
            img = read._open(self._frame())
            if img is not None:
                if "启用" in read._text(img, self.hands.boxes, ENABLE):
                    return False
                if "快速编队" in read._text(img, self.hands.boxes, QUICK):
                    return True
            self.hands.sleep(.35)
        return None

    def _use(self, row, name):
        """启用第 row 队，亲眼看到用上了才算。那一行现在叫的不是 name 的，不点。"""
        self._show_squad(row)
        if (now := self.squad()) != name:
            raise Astray(f"第 {row + 1} 队现在叫「{now}」，不是「{name}」")
        for _ in range(TRIES):
            if self._using() is True:
                self.sure = {}                      # 名牌挡住的那位是谁，是在上一队里看清的：不能带到这一队来
                return
            self._tap(((ENABLE[0] + ENABLE[2]) / 2, 981), "启用编队", lambda frame: "启用" in read._text(read._open(frame), self.hands.boxes, ENABLE))
            self.hands.sleep(1.2)
        raise Astray(f"「{name}」没启用成")

    def _everyone(self):
        """摆着的这一队三位是谁。名牌叠在一起认不出来的，点进她那一页看清；有空位子的不看了，返回 None：没编满的不用。"""
        try:
            self.now = self.team(4)
        except Astray:                              # 空着的一队，谁都没有
            return None
        img = read._open(self._frame())
        if img is None or any("No" in read._text(img, self.hands.boxes, EMPTY[k]) for k in range(3) if self.now[k] is None):
            return None
        if not all(self.now):
            try:
                self.heroes()
            except Astray as error:                 # 她那一页点不开：这一队不算，别耽误别的
                logger.info("%s", error)
                self._back("总览")
                return None
        return [one or dict(id=0, name="", level=None, kibo=None) for one in self.now]          # 主角、新出的角色名单里没有：看不出练度，当她不能打

    def _squads(self, now):
        """编好的几队：[(第几行, 小队名, 三位)]，正在用的那一队在最前面，没编满、看不清的那几队三位是 None。只是看，看完停在正在用的那一队上。
        正在用的是哪一行没认准，或者有两队同名，说不清以后换回哪一队：返回空的，不换小队。"""
        found, mine, sure = [], None, self.sure
        try:
            for row in range(len(ROWS)):
                self.sure, name, team = {}, "", None
                self.say(f"看看编好的第 {row + 1} 队")
                try:
                    self._show_squad(row)
                    using, name = self._using(), self.squad()
                    if using and name == now:
                        mine = row
                    team = self._everyone()
                except Astray as error:             # 有一队看不清的（名字起得怪、摆不出来），这一队不算，别的照看
                    logger.info("第 %d 队：%s", row + 1, error)
                    self._back("总览")
                found.append((row, name, team))
        finally:
            self.sure = sure
        if mine is None:
            self._quit()
            self._open()
        else:
            self._show_squad(mine)
        self.now = self.team()
        if self.squad() != now or self._using() is not True:
            raise Astray("看完几队以后没回到原来那一队")
        names = [name for _, name, _ in found if name]
        if mine is None or len(set(names)) != len(names):
            logger.info("用着的是哪一行没认准，或者有两队同名，不换小队：%s", names)
            return []
        return sorted(found, key=lambda one: one[0] != mine)

    def _quit(self):
        """从总览退出去。摆着的不是在用的那一队，游戏要问一句「尚未启用，直接退出吗」：点「确认」，还是原来那一队在用。"""
        asked = lambda frame: "尚未启用" in read._text(read._open(frame), self.hands.boxes, UNUSED)
        self.hands.key("esc")
        for _ in range(TRIES):
            self.hands.sleep(1.2)
            if self._page() == "总览":
                self.hands.key("esc")
            elif asked(self._frame()):
                self._tap(YES, "确认", asked)
            else:
                return
        raise Astray("没退出编队")

    # ---- 手 ----
    def _open(self):
        """打开编队，停在总览。本来就停在里头哪一页的，退出来。"""
        work.go(self.hands, "team")
        self._until(("总览", "角色", "奇波", "角色摊开", "奇波摊开"), "打开编队")
        self._back("总览")

    def _tap(self, at, what, still=None):
        """点一下。still(画面) 是点之前的最后一眼，说不是要点的那张就不点，返回点出去没有。"""
        return self.hands.spot(at[0] / 1920, at[1] / 1080, what, still) is not False

    def _back(self, to):
        """按 Esc 退到 to 这一页。只在编队里面退，退到总览为止；认不出是哪一页的先等，不按：多半是正在换画面，按多了会退出编队。"""
        self.inside, until = None, self.hands.now() + 12.
        while (seen := self._page()) != to:
            if self.hands.now() > until:
                raise Astray(f"没退回「{to}」，停在「{seen or '别的画面'}」")
            if seen and seen != "总览":
                self.hands.key("esc")
            self.hands.sleep(1.1)

    def _label(self, slot, kind):
        """总览上第 slot 位的角色、奇波的名牌在哪（像素）。叠住了没认出来是 None。"""
        left, right = read.PLACES[slot]
        wanted = (self.now[slot] or {}).get("name") if kind == HERO else (self.pets[slot] or {}).get("name")
        last = None
        for _ in range(6):                          # 刚退回来镜头还在移，名牌跟着跑：连着两眼在同一处才算
            now = None
            for text, x, y, half in read._words(read._open(self._frame()), self.hands.boxes, (left, 150, right, 520), 2) if wanted else ():
                name = re.sub(r"^[Ll][Vv]\.?\d{1,3}", "", text)
                if name != text:
                    x += half - 9.6 * len(name)
                if alike(name, wanted) or kind == KIBO and alike(bare(name), bare(wanted)):
                    now = x, y
                    break
            if now and last and max(abs(now[0] - last[0]), abs(now[1] - last[1])) < 12:
                return now
            last = now
            self.hands.sleep(.25)
        return now

    def _enter(self, slot, kind, start=0):
        """从总览点第 slot 位的角色或者奇波，进到选她、选它的那一页，摊开。点偏了退回来换个地方再点。start 是从第几个地方试起。返回是在第几个地方点开的。"""
        if not start and self.inside == (slot, kind) and self._page() == f"{kind}摊开":
            return start                            # 刚看完她带的是哪一只，接着就要换：不用退出去再点进来
        ways = ((190, 0), (130, 0), (260, 0), (190, -40), (190, 40))        # 大的一只占半个屏幕，小的站在地上才到膝盖：名牌底下换着高低点
        self.plates = None
        for turn in range(start, start + len(ways)):
            self._back("总览")
            down, aside = ways[turn % len(ways)]
            at = self._label(slot, kind) if turn - start < 4 else None
            x, y = (at[0] + aside, at[1] + down + 60 * (kind == HERO)) if at else (STAND[kind][slot][0] + aside, STAND[kind][slot][1] + down - 190)
            if at is None and turn == start and (slot, kind) in self.hits:          # 名牌叫翅膀挡住了的（12-29 实机的森彩灵蝶）：先点上回点开的那里
                x, y = self.hits[slot, kind]
            self._tap((x, min(900, y)), f"第 {slot + 1} 位的{kind}")
            try:
                seen = self._until(("角色", "奇波", "角色摊开", "奇波摊开"), f"点第 {slot + 1} 位的{kind}", 2.5)
            except Astray:
                continue                            # 点空了，还在总览
            if not seen.startswith(kind) or kind == KIBO and not self._whose(slot):
                continue
            if seen == kind:
                self._spread(kind)
            self.inside, self.hits[slot, kind] = (slot, kind), (x, y)
            return turn
        raise Astray(f"点不开第 {slot + 1} 位的{kind}")

    def _spread(self, kind):
        """摊开成三排。那个箭头在总览上正好压着「快速编队」：点之前再看一眼，认准了还是选她、选它的这一页才点。"""
        for _ in range(TRIES):
            if self._tap(SPREAD[kind], "摊开", lambda frame: page(frame, self.hands.boxes) == kind):
                self._until((f"{kind}摊开",), "摊开")
                return
            self.hands.sleep(.4)
        raise Astray("要摊开的时候画面换了")

    def _whose(self, slot):
        """选奇波的这一页是不是她的：右上角写着几号位，没读到就看她的名字。都没读到的不算。"""
        img = read._open(self._frame())
        words = read._words(img, self.hands.boxes, (380, 60, 1500, 700), 2)
        self.plates = sum(bool(re.search(r"[Ll][Vv]", text)) for text, *_ in words)
        if place := re.search(r"[123]$", read._text(img, self.hands.boxes, PLACE, 1)):
            return int(place[0]) == slot + 1
        return bool(self.now[slot]) and any(alike(re.sub(r"^[Ll][Vv]\.?\d{1,3}", "", text), self.now[slot]["name"]) for text, *_ in words)

    def _show(self, kind, names):
        """要名字还是要等级。开关开着、写的却还是等级的（游戏自己偶尔这样），再拨两下。返回这一页的格子。"""
        for _ in range(4):
            got = cells(self._frame(), self.hands.boxes, kind)
            named = sum(bool(cell["name"]) for cell in got.values())
            if got and (named * 2 > len(got)) == names:
                return got
            self._tap(NAMES[kind], "显示名字")
            self.hands.sleep(.8)
        raise Astray("名字、等级没显示出来")

    def _both(self, kind):
        """这一页的名字和等级都要：(写着名字的格子, 写着等级的格子)。看完停在显示等级的样子。"""
        return self._show(kind, True), self._show(kind, False)

    def _pick(self, kind, spot, cell, what):
        """点这一格。点之前的最后一眼里，这一格写的名字（等级）、亮没亮、有没有人带着、忙不忙，都得和 cell 一样。"""
        x, y = (XS[spot[1]], YS[spot[0]]) if kind == KIBO else (HXS[spot[1]], HYS[spot[0]])

        def still(frame):
            seen = cells(frame, self.hands.boxes, kind, (spot[0],)).get(tuple(spot))
            plain = lambda one: one and {key: value for key, value in one.items() if key != "face"}          # 气泡是一小块图，不能直接比
            if plain(seen) != plain(cell) or cell.get("face") is not None and not same_face(seen.get("face"), cell["face"]):
                return False
            try:                                    # 认字要一两秒：这中间叫停的、收回同意的，这一下也不点。照实的缘故下一步会抛出来
                self.go_on()
            except work.Halted:
                return False
            return True
        for _ in range(TRIES):
            if self._tap((x, y - 40), what, still):
                self.hands.sleep(1.2)
                self.hands.aside()
                self.hands.sleep(.5)
                return
            self.hands.sleep(.4)
        raise Astray(f"要点「{what}」的时候画面换了，没有点")

    def _sift(self, wanted):
        """筛出所有小屋里带这几样属性的。wanted 是空的就清掉筛选。"""
        self._tap(SIFT, "筛选")
        self._until(("筛选",), "点筛选")
        self._tap(RESET, "重置筛选")
        self.hands.sleep(.6)
        if wanted:
            self._tap(ALL, "所有小屋")
            self.hands.sleep(.4)
            for _ in range(2):
                self.hands.pull((.5, .68), (.5, .36), "往下翻")
                self.hands.sleep(.8)
            for word in wanted:
                img = read._open(self._frame())
                at = next(((x, y) for text, x, y, _ in read._words(img, self.hands.boxes, (440, 380, 1480, 780), 1.5) if text.endswith(word)), None)
                if at is None:
                    self.hands.key("esc")
                    raise Astray(f"筛选里没看到「{word}」")
                self._tap((at[0] + 60, at[1]), word)
                self.hands.sleep(.4)
        self._tap(SURE, "确认")
        if self._until(("奇波", "奇波摊开"), "确认筛选") == "奇波":
            self._spread(KIBO)

    def _title(self):
        """现在是哪一间：(号码, 名字)。小屋能改名，也可能好几间一个名字，号码不会；号码没认准的是 None。"""
        img = read._open(self._frame())
        if img is None:
            return None, ""
        seen = [int(text) for scale in (1, 2, 3) if re.fullmatch(r"\d{2}", text := read._text(img, self.hands.boxes, INDEX, scale))]          # 总是两位；放大多少读得出来，每一间不一样
        return seen[0] if len(set(seen)) == 1 else None, read._text(img, self.hands.boxes, CAPTION)

    # ---- 角色 ----
    def _cards(self, slot):
        """打开第 slot 位的选角色页，要写着名字的格子。亮着的那张得正好是她；名牌被挡住、还不知道是谁的，得是没站在别的位子上的一位。"""
        start = 0
        for _ in range(TRIES):
            start = self._enter(slot, HERO, start) + 1
            got = self._show(HERO, True)
            lit = [cell["name"] for cell in got.values() if cell["lit"]]
            others = [one["name"] for k, one in enumerate(self.now) if one and k != slot]
            if len(lit) == 1 and (alike(lit[0], self.now[slot]["name"]) if self.now[slot] else not any(alike(lit[0], name) for name in others)):
                return got, lit[0]
        raise Astray(f"点开的不是第 {slot + 1} 位")

    def heroes(self):
        """有的角色都是几级：{名字: 几级}。只看头一页，按等级排的。总览上名字被挡住的那几位，从她那里点进来，亮着的那张就是她，顺便记下来。"""
        hidden, seen = [k for k in range(3) if not self.now[k]], {}
        for slot in hidden or [0]:
            try:
                got, lit = self._cards(slot)
            except Astray as error:                 # 那个位子空着
                logger.info("%s", error)
                self._back("总览")
                continue
            levels = {spot: cell["level"] for spot, cell in self._show(HERO, False).items()}
            seen.update({cell["name"]: levels.get(spot) for spot, cell in got.items() if cell["name"]})
            if slot in hidden and (id := self._id(lit)) is not None:          # 主角的名字是自己起的，名单里没有，还是当不认识
                self.sure[slot] = {"id": id, "name": lit, "level": seen[lit]}
                self.now[slot] = {**self.sure[slot], "kibo": self.pets[slot]}
        self._back("总览")
        if not seen:
            raise Astray("有哪些角色没看清")
        return seen

    def seat(self, slot, name):
        """把 name 换到第 slot 位。"""
        got, _ = self._cards(slot)
        spots = [spot for spot, cell in got.items() if alike(cell["name"], name)]
        if len(spots) != 1:
            raise Astray(f"没找到「{name}」")
        self._pick(HERO, spots[0], got[spots[0]], name)
        lit = [cell["name"] for cell in self._show(HERO, True).values() if cell["lit"]]
        level = next((cell["level"] for cell in self._show(HERO, False).values() if cell["lit"]), None)
        self._back("总览")
        if len(lit) != 1 or not alike(lit[0], name):
            raise Astray(f"换上去的不是「{name}」")
        self.sure.pop(slot, None)
        if (id := self._id(name)) is not None:
            self.sure[slot] = {"id": id, "name": name, "level": level}
        self.now = self.team()
        if self.now[slot] is None and slot not in self.sure:        # 主角的名字是玩家自己起的，名单里没有，总览上认不出是谁：选角色那页亮着的就是她，这样就算（2026-12-31 实机）
            return
        if not self.now[slot] or not alike(self.now[slot]["name"], name):
            raise Astray(f"换上去的不是「{name}」")

    # ---- 奇波 ----
    def where(self, slot):
        """她现在带的那只住在哪间第几格、叫什么、几级：换回来的时候照这个找，一只都不会错。写名字、写等级两眼里亮着的得是同一格。
        真的一只都没带的，name 是空串：总览上没有它的名牌，进来只有她自己一块牌子，哪一格都不亮，三样都对才算。"""
        self._enter(slot, KIBO)
        none = 0
        for _ in range(TRIES):
            number, title = self._title()
            named, levels = self._both(KIBO)
            lit, same = ([spot for spot, cell in got.items() if cell["lit"]] for got in (named, levels))
            if len(lit) == 1 and lit == same and title and named[lit[0]]["name"] and levels[lit[0]]["level"]:
                return dict(number=number, house=title, spot=list(lit[0]), name=named[lit[0]]["name"], level=levels[lit[0]]["level"], busy=named[lit[0]]["busy"])
            none += not lit and not same
            self.hands.sleep(.6)
        if none == TRIES and self.pets[slot] is None and self.plates == 1:
            return dict(number=None, house="", spot=[], name="", level=None, busy=False)
        raise Astray("她现在带的是哪一只没认准")

    def lend(self, slot):
        """给第 slot 位带上一只没人用的星云伊欧，等级最高的那只（筛完就是从高到低排的）。返回带上了没有：仓库里没有、都有人带着的是 False。点完亮着的得是它才算。"""
        self._enter(slot, KIBO)
        try:
            self._sift(ELEMENTS)
            last = None
            for _ in range(PAGES):
                got = self._show(KIBO, True)
                free = [spot for spot, cell in sorted(got.items()) if is_nebula(cell["name"]) and not (cell["busy"] or cell["used"] or cell["lit"])]
                if free:
                    self._pick(KIBO, free[0], got[free[0]], NEBULA)
                    if not any(cell["lit"] and is_nebula(cell["name"]) for cell in self._show(KIBO, True).values()):
                        raise Astray("星云伊欧没带上")
                    self._show(KIBO, False)
                    return True
                if (names := [cell["name"] for _, cell in sorted(got.items())]) == last:          # 翻不动了，是最后一页
                    return False
                last = names
                self._tap(NEXT, "下一页")
                self.hands.sleep(.9)
            return False
        finally:
            self._clear()

    def _clear(self):
        """筛选清掉：不清，用户下次自己打开还是筛过的。"""
        try:
            self._sift(())
        except Astray as error:
            logger.info("筛选没清掉：%s", error)

    def _turn(self, was):
        """翻到 was 那一间：名字得一样，两边都认出了号码的，号码也得一样。知道号码就知道该往哪边翻，不知道的先往后翻到头，再往前。"""
        there = lambda here: here[1] == was["house"] and (None in (here[0], was["number"]) or here[0] == was["number"])
        here, ways = self._title(), [NEXT, PREVIOUS]
        if None not in (here[0], was["number"]) and was["number"] < here[0]:
            ways.reverse()
        for way in ways:
            for _ in range(HOUSES):
                if there(here):
                    return
                self._tap(way, "翻一间")
                self.hands.sleep(.8)
                before, here = here, self._title()
                if here == before:                  # 到头了
                    break
        raise Astray(f"没翻到「{was['house']}」")

    def give_back(self, slot, was):
        """把 was 那只还给第 slot 位。她现在带的得是星云伊欧：已经换成别的，是他自己换的，不动。
        翻到它住的那一间，名字、等级都对得上才点；不在原来那一格的，那一间里只有一只对得上才算它挪了地方。原来一只都没带的，把亮着的星云伊欧点一下，就卸下来了。"""
        self._enter(slot, KIBO)
        now = self._show(KIBO, True)
        lit = [spot for spot, cell in now.items() if cell["lit"]]
        if len(lit) != 1:
            if not lit and not was["name"] and self.plates == 1:
                return                              # 已经是空的
            raise Astray("她现在带的是哪一只没认准")
        if not is_nebula(now[lit[0]]["name"]):
            return
        if not was["name"]:
            self._pick(KIBO, lit[0], now[lit[0]], "卸下星云伊欧")
            for seen in self._both(KIBO):           # 它那一格还认得出来、不亮了，别的也没有亮着的：两样字各看一遍，漏认一格不能当成卸下来了
                if seen.get(lit[0], {"lit": True})["lit"] or any(cell["lit"] for cell in seen.values()):
                    raise Astray("星云伊欧没卸下来")
            return
        self._turn(was)
        named, levels = self._both(KIBO)
        fits = lambda spot, same: levels.get(spot, {}).get("level") == was["level"] and same(named.get(spot, {}).get("name"), was["name"])
        spot = tuple(was["spot"])
        if not fits(spot, alike):
            moved = [one for one in named if fits(one, str.__eq__)]
            if len(moved) != 1:
                raise Astray(f"「{was['house']}」里没找到原来的「{was['name']}」")
            spot = moved[0]
        # 小气泡画的是她自己：她在别的小队里也带着它，不算别人带着（12-30 玩家的璐璐卡和黑白无安，一直说没换回去）
        others = named[spot]["used"] and not same_face(named[spot].get("face"), now[lit[0]].get("face"))
        if others or named[spot]["busy"] and not was.get("busy"):
            raise Astray(f"原来的「{was['name']}」现在别人带着，或者在家园干活")
        self._pick(KIBO, spot, levels[spot], was["name"])
        if not self._show(KIBO, False).get(spot, {}).get("lit"):
            raise Astray(f"「{was['name']}」没换回去")

    # ---- 记账 ----
    def _load(self):
        """还没还清的账，没有是 None。打不开、写坏了的不能当成没有：那样会把换过的记成原来的。一直拦着，到他把开关关掉再打开（forget）。"""
        try:
            return _read(self.path.read_text("utf-8"))
        except FileNotFoundError:
            return None
        except OSError as error:
            raise Astray("记着编队原来什么样的那份打不开") from error
        except ValueError as error:
            raise Astray(f"记着编队原来什么样的那份写坏了。看看现在的队伍对不对，{AGAIN}") from error

    def _keep(self, kept):
        _write(self.path, json.dumps(kept, ensure_ascii=False, indent=1))          # 落到盘上才返回：断电也只会是旧的或者新的

    def _drop(self):
        self.path.unlink(missing_ok=True)

    def owed(self):
        """还欠着没换回去的：(原来谁带着谁, 记着的那份)，没有是 ("", None)。只看账，不动手；别的号的不算。"""
        kept = self._load()
        if kept is None or self.who and kept["who"] and kept["who"] != self.who:
            return "", None
        home, moved = kept["home"], kept["pets"] or kept["hero"]
        return (f"用的是「{home['squad']}」" + (f"，「{kept['squad']}」里" if moved else "") if home else "") + ("" if home and not moved else "、".join(f"{one['name']}带着{(one['kibo'] or {}).get('name') or '一只没认出来的奇波'}" if one["kibo"] or one["name"] != "没认出来" else "一位没认出来的角色" for one in kept["team"] if one)), kept

    # ---- 整套 ----
    def dress(self, owned, facts, far, bench=True, fixed=None, squads=False):
        """开跑前换好。返回 {"slot": 几号位上（1 到 3）, "changed": 换了什么一条一句, "team": 换好以后三位是谁, "nebula": 她带着的是不是星云伊欧}。人已经站在大世界的地上。
        fixed：他点名要几号位上（从 0 数），人就不换了，只给她带奇波。上回的账还没还清的，先还清再换；还不清就不换。
        squads：编好的几队里有明显更合适的，先换用那一队。"""
        self._open()
        self.now = self.team()
        squad, changed, others, mark, home = self.squad(), [], [], lambda one: score(one, owned, facts), None
        if (kept := self._load()) is not None:
            self._settle(kept, squad)
            self.now, squad = self.team(), self.squad()
        if fixed is None and bench or not (all(self.now) if fixed is None else self.now[fixed]):
            seen = self.heroes()
            if bench:
                others = [{"id": id, "name": name, "level": level, "kibo": None} for name, level in seen.items() if (id := self._id(name)) is not None]
        if squads and fixed is None and (rows := self._squads(squad)) and (better := best_squad([team for *_, team in rows], others, far, mark)):
            row, name, team = rows[better]
            home = {"row": rows[0][0], "squad": squad, "to": row}
            self._note({"at": time.time(), "who": self.who, "squad": name, "team": team, "pets": [], "hero": None, "after": [], "fails": 0, "home": home})
            self.say(f"换用「{name}」")
            self._use(row, name)
            changed.append(f"换用「{name}」这一队")
            self.sure = {k: {part: one[part] for part in ("id", "name", "level")} for k, one in enumerate(team) if one["id"]}          # 刚才在这一队里看清的
            self.now, squad = self.team(), name
        others = [one for one in others if one["id"] not in {mine["id"] for mine in self.now if mine}]
        best, outside = choose(self.now, others, far, mark) if fixed is None else (self.now[fixed], False)
        if best is None:
            raise Astray("队里几位是谁、几级没看清")
        before = {"at": time.time(), "who": self.who, "squad": squad, "team": [one or {"name": "没认出来", "kibo": pet} for one, pet in zip(self.now, self.pets)],
                  "pets": [], "hero": None, "after": [], "fails": 0, "home": home}
        if outside:
            slot = min((k for k in range(3) if self.now[k]), key=lambda k: (mark(self.now[k]), is_nebula((self.now[k]["kibo"] or {}).get("name")), -k))
            out = self.now[slot]["name"]
            self._note(before, hero={"slot": slot, "out": out, "in": best["name"]})
            self.say(f"换上「{best['name']}」")
            self.seat(slot, best["name"])
            self._note(before)
            changed.append(f"「{best['name']}」替「{out}」上场")
        slot = next(k for k in range(3) if self.now[k] and self.now[k]["id"] == best["id"])
        if not (nebula := is_nebula((self.now[slot]["kibo"] or {}).get("name"))):
            was = self.where(slot)
            if not (nebula := is_nebula(was["name"])):          # 总览上它的名牌被挡住了，其实带着的就是
                self._note(before, pets=[{"hero": best["name"], **was}])
                self.say("带上星云伊欧")
                nebula = worn = bool(self.lend(slot))
                self._back("总览")
                self.now = self.team()
                if worn:
                    self._note(before)
                    changed.append(f"「{best['name']}」带上星云伊欧，原来" + (f"是「{was['name']}」" if was["name"] else "没带奇波"))
                else:
                    changed.append("仓库里没有闲着的星云伊欧，照原来带的打")
                    self._note(before, pets=[])
        self._back("总览")
        if not self.now[slot] or self.now[slot]["id"] != best["id"]:
            raise Astray(f"「{best['name']}」在几号位没看清")
        return {"slot": slot + 1, "changed": changed, "team": self.now, "nebula": nebula}

    def _note(self, kept, **more):
        """记一笔。什么都没换的不留账。after 是换到这一步，三位各是谁：小队改过名的照它认。"""
        kept.update(more, after=[one and one["name"] for one in self.now])
        if kept["hero"] or kept["pets"] or kept["home"]:
            self._keep(kept)
        else:
            self._drop()

    def undress(self):
        """换回开跑前的样子。返回说给用户听的一句，没什么要换的是空串。换不回去的抛 Astray，账还留着。"""
        if (kept := self.owed()[1]) is None:
            return ""
        self.say("把编队换回原来的样子")
        self._open()
        self.now = self.team()
        self._settle(kept, self.squad())
        return "编队换回去了，还差一样：" + "；".join(self.notes) if self.notes else "编队已经换回开跑前的样子"

    def _settle(self, kept, squad):
        """照账一样一样还，亲眼看到还好一样销一样。她那只还不了的，她也先不换下去：换下去就再也还不了了。
        FAILS 回都没还清的不再动手，账留着，也不再换新的，等他自己弄好、把开关关掉再打开；这中间他要是已经弄好了，看得出来的自己销。"""
        names = [one and one["name"] for one in self.now]
        if kept["who"] and kept["who"] != self.who:
            raise Astray("上回换过编队的是另一个号" if self.who else "现在是哪个号还没认出来")
        same, home, went = squad == kept["squad"], kept.get("home"), False
        if home and not same and not (all(names) and names == kept.get("after")):
            if not (kept["pets"] or kept["hero"]):  # 他自己换了一队用，换过的那一队里也没有要还的：听他的
                return self._drop()
            if squad == home["squad"] and kept["fails"] < FAILS:          # 他自己换回来了，那一队里还欠着：过去还清，再回来
                try:
                    self._use(home["to"], kept["squad"])
                except Astray:
                    self._keep({**kept, "fails": kept["fails"] + 1})
                    raise
                self.now, same, went = self.team(), True, True
                names = [one and one["name"] for one in self.now]
        if not same and not (all(names) and names == kept.get("after")):          # 小队改了名的，三位还是换完那时候的三位
            raise Astray(f"现在用的不是「{kept['squad']}」，那一队还没换回去")
        if not all(self.now):
            self.heroes()
        why, tired = [], kept.get("fails", 0) >= FAILS
        for pet in list(kept["pets"]):
            if tired and any(one and alike(one["name"], pet["hero"]) and not (worn and not is_nebula(worn["name"])) for one, worn in zip(self.now, self.pets)):
                why.append(f"「{pet['hero']}」原来的奇波没换回去")
                continue
            try:
                self._return(pet)
            except Astray as error:
                why.append(str(error))
                self._back("总览")
                self.now = self.team()
            else:
                kept["pets"].remove(pet)
                self._keep(kept)
        if (hero := kept.get("hero")) and not any(alike(pet["hero"], hero["in"]) for pet in kept["pets"]):
            try:
                at = self.now[hero["slot"]]
                if at is None:
                    raise Astray(f"第 {hero['slot'] + 1} 位是谁没认出来")
                if alike(at["name"], hero["in"]):   # 是别人的，是他自己换过了，不动
                    if tired or not same:           # 小队对不上名字的，奇波跟着她走、在哪一队都一样能还；换人要动这一队，不动
                        raise Astray(f"「{hero['out']}」没换回来")
                    self.seat(hero["slot"], hero["out"])
                kept["hero"] = None
                self._keep(kept)                    # 后面还要换回原来那一队，要点好几下：断在那里的，下回不能再当她还没换回来
            except Astray as error:
                why.append(str(error))
                self._back("总览")
        if home and (went or not why):              # 是我们过去还的，还没还清也得回来
            try:
                self._use(home["row"], home["squad"])
            except Astray as error:
                why.append(str(error))
                self._back("总览")
        if not why:
            return self._drop()
        if same and not tired:                      # 用着别的小队还不了的，不算试过：等他切回来
            kept["fails"] = kept.get("fails", 0) + 1
            self._keep(kept)
        if kept["fails"] >= FAILS:
            why.append(f"试了几回都不成，不再试了，也先不替你换编队。{AGAIN}")
        raise Astray("；".join(why))

    def _return(self, pet):
        """一只还回去，回到总览。她不在队里的，还不了，跟用户说一声就算了：等着也等不来。"""
        slot = next((k for k in range(3) if self.now[k] and alike(self.now[k]["name"], pet["hero"])), None)
        if slot is None:
            if not all(self.now):
                raise Astray("队里几位是谁没看清")
            self.notes.append(f"「{pet['hero']}」不在队里了，她原来" + (f"带的是「{pet['name']}」" if pet["name"] else "没带奇波") + "，请自己换一下")
            return
        if self.pets[slot] is None or is_nebula(self.pets[slot]["name"]):          # 他自己换过了的不动。名牌被挡住的，进去看亮着的是哪只
            self.give_back(slot, pet)
            self._back("总览")
            self.now = self.team()

    def leave(self):
        """不管停在编队里头哪一页，退回总览。后面 work.go 关掉它：它以为编队只有一层，里头的要按三回 Esc，它会当成没反应。不在编队里的什么都不做。"""
        if self._page():
            self._back("总览")
            if self._using() is False:              # 看别的队看到一半停的：不退干净，关编队的时候游戏要问一句，谁都不会答
                self._quit()

    def _id(self, name):
        if self.know.data is None:
            return None
        if (id := read._hero(self.know, name)) is not None:
            return int(id)
        near = [key for key, row in self.know.data.part(KINDS["hero"][0]).items() if alike(row.get("name"), name)]
        return int(near[0]) if len(near) == 1 else None
