"""全屏覆盖窗口：打断界面与退出问卷都基于它。

测试阶段默认**不置顶、不抢焦点**（enforce_focus=False）：窗口按普通层叠窗口显示，
Alt+Tab/任务栏都能正常把别的程序拉上来；需要提醒时用任务栏闪烁 + 托盘气泡。
"""
from __future__ import annotations

import time
import tkinter as tk
from typing import Callable

from PIL import ImageTk

from .. import winutil
from .art import Scene

BG = "#1b1412"


class FullscreenOverlay:
    """覆盖整个虚拟桌面、拦截点击的窗口（可选：是否置顶/抢焦点）。"""

    def __init__(self, root: tk.Misc, scene: Scene, on_action: Callable[[str], None], *,
                 enforce_focus: bool = False, cursor: str = "arrow",
                 bounds: tuple[int, int, int, int] | None = None,
                 on_top: bool = False) -> None:
        self.root = root
        self.scene = scene
        self.on_action = on_action
        self.enforce_focus = enforce_focus
        self.on_top = bool(on_top)
        self._topmost_until = 0.0          # 方案 A：临时置顶截止时刻（monotonic）
        self._demote_job = None
        self._closed = False
        self._photos: dict[str, dict[str, ImageTk.PhotoImage]] = {}
        self._items: dict[str, int] = {}

        vx, vy, vw, vh = bounds or winutil.virtual_screen()
        self.bounds = (vx, vy, vw, vh)
        self.win = tk.Toplevel(root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.geometry(f"{vw}x{vh}+{vx}+{vy}")
        self.win.configure(bg=BG)
        self.win.attributes("-topmost", self._want_top())
        try:
            self.win.wm_attributes("-alpha", 0.0)  # 先透明，画完再显示，避免白闪
        except tk.TclError:
            pass
        # 禁止 Alt+F4 / 关闭协议把窗口关掉
        self.win.protocol("WM_DELETE_WINDOW", lambda: None)
        self.win.bind("<Alt-F4>", lambda e: "break")

        self.canvas = tk.Canvas(self.win, width=vw, height=vh, bg=BG, highlightthickness=0, bd=0, cursor=cursor)
        self.canvas.pack(fill="both", expand=True)
        self._canvas_image = None
        self._render_scene(scene)

        self.canvas.bind("<Button-1>", self._on_click)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Escape>", self._on_escape)

        self.win.update_idletasks()
        self.win.deiconify()
        self.hwnd = winutil.root_hwnd(self.win)
        if enforce_focus:
            winutil.force_foreground(self.hwnd, self.win.winfo_id())
            self.win.focus_force()
        elif not self._want_top():
            # 默认（不置顶也不抢焦点）：只把窗口提到本进程内的最前，然后立刻降级为非置顶
            winutil.demote_window(self.hwnd)
        # 映射之后再设一次：Tk 的 -topmost 要在窗口真正显示后才进 WS_EX_TOPMOST
        self.win.attributes("-topmost", self._want_top())
        self.win.lift()
        winutil.flash_taskbar(self.hwnd, count=2)
        try:
            self.win.wm_attributes("-alpha", 1.0)
        except tk.TclError:
            pass
        self._flash_left = 4  # 非置顶路径：最多闪 4 次任务栏，之后不再打扰
        self._focus_job = self.win.after(400, self._enforce)

    # ------------------------------------------------------------------ 渲染
    def _render_scene(self, scene: Scene) -> None:
        self.scene = scene
        for item in self._items.values():
            self.canvas.delete(item)
        self._items.clear()
        self._photos.clear()

        self._canvas_image = ImageTk.PhotoImage(scene.image)
        self.canvas.delete("bg")
        self.canvas.create_image(0, 0, anchor="nw", image=self._canvas_image, tags="bg")

        for b in scene.buttons:
            photos = {
                "normal": ImageTk.PhotoImage(b.sprite(False)),
                "hover": ImageTk.PhotoImage(b.sprite(True)),
            }
            self._photos[b.key] = photos
            x1, y1, x2, y2 = b.rect
            cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
            self._items[b.key] = self.canvas.create_image(cx, cy, image=photos["normal"], tags=("btn", b.key))
        self._hovered: str | None = None

    def update_scene(self, scene: Scene) -> None:
        self._render_scene(scene)

    # ------------------------------------------------------------------ 交互
    def _hit(self, x: int, y: int):
        for b in self.scene.buttons:
            if b.hit(x, y):
                return b
        return None

    def _on_click(self, event) -> None:
        b = self._hit(event.x, event.y)
        if b is None:
            return
        if not b.enabled:
            return
        self.on_action(b.key)

    def _on_escape(self, event):
        """Esc 等同右上角叉：关掉弹层；宿主按当前状态决定“继续锁”还是“转 5 分钟锁定”。"""
        self.on_action("dismiss")
        return "break"

    def _on_motion(self, event) -> None:
        b = self._hit(event.x, event.y)
        key = b.key if (b and b.enabled) else None
        if key == self._hovered:
            return
        self._hovered = key
        for item_key, photos in self._photos.items():
            if item_key == key:
                self.canvas.itemconfig(self._items[item_key], image=photos["hover"])
            else:
                self.canvas.itemconfig(self._items[item_key], image=photos["normal"])
        self.canvas.configure(cursor="hand2" if key else "arrow")

    def click_button(self, key: str) -> None:
        """验收用：在按钮中心真实派发一次鼠标点击（走完整的 canvas 事件链）。"""
        b = self.scene.button(key)
        if not b.enabled:
            raise RuntimeError(f"按钮不可用：{key}")
        cx, cy = b.center
        self.canvas.event_generate("<Motion>", x=cx, y=cy)
        try:
            self.win.update()
            self.canvas.event_generate("<Button-1>", x=cx, y=cy)
            self.canvas.event_generate("<ButtonRelease-1>", x=cx, y=cy)
            self.win.update()
        except tk.TclError:
            # 点“记录并退出”会当场销毁问卷窗口，后续事件派发失败属正常
            if not self._closed:
                raise

    # ------------------------------------------------------------------ 置顶
    def _want_top(self) -> bool:
        """当前是否应该带 WS_EX_TOPMOST：永久开关，或方案 A 的临时窗口未到期。"""
        return bool(self.on_top) or time.monotonic() < self._topmost_until

    def set_topmost_seconds(self, seconds: float) -> None:
        """方案 A：临时置顶 seconds 秒，到点立刻降回非置顶（不抢焦点）。"""
        if self._closed or self.on_top:
            return
        try:
            sec = float(seconds)
        except Exception:
            return
        if sec <= 0:
            return
        self._topmost_until = time.monotonic() + sec
        try:
            if self._demote_job is not None:
                self.win.after_cancel(self._demote_job)
            self._demote_job = self.win.after(max(1, int(sec * 1000)), self._drop_topmost)
        except tk.TclError:
            pass
        try:
            self.win.attributes("-topmost", True)
            self.win.lift()
        except tk.TclError:
            pass

    def _drop_topmost(self) -> None:
        self._demote_job = None
        if self._closed or self.on_top:
            return
        self._topmost_until = 0.0
        try:
            self.win.attributes("-topmost", False)
        except tk.TclError:
            pass
        winutil.demote_window(self.hwnd)

    def _enforce(self) -> None:
        if self._closed:
            return
        try:
            if self.enforce_focus:
                # 用户主动打开（退出问卷）：允许焦点落上来
                if winutil.foreground_hwnd() != self.hwnd:
                    winutil.force_foreground(self.hwnd, self.win.winfo_id())
            if not self._want_top():
                # 默认（不置顶）：不抢焦点，只在前 20 秒闪任务栏提醒；
                # 置顶开启/临时置顶未到期时不能再 demote，否则会把刚设好的 -topmost 抹掉。
                winutil.demote_window(self.hwnd)
            elif not self.on_top:
                # 临时置顶期间每轮重申一次，避免被别的窗口压下去
                try:
                    self.win.attributes("-topmost", True)
                except tk.TclError:
                    pass
            if self._flash_left > 0:
                self._flash_left -= 1
                winutil.flash_taskbar(self.hwnd, count=2)
        except Exception:
            pass
        try:
            self._focus_job = self.win.after(5000 if not self.enforce_focus else 500, self._enforce)
        except tk.TclError:
            pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.win.after_cancel(self._focus_job)
        except Exception:
            pass
        if self._demote_job is not None:
            try:
                self.win.after_cancel(self._demote_job)
            except Exception:
                pass
            self._demote_job = None
        try:
            self.win.destroy()
        except tk.TclError:
            pass
