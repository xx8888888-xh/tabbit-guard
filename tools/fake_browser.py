"""验收用「替身浏览器」：进程名与真实浏览器相同（由复制出的 exe 决定），窗口可见。

不做任何真实浏览行为，只是为了证明「验证通过才拉起 / 慢启动不被误杀 / 取消后 0 进程」。
  python fake_browser.py --delay 3 --lifetime 30
"""
from __future__ import annotations

import argparse
import time
import tkinter as tk


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--delay", type=float, default=0.0, help="先睡几秒再建窗口（模拟慢启动）")
    ap.add_argument("--lifetime", type=float, default=0.0, help="窗口存活秒数（0 = 直到被杀）")
    ap.add_argument("--title", default="Tabbit 替身（验收用）")
    args = ap.parse_args()

    if args.delay > 0:
        time.sleep(args.delay)
    root = tk.Tk()
    root.title(args.title)
    root.geometry("720x460+80+80")
    tk.Label(root, text="这是验收用的替身窗口，不是真的 Tabbit。", font=("Microsoft YaHei UI", 16),
             fg="#3F3733", bg="#FFF8F1").pack(expand=True)
    root.configure(bg="#FFF8F1")
    if args.lifetime > 0:
        root.after(int(args.lifetime * 1000), root.destroy)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
