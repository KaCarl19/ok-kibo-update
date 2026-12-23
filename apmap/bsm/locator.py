"""小地图匹配与跟踪。"""
from dataclasses import dataclass, replace
from functools import lru_cache
import logging
import math
from zlib import crc32
from threading import Lock, local
from time import monotonic

import cv2
import numpy as np

CENTER = (153, 145)
RADIUS = 123
FRAME_SIZE = (310, 290)
FOG_VALUE = 60
FOG_MAX_CHANNEL_SPREAD = 24
FOG_TEXTURE_FLOOR = .5
FOG_TEXTURE_RELATIVE = .025
FOG_TEXTURE_WINDOW = (7, 7)
FOG_MIN_PATCH = 800
FOG_PADDING = (7, 7)
FOG_LIMIT = .60
MIN_USABLE_FRACTION = .30
FOG_STATE = "未探索区域"
# G6 高斯至少 85% 落在共同支撑内，排除约 6px 的平直边缘。
DETAIL_SUPPORT = .85
# 宽场异图精峰最高 .266，孪生真峰最低 .402。雾边有图标且尺度偏 6% 时
# 原尺度的偏移峰仍可达 .729，因此局部精化门槛也随评分区域重标。
DETAIL_MIN_CORRELATION = .34
DETAIL_REFINE_BELOW = .75
# 真图缺失时微变帧可在假孪生处配对。重开前须通过 inner_adv 回放。
INNER_RESEARCH = False


def features(bgr, kind):
    if kind == "color":
        return bgr
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    if kind == "gradient":
        return cv2.magnitude(cv2.Sobel(gray, cv2.CV_32F, 1, 0),
                             cv2.Sobel(gray, cv2.CV_32F, 0, 1))
    return gray


def normalized(frame):
    return frame if frame.shape[1::-1] == FRAME_SIZE else cv2.resize(frame, FRAME_SIZE)


@lru_cache(maxsize=2)
def base_mask(radius=113):
    y, x = np.ogrid[:290, :310]
    r = (x - CENTER[0])**2 + (y - CENTER[1])**2
    mask = (r <= radius**2) & (r >= 39**2)
    mask &= ~((x < 61) & (y < 112))
    mask &= ~((x < 63) & (y > 216))
    return mask.astype(np.uint8)


def fog_mask(frame):
    """Find contiguous dark, locally flat patches in a normalized crop."""
    disc = base_mask().astype(bool)
    b, g, r = cv2.split(frame)
    value = cv2.max(cv2.max(b, g), r)
    spread = value - cv2.min(cv2.min(b, g), r)
    dark = (value < FOG_VALUE) & (spread <= FOG_MAX_CHANNEL_SPREAD) & disc
    if np.count_nonzero(dark) < FOG_MIN_PATCH:
        return np.zeros_like(dark, dtype=np.uint8)
    pixels = frame.astype(np.float32)
    mean = cv2.blur(pixels, FOG_TEXTURE_WINDOW)
    variance = cv2.blur(pixels * pixels, FOG_TEXTURE_WINDOW) - mean * mean
    # Darkening reduces terrain contrast. Scale the tolerance with local brightness.
    tolerance = FOG_TEXTURE_FLOOR + FOG_TEXTURE_RELATIVE * mean.max(axis=2)
    flat = dark & (variance.max(axis=2) <= tolerance**2)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(flat.astype(np.uint8))
    large = stats[:, cv2.CC_STAT_AREA] >= FOG_MIN_PATCH
    large[0] = False
    return cv2.dilate(large[labels].astype(np.uint8), np.ones(FOG_PADDING, np.uint8)) & disc


def fog_fraction(roi):
    return np.count_nonzero(fog_mask(normalized(roi))) / np.count_nonzero(base_mask())


def clean_mask(frame, fog, radius=113):
    # Bright HUD glyphs and gold quest markers can otherwise dominate NCC.
    b, g, r = cv2.split(frame)
    glyphs = ((np.minimum(np.minimum(b, g), r) > 210) |
              ((r > 215) & (g > 160) & (b < 140))).astype(np.uint8)
    return base_mask(radius) & (1 - cv2.dilate(glyphs, np.ones((7, 7), np.uint8))) & (1 - fog)


@dataclass(frozen=True)
class Fix:
    region: str
    x: float
    y: float
    scale: float
    score: float
    margin: float | None = 0
    provisional: bool = False  # 内置路线发布时标记，Matcher 的原始峰不带跟踪状态
    pair_only: bool = False  # 内圈复搜不能以单帧强票或时序票确认


@dataclass(frozen=True)
class PeakEvidence:
    score: float
    correlation: float | None
    rejected: bool


class Matcher:
    def __init__(self, maps, kind="gray", *, cancelled=lambda: False):
        self.kind = kind
        self._detail_lock = Lock()
        self._detail_result = local()
        self._next_detail_log = {}
        self.tracking_detail_rejections = self.detail_substitutions = 0
        self.detail_rejections = self.detail_empty_searches = 0
        self.cancelled = cancelled
        self.levels = {
            region: {d: (self._reference(data, d, bgr, kind), cov, x, y)
                     for d, (bgr, cov, x, y) in data.levels.items()}
            for region, data in maps.items()
        }

    @staticmethod
    def _reference(data, factor, bgr, kind):
        ready = getattr(data, "gray", {}) if kind == "gray" else {}      # 底图存着转好的就不再转一份占内存
        return ready[factor] if factor in ready else features(bgr, kind)

    @staticmethod
    def template(frame, scale, factor, kind, radius=113, *, clean=None):
        # Resize around the exact minimap center.
        ratio = scale / factor
        half = round(114 * ratio)
        size = 2 * half + 1
        if clean is None:
            clean = clean_mask(frame, fog_mask(frame), radius)
        if np.count_nonzero(clean) < MIN_USABLE_FRACTION * np.count_nonzero(base_mask(radius)):
            clean = np.zeros_like(clean)
        if ratio < 1:
            frame = cv2.GaussianBlur(frame, (0, 0), max(.35, .45 / ratio))
        transform = np.float32([[ratio, 0, half - CENTER[0]*ratio],
                                [0, ratio, half - CENTER[1]*ratio]])
        warped = cv2.warpAffine(frame, transform, (size, size))
        mask = cv2.warpAffine(clean, transform, (size, size), flags=cv2.INTER_NEAREST)
        return features(warped, kind), mask, half

    def peaks(self, region, factor, scale, template, around=None, count=1, distinct=44):
        image, coverage, ox, oy = self.levels[region][factor]
        target, mask, half = template
        h, w = image.shape[:2]
        left = top = 0
        if around:
            x, y, radius = around
            x, y = x / factor - ox, y / factor - oy
            pad = math.ceil(radius / factor) + half
            left, top = max(0, int(x) - pad), max(0, int(y) - pad)
            w, h = min(w, int(x) + pad + 1), min(h, int(y) + pad + 1)
        source = image[top:h, left:w]
        if min(source.shape[:2]) < target.shape[0] or not mask.any():
            return []
        score = cv2.matchTemplate(source, target, cv2.TM_CCOEFF_NORMED, mask=mask)
        cov = coverage[top:h, left:w]
        if cov.min() < 255:
            valid = cv2.matchTemplate(cov, mask, cv2.TM_CCORR)
            score[valid < 255 * int(mask.sum()) * .97] = -np.inf
        if around:
            yy, xx = np.ogrid[:score.shape[0], :score.shape[1]]
            score[(xx+left+half-x)**2 + (yy+top+half-y)**2 > (radius/factor)**2] = -np.inf
        score[~np.isfinite(score) | (score > 1.001)] = -np.inf
        hits = []
        for _ in range(count):
            _, value, _, (x, y) = cv2.minMaxLoc(score)
            if not np.isfinite(value):
                break
            hits.append(Fix(region, (x+left+ox+half)*factor,
                            (y+top+oy+half)*factor, scale, value))
            cv2.circle(score, (x, y), max(1, round(distinct/factor)), -np.inf, -1)
        return hits

    @staticmethod
    def distinct(hits, count, radius=44):
        unique = []
        for hit in sorted(hits, key=lambda fix: fix.score, reverse=True):
            if all(hit.region != old.region or math.hypot(hit.x-old.x, hit.y-old.y) > radius
                   for old in unique):
                unique.append(hit)
                if len(unique) == count:
                    break
        return unique

    @staticmethod
    def best(hits):
        distinct = Matcher.distinct(hits, 2)
        if not distinct:
            return None
        first = distinct[0]
        return replace(first, margin=first.score - distinct[1].score if len(distinct) > 1 else None)

    def detail_correlation(self, hit, template):
        corr = self._band_correlation(hit, template, 6, DETAIL_SUPPORT)
        # 高 NCC 和中等细节相关可能都来自同一片宽曲面。窄带只追加否决，
        # 不替代原评分，否则普通地形在尺度偏差 6% 时会丢掉真峰。
        if (hit.score >= .94 and corr is not None
                and DETAIL_MIN_CORRELATION <= corr < DETAIL_REFINE_BELOW):
            narrow = self._band_correlation(hit, template, 3, .98)
            if narrow is None or narrow < DETAIL_MIN_CORRELATION:
                return narrow
        return corr

    def _band_correlation(self, hit, template, width, support):
        """Compare the d2 peak on common support, including inside both blurs."""
        target, mask, half = template
        image, coverage, ox, oy = self.levels[hit.region][2]
        x, y = int(hit.x / 2) - ox - half, int(hit.y / 2) - oy - half
        window = np.s_[y:y+target.shape[0], x:x+target.shape[1]]
        # Keep the prefilter / affine interpolation halo out of both convolutions.
        valid = cv2.erode(mask & (coverage[window] != 0), np.ones((7, 7), np.uint8))
        if not valid.any():
            return None
        weights = valid.astype(np.float32)
        kernels = [(sigma, np.maximum(cv2.GaussianBlur(weights, (0, 0), sigma), 1e-6))
                   for sigma in (1, width)]

        score = valid & (kernels[-1][1] >= support)
        if cv2.countNonZero(score) < 512:
            return None
        # 线性斜坡在洞边仍有同向偏置。先在整个支撑上拟合并去除平面，
        # 否则即使很小的边缘残差也会被单位方差归一化放大。
        m = cv2.moments(weights)
        cx, cy = m["m10"]/m["m00"], m["m01"]/m["m00"]
        yy, xx = np.ogrid[:valid.shape[0], :valid.shape[1]]
        dx, dy = xx.astype(np.float32)-cx, yy.astype(np.float32)-cy
        cov = [[m["mu20"], m["mu11"]], [m["mu11"], m["mu02"]]]

        def detail(pixels):
            gray = pixels.astype(np.float32)
            gray -= cv2.mean(gray, mask=valid)[0]
            gray *= weights
            p = cv2.moments(gray)
            sx, sy = np.linalg.solve(cov, [p["m10"]-cx*p["m00"], p["m01"]-cy*p["m00"]])
            gray -= (float(sx)*dx + float(sy)*dy) * weights
            # 恰为平面或只剩整数灰阶的取整误差时没有可评分的纹理。
            tolerance = .55 if pixels.dtype == np.uint8 else 1e-4
            if cv2.norm(gray, cv2.NORM_INF) <= tolerance:
                return None
            fine, broad = (cv2.GaussianBlur(gray, (0, 0), sigma) / denominator
                           for sigma, denominator in kernels)
            band = fine - broad
            mean, std = cv2.meanStdDev(band, mask=score)
            if not std.item():
                return None
            return (band - mean.item()) / std.item()

        a, b = detail(target), detail(image[window])
        if a is None or b is None:
            return None
        return cv2.mean(a * b, mask=score)[0]

    @property
    def detail_reason(self):
        return getattr(self._detail_result, "reason", None)

    @property
    def peak_evidence(self):
        return getattr(self._detail_result, "peak", None)

    def _record_veto(self, hit, corr, *, tracking, substituted):
        with self._detail_lock:
            if substituted:
                self.detail_substitutions += 1
                return
            if tracking:
                self.tracking_detail_rejections += 1
                count = self.tracking_detail_rejections
            else:
                self.detail_rejections += 1
                self.detail_empty_searches += 1  # 兼容旧诊断字段
                count = self.detail_rejections
            now = monotonic()
            if now < self._next_detail_log.get(tracking, 0):
                return
            self._next_detail_log[tracking] = now + 10
            logging.info("%s地形细节否决 %s 累计=%d NCC=%.3f 相关性=%s",
                         "跟踪" if tracking else "全局", hit.region, count, hit.score,
                         "无" if corr is None else f"{corr:.3f}")

    def _rank(self, candidates, *, unique=True, refine=None, tracking=False):
        """首个通过细节的峰胜出。分差始终相对原始异峰，否决不能放大优势。"""
        ranked = sorted(candidates, key=lambda pair: pair[0].score, reverse=True)
        self._detail_result.peak = None
        if not ranked:
            self._detail_result.reason = "no-peaks"
            return None
        raw, _ = ranked[0]
        winner = None
        for hit, template in ranked:
            value = self.detail_correlation(hit, template) if self.kind == "gray" else 1.
            if hit is raw:
                corr = value
            if value is not None and value >= DETAIL_MIN_CORRELATION:
                winner = hit
                break
            if not unique:  # local 没有分差保护，首峰失败即关闭。
                break
        self._detail_result.peak = PeakEvidence(raw.score, corr, winner is not raw)
        if winner is not raw:
            self._record_veto(raw, corr, tracking=tracking, substituted=winner is not None)
        if winner is None:
            self._detail_result.reason = "detail-rejected"
            return None
        if (refine and winner is raw and raw.score >= TRACK_SCORE and corr < DETAIL_REFINE_BELOW):
            for hit, template in refine():
                if (hit.score <= winner.score or hit.region != raw.region
                        or math.hypot(hit.x-raw.x, hit.y-raw.y) > 10):
                    continue
                value = self.detail_correlation(hit, template)
                if value is not None and value >= DETAIL_REFINE_BELOW:
                    winner = hit
        reason = ("primary" if winner is raw else
                  "scale-refined" if winner.score > raw.score else "runner-up")
        if unique:
            runner = next((other for other, _ in ranked if other.region != winner.region
                           or math.hypot(other.x-winner.x, other.y-winner.y) > 44), None)
            if tracking and reason == "runner-up":
                # 宽场 203 内外圈甚至完全同位，内圈细节仅 .467。
                # 只有高细节同位复核才可沿用原始分差，不能跳过被否的异峰。
                if (winner.region == raw.region and math.hypot(winner.x-raw.x, winner.y-raw.y) <= 4
                        and value >= DETAIL_TRACK_CORRELATION):
                    winner = replace(winner, margin=self.best([h for h, _ in ranked]).margin)
                else:
                    winner = replace(winner, margin=winner.score-raw.score)
            else:
                winner = replace(winner, margin=winner.score-runner.score if runner else None)
            if reason == "scale-refined" and strong(winner):
                # 重获允许在跟踪半径外单帧锁定。邻尺度不能把原来的弱峰升级成强峰。
                original = self.best([hit for hit, _ in ranked])
                if not strong(original):
                    winner, reason = original, "primary"
        self._detail_result.reason = reason
        return winner

    def _rim_conflict(self, hit, template):
        """高相关只集中在内侧，且画面外缘突变并与底图矛盾时，否决整张全局票。"""
        target, mask, half = template
        image, coverage, ox, oy = self.levels[hit.region][2]
        x, y = int(hit.x / 2) - ox - half, int(hit.y / 2) - oy - half
        window = np.s_[y:y+target.shape[0], x:x+target.shape[1]]
        valid = (mask != 0) & (coverage[window] != 0)
        yy, xx = np.ogrid[-half:half+1, -half:half+1]
        radius2 = (xx*xx + yy*yy) * (2 / hit.scale)**2
        # 按小地图原尺度分区，隔开插值和模糊过渡带。缺支撑不据此判矛盾。
        inside = valid & (radius2 < 100**2)
        rim = valid & (radius2 > 107**2)
        if min(np.count_nonzero(inside), np.count_nonzero(rim)) < 512:
            return False
        center, edge = target[inside], target[rim]
        if edge.std() < 1.5 * center.std():
            return False

        def correlation(a, b):
            a, b = a - a.mean(), b - b.mean()
            norm = math.sqrt((a*a).sum() * (b*b).sum())
            return (a*b).sum() / norm if norm else None

        reference = image[window]
        outer = correlation(edge, reference[rim])
        if outer is None or outer >= .30:
            return False
        inner = correlation(center, reference[inside])
        # 内侧几乎重合时外缘干扰也会造成巨大落差，交回原判据，不给加分。
        return inner is not None and .75 <= inner < .95 and inner - outer >= .50

    def _refined_best(self, refined, templates):
        return self._rank((hit, templates[hit.scale]) for hit in refined)

    def global_search(self, frame, scales, region=None, refine_scale=False, *, clean=None):
        self._detail_result.reason = "cancelled"
        frame = normalized(frame)
        if clean is None:
            clean = clean_mask(frame, fog_mask(frame))
        regions = [region] if region in self.levels else list(self.levels) if not region else []
        result = self._global_peaks(frame, scales, regions, refine_scale, clean)
        if result is None:
            return None
        refined, templates = result
        vote = self._refined_best(refined, templates)
        # 在原始排序后检查，不能剔除竞争峰造出更大的分差，也不能转入内圈复搜。
        if (self.kind == "gray" and (eligible(vote) or temporal_peak(vote))
                # 外缘噪声也会遮住真点。仅在另有达到跟踪分数的异峰时判为歧义。
                and vote.margin is not None and vote.score - vote.margin >= TRACK_SCORE
                and self._rim_conflict(vote, templates[vote.scale])):
            self._detail_result.reason = "rim-conflict"
            return None
        # 外缘干扰会使正确首峰与低细节异峰近乎同分。仅给有限区的常规搜索
        # 再做一次全区比较，不能借内圈绕过原图的否决、递补或孪生歧义。
        if (not region or self.kind != "gray" or scales != SCALES or refine_scale
                or self.detail_reason != "primary" or not vote or vote.score < TRACK_SCORE
                or vote.margin is None or not 0 < vote.margin < GLOBAL_MARGIN or temporal_peak(vote)):
            return vote
        for other in refined:
            if (vote.score - other.score < GLOBAL_MARGIN
                    and math.hypot(other.x-vote.x, other.y-vote.y) > 44):
                corr = self.detail_correlation(other, templates[other.scale])
                if corr is None or corr >= DETAIL_MIN_CORRELATION:
                    return vote
        if not INNER_RESEARCH:
            return vote
        # 限区内的假孪生也能反复配对。其他已加载区域只参与内圈竞争，不能改写选区。
        from .mapdata import REGIONS
        if not REGIONS.keys() <= self.levels.keys():
            return vote
        inner = self._global_peaks(frame, scales, list(self.levels), False, clean & base_mask(105))
        if inner is None:
            self._detail_result.reason = "cancelled"
            return None
        hits, templates = inner
        best = self.best(hits)
        if (strong(best) and best.region == region and best.scale == vote.scale
                and math.hypot(best.x-vote.x, best.y-vote.y) <= 4):
            corr = self.detail_correlation(best, templates[best.scale])
            if corr is not None and corr >= DETAIL_MIN_CORRELATION:
                self._detail_result.reason = "inner-pair"
                self._detail_result.peak = PeakEvidence(best.score, corr, False)
                return replace(best, pair_only=True)
        return vote

    def _global_peaks(self, frame, scales, regions, refine_scale, clean):
        hits = []
        for scale in scales:
            template = self.template(frame, scale, 8, self.kind, clean=clean)
            for name in regions:
                if self.cancelled():
                    return None
                hits.extend(self.peaks(name, 8, scale, template, count=3))
        refined = []
        templates = {}
        for hit in self.distinct(hits, 6):
            ratios = (.94, 1, 1.06) if refine_scale else (1,)
            for ratio in ratios:
                if self.cancelled():
                    return None
                scale = hit.scale * ratio
                if scale not in templates:
                    templates[scale] = self.template(frame, scale, 2, self.kind, clean=clean)
                tpl = templates[scale]
                refined.extend(self.peaks(hit.region, 2, scale, tpl, (hit.x, hit.y, 24)))
        return refined, templates

    def _local_peak(self, frame, clean, last, radius, count):
        around = last.x, last.y, radius
        template = self.template(frame, last.scale, 2, self.kind, clean=clean)
        hits = self.peaks(last.region, 2, last.scale, template, around, count=count)
        candidates = [(hit, template) for hit in hits]
        if count == 1 and hits and hits[0].score < TRACK_SCORE:
            interior = self.template(frame, last.scale, 2, self.kind, 95, clean=clean & base_mask(95))
            retry = self.peaks(last.region, 2, last.scale, interior,
                               (last.x, last.y, min(radius, 28)), count=1)
            candidates.extend((hit, interior) for hit in retry if hit.score >= .55)

        def refine():
            for ratio in RELOCK_SCALE_RATIOS[1:]:
                scale = last.scale * ratio
                if WIDE_SCALES[0] <= scale <= WIDE_SCALES[-1]:
                    tpl = self.template(frame, scale, 2, self.kind, clean=clean)
                    for hit in self.peaks(last.region, 2, scale, tpl, around, count=1):
                        yield hit, tpl

        return self._rank(candidates, unique=count > 1, refine=refine, tracking=True)

    def detail_unique(self, frame, previous, radius, hit, *, clean):
        # 5–8 Hz 时门内可能连两个相距 44 的峰都放不下。保留同一峰的
        # 10 像素精化范围，扩圈仅用来否决，绝不递补或用内圈加分。
        if self.kind != "gray":
            return False
        tpl = self.template(frame, previous.scale, 2, self.kind, clean=clean)
        peaks = self.peaks(previous.region, 2, previous.scale, tpl,
                           (previous.x, previous.y, max(RELOCK_BASE_RADIUS, radius)),
                           count=2, distinct=10)
        return (len(peaks) == 2 and (peaks[0].x, peaks[0].y) == (hit.x, hit.y)
                and peaks[0].score - peaks[1].score >= DETAIL_TRACK_MARGIN)

    def landing_peak(self, frame, origin, *, clean):
        """传送特有的局部首峰。原始异峰分差先过线，不用递补或内圈补分。"""
        if self.kind != "gray" or origin.region not in self.levels:
            return None
        tpl = self.template(frame, origin.scale, 2, self.kind, clean=clean)
        around = origin.x, origin.y, LANDING_RADIUS
        hits = self.peaks(origin.region, 2, origin.scale, tpl, around, count=2)
        hit = self._rank(((peak, tpl) for peak in hits), tracking=True)
        if (not hit or self.detail_reason != "primary" or hit.score < WEAK_TRACK_SCORE
                or hit.margin is None or hit.margin < LANDING_MARGIN
                or math.hypot(hit.x-origin.x, hit.y-origin.y) > LANDING_RADIUS - 10):
            return None
        # 不把圆外强峰被截断后的边缘当落点。外圈只可否决，不可贡献候选或分差。
        guard = self.peaks(origin.region, 2, origin.scale, tpl,
                           (origin.x, origin.y, LANDING_RADIUS + 44), count=2)
        if any(math.hypot(other.x-origin.x, other.y-origin.y) > LANDING_RADIUS
               and other.score >= hit.score - .03 for other in guard):
            return None
        if hit.score >= TRACK_SCORE and self.peak_evidence.correlation < DETAIL_REFINE_BELOW:
            refined = self.reacquire(frame, origin, LANDING_RADIUS, clean=clean)
            if (not refined or self.detail_reason == "runner-up"
                    or math.hypot(refined.x-origin.x, refined.y-origin.y) > LANDING_RADIUS - 10):
                return None
            hit = replace(refined, margin=hit.margin)
        return hit

    def landing_spot(self, frame, spot, *, clean):
        """人是不是就站在登记的落点上：返回（落点上的峰或 None，没认的原因）。只搜一次，约 8 毫秒。
        同一画面配错的落点时灰度分照样能到 .6，地形细节最高只有 .33，所以主要看细节。"""
        if self.kind != "gray" or spot.region not in self.levels:
            return None, "没有底图"
        tpl = self.template(frame, spot.scale, 2, self.kind, clean=clean)
        hits = self.peaks(spot.region, 2, spot.scale, tpl, (spot.x, spot.y, SPOT_AROUND), count=2)
        hit = self._rank(((peak, tpl) for peak in hits), tracking=True)
        if not hit or self.detail_reason != "primary" or self.peak_evidence.correlation < SPOT_DETAIL:
            return None, "地形细节对不上"
        if math.hypot(hit.x-spot.x, hit.y-spot.y) > SPOT_RADIUS:
            return None, "不在登记的落点上"
        if hit.score < WEAK_TRACK_SCORE:
            return None, "分数不足"
        if hit.margin is None or hit.margin < CONTINUITY_MARGIN:
            return None, "附近有相似的地方"
        return hit, None

    def still_there(self, frame, before, scale, *, clean):
        """画面还像传送前的位置，就当人没走成。那张图没加载、没法比时也按没走成算。"""
        if before.region not in self.levels:
            return True
        tpl = self.template(frame, scale, 2, self.kind, clean=clean)
        hits = self.peaks(before.region, 2, scale, tpl, (before.x, before.y, 44), count=1)
        if not hits or hits[0].score < DETAIL_TRACK_SCORE:  # 弱纹理站着不动也有 .30，低于这条就不用比细节
            return False
        corr = self.detail_correlation(hits[0], tpl)
        return corr is not None and corr >= DETAIL_MIN_CORRELATION

    def reacquire(self, frame, last, radius, *, clean=None):
        return self._local_peak(normalized(frame), clean, last, radius, 3)

    def continuity(self, frame, last, radius, ratios=(1,), *, clean=None):
        frame = normalized(frame)
        if clean is None:
            clean = clean_mask(frame, fog_mask(frame))
        masks = (clean, clean & base_mask(CONTINUITY_TEMPLATE_RADII[1]))
        around = last.x, last.y, radius
        candidates = []
        for ratio in ratios:
            scale = last.scale * ratio
            for template_radius, mask in zip(CONTINUITY_TEMPLATE_RADII, masks):
                tpl = self.template(frame, scale, 2, self.kind, template_radius, clean=mask)
                peaks = self.peaks(last.region, 2, scale, tpl, around, count=3)
                candidates.extend((peak, tpl) for peak in peaks)
        return self._rank(candidates, tracking=True)

    def local(self, frame, last, radius, *, clean=None):
        frame = normalized(frame)
        if clean is None:
            clean = clean_mask(frame, fog_mask(frame))
        return self._local_peak(frame, clean, last, radius, 1)



SCALES = (1.70, 1.74, 1.78)
GLOBAL_SCORE = .52
GLOBAL_MARGIN = .055
STRONG_SCORE = .62
STRONG_MARGIN = .1
TRACK_SCORE = .47
WEAK_TRACK_SCORE = .40
DETAIL_TRACK_SCORE = .25
DETAIL_TRACK_CORRELATION = .85
DETAIL_TRACK_MARGIN = .04
DETAIL_TRACK_SECONDS = 8.
RELOCK_SCORE = .42
CONTINUITY_MARGIN = .08
CONTINUITY_TEMPLATE_RADII = (113, 95)
RELOCK_SCALE_RATIOS = (1, .96, 1.04)
RELOCK_INTERVAL = .5
RELOCK_MAX_GAP = 1.25
RELOCK_SAMPLES = 3
RELOCK_MAX_AGE = 60
PROVISIONAL_OVERRIDE_SLACK = 60  # 临时定位被远处弱结果覆盖前允许的额外距离（z7 像素）
RELOCK_BASE_RADIUS = 90
RELOCK_MAX_RADIUS = 700
RELOCK_MULTI_SCALE_RADIUS = 300
MAX_SPEED = 70  # z7 像素/秒
SEARCH_INTERVAL = 1.0
TEMPORAL_SCORE = .58
TEMPORAL_MARGIN = .02
TEMPORAL_SAMPLES = 3
TEMPORAL_SPAN = 2.0
TEMPORAL_MOTION_PAD = 30
TRACK_HOLD = 1.0
LANDING_RADIUS = 150  # 与路线等待落点的邻域一致，单位为区域地图像素
LANDING_MARGIN = .055
LANDING_WINDOW = 8.
LANDING_MIN_GAP = .6
LANDING_MAX_GAP = 1.25
# 站着不动也能认的落点。实测 30 次传送，人都落在登记点 4.4 像素以内。
SPOT_RADIUS = 12
SPOT_AROUND = 120  # 和这么大一圈里的别处比分差，每拍约 8 毫秒
SPOT_DETAIL = .50  # 4.9 万次错配最高 .33，认得慢的那几个站实机 .62–.96
SPOT_SAMPLES = 3
SPOT_SPAN = .4
SPOT_WINDOW = 12.  # 到这时跑图任务自己会重启定位
WIDE_SCALES = (1.50, 1.56, 1.62, 1.68, 1.74, 1.80, 1.86, 1.92, 1.98, 2.00)


def eligible(fix):
    return bool(fix and fix.score >= GLOBAL_SCORE
                and fix.margin is not None and fix.margin >= GLOBAL_MARGIN)


def strong(fix):
    return bool(fix and not fix.pair_only and fix.score >= STRONG_SCORE
                and fix.margin is not None and fix.margin >= STRONG_MARGIN)


def temporal_peak(fix):
    return bool(fix and not fix.pair_only and fix.score >= TEMPORAL_SCORE
                and fix.margin is not None and fix.margin >= TEMPORAL_MARGIN)


def locally_unique(fix, score):
    return (isinstance(fix, Fix) and fix.score >= score
            and fix.margin is not None and fix.margin >= CONTINUITY_MARGIN)


@lru_cache(maxsize=1)
def ring_coordinates():
    angle = np.linspace(0, 2*np.pi, 240, endpoint=False)
    return [(np.float32([CENTER[0]+r*np.cos(angle)]),
             np.float32([CENTER[1]+r*np.sin(angle)]))
            for r in (RADIUS-4, RADIUS-1, RADIUS, RADIUS+3)]


def visibility_quadrants(frame):
    gray = cv2.cvtColor(normalized(frame), cv2.COLOR_BGR2GRAY).astype(np.float32)
    outer_left, ridge_left, ridge_right, outer_right = (
        cv2.remap(gray, x, y, cv2.INTER_LINEAR) for x, y in ring_coordinates())
    ridge = np.maximum(ridge_left, ridge_right) - (outer_left+outer_right)*.5
    # A ring must span multiple quadrants, even when a HUD element interrupts it.
    quadrants = (ridge.reshape(4, -1) > 3).mean(axis=1)
    return tuple(map(float, quadrants))


def minimap_visible(frame):
    return sum(value >= .35 for value in visibility_quadrants(frame)) >= 3


def landing_motion(first, second, first_clean, second_clean, dx, dy):
    """地形应逆着峰位移平移。比较共同有效区内对齐前后的带通纹理，排除静帧和局部动画。"""
    shift = np.float32([[1, 0, -dx], [0, 1, -dy]])
    kernel = np.ones((15, 15), np.uint8)
    clean = cv2.erode(first_clean, kernel)
    valid = clean & cv2.erode(second_clean, kernel) & cv2.warpAffine(
        clean, shift, FRAME_SIZE, flags=cv2.INTER_NEAREST)

    def band(frame):
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
        return cv2.GaussianBlur(gray, (0, 0), 1) - cv2.GaussianBlur(gray, (0, 0), 3)

    old, new = band(first), band(second)
    moved = cv2.warpAffine(old, shift, FRAME_SIZE)
    votes = 0
    for area in (np.s_[:145, :153], np.s_[:145, 153:], np.s_[145:, :153], np.s_[145:, 153:]):
        mask = valid[area] != 0
        if np.count_nonzero(mask) < 512:
            continue
        a, b, c = (img[area][mask] for img in (old, moved, new))
        if min(a.std(), b.std(), c.std()) < .5:
            continue
        static, aligned = np.corrcoef((a, b, c))[2, :2]
        if aligned >= .65 and aligned >= static + .08:
            votes += 1
    return votes >= 3


class Tracker:
    """The caller supplies sample time and may run global matching separately."""
    def __init__(self, matcher, region=None):
        self.matcher = matcher
        self.region = region
        self.landing_prior = self.landing_vote = None
        self.landing_before = self.first_place = None
        self.landing_misses = {}
        self.last_fix = None
        self.last_fix_time = None
        self.confirmed_fix = self.confirmed_fix_time = None
        self.matchable = False
        self.prepared_frame = self.prepared_clean = None
        # Provisional fixes keep global search active until it confirms a fix.
        self.provisional = False
        self.visible = None
        self.fogged = False
        self.last_search_s = self.candidate_search_s = 0
        self.search_outcome = None
        self.detail_recheck = False
        self._relock_counts = {}
        self._relock_report_at = -math.inf
        self._relock_fingerprint = None
        self._reset_diagnostics()
        self.lose()

    def set_landing_prior(self, x, y, issued_at, before=None):
        """只供刚传送的限区 Tracker 使用，issued_at 与 step 共用采集时钟。
        给了 before（传送前最后认准的 Fix）就表示 (x, y) 是登记的准确落点，站着不动也能认；没给照旧要动一下。"""
        if (not self.region or self.anchor or self.confirmed_fix or self.landing_prior
                or not all(math.isfinite(v) for v in (x, y, issued_at))
                or not (0 <= x < 8192 and 0 <= y < 8192)):
            return False
        self.landing_vote = None
        self.landing_prior = Fix(self.region, x, y, 1.74, 0.), issued_at
        self.landing_before, self.landing_misses = before, {}
        return True

    def _landing_step(self, frame, now):
        origin, issued = self.landing_prior
        window = SPOT_WINDOW if self.landing_before else LANDING_WINDOW
        if not 0 <= now - issued <= window or self.region != origin.region:
            self._report_spot("到时间仍没认出")
            self.landing_prior = self.landing_vote = None
            return None
        previous, self.landing_vote = self.landing_vote, None
        if not self.matchable or self.prepared_clean is None:
            return None
        if self.landing_before:
            return self._landing_still(frame, now, previous)
        hit = self.matcher.landing_peak(frame, origin, clean=self.prepared_clean)
        self._note_peak(hit, check=True)
        if hit is None:
            return None
        if previous:
            last, stamp, image, clean = previous
            dt = now - stamp
            dx, dy = hit.x - last.x, hit.y - last.y
            distance = math.hypot(dx, dy)
            if dt <= 0:
                return None
            if dt <= LANDING_MAX_GAP and distance <= 8:
                # 5 Hz 下不能逐拍替换首票，否则永远凑不够 0.6 秒。
                if dt + 1e-9 < LANDING_MIN_GAP or distance < 4:
                    self.landing_vote = previous
                    return None
                if landing_motion(image, frame, clean, self.prepared_clean, dx / hit.scale, dy / hit.scale):
                    for evidence in (self.candidate, self.temporal):
                        if evidence and self._landing_conflict(hit, now, *evidence[:2]):
                            self.landing_prior = None
                            return None
                    self.provisional = True
                    hit = replace(hit, provisional=True)
                    self.lock(hit, now, landing_until=issued + LANDING_WINDOW)
                    logging.getLogger("ok.apmap").info("先验重定位锁定为临时，等待全局或正常跟踪确认")
                    return hit
        self.landing_vote = hit, now, frame.copy(), self.prepared_clean.copy()
        return None

    def _landing_still(self, frame, now, previous):
        """人站在登记的落点上：连续几拍都对得上才算数。
        画面不动时多看几拍不算新证据，只防过场和闪动；不认错靠位置、细节、旧位置三样同时对上。"""
        first, latest, since, last, count = previous or (None, None, now, -math.inf, 0)
        if now <= last:  # 同一拍重复送来，不重复计数
            self.landing_vote = previous
            return None
        if now - last > LANDING_MAX_GAP:  # 断档太久，从头数
            first, count = None, 0
        if count >= SPOT_SAMPLES and last - since + 1e-9 >= SPOT_SPAN:
            return self._landing_settle(frame, now, latest)
        # 比例随分辨率差几个百分点，差 2% 细节就掉约 .1：先用传送前跟踪着的，不对再轮着试。
        scales = tuple(dict.fromkeys((self.landing_before.scale, *SCALES)))
        scale = first.scale if first else scales[sum(self.landing_misses.values()) % len(scales)]
        spot = replace(self.landing_prior[0], scale=scale)
        hit, reason = self.matcher.landing_spot(frame, spot, clean=self.prepared_clean)
        self._note_peak(hit, check=True)
        if not hit:
            self.landing_misses[reason] = self.landing_misses.get(reason, 0) + 1
            return None
        if not first or math.hypot(hit.x-first.x, hit.y-first.y) > 4:
            first, since, count = hit, now, 0
        self.landing_vote = first, hit, since, now, count + 1
        return None

    def _landing_settle(self, frame, now, hit):
        """票够了。单独用一拍查旧位置，免得一拍搜两次；不像旧位置、全图搜索也没说在别处，才锁成临时。"""
        spot, issued = self.landing_prior
        before = self.landing_before
        # 旧位置就在落点附近时，投票时的首峰和分差已经比过了。
        away = before.region != spot.region or math.hypot(before.x-spot.x, before.y-spot.y) > SPOT_AROUND
        if away and self.matcher.still_there(frame, before, hit.scale, clean=self.prepared_clean):
            self.landing_misses["还像传送前的位置"] = self.landing_misses.get("还像传送前的位置", 0) + 1
            return None
        for evidence in (self.candidate, self.temporal):
            if evidence and self._landing_conflict(hit, now, *evidence[:2]):
                self._report_spot("全图搜索更像别处，放弃")
                self.landing_prior = None
                return None
        self.provisional = True
        hit = replace(hit, provisional=True)
        self.lock(hit, now, landing_until=issued + SPOT_WINDOW)
        self._report_spot(f"请求后 {now - issued:.1f} 秒锁定为临时，等跟踪或全图搜索确认")
        return hit

    def _report_spot(self, outcome):
        # 第一次实机靠这行看哪一关没过。不写坐标。
        if self.landing_before:
            misses = " ".join(f"{k}={v}" for k, v in self.landing_misses.items())
            logging.getLogger("ok.apmap").info("登记落点：%s %s", outcome, misses)

    def _first_place_here(self, hit):
        """全图第一名就在登记的落点上。分差小只说明别处也像，位置又对上就不是巧合。"""
        first = self.first_place
        return bool(first and not first.pair_only and first.region == hit.region
                    and math.hypot(first.x-hit.x, first.y-hit.y) <= SPOT_RADIUS)

    @staticmethod
    def _landing_conflict(held, when, other, captured):
        return (held.region != other.region or math.hypot(held.x-other.x, held.y-other.y)
                > 10 + MAX_SPEED * abs(when - captured))

    def _reset_diagnostics(self):
        self.fog_ratio = self.usable_ratio = None
        self.local_peak = self.check_peak = None
        self.verify_reason = self.continuity_probe = None
        self.loss_reason = None

    def _note_peak(self, hit, *, check=False):
        # 后续连续性搜索、全局票复核都会覆盖同线程的首峰，先保留当拍证据。
        peak = getattr(self.matcher, "peak_evidence", None)
        if not isinstance(peak, PeakEvidence):
            peak = PeakEvidence(hit.score, None, False) if isinstance(hit, Fix) else None
        if check:
            self.check_peak = peak
        else:
            self.local_peak = peak

    def lose(self, *, preserve_global=True):
        self.landing_until = None
        self.landing_clear = 0
        self.detail_recovery = None
        self.continuous = False
        self.recent_detail = -math.inf
        self.interrupted_anchor = None
        if not (preserve_global and self.provisional):
            self.candidate = self.temporal = None
            self.next_global = -math.inf
            self.global_interval = SEARCH_INTERVAL
            self.try_last_region = True
        elif self.candidate or self.temporal:
            self.try_last_region = False
        if self.provisional:
            self.last_fix, self.last_fix_time = self.confirmed_fix, self.confirmed_fix_time
        self.provisional = False
        self.anchor = self.local_candidate = None
        self._relock_fingerprint = None
        self.relock_scale_index = 0
        self.next_local = self.next_continuity = self.next_weak_check = -math.inf
        self.weak_verified = False
        self.lost_since = None

    @property
    def search_region(self):
        if self.region is None and not self.provisional and self.try_last_region and self.last_fix:
            return self.last_fix.region
        return self.region

    def lock(self, fix, now, *, landing_until=None):
        self.landing_until = landing_until
        self.landing_prior = self.landing_vote = None
        self.last_fix = fix
        self.last_fix_time = now
        if self._relock_counts:
            self._report_relock(now, "获锁")
        self._relock_fingerprint = None
        self.anchor = fix, now
        if not self.provisional:
            self.confirmed_fix, self.confirmed_fix_time = fix, now
            self.detail_recheck = False
            self.continuous = True
            self.recent_detail = -math.inf
            self.detail_recovery = None

    @property
    def pair_age(self):
        return min(8, max(2, 2 * self.global_interval
                          + 2 * max(self.last_search_s, self.candidate_search_s)))

    @property
    def freshness(self):
        return min(10, max(5, 2 * self.global_interval + 2 * self.last_search_s))

    def verify_search(self, vote, frame, now, captured, region):
        # 已确认的锚（含细节保持）也可能遇到迟到的异步结果。
        if self.anchor and not self.provisional:
            return None
        self.first_place = vote  # 弱票也留着，落点转正时只看它是不是同一处
        verified = None
        if eligible(vote) or temporal_peak(vote):
            radius = 10 + MAX_SPEED * (now - captured)
            if self.prepared_clean is not None and frame is self.prepared_frame:
                hit = self.matcher.local(frame, vote, radius, clean=self.prepared_clean)
            else:
                hit = self.matcher.local(frame, vote, radius)
            self._note_peak(hit, check=True)
            if (hit and hit.score >= TRACK_SCORE
                    and math.hypot(hit.x - vote.x, hit.y - vote.y) <= radius
                    and self._recheck_detail(frame, hit)):
                verified = vote
                # 异步搜索在当前帧复核的位置比旧票更能排除近距离矛盾。
                conflict = self._landing_conflict(*self.anchor, hit, now) if self.anchor else False
                if conflict and not vote.pair_only and (
                        self.landing_until is not None or self.detail_recovery is not None):
                    self.lose()
        if self.finish_search(verified, captured, region, completed=now if now > captured else None):
            self.lock(hit, now)
            return hit
        if (eligible(vote) or temporal_peak(vote)) and verified is None:
            self.search_outcome = "verify-failed"
            if not hit:
                self.verify_reason = "细节否决" if self.check_peak and self.check_peak.rejected else "无峰"
            elif not hit.score >= TRACK_SCORE:
                self.verify_reason = "分数不足"
            elif not math.hypot(hit.x - vote.x, hit.y - vote.y) <= radius:
                self.verify_reason = "位移超限"
            else:
                self.verify_reason = "细节唯一性未通过（疑似近似双峰或缺少对照峰）"
        return None

    def finish_search(self, vote, captured, region, *, completed=None):
        now = captured if completed is None else completed
        verifying = (self.candidate is not None
                     and captured - self.candidate[1] <= self.pair_age)
        # The automatic last-region probe cannot establish a global top-1.
        fix = self.offer_global(vote, captured, temporal_scope=region == self.region)
        if (self.temporal and not self.candidate) or self.search_outcome == "temporal":
            self.global_interval = SEARCH_INTERVAL
            self.next_global = max(now, captured + SEARCH_INTERVAL)
            return fix
        if (not self.anchor or self.provisional) and (not self.candidate or verifying):
            if self.region is None and region is not None:
                self.try_last_region = False
            else:
                self.global_interval = min(4, 2 * self.global_interval)
                self.next_global = now + self.global_interval
        elif completed is not None and self.candidate:
            self.next_global = now
        return fix

    def temporal_agreement(self, fix, captured, allowed):
        previous, self.temporal = self.temporal, None
        if not allowed or not temporal_peak(fix):
            return False
        first, count = captured, 1
        if previous:
            old, old_time, start, samples = previous
            dt = captured - old_time
            if (old.region == fix.region and 0 < dt <= self.pair_age
                    and math.hypot(fix.x-old.x, fix.y-old.y) <= MAX_SPEED*dt+TEMPORAL_MOTION_PAD):
                first, count = start, samples + 1
        self.temporal = fix, captured, first, count
        return count >= TEMPORAL_SAMPLES and captured - first >= TEMPORAL_SPAN

    def offer_global(self, fix, captured, *, temporal_scope=True):
        if self.anchor and not self.provisional:
            return None
        if (fix and not fix.pair_only and (self.landing_until is not None or self.detail_recovery is not None)
                and (eligible(fix) or temporal_peak(fix))
                and self._landing_conflict(*self.anchor, fix, captured)):
            # 撤下先验，独立全局票仍按原强度、配对和时序规则裁决。
            self.lose()
        previous = self.candidate
        self.candidate = None
        self.search_outcome = "weak"
        temporal = self.temporal_agreement(fix, captured, temporal_scope)
        if not eligible(fix) and not temporal:
            return None
        consistent = False
        if previous:
            old, old_time = previous
            dt = captured - old_time
            consistent = (old.region == fix.region and 0 < dt <= self.pair_age
                          and math.hypot(fix.x-old.x, fix.y-old.y) <= MAX_SPEED*dt+20)
            if consistent and (old.pair_only or fix.pair_only):
                # 内圈可留作候选，但含内圈的配对不能接管临时锚（即使同位）。
                # 冻结帧即使采集时间递增，也不能用同一内圈峰重复确认。
                duplicate = (old.x == fix.x and old.y == fix.y
                             and abs(old.score - fix.score) <= 1e-6
                             and abs(old.margin - fix.margin) <= 1e-6)
                consistent = (not self.anchor and not duplicate and old.scale == fix.scale
                              and math.hypot(fix.x-old.x, fix.y-old.y) <= 10)
        if self.anchor and not strong(fix):
            # 临时定位仍在被本地跟踪：远处的弱结果（哪怕配对/连续第一）不能抢走它。
            # 真传送时本地跟踪会先失败，锚点丢掉后再按正常规则配对。
            held, held_time = self.anchor
            if (held.region != fix.region or math.hypot(fix.x-held.x, fix.y-held.y)
                    > 10 + MAX_SPEED*max(0, captured-held_time) + PROVISIONAL_OVERRIDE_SLACK):
                self.candidate = fix, captured
                self.candidate_search_s = self.last_search_s
                return None
        if strong(fix) or consistent or temporal:
            self.search_outcome = "accepted" if strong(fix) else "paired" if consistent else "temporal"
            self.temporal = None
            self.provisional = not (strong(fix) or consistent)
            self.local_candidate = None
            self.lock(fix, captured)
            return fix
        self.candidate = fix, captured
        self.candidate_search_s = self.last_search_s
        return None

    def search_due(self, now):
        if now >= self.next_global:
            self.next_global = now + SEARCH_INTERVAL
            return True
        return False

    def _note_continuity(self, hit):
        peak = self.check_peak
        if hit is None and peak is not None:
            self.continuity_probe = (peak.score, None, peak.correlation, "首峰未采用")
        else:
            same = peak and hit and not peak.rejected and peak.score == hit.score
            self.continuity_probe = (getattr(hit, "score", None), getattr(hit, "margin", None),
                                     peak.correlation if same else None, "候选" if hit else "无峰")

    def _report_relock(self, now, stage):
        # 汇总仅限当前跟踪器。不上报位置、帧号、校验值或图像。
        if not self._relock_counts:
            return
        try:
            summary = " ".join(f"{k}={v}" for k, v in self._relock_counts.items())
            logging.getLogger("ok.apmap").info("续接统计 %s %s", stage, summary)
        except Exception:
            pass  # 诊断不得打断定位。
        self._relock_counts.clear()
        self._relock_report_at = now + 5.

    def _note_relock(self, reason):
        counts = self._relock_counts
        counts[reason] = counts.get(reason, 0) + 1

    def try_continuity_relock(self, frame, now, **prepared):
        origin = self.confirmed_fix
        if origin is None or self.candidate:
            if self.local_candidate:
                self._note_relock("全局票打断" if self.candidate else "锚点已失")
            self.local_candidate = None
            return None
        age = now - self.confirmed_fix_time
        if not 0 < age <= RELOCK_MAX_AGE or now < self.next_continuity:
            return None
        self.next_continuity = now + RELOCK_INTERVAL
        reach = 10 + MAX_SPEED * age
        radius = min(RELOCK_MAX_RADIUS, RELOCK_BASE_RADIUS + MAX_SPEED * age)
        previous = self.local_candidate
        if now >= self._relock_report_at:
            self._report_relock(now, "搜索中")
            self._relock_report_at = now + 5.
        # 只比较相邻续接采样；静止画面可能完全相同，绝不据此写坐标或拒绝重获。
        fingerprint = None
        if isinstance(frame, np.ndarray) and frame.dtype == np.uint8 and frame.ndim in (2, 3):
            fingerprint = (frame.shape, crc32(np.ascontiguousarray(frame)))
        if fingerprint is not None and fingerprint == self._relock_fingerprint:
            self._note_relock("相邻画面相同")
        self._relock_fingerprint = fingerprint
        ratios = RELOCK_SCALE_RATIOS
        if radius > RELOCK_MULTI_SCALE_RADIUS:
            # Spread large-window scale probes across samples. While a candidate
            # is viable, keep testing its scale on subsequent samples.
            if previous:
                ratios = (previous[0].scale / origin.scale,)
            else:
                ratios = (ratios[self.relock_scale_index],)
                self.relock_scale_index = (self.relock_scale_index + 1) % len(RELOCK_SCALE_RATIOS)
        hit = self.matcher.continuity(frame, origin, radius, ratios, **prepared)
        self._note_peak(hit, check=True)
        self._note_continuity(hit)
        # 只作路线延后重启的证据。无锚点仍需通过原来的重获门槛。
        peak = self.check_peak
        if (hit and peak and not peak.rejected and peak.score >= DETAIL_TRACK_SCORE
                and peak.correlation is not None and peak.correlation >= DETAIL_TRACK_CORRELATION
                and math.hypot(hit.x-origin.x, hit.y-origin.y) <= reach):
            self.recent_detail = now
        self.local_candidate = None
        if not locally_unique(hit, RELOCK_SCORE):
            self._note_relock("无可用峰" if not isinstance(hit, Fix) else
                              "分数不足" if hit.score < RELOCK_SCORE else "分差不足")
            return None
        if math.hypot(hit.x - origin.x, hit.y - origin.y) > reach:
            self._note_relock("超出锚点范围")
            return None
        samples = 1
        if previous:
            old, captured, count = previous
            dt = now - captured
            if (0 < dt <= RELOCK_MAX_GAP
                    and math.hypot(hit.x - old.x, hit.y - old.y) <= 10 + MAX_SPEED * dt):
                samples += count
            else:
                self._note_relock("采样断档" if not 0 < dt <= RELOCK_MAX_GAP else "相邻位移过大")
        if samples < RELOCK_SAMPLES:
            self._note_relock(f"积票{samples}")
            self.local_candidate = hit, now, samples
            return None
        if not self._recheck_detail(frame, hit):
            self._note_relock("三拍细节未过")
            return None
        self._note_relock("三拍临时重获")
        self.provisional = True
        return hit

    def _recheck_detail(self, frame, hit):
        # 常规重获的 44 像素分峰会合并门内孪生。细节链断开后，首个
        # 局部重获或全局票的当帧复核仍须分清相距 10 像素以上的峰。
        if not self.detail_recheck:
            return True
        clean = self.prepared_clean if frame is self.prepared_frame else None
        if clean is None:
            frame = normalized(frame)
            clean = clean_mask(frame, fog_mask(frame))
        return self.matcher.detail_unique(frame, hit, RELOCK_BASE_RADIUS, hit, clean=clean)

    def _detail_in_reach(self, hit, now):
        return (self.continuous and self.landing_until is None and self.confirmed_fix is not None
                and 0 < now - self.confirmed_fix_time <= DETAIL_TRACK_SECONDS
                and self.region in (None, hit.region)
                and not self._landing_conflict(self.confirmed_fix, self.confirmed_fix_time, hit, now))

    def _detail_bridge(self, frame, previous, radius, hit, now):
        peak = self.local_peak
        return (hit is not None and peak is not None and not peak.rejected
                and DETAIL_TRACK_SCORE <= hit.score < TRACK_SCORE
                and peak.score == hit.score and peak.correlation is not None
                and peak.correlation >= DETAIL_TRACK_CORRELATION
                and self._detail_in_reach(hit, now)
                and hit.region == previous.region and hit.scale == previous.scale
                and math.hypot(hit.x-previous.x, hit.y-previous.y) <= radius
                and self.prepared_clean is not None
                and self.matcher.detail_unique(frame, previous, radius, hit, clean=self.prepared_clean))

    def step(self, frame, now, *, pending_global=False):
        self._reset_diagnostics()
        self.prepared_frame, self.prepared_clean = frame, None
        visible = frame is not None and minimap_visible(frame)
        interrupted = self.interrupted_anchor
        self.interrupted_anchor = None
        if (frame is not None and not visible and self.matchable and self.anchor
                and not self.provisional and self.detail_recovery is None and self.last_fix == self.confirmed_fix):
            interrupted = self.anchor
        elif not visible:
            interrupted = None
        if visible != self.visible:
            if not visible or self.visible is not None:
                self.lose(preserve_global=False)
            self.visible = visible
        fogged = False
        matchable = visible
        prepared = {}
        if visible and isinstance(frame, np.ndarray):
            frame = normalized(frame)
            fog = fog_mask(frame)
            area = np.count_nonzero(base_mask())
            fog_pixels = np.count_nonzero(fog)
            self.fog_ratio = fog_pixels / area
            fogged = fog_pixels >= FOG_LIMIT * area
            if not fogged:
                clean = clean_mask(frame, fog)
                self.prepared_clean = clean
                prepared = {"clean": clean}
                usable = np.count_nonzero(clean)
                self.usable_ratio = usable / area
                matchable = usable >= MIN_USABLE_FRACTION * area
        matchable = matchable and not fogged
        if fogged != self.fogged or (self.matchable and not matchable):
            self.lose(preserve_global=False)
        self.fogged, self.matchable = fogged, matchable
        if self.landing_until is not None and now > self.landing_until:
            self._report_spot("到时间没能转正")
            self.lose()
        if self.landing_prior:
            landing = self._landing_step(frame, now)
            if landing:
                return landing, "临时定位", "landing"
        if not visible:
            self.interrupted_anchor = interrupted
            self.loss_reason = "无画面" if frame is None else "圆环不可见"
            return None, "小地图不可见", None
        if fogged:
            self.loss_reason = "雾区过大"
            return None, FOG_STATE, None
        if not matchable:
            self.loss_reason = "可用面积不足"
            return None, "搜索中", None
        # After one missing HUD frame, use the old position only as a search
        # origin. Never publish it via the weak-tracking hold path.
        if interrupted:
            origin, captured = interrupted
            dt = now - captured
            if 0 < dt <= .5:
                radius = 10 + MAX_SPEED * dt
                hit = self.matcher.continuity(frame, origin, max(radius, RELOCK_BASE_RADIUS), **prepared)
                self._note_peak(hit, check=True)
                if (locally_unique(hit, TRACK_SCORE)
                        and math.hypot(hit.x-origin.x, hit.y-origin.y) <= radius):
                    self.lock(hit, now)
                    return hit, "已定位", "tracking"
        if self.anchor:
            previous, captured = self.anchor
            dt = now - captured
            if dt <= 0:
                self.landing_clear = 0
                self.loss_reason = "采样时间未递增"
                return None, "搜索中", None
            if dt <= 1.2:
                radius = 10 + MAX_SPEED*dt
                hit = self.matcher.local(frame, previous, radius, **prepared)
                if (hit and hit.score >= TRACK_SCORE
                        and math.hypot(hit.x-previous.x, hit.y-previous.y) <= radius):
                    if self.detail_recovery is not None:
                        # 8 秒只限制低分续接。正常峰须胜过门内外的原始异峰，
                        # 孪生歧义不移动锚点，也不能借普通弱峰路径绕开复核。
                        if not self.matcher.detail_unique(frame, previous, radius, hit, **prepared):
                            self.detail_recovery = 0
                            self.loss_reason = "细节续接回升峰不唯一"
                            if dt <= TRACK_HOLD:
                                return previous, "跟踪中(弱)", "tracking"
                            self.lose()
                            return None, "未定位", "tracking"
                        if self.provisional:
                            self.detail_recovery += 1
                            if self.detail_recovery < 2 or pending_global:
                                hit = replace(hit, provisional=True)
                                self.lock(hit, now)
                                return hit, "已定位", "tracking"
                            self.provisional = False
                    if self.landing_until is not None and self.landing_before:
                        # 锁定时已经和周围比过分差，这里只补查挨得近的双峰，省一次扩圈搜索。
                        unique = (self._first_place_here(hit)
                                  or self.matcher.detail_unique(frame, previous, radius, hit, **prepared))
                    elif self.landing_until is not None:
                        # local 只取首峰，通常没有分差。独立扩圈找原始异峰，
                        # 还要核对同一位置，不能把远处唯一峰的分差借给当前弱峰。
                        check = self.matcher.continuity(
                            frame, previous, max(radius, RELOCK_BASE_RADIUS), **prepared)
                        self._note_peak(check, check=True)
                        unique = (locally_unique(check, TRACK_SCORE)
                                  and check.region == hit.region and check.scale == hit.scale
                                  and math.hypot(check.x-hit.x, check.y-hit.y) <= 4
                                  and self.matcher.detail_unique(frame, previous, radius, hit, **prepared))
                    if self.landing_until is not None:
                        self.landing_clear = self.landing_clear + 1 if unique else 0
                        # 不抢在同代异步票之前确认。
                        if self.landing_clear < 2 or pending_global:
                            hit = replace(hit, provisional=True)
                            self.lock(hit, now, landing_until=self.landing_until)
                            return hit, "临时定位", "tracking"
                        self.provisional = False
                        self._report_spot(f"转正，全图第一名{'也在这里' if self._first_place_here(hit) else '没有帮上忙'}")
                    self.lock(hit, now)
                    return hit, "已定位", "tracking"
                self.landing_clear = 0
                self._note_peak(hit)
                if self.detail_recovery is not None:
                    self.detail_recovery = 0
                if self._detail_bridge(frame, previous, radius, hit, now):
                    self.detail_recovery = 0
                    self.detail_recheck = True
                    self.weak_verified = False
                    self.next_weak_check = -math.inf
                    if self.provisional:
                        hit = replace(hit, provisional=True)
                        self.lock(hit, now)
                    else:
                        # 已确认轨迹只移动跟踪中心，不能用低分刷新正式锚和 8 秒时钟。
                        self.anchor = hit, now
                    return hit, "已定位", "tracking"
                if self.local_peak and self.local_peak.rejected:
                    self.loss_reason = "局部细节否决"
                elif not hit:
                    self.loss_reason = "局部无峰"
                elif hit.score < WEAK_TRACK_SCORE:
                    self.loss_reason = "低于弱跟踪门槛"
                elif hit.score < TRACK_SCORE:
                    if (not self.provisional and self.local_peak and self.local_peak.correlation is not None
                            and self.local_peak.correlation < DETAIL_TRACK_CORRELATION):
                        self.loss_reason = f"弱峰细节不足以续接（要求≥{DETAIL_TRACK_CORRELATION:.2f}）"
                    else:
                        self.loss_reason = "弱峰未通过续接或跟踪校验"
                else:
                    self.loss_reason = "局部位移越界"
                # 已确认的低分峰若未通过细节复核，只允许原地短保持。
                # 不能经旧 .40 分支降为临时，或用更宽的分峰绕开刚才的否决。
                # 完全没有局部峰时，仍允许原有的独立连续性搜索救回失锁。
                may_relock = self.provisional or (hit is None and self.detail_recovery is None)
                if may_relock and now >= self.next_weak_check:
                    self.next_weak_check = now + RELOCK_INTERVAL
                    weak = self.matcher.continuity(
                        frame, previous, max(radius, RELOCK_BASE_RADIUS), **prepared)
                    self._note_peak(weak, check=True)
                    self._note_continuity(weak)
                    self.weak_verified = (locally_unique(weak, WEAK_TRACK_SCORE)
                                          and math.hypot(weak.x-previous.x, weak.y-previous.y) <= radius)
                else:
                    # Between uniqueness checks, require a fresh local peak.
                    weak = hit
                if (may_relock and self.weak_verified and weak and weak.score >= WEAK_TRACK_SCORE
                        and math.hypot(weak.x-previous.x, weak.y-previous.y) <= radius):
                    self.provisional = True
                    if self.detail_recovery is not None and not self._detail_in_reach(weak, now):
                        self.lose()
                        return None, "未定位", "tracking"
                    if self.landing_until is not None or self.detail_recovery is not None:
                        weak = replace(weak, provisional=True)
                    self.lock(weak, now, landing_until=self.landing_until)
                    return weak, "临时定位" if self.landing_until is not None else "已定位", "tracking"
                if dt <= TRACK_HOLD and (self.detail_recovery is None
                                         or now - self.confirmed_fix_time <= DETAIL_TRACK_SECONDS):
                    return previous, "临时定位" if self.landing_until is not None else "跟踪中(弱)", "tracking"
            else:
                self.loss_reason = f"锚点超时({dt:.2f}秒)"
            self.lose()
            state, mode = "未定位", "tracking"
        else:
            state, mode = "搜索中", None
        origin = self.confirmed_fix
        if origin and now - self.confirmed_fix_time <= RELOCK_MAX_AGE:
            if self.lost_since is None:
                self.lost_since = now
            elapsed = now - self.lost_since
            hit = None
            if elapsed <= 3 and now >= self.next_local and not (self.candidate or self.temporal):
                # Retry once on the next 5 Hz sample after a transient HUD interruption.
                # Subsequent local retries keep the normal throttle and confidence checks.
                self.next_local = now + (.18 if elapsed == 0 else RELOCK_INTERVAL)
                hit = self.matcher.reacquire(frame, origin, 90 + 40 * elapsed, **prepared)
                self._note_peak(hit, check=True)
            # Require strong single-frame confidence outside the tracking radius.
            if not strong(hit):
                hit = self.try_continuity_relock(frame, now, **prepared)
            elif not self._recheck_detail(frame, hit):
                hit = None
            if hit:
                self.lock(hit, now)
                return hit, "已定位", "tracking"
        return None, state, mode

