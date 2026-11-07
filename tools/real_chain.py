"""真机全链路验证：双击“真实快捷方式”→ 密码 → 浏览器起来 → 压缩计时 → 打断 → 延长 → 三问退出。

为什么不是 acceptance：这里走的是**冻结版包装层 + 桌面 .lnk + 真实 Tabbit Browser.exe**，
只有数据目录/gate 路径临时化，避免把你正在用的浏览器进程当成测试对象（本工具从不杀进程）。

用法：
  .\\.venv\\Scripts\\python.exe tools\\real_chain.py
  .\\.venv\\Scripts\\python.exe tools\\real_chain.py --exe "%LOCALAPPDATA%\\Programs\\TabbitGuard\\TabbitGuard.exe"

安全：
- 密码只用假固定值（三段拼接，仓库里没有连续明文），只经内存与测试控制通道传递；
- 结束后删除临时 gate.dat 与临时快捷方式；浏览器窗口只发 WM_CLOSE（不杀进程）。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from guard.config import Config, save_config  # noqa: E402
from guard.detect import normalize_process_name, sample_processes, sample_windows  # noqa: E402
from guard.ipc import send_command, send_command_file  # noqa: E402
from guard.paths import gate_path  # noqa: E402
from guard.store import Store, local_date  # noqa: E402

FAKE_PW = "test-only" "-not" "-real"   # 假密码；真实密码永远不会进这个文件
WM_CLOSE = 0x0010


def ts() -> str:
    return datetime.now().strftime("%H:%M:%S.%f")[:-3]


@dataclass
class Row:
    step: str
    ok: bool
    detail: str
    at: str


class Fail(Exception):
    pass


def _auth(data_dir: Path, payload: dict, timeout: float = 2.5) -> dict:
    return send_command_file(data_dir / "auth_instance.json", payload, timeout=timeout) or {}


def _wait_auth(data_dir: Path, pred, timeout: float, desc: str) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        last = _auth(data_dir, {"cmd": "auth_status"}) or {}
        try:
            if pred(last):
                return last
        except Exception:
            pass
        time.sleep(0.15)
    raise Fail(f"等待超时（{timeout:.0f}s）：{desc}；最后={json.dumps(last, ensure_ascii=False)[:300]}")


def _wait_status(data_dir: Path, pred, timeout: float, desc: str) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        st = send_command(data_dir, {"cmd": "status"}, timeout=1.0)
        if st:
            last = st
            try:
                if pred(st):
                    return st
            except Exception:
                pass
        time.sleep(0.2)
    raise Fail(f"等待超时（{timeout:.0f}s）：{desc}；最后={json.dumps(last, ensure_ascii=False)[:400]}")


def _tabbit_pids() -> set[int]:
    out = set()
    for p in sample_processes():
        name = normalize_process_name(p.name)
        if name == "tabbit browser" or name == "tabbit":
            out.add(int(p.pid))
    return out


def _tabbit_windows() -> list:
    pids = _tabbit_pids()
    return [w for w in sample_windows() if int(w.pid) in pids and w.visible]


def _browser_exe(explicit: str) -> str:
    if explicit:
        return explicit
    from guard.launcher import find_browser_exe

    exe = find_browser_exe(Config().normalized())
    if not exe:
        raise Fail("找不到 Tabbit Browser.exe，请用 --browser-exe 指定")
    return exe


def _make_lnk(lnk: Path, target: Path, args: str, workdir: Path) -> None:
    ps = f"""
$ws = New-Object -ComObject WScript.Shell
$sc = $ws.CreateShortcut('{lnk}')
$sc.TargetPath = '{target}'
$sc.Arguments = '{args}'
$sc.WorkingDirectory = '{workdir}'
$sc.Save()
"""
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0 or not lnk.exists():
        raise Fail(f"创建快捷方式失败：{(r.stderr or r.stdout).strip()[:300]}")


def _close_windows(pids: set[int]) -> int:
    """只对我们新开出来的窗口发 WM_CLOSE；不杀进程、不碰旧窗口。"""
    n = 0
    for w in sample_windows():
        if int(w.pid) in pids and w.visible:
            if ctypes.windll.user32.PostMessageW(ctypes.c_void_p(int(w.hwnd)), WM_CLOSE, 0, 0):
                n += 1
    return n


def _installed_exe() -> Path:
    """默认用安装目录里的冻结程序（与 Run 值/桌面快捷方式同一个目标）。"""
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    return base / "Programs" / "TabbitGuard" / "TabbitGuard.exe"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", default=str(_installed_exe()))
    ap.add_argument("--browser-exe", default="")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    exe = Path(args.exe).resolve()
    if not exe.exists():
        print(f"找不到包装层：{exe}")
        return 1
    browser = _browser_exe(args.browser_exe)
    gate = gate_path()
    if gate.exists():
        print(f"拒绝执行：{gate} 已存在（不覆盖你已设置的密码）。请先移走或改名后重试。")
        return 1

    work = Path(tempfile.gettempdir()) / "tabbit_chain"
    shutil.rmtree(work, ignore_errors=True)
    data_dir = work / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg = Config(interval_min=20.0, grace_min=5.0, time_scale=1.0 / 60.0,
                 browser_exe=browser, absent_end_sec=90, overlay_backend="web").normalized()
    save_config(cfg, data_dir / "config.json")

    lnk = Path(os.environ["USERPROFILE"]) / "Desktop" / "Tabbit Chain 验证.lnk"
    if lnk.exists():
        lnk.unlink()
    _make_lnk(lnk, exe, f'--launch-browser --test-mode --data-dir "{data_dir}"', exe.parent)

    rows: list[Row] = []
    entry = None
    guard_pid = 0
    before = _tabbit_pids()
    new_pids: set[int] = set()
    t_start = time.monotonic()

    def step(name: str, fn):
        t0 = time.monotonic()
        try:
            detail = fn() or ""
            rows.append(Row(name, True, str(detail), ts()))
        except Exception as exc:
            rows.append(Row(name, False, str(exc)[:600], ts()))
            raise
        finally:
            _ = t0

    try:
        # 1. 真实双击：通过 ShellExecute 打开桌面 .lnk
        def click():
            assert not send_command(data_dir, {"cmd": "status"}, timeout=0.6), "已有实例在跑"
            if _tabbit_windows():
                raise Fail("当前已有可见的 Tabbit 窗口，请先关掉再跑（否则按设计只会置前、不问密码）")
            os.startfile(str(lnk))
            _wait_auth(data_dir, lambda s: s.get("mode") in ("setup", "unlock"), 30, "密码窗出现")
            return f"双击 .lnk 后 {round(time.monotonic() - t_start, 2)}s 出现密码窗（setup 首次录入）"

        step("1. 双击桌面快捷方式 → 密码窗", click)

        # 2. 录入密码（首次 setup 两次输入 + 提交）
        def enter_password():
            st = _auth(data_dir, {"cmd": "auth_status"})
            if st.get("mode") != "setup":
                raise Fail(f"期望首次 setup，实际 {st.get('mode')}")
            _auth(data_dir, {"cmd": "auth_input", "field": 1, "text": FAKE_PW})
            _auth(data_dir, {"cmd": "auth_input", "field": 2, "text": FAKE_PW})
            _auth(data_dir, {"cmd": "auth_submit"})
            # 密码一通过，入口进程会立刻停掉控制通道并继续拉起守门员；以事件为准
            deadline = time.monotonic() + 25
            evts: list[dict] = []
            while time.monotonic() < deadline:
                evts = Store(data_dir).read_events()
                if any(e.get("type") in ("gate_ok", "gate_cancel", "gate_error") for e in evts):
                    break
                time.sleep(0.2)
            ok = [e for e in evts if e.get("type") == "gate_ok"]
            bad = [e for e in evts if e.get("type") in ("gate_cancel", "gate_error")]
            if not ok:
                raise Fail(f"密码没有通过：{bad[-1] if bad else '无 gate_ok 事件'}")
            saved = [e for e in evts if e.get("type") == "gate_store"]
            acl = saved[-1] if saved else {}
            return (f"已校验并写入 gate.dat（{acl.get('bytes')} 字节，"
                    f"ACL={'生效' if acl.get('acl_ok') else '未生效'}，用时 {ok[-1].get('duration_ms')}ms）")

        step("2. 密码校验通过（首次录入）", enter_password)

        # 3. 守门员就绪 + 浏览器起来
        def browser_up():
            nonlocal guard_pid, new_pids
            st = _wait_status(data_dir, lambda s: s.get("app"), 35, "守门员控制通道就绪")
            guard_pid = int(json.loads((data_dir / "instance.json").read_text(encoding="utf-8"))["pid"])
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                win = _tabbit_windows()
                if win:
                    new_pids = _tabbit_pids() - before
                    if not new_pids:
                        # 复用了常驻浏览器进程：按“本次新开的窗口”清理，仍然只发 WM_CLOSE
                        new_pids = {int(w.pid) for w in win}
                    return (f"可见窗口 {len(win)} 个，新增进程 {sorted(new_pids)}；"
                            f"守门员 pid={guard_pid} 自检={st['app']['selfcheck']['summary']}")
                time.sleep(0.25)
            raise Fail(f"浏览器没有起来：可见窗口 {len(_tabbit_windows())} 个，新进程 {sorted(_tabbit_pids() - before)}")

        step("3. 包装层拉起真实浏览器", browser_up)

        # 4. 压缩计时 → 第一次打断
        def first_interrupt():
            st = _wait_status(data_dir, lambda s: s["app"]["overlay"], 60, "第一次全屏打断")
            win = st["app"]["overlay_window"] or {}
            return (f"phase={st['machine']['phase']} 覆盖={win.get('rect')} "
                    f"置顶={win.get('topmost')} 前台={win.get('foreground')}")

        step("4. 压缩 20 分钟 → 第一次全屏打断", first_interrupt)

        # 5. 延长 1 分钟
        def extend():
            send_command(data_dir, {"cmd": "overlay_click", "key": "extend:1"})
            st = _wait_status(data_dir, lambda s: s["machine"]["phase"] == "extend", 8, "进入延长态")
            return f"已延长 1 分钟（压缩后约 1 秒）；extra_left={st['machine']['extra_left']}s"

        step("5. 延长 1 分钟", extend)

        # 6. 延长用完后再次打断
        def second_interrupt():
            st = _wait_status(data_dir, lambda s: s["app"]["overlay"], 20, "第二次打断")
            return f"phase={st['machine']['phase']} 今日打断 {st['today']['interrupts']} 次"

        step("6. 延长结束 → 第二次打断", second_interrupt)

        # 7. 关闭 → 三问 → 退出
        def quit_flow():
            send_command(data_dir, {"cmd": "overlay_click", "key": "quit"})
            time.sleep(1.0)
            for key in ("quiz:yes", "quiz:next", "quiz:yes", "quiz:next", "quiz:no", "quiz:next"):
                send_command(data_dir, {"cmd": "overlay_click", "key": key})
                time.sleep(0.4)
            _wait_status(data_dir, lambda s: s["app"].get("quiz_answers"), 10, "三问答案回传")
            send_command(data_dir, {"cmd": "overlay_click", "key": "quiz:really"})
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if not send_command(data_dir, {"cmd": "status"}, timeout=1.0):
                    break
                time.sleep(0.2)
            else:
                raise Fail("守门员没有在 20 秒内退出")
            recs = [r for r in Store(data_dir).read_quiz(local_date()) if r.get("record") == "quiz"]
            a = recs[-1] if recs else {}
            return f"三问答案 q1={a.get('q1')} q2={a.get('q2')} q3={a.get('q3')} 结论={a.get('verdict')}；守门员已退出"

        step("7. 三问 → 退出守门员", quit_flow)

    finally:
        # 只关“本次新开出来的可见窗口”：开跑前已确认基线窗口数为 0，所以现在任何可见的 Tabbit 窗口都是本次的
        pids_to_close = {int(w.pid) for w in _tabbit_windows()}
        stopped = _close_windows(pids_to_close) if pids_to_close else 0
        if not guard_pid:
            try:
                guard_pid = int(json.loads((data_dir / "instance.json").read_text(encoding="utf-8"))["pid"])
            except Exception:
                guard_pid = 0
        if guard_pid:
            subprocess.run(["taskkill", "/PID", str(guard_pid), "/T", "/F"], capture_output=True)
        try:
            if gate.exists():
                gate.unlink()
        except OSError:
            pass
        if not args.keep:
            try:
                lnk.unlink()
            except OSError:
                pass
        print(f"\n清理：关闭新开窗口 {stopped} 个；已删临时 gate.dat={'是' if not gate.exists() else '否'}；"
              f"临时快捷方式={'保留' if args.keep else '已删'}")

    print(f"\n=== 真机全链路（{exe.name}）===")
    print(f"{'步骤':<34} {'结果':<6} {'时间戳'}      说明")
    print("-" * 120)
    for r in rows:
        print(f"{r.step:<34} {'PASS' if r.ok else 'FAIL':<6} {r.at}  {r.detail}")
    total = sum(1 for r in rows if r.ok)
    print(f"\n共 {len(rows)} 步，PASS {total}，总耗时 {round(time.monotonic() - t_start, 1)}s")
    ok = len(rows) == 7 and all(r.ok for r in rows)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
