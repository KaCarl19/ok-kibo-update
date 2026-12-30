"""只读画面姿态观测；行比例从画面顶部向下计。"""
from dataclasses import dataclass

import cv2
import numpy as np


@dataclass(frozen=True)
class Horizon:
    row: float | None
    confidence: float


def horizon(frame):
    if frame is None or not frame.size:
        return Horizon(None, 0.)
    small = cv2.resize(frame[:, :, :3], (240, 144), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(cv2.GaussianBlur(small, (5, 5), 0), cv2.COLOR_BGR2HSV)
    hue, sat, val = cv2.split(hsv)
    # 中央取样避开小地图和任务栏。用局部纹理排除蓝色屋顶和白色山体。
    scene = small[:, 60:197]
    gray = cv2.cvtColor(scene, cv2.COLOR_BGR2GRAY)
    if gray.std() < 4:
        return Horizon(None, 0.)
    rough = cv2.blur(abs(cv2.Laplacian(gray, cv2.CV_32F)), (5,5))
    h,s,v = cv2.split(cv2.cvtColor(scene, cv2.COLOR_BGR2HSV))
    smooth_blue = (h >= 90) & (h <= 132) & (s > 35) & (v > 32) & (rough < 7)
    smooth_sky = smooth_blue | ((s < 54) & (v > 155) & (rough < 7))
    upper = smooth_sky[2:57].mean()
    top = np.median(v[:16])
    # Require textured terrain above center; count pale cloud as possible sky.
    if (upper < .33 or upper < .42 and top < 130 and smooth_blue[56:92].mean() < .1) and rough[2:57].mean() > 10:
        # 夜空星点/云丝也有纹理：上半部几乎全是蓝色时是仰视天空，不是俯视地面（fls 4 段 2026-12-08 误判后越抬越高）。Claude
        # 区分：天空色相几乎单一（色相标准差约 2），夜间蓝调地面仍有 8 以上。
        if ((h >= 90) & (h <= 132) & (s > 35))[2:57].mean() > .6 and h[2:57].std() < 6.5:
            return Horizon(None, 0.)
        return Horizon(.05, .82)
    # A blue sky brightens towards the horizon above a textured foreground.
    if (smooth_blue[:57].mean() > .38 and smooth_blue[56:92].mean() > .28
            and np.median(v[45:60]) > top + 20 and rough[96:].mean() > 14
            and smooth_blue[100:].mean() < .30):
        return Horizon(.70, .80)
    sky = (((hue >= 88) & (hue <= 120) & (val > 100))
           | ((sat < 54) & (val > 155))).astype(np.float32)
    sky = cv2.blur(sky, (5, 5))
    rows = []
    for x in range(60, 197, 3):
        col = sky[:, x]
        if col[3:9].mean() < .8:
            continue
        ends = np.flatnonzero(col[9:115] < .35)
        if len(ends):
            y = 9 + ends[0]
            if col[y:y+8].mean() < .35:
                rows.append(y)
    if not rows:
        return Horizon(None, 0.)
    y = float(np.median(rows))
    agreement = np.count_nonzero(np.abs(np.asarray(rows)-y) <= 8)/46
    # 无清晰明暗/色彩分层时雪地、雾和建筑顶面容易冒充天空。
    i = int(y)
    contrast = np.linalg.norm(small[i-8:i-3,60:198].mean((0,1))
                              - small[i+3:i+8,60:198].mean((0,1)))
    return Horizon(y/144, float(agreement * min(1., contrast/55)))


def view_yaw(frame):
    """整张画面里，小地图上那块浅色扇形对着哪边：就是镜头朝哪边（度），看不出来是 None。"""
    from bsm.calibrate import prior_circle
    from bsm.heading import estimate_view
    from bsm.locator import CENTER, FRAME_SIZE, RADIUS
    if not isinstance(frame, np.ndarray) or not frame.size:
        return None
    h, w = frame.shape[:2]
    x, y, r = prior_circle(w, h)
    x0, y0, half = max(0, int(x - 1.4 * r)), max(0, int(y - 1.4 * r)), int(2.8 * r)
    zoom = RADIUS / r
    affine = np.float32([[zoom, 0, CENTER[0] - (x - x0) * zoom], [0, zoom, CENTER[1] - (y - y0) * zoom]])
    return estimate_view(cv2.warpAffine(frame[y0:y0 + half, x0:x0 + half, :3], affine, FRAME_SIZE))


def _filled_fan(gray):
    # 小尺寸 HUD 上扇边可能只有一个像素。扇内靠近箭头较亮，向外缘渐隐；
    # 同一方位的外环作为局部底图参照，要求三个内环都能看到宽亮区。
    angles = np.deg2rad(np.arange(360))
    from bsm.locator import CENTER
    cx, cy = CENTER

    def ring(low, high):
        radius = np.arange(low, high)[:, None]
        xs = np.rint(cx + radius*np.sin(angles)).astype(int)
        ys = np.rint(cy - radius*np.cos(angles)).astype(int)
        return np.median(gray[ys, xs], axis=0)
    outer = ring(76, 98)
    centers = []
    for lo, hi in ((23, 34), (35, 47), (48, 59)):
        profile = np.clip(ring(lo, hi)-outer, -90., 90.)
        scores = np.convolve(np.pad(profile, (40, 39), mode="wrap"),
                             np.ones(80)/80, mode="valid")
        best = int(np.argmax(scores))
        if scores[best] < 32 or scores[best]-np.median(scores) < 45:
            return None
        centers.append(best)
    delta = (np.array(centers)-centers[0]+180)%360-180
    if np.ptp(delta) > 22:
        return None
    return (centers[0]+np.mean(delta))%360


def yaw_offset(frame, *, filled=False):
    from bsm.calibrate import prior_circle
    from bsm.heading import estimate_heading
    from bsm.locator import CENTER, FRAME_SIZE, RADIUS
    if frame is None or not frame.size:
        return None
    h,w = frame.shape[:2]
    x,y,r = prior_circle(w,h)
    affine = np.float32([[RADIUS/r,0,CENTER[0]-x*RADIUS/r],
                         [0,RADIUS/r,CENTER[1]-y*RADIUS/r]])
    roi = cv2.warpAffine(frame[:,:,:3], affine, FRAME_SIZE)
    arrow = estimate_heading(roi)
    if arrow is None:
        return None
    # 半径分层寻找两条明亮扇边；要求不同半径给出一致中线。
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    angles = np.deg2rad(np.arange(360))
    centers = []
    for lo,hi in ((26,43),(45,65),(67,88)):
        radii = np.arange(lo,hi)[:,None]
        ring = gray[np.rint(CENTER[1]-radii*np.cos(angles)).astype(int),
                    np.rint(CENTER[0]+radii*np.sin(angles)).astype(int)].mean(0)
        edge = ring - (np.roll(ring,5)+np.roll(ring,-5))/2
        strength, center = max((float(pair.max()), int(pair.argmax()))
              for half in range(20,51,2)
              for pair in [np.minimum(np.roll(edge,half),np.roll(edge,-half))])
        if strength < 9:
            break
        centers.append(center)
    if len(centers) == 3:
        delta = (np.array(centers)-centers[0]+180)%360-180
        if np.max(abs(delta)) <= 8:
            return float((centers[0]+np.mean(delta)-arrow+180)%360-180)
    center = _filled_fan(gray) if filled else None
    return None if center is None else float((center-arrow+180)%360-180)
