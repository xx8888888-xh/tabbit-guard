"""10 分钟静置资源测量：主进程 + WebView2 宿主的 CPU / 内存均值。

流程：启动 → 触发一次打断（确认宿主存在）→ 延长 5 分钟（宿主销毁）→ 静置 10 分钟采样。
输出 docs/idle-resources.txt，可直接贴进 README。

用法：.\.venv\Scripts\python.exe tools\measure_idle.py [--minutes 10] [--save docs/idle-resources.txt]
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from guard.config import Config, save_config  # noqa: E402
from guard.ipc import send_command  # noqa: E402

WORK = Path(tempfile.gettempdir()) / "tabbit_guard_idle"

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)

TH32CS_SNAPPROCESS = 0x00000002
MAX_PATH = 260
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * MAX_PATH),
    ]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def process_table() -> dict[int, tuple[int, str]]:
    """pid -> (parent_pid, exe_name)"""
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    out: dict[int, tuple[int, str]] = {}
    if not snap:
        return out
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        if k32.Process32FirstW(snap, ctypes.byref(e)):
            while True:
                out[int(e.th32ProcessID)] = (int(e.th32ParentProcessID), str(e.szExeFile))
                if not k32.Process32NextW(snap, ctypes.byref(e)):
                    break
    finally:
        k32.CloseHandle(snap)
    return out


def descendants(root_pid: int, table: dict[int, tuple[int, str]]) -> list[int]:
    pids = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, (parent, _name) in table.items():
            if parent in pids and pid not in pids:
                pids.add(pid)
                changed = True
    return sorted(pids)


def sample(pid: int) -> dict | None:
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | 0x0010, False, pid)  # + VM_READ
    if not h:
        return None
    try:
        creation, exit_, kernel, user = (wt.FILETIME() for _ in range(4))
        if not k32.GetProcessTimes(h, ctypes.byref(creation), ctypes.byref(exit_),
                                   ctypes.byref(kernel), ctypes.byref(user)):
            return None
        mem = PROCESS_MEMORY_COUNTERS()
        mem.cb = ctypes.sizeof(mem)
        if not psapi.GetProcessMemoryInfo(h, ctypes.byref(mem), mem.cb):
            return None
        cpu_total = (kernel.dwHighDateTime << 32 | kernel.dwLowDateTime) + \
                    (user.dwHighDateTime << 32 | user.dwLowDateTime)
        return {"cpu_100ns": cpu_total, "ws": int(mem.WorkingSetSize)}
    finally:
        k32.CloseHandle(h)


def measure_app(app_pid: int, seconds: float, interval: float = 5.0) -> dict:
    main_samples: list[dict] = []
    host_samples: list[dict] = []
    host_counts: list[int] = []
    t0 = time.monotonic()
    prev: dict[int, tuple[float, dict]] = {}
    n = int(seconds / interval)
    for i in range(n + 1):
        table = process_table()
        pids = descendants(app_pid, table)
        host_pids = [p for p in pids if p != app_pid and "pythonw" in table.get(p, (0, ""))[1].lower()]
        host_counts.append(len(host_pids))
        now = time.monotonic()
        main = sample(app_pid)
        if main:
            if app_pid in prev:
                dt = now - prev[app_pid][0]
                dcpu = (main["cpu_100ns"] - prev[app_pid][1]["cpu_100ns"]) / 1e7
                main_samples.append({"cpu": dcpu / dt * 100.0, "ws": main["ws"], "t": now - t0})
            prev[app_pid] = (now, main)
        hosts = [sample(p) for p in host_pids]
        hosts = [h for h in hosts if h]
        if hosts:
            host_samples.append({"ws": sum(h["ws"] for h in hosts),
                                 "cpu": sum(h["cpu_100ns"] for h in hosts) / 1e7})
        if i % 6 == 0:
            print(f"[idle] {now - t0:6.0f}s  主进程 WS={main['ws'] / 1e6 if main else 0:.1f}MB  "
                  f"宿主进程数={len(host_pids)}", flush=True)
        time.sleep(max(0, interval - (time.monotonic() - now)))
    return {"main": main_samples, "host": host_samples, "host_counts": host_counts,
            "elapsed": time.monotonic() - t0}


def fmt(samples: list[dict]) -> str:
    cpus = [s["cpu"] for s in samples]
    wss = [s["ws"] for s in samples]
    if not samples:
        return "0 个样本"
    return (f"{len(samples)} 个样本，CPU 均值 {statistics.mean(cpus):.3f}%（最大 {max(cpus):.3f}%），"
            f"内存均值 {statistics.mean(wss) / 1e6:.1f} MB（峰值 {max(wss) / 1e6:.1f} MB）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--save", default=str(ROOT / "docs" / "idle-resources.txt"))
    args = ap.parse_args()

    data_dir = WORK
    shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(interval_min=600.0, grace_min=5.0, time_scale=1.0).normalized()
    save_config(cfg, data_dir / "config.json")

    log = (data_dir / "app.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-u", str(ROOT / "run.py"), "--hidden", "--test-mode", "--data-dir", str(data_dir)],
        cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
    lines: list[str] = []
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            st = send_command(data_dir, {"cmd": "status"}, timeout=1.0)
            if st and st.get("app"):
                break
            time.sleep(0.3)
        else:
            raise SystemExit("应用没起来")
        # venv 的 python.exe 会再起一个子进程，真正的窗口/Tk 主线程在 instance.json 里
        raw = json.loads((data_dir / "instance.json").read_text(encoding="utf-8"))
        app_pid = int(raw["pid"])
        print(f"[idle] 启动器 pid={proc.pid}，应用真实 pid={app_pid}", flush=True)
        send_command(data_dir, {"cmd": "set_presence", "value": True})
        time.sleep(0.6)
        send_command(data_dir, {"cmd": "interrupt"})
        deadline = time.monotonic() + 40
        host_visible_ws = 0
        while time.monotonic() < deadline:
            st = send_command(data_dir, {"cmd": "status"}, timeout=1.0) or {}
            if st.get("app", {}).get("overlay"):
                kids = [p for p in descendants(app_pid, process_table()) if p != app_pid]
                for p in kids:
                    s = sample(p)
                    if s:
                        host_visible_ws += s["ws"]
                break
            time.sleep(0.5)
        lines.append("[打断显示时] 宿主 WebView2 进程常驻内存："
                     f"{host_visible_ws / 1e6:.1f} MB（参考值，仅用于对比）")
        send_command(data_dir, {"cmd": "overlay_action", "key": "study"})
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            st = send_command(data_dir, {"cmd": "status"}, timeout=1.0) or {}
            if not st.get("app", {}).get("overlay") and st.get("machine", {}).get("phase") == "counting":
                break
            time.sleep(0.3)
        time.sleep(3.0)  # 等宿主 reap 线程退出
        before = descendants(app_pid, process_table())
        lines.append("[收起后] 子进程数=" + str(len(before) - 1) +
                     "（0 = 宿主已销毁）")

        print(f"[idle] 开始 {args.minutes:g} 分钟静置采样（应用 pid={app_pid}）", flush=True)
        res = measure_app(app_pid, args.minutes * 60)
        main_s, host_s = res["main"], res["host"]
        lines.append("")
        lines.append(f"[静置 {args.minutes:g} 分钟] 主进程：{fmt(main_s)}")
        lines.append(f"[静置 {args.minutes:g} 分钟] WebView2 宿主：{fmt(host_s)}"
                     f"；宿主进程数恒为 {max(res['host_counts'])}（0 表示不常驻）")
        long_lived = [s for s in main_s if s["t"] > 60]
        if long_lived:
            first = statistics.mean([s["ws"] for s in main_s[:12]] or [0])
            last = statistics.mean([s["ws"] for s in main_s[-12:]] or [0])
            lines.append(f"[趋势] 主进程内存 首分钟均值 {first / 1e6:.1f} MB → 末分钟均值 "
                         f"{last / 1e6:.1f} MB（差 {(last - first) / 1e6:+.1f} MB）")
        Path(args.save).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n".join(lines), flush=True)
    finally:
        send_command(data_dir, {"cmd": "shutdown_force"}, timeout=1.0)
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        log.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
