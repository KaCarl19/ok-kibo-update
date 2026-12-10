"""下载 B站 Wiki 社区底图瓦片。"""
from pathlib import Path
import sys
from threading import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bsm.assets import download_all
from bsm.mapdata import TILE_REGIONS


def main():
    download_all(lambda *_: None, Event(), regions=sys.argv[1:] or TILE_REGIONS, include_poi=False,
                 tile_finished=lambda region, count: print(region, "done, new tiles:", count,
                                                           flush=True),
                 tile_error=lambda region, cell, error: print("ERR", region, cell, error,
                                                              flush=True))


if __name__ == "__main__":
    main()
