"""队里谁够得着远处：每个号位隔多远打中过，边打边记，一趟一份。

不认角色，也不写死名字。近战的队每个人试过四下就知道了，后面和以前一样打。
存下来的只当下一趟先试谁：换过队就对不上，所以每一趟都重新试过才算。
"""
from __future__ import annotations

import json
import logging

from src.kibo.json_file import replace_json

logger = logging.getLogger(__name__)

FAR_M, CAP_M = 5., 12.      # 隔这么远还打得中，才说明够得着远处；最远只信到这么远
PROOF, MISSES = 2, 4        # 打中过几下就算够得着；连着打空几下就算够不着
GUN_M = 10.                 # 拿弓、火枪、法杖这些的，还没打过也先当够得着这么远：头上的 SPECIAL 十米以内才看得清，再远也不打
LANDS_S = 1.6               # 挥出去这么久以内，锁着的掉了血、冒出血条、倒了，才算是这一下打中的


class Arms:
    def __init__(self, path=None):
        self.path, self.hits, self.missed, self.flying = path, {}, {}, []          # 每个号位打中过的都隔几米；连着打空几下；挥出去、还没见分晓的：(什么时候, 几号位, 隔几米)
        self.hint = self._load()                                                   # 上一趟够得着的是几号位
        self.guns = {}                                                             # 编队页认出来的：{号位: 她拿的是不是弓、火枪这些}

    def know(self, guns):
        """编队页上认清了三个人是谁：拿弓、火枪的不用先试，飞得高的直接换她打；别人不用一个个试。打空得多了照样改口。"""
        self.guns = dict(guns)

    def swung(self, slot, metres, t):
        """slot 号位隔着 metres 米朝锁着的挥了一下。"""
        if slot:
            self.flying.append((t, slot, metres))

    def landed(self):
        """锁着的挨着了：算在最早还没见分晓的那一下头上，后面跟着的不算打空。"""
        if self.flying:
            _, slot, metres = self.flying[0]
            self.flying, self.missed[slot] = [], 0
            if metres >= FAR_M:
                self.hits.setdefault(slot, []).append(min(CAP_M, metres))
                if len(self.hits[slot]) == PROOF:
                    self._save(slot)

    def settle(self, t):
        """过了时候还没动静的，算打空。"""
        for _, slot, _ in (late := [one for one in self.flying if t - one[0] > LANDS_S]):
            self.missed[slot] = self.missed.get(slot, 0) + 1
        self.flying = self.flying[len(late):]

    def reach(self, slot):
        """这个号位够得着几米；近战的是 0，还不知道的是 None。说过够得着的，连着空上两倍那么多下，也当够不着：前面多半是碰巧。"""
        hits = self.hits.get(slot, ())
        proven, gun = len(hits) >= PROOF, self.guns.get(slot)
        if self.missed.get(slot, 0) >= MISSES * (1 + (proven or bool(gun))):
            return 0.
        return max((GUN_M if gun else 0., *hits)) if proven or gun else None if gun is None else 0.

    def trying(self, slot):
        """还能不能拿这个号位试一下：两下两下地试，等见了分晓再试下两下，一共不超过 MISSES 下。"""
        return self.reach(slot) is None and len(self.flying) < PROOF and self.missed.get(slot, 0) + len(self.flying) < MISSES

    def hopeful(self, slots):
        """slots 里有没有够得着远处的，或者还不知道的。"""
        return any(self.reach(slot) != 0. for slot in slots)

    def best(self, slots):
        """slots 里够得最远的。都是近战的、都还不知道的是 None。"""
        return max((slot for slot in slots if self.reach(slot)), key=self.reach, default=None)

    def untried(self, slots):
        """slots 里还不知道的，先试谁：上一趟够得着的排最前面。"""
        return min((slot for slot in slots if self.reach(slot) is None), key=lambda slot: slot != self.hint, default=None)

    def _load(self):
        try:
            slot = json.loads(self.path.read_text(encoding="utf-8"))["slot"] if self.path else None
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return slot if slot in (1, 2, 3) else None

    def _save(self, slot):
        if self.path:
            try:
                replace_json(self.path, {"slot": slot, "metres": round(max(self.hits[slot]), 1)}, ensure_ascii=True)
            except OSError:
                logger.warning("哪个号位够得着远处没记下来，下一趟从头试", exc_info=True)
