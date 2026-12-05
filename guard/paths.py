"""应用路径：数据目录、资源目录。所有路径均由代码推导，禁止硬编码绝对路径。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "TabbitGuard"


def is_frozen() -> bool:
    """是否由 PyInstaller 冻结后运行（分发目录里没有 .py / .venv）。"""
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """应用根目录：开发时是仓库根，冻结后是 exe 所在目录。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _assets_root() -> Path:
    """资源目录：优先 exe 同级 assets（分发目录里可见、可替换），其次 PyInstaller 临时目录。"""
    if is_frozen():
        beside = app_root() / "assets"
        if beside.is_dir():
            return beside
        return Path(getattr(sys, "_MEIPASS", app_root())) / "assets"
    return Path(__file__).resolve().parent.parent / "assets"


# 资源目录（字体、图标、打断界面 HTML）
ASSETS_DIR = _assets_root()


def _safe_mkdir(p: Path) -> Path:
    """目录不可写（只读 APPDATA/组策略/权限受限）时退回系统临时目录，而不是启动即崩。"""
    try:
        p.mkdir(parents=True, exist_ok=True)
        return p
    except OSError:
        import tempfile

        fallback = Path(tempfile.gettempdir()) / APP_NAME / p.name
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def data_dir() -> Path:
    """用户数据目录，默认 %APPDATA%\\TabbitGuard，可用环境变量覆盖（测试用）。"""
    override = os.environ.get("TABBIT_GUARD_DATA")
    if override:
        p = Path(override)
    else:
        base = os.environ.get("APPDATA") or str(Path.home())
        p = Path(base) / APP_NAME
    return _safe_mkdir(p)


def gate_path() -> Path:
    """密码摘要文件：%LOCALAPPDATA%\\TabbitGuard\\gate.dat（测试用 TABBIT_GUARD_GATE 覆盖）。

    刻意不放 %APPDATA%\\TabbitGuard（数据目录会被诊断包读取），也不放 exe 同级。
    """
    override = os.environ.get("TABBIT_GUARD_GATE")
    if override:
        p = Path(override)
        _safe_mkdir(p.parent)
        return p
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    p = Path(base) / APP_NAME / "gate.dat"
    _safe_mkdir(p.parent)
    return p


def font_path() -> Path:
    """可爱风字体（站酷快乐体，SIL OFL 1.1）。缺失时退回系统幼圆/微软雅黑。"""
    bundled = ASSETS_DIR / "fonts" / "ZCOOLKuaiLe-Regular.ttf"
    if bundled.exists():
        return bundled
    # 系统兜底：幼圆 -> 微软雅黑
    for cand in (r"C:\Windows\Fonts\SIMYOU.TTF", r"C:\Windows\Fonts\msyh.ttc"):
        if Path(cand).exists():
            return Path(cand)
    return bundled


def logs_dir() -> Path:
    return _safe_mkdir(data_dir() / "logs")
