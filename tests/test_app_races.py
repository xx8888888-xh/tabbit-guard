"""同批命令顺序的竞态回归：迟到 overlay_ready、重复点击动作、退出中打断。"""
from __future__ import annotations

import threading
from types import SimpleNamespace

from guard.app import GuardApp


class _FakeOverlay:
    host_pid = 4321

    def __init__(self, events: list[dict] | None = None) -> None:
        self.closed = False
        self._events = events or []

    def close(self) -> None:
        self.closed = True

    def drain_events(self) -> list[dict]:
        return list(self._events)


def _bare_app(logs: list) -> GuardApp:
    app = object.__new__(GuardApp)
    app.overlay = None
    app.gate_window = None
    app._overlay_building = False
    app._quitting = False
    app.gate_open = False
    app.suspended = False
    app.store = SimpleNamespace(log=lambda kind, **kw: logs.append((kind, kw)))
    return app


def test_overlay_ready_after_gate_is_discarded():
    """quit 先到、overlay_ready 后到：不能把全屏层压在三问界面上。"""
    logs: list = []
    app = _bare_app(logs)
    app.gate_open = True
    late = _FakeOverlay()
    GuardApp._attach_overlay(app, late, {"title": "x"}, lambda: None)
    assert late.closed is True
    assert app.overlay is None
    assert ("overlay_discarded", {"reason": "gate_open"}) in logs


def test_overlay_ready_after_existing_overlay_closes_new_one():
    logs: list = []
    app = _bare_app(logs)
    app.overlay = _FakeOverlay()
    late = _FakeOverlay()
    GuardApp._attach_overlay(app, late, {"title": "x"}, lambda: None)
    assert late.closed is True
    assert app.overlay is not late
    assert ("overlay_discarded", {"reason": "overlay_exists"}) in logs


def test_duplicate_action_in_one_batch_runs_once():
    """页面同一批事件里两次 extend（双击）：第一下收起界面后，第二下必须作废，不能记两次。"""
    logs: list = []
    app = _bare_app(logs)
    ov = _FakeOverlay([{"event": "action", "key": "extend:5"},
                       {"event": "action", "key": "extend:5"}])
    app.overlay = ov
    calls: list[str] = []

    def on_action(key: str) -> None:
        calls.append(key)
        app.overlay = None  # do_extend 会收起界面

    app.on_overlay_action = on_action
    GuardApp._drain_overlay_actions(app)
    assert calls == ["extend:5"]
    assert app.overlay is None
    assert ("overlay_action_dropped", {"remaining": True}) in logs


def test_interrupt_after_shutdown_is_ignored():
    logs: list = []
    app = _bare_app(logs)
    app._quitting = True
    app.machine = SimpleNamespace()
    fired: list[int] = []
    app.show_interrupt = lambda: fired.append(1)
    GuardApp.debug_interrupt(app)
    assert fired == []


def test_interrupt_while_suspended_is_ignored():
    logs: list = []
    app = _bare_app(logs)
    app.suspended = True
    app.machine = SimpleNamespace()
    fired: list[int] = []
    app.show_interrupt = lambda: fired.append(1)
    GuardApp.debug_interrupt(app)
    assert fired == []


def test_prewarm_without_webview2_does_not_block_overlay_for_20s(monkeypatch):
    """没有 WebView2 时预热早退必须 set 事件，否则到点打断会空等 20 秒。"""
    app = object.__new__(GuardApp)
    app.cfg = SimpleNamespace(overlay_backend="web")
    app._warm_started = True
    app._warm_busy = False
    app._warm_failed_at = 0.0
    app._warm_event = threading.Event()
    app._web_warm = None
    app._warm_lock = threading.Lock()
    app._quitting = False
    monkeypatch.setattr("guard.app.webview2_version", lambda: None)

    GuardApp._ensure_prewarm(app)

    assert app._warm_started is False
    assert app._warm_event.is_set()


def test_late_lock_overlay_after_phase_change_is_discarded():
    """锁定期已在后台建层时结束：迟到的倒计时页不能再挂上来。"""
    from guard.machine import Phase

    logs: list = []
    app = _bare_app(logs)
    app.machine = SimpleNamespace(phase=Phase.AWAIT_PICK)
    app._overlay_kind = ""
    late = _FakeOverlay()
    GuardApp._attach_overlay(app, late, {}, lambda: None, "lock")
    assert late.closed is True
    assert app.overlay is None
    assert any(kind == "overlay_discarded" for kind, _kw in logs)
