"""反复打一种奇波，打到哪了：把任务线程上的流程（src/kibo/hunt_loop.py 的 HuntLoop）抄成界面要的几样。只看，不改流程。

约定见 docs/spec/ui-hunt.md。流程里的话（问什么、为什么停）原样给用户看，这里不改字。
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from src.ui.texts import t


answers = set()                        # 挂机单子正替他答着的是哪几问（chain_run.ANSWERS）：不算在等他，也不弹「等你选一个」
passed = set()                         # 今天标出过的那几只里，他说过「都抓完了」的。单子那一页和「再打一次」问的是同一句，答过一次就不再问


@dataclass(frozen=True)
class Hunting:
    names: str = ""                    # 打哪几种
    at: tuple = ()                     # (第几处, 一共几处)
    phase: str = ""                    # HuntLoop.phase；看等级、调等级时其实在忙别的，写 chased（先甩开旁边的奇波）、lost（掉线重进）、down（复活）
    kills: int = 0
    minutes: int = 0
    chance: int = 0                    # 到现在出过一只的机会，百分之几
    mean: str = ""                     # 从现在起平均还要多久。照概率出不了的是空的
    most: str = ""                     # 九成把握要多久
    ask: tuple = ()                    # 在等用户选：(编号, 问什么, (能选的, …))
    held: str = ""                     # 它自己停下来等人，为什么。用户按的暂停不算
    closing: bool = False              # 在收尾：离开战斗，把世界等级调回去
    tier: str = ""                     # 打之前是哪一档、现在还没调回去；不用调的是空的
    said: str = ""                     # 最近说的一句。结束以后就是这一趟的总结
    caught: bool = False               # 眼前有一只特殊的，停着手在等他抓
    each: tuple = ()                   # 不止一种的，一种一句：打了几只、出了几只、往后多快
    region: str = ""                   # 在哪张图打
    found: int = 0                     # 流程自己数着出过几只。地图上的标记一过凌晨 4 点就清了
    alarm: str = ""                    # 停着等他答的时候，他的角色出了什么事：倒下了、掉线了、血快没了
    lap: str = ""                      # 一圈几处、几只、忙多久、在不在十分钟以内，带不进去的是哪几处
    owes: bool = False                 # 这一趟不碰世界等级，可上回换低的账上还欠着：tier 空着不等于调回去了，提醒别收掉


def on(facts) -> bool:
    """反复打奇波的那一趟还没完，或者停下来要人帮忙。这时候那一页的单子换成和首页一样的一块。"""
    return facts is not None and facts.flown == "hunt" and (facts.phase != "idle" or facts.ending.startswith("help:"))


def called(lines, most: int = 2) -> str:
    """单子上的一系一系（hunt_plan.Line）→ 「甲一系」「甲一系、乙」「甲一系等 5 种」。"""
    names = [line.text for line in lines]
    return "、".join(names) if len(names) <= most else t("hunt.and_more", name=names[0], n=len(names))


def asks(loop):
    """它在等用户选。答过了、流程还没走到下一步的不算；单子上写明照样开始的那几问，流程自己会答，也不算。
    那一两秒算进去的话，人走开以后平白收到一条「停下来了，等你选一个」。"""
    from src.tasks.hunt_hands import ANYWAY
    question = loop.question
    if question is None or loop._answer is not None or question.key in answers or question.key in ANYWAY and getattr(getattr(loop.port, "order", None), "anyway", False):
        return ()
    return question.key, question.text, tuple(question.options)


def _phase(loop) -> str:
    """重新进游戏要好几分钟，跑开也要一两分钟：一直写着「正在看世界等级」，他会当成卡住了。"""
    from src.kibo.hunt_loop import STILL
    phase, job, fixing = loop.phase, loop._doing, loop._fixing
    if phase in STILL:
        return phase
    return fixing if fixing in ("lost", "down") else "chased" if phase in ("read", "lower") and job is not None and job.name == "retreat" else phase


def read(loop) -> Hunting:
    """界面线程里叫，流程可能正走到一半：问题先取下来再看，免得看的时候它已经换了一问。"""
    from src.kibo.channel.orders import OWN_PAUSE, winding
    from src.kibo.hunt_loop import TIERS
    from src.kibo.hunt_plan import group, span
    ask, meter, ahead, run, said, rows = asks(loop), loop.meter, loop.forecast, loop.run, loop.message, loop.lines()
    owed, leaves = loop.ledger["restore"].get(loop.plan.region), getattr(loop, "leaves", False) is True
    restore = None if leaves else owed                 # 这一趟不碰世界等级的，不说没调回去：没看过，不知道
    can = isfinite(ahead.mean_s)
    return Hunting(called(loop.plan.lines or group(loop.plan.want.codes)), loop.at, _phase(loop), meter.kills, round(meter.seconds / 60),
                   round(100 * meter.so_far), span(ahead.mean_s) if can else "", span(ahead.p90_s) if can else "",
                   ask,
                   said if loop.phase == "paused" and loop.waiting and not said.startswith(OWN_PAUSE) else "",
                   loop.phase != "done" and winding(loop), TIERS[restore["original"] - 1] if restore else "", said,
                   bool(run["special"]) and loop.phase != "done",
                   _each(rows, loop.found, loop.strays) if len(rows) > 1 else (), loop.plan.region, loop.found,
                   loop.alarm if ask or loop.phase == "paused" else "", loop.lap_text(), leaves and owed is not None)


def _each(rows, found, strays=0) -> tuple:
    """一种一句。出在两种都住着的地方的，说不准算哪一种的，另写一句：不写的话，上面说发现了 1 只，底下全是 0 只。顺手打的别种（strays）也一样，不写就加不起来。"""
    lost = found - sum(row.found for row in rows)
    return (*(t("hunt.part", name=row.name, about="约" * (row.about and row.kills > 0), n=row.kills, found=row.found, ahead=row.ahead) for row in rows),
            *([t("hunt.part_lost", n=lost)] if lost > 0 else []), *([t("hunt.part_strays", n=strays)] if strays else []))
