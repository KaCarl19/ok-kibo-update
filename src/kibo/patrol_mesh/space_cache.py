"""将三个原生体素包的索引分别导出为本地 NPZ。绝不将缺少的格子补成开放。"""
import argparse
import hashlib
import json
from pathlib import Path
import numpy as np

from .vol import Volume,load,PACKS,VERSION,check,NODE,EDGE


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(folder,r,v,versions,source):
    name=f'{r}-space-{v.scale}m.npz'
    path=folder/name
    keys=sorted(v.chunks)
    masks,mixed,prefix,bits=zip(*(v.chunks[k] for k in keys))
    offsets=np.cumsum([0]+[len(a) for a in bits],dtype=np.int64)
    # 分块内部使用原生 Y,Z,X 顺序，位图小端；不重采样或混合两种精度。
    arrays=dict(schema=1,region=r,version=VERSION,manifests=versions,source_sha256=source,
                scale=v.scale,base=v.base,ny=v.ny,bounds=v.bounds,
                chunks=np.asarray(keys,dtype=np.int32),full=np.stack(masks),mixed=np.stack(mixed),
                prefix=np.stack(prefix),offsets=offsets,bits=np.concatenate(bits),
                nodes=v.nodes,starts=v.starts,edges=v.edges)
    tmp=folder/(name+'.pending')
    if not tmp.exists():
        with tmp.open('xb') as f:
            np.savez_compressed(f,**arrays)
    with np.load(tmp,allow_pickle=False) as data:
        check(set(arrays)==set(data.files) and all(np.array_equal(value,data[k]) for k,value in arrays.items()),
              '导出数组未逐项还原')
    entry=dict(name=name,region=r,metres=v.scale,version=VERSION,manifests=list(versions),
               source_sha256=source,sha256=digest(tmp),nodes=len(v.nodes),
               edges=len(v.edges),chunks=len(keys),size=tmp.stat().st_size)
    clone=read(tmp,entry)
    check(clone.verify_nodes()==len(v.nodes),'节点复原失败')
    tmp.replace(path)
    return entry


def read(path,entry):
    r=entry['region']
    check(r in PACKS and entry['version']==VERSION and entry['source_sha256'] in {h for _,h in PACKS[r]}
          and entry['sha256']==digest(path),'索引版本、来源或摘要失配')
    v=object.__new__(Volume)
    with np.load(path,allow_pickle=False) as d:
        check(d['schema']==1 and str(d['version'])==VERSION and str(d['region'])==r
              and str(d['source_sha256'])==entry['source_sha256']
              and d['manifests'].tolist()==entry['manifests'],'索引清单失配')
        v.base=float(d['base'])
        v.scale=int(d['scale'])
        check(v.scale==entry['metres'] and v.scale in (1,2),'精度异常')
        v.side=64//v.scale
        v.ny=int(d['ny'])
        v.bounds=tuple(d['bounds'].tolist())
        v.nodes,v.starts,v.edges=d['nodes'],d['starts'],d['edges']
        check(v.nodes.dtype==NODE and v.edges.dtype==EDGE and len(v.starts)==len(v.nodes)+1
              and v.starts[-1]==len(v.edges),'邻接索引失配')
        keys,full,mixed,prefix,offsets,bits=(d[k] for k in ('chunks','full','mixed','prefix','offsets','bits'))
        check(len(keys)==len(full)==len(mixed)==len(prefix)==entry['chunks']==len(offsets)-1
              and offsets[0]==0 and offsets[-1]==len(bits)
              and np.array_equal(np.diff(offsets),prefix[:,-1]),'分块索引失配')
        v.chunks={tuple(map(int,k)):(full[i],mixed[i],prefix[i],bits[offsets[i]:offsets[i+1]])
                  for i,k in enumerate(keys)}
        check(len(v.chunks)==len(keys),'重复分块')
    return v


def cached(folder,region):
    manifest=json.loads((folder/'space-manifest.json').read_text('utf8'))
    rows=[e for e in manifest if e['region']==region]
    check([e['source_sha256'] for e in rows]==[h for _,h in PACKS[region]],'缺少原生包')
    volumes=[]
    for entry in rows:
        name=f"{region}-space-{entry['metres']}m.npz"
        check(entry['name']==name,'索引文件名不符')
        volumes.append(read(folder/name,entry))
    return tuple(volumes)


