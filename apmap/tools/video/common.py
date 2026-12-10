"""宣传片工具共用的尺寸和无窗口编码入口。"""
from contextlib import contextmanager
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
SIZE = (1920, 1080)
FPS = 30
NO_WINDOW = 0x08000000


def run(*args, **kwargs):
    return subprocess.run(args, creationflags=NO_WINDOW, check=True, **kwargs)


def ffmpeg(*args):
    try:
        run("ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *map(str, args),
            stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as error:
        message = error.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg ({error.returncode}): {message}") from None


def h264(crf=18, preset="veryfast"):
    return ("-c:v", "libx264", "-threads", "4", "-preset", preset, "-crf", str(crf),
            "-pix_fmt", "yuv420p", "-movflags", "+faststart")


@contextmanager
def frames(out, size):
    process = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo",
         "-pixel_format", "rgb24", "-video_size", f"{size[0]}x{size[1]}",
         "-framerate", str(FPS), "-i", "pipe:0", "-an", *h264(), str(out)],
        stdin=subprocess.PIPE, creationflags=NO_WINDOW)
    try:
        yield process.stdin.write
    finally:
        process.stdin.close()
        if process.wait():
            raise RuntimeError(f"视频编码失败：{out}")
