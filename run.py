"""Tabbit Guard 入口。

常用：
  run.py                 # 等同 --launch-browser：先出密码窗，验证通过才拉起浏览器
  run.py --launch-browser  # 桌面快捷方式/开始菜单统一指向这个
  run.py --hidden        # 只驻留托盘（开机自启用这个；不弹密码）
  run.py --probe         # 实时判定探针（是否检测到 Tabbit / 已累计 / 距下次打断）
  run.py --preview out.png   # 离屏渲染打断界面效果图
  run.py --export-diagnostics [DIR]  # 生成排障 zip（默认桌面；不联网、不上传）
  run.py --install-autostart # 安装开机自启
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def _bootstrap_logging(data_dir: Path) -> None:
    """挂文件日志；日志目录/文件不可写时退化为只输出到 stderr，绝不让程序起不来。"""
    from logging.handlers import RotatingFileHandler

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    try:
        logs = data_dir / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(logs / "guard.log", maxBytes=1_000_000,
                                      backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
    except Exception:
        pass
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
    report = run_selfcheck(cfg, store, render=getattr(cfg, "render_selfcheck", True))
    store.log("selfcheck", ok=report["ok"], passed=report["passed"], total=report["total"],
              summary=report["summary"], seconds=report["seconds"], code=report["code"],
              render_ok=report["render_ok"], exe_mtime=report["exe_mtime"],
              exe_sha8=report["exe_sha8"], html_build=report["html_build"], frozen=report["frozen"],
              items=[{k: it[k] for k in ("key", "ok", "detail", "hint", "code")} for it in report["items"]])
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 2


def _set_password_cli() -> int:
    """`--set-password`：安全录入密码。

    只从 stdin 读：终端下用 getpass（不回显、不落历史）；管道输入只读一行。
    不接受命令行参数、不读环境变量、不写任何临时文件；输出里只有路径/字节数/ACL 结果。
    """
    import getpass

    from guard.gate_store import save_password
    from guard.paths import gate_path

    path = gate_path()
    try:
        if sys.stdin is not None and sys.stdin.isatty():
            pw = getpass.getpass("输入新密码（不回显）：")
            again = getpass.getpass("再输一遍：")
            if pw != again:
                print("两次不一致，未写入。")
                return 1
        else:
            pw = sys.stdin.readline().rstrip("\r\n") if sys.stdin is not None else ""
    except (EOFError, KeyboardInterrupt):
        print("已取消，未写入。")
        return 1
    if not (pw or "").strip():
        print("空密码，未写入。")
        return 1
    try:
        info = save_password(pw, path)
    except Exception as exc:
        print(f"写入失败：{type(exc).__name__}")
        return 2
    del pw
    ok, _ = verify_password_from_disk(path)
    print(f"已写入 {info['path']}（{info['bytes']} 字节）")
    print(f"ACL 仅当前用户：{'生效' if info['ok'] else '未生效'}（{info['detail']}）")
    if not info["ok"]:
        print("提示：请检查该目录是否为 NTFS；DPAPI 仍是主保护。")
    print(f"回读校验：{'通过' if ok else '失败'}")
    return 0 if ok else 2


def verify_password_from_disk(path) -> tuple[bool, str]:
    """录入后的自检：确认 gate.dat 可被 DPAPI 解开且结构正确（不涉及输入内容）。"""
    from guard.gate_store import load_record

    record, reason = load_record(path)
    return (record is not None and reason == "ok"), reason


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


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "TabbitGuard"

# 启动闸门：这些自检项失败 = 程序不可用/界面必然出错，必须挡住，不许“带病启动”。
# webview2 缺失与渲染失败不在其中：前者按设计退回 tk 兜底，后者切最小安全界面，
# 都是明确的降级路径，不是“看起来在跑、其实坏了”。
SELFCHECK_FAILURE_NAME = "selfcheck_failed.json"
SELFCHECK_BLOCK_KEYS = ("html", "font", "config", "unknown")


def _selfcheck_blocking(report: dict) -> list[dict]:
    """返回必须阻断启动的失败项；空列表 = 可以继续启动。"""
    return [it for it in (report.get("items") or [])
            if not it.get("ok") and str(it.get("key")) in SELFCHECK_BLOCK_KEYS]


def _write_selfcheck_failure(data_dir: Path, report: dict, items: list[dict]) -> Path | None:
    """把失败项落成入口层可读的标记（不含任何密码/答案），失败本身不抛异常。"""
    payload = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "code": report.get("code") or "",
        "summary": report.get("summary") or "",
        "exe_mtime": report.get("exe_mtime") or "",
        "exe_sha8": report.get("exe_sha8") or "",
        "items": [{k: it.get(k, "") for k in ("key", "label", "detail", "hint", "code")}
                  for it in items],
    }
    path = Path(data_dir) / SELFCHECK_FAILURE_NAME
    try:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path
    except Exception:
        return None


def _apply_selfcheck_gate(report: dict, store, data_dir: Path) -> int | None:
    """自检闸门：必须阻断时写事件 + 标记并返回 3；通过时清掉旧标记并返回 None。"""
    items = _selfcheck_blocking(report)
    marker = Path(data_dir) / SELFCHECK_FAILURE_NAME
    if items:
        _write_selfcheck_failure(data_dir, report, items)
        store.log("selfcheck_failed", code=report.get("code") or "",
                  summary=report.get("summary") or "",
                  items=[{k: it.get(k, "") for k in ("key", "label", "detail", "hint", "code")}
                         for it in items])
        return 3
    try:
        marker.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
    return None


def _autostart_command() -> str:
    """登录时要执行的命令：冻结版直接用 exe 本体，源码版用 pythonw + run.py。

    统一带 `--hidden --auto`：登录只起守门员常驻托盘（不弹密码窗、不抢浏览器）。
    上一次退出原因（含开发者退出）只影响当次，**不会再拦住这里的自动拉起**。
    """
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable)}" --hidden --auto'
    pythonw = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    if not pythonw.exists():
        pythonw = Path(sys.executable).with_name("pythonw.exe")
    return f'"{pythonw}" "{ROOT / "run.py"}" --hidden --auto'


def _autostart(enable: bool) -> int:
    """用户级开机自启：写 HKCU\\...\\Run（不碰 HKLM、不需要管理员/UAC）。

    选它而不是“启动文件夹快捷方式”的理由：注册表值是纯文本命令，路径变了改一行即可，
    不依赖 .lnk 解析；作用域天然是当前用户，登录即触发。
    """
    import winreg

    # 老版本用的是启动文件夹快捷方式；统一清掉，避免登录时起两份
    legacy = (Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu"
              / "Programs" / "Startup" / "Tabbit Guard.lnk")
    if legacy.exists():
        try:
            legacy.unlink()
        except OSError:
            pass

    try:
        key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                 winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE)
    except OSError as exc:
        print(f"打不开注册表自启项（{type(exc).__name__}），未安装。")
        return 1
    try:
        if enable:
            cmd = _autostart_command()
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, cmd)
            got = str(winreg.QueryValueEx(key, RUN_VALUE)[0])
            if got != cmd:
                print("写入后回读不一致，未安装。")
                return 1
            print(f"已安装开机自启（当前用户）：HKCU\\{RUN_KEY}\\{RUN_VALUE}")
            print(f"登录执行：{cmd}")
            return 0
        try:
            winreg.DeleteValue(key, RUN_VALUE)
            print(f"已移除开机自启：HKCU\\{RUN_KEY}\\{RUN_VALUE}")
        except FileNotFoundError:
            print("没有找到自启项（本来就是关的）")
        return 0
    finally:
        winreg.CloseKey(key)


def _wrapper_paths() -> tuple[str, str, str]:
    """返回 (包装层 exe, 工作目录, 图标)；冻结版用 exe 本体，源码版用根目录的 TabbitGuard.exe。"""
    if getattr(sys, "frozen", False):
        # 冻结后 __file__ 在 _internal 下，资源在 exe 同级目录
        exe = Path(sys.executable)
        icon = exe.parent / "assets" / "icons" / "app-icon.ico"
        if not icon.exists():
            icon = exe
        return str(exe), str(exe.parent), str(icon)
    exe = ROOT / "TabbitGuard.exe"
    icon = ROOT / "assets" / "icons" / "app-icon.ico"
    return str(exe), str(ROOT), str(icon)


def _install_shortcut() -> int:
    """把桌面/公共桌面/开始菜单里指向浏览器本体的快捷方式改成指向包装层（先过密码再拉起）。"""
    exe, workdir, icon = _wrapper_paths()
    if not Path(exe).exists():
        print(f"找不到包装层 {exe}，先运行 tools/build_exe.py 或 tools/build_dist.py。")
        return 1
    script = f"""
$dirs = @(
    [Environment]::GetFolderPath('Desktop'),
    [Environment]::GetFolderPath('CommonDesktopDirectory'),
    [Environment]::GetFolderPath('Programs'),
    [Environment]::GetFolderPath('CommonPrograms')
)
$ws = New-Object -ComObject WScript.Shell
$exe = '{exe}'
$work = '{workdir}'
$icon = '{icon}'
$hits = @()
foreach ($d in $dirs) {{
    if (-not (Test-Path $d)) {{ continue }}
    Get-ChildItem -LiteralPath $d -Recurse -Filter *.lnk -File -ErrorAction SilentlyContinue | ForEach-Object {{
        $sc = $ws.CreateShortcut($_.FullName)
        $t = $sc.TargetPath
        if ($t -and (Split-Path -Leaf $t) -ieq 'Tabbit Browser.exe') {{
            $hits += ('BEFORE ' + $_.FullName + ' -> ' + $t)
            $sc.TargetPath = $exe
            $sc.Arguments = '--launch-browser'
            $sc.WorkingDirectory = $work
            $sc.IconLocation = $icon
            $sc.Description = '打开 Tabbit 浏览器（先输入密码）'
            $sc.Save()
            $verify = $ws.CreateShortcut($_.FullName)
            if ($verify.TargetPath -ine $exe) {{
                $hits += ('SKIP   ' + $_.FullName + ' （当前用户无写权限，需手动删除该快捷方式）')
            }} else {{
                $hits += ('AFTER  ' + $_.FullName + ' -> ' + $exe + ' --launch-browser')
            }}
        }}
    }}
}}
if ($hits.Count -eq 0) {{
    $lnk = Join-Path ([Environment]::GetFolderPath('Desktop')) 'Tabbit Browser.lnk'
    $sc = $ws.CreateShortcut($lnk)
    $sc.TargetPath = $exe
    $sc.Arguments = '--launch-browser'
    $sc.WorkingDirectory = $work
    $sc.IconLocation = $icon
    $sc.Description = '打开 Tabbit 浏览器（先输入密码）'
    $sc.Save()
    $hits += ('CREATED ' + $lnk + ' -> ' + $exe + ' --launch-browser')
}}
$hits | ForEach-Object {{ Write-Output $_ }}
"""
    r = _powershell(script)
    out = (r.stdout or "").strip()
    if r.returncode != 0 or not out:
        print("快捷方式改写失败：", (r.stderr or r.stdout or "").strip()[:400])
        return 1
    print(out)
    print(f"包装层：{exe} --launch-browser（双击 → 密码 → 通过后拉起浏览器）")
    return 0


_INSTANCE_MUTEX = None


def _acquire_single_instance(data_path: Path) -> bool:
    """命名互斥体保证同一数据目录只有一个守门员进程。

    TCP 探测/端口绑定在 Windows 上都可能因 SO_REUSEADDR 或主线程忙而误判，
    这里用内核对象做最后一道闸：已存在同名互斥体就说明已有实例在跑。
    """
    global _INSTANCE_MUTEX
    try:
        import ctypes
        import hashlib

        key = hashlib.sha1(str(Path(data_path)).lower().encode("utf-8")).hexdigest()[:16]
        name = f"Local\\TabbitGuard-{key}"
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.SetLastError.argtypes = [ctypes.c_uint32]
        # 必须先清零：CreateMutexW 成功时不会主动清 LastError，旧值可能恰好是
        # ERROR_ALREADY_EXISTS(183)，会把自己刚创建的互斥体误判成“已有实例”。
        kernel32.SetLastError(0)
        handle = kernel32.CreateMutexW(None, False, name)
        err = ctypes.get_last_error()
        if not handle:
            return True  # 拿不到互斥体时宁可允许启动，也不让程序完全起不来
        if err == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _INSTANCE_MUTEX = handle
        return True
    except Exception:
        return True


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
    # 单实例：已有实例就把它叫出来（命名互斥体优先，TCP 探测只作旧版本兼容）
    if not _acquire_single_instance(d):
        if not send_command(d, {"cmd": "panel"}, timeout=0.6):
            print("Tabbit Guard 已在运行。")
        return 0
    if send_command(d, {"cmd": "status"}, timeout=0.6):
        send_command(d, {"cmd": "panel"}, timeout=0.6)
        print("Tabbit Guard 已在运行，已打开控制面板。")
        return 0

    store = Store(d)
    # 开机自启/后台拉起：上一次怎么退出都只影响当次，这里永远照常拉起守门员，
    # 不做“开发者退出后永久不许自动复活”的降级（那会把后续所有启动都掐死）。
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

    selfcheck = run_selfcheck(cfg, store, render=getattr(cfg, "render_selfcheck", True))
    store.log("selfcheck", ok=selfcheck["ok"], passed=selfcheck["passed"],
              total=selfcheck["total"], summary=selfcheck["summary"],
              seconds=selfcheck["seconds"], code=selfcheck["code"],
              render_ok=selfcheck["render_ok"], exe_mtime=selfcheck["exe_mtime"],
              exe_sha8=selfcheck["exe_sha8"], html_build=selfcheck["html_build"],
              frozen=selfcheck["frozen"],
              items=[{k: it[k] for k in ("key", "ok", "detail", "hint", "code")} for it in selfcheck["items"]])
    print(f"[selfcheck] {selfcheck['summary']}", flush=True)
    for it in selfcheck["items"]:
        if not it["ok"]:
            print(f"[selfcheck] {it['label']}（{it.get('code') or '-'}）：{it['hint']}", flush=True)
    if not selfcheck.get("render_ok", True):
        # 真渲染没过：宁可什么都不弹，也不弹乱码。主题界面整体禁用，改用最小安全界面。
        print(f"[selfcheck] 渲染自检未通过（{selfcheck['code']}）：主题界面已禁用，"
              "改用最小安全界面（纯系统控件 + 系统字体）", flush=True)

    # 启动闸门：必须在建 Tk/托盘/面板之前判定；失败不建任何界面，直接退出 3。
    gate_code = _apply_selfcheck_gate(selfcheck, store, d)
    if gate_code is not None:
        blocking = _selfcheck_blocking(selfcheck)
        print(f"[selfcheck] 启动被阻止：{selfcheck['summary']}", flush=True)
        for it in blocking:
            print(f"[selfcheck] {it['label']}（{it.get('code') or '-'}）：{it['detail']}", flush=True)
        print(f"[selfcheck] 已写 selfcheck_failed 事件与标记：{d / SELFCHECK_FAILURE_NAME}", flush=True)
        return gate_code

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
        app.start(with_panel=not args.hidden, keep_cooldown=bool(args.keep_cooldown))

    try:
        root.mainloop()
    except KeyboardInterrupt:
        app.shutdown(force=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="run.py", description="Tabbit Guard 观看守门员")
    parser.add_argument("--data-dir", help="自定义数据目录（默认 %%APPDATA%%\\TabbitGuard）")
    parser.add_argument("--hidden", action="store_true", help="只驻留托盘，不打开面板")
    parser.add_argument("--auto", action="store_true",
                        help="开机自启/后台拉起用的标记（保留兼容；不再据此拒绝启动）")
    parser.add_argument("--keep-cooldown", action="store_true",
                        help="入口在退出冷却期里拉起守门员时使用：保留退出冷却标记，不因启动而清除")
    parser.add_argument("--launch-browser", action="store_true",
                        help="先出密码窗，验证通过才拉起浏览器（无参数时默认走这条）")
    parser.add_argument("--degrade", action="store_true",
                        help="仅密码校验、直接拉起浏览器，不启动守门员（等同按住 Shift 启动）")
    parser.add_argument("--set-password", action="store_true",
                        help="安全录入密码：只从 stdin 读（终端下不回显），不读 argv/环境变量")
    parser.add_argument("--panel", action="store_true", help="打开已运行实例的控制面板")
    parser.add_argument("--probe", action="store_true", help="实时判定探针")
    parser.add_argument("--preview", metavar="PNG", help="离屏渲染打断界面到 PNG")
    parser.add_argument("--preview-quit", metavar="PNG", help="离屏渲染退出问卷界面到 PNG")
    parser.add_argument("--demo", action="store_true", help="立即弹出一次打断界面（截图用）")
    parser.add_argument("--demo-seconds", type=float, default=8.0)
    parser.add_argument("--install-autostart", action="store_true")
    parser.add_argument("--uninstall-autostart", action="store_true")
    parser.add_argument("--install-shortcut", action="store_true",
                        help="把桌面 Tabbit 快捷方式改成指向包装层（先过密码）")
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
    no_args = not (argv if argv is not None else sys.argv[1:])

    if args.web_host:
        from guard.ui.web_host import main as web_host_main

        extra = ["--bounds", args.bounds]
        if args.html:
            extra = ["--html", args.html] + extra
        # --probe 是渲染自检入口（漏掉会让自检永远等不到 probe 事件、构建卡在 150s 超时）
        if args.probe:
            extra += ["--probe"]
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

    if args.set_password:
        return _set_password_cli()

    if args.launch_browser or no_args:
        from guard.auth_state import shift_held
        from guard.gate_flow import run_entry

        degrade = bool(args.degrade or shift_held())
        return run_entry(data_dir(), test_mode=args.test_mode, degrade=degrade)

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
    if args.install_shortcut:
        return _install_shortcut()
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
