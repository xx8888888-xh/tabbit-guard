"""回归测试：两处“看不见的坑”。

1) 宿主进程读 stdin 的编码：冻结成 windowed exe 后 Python 会按系统 ANSI 代码页（cp936）
   挂 0 号流。中文标题从父进程按 UTF-8 写进管道，被按 GBK 解就成了 mojibake；回写 stdout
   又按 GBK 编回，父进程按 UTF-8 解，**两边抵消**，所以“发过去再读回来比对”查不出来。
   这里的用例把标题按**码点**回传（纯 ASCII 数字），绕开抵消，坏了一次就红。
   旧实现下这条会拿到「鍏堝仠…」那串码点。

2) 测试阶段不许置顶：app 代码里不能残留 TopMost / WS_EX_TOPMOST 调用点。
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


def test_topmost_is_config_gated_off_by_default(monkeypatch) -> None:
    """默认不置顶；能力保留，只有配置 overlay_topmost=True 时才传给宿主。"""
    from guard.config import Config
    from guard.ui import web_overlay
    from guard.ui.web_host import Host

    assert Config().overlay_topmost is False
    cmd = web_overlay._host_command(Path("x.html"), (0, 0, 100, 100))
    assert "--topmost" not in cmd, cmd
    cmd_on = web_overlay._host_command(Path("x.html"), (0, 0, 100, 100), on_top=True)
    assert cmd_on[-2:] == ["--topmost", "1"], cmd_on

    monkeypatch.delenv("TABBIT_GUARD_ON_TOP", raising=False)
    assert Host(Path("x.html"), (0, 0, 100, 100)).on_top is False
    assert Host(Path("x.html"), (0, 0, 100, 100), on_top=True).on_top is True


def test_pin_never_hardcodes_topmost() -> None:
    """禁止无条件置顶：`_pin` 必须按 self.on_top 选择 TOPMOST/NOTOPMOST。"""
    text = (ROOT / "guard" / "ui" / "web_host.py").read_text(encoding="utf-8")
    assert "target = HWND_TOPMOST if self.on_top else HWND_NOTOPMOST" in text
    for path in (ROOT / "guard").rglob("*.py"):
        if path.name == "web_host.py":
            continue
        assert "HWND_TOPMOST" not in path.read_text(encoding="utf-8", errors="replace"), path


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
