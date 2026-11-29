"""开机自启：只写当前用户的 HKCU\\...\\Run，不需要管理员权限。

不做计划任务、不写系统目录；关掉就是删掉这一条注册表值，卸载后也不留残余。
"""
from __future__ import annotations

import sys
import winreg
from pathlib import Path

APP_NAME = "TabbitGuard"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def startup_command() -> str:
    """开机自启要执行的命令行（与安装版的 --hidden --auto 一致）。"""
    exe = Path(sys.executable)
    if getattr(sys, "frozen", False):
        return f'"{exe}" --hidden --auto'
    run_py = Path(__file__).resolve().parent.parent / "run.py"
    return f'"{exe}" "{run_py}" --hidden --auto'


def is_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, APP_NAME)
            return bool(str(value).strip())
    except OSError:
        return False


def set_enabled(enabled: bool) -> bool:
    """写入/删除自启项；失败（权限/策略）返回 False，不抛异常。"""
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, startup_command())
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False
