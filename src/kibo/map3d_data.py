"""3D 地图的网格：石头、房子、树、桥、洞壁的完整碰撞面，加上地面和水面，按块、按远近几档粗细取。只读文件，不碰显卡，不产生任何键鼠输入。

石头那些在 <图>-map3d.npz，由 tools/build_map3d.py 做好；地面和水面用数据包里现成的高度图（game_data.light），不另外带。
坐标都是世界米：x 向东、y 向上、z 向北。朝上的面法线 y 为正。取一块要几到几十毫秒，界面里用 Loader，它在后台线程里做。
格式、远近怎么分、怎么画见 docs/spec/map3d.md。
"""
from __future__ import annotations

import io
import json
import logging
import math
import threading
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from src.kibo import game_data

ROOT = Path(__file__).resolve().parents[2]
FOLDERS = ROOT / "user_data" / "map3d", ROOT / "assets" / "map3d"        # 本机自己做的在前，随软件带的在后
FORMAT = 1
BLOCK_M, CELLS = 64, 64                 # 最细一档一块多宽；每档的地面都是 64×64 格
OFF_M = 0., .3, 1.2, 4.                 # 每一档离真的面最多差几米。一档比一档的块宽一倍、地面格子粗一倍
SMALL_M = 0., 1., 4., 16.               # 每一档不画比这还小的东西
LEVELS = len(OFF_M)
UNIT_M, SPIN = .01, 32767               # 位置按 1 厘米记，转角（四元数）按这么细记
FLOOR_M, HEAD_M = 2, 2.5                # 洞底那张图几米一格；比洞底高出这么多的算洞顶
ROOM_M, UNDER_M = 2.5, 120.             # 上下两个面隔这么开才站得下人；比地面还低这么多的不算一层
DEEP_M = 1.                             # 整个埋在地下这么深的三角形不画
GROUND, WATER, ROCK, PLANT, BUILDING, BRIDGE = range(6)                  # 顶点的 kind，低 3 位
ROOF = 128                              # kind 的最高位：在洞的上头，看洞里时把它切开
VERTEX = np.dtype([("at", "<f4", 3), ("normal", "i1", 3), ("kind", "u1")])       # 16 字节，照这样直接传给显卡
EDGE = .9                               # 找水边时糊几格
_BELL = (lambda x: (np.array([math.erfc(v / math.sqrt(2)) / 2 for v in x])[::-1], x[::-1]))(np.linspace(0, 4, 81))     # 糊过以后的数（0 到 0.5）→ 离水边几个 EDGE
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Mesh:
    vertices: np.ndarray                # VERTEX
    triangles: np.ndarray               # uint32，(n, 3)

    @property
    def bytes(self):
        return self.vertices.nbytes + self.triangles.nbytes


EMPTY = Mesh(np.zeros(0, VERTEX), np.zeros((0, 3), np.uint32))


# ---- 写法：数字拆成一层一层的字节，挨着的差不多，好压 ----

def planes(values, width):
    """整数 → 字节。正负交错着编号，低 8 位排一起、高 8 位排一起。"""
    v = np.asarray(values, np.int64).ravel()
    zig = v << 1 ^ v >> 63
    return np.concatenate([(zig >> 8 * k & 255).astype(np.uint8) for k in range(width)])


def numbers(raw, width):
    part = raw.reshape(width, -1)
    zig = part[0].astype(np.int32)
    for k in range(1, width):
        zig |= part[k].astype(np.int32) << 8 * k
    return (zig >> 1 & 0x7FFFFFFF) ^ -(zig & 1)


def pack_faces(faces):
    """三角形 → (每个角记「比目前最大的号小几」, 顶点该照什么顺序排)。没出现过的点永远是 0，最好压。"""
    flat = np.asarray(faces).ravel()
    used, first, back = np.unique(flat, return_index=True, return_inverse=True)
    order = np.argsort(first)
    rank = np.empty(len(order), np.int64)
    rank[order] = np.arange(len(order))
    now = rank[back.ravel()]
    return np.r_[0, np.maximum.accumulate(now)[:-1] + 1] - now, used[order]


def unpack_faces(codes, starts):
    """pack_faces 反过来；好多个网格首尾接着，starts 是每个从第几个角开始。号码都从各自的 0 数起。"""
    fresh = np.cumsum(codes == 0)
    before = np.r_[0, fresh][starts[:-1]]
    highest = fresh - np.repeat(before, np.diff(starts))
    return np.where(codes == 0, highest - 1, highest - codes).astype(np.int32)


def morton(ix, iz):
    """两个块号交错成一个数：同一个大块里的小块号码连着，取哪一档都是一段。"""
    out = np.zeros(np.shape(ix), np.int64)
    for k in range(8):
        out |= (np.asarray(ix, np.int64) >> k & 1) << 2 * k | (np.asarray(iz, np.int64) >> k & 1) << 2 * k + 1
    return out


def turned(spin, scale):
    """四元数 (w, x, y, z) 和三个方向的大小 → 3×3 矩阵。"""
    w, x, y, z = (spin / np.linalg.norm(spin, axis=1, keepdims=True)).T
    rows = [[1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
            [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
            [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)]]
    return np.moveaxis(np.array(rows), 2, 0) * scale[:, None, :]


def runs(starts, counts):
    """好几段连号首尾接起来：[starts[0] …共 counts[0] 个, starts[1] …]。"""
    ends = np.cumsum(counts)
    return np.repeat(starts - np.r_[0, ends[:-1]], counts) + np.arange(ends[-1] if len(ends) else 0)


def smooth(at, faces):
    """每个点的法线：周围三角形按面积平均。返回 int8，长度约 127。"""
    a, b, c = (at[faces[:, k]] for k in range(3))
    face = np.cross(b - a, c - a)
    corner, each = faces.ravel(), np.repeat(face, 3, axis=0)
    total = np.stack([np.bincount(corner, each[:, k], len(at)) for k in range(3)], axis=1)
    return np.round(total * (127 / np.maximum(np.linalg.norm(total, axis=1, keepdims=True), 1e-12))).astype(np.int8)


# ---- 一张图 ----

class World:
    """一张图的网格。读一次约半秒，放在后台线程里开；开好以后只读，几个线程一起用也行。"""

    def __init__(self, pack, data):
        self.region, self.data = data.region, data
        note = json.loads(str(pack["note"]))
        if note["format"] != FORMAT:
            raise ValueError("3D 网格的写法和软件对不上")
        self.note, self.version = note, note["version"]
        grid = data.ground
        if (note["x0"], note["z0"]) != (grid.x0, grid.z0) or tuple(note["shape"]) != grid.values.shape:
            raise ValueError("3D 网格和地面高度不是同一份资料")
        self.x0, self.z0 = grid.x0, grid.z0
        self.side = max(math.ceil(n / BLOCK_M) for n in grid.values.shape)       # 最细一档一排几块
        self._shapes(pack)
        self._things(pack)
        self._floor, self._bed = pack["floor"], pack["bed"]
        self._near = cv2.dilate((self._floor > game_data.NODATA).astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
        self._water = self._shore()
        self.bounds = [self._bounds(level) for level in range(LEVELS)]

    def _shapes(self, pack):
        """每个网格有几档粗细，连着放；off 是每一档离真的面差多少（没放大时的米）。"""
        self.first = np.r_[0, np.cumsum(pack["rungs"].astype(np.int64))]
        self.off = pack["off"]
        self.corner = np.r_[0, np.cumsum(pack["faces"].astype(np.int64))] * 3
        self.point = np.r_[0, np.cumsum(pack["points"].astype(np.int64))]
        self.faces = unpack_faces(pack["corners"].reshape(2, -1)[0] | pack["corners"].reshape(2, -1)[1].astype(np.int32) << 8, self.corner)
        steps = numbers(pack["steps"], 3).reshape(3, -1).T
        total = np.cumsum(steps, axis=0, dtype=np.int64)
        total -= np.repeat(np.r_[np.zeros((1, 3), np.int64), total][self.point[:-1]], np.diff(self.point), axis=0)
        rung = np.repeat(np.arange(len(self.off)), np.diff(self.point))
        self.points = (total * pack["fine"][rung][:, None] + pack["start"][rung]).astype(np.float32)
        self.low, self.high = pack["low"], pack["high"]

    def _things(self, pack):
        self.mesh, self.kind = pack["mesh"].astype(np.int64), pack["kind"]
        scale = pack["scale"].reshape(3, -1).T
        self.turn = turned(numbers(pack["spin"], 2).reshape(4, -1).T / SPIN, scale)
        self.move = np.cumsum(numbers(pack["move"], 3).reshape(3, -1), axis=1).T * UNIT_M
        self.code = np.cumsum(pack["code"].astype(np.int64))
        self.big = np.abs(scale).max(axis=1)
        half = np.einsum("nij,nj->ni", np.abs(self.turn), (self.high - self.low)[self.mesh] / 2)
        middle = np.einsum("nij,nj->ni", self.turn, (self.high + self.low)[self.mesh] / 2) + self.move
        self.lo, self.hi = middle - half, middle + half
        self.wide = 2 * half.max(axis=1)

    def _shore(self):
        """水面往岸上多铺两格，和地面咬住，不露缝。岸比水面低的（石头、墙围着的池子）在 water() 里按水边裁掉。"""
        ground = np.asarray(self.data.ground.values)
        wet = (np.asarray(self.data.flags) & game_data.WATER > 0) & (ground > game_data.NODATA)
        level = np.where(wet, ground, game_data.NODATA).astype(np.int16)
        return np.where(wet, ground, cv2.dilate(level, np.ones((5, 5), np.uint8)))

    def size(self, level):
        return BLOCK_M << level

    def count(self, level):
        """这一档一排几块（东西、南北一样多）。"""
        return math.ceil(self.side / (1 << level))

    def _range(self, level, ix, iz):
        code = int(morton(ix, iz)) << 2 * level
        return np.searchsorted(self.code, (code, code + (1 << 2 * level)))

    def _bounds(self, level):
        """(块数, 6)：每块的最小 xyz、最大 xyz，石头伸出块外的也算。第 iz * count + ix 行；什么都没有的是空的（最小比最大还大）。"""
        n, size = self.count(level), self.size(level)
        out = np.empty((n * n, 6))
        ground = np.asarray(self.data.ground.values)
        for iz in range(n):
            for ix in range(n):
                part = ground[iz * size:(iz + 1) * size + 1:1 << level, ix * size:(ix + 1) * size + 1:1 << level]
                part = part[part > game_data.NODATA]
                a, b = self._range(level, ix, iz)
                x, z = self.x0 + ix * size, self.z0 + iz * size
                lo, hi = np.full(3, np.inf), np.full(3, -np.inf)
                if part.size:
                    lo, hi = np.array([x, part.min() * game_data.UNIT_M - 6, z]), np.array([x + size, part.max() * game_data.UNIT_M, z + size])
                if b > a:
                    lo, hi = np.minimum(lo, self.lo[a:b].min(axis=0)), np.maximum(hi, self.hi[a:b].max(axis=0))
                out[iz * n + ix] = *lo, *hi
        return out

    def floors(self, x, z):
        """这一点竖着往下，盖在别的东西底下、人站得下的有哪几层：[(脚下多高, 头顶多高)]，从上到下。洞、屋里、桥底下都算；要几毫秒到几十毫秒。"""
        over = (self.lo[:, 0] <= x) & (self.hi[:, 0] >= x) & (self.lo[:, 2] <= z) & (self.hi[:, 2] >= z)
        mesh = self.bake(np.flatnonzero(over), whole=True)
        rows, base = [], self.data.ground.at(x, z)
        if len(mesh.triangles):
            a, b, c = (mesh.vertices["at"][mesh.triangles[:, k]].astype(np.float64) for k in range(3))
            (ux, uz), (vx, vz), (px, pz) = ((b - a)[:, [0, 2]].T, (c - a)[:, [0, 2]].T, (np.array([x, z]) - a[:, [0, 2]]).T)
            det = ux * vz - uz * vx
            with np.errstate(divide="ignore", invalid="ignore"):
                s, t = (px * vz - pz * vx) / det, (pz * ux - px * uz) / det
                hit = (np.abs(det) > 1e-9) & (s >= 0) & (t >= 0) & (s + t <= 1)
            rows = list(zip((a[hit, 1] + s[hit] * (b - a)[hit, 1] + t[hit] * (c - a)[hit, 1]).tolist(), np.where(det[hit] < 0, 1, -1).tolist()))
        found, deep, roof = [], 0, None                                   # 从上往下数：碰到朝上的面是进了石头，碰到朝下的面是出来了
        for y, way in sorted(rows + ([] if base is None else [(base, 1)]), reverse=True):
            if way > 0 and deep == 0 and roof is not None and roof - y >= ROOM_M and (base is None or y > base - UNDER_M):
                found.append((y, roof))
            deep = max(0, deep + way)
            roof = y if deep == 0 else roof
        return found

    # ---- 取一块 ----

    def solids(self, level, ix, iz, whole=False):
        """这一块的石头、房子、树、桥。whole：小东西、埋在地下的也都给（核对用）。"""
        a, b = self._range(level, ix, iz)
        which = np.arange(a, b) if whole else a + np.flatnonzero(self.wide[a:b] >= SMALL_M[level])
        return self.bake(which, OFF_M[level], whole)

    def bake(self, which, off=0., whole=False):
        """把这几样东西照各自的位置、转角、大小摆好，接成一整个网格。每样挑差不过 off 米的最粗一档。"""
        if not len(which):
            return EMPTY
        mesh = self.mesh[which]
        rung = self.first[mesh]
        for k in range(1, int(np.diff(self.first).max())):
            more = self.first[mesh] + k
            fits = more < self.first[mesh + 1]
            fits[fits] = self.off[more[fits]] * self.big[which][fits] <= off
            rung = np.where(fits, more, rung)
        points = self.point[rung + 1] - self.point[rung]
        corners = self.corner[rung + 1] - self.corner[rung]
        owner = np.repeat(np.arange(len(which)), points)
        local = self.points[runs(self.point[rung], points)]
        turn = self.turn[which].astype(np.float32)
        at = np.einsum("nij,nj->ni", turn[owner], local) + self.move[which][owner]
        faces = (self.faces[runs(self.corner[rung], corners)] + np.repeat(np.r_[0, np.cumsum(points)[:-1]], corners)).reshape(-1, 3)
        flip = np.repeat(np.linalg.det(turn) < 0, corners // 3)          # 照镜子摆的，里外会反过来
        faces[flip] = faces[flip][:, ::-1]
        kind = self.kind[which][owner]
        j, i = (np.floor((at[:, k] - start) / FLOOR_M).astype(np.int64) for k, start in ((2, self.z0), (0, self.x0)))
        inside = (i >= 0) & (j >= 0) & (i < self._floor.shape[1]) & (j < self._floor.shape[0])
        floor = np.full(len(at), game_data.NODATA, np.int16)
        floor[inside] = self._floor[j[inside], i[inside]]
        kind = np.where((floor > game_data.NODATA) & (at[:, 1] > floor * game_data.UNIT_M + HEAD_M), kind | ROOF, kind).astype(np.uint8)
        vertices = np.empty(len(at), VERTEX)
        vertices["at"], vertices["normal"], vertices["kind"] = at, smooth(at, faces), kind
        if whole:
            return Mesh(vertices, faces.astype(np.uint32))
        near = np.ones(len(at), bool)
        near[inside] = self._near[j[inside], i[inside]]
        with np.errstate(invalid="ignore"):
            deep = ~near & (at[:, 1] < self.data.ground.sample(at[:, 0], at[:, 2]) - DEEP_M)
        faces = faces[~deep[faces].all(axis=1)]
        used = np.zeros(len(at), bool)
        used[faces] = True
        return Mesh(vertices[used], (np.cumsum(used) - 1)[faces].astype(np.uint32))

    def _grid(self, values, level, ix, iz):
        """这一块的格点：(高度，单位 UNIT_M，图外和没有的是 NODATA；世界 x；世界 z)。四周多取一圈，算法线用。"""
        step, size = 1 << level, self.size(level)
        rows, columns = (np.arange(-1, CELLS + 2) * step + at * size for at in (iz, ix))
        out = np.full((CELLS + 3, CELLS + 3), game_data.NODATA, np.int16)
        a, b = (rows >= 0) & (rows < values.shape[0]), (columns >= 0) & (columns < values.shape[1])
        out[np.ix_(a, b)] = values[np.ix_(rows[a], columns[b])]
        return out, self.x0 + columns + .5, self.z0 + rows + .5

    def ground(self, level, ix, iz):
        """地面。水底下是水底；没有地形的地方（洞口）空着。四边往下垂一截，和旁边粗细不同的块之间不露缝。"""
        raw, x, z = self._grid(self.data.ground.values, level, ix, iz)
        known = raw > game_data.NODATA
        y = raw * game_data.UNIT_M - self._depth(x, z)
        shape = y.shape
        roof = np.zeros(shape, np.uint8)
        i, j = np.floor((x - self.x0) / FLOOR_M).astype(np.int64), np.floor((z - self.z0) / FLOOR_M).astype(np.int64)
        a, b = (j >= 0) & (j < self._floor.shape[0]), (i >= 0) & (i < self._floor.shape[1])
        floor = self._floor[np.ix_(j[a], i[b])]
        roof[np.ix_(a, b)] = np.where((floor > game_data.NODATA) & (y[np.ix_(a, b)] > floor * game_data.UNIT_M + HEAD_M), ROOF, 0)
        return self._sheet(y, known, x, z, GROUND | roof, skirt=2. * (1 << level) + 1)

    def water(self, level, ix, iz):
        """水面，单独一层。没有水的块是空的。"""
        raw, x, z = self._grid(self._water, level, ix, iz)
        known = raw > game_data.NODATA
        mesh = self._sheet(raw * game_data.UNIT_M, known, x, z, np.full(raw.shape, WATER, np.uint8))
        return self._trim(mesh, 1 << level) if level < 2 and len(mesh.triangles) else mesh

    def _trim(self, mesh, step):
        """把多铺出去、底下又没有岸挡着的水面收回到水边。水格糊一糊，一半的地方就是水边，出来是一条顺的线，不是一格一格的牙。"""
        at = mesh.vertices["at"]
        u, v = ((at[:, k] - start - .5).astype(np.float32) for k, start in ((0, self.x0), (2, self.z0)))
        top, left = (max(0, int(w.min()) - 8) for w in (v, u))
        part = slice(top, int(v.max()) + 9), slice(left, int(u.max()) + 9)
        ground, level = np.asarray(self.data.ground.values[part]), self._water[part]
        land = (np.asarray(self.data.flags[part]) & game_data.WATER > 0) | (level > game_data.NODATA) & (ground >= level - 5)     # 岸比水面高的，水照旧伸进岸里
        wet = cv2.GaussianBlur(land.astype(np.float32), (0, 0), EDGE)
        u, v = (np.round(w).astype(np.int64) - start for w, start in ((u, left), (v, top)))
        value = wet[v, u]
        slope = np.stack([part[v, u] for part in np.gradient(wet)[::-1]], axis=1)
        inside = (value >= .5) | (land[v, u] & (value >= .25))          # 喷泉那么小的水，糊过以后不到一半，也留着
        faces = mesh.triangles[inside[mesh.triangles].any(axis=1)]
        far = np.interp(value, _BELL[0], _BELL[1]) * EDGE               # 直的水边，糊过以后的数正好说明离它几格
        move = slope / np.maximum(np.linalg.norm(slope, axis=1, keepdims=True), 1e-6) * np.minimum(far, 1.5 * step)[:, None]
        at[~inside, 0] += move[~inside, 0]
        at[~inside, 2] += move[~inside, 1]
        return Mesh(mesh.vertices, faces)

    def _depth(self, x, z):
        """这些格点上水有多深。存的是两米一格，中间的照四周的匀着算。"""
        rows, columns = ((at - start) / FLOOR_M - .5 for at, start in ((z, self.z0), (x, self.x0)))
        j, i = (np.clip(np.floor(v).astype(np.int64), 0, n - 2) for v, n in zip((rows, columns), self._bed.shape))
        v, u = np.clip(rows - j, 0, 1)[:, None], np.clip(columns - i, 0, 1)[None]
        bed = self._bed
        top, low = (bed[np.ix_(j + k, i)] * (1 - u) + bed[np.ix_(j + k, i + 1)] * u for k in (0, 1))
        return (top * (1 - v) + low * v) * .1

    def _sheet(self, y, known, x, z, kind, skirt=0.):
        n = CELLS + 1
        full, level = known[1:-1, 1:-1], y[1:-1, 1:-1]
        quad = full[:-1, :-1] & full[1:, :-1] & full[:-1, 1:] & full[1:, 1:]
        if not quad.any():
            return EMPTY

        def beside(dj, di):                                              # 旁边没有数据的，当成和自己一样高
            at = slice(1 + dj, 1 + dj + n), slice(1 + di, 1 + di + n)
            return np.where(known[at], y[at], level)

        slope = np.stack([beside(0, -1) - beside(0, 1), np.full((n, n), 2. * (x[1] - x[0])), beside(-1, 0) - beside(1, 0)], axis=-1)
        vertices = np.empty((n, n), VERTEX)
        vertices["at"][..., 0], vertices["at"][..., 1], vertices["at"][..., 2] = x[1:-1], np.where(full, level, 0.), z[1:-1, None]
        vertices["normal"] = np.round(slope * (127 / np.linalg.norm(slope, axis=-1, keepdims=True)))
        vertices["kind"] = kind[1:-1, 1:-1]
        name = np.arange(n * n).reshape(n, n)
        a, b, c, d = (part[quad] for part in (name[:-1, :-1], name[1:, :-1], name[:-1, 1:], name[1:, 1:]))
        faces, vertices = [np.stack([a, b, c], axis=1), np.stack([c, b, d], axis=1)], vertices.ravel()
        if skirt:
            edges = [(line[:-1][ok], line[1:][ok]) for line, ok in ((name[0], quad[0]), (name[-1, ::-1], quad[-1, ::-1]), (name[::-1, 0], quad[::-1, 0]), (name[:, -1], quad[:, -1]))]
            left, right = (np.concatenate(side) for side in zip(*edges))
            low = vertices[np.r_[left, right]]
            low["at"][:, 1] -= skirt
            down = len(vertices) + np.arange(len(left))
            vertices = np.concatenate([vertices, low])
            faces += [np.stack([left, right, down], axis=1), np.stack([right, down + len(left), down], axis=1)]
        faces = np.concatenate(faces)
        used = np.zeros(len(vertices), bool)
        used[faces] = True
        return Mesh(vertices[used], (np.cumsum(used) - 1)[faces].astype(np.uint32))

    # ---- 看得见哪些块 ----

    def visible(self, eye, view=None, near=1.5):
        """从 eye（世界米）看，该画哪些块：[(档, ix, iz)]，近的在前。近处细、远处粗，合起来正好铺满，不重不漏。

        near：离一块比「它的宽 × near」还近就换细一档。view：4×4 的观察投影矩阵（列向量在右），给了就去掉画面外的。"""
        eye, found = np.asarray(eye, float), []
        now = np.arange(self.count(LEVELS - 1) ** 2)
        for level in range(LEVELS - 1, -1, -1):
            n, box = self.count(level), self.bounds[level][now]
            keep = box[:, 0] <= box[:, 3]
            if view is not None:
                keep &= _seen(box, np.asarray(view, float))
            now, box = now[keep], box[keep]
            far = np.linalg.norm(np.maximum(np.maximum(box[:, :3] - eye, eye - box[:, 3:]), 0), axis=1)
            split = (far < near * self.size(level)) & (level > 0)
            found += [(distance, level, int(k % n), int(k // n)) for distance, k in zip(far[~split], now[~split])]
            if level:
                m = self.count(level - 1)
                ix, iz = (np.add.outer(np.arange(2), 2 * v) for v in (now[split] % n, now[split] // n))
                ix, iz = np.repeat(ix[None], 2, axis=0).ravel(), np.repeat(iz[:, None], 2, axis=1).ravel()
                now = (iz * m + ix)[(ix < m) & (iz < m)]
        return [row[1:] for row in sorted(found)]


def _seen(box, view):
    """盒子有没有露在画面里：八个角都在同一个面外头的就是没有。"""
    corners = np.stack([np.stack([box[:, a], box[:, b], box[:, c], np.ones(len(box))], axis=1) for a in (0, 3) for b in (1, 4) for c in (2, 5)])
    with np.errstate(invalid="ignore"):
        clip = corners @ view.T
        w = clip[..., 3:]
        out = np.concatenate([clip[..., :3] < -w, clip[..., :3] > w], axis=-1)
    return ~out.all(axis=0).any(axis=1)


# ---- 找文件、后台取 ----

def find(region):
    return next((path for folder in FOLDERS if (path := folder / f"{region}-map3d.npz").is_file()), None)


def load(region):
    """这张图的 World；没有网格、没有地面高度、坏了、不是同一版的，都是 None，画的人退回原来的立体图。"""
    path = find(region)
    data = path and game_data.light(region)
    if not data:
        return None
    try:
        return read(path, data)
    except Exception as error:                                           # 截断、损坏的文件会冒出好多种错，都只当没有
        logger.warning("3D 网格读不出来：%s", error)
        return None


def read(path, data):
    with np.load(io.BytesIO(Path(path).read_bytes()), allow_pickle=False) as pack:
        return World(pack, data)


@dataclass(frozen=True)
class Tile:
    ground: Mesh
    water: Mesh
    solids: Mesh


class Loader:
    """在一条后台线程里开图、取块。界面线程只管 want 和 take，都马上返回。ready 在后台线程里叫，画的人拿它发一个 Qt 信号。"""

    def __init__(self, region, ready=lambda: None, opened=load):
        self.world, self.failed = None, False                            # 开好了的 World；开不了
        self._ready, self._lock = ready, threading.Condition()
        self._wanted, self._made, self._stop = [], {}, False
        self._thread = threading.Thread(target=self._run, args=(region, opened), name="map3d", daemon=True)
        self._thread.start()

    def want(self, keys):
        """还缺的块，要紧的在前。每次给全：这次没提的就不做了，做好了还没拿走的也扔掉。"""
        with self._lock:
            keys = list(dict.fromkeys(keys))
            self._made = {key: self._made[key] for key in keys if key in self._made}
            self._wanted = [key for key in keys if key not in self._made]
            self._lock.notify()

    def take(self, most=None):
        """做好了的 [(块, Tile)]，拿走就不留了。一次别往显卡里传太多：most 是最多拿几块。"""
        with self._lock:
            keys = list(self._made)[:most]
            return [(key, self._made.pop(key)) for key in keys]

    def close(self):
        with self._lock:
            self._stop, self._wanted, self._made = True, [], {}
            self._lock.notify()

    def _run(self, region, opened):
        try:
            world = opened(region)
        except Exception:
            logger.exception("3D 网格打不开")
            world = None
        self.world, self.failed = world, world is None
        self._tell()
        while world is not None:
            with self._lock:
                self._lock.wait_for(lambda: self._wanted or self._stop)
                if self._stop:
                    return
                key = self._wanted[0]
            try:
                tile = Tile(world.ground(*key), world.water(*key), world.solids(*key))
            except Exception:                                            # 内存不够之类：这一块空着，别的照画
                logger.exception("3D 网格有一块取不出来")
                tile = Tile(EMPTY, EMPTY, EMPTY)
            with self._lock:
                if key not in self._wanted:                              # 做的时候镜头已经转走了
                    continue
                self._wanted.remove(key)
                self._made[key] = tile
            self._tell()

    def _tell(self):
        if not self._stop:
            self._ready()
