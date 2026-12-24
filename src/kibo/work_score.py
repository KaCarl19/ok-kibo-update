"""工种评分随世界等级涨多少。奇波资料（petbox）和家园资料（home）里写的都是世界 1 的范围，拿去说、拿去排名之前从这里加。

看的是得到它的时候世界等级最高解锁到第几档，不是现在切在第几档。上下限一样的是固定分（乌尔、拱拱这类），不加。
出处：游戏 game 表的常量 WORLD_LEVEL_LABOR_LIMIT_INCREASE（版本 35614636），写的是「2#2#3|3#4#5|4#6#7|3#3#3」；
怎么加照韩服公示的工种评分表对出来的（Nexon，2026-12-17 起），孵出来的 83 种、4 档，一条不差。
一共就这一行，先写在代码里，省得为它重做随软件带的资料。游戏更新后要核一眼这个常量变没变。
"""

GROWS = ((2, 2, 3), (3, 4, 5), (4, 6, 7), (3, 3, 3))       # (从第几档起, 下限加几, 上限加几)，到了就一直加着
TOP = max(world for world, _low, _high in GROWS)           # 到这一档就加满了，再高不变


def span(low: int, high: int, world: int = TOP) -> tuple:
    """世界等级解锁到第 world 档时得到的，评分从几到几。不知道第几档就别给，按加满的算。"""
    if low == high:
        return low, high
    on = [grow for grow in GROWS if world >= grow[0]]
    return low + sum(grow[1] for grow in on), high + sum(grow[2] for grow in on)
