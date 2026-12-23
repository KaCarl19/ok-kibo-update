"""新方案群落决策。无键鼠依赖，默认所有证据均缺失。"""
from dataclasses import dataclass
from math import isfinite
from .capture_cards import CardWheel
from .lineage import SPECIES,attackable,lineage

SPECIAL=frozenset(("special_kibo","rare_kibo","shiny","异色","星彩","闪光","珍迹"))
NORMAL="ordinary"


@dataclass(frozen=True)
class Sight:
    session: int
    epoch: int
    region: str
    site: str
    spawn: str
    target: str
    species: str
    frame: float
    kind: str="unknown"
    locked: bool=False
    world: bool=False
    at_site: bool=False
    passive_team: bool=False
    no_pending_damage: bool=False
    isolated_normal: bool=False
    known_clear: bool=False
    single_target: bool=False
    non_damaging: bool=False
    aimed: bool=False
    bag_space: bool=False
    free_cards: int=0
    skill_ready: bool=False
    wheel: CardWheel | None=None

    @property
    def identity(self):
        return (self.session,self.epoch,self.region,self.site,self.spawn,self.target,self.species,self.kind)


def valid_time(value):
    return type(value) in (int, float) and 0 < value < float("inf")


def valid_identity(value):
    """Python 数值相等不代表同一会话。例如 True 和 1 不能互换。"""
    return (type(value) is tuple and len(value) == 8
            and all(type(n) is int and n > 0 for n in value[:2])
            and all(type(s) is str and s.strip() for s in value[2:])
            and value[2] in ("fls", "xysg") and value[6] in SPECIES
            and (value[7] == NORMAL or value[7] in SPECIAL))


def intent(s,scope,now,*,include_family=False):
    if not isinstance(s,Sight) or not valid_time(now) or not valid_time(s.frame) or not 0<=now-s.frame<=.25:
        return None
    if (not valid_identity(s.identity) or type(scope) is not tuple or len(scope) != 5
            or not all(type(v) is int and v > 0 for v in scope[:2]) or s.identity[:4]!=scope[:4]
            or s.species not in lineage(scope[4],include_family)
            or any(flag is not True for flag in (s.locked,s.world,s.at_site,s.passive_team,s.no_pending_damage))):
        return None
    if s.kind in SPECIAL:
        if (SPECIES[s.species][6] is True and s.non_damaging is True and s.aimed is True and s.bag_space is True
                and type(s.free_cards) is int and s.free_cards>0
                and type(s.wheel) is CardWheel and s.wheel.ready_for_capture(s.free_cards)):
            return "capture"
    elif s.kind==NORMAL and attackable(s.species) and all(flag is True for flag in
            (s.isolated_normal,s.known_clear,s.single_target,s.skill_ready)):
        return "attack"
    return None


class Encounter:
    """一次仅服务选定群落。回执缺失、疑似特殊或转场会冻结攻击。"""
    def __init__(self,session,epoch,region,site,species,limit=1,*,include_family=False):
        if type(limit) is not int or not 1<=limit<=100:
            raise ValueError("循环次数无效")
        self.scope=(session,epoch,region,site,species)
        self._include_family=include_family is True
        self.limit=limit
        self.completed=set()
        self.pending=None
        self.protected=False
        self.samples=[]
        self.last=0.
        self.closed=False
        self.retry_at=0.
        self.throws=0
        self.protected_id=None
        self.pending_wheel=None
        self.checked_at=0.

    def intent(self,s,now):
        return intent(s,self.scope,now,include_family=self._include_family)

    def cancel(self):
        self.closed=True
        self.protected=True
        self.pending=None
        self.pending_wheel=None
        self.samples.clear()

    def observe(self,s,now):
        if self.closed:
            return None
        action=self.intent(s,now)
        if self.pending is not None:
            sent_action, identity, sent = self.pending
            if (not action or action != sent_action or s.identity != identity
                    or not valid_time(sent) or now < self.checked_at or now > sent+8.
                    or s.frame <= max(sent, self.last)
                    or (action == "attack" and self.protected)
                    or (action == "capture" and (s.identity != self.protected_id or s.wheel != self.pending_wheel))):
                self.cancel()
            else:
                self.last, self.checked_at = s.frame, now
            return None
        if (not isinstance(s,Sight) or not valid_time(s.frame) or s.frame<=self.last
                or s.kind!=NORMAL or not attackable(s.species) or s.known_clear is not True or s.isolated_normal is not True):
            self.protected=True
        if (isinstance(s, Sight) and type(s.kind) is str and type(s.species) is str
                and s.kind in SPECIAL and s.species in SPECIES):
            if self.protected_id is not None and self.protected_id != s.identity:
                self.closed = True
                self.samples.clear()
                return None
            self.protected_id = s.identity
        if not action or s.frame<=self.last or now<self.retry_at or s.spawn in self.completed:
            self.samples.clear()
            return None
        self.last=s.frame
        if action=="attack" and self.protected:
            self.samples.clear()
            return None
        if action=="capture":
            if self.protected_id is None:
                self.protected_id=s.identity
            if self.protected_id!=s.identity or self.throws>=3:
                self.closed=True
                return None
        if self.samples and (s.identity!=self.samples[-1].identity or s.frame-self.samples[-1].frame>.25
                             or action=="capture" and s.wheel!=self.samples[-1].wheel):
            self.samples.clear()
        self.samples=(self.samples+[s])[-5:]
        if len(self.samples)<3 or s.frame<self.samples[0].frame+.12:
            return None
        return action

    def acknowledge(self,identity,outcome,frame,now):
        if self.closed or not self.pending:
            return False
        action,expected,sent=self.pending
        if (not valid_time(sent) or not valid_time(now) or now < max(sent, self.checked_at) or now > sent+8.
                or not valid_identity(expected) or expected[:4] != self.scope[:4]
                or action not in ("attack", "capture")
                or (action == "attack" and (self.protected or expected[7] != NORMAL))
                or (action == "capture" and (expected != self.protected_id or expected[7] not in SPECIAL))):
            self.cancel()
            return False
        if not valid_identity(identity) or identity!=expected:
            return False
        if type(outcome) is not str or outcome not in (("caught", "escaped") if action == "capture" else ("hit", "defeated")):
            self.cancel()
            return False
        if not valid_time(frame) or not max(sent,self.last)<frame<=now or now > frame+.25:
            return False
        if action=="capture":
            if outcome=="caught":
                self.closed=True
            elif outcome=="escaped" and self.throws<3:
                self.retry_at=frame+1.
            else:
                self.closed=True
        elif outcome=="defeated":
            self.completed.add(identity[4])
            self.retry_at=frame+1.
            self.closed=len(self.completed)>=self.limit
        elif outcome=="hit":
            self.retry_at=frame+.25
        else:
            self.closed=True
        self.samples.clear()
        self.last=frame
        self.pending=None
        self.pending_wheel=None
        return True


def map_checked(s,service,site,wall):
    """把地图服务的疑似/已确认标记和实时提示与独立锁定证据叠加，只能收紧权限。"""
    from dataclasses import replace
    from math import dist
    if not isinstance(s,Sight) or not valid_time(wall):
        return None
    try:
        with service._lock:
            state=service.state()
            stamp=service.fix_frame_at
            if (type(service.generation) is not int or type(s.epoch) is not int or s.epoch <= 0
                    or service.generation!=s.epoch or not state.located or state.region!=s.region
                    or getattr(state, "provisional", False) or getattr(service, "restart_requested", False)
                    or getattr(service, "_pending_locator_reset", None) is not None
                    or service._child_session is not True or not valid_time(stamp)
                    or not 0<=wall-stamp<=.35 or not valid_time(state.m_per_px)
                    or site.sid!=s.site or site.region!=s.region or site.category!="kiboHabitat"
                    or not all(isfinite(v) for v in (site.x,site.y,state.x,state.y))
                    or dist((site.x,site.y),(state.x,state.y))*state.m_per_px>15.):
                return None
            clear=not state.notice
            for m in service.kibo_marks.marks(s.region,include_suspect=True):
                radius=m.get("radius")
                if (not valid_time(radius) or not isfinite(m["x"]) or not isfinite(m["y"])
                        or dist((m["x"],m["y"]),(state.x,state.y))*state.m_per_px<=150.+radius):
                    clear=False
                    break
            return replace(s,known_clear=s.known_clear is True and clear)
    except (KeyError,ValueError,TypeError,AttributeError,OverflowError):
        return None
