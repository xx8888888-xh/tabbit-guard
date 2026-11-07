"""自定义背景真机验证：绿底测试图 → 启动 → 打断 → PrintWindow 截图 → 像素断言。

输出 docs/live-background.png + docs/background-check.txt。
用法：.\.venv\Scripts\python.exe tools\capture_background.py
"""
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
sys.path.insert(0, str(ROOT / "tools"))

from PIL import Image  # noqa: E402

from capture_shots import grab_window  # noqa: E402
from guard.config import Config, load_config, save_config  # noqa: E402
from guard.ipc import send_command  # noqa: E402

WORK = Path(tempfile.gettempdir()) / "tabbit_guard_background"


def status(d: Path) -> dict:
    return send_command(d, {"cmd": "status"}, timeout=1.2) or {}


def wait(pred, d: Path, timeout: float, desc: str) -> dict:
    end = time.monotonic() + timeout
    last = {}
    while time.monotonic() < end:
        last = status(d)
        if last and pred(last):
            return last
        time.sleep(0.25)
    raise RuntimeError(f"等待超时：{desc}；{json.dumps(last, ensure_ascii=False)[:300]}")


def main() -> int:
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True, exist_ok=True)
    bg = WORK / "bg-green.png"
    img = Image.new("RGB", (1920, 1080), (46, 204, 113))
    for y in range(0, 1080, 90):
        for x in range(0, 1920, 90):
            if (x // 90 + y // 90) % 2 == 0:
                img.paste((39, 174, 96), (x, y, x + 90, y + 90))
    img.save(bg)

    cfg = Config(interval_min=600.0, grace_min=5.0, background_image=str(bg), background_blur=0.0)
    save_config(cfg.normalized(), WORK / "config.json")

    log = (WORK / "app.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-u", str(ROOT / "run.py"), "--hidden", "--test-mode", "--data-dir", str(WORK)],
        cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
    try:
        wait(lambda s: bool(s.get("app")), WORK, 30, "启动")
        send_command(WORK, {"cmd": "set_presence", "value": True})
        send_command(WORK, {"cmd": "interrupt"})
        st = wait(lambda s: s["app"]["overlay"], WORK, 30, "打断界面")
        win = st["app"]["overlay_window"] or {}
        hwnd = int(win.get("hwnd") or 0)
        time.sleep(1.2)  # 等背景图 probe onload + 双缓冲淡入
        out = ROOT / "docs" / "live-background.png"
        grab_window(hwnd, out)
        im = Image.open(out).convert("RGB")
        w, h = im.size
        patches = [im.crop((0, 0, w // 6, h // 6)), im.crop((w * 5 // 6, 0, w, h // 6)),
                   im.crop((0, h * 5 // 6, w // 6, h)), im.crop((w * 5 // 6, h * 5 // 6, w, h))]
        green = 0
        total = 0
        for p in patches:
            for r, g, b in p.getdata():
                total += 1
                if g > 90 and g > r + 25 and g > b + 40:
                    green += 1
        ratio = green / max(1, total)
        saved = load_config(WORK / "config.json")
        lines = [
            f"配置里的背景路径：{saved.background_image}",
            f"截图：docs/live-background.png（{w}×{h}，{out.stat().st_size / 1024:.0f} KB）",
            f"四角绿色像素占比：{ratio * 100:.1f}%（阈值 > 15%，证明自定义背景真的铺上去了）",
            f"覆盖层后端：{st['app']['backend']}；Overlay 窗口 rect={win.get('rect')}",
        ]
        ok = ratio > 0.15 and Path(saved.background_image).is_file()
        lines.append("结论：" + ("PASS 自定义背景正常显示" if ok else "FAIL 背景未生效"))
        (ROOT / "docs" / "background-check.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n".join(lines), flush=True)
        if not ok:
            return 1
        return 0
    finally:
        send_command(WORK, {"cmd": "shutdown_force"})
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        log.close()


if __name__ == "__main__":
    raise SystemExit(main())
