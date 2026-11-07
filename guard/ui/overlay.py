"""全屏置顶窗口：打断界面与退出问卷都基于它。"""
from __future__ import annotations

import tkinter as tk
from typing import Callable

from PIL import ImageTk

from .. import winutil
from .art import Scene

BG = "#1b1412"


class FullscreenOverlay:
    """无边框、覆盖整个虚拟桌面、置顶、抢焦点、拦截点击。"""

    def __init__(self, root: tk.Misc, scene: Scene, on_action: Callable[[str], None], *,
                 enforce_focus: bool = True, cursor: str = "arrow",
                 bounds: tuple[int, int, int, int] | None = None) -> None:
        self.root = root
        self.scene = scene
        self.on_action = on_action
        self.enforce_focus = enforce_focus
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
        self.win.attributes("-topmost", True)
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
        self.canvas.bind("<Escape>", lambda e: "break")

        self.win.update_idletasks()
        self.win.deiconify()
        self.hwnd = winutil.root_hwnd(self.win)
        winutil.keep_topmost(self.hwnd)
        self.win.focus_force()
        winutil.force_foreground(self.hwnd, self.win.winfo_id())
        try:
            self.win.wm_attributes("-alpha", 1.0)
        except tk.TclError:
            pass
        if enforce_focus:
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
    def _enforce(self) -> None:
        if self._closed:
            return
        try:
            winutil.keep_topmost(self.hwnd)
            if winutil.foreground_hwnd() != self.hwnd:
                winutil.force_foreground(self.hwnd, self.win.winfo_id())
        except Exception:
            pass
        try:
            self._focus_job = self.win.after(500, self._enforce)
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
        try:
            self.win.destroy()
        except tk.TclError:
            pass
