"""用原生导航三角面独立否决体素通道。只减不增。"""
import math
import numpy as np


def clip(poly,axis,bound,sign):
    out=[]
    if not poly:
        return out
    a=poly[-1]
    for b in poly:
        da,db=sign*(a[axis]-bound),sign*(b[axis]-bound)
        if (da<0)!=(db<0):
            t=da/(da-db)
            out.append(tuple(x+t*(y-x) for x,y in zip(a,b)))
        if db>=0:
            out.append(b)
        a=b
    return out


def intervals(mesh,a,b,radius):
    """矩形包含圆头走廊。网格分块只作粗筛，之后在世界坐标逐面裁剪。"""
    dx,dz=b[0]-a[0],b[1]-a[1]
    length=math.hypot(dx,dz)
    c,s=(dx/length,dz/length) if length else (1.,0.)
    w,h,sx,sz=mesh.grid
    pts=(np.array([[x,0,z] for x,z in (a,b)])-mesh.origin) @ mesh.rot
    margin=math.sqrt(2)*radius+.003
    xmin,zmin=pts[:,[0,2]].min(axis=0)-margin
    xmax,zmax=pts[:,[0,2]].max(axis=0)+margin
    columns=range(max(0,math.floor(xmin/sx)),min(int(w),math.floor(xmax/sx)+1))
    indices=[]
    for j in range(max(0,math.floor(zmin/sz)),min(int(h),math.floor(zmax/sz)+1)):
        for i in columns:
            k=int(j*w+i)
            indices.extend(range(mesh.first[k],mesh.first[k+1]))
    if not indices:
        return []
    v=mesh.vertices[mesh.triangles[indices]]
    x,z=v[:,:,0]-a[0],v[:,:,2]-a[1]
    u,l=x*c+z*s,z*c-x*s
    inside=((u.max(1)>=-radius)&(u.min(1)<=length+radius)&
            (l.max(1)>=-radius)&(l.min(1)<=radius))
    blocks=[]
    for poly in np.stack((u[inside],l[inside],v[inside,:,1]),axis=-1).tolist():
        for axis,edge,sign in ((0,-radius,1),(0,length+radius,-1),(1,-radius,1),(1,radius,-1)):
            poly=clip(poly,axis,edge,sign)
            if not poly:
                break
        if poly:
            heights=[p[2] for p in poly]
            blocks.append((min(heights)-.001,max(heights)+.001))
    merged=[]
    for lo,hi in sorted(blocks):
        if merged and lo<=merged[-1][1]:
            merged[-1]=(merged[-1][0],max(hi,merged[-1][1]))
        else:
            merged.append((lo,hi))
    return merged


def subtract(spans,forbidden):
    if not spans:
        return spans
    result=list(spans)
    for a,b in forbidden:
        next_set=[]
        for lo,hi in result:
            if b<=lo or a>=hi:
                next_set.append((lo,hi))
            else:
                if lo<a:
                    next_set.append((lo,a))
                if b<hi:
                    next_set.append((b,hi))
        result=next_set
    return result

