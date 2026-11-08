"""WebView2 全屏层代理（pywebview 宿主子进程）。"""
from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

RUNTIME_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
MIN_HTML_BYTES = 20_000


def resolve_html() -> Path:
    """界面文件位置：默认 assets/guard-screen.html，可用 TABBIT_GUARD_HTML 覆盖（验收用）。"""
    env = os.environ.get("TABBIT_GUARD_HTML")
    if env:
        return Path(env)
    from ..paths import ASSETS_DIR

    return ASSETS_DIR / "guard-screen.html"


def html_problem(path: Path | None = None) -> str:
    """返回空串 = 界面文件可用；否则返回可写日志的原因（缺失/读不了/内容不像本书面）。"""
    p = Path(path) if path else resolve_html()
    if not p.is_file():
        return f"html_missing: {p}"
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return f"html_unreadable: {type(exc).__name__}: {exc}"
    if len(text.encode("utf-8")) < MIN_HTML_BYTES:
        return f"html_corrupt: 体积过小（{len(text)} 字符）"
    if "window.GuardScreen" not in text or 'id="screen"' not in text:
        return "html_corrupt: 缺少 window.GuardScreen / #screen 节点"
    return ""


def webview2_version() -> str:
    """读取已安装的 WebView2 Runtime 版本；空字符串 = 未安装。

    `TABBIT_GUARD_NO_WEBVIEW2=1` 用于验收模拟“运行时缺失”，不改真机状态。
    """
    if os.environ.get("TABBIT_GUARD_NO_WEBVIEW2"):
        return ""
    try:
        import winreg

        for root, path in (
            (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{RUNTIME_GUID}"),
            (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{RUNTIME_GUID}"),
        ):
            try:
                with winreg.OpenKey(root, path) as key:
                    return str(winreg.QueryValueEx(key, "pv")[0])
            except OSError:
                continue
    except Exception:
        pass
    return ""


def _pythonw() -> str:
    exe = Path(sys.executable)
    cand = exe.with_name("pythonw.exe")
    return str(cand if cand.exists() else exe)


def _host_command(html: Path, bounds: tuple[int, int, int, int],
                  on_top: bool = False) -> list[str]:
    """宿主进程启动命令：开发时 pythonw -m，冻结后复用同一个 exe 的 --web-host 入口。

    置顶与否由配置 `overlay_topmost` 决定（默认关）；不置顶时也不抢焦点，
    提醒靠任务栏闪烁。能力保留，只是默认不启用。
    """
    from ..paths import is_frozen

    bounds_arg = ",".join(str(int(x)) for x in bounds)
    top_arg = ["--topmost", "1"] if on_top else []
    if is_frozen():
        return [str(Path(sys.executable).resolve()), "--web-host",
                "--html", str(html), "--bounds", bounds_arg] + top_arg
    return [_pythonw(), "-m", "guard.ui.web_host", "--html", str(html),
            "--bounds", bounds_arg] + top_arg


class WebOverlay:
    """界面是自包含 HTML；按钮、键盘、倒计时都在页面里，宿主只做窗口与桥接。"""

    def __init__(self, spec: dict | None = None, bounds: tuple[int, int, int, int] | None = None,
                 # 25s：到点时这一步在 Tk 主线程上，等太久界面会僵住；
                 # 正常情况下宿主已被预热（提前 45s），这里基本是秒回
                 start_timeout: float = 25.0, env_extra: dict | None = None,
                 on_top: bool = False) -> None:
        from .. import winutil

        if bounds is None:
            bounds = winutil.virtual_screen()
        self.bounds = bounds
        self.on_top = bool(on_top)
        self.html = resolve_html()
        self._events: "queue.Queue[dict]" = queue.Queue()
        self._info: dict = {}
        self._closed = False
        self._lock = threading.Lock()
        from ..paths import app_root

        root = app_root()
        env = dict(os.environ)
        env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
        env.pop("TABBIT_GUARD_DATA", None)
        if env_extra:
            env.update({str(k): str(v) for k, v in env_extra.items()})
        self.proc = subprocess.Popen(
            _host_command(self.html, bounds, on_top=self.on_top),
            cwd=str(root), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=0x08000000,
        )
        threading.Thread(target=self._read_loop, daemon=True).start()
        threading.Thread(target=self._stderr_loop, daemon=True).start()
        t0 = time.monotonic()
        self._webview2 = self._wait_ready(start_timeout)
        print(f"[overlay] 宿主就绪 {time.monotonic() - t0:.1f}s", file=sys.stderr, flush=True)
        if spec:
            self.show(spec)

    # ------------------------------------------------------------------ 进程
    def _stderr_loop(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            line = line.rstrip()
            if line:
                # 宿主的 stderr 是黑屏类故障的唯一线索：写进 guard.log（诊断包会带上）
                logging.getLogger("tabbit.overlay").warning("host: %s", line)

    def _read_loop(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("event") in ("shown", "info"):
                self._info = ev
            self._events.put(ev)
        self._events.put({"event": "exit", "code": self.proc.poll()})

    def _wait_ready(self, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for ev in self._drain(keep=True):
                if ev.get("event") == "ready":
                    return str(ev.get("webview2", ""))
            if self.proc.poll() is not None:
                err = (self.proc.stderr.read() if self.proc.stderr else "") or ""
                raise RuntimeError(f"WebView2 宿主退出：{err[-500:]}")
            time.sleep(0.05)
        self.close()
        poll = self.proc.poll()
        raise RuntimeError(f"WebView2 宿主启动超时（proc.poll={poll}）")

    def _drain(self, keep: bool = False) -> list[dict]:
        out: list[dict] = []
        while True:
            try:
                out.append(self._events.get_nowait())
            except queue.Empty:
                break
        if keep:
            for ev in out:
                self._events.put(ev)
        return out

    def _send(self, payload: dict) -> None:
        if self._closed or self.proc.poll() is not None:
            return
        try:
            with self._lock:
                assert self.proc.stdin is not None
                self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()
        except Exception:
            pass

    # ------------------------------------------------------------------ 场景
    def _prepare(self, spec: dict) -> dict:
        out = dict(spec)
        bg = out.get("background") or ""
        if bg and Path(bg).is_file():
            # 传绝对路径；界面里的 toDisplayUrl() 负责转 file:// 并加载（与 setBackground 的约定一致）
            out["background"] = str(Path(bg).resolve())
        elif bg:
            out["background"] = ""
        return out

    def show(self, spec: dict) -> dict:
        payload = self._prepare(spec)
        payload["visible"] = True
        title = str(payload.get("title") or "")
        # 运行期证据：标题的码点原样落 guard.log（不含整段 HTML），出现乱码时一眼可辨
        logging.getLogger("tabbit.overlay").info(
            "overlay_title=%r path=web utf8_bytes=%d", title, len(title.encode("utf-8")))
        self._send({"cmd": "show", "spec": payload})
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            pending = self._drain(keep=False)
            for ev in pending:
                if ev.get("event") == "shown":
                    self._info = ev
                    for other in pending:
                        if other is not ev:
                            self._events.put(other)
                    return ev
                if ev.get("event") == "error":
                    raise RuntimeError(ev.get("message"))
            for ev in pending:
                self._events.put(ev)
            if self.proc.poll() is not None:
                raise RuntimeError("WebView2 宿主已退出")
            time.sleep(0.02)
        raise RuntimeError("覆盖层显示超时")

    def update_spec(self, spec: dict) -> None:
        self._send({"cmd": "update", "spec": self._prepare(spec)})

    def hide(self) -> None:
        """收起窗口（宿主的去留由主程序决定；本程序默认收起后直接销毁）。"""
        if not self._closed:
            self._send({"cmd": "hide"})

    def set_topmost_seconds(self, seconds: float) -> None:
        """方案 A：让宿主把窗口临时置顶 seconds 秒，到期自动降级（不抢焦点）。"""
        try:
            sec = float(seconds)
        except Exception:
            return
        if sec <= 0:
            return
        self._send({"cmd": "topmost", "seconds": sec})

    # ------------------------------------------------------------------ 交互
    def drain_actions(self) -> list[str]:
        keys: list[str] = []
        for ev in self._drain():
            if ev.get("event") == "action":
                keys.append(str(ev.get("key", "")))
        return keys

    def drain_events(self) -> list[dict]:
        """主程序用这个：既要按钮动作，也要三问答案（answers）等页面事件。"""
        return self._drain()

    def click_button(self, key: str) -> None:
        self._send({"cmd": "click", "key": key})

    def query_state(self, timeout: float = 3.0) -> dict:
        self._send({"cmd": "state"})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for ev in self._drain(keep=True):
                if ev.get("event") == "state":
                    return ev.get("state") or {}
            time.sleep(0.02)
        return {}

    def element_rect(self, selector: str, timeout: float = 4.0) -> dict | None:
        """页面元素在 CSS 坐标系里的矩形（x/y/w/h）；找不到返回 None。"""
        self._send({"cmd": "rect", "selector": selector})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for ev in self._drain(keep=True):
                if ev.get("event") == "rect" and ev.get("selector") == selector:
                    return ev.get("rect")
            time.sleep(0.02)
        return None

    def metrics(self, timeout: float = 4.0) -> dict:
        """真实窗口物理矩形 + 页面 CSS 视口 + devicePixelRatio（DPI 断言用）。"""
        self._send({"cmd": "metrics"})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for ev in self._drain(keep=True):
                if ev.get("event") == "metrics":
                    return ev.get("metrics") or {}
            time.sleep(0.02)
        return {}

    @property
    def last_info(self) -> dict:
        return dict(self._info)

    @property
    def host_pid(self) -> int:
        return int(self.proc.pid)

    @property
    def webview2(self) -> str:
        return self._webview2

    @property
    def alive(self) -> bool:
        return not self._closed and self.proc.poll() is None

    def hide_now(self) -> bool:
        """退出路径：同步把宿主窗口从屏幕上撤掉（SW_HIDE，跨进程、不等待）。

        WebView2 的优雅销毁要 1–2 秒，那段时间窗口还留在屏幕上、点不动，
        用户看到的就是“卡死”。先撤窗口，再让后台去销毁/杀进程。
        """
        from .. import winutil

        hwnd = 0
        try:
            hwnd = int((self._info or {}).get("hwnd") or 0)
        except Exception:
            hwnd = 0
        return winutil.hide_window(hwnd) if hwnd else False

    def kill_now(self) -> None:
        """退出路径：不再等 WebView2 收尾，直接结束宿主进程（数据已落盘）。"""
        self._closed = True
        if self.proc.poll() is None:
            try:
                self.proc.kill()
            except Exception:
                pass

    def close(self) -> None:
        """立即返回（进程在后台收尾），避免阻塞 Tk 主循环造成计时漂移。"""
        if self._closed:
            return
        self._send({"cmd": "close"})
        self._closed = True

        def reap():
            try:
                self.proc.wait(timeout=2.5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass

        threading.Thread(target=reap, daemon=True).start()

    def wait_exit(self, timeout: float = 1.5) -> bool:
        """退出程序前等宿主真正结束；超时就强杀，保证不留残留进程。"""
        try:
            self.proc.wait(timeout=timeout)
            return True
        except Exception:
            try:
                self.proc.kill()
                self.proc.wait(timeout=1.0)  # 等系统真正回收，避免“刚 kill 还显示存活”
            except Exception:
                pass
            return False


def create_web_overlay(cfg, spec: dict | None = None, on_fallback=None) -> object | None:
    """只创建 WebView2 后端：不碰 Tk，可在后台线程调用（冷启动不卡主线程）。

    不可用/失败返回 None，并把原因交给 `on_fallback(reason)`：
    - `html_missing` / `html_unreadable` / `html_corrupt`：界面文件缺失或损坏；
    - `webview2_missing`：运行时没装（或 TABBIT_GUARD_NO_WEBVIEW2=1 模拟）；
    - `webview2_start_failed`：宿主起不来/启动超时。
    """
    from .. import winutil

    if getattr(cfg, "overlay_backend", "web") != "web":
        return None

    def report(reason: str) -> None:
        print(f"[overlay] {reason}，退回 tkinter 静态界面", file=sys.stderr)
        if on_fallback:
            try:
                on_fallback(reason)
            except Exception:
                pass

    problem = html_problem()
    if problem:
        report(problem)
        return None
    if not webview2_version():
        report("webview2_missing")
        return None
    try:
        bounds = winutil.overlay_bounds(getattr(cfg, "overlay_monitor", "all"))
        return WebOverlay(spec or {}, bounds=bounds,
                          on_top=bool(getattr(cfg, "overlay_topmost", False)))
    except Exception as exc:
        report(f"webview2_start_failed: {exc}")
        return None


def create_overlay(root, scene_factory, on_action, cfg, spec: dict | None = None,
                   on_fallback=None) -> object:
    """同步版（主线程调用）：web → tk。"""
    from .. import winutil
    from .overlay import FullscreenOverlay

    bounds = winutil.overlay_bounds(getattr(cfg, "overlay_monitor", "all"))
    if getattr(cfg, "overlay_backend", "web") == "web":
        web = create_web_overlay(cfg, spec, on_fallback=on_fallback)
        if web is not None:
            return web
    return FullscreenOverlay(root, scene_factory(), on_action, bounds=bounds,
                             on_top=bool(getattr(cfg, "overlay_topmost", False)))
