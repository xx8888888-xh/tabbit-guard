"""界面文件完整性检查 + WebView2 运行时探测（异常兜底的纯逻辑部分）。"""
from __future__ import annotations

import os

from guard.ui.web_overlay import MIN_HTML_BYTES, html_problem, resolve_html, webview2_version


def test_bundled_html_is_complete():
    path = resolve_html()
    assert path.is_file()
    assert path.stat().st_size > MIN_HTML_BYTES
    assert html_problem(path) == ""


def test_missing_html(tmp_path):
    assert html_problem(tmp_path / "nope.html").startswith("html_missing")


def test_tiny_html_is_corrupt(tmp_path):
    p = tmp_path / "tiny.html"
    p.write_text("<html></html>", encoding="utf-8")
    assert html_problem(p).startswith("html_corrupt")


def test_html_without_hooks_is_corrupt(tmp_path):
    p = tmp_path / "plain.html"
    p.write_text("<html><body>" + "x" * MIN_HTML_BYTES + "</body></html>", encoding="utf-8")
    assert html_problem(p).startswith("html_corrupt")


def test_webview2_env_override(monkeypatch):
    monkeypatch.setenv("TABBIT_GUARD_NO_WEBVIEW2", "1")
    assert webview2_version() == ""
    monkeypatch.delenv("TABBIT_GUARD_NO_WEBVIEW2")
    assert isinstance(webview2_version(), str)


def test_html_env_override(tmp_path, monkeypatch):
    p = tmp_path / "custom.html"
    monkeypatch.setenv("TABBIT_GUARD_HTML", str(p))
    assert resolve_html() == p
    os.environ.pop("TABBIT_GUARD_HTML")
    assert resolve_html().name == "guard-screen.html"
