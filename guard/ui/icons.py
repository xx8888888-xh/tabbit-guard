"""图标资源：托盘图标（随任务栏明暗自动换色）、应用图标、任务栏分组 ID。

图标由视觉同事产出，统一放在 assets/icons/ 下：
  app-icon.ico / app-icon-{16..1024}.png   应用图标（exe、Tk 窗口）
  tray-on-light-{16,24,32,48}.png          近黑 glyph，浅色任务栏用
  tray-on-dark-{16,24,32,48}.png           纯白 glyph，深色任务栏用
"""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path

from PIL import Image

from ..paths import ASSETS_DIR

ICONS_DIR = ASSETS_DIR / "icons"
APP_ICO = ICONS_DIR / "app-icon.ico"
FALLBACK_ICO = ASSETS_DIR / "guard.ico"

TRAY_SIZES = (16, 24, 32, 48)
_THEME_KEY = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
_THEME_VALUE = "SystemUsesLightTheme"


def system_uses_light_theme() -> bool:
    """系统是否使用浅色任务栏（读 HKCU Themes\\Personalize，DWORD）。读不到默认 True。"""
    if sys.platform != "win32":
        return True
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _THEME_KEY) as key:
            value, _ = winreg.QueryValueEx(key, _THEME_VALUE)
        return int(value) != 0
    except Exception:
        return True


def _nearest_size(size: int) -> int:
    """把请求尺寸就近吸附到图标实际提供的档位（16/24/32/48）。"""
    try:
        want = int(size)
    except (TypeError, ValueError):
        return 32
    return min(TRAY_SIZES, key=lambda s: (abs(s - want), s))


def tray_icon(light_taskbar: bool | None = None, size: int = 32) -> Image.Image:
    """返回托盘图标的独立 RGBA 副本。

    light_taskbar=True  -> tray-on-light-*（深色 glyph，衬浅色任务栏）
    light_taskbar=False -> tray-on-dark-*（白色 glyph，衬深色任务栏）
    None 时读取系统设置。size 就近吸附到 {16,24,32,48}；
    对应文件缺失时用同色系其它尺寸缩放；全缺则抛 FileNotFoundError。
    """
    if light_taskbar is None:
        light_taskbar = system_uses_light_theme()
    tone = "light" if light_taskbar else "dark"
    target = _nearest_size(size)
    wanted = ICONS_DIR / f"tray-on-{tone}-{target}.png"
    if wanted.exists():
        with Image.open(wanted) as im:
            return im.convert("RGBA").copy()

    # 缺失兜底：同色系里找最接近的尺寸，缩放成 target
    others = [(abs(s - target), s, ICONS_DIR / f"tray-on-{tone}-{s}.png") for s in TRAY_SIZES]
    sources = sorted((item for item in others if item[2].exists()), key=lambda item: (item[0], item[1]))
    if not sources:
        raise FileNotFoundError(f"托盘图标缺失：{ICONS_DIR}\\tray-on-{tone}-*.png")
    with Image.open(sources[0][2]) as im:
        return im.convert("RGBA").resize((target, target), Image.Resampling.LANCZOS)


def app_icon_path() -> Path:
    """应用图标 .ico：优先新视觉资源，缺失时退回 assets/guard.ico。"""
    if APP_ICO.exists():
        return APP_ICO
    return FALLBACK_ICO


def apply_window_icon(window) -> Path | None:
    """给 Tk 顶层窗口设置图标；任何失败（无 iconbitmap / 已销毁 / 非 Windows）都返回 None。"""
    if sys.platform != "win32":
        return None
    ico = app_icon_path()
    if not ico.exists():
        return None
    try:
        window.iconbitmap(default=str(ico))
        return ico
    except Exception:
        return None


def set_app_user_model_id(app_id: str = "TabbitGuard.WatchGuard.1") -> None:
    """显式设置 AppUserModelID，让任务栏把本程序的窗口归到同一个按钮下。失败静默。"""
    if sys.platform != "win32":
        return
    try:
        shell32 = ctypes.windll.shell32
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass
