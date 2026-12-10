import sys
from pathlib import Path

import cv2

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bsm.mapdata import build_maps

if __name__ == "__main__":
    cv2.setNumThreads(2)
    print("地图缓存", ", ".join(build_maps(status=print)))
