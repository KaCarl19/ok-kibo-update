"""点头：用户在界面上看过一张清单、点了同意，换一张只能用一次的凭证。任务和 AI 通道只能拿来用，自己造不出来。

- agree()、withdraw() 只许在界面线程里叫，和 consent.py 一样。密钥、没用掉的凭证只在内存里：软件重开过，就重新问。
- 一张凭证只管那一张清单、那一个游戏号，LASTS 秒之内要开工，用一次就作废。
- 清单是 petbox.plan.Plan 那样的：digest 改一个字就变，count 是几只。Nod 就是 plan.accept 要的那张确认，genuine() 验它是不是从这里出去的。
"""
from __future__ import annotations

from dataclasses import dataclass
import hmac
import secrets
import threading
import time

from src.kibo import account

LASTS = 300
_KEY, _given, _guard = secrets.token_bytes(32), {}, threading.Lock()         # 凭证 → (清单, 确认, 哪个游戏号)


class Refused(Exception):
    """这张清单现在不能照着做，写的话直接给用户看。"""


@dataclass(frozen=True)
class Nod:
    plan: str
    count: int
    at: float
    nonce: str
    seal: str


def agree(sheet, clock=time.time) -> str:
    """本人在界面上看过清单、点了同意。返回凭证，交给作业。"""
    _only_the_interface()
    if not sheet.items:
        raise Refused("这张清单上一只都没有。")
    parts = sheet.digest, sheet.count, clock(), secrets.token_hex(8)
    nod = Nod(*parts, _seal(*parts))
    with _guard:
        _given[nod.nonce] = sheet, nod, account.at().tag
    return nod.nonce


def withdraw(ticket) -> None:
    """还没用的收回来。"""
    _only_the_interface()
    with _guard:
        _given.pop(ticket, None)


def redeem(ticket, clock=time.time) -> tuple:
    """拿凭证换（清单, 确认），换一次就作废。不能用抛 Refused。"""
    with _guard:
        sheet, nod, who = _given.pop(ticket, (None, None, ""))
    if sheet is None:
        raise Refused("这张清单还没有给你点过头，没有动游戏。")
    if not 0 <= clock() - nod.at <= LASTS:
        raise Refused("点头是好几分钟以前的事了，仓库可能变了，没有动游戏。请再看一遍清单，重新点。")
    if who != account.at().tag:
        raise Refused("清单是另一个游戏号的，没有动游戏。请重新看一遍奇波仓库。")
    return sheet, nod


def genuine(nod) -> bool:
    """这张确认是不是本人点出来的，一个字都没改过。"""
    return isinstance(nod, Nod) and hmac.compare_digest(nod.seal, _seal(nod.plan, nod.count, nod.at, nod.nonce))


def _seal(*parts):
    return hmac.new(_KEY, repr(parts).encode(), "sha256").hexdigest()


def _only_the_interface():
    if threading.current_thread() is not threading.main_thread():
        raise PermissionError("只有本人在界面上点了，才能照清单动仓库")
