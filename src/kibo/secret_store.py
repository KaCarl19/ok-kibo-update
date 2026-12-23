"""口令存进 Windows 凭据管理器，由 Windows 按当前用户加密。读不到就当没有，绝不改存到文件里。

名字像 ai/deepseek，在凭据管理器里叫 ok-kibo/ai/deepseek。口令不进日志，也不进报错的话。约定见 docs/spec/ai-host.md。
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)
PREFIX = "ok-kibo/"
MOST = 1200             # Windows 一条最多存 2560 字节，一个字存成两个


def save(name, value):
    """存好、读回来也对得上才返回 True。不像口令的抛 ValueError，话能直接给用户看。"""
    value = str(value).strip()
    if not value:
        raise ValueError("口令是空的。")
    if len(value) > MOST or not re.fullmatch(r"[!-~]+", value):
        raise ValueError("这不像口令：太长，或者里面有空格、中文、断行。只复制口令那一串，再贴一次。")
    try:
        import win32cred
        win32cred.CredWrite({"Type": win32cred.CRED_TYPE_GENERIC, "TargetName": PREFIX + name, "UserName": "ok-kibo", "CredentialBlob": value,
                             "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE, "Comment": "ok-kibo"}, 0)
    except Exception as error:
        logger.warning("口令没存进凭据管理器：%s", type(error).__name__)
        return False
    return load(name) == value


def load(name):
    """存着的口令，没有、读不出来都是 None。"""
    try:
        import win32cred
        return win32cred.CredRead(PREFIX + name, win32cred.CRED_TYPE_GENERIC)["CredentialBlob"].decode("utf-16-le") or None
    except Exception:
        return None


def last4(name):
    """最后 4 位，给用户认是哪一个。没存、太短的是空的：只有几位的，露 4 位就等于全露了。"""
    value = load(name) or ""
    return value[-4:] if len(value) >= 12 else ""


def delete(name):
    """删掉。返回现在是不是真的没有了。"""
    try:
        import win32cred
        win32cred.CredDelete(PREFIX + name, win32cred.CRED_TYPE_GENERIC, 0)
    except Exception:
        pass                    # 本来就没有也会报错，看结果就行
    return load(name) is None
