"""验收用「替身浏览器」：进程名与真实浏览器相同（由复制出的 exe 决定），窗口可见。

不做任何真实浏览行为，只是为了证明「验证通过才拉起 / 慢启动不被误杀 / 取消后 0 进程」。
  python fake_browser.py --delay 3 --lifetime 30

方案 A 验收额外支持（默认关闭，原有调用方式行为不变）：
  --native       用 Win32 原生窗口代替 Tk（只有这样才能让窗口类名真的是 --class，
                 供「独占全屏」判定的类名白名单命中）
  --fullscreen   铺满整块屏幕（独占全屏形态，用来验证临时置顶）
  --geometry     普通窗口尺寸/位置
  --topmost      窗口自身置顶（模拟独占全屏盖住任务栏）
  --report       建窗后向 stdout 打一行 JSON（hwnd/类名/矩形），供验收脚本读取
"""
from __future__ import annotations

import argparse
import json
import re
import time
import tkinter as tk


def _virtual_screen() -> tuple[int, int, int, int]:
    """整块虚拟桌面（多屏时的外接矩形），全屏窗口要精确铺满它。"""
    import ctypes

    user32 = ctypes.windll.user32
    return (int(user32.GetSystemMetrics(76)), int(user32.GetSystemMetrics(77)),
            int(user32.GetSystemMetrics(78)), int(user32.GetSystemMetrics(79)))


def _parse_geometry(text: str) -> tuple[int, int, int, int]:
    m = re.fullmatch(r"(\d+)x(\d+)(?:\+(-?\d+)\+(-?\d+))?", text.strip())
    if not m:
        raise SystemExit(f"几何参数格式不对：{text}（例：720x460+80+80）")
    w, h = int(m.group(1)), int(m.group(2))
    x = int(m.group(3) or 0)
    y = int(m.group(4) or 0)
    return x, y, w, h


def _parse_rgb(text: str, default: tuple[int, int, int] = (255, 255, 255)) -> tuple[int, int, int]:
    if not text:
        return default
    parts = [int(x) for x in text.split(",")]
    if len(parts) != 3 or not all(0 <= v <= 255 for v in parts):
        raise SystemExit(f"颜色参数格式不对：{text}（例：47,64,87）")
    return parts[0], parts[1], parts[2]


def _report(hwnd: int) -> None:
    import win32gui

    hwnd = int(win32gui.GetAncestor(int(hwnd), 2))  # GA_ROOT
    print(json.dumps({
        "hwnd": hwnd,
        "class": win32gui.GetClassName(hwnd),
        "rect": list(win32gui.GetWindowRect(hwnd)),
        "topmost": bool(win32gui.GetWindowLong(hwnd, -20) & 0x8),
    }, ensure_ascii=False), flush=True)


def _mark_fullscreen(hwnd: int, on: bool) -> bool:
    """调 ITaskbarList2::MarkFullscreenWindow（真实全屏应用用的同一接口）。

    Explorer 收到后会把任务栏让给这个全屏窗口（任务栏 IsWindowVisible=False），
    这样「任务栏不可见」这条判定就能在受控窗口上真实成立，不依赖谁抢到 topmost 带。
    """
    import ctypes
    from ctypes import wintypes

    guide = bytes.fromhex("44f3fd566dfdd011958a006097c9a090")  # CLSID_TaskbarList
    iid = bytes.fromhex("95492d603ab19b42adb04c5a0d0f4f2d")    # IID_ITaskbarList2
    ole32 = ctypes.windll.ole32
    ole32.CoInitialize(None)
    ptr = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(ctypes.c_char_p(guide), None, 1, ctypes.c_char_p(iid),
                                ctypes.byref(ptr))
    if hr != 0 or not ptr:
        return False
    try:
        vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        hr_init = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtable[3])
        mark = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.HWND,
                                  wintypes.BOOL)(vtable[8])
        release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
        hr_init(ptr)
        mark(ptr, hwnd, 1 if on else 0)
        release(ptr)
        return True
    except Exception:
        return False


def _force_foreground(hwnd: int) -> None:
    """把受控窗口推到前台（全屏标记只有前台窗口才会让任务栏真正隐藏）。"""
    import ctypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    fg = user32.GetForegroundWindow()
    tid_fg = user32.GetWindowThreadProcessId(fg, None)
    tid_me = kernel32.GetCurrentThreadId()
    attached = False
    if tid_fg and tid_fg != tid_me:
        attached = bool(user32.AttachThreadInput(tid_me, tid_fg, True))
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    if attached:
        user32.AttachThreadInput(tid_me, tid_fg, False)


def _run_native(args) -> int:
    """原生 Win32 窗口：窗口类名就是 --class，方便验收精确命中。"""
    import win32api
    import win32con
    import win32gui

    instance = win32api.GetModuleHandle(None)
    fill = _parse_rgb(args.fill)
    brush = win32gui.CreateSolidBrush(win32api.RGB(*fill))
    dark = sum(fill) < 330

    def _wndproc(hwnd, msg, wparam, lparam):
        if msg == win32con.WM_PAINT:
            hdc, ps = win32gui.BeginPaint(hwnd)
            try:
                rect = win32gui.GetClientRect(hwnd)
                win32gui.FillRect(hdc, rect, brush)
                win32gui.SetBkMode(hdc, win32con.TRANSPARENT)
                win32gui.SetTextColor(hdc, win32api.RGB(255, 255, 255) if dark
                                      else win32api.RGB(0x3F, 0x37, 0x33))
                import ctypes

                gdi = ctypes.windll.gdi32
                font = gdi.CreateFontW(40, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 5, 0,
                                       "Microsoft YaHei UI")
                old = win32gui.SelectObject(hdc, font)
                win32gui.DrawText(hdc, "这是验收用的替身窗口，不是真的 Tabbit。", -1, rect,
                                  win32con.DT_CENTER | win32con.DT_VCENTER | win32con.DT_SINGLELINE)
                win32gui.SelectObject(hdc, old)
                gdi.DeleteObject(font)
            finally:
                win32gui.EndPaint(hwnd, ps)
            return 0
        if msg == win32con.WM_TIMER:
            win32gui.DestroyWindow(hwnd)
            return 0
        if msg == win32con.WM_CLOSE:
            win32gui.DestroyWindow(hwnd)
            return 0
        if msg == win32con.WM_DESTROY:
            if args.mark_fullscreen:
                _mark_fullscreen(hwnd, False)  # 退出前把任务栏还回去
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    wc = win32gui.WNDCLASS()
    wc.lpszClassName = args.win_class
    wc.hInstance = instance
    wc.hbrBackground = brush
    wc.lpfnWndProc = _wndproc
    win32gui.RegisterClass(wc)

    if args.fullscreen:
        x, y, w, h = _virtual_screen()
        style = win32con.WS_POPUP | win32con.WS_VISIBLE
    else:
        x, y, w, h = _parse_geometry(args.geometry)
        style = win32con.WS_OVERLAPPEDWINDOW | win32con.WS_VISIBLE
    hwnd = win32gui.CreateWindow(args.win_class, args.title, style, x, y, w, h,
                                 0, 0, instance, None)
    if args.topmost:
        win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
                              win32con.SWP_NOMOVE | win32con.SWP_NOSIZE)
    if args.bottom:
        # 压到最底层：任务栏仍可见 → 用于验证「任务栏不可见」这条判定会拒绝置顶
        win32gui.SetWindowPos(hwnd, win32con.HWND_BOTTOM, 0, 0, 0, 0,
                              win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
    win32gui.UpdateWindow(hwnd)
    if args.mark_fullscreen:
        _mark_fullscreen(hwnd, True)
        _force_foreground(hwnd)
    if args.lifetime > 0:
        import ctypes

        ctypes.windll.user32.SetTimer(int(hwnd), 1, int(args.lifetime * 1000), None)
    if args.report:
        _report(hwnd)
    win32gui.PumpMessages()
    return 0


def _run_tk(args) -> int:
    root = tk.Tk(className=args.win_class)
    root.title(args.title)
    if args.fullscreen:
        vx, vy, vw, vh = _virtual_screen()
        root.overrideredirect(True)
        root.geometry(f"{vw}x{vh}+{vx}+{vy}")
    else:
        root.geometry(args.geometry)
    if args.topmost:
        root.attributes("-topmost", True)
    tk.Label(root, text="这是验收用的替身窗口，不是真的 Tabbit。", font=("Microsoft YaHei UI", 16),
             fg="#3F3733", bg="#FFF8F1").pack(expand=True)
    root.configure(bg="#FFF8F1")
    if args.report:
        root.update_idletasks()
        root.update()
        _report(int(root.winfo_id()))
    if args.lifetime > 0:
        root.after(int(args.lifetime * 1000), root.destroy)
    root.mainloop()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--delay", type=float, default=0.0, help="先睡几秒再建窗口（模拟慢启动）")
    ap.add_argument("--lifetime", type=float, default=0.0, help="窗口存活秒数（0 = 直到被杀）")
    ap.add_argument("--title", default="Tabbit 替身（验收用）")
    ap.add_argument("--class", dest="win_class", default="Tk",
                    help="窗口类名（验收可指定唯一类名，避免和其他 Python 窗口混淆）")
    ap.add_argument("--geometry", default="720x460+80+80",
                    help="普通窗口尺寸/位置（默认与历史行为一致）")
    ap.add_argument("--native", action="store_true",
                    help="用 Win32 原生窗口建窗（类名真实生效；仅验收用）")
    ap.add_argument("--fullscreen", action="store_true",
                    help="铺满整块屏幕（独占全屏形态；仅验收用）")
    ap.add_argument("--topmost", action="store_true",
                    help="窗口自身置顶（模拟独占全屏把任务栏盖住）")
    ap.add_argument("--bottom", action="store_true",
                    help="窗口压到最底层（模拟任务栏仍然可见，用于验证判定会拒绝置顶）")
    ap.add_argument("--fill", default="", help="窗口底色 R,G,B（默认白；验收用深色便于截图辨认）")
    ap.add_argument("--mark-fullscreen", action="store_true",
                    help="用 ITaskbarList2::MarkFullscreenWindow 让任务栏隐藏（真实全屏形态）")
    ap.add_argument("--report", action="store_true",
                    help="建窗后向 stdout 打一行 JSON（hwnd/类名/矩形），供验收脚本读取")
    args = ap.parse_args()

    if args.delay > 0:
        time.sleep(args.delay)
    return _run_native(args) if args.native else _run_tk(args)


if __name__ == "__main__":
    raise SystemExit(main())
