"""离线第三人称移动模型。时钟只在 sleep 中推进。"""
import math
import random

from src.kibo.apmap_client import MapState
from src.kibo.route import angle_diff


class SimWorld:
    def __init__(self, px_per_deg=8, noise=0, missing=0, obstacle=None, obstacles=(), glitch=0):
        self.x = self.y = self.heading = self.yaw = self.time = 0.0
        self.total_turn = 0.0
        self.px_per_deg = px_per_deg
        self.noise = noise
        self.missing = missing
        self.glitch = glitch  # 箭头读错的概率：返回一个随机朝向
        self.obstacle = obstacle
        self.obstacles = list(obstacles)  # 圆心 x、y，半径，高度（米）
        self.z = 0.
        self.mounted = False
        self.backwards = False
        self.vertical = 0
        self.holding = False
        self.recoveries = 0
        self.random = random.Random(431)

    def state(self):
        heading = self.heading + self.random.uniform(-self.noise, self.noise)
        if self.random.random() < self.missing:
            heading = None
        elif self.random.random() < self.glitch:
            heading = (self.heading + self.random.uniform(90, 270)) % 360
        return MapState("模拟", self.x, self.y, heading, 1, True, 1, None, self.time, self.mounted)

    def move_mouse_relative(self, dx):
        delta = dx / self.px_per_deg
        self.yaw = (self.yaw + delta) % 360
        self.total_turn += abs(delta)

    def forward(self, on):
        self.holding = on

    def press(self, key, seconds):
        if key == "t":
            self.mounted = False
            self.z = 0.
        elif key == "space" and not self.mounted and seconds >= 1.2:
            self.sleep(1.2)
            self.mounted = True
            seconds -= 1.2
        self.vertical = {"space": 1, "ctrl": -1}.get(key, 0)
        self.backwards = key == "s"
        try:
            self.sleep(seconds)
        finally:
            self.vertical = 0
            self.backwards = False

    def recover(self):
        self.recoveries += 1
        self.x += math.cos(math.radians(self.heading))
        self.y += math.sin(math.radians(self.heading))

    def sleep(self, seconds):
        steps = max(1, math.ceil(seconds / 0.025))
        dt = seconds / steps
        for _ in range(steps):
            self.time += dt
            if self.mounted:
                self.z = max(0., self.z + 3 * dt * self.vertical)
            if self.holding or self.backwards:
                diff = angle_diff(self.yaw, self.heading)
                self.heading += max(-180 * dt, min(180 * dt, diff))
                step = (8 if self.mounted else 5) * dt * (-1 if self.backwards else 1)
                x = self.x + step * math.sin(math.radians(self.heading))
                y = self.y - step * math.cos(math.radians(self.heading))
                collision = any(self.z < h and math.hypot(x-cx, y-cy) <= radius
                                for cx, cy, radius, h in self.obstacles)
                if not collision and not (self.obstacle and self.obstacle(self)):
                    self.x, self.y = x, y
