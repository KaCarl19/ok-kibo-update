"""仅供离线复核的候选台阶。不会写入游戏任务。"""
import argparse
import itertools
import json
import math
from pathlib import Path

from .corridor import SITES, Surface, PACKS, load, guarded, inspect_site


def footprint(mesh, volumes, pixel, radius=5,outer=1):
    pos = mesh.world(*pixel)
    h = mesh.levels(*pos)
    if len(h)!=1:
        return None
    y = h[0]
    spans = guarded(mesh,volumes,pos,pos,radius)
    if not spans:
        return None
    # 第一段从地面以上开始的开区；更高的第二个开区不能穿过封顶。
    band = next(((a,b) for a,b in spans if b > y+.35), None)
    if not band or not -1 <= band[0]-y <= 3.25 or band[1]-y < 62:
        return None
    # 一米格采样加边界。用于淘汰多层、落水及位置误差敏感端点。
    offsets = [(0,0)]+[(radius*math.cos(i*math.pi/12),radius*math.sin(i*math.pi/12)) for i in range(24)]
    offsets += [(i,k) for i in range(-radius,radius+1) for k in range(-radius,radius+1)
                if 0 < i*i+k*k < radius*radius]
    err = 0.
    for dx,dz in offsets:
        hits = mesh.hits(pos[0]+dx,pos[1]+dz)
        if not hits or len({ht for ht,_ in hits})!=1 or any(tag==1 for _,tag in hits):
            return None
        err = max(err,abs(hits[0][0]-y))
        if abs(hits[0][0]-y)>(1 if math.hypot(dx,dz)<=5 else outer):
            return None
    return dict(pixel=pixel,y=y,variation=round(err,4))


def candidate_endpoints(mesh, volumes, pixel, limit=8, far=False):
    mpp = mesh.map_params[2]/8192
    step = round((10 if far else 4)/mpp)
    offsets = sorted((i*i+j*j,i*step,j*step) for i in range(-6,7) for j in range(-6,7)
                     if i*i+j*j<=36)
    out = []
    orig = mesh.at_pixel(*pixel)[0]
    for _,dx,dz in offsets:
        point = pixel[0]+dx,pixel[1]+dz
        ys = mesh.at_pixel(*point)
        if len(ys)!=1 or abs(ys[0]-orig)>(10 if far else 3):
            continue
        cand = footprint(mesh,volumes,point)
        if cand:
            cand['shift_m'] = round(math.hypot(dx,dz)*mpp,2)
            out.append(cand)
            if len(out)>=limit:
                break
    return out


def search(name,mesh,volumes,far=False):
    region,p,q = SITES[name]
    aa,bb = [candidate_endpoints(mesh,volumes,u,limit=15 if far else 8,far=far) for u in (p,q)]
    options = sorted(itertools.product(aa,bb),key=lambda pair:sum(x['shift_m'] for x in pair))
    best = None
    for a,b in options:
        if not 15<=a['y']-b['y']<=32 or math.dist(a['pixel'],b['pixel'])*mesh.map_params[2]/8192>150:
            continue
        sites = {name:(region,a['pixel'],b['pixel'])}
        detail = inspect_site(name,mesh,volumes,sites)
        first = detail['first_shared_with_2m_margin_m']
        if first is None:
            continue
        # 至少有连续 15 米的共同开放高度用于后续评估，不代表坐骑可达。
        ceiling = min(end[1] for end in detail['end_bands'])
        horizon = next((hi for lo,hi in detail['common_open_m'] if lo<=first<hi), first)
        if min(ceiling,horizon)-first < 15 or first-b['y']>45 or detail['distance_m']>150:
            continue
        score = first-b['y']+.35*(a['shift_m']+b['shift_m'])+2*(a['variation']+b['variation'])
        if best is None or score < best[0]:
            best = score, dict(A=a,B=b,minimum_rise_from_low_m=round(first-b['y'],3),
                               ceiling_m=min(ceiling,horizon), **detail)
        if score<25 or (far and first-b['y']<29):
            break
    return best[1] if best else None



