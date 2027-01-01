"""没在打的时候，自己挨打了没有：站着等重生、走路、问话、停着的时候，每看一眼就问一次。只看读好的数，不碰画面，不碰键鼠。约定见 docs/spec/hunt.md「挨打就还手」。

三样凭据，各自就算数：
- 自己掉了一口血：一口就少了 BIG 个百分点以上；或者少了一点（SMALL），平了一阵，又少了一点。隔 SURE_S 再看还是少的才算。
  12 月 30、31 日 36 趟记录里的 208 口，七成只掉一个百分点，隔两三秒一口（低的那几级就是这样咬人），只认大口的多半认不出来。
  烧着、中毒、饿着是一点一点匀着掉的，不算；从高处落地的那一下不算。
- 技能栏少了一格（BattleHud.engaged）：游戏自己说这一位在打。上一场刚打完的那两秒还没变回来，不算。
- 站着没动，一条血条越来越大、到了跟前，又亮了预警：冲着我来的。别人在旁边打的那只也顶着血条、也亮预警，可它不会朝我走过来，光有一样不算。
左边挂着的掉落、画面说「在打」都不看：那两样分不出是谁在打。
"""
from __future__ import annotations

import math

BIG, SMALL = 2.5, .9            # 一口至少掉百分之几；小口的，至少要有这么多（血条读得准到一个百分点）
SLOW_S, DRIP = 1., 1.           # 两眼隔了这么久以上，中间怎么掉的没看见：一秒再多要这么多，才当是一口
ONE_S, APART_S, PAIR_S = .8, 1.3, 12.          # 血条是滑下去的，这么久以内的几截是同一口；两小口之间至少平这么久（一秒一下的是烧着、中毒），隔得再久就不连着算
HUGE, HUGE_S, UNDO_S = 15., 2., 3.              # 一下少了这么多的，隔这么久还是少的才算：升级的时候右边那条小血条会滑到四成，一秒半以后才回满，人一点没伤（20261230_071853 第 22 场，几趟里七回）；记成一口以后，这么久以内又回到原来那么多的，是看错了
DRAIN_S = 10.                   # 最近这么久掉了多少（drain）：流程拿来算走不走得掉
SURE_S = .1                     # 少了一截以后，隔这么久再看还是少的才算：一眼读错不算，特效盖住也常常连着错两张
GAP_S = 4.                      # 两眼隔了这么久（开过地图、飞过），从头比
HOT_S = 3.                      # 一口咬下去，这么久以内都算正在挨打
AFTER_S = 2.                    # 上一场收手以后，技能栏要一秒上下才变回来：这么久以内不拿它说事
NEAR, GREW = 22., 1.25          # 血条上的圆标到这么多像素就在跟前了（play.NEAR）；三秒里大了这么多倍，是在朝我走
STILL_M = 1.                    # 人自己挪了这么远的，血条变大可能是我走过去的
BITE, BAR, RUSH = "自己在掉血", "技能栏是在打的样子", "有一只顶着血条冲着我来"


class Blows:
    """一双眼睛一个。take() 喂一眼，返回凭哪一样说挨打了，没有是空的。wary：少过一点血、还说不准，叫人这一阵看勤一点。"""

    def __init__(self):
        self.lost, self.undo = [], None         # 最近十秒掉的 [(几时, 多少)]；最近记的那一口 (几时, 原来的血)
        self.who, self.last, self.doubt, self.bites = None, None, None, []         # 看的是几号位；最近一眼 (时刻, 血)；刚少了一截、还没再看一眼的 (时刻, 原来, 至少要少多少)；最近几口 [几时, 少了多少]
        self.bit, self.calm_at, self.dropped, self.wary, self.bars, self.lit = -math.inf, -math.inf, -math.inf, False, [], -math.inf

    def calm(self, t):
        """刚打完一场：前面挨的都算在那一场里，从这里重新看。"""
        self.bit, self.calm_at, self.dropped, self.bars, self.lit, self.doubt, self.bites, self.undo = -math.inf, t, -math.inf, [], -math.inf, None, [], None

    def take(self, t, active, hp, engaged=None, bars=(), alert=False, at=None, falling=False):
        """active 几号位在场；hp 三个人的血；bars 眼前几条血条的圆标多大；alert 有没有预警；at 人在哪；falling 正往下落、刚落地。"""
        if active and len(hp) >= active and hp[active - 1] is not None:
            self._blood(t, active, hp[active - 1], falling)
        self.lit = t if alert else self.lit
        self.bars = [row for row in self.bars if 0. <= t - row[0] <= 3.] + ([(t, max(bars), at)] if bars and at is not None else [])
        self.wary = self.doubt is not None or t - self.dropped <= PAIR_S
        return BITE if t - self.bit <= HOT_S else BAR if engaged is True and t - self.calm_at >= AFTER_S else RUSH if self._rushed(t) else ""

    def _blood(self, t, who, hp, falling):
        if who != self.who or falling or self.doubt is None and t - self.last[0] > GAP_S:          # 换了人、落了地、好一阵没看：从头比
            self.who, self.last, self.doubt, self.bites, self.lost, self.undo = who, (t, hp), None, [], [], None
            return
        if self.doubt is None:
            since, was = self.last
            if self.undo and t - self.undo[0] <= UNDO_S and hp >= self.undo[1] - .2 and self.bites:
                self.bites, self.bit, self.undo, self.lost = self.bites[:-1], -math.inf, None, []
            gap = t - since
            need = SMALL if gap <= SLOW_S else BIG + DRIP * gap
            if was - hp >= need:
                self.doubt = t, was, need
            else:
                self.dropped = t if was - hp >= SMALL else self.dropped
                self._lose(t, was - hp)
                self.last = t, hp
        elif t - self.doubt[0] >= (HUGE_S if self.doubt[1] - hp >= HUGE else SURE_S) or self.doubt[1] - hp < self.doubt[2]:
            (began, was, need), self.doubt, self.last = self.doubt, None, (t, hp)
            if was - hp >= need:
                self.dropped, self.undo = t, (began, was)
                self._lose(t, was - hp)
                self._bite(began, t, was - hp)

    def _lose(self, t, much):
        self.lost = [row for row in self.lost if t - row[0] <= DRAIN_S] + ([(t, much)] if much > 0. else [])

    def drain(self, t):
        """在场这一位最近十秒掉了几个百分点。"""
        return sum(much for at, much in self.lost if t - at <= DRAIN_S)

    def _bite(self, began, t, much):
        """记一口，看够不够说挨打了。"""
        before = self.bites[-1] if self.bites else None
        if before is not None and began - before[0] <= ONE_S:
            before[1] += much
        else:
            self.bites = [*self.bites[-3:], [began, much]]
        last, before = self.bites[-1], self.bites[-2] if len(self.bites) > 1 else None
        if last[1] >= BIG or before is not None and APART_S <= last[0] - before[0] <= PAIR_S:
            self.bit = t

    def _rushed(self, t):
        if len(self.bars) < 2 or self.bars[-1][0] < t or self.bars[-1][1] < NEAR or t - self.lit > 1.:
            return False
        _, size, here = self.bars[-1]
        return any(size >= GREW * small and math.dist(here, at) < STILL_M for _, small, at in self.bars[:-1])
