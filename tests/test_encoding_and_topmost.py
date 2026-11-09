"""回归测试：两处“看不见的坑”。

1) 宿主进程读 stdin 的编码：冻结成 windowed exe 后 Python 会按系统 ANSI 代码页（cp936）
   挂 0 号流。中文标题从父进程按 UTF-8 写进管道，被按 GBK 解就成了 mojibake；回写 stdout
   又按 GBK 编回，父进程按 UTF-8 解，**两边抵消**，所以“发过去再读回来比对”查不出来。
   这里的用例把标题按**码点**回传（纯 ASCII 数字），绕开抵消，坏了一次就红。
   旧实现下这条会拿到「鍏堝仠…」那串码点。

2) 置顶功能已按用户要求整体移除：配置、命令、宿主开关与 all-call 都不许留残留，
   `_pin` 无条件降级为非置顶；提醒可见性改由“把浏览器最小化”保证。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TITLE = "先停一下下吧～"

PROBE = r"""
import json, sys
from guard.ui.web_host import _open_streams
inp, out, err = _open_streams()
line = inp.readline()
spec = json.loads(line)
title = spec.get("title", "")
out.write("ENC=" + str(out.encoding) + "\n")
out.write("IN=" + str(inp.encoding) + "\n")
out.write("CP=" + ",".join(str(ord(c)) for c in title) + "\n")
out.flush()
"""


def _run_host_streams(io_encoding: str) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = io_encoding
    proc = subprocess.run([sys.executable, "-c", PROBE], cwd=str(ROOT), env=env,
                          input=json.dumps({"title": TITLE}, ensure_ascii=False) + "\n",
                          capture_output=True, text=True, encoding="utf-8", timeout=30)
    out = {}
    for line in (proc.stdout or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    out["stderr"] = (proc.stderr or "")[-300:]
    return out


def test_stdin_title_survives_cp936_host() -> None:
    """复刻冻结宿主的 cp936 条件（带 replace，PyInstaller windowed 的真实形态）：
    标题必须逐字不变（按码点比对）。"""
    got = _run_host_streams("gbk:replace")
    assert got.get("ENC", "").lower().replace("-", "") == "utf8", got
    assert got.get("IN", "").lower().replace("-", "") == "utf8", got
    cps = [int(x) for x in (got.get("CP") or "").split(",") if x]
    assert cps == [ord(c) for c in TITLE], f"标题被改写：{got.get('CP')}"


def test_stdin_title_survives_utf8_host() -> None:
    got = _run_host_streams("utf-8")
    cps = [int(x) for x in (got.get("CP") or "").split(",") if x]
    assert cps == [ord(c) for c in TITLE], got


def test_topmost_feature_is_removed() -> None:
    """置顶功能整体移除：不留配置项、不留命令行开关、不留调用路径。"""
    from guard.config import Config
    from guard.ui import web_overlay

    cfg = Config()
    assert not hasattr(cfg, "overlay_topmost")
    assert not hasattr(cfg, "overlay_topmost_fullscreen_sec")

    cmd = web_overlay._host_command(Path("x.html"), (0, 0, 100, 100))
    assert "--topmost" not in cmd, cmd

    for path in (ROOT / "guard").rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        assert "HWND_TOPMOST" not in text, path
        assert "overlay_topmost" not in text, path
        assert "set_topmost_seconds" not in text, path
        assert "_want_top" not in text, path


def test_pin_always_sets_notopmost() -> None:
    """`_pin` 无条件 NOTOPMOST：不抢 z 序，也不抢焦点。"""
    text = (ROOT / "guard" / "ui" / "web_host.py").read_text(encoding="utf-8")
    assert "HWND_NOTOPMOST, vx, vy, vw, vh" in text
    assert "on_top=False" in text
    assert "focus=False" in text


def test_app_has_no_topmost_branch() -> None:
    """app 里不许再有“独占全屏就临时置顶”的分支。"""
    text = (ROOT / "guard" / "app.py").read_text(encoding="utf-8")
    assert "_apply_fullscreen_topmost" not in text
    assert "overlay_topmost" not in text


def test_page_dev_exit_dismiss_reach_main_app(monkeypatch) -> None:
    """页面“开发者退出 / 叉 / 三问取消”必须真的传回主程序。

    旧桥只接了 ready/show/hide/extend/close/timeup/theme/answers，真点“开发者退出”
    时页面自己 hideLocal 了事，主程序毫不知情——用户看到的就是“点了没反应/卡住”。
    """
    from guard.ui import web_host

    got: list[dict] = []
    monkeypatch.setattr(web_host, "emit", lambda **kw: got.append(kw))
    bridge = web_host.Bridge()

    bridge.on_event("devExit", json.dumps({"mode": "interrupt"}))
    assert got[-1].get("event") == "devExit", got[-1]
    assert got[-1].get("mode") == "interrupt", got[-1]

    bridge.on_event("dismiss", json.dumps({"reason": "x", "mode": "lock"}))
    assert got[-1].get("event") == "dismiss", got[-1]
    assert got[-1].get("reason") == "x", got[-1]

    bridge.on_event("quizCancel", json.dumps({"reason": "x"}))
    assert got[-1].get("event") == "quizCancel", got[-1]

    for name in ("devExit", "dismiss", "quizCancel"):
        assert f"'{name}'" in web_host.INJECT, f"宿主注入脚本没监听 guard:{name}"


def test_quiz_modal_has_close_button() -> None:
    """三问对话框必须有 ×：点它只收起三问、回到下面仍锁住的页面。"""
    html = (ROOT / "assets" / "guard-screen.html").read_text(encoding="utf-8")
    assert 'id="quizClose"' in html
    assert 'aria-label="关闭，回到锁屏界面"' in html
    assert 'dismissOverlay("x")' in html
    assert ".quiz-close {" in html


def test_top_right_close_asks_before_quitting() -> None:
    """右上角 × 不能“窗口凭空消失、不知道还在不在跑”：
    打断页走退出确认；禁看页先在这页上把“还在继续、还剩多久、去哪找回”说清楚，再收起。"""
    html = (ROOT / "assets" / "guard-screen.html").read_text(encoding="utf-8")
    assert 'el.dismissBtn.addEventListener("click", function () {' in html
    assert 'if (state.mode === "lock")' in html
    assert 'window.setTimeout(function () { dismissOverlay("x"); }, 2400)' in html
    assert "禁止查看还在继续" in html            # 页内可见提示（不是只在系统通知里）
    assert "双击托盘图标可以再打开" in html
    assert 'onClose();' in html                  # 打断页：退出确认
    # 旧行为“点一下就 emit dismiss 然后自己 hide”会让用户不知道程序还在跑
    assert 'el.dismissBtn.addEventListener("click", function () { dismissOverlay' not in html


def test_render_probe_judge_codes() -> None:
    """自检判定逻辑：空白/方块/视口不一致必须给出对应失败码。"""
    from guard.render_probe import (SC_FONT_NO_GLYPH, SC_FONT_NOT_LOADED,
                                    SC_VIEWPORT_MISMATCH, judge)

    bounds = (0, 0, 1280, 720)
    base = {"ok": True, "iw": 1280, "ih": 720, "dpr": 1.0,
            "checks": {"noto": True, "smiley": True},
            "fonts": [["Noto Guard", "loaded"], ["Smiley Guard", "loaded"]],
            "probe": {"chars": "先停中文字", "ink": [1, 2, 3, 4, 5], "blank": False,
                      "identical": False, "font": '48px "Smiley Guard"'},
            "title": {"text": TITLE}}
    ok, code, _ = judge(dict(base), bounds)
    assert ok and code == ""

    blank = json.loads(json.dumps(base))
    blank["probe"]["blank"] = True
    ok, code, _ = judge(blank, bounds)
    assert not ok and code == SC_FONT_NO_GLYPH

    tofu = json.loads(json.dumps(base))
    tofu["probe"]["identical"] = True
    ok, code, _ = judge(tofu, bounds)
    assert not ok and code == SC_FONT_NO_GLYPH

    no_font = json.loads(json.dumps(base))
    no_font["checks"] = {"noto": False, "smiley": False}
    no_font["fonts"] = []
    ok, code, _ = judge(no_font, bounds)
    assert not ok and code == SC_FONT_NOT_LOADED

    mis = json.loads(json.dumps(base))
    mis["iw"] = 900
    ok, code, _ = judge(mis, bounds)
    assert not ok and code == SC_VIEWPORT_MISMATCH


def test_webview_profile_is_fixed_under_localappdata() -> None:
    """WebView2 的 profile 必须固定复用，不能每次在 %TEMP% 里新建 tmpXXXX\\EBWebView。"""
    import tempfile

    from guard.ui import web_host

    p = web_host.profile_path()
    assert p.name == "webview" and p.parent.name == "TabbitGuard", p
    temp = str(Path(tempfile.gettempdir()).resolve()).lower()
    assert temp not in str(p).lower(), p

    src = (ROOT / "guard" / "ui" / "web_host.py").read_text(encoding="utf-8")
    assert "storage_path=str(profile_path())" in src
    # private_mode=True 会在关窗时 rmtree 整个仓库（UI 线程里删几百 MB），也是退出卡顿的一段
    assert "private_mode=False" in src

