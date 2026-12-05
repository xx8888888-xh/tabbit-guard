"""Windows 小工具：DPI 感知、虚拟桌面尺寸、窗口降级/最小化/抢焦点。"""
from __future__ import annotations

import ctypes
import json
import os
from ctypes import wintypes

# shcore 只在取每屏 DPI 时用；状态窗每 30ms 轮询一次鼠标，不能每次都重新 WinDLL 加载。
_SHCORE = None
_SHCORE_TRIED = False


def _shcore_module():
    global _SHCORE, _SHCORE_TRIED
    if not _SHCORE_TRIED:
        _SHCORE_TRIED = True
        try:
            _SHCORE = ctypes.WinDLL("shcore", use_last_error=True)
        except Exception:
            _SHCORE = None
    return _SHCORE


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


# --------------------------------------------------------------------------- #
# 全屏判定：浏览器是否「独占全屏」（纯只读探测，供提醒通道选择与事件取证）
# --------------------------------------------------------------------------- #
def window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    try:
        import win32gui

        left, top, right, bottom = win32gui.GetWindowRect(int(hwnd))
        return int(left), int(top), int(right), int(bottom)
    except Exception:
        return None


def window_class(hwnd: int) -> str:
    try:
        import win32gui

        return str(win32gui.GetClassName(int(hwnd)) or "")
    except Exception:
        return ""


def z_order_index(hwnd: int) -> int:
    """顶层窗口 z 序：0 = 最上层，数字越大越靠下；找不到返回 -1。"""
    try:
        import win32gui

        order: list[int] = []

        def _cb(h, _extra) -> bool:
            order.append(int(h))
            return True

        win32gui.EnumWindows(_cb, None)
        return order.index(int(hwnd))
    except Exception:
        return -1


def _rect_covers(outer: tuple[int, int, int, int], inner: tuple[int, int, int, int],
                 tol: int = 1) -> bool:
    return (outer[0] <= inner[0] + tol and outer[1] <= inner[1] + tol
            and outer[2] >= inner[2] - tol and outer[3] >= inner[3] - tol)


def _rect_on_some_monitor(rect: tuple[int, int, int, int], mons: list[dict]) -> bool:
    """任务栏自动隐藏时会滑到屏幕外：与任何一块屏都不相交 = 看不到。"""
    for m in mons:
        r = m["rect"]
        if rect[2] > r[0] and rect[0] < r[2] and rect[3] > r[1] and rect[1] < r[3]:
            return True
    return False


def _rect_on_monitor(rect: tuple[int, int, int, int], mon_rect) -> bool:
    """矩形是否落在指定显示器上（用于只检查窗口所在屏的任务栏）。"""
    return (rect[2] > mon_rect[0] and rect[0] < mon_rect[2]
            and rect[3] > mon_rect[1] and rect[1] < mon_rect[3])


def taskbars() -> list[int]:
    """所有任务栏窗口（主屏 + 副屏），用于「任务栏是否可见」判定。"""
    try:
        import win32gui
    except Exception:
        return []
    found: list[int] = []

    def _cb(hwnd, _extra) -> bool:
        try:
            if win32gui.GetClassName(hwnd) in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                found.append(int(hwnd))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:
        return []
    return found


def top_level_windows(window_classes: list[str] | None = None) -> list[dict]:
    """枚举可见顶层窗口（可按类名白名单过滤），供“提醒期间按住浏览器”扫描用。

    返回 [{"hwnd", "class", "pid", "minimized"}]；只读，不动窗口。
    """
    try:
        import win32gui
        import win32process
    except Exception:
        return []
    allowed = set(window_classes or ())
    found: list[dict] = []

    def _cb(hwnd, _extra) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            cls = win32gui.GetClassName(hwnd)
            if allowed and cls not in allowed:
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            return True
        found.append({"hwnd": int(hwnd), "class": cls, "pid": int(pid),
                      "minimized": is_minimized(int(hwnd))})
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:
        return []
    return found


def exclusive_fullscreen_check(hwnd: int, window_classes: list[str] | None) -> dict:
    """独占全屏的三项判定（纯只读，不动任何窗口）。

    返回 {"ok": bool, "reason": str, "hwnd"/"class"/"rect"/"monitor"/"taskbar": 证据}。
    只有在「矩形覆盖整屏 + 类名命中白名单 + 任务栏不可见」三项都确定成立时 ok=True；
    任何一项取不到数据/判断不了，都按“不是独占全屏”处理（ok=False）。
    """
    ev: dict = {"hwnd": int(hwnd or 0), "class": "", "rect": None, "monitor": None,
                "taskbar": None}
    if not hwnd or not window_alive(hwnd):
        return {"ok": False, "reason": "no_window", **ev}

    cls = window_class(hwnd)
    ev["class"] = cls
    if not cls or cls not in set(window_classes or []):
        return {"ok": False, "reason": "class_mismatch", **ev}

    rect = window_rect(hwnd)
    if rect is None:
        return {"ok": False, "reason": "rect_unreadable", **ev}
    ev["rect"] = list(rect)

    mons = monitors()
    if not mons:
        return {"ok": False, "reason": "monitor_unknown", **ev}
    cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
    mon = next((m for m in mons
                if m["rect"][0] <= cx < m["rect"][2] and m["rect"][1] <= cy < m["rect"][3]), None)
    if mon is None:
        return {"ok": False, "reason": "monitor_unknown", **ev}
    ev["monitor"] = list(mon["rect"])
    if not _rect_covers(rect, tuple(mon["rect"])):
        # 最大化窗口只铺到工作区（任务栏还露着），不算独占全屏
        return {"ok": False, "reason": "rect_not_fullscreen", **ev}
    try:
        import win32gui

        # 任务栏自动隐藏时，普通“最大化”窗口的矩形也会铺满整块屏；用窗口状态
        # 把“最大化”排除掉，避免把日常最大化误判成 F11 独占全屏（多响提示音、延迟 Toast）。
        if win32gui.IsZoomed(int(hwnd)):
            return {"ok": False, "reason": "maximized_not_exclusive", **ev}
    except Exception:
        pass

    bars = taskbars()
    if not bars:
        # 枚举不到任务栏（资源管理器异常等）→ 判断不了，按不安全处理
        return {"ok": False, "reason": "taskbar_unknown", **ev}
    z_win = z_order_index(hwnd)
    bars_seen: list[dict] = []
    for bar in bars:
        try:
            import win32gui

            if not win32gui.IsWindowVisible(bar):
                bars_seen.append({"hwnd": bar, "visible": False})
                continue
            brect = window_rect(bar)
            if brect is None:
                return {"ok": False, "reason": "taskbar_unknown", **ev}
            if not _rect_on_monitor(brect, mon["rect"]):
                # 别的显示器上的任务栏不可能盖住本窗口；自动隐藏滑出屏幕的也在这里排除。
                bars_seen.append({"hwnd": bar, "visible": False, "reason": "other_monitor"})
                continue
            if not _rect_covers(rect, brect):
                ev["taskbar"] = bars_seen + [{"hwnd": bar, "visible": True, "covered": False,
                                              "rect": list(brect)}]
                return {"ok": False, "reason": "taskbar_visible", **ev}
            z_bar = z_order_index(bar)
            if z_win < 0 or z_bar < 0:
                return {"ok": False, "reason": "z_unknown", **ev}
            if z_bar < z_win:
                # 任务栏在窗口之上：仍然看得见
                ev["taskbar"] = bars_seen + [{"hwnd": bar, "visible": True, "covered": True,
                                              "rect": list(brect), "above": True}]
                return {"ok": False, "reason": "taskbar_visible", **ev}
            bars_seen.append({"hwnd": bar, "visible": False, "reason": "covered_by_window",
                              "rect": list(brect)})
        except Exception:
            return {"ok": False, "reason": "taskbar_unknown", **ev}
    ev["taskbar"] = bars_seen
    ev["z_window"] = z_win
    return {"ok": True, "reason": "exclusive_fullscreen", **ev}


def flash_taskbar(hwnd: int, count: int = 3) -> None:
    """任务栏/标题栏闪烁（FLASHW_ALL | FLASHW_TIMERNOFG），**不抢焦点**。

    只是辅助；提醒的可见性由“把浏览器最小化并持续按住”保证。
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


def is_minimized(hwnd: int) -> bool:
    """窗口当前是否已经最小化（已经最小化就别再重复 minimize，避免看起来像“一直抢窗口”）。"""
    try:
        return bool(hwnd) and bool(ctypes.windll.user32.IsIconic(wintypes.HWND(int(hwnd))))
    except Exception:
        return False


def minimize_window(hwnd: int) -> bool:
    """把窗口最小化到任务栏（SW_MINIMIZE），**不关闭进程、不销毁窗口**。

    「我去学习」用它把浏览器推到后台：用户再点任务栏/Alt+Tab 打开时，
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


def hide_window(hwnd: int) -> bool:
    """立刻把窗口从屏幕上撤掉（SW_HIDE）；跨进程可用，不销毁、不等待。

    退出路径专用：点了“退出”界面必须马上消失，WebView2 的优雅收尾留给后台。
    """
    try:
        if not hwnd or not window_alive(hwnd):
            return False
        ctypes.windll.user32.ShowWindow(wintypes.HWND(int(hwnd)), 0)  # SW_HIDE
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
    shcore = _shcore_module()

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

