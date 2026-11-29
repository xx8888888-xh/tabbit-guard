"""系统托盘（pystray，LGPLv3）。菜单回调只入队，由 Tk 主线程执行。"""
from __future__ import annotations

import threading

from PIL import Image, ImageDraw


def _tray_image(light_taskbar: bool | None = None, size: int = 32) -> Image.Image:
    """优先用视觉交付的真实图标（浅色任务栏→深色 glyph，深色→白色 glyph）；
    资源缺失时才用 Pillow 画的兜底图标。"""
    try:
        from . import icons

        return icons.tray_icon(light_taskbar, size)
    except Exception:
        return _icon_image(size)


def _icon_image(size: int = 64) -> Image.Image:
    from . import theme as T

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse([1, 1, size - 2, size - 2], fill=(255, 246, 238, 255), outline=(255, 126, 107, 255), width=2)
    c = size / 2
    r = size * 0.30
    d.ellipse([c - r, c - r, c + r, c + r], outline=(255, 126, 107, 255), width=max(2, size // 22))
    w = max(2, size // 24)
    d.line([c, c, c, c - r * 0.62], fill=(63, 55, 51, 255), width=w)
    d.line([c, c, c + r * 0.50, c + r * 0.22], fill=(63, 55, 51, 255), width=w)
    d.ellipse([c - w, c - w, c + w, c + w], fill=(63, 55, 51, 255))
    T_HEART = (255, 150, 140, 255)
    d.polygon([(size * 0.78, size * 0.24), (size * 0.72, size * 0.17), (size * 0.86, size * 0.17)], fill=T_HEART)
    return img


class Tray:
    def __init__(self, app) -> None:
        self.app = app
        self.icon = None
        self._thread = None

    def start(self) -> None:
        import pystray
        from pystray import Menu, MenuItem

        report = getattr(self.app, "selfcheck", None) or {}
        status_line = "自检：" + (report.get("summary") or "未运行")
        menu = Menu(
            MenuItem(status_line, None, enabled=False),
            # 收起窗口后这里必须让用户一眼确认“程序没退出、还在拦”。
            MenuItem("状态：仍在守护（后台计时/拦截）", None, enabled=False),
            Menu.SEPARATOR,
            # 恢复入口：点开右上角叉/误关提醒后，一眼能从托盘把“现在这条限制”拿回来。
            # 双击托盘图标 = 这一项（pystray 的 default 动作）。
            MenuItem("显示当前提醒页（还剩多久）",
                     lambda: self.app.commands.put({"cmd": "show_overlay"}),
                     default=True),
            MenuItem("今日汇总（今天看了多久）", lambda: self.app.commands.put({"cmd": "summary"}),
                     enabled=lambda item: True),
            MenuItem("打开控制面板", lambda: self.app.commands.put({"cmd": "panel"}),
                     enabled=lambda item: True),
            MenuItem("右边缘状态窗（鼠标碰边弹出）",
                     lambda: self.app.commands.put({"cmd": "toggle_status_window"}),
                     checked=lambda item: bool(getattr(self.app, "status_window_armed", False))),
            MenuItem("设置…（观看时长 / 休息 / 背景）",
                     lambda: self.app.commands.put({"cmd": "settings"}),
                     enabled=lambda item: True),
            MenuItem("立即打断一次", lambda: self.app.commands.put({"cmd": "interrupt"}),
                     enabled=lambda item: True),
            MenuItem("选择背景图片…", lambda: self.app.commands.put({"cmd": "choose_background"})),
            MenuItem("导出诊断包…", lambda: self.app.commands.put({"cmd": "export_diagnostics"})),
            Menu.SEPARATOR,
            MenuItem("退出程序（需先回答 3 个问题）", lambda: self.app.commands.put({"cmd": "quit"}))
        )
        self.icon = pystray.Icon(
            "tabbit_guard", _tray_image(None, 32),
            "Tabbit Guard · 仍在守护（双击看当前提醒）", menu)
        self._thread = threading.Thread(target=self.icon.run, name="tray", daemon=True)
        self._thread.start()

    def set_light_taskbar(self, light_taskbar: bool) -> None:
        """系统浅/深色切换后跟随换图标（失败静默，不影响主功能）。"""
        if self.icon is None:
            return
        try:
            self.icon.icon = _tray_image(bool(light_taskbar), 32)
        except Exception:
            pass

    def notify(self, title: str, message: str) -> None:
        if self.icon is not None:
            try:
                self.icon.notify(message, title)
            except Exception:
                pass

    def set_title(self, text: str) -> None:
        """托盘悬停文字：禁看期间显示“仍在守护 + 还剩多久”，避免“以为已经退出了”。

        主程序把非禁看期的标题复位成“Tabbit Guard”时也补上“仍在守护”：
        窗口收起后托盘是用户唯一能确认程序没退出的地方，标题不能只说名字。
        """
        if self.icon is not None:
            text = str(text)
            if text.strip() == "Tabbit Guard":
                text = "Tabbit Guard · 仍在守护（双击看当前提醒）"
            try:
                self.icon.title = text
            except Exception:
                pass

    def stop(self) -> None:
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
