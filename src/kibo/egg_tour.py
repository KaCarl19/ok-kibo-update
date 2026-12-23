"""一个一个去的地方按什么顺序走：下一个离得近就直接飞，远就先传送。捡蛋用，纯计算。"""
import math
from dataclasses import dataclass

SPEED = 9.                   # 平飞，米每秒
TRANSFER_S, SETTLE_S = 20., 4.   # 传送一次、起飞和停稳各要多久


@dataclass(frozen=True)
class Leg:
    spot: int                # 第几个地方
    door: tuple | None       # 先传送到哪个站 (名字, 位置)；None 是从上一处直接飞过去


def _dist(a, b, scale):
    return math.dist(a, b) * scale / SPEED


def seconds(legs, spots, scale, start=None):
    """照这个顺序一共要多久，不算在每一处停留的时间。"""
    total, here = 0., start
    for leg in legs:
        there = spots[leg.spot]
        total += SETTLE_S + (TRANSFER_S + _dist(leg.door[1], there, scale) if leg.door else 0. if here is None else _dist(here, there, scale))
        here = there
    return total


def order(spots, doors, scale, start=None):
    """spots 是要去的地方，doors 是传送点 [(名字, 位置)]，start 是现在的位置，都是底图像素；scale 是米每像素。"""
    n = len(spots)
    best = [min(doors, key=lambda door: math.dist(door[1], spot), default=None) for spot in spots]
    jump = [math.inf if door is None else TRANSFER_S + _dist(door[1], spot, scale) for door, spot in zip(best, spots)]
    fly = [[_dist(a, b, scale) for b in spots] for a in spots]
    first = [min(jump[i], math.inf if start is None else _dist(start, spots[i], scale)) for i in range(n)]
    if not doors and start is None:
        first = [0.] * n

    def cost(path):
        return first[path[0]] + sum(min(jump[b], fly[a][b]) for a, b in zip(path, path[1:]))
    path = []
    for i in range(n):                                  # 一个一个插到最省的位置，再反复挪一段看能不能更省
        path = min((path[:k] + [i] + path[k:] for k in range(len(path) + 1)), key=cost)
    better, now = n > 2, cost(path) if n else 0.
    while better:
        better = False
        for size in (1, 2, 3):
            for a in range(n - size + 1):
                rest, piece = path[:a] + path[a + size:], path[a:a + size]
                for part in (piece, piece[::-1]):
                    trial = min((rest[:k] + part + rest[k:] for k in range(len(rest) + 1)), key=cost)
                    if (total := cost(trial)) < now - 1e-9:
                        path, now, better = trial, total, True
                        break
                else:
                    continue
                break
    legs, here = [], None
    for i in path:
        direct = (math.inf if start is None else _dist(start, spots[i], scale)) if here is None else fly[here][i]
        legs.append(Leg(i, best[i] if jump[i] <= direct and best[i] is not None else None))
        here = i
    return legs
