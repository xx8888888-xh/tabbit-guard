"""真实启动并把全屏打断 / 三问界面截图存到 docs/（证据用）。"""
from __future__ import annotations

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
from guard.ipc import send_command  # noqa: E402
from guard.store import Store, local_date  # noqa: E402

WORK = Path(tempfile.gettempdir()) / "tabbit_guard_shots"
DOCS = ROOT / "docs"


def seed_quiz(store: Store, day: str) -> None:
    """给「今日汇总」截图准备一份像样的一天（只写 quiz/*.jsonl）。"""
    recs = [
        {"date": day, "record": "interrupt", "index": 1, "today_watched_seconds": 1200},
        {"date": day, "record": "extend", "minutes": 3, "extend_kind": "custom",
         "today_watched_seconds": 1290},
        {"date": day, "record": "quiz", "q1": True, "q2": True, "q3": False, "verdict": "good",
         "source": "web", "today_watched_seconds": 1740, "today_interrupt_index": 1},
        {"date": day, "record": "interrupt", "index": 2, "today_watched_seconds": 2400},
        {"date": day, "record": "extend", "minutes": 5, "extend_kind": "persuaded",
         "today_watched_seconds": 2460},
        {"date": day, "record": "quiz", "q1": True, "q2": False, "q3": False, "verdict": "soft",
         "source": "web", "today_watched_seconds": 2700, "today_interrupt_index": 2},
        {"date": day, "record": "interrupt", "index": 3, "today_watched_seconds": 3300},
        {"date": day, "record": "quiz", "q1": True, "q2": True, "q3": True, "verdict": "good",
         "source": "web", "today_watched_seconds": 3900, "today_interrupt_index": 3},
    ]
    for r in recs:
        store.record_quiz(r)


def wait(data: Path, pred, timeout: float, desc: str):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = send_command(data, {"cmd": "status"}, timeout=1.0)
        if st:
            try:
                if pred(st):
                    return st
            except Exception:
                pass
        time.sleep(0.2)
    raise SystemExit(f"超时：{desc}")


def grab_window(hwnd: int, path: Path) -> None:
    """用 PrintWindow(PW_RENDERFULLCONTENT) 抓 WebView2 硬件合成画面。

    ImageGrab 在硬件加速的 WebView2 上只能抓到黑屏/旧帧，所以走这里。
    """
    import ctypes

    import win32gui
    import win32ui
    from PIL import Image

    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    w, h = right - left, bottom - top
    hdc = win32gui.GetWindowDC(hwnd)
    mfc = win32ui.CreateDCFromHandle(hdc)
    save = mfc.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(mfc, w, h)
    save.SelectObject(bmp)
    ctypes.windll.user32.PrintWindow(hwnd, save.GetSafeHdc(), 2)  # 2 = PW_RENDERFULLCONTENT
    info = bmp.GetInfo()
    bits = bmp.GetBitmapBits(True)
    img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bits, "raw", "BGRX", 0, 1)
    img.save(path)
    win32gui.DeleteObject(bmp.GetHandle())
    save.DeleteDC()
    mfc.DeleteDC()
    win32gui.ReleaseDC(hwnd, hdc)
    print("已保存", path, img.size)


def shot(data: Path, path: Path) -> None:
    st = send_command(data, {"cmd": "status"}, timeout=1.0) or {}
    info = (st.get("app") or {}).get("overlay_window") or {}
    hwnd = info.get("hwnd")
    if hwnd:
        grab_window(int(hwnd), path)
    else:
        from PIL import ImageGrab

        ImageGrab.grab(all_screens=True).save(path)
        print("已保存", path)


def find_window(needle: str, timeout: float = 12.0) -> int:
    """按标题找可见顶层窗口（venv 的 python.exe 会再起子进程，不能按 Popen 的 pid 找）。"""
    import win32gui

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        hit: list[int] = []

        def _cb(hwnd, _):
            if win32gui.IsWindowVisible(hwnd) and needle in win32gui.GetWindowText(hwnd):
                hit.append(hwnd)
            return True

        win32gui.EnumWindows(_cb, None)
        if hit:
            return hit[0]
        time.sleep(0.2)
    return 0


def launch(work: Path):
    log = (work / "app.log").open("a", encoding="utf-8")
    return subprocess.Popen([sys.executable, "-u", str(ROOT / "run.py"), "--hidden", "--test-mode",
                             "--data-dir", str(work)], cwd=str(ROOT), stdout=log,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8")


def stop(work: Path, proc) -> None:
    send_command(work, {"cmd": "shutdown_force"})
    time.sleep(1)
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=8)
    except Exception:
        proc.kill()


def main() -> int:
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True, exist_ok=True)
    cfg = Config(interval_min=20, grace_min=5, time_scale=0.006).normalized()  # 7.2 秒
    save_config(cfg, WORK / "config.json")
    seed_quiz(Store(WORK), local_date())

    # ---- 第一次启动：全屏打断 + 三问界面 ----
    proc = launch(WORK)
    try:
        wait(WORK, lambda s: s.get("app"), 25, "启动")
        send_command(WORK, {"cmd": "set_presence", "value": True})
        wait(WORK, lambda s: s["app"]["overlay"], 40, "第一次打断")
        time.sleep(5.0)  # 等页面入场动画（背景淡入）走完再截
        shot(WORK, DOCS / "live-interrupt.png")
        print(json.dumps(wait(WORK, lambda s: s["app"]["overlay"], 1, "状态")["app"]["overlay_window"], ensure_ascii=False))
        send_command(WORK, {"cmd": "overlay_click", "key": "quit"})
        time.sleep(3.5)
        shot(WORK, DOCS / "live-quiz.png")
        # 走到“结论不够好”的劝阻页，再截一张
        for key in ("quiz:no", "quiz:next", "quiz:yes", "quiz:next", "quiz:no", "quiz:next"):
            send_command(WORK, {"cmd": "overlay_click", "key": key})
            time.sleep(0.45)
        time.sleep(3.0)
        shot(WORK, DOCS / "live-quiz-result.png")
        print("全屏界面截图完成")
    finally:
        stop(WORK, proc)

    # ---- 第二次启动：托盘菜单「今日汇总」窗口 ----
    proc = launch(WORK)
    try:
        st = wait(WORK, lambda s: s.get("app"), 25, "重启")
        send_command(WORK, {"cmd": "summary"})
        hwnd = find_window("今日汇总")
        if not hwnd:
            raise SystemExit("没有找到「今日汇总」窗口")
        time.sleep(1.2)  # 等头部绘图和卡片渲染
        grab_window(hwnd, DOCS / "tray-summary.png")
        print("今日汇总截图完成", hwnd)
    finally:
        stop(WORK, proc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
