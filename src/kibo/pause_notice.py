"""暂停提醒。只收签过名的一组说明和暂停名单，绝不替玩家同意任何事。"""
from base64 import b64decode
import re
from threading import RLock
import time

from src.kibo import game_version, guard11, module_sign as sign, modules as m

URL = "https://kacarl19.github.io/ok-kibo/pause.json"
CACHE = game_version.STORE.with_name("pause-notice.json")
PREF = CACHE.with_name("pause-choice.json")
LIMIT = 8192
PREFIX = b"ok-kibo pause notice v1\n"
FEATURES = ("run", "farm", "catch", "eggs", "chests", "lists", "lock")
FIELDS = set("id servers min_game max_game unknown min_app max_app expires off message".split())
SERVERS = (game_version.CN, game_version.JA, game_version.TW)
_lock = RLock()


def _now():
    return int(time.time())


def _app():
    from ok import og
    return str((getattr(og, "config", None) or {}).get("version") or "").removeprefix("v").partition("-")[0]


def _number(n):
    return type(n) is int and 0 < n < 2**63


def _subset(items, pool):
    return type(items) is list and all(item in pool for item in items) and len(items) == len(set(items))


def validate(doc):
    """软件和签名工具共用。只接受完整名单，不猜漏填的范围。"""
    check = m._require
    check(type(doc) is dict and set(doc) == {"serial", "issued", "entries"}, "serial、issued、entries 三项须齐全。")
    for name in ("serial", "issued"):
        check(_number(doc[name]), f"{name} 应为正整数。")
    check(type(doc["entries"]) is list and len(doc["entries"]) <= 8, "entries 最多八项。")
    ids = set()
    for n, row in enumerate(doc["entries"], 1):
        title = f"entries 第 {n} 项 "
        check(type(row) is dict, title + "应为对象。")
        check(set(row) == FIELDS, title + "检查字段 " + "、".join(sorted(FIELDS ^ set(row))))
        name = row["id"]
        check(type(name) is str and re.fullmatch("[a-z0-9_-]{1,32}", name) and name not in ids, title + "id 重复或无效。")
        ids.add(name)
        check(row["servers"] and _subset(row["servers"], SERVERS), title + "servers 应列出适用的服。")
        check(type(row["unknown"]) is bool, title + "unknown 应为布尔值。")
        lo, hi = row["min_game"], row["max_game"]
        check((row["unknown"] and lo is hi is None) or (_number(lo) and _number(hi) and lo <= hi),
              title + "min_game、max_game 要按从小到大写。只提醒版本不明的玩家时两项都填 null。")
        for key in ("min_app", "max_app"):
            value = row[key]
            check(type(value) is str and "+" not in value and m._VERSION.fullmatch(value), title + key + " 应为三段版本号。")
        check(m._version(row["min_app"]) <= m._version(row["max_app"]), title + "min_app 大于 max_app。")
        check(_number(row["expires"]) and 0 < row["expires"] - doc["issued"] <= 14 * 86400,
              title + "expires 要晚于签发时间，最多十四天。")
        check(_subset(row["off"], FEATURES), title + "off 有重复或不认识的功能。")
        text = row["message"]
        check(type(text) is str and 1 <= len(text) <= 80, title + "message 应为一到八十个字。")
        for i, char in enumerate(text):
            allowed = r"[一-龥]" if not i else r"[一-龥0-9，、：（）「」 ]"
            check(re.fullmatch(allowed, char) or (i and i == len(text)-1 and char in "。！？"),
                  title + f"message 第 {i+1} 个字不合规 {char!r}。")
    return doc


def opened(raw):
    """先核对签名，再解正文。缓存过期仍保留编号。"""
    m._require(type(raw) is bytes and 0 < len(raw) <= LIMIT, "文件应在 8192 字节以内。")
    outer = m._json(raw)
    m._require(type(outer) is dict and set(outer) == {"format", "key", "body", "sig"})
    m._require(type(outer["format"]) is int and outer["format"] == 1)
    key = sign.Ed25519PublicKey.from_public_bytes(bytes.fromhex(sign.KEYS[outer["key"]]))
    body = b64decode(outer["body"], validate=True)
    key.verify(b64decode(outer["sig"], validate=True), PREFIX + body)
    return validate(m._json(body))


def _choice():
    choice = m._json(m._read(PREF, LIMIT)) if PREF.exists() else {}
    m._require(type(choice) is dict)
    return choice


def enabled():
    if not URL:
        return False
    try:
        return _choice().get("enabled", True) is True
    except Exception:
        return False


def set_enabled(on):
    with _lock:
        try:
            choice = _choice()
        except Exception:
            choice = {}
        try:
            m._atomic(PREF, m.encode({**choice, "enabled": on is True}))
            return True
        except Exception:
            return False


def _cache():
    try:
        if CACHE.exists():
            raw = m._read(CACHE, LIMIT)
            return opened(raw), m._hash(raw)
    except Exception:                         # 坏文件或签名公钥已经撤掉，都不能挡住下一份
        pass
    return None, ""


def receive(raw):
    with _lock:
        try:
            if not enabled():
                return False
            doc = opened(raw)
            now = _now()
            # 离线期间旧暂停可能已被撤回。即使整份新表都过了期，也要替换旧表，过期项不生效。
            if doc["issued"] > now + 600:
                return False
            old, _ = _cache()
            if old and old["serial"] >= doc["serial"]:
                return False
            m._atomic(CACHE, raw)
            return True
        except Exception:                     # 不覆盖最后一份验过的原文
            return False


def refresh(read):
    if not enabled():
        return False
    try:
        return receive(read(URL, LIMIT + 1))
    except Exception:
        return False


def _matches(row, lang, number, app, now):
    if lang not in row["servers"] or now >= row["expires"]:
        return False
    if not m._version(row["min_app"]) <= app <= m._version(row["max_app"]):
        return False
    if number is None:
        return row["unknown"]
    return row["min_game"] is not None and row["min_game"] <= number <= row["max_game"]


def _fingerprint(row):
    # 编号、内容和期限都在条目里。整张表的编号、别的条目与这次答复无关。
    return m._hash(m.encode(row))


def active(*features):
    """只合并本次操作会遇到的提醒。首页不传项目时也包括纯说明。"""
    with _lock:
        try:
            if not URL or not CACHE.exists() or not enabled():
                return None
            doc, digest = _cache()
            now = _now()
            if not doc or doc["issued"] > now + 600 or not doc["entries"]:
                return None
            ignored = _choice().get("ignore", {})
            lang, number = guard11.current()
            skip = ignored.get(lang, ()) if isinstance(ignored, dict) else ()
            skip = skip if isinstance(skip, list) else ()
            app = m._version(_app())
            rows = [row for row in doc["entries"] if _fingerprint(row) not in skip
                    and (not features or set(features).intersection(row["off"]))
                    and _matches(row, lang, number, app, now)]
            if rows:
                return dict(serial=doc["serial"], file=digest, server=lang, ids=[r["id"] for r in rows],
                            message="\n".join(r["message"] for r in rows),
                            off=sorted({key for r in rows for key in r["off"]}))
        except Exception:
            return None


def blocked(*features):
    return bool(features and active(*features))


def override(shown):
    """只撤销当前看见的条目。核对整份签名原文，不能顺手放开别的服务器或别的项目。"""
    with _lock:
        try:
            current = active()
            if (not current or shown["file"] != current["file"] or shown["server"] != current["server"]
                    or not set(shown["ids"]).issubset(current["ids"])):
                return False
            choice = _choice()
            doc, digest = _cache()
            if digest != current["file"]:
                return False
            rows = {r["id"]: _fingerprint(r) for r in doc["entries"]}
            old = choice.get("ignore")
            old = old if isinstance(old, dict) else {}
            # 一张表最多八项，只留这张表里还在的。别的服原先的选择也要保留。
            kept = {lang: set(rows.values()).intersection(old[lang]) for lang in SERVERS if isinstance(old.get(lang), list)}
            kept.setdefault(current["server"], set()).update(rows[key] for key in shown["ids"])
            choice["ignore"] = {lang: sorted(values) for lang, values in kept.items()}
            m._atomic(PREF, m.encode(choice))
            return True
        except Exception:
            return False
