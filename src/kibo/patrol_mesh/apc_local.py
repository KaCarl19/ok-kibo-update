"""从双图原始三角面和体素生成飞行约束。无原始数据就拒绝启用。"""
from functools import lru_cache
from pathlib import Path
from hashlib import sha256

from .apc_flight import Terrain, require
from .corridor import guarded
from .space_cache import cached
from .terrain import Surface
from .approved_sites import interior

VERSION = '2868078'
FILES = {
    'fls': {
        'fls.npz': 'bc59eea08b9e2356ffae782b3dd004a9420fe663508de502a88887abcf07785c',
        'fls-space-1m.npz': '4c12177dc725bd64be4e1e0c02a18339cf32b91c614b2cd704291127d291b493',
        'fls-space-2m.npz': '9eb492bf65eaeb085e2ea6ccf016c13c59e496445d0935155b3a8d9a15e89059',
    },
    'xysg': {
        'xysg.npz': '8e40f38dc19d3a39544345c5fc476b8f4f64e9be332a96894a2424d42fae3a50',
        'xysg-space-1m.npz': 'a6a1df8c4bda9898a6857d354fde07819b1656a456dc5c164fa6e64c53c1843c',
    },
}


def load(folder, region, catalog):
    require(region in FILES, '本机还没有这张地图的网格')
    folder = Path(folder)
    for name, expected in FILES[region].items():
        path = folder / name
        require(path.is_file() and sha256(path.read_bytes()).hexdigest() == expected,
                '三维网格或体素缺失、版本不匹配')
    mesh = Surface(folder / (region+'.npz'))
    require(mesh.region == region and mesh.version == VERSION, '网格版本错误')
    volumes = cached(folder, region)
    require(sorted(v.scale for v in volumes) == ([1, 2] if region == 'fls' else [1]), '体素不全')
    scale = float(mesh.map_params[2])/8192
    from src.kibo.no_go import Zone, definitions
    from src.kibo.sweep_store import region_index
    zones = [Zone(dict(z,margin_m=z['margin_m']+3.),scale) for z in definitions(region)]
    bosses = [(p.x,p.y) for p in region_index(catalog,region).points if p.category=='地区首领']
    require(zones and bosses, '禁飞区或首领数据缺失')

    @lru_cache(4096)
    def bands(a, b):
        return guarded(mesh, volumes, a, b, 3.)

    def restriction(a, b):
        from math import dist
        dx,dz=b[0]-a[0],b[1]-a[1]
        norm=dx*dx+dz*dz
        for boss in bosses:
            u=min(1.,max(0.,((boss[0]-a[0])*dx+(boss[1]-a[1])*dz)/norm)) if norm else 0.
            if dist((a[0]+u*dx,a[1]+u*dz),boss)*scale <= 88.:
                return "靠近地区首领"
        if any(z.crosses(a,b) for z in zones):
            return "进入禁飞范围"
        try:
            interior(region, scale, a, b, 33.)
        except ValueError:
            return "地图边界余量不足"
        return None

    terrain = Terrain(mesh, bands, lambda a,b: restriction(a,b) is None)
    terrain.volumes = tuple(volumes)
    terrain.restriction = restriction
    terrain.verified_folder = folder.resolve()
    return terrain

