"""看着软件的小程序（guardian.py）和开机接着做（boot_start.py）要问 Windows、要 Windows 做的，都在这里。约定见 docs/spec/unattended.md。

只用 Python 自带的。测试换一个假的进来，这一份只有 tests/test_guardian_real.py 真的叫。
能结束的只有一个进程：我们自己的软件，进程号、几时开的、程序名三样都对得上才动手，名字还得是 Python 的。游戏、反作弊、别的程序，这里没有一个函数碰得到。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import ntpath
import os

NO_WINDOW, NEW_GROUP, BREAKAWAY = 0x08000000, 0x00000200, 0x01000000
SYNCHRONIZE = 0x00100000                # 下面三样一行一个：tests/test_security_boundary.py 照着查，每一处 OpenProcess 都看得出没有读写内存的权限
QUERY = 0x1000
TERMINATE = 0x0001
NOT_FOUND, WAIT_TIMEOUT, NO_SESSION = 2, 0x102, 0xFFFFFFFF
SHUTTING_DOWN = 0x2000                  # GetSystemMetrics：正在关机、重启、注销
IS_REMOTE, CLIENT_NAME = 29, 10
KEEP, AWAKE = 0x80000000, 0x00000001    # SetThreadExecutionState：一直这样，直到再说一次；系统别睡


class _Process(ctypes.Structure):
    _fields_ = [("session", wintypes.DWORD), ("pid", wintypes.DWORD), ("name", wintypes.LPWSTR), ("sid", ctypes.c_void_p)]


def _kernel():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes, k.OpenProcess.restype = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), wintypes.HANDLE
    k.OpenMutexW.argtypes, k.OpenMutexW.restype = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR), wintypes.HANDLE
    k.GetProcessTimes.argtypes = (wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4)
    k.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    k.WaitForSingleObject.argtypes, k.WaitForSingleObject.restype = (wintypes.HANDLE, wintypes.DWORD), wintypes.DWORD
    k.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    k.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    return k


def _wts():
    w = ctypes.WinDLL("wtsapi32", use_last_error=True)
    w.WTSFreeMemory.argtypes = (ctypes.c_void_p,)
    w.WTSLogoffSession.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL)
    w.WTSEnumerateProcessesW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(_Process)), ctypes.POINTER(wintypes.DWORD))
    w.WTSQuerySessionInformationW.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD))
    return w


def _about(k, handle) -> tuple:
    """(几时开的, 程序名)。时间是 Windows 记的那个整数，同一个进程永远不变，进程号被别人用了就对不上。"""
    times = [wintypes.FILETIME() for _ in range(4)]
    born = times[0].dwHighDateTime << 32 | times[0].dwLowDateTime if k.GetProcessTimes(handle, *map(ctypes.byref, times)) else 0
    size, name = wintypes.DWORD(1024), ctypes.create_unicode_buffer(1024)
    return born, ntpath.basename(name.value).lower() if k.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)) else ""


class Os:
    _held = None, None, None            # 拿着的那个进程：(进程号, 几时开的, 句柄)

    # ---- 我们自己的软件 ----
    def who(self, pid: int) -> tuple:
        """(几时开的, 程序名)，问不到是 (0, "")。"""
        return self._ask(pid, lambda k: k.OpenProcess(QUERY, False, pid), _about) or (0, "")

    def alive(self, pid: int, born: int) -> bool:
        """还是不是那个进程、还在不在。"""
        return bool(born) and bool(self._ask(pid, lambda k: k.OpenProcess(QUERY | SYNCHRONIZE, False, pid), lambda k, handle: _about(k, handle)[0] == born and k.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT))

    def end(self, pid: int, born: int, name: str) -> bool:
        """结束我们自己的软件。进程号、几时开的、程序名有一样对不上就不动，名字不是 python… 的也不动。"""
        if not str(name or "").lower().startswith("python"):
            return False

        def act(k, handle):
            return bool(born) and bool(name) and _about(k, handle) == (born, name.lower()) and bool(k.TerminateProcess(handle, 1))
        return pid != os.getpid() and bool(self._ask(pid, lambda k: k.OpenProcess(QUERY | TERMINATE, False, pid), act))

    def hold(self, pid: int, born: int) -> None:
        """一直拿着它的句柄：进程没了以后，只有拿着句柄的才问得出退出代码。只拿得住一个，换了一个就放开原来的。"""
        if (pid, born) == self._held[:2] or type(pid) is not int or pid <= 4:
            return
        k, old = _kernel(), self._held[2]
        handle = k.OpenProcess(QUERY | SYNCHRONIZE, False, pid)
        if handle and _about(k, handle)[0] != born:             # 进程号已经是别人的了
            k.CloseHandle(handle)
            handle = None
        if handle or old is None:
            self._held = (pid, born, handle) if handle else (None, None, None)
            if old:
                k.CloseHandle(old)

    def code(self, pid: int, born: int):
        """拿着的那个进程没了，退出代码是几。没拿着、还没没的是 None。"""
        k, code = _kernel(), wintypes.DWORD()
        if (pid, born) != self._held[:2] or k.WaitForSingleObject(self._held[2], 0) == WAIT_TIMEOUT or not k.GetExitCodeProcess(self._held[2], ctypes.byref(code)):
            return None
        return code.value

    @staticmethod
    def _ask(pid, enter, act):
        if type(pid) is not int or pid <= 4:
            return None
        k = _kernel()
        if not (handle := enter(k)):
            return None
        try:
            return act(k, handle)
        finally:
            k.CloseHandle(handle)

    def open_app(self, mutex: str) -> bool:
        """这一份软件是不是开着：框架「只开一份」的那把锁在不在。锁只在自己这个桌面里看得到。"""
        if not mutex:
            return False
        k = _kernel()
        if handle := k.OpenMutexW(SYNCHRONIZE, False, mutex):
            k.CloseHandle(handle)
            return True
        return ctypes.get_last_error() != NOT_FOUND

    # ---- 后台桌面 ----
    def child(self):
        """后台桌面是几号，没有是 None。"""
        session = wintypes.ULONG()
        return session.value if _wts().WTSGetChildSessionId(ctypes.byref(session)) and session.value != NO_SESSION else None

    def _own(self) -> int:
        session = wintypes.DWORD()
        return session.value if _kernel().ProcessIdToSessionId(os.getpid(), ctypes.byref(session)) else NO_SESSION

    def sign_off(self, session) -> bool:
        """注销后台桌面，和框架退出软件时做的是同一下。只认后台桌面那一个，别的桌面一律不动。"""
        if type(session) is not int or session <= 0 or session != self.child() or session in (self._own(), _kernel().WTSGetActiveConsoleSessionId()):
            return False
        return bool(_wts().WTSLogoffSession(None, session, False))

    def empty(self, session) -> bool:
        """那个桌面里的程序都退干净了没有。只看名单，不打开谁。问不出来当没有：外面还看着桌面自己在不在。"""
        w, rows, count = _wts(), ctypes.POINTER(_Process)(), wintypes.DWORD()
        if not w.WTSEnumerateProcessesW(None, 0, 1, ctypes.byref(rows), ctypes.byref(count)):
            return True
        try:
            return all(rows[i].session != session for i in range(count.value))
        finally:
            w.WTSFreeMemory(rows)

    def in_child(self) -> bool:
        """自己是不是跑在后台桌面里。那边登录的也是他这个用户，登录时要开的程序 Windows 会在那边也开一遍。判法和框架的一样。"""
        own = self._own()
        if own == _kernel().WTSGetActiveConsoleSessionId():
            return False
        remote, client = self._session(own, IS_REMOTE), self._session(own, CLIENT_NAME)
        here = os.environ.get("COMPUTERNAME", "").lower()
        return bool(remote and remote[0]) and (client or b"").decode("utf-16-le", "replace").rstrip("\0").lower() == here

    @staticmethod
    def _session(session, what):
        w, data, size = _wts(), ctypes.c_void_p(), wintypes.DWORD()
        if not w.WTSQuerySessionInformationW(None, session, what, ctypes.byref(data), ctypes.byref(size)):
            return None
        try:
            return ctypes.string_at(data, size.value)
        finally:
            w.WTSFreeMemory(data)

    # ---- 别的 ----
    def going_down(self) -> bool:
        """Windows 正在关机、重启、注销。"""
        return bool(ctypes.windll.user32.GetSystemMetrics(SHUTTING_DOWN))

    def stay_up(self, on: bool) -> None:
        """不让电脑自己睡，用完放开。软件在的时候由它自己拦（power.stay_up）；它没了、等着重开的那一会儿由小程序拦。"""
        ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(KEEP | AWAKE if on else KEEP))

    def start(self, argv: list, cwd: str, env: dict | None = None) -> int:
        """开一个程序，不带黑窗口，不跟着我们一起没。返回进程号。"""
        import subprocess
        more = dict(cwd=cwd, env=env, close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            return subprocess.Popen(argv, creationflags=NO_WINDOW | NEW_GROUP | BREAKAWAY, **more).pid
        except OSError:                 # 从启动器开的，可能不许离开它那一组
            return subprocess.Popen(argv, creationflags=NO_WINDOW | NEW_GROUP, **more).pid
