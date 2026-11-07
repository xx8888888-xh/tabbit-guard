"""Tabbit Browser「是否正在使用」检测。

判定口径（`evaluate` 是纯函数，可完全单测）：

1. **进程只做快速预筛**：进程表里存在 `Tabbit Browser.exe`（含 renderer/gpu 子进程）只说明
   浏览器「还活着」。实测：关掉所有窗口后主进程 + 8 个子进程会常驻（1 小时后仍在），
   所以「进程存在」绝不能当成「正在看」——否则会永远停在计时中、永远不打断。
2. **可见窗口才是判据**：该浏览器进程拥有至少一个可见的顶层窗口（类名
   `Chrome_WidgetWin_1`，可配置），才算 `detected=True`。窗口消失（关窗）→ 立刻判 False，
   计时停止；即便进程仍在后台常驻。
3. **多实例去重**：同一台机器开多个 Tabbit 实例/多窗口，`counts` 仍是布尔量，只算一份时间；
   `instances` 只作为探针展示（主进程数 = 父进程不在同一组内的进程数）。
4. **最小化**：默认 `count_when_minimized=True`（继续计时），可配置为 False。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from dataclasses import dataclass, field
from typing import Iterable

from .config import Config


@dataclass(frozen=True)
class ProcessSample:
    pid: int
    name: str
    exe: str = ""
    parent: int = 0


@dataclass(frozen=True)
class WindowSample:
    hwnd: int
    pid: int
    title: str
    cls: str = ""
    visible: bool = True
    minimized: bool = False


@dataclass(frozen=True)
class Presence:
    running: bool = False          # 预筛：同名进程是否存在（含子进程）
    has_window: bool = False       # 判据：是否有可见浏览器窗口
    counts: bool = False           # 是否应该累计时间
    detected: bool = False         # 是否「正在使用」（= 有可见窗口）
    window_count: int = 0
    all_minimized: bool = False
    instances: int = 0             # 主进程数（多实例去重口径，只做展示）
    pids: tuple[int, ...] = ()
    title: str = ""
    exe: str = ""
    reason: str = ""

    @property
    def short(self) -> str:
        return "检测到 Tabbit" if self.detected else "未检测到 Tabbit"


def normalize_process_name(name: str) -> str:
    return (name or "").strip().lower().removesuffix(".exe")


def evaluate(
    processes: Iterable[ProcessSample],
    windows: Iterable[WindowSample],
    cfg: Config,
) -> Presence:
    names = {normalize_process_name(n) for n in cfg.process_names}
    procs = [p for p in processes if normalize_process_name(p.name) in names]
    if not procs:
        return Presence(reason="进程不存在")

    match_pids = {p.pid for p in procs}
    # 多实例去重：主进程 = 父进程不在这组同名进程里的那些（renderer/gpu 都是子进程）
    roots = sorted(p.pid for p in procs if p.parent not in match_pids)
    instances = len(roots) or 1
    # 关窗后常驻的子进程：仅用于展示，不参与判定
    child_count = len(procs) - len(roots)
    exe = next((p.exe for p in procs if p.exe and p.pid in roots), "") or next((p.exe for p in procs if p.exe), "")

    wins = [w for w in windows if w.pid in match_pids and w.visible]
    if cfg.window_classes:
        wanted = set(cfg.window_classes)
        filtered = [w for w in wins if w.cls in wanted]
        if filtered:
            wins = filtered  # 类名过滤命中；若一个都没有，则退回「任意可见窗口」兜底

    has_window = bool(wins)
    detected = has_window if cfg.require_window else True
    minimized = bool(wins) and all(w.minimized for w in wins)
    counts = detected and (not minimized or cfg.count_when_minimized)

    sample = next((w for w in wins if not w.minimized), wins[0] if wins else None)
    if not has_window:
        reason = f"无可见窗口（进程常驻 {len(procs)} 个，其中子进程 {child_count} 个）"
    elif minimized:
        reason = "窗口已最小化"
    else:
        reason = "正常"
    return Presence(
        running=True,
        has_window=has_window,
        counts=counts,
        detected=detected,
        window_count=len(wins),
        all_minimized=minimized,
        instances=instances,
        pids=tuple(sorted(match_pids)),
        title=sample.title if sample else "",
        exe=exe,
        reason=reason,
    )


# --------------------------------------------------------------------------- #
# Windows 实采
# --------------------------------------------------------------------------- #
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32 = ctypes.WinDLL("user32", use_last_error=True)

TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


_kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
_kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
_kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
_kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
_kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
_kernel32.OpenProcess.restype = ctypes.c_void_p
_kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_kernel32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_wchar_p,
                                                 ctypes.POINTER(wt.DWORD)]


def exe_path(pid: int) -> str:
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        _kernel32.CloseHandle(h)


def sample_processes() -> list[ProcessSample]:
    """Toolhelp 快照枚举（~1-3ms，适合 0.5s 轮询；比 psutil 全量遍历更轻）。"""
    snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return []
    out: list[ProcessSample] = []
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = _kernel32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            out.append(ProcessSample(pid=pe.th32ProcessID, name=pe.szExeFile, parent=pe.th32ParentProcessID))
            ok = _kernel32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        _kernel32.CloseHandle(snap)
    return out


def sample_windows() -> list[WindowSample]:
    import win32gui
    import win32process

    out: list[WindowSample] = []

    def _cb(hwnd: int, _extra) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd)
            if not title:
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            out.append(
                WindowSample(
                    hwnd=hwnd,
                    pid=pid,
                    title=title,
                    cls=win32gui.GetClassName(hwnd),
                    visible=True,
                    minimized=bool(win32gui.IsIconic(hwnd)),
                )
            )
        except Exception:
            pass
        return True

    win32gui.EnumWindows(_cb, None)
    return out


def detect(cfg: Config) -> Presence:
    return evaluate(sample_processes(), sample_windows(), cfg)


@dataclass
class FakePresenceSource:
    """验收/单测注入的假检测源（不影响真实系统）。"""

    present: bool = False
    window_count: int = 1
    minimized: bool = False
    title: str = "TEDx Talks - YouTube - Tabbit"
    _cfg: Config = field(default_factory=Config)

    def poll(self) -> Presence:
        procs = [ProcessSample(pid=4242, name="Tabbit Browser.exe", exe=r"D:\software\Tabbit Browser\Application\Tabbit Browser.exe")]
        if self.present and self.window_count > 1:
            procs += [ProcessSample(pid=4242 + i, name="Tabbit Browser.exe", parent=4242) for i in range(1, self.window_count)]
        return evaluate(
            procs if self.present else [],
            [WindowSample(hwnd=1, pid=4242, title=self.title, cls="Chrome_WidgetWin_1",
                          visible=True, minimized=self.minimized)] * (self.window_count if self.present else 0),
            self._cfg,
        )


class SystemPresenceSource:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def poll(self) -> Presence:
        return detect(self.cfg)
