"""认字歇下来以后，把识字引擎攒着的内存还给系统。

引擎把算到一半的数放在一块内存里，照见过的最大一张图、最长一行字留着，自己从来不还：平常的画面留着一百七到二百六十兆，
看过一行很长的字能到五百多兆。飞在路上一两分钟都不认字，这时候还掉，下次认的时候再要。只还内存，认出来的字一个不变。
约定见 docs/spec/memory.md。"""
import logging
import time
import weakref
from functools import wraps
from threading import Condition, Thread

REST_S = 20.             # 看过大图以后这么久没再看大图，就算歇下来了。传送那一阵隔几秒认一次，不能每次都还
AGAIN_S = 1.             # 正赶上在认字，这么久以后再试
BIG_PX, WIDE_PX = 300_000, 1000          # 图有这么大、这么宽，才会撑大那块内存；左上角认个号这种小块不算，不然它几秒一次，永远歇不下来
TOLD = 3                 # 头几回把还了多少写进日志
logger = logging.getLogger("ok.kibo.ocr_rest")


def free(engine):
    """还掉。正在认字的时候引擎不让还，返回 False，过会儿再来。"""
    for part in (getattr(engine, "text_detector", None), getattr(engine, "text_recognizer", None)):
        release = getattr(getattr(part, "session", None), "release_memory", None)
        if release is None:
            continue                     # 别的后端、旧一点的引擎没有这个
        try:
            release()
        except RuntimeError as error:
            if "busy" in str(error):
                return False
            raise
    return True


class Rest:
    def __init__(self, clock=time.monotonic, free=free):
        self.clock, self.free = clock, free
        self.told, self._due, self._engine, self._thread = 0, None, None, None
        self._turn = Condition()

    def used(self, engine, image):
        """刚认完一张图。"""
        high, wide = image.shape[:2]
        if high * wide < BIG_PX and wide < WIDE_PX:
            return
        with self._turn:
            fresh, self._due, self._engine = self._due is None, self.clock() + REST_S, weakref.ref(engine)
            if self._thread is None:
                self._thread = Thread(target=self._run, name="kibo-ocr-rest", daemon=True)
                self._thread.start()
            elif fresh:
                self._turn.notify()

    def step(self):
        """该还就还。返回还要等几秒，没事可等是 None。"""
        with self._turn:
            if self._due is None:
                return None
            if (left := self._due - self.clock()) > 0:
                return left
            due, engine = self._due, self._engine()
        done = engine is None or self._give_back(engine)
        with self._turn:
            if self._due == due:         # 还的时候又看了一张大的，照新的时间等
                self._due = None if done else self.clock() + AGAIN_S
            return None if self._due is None else max(0., self._due - self.clock())

    def _give_back(self, engine):
        import psutil
        me = psutil.Process()
        before = me.memory_info().private
        try:
            if not self.free(engine):
                return False
        except Exception:                # 少省一点内存，不能影响认字
            logger.warning("识字引擎的内存没还成", exc_info=True)
            return True
        if self.told < TOLD:
            self.told += 1
            logger.info("认字歇下了，还了 %.0f MB 内存", (before - me.memory_info().private) / (1 << 20))
        return True

    def _run(self):
        while True:
            wait = self.step()
            with self._turn:
                if wait is None and self._due is not None:       # 刚放开锁又来了一张
                    continue
                self._turn.wait(wait)


rest = Rest()


def watch(engine, rest=rest):
    """引擎造好以后叫一次：它每认完一张图都告诉 rest。改的是它那个类，抄一份出去单独用的（menu_ocr）照样是自己那份在认。"""
    kind = type(engine)
    if getattr(engine, "text_detector", None) is None or getattr(kind.__call__, "_kibo_rest", False):
        return engine
    original = kind.__call__

    @wraps(original)
    def call(self, image, *args, **kwargs):
        try:
            return original(self, image, *args, **kwargs)
        finally:
            if hasattr(image, "shape"):
                rest.used(self, image)
    call._kibo_rest = True
    kind.__call__ = call
    return engine
