"""入口包装（强制层）：先验密码，再拉起浏览器；守门员不可用时默认不放开。

- 入口层不扫描、不枚举、不终止任何进程，所以不可能误杀浏览器子进程。
- 守门员已经在跑 → 复用；没在跑 → 先起 `--hidden`，起不来就明确提示并放弃（fail-closed）。
- 按住 Shift 启动 = 降级路：只做密码校验，直接拉起浏览器，**不启动守门员**；这条路径同样要验密码。
"""
from __future__ import annotations

import queue
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import launcher
from .config import load_config, save_config
from .gate_store import is_configured, save_password, verify as verify_password
from .ipc import ControlServer, send_command
from .paths import gate_path, is_frozen
from .store import Store

DETACHED = 0x00000008
NO_WINDOW = 0x08000000
CREATE_NEW_GROUP = 0x00000200
AUTH_INSTANCE = "auth_instance.json"
AUTH_PORT_START = 47840
TTL_SEC = 120.0


def _root() -> Path:
    return Path(__file__).resolve().parents[1]


def ensure_guard(data_dir: Path, timeout: float = 30.0) -> tuple[bool, str]:
    """守门员就绪：已在跑就复用；否则拉起 --hidden 并等控制通道应答。"""
    if send_command(data_dir, {"cmd": "status"}, timeout=0.8):
        return True, "already_running"
    if is_frozen():
        cmd = [sys.executable, "--hidden", "--data-dir", str(data_dir)]
        cwd = str(Path(sys.executable).resolve().parent)
    else:
        cmd = [sys.executable, str(_root() / "run.py"), "--hidden", "--data-dir", str(data_dir)]
        cwd = str(_root())
    try:
        subprocess.Popen(cmd, cwd=cwd, close_fds=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=DETACHED | CREATE_NEW_GROUP | NO_WINDOW)
    except Exception as exc:
        return False, f"拉起失败：{type(exc).__name__}: {exc}"
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        if send_command(data_dir, {"cmd": "status"}, timeout=0.5):
            return True, "started"
        time.sleep(0.25)
    return False, "守门员启动后 30 秒内没有响应"


def _error_dialog(title: str, text: str) -> None:
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    try:
        messagebox.showerror(title, text, parent=root)
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def _ask_browser() -> str:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    try:
        path = filedialog.askopenfilename(title="选择 Tabbit Browser.exe",
                                          filetypes=[("可执行文件", "*.exe"), ("全部文件", "*.*")])
    finally:
        try:
            root.destroy()
        except Exception:
            pass
    return path or ""


def run_entry(data_dir: Path, *, test_mode: bool = False, degrade: bool = False) -> int:
    data_dir = Path(data_dir)
    store = Store(data_dir)
    cfg = load_config(store.config_path)
    if not store.config_path.exists():
        save_config(cfg, store.config_path)

    # 浏览器已经有可见窗口：只置前，不重复问
    try:
        if launcher.foreground(cfg):
            store.log("gate_foreground", reason="already_open")
            return 0
    except Exception:
        pass

    exe = launcher.find_browser_exe(cfg)
    if not exe:
        chosen = _ask_browser()
        if not chosen:
            store.log("gate_cancel", reason="no_browser_exe")
            return 0
        exe = chosen
        cfg.browser_exe = chosen
        save_config(cfg, store.config_path)

    gate = gate_path()
    mode = "unlock" if is_configured(gate) else "setup"
    commands: "queue.Queue" = queue.Queue()

    def _handle(cmd: dict) -> dict:
        box: dict = {}
        commands.put((cmd, box))
        deadline = time.monotonic() + 2.0
        while not box and time.monotonic() < deadline:
            time.sleep(0.01)
        return box or {"ok": False, "error": "timeout"}

    server = None
    if test_mode:
        server = ControlServer(_handle, data_dir, port_start=AUTH_PORT_START,
                               port_range=6, instance_name=AUTH_INSTANCE)
        server.start_server()

    note = ""
    if degrade:
        note = "降级模式（按住 Shift）：只校验密码，不启动守门员"
    t0 = time.monotonic()
    result = {"result": "cancel", "reason": "destroyed"}
    acl_info = None
    try:
        from .gate_ui import run_auth

        def _save(pw: str) -> dict:
            return save_password(pw, gate)

        result = run_auth(
            mode=mode,
            verify=lambda pw: verify_password(pw, gate)[0],
            save=_save,
            commands=commands,
            guard_note=note,
        )
        acl_info = (result or {}).get("acl")
    except Exception:
        store.log("gate_error", detail=traceback.format_exc(limit=2)[-400:])
        return 4
    finally:
        if server is not None:
            server.stop()

    if result.get("result") != "ok":
        store.log("gate_cancel", reason=result.get("reason") or "cancel")
        return 0

    dur_ms = int((time.monotonic() - t0) * 1000)
    store.log("gate_ok", duration_ms=dur_ms, mode=result.get("mode") or mode)
    if acl_info:
        store.log("gate_store", acl_ok=bool(acl_info.get("ok")), acl_detail=acl_info.get("detail"),
                  bytes=acl_info.get("bytes"))
        if not acl_info.get("ok"):
            store.log("gate_store_acl_failed", detail=acl_info.get("detail"),
                      raw=str(acl_info.get("raw"))[:200])

    if degrade:
        try:
            launcher.launch(exe)
        except Exception as exc:
            store.log("gate_launch_failed", exe=exe, reason=f"{type(exc).__name__}: {exc}")
            _error_dialog("浏览器没有打开", f"拉起失败：{exc}\n\n可以直接双击浏览器，或改用桌面快捷方式。")
            return 3
        store.log("gate_launch", exe=exe, mode="password_only")
        return 0

    ok, why = ensure_guard(data_dir)
    if not ok:
        store.log("gate_guard_unavailable", reason=why)
        _error_dialog(
            "守门员没有起来，浏览器没有打开",
            "为了不让你绕过守门员裸开浏览器，这次启动已放弃。\n\n"
            "可以这样继续：\n"
            "  1) 先在托盘里启动 Tabbit Guard（或双击 TabbitGuard.exe 后取消密码窗），再点一次快捷方式；\n"
            "  2) 或者按住 Shift 再点快捷方式：只校验密码，直接打开浏览器（不启动守门员）。\n\n"
            f"原因：{why}\n"
            "日志：%APPDATA%\\TabbitGuard\\logs\\guard.log",
        )
        return 3

    send_command(data_dir, {"cmd": "auth_unlock", "exe": exe, "ttl": TTL_SEC}, timeout=0.8)
    try:
        launcher.launch(exe)
    except Exception as exc:
        store.log("gate_launch_failed", exe=exe, reason=f"{type(exc).__name__}: {exc}")
        _error_dialog("浏览器没有打开", f"拉起失败：{exc}")
        return 3
    store.log("gate_launch", exe=exe, mode="guard")
    return 0
