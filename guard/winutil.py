"""Windows 小工具：DPI 感知、虚拟桌面尺寸、窗口置顶/抢焦点。"""
from __future__ import annotations

import ctypes
import json
import os
from ctypes import wintypes


def enable_dpi_awareness() -> None:
    """必须在创建任何 Tk 窗口之前调用，否则高分屏会糊。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def simulated_monitors() -> list[dict] | None:
    """验收用假布局：TABBIT_GUARD_MONITORS = JSON 数组，不接真机也能测混合 DPI。

    形如 [{"rect":[0,0,1920,1080],"dpi":96,"primary":true},
          {"rect":[1920,0,2560,1440],"dpi":144}]；不设置时返回 None（走真实枚举）。
    """
    raw = os.environ.get("TABBIT_GUARD_MONITORS")
    if not raw:
        return None
    try:
        data = json.loads(raw)
        out: list[dict] = []
        for i, m in enumerate(data):
            rect = [int(v) for v in m["rect"]]
            dpi = int(m.get("dpi", 96))
            out.append({
                "device": str(m.get("device") or f"\\\\.\\SIM{i + 1}"),
                "primary": bool(m.get("primary", i == 0)),
                "rect": rect,
                "work": list(rect),
                "width": rect[2] - rect[0],
                "height": rect[3] - rect[1],
                "dpi": dpi,
                "scale": round(dpi / 96.0, 3),
            })
        if not out:
            return None
        return sorted(out, key=lambda m: (not m["primary"], m["rect"][0]))
    except Exception:
        return None


def virtual_screen() -> tuple[int, int, int, int]:
    """返回所有显示器拼成的虚拟桌面 (x, y, w, h)，用于覆盖全部屏幕。"""
    sim = simulated_monitors()
    if sim:
        left = min(m["rect"][0] for m in sim)
        top = min(m["rect"][1] for m in sim)
        right = max(m["rect"][2] for m in sim)
        bottom = max(m["rect"][3] for m in sim)
        return left, top, right - left, bottom - top
    u = ctypes.windll.user32
    x = u.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
    y = u.GetSystemMetrics(77)   # SM_YVIRTUALSCREEN
    w = u.GetSystemMetrics(78)   # SM_CXVIRTUALSCREEN
    h = u.GetSystemMetrics(79)   # SM_CYVIRTUALSCREEN
    if w <= 0 or h <= 0:
        w, h = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        x = y = 0
    return int(x), int(y), int(w), int(h)


def root_hwnd(widget) -> int:
    import win32gui

    hwnd = widget.winfo_id()
    top = win32gui.GetAncestor(hwnd, 2)  # GA_ROOT
    return top or hwnd


def demote_window(hwnd: int) -> None:
    """强制取消置顶（HWND_NOTOPMOST）。

    测试阶段不再把界面压在所有程序之上：置顶会挡住用户正常操作、阻断 Alt+Tab。
    这个函数只做「降级」，任何时候调用都不会重新置顶。
    """
    import win32con
    import win32gui

    try:
        win32gui.SetWindowPos(hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0,
                              win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
    except Exception:
        pass


def is_topmost(hwnd: int) -> bool:
    """窗口当前是否带 WS_EX_TOPMOST（验收断言用：必须为 False）。"""
    import win32con
    import win32gui

    try:
        return bool(win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST)
    except Exception:
        return False


def flash_taskbar(hwnd: int, count: int = 3) -> None:
    """任务栏/标题栏闪烁提醒（FLASHW_ALL | FLASHW_TIMERNOFG），**不抢焦点**。

    不置顶之后，提醒靠这条 + 托盘气泡，而不是把窗口拉到最前面。
    """
    if not hwnd:
        return
    try:
        import win32con
        import win32gui

        info = win32gui.FLASHWINFO()
        info.cbSize = ctypes.sizeof(info)
        info.hwnd = hwnd
        info.dwFlags = win32con.FLASHW_ALL | win32con.FLASHW_TIMERNOFG
        info.uCount = max(1, int(count))
        info.dwTimeout = 0
        win32gui.FlashWindowEx(info)
    except Exception:
        pass


def force_foreground(hwnd: int, focus_target: int | None = None) -> None:
    """Win10/11 限制后台程序抢焦点，用 AttachThreadInput 绕过（仅用于本程序自己的窗口）。"""
    u = ctypes.windll.user32
    k = ctypes.windll.kernel32
    try:
        u.ShowWindow(hwnd, 5)  # SW_SHOW
        u.BringWindowToTop(hwnd)
        fg = u.GetForegroundWindow()
        fg_tid = u.GetWindowThreadProcessId(fg, None) if fg else 0
        my_tid = k.GetCurrentThreadId()
        attached = False
        if fg_tid and fg_tid != my_tid:
            attached = bool(u.AttachThreadInput(my_tid, fg_tid, True))
        u.SetForegroundWindow(hwnd)
        if focus_target:
            u.SetFocus(focus_target)
        if attached:
            u.AttachThreadInput(my_tid, fg_tid, False)
    except Exception:
        pass


def foreground_hwnd() -> int:
    return int(ctypes.windll.user32.GetForegroundWindow())


def window_alive(hwnd: int) -> bool:
    """窗口还存不存在（用于打断结束后把前台还给原来的全屏窗口）。"""
    try:
        return bool(hwnd) and bool(ctypes.windll.user32.IsWindow(wintypes.HWND(int(hwnd))))
    except Exception:
        return False


def minimize_window(hwnd: int) -> bool:
    """把窗口最小化到任务栏（SW_MINIMIZE），**不关闭进程、不销毁窗口**。

    「我去学习」用它把浏览器推到后台：用户再点任务栏/Alt-Tab 打开时，
    前台判定会重新命中，宿主据此弹出禁看倒计时页。
    """
    try:
        if not hwnd or not window_alive(hwnd):
            return False
        ctypes.windll.user32.ShowWindow(wintypes.HWND(int(hwnd)), 6)  # SW_MINIMIZE
        return True
    except Exception:
        return False


def restore_window(hwnd: int) -> bool:
    """从最小化恢复（SW_RESTORE）；开发者退出时把浏览器还原给用户。"""
    try:
        if not hwnd or not window_alive(hwnd):
            return False
        ctypes.windll.user32.ShowWindow(wintypes.HWND(int(hwnd)), 9)  # SW_RESTORE
        return True
    except Exception:
        return False


def window_title(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    ctypes.windll.user32.GetWindowTextW(wintypes.HWND(hwnd), buf, 512)
    return buf.value


def visible_window_count_for_pid(pid: int) -> int:
    """当前进程还剩下几个可见顶层窗口（验收用：确认“无残留窗口”）。"""
    import win32gui
    import win32process

    count = [0]

    def _cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return True
        try:
            _, wpid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            return True
        if wpid == pid and win32gui.GetWindowText(hwnd):
            count[0] += 1
        return True

    win32gui.EnumWindows(_cb, None)
    return count[0]


# --------------------------------------------------------------------------- #
# 多显示器 / DPI（验收要断言“全屏层覆盖主屏有效区”，不能靠人眼）
# --------------------------------------------------------------------------- #
class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", ctypes.c_wchar * 32),
    ]


_MONITORENUMPROC = ctypes.WINFUNCTYPE(
    ctypes.c_bool, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
)
MONITORINFOF_PRIMARY = 0x1


def primary_work_area() -> tuple[int, int, int, int]:
    """主屏“有效区”（去掉任务栏后的可用桌面）(x, y, w, h)。"""
    sim = simulated_monitors()
    if sim:
        m = next((x for x in sim if x["primary"]), sim[0])
        r = m["rect"]
        return r[0], r[1], r[2] - r[0], r[3] - r[1]
    u = ctypes.windll.user32
    r = wintypes.RECT()
    if u.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):  # SPI_GETWORKAREA
        return int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top)
    x, y, w, h = virtual_screen()
    return x, y, w, h


def active_point() -> tuple[int, int]:
    """“当前活跃屏”的判定点：优先用鼠标准星，验收可用 TABBIT_GUARD_ACTIVE_POINT 固定。"""
    fixed = os.environ.get("TABBIT_GUARD_ACTIVE_POINT")
    if fixed:
        try:
            x, y = (int(v) for v in fixed.split(","))
            return x, y
        except Exception:
            pass
    pt = wintypes.POINT()
    try:
        ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
        return int(pt.x), int(pt.y)
    except Exception:
        return 0, 0


def overlay_bounds(pref: str = "all") -> tuple[int, int, int, int]:
    """按配置决定覆盖层落在哪：all=整个虚拟桌面；primary=主屏；active=活跃屏。

    返回 (x, y, w, h)；矩形严格等于目标屏的物理矩形，不跨屏。
    """
    mons = monitors()
    if not mons:
        return virtual_screen()
    if pref == "primary":
        m = next((x for x in mons if x["primary"]), mons[0])
    elif pref == "active":
        px, py = active_point()
        m = next((x for x in mons
                  if x["rect"][0] <= px < x["rect"][2] and x["rect"][1] <= py < x["rect"][3]),
                 next((x for x in mons if x["primary"]), mons[0]))
    else:
        left = min(m["rect"][0] for m in mons)
        top = min(m["rect"][1] for m in mons)
        right = max(m["rect"][2] for m in mons)
        bottom = max(m["rect"][3] for m in mons)
        return left, top, right - left, bottom - top
    r = m["rect"]
    return r[0], r[1], r[2] - r[0], r[3] - r[1]


def monitors() -> list[dict]:
    """枚举所有显示器：物理坐标矩形、工作区、是否主屏、有效 DPI。"""
    sim = simulated_monitors()
    if sim:
        return sim
    u = ctypes.windll.user32
    shcore = None
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
    except Exception:
        shcore = None

    out: list[dict] = []

    def _cb(hmon, _hdc, _rect, _data) -> bool:
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not u.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return True
        dpi_x = dpi_y = 96
        if shcore is not None:
            try:
                dx, dy = wintypes.UINT(96), wintypes.UINT(96)
                if shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dx), ctypes.byref(dy)) == 0:
                    dpi_x, dpi_y = int(dx.value), int(dy.value)
            except Exception:
                pass
        m = info.rcMonitor
        w = info.rcWork
        out.append({
            "device": info.szDevice,
            "primary": bool(info.dwFlags & MONITORINFOF_PRIMARY),
            "rect": [int(m.left), int(m.top), int(m.right), int(m.bottom)],
            "work": [int(w.left), int(w.top), int(w.right), int(w.bottom)],
            "width": int(m.right - m.left),
            "height": int(m.bottom - m.top),
            "dpi": dpi_x,
            "scale": round(dpi_x / 96.0, 3),
        })
        return True

    u.EnumDisplayMonitors(None, None, _MONITORENUMPROC(_cb), 0)
    out.sort(key=lambda m: (not m["primary"], m["rect"][0]))
    return out

