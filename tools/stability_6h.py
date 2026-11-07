"""6 小时加速稳定性：18 轮 × 20 分钟（time_scale=0.02，每轮 24 秒）。

每轮检查：到点打断是否准时（since_break 漂移）、覆盖层是否正常渲染（web 后端）、
宿主是否按需销毁、主进程内存是否增长。最后一轮抓一张截图。

用法：.\.venv\Scripts\python.exe tools\stability_6h.py [--cycles 18] [--cycle-sec 24]
"""
from __future__ import annotations

import argparse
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
sys.path.insert(0, str(ROOT / "tools"))

from guard.config import Config, save_config  # noqa: E402
from guard.ipc import send_command  # noqa: E402
from guard.winutil import virtual_screen  # noqa: E402
from measure_idle import descendants, process_table, sample  # noqa: E402

WORK = Path(tempfile.gettempdir()) / "tabbit_guard_stability"
VX, VY, VW, VH = virtual_screen()


def status(data_dir: Path) -> dict:
    return send_command(data_dir, {"cmd": "status"}, timeout=1.2) or {}


def wait_for(pred, data_dir: Path, timeout: float, desc: str, interval: float = 0.2) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        last = status(data_dir)
        if last and pred(last):
            return last
        time.sleep(interval)
    raise RuntimeError(f"等待超时：{desc}；最后={json.dumps(last, ensure_ascii=False)[:400]}")


def grab(hwnd: int, path: Path) -> bool:
    try:
        from capture_shots import grab_window

        grab_window(hwnd, path)
        return path.exists() and path.stat().st_size > 10000
    except Exception as exc:
        print(f"[shot] 截图失败：{exc}", flush=True)
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cycles", type=int, default=18)
    ap.add_argument("--cycle-sec", type=float, default=24.0)
    ap.add_argument("--save", default=str(ROOT / "docs" / "stability-6h.txt"))
    ap.add_argument("--shot", default=str(ROOT / "docs" / "stability-last-interrupt.png"))
    args = ap.parse_args()

    data_dir = WORK
    shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    scale = args.cycle_sec / (20 * 60.0)
    cfg = Config(interval_min=20.0, grace_min=5.0, time_scale=scale, absent_end_sec=90)
    save_config(cfg, data_dir / "config.json")

    log = (data_dir / "app.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-u", str(ROOT / "run.py"), "--hidden", "--test-mode", "--data-dir", str(data_dir)],
        cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
        env=dict(__import__("os").environ, TABBIT_GUARD_TRACE_MEM="1"))
    rows: list[dict] = []
    mem_snaps: dict[int, dict] = {}
    shot_ok = False
    try:
        wait_for(lambda s: bool(s.get("app")), data_dir, 30, "启动")
        app_pid = int(json.loads((data_dir / "instance.json").read_text(encoding="utf-8"))["pid"])
        print(f"[stab] 应用 pid={app_pid}，{args.cycles} 轮 × {args.cycle_sec:g}s "
              f"（≈{args.cycles * 20 / 60:g} 小时模拟）", flush=True)
        send_command(data_dir, {"cmd": "set_presence", "value": True})

        for n in range(1, args.cycles + 1):
            t0 = time.monotonic()
            st = wait_for(lambda s: s["machine"]["phase"] == "interrupt" and s["app"]["overlay"],
                          data_dir, args.cycle_sec + 22, f"第 {n} 轮到点打断")
            since = st["machine"]["since_break"]
            drift = since - args.cycle_sec
            ov = st["app"]["overlay_window"] or {}
            rect_ok = list(ov.get("rect") or []) == [VX, VY, VX + VW, VY + VH] or bool(ov.get("bounds"))
            backend = st["app"]["backend"]
            count = st["app"]["overlay_count"]
            if n == args.cycles and ov.get("hwnd"):
                time.sleep(1.8)  # 等 WebView2 首帧画完再 PrintWindow
                shot_ok = grab(int(ov["hwnd"]), Path(args.shot))
            # 第 n 次打断后立刻验证界面能正常显示，再“去学习”回到计数
            send_command(data_dir, {"cmd": "overlay_action", "key": "study"})
            wait_for(lambda s: not s["app"]["overlay"] and s["machine"]["phase"] == "counting",
                     data_dir, 15, f"第 {n} 轮收起界面")
            time.sleep(1.6)
            kids = [p for p in descendants(app_pid, process_table()) if p != app_pid]
            end = time.monotonic() + 8.0
            while kids and time.monotonic() < end:
                time.sleep(0.5)
                kids = [p for p in descendants(app_pid, process_table()) if p != app_pid]
            mem = sample(app_pid) or {}
            if n in (1, args.cycles // 2 + 1, args.cycles):
                # tracemalloc 快照在跑了一段时间的进程上要 1–3s，超时给足
                r = send_command(data_dir, {"cmd": "mem"}, timeout=15.0) or {}
                if r.get("mem"):
                    mem_snaps[n] = r["mem"]
                    print(f"[stab] #{n:02d} Python 分配总量 "
                          f"{r['mem'].get('total_kb', 0) / 1024:.2f} MB / gc 对象 "
                          f"{r['mem'].get('gc_objects')}", flush=True)
            rows.append({"n": n, "since": since, "drift": drift, "backend": backend,
                         "rect_ok": rect_ok, "overlay_count": count,
                         "ws_mb": mem.get("ws", 0) / 1e6, "kids": len(kids),
                         "cycle_s": time.monotonic() - t0})
            print(f"[stab] #{n:02d} 打断 count={count} 后端={backend} since={since}s "
                  f"漂移={drift:+.2f}s 主进程={rows[-1]['ws_mb']:.1f}MB 子进程={len(kids)}"
                  f" 周期={rows[-1]['cycle_s']:.1f}s", flush=True)
            if backend != "web" or not rect_ok or count != n or len(kids) != 0:
                raise RuntimeError(f"第 {n} 轮异常：backend={backend} rect_ok={rect_ok} "
                                   f"count={count} 子进程={len(kids)}")
            if abs(drift) > 2.0:
                raise RuntimeError(f"第 {n} 轮计时漂移过大：{drift:+.2f}s")

        drifts = [abs(r["drift"]) for r in rows]
        first = statistics.mean([r["ws_mb"] for r in rows[:3]])
        last = statistics.mean([r["ws_mb"] for r in rows[-3:]])
        lines = [f"模拟时长：{args.cycles} × 20 分钟 = {args.cycles * 20 / 60:g} 小时（time_scale={scale:g}，"
                 f"每轮 {args.cycle_sec:g}s）",
                 f"打断次数：{len(rows)}；每轮覆盖层均正常显示（web 后端 + 全屏矩形），"
                 f"第 {args.cycles} 轮截图：{'已保存' if shot_ok else '失败'}",
                 f"计时漂移：均值 {statistics.mean(drifts):.2f}s，最大 {max(drifts):.2f}s"
                 f"（阈值 2s；最小/最大 {min(drifts):.2f}/{max(drifts):.2f}s）",
                 f"主进程内存：起始 {first:.1f} MB → 结束 {last:.1f} MB（{last - first:+.1f} MB）",
                 "宿主进程：每轮收起后子进程数均为 0（按需销毁，无残留）"]
        if mem_snaps:
            ka = min(mem_snaps)
            kb = max(mem_snaps)
            a, b = mem_snaps[ka], mem_snaps[kb]
            lines.append(f"Python 分配总量（tracemalloc）：第 {ka} 轮 {a.get('total_kb', 0) / 1024:.2f} MB → "
                         f"第 {kb} 轮 {b.get('total_kb', 0) / 1024:.2f} MB"
                         f"（{(b.get('total_kb', 0) - a.get('total_kb', 0)) / 1024:+.2f} MB）；"
                         f"gc 对象 {a.get('gc_objects')} → {b.get('gc_objects')}")
            base = {t["site"]: t["kb"] for t in a.get("top", [])}
            grown = sorted((t["kb"] - base.get(t["site"], 0.0), t["site"], t["kb"], t["count"])
                           for t in b.get("top", []))
            top = [g for g in grown[-5:] if g[0] > 50]
            if top:
                lines.append("仍在增长的分配点（>50 KB）：")
                for delta, site, kb2, cnt in top:
                    lines.append(f"  {delta:+.0f} KB  {site}  现 {kb2:.0f} KB / {cnt} 块")
            else:
                lines.append("仍在增长的分配点：无（无单个分配点增长超过 50 KB）")
        lines += ["",
                 "轮次  打断次数  漂移(s)  主进程(MB)  子进程  周期(s)  后端"]
        for r in rows:
            lines.append(f"{r['n']:>4}  {r['overlay_count']:>6}  {r['drift']:>+7.2f}  "
                         f"{r['ws_mb']:>9.1f}  {r['kids']:>6}  {r['cycle_s']:>6.1f}  {r['backend']}")
        Path(args.save).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n".join(lines[:5]), flush=True)
    finally:
        send_command(data_dir, {"cmd": "shutdown_force"})
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
