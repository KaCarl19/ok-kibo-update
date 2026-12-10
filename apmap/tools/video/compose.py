"""按已审阅的选段合成 1080p 宣传片和 README 动图。"""
import argparse
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import bgm
import cards
from common import DOCS, FPS, SIZE, ffmpeg, h264, run

OVERLAP = 12  # 0.4 秒
DEMOS = ("layers", "search", "nearby_done", "marker")
GIF_LIMIT = 6_000_000
NORMAL = "setsar=1,format=yuv420p,settb=1/30,setpts=N"
# 在原始分辨率遮住整个左下角 HUD，并留出缩放余量。
UID_MASK = "drawbox=x=0:y=1380:w=470:h=60:color=0x131A26:t=fill"


def secs(count):
    return f"{count / FPS:.6f}"


def probe(path):
    output = run("ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height,duration:format=duration", "-of", "json",
                 str(path), capture_output=True, text=True).stdout
    info = json.loads(output)
    if not info.get("streams"):
        raise ValueError("输入缺少视频轨")
    stream = info["streams"][0]
    duration = stream.get("duration") or info["format"].get("duration")
    return (stream["width"], stream["height"]), float(duration)


def parse_segments(raw, duration):
    if not isinstance(raw, list) or not raw:
        raise ValueError("segments 至少需要一个已审阅的游戏选段")
    segments = []
    for i, entry in enumerate(raw):
        if entry.get("src") != "game":
            raise ValueError("segments[].src 必须是 game")
        start, end = (float(entry[key]) for key in ("start", "end"))
        if not all(map(math.isfinite, (start, end))) or not 0 <= start < end <= duration:
            raise ValueError(f"第 {i + 1} 个游戏选段超出视频时间范围")
        first = math.ceil(start * FPS - 1e-8)
        stop = math.floor(end * FPS + 1e-8)
        count = stop - first
        if count < 1:
            raise ValueError(f"第 {i + 1} 个游戏选段短于一帧")
        label = entry.get("caption", "locate" if i == 0 else "follow")
        if label not in ("locate", "follow") or type(entry.get("zoom", False)) is not bool:
            raise ValueError("游戏字幕使用 locate 或 follow，zoom 使用布尔值")
        segments.append((first / FPS, count, label, entry.get("zoom", False)))
    return segments


def encode_scene(out, source, count, *, still=False, start=None, filters=(), caption=None,
                 tail=True):
    inputs = ["-loop", "1", "-framerate", str(FPS)] if still else []
    if start is not None:
        inputs += ["-noautorotate", "-ss", f"{start:.9f}", "-t", secs(count)]
    inputs += ["-i", source]
    if caption:
        inputs += ["-i", caption]
    video = ",".join(("fps=30", f"trim=end_frame={count}", "setpts=PTS-STARTPTS",
                      *filters, "setsar=1", "format=yuv420p"))
    graph = f"[0:v]{video}[base]"
    if caption:
        graph += ";[base][1:v]overlay=0:0:repeatlast=1[captioned]"
    base = "captioned" if caption else "base"
    padding = f"tpad=stop={OVERLAP}:stop_mode=clone," if tail else ""
    graph += f";[{base}]{padding}{NORMAL}[v]"
    ffmpeg("-filter_complex_threads", "2", *inputs, "-filter_complex", graph, "-map", "[v]",
           "-frames:v", count + (OVERLAP if tail else 0), "-an", "-map_metadata", "-1",
           *h264(14, "ultrafast"), out)
    if probe(out)[1] < (count + (OVERLAP if tail else 0) - 1.5) / FPS:
        raise ValueError("视频素材不足以覆盖指定选段")


def encode_game_pip(out, raw, side, start, count, *, caption, tail):
    """游戏画面全屏 + 右侧画中画地图窗口（两路录像时间轴相同）。"""
    inputs = ["-noautorotate", "-ss", f"{start:.9f}", "-t", secs(count), "-i", raw,
              "-noautorotate", "-ss", f"{start:.9f}", "-t", secs(count), "-i", side,
              "-i", caption]
    head = f"fps=30,trim=end_frame={count},setpts=PTS-STARTPTS"
    # 画中画：高 760，右上留边；外圈一道金色细边 + 深色描边，像悬浮卡片。
    graph = (f"[0:v]{head},{UID_MASK},scale=1920:1080:flags=lanczos,setsar=1[bg];"
             f"[1:v]{head},scale=-2:760:flags=lanczos,"
             f"pad=iw+6:ih+6:3:3:color=0xEBC57A,pad=iw+4:ih+4:2:2:color=0x0E1520,setsar=1[side];"
             f"[bg][side]overlay=W-w-48:110:shortest=1[pip];"
             f"[pip][2:v]overlay=0:0:repeatlast=1,format=yuv420p[captioned]")
    padding = f"tpad=stop={OVERLAP}:stop_mode=clone," if tail else ""
    graph += f";[captioned]{padding}{NORMAL}[v]"
    ffmpeg("-filter_complex_threads", "2", *inputs, "-filter_complex", graph, "-map", "[v]",
           "-frames:v", count + (OVERLAP if tail else 0), "-an", "-map_metadata", "-1",
           *h264(14, "ultrafast"), out)
    if probe(out)[1] < (count + (OVERLAP if tail else 0) - 1.5) / FPS:
        raise ValueError("视频素材不足以覆盖指定选段")


def stitch_game(shots, out):
    inputs = []
    graph = []
    for i, shot in enumerate(shots):
        inputs.extend(("-i", shot))
        graph.append(f"[{i}:v]{NORMAL}[s{i}]")
    labels = "".join(f"[s{i}]" for i in range(len(shots)))
    graph.append(f"{labels}concat=n={len(shots)}:v=1:a=0[v]")
    ffmpeg("-filter_complex_threads", "2", *inputs, "-filter_complex", ";".join(graph),
           "-map", "[v]", "-an", *h264(14, "ultrafast"), out)


def compose(scenes, audio, out):
    inputs = []
    graph = []
    for i, (path, _) in enumerate(scenes):
        inputs.extend(("-i", path))
        graph.append(f"[{i}:v]setsar=1,format=yuv444p,fps=30:eof_action=pass[s{i}]")
    total = scenes[0][1]
    previous = "s0"
    for i, (_, count) in enumerate(scenes[1:], 1):
        graph.append(f"[{previous}][s{i}]xfade=transition=fade:duration={secs(OVERLAP)}:"
                     f"offset={secs(total)},fps=30:eof_action=pass[v{i}]")
        previous = f"v{i}"
        total += count
    duration = secs(total)
    graph.append(f"[{len(scenes)}:a]atrim=duration={duration},"
                 f"afade=t=out:st={secs(total - 3 * FPS)}:d=3[a]")
    ffmpeg("-filter_complex_threads", "2", *inputs, "-stream_loop", "-1", "-i", audio,
           "-filter_complex", ";".join(graph), "-map", f"[{previous}]", "-map", "[a]",
           "-t", duration, "-map_metadata", "-1", *h264(), "-c:a", "aac", "-b:a", "192k", out)


def export_gif(video, out, temp):
    out.parent.mkdir(parents=True, exist_ok=True)
    candidate = temp / "preview.gif"
    for fps, colors in ((15, 96), (12, 64), (12, 32), (12, 16)):
        graph = (f"fps={fps},scale=800:-1:flags=lanczos,split[a][b];"
                 f"[a]palettegen=max_colors={colors}[p];"
                 "[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle[v]")
        ffmpeg("-filter_complex_threads", "2", "-t", "6", "-i", video,
               "-filter_complex", graph, "-map", "[v]", "-loop", "0", candidate)
        if candidate.stat().st_size <= GIF_LIMIT:
            out.write_bytes(candidate.read_bytes())
            return
    raise RuntimeError("预览动图超过 6 MB")


def build(config, out, gif):
    settings = json.loads(config.read_text(encoding="utf-8-sig"))

    def path(key):
        value = settings.get(key)
        if not value:
            raise ValueError(f"请填写配置项 {key}")
        return (config.parent / value).resolve()

    raw, demo, calib = path("game"), path("demo_dir"), path("calibration")
    size, duration = probe(raw)
    if size != (2560, 1440):
        raise ValueError("游戏输入必须是 2560×1440，UID 遮罩坐标以该尺寸为准")
    segments = parse_segments(settings["segments"], duration)
    demo_files = [demo / f"demo_{name}.mp4" for name in DEMOS]
    for media in [*demo_files, calib]:
        if probe(media)[1] < 6 - .5 / FPS:
            raise ValueError(f"片段需要至少 6 秒：{media}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent) as directory:
        temp = Path(directory)
        cards.write(temp)
        if settings.get("bgm"):
            audio = path("bgm")
        else:
            audio = temp / "bgm.wav"
            bgm.write(audio)
        title, game, end = (temp / f"{key}.mp4" for key in ("title", "game", "end"))
        encode_scene(title, temp / "title.png", 4 * FPS, still=True, filters=("fade=in:d=0.65",))
        shots = []
        side = path("map") if settings.get("map") else None  # 同步录制的地图窗口，做画中画
        for i, (start, count, label, zoom) in enumerate(segments):
            if side is not None:
                target = temp / f"game_{i}.mp4"
                encode_game_pip(target, raw, side, start, count, caption=temp / f"caption_{label}.png",
                                tail=i == len(segments) - 1)
                shots.append(target)
                continue
            filters = [UID_MASK]
            if zoom:
                filters.append("crop=1728:972:832:254")
            filters.append("scale=1920:1080:flags=lanczos")
            target = temp / f"game_{i}.mp4"
            encode_scene(target, raw, count, start=start, filters=filters,
                         caption=temp / f"caption_{label}.png", tail=i == len(segments) - 1)
            shots.append(target)
        stitch_game(shots, game)
        game_frames = sum(count for _, count, _, _ in segments)
        scenes = [(title, 4 * FPS), (game, game_frames)]
        for source, name in zip([*demo_files, calib], (*DEMOS, "calibration")):
            target = temp / f"stage_{name}.mp4"
            scale = ("scale=1440:900:force_original_aspect_ratio=decrease",
                     "pad=1920:1080:(ow-iw)/2:40:color=0x0E1520")
            encode_scene(target, source, 6 * FPS,
                         filters=() if name == "calibration" else scale,
                         caption=temp / f"caption_{name}.png")
            scenes.append((target, 6 * FPS))
        encode_scene(end, temp / "end.png", 8 * FPS, still=True, tail=False)
        scenes.append((end, 8 * FPS))
        candidate = temp / "promo.mp4"
        compose(scenes, audio, candidate)
        export_gif(demo / "demo_search.mp4", gif, temp)
        candidate.replace(out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--gif", type=Path, default=DOCS / "demo.gif")
    args = parser.parse_args()
    start = perf_counter()
    build(args.config, args.out, args.gif)
    print(f"MP4: {probe(args.out)[1]:.2f} s, {args.out.stat().st_size:,} B")
    print(f"GIF: {args.gif.stat().st_size:,} B, render: {perf_counter() - start:.1f} s")
