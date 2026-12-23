"""游戏场景静态碰撞体：树干（胶囊）、石头和遗迹的碰撞网格、盒子。

数据是公开仓库 AzurPromiliaData 已解好的 apc/colliders/<场景>.npz（世界坐标、米），下载后只留本机
user_data/apd_colliders/，不随软件发布。只读数据，不产生任何键鼠输入。主人 2026-12-22 允许为补全地图碰撞数据下载。

导航网格只有能走的面，体素 1 米一格还会漏掉细树干（唤雷遗迹北崖：体素顶 175 米，树干顶到 192 米）。
这里把碰撞体做成 2 米一格的高度区间表：每格记下碰撞体占的 [底, 顶]，重叠的合并。查询时从可走地面往上，
底部在「贴地飞行高度 + 余量」以内的区间都算挡路（低桥、树冠下也飞不过去），一路接上去得到要越过的顶。
"""
from __future__ import annotations

import math
import os
from functools import lru_cache
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2] / "user_data" / "apd_colliders"
SCENES = {"xysg": 100, "fls": 101}   # 新芽山谷、弗利斯城邦（world_planes.json 的 scene）
CELL_M = 2.
GAP_M = 23.                          # 底部离当前顶这么近就接上：贴地 15 米 + 余量 8 米
MERGE_M = .5                         # 同一格两段相隔不到这么多就并成一段
IGNORED_LAYERS = (24,)               # 台阶、平台上落脚用的 IK 碰撞体，不挡飞行
KIND_BOX, KIND_SPHERE, KIND_MESH, KIND_CAPSULE = 0, 1, 2, 3
SCHEMA = 1


def _mesh_points(world, triangles, cell, clip=None, chunk=2_000_000):
    """三角面在格心的高度，加上顶点和沿边每半格一个点（近乎竖直的崖壁在格心采不到）。返回 (x, y, z) 三列。
    clip=(格 x 最小, 格 z 最小, 格 x 最大, 格 z 最大)：只展开地图范围里的格心；大三角分批展开，不再跳过（审查 2026-12-22：
    遗迹、大岩石的面包围盒超过 4096 格，原来中间整片没有）。"""
    a, b, c = world[triangles[:, 0]], world[triangles[:, 1]], world[triangles[:, 2]]
    pts = [world]
    for p, q in ((a, b), (b, c), (c, a)):
        length = np.hypot(q[:, 0] - p[:, 0], q[:, 2] - p[:, 2])
        n = np.maximum(1, np.ceil(length / (cell / 2)).astype(np.int64))
        idx = np.repeat(np.arange(len(p)), n)
        t = (np.arange(n.sum()) - np.repeat(np.cumsum(n) - n, n)) / np.repeat(n, n)
        pts.append(p[idx] + (q[idx] - p[idx]) * t[:, None])
    # 格心：每块三角按包围盒枚举格心，留下落在三角里面的
    lo = np.floor(np.minimum(np.minimum(a, b), c)[:, [0, 2]] / cell)
    hi = np.floor(np.maximum(np.maximum(a, b), c)[:, [0, 2]] / cell)
    if clip is not None:
        lo = np.maximum(lo, (clip[0], clip[1]))
        hi = np.minimum(hi, (clip[2], clip[3]))
    span = np.maximum(hi - lo + 1, 0).astype(np.int64)
    count = span[:, 0] * span[:, 1]
    order = np.nonzero(count > 0)[0]
    total = np.cumsum(count[order])
    first = 0
    while first < len(order):
        last = max(first + 1, int(np.searchsorted(total, (total[first - 1] if first else 0) + chunk, side="right")))
        idx = order[first:last]
        first = last
        tri = np.repeat(idx, count[idx])
        k = np.arange(count[idx].sum()) - np.repeat(np.cumsum(count[idx]) - count[idx], count[idx])
        gx = lo[tri, 0] + k % span[tri, 0]
        gz = lo[tri, 1] + k // span[tri, 0]
        px, pz = (gx + .5) * cell, (gz + .5) * cell
        ax, az, bx, bz, cx, cz = a[tri, 0], a[tri, 2], b[tri, 0], b[tri, 2], c[tri, 0], c[tri, 2]
        det = (bz - cz) * (ax - cx) + (cx - bx) * (az - cz)
        ok = np.abs(det) > 1e-9
        det = np.where(ok, det, 1.)
        u = ((bz - cz) * (px - cx) + (cx - bx) * (pz - cz)) / det
        v = ((cz - az) * (px - cx) + (ax - cx) * (pz - cz)) / det
        w = 1 - u - v
        inside = ok & (u >= -1e-6) & (v >= -1e-6) & (w >= -1e-6)
        y = u * a[tri, 1] + v * b[tri, 1] + w * c[tri, 1]
        pts.append(np.column_stack([px[inside], y[inside], pz[inside]]))
    return np.concatenate(pts)


def _disc(x, z, radius, cell):
    """圆形足迹（多加一格，细树干也落到采样点附近的格里）。"""
    r = radius + cell
    xs = np.arange(math.floor((x - r) / cell), math.floor((x + r) / cell) + 1)
    zs = np.arange(math.floor((z - r) / cell), math.floor((z + r) / cell) + 1)
    gx, gz = np.meshgrid(xs, zs, indexing="ij")
    near = np.hypot((gx + .5) * cell - x, (gz + .5) * cell - z) <= r + cell * .71
    return gx[near], gz[near]


class Table:
    """2 米一格的高度区间表（CSR）：starts[格号] 起是这一格按底部排好、已合并的 [lo, hi]。"""

    def __init__(self, x0, z0, nx, nz, cell, starts, lo, hi):
        self.x0, self.z0, self.nx, self.nz, self.cell = float(x0), float(z0), int(nx), int(nz), float(cell)
        self.starts, self.lo, self.hi = starts, lo, hi

    @classmethod
    def build(cls, arrays, cell=CELL_M, bounds=None):
        """bounds=(x最小, z最小, x最大, z最大) 世界米：只留地图范围（场景里有几公里外的碰撞体）。"""
        clip = None if bounds is None else (math.floor(bounds[0] / cell), math.floor(bounds[1] / cell),
                                            math.floor(bounds[2] / cell), math.floor(bounds[3] / cell))
        kind = np.asarray(arrays["kind"]).astype(np.int64)
        matrix = np.asarray(arrays["matrix"], np.float64)
        layer = np.asarray(arrays["layer"]).astype(np.int64)
        centre = np.asarray(arrays["center"], np.float64)
        size = np.asarray(arrays["size"], np.float64)
        radius = np.asarray(arrays["radius"], np.float64)
        height = np.asarray(arrays["height"], np.float64)
        direction = np.asarray(arrays["direction"]).astype(np.int64)
        mesh = np.asarray(arrays["mesh"]).astype(np.int64)
        verts = np.asarray(arrays["mesh_vertices"], np.float64)
        vstart = np.append(np.asarray(arrays["mesh_vertex_starts"]).astype(np.int64), len(verts))
        tris = np.asarray(arrays["mesh_triangles"]).astype(np.int64)
        tstart = np.append(np.asarray(arrays["mesh_triangle_starts"]).astype(np.int64), len(tris))
        cells_x, cells_z, los, his = [], [], [], []
        for i in range(len(kind)):
            if layer[i] in IGNORED_LAYERS:
                continue
            rot, move = matrix[i, :, :3], matrix[i, :, 3]
            if kind[i] == KIND_MESH:
                m = mesh[i]
                if m < 0 or m + 1 >= len(vstart) or m + 1 >= len(tstart):
                    continue
                local = verts[vstart[m]:vstart[m + 1]]
                world = local @ rot.T + move
                pts = _mesh_points(world, tris[tstart[m]:tstart[m + 1]], cell, clip)
                gx, gz = np.floor(pts[:, 0] / cell).astype(np.int64), np.floor(pts[:, 2] / cell).astype(np.int64)
                ys = pts[:, 1]
                key = gx * 1_000_003 + gz
                order = np.argsort(key, kind="stable")
                key, gx, gz, ys = key[order], gx[order], gz[order], ys[order]
                first = np.r_[True, key[1:] != key[:-1]]
                at = np.nonzero(first)[0]
                cells_x.append(gx[at]); cells_z.append(gz[at])
                los.append(np.minimum.reduceat(ys, at)); his.append(np.maximum.reduceat(ys, at))
                continue
            scale = np.linalg.norm(rot, axis=0)
            mid = rot @ centre[i] + move
            if kind[i] in (KIND_CAPSULE, KIND_SPHERE):
                axis = np.zeros(3)
                axis[direction[i] if kind[i] == KIND_CAPSULE and 0 <= direction[i] <= 2 else 1] = 1.
                side = [k for k in range(3) if axis[k] == 0]
                r = radius[i] * max(scale[k] for k in side)
                half = max(0., height[i] * scale[int(np.argmax(axis))] / 2 - r) if kind[i] == KIND_CAPSULE else 0.
                tip = rot @ axis
                tip = tip / (np.linalg.norm(tip) or 1.) * half
                ends = (mid - tip, mid + tip)
                y_lo, y_hi = min(e[1] for e in ends) - r, max(e[1] for e in ends) + r
                reach = r + math.hypot(tip[0], tip[2])
                gx, gz = _disc(mid[0], mid[2], reach, cell)
            elif kind[i] == KIND_BOX:
                half = size[i] / 2
                corners = np.array([[sx, sy, sz] for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)]) * half
                world = (centre[i] + corners) @ rot.T + move
                y_lo, y_hi = world[:, 1].min(), world[:, 1].max()
                cx, cz = world[:, 0].mean(), world[:, 2].mean()
                reach = np.hypot(world[:, 0] - cx, world[:, 2] - cz).max()
                gx, gz = _disc(cx, cz, reach, cell)
            else:
                continue
            cells_x.append(gx); cells_z.append(gz)
            los.append(np.full(len(gx), y_lo)); his.append(np.full(len(gx), y_hi))
        if not cells_x:
            return cls(0., 0., 0, 0, cell, np.zeros(1, np.int32), np.zeros(0, np.float32), np.zeros(0, np.float32))
        gx, gz = np.concatenate(cells_x), np.concatenate(cells_z)
        lo, hi = np.concatenate(los), np.concatenate(his)
        if bounds is not None:
            x_min, z_min, x_max, z_max = bounds
            inside = ((gx + 1) * cell >= x_min) & (gx * cell <= x_max) & ((gz + 1) * cell >= z_min) & (gz * cell <= z_max)
            gx, gz, lo, hi = gx[inside], gz[inside], lo[inside], hi[inside]
            if not len(gx):
                return cls(0., 0., 0, 0, cell, np.zeros(1, np.int32), np.zeros(0, np.float32), np.zeros(0, np.float32))
        ix0, iz0 = gx.min(), gz.min()
        nx, nz = int(gx.max() - ix0 + 1), int(gz.max() - iz0 + 1)
        flat = (gx - ix0) * nz + (gz - iz0)
        order = np.lexsort((lo, flat))
        flat, lo, hi = flat[order], lo[order], hi[order]
        keep_flat, keep_lo, keep_hi = [], [], []
        # 合并同一格里重叠或相隔不到 MERGE_M 的区间
        start = 0
        bounds = np.r_[np.nonzero(np.diff(flat))[0] + 1, len(flat)]
        for end in bounds:
            cur_lo, cur_hi = lo[start], hi[start]
            for k in range(start + 1, end):
                if lo[k] <= cur_hi + MERGE_M:
                    cur_hi = max(cur_hi, hi[k])
                else:
                    keep_flat.append(flat[start]); keep_lo.append(cur_lo); keep_hi.append(cur_hi)
                    cur_lo, cur_hi = lo[k], hi[k]
            keep_flat.append(flat[start]); keep_lo.append(cur_lo); keep_hi.append(cur_hi)
            start = end
        keep_flat = np.asarray(keep_flat, np.int64)
        starts = np.searchsorted(keep_flat, np.arange(nx * nz + 1))
        return cls(ix0 * cell, iz0 * cell, nx, nz, cell, starts.astype(np.int32),
                   np.asarray(keep_lo, np.float32), np.asarray(keep_hi, np.float32))

    def intervals(self, x, z):
        i, j = math.floor((x - self.x0) / self.cell), math.floor((z - self.z0) / self.cell)
        found = []
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                a, b = i + di, j + dj
                if 0 <= a < self.nx and 0 <= b < self.nz:
                    k = a * self.nz + b
                    found.extend(zip(self.lo[self.starts[k]:self.starts[k + 1]].tolist(),
                                     self.hi[self.starts[k]:self.starts[k + 1]].tolist()))
        return sorted(found)

    def top(self, x, z, ground, gap=GAP_M):
        """从可走地面往上，底部在当前顶 + gap 以内的区间都接上去；没有挡路的返回 None。查本格和周围 8 格。"""
        top, found = ground, None
        for lo, hi in self.intervals(x, z):
            if hi <= top:
                continue
            if lo > top + gap:
                break
            top = found = hi
        return found

    def save(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.stem + ".tmp.npz")
        np.savez_compressed(temp, schema=SCHEMA, origin=np.array([self.x0, self.z0]),
                            shape=np.array([self.nx, self.nz]), cell=self.cell,
                            starts=self.starts, lo=self.lo, hi=self.hi)
        os.replace(temp, path)

    @classmethod
    def load(cls, path):
        with np.load(path, allow_pickle=False) as data:
            if int(data["schema"]) != SCHEMA:
                raise ValueError("碰撞体表版本不符")
            (x0, z0), (nx, nz) = data["origin"], data["shape"]
            return cls(x0, z0, nx, nz, float(data["cell"]), data["starts"], data["lo"], data["hi"])


def table_file(region):
    return ROOT / f"table-{SCENES[region]}-{CELL_M:g}m.npz"


@lru_cache(maxsize=4)
def load_table(region):
    """只读本机已做好的表；没有就返回 None（不在跑图时现做，做一次要一两分钟）。"""
    if region not in SCENES:
        return None
    path = table_file(region)
    try:
        return Table.load(path) if path.is_file() else None
    except Exception:
        return None  # 截断、损坏的表（BadZipFile、zlib.error、EOFError 等）只是少了这一项（审查 2026-12-22）


def solid(table, mesh, gap=GAP_M):
    """给 terrain_floor 用：地图像素 (px, py) 处从地面往上要越过的碰撞体顶；gap 可按这一站计划的高度放宽。"""
    def top(px, py, ground, gap=gap):
        x, z = mesh.world(px, py)
        return table.top(x, z, ground, gap)
    return top


def build_tables(regions=tuple(SCENES)):
    """用下载好的 colliders/<场景>.npz 做表并存下。命令行：python -m src.kibo.colliders"""
    import hashlib
    import json
    index = {c["scene"]: c for c in json.loads((ROOT / "colliders.json").read_text(encoding="utf-8"))}
    for region in regions:
        scene = SCENES[region]
        source = ROOT / index[scene]["file"]
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != index[scene]["sha256"]:
            raise ValueError(f"{source.name} 校验和不符")
        from src.kibo.patrol_mesh.extract import MAPS
        cx, cz, side = MAPS[region]   # 地图中心（世界米）和边长，与 Surface.world 换算一致
        bounds = (cx - side / 2, cz - side / 2, cx + side / 2, cz + side / 2)
        with np.load(source, allow_pickle=False) as arrays:
            table = Table.build({k: arrays[k] for k in arrays.files}, bounds=bounds)
        table.save(table_file(region))
        print(region, scene, "cells", table.nx * table.nz, "intervals", len(table.lo))
    load_table.cache_clear()


if __name__ == "__main__":
    build_tables()
