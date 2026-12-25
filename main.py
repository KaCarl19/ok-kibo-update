import os

# 矩阵库（numpy 带的 OpenBLAS）一装上就给每个核心要 32 MB，24 个核心的电脑白占七百多兆提交。算的都是小矩阵，一个线程就够，
# 要在头一次装 numpy 以前设好（下面那句 import ok 就会装）。认位置、算高度的结果逐位一样，约定见 docs/spec/memory.md。
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import sys


def main():
    if "--offline" in sys.argv[1:]:
        # 必须在加载默认配置和设备管理器之前分流。参数有误也不能落回在线启动。
        if sys.argv[1:] != ["--offline"]:
            raise SystemExit("离线模式仅接受 --offline 参数")
        from contextlib import chdir
        from tempfile import TemporaryDirectory
        with TemporaryDirectory(prefix="ok-kibo-map-") as folder, chdir(folder):
            from src.ui.OfflineWindow import run
            return run()
    import ok
    from src.config import config

    app = ok.OK(config)
    # 新电脑头一次打开要展开随软件带的游戏数据，在后台做，窗口不等它。
    # 要放在这里：上面那句抢「只开一份」的锁，放在它前面的话，连点两次图标，两份会同时展开。
    from threading import Thread
    from src.kibo import data_pack, kicked, mirror
    Thread(target=data_pack.prepare, name="kibo-data-pack", daemon=True).start()
    kicked.remember()                   # 上次被顶下线、被查以后拦着的，这次打开接着拦
    mirror.arm()                        # 填过 Mirror酱 CDK 的，更新改从那里下。要赶在窗口起来查更新以前
    app.start()


if __name__ == '__main__':
    sys.exit(main())
