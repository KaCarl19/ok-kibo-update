"""统一导航：不管游戏停在哪一屏，一步步走到任务要的地方；任务中途被打断，处理完再回来接着做。

这个模块自己不截图、不发输入、不计时、不写文件，全部从 Tools 传进来。每一步都一样：先看一眼（付费检查），发一次，
等到达证据出现；等不到就重新认，同一条边最多发三次。认不出时除了 Esc 什么都不发，像剧情的、有危险按钮的连 Esc 都不按。
约定见 docs/spec/scenes.md。
"""
from __future__ import annotations

from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from src.kibo.channel import scenes as s
from src.kibo.channel.lost import hands_off, paid_words
from src.kibo.channel.pages import CHECKS, Look, Seen, clean, find, recognise, refusal

STEP = .5               # 隔多久看一眼（秒）
SAME = 3                # 连着几帧一致才算数
UNKNOWN_S = 10.         # 认不出先等这么久，多半是加载或动画
SETTLE_S = 20.          # 画面一直在变，最多等这么久
FIND_S = 8.             # 等按钮上的字显示出来，最多等这么久
STALE_S = 30.           # 没有新画面时，上一张最多还能用这么久。静止画面约 10 秒重建一次截图，偶尔漏一次
STILL = .005            # 按钮两眼之间挪动超过这么多（占画面比例）就还没停稳
STEPS = 25              # 一次最多走这么多步，防止在几屏之间来回转
WAIT, RESUME, STOP = "等", "处理完接着做", "停下等用户"
MANUAL = "软件还不会自动过这一步"      # 没核实过、要用户确认、外面没接上的边，对用户都是这一句；细节在日志里
PAYING = "你像是正在付款或验证，软件没有动它"
LEFT_ALONE = "软件没有碰它"
NO_PICTURE = "软件截不到游戏画面，先停下了。请看一眼游戏还在不在，再点继续。"
BUSY = "你正在用游戏，先停下了。用完以后再点继续。"


@dataclass(frozen=True)
class Tools:
    """外面传进来的眼睛和手。key 和 spot 只管发，到没到由这里看画面。"""
    look: Callable[[], Look | None]                     # 新的一眼。界面静止、截图接口没有新画面时返回 None，别拿空的 Look 顶替
    key: Callable[[str, float], object]                 # (按键, 按多久)
    spot: Callable[[float, float, str], object]         # (x, y, 按钮上的字)，x、y 是 0–1
    now: Callable[[], float]                            # 只增不减的秒数
    sleep: Callable[[float], object]
    release: Callable[[], object] = lambda: None        # 全松键
    job: Callable[[str], object] | None = None          # 交给现成的流程做（scenes.JOBS），做完才返回，没做成返回 False
    log: Callable[[dict], object] = lambda row: None    # 审计：每次转场的到达证据
    keep: Callable[[str], str] = lambda scene: ""       # 把现在这一屏存在本机，返回路径
    beijing: Callable[[], datetime] | None = None       # 北京时间，用来认凌晨 4 点


@dataclass(frozen=True)
class Options:
    consent: bool = False                               # 用户勾了「我已了解键鼠模拟的封号风险」。没勾一个键都不发
    gates: frozenset = frozenset()                      # 用户打开了哪些开关（scenes.GATES）
    trust: frozenset = frozenset()                      # 没核实、但负责人放行的边
    keys: dict = field(default_factory=dict)            # 玩家改过的键：动作名 → 键
    patience: float = UNKNOWN_S                         # 认不出时先等多久。冷启动黑屏久，可以放长
    restarts: int = 2                                   # 一趟最多自动重开几次游戏
    falls: int = 2                                      # 连着倒下几次就停
    escapes: int = 1                                    # 认不出时最多按几次 Esc。连着两次都没反应就不再按
    leave_paid: bool = True                             # 付费画面上能不能按 Esc 离开


@dataclass(frozen=True)
class Condition:
    """到了以后还要满足的条件，比如「在新芽山谷」。"""
    name: str
    met: Callable[[Look, Seen], bool]
    job: str = ""                                       # 不满足时交给哪个现成流程；空的就停下


@dataclass(frozen=True)
class Result:
    ok: bool
    scene: str
    message: str = ""                                   # 停下时直接给用户看的话
    walked: tuple = ()
    shot: str = ""
    kind: str = ""                                      # 认不出是哪一屏时，凭什么一下都没按：lost.hands_off 的那几种，或者「changing」画面一直在变


class _Halt(Exception):
    def __init__(self, scene, why="", keep=True, ask="", kind=""):
        super().__init__(why)
        self.scene, self.why, self.keep, self.ask, self.kind = scene, why, keep, ask, kind       # ask 不写就用场景表里那一句


def goals(need):
    """「world」是四种大世界，其它写场景编号，也可以给几个。"""
    names = s.WORLD if need == "world" else (need,) if isinstance(need, str) else tuple(need)
    if not names or any(name not in s.SCENES or name in ("paid", "unknown") for name in names):
        raise ValueError(f"去不了「{need}」")
    return names


class Navigator:
    """一趟任务用一个：重开次数、倒下次数都记在里面。"""

    def __init__(self, tools: Tools, options: Options = Options()):
        for action in s.KEYS:
            s.key_for(action, options.keys)             # 改键改到付费页面的键上，一开始就报错
        self.tools, self.options = tools, options
        self.restarts, self._fall, self._waiting = 0, (None, 0), None
        self._day = game_day(tools.beijing()) if tools.beijing else None
        self._lang, self._last, self._paid, self._still = "zh-CN", (None, 0.), None, None
        self._begin()

    # ---- 对外的三个入口 ----

    def ensure(self, need, conditions=()):
        """把游戏带到需要的场景。need 见 goals()；到了以后再核对 conditions。"""
        goal = goals(need)
        self._forget()
        return self._go(goal, conditions)

    def do(self, step, pick="", confirmed=False):
        """专门的动作用：走指定的一条边（scenes.EDGES 的编号），比如传送、换难度。pick 指定几个候选按钮里的哪一个。"""
        origin, edge = s.EDGES[step]
        self._forget()
        self._begin()
        try:
            for _ in range(STEPS):
                seen = self._settle()
                if seen.scene != origin:
                    raise _Halt(seen.scene, f"这一步要在「{s.SCENES[origin].name}」里做")
                if why := self._refuse(origin, edge, confirmed, manual=True):
                    raise _Halt(origin, why)
                if (after := self._walk(origin, edge, pick)) is None:
                    continue
                if s.arrived(edge, origin, after.scene):
                    return Result(True, after.scene, "", tuple(self._sent))
                raise _Halt(after.scene, f"没有走到「{s.SCENES[edge.to].name}」")
            raise _Halt(origin, "试了很多次都不行")
        except _Halt as halt:
            return self._stopped(halt, (edge.to if halt.scene == origin and origin in s.WORLD else origin,))

    def interrupted(self, work):
        """作业中途看到不对的画面就调它。没有被打断返回 None，这时一个键都没动。

        顺序固定：先全松键，认清是哪一屏，按 RULES 处理，用同一套导航回到作业要的场景，交还作业的检查点。
        """
        if (look := self.tools.look()) is None:
            return None
        seen = recognise(look)
        rule = self._rule(work, look, seen)
        if rule and not (look.user or seen.territory or seen.scene in ("paid", "boss_battle", "defeated")):
            self.tools.sleep(STEP)                      # 不急的先再看一眼，认错一帧不用停下来
            look = self.tools.look() or look
            seen = recognise(look)
            rule = self._rule(work, look, seen)
        self._last = look, self.tools.now()             # 提示框弹出来就不动了，后面可能一直没有新画面
        if rule is None:
            self._waiting = None
            return None
        self.tools.release()
        turned, territory = self._turned(), seen.territory
        try:
            if not look.user:
                seen = self._settle()
                seen = replace(seen, territory=seen.territory or territory)     # 领地提示几秒就消失，看到过就算
                rule = self._rule(work, None, seen)
            outcome = rule.handle(self, work, seen) if rule else Outcome(RESUME)
        except _Halt as halt:
            outcome = Outcome(STOP, message=self._stopped(halt, goals(work.need)).message)
        if turned:
            self._day = game_day(self.tools.beijing())
        outcome = replace(outcome, rule=rule.name if rule else "", checkpoint=work.checkpoint, new_day=turned)
        self.tools.log(dict(event="interrupt", work=work.name, rule=outcome.rule, scene=seen.scene, verdict=outcome.verdict))
        return outcome

    # ---- 走路 ----

    def _begin(self):
        self._used, self._why, self._loose, self._sent, self._deaf = Counter(), {}, False, [], 0

    def _forget(self):
        """别人（作业、现成流程）也看过画面以后调：这时「没有新画面」说的是别人看到的那一张，手里的旧图不算数了。"""
        self._last = None, 0.

    def _go(self, goal, conditions=(), seen=None):
        self._begin()
        try:
            for _ in range(STEPS):
                seen = seen or self._settle()
                if seen.scene not in goal:
                    seen = self._walk(seen.scene, self._next(seen, goal))
                elif self._meet(conditions, goal, seen.scene):
                    return Result(True, seen.scene, "", tuple(self._sent))
                else:
                    seen = None
            raise _Halt(seen.scene if seen else "unknown", "来回走了很多步都没到")
        except _Halt as halt:
            return self._stopped(halt, goal)

    def _see(self):
        start = self.tools.now()
        while (look := self.tools.look()) is None:
            old, at = self._last
            if old is not None and self.tools.now() - at <= STALE_S:
                look = old                              # 没有新画面就是没变
                break
            if self.tools.now() - start > STALE_S:
                raise _Halt("", NO_PICTURE, keep=False)
            self.tools.sleep(STEP)
        else:
            self._last = look, self.tools.now()
        if look.user:
            raise _Halt("", BUSY, keep=False)
        self._lang, seen = look.lang, recognise(look)
        if seen.scene == "paid" and (words := paid_words(look)) != self._paid:
            self._paid = words
            self.tools.log(dict(event="paid", words=words, hot=seen.hot))      # 认错了好查是哪几个字
        return look, seen

    def _settle(self):
        """连着 SAME 帧认成同一屏才算数。付费画面也一样：画面切换的那一眼常常认错，反正这期间什么都不发。
        认不出的还要连着几眼都像、或者都不像剧情：放着剧情偶尔认岔一眼，不能就去按 Esc。"""
        start, last, same = self.tools.now(), "", 0
        while True:
            look, seen = self._see()
            kind = seen.scene, seen.scene == "unknown" and (hands_off(look) or ("",))[0]
            same = same + 1 if kind == last else 1
            last, waited = kind, self.tools.now() - start
            # 还没认出是哪个服的也多等等（look.lang 是空的）：按钮不认得是哪个服的字就不点，早早定下来只会停在这里
            if same >= SAME and (seen.scene != "unknown" and look.lang or waited >= self.options.patience):
                self._still = hands_off(look) if seen.scene == "unknown" else None
                if seen.hot:
                    raise _Halt(seen.scene, PAYING, keep=False, ask="忙完以后回到大世界，再点继续。")
                return seen
            if waited >= max(SETTLE_S, self.options.patience):
                raise _Halt("unknown", "画面一直在变", kind="changing")
            self.tools.sleep(STEP)

    def _next(self, seen, goal):
        """场景图上最短的路，返回第一步。"""
        here = seen.scene
        for edge in s.SCENES[here].edges:               # 试满了还没反应就停下说明，不换别的路硬绕。只是等过了头的，可以改用别的办法
            step = s.edge_id(here, edge)
            if self._used[step] >= self._tries(here, edge) and not isinstance(edge.send, s.Wait):
                raise _Halt(here, self._why[step])
        if path := self._path(here, goal, lambda origin, edge: not self._refuse(origin, edge)):
            return path[0][1]
        # 走不到头，可是这一屏自己会过去（领月卡的那一屏）：先等它过去，停在真要用户动手的那一屏上
        if edge := next((edge for edge in s.SCENES[here].edges if isinstance(edge.send, s.Wait) and not self._refuse(here, edge)), None):
            return edge
        full = self._path(here, goal, lambda origin, edge: edge.auto)
        raise _Halt(here, next((why for origin, edge in full if (why := self._refuse(origin, edge))), ""))

    @staticmethod
    def _path(start, goal, usable):
        queue, came = deque([(start, ())]), {start}
        while queue:
            place, path = queue.popleft()
            for edge in s.SCENES[place].edges:
                if edge.to in came or not usable(place, edge):
                    continue
                if start in s.WORLD and place not in s.WORLD and edge.to in s.WORLD:
                    continue                                      # 从大世界打开的页面，关掉以后还是原来那样：开关一下地图下不了坐骑
                if edge.to in goal:
                    return (*path, (place, edge))
                came.add(edge.to)
                queue.append((edge.to, (*path, (place, edge))))
        return ()

    def _tries(self, origin, edge):
        return self.options.escapes if origin == "unknown" else edge.tries

    def _refuse(self, origin, edge, confirmed=False, manual=False):
        """这条边现在为什么不能走。能走返回空串。"""
        send, step = edge.send, s.edge_id(origin, edge)
        if origin == "paid" and not self.options.leave_paid:
            return LEFT_ALONE
        if not edge.auto and not manual:
            return "这一步会改变游戏里的状态，不会自动做"
        if edge.gate and edge.gate not in self.options.gates:
            return s.GATES[edge.gate]
        if self._used[step] >= self._tries(origin, edge):
            return self._why.get(step, "没有反应")
        if isinstance(send, s.Wait):
            return ""
        if not self.options.consent:
            return "还没有勾选「我已了解键鼠模拟的封号风险」"
        if edge.risk == s.ASK and not confirmed:
            return MANUAL
        if isinstance(send, s.Job):
            if self.tools.job is None:
                return MANUAL
            if send.name == "restart" and self.restarts >= self.options.restarts:
                return f"这一趟已经自动重开过 {self.restarts} 次"
        # 按钮上的字只在国服核实过。Esc 和提示框上的「取消」是安全动作：认错了最多多开一次主菜单、少做一件事
        known = (edge.verified or send == s.NO) and (self._lang == "zh-CN" or not isinstance(send, s.Button))
        return "" if known or send == s.BACK or step in self.options.trust else MANUAL

    def _said(self, send, times, seconds):
        """这一步没成，给用户看的说法。"""
        if isinstance(send, s.Wait):
            return f"等了 {seconds:.0f} 秒还没变"
        count, end = (f" {times} 次", "都没有反应") if times > 1 else ("", "没有反应")
        if isinstance(send, s.Key):
            return f"按了{count} {s.key_for(send.action, self.options.keys).capitalize()} {end}"
        return f"点了{count}「{s.label(send)}」{end}" if isinstance(send, s.Button) else f"试了{count or '一次'}{s.label(send)}，没成功"

    def _walk(self, here, edge, pick=""):
        """走一条边：再看一眼，发，等到达证据。返回稳定下来的那一屏；没等到、或者画面变了没有发，返回 None。"""
        step = s.edge_id(here, edge)
        ready = self._aim(here, edge, pick)
        if ready is None:
            return None
        self._used[step] += 1
        if ready is False:
            self._why[step] = f"没找到「{pick or edge.send.words[0]}」"
            return None
        self._sent.append(step)
        start, before = self.tools.now(), self._last[0]
        seen = None if self._send(edge, ready) is False else self._await(here, edge)
        took, ok = round(self.tools.now() - start, 1), seen is not None and s.arrived(edge, here, seen.scene)
        if seen is not None and isinstance(edge.send, s.Wait):
            self._used[step] -= 1                                 # 等过了头才算用掉一次：进游戏加载一次，离开家园还要再加载一次
        self.tools.log(dict(event="edge", step=step, sent=pick or s.label(edge.send), ok=ok, to=seen.scene if seen else here,
                            words=list(seen.words) if seen else [], seconds=took))
        self._why[step] = "刚处理过，又回到了这一屏" if ok else self._said(edge.send, self._used[step], took)
        if here == "unknown" and not ok:
            self._deaf = self._deaf + 1 if _alike(before, self._last[0]) else 0
            if self._deaf >= 2:
                self._used[step] = self.options.escapes           # 连着两下都没反应，再按也没用
            elif not self._deaf:                                  # 换了一页，还是没见过的
                self._why[step] = f"按了{f' {self._used[step]} 次' if self._used[step] > 1 else ''} Esc，还是认不出来"
        return seen

    def _aim(self, here, edge, pick):
        """发之前再看一眼。画面变了（包括冒出付费画面）返回 None；按钮一直没找到返回 False；可以发了返回要点的地方。"""
        last, start, why = None, self.tools.now(), ""
        while True:
            look, seen = self._see()
            if seen.scene != here or seen.hot:                    # 刚才还是普通的付费页，这一眼可能已经在付钱了
                return None
            if here == "unknown" and (stop := self._still or hands_off(look)):      # 前几眼都像剧情，这一眼不像，也不按
                raise _Halt(here, stop[1], ask=stop[2], kind=stop[0])
            text = "".join(clean(word.text, look.lang) for word in look.words)
            if blocked := next((word for word in edge.unless if word in text), ""):
                raise _Halt(here, f"画面上写着「{blocked}」")
            if here in edge.arrive and any(word in text for word in edge.proof):
                raise _Halt(here, "看不出这一步有没有做成")       # 证据本来就在画面上，按了也证明不了什么
            self._stale = refusal(look)                           # 发之前就挂在画面上的提示，不是冲着这一步来的
            if not isinstance(edge.send, s.Button):
                return ()
            spot, why = CHECKS[edge.check](look) if edge.check else (find(look, edge.send, pick), "")
            if spot and last and max(abs(spot[0] - last[0]), abs(spot[1] - last[1])) <= STILL:
                return spot                                       # 连着两眼都在同一个地方才点
            last = spot
            if self.tools.now() - start >= FIND_S:
                if why:
                    raise _Halt(here, why)                        # 一直不该点：照实说为什么，不只说「没找到」
                return False
            self.tools.sleep(STEP)

    def _send(self, edge, spot):
        """发一次。只有现成流程自己说没做成时才返回 False。"""
        send = edge.send
        if isinstance(send, s.Wait):
            return None
        if not self._loose:
            self.tools.release()                                  # 作业可能还按着前进键
            self._loose = True
        if isinstance(send, s.Key):
            self.tools.key(s.key_for(send.action, self.options.keys), send.hold)
        elif isinstance(send, s.Button):
            self.tools.spot(*spot)
        else:
            self.restarts += send.name == "restart"
            return self._hand_over(send.name)
        return None

    def _hand_over(self, name):
        """交给外面现成的流程，做完才回来。"""
        self.tools.log(dict(event="job", name=name))
        done = self.tools.job(name)
        self._forget()
        return done

    def _await(self, here, edge):
        """等到达证据。到了别的认识的场景也回来，由上面重新找路。现成流程用掉的时间不算在里面。"""
        start = sent = self.tools.now()
        last, same = "", 0
        while self.tools.now() - start < edge.timeout:
            self.tools.sleep(STEP)
            look, seen = self._see()
            if (why := refusal(look)) and why != self._stale and not isinstance(edge.send, s.Wait):
                raise _Halt(here, f"游戏提示{why}")
            if edge.every and seen.scene == here and self.tools.now() - sent >= edge.every:
                self._send(edge, ())
                sent = self.tools.now()
            same = same + 1 if seen.scene == last else 1
            last = seen.scene
            if same < SAME:
                continue
            if s.arrived(edge, here, seen.scene):
                if not edge.proof or any(word in clean(row.text, look.lang) for row in look.words for word in edge.proof):
                    return seen
            elif seen.scene not in (here, "unknown", "loading"):
                return seen
        return None

    def _meet(self, conditions, goal, here):
        """都满足返回 True。有不满足的就交给现成流程，做完返回 False 让上面重新认。"""
        if not conditions:
            return True
        look, seen = self._see()
        if seen.scene not in goal:
            return False
        for condition in conditions:
            if condition.met(look, seen):
                continue
            key = f"条件：{condition.name}"
            if not condition.job or self.tools.job is None or not self.options.consent or self._used[key] >= 2:
                raise _Halt(here, f"还差一样：{condition.name}", ask="弄好以后再点继续。")
            self._used[key] += 1
            self._hand_over(condition.job)
            return False
        return True

    def _stopped(self, halt, goal):
        """松键、存图、写一句用户看得懂的话。登录和付款画面不存图。"""
        self.tools.release()
        try:
            shot = self.tools.keep(halt.scene) if halt.keep and halt.scene != "login" else ""
        except Exception:
            shot = ""                                             # 存不下来不影响停下
        self.tools.log(dict(event="stop", scene=halt.scene, why=halt.why))
        if not halt.scene:
            return Result(False, "", halt.why, tuple(self._sent))
        scene = s.SCENES[halt.scene]
        # 自己能离开这一屏、只是要去的页面打不开时，请用户去打开那个页面。已经在那一屏的不能再这么说
        leaves = halt.scene in s.WORLD or goal[0] not in s.WORLD and any(not self._refuse(halt.scene, edge) for edge in scene.edges)
        ask = halt.ask or (_by_hand(goal) if leaves and halt.scene not in goal else scene.ask)
        why = "" if halt.why == MANUAL and scene.where else halt.why        # 开头已经说清楚为什么要用户来了
        parts = (scene.head, why) if halt.kind in ("", "changing") else (why,)         # 凭画面上的字停下的，那半句已经说清是什么样了
        return Result(False, halt.scene, f"{'，'.join(filter(None, parts))}。{ask}", tuple(self._sent), shot or "", halt.kind)

    # ---- 打断 ----

    def _turned(self):
        return self._day is not None and game_day(self.tools.beijing()) != self._day

    def _rule(self, work, look, seen):
        return next((rule for rule in RULES if rule.hit(self, work, look, seen)), None)

    def _back(self, work, seen, **more):
        """用统一导航回到作业要的场景。"""
        self._waiting = None
        result = self._go(goals(work.need), work.conditions, seen)
        return Outcome(RESUME if result.ok else STOP, message=result.message, **more)

    def _user(self, work, seen):
        return Outcome(STOP, message=BUSY)

    def _boss(self, work, seen):
        if seen.scene in s.WORLD:                                 # 只看到领地提示，还没打起来：先离开，再回去
            able = self.tools.job is not None and self.options.consent
            if not able or self._hand_over("retreat") is False:
                return Outcome(STOP, message=f"进了首领的领地，{'没能离开' if able else '现在不能自动离开'}。请自己离开，再点继续。")
            seen = None
        return self._back(work, seen)

    def _wait(self, work, seen):
        """加载和动画自己会结束，等；等过了头才停。"""
        now, limit = self.tools.now(), s.SCENES[seen.scene].edges[0].timeout
        scene, since, last = self._waiting or ("", now, now)
        if scene != seen.scene or now - last > STALE_S:           # 隔了一阵子的是另一次加载，重新数
            since = now
        self._waiting = seen.scene, since, now
        if now - since < limit:
            return Outcome(WAIT)
        raise _Halt(seen.scene, f"等了 {limit:.0f} 秒还没变")

    def _fallen(self, work, seen):
        point, times = self._fall
        times = times + 1 if times and point == work.checkpoint else 1      # 中间有进展就重新数
        self._fall = work.checkpoint, times
        if times >= self.options.falls:
            raise _Halt(seen.scene, f"在同一个地方连着倒下 {times} 次")
        return self._back(work, seen, replan=True)

    def _lost(self, work, seen):
        return self._back(work, seen, replan=True)


def _alike(one, two):
    """两眼上的字大半一样，就当画面没变。"""
    old, new = ({clean(word.text, look.lang) for word in look.words} if look else set() for look in (one, two))
    return len(old & new) * 2 >= max(len(old), len(new))


def _by_hand(goal):
    want = {"world_ride": "骑上坐骑", "world_walk": "从坐骑上下来"}
    return f"请自己{want.get(goal[0]) or '打开「' + s.SCENES[goal[0]].name + '」'}，再点继续。"


def game_day(moment):
    """游戏日在北京时间凌晨 4 点换。moment 必须是北京时间。"""
    return (moment - timedelta(hours=4)).date()


# ---- 作业和检查点 ----

CHECKPOINTS = {"跑图": ("段", "航点"), "拾蛋": ("巢位",), "群落循环": ("群落",), "读仓库": ("箱", "页")}
_SAY = {"段": "第 {} 段", "航点": "第 {} 个航点", "巢位": "巢位 {}", "群落": "群落 {}", "箱": "第 {} 箱", "页": "第 {} 页"}


@dataclass(frozen=True)
class Checkpoint:
    """做到哪了。被打断以后从这里接着做；save/load 用来写进记录文件，软件重开也能接上。"""
    job: str
    where: tuple

    @classmethod
    def at(cls, job, **where):
        if job not in CHECKPOINTS or set(where) != set(CHECKPOINTS[job]):
            raise ValueError(f"「{job}」的检查点要写清 {'、'.join(CHECKPOINTS.get(job, ('是哪种作业',)))}")
        return cls(job, tuple((name, where[name]) for name in CHECKPOINTS[job]))

    def save(self):
        return {"job": self.job, "where": dict(self.where)}

    @classmethod
    def load(cls, data):
        try:
            return cls.at(data["job"], **data["where"])
        except (KeyError, TypeError, ValueError):
            return None                                           # 坏了就当没有，从头做

    def __str__(self):
        return "，".join((self.job, *(_SAY[name].format(value) for name, value in self.where)))


@dataclass(frozen=True)
class Work:
    """正在做的作业：要在哪一屏做、哪些画面是它自己造成的、做到哪了。"""
    name: str
    need: object = "world_ride"
    conditions: tuple = ()
    expects: tuple = ()                                           # 作业自己正在打开的画面，比如传送时的大地图和加载
    fights: bool = False                                          # 群落循环：打小怪是预期的，不算打断
    checkpoint: Checkpoint | None = None

    def fine(self, seen):
        return not seen.territory and (seen.scene in (*goals(self.need), *self.expects) or self.fights and seen.scene == "battle")


@dataclass(frozen=True)
class Outcome:
    verdict: str                                                  # 等、处理完接着做、停下等用户
    rule: str = ""
    message: str = ""
    checkpoint: Checkpoint | None = None
    new_day: bool = False                                         # 过了凌晨 4 点，当天的账本要换新
    replan: bool = False                                          # 人不在原来的地方了，路线要重新算


@dataclass(frozen=True)
class Rule:
    name: str
    hit: Callable                                                 # (导航, 作业, 观察, 场景) → 是不是这一种
    handle: Callable


def _on(*names):
    return lambda nav, work, look, seen: seen.scene in names and not work.fine(seen)


# 规划 3.5 节的打断表，一行一条，从上往下先中先算
RULES = (
    Rule("用户接管", lambda nav, work, look, seen: look is not None and look.user, Navigator._user),
    Rule("付费页面", _on("paid"), Navigator._back),
    Rule("掉线或闪退", _on("offline", "launcher", "title", "login", "update", *s.SENT_OUT), Navigator._lost),
    Rule("倒下", _on("defeated"), Navigator._fallen),
    Rule("进了首领领地或首领战", lambda nav, work, look, seen: seen.scene == "boss_battle" or seen.territory, Navigator._boss),
    Rule("进了普通战斗", _on("battle"), Navigator._back),
    Rule("每天 4 点刷新", lambda nav, work, look, seen: nav._turned() and (work.fine(seen) or seen.scene in ("reward", "monthly_card")), Navigator._back),
    Rule("弹窗", _on("popup", "notice", "reward", "monthly_card", "home_exit", "home_enter"), Navigator._back),
    Rule("剧情对话", _on("dialogue"), Navigator._back),
    Rule("过场动画、加载", _on("loading", "cutscene"), Navigator._wait),
    Rule("进了家园、副本等别的场景", lambda nav, work, look, seen: not work.fine(seen), Navigator._back),
)
