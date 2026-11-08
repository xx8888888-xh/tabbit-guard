"""方案 A 验收：浏览器「独占全屏」时才临时置顶打断层 N 秒，到点必须降级。

只操作 tools/fake_browser.py 建出来的受控窗口（类名 TabbitAcceptanceFake），
不碰真实 Tabbit / 其他用户窗口，也不改任何系统设置。

覆盖：
  1) overlay_topmost_fullscreen_sec 缺省（0）时，行为与现在完全一致：一次都不置顶；
  2) 开启且三项全中（矩形覆盖整屏 + 类名命中 + 任务栏不可见）→ 置顶 N 秒后自动降级；
  3) 窗口态（未覆盖整屏）→ 一次都不置顶；
  4) 全屏但任务栏仍可见 → 判不安全，不置顶。

用法：
  .\\.venv\\Scripts\\python.exe tools\\acceptance_topmost_fullscreen.py
  .\\.venv\\Scripts\\python.exe tools\\acceptance_topmost_fullscreen.py --only fullscreen_web_10

退出码 0 = 全部通过；1 = 有断言失败。证据写到 docs/acceptance-topmost-fullscreen.md/.json。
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
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from guard import winutil  # noqa: E402
from guard.config import Config, save_config  # noqa: E402
from guard.ipc import send_command  # noqa: E402
from guard.store import Store, local_date  # noqa: E402

CLASS = "TabbitAcceptanceFake"
WORK = Path(tempfile.gettempdir()) / "tabbit_guard_topmost_acceptance"
DOCS = ROOT / "docs"
INTERVAL_SEC = 4.0


class Fail(Exception):
    pass


def _log(msg: str) -> None:
    print(msg, flush=True)


def _wait(data_dir: Path, pred, timeout: float, desc: str, interval: float = 0.15) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        st = send_command(data_dir, {"cmd": "status"}, timeout=1.0)
        if st is not None:
            last = st
            try:
                if pred(st):
                    return st
            except Exception:
                pass
        time.sleep(interval)
    raise Fail(f"等待超时（{timeout:.1f}s）：{desc}；最后状态={json.dumps(last, ensure_ascii=False)[:400]}")


# --------------------------------------------------------------------------- #
# 受控窗口 / 被测程序
# --------------------------------------------------------------------------- #
def start_fake(*, fullscreen: bool, topmost: bool, lifetime: float,
               bottom: bool = False, mark_fullscreen: bool = False
               ) -> tuple[subprocess.Popen, dict]:
    WORK.mkdir(parents=True, exist_ok=True)
    stamp = f"{int(time.time() * 1000)}"
    log_path = WORK / f"fake-{stamp}.log"
    cmd = [sys.executable, "-u", str(ROOT / "tools" / "fake_browser.py"),
           "--native", "--class", CLASS, "--title", f"{CLASS} 受控窗口", "--report",
           "--lifetime", f"{lifetime:.1f}", "--fill", "47,64,87"]
    cmd += ["--fullscreen"] if fullscreen else ["--geometry", "720x460+80+80"]
    if topmost:
        cmd += ["--topmost"]
    if bottom:
        cmd += ["--bottom"]
    if mark_fullscreen:
        cmd += ["--mark-fullscreen"]
    log = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise Fail(f"替身窗口进程提前退出，日志：{log_path.read_text(encoding='utf-8', errors='replace')[:500]}")
        try:
            for line in log_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("{"):
                    info = json.loads(line)
                    if info.get("hwnd"):
                        info["log_path"] = str(log_path)
                        return proc, info
        except Exception:
            pass
        time.sleep(0.1)
    proc.kill()
    raise Fail("替身窗口 15s 内没报告 hwnd")


_LAUNCHER = '''
# 验收专用启动器：把控制通道换到独立端口段，避免和用户正在运行的正式实例
# （TabbitGuard.exe 监听 47823）抢同一个端口，导致验收脚本问到别人的状态。
import runpy
import sys

ROOT = r"{root}"
sys.path.insert(0, ROOT)
import guard.app as _gapp

_Real = _gapp.ControlServer


def _ctl(handler, data_dir, **kw):
    kw.setdefault("port_start", 48900)
    kw.setdefault("port_range", 20)
    return _Real(handler, data_dir, **kw)


_gapp.ControlServer = _ctl
sys.argv = [ROOT + "/run.py"] + sys.argv[1:]
runpy.run_path(ROOT + "/run.py", run_name="__main__")
'''


def start_app(data_dir: Path, backend: str, sec: float | None) -> tuple[subprocess.Popen, Path]:
    shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    kwargs = dict(
        interval_min=20.0,
        grace_min=5.0,
        time_scale=INTERVAL_SEC / (20 * 60.0),
        overlay_backend=backend,
        overlay_topmost=False,
        # 只改窗口类名白名单（让受控窗口命中判定）；进程名单保持默认，
        # 测试模式下的假检测源报的仍是 Tabbit Browser.exe。
        window_classes=[CLASS],
        absent_end_sec=90,
        render_selfcheck=False,  # 跳过离屏渲染自检，省 20–40 秒，不影响被测行为
    )
    if sec is not None:
        kwargs["overlay_topmost_fullscreen_sec"] = sec
    cfg = Config(**kwargs)
    save_config(cfg, data_dir / "config.json")
    if sec is None:
        # 缺省场景：配置文件里根本不写这个键，证明走的是代码默认值（0）。
        raw = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
        raw.pop("overlay_topmost_fullscreen_sec", None)
        (data_dir / "config.json").write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    log_path = data_dir / "app.log"
    env = {k: v for k, v in os.environ.items() if k != "TABBIT_GUARD_DATA"}
    env["TABBIT_GUARD_FAKE_DATE"] = local_date()
    launcher = WORK / "_launch_app.py"
    launcher.write_text(_LAUNCHER.format(root=str(ROOT)), encoding="utf-8")
    log = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-u", str(launcher), "--hidden", "--test-mode",
                             "--data-dir", str(data_dir)],
                            cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", env=env)
    _wait(data_dir, lambda s: bool(s and s.get("app")), timeout=40, desc="应用启动")
    inst = json.loads((data_dir / "instance.json").read_text(encoding="utf-8"))
    need(48900 <= int(inst["port"]) < 48920,
         f"控制通道不在验收保留段 48900-48919：{inst}（可能问到用户正式实例）")
    return proc, log_path


def _shutdown(proc: subprocess.Popen, data_dir: Path) -> None:
    if proc.poll() is None:
        send_command(data_dir, {"cmd": "shutdown"}, timeout=1.0)
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def stop_fake(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.kill()
        proc.wait(timeout=5)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 「独占全屏」形态维持
# --------------------------------------------------------------------------- #
_SWP_NOSIZE, _SWP_NOMOVE, _SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010


def _reposition(hwnd: int, insert_after: int) -> None:
    """只改 z 序、不改位置/尺寸、不激活（-1 = topmost 带顶端，1 = 最底层）。"""
    try:
        ctypes.windll.user32.SetWindowPos(
            ctypes.c_void_p(int(hwnd)), ctypes.c_void_p(int(insert_after)), 0, 0, 0, 0,
            _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE)
    except Exception:
        pass


def raise_fake_topmost(hwnd: int) -> None:
    """把受控窗口提到 topmost 带最上层（不激活）。

    真实独占全屏窗口始终盖住任务栏；受控窗口同样是「全屏 + 置顶」，但任务栏
    抽屉/气泡弹一下就会插到它上面。这里只是把真实全屏窗口本来就有的不变量
    （永远压着任务栏）持续重申一遍，不改任何系统设置、不碰其他窗口。
    """
    _reposition(hwnd, -1)


class _ZOrderKeeper(threading.Thread):
    """采样期间守住受控窗口该有的 z 序，抵消任务栏抽屉/前台切换带来的插队。

    insert_after = -1：全屏独占形态，受控窗口永远压着任务栏；
    insert_after =  1：全屏但任务栏仍露着的形态，受控窗口永远在任务栏下面。
    skip_when_overlay_topmost：打断层自己临时置顶期间让位，不去抢它的 z。
    """

    def __init__(self, fake_hwnd: int, insert_after: int,
                 skip_when_overlay_topmost: bool) -> None:
        super().__init__(daemon=True)
        self.fake_hwnd = int(fake_hwnd)
        self.insert_after = int(insert_after)
        self.skip_when_overlay_topmost = bool(skip_when_overlay_topmost)
        self.ov_hwnd = 0
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.is_set():
            ov = self.ov_hwnd
            if not (self.skip_when_overlay_topmost and ov and winutil.is_topmost(ov)):
                _reposition(self.fake_hwnd, self.insert_after)
            self._stop.wait(0.12)

    def stop(self) -> None:
        self._stop.set()
        try:
            self.join(timeout=2)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 采样
# --------------------------------------------------------------------------- #
def sample(ov_hwnd: int, fake_hwnd: int, t0: float) -> dict:
    fake_rect = winutil.window_rect(fake_hwnd)
    bars = winutil.taskbars()
    bar = bars[0] if bars else 0
    return {
        "t": round(time.monotonic() - t0, 2),
        "ov_hwnd": ov_hwnd,
        "ov_topmost": winutil.is_topmost(ov_hwnd),
        "ov_z": winutil.z_order_index(ov_hwnd),
        "fake_z": winutil.z_order_index(fake_hwnd),
        "bar_hwnd": bar,
        "bar_z": winutil.z_order_index(bar) if bar else -1,
        "fake_topmost": winutil.is_topmost(fake_hwnd),
        "fake_alive": bool(fake_rect),
        "fake_minimized": bool(fake_rect and fake_rect[0] <= -30000),
        "ov_rect": list(winutil.window_rect(ov_hwnd) or []),
        "fg_hwnd": winutil.foreground_hwnd(),
    }


def grab_screen(path: Path) -> bool:
    try:
        from PIL import ImageGrab

        img = ImageGrab.grab(all_screens=True)
        w = 960
        if img.width > w:
            img = img.resize((w, max(1, int(img.height * w / img.width))))
        path.parent.mkdir(parents=True, exist_ok=True)
        img.save(path, optimize=True)
        return True
    except Exception as exc:
        _log(f"截图失败（忽略）：{type(exc).__name__}: {exc}")
        return False


# --------------------------------------------------------------------------- #
# 单个场景
# --------------------------------------------------------------------------- #
def run_case(name: str, *, backend: str, sec: float | None, fullscreen: bool,
             fake_topmost: bool, duration: float, shots: tuple[float, ...] = (),
             fake_bottom: bool = False, mark_fullscreen: bool = False) -> dict:
    data_dir = WORK / name
    fake_proc = None
    app_proc = None
    keeper = None
    samples: list[dict] = []
    fake: dict = {}
    shots_done: dict[str, str] = {}
    try:
        fake_proc, fake = start_fake(fullscreen=fullscreen, topmost=fake_topmost,
                                     bottom=fake_bottom, mark_fullscreen=mark_fullscreen,
                                     lifetime=duration + 45)
        if fake_bottom:
            keeper = _ZOrderKeeper(fake["hwnd"], 1, skip_when_overlay_topmost=False)
            keeper.start()
        elif fake_topmost and fullscreen:
            keeper = _ZOrderKeeper(fake["hwnd"], -1, skip_when_overlay_topmost=True)
            keeper.start()
        app_proc, log_path = start_app(data_dir, backend, sec)
        send_command(data_dir, {"cmd": "set_presence", "value": True, "hwnd": fake["hwnd"]})
        _wait(data_dir, lambda s: s["presence"]["detected"] and list(s["presence"]["pids"]) == [4242]
              and int(s["presence"]["window_hwnd"]) == int(fake["hwnd"]),
              timeout=10, desc="假检测源接管（确认没有被用户正式实例干扰）")
        st = _wait(data_dir, lambda s: bool(s["app"]["overlay"]), timeout=INTERVAL_SEC + 60,
                   desc="打断层出现")
        ov_hwnd = int((st["app"]["overlay_window"] or {}).get("hwnd") or 0)
        if not ov_hwnd:
            raise Fail(f"打断层没有可读 hwnd：{st['app']['overlay_window']}")
        if keeper is not None:
            keeper.ov_hwnd = ov_hwnd
        t0 = time.monotonic()
        deadline = t0 + duration
        pending = list(shots)
        while time.monotonic() < deadline:
            row = sample(ov_hwnd, fake["hwnd"], t0)
            samples.append(row)
            while pending and row["t"] >= pending[0]:
                mark = pending.pop(0)
                p = DOCS / f"topmost-{name}-t{mark:g}s.png"
                if grab_screen(p):
                    shots_done[f"{mark:g}s"] = p.name
            time.sleep(0.25)
        events = Store(data_dir).read_events(local_date())
        return {"name": name, "backend": backend, "sec": sec, "fullscreen": fullscreen,
                "fake_topmost": fake_topmost, "fake_bottom": fake_bottom, "fake": fake,
                "samples": samples,
                "events": [e for e in events if str(e.get("type", "")).startswith("overlay_topmost")],
                "shots": shots_done, "log": str(log_path)}
    finally:
        if keeper is not None:
            keeper.stop()
        if app_proc is not None:
            _shutdown(app_proc, data_dir)
        stop_fake(fake_proc)


# --------------------------------------------------------------------------- #
# 断言
# --------------------------------------------------------------------------- #
def between(samples: list[dict], a: float, b: float) -> list[dict]:
    return [s for s in samples if a <= s["t"] <= b]


def need(condition: bool, message: str) -> None:
    if not condition:
        raise Fail(message)


def assert_never_topmost(case: dict) -> str:
    bad = [s for s in case["samples"] if s["ov_topmost"]]
    need(not bad, f"出现置顶样本 {len(bad)} 个：{bad[:3]}")
    need(all(s["ov_z"] > s["fake_z"] for s in case["samples"] if s["fake_topmost"]),
         "置顶替身窗口期间，打断层应始终在它下面")
    return f"{len(case['samples'])} 个采样点 topmost 全为 False"


def check_off(case: dict) -> str:
    need(not case["events"], f"开关关闭时不应产生任何方案 A 事件：{case['events']}")
    return assert_never_topmost(case)


def check_on_fullscreen(case: dict, sec: float) -> str:
    early = between(case["samples"], 0.4, 1.5)
    need(len(early) >= 2, "置顶初期采样不足")
    need(all(s["ov_topmost"] for s in early), f"开启后应立刻置顶：{early[:3]}")
    need(all(s["ov_z"] < s["fake_z"] for s in early), "置顶期间打断层应高于全屏替身窗口")
    if sec >= 6:
        stable = between(case["samples"], sec - 2.0, sec - 0.5)
        need(len(stable) >= 2, "置顶中期采样不足")
        need(all(s["ov_topmost"] for s in stable), f"到期前不应提前降级：{stable[:3]}")
    late = between(case["samples"], sec + 1.5, sec + 60)
    need(len(late) >= 2, "降级后采样不足")
    need(not any(s["ov_topmost"] for s in late), f"N 秒后必须降级回非置顶：{late[:3]}")
    need(all(s["ov_z"] > s["fake_z"] for s in late), "降级后打断层应回到全屏替身窗口下面")
    gate = [e for e in case["events"] if e.get("type") == "overlay_topmost_gate"]
    need(gate and gate[-1].get("ok") is True, f"缺少 gate ok 证据：{case['events']}")
    need(gate[-1].get("reason") == "exclusive_fullscreen", f"gate 原因不对：{gate[-1]}")
    need(gate[-1].get("cls") == CLASS, f"gate 类名不对：{gate[-1]}")
    temp = [e for e in case["events"] if e.get("type") == "overlay_topmost_temp"]
    need(temp and abs(float(temp[-1].get("seconds", 0)) - sec) < 0.01,
         f"临时置顶秒数不对：{temp}")
    return (f"0.4–1.5s 置顶且压在全屏窗口之上；{sec:g}s 内未提前降级；"
            f"{sec + 1.5:g}s 后已降级并在其下（gate={gate[-1]['reason']}，N={sec:g}s）")


def check_on_window_state(case: dict) -> str:
    gate = [e for e in case["events"] if e.get("type") == "overlay_topmost_gate"]
    need(gate, f"应记录 gate 判定：{case['events']}")
    need(gate[-1].get("ok") is False and gate[-1].get("reason") == "rect_not_fullscreen",
         f"窗口态应判 rect_not_fullscreen：{gate[-1]}")
    need(not [e for e in case["events"] if e.get("type") == "overlay_topmost_temp"],
         "窗口态不应触发临时置顶")
    return assert_never_topmost(case) + f"（gate={gate[-1]['reason']}）"


def check_taskbar_visible(case: dict) -> str:
    gate = [e for e in case["events"] if e.get("type") == "overlay_topmost_gate"]
    need(gate, f"应记录 gate 判定：{case['events']}")
    need(gate[-1].get("ok") is False and gate[-1].get("reason") == "taskbar_visible",
         f"任务栏可见时应拒绝置顶：{gate[-1]}")
    need(not [e for e in case["events"] if e.get("type") == "overlay_topmost_temp"],
         "任务栏可见时不应触发临时置顶")
    return assert_never_topmost(case) + f"（gate={gate[-1]['reason']}）"


CASES = [
    dict(name="off_default_tk", backend="tk", sec=None, fullscreen=True, fake_topmost=True,
         mark_fullscreen=True, duration=4.5, check=check_off),
    dict(name="off_default_web", backend="web", sec=None, fullscreen=True, fake_topmost=True,
         mark_fullscreen=True, duration=4.5, check=check_off),
    dict(name="on_fullscreen_web_10", backend="web", sec=10.0, fullscreen=True,
         fake_topmost=True, mark_fullscreen=True, duration=12.5, shots=(1.0, 11.5), check=None),
    dict(name="on_fullscreen_tk_3", backend="tk", sec=3.0, fullscreen=True,
         fake_topmost=True, mark_fullscreen=True, duration=5.5, check=None),
    dict(name="on_window_tk", backend="tk", sec=10.0, fullscreen=False, fake_topmost=False,
         duration=5.0, check=check_on_window_state),
    dict(name="on_window_web", backend="web", sec=10.0, fullscreen=False, fake_topmost=False,
         duration=5.0, check=check_on_window_state),
    dict(name="on_taskbar_visible_web", backend="web", sec=10.0, fullscreen=True,
         fake_topmost=False, fake_bottom=True, duration=4.5, check=check_taskbar_visible),
]


def _summary(case: dict) -> str:
    rows = []
    for s in case["samples"]:
        rows.append(f"{s['t']:>5.2f}s  topmost={str(s['ov_topmost']):<5} "
                    f"z(ov)={s['ov_z']:>3} z(fake)={s['fake_z']:>3}")
    return " | ".join(rows)


def _interfered(got: dict) -> bool:
    """采样期间受控窗口被最小化或关掉（用户在用电脑时按了 Win+D / Alt+F4 等）。"""
    for s in got.get("samples") or []:
        if not s.get("fake_alive", True) or s.get("fake_minimized"):
            return True
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="只跑某一个场景（按名称筛选）")
    args = ap.parse_args()

    WORK.mkdir(parents=True, exist_ok=True)
    DOCS.mkdir(parents=True, exist_ok=True)
    results = []
    failed = False
    for case in CASES:
        if args.only and args.only not in case["name"]:
            continue
        _log(f"\n--- {case['name']}（backend={case['backend']} 开关={case['sec']} "
             f"全屏={case['fullscreen']} 替身置顶={case['fake_topmost']}）")
        got: dict = {"name": case["name"], "samples": [], "events": []}
        ok = False
        detail = ""
        for attempt in range(1, 4):
            got = {"name": case["name"], "samples": [], "events": []}
            try:
                got = run_case(case["name"], backend=case["backend"], sec=case["sec"],
                               fullscreen=case["fullscreen"], fake_topmost=case["fake_topmost"],
                               fake_bottom=case.get("fake_bottom", False),
                               mark_fullscreen=case.get("mark_fullscreen", False),
                               duration=case["duration"], shots=case.get("shots", ()))
                if case["check"] is not None:
                    detail = case["check"](got)
                elif case["sec"]:
                    detail = check_on_fullscreen(got, float(case["sec"]))
                else:
                    detail = "ok"
                ok = True
                break
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                ok = False
                if _interfered(got) and attempt < 3:
                    _log(f"    受用户操作干扰（替身窗口被最小化/关闭），重试 {attempt + 1}/3")
                    continue
                if "taskbar_unknown" in detail and attempt < 3:
                    _log(f"    任务栏枚举瞬时失败（环境抖动），重试 {attempt + 1}/3")
                    continue
                break
        if not ok:
            failed = True
        results.append({"name": case["name"], "ok": ok, "detail": detail,
                        "case": {k: v for k, v in got.items() if k != "samples"},
                        "samples": got.get("samples", [])})
        _log(f"    {'PASS' if ok else 'FAIL'}  {detail}")
        if got.get("samples"):
            _log("    " + _summary(got))

    # 证据落盘
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    raw_path = DOCS / "acceptance-topmost-fullscreen.json"
    raw_path.write_text(json.dumps({"when": stamp, "cases": results}, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    md = [f"# 方案 A 验收记录：独占全屏临时置顶（{stamp}）", "",
          f"- 受控窗口类名：`{CLASS}`（tools/fake_browser.py，未触碰真实浏览器）",
          "- 判定函数：`guard.winutil.exclusive_fullscreen_check`",
          "- z 序读法：`EnumWindows` 顺序，0 = 最上层、数值越小越靠上；"
          "同一时刻比较「打断层 z」与「全屏窗口 z」即知谁压谁。",
          "- 采样期间若受控窗口被用户最小化或关闭（Win+D / Alt+F4），该次作废并自动重试，最多 3 次。",
          "- 全屏用例里替身窗口持续保持它该有的 z 序：独占全屏用例永远压着任务栏，"
          "「任务栏仍可见」用例永远压在任务栏下面（真实全屏窗口本来就这样；"
          "这里只是把这条不变量持续重申，不碰任何系统设置）。",
          "- 原始采样：" + f"`{raw_path.relative_to(ROOT)}`", ""]
    passed = sum(1 for r in results if r["ok"])
    md.append(f"**结论：{passed}/{len(results)} 通过。**"
              "开关关闭（默认 0）时三重判定根本不执行、一次都不置顶；"
              "开关开启且独占全屏三项全中时才置顶 N 秒，N 秒后自动降级回非置顶；"
              "窗口态/任务栏可见一律不置顶。" if passed == len(results) else
              f"**结论：{passed}/{len(results)} 通过，存在失败项（见下）。**")
    md.append("")
    for r in results:
        md.append(f"## {'PASS' if r['ok'] else 'FAIL'} — {r['name']}")
        md.append("")
        md.append(r["detail"])
        md.append("")
        if r["samples"]:
            md.append("| t(s) | 打断层置顶 | 打断层 z | 全屏窗口 z | 任务栏 z | 替身存活 | 替身最小化 | 打断层矩形 |")
            md.append("|---|---|---|---|---|---|---|---|")
            for s in r["samples"]:
                md.append(f"| {s['t']} | {s['ov_topmost']} | {s['ov_z']} | {s['fake_z']} "
                          f"| {s.get('bar_z')} | {s.get('fake_alive')} | {s.get('fake_minimized')} "
                          f"| {s['ov_rect']} |")
            md.append("")
        shots = (r["case"] or {}).get("shots") or {}
        for mark, fname in shots.items():
            md.append(f"截图 {mark}：`docs/{fname}`")
        md.append("")
    (DOCS / "acceptance-topmost-fullscreen.md").write_text("\n".join(md), encoding="utf-8")

    _log(f"\n证据：{DOCS / 'acceptance-topmost-fullscreen.md'}")
    _log(f"原始数据：{raw_path}")
    _log("结果：" + ("全部通过" if not failed else "存在失败项"))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
