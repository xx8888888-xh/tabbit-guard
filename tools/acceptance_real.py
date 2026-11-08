#!/usr/bin/env python3
"""真人节奏验收脚本（只负责判定，不替代人工体验）。

四项待验收结论：
  1. title   窗口尺寸 / 全屏尺寸各显示一次真实打断界面，标题不是乱码
             （能区分「缺字体的方块」和「UTF-8 被按 GBK 解码」）
  2. focus   弹层出现时不抢前台、Alt+Tab 可越过、任务栏闪烁可见
  3. ignore  30 秒无视提醒 → 最小化浏览器 + 进 5 分钟锁，真实时长要对
  4. devexit 右下角开发者退出：点击到进程消失的秒数

设计约束：
  * 默认**不跑任何一项**；必须显式 --item / --all。
  * 每一项独立给出 PASS / FAIL / 不可评(原因)，读不到证据一律「不可评」，绝不折算成 PASS。
  * 阈值不拍脑袋：30 秒、5 分钟、2.5 秒硬退出、0.5s tick 全部从配置或源码常量读取，
    判定容差也由这些常量推导，并在输出里写明来源。
  * Ctrl+C / 超时 / 异常都会走 finally + atexit，清掉本脚本自己启动的覆盖层与进程；
    绝不碰别的会话的窗口（只关闭 PID 属于本脚本进程树的窗口）。
  * 启动前做独占检查：屏幕上已有 TabbitGuardOverlay 窗口就拒绝运行（另一会话可能在跑真机测试）。

用法（Windows，项目根目录）：
  .venv\\Scripts\\python.exe tools\\acceptance_real.py --list
  .venv\\Scripts\\python.exe tools\\acceptance_real.py --dry-run --item title
  .venv\\Scripts\\python.exe tools\\acceptance_real.py --item title
  .venv\\Scripts\\python.exe tools\\acceptance_real.py --item focus
  .venv\\Scripts\\python.exe tools\\acceptance_real.py --item ignore
  .venv\\Scripts\\python.exe tools\\acceptance_real.py --item devexit
  .venv\\Scripts\\python.exe tools\\acceptance_real.py --all --keep-data

  # 真实 20 分钟节奏（不伪造 interrupt）：默认 time_scale=1，想压缩就加 --scale 0.006
  .venv\\Scripts\\python.exe tools\\acceptance_real.py --item title --trigger natural --scale 1

注意：
  * --trigger natural 只在 title 项支持；它走真实计时器，不会调用调试 interrupt 命令。
  * 其余三项使用 IPC 调试打断（同一条 show/ignore 代码路径），不重复另一会话的 20 分钟真人节奏。
  * ignore 项会触发产品自身的托盘气泡通知；若系统开启了通知音，运行前请先关闭系统通知音。
"""
from __future__ import annotations

import argparse
import atexit
import ctypes
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PASS = "PASS"
FAIL = "FAIL"
NE = "不可评"

ITEM_ORDER = ("title", "focus", "ignore", "devexit")
ITEM_LABEL = {
    "title": "1-标题/窗口与全屏",
    "focus": "2-焦点与任务栏",
    "ignore": "3-无视 30 秒与 5 分钟锁",
    "devexit": "4-开发者退出耗时",
}

# 与 guard/render_probe.py 的 PROBE_TITLE 保持一致；导入失败时保留同一字符串。
EXPECTED_TITLE = "先停一下下吧～"
try:
    from guard.render_probe import PROBE_TITLE as _PROBE_TITLE  # noqa: E402
    EXPECTED_TITLE = _PROBE_TITLE
except Exception:  # pragma: no cover - 仅在异常环境触发
    pass

INTERRUPT_SPEC = {
    "theme": "cream",
    "title": EXPECTED_TITLE,
    "minutes": 5,
    "session": 1,
    "stats": {"count": 1, "minutes": 20},
    "extendOptions": [1, 2, 3, 4, 5],
    "remainingSeconds": None,
    "background": "",
    "blur": 6.0,
    "mode": "interrupt",
    "devExit": True,
    "state": "INTERRUPT",
}

TASKBAR_CLASSES = ("Shell_TrayWnd", "Shell_SecondaryTrayWnd")


# --------------------------------------------------------------------------
# 结果与输出
# --------------------------------------------------------------------------
@dataclass
class Check:
    name: str
    status: str
    detail: str
    evidence: dict = field(default_factory=dict)


def emit(check: Check) -> None:
    print(f"[{check.status}] {check.name} | {check.detail}", flush=True)
    if check.evidence:
        try:
            text = json.dumps(check.evidence, ensure_ascii=False, sort_keys=True)
        except Exception:
            text = str(check.evidence)
        print(f"    证据: {text}", flush=True)


def worst_status(checks: list[Check]) -> str:
    if any(c.status == FAIL for c in checks):
        return FAIL
    if any(c.status == NE for c in checks):
        return NE
    return PASS


class NotEvaluable(Exception):
    """读不到证据，只能判「不可评」。"""


# --------------------------------------------------------------------------
# 源码常量（阈值来源）
# --------------------------------------------------------------------------
def _read_source_number(pattern: str) -> float | None:
    try:
        text = (ROOT / "guard" / "app.py").read_text(encoding="utf-8")
    except Exception:
        return None
    m = re.search(pattern, text, re.MULTILINE)
    if not m:
        return None
    try:
        return float(m.group(1))
    except Exception:
        return None


def tick_ms() -> float | None:
    """主循环 tick（app.py 的 TICK_MS）。用于推导计时判定容差。"""
    return _read_source_number(r"^TICK_MS\s*=\s*([0-9.]+)")


def hard_exit_delay() -> float | None:
    """finish_quit 里的 _hard_exit_guard(2.5)：dev_exit 的兜底退出时限。"""
    return _read_source_number(r"_hard_exit_guard\(([0-9.]+)\)")


# --------------------------------------------------------------------------
# Win32 基础
# --------------------------------------------------------------------------
def _set_dpi_aware() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _win32():
    try:
        import win32gui  # noqa: F401
        import win32process  # noqa: F401
        import win32ui  # noqa: F401
        return True
    except Exception:
        return False


def _enum_windows() -> list[dict]:
    if sys.platform != "win32":
        return []
    try:
        import win32gui
        import win32process
    except Exception:
        return []
    out: list[dict] = []

    def cb(hwnd, _):
        try:
            title = win32gui.GetWindowText(hwnd) or ""
            cls = win32gui.GetClassName(hwnd) or ""
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            visible = bool(win32gui.IsWindowVisible(hwnd))
            out.append({"hwnd": int(hwnd), "title": title, "class": cls,
                        "pid": int(pid or 0), "visible": visible})
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return out


def existing_overlay_windows() -> list[dict]:
    return [w for w in _enum_windows()
            if w["visible"] and "TabbitGuardOverlay" in w["title"]]


def _window_pid(hwnd: int) -> int:
    try:
        import win32process
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        return int(pid or 0)
    except Exception:
        return 0


def _find_window(title: str, pid: int) -> int:
    # 本机 .venv\Scripts\python.exe 是启动器，会再拉起一个真正的解释器进程，
    # 于是 subprocess 的 pid 与 tk 窗口实际 pid 不同。先按 pid 精确匹配，
    # 再退回“标题唯一匹配”（本脚本的替身标题是专用串，且在开跑前会清残留）。
    for w in _enum_windows():
        if w["visible"] and w["pid"] == pid and w["title"] == title:
            return w["hwnd"]
    for w in _enum_windows():
        if w["visible"] and w["title"] == title:
            return w["hwnd"]
    return 0


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    kernel32 = ctypes.windll.kernel32
    h = kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = ctypes.c_ulong(0)
        if not kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(h)


def _taskkill(pid: int, tree: bool = True) -> None:
    if not pid or not _pid_alive(pid):
        return
    exe = shutil.which("taskkill")
    if not exe:
        return
    args = [exe, "/F", "/PID", str(int(pid))]
    if tree:
        args.insert(2, "/T")
    try:
        subprocess.run(args, capture_output=True, timeout=8)
    except Exception:
        pass


def _foreground_hwnd() -> int:
    try:
        return int(ctypes.windll.user32.GetForegroundWindow())
    except Exception:
        return 0


def _is_iconic(hwnd: int) -> bool:
    try:
        return bool(ctypes.windll.user32.IsIconic(int(hwnd)))
    except Exception:
        return False


def _taskbar_rect() -> tuple[int, int, int, int] | None:
    if sys.platform != "win32":
        return None
    try:
        import win32gui
    except Exception:
        return None
    for cls in TASKBAR_CLASSES:
        try:
            hwnd = win32gui.FindWindow(cls, None)
        except Exception:
            hwnd = 0
        if not hwnd or not win32gui.IsWindowVisible(hwnd):
            continue
        try:
            l, t, r, b = win32gui.GetWindowRect(hwnd)
        except Exception:
            continue
        if r - l >= 60 and b - t >= 20:
            return int(l), int(t), int(r), int(b)
    return None


def _grab_rect(rect: tuple[int, int, int, int]):
    from PIL import ImageGrab
    return ImageGrab.grab(bbox=rect, all_screens=True).convert("RGB")


def _grab_window(hwnd: int):
    """PrintWindow(PW_RENDERFULLCONTENT)，WebView2 硬件合成画面只能这样抓。"""
    import win32gui
    import win32ui
    from PIL import Image

    if not hwnd:
        raise NotEvaluable("拿不到覆盖层窗口句柄")
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    w, h = r - l, b - t
    if w <= 4 or h <= 4:
        raise NotEvaluable(f"覆盖层窗口尺寸异常: {w}x{h}")
    hdc = win32gui.GetWindowDC(hwnd)
    try:
        mfc = win32ui.CreateDCFromHandle(hdc)
        save = mfc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(mfc, w, h)
        save.SelectObject(bmp)
        ctypes.windll.user32.PrintWindow(hwnd, save.GetSafeHdc(), 2)
        info = bmp.GetInfo()
        bits = bmp.GetBitmapBits(True)
        img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]),
                               bits, "raw", "BGRX", 0, 1).copy()
        save.DeleteDC()
        mfc.DeleteDC()
        win32gui.ReleaseDC(hwnd, hdc)
    except Exception as exc:
        raise NotEvaluable(f"PrintWindow 抓图失败: {type(exc).__name__}: {exc}") from exc
    extrema = img.convert("L").getextrema()
    if extrema == (0, 0):
        raise NotEvaluable("PrintWindow 返回全黑（硬件合成画面未取到）")
    return img


def _diff_stats(a, b, exclude_left: int = 80, exclude_right: int = 140,
                threshold: int = 25):
    """两张同尺寸任务栏截图 -> (变化像素数, 变化区域 bbox)。"""
    from PIL import ImageChops

    w, h = a.size
    left = min(max(0, exclude_left), w - 2)
    right = max(left + 1, w - exclude_right)
    box = (left, 0, right, h)
    aa = a.crop(box)
    bb = b.crop(box)
    diff = ImageChops.difference(aa, bb).convert("L")
    diff = diff.point(lambda v: 255 if v >= threshold else 0)
    count = diff.histogram()[255]
    return int(count), diff.getbbox()


# --------------------------------------------------------------------------
# 会话清理
# --------------------------------------------------------------------------
class Session:
    def __init__(self, work: Path, keep: bool) -> None:
        self.work = Path(work)
        self.keep = keep
        self.procs: list[subprocess.Popen] = []
        self.apps: list["LiveApp"] = []
        self.fakes: list["FakeBrowser"] = []
        self.overlays: list = []
        self.host_pids: set[int] = set()
        self.owned_pids: set[int] = set()
        self.owned_hwnds: set[int] = set()
        self._cleaning = False
        self.evidence_dir = self.work / "evidence"
        self.evidence_dir.mkdir(parents=True, exist_ok=True)

    def add_proc(self, proc: subprocess.Popen) -> None:
        self.procs.append(proc)
        if getattr(proc, "pid", None):
            self.owned_pids.add(int(proc.pid))

    def add_overlay(self, ov) -> None:
        self.overlays.append(ov)
        pid = int(getattr(ov, "host_pid", 0) or 0)
        if pid:
            self.host_pids.add(pid)
            self.owned_pids.add(pid)
        info = getattr(ov, "last_info", None) or {}
        hwnd = int(info.get("hwnd") or 0)
        if hwnd:
            self.owned_hwnds.add(hwnd)

    def note_overlay(self, hwnd: int, pid: int) -> None:
        if hwnd:
            self.owned_hwnds.add(int(hwnd))
        if pid:
            self.host_pids.add(int(pid))
            self.owned_pids.add(int(pid))

    def stop_app(self, app: "LiveApp") -> None:
        try:
            st = app.status(timeout=0.8)
        except Exception:
            st = None
        if st:
            info = (st.get("app") or {}).get("overlay_window") or {}
            self.note_overlay(int(info.get("hwnd") or 0),
                              int((st.get("app") or {}).get("overlay_pid") or 0))
        if app.proc and app.proc.poll() is None:
            _taskkill(app.proc.pid, tree=True)
        try:
            app.proc.wait(timeout=6)
        except Exception:
            pass
        for pid in list(self.host_pids):
            if pid and _pid_alive(pid):
                _taskkill(pid, tree=False)
        if app.log is not None:
            try:
                app.log.close()
            except Exception:
                pass

    def cleanup(self) -> None:
        if self._cleaning:
            return
        self._cleaning = True
        try:
            for ov in reversed(self.overlays):
                try:
                    ov.close()
                except Exception:
                    pass
                try:
                    ov.wait_exit(1.2)
                except Exception:
                    pass
            self.overlays.clear()

            for app in reversed(self.apps):
                try:
                    self.stop_app(app)
                except Exception:
                    pass
            self.apps.clear()

            for fake in reversed(self.fakes):
                try:
                    fake.stop()
                except Exception:
                    pass
            self.fakes.clear()

            for proc in self.procs:
                try:
                    if proc.poll() is None:
                        _taskkill(proc.pid, tree=True)
                except Exception:
                    pass
            self.procs.clear()

            for pid in list(self.host_pids):
                if pid and _pid_alive(pid):
                    _taskkill(pid, tree=False)
            self.host_pids.clear()

            # 只关闭 PID 属于本次脚本的窗口，绝不误关别的会话
            for hwnd in list(self.owned_hwnds):
                if not hwnd:
                    continue
                try:
                    import win32gui
                    if win32gui.IsWindow(hwnd):
                        pid = _window_pid(hwnd)
                        if pid in self.owned_pids:
                            win32gui.PostMessage(hwnd, 0x0010, 0, 0)  # WM_CLOSE
                except Exception:
                    pass
            end = time.monotonic() + 3.0
            while time.monotonic() < end:
                left = [w for w in existing_overlay_windows() if w["pid"] in self.owned_pids]
                if not left:
                    break
                time.sleep(0.15)
        finally:
            self._cleaning = False

    def residual_owned_windows(self) -> list[dict]:
        return [w for w in existing_overlay_windows() if w["pid"] in self.owned_pids]

    def done(self) -> None:
        """单项之间回收运行时资源；保留证据目录与 work 目录。"""
        self.cleanup()


class FakeBrowser:
    TITLE = "TabbitGuardAcceptanceFake"
    CLASS = "TabbitAcceptanceFake"

    def __init__(self, session: Session) -> None:
        self.session = session
        self.proc: subprocess.Popen | None = None
        self.log = None
        self.hwnd = 0

    def start(self) -> int:
        script = ROOT / "tools" / "fake_browser.py"
        if not script.exists():
            raise NotEvaluable(f"缺少替身浏览器脚本: {script}")
        self.log = open(self.session.work / "fake_browser.log", "a", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(script), "--title", self.TITLE,
             "--class", self.CLASS],
            cwd=str(ROOT), stdout=self.log, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8",
        )
        self.session.add_proc(self.proc)
        end = time.monotonic() + 8.0
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise NotEvaluable("替身浏览器进程提前退出（见 fake_browser.log）")
            self.hwnd = _find_window(self.TITLE, self.proc.pid)
            if self.hwnd:
                try:
                    from guard import winutil
                    winutil.force_foreground(self.hwnd)
                except Exception:
                    pass
                time.sleep(0.4)
                return self.hwnd
            time.sleep(0.1)
        raise NotEvaluable("8 秒内没等到替身浏览器窗口")

    def foreground(self) -> bool:
        if not self.hwnd:
            return False
        try:
            from guard import winutil
            winutil.force_foreground(self.hwnd)
        except Exception:
            return False
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            if _foreground_hwnd() == self.hwnd:
                return True
            time.sleep(0.05)
        return False

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            _taskkill(self.proc.pid, tree=True)
            try:
                self.proc.wait(timeout=4)
            except Exception:
                pass
        if self.log is not None:
            try:
                self.log.close()
            except Exception:
                pass


class LiveApp:
    def __init__(self, session: Session, scale: float = 1.0, test_mode: bool = False) -> None:
        self.session = session
        self.scale = float(scale)
        self.test_mode = bool(test_mode)
        self.proc: subprocess.Popen | None = None
        self.log = None

    @property
    def data(self) -> Path:
        return self.session.work

    def write_config(self) -> None:
        from guard.config import Config, save_config
        cfg = Config().normalized()
        cfg.process_names = ["python", "pythonw"]
        # 只认替身浏览器独有的 Tk 类名，避免把别的 Python 窗口当成浏览器
        cfg.window_classes = [FakeBrowser.CLASS]
        cfg.overlay_backend = "web"
        cfg.render_selfcheck = False
        cfg.overlay_topmost = False
        cfg.steal_focus = False
        cfg.dev_exit = True
        cfg.time_scale = self.scale
        save_config(cfg, self.data / "config.json")

    def start(self, timeout: float = 60.0) -> None:
        if not _win32():
            raise NotEvaluable("缺少 pywin32，无法启动真实窗口验收")
        self.write_config()
        self.log = open(self.data / "app.log", "a", encoding="utf-8")
        args = [sys.executable, "-u", str(ROOT / "run.py"), "--hidden",
                "--data-dir", str(self.data)]
        if self.test_mode:
            args.append("--test-mode")
        self.proc = subprocess.Popen(args, cwd=str(ROOT), stdout=self.log,
                                     stderr=subprocess.STDOUT, text=True,
                                     encoding="utf-8")
        self.session.add_proc(self.proc)
        self.session.apps.append(self)
        end = time.monotonic() + timeout
        last_err = ""
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                last_err = self._log_tail()
                raise NotEvaluable(f"Guard 进程提前退出：{last_err}")
            st = self.status(timeout=1.0)
            if st and (st.get("app") or {}).get("running"):
                return
            time.sleep(0.2)
        raise NotEvaluable(f"Guard 启动超时（{timeout:.0f}s）；app.log 尾部：{self._log_tail()}")

    def _log_tail(self, lines: int = 12) -> str:
        try:
            text = (self.data / "app.log").read_text(encoding="utf-8", errors="replace")
            return " / ".join(text.strip().splitlines()[-lines:])[-500:]
        except Exception:
            return ""

    def send(self, cmd: dict, timeout: float = 1.2) -> dict | None:
        from guard.ipc import send_command
        return send_command(self.data, cmd, timeout=timeout)

    def status(self, timeout: float = 1.0) -> dict | None:
        return self.send({"cmd": "status"}, timeout=timeout)

    def wait_status(self, pred, timeout: float, desc: str) -> dict:
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            last = self.status(timeout=1.0)
            if last:
                try:
                    if pred(last):
                        return last
                except Exception:
                    pass
            time.sleep(0.15)
        raise NotEvaluable(f"等待超时（{timeout:.0f}s）：{desc}")

    def interrupt(self, natural: bool = False, scale: float = 1.0) -> tuple[dict, float]:
        """返回 (overlay 状态, 检测到 overlay 的 monotonic 时间)。"""
        if natural:
            from guard.config import load_config
            cfg = load_config(self.data / "config.json")
            timeout = max(20.0, cfg.interval_sec + 8.0)
            # app._handle_command 读的是 cmd["value"]（"present" 是历史笔误，会被忽略成 False，
            # 导致依赖 presence 的计时器永远不触发）。这里改成产品实际识别的字段名。
            self.send({"cmd": "set_presence", "value": True}, timeout=1.0)
            return (self.wait_status(lambda s: bool((s.get("app") or {}).get("overlay")),
                                     timeout, "真实计时器触发打断"), time.monotonic())
        self.send({"cmd": "interrupt"}, timeout=1.0)
        st = self.wait_status(lambda s: bool((s.get("app") or {}).get("overlay")),
                              45.0, "调试打断显示覆盖层")
        return st, time.monotonic()

    def overlay_rect(self, selector: str) -> dict | None:
        rep = self.send({"cmd": "overlay_rect", "selector": selector}, timeout=3.0)
        if not rep or not rep.get("ok"):
            return None
        return rep.get("rect")

    def overlay_metrics(self) -> dict | None:
        rep = self.send({"cmd": "overlay_metrics"}, timeout=3.0)
        if not rep or not rep.get("ok"):
            return None
        return rep.get("metrics")


def _read_events(data: Path) -> list[dict]:
    path = Path(data) / "events.jsonl"
    if not path.exists():
        return []
    out: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if isinstance(ev, dict):
                out.append(ev)
    except Exception:
        return []
    return out


def _wait_event(data: Path, types: tuple[str, ...], since_epoch: float,
                timeout: float, desc: str) -> dict:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for ev in _read_events(data):
            if ev.get("type") in types and float(ev.get("epoch") or 0) >= since_epoch - 0.2:
                return ev
        time.sleep(0.1)
    raise NotEvaluable(f"等待超时（{timeout:.0f}s）：{desc}")


def _max_tick_lag(data: Path, since_epoch: float) -> float:
    lag = 0.0
    for ev in _read_events(data):
        if ev.get("type") == "tick_lag" and float(ev.get("epoch") or 0) >= since_epoch - 0.2:
            try:
                lag = max(lag, float(ev.get("seconds") or 0))
            except Exception:
                pass
    return lag


# --------------------------------------------------------------------------
# 标题判据：文本 + 像素（区分方块字 / GBK 乱码）
# --------------------------------------------------------------------------
def gbk_mojibake(text: str) -> str:
    try:
        return text.encode("utf-8").decode("gbk", errors="replace")
    except Exception:
        return ""


def analyze_title_text(actual: str | None, expected: str) -> tuple[str, str]:
    """返回 (verdict, detail)。verdict: ok / mojibake / mismatch / empty。"""
    if not actual:
        return "empty", "DOM 标题为空，读不到判据"
    if actual == expected:
        return "ok", f"DOM 标题与期望完全一致：{actual!r}"
    mojibake = gbk_mojibake(expected)
    if mojibake and (actual == mojibake or actual.startswith(mojibake[:4])):
        return "mojibake", (f"DOM 标题是「UTF-8 被按 GBK 解码」的产物：{actual!r}"
                            f"（期望 {expected!r}，GBK 错误解码应为 {mojibake!r}）")
    bad_chars = sum(1 for c in actual if c in "鍏堝仠涓€锛鍚э")
    return "mismatch", (f"DOM 标题与期望不符：{actual!r} != {expected!r}"
                        f"（疑似鸟码字符 {bad_chars} 个）")


def _otsu(hist: list[int]) -> int:
    total = sum(hist)
    if total <= 0:
        return 128
    sum_all = sum(i * h for i, h in enumerate(hist))
    w_b = 0
    sum_b = 0.0
    best = 0.0
    best_t = 128
    for t, h in enumerate(hist):
        w_b += h
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += t * h
        m_b = sum_b / w_b
        m_f = (sum_all - sum_b) / w_f
        var = w_b * w_f * (m_b - m_f) ** 2
        if var > best:
            best = var
            best_t = t
    return best_t


def classify_cells(cells: list) -> dict:
    """cells: 每个字的 PIL 'L' 二值图（白=墨）。判断是否所有字都是同一个空心方框。"""
    from PIL import Image

    if len(cells) < 3:
        return {"verdict": "unevaluable", "reason": "可切分的字符单元不足 3 个"}
    masks = []
    for c in cells:
        img = c.convert("L").resize((24, 24), Image.BILINEAR)
        masks.append([1 if img.getpixel((x, y)) >= 110 else 0
                      for y in range(24) for x in range(24)])
    total_ink = sum(sum(m) for m in masks)
    if total_ink <= 0:
        return {"verdict": "blank", "reason": "标题区域没有墨迹"}

    ious = []
    high_pairs = 0
    for i in range(len(masks)):
        for j in range(i + 1, len(masks)):
            a, b = masks[i], masks[j]
            inter = sum(1 for p, q in zip(a, b) if p and q)
            union = sum(1 for p, q in zip(a, b) if p or q)
            iou = (inter / union) if union else 0.0
            ious.append(iou)
            if iou >= 0.62:
                high_pairs += 1
    ious.sort()
    median = ious[len(ious) // 2] if ious else 0.0
    pairs = len(ious)

    border_like = 0
    for m in masks:
        border = sum(1 for y in range(24) for x in range(24)
                     if m[y * 24 + x] and (x < 3 or x >= 21 or y < 3 or y >= 21))
        center = sum(1 for y in range(8, 16) for x in range(8, 16) if m[y * 24 + x])
        border_total = 24 * 24 - 18 * 18
        if border / border_total >= 0.30 and center / 64 <= 0.12:
            border_like += 1

    verdict = "normal"
    reason = "字形彼此不同，不是同一空心方块"
    if pairs and median >= 0.62 and high_pairs >= max(1, pairs // 2):
        verdict = "tofu"
        reason = (f"多字字形几乎完全相同（IoU 中位数 {median:.2f}，"
                  f"{high_pairs}/{pairs} 对高于 0.62），判定为缺字体的方块字")
    elif border_like >= len(masks) * 0.7:
        verdict = "tofu"
        reason = (f"{border_like}/{len(masks)} 个字符是「空心边框 + 空中心」，"
                  "判定为缺字体的方块字")
    return {"verdict": verdict, "reason": reason, "iou_median": round(median, 3),
            "high_pairs": high_pairs, "pairs": pairs, "border_like": border_like}


def analyze_title_pixels(crop, text: str) -> dict:
    """对标题元素截图切分字符单元，并区分方块字 / 正常字形。"""
    from PIL import Image

    if crop.width < 12 or crop.height < 10:
        return {"verdict": "unevaluable", "reason": f"标题截图过小 {crop.size}"}
    gray = crop.convert("L")
    hist = gray.histogram()
    t = _otsu(hist)
    low = sum(hist[:t + 1])
    high = sum(hist[t + 1:])
    if low == 0 or high == 0:
        return {"verdict": "unevaluable", "reason": "标题截图像素几乎同色，无法分离墨迹"}
    if min(low, high) / max(1, low + high) < 0.01:
        return {"verdict": "blank", "reason": "标题区域几乎没有墨迹"}
    ink_is_dark = low < high
    mask = gray.point(lambda v: 255 if ((v <= t) if ink_is_dark else (v > t)) else 0)
    bbox = mask.getbbox()
    if not bbox:
        return {"verdict": "blank", "reason": "标题区域没有墨迹"}
    x0, y0, x1, y1 = bbox
    ink = mask.crop(bbox)
    n = max(1, len(text))
    if (x1 - x0) < n * 3:
        return {"verdict": "unevaluable", "reason": f"标题墨迹宽度 {x1 - x0}px 不足以切 {n} 个字"}
    cells = []
    step = (x1 - x0) / n
    for i in range(n):
        cells.append(ink.crop((int(i * step), 0, int((i + 1) * step), y1 - y0)))
    result = classify_cells(cells)
    result.update({"bbox": [x0, y0, x1, y1], "otsu": t,
                   "ink_ratio": round((low if ink_is_dark else high) / (low + high), 4),
                   "text_len": n})
    return result


def _title_crop_from_window(hwnd: int, rect: dict | None, metrics: dict | None):
    if not rect or not metrics:
        raise NotEvaluable("拿不到标题元素矩形或页面度量")
    scale = float(metrics.get("effective_scale") or metrics.get("dpr") or 1.0)
    x, y, w, h = (float(rect.get(k) or 0) for k in ("x", "y", "w", "h"))
    if w <= 4 or h <= 4:
        raise NotEvaluable(f"标题元素矩形异常: {rect}")
    img = _grab_window(hwnd)
    box = (int(x * scale), int(y * scale),
           int((x + w) * scale), int((y + h) * scale))
    if box[0] < 0 or box[1] < 0 or box[2] > img.width or box[3] > img.height:
        raise NotEvaluable(f"标题元素超出窗口范围: box={box}, window={img.size}")
    if box[2] - box[0] <= 4 or box[3] - box[1] <= 4:
        raise NotEvaluable(f"标题元素尺寸异常: box={box}, window={img.size}")
    return img.crop(box), {"scale": scale, "box": list(box), "window": list(img.size)}


def _save_crop(img, session: Session, name: str) -> str:
    path = session.evidence_dir / f"{name}.png"
    try:
        img.save(path)
        return str(path)
    except Exception:
        return ""


def _title_verdict_from_pixels(crop, text: str, session: Session, tag: str) -> Check:
    try:
        px = analyze_title_pixels(crop, text)
    except NotEvaluable as exc:
        return Check(tag, NE, str(exc))
    except Exception as exc:
        return Check(tag, NE, f"像素判据异常: {type(exc).__name__}: {exc}")
    saved = _save_crop(crop, session, tag.replace("/", "_"))
    name = f"{tag}/像素"
    if px["verdict"] == "tofu":
        return Check(name, FAIL, px.get("reason", "缺字体的方块字"), {**px, "crop": saved})
    if px["verdict"] == "blank":
        return Check(name, FAIL, px.get("reason", "标题区域空白"), {**px, "crop": saved})
    if px["verdict"] != "normal":
        return Check(name, NE, px.get("reason", "像素判据无法判定"), {**px, "crop": saved})
    return Check(name, PASS,
                 f"字形不是方块（IoU 中位数 {px.get('iou_median')}），"
                 f"墨迹占比 {px.get('ink_ratio')}", {**px, "crop": saved})


# --------------------------------------------------------------------------
# 任务栏闪烁观测
# --------------------------------------------------------------------------
class FlashWatcher(threading.Thread):
    """在后台连续抓任务栏条带，只保留帧间差异统计（不囤图）。"""

    def __init__(self, rect: tuple[int, int, int, int], max_sec: float = 35.0) -> None:
        super().__init__(daemon=True)
        self.rect = rect
        self.max_sec = max_sec
        self.records: list[dict] = []
        self.error: str | None = None
        self._stop_evt = threading.Event()
        self._prev = None

    def run(self) -> None:
        end = time.monotonic() + self.max_sec
        try:
            while not self._stop_evt.is_set() and time.monotonic() < end:
                img = _grab_rect(self.rect)
                if self._prev is not None:
                    count, bbox = _diff_stats(self._prev, img)
                    self.records.append({"t": time.monotonic(), "count": count,
                                         "bbox": list(bbox) if bbox else None})
                self._prev = img
                time.sleep(0.12)
        except Exception as exc:  # pragma: no cover - 运行环境相关
            self.error = f"{type(exc).__name__}: {exc}"

    def stop(self) -> None:
        self._stop_evt.set()


def analyze_flash(records: list[dict], baseline_max: int) -> Check:
    """任务栏闪烁：同一小块区域至少发生两次可分辨的反转才算「可见」。"""
    trigger = max(20, int(baseline_max) * 4)
    sig = [r for r in records if r["count"] >= trigger and r.get("bbox")]
    name = "2-焦点与任务栏/任务栏闪烁"
    if not records:
        return Check(name, NE, "没有采集到任务栏帧间差异")
    if not sig:
        return Check(name, FAIL,
                     f"任务栏在观测窗口内无可见变化（阈值 {trigger}px，"
                     f"基线噪声 {baseline_max}px）",
                     {"trigger": trigger, "baseline": baseline_max,
                      "frames": len(records)})
    if len(sig) == 1:
        return Check(name, NE,
                     f"只观测到 1 次变化（{sig[0]['count']}px），可能只是任务栏按钮出现，未证明闪烁",
                     {"trigger": trigger, "baseline": baseline_max,
                      "records": records[-12:]})
    a, b = sig[0]["bbox"], sig[1]["bbox"]
    overlap = (max(0, min(a[2], b[2]) - max(a[0], b[0])) *
               max(0, min(a[3], b[3]) - max(a[1], b[1])))
    if overlap <= 0:
        return Check(name, NE,
                     "多次变化不在同一区域，无法确认是任务栏按钮闪烁",
                     {"trigger": trigger, "bboxes": [a, b],
                      "records": records[-12:]})
    return Check(name, PASS,
                 f"同一任务栏区域出现 {len(sig)} 次可分辨变化"
                 f"（每次≥{trigger}px，基线噪声 {baseline_max}px）",
                 {"trigger": trigger, "baseline": baseline_max,
                  "significant": [{"count": r["count"], "bbox": r["bbox"]}
                                  for r in sig[:6]]})


# --------------------------------------------------------------------------
# 项目 1：标题
# --------------------------------------------------------------------------
def _check_render_mode(mode: str, bounds: tuple[int, int, int, int],
                       session: Session) -> list[Check]:
    tag = f"1-标题/{mode}"
    checks: list[Check] = []
    from guard.ui.web_overlay import WebOverlay

    ov = None
    try:
        ov = WebOverlay(spec=None, bounds=bounds, start_timeout=30.0, on_top=False)
        session.add_overlay(ov)
        ov.show(INTERRUPT_SPEC)
        time.sleep(1.2)  # 入场动画结束再取字形
        state = ov.query_state(timeout=4.0) or {}
        actual = state.get("title")
        verdict, detail = analyze_title_text(actual, EXPECTED_TITLE)
        if verdict == "empty":
            checks.append(Check(f"{tag}/DOM 文本", NE, detail))
        elif verdict != "ok":
            checks.append(Check(f"{tag}/DOM 文本", FAIL, detail))
        else:
            checks.append(Check(f"{tag}/DOM 文本", PASS, detail))

        info = getattr(ov, "last_info", None) or {}
        hwnd = int(info.get("hwnd") or 0)
        rect = ov.element_rect("#title")
        metrics = ov.metrics()
        try:
            crop, meta = _title_crop_from_window(hwnd, rect, metrics)
        except NotEvaluable as exc:
            checks.append(Check(f"{tag}/像素", NE, str(exc)))
        else:
            checks.append(_title_verdict_from_pixels(crop, str(actual or ""), session, tag))
            checks[-1].evidence.update({"bounds": list(bounds), "hwnd": hwnd, **meta})

        checks.append(Check(f"{tag}/窗口属性", PASS if info.get("hwnd") else NE,
                            f"hwnd={info.get('hwnd')} topmost={info.get('topmost')} "
                            f"foreground={info.get('foreground')}"))
        return checks
    except Exception as exc:
        actual = None
        try:
            actual = (ov.query_state(timeout=2.0) or {}).get("title") if ov else None
        except Exception:
            pass
        if actual:
            verdict, detail = analyze_title_text(actual, EXPECTED_TITLE)
            checks.append(Check(tag, FAIL if verdict != "ok" else NE,
                                f"独立渲染宿主失败: {type(exc).__name__}: {exc}；{detail}"))
        else:
            checks.append(Check(tag, NE, f"独立渲染宿主失败: {type(exc).__name__}: {exc}"))
        return checks
    finally:
        if ov is not None:
            try:
                ov.close()
            except Exception:
                pass
            try:
                ov.wait_exit(1.5)
            except Exception:
                pass


def _check_real_interrupt_title(args, session: Session) -> list[Check]:
    tag = "1-标题/真实打断"
    checks: list[Check] = []
    app = LiveApp(session, scale=args.scale, test_mode=bool(args.trigger == "natural"))
    fake = None
    try:
        if args.trigger != "natural":
            fake = FakeBrowser(session)
            session.fakes.append(fake)
            fake.start()
            if not fake.foreground():
                checks.append(Check(f"{tag}/前置", NE, "替身浏览器无法取得前台，真实节奏条件不成立"))
                return checks
        app.start()
        t0 = time.time()
        _st, t_overlay = app.interrupt(natural=(args.trigger == "natural"), scale=args.scale)
        time.sleep(1.2)
        try:
            ev = _wait_event(app.data, ("overlay_title",), t0, 4.0, "overlay_title 事件")
        except NotEvaluable as exc:
            checks.append(Check(f"{tag}/事件", NE, str(exc)))
            return checks
        title = str(ev.get("title") or "")
        path = str(ev.get("path") or "")
        checks.append(Check(f"{tag}/事件", PASS if path == "web" else NE,
                            f"title={title!r} backend={path}"))
        verdict, detail = analyze_title_text(title, EXPECTED_TITLE)
        if verdict == "empty":
            checks.append(Check(f"{tag}/DOM 文本", NE, detail))
        elif verdict != "ok":
            checks.append(Check(f"{tag}/DOM 文本", FAIL, detail))
        else:
            checks.append(Check(f"{tag}/DOM 文本", PASS,
                                f"{detail}（宿主 show 会再次比对 DOM，路径={path}）"))

        fall = [e for e in _read_events(app.data)
                if e.get("type") == "overlay_fallback" and float(e.get("epoch") or 0) >= t0 - 0.2]
        checks.append(Check(f"{tag}/未回退", FAIL if fall else PASS,
                            "出现 overlay_fallback（Web 层不可用）" if fall
                            else "没有 overlay_fallback；Web 层 show 成功"))

        st = app.status() or {}
        info = (st.get("app") or {}).get("overlay_window") or {}
        hwnd = int(info.get("hwnd") or 0)
        rect = app.overlay_rect("#title")
        metrics = app.overlay_metrics()
        try:
            crop, meta = _title_crop_from_window(hwnd, rect, metrics)
        except NotEvaluable as exc:
            checks.append(Check(f"{tag}/像素", NE, str(exc)))
        else:
            checks.append(_title_verdict_from_pixels(crop, title, session, tag))
            checks[-1].evidence.update({"trigger": args.trigger, "hwnd": hwnd,
                                        "t_overlay": round(t_overlay, 3), **meta})
        return checks
    except Exception as exc:
        checks.append(Check(tag, NE, f"真实打断流程失败: {type(exc).__name__}: {exc}"))
        return checks
    finally:
        session.stop_app(app)
        if fake is not None:
            fake.stop()


def item_title(args, session: Session) -> list[Check]:
    if not _win32():
        return [Check(ITEM_LABEL["title"], NE, "缺少 pywin32，无法验收真实窗口")]
    from guard.ui.web_overlay import webview2_version
    if not webview2_version():
        return [Check(ITEM_LABEL["title"], NE, "未检测到 WebView2 Runtime，Web 覆盖层不可用")]
    from guard.render_probe import fullscreen_bounds, window_bounds

    checks: list[Check] = []
    checks.extend(_check_render_mode("窗口模式", window_bounds(), session))
    session.done()
    checks.extend(_check_render_mode("全屏模式", fullscreen_bounds(), session))
    session.done()
    checks.extend(_check_real_interrupt_title(args, session))
    session.done()
    overall = worst_status(checks)
    checks.append(Check(ITEM_LABEL["title"], overall,
                        f"{sum(1 for c in checks if c.status == PASS)}/{len(checks)} 子项通过；"
                        f"窗口/全屏各真实渲染一次，另跑一次真实打断"))
    return checks


# --------------------------------------------------------------------------
# 项目 2：焦点 / Alt+Tab / 任务栏闪烁
# --------------------------------------------------------------------------
def item_focus(args, session: Session) -> list[Check]:
    label = ITEM_LABEL["focus"]
    checks: list[Check] = []
    if not _win32():
        return [Check(label, NE, "缺少 pywin32，无法验收真实窗口")]
    fake = FakeBrowser(session)
    session.fakes.append(fake)
    app = LiveApp(session, scale=args.scale)
    watcher = None
    try:
        fake.start()
        if not fake.foreground():
            return [Check(label, NE, "替身浏览器无法取得前台")]
        app.start()
        st = app.wait_status(
            lambda s: int((s.get("presence") or {}).get("window_hwnd") or 0) == fake.hwnd,
            8.0, "检测到替身浏览器窗口")
        if not (st.get("presence") or {}).get("foreground"):
            return [Check(label, NE, "替身浏览器未处于前台，无法验收不抢前台")]

        tb = _taskbar_rect()
        if not tb:
            return [Check(label, NE, "找不到可见任务栏（可能自动隐藏），无法观测闪烁")]
        time.sleep(0.8)
        baseline_max = 0
        prev = None
        for _ in range(4):
            img = _grab_rect(tb)
            if prev is not None:
                count, _bbox = _diff_stats(prev, img)
                baseline_max = max(baseline_max, count)
            prev = img
            time.sleep(0.12)

        watcher = FlashWatcher(tb)
        watcher.start()
        t_send = time.monotonic()  # 与 FlashWatcher.records 的 monotonic 时间同源
        app.send({"cmd": "interrupt"}, timeout=1.0)
        st = app.wait_status(lambda s: bool((s.get("app") or {}).get("overlay")),
                             45.0, "调试打断显示覆盖层")
        info = (st.get("app") or {}).get("overlay_window") or {}
        hwnd = int(info.get("hwnd") or 0)

        # --- 不抢前台 ---
        fg_now = _foreground_hwnd()
        no_steal = (info.get("foreground") is False and
                    info.get("topmost") is False and
                    fg_now != hwnd)
        checks.append(Check(f"{label}/不抢前台", PASS if no_steal else FAIL,
                            f"shown 记录 topmost={info.get('topmost')} "
                            f"foreground={info.get('foreground')}；"
                            f"当前前台 hwnd={fg_now}，弹层 hwnd={hwnd}",
                            {"topmost": info.get("topmost"),
                             "foreground": info.get("foreground"),
                             "foreground_now": fg_now, "overlay_hwnd": hwnd}))

        # --- Alt+Tab 可越过：非置顶 + 能把前台切回浏览器，弹层仍在 ---
        try:
            from guard import winutil
            winutil.force_foreground(fake.hwnd)
        except Exception:
            pass
        time.sleep(0.35)
        fg_after = _foreground_hwnd()
        st2 = app.status() or {}
        still = bool((st2.get("app") or {}).get("overlay"))
        alt_ok = (info.get("topmost") is False and fg_after == fake.hwnd and still)
        checks.append(Check(f"{label}/Alt+Tab", PASS if alt_ok else NE,
                            f"切前台到浏览器 hwnd={fake.hwnd}，实际前台={fg_after}，"
                            f"弹层仍显示={still}，topmost={info.get('topmost')}",
                            {"expected_fg": fake.hwnd, "actual_fg": fg_after,
                             "overlay_still_visible": still,
                             "topmost": info.get("topmost"),
                             "method": "窗口管理器切换（Alt+Tab 的等价条件）"}))

        # 让闪烁观测跑满 3.5 秒
        time.sleep(3.5)
        watcher.stop()
        watcher.join(timeout=3.0)
        if watcher.error:
            checks.append(Check(f"{label}/任务栏闪烁", NE,
                                f"任务栏截图失败: {watcher.error}"))
        else:
            records = [r for r in watcher.records if r["t"] >= t_send]
            checks.append(analyze_flash(records, baseline_max))
            checks[-1].evidence.update({"taskbar_rect": list(tb),
                                        "baseline_max": baseline_max})

        overall = worst_status(checks)
        checks.append(Check(label, overall,
                            f"{sum(1 for c in checks if c.status == PASS)}/{len(checks)} 子项通过"))
        return checks
    except Exception as exc:
        import traceback
        traceback.print_exc()
        checks.append(Check(label, NE, f"焦点验收失败: {type(exc).__name__}: {exc}"))
        return checks
    finally:
        if watcher is not None:
            watcher.stop()
            try:
                watcher.join(timeout=2.0)
            except Exception:
                pass
        session.stop_app(app)
        fake.stop()


# --------------------------------------------------------------------------
# 项目 3：30 秒无视 -> 最小化 + 5 分钟锁
# --------------------------------------------------------------------------
def item_ignore(args, session: Session) -> list[Check]:
    label = ITEM_LABEL["ignore"]
    checks: list[Check] = []
    if not _win32():
        return [Check(label, NE, "缺少 pywin32，无法验收真实窗口")]
    fake = FakeBrowser(session)
    session.fakes.append(fake)
    app = LiveApp(session, scale=args.scale)
    try:
        fake.start()
        if not fake.foreground():
            return [Check(label, NE, "替身浏览器无法取得前台")]
        app.start()
        if not fake.foreground():
            return [Check(label, NE, "Guard 启动后替身浏览器丢失前台，无视逻辑不会触发")]
        st = app.wait_status(
            lambda s: int((s.get("presence") or {}).get("window_hwnd") or 0) == fake.hwnd
            and bool((s.get("presence") or {}).get("foreground")),
            8.0, "识别到前台的替身浏览器")
        hwnd_detected = int((st.get("presence") or {}).get("window_hwnd") or 0)

        from guard.config import load_config
        cfg = load_config(app.data / "config.json")
        threshold = float(cfg.interrupt_ignore_sec)
        lock_expect = float(cfg.lock_sec)
        tick = tick_ms()
        if tick is None:
            return [Check(label, NE, "无法从 guard/app.py 读取 TICK_MS，计时容差没有依据")]
        tol_base = 2.0 * tick / 1000.0 + 0.2  # 2 个 tick + 采样间隔

        t0 = time.time()
        _st, t_overlay = app.interrupt(natural=False, scale=args.scale)
        try:
            ev = _wait_event(app.data, ("interrupt_ignored",), t0,
                             threshold + tol_base + 8.0, "interrupt_ignored 事件")
        except NotEvaluable as exc:
            preserve = (app.status(timeout=1.0) or {}).get("presence") or {}
            return [Check(label, NE,
                          f"{exc}；期间 presence.foreground={preserve.get('foreground')} "
                          f"（浏览器不在前台就不会触发无视逻辑）")]
        internal = float(ev.get("seconds") or 0)
        ev_threshold = float(ev.get("threshold") or -1)
        lag = _max_tick_lag(app.data, t0)
        tol = tol_base + lag
        checks.append(Check(f"{label}/30 秒阈值", PASS if ev_threshold == threshold else FAIL,
                            f"事件阈值={ev_threshold}，配置 interrupt_ignore_sec={threshold}",
                            {"threshold": threshold, "event_threshold": ev_threshold,
                             "source": "config.json -> Config.interrupt_ignore_sec"}))
        timing_ok = threshold <= internal <= threshold + tol
        checks.append(Check(f"{label}/实测时长", PASS if timing_ok else FAIL,
                            f"内部计时 {internal:.2f}s（阈值 {threshold:.1f}s，"
                            f"容差 ±{tol:.2f}s = 2×TICK_MS({tick:.0f}ms) + 采样 0.20s + "
                            f"实测 tick_lag {lag:.2f}s）",
                            {"internal_seconds": internal, "observed_wall_seconds":
                             round(time.monotonic() - t_overlay, 2),
                             "threshold": threshold, "tolerance": round(tol, 3),
                             "tick_ms": tick, "tick_lag": lag}))

        study = _wait_event(app.data, ("study",), t0, 3.0, "study 事件")
        lock_ok = abs(float(study.get("lock_seconds") or -1) - lock_expect) <= 0.2
        checks.append(Check(f"{label}/5 分钟锁", PASS if lock_ok else FAIL,
                            f"study.lock_seconds={study.get('lock_seconds')}，"
                            f"期望 cfg.lock_sec={lock_expect:.1f}（lock_min×60×time_scale）",
                            {"lock_seconds": study.get("lock_seconds"),
                             "expected": lock_expect,
                             "source": "config.json -> Config.lock_sec"}))

        min_ev = _wait_event(app.data, ("browser_minimize",), t0, 3.0, "browser_minimize 事件")
        min_ok = bool(min_ev.get("ok")) and int(min_ev.get("hwnd") or 0) == hwnd_detected
        iconic = False
        end = time.monotonic() + 2.0
        while time.monotonic() < end:
            iconic = _is_iconic(fake.hwnd)
            if iconic:
                break
            time.sleep(0.1)
        checks.append(Check(f"{label}/最小化浏览器", PASS if (min_ok and iconic) else FAIL,
                            f"事件 ok={min_ev.get('ok')} hwnd={min_ev.get('hwnd')} "
                            f"（检测到的 hwnd={hwnd_detected}），IsIconic={iconic}",
                            {"event_ok": min_ev.get("ok"),
                             "event_hwnd": min_ev.get("hwnd"),
                             "expected_hwnd": hwnd_detected, "is_iconic": iconic}))

        st2 = app.status() or {}
        machine = st2.get("machine") or {}
        phase = machine.get("phase")
        left = float(machine.get("lock_left") or 0)
        lock_live_ok = phase == "locked" and 0 < left <= lock_expect + 0.5
        checks.append(Check(f"{label}/锁状态", PASS if lock_live_ok else FAIL,
                            f"phase={phase} lock_left={left:.1f}s（期望 ≤ {lock_expect:.1f}s）",
                            {"phase": phase, "lock_left": left,
                             "expected_lock": lock_expect}))

        overall = worst_status(checks)
        checks.append(Check(label, overall,
                            f"{sum(1 for c in checks if c.status == PASS)}/{len(checks)} 子项通过；"
                            f"触发方式=IPC 调试打断（同一 ignore 代码路径）"))
        return checks
    except Exception as exc:
        checks.append(Check(label, NE, f"无视验收失败: {type(exc).__name__}: {exc}"))
        return checks
    finally:
        session.stop_app(app)
        fake.stop()


# --------------------------------------------------------------------------
# 项目 4：开发者退出耗时
# --------------------------------------------------------------------------
def item_devexit(args, session: Session) -> list[Check]:
    label = ITEM_LABEL["devexit"]
    checks: list[Check] = []
    if not _win32():
        return [Check(label, NE, "缺少 pywin32，无法验收真实窗口")]
    delay = hard_exit_delay()
    tick = tick_ms()
    if delay is None:
        return [Check(label, NE, "无法从 guard/app.py 读取 _hard_exit_guard(...) 时限")]
    if tick is None:
        return [Check(label, NE, "无法从 guard/app.py 读取 TICK_MS")]
    threshold = delay + 2.0 * tick / 1000.0 + 0.2  # 硬退出兜底 + 2 tick + 采样

    fake = FakeBrowser(session)
    session.fakes.append(fake)
    app = LiveApp(session, scale=args.scale)
    try:
        fake.start()
        if not fake.foreground():
            return [Check(label, NE, "替身浏览器无法取得前台")]
        app.start()
        if not fake.foreground():
            return [Check(label, NE, "Guard 启动后替身浏览器丢失前台，弹层前置条件不成立")]
        _st, _t = app.interrupt(natural=False, scale=args.scale)
        time.sleep(1.0)
        rect = app.overlay_rect("#devExit")
        if not rect:
            return [Check(label, NE, "取不到 #devExit 按钮矩形（页面可能未就绪或后端为 tk）")]
        metrics = app.overlay_metrics() or {}
        w = float(metrics.get("innerWidth") or metrics.get("iw") or 0)
        h = float(metrics.get("innerHeight") or metrics.get("ih") or 0)
        x = float(rect.get("x") or 0)
        y = float(rect.get("y") or 0)
        checks.append(Check(f"{label}/按钮存在", PASS,
                            f"#devExit rect={rect} 视口={w}x{h}",
                            {"rect": rect, "viewport": [w, h]}))
        t0 = time.monotonic()
        app.send({"cmd": "overlay_click", "key": "dev_exit"}, timeout=1.0)
        try:
            _wait_event(app.data, ("dev_exit",), time.time(), 2.0, "dev_exit 事件")
        except NotEvaluable as exc:
            return checks + [Check(label, NE, f"点击后没等到 dev_exit 事件：{exc}")]
        gone = None
        end = time.monotonic() + threshold + 2.0
        while time.monotonic() < end:
            if app.proc.poll() is not None:
                gone = time.monotonic()
                break
            time.sleep(0.02)
        if gone is None:
            checks.append(Check(f"{label}/进程消失", FAIL,
                                f"超过 {threshold + 2.0:.1f}s 仍未退出",
                                {"threshold": threshold}))
        else:
            elapsed = gone - t0
            checks.append(Check(f"{label}/进程消失",
                                PASS if elapsed <= threshold else FAIL,
                                f"点击→进程消失 {elapsed:.3f}s（阈值 {threshold:.2f}s = "
                                f"_hard_exit_guard({delay}) + 2×TICK_MS({tick:.0f}ms) + 0.20s）",
                                {"seconds": round(elapsed, 3), "threshold": threshold,
                                 "hard_exit_delay": delay, "tick_ms": tick,
                                 "source": "guard/app.py finish_quit -> _hard_exit_guard"}))
        evs = _read_events(app.data)
        restore = [e for e in evs if e.get("type") == "dev_exit_restore"]
        if restore:
            checks[-1].evidence["dev_exit_restore_ms"] = restore[-1].get("ms")
        overall = worst_status(checks)
        checks.append(Check(label, overall,
                            f"{sum(1 for c in checks if c.status == PASS)}/{len(checks)} 子项通过；"
                            f"点击方式=Web 页面 #devExit（overlay_click）"))
        return checks
    except Exception as exc:
        checks.append(Check(label, NE, f"开发者退出验收失败: {type(exc).__name__}: {exc}"))
        return checks
    finally:
        session.stop_app(app)
        fake.stop()


RUNNERS = {
    "title": item_title,
    "focus": item_focus,
    "ignore": item_ignore,
    "devexit": item_devexit,
}


# --------------------------------------------------------------------------
# --dry-run：不启动覆盖层，验证参数解析、判据与三态输出
# --------------------------------------------------------------------------
def _dry_run_selftests(session: Session) -> Check:
    problems: list[str] = []
    evidence: dict = {}

    verdict, _ = analyze_title_text(EXPECTED_TITLE, EXPECTED_TITLE)
    evidence["text_exact"] = verdict
    if verdict != "ok":
        problems.append(f"期望串自比对应为 ok，实际 {verdict}")

    moj = gbk_mojibake(EXPECTED_TITLE)
    verdict, detail = analyze_title_text(moj, EXPECTED_TITLE)
    evidence["gbk_variant"] = moj
    evidence["text_mojibake"] = verdict
    if verdict != "mojibake":
        problems.append(f"UTF-8→GBK 样例应判 mojibake，实际 {verdict}: {detail}")

    from PIL import Image, ImageDraw
    box = Image.new("L", (44, 44), 0)
    d = ImageDraw.Draw(box)
    d.rectangle([3, 3, 40, 40], outline=255, width=3)
    tofu_cells = [box.copy() for _ in range(7)]
    result = classify_cells(tofu_cells)
    evidence["tofu_cells"] = result.get("verdict")
    if result.get("verdict") != "tofu":
        problems.append(f"7 个相同空心方块应判 tofu，实际 {result}")

    shapes = []
    for i in range(7):
        im = Image.new("L", (44, 44), 0)
        dd = ImageDraw.Draw(im)
        if i == 0:
            dd.line([8, 8, 36, 36], fill=255, width=3)
        elif i == 1:
            dd.line([36, 8, 8, 36], fill=255, width=3)
        elif i == 2:
            dd.rectangle([6, 6, 38, 38], outline=255, width=2)
        elif i == 3:
            dd.ellipse([8, 8, 34, 34], outline=255, width=2)
        elif i == 4:
            dd.line([22, 6, 22, 38], fill=255, width=3)
        elif i == 5:
            dd.line([6, 22, 38, 22], fill=255, width=3)
        else:
            dd.arc([6, 6, 38, 38], 0, 180, fill=255, width=3)
        shapes.append(im)
    result = classify_cells(shapes)
    evidence["distinct_cells"] = result.get("verdict")
    if result.get("verdict") != "normal":
        problems.append(f"7 个不同字形应判 normal，实际 {result}")

    blank = Image.new("L", (44, 44), 0)
    result = classify_cells([blank.copy() for _ in range(7)])
    evidence["blank_cells"] = result.get("verdict")
    if result.get("verdict") != "blank":
        problems.append(f"全黑单元应判 blank，实际 {result}")

    # 闪烁判据的三态
    ok_records = [
        {"t": 0.0, "count": 3, "bbox": [10, 10, 40, 40]},
        {"t": 0.1, "count": 45, "bbox": [100, 5, 180, 35]},
        {"t": 0.2, "count": 4, "bbox": [10, 10, 40, 40]},
        {"t": 0.3, "count": 50, "bbox": [100, 5, 180, 35]},
        {"t": 0.4, "count": 40, "bbox": [100, 5, 180, 35]},
    ]
    c = analyze_flash(ok_records, baseline_max=4)
    evidence["flash_blink"] = c.status
    if c.status != PASS:
        problems.append(f"模拟闪烁应 PASS，实际 {c.status}: {c.detail}")
    static = [{"t": i / 10, "count": 3, "bbox": [10, 10, 40, 40]} for i in range(6)]
    static.append({"t": 0.6, "count": 44, "bbox": [100, 5, 180, 35]})
    c = analyze_flash(static, baseline_max=3)
    evidence["flash_one_change"] = c.status
    if c.status != NE:
        problems.append(f"只有一次变化应判不可评，实际 {c.status}")
    none = [{"t": i / 10, "count": 3, "bbox": None} for i in range(6)]
    c = analyze_flash(none, baseline_max=3)
    evidence["flash_none"] = c.status
    if c.status != FAIL:
        problems.append(f"完全没有变化应判 FAIL，实际 {c.status}")

    return Check("dry-run/判据自检", PASS if not problems else FAIL,
                 "文本/方块字/正常字形/空白/闪烁三态全部通过" if not problems
                 else "；".join(problems), evidence)


def _print_sample_states() -> None:
    print("三态输出格式自检（合成样例，不代表真实验收结论）：")
    emit(Check("样例/正常", PASS, "合成：读写都成功、阈值内"))
    emit(Check("样例/乱码", FAIL, "合成：UTF-8 被按 GBK 解码"))
    emit(Check("样例/缺证据", NE, "合成：抓图像失败，读不到判据"))


def _dry_run(args, session: Session) -> int:
    print("== 参数解析 ==")
    print(f"items={args.items} trigger={args.trigger} scale={args.scale} "
          f"dry_run={args.dry_run} keep_data={args.keep_data}")
    checks: list[Check] = []
    tck = tick_ms()
    hard = hard_exit_delay()
    checks.append(Check("dry-run/阈值来源", PASS if (tck is not None and hard is not None) else FAIL,
                        f"TICK_MS={tck}（guard/app.py），_hard_exit_guard={hard}（guard/app.py finish_quit）",
                        {"tick_ms": tck, "hard_exit_delay": hard}))

    overlaps = existing_overlay_windows()
    checks.append(Check("dry-run/独占预检",
                        NE if overlaps else PASS,
                        (f"发现已有覆盖层窗口 {len(overlaps)} 个：" +
                         ", ".join(f"hwnd={w['hwnd']} pid={w['pid']} title={w['title']!r}"
                                   for w in overlaps[:3]) +
                         "（dry-run 不启动覆盖层，仅提示；真实运行会拒绝）")
                        if overlaps else "当前没有其他覆盖层窗口，真实运行可独占启动",
                        {"overlays": overlaps[:5]}))
    checks.append(_dry_run_selftests(session))

    for item in args.items:
        checks.append(Check(ITEM_LABEL[item], NE,
                            "dry-run 未启动覆盖层/Guard 进程，未执行真实判定"))

    for c in checks:
        emit(c)
    _print_sample_states()
    return 0 if not any(c.status == FAIL for c in checks) else 1


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="TabbitGuard 真实节奏验收（默认不跑任何项；显式 --item/--all）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="项：title / focus / ignore / devexit；--list 看用法")
    p.add_argument("--item", action="append", choices=ITEM_ORDER, default=None,
                   help="只跑指定项，可重复；默认不跑")
    p.add_argument("--all", action="store_true", help="显式跑全部四项")
    p.add_argument("--list", action="store_true", help="只打印项说明与用法")
    p.add_argument("--dry-run", action="store_true",
                   help="不启动覆盖层，只验证参数解析、判据自检与三态输出格式")
    p.add_argument("--trigger", choices=("ipc", "natural"), default="ipc",
                   help="title 项的打断方式：ipc=调试命令（默认），natural=真实计时器")
    p.add_argument("--scale", type=float, default=1.0,
                   help="time_scale（默认 1.0 真实时间；压缩节奏可用 0.006）")
    p.add_argument("--keep-data", action="store_true",
                   help="保留临时数据/证据目录并打印路径")
    p.add_argument("--data-dir", default="", help="指定工作目录（默认临时目录）")
    args = p.parse_args(argv)
    items = list(args.item or [])
    if args.all:
        for it in ITEM_ORDER:
            if it not in items:
                items.append(it)
    args.items = [it for it in ITEM_ORDER if it in items]
    return args


def _print_list() -> None:
    print("四项：")
    print("  title    窗口尺寸/全屏尺寸各真实渲染一次打断界面 + 一次真实打断；"
          "DOM 文本比对 + 像素字形（区分方块字 / GBK 乱码）")
    print("  focus    不抢前台（topmost/foreground/shown）+ Alt+Tab 可越过"
          "（切前台到浏览器且弹层仍在）+ 任务栏闪烁像素观测")
    print("  ignore   30 秒无视 -> browser_minimize + 5 分钟锁；阈值来自 config.json")
    print("  devexit  Web 页面 #devExit 点击 -> 进程消失秒数；阈值来自 _hard_exit_guard")
    print()
    print("示例：")
    print(r"  .venv\Scripts\python.exe tools\acceptance_real.py --list")
    print(r"  .venv\Scripts\python.exe tools\acceptance_real.py --dry-run --item title")
    print(r"  .venv\Scripts\python.exe tools\acceptance_real.py --item focus")
    print(r"  .venv\Scripts\python.exe tools\acceptance_real.py --item title --trigger natural --scale 1")
    print(r"  .venv\Scripts\python.exe tools\acceptance_real.py --all --keep-data")


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    _set_dpi_aware()
    args = parse_args(argv)

    if args.list:
        _print_list()
        return 0
    if not args.items and not args.dry_run:
        print("默认不跑任何项。请显式指定 --item <title|focus|ignore|devexit> 或 --all。")
        _print_list()
        return 2
    if args.dry_run and not args.items:
        args.items = list(ITEM_ORDER)  # dry-run 只打印「未执行」，不启动任何东西

    if args.data_dir:
        work = Path(args.data_dir).expanduser().resolve()
        work.mkdir(parents=True, exist_ok=True)
    else:
        work = Path(tempfile.mkdtemp(prefix="tabbit_accept_"))
    session = Session(work, keep=bool(args.keep_data))
    atexit.register(session.cleanup)

    def _sig(signum, _frame):
        raise KeyboardInterrupt(f"signal {signum}")

    for name in ("SIGINT", "SIGTERM"):
        try:
            signal.signal(getattr(signal, name), _sig)
        except Exception:
            pass
    try:
        if hasattr(signal, "SIGBREAK"):
            try:
                signal.signal(signal.SIGBREAK, _sig)
            except Exception:
                pass
    except Exception:
        pass

    try:
        if args.dry_run:
            code = _dry_run(args, session)
        else:
            if args.trigger == "natural" and any(it != "title" for it in args.items):
                print("[提示] --trigger natural 只对 title 生效；"
                      "focus/ignore/devexit 仍走 IPC 调试打断（产品代码同一路径）。",
                      file=sys.stderr, flush=True)
            overlaps = existing_overlay_windows()
            if overlaps:
                emit(Check("预检/独占", NE,
                           "屏幕上已有 TabbitGuardOverlay 窗口，拒绝启动（另一会话可能在跑真机测试）：" +
                           ", ".join(f"hwnd={w['hwnd']} pid={w['pid']}" for w in overlaps[:4]),
                           {"overlays": overlaps[:6]}))
                return 2
            print(f"工作目录: {work}", flush=True)
            all_checks: list[Check] = []
            for item in args.items:
                try:
                    checks = RUNNERS[item](args, session)
                except KeyboardInterrupt:
                    raise
                except NotEvaluable as exc:
                    checks = [Check(ITEM_LABEL[item], NE, str(exc))]
                except Exception as exc:
                    checks = [Check(ITEM_LABEL[item], NE,
                                    f"脚本异常: {type(exc).__name__}: {exc}")]
                    traceback.print_exc()
                for c in checks:
                    emit(c)
                all_checks.extend(checks)
                session.done()
            residual = session.residual_owned_windows()
            if residual:
                emit(Check("清理/覆盖层", FAIL,
                           "本脚本启动的覆盖层仍有残留：" +
                           ", ".join(f"hwnd={w['hwnd']} pid={w['pid']}" for w in residual),
                           {"residual": residual}))
                all_checks.append(Check("清理/覆盖层", FAIL, "存在残留覆盖层"))
            else:
                emit(Check("清理/覆盖层", PASS, "本脚本启动的覆盖层/进程均已清理"))
            overall = worst_status(all_checks)
            emit(Check("总判定", overall,
                       f"{sum(1 for c in all_checks if c.status == PASS)}/{len(all_checks)} 通过；"
                       f"任何单项 FAIL 即整体 FAIL，任何不可评都不会被折成 PASS"))
            if overall == FAIL:
                code = 1
            elif overall == NE:
                code = 2
            else:
                code = 0
        return code
    except KeyboardInterrupt:
        emit(Check("运行", NE, "收到 Ctrl+C/终止信号，已清理本脚本启动的覆盖层与进程"))
        return 130
    finally:
        session.cleanup()
        residual = session.residual_owned_windows()
        if residual:
            print(f"[{NE}] 清理/收尾 | 仍有本脚本进程的窗口残留："
                  f"{', '.join(str(w['hwnd']) for w in residual)}", flush=True)
        if args.keep_data:
            print(f"证据/日志保留在: {work}", flush=True)
        else:
            try:
                shutil.rmtree(work, ignore_errors=True)
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
