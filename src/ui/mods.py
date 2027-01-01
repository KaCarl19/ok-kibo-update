"""全软件共用一次后台工作。页面、软件检查更新和任务状态都从这里进。"""
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from threading import Event
from time import time

from PySide6.QtCore import QObject, Signal

from src.kibo import data_pack, game_data, module_net as net, module_sign as sign, modules as m
from src.ui.texts import t

LIST_S = 30                             # 查有没有新的，最多等这么久。装包另算
SETTINGS = Path(__file__).resolve().parents[2]/"configs"/"kibo_modules.json"
INTERVAL = 6*3600
BEIJING = timezone(timedelta(hours=8))


def running():
    """有任务在做。AI 通道只是开着、手上没有事的不算：勾了自动打开的人它一直开着，算进来这一页就永远点不动，也永远不查。"""
    from ok import og
    from src.ui.ok_patches import _in_use
    executor = getattr(og, "executor", None)
    if executor is None:
        return False
    channel = executor.get_task_by_class_name("AIControlTask")
    errand = getattr(channel, "errand", None)
    if errand is not None and errand.report is None:
        channel = None
    return (getattr(executor, "exclusive_owner", None) is not None or executor.current_task not in (None, channel)
            or _in_use(executor, channel))


@dataclass
class View:
    auto: bool = True
    line: str = ""
    offers: dict = field(default_factory=dict)
    installed: dict = field(default_factory=dict)
    checked: int = 0
    known: bool = False                 # 看过本机装了哪些没有。没看过的不能说「还没做好」
    told: str = ""                      # 刚才点的那一下怎么样了，写在他点的那张卡上

    @property
    def any(self):
        """有没有能装的、装着的。"""
        return bool(self.offers or any(self.installed.values()))


def _settings():
    if not SETTINGS.exists():
        return {"auto": True}
    value = m._json(m._read(SETTINGS, 65536))
    if (not isinstance(value, dict) or type(value.get("auto")) is not bool
            or any(type(value.get(k, 0)) is not int or not 0 <= value.get(k, 0) <= 2**35
                   for k in ("checked", "attempt"))):
        raise ValueError
    return value


_keep = m._public(lambda prefs: m._atomic(SETTINGS, m.encode(prefs)))         # 硬盘满了、写不进去的，说得出是哪一种


def _work(action, name, expected, stop, report):
    if stop():
        return None
    got = View(known=True)
    try:
        prefs = _settings()
    except (OSError, ValueError, m.Trouble, RecursionError):
        prefs = {"auto": False}
        got.line = t("mods.prefs")
    got.auto, got.checked = prefs["auto"], prefs.get("checked", 0)
    if stop():
        return None
    try:
        packs = game_data.packages(game_data.ROOT)
        m.configure(m.APP_VERSION, packs[0][0] if packs else "")
        if action == "auto_on" or action == "auto_off":
            want = action == "auto_on"
            _keep(dict(prefs, auto=want))
            got.auto = want
            got.line = ""
        elif action == "check" or (action == "automatic" and got.auto and not 0 <= time()-prefs.get("attempt", 0) < INTERVAL):
            prefs["attempt"] = int(time())
            with suppress(m.Trouble):               # 记不下几点查过的，照样查
                _keep(prefs)
            m.look(partial(net.fetch, stop=stop, total=LIST_S), stop=stop)
            got.checked = prefs["checked"] = prefs["attempt"]
            with suppress(m.Trouble):
                _keep(prefs)
        elif action == "install" and expected:
            path = m.get(partial(net.fetch, stop=stop, progress=report), name, expected=expected, stop=stop)
            report(-1)
            got.line = m.install(path, stop=stop, expected=expected)
            try:
                path.unlink()
            except OSError:
                pass
        elif action == "back":
            got.line = m.rollback(name, stop=stop)
        elif action == "remove":
            got.line = m.uninstall(name, stop=stop)
    except net.Missing:
        got.line = t("mods.missing" if action == "install" else "mods.none")
    except net.Bad:
        got.line = t("mods.offline")
    except OSError:
        got.line = t("mods.cannot")
    except sign.Old:
        got.line = t("mods.old")
    except sign.Newer:
        got.line = t("mods.app_old")
    except sign.Bad:
        got.line = t("mods.invalid")
    except m.Trouble as exc:
        got.line = str(exc)
    if stop():
        return None
    if name:
        got.told, got.line = got.line, ""
    body = None
    try:
        body = sign.kept()
        got.offers = m.catalogue()
    except OSError:
        got.line = t("mods.cannot")
    except m.Trouble:
        got.line = t("mods.invalid")
    for key in m.NAMES:
        if stop():
            return None
        try:
            got.installed[key] = m.inspect(key, stop=stop)
        except m.Trouble as exc:
            try:
                version = m.state(key)["current"]
            except m.Trouble:
                version = ""
            got.installed[key] = dict(version=version, disabled=str(exc))
    if body and not got.line and got.checked:
        when = datetime.fromtimestamp(got.checked, BEIJING).strftime("%m-%d %H:%M")
        got.line = t("mods.checked" if got.any else "mods.nothing", time=when)
    if body and got.any:
        got.line += t("mods.date", time=body["made"])
    return got


class Desk(QObject):
    changed = Signal()
    progress = Signal(int)

    def __init__(self):
        super().__init__()
        from src.ui.panels.p_box import Behind
        self.worker = Behind()
        self.view = View()
        self.halt = Event()
        self.task = self.waiting = self.pending = False
        self.action = self.name = self.notice = ""
        self.amount = 0
        self.told = {}                  # 功能名 → 刚才那一下怎么样了。下一次点了别的才收走，光是重看一遍不收
        self.cut = None                 # 开跑任务打断的那一次：（功能名, 要装哪一版）
        self.progress.connect(self._progress)
        self.data = data_pack.changes()

    @property
    def auto(self):
        return self.view.auto

    def beat(self, busy):
        before = self.task
        self.task = bool(busy or running())
        if self.task:
            self._cut_off()
            self.pending = False
        elif m.CONFIGURED and not self.worker.busy and sign.available():
            if self.pending:
                self.automatic()
            elif self.waiting or self.data != data_pack.changes():
                self.start("read")
        if before != self.task:
            self.changed.emit()

    def _cut_off(self):
        """有任务要跑，手上的停下。正装着的记下来，等会儿告诉他没装完。他自己点「不下了」的不算。"""
        if self.action == "install" and not self.halt.is_set():
            self.cut = self.name, self.view.offers.get(self.name, {}).get("version")
        self.halt.set()

    def automatic(self):
        if not sign.available() or self.task or running():
            return
        if not m.CONFIGURED or self.worker.busy:
            self.pending = True
            return
        self.pending = False
        self.start("automatic")

    def start(self, action, name=""):
        if self.worker.busy or not sign.available():
            return
        if self.task or running() or not m.CONFIGURED:
            self.waiting = True             # 停下来以后重看一遍，这句话跟着收走
            self.notice = t("mods.busy" if m.CONFIGURED else "mods.wait")
            self.changed.emit()
            return
        self.waiting = False
        self.data = data_pack.changes()
        self.halt = Event()
        self.action, self.name, self.amount = action, name, 0
        self.notice = t("mods.checking") if action == "check" else t("mods.working", name=t(f"mods.{name}")) if name else ""
        if action not in ("read", "automatic"):
            self.told, self.cut = {}, None
        halt = self.halt
        work = partial(_work, action, name, self.view.offers.get(name),
                       lambda: halt.is_set() or running(), self.progress.emit)
        self.worker.run(lambda: work, self._done)
        self.changed.emit()

    def cancel(self):
        self.halt.set()

    def acknowledge(self, name):
        self.view.installed.get(name, {}).pop("failed", None)
        self.changed.emit()

    def _progress(self, amount):
        if self.action == "install":
            self.amount = amount
            self.changed.emit()

    def _done(self, result):
        if result is None and running():        # 后台那条线比外壳这一拍先看见有任务
            self._cut_off()
        name = self.name
        self.action = self.name = self.notice = ""
        if result is not None:
            if result.told:
                self.told[name] = result.told
            if self.cut and result.installed.get(self.cut[0], {}).get("version") != self.cut[1]:      # 正好赶在前面装上了的不说
                self.told[self.cut[0]] = t("mods.cut")
            self.cut = None
            # 软件自己查清单时可能退了版。玩家稍后才翻到这里，也要让他知道。
            for key, item in result.installed.items():
                before = self.view.installed.get(key, {})
                if (before.get("failed") and item.get("version") == before.get("version")
                        and not item.get("disabled")):
                    item.setdefault("failed", before["failed"])
            self.view = result
        elif not self.halt.is_set():
            self.notice = t("mods.cannot")
        else:
            self.waiting = True
        self.changed.emit()
        if self.pending and not self.task:
            self.automatic()


_desk = None


def desk():
    global _desk
    if _desk is None:
        _desk = Desk()
    return _desk


def beat(busy):
    if _desk is not None:
        _desk.beat(busy)


def listen(card):
    """补上外壳接手前已经开始或查完的那一次。没检查软件就不猜。"""
    signal = getattr(card, "check_started", None)
    if signal is None or not sign.available():
        return lambda: None
    check = desk().automatic
    signal.connect(check)
    status = getattr(card, "status_label", None)
    checked = status is not None and status.text() != card.tr("Click to check for updates")
    if checked or getattr(card, "_automatic_check", False) or getattr(card, "versions", ()):
        check()
    return lambda: signal.disconnect(check)
