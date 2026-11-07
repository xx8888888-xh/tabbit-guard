"""实测常驻内存与空转 CPU（验收用）。"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from guard.config import Config, save_config  # noqa: E402
from guard.detect import sample_processes  # noqa: E402
from guard.ipc import send_command  # noqa: E402

WORK = Path(tempfile.gettempdir()) / "tabbit_guard_resources"


class PMC(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t)]


k32 = ctypes.WinDLL("kernel32", use_last_error=True)


def mem_mb(pid: int) -> float:
    h = k32.OpenProcess(0x1000 | 0x0400, False, pid)
    if not h:
        return 0.0
    try:
        c = PMC()
        c.cb = ctypes.sizeof(PMC)
        if k32.K32GetProcessMemoryInfo(h, ctypes.byref(c), ctypes.sizeof(PMC)):
            return c.WorkingSetSize / 1048576.0
    finally:
        k32.CloseHandle(h)
    return 0.0


def cpu_s(pid: int) -> float:
    h = k32.OpenProcess(0x1000, False, pid)
    if not h:
        return 0.0
    try:
        c, e, k, u = (ctypes.c_ulonglong(0) for _ in range(4))
        if k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
            return (k.value + u.value) / 1e7
    finally:
        k32.CloseHandle(h)
    return 0.0


def tree(root_pid: int) -> list[int]:
    procs = sample_processes()
    kids = {p.pid: p.parent for p in procs}
    out = [root_pid]
    changed = True
    while changed:
        changed = False
        for pid, par in kids.items():
            if par in out and pid not in out:
                out.append(pid)
                changed = True
    return out


def main() -> int:
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True, exist_ok=True)
    cfg = Config(interval_min=20, grace_min=5, time_scale=40 / 1200).normalized()  # 40 秒一轮：28 秒时预热
    save_config(cfg, WORK / "config.json")
    log = (WORK / "app.log").open("w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-u", str(ROOT / "run.py"), "--hidden", "--test-mode",
                             "--data-dir", str(WORK)], cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8")
    rows = []

    def sample(label: str, seconds: float = 14.0) -> None:
        time.sleep(1.0)
        pids = tree(proc.pid)
        base = {p: cpu_s(p) for p in pids}
        time.sleep(seconds)
        cpu = sum((cpu_s(p) - base.get(p, cpu_s(p))) for p in pids)
        total_mb = sum(mem_mb(p) for p in pids)
        rows.append((label, total_mb, cpu / seconds * 100, len(pids)))
        print(f"{label}: {total_mb:.1f} MB, {cpu / seconds * 100:.2f}% of one core, {len(pids)} 个进程")

    try:
        time.sleep(7)
        sample("空转（无会话）", 15)
        send_command(WORK, {"cmd": "set_presence", "value": True})
        time.sleep(28)
        sample("浏览中（WebView2 未启动）", 10)
        send_command(WORK, {"cmd": "shutdown_force"})
        time.sleep(1.5)
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
    (ROOT / "docs" / "resources.txt").write_text(
        "\n".join(f"{r[0]}: 常驻 {r[1]:.1f} MB / CPU {r[2]:.2f}% / 进程数 {r[3]}" for r in rows),
        encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
