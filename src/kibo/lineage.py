"""群落仅扩展明确的前后形态。物种资格不能代替画面中的特殊个体判断。"""
from dataclasses import dataclass
from .species_index import SPECIES


def lineage(sid, include_family=False, *, table=SPECIES):
    if type(sid) is not str or not sid or sid not in table:
        return ()
    group=table[sid][1]
    if include_family is not True or type(group) is not int or group<=0:
        return (sid,)
    members=[sid]
    for direction in (-1,1):
        current=sid
        slot,reverse=(3,4) if direction<0 else (4,3)
        while True:
            row=table[current]
            other=row[slot]
            if not other:
                break
            if other not in table or other in members:
                return (sid,)
            peer=table[other]
            if (peer[1]!=group or peer[reverse]!=current or
                    (peer[2]-row[2])*direction<=0):
                return (sid,)
            if direction<0:
                members.insert(0,other)
            else:
                members.append(other)
            current=other
    return tuple(members)


def attackable(sid):
    row=SPECIES.get(sid) if type(sid) is str else None
    return row is not None and row[5]==0 and row[6] is True


@dataclass(frozen=True)
class GroupTarget:
    region: str
    site: str
    species: str
    include_family: bool = True

    @classmethod
    def select(cls,point,include_family=True):
        if (point.category!="kiboHabitat" or point.region not in ("fls","xysg")
                or type(point.sid) is not str or not point.sid.strip()
                or type(point.sub) is not str or point.sub not in SPECIES
                or point.name!=SPECIES[point.sub][0]):
            raise ValueError("群落物种编号或名称未核实，禁止自动操作")
        return cls(point.region,point.sid,point.sub,include_family is True)

    @property
    def ids(self):
        return lineage(self.species,self.include_family)

    @property
    def description(self):
        names=[SPECIES[i][0]+("" if attackable(i) else "（禁攻）") for i in self.ids]
        return " → ".join(names) if names else "未知物种，禁止自动操作"

    def encounter(self,session,epoch,limit=1):
        from .encounter import Encounter
        return Encounter(session,epoch,self.region,self.site,self.species,limit,
                         include_family=self.include_family)
