"""渲染自检：把打断界面**真的渲染一遍**，分别用「窗口尺寸」和「全屏尺寸」。

为什么必须有这一项：编码/字库/DPI 任何一处出问题，静态检查都看不出来，
只能看真渲染出来的字形。失败时给出稳定失败码（SC_*），调用方据此拒绝弹主题界面。

复用宿主进程的 `--probe` 入口：建窗 → 显示首屏（同一套字体栈）→ 画一段已知中文 →
回报字体状态、字形墨量、DPR、视口尺寸 → 自己退出。整个过程不抢焦点、不置顶。
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

PROBE_TIMEOUT = 34.0
PROBE_TITLE = "先停一下下吧～"

# 失败码（写日志 + 自检报告 + 降级提示都用这一套）
SC_HOST_START = "SC_HOST_START"
SC_HOST_TIMEOUT = "SC_HOST_TIMEOUT"
SC_PROBE_ERROR = "SC_PROBE_ERROR"
SC_VIEWPORT_MISMATCH = "SC_VIEWPORT_MISMATCH"
SC_FONT_NOT_LOADED = "SC_FONT_NOT_LOADED"
SC_FONT_NO_GLYPH = "SC_FONT_NO_GLYPH"
SC_DPI_SUSPECT = "SC_DPI_SUSPECT"

CODE_TEXT = {
    SC_HOST_START: "宿主进程起不来",
    SC_HOST_TIMEOUT: "宿主渲染超时",
    SC_PROBE_ERROR: "渲染探针自身出错",
    SC_VIEWPORT_MISMATCH: "页面视口与窗口尺寸不一致",
    SC_FONT_NOT_LOADED: "界面字体没有真正加载（回退到了不含中文的字体）",
    SC_FONT_NO_GLYPH: "已知中文串渲染不出字形（空白或方块）",
    SC_DPI_SUSPECT: "DPI/缩放比例异常",
}


def window_bounds() -> tuple[int, int, int, int]:
    """窗口模式：一个能装下界面、但明显小于屏幕的窗口。"""
    from .winutil import virtual_screen

    vx, vy, vw, vh = virtual_screen()
    w = min(1280, max(960, vw // 2))
    h = min(720, max(540, vh // 2))
    return vx, vy, w, h


def fullscreen_bounds() -> tuple[int, int, int, int]:
    from .winutil import virtual_screen

    return tuple(virtual_screen())  # type: ignore[return-value]


def probe(bounds: tuple[int, int, int, int], html: Path | None = None,
          timeout: float = PROBE_TIMEOUT) -> dict:
    """跑一次真实渲染探针；返回页面回报的结构（含失败时的 err）。"""
    from .ui.web_overlay import _host_command, resolve_html

    path = Path(html) if html else Path(resolve_html())
    cmd = list(_host_command(path, bounds)) + ["--probe"]
    import os

    env = dict(os.environ)
    env.pop("TABBIT_GUARD_ON_TOP", None)  # 自检窗口一律不置顶
    started = time.monotonic()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            errors="replace", bufsize=1, env=env,
                            creationflags=0x08000000)
    result: dict = {}
    try:
        # 用读线程 + 队列取行：宿主若一行都不输出，readline() 会永久阻塞，
        # 之前构建里“150s 超时”就是这么来的（超时逻辑根本没机会执行）。
        import queue
        import threading

        q: "queue.Queue[str]" = queue.Queue()

        def _pump(stream) -> None:
            try:
                for line in stream:
                    q.put(line)
            except Exception:
                pass

        threading.Thread(target=_pump, args=(proc.stdout,), daemon=True).start()
        deadline = started + timeout
        while time.monotonic() < deadline:
            try:
                line = q.get(timeout=min(1.0, max(0.0, deadline - time.monotonic())))
            except queue.Empty:
                if proc.poll() is not None and q.empty():
                    tail = (proc.stderr.read() if proc.stderr else "") or ""
                    return {"ok": False, "code": SC_HOST_START, "err": tail[-300:]}
                continue
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("event") == "probe":
                result = dict(ev.get("result") or {})
                break
        else:
            return {"ok": False, "code": SC_HOST_TIMEOUT, "err": "no probe event"}
        if not result:
            return {"ok": False, "code": SC_PROBE_ERROR, "err": "empty probe result"}
        result["seconds"] = round(time.monotonic() - started, 2)
        return result
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def judge(result: dict, bounds: tuple[int, int, int, int]) -> tuple[bool, str, str]:
    """把探针结果判成 (是否通过, 失败码, 一句人话证据)。"""
    if result.get("code"):
        return False, str(result["code"]), str(result.get("err") or "")
    if not result.get("ok"):
        return False, SC_PROBE_ERROR, str(result.get("err") or "探针返回 ok=false")

    _, _, bw, bh = bounds
    iw, ih = int(result.get("iw") or 0), int(result.get("ih") or 0)
    if iw < 1 or ih < 1 or abs(iw - bw) > 2 or abs(ih - bh) > 2:
        return False, SC_VIEWPORT_MISMATCH, f"请求 {bw}x{bh}，页面视口 {iw}x{ih}"

    checks = result.get("checks") or {}
    faces = {str(k): str(v) for k, v in (result.get("fonts") or [])}
    loaded = [fam for fam, st in faces.items() if st == "loaded"]
    if not checks.get("noto") and not checks.get("smiley"):
        return False, SC_FONT_NOT_LOADED, f"已加载字体族：{loaded or '无'}；checks={checks}"

    glyph = result.get("probe") or {}
    if glyph.get("blank"):
        return False, SC_FONT_NO_GLYPH, f"『{glyph.get('chars')}』渲染后没有任何墨迹（font={glyph.get('font')}）"
    if glyph.get("identical") and len(glyph.get("ink") or []) > 1:
        return False, SC_FONT_NO_GLYPH, f"『{glyph.get('chars')}』每个字墨量完全一致（疑似方块/缺字）"

    dpr = float(result.get("dpr") or 0)
    if dpr and dpr not in (1.0, 1.25, 1.5, 1.75, 2.0, 2.25, 2.5, 3.0):
        # 只标注，不判失败：异常缩放多数仍能正常显示
        return True, SC_DPI_SUSPECT, f"devicePixelRatio={dpr}"

    title = (result.get("title") or {}).get("text", "")
    detail = (f"视口 {iw}x{ih} DPR {dpr:g}；字体 {','.join(loaded)}；"
              f"字形『{glyph.get('chars')}』墨量 {glyph.get('ink')}；标题『{title}』")
    return True, "", detail
