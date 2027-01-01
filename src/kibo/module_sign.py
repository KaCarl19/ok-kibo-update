"""只信应用带来的两把公钥。先验原文，再读里面的包名和网址。"""
from base64 import b64decode
from contextlib import suppress
from datetime import date, datetime
import re

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
except (KeyboardInterrupt, SystemExit):
    raise
except BaseException:       # 没装上的是 ImportError，底层缺一块时抛的连 Exception 都不是。核对不了就一个包也不收，软件照样打得开
    Ed25519PublicKey = None

from src.kibo import modules as m

KEYS = {"k1": "b4df2439231b914e237b4cf9441e966ed356ebf1487afc12d0c024066c8684ef", "k2": "626db1375a3eb55571dd09e93b0b20362ee21f6fdf413ea7ce5dadea786e69dc"}
FLOOR = 0
LIMIT = 256 << 10
PREFIX = b"ok-kibo module list v1\n"
INVALID = "清单不对，没有用它。"
MISSING = "软件少了核对功能包的零件，先不能装。请重新安装 ok-kibo。"


class Bad(m.Trouble):
    pass


class Old(Bad):
    pass


class Newer(Bad):
    """以后的软件才看得懂的。"""


def _ready():
    return bool(m.READY and m.INDEX_URL and any(re.fullmatch("[0-9a-fA-F]{64}", key) for key in KEYS.values()))


def available():
    return _ready() and Ed25519PublicKey is not None


def problem():
    """地址和公钥都有了，却没法核对的，给出要对玩家说的那句话。"""
    return MISSING if _ready() and Ed25519PublicKey is None else ""


def _check(ok):
    if not ok:
        raise Bad(INVALID)


def _row(row):
    m._identity(row["name"], row["version"])
    m._size(row, m.MAX_ARCHIVE)
    _check(type(row["API"]) is int and row["API"] > 0)
    m._version(row["min_app"])
    _check("+" not in row["min_app"])
    _check(type(row.get("needs", {})) is dict)
    for version in row.get("needs", {}).values():
        m._version(version)
    _check(type(row["notes"]) is str and len(row["notes"]) <= 500)
    _check(date.fromisoformat(row["date"]).isoformat() == row["date"])
    _check(type(row["urls"]) is list and 1 <= len(row["urls"]) <= 8)
    for url in row["urls"]:
        m._address(url)


def validate(body, *, strict=False):
    """发布工具逐项查。旧软件看不懂的单项，留给以后的软件。"""
    _check(type(body) is dict and type(body["schema"]) is int)
    if body["schema"] > 1:
        raise Newer("软件太旧，看不懂新的清单，请先更新软件。")
    _check(body["schema"] == 1 and type(body["serial"]) is int and 0 <= body["serial"] < 2**63)
    _check(datetime.strptime(body["made"], "%Y-%m-%d %H:%M").isoformat(" ", "minutes") == body["made"])
    _check(type(body["modules"]) is list and type(body.get("revoked", [])) is list)
    rows, seen, revoked = [], set(), []
    for row in body["modules"]:
        try:
            _row(row)
        except (m.Trouble, ValueError, KeyError, TypeError, AttributeError):
            if strict:
                raise Bad(INVALID) from None
            continue
        key = row["name"], row["version"]
        _check(key not in seen)
        seen.add(key)
        rows.append(row)
    for item in body.get("revoked", []):
        _check(type(item) is dict and type(item["name"]) is str)
        if item["name"] not in m.NAMES and not strict:
            continue
        m._identity(item["name"], item["version"])
        _check(type(item["why"]) is str and len(item["why"]) <= 200)
        revoked.append(item)
    return dict(body, modules=rows, revoked=revoked)


def open_list(raw: bytes, seen: int, digest: str) -> dict:
    if Ed25519PublicKey is None:
        raise Bad(MISSING)
    try:
        _check(type(raw) is bytes and 0 < len(raw) <= LIMIT)
        outer = m._json(raw)
        _check(type(outer["format"]) is int and outer["format"] == 1)
        public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(KEYS[outer["key"]]))
        body = b64decode(outer["body"], validate=True)
        public.verify(b64decode(outer["sig"], validate=True), PREFIX + body)
        result = validate(m._json(body))
        serial = result["serial"]
        if serial < max(seen, FLOOR) or (digest and serial == seen and m._hash(raw) != digest):
            raise Old("清单是旧的，没有用它。")
        return result
    except (Bad, MemoryError):
        raise
    except Exception:                   # 签名不对、格式不对、核对时出了别的错，都是不收
        raise Bad(INVALID) from None


def _seen():
    m._real(m.ROOT)
    path = m.ROOT/"serial.json"
    if not path.exists():
        return 0, ""
    try:
        record = m._json(m._read(path, 256))
        _check(type(record["serial"]) is int and record["serial"] >= 0)
        _check(re.fullmatch("[a-f0-9]{64}", record["sha256"]))
        return record["serial"], record["sha256"]
    except (m.Trouble, ValueError, KeyError, TypeError):
        raise Bad(INVALID) from None


def keep(raw: bytes) -> None:
    with m._lock:
        # 编号那份坏了，照盘上签过的清单接着数。两份都坏了才从软件自带的最低编号数起，不然玩家永远装不了。
        try:
            seen, digest = _seen()
        except Bad:
            seen, digest = 0, ""
        path = m.ROOT/"list.json"
        if not digest and path.exists():
            with suppress(m.Trouble):
                old = m._read(path, LIMIT)
                seen, digest = open_list(old, 0, "")["serial"], m._hash(old)
        body = open_list(raw, seen, digest)
        # 先记编号。断电最多让缓存暂时不可用，重取同一份即可。
        m._atomic(m.ROOT/"serial.json", m.encode(dict(serial=body["serial"], sha256=m._hash(raw))))
        m._atomic(path, raw)


def kept() -> dict | None:
    with m._lock:
        seen, digest = _seen()
        path = m.ROOT/"list.json"
        if not path.exists():
            _check(not digest)
            return None
        return open_list(m._read(path, LIMIT), seen, digest)
