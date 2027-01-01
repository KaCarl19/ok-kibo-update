"""没招惹过的奇波：头上只有一块名牌（等级、圆标、名字），没有血条。这里记着每一块在哪个方向、叫什么、什么时候露面的。

找名牌（take）、认名字（read）都慢，各在自己的线程里做；打的循环只看它们留下的结果。认清了的隔一阵再对一眼。
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from threading import Lock

from .hud import fits_bar

RARE = "异色", "闪光", "星彩"        # 特殊奇波的名字前面带着这几个字（闪光的不带）。多一道保险：图标没亮，名字先认出来的也算
HINTS = "异色闪光星彩"              # 只认出其中一个字的，不敢说是，也不敢说不是
VIEW = 38.                  # 名牌离镜头正中这么多度以内，不会被两边的界面挡住
FRESH = .9                  # 这么久以内看到过，才算现在就在眼前
FORGET, AWAY = 3., 60.      # 镜头对着它、却这么久没看到，就忘掉；转开了没在看的记久一点
READ, READS = .3, 12        # 隔这么久再认一次名字；认这么多次还不行就不认了
ANEW = True                 # 漏看过一眼又露出来的名牌，要是刚挨过刀、多半倒了的那块，或者一下挪出去老远，就当新来的：露面时刻、名字从头算。ANEW 填假就是老样子，只有「看过几眼」从头数
WATCH_S = 1.5               # 露面以前往回看这么久：那边是不是一直对着、又一直没有它
STRUCK_S = .4               # 挥刀以后这么久以内最后一次看到的，算挨了那一刀：按下去约 0.2 秒才打到
HAZE = .3                   # 血条不见了这么久，那里还有一块像名牌的字：多半还是血条上的，也可能是刚冒出来的一只。不当成名牌记，可是先不挥。填很大的数就是老样子：不记，也照样挥
ODD, DIM = 2, 8             # 一块名牌的名字读到这么多遍日文、认了这么多遍还没读懂，就算看不懂（Heads.plain）：一遍可能是认错
CHECK = 2.5                 # 认清了的，隔这么久再对一眼：走着走着，两块名牌可能认混


def alike(name, text):
    """两串字有几成对得上，照顺序比。多出来的字也算没对上：有「浮蝶」，也有「小浮蝶」。"""
    row = [0] * (len(text) + 1)
    for a in name:
        before = 0
        for j, b in enumerate(text, 1):
            before, row[j] = row[j], before + 1 if a == b else max(row[j], row[j - 1])
    return row[-1] / max(len(name), len(text))


class Names:
    """单子上的奇波叫什么。名牌上的字小、又贴着背景，常认错一两个，所以和所有奇波的名字比，看最像哪一个。"""

    def __init__(self, wanted, every, anyone=False, first=(), big=()):
        """anyone：普通的都打，不挑种类。名字照样认：要知道它有多高，也要认得出「异色」「星彩」。
        first：普通的都打的时候，单子上的是哪几种，只专门去打它们；big：资料里本来就是精英的是哪几种。"""
        self.first, self.big = frozenset(first), frozenset(big)
        self.wanted, self.others, self.anyone = set(wanted), set(every) - set(wanted), anyone
        self.twins = any(alike(a, b) >= .6 for a in self.wanted for b in self.others)      # 有名字差不多的（冰灵仔、水灵仔）：全对的也要两次

    def hinted(self, text):
        """名字里是不是多出来一个 HINTS 里的字：可能是「异色」「闪光」「星彩」只认出一半。最像的那一种自己名字里就带着的（森彩灵蝶、小星喵）不算多出来。"""
        some = [c for c in HINTS if c in text]
        if not some:
            return False
        score = {name: alike(name, text) for name in self.wanted | self.others}
        best = max(score.values(), default=0.)
        near = [name for name, much in score.items() if much == best >= .5]
        return any(text.count(c) > min((name.count(c) for name in near), default=0) for c in some)

    def which(self, text):
        """是单子上的哪一种。"""
        return max(self.wanted, key=lambda name: alike(name, text), default="")

    def __call__(self, text):
        """认出来的字 → 2 就是单子上的，1 多半是，-1 多半是别的，-2 就是别的，0 说不准。"""
        mine, other = (max((alike(name, text) for name in names), default=0.) for names in (self.wanted, self.others))
        if mine > other and mine >= (.6 if self.anyone else .5):
            return 0 if self.hinted(text) else 2 if mine == 1 and not self.twins else 1
        return 0 if other <= mine or other < .6 else -2 if other == 1 else -1


@dataclass(slots=True)
class Head:
    """一只没招惹过的。"""
    way: float                      # 在哪个方向（度）。镜头转过多少也算进去，所以转开再转回来还认得是它
    x: float                        # 名牌最近一次在画面上哪里：横着是正中，竖着是上沿
    y: float
    born: float                     # 什么时候露面的
    seen: float                     # 最近一次看到
    pan: float = 0.                 # 那时候镜头转到多少度
    yes: int = 0                    # 几次认出来是单子上的、不是单子上的。拿得准的一次算两次
    no: int = 0
    name: str = ""                  # 最近认成单子上的哪一种
    named: str = ""                 # 认准了是哪一种：一遍全对，或者接连两遍认成同一种
    reads: int = 0
    read_at: float = -math.inf
    asked: int = 0                  # 为它按过几次锁定
    amiss: bool = False             # 想锁它，锁到别的身上去过：下回对得正一点再按
    asked_at: float = math.inf      # 旁边有单子外的，从什么时候起等着认准它的名字再锁
    dodged: int = 0                 # 没看到锁着它、旁边又有单子外的精英：绕开几回了
    balked: int = 0                 # 绕了几回还是不敢打，先放下过几回
    wait: float = -math.inf         # 先放下，到什么时候再来打它
    again: bool = False             # 前面走不过去，放下过一回了
    out: bool = False               # 够不着、字一直认不出来：不去管它了
    puzzled: float = 0.             # 对着它、字还没认出来，一共花了多久；上一次是什么时候
    puzzled_at: float = -math.inf
    hinted: bool = False            # 名字里认出过 HINTS 里的字：可能是特殊的，认不全也不能当成没认出来
    was: bool = False               # 认清过是单子上的。转了镜头、要从头再认的时候还留着，只许拿它决定接着走不走，不能拿来决定打不打
    rare: bool = False              # 上面看到过 SPECIAL，哪怕只有一眼：一直不打
    told: bool = False              # 名字认出来过，不管是哪一种：上面没写着异色、闪光、星彩
    tries: int = 0                  # 一共认过几次，从头再认也不清零
    soared: float = -math.inf       # 量出来飞得太高，最近一次是什么时候
    fell: bool = False              # 倒下了，或者换成血条了
    waived: bool = False            # 飞得太高，等过了、放过了它
    level: int = 0                  # 几级：接连两遍读得一样才算
    glimpsed: int = 0               # 上一遍读到的是几级
    clean: int = 0                  # 上面看过几眼、都没写着 SPECIAL。那一行在画面外面的那一眼不算
    veiled: bool = False            # 最近一眼，那一行在画面外面，或者压在界面底下
    odd: int = 0                    # 名字读到过几遍日文（Heads.plain）
    counted: bool = False           # 名字看不懂，已经报过数了（Heads.strange）
    size: float = 1.                # 名牌放大到几倍：走到跟前的才大于 1

    @property
    def ours(self):
        """是不是单子上的，还说不准是 None。认出过 HINTS 里的字的，要接连几遍都没有才算。"""
        return True if self.yes >= (5 if self.hinted else 2) and self.yes > 2 * self.no else False if self.no >= 2 and self.no > 2 * self.yes else None


def _side(x):
    """画面上这一列在镜头的哪边，度。横向视野按 90 度算，和 play.where 一样。"""
    return math.degrees(math.atan(x / 960 - 1))


def shift(olds, news, fits, low=0., high=0.):
    """镜头转了，画面上的会一起挪。olds、news 是前后两眼看到的：(在镜头哪边, 多高)，度和像素。返回一起往右挪了多少度、往下挪了多少最说得通：
    挪完以后每一个都对得上。low 到 high 是本来就该挪的度数，超出去的 fits(原来在哪边, 现在在哪边) 答应了才算。"""
    olds = olds[:8]                                 # 八只对得上就够说明问题了，再多只是算得慢
    ways = [(b - a, y - x, .1 if fits(a, b) else 1.) for a, x in olds for b, y in news if low - 8 <= b - a <= high + 8 or fits(a, b)]        # 自己转的知道转了多少，不会超出去多少
    return min(((min(max(0., low), high), 0., 1.), *ways), key=lambda way: abs(way[1]) / 60 + way[2] * max(0., low - way[0], way[0] - high) + sum(
        min(10., *(abs(a + way[0] - b) + abs(x + way[1] - y) / 5 for b, y in news)) for a, x in olds))[:2] if news else (0., 0.)


def assign(pairs, miss):
    """一个一个对上号，让加起来差得最少：就近挨个认的话，先认错一个，后面全串。
    pairs 是 (差多少, 第几个旧的, 第几个新的)，miss 是一个没对上算差多少。返回 {旧的: 新的}。
    旧的一个一个加进来：它可以占别人的，被占的再去占下一个，或者就不要了，挑一共多差得最少的那一路。不能一种一种试过去：十二只就要半秒，这期间手松不了键。"""
    cost, rows, whose = {(i, k): far for far, i, k in pairs}, {}, {}        # whose：新的 → 旧的
    for i, k in cost:
        rows.setdefault(i, []).append(k)
    for i in rows:
        reach, todo, ends = {i: (0., ())}, [i], []                          # reach：挤到了谁 → (一共多差多少, 一路上谁占了哪个)
        while todo:
            total, way = reach[j := todo.pop(0)]
            ends.append((total + miss, way))
            for k in rows[j]:
                more, other = total + cost[j, k], whose.get(k)
                if other is None:
                    ends.append((more, (*way, (k, j))))
                elif other != j and (more := more - cost[other, k]) < reach.get(other, (math.inf,))[0] - 1e-9:
                    reach[other] = more, (*way, (k, j))
                    todo.append(other)
        whose.update(min(ends, key=lambda end: end[0])[1])
    return {i: k for k, i in whose.items()}


def _apart(a, b):
    return abs((a - b + 180) % 360 - 180)


class Heads:
    def __init__(self, names=None, rare=lambda t, clue, place=None, clear=True: None, level=lambda level: None):
        self.names, self.rare, self.level = names, rare, level      # names 是空的：不挑，是谁都行。rare(t, 凭什么)：头上写着是特殊奇波，格式照 Lookout.clue；level(几级)：要打的那几只几级
        self.all, self.at, self.lock = [], -math.inf, Lock()        # 记着的每一只；看到哪一张画面了
        self.looks = deque(maxlen=60)                   # 最近每一眼：(什么时候, 镜头对着哪边)
        self.page = None                                # 等着认字的：(画面, 时刻, [(哪一只, 哪一块)])
        self.led_at = self.again_at = -math.inf         # 最近一次锁定可能正带着镜头转；最近一次说名字从头再认
        self.jumped_at = -math.inf                      # 最近一次锁着的可能倒了，锁定正换到下一只身上：镜头也在转，可还不知道是不是
        self.out_at, self.fallen = -math.inf, None      # 那一回星从哪一眼起不见的；可能倒了的是哪一只
        self.struck = None                              # 没看到锁着谁、照名牌打的，刚挨刀的是哪一块
        self.hazy_at = -math.inf                        # 最近一次看到血条不见了一阵、那里还有字是什么时候
        self.bars = ()                                  # 最近一秒看到的血条都在哪：(左边, 上边, 多宽, 什么时候, 哪种)
        self.others, self.mixed = [], False             # 认出来不是单子上的、可能是特殊奇波的、强得多的：[(哪一只, 什么时候)]；照资料这一处本来就混着别的种类
        self.pan, self.turns, self.began = 0., deque(maxlen=8), None        # 镜头一共转过多少度；最近几次转：(开始, 转完, 转之前, 转之后)；正转着的这次从什么时候开始
        self.high = ()                                  # 要打的里面个子高的是哪几种：名牌高高挂在头上，头又伸在身子前面
        self.limit = math.inf                           # 这么多级以上的不打
        self.plain, self.strange = None, lambda odd: None          # 日服打了汉化的才有：plain() 是刚认的那块名牌读懂没有（懂、是日文、说不准 None），strange(是不是日文) 报一只看不懂的。有它的时候，名字没读懂过的一律不打
        self.stirred_at = -math.inf                     # 最近一次挥刀、倒下一只是什么时候：那以后冒出来的都当新来的
        self.flagged = -math.inf, 0., 0.                # 最近一次看到 SPECIAL：哪一刻，写着它的血条、名牌在画面上哪里

    # ---- 打的循环里用 ----

    def turning(self, now):
        """要转镜头了：转完以前的画面，方向说不准，都不看。"""
        self.began = now

    def turned(self, degrees, now):
        with self.lock:
            self.turns.append((self.began, now, self.pan, self.pan + degrees))
            self.pan, self.began = self.pan + degrees, None

    def watched(self, head):
        """它露面以前那一会儿，镜头对着那边看过几眼、一共看了多久：那几眼里都没有它。"""
        seen = [at for at, pan in tuple(self.looks) if 0. < head.born - at <= WATCH_S and _apart(head.way, pan) <= VIEW - 8.]
        return len(seen), head.born - seen[0] if seen else 0.

    def true(self, off, t, since=math.inf):
        """量出来镜头比记着的多转了 off 度（负的是少转了）：照真的改。since 以后记下的那几只，方向是照错的算的，跟着挪。"""
        with self.lock:
            self.turns.append((t - .1, t - .1, self.pan, self.pan + off))
            self.pan += off
            for head in self.all:
                if head.seen > since:
                    head.way, head.pan = head.way + off, head.pan + off

    def fresh(self, t):
        """现在就在眼前的。"""
        return [head for head in self.all if t - head.seen <= FRESH]

    def here(self, t):
        """眼前的，不是单子上的、不去管的不算。"""
        return [head for head in self.fresh(t) if self.mine(head) is not False and not head.out and not self.extra(head)]

    def there(self, t):
        """记着的、该还在的有几只：镜头转开了没在看的算，对着的要刚看到过。不是单子上的、没认清的、不去管的不算。"""
        return sum(self.mine(head) is True and not head.out and not self.extra(head) and (t - head.seen <= FRESH or _apart(head.way, self.pan) > VIEW) for head in self.all)

    def under(self, star, t, unread=True):
        """锁定的星可能在谁身上，最像的排前面：名牌就在星的正上方。几只叠在一起时不止一个。
        个子高的头伸在身子前面将近两米，低头喝水的时候名牌只比星高一点、偏在一边；它的身子高，星不会落到画面下边去，在下边的是脚边另一只。unread：隔得远、又没认清的算不算，早知道锁着的是谁就不算。"""
        def over(head):
            wide, tall = (220, 480) if self.high and star[1] < 600 and (head.name in self.high or unread and head.ours is None) else (75, 360)
            return abs(head.x - star[0]) <= wide and 20 <= star[1] - head.y <= tall
        return sorted(filter(over, self.fresh(t)), key=lambda head: abs(head.x - star[0]))

    @property
    def free(self):
        """谁都行：不挑种类。"""
        return self.names is None or getattr(self.names, "anyone", False)

    def vague(self, head):
        """名字没读懂过：汉化没翻到的、认不出的，都可能是特殊奇波（「异色」「星彩」也读不出来）。平常的服没有这一样。"""
        return self.plain is not None and not (head and head.told)

    def extra(self, head):
        """单子外的。普通的都打，是说碰着了没关系：不专门去找它，也不算在打倒的只数里。名字还没认准的不算。"""
        return bool(head and head.named and self.free and self.names.first and head.named not in self.names.first)

    def mine(self, head):
        """这一只能不能打，说不准是 None。谁都行的时候，只有名字里认出过 HINTS 里的字的说不准：可能是特殊的，要接连几遍都没有才算。比队伍强太多的，是哪种都不打。"""
        if head and head.rare:
            return False
        if head and max(head.level, head.glimpsed) >= self.limit:
            return False if head.level >= self.limit else None          # 只读到过一遍的，等再读一遍
        return self.free and not (head and (head.hinted or self.vague(head))) or (head.ours if head else None)

    def unread(self, t, near=0.):
        """眼前还有没有名字没认清的。认过几次都不行的不算。不挑种类的，每一块认出过一遍就行：是哪种都打，可得先看过上面没写着异色、闪光、星彩；认出过其中一个字的，等它说清楚。"""
        if self.free:
            return self.names is not None and any(head.size >= near and head.tries < (READS if head.hinted else 5) and (not head.told or self.mine(head) is None) for head in self.fresh(t))          # near：只管名牌有这么大的
        return any(head.ours is None and head.reads < 5 for head in self.fresh(t))

    def again(self, t, *some):
        """名字从头再认一遍：some 里的，不说就是眼前的每一只。"""
        with self.lock:
            self.again_at = t
            for head in some or self.fresh(t):
                head.yes = head.no = head.reads = 0
                head.read_at = -math.inf

    def newest(self, t):
        """眼前最晚露面的那只是什么时候露面的。"""
        return max((head.born for head in self.fresh(t)), default=-math.inf)

    def pure(self, t):
        """这几秒旁边露过面的全是要打的，也没有哪只别的种类说不准这会儿在哪。刚倒下的那只不算。"""
        return not self.free and all(head.ours for head in self.all if head is not self.fallen and t - head.seen <= FORGET) and not self.lurking(t)

    def missing(self, x, y, t):
        """锁着的倒了，镜头正转向下一只，转了多少说不准，(x, y) 冒出来一条血条：是转了以后就在这里又看到的那块名牌的，不然就是转以前还在、以后没再看到的那几只里的一只。
        从记着的里面拿出来返回，没有是 None。这几秒旁边露过面的全是要打的才算。后一种说不准是哪一只，当新来的，先看清两秒。"""
        with self.lock:
            some = [head for head in self.all if head.ours and head is not self.fallen] if self.pure(t) else []
            here = [head for head in some if head.seen >= self.out_at and math.dist((head.x, head.y), (x, y)) <= 80]
            away = [head for head in some if head.seen < self.out_at and (t - head.seen <= FORGET or _apart(head.way, self.pan) > VIEW)]
            head = max(here or away, key=lambda one: one.seen, default=None)
            if head and not here:
                head.born = t
            self.all = [one for one in self.all if one is not head]
            return head

    def drop(self, head, t):
        """这一只倒了，不再记着它。"""
        with self.lock:
            if head is not None:
                head.fell = True
            self.all = [one for one in self.all if one is not head]

    def steady(self, t, within=FRESH):
        """位置还作数的：刚看到过，而且看到以后镜头没转过。差一两度的不算转：锁着谁的时候，镜头一直跟着它微微地转。"""
        return [head for head in self.all if head.seen >= max(t - within, self.led_at) and _apart(head.pan, self.pan) < 1.5]

    def dubious(self, x, y, t, wide):
        """这条血条会不会是可能特殊的、强得多的那只的：它的名牌刚才就在这附近，横着差不到 wide 个像素。"""
        return any(self.mine(head) is not True and abs(head.x - x) <= wide and abs(head.y - y) <= 160 for head in self.fresh(t))

    def foreign(self, head):
        """这一块认出来过是别的种类，后来也没改口。"""
        return head is not None and self.mine(head) is not True and any(head is one for one, _ in self.others)

    def lurking(self, t):
        """这一分钟里认出过的别的种类，有没有这会儿说不准在哪的：新冒出来的血条可能就是它。名牌还好端端立在眼前的不会是。"""
        there = [head for head in self.steady(t, .3) if head.seen >= self.at]
        return self.mixed or any(t - at < 60 and self.mine(head) is not True and not any(head is one for one in there) for head, at in self.others)

    def gone(self, x, y, t, wide=True):
        """这里的这只倒下了，或者被招惹了、改顶着一条血条。返回它，没记着是 None。换成血条时还在头顶上，横竖差不了几十个像素；wide：旁边只有要打的，远一点也算。
        旁边还有一块差不多近的、种类又不一样，说不准是哪一只的，就当名字没认清。"""
        with self.lock:
            near = sorted(((math.dist((head.x, head.y), (x, y)), head) for head in self.steady(t) if head.seen < t), key=lambda pair: pair[0])         # 同一张画面上名牌还在的，不会已经换成了血条
            close = near and near[0][0] <= 80 + 60 * (t - near[0][1].seen)
            pure = wide and (self.free or self.pure(t))
            if not (close or pure and near and near[0][0] <= 160):
                return None
            head, *rivals = [head for far, head in near if far < near[0][0] + 45]
            if not close:                   # 旁边只有要打的，那它也是它们里的一只；可说不准是哪一只，当新来的，先看清两秒
                head.born = t
            if any(one.ours is not head.ours for one in rivals):
                for one in (head, *rivals):         # 旁边那块也跟着说不准：它多半马上也要变成血条
                    one.yes, one.no, one.was = 0, 0, False
            head.fell = True
            self.all = [one for one in self.all if one is not head]
            return head

    def look(self, frame, one, t, reader):
        """这条血条、这块名牌上面写没写着 SPECIAL。写着就说出去，返回真；没有是假；那一行在画面外面、看不到的是 None。只看到这一眼、马上又让树枝挡住的也要记着：一分钟里新冒出来、说不准是谁的血条，都可能是它。"""
        if got := (seen := reader.special(frame, one)):
            bar = hasattr(one, "box")
            x, y, wide = ((one.box[0] + one.box[2]) / 2, one.box[1], one.box[2] - one.box[0]) if bar else (one.x + 22 * one.size, one.y, 125 * one.size)
            score, at, *_ = got
            self.rare(t, ("SPECIAL", score, at, frame, got), (bar, (at[0] - x) / wide, (at[1] - y) / wide), getattr(got, "clear", False))
            with self.lock:
                self.flagged = t, x, y
                self._other(Head(self.pan + _side(x), x, y, t, t, self.pan, hinted=True, rare=True), t)
        return None if seen is False else bool(got)

    # ---- 别的线程里做 ----

    def take(self, frame, t, reader):
        """看一张画面：名牌都在哪。"""
        if self._pan(t) is None:
            return
        tags = reader.tags(frame)
        said = [((tag.x + 22 * tag.size, tag.y), self.look(frame, tag, t, reader)) for tag in tags or ()]
        marked, veiled = [at for at, one in said if one], [at for at, one in said if one is None]
        pan = self._pan(t)                          # 找名牌的这一会儿里可能正好转了
        if tags is None:
            return
        with self.lock:
            if pan is not None:
                gaps = [self._over_bar(tag, t) for tag in tags]
                self.hazy_at = t if any(gap is not None and gap >= HAZE for gap in gaps) else self.hazy_at
                self.page = frame, t, self._match([tag for tag, gap in zip(tags, gaps) if gap is None], t, pan)
            for head in self.all if pan is not None else ():
                if head.seen == t:
                    head.veiled = (head.x, head.y) in veiled
                    head.clean += not head.veiled           # 那一行看不到的，不是看过了没有
            if marked:
                self._suspect(marked, t)

    def _suspect(self, marked, t):
        """上面看到过 SPECIAL 的那几块：从头认，接连几遍都清清楚楚、上面没有，才又算普通的。对不上是哪一块的，眼前的每一块都算。"""
        some, self.again_at = [head for head in self.all if head.seen == t and (head.x, head.y) in marked], t
        for head in self.fresh(t):
            head.read_at = -math.inf                # 别的也马上再认一遍：锁着的那只要重新看清才算看过
            if len(some) < len(marked) or any(head is one for one in some):
                head.hinted, head.yes, head.no, head.reads, head.tries, head.was, head.clean = True, 0, 0, 0, 0, False, 0
                head.rare |= any(head is one for one in some)

    def _over_bar(self, tag, t):
        """血条上面也写着「Lv.」。血条闪一下没认出来的那一眼，它看着就像一块没名字的名牌：一秒内有过血条的地方不算，字的大小要和血条配。在血条的哪里和 hud.plates 一样，放宽一些。
        返回那条血条多久没看到了，不在血条上的是 None。"""
        return min((abs(t - seen) for x, y, wide, seen, kind in self.bars if abs(t - seen) < 1. and -.1 * wide <= tag.x - x <= .7 * wide and 0. <= y - tag.y <= .45 * wide and fits_bar(tag, wide, kind)), default=None)

    def read(self, reader, ocr):
        """还没认清的挑一块认。认字要等别的线程认完整屏的字，会等上一秒，所以和找名牌分开做：旁边冒出来一只，不能晚一秒才知道。"""
        (frame, t, unread), self.page = self.page or (None, 0., ()), None
        if not unread:
            return
        head, tag = min(unread, key=lambda pair: (self.free and pair[0].told and pair[0].reads > 0,          # 认出过的让一让；刚说了从头再认的不让，不然锁着的那只排在旁边几块怎么都认不出的后面，一等好几秒
                                                  pair[0].ours is not None, abs(pair[0].x - 960)))
        level, text = reader.label(frame, tag, ocr)
        plain = self.plain is None or self.plain()
        head.tries += 1
        head.level, head.glimpsed = level if level and level == head.glimpsed else head.level, level or head.glimpsed
        if self.names and self.names.hinted(text):
            head.hinted, head.yes, head.was = True, 0, False
            self._other(head, t)
        if any(word in text for word in RARE):
            head.read_at = t
            return self.rare(t, ("名字", None, (round(head.x), round(head.y)), frame))        # 不算认清了：过一会儿再认一遍，两遍都是才下结论
        says = self.names(text) if self.names and text and plain else 0         # 没读懂的，换字换出来像哪一种也不算
        with self.lock:
            if t < self.again_at:
                return                              # 认的这一会儿里说了要从头再认：这是那以前的画面，不算数
            head.reads, head.read_at, head.told = head.reads + 1, t, head.told or says != 0
            head.odd += plain is False
            lost = self.vague(head) and not head.counted and (head.odd >= ODD or head.reads >= DIM)
            if lost:
                head.counted = True
                head.hinted |= head.odd >= ODD          # 真是日文的，和「异」「闪」只认出一半的一样待：旁边说不准是谁的血条也不碰
            if head.ours is not None and says and (says > 0) != head.ours:
                head.yes = head.no = 0              # 和原来认的不一样：多半换了一只，从头再认
            head.yes, head.no = head.yes + max(0, says), head.no + max(0, -says)
            head.was = bool(head.ours) or head.was and says >= 0
            if says > 0:
                name = self.names.which(text)
                head.named, head.name = name if says > 1 or name == head.name else head.named, name
        if head.ours is False or head.level >= self.limit or lost and head.hinted:
            self._other(head, t)
        if lost:
            self.strange(head.odd >= ODD)
        if level and (head.ours or self.free):
            self.level(level)

    def _other(self, head, t):
        self.others = [*(row for row in self.others if row[0] is not head and t - row[1] < 60), (head, t)]

    def _pan(self, t):
        """这张画面是镜头转到多少度时截的；正在转的那几张是 None。"""
        if self.began is not None and t >= self.began - .02:
            return None
        turns = tuple(self.turns)
        for began, ended, before, after in reversed(turns):
            if t > ended + .06:
                return after
            if t >= began - .02:
                return None
        return turns[0][2] if turns else self.pan

    def _match(self, tags, t, pan):
        """这一眼的名牌对上记着的，返回还要认名字的 [(哪一只, 哪一块)]。先看一起挪了多少，再一块一块对，不然挨着的会对串。"""
        ways, led = [pan + _side(tag.x + 22 * tag.size) for tag in tags], t - max(self.led_at, self.jumped_at) < 1.
        kept, unread = [head for head in self.all if t - head.seen <= (FORGET if _apart(head.way, pan) <= VIEW else AWAY)], []
        fresh = [head for head in kept if t - head.seen < .7]
        drag = pan - max(fresh, key=lambda head: head.seen).pan if fresh else 0.        # 镜头是绕着人转的：远的不动，挨着人的会跟着它转过去这么多
        low, high = (min(0., drag), max(0., drag)) if abs(drag) <= 40 else (0., 0.)
        stays = lambda head: any(_apart(way, head.way) < 8 and abs(tag.y - head.y) < 60 for way, tag in zip(ways, tags))
        olds = [head for head in fresh if not led or head is not self.fallen or stays(head)] or fresh          # 锁着的刚倒下，它的名牌没了：先拿别的去对，不然左边那只转到了正中，会当成它
        moved, lift = shift([(head.way, head.y) for head in olds], [(way, tag.y) for way, tag in zip(ways, tags)], lambda a, b: led and abs(b - a) < 45, low, high)
        if led and moved:                               # 是锁定带着镜头转的，不是它们自己在动
            self.turns.append((t, t, self.pan, self.pan - moved))
            self.pan, pan, ways, moved = self.pan - moved, pan - moved, [way - moved for way in ways], 0.
        pairs = []
        for i, head in enumerate(kept):
            for k, (tag, way) in enumerate(zip(tags, ways)):
                near = t - head.seen < .7
                gap, wait, y = (way - head.way + 180) % 360 - 180, min(.5, t - head.seen), abs(head.y + near * lift - tag.y)
                out = max(0., min(low, moved) - gap, gap - max(high, moved)) if near else abs(gap)
                if out <= 6 + 12 * wait and y <= 130 + 400 * wait:
                    pairs.append((out + abs(gap - moved) + y / 5, i, k))          # 镜头左右转的时候高低不变
        whose = {k: kept[i] for i, k in assign(pairs, 40.).items()}         # 第几块 → 哪一只
        for k, (tag, way) in enumerate(zip(tags, ways)):
            x = tag.x + 22 * tag.size
            if (head := whose.get(k)) is not None:
                if t - head.seen > .5 or head.seen < self.at and math.dist((head.x, head.y), (x, tag.y)) > 160:         # 不见了一阵，或者漏看一眼、再露出来已经挪了一大截：可能是另一只正好在这里冒出来，上面写没写 SPECIAL 从头看
                    head.clean = 0
                if ANEW and head.seen < self.at and (head is self.fallen or (head is self.struck or max(head.size, tag.size) >= 1.) and head.seen < self.stirred_at + STRUCK_S or math.hypot(17. * _apart(head.way, way), head.y - tag.y) > 160):          # 漏看过一眼的里面，刚挨了刀、多半倒了的那块（一刀会带到旁边的，就在刀口边上的都算），一下挪出去老远的（照方向比，一度十七像素：镜头转过去的不算它自己挪）：露面时刻、名字也从现在算。特殊的正好冒出来，顶替了它，等的两秒就算在别人头上了
                    head.born, head.told, head.clean, head.odd, head.counted = t, False, 0, 0, False
                    head.yes = head.no = head.reads = 0
                    head.read_at = -math.inf
                head.way, head.x, head.y, head.seen, head.pan, head.size = way, x, tag.y, t, pan, tag.size
            else:
                kept.append(head := Head(way, x, tag.y, t, t, pan, size=tag.size))
            if (head.reads < READS and t - head.read_at >= READ if head.ours is None or head.level < self.limit <= head.glimpsed else t - head.read_at >= CHECK) if self.names else head.reads < 2:       # 谁都行的只读等级，两遍一样才算数
                unread.append((head, tag))
        self.all, self.at = kept, t
        self.looks.append((t, pan))
        return unread
