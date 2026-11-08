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
4. **只算前台 + 活跃**：`count_when_unfocused=False` 时，浏览器不在前台不计；
   `idle_sec > idle_max_sec`（默认 90 秒）视为人不在，也不计；但 `media_exempt=True`
   （默认开）时，浏览器有音频在播（WASAPI 峰值 >0.005）仍算在看——否则看视频手不动
   会被判空闲，结果看两小时视频永远不触发打断。最小化默认不计
   （`count_when_minimized=False`）；打开它时不再额外要求“必须在前台”
   （最小化窗口不可能是前台），否则该开关在真实桌面上永远无效。
   “被别的窗口挡住/切到后台”由 `count_when_unfocused` 单独控制。这修的是
   “只看了 6 分钟却报 20 分钟”。
5. **去抖**：调用方按 `focus_debounce_sec`（默认 1.0 秒，2 个 0.5s 采样）连续确认同一状态，
   避免 Alt-Tab 抖动造成秒级碎片。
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
    counts: bool = False           # 是否应该累计时间（前台 + 活跃 + 未最小化）
    detected: bool = False         # 是否「正在使用」（= 有可见窗口）
    window_count: int = 0
    all_minimized: bool = False
    instances: int = 0             # 主进程数（多实例去重口径，只做展示）
    pids: tuple[int, ...] = ()
    title: str = ""
    exe: str = ""
    reason: str = ""
    foreground: bool = True        # 浏览器窗口是否在前台（未知时按“是”处理，避免误停）
    idle_sec: float = 0.0          # 距最后一次键鼠输入的秒数
    active: bool = True            # 用户是否在场（idle_sec ≤ idle_max_sec）
    window_hwnd: int = 0           # 可用于最小化的浏览器窗口句柄

    @property
    def short(self) -> str:
        return "检测到 Tabbit" if self.detected else "未检测到 Tabbit"


def normalize_process_name(name: str) -> str:
    return (name or "").strip().lower().removesuffix(".exe")


def evaluate(
    processes: Iterable[ProcessSample],
    windows: Iterable[WindowSample],
    cfg: Config,
    foreground_pid: int | None = None,
    foreground_hwnd: int | None = None,
    idle_sec: float | None = None,
    media_playing: bool | None = None,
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

    # 前台判定：未知（None）时按“在前台”处理，只有明确不是浏览器才停表
    if foreground_pid is None:
        foreground = True
    else:
        foreground = int(foreground_pid) in match_pids

    idle = 0.0 if idle_sec is None else max(0.0, float(idle_sec))
    media = bool(media_playing) if cfg.media_exempt else False
    active = (idle <= float(cfg.idle_max_sec)) or media

    # 两个开关各管一件事：
    # - count_when_minimized：窗口最小化时也计时。最小化的窗口不可能是前台，
    #   所以打开它时必须同时豁免“必须在前台”，否则这个开关在真实桌面上永远不生效；
    # - count_when_unfocused：窗口被别的窗口挡住/切到后台时也计时。
    focused_ok = True if (cfg.count_when_unfocused or (minimized and cfg.count_when_minimized)) else foreground
    counts = detected and (not minimized or cfg.count_when_minimized) and focused_ok and active

    fg_hwnd = int(foreground_hwnd or 0)
    hwnd = 0
    if fg_hwnd and any(w.hwnd == fg_hwnd for w in wins):
        hwnd = fg_hwnd
    elif wins:
        hwnd = next((w.hwnd for w in wins if not w.minimized), wins[0].hwnd)

    sample = next((w for w in wins if not w.minimized), wins[0] if wins else None)
    if not has_window:
        reason = f"无可见窗口（进程常驻 {len(procs)} 个，其中子进程 {child_count} 个）"
    elif minimized:
        reason = "窗口已最小化"
    elif not foreground:
        reason = "浏览器不在前台"
    elif not active:
        reason = f"无输入 {int(idle)} 秒，按离开处理"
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
        title=(next((w.title for w in wins if w.hwnd == hwnd), "") or (sample.title if sample else "")),
        exe=exe,
        reason=reason,
        foreground=foreground,
        idle_sec=idle,
        active=active,
        window_hwnd=hwnd,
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
    import win32gui
    import win32process

    procs = sample_processes()
    wins = sample_windows()
    names = {normalize_process_name(n) for n in cfg.process_names}
    pids = {p.pid for p in procs if normalize_process_name(p.name) in names}

    fg = int(win32gui.GetForegroundWindow() or 0)
    try:
        root = int(win32gui.GetAncestor(fg, 2)) or fg   # GA_ROOT：只看浏览器根窗口是否在前台
    except Exception:
        root = fg
    try:
        _, fg_pid = win32process.GetWindowThreadProcessId(root)
    except Exception:
        fg_pid = 0

    idle = last_input_idle_sec()
    # 媒体豁免：只在“已经判成空闲”时才去查音频，正常有输入时不额外开销
    media = media_playing(pids) if (cfg.media_exempt and idle > cfg.idle_max_sec) else False
    return evaluate(procs, wins, cfg, foreground_pid=fg_pid, foreground_hwnd=root,
                    idle_sec=idle, media_playing=media)


def media_playing(pids: set[int]) -> bool:
    """浏览器进程是否有音频在播（WASAPI 峰值 > 阈值）。

    pycaw 不是硬依赖：没装时返回 False，并在调用方（status）里标注 media_exempt_ready=False。
    """
    if not pids:
        return False
    try:
        from pycaw.pycaw import AudioUtilities
    except Exception:
        return False
    try:
        for session in AudioUtilities.GetAllSessions():
            proc = getattr(session, "Process", None)
            if proc is None or getattr(proc, "pid", 0) not in pids:
                continue
            meter = session.AudioMeterInformation
            if float(meter.GetPeakValue()) > 0.005:
                return True
    except Exception:
        return False
    return False


def media_exempt_ready() -> bool:
    try:
        import pycaw.pycaw  # noqa: F401
    except Exception:
        return False
    return True


def last_input_idle_sec() -> float:
    """距最后一次键鼠输入的秒数（GetLastInputInfo；不读注册表、无副作用）。"""
    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]

    info = _LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
    if not _user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    elapsed_ms = int(_kernel32.GetTickCount()) - int(info.dwTime)
    if elapsed_ms < 0:
        elapsed_ms += 2 ** 32
    return elapsed_ms / 1000.0


@dataclass
class FakePresenceSource:
    """验收/单测注入的假检测源（不影响真实系统）。"""

    present: bool = False
    window_count: int = 1
    minimized: bool = False
    title: str = "TEDx Talks - YouTube - Tabbit"
    foreground: bool = True
    idle_sec: float = 0.0
    media_playing: bool = False
    # 验收用：允许把假窗口指向一个受控的真实 HWND（如 TabbitAcceptanceFake），
    # 供独占全屏判定读取。默认仍是 1，不改变既有测试行为。
    window_hwnd: int = 1
    _cfg: Config = field(default_factory=Config)

    def poll(self) -> Presence:
        procs = [ProcessSample(pid=4242, name="Tabbit Browser.exe", exe=r"D:\software\Tabbit Browser\Application\Tabbit Browser.exe")]
        if self.present and self.window_count > 1:
            procs += [ProcessSample(pid=4242 + i, name="Tabbit Browser.exe", parent=4242) for i in range(1, self.window_count)]
        wins = [WindowSample(hwnd=self.window_hwnd, pid=4242, title=self.title, cls="Chrome_WidgetWin_1",
                             visible=True, minimized=self.minimized)] * (self.window_count if self.present else 0)
        return evaluate(
            procs if self.present else [],
            wins,
            self._cfg,
            foreground_pid=4242 if self.foreground else 0,
            foreground_hwnd=self.window_hwnd if self.foreground else 0,
            idle_sec=self.idle_sec,
            media_playing=self.media_playing,
        )


class SystemPresenceSource:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def poll(self) -> Presence:
        return detect(self.cfg)
