"""首次运行自检：四项检查的结构、缺失提示、日志落盘（不弹窗、不抛栈）。"""
from __future__ import annotations

import json

from guard.config import Config
from guard.selfcheck import run_selfcheck
from guard.store import Store


def _keys(report: dict) -> list[str]:
    return [it["key"] for it in report["items"]]


def test_structure_and_webview2_missing_hint(tmp_path, monkeypatch):
    monkeypatch.setenv("TABBIT_GUARD_NO_WEBVIEW2", "1")
    report = run_selfcheck(Config(), Store(tmp_path))
    assert report["total"] == 4
    assert sorted(_keys(report)) == ["config", "font", "html", "webview2"]
    web = next(it for it in report["items"] if it["key"] == "webview2")
    assert web["ok"] is False
    assert "https://" in web["hint"]  # 一句人话：去哪装
    assert report["ok"] is False
    assert "通过" in report["summary"]


def test_html_corrupt_is_reported(tmp_path, monkeypatch):
    bad = tmp_path / "guard-screen.html"
    bad.write_text("<html><body>坏掉的界面</body></html>", encoding="utf-8")
    monkeypatch.setenv("TABBIT_GUARD_HTML", str(bad))
    report = run_selfcheck(Config(), Store(tmp_path))
    html = next(it for it in report["items"] if it["key"] == "html")
    assert html["ok"] is False
    assert html["hint"]
    assert "体积" in html["detail"] or "html_corrupt" in html["detail"]


def test_font_missing_is_reported(tmp_path, monkeypatch):
    import guard.paths as paths

    monkeypatch.setattr(paths, "font_path", lambda: tmp_path / "nope.ttf")
    report = run_selfcheck(Config(), Store(tmp_path))
    font = next(it for it in report["items"] if it["key"] == "font")
    assert font["ok"] is False
    assert "字体" in font["hint"]


def test_config_dir_not_writable(tmp_path):
    store = Store(tmp_path / "data")
    blocked = tmp_path / "blocked"
    blocked.write_text("i am a file", encoding="utf-8")  # 把“目录”位置占成文件
    store.dir = blocked
    report = run_selfcheck(Config(), store)
    cfg = next(it for it in report["items"] if it["key"] == "config")
    assert cfg["ok"] is False
    assert "写不进去" in cfg["hint"]


def test_selfcheck_cli_writes_event(tmp_path, monkeypatch):
    import run

    monkeypatch.setenv("TABBIT_GUARD_DATA", str(tmp_path / "data"))
    code = run._selfcheck_cli()
    assert code in (0, 2)
    log = tmp_path / "data" / "events.jsonl"
    assert log.exists()
    events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    rec = [e for e in events if e.get("type") == "selfcheck"]
    # 静态 4 项 + 窗口/全屏真渲染 2 项（渲染项会起宿主进程，故用 >=4 并校验结构与指纹）
    assert rec and rec[-1]["total"] >= 4
    assert rec[-1]["summary"]
    assert "exe_mtime" in rec[-1] and rec[-1]["exe_mtime"]
    assert "render_ok" in rec[-1] and isinstance(rec[-1]["render_ok"], bool)
