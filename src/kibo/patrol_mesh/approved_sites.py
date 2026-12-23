"""按真实禁飞边界和硬障碍重审全部标定走廊，旧试点不作放行依据。"""
from pathlib import Path
import json
import sys
import math

from .preview import verified_mesh
from .corridor import load,inspect_site
from .sites import footprint
from .extract import check


def allowed(region,scale):
    from src.kibo.no_go import Zone,definitions
    from src.kibo.obstacles import regional,BUFFER_M
    zones=[Zone(dict(s,margin_m=s['margin_m']+10),scale) for s in definitions(region)]
    obstacles=regional(region,scale,buffer_m=BUFFER_M+10)
    check(obstacles is not None and zones,'禁飞数据缺失')
    return lambda a,b: not any(z.crosses(a,b) for z in zones) and not obstacles.crosses(a,b)


def interior(region,scale,a,b,margin=30):
    """有符号距离的变化不超过路程。按两端距离下界认证整段，临界段细分。"""
    from src.kibo.boundary import signed_distance
    check(math.isfinite(scale) and scale>0 and all(math.isfinite(x) and 0<=x<8192 for p in (a,b) for x in p),
          '地图比例或坐标无效')
    def d(p):
        v=signed_distance(region,*p)
        check(v is not None and math.isfinite(v) and v*scale>=margin,'缺红线或离红线不足三十米')
        return v*scale
    def certify(p,q,dp,dq):
        length=math.dist(p,q)*scale
        if dp+dq>=2*margin+length:
            return min(dp,dq,(dp+dq-length)/2)
        check(length>.01,'不能确认全段红线余量')
        mid=tuple((x+y)*.5 for x,y in zip(p,q))
        dm=d(mid)
        return min(certify(p,mid,dp,dm),certify(mid,q,dm,dq))
    return certify(a,b,d(a),d(b))


def distance(region,scale,a,b,category):
    from src.kibo import susu
    dx,dy=b[0]-a[0],b[1]-a[1]
    distances=[]
    for p in susu.load().points:
        if p.category==category and p.region==region:
            t=max(0,min(1,((p.x-a[0])*dx+(p.y-a[1])*dy)/(dx*dx+dy*dy or 1)))
            distances.append(math.hypot(p.x-a[0]-t*dx,p.y-a[1]-t*dy)*scale)
    check(distances and all(map(math.isfinite,distances)),'缺少有效图鉴点 '+category)
    return min(distances)


def challenge_distance(region,scale,a,b):
    return distance(region,scale,a,b,'exploreChallenge')


def clearance(region,scale,a,b):
    result={'boundary':interior(region,scale,a,b)}
    for category,limit in [('exploreChallenge',60),('kiboDuel',60),('kiboHabitat',35),('boss',110)]:
        value=distance(region,scale,a,b,category)
        check(value>=limit,'全段距图鉴点不足 '+category)
        result[category]=value
    check(allowed(region,scale)(a,b),'标定走廊与禁飞区或硬障碍相交')
    return {k:round(v,3) for k,v in result.items()}


def single(mesh,v):
    p=[4372,1394]
    check(mesh.region=='xysg' and mesh.map_params[2]==2100,'区域或地图比例不符')
    minima=clearance(mesh.region,2100/8192,p,p)
    fp=footprint(mesh,v,p,15,outer=2)
    check(bool(fp),'缺少十五米内单层地面或上方净空')
    x,z=mesh.world(*p)
    for i in range(-30,31):
        for j in range(-30,31):
            r2=i*i+j*j
            if r2>900:
                continue
            hits=mesh.hits(x+i*.5,z+j*.5)
            check(len({h for h,_ in hits})==1 and not any(t==1 for _,t in hits)
                  and abs(hits[0][0]-fp['y'])<=(1 if r2<=100 else 2),'半米核验不通过')
            fp['variation']=max(fp['variation'],round(abs(hits[0][0]-fp['y']),4))
    return dict(region=mesh.region,A=fp,limits_m=minima,mode='REGISTER')


def review(mesh,v,site):
    check(site==single(mesh,v),'单点场地或边界已变化')



