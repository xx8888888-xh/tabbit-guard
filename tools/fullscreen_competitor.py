"""验收专用：造一个“别人的全屏窗口”或“主屏普通窗口”。

场景 G 用它模拟浏览器独占全屏播放器：WS_POPUP（无边框）+ topmost + 铺满 + 抢前台；
场景 H 用同一工具造主屏上的一扇普通窗口，验证覆盖层弹到副屏时它不受影响。

用法：
    python tools/fullscreen_competitor.py <out-json> [--rect x,y,w,h]
        [--title 标题] [--topmost 0|1] [--popup 0|1]
写出 {"hwnd":..., "rect":[l,t,r,b], "title":..., "topmost":bool, "popup":bool}
"""
from __future__ import annotations

import argparse
import json
import sys
import tkinter as tk
from pathlib import Path

import win32con
import win32gui


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--rect", default="", help="x,y,w,h；留空=铺满主屏")
    ap.add_argument("--title", default="Tabbit 全屏视频（验收模拟）")
    ap.add_argument("--topmost", type=int, default=1)
    ap.add_argument("--popup", type=int, default=1, help="1=无边框 WS_POPUP；0=普通带边框窗口")
    a = ap.parse_args()

    root = tk.Tk()
    root.title(a.title)
    if a.popup:
        root.overrideredirect(True)
    if a.topmost:
        root.attributes("-topmost", True)
    if a.rect:
        x, y, w, h = (int(v) for v in a.rect.split(","))
    else:
        x = y = 0
        w, h = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f"{w}x{h}+{x}+{y}")
    root.configure(bg="#050505")
    tk.Label(root, text="FULLSCREEN VIDEO (simulated)" if a.popup else "主屏上的普通窗口",
             fg="#31ff77" if a.popup else "#cfe", bg="#050505",
             font=("Consolas", 26)).place(relx=0.5, rely=0.5, anchor="center")
    root.update()
    root.update_idletasks()

    hwnd = win32gui.GetAncestor(root.winfo_id(), win32con.GA_ROOT)
    win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST if a.topmost else win32con.HWND_NOTOPMOST,
                          x, y, w, h, 0)
    root.lift()
    root.focus_force()
    Path(a.out).write_text(json.dumps({
        "hwnd": int(hwnd),
        "rect": list(win32gui.GetWindowRect(hwnd)),
        "title": a.title,
        "topmost": bool(a.topmost),
        "popup": bool(root.overrideredirect()),
    }, ensure_ascii=False), encoding="utf-8")
    try:
        root.mainloop()
    finally:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
