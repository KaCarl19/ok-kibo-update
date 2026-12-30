"""把给 AI 的通道（src/kibo/channel/）接进软件：用户勾了「程序打开时自动打开 AI 通道」，软件打开后就在本机开一个只听自己的服务，退出时收掉。

只看的工具都能用。动作接了八样：跑图、捡蛋、打群落、替用户回话、去某个地方、去看一遍、换世界等级、停下。
开始、停下和用户自己点的是同一个函数（actions.py）；去看一遍、换世界等级是交代给 AI 操控任务的作业（channel/work.py）。
AI 的请求在别的线程里来，碰界面和任务的一律排到界面线程做。约定见 docs/spec/channel.md。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
import logging
from threading import Event, Lock, Thread
import time

from PySide6.QtCore import QCoreApplication, QObject, Qt, Signal

from src.kibo import consent, kicked
from src.kibo.channel.orders import ACTIONS, CLOSING, KEEP, Orders, booting, errand_job, said_after, trip_job, waiting_job, winding
from src.kibo.place_text import MAPS as MAP_NAMES
from src.kibo.records import BEIJING
from src.tasks.AIControlTask import AUTO, RISK
from src.ui.actions import CHESTS, EGGS, GOTO, HUNT

logger = logging.getLogger(__name__)
WAIT_S = 8.             # 界面忙着的时候最多等这么久
TRIPS = {EGGS: "捡蛋", CHESTS: "捡宝箱", HUNT: "打群落", GOTO: "去某个地方"}        # 不是照路线跑图的几种，和工具表里叫的一样。捡宝箱还没有开始它的工具，只说得出在做
GUEST_S, GUESTS = 300., 20      # 这么久没来用就不算连着了；最多记几个
PAGE_S = 3.             # 认过一遍字的，这么久以内又来问，照上次的答


@dataclass
class Guest:
    """来用过通道的一个程序。它们用一次连一次，没有一直连着这回事：最近来过就算连着。"""
    who: str
    since: datetime
    last: float = 0.


class Agreed:
    """「第一次要确认」里用户点过头的动作，给 guard.Asks 的 known 用。
    不另存一份：就是「我同意过的事」里「让 AI 操作：某某」那几条。每次都现问，在那里收回，下一次就又要先点头。"""

    @staticmethod
    def _items(tool):
        """要有哪几条才算同意过。捡蛋、打群落本身第一次用也要点头（主人选的 D06），那张卡片上写着同样的说明，用户点一次记两条；
        在「我同意过的事」里收回哪一条，都要重新问。"""
        from src.kibo.channel.tools import TOOLS
        from src.ui import actions
        own = {"pick_egg": actions.PICKING, "hunt_species": actions.HUNTING}
        return [("act_ai", TOOLS[tool].title), *([own[tool]] if tool in own else [])]

    def __contains__(self, tool):
        return all(consent.given(*item) for item in self._items(tool))

    def add(self, tool):
        from src.ui import actions
        for item in (*self._items(tool), *([actions.CLEARING] if tool == "pick_egg" else [])):          # 卡片上也写着会先打掉缠上来的。少了这一条照样能捡，所以不算在 _items 里
            consent.agree(*item)

    def discard(self, tool):
        consent.withdraw(*self._items(tool)[0])


class _Overheard:
    """账本外面听一耳朵：谁、什么时候、用了哪一样。别的照旧交给账本。"""

    def __init__(self, book, heard):
        self._book, self._heard = book, heard

    def write(self, who, tool, title, args, ok, status, *rest):
        from src.kibo.ai.host import WHO
        if WHO in " ".join(who.split()):        # 用户自己问 AI 时查的记这个名字，「刚做了什么」里不列。外面的程序不许借它藏起来
            who = "冒名的程序"
        self._heard(who, tool, status)
        return self._book.write(who, tool, title, args, ok, status, *rest)

    def __getattr__(self, name):
        return getattr(self._book, name)


class Door(QObject, Orders):
    """通道的门。open() 开，close() 关，多叫几次没关系。用户在界面上开、关走 turn()。动作怎么听、怎么回话在 Orders 里。"""
    _call = Signal(object)

    def __init__(self, window, *, task=None):
        super().__init__(window)
        self.service = self.channel = None
        self.turning = self.failed = self.by_hand = self.idled = self._leaves = False       # idled：太久没人用，自己关的
        self.guests, self.askers = {}, {}                       # 谁来用过；要点头的那件事（编号）是谁提的
        self.calls, self.used_at, self._led = 0, time.monotonic(), None        # 用过几次；最近一次有人来用（或者刚开门）；外面的 AI 开的是哪一趟
        self._opening, self._note, self._glance, self._reading = Lock(), Lock(), Lock(), Lock()
        self._paged = None, float("-inf"), None                 # 最近认过字的那张画面，几时认的，是哪一屏
        self._flown = self._errand = None       # 最近忙的是哪一样：跑图，还是交代的作业
        self._aloft = self._landed = None       # 正在跑的、刚跑完的那一趟是什么时候开始的
        self._trip = self._loop = self._tier = None     # 飞的是哪一趟：(什么时候开始的, 路线来源)；打群落的流程；记过的 (哪个流程, 第几档)
        self._task = task or self._find
        self._call.connect(lambda run: run(), Qt.ConnectionType.QueuedConnection)

    @staticmethod
    def _find(name):
        from ok import og
        executor = getattr(og, "executor", None)
        return executor.get_task_by_class_name(name) if executor is not None else None

    def wanted(self):
        control = self._task("AIControlTask")
        return control is not None and control.config.get(AUTO) is True

    # ---- 开和关。都不在界面线程里做：载入资料要一两秒 ----
    def start(self, leaving=None):
        """软件打开后叫一次。leaving 是退出信号，亮了就关门。"""
        if self.wanted():
            Thread(target=self._live, args=(leaving,), name="AI 通道的门", daemon=True).start()

    def _live(self, leaving):
        try:
            self.open()
        except Exception:
            logger.exception("给 AI 的通道没开起来")
            return
        if leaving is not None:
            leaving.wait()
            self.close()

    def open(self):
        with self._opening:                     # 软件打开时自己开、用户又正好点了开，只开一个
            if self.service is not None:
                return
            from src.kibo.channel import audit, guard, server_http, tools, work
            asks = guard.Asks()
            asks.known, self.askers = Agreed(), {}              # 门重开过，编号从头数
            self.channel = tools.Channel(tools.Desk(live=tools.Live(self.look, page=self.page), home=work.saved_home, tiers=work.saved_tiers),
                                         audit=_Overheard(audit.Audit(), self._heard), now=self.now, actions={name: getattr(self, name) for name in ACTIONS}, asks=asks)
            self.used_at = time.monotonic()
            self.service = server_http.serve(self.channel)
        logger.info("给 AI 的通道开好了，只听本机")          # 地址和令牌在当前用户才读得到的文件里，不进日志

    def close(self):
        service, self.service = self.service, None
        if service is not None:
            service.close()

    # ---- 给「AI」页用的，约定见 docs/spec/ui-ai.md ----
    def turn(self, on):
        """用户在界面上开、关。开要一两秒，放在后台；正在开、正在关的时候再点不算。"""
        if self.turning:
            return
        self.turning, self.by_hand, self.failed, self.idled = True, on, False, False
        if on and not self._leaves:             # 手动开的没有 start() 替它守着退出
            self._leaves = True
            QCoreApplication.instance().aboutToQuit.connect(self.close)

        def work():
            try:
                (self.open if on else self.close)()
            except Exception:
                logger.exception("给 AI 的通道没%s", "开起来" if on else "关掉")
                self.failed = True
            self.turning = False
        Thread(target=work, name="AI 通道的开关", daemon=True).start()

    def waiting(self):
        """等用户点头的事，先提的在前。门关着就没有：没有谁能来做了。"""
        return self.channel.asks.waiting() if self.service is not None else []

    def holds(self, ask):
        """这一件用户点过同意，还没用掉、没过期。AI 来做了、先去做了别的、叫停过，guard.Asks 都会把它作废。"""
        if self.service is None:
            return False
        asks = self.channel.asks
        with asks._lock:
            asks._tidy()
            return any(row[0] is ask and row[1] is True for row in asks._rows.values())

    def led(self):
        """最近开始的这一趟是不是外面的 AI 开的。用户收回「让 AI 操作」时，它开的要跟着停。"""
        from src.ui import actions
        return self._led is not None and self._led == actions._run.started_at

    def _heard(self, who, tool, status):
        """有程序来用了一次。在服务的线程里叫。"""
        now = time.monotonic()
        with self._note:
            guest = self.guests.pop(who, None)
            if guest is None or now - guest.last > GUEST_S:
                guest = Guest(who, datetime.now(BEIJING))
            guest.last = self.used_at = now
            self.guests[who] = guest            # 最近来的排最后
            while len(self.guests) > GUESTS:
                del self.guests[next(iter(self.guests))]
            self.calls += 1
            for ask in self.channel.asks.waiting() if status == "need_user" else ():
                if ask.tool == tool:
                    self.askers.setdefault(ask.id, who)         # 头一个提的算它的

    def visitors(self):
        """来用过的程序，最近的在前。"""
        with self._note:
            return [replace(guest) for guest in reversed(self.guests.values())]

    # ---- 现在在做什么 ----
    def job(self):
        """正在做的，没在做就是最近做完的那一件；都没有是 None。跑图看界面的状态（UiState），作业看任务自己的交代。"""
        from src.kibo.channel.state import Job
        ui, control = getattr(self.parent(), "_kibo_state", None), self._task("AIControlTask")
        with self._glance:                      # 两条线都会来问：一个还拿着落地前的样子，另一个已经看到起飞，就会记乱
            facts = getattr(ui, "facts", None)
            flying = facts is not None and facts.phase != "idle"
            self._same_run(flying)
        errand = getattr(control, "errand", None)
        if flying:
            self._flown = True
        elif errand is not None and (errand.report is None or errand is not self._errand):
            self._flown = False
        self._errand = errand
        if self._flown and facts is not None and (flying or facts.ending and not getattr(facts, "kept", False)):      # kept：号被退出来那一屏一直摆着，不是这一趟的结局
            if trip := self._special_trip(ui, facts, flying):
                return trip
            where = MAP_NAMES.get(facts.maps[-1], "") if facts.maps else ""
            if not flying:
                return Job("跑图", where, "done" if facts.ending == "done" else "failed", result=self._ended(ui, facts))
            if facts.phase == "stopping":
                return Job("跑图", CLOSING)
            if asks := getattr(self._task("KiboRouteTask"), "asks", ""):
                return waiting_job("跑图", asks)
            part = f"第 {facts.seg}/{facts.total} 段" if facts.seg and facts.total else ""
            detail, more = self._boot(facts) if facts.phase == "boot" else ("，".join(filter(None, (where, part))), "")
            return Job("跑图", detail, "paused" if facts.phase == "pause" else "running", None if facts.pct is None else facts.pct / 100,
                       None if facts.left is None else facts.left * 60, more=more)
        if errand is None:
            return None
        return errand_job(errand.title, CLOSING if errand.halt else errand.said, errand.report)

    def _boot(self, facts):
        info = getattr(self._task("KiboRouteTask"), "info", None) or {}
        return booting(getattr(facts, "step", ""), str(info.get("正在做") or ""))

    def _same_run(self, flying):
        """「任务列表」里的开始按钮不经过 actions，不记是什么时候开始的：上一趟看着落地了又飞起来，就是用户自己另开的一趟。"""
        from src.ui import actions
        started = actions._run.started_at
        if flying and self._aloft is None and self._landed == started:
            self._led = self._trip = self._loop = None
        if not flying and self._aloft is not None:
            self._landed = self._aloft          # 落地的是当时在飞的那一趟。这一眼来得晚的话，started 已经是下一趟的了
        self._aloft = started if flying else None

    def _special_trip(self, ui, facts, flying):
        """捡蛋、打群落、去某个地方这三种趟：说到哪了、在等用户答什么、怎么结束的，都听任务自己的。别的趟返回 None，照跑图说。"""
        from src.ui import actions
        task, started = self._task("KiboRouteTask"), actions._run.started_at
        info, went = getattr(task, "info", None) or {}, getattr(task, "went", None)
        if flying:
            # 设置是借的，任务一停就还回去，那时这一趟还没算完；流程结束了任务也不留。都趁飞着的时候记下来，同一趟里只会从别的改成这三种
            source = task.config.get(actions.SOURCE)
            if self._trip is None or self._trip[0] != started:
                self._trip, self._loop = (started, source), None
            elif source in TRIPS:
                self._trip = started, source
            self._loop = getattr(task, "hunt", None) or self._loop
            self._write_tier()
        source, loop = self._trip[1] if self._trip and self._trip[0] == started else None, self._loop
        if source not in TRIPS:
            return None
        ended = None
        if not flying:
            ended = went if source == actions.GOTO else None
            if not ended and loop and loop.message:             # 掉线、要登录、被叫停的也会走到头，那是被迫放手，不算打成了
                ended = (facts.ending in ("done", "found", "help:other") and loop.phase == "done" and not loop.trouble
                         and not getattr(loop, "_gone", "")), loop.message
            other = facts.ending_text if facts.ending == "help:other" else ""         # 归不到哪一类的，首页那句什么都没说
            ended = ended or (facts.ending == "done", said_after(info.get("跑图状态") or other) or self._ended(ui, facts))
        return trip_job(TRIPS[source], facts.phase, info.get("进度", ""), loop, ended, getattr(task, "asks", ""), self._boot(facts))

    def _write_tier(self):
        """打群落自己读过、调过世界等级，不走作业那条路：看见它变了就替它记一笔，不然换等级那个工具的说明还写着旧的那一档。"""
        from src.kibo.channel import work
        loop = self._loop
        if loop is not None and loop.tier and loop.rules.tiers and self._tier != (loop, loop.tier):       # 单子上写了不动等级的，流程拿第 1 档充数
            self._tier = loop, loop.tier
            work.note_tier(MAP_NAMES.get(loop.plan.region, ""), loop.tier)

    def _obey(self):
        """AI 开的那一趟还在跑，用户收回了「让 AI 操作」里的这一条：打群落叫它收好尾，别的马上停。每秒看一次。"""
        from src.ui import actions
        source, phase = self._trip[1] if self._trip else None, getattr(getattr(getattr(self.parent(), "_kibo_state", None), "facts", None), "phase", "idle")
        if source not in (actions.EGGS, actions.HUNT) or phase in ("idle", "stopping") or not self.led() or consent.given("act_ai", TRIPS[source]):
            return
        if source == actions.HUNT and (loop := self._loop) is not None:
            if not winding(loop):
                loop.stop(f"你收回了「让 AI 操作：{TRIPS[source]}」")
                if self._paused():              # 他刚按了暂停的，解开了才收得成尾
                    self._call.emit(actions.resume_run)
            elif loop.question and loop.question.key == KEEP:       # 没有人能替他回话了，等下去没有头。不动等级最稳，停在第几档最后那句会说
                loop.reply(loop.question.options[0], KEEP)
        else:
            self._led = None                    # 叫过了，别每秒再叫一次
            self._call.emit(self._stop_now)

    @staticmethod
    def _ended(ui, facts):
        """这一趟怎么结束的：首页上那句。要用户帮忙的，把停下来时的原话也带上：是哪一段剧情、要做什么，都写在那里。"""
        from src.ui.ui_state import _everyday
        if facts.ending == "help:other" and (why := getattr(facts, "reason", "")):          # 归不到哪一类的，首页在那句下面写着缘故
            return f"{ui.view.say}。缘故是：{why}。"
        said = said_after(facts.ending_text) if facts.ending.startswith("help:") and facts.ending != "help:other" else ""
        first, _, rest = said.partition("。")
        if rest and ui.view.say.endswith(_everyday(first)):     # 首页那句里已经写着停在哪了，不说两遍。首页换过词，拿换过的比
            said = rest
        return ui.view.say + (f"。{said}" if said else "")

    def look(self):
        """AI 问「现在怎么样」时看到的：位置来自大地图，在做什么来自任务。两样都没有就是没在看。"""
        from src.kibo.channel import state, tools
        seen, job = tools.from_map(), self.job()
        self._obey()
        if seen is None:
            return None if job is None else state.Observation(now=time.time(), away=True, job=job)
        paging = job is not None and job.state == "running" and not self._flown          # 作业在翻页面，小地图本来就不在
        return replace(seen, job=job, away=paging and seen.page is None)

    def page(self):
        """没有任务在用画面、人又不在大世界里的时候，认一遍字看停在哪一屏：场景表的编号，认不出、手里没有画面是 None。
        看的是定位那条线手里最新的那张，不另外去截。同一张、几秒内认过的，照上次的答：AI 常常连着问好几遍。"""
        from src.kibo import map_service
        from src.kibo.channel.pages import recognise
        from src.tasks.AIControlTask import look_at, placed
        with self._reading:
            frame, task = map_service.latest(), self._task("AIControlTask")
            if frame is None or task is None:
                return None
            old, at, _ = self._paged
            if frame is not old and time.monotonic() - at > PAGE_S:
                rows = task.executor.ocr_lib("default").ocr(frame, cls=False)[0] or ()
                name = recognise(look_at(task, frame, placed(row for row in rows if row[1][1] >= .2))).scene
                self._paged = frame, time.monotonic(), None if name == "unknown" else name
            return self._paged[2]

    # ---- 动作 ----
    def _here(self, run):
        """在界面线程里做一件事，等它做完，返回结果。"""
        got, done = [], Event()

        def work():
            try:
                got.append((True, run()))
            except Exception as error:
                got.append((False, error))
            finally:
                done.set()
        self._call.emit(work)
        if not done.wait(WAIT_S):
            raise TimeoutError("软件界面没有反应")
        ok, value = got[0]
        if not ok:
            raise value
        return value

    def _allowed(self):
        """用户让不让 AI 动手：跑图的风险、让 AI 操作的风险，两个勾都要在。收回哪一个都不行。"""
        return all(task is not None and task.config.get(RISK) is True for task in map(self._task, ("AIControlTask", "KiboRouteTask")))

    def now(self):
        """护栏要的此刻情况：勾没勾风险，用户在不在玩，画面认不认得出。认得出位置就说明人在大世界、小地图露着。"""
        from src.kibo.channel import guard, pages
        from src.kibo.map_service import MapService
        from ok import og
        service, manager = MapService.running(), getattr(og, "device_manager", None)
        state = service.state() if service is not None else None
        look = pages.Look(minimap=True, mounted=bool(state.mounted)) if state is not None and state.fix else None
        away = manager is not None and manager.uses_child_session() is True        # 游戏开在后台桌面里，用户在用自己的桌面
        return guard.Now(consent=self._allowed(), playing=not away, look=look)

    # Orders 要的那几下
    def _launch(self, what, *given, **order):
        """在界面线程里开一趟，和用户自己点的是同一个函数。用户现在玩外服的不开：AI 在那边只看不动。"""
        from src.kibo import game_launcher, servers
        from src.ui import actions
        if game_launcher.playing() in servers.NAMES:
            return "abroad"

        ui = getattr(self.parent(), "_kibo_state", None)

        def begin():
            if ui:                              # 上一趟刚退、界面还没看到的，先让它记下来，不然两趟会被当成一趟
                ui.tick()
            with kicked.not_him():              # 走的是用户那个开始按钮，可不是他点的
                why = ("none" if self._task("KiboRouteTask") is None else "risk" if not self._allowed() else "held" if kicked.held() is not None else
                       getattr(actions, what)(*given, window=self.parent(), **order))
            if not why:                         # 马上记下是哪一趟，再叫界面看一眼：它自己要过一会儿才看，紧接着问「在做什么」会答成上一趟
                self._led = actions._run.started_at
                self._trip, self._loop = (self._led, {"fetch_eggs": actions.EGGS, "hunt": actions.HUNT, "go_to": actions.GOTO}.get(what)), None
                if ui:
                    ui.tick()
            return why
        return self._here(begin)

    def _errand_go(self, name, **options):
        def begin():
            task = self._task("AIControlTask")
            return "none" if task is None else "risk" if not self._allowed() else task.offer_errand(name, **options)
        return self._here(begin)

    def _place(self):
        from src.kibo.map_service import MapService
        now = service.state() if (service := MapService.running()) else None
        return (now.region, now.x, now.y) if now is not None and now.fix else None

    def _goal(self, place):
        from src.kibo import goto
        here = self._place()
        return goto.settle(goto.find(place, here), here)

    def _nests(self, region):
        from src.kibo import egg_sightings
        return len(egg_sightings.todo(region))

    def _book(self, region):
        from src.kibo import hunt_plan
        return hunt_plan.load(region)

    def _hunting(self):
        return getattr(self._task("KiboRouteTask"), "hunt", None)

    def _brewing(self):
        from src.ui import actions
        facts = getattr(getattr(self.parent(), "_kibo_state", None), "facts", None)
        return self._trip == (actions._run.started_at, actions.HUNT) and self._loop is None and facts is not None and facts.phase not in ("idle", "stopping")

    def _hold(self, on):
        from src.ui import actions
        self._here(actions.pause_run if on else actions.resume_run)

    def _paused(self):
        return getattr(self._task("KiboRouteTask"), "paused", False) is True

    def _stop_now(self):
        """只在界面线程里叫。"""
        from src.ui import actions
        control = self._task("AIControlTask")
        if control is not None and control.errand is not None:
            control.errand.halt = True
        stopped = actions.stop_all(at_once=True)                 # 他说停就是马上停，不等反复打奇波的收尾
        if ui := getattr(self.parent(), "_kibo_state", None):
            ui.tick()                           # 马上写成「正在停下」，紧接着来问的、来开下一趟的才说得对
        return stopped

    def _halt(self):
        return bool(self._here(self._stop_now))
