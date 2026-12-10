"""下载星原档案室的互动地图点位与图标。"""
from pathlib import Path
import sys
from threading import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bsm.assets import download_all


def main():
    count = download_all(lambda *_: None, Event(), regions=())
    print("点位数据下载完成，新文件", count, "个")


if __name__ == "__main__":
    main()
