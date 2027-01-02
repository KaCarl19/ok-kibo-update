"""把手机网页（src/kibo/phone/）接到软件上，全软件一份，用 link() 拿。约定见 docs/spec/phone.md。

- 开关：开着的时候后台有一条线看着，没连上网过一会儿再试，换了 Wi-Fi 就换个地址重开。
- 看：外壳每一拍叫一次 beat()，把首页现成的话抄成一份给服务的几条线程。这里不另外拼状态的话，不读盘。
- 点：服务在它自己的线程里叫 act()，排到界面线程，走 actions 里和按钮同一个函数。要在电脑上点过头的，一律只回一句「到电脑上点」。
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha1
import logging
import os
from pathlib import Path
import re
from threading import Event, Lock, Thread
import weakref

from PySide6.QtCore import QCoreApplication, QObject, Qt, Signal

from src.kibo import kicked, place_text
from src.kibo.map_service import MapService
from src.kibo.phone import net
from src.kibo.phone.book import Book, Pairing
from src.kibo.phone.server import Board, Order, Service
from src.ui import actions, chain_run, look
from src.ui.texts import TEXTS, t
from src.ui.ui_state import Alert
from src.ui.ui_state import Button as Press
from src.ui.ui_state import left_to_see, no_plan

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "assets" / "phone"
KINDS = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"), "/app.css": ("app.css", "text/css; charset=utf-8")}
STARTS = ("start_run", "resume_run", "look_rest", "fetch_eggs", "do_daily", "look_again")          # 首页大按钮是这几种的，手机上才能点。都归 actions.press 管
LISTS = ("hunt_again", "go_again")      # 要先看一遍单子的
NODS = ("explain",)                     # 反复打奇波问的话里，算点头的：只能在电脑上答
TELL = ("stay", "out", "pad", "apart", "owner", "tier", "still", "reopen", "rejoin", "off")         # 提醒条里手机上也写的。要帮忙、等他答的，大字已经写着
WAIT_S = 8.                             # 界面忙着的时候，手机点的那一下最多等这么久
AGAIN_S, LOOK_S = 10., 10.              # 没连着网，隔这么久再试；开着的时候，隔这么久看一眼地址换了没有
SAME_PORT, NEXT_PORTS = 16, 20          # 上次的端口还没空出来，隔四分之一秒试一次，最多试几次；还不行往后找几个
MAP_SIDE, MAP_QUALITY = 2048, 82
MOST_FINDS = 40


# ---- 不带私人信息 ----
_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\)[^\s，。；：、「」『』（）]*(?:[\\/][^\s，。；：、「」『』（）]*)*")
_LONG = re.compile(r"\d{8,}")
_OURS = [re.compile(rf"(?<![0-9A-Za-z]){re.escape(name)}(?![0-9A-Za-z])", re.I)
         for name in {os.environ.get("USERNAME", ""), os.environ.get("COMPUTERNAME", ""), Path.home().name} if len(name) >= 3]


def clean(value):
    """发给手机以前过一遍：路径、用户名、电脑名、很长的数字（UID）换成「…」。字典、列表里的每一句都看。"""
    if isinstance(value, str):
        for pattern in (_PATH, _LONG, *_OURS):
            value = pattern.sub("…", value)
        return value
    if isinstance(value, dict):
        return {key: clean(one) for key, one in value.items()}
    return [clean(one) for one in value] if isinstance(value, (list, tuple)) else value


# ---- 网页的几个文件 ----
def files() -> dict:
    """网址 → (内容, 是什么)。开服务的时候读一次。"""
    import json
    words = {key.removeprefix("web."): text for key, text in TEXTS.items() if key.startswith("web.")}
    sheet = "".join(f"{where}{{:root{{{''.join(f'--{name}:{pair[dark]};' for name, pair in look.COLORS.items())}}}}}\n"
                    for where, dark in (("@media all", 1), ("@media (prefers-color-scheme: dark)", 0)))
    return {url: ((PAGE / name).read_bytes(), kind) for url, (name, kind) in KINDS.items()} | {
        "/look.css": (sheet.encode(), "text/css; charset=utf-8"),
        "/words.json": (json.dumps(words, ensure_ascii=False).encode(), "application/json; charset=utf-8"),
        "/icon.png": ((ROOT / "icons" / "icon.png").read_bytes(), "image/png")}


# ---- 现在能点什么 ----
@dataclass(frozen=True)
class Key:
    """手机上的一个按钮。why 是点不了的原因；sure 要点两下；press 是首页上对应的那个，不发出去。"""
    do: str
    text: str
    mark: str = ""
    on: bool = True
    why: str = ""
    sure: bool = False
    tone: str = "plain"
    press: Press | None = None

    def row(self) -> dict:
        return {name: getattr(self, name) for name in ("do", "text", "mark", "on", "why", "sure", "tone")}


CHAIN = "chain"                         # 「停下单子」那个按钮的记号
_LETTERS = str.maketrans("0123456789", "ghijklmnop")


def _mark(*parts) -> str:
    """一个按钮的记号，手机点的时候原样送回来。只用字母：里头碰巧有八个数字连着的，发出去以前会被 clean 当成 UID 遮掉，那个按钮就怎么点都不行（2026-12-30 审查）。"""
    return sha1(repr(parts).encode()).hexdigest()[:12].translate(_LETTERS)


def _why_not(view, facts, press) -> str:
    """开始不了、要去电脑上的缘故。能开始是空的。"""
    if view.id == "remote":
        return t("web.pc_remote")
    if facts.out is not None or kicked.held() is not None:
        return t("web.pc_out")
    if not facts.risk:
        return t("web.pc_risk")
    if not facts.ran_before:
        return t("web.pc_first")
    if press is None:
        presses = [one.do for one in (view.main, view.second) if one is not None]
        return t("web.pc_help" if view.id == "help" else "web.pc_list" if any(do in LISTS for do in presses) else "web.pc_other")
    if press.do in ("start_run", "resume_run", "look_rest") and actions.wants_cards(actions._task()):
        return t("web.pc_cards")
    return ""


def keys(shell) -> tuple:
    """照这一刻的首页，手机上摆哪几个按钮。只有停止、暂停、接着跑、开始这四种，答话的另外给。"""
    view, facts, now = shell.state.view, shell.state.facts, shell.now
    made, hold, task = [], actions.on_hold(), actions._task()
    leaving = chain_run.runner().state in chain_run.LEAVING    # 单子做完了，正倒数关机：停止那一下就是「别关机」
    waits = _chain_waits(shell)
    if leaving:
        made.append(Key("stop", t("chain.stay"), tone="stop"))
    elif facts.leave == "stop" and view.id == "pause" and view.stay is not None:
        # 电脑上点停止，已经停手等他选。只给这一次的「接着跑」，不能再多给一个普通的暂停恢复。
        why = "" if facts.risk else t("web.pc_risk")
        if facts.out is not None or kicked.held() is not None:
            why = t("web.pc_out")
        return (Key("stop", t("state.stay.end"), tone="stop"),
                Key("resume", t("state.stay.on"), _mark("resume", "stop", shell.state.tracker.leave_at), not why, why, tone="primary"))
    elif now.stop:
        made.append(Key("stop", now.halt or t("tray.stop"), "now" if now.halt else "", sure=bool(now.halt), tone="stop"))
    elif now.stopping:
        made.append(Key("stop", t("start.stopping"), on=False, tone="stop"))
    elif waits:
        made.append(Key("stop", t("chain.stop_far"), CHAIN, sure=True, tone="stop"))
    if facts.hold:                                             # 游戏还在开就按了暂停，进去以后才停：这会儿能点的是「不停了」
        made.append(Key("resume", t("state.hold.undo"), _mark("resume", view.line), facts.risk, "" if facts.risk else t("web.pc_risk")))
    elif view.id in ("run", "self") and not facts.testing and getattr(task, "KEYS_UP_ON_PAUSE", False) is True:
        made.append(Key("pause", t("state.stay.leave", do=t("state.stay.pause")) if facts.leave == "pause" else t("strip_adv.pause"), _mark("pause")))
    if facts.leave == "pause":                                 # 还没暂停，正问着：不停了
        made.append(Key("resume", t("state.stay.on"), _mark("resume", "stay"), tone="primary"))
    elif hold and view.id == "pause" and view.main is not None and view.main.do == "resume_run":
        held = facts.hunt is not None and facts.hunt.held      # 反复打奇波自己停下来等他的，写法不一样；平常那句带着电脑上的快捷键，手机上没有
        made.append(Key("resume", view.main.text if held else t("state.pause.main"), _mark("resume", view.line), facts.risk, "" if facts.risk else t("web.pc_risk"), tone="primary"))
    if not (now.stop or now.stopping or hold or leaving or waits and chain_run.runner().state != "rest"):          # 歇着等下一遍的，别的照常能开始，和电脑上一样
        press = next((one for one in (view.main, view.second) if one is not None and one.do in STARTS and one.on), None)
        why = _why_not(view, facts, press)
        made.append(Key("start", press.text if press else t("start.go"), _mark("start", press and (press.do, press.arg), facts.where, facts.choice, facts.route, facts.on_found),
                        not why, why, True, "primary", press))
    return tuple(made)


def _chain_waits(shell) -> bool:
    """挂机单子这会儿没有事在做，可过一会儿自己又会开始：停了一下等着再试、软件刚重新打开正倒数、两样之间、循环的歇着等下一遍。他人在外面，要停得了。"""
    return chain_run.runner().state in ("gap", "retry", "rest") and not (shell.now.stop or shell.now.stopping)


def plan(shell) -> str:
    """点「开始跑图」会跑什么：首页上选着的那张图，或者那种路线。手机上看不到首页的选项，不写的话他不知道会跑哪张。"""
    facts = shell.state.facts
    if facts.route in ("default", "auto"):
        what = next((one.name for one in shell.state.view.choices if one.picked), facts.choice)
        if facts.route == "auto" and not no_plan(facts):          # 两张都选着的，按钮上写的是「两张都跑」，接不成一句话
            what = t("web.plan_part", map=left_to_see(facts))
    else:
        what = t(key) if (key := f"state.flown.{facts.route}") in TEXTS else ""
    return t("web.plan", what=what) if what else ""


def question(shell) -> dict | None:
    """软件在等他答的那一句。没在问是 None。"""
    view, facts = shell.state.view, shell.state.facts
    options = [one for one in view.options if one.do == "answer_hunt"]
    if not options or view.id != "asked":
        return None
    key = options[0].arg[0]
    why = t("web.pc_nod") if key in NODS else "" if facts.risk else t("web.pc_risk")
    return {"title": view.title, "text": view.line, "tone": view.tone, "options": [one.name for one in options], "mark": _mark(key, view.line, [one.name for one in options]), "on": not why, "why": why}


# ---- 给手机看的那一份 ----
def _account(hunt) -> dict:
    """反复打奇波的账。没说的那几样空着，网页上就不摆。"""
    return {"names": hunt.names, "nth": hunt.at[0] if hunt.at else 0, "all": hunt.at[1] if hunt.at else 0, "kills": hunt.kills, "minutes": hunt.minutes,
            "chance": hunt.chance, "mean": hunt.mean, "most": hunt.most, "found": hunt.found, "tier": hunt.tier, "each": list(hunt.each), "lap": hunt.lap}


def _finds(shell) -> list:
    """今天找到的特殊奇波，新的在前。mine 是这一趟（或者刚结束的那一趟）找到的。说过看错了的不发。"""
    tracker = shell.state.tracker
    trip, over = getattr(tracker, "trip", None), getattr(tracker, "over", None)
    mine = tracker._ids - trip.known if trip is not None else over.marks if over is not None else frozenset()
    rows = sorted((one for one in shell._today()[0] if not one.wrong), key=lambda one: one.at, reverse=True)[:MOST_FINDS]
    return [{"place": one.place, "map": place_text.MAPS.get(one.region, ""), "region": one.region, "x": round(one.x), "y": round(one.y), "time": f"{one.at:%H:%M}",
             "kind": one.guess, "over": one.over, "mine": one.id in mine} for one in rows]


def _where(shell, last: str) -> dict:
    """人在哪、朝哪、多高，现在看哪张图。认不出位置的只写是哪张图。"""
    service = MapService.running()
    now, maps = service.state() if service is not None else None, getattr(service, "maps", None) or {}
    here = now is not None and now.fix and now.region in place_text.MAPS
    region = now.region if here else shell.state.facts.region or last or next(iter(maps), "")
    found = {"region": region or "", "name": place_text.MAPS.get(region, ""), "here": here}
    if here:
        flight = service.height.now(region)
        found |= {"x": round(now.x), "y": round(now.y), "heading": None if now.heading is None else round(now.heading / 5) * 5 % 360, "scale": now.m_per_px,
                  "height": None if flight is None else round(flight.above)}
    if (data := maps.get(region)) is not None:
        crop, _cover, x, y = data.levels[2]                     # 长宽各减半的那一档，只有画着东西的那一块
        found |= {"box": [x * 2, y * 2, crop.shape[1] * 2, crop.shape[0] * 2], "rev": _mark(region, id(data))}
    return found


def _going_off(shell) -> dict:
    """正倒数关机：还剩几秒，是都做完了还是停在了半路。和单子那一页写的一样。"""
    now = chain_run.runner().look(shell.state.facts)
    return {"title": now.title, "line": now.line}                # 等着再试的、歇着的也用它


def _stayed_on(shell) -> list:
    """挂机单子勾了关机、又没关的：为什么，和单子那一页写的一样。没有这回事是空的。"""
    runner = chain_run.runner()
    return [{"title": runner.look(None).title, "line": why}] if runner.state in ("stuck", "over") and (why := runner.stays_on()) else []


def picture(shell, last: str = "") -> dict:
    """这一刻给手机看的全部东西。话都是首页现成的。"""
    view, facts, made = shell.state.view, shell.state.facts, keys(shell)
    return clean({
        "id": view.id, "dot": shell.now.dot, "say": shell.now.say, "title": view.title, "line": view.line, "tone": view.tone,
        "pct": view.pct, "numbers": [{"value": one.value, "name": one.name, "note": one.note} for one in view.numbers], "recent": view.recent,
        "steps": [step.text for step in view.steps] if view.id in ("help", "waits") else [],
        "tell": [_going_off(shell)] * _chain_waits(shell) + _stayed_on(shell) + [_going_off(shell) if one.kind == "off" else {"title": one.title, "line": one.line} for one in shell.alerts if one.kind in TELL],
        "keys": [key.row() for key in made], "plan": plan(shell) if any(key.on and key.press and key.press.do == "start_run" for key in made) else "", "ask": question(shell), "desk": facts.where == "desk",
        "hunt": _account(facts.hunt) if facts.hunt is not None else None, "finds": _finds(shell), "at": _where(shell, last)})


class PhoneLink(QObject):
    """手机上看，全软件一份。state：off 没开、opening 正在开、on 开着、no_net 没连着家里的网、failed 没开成。"""
    _call = Signal(object)

    def __init__(self, book=None, parent=None):
        super().__init__(parent)
        self.book, self.board = book or Book(), Board()
        self.pairing = Pairing(self.book.add)
        self.shell = self.service = self._keeper = None
        self.state, self.choices = "off", ()
        self._turn, self._stir, self._again, self._door = 0, Event(), False, Lock()        # 第几回开的、叫醒后台那条线、要换地址、改开关状态时锁着
        self._homes = frozenset()                               # 上回开的时候，这台电脑有哪几个家里的地址
        self._drawing, self._drawn, self._region, self._grumbled = Lock(), {}, "", False
        self._call.connect(lambda run: run(), Qt.ConnectionType.QueuedConnection)
        if (application := QCoreApplication.instance()) is not None:
            application.aboutToQuit.connect(self.close)

    # ---- 接到外壳上 ----
    def attach(self, shell) -> None:
        self.shell = shell
        if self.book.on and self.state == "off":
            self._start()

    def detach(self, shell) -> None:
        """窗口要重建、要退回旧界面。服务不关：换一种界面语言，手机不用重连。"""
        if self.shell is shell:
            self.shell = None

    # ---- 开关 ----
    def turn(self, on: bool) -> None:
        """他在界面上开、关。慢的都在后台。关的时候先断开再写盘：写不进去也得马上算数，没写成的界面上另外说（Book.owed）。"""
        if not on:
            self._off()
        self.pairing.clear()
        self.book.put(on=bool(on))
        if on and self.state == "off":
            self._start()

    def _off(self) -> None:
        with self._door:
            self._turn += 1
            self.state, service = "off", self.service
        if service is not None:
            service.cut()                                       # 后台那条线可能正忙着问地址，过几秒才来收拾：先不理人
        self._stir.set()

    def _say(self, turn: int, state: str, service=None) -> bool:
        """后台那条线说现在怎样。他已经关掉、又另开了一回的，不能盖过去，返回假。"""
        with self._door:
            if self._turn != turn:
                return False
            self.state, self.service = state, service
            return True

    def pick(self, address: str) -> None:
        """换一个地址听。"""
        if address in self.choices and address != getattr(self.service, "address", None):
            self.book.put(address=address)
            self._again, self.state = True, "opening"
            self._stir.set()

    def _start(self) -> None:
        with self._door:
            self._turn += 1
            self.state = "opening"
        before, self._stir = self._keeper, Event()
        self._keeper = Thread(target=self._keep, args=(self._turn, before, self._stir), name="手机上看的开关", daemon=True)
        self._keeper.start()

    def _keep(self, turn: int, before, stir) -> None:
        """开着的时候一直在后台看着。turn 变了就是关了，或者又另开了一回。"""
        if before is not None:
            before.join()                                       # 刚关掉马上又开：等上一回的端口空出来
        gone = 0
        try:
            while self._turn == turn:
                if self.service is not None:
                    gone = gone + 1 if net.still_here(self.service.address) is False else 0
                    if not self._again and (homes := net.homes()) is not None and homes != self._homes:
                        more, self._homes = homes - self._homes, homes
                        better = bool(more) and self._better()
                        self._again = self._again or better     # 问的那几秒里他自己挑了一个的，照他挑的
                    if self._again or gone >= 2:                # 连着两眼都不在才算换了：睡醒那一下常常一时问不全
                        self._again, gone = False, 0
                        self._shut()
                        self._say(turn, "opening")
                        continue
                else:
                    self._again = False
                    self._open(turn)
                stir.wait(LOOK_S if self.service is not None else AGAIN_S)
                if self._turn == turn:
                    stir.clear()
        finally:
            self._shut()

    def _best(self) -> str:
        """现在该听哪个地址：他挑过的还在就是它，不在的听手机多半连得上的头一个。一个都没有是空的。"""
        found = tuple(net.addresses())
        self.choices = found or self.choices
        return self.book.address if self.book.address in found else found[0] if found else ""

    def _better(self) -> bool:
        """多出来一个地址：是不是该换过去。Wi-Fi 断了几十秒，只剩虚拟网卡的，就开在那上面；Wi-Fi 回来了，那个地址也一直都在，不看这一眼就再也换不回来（2026-12-30 审查）。
        现在这个就是真网卡的不换：换了地址，配过的手机要重新扫码。"""
        best, here = self._best(), getattr(self.service, "address", "")
        return bool(best) and best != here and not net.real(here)

    def _open(self, turn: int) -> None:
        try:
            self._homes = net.homes() or frozenset()
            found = self._best()
            service = self._listen(found) if found else None
            state = "on" if service is not None else "failed" if found else "no_net"
        except Exception:
            logger.exception("手机上看没开起来")
            service, state = None, "failed"
        if service is not None:
            from apmap.bsm.qr import cached_matrix
            cached_matrix(service.url)                          # 二维码在这里先算好，界面拿现成的
        if not self._say(turn, state, service):
            if service is not None:
                service.close()
        elif service is not None:
            self.book.put(port=service.port)
            logger.info("手机上看开好了")                          # 网址写在界面上，不进日志

    def _listen(self, address: str):
        """听这个地址。端口尽量和上次一样，不然手机存着的钥匙就对不上了。"""
        kept = files()
        for port in (*[self.book.port] * SAME_PORT, *range(self.book.port + 1, min(65536, self.book.port + 1 + NEXT_PORTS))):
            try:
                return Service(address, port, book=self.book, pairing=self.pairing, board=self.board, files=kept, regions=place_text.MAPS, act=self.act, picture=self._photo, poke=self._poke)
            except OSError as error:
                last = error
                if port == self.book.port and self._stir.wait(.25):
                    return None
        logger.warning("一个能用的端口都没有：%s", last)
        return None

    def _shut(self) -> None:
        service, self.service = self.service, None
        if service is not None:
            service.close()

    def close(self) -> None:
        """软件要退出了。开关记着的不动，下次打开自己接着开。删了、关了没写进盘的，走以前再写一次。"""
        self._off()
        self.book.retry()
        self._shut()
        if self._keeper is not None:
            self._keeper.join(3)

    # ---- 每一拍 ----
    def beat(self) -> None:
        """外壳画完自己以后叫。这里出了错不能碍着外壳，写一次日志就算。"""
        if self.shell is None or self.state == "off" and "phone" not in self.shell.notes:
            return
        try:
            self._note()
            if self.service is not None and self.shell.state.view is not None:
                made = picture(self.shell, self._region)
                self._region = made["at"]["region"]
                self.board.put(made)
                self._grumbled = False
        except Exception:
            if not self._grumbled:
                logger.exception("给手机看的那一份没做出来")
            self._grumbled = True

    def _note(self) -> None:
        """有手机等着点头，提醒条上说一声。不弹窗口，不弹电脑通知。"""
        rows, shell = self.pairing.waiting() if self.state != "off" else [], self.shell
        want = Alert("say", t("phone.alert"), t("phone.alert_line", code=spaced(rows[0].code)), (Press(t("phone.alert_go"), "see_page", "phone"),)) if rows else None
        if want != shell.notes.get("phone"):
            shell.notes.pop("phone", None)
            if want is not None:
                shell.notes["phone"] = want
            shell.refresh()

    def _poke(self) -> None:
        """服务那边来了要配对的：界面马上看一眼。在它的线程里叫。"""
        self._call.emit(self._look)

    def _look(self) -> None:
        if self.shell is not None:
            self.shell.refresh()
            self.beat()

    # ---- 手机点的 ----
    def act(self, order: Order) -> tuple:
        """在服务的线程里叫：排到界面线程做，等它做完。→ (做了没有, 说什么)。等不到的那一下作废，不会过一会儿突然开始；停止不作废。"""
        if self.state == "off":                                 # 他刚关掉，后台那条线还没来得及把服务停下
            return False, t("web.no_reply")
        got, done, lock, at = [], Event(), Lock(), ["new"]

        def run():
            with lock:
                if order.do != "stop":
                    if at[0] == "late":
                        return
                    if self.state == "off" or order.who and not self.book.has(order.who):          # 排着队的这一会儿，他关了开关、删了这台
                        got.append((False, t("web.no_reply")))
                        done.set()
                        return
                at[0] = "begun"
            try:
                got.append(self._do(order))
            except Exception:
                logger.exception("手机点的没做成：%s", order.do)
                got.append((False, t("web.broken")))
            done.set()
        self._call.emit(run)
        if done.wait(WAIT_S):
            return got[0]
        with lock:
            late, at[0] = at[0] == "new", "late" if at[0] == "new" else at[0]
        return False, t("web.no_reply" if late else "web.slow")

    def _do(self, order: Order) -> tuple:
        """只在界面线程里叫。先照这一刻看一眼，手机上看到的那个按钮还在、还是那个意思，才做。"""
        shell = self.shell
        if shell is None or shell.state.view is None:
            return False, t("web.no_reply")
        shell.state.tick()
        shell.refresh()
        try:
            if order.do == "stop" and order.mark == CHAIN:      # 「停下单子」：点下去那一刻它刚好又开始了的，也照「不做了」办
                if chain_run.runner().on:
                    chain_run.runner().cancel()
                    shell._after_chain()
                return True, ""
            if order.do == "stop":                              # 手机上的停止一下就停。只有点的和现在写的都是「马上放手」，才跳过收尾
                actions.press_stop(order.mark == "now" and bool(shell.now.halt))
                return True, ""
            if order.do == "answer":
                return self._answer(order)
            key = next((one for one in keys(shell) if one.do == order.do), None)
            if key is None or key.mark != order.mark:
                return False, t("web.changed")
            if not key.on:
                return False, f"{t('web.pc')}：{key.why}"
            if order.do == "pause":
                if shell.state.hold("pause"):
                    return False, self._asked_pause()
                actions.pause_run()
                return True, ""
            if order.do == "resume" and shell.state.facts.leave == "pause":
                shell.state.tracker.stay_on()
                return True, ""
            held_stop = order.do == "resume" and shell.state.facts.leave == "stop"
            if shell.state.facts.where == "desk" and (held_stop or not shell.state.facts.hold) and not game_in_front():
                return False, f"{t('web.pc')}：{t('web.pc_front')}"          # 开始那一下会把游戏切到最前面，盖住别人正用着的窗口
            with kicked.not_him():                              # 号被退出来以后要他在电脑上亲手点开始，手机点的不算
                if held_stop:
                    why = shell.state.resume_held()
                else:
                    why = actions.resume_run() if order.do == "resume" else actions.press(key.press, shell.window)
            return (True, t("web.count") if actions.counting() else "") if why == "" else (False, refused(why))
        finally:
            shell.state.tick()
            shell.refresh()
            self.beat()

    def _asked_pause(self) -> str:
        """普通暂停还在等人确认，这时任务仍在跑。"""
        stay = self.shell.state.view.stay
        return f"{stay.line if stay is not None else ''}{t('web.once_more', do=t('state.stay.pause'))}"

    def _answer(self, order: Order) -> tuple:
        ask = question(self.shell)
        if ask is None or ask["mark"] != order.mark or order.pick >= len(ask["options"]):
            return False, t("web.changed")
        if not ask["on"]:
            return False, f"{t('web.pc')}：{ask['why']}"
        option = [one for one in self.shell.state.view.options if one.do == "answer_hunt"][order.pick]
        return (True, "") if actions.answer_hunt(*option.arg) else (False, t("state.hunt.ask_gone"))

    # ---- 地图 ----
    def _photo(self, region: str) -> bytes | None:
        """一张图的底图，在服务的线程里压。同一张图只压一次。"""
        data = (getattr(MapService.running(), "maps", None) or {}).get(region)
        if data is None:
            return None
        with self._drawing:
            kept = self._drawn.get(region)
            if kept is None or kept[0]() is not data:
                import cv2
                crop = data.levels[2][0]
                if (ratio := MAP_SIDE / max(crop.shape[:2])) < 1:
                    crop = cv2.resize(crop, None, fx=ratio, fy=ratio, interpolation=cv2.INTER_AREA)
                ok, jpeg = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, MAP_QUALITY])
                if not ok:
                    return None
                kept = self._drawn[region] = weakref.ref(data), jpeg.tobytes()
            return kept[1]


def game_in_front() -> bool:
    """用自己桌面的：最前面的是不是游戏，或者就是软件自己。看不出来的当不是。"""
    from src.kibo import pc_look
    from src.kibo.game_locale import game_exe
    front = pc_look.in_front()
    return front == "ok-kibo" or bool(front) and game_exe(front)


def refused(why: str) -> str:
    """actions 说没开始，手机上怎么写。要在电脑上点的都写「到电脑上点」。"""
    plain = {"soon": "toast.wait_a_sec", "busy": "toast.one_only", "none": "toast.not_ready", "far": "toast.egg_far", "owner": "toast.remote", "day": "toast.new_day",
             "wait": "daily.wait", "update": "web.update", "nothing": "web.nothing", "changed": "web.changed",
             "guard11": "guard11.phone", "guard11_pause": "guard11.phone_pause"}
    if why in plain:
        return t(plain[why])
    asks = {"risk": "web.pc_risk", "cards": "web.pc_cards", "tested": "web.pc_tested", "hotkey": "web.pc_hotkey", "admin": "web.pc_admin"}
    return f"{t('web.pc')}：{t(asks.get(why, 'web.pc_nod'))}"


def spaced(code: str) -> str:
    """六位数中间空一格，好对。"""
    return f"{code[:3]} {code[3:]}"


_link: PhoneLink | None = None


def link() -> PhoneLink:
    global _link
    if _link is None:
        _link = PhoneLink()
    return _link
