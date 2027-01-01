"""挂机单子一遍一遍做的时候，这一遍先做哪几样。只算数，不看画面，也不动手。约定见 docs/spec/chain.md「一直循环到」。

第几样一律按他排的那张单子数（从 0 起），和这一遍排在第几个不是一回事。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

from src.kibo.chain import Done, done_of

REDO = 6                                # 一天只用做一回的，没做成的一天最多再补几回
LEAST_S = 600.                          # 两遍起码隔这么久：很快就做完了的，别来回空转


@dataclass
class Laps:
    """一遍一遍做的账。跟着单子存。"""
    day: str                            # 这一遍是照哪一天排的（chain.work_day）
    lap: int = 1
    days: dict = field(default_factory=dict)            # 一天只用做一回的：第几样 → 上回做它算哪一天
    redo: dict = field(default_factory=dict)            # 今天没做成、还要补的：第几样 → 补过几回
    before: list = field(default_factory=list)          # 前面几遍做过的（Done），这一遍的不在里面
    over: bool = False                  # 到时候了，正在收尾

    def due(self, daily) -> list:
        """今天还要做的，照他排的先后。daily：一天只用做一回的是第几样。"""
        return [n for n in daily if self.days.get(n) != self.day or 0 < self.redo.get(n, 0) <= REDO]

    def turn(self, today: str) -> bool:
        """换了一天没有。换了的，没做成的那几样从头数。"""
        if today == self.day:
            return False
        self.day, self.redo = today, {}
        return True

    def did(self, n: int, day: str, again: bool) -> None:
        """一天只用做一回的做过了。day 是它开始的时候算哪一天：昨天开始、过了 4 点才做完的，今天还要做。again：没做成，还能补。
        4 点到 4:05 之间开始的，做的已经是新的一批，账还没翻过去：做成了的算新一天做过了；没做成的不记，翻过去以后照样去做。"""
        if again and day > self.day:
            return
        self.days[n] = day
        self.redo[n] = self.redo.get(n, 0) + 1 if again else 0

    def row(self) -> dict:
        return {**asdict(self), "days": {str(n): day for n, day in self.days.items()}, "redo": {str(n): k for n, k in self.redo.items()}}

    @classmethod
    def of(cls, saved) -> "Laps":
        """存着的变回来。读不懂的抛错，整张单子就不接了。"""
        made = cls(**{**saved, "days": {int(n): str(day) for n, day in saved["days"].items()}, "redo": {int(n): int(k) for n, k in saved["redo"].items()}, "before": [done_of(row) for row in saved["before"]]})
        if type(made.day) is not str or type(made.lap) is not int or type(made.over) is not bool:
            raise ValueError("循环的账读不懂")
        return made


def met_once(rows) -> tuple:
    """同一只在前后几样里都写着的，只留最后那一回：前面标下来、后面打奇波时抓到了的，不能还写着「留着」。"""
    last = {one[3]: (n, one) for n, row in enumerate(rows) for one in row.met if one[3]}
    return tuple(Done(**{**vars(row), "met": tuple(one for one in row.met if not one[3] or last[one[3]][0] == n)}) for n, row in enumerate(rows))
