"""只读本机 S3PK v4 体素与通行节点。候选可通行仅代表原图编码。"""
import hashlib
import math
from pathlib import Path
import struct
import zlib

import numpy as np

from .extract import FILES, VERSION, check, read_verified

DEFAULT = Path(r'AzurPromilia_Game\AzurPromilia_Data\StreamingAssets\.res\raw_streaming_package')
PACKS = {
    'xysg': [('el6fvehg0yyodaepdi0hq', 'e00ad0f7bd14209ad24c962365dbd2cc5e7534ce222a50dfc23042063a9cd9a7')],
    'fls': [('cxbheieipxsfxy7za7ia', 'a669d54e1684cecc4055a8a054d243ec602ba49ccb092d88f1197ea0fea7148b'),
            ('76txddyewqnmxs0o5esca', '88677973d2b5e4f1e0a35f02cb166ab81300f164214283dae593c421d313d72c')]
}
UNKNOWN, BLOCKED, OPEN, CONFLICT = -1, 0, 1, 2
LABEL = {UNKNOWN:'缺数据', BLOCKED:'受阻', OPEN:'静态候选', CONFLICT:'网格分歧'}
HEADER = struct.Struct('<4sIIffffIf6fIQII')
NODE = np.dtype([('cx','<i4'), ('cz','<i4'), ('code','<u4'), ('group','<u4'), ('xyz','<f4',(3,))])
EDGE = np.dtype([('to','<u4'), ('cost','<f4'), ('kind','<u4')])


def manifests(root):
    hot = root.parent.parent.parent / '.res' / root.name / 'ManifestFiles'
    entries = list(hot.glob('00_raw_streaming_package_*.bytes'))
    check(len(entries) == 1, '热更新清单不唯一或缺失，不自动认定内置版有效')
    base = root / f'00_raw_streaming_package_{VERSION}.bytes'
    out = {}
    for file in (base, entries[0]):
        payload = file.read_bytes()
        version = file.stem.split('_')[-1]
        check(payload[:4] == b'OOY\0' and version.encode() in payload[:100], '清单头异常')
        check(hashlib.md5(payload).hexdigest() == file.with_suffix('.hash').read_text().strip(),
              '本机清单校验不符')
        out[version] = payload
    return out


def verify_record(data, manifests):
    marker = struct.pack('<QI', len(data), zlib.crc32(data))
    for version, payload in manifests.items():
        pos = payload.find(marker)
        check(pos >= 44 and payload.count(marker) == 1, f'{version} 清单未唯一匹配大小和 CRC')
        check(payload[pos-44:pos-40] == payload[pos-8:pos-4], '资源索引异常')


class Volume:
    def __init__(self, raw):
        check(len(raw) >= 84, '空间索引截断')
        magic, ver, _, base, _, top, _, ny, scale, *tail = HEADER.unpack_from(raw)
        check(magic == b'S3PK' and ver == 4 and scale in (1., 2.), '未知空间格式')
        check(abs(top-base-ny*scale*4) < .001 and 0 < ny < 2048, '高度异常')
        self.base, self.scale = base, int(scale)
        self.bounds = tuple(tail[:6])
        self.side = 64//self.scale
        self.ny = ny*4
        count, offset, length, sig = tail[6:]
        check(offset+length == len(raw) and offset >= 84+24*count and length>=24, '空间索引越界')
        self.chunks = {}
        start = 84+24*count
        for i in range(count):
            x,z,off,size,checksum = struct.unpack_from('<iiQII', raw, 80+i*24)
            check(off == start and off+size <= offset and size>=60, '分块索引越界')
            check(raw[off:off+4] == b'S3CK' and raw[off+4:off+36] == raw[4:36], '分块头不符')
            cx,cz,n,m = struct.unpack_from('<iiII', raw, off+36)
            check((cx,cz)==(x,z) and (x,z) not in self.chunks, '重复或错误分块')
            check(n*64 == ny*(self.side//4)**2 and size==60+n*20+m*8, '分块大小不符')
            check(struct.unpack_from('<I',raw,off+size-4)[0]==checksum, '分块尾不符')
            p = off+52
            full = np.frombuffer(raw,'<u8',n,p)
            mixed = np.frombuffer(raw,'<u8',n,p+n*8)
            prefix = np.frombuffer(raw,'<u4',n+1,p+n*16)
            bits = np.frombuffer(raw,'<u8',m,p+n*20+4)
            check(not (full & mixed).any() and prefix[0]==0 and prefix[-1]==m, '分块位图不符')
            pop = np.fromiter((int(v).bit_count() for v in mixed), np.uint32, n)
            check(np.array_equal(np.diff(prefix),pop), '混合块偏移不符')
            self.chunks[x,z] = full,mixed,prefix,bits
            start += size
        check(start==offset and struct.unpack_from('<I',raw,len(raw)-4)[0]==sig, '空间图尾不符')
        magic, version, n, m = struct.unpack_from('<4sIII',raw,offset)
        check(magic==b'S3PG' and version==2 and 24+32*n+12*m==length, '节点图长度异常')
        self.nodes = np.frombuffer(raw,NODE,n,offset+16)
        self.starts = np.frombuffer(raw,'<u4',n+1,offset+16+28*n)
        self.edges = np.frombuffer(raw,EDGE,m,offset+20+32*n)
        check(self.starts[0]==0 and self.starts[-1]==m and (self.starts[1:]>=self.starts[:-1]).all()
              and (self.edges['to']<n).all() and np.isfinite(self.edges['cost']).all()
              and (self.edges['cost']>0).all(), '通行连接异常')
        check(np.isfinite(self.nodes['xyz']).all(), '节点坐标异常')

    def local(self, x, y, z):
        return x/self.scale, (y-self.base)/self.scale, z/self.scale

    def cell(self, ix, iy, iz):
        """返回静态可通行标记、原生节点编号。负坐标使用向下取整。"""
        if not 0 <= iy < self.ny:
            return UNKNOWN, None
        cx,x = divmod(ix,self.side)
        cz,z = divmod(iz,self.side)
        chunk = self.chunks.get((cx,cz))
        if chunk is None:
            return UNKNOWN, None
        full,mixed,prefix,bits = chunk
        w = self.side//4
        group = ((iy//4)*w+z//4)*w+x//4
        idx, bit = divmod(group,64)
        mask = 1<<bit
        if int(full[idx]) & mask:
            return OPEN, group|0x80000000
        bitmap = int(mixed[idx])
        if not bitmap & mask:
            return BLOCKED, None
        slot = int(prefix[idx])+(bitmap & (mask-1)).bit_count()
        sub = (iy%4)*16+(z%4)*4+x%4
        return (BLOCKED if int(bits[slot]) & (1<<sub) else OPEN), group*64+sub

    def at(self,x,y,z):
        if not all(lo <= v < hi for v,lo,hi in zip((x,y,z),self.bounds[:3],self.bounds[3:])):
            return UNKNOWN
        return self.cell(*map(math.floor,self.local(x,y,z)))[0]

    def verify_nodes(self):
        for row in self.nodes:
            x,y,z = map(float,row['xyz'])
            cell,code = self.cell(*map(math.floor,self.local(x,y,z)))
            check(cell==OPEN and code==row['code'] and math.floor(x/64)==row['cx']
                  and math.floor(z/64)==row['cz'], '通行节点回查错误')
        return len(self.nodes)


def load(region, root=DEFAULT):
    root = Path(root)
    versions = manifests(root)
    for item in FILES[region]:
        verify_record(read_verified(root,*item), versions)
    packs = []
    for item in PACKS[region]:
        raw = read_verified(root,*item)
        verify_record(raw, versions)
        packs.append(Volume(raw))
    return tuple(packs), tuple(versions)


def consensus(values):
    flags = set(values)
    if OPEN in flags and BLOCKED in flags:
        return CONFLICT
    if BLOCKED in flags:
        return BLOCKED
    if flags == {OPEN}:
        return OPEN
    return UNKNOWN



