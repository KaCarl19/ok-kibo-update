"""界面只等待一小段时间。未完成的计算自行退出，禁止强杀 Qt 线程。"""
import logging

from PySide6.QtCore import QThread

logger = logging.getLogger(__name__)
_retired = {}


def stop_worker(worker, timeout_ms=400):
    cancel = getattr(worker, "cancel", None)
    if cancel is not None:
        cancel.set()
    worker.requestInterruption()
    if not worker.isRunning():
        return True
    if worker is QThread.currentThread():
        return False
    key = id(worker)
    if key in _retired:
        return False
    if worker.wait(timeout_ms):
        return True
    # 磁盘读或解码可能晚于页面销毁。把所有权从窗口移出，保留到 Qt 真正释放线程。
    logger.warning("后台检查仍在收尾，已取消界面更新，类型=%s", type(worker).__name__)
    worker.setParent(None)
    _retired[key] = worker
    worker.destroyed.connect(lambda *_: _retired.pop(key, None))
    worker.finished.connect(worker.deleteLater)
    if not worker.isRunning():
        worker.deleteLater()
    return False


def detach(owner):
    """先移除页面上的引用，排队中的完成信号也不能接管新任务。"""
    worker = owner.worker
    if worker is not None:
        owner.worker = None
        if stop_worker(worker):
            worker.deleteLater()
