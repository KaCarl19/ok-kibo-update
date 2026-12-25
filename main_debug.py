import os

# 矩阵库（numpy 带的 OpenBLAS）一装上就给每个核心要 32 MB，24 个核心的电脑白占七百多兆提交。算的都是小矩阵，一个线程就够，
# 要在头一次装 numpy 以前设好（下一句 import ok 就会装）。认位置、算高度的结果逐位一样，约定见 docs/spec/memory.md。
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import ok
from src.config import config

if __name__ == '__main__':
    config = config
    config['debug'] = True
    ok = ok.OK(config)
    from src.kibo import kicked, mirror
    kicked.remember()                   # 见 main.py
    mirror.arm()
    ok.start()
