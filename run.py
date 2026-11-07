"""Tabbit Guard 入口。

常用：
  run.py                 # 启动（托盘 + 控制面板）
  run.py --hidden        # 只驻留托盘（开机自启用这个）
  run.py --probe         # 实时判定探针（是否检测到 Tabbit / 已累计 / 距下次打断）
  run.py --preview out.png   # 离屏渲染打断界面效果图
  run.py --export-diagnostics [DIR]  # 生成排障 zip（默认桌面；不联网、不上传）
  run.py --install-autostart # 安装开机自启
"""
from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def _bootstrap_logging(data_dir: Path) -> None:
    from logging.handlers import RotatingFileHandler

    logs = data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(logs / "guard.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    if sys.stderr is not None:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        root.addHandler(stream)


def _ensure_stdio() -> None:
    """PyInstaller 无控制台运行时 sys.stdout/stderr 是 None；接到日志文件，避免 print 崩溃。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        from guard.paths import logs_dir

        stream = open(logs_dir() / "console.log", "a", encoding="utf-8", buffering=1)
    except Exception:
        import io

        stream = io.StringIO()
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def _selfcheck_cli() -> int:
    """`--selfcheck`：把四项检查结果打到日志/控制台，退出码 0 通过 / 2 有缺项。"""
    import json

    from guard.config import load_config
    from guard.paths import data_dir
    from guard.selfcheck import run_selfcheck
    from guard.store import Store

    store = Store(data_dir())
    cfg = load_config(store.config_path)
    report = run_selfcheck(cfg, store)
    store.log("selfcheck", ok=report["ok"], passed=report["passed"], total=report["total"],
              summary=report["summary"], seconds=report["seconds"],
              items=[{k: it[k] for k in ("key", "ok", "detail", "hint")} for it in report["items"]])
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 2


def _export_diagnostics_cli(out_dir: str | None, days: int) -> int:
    """`--export-diagnostics`：不启动界面，直接生成一个本地诊断 zip（默认桌面）。

    与托盘菜单走同一个打包函数；任何一项缺失只写进 README，不整体失败。
    """
    import json

    from guard.config import load_config
    from guard.diagnostics import build_diagnostic_zip, desktop_dir
    from guard.paths import data_dir
    from guard.store import Store

    store = Store(data_dir())
    cfg = load_config(store.config_path)
    target = Path(out_dir) if out_dir else desktop_dir()
    try:
        res = build_diagnostic_zip(store=store, cfg=cfg, out_dir=target, days=days)
    except Exception as exc:
        print(f"导出失败：{type(exc).__name__}: {exc}")
        return 1
    store.log("diagnostics_export", ok=True, path=res["path"], bytes=res["bytes"],
              items=len(res["items"]), missing=res["missing"],
              sanitized_removed=res["sanitized_removed"], days=res["days"], source="cli")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _probe() -> int:
    from guard.config import Config, load_config
    from guard.detect import detect
    from guard.ipc import send_command
    from guard.paths import data_dir
    from guard.store import human_duration, mmss

    d = data_dir()
    cfg = load_config(d / "config.json")
    print("Tabbit Guard 判定探针（Ctrl+C 退出）\n")
    try:
        while True:
            st = send_command(d, {"cmd": "status"}, timeout=0.8)
            if st:
                p, m, t = st["presence"], st["machine"], st["today"]
                line = (
                    f"[实例 {d.name}] 检测到 Tabbit: {'是' if p['detected'] else '否'}"
                    f" | 计时: {'开' if p['counts'] else '停'}"
                    f" | 窗口 {p['windows']} 个 | pid {','.join(map(str, p['pids'])) or '-'}"
                    f" | 本次已累计 {human_duration(m['session_seconds'])}"
                    f" | 距下次打断 {mmss(m['next_interrupt_in']) if m['next_interrupt_in'] is not None else '--:--'}"
                    f" | 今日 {t['watched_text']} / 打断 {t['interrupts']} 次 / 延长 {t['extends']} 次"
                )
            else:
                p = detect(cfg)
                line = (
                    f"[未运行] 检测到 Tabbit: {'是' if p.detected else '否'}"
                    f" | 窗口 {p.window_count} 个 | pid {','.join(map(str, p.pids)) or '-'}"
                    f" | 进程 {p.exe or '-'} | 说明 {p.reason}"
                )
            sys.stdout.write("\r" + line[:220].ljust(220))
            sys.stdout.flush()
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\n已退出探针")
        return 0


def _preview(out: str, quit_view: bool = False) -> int:
    from guard.ui import art
    from guard.winutil import virtual_screen

    _, _, w, h = virtual_screen()
    if w <= 0 or h <= 0:
        w, h = 1920, 1080
    if quit_view:
        from guard.questions import QUESTIONS
        scene = art.build_quit_scene((w, h), questions=[(q.id, q.text) for q in QUESTIONS],
                                     answers={"q1": "yes"}, enabled_keys={"answer:q1:yes", "answer:q1:no"}, background="")
    else:
        scene = art.build_interrupt_scene((w, h), session_text="20 分钟", today_text="1 小时 08 分",
                                          today_interrupts=3, today_extends=2, grace_min=5,
                                          extend_options=[1, 2, 3, 4, 5], background="")
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    scene.flattened().save(out)
    print(f"已输出 {out}  ({scene.image.width}x{scene.image.height})")
    return 0


def _powershell(script: str) -> subprocess.CompletedProcess:
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False, encoding="utf-8-sig") as f:
        f.write(script)
        path = f.name
    try:
        return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path],
                              capture_output=True, text=True, encoding="utf-8")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _autostart(enable: bool) -> int:
    from guard.ui import icons

    startup = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    startup.mkdir(parents=True, exist_ok=True)
    lnk = startup / "Tabbit Guard.lnk"
    if not enable:
        if lnk.exists():
            lnk.unlink()
            print(f"已移除开机自启：{lnk}")
        else:
            print("没有找到自启快捷方式（本来就是关的）")
        return 0

    ico = icons.app_icon_path()
    if not ico.exists():
        ico = ROOT / "assets" / "guard.ico"
        ico.parent.mkdir(parents=True, exist_ok=True)
        from guard.ui.tray import _icon_image
        _icon_image(256).save(ico, sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    pythonw = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    if not pythonw.exists():
        pythonw = Path(sys.executable).with_name("pythonw.exe")
    script = f"""
$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut("{lnk}")
$sc.TargetPath = "{pythonw}"
$sc.Arguments = '"{ROOT / 'run.py'}" --hidden'
$sc.WorkingDirectory = "{ROOT}"
$sc.IconLocation = "{ico}"
$sc.WindowStyle = 1
$sc.Description = "Tabbit Guard 观看守门员"
$sc.Save()
"""
    r = _powershell(script)
    if r.returncode == 0 and lnk.exists():
        print(f"已安装开机自启：{lnk}")
        return 0
    print("安装失败：", r.stderr.strip() or r.stdout.strip())
    return 1


def _run_gui(args) -> int:
    from guard import winutil

    winutil.enable_dpi_awareness()
    if os.environ.get("TABBIT_GUARD_TRACE_MEM"):
        import tracemalloc

        tracemalloc.start(10)  # 稳定性验收用：只额外记录分配点，不改变业务逻辑

    import tkinter as tk
    from guard.app import GuardApp
    from guard.config import load_config, save_config
    from guard.paths import data_dir
    from guard.store import Store
    from guard.ipc import send_command

    d = data_dir()
    # 单实例：已有实例就把它叫出来
    if send_command(d, {"cmd": "status"}, timeout=0.6):
        send_command(d, {"cmd": "panel"}, timeout=0.6)
        print("Tabbit Guard 已在运行，已打开控制面板。")
        return 0

    store = Store(d)
    problems: list[str] = []
    cfg = load_config(store.config_path, problems)
    if problems:
        store.log("config_invalid", detail="; ".join(problems),
                  fallback={"interval_min": cfg.interval_min, "overlay_backend": cfg.overlay_backend})
        print(f"[config] 配置文件非法，已按默认值启动：{problems[0]}", flush=True)
    if not store.config_path.exists():
        save_config(cfg, store.config_path)

    from guard.ui.web_overlay import webview2_version

    ver = webview2_version()
    print(f"[startup] WebView2 Runtime: {ver or '未检测到（将自动使用 tkinter 兜底）'}；"
          f"overlay_backend={cfg.overlay_backend}")

    from guard.selfcheck import run_selfcheck

    selfcheck = run_selfcheck(cfg, store)
    store.log("selfcheck", ok=selfcheck["ok"], passed=selfcheck["passed"],
              total=selfcheck["total"], summary=selfcheck["summary"],
              seconds=selfcheck["seconds"],
              items=[{k: it[k] for k in ("key", "ok", "detail", "hint")} for it in selfcheck["items"]])
    print(f"[selfcheck] {selfcheck['summary']}", flush=True)
    for it in selfcheck["items"]:
        if not it["ok"]:
            print(f"[selfcheck] {it['label']}：{it['hint']}", flush=True)

    from guard.ui import icons

    icons.set_app_user_model_id()  # 任务栏/托盘用我们的图标，而不是 python 的
    root = tk.Tk()
    root.withdraw()
    root.title("Tabbit Guard")
    icons.apply_window_icon(root)
    source = None
    if args.test_mode:
        from guard.detect import FakePresenceSource

        source = FakePresenceSource()
    app = GuardApp(root, cfg, store, presence_source=source, test_mode=args.test_mode,
                   selfcheck=selfcheck)

    if args.demo:
        app.start(with_panel=False)
        root.after(1200, app.debug_interrupt)
        root.after(int(args.demo_seconds * 1000), lambda: app.shutdown(force=True))
    else:
        app.start(with_panel=not args.hidden)

    try:
        root.mainloop()
    except KeyboardInterrupt:
        app.shutdown(force=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="run.py", description="Tabbit Guard 观看守门员")
    parser.add_argument("--data-dir", help="自定义数据目录（默认 %%APPDATA%%\\TabbitGuard）")
    parser.add_argument("--hidden", action="store_true", help="只驻留托盘，不打开面板")
    parser.add_argument("--panel", action="store_true", help="打开已运行实例的控制面板")
    parser.add_argument("--probe", action="store_true", help="实时判定探针")
    parser.add_argument("--preview", metavar="PNG", help="离屏渲染打断界面到 PNG")
    parser.add_argument("--preview-quit", metavar="PNG", help="离屏渲染退出问卷界面到 PNG")
    parser.add_argument("--demo", action="store_true", help="立即弹出一次打断界面（截图用）")
    parser.add_argument("--demo-seconds", type=float, default=8.0)
    parser.add_argument("--install-autostart", action="store_true")
    parser.add_argument("--uninstall-autostart", action="store_true")
    parser.add_argument("--reset-data", action="store_true", help="清空本地记录（谨慎）")
    parser.add_argument("--reset-today", action="store_true", help="只清空今天的记录")
    parser.add_argument("--test-mode", action="store_true", help="允许通过本机控制通道伪造检测结果（仅验收用）")
    parser.add_argument("--selfcheck", action="store_true", help="只跑首次运行自检并输出结果")
    parser.add_argument("--export-diagnostics", nargs="?", const="", default=None, metavar="DIR",
                        help="生成诊断包 zip（不写 DIR 则放桌面）")
    parser.add_argument("--diagnostics-days", type=int, default=7, help="诊断包里带最近几天的事件（默认 7）")
    # 内部入口：冻结后的 exe 用它作为 WebView2 宿主进程（不对外宣传）
    parser.add_argument("--web-host", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--html", default="", help=argparse.SUPPRESS)
    parser.add_argument("--bounds", default="0,0,0,0", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.web_host:
        from guard.ui.web_host import main as web_host_main

        extra = ["--bounds", args.bounds]
        if args.html:
            extra = ["--html", args.html] + extra
        return web_host_main(extra)

    if args.data_dir:
        os.environ["TABBIT_GUARD_DATA"] = str(Path(args.data_dir).resolve())

    from guard.paths import data_dir

    if args.export_diagnostics is not None:
        # 导出是只读打包：不和正在运行的实例抢同一个 guard.log 句柄
        _ensure_stdio()
        return _export_diagnostics_cli(args.export_diagnostics or None, max(1, int(args.diagnostics_days)))

    _bootstrap_logging(data_dir())
    _ensure_stdio()

    if args.selfcheck:
        return _selfcheck_cli()
    if args.preview:
        return _preview(args.preview)
    if args.preview_quit:
        return _preview(args.preview_quit, quit_view=True)
    if args.probe:
        return _probe()
    if args.install_autostart:
        return _autostart(True)
    if args.uninstall_autostart:
        return _autostart(False)
    if args.reset_data or args.reset_today:
        from guard.store import Store

        st = Store(data_dir())
        st.reset_all() if args.reset_data else st.reset_today()
        print("已清理本地记录。")
        return 0
    if args.panel:
        from guard.ipc import send_command

        if send_command(data_dir(), {"cmd": "panel"}):
            print("已打开控制面板。")
            return 0
        print("没有运行中的实例，直接启动。")
        args.hidden = False

    return _run_gui(args)


if __name__ == "__main__":
    raise SystemExit(main())
