"""同批命令顺序的竞态回归：迟到 overlay_ready、重复点击动作、退出中打断。"""
from __future__ import annotations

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
