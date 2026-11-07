"""浏览器可执行文件发现、拉起与置前（门禁通过后才调用）。"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from .detect import normalize_process_name, sample_processes, sample_windows
from .detect import exe_path as pid_exe

DETACHED = 0x00000008
NO_WINDOW = 0x08000000
CREATE_NEW_GROUP = 0x00000200


def _running_exe(cfg) -> str:
    names = {normalize_process_name(n) for n in cfg.process_names}
    for p in sample_processes():
        if normalize_process_name(p.name) not in names:
            continue
        path = p.exe or pid_exe(p.pid)
        if path and Path(path).is_file():
            return path
    return ""


def _registry_exe() -> str:
    try:
        import winreg

        sub = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Tabbit Browser.exe"
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for view in (0, winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(root, sub, 0, winreg.KEY_READ | view) as key:
                        value = str(winreg.QueryValue(key, None) or "").strip('"')
                        if value and Path(value).is_file():
                            return value
                except OSError:
                    continue
    except Exception:
        pass
    return ""


def _common_dirs() -> str:
    roots = [os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
             os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")]
    patterns = ("Tabbit Browser/Application/Tabbit Browser.exe",
                "*/Application/Tabbit Browser.exe",
                "*/*/Application/Tabbit Browser.exe")
    for root in [r for r in roots if r and Path(r).is_dir()]:
        for pat in patterns:
            try:
                for hit in Path(root).glob(pat):
                    if hit.is_file():
                        return str(hit)
            except OSError:
                continue
    return ""


def find_browser_exe(cfg) -> str:
    """按 配置 → 运行中的进程 → App Paths 注册表 → 常见安装目录 的顺序找。"""
    configured = str(getattr(cfg, "browser_exe", "") or "").strip()
    if configured and Path(configured).is_file():
        return configured
    return _running_exe(cfg) or _registry_exe() or _common_dirs()


def launch(exe: str) -> subprocess.Popen:
    """拉起浏览器；入口进程随后退出，浏览器继续独立运行。"""
    args = [str(exe)]
    extra = os.environ.get("TABBIT_GUARD_LAUNCH_ARGS")  # 仅验收：给替身浏览器传脚本参数
    if extra:
        try:
            parsed = json.loads(extra)
            if isinstance(parsed, list):
                args += [str(v) for v in parsed]
        except Exception:
            pass
    return subprocess.Popen(
        args, cwd=str(Path(exe).parent), close_fds=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=DETACHED | CREATE_NEW_GROUP | NO_WINDOW,
    )


def foreground(cfg) -> bool:
    """浏览器已有可见窗口时只置前，不再问密码。"""
    names = {normalize_process_name(n) for n in cfg.process_names}
    pids = {p.pid for p in sample_processes() if normalize_process_name(p.name) in names}
    if not pids:
        return False
    wins = [w for w in sample_windows() if w.pid in pids and w.visible]
    if not wins:
        return False
    wanted = set(getattr(cfg, "window_classes", []) or [])
    pick = next((w for w in wins if w.cls in wanted), wins[0])
    try:
        from .winutil import force_foreground

        force_foreground(pick.hwnd)
    except Exception:
        pass
    return True
