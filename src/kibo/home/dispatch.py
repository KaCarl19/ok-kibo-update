"""照清单把奇波换到岗位上：认派驻页，一处一处说下一步点哪里，记下换到哪了。只看画面、只说下一步，这里不按键、不点。

用法：offer(方案, 家园) 列清单给用户看；他点了头，在界面线程里 agree(清单) 换一张只能用一次的凭证；作业拿 redeem(凭证) 换回清单，
照 Walk(清单, 认字).steps() 做：每次给出一个 Step，做完把新的一眼送回来。以后想换回去，undo() 给出倒着来的清单。
真的会改家园的只有派驻页上的「精确派驻」，全文件只有 Walk._press() 说得出 PUT 这一步：先落盘，点之前重新取一眼从头核一遍，每座最多一次。
点完看不清成没成就停下说明，绝不补点。「取消精确派驻」「收取」「开始生产」、提示框上的「确认」一下都不点。
位置都按 1920×1080 写，是在真图上量的。约定、哪些核对过，见 docs/spec/home.md「动手」。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
from secrets import token_hex
import threading
import time

import cv2
import numpy as np

from src.kibo import account
from src.kibo.records import BEIJING

from . import read
from .assign import MAKING
from .model import score_of
from .read import DETAIL, HOME, HUB, LABOR, LIST

logger = logging.getLogger(__name__)
FIRST = "first_r2", "家园派驻"            # 第一次用要点头，记在 consent 里的编号
MOVES = Path(__file__).resolve().parents[3] / "user_data" / "home" / "moves.json"        # home 这个文件夹跟着游戏号走
STATION, ASKING = "派驻页", "提示框"       # 比 read 里的五屏多认的两屏
HERE = "当前放置"
PUT, CANCEL = "派", "撤"                  # 派驻页底下的按钮：黄的「精确派驻」、黑的「取消精确派驻」。前一个也是会改家园的那一步的名字
IN_HUB = "中枢"                           # 现状里的编号，中枢里的那几只都这样开头（read.merge）

# 派驻页左边的格子，和手册同一套小图，量法见 read.HAND
SIDE = read._Side(367.5, 364.9, 138.3, 146.7, 5, 231, 917, .384, 1.92, (29, -68.5), (13, -10, 50, 14))
YELLOW = .625, .8204        # 黄按钮上点这里。派驻页要是刚好自己关了，底下三种详情页的这一处都没有按钮：点正中会点到「收取」或「开始生产」
NO = .5005, .613            # 提示框上的「取消」
DRAG = dict(at=(.2427, .74), to=(.2427, .47))           # 两列中间的空隙，往上拖两行
# 每一屏只许点这一块，出去了就停。「一键收取」「收取」「开始生产」「完成孵化」、排着的队、「取消精确派驻」、「确认」都在外面
ZONES = {HUB: (.08, .6, .16, .74), LIST: (.15, .15, .73, .74), DETAIL: (.06, .2, .3, .46), STATION: (.18, .2, .52, .78), ASKING: (.47, .59, .53, .64)}
# 小锤子盖在奇波右上角：离奇波正中多少像素、那里是什么颜色。铁头三种灰，再加木柄。真图上全对得上；两千多帧奇波自己最像的 0.6
HAMMER = np.array([(38, -19, 119, 119, 122), (40, -19, 125, 123, 126), (38, -17, 138, 133, 134), (40, -17, 136, 134, 133), (41, -18, 131, 131, 132),
                   (34, -14, 70, 68, 77), (35, -13, 71, 65, 73), (36, -14, 75, 70, 77), (34, -12, 72, 67, 75), (38, -12, 28, 26, 38),
                   (39, -12, 31, 28, 42), (36, -10, 29, 26, 40), (41, -8, 64, 71, 86), (43, -6, 74, 80, 102), (41, -7, 91, 102, 114)])
# 点了「精确派驻」会弹的几种框，原文取自客户端文字表，只认要紧的几个字，旁边错一个字也不碍事。都点「取消」：答应了，别处就空出来，或者他的编队、坐骑就少一只
ASKS = (("设备中工作", "它这会儿正在别的建筑里干活，游戏问要不要调过来，软件点了「取消」"),
        ("轮盘", "它在坐骑轮盘里，派了会从轮盘里拿掉，软件点了「取消」"),
        ("装备中", "它在编队里，软件点了「取消」"), ("中枢已满", "家园中枢满了，软件点了「取消」"))
LOST = "中枢里还有一只和它一模一样的，不知道在哪干活，怕认错了把那边拽空，要你自己来。"
REFUSED = (("无法选择替换", "它那边排着的东西要它才能做，游戏不让换"),)
STUCK = "游戏画面停住了，没有再动。请看一眼游戏，再试一次。"
LEAST = 1060                # 画面至少多高：1080 的留一点余地。再小，派驻页上的奇波就认不出了，去了也是一处一处跳过
LOOKS, AFTER = 12, 16       # 做完一步最多看几眼；点了「精确派驻」以后最多看几眼。每眼隔半秒


# ---- 认派驻页 ----

def _circle(radius):
    turns = np.arange(48) * np.pi / 24
    kernel = np.zeros((65, 65), np.float32)
    kernel[np.rint(32 + radius * np.sin(turns)).astype(int), np.rint(32 + radius * np.cos(turns)).astype(int)] = 1
    return kernel / kernel.sum()


RINGS = _circle(23.5), _circle(17.5)


def _bubble(view):
    """建筑图上的绿气泡（两个箭头转圈）在哪。位置跟着建筑类型变，照样子找：外面一圈奶白，里面一圈橄榄绿。真图都是 0.96，别处最高 0.48。"""
    blue, green, red = (view.image[168:652, 68:672, i].astype(np.int16) for i in range(3))
    cream = (np.minimum(green, red) > 225) & (blue > 185)
    olive = (green > 105) & (green < 160) & (red > 80) & (red < 135) & (blue < 105) & (green - red > 8) & (green - blue > 35)
    score = np.minimum(*(cv2.filter2D(mask.astype(np.float32), -1, ring) for mask, ring in zip((cream, olive), RINGS)))
    y, x = np.unravel_index(score.argmax(), score.shape)
    return (68 + int(x), 168 + int(y)) if score[y, x] > .8 else None


def where(frame, ocr, icons=None):
    """停在哪一屏。比 read.page 多认派驻页和提示框，锻造铺这种名字写在别处的详情页也认得。认不出是 None。"""
    view = read._fit(frame, ocr, icons)
    if view is None:
        return None
    if _bubble(view):
        return DETAIL
    if "提示" in view.ask(550, 420, 610, 456):
        return ASKING
    if "奇波管理手册" in view.ask(560, 192, 790, 224):
        return STATION
    return read.page(frame, ocr, icons)


@dataclass(frozen=True)
class Spot:
    """详情页上要用的。"""
    kind: int | None        # 哪座建筑
    at: tuple = field(compare=False)        # 绿气泡在哪，0–1。箭头在转，量出来会差一两个像素，比两眼一不一样时另算（_near）
    mode: str | None        # 精确派驻、自由派驻、预计自由派驻
    labors: dict            # 标签上写的 工种编号 → 评分


def read_spot(frame, ocr, icons=None):
    """详情页；没有绿气泡是 None。里面的东西离气泡的距离都一样，只有加工这一类的标签偏右 7 个像素。"""
    view = read._fit(frame, ocr, icons)
    bubble = view and _bubble(view)
    if not bubble:
        return None
    x, y = bubble
    name = view.ask(*((60, 255, 250, 302) if x < 215 else (95, 170, 330, 212)))         # 锻造铺整块往左下挪了一截
    labels = read._labels(view, x + 56, y + 25, y + 105, .48) or read._labels(view, x + 63, y + 25, y + 105, .48)
    mode = view.ask(x + 20, y + 101, x + 190, y + 130)
    return Spot(read._named(name, view.icons), (round(x / 1920, 4), round(y / 1080, 4)), next((m for m in read.MODES if m in mode), None),
                {labor: view.number(x + 80, low - 12, x + 120, low + 13) for labor, low in labels if labor})


@dataclass(frozen=True)
class Ask:
    text: str
    no: bool                # 左边的按钮写着「取消」


def read_ask(frame, ocr, icons=None):
    """弹出来的提示框；不是提示框是 None。"""
    view = read._fit(frame, ocr, icons)
    if view is None or "提示" not in view.ask(550, 420, 610, 456):
        return None
    return Ask(view.ask(500, 470, 1420, 620), "取消" in view.ask(915, 640, 1010, 684))


@dataclass(frozen=True)
class Cell:
    """派驻页上的一格。"""
    species: int | None
    special: bool
    labor: int | None
    score: int | None
    working: bool           # 角上有小锤子：正在哪座干活
    here: bool              # 写着「当前放置」
    picked: bool            # 选中的
    at: tuple = field(compare=False)        # 点哪里选它，0–1

    @property
    def key(self):
        return self.species, self.special, self.score


@dataclass(frozen=True)
class Board:
    """派驻页这一眼。看不清的那一样是 None。"""
    kind: int | None        # 右边纸上写着是哪座
    labor: str | None       # 哪个工种，左边标题和右边纸上写的一样才算
    cells: tuple            # 露全的几行，一行五格，空位是 None
    species: int | None     # 右边纸上画的是谁、几分：选中的那只
    special: bool
    score: int | None
    button: str             # 底下的按钮：PUT、CANCEL，看不清是空的

    @property
    def key(self):
        return self.species, self.special, self.score

    @property
    def pets(self):
        return [cell for row in self.cells for cell in row if cell]


def read_station(frame, ocr, icons=None, only=()):
    """派驻页；不是派驻页是 None。only：只看这一格（Cell.at），点之前最后核对用，快得多。"""
    view = read._fit(frame, ocr, icons)
    title = view.ask(560, 192, 790, 224) if view else ""
    if "奇波管理手册" not in title:
        return None
    side = SIDE
    if only:
        low = only[1] * 1080 - SIDE.centre[1]
        side = SIDE._replace(x=only[0] * 1920 - SIDE.centre[0], columns=1, top=low - 118, bottom=low + 20)        # 上下各多留五个像素，量出来的会差一点。行距 146.7，够不着别的行
    labor = "".join(re.findall("[一-鿿]", title)).replace("奇波管理手册", "")
    species, special = read._pet(view, 1482, 325, 2.4, moving=True, turn=1.) or (None, False)          # 这张纸斜着一度
    said = {view.ask(1465, 530, 1590, 568, scale) for scale in (2, 3)}          # 「工种评分 55」，放大两种各认一次，一样才算
    score = re.search(r"评分(\d{1,3})$", said.pop()) if len(said) == 1 else None
    return Board(read._named(view.ask(1096, 168, 1420, 206), view.icons), labor if labor == view.ask(1150, 526, 1260, 558) else None,
                 tuple(tuple(one and _cell(view, one) for one in row) for row in read._cells(view, side)), species, special, score and int(score[1]), _button(view))


def _cell(view, one):
    x, y = one.at[0] * 1920, one.at[1] * 1080
    species, special = one.species, one.special
    if species is None:                     # 选中的那只在动，八帧都比一遍
        species, special = read._pet(view, x, y, SIDE.art, y + 54, moving=True) or (None, False)
    labor, score = next(iter(one.labors.items())) if len(one.labors) == 1 else (None, None)
    sides = [np.median(view.image[round(y + 11):round(y + 18), round(x + dx) - 3:round(x + dx) + 4].reshape(-1, 3), 0) for dx in (-57, 57)]
    return Cell(species, special, labor, score, _hammer(view, x, y), HERE in view.ask(x - 52, y + 34, x + 52, y + 62),      # 只能一格一格认：整行一起，真图上认不出
                all(blue - red > 10 for blue, _, red in sides), tuple(map(float, one.at)))         # 选中的那一格底下发蓝光（真图上最少 42），纸是米黄的（最多 -12）


def _hammer(view, x, y):
    best = 0.
    for dx, dy in np.ndindex(3, 3):
        part = read._sample(view.image, x + dx - 1 + 38, y + dy - 1 - 14, 1., 28, 28)
        seen = part[HAMMER[:, 1] + 28, HAMMER[:, 0] - 24]
        best = max(best, float((np.abs(seen - HAMMER[:, 2:]).max(1) <= read.NEAR).mean()))
    return best > .8


def _button(view):
    said, (blue, _, red) = view.ask(1240, 848, 1470, 896), np.median(view.image[865:872, 1177:1184].reshape(-1, 3), 0)
    return PUT if said == "精确派驻" and red - blue > 90 else CANCEL if said == "取消精确派驻" and red < 90 else ""


def read_refusal(frame, ocr, icons=None):
    """点了「精确派驻」、派驻页却没关：多半是飘过一句不让换。没有样本，不知道飘在哪，中间一大块都认。没有是空的。"""
    view = read._fit(frame, ocr, icons)
    said = view.ask(480, 120, 1440, 760, scale=1) if view else ""
    return next((why for words, why in REFUSED if words in said), "")


def _near(a, b):
    """两眼里的东西停在同一处没有，差两三个像素不算动。"""
    a, b = ([cell.at for cell in one.pets] if isinstance(one, Board) else [getattr(one, "at", ())] for one in (a, b))
    return len(a) == len(b) and all(abs(p - q) < .003 for one, other in zip(a, b) for p, q in zip(one, other))


def _alike(a, b):
    """派驻页的两眼是不是同一段名单：一时没认出来的不算不一样。"""
    return len(a.pets) == len(b.pets) and all(None in (x, y) or x == y for one, other in zip(a.pets, b.pets) for x, y in zip(one.key, other.key))


def present(board):
    """刚打开派驻页的这一眼，岗位上是谁：Cell.key 那样的三样；没人是 ()；看不清是 None。打开时选中的就是在岗的那只，没人在岗才选第一只。"""
    here, picked = [cell for cell in board.pets if cell.here], [cell for cell in board.pets if cell.picked]
    if not here and len(picked) == 1 and board.button == CANCEL:
        here = picked                                       # 没认出「当前放置」也不要紧：黑按钮只有选中在岗的那只才有
    if len(here) == 1:
        one = here[0]
        if one.picked and one.key != board.key:             # 选中的那只，右边那张纸上也写着：两份不一样，就是哪一份认错了
            return None
    elif not here and len(picked) == 1:                     # 带着小锤子，却没看到「当前放置」：说不准是不是在这座干活
        return () if board.button == PUT and not picked[0].working else None
    elif not here and not picked and board.cells and all(map(all, board.cells)):
        one = board                                         # 在岗的排在最后，太多了没露出来：右边纸上画的就是它
    else:
        return None
    return one.key if None not in one.key else None


# ---- 清单 ----

class Refused(Exception):
    """这份清单现在不能照着做，写的话直接给用户看。"""


@dataclass(frozen=True)
class Who:
    """清单上的一只。同种、外观一样、同分的当成一样。"""
    name: str
    species: int
    special: bool
    score: int
    id: str                 # 「中枢第 3 只」，给人看的
    twins: int = 0          # 中枢里和它一模一样的还有几只，在哪都算
    lost: int = 0           # 其中几只不知道在哪干活

    @property
    def key(self):
        return self.species, self.special, self.score


@dataclass(frozen=True)
class Move:
    """要换的一处。"""
    building: str           # 「林果园（第 2 座）」
    kind: int
    number: int             # 建筑列表里第几座
    role: str
    labor: int
    labor_name: str
    into: Who
    out: Who | None         # 现在是谁，没人是 None
    after: int              # into 原来在第几座干活：要等那一座换好，它才闲下来。本来就闲着是 0
    text: str               # 给用户看的一句


@dataclass(frozen=True)
class Offer:
    """给用户点头的清单。"""
    moves: tuple            # 软件替他换的，已经排好先后
    left: tuple = ()        # 要他自己来的，一条一句，写明为什么
    seats: tuple = ()       # 列清单的时候每一座上是谁：((第几座, 物种编号, 评分), …)，没人的两样都是 None
    minutes: float = 30.    # 点了头多久没开始就作废

    def text(self):
        parts = [f"软件替你换 {len(self.moves)} 处，照这个顺序：", *(f"{i}. {move.text}" for i, move in enumerate(self.moves, 1))] if self.moves else [
            "这一份里没有软件能替你换的。"]
        return "\n".join(parts + ([f"下面 {len(self.left)} 处要你自己来：", *self.left] if self.left else []))


def offer(chosen, home):
    """把一种派法（assign.plan() 的结果）变成清单。

    先后：要派的那只现在闲着，才轮到这一处；换上去以后，被换下来的那只就闲了，等着它的那一处跟着能换。这样谁都不用从别处硬调，
    哪一座都不会空着，刚派好的也不会又被拽走。没人的几座排在前面：空在那里，换下来的会自己跑去填。
    几处互相对调、尽头在小屋里的那一串，怎么排都要硬调，留给用户自己来。
    """
    rows = {(row.building, row.role): row for row in read.swaps(chosen, home)}
    at, wait, left, moves = {uid: key for key, uid in home.now.items()}, {}, [], []
    seats = [post.building.id for post in home.posts]
    for change in chosen.changes:
        text = rows[change.post.building.id, change.post.role].text
        if why := _cannot(change, seats, home):
            left.append(f"{text}{why}")
        else:
            wait[change.post.id] = change, text
    while ready := [(change.before is not None, _number(change.post.building.id), key) for key, (change, _) in wait.items() if change.after.id not in at]:
        _, number, key = min(ready)
        change, text = wait.pop(key)
        post, out, into = change.post, change.before, change.after
        labor = max((k for k in post.labors if k in into.labors), key=into.labors.get)
        if out:
            at.pop(out.id)
        moves.append(Move(post.building.id, post.building.kind.id, number, post.role, labor, home.data.labors[labor], _who(into, post, home), out and _who(out, post, home),
                          next((_number(one.building.id) for one in home.posts if home.now.get(one.id) == into.id), 0), text))
        at[into.id] = key
    for change, text in wait.values():
        left.append(f"{text}它正在「{at[change.after.id]}」干活，那边这一回换不上别人，硬调过来那边就空了，要你自己来。")
    now = [(_number(post.building.id), home.pets.get(home.now.get(post.id)), post) for post in home.posts if seats.count(post.building.id) == 1]
    return Offer(tuple(moves), tuple(left), tuple((n, one and one.species, one and score_of(post, one)) for n, one, post in now if n))


def _cannot(change, seats, home):
    """这一处为什么不能替用户换，能换是空的。标了别动、编队里、冻着的，assign 已经挡过，动手前再挡一遍。"""
    post, out, into = change.post, change.before, change.after
    if seats.count(post.building.id) > 1 or not _number(post.building.id):
        return "这种建筑换奇波的那一页软件还不会点，要你自己来。"
    if into is None:
        return "软件不点「取消精确派驻」，要你自己撤。"
    if post.building.frozen or any(pet and pet.keep for pet in (out, into)):
        return "这座现在不能换人，或者标了别动，软件不碰。"
    if not into.id.startswith(IN_HUB):
        return "要你先在游戏里把它放进家园中枢，再看一遍家园。"
    if into.busy:
        return "它在编队里，或者没弄清在哪干活，软件不动它。"
    who = _who(into, post, home)
    if out and who.key == _who(out, post, home).key:
        return "这两只看着一模一样，软件看不出换没换成，要你自己来。"
    return LOST if who.lost else ""


def _number(building):
    """「林果园（第 2 座）」→ 2。不是从画面上看来的没有写，是 0。"""
    found = re.search(r"（第 (\d+) 座）$", building)
    return int(found[1]) if found else 0


def _who(pet, post, home):
    score = score_of(post, pet)
    same = [one for one in home.pets.values() if one.id != pet.id and one.id.startswith(IN_HUB) and (one.species, one.special, score_of(post, one)) == (pet.species, pet.special, score)]
    return Who(pet.name, pet.species, pet.special, score, pet.id, len(same), sum(bool(one.busy) for one in same))


_tickets, _guard = {}, threading.Lock()         # 凭证 → (清单, 到什么时候作废, 哪个游戏号)。只放在内存里：软件重开过，就重新问


def agree(offer, clock=time.time):
    """本人在界面上看过清单、点了同意。返回一张只能用一次的凭证。"""
    _only_the_interface()
    if not offer.moves:
        raise Refused("这份清单里没有软件能替你换的。")
    ticket = token_hex(8)
    with _guard:
        _tickets[ticket] = offer, clock() + 60 * offer.minutes, account.at().tag
    return ticket


def withdraw(ticket):
    """还没用的收回来。"""
    _only_the_interface()
    with _guard:
        _tickets.pop(ticket, None)


def redeem(ticket, clock=time.time):
    """拿凭证换清单，换一次就作废。不能用抛 Refused。"""
    with _guard:
        offer, until, who = _tickets.pop(ticket, (None, 0., ""))
    if offer is None:
        raise Refused("要换哪几处，还没有给你点过头，没有动游戏。")
    if clock() > until:
        raise Refused("清单是太久以前点的头，家园可能变了，没有动游戏。请重新看一遍。")
    if who != account.at().tag:
        raise Refused("清单是另一个游戏号的，没有动游戏。请重新看一遍家园。")
    return offer


def _only_the_interface():
    """任务、AI 通道都在别的线程里跑，它们不能替人点头（consent.py 也是这样）。"""
    if threading.current_thread() is not threading.main_thread():
        raise PermissionError("只有本人在界面上点了，才能换家园里的奇波")


# ---- 换到哪了 ----

WAIT, HOT, DONE, THERE, KEPT = "没动", "点了，还没看到结果", "换好了", "本来就在", "没换"


class Book:
    """这一回换到哪了。头一次要点「精确派驻」，就先把每处原来是谁都写到盘上，以后变一次写一次；写不进去抛 OSError，那就不点。
    一下都没点的不写：上一回换过什么、怎么换回去，不能被空跑一趟冲掉。"""

    def __init__(self, offer, path=None):
        self.path, self.at, self.begun = Path(path or MOVES), f"{datetime.now(BEIJING):%Y-%m-%d %H:%M:%S}", False
        self.rows, self.seats = [dict(asdict(move), state=WAIT, why="") for move in offer.moves], {n: who for n, *who in offer.seats}

    def mark(self, i, state, why=""):
        row = self.rows[i]
        row.update(state=state, why=why)
        if state in (DONE, THERE) and "number" in row:
            self.seats[row["number"]] = [row["into"]["species"], row["into"]["score"]]
        self.begun |= state == HOT
        if self.begun:
            self._save()

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        with open(temp, "w", encoding="utf-8", newline="\n") as stream:
            json.dump({"at": self.at, "rows": self.rows, "seats": [[n, *who] for n, who in sorted(self.seats.items())]}, stream, ensure_ascii=False, indent=1)
            stream.flush()
            os.fsync(stream.fileno())           # 断电也要在：点下去之前，这一处原来是谁已经写在盘上了
        os.replace(temp, self.path)


def _last(path):
    """上一回的账：(什么时候, 一处一行, 每一座上是谁)。没有、坏了是空的。"""
    try:
        saved = json.loads(Path(path or MOVES).read_text(encoding="utf-8"))
        rows = [dict(row, into=Who(**row["into"]), out=row["out"] and Who(**row["out"])) for row in saved["rows"]]
        return saved["at"], rows, tuple(map(tuple, saved["seats"]))
    except FileNotFoundError:
        return "", [], ()
    except (OSError, ValueError, LookupError, TypeError):
        logger.warning("上一回换到哪了读不出来", exc_info=True)
        return "", [], ()


def told(rows):
    """换到哪了，说给人听。"""
    done, hot = [row["building"] for row in rows if row["state"] == DONE], [row["building"] for row in rows if row["state"] == HOT]
    words = f"已经换好 {len(done)} 处。" if done else "" if hot else "一处都没换。"
    return words + (f"「{hot[0]}」点过「精确派驻」，没看到成没成，请你去看一眼。" if hot else "")


def story(path=None):
    """上一回什么时候换的、换到哪了；没换过是空的。中途停下、断电，下次靠它说清楚。"""
    at, rows, _ = _last(path)
    rest = [row["building"] for row in rows if row["state"] in (WAIT, KEPT)]
    return f"{at} 那一回，{told(rows)}" + (f"没换的：{'、'.join(rest)}。" if rest else "") if rows else ""


def undo(path=None):
    """上一回换过的怎么换回去：倒着一处一处来，被换下来的那只这时候正好闲着。没有可换回去的是 None。
    说不准成没成的也算上，没成的到时候一看就知道。"""
    _, rows, seats = _last(path)
    at = {row["into"].id: row["building"] for row in rows if row["state"] in (DONE, HOT, THERE)}        # 上一回清单上的，现在都在哪
    rows, moves, left = [row for row in rows[::-1] if row["state"] in (DONE, HOT)], [], []
    unsure = {row["number"] for row in rows if row["state"] == HOT}
    for row in rows:
        place, into, out = row["building"], row["out"], row["into"]
        if into is None:
            left.append(f"{place}：原来没人，软件不点「取消精确派驻」，要你自己撤下{out.name}。")
            continue
        if into.id in at:                   # 它去了一处撤不掉的。歇着的话，点了会直接从那边拽过来
            left.append(f"{place}：原来的{into.name}（{row['labor_name']} {into.score} 分）现在在「{at[into.id]}」，要你先在那边撤下它，再派回来。")
            continue
        text = f"{place}：换下{out.name}（{row['labor_name']} {out.score} 分），换回{into.name}（{row['labor_name']} {into.score} 分）。"
        if into.lost:
            left.append(text + LOST)
            continue
        at.pop(out.id, None)
        moves.append(Move(**{key: row[key] for key in ("building", "kind", "number", "role", "labor", "labor_name")},
                          into=into, out=out, after=next((one["number"] for one in rows if one["into"].id == into.id), 0), text=text))
    return Offer(tuple(moves), tuple(left), tuple(seat for seat in seats if seat[0] not in unsure)) if rows else None


def moved(home, rows):
    """上次看到的家园（now.json 里的 home），改成换完以后的样子：不然界面照着旧的，还会再劝他换一遍。
    列清单以后又看过一遍的，「中枢第 3 只」可能已经是另一只了：对不上就原样还回去。"""
    rows, pets = [row for row in rows if row["state"] in (DONE, THERE)], {one["id"]: one for one in home["pets"]}
    for into in (row["into"] for row in rows):
        one = pets.get(into["id"])
        if one is None or one["species"] != into["species"] or into["score"] not in one["labors"].values():
            return home
    into = {row["building"]: row["into"]["id"] for row in rows}
    return {**home, "buildings": [dict(one, pets=into.get(one.get("id"), None if one.get("pets") in into.values() else one.get("pets")))
                                  for one in home["buildings"]]}


# ---- 一处一处换 ----

@dataclass(frozen=True)
class Step:
    act: str                # 看、点、按键、拖、让开（鼠标挪到角上），还有 PUT
    note: str = ""          # 正在做什么，给用户看；只是再看一眼的没有
    at: tuple = ()          # 点哪里、从哪里开始拖，0–1
    to: tuple = ()
    key: str = ""


LOOK, ASIDE = Step("看"), Step("让开", "把鼠标挪开")          # 停在格子上，那一格会放大一圈，就认不出来了
WATCH = Step("看", "看换成了没有")         # 点过「精确派驻」以后每看一眼都说一声，作业就每眼留一张图：成没成说不清的时候，有图可对
# 从哪一屏往建筑列表走一步：怎么走、走到哪
HOPS = {STATION: (Step("按键", "退回详情", key="esc"), DETAIL), DETAIL: (Step("按键", "退回建筑管理", key="esc"), LIST),
        LABOR: (Step("按键", "退回家园中枢", key="esc"), HUB), HOME: (Step("按键", "打开家园中枢", key="g"), HUB)}


class _Skip(Exception):
    """这一处不换了，接着下一处。"""


class _Stop(Exception):
    """整件停下。stay：画面上有没弄清的东西，就停在那里，不替用户退出来。"""
    def __init__(self, why, stay=False):
        super().__init__(why)
        self.stay = stay


class Walk:
    """照清单一处一处换。steps() 走完以后：book.rows 是每一处怎么样了，end 是中途停下的缘故，stay 是人还停在半路。"""
    zones = ZONES

    def __init__(self, offer, ocr, icons=None, path=None, may=lambda: True):
        """may：这一刻用户还同不同意，每次点「精确派驻」之前都问。"""
        self.offer, self.ocr, self.icons, self.may, self.book = offer, ocr, icons, may, Book(offer, path)
        self.end, self.stay, self.inside, self.seen = "", False, 0, read.Seen()          # inside：点开的是第几座
        self.frame, self.new, self.pressed, self.nth = None, False, set(), 0        # nth：正在换第几处
        self.since = 1          # 上一下（点、按键、拖）以后，从见到头一张新画面算起看了几眼。0 就是还没有动静，它理没理那一下不知道
        self.doubt = {}         # 物种 → 第几座：那一座歇着，上面却多了一只清单那时候没有的。它要是正好要派到别处，会被悄悄拽走

    def told(self):
        return told(self.book.rows)

    def text(self):
        """整件事怎么样了，直接给用户看。"""
        states = [row["state"] for row in self.book.rows]
        there, rest = states.count(THERE), states.count(WAIT)
        return "".join((self.end, self.told(), f"本来就在的 {there} 处。" if there else "", *(f"「{row['building']}」没换：{row['why']}。" for row in self.book.rows if row["state"] == KEPT),
                        f"还有 {rest} 处没轮到。" if rest else "", f"清单上要你自己来的 {len(self.offer.left)} 处没有动。" if self.offer.left else ""))

    def steps(self):
        """生成器：给出一个 Step，收回做完以后的 (画面, 是不是新的一张)。"""
        try:
            yield from self._survey()
            for i, move in enumerate(self.offer.moves):
                self.nth = i + 1
                try:
                    yield from self._one(i, move)
                except _Skip as skip:
                    self.book.mark(i, KEPT, str(skip))
            yield from self._to_list()
        except (_Skip, _Stop) as stop:
            self.end, self.stay = str(stop) if isinstance(stop, _Stop) else f"{stop}，没有再动。", getattr(stop, "stay", False)
            if not self.stay:
                try:
                    yield from self._to_list()
                except (_Skip, _Stop):
                    self.stay = True

    # ---- 看 ----

    def _where(self):
        return where(self.frame, self.ocr, self.icons)

    def _look(self, step=LOOK):
        """画面停住的时候做的几下，缓过来会一起算：点开一座没动静又点一下，第二下就落在点开以后的那一页上，正好是「排着的队」。
        所以上一下还没见到动静，就不许点。"""
        if step.act not in (LOOK.act, ASIDE.act):
            if step.act not in ("按键", "拖") and not self.since:
                raise _Stop(STUCK, stay=True)
            self.since = 0
        self.frame, self.new = yield step
        self.since += bool(self.since or self.new)

    def _until(self, step, see, still="", key=lambda seen: seen):
        """做一步，等 see() 连着两次给出一样的东西、位置也没动，返回它；等不到是 None。
        key：只比这几样，在动的那只有一眼没认出来就不用从头等。
        still：画面在动，等不到、又还停在这一屏，就是游戏没理，再做一次。「精确派驻」不走这里。"""
        for again in (still, ""):
            yield from self._look(step)
            found = yield from self._wait(see, key)
            if found or not again or not self.since or self._where() != again:
                return found

    def _wait(self, see, key):
        """见到新画面以后看 LOOKS 眼还不行，就算等不到。一直没有新画面的，多等一会儿。"""
        last, seen = None, 0
        for _ in range(4 * LOOKS):
            now = see()
            if now and last and self.since > 1 and key(now) == key(last) and _near(now, last):
                return now
            seen += self.since > 0
            if seen >= LOOKS:
                break
            last = now
            yield from self._look()
        return None

    def _tap(self, page, at, note):
        left, top, right, bottom = self.zones[page]
        if not (left <= at[0] <= right and top <= at[1] <= bottom):
            raise _Stop("要点的地方不对劲，没有点。请把这件事告诉开发的人。")
        return Step("点", note, tuple(at))

    def _lost(self, why):
        """没等到该到的画面。弹了框、认不出停在哪，整件停下；还认得的只跳过这一处。返回要抛的那个。"""
        page = self._where()
        if page == ASKING:
            return _strange(read_ask(self.frame, self.ocr, self.icons))
        return _Skip(why) if page else _Stop("画面停在一个认不出的地方，没有再动。", stay=True)

    # ---- 走 ----

    def _to_list(self):
        """不管停在家园的哪一屏，走回建筑列表，重新看一眼：拖过以后，退回来不一定还停在原处。"""
        if not self.since:                  # 拖了没动静：是到头了，还是画面停住了，看不出来。退一层，哪一屏都会变，见到变了再走
            yield from self._until(Step("按键", "退出来重新看", key="esc"), self._where)
        for _ in range(9):
            page = yield from self._until(LOOK, self._where)
            if page == LIST:
                self.inside = 0
                yield from self._list(read.Step("看", LIST, "", read="read_buildings"))
                return
            if page == HUB:
                hop = self._tap(HUB, read.INTO[LIST]["at"], "打开建筑管理"), LIST
            elif page in HOPS:
                hop = HOPS[page]
            else:
                raise self._lost("走不回建筑列表") if self.since else _Stop(STUCK, stay=True)
            yield from self._until(hop[0], lambda to=hop[1]: self._where() == to, page)
        raise _Stop("走不回建筑列表，没有再动。", stay=True)

    def _survey(self):
        """动手之前先把建筑列表看到底，和清单那时候的对一遍，清单可能是好几天前看的。

        歇着的奇波（加工的没排东西、仓库满了）在派驻页上没有小锤子，点了也不会问，只有这里看得出它占着哪一座。"""
        yield from self._to_list()
        tiles, last = self._whole(), max(self.book.seats, default=0)
        while tiles and max(tiles) < last and "建筑" not in self.seen.stuck:
            yield from self._drag("先把建筑列表看一遍")
            tiles = self._whole()
        want = {move.into.species: move.into.name for move in self.offer.moves}
        for number, (species, score) in self.book.seats.items():        # 还是那一种，也可能换成了另一只：点开看一眼评分
            if species in want and number in tiles and tiles[number].species == species and tiles[number].state != "工作中":
                try:
                    yield from self._open(number, f"第 {number} 座", (yield from self._tile(number, f"第 {number} 座")))
                    spot = yield from self._detail()
                except _Skip:
                    spot = None
                if spot is None or list(spot.labors.values()) != [score]:
                    self.doubt[species] = number
                yield from self._to_list()

    def _whole(self):
        """看到过的、露全了的：第几座 → 那一格。"""
        return {n: tile for n, tile in read._numbered(self.seen.lists)[0].items() if tile.whole}

    def _drag(self, note, part="建筑"):
        """往下找是往上拖；往回找反过来。"""
        drag, other = read.DRAG["建筑"], {"建筑": "往回", "往回": "建筑"}[part]
        a, b = ("at", "to") if part == "建筑" else ("to", "at")
        yield from self._list(read.Step("拖", LIST, note, at=drag[a], to=drag[b], read="read_buildings", part=part))
        self.seen.stuck.discard(other)
        self.seen.tried.discard(other)

    def _list(self, step):
        """做一步，把建筑列表读进 self.seen，顺便和清单那时候的对一遍。"""
        yield from self._look(Step(step.act, step.note, step.at, step.to))
        for n in range(LOOKS):              # 画面卡住的时候先等一等，不然拖了没动会当成到头了
            if (self.since or n > 4) and self.seen.take(step, self.frame, self.ocr, self.icons):
                for number, tile in read._numbered(self.seen.lists)[1]:
                    if tile.whole and tile.species and tile.state != "工作中" and tile.species != self.book.seats.get(number, [tile.species])[0]:
                        self.doubt[tile.species] = number
                return
            yield from self._look()
        self.seen.looks, self.seen.glance = 0, None
        raise self._lost("建筑列表看不清")

    def _tile(self, number, name):
        """让第几座露出来，返回它那一格。是哪种建筑，点开以后看名字，列表里照图认的不算数。"""
        fresh = False
        for _ in range(30):
            last = {n: tile for n, tile in read._numbered(self.seen.lists)[1] if tile.whole}
            if tile := last.get(number):
                return tile
            if not last or number < min(last) - 8:          # 接不上了，或者在上面老远：退出去重新打开，列表回到最上面，从头数
                if fresh:
                    raise _Stop("建筑列表接不上，数不出哪座是第几座，没有再动。")
                fresh, self.seen = True, read.Seen()
                yield from self._until(Step("按键", "退回家园中枢", key="esc"), lambda: self._where() == HUB, LIST)
                yield from self._to_list()
                continue
            part = "建筑" if number > min(last) else "往回"
            if part in self.seen.stuck:
                break
            yield from self._drag(f"在列表里找「{name}」", part)
        raise _Skip("建筑列表里没找到它")

    def _open(self, number, name, tile):
        """点开一座。"""
        if not (yield from self._until(self._tap(LIST, tile.at, f"点开「{name}」"), lambda: self._where() == DETAIL, LIST)):
            raise self._lost("没能点开它")
        self.inside = number

    def _visit(self, move):
        """走到这一座的派驻页，返回刚打开时看到的。"""
        if self.inside != move.number or self._where() != DETAIL:
            yield from self._to_list()
            tile = yield from self._tile(move.number, move.building)
            if move.number not in self.pressed:             # 清单是早先列的，队列可能刚排上
                if move.role in MAKING and tile.state in (None, "工作中"):
                    raise _Skip("正在做东西，或者没看清在不在做，先不换人")
                if tile.state == "矿镐等级不满足":
                    raise _Skip("写着矿镐等级不满足，派了也不干活")
            yield from self._open(move.number, move.building, tile)
        spot = yield from self._detail()
        if spot is None:
            raise self._lost("没看到换奇波的绿气泡")
        if spot.kind is None:
            raise _Skip("点开的那座，名字没看清")
        if spot.kind != move.kind:
            raise _Stop(f"建筑列表里第 {move.number} 座不是清单上的「{move.building}」，家园变过了，没有再动。请重新看一遍家园，再照新的清单派。")
        if not (yield from self._until(self._tap(DETAIL, spot.at, "点开换奇波的绿气泡"), lambda: self._where() == STATION, DETAIL)):
            raise self._lost("没能打开派驻页")
        yield from self._look(ASIDE)
        board = yield from self._until(LOOK, self._opened, key=lambda seen: (seen.kind, seen.labor, seen.button, present(seen)))
        if board is None:
            raise self._lost("派驻页看不清，不知道现在岗位上是谁")
        if (board.kind, board.labor) != (move.kind, move.labor_name):
            raise _Skip("派驻页上写的建筑或者工种对不上")
        return board

    def _opened(self):
        """派驻页这一眼。看不清岗位上是谁的不算数，再看。"""
        board = self._board()
        return board if board and present(board) is not None else None

    def _detail(self):
        """详情页上要用的。鼠标刚好停在绿气泡上，气泡会放大一圈，就认不出了：挪开再看。"""
        return (yield from self._until(LOOK, self._spot)) or (yield from self._until(ASIDE, self._spot))

    def _spot(self):
        return read_spot(self.frame, self.ocr, self.icons)

    def _board(self):
        return read_station(self.frame, self.ocr, self.icons)

    # ---- 换一处 ----

    def _one(self, i, move):
        if any(row["number"] == move.after and row["state"] not in (DONE, THERE) for row in self.book.rows):
            raise _Skip(f"{move.into.name}还在第 {move.after} 座上，那一处没换成，不能把它拽走")
        board = yield from self._visit(move)
        there = present(board)
        if there == move.into.key:
            self.book.mark(i, THERE)
            if not any(cell.here and cell.working for cell in board.pets):      # 歇着的没有记号，说不定正是要派去别处的那只
                self.doubt.setdefault(move.into.species, move.number)
            return
        filled = move.out is None and board.button == PUT       # 清单上没人，现在有一只没锁住的：游戏自己派来填空的，照样换
        if there != (move.out.key if move.out else ()) and not filled:
            raise _Stop(f"「{move.building}」上现在{'不是清单上写的那只' if there else '没人'}，家园里换过人了，没有再动。请重新看一遍家园，再照新的清单派。")
        spot = yield from self._pick(board, move)
        yield from self._press(i, move, spot)
        yield from self._check(i, move, there)

    def _pick(self, board, move):
        """找到要派的那只，点一下选中，等那一格和右边那张纸都对得上。返回它在哪一格。"""
        for _ in range(2):                  # 页面自己会重排，点的那一下可能刚好换了位置：再找一次。只是选中，什么都没改
            cell = yield from self._find(board, move)
            yield from self._look(self._tap(STATION, cell.at, f"选中{move.into.name}"))
            for n in range(LOOKS):
                board = self._board() or board
                if not (why := _wrong(board, move)):
                    return next(one.at for one in board.pets if one.picked)
                yield from self._look(ASIDE if n == 4 else LOOK)            # 选中的那一格鼠标停着也不放大（真图），万一不是，就挪开再看
        raise self._lost(f"点了它，可是{why}")

    def _find(self, board, move):
        """要派的那只在哪一格。没在干活的排在前面，正在干活的在后面，在岗的排最后。"""
        if move.into.species in self.doubt:
            raise _Skip(f"第 {self.doubt[move.into.species]} 座上有一只{move.into.name}，清单那时候没有，分不清是不是它，怕把那一座拽空了")
        if move.into.twins and self._resting(move):
            raise _Skip("有一只和它一模一样的歇在别处，也没有小锤子，分不清哪只是闲着的")
        known, stuck = False, 0
        for _ in range(30):
            same = [cell for cell in board.pets if cell.key == move.into.key and cell.labor == move.labor]
            if free := [cell for cell in same if not cell.working and not cell.here]:
                return free[0]
            known |= bool(same)
            if not all(map(all, board.cells)):          # 有空位，后面就没有了
                break
            before, board = board, (yield from self._until(Step("拖", f"往下找{move.into.name}", **DRAG), self._board, key=lambda seen: 0))
            if board is None:
                break
            stuck = stuck + 1 if _alike(board, before) else 0
            if stuck > 1:                   # 拖一下没动，也许是游戏没理：连着两次才算到底
                break
        raise _Skip("它这会儿正在别的建筑里干活，硬调过来那边就空了" if known else "派驻页上没找到它，或者没看清")

    def _resting(self, move):
        """别的哪几座上歇着同一种的。它们也没有小锤子：要的那只要是自己跑去干活了，剩下没锤子的反而是它们。
        照现在每一座上实际是谁算，不照计划算：前面有一处没换成，那一只就还歇在原处。"""
        tiles = self._whole()
        there = {n: {tile.species} for n, tile in tiles.items()}
        for n, (species, _) in self.book.seats.items():
            there.setdefault(n, set()).add(species)
        return [n for n, kinds in there.items() if move.into.species in kinds and n != move.number and (n not in tiles or tiles[n].state != "工作中")]

    def _press(self, i, move, spot):
        """「精确派驻」的唯一出口，全文件只有这里说得出 PUT。每座最多一次。

        要拿到新的一眼，从头核一遍才说；先把「点了」落盘，这样断电、被叫停，下次也知道这一处说不准。
        硬盘有时会停住几十秒：写完要是过了一秒，核对过的那一眼就不算了，重新核。点的那一步不带话，带话的作业会先存一张图，又要等硬盘。"""
        row = self.book.rows[i]

        def stop(why):
            if row["state"] == HOT:         # 记了「点了」，其实没点成
                self.book.mark(i, WAIT)
            return _Stop(why)
        if move.number in self.pressed:
            raise _Stop(f"「{move.building}」已经点过一次了，没有再点。")
        yield from self._look(Step("看", f"「{move.building}」：派{move.into.name}过去"))
        for _ in range(6):                  # 选中的那只在动，偶尔有一眼认不出，多看几眼。只有哪一眼样样都对，才接着往下
            yield from self._look()
            why = _wrong(read_station(self.frame, self.ocr, self.icons, only=spot), move)
            if why or not self.new:
                continue
            if not self.may():
                raise stop("你收回了同意，没有再动。")
            began = time.monotonic()
            if row["state"] != HOT:
                try:
                    self.book.mark(i, HOT)
                except OSError as error:
                    row.update(state=WAIT)
                    raise _Stop("记不下这一处原来是谁，没有点「精确派驻」。") from error
            if time.monotonic() - began < 1:
                break
        else:
            raise _Skip(f"要点「精确派驻」的时候{why or '硬盘停住了，怕画面已经变了'}") if self.new else stop("游戏画面停住了，没有点「精确派驻」。")
        self.pressed.add(move.number)
        yield from self._look(Step(PUT, at=YELLOW))

    def _check(self, i, move, before):
        """点过以后到底成没成。before 是点之前在岗的。

        收下了，派驻页会自己关。弹了框、没反应的也一样，都重新打开派驻页，看「当前放置」的是谁，只信那一眼。"""
        why, seen = "", 0
        for _ in range(4 * LOOKS):
            page = self._where()
            if page == ASKING:
                why = yield from self._decline()
                break
            if page not in (STATION, None):
                break
            why, seen = why or read_refusal(self.frame, self.ocr, self.icons), seen + (self.since > 0)
            if seen >= AFTER:
                break
            yield from self._look(WATCH)
        try:
            for _ in range(1 if why else 2):        # 服务器慢的时候，重新打开写的还是原来那只，隔一会儿再开一次
                yield from self._news(move)
                there = present((yield from self._visit(move)))
                if there == move.into.key:
                    self.book.mark(i, DONE)
                    return
                if there is None or there != before:
                    raise _Skip("岗位上是谁没看清")
                yield from self._until(HOPS[STATION][0], lambda: self._where() == DETAIL, STATION)
                for _ in range(4):
                    yield from self._look()
        except _Skip as skip:
            raise _Stop(f"「{move.building}」点过「精确派驻」，没看清成没成（{skip}），没有再点。请你去看一眼。") from skip
        raise _Skip(f"{why or '点了一下「精确派驻」，等了一会儿还是原来的样子'}，没有再点")

    def _news(self, move):
        """回到详情页上，等它写成新的样子。没写成也不要紧，后面还要看派驻页。"""
        if self._where() == STATION:
            yield from self._until(HOPS[STATION][0], lambda: self._where() == DETAIL, STATION)
        for _ in range(LOOKS):
            spot = self._spot()
            if spot and spot.mode == "精确派驻" and spot.labors.get(move.labor) == move.into.score or self._where() not in (DETAIL, None):
                return
            yield from self._look(WATCH)

    def _decline(self):
        """点「精确派驻」以后弹出来的框。认得的点「取消」，返回缘故；没见过的一下都不点。"""
        ask = yield from self._until(LOOK, lambda: read_ask(self.frame, self.ocr, self.icons))
        why = next((why for words, why in ASKS if ask and words in ask.text), "")
        if not why or not ask.no:
            raise _strange(ask)
        if not (yield from self._until(self._tap(ASKING, NO, "点「取消」"), lambda: self._where() in (STATION, DETAIL), ASKING)):
            raise _strange(read_ask(self.frame, self.ocr, self.icons))
        return why


def _strange(ask):
    said = f"，上面写着「{ask.text}」" if ask and ask.text else ""
    return _Stop(f"游戏弹出一个没见过的框{said}。软件没有点它，就停在那里，请你看一眼再选。", stay=True)


def _wrong(board, move):
    """现在点「精确派驻」，派的是不是就是清单上那只、那座。都对是空的，不对说哪里不对。"""
    if board is None:
        return "派驻页看不清了"
    picked = [cell for cell in board.pets if cell.picked]
    one = picked[0] if len(picked) == 1 else None
    for right, why in ((board.kind == move.kind, "右边写的建筑对不上"), (board.labor == move.labor_name, "写的工种对不上"),
                       (one and one.key == move.into.key and one.labor == move.labor, "选中的那一格不是它，或者没看清"),
                       (one and not one.working and not one.here, "它已经在别处干活了"),
                       (board.key == move.into.key, "右边那张纸上的奇波或者评分对不上"), (board.button == PUT, "底下不是「精确派驻」")):
        if not right:
            return why
    return ""
