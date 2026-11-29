"""屏幕右下角状态窗：鼠标移到右下角那一块才滑出，移开自动缩回。

- overrideredirect + toolwindow：没有标题栏、不占任务栏、不出现在 Alt+Tab；
- 收起后直接 withdraw，屏幕上不留任何痕迹；
- 每 120ms 看一次鼠标；进入所在屏右下角 HOT_W×HOT_H 的区域滑出，
  离开面板与右下角区域 220ms 后缩回；
- 不置顶、不抢焦点。
"""
from __future__ import annotations

import time
import tkinter as tk

from .. import winutil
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
FONT_TITLE = ("Microsoft YaHei UI", 9)

W, H = 360, 214
HOT_W, HOT_H = 140, 140   # 右下角热区：距右边缘 140px、距下边缘 140px 以内
POLL_MS = 120       # 鼠标轮询
LEAVE_MS = 220      # 离开面板后延迟收起，防手抖
SLIDE_STEP_MS = 14
SLIDE_STEPS = 7


def in_hot_corner(px: int, py: int, rect) -> bool:
    """鼠标是否在屏幕右下角的那一块热区里。"""
    return px >= rect[2] - HOT_W and py >= rect[3] - HOT_H


class StatusWindow:
    def __init__(self, root: tk.Misc, app, *, on_visibility=None) -> None:
        self.app = app
        self.on_visibility = on_visibility
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        try:
            self.win.attributes("-toolwindow", True)   # 不进任务栏 / Alt+Tab
        except tk.TclError:
            pass
        self.win.configure(bg=BG)
        self.win.withdraw()

        card = tk.Frame(self.win, bg=CARD, highlightbackground="#EAD7C9", highlightthickness=1)
        card.pack(fill="both", expand=True, padx=6, pady=6)
        tk.Label(card, text="Tabbit Guard · 状态（鼠标移开自动收起）", bg=CARD, fg=MUTED,
                 font=FONT_TITLE).pack(anchor="w", padx=12, pady=(8, 0))
        self.lbl_big = tk.Label(card, text="正在读取…", bg=CARD, fg=INK, font=FONT_BIG)
        self.lbl_big.pack(anchor="w", padx=12, pady=(2, 0))
        self.lbl_detail = tk.Label(card, text="", bg=CARD, fg=MUTED, font=FONT,
                                   anchor="w", justify="left", wraplength=W - 44)
        self.lbl_detail.pack(anchor="w", padx=12)
        self.lbl_avail = tk.Label(card, text="", bg=CARD, fg=INK, font=FONT_AVAIL,
                                  anchor="w", justify="left", wraplength=W - 44)
        self.lbl_avail.pack(anchor="w", padx=12, pady=(6, 0))
        self.lbl_footer = tk.Label(card, text="", bg=CARD, fg=MUTED, font=FONT_S, anchor="w")
        self.lbl_footer.pack(anchor="w", padx=12, pady=(4, 0))
        self._armed = False
        self._visible = False
        self._hiding = False
        self._mon = None
        self._panel_x = 0
        self._panel_y = 0
        self._poll_job = None
        self._refresh_job = None
        self._slide_job = None
        self._hide_deadline = 0.0

    # ---- 对外
    def arm(self) -> None:
        """启用“碰右边缘弹出”；启用后仍保持隐藏，直到鼠标真的碰到边缘。"""
        self._armed = True
        self._schedule_poll()

    def disarm(self) -> None:
        self._armed = False
        self._cancel_poll()
        self.hide_now(instant=True)

    def is_armed(self) -> bool:
        return self._armed

    def is_visible(self) -> bool:
        try:
            return bool(self.win.winfo_exists()) and self.win.state() != "withdrawn"
        except tk.TclError:
            return False

    def show_now(self) -> None:
        if self._visible and not self._hiding:
            self._refresh()
            return
        px, py = winutil.active_point()
        self._mon = self._monitor_at(px, py)
        rect = self._mon["rect"]
        work = self._mon.get("work") or rect
        self._panel_y = max(rect[1] + 8, work[3] - H - 10)   # 贴右下角，压在任务栏上方
        right = rect[2]
        self._panel_x = right - W
        self._cancel_slide()
        self._hiding = False
        self.win.geometry(f"{W}x{H}+{right}+{self._panel_y}")   # 从屏幕外开始
        self.win.deiconify()
        self.win.lift()
        self._visible = True
        self._notify()
        self._refresh()
        self._slide_to(self._panel_x)
        self._schedule_refresh()

    def hide_now(self, instant: bool = False) -> None:
        if not self.is_visible():
            self._visible = False
            self._notify()
            return
        if instant:
            self._cancel_slide()
            self._cancel_refresh()
            self.win.withdraw()
            self._visible = False
            self._hiding = False
            self._hide_deadline = 0.0
            self._notify()
            return
        if self._hiding:
            return
        rect = (self._mon or {}).get("rect") or [0, 0, W, H]
        self._hiding = True
        self._slide_to(rect[2], on_done=self._finish_hide)

    def destroy(self) -> None:
        self._cancel_poll()
        self._cancel_refresh()
        self._cancel_slide()
        try:
            self.win.destroy()
        except tk.TclError:
            pass

    # ---- 鼠标轮询
    def _schedule_poll(self) -> None:
        if not self._armed or self._poll_job is not None:
            return
        try:
            self._poll_job = self.win.after(POLL_MS, self._poll)
        except tk.TclError:
            self._poll_job = None

    def _cancel_poll(self) -> None:
        if self._poll_job is not None:
            try:
                self.win.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None

    def _poll(self) -> None:
        self._poll_job = None
        if not self._armed:
            return
        try:
            px, py = winutil.active_point()
            mon = self._monitor_at(px, py)
            right = mon["rect"][2]
            if not self._visible:
                if in_hot_corner(px, py, mon["rect"]):
                    self._mon = mon
                    self.show_now()
            elif not self._hiding:
                in_hot = in_hot_corner(px, py, mon["rect"])
                inside = in_hot or (self._panel_x - 10 <= px <= right
                                    and self._panel_y - 26 <= py <= self._panel_y + H + 26)
                if inside:
                    self._hide_deadline = 0.0
                else:
                    now = time.monotonic()
                    if self._hide_deadline == 0.0:
                        self._hide_deadline = now + LEAVE_MS / 1000.0
                    elif now >= self._hide_deadline:
                        self._hide_deadline = 0.0
                        self.hide_now()
        except Exception:
            pass
        finally:
            self._schedule_poll()

    def _monitor_at(self, x: int, y: int) -> dict:
        try:
            mons = winutil.monitors()
        except Exception:
            mons = []
        for mon in mons:
            r = mon["rect"]
            if r[0] <= x < r[2] and r[1] <= y < r[3]:
                return mon
        return next((m for m in mons if m.get("primary")), mons[0] if mons else
                    {"rect": [0, 0, self.win.winfo_screenwidth(), self.win.winfo_screenheight()],
                     "work": [0, 0, self.win.winfo_screenwidth(), self.win.winfo_screenheight()]})

    # ---- 滑入 / 滑出
    def _slide_to(self, target_x: int, on_done=None) -> None:
        self._cancel_slide()
        try:
            start = self.win.winfo_x()
        except tk.TclError:
            return

        def step(i: int = 0) -> None:
            self._slide_job = None
            if i >= SLIDE_STEPS:
                try:
                    self.win.geometry(f"{W}x{H}+{target_x}+{self._panel_y}")
                except tk.TclError:
                    pass
                if on_done:
                    on_done()
                return
            x = int(round(start + (target_x - start) * (i + 1) / SLIDE_STEPS))
            try:
                self.win.geometry(f"{W}x{H}+{x}+{self._panel_y}")
                self._slide_job = self.win.after(SLIDE_STEP_MS, lambda: step(i + 1))
            except tk.TclError:
                self._slide_job = None

        step(0)

    def _cancel_slide(self) -> None:
        if self._slide_job is not None:
            try:
                self.win.after_cancel(self._slide_job)
            except tk.TclError:
                pass
            self._slide_job = None

    def _finish_hide(self) -> None:
        self._cancel_refresh()
        try:
            self.win.withdraw()
        except tk.TclError:
            pass
        self._visible = False
        self._hiding = False
        self._hide_deadline = 0.0
        self._notify()

    def _notify(self) -> None:
        if self.on_visibility:
            try:
                self.on_visibility(bool(self._visible))
            except Exception:
                pass

    # ---- 内容刷新
    def _schedule_refresh(self) -> None:
        self._cancel_refresh()
        try:
            self._refresh_job = self.win.after(500, self._tick)
        except tk.TclError:
            self._refresh_job = None

    def _cancel_refresh(self) -> None:
        if self._refresh_job is not None:
            try:
                self.win.after_cancel(self._refresh_job)
            except tk.TclError:
                pass
            self._refresh_job = None

    def _tick(self) -> None:
        self._refresh_job = None
        if not self.is_visible():
            return
        self._refresh()
        self._schedule_refresh()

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
            self._refresh_job = None
