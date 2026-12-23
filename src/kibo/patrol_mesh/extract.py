"""本机 2868078 内置资源离线解包。仅接受已验证的 Recast 主图文件。"""
import argparse
import hashlib
import io
import json
import math
import os
from pathlib import Path
import struct
import tempfile
import zipfile

import numpy as np

# 顺序为 metadata、offset、tiles、settings。取自本地，逐项比对公开来源摘要。
# https://github.com/X-Zero-L/AzurPromiliaData/blob/main/apc/nav_meshes.json
FILES = {
    'xysg': (
        ('tkotwlkvlu42f8jbg5lw', '4767d36922c8b09d2a2edbb54fa4ace46887d3124336c325125616f5db1f2c28'),
        ('39rfimfwzzkhioabrscxnw', 'e211e586b5891553a79247bf83cd65c36a2b0c6c3e562b932c3d1106ba904d11'),
        ('yfrsnssm3xaoiierne6mna', 'f3ca5a28686a903d7ad65a09ff9b76b10cf5f7e7adde2a2f5dbb7b1498c42c47'),
        ('5h2mwatluaxmmhemrny5q', '5bf28330a23e71ac31e532cae0dae64739634567f2a3c77812b910948eb2a0ef')),
    'fls': (
        ('xldfzq2yqds4bghr43rwma', '85d7f1cd405074a40970266a4bdf3fc663a18363e4b4c4f731e87f751f35e180'),
        ('wpsxa9jgzjzk8fpa6xtyma', '26729ce4700f51199c22630c029294327409806ce676e668f8c958a9e0d35d43'),
        ('c5ud1jxgjoo5bgdvi5lqg', '180a1b249901fd5f1f77340c4219039a92502b6078674a0be975abd86f55a2df'),
        ('ce7e4rhekzxxews8fdk4q', '6fc81c95cc271c58fb91e6068e11156b4327ee240a14890ac1117c123e13bcdd')),
}
COUNTS = {'xysg': (287700, 348295, 824941), 'fls': (421806, 535126, 1301659)}
# world_planes.json 的 map_offset 和 scene_size。底图坐标右下为正。
MAPS = {'xysg': (11., -44., 2100.), 'fls': (600., 600., 2500.)}
VERSION = '2868078'


def check(ok, label):
    if not ok:
        raise ValueError(label)


def read_verified(root, name, digest):
    path = root / (name + '.r')
    check(path.stat().st_size <= 64 * 1024 ** 2, '资源大小异常')
    data = path.read_bytes()
    check(hashlib.sha256(data).hexdigest() == digest, '资源版本或摘要不符 ' + name)
    return data


def transform(settings):
    def xyz(key):
        return np.array([settings[key][k] for k in 'xyz'], dtype=np.float64)
    rx, ry, rz = xyz('rotation')
    check(rx == rz == 0, '暂不支持倾斜网格')
    s, c = math.sin(math.radians(ry)), math.cos(math.radians(ry))
    rot = np.array([[c, 0., s], [0., 1., 0.], [-s, 0., c]])
    origin = xyz('forcedBoundsCenter') - rot @ (xyz('forcedBoundsSize') / 2)
    return rot, origin


def decode(meta, offsets, tiles, settings):
    check(len(meta) == 34 and meta[:2] == b'MJ', '不支持的地图元数据')
    version, width, depth, dx, dz = struct.unpack_from('<iii2f', meta, 14)
    check(version == 2 and 0 < width <= 4096 and 0 < depth <= 4096, '图幅异常')
    check(len(offsets) == 16 + width * depth * 16 and
          struct.unpack_from('<4i', offsets) == (0, 0, width, depth), '索引尺寸错误')
    for size, key in [(dx, 'tileSizeX'), (dz, 'tileSizeZ')]:
        check(size > 0 and abs(settings[key]*settings['cellSize'] - size) < 1e-4, '分块尺寸不符')
    table = np.frombuffer(offsets, '<u8', offset=16).reshape(-1, 2)
    verts, faces, tags, ids, links, starts, first = [], [], [], [], [], [0], [0]
    end = nv = 0
    node = struct.Struct('<IIIbi')
    edge = struct.Struct('<IIB')
    for i, (off, length) in enumerate(table.tolist()):
        check(off == end and length >= 12 and off+length <= len(tiles), '分块越界')
        end = off+length
        count, size, nt = struct.unpack_from('<III', tiles, off)
        p = off+12
        check(count == 3*nt and p+4*count+12*size+nt*node.size <= end, '分块头异常')
        tri = np.frombuffer(tiles, '<u4', count, p).reshape(-1, 3)
        p += count*4
        xyz = np.frombuffer(tiles, '<i4', size*3, p).reshape(-1, 3)
        p += size*12
        if nt:
            check(tri.max() < size, '三角索引越界')
            x0, z0 = i % width * dx, i // width * dz
            # 分块顶点已经包含格子位移，单位毫米。
            for col, start, extent in [(0, x0, dx), (2, z0, dz)]:
                check(xyz[:, col].min() >= start*1000-2 and
                      xyz[:, col].max() <= (start+extent)*1000+2, '分块坐标错误')
            verts.append(xyz)
            faces.append(tri+nv)
            nv += size
        first.append(first[-1] + nt)
        for _ in range(nt):
            check(p+node.size <= end, '节点截断')
            key, walk, flags, reserved, amount = node.unpack_from(tiles, p)
            p += node.size
            check(walk == 1 and reserved == 0 and flags in (0, 256, 1024)
                  and 0 <= amount <= 64 and p+amount*edge.size <= end, '未知节点格式')
            tags.append(flags >> 8)
            ids.append(key)
            for _ in range(amount):
                links.append(edge.unpack_from(tiles, p)[0])
                p += edge.size
            starts.append(len(links))
        check(p == end, '分块尾错位')
    check(end == len(tiles) and ids, '空图或尾部残留')
    unique, inverse = np.unique(np.concatenate(verts), axis=0, return_inverse=True)
    triangles = inverse.ravel()[np.concatenate(faces)].astype(np.int32)
    rot, origin = transform(settings)
    vertices = (unique / 1000.) @ rot.T + origin
    ids = np.array(ids, dtype=np.uint32)
    order = ids.argsort()
    lookup = ids[order]
    check(np.all(lookup[1:] > lookup[:-1]), '重复节点')
    dest = np.asarray(links, dtype=np.uint32)
    pos = np.searchsorted(lookup, dest)
    check(np.all(pos < len(ids)) and np.array_equal(lookup[pos], dest), '连接指向图外')
    return dict(vertices=vertices, triangles=triangles, tags=np.asarray(tags, np.uint8),
                links=order[pos].astype(np.int32), link_starts=np.asarray(starts, np.int32),
                tile_starts=np.asarray(first, np.int32), grid=np.array([width, depth, dx, dz]),
                origin=origin, rotation=rot)


def export(root, output, region):
    parts = [read_verified(root, *pair) for pair in FILES[region]]
    with zipfile.ZipFile(io.BytesIO(parts[-1])) as archive:
        settings = json.loads(archive.read('graph0.json'))
    arrays = decode(*parts[:3], settings)
    counts = tuple(len(arrays[key]) for key in ('vertices', 'triangles', 'links'))
    check(counts == COUNTS[region], '网格统计与版本不符')
    arrays.update(region=region, version=VERSION, map_params=MAPS[region],
                  source_sha256=[pair[1] for pair in FILES[region]])
    with tempfile.NamedTemporaryFile(dir=output, suffix='.npz', delete=False) as f:
        name = Path(f.name)
    try:
        np.savez_compressed(name, **arrays)
        with np.load(name, allow_pickle=False) as saved:
            check(all(np.array_equal(saved[k], a) for k, a in arrays.items()), '回读校验失败')
        os.replace(name, output / (region+'.npz'))
    finally:
        name.unlink(missing_ok=True)
    print(region, '顶点/三角面/有向边', *counts, '校验通过')



