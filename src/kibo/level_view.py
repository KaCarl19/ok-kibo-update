"""把镜头放平：压到最低，亲眼看准真到底了，再往上抬固定的角度。不碰键鼠，也不认识任务，推、看、等都由外面给。

压到最低那一刻才知道镜头在哪，别的时候都是照推出去的往上加。只看「再压也不动」不算数：游戏有一阵不理鼠标，推的全丢了，画面照样一动不动
（2026-12-23 实飞三趟，仰着头还当放平了）。所以两样都要看见：往上抬一点，景物挪开了；再压回去，景物又回到原处。
"""
from __future__ import annotations

from src.kibo import camera_rate
from src.kibo.camera_pitch import LEVEL_DEG, LIMIT_DEG

PROOF_DEG, REST_S, PEEK_S, AGAIN_S = 10., .3, .12, .2       # 试着推几度；压完等多久（马上就抬，会和压的落在同一帧里抵掉）；推完等多久再看；没看准，隔多久从头再压
LOOKS, TRIES, BLIND = 3, 5, 2                               # 画面会晚一拍，每推一下最多看几眼；最多压几遍；连着几遍什么都看不出来就算了


def level(push, look, wait, up=0., same=camera_rate.stays):
    """放到离平视 up 度，负的是低头。返回看准了没有；没看准的多半也到了那里，只是不能再靠仰角分远近。
    push(几度) 往上是正的；look() 取一张新画面，换成 same 认得的样子，没有是 None；same(前, 后) 说景物还在不在原处，看不出来是 None。"""
    def there(bottom, back):
        """景物是不是回到了最底下那一眼的原处（back 真）、是不是挪开了（假）。一眼都看不出来是 None。"""
        seen = []
        for _ in range(LOOKS):
            wait(PEEK_S)
            now = look()
            seen.append(None if bottom is None or now is None else same(bottom, now))
            if seen[-1] is back:
                return True
        return False if any(one is not None for one in seen) else None

    blind = 0
    for left in reversed(range(TRIES)):
        push(-2 * LIMIT_DEG - PROOF_DEG)
        wait(REST_S)
        bottom = look()
        push(PROOF_DEG)
        moved = there(bottom, False)
        push(-2 * PROOF_DEG)                        # 看没看出来都压回去，不然接着抬就高了十度
        proven = bool(moved and there(bottom, True))
        blind = blind + 1 if moved is None else 0
        if proven or not left or blind == BLIND:
            break
        wait(AGAIN_S)
    push(LEVEL_DEG + up)
    return proven
