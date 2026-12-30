"""3D 地图：镜头、线条、看得见看不见，都只算数，不碰显卡也不碰界面。格式和画法见 docs/spec/map3d.md。"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from functools import cached_property

import cv2
import numpy as np

FOV = 34.                                   # 上下看多宽（度）。窄一点，远近大小差得少，更像地图
PITCH = 44.
PITCH_LOW, PITCH_HIGH = 8., 88.
CLEAR_M = 3.                                # 镜头离地面至少这么高，不钻进山里
CLEAR_TILT = .03                            # 镜头离得越远，抬高的余地越大
LINE = np.dtype([("a", "<f4", 3), ("b", "<f4", 3), ("ca", "u1", 4), ("cb", "u1", 4)])       # 一小段线：两头在哪、什么颜色
DRAPE_M = 4., 1.6                           # 贴地的线多远取一个点、抬高多少


@dataclass(frozen=True)
class Camera:
    """target 是画面正中看着的那一点（世界米），metres 是那里一个像素多少米。朝向 yaw 是罗盘角，俯角 pitch 越大越像从头顶看。
    坐标是左手的：x 东、y 上、z 北。画面第一行在上面。"""
    target: tuple
    metres: float
    yaw: float
    pitch: float
    size: tuple                             # 像素

    @cached_property
    def distance(self):
        return self.metres * self.size[1] / (2 * math.tan(math.radians(FOV / 2)))

    @cached_property
    def axes(self):
        """右、上、前三个方向。"""
        a, b = math.radians(self.yaw), math.radians(self.pitch)
        ahead = np.array([math.sin(a) * math.cos(b), -math.sin(b), math.cos(a) * math.cos(b)])
        right = np.array([math.cos(a), 0., -math.sin(a)])
        return right, np.cross(ahead, right), ahead

    @cached_property
    def eye(self):
        return np.asarray(self.target, float) - self.axes[2] * self.distance

    @cached_property
    def near(self):
        return max(.5, self.distance * .04)

    @cached_property
    def far(self):
        return self.distance * 6 + 4000.

    @cached_property
    def matrix(self):
        """世界 → 裁剪空间，列向量。上下是反着的：读回来的第一行就是画面最上面一行。"""
        view = np.eye(4)
        view[:3, :3] = self.axes
        view[:3, 3] = -view[:3, :3] @ self.eye
        s, (w, h), n, f = 1 / math.tan(math.radians(FOV / 2)), self.size, self.near, self.far
        lens = np.array([[s * h / w, 0, 0, 0], [0, -s, 0, 0], [0, 0, (f + n) / (f - n), -2 * f * n / (f - n)], [0, 0, 1, 0]])
        return lens @ view

    def project(self, points):
        """(n, 3) 世界米 → (n, 3)：像素 x、y、离镜头多深；在镜头后面的 x、y 是 NaN。"""
        clip = np.c_[np.asarray(points, float).reshape(-1, 3), np.ones(len(points))] @ self.matrix.T
        w = np.where(clip[:, 3] > self.near * .5, clip[:, 3], np.nan)
        return np.c_[(clip[:, 0] / w + 1) / 2 * self.size[0], (clip[:, 1] / w + 1) / 2 * self.size[1], clip[:, 3]]

    def ray(self, x, y):
        """画面上这一点往哪个方向看；乘上深度就是离镜头多远。"""
        t, (w, h), (right, up, ahead) = math.tan(math.radians(FOV / 2)), self.size, self.axes
        return ahead + right * ((2 * x / w - 1) * t * w / h) + up * ((1 - 2 * y / h) * t)

    @property
    def rays(self):
        """画面上一点（-1 到 1，往下是正）→ 视线，一行是右、下、前里的一个。着色器用。"""
        t, (w, h), (right, up, ahead) = math.tan(math.radians(FOV / 2)), self.size, self.axes
        return np.array([right * t * w / h, -up * t, ahead])

    def plane(self, x, y, height):
        """画面上这一点落在 height 这么高的平面上哪里：(x, z)。看着天上、太远的按地平线边上算。"""
        ray = self.ray(x, y)
        down = min(ray[1], -.06)
        at = self.eye + ray * ((height - self.eye[1]) / down)
        return float(at[0]), float(at[2])


class Relief:
    """地面大致多高：匀过的，镜头跟着它，不会一格一格地跳；再管镜头别钻进山里。"""

    def __init__(self, data, cell=16):
        self.data, self.cell = data, cell
        grid = np.asarray(data.surface.values[::4, ::4], np.float32) * _unit()
        known = grid > -1000
        self.middle = float(np.median(grid[known])) if known.any() else 0.
        weight = cv2.GaussianBlur(known.astype(np.float32), (0, 0), 8)
        self.grid = np.where(weight > .05, cv2.GaussianBlur(np.where(known, grid, 0), (0, 0), 8) / np.maximum(weight, .05), self.middle).astype(np.float32)
        self.high = cv2.dilate(np.where(known, grid, -1000).astype(np.float32), np.ones((3, 3), np.uint8))       # 12 米见方里最高的

    def _at(self, grid, x, z):
        u, v = ((np.asarray(a, np.float32) - start) / 4 - .5 for a, start in ((x, self.data.surface.x0), (z, self.data.surface.z0)))
        return cv2.remap(grid, np.atleast_1d(u).astype(np.float32), np.atleast_1d(v).astype(np.float32), cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE).ravel()

    def smooth(self, x, z):
        return float(self._at(self.grid, x, z)[0])

    def clear(self, camera, focus=.45):
        """镜头和看着的地方之间有山挡着，就把镜头抬高到看得见为止。"""
        tilts = np.arange(camera.pitch, PITCH_HIGH + .5, 1.)
        if len(tilts) < 2:
            return camera
        a, b, along = math.radians(camera.yaw), np.radians(tilts)[:, None], np.linspace(1, focus, 6)[None] * camera.distance
        flat, y = along * np.cos(b), camera.target[1] + along * np.sin(b)
        x, z = camera.target[0] - math.sin(a) * flat, camera.target[2] - math.cos(a) * flat
        high = self._at(self.high, x.ravel(), z.ravel()).reshape(x.shape)
        ok = (y > high + CLEAR_M + CLEAR_TILT * along).all(axis=1)
        best = tilts[int(ok.argmax())] if ok.any() else PITCH_HIGH
        return camera if best <= camera.pitch else Camera(camera.target, camera.metres, camera.yaw, float(best), camera.size)


def _unit():
    from src.kibo.game_data import UNIT_M
    return UNIT_M


@dataclass(frozen=True, eq=False)
class Lines:
    """一条折线。rows 是 LINE；wide 是几个像素粗；wall 是从线垂到地面的帘子 (n, 7)：位置和颜色，没有就是 None。"""
    rows: np.ndarray
    wide: float = 3.
    edge: float = 1.2                       # 深色的边多宽
    wall: np.ndarray = None


@dataclass(frozen=True, eq=False)
class Scene:
    """画一张要的全部东西。换了哪样就新做一份。"""
    camera: Camera
    dark: bool = True
    mist: tuple = (.09, .11, .145)          # 背景，远处淡进去的颜色
    lines: tuple = ()
    cut: tuple = None                       # 切开看里面：(x, z, 半径, 多高以上的不画)
    level: tuple = None                     # 比这里高的地方画斜纹：(x, 高度, z, 多大一圈)
    hatch: float = 18.                      # 斜纹几个像素一条


@dataclass(frozen=True, eq=False)
class Frame:
    image: np.ndarray                       # (高, 宽, 4) BGRA
    depth: np.ndarray                       # 小一圈的深度，米
    scene: Scene
    ready: bool                             # 该画的块都到齐了
    ms: float = 0.
    stats: dict = field(default_factory=dict)

    def seen(self, points, slack=2.5):
        """这些点（世界米）：((n, 3) 像素和深度, 离挡住它的东西多远)。没被挡住的是 0，出了画面的是无穷大。"""
        spots = self.scene.camera.project(points)
        (w, h), (rows, columns) = self.scene.camera.size, self.depth.shape
        x, y = (np.nan_to_num(spots[:, k], nan=-1.) for k in (0, 1))
        inside = (x >= 0) & (x < w) & (y >= 0) & (y < h)
        i, j = (np.clip((v * n / size).astype(int), 0, n - 1) for v, n, size in ((x, columns, w), (y, rows, h)))
        behind = spots[:, 2] - self.depth[j, i] - slack - .01 * spots[:, 2]
        return spots, np.where(inside, np.maximum(behind, 0.), np.inf)

    def pick(self, x, y):
        """画面上这一点是哪里（世界米）；点在天上、图外是 None。"""
        camera, (rows, columns) = self.scene.camera, self.depth.shape
        i, j = int(x * columns / camera.size[0]), int(y * rows / camera.size[1])
        if not (0 <= i < columns and 0 <= j < rows) or self.depth[j, i] >= camera.far * .98:
            return None
        return camera.eye + camera.ray(x, y) * float(self.depth[j, i])


def colours(names):
    return np.array([[*bytes.fromhex(name.lstrip("#")), 255] for name in names], np.uint8)


def polyline(points, colour, wide=3., edge=1.2, breaks=None, ground=None, veil=60):
    """折线 → Lines。colour 一种颜色，或者每个点一种（(n, 4) uint8）；breaks 是哪几段不画；ground 给了就垂帘子到那么高。"""
    at = np.asarray(points, np.float32).reshape(-1, 3)
    if len(at) < 2:
        return None
    ink = np.broadcast_to(colours([colour])[0] if isinstance(colour, str) else np.asarray(colour, np.uint8), (len(at), 4))
    keep = np.linalg.norm(np.diff(at, axis=0), axis=1) > 1e-3
    if breaks is not None:
        keep &= ~np.asarray(breaks, bool)
    if not keep.any():
        return None
    rows = np.empty(int(keep.sum()), LINE)
    rows["a"], rows["b"], rows["ca"], rows["cb"] = at[:-1][keep], at[1:][keep], ink[:-1][keep], ink[1:][keep]
    wall = None
    if ground is not None:
        low = at.copy()
        low[:, 1] = np.minimum(np.asarray(ground, np.float32), at[:, 1])
        tint = ink / np.float32(255)
        top, bottom = np.c_[at, tint[:, :3], np.full(len(at), veil / 255)], np.c_[low, tint[:, :3], np.full(len(at), veil / 1020)]
        a, b, c, d = top[:-1][keep], top[1:][keep], bottom[:-1][keep], bottom[1:][keep]
        wall = np.stack([a, c, b, b, c, d], axis=1).reshape(-1, 7).astype(np.float32)
    return Lines(rows, wide, edge, wall)


def drape(data, pixels, lift=DRAPE_M[1], step=DRAPE_M[0]):
    """底图像素的折线 → 贴着地面走的世界坐标 (n, 3)。没有地形的地方照旁边的高度接着走。"""
    at = np.array([data.world(x, y) for x, y in pixels], float).reshape(-1, 2)
    if len(at) < 2:
        return np.zeros((0, 3))
    parts = [np.linspace(a, b, max(1, math.ceil(math.dist(a, b) / step)), endpoint=False) for a, b in zip(at, at[1:])]
    flat = np.concatenate([*parts, at[-1:]])
    y, known = data.surface.sample(flat[:, 0], flat[:, 1]), None
    known = ~np.isnan(y)
    if not known.any():
        return np.zeros((0, 3))
    y = np.interp(np.arange(len(y)), np.flatnonzero(known), y[known])
    return np.c_[flat[:, 0], y + lift, flat[:, 1]]
