"""离线垂直查询。坐标按 X 东、Y 上、Z 北，网格只代表导航表面。"""
import math

import numpy as np


class Surface:
    def __init__(self, path):
        with np.load(path, allow_pickle=False) as data:
            self.region = str(data['region'])
            self.version = str(data['version'])
            self.vertices = data['vertices']
            self.triangles = data['triangles']
            self.first = data['tile_starts']
            self.tags = data['tags']
            self.grid = data['grid']
            self.rot = data['rotation']
            self.origin = data['origin']
            self.map_params = data['map_params']

    def world(self, px, py):
        if not (0 <= px < 8192 and 0 <= py < 8192):
            raise ValueError('超出底图')
        cx, cz, side = self.map_params
        return cx + (px-4096)*side/8192, cz + (4096-py)*side/8192

    def hits(self, x, z):
        """返回所有命中面的高度与标签，保留边界共面信息。"""
        if not math.isfinite(x) or not math.isfinite(z):
            raise ValueError('坐标无效')
        w, h, dx, dz = self.grid
        lx, _, lz = self.rot.T @ ([x, 0., z] - self.origin)
        indices = []
        # 毫米精度分块接缝的两侧都查。
        for j in range(math.floor((lz-.002)/dz), math.floor((lz+.002)/dz)+1):
            for i in range(math.floor((lx-.002)/dx), math.floor((lx+.002)/dx)+1):
                if 0 <= i < w and 0 <= j < h:
                    k = int(j*w+i)
                    indices.extend(range(self.first[k], self.first[k+1]))
        if not indices:
            return ()
        a, b, c = self.vertices[self.triangles[indices]].transpose(1, 0, 2)
        u, v = b-a, c-a
        det = u[:, 0]*v[:, 2] - u[:, 2]*v[:, 0]
        use = np.abs(det) > 1e-10
        if not use.any():
            return ()
        a, u, v, det = a[use], u[use], v[use], det[use]
        rx, rz = x-a[:, 0], z-a[:, 2]
        s = (rx*v[:, 2]-rz*v[:, 0])/det
        t = (rz*u[:, 0]-rx*u[:, 2])/det
        ok = (s >= -1e-8) & (t >= -1e-8) & (s+t <= 1+1e-8)
        heights = (a[:, 1]+s*u[:, 1]+t*v[:, 1])[ok]
        tags = self.tags[indices][use][ok]
        return tuple(sorted(set((round(float(y), 5),int(tag)) for y,tag in zip(heights,tags))))

    def levels(self, x, z):
        return tuple(sorted({y for y,_ in self.hits(x,z)}))

    def at_pixel(self, px, py):
        return self.levels(*self.world(px, py))

