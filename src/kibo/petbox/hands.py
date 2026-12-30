"""照清单在奇波小屋里动手：上锁、放生。只看画面、只说下一步，这里不按键、不点。

清单是 plan.draw_up() 出的那一张。用户看过、点了头，界面用 nod.agree(清单) 换一张只能用一次的凭证，作业 warehouse_do 拿凭证换回清单，
照 Walk(清单, 本机清单, …).steps() 做：每次给出一个 Step，做完把新的一眼送回来。
会改仓库的只有两下，全文件各只有一处说得出：LOCK 在 _lock()，一只点一下；LET_GO 在 _let_go()，一趟只有一下，整批一起放。
放生不能挽回，要看四遍：进放生模式之前逐只点开；选每一只之前；全选好以后一间一间再看；最后看弹出来的单子。哪一遍对不上、看不清，整批都停。
「一键放生」「快速选择」「喂食」「整理」、游戏中途问的「确认」一下都不点。放生那几屏照 2026-12-26 主人自己放的那段录像写。约定见 docs/spec/petbox.md「动手」。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
import json
import logging
from pathlib import Path
import re

import numpy as np

from src.kibo.game_locale import canonical
from src.kibo.petbox import data, plan, read, rules
from src.kibo.petbox.identity import clash
from src.kibo.petbox.read import HOUSE, RELEASE
from src.kibo.petbox.store import FIELDS, SURE, Cell, Pet, tidy
from src.kibo.records import BEIJING

logger = logging.getLogger(__name__)
NOTES = Path(__file__).resolve().parents[3] / "user_data" / "petbox" / "hands.json"        # petbox 这个文件夹跟着游戏号走
LOCK, LET_GO = "锁", "放"               # 会改仓库的两步
DOES = "lock", "release"                # 会做哪几种清单
# 放生的总开关。那几屏有录像了，可是软件自己还没在游戏里走过，主人也没点头：走到最后那张单子，对完就点「取消」，一只都不放
PROVEN = False

BIG_LOCK, CONFIRM = (1565, 167), (1776, 1030)       # 名字后面那把大锁；黄条「确认放生」的右下角：再往左、往上，平时的样子下是「喂食」
BLANK = 1375, 935                       # 「点击下方空白处关闭」点这里：在那行字下面，小屋平时的样子这一处也空着，离「喂食」还有三十多个像素
COUNT = 1430, 1004, 1550, 1042          # 「已选：3」
MINUS = -56.6, -34.1                    # 选上的那一格，左上角奶白圆牌上一道黑杠，圆牌的正中离小图中心多远
SHEET, SHEET_STEP = (378, 415.5), (144.6, 144.7)        # 最后那张单子：头一只的小图中线、总评中线；隔一列、隔一行差多少
SHEET_COLS, SHEET_ROWS = 4, plan.BATCH // 4
LEAST = 1060                            # 画面至少多高：1080 的留一点余地。再小，格子上的分数和锁就说不准了
LOOKS = 12                              # 做完一步最多看几眼，每眼隔半秒
LIGHT = .6                              # 圆底里浅色的地方有几成像一把锁。拼在真画面上试过：没锁的多在 0.94，别的地方最高 0.53，锁着的是负的
MUST = "species", "special", "level", "grade", "aptitude", "locked"        # 点开以后右边至少要看清这几样，才说得出是不是清单上那只

# 下面的话都取自客户端文字表（FINAL 表里没有，照录像抄的）：最后那张单子上的一句；认得的框，点「取消」不会动什么；单子上多了这些字就不放；飘过的一句，没有按钮。
# 不能拿「放生奇波不可逆转」认单子：点到锁着的，问要不要解锁的那个框上标题、红字都一样，那个「确认」一点就解了锁
FINAL = "升级与成长材料"
KNOWN = FINAL, "是否确认放生如下奇波", "选择放生", "确认要放生"
WARNS = "注意", "高等级", "已上阵", "上限", "特殊个体", "锁定", "选择放生"
REFUSED = "不可放生", "无法放生", "不能放生", "超过上限"
STUCK = "游戏画面停住了，没有再动。请看一眼游戏，再试一次。"
CHANGED = "仓库变过了，请重新看一遍奇波仓库，再照新的清单做。"
WAIT, HOT, DONE, THERE, KEPT = "没动", "点了，还没看到结果", "做好了", "本来就锁着", "没做"


# ---- 看 ----

@dataclass(frozen=True)
class Shelf:
    """奇波小屋这一眼。"""
    page: str                           # HOUSE、RELEASE
    box: int                            # 第几间：编号和短横说的一样才算
    count: int | None                   # 放生模式右下角的「已选：3」。看不清、不在放生模式是 None
    cells: dict                         # 问到的那几格：第几格 → read.Slot
    minus: dict = field(default_factory=dict)       # 那几格左上角有没有「－」：有就是选上了，说不准是 None
    full: dict = field(default_factory=dict)        # 问了哪几格，就把整间 30 格有没有主也说一遍，说不准是 None：放完以后拿它数少了谁


def read_shelf(frame, ocr, slots=(), facts=None, icons=None):
    """不是小屋、开着筛选、看不清第几间，都是 None。slots：看哪几格，只看它们，比读一整间快得多。"""
    view, icons = read._view(frame), read.load_icons() if icons is None else icons
    if view is None or icons is None or not read._house(view, ocr):
        return None
    page = read._page(view, ocr)
    box = read._box(view, ocr, page, read.BOXES) if page in (HOUSE, RELEASE) else read.BLIND
    if box.sure < SURE:
        return None
    facts = data.load() if facts is None else facts
    edges = read._sharpen(view.astype(np.float32).mean(2)) if slots else None
    full = {n + 1: read._taken(view, edges, icons, n) for n in range(read.COLS * read.ROWS)} if slots else {}
    cells = {slot: read._slot(view, icons, slot - 1, page, ocr, facts) if full[slot] else
             read.Slot(slot, read.BLIND if full[slot] is None else read.Seen(False, .99)) for slot in slots}
    said = re.fullmatch(r"已选:?(\d{1,3}|[Oo])", read._text(view, ocr, COUNT)) if page == RELEASE else None
    return Shelf(page, box.value, None if said is None else int(said[1]) if said[1].isdigit() else 0, cells, {slot: _minus(view, slot) for slot in slots}, full)


def _minus(view, slot):
    """这一格左上角有没有「－」。录像上选上的 7 格，圆牌和黑杠都有九成以上的点对得上；没选的 56 格一点没有。"""
    x, y = (round(v + d) for v, d in zip(read._centre(slot - 1), MINUS))
    part, far = view[y - 14:y + 15, x - 14:x + 15].astype(int), np.arange(-14, 15)
    plate = (np.hypot(far[:, None], far) < 14) & (np.abs(far)[:, None] > 5)
    likes = (np.abs(part - (210, 240, 253)).max(-1) < 20)[plate].mean(), (part[13:16, 6:23].max(-1) < 90).mean()
    return True if min(likes) > .7 else False if max(likes) < .2 else None


def read_sheet(frame, ocr):
    """最后那张单子上一只一只的总评，先左右后上下，和小屋里的先后一样（第几间、第几格）。看不清的那一只是 None，没写字的格子跳过。"""
    view, scores = read._view(frame), []
    for row, col in np.ndindex(SHEET_ROWS, SHEET_COLS) if view is not None else ():
        x, y = round(SHEET[0] + SHEET_STEP[0] * col), round(SHEET[1] + SHEET_STEP[1] * row)
        if text := read._text(view, ocr, (x - 12, y - 12, x + 41, y + 13)):
            scores.append(int(text) if re.fullmatch(r"\d{3,5}", text) else None)
    return tuple(scores)


def read_lock(frame, icons=None):
    """名字后面那把大锁：read.Seen，True 锁着，False 没锁，都不像是 None。read_detail 说的「没锁」只是没看到金锁，这里要真看到一把没锁的才算。
    锁着的是白圆底上一把深色的锁，没锁的是灰圆底上一把浅色的。没锁的没有真图，照客户端的图和摆法定；小屋自己那把灰锁是同一套画法，真图上认得出（像 0.66）。"""
    view, icons = read._view(frame), read.load_icons() if icons is None else icons
    if view is None or icons is None:
        return read.BLIND
    x, y = BIG_LOCK
    shut = read._shut(view, icons.big_lock, x, y, 2)
    if shut.value:
        return shut
    far = np.arange(-19, 20)
    disc = np.hypot(far[:, None], far) <= 14
    bolt = read._paint(icons.sheets["bolt"][1], .75 * .82, -1.2 * .82, -.82, (39, 39))[1][disc]         # 摆法和 read.Icons._lock 一样
    gray, best = view[y - 21:y + 22, x - 21:x + 22].astype(np.float32).mean(-1), 0.
    for dy, dx in np.ndindex(5, 5):
        part = gray[dy:dy + 39, dx:dx + 39][disc]
        best = max(best, float(np.corrcoef(part, bolt)[0, 1]) if part.std() > 2 else 0.)
    return read.Seen(False, .95) if best >= LIGHT else read.BLIND


@dataclass(frozen=True)
class Words:
    """整屏认一遍字，看弹没弹框。"""
    text: str                           # 整屏的字连起来
    said: str = ""                      # 按钮上面那一片写的，给用户看
    no: tuple = ()                      # 单独一块「取消」「确认」的正中，0–1。没有、不止一块是空的
    yes: tuple = ()
    asking: bool = False                # 有这种按钮，就是弹了框


def read_words(frame, boxes):
    """boxes(画面) 给出一块一块的字：name、x、y、width、height，和作业的 hands.boxes 一样。"""
    h, w = frame.shape[:2]
    rows = [(canonical("".join(box.name.split())), (round((box.x + box.width / 2) / w, 4), round((box.y + box.height / 2) / h, 4)))
            for box in boxes(frame)]
    no, yes = ([at for text, at in rows if text in names] for names in (("取消",), ("确认", "确定")))
    low = min((y for _, y in no + yes), default=1.)
    return Words("".join(text for text, _ in rows), "".join(text for text, (x, y) in rows if .2 < x < .8 and y < low - .01)[-60:],
                 no[0] if len(no) == 1 else (), yes[0] if len(yes) == 1 else (), bool(no or yes))


# ---- 做到哪了 ----

def rooms(text):
    """出清单那边写「第 3 屋」，说给用户听的一律叫「第 3 间」，和界面一样。"""
    return re.sub(r"第 (\d+) 屋", r"第 \1 间", text)


def place(row):
    return f"「{row['name']}」（第 {row['box']} 间第 {row['slot']} 格）"


def _places(rows):
    return "、".join(map(place, rows[:3])) + (f"等 {len(rows)} 只" if len(rows) > 3 else "")


def told(op, rows):
    """做了几只，说给人听。"""
    done, hot = sum(row["state"] == DONE for row in rows), [row for row in rows if row["state"] == HOT]
    if op == "lock":
        words = f"锁好 {done} 只。" if done else "" if hot else "一只都没锁。"
        return words + (f"{_places(hot)}点过锁，没看到锁没锁上。" if hot else "")
    words = f"放掉 {done} 只。" if done else "" if hot else "一只都没放。"
    return words + (f"点过最后那个「确认」，有 {len(hot)} 只没看清放没放成，请重新看一遍奇波仓库。" if hot else "")


def story(path=None):
    """上一回什么时候动的手、做了几只；没做过是空的。软件闪退、断电以后，靠它说清楚。"""
    try:
        saved = json.loads(Path(path or NOTES).read_text(encoding="utf-8"))
        return f"{saved['at']} 那一回，{told(saved['op'], saved['rows'])}"
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, LookupError, TypeError):
        logger.warning("上一回在仓库里做到哪了读不出来", exc_info=True)
        return ""


# ---- 一只一只做 ----

@dataclass(frozen=True)
class Step:
    act: str                            # 看、点、按键、让开（鼠标挪到角上），还有 LOCK、LET_GO
    note: str = ""                      # 正在做什么，给用户看；只是再看一眼的没有
    at: tuple = ()                      # 点哪里，0–1
    key: str = ""


LOOK, ASIDE = Step("看"), Step("让开")
WATCH = Step("看", "看做成了没有")       # 每看一眼都说一声，作业就每眼留一张图：说不清成没成的时候有图可对


class _Stop(Exception):
    """整批停下。stay：画面上有没弄清的东西，就停在那里，不替用户退出来。"""

    def __init__(self, why, stay=False):
        super().__init__(why)
        self.stay = stay


def _at(spot):
    return round(spot[0] / 1920, 4), round(spot[1] / 1080, 4)


def _plain(one):
    return {name: value for name, (value, _) in one.cells().items()}            # 把握每眼会差一点，只比读到了什么


class Walk:
    """照清单走一趟。steps() 走完以后：rows 是每一只怎么样了，end 是中途停下的缘故，stay 是画面还停在半路。"""

    def __init__(self, sheet, box, ocr, boxes, icons=None, save=lambda notes: None, nonce=""):
        """box 是本机清单（store.Store）：每次动手前拿它再问一遍，点开看到的也记回去。ocr(一小块) 返回连起来的字，boxes(一块) 返回一块一块的字。
        save(做到哪了)：落盘，存不下抛 OSError。nonce：放生的那张确认的编号，过了 plan.accept 的才在本机清单里记着。"""
        if sheet.op not in DOES:
            raise ValueError(f"还不会做这种清单：{sheet.op}")
        self.passed = sheet.op == "lock" or box.used(nonce)
        self.sheet, self.box, self.ocr, self.boxes, self.facts, self.icons, self.save = sheet, box, ocr, boxes, box.facts, icons, save
        self.items, self.pets = sorted(sheet.items, key=lambda item: (item.box, item.slot)), {pet.id: pet for pet in box.pets()}        # pets：动手之前的样子
        self.at, self.end, self.stay, self.nth = f"{datetime.now(BEIJING):%Y-%m-%d %H:%M:%S}", "", False, 0        # nth：正在做第几只
        self.rows = [dict(pet=item.pet, name=item.name, box=item.box, slot=item.slot, state=WAIT, why="") for item in self.items]
        self.frame, self.new = None, False
        self.since = 1                  # 上一下以后，从见到头一张新画面算起看了几眼。0 就是还没有动静，它理没理那一下不知道
        self.known, self.picked, self.full = {}, 0, {}          # 编号 → 点开核对时的总评、评级、资质；放生模式里选上了几只；第几间 → 按「确认放生」之前每一格有没有主

    def told(self):
        touched = {row["state"] for row in self.rows} & {DONE, HOT}
        return told(self.sheet.op, self.rows) + (f"游戏里还选着 {self.picked} 只，不想放就点右下角的叉退出来。" if self.picked and not touched else "")

    def text(self):
        """整件事怎么样了，直接给用户看。"""
        states, lock, kept = [row["state"] for row in self.rows], self.sheet.op == "lock", {}
        there, rest = states.count(THERE), states.count(WAIT)
        for row in self.rows:
            if row["state"] == KEPT:
                kept.setdefault(row["why"], []).append(row)
        return "".join((self.end, self.told(), f"本来就锁着的 {there} 只。" if there else "", *(f"{_places(rows)}没做：{why}。" for why, rows in kept.items()),
                        f"还有 {rest} 只没轮到。" if rest and lock else "", "要接着放，先再看一遍奇波仓库。" if DONE in states and not lock else ""))

    def steps(self):
        """生成器：给出一个 Step，收回做完以后的 (画面, 是不是新的一张)。"""
        try:
            if not self.passed or any(item.pet not in self.pets for item in self.items):
                raise _Stop(CHANGED if self.passed else "这张放生清单还没过最后那一关，没有动。")
            yield from self._mode(HOUSE)
            yield from (self._lock_all() if self.sheet.op == "lock" else self._release_all())
            yield from self._mode(HOUSE)
        except _Stop as stop:
            self.end, self.stay = str(stop), stop.stay
            if not self.stay:
                try:
                    yield from self._mode(HOUSE)            # 选上了还没放的，退出放生模式就不算了
                except _Stop:
                    self.stay = True

    def _mark(self, state, *which, why=""):
        for i in which:
            self.rows[i].update(state=state, why=why)
        try:
            self.save({"at": self.at, "op": self.sheet.op, "rows": self.rows})
        except OSError as error:
            if state == HOT:                    # 要点的那一下没记上，断了电就说不清了：不点
                for i in which:
                    self.rows[i].update(state=WAIT)
                raise _Stop("记不下做到哪了，没有再动。") from error
            logger.warning("做到哪了没存上：%s", error)

    def _may(self, item):
        """这一刻还能不能动它，能是空的。每次都重新问：做着的时候，用户可能在界面上标了「别动」。"""
        if self.sheet.op == "release":
            return rooms(plan.recheck(item, self.box).partition("：")[2])
        pet = next((one for one in self.box.pets() if one.id == item.pet), None)
        return "不在原来的格子里了" if pet is None or (pet.box, pet.slot) != (item.box, item.slot) else "你标了别动" if pet.pinned else ""

    def _learn(self, item, one, names=tuple(FIELDS)):
        """点开看清的记回本机清单，清单认成了另一只就返回假。没看清的不记：记了就成了「和出清单时不一样」。"""
        cells = {name: cell for name, cell in one.cells().items() if name in names and cell[1] >= SURE}
        return self.box.detail(item.box, item.slot, cells) == item.pet

    # ---- 看 ----

    def _shelf(self, slots=()):
        return read_shelf(self.frame, self.ocr, slots, self.facts, self.icons)

    def _here(self):
        """(哪种样子, 第几间)，认不出是 None。"""
        shelf = self._shelf()
        return shelf and (shelf.page, shelf.box)

    def _detail(self):
        return read.read_detail(self.frame, self.ocr, self.facts, self.icons, brief=True)

    def _words(self):
        return read_words(self.frame, self.boxes)

    def _look(self, step=LOOK):
        """画面停住的时候做的几下，缓过来会一起算：头一下没动静又点一下，第二下就落在下一屏上了。所以上一下还没见到动静，就不许再点。"""
        if step.act not in (LOOK.act, ASIDE.act):
            if not self.since:
                raise _Stop(STUCK, stay=True)
            self.since = 0
        self.frame, self.new = yield step
        self.since += bool(self.since or self.new)

    def _until(self, step, see, key=lambda seen: seen, still=None):
        """做一步，等 see() 连着两眼给出一样的，返回它；等不到是 None。key：只比这几样。
        still()：画面在动，却没反应，连着两眼都还是原来那样，才再做一次。会弹框的几下不给。"""
        for again in (still, None):
            yield from self._look(step)
            found = yield from self._wait(see, key)
            if found is not None or again is None or not self.since or (yield from self._wait(lambda: again() or None)) is None:
                return found

    def _wait(self, see, key=lambda seen: seen):
        """见到新画面以后看 LOOKS 眼还不行，就算等不到。鼠标停着的那一格会放大，认不出来：看几眼不行就先挪开。"""
        last, seen = None, 0
        for _ in range(4 * LOOKS):
            now = see()
            if now is not None and last is not None and self.since > 1 and key(now) == key(last):
                return now
            seen += self.since > 0
            if seen >= LOOKS:
                break
            last = now
            yield from self._look(ASIDE if seen == 4 else LOOK)
        return None

    def _agree(self, slots, wrong, step=LOOK, still=None):
        """做一步，等到连着两眼 wrong(这一眼) 都说没有不对。返回（最后一眼, 还有哪里不对）。"""
        got = [None, "看不清奇波小屋"]

        def see():
            shelf = self._shelf(slots)
            got[:] = shelf, wrong(shelf) if shelf else "看不清奇波小屋"
            return None if got[1] else shelf
        if (yield from self._until(step, see, lambda shelf: 0, still)) is None:
            got[1] = got[1] or "几眼看到的不一样"
        return got

    def _lost(self, why):
        """没等到该到的画面：看看是不是弹了框。认得的点「取消」，没见过的一下都不点。返回要抛的那个。"""
        if not self.since:
            return _Stop(STUCK, stay=True)
        words = self._words()
        if words.asking and not (words.no and any(one in words.text for one in KNOWN)):
            said = f"，上面写着「{words.said}」" if words.said else ""
            return _Stop(f"{why}：游戏弹出一个没见过的框{said}。软件没有点它，就停在那里，请你看一眼再选。", stay=True)
        if words.asking:
            yield from self._cancel(words)
            return _Stop(f"{why}：游戏问「{words.said}」，和清单对不上，软件点了「取消」。")
        said = next((one for one in REFUSED if one in words.text), "")
        return _Stop(f"{why}{f'，游戏说{said}' if said else ''}。", stay=self._here() is None)

    def _cancel(self, words):
        def still():
            now = self._words()
            return (now.said, now.no) == (words.said, words.no)
        if (yield from self._until(Step("点", "点「取消」", words.no), lambda: None if self._words().asking else self._here(), still=still)) is None:
            raise _Stop("点了「取消」，框还在。没有再动，请你看一眼。", stay=True)

    # ---- 走 ----

    def _mode(self, want):
        """换到平时的样子、放生模式。两个按钮在对面那一屏都是空地，没反应再点一次不碍事。"""
        for _ in range(3):
            here = yield from self._until(LOOK, self._here)
            if here is None:
                raise (yield from self._lost("看不清奇波小屋"))
            if here[0] == want:
                if want == HOUSE:
                    self.picked = 0             # 一退出放生模式，选好的就都不算了
                return
            spot, note = (read.SPOTS["release"], "进放生模式") if want == RELEASE else (read.SPOTS["leave_release"], "退出放生模式")
            yield from self._until(Step("点", note, _at(spot)), lambda: self._here() == (want, here[1]) or None)
        raise (yield from self._lost("换不到" + ("放生模式" if want == RELEASE else "小屋平时的样子")))

    def _to(self, box, want=HOUSE):
        """换到第几间。按一下，看到换了，再按下一下。小屋不是 want 那种样子，就是别人动过了。"""
        for _ in range(2 * read.BOXES):
            here = yield from self._until(LOOK, self._here)
            if here is None or here[0] != want:
                raise (yield from self._lost("看不清在第几间" if here is None else f"奇波小屋忽然{'退出' if want == RELEASE else '进'}了放生模式，不是软件点的"))
            at = here[1]
            if at == box:
                return
            to = at + (1 if box > at else -1)
            yield from self._until(Step("按键", f"换到第 {to} 间", key="d" if box > at else "a"), lambda: self._here() == (want, to) or None)
        raise (yield from self._lost(f"换不到第 {box} 间"))

    def _shown(self, item):
        """点开的正是那一间那一格，才返回右边读到的。锁要看两遍都说一样：read_detail 说的没锁只是没看到金锁，read_lock 要真看到一把没锁的。"""
        one = self._detail() if self._here() == (HOUSE, item.box) else None
        if one is None or one.slot != item.slot:
            return None
        shut = one["locked"] if one["locked"].sure >= SURE and one["locked"].value is read_lock(self.frame, self.icons).value else read.BLIND
        return replace(one, items=one.items | {"locked": shut})

    def _open(self, item):
        """点开一只：（右边读到的, 没看清什么）。要紧的几样都看清、连着两眼一样，后一样才是空的。"""
        yield from self._to(item.box)
        name, got = place(vars(item)), []

        def dim(one):                           # 放生的，清单上看清过的每一样都要再看清。右边那一页上本来就读不到的几样除外
            pet, seen = self.pets[item.pet], one.cells() if self.sheet.op == "release" else ()
            had = [part for part in seen if part not in rules.MAYBE and pet.cell(part).read_clear]
            return [part for part in dict.fromkeys((*MUST, *had)) if one[part].sure < SURE]

        def see():
            one = self._shown(item)
            got[:] = [one] if one else got
            return one if one and not dim(one) else None
        one = yield from self._until(Step("点", f"点开{name}", read.spot(item.slot)), see, _plain, lambda: not got and self._here() == (HOUSE, item.box))
        if one:
            return one, ""
        shelf = self._shelf((item.slot,))
        here = shelf and (shelf.page, shelf.box) == (HOUSE, item.box)
        if here and shelf.cells[item.slot].taken.value is False:
            raise _Stop(f"{name}那一格现在是空的。{CHANGED}")
        if not here or not got or self._words().asking:
            raise (yield from self._lost(f"没能点开{name}"))
        parts = "、".join(FIELDS[part].label for part in dim(got[0]))
        return got[0], f"{parts}没看清" if parts else "几眼读到的不一样"

    def _stranger(self, item, one):
        """点开的这只和清单上的哪里不一样，看清的每一样都比；都一样是空的。上锁的不比锁：可能用户自己先锁上了。"""
        for name, (value, sure) in one.cells().items():
            voices = self.pets[item.pet].cell(name).voices
            if sure >= SURE and voices and tidy(name, value) not in voices and (name, self.sheet.op) != ("locked", "lock"):
                return f"{FIELDS[name].label}和清单上的不一样"
        return ""

    # ---- 上锁 ----

    def _lock_all(self):
        """每只的锁只点一下。没看到锁上的，别的都做完了再回来看一眼：服务器慢的，那时候该好了。还没锁上也不再点：先前那下要是这时候才到，再点就又打开了。"""
        for state in (WAIT, HOT):
            for i, item in enumerate(self.items):
                if self.rows[i]["state"] == state:
                    self.nth = i + 1
                    yield from self._lock(i, item, state == HOT)
                    states = [row["state"] for row in self.rows]
                    if states.count(HOT) > 1 and DONE not in states:
                        raise _Stop("点了两只的锁，都看不出锁没锁上，先停下了。")

    def _lock(self, i, item, hot):
        """LOCK 的唯一出口。点之前要两张新的画面：点开的还是它，右边的大锁、格子上的小锁都说没锁。hot：先前点过了，这回只看，不点。"""
        name = place(self.rows[i])
        one, why = yield from self._open(item)
        if not why and (why := self._stranger(item, one)):
            seen = Pet(0, item.box, item.slot, cells={part: Cell(*cell) for part, cell in one.cells().items()})
            if clash(self.pets[item.pet], seen, self.facts):            # 不会是它长大了、升了级：仓库整理过
                raise _Stop(f"{name}那一格上现在是另一只，{why}。{CHANGED}")
        why = why or self._may(item)
        if why or hot and not one["locked"].value:
            self._mark(KEPT, i, why="点过锁，没看到锁上" if hot else why)
            return
        if one["locked"].value:
            self._mark(DONE if hot else THERE, i)
            self._learn(item, one, ("locked",))
            return
        self._mark(HOT, i)
        self.since = 0                          # 落盘可能停了一阵：重新等新画面，连着两张都还是它、都看得见一把没锁的锁，才点

        def ready():
            again = self._shown(item)
            return self.new and again is not None and again["locked"].value is False and not self._stranger(item, again) or None
        if (yield from self._wait(ready)) is None:
            self._mark(WAIT, i)
            raise (yield from self._lost(f"要点{name}的锁，画面变了"))
        yield from self._look(Step(LOCK, at=_at(BIG_LOCK)))
        yield from self._look(WATCH)

        def shut():
            now = self._shown(item)
            return now if now and now["locked"].value else None
        if now := (yield from self._wait(shut, lambda seen: 0)):
            self._mark(DONE, i)
            self._learn(item, now, ("locked",))
        elif not self.since or self._words().asking:
            raise (yield from self._lost(f"点了{name}的锁"))

    # ---- 放生 ----

    def _release_all(self):
        """平时的样子下逐只核对，进放生模式逐只选上，一间一间再看一遍，按「确认放生」、单子对得上才放，再看那几格是不是空了。"""
        for i, item in enumerate(self.items):
            self.nth = i + 1
            one, why = yield from self._open(item)
            why = why or self._stranger(item, one) or ("" if self._learn(item, one) else "认成了另一只")
            if why or (why := self._may(item)):
                raise _Stop(f"{place(self.rows[i])}和清单对不上：{why}。")
            self.known[item.pet] = {name: one[name].value for name in ("score", "grade", "aptitude")}
        yield from self._mode(RELEASE)
        for i, item in enumerate(self.items):
            self.nth = i + 1
            yield from self._choose(item)
        self.nth = 0
        yield from self._look_over()
        yield from self._let_go()
        yield from self._after()

    def _other(self, item, cell, picked=False):
        """格子上这只不是刚才点开核对过的那只，说哪里不对；是它就是空的。picked：已经选上了，上面盖着记号，看不清的不算不对，读出来的还是要对。"""
        was, sid, kinds = self.known[item.pet], self.pets[item.pet].known("species"), {one for one, _ in cell.kinds}

        def dim(seen):
            return seen.value is None if picked else seen.sure < SURE
        for right, why in ((cell.taken.value is True, "没看到奇波"), (cell.score.value == was["score"], "总评对不上"),
                           (cell.grade.value == was["grade"] or picked and dim(cell.grade), "评级对不上"),
                           (cell.aptitude.value == was["aptitude"] or picked and dim(cell.aptitude), "资质对不上"),
                           (sid in kinds and (dim(cell.species) or cell.species.value == sid) or picked and not kinds, "不是那一种"),
                           (not cell.dyed.value, "是异色的"), (cell.locked.value is False or picked and dim(cell.locked), "上了锁，或者没看清锁没锁"),
                           (cell.tag.value == "" or picked and dim(cell.tag), f"底下写着「{cell.tag.value or '看不清的字'}」")):
            if not right:
                return why
        return ""

    @staticmethod
    def _count(shelf, box, count):
        """放生模式里在不在那一间、是不是正好选着这么多，不对的说哪里不对。"""
        if (shelf.page, shelf.box) != (RELEASE, box):
            return f"不在放生模式的第 {box} 间"
        return "" if shelf.count == count else "看不清选了几只" if shelf.count is None else f"游戏写着选了 {shelf.count} 只，应该是 {count} 只"

    def _choose(self, item):
        """在放生模式里选上一只。点之前那一格要和刚才点开核对过的一样；点完「已选」正好多一只、那一格左上角也出来「－」，才算选上。"""
        yield from self._to(item.box, RELEASE)
        n, name, slot = self.picked, place(vars(item)), item.slot

        def bare(shelf):
            return self._count(shelf, item.box, n) or ("" if shelf.minus[slot] is False else "它已经选着了，或者看不清选没选")
        _, why = yield from self._agree((slot,), lambda shelf: bare(shelf) or self._other(item, shelf.cells[slot]))
        if why := why or self._may(item):
            raise (yield from self._lost(f"要选{name}的时候，{why}"))
        self.picked += 1

        def missed(shelf):
            return self._count(shelf, item.box, n + 1) or ("" if shelf.minus[slot] else "没看到选上的「－」")

        def still():                            # 游戏没理那一下：还是选着那么多，那一格也没有「－」，再点一次不会点掉
            shelf = self._shelf((slot,))
            return shelf is not None and not bare(shelf)
        _, why = yield from self._agree((slot,), missed, Step("点", f"选上{name}", read.spot(slot)), still)
        if why:
            raise (yield from self._lost(f"点了{name}，{why}"))

    def _look_over(self):
        """按「确认放生」之前，选了的每一间再看一遍：还是那几只，都选着，没锁、没有记号，一共也正好这么多。"""
        yield from self._look(ASIDE)
        for box in sorted({item.box for item in self.items}, reverse=True):
            yield from self._to(box, RELEASE)
            mine = [item for item in self.items if item.box == box]

            def odd(item, shelf):
                why = self._other(item, shelf.cells[item.slot], True) or ("" if shelf.minus[item.slot] else "没有选着")
                return why and place(vars(item)) + why

            def wrong(shelf, box=box, mine=mine):
                return self._count(shelf, box, len(self.items)) or next(filter(None, (odd(item, shelf) for item in mine)), "")
            shelf, why = yield from self._agree([item.slot for item in mine], wrong)
            if why:
                raise (yield from self._lost(f"按「确认放生」之前又看了一遍，{why}"))
            self.full[box] = shelf.full

    def _not_ours(self, words, scores):
        """弹出来的单子是不是正好就是清单上这几只，不是的说哪里不对。单子照第几间、第几格排，所以总评要一个挨一个都一样。"""
        want = tuple(self.known[item.pet]["score"] for item in self.items)
        if odd := next((one for one in WARNS if one in words.text), ""):
            return f"游戏提醒说「{words.said}」" if words.said else f"游戏提醒里写着「{odd}」"
        if scores != want:
            return f"单子上看到 {len(scores)} 只，清单是 {len(want)} 只" if len(scores) != len(want) else "单子上的总评和清单对不上"
        return "" if words.yes[0] > words.no[0] + .05 and abs(words.yes[1] - words.no[1]) < .03 else "两个按钮的位置不对劲"

    def _let_go(self):
        """LET_GO 的唯一出口。弹出来的单子上正好是这几只、没有多余的提醒，才点「确认」，只点一下。"""
        yield from self._look(Step("点", "按「确认放生」", _at(CONFIRM)))           # 只点一次：框弹出来以后，这一处说不定就是它的「确认」

        def final():
            words = self._words()
            return (words, read_sheet(self.frame, self.ocr)) if FINAL in words.text and words.no and words.yes else None

        def same(seen):
            return seen[1], *(round(v, 2) for v in seen[0].no + seen[0].yes)
        seen = yield from self._wait(final, same)
        if seen is None:
            raise (yield from self._lost("按了「确认放生」，没看到要放哪几只的单子"))
        why = self._not_ours(*seen) or next(filter(None, map(self._may, self.items)), "")
        if why or not PROVEN:
            yield from self._cancel(seen[0])
            raise _Stop(f"最后那张单子和清单对不上：{why}。软件点了「取消」。" if why else "最后那张单子和清单一只不差。放生还没开放，走到这里先点「取消」。")
        everyone = range(len(self.items))
        self._mark(HOT, *everyone)
        yield from self._look()                 # 落盘可能停了一阵，再看一眼还是不是它
        if (now := final()) is None or same(now) != same(seen):
            self._mark(WAIT, *everyone)
            raise (yield from self._lost("要点「确认」的时候画面变了"))
        yield from self._look(Step(LET_GO, at=now[0].yes))

    def _after(self):
        """点过以后数那几间少了谁。正好少了那几格，才算放掉、才记账；多了少了、看着还在的，都只说没看清，不说没放：服务器慢的时候，过一会儿才空。"""
        yield from self._settled()
        yield from self._look(ASIDE)
        for box in sorted({item.box for item in self.items}):
            yield from self._to(box)
            mine = {item.slot: i for i, item in enumerate(self.items) if item.box == box}

            def gone(mine=mine, box=box):
                shelf = self._shelf(tuple(mine))
                less = shelf and shelf.box == box and {slot for slot, there in shelf.full.items() if there is False and (slot in mine or self.full[box][slot])}
                return less == set(mine) or None
            if (yield from self._wait(gone)):
                self._mark(DONE, *mine.values())

    def _settled(self):
        """等单子收起来、看到「获得」、点空白处关掉、小屋回到平时的样子：连着两眼都是，才算放完了。
        录像上单子一收起来，小屋会先露一下面（三分之一秒），再出「获得」：没见过「获得」的那几眼不算。"""
        good, prized = 0, False
        for turn in range(4 * LOOKS):
            yield from self._look(WATCH)
            words, here = self._words(), self._here()
            prize = self.since > 0 and ("获得" in words.text or "空白" in words.text)
            prized |= prize
            good = good + 1 if prized and not prize and not words.asking and here and here[0] == HOUSE else 0
            if good == 2:
                return
            if prize and "空白" in words.text and turn % 4 == 3:
                yield from self._look(Step("点", "点空白处关掉「获得」", _at(BLANK)))
        why = "单子还停在那里" if FINAL in words.text else "「获得」关不掉" if prized else "一直没看到「获得」"
        raise _Stop(f"点了最后那个「确认」，{why}。软件没有再点，请你看一眼。" if self.since else STUCK, stay=True)
