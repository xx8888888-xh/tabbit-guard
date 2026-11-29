"""常驻的小状态窗：随时可开可关，不置顶、不抢焦点、不进任务栏图标流。

- 观看期显示“距离强制休息 mm:ss”；
- 休息/等选择/浏览器不在前台时显示当前状态；
- 底部一行是今天的累计观看（只读）。
"""
from __future__ import annotations

import tkinter as tk

from ..status_view import avail_text, status_text
from ..store import human_duration
from . import theme as T

BG = "#FFF8F1"
CARD = "#FFFDFB"
INK = "#%02X%02X%02X" % T.INK
MUTED = "#%02X%02X%02X" % T.MUTED
CORAL = "#%02X%02X%02X" % T.CORAL
FONT = ("Microsoft YaHei UI", 10)
FONT_BIG = ("Microsoft YaHei UI", 17, "bold")
FONT_S = ("Microsoft YaHei UI", 9)
FONT_AVAIL = ("Microsoft YaHei UI", 10, "bold")

W, H = 360, 198


class StatusWindow:
    def __init__(self, root: tk.Misc, app) -> None:
        self.app = app
        self.win = tk.Toplevel(root)
        self.win.title("Tabbit Guard · 状态")
        self.win.configure(bg=BG)
        self.win.resizable(False, False)
        self.win.protocol("WM_DELETE_WINDOW", self.hide)
        self.win.bind("<Escape>", lambda _e: self.hide())
        self._job = None

        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        self.win.geometry(f"{W}x{H}+{max(0, sw - W - 24)}+{max(0, sh - H - 96)}")

        card = tk.Frame(self.win, bg=CARD, highlightbackground="#F0DED2", highlightthickness=1)
        card.pack(fill="both", expand=True, padx=12, pady=12)
        self.lbl_big = tk.Label(card, text="正在读取…", bg=CARD, fg=INK, font=FONT_BIG)
        self.lbl_big.pack(anchor="w", padx=14, pady=(14, 2))
        self.lbl_detail = tk.Label(card, text="", bg=CARD, fg=MUTED, font=FONT,
                                   anchor="w", justify="left", wraplength=W - 52)
        self.lbl_detail.pack(anchor="w", padx=14)
        self.lbl_avail = tk.Label(card, text="", bg=CARD, fg=INK, font=FONT_AVAIL,
                                  anchor="w", justify="left", wraplength=W - 52)
        self.lbl_avail.pack(anchor="w", padx=14, pady=(6, 0))
        self.lbl_footer = tk.Label(card, text="", bg=CARD, fg=MUTED, font=FONT_S, anchor="w")
        self.lbl_footer.pack(anchor="w", padx=14, pady=(6, 0))
        self.win.withdraw()

    # ---- 显隐
    def is_visible(self) -> bool:
        try:
            return bool(self.win.winfo_exists()) and self.win.state() != "withdrawn"
        except tk.TclError:
            return False

    def show(self) -> None:
        try:
            self.win.deiconify()
            self.win.lift()          # 只提到普通层，不置顶、不抢焦点
        except tk.TclError:
            return
        self._refresh()
        self._schedule()

    def hide(self) -> None:
        self._cancel()
        try:
            self.win.withdraw()
        except tk.TclError:
            pass
        try:
            self.app._on_status_window_hidden()
        except Exception:
            pass

    def destroy(self) -> None:
        self._cancel()
        try:
            self.win.destroy()
        except tk.TclError:
            pass

    # ---- 刷新
    def _schedule(self) -> None:
        self._cancel()
        try:
            self._job = self.win.after(500, self._tick)
        except tk.TclError:
            self._job = None

    def _cancel(self) -> None:
        if self._job is not None:
            try:
                self.win.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None

    def _tick(self) -> None:
        if not self.is_visible():
            self._job = None
            return
        self._refresh()
        self._schedule()

    def _refresh(self) -> None:
        try:
            big, detail = status_text(self.app.machine,
                                      paused=bool(getattr(self.app, "paused", False)),
                                      suspended=bool(getattr(self.app, "suspended", False)))
            self.lbl_big.configure(text=big)
            self.lbl_detail.configure(text=detail)
            avail = avail_text(self.app.machine,
                               paused=bool(getattr(self.app, "paused", False)),
                               suspended=bool(getattr(self.app, "suspended", False)))
            self.lbl_avail.configure(text=avail,
                                     fg=CORAL if "还需等待" in avail else INK)
            watched = 0.0
            try:
                watched = float(self.app.status()["today"]["watched_sec"])
            except Exception:
                pass
            self.lbl_footer.configure(text=f"今天累计看了 {human_duration(watched)}")
            counting = self.app.machine.phase.value in ("counting", "extend")
            self.lbl_big.configure(fg=CORAL if counting else INK)
        except tk.TclError:
            self._job = None
