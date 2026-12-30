"""3D 地图：用显卡离屏画一张，再读回内存给界面贴。自己一条线程、自己一个显卡环境，不开窗口，不产生任何键鼠输入。

界面只管 ask（要画什么，新的顶掉旧的）和 frame（最新画好的一张）；没人 ask 就一张也不画，线程睡着。
moderngl、glcontext 没装，或者显卡开不出 OpenGL 3.3，failed 为真，界面退回原来那套立体图。
"""
from __future__ import annotations

import ctypes
import logging
import threading
import time

import numpy as np

from src.kibo import map3d_data
from src.ui import map3d_scene as scene3d

logger = logging.getLogger(__name__)
KEEP_MB = 64                                # 块占到这么多显存就扔最久没看的；眼前这一张要用的不扔，超一点也留着
QUALITY = ((1.5, 4), (1., 4), (.7, 0))      # 从好到省：(近处细到多远, 几倍抗锯齿)。显卡跟不上就往后退一档
SLOW_MS, SLOW_TIMES = 30., 8                # 连着这么多张都慢过这个数，算跟不上
BIG = 4e6                                   # 画面有这么多像素（4K 屏）就只用 2 倍抗锯齿：点小，看不出来，显存省一半
SMALL = 4                                   # 读回来的深度，长宽各缩这么多倍
BASE = map3d_data.LEVELS - 1                # 最粗一档整张图一直留着：没到齐的地方先用它垫，不会露洞
TILES_AT_ONCE = 6
FILL_S = .1                                 # 块还在陆续到的时候，隔这么久添一回
DXT1 = 0x83F0                               # 底图在显卡里压着放：4096 见方只占 11 MB

BLOCK_VS = """#version 330
uniform mat4 view; uniform vec3 eye; uniform vec4 box;
in vec3 at; in ivec3 normal; in uint kind;
out vec3 p; out vec3 n; out vec2 uv; flat out int what;
void main() {
    p = at - eye; n = vec3(normal) / 127.; what = int(kind & 7u);
    uv = vec2((at.x - box.x) / box.z, 1. - (at.z - box.y) / box.w);
    gl_Position = view * vec4(at, 1.);
}"""

# 沙盘的样子：朝上的面用底图的颜色，墙和崖壁用素色的料子，远处淡进背景里
BLOCK_FS = """#version 330
const vec3 CORE = vec3(.40, .37, .35);
uniform sampler2D map; uniform vec3 eye; uniform vec3 mist; uniform vec2 haze; uniform vec4 cut; uniform vec4 level; uniform float dim; uniform float maps; uniform float hatch; uniform bool core;
in vec3 p; in vec3 n; in vec2 uv; flat in int what; out vec4 ink;
const vec3 STUFF[6] = vec3[6](vec3(.60,.62,.52), vec3(.36,.62,.80), vec3(.74,.70,.65), vec3(.50,.62,.38), vec3(.96,.87,.73), vec3(.62,.53,.41));
vec3 soft(vec2 at) {                                                                   // 凑得很近时底图一格就好几个像素：四处匀一下，不露方块
    vec2 k = .5 / vec2(textureSize(map, 0));
    return (texture(map, at + k).rgb + texture(map, at - k).rgb + texture(map, at + vec2(k.x, -k.y)).rgb + texture(map, at + vec2(-k.x, k.y)).rgb) * .25;
}
void main() {
    vec3 world = p + eye;
    vec2 through = eye.xz + p.xz * (eye.y - cut.w) / max(-p.y, 1e-3);                 // 视线穿过切面的地方；落在圈里，挡在切面上头的都不画
    bool inside = cut.z > 0. && p.y < 0. && eye.y > cut.w && distance(through, cut.xy) < cut.z;
    if (inside && world.y > cut.w) discard;
    if (core) { if (!inside || what < 2) discard; ink = vec4(gl_FrontFacing ? -1. : 1.); return; }     // 数切面是不是在石头里：往下出去的面比进去的面多，就是
    float far = length(p);
    vec3 f = normalize(cross(dFdx(p), dFdy(p))); if (dot(f, p) > 0.) f = -f;
    vec3 s = normalize(n + 1e-5); bool back = dot(s, f) < -.2; if (dot(s, f) < 0.) s = -s;
    vec3 g = dot(s, f) > .8 ? s : f;
    vec3 base = STUFF[what], paint = soft(uv);
    float grey = dot(paint, vec3(.3, .59, .11));
    paint = pow(max(mix(vec3(grey), paint, 1.04), 0.), vec3(.86)) * .97 + .03;
    float up = smoothstep(.45, .8, g.y);
    float alpha = 1.;
    if (inside && what != 1) base = (what == 0 ? STUFF[2] : base) * 1.06;               // 洞里、屋里：底图画的是上头，不能贴在这里
    else if (what == 0) base = mix(mix(base, paint, .55), paint, smoothstep(.25, .6, g.y));
    else if (what == 1) { base = mix(paint, vec3(.42, .70, .86), .45); alpha = .80; }
    else if (what == 2) base = mix(base, paint, up * .72);
    else if (what == 3) base = mix(base, paint, up * .35);
    else base = mix(base, paint, up * .8);                                             // 屋顶、街道照平面图的颜色，墙是素的
    float sun = max(dot(g, normalize(vec3(-.55, .75, .38))), 0.);                      // 西北上方来的光，和纸地图的晕渲一样
    vec3 light = mix(vec3(.46, .46, .49), vec3(.72, .72, .71), g.y * .5 + .5) + vec3(.52, .48, .40) * sun;
    vec3 c = base * light;
    if (what == 1) c += .10 * pow(1. - abs(dot(normalize(p), g)), 3.);
    if (what == 0) {                                                      // 等高线：10 米一条，50 米一条粗的
        float w = fwidth(world.y), a = abs(fract(world.y / 10. - .5) - .5) * 10. / max(w, 1e-4), b = abs(fract(world.y / 50. - .5) - .5) * 50. / max(w, 1e-4);
        float thin = (1. - smoothstep(.4, 1.3, a)) * (1. - smoothstep(1., 2.6, w)) * .12, thick = (1. - smoothstep(.7, 1.7, b)) * (1. - smoothstep(3., 9., w)) * .16;
        c = mix(c, vec3(.08, .10, .14), max(thin, thick) * maps);                      // 凑近了一条一条像裂缝，不画
    }
    if (level.w > 0.) {                                                                // 比人高的地方：前面要翻过去或者绕开的
        float near = 1. - smoothstep(level.w * .8, level.w, distance(world.xz, level.xz)), over = world.y - level.y;
        float stripe = smoothstep(.0, .12, abs(fract((gl_FragCoord.x + gl_FragCoord.y) / hatch) - .5) - .28);        // 斜纹：底下什么颜色都认得出，也不会和本来就红的弄混
        c = mix(c, vec3(.90, .27, .20), near * smoothstep(0., 1.5, over) * (.09 + .36 * stripe));
        c = mix(c, vec3(1., .93, .88), near * (1. - smoothstep(.6, 1.8, abs(over) / max(fwidth(world.y), 1e-4))) * .85);
    }
    if (inside && back && what != 0) { c = CORE; alpha = 0.; }                         // 切开的石头、墙，里头是实心的颜色；透明度记 0，后面不描边不压暗
    if (cut.z > 0. && p.y < 0. && eye.y > cut.w) {                                    // 切口的边
        float rim = distance(through, cut.xy) - cut.z;
        c = mix(c, vec3(1., .95, .90), (1. - smoothstep(1., 2.2, abs(rim) / max(fwidth(rim), 1e-4))) * .85);
    }
    c *= alpha > 0. ? dim : 1.;
    ink = vec4(mix(c, mist, smoothstep(haze.x, haze.y, far) * smoothstep(0., 1., haze.y)), alpha);
}"""

FULL_VS = """#version 330
void main() { gl_Position = vec4(vec2(gl_VertexID & 1, gl_VertexID >> 1) * 4. - 1., 0., 1.); }"""

# 凹的地方压暗、凸的棱提亮。1/深度 在画面上沿着平面是直的，所以斜着看的平地不会发黑，也没有噪点
SHADE_FS = """#version 330
const vec3 CORE = vec3(.40, .37, .35);
uniform sampler2D picture; uniform sampler2D deep; uniform vec2 lens; uniform vec2 haze;
uniform vec3 eye; uniform mat3 rays; uniform vec4 cut; uniform sampler2D core;
out vec4 ink;
float rock(ivec2 at) { at = clamp(at, ivec2(0), textureSize(deep, 0) - 1); return texelFetch(core, at, 0).r > .5 || texelFetch(picture, at, 0).a < .5 || texelFetch(deep, at, 0).r == 1. ? 1. : 0.; }                          // 切口里什么都没有的地方也是实心的石头，不是天
float bump(float v) { return v * (1. - smoothstep(.006, .022, abs(v))); }                // 前后隔得远的（树枝和后面的地）不算，免得在地上印出影子
float q(ivec2 at) { float z = texelFetch(deep, clamp(at, ivec2(0), textureSize(deep, 0) - 1), 0).r * 2. - 1.; return (lens.y + lens.x - z * (lens.y - lens.x)) / (2. * lens.x * lens.y); }
void main() {
    ivec2 at = ivec2(gl_FragCoord.xy);
    vec4 c = texelFetch(picture, at, 0);
    vec3 ray = rays * vec3(gl_FragCoord.xy / vec2(textureSize(deep, 0)) * 2. - 1., 1.);
    bool hole = cut.z > 0. && ray.y < 0. && distance(eye.xz + ray.xz * (eye.y - cut.w) / -ray.y, cut.xy) < cut.z;
    float here = q(at), far = 1. / here, dark = 0., bright = 0.;
    if (texelFetch(deep, at, 0).r < 1.) {
        const ivec2 way[4] = ivec2[4](ivec2(1, 0), ivec2(0, 1), ivec2(1, 1), ivec2(1, -1));
        for (int r = 0; r < 4; r++) {
            int step = r == 0 ? 1 : r == 1 ? 3 : r == 2 ? 8 : 18;
            for (int k = 0; k < 4; k++) {
                float a = q(at + way[k] * step) / here - 1., b = q(at - way[k] * step) / here - 1.;
                if (r > 0) { a = bump(a); b = bump(b); } else { a = clamp(a, -.05, .05); b = clamp(b, -.05, .05); }
                float bend = (a + b) * 60. / float(step);
                dark += clamp(bend * (r > 1 ? 2.2 : 1.), 0., 1.) * (r > 1 ? .055 : .04);
                bright += clamp(-bend, 0., 1.) * .022;
            }
        }
    }
    float clear = 1. - smoothstep(haze.x, haze.y, far);
    clear *= smoothstep(.1, .7, c.a);
    vec3 v = c.rgb * (1. - min(dark, .55) * clear) + bright * clear * .55;
    if (hole) {                                                                        // 切面连成平平的一片，边上一道深线
        float solid = 0.;
        for (int k = 0; k < 9; k++) solid += rock(at + ivec2(k % 3, k / 3) - 1);
        solid = smoothstep(2.5, 6.5, solid);                                           // 一两个点的缝、碎屑不算
        v = mix(v, CORE, solid) * (1. - 1.6 * solid * (1. - solid));
    }
    ink = vec4(v, 1.);
}"""

DEEP_FS = """#version 330
uniform sampler2D deep; uniform vec2 lens; uniform int small; out float far;
void main() {
    float z = texelFetch(deep, min(ivec2(gl_FragCoord.xy) * small + small / 2, textureSize(deep, 0) - 1), 0).r * 2. - 1.;
    far = 2. * lens.x * lens.y / (lens.y + lens.x - z * (lens.y - lens.x));
}"""

LINE_VS = """#version 330
uniform mat4 view; uniform vec2 size; uniform float wide; uniform float lift;
in vec3 a; in vec3 b; in vec4 ca; in vec4 cb;
out vec2 at; flat out float len; out vec4 tint;
void main() {
    vec4 p = view * vec4(a, 1.), q = view * vec4(b, 1.);
    float n = .5;
    if (p.w < n && q.w < n) { gl_Position = vec4(2., 2., 2., 1.); return; }
    if (p.w < n) p = mix(p, q, (n - p.w) / (q.w - p.w)); if (q.w < n) q = mix(q, p, (n - q.w) / (p.w - q.w));
    vec2 u = p.xy / p.w * size * .5, v = q.xy / q.w * size * .5, d = v - u; len = length(d);
    vec2 t = len > 1e-3 ? d / len : vec2(1., 0.), r = vec2(-t.y, t.x);
    float end = float(gl_VertexID & 1), side = float(gl_VertexID >> 1) * 2. - 1., half_ = wide * .5 + 1.;
    vec2 spot = mix(u - t * half_, v + t * half_, end) + r * side * half_;
    at = vec2(mix(-half_, len + half_, end), side * half_);
    vec4 k = end > .5 ? q : p; tint = end > .5 ? cb : ca;
    gl_Position = vec4(spot / (size * .5) * k.w, k.z - lift * k.w, k.w);
}"""

LINE_FS = """#version 330
uniform float wide; uniform float power; uniform vec4 rim;
in vec2 at; flat in float len; in vec4 tint; out vec4 ink;
void main() {
    float d = length(vec2(at.x - clamp(at.x, 0., len), at.y)), h = wide * .5, a = 1. - smoothstep(h - .7, h + .5, d);
    if (a <= 0.) discard;
    ink = vec4(mix(tint.rgb, rim.rgb, rim.a), tint.a * a * power);
}"""

WALL_VS = """#version 330
uniform mat4 view; in vec3 at; in vec4 tone; out vec4 tint;
void main() { tint = tone; gl_Position = view * vec4(at, 1.); }"""
WALL_FS = """#version 330
in vec4 tint; out vec4 ink; void main() { ink = tint; }"""


def available():
    """两个小包装了没有。只看找不找得到，不开显卡。"""
    from importlib.util import find_spec
    return find_spec("moderngl") is not None and find_spec("glcontext") is not None


def cover(wanted, have):
    """该画的块里有的还没到：先用手里更粗（或更细）的垫上，别让同一块地画两遍。返回 (这回画哪些, 还缺哪些)。"""
    missing = [key for key in wanted if key not in have]
    show, big = [key for key in wanted if key in have], set()
    for level, ix, iz in missing:
        for up in range(1, map3d_data.LEVELS - level):
            if (key := (level + up, ix >> up, iz >> up)) in have:
                big.add(key)
                break
        else:
            if level:
                show += [key for key in ((level - 1, 2 * ix + a, 2 * iz + b) for a in (0, 1) for b in (0, 1)) if key in have]
    def under(key):
        return any((up, key[1] >> up - key[0], key[2] >> up - key[0]) in big for up in range(key[0] + 1, map3d_data.LEVELS))
    return [key for key in dict.fromkeys([*show, *big]) if not under(key)], missing


class _Bell:
    """叫醒线程用。显卡环境带着一个看不见的小窗口，它的消息也要有人收，不然别的程序群发消息时会等它。"""

    def __init__(self):
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateEventW.restype = ctypes.c_void_p
        self.handle = ctypes.c_void_p(self.kernel.CreateEventW(None, False, False, None))
        self.message = (ctypes.c_byte * 64)()

    def ring(self):
        self.kernel.SetEvent(self.handle)

    def wait(self, seconds=None):
        end = None if seconds is None else time.monotonic() + seconds
        while True:
            left = 0xFFFFFFFF if end is None else max(0, round((end - time.monotonic()) * 1000))
            got = self.user.MsgWaitForMultipleObjectsEx(1, ctypes.byref(self.handle), left, 0x04FF, 4)
            if got != 1:
                return
            while self.user.PeekMessageW(self.message, None, 0, 0, 1):
                self.user.DispatchMessageW(self.message)

    def __del__(self):
        self.kernel.CloseHandle(self.handle)


class Renderer(threading.Thread):
    """一张图一个。texture 是底图（BGR，正方形）。ready 在这条线程里叫，界面拿它发一个 Qt 信号。"""

    def __init__(self, region, texture, ready=lambda: None, opened=map3d_data.load):
        super().__init__(name="map3d-draw", daemon=True)
        self.region, self.texture, self._ready, self._opened = region, texture, ready, opened
        self.world = self.relief = self.frame = None
        self.failed, self.empty, self.quality = False, False, 0 # 用不了了；empty：不是显卡的事，是没有这张图的数据
        self.why = ""
        self.floors, self._looked = (None, []), False           # 画面正中底下有哪几层：((x, z) 各除以 2, World.floors)
        self._scene, self._shut, self._fresh = None, False, False
        self._bell = _Bell()
        self.start()

    # ---- 界面那边叫的 ----

    def ask(self, scene):
        """要这样的一张。没画完又来新的，中间的就不画了。"""
        self._scene = scene
        self._bell.ring()

    def close(self):
        """马上返回，显存由那条线程自己放。"""
        self._shut = True
        self._bell.ring()

    # ---- 自己的线程 ----

    def run(self):
        loader = None
        try:
            loader = self._start()
            self._loop(loader)
        except Exception as error:
            if not self._shut:
                logger.warning("3D 地图开不起来：%s", error, exc_info=True)
                self.why, self.empty, self.failed = str(error), isinstance(error, FileNotFoundError), True
                self._ready()
        finally:
            if loader is not None:
                loader.close()
            self._release()

    def _start(self):
        import moderngl
        self.gl = gl = moderngl.create_standalone_context(require=330)
        self.tiles, self.used, self.passed = {}, {}, 0          # 块 → 显卡里的几份；最近一次用到是第几张
        self.targets, self.slow = None, 0
        self.lines = {}
        logger.info("3D 地图：用的是 %s", gl.info["GL_RENDERER"])
        opengl = ctypes.WinDLL("opengl32")                      # 走 ctypes 调：等显卡、往内存搬的时候放开 Python 的锁
        self.pixels = opengl.glReadPixels
        self.pixels.argtypes = [ctypes.c_int] * 4 + [ctypes.c_uint] * 2 + [ctypes.c_void_p]
        self.pixels.restype = None
        self.block = gl.program(vertex_shader=BLOCK_VS, fragment_shader=BLOCK_FS)
        self.shade = gl.program(vertex_shader=FULL_VS, fragment_shader=SHADE_FS)
        self.deep = gl.program(vertex_shader=FULL_VS, fragment_shader=DEEP_FS)
        self.line = gl.program(vertex_shader=LINE_VS, fragment_shader=LINE_FS)
        self.wall = gl.program(vertex_shader=WALL_VS, fragment_shader=WALL_FS)
        self.full, self.small = gl.vertex_array(self.shade, []), gl.vertex_array(self.deep, [])
        self.map = self._picture(self.texture)
        self.texture = None
        loader = map3d_data.Loader(self.region, ready=self._bell.ring, opened=self._opened)
        while loader.world is None and not loader.failed and not self._shut:
            self._bell.wait(1.)
        if loader.failed:
            loader.close()
            raise FileNotFoundError("没有这张图的 3D 网格")
        if self._shut:
            return loader
        world = loader.world
        self.relief = scene3d.Relief(world.data)
        x, z = world.data.centre
        self.block["box"] = x - world.data.side / 2, z - world.data.side / 2, world.data.side, world.data.side
        n = world.count(BASE)
        self.base = [(BASE, i, j) for j in range(n) for i in range(n) if world.bounds[BASE][j * n + i][0] <= world.bounds[BASE][j * n + i][3]]
        self.world = world                                      # 最后才放上去：界面看到它就算开好了
        self._ready()
        return loader

    def _picture(self, image):
        """底图放进显卡：一条一条地传，中间放开锁。先试压着放的，显卡不会压就缩小一半照原样放。"""
        import cv2
        gl, side = self.gl, image.shape[0]
        for how in ({"internal_format": DXT1}, {}):
            if not how and side > 2048:
                image, side = cv2.resize(image, (2048, 2048), interpolation=cv2.INTER_AREA), 2048
            gl.error                                            # 读一下就清掉以前的
            texture = gl.texture((side, side), 3, alignment=1, **how)
            texture.swizzle = "BGR1"
            for top in range(0, side, 256):
                texture.write(np.ascontiguousarray(image[top:top + 256]), (0, top, side, min(256, side - top)), alignment=1)
                time.sleep(.001)
            texture.build_mipmaps()
            if gl.error == "GL_NO_ERROR":
                break
            texture.release()
        texture.filter = gl.LINEAR_MIPMAP_LINEAR, gl.LINEAR
        texture.anisotropy = 8.
        texture.repeat_x = texture.repeat_y = False
        return texture

    def _loop(self, loader):
        drawn, last = None, 0.
        while not self._shut:
            scene = self._scene
            if scene is None:
                self._bell.wait()
                continue
            ready = self._gather(loader, scene)
            if scene is drawn and self._fresh and (early := FILL_S - (time.monotonic() - last)) > 0:
                self._bell.wait(early)                          # 镜头没动，只是又到了几块：攒一攒再画
                continue
            if scene is not drawn or self._fresh:
                last = time.monotonic()
                self.frame, self._fresh, drawn = self._draw(scene, ready), False, scene
                self._ready()
            elif self._scene is scene:
                self._under(scene)
                if self._scene is scene:
                    self._bell.wait(None if self._looked else .2)

    def _gather(self, loader, scene):
        """该有哪些块，缺的去要，到了的放进显卡。都齐了返回真。"""
        for key, tile in loader.take(TILES_AT_ONCE):
            self._keep(key, tile)
            self._fresh = True
        camera = scene.camera
        wanted = self.world.visible(camera.eye, camera.matrix, near=QUALITY[self.quality][0])
        self.show, missing = cover(wanted, self.tiles)
        self.passed += 1
        for key in (*wanted, *self.show, *self.base):           # 这一张该有的都算在用，还没轮到画的也算：扔了马上又得去要，一直转圈
            if key in self.tiles:
                self.used[key] = self.passed
        lacking = [key for key in self.base if key not in self.tiles] + missing
        loader.want(lacking)
        return not lacking

    def _under(self, scene):
        """没别的事做的时候，看看画面正中底下有没有洞、屋子。凑近了才看，隔得远切开也看不清。"""
        x, _, z = scene.camera.target
        key = round(x / 2), round(z / 2)
        self._looked = True
        if self.floors[0] == key or scene.camera.distance > 700:
            return
        self.floors = key, self.world.floors(x, z)
        self._ready()

    def _keep(self, key, tile):
        gl, parts, size = self.gl, [], 0
        for mesh in (tile.ground, tile.solids, tile.water):
            if len(mesh.triangles):
                points, faces = gl.buffer(mesh.vertices), gl.buffer(mesh.triangles)
                parts.append((gl.vertex_array(self.block, [(points, "3f4 3i1 1u1", "at", "normal", "kind")], faces), points, faces))
                size += mesh.bytes
            else:
                parts.append(None)
        self.tiles[key], self.used[key] = (parts, size), self.passed
        total = sum(size for _, size in self.tiles.values())
        for old in sorted(self.tiles, key=self.used.get):
            if total <= KEEP_MB << 20 or old in self.base or self.used[old] >= self.passed:
                break
            total -= self.tiles[old][1]
            _free(self.tiles.pop(old)[0])
            del self.used[old]

    def _resize(self, size):
        samples = min(QUALITY[self.quality][1], 2 if size[0] * size[1] > BIG else 4)
        key = size, samples
        if self.targets is not None and self.targets["key"] == key:
            return self.targets
        if self.targets is not None:
            self.gl.detect_framebuffer(0).use()                 # 正用着的框先放下再扔，不然做新的时候显卡会报一回错
            _free(self.targets["all"])
        gl, (w, h) = self.gl, size
        samples = min(samples, gl.max_samples)
        colour, deep = gl.texture(size, 4), gl.depth_texture(size)
        deep.compare_func = ""
        deep.filter = colour.filter = gl.NEAREST, gl.NEAREST
        plain = gl.framebuffer(colour, deep)
        rough = gl.framebuffer(gl.renderbuffer(size, 4, samples=samples), gl.depth_renderbuffer(size, samples=samples)) if samples else plain
        out = gl.renderbuffer(size, 4)
        little = (w + SMALL - 1) // SMALL, (h + SMALL - 1) // SMALL
        far = gl.renderbuffer(little, 1, dtype="f4")
        self.targets = dict(key=key, colour=colour, deep=deep, plain=plain, rough=rough, done=gl.framebuffer(out),
                            over=gl.framebuffer(out, deep), little=little, far=gl.framebuffer(far))
        self.targets["all"] = [v for v in self.targets.values() if hasattr(v, "release")] + [out, far]
        self.targets["core"] = None                             # 切开的时候才要的一张：(贴图, 画进去的框)
        return self.targets

    def _draw(self, scene, ready):
        """画一张。显卡中途没了（换驱动、驱动重启）读回来的是全黑的，不会自己报错：每张都问一声，有错就不交出去。"""
        frame = self._paint(scene, ready)
        if (wrong := self.gl.error) != "GL_NO_ERROR":
            raise RuntimeError(f"显卡报错 {wrong}")
        return frame

    def _paint(self, scene, ready):
        began = time.perf_counter()
        gl, camera, to = self.gl, scene.camera, self._resize(scene.camera.size)
        view = camera.matrix.T.astype("f4").tobytes()
        mist = scene.mist
        haze = camera.distance * 2.2 + 150., camera.distance * 5. + 900.
        lens = camera.near, camera.far
        p = self.block
        p["view"].write(view)
        p["eye"], p["mist"], p["haze"], p["dim"] = tuple(camera.eye), mist, haze, .92 if scene.dark else 1.04
        p["maps"] = min(1., max(0., (camera.metres - .3) / .5))
        p["cut"] = scene.cut or (0., 0., 0., 0.)
        p["level"] = scene.level or (0., 0., 0., 0.)
        p["hatch"], p["core"] = scene.hatch, False
        if scene.cut:
            if to["core"] is None:
                count = gl.texture(camera.size, 1, dtype="f2")
                count.filter = gl.NEAREST, gl.NEAREST
                to["core"] = count, gl.framebuffer(count)
                to["all"] += to["core"]
            p["core"] = True
            to["core"][1].use()
            gl.clear()
            gl.enable_only(gl.BLEND)
            gl.blend_func = gl.ONE, gl.ONE
            for key in self.show:
                if (one := self.tiles[key][0][1]) is not None:
                    one[0].render()
            gl.blend_func = gl.DEFAULT_BLENDING
            p["core"] = False
        to["rough"].use()
        gl.clear(*mist, 1.)
        gl.enable_only(gl.DEPTH_TEST)
        self.map.use(0)
        for part in range(3):                                   # 地面、石头房子，最后是半透明的水
            if part == 2:
                gl.enable(gl.BLEND)
            for key in self.show:
                if (one := self.tiles[key][0][part]) is not None:
                    one[0].render()
        gl.disable(gl.BLEND)
        if to["rough"] is not to["plain"]:
            gl.copy_framebuffer(to["plain"], to["rough"])
        gl.disable(gl.DEPTH_TEST)
        to["colour"].use(0)
        to["deep"].use(1)
        s = self.shade
        s["core"] = 2
        if scene.cut:
            to["core"][0].use(2)
        s["picture"], s["deep"], s["lens"], s["haze"], s["eye"], s["cut"] = 0, 1, lens, haze, tuple(camera.eye), scene.cut or (0., 0., 0., 0.)
        s["rays"] = tuple(camera.rays.ravel())
        to["done"].use()
        self.full.render(gl.TRIANGLES, 3)
        self.deep["deep"], self.deep["lens"], self.deep["small"] = 1, lens, SMALL
        to["far"].use()
        self.small.render(gl.TRIANGLES, 3)
        far = self._read(to["little"], 0x1903, 0x1406, np.empty(to["little"][::-1], np.float32))
        if scene.lines:
            self._strokes(scene, to, view)
        w, h = camera.size
        to["done"].use()
        image = self._read((w, h), 0x80E1, 0x1401, np.empty((h, w, 4), np.uint8))
        ms = (time.perf_counter() - began) * 1000
        self._pace(ms if ready else 0.)
        return scene3d.Frame(image, far, scene, ready, ms, dict(tiles=len(self.show), triangles=sum(one[2].size // 12 for key in self.show for one in self.tiles[key][0] if one),
                                                              mb=sum(size for _, size in self.tiles.values()) / 1048576, quality=self.quality))

    def _read(self, size, what, kind, into):
        self.pixels(0, 0, *size, what, kind, into.ctypes.data)
        return into

    def _strokes(self, scene, to, view):
        """路线和帘子。挡在后面的那一截也淡淡画出来，线不会断得莫名其妙。"""
        gl = self.gl
        now = {}
        for one in scene.lines:                                 # 同一条线（同一个对象）只传一回
            kept = self.lines.pop(id(one), None)
            if kept is None:
                rows = gl.buffer(one.rows)
                kept = [one, gl.vertex_array(self.line, [(rows, "3f4 3f4 4f1 4f1/i", "a", "b", "ca", "cb")]), rows]
                if one.wall is not None:
                    wall = gl.buffer(one.wall)
                    kept += [gl.vertex_array(self.wall, [(wall, "3f4 4f4", "at", "tone")]), wall]
            now[id(one)] = kept
        _free([kept[1:] for kept in self.lines.values()])
        self.lines = now
        to["over"].use()
        to["over"].depth_mask = False
        gl.enable_only(gl.BLEND | gl.DEPTH_TEST)
        self.wall["view"].write(view)
        self.line["view"].write(view)
        self.line["size"], self.line["lift"] = to["key"][0], .00004
        for one, line, rows, *wall in now.values():
            if wall:
                wall[0].render()
        for one, line, rows, *_ in now.values():
            for wide, rim, ghost, power in ((one.wide + 2 * one.edge, (.05, .08, .13, 1.), 0., .8), (one.wide, (0., 0., 0., 0.), .32, 1.)):
                self.line["wide"], self.line["rim"] = wide, rim     # 先铺一层深色的边，再画线；一段一段接着的地方才不会露出黑印
                for rule, strong in ((">", ghost), ("<=", power)):
                    if strong:
                        gl.depth_func = rule
                        self.line["power"] = strong
                        line.render(gl.TRIANGLE_STRIP, 4, instances=len(one.rows))
        gl.depth_func = "<="
        to["over"].depth_mask = True

    def _pace(self, ms):
        """显卡跟不上就省一档，这一回开着不再升回去。"""
        self.slow = self.slow + 1 if ms > SLOW_MS else 0
        if self.slow >= SLOW_TIMES and self.quality < len(QUALITY) - 1:
            self.quality, self.slow = self.quality + 1, 0
            logger.info("3D 地图：显卡画一张要 %.0f 毫秒，画粗一点", ms)

    def _release(self):
        gl = getattr(self, "gl", None)
        if gl is None:
            return
        try:
            _free([parts for parts, _ in self.tiles.values()])
            _free([kept[1:] for kept in self.lines.values()])
            _free(self.targets["all"] if self.targets else [])
            self.tiles, self.lines, self.targets = {}, {}, None  # world、relief 留着：界面可能正照着画，它放手了自然就没了
            gl.release()
        except Exception:
            logger.debug("3D 地图：放显存时出错", exc_info=True)


def _free(things):
    for one in things:
        if isinstance(one, (list, tuple)):
            _free(one)
        elif one is not None:
            one.release()
