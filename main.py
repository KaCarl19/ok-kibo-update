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
    from pathlib import Path
    from src.kibo import mirror_swap    # 只用 Python 自带的：上回换新版断在半路的话，别的可能一半新一半旧
    if mirror_swap.resume(Path(__file__).resolve().parents[1] / "pyappify-update"):
        return                          # 先接着换完，换完它会把软件打开
    if "--resume" in sys.argv[1:]:      # 看着软件的小程序、开机接着做打开的：先报个到。接不接单子，外壳起来以后问 guardian.resuming()
        from src.kibo import guardian
        sys.argv[1:] = [one for one in sys.argv[1:] if one != guardian.FLAG]
        guardian.hello()
    import ok
    from src.config import config

    app = ok.OK(config)
    # 新电脑头一次打开要展开随软件带的游戏数据，在后台做，窗口不等它。
    # 要放在这里：上面那句抢「只开一份」的锁，放在它前面的话，连点两次图标，两份会同时展开。
    from threading import Thread
    from src.kibo import data_pack, game_screen, kicked, launcher_off, launcher_version, mirror, mirror_git, startup_apps, update_fit
    from src.kibo import game_data, modules

    def prepare_data():
        data_pack.prepare()
        packs = game_data.packages(game_data.ROOT)
        modules.configure(config["version"], packs[0][0] if packs else "")

    Thread(target=prepare_data, name="kibo-data-pack", daemon=True).start()
    startup_apps.restore()              # 上次登录后台桌面登到一半就断了的：把用户别的软件的开机自启改回来
    kicked.remember()                   # 上次被顶下线、被查以后拦着的，这次打开接着拦
    launcher_version.fill()             # 从图标打开的，替启动器说一声它是几版，不然查不了新版。也要赶在窗口起来查更新以前
    mirror_git.settle()                 # 上次是从 Mirror酱 换的版本：把启动器记着的版本号也改过来
    mirror.arm()                        # 填过 Mirror酱 CDK 的，更新改从那里下。要赶在窗口起来查更新以前
    update_fit.arm()                    # 便携版下完增量包，先把别的文件也看一遍，套不上的在软件里就下整包
    game_screen.arm()                   # 后台桌面里开游戏以前，窗口的替他换成全屏
    launcher_off.arm()                  # 进了大世界，把启动器关掉
    try:
        app.start()
    finally:
        modules.release_all()


if __name__ == '__main__':
    sys.exit(main())
