"""开机自启：只写当前用户的 HKCU\\...\\Run，不需要管理员权限。

不做计划任务、不写系统目录；关掉就是删掉这一条注册表值，卸载后也不留残余。
"""
from __future__ import annotations

import os
import sys
import winreg
from pathlib import Path

APP_NAME = "TabbitGuard"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
LEGACY_LNK = Path(os.environ.get("APPDATA") or "") / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "Tabbit Guard.lnk"


def startup_command() -> str:
    """开机自启要执行的命令行（与安装版的 --hidden --auto 一致）。"""
    exe = Path(sys.executable)
    if getattr(sys, "frozen", False):
        return f'"{exe}" --hidden --auto'
    run_py = Path(__file__).resolve().parent.parent / "run.py"
    return f'"{exe}" "{run_py}" --hidden --auto'


def _command_target(command: str) -> str:
    """取出命令里的可执行文件路径（支持带引号/不带引号两种写法）。"""
    s = command.strip()
    if s.startswith('"'):
        end = s.find('"', 1)
        return s[1:end] if end > 0 else s.lstrip('"')
    return s.split(" ", 1)[0]


def is_enabled() -> bool:
    """自启项存在且指向当前程序才算“已开启”。

    升级/换目录后旧值（例如源码版的 .venv\\python.exe）可能仍在注册表里；
    以前只判非空，界面会显示“已开启”但登录实际起不来。
    """
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, APP_NAME)
            value = str(value).strip()
            if not value:
                return False
            expected = _command_target(startup_command())
            actual = _command_target(value)
            try:
                return Path(actual).resolve() == Path(expected).resolve()
            except OSError:
                return actual.lower() == expected.lower()
    except OSError:
        return False


def set_enabled(enabled: bool) -> bool:
    """写入/删除自启项；失败（权限/策略）返回 False，不抛异常。"""
    # 老版本用启动文件夹快捷方式；清掉，避免登录时同时起两份（与 CLI 行为一致）。
    try:
        LEGACY_LNK.unlink()
    except OSError:
        pass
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
