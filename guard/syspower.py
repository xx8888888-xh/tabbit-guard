"""Win32 电源/会话事件监听。

语义：锁屏（lock）或系统休眠（suspend）时应当暂停计时；解锁（unlock）或
从休眠恢复（resume）时应当继续计时。事件由后台线程投递给主程序，
主程序在 Tk 主线程的 tick 里排空队列即可，回调本身不要做耗时操作。
"""
from __future__ import annotations

import ctypes
import itertools
import threading
from typing import Callable

WM_POWERBROADCAST = 0x0218
WM_WTSSESSION_CHANGE = 0x02B1
PBT_APMSUSPEND = 0x0004
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMEAUTOMATIC = 0x0012
WTS_SESSION_LOCK = 0x7
WTS_SESSION_UNLOCK = 0x8

WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
WM_QUIT = 0x0012

NOTIFY_FOR_THIS_SESSION = 0
# 必须是顶层窗口（不能是 HWND_MESSAGE）：WM_POWERBROADCAST 走 HWND_BROADCAST，
# message-only 窗口收不到广播。窗口不显示、不进任务栏（TOOLWINDOW + NOACTIVATE）。
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

EVENTS = ("lock", "unlock", "suspend", "resume")


def classify_power_message(msg: int, wparam: int) -> list[str]:
    """把一条 Win32 消息翻译成事件列表。

    只可能返回 'lock' / 'unlock' / 'suspend' / 'resume'，不认识的组合返回空列表。
    """
    if msg == WM_POWERBROADCAST:
        if wparam == PBT_APMSUSPEND:
            return ["suspend"]
        if wparam in (PBT_APMRESUMESUSPEND, PBT_APMRESUMEAUTOMATIC):
            return ["resume"]
        return []
    if msg == WM_WTSSESSION_CHANGE:
        if wparam == WTS_SESSION_LOCK:
            return ["lock"]
        if wparam == WTS_SESSION_UNLOCK:
            return ["unlock"]
    return []


# ---------------------------------------------------------------------------- #
# Win32 类型与 DLL：import 阶段任何平台差异都必须被吞掉，模块导入不能崩。
# --------------------------------------------------------------------------- #
try:
    from ctypes import wintypes

    _LRESULT = ctypes.c_ssize_t  # 64 位下 LRESULT 是 64 位整数

    _WNDPROC = ctypes.WINFUNCTYPE(
        _LRESULT,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )

    class _WNDCLASSW(ctypes.Structure):
        """RegisterClassW 使用的窗口类结构。"""

        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    class _MSG(ctypes.Structure):
        """GetMessageW 使用的消息结构。"""

        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
            ("lPrivate", wintypes.DWORD),
        ]

except Exception:  # pragma: no cover - 非 Windows 平台占位
    wintypes = None  # type: ignore[assignment]
    _LRESULT = ctypes.c_ssize_t
    _WNDPROC = None  # type: ignore[assignment]
    _WNDCLASSW = None  # type: ignore[assignment]
    _MSG = None  # type: ignore[assignment]


_USER32 = None
_KERNEL32 = None
_WTSAPI32 = None
_WIN32_READY = False

try:
    _USER32 = ctypes.WinDLL("user32", use_last_error=True)
    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _WIN32_READY = True
except Exception:  # pragma: no cover - 非 Windows 平台
    _USER32 = None
    _KERNEL32 = None

try:
    _WTSAPI32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
except Exception:  # pragma: no cover - 极少数环境没有 wtsapi32
    _WTSAPI32 = None


def _install_prototypes() -> None:
    """声明 Win32 函数签名，避免 64 位下指针被截断。"""
    if not _WIN32_READY or _USER32 is None or _KERNEL32 is None:
        return
    try:
        u = _USER32
        u.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
        u.RegisterClassW.restype = wintypes.ATOM
        u.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        u.UnregisterClassW.restype = wintypes.BOOL
        u.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        u.CreateWindowExW.restype = wintypes.HWND
        u.DefWindowProcW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        ]
        u.DefWindowProcW.restype = _LRESULT
        u.GetMessageW.argtypes = [
            ctypes.POINTER(_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
        ]
        u.GetMessageW.restype = wintypes.BOOL
        u.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
        u.TranslateMessage.restype = wintypes.BOOL
        u.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
        u.DispatchMessageW.restype = _LRESULT
        u.PostMessageW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        ]
        u.PostMessageW.restype = wintypes.BOOL
        u.PostThreadMessageW.argtypes = [
            wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        ]
        u.PostThreadMessageW.restype = wintypes.BOOL
        u.PostQuitMessage.argtypes = [ctypes.c_int]
        u.PostQuitMessage.restype = None
        u.DestroyWindow.argtypes = [wintypes.HWND]
        u.DestroyWindow.restype = wintypes.BOOL

        _KERNEL32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        _KERNEL32.GetModuleHandleW.restype = wintypes.HMODULE
        _KERNEL32.GetCurrentThreadId.argtypes = []
        _KERNEL32.GetCurrentThreadId.restype = wintypes.DWORD
    except Exception:  # pragma: no cover - 签名声明失败也不影响基本功能
        pass

    if _WTSAPI32 is not None:
        try:
            _WTSAPI32.WTSRegisterSessionNotification.argtypes = [wintypes.HWND, wintypes.DWORD]
            _WTSAPI32.WTSRegisterSessionNotification.restype = wintypes.BOOL
            _WTSAPI32.WTSUnRegisterSessionNotification.argtypes = [wintypes.HWND]
            _WTSAPI32.WTSUnRegisterSessionNotification.restype = wintypes.BOOL
        except Exception:  # pragma: no cover
            pass


_install_prototypes()


class PowerListener:
    """在独立线程里创建隐藏窗口 + 消息循环，监听休眠/锁屏。

    __init__(on_event)：on_event(kind, source)，source 固定为 "win32"，
    kind 为 'lock' / 'unlock' / 'suspend' / 'resume'。
    """

    _counter = itertools.count(1)

    def __init__(self, on_event: Callable[[str, str], None]) -> None:
        self._on_event = on_event
        self._class_name = f"TabbitGuardPowerWindow{next(PowerListener._counter)}"
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._hwnd = 0
        self._thread_id = 0
        self._ready = threading.Event()
        self._alive = False
        self._wts_ok = False
        self._wndproc = _WNDPROC(self._handle_message) if (_WNDPROC and _WIN32_READY) else None

    # -- 公开接口 ---------------------------------------------------------- #

    def start(self) -> bool:
        """启动监听线程，返回是否成功；失败只返回 False，绝不抛异常。"""
        try:
            with self._lock:
                if self._thread is not None and self._thread.is_alive():
                    return bool(self._alive)  # 已在监听，幂等
                if not _WIN32_READY or self._wndproc is None:
                    return False
                self._ready = threading.Event()
                self._hwnd = 0
                self._thread_id = 0
                self._alive = False
                self._thread = threading.Thread(
                    target=self._run, name="tabbit-guard-power", daemon=True,
                )
                self._thread.start()
            # 等窗口创建结果，最多 3 秒：机器繁忙时线程调度可能超过 1s，
            # 1s 会造成偶发假失败（真实建窗失败时 finally 会立刻置位，不会白等）
            self._ready.wait(3.0)
            return bool(self._alive)
        except Exception:
            return False

    def stop(self) -> None:
        """停止监听；幂等，最多只等待约 1.2 秒，不会无限 block。"""
        try:
            with self._lock:
                thread = self._thread
                hwnd = self._hwnd
                thread_id = self._thread_id
            if thread is None:
                return
            try:
                if hwnd:
                    _USER32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass
            if thread is not threading.current_thread():
                thread.join(timeout=1.0)
                if thread.is_alive() and thread_id:
                    # 兜底：直接给消息线程投递 WM_QUIT
                    try:
                        _USER32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0)
                    except Exception:
                        pass
                    thread.join(timeout=0.2)
            self._alive = False
        except Exception:
            self._alive = False

    def alive(self) -> bool:
        """是否仍在监听。"""
        thread = self._thread
        return bool(self._alive and thread is not None and thread.is_alive())

    # -- 线程体 ----------------------------------------------------------- #

    def _run(self) -> None:
        hwnd = 0
        hinstance = None
        try:
            self._thread_id = int(_KERNEL32.GetCurrentThreadId())
            hinstance = _KERNEL32.GetModuleHandleW(None)

            wc = _WNDCLASSW()
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = hinstance
            wc.lpszClassName = self._class_name
            try:
                _USER32.RegisterClassW(ctypes.byref(wc))
            except Exception:
                pass  # 类已存在也继续尝试建窗

            try:
                # 顶层但不显示的窗口：既能收 HWND_BROADCAST 的电源广播，也不打扰用户。
                hwnd = int(_USER32.CreateWindowExW(
                    WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
                    self._class_name, "TabbitGuardPowerWindow", 0,
                    0, 0, 0, 0, None, None, hinstance, None,
                ) or 0)
            except Exception:
                hwnd = 0
            if not hwnd:
                return  # 建窗失败：ready 在 finally 里置位，start() 返回 False

            self._hwnd = hwnd
            try:
                if _WTSAPI32 is not None:
                    self._wts_ok = bool(
                        _WTSAPI32.WTSRegisterSessionNotification(hwnd, NOTIFY_FOR_THIS_SESSION)
                    )
            except Exception:
                self._wts_ok = False  # 失败不致命，仍可收 WM_POWERBROADCAST

            self._alive = True
            self._ready.set()

            msg = _MSG()
            while True:
                ret = int(_USER32.GetMessageW(ctypes.byref(msg), None, 0, 0))
                if ret == 0 or ret == -1:  # WM_QUIT 或出错
                    break
                _USER32.TranslateMessage(ctypes.byref(msg))
                _USER32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            self._alive = False
            self._ready.set()
            self._cleanup(hwnd, hinstance)

    def _cleanup(self, hwnd: int, hinstance) -> None:
        """在消息线程内卸载会话通知、销毁窗口、注销窗口类。"""
        try:
            if hwnd and self._wts_ok and _WTSAPI32 is not None:
                _WTSAPI32.WTSUnRegisterSessionNotification(hwnd)
        except Exception:
            pass
        try:
            if hwnd:
                _USER32.DestroyWindow(hwnd)  # 已销毁时返回 0，无害
        except Exception:
            pass
        try:
            _USER32.UnregisterClassW(self._class_name, hinstance)
        except Exception:
            pass
        self._hwnd = 0

    # -- 窗口过程 --------------------------------------------------------- #

    def _handle_message(self, hwnd, msg, wparam, lparam) -> int:
        """窗口过程：分类事件后回调；回调异常必须吞掉，消息循环不能死。"""
        try:
            if msg == WM_CLOSE:
                _USER32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                _USER32.PostQuitMessage(0)
                return 0
            for kind in classify_power_message(int(msg), int(wparam)):
                try:
                    self._on_event(kind, "win32")
                except Exception:
                    pass
        except Exception:
            pass
        try:
            return int(_USER32.DefWindowProcW(hwnd, msg, wparam, lparam))
        except Exception:
            return 0
