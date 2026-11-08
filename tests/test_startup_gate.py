"""启动前自检闸门 + 运行期标题证据的回归测试。

闸门要求（本次验收口径）：
- 自检失败必须挡在 `app.start()` 之前：不建面板、不弹气泡、写 `selfcheck_failed`、退出 3；
- 同时留一份入口层可读的标记，`ensure_guard` 失败时弹框带上具体失败项；
- 标题在 web / tk 两条路径各自留一条带 `path` 字段的运行期记录。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import run as run_module


class _Store:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def log(self, kind: str, **fields) -> None:
        self.events.append({"type": kind, **fields})


def _item(key: str, ok: bool, label: str = "", detail: str = "", hint: str = "",
          code: str = "") -> dict:
    return {"key": key, "label": label or key, "ok": ok, "detail": detail,
            "hint": hint, "code": code}


def _report(items: list[dict], code: str = "", summary: str = "自检有问题") -> dict:
    failed = [it for it in items if not it["ok"]]
    return {"ok": not failed, "items": items, "code": code or (failed[0]["code"] if failed else ""),
            "summary": summary, "exe_mtime": "2026-11-08T11:18:42", "exe_sha8": "abc12345"}


def test_gate_blocks_fatal_items_and_writes_marker(tmp_path: Path) -> None:
    store = _Store()
    report = _report([_item("html", False, "打断界面文件", "html_corrupt", "重新拷贝", "SC_HTML_BAD")],
                     summary="3/4 通过，打断界面文件有问题")
    code = run_module._apply_selfcheck_gate(report, store, tmp_path)
    assert code == 3
    marker = tmp_path / run_module.SELFCHECK_FAILURE_NAME
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["code"] == "SC_HTML_BAD"
    assert data["items"][0]["key"] == "html"
    assert data["items"][0]["hint"] == "重新拷贝"
    assert "先停一下下吧～" not in json.dumps(data, ensure_ascii=False)
    assert store.events[-1]["type"] == "selfcheck_failed"
    assert store.events[-1]["items"][0]["key"] == "html"


def test_gate_allows_designed_fallback_items(tmp_path: Path) -> None:
    """webview2 缺失 / 渲染失败是明确的降级路径，不该把守门员整个挡死。"""
    store = _Store()
    report = _report([_item("webview2", False, code="SC_WEBVIEW2_MISSING"),
                      _item("render", False, code="SC_FONT_NO_GLYPH"),
                      _item("html", True)])
    assert run_module._apply_selfcheck_gate(report, store, tmp_path) is None
    assert not (tmp_path / run_module.SELFCHECK_FAILURE_NAME).exists()


def test_gate_clears_stale_marker(tmp_path: Path) -> None:
    marker = tmp_path / run_module.SELFCHECK_FAILURE_NAME
    marker.write_text("{\"stale\": true}", encoding="utf-8")
    assert run_module._apply_selfcheck_gate(_report([_item("html", True)]), _Store(), tmp_path) is None
    assert not marker.exists()


def test_selfcheck_failure_note_feeds_entry_dialog(tmp_path: Path) -> None:
    from guard.gate_flow import selfcheck_failure_note

    marker = tmp_path / run_module.SELFCHECK_FAILURE_NAME
    marker.write_text(json.dumps({
        "code": "SC_HTML_BAD", "summary": "3/4 通过，打断界面文件有问题",
        "items": [{"key": "html", "label": "打断界面文件", "detail": "html_corrupt: 体积过小",
                   "hint": "重新拷一份 assets\\guard-screen.html"}],
    }, ensure_ascii=False), encoding="utf-8")
    note = selfcheck_failure_note(tmp_path)
    assert "SC_HTML_BAD" in note and "打断界面文件" in note and "体积过小" in note
    assert "重新拷一份" in note
    assert selfcheck_failure_note(tmp_path / "nope") == ""


def test_legacy_no_auto_resurrect_flag_does_not_block_next_startup() -> None:
    """老版本留在 state.json 里的 `no_auto_resurrect=true` 不能把后续启动永久降级。

    用户实测的那份 state.json 正是 `quit_at=0 / quit_reason=developer /
    no_auto_resurrect=true`；新版本必须无视这个遗留字段，下一次照常放行。
    """
    from guard.cooldown import cooldown_view

    snap = {"quit_at": 0.0, "quit_reason": "developer", "no_auto_resurrect": True}
    view = cooldown_view(snap, 1_000_000.0)
    assert view["active"] is False
    assert "no_auto_resurrect" not in view
    assert "needs_manual" not in view


def test_overlay_title_evidence_has_path_for_both_backends() -> None:
    """events 里的 overlay_title 必须带 path=web/tk，且标题是原文而不是 mojibake。"""
    from guard.app import GuardApp

    store = _Store()
    fake = SimpleNamespace(_overlay_title="先停一下下吧～", store=store,
                           log=logging.getLogger("test.overlay"))
    GuardApp._log_overlay_title(fake, "web")   # 未绑定方法：只用到 _overlay_title/store/log
    GuardApp._log_overlay_title(fake, "tk")
    assert [e["path"] for e in store.events] == ["web", "tk"]
    for e in store.events:
        assert e["type"] == "overlay_title"
        assert e["title"] == "先停一下下吧～"
        assert not any(ch in e["title"] for ch in "鍓丆涓娊")
