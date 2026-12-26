"""便携版更新：下完增量包，先看它套不套得上，套不上就在软件里接着下整包。约定见 docs/release.md「便携版的更新包」。

更新程序（pyappify）下完只核对这次要改的那几个文件，别的文件缺了、大小不对，要等软件关了、换完以后才发现：退回原样，
再在黑窗口里下 400 MB，没有进度，看着像卡死。这里把它最后要核对的提前看一遍，不对就在软件里下整包，整包会把坏的也补好。
"""
from __future__ import annotations

import logging
import os
import stat
import zipfile

logger = logging.getLogger(__name__)


def fits(app_dir: str, package_path: str) -> bool:
    """新版里不归这个包写的文件，现在是不是都在、大小都对。和 pyappify.package_apply.verify 换完以后看的一样，只看大小，不算校验值。"""
    from pyappify import package_apply
    try:
        with zipfile.ZipFile(package_path) as package:
            writes, _deletes, _dirs, new, incremental = package_apply.plan_changes(package, {})
        if not incremental:
            return True
        for name in package_apply.manifest_files(new).keys() - set(writes):
            try:
                now = os.stat(package_apply.native(app_dir, name))
                good = stat.S_ISREG(now.st_mode) and now.st_size == new["files"][name].get("size")
            except OSError:
                good = False
            if not good:
                logger.warning("增量包套不上，改下整包：%s 缺了，或者大小不对", name)
                return False
    except Exception as error:                      # 看不成就听更新程序的，它换完还会核对一遍，不对会退回来
        logger.warning("增量包套不套得上没看成：%s", type(error).__name__)
    return True


def arm() -> bool:
    """打开软件时叫一次。"""
    try:
        from pyappify import package_update
        usual = package_update._fits_installed
        if not getattr(usual, "kibo", False):
            def ours(app_dir, package, package_path):
                return usual(app_dir, package, package_path) and fits(app_dir, package_path)
            ours.kibo = True
            package_update._fits_installed = ours
        return True
    except Exception as error:
        logger.warning("更新程序接不上：%s", type(error).__name__)
        return False
