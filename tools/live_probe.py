"""本机实测脚本：打印 Tabbit 的进程/窗口样本（写 README 证据用）。"""
from __future__ import annotations

import sys

sys.path.insert(0, __file__.rsplit("tools", 1)[0])

import win32gui
import win32process

from guard.config import Config
from guard.detect import detect, sample_processes


def main() -> int:
    pids = {p.pid for p in sample_processes() if p.name.lower() in ("tabbit browser.exe", "tabbit.exe")}
    print(f"Tabbit 进程数: {len(pids)}  pids={sorted(pids)}")
    wins = []

    def cb(h, _):
        title = win32gui.GetWindowText(h)
        cls = win32gui.GetClassName(h)
        _, pid = win32process.GetWindowThreadProcessId(h)
        if pid in pids:
            wins.append((h, pid, cls, bool(win32gui.IsWindowVisible(h)), bool(win32gui.IsIconic(h)), title))
        return True

    win32gui.EnumWindows(cb, None)
    print(f"属主为 Tabbit 的顶层窗口: {len(wins)}")
    for w in wins:
        print(f"  hwnd={w[0]} pid={w[1]} cls={w[2]!r} visible={w[3]} iconic={w[4]} title={w[5]!r}")
    p = detect(Config())
    print("\n最终判定:", p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
