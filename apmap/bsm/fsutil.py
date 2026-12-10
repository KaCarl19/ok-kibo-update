"""文件替换的小工具：Windows 上杀毒软件、OneDrive、索引服务常常短暂锁住刚写的文件。"""
import os
import stat
import time

RETRIES = 6


def replace(source, target, retries=RETRIES, sleep=time.sleep):
    """原子替换；遇到短暂的占用（PermissionError）退避重试，目标是只读文件时先去掉只读。"""
    for attempt in range(retries):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            try:
                mode = os.stat(target).st_mode
                if not mode & stat.S_IWRITE:
                    os.chmod(target, mode | stat.S_IWRITE)
            except OSError:
                pass
            if attempt == retries - 1:
                raise
            sleep(.03 * 2**attempt)


def discard(path):
    """尽力删除临时文件：删不掉（被占用）也不要盖过真正的错误。"""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass
