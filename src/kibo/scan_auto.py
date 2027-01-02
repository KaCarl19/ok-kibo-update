"""扫描范围跟着游戏变。约定见 docs/spec/scan-range.md「自动跟上」。

两条路：
1. 准数：作者核对过那一版游戏，写在网站上一个小文件里，软件每次打开取一回，只下载、什么都不带上去。这个自己跟上。
2. 自己看出来的：跑图时好几回在更远的地方就看到了奇波蛋。只告诉他一声、说怎么改，不替他改（GROW）。说的是看到过三回的那么远，不往大里猜：填大了，没看到的地方会当成看过了。
玩家自己填过数的，以他的为准（scan_range.choose）。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading
import urllib.request

from src.kibo import game_version, range_watch, scan_range

logger = logging.getLogger(__name__)
FILE = Path(__file__).resolve().parents[2] / "user_data" / "scan_auto.json"
URL, WAIT_S, MOST = "https://kacarl19.github.io/ok-kibo/scan-range.json", 8., 20_000        # 取不到就算了，下次打开再取
SCHEMA, SERVERS = 1, (game_version.CN, game_version.JA, game_version.TW)
# 这一版软件会到哪一级。网上那份的行里写着 need 的，比这个高的不要：以后 400 米的准数要会分骑着、站着的才用得对，老软件照用会把没看到的记成看过，还会传上去。
# 每一级会什么写在 docs/spec/scan-range.md，真的会了才加一
LEVEL = 1
AUTO = True                             # 准数自己跟上。退回：改成 False，只提示，不自己改
GROW = False                            # 没有准数、自己看出来变大了的，也自己改。一过 100 米，认标记、拐弯、排路线全换成大范围那套，那套还没上过实机：飞过了再改成 True
_lock = threading.Lock()
_said: dict = {}                        # {哪一版: 告诉过他几米}。没替他改，不记着就每趟说一遍


def _version() -> int | None:
    """现在玩的那个服，游戏是哪一版。"""
    return game_version.last_seen(lang=game_version.server() or game_version.CN)


def _clean(data) -> list:
    """看得懂的几行，原样留着哪个服、要哪一级。写错的行、要的比这一版会的高的行不要，别的照用；整份都不对是空的。"""
    rows = data.get("rows") if isinstance(data, dict) and data.get("schema") == SCHEMA else None
    out = []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        game, metres, server, need = row.get("game"), row.get("metres"), row.get("server", game_version.CN), row.get("need", 1)
        if type(game) is int and game > 0 and scan_range.fits(metres) and server in SERVERS and type(need) is int and 1 <= need <= LEVEL:
            out.append(dict(game=game, metres=metres) | ({} if server == game_version.CN else dict(server=server)) | ({} if need == 1 else dict(need=need)))
    return out


def _rows(data, server=game_version.CN) -> dict:
    """{哪一版: 几米}，只要这一个服的：不同服的版本号不能比大小。没写哪个服的是国服。同一版写了两行的，用要的级别高的那行：另一行是给老软件看的。"""
    return {row["game"]: row["metres"] for row in sorted(_clean(data), key=lambda row: row.get("need", 1)) if row.get("server", game_version.CN) == server}


def _told() -> dict:
    """现在玩的那个服，查过的每一版：写软件时查的，加上网上那份的。"""
    server = game_version.server() or game_version.CN
    ours = {game: scan_range.GAME_M} if (game := scan_range.GAME_FOR.get(server)) else {}
    return ours | _rows(_load().get("told"), server)


def exact() -> bool:
    """现在这一版有没有准数。"""
    return _version() in _told()


def _load() -> dict:
    try:
        kept = json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        kept = {}
    return kept if isinstance(kept, dict) else {}


def _save(kept) -> None:
    try:
        FILE.parent.mkdir(parents=True, exist_ok=True)
        draft = FILE.with_suffix(".tmp")
        draft.write_text(json.dumps(kept), encoding="utf-8")
        os.replace(draft, FILE)
    except OSError:
        logger.warning("自动认出来的扫描范围没存下来", exc_info=True)


def _known() -> tuple:
    """(照准数该是几米, 这一版查过没有, 自己看到过多远)。最后一样只在这一版没查过的时候才有：查过的，认错几个蛋也不会改坏。"""
    version, told = _version(), _told()
    # 写软件时只在 GAME_FOR 那几个服查过。国服先改大了，别的服还没查过的照最小的，不能照国服的
    base = scan_range.GAME_M if (game_version.server() or game_version.CN) in scan_range.GAME_FOR else scan_range.LOW_M
    if not AUTO or version is None:
        return base, False, None
    if version in told:
        return told[version], True, None
    base = told[max(older)] if (older := [one for one in told if one < version]) else base         # 还没查到这一版：先照上一版的
    return base, False, range_watch.seen(version, base)


def settle(now=False) -> tuple:
    """照手上有的算一遍，告诉 scan_range。返回 (几米, 凭什么)，没有比这一版写着的更新的是 (None, "")。凭什么："told" 准数，"seen" 自己看到的（GROW 开着才有）。
    now：正在跑的这一趟也马上换（scan_range.follow）。"""
    base, checked, seen = _known()
    found = (seen, "seen") if GROW and seen else (base, "told") if checked or base != scan_range.GAME_M else (None, "")
    scan_range.follow(found[0], base, now)
    return found


def learn() -> str:
    """一趟跑完，看看是不是比现在的远，返回说给用户听的一句，没变远是空串。他自己填过数的不说：「路线和高度」那一页会提示他（range_watch.hint）。"""
    before = scan_range.game()
    with _lock:
        now, _ = settle()
        base, _, seen = _known()
    if not seen or scan_range.chosen():
        return ""
    if GROW:
        return "" if now <= before else f"这几趟在 {now:.0f} 米远就看到了奇波蛋，比以前的 {before:.0f} 米远：游戏多半改了。已经自动改成 {now:.0f} 米，下一趟照它重新排路线"
    version = _version()
    if seen <= _said.get(version, 0):
        return ""
    _said[version] = seen
    return (f"这几趟在 {seen} 米远就看到了奇波蛋，游戏可能改成能看得更远了。软件没有自己改，还是照 {base} 米飞，只是慢一点。\n"
            f"想改的话：把界面切到「进阶」，在「自动跑图」里的「路线和高度」，把「扫一次能看多远」改成 {seen}。"
            f"比 {scan_range.LOW_M} 米大的飞法还没在真游戏里飞过；要是游戏其实没变远，没看到的地方也会当成看过了")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _download(url, limit, *, fixed=False):
    request = urllib.request.Request(url, headers={"User-Agent": "ok-kibo"})
    fetch = urllib.request.build_opener(_NoRedirect()).open if fixed else urllib.request.urlopen
    with fetch(request, timeout=WAIT_S) as reply:
        return reply.read(limit)


def _get(url) -> object:
    return json.loads(_download(url, MOST).decode("utf-8-sig"))


def _notice():
    from src.kibo import pause_notice
    pause_notice.refresh(lambda url, limit: _download(url, limit, fixed=True))


def _refresh():
    _notice()
    fetch()


def _watch(wait=None):
    """沿用启动时的后台线程，范围表只取一次，暂停提醒每半小时再看一次。"""
    wait = wait or threading.Event().wait
    _refresh()
    while not wait(1800):
        _notice()


def fetch(get=_get) -> bool:
    """去网上取一回准数。取到了、能用是真。断网、网站打不开、写错了都照手上旧的，只记一行日志。"""
    try:
        data = get(URL)
        rows = _clean(data)
        if fine := bool(rows):
            with _lock:
                kept = _load()
                if kept.get("told") != (told := {"schema": SCHEMA, "rows": rows}):
                    _save({**kept, "told": told})
        else:
            logger.warning("网上那份扫描范围没有一行能用的（看不懂，或者是给更新的软件写的），照手上旧的")
    except Exception as error:
        logger.info("扫描范围的准数没取到：%s", type(error).__name__)
        fine = False
    with _lock:
        settle()
    return fine


def start() -> None:
    """软件打开时叫一次：先照手上的，后台再去取新的。"""
    settle()
    threading.Thread(target=_watch, name="kibo-scan-range", daemon=True).start()
